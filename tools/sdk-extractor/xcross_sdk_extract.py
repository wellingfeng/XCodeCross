#!/usr/bin/env python3
"""
XCodeCross SDK Extractor & Windows NTFS Materializer (Zero-Admin, Zero-WSL2)

Supports:
  1. extract-tar : Extract iPhoneOS.sdk / MacOSX.sdk / darwin-compiler-rt tarballs on Windows.
                   Materializes POSIX symlinks using zero-admin NTFS Hardlinks (files)
                   and NTFS Directory Junctions (dirs), with copy fallback.
  2. pull-mac    : Pull SDKs & Apple compiler-rt directly from a local Mac over SSH/SCP,
                   then materialize locally via extract-tar.
  3. extract-xip : Stream-extract ONLY iPhoneOS.sdk + darwin compiler-rt from an official
                   Apple Xcode_*.xip (XAR -> PBZX -> CPIO) without unpacking 40GB to disk.
  4. verify      : Validate an extracted SDK + compiler-rt layout and check for broken links.
"""

from __future__ import annotations

import argparse
import io
import json
import lzma
import os
import plistlib
import posixpath
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable


@dataclass
class SymlinkRecord:
    rel_path: str
    target: str


@dataclass
class MaterializeStats:
    regular_files: int = 0
    hardlinks: int = 0
    junctions: int = 0
    symlink_copies: int = 0
    skipped_win_invalid: int = 0
    unresolved_links: list[tuple[str, str]] = field(default_factory=list)


_WIN_INVALID_CHARS = set('<>:"|?*')


def _has_win_invalid_segment(rel_posix: str) -> bool:
    if os.name != "nt":
        return False
    for seg in rel_posix.replace("\\", "/").split("/"):
        if not seg:
            continue
        if any(ch in _WIN_INVALID_CHARS for ch in seg) or seg.endswith(" ") or seg.endswith("."):
            return True
    return False


_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _safe_join(root: Path, rel_posix: str) -> Path:
    norm = posixpath.normpath("/" + rel_posix.replace("\\", "/")).lstrip("/")
    if not norm or norm == ".":
        return root
    parts = [seg for seg in norm.split("/") if seg and seg != ".."]
    if not parts or ".." in parts or any(":" in seg for seg in parts):
        raise ValueError(f"Path traversal blocked: {rel_posix}")
    return root.joinpath(*parts)


def _win_long_path(p: Path | str) -> str:
    s = str(p)
    if os.name == "nt":
        if s.startswith("\\\\?\\"):
            return s
        s = os.path.normpath(os.path.abspath(s))
        if len(s) >= 240:
            return "\\\\?\\" + s
    return s


def _mkdirs(path: Path) -> None:
    os.makedirs(_win_long_path(path), exist_ok=True)


def _path_exists(path: Path) -> bool:
    return os.path.exists(_win_long_path(path))


def _is_dir(path: Path) -> bool:
    return os.path.isdir(_win_long_path(path))


def _rmtree_reparse_safe(path_str: str) -> None:
    lp = _win_long_path(path_str)
    if not os.path.lexists(lp):
        return
    try:
        st = os.lstat(lp)
    except OSError:
        return
    is_rep = bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)
    if is_rep or not stat.S_ISDIR(st.st_mode):
        try:
            os.rmdir(lp)
            return
        except OSError:
            pass
        try:
            os.unlink(lp)
        except OSError:
            pass
        return
    try:
        with os.scandir(lp) as it:
            names = [e.name for e in it]
    except OSError:
        names = []
    for name in names:
        _rmtree_reparse_safe(os.path.join(lp, name))
    try:
        os.rmdir(lp)
    except OSError:
        pass


def _remove_existing(path: Path) -> None:
    _rmtree_reparse_safe(str(path))


def _is_junction(path: Path | str) -> bool:
    try:
        st = os.lstat(str(path))
    except OSError:
        return False
    if not (getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR):
        return False
    tag = getattr(st, "st_reparse_tag", None)
    return tag == 0xA0000003 if tag is not None else True


def _create_junction_native(link_path: Path, target_dir: Path) -> bool:
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return False

    target_abs = os.path.normpath(os.path.abspath(str(target_dir)))
    if target_abs.startswith("\\\\?\\UNC\\"):
        sub = "\\??\\UNC\\" + target_abs[8:]
    elif target_abs.startswith("\\\\?\\"):
        sub = "\\??\\" + target_abs[4:]
    elif target_abs.startswith("\\\\"):
        sub = "\\??\\UNC\\" + target_abs.lstrip("\\")
    else:
        sub = "\\??\\" + target_abs
    prn = target_abs

    sub_raw = sub.encode("utf-16-le")
    sub_buf = sub_raw + b"\x00\x00"
    prn_raw = prn.encode("utf-16-le")
    prn_buf = prn_raw + b"\x00\x00"
    path_buf = sub_buf + prn_buf
    data_len = 8 + len(path_buf)
    if data_len > 0xFFFF:
        return False
    reparse_buf = (
        struct.pack("<IHH", 0xA0000003, data_len, 0)
        + struct.pack("<HHHH", 0, len(sub_raw), len(sub_buf), len(prn_raw))
        + path_buf
    )

    _mkdirs(link_path.parent)
    lp = _win_long_path(link_path)
    if os.path.lexists(lp):
        return False
    try:
        os.mkdir(lp)
    except FileExistsError:
        pass
    except OSError:
        return False

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    k32.DeviceIoControl.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    h = k32.CreateFileW(
        lp, 0xC0000000, 0x00000007, None, 3,
        0x02000000 | 0x00200000, None,
    )
    if not h or h == wintypes.HANDLE(-1).value:
        try:
            os.rmdir(lp)
        except OSError:
            pass
        return False
    ok = False
    try:
        returned = wintypes.DWORD(0)
        buf_arr = ctypes.create_string_buffer(reparse_buf, len(reparse_buf))
        ok = bool(k32.DeviceIoControl(h, 0x000900A4, buf_arr, len(reparse_buf), None, 0, ctypes.byref(returned), None))
    finally:
        k32.CloseHandle(h)
    if not ok:
        try:
            os.rmdir(lp)
        except OSError:
            pass
        return False
    return _is_junction(link_path)


