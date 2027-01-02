#!/usr/bin/env python3
"""
XCodeCross IDE Local HTTP + SSE Server

Provides:
  - Static UI serving (Xcode 26.6 Dark/Light UI + offline vendored Monaco Editor)
  - Project & File REST APIs (/api/project, /api/file, /api/search, /api/pbxproj/setting, /api/xcassets/image)
  - Build / Clean / Pack / Run APIs (/api/build/*)
  - Real Interactive LLDB Debugger APIs (/api/debug/*)
  - Instruments / Profiler / Crash Artifact APIs (/api/profiler/*)
  - Windows USB Device / Instruments APIs (pure local Windows mode, no remote Mac / TigerVNC)
  - Server-Sent Events (/api/events) for real-time build output, diagnostics, debugger state, & single-instance open commands
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_IDE_DIR = Path(__file__).resolve().parent
if str(_IDE_DIR) not in sys.path:
    sys.path.insert(0, str(_IDE_DIR))

from build_manager import BuildManager, EventBus, XCROSS_CLI, XCROSS_ROOT  # noqa: E402
from debug_manager import DebugManager  # noqa: E402
from profiler_parser import inspect_profiler_artifact, run_instruments_cli  # noqa: E402
from project_model import (  # noqa: E402
    XcodeProjectWorkspace,
    read_ide_file,
    resolve_input_target,
    search_in_project,
    update_pbxproj_build_setting,
    write_ide_file,
)

UI_DIR = _IDE_DIR / "ui"
ASSETS_DIR = _IDE_DIR / "assets"
STATE_FILE = XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_state" / "server.json"


class IDEAppState:
    def __init__(self, initial_path: str | None = None, enable_usb_monitor: bool = True) -> None:
        self.bus = EventBus()
        self.build_mgr = BuildManager(self.bus)
        self.debug_mgr = DebugManager(self.bus)
        self.debug_mgr.build_manager = self.build_mgr
        self.sim_workbench = None
        self.build_mgr.sim_workbench = None
        self.usb_monitor = None
        if enable_usb_monitor:
            try:
                from usb_monitor import UsbDeviceMonitor

                self.usb_monitor = UsbDeviceMonitor(self.bus)
                self.usb_monitor.start()
            except Exception as exc:
                print(f"[xcross-ide] Warning: UsbDeviceMonitor unavailable: {exc}", file=sys.stderr)
        self.build_mgr.usb_monitor = self.usb_monitor
        self.workspace: XcodeProjectWorkspace | None = None
        self.active_profiler: dict[str, Any] | None = None
        self.recent_projects: list[dict[str, str]] = self._discover_recent()
        self._lock = threading.Lock()
        if initial_path:
            try:
                self.open_path(initial_path)
            except Exception as exc:
                print(f"[xcross-ide] Warning: could not open initial path {initial_path}: {exc}", file=sys.stderr)

    def _discover_recent(self) -> list[dict[str, str]]:
        cands = [
            ("Deferred Lighting (ObjC)", XCROSS_ROOT / ".ultragamestudio/temp/showcase_batch2/native-src/Deferred Lighting (ObjC).xcodeproj"),
            ("Canary1_iOSMetalApp", XCROSS_ROOT / "samples/canaries/Canary1_iOSMetalApp/Canary1_iOSMetalApp.xcodeproj"),
            ("Canary2_MacUniversalApp", XCROSS_ROOT / "samples/canaries/Canary2_MacUniversalApp/Canary2_MacUniversalApp.xcodeproj"),
            ("Canary3_XCFrameworkApp", XCROSS_ROOT / "samples/canaries/Canary3_XCFrameworkApp/Canary3_XCFrameworkApp.xcodeproj"),
            ("Canary4_Xcode16Modern", XCROSS_ROOT / "samples/canaries/Canary4_Xcode16Modern/Canary4_Xcode16Modern.xcodeproj"),
        ]
        out: list[dict[str, str]] = []
        for label, p in cands:
            if p.exists():
                out.append({"name": label, "path": str(p.resolve()), "kind": "xcodeproj"})
        return out

    def open_path(self, raw_path: str) -> dict[str, Any]:
        target = resolve_input_target(raw_path)
        if target["kind"] == "profiler":
            prof = inspect_profiler_artifact(target["path"])
            with self._lock:
                self.active_profiler = prof
            self.bus.publish("open_profiler", {"profiler": prof})
            return {"ok": True, "mode": "profiler", "profiler": prof}

        ws = XcodeProjectWorkspace(target)
        summary = ws.get_summary()
        with self._lock:
            self.workspace = ws
            self.active_profiler = None
            entry = {"name": summary["name"], "path": summary["path"], "kind": summary["kind"]}
            self.recent_projects = [entry] + [r for r in self.recent_projects if r["path"].lower() != entry["path"].lower()]
            self.recent_projects = self.recent_projects[:12]
        self.debug_mgr.set_project_dir(ws.project_dir)
        self.bus.publish("workspace_opened", {"workspace": summary})
        return {"ok": True, "mode": "workspace", "workspace": summary}


def make_handler(app: IDEAppState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep stdout clean
            pass

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
                pass

        def _send_bytes(self, data: bytes, ctype: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            raw = self.rfile.read(n)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path == "/api/health":
                    self._send_json({"ok": True, "pid": os.getpid(), "xcross_root": str(XCROSS_ROOT)})
                    return

                if path == "/api/events":
                    self._handle_sse()
                    return

                if path == "/api/state":
                    ws = app.workspace.get_summary() if app.workspace else None
                    self._send_json({
                        "ok": True,
                        "workspace": ws,
                        "profiler": app.active_profiler,
                        "recent": app.recent_projects,
                        "build": app.build_mgr.get_state(),
                        "debug": app.debug_mgr.get_state(),
                        "xcross_root": str(XCROSS_ROOT),
                    })
                    return

                if path == "/api/doctor":
                    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
                    p = subprocess.run(
                        [sys.executable, str(XCROSS_CLI), "doctor", "--json"],
                        cwd=str(XCROSS_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                    )
                    try:
                        data = json.loads(p.stdout)
                    except Exception:
                        data = {"ok": p.returncode == 0, "stdout": p.stdout, "stderr": p.stderr}
                    self._send_json(data)
                    return

                if path == "/api/file":
                    fp = (qs.get("path") or [""])[0]
                    if not fp:
                        self._send_json({"ok": False, "error": "Missing path"}, 400)
                        return
                    self._send_json({"ok": True, "file": read_ide_file(Path(fp))})
                    return

                if path == "/api/raw-file":
                    fp = (qs.get("path") or [""])[0]
                    p = Path(fp).resolve()
                    if not p.is_file():
                        self.send_error(404)
                        return
                    ctype, _ = mimetypes.guess_type(str(p))
                    self._send_bytes(p.read_bytes(), ctype or "application/octet-stream")
                    return

                if path == "/api/search":
                    q = (qs.get("q") or [""])[0]
                    case = (qs.get("case") or ["0"])[0] == "1"
                    regex = (qs.get("regex") or ["0"])[0] == "1"
                    if not app.workspace:
                        self._send_json({"ok": True, "results": []})
                        return
                    res = search_in_project(app.workspace.project_dir, q, case_sensitive=case, use_regex=regex)
                    self._send_json({"ok": True, "results": res})
                    return

                if path == "/api/profiler/inspect":
                    fp = (qs.get("path") or [""])[0]
                    self._send_json({"ok": True, "profiler": inspect_profiler_artifact(fp)})
                    return

                if path == "/api/mac/vnc-snap":
                    self._send_json({
                        "ok": False,
                        "error": "XCodeCross IDE 运行于纯 Windows 本地模式，不连接远程 Mac 或 TigerVNC。",
                    }, 410)
                    return

                if path == "/api/git/status":
                    if not app.workspace:
                        self._send_json({"ok": True, "changes": []})
                        return
                    p = subprocess.run(
                        ["git", "status", "--porcelain"],
                        cwd=str(app.workspace.project_dir), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                    )
                    changes = []
                    if p.returncode == 0:
                        for ln in p.stdout.splitlines():
                            if len(ln) >= 4:
                                st = ln[:2].strip()
                                rel = ln[3:].strip().strip('"')
                                changes.append({
                                    "status": st or "M",
                                    "rel": rel,
                                    "path": str((app.workspace.project_dir / rel).resolve()),
                                })
                    self._send_json({"ok": True, "is_git": p.returncode == 0, "changes": changes})
                    return

                if path.startswith("/api/gpu/capture") or path == "/api/gpu/rdg/windows":
                    import gpu_capture
                    if gpu_capture.handle_get(self, path, qs):
                        return

                if path.startswith("/api/gpu/rdg") or path.startswith("/api/gpu/bandwidth"):
                    import gpu_bandwidth_live
                    if gpu_bandwidth_live.handle_get(self, path, qs):
                        return

                if path.startswith("/api/sim/"):
                    if path == "/api/sim/destinations":
                        self._send_json({
                            "ok": False,
                            "disabled": True,
                            "simulators": [],
                            "runtimes": [],
                            "device_types": [],
                            "error": "XCodeCross IDE 运行于纯 Windows 本地模式，不连接远程 Mac 模拟器。",
                        })
                        return
                    if path == "/api/sim/windows":
                        self._send_json({"ok": True, "windows": [], "disabled": True})
                        return
                    self._send_json({
                        "ok": False,
                        "disabled": True,
                        "error": "XCodeCross IDE 运行于纯 Windows 本地模式，不连接远程 Mac 模拟器。",
                    }, 410)
                    return

                if path.startswith("/api/ext/"):
                    from ide_extensions import handle_get
                    if handle_get(self, app, path, qs):
                        return

                # Static files
                self._serve_static(path)
            except FileNotFoundError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 404)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()

                if path == "/api/open":
                    raw_p = body.get("path") or ""
                    if not raw_p:
                        self._send_json({"ok": False, "error": "Missing path"}, 400)
                        return
                    self._send_json(app.open_path(raw_p))
                    return

                if path == "/api/file/save":
                    fp = body.get("path") or ""
                    content = body.get("content", "")
                    res = write_ide_file(Path(fp), content)
                    self._send_json(res)
                    return

                if path == "/api/file/create":
                    fp = Path(body["path"]).resolve()
                    if fp.exists():
                        self._send_json({"ok": False, "error": "File already exists"}, 409)
                        return
                    res = write_ide_file(fp, body.get("content", ""))
                    if app.workspace:
                        app.workspace.reload()
                    self._send_json(res)
                    return

                if path == "/api/file/delete":
                    fp = Path(body["path"]).resolve()
                    if fp.is_file():
                        fp.unlink()
                    if app.workspace:
                        app.workspace.reload()
                    self._send_json({"ok": True})
                    return

                if path == "/api/pbxproj/setting":
                    if not app.workspace:
                        self._send_json({"ok": False, "error": "No workspace open"}, 400)
                        return
                    res = update_pbxproj_build_setting(
                        app.workspace.path,
                        body.get("target"),
                        body.get("configuration", "Debug"),
                        body["key"],
                        str(body.get("value", "")),
                    )
                    app.workspace.reload()
                    self._send_json({**res, "workspace": app.workspace.get_summary()})
                    return

                if path == "/api/build/start":
                    if not body.get("project") and app.workspace:
                        body["project"] = str(app.workspace.path)
                    self._send_json(app.build_mgr.start_build(body))
                    return

                if path == "/api/build/stop":
                    self._send_json(app.build_mgr.stop())
                    return

                if path.startswith("/api/gpu/capture") or path.startswith("/api/gpu/rdg/window"):
                    import gpu_capture
                    if gpu_capture.handle_post(self, path, body, app=app):
                        return

                if path.startswith("/api/gpu/rdg") or path.startswith("/api/gpu/bandwidth"):
                    import gpu_bandwidth_live
                    if gpu_bandwidth_live.handle_post(self, path, body):
                        return

                if path.startswith("/api/sim/"):
                    self._send_json({
                        "ok": False,
                        "disabled": True,
                        "error": "XCodeCross IDE 运行于纯 Windows 本地模式，不连接远程 Mac 模拟器。",
                    }, 410)
                    return

                if path == "/api/debug/breakpoint/toggle":
                    self._send_json(app.debug_mgr.toggle_breakpoint(body["file"], int(body["line"]), body.get("condition", "")))
                    return

                if path == "/api/debug/breakpoint/enable":
                    self._send_json(app.debug_mgr.set_breakpoint_enabled(body["id"], bool(body.get("enabled", True))))
                    return

                if path == "/api/debug/breakpoint/clear":
                    self._send_json(app.debug_mgr.clear_breakpoints())
                    return

                if path == "/api/debug/start":
                    if not body.get("project_dir") and app.workspace:
                        body["project_dir"] = str(app.workspace.project_dir)
                    if not body.get("app_path") and not body.get("binary_path"):
                        bstate = app.build_mgr.get_state()
                        if bstate.get("last_output_app"):
                            body["app_path"] = bstate["last_output_app"]
                        elif bstate.get("last_binary"):
                            body["binary_path"] = bstate["last_binary"]
                    self._send_json(app.debug_mgr.start_session(body))
                    return

                if path == "/api/debug/action":
                    self._send_json(app.debug_mgr.send_action(body.get("action", "console"), body.get("command", "")))
                    return

                if path == "/api/profiler/instruments":
                    action = body.get("action", "counters")
                    extra = body.get("args") or []
                    self._send_json(run_instruments_cli(action, extra))
                    return

                if path.startswith("/api/ext/"):
                    from ide_extensions import handle_post
                    if handle_post(self, app, path, body):
                        return
                self._send_json({"ok": False, "error": f"Unknown API endpoint: {path}"}, 404)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)

        def _handle_sse(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = app.bus.subscribe()
            try:
                self.wfile.write(b"event: connected\ndata: {\"ok\": true}\n\n")
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=15)
                        payload = json.dumps(msg["data"], ensure_ascii=False)
                        chunk = f"event: {msg['event']}\ndata: {payload}\n\n".encode("utf-8")
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                app.bus.unsubscribe(q)

        def _serve_static(self, req_path: str) -> None:
            if req_path in ("/", ""):
                req_path = "/index.html"
            if req_path in ("/sim-window.html", "/sim-window.js", "/sim-client.js", "/sim-panel.js", "/sim-integration.js"):
                self._send_json({"ok": False, "disabled": True, "error": "纯 Windows 本地模式不提供远程模拟器页面。"}, 410)
                return
            if req_path.startswith("/assets/"):
                base = ASSETS_DIR
                rel = req_path[len("/assets/"):]
            else:
                base = UI_DIR
                rel = req_path.lstrip("/")
            full = (base / rel).resolve()
            if not str(full).startswith(str(base.resolve())) or not full.is_file():
                self.send_error(404)
                return
            ctype, _ = mimetypes.guess_type(str(full))
            if full.suffix == ".js":
                ctype = "application/javascript; charset=utf-8"
            elif full.suffix == ".css":
                ctype = "text/css; charset=utf-8"
            elif full.suffix == ".svg":
                ctype = "image/svg+xml"
            elif full.suffix == ".webmanifest":
                ctype = "application/manifest+json; charset=utf-8"
            data = full.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            if not rel.startswith("vendor/"):
                self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

    return Handler


def find_free_port(preferred: int = 18765) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return int(s.getsockname()[1])
            except OSError:
                continue
    return 18765


def start_server(
    port: int = 18765,
    initial_path: str | None = None,
    write_state: bool = True,
    enable_usb_monitor: bool | None = None,
) -> tuple[ThreadingHTTPServer, IDEAppState, int]:
    actual_port = find_free_port(port)
    monitor_on = bool(write_state and port != 0) if enable_usb_monitor is None else bool(enable_usb_monitor)
    app = IDEAppState(initial_path=initial_path, enable_usb_monitor=monitor_on)
    app.http_port = actual_port
    try:
        import gpu_capture
        gpu_capture.set_server_port(actual_port)
    except Exception:
        pass
    srv = ThreadingHTTPServer(("127.0.0.1", actual_port), make_handler(app))
    if app.sim_workbench is not None:
        app.sim_workbench.http_base_url = f"http://127.0.0.1:{actual_port}"
    if write_state and port != 0:
        should_write_state = True
        if actual_port != 18765 and STATE_FILE.is_file():
            try:
                old_meta = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                old_port = int(old_meta.get("port") or 0)
                if old_port == 18765:
                    import urllib.request
                    with urllib.request.urlopen("http://127.0.0.1:18765/api/health", timeout=0.5) as r:
                        if r.status == 200:
                            should_write_state = False
            except Exception:
                pass
        if should_write_state:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(
                json.dumps({"port": actual_port, "pid": os.getpid(), "url": f"http://127.0.0.1:{actual_port}"}, indent=2),
                encoding="utf-8",
            )
    return srv, app, actual_port


def main() -> int:
    os.environ["PYTHONUTF8"] = "1"
    os.environ["PYTHONIOENCODING"] = "utf-8"
    ap = argparse.ArgumentParser(description="XCodeCross IDE Server")
    ap.add_argument("path", nargs="?", default=None, help="Optional .xcodeproj / .xcworkspace / source / profiler path")
    ap.add_argument("--port", type=int, default=18765)
    args = ap.parse_args()

    srv, _, actual_port = start_server(port=args.port, initial_path=args.path)
    print(f"XCROSS_IDE_READY http://127.0.0.1:{actual_port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
