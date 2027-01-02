#!/usr/bin/env python3
"""Post-install and uninstall helper bundled inside the XCodeCross NSIS installer."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import ntpath
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

PATH_ENTRIES = (
    ("bin",),
    ("toolchain", "llvm", "bin"),
    ("runtime", "python"),
)


def _norm_entry(value: str) -> str:
    expanded = ntpath.expandvars(value.strip())
    return ntpath.normcase(ntpath.normpath(expanded)).rstrip("\\/")


def merge_path_entries(existing: str, additions: list[str]) -> str:
    parts = [p for p in (existing or "").split(";") if p.strip()]
    seen = {_norm_entry(p) for p in parts}
    for add in additions:
        if not add or not add.strip():
            continue
        key = _norm_entry(add)
        if key not in seen:
            parts.append(add)
            seen.add(key)
    return ";".join(parts)


def remove_path_entries(existing: str, removals: list[str]) -> str:
    remove_keys = {_norm_entry(r) for r in removals if r and r.strip()}
    parts = [p for p in (existing or "").split(";") if p.strip()]
    kept = [p for p in parts if _norm_entry(p) not in remove_keys]
    return ";".join(kept)


def install_path_values(root: Path) -> list[str]:
    return [str(root.joinpath(*rel)) for rel in PATH_ENTRIES]


def broadcast_environment_change() -> None:
    if os.name != "nt":
        return
    import threading

    def _send() -> None:
        try:
            import ctypes

            user32 = ctypes.windll.user32
            user32.SendMessageTimeoutW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_uint,
                ctypes.c_uint,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            user32.SendMessageTimeoutW.restype = ctypes.c_int
            result = ctypes.c_void_p(0)
            user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 3000, ctypes.byref(result))
        except Exception:
            pass

    t = threading.Thread(target=_send, daemon=True)
    t.start()
    t.join(timeout=0.2)


def update_user_path(root: Path, uninstall: bool = False) -> dict:
    import winreg

    values = install_path_values(root)
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            current, reg_type = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            current, reg_type = "", winreg.REG_EXPAND_SZ
        if reg_type not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
            reg_type = winreg.REG_EXPAND_SZ
        updated = remove_path_entries(current, values) if uninstall else merge_path_entries(current, values)
        changed = updated != current
        if changed:
            winreg.SetValueEx(key, "Path", 0, reg_type, updated)
    if changed:
        broadcast_environment_change()
    return {"ok": True, "changed": changed, "uninstall": uninstall}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def verify_payload_file(base_dir: Path, entry: dict) -> Path:
    archive = entry["archive"]
    if Path(archive).name != archive:
        raise RuntimeError(f"Invalid archive name in bundle manifest: {archive}")
    path = base_dir / archive
    if not path.is_file():
        raise RuntimeError(f"Missing SDK archive: {path}")
    size = int(entry.get("size") or 0)
    if size and path.stat().st_size != size:
        raise RuntimeError(f"Archive size mismatch for {archive}: {path.stat().st_size} != {size}")
    digest = sha256_file(path)
    if digest.lower() != str(entry.get("sha256", "")).lower():
        raise RuntimeError(f"Archive SHA256 mismatch for {archive}: {digest}")
    print(f"[SDK] Verified {archive} ({size} bytes)", flush=True)
    return path


def _load_sdk_extractor(root: Path):
    mod_path = root / "tools" / "sdk-extractor" / "xcross_sdk_extract.py"
    if not mod_path.is_file():
        raise RuntimeError(f"Missing SDK extractor module: {mod_path}")
    spec = importlib.util.spec_from_file_location("xcross_sdk_extract", mod_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load SDK extractor: {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(spec.name, None)
        raise
    return mod


def _extract_darwin_rt(archive: Path, rt_dir: Path, xce) -> None:
    xce._remove_existing(rt_dir)
    rt_dir.mkdir(parents=True, exist_ok=True)
    count = 0
    with tarfile.open(archive, "r:*") as tf:
        for member in tf:
            if not member.isfile():
                continue
            name = Path(member.name).name
            if not name.startswith("libclang_rt.") or not name.endswith(".a"):
                continue
            src = tf.extractfile(member)
            if src is None:
                continue
            dst = rt_dir / name
            with dst.open("wb") as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)
            count += 1
    if count < 3:
        raise RuntimeError(f"Expected 3 libclang_rt archives in {archive}, extracted {count}")
    print(f"[SDK] Extracted {count} compiler-rt libraries into {rt_dir}", flush=True)


def materialize_sdks(root: Path, sdk_dir: Path) -> dict:
    root = root.resolve()
    sdk_dir = Path(sdk_dir).resolve()
    bundle_path = sdk_dir / "sdk-bundle.json"
    profile_src = sdk_dir / "profile.json"
    if not bundle_path.is_file() or not profile_src.is_file():
        raise RuntimeError(f"SDK bundle metadata missing in {sdk_dir}")
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    profile_doc = json.loads(profile_src.read_text(encoding="utf-8"))

    xce = _load_sdk_extractor(root)
    rt_archive = verify_payload_file(sdk_dir, bundle["darwin_rt"])
    rt_dir = root / "sdks" / "darwin-rt"
    _extract_darwin_rt(rt_archive, rt_dir, xce)

    verified_entries = []
    for entry in bundle["sdks"]:
        archive = verify_payload_file(sdk_dir, entry)
        sdk_name = entry["sdk_name"]
        if Path(sdk_name).name != sdk_name:
            raise RuntimeError(f"Invalid sdk_name in bundle manifest: {sdk_name}")
        dest = root / "sdks" / sdk_name
        print(f"[SDK] Extracting {entry['archive']} -> {dest} (top={entry['top_dir']})", flush=True)
        xce._remove_existing(dest)
        sdk_root, stats = xce.extract_sdk_tar(archive, dest, strip_top_dir=entry["top_dir"])
        xce.write_sdk_manifest(sdk_root, stats, rt_dir)
        rc = xce.verify_sdk(sdk_root, rt_dir)
        if rc != 0:
            raise RuntimeError(f"SDK verification failed for {sdk_name}")
        print(
            f"[SDK] Materialized {sdk_name}: files={stats.regular_files}, "
            f"junctions={stats.junctions}, hardlinks={stats.hardlinks}, unresolved={len(stats.unresolved_links)}",
            flush=True,
        )
        plat_key = entry.get("platform")
        if plat_key in (profile_doc.get("sdks") or {}):
            profile_doc["sdks"][plat_key]["path"] = sdk_name
        verified_entries.append(entry)

    profile_name = bundle.get("profile_name") or profile_doc.get("name") or "xcode-installed"
    profile_name = "".join(ch for ch in profile_name if ch not in '\\/:*?"<>|').strip() or "xcode-installed"
    profile_doc["name"] = profile_name
    profile_doc["darwin_rt_dir"] = "darwin-rt"

    pdir = root / "profiles" / profile_name
    pdir.mkdir(parents=True, exist_ok=True)
    for entry in verified_entries:
        sdk_name = entry["sdk_name"]
        target = root / "sdks" / sdk_name
        link = pdir / sdk_name
        if not xce._create_junction(link, target):
            xce._remove_existing(link)
            for pkey, pdata in (profile_doc.get("sdks") or {}).items():
                if pdata.get("path") == sdk_name:
                    pdata["path"] = str(target.resolve())
    rt_link = pdir / "darwin-rt"
    if not xce._create_junction(rt_link, rt_dir):
        xce._remove_existing(rt_link)
        rt_link.mkdir(parents=True, exist_ok=True)
        for afile in rt_dir.glob("libclang_rt.*.a"):
            xce._create_file_link_or_copy(rt_link / afile.name, afile)

    (pdir / "profile.json").write_text(json.dumps(profile_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (root / "profiles" / "active.json").write_text(
        json.dumps({"active": profile_name}, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[SDK] Active profile set to {profile_name} -> {pdir}", flush=True)
    return {"ok": True, "profile": profile_name}


def uninstall_cleanup(root: Path) -> dict:
    root = root.resolve()
    path_res = update_user_path(root, uninstall=True)
    skills_script = root / "scripts" / "install_skills.py"
    skills_rc = None
    if skills_script.is_file():
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", str(skills_script), "uninstall", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        skills_rc = proc.returncode
    return {"ok": True, "path": path_res, "skills_rc": skills_rc}


def main() -> int:
    default_root = Path(__file__).resolve().parents[1]
    ap = argparse.ArgumentParser(description="XCodeCross installer post-install helper")
    ap.add_argument("--root", type=Path, default=default_root)
    ap.add_argument("--materialize-sdks", action="store_true")
    ap.add_argument("--sdk-dir", type=Path)
    ap.add_argument("--configure-env", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    args = ap.parse_args()

    try:
        if args.materialize_sdks:
            if not args.sdk_dir:
                raise RuntimeError("--materialize-sdks requires --sdk-dir")
            materialize_sdks(args.root, args.sdk_dir)
        if args.configure_env:
            res = update_user_path(args.root.resolve(), uninstall=False)
            print(f"[ENV] PATH updated (changed={res['changed']})", flush=True)
        if args.uninstall:
            res = uninstall_cleanup(args.root)
            print(f"[UNINSTALL] Cleanup done: {json.dumps(res)}", flush=True)
    except Exception as exc:
        import traceback

        tb = traceback.format_exc()
        print(f"[ERROR] {type(exc).__name__}: {exc}\n{tb}", file=sys.stderr, flush=True)
        try:
            log_path = args.root.resolve() / "install-error.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as fp:
                fp.write(f"[ERROR] {type(exc).__name__}: {exc}\n{tb}\n")
        except Exception:
            pass
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