def _create_junction(link_path: Path, target_dir: Path) -> bool:
    _remove_existing(link_path)
    _mkdirs(link_path.parent)
    if os.name != "nt":
        os.symlink(target_dir, link_path, target_is_directory=True)
        return True
    if _create_junction_native(link_path, target_dir):
        return True
    _remove_existing(link_path)
    # Fallback: cmd /c mklink /J works WITHOUT Administrator privileges on NTFS
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


def _create_file_link_or_copy(link_path: Path, target_file: Path) -> str:
    _remove_existing(link_path)
    _mkdirs(link_path.parent)
    try:
        os.link(_win_long_path(target_file), _win_long_path(link_path))
        return "hardlink"
    except OSError:
        shutil.copy2(_win_long_path(target_file), _win_long_path(link_path))
        return "copy"


def materialize_symlinks(root: Path, symlinks: list[SymlinkRecord], stats: MaterializeStats) -> None:
    """
    Resolve symlink chains iteratively (up to 8 passes so multi-hop links like
    Headers -> Versions/Current/Headers where Current -> A succeed cleanly).
    """
    root_str = str(root)
    sdk_parent = str(root.parent)
    bucket_name = root.name

    def resolve_target(rec: SymlinkRecord, link_path: Path) -> Path | None:
        t = rec.target.replace("/", "\\")
        if posixpath.isabs(rec.target.replace("\\", "/")):
            marker = bucket_name + "\\"
            idx = t.rfind(marker)
            if idx >= 0:
                cand = Path(os.path.normpath(os.path.join(root_str, t[idx + len(marker):])))
            elif t.startswith("\\System\\") or t.startswith("\\usr\\") or t.startswith("\\Developer\\"):
                cand = Path(os.path.normpath(os.path.join(root_str, t.lstrip("\\"))))
            else:
                cand = Path(os.path.normpath(t))
        else:
            cand = Path(os.path.normpath(str(link_path.parent) + "\\" + t))
        s = str(cand)
        if not (s == root_str or s.startswith(root_str + "\\") or s.startswith(sdk_parent + "\\")):
            return None
        return cand

    skipped_cyclic: set[tuple[str, str]] = set()
    pending = list(symlinks)
    for _pass in range(8):
        if not pending:
            break
        next_pending: list[SymlinkRecord] = []
        progressed = False
        for rec in pending:
            link_path = _safe_join(root, rec.rel_path)
            target_path = resolve_target(rec, link_path)
            if target_path is None:
                next_pending.append(rec)
                continue

            link_norm = os.path.normcase(os.path.normpath(str(link_path)))
            tgt_norm = os.path.normcase(os.path.normpath(str(target_path)))
            if tgt_norm == link_norm or link_norm.startswith(tgt_norm + "\\"):
                # Self-referential or parent-pointing link (e.g. Ruby Headers/ruby/ruby -> .)
                # creates infinite directory loops (ruby/ruby/ruby/...) and breaks recursive tools.
                if (rec.rel_path, rec.target) not in skipped_cyclic:
                    skipped_cyclic.add((rec.rel_path, rec.target))
                    print(f"[SDK] Skip cyclic symlink (self/ancestor): {rec.rel_path} -> {rec.target}", flush=True)
                continue

            if not _path_exists(target_path):
                next_pending.append(rec)
                continue

            target_dir_clean = Path(os.path.normpath(str(target_path)))
            if _is_dir(target_path):
                if _create_junction(link_path, target_dir_clean):
                    stats.junctions += 1
                    progressed = True
                elif not tgt_norm.startswith(link_norm + "\\"):
                    shutil.copytree(_win_long_path(target_path), _win_long_path(link_path), dirs_exist_ok=True)
                    stats.symlink_copies += 1
                    progressed = True
            else:
                mode = _create_file_link_or_copy(link_path, target_dir_clean)
                if mode == "hardlink":
                    stats.hardlinks += 1
                else:
                    stats.symlink_copies += 1
                progressed = True

        pending = next_pending
        if not progressed:
            break

    for rec in symlinks:
        link_path = _safe_join(root, rec.rel_path)
        if os.name == "nt" and _is_junction(link_path) and not _path_exists(link_path):
            target_path = resolve_target(rec, link_path)
            if target_path is not None and _path_exists(target_path):
                _create_junction(link_path, Path(os.path.normpath(str(target_path))))

    for rec in pending:
        stats.unresolved_links.append((rec.rel_path, rec.target))


def extract_sdk_tar(archive_path: Path, dest_dir: Path, strip_top_dir: str | None = None) -> tuple[Path, MaterializeStats]:
    _mkdirs(dest_dir)
    stats = MaterializeStats()
    symlinks: list[SymlinkRecord] = []
    hardlinks_tar: list[SymlinkRecord] = []
    detected_top: str | None = None

    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf:
            name = member.name.lstrip("./")
            if not name or name == ".":
                continue
            parts = name.split("/")
            if detected_top is None and parts:
                detected_top = parts[0]

            if strip_top_dir and parts[0] == strip_top_dir:
                rel = "/".join(parts[1:])
                if not rel:
                    continue
            else:
                rel = name

            if _has_win_invalid_segment(rel):
                stats.skipped_win_invalid += 1
                continue

            out_path = _safe_join(dest_dir, rel)
            if member.isdir():
                _mkdirs(out_path)
            elif member.issym():
                symlinks.append(SymlinkRecord(rel_path=rel, target=member.linkname))
            elif member.islnk():
                link_rel = member.linkname.lstrip("./")
                if strip_top_dir and link_rel.startswith(strip_top_dir + "/"):
                    link_rel = link_rel[len(strip_top_dir) + 1 :]
                hardlinks_tar.append(SymlinkRecord(rel_path=rel, target=link_rel))
            elif member.isfile():
                _mkdirs(out_path.parent)
                src = tf.extractfile(member)
                if src is not None:
                    with open(_win_long_path(out_path), "wb") as dst:
                        shutil.copyfileobj(src, dst, length=1024 * 1024)
                    stats.regular_files += 1

    # Materialize tar hardlinks (relative to dest_dir)
    for hl in hardlinks_tar:
        src_p = _safe_join(dest_dir, hl.target)
        dst_p = _safe_join(dest_dir, hl.rel_path)
        if _path_exists(src_p) and os.path.isfile(_win_long_path(src_p)):
            mode = _create_file_link_or_copy(dst_p, src_p)
            if mode == "hardlink":
                stats.hardlinks += 1
            else:
                stats.symlink_copies += 1
        else:
            stats.unresolved_links.append((hl.rel_path, hl.target))

    materialize_symlinks(dest_dir, symlinks, stats)

    sdk_root = dest_dir if strip_top_dir else (dest_dir / detected_top if detected_top else dest_dir)
    return sdk_root, stats


