"""iPhone debugserver port forwarding and Windows LLDB sessions."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
from pathlib import Path
from typing import Any

from .doctor import find_llvm_tool
from .errors import ExitCode, XCrossDeviceError
from .native_lldb import (
    DebugTarget, attach_commands, breakpoint_command, check_commands, connect_commands, execute_lldb, failure_details,
)
from .session import app_debug_status, developer_provider_context, list_devices

DEBUGPROXY_RSD_SERVICE = "com.apple.internal.dt.remote.debugproxy"
DEBUGSERVER_LEGACY_SERVICE = "com.apple.debugserver.DVTSecureSocketProxy"


def pick_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


async def select_usb(udid: str | None) -> str:
    devices = {d["udid"] for d in await list_devices() if d.get("connection_type") == "USB"}
    if udid:
        devices = {d for d in devices if d.replace("-", "").upper() == udid.replace("-", "").upper()}
    if len(devices) != 1:
        raise XCrossDeviceError(
            f"匹配到 {len(devices)} 台 USB 设备，请连接并解锁目标设备，或用 --udid 指定唯一设备。",
            code=ExitCode.NO_DEVICE,
        )
    return next(iter(devices))


def executable_path(app: dict[str, Any]) -> str:
    path = app.get("path") or ""
    exe = app.get("executable") or ""
    if not app.get("installed") or app.get("is_placeholder"):
        raise XCrossDeviceError("目标 App 尚未完成安装，安装占位符不能调试。", code=ExitCode.SIGNING_ERROR)
    if app.get("get_task_allow") is False:
        raise XCrossDeviceError("App 签名中 get-task-allow=false，需使用允许调试的开发签名。", code=ExitCode.SIGNING_ERROR)
    if not path.startswith("/") or not path.endswith(".app") or exe in ("", ".", "..") or "/" in exe or "\\" in exe:
        raise XCrossDeviceError("无法从设备获取 App 路径与 CFBundleExecutable。")
    return f"{path}/{exe}"


def build_lldb_connect_commands(
    port: int,
    host: str = "127.0.0.1",
    local_binary: Path | None = None,
    remote_app_path: str | None = None,
    pid: int | None = None,
    breakpoints: list[str] | None = None,
    launch: bool = False,
) -> list[str]:
    remote = remote_app_path
    if remote and remote.endswith(".app") and local_binary:
        remote += "/" + local_binary.name
    cmds = DebugTarget(local_binary).setup(remote)
    cmds += connect_commands(port, host)
    cmds.append("script lldb.debugger.SetAsync(False)")
    if pid is not None:
        cmds.append(f"process attach --pid {pid}")
    cmds.extend(breakpoint_command(bp) for bp in breakpoints or [])
    if pid is None and launch:
        cmds.append("process launch")
    return cmds


@contextlib.asynccontextmanager
async def debug_bridge(udid: str, port: int = 0, host: str = "127.0.0.1"):
    from pymobiledevice3.tcp_forwarder import LockdownTcpForwarder

    async with developer_provider_context(udid=udid) as (provider, meta):
        is_rsd = int((meta.get("product_version") or "17").split(".")[0]) >= 17
        service = DEBUGPROXY_RSD_SERVICE if is_rsd else DEBUGSERVER_LEGACY_SERVICE
        ready = asyncio.Event()
        forwarder = LockdownTcpForwarder(provider, port, service, listening_event=ready)
        task = asyncio.create_task(forwarder.start(address=host))
        listener = asyncio.create_task(ready.wait())
        try:
            done, _ = await asyncio.wait((task, listener), timeout=12, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                await task
            actual = forwarder.listening_port
            if not actual or not ready.is_set():
                raise XCrossDeviceError("debugserver 代理未启动。", code=ExitCode.DDI_OR_TUNNEL_ERROR)
            yield provider, {**meta, "service": service, "port": actual}
        finally:
            listener.cancel()
            task.cancel()
            await asyncio.gather(listener, task, return_exceptions=True)


async def run_debug_proxy(
    udid: str | None = None,
    local_port: int = 0,
    host: str = "127.0.0.1",
    bundle_id: str | None = None,
    local_binary: Path | None = None,
    as_json: bool = False,
) -> dict[str, Any]:
    udid = await select_usb(udid)
    remote = executable_path(await app_debug_status(bundle_id, udid)) if bundle_id else None
    async with debug_bridge(udid, local_port, host) as (_, meta):
        port = meta["port"]
        cmds = build_lldb_connect_commands(port, host, local_binary, remote, launch=bool(remote and local_binary))
        info = {
            "udid": udid, "transport": meta["transport"], "service": meta["service"],
            "listen": f"{host}:{port}", "status": "listening",
            "lldb_exe": str(find_llvm_tool("lldb.exe") or "") or None,
            "lldb_dap_exe": str(find_llvm_tool("lldb-dap.exe") or "") or None,
            "remote_app_path": remote.rsplit("/", 1)[0] if remote else None,
            "lldb_commands": cmds,
        }
        if as_json:
            print(json.dumps(info, ensure_ascii=False), flush=True)
        else:
            print(f"[debug-proxy] Listening on {host}:{port} -> {meta['service']}. Ctrl+C to stop.")
            print("\n".join(cmds), flush=True)
        await asyncio.Event().wait()
        return info


@contextlib.asynccontextmanager
async def _debug_pid(provider: Any, bundle_id: str, launch_args: list[str] | None, *, foreground: bool = False):
    from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
    from pymobiledevice3.services.dvt.instruments.process_control import ProcessControl

    async with DvtProvider(provider) as dvt, ProcessControl(dvt) as pc:
        pid = await pc.process_identifier_for_bundle_identifier(bundle_id)
        launched = not pid or pid <= 0
        if launched:
            pid = await pc.launch(
                bundle_id=bundle_id, arguments=launch_args or [], kill_existing=False, start_suspended=True,
            )
        try:
            if not pid or pid <= 0 or not await pc.is_debuggable(pid):
                raise XCrossDeviceError("DVT 未确认目标进程允许调试。", code=ExitCode.SIGNING_ERROR)
            if foreground and not launched:
                # A background game can accept an attach while its frame loop is suspended.
                active = await pc.launch(
                    bundle_id=bundle_id, arguments=[], kill_existing=False, start_suspended=False,
                )
                if active != pid:
                    raise XCrossDeviceError("切回前台后 DVT 返回的 PID 已改变，已停止附加。")
            yield int(pid)
        except BaseException:
            # Do not leave a process we just started waiting for a failed debugger.
            if launched and pid:
                with contextlib.suppress(Exception):
                    if await pc.process_identifier_for_bundle_identifier(bundle_id) == pid:
                        await pc.resume(pid)
            raise


async def live_session(
    target: DebugTarget,
    udid: str,
    app: dict[str, Any] | None,
    breakpoints: list[str],
    *,
    interactive: bool = False,
    launch_args: list[str] | None = None,
    foreground: bool = False,
    extra: list[str] | None = None,
    timeout: float = 300,
    out: Path | None = None,
    echo: bool = False,
) -> dict[str, Any]:
    target.runtime()
    if out and not interactive and (out.exists() or out.is_symlink()):
        raise FileExistsError(f"调试日志已存在，请指定新路径: {out}")
    for bp in breakpoints:
        breakpoint_command(bp)
    remote = executable_path(app) if app else None
    target.setup(remote)
    async with debug_bridge(udid) as (provider, meta):
        port = meta["port"]
        if app is None:
            cmds = check_commands(target, port)
            result = await execute_lldb(target, cmds, timeout=timeout, out=out, echo=echo)
        else:
            assert remote is not None
            async with _debug_pid(provider, app["bundle_id"], launch_args, foreground=foreground) as pid:
                cmds = attach_commands(target, port, remote, pid, breakpoints, batch=not interactive, extra=extra)
                result = await execute_lldb(
                    target, cmds, interactive=interactive, timeout=timeout, out=out, echo=echo,
                )
                if result["returncode"] or (not interactive and result.get("report", {}).get("pid") != pid):
                    raise XCrossDeviceError(
                        "LLDB 附加失败。", hint="用 --log 指向新文件查看本地日志。", details=failure_details(result)
                    )
                result.update(pid=pid, bundle_id=app["bundle_id"], remote_app_path=app["path"])
        result.update(transport=meta["transport"], service=meta["service"])
        return result


async def run_lldb_batch(
    bundle_id: str,
    udid: str | None = None,
    local_binary: Path | None = None,
    breakpoints: list[str] | None = None,
    extra_commands: list[str] | None = None,
    timeout_sec: float = 300.0,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Compatibility entry. Attach to the selected process, inspect it and detach."""
    udid = await select_usb(udid)
    app = await app_debug_status(bundle_id, udid)
    result = await live_session(
        DebugTarget(local_binary), udid, app, breakpoints or [], extra=extra_commands,
        timeout=timeout_sec, out=out_path,
    )
    result["udid"] = udid
    report = result["report"]
    if report.get("pid") != result["pid"] or (breakpoints and not report.get("breakpoint")):
        result["returncode"] = ExitCode.GENERAL_ERROR
    return result
