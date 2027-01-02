#!/usr/bin/env python3
"""Build the XCodeCross Windows NSIS installer from source.

Modes:
  --toolchain-mode download (CI default): download LLVM, Python embeddable, rcodesign and
      plumesign from pinned upstream releases and verify SHA256.
  --toolchain-mode local (offline / local dev): reuse <repo>/toolchain/{llvm,rcodesign,plumesign}
      without downloading; Python embeddable zip is downloaded unless already cached.

SDK payloads are never read from <repo>/sdks (those contain materialized machine-specific
junctions). They must come from export_macos_sdks.py via --sdk-export-dir.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_LLVM_VERSION = "21.1.8"
DEFAULT_LLVM_URL = "https://github.com/llvm/llvm-project/releases/download/llvmorg-21.1.8/LLVM-21.1.8-win64.exe"
DEFAULT_LLVM_SHA256 = "7a5386c26497db1691f320121e5b113364dd0274b98e55f15f4dbc00c0450113"
DEFAULT_PYTHON_URL = "https://www.python.org/ftp/python/3.10.11/python-3.10.11-embed-amd64.zip"
DEFAULT_PYTHON_SHA256 = "608619f8619075629c9c69f361352a0da6ed7e62f83a0e19c63e0ea32eb7629d"
DEFAULT_RCODESIGN_URL = (
    "https://github.com/indygreg/apple-platform-rs/releases/download/"
    "apple-codesign/0.29.0/apple-codesign-0.29.0-x86_64-pc-windows-msvc.zip"
)
DEFAULT_RCODESIGN_SHA256 = "54bb500e2da7a8de02fcae0f331d1cac6e6d7173b4281042ff9c528ba3159aaa"
DEFAULT_PLUME_URL = "https://github.com/claration/impactor/releases/download/v2.7.3/plumesign-windows-x86_64.exe"
DEFAULT_PLUME_SHA256 = "94664749fbbceb9a16bf89583f473dafb9b35c8d058a9d8665dc963b3453c6fc"

MAX_SETUP_BYTES = 2 * 1024 * 1024 * 1024
NSIS_SAFE_LIMIT_BYTES = 1900 * 1024 * 1024

DRIVER_NAMES = (
    "xcross-driver",
    "xcross-cc",
    "xcross-cxx",
    "xcross-ld",
    "xcross-libtool",
    "xcross-ar",
    "xcross-nm",
    "xcross-strip",
    "xcross-objdump",
    "xcross-readobj",
    "xcross-lipo",
)

SOURCE_DIRS = (
    ".agents",
    "adapters",
    "docs",
    "examples",
    "rules",
    "scripts",
    "templates",
    "tools",
    "ue5-patch",
)
SOURCE_FILES = ("README.md", "Register-XCodeCross.bat")

REQUIRED_PATHS = (
    "Register-XCodeCross.bat",
    "scripts/register-xcross-associations.bat",
    "scripts/unregister-xcross-associations.bat",
    "scripts/install_skills.py",
    "bin/xcross.cmd",
    "bin/xcross-ide.cmd",
    "tools/xcross-cli/xcross.py",
    "tools/xcross-cli/xcross_sim_cli.py",
    "tools/xcross_core/profile.py",
    "tools/xcross_core/python_runtime.py",
    "tools/xcross-ide/launch_ide.py",
    "tools/xcross-ide/server.py",
    "tools/xcross-ide/ui/index.html",
    "tools/xcross-ide/assets/xcross-ide.ico",
    "tools/xcross-ide/host/Cargo.toml",
    "tools/xcross-ide/host/Cargo.lock",
    "tools/xcross-driver/Cargo.toml",
    "tools/xcross-driver/Cargo.lock",
    "tools/xcross-device/Cargo.toml",
    "tools/xcross-device/Cargo.lock",
    "tools/sdk-extractor/xcross_sdk_extract.py",
    "tools/xcross-sim-agent/deploy_agent.py",
    ".agents/skills/xcodecross/SKILL.md",
    "rules/apple-flags.json",
)

IGNORED_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".idea",
    ".vscode",
    "node_modules",
    "target",
    ".ultragamestudio",
    "xcuserdata",
    "deriveddata",
    "certs",
    "keys",
    "secrets",
    "signing",
    "xcross-runs",
    "captures",
    "dist",
    "build",
    "stage",
    "staging",
    "out",
    "logs",
    "tmp",
    "temp",
    "logs_tmp_check",
}

IGNORED_FILE_EXTS = {
    ".pyc",
    ".pyo",
    ".pyd.bak",
    ".pdb",
    ".ilk",
    ".exp",
    ".lib",
    ".log",
    ".tmp",
    ".temp",
    ".bak",
    ".orig",
    ".swp",
    ".swp",
    ".swo",
    ".ipa",
    ".dmg",
    ".xip",
    ".7z",
    ".tar",
    ".tgz",
    ".xcuserstate",
}

SECRET_PATTERNS = (
    "*.p12",
    "*.pfx",
    "*.p8",
    "*.pem",
    "*.key",
    "*.mobileprovision",
    "*.provisionprofile",
    ".env",
    ".env.*",
    "!.env.example",
    "id_rsa*",
    "id_ed25519*",
    "*secret*",
    "*password*",
    "*credential*",
    "*notary*.json",
    "*api_key*.json",
    "*api-key*.json",
    "*.local.json",
    "*.local.toml",
    "*.local.yaml",
    "*~",
)


def _is_reparse(path: Path) -> bool:
    st = os.lstat(path)
    attrs = getattr(st, "st_file_attributes", 0)
    return path.is_symlink() or bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def is_secret_name(name: str) -> bool:
    low = name.lower()
    if low == ".env.example":
        return False
    for pat in SECRET_PATTERNS:
        if pat.startswith("!"):
            continue
        if fnmatch.fnmatch(low, pat.lower()):
            return True
    return False


def is_ignored_dir_name(name: str) -> bool:
    low = name.lower()
    if low in IGNORED_DIR_NAMES:
        return True
    if low.endswith(".webview2") or low.endswith(".dSYM".lower()):
        return True
    if is_secret_name(name):
        return True
    return False


def is_ignored_file_name(name: str) -> bool:
    if is_secret_name(name):
        return True
    low = name.lower()
    ext = os.path.splitext(low)[1]
    if ext in IGNORED_FILE_EXTS:
        return True
    if low in ("desktop.ini", ".ds_store", "thumbs.db") or low.startswith("._"):
        return True
    return False


def copy_source_tree(src: Path, dst: Path) -> dict:
    copied = 0
    skipped_links = 0
    for root, dirs, files in os.walk(src, followlinks=False):
        root_p = Path(root)
        kept_dirs = []
        for d in sorted(dirs):
            dp = root_p / d
            if is_ignored_dir_name(d):
                continue
            if _is_reparse(dp):
                skipped_links += 1
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs
        for f in sorted(files):
            if is_ignored_file_name(f):
                continue
            fp = root_p / f
            if _is_reparse(fp):
                skipped_links += 1
                continue
            rel = fp.relative_to(src)
            out = dst / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(fp, out)
            copied += 1
    return {"files": copied, "skipped_links": skipped_links}


def link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def copy_tree_hardlink(src: Path, dst: Path, skip_names: tuple[str, ...] = ()) -> int:
    skip_low = {s.lower() for s in skip_names}
    count = 0
    for root, dirs, files in os.walk(src, followlinks=False):
        root_p = Path(root)
        rel = root_p.relative_to(src)
        kept = []
        for d in sorted(dirs):
            if d.lower() in skip_low:
                continue
            if _is_reparse(root_p / d):
                continue
            kept.append(d)
        dirs[:] = kept
        (dst / rel).mkdir(parents=True, exist_ok=True)
        for f in sorted(files):
            if f.lower() in skip_low:
                continue
            fp = root_p / f
            if _is_reparse(fp):
                continue
            link_or_copy(fp, dst / rel / f)
            count += 1
    return count


def normalize_crlf_bytes(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def normalize_batch_files(root: Path) -> int:
    n = 0
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower() in (".bat", ".cmd"):
            data = p.read_bytes()
            p.write_bytes(normalize_crlf_bytes(data))
            n += 1
    return n


STAGE_REQUIRED_FILES = (
    "Register-XCodeCross.bat",
    "scripts/register-xcross-associations.bat",
    "scripts/unregister-xcross-associations.bat",
    "scripts/install_skills.py",
    "bin/xcross.cmd",
    "bin/xcross-ide.cmd",
    "bin/xcross-shell.cmd",
    "bin/pymobiledevice3.cmd",
    "installer/post_install.py",
    "installer/stop_installed_procs.ps1",
    "runtime/python/python.exe",
    "toolchain/llvm/bin/clang.exe",
    "tools/sdk-extractor/xcross_sdk_extract.py",
    "tools/xcross-ide/launch_ide.py",
    "tools/xcross-ide/server.py",
    "tools/xcross-ide/assets/xcross-ide.ico",
)


def assert_stage_complete(stage: Path) -> None:
    all_required = list(dict.fromkeys((*STAGE_REQUIRED_FILES, *REQUIRED_PATHS)))
    missing = [rel for rel in all_required if not (stage / rel).is_file()]
    if missing:
        raise RuntimeError(
            "Staged payload is incomplete; missing required runtime files:\n  - "
            + "\n  - ".join(missing)
        )


def sanitize_version(raw: str) -> tuple[str, str]:
    text = (raw or "").strip().lstrip("vV") or "0.0.0"
    m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?", text)
    nums = [0, 0, 0, 0]
    if m:
        for i, g in enumerate(m.groups()):
            if g is not None:
                nums[i] = min(int(g), 65535)
    vi = ".".join(str(x) for x in nums)
    display = re.sub(r'[\r\n"]', "", text)
    return display, vi


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def download_verified(url: str, dest: Path, expected_sha256: str = "") -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and expected_sha256:
        if sha256_file(dest).lower() == expected_sha256.lower():
            print(f"[CACHE] Reusing verified download: {dest.name}", flush=True)
            return dest
        dest.unlink()

    tmp = dest.with_suffix(dest.suffix + ".part")
    if tmp.exists():
        tmp.unlink()
    print(f"[DL] {url}", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "XCodeCross-Installer-Builder/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 1024)
    os.replace(tmp, dest)
    digest = sha256_file(dest)
    if expected_sha256 and digest.lower() != expected_sha256.lower():
        dest.unlink(missing_ok=True)
        raise RuntimeError(f"SHA256 mismatch for {url}: got {digest}, expected {expected_sha256}")
    print(f"[DL] Verified {dest.name} sha256={digest}", flush=True)
    return dest


def find_tool(explicit: str | None, names: tuple[str, ...], extra_dirs: tuple[Path, ...]) -> Path:
    if explicit:
        p = Path(explicit).resolve()
        if p.is_file():
            return p
        w = shutil.which(explicit)
        if w:
            return Path(w).resolve()
        raise FileNotFoundError(f"Explicit tool not found: {explicit}")
    for n in names:
        w = shutil.which(n)
        if w:
            return Path(w)
    for d in extra_dirs:
        for n in names:
            p = d / n
            if p.is_file():
                return p
    raise FileNotFoundError(f"Could not locate {names}; pass explicit path option.")


def find_seven_zip(explicit: str | None = None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
        w = shutil.which(explicit)
        if w:
            candidates.append(Path(w))
    else:
        for d in os.environ.get("PATH", "").split(os.pathsep):
            if d:
                candidates.extend(Path(d) / n for n in ("7z.exe", "7z"))
        candidates.extend(
            [
                Path(r"C:\Program Files\7-Zip\7z.exe"),
                Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
            ]
        )
        choco = Path(os.environ.get("ChocolateyInstall", r"C:\ProgramData\chocolatey"))
        for sub in ("tools", "lib"):
            root = choco / sub
            if root.is_dir():
                candidates.extend(sorted(root.glob("7z*/**/7z.exe")))
    seen: set[str] = set()
    for p in candidates:
        key = str(p).lower()
        if key in seen:
            continue
        seen.add(key)
        if p.is_file() and (p.parent / "7z.dll").is_file():
            return p.resolve()
    raise FileNotFoundError(
        "Could not locate 7z.exe with an adjacent 7z.dll (Chocolatey shims without 7z.dll are skipped); "
        "install full 7-Zip or pass --seven-zip <path-to-7z.exe>."
    )


def find_makensis(explicit: str | None = None) -> Path:
    return find_tool(
        explicit,
        ("makensis.exe", "makensis"),
        (Path(r"C:\Program Files (x86)\NSIS"), Path(r"C:\Program Files\NSIS")),
    )


def find_python310(explicit: str | None = None) -> Path:
    candidates: list[list[str]] = []
    if explicit:
        resolved = Path(explicit).resolve()
        exe_str = str(resolved) if resolved.is_file() else (shutil.which(explicit) or str(resolved))
        candidates.append([exe_str, "-c", "import sys; print(sys.executable)"])
    else:
        if sys.version_info[:2] == (3, 10):
            candidates.append([sys.executable, "-c", "import sys; print(sys.executable)"])
        candidates.append(["py", "-3.10", "-c", "import sys; print(sys.executable)"])
        w = shutil.which("python3.10") or shutil.which("python")
        if w:
            candidates.append([w, "-c", "import sys; print(sys.executable)"])
    for cmd in candidates:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            if r.returncode == 0 and r.stdout.strip():
                p = Path(r.stdout.strip().splitlines()[-1]).resolve()
                chk = subprocess.run(
                    [str(p), "-c", "import sys; assert sys.version_info[:2] == (3, 10)"],
                    capture_output=True,
                    timeout=20,
                )
                if chk.returncode == 0 and p.is_file():
                    return p
        except Exception:
            continue
    raise RuntimeError("Python 3.10 (x64) interpreter not found. Pass --python-base-exe.")


def git_ls_files(repo: Path) -> set[str] | None:
    try:
        r = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=str(repo),
            capture_output=True,
            timeout=30,
        )
        if r.returncode != 0:
            return None
        return {x.decode("utf-8", errors="replace") for x in r.stdout.split(b"\0") if x}
    except Exception:
        return None


def preflight_sources(repo: Path, strict_git_tracked: bool = False) -> dict:
    missing = []
    for rel in REQUIRED_PATHS:
        if not (repo / rel).exists():
            missing.append(rel)
    if missing:
        raise RuntimeError("Missing required source files in working tree:\n  - " + "\n  - ".join(missing))

    tracked = git_ls_files(repo)
    untracked: list[str] = []
    if tracked is not None:
        for rel in REQUIRED_PATHS:
            if rel not in tracked:
                untracked.append(rel)
        for extra_dir in ("tools/xcross-ide", "tools/xcross-sim-agent"):
            base = repo / extra_dir
            if base.is_dir():
                for p in base.rglob("*"):
                    rel_parts = p.relative_to(repo).parts
                    if rel_parts[:4] == ("tools", "xcross-ide", "bin", "xcross-ide-host.exe"):
                        continue
                    if p.is_file() and not any(is_ignored_dir_name(part) for part in rel_parts[:-1]):
                        if is_ignored_file_name(p.name):
                            continue
                        rel = p.relative_to(repo).as_posix()
                        if rel not in tracked and rel not in untracked:
                            untracked.append(rel)
    if untracked and strict_git_tracked:
        hint = "\n".join("  " + u for u in untracked)
        raise RuntimeError(
            "Required files are NOT tracked by git (GitHub Actions checkout would miss them).\n"
            "Run `git add` on them and commit/push before running the workflow:\n" + hint
        )
    return {"ok": True, "untracked_required": sorted(untracked), "tracked_check_available": tracked is not None}


def _cargo_release_dir(crate_dir: Path) -> Path:
    env_t = os.environ.get("CARGO_TARGET_DIR")
    if env_t:
        return Path(env_t).resolve() / "release"
    return crate_dir / "target" / "release"


def cargo_build(crate_dir: Path) -> Path:
    manifest = crate_dir / "Cargo.toml"
    cmd = ["cargo", "build", "--release", "--locked", "--manifest-path", str(manifest)]
    print(f"[RUST] {' '.join(cmd)}", flush=True)
    env = dict(os.environ, CARGO_TERM_COLOR=os.environ.get("CARGO_TERM_COLOR", "never"))
    subprocess.run(cmd, cwd=str(crate_dir), env=env, check=True)
    return _cargo_release_dir(crate_dir)


def stage_binaries(repo: Path, stage: Path) -> None:
    driver_rel = cargo_build(repo / "tools" / "xcross-driver")
    driver_exe = driver_rel / "xcross-driver.exe"
    if not driver_exe.is_file():
        raise RuntimeError(f"Driver build output missing: {driver_exe}")
    bin_dst = stage / "bin"
    bin_dst.mkdir(parents=True, exist_ok=True)
    for name in DRIVER_NAMES:
        shutil.copy2(driver_exe, bin_dst / f"{name}.exe")

    dev_rel = cargo_build(repo / "tools" / "xcross-device")
    dev_exe = dev_rel / "xcross-device.exe"
    if not dev_exe.is_file():
        raise RuntimeError(f"Device build output missing: {dev_exe}")
    shutil.copy2(dev_exe, bin_dst / "xcross-device.exe")

    host_rel = cargo_build(repo / "tools" / "xcross-ide" / "host")
    host_exe = host_rel / "xcross-ide-host.exe"
    if not host_exe.is_file():
        raise RuntimeError(f"IDE host build output missing: {host_exe}")
    ide_bin = stage / "tools" / "xcross-ide" / "bin"
    if ide_bin.exists():
        shutil.rmtree(ide_bin)
    ide_bin.mkdir(parents=True, exist_ok=True)
    shutil.copy2(host_exe, ide_bin / "xcross-ide-host.exe")


def cleanup_embed_runtime_artifacts(rt_dir: Path) -> None:
    rt_root = rt_dir.resolve()
    for scripts_dir in (
        rt_root / "Scripts",
        rt_root / "bin",
        rt_root / "Lib" / "Scripts",
        rt_root / "Lib" / "site-packages" / "Scripts",
    ):
        resolved = scripts_dir.resolve()
        if rt_root not in resolved.parents:
            raise RuntimeError(f"Refusing to clean directory outside runtime python: {resolved}")
        if resolved.is_dir():
            shutil.rmtree(resolved)
    for p in sorted(rt_root.rglob("__pycache__"), reverse=True):
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
    for p in rt_root.rglob("*.pyc"):
        p.unlink(missing_ok=True)


def stage_python_runtime(stage: Path, work: Path, args: argparse.Namespace) -> dict:
    cache_dir = work / "downloads"
    embed_zip = download_verified(args.python_url, cache_dir / Path(args.python_url).name, args.python_sha256)
    rt_dir = stage / "runtime" / "python"
    if rt_dir.exists():
        shutil.rmtree(rt_dir)
    rt_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(embed_zip) as zf:
        zf.extractall(rt_dir)

    pth_files = list(rt_dir.glob("python*._pth"))
    if not pth_files:
        raise RuntimeError("No python*._pth found in embeddable Python zip")
    stdlib_zip = pth_files[0].name.replace("._pth", ".zip")
    pth_files[0].write_text(
        "\n".join(
            [
                stdlib_zip,
                ".",
                "Lib\\site-packages",
                "..\\..\\toolchain\\llvm\\lib\\site-packages",
                "import site",
                "",
            ]
        ),
        encoding="ascii",
    )

    base_py = find_python310(args.python_base_exe)
    bvenv = work / "bootstrap-venv"
    if bvenv.exists():
        shutil.rmtree(bvenv)
    subprocess.run([str(base_py), "-m", "venv", str(bvenv)], check=True)
    bvenv_py = bvenv / "Scripts" / "python.exe"
    subprocess.run([str(bvenv_py), "-m", "pip", "install", "--upgrade", "pip"], check=True)

    site_dir = rt_dir / "Lib" / "site-packages"
    req_file = REPO_ROOT / "installer" / "requirements-runtime.txt"
    pip_cmd = [
        str(bvenv_py),
        "-m",
        "pip",
        "install",
        "--no-compile",
        "--only-binary=:all:",
        "--target",
        str(site_dir),
        "-r",
        str(req_file),
    ]
    if args.pip_find_links:
        pip_cmd += ["--no-index", "--find-links", str(Path(args.pip_find_links).resolve())]
    print("[PY] Installing runtime Python packages into embeddable environment...", flush=True)
    subprocess.run(pip_cmd, check=True)

    sitecustomize = (
        "import os\n"
        "from pathlib import Path\n"
        "_root = Path(__file__).resolve().parents[4]\n"
        "_llvm_bin = _root / 'toolchain' / 'llvm' / 'bin'\n"
        "if _llvm_bin.is_dir():\n"
        "    os.environ.setdefault('XCROSS_LLVM_BIN', str(_llvm_bin))\n"
        "    _p = str(_llvm_bin)\n"
        "    if _p.lower() not in [x.lower() for x in os.environ.get('PATH', '').split(os.pathsep)]:\n"
        "        os.environ['PATH'] = _p + os.pathsep + os.environ.get('PATH', '')\n"
        "    if hasattr(os, 'add_dll_directory'):\n"
        "        os.add_dll_directory(_p)\n"
    )
    (site_dir / "sitecustomize.py").write_text(sitecustomize, encoding="utf-8")

    # Remove pip-generated launcher .exe / scripts pointing to the build machine's venv,
    # and bytecode caches that reference absolute build paths. Never touch top-level stage/scripts
    # (Windows paths are case-insensitive, so stage/Scripts would delete stage/scripts).
    cleanup_embed_runtime_artifacts(rt_dir)

    return {"python_base": str(base_py), "python_dir": str(rt_dir)}


def stage_toolchains(repo: Path, stage: Path, work: Path, args: argparse.Namespace, seven_zip: Path) -> dict:
    cache_dir = work / "downloads"
    llvm_dst = stage / "toolchain" / "llvm"
    if llvm_dst.exists():
        shutil.rmtree(llvm_dst)

    llvm_info: dict = {}
    if args.toolchain_mode == "local":
        local_llvm = repo / "toolchain" / "llvm"
        if not (local_llvm / "bin" / "clang.exe").is_file():
            raise RuntimeError(f"--toolchain-mode local requires {local_llvm / 'bin' / 'clang.exe'}")
        n = copy_tree_hardlink(local_llvm, llvm_dst, skip_names=("Uninstall.exe", "$PLUGINSDIR"))
        llvm_info = {"mode": "local", "files": n}
    else:
        url = args.llvm_url or (
            f"https://github.com/llvm/llvm-project/releases/download/llvmorg-{args.llvm_version}/LLVM-{args.llvm_version}-win64.exe"
        )
        llvm_pkg = download_verified(url, cache_dir / f"LLVM-{args.llvm_version}-win64.exe", args.llvm_sha256)
        ext_dir = work / "llvm-extract"
        if ext_dir.exists():
            shutil.rmtree(ext_dir)
        ext_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [str(seven_zip), "x", "-y", "-bso0", "-bsp0", f"-o{ext_dir}", str(llvm_pkg)],
            check=True,
        )
        src_llvm = ext_dir
        if not (src_llvm / "bin" / "clang.exe").is_file():
            found = [p for p in ext_dir.rglob("clang.exe") if p.parent.name == "bin"]
            if len(found) != 1:
                raise RuntimeError(f"Cannot locate LLVM bin/clang.exe inside extracted package {llvm_pkg}")
            src_llvm = found[0].parent.parent
        n = copy_tree_hardlink(src_llvm, llvm_dst, skip_names=("Uninstall.exe", "$PLUGINSDIR"))
        shutil.rmtree(ext_dir, ignore_errors=True)
        llvm_info = {"mode": "download", "url": url, "sha256": args.llvm_sha256, "files": n}

    rc_dst = stage / "toolchain" / "rcodesign"
    rc_dst.mkdir(parents=True, exist_ok=True)
    if args.toolchain_mode == "local":
        local_rc = list((repo / "toolchain" / "rcodesign").rglob("rcodesign.exe"))
        if not local_rc:
            raise RuntimeError("Local toolchain mode: rcodesign.exe not found under toolchain/rcodesign")
        rc_src = local_rc[0]
        link_or_copy(rc_src, rc_dst / "rcodesign.exe")
    else:
        rc_zip = download_verified(args.rcodesign_url, cache_dir / "apple-codesign-0.29.0-win64.zip", args.rcodesign_sha256)
        rc_ext = work / "rcodesign-extract"
        if rc_ext.exists():
            shutil.rmtree(rc_ext)
        with zipfile.ZipFile(rc_zip) as zf:
            zf.extractall(rc_ext)
        found = list(rc_ext.rglob("rcodesign.exe"))
        if not found:
            raise RuntimeError("rcodesign.exe missing from extracted rcodesign archive")
        link_or_copy(found[0], rc_dst / "rcodesign.exe")
        shutil.rmtree(rc_ext, ignore_errors=True)

    pl_dst = stage / "toolchain" / "plumesign"
    pl_dst.mkdir(parents=True, exist_ok=True)
    if args.toolchain_mode == "local":
        pl_src = repo / "toolchain" / "plumesign" / "plumesign.exe"
        if not pl_src.is_file():
            raise RuntimeError("Local toolchain mode: toolchain/plumesign/plumesign.exe not found")
        link_or_copy(pl_src, pl_dst / "plumesign.exe")
    else:
        pl_tmp = download_verified(args.plumesign_url, cache_dir / "plumesign-windows-x86_64.exe", args.plumesign_sha256)
        link_or_copy(pl_tmp, pl_dst / "plumesign.exe")

    seven_dst = stage / "toolchain" / "7zip"
    seven_dst.mkdir(parents=True, exist_ok=True)
    seven_dll = seven_zip.parent / "7z.dll"
    seven_lic = seven_zip.parent / "License.txt"
    if not seven_dll.is_file():
        raise RuntimeError(f"7z.dll not found next to {seven_zip}")
    link_or_copy(seven_zip, seven_dst / "7z.exe")
    link_or_copy(seven_dll, seven_dst / "7z.dll")
    if seven_lic.is_file():
        link_or_copy(seven_lic, seven_dst / "License.txt")

    return {"llvm": llvm_info}


def build_installer(args: argparse.Namespace) -> dict:
    t0 = time.time()
    repo = REPO_ROOT
    pre = preflight_sources(repo, strict_git_tracked=args.strict_git_tracked)
    if pre["untracked_required"]:
        print(
            f"[WARN] {len(pre['untracked_required'])} required files are untracked in git; "
            "commit them before relying on CI checkout.",
            flush=True,
        )

    out_dir = Path(args.out_dir).resolve()
    work = Path(args.work_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)

    include_sdk = bool(args.include_sdk)
    if include_sdk:
        if not args.sdk_export_dir:
            raise RuntimeError("--include-sdk requires --sdk-export-dir (from export_macos_sdks.py)")
        sdk_src = Path(args.sdk_export_dir).resolve()
        needed = (
            "sdk-bundle.json",
            "profile.json",
            "iPhoneOS.sdk.tar.gz",
            "iPhoneSimulator.sdk.tar.gz",
            "MacOSX.sdk.tar.gz",
            "darwin-compiler-rt.tar.gz",
        )
        missing = [n for n in needed if not (sdk_src / n).is_file()]
        if missing:
            raise RuntimeError(f"SDK export dir {sdk_src} missing files: {missing}")

    stage = work / "stage"
    payload = work / "payload"
    makensis = find_makensis(args.makensis)

    if args.reuse_payload:
        core_7z = payload / "core-payload.7z"
        if not (stage / "bin" / "xcross.cmd").is_file() or not core_7z.is_file():
            raise RuntimeError("--reuse-payload requires existing stage/ and payload/core-payload.7z in --work-dir")
        assert_stage_complete(stage)
        tc_info = {"mode": "reused"}
        py_info = {"mode": "reused"}
        seven_zip = find_seven_zip(args.seven_zip)
        (payload / "7zip").mkdir(parents=True, exist_ok=True)
        link_or_copy(seven_zip, payload / "7zip" / "7z.exe")
        link_or_copy(seven_zip.parent / "7z.dll", payload / "7zip" / "7z.dll")
        display_ver, vi_ver = sanitize_version(args.version)
        return finish_installer(
            repo, args, makensis, payload, stage, core_7z, None, tc_info, py_info,
            display_ver, vi_ver, include_sdk, out_dir, t0,
        )

    for d in (stage, payload):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True, exist_ok=True)

    seven_zip = find_seven_zip(args.seven_zip)

    for sdir in SOURCE_DIRS:
        src = repo / sdir
        if src.is_dir():
            res = copy_source_tree(src, stage / sdir)
            print(f"[STAGE] {sdir}: copied={res['files']} skipped_links={res['skipped_links']}", flush=True)
    for sfile in SOURCE_FILES:
        src = repo / sfile
        if src.is_file():
            shutil.copy2(src, stage / sfile)
    (stage / "bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(repo / "bin" / "xcross.cmd", stage / "bin" / "xcross.cmd")
    shutil.copy2(repo / "bin" / "xcross-ide.cmd", stage / "bin" / "xcross-ide.cmd")
    (stage / "installer").mkdir(parents=True, exist_ok=True)
    shutil.copy2(repo / "installer" / "post_install.py", stage / "installer" / "post_install.py")
    shutil.copy2(repo / "installer" / "stop_installed_procs.ps1", stage / "installer" / "stop_installed_procs.ps1")
    shutil.copy2(repo / "installer" / "requirements-runtime.txt", stage / "installer" / "requirements-runtime.txt")

    print("[STAGE] Building Rust binaries...", flush=True)
    stage_binaries(repo, stage)
    tc_info = stage_toolchains(repo, stage, work, args, seven_zip)
    py_info = stage_python_runtime(stage, work, args)

    shell_cmd = (
        "@echo off\r\n"
        "for %%I in (\"%~dp0..\") do set \"XCROSS_ROOT=%%~fI\"\r\n"
        "set \"PATH=%XCROSS_ROOT%\\bin;%XCROSS_ROOT%\\toolchain\\llvm\\bin;%XCROSS_ROOT%\\runtime\\python;%XCROSS_ROOT%\\toolchain\\7zip;%PATH%\"\r\n"
        "cd /d \"%XCROSS_ROOT%\"\r\n"
        "cmd.exe /k\r\n"
    )
    (stage / "bin" / "xcross-shell.cmd").write_bytes(shell_cmd.encode("ascii"))
    pmd3_cmd = (
        "@echo off\r\n"
        "for %%I in (\"%~dp0..\") do set \"XCROSS_ROOT=%%~fI\"\r\n"
        "\"%XCROSS_ROOT%\\runtime\\python\\python.exe\" -X utf8 -m pymobiledevice3 %*\r\n"
    )
    (stage / "bin" / "pymobiledevice3.cmd").write_bytes(pmd3_cmd.encode("ascii"))
    normalize_batch_files(stage)
    (stage / "profiles").mkdir(parents=True, exist_ok=True)
    assert_stage_complete(stage)

    # Copy 7z alongside NSIS plugin dir for extracting core-payload.7z
    (payload / "7zip").mkdir(parents=True, exist_ok=True)
    link_or_copy(seven_zip, payload / "7zip" / "7z.exe")
    link_or_copy(seven_zip.parent / "7z.dll", payload / "7zip" / "7z.dll")

    core_7z = payload / "core-payload.7z"
    top_items = sorted(p.name for p in stage.iterdir())
    print(f"[7Z] Compressing core payload ({len(top_items)} top-level entries) with -mx={args.mx} ...", flush=True)
    t7 = time.time()
    subprocess.run(
        [
            str(seven_zip),
            "a",
            "-t7z",
            f"-mx={args.mx}",
            "-ms=256m",
            "-bso0",
            "-bsp0",
            str(core_7z),
            *top_items,
        ],
        cwd=str(stage),
        check=True,
    )
    core_size = core_7z.stat().st_size
    if core_size > NSIS_SAFE_LIMIT_BYTES:
        raise RuntimeError(f"core-payload.7z too large ({core_size} bytes); NSIS single-file limit risk")
    print(f"[7Z] core-payload.7z size = {core_size / 1024**2:.1f} MiB in {round(time.time() - t7, 1)}s", flush=True)

    display_ver, vi_ver = sanitize_version(args.version)
    return finish_installer(
        repo, args, makensis, payload, stage, core_7z, None, tc_info, py_info,
        display_ver, vi_ver, include_sdk, out_dir, t0,
    )


def finish_installer(
    repo: Path,
    args: argparse.Namespace,
    makensis: Path,
    payload: Path,
    stage: Path,
    core_7z: Path,
    sdk_bundle: dict | None,
    tc_info: dict,
    py_info: dict,
    display_ver: str,
    vi_ver: str,
    include_sdk: bool,
    out_dir: Path,
    t0: float,
) -> dict:
    core_size = core_7z.stat().st_size
    if core_size > NSIS_SAFE_LIMIT_BYTES:
        raise RuntimeError(f"core-payload.7z too large ({core_size} bytes); NSIS single-file limit risk")

    if include_sdk:
        sdk_dst = payload / "sdk"
        sdk_dst.mkdir(parents=True, exist_ok=True)
        for n in (
            "sdk-bundle.json",
            "profile.json",
            "iPhoneOS.sdk.tar.gz",
            "iPhoneSimulator.sdk.tar.gz",
            "MacOSX.sdk.tar.gz",
            "darwin-compiler-rt.tar.gz",
        ):
            link_or_copy(Path(args.sdk_export_dir).resolve() / n, sdk_dst / n)
        if sdk_bundle is None:
            sdk_bundle = json.loads((sdk_dst / "sdk-bundle.json").read_text(encoding="utf-8"))
        for entry in list(sdk_bundle["sdks"]) + [sdk_bundle["darwin_rt"]]:
            p = sdk_dst / entry["archive"]
            if p.stat().st_size > NSIS_SAFE_LIMIT_BYTES:
                raise RuntimeError(f"SDK archive {entry['archive']} exceeds NSIS size safety limit")
    else:
        sdk_bundle = None

    setup_name = f"XCodeCross-{display_ver}-windows-x64-setup.exe"
    setup_exe = out_dir / setup_name

    installed_bytes = sum(p.stat().st_size for p in stage.rglob("*") if p.is_file())
    est_kb = int(installed_bytes / 1024)
    if include_sdk:
        est_kb += int(sum(p.stat().st_size for p in (payload / "sdk").glob("*.tar.gz")) / 1024 * 2)

    icon_path = (repo / "tools" / "xcross-ide" / "assets" / "xcross-ide.ico").resolve()
    nsi_path = (repo / "installer" / "xcodecross.nsi").resolve()
    nsi_cmd = [
        str(makensis),
        "/V3",
        "/INPUTCHARSET",
        "UTF8",
        f"/DVERSION={display_ver}",
        f"/DVI_VERSION={vi_ver}",
        f"/DHAS_SDK={1 if include_sdk else 0}",
        f"/DESTIMATED_KB={est_kb}",
        f"/DPAYLOAD_DIR={payload}",
        f"/DICON_FILE={icon_path}",
        f"/DOUT_FILE={setup_exe}",
        str(nsi_path),
    ]
    print(f"[NSIS] Building {setup_exe.name} ...", flush=True)
    subprocess.run(nsi_cmd, check=True)

    if not setup_exe.is_file():
        raise RuntimeError(f"makensis succeeded but output not found: {setup_exe}")
    setup_size = setup_exe.stat().st_size
    if setup_size >= MAX_SETUP_BYTES:
        raise RuntimeError(
            f"Installer size {setup_size} bytes exceeds NSIS 2 GiB limit; split SDK or use --no-include-sdk"
        )
    digest = sha256_file(setup_exe)
    sha_path = out_dir / f"{setup_name}.sha256"
    sha_path.write_text(f"{digest} *{setup_name}\n", encoding="ascii")

    commit = ""
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            commit = r.stdout.strip()
    except Exception:
        pass

    manifest = {
        "schema_version": 1,
        "product": "XCodeCross",
        "version": display_ver,
        "vi_version": vi_ver,
        "commit": commit,
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "toolchain_mode": args.toolchain_mode,
        "include_sdk": include_sdk,
        "setup_file": setup_name,
        "setup_size": setup_size,
        "setup_sha256": digest,
        "core_payload_size": core_size,
        "sdk_bundle": sdk_bundle,
        "components": {
            "llvm_version": args.llvm_version,
            "python_embed_url": args.python_url,
            "python_sha256": args.python_sha256,
            "rcodesign_sha256": args.rcodesign_sha256,
            "plumesign_sha256": args.plumesign_sha256,
        },
        "toolchains": tc_info,
        "python_runtime": py_info,
        "duration_sec": round(time.time() - t0, 1),
    }
    manifest_path = out_dir / "build-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(
        f"[OK] Installer ready: {setup_exe} ({setup_size / 1024**2:.1f} MiB)\n"
        f"[OK] SHA256: {digest}\n"
        f"[OK] Manifest: {manifest_path}",
        flush=True,
    )
    return manifest


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Build XCodeCross Windows NSIS installer")
    ap.add_argument("--version", default=None, help="Version string (default: git describe or 0.0.0-dev)")
    ap.add_argument("--out-dir", default=str(REPO_ROOT / "dist" / "installer"))
    ap.add_argument("--work-dir", default=str(REPO_ROOT / "build" / "installer"))
    ap.add_argument("--include-sdk", dest="include_sdk", action="store_true", default=True)
    ap.add_argument("--no-include-sdk", dest="include_sdk", action="store_false")
    ap.add_argument("--sdk-export-dir", default=None)
    ap.add_argument("--toolchain-mode", choices=["download", "local"], default="download")
    ap.add_argument("--llvm-version", default=DEFAULT_LLVM_VERSION)
    ap.add_argument("--llvm-url", default=None)
    ap.add_argument("--llvm-sha256", default=DEFAULT_LLVM_SHA256)
    ap.add_argument("--python-url", default=DEFAULT_PYTHON_URL)
    ap.add_argument("--python-sha256", default=DEFAULT_PYTHON_SHA256)
    ap.add_argument("--rcodesign-url", default=DEFAULT_RCODESIGN_URL)
    ap.add_argument("--rcodesign-sha256", default=DEFAULT_RCODESIGN_SHA256)
    ap.add_argument("--plumesign-url", default=DEFAULT_PLUME_URL)
    ap.add_argument("--plumesign-sha256", default=DEFAULT_PLUME_SHA256)
    ap.add_argument("--python-base-exe", default=None, help="Path to CPython 3.10 x64 for pip wheel install")
    ap.add_argument("--pip-find-links", default=None, help="Optional local wheel directory for offline pip install")
    ap.add_argument("--makensis", default=None)
    ap.add_argument("--seven-zip", default=None)
    ap.add_argument("--mx", type=int, default=5, help="7z compression level for core payload (default 5)")
    ap.add_argument("--strict-git-tracked", action="store_true", help="Fail if required files are untracked in git")
    ap.add_argument("--preflight-only", action="store_true", help="Run source/git preflight checks only and exit")
    ap.add_argument("--reuse-payload", action="store_true", help="Reuse existing stage/ and core-payload.7z in --work-dir and only re-run NSIS packaging")
    args = ap.parse_args(argv)
    if not args.version:
        try:
            r = subprocess.run(
                ["git", "describe", "--tags", "--always"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=10,
            )
            args.version = r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else "0.0.0-dev"
        except Exception:
            args.version = "0.0.0-dev"
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.preflight_only:
        try:
            res = preflight_sources(REPO_ROOT, strict_git_tracked=args.strict_git_tracked)
        except Exception as exc:
            print(f"[FAIL] {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            return 1
        print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
        return 0
    try:
        build_installer(args)
    except subprocess.CalledProcessError as exc:
        print(f"[FAIL] Command exited with {exc.returncode}: {' '.join(str(x) for x in exc.cmd)}", file=sys.stderr, flush=True)
        return exc.returncode or 1
    except Exception as exc:
        print(f"[FAIL] {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
