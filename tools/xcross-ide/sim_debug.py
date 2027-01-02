#!/usr/bin/env python3
"""lldb-dap over SSH debug session for iOS Simulator, compatible with IDE DebugManager state/SSE."""

from __future__ import annotations

import collections
import copy
import io
import json
import os
import plistlib
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import sim_sync
import sim_tunnel

PROTECTED_UDID = sim_tunnel.PROTECTED_UDID
assert len(PROTECTED_UDID) == 36
PROTECTED_ERR = "protected_udid"
assert PROTECTED_ERR == "protected_udid"

DEVELOPER_DIR = "/Applications/Xcode.app/Contents/Developer"
LLDB_DAP = DEVELOPER_DIR + "/usr/bin/lldb-dap"
XCRUN = "/usr/bin/xcrun"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SRC_EXTS = (".m", ".mm", ".h", ".c", ".cpp", ".cc", ".hpp", ".swift")

DEVTOOLS_HINT = (
    "LLDB attach failed (macOS developer mode / debug permission). "
    "On the Mac run once in Terminal: sudo DevToolsSecurity -enable"
)


class SimDebugError(RuntimeError):
    pass


class SimDebugTimeout(SimDebugError):
    pass


def is_protected_udid(udid: Any) -> bool:
    return sim_tunnel.is_protected_udid(udid)


def protected_error() -> dict[str, Any]:
    return {"ok": False, "error": PROTECTED_ERR}


def encode_dap_message(msg: dict[str, Any]) -> bytes:
    payload = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    return b"Content-Length: " + str(len(payload)).encode("ascii") + b"\r\n\r\n" + payload


def _parse_header_block(block: bytes) -> int:
    length = -1
    for line in block.split(b"\r\n"):
        if b":" not in line:
            continue
        k, v = line.split(b":", 1)
        if k.strip().lower() == b"content-length":
            length = int(v.strip())
    if length < 0:
        raise SimDebugError(f"DAP header missing Content-Length: {block!r}")
    return length


def feed_dap_bytes(buf: bytes, chunk: bytes) -> tuple[list[dict[str, Any]], bytes]:
    data = buf + chunk
    out: list[dict[str, Any]] = []
    while True:
        idx = data.find(b"\r\n\r\n")
        if idx < 0:
            break
        try:
            length = _parse_header_block(data[:idx])
        except ValueError as exc:
            raise SimDebugError(f"Invalid Content-Length: {exc}") from exc
        total = idx + 4 + length
        if len(data) < total:
            break
        body = data[idx + 4:total]
        data = data[total:]
        msg = json.loads(body.decode("utf-8"))
        if isinstance(msg, dict):
            out.append(msg)
    return out, data


def read_dap_message(stream: Any) -> dict[str, Any] | None:
    first = stream.readline()
    if not first:
        return None
    header_lines = [first]
    while True:
        line = stream.readline()
        if not line:
            raise SimDebugError("Unexpected EOF inside DAP headers")
        if line in (b"\r\n", b"\n"):
            break
        header_lines.append(line)
    length = _parse_header_block(b"\r\n".join(header_lines))
    chunks = []
    remaining = length
    while remaining > 0:
        piece = stream.read(remaining)
        if not piece:
            raise SimDebugError("Unexpected EOF inside DAP body")
        chunks.append(piece)
        remaining -= len(piece)
    body = b"".join(chunks)
    msg = json.loads(body.decode("utf-8"))
    if not isinstance(msg, dict):
        raise SimDebugError("DAP message must be a JSON object")
    return msg


def _posix(p: Any) -> str:
    s = str(p or "").replace("\\", "/")
    return re.sub(r"/{2,}", "/", s)


def is_system_source(path: str) -> bool:
    p = _posix(path).lower()
    if not p:
        return False
    if p.startswith(("/usr/", "/system/", "/library/developer", "/library/apple", "/applications/xcode")):
        return True
    if ".sdk/" in p and ("/usr/include" in p or "/system/library/" in p):
        return True
    if p.endswith(".sdk/usr/include") or "/sdk/usr/lib/" in p:
        return True
    return False



def _local_win_path(path_str: str) -> str:
    s = path_str.replace("/", "\\")
    if s.startswith("\\\\"):
        return "\\\\" + s.lstrip("\\")
    return s


def _join_local(local_prefix: str, rel_posix: str) -> str:
    if re.match(r"^[A-Za-z]:", local_prefix) or local_prefix.startswith("\\\\"):
        base = _local_win_path(local_prefix).rstrip("\\")
        return base + "\\" + _local_win_path(rel_posix).lstrip("\\")
    return local_prefix.rstrip("/") + "/" + rel_posix.lstrip("/")


def _mapping_pairs(*maps: dict[str, str] | None) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for m in maps:
        if not isinstance(m, dict):
            continue
        for k, v in m.items():
            if isinstance(k, str) and isinstance(v, str) and k and v:
                kp, vp = _posix(k), _posix(v)
                pairs.append((kp, vp))
                pairs.append((vp, kp))
    pairs.sort(key=lambda kv: -len(kv[0]))
    return pairs


def map_source_path(
    raw_path: str,
    project_root: str,
    mac_src_root: str = "",
    source_map: dict | None = None,
    path_mapping: dict | None = None,
    owner_fallback=None,
) -> str:
    if not raw_path:
        return raw_path
    raw_p = Path(raw_path)
    try:
        if raw_p.is_file():
            return str(raw_p.resolve())
    except OSError:
        pass
    rp = _posix(raw_path)
    rl = rp.lower()
    for rem, loc in _mapping_pairs(source_map, path_mapping):
        rl_rem = rem.rstrip("/")
        if rl_rem and (rl == rl_rem.lower() or rl.startswith(rl_rem.lower() + "/")):
            tail = rp[len(rl_rem):].lstrip("/")
            cand = _join_local(loc, tail)
            try:
                if Path(cand).is_file():
                    return str(Path(cand).resolve())
            except OSError:
                pass
    if mac_src_root and project_root:
        msr = _posix(mac_src_root).rstrip("/")
        if rl.startswith(msr.lower() + "/"):
            rel = rp[len(msr):].lstrip("/")
            cand = Path(project_root) / Path(rel)
            try:
                if cand.is_file():
                    return str(cand.resolve())
            except OSError:
                pass
    if project_root and raw_path.lower().endswith(SRC_EXTS):
        parts = [x for x in rp.split("/") if x]
        max_n = min(len(parts), 7)
        for n in range(max_n, 1, -1):
            rel = "/".join(parts[-n:])
            cand = Path(project_root) / Path(rel)
            try:
                if cand.is_file():
                    return str(cand.resolve())
            except OSError:
                continue
    if callable(owner_fallback):
        try:
            fb = owner_fallback(raw_path)
            if fb:
                return str(fb)
        except Exception:
            pass
    return raw_path


def map_local_to_mac(
    local_file: str,
    project_root: str,
    mac_src_root: str,
    source_map: dict | None = None,
    path_mapping: dict | None = None,
) -> str:
    lp = _posix(local_file)
    ll = lp.lower()
    for m in (path_mapping, source_map):
        if not isinstance(m, dict):
            continue
        items = sorted(m.items(), key=lambda kv: -len(str(kv[0])))
        for k, v in items:
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            for local_side, mac_side in ((k, v), (v, k)):
                lnorm = _posix(local_side).rstrip("/")
                mnorm = _posix(mac_side).rstrip("/")
                if lnorm and (ll == lnorm.lower() or ll.startswith(lnorm.lower() + "/")):
                    tail = lp[len(lnorm):].lstrip("/")
                    return mnorm + "/" + tail
    if project_root and mac_src_root:
        pr = _posix(project_root).rstrip("/")
        if ll == pr.lower() or ll.startswith(pr.lower() + "/"):
            rel = lp[len(pr):].lstrip("/")
            return _posix(mac_src_root).rstrip("/") + "/" + rel
    return lp



