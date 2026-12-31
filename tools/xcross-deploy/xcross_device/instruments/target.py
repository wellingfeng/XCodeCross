"""App and PID checks shared by the recording and snapshot commands."""

from __future__ import annotations

import contextlib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from ..debug_config import load_config, parser
from ..debug_package import validate_symbols
from ..lldb_bridge import select_usb
from ..session import lockdown_context


def parse_remote_address(spec: str | None) -> tuple[str, int] | None:
    """Parse `host:port` or `[ipv6]:port` for paired Apple RemotePairing RSD tunnels."""
    if spec is None:
        return None
    text = str(spec).strip()
    if not text:
        return None
    if text.startswith("["):
        host, sep, port_str = text[1:].partition("]:")
    else:
        if text.count(":") != 1:
            raise ValueError("无效的 --remote-address 格式，请使用 host:port 或 [ipv6]:port")
        host, sep, port_str = text.rpartition(":")
    host = host.strip()
    if not sep or not host or any(ch.isspace() or ch in "/\\" for ch in host):
        raise ValueError("无效的 --remote-address 格式，请使用 host:port 或 [ipv6]:port")
    try:
        port = int(port_str)
    except ValueError as exc:
        raise ValueError("无效的 --remote-address 端口，请使用 1..65535") from exc
    if not 1 <= port <= 65535:
        raise ValueError("无效的 --remote-address 端口，请使用 1..65535")
    return host, port


def target_config(path, *, stacks):
    cfg = load_config(parser().parse_args(["offline", "--config", str(path.resolve())]))
    for field in ("installed_bundle_id", "executable", "build_number"):
        if not cfg.get(field):
            raise ValueError(f"配置缺少 {field}")
    if stacks:
        if not cfg.get("binary") or not cfg.get("dsym"):
            raise ValueError("录制调用栈需要 binary 和 dsym，或使用 --counters-only")
        meta = validate_symbols(cfg["binary"], cfg["dsym"])
        cfg["uuid"] = meta["uuid"].upper()
        cfg["dwarf"] = Path(meta["dwarf"])
        _, cfg["base"], cfg["span"] = image(cfg["binary"])
    cfg["mode"] = "config"
    return cfg


def build_zero_config(args, *, stacks: bool = False) -> dict[str, Any]:
    """Build a target descriptor directly from CLI flags without an `xcross debug` JSON file."""
    remote_address = parse_remote_address(getattr(args, "remote_address", None))
    wireless = bool(getattr(args, "wireless", False) or remote_address is not None)
    if getattr(args, "system", False):
        mode = "system"
    elif getattr(args, "pid", None) is not None:
        mode = "pid"
    else:
        mode = "bundle"
    cfg: dict[str, Any] = {
        "mode": mode,
        "udid": getattr(args, "udid", None),
        "wireless": wireless,
        "remote_address": remote_address,
        "installed_bundle_id": getattr(args, "bundle_id", None),
        "pid": getattr(args, "pid", None),
        "source_map": {},
    }
    if getattr(args, "device_support", None):
        cfg["device_support"] = args.device_support.resolve()
    binary = getattr(args, "binary", None)
    dsym = getattr(args, "dsym", None)
    if bool(binary) != bool(dsym):
        raise ValueError("请同时提供 --binary 和 --dsym，或省略两者以指标模式运行")
    if binary and dsym:
        cfg["binary"] = binary.resolve()
        cfg["dsym"] = dsym.resolve()
        if stacks:
            meta = validate_symbols(cfg["binary"], cfg["dsym"])
            cfg["uuid"] = meta["uuid"].upper()
            cfg["dwarf"] = Path(meta["dwarf"])
            _, cfg["base"], cfg["span"] = image(cfg["binary"])
    elif stacks:
        raise ValueError("录制调用栈需要 --config 或同时提供 --binary 和 --dsym")
    return cfg


def rsd_device_meta(rsd) -> dict[str, str]:
    """Extract iOS version, build, product type and UDID from a connected RSD peer_info."""
    peer = getattr(rsd, "peer_info", None) or {}
    props = peer.get("Properties") if isinstance(peer, dict) else {}
    if not isinstance(props, dict):
        props = {}
    osversion = str(getattr(rsd, "product_version", None) or props.get("OSVersion") or "")
    if osversion and osversion.split(".")[0].isdigit() and int(osversion.split(".")[0]) < 17:
        raise ValueError("性能采集需要 iOS 17 及以上的设备通道")
    return {
        "udid": str(props.get("UniqueDeviceID") or ""),
        "ios": osversion or "17.0",
        "osbuild": str(props.get("BuildVersion") or ""),
        "productType": str(props.get("ProductType") or ""),
        "name": str(props.get("DeviceName") or ""),
    }


