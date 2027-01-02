#!/usr/bin/env python3
"""
XCodeCross IDE Real LLDB Debugger Manager

Supports:
  1. Remote Mac LLDB (`mac-lldb`): uploads Windows-built Debug .app (or uses existing Mac app),
     launches interactive `lldb` on Mac via SSH, applies editor breakpoints, hits real
     breakpoints, parses Threads / Call Stack / Local Variables / Registers, maps source paths
     back to local Windows project files, and supports Continue / Step Over / Step Into / Step Out /
     Expression evaluation.
  2. Windows USB iPhone LLDB (`usb-ios`): bridges `xcross debug status|check|offline|smoke` and
     local Windows `lldb.exe` sessions.
  3. Local Offline LLDB (`local-lldb`): inspects Mach-O / dSYM symbols and resolves breakpoint
     addresses/lines using Windows `D:\\XCodeCross\\toolchain\\llvm\\bin\\lldb.exe`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from build_manager import EventBus, XCROSS_CLI, XCROSS_ROOT

_SENTINEL_PREFIX = "__XCROSS_LLDB_DONE_"
_RE_FRAME = re.compile(
    r"^\s*(?P<cur>\*)?\s*frame #(?P<index>\d+):\s*(?P<addr>0x[0-9a-fA-F]+)\s+(?P<module>\S+)`(?P<func>.+?)(?:\s+at\s+(?P<file>[^:\r\n]+):(?P<line>\d+)(?::(?P<col>\d+))?)?(?:\s*\[.*)?$"
)
_RE_THREAD = re.compile(
    r"^\s*(?P<cur>\*)?\s*thread #(?P<index>\d+):\s*tid\s*=\s*(?P<tid>0x[0-9a-fA-F]+|\d+),\s*(?P<rest>.+)$"
)
_RE_VAR = re.compile(r"^\((?P<type>[^)]+)\)\s+(?P<name>[^\s=]+)\s*=\s*(?P<value>.+)$")
_RE_STOP_FILE = re.compile(r"at\s+(?P<file>[^:\s\r\n]+?\.(?:m|mm|h|hpp|c|cc|cpp|cxx|swift)):(?P<line>\d+)")

SIM_DEBUG_MODES = {"ios-sim-lldb", "sim-dap", "simulator", "ios-sim"}


def is_sim_debug_mode(mode: Any) -> bool:
    return str(mode or "").strip().lower() in SIM_DEBUG_MODES


class DebugManager:
    def __init__(self, bus: EventBus) -> None:
        self.bus = bus
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self.sim_session: Any = None
        self.build_manager: Any = None
        self._reader_thread: threading.Thread | None = None
        self._sentinel_events: dict[str, tuple[threading.Event, list[str]]] = {}
        self._current_capture: str | None = None
        self._project_dir: Path | None = None

        self.breakpoints: list[dict[str, Any]] = []
        self.state: dict[str, Any] = {
            "status": "idle",  # idle | launching | running | paused | exited | error
            "mode": "local-lldb",
            "host": "windows",
            "binary": "",
            "pid": None,
            "stop_reason": "",
            "stopped_file": "",
            "stopped_line": 0,
            "threads": [],
            "frames": [],
            "variables": [],
            "registers": [],
        }

    def set_project_dir(self, project_dir: Path) -> None:
        self._project_dir = project_dir.resolve()
        self._load_breakpoints()

    def _bp_store_path(self) -> Path | None:
        if not self._project_dir:
            return None
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", self._project_dir.name).strip("_") or "proj"
        d = XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_state"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{slug}_breakpoints.json"

    def _load_breakpoints(self) -> None:
        p = self._bp_store_path()
        if p and p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    with self._lock:
                        self.breakpoints = data
            except Exception:
                pass

    def _save_breakpoints(self) -> None:
        p = self._bp_store_path()
        if p:
            try:
                with self._lock:
                    data = list(self.breakpoints)
                p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                **json.loads(json.dumps(self.state)),
                "breakpoints": json.loads(json.dumps(self.breakpoints)),
            }

    def toggle_breakpoint(self, file_path: str, line: int, condition: str = "") -> dict[str, Any]:
        norm = str(Path(file_path).resolve())
        removed = False
        added_bp: dict[str, Any] | None = None
        with self._lock:
            for i, bp in enumerate(self.breakpoints):
                if bp["file"].lower() == norm.lower() and int(bp["line"]) == int(line):
                    self.breakpoints.pop(i)
                    removed = True
                    break
            if not removed:
                added_bp = {
                    "id": f"bp-{uuid.uuid4().hex[:8]}",
                    "file": norm,
                    "name": Path(norm).name,
                    "line": int(line),
                    "enabled": True,
                    "condition": condition,
                    "hit_count": 0,
                }
                self.breakpoints.append(added_bp)
            bps = list(self.breakpoints)
        self._save_breakpoints()

        # Sync live session if active
        if self._proc and self._proc.poll() is None:
            if added_bp:
                self._send_raw_async(f'breakpoint set --file "{added_bp["name"]}" --line {added_bp["line"]}')
            else:
                self._send_raw_async(f'breakpoint clear --file "{Path(norm).name}" --line {line}')
        elif self._sim_active():
            try:
                self.sim_session.toggle_breakpoint(file_path, line, condition)
            except Exception as exc:
                self.bus.publish("debug_log", {"line": f"[sim-dap] breakpoint sync warning: {exc}\n", "stream": "stderr"})

        self.bus.publish("breakpoints_changed", {"breakpoints": bps})
        return {"ok": True, "removed": removed, "breakpoint": added_bp, "breakpoints": bps}

    def set_breakpoint_enabled(self, bp_id: str, enabled: bool) -> dict[str, Any]:
        with self._lock:
            for bp in self.breakpoints:
                if bp["id"] == bp_id:
                    bp["enabled"] = bool(enabled)
            bps = list(self.breakpoints)
        self._save_breakpoints()
        if self._sim_active():
            try:
                self.sim_session.set_breakpoint_enabled(bp_id, enabled)
            except Exception:
                pass
        self.bus.publish("breakpoints_changed", {"breakpoints": bps})
        return {"ok": True, "breakpoints": bps}

    def clear_breakpoints(self) -> dict[str, Any]:
        with self._lock:
            self.breakpoints = []
        self._save_breakpoints()
        if self.sim_session is not None:
            try:
                self.sim_session.clear_breakpoints()
            except Exception:
                pass
        if self._proc and self._proc.poll() is None:
            self._send_raw_async("breakpoint delete -f")
        self.bus.publish("breakpoints_changed", {"breakpoints": []})
        return {"ok": True, "breakpoints": []}

    def _sim_active(self) -> bool:
        s = self.sim_session
        if s is None:
            return False
        proc = getattr(s, "_proc", None)
        if proc is not None and proc.poll() is None:
            return True
        t = getattr(s, "_start_thread", None)
        if t is not None and t.is_alive():
            return True
        return False

    def _ensure_sim_session(self, project_root: str = "") -> Any:
        if self.sim_session is None:
            from sim_debug import SimDapDebugSession

            pr = project_root or (str(self._project_dir) if self._project_dir else "")
            self.sim_session = SimDapDebugSession(
                owner=self,
                bus=self.bus,
                project_root=pr,
                build_manager=self.build_manager,
            )
        else:
            if self.build_manager is not None:
                self.sim_session.build_manager = self.build_manager
            if project_root:
                self.sim_session.project_root = project_root
        return self.sim_session

    def _map_to_local_file(self, filename: str) -> str:
        if not filename:
            return ""
        p = Path(filename)
        if p.exists():
            return str(p.resolve())
        if self._project_dir:
            # Exact suffix / basename match inside project_dir
            base = Path(filename.replace("\\", "/")).name
            for cand in self._project_dir.rglob(base):
                if cand.is_file():
                    return str(cand.resolve())
        return filename

    def _generate_dsym_if_possible(self, app_path: Path) -> Path | None:
        mac_exe_dir = app_path / "Contents" / "MacOS"
        if not mac_exe_dir.is_dir():
            return None
        exes = [p for p in mac_exe_dir.iterdir() if p.is_file()]
        if not exes:
            return None
        binary = exes[0]
        dsym_out = app_path.parent / f"{app_path.name}.dSYM"
        try:
            deploy_dir = str(XCROSS_ROOT / "tools" / "xcross-deploy")
            if deploy_dir not in sys.path:
                sys.path.insert(0, deploy_dir)
            from xcross_device.debug_build import _find_dsymutil
            dsymutil = _find_dsymutil()
        except Exception:
            return None
        try:
            if dsym_out.exists():
                import shutil
                shutil.rmtree(dsym_out, ignore_errors=True)
            p = subprocess.run(
                [str(dsymutil), "--arch", "arm64", str(binary), "-o", str(dsym_out)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            )
            if p.returncode != 0:
                p = subprocess.run(
                    [str(dsymutil), str(binary), "-o", str(dsym_out)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                )
            if p.returncode == 0 and dsym_out.exists():
                self.bus.publish("debug_log", {"line": f"[LLDB] Generated dSYM: {dsym_out.name}\n", "stream": "meta"})
                return dsym_out
        except Exception:
            pass
        return None

    def _upload_app_to_mac(self, app_path: Path, host: str) -> tuple[str, str]:
        raise RuntimeError("XCodeCross IDE 运行于纯 Windows 本地模式，禁止 SSH 上传或连接远程 Mac")

    def start_session(self, req: dict[str, Any]) -> dict[str, Any]:
        req = dict(req or {})
        mode = str(req.get("mode") or "local-lldb").strip().lower()  # local-lldb | usb-ios | usb-ios-live
        if mode not in ("local-lldb", "usb-ios", "usb-ios-live"):
            return {
                "ok": False,
                "error": "XCodeCross IDE 运行于纯 Windows 本地模式，不连接远程 Mac 或 Mac 模拟器；请使用 USB iOS 真机 LLDB 或 Windows 本地 LLDB。",
            }
        self.stop_session()
        host = "windows"
        app_path = req.get("app_path") or ""
        binary_path = req.get("binary_path") or ""
        project_dir = req.get("project_dir")
        if project_dir:
            self.set_project_dir(Path(project_dir))

        if mode in ("usb-ios", "usb-ios-live"):
            return self._start_usb_ios_action(req)

        with self._lock:
            self.state.update({
                "status": "launching",
                "mode": mode,
                "host": host,
                "binary": binary_path or app_path,
                "stop_reason": "",
                "stopped_file": "",
                "stopped_line": 0,
                "threads": [],
                "frames": [],
                "variables": [],
                "registers": [],
            })
        self.bus.publish("debug_state", self.get_state())

        t = threading.Thread(
            target=self._launch_lldb_thread,
            args=(mode, host, app_path, binary_path, bool(req.get("auto_run", True))),
            daemon=True,
        )
        t.start()
        return {"ok": True, "started": True, "mode": mode}

    def _launch_lldb_thread(self, mode: str, host: str, app_path: str, binary_path: str, auto_run: bool) -> None:
        try:
            remote_dsym = ""
            if mode != "local-lldb":
                raise RuntimeError(f"纯 Windows 本地模式仅允许 local-lldb / usb-ios，拒绝模式: {mode}")
            if True:
                lldb_exe = XCROSS_ROOT / "toolchain" / "llvm" / "bin" / "lldb.exe"
                if not lldb_exe.exists():
                    raise FileNotFoundError(f"Local lldb.exe not found at {lldb_exe}")
                target_bin = binary_path or app_path
                if target_bin and Path(target_bin).is_dir() and (Path(target_bin) / "Contents" / "MacOS").is_dir():
                    exes = [p for p in (Path(target_bin) / "Contents" / "MacOS").iterdir() if p.is_file()]
                    if exes:
                        target_bin = str(exes[0])
                self.bus.publish("debug_log", {"line": f"[LLDB] Starting local Windows lldb.exe on {target_bin}\n", "stream": "meta"})
                cmd = [str(lldb_exe), "--no-lldbinit"]
                if target_bin:
                    cmd.append(target_bin)

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            with self._lock:
                self._proc = proc
            self._reader_thread = threading.Thread(target=self._stdout_reader, args=(proc,), daemon=True)
            self._reader_thread.start()

            # Configure LLDB for deterministic synchronous output
            self._exec_sync("settings set auto-confirm true", timeout=10)
            self._exec_sync("settings set use-color false", timeout=10)
            if remote_dsym:
                self._exec_sync(f'target symbols add "{remote_dsym}"', timeout=15)

            # Apply all enabled breakpoints
            with self._lock:
                bps = [bp for bp in self.breakpoints if bp.get("enabled", True)]
            for bp in bps:
                res = self._exec_sync(f'breakpoint set --file "{bp["name"]}" --line {bp["line"]}', timeout=10)
                if bp.get("condition"):
                    # Apply condition to last created breakpoint if needed
                    m_id = re.search(r"Breakpoint (\d+):", res)
                    if m_id:
                        self._exec_sync(f'breakpoint modify -c "{bp["condition"]}" {m_id.group(1)}', timeout=8)

            if mode == "mac-lldb" and auto_run:
                with self._lock:
                    self.state["status"] = "running"
                self.bus.publish("debug_state", self.get_state())
                # Launch target (if breakpoints exist, it will stop at first hit!)
                launch_out = self._exec_sync("process launch", timeout=25)
                if "cannot get permission to debug processes" in launch_out:
                    self.bus.publish("debug_log", {
                        "line": (
                            "\n[XCodeCross Hint] macOS 远端主机未开启 DevToolsSecurity（Developer mode disabled），"
                            "非交互 SSH 无法直接附加调试。\n"
                            "  -> 如需开启远程 Mac LLDB，请在 Mac 本机终端执行一次: sudo DevToolsSecurity -enable\n"
                            "  -> 或切换顶部调试模式为「Windows 本地 LLDB」做符号/断点验证，或「USB iPhone LLDB」调试真机。\n"
                        ),
                        "stream": "meta",
                    })
                self._inspect_after_command(launch_out)
            else:
                with self._lock:
                    self.state["status"] = "paused"
                    self.state["stop_reason"] = "Target loaded (offline symbol inspection ready)"
                self._exec_sync("breakpoint list", timeout=10)
                self.bus.publish("debug_state", self.get_state())
        except Exception as exc:
            self.bus.publish("debug_log", {"line": f"[LLDB Error] {exc}\n", "stream": "stderr"})
            with self._lock:
                self.state["status"] = "error"
                self.state["stop_reason"] = str(exc)
            self.bus.publish("debug_state", self.get_state())

    def _stdout_reader(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            stripped = line.strip()
            # Check sentinel completion
            matched_token = None
            with self._lock:
                for tok in list(self._sentinel_events.keys()):
                    if tok in stripped:
                        matched_token = tok
                        break
            if matched_token:
                with self._lock:
                    ev, _ = self._sentinel_events[matched_token]
                    if self._current_capture == matched_token:
                        self._current_capture = None
                ev.set()
                continue

            with self._lock:
                cap_tok = self._current_capture
                if cap_tok and cap_tok in self._sentinel_events:
                    self._sentinel_events[cap_tok][1].append(line)

            self.bus.publish("debug_log", {"line": line, "stream": "stdout"})

            if "Process " in line and "exited with status" in line:
                with self._lock:
                    self.state["status"] = "exited"
                    self.state["stop_reason"] = stripped
                    self.state["stopped_file"] = ""
                    self.state["stopped_line"] = 0
                self.bus.publish("debug_state", self.get_state())

        with self._lock:
            if self.state["status"] not in ("idle", "error"):
                self.state["status"] = "exited"
            for ev, _ in self._sentinel_events.values():
                ev.set()
        self.bus.publish("debug_state", self.get_state())

    def _exec_sync(self, command: str, timeout: float = 15.0) -> str:
        with self._io_lock:
            proc = self._proc
            if not proc or proc.poll() is not None or not proc.stdin:
                return ""
            tok = f"{_SENTINEL_PREFIX}{uuid.uuid4().hex[:10]}"
            ev = threading.Event()
            buf: list[str] = []
            with self._lock:
                self._sentinel_events[tok] = (ev, buf)
                self._current_capture = tok
            self.bus.publish("debug_log", {"line": f"(lldb) {command}\n", "stream": "input"})
            try:
                proc.stdin.write(f"{command}\nscript print('{tok}')\n")
                proc.stdin.flush()
            except Exception:
                with self._lock:
                    self._sentinel_events.pop(tok, None)
                    self._current_capture = None
                return ""
            ev.wait(timeout=timeout)
            with self._lock:
                self._sentinel_events.pop(tok, None)
                if self._current_capture == tok:
                    self._current_capture = None
            return "".join(buf)

    def _send_raw_async(self, command: str) -> None:
        threading.Thread(target=self._exec_sync, args=(command, 10.0), daemon=True).start()

    def _inspect_after_command(self, output: str) -> None:
        if "exited with status" in output:
            with self._lock:
                self.state["status"] = "exited"
                self.state["stopped_file"] = ""
                self.state["stopped_line"] = 0
                self.state["frames"] = []
                self.state["variables"] = []
            self.bus.publish("debug_state", self.get_state())
            return

        # Fetch threads, backtrace, locals, registers
        t_out = self._exec_sync("thread list", timeout=10)
        bt_out = self._exec_sync("thread backtrace -c 25", timeout=10)
        var_out = self._exec_sync("frame variable", timeout=10)
        reg_out = self._exec_sync("register read", timeout=10)

        threads: list[dict[str, Any]] = []
        stop_reason = ""
        for line in t_out.splitlines():
            m = _RE_THREAD.match(line)
            if m:
                rest = m.group("rest").strip()
                if m.group("cur") and "stop reason =" in rest:
                    stop_reason = rest.split("stop reason =", 1)[1].strip()
                threads.append({
                    "index": int(m.group("index")),
                    "tid": m.group("tid"),
                    "active": bool(m.group("cur")),
                    "detail": rest,
                })

        frames: list[dict[str, Any]] = []
        stopped_file = ""
        stopped_line = 0
        for line in bt_out.splitlines():
            m = _RE_FRAME.match(line)
            if m:
                raw_file = m.group("file") or ""
                local_file = self._map_to_local_file(raw_file) if raw_file else ""
                fline = int(m.group("line") or 0)
                f = {
                    "index": int(m.group("index")),
                    "addr": m.group("addr"),
                    "module": m.group("module"),
                    "func": m.group("func").strip(),
                    "file": local_file,
                    "display_file": Path(raw_file).name if raw_file else "",
                    "line": fline,
                    "active": bool(m.group("cur")),
                }
                frames.append(f)
                if not stopped_file and local_file and fline > 0:
                    stopped_file = local_file
                    stopped_line = fline

        if not stopped_file:
            ms = _RE_STOP_FILE.search(output)
            if ms:
                stopped_file = self._map_to_local_file(ms.group("file"))
                stopped_line = int(ms.group("line"))

        variables: list[dict[str, Any]] = []
        for line in var_out.splitlines():
            s = line.strip()
            mv = _RE_VAR.match(s)
            if mv:
                variables.append({
                    "type": mv.group("type").strip(),
                    "name": mv.group("name").strip(),
                    "value": mv.group("value").strip(),
                })

        registers: list[dict[str, str]] = []
        for line in reg_out.splitlines():
            s = line.strip()
            if "=" in s and not s.startswith(("General", "error:")):
                k, v = s.split("=", 1)
                registers.append({"name": k.strip(), "value": v.strip()})

        pid_match = re.search(r"Process\s+(\d+)", output)
        with self._lock:
            self.state["status"] = "paused" if (threads or frames) else "running"
            if pid_match:
                self.state["pid"] = int(pid_match.group(1))
            self.state["stop_reason"] = stop_reason or self.state.get("stop_reason") or "paused"
            self.state["stopped_file"] = stopped_file
            self.state["stopped_line"] = stopped_line
            self.state["threads"] = threads
            self.state["frames"] = frames
            self.state["variables"] = variables
            self.state["registers"] = registers[:40]
        self.bus.publish("debug_state", self.get_state())

    def send_action(self, action: str, command: str = "") -> dict[str, Any]:
        if self._sim_active():
            if action in ("stop", "detach"):
                return self.stop_session()
            return self.sim_session.send_action(action, command)
        if action == "stop":
            return self.stop_session()
        if not self._proc or self._proc.poll() is not None:
            return {"ok": False, "error": "No active LLDB session"}

        cmd_map = {
            "continue": "process continue",
            "pause": "process interrupt",
            "step_over": "thread step-over",
            "step_into": "thread step-in",
            "step_out": "thread step-out",
            "detach": "process detach",
            "console": command.strip(),
        }
        lldb_cmd = cmd_map.get(action, command.strip())
        if not lldb_cmd:
            return {"ok": False, "error": "Empty command"}

        def _worker():
            out = self._exec_sync(lldb_cmd, timeout=25)
            if action in ("continue", "pause", "step_over", "step_into", "step_out"):
                self._inspect_after_command(out)
            elif action == "detach":
                with self._lock:
                    self.state["status"] = "exited"
                self.bus.publish("debug_state", self.get_state())

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "dispatched": lldb_cmd}

    def stop_session(self, terminate_debuggee: bool = False) -> dict[str, Any]:
        sim = self.sim_session
        if sim is not None and (self._sim_active() or str(self.state.get("mode") or "") in SIM_DEBUG_MODES):
            try:
                sim.stop_session(terminate_debuggee=bool(terminate_debuggee))
            except Exception:
                pass
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write("process kill\nquit\n")
                    proc.stdin.flush()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        with self._lock:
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
        self.bus.publish("debug_state", self.get_state())
        return {"ok": True}

    def _start_usb_ios_action(self, req: dict[str, Any]) -> dict[str, Any]:
        sub = req.get("usb_action", "check")  # check | status | offline | smoke
        cfg = req.get("config") or ""
        cmd = [sys.executable, str(XCROSS_CLI), "debug", sub]
        if cfg:
            cmd.extend(["--config", cfg])
        cmd.append("--json")

        def _worker():
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            self.bus.publish("debug_log", {"line": f"[USB iOS LLDB] $ {' '.join(cmd)}\n", "stream": "meta"})
            p = subprocess.run(cmd, cwd=str(XCROSS_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
            self.bus.publish("debug_log", {"line": p.stdout + ("\n" + p.stderr if p.stderr else "") + "\n", "stream": "stdout"})
            with self._lock:
                self.state["status"] = "paused" if p.returncode == 0 else "error"
                self.state["stop_reason"] = f"xcross debug {sub} rc={p.returncode}"
            self.bus.publish("debug_state", self.get_state())

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "started": True, "mode": "usb-ios", "usb_action": sub}
