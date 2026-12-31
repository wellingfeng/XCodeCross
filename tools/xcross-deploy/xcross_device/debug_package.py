"""Prepare targeted LLDB inputs and re-signing packages from an existing IPA."""

from __future__ import annotations

import ntpath
import os
import posixpath
import plistlib
import re
import shutil
import stat
import tempfile
import zipfile
from contextlib import ExitStack
from pathlib import Path, PureWindowsPath
from typing import Any

from .ipa_inspect import (
    inspect_macho_file,
    inspect_macho_stream,
    ipa_root,
    read_metadata,
    validate_executable_name,
)

MH_EXECUTE = 2
MH_DYLIB = 6
MH_DSYM = 10


def device_image(images: list[dict[str, Any]], label: str, kind: int = MH_EXECUTE) -> dict[str, Any]:
    device = [
        image
        for image in images
        if image["arch"] == "arm64" and image["filetype"] == kind and image["platform"] == "iphoneos"
    ]
    if len(device) != 1:
        raise ValueError(f"Expected one arm64 iPhoneOS {'executable' if kind == MH_EXECUTE else 'library'}: {label}")
    if device[0]["encrypted"]:
        raise ValueError(f"Use an unencrypted development build: {label}")
    if kind == MH_EXECUTE and not device[0]["uuid"]:
        raise ValueError(f"Missing LC_UUID: {label}")
    return device[0]


def _symbols(image: dict[str, Any], dsym: Path | None) -> dict[str, Any]:
    uid = image["uuid"]
    if dsym is None:
        return {"uuid": uid, "dwarf": None}
    dsym = dsym.resolve(strict=True)
    if dsym.is_file():
        candidates = [dsym]
    else:
        directory = dsym / "Contents/Resources/DWARF"
        if not directory.is_dir():
            raise ValueError(f"Missing dSYM Contents/Resources/DWARF directory: {dsym}")
        candidates = [p for p in directory.iterdir() if p.is_file() and not p.name.startswith(".")]
    matches = []
    for candidate in candidates:
        for item in inspect_macho_file(candidate):
            if item["arch"] != "arm64" or item["filetype"] != MH_DSYM or item["uuid"] != uid:
                continue
            # dsymutil can return success and a matching UUID after the linker's debug map was stripped.
            if not {"__debug_info", "__debug_line"}.issubset(item["dwarf_sections"]):
                raise ValueError(
                    f"Missing or empty __DWARF __debug_info/__debug_line in {candidate}. "
                    "Rebuild with debug info and generate the dSYM before stripping."
                )
            matches.append(candidate)
    if len(matches) != 1:
        raise ValueError(f"Expected one arm64 MH_DSYM with UUID {uid}, found {len(matches)} in {dsym}")
    return {"uuid": uid, "dwarf": str(matches[0])}


def validate_symbols(binary: Path, dsym: Path | None = None) -> dict[str, Any]:
    """Match a local executable to a dSYM bundle or raw DWARF image by UUID."""
    return _symbols(device_image(inspect_macho_file(binary), str(binary)), dsym)


def _unsafe_component(name: str) -> bool:
    if name in ("", ".", "..") or name.endswith((" ", ".")) or re.search(r'[\x00-\x1f"*:<>?\\|]', name):
        return True
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(name)
    return PureWindowsPath(name).is_reserved()


def _check_paths(archive: zipfile.ZipFile) -> None:
    """Do not forward ambiguous or unsafe extraction paths to an external signer."""
    names: set[str] = set()
    files: set[str] = set()
    for entry in archive.infolist():
        name = entry.filename.removesuffix("/")
        parts = name.split("/")
        kind = stat.S_IFMT(entry.external_attr >> 16)
        if (
            entry.orig_filename != entry.filename
            or any(_unsafe_component(p) for p in parts)
            or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
            or entry.flag_bits & 1
        ):
            raise ValueError(f"Unsafe or unsupported IPA entry: {entry.filename!r}")
        key = name.casefold()
        if key in names:
            raise ValueError(f"Duplicate IPA entry: {entry.filename!r}")
        names.add(key)
        if not entry.is_dir():
            files.add(key)
    for name in files:
        parent = name.rpartition("/")[0]
        while parent:
            if parent in files:
                raise ValueError(f"IPA path is both a file and directory: {parent}")
            parent = parent.rpartition("/")[0]


