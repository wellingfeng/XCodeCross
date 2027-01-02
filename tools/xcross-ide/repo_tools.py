"""Git, clang-tidy and AppIcon helpers for XCross IDE (pure functions, no server state)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

_TIDY_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?P<col>\d+):\s*(?P<sev>warning|error|note):\s*(?P<msg>.*?)(?:\s+\[(?P<check>[a-z0-9.,-]+)\])?$"
)
_BRANCH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,120}$")
_HEADER_EXTS = {".h", ".hpp", ".hh", ".hxx"}
_APPICON_SLOTS = [
    ("20x20", "2x", "iphone", 40),
    ("20x20", "3x", "iphone", 60),
    ("20x20", "1x", "ipad", 20),
    ("20x20", "2x", "ipad", 40),
    ("29x29", "2x", "iphone", 58),
    ("29x29", "3x", "iphone", 87),
    ("29x29", "1x", "ipad", 29),
    ("29x29", "2x", "ipad", 58),
    ("40x40", "2x", "iphone", 80),
    ("40x40", "3x", "iphone", 120),
    ("40x40", "1x", "ipad", 40),
    ("40x40", "2x", "ipad", 80),
    ("60x60", "2x", "iphone", 120),
    ("60x60", "3x", "iphone", 180),
    ("76x76", "1x", "ipad", 76),
    ("76x76", "2x", "ipad", 152),
    ("83.5x83.5", "2x", "ipad", 167),
    ("1024x1024", "1x", "ios-marketing", 1024),
]


def _git(repo_dir, args, check=False):
    repo = Path(repo_dir).resolve()
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *[str(a) for a in args]],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "git command failed")
    return proc


def _in_repo_path(repo: Path, rel_path: str) -> Path | None:
    if not isinstance(rel_path, str) or not rel_path.strip():
        return None
    try:
        target = (repo / rel_path).resolve()
    except OSError:
        return None
    if target != repo and repo in target.parents:
        return target
    return None


def _decode_c_quoted(s: str, start: int = 0) -> tuple[str, int]:
    out = bytearray()
    i = start + 1
    n = len(s)
    simple = {"n": 10, "t": 9, "r": 13, '"': 34, "\\": 92, "a": 7, "b": 8, "f": 12, "v": 11}
    while i < n:
        ch = s[i]
        if ch == '"':
            return out.decode("utf-8", errors="replace"), i + 1
        if ch == "\\" and i + 1 < n:
            i += 1
            esc = s[i]
            if esc in simple:
                out.append(simple[esc])
                i += 1
            elif esc in "01234567":
                j = i
                while j < min(i + 3, n) and s[j] in "01234567":
                    j += 1
                out.append(int(s[i:j], 8) & 0xFF)
                i = j
            else:
                out.extend(esc.encode("utf-8"))
                i += 1
        else:
            out.extend(ch.encode("utf-8"))
            i += 1
    return out.decode("utf-8", errors="replace"), i


def _parse_path_token(s: str) -> tuple[str, str]:
    s = s.lstrip()
    if s.startswith('"'):
        val, pos = _decode_c_quoted(s, 0)
        return val, s[pos:]
    idx = s.find(" -> ")
    if idx >= 0:
        return s[:idx], s[idx:]
    return s.strip(), ""


def _parse_porcelain_paths(field: str) -> tuple[str, str | None]:
    first, rest = _parse_path_token(field)
    rest = rest.lstrip()
    if rest.startswith("->"):
        second, _ = _parse_path_token(rest[2:])
        return second, first
    return first, None


def _parse_branch_header(line: str) -> str:
    body = line[3:].strip() if line.startswith("## ") else line.strip()
    for prefix in ("No commits yet on ", "Initial commit on "):
        if body.startswith(prefix):
            return body[len(prefix):].strip()
    if body == "HEAD" or body.startswith("HEAD ("):
        return "HEAD"
    return body.split("...", 1)[0].split(" ", 1)[0].strip()


def git_status(repo_dir: str) -> dict:
    repo = Path(repo_dir).resolve()
    not_git = {"ok": True, "is_git": False, "branch": "", "changes": []}
    if not repo.is_dir():
        return not_git
    inside = _git(repo, ["rev-parse", "--is-inside-work-tree"])
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return not_git

    res = _git(repo, ["status", "--porcelain=v1", "-uall", "--branch"])
    if res.returncode != 0:
        return not_git

    branch = ""
    changes = []
    lines = res.stdout.splitlines()
    for idx, line in enumerate(lines):
        if idx == 0 and line.startswith("## "):
            branch = _parse_branch_header(line)
            continue
        if line.startswith("## "):
            branch = _parse_branch_header(line)
            continue
        if len(line) < 4:
            continue
        xy = line[:2]
        rel, orig_rel = _parse_porcelain_paths(line[3:])
        rel_posix = Path(rel).as_posix()
        orig_posix = Path(orig_rel).as_posix() if orig_rel else None
        short = "??" if xy == "??" else (xy.strip()[:1] or xy)
        changes.append({
            "rel": rel_posix,
            "path": str(repo / Path(rel)),
            "xy": xy,
            "status": short,
            "staged": xy[0] not in (" ", "?"),
            "untracked": xy == "??",
            "orig_rel": orig_posix,
        })
    recent_commits = []
    lg = _git(repo, ["log", "-n", "6", "--format=%h|%s|%cr"])
    if lg.returncode == 0:
        for ln in lg.stdout.splitlines():
            parts = ln.split("|", 2)
            if len(parts) == 3:
                recent_commits.append({"hash": parts[0].strip(), "message": parts[1].strip(), "when": parts[2].strip()})
    return {"ok": True, "is_git": True, "branch": branch, "changes": changes, "recent_commits": recent_commits}


def git_diff(repo_dir: str, rel_path: str, staged: bool = False) -> dict:
    repo = Path(repo_dir).resolve()
    target = _in_repo_path(repo, rel_path)
    if target is None:
        return {"ok": False, "error": "非法路径：超出仓库目录范围", "rel": str(rel_path)}
    posix_rel = target.relative_to(repo).as_posix()

    head = _git(repo, ["show", f"HEAD:{posix_rel}"])
    original = head.stdout if head.returncode == 0 else ""

    if staged:
        mod = _git(repo, ["show", f":{posix_rel}"])
        modified = mod.stdout if mod.returncode == 0 else ""
    else:
        try:
            modified = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
        except OSError:
            modified = ""

    diff_args = ["diff"]
    if staged:
        diff_args.append("--cached")
    diff_args.extend(["--", posix_rel])
    d = _git(repo, diff_args)
    diff_text = d.stdout if d.returncode == 0 else ""

    return {
        "ok": True,
        "rel": posix_rel,
        "original": original,
        "modified": modified,
        "diff": diff_text,
        "language_hint": Path(posix_rel).suffix.lower(),
    }


def git_stage(repo_dir: str, paths: list[str]) -> dict:
    repo = Path(repo_dir).resolve()
    clean_paths = [str(p) for p in (paths or []) if str(p).strip()]
    if clean_paths:
        res = _git(repo, ["add", "--", *clean_paths])
        if res.returncode != 0:
            return {"ok": False, "error": (res.stderr or res.stdout).strip(), "status": git_status(str(repo))}
    return {"ok": True, "status": git_status(str(repo))}


def git_unstage(repo_dir: str, paths: list[str]) -> dict:
    repo = Path(repo_dir).resolve()
    clean_paths = [str(p) for p in (paths or []) if str(p).strip()]
    if clean_paths:
        has_head = _git(repo, ["rev-parse", "--verify", "HEAD"]).returncode == 0
        if has_head:
            res = _git(repo, ["reset", "HEAD", "--", *clean_paths])
        else:
            res = _git(repo, ["rm", "--cached", "-r", "--", *clean_paths])
        if res.returncode != 0:
            return {"ok": False, "error": (res.stderr or res.stdout).strip(), "status": git_status(str(repo))}
    return {"ok": True, "status": git_status(str(repo))}


def git_discard(repo_dir: str, rel_path: str, confirm: bool = False) -> dict:
    if confirm is not True:
        return {"ok": False, "need_confirm": True, "error": "确认后才能丢弃该文件改动"}
    repo = Path(repo_dir).resolve()
    target = _in_repo_path(repo, rel_path)
    if target is None:
        return {"ok": False, "error": "非法路径：超出仓库目录范围", "status": git_status(str(repo))}
    posix_rel = target.relative_to(repo).as_posix()

    st = _git(repo, ["status", "--porcelain=v1", "-uall", "--", posix_rel])
    untracked = any(line.startswith("??") for line in st.stdout.splitlines())
    if untracked:
        try:
            if target.is_symlink() or target.is_file():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
        except OSError as exc:
            return {"ok": False, "error": str(exc), "status": git_status(str(repo))}
    else:
        res = _git(repo, ["checkout", "--", posix_rel])
        if res.returncode != 0:
            return {"ok": False, "error": (res.stderr or res.stdout).strip(), "status": git_status(str(repo))}
    return {"ok": True, "status": git_status(str(repo))}


def git_commit(repo_dir: str, message: str) -> dict:
    repo = Path(repo_dir).resolve()
    if not isinstance(message, str) or not message.strip():
        return {"ok": False, "error": "提交信息不能为空", "status": git_status(str(repo))}

    staged = _git(repo, ["diff", "--cached", "--quiet"])
    if staged.returncode == 0:
        _git(repo, ["add", "-u"])
        staged = _git(repo, ["diff", "--cached", "--quiet"])
    if staged.returncode == 0:
        return {"ok": False, "error": "没有可提交的改动", "status": git_status(str(repo))}

    res = _git(repo, ["commit", "-m", message])
    if res.returncode != 0:
        return {"ok": False, "error": (res.stderr or res.stdout).strip(), "status": git_status(str(repo))}
    rev = _git(repo, ["rev-parse", "--short", "HEAD"])
    commit_hash = rev.stdout.strip() if rev.returncode == 0 else ""
    return {"ok": True, "commit": commit_hash, "message": message, "status": git_status(str(repo))}


def git_branches(repo_dir: str) -> dict:
    repo = Path(repo_dir).resolve()
    cur = _git(repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    current = cur.stdout.strip() if cur.returncode == 0 else ""
    lst = _git(repo, ["for-each-ref", "--format=%(refname:short)", "refs/heads"])
    branches = [line.strip() for line in lst.stdout.splitlines() if line.strip()] if lst.returncode == 0 else []
    return {"ok": True, "current": current, "branches": branches}


def git_checkout(repo_dir: str, branch: str, create: bool = False) -> dict:
    repo = Path(repo_dir).resolve()
    valid = (
        isinstance(branch, str)
        and _BRANCH_RE.match(branch) is not None
        and ".." not in branch
        and not branch.endswith("/")
    )
    if not valid:
        err = f"非法分支名: {branch!r}"
        return {"ok": False, "error": err, "stderr": err, "status": git_status(str(repo))}

    args = ["checkout", "-b", branch] if create else ["checkout", branch]
    res = _git(repo, args)
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        return {"ok": False, "error": err, "stderr": res.stderr, "status": git_status(str(repo))}
    info = git_branches(str(repo))
    return {"ok": True, "current": branch, "branches": info["branches"], "status": git_status(str(repo))}


def run_clang_tidy(
    project_path: str,
    target: str | None = None,
    configuration: str = "Debug",
    sdk: str = "iphonesimulator",
    checks: str = "-*,bugprone-*,clang-analyzer-*,performance-*",
    max_files: int = 10,
    timeout: int = 240,
) -> dict:
    t0 = time.monotonic()
    ide_dir = str(Path(__file__).resolve().parent)
    if ide_dir not in sys.path:
        sys.path.insert(0, ide_dir)
    from compile_db import generate_compile_commands

    cc = generate_compile_commands(
        project_path,
        target=target,
        configuration=configuration,
        sdk=sdk,
        out_dir=None,
    )

    clang_tidy_exe = Path(__file__).resolve().parents[2] / "toolchain" / "llvm" / "bin" / "clang-tidy.exe"
    if not clang_tidy_exe.is_file():
        raise FileNotFoundError(str(clang_tidy_exe))

    if cc.get("ok") is False:
        raise RuntimeError(str(cc.get("error") or "generate_compile_commands failed"))

    cc_dir = str(cc["dir"])
    entries = cc.get("entries")
    if entries is None:
        cc_json = Path(cc_dir) / "compile_commands.json"
        if cc_json.is_file():
            try:
                entries = json.loads(cc_json.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                entries = None
    if entries is None:
        entries = [{"file": s, "directory": cc_dir} for s in (cc.get("sources") or [])]

    tasks: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in entries or []:
        raw_file = entry.get("file")
        if not raw_file:
            continue
        p = Path(raw_file)
        if not p.is_absolute():
            p = Path(entry.get("directory") or cc_dir) / p
        p = p.resolve()
        if p.suffix.lower() in _HEADER_EXTS:
            continue
        key = os.path.normcase(str(p))
        if key in seen:
            continue
        seen.add(key)
        tasks.append((str(p), str(entry.get("directory") or cc_dir)))

    limit = int(max_files)
    tasks = tasks[:limit] if limit > 0 else []
    files_checked = len(tasks)
    per_file_timeout = max(30, int(timeout) // max(1, files_checked))

    def _run_one(task: tuple[str, str]) -> list[dict]:
        file_path, work_dir = task
        cmd = [
            str(clang_tidy_exe),
            file_path,
            "-p=" + cc_dir,
            "--checks=" + checks,
            "--quiet",
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=per_file_timeout,
            )
            output = (proc.stdout or "") + "\n" + (proc.stderr or "")
        except (subprocess.TimeoutExpired, OSError):
            return []

        found: list[dict] = []
        for line in output.splitlines():
            m = _TIDY_RE.match(line.strip())
            if not m or m.group("sev") not in ("warning", "error"):
                continue
            raw_f = m.group("file").strip()
            fp = Path(raw_f)
            if not fp.is_absolute():
                cand = Path(work_dir) / fp
                fp = cand if cand.exists() else Path(raw_f)
            found.append({
                "file": str(fp.resolve()),
                "line": int(m.group("line")),
                "col": int(m.group("col")),
                "severity": m.group("sev"),
                "message": m.group("msg"),
                "check": m.group("check") or "",
            })
        return found

    collected: list[dict] = []
    if tasks:
        with ThreadPoolExecutor(max_workers=3) as pool:
            for batch in pool.map(_run_one, tasks):
                collected.extend(batch)

    issues: list[dict] = []
    seen_pos: set[tuple[str, int, int]] = set()
    for item in collected:
        k = (item["file"], item["line"], item["col"])
        if k in seen_pos:
            continue
        seen_pos.add(k)
        issues.append(item)

    return {
        "ok": True,
        "issues": issues,
        "count": len(issues),
        "files_checked": files_checked,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "command_hint": f"clang-tidy -p={cc_dir}",
    }


def _find_xcassets(project: Path) -> Path | None:
    for root, dirs, _files in os.walk(project):
        dirs[:] = sorted(d for d in dirs if d.lower() != "build")
        for d in sorted(dirs):
            if d.lower().endswith(".xcassets"):
                return Path(root) / d
    return None


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(payload, ensure_ascii=False, indent=2))


def generate_appicon(
    source_png: str,
    project_dir: str,
    asset_catalog: str | None = None,
    set_name: str = "AppIcon",
) -> dict:
    src = Path(source_png)
    if not src.is_file():
        raise FileNotFoundError(str(src))

    with Image.open(src) as im:
        img = im.convert("RGBA")
    if img.width != img.height:
        side = min(img.width, img.height)
        left = (img.width - side) // 2
        top = (img.height - side) // 2
        img = img.crop((left, top, left + side, top + side))

    project = Path(project_dir).resolve()
    root_info = {"info": {"author": "xcode", "version": 1}}

    if asset_catalog:
        xc = Path(asset_catalog)
        if not xc.is_absolute():
            xc = project / xc
        xcassets = xc.resolve()
    else:
        found = _find_xcassets(project)
        xcassets = found if found is not None else project / "Assets.xcassets"

    xcassets.mkdir(parents=True, exist_ok=True)
    root_contents = xcassets / "Contents.json"
    if not root_contents.exists():
        _write_json(root_contents, root_info)

    appiconset = xcassets / f"{set_name}.appiconset"
    appiconset.mkdir(parents=True, exist_ok=True)

    images_json: list[dict] = []
    out_images: list[dict] = []
    resample = Image.Resampling.LANCZOS
    for size, scale, idiom, px in _APPICON_SLOTS:
        fname = f"icon_{size}@{scale}.png"
        png_path = (appiconset / fname).resolve()
        img.resize((px, px), resample).save(str(png_path), format="PNG")
        images_json.append({"idiom": idiom, "size": size, "scale": scale, "filename": fname})
        out_images.append({
            "size": size,
            "scale": scale,
            "px": px,
            "idiom": idiom,
            "path": str(png_path),
        })

    contents_path = appiconset / "Contents.json"
    _write_json(contents_path, {"images": images_json, "info": {"author": "xcode", "version": 1}})

    return {
        "ok": True,
        "appiconset": str(appiconset),
        "xcassets": str(xcassets),
        "contents_json": str(contents_path),
        "count": len(out_images),
        "images": out_images,
    }
