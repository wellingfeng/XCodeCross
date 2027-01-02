#!/usr/bin/env python3
"""IDE debugging extensions: reliable LLDB sessions, breakpoints, watches and log streams.

Applied to a ``DebugManager`` instance via ``install_debug_extensions(app)`` without
editing ``debug_manager.py`` on disk.
"""

from __future__ import annotations

import base64
import collections
import io
import json
import os
import plistlib
import re
import shlex
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import uuid
import zlib
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))


XCROSS_ROOT = Path(__file__).resolve().parents[2]
LOCAL_LLDB = XCROSS_ROOT / "toolchain" / "llvm" / "bin" / "lldb.exe"
DEPLOY_DIR = XCROSS_ROOT / "tools" / "xcross-deploy"
if str(XCROSS_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(XCROSS_ROOT / "tools"))
try:
    from xcross_core.python_runtime import find_runtime_python

    DEPLOY_PY = find_runtime_python(XCROSS_ROOT)
except Exception:
    _venv_py = DEPLOY_DIR / ".venv" / "Scripts" / "python.exe"
    DEPLOY_PY = _venv_py if _venv_py.is_file() else Path(sys.executable)
WORKER_SCRIPT = _HERE / "usb_lldb_worker.py"
RT_SCRIPT = _HERE / "lldb_rt.py"
MAC_USER = os.environ.get("XCROSS_MAC_USER") or "fengwei"
MAC_TMP = f"/Users/{MAC_USER}/Desktop/XCodeCross/tmp"

_RT_LOCK = threading.Lock()
_RT_B64: str | None = None

_SRC_EXTS = {".m", ".mm", ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".swift"}


def _rt_code_b64() -> str:
    global _RT_B64
    with _RT_LOCK:
        if _RT_B64 is None:
            src = RT_SCRIPT.read_text(encoding="utf-8")
            _RT_B64 = base64.b64encode(zlib.compress(src.encode("utf-8"), 9)).decode("ascii")
        return _RT_B64


def _esc_dq(value: Any) -> str:
    s = str(value or "")
    bs = chr(92)
    return s.replace(bs, bs + bs).replace(chr(34), bs + chr(34))


def _log_meta(dm, text: str) -> None:
    dm.bus.publish("debug_log", {"line": text.rstrip("\n") + "\n", "stream": "meta"})


def _remove_quietly(p: Path | str) -> None:
    try:
        Path(p).unlink(missing_ok=True)
    except Exception:
        pass


def _kill_proc_tree(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    if os.name == "nt" and pid:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=6,
            )
        except Exception:
            pass
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=1.5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _set_state(dm, updates: dict[str, Any]) -> None:
    with dm._lock:
        dm.state.update(updates)


_MAC_HELPER_SRC = r'''import json
import os
import subprocess
import sys


def list_oso(exe):
    data = open(exe, "rb").read()
    found = set()
    for chunk in data.split(b"\x00"):
        if b"xc_build_sim" in chunk and (chunk.endswith(b".o") or b".a(" in chunk):
            found.add(chunk.decode("utf-8"))
    return sorted(found)


def build_dsym(exe, work, map_file):
    mapping = json.loads(open(map_file, "r", encoding="utf-8").read())
    data = bytearray(open(exe, "rb").read())
    for old, new in mapping.items():
        ob = old.encode("utf-8")
        nb = new.encode("utf-8")
        idx = data.find(ob)
        if idx < 0:
            raise RuntimeError("OSO path not found: " + old)
        if data[idx + len(ob)] != 0:
            raise RuntimeError("OSO string not null terminated: " + old)
        if len(nb) > len(ob):
            raise RuntimeError("Replacement path too long: " + new)
        data[idx:idx + len(ob)] = nb + b"\x00" * (len(ob) - len(nb))
    out_exe = os.path.join(work, "exe_link")
    with open(out_exe, "wb") as f:
        f.write(bytes(data))
    os.chmod(out_exe, 0o755)
    dsym_dir = os.path.join(work, "out.dSYM")
    env = dict(os.environ)
    env["DEVELOPER_DIR"] = subprocess.check_output(["xcode-select", "-p"], text=True).strip()
    r = subprocess.run(
        ["xcrun", "dsymutil", "--no-object-timestamp", "-o", dsym_dir, out_exe],
        capture_output=True, text=True, env=env,
    )
    print("dsym_rc:", r.returncode)
    if r.stderr.strip():
        print("dsym_err:", r.stderr.strip())
    dwarf_file = os.path.join(dsym_dir, "Contents", "Resources", "DWARF", "exe_link")
    if r.returncode != 0 or not os.path.isfile(dwarf_file):
        raise RuntimeError("dsymutil failed rc=%s: %s" % (r.returncode, r.stderr.strip()))
    print("DWARF_FILE=" + dwarf_file)


def main():
    mode = sys.argv[1]
    if mode == "list":
        print("OSO_JSON=" + json.dumps(list_oso(sys.argv[2])))
    elif mode == "build":
        build_dsym(sys.argv[2], sys.argv[3], sys.argv[4])
    else:
        raise SystemExit("unknown mode: " + mode)


if __name__ == "__main__":
    main()
'''


def _send_raw(dm, data: str) -> bool:
    ch = getattr(dm, "_ext_channel", None)
    if ch is not None:
        try:
            ch.sendall(data.encode("utf-8"))
            return True
        except Exception:
            return False
    proc = getattr(dm, "_proc", None)
    if proc is not None and getattr(proc, "stdin", None) is not None:
        try:
            proc.stdin.write(data)
            proc.stdin.flush()
            return True
        except Exception:
            return False
    return False


def _session_alive(dm) -> bool:
    if not getattr(dm, "_ext_active", False):
        return False
    if getattr(dm, "_ext_stop_flag", None) is not None and dm._ext_stop_flag.is_set():
        return False
    ch = getattr(dm, "_ext_channel", None)
    if ch is not None:
        try:
            return not ch.closed
        except Exception:
            return False
    proc = getattr(dm, "_proc", None)
    if proc is not None:
        try:
            return proc.poll() is None
        except Exception:
            return False
    return False


def _snap_cmd(op: str, ctrl: dict[str, Any]) -> str:
    cb64 = base64.b64encode(json.dumps(ctrl).encode("utf-8")).decode("ascii")
    code_b64 = _rt_code_b64()
    return (
        "script exec(__import__('zlib').decompress(__import__('base64').b64decode('"
        + code_b64
        + "')).decode('utf-8'), {'__XC_OP__': "
        + json.dumps(op)
        + ", '__XC_CTRL__': __import__('json').loads(__import__('base64').b64decode('"
        + cb64
        + "').decode('utf-8'))})"
    )


def _is_quiet_cmd(cmd: str) -> bool:
    if not cmd.startswith("script exec("):
        return False
    return ("decompress(" in cmd) or ("stdout.write" in cmd) or ("XCST" in cmd)


def _handle_line(dm, raw_line: str, stream: str = "stdout") -> None:
    line = str(raw_line).rstrip("\r").rstrip("\n")

    m_snap = re.search(r"__XC_SNAP_([A-Za-z0-9+/=]+)__END__", line)
    if m_snap:
        try:
            payload = json.loads(base64.b64decode(m_snap.group(1)).decode("utf-8"))
            if not isinstance(payload, dict):
                payload = {"value": payload}
        except Exception as exc:
            payload = {"error": f"{type(exc).__name__}: {exc}"}
        with dm._ext_snap_lock:
            dm._ext_snap_result = payload
            dm._ext_snap_event.set()
        return

    matched_tok = None
    matched_ev = None
    with dm._ext_sent_lock:
        for tok, (ev, _buf) in list(dm._sentinels.items()):
            if tok in line and "stdout.write" not in line:
                matched_tok = tok
                matched_ev = ev
                break
        if matched_tok is not None:
            dm._sentinels.pop(matched_tok, None)
            if dm._ext_current_tok == matched_tok:
                dm._ext_current_tok = None
    if matched_ev is not None:
        matched_ev.set()
        return

    is_sent_echo = ("stdout.write" in line and "DONE_" in line) or ("script exec(" in line and "DONE_" in line)
    is_snap_echo = "script exec(" in line and ("decompress(" in line or "XCST" in line)
    is_state_out = "XCSTATE2:" in line

    with dm._ext_sent_lock:
        cur = dm._ext_current_tok
        if cur and cur in dm._sentinels and not (is_sent_echo or is_snap_echo):
            dm._sentinels[cur][1].append(line)

    stripped = line.strip()
    is_prompt_only = stripped in ("", "(lldb)", "(lldb) ")
    if not (is_sent_echo or is_snap_echo or is_state_out or "__XC_SNAP_" in line or is_prompt_only):
        st = stream if stream in ("stdout", "stderr", "meta", "input") else "stdout"
        dm.bus.publish("debug_log", {"line": line + "\n", "stream": st})

    if "Process " in line and "exited with status" in line:
        with dm._lock:
            if dm.state.get("status") not in ("idle", "error"):
                dm.state["status"] = "exited"
                dm.state["stop_reason"] = stripped
                dm.state["stopped_file"] = ""
                dm.state["stopped_line"] = 0
        dm.bus.publish("debug_state", dm.get_state())