async def usb_device_meta(udid: str | None = None) -> dict[str, str]:
    """Select one USB iPhone/iPad and verify Developer Mode and iOS 17+."""
    u = await select_usb(udid)
    async with lockdown_context(u, autopair=False) as lc:
        if not await lc.get_developer_mode_status():
            raise ValueError("设备未启用开发者模式")
        osversion = str(lc.product_version)
        if int(osversion.split(".")[0]) < 17:
            raise ValueError("性能采集需要 iOS 17 及以上的设备通道")
        osbuild = str(await lc.get_value(key="BuildVersion"))
        product_type = str(await lc.get_value(key="ProductType") or "")
        name = str(await lc.get_value(key="DeviceName") or "")
    return {
        "udid": u,
        "ios": osversion,
        "osbuild": osbuild,
        "productType": product_type,
        "name": name,
    }


async def device(cfg):
    from pymobiledevice3.services.installation_proxy import InstallationProxyService

    u = await select_usb(cfg.get("udid"))
    async with lockdown_context(u, autopair=False) as lc:
        if not await lc.get_developer_mode_status():
            raise ValueError("设备未启用开发者模式")
        osversion = str(lc.product_version)
        cfg["osbuild"] = str(await lc.get_value(key="BuildVersion"))
        if int(osversion.split(".")[0]) < 17:
            raise ValueError("性能采集需要 iOS 17 及以上的设备通道")
        async with InstallationProxyService(lc) as svc:
            bid = cfg["installed_bundle_id"]
            app = (await svc.get_apps(application_type="User", bundle_identifiers=[bid])).get(bid) or {}
            if (
                app.get("IsPlaceholder")
                or app.get("CFBundleExecutable") != cfg["executable"]
                or str(app.get("CFBundleVersion")) != cfg["build_number"]
            ):
                raise ValueError("设备上的应用、构建号或可执行文件不匹配")
            metal = app.get("MetalCaptureEnabled")
    return u, osversion, metal


async def resolve_bundle_usb(udid: str, bundle_id: str) -> dict[str, Any]:
    """Query installed app metadata by Bundle ID over USB without requiring a local config JSON."""
    from pymobiledevice3.services.installation_proxy import InstallationProxyService

    async with lockdown_context(udid, autopair=False) as lc:
        async with InstallationProxyService(lc) as svc:
            apps = await svc.get_apps(application_type="Any", bundle_identifiers=[bundle_id])
            app = apps.get(bundle_id) or {}
    if not app or app.get("IsPlaceholder"):
        raise ValueError(f"设备上未找到已安装的应用 {bundle_id}，可先执行 xcross instruments apps 查看")
    return {
        "installed_bundle_id": bundle_id,
        "executable": str(app.get("CFBundleExecutable") or bundle_id.rsplit(".", 1)[-1]),
        "build_number": str(app.get("CFBundleVersion") or ""),
        "metalFlag": app.get("MetalCaptureEnabled"),
        "name": str(app.get("CFBundleDisplayName") or app.get("CFBundleName") or ""),
    }


async def resolve_bundle_dvt(dvt, bundle_id: str) -> dict[str, Any]:
    """Query installed app metadata over DVT ApplicationListing (works over wireless RSD)."""
    from pymobiledevice3.services.dvt.instruments.application_listing import ApplicationListing

    matched: dict[str, Any] = {}
    with contextlib.suppress(Exception):
        async with ApplicationListing(dvt) as listing:
            for item in await listing.applist():
                if isinstance(item, dict) and item.get("CFBundleIdentifier") == bundle_id:
                    matched = item
                    break
    exe = str(
        matched.get("ExecutableName")
        or matched.get("CFBundleExecutable")
        or bundle_id.rsplit(".", 1)[-1]
    )
    return {
        "installed_bundle_id": bundle_id,
        "executable": exe,
        "build_number": str(matched.get("Version") or matched.get("CFBundleVersion") or ""),
        "metalFlag": None,
        "name": str(matched.get("DisplayName") or matched.get("CFBundleDisplayName") or exe),
    }


async def resolve_pid_info(dvt, pid: int) -> dict[str, Any]:
    """Verify that `pid` is currently running and capture its start timestamp for continuity checks."""
    from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo

    async with DeviceInfo(dvt) as di:
        procs = await di.proclist()
    for p in procs:
        if isinstance(p, dict) and p.get("pid") == int(pid):
            start = p.get("startDate")
            start_iso = start.isoformat() if hasattr(start, "isoformat") else str(start or "")
            return {
                "pid": int(pid),
                "name": str(p.get("name") or f"pid-{pid}"),
                "realAppName": str(p.get("realAppName") or ""),
                "isApplication": bool(p.get("isApplication")),
                "startDate": start_iso,
            }
    raise ValueError(f"设备上未找到正在运行的 PID {pid}，可先执行 xcross instruments processes 查看")


