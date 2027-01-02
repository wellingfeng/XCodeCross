#!/usr/bin/env python3
"""Incremental sync of flat simulator .app, dSYM and sources to a Mac simulator host."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import plistlib
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
PROTECTED_ERR = "protected_udid"

DEVELOPER_DIR = "/Applications/Xcode.app/Contents/Developer"
XCRUN = "/usr/bin/xcrun"
CACHE_REL = "Desktop/XCodeCross/verified-builds/sim-app-cache"
SRC_MIRROR_DIR = ".xcross_sim_src"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

SOURCE_EXTS = {".m", ".mm", ".h", ".c", ".cpp", ".cc", ".hpp", ".swift"}
EXCLUDE_DIRS = {
    ".git", ".hg", ".svn", "build", "deriveddata", "node_modules", ".build", "pods",
}
MACH_O_MAGICS = (
    b"\xcf\xfa\xed\xfe",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xfe\xed\xfa\xce",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
)

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from sim_tunnel import PROTECTED_UDID, is_protected_udid, protected_error, shq, ssh_base_argv, ssh_exec  # noqa: E402

assert len(PROTECTED_UDID) == 36


def _ssh_base() -> list[str]:
    return list(ssh_base_argv())


def ssh_run(remote_cmd: str, timeout: float = 120.0, input_bytes: bytes | None = None):
    return subprocess.run(
        [*_ssh_base(), remote_cmd],
        input=input_bytes,
        capture_output=True,
        timeout=max(5.0, float(timeout)),
        creationflags=CREATE_NO_WINDOW,
    )


def _decode_streams(cp: Any) -> tuple[str, str]:
    out = cp.stdout or b""
    err = cp.stderr or b""
    out_s = out.decode("utf-8", errors="replace") if isinstance(out, (bytes, bytearray)) else str(out)
    err_s = err.decode("utf-8", errors="replace") if isinstance(err, (bytes, bytearray)) else str(err)
    return out_s, err_s


def _extract_last_json(text: str) -> dict[str, Any]:
    for line in reversed(text.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            obj = json.loads(s)
            if isinstance(obj, dict):
                return obj
    raise ValueError(f"No JSON object found in remote output: {text[-400:]}")


def run_remote_python(code: str, payload: Any = None, timeout: float = 120.0) -> dict[str, Any]:
    data = json.dumps(payload if payload is not None else {}, ensure_ascii=False).encode("utf-8")
    b64 = base64.b64encode(data).decode("ascii")
    remote_cmd = f"export DEVELOPER_DIR={shq(DEVELOPER_DIR)}; /usr/bin/python3 -u -"
    preamble = f"import sys as _sys\n_sys.argv = ['-', '{b64}']\n"
    cp = ssh_run(remote_cmd, timeout=timeout, input_bytes=(preamble + code).encode("utf-8"))
    out_s, err_s = _decode_streams(cp)
    if cp.returncode != 0:
        raise RuntimeError(f"remote python rc={cp.returncode}: {err_s[-800:] or out_s[-800:]}")
    return _extract_last_json(out_s)


def is_safe_relpath(rel: Any) -> bool:
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return False
    if "\\" in rel or rel.startswith("/") or rel.startswith("~"):
        return False
    if PureWindowsPath(rel).drive:
        return False
    parts = rel.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            return False
    return True


def normalize_relpath(rel: str) -> str:
    s = str(rel or "").replace("\\", "/").strip()
    while s.startswith("./"):
        s = s[2:]
    return s.strip("/")


def make_slug(text: Any) -> str:
    raw = str(text or "").strip()
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._-") or "item"
    digest = hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:8]
    if clean != raw or len(clean) > 80:
        clean = f"{clean[:64]}_{digest}"
    return clean


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def build_manifest(root: Path | str) -> dict[str, list]:
    root_p = Path(root)
    result: dict[str, list] = {}
    for p in sorted(root_p.rglob("*")):
        if not p.is_file():
            continue
        if p.name == ".DS_Store":
            continue
        rel = p.relative_to(root_p).as_posix()
        if not is_safe_relpath(rel):
            continue
        size = p.stat().st_size
        result[rel] = [int(size), sha256_file(p)]
    return result


def _entry_info(val: Any) -> tuple[int | None, str]:
    if isinstance(val, (list, tuple)) and len(val) >= 2:
        try:
            return int(val[0]), str(val[1])
        except Exception:
            return None, str(val[1])
    if isinstance(val, str):
        return None, val
    return None, ""


def diff_manifests(local: dict[str, Any], remote: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    remote = remote or {}
    to_upload: list[str] = []
    for rel in sorted(local.keys()):
        if not is_safe_relpath(rel):
            continue
        lsize, lsha = _entry_info(local[rel])
        if rel not in remote:
            to_upload.append(rel)
            continue
        rsize, rsha = _entry_info(remote[rel])
        if lsha != rsha or (lsize is not None and rsize is not None and lsize != rsize):
            to_upload.append(rel)
    to_delete = []
    for rel in sorted(remote.keys()):
        if rel == "manifest.json":
            continue
        if is_safe_relpath(rel) and rel not in local:
            to_delete.append(rel)
    return to_upload, to_delete


def manifest_diff(local: dict[str, Any], remote: dict[str, Any] | None) -> dict[str, Any]:
    to_upload, to_delete = diff_manifests(local, remote)
    remote = remote or {}
    unchanged = [k for k in sorted(local.keys()) if k in remote and k not in set(to_upload)]
    return {
        "to_upload": to_upload,
        "to_delete": to_delete,
        "unchanged": unchanged,
        "toUpload": to_upload,
        "toDelete": to_delete,
    }


def build_tar_bytes(pairs: list[tuple[Path, str]], arc_prefix: str = "") -> bytes:
    prefix = arc_prefix.strip("/")
    if prefix:
        if not is_safe_relpath(prefix):
            raise ValueError(f"Unsafe arc_prefix: {prefix!r}")
        prefix = prefix + "/"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=5) as tf:
        for src_path, rel in pairs:
            clean_rel = normalize_relpath(rel)
            if not is_safe_relpath(clean_rel):
                raise ValueError(f"Unsafe relpath: {rel!r}")
            arcname = prefix + clean_rel
            if arcname.startswith("/") or ".." in PurePosixPath(arcname).parts:
                raise ValueError(f"Unsafe tar member path: {arcname!r}")
            p = Path(src_path)
            if p.is_symlink() or not p.is_file():
                continue
            ti = tarfile.TarInfo(arcname)
            st = p.stat()
            ti.size = st.st_size
            ti.mtime = int(st.st_mtime)
            mode = 0o755
            try:
                with open(p, "rb") as probe:
                    magic = probe.read(4)
                if magic not in MACH_O_MAGICS and not magic.startswith(b"#!") and not (os.name == "posix" and os.access(p, os.X_OK)):
                    mode = 0o644
            except OSError:
                mode = 0o644
            ti.mode = mode
            with open(p, "rb") as f:
                tf.addfile(ti, f)
    return buf.getvalue()


def _chunked_pairs(pairs: list[tuple[Path, str]], max_files: int = 1500, max_bytes: int = 128 * 1024 * 1024):
    batch: list[tuple[Path, str]] = []
    total = 0
    for item in pairs:
        p, _ = item
        try:
            sz = p.stat().st_size
        except OSError:
            continue
        if batch and (len(batch) >= max_files or total + sz > max_bytes):
            yield batch, total
            batch = []
            total = 0
        batch.append(item)
        total += sz
    if batch:
        yield batch, total


def _upload_tar_tree(pairs: list[tuple[Path, str]], arc_prefix: str, remote_dest_dir: str, timeout_left: float) -> int:
    sent = 0
    for batch, _uncomp in _chunked_pairs(pairs):
        blob = build_tar_bytes(batch, arc_prefix=arc_prefix)
        cmd = f"mkdir -p {shq(remote_dest_dir)} && tar -xzf - -C {shq(remote_dest_dir)}"
        cp = ssh_run(cmd, timeout=min(600.0, max(30.0, timeout_left)), input_bytes=blob)
        if cp.returncode != 0:
            _o, err_s = _decode_streams(cp)
            raise RuntimeError(f"tar extract failed on Mac (rc={cp.returncode}): {err_s[-500:]}")
        sent += sum(p.stat().st_size for p, _ in batch if p.exists())
    return sent


_REMOTE_COMMON_PY = r'''
import base64
import json
import os
import subprocess
import sys

def get_req():
    return json.loads(base64.b64decode(sys.argv[1]).decode("utf-8"))

def is_safe_rel(rel):
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return False
    if "\\" in rel or rel.startswith("/") or rel.startswith("~"):
        return False
    if ":" in rel.split("/")[0]:
        return False
    for part in rel.split("/"):
        if part in ("", ".", ".."):
            return False
    return True

def clean_manifest(m):
    out = {}
    if isinstance(m, dict):
        for k, v in m.items():
            if not is_safe_rel(k):
                continue
            try:
                if isinstance(v, (list, tuple)) and len(v) >= 2:
                    out[k] = [int(v[0]), str(v[1])]
            except Exception:
                pass
    return out

def read_manifest(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return clean_manifest(json.load(f))
    except Exception:
        return {}

def write_manifest(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(clean_manifest(data), f, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, path)

def inside(child_real, parent_real):
    try:
        return os.path.commonpath([child_real, parent_real]) == parent_real
    except ValueError:
        return False

def delete_rels(base_dir, rels, protect_names=()):
    deleted = 0
    if not os.path.isdir(base_dir):
        return 0
    base_real = os.path.realpath(base_dir)
    for rel in rels or []:
        if rel in protect_names:
            continue
        if not is_safe_rel(rel):
            continue
        target = os.path.join(base_real, *rel.split("/"))
        target_real = os.path.realpath(target)
        if not inside(target_real, base_real) or target_real == base_real:
            continue
        try:
            if os.path.isfile(target_real) or os.path.islink(target_real):
                os.unlink(target_real)
                deleted += 1
        except OSError:
            pass
        d = os.path.dirname(target_real)
        while d != base_real and inside(d, base_real):
            try:
                os.rmdir(d)
            except OSError:
                break
            d = os.path.dirname(d)
    return deleted

def emit(obj):
    print(json.dumps(obj, ensure_ascii=False))
'''

_REMOTE_APP_PREPARE_PY = _REMOTE_COMMON_PY + r'''
def main():
    req = get_req()
    slug_dir = req["slugDir"]
    os.makedirs(os.path.join(slug_dir, "Payload"), exist_ok=True)
    os.makedirs(os.path.join(slug_dir, "dsym"), exist_ok=True)
    emit({
        "ok": True,
        "slugDir": slug_dir,
        "appManifest": read_manifest(os.path.join(slug_dir, "manifest.json")),
        "dsymManifest": read_manifest(os.path.join(slug_dir, "dsym_manifest.json")),
    })

if __name__ == "__main__":
    main()
'''

_REMOTE_APP_FINALIZE_PY = _REMOTE_COMMON_PY + r'''
MAGIC = (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce", b"\xca\xfe\xba\xbe")

def fix_perms(root):
    for dirpath, dirnames, filenames in os.walk(root):
        for d in dirnames:
            try:
                os.chmod(os.path.join(dirpath, d), 0o755)
            except OSError:
                pass
        for fn in filenames:
            fp = os.path.join(dirpath, fn)
            try:
                with open(fp, "rb") as f:
                    head = f.read(4)
                if head in MAGIC or fn.endswith(".dylib"):
                    os.chmod(fp, 0o755)
            except OSError:
                pass

def main():
    req = get_req()
    slug_dir = os.path.realpath(req["slugDir"])
    app_root = os.path.realpath(os.path.join(slug_dir, "Payload", req["appDirName"]))
    if os.path.commonpath([app_root, slug_dir]) != slug_dir or app_root == slug_dir:
        raise RuntimeError("unsafe app root")
    deleted = delete_rels(app_root, req.get("appToDelete") or [], ())
    dsym_deleted = 0
    if req.get("doDsymDelete"):
        dsym_root = os.path.realpath(os.path.join(slug_dir, "dsym", req["dsymDirName"]))
        dsym_base = os.path.realpath(os.path.join(slug_dir, "dsym"))
        if inside(dsym_root, dsym_base) and dsym_root != dsym_base:
            dsym_deleted = delete_rels(dsym_root, req.get("dsymToDelete") or [], ())
    if os.path.isdir(app_root):
        fix_perms(app_root)
        exe = os.path.join(app_root, req.get("execName") or "")
        if req.get("execName") and os.path.isfile(exe):
            try:
                os.chmod(exe, 0o755)
            except OSError:
                pass
        subprocess.run(["/usr/bin/xattr", "-dr", "com.apple.quarantine", app_root], capture_output=True, timeout=60)
    write_manifest(os.path.join(slug_dir, "manifest.json"), req.get("appManifest") or {})
    dsym_bundle = os.path.join(slug_dir, "dsym", req["dsymDirName"])
    if req.get("writeDsymManifest"):
        write_manifest(os.path.join(slug_dir, "dsym_manifest.json"), req.get("dsymManifest") or {})
    dwarf_path = os.path.join(dsym_bundle, "Contents", "Resources", "DWARF", req.get("execName") or "")
    emit({
        "ok": True,
        "remoteAppPath": app_root,
        "filesDeleted": deleted,
        "dsymFilesDeleted": dsym_deleted,
        "remoteDsymPath": dsym_bundle if os.path.isdir(dsym_bundle) else "",
        "remoteDsymDwarf": dwarf_path if os.path.isfile(dwarf_path) else "",
    })

if __name__ == "__main__":
    main()
'''

_REMOTE_INSTALL_PY = r'''
import base64
import json
import os
import subprocess
import sys

XCRUN = "/usr/bin/xcrun"
CODESIGN = "/usr/bin/codesign"

def run_cmd(argv, timeout_s):
    env = dict(os.environ)
    env["DEVELOPER_DIR"] = os.environ.get("DEVELOPER_DIR") or "/Applications/Xcode.app/Contents/Developer"
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, env=env)
    return p.returncode, p.stdout or "", p.stderr or ""

def collect_signables(app_root):
    found = []
    for root, dirs, files in os.walk(app_root):
        for d in dirs:
            if d.endswith(".framework") or d.endswith(".appex"):
                found.append(os.path.join(root, d))
        for f in files:
            if f.endswith(".dylib"):
                found.append(os.path.join(root, f))
    found.sort(key=lambda p: (-p.count(os.sep), p))
    found.append(app_root)
    return found

def main():
    req = json.loads(base64.b64decode(sys.argv[1]).decode("utf-8"))
    udid = str(req.get("udid") or "").strip()
    protected = str(req.get("protectedUdid") or "").strip()
    if udid.upper() == protected.upper():
        print(json.dumps({"ok": False, "error": "protected_udid"}))
        return
    bundle_id = req["bundleId"]
    app_path = req["appPath"]
    clean_install = bool(req.get("cleanInstall"))
    timeout_s = int(req.get("timeoutS") or 180)
    attempts = []
    if clean_install:
        try:
            rc_u, out_u, err_u = run_cmd([XCRUN, "simctl", "uninstall", udid, bundle_id], 60)
            attempts.append({"op": "uninstall", "rc": rc_u, "stdout": out_u[-800:], "stderr": err_u[-800:]})
        except Exception as exc:
            attempts.append({"op": "uninstall", "error": str(exc)})
    rc1, out1, err1 = run_cmd([XCRUN, "simctl", "install", udid, app_path], timeout_s)
    attempts.append({"op": "install", "rc": rc1, "stdout": out1[-1000:], "stderr": err1[-2000:]})
    install_res = (rc1, out1, err1)
    resigned = False
    sign_failures = []
    if rc1 != 0:
        resigned = True
        for target in collect_signables(app_path):
            try:
                src, sout, serr = run_cmd([CODESIGN, "--force", "--sign", "-", "--timestamp=none", target], 90)
                if src != 0:
                    sign_failures.append({"path": target, "rc": src, "stderr": serr[-600:]})
            except Exception as exc:
                sign_failures.append({"path": target, "error": str(exc)})
        rc2, out2, err2 = run_cmd([XCRUN, "simctl", "install", udid, app_path], timeout_s)
        attempts.append({"op": "install_after_resign", "rc": rc2, "stdout": out2[-1000:], "stderr": err2[-2000:]})
        install_res = (rc2, out2, err2)
    frc, fout, ferr = install_res
    out_obj = {
        "ok": frc == 0,
        "remoteAppPath": app_path,
        "installRc": frc,
        "installStdout": fout[-1500:],
        "installStderr": ferr[-3000:],
        "resigned": resigned,
        "signFailures": sign_failures[:20],
        "attempts": attempts,
    }
    if frc != 0:
        out_obj["error"] = ferr.strip() or fout.strip() or ("simctl install failed rc=" + str(frc))
    print(json.dumps(out_obj, ensure_ascii=False))

if __name__ == "__main__":
    main()
'''

MUTATING_SIMCTL_VERBS = {
    "boot", "shutdown", "install", "uninstall", "launch", "terminate",
    "spawn", "erase", "delete", "create", "clone", "rename", "upgrade",
    "openurl", "push", "ui", "addmedia", "pbcopy", "pbpaste", "setenv",
}


def simctl(args: list[str], timeout: float = 60.0, stdin_data: bytes | None = None):
    verb = ""
    for a in args:
        if a and not str(a).startswith("-"):
            verb = str(a)
            break
    if verb in MUTATING_SIMCTL_VERBS and any(is_protected_udid(a) for a in args):
        return subprocess.CompletedProcess(args, 1, b"", b"protected_udid")
    remote_cmd = "export DEVELOPER_DIR=" + shq(DEVELOPER_DIR) + "; " + " ".join(
        shq(str(x)) for x in [XCRUN, "simctl", *[str(a) for a in args]]
    )
    return ssh_run(remote_cmd, timeout=timeout, input_bytes=stdin_data)


def list_sim_devices(timeout: float = 30.0) -> list[dict[str, Any]]:
    cp = simctl(["list", "devices", "-j"], timeout=timeout)
    if cp.returncode != 0:
        raise RuntimeError("simctl list failed: " + (cp.stderr or b"").decode("utf-8", errors="replace")[-400:])
    data = json.loads((cp.stdout or b"").decode("utf-8", errors="replace"))
    out: list[dict[str, Any]] = []
    for runtime, items in (data.get("devices") or {}).items():
        for d in items or []:
            item = dict(d)
            item["runtime"] = runtime
            out.append(item)
    return out


def _find_dsym_for_app(app_dir: Path, dsym_path: str | None) -> Path | None:
    if dsym_path:
        dp = Path(dsym_path).expanduser().resolve()
        if dp.is_dir():
            return dp
        raise FileNotFoundError(f"dsym_path not found or not a directory: {dsym_path}")
    cands = [
        app_dir.parent / (app_dir.name + ".dSYM"),
        app_dir.parent / (app_dir.stem + ".dSYM"),
    ]
    for base in [app_dir.parent, *list(app_dir.parents)[:4]]:
        cands.append(base / "build" / (app_dir.name + ".dSYM"))
        cands.append(base / "Build" / "Products" / (app_dir.name + ".dSYM"))
        cands.append(base / "build" / "products" / (app_dir.name + ".dSYM"))
    for c in cands:
        if c.is_dir():
            return c.resolve()
    return None



def _expand_home_remote(rel_posix: str, timeout: float = 30.0) -> str:
    cmd = f"printf '%s' \"$HOME\"/{rel_posix}"
    cp = ssh_run(cmd, timeout=timeout)
    if cp.returncode != 0:
        raise RuntimeError("Cannot resolve remote home directory")
    return (cp.stdout or b"").decode("utf-8").strip()


def sync_app_to_sim(
    app_path: str,
    udid: str,
    clean_install: bool = False,
    timeout_s: int = 180,
    dsym_path: str | None = None,
) -> dict[str, Any]:
    if is_protected_udid(udid):
        return protected_error()
    t0 = time.monotonic()
    deadline = t0 + float(timeout_s)
    if not udid or not str(udid).strip():
        return {"ok": False, "error": "udid must not be empty"}
    udid = str(udid).strip()

    p = Path(str(app_path)).expanduser()
    if p.suffix.lower() == ".ipa" or p.is_file():
        return {
            "ok": False,
            "error": f"app_path '{app_path}' is an .ipa/file; run 'xcross pack app' to produce a flat .app bundle and pass its directory",
        }
    if not p.is_dir() or p.suffix.lower() != ".app":
        return {"ok": False, "error": f"app_path must be an existing .app directory: {app_path}"}
    p = p.resolve()
    plist_path = p / "Info.plist"
    if not plist_path.is_file():
        return {"ok": False, "error": f"Info.plist missing in .app root: {plist_path}"}
    try:
        with open(plist_path, "rb") as f:
            info_plist = plistlib.load(f)
    except Exception as exc:
        return {"ok": False, "error": f"Failed to read Info.plist: {exc}"}
    bundle_id = str(info_plist.get("CFBundleIdentifier") or "").strip()
    exec_name = str(info_plist.get("CFBundleExecutable") or "").strip()
    if not bundle_id or not exec_name:
        return {"ok": False, "error": "Info.plist missing CFBundleIdentifier or CFBundleExecutable"}

    try:
        dsym_local = _find_dsym_for_app(p, dsym_path)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    slug = make_slug(bundle_id)
    dsym_dir_name = p.name + ".dSYM"
    app_parent_name = p.name
    try:
        slug_dir = _expand_home_remote(f"{CACHE_REL}/{slug}", timeout=min(30.0, max(10.0, deadline - time.monotonic())))
        prep = run_remote_python(
            _REMOTE_APP_PREPARE_PY,
            {"slugDir": slug_dir},
            timeout=max(20.0, min(60.0, deadline - time.monotonic())),
        )
    except Exception as exc:
        return {"ok": False, "error": f"Remote cache prepare failed: {exc}"}

    remote_app_m = prep.get("appManifest") or {}
    remote_dsym_m = prep.get("dsymManifest") or {}
    local_manifest = build_manifest(p)
    to_upload, to_delete = diff_manifests(local_manifest, remote_app_m)
    dsym_upload: list[str] = []
    dsym_delete: list[str] = []
    local_dsym_manifest: dict[str, list] = {}
    if dsym_local is not None:
        local_dsym_manifest = build_manifest(dsym_local)
        dsym_upload, dsym_delete = diff_manifests(local_dsym_manifest, remote_dsym_m)

    total_bytes = sum(int(v[0]) for v in local_manifest.values())
    upload_pairs = []
    for rel in to_upload:
        fp = p / rel
        if fp.is_symlink() or not fp.is_file():
            continue
        upload_pairs.append((fp, rel))
    try:
        uploaded_bytes = _upload_tar_tree(
            upload_pairs,
            app_parent_name,
            slug_dir + "/Payload",
            max(5.0, deadline - time.monotonic()),
        )
    except Exception as exc:
        return {"ok": False, "error": f"App upload failed: {exc}"}
    if dsym_local is not None and dsym_upload:
        dsym_pairs = []
        for rel in dsym_upload:
            fp = dsym_local / rel
            if fp.is_symlink() or not fp.is_file():
                continue
            dsym_pairs.append((fp, rel))
        try:
            _upload_tar_tree(
                dsym_pairs,
                dsym_dir_name,
                slug_dir + "/dsym",
                max(5.0, deadline - time.monotonic()),
            )
        except Exception as exc:
            return {"ok": False, "error": f"dSYM upload failed: {exc}"}

    sync_ms = int(round((time.monotonic() - t0) * 1000))
    try:
        fin = run_remote_python(
            _REMOTE_APP_FINALIZE_PY,
            {
                "slugDir": slug_dir,
                "appDirName": app_parent_name,
                "dsymDirName": dsym_dir_name,
                "appToDelete": to_delete,
                "dsymToDelete": dsym_delete if dsym_local is not None else [],
                "doDsymDelete": dsym_local is not None,
                "execName": exec_name,
                "appManifest": local_manifest,
                "dsymManifest": local_dsym_manifest,
                "writeDsymManifest": dsym_local is not None,
            },
            timeout=max(20.0, min(90.0, deadline - time.monotonic())),
        )
    except Exception as exc:
        return {"ok": False, "error": f"Remote finalize failed: {exc}"}
    remote_app_path = str(fin.get("remoteAppPath") or "")
    files_deleted = int(fin.get("filesDeleted") or 0) + int(fin.get("dsymFilesDeleted") or 0)
    return _install_remote_app(
        udid=udid,
        bundle_id=bundle_id,
        exec_name=exec_name,
        remote_app_path=remote_app_path,
        clean_install=bool(clean_install),
        timeout_s=timeout_s,
        deadline=deadline,
        sync_ms=sync_ms,
        uploaded_bytes=uploaded_bytes,
        total_bytes=total_bytes,
        files_uploaded=len(upload_pairs),
        files_deleted=files_deleted,
        extra={
            "remoteDsymPath": fin.get("remoteDsymPath") or "",
            "remoteDsymDwarf": fin.get("remoteDsymDwarf") or "",
            "slug": slug,
        },
    )


def _install_remote_app(
    udid: str,
    bundle_id: str,
    exec_name: str,
    remote_app_path: str,
    clean_install: bool,
    timeout_s: int,
    deadline: float,
    sync_ms: int,
    uploaded_bytes: int,
    total_bytes: int,
    files_uploaded: int,
    files_deleted: int,
    extra: dict[str, Any],
) -> dict[str, Any]:
    if is_protected_udid(udid):
        return protected_error()
    install_t0 = time.monotonic()
    left = max(30.0, deadline - time.monotonic())
    try:
        res = run_remote_python(
            _REMOTE_INSTALL_PY,
            {
                "udid": udid,
                "protectedUdid": PROTECTED_UDID,
                "bundleId": bundle_id,
                "appPath": remote_app_path,
                "cleanInstall": bool(clean_install),
                "timeoutS": max(30, int(left)),
            },
            timeout=min(600.0, left + 30.0),
        )
    except Exception as exc:
        return {
            "ok": False,
            "error": f"Remote install helper failed: {exc}",
            "bundleId": bundle_id,
            "udid": udid,
        }
    install_ms = int(round((time.monotonic() - install_t0) * 1000))
    base: dict[str, Any] = {
        "ok": bool(res.get("ok")),
        "bundleId": bundle_id,
        "executable": exec_name,
        "udid": udid,
        "remoteAppPath": remote_app_path,
        "uploadedBytes": int(uploaded_bytes),
        "totalBytes": int(total_bytes),
        "filesUploaded": int(files_uploaded),
        "filesDeleted": int(files_deleted),
        "syncMs": int(sync_ms),
        "installMs": install_ms,
    }
    if extra:
        base.update(extra)
    for k in ("resigned", "installRc", "installStdout", "installStderr", "attempts", "signFailures"):
        if k in res:
            base[k] = res[k]
    if not base["ok"]:
        base["error"] = res.get("error") or str(res.get("installStderr") or "simctl install failed")
    return base


_REMOTE_SRC_PREPARE_PY = _REMOTE_COMMON_PY + r"""
def main():
    req = get_req()
    root = req["mirrorRoot"]
    os.makedirs(root, exist_ok=True)
    emit({"ok": True, "mirrorRoot": root, "manifest": read_manifest(os.path.join(root, "manifest.json"))})