def _exec_sync(dm, command: str, timeout: float = 15.0) -> str:
    cmd = str(command or "").rstrip("\n")
    if not cmd.strip():
        return ""
    serial_lock = dm._cmd_serial_lock
    if not serial_lock.acquire(timeout=max(float(timeout), 5.0)):
        return ""
    tok = ""
    ev: threading.Event | None = None
    buf: list[str] = []
    try:
        if not _session_alive(dm):
            return ""
        h = uuid.uuid4().hex[:12]
        tok = "__XC_DONE_" + h + "__"
        ev = threading.Event()
        with dm._ext_sent_lock:
            dm._sentinels[tok] = (ev, buf)
            dm._ext_current_tok = tok

        if not _is_quiet_cmd(cmd) and getattr(dm, "_ext_channel", None) is None:
            dm.bus.publish("debug_log", {"line": "(lldb) " + cmd + "\n", "stream": "input"})

        sl = "script import sys as _s; _ = _s.stdout.write('__XC_' + 'DONE_" + h + "__' + chr(10)); _s.stdout.flush()"
        ok = _send_raw(dm, cmd + "\n" + sl + "\n")
        if not ok:
            return ""
        ev.wait(timeout=float(timeout))
        return "\n".join(buf)
    finally:
        if tok:
            with dm._ext_sent_lock:
                dm._sentinels.pop(tok, None)
                if dm._ext_current_tok == tok:
                    dm._ext_current_tok = None
        try:
            serial_lock.release()
        except RuntimeError:
            pass