async def verify_pid_unchanged(dvt, expected: dict[str, Any]) -> None:
    """Confirm that a `--pid` target remained the same process instance across the measurement."""
    try:
        current = await resolve_pid_info(dvt, int(expected["pid"]))
    except ValueError as exc:
        raise ValueError("录制期间目标进程已退出，已丢弃采样") from exc
    if expected.get("startDate") and current.get("startDate") and current["startDate"] != expected["startDate"]:
        raise ValueError("录制期间目标 PID 被新进程复用，已丢弃采样")


async def running(pc, bid, args):
    pid = await pc.process_identifier_for_bundle_identifier(bid)
    if not pid or pid <= 0:
        if not getattr(args, "launch", False):
            raise ValueError("请先打开目标应用，record 也支持 --launch")
        env: dict[str, str] = {}
        if getattr(args, "metal_hud", False):
            env.update({"MTL_HUD_ENABLED": "1", "MTL_HUD_LOG_ENABLED": "1"})
        if getattr(args, "frame_pacing", False):
            from .power import FRAME_PACING_LAUNCH_ENV

            env.update(FRAME_PACING_LAUNCH_ENV)
        pid = await pc.launch(
            bundle_id=bid, arguments=[], kill_existing=False, start_suspended=False, environment=env
        )
    elif getattr(args, "foreground", False):
        active = await pc.launch(bundle_id=bid, arguments=[], kill_existing=False, start_suspended=False)
        if pid != active:
            raise ValueError("切换前台后 PID 改变，已停止")
    if not pid or pid <= 0 or await pc.process_identifier_for_bundle_identifier(bid) != pid:
        raise ValueError("目标 PID 不稳定")
    return int(pid)


@asynccontextmanager
async def connect_rsd(udid=None, *, wireless=False, remote_address=None):
    """Connect to an iOS 17+ RSD tunnel over USB (default) or paired Wi-Fi RemotePairing."""
    from pymobiledevice3.remote.rsd_tunnel import PreferredRsdTunnel
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

    if wireless or remote_address is not None:
        async with UserspaceRsdTunnel(
            serial=udid,
            autopair=False,
            remotepairing=True,
            remotepairing_address=remote_address,
        ) as rsd:
            yield rsd, "wireless-rsd"
    else:
        async with PreferredRsdTunnel(serial=udid, autopair=False) as rsd:
            yield rsd, "usb-rsd"


@asynccontextmanager
async def instruments_session(udid=None, *, wireless=False, remote_address=None):
    """Open one RSD tunnel + DvtProvider + ProcessControl and also expose RSD metadata & transport."""
    from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
    from pymobiledevice3.services.dvt.instruments.process_control import ProcessControl

    async with connect_rsd(udid, wireless=wireless, remote_address=remote_address) as (rsd, transport):
        async with DvtProvider(rsd) as dvt, ProcessControl(dvt) as pc:
            yield rsd, dvt, pc, transport


@asynccontextmanager
async def instruments(udid=None, *, wireless=False, remote_address=None):
    async with instruments_session(udid, wireless=wireless, remote_address=remote_address) as (
        _rsd,
        dvt,
        pc,
        _transport,
    ):
        yield dvt, pc


def _norm_ios_path(path: str) -> str:
    return path[8:] if path.startswith("/private/var/") else path


