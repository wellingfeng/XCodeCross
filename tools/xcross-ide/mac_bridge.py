#!/usr/bin/env python3
"""Persistent SSH transport bridge to the Mac host.

Uses one Paramiko TCP transport with multiplexed channels so commands, file
transfers, and interactive LLDB sessions never depend on new inbound TCP connects.
"""

from __future__ import annotations

import io
import os
import shlex
import socket
import tarfile
import threading
import time
from pathlib import Path
from typing import Any

LANE_UDIDS = {
    "lane0": "5EC0D49B-BC37-4046-BF8C-FE3939289DDE",
    "lane1": "9DEE4818-3323-46A9-A394-4E07A34B08AF",
    "lane2": "A4C34B16-ACC7-4EB6-BC79-5F4D56899D2B",
    "lane3": "CC15E30C-5406-462A-A379-3285F79869BF",
    "parity": "6532F366-530F-4C6C-9F5C-8F98D7030558",
}

PROTECTED_UDIDS = {
    "9F85E5B9-C9B8-47F5-87A3-B6164FD8D5CB",
}

MAC_HOST = os.environ.get("XCROSS_MAC_HOST", "192.168.0.114")
MAC_USER = os.environ.get("XCROSS_MAC_USER", "fengwei")
MAC_KEY = os.environ.get("XCROSS_MAC_KEY", r"C:\Users\FW\.ssh\id_rsa")
DEVELOPER_ENV = "export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer; export PATH=$DEVELOPER_DIR/usr/bin:/usr/local/bin:/opt/homebrew/bin:$PATH; "


def resolve_lane_udid(lane_or_udid: str | None) -> str:
    s = (lane_or_udid or "lane2").strip()
    if s.lower() in LANE_UDIDS:
        return LANE_UDIDS[s.lower()]
    return s


def assert_not_protected(udid: str) -> None:
    if (udid or "").upper() in PROTECTED_UDIDS:
        raise ValueError(f"Simulator {udid} is protected and cannot be controlled by XCodeCross IDE")


