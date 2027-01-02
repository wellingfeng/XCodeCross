#!/usr/bin/env python3
"""
XCodeCross IDE Desktop Launcher (Single-Instance + Native Frameless WebView2 Host)

Usage:
  python launch_ide.py [path-to-xcodeproj-or-file-or-profiler] [--port 18765] [--no-browser] [--edge]
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

_IDE_DIR = Path(__file__).resolve().parent
XCROSS_ROOT = _IDE_DIR.parents[1]
STATE_DIR = XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_state"
STATE_FILE = STATE_DIR / "server.json"
HOST_STATE_FILE = STATE_DIR / "host.json"
HOST_EXE = _IDE_DIR / "bin" / "xcross-ide-host.exe"
ICON_FILE = _IDE_DIR / "assets" / "xcross-ide.ico"


def _probe_existing_server(preferred_port: int = 18765) -> str | None:
    candidates: list[str] = []
    if STATE_FILE.exists():
        try:
            info = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            url = info.get("url")
            port_val = info.get("port")
            state_port = int(port_val) if port_val is not None else None
            url_port = None
            if isinstance(url, str) and ":" in url:
                try:
                    url_port = int(url.rsplit(":", 1)[1].split("/", 1)[0])
                except ValueError:
                    url_port = None
            # Ignore state files written by another server instance on a different port.
            if url and (state_port == preferred_port or url_port == preferred_port):
                candidates.append(url)
        except Exception:
            pass
    default_url = f"http://127.0.0.1:{preferred_port}"
    if default_url not in candidates:
        candidates.append(default_url)

    for url in candidates:
        try:
            with urllib.request.urlopen(f"{url}/api/health", timeout=1.2) as resp:
                if resp.status == 200:
                    return url
        except Exception:
            continue
    return None


def _post_open(base_url: str, target_path: str) -> None:
    data = json.dumps({"path": target_path}).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/api/open",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def _focus_existing_host_window() -> bool:
    """Bring existing frameless XCodeCross IDE host window to foreground if alive."""
    if os.name != "nt" or not HOST_STATE_FILE.exists():
        return False
    try:
        info = json.loads(HOST_STATE_FILE.read_text(encoding="utf-8"))
        hwnd = int(info.get("hwnd") or 0)
        if not hwnd:
            return False
        user32 = ctypes.windll.user32
        user32.IsWindow.argtypes = [ctypes.c_void_p]
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        if not user32.IsWindow(ctypes.c_void_p(hwnd)):
            return False
        SW_RESTORE = 9
        if user32.IsIconic(ctypes.c_void_p(hwnd)):
            user32.ShowWindow(ctypes.c_void_p(hwnd), SW_RESTORE)
        user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
        return True
    except Exception:
        return False


def _find_edge() -> str | None:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("msedge"),
        shutil.which("chrome"),
    ]
    for c in candidates:
        if c and Path(c).exists():
            return str(c)
    return None


def _open_desktop_window(url: str, force_edge: bool = False) -> None:
    if not force_edge and HOST_EXE.exists():
        if _focus_existing_host_window():
            return
        data_dir = XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_webview2_data"
        data_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(HOST_EXE),
            "--url", url,
            "--data-dir", str(data_dir),
            "--state-file", str(HOST_STATE_FILE),
            "--width", "1560",
            "--height", "950",
        ]
        if ICON_FILE.exists():
            cmd.extend(["--icon", str(ICON_FILE)])
        subprocess.Popen(
            cmd,
            cwd=str(XCROSS_ROOT),
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        return

    edge = _find_edge()
    if edge:
        profile_dir = XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_edge_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [
                edge,
                f"--app={url}",
                f"--user-data-dir={profile_dir}",
                "--window-size=1560,950",
                "--disable-features=msEdgeSidebarV2",
                "--no-first-run",
            ],
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    else:
        import webbrowser
        webbrowser.open(url)


def _normalize_target_arg(raw: str | None) -> str | None:
    if not raw:
        return None
    if raw.lower().startswith("xcross://"):
        parsed = urllib.parse.urlparse(raw)
        qs = urllib.parse.parse_qs(parsed.query)
        p = (qs.get("path") or [""])[0]
        return urllib.parse.unquote(p) if p else None
    return str(Path(raw).expanduser().resolve())


def main() -> int:
    ap = argparse.ArgumentParser(description="Launch XCodeCross IDE")
    ap.add_argument("path", nargs="?", default=None, help="File, .xcodeproj, .xcworkspace, or profiler artifact to open")
    ap.add_argument("--port", type=int, default=18765)
    ap.add_argument("--no-browser", action="store_true", help="Only start server, do not open desktop window")
    ap.add_argument("--edge", action="store_true", help="Fallback to Edge App window instead of native frameless host")
    ap.add_argument("--foreground", action="store_true", help="Run server in foreground")
    args = ap.parse_args()

    target = _normalize_target_arg(args.path)

    existing_url = _probe_existing_server(args.port)
    if existing_url and not args.foreground:
        if target:
            try:
                _post_open(existing_url, target)
            except Exception as exc:
                print(f"[xcross-ide] Failed to notify existing instance: {exc}", file=sys.stderr)
        print(f"XCROSS_IDE_URL {existing_url}", flush=True)
        if not args.no_browser:
            _open_desktop_window(existing_url, force_edge=args.edge)
        return 0

    server_py = _IDE_DIR / "server.py"
    cmd = [sys.executable, str(server_py), "--port", str(args.port)]
    if target:
        cmd.append(target)

    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    if args.foreground:
        return subprocess.call(cmd, cwd=str(XCROSS_ROOT), env=env)

    log_path = XCROSS_ROOT / ".ultragamestudio" / "logs" / "xcross_ide_server.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fp = open(log_path, "a", encoding="utf-8")
    subprocess.Popen(
        cmd,
        cwd=str(XCROSS_ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_fp,
        stderr=log_fp,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )

    url = None
    for _ in range(40):
        time.sleep(0.2)
        url = _probe_existing_server(args.port)
        if url:
            break

    if not url:
        print(f"[xcross-ide] Server failed to start. Check {log_path}", file=sys.stderr)
        return 1

    print(f"XCROSS_IDE_URL {url}", flush=True)
    if not args.no_browser:
        _open_desktop_window(url, force_edge=args.edge)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
