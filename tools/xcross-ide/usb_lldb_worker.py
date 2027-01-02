#!/usr/bin/env python3
"""USB iOS live LLDB worker (executed by tools/xcross-deploy/.venv Python)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

DEPLOY_DIR = str(Path(__file__).resolve().parents[1] / "xcross-deploy")
WORKER_TIMEOUT = 14.0


def _write_status_file(status_file: str, obj: dict) -> None:
    try:
        status_path = Path(status_file)
        status_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = status_path.with_name(status_path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        tmp.replace(status_path)
    except Exception as exc:
        print(f"[usb_lldb_worker] status write failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


async def run_worker(args: argparse.Namespace) -> int:
    status_file = args.status_file
    ready_sent = {"flag": False}
    wrote_fail = {"flag": False}

    def write_status(obj):
        _write_status_file(status_file, obj)
        if obj.get("ready") is True:
            ready_sent["flag"] = True
        elif obj.get("ready") is False:
            wrote_fail["flag"] = True

    try:
        if DEPLOY_DIR not in sys.path:
            sys.path.insert(0, DEPLOY_DIR)
        from xcross_device.lldb_bridge import debug_bridge, _debug_pid, select_usb, executable_path
        from xcross_device.native_lldb import DebugTarget, attach_commands, execute_lldb
        from xcross_device.session import app_debug_status

        udid = await select_usb(args.udid or None)
        app_info = await app_debug_status(args.bundle_id, udid)
        remote_exe = executable_path(app_info)
        smap = json.loads(args.source_map) if args.source_map else {}
        target = DebugTarget(
            binary=Path(args.binary).resolve() if args.binary else None,
            dwarf=Path(args.dwarf).resolve() if args.dwarf else None,
            source_map={k: Path(v) for k, v in smap.items()},
        )

        async with debug_bridge(udid) as (provider, meta):
            port = int(meta["port"])
            async with _debug_pid(provider, args.bundle_id, None, foreground=False) as pid:
                cmds = attach_commands(target, port, remote_exe, int(pid), [], batch=False)
                cmds = [
                    "script lldb.debugger.SetAsync(True)" if "SetAsync(False)" in c else c
                    for c in cmds
                ]
                write_status({
                    "ready": True, "udid": udid, "pid": int(pid), "port": port,
                    "bundle_id": args.bundle_id, "remote_executable": remote_exe,
                    "initial_cmds": cmds,
                })
                res = await execute_lldb(target, cmds, interactive=True)
                return int(res.get("returncode") or 0)
    except Exception as exc:
        err_text = f"{type(exc).__name__}: {exc}"
        if not ready_sent["flag"] and not wrote_fail["flag"]:
            write_status({"ready": False, "error": err_text})
        print(f"[usb_lldb_worker] {err_text}", file=sys.stderr, flush=True)
        return 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--udid", default="")
    ap.add_argument("--bundle-id", required=True)
    ap.add_argument("--binary", default="")
    ap.add_argument("--dwarf", default="")
    ap.add_argument("--source-map", default="")
    ap.add_argument("--status-file", required=True)
    args = ap.parse_args()
    try:
        return asyncio.run(asyncio.wait_for(run_worker(args), timeout=WORKER_TIMEOUT))
    except BaseException as exc:
        msg = f"USB worker timeout after {WORKER_TIMEOUT}s: 未检测到 USB 设备或连接超时" if isinstance(exc, asyncio.TimeoutError) else f"{type(exc).__name__}: {exc}"
        _write_status_file(args.status_file, {"ready": False, "error": msg})
        print(f"[usb_lldb_worker] {msg}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
