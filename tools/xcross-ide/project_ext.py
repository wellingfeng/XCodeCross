#!/usr/bin/env python3
"""Project mutation helpers for XCodeCross IDE (.pbxproj, Info.plist, entitlements)."""

from __future__ import annotations

import os
import plistlib
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable

_IDE_DIR = Path(__file__).resolve().parent
_TOOLS_DIR = _IDE_DIR.parent
_PROJ_DIR = _TOOLS_DIR / "xcross-proj"
for _p in (str(_PROJ_DIR), str(_TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from openstep_plist import load_plist, loads_openstep  # noqa: E402

try:
    from pbxproj_loader import PbxProjectGraph  # noqa: E402
except Exception:
    PbxProjectGraph = None  # type: ignore

_BACKUP_ROOT = Path(__file__).resolve().parents[2] / ".ultragamestudio" / "temp"
_OID_FULL_RE = re.compile(r"^[0-9A-Fa-f]{24}$")
_OID_FIND_RE = re.compile(r"[0-9A-Fa-f]{24}")
_BARE_STR_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_]+$")

_FILE_TYPES = {
    ".m": "sourcecode.c.objc",
    ".mm": "sourcecode.cpp.objcpp",
    ".cpp": "sourcecode.cpp.cpp",
    ".cc": "sourcecode.cpp.cpp",
    ".cxx": "sourcecode.cpp.cpp",
    ".c": "sourcecode.c.c",
    ".h": "sourcecode.c.h",
    ".hh": "sourcecode.c.h",
    ".hpp": "sourcecode.cpp.h",
    ".hxx": "sourcecode.cpp.h",
    ".swift": "sourcecode.swift",
    ".framework": "wrapper.framework",
    ".a": "archive.ar",
    ".plist": "text.plist.xml",
    ".storyboard": "file.storyboard",
    ".xib": "file.xib",
    ".xcassets": "folder.assetcatalog",
    ".metal": "sourcecode.metal",
    ".dylib": "compiled.mach-o.dylib",
    ".xcframework": "wrapper.xcframework",
    ".tbd": "sourcecode.text-based-dylib-definition",
    ".json": "text.json",
    ".png": "image.png",
    ".jpg": "image.jpeg",
    ".jpeg": "image.jpeg",
    ".txt": "text",
    ".xml": "text.xml",
    ".entitlements": "text.plist.entitlements",
}

_SOURCE_EXTS = {".m", ".mm", ".c", ".cpp", ".cc", ".cxx", ".metal", ".swift", ".s"}
_FRAMEWORK_EXTS = {".framework", ".a", ".dylib", ".xcframework", ".tbd"}
_RESOURCE_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".icns",
    ".json", ".storyboard", ".xib", ".xcassets", ".strings", ".stringsdict",
    ".mp4", ".mov", ".m4v", ".mp3", ".wav", ".aac", ".caf", ".ttf", ".otf",
}
_HEADER_EXTS = {".h", ".hh", ".hpp", ".hxx", ".pch"}

_PHASE_KIND_MAP = {
    "sources": ("PBXSourcesBuildPhase", "Sources"),
    "frameworks": ("PBXFrameworksBuildPhase", "Frameworks"),
    "resources": ("PBXResourcesBuildPhase", "Resources"),
    "pbxsourcesbuildphase": ("PBXSourcesBuildPhase", "Sources"),
    "pbxframeworksbuildphase": ("PBXFrameworksBuildPhase", "Frameworks"),
    "pbxresourcesbuildphase": ("PBXResourcesBuildPhase", "Resources"),
}

_LOCAL_REF_KEYS = {
    "fileRef", "productReference", "mainGroup", "buildConfigurationList",
    "baseConfigurationReference", "target", "targetProxy", "containerPortal",
    "remoteRef", "ProjectRef", "ProductGroup", "currentVersion",
}
_LOCAL_REF_LIST_KEYS = {
    "children", "files", "buildPhases", "dependencies", "targets",
    "buildConfigurations", "fileSystemSynchronizedGroups", "exceptions",
}
_NON_REF_VALUE_KEYS = {"name", "path", "productName", "sourceTree", "isa", "shellScript"}


def _resolve_pbx(xcodeproj: str | os.PathLike[str]) -> tuple[Path, Path]:
    p = Path(xcodeproj).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    p = p.resolve()
    if p.is_dir():
        if p.suffix.lower() == ".xcodeproj":
            pbx = p / "project.pbxproj"
            project_dir = p.parent
        elif (p / "project.pbxproj").is_file():
            pbx = p / "project.pbxproj"
            project_dir = p.parent if p.parent.suffix.lower() == ".xcodeproj" else p
        else:
            projs = sorted(p.glob("*.xcodeproj"))
            if not projs:
                raise FileNotFoundError(f"No .xcodeproj or project.pbxproj found in {p}")
            pbx = projs[0] / "project.pbxproj"
            project_dir = p
    else:
        if p.suffix.lower() != ".pbxproj" and p.name != "project.pbxproj":
            raise FileNotFoundError(f"Not a .xcodeproj directory or .pbxproj file: {p}")
        pbx = p
        project_dir = pbx.parent.parent if pbx.parent.suffix.lower() == ".xcodeproj" else pbx.parent
    if not pbx.is_file():
        raise FileNotFoundError(f"project.pbxproj not found: {pbx}")
    return pbx.resolve(), project_dir.resolve()