class MacBridge:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._client = None
        self._transport = None

    def _new_client(self):
        raise RuntimeError("XCodeCross IDE 运行于纯 Windows 本地模式，SSH 连接远程 Mac 已禁用")
        import paramiko
        import logging

        logging.getLogger("paramiko").setLevel(logging.CRITICAL)
        last_exc: Exception | None = None
        for attempt in range(12):
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            try:
                client.connect(
                    MAC_HOST, port=22, username=MAC_USER, key_filename=MAC_KEY,
                    timeout=25, banner_timeout=30, auth_timeout=20,
                    allow_agent=False, look_for_keys=False,
                )
                tr = client.get_transport()
                if tr:
                    tr.set_keepalive(10)
                return client, tr
            except Exception as exc:
                last_exc = exc
                try:
                    client.close()
                except Exception:
                    pass
                time.sleep(0.8)
        raise RuntimeError(f"Cannot establish SSH transport to {MAC_HOST}: {last_exc}")

    def transport(self):
        raise RuntimeError("XCodeCross IDE 运行于纯 Windows 本地模式，SSH 连接远程 Mac 已禁用")
        with self._lock:
            if self._transport is not None and self._transport.is_active():
                return self._transport
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
            self._client, self._transport = self._new_client()
            return self._transport

    def invalidate(self) -> None:
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
            self._client = None
            self._transport = None

    def open_channel(self, command: str, timeout: float = 60.0):
        raise RuntimeError("XCodeCross IDE 运行于纯 Windows 本地模式，SSH 连接远程 Mac 已禁用")
        last_exc: Exception | None = None
        for attempt in range(6):
            try:
                tr = self.transport()
                ch = tr.open_session(timeout=25)
                ch.settimeout(timeout)
                ch.exec_command(command)
                return ch
            except Exception as exc:
                last_exc = exc
                time.sleep(1.0)
                try:
                    if not self.transport().is_active():
                        self.invalidate()
                except Exception:
                    self.invalidate()
        raise RuntimeError(f"Failed to open SSH channel: {last_exc}")

    @staticmethod
    def _drain_channel(ch, timeout: float) -> tuple[int, bytes, bytes]:
        out = bytearray()
        err = bytearray()
        deadline = time.time() + timeout
        try:
            while True:
                got = False
                while ch.recv_ready():
                    d = ch.recv(65536)
                    if not d:
                        break
                    out.extend(d)
                    got = True
                while ch.recv_stderr_ready():
                    d = ch.recv_stderr(65536)
                    if not d:
                        break
                    err.extend(d)
                    got = True
                if ch.exit_status_ready() and not ch.recv_ready() and not ch.recv_stderr_ready():
                    break
                if time.time() > deadline:
                    try:
                        ch.close()
                    except Exception:
                        pass
                    raise TimeoutError(f"Remote command timed out after {timeout}s: partial={out[-300:]!r}")
                if not got:
                    time.sleep(0.02)
            rc = ch.recv_exit_status()
            return rc, bytes(out), bytes(err)
        finally:
            try:
                ch.close()
            except Exception:
                pass

    def run_bash(self, script: str, timeout: float = 120.0) -> tuple[int, str, str]:
        ch = self.open_channel(DEVELOPER_ENV + "exec /bin/bash -s", timeout=timeout)
        data = script.encode("utf-8")
        mv = memoryview(data)
        sent = 0
        ch.settimeout(30)
        while sent < len(data):
            n = ch.send(mv[sent: sent + 65536])
            sent += max(n, 1) if n else 0
            if n == 0:
                raise RuntimeError("SSH channel closed during stdin write")
        ch.shutdown_write()
        ch.settimeout(timeout)
        rc, out, err = self._drain_channel(ch, timeout)
        return rc, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    def run(self, cmd: list[str] | str, timeout: float = 60.0) -> tuple[int, str, str]:
        cmd_str = shlex.join(cmd) if isinstance(cmd, list) else cmd
        return self.run_bash(cmd_str, timeout=timeout)

    def run_checked(self, script: str, timeout: float = 120.0) -> str:
        rc, out, err = self.run_bash(script, timeout=timeout)
        if rc != 0:
            raise RuntimeError(f"Mac command failed rc={rc}: {err.strip() or out.strip()}")
        return out

    def upload_tar(self, tar_bytes: bytes, remote_dir: str, timeout: float = 120.0) -> str:
        qdir = shlex.quote(remote_dir)
        ch = self.open_channel(DEVELOPER_ENV + f"mkdir -p {qdir} && tar -xzf - -C {qdir}", timeout=timeout)
        ch.settimeout(30)
        mv = memoryview(tar_bytes)
        sent = 0
        while sent < len(tar_bytes):
            n = ch.send(mv[sent: sent + 65536])
            if n <= 0:
                raise RuntimeError("SSH channel closed during tar upload")
            sent += n
        ch.shutdown_write()
        ch.settimeout(timeout)
        rc, out, err = self._drain_channel(ch, timeout)
        if rc != 0:
            raise RuntimeError(f"Remote tar extract failed rc={rc}: {err.decode('utf-8', 'replace') or out.decode('utf-8', 'replace')}")
        return out.decode("utf-8", "replace")

    def upload_path(self, local_path: str | Path, remote_dir: str, timeout: float = 120.0) -> str:
        p = Path(local_path)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=5) as tf:
            tf.add(str(p), arcname=p.name)
        return self.upload_tar(buf.getvalue(), remote_dir, timeout=timeout)

    def fetch_bytes(self, remote_path: str, timeout: float = 60.0) -> bytes:
        ch = self.open_channel("cat " + shlex.quote(remote_path), timeout=timeout)
        out = bytearray()
        deadline = time.time() + timeout
        try:
            while True:
                while ch.recv_ready():
                    out.extend(ch.recv(65536))
                if ch.exit_status_ready() and not ch.recv_ready():
                    break
                if time.time() > deadline:
                    raise TimeoutError(f"Timed out fetching {remote_path}")
                time.sleep(0.01)
            rc = ch.recv_exit_status()
            if rc != 0:
                raise FileNotFoundError(f"Remote file missing or unreadable: {remote_path} (rc={rc})")
            return bytes(out)
        finally:
            ch.close()


_BRIDGE: MacBridge | None = None
_BRIDGE_LOCK = threading.Lock()


def get_bridge() -> MacBridge:
    global _BRIDGE
    with _BRIDGE_LOCK:
        if _BRIDGE is None:
            _BRIDGE = MacBridge()
        return _BRIDGE


def make_tar_bytes(root_dir: str | Path, arc_root: bool = False, exclude_names: tuple[str, ...] = ("build", ".git", "__pycache__")) -> bytes:
    root = Path(root_dir)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=5) as tf:
        if arc_root:
            tf.add(str(root), arcname=root.name, filter=lambda ti: None if Path(ti.name).name not in exclude_names else None)
        else:
            for item in sorted(root.iterdir()):
                if item.name in exclude_names:
                    continue
                tf.add(str(item), arcname=item.name)
    return buf.getvalue()


if __name__ == "__main__":
    b = get_bridge()
    print(b.run_bash("echo bridge_ok; xcrun simctl list devices | grep XCIDE_ParitySim", timeout=30))