def _info(archive: zipfile.ZipFile, prefix: str) -> tuple[dict[str, Any], str, bytes]:
    name = prefix + "Info.plist"
    try:
        with archive.open(name) as f:
            raw = read_metadata(f)
    except KeyError as exc:
        raise ValueError(f"Missing {name}") from exc
    info = plistlib.loads(raw)
    if not isinstance(info, dict):
        raise ValueError(f"Expected a property list dictionary in {name}")
    executable = info.get("CFBundleExecutable", "")
    validate_executable_name(executable)
    try:
        archive.getinfo(prefix + executable)
    except KeyError as exc:
        raise ValueError(f"Missing bundle executable: {prefix}{executable}") from exc
    return info, executable, raw


def _archived_image(archive: zipfile.ZipFile, name: str, kind: int = MH_EXECUTE) -> dict[str, Any]:
    try:
        member = archive.getinfo(name)
    except KeyError as exc:
        raise ValueError(f"Missing Mach-O image: {name}") from exc
    with archive.open(member) as stream:
        return device_image(inspect_macho_stream(stream, member.file_size), name, kind)


def read_ipa_main(src: zipfile.ZipFile) -> tuple[str, dict[str, Any], str, bytes]:
    """Validate archive paths and identify the one main app before extraction."""
    _check_paths(src)
    prefix = ipa_root(src)
    info, executable, plist = _info(src, prefix)
    if not isinstance(info.get("CFBundleIdentifier"), str) or not info["CFBundleIdentifier"]:
        raise ValueError("Missing CFBundleIdentifier in source IPA")
    return prefix, info, executable, plist


def clean_install_identity(package: Path) -> tuple[str, str]:
    """Identify a removable target without reading signing data or inflating the executable."""
    if package.is_file() and package.suffix.lower() == ".ipa":
        with zipfile.ZipFile(package) as archive:
            _, info, executable, _ = read_ipa_main(archive)
            if any(re.match(r"Payload/[^/]+\.bundle/", name) for name in archive.namelist()):
                raise ValueError("Ambiguous IPA with a top-level carrier bundle")
    elif package.is_dir() and package.suffix.lower() == ".app":
        with (package / "Info.plist").open("rb") as stream:
            info = plistlib.loads(read_metadata(stream))
        if not isinstance(info, dict):
            raise ValueError("Expected a dictionary in Info.plist")
        executable = info.get("CFBundleExecutable", "")
        validate_executable_name(executable)
        if not (package / executable).is_file():
            raise ValueError("Missing main executable in .app")
    else:
        raise ValueError("Clean install requires an IPA or .app directory")
    return _validated_bundle_id(info.get("CFBundleIdentifier")), executable


def _validated_bundle_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*", value):
        raise ValueError("Invalid bundle ID")
    return value