def _quote_pbx(s: str) -> str:
    esc = (
        str(s)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{esc}"'


def _pbx_string(s: str) -> str:
    s = str(s)
    if s and _BARE_STR_RE.fullmatch(s) and "//" not in s and "/*" not in s:
        return s
    return _quote_pbx(s)


def _pbx_key(k: str) -> str:
    return k if _BARE_KEY_RE.fullmatch(k) else _quote_pbx(k)


def _unquote_token(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        return str(loads_openstep(raw))
    return raw


def _skip_comment(text: str, i: int) -> int | None:
    if text[i] != "/" or i + 1 >= len(text):
        return None
    nxt = text[i + 1]
    if nxt == "*":
        end = text.find("*/", i + 2)
        if end < 0:
            raise ValueError("Unterminated block comment")
        return end + 2
    if nxt == "/":
        end = text.find("\n", i + 2)
        return len(text) if end < 0 else end
    return None


def _skip_string_or_comment(text: str, i: int) -> int | None:
    if text[i] == '"':
        j = i + 1
        n = len(text)
        while j < n:
            c = text[j]
            if c == "\\":
                j += 2
                continue
            if c == '"':
                return j + 1
            j += 1
        raise ValueError("Unterminated quoted string")
    return _skip_comment(text, i)


def _skip_ws_comments(text: str, i: int, limit: int) -> int:
    while i < limit:
        ch = text[i]
        if ch in " \t\r\n\f\v":
            i += 1
            continue
        if ch == "/":
            j = _skip_comment(text, i)
            if j is not None:
                i = j
                continue
        break
    return i


def _find_matching(text: str, open_pos: int) -> int:
    pairs = {"{": "}", "(": ")", "[": "]"}
    stack = [pairs[text[open_pos]]]
    i = open_pos + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"' or ch == "/":
            j = _skip_string_or_comment(text, i)
            if j is not None:
                i = j
                continue
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in ("}", ")", "]"):
            if not stack or stack[-1] != ch:
                raise ValueError(f"Mismatched bracket {ch!r} at offset {i}")
            stack.pop()
            if not stack:
                return i
        i += 1
    raise ValueError(f"Unclosed bracket starting at offset {open_pos}")


def _find_object_span(text: str, oid: str) -> dict[str, int]:
    pat = re.compile(
        rf"(?m)^([ \t]*){re.escape(oid)}[ \t]*(?:/\*[^\n]*?\*/[ \t]*)?=[ \t]*\{{"
    )
    m = pat.search(text)
    if m is None:
        loose = re.compile(
            rf"(?<![0-9A-Za-z]){re.escape(oid)}[ \t]*(?:/\*[^\n]*?\*/[ \t]*)?=[ \t]*\{{"
        )
        for cand in loose.finditer(text):
            prefix = text[: cand.start()].rstrip(" \t\r\n")
            if not prefix or prefix[-1] in "{;}":
                m = cand
                break
    if m is None:
        raise ValueError(f"Object {oid} not found in project.pbxproj")
    open_pos = m.end() - 1
    close_pos = _find_matching(text, open_pos)
    p = close_pos + 1
    while p < len(text) and text[p] in " \t":
        p += 1
    if p >= len(text) or text[p] != ";":
        raise ValueError(f"Object {oid} is not terminated by closing brace and semicolon")
    semi_end = p + 1
    q = semi_end
    while q < len(text) and text[q] in " \t":
        q += 1
    line_end = q + 1 if q < len(text) and text[q] == "\n" else semi_end
    line_start = text.rfind("\n", 0, m.start()) + 1
    return {
        "start": line_start,
        "end": line_end,
        "oid_pos": m.start() + len(m.group(1)),
        "semi_end": semi_end,
        "open": open_pos,
        "close": close_pos,
    }


def _iter_dict_entries(text: str, open_pos: int, close_pos: int):
    pos = open_pos + 1
    while True:
        pos = _skip_ws_comments(text, pos, close_pos)
        if pos >= close_pos:
            break
        if text[pos] == ",":
            pos += 1
            continue
        if text[pos] == '"':
            key_start = pos
            kend = _skip_string_or_comment(text, pos)
            raw_key = text[pos:kend]
        else:
            key_start = pos
            while pos < close_pos and text[pos] not in ' \t\r\n=;(){}<>"':
                if text[pos] == "/" and pos + 1 < close_pos and text[pos + 1] in "/*":
                    break
                pos += 1
            kend = pos
            raw_key = text[key_start:kend]
        if not raw_key:
            break
        key_str = _unquote_token(raw_key)
        p = _skip_ws_comments(text, kend, close_pos)
        if p >= close_pos or text[p] != "=":
            if p < close_pos and text[p] == ",":
                pos = p + 1
                continue
            raise ValueError(f"Expected '=' after key {key_str!r} in pbxproj dictionary")
        val_start = _skip_ws_comments(text, p + 1, close_pos)
        stack: list[str] = []
        close_for = {"(": ")", "{": "}", "[": "]"}
        v = val_start
        semi = -1
        while v < close_pos:
            ch = text[v]
            if ch == '"' or ch == "/":
                j = _skip_string_or_comment(text, v)
                if j is not None:
                    v = j
                    continue
            if ch in close_for:
                stack.append(close_for[ch])
            elif ch in (")", "}", "]"):
                if stack and stack[-1] == ch:
                    stack.pop()
            elif ch == ";" and not stack:
                semi = v
                break
            v += 1
        if semi >= 0:
            val_end = semi
            entry_end = semi + 1
        else:
            val_end = val_start
            while val_end < close_pos:
                val_end += 1
            while val_end > val_start and text[val_end - 1] in " \t\r\n":
                val_end -= 1
            entry_end = close_pos
        ls = text.rfind("\n", 0, key_start) + 1
        after = entry_end
        while after < len(text) and text[after] in " \t":
            after += 1
        has_nl = after < len(text) and text[after] == "\n"
        line_end = after + 1 if has_nl else entry_end
        own_line = (text[ls:key_start].strip() == "") and has_nl
        yield {
            "key": key_str,
            "key_start": key_start,
            "val_start": val_start,
            "val_end": val_end,
            "end": entry_end,
            "line_start": ls,
            "line_end": line_end,
            "own_line": own_line,
        }
        pos = entry_end


def _find_dict_entry(text: str, key: str, open_pos: int, close_pos: int) -> dict[str, Any] | None:
    for entry in _iter_dict_entries(text, open_pos, close_pos):
        if entry["key"] == key:
            return entry
    return None


def _line_indent_at(text: str, pos: int) -> str:
    ls = text.rfind("\n", 0, pos) + 1
    m = re.match(r"[ \t]*", text[ls:])
    return m.group(0) if m else ""


def _entry_delete_span(text: str, entry: dict[str, Any]) -> tuple[int, int]:
    if entry["own_line"]:
        return entry["line_start"], entry["line_end"]
    end = entry["end"]
    while end < len(text) and text[end] in " \t":
        end += 1
    return entry["key_start"], end


def _insert_dict_entry(text: str, open_b: int, close_b: int, key: str, value_text: str) -> str:
    close_indent = _line_indent_at(text, close_b)
    first = next(_iter_dict_entries(text, open_b, close_b), None)
    if first is not None and first["own_line"]:
        key_indent = _line_indent_at(text, first["key_start"])
    else:
        key_indent = close_indent + "\t"
    stmt = f"{_pbx_key(key)} = {value_text};"
    ls = text.rfind("\n", 0, close_b) + 1
    if text[ls:close_b].strip() == "":
        return text[:ls] + f"{key_indent}{stmt}\n" + text[ls:]
    return text[:close_b] + f"\n{key_indent}{stmt}\n{close_indent}" + text[close_b:]


def _mask_comments(s: str) -> str:
    out = list(s)
    i = 0
    n = len(s)
    while i < n:
        if s[i] == '"':
            j = _skip_string_or_comment(s, i) or (i + 1)
            i = j
            continue
        j = _skip_comment(s, i)
        if j is not None:
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
            continue
        i += 1
    return "".join(out)


def _extract_list_items(inner: str) -> tuple[list[str], dict[str, str | None]]:
    segs: list[str] = []
    start = 0
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == '"' or ch == "/":
            j = _skip_string_or_comment(inner, i)
            if j is not None:
                i = j
                continue
        if ch == ",":
            segs.append(inner[start:i])
            start = i + 1
        i += 1
    segs.append(inner[start:])

    oids: list[str] = []
    comments: dict[str, str | None] = {}
    for seg in segs:
        masked = _mask_comments(seg)
        m = _OID_FIND_RE.search(masked)
        if not m:
            continue
        oid = seg[m.start():m.end()]
        cmatches = list(re.finditer(r"/\*(.*?)\*/", seg, re.S))
        cmt = cmatches[-1].group(1).strip() if cmatches else None
        oids.append(oid)
        if oid not in comments or comments[oid] is None:
            comments[oid] = cmt
    return oids, comments


def _entry_with_comment(oid: str, comments: dict[str, str | None]) -> str:
    cmt = comments.get(oid)
    if cmt:
        clean = str(cmt).replace("*/", "* /").replace("\n", " ")
        return f"{oid} /* {clean} */"
    return oid


def _serialize_list(
    text: str,
    op: int,
    cp: int,
    oids: list[str],
    comments: dict[str, str | None],
) -> str:
    inner = text[op + 1:cp]
    span = text[op:cp + 1]
    entries = [_entry_with_comment(oid, comments) for oid in oids]
    if "\n" not in span:
        if not entries:
            return "()"
        trailing = "," if inner.rstrip().endswith(",") else ""
        return "(" + ", ".join(entries) + trailing + ")"
    close_indent = _line_indent_at(text, cp)
    m = re.search(r"(?m)^([ \t]+)[0-9A-Fa-f]{24}\b", inner)
    item_indent = m.group(1) if m else close_indent + "\t"
    body = "".join(f"{item_indent}{e},\n" for e in entries)
    return "(\n" + body + close_indent + ")"


def _serialize_new_list(
    oids: list[str],
    comments: dict[str, str | None],
    close_indent: str,
) -> str:
    if not oids:
        return "()"
    item_indent = close_indent + "\t"
    body = "".join(f"{item_indent}{_entry_with_comment(oid, comments)},\n" for oid in oids)
    return "(\n" + body + close_indent + ")"


def _set_oid_list(
    text: str,
    obj_oid: str,
    field_name: str,
    new_oids: list[str],
    extra_comments: dict[str, str | None] | None = None,
) -> str:
    s = _find_object_span(text, obj_oid)
    e = _find_dict_entry(text, field_name, s["open"], s["close"])
    comments: dict[str, str | None] = {}
    if e is not None and e["val_start"] < len(text) and text[e["val_start"]] == "(":
        op = e["val_start"]
        cp = _find_matching(text, op)
        _, comments = _extract_list_items(text[op + 1:cp])
        if extra_comments:
            for k, v in extra_comments.items():
                if v is not None:
                    comments[k] = v
        repl = _serialize_list(text, op, cp, new_oids, comments)
        return text[:op] + repl + text[cp + 1:]
    if extra_comments:
        for k, v in extra_comments.items():
            if v is not None:
                comments[k] = v
    close_indent = _line_indent_at(text, s["close"])
    field_indent = close_indent + "\t"
    lit = _serialize_new_list(new_oids, comments, field_indent)
    return _insert_dict_entry(text, s["open"], s["close"], field_name, lit)


def _get_oid_list(text: str, obj_oid: str, field_name: str) -> list[str]:
    s = _find_object_span(text, obj_oid)
    e = _find_dict_entry(text, field_name, s["open"], s["close"])
    if e is None or text[e["val_start"]] != "(":
        return []
    op = e["val_start"]
    cp = _find_matching(text, op)
    oids, _ = _extract_list_items(text[op + 1:cp])
    return oids


def _remove_object_blocks(text: str, oids: list[str] | set[str]) -> str:
    spans: list[tuple[int, int]] = []
    for oid in dict.fromkeys(oids):
        try:
            s = _find_object_span(text, oid)
        except ValueError:
            continue
        spans.append((s["start"], s["end"]))
    spans.sort(key=lambda x: x[0], reverse=True)
    for a, b in spans:
        text = text[:a] + text[b:]
    return text


def _insert_object_into_section(
    text: str,
    section_name: str,
    block_str: str,
    default_indent: str = "\t\t",
) -> str:
    begin_pat = re.compile(
        r"/\*[ \t]*Begin[ \t]+" + re.escape(section_name) + r"[ \t]+section[ \t]*\*/"
    )
    end_pat = re.compile(
        r"/\*[ \t]*End[ \t]+" + re.escape(section_name) + r"[ \t]+section[ \t]*\*/"
    )
    bm = begin_pat.search(text)
    if bm is not None:
        em = end_pat.search(text, bm.end())
        if em is None:
            raise ValueError(f"Section {section_name} has no End marker")
        m = re.search(r"(?m)^([ \t]+)[0-9A-Fa-f]{24}\b", text[bm.end():em.start()])
        sec_indent = m.group(1) if m else default_indent
        indented = "\n".join((sec_indent + ln) if ln else "" for ln in block_str.split("\n"))
        ls = text.rfind("\n", 0, em.start()) + 1
        if text[ls:em.start()].strip() == "":
            return text[:ls] + indented + "\n" + text[ls:]
        return text[:em.start()] + indented + "\n" + text[em.start():]

    om = re.search(r"(?m)^[ \t]*objects[ \t]*=[ \t]*\{", text) or re.search(
        r"\bobjects\s*=\s*\{", text
    )
    if om is None:
        raise ValueError("Cannot locate objects dictionary in project.pbxproj")
    op = om.end() - 1
    cp = _find_matching(text, op)
    close_indent = _line_indent_at(text, cp)
    indented = "\n".join(
        (default_indent + ln) if ln else "" for ln in block_str.split("\n")
    )
    sec_txt = (
        f"/* Begin {section_name} section */\n"
        + indented
        + f"\n/* End {section_name} section */\n\n"
    )
    ls = text.rfind("\n", 0, cp) + 1
    if text[ls:cp].strip() == "":
        return text[:ls] + sec_txt + text[ls:]
    return text[:cp] + "\n" + sec_txt + close_indent + text[cp:]


def _new_oid(existing_text: str = "") -> str:
    while True:
        oid = uuid.uuid4().hex[:24].upper()
        if oid not in existing_text:
            return oid


def _set_simple_field(
    text: str, obj_oid: str, field_name: str, value_text: str
) -> str:
    s = _find_object_span(text, obj_oid)
    e = _find_dict_entry(text, field_name, s["open"], s["close"])
    if e is not None:
        return text[:e["val_start"]] + value_text + text[e["val_end"]:]
    return _insert_dict_entry(text, s["open"], s["close"], field_name, value_text)


def _collect_dangling(objects: dict[str, Any]) -> set[tuple[str, str, str]]:
    bad: set[tuple[str, str, str]] = set()
    if not isinstance(objects, dict):
        return bad
    for oid, obj in objects.items():
        if not isinstance(obj, dict):
            continue
        for k, v in obj.items():
            if k in _LOCAL_REF_KEYS and isinstance(v, str) and _OID_FULL_RE.match(v):
                if v not in objects:
                    bad.add((str(oid), k, v))
            elif k in _LOCAL_REF_LIST_KEYS and isinstance(v, list):
                for item in v:
                    if isinstance(item, str) and _OID_FULL_RE.match(item) and item not in objects:
                        bad.add((str(oid), k, item))
            elif k == "projectReferences" and isinstance(v, list):
                for item in v:
                    if isinstance(item, dict):
                        for sk in ("ProjectRef", "ProductGroup"):
                            sv = item.get(sk)
                            if isinstance(sv, str) and _OID_FULL_RE.match(sv) and sv not in objects:
                                bad.add((str(oid), sk, sv))
    return bad


def _find_refs_to_ids(objects: dict[str, Any], target_ids: set[str]) -> list[tuple[str, str, str]]:
    hits: list[tuple[str, str, str]] = []
    if not target_ids:
        return hits

    def walk(node: Any, field: str, src: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k not in _NON_REF_VALUE_KEYS:
                    walk(v, k, src)
        elif isinstance(node, list):
            for item in node:
                walk(item, field, src)
        elif isinstance(node, str) and node in target_ids:
            hits.append((src, field, node))

    for oid, obj in objects.items():
        walk(obj, "", str(oid))
    return hits


def _verify_candidate(
    pbx_path: Path,
    out_bytes: bytes,
    orig_obj_ids: set[str],
    orig_dangling: set[tuple[str, str, str]],
) -> None:
    verify_path = pbx_path.with_suffix(".tmp_verify.pbxproj")
    try:
        verify_path.write_bytes(out_bytes)
        try:
            parsed = load_plist(verify_path)
        except Exception as exc:
            raise ValueError(f"load_plist failed on edited pbxproj: {exc}") from exc
        if not isinstance(parsed, dict) or not isinstance(parsed.get("objects"), dict):
            raise ValueError("Edited pbxproj does not contain an objects dictionary")
        objects = parsed["objects"]
        root_id = parsed.get("rootObject")
        if not root_id or root_id not in objects:
            raise ValueError("Edited pbxproj rootObject is missing from objects")

        if PbxProjectGraph is not None:
            try:
                graph = PbxProjectGraph(verify_path)
            except Exception as exc:
                raise ValueError(f"PbxProjectGraph failed to load edited pbxproj: {exc}") from exc
            if graph.root_id not in graph.objects or not graph.project_obj:
                raise ValueError("PbxProjectGraph loaded incomplete project graph")
            objects = graph.objects

        removed_ids = orig_obj_ids - set(objects.keys())
        refs_to_removed = _find_refs_to_ids(objects, removed_ids)
        if refs_to_removed:
            raise ValueError(f"Edited pbxproj has dangling references to deleted OIDs: {refs_to_removed[:5]}")
        new_dangling = _collect_dangling(objects) - orig_dangling
        if new_dangling:
            raise ValueError(f"Edited pbxproj introduces dangling object references: {sorted(new_dangling)[:5]}")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"pbxproj validation failed: {exc}") from exc
    finally:
        try:
            if verify_path.exists():
                verify_path.unlink()
        except OSError:
            pass


def _transact(pbx_path: Path, edit_fn: Callable[[str], Any]) -> Any:
    pbx_path = Path(pbx_path)
    raw = pbx_path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    eol = "\r\n" if b"\r\n" in raw else "\n"
    orig_str = raw.decode("utf-8-sig" if bom else "utf-8")
    orig_lf = orig_str.replace("\r\n", "\n").replace("\r", "\n")

    orig_parsed = load_plist(pbx_path)
    orig_objects = orig_parsed.get("objects", {}) if isinstance(orig_parsed, dict) else {}
    orig_obj_ids = set(orig_objects.keys())
    orig_dangling = _collect_dangling(orig_objects)

    edited = edit_fn(orig_lf)
    if isinstance(edited, tuple) and len(edited) == 2 and isinstance(edited[0], str):
        new_lf, result = edited
    else:
        new_lf, result = edited, None
    if not isinstance(new_lf, str):
        raise ValueError("pbxproj edit function did not return text")

    out_text = new_lf.replace("\n", eol) if eol != "\n" else new_lf
    out_bytes = out_text.encode("utf-8")
    if bom:
        out_bytes = b"\xef\xbb\xbf" + out_bytes

    _verify_candidate(pbx_path, out_bytes, orig_obj_ids, orig_dangling)
    if out_bytes == raw:
        return result

    proj_name = pbx_path.parent.stem if pbx_path.parent.suffix.lower() == ".xcodeproj" else pbx_path.stem
    bdir = _BACKUP_ROOT / "pbx_backups"
    bdir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    bfile = bdir / f"{proj_name}_{ts}_{uuid.uuid4().hex[:6]}.pbxproj"
    bfile.write_bytes(raw)

    tmp_out = pbx_path.with_name(pbx_path.name + f".{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_out.write_bytes(out_bytes)
        os.replace(tmp_out, pbx_path)
    finally:
        try:
            if tmp_out.exists():
                tmp_out.unlink()
        except OSError:
            pass
    return result


def _objects_from_text(text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    data = loads_openstep(text)
    if not isinstance(data, dict) or not isinstance(data.get("objects"), dict):
        raise ValueError("Invalid pbxproj structure")
    objects = data["objects"]
    project_obj = objects.get(data.get("rootObject")) or {}
    return objects, project_obj


def _build_parent_map(objects: dict[str, Any]) -> dict[str, str]:
    pm: dict[str, str] = {}
    for oid, obj in objects.items():
        if isinstance(obj, dict) and obj.get("isa") in (
            "PBXGroup", "PBXVariantGroup", "PBXFileSystemSynchronizedRootGroup"
        ):
            for cid in obj.get("children") or []:
                if isinstance(cid, str):
                    pm[cid] = oid
    return pm


def _resolve_node_path(
    objects: dict[str, Any],
    pm: dict[str, str],
    project_dir: Path,
    oid: str,
) -> Path:
    node = objects.get(oid) or {}
    source_tree = str(node.get("sourceTree") or "<group>")
    rel_path = str(node.get("path") or "").replace("\\", "/")
    if source_tree == "<absolute>":
        return Path(rel_path)
    if source_tree in ("SOURCE_ROOT", "PROJECT_DIR"):
        return (project_dir / rel_path).resolve()
    if source_tree == "BUILT_PRODUCTS_DIR":
        return (project_dir / "build" / rel_path).resolve()
    if source_tree == "SDKROOT":
        return (Path(".") / rel_path).resolve()
    if source_tree == "DEVELOPER_DIR":
        return Path(rel_path)

    segments: list[str] = []
    cur: str | None = oid
    base_dir = project_dir
    guard = 0
    while cur and guard < 64:
        guard += 1
        cnode = objects.get(cur) or {}
        p = str(cnode.get("path") or "").replace("\\", "/")
        st = str(cnode.get("sourceTree") or "<group>")
        if p:
            segments.append(p)
        if st == "<absolute>":
            base_dir = Path("/")
            break
        if st in ("SOURCE_ROOT", "PROJECT_DIR"):
            base_dir = project_dir
            break
        if st == "BUILT_PRODUCTS_DIR":
            base_dir = project_dir / "build"
            break
        if st == "SDKROOT":
            base_dir = Path(".")
            break
        cur = pm.get(cur)

    segments.reverse()
    if not segments:
        return base_dir.resolve()
    joined = Path(segments[0])
    for s in segments[1:]:
        joined = joined / s
    if joined.is_absolute():
        return joined
    return (base_dir / joined).resolve()


def _phase_for(ext: str, phase: str) -> tuple[str, str] | None:
    p = (phase or "auto").strip().lower()
    if p == "none":
        return None
    if p in _PHASE_KIND_MAP:
        return _PHASE_KIND_MAP[p]
    if p != "auto":
        raise ValueError(f"Unsupported build phase: {phase}")
    e = ext.lower()
    if e in _SOURCE_EXTS:
        return ("PBXSourcesBuildPhase", "Sources")
    if e in _FRAMEWORK_EXTS:
        return ("PBXFrameworksBuildPhase", "Frameworks")
    if e in _RESOURCE_EXTS:
        return ("PBXResourcesBuildPhase", "Resources")
    return None


def _default_phase_for_file(ext: str) -> tuple[str, str]:
    found = _phase_for(ext, "auto")
    if found is not None:
        return found
    if ext.lower() in _HEADER_EXTS or ext.lower() in _SOURCE_EXTS:
        return ("PBXSourcesBuildPhase", "Sources")
    return ("PBXResourcesBuildPhase", "Resources")


def _pick_target(
    objects: dict[str, Any], project_obj: dict[str, Any], target_name: str | None
) -> tuple[str, dict[str, Any]]:
    tids = [t for t in (project_obj.get("targets") or []) if t in objects]
    if not tids:
        raise ValueError("Project has no targets")
    if target_name:
        for tid in tids:
            if objects[tid].get("name") == target_name:
                return tid, objects[tid]
        for tid in tids:
            if objects[tid].get("productName") == target_name:
                return tid, objects[tid]
        for tid in tids:
            if str(objects[tid].get("name", "")).lower() == str(target_name).lower():
                return tid, objects[tid]
        names = [objects[t].get("name") for t in tids]
        raise ValueError(f"Target {target_name!r} not found. Available: {names}")
    for tid in tids:
        if "application" in str(objects[tid].get("productType") or ""):
            return tid, objects[tid]
    return tids[0], objects[tids[0]]


def _find_group_by_name(objects: dict[str, Any], group_name: str) -> str | None:
    groups = [
        (oid, o) for oid, o in objects.items()
        if isinstance(o, dict) and o.get("isa") in ("PBXGroup", "PBXFileSystemSynchronizedRootGroup")
    ]
    for oid, o in groups:
        if o.get("isa") == "PBXGroup" and (o.get("name") == group_name or o.get("path") == group_name):
            return oid
    for oid, o in groups:
        if o.get("name") == group_name or o.get("path") == group_name:
            return oid
    low = group_name.lower()
    for oid, o in groups:
        if str(o.get("name", "")).lower() == low or str(o.get("path", "")).lower() == low:
            return oid
    for oid, o in groups:
        p = str(o.get("path") or o.get("name") or "").replace("\\", "/")
        if p and PurePosixPath(p).name == group_name:
            return oid
    return None


def _has_sync_ancestor(
    objects: dict[str, Any], pm: dict[str, str], gid: str | None
) -> bool:
    cur = gid
    seen: set[str] = set()
    while cur and cur not in seen:
        seen.add(cur)
        obj = objects.get(cur) or {}
        if obj.get("isa") == "PBXFileSystemSynchronizedRootGroup":
            return True
        cur = pm.get(cur)
    return False


def _is_subpath(child: Path, parent: Path) -> bool:
    c = os.path.normcase(str(child))
    p = os.path.normcase(str(parent)).rstrip("\\/")
    return c == p or c.startswith(p + os.sep)


def _create_group(
    text: str,
    parent_gid: str,
    path_rel: str,
    display_name: str,
    explicit_name: str | None = None,
) -> tuple[str, str]:
    gid = _new_oid(text)
    clean_disp = display_name.replace("*/", "* /")
    lines = [
        f"{gid} /* {clean_disp} */ = {{",
        "\tisa = PBXGroup;",
        "\tchildren = ();",
    ]
    if explicit_name and explicit_name != path_rel:
        lines.append(f"\tname = {_pbx_string(explicit_name)};")
    if path_rel and path_rel != ".":
        lines.append(f"\tpath = {_pbx_string(path_rel)};")
    lines.append('\tsourceTree = "<group>";')
    lines.append("};")
    text = _insert_object_into_section(text, "PBXGroup", "\n".join(lines))
    ch = _get_oid_list(text, parent_gid, "children")
    if gid not in ch:
        text = _set_oid_list(text, parent_gid, "children", ch + [gid], {gid: clean_disp})
    return text, gid


def _select_normal_group(
    text: str, project_dir: Path, fp: Path, group_name: str | None
) -> tuple[str, str]:
    objects, project_obj = _objects_from_text(text)
    pm = _build_parent_map(objects)
    main_gid = project_obj.get("mainGroup")
    if not main_gid or main_gid not in objects:
        pb_groups = [
            oid for oid, o in objects.items()
            if isinstance(o, dict) and o.get("isa") == "PBXGroup"
        ]
        if not pb_groups:
            raise ValueError("Project has no PBXGroup")
        main_gid = pb_groups[0]

    rel_parent: Path | None
    try:
        rel_parent = fp.parent.resolve().relative_to(project_dir.resolve())
    except ValueError:
        rel_parent = None

    if group_name:
        matched = _find_group_by_name(objects, group_name)
        if matched and (objects.get(matched) or {}).get("isa") == "PBXGroup":
            return text, matched
        if rel_parent is not None:
            path_rel = rel_parent.as_posix()
            explicit_name = group_name
        else:
            path_rel = group_name.replace("\\", "/")
            explicit_name = None
        return _create_group(text, main_gid, path_rel, group_name, explicit_name)

    exact_matches: list[tuple[int, str]] = []
    segment_matches: list[tuple[int, str]] = []
    rel_posix = rel_parent.as_posix() if rel_parent is not None else ""
    rel_parts = list(rel_parent.parts) if rel_parent is not None else []
    for oid, o in objects.items():
        if not isinstance(o, dict) or o.get("isa") != "PBXGroup":
            continue
        try:
            gdir = _resolve_node_path(objects, pm, project_dir, oid)
        except Exception:
            continue
        if os.path.normcase(str(gdir)) == os.path.normcase(str(fp.parent.resolve())):
            exact_matches.append((len(str(gdir)), oid))
        pv = str(o.get("path") or "").replace("\\", "/").strip("/")
        if not pv or not rel_posix:
            continue
        if pv == rel_posix:
            segment_matches.append((1000 + len(rel_parts), oid))
        elif rel_posix.startswith(pv + "/"):
            segment_matches.append((500 + len(pv), oid))
        elif Path(pv).name in rel_parts or str(o.get("name") or "") in rel_parts:
            segment_matches.append((100 + len(pv), oid))

    if exact_matches:
        exact_matches.sort(reverse=True)
        return text, exact_matches[0][1]
    if segment_matches:
        segment_matches.sort(reverse=True)
        return text, segment_matches[0][1]
    if rel_parent is not None and rel_parent != Path("."):
        path_rel = rel_parent.as_posix()
        return _create_group(text, main_gid, path_rel, rel_parent.name)
    return text, str(main_gid)


def _find_existing_fref(
    objects: dict[str, Any],
    pm: dict[str, str],
    project_dir: Path,
    gid: str,
    fp: Path,
) -> tuple[str | None, bool]:
    target_norm = os.path.normcase(str(fp.resolve()))
    group = objects.get(gid) or {}
    basename_match: str | None = None
    for cid in group.get("children") or []:
        o = objects.get(cid)
        if not isinstance(o, dict) or o.get("isa") != "PBXFileReference":
            continue
        try:
            r = _resolve_node_path(objects, pm, project_dir, cid)
            if os.path.normcase(str(r.resolve())) == target_norm:
                return str(cid), True
        except Exception:
            pass
        pv = str(o.get("path") or o.get("name") or "").replace("\\", "/")
        if pv and PurePosixPath(pv).name == fp.name and basename_match is None:
            basename_match = str(cid)
    if basename_match is not None:
        return basename_match, True
    for oid, o in objects.items():
        if not isinstance(o, dict) or o.get("isa") != "PBXFileReference":
            continue
        try:
            r = _resolve_node_path(objects, pm, project_dir, oid)
            if os.path.normcase(str(r.resolve())) == target_norm:
                return str(oid), False
        except Exception:
            continue
    return None, False


def _find_fref_by_path(
    objects: dict[str, Any],
    pm: dict[str, str],
    project_dir: Path,
    fp: Path,
) -> str | None:
    target_norm = os.path.normcase(str(fp.resolve()))
    for oid, o in objects.items():
        if not isinstance(o, dict) or o.get("isa") != "PBXFileReference":
            continue
        try:
            r = _resolve_node_path(objects, pm, project_dir, str(oid))
        except Exception:
            continue
        if os.path.normcase(str(r.resolve())) == target_norm:
            return str(oid)
    return None


def _ensure_file_ref(
    text: str,
    project_dir: Path,
    fp: Path,
    group_name: str | None,
    respect_sync: bool = True,
) -> tuple[str, str | None, bool]:
    objects, project_obj = _objects_from_text(text)
    pm = _build_parent_map(objects)

    if respect_sync:
        gid_hint = _find_group_by_name(objects, group_name) if group_name else None
        in_sync = _has_sync_ancestor(objects, pm, gid_hint) if gid_hint else False
        if not in_sync:
            for sid, sobj in objects.items():
                if isinstance(sobj, dict) and sobj.get("isa") == "PBXFileSystemSynchronizedRootGroup":
                    try:
                        sroot = _resolve_node_path(objects, pm, project_dir, sid).resolve()
                        if _is_subpath(fp.resolve(), sroot):
                            in_sync = True
                            break
                    except Exception:
                        continue
        if in_sync:
            existing = _find_fref_by_path(objects, pm, project_dir, fp)
            return text, existing, True

    text, gid = _select_normal_group(text, project_dir, fp, group_name)
    objects, _ = _objects_from_text(text)
    pm = _build_parent_map(objects)
    try:
        group_dir = _resolve_node_path(objects, pm, project_dir, gid).resolve()
    except Exception:
        group_dir = fp.parent.resolve()

    existing, _ = _find_existing_fref(objects, pm, project_dir, gid, fp)
    if existing is not None:
        return text, existing, False

    ref_path = os.path.relpath(fp, group_dir).replace("\\", "/")
    if ref_path == ".":
        ref_path = fp.name
    ftype = _FILE_TYPES.get(fp.suffix.lower(), "file")
    fref = _new_oid(text)
    line = (
        fref + " /* " + fp.name + " */ = {isa = PBXFileReference; "
        + "lastKnownFileType = " + ftype + "; path = " + _pbx_string(ref_path) + "; "
        + 'sourceTree = "<group>"; };'
    )
    text = _insert_object_into_section(text, "PBXFileReference", line)
    ch = _get_oid_list(text, gid, "children")
    text = _set_oid_list(text, gid, "children", ch + [fref], {fref: fp.name})
    return text, fref, False


def _ensure_phase_membership(
    text: str,
    fref: str,
    basename: str,
    target_name: str | None,
    phase_pair: tuple[str, str],
) -> tuple[str, str]:
    phase_isa, phase_label = phase_pair
    objects, project_obj = _objects_from_text(text)
    tid, tobj = _pick_target(objects, project_obj, target_name)

    pid: str | None = None
    for cand in tobj.get("buildPhases") or []:
        pobj = objects.get(cand)
        if isinstance(pobj, dict) and pobj.get("isa") == phase_isa:
            pid = str(cand)
            break

    if pid is None:
        pid = _new_oid(text)
        lines = [
            f"{pid} /* {phase_label} */ = {{",
            f"\tisa = {phase_isa};",
            "\tbuildActionMask = 2147483647;",
            "\tfiles = ();",
            "\trunOnlyForDeploymentPostprocessing = 0;",
            "};",
        ]
        text = _insert_object_into_section(text, phase_isa, "\n".join(lines))
        bps = _get_oid_list(text, tid, "buildPhases")
        if pid not in bps:
            text = _set_oid_list(text, tid, "buildPhases", bps + [pid], {pid: phase_label})

    objects_now, _ = _objects_from_text(text)
    flist = _get_oid_list(text, pid, "files")
    for bfid in flist:
        bobj = objects_now.get(bfid)
        if isinstance(bobj, dict) and bobj.get("fileRef") == fref:
            return text, bfid

    bid = _new_oid(text)
    bf_comment = f"{basename} in {phase_label}"
    bf_line = (
        f"{bid} /* {bf_comment} */ = {{isa = PBXBuildFile; "
        f"fileRef = {fref}; }};"
    )
    text = _insert_object_into_section(text, "PBXBuildFile", bf_line)
    flist = _get_oid_list(text, pid, "files")
    if bid not in flist:
        text = _set_oid_list(text, pid, "files", flist + [bid], {bid: bf_comment})
    return text, bid


def _add_file_core(
    text: str,
    project_dir: Path,
    fp: Path,
    group_name: str | None,
    target_name: str | None,
    phase: str,
) -> tuple[str, str | None, str | None, bool]:
    text, fref, synced = _ensure_file_ref(text, project_dir, fp, group_name, True)
    if synced:
        return text, fref, None, True
    if fref is None:
        raise ValueError(f"Failed to create or resolve file reference for {fp}")
    pair = _phase_for(fp.suffix.lower(), phase)
    if pair is None:
        return text, fref, None, False
    text, bid = _ensure_phase_membership(text, fref, fp.name, target_name, pair)
    return text, fref, bid, False



def _locate_file_refs(
    objects: dict[str, Any],
    pm: dict[str, str],
    project_dir: Path,
    file_path: str = "",
    file_ref: str = "",
) -> list[str]:
    if file_ref:
        obj = objects.get(file_ref)
        if isinstance(obj, dict) and obj.get("isa") == "PBXFileReference":
            return [str(file_ref)]
        raise ValueError(f"PBXFileReference {file_ref!r} not found in project")
    if not file_path:
        return []

    raw_path = str(file_path)
    p = Path(raw_path)
    exact_norms: set[str] = set()
    if p.is_absolute():
        exact_norms.add(os.path.normcase(str(p.resolve())))
    else:
        exact_norms.add(os.path.normcase(str((project_dir / p).resolve())))
        exact_norms.add(os.path.normcase(str(p.resolve())))

    norm_fwd = raw_path.replace("\\", "/")
    while norm_fwd.startswith("./"):
        norm_fwd = norm_fwd[2:]
    parts = PurePosixPath(norm_fwd).parts
    has_dir = len(parts) > 1
    base = PurePosixPath(norm_fwd).name
    norm_fwd_key = os.path.normcase(norm_fwd)
    out: list[str] = []

    for oid, obj in objects.items():
        if not isinstance(obj, dict) or obj.get("isa") != "PBXFileReference":
            continue
        matched = False
        resolved: Path | None = None
        try:
            resolved = _resolve_node_path(objects, pm, project_dir, str(oid))
        except Exception:
            resolved = None

        if resolved is not None:
            rnorm = os.path.normcase(str(resolved.resolve()))
            if rnorm in exact_norms:
                matched = True
            if not matched and not has_dir and resolved.name == base:
                matched = True
            if not matched and has_dir:
                try:
                    rel_posix = resolved.resolve().relative_to(project_dir.resolve()).as_posix()
                    if os.path.normcase(rel_posix) == norm_fwd_key:
                        matched = True
                except ValueError:
                    pass

        if not matched:
            pv = str(obj.get("path") or "").replace("\\", "/")
            nv = pv[2:] if pv.startswith("./") else pv
            if nv and os.path.normcase(nv) == norm_fwd_key:
                matched = True
            elif nv and not has_dir and PurePosixPath(nv).name == base:
                matched = True

        if matched:
            out.append(str(oid))
    return out


def add_file(
    xcodeproj: str,
    file_path: str,
    group_name: str | None = None,
    target_name: str | None = None,
    phase: str = "auto",
) -> dict:
    pbx_path, project_dir = _resolve_pbx(xcodeproj)
    raw_fp = Path(file_path).expanduser()
    fp = (project_dir / raw_fp).resolve() if not raw_fp.is_absolute() else raw_fp.resolve()

    _phase_for(fp.suffix.lower(), phase)
    existed_before = fp.exists()
    created_dirs: list[Path] = []
    if not existed_before:
        parent = fp.parent
        missing_chain: list[Path] = []
        cur = parent
        while not cur.exists() and cur not in missing_chain:
            missing_chain.append(cur)
            if cur.parent == cur:
                break
            cur = cur.parent
        suffix = fp.suffix.lower()
        if suffix in (".xcassets", ".framework", ".xcframework"):
            fp.mkdir(parents=True, exist_ok=True)
        else:
            fp.parent.mkdir(parents=True, exist_ok=True)
            if suffix in (".h", ".hpp", ".hh"):
                fp.write_text("#pragma once\n", encoding="utf-8")
            elif suffix in (".m", ".mm", ".c", ".cpp", ".cc", ".cxx"):
                fp.write_text(f"// {fp.name}\n", encoding="utf-8")
            elif suffix == ".plist":
                fp.write_bytes(plistlib.dumps({}, fmt=plistlib.FMT_XML, sort_keys=False))
            else:
                fp.write_bytes(b"")
        created_dirs = list(reversed(missing_chain))

    def edit(text: str) -> tuple[str, dict[str, Any]]:
        new_text, fref, bf, synced = _add_file_core(
            text, project_dir, fp, group_name, target_name, phase
        )
        return new_text, {
            "ok": True,
            "file_ref": fref,
            "build_file": bf,
            "file": str(fp.resolve()),
            "synchronized": bool(synced),
        }

    try:
        return _transact(pbx_path, edit)
    except BaseException:
        if not existed_before and fp.is_file():
            try:
                fp.unlink()
            except OSError:
                pass
        for d in reversed(created_dirs):
            try:
                d.rmdir()
            except OSError:
                pass
        raise


def remove_file(
    xcodeproj: str,
    file_path: str = "",
    file_ref: str = "",
    delete_on_disk: bool = False,
) -> dict:
    if not file_ref and not file_path:
        raise ValueError("remove_file requires either file_path or file_ref")
    pbx_path, project_dir = _resolve_pbx(xcodeproj)
    disk_holder: dict[str, list[Path]] = {"paths": []}

    def edit(text: str) -> tuple[str, dict[str, Any]]:
        objects, _ = _objects_from_text(text)
        pm = _build_parent_map(objects)
        frefs = _locate_file_refs(
            objects, pm, project_dir, file_path=file_path, file_ref=file_ref
        )
        fset = set(frefs)

        disk_paths: list[Path] = []
        for oid_item in frefs:
            try:
                disk_paths.append(_resolve_node_path(objects, pm, project_dir, oid_item))
            except Exception:
                pass
        if file_path and not frefs:
            rp = Path(file_path)
            if rp.is_absolute():
                disk_paths.append(p := rp.resolve())
            else:
                disk_paths.append((project_dir / rp).resolve())
        disk_holder["paths"] = disk_paths

        bfs: list[str] = []
        for oid, o in objects.items():
            if isinstance(o, dict) and o.get("isa") == "PBXBuildFile" and o.get("fileRef") in fset:
                bfs.append(str(oid))
        target_ids = fset | set(bfs)
        new_text = text

        for oid, o in list(objects.items()):
            if not isinstance(o, dict):
                continue
            if isinstance(o.get("children"), list):
                cur = _get_oid_list(new_text, oid, "children")
                keep = [x for x in cur if x not in target_ids]
                if len(keep) != len(cur):
                    new_text = _set_oid_list(new_text, oid, "children", keep)
            if isinstance(o.get("files"), list):
                cur = _get_oid_list(new_text, oid, "files")
                keep = [x for x in cur if x not in target_ids]
                if len(keep) != len(cur):
                    new_text = _set_oid_list(new_text, oid, "files", keep)

        delete_spans: list[tuple[int, int]] = []
        for oid, o in list(objects.items()):
            if not isinstance(o, dict) or oid in target_ids:
                continue
            for k, v in list(o.items()):
                if isinstance(v, str) and v in target_ids and k != "fileRef":
                    s = _find_object_span(new_text, oid)
                    e = _find_dict_entry(new_text, k, s["open"], s["close"])
                    if e is not None:
                        a, b = _entry_delete_span(new_text, e)
                        delete_spans.append((a, b))
        delete_spans.sort(key=lambda item: item[0], reverse=True)
        for a, b in delete_spans:
            new_text = new_text[:a] + new_text[b:]

        new_text = _remove_object_blocks(new_text, bfs + frefs)
        return new_text, {
            "ok": True,
            "removed_file_refs": frefs,
            "removed_build_files": bfs,
        }

    res = _transact(pbx_path, edit)
    if delete_on_disk:
        for dp in disk_holder["paths"]:
            try:
                if dp.is_file() or dp.is_symlink():
                    dp.unlink()
            except OSError:
                pass
    return res


def _ref_base_node_dir(
    objects: dict[str, Any], pm: dict[str, str], project_dir: Path, oid: str, fallback: Path
) -> Path:
    pid = pm.get(oid)
    if not pid:
        return fallback
    p_obj = objects.get(pid)
    if not isinstance(p_obj, dict):
        return fallback
    tree_kind = str(p_obj.get("sourceTree") or "<group>")
    base = _resolve_node_path(objects, pm, project_dir, pid)
    if tree_kind in ("SOURCE_ROOT", "PROJECT_DIR"):
        return project_dir
    return Path(base)


def _rename_plan(
    pbx_path: Path, project_dir: Path, file_path: str, new_name: str, new_dir: str | None
) -> tuple[list[str], Path, Path, list[Path]]:
    objects0, _ = _objects_from_text(pbx_path.read_text(encoding="utf-8-sig"))
    pm0 = _build_parent_map(objects0)
    frefs = _locate_file_refs(objects0, pm0, project_dir, file_path=file_path)
    if not frefs:
        raise ValueError(f"No PBXFileReference matches {file_path!r}")
    raw_fp = Path(file_path)
    if raw_fp.is_absolute():
        old_fp = raw_fp.resolve()
    else:
        old_fp = (project_dir / raw_fp).resolve()
    if not old_fp.exists():
        alt_fp = _resolve_node_path(objects0, pm0, project_dir, frefs[0]).resolve()
        if alt_fp.exists():
            old_fp = alt_fp
    if not old_fp.exists():
        raise FileNotFoundError(f"Source file not found on disk: {old_fp}")

    if new_dir:
        nd = Path(new_dir).expanduser()
        if nd.is_absolute():
            target_dir = nd.resolve()
        else:
            target_dir = (project_dir / nd).resolve()
        new_fp = (target_dir / new_name).resolve()
    else:
        new_fp = (old_fp.parent / new_name).resolve()
    if os.path.normcase(str(new_fp)) != os.path.normcase(str(old_fp)) and new_fp.exists():
        raise FileExistsError(f"Destination already exists: {new_fp}")

    bases = [
        _ref_base_node_dir(objects0, pm0, project_dir, oid_item, old_fp.parent)
        for oid_item in frefs
    ]
    return frefs, old_fp, new_fp, bases


def _rename_one_ref_text(text: str, fr: str, base_dir: Path, new_fp: Path, new_name: str) -> str:
    rel = os.path.relpath(new_fp, base_dir).replace("\\", "/")
    s = _find_object_span(text, fr)
    e_path = _find_dict_entry(text, "path", s["open"], s["close"])
    e_name = _find_dict_entry(text, "name", s["open"], s["close"])
    if e_path is not None:
        orig_unq = _unquote_token(text[e_path["val_start"]:e_path["val_end"]])
        if "/" not in orig_unq and "\\" not in orig_unq and "/" not in rel:
            use_rel = new_name
        else:
            use_rel = rel
        text = text[:e_path["val_start"]] + _pbx_string(use_rel) + text[e_path["val_end"]:]
    elif e_name is not None:
        text = text[:e_name["val_start"]] + _pbx_string(new_name) + text[e_name["val_end"]:]
    else:
        text = _set_simple_field(text, fr, "path", _pbx_string(rel))

    objs_now, _ = _objects_from_text(text)
    for oid, o in list(objs_now.items()):
        if not isinstance(o, dict):
            continue
        if o.get("isa") != "PBXBuildFile" or o.get("fileRef") != fr:
            continue
        bs = _find_object_span(text, oid)
        hdr = text[bs["oid_pos"]:bs["open"]]
        cm = re.search(r"/\*.*?\*/", hdr, re.S)
        old_cmt = cm.group(0)[2:-2].strip() if cm else ""
        tail = " in " + old_cmt.split(" in ", 1)[1] if " in " in old_cmt else ""
        new_cmt = (new_name + tail).replace("*/", "* /")
        if cm is not None:
            new_hdr = hdr[:cm.start()] + "/* " + new_cmt + " */" + hdr[cm.end():]
            text = text[:bs["oid_pos"]] + new_hdr + text[bs["open"]:]
        bf_pat = re.compile(r"(" + re.escape(oid) + r"[ \t]*/\*)[^\n]*?(\*/)")
        text = bf_pat.sub(lambda m: m.group(1) + " " + new_cmt + " " + m.group(2), text)

    clean_nn = new_name.replace("*/", "* /")
    pat = re.compile(r"(" + re.escape(fr) + r"[ \t]*/\*)[^\n]*?(\*/)")
    return pat.sub(lambda m: m.group(1) + " " + clean_nn + " " + m.group(2), text)


def _rename_edit_all(
    content: str, ids_list: list[str], dir_list: list[Path], dst_file: Path, leaf_name: str, root_dir: Path
) -> str:
    cur = content
    for one_id, one_base in zip(ids_list, dir_list):
        cur = _rename_one_ref_text(cur, one_id, one_base, dst_file, leaf_name)
    objs_after, _ = _objects_from_text(cur)
    pm_after = _build_parent_map(objs_after)
    for one_id in ids_list:
        got = _resolve_node_path(objs_after, pm_after, root_dir, one_id).resolve()
        if os.path.normcase(str(got)) != os.path.normcase(str(dst_file.resolve())):
            raise ValueError(f"Renamed fileRef {one_id} resolves to {got}, expected {dst_file}")
    return cur


def _restore_disk_path(src: Path, dst: Path) -> None:
    if dst.is_file() and not src.exists():
        src.parent.mkdir(parents=True, exist_ok=True)
        dst.replace(src)


def rename_file(
    xcodeproj: str,
    file_path: str,
    new_name: str,
    new_dir: str | None = None,
) -> dict:
    if not new_name or new_name in (".", "..") or "/" in new_name or "\\" in new_name:
        raise ValueError(f"Invalid new_name: {new_name!r}")
    pbx_path, project_dir = _resolve_pbx(xcodeproj)
    ref_ids, src_path, dst_file, dir_bases = _rename_plan(
        pbx_path, project_dir, file_path, new_name, new_dir
    )

    def apply_edit(content: str) -> tuple[str, dict[str, Any]]:
        updated = _rename_edit_all(
            content, ref_ids, dir_bases, dst_file, new_name, project_dir
        )
        report = {
            "ok": True,
            "old_path": str(src_path),
            "new_path": str(dst_file),
            "file_ref": ref_ids[0],
        }
        return updated, report

    untouched = os.path.normcase(str(src_path)) == os.path.normcase(str(dst_file))
    did_move = False
    if not untouched:
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src_path, dst_file)
        did_move = True
    try:
        return _transact(pbx_path, apply_edit)
    except Exception:
        if did_move:
            _restore_disk_path(src_path, dst_file)
        raise


def _phase_strip_files(
    content: str, phase_ids: list[str], ref_set: set[str], phase_isa: str, root_dir: Path
) -> str:
    objs, _ = _objects_from_text(content)
    cur = content
    dropped: list[str] = []
    for pid_item in phase_ids:
        p_obj = objs.get(pid_item) or {}
        if phase_isa and p_obj.get("isa") != phase_isa:
            continue
        old_list = _get_oid_list(cur, pid_item, "files")
        kept: list[str] = []
        local_cut: list[str] = []
        for bf_id in old_list:
            bf_obj = objs.get(bf_id) or {}
            if bf_obj.get("fileRef") in ref_set:
                local_cut.append(bf_id)
            else:
                kept.append(bf_id)
        if local_cut:
            cur = _set_oid_list(cur, pid_item, "files", kept)
            for bf_id in local_cut:
                if bf_id not in dropped:
                    dropped.append(bf_id)
    if dropped:
        after_objs, _ = _objects_from_text(cur)
        still: set[str] = set()
        for v in after_objs.values():
            if isinstance(v, dict) and isinstance(v.get("files"), list):
                still.update(str(x) for x in v["files"])
        orphans = [b for b in dropped if b not in still]
        if orphans:
            cur = _remove_object_blocks(cur, orphans)
    _ = root_dir
    return cur


def _phase_add_file(
    content: str, root: Path, fp: Path, t_name: str | None, pair: tuple[str, str]
) -> tuple[str, str]:
    cur, fref, _synced = _ensure_file_ref(content, root, fp, None, respect_sync=False)
    if not fref:
        raise ValueError(f"Could not ensure fileRef for {fp}")
    cur, _bf_id = _ensure_phase_membership(cur, fref, fp.name, t_name, pair)
    return cur, fref


def set_phase_file(
    xcodeproj: str,
    target_name: str | None,
    file_path: str,
    action: str = "add",
) -> dict:
    pbx_path, project_dir = _resolve_pbx(xcodeproj)
    mode = (action or "").strip().lower()
    if mode not in ("add", "remove"):
        raise ValueError(f"Unsupported phase action: {action!r}")
    raw_fp = Path(file_path).expanduser()
    if raw_fp.is_absolute():
        fp = raw_fp.resolve()
    else:
        fp = (project_dir / raw_fp).resolve()
    if mode == "add" and not fp.exists():
        raise FileNotFoundError(f"File not found on disk for phase add: {fp}")
    pair = _default_phase_for_file(fp.suffix.lower())

    def run_edit(content: str) -> tuple[str, dict[str, Any]]:
        if mode == "add":
            cur, _fref = _phase_add_file(content, project_dir, fp, target_name, pair)
        else:
            objs, proj_obj = _objects_from_text(content)
            pm = _build_parent_map(objs)
            _tid, tobj = _pick_target(objs, proj_obj, target_name)
            ref_list = _locate_file_refs(objs, pm, project_dir, file_path=file_path)
            p_ids = [str(x) for x in (tobj.get("buildPhases") or [])]
            cur = _phase_strip_files(content, p_ids, set(ref_list), "", project_dir)
        objs_end, proj_end = _objects_from_text(cur)
        _tid_end, tobj = _pick_target(objs_end, proj_end, target_name)
        label = str(tobj.get("name") or "")
        return cur, {"ok": True, "target": label, "action": mode}

    return _transact(pbx_path, run_edit)


def _config_list_oid(content: str, target_name: str | None) -> str:
    objs, proj = _objects_from_text(content)
    if target_name is None or target_name == "" or target_name == "<project>":
        cl_id = proj.get("buildConfigurationList")
    else:
        _tid, tobj = _pick_target(objs, proj, target_name)
        cl_id = tobj.get("buildConfigurationList")
    if not cl_id or cl_id not in objs:
        raise ValueError("XCConfigurationList not found for target/project")
    return str(cl_id)


def _find_cfg_by_name(content: str, list_oid: str, cfg_name: str) -> str | None:
    for cid_item in _get_oid_list(content, list_oid, "buildConfigurations"):
        try:
            span = _find_object_span(content, cid_item)
        except ValueError:
            continue
        ne = _find_dict_entry(content, "name", span["open"], span["close"])
        if ne is not None:
            cur_val = _unquote_token(content[ne["val_start"]:ne["val_end"]])
            if cur_val == cfg_name:
                return cid_item
    return None


def _clone_cfg_block(
    content: str, base_cid: str | None, new_cid: str, cfg_name: str
) -> str:
    clean_label = cfg_name.replace("*/", "* /")
    if base_cid is None:
        empty_lines = [
            new_cid + " /* " + clean_label + " */ = {",
            "\tisa = XCBuildConfiguration;",
            "\tbuildSettings = {",
            "\t};",
            "\tname = " + _pbx_string(cfg_name) + ";",
            "};",
        ]
        return _insert_object_into_section(
            content, "XCBuildConfiguration", "\n".join(empty_lines)
        )

    span = _find_object_span(content, base_cid)
    raw_block = content[span["oid_pos"]:span["semi_end"]]
    indent = _line_indent_at(content, span["oid_pos"])
    cleaned_lines: list[str] = []
    for line_txt in raw_block.split("\n"):
        if indent and line_txt.startswith(indent):
            cleaned_lines.append(line_txt[len(indent):])
        else:
            cleaned_lines.append(line_txt)
    eq_pos = cleaned_lines[0].index("=")
    cleaned_lines[0] = new_cid + " /* " + clean_label + " */ " + cleaned_lines[0][eq_pos:]
    return _insert_object_into_section(
        content, "XCBuildConfiguration", "\n".join(cleaned_lines), default_indent=indent or "\t\t"
    )


def _ensure_config_oid(content: str, list_oid: str, cfg_name: str) -> tuple[str, str]:
    found = _find_cfg_by_name(content, list_oid, cfg_name)
    if found is not None:
        return content, found
    cids = _get_oid_list(content, list_oid, "buildConfigurations")
    base_cid: str | None = None
    if cids:
        base_cid = cids[0]
    new_cid = _new_oid(content)
    content = _clone_cfg_block(content, base_cid, new_cid, cfg_name)
    content = _set_oid_list(
        content, list_oid, "buildConfigurations", cids + [new_cid], {new_cid: cfg_name}
    )
    content = _set_simple_field(content, new_cid, "name", _pbx_string(cfg_name))
    return content, new_cid


def _bs_value_text(value: Any, base_indent: str) -> str:
    if isinstance(value, bool):
        return "YES" if value else "NO"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (list, tuple)):
        item_indent = base_indent + "\t"
        lines = ["("]
        for item in value:
            elem = _pbx_string("" if item is None else str(item))
            lines.append(item_indent + elem + ",")
        lines.append(base_indent + ")")
        return "\n".join(lines)
    text_val = "" if value is None else str(value)
    return _pbx_string(text_val)


def _settings_dict_span(content: str, cid: str) -> tuple[str, int, int]:
    s = _find_object_span(content, cid)
    e = _find_dict_entry(content, "buildSettings", s["open"], s["close"])
    if e is None or content[e["val_start"]] != "{":
        content = _set_simple_field(content, cid, "buildSettings", "{}")
        s = _find_object_span(content, cid)
        e = _find_dict_entry(content, "buildSettings", s["open"], s["close"])
        if e is None or content[e["val_start"]] != "{":
            raise ValueError(f"XCBuildConfiguration {cid} has invalid buildSettings")
    op = e["val_start"]
    cp = _find_matching(content, op)
    return content, op, cp


def _replace_span(content: str, start_off: int, end_off: int, repl: str) -> str:
    pieces = []
    pieces.append(content[:start_off])
    pieces.append(repl)
    pieces.append(content[end_off:])
    return "".join(pieces)


def _apply_bs_key_edit(
    content: str, cid: str, key: str, value: Any, delete: bool
) -> str:
    content, op, cp = _settings_dict_span(content, cid)
    entry = _find_dict_entry(content, key, op, cp)
    if delete:
        if entry is None:
            return content
        a, b = _entry_delete_span(content, entry)
        return _replace_span(content, a, b, "")
    close_indent = _line_indent_at(content, cp)
    key_indent = close_indent + "\t"
    if entry is not None and entry["own_line"]:
        key_indent = _line_indent_at(content, entry["key_start"])
    val_txt = _bs_value_text(value, key_indent)
    if entry is None:
        return _insert_dict_entry(content, op, cp, key, val_txt)
    if entry["own_line"]:
        stmt = key_indent + _pbx_key(key) + " = " + val_txt + ";\n"
        return _replace_span(content, entry["line_start"], entry["line_end"], stmt)
    stmt_inline = _pbx_key(key) + " = " + val_txt
    return _replace_span(content, entry["key_start"], entry["end"], stmt_inline)


def set_build_setting(
    xcodeproj: str,
    target_name: str | None,
    configuration: str,
    key: str,
    value: Any = None,
    delete: bool = False,
) -> dict:
    if not key:
        raise ValueError("build setting key must be non-empty")
    pbx_path, _project_dir = _resolve_pbx(xcodeproj)

    def run_edit(content: str) -> tuple[str, dict[str, Any]]:
        list_oid = _config_list_oid(content, target_name)
        cur, cid = _ensure_config_oid(content, list_oid, configuration)
        updated = _apply_bs_key_edit(cur, cid, key, value, bool(delete))
        report = {
            "ok": True,
            "key": key,
            "configuration": configuration,
            "configuration_id": cid,
            "deleted": bool(delete),
        }
        return updated, report

    return _transact(pbx_path, run_edit)


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


def _configs_map_for(objects_map: dict[str, Any], cl_oid: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not cl_oid or cl_oid not in objects_map:
        return out
    cl_obj = objects_map.get(cl_oid) or {}
    for cid_item in cl_obj.get("buildConfigurations") or []:
        c_obj = objects_map.get(cid_item)
        if not isinstance(c_obj, dict):
            continue
        label = str(c_obj.get("name") or cid_item)
        settings = c_obj.get("buildSettings")
        if not isinstance(settings, dict):
            settings = {}
        out[label] = _json_safe(settings)
    return out


def get_build_settings(
    xcodeproj: str,
    target_name: str | None = None,
    configuration: str | None = None,
) -> dict:
    pbx_path, _project_dir = _resolve_pbx(xcodeproj)
    if PbxProjectGraph is not None:
        graph = PbxProjectGraph(pbx_path)
        objects_map = graph.objects
        project_obj = graph.project_obj
    else:
        parsed = load_plist(pbx_path)
        objects_map = parsed.get("objects", {})
        project_obj = objects_map.get(parsed.get("rootObject"), {}) or {}

    proj_settings = _configs_map_for(objects_map, project_obj.get("buildConfigurationList"))
    target_settings: dict[str, dict[str, dict[str, Any]]] = {}
    all_cfgs: list[str] = []
    for c_name in proj_settings.keys():
        if c_name not in all_cfgs:
            all_cfgs.append(c_name)
    for t_id in project_obj.get("targets") or []:
        t_obj = objects_map.get(t_id) or {}
        t_label = str(t_obj.get("name") or t_id)
        t_map = _configs_map_for(objects_map, t_obj.get("buildConfigurationList"))
        target_settings[t_label] = t_map
        for c_name in t_map.keys():
            if c_name not in all_cfgs:
                all_cfgs.append(c_name)

    active: dict[str, Any] = {}
    objs_lookup = objects_map
    cl_for_default = project_obj.get("buildConfigurationList")
    if target_name and target_name != "<project>":
        for t_id in project_obj.get("targets") or []:
            t_obj = objs_lookup.get(t_id) or {}
            t_label = str(t_obj.get("name") or t_id)
            if t_label == target_name or t_label.lower() == target_name.lower() or t_obj.get("productName") == target_name:
                cl_for_default = t_obj.get("buildConfigurationList")
                break
    cl_obj = objs_lookup.get(cl_for_default) or {}
    default_name = str(cl_obj.get("defaultConfigurationName") or "")
    if not default_name:
        cfg_ids = cl_obj.get("buildConfigurations") or []
        if cfg_ids:
            default_name = str((objs_lookup.get(cfg_ids[0]) or {}).get("name") or "")

    if configuration is not None:
        if target_name and target_name != "<project>":
            for known_label, known_map in target_settings.items():
                if known_label == target_name or known_label.lower() == target_name.lower():
                    active = known_map.get(configuration, {})
                    break
        else:
            active = proj_settings.get(configuration, {})
    else:
        if target_name and target_name != "<project>":
            chosen_map: dict[str, dict[str, Any]] = {}
            for known_label, known_map in target_settings.items():
                if known_label == target_name or known_label.lower() == target_name.lower():
                    chosen_map = known_map
                    break
        else:
            chosen_map = proj_settings
        if default_name in chosen_map:
            active = chosen_map[default_name]
        elif "Release" in chosen_map:
            active = chosen_map["Release"]
        elif chosen_map:
            active = next(iter(chosen_map.values()))
    return {
        "ok": True,
        "configurations": all_cfgs,
        "project": proj_settings,
        "targets": target_settings,
        "active": active,
    }


def _expand_build_vars(raw: str, project_dir: Path, settings: dict[str, Any]) -> str:
    table: dict[str, str] = {
        "SRCROOT": str(project_dir),
        "PROJECT_DIR": str(project_dir),
        "SOURCE_ROOT": str(project_dir),
        "PROJECT_NAME": project_dir.name,
    }
    if isinstance(settings, dict):
        for k, v in settings.items():
            if isinstance(v, str) and "$(" not in v and "${" not in v:
                table[str(k)] = v
    cur = str(raw)
    pat = re.compile(r"\$\(([^()]+)\)|\$\{([^}]+)\}")
    for _round in range(5):
        def _sub(m: Any) -> str:
            key_name = m.group(1) or m.group(2) or ""
            return table.get(key_name, "")
        nxt = pat.sub(_sub, cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _collect_pbx_setting_vals(pbx_path: Path, setting_key: str) -> list[tuple[str, dict[str, Any]]]:
    parsed = load_plist(pbx_path)
    objs = parsed.get("objects", {}) if isinstance(parsed, dict) else {}
    out: list[tuple[str, dict[str, Any]]] = []
    for o in objs.values():
        if not isinstance(o, dict) or o.get("isa") != "XCBuildConfiguration":
            continue
        bs = o.get("buildSettings")
        if not isinstance(bs, dict):
            continue
        val = bs.get(setting_key)
        if isinstance(val, str) and val.strip():
            out.append((val.strip(), bs))
    return out


def _resolve_plist_target(plist_arg: str, mode: str) -> tuple[Path, Path | None, str]:
    p = Path(plist_arg).expanduser().resolve()
    is_proj = p.is_dir() or p.suffix.lower() in (".xcodeproj", ".pbxproj")
    setting_key = "CODE_SIGN_ENTITLEMENTS" if mode == "entitlements" else "INFOPLIST_FILE"
    if not is_proj:
        return p, None, setting_key

    pbx_path, project_dir = _resolve_pbx(plist_arg)
    vals = _collect_pbx_setting_vals(pbx_path, setting_key)
    candidates: list[Path] = []
    for raw_v, bs in vals:
        expanded = _expand_build_vars(raw_v, project_dir, bs)
        ep = Path(expanded)
        cand = ep.resolve() if ep.is_absolute() else (project_dir / ep).resolve()
        candidates.append(cand)
    for cand in candidates:
        if cand.is_file():
            return cand, None, setting_key
    if candidates:
        return candidates[0], None, setting_key

    fallback_name = "Entitlements.plist" if mode == "entitlements" else "Info.plist"
    target = (project_dir / fallback_name).resolve()
    return target, pbx_path, setting_key


def _load_plist_data(path: Path) -> dict[str, Any]:
    if path.is_file() and path.stat().st_size > 0:
        data = plistlib.loads(path.read_bytes())
        if not isinstance(data, dict):
            raise ValueError(f"Plist root is not a dict: {path}")
        return data
    return {}


def _save_plist_data(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new_bytes = plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=False)
    old_bytes = path.read_bytes() if path.exists() else None
    if old_bytes == new_bytes:
        return
    if old_bytes is not None:
        bdir = _BACKUP_ROOT / "plist_backups"
        bdir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        bfile = bdir / f"{path.stem}_{ts}_{uuid.uuid4().hex[:6]}.plist"
        bfile.write_bytes(old_bytes)
    tmp_out = path.with_name(path.name + f".{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_out.write_bytes(new_bytes)
        os.replace(tmp_out, path)
    finally:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass


def _plist_cast_value(value: Any, value_type: str) -> Any:
    vt = (value_type or "string").strip().lower()
    if vt == "string":
        return "" if value is None else str(value)
    if vt == "bool":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if vt == "int":
        return int(value)
    if vt == "float":
        return float(value)
    if vt == "array":
        if isinstance(value, (list, tuple)):
            return list(value)
        if value is None:
            return []
        return [seg.strip() for seg in str(value).split(",") if seg.strip()]
    raise ValueError(f"Unsupported value_type: {value_type!r}")


def _plist_set_nested(data: dict[str, Any], dotted_key: str, val: Any) -> None:
    parts = [seg for seg in str(dotted_key).split(".") if seg]
    if not parts:
        raise ValueError("key must be non-empty for plist set")
    cur: dict[str, Any] = data
    for seg in parts[:-1]:
        nxt = cur.get(seg)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[seg] = nxt
        cur = nxt
    cur[parts[-1]] = val


def _plist_del_nested(data: dict[str, Any], dotted_key: str) -> None:
    parts = [seg for seg in str(dotted_key).split(".") if seg]
    cur: Any = data
    for seg in parts[:-1]:
        if not isinstance(cur, dict) or seg not in cur:
            return
        cur = cur[seg]
    if isinstance(cur, dict) and parts:
        cur.pop(parts[-1], None)


def _append_unique_items(target: list[Any], items: list[Any]) -> None:
    for it in items:
        if it not in target:
            target.append(it)


def _usage_text_map() -> dict[str, tuple[list[str], str]]:
    return {
        "camera": (["NSCameraUsageDescription"], "需要访问相机以拍摄照片"),
        "microphone": (["NSMicrophoneUsageDescription"], "需要访问麦克风以录制音频"),
        "photo": (
            ["NSPhotoLibraryUsageDescription", "NSPhotoLibraryAddUsageDescription"],
            "需要访问相册以读取或保存照片",
        ),
        "location": (["NSLocationWhenInUseUsageDescription"], "需要访问您的位置信息"),
        "bluetooth": (["NSBluetoothAlwaysUsageDescription"], "需要访问蓝牙以连接配件"),
        "contacts": (["NSContactsUsageDescription"], "需要访问通讯录"),
        "calendar": (["NSCalendarsUsageDescription"], "需要访问日历"),
    }


def _apply_info_special(tpl: str, data: dict[str, Any], value: Any) -> bool:
    if tpl == "ats_arbitrary":
        ats = data.get("NSAppTransportSecurity")
        if not isinstance(ats, dict):
            ats = {}
        ats["NSAllowsArbitraryLoads"] = True
        data["NSAppTransportSecurity"] = ats
        return True
    if tpl == "url_scheme":
        if value:
            scheme = str(value)
            url_name = str(value)
        else:
            scheme = "xcrossdemo"
            url_name = "com.xcross.scheme"
        raw_list = data.get("CFBundleURLTypes")
        url_types: list[Any] = list(raw_list) if isinstance(raw_list, list) else []
        exists = False
        for entry in url_types:
            if isinstance(entry, dict) and scheme in (entry.get("CFBundleURLSchemes") or []):
                exists = True
        if not exists:
            url_types.append({"CFBundleURLName": url_name, "CFBundleURLSchemes": [scheme]})
        data["CFBundleURLTypes"] = url_types
        return True
    bg_map = {
        "background_audio": "audio",
        "background_fetch": "fetch",
        "background_location": "location",
    }
    if tpl in bg_map:
        raw_modes = data.get("UIBackgroundModes")
        modes: list[Any] = list(raw_modes) if isinstance(raw_modes, list) else []
        _append_unique_items(modes, [bg_map[tpl]])
        data["UIBackgroundModes"] = modes
        return True
    return False


def _apply_info_template(tpl: str, data: dict[str, Any], value: Any) -> None:
    t = tpl.strip()
    if _apply_info_special(t, data, value):
        return
    table = _usage_text_map()
    if t not in table:
        raise ValueError(f"Unsupported info plist template: {tpl!r}")
    keys_list, default_text = table[t]
    text_val = value if isinstance(value, str) and value else default_text
    for k_name in keys_list:
        data[k_name] = text_val


def _ent_append_str_list(data: dict[str, Any], field: str, value: Any) -> None:
    if isinstance(value, (list, tuple)):
        items = [str(x) for x in value]
    elif value:
        items = [str(value)]
    else:
        items = []
    if not items:
        raise ValueError(f"Template requires non-empty value for {field}")
    raw_list = data.get(field)
    arr: list[Any] = list(raw_list) if isinstance(raw_list, list) else []
    _append_unique_items(arr, items)
    data[field] = arr


def _apply_ent_template(tpl: str, data: dict[str, Any], value: Any) -> None:
    t = tpl.strip()
    if t == "get_task_allow":
        data["get-task-allow"] = value if isinstance(value, bool) else True
    elif t == "keychain_group":
        _ent_append_str_list(data, "keychain-access-groups", value)
    elif t == "associated_domains":
        _ent_append_str_list(data, "com.apple.developer.associated-domains", value)
    elif t == "app_groups":
        _ent_append_str_list(data, "com.apple.security.application-groups", value)
    else:
        raise ValueError(f"Unsupported entitlements template: {tpl!r}")


def _plist_apply_action(
    data: dict[str, Any],
    action: str,
    key: str,
    value: Any,
    template: str,
    mode: str,
    value_type: str,
) -> None:
    act = (action or "set").strip().lower()
    if act == "set" and template.strip() and not str(key or "").strip():
        act = "template"
    if act == "set":
        val = _plist_cast_value(value, value_type)
        _plist_set_nested(data, key, val)
        return
    if act == "delete":
        _plist_del_nested(data, key)
        return
    if act == "template":
        tpl_name = template.strip() if template else str(key or "").strip()
        if not tpl_name:
            raise ValueError("template action requires template name")
        if mode == "entitlements":
            _apply_ent_template(tpl_name, data, value)
            return
        if mode == "info":
            _apply_info_template(tpl_name, data, value)
            return
        raise ValueError(f"Unsupported plist mode: {mode!r}")
    raise ValueError(f"Unsupported plist action: {action!r}")


def plist_edit(
    plist_path: str,
    action: str = "set",
    key: str = "",
    value: Any = None,
    template: str = "",
    mode: str = "info",
    value_type: str = "string",
) -> dict:
    if mode not in ("info", "entitlements"):
        raise ValueError(f"Unsupported plist mode: {mode!r}")
    target_path, pbx_to_bind, setting_key = _resolve_plist_target(plist_path, mode)
    data = _load_plist_data(target_path)
    _plist_apply_action(data, action, key, value, template, mode, value_type)
    _save_plist_data(target_path, data)

    if pbx_to_bind is not None:
        _pb_path, proj_dir = _resolve_pbx(str(pbx_to_bind))
        rel_val = os.path.relpath(target_path, proj_dir).replace("\\", "/")
        set_build_setting(str(pbx_to_bind), None, "Release", setting_key, rel_val)
        set_build_setting(str(pbx_to_bind), None, "Debug", setting_key, rel_val)

    return {
        "ok": True,
        "path": str(target_path),
        "data": _json_safe(data),
    }


def _shell_block_lines(oid: str, name: str, shell_script: str) -> str:
    lines = [
        oid + " /* ShellScript */ = {",
        "\tisa = PBXShellScriptBuildPhase;",
        "\tbuildActionMask = 2147483647;",
        "\tfiles = ();",
        "\tinputPaths = ();",
        "\tname = " + _quote_pbx(name) + ";",
        "\toutputPaths = ();",
        "\trunOnlyForDeploymentPostprocessing = 0;",
        "\tshellPath = /bin/sh;",
        "\tshellScript = " + _quote_pbx(shell_script) + ";",
        "};",
    ]
    return "\n".join(lines)


def add_shell_phase(
    xcodeproj: str,
    target_name: str | None,
    name: str,
    shell_script: str,
) -> dict:
    pbx_path, _project_dir = _resolve_pbx(xcodeproj)

    def run_edit(text_in: str) -> tuple[str, dict[str, Any]]:
        oid = _new_oid(text_in)
        blk = _shell_block_lines(oid, name, shell_script)
        text_out = _insert_object_into_section(text_in, "PBXShellScriptBuildPhase", blk)
        objs_list, proj_obj = _objects_from_text(text_out)
        tid, _tobj = _pick_target(objs_list, proj_obj, target_name)
        bps = _get_oid_list(text_out, tid, "buildPhases")
        if oid not in bps:
            nxt = list(bps)
            nxt.append(oid)
            text_out = _set_oid_list(text_out, tid, "buildPhases", nxt, {oid: "ShellScript"})
        return text_out, {"ok": True, "phase_id": oid}

    return _transact(pbx_path, run_edit)
