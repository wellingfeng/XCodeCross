#!/usr/bin/env python3
"""
`xcross sim` CLI subcommand group.

Talks to XCrossSimAgent through SimWorkbench (SSH IPv6 loopback tunnel). Every
subcommand supports `--json`. The protected UDID is rejected locally before any
tunnel/RPC is opened (except read-only global `devices` list and `simctl list`).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

XCROSS_ROOT = Path(__file__).resolve().parents[2]
_IDE_DIR = XCROSS_ROOT / "tools" / "xcross-ide"
if str(_IDE_DIR) not in sys.path:
    sys.path.insert(0, str(_IDE_DIR))

PROTECTED_UDID = "9F85E5B9-C9B8-47F5-87A3-B6164FD8D5CB"
DEFAULT_TEST_UDID = os.environ.get("XCROSS_SIM_UDID", "A25E5598-1470-4B0E-8B04-6DB6748FBDE7")

PROTECTED_ERR_MSG = f"Refused: UDID {PROTECTED_UDID} is protected and must never be controlled by xcross sim."


def is_protected(value: Any) -> bool:
    return bool(value) and str(value).strip().upper() == PROTECTED_UDID


def _clean_simctl_tokens(raw_tokens: list[str]) -> tuple[list[str], str]:
    toks = [str(t) for t in (raw_tokens or [])]
    extracted_udid = ""
    cleaned: list[str] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        if t == "--":
            i += 1
            continue
        if t in ("-u", "--udid") and i + 1 < len(toks):
            extracted_udid = toks[i + 1]
            i += 2
            continue
        cleaned.append(t)
        i += 1
    return cleaned, extracted_udid


def _parse_pair(text: str) -> tuple[float, float]:
    parts = str(text).replace(" ", "").split(",")
    if len(parts) != 2:
        raise ValueError(f"expected x,y pair, got {text!r}")
    return float(parts[0]), float(parts[1])


def _parse_bool_str(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on", "enabled")


def _emit(payload: dict[str, Any], as_json: bool) -> int:
    ok = bool(payload.get("ok"))
    payload.setdefault("command", "xcross sim")
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        tag = "OK" if ok else "FAIL"
        name = payload.get("command", "xcross sim")
        print(f"[{tag}] {name}")
        for k, v in payload.items():
            if k in ("ok", "command"):
                continue
            if isinstance(v, (dict, list)):
                s = json.dumps(v, ensure_ascii=False)
                print(f"  {k}: {s[:4000]}" + (" ..." if len(s) > 4000 else ""))
            elif v is not None and v != "":
                print(f"  {k}: {v}")
    if ok:
        return 0
    rc = payload.get("returncode", 1)
    try:
        return int(rc) if int(rc) != 0 else 1
    except Exception:
        return 1


def _default_workbench_factory() -> Any:
    from sim_workbench import SimWorkbench

    return SimWorkbench(None)


def _walk_nodes(tree: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def _rec(n: Any) -> None:
        if isinstance(n, dict):
            out.append(n)
            for c in n.get("children") or []:
                _rec(c)
        elif isinstance(n, list):
            for c in n:
                _rec(c)

    _rec(tree)
    return out


def _node_matches(node: dict[str, Any], label: str) -> bool:
    needle = label.lower()
    for k in ("label", "accessibilityLabel", "AXLabel", "identifier", "accessibilityIdentifier", "AXUniqueId", "value"):
        v = node.get(k)
        if isinstance(v, str) and (needle == v.lower() or needle in v.lower()):
            return True
    return False


def _is_black_png(png_bytes: bytes) -> tuple[bool, dict[str, Any]]:
    import io

    from PIL import Image, ImageStat

    im = Image.open(io.BytesIO(png_bytes)).convert("L")
    st = ImageStat.Stat(im)
    mean = float(st.mean[0])
    std = float(st.stddev[0])
    black = mean < 2.0 and std < 1.0
    return black, {"mean": round(mean, 3), "stddev": round(std, 3), "width": im.size[0], "height": im.size[1]}


def execute_sim(args: Any, workbench_factory: Callable[[], Any] | None = None) -> dict[str, Any]:
    """Execute a parsed `sim` command and return its result payload dict (pure, testable)."""
    op = str(getattr(args, "sim_op", "") or "")
    udid = str(getattr(args, "udid", None) or "").strip()

    # Local protection gate BEFORE creating any tunnel or sending any RPC.
    raw_cmd_line = list(getattr(args, "simctl_args", None) or [])
    cmd_udids = [udid]
    for tok in raw_cmd_line:
        if is_protected(tok):
            cmd_udids.append(tok)
    if op == "simctl":
        stripped, ex_u = _clean_simctl_tokens(raw_cmd_line)
        if ex_u:
            cmd_udids.append(ex_u)
        is_pure_list = bool(stripped) and stripped[0].lower() == "list"
        if any(is_protected(x) for x in cmd_udids) and not is_pure_list:
            return {"ok": False, "error": PROTECTED_ERR_MSG, "returncode": 2, "blocked": True}
    elif op not in ("devices", "ensure", "status", "profile"):
        if any(is_protected(u) for u in cmd_udids if u):
            return {"ok": False, "error": PROTECTED_ERR_MSG, "returncode": 2, "blocked": True}
    if op == "profile" and is_protected(udid):
        return {"ok": False, "error": PROTECTED_ERR_MSG, "returncode": 2, "blocked": True}

    factory = workbench_factory or _default_workbench_factory
    wb = None
    try:
        wb = factory()
        if op == "ensure":
            r = wb.ensure({"deploy_if_missing": getattr(args, "deploy_if_missing", True)})
            return r

        if op == "status":
            return wb.status()

        if op == "devices":
            r = wb.rpc_json("GET", "/devices", timeout=30)
            devs = r.get("devices") if isinstance(r, dict) else None
            if devs is None and isinstance(r, dict):
                d = r.get("data")
                devs = d if isinstance(d, list) else []
            for d in devs or []:
                if isinstance(d, dict) and is_protected(d.get("udid")):
                    d["protected"] = True
            return {"ok": True, "devices": devs or [], "count": len(devs or [])}

        if op == "profile":
            if getattr(args, "list_templates", False):
                return wb.xctrace_templates()
            body = {
                "udid": udid or getattr(args, "profile_udid", None) or DEFAULT_TEST_UDID,
                "template": getattr(args, "template", "Time Profiler"),
                "duration_s": getattr(args, "duration", 10.0),
                "bundle_id": getattr(args, "bundle_id", None) or "",
                "pid": getattr(args, "pid", 0) or 0,
                "name": getattr(args, "name", "") or "",
            }
            if args.out_dir:
                body["out_dir"] = str(args.out_dir)
            if is_protected(body["udid"]):
                return {"ok": False, "error": PROTECTED_ERR_MSG, "returncode": 2, "blocked": True}
            return wb.xctrace_record(body)

        # Remaining operations need a concrete target UDID.
        if not udid:
            udid = DEFAULT_TEST_UDID
        if is_protected(udid) and op != "simctl":
            return {"ok": False, "error": PROTECTED_ERR_MSG, "returncode": 2, "blocked": True}

        if op == "boot" or op == "shutdown":
            return wb.tool(udid, op, {})

        if op == "screenshot":
            st, raw = wb.screenshot_bytes(udid, "png")
            if st != 200 or not raw or raw[:4] != b"\x89PNG":
                return {"ok": False, "error": f"screenshot failed HTTP {st}", "bytes": len(raw or b"")}
            out = Path(args.out).expanduser().resolve() if getattr(args, "out", None) else (
                XCROSS_ROOT / ".ultragamestudio" / "temp" / "sim_cli_shots" / f"sim_{udid[:8]}_{int(time.time())}.png"
            )
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(raw)
            res: dict[str, Any] = {"ok": True, "path": str(out), "bytes": len(raw), "udid": udid}
            if getattr(args, "fail_on_black", False):
                black, stats = _is_black_png(raw)
                res["blackCheck"] = {**stats, "isBlack": black}
                if black:
                    res["ok"] = False
                    res["error"] = "black_screen detected on screenshot"
            return res

        if op == "tap":
            if getattr(args, "label", None):
                return wb.rpc_json("POST", f"/devices/{urllib.parse.quote(udid)}/tap_label", body={"label": args.label}, timeout=30)
            if getattr(args, "point", None):
                x, y = _parse_pair(args.point)
            else:
                x = float(args.x if args.x is not None else 0.5)
                y = float(args.y if args.y is not None else 0.5)
            return wb.input_event(udid, {"type": "tap", "x": x, "y": y})

        if op == "swipe":
            if getattr(args, "from_pt", None):
                x1, y1 = _parse_pair(args.from_pt)
            else:
                x1, y1 = float(args.x1), float(args.y1)
            if getattr(args, "to_pt", None):
                x2, y2 = _parse_pair(args.to_pt)
            else:
                x2, y2 = float(args.x2), float(args.y2)
            return wb.input_event(udid, {
                "type": "swipe", "x1": x1, "y1": y1, "x2": x2, "y2": y2,
                "duration_ms": int(float(args.duration) * (1000 if float(args.duration) < 20 else 1)),
            }, timeout=30)

        if op == "type":
            txt = args.text
            body: dict[str, Any] = {"type": "text", "text": txt}
            if getattr(args, "method", None) == "keys":
                body["method"] = "keys"
            r = wb.input_event(udid, body, timeout=60)
            if r.get("usedPaste"):
                try:
                    wb.tool(udid, "tap_label", {"label": "允许粘贴"}, timeout=10)
                except Exception:
                    pass
            return r

        if op == "key":
            body = {"type": "key"}
            kv = args.key
            if str(kv).startswith("0x"):
                body["usage"] = int(kv, 16)
            elif str(kv).isdigit():
                body["usage"] = int(kv)
            else:
                body["key"] = kv
            if getattr(args, "modifiers", None):
                body["modifiers"] = [m.strip() for m in args.modifiers.split(",") if m.strip()]
            if getattr(args, "down", None) is not None:
                body["down"] = bool(args.down)
            last: dict[str, Any] = {}
            for _ in range(max(1, int(getattr(args, "repeat", 1) or 1))):
                last = wb.input_event(udid, body, timeout=20)
            return last

        if op == "button":
            bname = args.name
            bmap = {"lockscreen": "lock", "volumeup": "volume_up", "volumedown": "volume_down", "sidebutton": "side_button"}
            bname = bmap.get(bname, bname)
            return wb.input_event(udid, {"type": "button", "button": bname}, timeout=20)

        if op == "rotate":
            ori = args.orientation
            return wb.tool(udid, "rotate", {"orientation": ori}, timeout=30)

        if op == "appearance":
            return wb.tool(udid, "appearance", {"appearance": args.style}, timeout=20)

        if op == "ui-tree":
            r = wb.rpc_json("GET", f"/devices/{urllib.parse.quote(udid)}/ax", timeout=30)
            if getattr(args, "out", None):
                p = Path(args.out).expanduser().resolve()
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(r, indent=2, ensure_ascii=False), encoding="utf-8")
            nodes = _walk_nodes(r.get("children", r) if isinstance(r, dict) else r)
            if isinstance(r, dict) and "children" in r:
                nodes = _walk_nodes(r)
            labels = sorted({str(n.get("label")) for n in nodes if isinstance(n.get("label"), str) and n.get("label")})
            out = {"ok": bool(r.get("ok", True)) if isinstance(r, dict) else True, "nodeCount": len(nodes), "labels": labels[:400], "udid": udid}
            if getattr(args, "full", False):
                out["tree"] = r
            if args.out:
                out["path"] = str(Path(args.out).resolve())
            return out

        if op == "tap-label":
            return wb.rpc_json("POST", f"/devices/{urllib.parse.quote(udid)}/tap_label", body={"label": args.label}, timeout=30)

        if op == "element-at":
            return wb.rpc_json("POST", f"/devices/{urllib.parse.quote(udid)}/element_at", body={"x": float(args.x), "y": float(args.y)}, timeout=30)

        if op == "wait":
            timeout_s = float(getattr(args, "timeout", 30) or 30)
            deadline = time.monotonic() + timeout_s
            if getattr(args, "label", None):
                needle = args.label
                last_n = 0
                while time.monotonic() < deadline:
                    r = wb.rpc_json("GET", f"/devices/{urllib.parse.quote(udid)}/ax", timeout=20)
                    nodes = _walk_nodes(r)
                    last_n = len(nodes)
                    hits = [n for n in nodes if _node_matches(n, needle)]
                    if hits:
                        h = hits[0]
                        return {"ok": True, "matched": True, "label": needle, "node": {k: h.get(k) for k in ("label", "role", "frame", "x", "y", "w", "h")}, "nodeCount": last_n}
                    time.sleep(0.5)
                return {"ok": False, "matched": False, "error": f"label not found within {timeout_s}s: {needle}", "nodeCount": last_n}
            # default: settle on capture gen stability
            q = urllib.parse.quote(udid)
            prev_gen = None
            stable_since = time.monotonic()
            while time.monotonic() < deadline:
                r = wb.rpc_json("GET", f"/debug/capture?udid={q}", timeout=15)
                gen = r.get("gen")
                now = time.monotonic()
                if gen is not None and gen == prev_gen:
                    if now - stable_since >= float(getattr(args, "settle_sec", 1.0) or 1.0):
                        return {"ok": True, "settled": True, "gen": gen, "orientation": r.get("orientation"), "width": r.get("width"), "height": r.get("height")}
                else:
                    prev_gen = gen
                    stable_since = now
                time.sleep(0.4)
            return {"ok": False, "settled": False, "error": f"screen did not settle within {timeout_s}s"}

        if op == "launch":
            params = {
                "bundleId": args.bundle_id,
                "bundle_id": args.bundle_id,
                "waitForDebugger": bool(args.wait_for_debugger),
                "wait_for_debugger": bool(args.wait_for_debugger),
            }
            return wb.tool(udid, "launch", params, timeout=45)

        if op == "terminate":
            return wb.tool(udid, "terminate", {"bundleId": args.bundle_id, "bundle_id": args.bundle_id}, timeout=30)

        if op == "install":
            body = {
                "app_path": args.path,
                "udid": udid,
                "clean_install": bool(getattr(args, "clean_install", False)),
            }
            if getattr(args, "dsym", None):
                body["dsym_path"] = args.dsym
            return wb.sync_install(body)

        if op == "logs":
            if getattr(args, "reset", False):
                return wb.rpc_json("POST", f"/devices/{urllib.parse.quote(udid)}/logs/reset", body={}, timeout=20)
            since = int(getattr(args, "since", 0) or 0)
            r = wb.rpc_json("GET", f"/devices/{urllib.parse.quote(udid)}/logs?since={since}", timeout=20)
            entries = r.get("logs") or []
            limit = int(getattr(args, "limit", 200) or 200)
            if limit > 0:
                entries = entries[-limit:]
            return {"ok": bool(r.get("ok", True)), "logs": entries, "lastSeq": r.get("lastSeq"), "count": len(entries)}

        if op == "crashes":
            if getattr(args, "file", None):
                p = urllib.parse.quote(args.file, safe="")
                return wb.rpc_json("GET", f"/devices/{urllib.parse.quote(udid)}/crash_file?path={p}", timeout=20)
            return wb.rpc_json("GET", f"/devices/{urllib.parse.quote(udid)}/crashes", timeout=30)

        if op == "record":
            act = str(args.action).lower()
            if act == "start":
                return wb.tool(udid, "record", {}, timeout=30)
            r = wb.tool(udid, "record_stop", {}, timeout=30)
            if act == "fetch":
                st, raw, _ = wb.rpc_raw("GET", f"/devices/{urllib.parse.quote(udid)}/record_file", timeout=90)
                if st == 200 and raw:
                    out = Path(args.out).expanduser().resolve() if getattr(args, "out", None) else (
                        XCROSS_ROOT / ".ultragamestudio" / "temp" / "sim_cli_recordings" / f"rec_{udid[:8]}_{int(time.time())}.mp4"
                    )
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(raw)
                    r["localPath"] = str(out)
                    r["localBytes"] = len(raw)
                else:
                    r["fetchError"] = f"record_file HTTP {st}"
                    r["ok"] = False
            return r

        if op == "location":
            if args.clear:
                return wb.tool(udid, "location", {"op": "clear"}, timeout=20)
            if args.scenario:
                return wb.tool(udid, "location", {"op": "run", "scenario": args.scenario}, timeout=20)
            if args.lat is None or args.lon is None:
                return {"ok": False, "error": "--lat and --lon (or --clear/--scenario) required"}
            return wb.tool(udid, "location", {"op": "set", "lat": float(args.lat), "lon": float(args.lon)}, timeout=20)

        if op == "openurl":
            return wb.tool(udid, "openurl", {"url": args.url}, timeout=20)

        if op == "push":
            payload: Any = None
            if args.payload_file:
                payload = json.loads(Path(args.payload_file).read_text(encoding="utf-8"))
            elif args.payload:
                payload = json.loads(args.payload)
            else:
                payload = {"aps": {"alert": "xcross sim push"}}
            return wb.tool(udid, "push", {"bundleId": args.bundle_id, "payload": payload}, timeout=30)

        if op == "clipboard":
            if args.action == "get":
                return wb.tool(udid, "clipboard", {"op": "get"}, timeout=20)
            return wb.tool(udid, "clipboard", {"op": "set", "text": args.text or ""}, timeout=20)

        if op == "statusbar":
            params: dict[str, Any] = {"op": args.op}
            if args.time:
                params["time"] = args.time
            if args.battery is not None:
                params["battery"] = args.battery
                params["batteryLevel"] = args.battery
                params["batteryState"] = args.battery_state or "charged"
            if args.wifi_bars is not None:
                params["wifiBars"] = args.wifi_bars
            if args.cellular_bars is not None:
                params["cellularBars"] = args.cellular_bars
            return wb.tool(udid, "status_bar", params, timeout=20)

        if op == "faceid":
            return wb.tool(udid, "faceid", {"op": args.op}, timeout=20)

        if op == "shake":
            return wb.tool(udid, "shake", {}, timeout=20)

        if op == "memory-warning":
            return wb.tool(udid, "memory_warning", {}, timeout=20)

        if op == "privacy":
            return wb.tool(udid, "privacy", {
                "action": args.action, "op": args.action,
                "service": args.service, "bundleId": args.bundle_id or "", "bundle_id": args.bundle_id or "",
            }, timeout=30)

        if op == "contentsize":
            return wb.tool(udid, "content_size", {"value": args.value}, timeout=20)

        if op == "contrast":
            return wb.tool(udid, "increase_contrast", {"enabled": _parse_bool_str(args.value)}, timeout=20)

        if op == "cadebug":
            params = {}
            if args.option is not None:
                try:
                    params["option"] = int(args.option)
                except ValueError:
                    params["name"] = args.option
            params["enabled"] = _parse_bool_str(args.enabled)
            return wb.tool(udid, "cadebug", params, timeout=20)

        if op == "window":
            return wb.tool(udid, "window", {"op": args.op}, timeout=20)

        if op == "simctl":
            sim_args, extracted_udid = _clean_simctl_tokens(args.simctl_args or [])
            if extracted_udid:
                udid = extracted_udid
            if is_protected(udid) or any(is_protected(a) for a in sim_args):
                is_pure_list = bool(sim_args) and sim_args[0].lower() == "list"
                if not is_pure_list:
                    return {"ok": False, "error": PROTECTED_ERR_MSG, "returncode": 2, "blocked": True}
            if not sim_args:
                return {"ok": False, "error": "simctl arguments required (e.g. xcross sim simctl -- list devices)"}
            body_args = sim_args
            if udid and not is_protected(udid) and sim_args[0] in ("launch", "terminate", "install", "uninstall", "openurl", "push", "pbcopy", "pbpaste", "io", "ui", "status_bar"):
                body_args = [sim_args[0], udid, *sim_args[1:]]
            return wb.rpc_json("POST", "/tool", body={"tool": "simctl", "args": body_args}, timeout=60)

        if op == "debug-smoke":
            from build_manager import EventBus
            from debug_manager import DebugManager
            from sim_workbench import ensure_taskport_authorization

            du = udid or DEFAULT_TEST_UDID
            if is_protected(du):
                return {"ok": False, "error": PROTECTED_ERR_MSG, "returncode": 2, "blocked": True}
            import queue as _queue

            import sim_sync as _sim_sync

            pre = ensure_taskport_authorization(du, args.bundle_id or "")
            dsym_path = args.dsym_path
            if not dsym_path:
                cand = Path(args.app_path).parent / (Path(args.app_path).name + ".dSYM")
                if cand.is_dir():
                    dsym_path = str(cand)
            runs_out: list[dict[str, Any]] = []
            for idx in range(max(1, int(args.runs))):
                if args.bundle_id:
                    try:
                        _sim_sync.simctl(["terminate", du, args.bundle_id], timeout=20.0)
                    except Exception:
                        pass
                bus = EventBus()
                q = bus.subscribe()
                logs: list[str] = []
                dm = DebugManager(bus)
                proj_dir = args.project_dir or str(Path(args.file).resolve().parent)
                dm.set_project_dir(Path(proj_dir))
                dm.clear_breakpoints()
                dm.toggle_breakpoint(str(Path(args.file).resolve()), int(args.line), getattr(args, "condition", "") or "")
                body_req: dict[str, Any] = {
                    "mode": "sim-dap",
                    "udid": du,
                    "device_udid": du,
                    "app_path": args.app_path,
                    "bundle_id": args.bundle_id or "",
                    "project_dir": proj_dir,
                    "wait_for_debugger": True,
                    "stop_on_entry": False,
                }
                if dsym_path:
                    body_req["dsym_path"] = dsym_path
                sr = dm.start_session(body_req)
                st: dict[str, Any] = {}
                deadline = time.monotonic() + float(args.timeout)
                while time.monotonic() < deadline:
                    st = dm.get_state()
                    if st.get("status") in ("paused", "error", "exited"):
                        if st.get("status") != "paused":
                            break
                        if args.line and int(st.get("stopped_line") or 0) == int(args.line):
                            break
                    while True:
                        try:
                            ev = q.get_nowait()
                            if ev.get("event") == "debug_log":
                                logs.append(str((ev.get("data") or {}).get("line", "")).rstrip())
                        except _queue.Empty:
                            break
                    time.sleep(0.3)
                ok = (
                    sr.get("ok", False)
                    and st.get("status") == "paused"
                    and bool(st.get("variables"))
                    and bool(st.get("frames"))
                    and (int(st.get("stopped_line") or 0) == int(args.line) if args.line else True)
                )
                runs_out.append({
                    "run": idx + 1,
                    "ok": bool(ok),
                    "status": st.get("status"),
                    "stopped_file": st.get("stopped_file"),
                    "stopped_line": st.get("stopped_line"),
                    "stop_reason": st.get("stop_reason"),
                    "variablesCount": len(st.get("variables") or []),
                    "framesCount": len(st.get("frames") or []),
                    "registersCount": len(st.get("registers") or []),
                    **({} if ok else {"startResult": sr, "lastLogs": logs[-30:], "error": st.get("error")}),
                })
                dm.stop_session(terminate_debuggee=True)
                bus.unsubscribe(q)
                if args.bundle_id:
                    try:
                        _sim_sync.simctl(["terminate", du, args.bundle_id], timeout=20.0)
                    except Exception:
                        pass
            all_ok = bool(runs_out) and all(r["ok"] for r in runs_out)
            return {
                "ok": all_ok,
                "udid": du,
                "prewarmOk": pre.get("ok", False),
                "runs": runs_out,
                "passed": sum(1 for r in runs_out if r["ok"]),
                "total": len(runs_out),
                "error": "" if all_ok else "one or more debug smoke runs failed",
            }

        return {"ok": False, "error": f"unsupported xcross sim operation: {op}", "returncode": 2}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "command": f"xcross sim {op}"}
    finally:
        if wb is not None:
            try:
                wb.stop()
            except Exception:
                pass


def cmd_sim(args: Any) -> int:
    res = execute_sim(args)
    return _emit(res, bool(getattr(args, "json", False)))


def register_sim_parser(sub: Any, add_json_flag: Callable[[Any], None]) -> Any:
    p = sub.add_parser("sim", help="Live iOS Simulator control via Mac XCrossSimAgent (AVCC/HID/AX/logs/tools/xctrace)")
    ssub = p.add_subparsers(dest="sim_op", required=True)

    def _base(name: str, help_text: str, udid_arg: bool = True, aliases: list[str] | None = None):
        sp = ssub.add_parser(name, help=help_text, aliases=aliases or [])
        if udid_arg:
            sp.add_argument("-u", "--udid", default=None, help=f"Simulator UDID (default: {DEFAULT_TEST_UDID})")
        add_json_flag(sp)
        sp.set_defaults(func=cmd_sim)
        return sp

    _base("devices", "List simulator devices (read-only, protected flagged)", udid_arg=False, aliases=["list"])
    pe = _base("ensure", "Ensure SSH tunnel + Mac Agent are up", udid_arg=False)
    pe.add_argument("--deploy-if-missing", dest="deploy_if_missing", action="store_true", default=True)
    pe.add_argument("--no-deploy", dest="deploy_if_missing", action="store_false")
    _base("status", "Tunnel & Agent status + devices", udid_arg=False)
    _base("boot", "Boot simulator")
    _base("shutdown", "Shutdown simulator")

    ps = _base("screenshot", "Capture screenshot via IOSurface to local PNG")
    ps.add_argument("--out", default=None)
    ps.add_argument("--fail-on-black", action="store_true")

    pt = _base("tap", "Tap normalized (0..1) coordinates or label")
    pt.add_argument("--x", type=float, default=None)
    pt.add_argument("--y", type=float, default=None)
    pt.add_argument("--point", default=None, help="nx,ny")
    pt.add_argument("--label", default=None)

    psw = _base("swipe", "Swipe gesture")
    psw.add_argument("--x1", type=float, default=0.5)
    psw.add_argument("--y1", type=float, default=0.8)
    psw.add_argument("--x2", type=float, default=0.5)
    psw.add_argument("--y2", type=float, default=0.2)
    psw.add_argument("--from", dest="from_pt", default=None, help="x1,y1")
    psw.add_argument("--to", dest="to_pt", default=None, help="x2,y2")
    psw.add_argument("--duration", type=float, default=0.3, help="Seconds (<20) or milliseconds")

    pty_ = _base("type", "Type text (paste method by default, supports Chinese)")
    pty_.add_argument("text")
    pty_.add_argument("--method", choices=["paste", "keys"], default="paste")

    pk = _base("key", "Send HID key (e.g. enter, escape, a, 0x28)")
    pk.add_argument("key")
    pk.add_argument("--modifiers", default=None, help="Comma separated: cmd,shift,alt,ctrl")
    pk.add_argument("--down", type=_parse_bool_str, default=None)
    pk.add_argument("--repeat", type=int, default=1)

    pb = _base("button", "Hardware button: home, lock, side_button, app_switcher, volume_up...")
    pb.add_argument("name")

    pr = _base("rotate", "Rotate: portrait, landscape_right, landscape_left, upsidedown")
    pr.add_argument("orientation")

    pa = _base("appearance", "Set light/dark appearance")
    pa.add_argument("style", choices=["light", "dark"])

    put = _base("ui-tree", "Fetch accessibility tree", )
    put.add_argument("--out", default=None, help="Also write full JSON tree to path")
    put.add_argument("--full", action="store_true", help="Include full tree in stdout JSON")

    ptl = _base("tap-label", "Tap element by accessibility label")
    ptl.add_argument("label")

    pea = _base("element-at", "Hit-test element at normalized x,y")
    pea.add_argument("--x", type=float, required=True)
    pea.add_argument("--y", type=float, required=True)

    pw = _base("wait", "Wait for label to appear or screen to settle")
    pw.add_argument("--label", default=None)
    pw.add_argument("--settled", action="store_true")
    pw.add_argument("--timeout", type=float, default=30.0)
    pw.add_argument("--settle-sec", type=float, default=1.0)

    pl = _base("launch", "Launch app by bundle id")
    pl.add_argument("bundle_id")
    pl.add_argument("--wait-for-debugger", action="store_true")

    pt_ = _base("terminate", "Terminate app by bundle id")
    pt_.add_argument("bundle_id")

    pi = _base("install", "Install local .app or .ipa onto simulator (incremental sync)")
    pi.add_argument("path")
    pi.add_argument("--clean-install", action="store_true")
    pi.add_argument("--dsym", default=None)

    plg = _base("logs", "Fetch device/agent captured logs")
    plg.add_argument("--since", type=int, default=0)
    plg.add_argument("--limit", type=int, default=200)
    plg.add_argument("--reset", action="store_true")

    pc = _base("crashes", "List crash .ips reports or read one via --file")
    pc.add_argument("--file", default=None)

    prec = _base("record", "Screen recording: start | stop | fetch")
    prec.add_argument("action", choices=["start", "stop", "fetch"])
    prec.add_argument("--out", default=None)

    p_loc = _base("location", "Set GPS coordinate / clear / run scenario")
    p_loc.add_argument("--lat", type=float, default=None)
    p_loc.add_argument("--lon", type=float, default=None)
    p_loc.add_argument("--clear", action="store_true")
    p_loc.add_argument("--scenario", default=None)

    pou = _base("openurl", "Open URL / deep link")
    pou.add_argument("url")

    ppush = _base("push", "Send simulated remote push notification")
    ppush.add_argument("bundle_id")
    ppush.add_argument("--payload", default=None, help="JSON string")
    ppush.add_argument("--payload-file", default=None, help="Path to JSON payload file")

    pcp = _base("clipboard", "Clipboard get/set")
    pcp.add_argument("action", choices=["get", "set"])
    pcp.add_argument("--text", default=None)

    psb = _base("statusbar", "Status bar override / clear / list")
    psb.add_argument("--op", default="override", choices=["override", "clear", "list"])
    psb.add_argument("--time", default=None)
    psb.add_argument("--battery", type=int, default=None)
    psb.add_argument("--battery-state", default=None)
    psb.add_argument("--wifi-bars", type=int, default=None)
    psb.add_argument("--cellular-bars", type=int, default=None)

    pfid = _base("faceid", "Face ID: status, enroll, unenroll, match, fail")
    pfid.add_argument("op")

    _base("shake", "Shake gesture (Darwin notification)")
    _base("memory-warning", "Simulate memory warning")

    ppriv = _base("privacy", "Privacy permission grant/revoke/reset")
    ppriv.add_argument("action", choices=["grant", "revoke", "reset"])
    ppriv.add_argument("--service", default="all")
    ppriv.add_argument("--bundle-id", default=None)

    pcs = _base("contentsize", "Dynamic Type content size category (e.g. large, extra-large)")
    pcs.add_argument("value")

    pct = _base("contrast", "Increase contrast: on/off/enabled/disabled")
    pct.add_argument("value")

    pcd = _base("cadebug", "CA debug option toggle (index or color_blended)")
    pcd.add_argument("--option", default=None)
    pcd.add_argument("--enabled", default="true")

    pwin = _base("window", "Simulator host window: list / show / hide")
    pwin.add_argument("--op", default="list", choices=["list", "show", "hide"])

    psc = _base("simctl", "Raw xcrun simctl passthrough (protected UDID blocked except `list`)")
    psc.add_argument("simctl_args", nargs=argparse.REMAINDER)

    ppr = _base("profile", "xctrace Time Profiler recording and XML export", udid_arg=True)
    ppr.add_argument("--list-templates", action="store_true")
    ppr.add_argument("--template", default="Time Profiler")
    ppr.add_argument("--duration", type=float, default=10.0)
    ppr.add_argument("--bundle-id", default=None)
    ppr.add_argument("--pid", type=int, default=0)
    ppr.add_argument("--name", default=None)
    ppr.add_argument("--out-dir", default=None)

    pds = _base("debug-smoke", "Real lldb-dap breakpoint smoke on simulator")
    pds.add_argument("--app-path", required=True)
    pds.add_argument("--file", required=True)
    pds.add_argument("--line", type=int, required=True)
    pds.add_argument("--bundle-id", default=None)
    pds.add_argument("--project-dir", default=None)
    pds.add_argument("--runs", type=int, default=1)
    pds.add_argument("--timeout", type=float, default=60.0)
    pds.add_argument("--dsym-path", default=None)

    return p
