"""list 和 pull 仅读取已有捕获。capture 会显式冷启动支持 r.CaptureMetal 的开发版。"""

import asyncio
import hashlib
import json
import ntpath
from pathlib import PureWindowsPath
import shutil
import sys

from ..session import lockdown_context
from .target import device, instruments, resolve_bundle_usb, target_config, usb_device_meta


def directories(project, directory=None):
    if directory is not None:
        parts = directory.split("/")
        if parts[0] not in ("Documents", "Library", "tmp") or len(parts) > 16:
            raise ValueError("请从目标沙盒内的 Documents、Library 或 tmp 指定相对目录")
        return ("/".join(leaf(part) for part in parts),)
    project = leaf(project)
    return (
        f"Library/{project}/Saved/Profiling/MetalCapture",
        f"Documents/{project}/Saved/Profiling/MetalCapture",
        f"Library/Caches/{project.lower()}/saved/profiling/metalcapture",
    )


def leaf(value):
    reserved = getattr(ntpath, "isreserved", None)
    if (
        not value
        or value in (".", "..")
        or any(s in value for s in '/\\:*?"<>|')
        or any(ord(s) < 32 for s in value)
        or value.rstrip(". ") != value
        or (reserved(value) if reserved else PureWindowsPath(value).is_reserved())
    ):
        raise ValueError("拒绝无效的文件名")
    return value


def kind(st):
    t = st.get("st_ifmt")
    if t not in ("S_IFDIR", "S_IFREG") or st.get("LinkTarget"):
        raise ValueError("仅支持常规文件和目录")
    return t


async def traces(afc, roots):
    entries = []
    for directory in roots:
        current = ""
        for part in directory.split("/"):
            current = current + "/" + part if current else part
            if not await afc.exists(current):
                break
            if kind(await afc.stat(current)) != "S_IFDIR":
                raise ValueError("捕获路径不是目录")
        else:
            for name in await afc.listdir(directory):
                if name.lower().endswith(".gputrace"):
                    path = directory + "/" + leaf(name)
                    kind(await afc.stat(path))
                    entries.append(path)
    return sorted(entries)


async def inventory(afc, root):
    # A .gputrace may be a package directory. Refuse links and Windows name collisions.
    files = {}

    async def descend(path, depth):
        if depth > 16 or len(files) >= 10000:
            raise ValueError("跟踪包超出目录或文件数量限制")
        st = await afc.stat(path)
        if kind(st) == "S_IFREG":
            size = int(st["st_size"])
            if size < 0:
                raise ValueError("文件长度无效")
            files[path] = (size, str(st.get("st_mtime")))
        else:
            files[path] = None
            names = await afc.listdir(path)
            if len({leaf(n).casefold() for n in names}) != len(names):
                raise ValueError("同一目录有 Windows 无法区分的文件名")
            for n in sorted(names):
                await descend(path + "/" + n, depth + 1)

    await descend(root, 0)
    return files


async def pull(afc, source, out):
    items = await inventory(afc, source)
    total = sum(r[0] for r in items.values() if r)
    if not total:
        raise ValueError("跟踪文件为空，请等应用完成捕获")
    out.mkdir(parents=True, exist_ok=False)
    if shutil.disk_usage(out).free < total + 64 * 1024**2:
        raise ValueError("目标磁盘空间不足")
    label = leaf(source.rsplit("/", 1)[-1])
    pending = out / (label + ".partial")
    for path, entry in items.items():
        local = pending if path == source else pending.joinpath(*path[len(source) + 1 :].split("/"))
        if entry is None:
            local.mkdir()
            continue
        left = entry[0]
        digest = hashlib.sha1(usedforsecurity=False)  # AFC GET_FILE_HASH
        with local.open("xb") as dst:
            h = await afc.fopen(path, "r")
            try:
                while left:
                    buf = await afc.fread(h, min(left, 1024 * 1024))
                    if not buf or len(buf) > left:
                        raise ValueError("设备数据长度变化，保留本地临时文件")
                    digest.update(buf)
                    dst.write(buf)
                    left -= len(buf)
            finally:
                await afc.fclose(h)
        if digest.digest() != await afc.get_file_hash(path):
            raise ValueError("传输前后内容不一致，保留本地临时文件")
    if items != await inventory(afc, source):
        raise ValueError("读取期间跟踪包发生变化，保留本地临时文件")
    pending.rename(out / label)
    return {"path": str(out / label), "bytes": total, "files": sum(v is not None for v in items.values())}