def sync_compiler_rt_to_llvm(rt_dir: Path, llvm_root: Path) -> list[str]:
    """Hardlink/copy Apple darwin libclang_rt.*.a into LLVM's <resource-dir>/lib/darwin/."""
    synced: list[str] = []
    clang_lib_base = llvm_root / "lib" / "clang"
    if not clang_lib_base.exists():
        return synced
    for ver_dir in clang_lib_base.iterdir():
        if not ver_dir.is_dir():
            continue
        darwin_dir = ver_dir / "lib" / "darwin"
        darwin_dir.mkdir(parents=True, exist_ok=True)
        for lib in rt_dir.glob("libclang_rt.*.a"):
            dst = darwin_dir / lib.name
            _create_file_link_or_copy(dst, lib)
            synced.append(str(dst))
    return synced


def write_sdk_manifest(sdk_root: Path, stats: MaterializeStats, rt_dir: Path | None) -> Path:
    settings_path = sdk_root / "SDKSettings.json"
    sdk_meta: dict = {}
    if settings_path.exists():
        sdk_meta = json.loads(settings_path.read_text(encoding="utf-8"))
    manifest = {
        "sdk_root": str(sdk_root.resolve()),
        "canonical_name": sdk_meta.get("CanonicalName", ""),
        "display_name": sdk_meta.get("DisplayName", ""),
        "version": sdk_meta.get("Version", ""),
        "default_deployment_target": sdk_meta.get("DefaultDeploymentTarget", ""),
        "darwin_rt_dir": str(rt_dir.resolve()) if rt_dir else "",
        "stats": {
            "regular_files": stats.regular_files,
            "hardlinks": stats.hardlinks,
            "junctions": stats.junctions,
            "symlink_copies": stats.symlink_copies,
            "skipped_win_invalid": stats.skipped_win_invalid,
            "unresolved_links": len(stats.unresolved_links),
        },
    }
    manifest_path = sdk_root / ".xcross-sdk-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest_path


def _parse_xcode_meta_from_plists(
    xcode_info: dict[str, Any] | None = None,
    xcode_ver: dict[str, Any] | None = None,
) -> dict[str, str]:
    xi = xcode_info or {}
    xv = xcode_ver or {}
    short_ver = str(xi.get("CFBundleShortVersionString") or xv.get("CFBundleShortVersionString") or "")
    build = str(xv.get("ProductBuildVersion") or xi.get("DTXcodeBuild") or "")
    dt_xcode = str(xi.get("DTXcode") or "")
    if not dt_xcode and short_ver:
        parts = short_ver.split(".")
        maj = parts[0] if len(parts) > 0 else "0"
        min_v = parts[1] if len(parts) > 1 else "0"
        patch = parts[2] if len(parts) > 2 else "0"
        dt_xcode = f"{int(maj):02d}{int(min_v)}{int(patch)}"
    dt_xcode_build = str(xi.get("DTXcodeBuild") or build)
    return {
        "xcode_version": short_ver,
        "xcode_build": build,
        "dt_xcode": dt_xcode,
        "dt_xcode_build": dt_xcode_build,
    }


def _inspect_sdk_entry(platform_key: str, sdk_dir: Path, rt_lib: str, build_ver: str = "", plat_build: str = "") -> dict[str, Any]:
    meta: dict[str, Any] = {}
    sp = sdk_dir / "SDKSettings.json"
    if sp.exists():
        try:
            meta = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            pass
    st = (meta.get("SupportedTargets") or {}).get(platform_key, {})
    return {
        "path": sdk_dir.name,
        "canonical_name": str(meta.get("CanonicalName", "")),
        "version": str(meta.get("Version", "")),
        "build_version": build_ver,
        "platform_build": plat_build or build_ver,
        "default_deployment_target": str(meta.get("DefaultDeploymentTarget", "")),
        "min_deployment_target": str(st.get("MinimumDeploymentTarget", "")),
        "archs": list(st.get("Archs", [])),
        "rt_lib": rt_lib,
    }


