#!/usr/bin/env python3
"""Export Apple SDKs and darwin compiler-rt from a macOS Xcode installation into tar.gz archives.

Pure Python 3.9+ stdlib, single-file script so it can be scp'd to a Mac and run directly.
Archives preserve symlinks (no dereference); Windows materializes them as NTFS junctions/hardlinks.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import plistlib
import subprocess
import sys
import tarfile
import time
from pathlib import Path

SDK_SPECS = (
    ("iphoneos", "iPhoneOS", "iPhoneOS.sdk", "libclang_rt.ios.a"),
    ("iphonesimulator", "iPhoneSimulator", "iPhoneSimulator.sdk", "libclang_rt.iossim.a"),
    ("macosx", "MacOSX", "MacOSX.sdk", "libclang_rt.osx.a"),
)
RT_LIBS = ("libclang_rt.ios.a", "libclang_rt.iossim.a", "libclang_rt.osx.a")


def _read_plist(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as fp:
            return plistlib.load(fp)
    except Exception:
        return {}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _tar_filter(ti: tarfile.TarInfo):
    base = os.path.basename(ti.name)
    if base == ".DS_Store" or base.startswith("._"):
        return None
    ti.uid = 0
    ti.gid = 0
    ti.uname = ""
    ti.gname = ""
    return ti


def _build_sdk_tar(real_sdk: Path, top: str, out_path: Path) -> None:
    tmp = out_path.with_suffix(out_path.suffix + ".part")
    if tmp.exists():
        tmp.unlink()
    with tarfile.open(tmp, "w:gz", compresslevel=6, dereference=False, format=tarfile.PAX_FORMAT) as tf:
        tf.add(str(real_sdk), arcname=top, recursive=True, filter=_tar_filter)
    os.replace(tmp, out_path)


def _build_rt_tar(rt_dir: Path, rt_lib_files: list, out_path: Path) -> None:
    tmp = out_path.with_suffix(out_path.suffix + ".part")
    if tmp.exists():
        tmp.unlink()
    with tarfile.open(tmp, "w:gz", compresslevel=6, dereference=False, format=tarfile.PAX_FORMAT) as tf:
        for lib in rt_lib_files:
            tf.add(str(rt_dir / lib), arcname=lib, recursive=False, filter=_tar_filter)
    os.replace(tmp, out_path)


def _sdk_entry(platform_key: str, real_sdk: Path, sdk_name: str, rt_lib: str, pbuild: str) -> dict:
    meta = {}
    sp = real_sdk / "SDKSettings.json"
    if sp.is_file():
        try:
            meta = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    st = (meta.get("SupportedTargets") or {}).get(platform_key, {})
    ver = str(meta.get("Version", ""))
    return {
        "path": sdk_name,
        "canonical_name": str(meta.get("CanonicalName", "") or f"{platform_key}{ver}"),
        "version": ver,
        "build_version": pbuild,
        "platform_build": pbuild,
        "default_deployment_target": str(meta.get("DefaultDeploymentTarget", "")),
        "min_deployment_target": str(st.get("MinimumDeploymentTarget", "")),
        "archs": list(st.get("Archs", [])),
        "rt_lib": rt_lib,
    }


def export_sdks(xcode_path: Path, out_dir: Path, jobs: int = 3) -> dict:
    xcode_path = xcode_path.resolve()
    dev_dir = xcode_path / "Contents" / "Developer"
    if not dev_dir.is_dir():
        raise SystemExit(f"[FAIL] Developer directory not found: {dev_dir}")

    env = dict(os.environ, DEVELOPER_DIR=str(dev_dir))
    out_dir.mkdir(parents=True, exist_ok=True)

    xi = _read_plist(xcode_path / "Contents" / "Info.plist")
    xv = _read_plist(xcode_path / "Contents" / "version.plist")
    xcode_version = str(xi.get("CFBundleShortVersionString") or xv.get("CFBundleShortVersionString") or "")
    xcode_build = str(xv.get("ProductBuildVersion") or xi.get("DTXcodeBuild") or "")
    dt_xcode = str(xi.get("DTXcode") or "")
    if not dt_xcode and xcode_version:
        parts = (xcode_version.split(".") + ["0", "0"])[:3]
        dt_xcode = f"{int(parts[0]):02d}{int(parts[1])}{int(parts[2])}"
    dt_xcode_build = str(xi.get("DTXcodeBuild") or xcode_build)

    pbuilds: dict[str, str] = {}
    sdks_meta: dict[str, dict] = {}
    tar_jobs: list[tuple[Path, str, Path]] = []

    for platform_key, plat_name, sdk_name, rt_lib in SDK_SPECS:
        plat_root = dev_dir / "Platforms" / f"{plat_name}.platform"
        sdk_link = plat_root / "Developer" / "SDKs" / sdk_name
        real_sdk = Path(os.path.realpath(str(sdk_link)))
        if not real_sdk.is_dir():
            raise SystemExit(f"[FAIL] SDK not found: {sdk_link} -> {real_sdk}")
        top = real_sdk.name
        vp = _read_plist(plat_root / "version.plist")
        sv = _read_plist(real_sdk / "System" / "Library" / "CoreServices" / "SystemVersion.plist")
        pbuild = str(vp.get("ProductBuildVersion") or sv.get("ProductBuildVersion") or "")
        pbuilds[platform_key] = pbuild
        sdks_meta[platform_key] = _sdk_entry(platform_key, real_sdk, sdk_name, rt_lib, pbuild)
        tar_jobs.append((real_sdk, top, out_dir / f"{sdk_name}.tar.gz"))
        print(f"[INFO] {platform_key}: {real_sdk} (top={top})", flush=True)

    rt_res = subprocess.run(
        ["xcrun", "--sdk", "iphoneos", "clang", "-print-resource-dir"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    rt_dir = Path(rt_res.stdout.strip()) / "lib" / "darwin"
    for lib in RT_LIBS:
        if not (rt_dir / lib).is_file():
            raise SystemExit(f"[FAIL] Missing compiler-rt archive: {rt_dir / lib}")
    rt_lib_files = sorted(p.name for p in rt_dir.glob("libclang_rt.*.a") if p.is_file())
    print(f"[INFO] darwin compiler-rt dir: {rt_dir}", flush=True)

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futs = [pool.submit(_build_sdk_tar, real, top, dest) for real, top, dest in tar_jobs]
        fut_rt = pool.submit(_build_rt_tar, rt_dir, rt_lib_files, out_dir / "darwin-compiler-rt.tar.gz")
        for f in futs:
            f.result()
        fut_rt.result()
    print(f"[INFO] Archives built in {round(time.time() - t0, 1)}s", flush=True)

    profile_name = f"xcode-{xcode_version}" if xcode_version else "xcode-local"
    profile_doc = {
        "schema_version": 1,
        "name": profile_name,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "xcode_version": xcode_version,
        "xcode_build": xcode_build,
        "dt_xcode": dt_xcode,
        "dt_xcode_build": dt_xcode_build,
        "darwin_rt_dir": "darwin-rt",
        "sdks": sdks_meta,
    }
    (out_dir / "profile.json").write_text(json.dumps(profile_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    rt_archive = out_dir / "darwin-compiler-rt.tar.gz"
    bundle_sdks = []
    for platform_key, _plat_name, sdk_name, _rt_lib in SDK_SPECS:
        archive_name = f"{sdk_name}.tar.gz"
        real_sdk = Path(os.path.realpath(str(dev_dir / "Platforms" / f"{_plat_name}.platform" / "Developer" / "SDKs" / sdk_name)))
        ap = out_dir / archive_name
        bundle_sdks.append(
            {
                "platform": platform_key,
                "sdk_name": sdk_name,
                "top_dir": real_sdk.name,
                "archive": archive_name,
                "sha256": _sha256(ap),
                "size": ap.stat().st_size,
            }
        )

    bundle = {
        "schema_version": 1,
        "profile_name": profile_name,
        "xcode_version": xcode_version,
        "xcode_build": xcode_build,
        "sdks": bundle_sdks,
        "darwin_rt": {
            "archive": rt_archive.name,
            "sha256": _sha256(rt_archive),
            "size": rt_archive.stat().st_size,
        },
    }
    (out_dir / "sdk-bundle.json").write_text(json.dumps(bundle, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"ok": True, "out_dir": str(out_dir), "profile_name": profile_name, "sdks": len(bundle_sdks)}), flush=True)
    return bundle


def main() -> int:
    ap = argparse.ArgumentParser(description="Export Xcode SDKs into portable tar.gz archives")
    ap.add_argument("--xcode-path", default="/Applications/Xcode.app")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--jobs", type=int, default=3)
    args = ap.parse_args()
    export_sdks(Path(args.xcode_path), Path(args.out_dir), args.jobs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
