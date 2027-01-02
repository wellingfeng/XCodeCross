#!/usr/bin/env python3
"""Persistent SSH tunnel (IPv4 preferred, IPv6 fallback) and Mac simulator agent RPC client."""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
PROTECTED_UDID = "9F85E5B9-C9B8-47F5-87A3-B6164FD8D5CB"
assert len(PROTECTED_UDID) == 36
PROTECTED_ERR = "protected_udid"

AGENT_REMOTE_PORT = 18799
VNC_REMOTE_PORT = 5900
TOKEN_REMOTE_REL = "Library/Application Support/XCrossSimAgent/token"
DEVELOPER_DIR = "/Applications/Xcode.app/Contents/Developer"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DEFAULT_SSH_OPTS = [
    "-6",
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=6",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "ServerAliveInterval=5",
    "-o", "ServerAliveCountMax=3",
    "-o", "IPQoS=none",
]

MAC_IPV4_DEFAULT = os.environ.get("XCROSS_MAC_HOST") or os.environ.get("XCROSS_MAC_IPV4") or "192.168.0.114"

PROTECTED_KEYWORDS = (
    "input", "install", "launch", "terminate", "boot", "shutdown",
    "debug", "touch", "tap", "swipe", "type", "key", "button", "hid",
    "erase", "kill", "exec", "shell", "command", "lifecycle", "control",
)

_PORT_LOCK = threading.Lock()
_RESERVED_PORTS: set[int] = set()
_MAC_SSH_MOD: Any = None
_MAC_SSH_LOCK = threading.Lock()
_ROUTE_LOCK = threading.Lock()
_ROUTE_CACHE: dict[str, Any] = {"ts": 0.0, "key": "", "opts": [], "target": "", "use_v4": True}


def is_protected_udid(udid: Any) -> bool:
    return bool(udid) and str(udid).strip().upper() == PROTECTED_UDID.upper()


def protected_error() -> dict:
    return {"ok": False, "error": PROTECTED_ERR}


class ProtectedDeviceError(RuntimeError):
    pass


def assert_not_protected(udid: Any) -> None:
    if is_protected_udid(udid):
        raise ProtectedDeviceError("Refusing operation on protected simulator UDID " + str(udid))


def shq(value: str) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"


def find_mac_ssh_v6_file() -> Path:
    candidates = [
        REPO_ROOT / ".ultragamestudio" / "scripts" / "mac_ssh_v6.py",
        *REPO_ROOT.glob(".*/scripts/mac_ssh_v6.py"),
        *REPO_ROOT.glob("*/scripts/mac_ssh_v6.py"),
    ]
    for p in candidates:
        if p.is_file():
            return p
    raise FileNotFoundError("mac_ssh_v6.py not found")


