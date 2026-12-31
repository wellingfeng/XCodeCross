"""Developer-only sparse updates. No uninstall, full-install fallback, or data-container access."""

from __future__ import annotations

import hashlib
import plistlib
import re
import uuid
import warnings
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from xml.parsers.expat import ExpatError

from .debug_package import device_image, required_libraries
from .ipa_inspect import check_development_seals, inspect_ipa_or_app, parse_mobileprovision_bytes, read_metadata
from .resource_sync import _check_remote, _local_stat, _verify_upload
from .session import lockdown_context

INFO = "Info.plist"
SEAL = "_CodeSignature/CodeResources"
PROFILE = "embedded.mobileprovision"


def _metadata(root: Path, path: str) -> bytes:
    for part in (root, (root / path).parent, root / path):
        _local_stat(part)
    with (root / path).open("rb") as stream:
        return read_metadata(stream)


def _check_name(name: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. -]*", name) or name.endswith((" ", ".")):
        raise ValueError(f"不支持的应用或主程序名 {name!r}")


def _version(info: dict) -> str:
    parts = [info.get(k) for k in ("CFBundleVersion", "CFBundleShortVersionString")]
    if not parts[0] or any(
        p is not None and (not isinstance(p, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", p)) for p in parts
    ):
        raise ValueError("缺少有效的版本号，无法确定增量基线")
    return " ".join(p for p in parts if p)


def _same_resource_seals(old: dict, new: dict) -> bool:
    """Accept only a change in encoding or omission of an already sealed duplicate SHA-1."""
    if not isinstance(old, dict) or old.keys() != new.keys():
        return False
    if any(old[k] != new[k] for k in old if k != "files2"):
        return False
    previous, current = old["files2"], new["files2"]
    if not isinstance(previous, dict) or previous.keys() != current.keys():
        return False
    legacy = old.get("files", {})
    for name, entry in previous.items():
        incoming = current[name]
        if entry == incoming:
            continue
        if not isinstance(entry, dict) or not isinstance(incoming, dict) or not isinstance(legacy, dict):
            return False
        sha1 = legacy.get(name)
        if isinstance(sha1, dict):
            sha1 = sha1.get("hash")
        if not isinstance(sha1, bytes) or len(sha1) != 20 or entry.get("hash") != sha1:
            return False
        if not isinstance(entry.get("hash2"), bytes) or len(entry["hash2"]) != 32:
            return False
        if {k: v for k, v in entry.items() if k != "hash"} != incoming:
            return False
    return True


def _check_profile_change(original: bytes, incoming: bytes) -> None:
    old, new = map(parse_mobileprovision_bytes, (original, incoming))
    for profile in (old, new):
        ent = profile.get("Entitlements", {})
        team = profile.get("TeamIdentifier")
        devices = profile.get("ProvisionedDevices")
        app_id = ent.get("application-identifier")
        if (
            not isinstance(team, list)
            or len(team) != 1
            or not isinstance(team[0], str)
            or not isinstance(app_id, str)
            or not app_id.startswith(team[0] + ".")
            or "*" in app_id
            or ent.get("com.apple.developer.team-identifier") != team[0]
            or ent.get("get-task-allow") is not True
            or not isinstance(devices, list)
            or not devices
            or not all(isinstance(d, str) and d for d in devices)
            or profile.get("ProvisionsAllDevices")
        ):
            raise ValueError("续签仅支持同一团队、明确 App ID 且允许设备调试的开发描述文件")
    if old["TeamIdentifier"] != new["TeamIdentifier"] or old["Entitlements"] != new["Entitlements"]:
        raise ValueError("续签不能改变原开发团队、App ID 或描述文件授权范围")


def _without_verified_profile(seal: dict, raw: bytes) -> dict:
    """Exclude only the profile's proven content digests from the in-memory comparison."""
    legacy = seal.get("files")
    modern = seal.get("files2")
    if not isinstance(legacy, dict) or not isinstance(modern, dict):
        raise ValueError("续签要求 CodeResources 同时记录两种描述文件摘要")
    sha1 = hashlib.sha1(raw, usedforsecurity=False).digest()
    expected = {"hash2": hashlib.sha256(raw).digest()}
    if legacy.get(PROFILE) != sha1 or modern.get(PROFILE) not in (expected, {**expected, "hash": sha1}):
        raise ValueError("CodeResources 中的描述文件摘要或属性不匹配")
    return {
        **seal,
        "files": {k: v for k, v in legacy.items() if k != PROFILE},
        "files2": {k: v for k, v in modern.items() if k != PROFILE},
    }


def _check_baseline(baseline: Path, signed: Path, *, renew_profile: bool = False) -> tuple[dict[str, bytes], bool]:
    if baseline.samefile(signed):
        raise ValueError("需要独立保存的原安装元数据，不能与新签名共用目录")
    data = {name: _metadata(signed, name) for name in (INFO, PROFILE)}
    if not data[INFO] or data[INFO] != _metadata(baseline, INFO):
        raise ValueError(f"{INFO} 已改变，仅允许更换主程序")
    original_profile = _metadata(baseline, PROFILE)
    if not data[PROFILE] or (original_profile != data[PROFILE] and not renew_profile):
        raise ValueError(f"{PROFILE} 已改变，仅允许更换主程序")
    if renew_profile and original_profile == data[PROFILE]:
        raise ValueError("描述文件未变化，请移除 --renew-profile")
    before = _metadata(baseline, SEAL)
    data[SEAL] = _metadata(signed, SEAL)
    try:
        seal = plistlib.loads(data[SEAL])
        baseline_seal = seal if before == data[SEAL] else plistlib.loads(before)
    except (plistlib.InvalidFileException, ExpatError, ValueError, TypeError) as exc:
        raise ValueError("无法解析 CodeResources 文件清单") from exc
    if not isinstance(seal, dict) or not isinstance(seal.get("files2"), dict) or not seal["files2"]:
        raise ValueError("缺少有效的 CodeResources 文件清单")
    if renew_profile:
        if not isinstance(baseline_seal, dict):
            raise ValueError("缺少有效的原版 CodeResources 文件清单")
        _check_profile_change(original_profile, data[PROFILE])
        baseline_seal = _without_verified_profile(baseline_seal, original_profile)
        seal = _without_verified_profile(seal, data[PROFILE])
    if not _same_resource_seals(baseline_seal, seal):
        raise ValueError("CodeResources 记录的框架、资源或签名规则已改变")
    # Compare metadata that is sealed by the app. Do not open the cooked assets.
    for name in (INFO, PROFILE):
        entry = seal["files2"].get(name)
        if entry is not None:
            expected = entry.get("hash2") if isinstance(entry, dict) else None
            if not expected or expected != hashlib.sha256(data[name]).digest():
                raise ValueError(f"{name} 与 CodeResources 不匹配")
    return data, before != data[SEAL]


@dataclass(frozen=True)
class CodeUpdate:
    app: Path
    bundle_id: str
    application_id: str
    team: str
    executable: str
    version: str
    image_uuid: str
    files: tuple[str, ...]
    sizes: tuple[int, ...]
    digests: tuple[str, ...]
    keychain_groups: tuple[str, ...] = ()

    def manifest(self) -> bytes:
        # See Sidelight docs/fast-update.md. Only replace existing regular files.
        lines = ["ipaD", "1", self.version, *("+" + path for path in self.files), "xEOF"]
        return ("\n".join(lines) + "\n").encode("utf-8")

    def report(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "executable": self.executable,
            "uuid": self.image_uuid,
            "files": list(self.files),
            "file_bytes": sum(self.sizes),
            "resource_bytes": 0,
            "manifest_bytes": len(self.manifest()),
            "full_install_fallback": False,
            "profile_changed": PROFILE in self.files,
        }


def check_sealed_libraries(image: dict[str, Any], resources: bytes) -> list[str]:
    """A sparse payload cannot supply a framework missing from the installed baseline."""
    entries = plistlib.loads(resources)["files2"]
    names = set(entries)
    for name, item in entries.items():
        # A nested code seal identifies the framework instead of every file in it.
        if name.endswith(".framework") and isinstance(item, dict):
            cdhash = item.get("cdhash")
            if isinstance(cdhash, bytes) and len(cdhash) == 20 and item.get("requirement"):
                names.add(name + "/" + PurePosixPath(name).stem)
    return required_libraries(image, names)


def plan_update(
    baseline: Path, signed: Path, expected_id: str, udid: str | None = None, *, renew_profile: bool = False
) -> CodeUpdate:
    """Require the original metadata and the developer-signed replacement, never a personal/QA crossover."""
    if not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", expected_id):
        raise ValueError("需要完整的 installed_bundle_id")
    if not signed.is_dir() or signed.suffix != ".app" or not baseline.is_dir():
        raise ValueError("需要原安装的元数据目录和已开发签名的 .app 目录")
    metadata, update_seal = _check_baseline(baseline, signed, renew_profile=renew_profile)
    info = plistlib.loads(metadata[INFO])
    exe = info["CFBundleExecutable"]
    _check_name(exe)
    if exe.casefold() in {INFO.casefold(), PROFILE, "_codesignature"}:
        raise ValueError("主程序名称与包内元数据冲突")
    if info.get("CFBundleIdentifier") != expected_id:
        raise ValueError("原安装与新签名的 Info.plist 不一致，拒绝跨包更新")
    initial = _local_stat(signed / exe)
    result = inspect_ipa_or_app(signed, target_udid=udid)
    if not result["debuggable"]:
        raise ValueError("需要覆盖设备、允许调试的开发签名：" + " ".join(result["issues"] + result["warnings"]))
    image = device_image(result["macho"], exe)
    profile = result["profile"]
    app_id, team = image.get("application_identifier"), image.get("team_identifier")
    pattern = profile.get("application_identifier") or ""
    if not (
        isinstance(app_id, str)
        and app_id.partition(".")[0]
        and app_id.partition(".")[2] == expected_id
        and (pattern == app_id or (pattern.endswith(".*") and app_id.startswith(pattern[:-1])))
        and isinstance(team, str)
        and team
        and team in profile["team_identifier"]
    ):
        raise ValueError("主程序签名与描述文件的 application-identifier 或 Team ID 不匹配")
    if udid and profile["target_udid_matched"] is not True:
        raise ValueError("无法确认开发签名覆盖目标 iPhone")
    check_development_seals(signed / exe, image, metadata[INFO], metadata[SEAL])
    check_sealed_libraries(image, metadata[SEAL])
    items = [exe, INFO]
    if update_seal:
        items.append(SEAL)
    if renew_profile:
        items.append(PROFILE)
    files = tuple(sorted(items, key=lambda p: p.split("/")))
    sizes, digests = [], []
    for name in files:
        path = signed / name
        before = _local_stat(path)
        if not path.is_file() or not before.st_size:
            raise ValueError(f"缺少普通文件 {name}")
        with path.open("rb") as src:
            digests.append(hashlib.file_digest(src, "sha256").hexdigest())
        if name in metadata and digests[-1] != hashlib.sha256(metadata[name]).hexdigest():
            raise ValueError(f"预检期间 {name} 已被替换")
        sizes.append(before.st_size)
    current = _local_stat(signed / exe)
    if (initial.st_ino, initial.st_mtime_ns, initial.st_size) != (
        current.st_ino,
        current.st_mtime_ns,
        current.st_size,
    ):
        raise ValueError("预检期间主程序已被替换")
    return CodeUpdate(
        signed,
        expected_id,
        app_id,
        team,
        exe,
        _version(info),
        image["uuid"],
        files,
        tuple(sizes),
        tuple(digests),
        tuple(image.get("keychain_access_groups", ())),
    )


def _installed(plan: CodeUpdate, apps: dict) -> tuple[int, str]:
    item = apps.get(plan.bundle_id)
    if not item or item.get("IsPlaceholder"):
        raise ValueError("目标 App 尚未安装，增量模式不会执行全量安装")
    ents = item.get("Entitlements") or {}
    if (
        item.get("CFBundleIdentifier") != plan.bundle_id
        or item.get("CFBundleExecutable") != plan.executable
        or _version(item) != plan.version
        or item.get("ProfileValidated") is not True
        or ents.get("get-task-allow") is not True
        or ents.get("application-identifier") != plan.application_id
        or ents.get("com.apple.developer.team-identifier") != plan.team
        or (PROFILE in plan.files and tuple(ents.get("keychain-access-groups", ())) != plan.keychain_groups)
    ):
        raise ValueError("机上签名身份、调试权限或版本与目标不符，已停止")
    seq, path = item.get("SequenceNumber"), item.get("Path")
    if type(seq) is not int or not isinstance(path, str) or not path.startswith("/") or not path.endswith(".app"):
        raise ValueError("缺少机上安装序号或路径，无法确认基线")
    _check_name(PurePosixPath(path).name)
    return seq, path


@asynccontextmanager
async def _stage(afc, plan: CodeUpdate, app_name: str):
    """Never enumerate or remove other pending installations."""
    staging = PurePosixPath("/PublicStaging")
    if not await afc.exists(str(staging)):
        await afc.makedirs(str(staging))
    _check_remote(await afc.stat(str(staging)), staging, directory=True)
    private = staging / ("xcross-" + uuid.uuid4().hex)
    root = private / (app_name + "_sparse.ipa")
    if await afc.exists(str(private)):
        raise ValueError("增量安装暂存目录已存在")
    created: list[PurePosixPath] = []
    app = root / "Payload" / app_name
    try:
        directories = [private, root, root / "Payload", app]
        if SEAL in plan.files:
            directories.append(app / "_CodeSignature")
        for directory in directories:
            await afc.makedirs(str(directory))
            created.append(directory)
            _check_remote(await afc.stat(str(directory)), directory, directory=True)
        manifest = "com.apple.deltainstallcommands." + plan.bundle_id
        for name, length, expected in zip(plan.files, plan.sizes, plan.digests, strict=True):
            path = app / name
            src = plan.app / name
            _local_stat(src)
            digest = hashlib.sha1(usedforsecurity=False)  # AFC GET_FILE_HASH.
            actual = hashlib.sha256()
            with src.open("rb") as f:
                handle = await afc.fopen(str(path), "w")
                created.append(path)
                try:
                    while chunk := f.read(4 * 1024 * 1024):
                        actual.update(chunk)
                        digest.update(chunk)
                        await afc.fwrite(handle, chunk)
                finally:
                    await afc.fclose(handle)
            if actual.hexdigest() != expected:
                raise ValueError(f"上传期间文件改变 {name}")
            await _verify_upload(afc, path, length, digest.digest())
        target, data = root / manifest, plan.manifest()
        created.append(target)
        await afc.set_file_contents(str(target), data)
        await _verify_upload(afc, target, len(data), hashlib.sha1(data, usedforsecurity=False).digest())
        yield str(root)
    finally:
        # The installer normally consumes the entire staging directory.
        for path in reversed(created):
            with suppress(Exception):
                await afc.rm_single(str(path), force=True)
        if private in created:
            try:
                leftover = await afc.exists(str(private))
            except Exception:
                leftover = True
            if leftover:
                warnings.warn(f"无法确认增量暂存目录已清空 {private}，请勿因此重复安装", RuntimeWarning, stacklevel=2)


async def _apply(plan: CodeUpdate, service, afc) -> dict[str, Any]:
    async def current():
        apps = await service.get_apps(application_type="User", bundle_identifiers=[plan.bundle_id])
        return _installed(plan, apps)

    initial = await current()
    options = {
        "PackageType": "Developer",
        "CFBundleIdentifier": plan.bundle_id,
        "InstallDeltaTypeKey": "InstallDeltaTypeSparseIPAFiles",
    }
    async with _stage(afc, plan, PurePosixPath(initial[1]).name) as staged:
        if await current() != initial:
            raise ValueError("上传期间机上安装已改变，拒绝增量更新")
        await service.send_package("Install", options, None, staged)
    final = await current()
    # Installation service acknowledgement and live code verification are independent.
    return {
        **plan.report(),
        "install_acknowledged": True,
        "installation_record_changed": final != initial,
        "live_uuid_verified": False,
    }


async def update_code(
    baseline: Path,
    signed: Path,
    expected_id: str,
    udid: str | None,
    *,
    dry_run: bool,
    expected_uuid: str | None = None,
    renew_profile: bool = False,
):
    plan = plan_update(baseline, signed, expected_id, udid, renew_profile=renew_profile)
    if expected_uuid and expected_uuid != plan.image_uuid:
        raise ValueError("开发签名的主程序和本地符号 UUID 不匹配")
    if dry_run:
        return {**plan.report(), "dry_run": True, "sent_bytes": 0}
    if not udid:
        raise ValueError("实机更新需要设备 UDID")
    from pymobiledevice3.services.afc import AfcService
    from pymobiledevice3.services.installation_proxy import InstallationProxyService

    async with lockdown_context(udid, autopair=False) as lc:
        if lc.udid != udid:
            raise ValueError("连接的设备与目标 UDID 不符")
        async with InstallationProxyService(lc) as service, AfcService(lc) as afc:
            return await _apply(plan, service, afc)