async def request_frame(pc, bid):
    pid = await pc.process_identifier_for_bundle_identifier(bid)
    if pid and pid > 0:
        raise ValueError("目标已在运行，不会重启。可在游戏内执行 r.CaptureMetal 1，随后用 list 和 pull。")
    pid = await pc.launch(
        bundle_id=bid, arguments=['-ExecCmds="r.CaptureMetal 1"'], kill_existing=False, start_suspended=False
    )
    if not pid or pid <= 0:
        raise ValueError("启动失败，没有开始等待捕获。")
    return pid


async def captured_path(afc, existing, pc, bid, pid, roots):
    last = None
    stable = 0
    while True:
        await asyncio.sleep(1)
        if await pc.process_identifier_for_bundle_identifier(bid) != pid:
            raise ValueError("目标进程已变更，未自动取回文件。")
        new = set(await traces(afc, roots)) - set(existing)
        if len(new) > 1:
            raise ValueError("出现多份新跟踪文件，请用 list 和 pull 指定。")
        if not new:
            last, stable = None, 0
            continue
        path = next(iter(new))
        listing = await inventory(afc, path)
        if not any(row and row[0] for row in listing.values()):
            last, stable = None, 0
            continue
        stable = stable + 1 if last == listing else 0
        last = listing
        if stable >= 2:
            return path


async def main(args):
    if args.config is not None:
        cfg = target_config(args.config, stacks=False)
        if getattr(args, "udid", None):
            cfg["udid"] = args.udid
        roots = directories(args.project if args.project is not None else cfg["executable"], args.directory)
        u, version, flag = await device(cfg)
    else:
        meta = await usb_device_meta(getattr(args, "udid", None))
        u = meta["udid"]
        version = meta["ios"]
        cfg = await resolve_bundle_usb(u, args.bundle_id)
        flag = cfg["metalFlag"]
        roots = directories(args.project if args.project is not None else cfg["executable"], args.directory)
    if args.action == "capture" and flag is not True:
        raise ValueError("未确认 MetalCaptureEnabled=true，未启动应用。需要打包时启用该选项的测试版。")
    from pymobiledevice3.services.house_arrest import HouseArrestService

    dest = args.out
    async with lockdown_context(u, autopair=False) as lc:
        async with await HouseArrestService.create(
            lc, cfg["installed_bundle_id"], documents_only=False
        ) as afc:
            files = await traces(afc, roots)
            meta = {"iOS": version, "MetalCaptureEnabled": flag, "traces": files}
            if args.action == "pull":
                candidates = [p for p in files if p.rsplit("/", 1)[1] == args.name]
                if len(candidates) != 1:
                    raise ValueError("需要唯一、完整的已列出 .gputrace 文件名")
                meta["download"] = await pull(afc, candidates[0], dest)
            elif args.action == "capture":
                bid = cfg["installed_bundle_id"]
                async with instruments(u) as (_, pc):
                    pid = await request_frame(pc, bid)
                    print(f"已请求 PID {pid} 在启动时捕获一帧，等待新文件。", file=sys.stderr, flush=True)
                    try:
                        source = await asyncio.wait_for(captured_path(afc, files, pc, bid, pid, roots), 75)
                    except TimeoutError as exc:
                        raise ValueError(
                            "未等到稳定的新文件。请检查运行时 GPU 捕获支持及 r.CaptureMetal 日志。"
                        ) from exc
                meta["download"] = await pull(afc, source, dest)
            print(json.dumps(meta, ensure_ascii=False, indent=2))