def _looks_win(p: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:", p)) or p.startswith("\\\\")


def _norm_cmp(p: str) -> str:
    return _posix(p).rstrip("/").lower()


def infer_compile_source_map(
    comp_dirs: list[str],
    src_paths: list[str],
    project_dir: str,
    mac_src_root: str,
    rel_files: list[str],
) -> dict[str, str]:
    result: dict[str, str] = {}
    if not mac_src_root:
        return result
    msr = _posix(mac_src_root).rstrip("/")
    pr_norm = _norm_cmp(project_dir)
    pr_name = _posix(project_dir).rstrip("/").split("/")[-1].lower()
    pr_tail2 = "/".join(_posix(project_dir).rstrip("/").split("/")[-2:]).lower()
    for cd in comp_dirs or []:
        if not cd or not isinstance(cd, str):
            continue
        clean = cd.strip().strip('"').strip("'").rstrip("/")
        cn = _norm_cmp(clean)
        if not cn or cn.startswith("/usr/") or cn.startswith("/library/"):
            continue
        c_base = clean.replace("\\", "/").split("/")[-1].lower()
        if (pr_name and c_base == pr_name) or (pr_tail2 and cn.endswith(pr_tail2)):
            result[clean] = msr
            result[_posix(clean)] = msr
            if _looks_win(clean):
                result[_posix(clean).replace("/", "\\")] = msr
    by_base: dict[str, list[str]] = {}
    for rel in rel_files or []:
        r = _posix(rel).strip("/")
        if not r:
            continue
        bn = r.split("/")[-1].lower()
        by_base.setdefault(bn, []).append(r)
    for sp_raw in src_paths or []:
        if not sp_raw or not isinstance(sp_raw, str):
            continue
        sp = sp_raw.strip().strip('"').strip("'").replace("\\", "/")
        bn = sp.split("/")[-1].lower()
        for rel in by_base.get(bn, []):
            sp_l = sp.lower()
            rl = rel.lower()
            if len(rel.split("/")) > 1 and not (sp_l.endswith("/" + rl) or sp_l == rl):
                continue
            if len(rel.split("/")) == 1 and not sp_l.endswith(bn):
                continue
            cut = len(sp) - len(rel)
            prefix = sp[:cut].rstrip("/")
            if not prefix or prefix.lower().startswith(("/usr/", "/system/")):
                continue
            result[prefix] = msr
            if _looks_win(prefix):
                result[prefix.replace("/", "\\")] = msr
    return result


def _scan_dwarf_prefixes(program: str) -> dict[str, list[str]]:
    code = r'''
import json, os, re, subprocess, sys
prog = sys.argv[1]
comp_dirs, src_paths = [], []
env = dict(os.environ, DEVELOPER_DIR="/Applications/Xcode.app/Contents/Developer")
unesc = lambda s: s.replace("\\\\", "\\")
try:
    p = subprocess.Popen(["/usr/bin/xcrun", "dwarfdump", "--debug-info", prog], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    buf = b""
    while len(buf) < 4194304:
        chunk = p.stdout.read(65536)
        if not chunk:
            break
        buf += chunk
    p.kill()
    p.communicate(timeout=5)
    txt = buf.decode("utf-8", errors="ignore")
    for m in re.finditer(r'DW_AT_comp_dir[^\n]*?"([^"\n]+)"', txt):
        v = unesc(m.group(1))
        if v and v not in comp_dirs:
            comp_dirs.append(v)
    for m in re.finditer(r'include_directories\[\s*\d+\]\s*=\s*"([^"]+)"', txt):
        v = unesc(m.group(1))
        if v and v not in comp_dirs:
            comp_dirs.append(v)
    for m in re.finditer(r'DW_AT_name\s*\(\s*"([^"]+?\.(?:mm|m|cpp|cc|c|cxx))"\s*\)', txt):
        v = unesc(m.group(1))
        if not v.startswith(("/usr/", "/System/", "/Library/", "/Applications/")) and v not in src_paths:
            src_paths.append(v)
    for m in re.finditer(r'((?:[A-Za-z]:)?/[^"\s]+?\.(?:mm|m|cpp|cc|c|cxx))', txt):
        v = unesc(m.group(1))
        if not v.startswith(("/usr/", "/System/", "/Library/", "/Applications/")) and v not in src_paths:
            src_paths.append(v)
except Exception:
    pass
print(json.dumps({"comp_dirs": comp_dirs[:200], "src_paths": src_paths[:1200]}))
'''
    cp = sim_sync.ssh_run(f"/usr/bin/python3 - {sim_tunnel.shq(program)}", timeout=45, input_bytes=code.encode("utf-8"))
    if cp.returncode != 0:
        return {"comp_dirs": [], "src_paths": []}
    return sim_sync._extract_last_json((cp.stdout or b"").decode("utf-8", errors="replace"))


class SimDapDebugSession:
    def __init__(self, owner, bus, project_root: str, build_manager=None):
        self.owner = owner
        self.mgr = owner
        self.bus = bus if bus is not None else getattr(owner, "bus", None)
        self.project_root = str(project_root or "")
        self.build_manager = build_manager if build_manager is not None else getattr(owner, "build_manager", None)
        self.state = getattr(owner, "state", {}) if owner is not None else {}
        if owner is not None and not hasattr(owner, "state"):
            owner.state = self.state
        self.breakpoints = getattr(owner, "breakpoints", []) if owner is not None else []
        self._project_dir = self.project_root
        self._proc: subprocess.Popen | None = None
        self._launch_proc: subprocess.Popen | None = None
        self.info: dict[str, Any] = {
            "remote_pid": 0,
            "remote_program": "",
            "mac_src_root": "",
            "bundle_id": "",
            "udid": "",
        }
        self.last_error: str | None = None
        self.current_frame_id: int | None = None
        self.current_thread_id: int | None = None
        self.write_lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._seq_lock = threading.Lock()
        self._seq = 0
        self._pending: dict[int, dict[str, Any]] = {}
        self._pending_lock = threading.Lock()
        self.event_queue: queue.Queue = queue.Queue()
        self._stop_event = threading.Event()
        self._stopping = False
        self._configured = False
        self._initialized_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._start_thread: threading.Thread | None = None
        self._run_id = 0
        self._bp_sources: set[str] = set()
        self._last_stopped_event_body: dict | None = None
        self._last_stopped_at = 0.0
        self._initial_continue_done = False
        self._perm_hint_sent = False
        self._stderr_tail: collections.deque = collections.deque(maxlen=200)
        self._source_map: dict[str, str] = {}
        self._path_mapping: dict[str, str] = {}
        self._effective_source_map: dict[str, str] = {}
        self._mac_src_root = ""
        self._bundle_id = ""
        self._app_path = ""
        self._remote_program = ""
        self._req: dict[str, Any] = {}
        self._fallback_bp_done = False
        self._remote_dsym_dwarf = ""


    def get_state_payload(self) -> dict[str, Any]:
        st = None
        getter = getattr(self.owner, "get_state", None)
        if callable(getter):
            try:
                st = getter()
            except Exception:
                st = None
        if isinstance(st, dict):
            out = copy.deepcopy(st)
        else:
            try:
                out = json.loads(json.dumps(self.state, default=str))
            except Exception:
                out = dict(self.state or {})
        bps = getattr(self.owner, "breakpoints", None)
        if bps is None:
            bps = self.breakpoints
        if not isinstance(bps, list):
            bps = list(bps or [])
        out["breakpoints"] = copy.deepcopy(bps)
        return out

    def get_state(self) -> dict[str, Any]:
        return self.get_state_payload()

    def _publish_state(self) -> None:
        if self.bus is None:
            return
        try:
            self.bus.publish("debug_state", self.get_state_payload())
        except Exception:
            pass

    def _log(self, text: Any, stream: str = "meta") -> None:
        if self.bus is None:
            return
        line = str(text or "")
        if not line.endswith("\n"):
            line += "\n"
        try:
            self.bus.publish("debug_log", {"line": line, "stream": stream})
        except Exception:
            pass

    def _map_to_local_file(self, filename: str) -> str:
        if not filename or is_system_source(filename):
            return filename or ""
        fb = getattr(self.owner, "_map_to_local_file", None)
        mapped = map_source_path(
            filename or "",
            self._project_dir or self.project_root,
            self._mac_src_root,
            self._source_map,
            self._path_mapping,
            fb if callable(fb) else None,
        )
        return mapped

    def _map_frame(self, frame: dict[str, Any], idx: int, chosen_id: Any = None) -> dict[str, Any]:
        src = frame.get("source") or {}
        raw_file = src.get("path") or src.get("name") or ""
        local_file = self._map_to_local_file(raw_file) if raw_file else ""
        module = frame.get("moduleName") or ""
        if not module and isinstance(frame.get("module"), str):
            module = frame.get("module")
        if not module:
            src_p = _posix(raw_file)
            module = src_p.split("/")[-1] if src_p else ""
        if chosen_id is not None:
            active = bool(frame.get("id") == chosen_id)
        else:
            active = (idx == 0)
        return {
            "index": int(idx),
            "id": frame.get("id"),
            "addr": str(frame.get("instructionPointerReference") or ""),
            "module": str(module) if module else "",
            "func": frame.get("name") or "",
            "file": local_file,
            "display_file": (Path(_posix(raw_file)).name if raw_file else (Path(local_file).name if local_file else "")),
            "line": int(frame.get("line") or 0),
            "active": active,
            "column": int(frame.get("column") or 0),
        }

    def _request(self, command: str, arguments: dict | None = None, timeout: float = 15.0) -> dict[str, Any]:
        with self._seq_lock:
            self._seq += 1
            seq = int(self._seq)
        ev = threading.Event()
        entry = {"event": ev, "response": None}
        with self._pending_lock:
            self._pending[seq] = entry
        msg = {"seq": seq, "type": "request", "command": command, "arguments": arguments or {}}
        try:
            self._send_message(msg)
        except Exception as exc:
            with self._pending_lock:
                self._pending.pop(seq, None)
            self.last_error = str(exc)
            if isinstance(exc, SimDebugError):
                raise
            raise SimDebugError(f"Failed to send DAP {command}: {exc}") from exc
        if not ev.wait(float(timeout)):
            with self._pending_lock:
                self._pending.pop(seq, None)
            err = SimDebugTimeout(f"DAP request '{command}' timed out after {timeout}s")
            self.last_error = str(err)
            raise err
        resp = entry.get("response") or {"success": False, "command": command, "message": "no response (session closed)"}
        return resp

    def _expect_ok(self, response: dict[str, Any], label: str = "") -> dict[str, Any]:
        if not isinstance(response, dict) or not response.get("success"):
            msg = str((response or {}).get("message") or "request failed")
            err = SimDebugError(f"{label}: {msg}" if label else msg)
            err.body = (response or {}).get("body")  # type: ignore[attr-defined]
            raise err
        body = response.get("body")
        return body if isinstance(body, dict) else {}


    def _send_message(self, msg: dict[str, Any]) -> None:
        data = encode_dap_message(msg)
        with self.write_lock:
            proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                raise SimDebugError("lldb-dap process stdin is not available")
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except OSError as exc:
                self.last_error = f"stdin write failed: {exc}"
                raise SimDebugError(self.last_error) from exc

    def _fail_all_pending(self, reason: str) -> None:
        with self._pending_lock:
            entries = list(self._pending.values())
            self._pending.clear()
        for entry in entries:
            entry["response"] = {"success": False, "message": reason}
            entry["event"].set()

    def _reader_loop(self, proc: subprocess.Popen, run_id: int) -> None:
        stream = proc.stdout
        if stream is None:
            return
        read_fn = getattr(stream, "read1", None) or stream.read
        buf = b""
        try:
            while not self._stop_event.is_set() and self._run_id == run_id:
                try:
                    chunk = read_fn(65536)
                except (OSError, ValueError):
                    break
                if not chunk:
                    break
                try:
                    msgs, buf = feed_dap_bytes(buf, chunk)
                except Exception as exc:
                    self._stderr_tail.append(f"reader framing error: {exc}")
                    break
                for m in msgs:
                    try:
                        self._on_message(m)
                    except Exception as exc:
                        self._stderr_tail.append(f"on_message error: {exc}")
        finally:
            if self._run_id == run_id:
                self._fail_all_pending("lldb-dap reader ended")

    def _stderr_loop(self, proc: subprocess.Popen, run_id: int) -> None:
        stream = proc.stderr
        if stream is None:
            return
        while not self._stop_event.is_set() and self._run_id == run_id:
            try:
                raw = stream.readline()
            except (OSError, ValueError):
                break
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            s = text.strip()
            if not s:
                continue
            self._stderr_tail.append(s)
            self._log("[lldb-dap stderr] " + s, "stderr")
            low = s.lower()
            if ("devtoolssecurity" in low or "developer mode" in low or "not permitted" in low
                    or "permission denied" in low or ("attach" in low and "error" in low)):
                self._note_permission_hint(s)

    def _note_permission_hint(self, detail: str = "") -> None:
        text = DEVTOOLS_HINT + (f" ({detail})" if detail else "")
        if not self._perm_hint_sent:
            self._perm_hint_sent = True
            self._log("[sim-dap] " + text + "\n", "stderr")
        if self.state.get("status") == "error":
            prev = str(self.state.get("stop_reason") or "")
            if "DevToolsSecurity" not in prev:
                self.state["stop_reason"] = (prev + " | " + DEVTOOLS_HINT).strip(" |")

    def _event_loop(self, run_id: int) -> None:
        while not self._stop_event.is_set() and self._run_id == run_id:
            try:
                msg = self.event_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._handle_event(msg)
            except Exception as exc:
                self.last_error = f"event handler error: {exc}"
                self._log(f"[sim-dap] event handler error: {exc}", "stderr")


    def _on_message(self, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "response":
            seq = msg.get("request_seq")
            entry = None
            with self._pending_lock:
                if isinstance(seq, int):
                    entry = self._pending.pop(seq, None)
            if entry is not None:
                entry["response"] = msg
                entry["event"].set()
        elif mtype == "event":
            if msg.get("event") == "initialized":
                self._initialized_event.set()
            self.event_queue.put(msg)

    def _handle_event(self, msg: dict[str, Any]) -> None:
        ev = msg.get("event")
        body = msg.get("body") or {}
        if ev == "stopped":
            self._handle_stopped(msg)
        elif ev == "continued":
            self.state["status"] = "running"
            self.state["stop_reason"] = ""
            self.current_frame_id = None
            self._publish_state()
        elif ev in ("exited", "terminated"):
            if not self._stopping and not self._stop_event.is_set():
                self.state["status"] = "exited"
                code = body.get("exitCode")
                reason = f"target {ev}" + (f" (exitCode={code})" if code is not None else "")
                self.state["stop_reason"] = reason
                self._publish_state()
                self._log(f"[sim-dap] {reason}", "meta")
        elif ev == "output":
            text = str(body.get("output") or "")
            cat = str(body.get("category") or "")
            stream = "stderr" if cat in ("stderr", "console_error") else "stdout"
            if text and self.bus is not None:
                try:
                    self.bus.publish("debug_log", {"line": text, "stream": stream})
                except Exception:
                    pass
        elif ev == "breakpoint":
            self._handle_breakpoint_event(body)

    def _handle_breakpoint_event(self, body: dict[str, Any]) -> None:
        bp_info = body.get("breakpoint") or {}
        st = self.state.get("last_bp_status")
        if not isinstance(st, dict) or not isinstance(st.get("items"), list):
            return
        src = str((bp_info.get("source") or {}).get("path") or "")
        ln = bp_info.get("line")
        verified = bp_info.get("verified")
        if not src or ln is None or not isinstance(verified, bool):
            return
        changed = False
        for item in st["items"]:
            if isinstance(item, dict) and str(item.get("macFile") or "") == src and int(item.get("line") or 0) == int(ln):
                item["verified"] = bool(verified)
                changed = True
        if changed:
            st["verifiedCount"] = sum(1 for it in st["items"] if isinstance(it, dict) and it.get("verified"))
            st["verified"] = bool(st.get("total") and st["verifiedCount"] == st.get("total"))
            vlines = sorted({int(it["line"]) for it in st["items"] if isinstance(it, dict) and it.get("verified") and it.get("line")})
            st["verified_lines"] = vlines
            st["verifiedLines"] = list(vlines)
            self._publish_state()

    def _thread_list(self) -> list[dict[str, Any]]:
        threads: list[dict[str, Any]] = []
        try:
            resp = self._request("threads", {}, timeout=10)
            items = (resp.get("body") or {}).get("threads") or []
        except Exception as exc:
            self.last_error = f"threads request failed: {exc}"
            return []
        cur_tid = self.current_thread_id
        for idx, t in enumerate(items):
            tid = t.get("id")
            tname = t.get("name") or ""
            threads.append({
                "index": idx,
                "id": tid,
                "tid": str(tid if tid is not None else idx),
                "name": tname,
                "active": bool(tid == cur_tid) if cur_tid is not None else (idx == 0),
                "detail": tname,
            })
        return threads

    def _stack_frames(self, tid: int) -> list[dict[str, Any]]:
        try:
            resp = self._request("stackTrace", {"threadId": int(tid), "startFrame": 0, "levels": 40}, timeout=10)
            items = (resp.get("body") or {}).get("stackFrames") or []
        except Exception as exc:
            self.last_error = f"stackTrace failed: {exc}"
            return []
        return items if isinstance(items, list) else []


    def _pick_stopped_frame(self, frames_raw: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str, int]:
        first_local = None
        for fr in frames_raw:
            src = fr.get("source") or {}
            raw_f = str(src.get("path") or src.get("name") or "")
            if raw_f and is_system_source(raw_f):
                continue
            local_f = self._map_to_local_file(raw_f) if raw_f else ""
            line = int(fr.get("line") or 0)
            if not local_f:
                continue
            if is_system_source(local_f):
                continue
            is_local_file = False
            try:
                is_local_file = Path(local_f).is_file()
            except OSError:
                is_local_file = False
            if is_local_file and line > 0:
                return fr, local_f, line
            if is_local_file and first_local is None:
                first_local = (fr, local_f, line)
        if first_local is not None:
            return first_local
        return None, "", 0

    def _handle_stopped(self, msg: dict[str, Any]) -> None:
        body = msg.get("body") or {}
        reason = str(body.get("reason") or "stopped")
        desc = str(body.get("description") or "")
        stop_txt = reason if not desc or desc == reason else f"{reason} ({desc})"
        self._last_stopped_event_body = copy.deepcopy(body)
        self._last_stopped_at = time.time()

        threads = self._thread_list()
        tid_body = body.get("threadId")
        tids = [t.get("id") for t in threads if t.get("id") is not None]
        chosen_tid = None
        if tid_body is not None and (not tids or tid_body in tids):
            chosen_tid = tid_body
        elif tids:
            chosen_tid = tids[0]
        elif tid_body is not None:
            chosen_tid = tid_body
        self.current_thread_id = chosen_tid
        for t in threads:
            t["active"] = bool(t.get("id") == chosen_tid) if chosen_tid is not None else False

        frames_raw = self._stack_frames(int(chosen_tid)) if chosen_tid is not None else []
        chosen_fr, chosen_local, chosen_line = self._pick_stopped_frame(frames_raw)
        chosen_fid = chosen_fr.get("id") if isinstance(chosen_fr, dict) else None
        self.current_frame_id = chosen_fid
        mapped_frames = [self._map_frame(fr, i, chosen_fid) for i, fr in enumerate(frames_raw)]

        local_vars = self._collect_variables(chosen_fid)
        local_regs = self._collect_registers(chosen_fid)
        next_seq = int(self.state.get("stopped_seq") or 0) + 1
        self.state.update({
            "status": "paused",
            "stop_reason": stop_txt,
            "stopped_seq": next_seq,
            "threads": threads,
            "stopped_file": chosen_local or "",
            "stopped_line": int(chosen_line or 0),
            "frames": mapped_frames,
            "variables": local_vars,
            "registers": local_regs,
        })
        self._publish_state()
        self._log(f"[sim-dap] stopped ({stop_txt}) at {self.state['stopped_file']}:{self.state['stopped_line']}", "meta")


    def _frame_scopes(self, frame_id: Any) -> list[dict[str, Any]]:
        if frame_id is None:
            return []
        try:
            resp = self._request("scopes", {"frameId": frame_id}, timeout=10)
            if not resp.get("success"):
                return []
            scopes = (resp.get("body") or {}).get("scopes") or []
            return scopes if isinstance(scopes, list) else []
        except Exception as exc:
            self.last_error = f"scopes failed: {exc}"
            return []

    def _scope_vars(self, ref: Any, limit: int = 200) -> list[dict[str, Any]]:
        if not isinstance(ref, int) or ref <= 0:
            return []
        try:
            resp = self._request("variables", {"variablesReference": ref}, timeout=10)
            if not resp.get("success"):
                return []
            vs = (resp.get("body") or {}).get("variables") or []
            out = []
            for v in vs[:limit]:
                if isinstance(v, dict):
                    out.append({
                        "name": str(v.get("name") or ""),
                        "type": str(v.get("type") or ""),
                        "value": str(v.get("value") or ""),
                        "variablesReference": int(v.get("variablesReference") or 0),
                    })
            return out
        except Exception:
            return []

    def _collect_variables(self, frame_id: Any) -> list[dict[str, Any]]:
        scopes = self._frame_scopes(frame_id)
        out: list[dict[str, Any]] = []
        for sc in scopes:
            name = str(sc.get("name") or "").lower()
            hint = str(sc.get("presentationHint") or "").lower()
            if "register" in name or hint == "registers":
                continue
            for item in self._scope_vars(sc.get("variablesReference")):
                item.pop("variablesReference", None)
                out.append(item)
            if len(out) >= 300:
                break
        return out[:300]

    def _collect_registers(self, frame_id: Any) -> list[dict[str, str]]:
        scopes = self._frame_scopes(frame_id)
        regs: list[dict[str, str]] = []
        seen: set[str] = set()

        def _add(nm: Any, val: Any) -> None:
            n = str(nm or "").strip()
            v = str(val or "").strip()
            if n and v and n not in seen and not n.endswith("Registers") and n not in ("General Purpose Registers", "Floating Point Registers"):
                seen.add(n)
                regs.append({"name": n, "value": v})

        for sc in scopes:
            name = str(sc.get("name") or "").lower()
            hint = str(sc.get("presentationHint") or "").lower()
            if "register" not in name and hint != "registers":
                continue
            for rv in self._scope_vars(sc.get("variablesReference"), limit=200):
                ref = int(rv.get("variablesReference") or 0)
                if ref > 0 and not rv.get("value"):
                    for child in self._scope_vars(ref, limit=200):
                        _add(child.get("name"), child.get("value"))
                else:
                    _add(rv.get("name"), rv.get("value"))
        if regs:
            return regs[:60]
        try:
            ok, text = self._run_lldb("register read", timeout=10)
        except Exception:
            ok, text = False, ""
        if not ok or not text:
            return []
        out: list[dict[str, str]] = []
        for line in text.splitlines():
            s = line.strip()
            if "=" in s and not s.lower().startswith(("error:", "general")):
                k, v = s.split("=", 1)
                out.append({"name": k.strip(), "value": v.strip()})
        return out[:80]


    def _format_repl_input(self, text: str) -> str:
        s = (text or "").strip()
        if not s:
            return s
        prefixes = (
            "p ", "p\t", "po ", "po\t", "parray ", "expr ", "expression ",
            "breakpoint ", "br ", "settings ", "thread ", "frame ",
            "register ", "reg ", "target ", "process ", "help", "bt",
            "x ", "memory ", "disassemble ", "dis ", "image ", "type ",
            "watchpoint ", "source ", "version", "language ", "command ",
            "platform ", "log ",
        )
        low = s.lower()
        if low in ("help", "bt", "version") or any(low.startswith(p) for p in prefixes):
            return s
        return "expression -- " + s

    def _run_lldb(self, cmd: str, timeout: float = 15.0) -> tuple[bool, str]:
        s = (cmd or "").strip()
        if not s:
            return True, ""
        args: dict[str, Any] = {"expression": self._format_repl_input(s), "context": "repl"}
        if self.current_frame_id is not None and self.state.get("status") == "paused":
            args["frameId"] = self.current_frame_id
        try:
            resp = self._request("evaluate", args, timeout=timeout)
        except SimDebugError as exc:
            return False, str(exc)
        body = resp.get("body") or {}
        if not isinstance(body, dict):
            body = {}
        result = str(body.get("result") or "")
        ok = bool(resp.get("success")) and not result.lstrip().lower().startswith("error:")
        out = result if result.strip() else str(resp.get("message") or "")
        return ok, out


    def _fallback_verify_breakpoints(self) -> None:
        if self._fallback_bp_done:
            return
        self._fallback_bp_done = True
        st = self.state.get("last_bp_status")
        if not isinstance(st, dict):
            return
        items = st.get("items")
        if not isinstance(items, list) or not items:
            return
        changed = False
        for item in items:
            if not isinstance(item, dict) or item.get("verified") is True:
                continue
            mac_f = str(item.get("macFile") or item.get("file") or "")
            base = mac_f.replace("\\", "/").rstrip("/").split("/")[-1]
            line = int(item.get("line") or 0)
            if not base or line <= 0:
                continue
            cmd = f'breakpoint set --file "{base}" --line {line}'
            cond = str(item.get("condition") or "").strip()
            if cond:
                esc = cond.replace("\\", "\\\\").replace('"', '\\"')
                cmd += f' --condition "{esc}"'
            try:
                ok, out = self._run_lldb(cmd, timeout=12)
            except Exception as exc:
                ok, out = False, str(exc)
            cli_ok = ok and ("error:" not in out.lower()) and ("warning:" not in out.lower())
            item["fallback"] = True
            item["fallback_ok"] = bool(cli_ok)
            if cli_ok:
                item["verified"] = True
                changed = True
            if out.strip():
                item["fallback_output"] = out.strip()[:300]
        if items:
            vlines = sorted({int(it["line"]) for it in items if isinstance(it, dict) and it.get("verified") and it.get("line")})
            st["verified_lines"] = vlines
            st["verifiedLines"] = list(vlines)
            st["verifiedCount"] = sum(1 for it in items if isinstance(it, dict) and it.get("verified"))
            st["verified"] = bool(st.get("total") and st["verifiedCount"] == st.get("total"))
            st["fallbackApplied"] = True
            self.state["last_bp_status"] = st
            self._publish_state()
            self._log(f"[sim-dap] breakpoint status: verified {st['verifiedCount']}/{st.get('total', 0)}", "meta")


    def _collect_mac_bp_groups(self) -> tuple[dict[str, list[tuple[Any, dict, int, str]]], dict[str, str]]:
        bps = getattr(self.owner, "breakpoints", None)
        if bps is None:
            bps = self.breakpoints or []
        self.breakpoints = bps
        groups: dict[str, list[tuple[Any, dict, int, str]]] = {}
        local_map: dict[str, str] = {}
        for idx, bp in enumerate(bps):
            if not isinstance(bp, dict):
                continue
            if not bp.get("enabled", True):
                continue
            lf = str(bp.get("file") or "")
            try:
                ln = int(bp.get("line") or 0)
            except (TypeError, ValueError):
                ln = 0
            if not lf or ln <= 0:
                continue
            mac_f = map_local_to_mac(
                lf,
                self._project_dir or self.project_root,
                self._mac_src_root,
                getattr(self, "_effective_source_map", None) or self._source_map,
                self._path_mapping,
            )
            mac_f = _posix(mac_f)
            cond = str(bp.get("condition") or "").strip()
            groups.setdefault(mac_f, []).append((bp.get("id"), bp, ln, cond))
            local_map[mac_f] = lf
        return groups, local_map

    def sync_breakpoints_to_adapter(self) -> dict[str, Any]:
        groups, local_map = self._collect_mac_bp_groups()
        all_srcs = sorted(set(groups.keys()) | set(self._bp_sources))
        items: list[dict[str, Any]] = []
        errors: list[str] = []
        for src in all_srcs:
            entries = groups.get(src, [])
            bargs: list[dict[str, Any]] = []
            for _bid, _bp, ln, cond in entries:
                arg: dict[str, Any] = {"line": int(ln)}
                if cond:
                    arg["condition"] = cond
                bargs.append(arg)
            base_name = src.rstrip("/").split("/")[-1]
            req_args = {"source": {"path": src, "name": base_name}, "breakpoints": bargs, "sourceModified": False}
            try:
                resp = self._request("setBreakpoints", req_args, timeout=15)
            except Exception as exc:
                errors.append(f"{base_name}: {exc}")
                resp = {"success": False, "message": str(exc), "body": {}}
            body = resp.get("body") or {} if isinstance(resp, dict) else {}
            rb = body.get("breakpoints") or [] if isinstance(body, dict) else []
            if not isinstance(rb, list):
                rb = []
            if not resp.get("success"):
                errors.append(f"{base_name}: {resp.get('message') or 'setBreakpoints failed'}")
            used_idx: set[int] = set()
            for pos, (bid, _bp, ln, cond) in enumerate(entries):
                r_item = None
                if pos < len(rb) and isinstance(rb[pos], dict):
                    r_item = rb[pos]
                else:
                    for j, cand in enumerate(rb):
                        if j not in used_idx and isinstance(cand, dict) and int(cand.get("line") or -1) == ln:
                            r_item = cand
                            used_idx.add(j)
                            break
                ver = bool(r_item.get("verified")) if isinstance(r_item, dict) else False
                msg = ""
                if isinstance(r_item, dict) and r_item.get("message"):
                    msg = str(r_item.get("message"))
                items.append({
                    "id": bid,
                    "file": local_map.get(src, ""),
                    "macFile": src,
                    "line": int(ln),
                    "condition": cond,
                    "verified": ver,
                    "message": msg,
                })
        self._bp_sources = set(groups.keys())
        return self._finish_bp_sync(items, errors)


    def _finish_bp_sync(self, items: list[dict[str, Any]], errors: list[str]) -> dict[str, Any]:
        vlines = sorted({int(it["line"]) for it in items if it.get("verified")})
        vcount = sum(1 for it in items if it.get("verified"))
        total = len(items)
        ok = not errors
        st = {
            "ok": ok,
            "synced": ok,
            "total": total,
            "verifiedCount": vcount,
            "verified": bool(ok and vcount == total),
            "verified_lines": vlines,
            "verifiedLines": list(vlines),
            "items": items,
            "errors": errors,
            "updatedAt": int(time.time()),
        }
        self.state["last_bp_status"] = st
        self._publish_state()
        bps = getattr(self.owner, "breakpoints", None)
        if bps is None:
            bps = self.breakpoints or []
        out: dict[str, Any] = {
            "ok": ok,
            "synced": ok,
            "breakpoints": copy.deepcopy(list(bps)),
            "last_bp_status": copy.deepcopy(st),
        }
        if errors:
            out["error"] = "; ".join(errors[:3])
        return out

    def toggle_breakpoint(self, file_path, line, condition="") -> dict[str, Any]:
        """Sync current owner.breakpoints to lldb-dap and return the list.

        Does NOT modify self.breakpoints / owner.breakpoints itself. The outer
        DebugManager owns adding/removing/persisting breakpoints and publishing
        breakpoints_changed; after updating its list it calls this method (or
        sync_breakpoints_to_adapter) to push the aggregated setBreakpoints.
        """
        self._collect_mac_bp_groups()
        return self.sync_breakpoints_to_adapter()

    def set_breakpoint_enabled(self, bp_id, enabled) -> dict[str, Any]:
        """Re-send breakpoints to lldb-dap using current owner.breakpoints.

        Does not modify owner.breakpoints (outer DebugManager toggles 'enabled').
        """
        return self.sync_breakpoints_to_adapter()

    def clear_breakpoints(self) -> dict[str, Any]:
        """Clear breakpoints on lldb-dap based on current (already cleared) owner list.

        Does not mutate owner.breakpoints. Sends empty breakpoints lists to every
        source file previously sent to the adapter so stale DAP breakpoints vanish.
        """
        old_sources = set(self._bp_sources)
        for src in sorted(old_sources):
            base_name = src.rstrip("/").split("/")[-1]
            try:
                self._request("setBreakpoints", {
                    "source": {"path": src, "name": base_name},
                    "breakpoints": [],
                    "sourceModified": False,
                }, timeout=10)
            except Exception:
                pass
        self._bp_sources = set()
        return self.sync_breakpoints_to_adapter()


    def start_session(self, req: dict) -> dict[str, Any]:
        req = dict(req or {})
        udid = str(req.get("udid") or req.get("device_udid") or "").strip()
        if is_protected_udid(udid):
            return protected_error()
        with self._lifecycle_lock:
            if self._start_thread is not None and self._start_thread.is_alive():
                return {"ok": False, "error": "debug session is already starting"}
            if self._proc is not None and self._proc.poll() is None:
                return {"ok": False, "error": "debug session already running"}
            self._stop_event.clear()
            self._initialized_event.clear()
            self._stopping = False
            self._configured = False
            self._fallback_bp_done = False
            self._initial_continue_done = False
            self._perm_hint_sent = False
            self.last_error = None
            self.current_frame_id = None
            self.current_thread_id = None
            self._last_stopped_event_body = None
            self._stderr_tail.clear()
            while True:
                try:
                    self.event_queue.get_nowait()
                except queue.Empty:
                    break
            self._run_id += 1
            run_id = self._run_id
            self._req = req
            self.state.update({
                "status": "launching",
                "mode": str(req.get("mode") or "sim-dap"),
                "host": str(req.get("host") or "simulator"),
                "binary": str(req.get("app_path") or req.get("appPath") or self.state.get("binary") or ""),
                "pid": None,
                "stop_reason": "",
                "stopped_file": "",
                "stopped_line": 0,
                "threads": [],
                "frames": [],
                "variables": [],
                "registers": [],
            })
            self._publish_state()
            self._log(f"[sim-dap] starting simulator debug session (run={run_id})", "meta")
            t = threading.Thread(target=self._start_worker, args=(req, run_id), name="sim-dap-start", daemon=True)
            self._start_thread = t
            t.start()
            return {"ok": True, "started": True}

    def send_action(self, action: str, command: str = "") -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act in ("detach", "stop"):
            return self.stop_session(terminate_debuggee=False)
        if act == "console":
            return self._console_eval(command or "")
        cmd_map = {
            "continue": "continue",
            "cont": "continue",
            "pause": "pause",
            "interrupt": "pause",
            "step_over": "next",
            "next": "next",
            "step_over_line": "next",
            "step_into": "stepIn",
            "stepin": "stepIn",
            "step_out": "stepOut",
            "stepout": "stepOut",
            "finish": "stepOut",
        }
        cmd = cmd_map.get(act)
        if cmd is None:
            return {"ok": False, "error": f"unsupported debug action: {action}"}
        args: dict[str, Any] = {}
        tid = self.current_thread_id
        if isinstance(tid, int):
            args["threadId"] = tid
        try:
            resp = self._request(cmd, args, timeout=15)
        except SimDebugError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not resp.get("success"):
            msg = str(resp.get("message") or f"{cmd} failed")
            return {"ok": False, "error": msg}
        if cmd in ("continue", "next", "stepIn", "stepOut"):
            self.state["status"] = "running"
            self._publish_state()
        return {"ok": True, "action": act, "command": cmd}

    def _console_eval(self, command: str) -> dict[str, Any]:
        expr = (command or "").strip()
        if not expr:
            return {"ok": False, "error": "empty console command"}
        if self.state.get("status") != "paused":
            return {"ok": False, "error": "debugger is not paused; pause the target before running console expressions"}
        self._log(f"(lldb) {expr}", "input")
        args: dict[str, Any] = {"expression": self._format_repl_input(expr), "context": "repl"}
        if self.current_frame_id is not None:
            args["frameId"] = self.current_frame_id
        try:
            resp = self._request("evaluate", args, timeout=15)
        except SimDebugError as exc:
            return {"ok": False, "error": str(exc)}
        body = resp.get("body") or {}
        result_text = str((body.get("result") if isinstance(body, dict) else "") or resp.get("message") or "")
        ok = bool(resp.get("success")) and not result_text.lstrip().lower().startswith("error:")
        if result_text:
            self._log(result_text, "stdout" if ok else "stderr")
        if not ok:
            return {"ok": False, "error": result_text or "evaluate failed", "output": result_text}
        return {"ok": True, "output": result_text}


    def stop_session(self, terminate_debuggee: bool = False) -> dict[str, Any]:
        with self._lifecycle_lock:
            self._stopping = True
            self._run_id += 1
            self._stop_event.set()
            self._initialized_event.set()
            proc = self._proc
            if proc is not None and proc.poll() is None:
                try:
                    self._request("disconnect", {"terminateDebuggee": bool(terminate_debuggee)}, timeout=3)
                except Exception:
                    pass
            for p in (self._launch_proc, proc):
                if p is None:
                    continue
                try:
                    if p.stdin is not None and not p.stdin.closed:
                        p.stdin.close()
                except Exception:
                    pass
            for p in (self._launch_proc, proc):
                self._reap_process(p)
            self._launch_proc = None
            self._proc = None
            self._fail_all_pending("debug session stopped")
            while True:
                try:
                    self.event_queue.get_nowait()
                except queue.Empty:
                    break
            self._configured = False
            self.current_frame_id = None
            self.current_thread_id = None
            self.state.update({
                "status": "idle",
                "pid": None,
                "stop_reason": "",
                "stopped_file": "",
                "stopped_line": 0,
                "threads": [],
                "frames": [],
                "variables": [],
                "registers": [],
            })
            self._stopping = False
            self._publish_state()
            self._log("[sim-dap] session stopped (target left installed and running state preserved)", "meta")
            return {"ok": True}

    def _reap_process(self, proc: subprocess.Popen | None) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is not None:
                return
        except Exception:
            return
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except Exception:
                pass

    def _is_stale_run(self, run_id: int) -> bool:
        return self._run_id != run_id or self._stop_event.is_set() or self._stopping


    def _resolve_sim_udid(self, req: dict[str, Any]) -> str:
        udid = str(req.get("udid") or req.get("device_udid") or "").strip()
        if is_protected_udid(udid):
            raise SimDebugError(PROTECTED_ERR)
        if udid:
            return udid
        devices = sim_sync.list_sim_devices(timeout=30.0)
        cands = []
        for d in devices:
            u = str(d.get("udid") or "")
            if u and not is_protected_udid(u):
                cands.append(d)
        if not cands:
            raise SimDebugError("no non-protected simulator devices available on Mac")

        def rank(d: dict[str, Any]) -> int:
            name = str(d.get("name") or "")
            booted = str(d.get("state") or "").lower() == "booted"
            is_main = name == "XCrossB2UE5"
            is_lane = name.startswith("XCrossLane")
            if is_main and booted:
                return 0
            if booted and not is_lane:
                return 1
            if booted:
                return 2
            if is_main:
                return 3
            if not is_lane:
                return 4
            return 5

        cands.sort(key=rank)
        picked = str(cands[0].get("udid"))
        if is_protected_udid(picked):
            raise SimDebugError(PROTECTED_ERR)
        return picked

    def _ensure_sim_booted(self, udid: str) -> None:
        if is_protected_udid(udid):
            raise SimDebugError(PROTECTED_ERR)
        st = ""
        try:
            devices = sim_sync.list_sim_devices(timeout=30.0)
            for d in devices:
                if str(d.get("udid") or "").upper() == udid.upper():
                    st = str(d.get("state") or "").lower()
                    break
        except Exception:
            st = ""
        if st == "booted":
            return
        self._log(f"[sim-dap] booting simulator {udid} ...", "meta")
        cp = sim_sync.simctl(["boot", udid], timeout=60.0)
        if cp.returncode != 0:
            err_s = (cp.stderr or b"").decode("utf-8", errors="replace")
            if "already booted" not in err_s.lower():
                raise SimDebugError(f"simctl boot failed rc={cp.returncode}: {err_s[-400:]}")
        cp2 = sim_sync.simctl(["bootstatus", udid, "-b"], timeout=150.0)
        if cp2.returncode != 0:
            err_s = (cp2.stderr or b"").decode("utf-8", errors="replace")
            raise SimDebugError(f"simctl bootstatus failed rc={cp2.returncode}: {err_s[-400:]}")

    def _sim_app_container(self, udid: str, bundle_id: str) -> str:
        if is_protected_udid(udid):
            raise SimDebugError(PROTECTED_ERR)
        cp = sim_sync.simctl(["get_app_container", udid, bundle_id, "app"], timeout=30.0)
        if cp.returncode != 0:
            return ""
        out_s = (cp.stdout or b"").decode("utf-8", errors="replace")
        lines = [ln.strip() for ln in out_s.splitlines() if ln.strip()]
        return lines[-1] if lines else ""


    def _pick_local_exec_name(self, app_path: str) -> str:
        if not app_path:
            return ""
        ip = Path(app_path) / "Info.plist"
        if not ip.is_file():
            return ""
        try:
            with open(ip, "rb") as f:
                d = plistlib.load(f)
            return str(d.get("CFBundleExecutable") or "").strip()
        except Exception:
            return ""

    def _read_remote_plist_info(self, installed: str) -> dict[str, str]:
        code = (
            "import base64, json, os, plistlib, sys\n"
            "req = json.loads(base64.b64decode(sys.argv[1]).decode('utf-8'))\n"
            "p = os.path.join(req['app'], 'Info.plist')\n"
            "d = plistlib.load(open(p, 'rb')) if os.path.isfile(p) else {}\n"
            "print(json.dumps({'bundle_id': d.get('CFBundleIdentifier') or '', 'exec': d.get('CFBundleExecutable') or ''}))\n"
        )
        try:
            res = sim_sync.run_remote_python(code, {"app": installed}, timeout=25.0)
        except Exception:
            return {}
        return {"bundle_id": str(res.get("bundle_id") or "").strip(), "exec": str(res.get("exec") or "").strip()}

    def _prepare_target_app(self, req: dict[str, Any], udid: str) -> tuple[str, str, str]:
        if is_protected_udid(udid):
            raise SimDebugError(PROTECTED_ERR)
        self._project_dir = str(req.get("project_dir") or req.get("projectRoot") or self.project_root or "")
        sm = req.get("source_map") or {}
        pm = req.get("path_mapping") or {}
        self._source_map = {str(k): str(v) for k, v in sm.items()} if isinstance(sm, dict) else {}
        self._path_mapping = {str(k): str(v) for k, v in pm.items()} if isinstance(pm, dict) else {}
        bundle_id = str(req.get("bundle_id") or req.get("bundleId") or "").strip()
        app_path = str(req.get("app_path") or req.get("appPath") or "").strip()
        if not app_path:
            bm = self.build_manager or getattr(self.owner, "build_mgr", None) or getattr(self.owner, "build_manager", None)
            if bm is not None:
                bst = None
                getter = getattr(bm, "get_state", None)
                if callable(getter):
                    try:
                        bst = getter()
                    except Exception:
                        bst = None
                if not isinstance(bst, dict):
                    bst = getattr(bm, "state", {}) or {}
                if isinstance(bst, dict):
                    app_path = str(bst.get("last_output_app") or "").strip()
        self._app_path = app_path
        exec_name = ""
        installed = ""
        if app_path:
            self._log(f"[sim-dap] syncing/installing {app_path} onto simulator ...", "meta")
            sync_res = sim_sync.sync_app_to_sim(
                app_path,
                udid,
                clean_install=bool(req.get("clean_install", False)),
                timeout_s=int(req.get("sync_timeout_s") or req.get("timeout_s") or 180),
                dsym_path=req.get("dsym_path"),
            )
            if not sync_res.get("ok"):
                raise SimDebugError("app sync/install failed: " + str(sync_res.get("error") or "unknown error"))
            bundle_id = str(sync_res.get("bundleId") or bundle_id).strip()
            exec_name = str(sync_res.get("executable") or "").strip()
            installed = str(sync_res.get("remoteAppPath") or "").strip()
            self._remote_dsym_dwarf = str(sync_res.get("remoteDsymDwarf") or "")
            self._log(f"[sim-dap] installed {bundle_id} ({exec_name}) at {installed}", "meta")
        else:
            self._log(f"[sim-dap] using bundle_id={bundle_id or '(from container)'} without local app_path", "meta")
        container = self._sim_app_container(udid, bundle_id) if bundle_id else ""
        if container:
            installed = container
        if not exec_name:
            exec_name = self._pick_local_exec_name(app_path)
        if installed and (not exec_name or not bundle_id):
            pinfo = self._read_remote_plist_info(installed)
            exec_name = exec_name or pinfo.get("exec", "")
            bundle_id = bundle_id or pinfo.get("bundle_id", "")
        if not bundle_id or not installed:
            raise SimDebugError(f"failed to locate installed app container for bundle_id={bundle_id}")
        if not exec_name:
            raise SimDebugError(f"CFBundleExecutable not found for {bundle_id} at {installed}")
        program = installed.rstrip("/") + "/" + exec_name
        self._bundle_id = bundle_id
        self._remote_program = program
        self.info["bundle_id"] = bundle_id
        self.info["udid"] = udid
        self.info["remote_program"] = program
        self.info["app_path"] = app_path
        self.state["binary"] = app_path or program
        return bundle_id, exec_name, program


    def _sync_sources_and_infer_map(self, project_dir: str, bundle_id: str, program: str) -> None:
        self._project_dir = project_dir or self._project_dir
        rel_files: list[str] = []
        if project_dir and Path(project_dir).is_dir():
            slug_key = sim_sync.make_slug(bundle_id or "sim") + "_" + sim_sync.make_slug(Path(project_dir).name)
            sres: dict[str, Any] = {}
            try:
                sres = sim_sync.sync_sources_to_mac(project_dir, slug_key=slug_key)
            except Exception as exc:
                sres = {"ok": False, "error": str(exc)}
            if sres.get("ok"):
                self._mac_src_root = str(sres.get("macSourceRoot") or "")
                self.info["mac_src_root"] = self._mac_src_root
                rel_files = [str(x) for x in (sres.get("files") or [])]
                self._log(
                    f"[sim-dap] sources mirrored to {self._mac_src_root} "
                    f"(uploaded={sres.get('uploaded')}, deleted={sres.get('deleted')})",
                    "meta",
                )
            else:
                self._log(f"[sim-dap] source mirror failed (continuing): {sres.get('error')}", "stderr")
            if not rel_files:
                for dirpath, dirnames, filenames in os.walk(project_dir):
                    dirnames[:] = [d for d in dirnames if d not in ("build", "DerivedData", "node_modules", ".git")
                                   and not d.endswith((".app", ".framework", ".xcodeproj"))]
                    for fn in sorted(filenames):
                        if fn.lower().endswith(SRC_EXTS):
                            rel_files.append(Path(dirpath, fn).relative_to(project_dir).as_posix())
                        if len(rel_files) >= 2000:
                            break
                    if len(rel_files) >= 2000:
                        break
        inferred: dict[str, str] = {}
        if self._mac_src_root and program:
            try:
                dw = _scan_dwarf_prefixes(str(getattr(self, "_remote_dsym_dwarf", "") or "") or program)
            except Exception as exc:
                dw = {"comp_dirs": [], "src_paths": []}
                self._log(f"[sim-dap] dwarfdump prefix scan skipped: {exc}", "meta")
            inferred = infer_compile_source_map(
                dw.get("comp_dirs") or [],
                dw.get("src_paths") or [],
                project_dir,
                self._mac_src_root,
                rel_files,
            )
        eff = dict(inferred)
        for k, v in (self._source_map or {}).items():
            eff[str(k)] = str(v)
        self._effective_source_map = eff
        self.info["source_map"] = copy.deepcopy(eff)

    def _remote_dirs_existing(self, dirs: list[str]) -> set[str]:
        uniq = sorted({str(d) for d in dirs if d})
        if not uniq:
            return set()
        code = (
            "import base64, json, os, sys\n"
            "req = json.loads(base64.b64decode(sys.argv[1]).decode('utf-8'))\n"
            "print(json.dumps({'dirs': [d for d in req['dirs'] if os.path.isdir(d)]}))\n"
        )
        try:
            res = sim_sync.run_remote_python(code, {"dirs": uniq}, timeout=30.0)
            return {str(x) for x in (res.get("dirs") or [])}
        except Exception:
            return set(uniq)

    def _apply_symbols_and_source_map(self) -> None:
        dwarf = str(self._remote_dsym_dwarf or "")
        if dwarf:
            try:
                cp = sim_sync.ssh_run("test -e " + sim_tunnel.shq(dwarf), timeout=15)
            except Exception:
                cp = None
            if cp is not None and cp.returncode == 0:
                esc_d = dwarf.replace('"', '\\"')
                ok, out = self._run_lldb(f'target symbols add "{esc_d}"', timeout=25.0)
                self._log(f"[sim-dap] target symbols add: {'ok' if ok else 'failed'} {out.strip()[:200]}", "meta" if ok else "stderr")
                if "/Contents/Resources/DWARF/" in dwarf:
                    dsym_dir = dwarf.split("/Contents/Resources/DWARF/")[0].rsplit("/", 1)[0]
                    self._run_lldb(f'settings append target.debug-file-search-paths "{dsym_dir}"', timeout=15.0)
        rows: list[tuple[str, str]] = []
        seen_src: set[str] = set()
        for k, v in (self._effective_source_map or {}).items():
            raw_src = str(k).strip().rstrip("\\/")
            dst = _posix(v).rstrip("/")
            for src in (raw_src, raw_src.replace("\\", "/")):
                sl = _posix(src).lower()
                key = src.lower()
                if not src or not dst or sl == dst.lower() or key in seen_src:
                    continue
                if sl.startswith(("/usr/", "/system/", "/library/developer")) or dst.lower().startswith("/usr/"):
                    continue
                seen_src.add(key)
                rows.append((src, dst))
        rows.sort(key=lambda kv: -len(kv[0]))
        if rows:
            existing = self._remote_dirs_existing([dst for _s, dst in rows])
            rows = [(s, d) for s, d in rows if d in existing]
        if not rows:
            return
        esc_s = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
        esc_d = lambda s: s.replace('"', '\\"')
        cmd = "settings set target.source-map " + " ".join(f'"{esc_s(s)}" "{esc_d(d)}"' for s, d in rows)
        ok, out = self._run_lldb(cmd, timeout=20.0)
        if ok:
            self._log(f"[sim-dap] target.source-map applied ({len(rows)} rules)", "meta")
        else:
            self._log(f"[sim-dap] target.source-map warning: {out.strip()[:300]}", "stderr")


    def _spawn_lldb_dap(self, run_id: int) -> None:
        remote_cmd = "exec /usr/bin/env DEVELOPER_DIR=" + DEVELOPER_DIR + " " + LLDB_DAP + " --repl-mode command"
        argv = [*sim_tunnel.ssh_base_argv(), remote_cmd]
        self._log("[sim-dap] starting remote lldb-dap over ssh", "meta")
        self._proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW,
        )
        for target, args, name in (
            (self._reader_loop, (self._proc, run_id), "sim-dap-reader"),
            (self._stderr_loop, (self._proc, run_id), "sim-dap-stderr"),
            (self._event_loop, (run_id,), "sim-dap-events"),
        ):
            t = threading.Thread(target=target, args=args, name=name, daemon=True)
            self._threads.append(t)
            t.start()
        init_args = {
            "clientID": "xcross-ide",
            "clientName": "XCodeCross IDE",
            "adapterID": "lldb",
            "pathFormat": "path",
            "linesStartAt1": True,
            "columnsStartAt1": True,
            "supportsVariableType": True,
            "supportsVariablePaging": True,
            "supportsRunInTerminalRequest": False,
            "locale": "en_US",
        }
        resp = self._request("initialize", init_args, timeout=30.0)
        self._expect_ok(resp, "initialize")

    def _launch_remote_app(self, udid: str, bundle_id: str, wait_debugger: bool) -> int:
        if is_protected_udid(udid):
            raise SimDebugError(PROTECTED_ERR)
        pid = 0
        if wait_debugger:
            remote_cmd = (
                "export DEVELOPER_DIR=" + DEVELOPER_DIR + "; " + XCRUN
                + " simctl launch --wait-for-debugger " + sim_tunnel.shq(udid) + " " + sim_tunnel.shq(bundle_id)
            )
            p = subprocess.Popen(
                [*sim_tunnel.ssh_base_argv(), remote_cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=CREATE_NO_WINDOW,
            )
            self._launch_proc = p
            q: queue.Queue = queue.Queue()

            def _pump() -> None:
                try:
                    if p.stdout is not None:
                        for ln in p.stdout:
                            q.put(ln)
                except Exception:
                    pass
                q.put(None)

            t = threading.Thread(target=_pump, name="sim-launch-wait", daemon=True)
            self._threads.append(t)
            t.start()
            deadline = time.monotonic() + 45.0
            while time.monotonic() < deadline:
                try:
                    ln = q.get(timeout=max(0.05, deadline - time.monotonic()))
                except queue.Empty:
                    break
                if ln is None:
                    break
                m = re.search(r":\s*(\d+)", str(ln))
                if m:
                    pid = int(m.group(1))
                    break
            if pid <= 0:
                self._reap_process(p)
                self._launch_proc = None
                err_tail = ""
                try:
                    if p.stderr is not None:
                        err_tail = (p.stderr.read() or "")[-600:]
                except Exception:
                    err_tail = ""
                hint = DEVTOOLS_HINT if any(k in err_tail.lower() for k in ("permission", "denied", "developer mode")) else ""
                raise SimDebugError(f"simctl launch --wait-for-debugger failed to report pid for {bundle_id}: {err_tail} {hint}".strip())
        else:
            cp = sim_sync.simctl(["launch", udid, bundle_id], timeout=45.0)
            out_s = (cp.stdout or b"").decode("utf-8", errors="replace")
            err_s = (cp.stderr or b"").decode("utf-8", errors="replace")
            m = re.search(r":\s*(\d+)", out_s + "\n" + err_s)
            if cp.returncode != 0 or not m:
                hint = DEVTOOLS_HINT if any(k in (out_s + err_s).lower() for k in ("permission", "denied", "developer mode")) else ""
                raise SimDebugError(f"simctl launch failed rc={cp.returncode}: {(err_s or out_s)[-500:]} {hint}".strip())
            pid = int(m.group(1))
        self.info["remote_pid"] = int(pid)
        self.info["udid"] = udid
        self.state["pid"] = int(pid)
        self._publish_state()
        self._log(f"[sim-dap] simulator app launched pid={pid} bundle={bundle_id}", "meta")
        return int(pid)


    def _start_worker(self, req: dict[str, Any], run_id: int) -> None:
        try:
            if self._is_stale_run(run_id):
                return
            udid = self._resolve_sim_udid(req)
            if is_protected_udid(udid):
                raise SimDebugError(PROTECTED_ERR)
            self._ensure_sim_booted(udid)
            if self._is_stale_run(run_id):
                return
            bundle_id, _exec_name, program = self._prepare_target_app(req, udid)
            self._sync_sources_and_infer_map(self._project_dir or self.project_root, bundle_id, program)
            if self._is_stale_run(run_id):
                return
            self._spawn_lldb_dap(run_id)
            if self._is_stale_run(run_id):
                return
            try:
                sim_sync.simctl(["terminate", udid, bundle_id], timeout=15.0)
            except Exception:
                pass
            pid = self._launch_remote_app(udid, bundle_id, bool(req.get("wait_for_debugger")))
            if self._is_stale_run(run_id):
                return
            self._attach_and_finish(req, run_id, program, pid, udid, bundle_id)
        except Exception as exc:
            if self._is_stale_run(run_id) and self.state.get("status") == "idle":
                return
            msg = str(exc) or exc.__class__.__name__
            self.last_error = msg
            low = msg.lower()
            if any(k in low for k in ("permission", "denied", "developer mode", "devtoolssecurity", "not permitted")):
                self._note_permission_hint(msg)
                if "DevToolsSecurity" not in msg:
                    msg = msg + " | " + DEVTOOLS_HINT
            self.state["status"] = "error"
            self.state["stop_reason"] = msg
            proc = self._proc
            self._proc = None
            self._reap_process(proc)
            self._reap_process(self._launch_proc)
            self._launch_proc = None
            self._fail_all_pending("sim debug start failed")
            self._publish_state()
            self._log(f"[sim-dap] start failed: {msg}", "stderr")


    def _attach_and_finish(self, req: dict[str, Any], run_id: int, program: str, pid: int, udid: str, bundle_id: str) -> None:
        attach_box: dict[str, Any] = {}
        attach_done = threading.Event()
        stop_on_entry = bool(req.get("stop_on_entry", False))

        def _do_attach() -> None:
            try:
                attach_box["resp"] = self._request("attach", {
                    "program": program,
                    "pid": int(pid),
                    "stopOnEntry": stop_on_entry,
                }, timeout=90.0)
            except Exception as exc:
                attach_box["error"] = str(exc)
            finally:
                attach_done.set()

        t = threading.Thread(target=_do_attach, name="sim-dap-attach", daemon=True)
        self._threads.append(t)
        t.start()
        if not self._initialized_event.wait(timeout=45.0):
            detail = str(attach_box.get("error") or (attach_box.get("resp") or {}).get("message") or "")
            tail = "\n".join(list(self._stderr_tail)[-15:])
            self._note_permission_hint(detail)
            raise SimDebugError(f"timeout waiting for lldb-dap initialized after attach. {detail} {tail} | {DEVTOOLS_HINT}")
        if self._is_stale_run(run_id):
            return
        if attach_done.is_set() and "error" in attach_box:
            raise SimDebugError(f"attach failed: {attach_box['error']} | {DEVTOOLS_HINT}")
        self._apply_symbols_and_source_map()
        self.sync_breakpoints_to_adapter()
        self._last_stopped_event_body = None
        try:
            cd = self._request("configurationDone", {}, timeout=20.0)
            if isinstance(cd, dict) and not cd.get("success"):
                self._log(f"[sim-dap] configurationDone warning: {cd.get('message')}", "stderr")
        except Exception as exc:
            self._log(f"[sim-dap] configurationDone warning: {exc}", "stderr")
        attach_done.wait(timeout=60.0)
        if "error" in attach_box:
            raise SimDebugError(f"attach error: {attach_box['error']} | {DEVTOOLS_HINT}")
        aresp = attach_box.get("resp")
        if not (isinstance(aresp, dict) and aresp.get("success")):
            msg = str((aresp or {}).get("message") or "no attach response") if isinstance(aresp, dict) else "no attach response"
            tail = "\n".join(list(self._stderr_tail)[-15:])
            low = (msg + " " + tail).lower()
            if any(k in low for k in ("permission", "denied", "developer mode", "devtoolssecurity", "not permitted")):
                self._note_permission_hint(msg)
                raise SimDebugError(f"attach failed: {msg} {tail} | {DEVTOOLS_HINT}")
            raise SimDebugError(f"attach failed: {msg} {tail}".strip())
        self._configured = True
        self._fallback_verify_breakpoints()
        deadline = time.monotonic() + 1.5
        while self._last_stopped_event_body is None and time.monotonic() < deadline and not self._is_stale_run(run_id):
            time.sleep(0.1)
        body = self._last_stopped_event_body or {}
        reason = str(body.get("reason") or "")
        hit_bps = body.get("hitBreakpointIds") or []
        if not stop_on_entry:
            if self.state.get("status") == "paused" and (reason == "breakpoint" or hit_bps):
                self._log(f"[sim-dap] stopped at initial breakpoint ({self.state.get('stopped_file')}:{self.state.get('stopped_line')})", "meta")
            elif self.state.get("status") == "paused":
                try:
                    cargs = {"threadId": self.current_thread_id} if self.current_thread_id is not None else {}
                    self._request("continue", cargs, timeout=10.0)
                except Exception:
                    pass
                self._initial_continue_done = True
                self.state["status"] = "running"
            else:
                self._initial_continue_done = True
                if self.state.get("status") == "launching":
                    self.state["status"] = "running"
        elif self.state.get("status") == "launching":
            self.state["status"] = "running"
        self.info.update({
            "remote_pid": int(pid),
            "remote_program": program,
            "mac_src_root": self._mac_src_root,
            "bundle_id": bundle_id,
            "udid": udid,
        })
        self._publish_state()
        self._log(f"[sim-dap] sim attach ready pid={pid} program={program}", "meta")



SimDebugSession = SimDapDebugSession

__all__ = [
    "PROTECTED_UDID",
    "PROTECTED_ERR",
    "SimDebugError",
    "SimDebugTimeout",
    "SimDapDebugSession",
    "SimDebugSession",
    "encode_dap_message",
    "feed_dap_bytes",
    "read_dap_message",
    "map_source_path",
    "map_local_to_mac",
    "infer_compile_source_map",
    "is_protected_udid",
    "protected_error",
    "is_system_source",
]
