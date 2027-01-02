#!/usr/bin/env python3
"""
XCodeCross IDE Simulator Workbench backend service.

Bridges the IDE HTTP server and `xcross sim` CLI to the Mac-side XCrossSimAgent
through an IPv6-loopback SSH tunnel (SimTunnelManager), and coordinates
simulator DAP debugging (via DebugManager's SimDapDebugSession) with taskport
authorization pre-warming and xctrace performance recording.
"""

from __future__ import annotations

import atexit
import base64
import json
import os
import plistlib
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any

_IDE_DIR = Path(__file__).resolve().parent
if str(_IDE_DIR) not in sys.path:
    sys.path.insert(0, str(_IDE_DIR))

from sim_tunnel import (  # noqa: E402
    PROTECTED_UDID,
    SimTunnelManager,
    is_protected_udid,
    protected_error,
    ssh_exec,
)
import sim_sync  # noqa: E402

import shlex as _shlex_mod


def _shq(s: Any) -> str:
    return _shlex_mod.quote(str(s))


def _q(s: Any) -> str:
    return _shq(s)


def _out_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).decode("utf-8", "replace")
    return str(v)


XCROSS_ROOT = Path(__file__).resolve().parents[2]
DEVELOPER_DIR = "/Applications/Xcode.app/Contents/Developer"

# UDIDs belonging to other concurrent workflows that must not be touched by default.
OTHER_SESSION_UDIDS = {
    "A4C34B16-ACC7-4EB6-BC79-5F4D56899D2B",
    "CC15E30C-5406-462A-A379-3285F79869BF",
}

SIM_MODES = {"ios-sim-lldb", "sim-dap", "simulator", "ios-sim"}

_TASKPORT_CACHE_FILE = XCROSS_ROOT / ".ultragamestudio" / "temp" / "sim_taskport_auth.json"
_TASKPORT_VALID_SEC = 8 * 3600

_PREWARM_PY = r'''
import fcntl, json, os, pty, re, select, subprocess, sys, termios, time
udid = sys.argv[1]
prefer_bid = sys.argv[2] if len(sys.argv) > 2 else ""
env = dict(os.environ, DEVELOPER_DIR="/Applications/Xcode.app/Contents/Developer")

def run(args, timeout=20, inp=None):
    return subprocess.run(args, input=inp, capture_output=True, timeout=timeout, env=env)

raw = run(["/usr/bin/xcrun", "simctl", "listapps", udid], timeout=30).stdout
bids = []
try:
    pr = subprocess.run(["/usr/bin/plutil", "-convert", "json", "-o", "-", "-"], input=raw, capture_output=True, timeout=15)
    obj = json.loads(pr.stdout.decode("utf-8", "replace"))
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, dict) and str(v.get("ApplicationType", "User")) != "System":
                cbid = str(v.get("CFBundleIdentifier") or k)
                if not cbid.startswith("com.apple."):
                    bids.append(cbid)
except Exception:
    pass
if not bids:
    txt = raw.decode("utf-8", "replace")
    for m in re.finditer(r'^\s{4}"?([A-Za-z0-9][A-Za-z0-9._-]+)"?\s*=\s*\{', txt, re.M):
        b = m.group(1)
        if not b.startswith("com.apple.") and b not in bids:
            bids.append(b)

cand = []
if prefer_bid and not prefer_bid.startswith("com.apple."):
    cand.append(prefer_bid)
cand += [b for b in bids if b not in cand]
picked = ""
for b in cand[:12]:
    r = run(["/usr/bin/xcrun", "simctl", "get_app_container", udid, b, "app"], timeout=15)
    if r.returncode == 0:
        picked = b
        break
if not picked:
    print(json.dumps({"ok": False, "error": "no non-system app available on simulator for prewarm", "bids": bids[:10]}))
    sys.exit(2)

lr = run(["/usr/bin/xcrun", "simctl", "launch", udid, picked], timeout=25)
m = re.search(r":\s*(\d+)", lr.stdout.decode("utf-8", "replace"))
if lr.returncode != 0 or not m:
    print(json.dumps({"ok": False, "bundle_id": picked, "error": "launch failed: " + lr.stderr.decode("utf-8", "replace")[-300:]}))
    sys.exit(3)
pid = int(m.group(1))
time.sleep(1.5)

master, slave = pty.openpty()
def _pre():
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)

p = subprocess.Popen(["/usr/bin/xcrun", "lldb", "--no-lldbinit"], stdin=slave, stdout=slave, stderr=slave,
                     close_fds=True, preexec_fn=_pre, env=env)
os.close(slave)
buf = ""
stopped = False
t0 = time.time()
try:
    os.write(master, b"process attach -p %d\n" % pid)
    deadline = time.time() + 45.0
    while time.time() < deadline:
        r, _, _ = select.select([master], [], [], 0.5)
        if r:
            try:
                chunk = os.read(master, 65536).decode("utf-8", "replace")
            except OSError:
                break
            buf += chunk
            low = buf.lower()
            if "process %d stopped" % pid in low or ("stopped" in low and "stop reason" in low):
                stopped = True
                break
            if "error:" in low and ("attach" in low or "permission" in low or "not permitted" in low):
                time.sleep(0.5)
                break
    os.write(master, b"detach\n")
    time.sleep(0.8)
    os.write(master, b"quit\n")
    tq = time.time() + 8.0
    while time.time() < tq and p.poll() is None:
        r, _, _ = select.select([master], [], [], 0.3)
        if r:
            try:
                os.read(master, 65536)
            except OSError:
                break
    if p.poll() is None:
        p.kill()
finally:
    try:
        os.close(master)
    except OSError:
        pass
    run(["/usr/bin/xcrun", "simctl", "terminate", udid, picked], timeout=10)

low = buf.lower()
ok = stopped or ("detaching" in low and "error: failed to attach" not in low)
print(json.dumps({"ok": bool(ok), "bundle_id": picked, "pid": pid, "stopped": stopped, "tail": buf[-900:]}))
sys.exit(0 if ok else 4)
'''


def is_sim_mode(mode: Any) -> bool:
    return str(mode or "").strip().lower() in SIM_MODES


def extract_ipa_app(ipa_path: str | Path) -> Path:
    """Extract Payload/*.app from a local .ipa into a deterministic cache dir."""
    p = Path(str(ipa_path)).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f".ipa not found: {p}")
    import hashlib

    digest = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    dest_root = XCROSS_ROOT / ".ultragamestudio" / "temp" / "sim_ipa_extract" / digest.hexdigest()[:12]
    existing = sorted(dest_root.glob("Payload/*.app")) if dest_root.is_dir() else []
    if existing and existing[0].is_dir():
        return existing[0]
    dest_root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(p, "r") as zf:
        members = [
            n for n in zf.namelist()
            if n.startswith("Payload/") and not n.startswith("Payload/__MACOSX/")
            and "/_CodeSignature/" not in n
        ]
        apps = {n.split("/")[1] for n in members if len(n.split("/")) > 2 and n.split("/")[1].endswith(".app")}
        if not apps:
            apps = {
                n.split("/")[1] for n in zf.namelist()
                if n.startswith("Payload/") and len(n.split("/")) > 2 and n.split("/")[1].endswith(".app")
            }
        for app_name in sorted(apps):
            prefix = f"Payload/{app_name}/"
            for info in zf.infolist():
                if info.filename.startswith(prefix) and not info.is_dir():
                    zf.extract(info, dest_root)
    found = sorted(dest_root.glob("Payload/*.app"))
    if not found:
        raise ValueError(f"Payload/*.app not found inside {p.name}")
    return found[0]