def extract_debug_files(
    source: Path,
    binary: Path | None = None,
    frameworks: Path | None = None,
    dsym: Path | None = None,
) -> dict[str, Any]:
    """Copy only selected LLDB inputs, leaving resources and signatures in the archive."""
    if binary is None and frameworks is None:
        raise ValueError("Select a binary output file or a frameworks output directory")
    for target in (binary, frameworks):
        if target is not None and (target.exists() or target.is_symlink()):
            raise FileExistsError(f"Refusing to overwrite an existing path: {target}")
    if binary is not None and frameworks is not None:
        exe, libs = binary.resolve(), frameworks.resolve()
        if exe.is_relative_to(libs) or libs.is_relative_to(exe):
            raise ValueError("Binary and framework cache destinations overlap")

    with zipfile.ZipFile(source) as src, ExitStack() as rollback:
        prefix, info, executable, _ = read_ipa_main(src)
        main = prefix + executable
        symbols = _symbols(_archived_image(src, main), dsym if binary is not None else None)

        def copy_member(name: str, path: Path) -> None:
            with src.open(name) as reader, path.open("xb") as writer:
                rollback.callback(path.unlink, missing_ok=True)
                shutil.copyfileobj(reader, writer, 4 * 1024 * 1024)

        if binary is not None:
            binary.parent.mkdir(parents=True, exist_ok=True)
            copy_member(main, binary)

        framework_count = dylib_count = 0
        if frameworks is not None:
            frameworks.mkdir(parents=True)
            rollback.callback(frameworks.rmdir)
            root = prefix + "Frameworks/"
            names = {n.removeprefix(root).partition("/")[0] for n in src.namelist() if n.startswith(root)}
            for name in sorted(names):
                if name.endswith(".framework"):
                    nested = root + name + "/"
                    framework_exe = _info(src, nested)[1]
                    _archived_image(src, nested + framework_exe, MH_DYLIB)
                    directory = frameworks / name
                    directory.mkdir()
                    rollback.callback(directory.rmdir)
                    copy_member(nested + "Info.plist", directory / "Info.plist")
                    copy_member(nested + framework_exe, directory / framework_exe)
                    framework_count += 1
                elif name.endswith(".dylib"):
                    _archived_image(src, root + name, MH_DYLIB)
                    copy_member(root + name, frameworks / name)
                    dylib_count += 1
        rollback.pop_all()

    return {
        **symbols,
        "source": str(source),
        "binary": str(binary) if binary is not None else None,
        "frameworks": str(frameworks) if frameworks is not None else None,
        "framework_count": framework_count,
        "dylib_count": dylib_count,
        "app_name": prefix.split("/")[1],
        "bundle_id": info["CFBundleIdentifier"],
        "version": str(info.get("CFBundleShortVersionString", "")),
        "build": str(info.get("CFBundleVersion", "")),
        "executable": executable,
    }


def _nested_code(archive: zipfile.ZipFile, prefix: str, changing_id: bool) -> tuple[set[str], int]:
    code: set[str] = set()
    frameworks = 0
    for name in archive.namelist():
        if not name.startswith(prefix):
            continue
        if name.endswith((".app/Info.plist", ".appex/Info.plist", ".xpc/Info.plist")) and name != prefix + "Info.plist":
            if changing_id:
                raise ValueError("Changing the bundle ID requires explicit per-extension IDs and profiles")
            nested = name.removesuffix("Info.plist")
            code.add(nested + _info(archive, nested)[1])
        elif name.endswith(".framework/Info.plist"):
            nested = name.removesuffix("Info.plist")
            path = nested + _info(archive, nested)[1]
            code.add(path)
            frameworks += 1
            if nested.startswith(prefix + "Frameworks/"):
                _archived_image(archive, path, MH_DYLIB)
        elif name.endswith(".dylib"):
            code.add(name)
    return code, frameworks


def required_libraries(image: dict[str, Any], code: set[str], prefix: str = "") -> list[str]:
    """Resolve strong app-local imports against an archive or a signed resource manifest."""
    libraries = []
    # For the main executable, @loader_path and @executable_path both refer to the .app.
    markers = ("@executable_path", "@loader_path")
    roots = [p.partition("/")[2] for p in image["rpaths"] if p.partition("/")[0] in markers]
    for dependency in image["dependencies"]:
        marker, _, path = dependency.partition("/")
        if marker == "@rpath":
            candidates = [posixpath.join(root, path) for root in roots or ["Frameworks"]]
        elif marker in markers:
            candidates = [path]
        else:
            continue
        names = [prefix + posixpath.normpath(candidate) for candidate in candidates]
        resolved = next((name for name in names if name in code), None)
        if not resolved:
            # The Swift runtime may also be supplied by /usr/lib/swift on device.
            if marker == "@rpath" and re.fullmatch(r"libswift[^/]*\.dylib", path):
                continue
            raise ValueError(f"Missing required embedded library: {dependency}")
        libraries.append(resolved)
    return libraries