def load_mac_ssh_v6() -> Any:
    global _MAC_SSH_MOD
    with _MAC_SSH_LOCK:
        if _MAC_SSH_MOD is not None:
            return _MAC_SSH_MOD
        path = find_mac_ssh_v6_file()
        parent = str(path.parent)
        if parent not in sys.path:
            sys.path.insert(0, parent)
        spec = importlib.util.spec_from_file_location("xcross_mac_ssh_v6", str(path))
        if spec is None or spec.loader is None:
            raise ImportError(str(path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _MAC_SSH_MOD = mod
        return mod


def clean_ssh_opts(raw_opts: Any, family: int | None = None) -> list[str]:
    opts = [str(x) for x in (raw_opts or []) if str(x)]
    out: list[str] = []
    i = 0
    drop_keys = (
        r"(?i)^(LocalForward|RemoteForward|DynamicForward|ExitOnForwardFailure|"
        r"ServerAliveInterval|ServerAliveCountMax|TCPKeepAlive|ConnectTimeout|ConnectionAttempts|"
        r"IPQoS|Compression|ControlMaster|ControlPath|ControlPersist)="
    )
    while i < len(opts):
        tok = opts[i]
        if tok in ("-4", "-6"):
            i += 1
            continue
        if tok in ("-N", "-L", "-R", "-D", "-o"):
            if tok == "-o" and i + 1 < len(opts):
                val = opts[i + 1]
                if re.match(drop_keys, val):
                    i += 2
                    continue
                out.extend([tok, val])
                i += 2
                continue
            i += 2 if tok != "-N" else 1
            continue
        if tok.startswith("-L") and len(tok) > 2:
            i += 1
            continue
        out.append(tok)
        i += 1
    if family in (4, 6):
        out.insert(0, f"-{family}")
    elif "-6" not in out and "-4" not in out:
        out.insert(0, "-6")
    if not any(o == "BatchMode=yes" for o in out):
        out.extend(["-o", "BatchMode=yes"])
    if "ConnectTimeout" not in " ".join(out):
        out.extend(["-o", "ConnectTimeout=6"])
    out.extend([
        "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=3",
        "-o", "TCPKeepAlive=yes",
        "-o", "IPQoS=none",
        "-o", "Compression=no",
    ])
    return out


def _tcp_reachable(host: str, port: int = 22, timeout: float = 1.2) -> bool:
    try:
        s = socket.create_connection((host, int(port)), timeout=timeout)
        s.close()
        return True
    except OSError:
        return False


def _ipv4_identity() -> tuple[str, str, str]:
    user = os.environ.get("XCROSS_MAC_USER") or ""
    key = os.environ.get("XCROSS_MAC_KEY") or ""
    if not user or not key:
        try:
            m = load_mac_ssh_v6()
            raw_target = str(getattr(m, "TARGET", "") or "")
            if not user and "@" in raw_target:
                user = raw_target.split("@", 1)[0]
            if not key:
                key = str(getattr(m, "KEY", "") or "")
        except Exception:
            pass
    user = user or "fengwei"
    key = key or r"C:\Users\FW\.ssh\id_rsa"
    host = os.environ.get("XCROSS_MAC_HOST") or os.environ.get("XCROSS_MAC_IPV4") or MAC_IPV4_DEFAULT
    return host, user, key


def _v6_target_and_opts() -> tuple[list[str], str]:
    try:
        m = load_mac_ssh_v6()
        raw_opts = getattr(m, "SSH_OPTS", None) or list(DEFAULT_SSH_OPTS)
        target = str(getattr(m, "TARGET", "") or "")
        if not target:
            target = "fengwei@" + str(getattr(m, "V6_ADDR", ""))
        return clean_ssh_opts(raw_opts, family=6), target
    except Exception:
        return clean_ssh_opts(DEFAULT_SSH_OPTS, family=6), ""


def _resolve_route(force_probe: bool = False, prefer_v4: bool | None = None) -> tuple[list[str], str, bool]:
    explicit = os.environ.get("XCROSS_SIM_SSH_TARGET", "").strip()
    if explicit:
        fam = 6 if ":" in explicit.split("@")[-1] else 4
        m = None
        try:
            m = load_mac_ssh_v6()
        except Exception:
            pass
        opts = clean_ssh_opts(getattr(m, "SSH_OPTS", None) or DEFAULT_SSH_OPTS, family=fam)
        return opts, explicit, fam == 4

    host, user, key = _ipv4_identity()
    want_v4 = True if prefer_v4 is None else bool(prefer_v4)
    cache_key = f"{host}|{user}|{key}|{want_v4}"
    now = time.time()
    with _ROUTE_LOCK:
        if not force_probe and _ROUTE_CACHE["opts"] and _ROUTE_CACHE["key"] == cache_key and now - _ROUTE_CACHE["ts"] < 4.0:
            return list(_ROUTE_CACHE["opts"]), str(_ROUTE_CACHE["target"]), bool(_ROUTE_CACHE["use_v4"])

    v6_opts, v6_target = _v6_target_and_opts()
    use_v4 = False
    opts: list[str] = []
    target = ""
    if want_v4 and host and _tcp_reachable(host, 22, 1.2):
        opts = clean_ssh_opts([], family=4)
        if key and Path(key).is_file():
            opts.extend(["-o", "IdentitiesOnly=yes", "-i", key])
        target = f"{user}@{host}"
        use_v4 = True
    elif v6_target:
        opts, target, use_v4 = v6_opts, v6_target, False
    elif host and _tcp_reachable(host, 22, 2.5):
        opts = clean_ssh_opts([], family=4)
        if key and Path(key).is_file():
            opts.extend(["-o", "IdentitiesOnly=yes", "-i", key])
        target = f"{user}@{host}"
        use_v4 = True

    with _ROUTE_LOCK:
        _ROUTE_CACHE.update({"ts": time.time(), "key": cache_key, "opts": list(opts), "target": target, "use_v4": use_v4})
    return list(opts), target, use_v4


def get_ssh_options_and_target(force_probe: bool = False, prefer_v4: bool | None = None) -> tuple[list[str], str]:
    opts, target, _ = _resolve_route(force_probe=force_probe, prefer_v4=prefer_v4)
    return opts, target


def ssh_base_argv(target_override: str | None = None) -> list[str]:
    raise RuntimeError("XCodeCross IDE 运行于纯 Windows 本地模式，SSH / 隧道连接已禁用")
    opts, target = get_ssh_options_and_target()
    return ["ssh", *opts, target_override or target]


def ssh_exec(remote_cmd: str, timeout: float = 60, stdin_data: bytes | None = None, target_override: str | None = None):
    raise RuntimeError("XCodeCross IDE 运行于纯 Windows 本地模式，SSH 连接远程 Mac 已禁用")
    argv = ssh_base_argv(target_override)
    if stdin_data is None:
        return subprocess.run(
            [argv[0], "-n", *argv[1:], remote_cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
    return subprocess.run(
        [*argv, remote_cmd],
        input=stdin_data,
        capture_output=True,
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )


def alloc_port(exclude: set[int] | None = None) -> int:
    excluded = exclude or set()
    with _PORT_LOCK:
        for _ in range(80):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.bind(("127.0.0.1", 0))
                port = int(s.getsockname()[1])
            finally:
                s.close()
            if port in excluded or port in _RESERVED_PORTS:
                continue
            _RESERVED_PORTS.add(port)
            return port
    raise RuntimeError("no free local port available")


def release_port(port: int) -> None:
    with _PORT_LOCK:
        _RESERVED_PORTS.discard(port)


def port_listening(port: int, timeout: float = 0.4) -> bool:
    for host in ("::1", "127.0.0.1"):
        try:
            s = socket.create_connection((host, int(port)), timeout=timeout)
            s.close()
            return True
        except OSError:
            continue
    return False


class SimTunnelManager:
    """Persistent SSH -L tunnel (agent 18799 + VNC 5900) with reconnect and agent RPC."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.local_port = alloc_port()
        self.vnc_local_port = alloc_port({self.local_port})
        self.proc: subprocess.Popen | None = None
        self.token = ""
        self.url = f"http://[::1]:{self.local_port}"
        self.last_error = ""
        self.last_deploy_result: dict | None = None
        self._want = False
        self._stop = threading.Event()
        self._deploy_lock = threading.Lock()
        self._monitor: threading.Thread | None = None
        self._log_fh = None
        self._log_path: Path | None = None
        self._target_override: str | None = None
        self._prefer_v4: bool | None = None
        self._route_try_ts = 0.0
        self._in_ensure = False
        self._devices_cache: tuple[float, list] | None = None
        self._last_health_ok = 0.0
        self._last_restart_at = 0.0

    @property
    def vnc_port(self) -> int:
        return self.vnc_local_port

    def _open_log(self):
        if self._log_fh is None or self._log_fh.closed:
            log_dir = REPO_ROOT / ".ultragamestudio" / "logs"
            if not log_dir.parent.is_dir():
                log_dir = Path.home() / ".xcross" / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            self._log_path = log_dir / "sim_tunnel_ssh.log"
            self._log_fh = open(self._log_path, "ab", buffering=0)

    def _tail_log(self) -> str:
        try:
            p = self._log_path
            if p is None or not p.exists():
                return ""
            with open(p, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 4096))
                text = f.read().decode("utf-8", errors="replace")
            lines = [x for x in text.splitlines() if x.strip()]
            return " | ".join(lines[-8:])
        except Exception:
            return ""

    def _build_cmd(self, force_probe: bool = False) -> list[str]:
        opts, target, use_v4 = _resolve_route(force_probe=force_probe, prefer_v4=self._prefer_v4)
        target = self._target_override or target
        clean_opts = [o for o in opts if o not in ("-4", "-6")]
        return [
            "ssh", *clean_opts,
            "-o", "ExitOnForwardFailure=yes",
            "-N",
            "-L", f"[::1]:{self.local_port}:127.0.0.1:{AGENT_REMOTE_PORT}",
            "-L", f"127.0.0.1:{self.local_port}:127.0.0.1:{AGENT_REMOTE_PORT}",
            "-L", f"[::1]:{self.vnc_local_port}:127.0.0.1:{VNC_REMOTE_PORT}",
            "-L", f"127.0.0.1:{self.vnc_local_port}:127.0.0.1:{VNC_REMOTE_PORT}",
            target,
        ]

    def _kill_proc(self, proc: subprocess.Popen | None) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=3)
        except Exception:
            pass
        if os.name == "nt" and proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True, timeout=5, creationflags=CREATE_NO_WINDOW,
                )
            except Exception:
                pass

    def _start_ssh_locked(self, force_probe: bool = False) -> None:
        raise RuntimeError("XCodeCross IDE 运行于纯 Windows 本地模式，SSH 隧道已禁用")
        if self.proc is not None and self.proc.poll() is None:
            return
        self.proc = None
        self._open_log()
        self._log_fh.write(f"\n[{time.time():.1f}] start tunnel ports {self.local_port},{self.vnc_local_port} prefer_v4={self._prefer_v4}\n".encode())
        self.proc = subprocess.Popen(
            self._build_cmd(force_probe=force_probe),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=self._log_fh,
            creationflags=CREATE_NO_WINDOW,
        )

    def _restart_ssh_locked(self, reason: str, switch_route: bool = False) -> None:
        old = self.proc
        self.proc = None
        self._kill_proc(old)
        if switch_route:
            self._prefer_v4 = (not self._prefer_v4) if self._prefer_v4 is not None else False
            self._target_override = None
        self._last_restart_at = time.time()
        self._open_log()
        self._log_fh.write(f"\n[{time.time():.1f}] restart tunnel reason={reason} same_ports={self.local_port},{self.vnc_local_port} switch_route={switch_route}\n".encode())
        for attempt in range(4):
            self._start_ssh_locked(force_probe=(attempt > 0))
            time.sleep(0.5)
            if self.proc is not None and self.proc.poll() is None:
                return
            self.proc = None
            time.sleep(0.5)

    def _monitor_loop(self) -> None:
        backoff = 1.0
        health_fails = 0
        last_hc = 0.0
        while not self._stop.is_set():
            with self.lock:
                keep = self._want and not self._stop.is_set()
                proc = self.proc
                busy = self._in_ensure or self._deploy_lock.locked()
            if not keep:
                return
            if proc is None or proc.poll() is not None:
                with self.lock:
                    if not self._want or self._stop.is_set():
                        return
                    if not busy:
                        try:
                            self._start_ssh_locked(force_probe=True)
                            backoff = 1.0
                        except Exception as exc:
                            self.last_error = str(exc)
                self._stop.wait(backoff)
                backoff = min(10.0, backoff * 2)
                continue

            now = time.time()
            if not busy and now - last_hc >= 3.0 and now - self._last_restart_at >= 6.0:
                last_hc = now
                ok, st, detail = self._health(timeout=2.5)
                if ok:
                    health_fails = 0
                    self._last_health_ok = now
                else:
                    health_fails += 1
                    self.last_error = f"health check failed ({health_fails}): status={st} {detail}"
                    with self.lock:
                        self._open_log()
                        self._log_fh.write(f"\n[{time.time():.1f}] health fail #{health_fails}: {self.last_error}\n".encode())
                if health_fails >= 3:
                    health_fails = 0
                    with self.lock:
                        if self._want and not self._stop.is_set() and not self._in_ensure and not self._deploy_lock.locked():
                            self._restart_ssh_locked("http_health_dead", switch_route=False)
            self._stop.wait(1.0)

    def _http_once(self, method: str, path: str, data: bytes | None, headers: dict, timeout: float):
        conn = http.client.HTTPConnection("::1", self.local_port, timeout=timeout)
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            return int(resp.status), resp.read()
        finally:
            conn.close()

    def _health(self, timeout: float = 3.0):
        try:
            status, body = self._http_once("GET", "/health", None, {"X-XCross-Token": self.token or ""}, timeout)
            return status == 200, status, body.decode("utf-8", errors="replace")[:200]
        except Exception as exc:
            return False, 0, str(exc)

    def _read_token_ssh(self) -> str:
        cmd = 'cat "$HOME/' + TOKEN_REMOTE_REL + '" 2>/dev/null || true'
        try:
            r = ssh_exec(cmd, timeout=20, target_override=self._target_override)
            return (r.stdout or b"").decode("utf-8", errors="replace").strip()
        except Exception:
            return ""

    def _deploy_agent(self, timeout_s: float = 150) -> dict:
        with self._deploy_lock:
            deploy_py = find_deploy_script()
            if deploy_py is None:
                self.last_deploy_result = {"ok": False, "error": "deploy_agent.py not found"}
                return self.last_deploy_result
            result: dict = {}
            try:
                spec = importlib.util.spec_from_file_location("xcross_sim_agent_deploy", str(deploy_py))
                if spec is not None and spec.loader is not None:
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    if hasattr(mod, "deploy") and callable(mod.deploy):
                        out = mod.deploy()
                        if isinstance(out, dict):
                            result.update(out)
            except Exception as exc:
                result["deploy_error"] = str(exc)
            tok = str(result.get("token") or "")
            if not tok:
                try:
                    r = subprocess.run(
                        [sys.executable, str(deploy_py)],
                        capture_output=True, text=True,
                        timeout=min(150.0, max(20.0, timeout_s)),
                        creationflags=CREATE_NO_WINDOW,
                    )
                    result["cli_rc"] = r.returncode
                    for line in reversed((r.stdout or "").splitlines()):
                        try:
                            obj = json.loads(line)
                            if isinstance(obj, dict):
                                for k, v in obj.items():
                                    result.setdefault(k, v)
                                break
                        except Exception:
                            pass
                    if r.returncode == 0 and "ok" not in result:
                        result["ok"] = True
                    if r.returncode != 0:
                        result.setdefault("ok", False)
                except Exception as exc:
                    result["cli_error"] = str(exc)
            tok = str(result.get("token") or "")
            if tok:
                self.token = tok.strip()
            if not self.token:
                self.token = self._read_token_ssh()
            self.last_deploy_result = result
            return result

    def _maybe_fix_route(self) -> None:
        now = time.time()
        if now - self._route_try_ts < 60:
            return
        self._route_try_ts = now
        try:
            ps = (
                "powershell -NoProfile -NonInteractive -Command "
                "\"$i=(Get-NetRoute -DestinationPrefix '192.168.0.0/24' -ErrorAction SilentlyContinue "
                "| Sort-Object RouteMetric | Select-Object -First 1).InterfaceIndex; if ($i) { Write-Output $i }\""
            )
            r = subprocess.run(ps, capture_output=True, text=True, timeout=15, creationflags=CREATE_NO_WINDOW)
            m = re.search(r"\d+", r.stdout or "")
            if not m:
                return
            idx = m.group(0)
            ssh_mod = load_mac_ssh_v6()
            v6 = str(getattr(ssh_mod, "V6_ADDR", ""))
            if not v6:
                return
            base = v6.split("%")[0]
            _, target = get_ssh_options_and_target()
            user = target.split("@")[0]
            self._target_override = user + "@" + base + "%" + idx
        except Exception:
            pass

    def _ok_payload(self, devices: list) -> dict:
        self.url = f"http://[::1]:{self.local_port}"
        self._last_health_ok = time.time()
        return {
            "ok": True,
            "url": self.url,
            "port": self.local_port,
            "vnc_port": self.vnc_local_port,
            "token": self.token,
            "devices": devices,
        }

    def _devices_now(self, timeout: float = 5.0) -> list:
        now = time.time()
        if self._devices_cache and now - self._devices_cache[0] < 5.0:
            return self._devices_cache[1]
        devices: list = []
        try:
            dres = self.rpc("GET", "/devices", timeout=timeout)
            if isinstance(dres, dict) and isinstance(dres.get("devices"), list):
                devices = dres["devices"]
        except Exception:
            pass
        if devices:
            self._devices_cache = (time.time(), devices)
            self.devices = devices
        return devices

    def ensure_ready(self, deploy_if_missing: bool = True, timeout_s: float = 180) -> dict:
        with self.lock:
            self._want = True
            self._stop.clear()
            if self._monitor is None or not self._monitor.is_alive():
                self._monitor = threading.Thread(target=self._monitor_loop, daemon=True, name="SimTunnelMonitor")
                self._monitor.start()
            alive = self.proc is not None and self.proc.poll() is None
            have_token = bool(self.token)
        if alive and have_token:
            ok_fast, _, _ = self._health(timeout=2.0)
            if ok_fast:
                return self._ok_payload(self._devices_now(timeout=3.0))
        with self.lock:
            self._in_ensure = True
        try:
            with self.lock:
                try:
                    self._start_ssh_locked()
                except Exception as exc:
                    self.last_error = str(exc)

            deadline = time.time() + min(float(timeout_s), 120.0)
            tcp_since: float | None = None
            deployed = False
            last_msg = ""
            restarts = 0
            last_restart_ts = 0.0
            while time.time() < deadline:
                if self._stop.is_set() and not self._want:
                    return {"ok": False, "error": "tunnel stopped"}
                with self.lock:
                    if self._want and (self.proc is None or self.proc.poll() is not None):
                        try:
                            self._start_ssh_locked(force_probe=True)
                        except Exception as exc:
                            self.last_error = str(exc)
                ok, st, detail = self._health(timeout=2.5)
                if ok:
                    if not self.token:
                        self.token = self._read_token_ssh()
                    devices = self._devices_now(timeout=5.0)
                    return self._ok_payload(devices)
                last_msg = f"status={st} detail={detail}"
                now = time.time()
                tcp_up = port_listening(self.local_port, 0.4)
                if tcp_up:
                    if tcp_since is None:
                        tcp_since = now
                else:
                    tcp_since = None
                tcp_secs = (now - tcp_since) if tcp_since is not None else 0.0

                if not tcp_up and now - last_restart_ts >= 2.5 and now - self._last_restart_at >= 2.0:
                    last_restart_ts = now
                    restarts += 1
                    with self.lock:
                        if self._want and not self._stop.is_set():
                            self._restart_ssh_locked(f"ensure_not_healthy r{restarts}", switch_route=(restarts >= 2))
                    continue
                if deploy_if_missing and not deployed and tcp_secs >= 8.0 and restarts >= 2:
                    deployed = True
                    dep = self._deploy_agent(timeout_s=min(120.0, max(20.0, deadline - time.time())))
                    if not dep.get("ok"):
                        last_msg += f" deploy={str(dep.get('error') or dep.get('deploy_error') or 'failed')[:200]}"
                    continue
                time.sleep(0.4)

            tail = self._tail_log()
            err = f"sim tunnel/agent not ready: {last_msg}"
            if tail:
                err += " | ssh log: " + tail
            self.last_error = err
            return {"ok": False, "error": err}
        finally:
            self._in_ensure = False

    def get_endpoint(self) -> dict:
        alive = self.proc is not None and self.proc.poll() is None
        healthy = alive and self._health(timeout=2.0)[0]
        if not healthy or not self.token:
            r = self.ensure_ready(deploy_if_missing=True, timeout_s=60)
            if not r.get("ok"):
                return {"ok": False, "url": self.url, "token": self.token, "vnc_port": self.vnc_local_port, "error": r.get("error")}
        self.url = f"http://[::1]:{self.local_port}"
        return {"url": self.url, "token": self.token, "vnc_port": self.vnc_local_port}

    def check_udid(self, udid: Any) -> dict:
        if is_protected_udid(udid):
            return protected_error()
        return {"ok": True, "udid": udid}

    def _guard_rpc(self, method: str, path: str, body: Any) -> dict | None:
        p_up = str(path or "").upper()
        prot = PROTECTED_UDID.upper() in p_up
        for m in re.finditer(r"[?&](?:udid|device_udid)=([0-9A-Fa-f-]{36})", str(path or ""), re.I):
            if is_protected_udid(m.group(1)):
                prot = True
        if isinstance(body, dict):
            for k in ("udid", "device_udid"):
                if is_protected_udid(body.get(k)):
                    prot = True
            dev = body.get("device")
            if isinstance(dev, dict) and is_protected_udid(dev.get("udid")):
                prot = True
        if not prot:
            return None
        low = str(path or "").lower()
        m_up = str(method or "GET").upper()
        action = ""
        if isinstance(body, dict):
            action = str(body.get("action") or "").lower()
        mutating = m_up not in ("GET", "HEAD", "OPTIONS")
        sens = any(k in low or k in action for k in PROTECTED_KEYWORDS)
        if mutating or sens:
            return protected_error()
        return None

    def rpc(self, method: str, path: str, body: Any = None, timeout: float = 30, raw: bool = False):
        blocked = self._guard_rpc(method, path, body)
        if blocked is not None:
            if raw:
                return 403, json.dumps(blocked).encode("utf-8")
            return blocked

        alive = self.proc is not None and self.proc.poll() is None
        if not alive and not self._in_ensure:
            self._in_ensure = True
            try:
                self.ensure_ready(deploy_if_missing=True, timeout_s=min(60, max(15, int(timeout))))
            finally:
                self._in_ensure = False
        if not self.token and not self._in_ensure:
            self.token = self._read_token_ssh()

        m = str(method or "GET").upper()
        p = str(path or "/")
        if not p.startswith("/"):
            p = "/" + p
        data = None
        headers = {"X-XCross-Token": self.token or "", "Accept": "application/json"}
        if body is not None:
            if isinstance(body, bytes):
                data = body
            else:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"

        for attempt in range(2):
            headers["X-XCross-Token"] = self.token or ""
            try:
                status, content = self._http_once(m, p, data, headers, float(timeout))
            except Exception as exc:
                if raw:
                    return 0, b""
                return {"ok": False, "status": 0, "error": str(exc)}
            if status == 401 and attempt == 0:
                tok = self._read_token_ssh()
                if tok:
                    self.token = tok
                    continue
            if raw:
                return status, content
            text = content.decode("utf-8", errors="replace")
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"ok": status == 200, "status": status, "devices": parsed, "data": parsed, "raw": text}
            return {"ok": status == 200, "status": status, "raw": text}
        return (401, b"") if raw else {"ok": False, "error": "http 401"}

    def device_action(self, action: str, udid: str, payload: dict | None = None, timeout: float = 60):
        if is_protected_udid(udid) and action:
            return protected_error()
        body = dict(payload or {})
        body["udid"] = udid
        body.setdefault("action", action)
        return self.rpc("POST", f"/devices/{udid}/{action}", body=body, timeout=timeout)

    def stop(self):
        with self.lock:
            self._want = False
            self._stop.set()
            proc = self.proc
            self.proc = None
        if proc is not None and proc.poll() is None:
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
        with self.lock:
            if self._log_fh is not None:
                try:
                    self._log_fh.close()
                except Exception:
                    pass
                self._log_fh = None
        release_port(self.local_port)
        release_port(self.vnc_local_port)
        return {"ok": True}


def find_deploy_script() -> Path | None:
    p = REPO_ROOT / "tools" / "xcross-sim-agent" / "deploy_agent.py"
    if p.is_file():
        return p
    for c in REPO_ROOT.glob("tools/xcross-sim*/deploy_agent*.py"):
        if c.is_file():
            return c
    return None


_DEFAULT_TUNNEL: SimTunnelManager | None = None
_DEFAULT_LOCK = threading.Lock()


def get_default_tunnel() -> SimTunnelManager:
    global _DEFAULT_TUNNEL
    with _DEFAULT_LOCK:
        if _DEFAULT_TUNNEL is None:
            _DEFAULT_TUNNEL = SimTunnelManager()
        return _DEFAULT_TUNNEL