def ensure_taskport_authorization(udid: str, bundle_id: str = "", force: bool = False, timeout: float = 100.0) -> dict[str, Any]:
    """Warm up securityd's shared system.privilege.taskport right via one PTY lldb session.

    securityd rule for system.privilege.taskport is group=_developer, shared=true,
    timeout=36000 (10h). One interactive PTY lldb attach caches the right for the
    whole user session, unlocking non-interactive lldb-dap / debugserver attaches.
    """
    if is_protected_udid(udid):
        return protected_error()
    if not udid:
        return {"ok": False, "error": "udid required for taskport authorization prewarm"}

    now = time.time()
    if not force and _TASKPORT_CACHE_FILE.is_file():
        try:
            data = json.loads(_TASKPORT_CACHE_FILE.read_text(encoding="utf-8"))
            if now - float(data.get("ts", 0)) < _TASKPORT_VALID_SEC:
                return {"ok": True, "cached": True, "ageSec": round(now - float(data.get("ts", 0)), 1), "bundle_id": data.get("bundle_id", "")}
        except Exception:
            pass

    code = _PREWARM_PY.encode("utf-8")
    import shlex

    cmd = f"/usr/bin/python3 - {shlex.quote(udid)} {shlex.quote(bundle_id or '')}"
    try:
        cp = sim_tunnel_run(cmd, timeout=timeout, stdin_bytes=code)
    except Exception as exc:
        return {"ok": False, "error": f"prewarm ssh failed: {exc}"}
    out = (cp.stdout or b"").decode("utf-8", "replace")
    res: dict[str, Any] = {}
    for ln in reversed(out.strip().splitlines()):
        ln = ln.strip()
        if ln.startswith("{") and ln.endswith("}"):
            try:
                res = json.loads(ln)
                break
            except Exception:
                pass
    if not res:
        res = {"ok": False, "error": f"prewarm rc={cp.returncode}", "rawTail": out[-600:]}
    if res.get("ok"):
        try:
            _TASKPORT_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            _TASKPORT_CACHE_FILE.write_text(
                json.dumps({"ts": now, "udid": udid, "bundle_id": res.get("bundle_id", "")}, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
    return res


def sim_tunnel_run(remote_cmd: str, timeout: float = 60.0, stdin_bytes: bytes | None = None):
    """Run a remote command over the canonical IPv6 SSH transport."""
    cp = ssh_exec(remote_cmd, timeout=timeout, stdin_data=stdin_bytes)
    return cp


class SimWorkbench:
    def __init__(self, app: Any = None) -> None:
        self.app = app
        self._tunnel: SimTunnelManager | None = None
        self._t_lock = threading.Lock()
        self._log_thread: threading.Thread | None = None
        self._log_stop = threading.Event()
        self._log_udid = ""
        self._traces: dict[str, dict[str, Any]] = {}
        self._dest_cache: tuple[float, dict[str, Any]] | None = None
        self._dest_lock = threading.Lock()
        self.http_base_url: str = ""
        self._sim_wins: dict[str, dict[str, Any]] = {}
        self._sim_win_lock = threading.RLock()
        self._sim_win_client_state: dict[str, dict[str, Any]] = {}
        atexit.register(self.stop)

    @property
    def tunnel(self) -> SimTunnelManager:
        with self._t_lock:
            if self._tunnel is None:
                self._tunnel = SimTunnelManager()
            return self._tunnel

    def stop(self) -> None:
        self.stop_logs_bridge()
        with self._t_lock:
            t = self._tunnel
            self._tunnel = None
        if t is not None:
            try:
                t.stop()
            except Exception:
                pass

    def _ensure_tunnel_obj(self) -> SimTunnelManager:
        t = self.tunnel
        alive = t.proc is not None and t.proc.poll() is None
        healthy = alive and bool(t._health(timeout=2.0)[0])
        if not healthy or not t.token:
            t.ensure_ready(deploy_if_missing=True, timeout_s=60)
        return t

    def ensure(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        if body.get("udid") and is_protected_udid(body.get("udid")):
            # ensure is a tunnel-level operation; udid is optional target hint.
            pass
        t = self.tunnel
        r = t.ensure_ready(
            deploy_if_missing=bool(body.get("deploy_if_missing", True)),
            timeout_s=float(body.get("timeout_s") or 60),
        )
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error") or "tunnel not ready", "url": "", "token": "", "devices": []}
        url = f"http://[::1]:{t.local_port}"
        devices = r.get("devices") if isinstance(r.get("devices"), list) else []
        if not devices:
            dres = t.rpc("GET", "/devices", timeout=15)
            if isinstance(dres, dict):
                devices = dres.get("devices") or (dres.get("data") if isinstance(dres.get("data"), list) else []) or []
        out = {
            "ok": True,
            "url": url,
            "token": t.token or r.get("token") or "",
            "port": int(t.local_port),
            "vnc_port": int(t.vnc_local_port),
            "vnc_url": f"http://[::1]:{t.vnc_local_port}",
            "devices": devices,
        }
        if body.get("start_logs_bridge") and body.get("udid"):
            self.start_logs_bridge(str(body["udid"]))
        return out

    def status(self) -> dict[str, Any]:
        t = self.tunnel
        alive = t.proc is not None and t.proc.poll() is None and bool(t._health(timeout=2.0)[0])
        devices: list[dict[str, Any]] = []
        agent_ok = False
        if alive and t.token:
            try:
                st, raw = t.rpc("GET", "/devices", timeout=8, raw=True)
                if st == 200 and raw:
                    parsed = json.loads(raw.decode("utf-8", "replace"))
                    if isinstance(parsed, list):
                        devices = parsed
                    elif isinstance(parsed, dict):
                        devices = parsed.get("devices") or []
                    agent_ok = True
            except Exception:
                agent_ok = False
        return {
            "ok": True,
            "running": alive,
            "ready": bool(agent_ok),
            "url": f"http://[::1]:{t.local_port}" if alive else "",
            "token": t.token if alive else "",
            "port": int(t.local_port) if alive else 0,
            "vnc_port": int(t.vnc_local_port) if alive else 0,
            "devices": devices,
            "protected_udid": PROTECTED_UDID,
            "activeLogBridgeUdid": self._log_udid if (self._log_thread and self._log_thread.is_alive()) else "",
        }

    @staticmethod
    def _body_udid(body: Any) -> str:
        if not isinstance(body, dict):
            return ""
        u = body.get("udid") or body.get("device_udid") or ""
        if not u and isinstance(body.get("device"), dict):
            u = body["device"].get("udid") or ""
        return str(u or "")

    def rpc_raw(self, method: str, path: str, body: Any = None, timeout: float = 45.0) -> tuple[int, bytes, str]:
        m = str(method or "GET").upper()
        p = str(path or "/")
        if not p.startswith("/"):
            p = "/" + p
        bu = self._body_udid(body)
        if is_protected_udid(bu) or PROTECTED_UDID.upper() in p.upper():
            if m not in ("GET", "HEAD") or "/devices/" in p.lower() or bu:
                return 403, json.dumps(protected_error()).encode("utf-8"), "application/json"
        t = self.tunnel
        try:
            st, content = t.rpc(m, p, body=body, timeout=timeout, raw=True)
        except Exception as exc:
            return 502, json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"), "application/json"
        ctype = "application/json; charset=utf-8"
        head = (content or b"").lstrip()[:1]
        if head not in (b"{", b"["):
            ctype = "application/octet-stream"
        return int(st or 0), content or b"", ctype

    def rpc_json(self, method: str, path: str, body: Any = None, timeout: float = 45.0) -> dict[str, Any]:
        st, raw, _ = self.rpc_raw(method, path, body=body, timeout=timeout)
        try:
            data = json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except Exception:
            data = {"raw": raw.decode("utf-8", "replace")[:4000] if raw else ""}
        if isinstance(data, list):
            return {"ok": st == 200, "status": st, "items": data, "data": data}
        if isinstance(data, dict):
            data.setdefault("status", st)
            return data
        return {"ok": False, "status": st, "raw": str(data)}

    def tool(self, udid: str, tool_name: str, params: dict[str, Any] | None = None, timeout: float = 60.0) -> dict[str, Any]:
        if is_protected_udid(udid):
            return protected_error()
        params = dict(params or {})
        params["udid"] = udid
        return self.rpc_json("POST", f"/devices/{urllib.parse.quote(udid)}/tools/{urllib.parse.quote(tool_name)}", body=params, timeout=timeout)

    def input_event(self, udid: str, payload: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        if is_protected_udid(udid):
            return protected_error()
        return self.rpc_json("POST", f"/devices/{urllib.parse.quote(udid)}/input", body=dict(payload), timeout=timeout)

    def screenshot_bytes(self, udid: str, fmt: str = "png") -> tuple[int, bytes]:
        if is_protected_udid(udid):
            return 403, json.dumps(protected_error()).encode("utf-8")
        fmt = "jpg" if fmt in ("jpg", "jpeg") else "png"
        st, raw, _ = self.rpc_raw("GET", f"/devices/{urllib.parse.quote(udid)}/screenshot.{fmt}", timeout=30.0)
        return st, raw

    def screenshot_png(self, udid: str) -> bytes:
        st, raw = self.screenshot_bytes(udid, "png")
        if st != 200 or not raw or raw[:4] != b"\x89PNG":
            raise RuntimeError(f"screenshot failed status={st} bytes={len(raw or b'')}")
        return raw

    def sync_install(self, body: dict[str, Any]) -> dict[str, Any]:
        udid = str(body.get("udid") or body.get("device_udid") or "").strip()
        if is_protected_udid(udid):
            return protected_error()
        if not udid:
            return {"ok": False, "error": "udid required"}
        raw_path = str(body.get("app_path") or body.get("path") or body.get("ipa") or "").strip()
        if not raw_path:
            return {"ok": False, "error": "app_path required"}
        p = Path(raw_path).expanduser()
        if not p.exists():
            return {"ok": False, "error": f"app_path not found: {raw_path}"}
        try:
            if p.suffix.lower() == ".ipa" or p.is_file():
                app_dir = extract_ipa_app(p)
            else:
                app_dir = p.resolve()
        except Exception as exc:
            return {"ok": False, "error": f"IPA extract failed: {exc}"}
        timeout_s = int(body.get("timeout_s") or 300)
        r = sim_sync.sync_app_to_sim(
            str(app_dir),
            udid,
            clean_install=bool(body.get("clean_install", False)),
            timeout_s=timeout_s,
            dsym_path=body.get("dsym_path"),
        )
        if isinstance(r, dict):
            r.setdefault("appDir", str(app_dir))
        return r

    def capture_frame(self, body: dict[str, Any]) -> dict[str, Any]:
        img = body.get("image") or body.get("data_url") or body.get("png_base64") or ""
        if not isinstance(img, str) or not img:
            return {"ok": False, "error": "image (data URL or base64) required"}
        if "," in img and img.strip().startswith("data:"):
            img = img.split(",", 1)[1]
        try:
            data = base64.b64decode(img, validate=False)
        except Exception as exc:
            return {"ok": False, "error": f"base64 decode failed: {exc}"}
        if not data:
            return {"ok": False, "error": "empty image bytes"}
        out_dir = XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_sim_shots"
        out_dir.mkdir(parents=True, exist_ok=True)
        udid = re.sub(r"[^A-Za-z0-9-]+", "", str(body.get("udid") or ""))[:12] or "sim"
        p = out_dir / f"sim_{udid}_{int(time.time() * 1000)}.png"
        p.write_bytes(data)
        return {
            "ok": True,
            "path": str(p),
            "bytes": len(data),
            "url": "/api/raw-file?path=" + urllib.parse.quote(str(p)),
        }

    def start_logs_bridge(self, udid: str) -> dict[str, Any]:
        if is_protected_udid(udid):
            return protected_error()
        if not udid:
            return {"ok": False, "error": "udid required"}
        self.stop_logs_bridge()
        self._log_stop.clear()
        self._log_udid = udid
        t = threading.Thread(target=self._log_loop, args=(udid, self._log_stop), name="sim-log-bridge", daemon=True)
        self._log_thread = t
        t.start()
        return {"ok": True, "udid": udid, "running": True}

    def stop_logs_bridge(self) -> dict[str, Any]:
        self._log_stop.set()
        th = self._log_thread
        self._log_thread = None
        self._log_udid = ""
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=2.0)
        return {"ok": True, "running": False}

    def _log_loop(self, udid: str, stop_ev: threading.Event) -> None:
        since = 0
        try:
            r = self.rpc_json("GET", f"/devices/{urllib.parse.quote(udid)}/logs?since=0", timeout=15)
            since = int(r.get("lastSeq") or r.get("nextSeq") or 0)
        except Exception:
            pass
        bus = getattr(self.app, "bus", None)
        while not stop_ev.is_set():
            try:
                r = self.rpc_json("GET", f"/devices/{urllib.parse.quote(udid)}/logs?since={since}", timeout=15)
                entries = r.get("logs") or r.get("entries") or []
                max_seq = int(r.get("lastSeq") or r.get("nextSeq") or since)
                for e in entries:
                    if not isinstance(e, dict):
                        continue
                    try:
                        es = int(e.get("seq") or 0)
                    except Exception:
                        es = 0
                    if es and es <= since:
                        continue
                    if es > since:
                        since = es
                    msg = str(e.get("message") or e.get("text") or e.get("msg") or "")
                    if not msg:
                        continue
                    if bus is not None:
                        try:
                            bus.publish("debug_log", {"line": msg.rstrip("\n") + "\n", "stream": "sim"})
                            bus.publish("sim_log", {"udid": udid, "entry": e})
                        except Exception:
                            pass
                if max_seq > since:
                    since = max_seq
            except Exception:
                pass
            stop_ev.wait(0.4)

    # ---------------- dSYM preparation for Windows cross-built Mach-O ----------------

    def ensure_mac_dsym(self, app_path: str, dsym_path: str | None = None, force: bool = False) -> dict[str, Any]:
        """Build a real dSYM on the Mac via native `xcrun dsymutil` for a Windows cross-built .app.

        Windows clang emits N_OSO stabs pointing at Windows .o / .a(member) paths. We mirror
        those referenced object/archive files to a Mac directory, remap the object prefix with
        `dsymutil --object-prefix-map` (ignoring timestamps), and download the resulting .dSYM
        next to the local .app so sim_sync uploads it and sim_debug can `target symbols add`.
        """
        app_dir = Path(app_path).expanduser().resolve()
        if not app_dir.is_dir() or app_dir.suffix.lower() != ".app":
            return {"ok": False, "error": f"app_path is not a .app directory: {app_path}"}
        try:
            plist = plistlib.loads((app_dir / "Info.plist").read_bytes())
        except Exception as exc:
            return {"ok": False, "error": f"cannot read Info.plist: {exc}"}
        exe_name = str(plist.get("CFBundleExecutable") or app_dir.stem)
        exe_file = app_dir / exe_name
        if not exe_file.is_file():
            return {"ok": False, "error": f"Mach-O executable missing: {exe_file}"}
        import hashlib

        exe_sha1 = hashlib.sha1(exe_file.read_bytes()).hexdigest()

        def _stamp_ok(cand: Path) -> bool:
            if force:
                return False
            try:
                sp = cand.parent / (cand.name + ".win_sha1")
                return sp.is_file() and sp.read_text(encoding="ascii").strip() == exe_sha1 and (cand / "Contents" / "Resources" / "DWARF" / exe_name).is_file()
            except Exception:
                return False

        explicit_dsym = Path(dsym_path).expanduser().resolve() if dsym_path else None
        if explicit_dsym and explicit_dsym.is_dir() and _stamp_ok(explicit_dsym):
            return {"ok": True, "localDsym": str(explicit_dsym), "alreadyLocal": True}
        if not explicit_dsym and not force:
            try:
                found = sim_sync._find_dsym_for_app(app_dir, None)
                if found and found.is_dir() and _stamp_ok(found):
                    return {"ok": True, "localDsym": str(found.resolve()), "alreadyLocal": True}
            except Exception:
                pass

        data = exe_file.read_bytes()

        objs: list[str] = []
        seen = set()
        for m in re.finditer(rb"[A-Za-z]:[\\/][^\x00\r\n()]+?\.(?:o|a)(?:\([^\x00)]+\))?", data):
            s = m.group(0).decode("utf-8", "replace")
            if "(" in s:
                s = s.split("(", 1)[0]
            norm_win = s.replace("/", "\\")
            if norm_win not in seen:
                seen.add(norm_win)
                objs.append(norm_win)
        if not objs:
            return {"ok": False, "error": "no N_OSO object references found in Mach-O (already stripped or has embedded DWARF?)"}

        import hashlib
        import shlex

        slug = sim_sync.make_slug(app_dir.stem) + "_" + hashlib.sha256(str(app_dir).encode()).hexdigest()[:8]
        remote_root = f"/Users/fengwei/Library/Application Support/xc_sim_objs/{slug}"
        remote_macho = f"{remote_root}/_macho/{exe_name}"
        remote_out = f"{remote_root}/out"
        remote_dsym = f"{remote_out}/{app_dir.name}.dSYM"

        upload_pairs: list[tuple[Path, str]] = []
        missing: list[str] = []
        place_map: dict[str, str] = {}
        for idx, w in enumerate(objs):
            lp = Path(w)
            flat_name = f"obj_{idx}{lp.suffix.lower() or '.o'}"
            if lp.is_file():
                upload_pairs.append((lp, f"flat/{flat_name}"))
                place_map[f"flat/{flat_name}"] = w
            else:
                missing.append(w)
        upload_pairs.append((exe_file, f"_macho/{exe_name}"))

        pre = ssh_exec(
            f"mkdir -p {_shq(remote_root + '/flat')} {_shq(remote_macho.rsplit('/', 1)[0])} {_shq(remote_out)} && rm -rf {_shq(remote_dsym)}",
            timeout=30,
        )
        if pre.returncode != 0:
            return {"ok": False, "error": f"remote obj mirror mkdir failed: {(pre.stderr or b'').decode('utf-8', 'replace')[-300:]}"}

        timeout_s = 120.0
        deadline = time.monotonic() + timeout_s
        try:
            sim_sync._upload_tar_tree(upload_pairs, "", remote_root, max(20.0, deadline - time.monotonic()))
        except Exception as exc:
            return {"ok": False, "error": f"object upload failed: {exc}"}

        pm_b64 = base64.b64encode(json.dumps(place_map).encode("utf-8")).decode("ascii")
        place_py = (
            f"import os,shutil,json,base64;root={json.dumps(remote_root)};"
            f"m=json.loads(base64.b64decode('{pm_b64}').decode('utf-8'));"
            "[(shutil.copyfile(os.path.join(root,k), os.path.join(root,v))) for k,v in m.items()]"
        )
        pr = ssh_exec(f"/usr/bin/python3 -c {_shq(place_py)}", timeout=30)
        if pr.returncode != 0:
            return {"ok": False, "error": f"literal .o placement failed: {(pr.stderr or b'').decode('utf-8', 'replace')[-300:]}"}

        dsym_cmd = (
            f"export DEVELOPER_DIR={DEVELOPER_DIR}; cd {_shq(remote_root)} && /usr/bin/xcrun dsymutil --arch arm64 "
            f"--no-object-timestamp --no-swiftmodule-timestamp "
            f"--oso-prepend-path {_shq(remote_root)} -o {_shq(remote_dsym)} {_shq(remote_macho)} 2>&1"
        )
        try:
            dcp = ssh_exec(dsym_cmd, timeout=90)
        except Exception as exc:
            return {"ok": False, "error": f"dsymutil ssh failed: {exc}"}
        dout = (dcp.stdout or b"").decode("utf-8", "replace")
        dwarf_remote = f"{remote_dsym}/Contents/Resources/DWARF/{exe_name}"
        chk = ssh_exec(f"test -s {_q(dwarf_remote)} && /usr/bin/du -sk {_q(dwarf_remote)}", timeout=20)
        if dcp.returncode != 0 or chk.returncode != 0:
            return {
                "ok": False,
                "error": f"dsymutil failed rc={dcp.returncode}",
                "dsymutilOutputTail": dout[-2500:],
                "missingObjects": missing[:10],
            }

        target_dsym = explicit_dsym if explicit_dsym is not None else (app_dir.parent / (app_dir.name + ".dSYM"))
        tar_cp = ssh_exec(
            f"/usr/bin/tar -C {_q(remote_out)} -czf - {_q(app_dir.name + '.dSYM')} 2>/dev/null",
            timeout=90,
        )
        if tar_cp.returncode != 0 or not tar_cp.stdout:
            return {"ok": False, "error": f"download .dSYM tar failed rc={tar_cp.returncode}"}
        import io as _io
        import shutil
        import tarfile

        target_dsym.parent.mkdir(parents=True, exist_ok=True)
        tmp_extract = target_dsym.parent / f"_extract_{int(time.time() * 1000)}"
        tmp_extract.mkdir(parents=True, exist_ok=True)
        try:
            with tarfile.open(fileobj=_io.BytesIO(tar_cp.stdout), mode="r:gz") as tf:
                tf.extractall(tmp_extract, filter="data")
            extracted = tmp_extract / (app_dir.name + ".dSYM")
            if not extracted.is_dir():
                return {"ok": False, "error": "extracted .dSYM bundle missing"}
            if target_dsym.exists():
                shutil.rmtree(target_dsym, ignore_errors=True)
            shutil.move(str(extracted), str(target_dsym))
        finally:
            shutil.rmtree(tmp_extract, ignore_errors=True)

        dwarf_local = target_dsym / "Contents" / "Resources" / "DWARF" / exe_name
        if dwarf_local.is_file():
            try:
                (target_dsym.parent / (target_dsym.name + ".win_sha1")).write_text(exe_sha1, encoding="ascii")
            except Exception:
                pass
        return {
            "ok": dwarf_local.is_file(),
            "localDsym": str(target_dsym),
            "localDwarf": str(dwarf_local) if dwarf_local.is_file() else "",
            "uploadedFiles": len(upload_pairs),
            "missingObjects": missing,
            "dsymutilTail": dout[-1500:],
        }

    # ---------------- debug orchestration ----------------

    def resolve_default_udid(self, preferred: str = "") -> str:
        if preferred:
            return preferred
        devs: list[dict[str, Any]] = []
        try:
            devs = sim_sync.list_sim_devices(timeout=20)
        except Exception:
            devs = []
        cands = [
            d for d in devs
            if not is_protected_udid(d.get("udid"))
            and str(d.get("udid") or "").upper() not in OTHER_SESSION_UDIDS
        ]
        def _rank(d: dict[str, Any]) -> tuple[int, int]:
            u = str(d.get("udid") or "").upper()
            booted = str(d.get("state") or "").lower() == "booted"
            name = str(d.get("name") or "")
            if u == "A25E5598-1470-4B0E-8B04-6DB6748FBDE7":
                r = 0
            elif name == "XCrossB2UE5":
                r = 1
            else:
                r = 2
            return (r, 0 if booted else 1)

        cands.sort(key=_rank)
        return str(cands[0].get("udid")) if cands else ""

    # ---------------- Xcode-style Run Destinations ----------------

    _DEST_SDK_BY_PLATFORM = {
        "iOS": "iphonesimulator",
        "tvOS": "appletvsimulator",
        "watchOS": "watchsimulator",
        "visionOS": "xrsimulator",
    }

    @staticmethod
    def _pick_default_sim_udid(sims: list[dict[str, Any]]) -> str:
        cands = [s for s in sims if not s.get("protected") and not s.get("busy_lane")]
        def _rank(s: dict[str, Any]) -> tuple[int, int]:
            u = str(s.get("udid") or "").upper()
            booted = str(s.get("state") or "").lower() == "booted"
            if u == "A25E5598-1470-4B0E-8B04-6DB6748FBDE7":
                r = 0
            elif s.get("name") == "XCrossB2UE5":
                r = 1
            else:
                r = 2
            return (r, 0 if booted else 1)
        cands.sort(key=_rank)
        return str(cands[0]["udid"]) if cands else ""

    def list_destinations(self, refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._dest_lock:
            if not refresh and self._dest_cache and (now - self._dest_cache[0]) < 3.0:
                return self._dest_cache[1]
        try:
            cp = sim_sync.simctl(["list", "-j", "devices", "runtimes", "devicetypes"], timeout=25.0)
        except Exception as exc:
            return {"ok": False, "error": f"simctl list exception: {exc}", "simulators": [], "devices": []}
        if getattr(cp, "returncode", 1) != 0:
            err = (_out_text(getattr(cp, "stderr", b"")) or _out_text(getattr(cp, "stdout", b""))).strip()
            return {"ok": False, "error": f"simctl list failed: {err[-500:]}", "simulators": [], "devices": []}
        try:
            data = json.loads(_out_text(getattr(cp, "stdout", b"")) or "{}")
        except Exception as exc:
            return {"ok": False, "error": f"simctl JSON parse failed: {exc}", "simulators": [], "devices": []}

        rt_map: dict[str, dict[str, Any]] = {}
        runtimes: list[dict[str, Any]] = []
        for r in data.get("runtimes") or []:
            if not isinstance(r, dict):
                continue
            rid = str(r.get("identifier") or "")
            plat = str(r.get("platform") or "")
            if not plat:
                for p in ("iOS", "tvOS", "watchOS", "visionOS"):
                    if p.lower() in (rid + " " + str(r.get("name") or "")).lower():
                        plat = p
                        break
            info = {
                "identifier": rid,
                "name": str(r.get("name") or plat or rid),
                "version": str(r.get("version") or ""),
                "platform": plat or "iOS",
                "isAvailable": bool(r.get("isAvailable", True)),
            }
            if rid:
                rt_map[rid] = info
            runtimes.append(info)

        sims: list[dict[str, Any]] = []
        for rk, items in (data.get("devices") or {}).items():
            rk_str = str(rk)
            rt = rt_map.get(rk_str, {})
            plat = rt.get("platform") or next(
                (p for p in ("iOS", "tvOS", "watchOS", "visionOS") if p.lower() in rk_str.lower()), "iOS"
            )
            sdk = self._DEST_SDK_BY_PLATFORM.get(plat, "iphonesimulator")
            for d in items or []:
                if not isinstance(d, dict) or d.get("isAvailable") is False:
                    continue
                udid = str(d.get("udid") or "").strip()
                if not udid:
                    continue
                name = str(d.get("name") or udid)
                dt_id = str(d.get("deviceTypeIdentifier") or "")
                dt_short = dt_id.split("SimDeviceType.")[-1] if dt_id else ""
                uu = udid.upper()
                sims.append({
                    "udid": udid,
                    "name": name,
                    "state": str(d.get("state") or "Shutdown"),
                    "stateNumber": d.get("stateNumber"),
                    "isAvailable": True,
                    "runtime": rk_str,
                    "runtime_name": rt.get("name") or f"{plat} {rt.get('version') or ''}".strip(),
                    "os_version": rt.get("version") or "",
                    "platform": plat,
                    "sdk": sdk,
                    "device_type": dt_id,
                    "device_type_name": dt_short,
                    "is_pad": ("ipad" in name.lower() or "ipad" in dt_id.lower()),
                    "protected": is_protected_udid(udid),
                    "busy_lane": uu in OTHER_SESSION_UDIDS,
                })

        counts: dict[str, int] = {}
        for s in sims:
            counts[s["name"]] = counts.get(s["name"], 0) + 1
        for s in sims:
            s["duplicate_name"] = counts[s["name"]] > 1
        sims.sort(key=lambda s: (s["name"], s["udid"].upper()))

        dts: list[dict[str, str]] = []
        for dt in data.get("devicetypes") or []:
            if not isinstance(dt, dict):
                continue
            did = str(dt.get("identifier") or "")
            if "iPhone-" in did or "iPad-" in did or "iPod" in did:
                dts.append({"identifier": did, "name": str(dt.get("name") or did.split("SimDeviceType.")[-1])})
        dts.sort(key=lambda x: x["name"])

        result = {
            "ok": True,
            "simulators": sims,
            "devices": sims,
            "runtimes": [r for r in runtimes if r["isAvailable"]],
            "device_types": dts,
            "default_udid": self._pick_default_sim_udid(sims),
            "protected_udid": PROTECTED_UDID,
            "host_arch": "arm64",
            "fetched_at": time.time(),
        }
        with self._dest_lock:
            self._dest_cache = (time.monotonic(), result)
        return result

    def ensure_booted(self, udid: str, timeout_s: float = 120.0, open_window: bool = False) -> dict[str, Any]:
        udid = str(udid or "").strip()
        if is_protected_udid(udid):
            return protected_error()
        if not udid:
            return {"ok": False, "error": "udid required"}
        cp = sim_sync.simctl(["boot", udid], timeout=60.0)
        if cp.returncode != 0:
            err = (_out_text(cp.stderr) + "\n" + _out_text(cp.stdout)).strip()
            if "booted" not in err.lower():
                return {"ok": False, "udid": udid, "error": f"simctl boot failed: {err[-400:]}", "rc": cp.returncode}
        bs = sim_sync.simctl(["bootstatus", udid, "-b"], timeout=max(30.0, float(timeout_s or 120.0)))
        if bs.returncode != 0:
            err = (_out_text(bs.stderr) + "\n" + _out_text(bs.stdout)).strip()
            return {"ok": False, "udid": udid, "error": f"simctl bootstatus failed: {err[-400:]}", "rc": bs.returncode}
        win_res = None
        if open_window:
            win_res = self.show_sim_window(udid)
        with self._dest_lock:
            self._dest_cache = None
        return {"ok": True, "udid": udid, "state": "Booted", "window": win_res}

    def show_sim_window(self, udid: str) -> dict[str, Any]:
        udid = str(udid or "").strip()
        if is_protected_udid(udid):
            return protected_error()
        if not udid:
            return {"ok": False, "error": "udid required"}
        cp = ssh_exec("/usr/bin/open -a Simulator --args -CurrentDeviceUDID " + _q(udid), timeout=20)
        if cp.returncode != 0:
            return {"ok": False, "udid": udid, "error": _out_text(cp.stderr).strip()[-300:] or "open Simulator failed"}
        return {"ok": True, "udid": udid}

    # ---------------- Detached local Simulator windows (Xcode Simulator.app style) ----------------

    _SIM_WIN_CHROME_H = 56.0

    def _sim_win_dir(self) -> Path:
        override = getattr(self, "_sim_win_dir_override", None)
        d = Path(override) if override else (XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_sim_windows")
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _resolve_http_base(self) -> str:
        if self.http_base_url:
            return self.http_base_url.rstrip("/")
        state = XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_state" / "server.json"
        try:
            if state.is_file():
                u = json.loads(state.read_text(encoding="utf-8")).get("url")
                if u:
                    return str(u).rstrip("/")
        except Exception:
            pass
        return "http://127.0.0.1:18765"

    @staticmethod
    def _win32_user32():
        if os.name != "nt":
            return None
        import ctypes

        u = ctypes.windll.user32
        u.IsWindow.argtypes = [ctypes.c_void_p]
        u.IsWindow.restype = ctypes.c_bool
        u.IsIconic.argtypes = [ctypes.c_void_p]
        u.IsIconic.restype = ctypes.c_bool
        u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
        u.PostMessageW.restype = ctypes.c_bool
        u.GetForegroundWindow.restype = ctypes.c_void_p
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        u.AttachThreadInput.argtypes = [ctypes.c_ulong, ctypes.c_ulong, ctypes.c_bool]
        u.BringWindowToTop.argtypes = [ctypes.c_void_p]
        u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        u.SetForegroundWindow.restype = ctypes.c_bool
        return u

    def _hwnd_alive(self, hwnd: Any) -> bool:
        u = self._win32_user32()
        if u is None or not hwnd:
            return False
        import ctypes

        try:
            return bool(u.IsWindow(ctypes.c_void_p(int(hwnd))))
        except Exception:
            return False

    def _focus_hwnd(self, hwnd: int) -> bool:
        u = self._win32_user32()
        if u is None or not self._hwnd_alive(hwnd):
            return False
        import ctypes

        try:
            if u.IsIconic(ctypes.c_void_p(hwnd)):
                u.ShowWindow(ctypes.c_void_p(hwnd), 9)
            else:
                u.ShowWindow(ctypes.c_void_p(hwnd), 5)
            fg = u.GetForegroundWindow()
            cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
            fg_tid = int(u.GetWindowThreadProcessId(ctypes.c_void_p(fg), None) or 0) if fg else 0
            tgt_tid = int(u.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), None) or 0)
            attached_fg = bool(fg_tid and fg_tid != cur_tid and u.AttachThreadInput(cur_tid, fg_tid, True))
            attached_tgt = bool(tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid and u.AttachThreadInput(cur_tid, tgt_tid, True))
            try:
                u.BringWindowToTop(ctypes.c_void_p(hwnd))
                u.SetForegroundWindow(ctypes.c_void_p(hwnd))
            finally:
                if attached_fg:
                    u.AttachThreadInput(cur_tid, fg_tid, False)
                if attached_tgt:
                    u.AttachThreadInput(cur_tid, tgt_tid, False)
            return True
        except Exception:
            return False

    @staticmethod
    def _work_area() -> tuple[int, int, int, int]:
        if os.name == "nt":
            try:
                import ctypes

                class RECT(ctypes.Structure):
                    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

                r = RECT()
                if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):
                    return (int(r.left), int(r.top), int(r.right), int(r.bottom))
            except Exception:
                pass
        return (0, 0, 1920, 1080)

    def _cached_sim_info(self, udid: str) -> dict[str, Any]:
        uu = str(udid).upper()
        with self._dest_lock:
            cache = self._dest_cache
            if cache and isinstance(cache[1], dict):
                for s in cache[1].get("simulators") or []:
                    if str(s.get("udid") or "").upper() == uu:
                        return s
        return {}

    def _prune_sim_windows(self) -> None:
        for key, info in list(self._sim_wins.items()):
            proc = info.get("proc")
            alive = self._hwnd_alive(info.get("hwnd"))
            if proc is not None and proc.poll() is not None and not alive:
                self._sim_wins.pop(key, None)
                self._sim_win_client_state.pop(key, None)
            elif not alive and proc is None:
                self._sim_wins.pop(key, None)
                self._sim_win_client_state.pop(key, None)

        state_dir = self._sim_win_dir()
        for sf in state_dir.glob("win_*.json"):
            try:
                body = json.loads(sf.read_text(encoding="utf-8"))
                hwnd = int(body.get("hwnd") or 0)
                pid = int(body.get("pid") or 0)
            except Exception:
                continue
            if hwnd <= 0 or not self._hwnd_alive(hwnd):
                continue
            known = any(int(v.get("hwnd") or 0) == hwnd for v in self._sim_wins.values())
            if known:
                continue
            udid = sf.stem[4:]
            meta_path = state_dir / f"meta_{udid}.json"
            meta: dict[str, Any] = {}
            try:
                if meta_path.is_file():
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
            real_udid = str(meta.get("udid") or udid)
            self._sim_wins[real_udid.upper()] = {
                "udid": real_udid,
                "pid": pid,
                "hwnd": hwnd,
                "name": meta.get("name") or body.get("title") or real_udid[:8],
                "os_version": meta.get("os_version") or "",
                "ratio": meta.get("ratio") or 0.461,
                "proc": None,
                "state_file": str(sf),
            }

    def open_sim_window(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = dict(body or {})
        udid = str(body.get("udid") or body.get("device_udid") or "").strip()
        if is_protected_udid(udid):
            return protected_error()
        if not udid:
            return {"ok": False, "bad_request": True, "error": "udid required"}
        if os.name != "nt":
            return {"ok": False, "error": "detached simulator windows are only supported on Windows"}

        key = udid.upper()
        focus = body.get("focus", True) is not False
        with self._sim_win_lock:
            self._prune_sim_windows()
            existing = self._sim_wins.get(key)
            if existing and self._hwnd_alive(existing.get("hwnd")):
                if focus:
                    self._focus_hwnd(int(existing["hwnd"]))
                return {
                    "ok": True,
                    "udid": existing.get("udid") or udid,
                    "hwnd": existing["hwnd"],
                    "pid": existing.get("pid"),
                    "already_open": True,
                }

        host_exe = _IDE_DIR / "bin" / "xcross-ide-host.exe"
        if not host_exe.is_file():
            return {"ok": False, "error": f"xcross-ide-host.exe not found at {host_exe}"}

        cached = self._cached_sim_info(udid)
        name = str(body.get("name") or cached.get("name") or f"Simulator {udid[:8]}")
        os_ver = str(body.get("os_version") or cached.get("os_version") or cached.get("version") or "")
        rt_name = str(body.get("runtime_name") or cached.get("runtime_name") or (f"iOS {os_ver}" if os_ver else "iOS"))
        is_pad = bool(body.get("is_pad") if "is_pad" in body else cached.get("is_pad"))
        ratio = float(body.get("ratio") or (0.70 if is_pad else 0.461))
        if not (0.2 <= ratio <= 2.5):
            ratio = 0.461

        wl, wt, wr, wb = self._work_area()
        work_w = max(640, wr - wl)
        work_h = max(480, wb - wt)
        screen_h = float(body.get("screen_height") or min(780.0, max(460.0, work_h - 120.0)))
        screen_w = screen_h * ratio
        win_w = int(round(screen_w))
        win_h = int(round(self._SIM_WIN_CHROME_H + screen_h))
        if win_h > work_h - 20:
            scale = (work_h - 20) / float(win_h)
            win_h = int(round(win_h * scale))
            win_w = int(round((win_h - self._SIM_WIN_CHROME_H) * ratio))
        win_w = max(240, win_w)
        win_h = max(360, win_h)

        with self._sim_win_lock:
            live_count = len(self._sim_wins)
            cascade = live_count % 6
            x = int(body.get("x")) if body.get("x") is not None else int(wr - win_w - 64 - cascade * 34)
            y = int(body.get("y")) if body.get("y") is not None else int(wt + max(16, (work_h - win_h) // 2 - 16) + cascade * 28)
            x = max(wl + 4, min(x, max(wl + 4, wr - win_w - 4)))
            y = max(wt + 4, min(y, max(wt + 4, wb - win_h - 4)))

            state_dir = self._sim_win_dir()
            udid_safe = re.sub(r"[^A-Za-z0-9-]+", "", udid)
            sf = state_dir / f"win_{udid_safe}.json"
            try:
                if sf.exists():
                    sf.unlink()
            except Exception:
                pass
            meta_path = state_dir / f"meta_{udid_safe}.json"
            meta_path.write_text(
                json.dumps({"udid": udid, "name": name, "os_version": os_ver, "ratio": ratio}, ensure_ascii=False),
                encoding="utf-8",
            )
            data_dir = state_dir / f"wv2_{udid_safe}"

            qs = urllib.parse.urlencode({
                "udid": udid,
                "name": name,
                "os": rt_name,
                "ratio": f"{ratio:.6f}",
                "is_pad": "1" if is_pad else "0",
            })
            base_url = self._resolve_http_base()
            url = f"{base_url}/sim-window.html?{qs}"

            cmd = [
                str(host_exe),
                "--url", url,
                "--title", f"{name} - {rt_name}",
                "--width", str(win_w),
                "--height", str(win_h),
                "--min-width", "240",
                "--min-height", "360",
                "--chrome-height", str(int(self._SIM_WIN_CHROME_H)),
                "--aspect", f"{ratio:.6f}",
                "--position", f"{x},{y}",
                "--data-dir", str(data_dir),
                "--state-file", str(sf),
            ]
            if body.get("always_on_top"):
                cmd.append("--always-on-top")
            icon = _IDE_DIR / "assets" / "xcross-ide.ico"
            if icon.is_file():
                cmd.extend(["--icon", str(icon)])

            child_env = dict(os.environ)
            base_args = str(child_env.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS") or "")
            tokens = [t for t in base_args.split() if not t.startswith("--remote-debugging-port")]
            if body.get("debug_cdp") or os.environ.get("XC_SIM_WIN_DEBUG_CDP") == "1":
                tokens.append("--remote-debugging-port=0")
            merged_args = " ".join(tokens).strip()
            if merged_args:
                child_env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = merged_args
            else:
                child_env.pop("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", None)
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(XCROSS_ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=child_env,
                    creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                )
            except Exception as exc:
                return {"ok": False, "error": f"failed to launch simulator window host: {exc}"}

            hwnd = 0
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if sf.is_file():
                    try:
                        st_info = json.loads(sf.read_text(encoding="utf-8"))
                        h = int(st_info.get("hwnd") or 0)
                        if h > 0 and self._hwnd_alive(h):
                            hwnd = h
                            break
                    except Exception:
                        pass
                if proc.poll() is not None:
                    return {"ok": False, "error": f"simulator window host exited early with code {proc.returncode}"}
                time.sleep(0.05)

            rec = {
                "udid": udid,
                "pid": proc.pid,
                "hwnd": hwnd,
                "name": name,
                "os_version": os_ver,
                "ratio": ratio,
                "proc": proc,
                "state_file": str(sf),
                "opened_at": time.time(),
            }
            with self._sim_win_lock:
                self._sim_wins[key] = rec
                self._sim_win_client_state.pop(key, None)

        if focus and hwnd:
            self._focus_hwnd(hwnd)
        return {
            "ok": True,
            "udid": udid,
            "hwnd": hwnd,
            "pid": proc.pid,
            "already_open": False,
            "name": name,
            "runtime_name": rt_name,
        }

    def list_sim_windows(self) -> dict[str, Any]:
        with self._sim_win_lock:
            self._prune_sim_windows()
            out = []
            now_ts = time.time()
            for info in self._sim_wins.values():
                uu = str(info.get("udid") or "").upper()
                cs = self._sim_win_client_state.get(uu) or {}
                cs_at = cs.get("at")
                cs_state = cs.get("state")
                opened_at = float(info.get("opened_at") or 0)
                if (
                    not isinstance(cs_at, (int, float))
                    or (now_ts - float(cs_at)) > 10.0
                    or (opened_at and float(cs_at) < opened_at - 1.0)
                ):
                    cs_state = None
                out.append({
                    "udid": info.get("udid"),
                    "pid": info.get("pid"),
                    "hwnd": info.get("hwnd"),
                    "name": info.get("name"),
                    "os_version": info.get("os_version") or "",
                    "ratio": info.get("ratio") or 0.461,
                    "protected": is_protected_udid(info.get("udid")),
                    "client_state": cs_state,
                    "client_state_at": float(cs_at) if (cs_state is not None and isinstance(cs_at, (int, float))) else None,
                })
            out.sort(key=lambda r: str(r.get("name") or ""))
            return {"ok": True, "windows": out}

    def focus_sim_window(self, udid: str) -> dict[str, Any]:
        udid = str(udid or "").strip()
        if is_protected_udid(udid):
            return protected_error()
        with self._sim_win_lock:
            self._prune_sim_windows()
            rec = self._sim_wins.get(udid.upper())
        if not rec or not self._hwnd_alive(rec.get("hwnd")):
            return self.open_sim_window({"udid": udid, "focus": True})
        ok = self._focus_hwnd(int(rec["hwnd"]))
        return {"ok": True, "udid": udid, "hwnd": rec["hwnd"], "focused": ok, "already_open": True}

    def close_sim_window(self, udid: str) -> dict[str, Any]:
        udid = str(udid or "").strip()
        with self._sim_win_lock:
            self._prune_sim_windows()
            rec = self._sim_wins.get(udid.upper())
            if not rec:
                return {"ok": True, "udid": udid, "closed": False}
            hwnd = int(rec.get("hwnd") or 0)
            u = self._win32_user32()
            closed = False
            if u is not None and hwnd and self._hwnd_alive(hwnd):
                import ctypes

                closed = bool(u.PostMessageW(ctypes.c_void_p(hwnd), 0x0010, ctypes.c_void_p(0), ctypes.c_void_p(0)))
        return {"ok": True, "udid": udid, "closed": closed}

    def save_sim_screenshot(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = dict(body or {})
        udid = str(body.get("udid") or "").strip()
        if is_protected_udid(udid):
            return protected_error()
        if not udid:
            return {"ok": False, "bad_request": True, "error": "udid required"}

        data: bytes | None = None
        img = body.get("image") or body.get("data_url") or ""
        if isinstance(img, str) and img:
            if "," in img and img.strip().startswith("data:"):
                img = img.split(",", 1)[1]
            try:
                data = base64.b64decode(img, validate=False)
            except Exception as exc:
                return {"ok": False, "error": f"base64 decode failed: {exc}"}
        if not data:
            st, raw = self.screenshot_bytes(udid, "png")
            if st != 200 or not raw or raw[:4] != b"\x89PNG":
                return {"ok": False, "error": f"screenshot failed (HTTP {st})"}
            data = raw

        name = re.sub(r'[\\/:*?"<>|]+', "_", str(body.get("name") or "iOS Simulator")).strip() or "iOS Simulator"
        stamp = time.strftime("%Y-%m-%d %H.%M.%S")
        desktop = Path.home() / "Desktop"
        out_dir = desktop if desktop.is_dir() else Path.home()
        out_path = out_dir / f"Simulator Screenshot - {name} - {stamp}.png"
        try:
            out_path.write_bytes(data)
        except Exception as exc:
            fallback = XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_sim_shots"
            fallback.mkdir(parents=True, exist_ok=True)
            out_path = fallback / f"sim_{udid[:8]}_{int(time.time() * 1000)}.png"
            out_path.write_bytes(data)
            return {"ok": True, "path": str(out_path), "bytes": len(data), "fallback": True, "warning": str(exc)}
        return {"ok": True, "path": str(out_path), "bytes": len(data), "name": out_path.name}

    def handle_windows_request(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = dict(body or {})
        action = str(body.get("action") or "open").strip().lower()
        if action == "list":
            return self.list_sim_windows()
        if action == "report_state":
            ru = str(body.get("udid") or "").strip()
            if not ru:
                return {"ok": False, "bad_request": True, "error": "udid required"}
            st_obj = body.get("state")
            if not isinstance(st_obj, dict):
                st_obj = {}
            self._sim_win_client_state[ru.upper()] = {"state": st_obj, "at": time.time()}
            return {"ok": True}
        if action == "open":
            return self.open_sim_window(body)
        udid = str(body.get("udid") or "").strip()
        if action == "focus":
            return self.focus_sim_window(udid)
        if action == "close":
            if not udid:
                return {"ok": False, "bad_request": True, "error": "udid required"}
            return self.close_sim_window(udid)
        if action == "screenshot":
            return self.save_sim_screenshot(body)
        if action == "reveal":
            p = str(body.get("path") or "").strip()
            if not p or not Path(p).exists():
                return {"ok": False, "bad_request": True, "error": "file not found"}
            if os.name == "nt":
                subprocess.Popen(["explorer", "/select,", p], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "path": p}
        return {"ok": False, "bad_request": True, "error": f"unsupported window action: {action}"}

    def destination_action(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = dict(body or {})
        action = str(body.get("action") or "boot").strip().lower()
        if action == "list":
            return self.list_destinations(refresh=bool(body.get("refresh", True)))
        if action == "create":
            name = str(body.get("name") or "").strip()
            dt = str(body.get("device_type") or body.get("deviceType") or "").strip()
            rt = str(body.get("runtime") or "").strip()
            if not name or not dt or not rt or any("\n" in x or "\r" in x or "\x00" in x for x in (name, dt, rt)):
                return {"ok": False, "bad_request": True, "error": "name, device_type, runtime are required"}
            cp = sim_sync.simctl(["create", name, dt, rt], timeout=60.0)
            with self._dest_lock:
                self._dest_cache = None
            if cp.returncode != 0:
                return {"ok": False, "error": _out_text(cp.stderr).strip()[-400:] or "simctl create failed"}
            return {"ok": True, "udid": _out_text(cp.stdout).strip(), "name": name}

        udid = str(body.get("udid") or body.get("device_udid") or "").strip()
        if is_protected_udid(udid):
            return protected_error()
        if not udid:
            return {"ok": False, "bad_request": True, "error": "udid required"}
        if action == "boot":
            return self.ensure_booted(
                udid,
                timeout_s=float(body.get("timeout_s") or 120.0),
                open_window=body.get("open_window", False) is True,
            )
        if action == "show_window":
            return self.show_sim_window(udid)
        if action == "shutdown":
            cp = sim_sync.simctl(["shutdown", udid], timeout=60.0)
            with self._dest_lock:
                self._dest_cache = None
            if cp.returncode != 0:
                err = (_out_text(cp.stderr) + "\n" + _out_text(cp.stdout)).strip()
                if "shutdown" not in err.lower():
                    return {"ok": False, "udid": udid, "error": f"simctl shutdown failed: {err[-400:]}", "rc": cp.returncode}
            return {"ok": True, "udid": udid, "state": "Shutdown"}
        return {"ok": False, "bad_request": True, "error": f"unsupported action: {action}"}

    def debug_start(self, body: dict[str, Any]) -> dict[str, Any]:
        if not is_sim_mode(body.get("mode")):
            body = dict(body)
            body.setdefault("mode", "sim-dap")
        body = dict(body)
        udid = str(body.get("udid") or body.get("device_udid") or "").strip()
        if is_protected_udid(udid):
            return protected_error()
        if not udid:
            udid = self.resolve_default_udid()
        if not udid:
            return {"ok": False, "error": "no non-protected simulator device available"}
        body["udid"] = udid
        if body.get("project_dir") is None and self.app is not None and getattr(self.app, "workspace", None) is not None:
            body["project_dir"] = str(self.app.workspace.project_dir)
        if not body.get("app_path") and not body.get("bundle_id") and self.app is not None:
            bstate = self.app.build_mgr.get_state()
            if bstate.get("last_output_app"):
                body["app_path"] = bstate["last_output_app"]
        if not body.get("app_path") and self.app is not None:
            bstate = self.app.build_mgr.get_state()
            if bstate.get("last_output_app") and not body.get("bundle_id"):
                body["app_path"] = bstate["last_output_app"]
        body.setdefault("wait_for_debugger", True)

        app_path = str(body.get("app_path") or body.get("appPath") or "").strip()
        if app_path and Path(app_path).is_dir() and not body.get("dsym_path"):
            try:
                dres = self.ensure_mac_dsym(app_path)
                if dres.get("ok") and dres.get("localDsym"):
                    body["dsym_path"] = dres["localDsym"]
                bus0 = getattr(self.app, "bus", None)
                if bus0 is not None:
                    try:
                        bus0.publish("debug_log", {"line": f"[sim-dap] dSYM prepare: {dres.get('localDsym') or dres.get('error')}\n", "stream": "meta"})
                    except Exception:
                        pass
            except Exception as exc:
                body["dsym_error"] = str(exc)

        bundle_id = str(body.get("bundle_id") or body.get("bundleId") or "").strip()
        pre = ensure_taskport_authorization(udid, bundle_id, force=bool(body.get("force_auth_prewarm")))
        bus = getattr(self.app, "bus", None)
        if bus is not None:
            msg = (
                f"[sim-dap] taskport authorization ready (cached={pre.get('cached', False)}, via={pre.get('bundle_id', '')})\n"
                if pre.get("ok")
                else f"[sim-dap] taskport prewarm note: {pre.get('error') or pre.get('tail', '')[:200]}\n"
            )
            try:
                bus.publish("debug_log", {"line": msg, "stream": "meta"})
            except Exception:
                pass
        return self.app.debug_mgr.start_session(body)

    # ---------------- xctrace recording ----------------

    def xctrace_templates(self) -> dict[str, Any]:
        cp = ssh_exec(
            f"export DEVELOPER_DIR={DEVELOPER_DIR}; /usr/bin/xcrun xctrace list templates 2>&1",
            timeout=45,
        )
        txt = (cp.stdout or b"").decode("utf-8", "replace")
        lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
        return {"ok": cp.returncode == 0, "templates": lines, "raw": txt[-8000:]}

    def xctrace_record(self, body: dict[str, Any]) -> dict[str, Any]:
        udid = str(body.get("udid") or body.get("device_udid") or "").strip()
        if is_protected_udid(udid):
            return protected_error()
        if not udid:
            return {"ok": False, "error": "udid required"}
        template = str(body.get("template") or "Time Profiler")
        duration_s = float(body.get("duration_s") or body.get("duration") or 10)
        duration_s = max(2.0, min(120.0, duration_s))
        pid = int(body.get("pid") or 0)
        bundle_id = str(body.get("bundle_id") or body.get("bundleId") or "").strip()
        name = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(body.get("name") or f"sim_{int(time.time())}"))

        def _q(s: Any) -> str:
            import shlex

            return shlex.quote(str(s))

        remote_trace = f"/tmp/{name}_{int(time.time())}.trace"
        steps: list[str] = []
        if pid <= 0 and bundle_id:
            lc = ssh_exec(
                f"export DEVELOPER_DIR={DEVELOPER_DIR}; /usr/bin/xcrun simctl launch {_q(udid)} {_q(bundle_id)}",
                timeout=30,
            )
            m = re.search(r":\s*(\d+)", (lc.stdout or b"").decode("utf-8", "replace"))
            if m:
                pid = int(m.group(1))
                steps.append(f"launched {bundle_id} pid={pid}")

        attach_part = f"--attach {_q(pid)}" if pid > 0 else "--all-processes"
        rec_cmd = (
            f"export DEVELOPER_DIR={DEVELOPER_DIR}; "
            f"rm -rf {_q(remote_trace)}; "
            f"/usr/bin/xcrun xctrace record --template {_q(template)} --device {_q(udid)} "
            f"{attach_part} --time-limit {duration_s:g}s --output {_q(remote_trace)} --no-prompt 2>&1"
        )
        try:
            cp = ssh_exec(rec_cmd, timeout=duration_s + 120)
        except Exception as exc:
            return {"ok": False, "error": f"xctrace record failed: {exc}"}
        rec_out = (cp.stdout or b"").decode("utf-8", "replace")

        local_root = Path(body.get("out_dir") or (XCROSS_ROOT / ".ultragamestudio" / "temp" / "sim_perf"))
        local_root.mkdir(parents=True, exist_ok=True)
        toc_xml_local = local_root / f"{name}_toc.xml"
        samples_xml_local = local_root / f"{name}_samples.xml"
        local_trace = local_root / os.path.basename(remote_trace)

        toc_cp = ssh_exec(
            f"export DEVELOPER_DIR={DEVELOPER_DIR}; /usr/bin/xcrun xctrace export --input {_q(remote_trace)} --toc 2>&1",
            timeout=90,
        )
        toc_xml_text = (toc_cp.stdout or b"").decode("utf-8", "replace")
        toc_xml_local.write_text(toc_xml_text, encoding="utf-8")

        schemas = re.findall(r'<table[^>]*\bschema="([^"]+)"', toc_xml_text)
        chosen_schema = ""
        for pref in ("time-profile", "time-profiler", "time-sample", "sample"):
            for sc in schemas:
                if pref in sc.lower():
                    chosen_schema = sc
                    break
            if chosen_schema:
                break
        if not chosen_schema and schemas:
            chosen_schema = schemas[0]

        samples_xml_text = ""
        if chosen_schema and toc_cp.returncode == 0:
            xpath = f'/trace-toc/run[@number="1"]/data/table[@schema="{chosen_schema}"]'
            exp_cp = ssh_exec(
                f"export DEVELOPER_DIR={DEVELOPER_DIR}; /usr/bin/xcrun xctrace export --input {_q(remote_trace)} "
                f"--xpath {_q(xpath)} --output /tmp/{name}_samples.xml && cat /tmp/{name}_samples.xml",
                timeout=90,
            )
            samples_xml_text = (exp_cp.stdout or b"").decode("utf-8", "replace")
            samples_xml_local.write_text(samples_xml_text, encoding="utf-8")

        # Pull the .trace bundle back to Windows via tar stream.
        trace_bytes = 0
        tar_cp = ssh_exec(
            f"/usr/bin/tar -C /tmp -czf - {_q(os.path.basename(remote_trace))} 2>/dev/null",
            timeout=120,
        )
        if tar_cp.returncode == 0 and tar_cp.stdout:
            import tarfile
            import io as _io

            try:
                with tarfile.open(fileobj=_io.BytesIO(tar_cp.stdout), mode="r:gz") as tf:
                    if local_trace.exists():
                        import shutil

                        shutil.rmtree(local_trace, ignore_errors=True)
                    tf.extractall(local_root, filter="data")
                if local_trace.exists():
                    trace_bytes = sum(f.stat().st_size for f in local_trace.rglob("*") if f.is_file())
            except Exception as exc:
                steps.append(f"trace extract warning: {exc}")
        ssh_exec(f"rm -rf {_q(remote_trace)} /tmp/{name}_samples.xml", timeout=20)

        summary = self._parse_xctrace_samples(samples_xml_text)
        ok = toc_cp.returncode == 0 and bool(toc_xml_text.strip())
        result = {
            "ok": ok,
            "name": name,
            "udid": udid,
            "template": template,
            "durationS": duration_s,
            "pid": pid,
            "bundleId": bundle_id,
            "schemas": schemas[:80],
            "chosenSchema": chosen_schema,
            "tocXmlPath": str(toc_xml_local),
            "samplesXmlPath": str(samples_xml_local) if samples_xml_text else "",
            "localTrace": str(local_trace) if local_trace.exists() else "",
            "traceBytes": trace_bytes,
            "summary": summary,
            "recordOutputTail": rec_out[-1200:],
            "steps": steps,
        }
        if not ok:
            result["error"] = f"xctrace export --toc failed rc={toc_cp.returncode}: {rec_out[-500:]}"
        self._traces[name] = result
        return result

    @staticmethod
    def _parse_xctrace_samples(xml_text: str) -> dict[str, Any]:
        if not xml_text:
            return {"rows": 0, "note": "no samples XML exported"}
        rows = len(re.findall(r"<row\b", xml_text))
        schemas = re.findall(r'<schema[^>]*\bname="([^"]+)"', xml_text)
        weights = [int(w) for w in re.findall(r'<weight[^>]*>(\d+)</weight>', xml_text)[:5000]]
        # Also catch format strings like <uint64 ...> or <formula> under weight column via generic fallback.
        if not weights:
            weights = [int(x) for x in re.findall(r'<value[^>]*>\s*(\d+)\s*</value>', xml_text)[:5000] if int(x) > 0]
        total_ns = sum(weights) if weights else 0
        return {
            "rows": rows,
            "schemaNames": schemas[:20],
            "parsedWeightCount": len(weights),
            "totalWeightNsSumOfFirstRows": total_ns,
            "note": "raw XML exported and kept alongside summary; time-profile table rows counted directly",
        }


__all__ = [
    "SimWorkbench",
    "is_sim_mode",
    "extract_ipa_app",
    "ensure_taskport_authorization",
    "SIM_MODES",
    "PROTECTED_UDID",
    "OTHER_SESSION_UDIDS",
]
