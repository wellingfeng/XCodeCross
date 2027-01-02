#!/usr/bin/env python3
"""
XCodeCross IDE Project Model

Reads & edits real .xcodeproj / .xcworkspace / .pbxproj / .xcscheme / .xcconfig /
.plist / .xcassets structures using XCodeCross's OpenStep AST parser, and extracts
Objective-C / Metal / C / C++ / Swift symbols for Xcode Jump Bar & Minimap marks.
"""

from __future__ import annotations

import base64
import json
import os
import plistlib
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

_IDE_DIR = Path(__file__).resolve().parent
_TOOLS_DIR = _IDE_DIR.parent
_PROJ_DIR = _TOOLS_DIR / "xcross-proj"
_PACK_DIR = _TOOLS_DIR / "xcross-pack"
XCROSS_ROOT = _TOOLS_DIR.parent

for _p in (str(_TOOLS_DIR), str(_PROJ_DIR), str(_PACK_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from openstep_plist import load_plist  # noqa: E402
from pbxproj_loader import (  # noqa: E402
    PRODUCT_TYPE_MAP,
    PbxProjectGraph,
    resolve_project_from_workspace,
)
from xcconfig import parse_xcconfig_file  # noqa: E402


PROFILER_EXTENSIONS = {
    ".trace",
    ".gputrace",
    ".xcresult",
    ".ips",
    ".crash",
    ".wpaprofile",
    ".ktrace",
    ".speedscope",
    ".xcross-profile",
    ".perfetto",
    ".folded",
}

BINARY_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".icns", ".tiff", ".tif"}

LANGUAGE_BY_EXT = {
    ".m": "objective-c",
    ".mm": "objective-cpp",
    ".h": "objective-c",
    ".hh": "cpp",
    ".hpp": "cpp",
    ".hxx": "cpp",
    ".c": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".metal": "metal",
    ".swift": "swift",
    ".xcconfig": "xcconfig",
    ".pbxproj": "pbxproj",
    ".plist": "xml",
    ".entitlements": "xml",
    ".storyboard": "xml",
    ".xib": "xml",
    ".xcscheme": "xml",
    ".xcworkspacedata": "xml",
    ".xml": "xml",
    ".json": "json",
    ".xcstrings": "json",
    ".md": "markdown",
    ".txt": "plaintext",
    ".sh": "shell",
    ".py": "python",
    ".modulemap": "c",
    ".s": "plaintext",
    ".S": "plaintext",
}


def detect_language(path: Path) -> str:
    name = path.name.lower()
    if name == "project.pbxproj":
        return "pbxproj"
    if name.endswith(".speedscope.json") or name.endswith(".json"):
        return "json"
    return LANGUAGE_BY_EXT.get(path.suffix.lower(), "plaintext")


def is_profiler_artifact(path: Path) -> bool:
    low = path.name.lower()
    if path.suffix.lower() in PROFILER_EXTENSIONS:
        return True
    if low in ("capture.json", "perfetto.json", "time-profile.xml", "report.html", "cpu.speedscope.json", "cpu.folded", "vm.json"):
        return True
    if low.endswith(".speedscope.json") or low.endswith(".perfetto.json"):
        return True
    if path.is_dir():
        if (path / "capture.json").exists() or (path / "report.html").exists() or (path / "time-profile.xml").exists():
            return True
    return False


def resolve_input_target(raw_path: str | Path) -> dict[str, Any]:
    """
    Resolve any opened path (.xcodeproj, .xcworkspace, project.pbxproj, source file,
    profiler artifact, or folder) into an IDE workspace descriptor.
    """
    p = Path(raw_path).expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(f"Path not found: {p}")

    # Profiler / trace / crash artifact
    if is_profiler_artifact(p):
        return {"kind": "profiler", "path": str(p), "name": p.name}

    # .xcworkspace or contents.xcworkspacedata
    if p.name.lower() == "contents.xcworkspacedata":
        p = p.parent
    if p.suffix.lower() == ".xcworkspace" and p.is_dir():
        # If this is project.xcworkspace inside a .xcodeproj, unwrap to .xcodeproj
        if p.parent.suffix.lower() == ".xcodeproj":
            return {"kind": "xcodeproj", "path": str(p.parent), "name": p.parent.stem}
        proj = resolve_project_from_workspace(p)
        return {"kind": "xcworkspace", "workspace": str(p), "path": str(proj), "name": p.stem}

    # .xcodeproj or project.pbxproj or .xcscheme inside .xcodeproj
    if p.name.lower() == "project.pbxproj":
        p = p.parent
    if p.suffix.lower() == ".xcscheme":
        for anc in p.parents:
            if anc.suffix.lower() == ".xcodeproj":
                return {
                    "kind": "xcodeproj",
                    "path": str(anc),
                    "name": anc.stem,
                    "selected_scheme": p.stem,
                }
    if p.suffix.lower() == ".xcodeproj" and p.is_dir():
        return {"kind": "xcodeproj", "path": str(p), "name": p.stem}

    # Plain file: check if an ancestor directory (up to 4 levels) contains a .xcodeproj
    if p.is_file():
        for anc in list(p.parents)[:4]:
            projs = sorted(anc.glob("*.xcodeproj"))
            if projs:
                return {
                    "kind": "xcodeproj",
                    "path": str(projs[0]),
                    "name": projs[0].stem,
                    "initial_file": str(p),
                }
        return {"kind": "file", "path": str(p), "name": p.name, "root_dir": str(p.parent)}

    # Generic directory: look for .xcworkspace or .xcodeproj inside
    projs = sorted(p.glob("*.xcodeproj"))
    if projs:
        return {"kind": "xcodeproj", "path": str(projs[0]), "name": projs[0].stem}
    ws = sorted(p.glob("*.xcworkspace"))
    if ws:
        proj = resolve_project_from_workspace(ws[0])
        return {"kind": "xcworkspace", "workspace": str(ws[0]), "path": str(proj), "name": ws[0].stem}

    return {"kind": "folder", "path": str(p), "name": p.name}


def _file_badge(name: str, is_dir: bool, isa: str = "", last_known_type: str = "") -> str:
    low = name.lower()
    if isa == "PBXProject":
        return "xcodeproj"
    if low.endswith(".xcodeproj"):
        return "xcodeproj"
    if low.endswith(".xcworkspace"):
        return "xcworkspace"
    if low.endswith(".xcassets"):
        return "xcassets"
    if low.endswith(".storyboard") or low.endswith(".xib"):
        return "storyboard"
    if low.endswith(".metal"):
        return "metal"
    if low.endswith(".m"):
        return "objc"
    if low.endswith(".mm"):
        return "objcpp"
    if low.endswith(".h") or low.endswith(".hpp"):
        return "header"
    if low.endswith(".swift"):
        return "swift"
    if low.endswith(".c") or low.endswith(".cpp") or low.endswith(".cc"):
        return "cpp"
    if low.endswith(".xcconfig"):
        return "xcconfig"
    if low.endswith(".plist") or low.endswith(".entitlements"):
        return "plist"
    if low.endswith(".md") or low == "readme":
        return "doc"
    if low.endswith(".framework") or low.endswith(".xcframework") or low.endswith(".dylib") or low.endswith(".tbd"):
        return "framework"
    if low.endswith(".app") or low.endswith(".metallib"):
        return "product"
    if low.endswith(".obj") or low.endswith(".usdz") or low.endswith(".scn"):
        return "mesh"
    if low.endswith((".png", ".jpg", ".jpeg", ".icns", ".svg")):
        return "image"
    if is_dir:
        return "folder_ref" if isa == "PBXFileReference" or last_known_type == "folder" else "group"
    return "file"


def _list_schemes(xcodeproj: Path, workspace: Path | None = None) -> list[dict[str, Any]]:
    schemes: list[dict[str, Any]] = []
    seen: set[str] = set()
    containers = [c for c in (workspace, xcodeproj) if c and c.exists()]
    for cont in containers:
        dirs = [cont / "xcshareddata" / "xcschemes"]
        ud = cont / "xcuserdata"
        if ud.exists():
            dirs.extend(ud.glob("*.xcuserdatad/xcschemes"))
        for d in dirs:
            if not d.exists():
                continue
            for f in sorted(d.glob("*.xcscheme")):
                if f.stem in seen:
                    continue
                seen.add(f.stem)
                info: dict[str, Any] = {
                    "name": f.stem,
                    "path": str(f),
                    "target": "",
                    "configuration": "Debug",
                    "sdk": "macosx",
                }
                try:
                    tree = ET.parse(f)
                    root = tree.getroot()
                    ref = root.find(".//BuildActionEntries/BuildActionEntry/BuildableReference")
                    if ref is not None:
                        info["target"] = ref.attrib.get("BlueprintName", "")
                        info["buildable_name"] = ref.attrib.get("BuildableName", "")
                    launch = root.find(".//LaunchAction")
                    if launch is not None and launch.attrib.get("buildConfiguration"):
                        info["configuration"] = launch.attrib["buildConfiguration"]
                except Exception:
                    pass
                low = (info["name"] + " " + info["target"]).lower()
                if "ios" in low:
                    info["sdk"] = "iphonesimulator"
                elif "tvos" in low:
                    info["sdk"] = "appletvsimulator"
                else:
                    info["sdk"] = "macosx"
                schemes.append(info)
    return schemes


class XcodeProjectWorkspace:
    """Rich view + mutation model over a real Xcode project (or standalone folder/file)."""

    def __init__(self, target: dict[str, Any]) -> None:
        self.kind: str = target["kind"]
        self.path: Path = Path(target["path"]).resolve()
        self.workspace_path: Path | None = Path(target["workspace"]).resolve() if target.get("workspace") else None
        self.name: str = target.get("name") or self.path.stem
        self.initial_file: str | None = target.get("initial_file")
        self.selected_scheme: str | None = target.get("selected_scheme")
        self.graph: PbxProjectGraph | None = None
        self.project_dir: Path = self.path.parent if self.path.is_file() else self.path
        if self.kind in ("xcodeproj", "xcworkspace"):
            self.graph = PbxProjectGraph(self.path)
            self.project_dir = self.graph.project_dir

    def reload(self) -> None:
        if self.kind in ("xcodeproj", "xcworkspace"):
            self.graph = PbxProjectGraph(self.path)
            self.project_dir = self.graph.project_dir

    def _build_target_membership_map(self) -> dict[str, list[str]]:
        """Map absolute normalized file path -> list of target names that compile/copy it."""
        if not self.graph:
            return {}
        g = self.graph
        membership: dict[str, list[str]] = {}
        for tid in g.project_obj.get("targets", []):
            tobj = g.obj(tid)
            tname = str(tobj.get("name") or tid)
            for pid in tobj.get("buildPhases", []):
                phase = g.obj(pid)
                for bfid in phase.get("files", []):
                    bf = g.obj(bfid)
                    fref_id = bf.get("fileRef")
                    if not fref_id:
                        continue
                    try:
                        fpath = str(g.resolve_node_path(fref_id)).lower()
                    except Exception:
                        continue
                    lst = membership.setdefault(fpath, [])
                    if tname not in lst:
                        lst.append(tname)
        return membership

    def _node_to_tree(self, oid: str, membership: dict[str, list[str]], depth: int = 0) -> dict[str, Any] | None:
        assert self.graph is not None
        g = self.graph
        obj = g.obj(oid)
        if not obj:
            return None
        isa = obj.get("isa", "")
        name = obj.get("name") or obj.get("path") or oid
        if "/" in name:
            name = name.rsplit("/", 1)[-1]

        if isa in ("PBXGroup", "PBXVariantGroup"):
            children: list[dict[str, Any]] = []
            for cid in obj.get("children", []):
                child_node = self._node_to_tree(cid, membership, depth + 1)
                if child_node is not None:
                    children.append(child_node)
            try:
                resolved = g.resolve_node_path(oid)
            except Exception:
                resolved = self.project_dir
            return {
                "id": oid,
                "isa": isa,
                "name": name,
                "path": str(resolved),
                "is_dir": True,
                "badge": _file_badge(name, True, isa=isa),
                "children": children,
            }

        if isa == "PBXFileSystemSynchronizedRootGroup":
            resolved = g.resolve_node_path(oid)
            children = self._fs_tree(resolved, max_depth=4)
            return {
                "id": oid,
                "isa": isa,
                "name": name,
                "path": str(resolved),
                "is_dir": True,
                "badge": "folder_ref",
                "children": children,
            }

        if isa == "PBXFileReference":
            resolved = g.resolve_node_path(oid)
            exists = resolved.exists()
            is_dir = resolved.is_dir() if exists else (obj.get("lastKnownFileType") == "folder")
            last_type = str(obj.get("lastKnownFileType") or obj.get("explicitFileType") or "")
            # Xcode displays filenames without extensions sometimes? Actually Xcode 26 hides .h/.m/.md in some styles or keeps them; let's provide both display & exact name
            node: dict[str, Any] = {
                "id": oid,
                "isa": isa,
                "name": name,
                "path": str(resolved),
                "exists": exists,
                "is_dir": is_dir,
                "file_type": last_type,
                "source_tree": obj.get("sourceTree", "<group>"),
                "badge": _file_badge(name, is_dir, isa=isa, last_known_type=last_type),
                "targets": membership.get(str(resolved).lower(), []),
            }
            if is_dir and exists and not name.lower().endswith((".xcassets", ".app", ".framework", ".xcframework", ".xcodeproj")):
                node["children"] = self._fs_tree(resolved, max_depth=3)
            return node

        return None

    def _fs_tree(self, directory: Path, max_depth: int = 4, depth: int = 0) -> list[dict[str, Any]]:
        if depth >= max_depth or not directory.exists() or not directory.is_dir():
            return []
        out: list[dict[str, Any]] = []
        try:
            entries = sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return []
        for entry in entries:
            if entry.name.startswith(".") and entry.name not in (".gitignore",):
                continue
            if entry.name in ("build", "DerivedData", "__pycache__", "node_modules"):
                continue
            is_dir = entry.is_dir()
            node: dict[str, Any] = {
                "id": f"fs:{entry}",
                "isa": "FSNode",
                "name": entry.name,
                "path": str(entry),
                "exists": True,
                "is_dir": is_dir,
                "badge": _file_badge(entry.name, is_dir),
                "targets": [],
            }
            if is_dir and not entry.name.lower().endswith((".xcassets", ".xcodeproj", ".xcworkspace", ".app", ".framework")):
                node["children"] = self._fs_tree(entry, max_depth=max_depth, depth=depth + 1)
            out.append(node)
        return out

    def get_summary(self) -> dict[str, Any]:
        if not self.graph:
            if self.kind == "file":
                tree = {
                    "id": f"fs:{self.path}",
                    "isa": "FSNode",
                    "name": self.path.name,
                    "path": str(self.path),
                    "is_dir": False,
                    "badge": _file_badge(self.path.name, False),
                }
            else:
                tree = {
                    "id": f"fs:{self.path}",
                    "isa": "FSNode",
                    "name": self.path.name,
                    "path": str(self.path),
                    "is_dir": True,
                    "badge": "group",
                    "children": self._fs_tree(self.path, max_depth=4),
                }
            return {
                "kind": self.kind,
                "name": self.name,
                "path": str(self.path),
                "project_dir": str(self.project_dir),
                "tree": tree,
                "targets": [],
                "schemes": [],
                "configurations": ["Debug", "Release"],
                "project_settings": {},
                "initial_file": self.initial_file or (str(self.path) if self.kind == "file" else None),
            }

        g = self.graph
        membership = self._build_target_membership_map()
        main_group_id = g.project_obj.get("mainGroup")
        children: list[dict[str, Any]] = []
        if main_group_id:
            mg = g.obj(main_group_id)
            for cid in mg.get("children", []):
                node = self._node_to_tree(cid, membership, depth=1)
                if node is not None:
                    children.append(node)

        root_tree = {
            "id": g.root_id,
            "isa": "PBXProject",
            "name": self.path.stem,
            "path": str(self.path),
            "is_dir": True,
            "badge": "xcodeproj",
            "children": children,
        }

        # Project build configurations & settings
        proj_cfg_list = g.obj(g.project_obj.get("buildConfigurationList"))
        configurations: list[str] = []
        proj_settings_by_cfg: dict[str, dict[str, Any]] = {}
        proj_xcconfig_by_cfg: dict[str, str] = {}
        for cid in proj_cfg_list.get("buildConfigurations", []):
            cfg = g.obj(cid)
            cname = str(cfg.get("name") or "Release")
            if cname not in configurations:
                configurations.append(cname)
            proj_settings_by_cfg[cname] = dict(cfg.get("buildSettings") or {})
            base_ref = cfg.get("baseConfigurationReference")
            if base_ref:
                proj_xcconfig_by_cfg[cname] = str(g.resolve_node_path(base_ref))

        # Targets metadata
        targets_info: list[dict[str, Any]] = []
        for tid in g.project_obj.get("targets", []):
            tobj = g.obj(tid)
            tname = str(tobj.get("name") or tid)
            ptype = str(tobj.get("productType") or "")
            tkind = PRODUCT_TYPE_MAP.get(ptype, ptype or "target")
            cfg_list = g.obj(tobj.get("buildConfigurationList"))
            t_settings: dict[str, dict[str, Any]] = {}
            t_xcconfigs: dict[str, str] = {}
            for cid in cfg_list.get("buildConfigurations", []):
                cfg = g.obj(cid)
                cname = str(cfg.get("name") or "Release")
                t_settings[cname] = dict(cfg.get("buildSettings") or {})
                base_ref = cfg.get("baseConfigurationReference")
                if base_ref:
                    t_xcconfigs[cname] = str(g.resolve_node_path(base_ref))

            # Build phases breakdown
            phases: list[dict[str, Any]] = []
            for pid in tobj.get("buildPhases", []):
                pobj = g.obj(pid)
                pisa = pobj.get("isa", "")
                pfiles: list[dict[str, str]] = []
                for bfid in pobj.get("files", []):
                    bf = g.obj(bfid)
                    fref = bf.get("fileRef")
                    if fref:
                        fobj = g.obj(fref)
                        fp = g.resolve_node_path(fref)
                        pfiles.append({"id": fref, "name": fobj.get("name") or fp.name, "path": str(fp)})
                phases.append({
                    "id": pid,
                    "isa": pisa,
                    "name": pobj.get("name") or pisa.replace("PBX", "").replace("BuildPhase", ""),
                    "files": pfiles,
                    "shell_script": pobj.get("shellScript") if pisa == "PBXShellScriptBuildPhase" else None,
                })

            deps = []
            for did in tobj.get("dependencies", []):
                dep = g.obj(did)
                if dep.get("target"):
                    deps.append(g.obj(dep["target"]).get("name") or dep["target"])

            # Detect default SDK from settings or target name
            first_cfg = next(iter(t_settings.values()), {})
            sdkroot = str(first_cfg.get("SDKROOT") or "").lower()
            if not sdkroot:
                low_name = tname.lower()
                if "ios" in low_name:
                    sdkroot = "iphoneos"
                elif "tvos" in low_name:
                    sdkroot = "appletvos"
                else:
                    sdkroot = "macosx"

            targets_info.append({
                "id": tid,
                "name": tname,
                "isa": tobj.get("isa", ""),
                "kind": tkind,
                "product_type": ptype,
                "product_name": str(tobj.get("productName") or tname),
                "sdkroot": sdkroot,
                "dependencies": deps,
                "build_settings": t_settings,
                "xcconfigs": t_xcconfigs,
                "phases": phases,
            })

        schemes = _list_schemes(self.path, self.workspace_path)
        if not schemes:
            for t in targets_info:
                if t["kind"] == "application":
                    schemes.append({
                        "name": t["name"],
                        "target": t["name"],
                        "configuration": "Debug" if "Debug" in configurations else (configurations[0] if configurations else "Release"),
                        "sdk": "iphonesimulator" if "iphone" in t["sdkroot"] else "macosx",
                    })

        # Pick default scheme: prefer macOS if present so 1:1 macOS Deferred Lighting runs smoothly, or user-selected
        default_scheme = self.selected_scheme
        if not default_scheme and schemes:
            mac_s = [s for s in schemes if "macos" in s["name"].lower()]
            default_scheme = mac_s[0]["name"] if mac_s else schemes[0]["name"]

        return {
            "kind": self.kind,
            "name": self.name,
            "path": str(self.path),
            "workspace": str(self.workspace_path) if self.workspace_path else None,
            "project_dir": str(self.project_dir),
            "tree": root_tree,
            "targets": targets_info,
            "schemes": schemes,
            "default_scheme": default_scheme,
            "configurations": configurations or ["Debug", "Release"],
            "project_settings": proj_settings_by_cfg,
            "project_xcconfigs": proj_xcconfig_by_cfg,
            "initial_file": self.initial_file,
        }


# ---------------------------------------------------------------------------
# Symbol extraction for Xcode Jump Bar & Minimap Marks
# ---------------------------------------------------------------------------
_RE_MARK = re.compile(r"^\s*(?://\s*MARK:\s*(.+)|#pragma\s+mark\s*-?\s*(.+))$")
_RE_OBJC_CLASS = re.compile(r"^\s*@(interface|implementation|protocol)\s+([A-Za-z_][A-Za-z0-9_]*(?:\s*\([^)]*\))?)")
_RE_OBJC_METHOD = re.compile(r"^\s*([-+])\s*\([^)]+\)\s*([A-Za-z_][A-Za-z0-9_:]*)")
_RE_METAL_ENTRY = re.compile(r"^\s*(vertex|fragment|kernel)\s+[A-Za-z0-9_:<>*&\s]+\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_RE_C_FUNC = re.compile(r"^(?:static\s+|inline\s+|extern\s+|const\s+)*[A-Za-z_][A-Za-z0-9_<>:*&\s]+\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*\{?\s*$")
_RE_STRUCT = re.compile(r"^\s*(?:typedef\s+)?(struct|enum|class|union)\s+([A-Za-z_][A-Za-z0-9_]*)")
_RE_SWIFT_DECL = re.compile(r"^\s*(?:public\s+|private\s+|internal\s+|fileprivate\s+|open\s+|static\s+|override\s+)*(class|struct|enum|protocol|extension|func)\s+([A-Za-z_][A-Za-z0-9_]*)")


def extract_symbols(text: str, language: str) -> list[dict[str, Any]]:
    symbols: list[dict[str, Any]] = []
    lines = text.splitlines()
    for idx, line in enumerate(lines, 1):
        m = _RE_MARK.match(line)
        if m:
            label = (m.group(1) or m.group(2) or "").strip()
            if label and label != "-":
                symbols.append({"kind": "mark", "name": label, "line": idx})
            continue
        if language in ("objective-c", "objective-cpp"):
            m = _RE_OBJC_CLASS.match(line)
            if m:
                symbols.append({"kind": m.group(1), "name": f"@{m.group(1)} {m.group(2)}", "line": idx})
                continue
            m = _RE_OBJC_METHOD.match(line)
            if m:
                symbols.append({"kind": "method", "name": f"{m.group(1)}{m.group(2)}", "line": idx})
                continue
        if language == "metal":
            m = _RE_METAL_ENTRY.match(line)
            if m:
                symbols.append({"kind": m.group(1), "name": f"{m.group(1)} {m.group(2)}()", "line": idx})
                continue
        if language == "swift":
            m = _RE_SWIFT_DECL.match(line)
            if m:
                symbols.append({"kind": m.group(1), "name": m.group(2), "line": idx})
                continue
        if language in ("c", "cpp", "objective-c", "objective-cpp", "metal"):
            m = _RE_STRUCT.match(line)
            if m:
                symbols.append({"kind": m.group(1), "name": m.group(2), "line": idx})
                continue
            if not line.startswith((" ", "\t")) and not line.lstrip().startswith(("#", "//", "/*", "*", "if", "for", "while", "switch", "return")):
                m = _RE_C_FUNC.match(line)
                if m and m.group(1) not in ("if", "for", "while", "switch", "return", "sizeof"):
                    symbols.append({"kind": "function", "name": f"{m.group(1)}()", "line": idx})
    return symbols[:300]


# ---------------------------------------------------------------------------
# File reading / writing / Plist / Asset Catalog / Search
# ---------------------------------------------------------------------------
def read_ide_file(path: Path) -> dict[str, Any]:
    path = path.resolve()
    if not path.exists():
        raise FileNotFoundError(f"File does not exist: {path}")

    # Asset Catalog (.xcassets directory)
    if path.is_dir() and path.suffix.lower() == ".xcassets":
        return read_xcassets(path)

    if path.is_dir():
        entries = [{"name": e.name, "path": str(e), "is_dir": e.is_dir(), "size": e.stat().st_size if e.is_file() else 0}
                   for e in sorted(path.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))]
        return {"kind": "directory", "path": str(path), "name": path.name, "entries": entries}

    ext = path.suffix.lower()
    stat = path.stat()

    if ext in BINARY_IMAGE_EXTS:
        raw = path.read_bytes()
        mime = {
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp", ".ico": "image/x-icon",
        }.get(ext, "application/octet-stream")
        return {
            "kind": "image",
            "path": str(path),
            "name": path.name,
            "size": stat.st_size,
            "mime": mime,
            "data_url": f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}",
        }

    # Plist (supports both binary & XML plists!)
    if ext in (".plist", ".entitlements"):
        raw = path.read_bytes()
        parsed_plist: Any = None
        plist_fmt = "xml"
        try:
            parsed_plist = plistlib.loads(raw)
            if raw.startswith(b"bplist"):
                plist_fmt = "binary"
                text = plistlib.dumps(parsed_plist, fmt=plistlib.FMT_XML).decode("utf-8", errors="replace")
            else:
                text = raw.decode("utf-8", errors="replace")
        except Exception:
            text = raw.decode("utf-8", errors="replace")
        return {
            "kind": "plist",
            "path": str(path),
            "name": path.name,
            "language": "xml",
            "size": stat.st_size,
            "mtime": stat.st_mtime,
            "format": plist_fmt,
            "content": text,
            "structured": _json_safe(parsed_plist),
            "symbols": [],
        }

    # Binary guard for huge/non-text files
    if stat.st_size > 8 * 1024 * 1024:
        return {
            "kind": "binary",
            "path": str(path),
            "name": path.name,
            "size": stat.st_size,
            "message": f"File too large for text editor ({stat.st_size / (1024*1024):.1f} MB)",
        }

    raw = path.read_bytes()
    if b"\x00" in raw[:4096]:
        # Hex preview for Mach-O / metallib / binary files
        preview_hex = raw[:512].hex(" ")
        return {
            "kind": "binary",
            "path": str(path),
            "name": path.name,
            "size": stat.st_size,
            "hex_preview": preview_hex,
            "message": f"Binary file ({stat.st_size:,} bytes)",
        }

    eol = "\r\n" if b"\r\n" in raw else "\n"
    text = raw.decode("utf-8", errors="replace")
    lang = detect_language(path)
    return {
        "kind": "text",
        "path": str(path),
        "name": path.name,
        "language": lang,
        "size": stat.st_size,
        "mtime": stat.st_mtime,
        "eol": "CRLF" if eol == "\r\n" else "LF",
        "content": text,
        "symbols": extract_symbols(text, lang),
    }


def _json_safe(val: Any) -> Any:
    if isinstance(val, dict):
        return {str(k): _json_safe(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_json_safe(v) for v in val]
    if isinstance(val, bytes):
        return f"<data {len(val)} bytes: {val[:24].hex()}>"
    if isinstance(val, (str, int, float, bool)) or val is None:
        return val
    return str(val)


def read_xcassets(xcassets_dir: Path) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for sub in sorted(xcassets_dir.rglob("Contents.json")):
        parent = sub.parent
        if parent == xcassets_dir:
            continue
        asset_type = parent.suffix.lstrip(".") or "group"
        rel = parent.relative_to(xcassets_dir).as_posix()
        try:
            meta = json.loads(sub.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            meta = {}
        previews: list[dict[str, Any]] = []
        for img in sorted(parent.iterdir()):
            if img.is_file() and img.suffix.lower() in BINARY_IMAGE_EXTS and img.stat().st_size < 4 * 1024 * 1024:
                previews.append({
                    "name": img.name,
                    "path": str(img),
                    "size": img.stat().st_size,
                })
        items.append({
            "name": parent.stem,
            "rel": rel,
            "type": asset_type,
            "path": str(parent),
            "meta": meta,
            "images": previews[:12],
        })
    return {
        "kind": "xcassets",
        "path": str(xcassets_dir),
        "name": xcassets_dir.name,
        "items": items,
    }


def write_ide_file(path: Path, content: str, preserve_eol: bool = True) -> dict[str, Any]:
    path = path.resolve()
    eol = "\n"
    if preserve_eol and path.exists():
        try:
            existing = path.read_bytes()
            if b"\r\n" in existing:
                eol = "\r\n"
        except OSError:
            pass
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if eol == "\r\n":
        normalized = normalized.replace("\n", "\r\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(normalized.encode("utf-8"))
    stat = path.stat()
    lang = detect_language(path)
    return {
        "ok": True,
        "path": str(path),
        "size": stat.st_size,
        "mtime": stat.st_mtime,
        "symbols": extract_symbols(content, lang),
    }


def update_pbxproj_build_setting(xcodeproj: Path, target_name: str | None, configuration: str, key: str, value: str) -> dict[str, Any]:
    """Safely update a build setting key in project.pbxproj (creates .bak first)."""
    pbx = xcodeproj / "project.pbxproj" if xcodeproj.is_dir() else xcodeproj
    if not pbx.exists():
        raise FileNotFoundError(f"project.pbxproj not found: {pbx}")

    graph = PbxProjectGraph(pbx)
    cfg_list_id = None
    if target_name:
        for tid in graph.project_obj.get("targets", []):
            tobj = graph.obj(tid)
            if tobj.get("name") == target_name:
                cfg_list_id = tobj.get("buildConfigurationList")
                break
    else:
        cfg_list_id = graph.project_obj.get("buildConfigurationList")
    if not cfg_list_id:
        raise ValueError(f"Configuration list not found for target={target_name}")

    target_cfg_id = None
    for cid in graph.obj(cfg_list_id).get("buildConfigurations", []):
        if graph.obj(cid).get("name") == configuration:
            target_cfg_id = cid
            break
    if not target_cfg_id:
        raise ValueError(f"Configuration '{configuration}' not found")

    raw_bytes = pbx.read_bytes()
    eol = "\r\n" if b"\r\n" in raw_bytes else "\n"
    text = raw_bytes.decode("utf-8", errors="replace")

    # Backup once
    bak = pbx.with_suffix(".pbxproj.xcross.bak")
    if not bak.exists():
        shutil.copy2(pbx, bak)

    # Locate the exact XCBuildConfiguration block by its 24-char OID
    block_pat = re.compile(
        rf"({re.escape(target_cfg_id)}\s*(?:/\*.*?\*/\s*)?=\s*\{{.*?buildSettings\s*=\s*\{{)(.*?)(\n\s*\}};)",
        re.DOTALL,
    )
    m = block_pat.search(text)
    if not m:
        raise ValueError(f"Could not locate buildSettings block for {target_cfg_id}")

    settings_body = m.group(2)
    escaped_val = value.replace("\\", "\\\\").replace('"', '\\"')
    needs_quote = bool(re.search(r"[^A-Za-z0-9_./-]", value)) or value == ""
    formatted_val = f'"{escaped_val}"' if needs_quote else value
    key_pat = re.compile(rf'^(\s*(?:"?{re.escape(key)}"?)\s*=\s*)(.+?)(;\s*)$', re.MULTILINE)
    if key_pat.search(settings_body):
        new_body = key_pat.sub(rf"\g<1>{formatted_val}\g<3>", settings_body, count=1)
    else:
        indent = "\t\t\t\t"
        new_body = settings_body + f"{eol}{indent}{key} = {formatted_val};"

    new_text = text[: m.start(2)] + new_body + text[m.end(2) :]
    pbx.write_bytes(new_text.encode("utf-8"))
    return {"ok": True, "configuration_id": target_cfg_id, "key": key, "value": value}


def search_in_project(root_dir: Path, query: str, *, case_sensitive: bool = False, use_regex: bool = False, max_results: int = 250) -> list[dict[str, Any]]:
    if not query:
        return []
    flags = 0 if case_sensitive else re.IGNORECASE
    pattern = re.compile(query if use_regex else re.escape(query), flags)
    results: list[dict[str, Any]] = []
    skip_dirs = {".git", "build", "DerivedData", ".xcassets", "node_modules", "__pycache__", ".ultragamestudio"}
    allowed_exts = set(LANGUAGE_BY_EXT.keys()) | {".xcconfig", ".plist", ".storyboard", ".xib", ".xcscheme"}

    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.endswith((".app", ".framework", ".xcframework", ".dSYM"))]
        for fn in filenames:
            fp = Path(dirpath) / fn
            if fp.suffix.lower() not in allowed_exts and fn != "project.pbxproj":
                continue
            try:
                if fp.stat().st_size > 2 * 1024 * 1024:
                    continue
                content = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for lineno, line in enumerate(content.splitlines(), 1):
                m = pattern.search(line)
                if m:
                    results.append({
                        "path": str(fp),
                        "rel": fp.relative_to(root_dir).as_posix(),
                        "line": lineno,
                        "col": m.start() + 1,
                        "preview": line.strip()[:180],
                    })
                    if len(results) >= max_results:
                        return results
    return results
