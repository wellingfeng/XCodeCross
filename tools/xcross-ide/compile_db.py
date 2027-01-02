#!/usr/bin/env python3
"""Compile database (compile_commands.json) generator and project file/symbol index."""

from __future__ import annotations

import json
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any

_IDE_DIR = Path(__file__).resolve().parent
_XC_ROOT = _IDE_DIR.parent.parent
for _p in (str(_IDE_DIR), str(_XC_ROOT / "tools"), str(_XC_ROOT / "tools" / "xcross-proj"), str(_XC_ROOT / "tools" / "xcross-pack")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pbxproj_loader import PbxProjectGraph  # noqa: E402

LLVM_BIN = _XC_ROOT / "toolchain" / "llvm" / "bin"
CC_STATE_ROOT = _XC_ROOT / ".ultragamestudio" / "temp" / "ide_state" / "compile_db"

SOURCE_EXTS = {".m", ".mm", ".c", ".cc", ".cpp", ".cxx", ".metal", ".s"}
HEADER_EXTS = {".h", ".hpp", ".hh", ".hxx"}
SKIP_DIRS = {"build", ".git", ".svn", "node_modules", "DerivedData", "Pods", "__pycache__", ".build", "xc_build_sim"}


def normalize_xcodeproj(path: str | Path) -> Path:
    p = Path(path).resolve()
    if p.is_file() and p.name == "project.pbxproj":
        return p.parent
    if p.is_dir() and p.suffix == ".xcodeproj":
        return p
    if p.is_file() and p.suffix == ".pbxproj":
        return p.parent
    raise FileNotFoundError(f"Invalid xcodeproj path: {path}")


def _resource_dir() -> str | None:
    base = _XC_ROOT / "toolchain" / "llvm" / "lib" / "clang"
    if base.is_dir():
        for sub in sorted(base.iterdir()):
            if (sub / "include").is_dir():
                return str(sub)
    return None


def _clean_flag_list(flags: list[str]) -> list[str]:
    out: list[str] = []
    skip_next = False
    skip_flags_with_arg = {"-o", "-MF", "-MT", "-MQ", "-isysroot", "--sysroot", "-arch", "--target", "-target", "-resource-dir", "-x"}
    skip_exact = {"-c", "-S", "-E", "-MD", "-MMD", "-MM", "-M", "-fmodules", "-fmodules-transitive", "-fobjc-modules", "-fcxx-module"}
    skip_prefixes = ("-isysroot=", "--sysroot=", "--target=", "-target=", "-std=", "-fmodules-cache-path=", "-Winvalid")
    for tok in flags:
        tok = str(tok)
        if skip_next:
            skip_next = False
            continue
        if tok in skip_exact or tok.startswith(skip_prefixes):
            continue
        if tok in skip_flags_with_arg:
            skip_next = True
            continue
        out.append(tok)
    return out


def _lang_flags_for(is_cxx: bool, is_objc: bool, t: dict[str, Any]) -> list[str]:
    flags: list[str] = []
    if is_cxx:
        std = str(t.get("cxx_std") or "").strip()
        if std and std != "compiler-default":
            flags.append(f"-std={std}")
    elif t.get("c_std") and t["c_std"] != "compiler-default":
        flags.append(f"-std={str(t['c_std'])}")
    if is_objc and t.get("enable_arc", True):
        flags.append("-fobjc-arc")
    return flags


def _x_lang_for(ext: str) -> str:
    return {
        ".mm": "objective-c++",
        ".m": "objective-c",
        ".cpp": "c++", ".cc": "c++", ".cxx": "c++",
        ".c": "c",
    }.get(ext, "")


def _flags_cxx(t: dict[str, Any]) -> list[str]:
    return _clean_flag_list([str(x) for x in (t.get("other_cxxflags") or []) if str(x) != "$(inherited)"])


def _base_target_args(t: dict[str, Any], plan: dict[str, Any], sdk: str) -> tuple[str, list[str]]:
    units = t.get("compile_units") or []
    exts = {Path(u["file"]).suffix.lower() for u in units}
    has_cxx = bool(exts & {".cc", ".cpp", ".cxx", ".mm"})
    is_cxx = has_cxx or not (exts & {".c", ".m"})

    min_os = str(t.get("min_os") or "15.0")
    if sdk == "iphonesimulator":
        triple = f"arm64-apple-ios{min_os}-simulator"
    elif sdk == "iphoneos":
        triple = f"arm64-apple-ios{min_os}"
    else:
        triple = f"arm64-apple-macos{min_os}"

    compiler = str(LLVM_BIN / ("clang++.exe" if is_cxx else "clang.exe"))
    args: list[str] = [compiler, f"--target={triple}", "-isysroot", str(plan["profile"]["sdk_path"])]
    rdir = _resource_dir()
    if rdir:
        args.extend(["-resource-dir", rdir])
    args.extend(["-fblocks", "-fparse-all-comments"])
    opt = str(t.get("opt_level", "0")).strip()
    if opt:
        args.append(opt if opt.startswith("-O") else f"-O{opt}")
    args.append("-g")
    for d in t.get("defines") or []:
        ds = str(d)
        if ds and ds != "$(inherited)":
            args.append(ds if ds.startswith("-D") else f"-D{ds}")
    for inc in t.get("header_search_paths") or []:
        if inc and "$(inherited)" not in str(inc):
            args.extend(["-I", str(inc)])
    for fw in t.get("framework_search_paths") or []:
        if fw and "$(inherited)" not in str(fw):
            args.extend(["-F", str(fw)])
    args.extend(_clean_flag_list([str(x) for x in (t.get("other_cflags") or []) if str(x) != "$(inherited)"]))
    return compiler, args


def generate_compile_commands(
    xcodeproj: str,
    target: str | None = None,
    configuration: str = "Debug",
    sdk: str = "iphonesimulator",
    archs: list[str] | None = None,
    cli_overrides: dict[str, str] | None = None,
    out_dir: str | None = None,
) -> dict[str, Any]:
    t0 = time.time()
    xp = normalize_xcodeproj(xcodeproj)
    project_dir = xp.parent.resolve()
    graph = PbxProjectGraph(xp)

    build_dir = Path(out_dir) if out_dir else (CC_STATE_ROOT / f"{_slug(project_dir.name)}_{sdk}_{configuration}" / "build")
    build_dir.mkdir(parents=True, exist_ok=True)

    sdk_norm = {"ios": "iphoneos", "iossim": "iphonesimulator", "macos": "macosx"}.get(sdk.lower(), sdk.lower())
    overrides = dict(cli_overrides or {})
    if configuration.lower() == "debug":
        overrides.setdefault("GCC_OPTIMIZATION_LEVEL", "0")
        overrides.setdefault("GCC_GENERATE_DEBUGGING_SYMBOLS", "YES")
    overrides.setdefault("CLANG_ENABLE_MODULES", "NO")

    plan = graph.generate_build_plan(
        target_name=target,
        configuration=configuration,
        sdk=sdk_norm,
        archs=archs or ["arm64"],
        build_dir=build_dir,
        cli_overrides=overrides,
    )

    entries: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    all_units: list[tuple[Path, dict[str, Any], dict[str, Any]]] = []

    for t in plan["targets"]:
        _, t_args = _base_target_args(t, plan, sdk_norm)
        for u in t.get("compile_units") or []:
            src = Path(u["file"]).resolve()
            ext = src.suffix.lower()
            if ext == ".metal" or ext not in SOURCE_EXTS or not src.exists():
                continue
            key = str(src).lower()
            all_units.append((src, u, t))
            if key in seen_files:
                continue
            seen_files.add(key)
            is_cxx = ext in (".mm", ".cpp", ".cc", ".cxx")
            is_objc = ext in (".m", ".mm")
            args = list(t_args)
            args[0] = str(LLVM_BIN / ("clang++.exe" if is_cxx else "clang.exe"))
            if ext != ".s":
                args.extend(_lang_flags_for(is_cxx, is_objc, t))
            extra = _clean_flag_list(shlex.split(str(u.get("compiler_flags") or ""), posix=True)) if u.get("compiler_flags") else []
            args.extend(extra)
            if is_cxx:
                args.extend(_flags_cxx(t))
            x_lang = _x_lang_for(ext)
            if x_lang and ext != ".s":
                args.extend(["-x", x_lang])
            args.append(str(src))
            entries.append({"directory": str(project_dir), "file": str(src), "arguments": args})

    # Header entries so clangd resolves standalone header open/completion
    headers: list[str] = []
    fallback_base: list[str] | None = None
    fallback_t: dict[str, Any] | None = None
    for t in plan["targets"]:
        _, cand = _base_target_args(t, plan, sdk_norm)
        if fallback_base is None or t["kind"] == "application":
            fallback_base = cand
            fallback_t = t
            if t["kind"] == "application":
                break
    is_cxx_proj = any(p.suffix.lower() in (".mm", ".cpp", ".cc", ".cxx") for p, _, _ in all_units)
    is_objc_proj = any(p.suffix.lower() in (".m", ".mm") for p, _, _ in all_units)
    if is_cxx_proj and is_objc_proj:
        hdr_x = "objective-c++-header"
    elif is_cxx_proj:
        hdr_x = "c++-header"
    elif is_objc_proj:
        hdr_x = "objective-c-header"
    else:
        hdr_x = "c-header"

    for p in iter_project_files(project_dir):
        if p.suffix.lower() not in HEADER_EXTS:
            continue
        headers.append(str(p))
        key = str(p).lower()
        if key in seen_files or not fallback_base:
            continue
        seen_files.add(key)
        args = list(fallback_base)
        args[0] = str(LLVM_BIN / ("clang++.exe" if is_cxx_proj else "clang.exe"))
        args.extend(_lang_flags_for(is_cxx_proj, hdr_x.startswith("objective-c"), fallback_t or {}))
        args.extend(["-x", hdr_x, str(p)])
        entries.append({"directory": str(project_dir), "file": str(p), "arguments": args})

    cc_dir = Path(out_dir) if out_dir else build_dir.parent
    cc_dir.mkdir(parents=True, exist_ok=True)
    cc_file = cc_dir / "compile_commands.json"
    cc_file.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")

    # Locate root_target's bundle id and executable
    apps = []
    root_t = None
    for t in plan["targets"]:
        if t["name"] == plan.get("root_target"):
            root_t = t
        if t.get("kind") == "application":
            apps.append({
                "target": t["name"],
                "bundle_id": t.get("bundle_id") or "",
                "executable_name": t.get("executable_name") or t["name"],
                "output_path": t.get("output_path") or "",
                "built_products_dir": t.get("built_products_dir") or "",
                "min_os": t.get("min_os"),
                "info_plist": t.get("info_plist") or "",
            })
    if root_t and not any(a["target"] == root_t["name"] for a in apps):
        apps.insert(0, {
            "target": root_t["name"], "bundle_id": root_t.get("bundle_id") or "",
            "executable_name": root_t.get("executable_name") or root_t["name"],
            "output_path": root_t.get("output_path") or "",
            "built_products_dir": root_t.get("built_products_dir") or "",
        })

    return {
        "ok": True,
        "dir": str(cc_dir),
        "file": str(cc_file),
        "count": len(entries),
        "sdk": sdk_norm,
        "configuration": configuration,
        "target": target,
        "platform": plan.get("platform"),
        "sysroot": plan["profile"]["sdk_path"],
        "sdk_version": plan["profile"].get("sdk_version"),
        "sources": [str(p) for p, _, _ in all_units],
        "headers": headers,
        "all_files": [str(p) for p in iter_project_files(project_dir)],
        "apps": apps,
        "elapsed_ms": int((time.time() - t0) * 1000),
    }


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", s).strip("_") or "project"


def iter_project_files(project_dir: Path, max_files: int = 5000) -> list[Path]:
    out: list[Path] = []
    stack = [Path(project_dir)]
    while stack and len(out) < max_files:
        d = stack.pop()
        try:
            items = sorted(d.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            continue
        for it in items:
            if it.is_dir():
                if it.name in SKIP_DIRS or it.name.endswith(".xcodeproj") or it.name.endswith(".xcworkspace"):
                    continue
                if it.suffix in (".app", ".dSYM", ".framework"):
                    continue
                stack.append(it)
            elif it.is_file():
                if it.name.endswith(".pbxproj") or it.suffix.lower() in (
                    SOURCE_EXTS | HEADER_EXTS | {".swift", ".plist", ".storyboard", ".xib", ".entitlements", ".json", ".xcconfig", ".py", ".sh", ".s", ".c", ".m", ".mm"}
                ) or it.suffix.lower() == ".xcassets":
                    out.append(it.resolve())
    return out


def find_companion(file_path: str, project_dir: str | None = None) -> str | None:
    p = Path(file_path).resolve()
    ext = p.suffix.lower()
    stem = p.stem
    base_dir = Path(project_dir).resolve() if project_dir else p.parent
    cands: list[Path] = []
    for f in iter_project_files(base_dir):
        if f.stem != stem:
            continue
        e = f.suffix.lower()
        if ext in (".h", ".hpp", ".hh") and e in (".m", ".mm", ".c", ".cpp", ".cc", ".cxx"):
            score = 0 if e in (".mm", ".m") == (e == ".mm" and _project_prefers_mm(base_dir)) else 1
            cands.append(f)
        elif ext in (".m", ".mm", ".c", ".cpp", ".cc", ".cxx") and e in (".h", ".hpp"):
            cands.append(f)
    if cands:
        return str(sorted(cands, key=lambda x: (0 if x.parent == p.parent else 1, len(str(x))))[0])
    return None


def _project_prefers_mm(d: Path) -> bool:
    return True


_RE_SYM = re.compile(
    r"^\s*(?:@(?:interface|implementation|protocol)\s+([A-Za-z_]\w*)|(?:[-+]\s*\([^)]*\)\s*)([A-Za-z_]\w*)|(?:[A-Za-z_][\w:<>,\s\*&]*?)\s+([A-Za-z_]\w*)\s*\([^;{}]*\)\s*(?:\{|$)|(?:class|struct|enum|namespace)\s+([A-Za-z_]\w*))"
)


def project_symbols(project_dir: str, query: str = "", limit: int = 80) -> list[dict[str, Any]]:
    q = (query or "").lower().strip()
    out: list[dict[str, Any]] = []
    for p in iter_project_files(Path(project_dir)):
        if p.suffix.lower() not in SOURCE_EXTS | HEADER_EXTS:
            continue
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for idx, ln in enumerate(lines, start=1):
            m = _RE_SYM.match(ln)
            if not m:
                continue
            name = next((g for g in m.groups() if g), None)
            if not name:
                continue
            if q and q not in name.lower():
                continue
            out.append({"name": name, "file": str(p), "line": idx, "preview": ln.strip()[:120]})
            if len(out) >= limit:
                return out
    return out