async def list_installed_apps(
    udid: str | None = None,
    *,
    include_system: bool = False,
    wireless: bool = False,
    remote_address: tuple[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Read-only listing of installed apps on the target device."""
    if wireless or remote_address is not None:
        from pymobiledevice3.services.dvt.instruments.application_listing import ApplicationListing
        from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider

        async with connect_rsd(udid, wireless=True, remote_address=remote_address) as (rsd, _):
            async with DvtProvider(rsd) as dvt, ApplicationListing(dvt) as listing:
                raw = await listing.applist()
        rows: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            bid = str(item.get("CFBundleIdentifier") or "")
            if not bid:
                continue
            app_type = str(item.get("Type") or item.get("ApplicationType") or "")
            if not include_system and app_type.lower() != "user":
                continue
            rows.append(
                {
                    "bundleId": bid,
                    "name": str(item.get("DisplayName") or item.get("CFBundleDisplayName") or ""),
                    "executable": str(item.get("ExecutableName") or item.get("CFBundleExecutable") or ""),
                    "version": str(item.get("Version") or ""),
                    "build": str(item.get("BundleVersion") or ""),
                    "type": app_type or "User",
                    "debuggable": None,
                    "metalCaptureEnabled": None,
                }
            )
        rows.sort(key=lambda r: (r["type"] != "User", r["bundleId"].lower()))
        return rows

    from pymobiledevice3.services.installation_proxy import InstallationProxyService

    selected = await select_usb(udid)
    async with lockdown_context(selected, autopair=False) as lc:
        async with InstallationProxyService(lc) as svc:
            apps = await svc.get_apps(application_type="Any" if include_system else "User")
    rows = []
    for bid, meta in apps.items():
        if not isinstance(meta, dict) or meta.get("IsPlaceholder"):
            continue
        ent = meta.get("Entitlements") if isinstance(meta.get("Entitlements"), dict) else {}
        rows.append(
            {
                "bundleId": str(bid),
                "name": str(meta.get("CFBundleDisplayName") or meta.get("CFBundleName") or ""),
                "executable": str(meta.get("CFBundleExecutable") or ""),
                "version": str(meta.get("CFBundleShortVersionString") or ""),
                "build": str(meta.get("CFBundleVersion") or ""),
                "type": str(meta.get("ApplicationType") or "User"),
                "debuggable": ent.get("get-task-allow"),
                "metalCaptureEnabled": meta.get("MetalCaptureEnabled"),
            }
        )
    rows.sort(key=lambda r: (r["type"] != "User", r["bundleId"].lower()))
    return rows


def match_process_bundle_id(
    name: str, real_name: str, path_to_bid: dict[str, str], exe_to_bids: dict[str, set[str]]
) -> str:
    """Resolve a process's Bundle ID unambiguously by normalized bundle path, falling back only to unique executables."""
    norm_real = _norm_ios_path(real_name)
    if norm_real:
        for bpath, bid in path_to_bid.items():
            if norm_real == bpath or norm_real.startswith(bpath + "/"):
                return bid
    candidates = exe_to_bids.get(name)
    if candidates and len(candidates) == 1:
        return next(iter(candidates))
    return ""


async def list_running_processes(
    udid: str | None = None,
    *,
    apps_only: bool = False,
    wireless: bool = False,
    remote_address: tuple[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Read-only listing of running processes via DVT DeviceInfo (works over USB or wireless RSD)."""
    from pymobiledevice3.services.dvt.instruments.application_listing import ApplicationListing
    from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo
    from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider

    selected_udid = udid if (wireless or remote_address is not None) else await select_usb(udid)
    async with connect_rsd(selected_udid, wireless=wireless, remote_address=remote_address) as (rsd, _):
        async with DvtProvider(rsd) as dvt:
            async with DeviceInfo(dvt) as di:
                procs = await di.proclist()
            path_to_bid: dict[str, str] = {}
            exe_to_bids: dict[str, set[str]] = {}
            with contextlib.suppress(Exception):
                async with ApplicationListing(dvt) as listing:
                    for app in await listing.applist():
                        if not isinstance(app, dict):
                            continue
                        bid = str(app.get("CFBundleIdentifier") or "")
                        exe = str(app.get("ExecutableName") or app.get("CFBundleExecutable") or "")
                        path = _norm_ios_path(str(app.get("BundlePath") or app.get("Path") or "").rstrip("/"))
                        if bid and path:
                            path_to_bid[path] = bid
                        if bid and exe:
                            exe_to_bids.setdefault(exe, set()).add(bid)

    rows: list[dict[str, Any]] = []
    for p in procs:
        if not isinstance(p, dict):
            continue
        is_app = bool(p.get("isApplication"))
        if apps_only and not is_app:
            continue
        name = str(p.get("name") or "")
        real_name = str(p.get("realAppName") or "")
        bundle_id = match_process_bundle_id(name, real_name, path_to_bid, exe_to_bids)
        start = p.get("startDate")
        rows.append(
            {
                "pid": int(p.get("pid") or 0),
                "name": name,
                "isApplication": is_app,
                "bundleId": bundle_id,
                "realAppName": real_name,
                "startDate": start.isoformat() if hasattr(start, "isoformat") else str(start or ""),
            }
        )
    rows.sort(key=lambda r: (not r["isApplication"], r["pid"]))
    return rows


def image(path):
    from apple_symbols.macho import parse_macho

    with path.open("rb") as src:
        obj = parse_macho(src)
    if not obj or not obj.uuid or not obj.vmsize or obj.vmaddr is None:
        raise ValueError(f"无法读取 Mach-O 代码段 {path.name}")
    return str(obj.uuid).upper(), obj.vmaddr, obj.vmsize