def _call_rt(dm, op: str, ctrl: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    if not _session_alive(dm):
        return {"error": "No active LLDB session"}
    rt_lock = dm._ext_rt_lock
    with rt_lock:
        with dm._ext_snap_lock:
            dm._ext_snap_result = {}
            dm._ext_snap_event.clear()
        _exec_sync(dm, _snap_cmd(op, ctrl), timeout=timeout)
        res = dict(dm._ext_snap_result)
        if not res:
            dm._ext_snap_event.wait(1.5)
            res = dict(dm._ext_snap_result)
        return res


def _channel_reader(dm, ch, stop_flag: threading.Event, gen: int) -> None:
    bufs = [bytearray(), bytearray()]
    while not stop_flag.is_set() and dm._ext_gen == gen:
        got = False
        try:
            if ch.recv_ready():
                data = ch.recv(65536)
                if data:
                    bufs[0].extend(data)
                    got = True
            if ch.recv_stderr_ready():
                data = ch.recv_stderr(65536)
                if data:
                    bufs[1].extend(data)
                    got = True
        except socket.timeout:
            pass
        except Exception:
            break

        for idx, buf in enumerate(bufs):
            st_name = "stdout" if idx == 0 else "stderr"
            while True:
                pos = buf.find(b"\n")
                if pos < 0:
                    break
                line_b = bytes(buf[:pos]).decode("utf-8", "replace")
                del buf[:pos + 1]
                if line_b.endswith("\r"):
                    line_b = line_b[:-1]
                if stop_flag.is_set() or dm._ext_gen != gen:
                    break
                _handle_line(dm, line_b, st_name)

        if not got:
            if getattr(ch, "closed", False):
                break
            stop_flag.wait(0.05)


def _popen_reader(dm, proc: subprocess.Popen, stop_flag: threading.Event, gen: int, stream_name: str = "stdout") -> None:
    pipe = proc.stdout
    if pipe is None:
        return
    try:
        for line in pipe:
            if stop_flag.is_set() or dm._ext_gen != gen:
                break
            _handle_line(dm, str(line).rstrip("\r\n"), stream_name)
    except Exception:
        pass


def _map_to_local_file(dm, filename: str) -> str:
    if not filename:
        return ""
    norm = str(filename).replace(chr(92), "/")
    try:
        p = Path(norm)
        if p.is_file():
            return str(p.resolve())
    except Exception:
        pass
    proj = dm._project_dir
    if not proj:
        return str(filename)

    now = time.time()
    cache = getattr(dm, "_local_source_cache", None)
    entries = None
    if cache and isinstance(cache, tuple) and len(cache) == 2 and now - cache[0] < 5.0:
        entries = cache[1]
    if entries is None:
        entries = []
        try:
            for f in Path(proj).rglob("*"):
                try:
                    if f.is_file() and f.suffix.lower() in _SRC_EXTS:
                        rp = f.resolve()
                        s = str(rp).replace(chr(92), "/")
                        entries.append((s.lower(), rp, f.name.lower()))
                except Exception:
                    continue
        except Exception:
            pass
        dm._local_source_cache = (now, entries)

    target = norm.lower().strip()
    segs = [s for s in target.split("/") if s]
    tails = []
    for n in range(min(len(segs), 6), 1, -1):
        tails.append("/".join(segs[-n:]))
    for tail in tails:
        for low_full, real_p, _nm in entries:
            if low_full.endswith("/" + tail):
                return str(real_p)
    base = segs[-1] if segs else ""
    if base:
        for _low_full, real_p, nm in entries:
            if nm == base:
                return str(real_p)
    return str(filename)


def _probe_cmd() -> str:
    nl = chr(10)
    src = nl.join([
        "import sys as _s",
        "p = lldb.debugger.GetSelectedTarget().GetProcess()",
        "ok = bool(p and p.IsValid())",
        "_st = lldb.SBDebugger.StateAsCString(p.GetState()) if ok else 'no-target'",
        "_sid = int(p.GetStopID()) if ok else 0",
        "_pid = int(p.GetProcessID()) if ok else 0",
        "_s.stdout.write('XCST' + 'ATE2:%s:%d:%d' % (_st, _sid, _pid) + chr(10))",
        "_s.stdout.flush()",
    ])
    return "script exec(" + repr(src) + ")"


def _refresh_watches_values(dm) -> list[dict[str, Any]]:
    watches = dm.state.get("watches") or []
    if not watches or not _session_alive(dm):
        return watches
    exprs = [str(w.get("expr") or "") for w in watches]
    res = _call_rt(dm, "eval", {"exprs": exprs}, timeout=12)
    results = res.get("results") if isinstance(res, dict) else None
    if not isinstance(results, list):
        return watches
    by_expr: dict[str, dict] = {}
    for item in results:
        if isinstance(item, dict) and "expr" in item and item["expr"] not in by_expr:
            by_expr[str(item["expr"])] = item
    for i, w in enumerate(watches):
        item = by_expr.get(exprs[i]) or (results[i] if i < len(results) and isinstance(results[i], dict) else {})
        if item:
            if "error" in item:
                w["value"] = item.get("error") or ""
                w["error"] = item.get("error")
            else:
                w["value"] = item.get("value") or item.get("summary") or ""
                w["summary"] = item.get("summary") or w["value"]
                w["type"] = item.get("type") or ""
                w.pop("error", None)
    return watches


def _safe_is_file(p: str) -> bool:
    if not p:
        return False
    try:
        return Path(p).is_file()
    except Exception:
        return False


def _apply_snapshot(dm, gen: int | None = None, force_status: str | None = None) -> bool:
    snap = _call_rt(dm, "snapshot", {}, timeout=15)
    if not isinstance(snap, dict) or snap.get("error"):
        return False
    if gen is not None and dm._ext_gen != gen:
        return False

    state_s = str(snap.get("proc_state") or "")
    frames = []
    for f in snap.get("frames") or []:
        if not isinstance(f, dict):
            continue
        raw_f = f.get("file") or ""
        mapped = _map_to_local_file(dm, raw_f) if raw_f else ""
        f["file"] = mapped or raw_f
        if f["file"]:
            f["display_file"] = str(f["file"]).replace(chr(92), "/").split("/")[-1]
        frames.append(f)

    threads = []
    for t in snap.get("threads") or []:
        if not isinstance(t, dict):
            continue
        tfs = []
        for tf in t.get("frames") or []:
            if isinstance(tf, dict):
                rtf = tf.get("file") or ""
                mt = _map_to_local_file(dm, rtf) if rtf else ""
                tf["file"] = mt or rtf
                tfs.append(tf)
        t["frames"] = tfs
        threads.append(t)

    stopped_file = ""
    stopped_line = 0
    for f in frames:
        ln = int(f.get("line") or 0)
        fp = str(f.get("file") or "")
        if fp and ln > 0 and _safe_is_file(fp):
            stopped_file, stopped_line = fp, ln
            break
    if not stopped_file:
        for f in frames:
            ln = int(f.get("line") or 0)
            fp = str(f.get("file") or "")
            if fp and ln > 0 and ("/" in fp or chr(92) in fp):
                stopped_file, stopped_line = fp, ln
                break

    if force_status:
        new_status = force_status
    elif state_s == "exited":
        new_status = "exited"
    elif state_s == "stopped":
        new_status = "paused"
    elif state_s == "running":
        new_status = "running"
    else:
        new_status = dm.state.get("status") or "running"

    stop_reason = str(snap.get("stop_reason") or dm.state.get("stop_reason") or "")
    pid_val = snap.get("pid")
    updates: dict[str, Any] = {
        "status": new_status,
        "threads": threads,
        "frames": frames,
        "registers": snap.get("registers") or [],
        "selected_thread": snap.get("selected_thread") or 0,
    }
    if new_status == "exited":
        updates.update({
            "stopped_file": "",
            "stopped_line": 0,
            "variables": [],
            "stop_reason": stop_reason or "process exited",
            "pid": int(pid_val) if pid_val else dm.state.get("pid"),
        })
    elif new_status == "paused":
        updates.update({
            "stopped_file": stopped_file,
            "stopped_line": stopped_line,
            "variables": snap.get("variables") or [],
            "stop_reason": stop_reason or "breakpoint",
            "pid": int(pid_val) if pid_val else dm.state.get("pid"),
        })
    else:
        updates.update({
            "pid": int(pid_val) if pid_val else dm.state.get("pid"),
            "stop_reason": stop_reason,
        })
    with dm._lock:
        dm.state.update(updates)
    if new_status == "paused" and snap.get("stop_id") is not None:
        dm._ext_last_stopid = int(snap.get("stop_id"))

    if new_status == "paused" and dm.state.get("watches"):
        _refresh_watches_values(dm)

    if gen is not None and dm._ext_gen != gen:
        return False
    dm.bus.publish("debug_state", dm.get_state())
    return True


def _watcher_loop(dm, gen: int, stop_flag: threading.Event) -> None:
    while not stop_flag.wait(0.4):
        try:
            if dm._ext_gen != gen or stop_flag.is_set() or not _session_alive(dm):
                return
            cur_status = dm.state.get("status")
            if cur_status not in ("running", "paused", "launching"):
                continue
            if not dm.state.get("pid") and cur_status != "launching":
                continue
            if time.time() < dm._ext_ignore_until:
                continue

            serial_lock = dm._cmd_serial_lock
            if not serial_lock.acquire(blocking=False):
                continue
            try:
                if not _session_alive(dm):
                    return
                out = _exec_sync(dm, _probe_cmd(), timeout=6)
            finally:
                try:
                    serial_lock.release()
                except RuntimeError:
                    pass

            if time.time() < dm._ext_ignore_until:
                continue
            m = re.search(r"XCSTATE2:([^:\r\n]+):(-?\d+):(-?\d+)", out or "")
            if not m:
                continue
            state_s = m.group(1).strip()
            stopid = int(m.group(2))

            if state_s == "stopped":
                if stopid != dm._ext_last_stopid or dm.state.get("status") != "paused":
                    dm._ext_last_stopid = stopid
                    _apply_snapshot(dm, gen=gen)
            elif state_s == "exited":
                with dm._lock:
                    need_pub = dm.state.get("status") != "exited"
                    if need_pub:
                        dm.state["status"] = "exited"
                        dm.state["stop_reason"] = "process exited"
                        dm.state["stopped_file"] = ""
                        dm.state["stopped_line"] = 0
                        dm.state["variables"] = []
                if need_pub:
                    dm.bus.publish("debug_state", dm.get_state())
            elif state_s == "running":
                with dm._lock:
                    need_pub = dm.state.get("status") == "paused"
                    if need_pub:
                        dm.state["status"] = "running"
                if need_pub:
                    dm.bus.publish("debug_state", dm.get_state())
        except Exception:
            continue


def _start_watcher(dm, gen: int, stop_flag: threading.Event) -> None:
    t = threading.Thread(target=_watcher_loop, args=(dm, gen, stop_flag), daemon=True)
    t.start()


def _action_cmd_thread(dm, lldb_cmd: str, gen: int, action: str, stop_flag: threading.Event) -> None:
    out = _exec_sync(dm, lldb_cmd, timeout=20)
    if dm._ext_gen != gen or stop_flag.is_set():
        return
    if action in ("step_over", "step_into", "step_out", "pause", "continue"):
        wait_s = 3.0 if action.startswith("step") else (1.0 if action == "pause" else 0.6)
        if "Process " in out and "stopped" in out and dm.state.get("status") == "running":
            dm._ext_ignore_until = 0.0
            _apply_snapshot(dm, gen=gen)
            return
        if stop_flag.wait(wait_s):
            return
        if dm._ext_gen != gen or dm.state.get("status") != "running":
            return
        dm._ext_ignore_until = 0.0
        _apply_snapshot(dm, gen=gen)


def send_action(dm, action: str, command: str = "") -> dict[str, Any]:
    if isinstance(action, dict):
        body = action
        action = str(body.get("action") or "")
        command = str(body.get("command") or command or "")
    action = str(action or "")
    if action == "stop":
        return dm.stop_session()
    if not _session_alive(dm):
        return {"ok": False, "error": "No active LLDB session"}

    if action == "console":
        cmd = (command or "").strip()
        if not cmd:
            return {"ok": False, "error": "Empty command"}
        out = _exec_sync(dm, cmd, timeout=15)
        return {"ok": True, "output": out}

    if action == "detach":
        lldb_cmd = "process detach"
        out = _exec_sync(dm, lldb_cmd, timeout=10)
        _set_state(dm, {
            "status": "exited",
            "stop_reason": "detached" if "error:" not in (out or "") else (out.strip()[-200:]),
            "stopped_file": "",
            "stopped_line": 0,
        })
        dm.bus.publish("debug_state", dm.get_state())
        return {"ok": True, "dispatched": lldb_cmd}

    cmd_map = {
        "continue": "process continue",
        "pause": "process interrupt",
        "step_over": "thread step-over",
        "step_into": "thread step-in",
        "step_out": "thread step-out",
    }
    lldb_cmd = cmd_map.get(action, (command or "").strip())
    if not lldb_cmd:
        return {"ok": False, "error": "Empty command"}

    dm._ext_ignore_until = time.time() + (0.2 if action == "pause" else 0.3)
    _set_state(dm, {"status": "running"})
    dm.bus.publish("debug_state", dm.get_state())

    gen = dm._ext_gen
    stop_flag = dm._ext_stop_flag
    t = threading.Thread(target=_action_cmd_thread, args=(dm, lldb_cmd, gen, action, stop_flag), daemon=True)
    t.start()
    return {"ok": True, "dispatched": lldb_cmd}


def _bp_kind(bp: dict[str, Any]) -> str:
    k = bp.get("kind")
    if k == "exception" or bp.get("exc_lang") or bp.get("exception_lang"):
        return "exception"
    if k == "symbol" or bp.get("symbol"):
        return "symbol"
    return "line"


def _bp_signature(bp: dict[str, Any]) -> tuple:
    kind = _bp_kind(bp)
    f = str(bp.get("file") or "").replace(chr(92), "/").lower()
    base = f.split("/")[-1]
    return (
        kind,
        str(bp.get("symbol") or ""),
        str(bp.get("exc_lang") or bp.get("exception_lang") or "c++"),
        base,
        int(bp.get("line") or 0),
    )


def _bp_ids_str(bp: dict[str, Any]) -> str:
    return " ".join(str(int(i)) for i in (bp.get("lldb_ids") or []))


def _bp_set_command(bp: dict[str, Any]) -> str:
    kind = _bp_kind(bp)
    cond = str(bp.get("condition") or "")
    if kind == "exception":
        lang = str(bp.get("exc_lang") or bp.get("exception_lang") or "c++")
        if lang not in ("c++", "objc"):
            lang = "c++"
        return "breakpoint set --language-exception " + lang
    if kind == "symbol":
        sym = str(bp.get("symbol") or bp.get("name") or "")
        return 'breakpoint set --name "' + _esc_dq(sym) + '"'
    fpath = str(bp.get("file") or "")
    base = Path(fpath).name if fpath else str(bp.get("name") or "")
    cmd = 'breakpoint set --file "' + _esc_dq(base) + '" --line ' + str(int(bp.get("line") or 0))
    if cond.strip():
        cmd += ' --condition "' + _esc_dq(cond) + '"'
    return cmd


def _create_bp_in_lldb(dm, bp: dict[str, Any], timeout: float = 15.0) -> str:
    cmd = _bp_set_command(bp)
    out = _exec_sync(dm, cmd, timeout=timeout)
    if _bp_kind(bp) == "exception" and "error:" in (out or ""):
        lang = str(bp.get("exc_lang") or bp.get("exception_lang") or "c++")
        out = _exec_sync(dm, "breakpoint set -E " + lang, timeout=timeout)
    ids: list[int] = []
    for m in re.finditer(r"Breakpoint (\d+)", out or ""):
        v = int(m.group(1))
        if v not in ids:
            ids.append(v)
    bp["lldb_ids"] = ids
    if bp.get("enabled", True) is False and ids:
        _exec_sync(dm, "breakpoint disable " + _bp_ids_str(bp), timeout=10)
    return out


def _sync_all_breakpoints(dm) -> None:
    for bp in list(dm.breakpoints):
        if _bp_kind(bp) == "line" and (not bp.get("file") or not int(bp.get("line") or 0)):
            continue
        _create_bp_in_lldb(dm, bp, timeout=20)


def _norm_path_key(p: str) -> str:
    try:
        return os.path.normcase(str(Path(str(p)).resolve())).lower()
    except Exception:
        return str(p or "").replace(chr(92), "/").lower()


def toggle_breakpoint(dm, file_path: Any, line: Any = None, condition: str = "") -> dict[str, Any]:
    if isinstance(file_path, dict):
        body = file_path
        file_path = body.get("file") or body.get("path") or ""
        line = body.get("line")
        condition = str(body.get("condition") or condition or "")
    condition = condition or ""
    norm = str(Path(str(file_path)).resolve()) if file_path else ""
    key = _norm_path_key(norm)

    removed = False
    removed_bp = None
    added_bp = None
    with dm._lock:
        for i, bp in enumerate(dm.breakpoints):
            if _bp_kind(bp) != "line":
                continue
            same_file = _norm_path_key(str(bp.get("file") or "")) == key
            if same_file and int(bp.get("line") or 0) == int(line or 0):
                removed_bp = dm.breakpoints.pop(i)
                removed = True
                break
        if not removed:
            added_bp = {
                "id": f"bp-{uuid.uuid4().hex[:8]}",
                "file": norm,
                "name": Path(norm).name if norm else "",
                "line": int(line or 0),
                "enabled": True,
                "condition": condition,
                "hit_count": 0,
                "kind": "line",
                "lldb_ids": [],
            }
            dm.breakpoints.append(added_bp)
    dm._save_breakpoints()

    if _session_alive(dm):
        if added_bp is not None:
            _create_bp_in_lldb(dm, added_bp, timeout=12)
        elif removed_bp is not None:
            ids_s = _bp_ids_str(removed_bp)
            base = str(removed_bp.get("name") or Path(norm).name)
            if ids_s:
                _exec_sync(dm, "breakpoint delete " + ids_s, timeout=10)
            else:
                _exec_sync(dm, 'breakpoint clear -f "' + _esc_dq(base) + '" -l ' + str(int(line or 0)), timeout=10)

    bps = list(dm.breakpoints)
    dm.bus.publish("breakpoints_changed", {"breakpoints": bps})
    return {"ok": True, "removed": removed, "breakpoint": added_bp, "breakpoints": bps}


def upsert_breakpoint(dm, body: dict[str, Any] | None = None, **kw) -> dict[str, Any]:
    data: dict[str, Any] = dict(body or {}) if isinstance(body, dict) else {}
    data.update(kw)
    kind_in = str(data.get("kind") or "")
    if data.get("exception_lang") or data.get("exc_lang"):
        kind_in = "exception"
    elif kind_in not in ("symbol", "exception", "line"):
        kind_in = "symbol" if data.get("symbol") else "line"

    found = None
    with dm._lock:
        if data.get("id"):
            for bp in dm.breakpoints:
                if bp.get("id") == data["id"]:
                    found = bp
                    break
        if found is None and kind_in == "line" and data.get("file") and data.get("line") is not None:
            key = _norm_path_key(str(data["file"]))
            for bp in dm.breakpoints:
                if _bp_kind(bp) == "line" and _norm_path_key(str(bp.get("file") or "")) == key and int(bp.get("line") or 0) == int(data["line"]):
                    found = bp
                    break
        if found is None and kind_in == "symbol" and data.get("symbol"):
            for bp in dm.breakpoints:
                if _bp_kind(bp) == "symbol" and bp.get("symbol") == data.get("symbol"):
                    found = bp
                    break
        if found is None and kind_in == "exception":
            lang0 = str(data.get("exception_lang") or data.get("exc_lang") or "c++")
            for bp in dm.breakpoints:
                if _bp_kind(bp) == "exception" and str(bp.get("exc_lang") or "c++") == lang0:
                    found = bp
                    break

    is_new = found is None
    if found is None:
        bp = {
            "id": str(data.get("id") or f"bp-{uuid.uuid4().hex[:8]}"),
            "file": "",
            "name": "",
            "line": 0,
            "enabled": True,
            "condition": "",
            "hit_count": 0,
            "kind": kind_in,
            "lldb_ids": [],
        }
        with dm._lock:
            dm.breakpoints.append(bp)
    else:
        bp = found

    old_sig = _bp_signature(bp)
    old_cond = str(bp.get("condition") or "")
    had_ids = bool(bp.get("lldb_ids"))

    with dm._lock:
        bp["kind"] = kind_in
        if "enabled" in data and data["enabled"] is not None:
            bp["enabled"] = bool(data["enabled"])
        else:
            bp.setdefault("enabled", True)
        if "condition" in data:
            bp["condition"] = str(data.get("condition") or "")

        if kind_in == "symbol":
            sym = str(data.get("symbol") or bp.get("symbol") or "")
            bp["symbol"] = sym
            bp["name"] = sym
            bp["file"] = str(bp.get("file") or "")
            bp["line"] = int(bp.get("line") or 0)
            bp["condition"] = str(bp.get("condition") or "")
        elif kind_in == "exception":
            lang = str(data.get("exception_lang") or data.get("exc_lang") or bp.get("exc_lang") or "c++")
            bp["exc_lang"] = lang
            bp["exception_lang"] = lang
            bp["name"] = lang + " exception"
            bp["file"] = str(bp.get("file") or "")
            bp["line"] = int(bp.get("line") or 0)
            bp["condition"] = str(bp.get("condition") or "")
        else:
            fval = data.get("file") or bp.get("file") or ""
            fstr = str(Path(str(fval)).resolve()) if fval else ""
            bp["file"] = fstr
            bp["name"] = Path(fstr).name if fstr else str(bp.get("name") or "")
            if data.get("line") is not None:
                bp["line"] = int(data.get("line") or 0)
            else:
                bp["line"] = int(bp.get("line") or 0)
            bp["condition"] = str(bp.get("condition") or "")
        bp.setdefault("hit_count", 0)
        bp.setdefault("lldb_ids", [])

    new_sig = _bp_signature(bp)
    if _session_alive(dm):
        if is_new or new_sig != old_sig or not had_ids:
            if bp.get("lldb_ids") and (not is_new and new_sig != old_sig):
                _exec_sync(dm, "breakpoint delete " + _bp_ids_str(bp), timeout=10)
            _create_bp_in_lldb(dm, bp, timeout=15)
        else:
            ids_s = _bp_ids_str(bp)
            if ids_s:
                if "condition" in data or str(bp.get("condition") or "") != old_cond:
                    cond_cmd = 'breakpoint modify -c "' + _esc_dq(bp.get("condition") or "") + '" ' + ids_s
                    out_m = _exec_sync(dm, cond_cmd, timeout=12)
                    if "error:" in (out_m or ""):
                        _exec_sync(dm, "breakpoint delete " + ids_s, timeout=10)
                        _create_bp_in_lldb(dm, bp, timeout=15)
                        ids_s = _bp_ids_str(bp)
                verb = "enable" if bp.get("enabled", True) else "disable"
                if ids_s:
                    _exec_sync(dm, f"breakpoint {verb} " + ids_s, timeout=10)
            else:
                _create_bp_in_lldb(dm, bp, timeout=15)
    dm._save_breakpoints()
    bps = list(dm.breakpoints)
    dm.bus.publish("breakpoints_changed", {"breakpoints": bps})
    return {"ok": True, "breakpoint": bp, "breakpoints": bps}


def set_breakpoint_enabled(dm, bp_id: Any, enabled: Any = None) -> dict[str, Any]:
    if isinstance(bp_id, dict):
        body = bp_id
        bp_id = body.get("id") or body.get("bp_id")
        enabled = body.get("enabled", enabled)
    targets: list[dict[str, Any]] = []
    with dm._lock:
        for bp in dm.breakpoints:
            if bp.get("id") == bp_id:
                bp["enabled"] = bool(enabled)
                targets.append(bp)
    dm._save_breakpoints()

    if _session_alive(dm):
        for bp in targets:
            ids_s = _bp_ids_str(bp)
            verb = "enable" if bp.get("enabled", True) else "disable"
            if ids_s:
                _exec_sync(dm, f"breakpoint {verb} " + ids_s, timeout=12)
            elif enabled:
                _create_bp_in_lldb(dm, bp, timeout=12)

    bps = list(dm.breakpoints)
    dm.bus.publish("breakpoints_changed", {"breakpoints": bps})
    return {"ok": True, "breakpoints": bps}


def clear_breakpoints(dm, body: Any = None, **kw) -> dict[str, Any]:
    with dm._lock:
        dm.breakpoints = []
    dm._save_breakpoints()
    if _session_alive(dm):
        _exec_sync(dm, "breakpoint delete -f", timeout=10)
    dm.bus.publish("breakpoints_changed", {"breakpoints": []})
    return {"ok": True, "breakpoints": []}


def delete_breakpoint(dm, id: Any = None, bp_id: Any = None, body: Any = None, **kw) -> dict[str, Any]:
    bid = id or bp_id or kw.get("bp_id") or kw.get("id")
    if isinstance(body, dict):
        bid = bid or body.get("id") or body.get("bp_id")
    removed = False
    removed_ids: list[str] = []
    with dm._lock:
        kept = []
        for bp in dm.breakpoints:
            if bid is not None and str(bp.get("id")) == str(bid):
                removed = True
                removed_ids.extend(str(i) for i in (bp.get("lldb_ids") or []))
                continue
            kept.append(bp)
        dm.breakpoints = kept
    dm._save_breakpoints()
    if removed and _session_alive(dm):
        if removed_ids:
            _exec_sync(dm, "breakpoint delete " + " ".join(removed_ids), timeout=10)
    bps = list(dm.breakpoints)
    dm.bus.publish("breakpoints_changed", {"breakpoints": bps})
    return {"ok": True, "removed": removed, "breakpoints": bps}


def expand_variable(dm, ref: Any = None, body: Any = None, **kw) -> dict[str, Any]:
    if ref is None:
        ref = kw.get("ref") or kw.get("variable_ref")
    if isinstance(ref, dict):
        ref = ref.get("ref") or ""
    if ref is None and isinstance(body, dict):
        ref = body.get("ref") or ""
    res = _call_rt(dm, "expand", {"ref": str(ref or "")}, timeout=15)
    children = res.get("children") if isinstance(res, dict) else None
    out: dict[str, Any] = {"ok": True, "children": children if isinstance(children, list) else []}
    if isinstance(res, dict) and res.get("error"):
        out["error"] = res.get("error")
    return out


def _normalize_exprs_arg(exprs: Any, expr: Any = None, expression: Any = None, body: Any = None) -> list[str]:
    val = exprs
    if val is None or (isinstance(val, list) and not val):
        if expr is not None:
            val = expr
        elif expression is not None:
            val = expression
        elif isinstance(body, dict):
            val = body.get("exprs") or body.get("expressions") or body.get("expr") or body.get("expression") or []
    if isinstance(val, str):
        return [val]
    if isinstance(val, dict):
        v2 = val.get("exprs") or val.get("expressions") or val.get("expr") or val.get("expression") or []
        return [str(x) for x in v2] if isinstance(v2, list) else [str(v2)]
    return [str(x) for x in (val or [])]


def evaluate_expr(dm, exprs: Any = None, expr: Any = None, expression: Any = None, body: Any = None, **kw) -> dict[str, Any]:
    expr_list = _normalize_exprs_arg(exprs, expr, expression, body)
    res = _call_rt(dm, "eval", {"exprs": expr_list}, timeout=15)
    results = res.get("results") if isinstance(res, dict) else None
    out: dict[str, Any] = {"ok": True, "results": results if isinstance(results, list) else []}
    if isinstance(res, dict) and res.get("error"):
        out["error"] = res.get("error")
    return out


def evaluate_exprs(dm, exprs: Any = None, expressions: Any = None, body: Any = None, **kw) -> dict[str, Any]:
    if exprs is None:
        exprs = expressions
    return evaluate_expr(dm, exprs=exprs, body=body, **kw)


def add_watch(dm, expr: Any = None, expression: Any = None, body: Any = None, **kw) -> dict[str, Any]:
    if isinstance(expr, dict):
        expr = expr.get("expr") or expr.get("expression")
    if expr is None:
        expr = expression or kw.get("watch") or (body.get("expr") if isinstance(body, dict) else None)
    s = str(expr or "").strip()
    if not s:
        return {"ok": False, "error": "empty expr", "watches": list(dm.state.get("watches") or [])}
    with dm._lock:
        watches = dm.state.setdefault("watches", [])
        if not any(w.get("expr") == s for w in watches):
            watches.append({"expr": s, "value": "", "type": "", "summary": ""})
    if _session_alive(dm) and dm.state.get("status") == "paused":
        _refresh_watches_values(dm)
    out_w = list(dm.state.get("watches") or [])
    dm.bus.publish("debug_state", dm.get_state())
    return {"ok": True, "watches": out_w}


def remove_watch(dm, expr: Any = None, body: Any = None, **kw) -> dict[str, Any]:
    if isinstance(expr, dict):
        expr = expr.get("expr") or expr.get("expression")
    if expr is None:
        expr = kw.get("expression") or (body.get("expr") if isinstance(body, dict) else None)
    s = str(expr or "")
    with dm._lock:
        dm.state["watches"] = [w for w in (dm.state.get("watches") or []) if w.get("expr") != s]
    out_w = list(dm.state.get("watches") or [])
    dm.bus.publish("debug_state", dm.get_state())
    return {"ok": True, "watches": out_w}


def clear_watches(dm, body: Any = None, **kw) -> dict[str, Any]:
    with dm._lock:
        dm.state["watches"] = []
    dm.bus.publish("debug_state", dm.get_state())
    return {"ok": True, "watches": []}


def stop_session(dm, body: Any = None, **kw) -> dict[str, bool]:
    life_lock = dm._ext_lifecycle_lock
    life_lock.acquire()
    try:
        old_stop = getattr(dm, "_ext_stop_flag", None)
        if (
            getattr(dm, "_ext_channel", None) is not None
            and getattr(dm, "_ext_active", False)
            and not (old_stop is not None and old_stop.is_set())
            and dm.state.get("status") in ("paused", "running")
        ):
            try:
                dm._ext_ignore_until = time.time() + 10.0
                _exec_sync(dm, "process detach", timeout=8)
            except Exception:
                pass
        if old_stop is not None:
            old_stop.set()
        dm._ext_gen = int(getattr(dm, "_ext_gen", 0)) + 1

        with dm._ext_sent_lock:
            for ev, _buf in list(dm._sentinels.values()):
                try:
                    ev.set()
                except Exception:
                    pass
            dm._sentinels.clear()
            dm._ext_current_tok = None
        dm._ext_snap_event.set()

        ch = dm._ext_channel
        proc = dm._proc
        kind = dm._ext_proc_kind
        tag = dm._ext_remote_tag
        status_file = dm._ext_status_file

        dm._ext_channel = None
        dm._proc = None
        dm._ext_active = False
        dm._ext_proc_kind = ""
        dm._ext_remote_tag = ""
        dm._ext_status_file = ""

        if ch is not None:
            try:
                ch.sendall(b"quit\n")
            except Exception:
                pass
            try:
                ch.close()
            except Exception:
                pass

        if proc is not None:
            alive = False
            try:
                alive = proc.poll() is None
            except Exception:
                pass
            if alive:
                if kind == "worker":
                    _kill_proc_tree(proc)
                else:
                    try:
                        if proc.stdin:
                            proc.stdin.write("process detach\nquit\n")
                            proc.stdin.flush()
                        proc.wait(timeout=2.5)
                    except Exception:
                        _kill_proc_tree(proc)
            if getattr(proc, "poll", None) is not None:
                try:
                    if proc.poll() is None:
                        _kill_proc_tree(proc)
                except Exception:
                    pass
            for pipe_name in ("stdin", "stdout", "stderr"):
                pipe = getattr(proc, pipe_name, None)
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass

        if status_file:
            _remove_quietly(status_file)

        watches = list(dm.state.get("watches") or [])
        with dm._lock:
            dm.state.update({
                "status": "idle",
                "pid": None,
                "stop_reason": "",
                "stopped_file": "",
                "stopped_line": 0,
                "threads": [],
                "frames": [],
                "variables": [],
                "registers": [],
                "watches": watches,
            })
            for bp in dm.breakpoints:
                bp["lldb_ids"] = []
        dm.bus.publish("debug_state", dm.get_state())
        return {"ok": True}
    finally:
        life_lock.release()


def _infer_bundle_id(app, req: dict[str, Any]) -> str:
    bid = str(req.get("bundle_id") or "").strip()
    if bid:
        return bid
    ws = getattr(app, "workspace", None)
    if ws is not None:
        for attr in ("bundle_id", "bundle_identifier", "product_bundle_identifier"):
            v = getattr(ws, attr, None)
            if isinstance(v, str) and v.strip():
                return v.strip()
    app_path = str(req.get("app_path") or req.get("local_app") or "")
    if app_path and Path(app_path).is_dir():
        plist_p = Path(app_path) / "Info.plist"
        if plist_p.is_file():
            try:
                pl = plistlib.loads(plist_p.read_bytes())
                val = pl.get("CFBundleIdentifier")
                if val:
                    return str(val)
            except Exception:
                pass
    return ""


def _local_app_exe(app_path: str) -> str:
    p = Path(app_path)
    if p.is_dir() and p.name.lower().endswith(".app"):
        macos_dir = p / "Contents" / "MacOS"
        plist_p = p / "Contents" / "Info.plist"
        if plist_p.is_file():
            try:
                pl = plistlib.loads(plist_p.read_bytes())
                val = pl.get("CFBundleExecutable")
                if val and (macos_dir / str(val)).is_file():
                    return str((macos_dir / str(val)).resolve())
            except Exception:
                pass
        if macos_dir.is_dir():
            exes = [f for f in macos_dir.iterdir() if f.is_file()]
            if exes:
                return str(exes[0].resolve())
        info_root = p / "Info.plist"
        if info_root.is_file():
            try:
                pl = plistlib.loads(info_root.read_bytes())
                val = pl.get("CFBundleExecutable")
                if val:
                    return str((p / str(val)).resolve())
            except Exception:
                pass
        return str((p / p.stem).resolve())
    return str(p.resolve())


def _apply_source_map(dm, req: dict[str, Any]) -> None:
    sm = req.get("remote_source_map") or req.get("source_map")
    pairs: list[tuple[str, str]] = []
    if isinstance(sm, dict):
        pairs = [(str(k), str(v)) for k, v in sm.items()]
    elif isinstance(sm, (list, tuple)):
        for item in sm:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                pairs.append((str(item[0]), str(item[1])))
    if not pairs:
        return
    cmd = "settings set target.source-map"
    for loc, rem in pairs:
        cmd += ' "' + _esc_dq(rem) + '" "' + _esc_dq(loc) + '"'
    _exec_sync(dm, cmd, timeout=15)


def _setup_target_and_breakpoints(dm, remote_exe: str, dwarf_file: str, req: dict[str, Any]) -> None:
    _exec_sync(dm, "settings set auto-confirm true", timeout=20)
    _exec_sync(dm, "settings set use-color false", timeout=20)
    _exec_sync(dm, "script lldb.debugger.SetAsync(True)", timeout=20)
    if remote_exe:
        tc = _exec_sync(dm, 'target create "' + _esc_dq(remote_exe) + '"', timeout=30)
        if "error:" in (tc or ""):
            _log_meta(dm, "[LLDB] target create 警告（继续尝试 attach/launch 自动建 target）: " + tc.strip().splitlines()[-1])
    if dwarf_file:
        _exec_sync(dm, 'target symbols add "' + _esc_dq(dwarf_file) + '"', timeout=40)
    _apply_source_map(dm, req)
    _sync_all_breakpoints(dm)


def _guard_gen(dm, gen: int, stop_flag: threading.Event) -> None:
    if dm._ext_gen != gen or stop_flag.is_set():
        raise InterruptedError("debug session superseded or stopped")


def _wait_proc_stopped(dm, timeout_s: float = 15.0) -> bool:
    end = time.time() + float(timeout_s)
    while time.time() < end and _session_alive(dm):
        out = _exec_sync(dm, _probe_cmd(), timeout=5)
        m = re.search(r"XCSTATE2:([^:\r\n]+):(-?\d+):(-?\d+)", out or "")
        if m and m.group(1).strip() == "stopped":
            return True
        time.sleep(0.25)
    return False


def _fail_session(dm, gen: int, exc: Exception) -> None:
    if dm._ext_gen != gen:
        return
    tag = dm._ext_remote_tag
    ch = dm._ext_channel
    if ch is not None:
        try:
            ch.close()
        except Exception:
            pass
    dm._ext_channel = None
    proc = dm._proc
    if proc is not None and dm._ext_proc_kind == "worker":
        _kill_proc_tree(proc)
        dm._proc = None
    msg = str(exc)
    _set_state(dm, {"status": "error", "stop_reason": msg[:800]})
    _log_meta(dm, "[LLDB Error] " + msg)
    dm.bus.publish("debug_state", dm.get_state())


def _run_local_session(dm, req: dict[str, Any], gen: int, stop_flag: threading.Event) -> None:
    try:
        lldb_exe = Path(str(req.get("lldb_path") or LOCAL_LLDB))
        if not lldb_exe.is_file():
            raise FileNotFoundError(f"Local lldb.exe not found at {lldb_exe}")
        raw_target = str(req.get("binary_path") or req.get("app_path") or "")
        target_bin = _local_app_exe(raw_target) if raw_target else ""
        if target_bin and not Path(target_bin).exists():
            raise FileNotFoundError("本地调试目标不存在: " + target_bin)

        cwd_s = str(dm._project_dir) if dm._project_dir and Path(dm._project_dir).is_dir() else None
        proc = subprocess.Popen(
            [str(lldb_exe), "--no-lldbinit"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=cwd_s,
        )
        if dm._ext_gen != gen or stop_flag.is_set():
            _kill_proc_tree(proc)
            return
        dm._proc = proc
        dm._ext_proc_kind = "local"
        dm._ext_active = True
        threading.Thread(target=_popen_reader, args=(dm, proc, stop_flag, gen, "stdout"), daemon=True).start()

        _exec_sync(dm, "settings set auto-confirm true", timeout=15)
        _exec_sync(dm, "settings set use-color false", timeout=15)
        _exec_sync(dm, "script lldb.debugger.SetAsync(True)", timeout=15)
        if target_bin:
            _exec_sync(dm, 'target create "' + _esc_dq(target_bin) + '"', timeout=30)
        dwarf_local = str(req.get("dwarf") or "")
        if dwarf_local and Path(dwarf_local).is_file():
            _exec_sync(dm, 'target symbols add "' + _esc_dq(dwarf_local) + '"', timeout=20)
        _apply_source_map(dm, req)
        _sync_all_breakpoints(dm)
        _guard_gen(dm, gen, stop_flag)

        auto_run = bool(req.get("auto_run", False))
        if auto_run:
            _start_watcher(dm, gen, stop_flag)
            _set_state(dm, {"status": "running"})
            dm.bus.publish("debug_state", dm.get_state())
            _exec_sync(dm, "process launch", timeout=25)
        else:
            _set_state(dm, {"status": "paused", "stop_reason": "Target loaded (offline symbol inspection ready)"})
            dm.bus.publish("debug_state", dm.get_state())
            _start_watcher(dm, gen, stop_flag)
    except InterruptedError:
        return
    except Exception as exc:
        _fail_session(dm, gen, exc)


def _usb_stderr_reader(dm, proc: subprocess.Popen, stop_flag: threading.Event, gen: int) -> None:
    pipe = proc.stderr
    if pipe is None:
        return
    sent_count = 0
    try:
        for line in pipe:
            s = str(line).rstrip("\r\n")
            if s:
                try:
                    dm._ext_usb_stderr.append(s)
                except Exception:
                    pass
                if sent_count < 2 and "Traceback" not in s:
                    sent_count += 1
                    dm.bus.publish("debug_log", {"line": s[:300] + "\n", "stream": "stderr"})
            if stop_flag.is_set() or dm._ext_gen != gen:
                break
    except Exception:
        pass


def _set_usb_error(dm, reason: str) -> None:
    _set_state(dm, {"status": "error", "stop_reason": reason[:900], "pid": None})
    dm.bus.publish("debug_log", {"line": "[USB iOS LLDB] " + reason[:900] + "\n", "stream": "stderr"})
    dm.bus.publish("debug_state", dm.get_state())


def _usb_monitor(dm, req: dict[str, Any], proc: subprocess.Popen, status_file: Path, gen: int, stop_flag: threading.Event) -> None:
    deadline = time.time() + 17.0
    try:
        while dm._ext_gen == gen:
            if stop_flag.wait(0.15):
                return
            if dm._ext_gen != gen:
                return
            if status_file.is_file():
                st = None
                try:
                    st = json.loads(status_file.read_text(encoding="utf-8"))
                except Exception:
                    st = None
                if isinstance(st, dict) and st.get("ready") is True:
                    dm._ext_usb_ready = True
                    _exec_sync(dm, "settings set auto-confirm true", timeout=15)
                    _exec_sync(dm, "settings set use-color false", timeout=15)
                    init_cmds = st.get("initial_cmds") or []
                    for c in init_cmds:
                        if dm._ext_gen != gen or stop_flag.is_set():
                            return
                        _exec_sync(dm, str(c), timeout=25)
                    _sync_all_breakpoints(dm)
                    _apply_snapshot(dm, gen=gen)
                    if dm.state.get("status") == "launching":
                        _set_state(dm, {"status": "running"})
                        dm.bus.publish("debug_state", dm.get_state())
                    _start_watcher(dm, gen, stop_flag)
                    if req.get("auto_run", False):
                        send_action(dm, "continue")
                    return

                if isinstance(st, dict) and st.get("ready") is False:
                    err = str(st.get("error") or "")
                    reason = "未检测到 USB 设备 / 无 USB 设备连接（no USB device connected）：" + err
                    _set_usb_error(dm, reason)
                    _kill_proc_tree(proc)
                    _remove_quietly(status_file)
                    if dm._ext_status_file == str(status_file):
                        dm._ext_status_file = ""
                    return

            if proc.poll() is not None:
                tail = list(getattr(dm, "_ext_usb_stderr", []))[-6:]
                reason = (
                    "USB iOS 调试失败：未检测到 USB 设备或连接未建立（worker 提前退出 rc="
                    + str(proc.returncode)
                    + "）"
                    + ((" | " + " | ".join(tail)) if tail else "")
                )
                _set_usb_error(dm, reason)
                _remove_quietly(status_file)
                if dm._ext_status_file == str(status_file):
                    dm._ext_status_file = ""
                return

            if time.time() >= deadline:
                break

        if not stop_flag.is_set() and dm._ext_gen == gen and time.time() >= deadline:
            _set_usb_error(dm, "未检测到 USB 设备 / 无 USB 设备连接（连接超时，已终止调试 worker）")
            _kill_proc_tree(proc)
            _remove_quietly(status_file)
            if dm._ext_status_file == str(status_file):
                dm._ext_status_file = ""
    except Exception as exc:
        if dm._ext_gen == gen and not stop_flag.is_set():
            _set_usb_error(dm, "USB 调试监控异常（可能无 USB 设备）：" + str(exc))
            _kill_proc_tree(proc)


def _start_usb_live(dm, app, req: dict[str, Any], gen: int, stop_flag: threading.Event) -> dict[str, Any]:
    bid = _infer_bundle_id(app, req)
    if not bid:
        _set_usb_error(dm, "未检测到 USB 设备或缺少 bundle_id")
        return {"ok": False, "error": "bundle_id required"}

    status_file = Path(tempfile.gettempdir()) / ("xc_usb_lldb_" + uuid.uuid4().hex[:10] + ".json")
    _remove_quietly(status_file)
    py_exe = str(DEPLOY_PY) if DEPLOY_PY.is_file() else sys.executable
    cmd = [
        py_exe, "-u", str(WORKER_SCRIPT),
        "--bundle-id", bid,
        "--udid", str(req.get("udid") or ""),
        "--status-file", str(status_file),
    ]
    bin_local = str(req.get("binary") or req.get("binary_path") or "")
    if bin_local and Path(bin_local).is_file():
        cmd += ["--binary", bin_local]
    dwarf_local = str(req.get("dwarf") or "")
    if dwarf_local and Path(dwarf_local).is_file():
        cmd += ["--dwarf", dwarf_local]
    smap = req.get("source_map")
    if isinstance(smap, dict) and smap:
        cmd += ["--source-map", json.dumps(smap)]

    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(DEPLOY_DIR),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except Exception as exc:
        _set_usb_error(dm, "启动 USB 调试 worker 失败（未检测到 USB 设备路径不可用）：" + str(exc))
        return {"ok": False, "error": str(exc)}

    dm._proc = proc
    dm._ext_proc_kind = "worker"
    dm._ext_status_file = str(status_file)
    dm._ext_usb_stderr = collections.deque(maxlen=100)
    dm._ext_usb_ready = False
    dm._ext_active = True
    _log_meta(dm, f"[USB iOS LLDB] 启动 worker 连接 USB 真机 bundle={bid}（超时上限 17s）")
    threading.Thread(target=_popen_reader, args=(dm, proc, stop_flag, gen, "stdout"), daemon=True).start()
    threading.Thread(target=_usb_stderr_reader, args=(dm, proc, stop_flag, gen), daemon=True).start()
    threading.Thread(target=_usb_monitor, args=(dm, req, proc, status_file, gen, stop_flag), daemon=True).start()
    return {"ok": True, "started": True, "mode": "usb-ios-live"}


def start_session(dm, req: dict[str, Any] | None = None, **kw) -> dict[str, Any]:
    req_d: dict[str, Any] = dict(req or {}) if isinstance(req, dict) else {}
    req_d.update(kw)
    mode = str(req_d.get("mode") or "local-lldb").strip().lower()

    if mode not in ("local-lldb", "usb-ios", "usb-ios-live"):
        msg = "当前环境仅支持 Windows 本地 LLDB 或 USB iOS 真机 LLDB 调试（mode=" + mode + "）。"
        return {"ok": False, "disabled": True, "error": msg}

    if mode == "usb-ios" and req_d.get("usb_action"):
        return dm._ext_orig_usb_action(req_d)

    dm.stop_session()

    project_dir = req_d.get("project_dir")
    if project_dir:
        dm.set_project_dir(Path(str(project_dir)))
        for bp in dm.breakpoints:
            bp["lldb_ids"] = []

    dm._ext_lifecycle_lock.acquire()
    try:
        dm._ext_gen = int(getattr(dm, "_ext_gen", 0)) + 1
        gen = dm._ext_gen
        dm._ext_stop_flag = threading.Event()
        stop_flag = dm._ext_stop_flag
        dm._ext_remote_tag = uuid.uuid4().hex[:8]
        dm._ext_last_stopid = -1
        dm._ext_ignore_until = time.time() + 0.5
        dm._ext_status_file = ""
        dm._ext_work_dir = ""
        dm._ext_usb_ready = False
        dm._ext_channel = None
        dm._proc = None
        dm._ext_proc_kind = ""
        dm._ext_active = True

        watches = list(dm.state.get("watches") or [])
        host_default = "windows"
        with dm._lock:
            dm.state.update({
                "status": "launching",
                "mode": mode,
                "host": "windows",
                "binary": str(req_d.get("binary_path") or req_d.get("app_path") or req_d.get("remote_app") or ""),
                "pid": None,
                "stop_reason": "",
                "stopped_file": "",
                "stopped_line": 0,
                "threads": [],
                "frames": [],
                "variables": [],
                "registers": [],
                "watches": watches,
            })
        dm.bus.publish("debug_state", dm.get_state())
    finally:
        dm._ext_lifecycle_lock.release()

    if mode == "local-lldb":
        t = threading.Thread(target=_run_local_session, args=(dm, req_d, gen, stop_flag), daemon=True)
        t.start()
        return {"ok": True, "started": True, "mode": mode}
    if mode in ("usb-ios-live", "usb-ios"):
        return _start_usb_live(dm, getattr(dm, "_ext_app", None), req_d, gen, stop_flag)

    return {"ok": False, "disabled": True, "error": "Unsupported debug mode: " + mode}


class DeviceLogManager:
    """Real-time USB iOS device log streams with bounded history and SSE publish."""

    def __init__(self, bus) -> None:
        self.bus = bus
        self._history: collections.deque = collections.deque(maxlen=2000)
        self._streams: dict[str, dict[str, Any]] = {}
        self.streams = self._streams
        self._lock = threading.RLock()

    def _record(self, ent: dict[str, Any], line: str, backfill: bool = False) -> None:
        item = {
            "stream_id": ent["stream_id"],
            "source": ent["source"],
            "line": line,
            "message": line,
            "text": line,
            "time": time.time(),
            "backfill": bool(backfill),
        }
        if ent.get("udid"):
            item["udid"] = ent["udid"]
        with self._lock:
            self._history.append(item)
        self.bus.publish("device_log", item)

    @staticmethod
    def _filter_line(ent: dict[str, Any], line: str) -> bool:
        if not line.strip():
            return False
        pn = ent.get("process_name") or ""
        if pn and pn not in line:
            return False
        return True

    def start(
        self,
        source: Any = "usb",
        lane: str = "",
        udid: str = "",
        process_name: str = "",
        bundle_id: str = "",
        **kw,
    ) -> dict[str, Any]:
        if isinstance(source, dict):
            body = source
            source = body.get("source") or "usb"
            lane = body.get("lane") or lane or ""
            udid = body.get("udid") or udid or ""
            process_name = body.get("process_name") or body.get("process") or process_name or ""
            bundle_id = body.get("bundle_id") or bundle_id or ""
        source = str(source or "usb").strip().lower()
        if kw.get("process_name") or kw.get("process"):
            process_name = str(kw.get("process_name") or kw.get("process"))
        if kw.get("bundle_id"):
            bundle_id = str(kw["bundle_id"])

        if source != "usb":
            return {
                "ok": False,
                "error": "XCodeCross IDE 运行于纯 Windows 本地模式，实时设备日志仅支持 USB 直连的 iOS 真机。",
            }
        return self._start_usb(process_name=process_name, bundle_id=bundle_id)

    def _start_usb(self, process_name: str = "", bundle_id: str = "") -> dict[str, Any]:
        exe = DEPLOY_DIR / ".venv" / "Scripts" / "pymobiledevice3.exe"
        if exe.is_file():
            cmd = [str(exe), "syslog", "live"]
        else:
            cmd = [str(DEPLOY_PY), "-X", "utf8", "-m", "pymobiledevice3", "syslog", "live"]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        sid = "usb-" + uuid.uuid4().hex[:8]
        ent: dict[str, Any] = {
            "stream_id": sid,
            "source": "usb",
            "udid": "",
            "process_name": process_name,
            "bundle_id": bundle_id,
            "channel": None,
            "proc": proc,
            "stop_ev": threading.Event(),
            "pre_pids": set(),
            "errors": [],
            "running": True,
        }
        with self._lock:
            self._streams[sid] = ent
        t_out = threading.Thread(target=self._usb_log_reader, args=(sid, ent), daemon=True)
        t_err = threading.Thread(target=self._usb_log_stderr, args=(sid, ent), daemon=True)
        ent["thread"] = t_out
        ent["stderr_thread"] = t_err
        t_out.start()
        t_err.start()
        return {"ok": True, "stream_id": sid, "source": "usb", "running": True, "command": cmd}

    def _usb_log_reader(self, sid: str, ent: dict[str, Any]) -> None:
        proc = ent["proc"]
        pipe = proc.stdout
        if pipe is not None:
            try:
                for line in pipe:
                    if ent["stop_ev"].is_set():
                        break
                    ln = str(line).rstrip("\r\n")
                    if self._filter_line(ent, ln):
                        self._record(ent, ln, backfill=False)
            except Exception as exc:
                ent["errors"].append(str(exc))
        ent["running"] = False

    def _usb_log_stderr(self, sid: str, ent: dict[str, Any]) -> None:
        proc = ent["proc"]
        pipe = proc.stderr
        if pipe is None:
            return
        try:
            for line in pipe:
                s = str(line).rstrip("\r\n")
                if s:
                    errs = ent["errors"]
                    if len(errs) < 100:
                        errs.append(s[:500])
                if ent["stop_ev"].is_set():
                    break
        except Exception:
            pass

    def history(
        self,
        stream_id: Any = None,
        limit: int = 200,
        filter_text: str = "",
        filter: str = "",
        id: str = "",
    ) -> dict[str, Any]:
        if isinstance(stream_id, dict):
            body = stream_id
            stream_id = body.get("stream_id") or body.get("id")
            limit = body.get("limit", limit)
            filter_text = body.get("filter_text") or body.get("filter") or filter_text or ""
        stream_id = stream_id or id or None
        if not filter_text and filter:
            filter_text = filter
        try:
            lim = int(limit)
        except Exception:
            lim = 200
        lim = max(1, min(lim, 2000))
        ft = str(filter_text or "")
        with self._lock:
            snap = list(self._history)
        matched = []
        for it in snap:
            if stream_id and it.get("stream_id") != stream_id:
                continue
            if ft and ft not in str(it.get("line") or ""):
                continue
            matched.append(it)
        tail = matched[-lim:]
        return {
            "ok": True,
            "stream_id": stream_id,
            "logs": tail,
            "lines": tail,
            "items": tail,
            "count": len(tail),
            "total": len(matched),
        }

    def list_streams(self) -> dict[str, Any]:
        out = []
        with self._lock:
            for sid, ent in self._streams.items():
                out.append({
                    "stream_id": sid,
                    "id": sid,
                    "source": ent.get("source"),
                    "lane": ent.get("lane", ""),
                    "udid": ent.get("udid", ""),
                    "process_name": ent.get("process_name", ""),
                    "bundle_id": ent.get("bundle_id", ""),
                    "running": bool(ent.get("running")),
                })
        return {"ok": True, "streams": out}

    def stop(self, stream_id: Any = None) -> dict[str, Any]:
        if isinstance(stream_id, dict):
            stream_id = stream_id.get("stream_id")
        with self._lock:
            if stream_id:
                sids = [str(stream_id)]
            else:
                sids = list(self._streams.keys())

        stopped: list[str] = []
        for sid in sids:
            with self._lock:
                ent = self._streams.pop(sid, None)
            if ent is None:
                continue
            stopped.append(sid)
            ent["stop_ev"].set()

            ch = ent.get("channel")
            if ch is not None:
                try:
                    ch.send(b"\x03")
                except Exception:
                    pass
                try:
                    ch.close()
                except Exception:
                    pass

            proc = ent.get("proc")
            if proc is not None:
                _kill_proc_tree(proc)

            cur = threading.current_thread()
            for key in ("thread", "stderr_thread", "backfill_thread"):
                t = ent.get(key)
                if t is not None and t is not cur and t.is_alive():
                    t.join(timeout=2.0)

        with self._lock:
            remaining = len(self._streams)
        return {"ok": True, "stopped": stopped, "remaining": remaining}



def install_debug_extensions(app) -> None:
    """Monkeypatch ``app.debug_mgr`` in-place and attach ``app.device_logs``."""
    dm = app.debug_mgr
    dm._ext_app = app

    if getattr(dm, "_ext_orig_usb_action", None) is None:
        orig_usb = getattr(dm, "_start_usb_ios_action", None)
        if callable(orig_usb):
            dm._ext_orig_usb_action = orig_usb

    if not getattr(dm, "_ext_installed", False):
        dm._cmd_serial_lock = threading.RLock()
        dm._sentinels = {}
        dm._ext_sent_lock = threading.Lock()
        dm._ext_current_tok = None
        dm._ext_snap_lock = threading.Lock()
        dm._ext_snap_event = threading.Event()
        dm._ext_snap_result = {}
        dm._ext_rt_lock = threading.RLock()
        dm._ext_lifecycle_lock = threading.RLock()
        dm._ext_channel = None
        dm._ext_proc_kind = ""
        dm._ext_remote_tag = ""
        dm._ext_work_dir = ""
        dm._ext_status_file = ""
        dm._ext_remote_lldb_pid = None
        dm._ext_active = False
        dm._ext_stop_flag = threading.Event()
        dm._ext_gen = 0
        dm._ext_ignore_until = 0.0
        dm._ext_last_stopid = -1
        dm._local_source_cache = None
        dm._ext_usb_stderr = collections.deque(maxlen=100)
        dm._ext_usb_ready = False

        with dm._lock:
            if not isinstance(dm.state.get("watches"), list):
                dm.state["watches"] = []

        bound_funcs = (
            start_session,
            stop_session,
            _exec_sync,
            send_action,
            toggle_breakpoint,
            upsert_breakpoint,
            set_breakpoint_enabled,
            clear_breakpoints,
            delete_breakpoint,
            _map_to_local_file,
            expand_variable,
            evaluate_expr,
            evaluate_exprs,
            add_watch,
            remove_watch,
            clear_watches,
        )
        for fn in bound_funcs:
            setattr(dm, fn.__name__, types.MethodType(fn, dm))

        dm._ext_installed = True

    if getattr(app, "device_logs", None) is None:
        app.device_logs = DeviceLogManager(app.bus)

    return None