def _check_dependencies(archive: zipfile.ZipFile, image: dict[str, Any], code: set[str], prefix: str) -> None:
    for resolved in required_libraries(image, code, prefix):
        if resolved.endswith(".dylib") or not resolved.startswith(prefix + "Frameworks/"):
            _archived_image(archive, resolved, MH_DYLIB)


def _write(
    src: zipfile.ZipFile,
    path: Path,
    prefix: str,
    executable: str,
    code: set[str],
    plist: bytes,
    binary: Path | None,
) -> None:
    with zipfile.ZipFile(path, "x", allowZip64=True) as dest:
        for item in src.infolist():
            name = item.filename
            if name.startswith(prefix + "_CodeSignature/") or name == prefix + "embedded.mobileprovision":
                continue
            header = zipfile.ZipInfo(name, item.date_time)
            header.create_system = 3
            if item.is_dir():
                header.external_attr = (0o40755 << 16) | 0x10
                dest.writestr(header, b"")
                continue
            header.compress_type = (
                zipfile.ZIP_STORED if item.compress_type == zipfile.ZIP_STORED else zipfile.ZIP_DEFLATED
            )
            header.external_attr = (0o100755 if name in code or (item.external_attr >> 16) & 0o111 else 0o100644) << 16
            if name == prefix + "Info.plist":
                dest.writestr(header, plist)
                continue
            replacement = binary if name == executable else None
            header.file_size = replacement.stat().st_size if replacement else item.file_size
            with replacement.open("rb") if replacement else src.open(item) as reader:
                with dest.open(header, "w") as writer:
                    shutil.copyfileobj(reader, writer, 4 * 1024 * 1024)


def stage_ipa(
    source: Path,
    output: Path,
    *,
    binary: Path | None = None,
    dsym: Path | None = None,
    bundle_id: str | None = None,
) -> dict[str, Any]:
    """Produce a new IPA for inside-out signing. No credentials or device needed."""
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Refusing to overwrite an existing path: {output}")
    with zipfile.ZipFile(source) as src:
        prefix, info, executable, plist = read_ipa_main(src)
        changing_id = bundle_id is not None and bundle_id != info["CFBundleIdentifier"]
        if changing_id:
            info["CFBundleIdentifier"] = _validated_bundle_id(bundle_id)
            fmt = plistlib.FMT_BINARY if plist.startswith(b"bplist") else plistlib.FMT_XML
            plist = plistlib.dumps(info, fmt=fmt, sort_keys=False)

        main = prefix + executable
        image = _archived_image(src, main)
        if binary is not None:
            image = device_image(inspect_macho_file(binary), str(binary))
        symbols = _symbols(image, dsym)
        code, count = _nested_code(src, prefix, changing_id)
        _check_dependencies(src, image, code, prefix)
        code.add(main)

        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
            staged = Path(tmp) / "input.ipa"
            _write(src, staged, prefix, main, code, plist, binary)
            with zipfile.ZipFile(staged) as result:
                if _archived_image(result, main)["uuid"] != image["uuid"]:
                    raise ValueError("Staged executable UUID changed while packaging")
                for item in result.infolist():
                    if item.filename not in (main, prefix + "Info.plist"):
                        old = src.getinfo(item.filename)
                        if (item.CRC, item.file_size) != (old.CRC, old.file_size):
                            raise ValueError(f"Resource changed: {item.filename}")
            # Never replace a destination created by another process during staging.
            if os.name == "nt":
                staged.rename(output)
            else:
                os.link(staged, output)

    return {
        **symbols,
        "output": str(output),
        "bundle_id": info["CFBundleIdentifier"],
        "executable": executable,
        "build": str(info.get("CFBundleVersion", "")),
        "framework_count": count,
        "requires_signing": True,
    }