if __name__ == "__main__":
    main()
"""

_REMOTE_SRC_FINALIZE_PY = _REMOTE_COMMON_PY + r"""
def main():
    req = get_req()
    root = os.path.realpath(req["mirrorRoot"])
    deleted = delete_rels(root, req.get("toDelete") or [], ("manifest.json",))
    write_manifest(os.path.join(root, "manifest.json"), req.get("manifest") or {})
    emit({"ok": True, "macSourceRoot": root, "deleted": deleted})

if __name__ == "__main__":
    main()
"""


def _is_excluded_src_dir(name: str) -> bool:
    low = name.lower()
    if low in EXCLUDE_DIRS or low in ("build", "deriveddata"):
        return True
    if name.startswith(".ultra"):
        return True
    if low.endswith(".app") or low.endswith(".framework") or low.endswith(".xcodeproj"):
        return True
    if low.endswith(".xcworkspace") or low.endswith(".bundle"):
        return True
    return False


def _collect_sources(src_dirs: Any, extra_files: list[str] | None) -> tuple[dict[str, Path], list[str], str]:
    entries: list[tuple[Path, str]] = []
    if isinstance(src_dirs, (str, Path)):
        entries.append((Path(src_dirs).expanduser().resolve(), ""))
    else:
        for item in src_dirs or []:
            if isinstance(item, (tuple, list)) and len(item) == 2:
                root_p = Path(item[0]).expanduser().resolve()
                prefix = normalize_relpath(str(item[1] or ""))
                entries.append((root_p, prefix))
            else:
                entries.append((Path(item).expanduser().resolve(), ""))
    files: dict[str, Path] = {}
    roots: list[str] = []
    for root_p, prefix in entries:
        if not root_p.is_dir():
            continue
        roots.append(str(root_p))
        for dirpath, dirnames, filenames in os.walk(root_p):
            dirnames[:] = sorted(d for d in dirnames if not _is_excluded_src_dir(d))
            for fn in sorted(filenames):
                if fn == ".DS_Store":
                    continue
                fp = Path(dirpath) / fn
                if fp.suffix.lower() not in SOURCE_EXTS or fp.is_symlink() or not fp.is_file():
                    continue
                rel_in_root = fp.relative_to(root_p).as_posix()
                arc = (prefix + "/" + rel_in_root) if prefix else rel_in_root
                if is_safe_relpath(arc) and arc != "manifest.json" and arc not in files:
                    files[arc] = fp
    project_root_str = roots[0] if roots else ""
    for ef in extra_files or []:
        ep = Path(str(ef)).expanduser().resolve()
        if not ep.is_file() or ep.suffix.lower() not in SOURCE_EXTS:
            continue
        arc_rel = ep.name
        if project_root_str:
            try:
                arc_rel = ep.relative_to(Path(project_root_str)).as_posix()
            except ValueError:
                arc_rel = ep.name
        if is_safe_relpath(arc_rel) and arc_rel != "manifest.json":
            files.setdefault(arc_rel, ep)
    return files, roots, project_root_str


def sync_sources_to_mac(
    src_dirs: list[str] | str | Path,
    slug_key: str = "default",
    extra_files: list[str] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        files_map, roots, project_root_str = _collect_sources(src_dirs, extra_files)
    except Exception as exc:
        return {"ok": False, "error": f"Collect sources failed: {exc}"}
    key_part = make_slug(slug_key)
    rel_remote = f"{SRC_MIRROR_DIR}/{key_part}"
    try:
        mirror_root = _expand_home_remote(rel_remote)
        prep = run_remote_python(_REMOTE_SRC_PREPARE_PY, {"mirrorRoot": mirror_root}, timeout=60.0)
    except Exception as exc:
        return {"ok": False, "error": f"Remote source dir init failed: {exc}"}
    mirror_root = str(prep.get("mirrorRoot") or mirror_root)
    local_manifest: dict[str, list] = {}
    for rel, fp in sorted(files_map.items()):
        try:
            local_manifest[rel] = [int(fp.stat().st_size), sha256_file(fp)]
        except OSError:
            continue
    remote_m = prep.get("manifest") or {}
    to_upload, to_delete = diff_manifests(local_manifest, remote_m)
    pairs = [(files_map[rel], rel) for rel in to_upload if rel in files_map]
    try:
        uploaded_bytes = _upload_tar_tree(pairs, "", mirror_root, 600.0) if pairs else 0
    except Exception as exc:
        return {"ok": False, "error": f"Source tar upload failed: {exc}"}
    try:
        fin = run_remote_python(
            _REMOTE_SRC_FINALIZE_PY,
            {"mirrorRoot": mirror_root, "toDelete": to_delete, "manifest": local_manifest},
            timeout=90.0,
        )
    except Exception as exc:
        return {"ok": False, "error": f"Source manifest finalize failed: {exc}"}
    return {
        "ok": True,
        "macSourceRoot": fin.get("macSourceRoot") or mirror_root,
        "uploaded": len(pairs),
        "deleted": int(fin.get("deleted") or 0),
        "uploadedBytes": int(uploaded_bytes),
        "totalBytes": sum(int(v[0]) for v in local_manifest.values()),
        "syncMs": int(round((time.monotonic() - t0) * 1000)),
        "files": sorted(local_manifest.keys()),
        "roots": roots,
        "projectRoot": project_root_str,
    }