def write_profile_json(
    profile_dir: Path,
    profile_name: str,
    xcode_meta: dict[str, str],
    platform_builds: dict[str, str] | None = None,
    sdk_rel_paths: dict[str, str] | None = None,
    darwin_rt_rel: str = "darwin-rt",
) -> Path:
    profile_dir.mkdir(parents=True, exist_ok=True)
    pbuilds = platform_builds or {}
    rel_map = sdk_rel_paths or {
        "iphoneos": "iPhoneOS.sdk",
        "iphonesimulator": "iPhoneSimulator.sdk",
        "macosx": "MacOSX.sdk",
    }
    rt_map = {
        "iphoneos": "libclang_rt.ios.a",
        "iphonesimulator": "libclang_rt.iossim.a",
        "macosx": "libclang_rt.osx.a",
    }
    sdks_section: dict[str, Any] = {}
    for pkey, rel in rel_map.items():
        sdk_path = (profile_dir / rel).resolve() if not Path(rel).is_absolute() else Path(rel)
        if sdk_path.exists():
            entry = _inspect_sdk_entry(
                pkey,
                sdk_path,
                rt_map[pkey],
                build_ver=pbuilds.get(pkey, ""),
                plat_build=pbuilds.get(pkey, ""),
            )
            entry["path"] = rel
            sdks_section[pkey] = entry

    profile_doc = {
        "schema_version": 1,
        "name": profile_name,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "xcode_version": xcode_meta.get("xcode_version", ""),
        "xcode_build": xcode_meta.get("xcode_build", ""),
        "dt_xcode": xcode_meta.get("dt_xcode", ""),
        "dt_xcode_build": xcode_meta.get("dt_xcode_build", ""),
        "darwin_rt_dir": darwin_rt_rel,
        "sdks": sdks_section,
    }
    out = profile_dir / "profile.json"
    out.write_text(json.dumps(profile_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out


def fetch_mac_xcode_metadata(host: str, xcode_path: str) -> tuple[dict[str, str], dict[str, str]]:
    """Query Xcode.app Info.plist/version.plist and platform version.plist over SSH."""
    remote_script = """import json, pathlib, plistlib, sys
xp = pathlib.Path(sys.argv[1])
def rd(p):
    return plistlib.loads(p.read_bytes()) if p.exists() else {}
xi = rd(xp / 'Contents/Info.plist')
xv = rd(xp / 'Contents/version.plist')
pb = {}
m = {'iphoneos': 'iPhoneOS', 'iphonesimulator': 'iPhoneSimulator', 'macosx': 'MacOSX'}
for k, n in m.items():
    vp = rd(xp / f'Contents/Developer/Platforms/{n}.platform/version.plist')
    sv = rd(xp / f'Contents/Developer/Platforms/{n}.platform/Developer/SDKs/{n}.sdk/System/Library/CoreServices/SystemVersion.plist')
    pb[k] = str(vp.get('ProductBuildVersion') or sv.get('ProductBuildVersion') or '')
out = {
    'xi': {k: str(xi.get(k, '')) for k in ('CFBundleShortVersionString', 'DTXcode', 'DTXcodeBuild')},
    'xv': {k: str(xv.get(k, '')) for k in ('CFBundleShortVersionString', 'ProductBuildVersion')},
    'pb': pb,
}
print(json.dumps(out))
"""
    res = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", host, f"python3 - {shlex.quote(xcode_path)}"],
        input=remote_script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    payload = json.loads(res.stdout.strip().splitlines()[-1])
    return _parse_xcode_meta_from_plists(payload.get("xi"), payload.get("xv")), payload.get("pb", {})


# ---------------------------------------------------------------------------
# Streaming Xcode.xip extractor (XAR -> PBZX -> CPIO ODC/NEWC)
# Pure Python stdlib: extracts ONLY iPhoneOS.sdk & libclang_rt.*.a without
# unpacking the entire 35-40GB Xcode bundle.
# ---------------------------------------------------------------------------

class PbzxStream(io.RawIOBase):
    """Streaming reader over Apple's PBZX container (chunks of raw or XZ data)."""

    def __init__(self, f: io.BufferedReader, offset: int, length: int) -> None:
        self._f = f
        self._f.seek(offset)
        self._end = offset + length
        magic = self._f.read(4)
        if magic != b"pbzx":
            raise ValueError(f"Not a pbzx stream (magic={magic!r})")
        self._flags = struct.unpack(">Q", self._f.read(8))[0]
        self._buf = bytearray()
        self._eof = False

    def readable(self) -> bool:
        return True

    def _fill_chunk(self) -> bool:
        if self._eof or self._f.tell() >= self._end:
            self._eof = True
            return False
        hdr = self._f.read(16)
        if len(hdr) < 16:
            self._eof = True
            return False
        uncomp_size, comp_size = struct.unpack(">QQ", hdr)
        raw = self._f.read(comp_size)
        if len(raw) < comp_size:
            raise EOFError("Truncated pbzx chunk")
        if raw.startswith(b"\xfd7zXZ\x00"):
            data = lzma.decompress(raw)
        else:
            data = raw
        if len(data) != uncomp_size:
            # Some trailing chunks report max block size; accept actual decompressed bytes
            pass
        self._buf.extend(data)
        return True

    def readinto(self, b: bytearray | memoryview) -> int:
        need = len(b)
        while len(self._buf) < need and not self._eof:
            if not self._fill_chunk():
                break
        n = min(need, len(self._buf))
        if n == 0:
            return 0
        b[:n] = self._buf[:n]
        del self._buf[:n]
        return n


def _locate_xar_content(xip_path: Path) -> tuple[int, int]:
    """Parse XAR header + zlib-compressed XML TOC to locate 'Content' pbzx offset & length."""
    with open(xip_path, "rb") as f:
        hdr = f.read(28)
        magic, hdr_size, version, toc_comp_len, toc_uncomp_len, cksum_alg = struct.unpack(">4sHHQQI", hdr)
        if magic != b"xar!":
            raise ValueError(f"Not a valid XAR/XIP archive: {xip_path}")
        f.seek(hdr_size)
        toc_xml = zlib.decompress(f.read(toc_comp_len))
        heap_offset = hdr_size + toc_comp_len
        root = ET.fromstring(toc_xml)
        for file_el in root.findall(".//toc/file"):
            name_el = file_el.find("name")
            if name_el is not None and name_el.text == "Content":
                data_el = file_el.find("data")
                if data_el is None:
                    raise ValueError("XIP Content entry missing <data>")
                offset = int(data_el.findtext("offset", "0"))
                length = int(data_el.findtext("length", "0"))
                return heap_offset + offset, length
    raise ValueError("Could not find 'Content' payload inside XIP archive")


def _read_exact(stream: io.BufferedReader, n: int) -> bytes:
    chunks = []
    rem = n
    while rem > 0:
        d = stream.read(rem)
        if not d:
            raise EOFError("Unexpected EOF in CPIO stream")
        chunks.append(d)
        rem -= len(d)
    return b"".join(chunks)


def _skip_exact(stream: io.BufferedReader, n: int) -> None:
    rem = n
    while rem > 0:
        d = stream.read(min(rem, 1024 * 1024))
        if not d:
            raise EOFError("Unexpected EOF while skipping CPIO payload")
        rem -= len(d)


def extract_xip_filtered(
    xip_path: Path,
    out_sdks_dir: Path,
    platforms: set[str],
    llvm_root: Path | None = None,
) -> dict:
    """
    Stream-extract selected Apple SDKs + darwin compiler-rt from Xcode.xip.
    Apple Xcode XIP uses POSIX ODC CPIO ('070707') inside PBZX inside XAR.
    """
    content_off, content_len = _locate_xar_content(xip_path)
    sdk_prefixes: dict[str, str] = {}
    if "ios" in platforms:
        sdk_prefixes["iPhoneOS.sdk"] = "Xcode.app/Contents/Developer/Platforms/iPhoneOS.platform/Developer/SDKs/iPhoneOS.sdk/"
    if "macos" in platforms:
        sdk_prefixes["MacOSX.sdk"] = "Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk/"
    if "iossim" in platforms:
        sdk_prefixes["iPhoneSimulator.sdk"] = "Xcode.app/Contents/Developer/Platforms/iPhoneSimulator.platform/Developer/SDKs/iPhoneSimulator.sdk/"

    rt_marker = "Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/lib/clang/"
    meta_targets = {
        "Xcode.app/Contents/Info.plist": "xcode_info",
        "Xcode.app/Contents/version.plist": "xcode_version",
        "Xcode.app/Contents/Developer/Platforms/iPhoneOS.platform/version.plist": "pb_iphoneos",
        "Xcode.app/Contents/Developer/Platforms/iPhoneSimulator.platform/version.plist": "pb_iphonesimulator",
        "Xcode.app/Contents/Developer/Platforms/MacOSX.platform/version.plist": "pb_macosx",
    }
    captured_plists: dict[str, dict[str, Any]] = {}

    symlinks_by_bucket: dict[str, list[SymlinkRecord]] = {k: [] for k in sdk_prefixes}
    stats_by_bucket: dict[str, MaterializeStats] = {k: MaterializeStats() for k in sdk_prefixes}
    rt_dir = out_sdks_dir / "darwin-rt"
    rt_dir.mkdir(parents=True, exist_ok=True)
    rt_extracted: list[str] = []

    with open(xip_path, "rb") as raw_f:
        pbzx = PbzxStream(raw_f, content_off, content_len)
        stream = io.BufferedReader(pbzx, buffer_size=1024 * 1024)
        entries_seen = 0
        while True:
            magic = _read_exact(stream, 6)
            if magic == b"070707":
                # POSIX portable ASCII CPIO (odc): 76 bytes header total
                rest = _read_exact(stream, 70)
                mode = int(rest[12:18], 8)
                namesize = int(rest[53:59], 8)
                filesize = int(rest[59:70], 8)
                name_bytes = _read_exact(stream, namesize)
                name = name_bytes.rstrip(b"\x00").decode("utf-8", errors="surrogateescape").lstrip("./")
                pad_after_name = 0
                pad_after_data = 0
            elif magic in (b"070701", b"070702"):
                # SVR4 newc CPIO: 110 bytes header total
                rest = _read_exact(stream, 104)
                mode = int(rest[8:16], 16)
                filesize = int(rest[48:56], 16)
                namesize = int(rest[88:96], 16)
                name_bytes = _read_exact(stream, namesize)
                name = name_bytes.rstrip(b"\x00").decode("utf-8", errors="surrogateescape").lstrip("./")
                pad_after_name = (4 - ((110 + namesize) % 4)) % 4
                if pad_after_name:
                    _read_exact(stream, pad_after_name)
                pad_after_data = (4 - (filesize % 4)) % 4
            else:
                raise ValueError(f"Unsupported CPIO header magic: {magic!r} at entry {entries_seen}")

            if name == "TRAILER!!!":
                break
            entries_seen += 1
            if entries_seen % 50000 == 0:
                print(f"  [xip] scanned {entries_seen} entries...", flush=True)

            ftype = stat.S_IFMT(mode)
            matched_bucket: str | None = None
            rel_in_bucket: str = ""
            is_rt = False

            for bucket, pref in sdk_prefixes.items():
                if name.startswith(pref):
                    matched_bucket = bucket
                    rel_in_bucket = name[len(pref) :]
                    break
            if matched_bucket is None and name.startswith(rt_marker) and "/lib/darwin/libclang_rt." in name and name.endswith(".a"):
                is_rt = True

            if matched_bucket is not None and rel_in_bucket:
                if _has_win_invalid_segment(rel_in_bucket):
                    stats_by_bucket[matched_bucket].skipped_win_invalid += 1
                    if filesize:
                        _skip_exact(stream, filesize)
                    if pad_after_data:
                        _skip_exact(stream, pad_after_data)
                    continue
                bucket_root = out_sdks_dir / matched_bucket
                out_path = _safe_join(bucket_root, rel_in_bucket)
                if ftype == stat.S_IFDIR:
                    out_path.mkdir(parents=True, exist_ok=True)
                    if filesize:
                        _skip_exact(stream, filesize)
                elif ftype == stat.S_IFLNK:
                    target = _read_exact(stream, filesize).decode("utf-8", errors="surrogateescape")
                    symlinks_by_bucket[matched_bucket].append(SymlinkRecord(rel_path=rel_in_bucket, target=target))
                elif ftype == stat.S_IFREG:
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(_win_long_path(out_path), "wb") as dst:
                        rem = filesize
                        while rem > 0:
                            chunk = stream.read(min(rem, 1024 * 1024))
                            if not chunk:
                                raise EOFError("Truncated CPIO file")
                            dst.write(chunk)
                            rem -= len(chunk)
                    stats_by_bucket[matched_bucket].regular_files += 1
                else:
                    if filesize:
                        _skip_exact(stream, filesize)
            elif is_rt and ftype == stat.S_IFREG:
                rt_name = posixpath.basename(name)
                dst_path = rt_dir / rt_name
                with open(_win_long_path(dst_path), "wb") as dst:
                    rem = filesize
                    while rem > 0:
                        chunk = stream.read(min(rem, 1024 * 1024))
                        if not chunk:
                            raise EOFError("Truncated CPIO rt file")
                        dst.write(chunk)
                        rem -= len(chunk)
                rt_extracted.append(rt_name)
            elif name in meta_targets and ftype == stat.S_IFREG:
                raw_pl = _read_exact(stream, filesize)
                try:
                    captured_plists[meta_targets[name]] = plistlib.loads(raw_pl)
                except Exception:
                    pass
            else:
                if filesize:
                    _skip_exact(stream, filesize)

            if pad_after_data:
                _skip_exact(stream, pad_after_data)

    summary = {"entries_scanned": entries_seen, "sdks": {}, "compiler_rt": sorted(set(rt_extracted))}
    for bucket, links in symlinks_by_bucket.items():
        bucket_root = out_sdks_dir / bucket
        if bucket_root.exists():
            materialize_symlinks(bucket_root, links, stats_by_bucket[bucket])
            write_sdk_manifest(bucket_root, stats_by_bucket[bucket], rt_dir)
            summary["sdks"][bucket] = {
                "path": str(bucket_root),
                "files": stats_by_bucket[bucket].regular_files,
                "hardlinks": stats_by_bucket[bucket].hardlinks,
                "junctions": stats_by_bucket[bucket].junctions,
                "unresolved": len(stats_by_bucket[bucket].unresolved_links),
            }
    if llvm_root and rt_dir.exists():
        summary["llvm_rt_synced"] = sync_compiler_rt_to_llvm(rt_dir, llvm_root)
    xcode_meta = _parse_xcode_meta_from_plists(
        captured_plists.get("xcode_info"),
        captured_plists.get("xcode_version"),
    )
    pbuilds = {
        "iphoneos": str((captured_plists.get("pb_iphoneos") or {}).get("ProductBuildVersion", "")),
        "iphonesimulator": str((captured_plists.get("pb_iphonesimulator") or {}).get("ProductBuildVersion", "")),
        "macosx": str((captured_plists.get("pb_macosx") or {}).get("ProductBuildVersion", "")),
    }
    pname = out_sdks_dir.name
    if xcode_meta.get("xcode_version") and not pname.startswith("xcode-"):
        pname = f"xcode-{xcode_meta['xcode_version']}"
    prof_path = write_profile_json(out_sdks_dir, pname, xcode_meta, pbuilds)
    summary["profile_json"] = str(prof_path)
    return summary


def verify_sdk(sdk_root: Path, rt_dir: Path | None) -> int:
    ok = True
    print(f"Verifying SDK: {sdk_root}")
    settings_path = sdk_root / "SDKSettings.json"
    if not settings_path.exists():
        print("  [FAIL] Missing SDKSettings.json")
        return 1
    meta = json.loads(settings_path.read_text(encoding="utf-8"))
    cname = meta.get("CanonicalName", "")
    ver = meta.get("Version", "")
    print(f"  [OK] CanonicalName={cname} Version={ver}")

    checks = [
        sdk_root / "usr" / "include" / "c++" / "v1" / "vector",
        sdk_root / "usr" / "lib" / "libSystem.tbd",
        sdk_root / "usr" / "lib" / "libc++.tbd",
        sdk_root / "usr" / "lib" / "libobjc.tbd",
        sdk_root / "System" / "Library" / "Frameworks" / "Foundation.framework" / "Foundation.tbd",
        sdk_root / "System" / "Library" / "Frameworks" / "Metal.framework" / "Metal.tbd",
    ]
    if "iphoneos" in cname or "iphonesimulator" in cname:
        checks.append(sdk_root / "System" / "Library" / "Frameworks" / "UIKit.framework" / "UIKit.tbd")
    elif "macosx" in cname:
        checks.append(sdk_root / "System" / "Library" / "Frameworks" / "AppKit.framework" / "AppKit.tbd")

    for c in checks:
        if c.exists():
            print(f"  [OK] {c.relative_to(sdk_root)}")
        else:
            print(f"  [FAIL] Missing {c.relative_to(sdk_root)}")
            ok = False

    if rt_dir:
        if "iphonesimulator" in cname:
            expected_rt = "libclang_rt.iossim.a"
        elif "iphoneos" in cname:
            expected_rt = "libclang_rt.ios.a"
        else:
            expected_rt = "libclang_rt.osx.a"
        rt_file = rt_dir / expected_rt
        if rt_file.exists():
            print(f"  [OK] compiler-rt: {rt_file} ({rt_file.stat().st_size} bytes)")
        else:
            print(f"  [FAIL] Missing compiler-rt: {rt_file}")
            ok = False

    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="XCodeCross SDK Extractor (Windows Zero-Admin)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_tar = sub.add_parser("extract-tar", help="Extract SDK tar.gz/tar.xz and materialize NTFS links")
    p_tar.add_argument("--archive", required=True, type=Path)
    p_tar.add_argument("--dest", required=True, type=Path)
    p_tar.add_argument("--strip-top", default=None, help="Strip top-level archive folder name")
    p_tar.add_argument("--rt-archive", type=Path, default=None, help="Optional darwin-compiler-rt tar.gz")
    p_tar.add_argument("--rt-dest", type=Path, default=None, help="Destination dir for darwin compiler-rt")
    p_tar.add_argument("--llvm-root", type=Path, default=None, help="Sync compiler-rt into LLVM resource dir")

    p_xip = sub.add_parser("extract-xip", help="Stream-extract SDKs + compiler-rt + profile.json from Xcode.xip")
    p_xip.add_argument("--xip", required=True, type=Path)
    p_xip.add_argument("--dest", required=True, type=Path)
    p_xip.add_argument("--platforms", default="ios,iossim,macos", help="Comma-separated: ios,macos,iossim")
    p_xip.add_argument("--llvm-root", type=Path, default=None, help="(Legacy) only used with --sync-llvm-rt")
    p_xip.add_argument("--sync-llvm-rt", action="store_true", help="Legacy opt-in: also copy darwin-rt into LLVM dir")
    p_xip.add_argument("--activate", action="store_true", help="Set as active profile in profiles/active.json")

    p_pull = sub.add_parser("pull-mac", help="Pull SDKs, compiler-rt & Xcode metadata into a versioned profile")
    p_pull.add_argument("--host", default="macmini")
    p_pull.add_argument("--xcode-path", default="/Applications/Xcode.app", help="Xcode.app path on Mac")
    p_pull.add_argument("--remote-tmp", default="~/Desktop/XCodeCross/tmp/sdk_pull", help="Remote staging dir on Mac")
    p_pull.add_argument("--dest", type=Path, default=None, help="Destination dir (default: profiles/xcode-<ver>)")
    p_pull.add_argument("--profile-name", default=None, help="Explicit profile name (default: xcode-<ver>)")
    p_pull.add_argument("--platforms", default="ios,iossim,macos")
    p_pull.add_argument("--llvm-root", type=Path, default=None, help="(Legacy) only used with --sync-llvm-rt")
    p_pull.add_argument("--sync-llvm-rt", action="store_true", help="Legacy opt-in: also copy darwin-rt into LLVM dir")
    p_pull.add_argument("--activate", action="store_true", default=True, help="Set as active profile in profiles/active.json")

    p_cp = sub.add_parser("create-profile", help="Create a versioned Xcode profile from existing local SDKs (zero copy via NTFS junction/hardlink)")
    p_cp.add_argument("--name", default=None, help="Profile name (default: xcode-<ver>)")
    p_cp.add_argument("--sdks-dir", type=Path, default=None, help="Source SDKs dir (default: <root>/sdks)")
    p_cp.add_argument("--profiles-dir", type=Path, default=None, help="Profiles root dir (default: <root>/profiles)")
    p_cp.add_argument("--host", default=None, help="Optional Mac SSH host to read authoritative Xcode Info.plist/version.plist")
    p_cp.add_argument("--xcode-path", default="/Applications/Xcode.app")
    p_cp.add_argument("--xcode-version", default="")
    p_cp.add_argument("--xcode-build", default="")
    p_cp.add_argument("--dt-xcode", default="")
    p_cp.add_argument("--dt-xcode-build", default="")
    p_cp.add_argument("--activate", action="store_true", default=True)

    sub.add_parser("list-profiles", help="List available versioned Xcode profiles")

    p_use = sub.add_parser("use-profile", help="Switch active Xcode profile (zero code change)")
    p_use.add_argument("--name", required=True, help="Profile directory name under profiles/")

    p_ver = sub.add_parser("verify", help="Verify extracted SDK and compiler-rt")
    p_ver.add_argument("--sdk", required=True, type=Path)
    p_ver.add_argument("--rt-dir", type=Path, default=None)

    args = parser.parse_args()
    repo_root = Path(__file__).resolve().parents[2]

    if args.cmd == "extract-tar":
        sdk_root, stats = extract_sdk_tar(args.archive, args.dest, args.strip_top)
        rt_dir = args.rt_dest
        if args.rt_archive:
            rt_dir = rt_dir or (args.dest.parent / "darwin-rt")
            rt_dir.mkdir(parents=True, exist_ok=True)
            with tarfile.open(args.rt_archive, "r:*") as tf:
                for m in tf:
                    if m.isfile() and m.name.endswith(".a"):
                        src = tf.extractfile(m)
                        if src:
                            out = rt_dir / Path(m.name).name
                            out.write_bytes(src.read())
        manifest_path = write_sdk_manifest(sdk_root, stats, rt_dir)
        print(
            f"[OK] Extracted {sdk_root}: files={stats.regular_files}, "
            f"hardlinks={stats.hardlinks}, junctions={stats.junctions}, "
            f"copies={stats.symlink_copies}, skipped_win_invalid={stats.skipped_win_invalid}, "
            f"unresolved={len(stats.unresolved_links)}"
        )
        if stats.unresolved_links:
            print("[WARN] Unresolved symlinks:")
            for a, b in stats.unresolved_links[:20]:
                print(f"  {a} -> {b}")
        if args.llvm_root and rt_dir and rt_dir.exists():
            synced = sync_compiler_rt_to_llvm(rt_dir, args.llvm_root)
            print(f"[OK] Synced {len(synced)} compiler-rt archive(s) into {args.llvm_root}")
        print(f"[OK] Manifest written: {manifest_path}")
        return verify_sdk(sdk_root, rt_dir)

    if args.cmd == "extract-xip":
        plats = {p.strip().lower() for p in args.platforms.split(",") if p.strip()}
        llvm_sync = args.llvm_root if args.sync_llvm_rt else None
        summary = extract_xip_filtered(args.xip, args.dest, plats, llvm_sync)
        if args.activate and (args.dest / "profile.json").exists():
            profiles_dir = repo_root / "profiles"
            profiles_dir.mkdir(parents=True, exist_ok=True)
            pname = json.loads((args.dest / "profile.json").read_text(encoding="utf-8")).get("name", args.dest.name)
            (profiles_dir / "active.json").write_text(json.dumps({"active": pname}, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "create-profile":
        sdks_dir = (args.sdks_dir or (repo_root / "sdks")).resolve()
        profiles_dir = (args.profiles_dir or (repo_root / "profiles")).resolve()
        profiles_dir.mkdir(parents=True, exist_ok=True)
        xcode_meta = {
            "xcode_version": args.xcode_version,
            "xcode_build": args.xcode_build,
            "dt_xcode": args.dt_xcode,
            "dt_xcode_build": args.dt_xcode_build,
        }
        pbuilds: dict[str, str] = {}
        if args.host:
            fetched_meta, fetched_pb = fetch_mac_xcode_metadata(args.host, args.xcode_path)
            for k, v in fetched_meta.items():
                if not xcode_meta.get(k) and v:
                    xcode_meta[k] = v
            pbuilds.update(fetched_pb)
        if not xcode_meta["xcode_version"]:
            for sname in ("iPhoneOS.sdk", "MacOSX.sdk", "iPhoneSimulator.sdk"):
                sp = sdks_dir / sname / "SDKSettings.json"
                if sp.exists():
                    xcode_meta["xcode_version"] = str(json.loads(sp.read_text(encoding="utf-8")).get("Version", "0.0"))
                    break
        pname = args.name or f"xcode-{xcode_meta['xcode_version'] or 'local'}"
        pdir = profiles_dir / pname
        pdir.mkdir(parents=True, exist_ok=True)

        # Link SDKs via zero-admin NTFS Junctions and darwin-rt via hardlinks (zero extra disk cost)
        for sdk_name in ("iPhoneOS.sdk", "iPhoneSimulator.sdk", "MacOSX.sdk"):
            src_sdk = sdks_dir / sdk_name
            dst_sdk = pdir / sdk_name
            if src_sdk.exists() and not dst_sdk.exists():
                if not _create_junction(dst_sdk, src_sdk):
                    shutil.copytree(src_sdk, dst_sdk, dirs_exist_ok=True)
        src_rt = sdks_dir / "darwin-rt"
        dst_rt = pdir / "darwin-rt"
        if src_rt.exists():
            dst_rt.mkdir(parents=True, exist_ok=True)
            for afile in src_rt.glob("libclang_rt.*.a"):
                _create_file_link_or_copy(dst_rt / afile.name, afile)

        prof_path = write_profile_json(pdir, pname, xcode_meta, pbuilds)
        if args.activate:
            (profiles_dir / "active.json").write_text(json.dumps({"active": pname}, indent=2) + "\n", encoding="utf-8")
        print(f"[OK] Created profile '{pname}' -> {prof_path}")
        if args.activate:
            print(f"[OK] Active profile set to '{pname}'")
        return 0

    if args.cmd == "list-profiles":
        profiles_dir = repo_root / "profiles"
        active = ""
        af = profiles_dir / "active.json"
        if af.exists():
            active = json.loads(af.read_text(encoding="utf-8")).get("active", "")
        if not profiles_dir.exists():
            print("No profiles directory found.")
            return 0
        for pjson in sorted(profiles_dir.glob("*/profile.json")):
            d = json.loads(pjson.read_text(encoding="utf-8"))
            mark = "*" if d.get("name") == active else " "
            sdks_str = ",".join(f"{k}:{v.get('version','')}" for k, v in (d.get("sdks") or {}).items())
            print(f" {mark} {d.get('name'):<16} Xcode={d.get('xcode_version')} ({d.get('xcode_build')}) DTXcode={d.get('dt_xcode')} SDKs=[{sdks_str}]")
        return 0

    if args.cmd == "use-profile":
        profiles_dir = repo_root / "profiles"
        pjson = profiles_dir / args.name / "profile.json"
        if not pjson.exists():
            print(f"[FAIL] Profile not found: {pjson}", file=sys.stderr)
            return 1
        (profiles_dir / "active.json").write_text(json.dumps({"active": args.name}, indent=2) + "\n", encoding="utf-8")
        print(f"[OK] Active Xcode profile switched to: {args.name}")
        return 0

    if args.cmd == "pull-mac":
        plats = {p.strip().lower() for p in args.platforms.split(",") if p.strip()}
        xcode_path = args.xcode_path.rstrip("/")
        xcode_meta, pbuilds = fetch_mac_xcode_metadata(args.host, xcode_path)
        pname = args.profile_name or (f"xcode-{xcode_meta['xcode_version']}" if xcode_meta.get("xcode_version") else "xcode-mac")
        dest_dir = (args.dest or (repo_root / "profiles" / pname)).resolve()
        dest_dir.mkdir(parents=True, exist_ok=True)

        remote_tmp = args.remote_tmp
        if remote_tmp.startswith("~/"):
            home = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", args.host, 'printf %s "$HOME"'],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            remote_tmp = home + remote_tmp[1:]
        with tempfile.TemporaryDirectory(prefix="xcross_pull_") as td:
            td_path = Path(td)
            cmds = ["set -e", f'mkdir -p "{remote_tmp}"', f'export DEVELOPER_DIR="{xcode_path}/Contents/Developer"']
            files = ["darwin-compiler-rt.tar.gz"]
            if "ios" in plats:
                cmds.append(f'tar -czf "{remote_tmp}/iPhoneOS.sdk.tar.gz" -C "{xcode_path}/Contents/Developer/Platforms/iPhoneOS.platform/Developer/SDKs" iPhoneOS.sdk')
                files.append("iPhoneOS.sdk.tar.gz")
            if "iossim" in plats or "simulator" in plats:
                cmds.append(f'SDK=$(realpath "{xcode_path}/Contents/Developer/Platforms/iPhoneSimulator.platform/Developer/SDKs/iPhoneSimulator.sdk"); tar -czf "{remote_tmp}/iPhoneSimulator.sdk.tar.gz" -C "$(dirname "$SDK")" "$(basename "$SDK")"')
                files.append("iPhoneSimulator.sdk.tar.gz")
            if "macos" in plats:
                cmds.append(f'tar -czf "{remote_tmp}/MacOSX.sdk.tar.gz" -C "{xcode_path}/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs" MacOSX.sdk')
                files.append("MacOSX.sdk.tar.gz")
            cmds.append('RT_DIR=$(xcrun clang++ -print-resource-dir)/lib/darwin')
            cmds.append(f'tar -czf "{remote_tmp}/darwin-compiler-rt.tar.gz" -C "$RT_DIR" libclang_rt.ios.a libclang_rt.iossim.a libclang_rt.osx.a')
            subprocess.run(["ssh", "-o", "BatchMode=yes", args.host, "\n".join(cmds)], check=True)
            for fname in files:
                subprocess.run(["scp", "-o", "BatchMode=yes", f"{args.host}:{remote_tmp}/{fname}", str(td_path / fname)], check=True)
            subprocess.run(["ssh", "-o", "BatchMode=yes", args.host, f'rm -rf "{remote_tmp}"'], check=True)

            rt_dir = dest_dir / "darwin-rt"
            rt_dir.mkdir(parents=True, exist_ok=True)
            with tarfile.open(td_path / "darwin-compiler-rt.tar.gz", "r:*") as tf:
                for m in tf:
                    if m.isfile():
                        src = tf.extractfile(m)
                        if src:
                            (rt_dir / Path(m.name).name).write_bytes(src.read())
            if args.sync_llvm_rt and args.llvm_root:
                sync_compiler_rt_to_llvm(rt_dir, args.llvm_root)
            rc = 0
            for sdk_tar, sdk_name in [
                ("iPhoneOS.sdk.tar.gz", "iPhoneOS.sdk"),
                ("iPhoneSimulator.sdk.tar.gz", "iPhoneSimulator.sdk"),
                ("MacOSX.sdk.tar.gz", "MacOSX.sdk"),
            ]:
                p = td_path / sdk_tar
                if p.exists():
                    if sdk_name == "iPhoneSimulator.sdk":
                        with tarfile.open(p, "r:*") as tf:
                            top = next((m.name.lstrip("./").split("/")[0] for m in tf if m.name.lstrip("./")), None)
                        sdk_root, stats = extract_sdk_tar(p, dest_dir / sdk_name, strip_top_dir=top)
                    else:
                        sdk_root, stats = extract_sdk_tar(p, dest_dir)
                    write_sdk_manifest(sdk_root, stats, rt_dir)
                    rc |= verify_sdk(sdk_root, rt_dir)
            prof_path = write_profile_json(dest_dir, pname, xcode_meta, pbuilds)
            print(f"[OK] Profile written: {prof_path}")
            if args.activate and dest_dir.parent == (repo_root / "profiles").resolve():
                (repo_root / "profiles" / "active.json").write_text(json.dumps({"active": pname}, indent=2) + "\n", encoding="utf-8")
                print(f"[OK] Active profile set to: {pname}")
            return rc

    if args.cmd == "verify":
        return verify_sdk(args.sdk, args.rt_dir)

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
