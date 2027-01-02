#!/usr/bin/env python3
"""Unified backend extension routes (/api/ext/*) for XCodeCross IDE."""

from __future__ import annotations

import base64
import datetime as _datetime
import importlib
import inspect
import json
import math
import os
import plistlib
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any

_IDE_DIR = Path(__file__).resolve().parent
_TOOLS_DIR = _IDE_DIR.parent
_PROJ_DIR = _TOOLS_DIR / "xcross-proj"
for _p in (str(_IDE_DIR), str(_PROJ_DIR), str(_TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_ROOT_DIR = Path(__file__).resolve().parents[2]
_UGS_TEMP = _ROOT_DIR / ".ultragamestudio" / "temp"
_BACKUP_DIR = _UGS_TEMP / "backup"

_BOOT_LOCK = threading.RLock()

_BODY_PARAM_NAMES = ("body", "req", "data", "opts", "options", "payload")
_INTERNAL_CTX_KEYS = {"app", "handler", "workspace", "bus", "build_mgr", "debug_mgr", "manager"}

ALIASES: dict[str, list[str]] = {
    "xcodeproj": ["xcodeproj", "project_path", "xcodeproj_path", "project", "proj_path"],
    "path": ["path", "file_path", "filepath", "file", "file_path_str"],
    "file_path": ["file_path", "path", "filepath", "file", "file_path_str"],
    "new_name": ["new_name", "new_path", "new_filename", "target_name", "new_rel_path"],
    "target": ["target", "target_name"],
    "target_name": ["target_name", "target"],
    "configuration": ["configuration", "config", "config_name"],
    "key": ["key", "setting", "setting_key", "name"],
    "value": ["value", "setting_value", "val"],
    "line": ["line", "line_number"],
    "character": ["character", "col", "column", "column_number"],
    "enabled": ["enabled", "enable"],
    "condition": ["condition", "cond"],
    "content": ["content", "text", "source_text"],
    "text": ["text", "content"],
    "group": ["group", "group_name"],
    "group_name": ["group_name", "group"],
    "phase": ["phase", "phase_kind", "phase_name"],
    "shell_script": ["shell_script", "script", "shellScript"],
    "script": ["script", "shell_script", "shellScript"],
    "delete_on_disk": ["delete_on_disk", "delete_from_disk", "remove_from_disk"],
    "delete_from_disk": ["delete_from_disk", "delete_on_disk", "remove_from_disk"],
    "trigger": ["trigger", "trigger_char", "trigger_character"],
    "trigger_char": ["trigger_char", "trigger", "trigger_character"],
    "exprs": ["exprs", "expressions", "expr_list"],
    "expr": ["expr", "expression"],
    "ref": ["ref", "variable_ref", "variable_path", "handle"],
    "udid": ["udid", "device_udid", "device_id"],
    "stream_id": ["stream_id", "id"],
    "newName": ["newName", "new_name"],
    "diagnostics": ["diagnostics", "diags"],
}


def _q(qs: dict, key: str, default: Any = "") -> Any:
    if not isinstance(qs, dict):
        return default
    v = qs.get(key, default)
    if isinstance(v, list):
        return v[0] if v else default
    return v if v is not None else default


def _to_bool(v: Any, default: bool = False) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    return default


def _is_within(child: Path, parent: Path) -> bool:
    try:
        c = os.path.normcase(str(child.resolve()))
        p = os.path.normcase(str(parent.resolve()))
        return os.path.commonpath([c, p]) == p and c != p
    except Exception:
        return False


def _json_safe(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, bytes):
        return f"<data {len(val)} bytes: {val[:24].hex()}>"
    if isinstance(val, (_datetime.datetime, _datetime.date)):
        return val.isoformat()
    if isinstance(val, Path):
        return str(val)
    if isinstance(val, dict):
        return {str(k): _json_safe(v) for k, v in val.items()}
    if isinstance(val, (list, tuple, set)):
        return [_json_safe(x) for x in val]
    if hasattr(val, "data") and isinstance(getattr(val, "data", None), int):
        try:
            return int(val.data)
        except Exception:
            pass
    return str(val)


def _param_cands(key: str) -> list[str]:
    out: list[str] = []
    for name in [key] + ALIASES.get(key, []):
        if name not in out:
            out.append(name)
    return out


def _clean_ctx_body(ctx: dict) -> dict:
    return {
        k: v for k, v in ctx.items()
        if k not in _INTERNAL_CTX_KEYS and k != "body" and not isinstance(v, Path)
    }


def call_flex(fn: Any, ctx: dict):
    ctx = ctx if isinstance(ctx, dict) else {"body": ctx}
    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
    except (TypeError, ValueError):
        try:
            return fn(**{k: v for k, v in _clean_ctx_body(ctx).items()})
        except TypeError:
            return fn()

    visible = [p for p in params if p.name != "self"]
    pos_params = [p for p in visible if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    req_pos = [p for p in pos_params if p.default is p.empty]

    if len(pos_params) == 1 and req_pos and pos_params[0].name in _BODY_PARAM_NAMES:
        pname = pos_params[0].name
        if pname in ctx and isinstance(ctx[pname], dict) and ctx[pname] is not ctx:
            return fn(ctx[pname])
        payload = ctx["body"] if isinstance(ctx.get("body"), dict) else _clean_ctx_body(ctx)
        return fn(payload)

    param_map = {p.name: p for p in visible if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)}
    values: dict[str, Any] = {}
    used_keys: set[str] = set()

    for p in visible:
        if p.name in param_map and p.name in ctx and p.name not in _INTERNAL_CTX_KEYS:
            v = ctx[p.name]
            if v is None and p.default is not p.empty and p.default is not None:
                continue
            values[p.name] = v
            used_keys.add(p.name)

    for k, v in ctx.items():
        if k in used_keys or k in _INTERNAL_CTX_KEYS or k == "body":
            continue
        for cand in _param_cands(k):
            if cand in param_map and cand not in values:
                p = param_map[cand]
                if v is None and p.default is not p.empty and p.default is not None:
                    continue
                values[cand] = v
                used_keys.add(k)
                break

    has_varkw = any(p.kind == p.VAR_KEYWORD for p in visible)
    if has_varkw:
        extra = _clean_ctx_body(ctx)
        for k, v in extra.items():
            if k in used_keys or k in values or k in param_map or not k.isidentifier():
                continue
            if isinstance(v, (str, int, float, bool, type(None), list, dict)):
                values[k] = v

    unfilled_req = [p for p in req_pos if p.name not in values]
    if len(unfilled_req) == 1:
        rem = [
            v for k, v in ctx.items()
            if k not in used_keys and k not in _INTERNAL_CTX_KEYS and k != "body"
            and isinstance(v, (str, int)) and not isinstance(v, bool)
        ]
        if len(rem) == 1:
            values[unfilled_req[0].name] = rem[0]

    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    for p in visible:
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD) or p.name not in values:
            continue
        if p.kind == p.POSITIONAL_ONLY:
            args.append(values[p.name])
        else:
            kwargs[p.name] = values[p.name]
    if has_varkw:
        for k, v in values.items():
            if k not in param_map and k not in kwargs:
                kwargs[k] = v
    return fn(*args, **kwargs)


def call_named(module_or_obj: Any, names: list[str], ctx: dict, required: bool = True):
    objs = module_or_obj if isinstance(module_or_obj, (list, tuple)) else [module_or_obj]
    for name in names:
        for obj in objs:
            if obj is None:
                continue
            fn = getattr(obj, name, None)
            if callable(fn):
                return call_flex(fn, ctx)
    if required:
        raise RuntimeError(f"Function not ready: {names}")
    return None


def _find_fn(objs: Any, names: list[str]) -> Any:
    obj_list = list(objs) if isinstance(objs, (list, tuple)) else [objs]
    for name in names:
        for o in obj_list:
            if o is not None:
                fn = getattr(o, name, None)
                if callable(fn):
                    return fn
    return None


def _send_response(handler: Any, payload: dict, status: int, send_json: Any = None) -> None:
    safe_payload = _json_safe(payload)
    sender = send_json if callable(send_json) else getattr(handler, "_send_json", None)
    if not callable(sender):
        raise RuntimeError("No JSON sender available on handler (expected _send_json or send_json)")
    use_two = True
    opaque = False
    try:
        sig = inspect.signature(sender)
        plist = [
            p for p in sig.parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        has_var = any(p.kind == p.VAR_POSITIONAL for p in sig.parameters.values())
        use_two = has_var or len(plist) >= 2
    except (TypeError, ValueError):
        opaque = True
    if opaque:
        try:
            sender(safe_payload, status)
        except TypeError:
            sender(safe_payload)
    elif use_two:
        sender(safe_payload, status)
    else:
        sender(safe_payload)


def _ensure_bootstrapped(app: Any) -> None:
    if app is None:
        return
    lock = getattr(app, "_ext_boot_lock_obj", None)
    with _BOOT_LOCK:
        if lock is None:
            lock = threading.RLock()
            try:
                app._ext_boot_lock_obj = lock
            except Exception:
                pass

    with lock:
        now = time.monotonic()
        if getattr(app, "_ext_lsp_mgr", None) is None and now >= getattr(app, "_ext_lsp_next_retry", 0.0):
            try:
                import importlib as _il
                _il.invalidate_caches()
                lm = _il.import_module("lsp_manager")
                get_mgr = getattr(lm, "get_lsp_manager", None)
                mgr = None
                if callable(get_mgr):
                    try:
                        mgr = call_flex(get_mgr, {"bus": getattr(app, "bus", None)})
                    except TypeError:
                        mgr = get_mgr()
                elif hasattr(lm, "LspManager"):
                    mgr = lm.LspManager(getattr(app, "bus", None))
                if mgr is not None:
                    app._ext_lsp_mgr = mgr
                    app._ext_lsp_error = None
            except Exception as exc:
                app._ext_lsp_error = str(exc)
                app._ext_lsp_next_retry = now + 2.0

        if not getattr(app, "_ext_debug_module_ok", False) and now >= getattr(app, "_ext_debug_next_retry", 0.0):
            try:
                import importlib as _il
                _il.invalidate_caches()
                de_mod = _il.import_module("debug_ext")
                app._ext_debug_module = de_mod
                app._ext_debug_module_ok = True
                app._ext_debug_ok = True
                app._ext_debug_error = None
            except Exception as exc:
                app._ext_debug_module_ok = False
                app._ext_debug_ok = False
                app._ext_debug_error = str(exc)
                app._ext_debug_next_retry = time.monotonic() + 2.0

        de_mod = getattr(app, "_ext_debug_module", None)
        if de_mod is not None:
            install_fn = getattr(de_mod, "install_debug_extensions", None)
            if callable(install_fn) and not getattr(app, "_ext_debug_install_done", False):
                if now >= getattr(app, "_ext_debug_install_next_retry", 0.0):
                    try:
                        _call_debug_installer(install_fn, app)
                        app._ext_debug_install_done = True
                        app._ext_debug_install_error = None
                    except Exception as exc:
                        app._ext_debug_install_error = str(exc)
                        app._ext_debug_install_next_retry = time.monotonic() + 5.0

        if getattr(app, "device_logs", None) is None:
            for alt_attr in ("device_log_mgr", "log_manager", "logs_mgr"):
                cand = getattr(app, alt_attr, None)
                if cand is not None and callable(getattr(cand, "start", None)):
                    try:
                        app.device_logs = cand
                        break
                    except Exception:
                        pass
        if getattr(app, "device_logs", None) is None and de_mod is not None:
            try:
                dlm_cls = getattr(de_mod, "DeviceLogManager", None)
                if callable(dlm_cls):
                    bus = getattr(app, "bus", None) or getattr(getattr(app, "debug_mgr", None), "bus", None)
                    app.device_logs = dlm_cls(bus)
            except Exception as exc:
                app._ext_device_logs_error = str(exc)

        app._ext_bootstrapped = True


def _get_lsp_mgr(app: Any) -> Any:
    _ensure_bootstrapped(app)
    mgr = getattr(app, "_ext_lsp_mgr", None)
    if mgr is None:
        err = getattr(app, "_ext_lsp_error", None) or "lsp_manager is not available"
        raise RuntimeError(f"lsp_manager unavailable: {err}")
    return mgr


def _get_lsp_targets(mgr: Any) -> list[Any]:
    session = getattr(mgr, "session", None)
    return [mgr, session] if session is not None else [mgr]


def _import_fresh(name: str) -> Any:
    importlib.invalidate_caches()
    return importlib.import_module(name)


def _debug_ext_module(app: Any = None) -> Any:
    mod = getattr(app, "_ext_debug_module", None) if app is not None else None
    if mod is not None:
        return mod
    mod = sys.modules.get("debug_ext")
    if mod is not None:
        return mod
    try:
        return _import_fresh("debug_ext")
    except Exception:
        return None


def _call_debug_installer(install_fn: Any, app: Any) -> Any:
    dm = getattr(app, "debug_mgr", None)
    try:
        sig = inspect.signature(install_fn)
        params = [
            p for p in sig.parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        first = params[0].name if params else ""
    except (TypeError, ValueError):
        first = "app"
    if first in ("dm", "debug_mgr", "manager"):
        return install_fn(dm)
    return install_fn(app)


def _as_dict_with_ok(res: Any, default_key: str = "result") -> dict:
    if isinstance(res, dict):
        out = dict(res)
        if "ok" not in out:
            out["ok"] = True
        return out
    if isinstance(res, list):
        return {"ok": True, default_key: res}
    return {"ok": True, default_key: res}


def _route_lsp_status(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    st = call_named(mgr, ["status", "get_status"], {}, required=False)
    out = dict(st) if isinstance(st, dict) else {"running": bool(st)}
    out["status"] = dict(out)
    out["ok"] = out.get("ok", True)
    if getattr(app, "_ext_lsp_error", None) and not out.get("running"):
        out["init_error"] = app._ext_lsp_error
    return out


def _lsp_project_args(app: Any, data: dict) -> tuple[str, str, str, str]:
    ws = getattr(app, "workspace", None)
    xp = (
        data.get("xcodeproj") or data.get("project")
        or (str(ws.path) if ws is not None and getattr(ws, "path", None) else "")
    )
    if not xp:
        raise ValueError("Missing xcodeproj and no workspace open")
    target = data.get("target") or data.get("target_name") or None
    configuration = data.get("configuration") or data.get("config") or "Debug"
    sdk = data.get("sdk") or "iphonesimulator"
    return str(xp), str(target) if target else "", str(configuration), str(sdk)


def _route_lsp_start(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    xp, target, configuration, sdk = _lsp_project_args(app, data)
    ctx = {
        "xcodeproj": xp, "path": xp, "target": target or None,
        "configuration": configuration, "sdk": sdk,
        "force": _to_bool(data.get("force"), False),
    }
    res = call_named(mgr, ["ensure_started", "start", "start_session"], ctx)
    out = dict(res) if isinstance(res, dict) else {"result": res}
    out["ok"] = out.get("ok", True)
    return out


def _route_lsp_restart(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    ws = getattr(app, "workspace", None)
    default_xp = str(ws.path) if ws is not None and getattr(ws, "path", None) else None
    ctx = {
        "xcodeproj": data.get("xcodeproj") or default_xp,
        "target": data.get("target") or data.get("target_name") or None,
        "configuration": data.get("configuration") or data.get("config") or None,
        "sdk": data.get("sdk") or None,
    }
    res = call_named(mgr, ["restart", "restart_session"], ctx)
    out = dict(res) if isinstance(res, dict) else {"result": res}
    out["ok"] = out.get("ok", True)
    return out


def _lsp_file_pos(data: dict) -> dict:
    fp = data.get("path") or data.get("file_path") or data.get("file") or ""
    return {
        "path": str(fp),
        "file_path": str(fp),
        "line": int(data.get("line", 1) or 1),
        "character": int(data.get("character", data.get("ch", data.get("col", data.get("column", 1)))) or 1),
        "ch": int(data.get("ch", data.get("character", data.get("col", 1))) or 1),
        "col": int(data.get("col", data.get("ch", data.get("character", 1))) or 1),
        "column": int(data.get("column", data.get("ch", data.get("character", 1))) or 1),
    }


def _route_lsp_open(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    fp = str(data.get("path") or data.get("file_path") or "")
    content = data.get("content", data.get("text")) if ("content" in data or "text" in data) else None
    res = call_named(_get_lsp_targets(mgr), ["did_open", "open"], {"path": fp, "text": content, "content": content})
    out = dict(res) if isinstance(res, dict) else {}
    out.setdefault("ok", True)
    return out


def _route_lsp_change(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    fp = str(data.get("path") or data.get("file_path") or "")
    content = data.get("content", data.get("text", ""))
    if content is None:
        content = ""
    res = call_named(_get_lsp_targets(mgr), ["did_change", "change"], {"path": fp, "text": content, "content": content})
    out = dict(res) if isinstance(res, dict) else {}
    out.setdefault("ok", True)
    return out


def _route_lsp_save(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    fp = str(data.get("path") or data.get("file_path") or "")
    ctx = {"path": fp}
    if "content" in data or "text" in data:
        content = data.get("content", data.get("text"))
        ctx["content"] = content
        ctx["text"] = content
    res = call_named(_get_lsp_targets(mgr), ["did_save", "save"], ctx)
    out = dict(res) if isinstance(res, dict) else {}
    out.setdefault("ok", True)
    return out


def _route_lsp_close(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    fp = str(data.get("path") or data.get("file_path") or "")
    res = call_named(_get_lsp_targets(mgr), ["did_close", "close"], {"path": fp})
    out = dict(res) if isinstance(res, dict) else {}
    out.setdefault("ok", True)
    return out


def _route_lsp_completion(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    ctx = _lsp_file_pos(data)
    trig = data.get("trigger_char", data.get("trigger", "")) or ""
    ctx["trigger_char"] = str(trig)
    ctx["trigger"] = str(trig)
    res = call_named(_get_lsp_targets(mgr), ["completion", "complete"], ctx)
    if isinstance(res, list):
        return {"ok": True, "items": res, "count": len(res)}
    out = dict(res) if isinstance(res, dict) else {"items": []}
    if not isinstance(out.get("items"), list):
        inner = out.get("result")
        out["items"] = inner.get("items", []) if isinstance(inner, dict) else (inner if isinstance(inner, list) else [])
    out.setdefault("ok", True)
    out.setdefault("count", len(out["items"]))
    return out


def _lsp_locations_route(method_names: list[str], list_fallback_key: str = "locations"):
    def run(app: Any, data: dict) -> dict:
        mgr = _get_lsp_mgr(app)
        res = call_named(_get_lsp_targets(mgr), method_names, _lsp_file_pos(data))
        if isinstance(res, list):
            return {"ok": True, list_fallback_key: res, "count": len(res)}
        out = dict(res) if isinstance(res, dict) else {}
        out.setdefault("ok", True)
        if list_fallback_key not in out:
            inner = out.get("result")
            if isinstance(inner, list):
                out[list_fallback_key] = inner
            elif isinstance(inner, dict) and list_fallback_key in inner:
                out[list_fallback_key] = inner[list_fallback_key]
        return out
    return run


def _route_lsp_hover(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    res = call_named(_get_lsp_targets(mgr), ["hover"], _lsp_file_pos(data))
    if isinstance(res, str):
        return {"ok": True, "markdown": res, "contents": res}
    out = dict(res) if isinstance(res, dict) else {}
    out.setdefault("ok", True)
    return out


def _route_lsp_signature_help(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    res = call_named(_get_lsp_targets(mgr), ["signature_help", "signatureHelp"], _lsp_file_pos(data))
    if isinstance(res, str):
        return {"ok": True, "signatures": [{"label": res, "parameters": []}], "activeSignature": 0, "activeParameter": 0}
    out = dict(res) if isinstance(res, dict) else {}
    if "signatures" not in out and isinstance(out.get("result"), dict):
        r = out["result"]
        out["signatures"] = r.get("signatures") or []
        out.setdefault("activeSignature", r.get("activeSignature", 0) or 0)
        out.setdefault("activeParameter", r.get("activeParameter", 0) or 0)
    sigs = out.get("signatures")
    if not isinstance(sigs, list):
        sigs = [sigs] if isinstance(sigs, dict) else []
        out["signatures"] = sigs
    out.setdefault("activeSignature", 0)
    out.setdefault("activeParameter", 0)
    out.setdefault("ok", True)
    return out


def _norm_ws_symbol(s: Any) -> dict:
    if not isinstance(s, dict):
        return {"name": str(s)}
    out = dict(s)
    loc = s.get("location") if isinstance(s.get("location"), dict) else {}
    rng = s.get("range") or loc.get("range") or {}
    st = rng.get("start") or {}
    uri = loc.get("uri") or s.get("uri") or ""
    if uri and "file" not in out:
        converted = None
        try:
            lm = _import_fresh("lsp_manager")
            u2p = getattr(lm, "uri_to_path", None)
            if callable(u2p):
                converted = u2p(uri)
        except Exception:
            converted = None
        if not converted:
            p = urllib.parse.unquote(urllib.parse.urlparse(str(uri)).path)
            if re.match(r"^/[A-Za-z]:", p):
                p = p[1:]
            converted = p
        out["file"] = converted
    if "line" not in out and "line" in st:
        out["line"] = int(st.get("line", 0) or 0) + 1
    if "character" not in out and "character" in st:
        out["character"] = int(st.get("character", 0) or 0) + 1
    if "container" not in out and s.get("containerName") is not None:
        out["container"] = s.get("containerName")
    return out


def _route_lsp_document_symbol(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    fp = str(data.get("path") or data.get("file_path") or "")
    res = call_named(_get_lsp_targets(mgr), ["document_symbol", "documentSymbol"], {"path": fp, "file_path": fp})
    if isinstance(res, list):
        return {"ok": True, "symbols": res, "count": len(res)}
    out = dict(res) if isinstance(res, dict) else {}
    if not isinstance(out.get("symbols"), list):
        alt = out.get("items")
        if not isinstance(alt, list) and isinstance(out.get("result"), list):
            alt = out["result"]
        out["symbols"] = alt if isinstance(alt, list) else []
    out.setdefault("ok", True)
    out.setdefault("count", len(out["symbols"]))
    return out


def _route_lsp_workspace_symbol(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    q = data.get("query", data.get("q", "")) or ""
    res = call_named(_get_lsp_targets(mgr), ["workspace_symbol", "workspaceSymbol"], {"query": str(q), "q": str(q)})
    if isinstance(res, list):
        syms = [_norm_ws_symbol(s) for s in res]
        return {"ok": True, "symbols": syms, "count": len(syms)}
    out = dict(res) if isinstance(res, dict) else {}
    syms = out.get("symbols")
    if not isinstance(syms, list):
        inner = out.get("result")
        syms = inner if isinstance(inner, list) else []
    out["symbols"] = [_norm_ws_symbol(s) for s in syms]
    out.setdefault("ok", True)
    out.setdefault("count", len(out["symbols"]))
    return out


def _route_lsp_rename(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    ctx = _lsp_file_pos(data)
    new_name = data.get("newName", data.get("new_name", ""))
    ctx["new_name"] = str(new_name)
    ctx["newName"] = str(new_name)
    res = call_named(_get_lsp_targets(mgr), ["rename", "rename_symbol"], ctx)
    if isinstance(res, dict):
        out = dict(res)
        out.setdefault("ok", True)
        return out
    return {"ok": True, "file_edits": res if isinstance(res, list) else []}


def _route_lsp_code_action(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    ctx = _lsp_file_pos(data)
    diags = data.get("diagnostics")
    ctx["diagnostics"] = diags
    ctx["diags"] = diags
    res = call_named(_get_lsp_targets(mgr), ["code_action", "codeAction"], ctx)
    if isinstance(res, list):
        actions = res
        out = {"ok": True}
    else:
        out = dict(res) if isinstance(res, dict) else {}
        actions = out.get("actions")
        if not isinstance(actions, list):
            actions = out.get("items") if isinstance(out.get("items"), list) else []
    norm = []
    for a in actions:
        if isinstance(a, dict):
            it = dict(a)
            it.setdefault("title", str(it.get("command") or "Action"))
            norm.append(it)
    out["actions"] = norm
    out.setdefault("ok", True)
    return out


def _route_lsp_format(app: Any, data: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    fp = str(data.get("path") or data.get("file_path") or "")
    content = data.get("content", data.get("text")) if ("content" in data or "text" in data) else None
    ctx = {"path": fp, "file_path": fp, "content": content, "text": content}
    res = call_named(_get_lsp_targets(mgr), ["format_text", "format", "formatting"], ctx)
    if isinstance(res, str):
        return {"ok": True, "formatted": res}
    out = dict(res) if isinstance(res, dict) else {}
    if "formatted" not in out:
        alt = out.get("text") or out.get("result")
        if isinstance(alt, str):
            out["formatted"] = alt
    out.setdefault("ok", True)
    return out


def _route_lsp_diagnostics_get(app: Any, qs: dict) -> dict:
    mgr = _get_lsp_mgr(app)
    fp = str(_q(qs, "path", "") or "")
    fn = getattr(mgr, "get_diagnostics", None)
    if callable(fn):
        diags = call_flex(fn, {"path": fp, "file_path": fp})
    else:
        sess = getattr(mgr, "session", None)
        store = getattr(sess, "diagnostics", {}) if sess is not None else {}
        diags = []
        for k, v in (store.items() if isinstance(store, dict) else []):
            if os.path.normcase(str(k)) == os.path.normcase(fp):
                diags = v
                break
    return {"ok": True, "diagnostics": list(diags or [])}


def _project_dir_of(app: Any, data: dict, from_qs: bool = False) -> Path | None:
    explicit = _q(data, "project_dir", "") if from_qs else (data.get("project_dir") or "")
    if explicit:
        return Path(str(explicit)).resolve()
    ws = getattr(app, "workspace", None)
    pd = getattr(ws, "project_dir", None) if ws is not None else None
    return Path(pd).resolve() if pd else None


def _route_ide_companion(app: Any, qs: dict) -> dict:
    fp = str(_q(qs, "path", "") or "")
    if not fp:
        raise ValueError("Missing path")
    pd = _project_dir_of(app, qs, from_qs=True)
    import compile_db
    comp = compile_db.find_companion(fp, str(pd) if pd else None)
    return {"ok": True, "companion": comp, "path": fp}


def _route_ide_symbols(app: Any, qs: dict) -> dict:
    pd = _project_dir_of(app, qs, from_qs=True)
    if pd is None:
        return {"ok": False, "error": "No workspace open", "symbols": []}
    query = str(_q(qs, "query", _q(qs, "q", "")) or "")
    limit = int(_q(qs, "limit", 80) or 80)
    import compile_db
    syms = compile_db.project_symbols(str(pd), query, limit)
    return {"ok": True, "symbols": list(syms or []), "count": len(syms or [])}


def _route_ide_files(app: Any, qs: dict) -> dict:
    pd = _project_dir_of(app, qs, from_qs=True)
    if pd is None:
        return {"ok": False, "error": "No workspace open", "files": [], "rel_files": []}
    max_files = int(_q(qs, "max_files", 5000) or 5000)
    import compile_db
    raw = compile_db.iter_project_files(Path(pd), max_files=max_files)
    files: list[str] = []
    rels: list[str] = []
    for item in raw or []:
        rp = ""
        if isinstance(item, dict):
            p_str = str(item.get("path") or item.get("abs_path") or "")
            rp = str(item.get("rel") or item.get("rel_path") or "")
        else:
            p_str = str(item)
        if not p_str:
            continue
        p = Path(p_str)
        abs_p = p.resolve() if p.is_absolute() else (Path(pd) / p).resolve()
        abs_s = str(abs_p).replace("\\", "/")
        if not rp:
            try:
                rp = abs_p.relative_to(Path(pd).resolve()).as_posix()
            except Exception:
                rp = abs_p.name
        else:
            rp = str(rp).replace("\\", "/").lstrip("/")
        files.append(abs_s)
        rels.append(rp)
    return {"ok": True, "files": files, "rel_files": rels, "count": len(files), "project_dir": str(pd)}


def _debug_publish(app: Any, dm: Any, event: str, payload: dict) -> None:
    for bus in (getattr(app, "bus", None), getattr(dm, "bus", None)):
        if bus is not None and callable(getattr(bus, "publish", None)):
            try:
                bus.publish(event, payload)
                return
            except Exception:
                continue


def _debug_save_bps(dm: Any) -> None:
    save = getattr(dm, "_save_breakpoints", None)
    if callable(save):
        try:
            save()
        except Exception:
            pass


def _debug_lldb_sync(dm: Any, command: str) -> str:
    proc = getattr(dm, "_proc", None)
    alive = False
    try:
        alive = proc is not None and proc.poll() is None
    except Exception:
        alive = False
    if not alive:
        return ""
    ex = getattr(dm, "_exec_sync", None)
    if callable(ex):
        try:
            return ex(command, timeout=10.0) or ""
        except TypeError:
            try:
                return ex(command) or ""
            except Exception:
                return ""
        except Exception:
            return ""
    return ""


def _bps_list(dm: Any) -> list:
    bps = getattr(dm, "breakpoints", None)
    if not isinstance(bps, list):
        bps = []
        try:
            dm.breakpoints = bps
        except Exception:
            pass
    return bps


def _find_line_bp(dm: Any, bp_id: Any, fp: str, line: int | None) -> Any:
    bps = _bps_list(dm)
    if bp_id:
        for bp in bps:
            if isinstance(bp, dict) and str(bp.get("id")) == str(bp_id):
                return bp
    if fp and line is not None:
        norm = os.path.normcase(str(Path(fp).resolve()))
        for bp in bps:
            if not isinstance(bp, dict):
                continue
            if bp.get("kind") in ("symbol", "exception"):
                continue
            bfile = str(bp.get("file") or "")
            try:
                bnorm = os.path.normcase(str(Path(bfile).resolve()))
            except Exception:
                bnorm = os.path.normcase(bfile)
            if bnorm == norm and int(bp.get("line") or 0) == int(line):
                return bp
    return None


def _route_debug_stop(app: Any, data: dict) -> dict:
    dm = getattr(app, "debug_mgr", None)
    if dm is None:
        return {"ok": False, "error": "debug_mgr not available"}
    fn = call_named([dm, app], ["stop_session", "stop"], {"body": body_dict(data)}, required=False)
    out = dict(fn) if isinstance(fn, dict) else {"ok": True}
    out.setdefault("ok", True)
    return out


def body_dict(data: Any) -> dict:
    return data if isinstance(data, dict) else {}


def _route_debug_bp_upsert(app: Any, body: dict) -> dict:
    dm = getattr(app, "debug_mgr", None)
    if dm is None:
        return {"ok": False, "error": "debug_mgr not available"}
    ctx = {**body, "body": body, "dm": dm}
    native = call_named([dm, app, _debug_ext_module(app)], ["upsert_breakpoint", "upsert_bp", "set_breakpoint"], ctx, required=False)
    if native is not None:
        out = dict(native) if isinstance(native, dict) else {"result": native}
        out.setdefault("ok", True)
        if not isinstance(out.get("breakpoints"), list):
            out["breakpoints"] = list(_bps_list(dm))
        return out

    kind = str(body.get("kind") or ("symbol" if body.get("symbol") and body.get("line") is None else "line"))
    bps = _bps_list(dm)

    if kind not in ("symbol", "exception"):
        fp = str(body.get("file") or body.get("path") or body.get("file_path") or "")
        line_val = body.get("line")
        if line_val is None:
            raise ValueError("Missing line for line breakpoint")
        line = int(line_val)
        cond = str(body.get("condition") or "") if "condition" in body else None
        found = _find_line_bp(dm, body.get("id") or body.get("bp_id"), fp, line)
        if found is not None:
            if cond is not None:
                found["condition"] = cond
            if "enabled" in body:
                en = _to_bool(body.get("enabled"), True)
                cur_en = bool(found.get("enabled", True))
                found["enabled"] = en
                if en != cur_en and callable(getattr(dm, "set_breakpoint_enabled", None)):
                    try:
                        dm.set_breakpoint_enabled(found["id"], en)
                    except Exception:
                        pass
            if kind:
                found["kind"] = kind
            _debug_save_bps(dm)
            if cond and found.get("lldb_ids"):
                c_escaped = cond.replace('"', '\\"')
                ids = " ".join(str(i) for i in found["lldb_ids"])
                _debug_lldb_sync(dm, f'breakpoint modify -c "{c_escaped}" {ids}')
            bp = found
        else:
            tog = getattr(dm, "toggle_breakpoint", None)
            if callable(tog):
                res = tog(fp, line, cond or "")
                bp = res.get("breakpoint") if isinstance(res, dict) else None
            else:
                bp = None
            if not isinstance(bp, dict):
                bp = _find_line_bp(dm, body.get("id") or body.get("bp_id"), fp, line)
            if not isinstance(bp, dict):
                bp = {
                    "id": str(body.get("id") or f"bp-{uuid.uuid4().hex[:8]}"),
                    "file": str(Path(fp).resolve()),
                    "name": Path(fp).name,
                    "line": line,
                    "enabled": True,
                    "condition": cond or "",
                    "hit_count": 0,
                }
                bps.append(bp)
            if "enabled" in body and not _to_bool(body.get("enabled"), True):
                bp["enabled"] = False
                if callable(getattr(dm, "set_breakpoint_enabled", None)):
                    try:
                        dm.set_breakpoint_enabled(bp["id"], False)
                    except Exception:
                        pass
            bp["kind"] = kind
            _debug_save_bps(dm)
            _debug_publish(app, dm, "breakpoints_changed", {"breakpoints": list(bps)})
        return {"ok": True, "breakpoint": bp, "breakpoints": list(_bps_list(dm))}

    bp_id = str(body.get("id") or body.get("bp_id") or f"bp-{uuid.uuid4().hex[:8]}")
    existing = None
    for item in bps:
        if isinstance(item, dict) and str(item.get("id")) == bp_id:
            existing = item
            break
    enabled = _to_bool(body.get("enabled"), True)
    condition = str(body.get("condition") or "")
    entry = existing if existing is not None else {}
    entry["id"] = bp_id
    entry["kind"] = kind
    entry["enabled"] = enabled
    entry["condition"] = condition
    entry.setdefault("hit_count", 0)
    entry["file"] = str(body.get("file") or entry.get("file") or "")
    entry["line"] = int(body.get("line") or entry.get("line") or 0)
    lldb_ids = entry.get("lldb_ids") if isinstance(entry.get("lldb_ids"), list) else []

    if kind == "symbol":
        sym = str(body.get("symbol") or body.get("name") or entry.get("symbol") or "")
        if not sym:
            raise ValueError("Missing symbol for symbol breakpoint")
        entry["symbol"] = sym
        entry["name"] = str(body.get("name") or f"sym:{sym}")
        cmd = f'breakpoint set --name "{sym.replace(chr(34), chr(92) + chr(34))}"'
        if condition:
            cmd += f' -c "{condition.replace(chr(34), chr(92) + chr(34))}"'
        entry.pop("exc_lang", None)
    else:
        lang = str(body.get("lang") or body.get("exc_lang") or body.get("language") or entry.get("exc_lang") or "c++")
        entry["exc_lang"] = lang
        entry["lang"] = lang
        entry["name"] = str(body.get("name") or f"exc:{lang}")
        cmd = f"breakpoint set --language-exception {lang}"

    if existing is None:
        entry["lldb_ids"] = lldb_ids
        bps.append(entry)

    if enabled:
        out_txt = _debug_lldb_sync(dm, cmd)
        if kind == "exception" and "error" in out_txt.lower():
            out_txt = _debug_lldb_sync(dm, f"breakpoint set -E {entry['exc_lang']}")
        found_ids = re.findall(r"Breakpoint\s+(\d+)", out_txt)
        if found_ids:
            entry["lldb_ids"] = [int(x) for x in dict.fromkeys(found_ids)]
    _debug_save_bps(dm)
    _debug_publish(app, dm, "breakpoints_changed", {"breakpoints": list(bps)})
    return {"ok": True, "breakpoint": dict(entry), "breakpoints": list(bps)}


def _route_debug_bp_delete(app: Any, body: dict) -> dict:
    dm = getattr(app, "debug_mgr", None)
    if dm is None:
        return {"ok": False, "error": "debug_mgr not available"}
    bp_id = body.get("id") or body.get("bp_id")
    ctx = {**body, "id": bp_id, "bp_id": bp_id, "body": body}
    native = call_named([dm, app], ["delete_breakpoint", "remove_breakpoint"], ctx, required=False)
    if native is not None:
        out = dict(native) if isinstance(native, dict) else {}
        out.setdefault("ok", True)
        out.setdefault("breakpoints", list(_bps_list(dm)))
        return out

    ids = body.get("ids") if isinstance(body.get("ids"), list) else ([bp_id] if bp_id else [])
    ids_str = {str(x) for x in ids if x is not None}
    fp = str(body.get("file") or body.get("path") or "")
    line_val = body.get("line")

    kept = []
    lldb_ids: list[str] = []
    for item in _bps_list(dm):
        match = False
        if isinstance(item, dict):
            if ids_str and str(item.get("id")) in ids_str:
                match = True
            elif fp and line_val is not None and int(item.get("line") or -1) == int(line_val):
                try:
                    if os.path.normcase(str(Path(str(item.get("file") or "")).resolve())) == os.path.normcase(str(Path(fp).resolve())):
                        match = True
                except Exception:
                    pass
        if match:
            if isinstance(item, dict):
                for lid in item.get("lldb_ids") or []:
                    lldb_ids.append(str(lid))
        else:
            kept.append(item)
    try:
        dm.breakpoints = kept
    except Exception:
        pass
    if lldb_ids:
        _debug_lldb_sync(dm, "breakpoint delete " + " ".join(lldb_ids))
    _debug_save_bps(dm)
    _debug_publish(app, dm, "breakpoints_changed", {"breakpoints": list(kept)})
    return {"ok": True, "breakpoints": list(kept)}


def _route_debug_expand(app: Any, body: dict) -> dict:
    dm = getattr(app, "debug_mgr", None)
    ref = body.get("ref") or body.get("variable_ref") or body.get("var_ref") or body.get("handle") or body.get("path") or body.get("id")
    ctx = dict(body)
    ctx["body"] = body
    ctx["dm"] = dm
    if ref is not None:
        ctx["ref"] = ref
        ctx["variable_ref"] = ref
        ctx["var_ref"] = ref
        ctx["handle"] = ref
        ctx["path"] = ref
    res = call_named(
        [dm, app, _debug_ext_module(app)],
        ["expand_variable", "expand_var", "expand", "variables"],
        ctx,
        required=True,
    )
    if isinstance(res, list):
        return {"ok": True, "children": res}
    out = dict(res) if isinstance(res, dict) else {}
    out.setdefault("ok", True)
    if not isinstance(out.get("children"), list):
        for alt_key in ("variables", "items"):
            if isinstance(out.get(alt_key), list):
                out["children"] = out[alt_key]
                break
        else:
            inner = out.get("result")
            out["children"] = inner if isinstance(inner, list) else []
    return out


def _route_debug_eval(app: Any, body: dict) -> dict:
    dm = getattr(app, "debug_mgr", None)
    exprs: list[Any] = []
    if isinstance(body.get("exprs"), list):
        exprs = list(body["exprs"])
    elif isinstance(body.get("expressions"), list):
        exprs = list(body["expressions"])
    elif body.get("expr") is not None or body.get("expression") is not None:
        exprs = [body.get("expr", body.get("expression"))]

    base_ctx = dict(body)
    base_ctx["dm"] = dm
    base_ctx["exprs"] = exprs
    base_ctx["expressions"] = exprs
    targets = [dm, app, _debug_ext_module(app)]
    batch = call_named(targets, ["evaluate_exprs", "eval_exprs", "eval_many"], {**base_ctx, "body": body}, required=False)
    if batch is None:
        fn_batch = _find_fn(targets, ["evaluate_expr"])
        if callable(fn_batch):
            batch = call_flex(fn_batch, {**base_ctx, "body": body})

    if batch is not None:
        raw_items = batch if isinstance(batch, list) else (batch.get("results") if isinstance(batch, dict) else None)
        if not isinstance(raw_items, list) and isinstance(batch, dict):
            for alt in ("items", "values"):
                if isinstance(batch.get(alt), list):
                    raw_items = batch[alt]
                    break
        norm_items: list = []
        for i, it in enumerate(raw_items or []):
            ex_s = str(exprs[i]) if i < len(exprs) else ""
            if isinstance(it, dict):
                entry = dict(it)
                entry.setdefault("expr", ex_s)
                entry.setdefault("ok", True)
            else:
                entry = {"expr": ex_s, "name": ex_s, "value": it, "summary": "" if it is None else str(it), "ok": True}
            norm_items.append(entry)
        out_b = {k: v for k, v in batch.items() if k not in ("results", "items", "values")} if isinstance(batch, dict) else {}
        out_b["ok"] = out_b.get("ok", True)
        out_b["results"] = norm_items
        return out_b

    fn = _find_fn(targets, ["eval_expr", "evaluate", "eval"])
    if fn is None:
        raise RuntimeError("Function not ready: ['evaluate_expr', 'evaluate_exprs', 'evaluate']")
    results = []
    for e in exprs:
        one_ctx = {
            **base_ctx,
            "dm": dm,
            "expr": str(e),
            "expression": str(e),
            "exprs": [str(e)],
            "body": {"expr": str(e), "expression": str(e)},
        }
        val = call_flex(fn, one_ctx)
        if isinstance(val, dict):
            item = dict(val)
            item.setdefault("expr", str(e))
            item.setdefault("ok", True)
        else:
            item = {"expr": str(e), "value": val, "result": val, "ok": True}
        results.append(item)
    return {"ok": True, "results": results}


def _watches_container(dm: Any) -> tuple[Any, str]:
    st = getattr(dm, "state", None)
    if isinstance(st, dict):
        if not isinstance(st.get("watches"), list):
            st["watches"] = []
        return st, "watches"
    if not isinstance(getattr(dm, "watches", None), list):
        try:
            dm.watches = []
        except Exception:
            pass
    return dm, "watches"


def _watch_expr(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        return str(item.get("expr") or item.get("expression") or item.get("name") or "")
    return str(item)


def _route_debug_watches_get(app: Any, qs: dict) -> dict:
    dm = getattr(app, "debug_mgr", None)
    if dm is None:
        return {"ok": True, "watches": []}
    cont, key = _watches_container(dm)
    return {"ok": True, "watches": list(cont.get(key) or [])}


def _route_debug_watch_add(app: Any, body: dict) -> dict:
    dm = getattr(app, "debug_mgr", None)
    if dm is None:
        return {"ok": False, "error": "debug_mgr not available"}
    expr = str(body.get("expr") or body.get("expression") or body.get("watch") or "").strip()
    if not expr:
        raise ValueError("Missing expr for watch")
    native = call_named([dm, app, _debug_ext_module(app)], ["add_watch", "watch_add"], {**body, "dm": dm, "expr": expr, "expression": expr, "body": body}, required=False)
    if native is not None:
        out = dict(native) if isinstance(native, dict) else {}
        out.setdefault("ok", True)
        if not isinstance(out.get("watches"), list):
            cont, key = _watches_container(dm)
            out["watches"] = list(cont.get(key) or [])
        return out

    cont, key = _watches_container(dm)
    watches = cont[key]
    entry = None
    for i, it in enumerate(watches):
        if _watch_expr(it) == expr:
            entry = dict(it) if isinstance(it, dict) else {"expr": expr}
            entry["expr"] = expr
            entry.setdefault("name", expr)
            watches[i] = entry
            break
    if entry is None:
        entry = {"expr": expr, "name": expr, "value": "", "type": ""}
        watches.append(entry)

    st = getattr(dm, "state", {})
    if isinstance(st, dict) and str(st.get("status") or "") == "paused":
        fn = _find_fn([dm, app], ["evaluate_expr", "eval_expr", "evaluate"])
        if callable(fn):
            try:
                val = call_flex(fn, {"dm": dm, "expr": expr, "expression": expr, "body": {"expr": expr}})
                if isinstance(val, dict):
                    entry["value"] = val.get("value", val.get("result", entry.get("value", "")))
                    entry["type"] = val.get("type", entry.get("type", ""))
                    if val.get("summary") is not None:
                        entry["summary"] = val.get("summary")
                elif val is not None:
                    entry["value"] = str(val)
            except Exception as exc:
                entry["error"] = str(exc)

    _debug_publish(app, dm, "debug_state", dm.get_state() if callable(getattr(dm, "get_state", None)) else {"watches": list(watches)})
    return {"ok": True, "watch": dict(entry), "watches": list(watches)}


def _route_debug_watch_remove(app: Any, body: dict) -> dict:
    dm = getattr(app, "debug_mgr", None)
    if dm is None:
        return {"ok": False, "error": "debug_mgr not available"}
    expr = str(body.get("expr") or body.get("expression") or body.get("name") or body.get("id") or "")
    native = call_named([dm, app, _debug_ext_module(app)], ["remove_watch", "delete_watch", "watch_remove"], {**body, "dm": dm, "expr": expr, "body": body}, required=False)
    if native is not None:
        out = dict(native) if isinstance(native, dict) else {}
        out.setdefault("ok", True)
        if not isinstance(out.get("watches"), list):
            cont, key = _watches_container(dm)
            out["watches"] = list(cont.get(key) or [])
        return out

    cont, key = _watches_container(dm)
    old = list(cont.get(key) or [])
    idx = body.get("index")
    new = []
    for i, it in enumerate(old):
        drop = False
        if expr and _watch_expr(it) == expr:
            drop = True
        if idx is not None:
            try:
                if i == int(idx):
                    drop = True
            except Exception:
                pass
        if not drop:
            new.append(it)
    cont[key] = new
    _debug_publish(app, dm, "debug_state", dm.get_state() if callable(getattr(dm, "get_state", None)) else {"watches": list(new)})
    return {"ok": True, "watches": list(new)}


def _read_attr_or_key(obj: Any, names: tuple[str, ...], default: Any = None) -> Any:
    for n in names:
        try:
            v = obj.get(n) if isinstance(obj, dict) else getattr(obj, n, None)
        except Exception:
            v = None
        if v is not None:
            return v
    return default


def _norm_stream_item(sid: Any, s: Any) -> dict:
    out: dict = {}
    if isinstance(s, dict):
        out.update(s)
    elif s is not None:
        for attr in ("stream_id", "id", "source", "udid", "process_name", "process", "running", "active", "pid", "started_at"):
            v = _read_attr_or_key(s, (attr,), None)
            if v is not None:
                out[attr] = v
    key = str(sid) if sid is not None else ""
    stream_id = str(out.get("stream_id") or out.get("id") or key)
    out["stream_id"] = stream_id
    out.setdefault("id", stream_id)
    out["source"] = out.get("source") or out.get("kind") or ""
    out["udid"] = out.get("udid") or ""
    out["process_name"] = out.get("process_name") or out.get("process") or ""
    if "running" not in out:
        out["running"] = bool(out.get("active", True))
    out["running"] = bool(out["running"])
    for internal_k in ("channel", "proc", "stop_ev", "thread", "stderr_thread", "backfill_thread", "pre_pids", "lines", "logs", "buffer"):
        out.pop(internal_k, None)
    return _json_safe(out)


def _route_logs_list(app: Any, qs: dict) -> dict:
    logs = getattr(app, "device_logs", None)
    if logs is None:
        return {"ok": True, "streams": []}
    for name in ("list_streams", "list", "streams_info", "get_streams", "streams"):
        fn = getattr(logs, name, None)
        if callable(fn):
            res = call_flex(fn, {})
            if isinstance(res, dict):
                raw = res.get("streams") or res.get("items") or []
            elif isinstance(res, (list, tuple)):
                raw = list(res)
            else:
                raw = []
            streams = []
            for item in raw:
                if isinstance(item, str):
                    st_map = getattr(logs, "streams", None)
                    if not isinstance(st_map, dict):
                        st_map = getattr(logs, "_streams", {})
                    sub = st_map.get(item) if isinstance(st_map, dict) else None
                    streams.append(_norm_stream_item(item, sub or {"stream_id": item}))
                elif isinstance(item, dict):
                    sid = item.get("stream_id") or item.get("id") or ""
                    streams.append(_norm_stream_item(sid, item))
            return {"ok": True, "streams": streams}
    st_map = getattr(logs, "streams", None)
    if not isinstance(st_map, dict):
        st_map = getattr(logs, "_streams", None)
    items_out = []
    if isinstance(st_map, dict):
        for k, v in list(st_map.items()):
            items_out.append(_norm_stream_item(k, v))
    return {"ok": True, "streams": items_out}


def _route_logs_start(app: Any, body: dict) -> dict:
    logs = getattr(app, "device_logs", None)
    if logs is None:
        return {"ok": False, "error": "device_logs not available (debug_ext not loaded)"}
    fn = _find_fn(logs, ["start", "start_stream", "open_stream"])
    if fn is None:
        return {"ok": False, "error": "device_logs start method not ready"}
    ctx = {k: v for k, v in body.items() if v is not None and k not in ("body",)}
    res = call_flex(fn, ctx)
    if isinstance(res, dict):
        out = dict(res)
        out.setdefault("ok", True)
        if "stream_id" not in out and "id" in out:
            out["stream_id"] = out["id"]
        return out
    return {"ok": True, "stream_id": res}


def _route_logs_stop(app: Any, body: dict) -> dict:
    logs = getattr(app, "device_logs", None)
    if logs is None:
        return {"ok": False, "error": "device_logs not available"}
    fn = _find_fn(logs, ["stop", "stop_stream", "close_stream"])
    if fn is None:
        return {"ok": False, "error": "device_logs stop method not ready"}
    sid = body.get("stream_id") or body.get("id") or ""
    if sid:
        try:
            res = call_flex(fn, {"stream_id": sid, "id": sid, "body": body})
        except TypeError:
            res = fn(sid)
    else:
        try:
            res = call_flex(fn, {"stream_id": "", "body": body})
        except TypeError:
            try:
                res = fn()
            except TypeError:
                st_map = getattr(logs, "streams", None)
                if not isinstance(st_map, dict):
                    st_map = getattr(logs, "_streams", {})
                keys = list(st_map.keys()) if isinstance(st_map, dict) else []
                res = {"stopped": [str(k) for k in keys if _safe_stop_one(fn, k)], "all": True}
    out = dict(res) if isinstance(res, dict) else {"stopped": res}
    out.setdefault("ok", True)
    return out


def _safe_stop_one(fn: Any, key: Any) -> bool:
    try:
        fn(stream_id=key)
        return True
    except Exception:
        return False


def _route_logs_history(app: Any, qs: dict) -> dict:
    logs = getattr(app, "device_logs", None)
    if logs is None:
        return {"ok": True, "logs": [], "lines": []}
    sid = str(_q(qs, "stream_id", _q(qs, "id", "")) or "")
    limit = int(_q(qs, "limit", 200) or 200)
    flt = str(_q(qs, "filter", "") or "")
    items: list = []
    fn = _find_fn(logs, ["history", "get_history", "logs"])
    if fn is not None:
        res = call_flex(fn, {"stream_id": sid, "id": sid, "limit": limit, "filter": flt, "filter_text": flt})
        if isinstance(res, dict):
            raw = res.get("logs", res.get("lines", res.get("items", [])))
            items = _as_list(raw)
        elif isinstance(res, (list, tuple)) or (hasattr(res, "__iter__") and not isinstance(res, (str, bytes))):
            try:
                items = list(res)
            except Exception:
                items = []
    else:
        st_map = getattr(logs, "streams", None)
        if not isinstance(st_map, dict):
            st_map = getattr(logs, "_streams", {})
        entry = st_map.get(sid) if isinstance(st_map, dict) else None
        if entry is None and isinstance(st_map, dict) and len(st_map) == 1 and not sid:
            entry = next(iter(st_map.values()))
        buf = _read_attr_or_key(entry, ("lines", "logs", "buffer", "history"), []) if entry is not None else []
        items = list(buf) if isinstance(buf, (list, tuple)) or (hasattr(buf, "__iter__") and not isinstance(buf, (str, bytes, dict))) else []
        if not items:
            hist = getattr(logs, "_history", None)
            if hist is None:
                raw_h = getattr(logs, "history", None)
                hist = raw_h if not callable(raw_h) else None
            if hist is not None and hasattr(hist, "__iter__"):
                for it in list(hist):
                    if sid and (not isinstance(it, dict) or str(it.get("stream_id") or "") != sid):
                        continue
                    items.append(it)
    if flt:
        needle = flt.lower()
        filtered = []
        for it in items:
            hay = ""
            if isinstance(it, dict):
                hay = str(it.get("text") or it.get("line") or it.get("message") or it.get("line_text") or json.dumps(_json_safe(it), ensure_ascii=False))
            else:
                hay = str(it)
            if needle in hay.lower():
                filtered.append(it)
        items = filtered
    if limit > 0:
        items = items[-limit:]
    return {"ok": True, "logs": items, "lines": items, "stream_id": sid}


def _as_list(val: Any) -> list:
    if val is None or isinstance(val, (str, bytes, dict)):
        return []
    if isinstance(val, list):
        return list(val)
    try:
        return list(val)
    except TypeError:
        return [val]


def _strip_surrounding_quotes(s: str) -> str:
    t = str(s or "").strip()
    if len(t) >= 2 and t.startswith('"') and t.endswith('"'):
        t = t[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return t


def _configs_of_object(g: Any, obj: dict) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    cl_id = obj.get("buildConfigurationList")
    cl = g.obj(cl_id) if cl_id else {}
    if not isinstance(cl, dict):
        return out
    for cid in cl.get("buildConfigurations") or []:
        cobj = g.obj(cid)
        if not isinstance(cobj, dict):
            continue
        cname = str(cobj.get("name") or cid)
        settings = cobj.get("buildSettings") or {}
        out[cname] = dict(settings) if isinstance(settings, dict) else {}
    return out


_PHASE_KIND_NAMES = {
    "PBXSourcesBuildPhase": ("Sources", "sources"),
    "PBXFrameworksBuildPhase": ("Frameworks", "frameworks"),
    "PBXResourcesBuildPhase": ("Resources", "resources"),
    "PBXHeadersBuildPhase": ("Headers", "headers"),
    "PBXShellScriptBuildPhase": ("ShellScript", "shell"),
    "PBXCopyFilesBuildPhase": ("Copy Files", "copy"),
}


def _phase_files_list(g: Any, pobj: dict) -> list[dict]:
    out: list[dict] = []
    for bfid in pobj.get("files") or []:
        bf = g.obj(bfid)
        if not isinstance(bf, dict):
            continue
        fref = bf.get("fileRef")
        fobj = g.obj(fref) if fref else {}
        if not isinstance(fobj, dict):
            fobj = {}
        path_str = ""
        if fref:
            try:
                path_str = str(g.resolve_node_path(fref))
            except Exception:
                path_str = str(fobj.get("path") or "")
        name = fobj.get("name") or (Path(path_str).name if path_str else str(fref or bfid))
        out.append({
            "id": fref or bfid,
            "file_ref": fref or "",
            "build_file": bfid,
            "name": name,
            "path": path_str,
        })
    return out


def _phase_dict(g: Any, pid: str, tname: str) -> dict | None:
    pobj = g.obj(pid)
    if not isinstance(pobj, dict):
        return None
    isa = str(pobj.get("isa") or "")
    def_name, kind = _PHASE_KIND_NAMES.get(isa, (isa.replace("PBX", "").replace("BuildPhase", "") or "Phase", "other"))
    name = str(pobj.get("name") or def_name)
    item = {
        "id": pid,
        "isa": isa,
        "name": name,
        "display_name": name,
        "default_name": def_name,
        "kind": kind,
        "target": tname,
        "files": _phase_files_list(g, pobj),
    }
    if isa == "PBXShellScriptBuildPhase" or pobj.get("shellScript") is not None:
        item["shell_script"] = pobj.get("shellScript") or ""
    return item


def _expand_path_setting(raw: Any, project_dir: Path, extra_settings: dict | None = None) -> Path | None:
    if not raw or not isinstance(raw, str):
        return None
    val = _strip_surrounding_quotes(raw)
    if extra_settings:
        for k, v in extra_settings.items():
            if isinstance(v, (str, int)):
                val = val.replace(f"$({k})", str(v)).replace(f"${{{k}}}", str(v))
    for token in ("$(SRCROOT)", "${SRCROOT}", "$(PROJECT_DIR)", "${PROJECT_DIR}"):
        val = val.replace(token, str(project_dir))
    if "$(" in val or "${" in val:
        return None
    p = Path(val)
    if not p.is_absolute():
        p = project_dir / p
    return Path(os.path.normpath(str(p)))


def _find_project_file(project_dir: Path, explicit: Path | None, pattern: str) -> str:
    skip_parts = {".git", ".ultragamestudio", "DerivedData", "build", "Build", "xc_build_sim", "xc_dist_sim", ".xcbuild"}
    bad_suffixes = {".app", ".xcarchive", ".xcodeproj", ".framework", ".appex"}

    def excluded(p: Path) -> bool:
        try:
            rel_parts = p.relative_to(project_dir).parts
        except Exception:
            rel_parts = p.parts
        for part in rel_parts[:-1]:
            if part in skip_parts:
                return True
            for suf in bad_suffixes:
                if part.endswith(suf):
                    return True
        return False

    if explicit is not None and explicit.is_file() and not excluded(explicit):
        return str(explicit.resolve())
    try:
        for cand in sorted(project_dir.rglob(pattern)):
            if cand.is_file() and not excluded(cand):
                return str(cand.resolve())
    except Exception:
        pass
    return ""


def _route_project_overview(app: Any, qs: dict) -> dict:
    ws = getattr(app, "workspace", None)
    if ws is None:
        return {"ok": False, "error": "No workspace open"}
    try:
        summary = ws.get_summary()
    except Exception as exc:
        summary = {"error": str(exc)}
    if not isinstance(summary, dict):
        summary = {}

    graph = getattr(ws, "graph", None)
    pd = Path(getattr(ws, "project_dir", None) or (Path(ws.path).parent if getattr(ws, "path", None) else ".")).resolve()
    if graph is None:
        targets = summary.get("targets") or []
        for t in targets:
            if isinstance(t, dict):
                bs = t.get("build_settings") if isinstance(t.get("build_settings"), dict) else {}
                t["settings"] = bs
                t.setdefault("phases", [])
        proj_settings = summary.get("project_settings") if isinstance(summary.get("project_settings"), dict) else {}
        flat: dict = {}
        first_cfg = next(iter(proj_settings.values()), None)
        if isinstance(first_cfg, dict):
            flat = dict(first_cfg)
        return {
            **summary,
            "ok": True,
            "project_dir": str(pd),
            "build_settings": proj_settings,
            "project_settings_by_config": proj_settings,
            "settings": proj_settings,
            "project_settings": flat,
            "build_settings_flat": flat,
            "phases": {},
            "phases_by_target": {},
            "all_phases": [],
            "info_plist": _find_project_file(pd, None, "Info.plist"),
            "entitlements": _find_project_file(pd, None, "*.entitlements"),
        }

    po = graph.project_obj if isinstance(graph.project_obj, dict) else {}
    proj_cfg_map = _configs_of_object(graph, po)
    configurations: list[str] = list(proj_cfg_map.keys()) or list(summary.get("configurations") or ["Debug", "Release"])

    summary_targets = {}
    for t in summary.get("targets") or []:
        if isinstance(t, dict):
            summary_targets[str(t.get("id"))] = t
            summary_targets[str(t.get("name"))] = t

    targets_out: list[dict] = []
    phases_by_target: dict[str, list] = {}
    all_phases: list[dict] = []
    merged_settings_by_cfg: dict[str, dict] = {}

    target_oids = list(po.get("targets") or [])
    for tid in target_oids:
        tobj = graph.obj(tid)
        if not isinstance(tobj, dict):
            continue
        tname = str(tobj.get("name") or tid)
        bs_map = _configs_of_object(graph, tobj)
        base_t = dict(summary_targets.get(str(tid)) or summary_targets.get(tname) or {})
        base_t.update({
            "id": tid,
            "name": tname,
            "isa": tobj.get("isa", "PBXNativeTarget"),
            "product_name": tobj.get("productName") or base_t.get("product_name") or tname,
            "product_type": tobj.get("productType") or base_t.get("product_type") or "",
        })
        base_t["build_settings"] = bs_map
        base_t["settings"] = bs_map
        phases: list[dict] = []
        for pid in tobj.get("buildPhases") or []:
            ph = _phase_dict(graph, str(pid), tname)
            if ph is not None:
                phases.append(ph)
                all_phases.append(ph)
        base_t["phases"] = phases
        phases_by_target[tname] = phases
        targets_out.append(base_t)
        for cfg_name, settings in bs_map.items():
            merged_settings_by_cfg.setdefault(cfg_name, {}).update(settings)

    flat_debug: dict = {}
    for cfg_pref in ("Debug", configurations[0] if configurations else "Debug"):
        if cfg_pref in proj_cfg_map:
            flat_debug = dict(proj_cfg_map[cfg_pref])
            break

    app_like_t = next(
        (t for t in targets_out if "application" in str(t.get("product_type", "")).lower() or "app" in str(t.get("name", "")).lower()),
        targets_out[0] if targets_out else None,
    )
    cand_cfgs: list[dict] = []
    if app_like_t is not None:
        tbs = app_like_t.get("build_settings") or {}
        if isinstance(tbs, dict):
            for pref in ("Debug", configurations[0] if configurations else "Debug", *list(tbs.keys())):
                if pref in tbs and isinstance(tbs[pref], dict):
                    cand_cfgs.append(tbs[pref])
    cand_cfgs.extend([proj_cfg_map.get(c) for c in configurations if isinstance(proj_cfg_map.get(c), dict)])

    info_explicit = None
    ent_explicit = None
    for bs in cand_cfgs:
        if info_explicit is None:
            info_explicit = _expand_path_setting(bs.get("INFOPLIST_FILE"), pd, bs)
        if ent_explicit is None:
            ent_explicit = _expand_path_setting(bs.get("CODE_SIGN_ENTITLEMENTS"), pd, bs)

    info_plist_path = _find_project_file(pd, info_explicit, "Info.plist")
    ent_path = _find_project_file(pd, ent_explicit, "*.entitlements")

    return {
        **summary,
        "ok": True,
        "project_dir": str(pd),
        "targets": targets_out,
        "configurations": configurations,
        "build_settings": proj_cfg_map,
        "project_settings_by_config": proj_cfg_map,
        "settings": proj_cfg_map,
        "project_settings": flat_debug,
        "build_settings_flat": flat_debug,
        "target_settings_by_config": {t["name"]: t["build_settings"] for t in targets_out},
        "phases": phases_by_target,
        "phases_by_target": phases_by_target,
        "all_phases": all_phases,
        "info_plist": info_plist_path,
        "entitlements": ent_path,
    }


def _route_project_plist_get(app: Any, qs: dict) -> dict:
    raw_p = str(_q(qs, "path", "") or "")
    if not raw_p:
        ov = _route_project_overview(app, {})
        if not ov.get("ok"):
            return {"ok": False, "error": ov.get("error") or "Missing path"}
        raw_p = ov.get("entitlements") if _q(qs, "mode", "") == "entitlements" and ov.get("entitlements") else ov.get("info_plist")
    if not raw_p:
        raise FileNotFoundError("No plist path provided and no Info.plist found")
    p = Path(str(raw_p)).resolve()
    raw = p.read_bytes()
    data = plistlib.loads(raw) if raw.strip() else {}
    fmt = "binary" if raw.startswith(b"bplist") else "xml"
    return {"ok": True, "path": str(p), "data": _json_safe(data), "format": fmt}


def _strip_none_values(val: Any) -> Any:
    if val is None:
        return ""
    if isinstance(val, dict):
        return {str(k): _strip_none_values(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_strip_none_values(x) for x in val]
    return val


def _cast_plist_value(value: Any, value_type: Any, old_value: Any, has_old: bool) -> Any:
    vt = str(value_type or "").strip().lower()
    if isinstance(value, (bool, int, float, list, dict)):
        return _strip_none_values(value)
    if value is None:
        if vt in ("bool", "boolean"):
            return False
        return ""
    s = str(value)
    if vt in ("bool", "boolean"):
        return s.strip().lower() in ("1", "true", "yes", "on")
    if vt == "number":
        t = s.strip()
        try:
            if re.fullmatch(r"[+-]?\d+", t):
                return int(t)
            return float(t)
        except Exception as exc:
            raise ValueError(f"Invalid number for plist value: {value!r}") from exc
    if vt == "int":
        try:
            return int(s.strip())
        except Exception as exc:
            raise ValueError(f"Invalid int for plist value: {value!r}") from exc
    if vt == "float":
        try:
            return float(s.strip())
        except Exception as exc:
            raise ValueError(f"Invalid float for plist value: {value!r}") from exc
    if vt == "json":
        try:
            return _strip_none_values(json.loads(s))
        except Exception as exc:
            raise ValueError(f"Invalid JSON for plist value: {value!r}: {exc}") from exc
    if has_old and isinstance(old_value, bool):
        if value in ("YES", "true", "TRUE"):
            return True
        if value in ("NO", "false", "FALSE"):
            return False
    return value


def _plist_locate(data: dict, key: str) -> tuple[dict | None, str]:
    if key in data:
        return data, key
    if "." in key:
        parts = [seg for seg in key.split(".") if seg]
        cur: Any = data
        for seg in parts[:-1]:
            if not isinstance(cur, dict) or seg not in cur:
                break
            cur = cur[seg]
        if isinstance(cur, dict) and parts and parts[-1] in cur:
            return cur, parts[-1]
    return data, key


def _plist_set(data: dict, key: str, val: Any) -> None:
    parent, leaf = _plist_locate(data, key)
    if parent is None:
        parent = data
    parent[leaf] = val


def _plist_pop(data: dict, key: str) -> None:
    parent, leaf = _plist_locate(data, key)
    if isinstance(parent, dict):
        parent.pop(leaf, None)


def _write_plist_checked(p: Path, data: dict, backup: bool = True) -> None:
    _BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    old_bytes = p.read_bytes() if p.exists() else None
    backup_path = None
    if backup and old_bytes is not None:
        ts = time.strftime("%Y%m%d_%H%M%S")
        backup_path = _BACKUP_DIR / f"{p.name}.{ts}_{uuid.uuid4().hex[:6]}.bak"
        backup_path.write_bytes(old_bytes)
    new_bytes = plistlib.dumps(_strip_none_values(data), fmt=plistlib.FMT_XML, sort_keys=False)
    tmp_out = p.with_name(p.name + f".{uuid.uuid4().hex[:8]}.tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp_out.write_bytes(new_bytes)
        os.replace(tmp_out, p)
        check = plistlib.loads(p.read_bytes())
        if not isinstance(check, dict):
            raise ValueError("Plist root verification failed (not dict)")
    except Exception:
        if old_bytes is not None and p.exists():
            p.write_bytes(old_bytes)
        raise
    finally:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass


def _route_project_plist_post(app: Any, body: dict) -> dict:
    raw_p = str(body.get("path") or "")
    mode = str(body.get("mode") or "info")
    if not raw_p:
        ov = _route_project_overview(app, {})
        if not ov.get("ok"):
            raise ValueError("Missing path and no workspace open")
        raw_p = (ov.get("entitlements") if mode == "entitlements" else ov.get("info_plist")) or ""
    if not raw_p:
        raise ValueError("Missing plist path")
    p = Path(raw_p).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = p.read_bytes() if p.exists() else b""
    data = plistlib.loads(raw) if raw.strip() else {}
    if not isinstance(data, dict):
        raise ValueError(f"Plist root is not a dict: {p}")

    action = str(body.get("action") or "set").strip().lower()
    key = str(body.get("key") or body.get("name") or "")
    template = str(body.get("template") or "")
    value = body.get("value")

    if action == "set" and template.strip() and not key.strip():
        action = "template"

    if action == "set":
        if not key:
            raise ValueError("key is required for plist set")
        parent, leaf = _plist_locate(data, key)
        has_old = isinstance(parent, dict) and leaf in parent
        old_v = parent.get(leaf) if has_old else None
        val = _cast_plist_value(value, body.get("value_type"), old_v, has_old)
        _plist_set(data, key, val)
    elif action == "delete":
        if not key:
            raise ValueError("key is required for plist delete")
        _plist_pop(data, key)
    elif action == "template":
        tpl = template or key
        if not tpl:
            raise ValueError("template action requires template name")
        import project_ext as pe
        if mode == "entitlements":
            fn = getattr(pe, "_apply_ent_template", None)
        else:
            fn = getattr(pe, "_apply_info_template", None)
        if callable(fn):
            fn(tpl, data, value)
        else:
            _backup_and_pe_plist_edit(p, action="template", key=key, value=value, template=tpl, mode=mode, value_type=body.get("value_type"))
            data = plistlib.loads(p.read_bytes())
            ws = getattr(app, "workspace", None)
            if ws is not None and callable(getattr(ws, "reload", None)):
                try:
                    ws.reload()
                except Exception:
                    pass
            return {"ok": True, "path": str(p), "data": _json_safe(data)}
    else:
        raise ValueError(f"Unsupported plist action: {action!r}")

    _write_plist_checked(p, data, backup=True)
    ws = getattr(app, "workspace", None)
    if ws is not None and callable(getattr(ws, "reload", None)):
        try:
            ws.reload()
        except Exception:
            pass
    data_out = plistlib.loads(p.read_bytes())
    return {"ok": True, "path": str(p), "data": _json_safe(data_out)}


def _backup_and_pe_plist_edit(p: Path, **kw: Any) -> dict:
    _BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if p.exists():
        ts = time.strftime("%Y%m%d_%H%M%S")
        (_BACKUP_DIR / f"{p.name}.{ts}_{uuid.uuid4().hex[:6]}.bak").write_bytes(p.read_bytes())
    import project_ext as pe
    return pe.plist_edit(str(p), **kw)


def _ws_paths(app: Any, body: dict) -> tuple[Any, Path, str]:
    ws = getattr(app, "workspace", None)
    xcodeproj = body.get("xcodeproj") or (str(ws.path) if ws is not None and getattr(ws, "path", None) else "")
    pd_val = body.get("project_dir") or (getattr(ws, "project_dir", None) if ws is not None else None)
    if pd_val:
        pd = Path(str(pd_val)).resolve()
    elif xcodeproj:
        pd = Path(str(xcodeproj)).resolve().parent
    else:
        raise ValueError("No workspace open")
    return ws, pd, str(xcodeproj) if xcodeproj else ""


def _abs_in_project(raw_path: str, pd: Path, ws: Any = None) -> Path:
    p = Path(str(raw_path)).expanduser()
    if not p.is_absolute():
        p = (pd / p).resolve()
    else:
        p = p.resolve()
    if not _is_within(p, pd):
        raise ValueError("Path outside project directory")
    return p


def _reload_and_publish_ws(app: Any, ws: Any) -> dict:
    summary: dict = {}
    if ws is not None:
        if callable(getattr(ws, "reload", None)):
            ws.reload()
        summary = ws.get_summary() if callable(getattr(ws, "get_summary", None)) else {}
        bus = getattr(app, "bus", None)
        if bus is not None and callable(getattr(bus, "publish", None)):
            try:
                bus.publish("workspace_opened", {"workspace": summary})
            except Exception:
                pass
    return summary


def _import_project_ext() -> Any:
    try:
        return _import_fresh("project_ext")
    except Exception as exc:
        raise RuntimeError(f"project_ext not available: {exc}") from exc


def _normalize_add_phase_name(phase: Any) -> str:
    p = str(phase or "auto").strip()
    low = p.lower()
    if low in ("headers", "header", "pbxheadersbuildphase"):
        return "none"
    if low in ("sources", "source", "pbxsourcesbuildphase"):
        return "sources"
    if low in ("frameworks", "framework", "pbxframeworksbuildphase"):
        return "frameworks"
    if low in ("resources", "resource", "pbxresourcesbuildphase"):
        return "resources"
    if low in ("none", "no", "skip"):
        return "none"
    return "auto"


def _route_project_add_file(app: Any, body: dict) -> dict:
    ws, pd, xcodeproj = _ws_paths(app, body)
    raw_fp = body.get("path") or body.get("file_path") or body.get("file") or ""
    if not raw_fp:
        raise ValueError("Missing file path")
    fp = _abs_in_project(str(raw_fp), pd, ws)

    content = body.get("content")
    if not fp.exists() and content is not None:
        fp.parent.mkdir(parents=True, exist_ok=True)
        with open(fp, "w", encoding="utf-8", newline="\n") as f:
            f.write(str(content))

    pe = _import_project_ext()
    target_name = body.get("target") or body.get("target_name") or None
    group_name = body.get("group") or body.get("group_name") or None
    phase = _normalize_add_phase_name(body.get("phase"))

    ctx = {
        "xcodeproj": str(xcodeproj),
        "path": str(fp),
        "file_path": str(fp),
        "target": target_name,
        "target_name": target_name,
        "group": group_name,
        "group_name": group_name,
        "phase": phase,
    }
    res = None
    fn = _find_fn(pe, ["add_file", "add_project_file", "register_file"])
    if fn is not None:
        try:
            res = call_flex(fn, ctx)
        except ValueError as exc:
            if "phase" in str(exc).lower() and phase != "auto":
                ctx["phase"] = "auto"
                res = call_flex(fn, ctx)
            else:
                raise
    else:
        add_core = getattr(pe, "_add_file_core", None)
        transact = getattr(pe, "_transact", None)
        if callable(add_core) and callable(transact):
            pbx_path = Path(xcodeproj) / "project.pbxproj"

            def edit(text: str):
                out_text, fref, bfid, synced = add_core(text, pd, fp, group_name, target_name, phase)
                return out_text, {"ok": True, "file_ref": fref, "build_file": bfid, "synchronized": synced}

            res = transact(pbx_path, edit)
        else:
            return {"ok": False, "error": "pbxproj registration not ready"}

    summary = _reload_and_publish_ws(app, ws)
    out = dict(res) if isinstance(res, dict) else {"result": res}
    out.setdefault("ok", True)
    out["workspace"] = summary
    return out


def _route_project_remove_file(app: Any, body: dict) -> dict:
    ws, pd, xcodeproj = _ws_paths(app, body)
    raw_fp = body.get("path") or body.get("file_path") or body.get("file") or ""
    file_ref = str(body.get("file_ref") or body.get("id") or body.get("oid") or "")
    delete_disk = _to_bool(body.get("delete_from_disk", body.get("delete_on_disk", False)), False)

    fp_abs: Path | None = None
    if raw_fp:
        p = Path(str(raw_fp)).expanduser()
        fp_abs = (p if p.is_absolute() else (pd / p)).resolve()
        if delete_disk and not _is_within(fp_abs, pd):
            return {"ok": False, "error": "Path outside project directory"}
    elif file_ref and ws is not None and getattr(ws, "graph", None) is not None:
        try:
            fp_abs = Path(ws.graph.resolve_node_path(file_ref)).resolve()
            if delete_disk and not _is_within(fp_abs, pd):
                return {"ok": False, "error": "Path outside project directory"}
        except Exception:
            fp_abs = None

    pe = _import_project_ext()
    target_name = body.get("target") or body.get("target_name") or None
    ctx = {
        "xcodeproj": str(xcodeproj),
        "path": str(fp_abs) if fp_abs else str(raw_fp or ""),
        "file_path": str(fp_abs) if fp_abs else str(raw_fp or ""),
        "file_ref": file_ref,
        "delete_on_disk": delete_disk,
        "delete_from_disk": delete_disk,
        "target_name": target_name,
    }
    fn = _find_fn(pe, ["remove_file", "delete_project_file"])
    if fn is not None:
        res = call_flex(fn, ctx)
    else:
        return {"ok": False, "error": "pbxproj registration not ready (remove_file missing)"}

    summary = _reload_and_publish_ws(app, ws)
    out = dict(res) if isinstance(res, dict) else {"result": res}
    out.setdefault("ok", True)
    out["workspace"] = summary
    return out


def _route_project_rename_file(app: Any, body: dict) -> dict:
    ws, pd, xcodeproj = _ws_paths(app, body)
    raw_old = body.get("path") or body.get("file_path") or body.get("old_path") or ""
    if not raw_old:
        raise ValueError("Missing old file path")
    old_fp = _abs_in_project(str(raw_old), pd, ws)

    raw_new_name = body.get("new_name", body.get("newName"))
    new_dir = body.get("new_dir")
    raw_new_path = body.get("new_path")
    if raw_new_name is None and raw_new_path:
        np = Path(str(raw_new_path))
        if np.is_absolute():
            np_res = np.resolve()
            new_dir = str(np_res.parent)
            raw_new_name = np_res.name
        elif ("/" in str(raw_new_path)) or ("\\" in str(raw_new_path)):
            np_res = (pd / np).resolve()
            new_dir = str(np_res.parent)
            raw_new_name = np_res.name
        else:
            raw_new_name = str(raw_new_path)
    if not raw_new_name:
        raise ValueError("Missing new_name")
    new_name = str(raw_new_name)

    check_parent = Path(str(new_dir)).resolve() if new_dir else old_fp.parent
    if "/" in new_name or "\\" in new_name:
        raise ValueError("new_name must not contain path separators")
    dest_fp = (check_parent / new_name).resolve()
    if not _is_within(dest_fp, pd):
        return {"ok": False, "error": "Path outside project directory"}

    pe = _import_project_ext()
    ctx = {
        "xcodeproj": str(xcodeproj),
        "path": str(old_fp),
        "file_path": str(old_fp),
        "new_name": new_name,
        "new_dir": str(check_parent) if (new_dir or str(dest_fp.parent) != str(old_fp.parent)) else None,
    }
    fn = _find_fn(pe, ["rename_file", "rename_project_file"])
    if fn is None:
        return {"ok": False, "error": "rename_file not ready"}
    res = call_flex(fn, ctx)
    summary = _reload_and_publish_ws(app, ws)
    out = dict(res) if isinstance(res, dict) else {"result": res}
    out["ok"] = out.get("ok", True)
    out.setdefault("new_path", str(dest_fp))
    out["workspace"] = summary
    return out


def _write_pbx_setting_fallback(xcodeproj: str, target_name: Any, configuration: str, key: str, value: Any, delete: bool) -> dict:
    pe = _import_project_ext()
    pbx_path = Path(xcodeproj) / "project.pbxproj"
    _BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if pbx_path.exists():
        ts = time.strftime("%Y%m%d_%H%M%S")
        (_BACKUP_DIR / f"project.pbxproj.{ts}_{uuid.uuid4().hex[:6]}.bak").write_bytes(pbx_path.read_bytes())

    list_oid = pe._config_list_oid(pbx_path.read_text(encoding="utf-8"), target_name)
    transact = getattr(pe, "_transact")

    def edit(content: str):
        _cur, cid = pe._ensure_config_oid(content, list_oid, configuration)
        updated = pe._apply_bs_key_edit(content, cid, key, value, bool(delete))
        return updated, {"ok": True, "key": key, "configuration": configuration, "configuration_id": cid, "deleted": bool(delete)}

    res = transact(pbx_path, edit)
    import openstep_plist
    openstep_plist.load_plist(pbx_path)
    return res


def _route_project_build_setting(app: Any, body: dict) -> dict:
    ws, pd, xcodeproj = _ws_paths(app, body)
    if not xcodeproj:
        raise ValueError("Missing xcodeproj and no workspace open")
    key = str(body.get("key") or body.get("setting") or "")
    if not key:
        raise ValueError("Missing build setting key")
    target_name = body.get("target") if "target" in body else body.get("target_name")
    config = str(body.get("configuration") or body.get("config") or "Debug")
    delete = _to_bool(body.get("delete"), False) or str(body.get("action") or "").lower() == "delete"
    value = body.get("value")

    pe = _import_project_ext()
    fn = _find_fn(pe, ["set_build_setting", "update_build_setting", "set_building_setting"])
    if fn is not None:
        ctx = {
            "xcodeproj": str(xcodeproj),
            "target": target_name,
            "target_name": target_name,
            "configuration": config,
            "config": config,
            "key": key,
            "value": value,
            "delete": delete,
        }
        res = call_flex(fn, ctx)
    else:
        res = _write_pbx_setting_fallback(str(xcodeproj), target_name, config, key, value, delete)

    import openstep_plist
    pbx_path = Path(xcodeproj) / "project.pbxproj"
    openstep_plist.load_plist(pbx_path)

    summary = _reload_and_publish_ws(app, ws)
    out = dict(res) if isinstance(res, dict) else {"result": res}
    out["ok"] = out.get("ok", True)
    out["workspace"] = summary
    return out


def _resolve_phase_isa_pair(ws: Any, target_name: Any, phase_str: Any) -> tuple[str, str] | None:
    p = str(phase_str or "").strip()
    if not p or p.lower() == "auto":
        return None
    low = p.lower()
    mapping = {
        "sources": ("PBXSourcesBuildPhase", "Sources"),
        "source": ("PBXSourcesBuildPhase", "Sources"),
        "pbxsourcesbuildphase": ("PBXSourcesBuildPhase", "Sources"),
        "frameworks": ("PBXFrameworksBuildPhase", "Frameworks"),
        "framework": ("PBXFrameworksBuildPhase", "Frameworks"),
        "pbxframeworksbuildphase": ("PBXFrameworksBuildPhase", "Frameworks"),
        "resources": ("PBXResourcesBuildPhase", "Resources"),
        "resource": ("PBXResourcesBuildPhase", "Resources"),
        "pbxresourcesbuildphase": ("PBXResourcesBuildPhase", "Resources"),
        "headers": ("PBXHeadersBuildPhase", "Headers"),
        "header": ("PBXHeadersBuildPhase", "Headers"),
        "pbxheadersbuildphase": ("PBXHeadersBuildPhase", "Headers"),
    }
    if low in mapping:
        return mapping[low]
    g = getattr(ws, "graph", None) if ws is not None else None
    if g is not None:
        if p in g.objects and isinstance(g.objects[p], dict) and str(g.objects[p].get("isa", "")).endswith("BuildPhase"):
            isa = str(g.objects[p]["isa"])
            def_name, _kind = _PHASE_KIND_NAMES.get(isa, ("Sources", "sources"))
            return isa, str(g.objects[p].get("name") or def_name)
        for t in (g.project_obj.get("targets") or []):
            tobj = g.obj(t) or {}
            if target_name and str(tobj.get("name")) != str(target_name):
                continue
            for pid in tobj.get("buildPhases") or []:
                po = g.obj(pid) or {}
                if str(po.get("name") or "").lower() == low and po.get("isa"):
                    isa = str(po.get("isa"))
                    def_name, _kind = _PHASE_KIND_NAMES.get(isa, ("Sources", "sources"))
                    return isa, str(po.get("name") or def_name)
    return None


def _pe_phase_change_explicit(ws: Any, xcodeproj: str, pd: Path, target_name: Any, fp: Path, pair: tuple[str, str], add: bool) -> dict:
    pe = _import_project_ext()
    pbx_path = Path(xcodeproj) / "project.pbxproj"
    transact = pe._transact
    phase_isa, _label = pair

    def edit(content: str):
        cur = content
        if add:
            cur, _fref = pe._phase_add_file(cur, pd, fp, target_name, pair)
        else:
            objs, proj_obj = pe._objects_from_text(cur)
            _tid, tobj = pe._pick_target(objs, proj_obj, target_name)
            phase_ids = [
                str(pid) for pid in (tobj.get("buildPhases") or [])
                if isinstance(objs.get(pid), dict) and (not phase_isa or objs[pid].get("isa") == phase_isa)
            ]
            ref_set: set[str] = set()
            target_norm = os.path.normcase(str(fp.resolve()))
            for oid, o in objs.items():
                if isinstance(o, dict) and o.get("isa") == "PBXFileReference":
                    cand_path = None
                    if ws is not None and getattr(ws, "graph", None) is not None:
                        try:
                            cand_path = Path(ws.graph.resolve_node_path(oid)).resolve()
                        except Exception:
                            cand_path = None
                    if cand_path is None and o.get("path"):
                        cp = Path(str(o.get("path")))
                        cand_path = cp.resolve() if cp.is_absolute() else (pd / cp).resolve()
                    if cand_path is not None and os.path.normcase(str(cand_path)) == target_norm:
                        ref_set.add(str(oid))
            cur = pe._phase_strip_files(cur, phase_ids, ref_set, phase_isa, pd)
        return cur, {"ok": True, "target": target_name, "phase": _label, "action": "add" if add else "remove"}

    return transact(pbx_path, edit)


def _pbx_add_shell_phase_fallback(xcodeproj: str, target_name: Any, name: str, shell_script: str) -> dict:
    pe = _import_project_ext()
    pbx_path = Path(xcodeproj) / "project.pbxproj"

    def edit(text: str):
        oid = pe._new_oid(text)
        name_lit = pe._pbx_string(name)
        script_lit = pe._pbx_string(shell_script)
        blk = "\n".join([
            f"{oid} /* {name.replace('*/', '* /')} */ = {{",
            "\tisa = PBXShellScriptBuildPhase;",
            "\tbuildActionMask = 2147483647;",
            "\tfiles = ();",
            "\tinputPaths = ();",
            f"\tname = {name_lit};",
            "\toutputPaths = ();",
            "\trunOnlyForDeploymentPostprocessing = 0;",
            "\tshellPath = /bin/sh;",
            f"\tshellScript = {script_lit};",
            "};",
        ])
        cur = pe._insert_object_into_section(text, "PBXShellScriptBuildPhase", blk)
        objs, proj_obj = pe._objects_from_text(cur)
        tid, _tobj = pe._pick_target(objs, proj_obj, target_name)
        bps = pe._get_oid_list(cur, tid, "buildPhases")
        if oid not in bps:
            nxt = list(bps) + [oid]
            cur = pe._set_oid_list(cur, tid, "buildPhases", nxt, {oid: "ShellScript"})
        return cur, {"ok": True, "phase_id": oid, "id": oid}

    return pe._transact(pbx_path, edit)


def _do_add_shell_phase(app: Any, body: dict) -> dict:
    ws, _pd, xcodeproj = _ws_paths(app, body)
    if not xcodeproj:
        raise ValueError("Missing xcodeproj and no workspace open")
    target_name = body.get("target") if "target" in body else body.get("target_name")
    name = str(body.get("name") or "Run Script")
    script = str(body.get("shell_script", body.get("script", "")) or "")
    ctx = {
        "xcodeproj": str(xcodeproj),
        "target": target_name,
        "target_name": target_name,
        "name": name,
        "shell_script": script,
        "script": script,
    }
    try:
        pe = _import_project_ext()
    except RuntimeError:
        pe = None
    res = call_named(pe, ["add_shell_phase", "add_run_script_phase", "create_shell_phase", "add_shell_build_phase"], ctx, required=False) if pe is not None else None
    if res is None:
        res = _pbx_add_shell_phase_fallback(str(xcodeproj), target_name, name, script)
    summary = _reload_and_publish_ws(app, ws)
    out = dict(res) if isinstance(res, dict) else {"result": res}
    out["ok"] = out.get("ok", True)
    out["workspace"] = summary
    return out


def _route_project_add_shell_phase(app: Any, body: dict) -> dict:
    return _do_add_shell_phase(app, body)


def _route_project_build_phase(app: Any, body: dict) -> dict:
    raw_action = str(body.get("action") or "").strip().lower()
    if raw_action in ("add-shell", "add-shell-phase", "shell", "add_shell"):
        return _do_add_shell_phase(app, body)
    if raw_action in ("add-file", "add", "add_file"):
        is_add = True
        mode = "add"
    elif raw_action in ("remove-file", "remove", "remove_file", "delete"):
        is_add = False
        mode = "remove"
    else:
        raise ValueError(f"Unsupported build-phase action: {body.get('action')!r}")

    ws, pd, xcodeproj = _ws_paths(app, body)
    if not xcodeproj:
        raise ValueError("Missing xcodeproj and no workspace open")
    target_name = body.get("target") if "target" in body else body.get("target_name")
    phase_arg = body.get("phase") or body.get("phase_name") or ""

    raw_fp = body.get("path") or body.get("file_path") or body.get("file") or ""
    file_ref = str(body.get("file_ref") or (body.get("id") if not raw_fp else "") or "")
    fp: Path | None = None
    if raw_fp:
        fp = Path(str(raw_fp)).expanduser()
        fp = (fp if fp.is_absolute() else (pd / fp)).resolve()
    elif file_ref and ws is not None and getattr(ws, "graph", None) is not None:
        try:
            fp = Path(ws.graph.resolve_node_path(file_ref)).resolve()
        except Exception:
            fp = None
    if fp is None and not raw_fp:
        raise ValueError("Missing file path or file_ref for build-phase")

    pe = _import_project_ext()
    generic_ctx = dict(body)
    generic_ctx.update({
        "body": body,
        "xcodeproj": str(xcodeproj),
        "path": str(fp) if fp else str(raw_fp or ""),
        "file_path": str(fp) if fp else str(raw_fp or ""),
        "target": target_name,
        "target_name": target_name,
        "phase": phase_arg,
    })
    res = call_named(pe, ["build_phase", "update_build_phase", "phase_action"], generic_ctx, required=False)
    if res is None and is_add:
        res = call_named(pe, ["add_phase_file", "add_file_to_phase", "phase_add_file"], generic_ctx, required=False)
    if res is None and not is_add:
        res = call_named(pe, ["remove_phase_file", "remove_file_from_phase", "phase_remove_file"], generic_ctx, required=False)

    if res is None:
        pair = _resolve_phase_isa_pair(ws, target_name, phase_arg)
        if pair is not None and fp is not None:
            if is_add and not fp.exists():
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text("", encoding="utf-8")
            res = _pe_phase_change_explicit(ws, str(xcodeproj), pd, target_name, fp, pair, is_add)
        else:
            spf = getattr(pe, "set_phase_file", None)
            if callable(spf):
                spf_ctx = {
                    "xcodeproj": str(xcodeproj),
                    "target_name": target_name,
                    "file_path": str(fp) if fp else str(raw_fp or ""),
                    "action": mode,
                }
                res = call_flex(spf, spf_ctx)
            elif is_add and fp is not None and callable(getattr(pe, "add_file", None)):
                res = call_flex(getattr(pe, "add_file"), {
                    "xcodeproj": str(xcodeproj),
                    "file_path": str(fp),
                    "target_name": target_name,
                    "phase": "auto",
                })
            else:
                raise RuntimeError("Function not ready: set_phase_file")

    summary = _reload_and_publish_ws(app, ws)
    out = dict(res) if isinstance(res, dict) else {"result": res}
    out["ok"] = out.get("ok", True)
    out["workspace"] = summary
    return out


def _import_sd():
    return _import_fresh("signing_devices_ext")


def _import_rt():
    return _import_fresh("repo_tools")


def _with_default_ok(res: Any, default_key: str = "result") -> dict:
    if isinstance(res, dict):
        out = dict(res)
        out.setdefault("ok", True)
        return out
    if isinstance(res, list):
        return {"ok": True, default_key: res}
    return {"ok": True, default_key: res}


def _route_sign_cert(app: Any, body: dict) -> dict:
    sd = _import_sd()
    p = body.get("path") or body.get("p12_path") or body.get("cert_path") or ""
    if not p:
        raise ValueError("Missing certificate path")
    password = body.get("password")
    if password is None:
        password = body.get("p12_password", "")
    res = sd.inspect_certificate_file(str(p), str(password or ""))
    return _with_default_ok(res)


def _route_sign_provision(app: Any, body: dict) -> dict:
    sd = _import_sd()
    p = body.get("path") or body.get("mobileprovision") or body.get("profile_path") or ""
    if not p:
        raise ValueError("Missing provisioning profile path")
    res = sd.inspect_mobileprovision(str(p))
    return _with_default_ok(res)


def _sign_list_ctx(data: dict, from_qs: bool = False) -> dict:
    if from_qs:
        raw_dirs = _q(data, "dirs", _q(data, "extra_dirs", ""))
        mr = _q(data, "max_results", 40)
    else:
        raw_dirs = data.get("extra_dirs", data.get("dirs", None))
        mr = data.get("max_results", 40)
    if isinstance(raw_dirs, str):
        extra = [s.strip() for s in raw_dirs.split(",") if s.strip()]
    elif isinstance(raw_dirs, (list, tuple)):
        extra = [str(s) for s in raw_dirs if s]
    else:
        extra = None
    return {"extra_dirs": extra, "max_results": int(mr or 40)}


def _route_sign_list_get(app: Any, qs: dict) -> dict:
    sd = _import_sd()
    ctx = _sign_list_ctx(qs, from_qs=True)
    res = sd.scan_signing_assets(ctx["extra_dirs"], ctx["max_results"])
    return _with_default_ok(res)


def _route_sign_list_post(app: Any, body: dict) -> dict:
    sd = _import_sd()
    ctx = _sign_list_ctx(body, from_qs=False)
    res = sd.scan_signing_assets(ctx["extra_dirs"], ctx["max_results"])
    return _with_default_ok(res)


def _route_sign_inspect(app: Any, body: dict) -> dict:
    sd = _import_sd()
    target = body.get("target") or body.get("path") or body.get("ipa_path") or ""
    if not target:
        raise ValueError("Missing target/path to inspect")
    res = sd.sign_inspect(str(target))
    return _with_default_ok(res)


def _route_sign_bundle(app: Any, body: dict) -> dict:
    sd = _import_sd()
    target = body.get("target") or body.get("path") or body.get("bundle_path") or ""
    if not target:
        raise ValueError("Missing target/path to sign")
    if "adhoc" in body and body.get("adhoc") is not None:
        adhoc = _to_bool(body.get("adhoc"), False)
    else:
        adhoc = False if body.get("p12_path") else True
    ctx = {
        "target": str(target),
        "bundle_id": str(body.get("bundle_id") or ""),
        "p12_path": str(body.get("p12_path") or ""),
        "p12_password": str(body.get("p12_password") or body.get("password") or ""),
        "mobileprovision": str(body.get("mobileprovision") or body.get("provision") or ""),
        "entitlements": str(body.get("entitlements") or ""),
        "adhoc": adhoc,
    }
    res = sd.sign_bundle(**ctx)
    return _with_default_ok(res)


def _route_sign_resign_ipa(app: Any, body: dict) -> dict:
    sd = _import_sd()
    ipa = body.get("ipa_path") or body.get("path") or body.get("ipa") or ""
    if not ipa:
        raise ValueError("Missing ipa_path")
    ctx = {
        "ipa_path": str(ipa),
        "out_ipa": str(body.get("out_ipa") or body.get("output") or ""),
        "p12_path": str(body.get("p12_path") or ""),
        "p12_password": str(body.get("p12_password") or body.get("password") or ""),
        "mobileprovision": str(body.get("mobileprovision") or ""),
        "entitlements": str(body.get("entitlements") or ""),
        "bundle_id": str(body.get("bundle_id") or ""),
        "adhoc": _to_bool(body.get("adhoc"), False),
    }
    res = sd.sign_resign_ipa(**ctx)
    return _with_default_ok(res)


def _route_sim_list(app: Any, data: dict) -> dict:
    sd = _import_sd()
    res = sd.sim_list()
    out = dict(res) if isinstance(res, dict) else {}
    out.setdefault("ok", True)
    if not isinstance(out.get("devices"), list):
        for alt in ("simulators", "items"):
            if isinstance(out.get(alt), list):
                out["devices"] = out[alt]
                break
        else:
            out["devices"] = []
    return out


def _extract_screenshot_path(res: dict) -> str:
    for key in ("screenshot", "image", "image_url", "preview_url", "local_path", "path", "output"):
        v = res.get(key)
        if isinstance(v, str) and v and not v.startswith("http") and not v.startswith("/api/"):
            return v
    files = res.get("files")
    if isinstance(files, list):
        for f in files:
            if isinstance(f, str) and f.lower().endswith(".png"):
                return f
    for _k, v in res.items():
        if isinstance(v, str) and v.lower().endswith(".png"):
            return v
    return ""


def _route_sim_action(app: Any, body: dict) -> dict:
    sd = _import_sd()
    action = str(body.get("action") or "").strip()
    if not action:
        raise ValueError("Missing sim action")
    ctx = {
        "action": action,
        "udid": str(body.get("udid") or body.get("device_udid") or ""),
        "lane": str(body.get("lane") or ""),
        "bundle_id": str(body.get("bundle_id") or ""),
        "app_path": str(body.get("app_path") or body.get("app") or ""),
        "out_dir": str(body.get("out_dir") or ""),
    }
    try:
        res = sd.sim_action(**ctx)
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "protected_blocked": True}
    except RuntimeError as exc:
        if "protected" in str(exc).lower() or "保护" in str(exc):
            return {"ok": False, "error": str(exc), "protected_blocked": True}
        raise
    out = _with_default_ok(res)
    shot = _extract_screenshot_path(out)
    if shot and not out.get("preview_url"):
        out["preview_url"] = "/api/raw-file?path=" + urllib.parse.quote(str(shot))
    return out


def _route_usb_list(app: Any, data: dict) -> dict:
    sd = _import_sd()
    monitor = getattr(app, "usb_monitor", None)
    refresh = _to_bool(data.get("refresh"), False)
    if monitor is not None:
        try:
            out = monitor.get_state(force=refresh)
            out = _with_default_ok(out)
            if not isinstance(out.get("devices"), list):
                out["devices"] = []
            return out
        except Exception:
            pass
    res = sd.usb_devices()
    out = _with_default_ok(res)
    if not isinstance(out.get("devices"), list):
        alt = out.get("items")
        out["devices"] = alt if isinstance(alt, list) else []
    out["count"] = len(out.get("devices") or [])
    out["monitoring"] = False
    return out


def _route_usb_action(app: Any, body: dict) -> dict:
    sd = _import_sd()
    action = str(body.get("action") or "").strip()
    if not action:
        raise ValueError("Missing usb action")
    auto_setup = _to_bool(body.get("auto_setup"), action == "prepare")
    ctx = {
        "action": action,
        "udid": str(body.get("udid") or body.get("device_udid") or ""),
        "bundle_id": str(body.get("bundle_id") or ""),
        "ipa_path": str(body.get("ipa_path") or body.get("app_path") or ""),
        "out_dir": str(body.get("out_dir") or ""),
        "auto_setup": auto_setup,
    }
    res = sd.usb_action(**ctx)
    out = _with_default_ok(res)
    monitor = getattr(app, "usb_monitor", None)
    if monitor is not None:
        try:
            monitor.poll_now()
        except Exception:
            pass
    if action == "prepare":
        cli = out.get("cli") if isinstance(out.get("cli"), dict) else {}
        dr = cli.get("device_result") if isinstance(cli, dict) else None
        data = dr.get("data") if isinstance(dr, dict) else None
        if isinstance(data, dict):
            out["prepare"] = data
            out["ok"] = bool(dr.get("ok")) if isinstance(dr, dict) else out.get("ok")
            if monitor is not None and isinstance(dr, dict) and dr.get("ok"):
                try:
                    monitor.note_prepare_result(ctx["udid"], data)
                except Exception:
                    pass
    return out


def _import_ps() -> Any:
    return _import_fresh("plumesign_ext")


def _route_apple_sign_status(app: Any, data: dict) -> dict:
    ps = _import_ps()
    include_ver = str(_data_val(data, "version", "") or "").lower() in ("1", "true", "yes")
    return ps.plumesign_status(include_version=include_ver)


def _route_apple_login_start(app: Any, body: dict) -> dict:
    ps = _import_ps()
    email = str(body.get("email") or body.get("username") or "").strip()
    password = str(body.get("password") or "")
    wait_sec = float(body.get("wait_sec") or 20.0)
    return ps.start_login(email=email, password=password, wait_sec=wait_sec)


def _route_apple_login_poll(app: Any, data: dict) -> dict:
    ps = _import_ps()
    sid = str(_data_val(data, "session_id", "") or "").strip()
    wait_sec = float(_data_val(data, "wait_sec", 0) or 0)
    return ps.poll_login(sid, wait_sec=wait_sec)


def _route_apple_login_code(app: Any, body: dict) -> dict:
    ps = _import_ps()
    sid = str(body.get("session_id") or "").strip()
    code = str(body.get("code") or "").strip()
    wait_sec = float(body.get("wait_sec") or 25.0)
    return ps.submit_2fa(sid, code, wait_sec=wait_sec)


def _route_apple_login_cancel(app: Any, body: dict) -> dict:
    ps = _import_ps()
    sid = str(body.get("session_id") or "").strip()
    return ps.cancel_login(sid)


def _route_apple_logout(app: Any, body: dict) -> dict:
    ps = _import_ps()
    return ps.logout()


def _route_apple_switch(app: Any, body: dict) -> dict:
    ps = _import_ps()
    email = str(body.get("email") or "").strip()
    return ps.switch_account(email)


def _route_apple_sign_ipa(app: Any, body: dict) -> dict:
    ps = _import_ps()
    ipa_path = str(body.get("ipa_path") or body.get("ipa") or body.get("target") or "").strip()
    out_ipa = str(body.get("output_ipa") or body.get("output") or "").strip()
    udid = str(body.get("udid") or body.get("device_udid") or "").strip()
    device_name = str(body.get("device_name") or "").strip()
    bundle_id = str(body.get("bundle_id") or "").strip()
    install = bool(body.get("install") or False)
    if udid and not device_name:
        mon = getattr(app, "usb_monitor", None)
        if mon is not None:
            try:
                for d in (mon.snapshot().get("devices") or []):
                    if isinstance(d, dict) and str(d.get("udid") or "").strip().lower() == udid.lower():
                        device_name = str(d.get("name") or "").strip()
                        break
            except Exception:
                pass
    res = ps.sign_ipa_with_plumesign(
        ipa_path=ipa_path,
        output_ipa=out_ipa,
        udid=udid,
        device_name=device_name,
        bundle_id=bundle_id,
    )
    if res.get("ok") and install and udid:
        sd = _import_sd()
        dev_out = str(_ROOT_DIR / ".ultragamestudio" / "tests" / f"ide_dev_plume_{int(time.time())}")
        run_res = sd.usb_device_action(
            action="redeploy",
            udid=udid,
            ipa=str(res.get("signed_ipa") or ""),
            out_dir=dev_out,
            duration=int(body.get("duration") or 8),
        )
        res["install_result"] = run_res
        cli = run_res.get("cli") if isinstance(run_res, dict) else None
        dr = cli.get("device_result") if isinstance(cli, dict) else None
        res["install_ok"] = bool(run_res.get("ok") and (not isinstance(dr, dict) or dr.get("ok")))
    return res


def _route_ios_signing_status(app: Any, data: dict) -> dict:
    sd = _import_sd()
    udid = str(data.get("udid") if isinstance(data.get("udid"), str) else _q(data, "udid", _q(data, "device_udid", "")) or "").strip()
    bundle_id = str(data.get("bundle_id") if isinstance(data.get("bundle_id"), str) else _q(data, "bundle_id", "") or "").strip()
    res = sd.resolve_ios_signing(udid=udid, bundle_id=bundle_id)
    out = sd.public_signing_info(res)
    out.setdefault("ok", False)
    return out


def _route_ios_signing_save(app: Any, body: dict) -> dict:
    sd = _import_sd()
    env_dir = os.environ.get(sd.SIGNING_ENV_DIR, "").strip()
    dest_dir = Path(env_dir) if env_dir else (sd._ROOT / ".ultragamestudio" / "signing")
    dest_dir.mkdir(parents=True, exist_ok=True)
    saved: list[str] = []
    errors: list[str] = []

    def _save_bytes(name: str, raw: bytes) -> str:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name or "file.bin").strip("._") or "file.bin"
        fp = dest_dir / safe
        fp.write_bytes(raw)
        saved.append(str(fp))
        return str(fp)

    p12_path = str(body.get("p12_path") or "").strip()
    prof_path = str(body.get("mobileprovision_path") or body.get("profile_path") or "").strip()
    p12_saved = ""
    prof_saved = ""
    if p12_path and Path(p12_path).is_file():
        p12_saved = _save_bytes("developer.p12", Path(p12_path).read_bytes())
    elif body.get("p12_base64"):
        try:
            raw = base64.b64decode(str(body["p12_base64"]))
            p12_saved = _save_bytes(str(body.get("p12_filename") or "developer.p12"), raw)
        except Exception as exc:
            errors.append(f"p12 上传解码失败: {exc}")
    if prof_path and Path(prof_path).is_file():
        prof_saved = _save_bytes("development.mobileprovision", Path(prof_path).read_bytes())
    elif body.get("mobileprovision_base64"):
        try:
            raw = base64.b64decode(str(body["mobileprovision_base64"]))
            prof_saved = _save_bytes(
                str(body.get("mobileprovision_filename") or "development.mobileprovision"), raw
            )
        except Exception as exc:
            errors.append(f"描述文件上传解码失败: {exc}")

    password = body.get("p12_password")
    pw_saved = ""
    if password is not None and str(password) != "":
        pw_file = dest_dir / "developer.pass"
        pw_file.write_text(str(password), encoding="utf-8")
        pw_saved = str(pw_file)
        saved.append(pw_saved)
    elif p12_saved:
        side = dest_dir / "developer.pass"
        pw_saved = str(side) if side.is_file() else ""

    cfg_path = dest_dir / "signing.json"
    cfg: dict = {}
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except Exception:
            cfg = {}
    if p12_saved:
        cfg["p12"] = Path(p12_saved).name
    if pw_saved:
        cfg["p12_password_file"] = Path(pw_saved).name
    if prof_saved:
        cfg["mobileprovision"] = Path(prof_saved).name
    if body.get("bundle_id"):
        cfg["bundle_id"] = str(body.get("bundle_id")).strip()
    if cfg:
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        saved.append(str(cfg_path))

    udid = str(body.get("udid") or body.get("device_udid") or "").strip()
    bundle_id = str(body.get("bundle_id") or cfg.get("bundle_id") or "").strip()
    res = sd.resolve_ios_signing(udid=udid, bundle_id=bundle_id)
    out = sd.public_signing_info(res)
    out["saved"] = saved
    out["errors"] = errors
    out["signing_dir"] = str(dest_dir)
    return out


def _route_crashes_list(app: Any, data: dict) -> dict:
    return _route_crashes_get(app, data)


def _route_crashes_fetch(app: Any, body: dict) -> dict:
    sd = _import_sd()
    ws = getattr(app, "workspace", None)
    ws_pd = str(getattr(ws, "project_dir", "") or "") if ws is not None else ""
    syms = body.get("symbol_paths")
    if isinstance(syms, str):
        syms = [s.strip() for s in syms.split(os.pathsep) if s.strip()]
    ctx = {
        "remote_path": str(body.get("remote_path") or body.get("path") or body.get("crash_path") or ""),
        "local_ips": str(body.get("local_ips") or body.get("local_path") or ""),
        "process_name": str(body.get("process_name") or body.get("process") or ""),
        "symbol_paths": syms if isinstance(syms, list) else None,
        "local_symbols_dir": str(body.get("local_symbols_dir") or body.get("symbols_dir") or ""),
        "project_dir": str(body.get("project_dir") or ws_pd or ""),
    }
    res = sd.fetch_and_symbolicate_crash(**ctx)
    return _with_default_ok(res)


def _route_crashes_get(app: Any, qs: dict) -> dict:
    return _crashes_impl(app, {
        "process": _q(qs, "process", _q(qs, "process_name", "")) or "",
        "limit": _q(qs, "limit", 20) or 20,
    })


def _route_crashes_post(app: Any, body: dict) -> dict:
    return _crashes_impl(app, body)


def _crashes_impl(app: Any, data: dict) -> dict:
    proc = str(data.get("process") or data.get("process_name") or "")
    limit = int(data.get("limit") or 20)
    sd = _import_sd()
    res = sd.list_crashes(proc, limit)
    if isinstance(res, list):
        return {"ok": True, "crashes": res}
    out = _with_default_ok(res)
    if not isinstance(out.get("crashes"), list):
        for alt in ("items", "files", "results"):
            if isinstance(out.get(alt), list):
                out["crashes"] = out[alt]
                break
        else:
            out["crashes"] = []
    return out


def _data_val(data: dict, key: str, default: Any = "") -> Any:
    if not isinstance(data, dict):
        return default
    v = data.get(key, default)
    if isinstance(v, list):
        return v[0] if v else default
    return v


def _allowed_repo_roots(app: Any) -> list[Path]:
    import tempfile
    roots: list[Path] = [
        (_ROOT_DIR / ".ultragamestudio").resolve(),
        Path(tempfile.gettempdir()).resolve(),
    ]
    ws = getattr(app, "workspace", None)
    ws_pd = getattr(ws, "project_dir", None) if ws is not None else None
    if ws_pd:
        wpd = Path(str(ws_pd)).resolve()
        roots.append(wpd)
        cur = wpd
        for _ in range(8):
            if (cur / ".git").exists():
                roots.append(cur)
                break
            if cur.parent == cur:
                break
            cur = cur.parent
    return roots


def _check_repo_root_allowed(rp: Path, app: Any) -> None:
    allowed = False
    for root in _allowed_repo_roots(app):
        try:
            c = os.path.normcase(str(rp))
            r = os.path.normcase(str(root.resolve()))
            if c == r or os.path.commonpath([c, r]) == r:
                allowed = True
                break
        except Exception:
            continue
    if not allowed:
        raise ValueError(f"repo_dir is outside allowed workspace/temp roots: {rp}")


def _resolve_repo_dir(app: Any, data: dict) -> str | None:
    explicit = _data_val(data, "repo_dir", "") or ""
    if explicit:
        rp = Path(str(explicit)).expanduser().resolve()
        _check_repo_root_allowed(rp, app)
        return str(rp)
    pd_exp = _data_val(data, "project_dir", "") or ""
    if pd_exp:
        rp = Path(str(pd_exp)).expanduser().resolve()
        _check_repo_root_allowed(rp, app)
        return str(rp)
    ws = getattr(app, "workspace", None)
    ws_pd = getattr(ws, "project_dir", None) if ws is not None else None
    if ws_pd:
        return str(Path(str(ws_pd)).resolve())
    return None


def _git_paths_from(data: dict) -> list[str]:
    paths = data.get("paths")
    if isinstance(paths, str):
        paths = [p.strip() for p in paths.split(",") if p.strip()]
    if not isinstance(paths, list):
        single = data.get("rel_path") or data.get("rel") or data.get("path") or data.get("file") or ""
        paths = [single] if single else []
    out = [str(p) for p in paths if p]
    if not out:
        raise ValueError("Missing file paths for git operation")
    return out


def _route_git_status(app: Any, data: dict) -> dict:
    repo = _resolve_repo_dir(app, data)
    if not repo:
        return {"ok": False, "error": "No workspace open"}
    rt = _import_rt()
    res = rt.git_status(repo)
    out = _with_default_ok(res)
    if not isinstance(out.get("changes"), list):
        out["changes"] = out.get("files") if isinstance(out.get("files"), list) else []
    return out


def _route_git_diff(app: Any, data: dict) -> dict:
    repo = _resolve_repo_dir(app, data)
    if not repo:
        return {"ok": False, "error": "No workspace open"}
    rel = _data_val(data, "rel_path", "") or _data_val(data, "rel", "") or _data_val(data, "path", "") or ""
    if not rel:
        raise ValueError("Missing rel_path/path for git diff")
    staged = _to_bool(_data_val(data, "staged", False), False)
    rt = _import_rt()
    res = rt.git_diff(repo, str(rel), staged=staged)
    return _with_default_ok(res)


def _route_git_stage(app: Any, body: dict) -> dict:
    repo = _resolve_repo_dir(app, body)
    if not repo:
        return {"ok": False, "error": "No workspace open"}
    paths = _git_paths_from(body)
    rt = _import_rt()
    return _with_default_ok(rt.git_stage(repo, paths))


def _route_git_unstage(app: Any, body: dict) -> dict:
    repo = _resolve_repo_dir(app, body)
    if not repo:
        return {"ok": False, "error": "No workspace open"}
    paths = _git_paths_from(body)
    rt = _import_rt()
    fn = getattr(rt, "git_unstage", None) or getattr(rt, "git_un_stage", None)
    if not callable(fn):
        raise RuntimeError("git_unstage not available")
    res = call_flex(fn, {"repo_dir": repo, "paths": paths})
    return _with_default_ok(res)


def _route_git_discard(app: Any, body: dict) -> dict:
    repo = _resolve_repo_dir(app, body)
    if not repo:
        return {"ok": False, "error": "No workspace open"}
    rel = body.get("rel_path") or body.get("rel") or body.get("path") or ""
    if not rel:
        raise ValueError("Missing path for git discard")
    confirm = _to_bool(body.get("confirm"), False)
    rt = _import_rt()
    res = rt.git_discard(repo, str(rel), confirm=confirm)
    return _with_default_ok(res)


def _route_git_checkout(app: Any, body: dict) -> dict:
    repo = _resolve_repo_dir(app, body)
    if not repo:
        return {"ok": False, "error": "No workspace open"}
    branch = str(body.get("branch") or body.get("name") or "")
    if not branch:
        raise ValueError("Missing branch")
    create = _to_bool(body.get("create"), False)
    rt = _import_rt()
    return _with_default_ok(rt.git_checkout(repo, branch, create=create))


def _route_git_commit(app: Any, body: dict) -> dict:
    repo = _resolve_repo_dir(app, body)
    if not repo:
        return {"ok": False, "error": "No workspace open"}
    message = str(body.get("message") or body.get("msg") or "")
    if not message:
        raise ValueError("Missing commit message")
    rt = _import_rt()
    return _with_default_ok(rt.git_commit(repo, message))


def _route_git_branches(app: Any, data: dict) -> dict:
    repo = _resolve_repo_dir(app, data)
    if not repo:
        return {"ok": False, "error": "No workspace open"}
    rt = _import_rt()
    res = rt.git_branches(repo)
    out = _with_default_ok(res)
    if not isinstance(out.get("branches"), list):
        out["branches"] = out.get("items") if isinstance(out.get("items"), list) else []
    out.setdefault("current", "")
    return out


def _norm_analyze_issue(item: Any) -> dict:
    if not isinstance(item, dict):
        return {"message": str(item), "file": "", "line": 0, "column": 0, "col": 0, "check": "", "severity": "warning"}
    out = dict(item)
    fp = out.get("file") or out.get("path") or out.get("filename") or ""
    ln = out.get("line", out.get("start_line", 0)) or 0
    col_raw = out.get("column", out.get("col", out.get("start_col", 0))) or 0
    try:
        ln = int(ln)
    except Exception:
        ln = 0
    try:
        col = int(col_raw)
    except Exception:
        col = 0
    out["file"] = str(fp)
    out["line"] = ln
    out["column"] = col
    out["col"] = col
    out["message"] = str(out.get("message") or out.get("msg") or out.get("description") or "")
    out["check"] = str(out.get("check") or out.get("rule") or out.get("check_name") or "")
    out["severity"] = str(out.get("severity") or out.get("level") or "warning")
    return out


def _route_analyze(app: Any, body: dict) -> dict:
    ws = getattr(app, "workspace", None)
    default_proj = ""
    if ws is not None and getattr(ws, "path", None):
        default_proj = str(ws.path)
    elif ws is not None and getattr(ws, "project_dir", None):
        default_proj = str(ws.project_dir)
    project_path = str(body.get("project_path") or body.get("xcodeproj") or default_proj or body.get("project_dir") or "")
    if not project_path:
        raise ValueError("No project_path given and no workspace open")

    checks = str(body.get("checks") or "-*,bugprone-*,performance-*")
    max_files = int(body.get("max_files") or body.get("max_file_count") or body.get("max") or 10)
    timeout = int(body.get("timeout") or 180)
    target = body.get("target") or body.get("target_name") or None
    configuration = str(body.get("configuration") or body.get("config") or "Debug")
    sdk = str(body.get("sdk") or "iphonesimulator")

    rt = _import_rt()
    ctx = {
        "project_path": project_path,
        "target": target,
        "configuration": configuration,
        "sdk": sdk,
        "checks": checks,
        "max_files": max_files,
        "timeout": timeout,
    }
    try:
        res = call_flex(getattr(rt, "run_clang_tidy"), ctx)
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": f"clang-tidy timed out: {exc}", "issues": []}
    out: dict = {}
    if isinstance(res, dict):
        out = dict(res)
    raw_issues = []
    for k in ("issues", "diagnostics", "findings", "warnings"):
        if isinstance(out.get(k), list):
            raw_issues = out[k]
            break
    norm = [_norm_analyze_issue(it) for it in raw_issues]
    out["issues"] = norm
    out["ok"] = out.get("ok", True)
    out.setdefault("count", len(norm))
    out.setdefault("max_files", max_files)
    out.setdefault("checks", checks)
    return out


def _parse_px_dims(px: Any) -> tuple[int, int] | None:
    if isinstance(px, (int, float)):
        return int(px), int(px)
    if isinstance(px, str):
        m = re.match(r"^\s*(\d+)\s*[xX×]\s*(\d+)\s*$", px)
        if m:
            return int(m.group(1)), int(m.group(2))
        if px.strip().isdigit():
            n = int(px.strip())
            return n, n
    return None


def _route_appicon(app: Any, body: dict) -> dict:
    ws = getattr(app, "workspace", None)
    project_dir = str(body.get("project_dir") or (getattr(ws, "project_dir", "") if ws is not None else "") or "")
    if not project_dir:
        return {"ok": False, "error": "project_dir required when no workspace open"}

    source_png = str(body.get("source_png") or "")
    b64 = body.get("source_png_base64", body.get("png_base64", body.get("base64")))
    if b64 and isinstance(b64, str):
        text = b64.strip()
        if text.startswith("data:") and ";base64," in text:
            text = text.split(";base64,", 1)[1]
        text = re.sub(r"\s+", "", text)
        try:
            raw_bytes = base64.b64decode(text, validate=True)
        except Exception as exc:
            raise ValueError(f"Invalid base64 PNG for appicon: {exc}") from exc
        in_dir = _UGS_TEMP / "appicon_inputs"
        in_dir.mkdir(parents=True, exist_ok=True)
        src_path = in_dir / f"icon_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.png"
        src_path.write_bytes(raw_bytes)
        source_png = str(src_path)
    if not source_png:
        raise ValueError("Missing source_png_base64 or source_png")
    if not os.path.isfile(source_png):
        raise FileNotFoundError(source_png)

    asset_catalog = body.get("asset_catalog") or None
    set_name = str(body.get("set_name") or "AppIcon")
    rt = _import_rt()
    ctx = {
        "source_png": source_png,
        "project_dir": project_dir,
        "asset_catalog": asset_catalog,
        "set_name": set_name,
    }
    res = call_flex(rt.generate_appicon, ctx)
    out = dict(res) if isinstance(res, dict) else {}
    out["ok"] = out.get("ok", True)
    images = out.get("images") if isinstance(out.get("images"), list) else []
    norm_images = []
    for im in images:
        if not isinstance(im, dict):
            continue
        d = dict(im)
        p = str(d.get("path") or "")
        if p and not d.get("preview_url"):
            d["preview_url"] = "/api/raw-file?path=" + urllib.parse.quote(p)
        if not d.get("name") and p:
            d["name"] = Path(p).name
        dims = _parse_px_dims(d.get("px"))
        if dims:
            d.setdefault("width", dims[0])
            d.setdefault("height", dims[1])
        norm_images.append(d)
    out["images"] = norm_images
    if not out.get("iconset_path"):
        out["iconset_path"] = out.get("appiconset") or ""
    return out


_GET_ROUTES: dict[str, Any] = {
    "/api/ext/lsp/status": _route_lsp_status,
    "/api/ext/lsp/diagnostics": _route_lsp_diagnostics_get,
    "/api/ext/ide/companion": _route_ide_companion,
    "/api/ext/ide/symbols": _route_ide_symbols,
    "/api/ext/ide/files": _route_ide_files,
    "/api/ext/debug/watches": _route_debug_watches_get,
    "/api/ext/logs/list": _route_logs_list,
    "/api/ext/logs/history": _route_logs_history,
    "/api/ext/project/overview": _route_project_overview,
    "/api/ext/project/plist": _route_project_plist_get,
    "/api/ext/sign/list": _route_sign_list_get,
    "/api/ext/sign/ios/status": _route_ios_signing_status,
    "/api/ext/sign/apple/status": _route_apple_sign_status,
    "/api/ext/sign/apple/login/poll": _route_apple_login_poll,
    "/api/ext/sim/list": _route_sim_list,
    "/api/ext/usb/list": _route_usb_list,
    "/api/ext/crashes": _route_crashes_get,
    "/api/ext/git/status": _route_git_status,
    "/api/ext/git/diff": _route_git_diff,
    "/api/ext/git/branches": _route_git_branches,
}

_POST_ROUTES: dict[str, Any] = {
    "/api/ext/lsp/start": _route_lsp_start,
    "/api/ext/lsp/restart": _route_lsp_restart,
    "/api/ext/lsp/open": _route_lsp_open,
    "/api/ext/lsp/change": _route_lsp_change,
    "/api/ext/lsp/save": _route_lsp_save,
    "/api/ext/lsp/close": _route_lsp_close,
    "/api/ext/lsp/completion": _route_lsp_completion,
    "/api/ext/lsp/definition": _lsp_locations_route(["definition"]),
    "/api/ext/lsp/declaration": _lsp_locations_route(["declaration"]),
    "/api/ext/lsp/hover": _route_lsp_hover,
    "/api/ext/lsp/references": _lsp_locations_route(["references"]),
    "/api/ext/lsp/signatureHelp": _route_lsp_signature_help,
    "/api/ext/lsp/documentSymbol": _route_lsp_document_symbol,
    "/api/ext/lsp/workspaceSymbol": _route_lsp_workspace_symbol,
    "/api/ext/lsp/rename": _route_lsp_rename,
    "/api/ext/lsp/codeAction": _route_lsp_code_action,
    "/api/ext/lsp/format": _route_lsp_format,
    "/api/ext/debug/stop": _route_debug_stop,
    "/api/ext/debug/breakpoint/upsert": _route_debug_bp_upsert,
    "/api/ext/debug/breakpoint/delete": _route_debug_bp_delete,
    "/api/ext/debug/expand": _route_debug_expand,
    "/api/ext/debug/eval": _route_debug_eval,
    "/api/ext/debug/watch/add": _route_debug_watch_add,
    "/api/ext/debug/watch/remove": _route_debug_watch_remove,
    "/api/ext/logs/start": _route_logs_start,
    "/api/ext/logs/stop": _route_logs_stop,
    "/api/ext/project/add-file": _route_project_add_file,
    "/api/ext/project/remove-file": _route_project_remove_file,
    "/api/ext/project/rename-file": _route_project_rename_file,
    "/api/ext/project/build-setting": _route_project_build_setting,
    "/api/ext/project/build-phase": _route_project_build_phase,
    "/api/ext/project/add-shell-phase": _route_project_add_shell_phase,
    "/api/ext/project/plist": _route_project_plist_post,
    "/api/ext/sign/cert": _route_sign_cert,
    "/api/ext/sign/provision": _route_sign_provision,
    "/api/ext/sign/list": _route_sign_list_post,
    "/api/ext/sign/inspect": _route_sign_inspect,
    "/api/ext/sign/bundle": _route_sign_bundle,
    "/api/ext/sign/resign-ipa": _route_sign_resign_ipa,
    "/api/ext/sign/ios/status": _route_ios_signing_status,
    "/api/ext/sign/ios/save": _route_ios_signing_save,
    "/api/ext/sign/apple/status": _route_apple_sign_status,
    "/api/ext/sign/apple/login/start": _route_apple_login_start,
    "/api/ext/sign/apple/login/poll": _route_apple_login_poll,
    "/api/ext/sign/apple/login/code": _route_apple_login_code,
    "/api/ext/sign/apple/login/cancel": _route_apple_login_cancel,
    "/api/ext/sign/apple/logout": _route_apple_logout,
    "/api/ext/sign/apple/switch": _route_apple_switch,
    "/api/ext/sign/apple/sign": _route_apple_sign_ipa,
    "/api/ext/sim/list": _route_sim_list,
    "/api/ext/sim/action": _route_sim_action,
    "/api/ext/usb/list": _route_usb_list,
    "/api/ext/usb/action": _route_usb_action,
    "/api/ext/crashes": _route_crashes_post,
    "/api/ext/crashes/fetch": _route_crashes_fetch,
    "/api/ext/git/status": _route_git_status,
    "/api/ext/git/diff": _route_git_diff,
    "/api/ext/git/stage": _route_git_stage,
    "/api/ext/git/unstage": _route_git_unstage,
    "/api/ext/git/discard": _route_git_discard,
    "/api/ext/git/checkout": _route_git_checkout,
    "/api/ext/git/commit": _route_git_commit,
    "/api/ext/git/branches": _route_git_branches,
    "/api/ext/analyze": _route_analyze,
    "/api/ext/appicon": _route_appicon,
}


def _lookup_route(table: dict, clean_path: str) -> Any:
    fn = table.get(clean_path)
    if fn is None:
        stripped = clean_path.rstrip("/")
        if stripped:
            fn = table.get(stripped)
    return fn


def _handle(method: str, handler: Any, app: Any, path: str, data: Any, send_json: Any = None) -> bool:
    if not isinstance(path, str) or not path.startswith("/api/ext/"):
        return False

    clean_path = urllib.parse.urlparse(path).path
    try:
        _ensure_bootstrapped(app)
    except Exception:
        pass

    table = _GET_ROUTES if method == "GET" else _POST_ROUTES
    fn = _lookup_route(table, clean_path)
    if fn is None:
        payload: dict = {"ok": False, "error": f"Unknown ext endpoint: {path}"}
        status = 404
    else:
        try:
            data_dict = data if isinstance(data, dict) else {}
            res = fn(app, data_dict)
            payload = res if isinstance(res, dict) else _with_default_ok(res)
            status = 200
        except FileNotFoundError as exc:
            payload = {"ok": False, "error": str(exc) or f"File not found ({exc})"}
            status = 200
        except Exception as exc:
            msg = str(exc) or exc.__class__.__name__
            payload = {"ok": False, "error": msg}
            status = 200

    _send_response(handler, payload, status, send_json)
    return True


def handle_get(handler: Any, app: Any, path: str, qs: dict, send_json: Any = None) -> bool:
    return _handle("GET", handler, app, path, qs if isinstance(qs, dict) else {}, send_json)


def handle_post(handler: Any, app: Any, path: str, body: dict, send_json: Any = None) -> bool:
    return _handle("POST", handler, app, path, body if isinstance(body, dict) else {}, send_json)
