#!/usr/bin/env python3
"""Offline clangd LSP bridge for XCodeCross IDE (ObjC/ObjC++/C/C++)."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from compile_db import CC_STATE_ROOT, LLVM_BIN, generate_compile_commands, normalize_xcodeproj

CLANGD_EXE = LLVM_BIN / "clangd.exe"
CLANG_FORMAT_EXE = LLVM_BIN / "clang-format.exe"


def _norm_path(path: str | Path) -> str:
    return str(Path(path).resolve())


def _find_key(mapping: dict[str, Any], path: str) -> str | None:
    if path in mapping:
        return path
    target = os.path.normcase(path)
    for k in mapping:
        if os.path.normcase(k) == target:
            return k
    return None


def path_to_uri(path: str | Path) -> str:
    p = Path(path).resolve()
    return "file:///" + urllib.parse.quote(str(p).replace("\\", "/"), safe="/:")


def uri_to_path(uri: str) -> str:
    if not uri:
        return ""
    if uri.lower().startswith("file:"):
        parsed = urllib.parse.urlparse(uri)
        raw = urllib.parse.unquote(parsed.path or "")
        if os.name == "nt":
            if parsed.netloc and parsed.netloc.lower() not in ("", "localhost"):
                raw = f"//{parsed.netloc}{raw}"
            elif len(raw) >= 3 and raw[0] == "/" and raw[1].isalpha() and raw[2] == ":":
                raw = raw[1:]
        elif parsed.netloc and parsed.netloc.lower() not in ("", "localhost"):
            raw = f"//{parsed.netloc}{raw}"
        return str(Path(raw).resolve())
    return str(Path(uri).resolve())


def _lang_id(path: str) -> str:
    ext = Path(path).suffix.lower()
    return {
        ".mm": "objective-cpp", ".m": "objective-c",
        ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp",
        ".h": "objective-c", ".c": "c",
    }.get(ext, "cpp")


def _lsp_pos_to_local(p: dict[str, Any]) -> tuple[int, int]:
    return int(p.get("line", 0) or 0) + 1, int(p.get("character", 0) or 0) + 1


def _local_to_lsp(line: int, character: int) -> dict[str, int]:
    return {"line": max(0, int(line) - 1), "character": max(0, int(character) - 1)}


def _to_lsp_diag(d: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(d, dict):
        return None
    raw = d.get("raw")
    if isinstance(raw, dict) and isinstance(raw.get("range"), dict):
        return raw
    if isinstance(d.get("range"), dict):
        return d
    if "start_line" in d or "line" in d:
        sl = d.get("start_line", d.get("line", 1))
        sc = d.get("start_col", d.get("character", 1))
        el = d.get("end_line", sl)
        ec = d.get("end_col", sc)
        out: dict[str, Any] = {
            "range": {"start": _local_to_lsp(sl, sc), "end": _local_to_lsp(el, ec)},
            "message": str(d.get("message") or ""),
            "severity": int(d.get("severity") or 1),
            "source": str(d.get("source") or "clangd"),
        }
        if d.get("code") is not None:
            out["code"] = d["code"]
        return out
    return None


class ClangdSession:
    def __init__(self, on_diagnostics: Callable[[str, list[dict[str, Any]]], None] | None = None) -> None:
        self.on_diagnostics = on_diagnostics
        self._diag_listeners: list[Callable[[str, list[dict[str, Any]]], None]] = []
        self._proc: subprocess.Popen[bytes] | None = None
        self._write_lock = threading.Lock()
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._next_id = 1
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: list[str] = []

        self.key: tuple[str, str | None, str, str] | None = None
        self.xcodeproj = ""
        self.cc_dir = ""
        self.root_dir = ""
        self.capabilities: dict[str, Any] = {}
        self.docs: dict[str, dict[str, Any]] = {}
        self.diagnostics: dict[str, list[dict[str, Any]]] = {}
        self.started_at = 0.0
        self.last_error = ""

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def add_diagnostics_listener(self, cb: Callable[[str, list[dict[str, Any]]], None]) -> None:
        if cb not in self._diag_listeners:
            self._diag_listeners.append(cb)

    def remove_diagnostics_listener(self, cb: Callable[[str, list[dict[str, Any]]], None]) -> None:
        if cb in self._diag_listeners:
            self._diag_listeners.remove(cb)

    def ensure_started(self, xcodeproj: str, target: str | None = None, configuration: str = "Debug", sdk: str = "iphonesimulator", force: bool = False) -> dict[str, Any]:
        xp = normalize_xcodeproj(xcodeproj)
        sdk_norm = {"ios": "iphoneos", "iossim": "iphonesimulator", "macos": "macosx"}.get(sdk.lower(), sdk.lower())
        key = (str(xp).lower(), (target or "").lower(), configuration, sdk_norm)
        if self.running and self.key == key and not force:
            return {"ok": True, "started": False, "already_running": True, "status": self.status()}

        self.stop()
        if not CLANGD_EXE.is_file():
            raise FileNotFoundError(f"clangd not found at {CLANGD_EXE}")

        cc_info = generate_compile_commands(
            str(xp), target=target, configuration=configuration, sdk=sdk_norm,
            out_dir=str(CC_STATE_ROOT / f"lsp_{xp.stem}_{sdk_norm}_{configuration}"),
        )
        self.cc_dir = str(cc_info["dir"])
        if not (Path(self.cc_dir) / "compile_commands.json").is_file():
            raise FileNotFoundError(f"compile_commands.json missing in {self.cc_dir}")
        self.root_dir = str(xp.parent.resolve())
        self.xcodeproj = str(xp)
        cmd = [
            str(CLANGD_EXE),
            f"--compile-commands-dir={self.cc_dir}",
            "--background-index",
            "--background-index-priority=normal",
            "-j=2",
            "--completion-style=bundled",
            "--header-insertion=never",
            "--pch-storage=memory",
            "--limit-results=100",
            "--log=error",
            "-clang-tidy=false",
        ]
        env = os.environ.copy()
        env.pop("PYTHONHOME", None)
        env.pop("PYTHONPATH", None)
        self._proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=self.root_dir, env=env,
        )
        proc = self._proc
        self.key = key
        self.docs = {}
        self.diagnostics = {}
        with self._pending_lock:
            self._pending = {}
        self._stderr_tail = []
        self.last_error = ""
        self.started_at = time.time()

        self._reader_thread = threading.Thread(target=self._reader_loop, args=(proc,), daemon=True)
        self._reader_thread.start()
        self._stderr_thread = threading.Thread(target=self._stderr_loop, args=(proc,), daemon=True)
        self._stderr_thread.start()

        params = {
            "processId": os.getpid(),
            "rootUri": path_to_uri(self.root_dir),
            "rootPath": self.root_dir,
            "capabilities": {
                "textDocument": {
                    "synchronization": {"dynamicRegistration": False, "willSave": False, "willSaveWaitUntil": False, "didSave": True},
                    "completion": {"completionItem": {"snippetSupport": True, "documentationFormat": ["markdown", "plaintext"], "labelDetailsSupport": False}, "completionItemKind": {"valueSet": list(range(1, 26))}},
                    "hover": {"contentFormat": ["markdown", "plaintext"]},
                    "definition": {"linkSupport": True},
                    "declaration": {"linkSupport": True},
                    "references": {},
                    "signatureHelp": {"signatureInformation": {"documentationFormat": ["markdown", "plaintext"], "parameterInformation": {"labelOffsetSupport": True}}},
                    "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                    "rename": {"prepareSupport": False},
                    "codeAction": {"codeActionLiteralSupport": {"codeActionKind": {"valueSet": ["quickfix", "refactor", "source"]}}},
                    "publishDiagnostics": {"relatedInformation": True, "versionSupport": False, "codeDescriptionSupport": False, "dataSupport": True},
                },
                "workspace": {"workspaceFolders": True, "symbol": {}, "applyEdit": True, "configuration": True},
            },
            "workspaceFolders": [{"uri": path_to_uri(self.root_dir), "name": xp.stem}],
            "initializationOptions": {"compilationDatabasePath": self.cc_dir, "fallbackFlags": ["-std=c++20"]},
        }
        res = self.request("initialize", params, timeout=40)
        if res.get("error") or not isinstance(res.get("result"), dict):
            err = res.get("error")
            stderr_info = " | ".join(self._stderr_tail[-5:])
            self.stop()
            raise RuntimeError(f"clangd initialize failed: {err or 'no result'}; stderr: {stderr_info}")
        self.capabilities = res["result"].get("capabilities") or {}
        self.notify("initialized", {})
        return {"ok": True, "started": True, "cc_info": cc_info, "status": self.status()}

    @staticmethod
    def _write_to_proc(proc: subprocess.Popen[bytes], obj: dict[str, Any]) -> None:
        if not proc.stdin:
            raise RuntimeError("clangd stdin unavailable")
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        pkt = b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body
        proc.stdin.write(pkt)
        proc.stdin.flush()

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        self.key = None
        if proc is not None:
            try:
                if proc.poll() is None and proc.stdin:
                    self._write_to_proc(proc, {"jsonrpc": "2.0", "id": 999999, "method": "shutdown", "params": None})
                    self._write_to_proc(proc, {"jsonrpc": "2.0", "method": "exit", "params": None})
            except Exception:
                pass
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass

        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for q in pending:
            try:
                q.put_nowait({"error": {"code": -32803, "message": "clangd session stopped"}})
            except Exception:
                pass

        cur = threading.current_thread()
        for t in (self._reader_thread, self._stderr_thread):
            if t is not None and t is not cur and t.is_alive():
                t.join(timeout=2.0)
        self._reader_thread = None
        self._stderr_thread = None
        self.docs = {}

    def restart(self, xcodeproj: str | None = None, target: str | None = None, configuration: str | None = None, sdk: str | None = None) -> dict[str, Any]:
        if self.key is None and not xcodeproj and not self.xcodeproj:
            raise ValueError("No clangd session to restart")
        k = self.key
        xp = xcodeproj or self.xcodeproj or (k[0] if k else "")
        tg = target if target is not None else (k[1] if k else None)
        cf = configuration or (k[2] if k else "Debug")
        sk = sdk or (k[3] if k else "iphonesimulator")
        return self.ensure_started(xp, tg, cf, sk, force=True)

    def _reader_loop(self, proc: subprocess.Popen[bytes] | None = None) -> None:
        proc = proc or self._proc
        if not proc or not proc.stdout:
            return
        f = proc.stdout
        try:
            while True:
                line = f.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                if not line.lower().startswith(b"content-length:"):
                    continue
                try:
                    n = int(line.split(b":", 1)[1].strip())
                except ValueError:
                    continue
                while True:
                    h = f.readline()
                    if not h or h in (b"\r\n", b"\n"):
                        break
                body = bytearray()
                while len(body) < n:
                    chunk = f.read(n - len(body))
                    if not chunk:
                        break
                    body.extend(chunk)
                if len(body) != n:
                    break
                try:
                    msg = json.loads(bytes(body).decode("utf-8", "replace"))
                except Exception:
                    continue
                if isinstance(msg, dict):
                    self._handle_msg(msg)
        except Exception as exc:
            self.last_error = str(exc)
        finally:
            if self._proc is proc:
                with self._pending_lock:
                    pending = list(self._pending.values())
                    self._pending.clear()
                for q in pending:
                    try:
                        q.put_nowait({"error": {"message": "clangd process exited"}})
                    except Exception:
                        pass

    def _stderr_loop(self, proc: subprocess.Popen[bytes] | None = None) -> None:
        proc = proc or self._proc
        if not proc or not proc.stderr:
            return
        try:
            for line in proc.stderr:
                s = line.decode("utf-8", "replace").rstrip()
                self._stderr_tail.append(s)
                if len(self._stderr_tail) > 80:
                    self._stderr_tail = self._stderr_tail[-80:]
        except Exception:
            pass

    def _handle_msg(self, msg: dict[str, Any]) -> None:
        if "id" in msg and "method" not in msg:
            with self._pending_lock:
                q = self._pending.pop(msg["id"], None)
            if q is not None:
                try:
                    q.put_nowait(msg)
                except Exception:
                    pass
            return
        if "method" in msg and "id" in msg:
            method = msg["method"]
            result: Any = None
            if method == "workspace/configuration":
                items = (msg.get("params") or {}).get("items") or []
                result = [{} for _ in items]
            try:
                self.notify_response(msg["id"], result)
            except Exception:
                pass
            return
        method = msg.get("method")
        if method == "textDocument/publishDiagnostics":
            params = msg.get("params") or {}
            uri = params.get("uri", "")
            path = uri_to_path(uri)
            raw_diags = params.get("diagnostics")
            diags = raw_diags if isinstance(raw_diags, list) else []
            self.diagnostics[path] = diags
            callbacks: list[Callable[[str, list[dict[str, Any]]], None]] = []
            for cb in self._diag_listeners:
                if cb not in callbacks:
                    callbacks.append(cb)
            if self.on_diagnostics is not None and self.on_diagnostics not in callbacks:
                callbacks.append(self.on_diagnostics)
            for cb in callbacks:
                try:
                    cb(path, diags)
                except Exception:
                    pass

    def notify_response(self, req_id: Any, result: Any) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _send(self, obj: dict[str, Any]) -> None:
        proc = self._proc
        if not proc or proc.poll() is not None or not proc.stdin:
            raise RuntimeError("clangd is not running")
        with self._write_lock:
            self._write_to_proc(proc, obj)

    def notify(self, method: str, params: Any) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: Any, timeout: float = 20.0) -> dict[str, Any]:
        t0 = time.time()
        with self._pending_lock:
            rid = self._next_id
            self._next_id += 1
            q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[rid] = q
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            msg = q.get(timeout=timeout)
            elapsed = int((time.time() - t0) * 1000)
            return {"result": msg.get("result"), "error": msg.get("error"), "elapsed_ms": elapsed}
        except queue.Empty:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise TimeoutError(f"LSP {method} timed out after {timeout}s")
        except Exception:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise

    def _doc_param(self, path: str) -> dict[str, Any]:
        return {"uri": path_to_uri(path)}

    def did_open(self, path: str, text: str | None = None) -> dict[str, Any]:
        self.ensure_running_guard()
        p = _norm_path(path)
        if text is None:
            text = Path(p).read_text(encoding="utf-8", errors="replace")
        existing = _find_key(self.docs, p)
        if existing is not None:
            return self.did_change(p, text)
        self.docs[p] = {"uri": path_to_uri(p), "text": text, "version": 1}
        self.notify("textDocument/didOpen", {
            "textDocument": {"uri": path_to_uri(p), "languageId": _lang_id(p), "version": 1, "text": text}
        })
        return {"ok": True, "opened": p, "version": 1}

    def did_change(self, path: str, text: str) -> dict[str, Any]:
        self.ensure_running_guard()
        p = _norm_path(path)
        k = _find_key(self.docs, p)
        if k is None:
            return self.did_open(p, text)
        self.docs[k]["version"] += 1
        self.docs[k]["text"] = text
        self.notify("textDocument/didChange", {
            "textDocument": {"uri": self.docs[k]["uri"], "version": self.docs[k]["version"]},
            "contentChanges": [{"text": text}],
        })
        return {"ok": True, "version": self.docs[k]["version"]}

    def did_save(self, path: str) -> None:
        p = _norm_path(path)
        k = _find_key(self.docs, p)
        if self.running and k is not None:
            self.notify("textDocument/didSave", {"textDocument": {"uri": self.docs[k]["uri"]}})

    def did_close(self, path: str) -> None:
        p = _norm_path(path)
        k = _find_key(self.docs, p)
        if self.running and k is not None:
            uri = self.docs[k]["uri"]
            self.docs.pop(k, None)
            dk = _find_key(self.diagnostics, p)
            if dk is not None:
                self.diagnostics.pop(dk, None)
            try:
                self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
            except Exception:
                pass

    def ensure_running_guard(self) -> None:
        if not self.running:
            if self.key or self.xcodeproj:
                k = self.key
                self.ensure_started(
                    self.xcodeproj or (k[0] if k else ""),
                    k[1] if k else None,
                    k[2] if k else "Debug",
                    k[3] if k else "iphonesimulator",
                    force=True,
                )
            else:
                raise RuntimeError("clangd session has not been started (call lsp/start or lsp/ensure first)")

    def ensure_open(self, path: str) -> str:
        self.ensure_running_guard()
        p = _norm_path(path)
        if _find_key(self.docs, p) is None:
            self.did_open(p)
        return p

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "pid": self._proc.pid if self._proc and self.running else None,
            "project": self.xcodeproj or (self.key[0] if self.key else None),
            "target": self.key[1] if self.key else None,
            "configuration": self.key[2] if self.key else None,
            "sdk": self.key[3] if self.key else None,
            "compile_commands_dir": self.cc_dir,
            "root_dir": self.root_dir,
            "open_docs": len(self.docs),
            "diagnostic_files": len([k for k, v in self.diagnostics.items() if v]),
            "uptime_sec": round(time.time() - self.started_at, 1) if self.started_at else 0,
            "stderr_tail": self._stderr_tail[-10:],
        }

    @staticmethod
    def _loc_item(loc: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(loc, dict) or not loc:
            return None
        if "targetUri" in loc:
            uri = loc["targetUri"]
            rng = loc.get("targetSelectionRange") or loc.get("targetRange") or {}
        else:
            uri = loc.get("uri", "")
            rng = loc.get("range") or {}
        s = rng.get("start", {}) or {}
        e = rng.get("end", {}) or {}
        if not uri:
            return None
        return {
            "file": uri_to_path(uri),
            "line": int(s.get("line", 0) or 0) + 1,
            "character": int(s.get("character", 0) or 0) + 1,
            "end_line": int(e.get("line", 0) or 0) + 1,
            "end_character": int(e.get("character", 0) or 0) + 1,
        }

    @staticmethod
    def _as_locs(res: Any) -> list[Any]:
        if isinstance(res, list):
            return res
        if isinstance(res, dict):
            return [res]
        return []

    def definition(self, path: str, line: int, character: int) -> dict[str, Any]:
        p = self.ensure_open(path)
        params = {"textDocument": self._doc_param(p), "position": _local_to_lsp(line, character)}
        r1 = self.request("textDocument/definition", params)
        items = [x for x in (self._loc_item(l) for l in self._as_locs(r1.get("result"))) if x]
        return {"ok": r1.get("error") is None, "locations": items, "elapsed_ms": r1.get("elapsed_ms", 0), "error": r1.get("error")}

    def declaration(self, path: str, line: int, character: int) -> dict[str, Any]:
        p = self.ensure_open(path)
        params = {"textDocument": self._doc_param(p), "position": _local_to_lsp(line, character)}
        r = self.request("textDocument/declaration", params)
        items = [x for x in (self._loc_item(l) for l in self._as_locs(r.get("result"))) if x]
        return {"ok": r.get("error") is None, "locations": items, "elapsed_ms": r.get("elapsed_ms", 0), "error": r.get("error")}

    def references(self, path: str, line: int, character: int, include_declaration: bool = True) -> dict[str, Any]:
        p = self.ensure_open(path)
        params = {"textDocument": self._doc_param(p), "position": _local_to_lsp(line, character), "context": {"includeDeclaration": include_declaration}}
        r = self.request("textDocument/references", params, timeout=30)
        res = r.get("result")
        raw_locs = res if isinstance(res, list) else []
        items = [x for x in (self._loc_item(l) for l in raw_locs) if x]
        return {"ok": r.get("error") is None, "locations": items, "count": len(items), "elapsed_ms": r.get("elapsed_ms", 0), "error": r.get("error")}

    def hover(self, path: str, line: int, character: int) -> dict[str, Any]:
        p = self.ensure_open(path)
        params = {"textDocument": self._doc_param(p), "position": _local_to_lsp(line, character)}
        r = self.request("textDocument/hover", params)
        res = r.get("result") if isinstance(r.get("result"), dict) else {}
        contents = res.get("contents")
        md_parts: list[str] = []
        if isinstance(contents, dict):
            v = contents.get("value")
            if v is None and contents.get("language") and contents.get("value") is not None:
                v = f"```{contents['language']}\n{contents.get('value', '')}\n```"
            if isinstance(v, str):
                md_parts.append(v)
        elif isinstance(contents, list):
            for c in contents:
                if isinstance(c, dict) and isinstance(c.get("value"), str):
                    md_parts.append(c["value"])
                elif isinstance(c, str):
                    md_parts.append(c)
        elif isinstance(contents, str):
            md_parts.append(contents)
        return {
            "ok": r.get("error") is None,
            "markdown": "\n\n---\n\n".join(x for x in md_parts if x).strip(),
            "range": res.get("range") if isinstance(res, dict) else None,
            "elapsed_ms": r.get("elapsed_ms", 0),
            "error": r.get("error"),
        }

    def completion(self, path: str, line: int, character: int, trigger_char: str = "") -> dict[str, Any]:
        p = self.ensure_open(path)
        ctx: dict[str, Any] = {"triggerKind": 2, "triggerCharacter": trigger_char} if trigger_char else {"triggerKind": 1}
        params = {"textDocument": self._doc_param(p), "position": _local_to_lsp(line, character), "context": ctx}
        r = self.request("textDocument/completion", params, timeout=30)
        res = r.get("result") or []
        raw_items = res.get("items") if isinstance(res, dict) else res
        raw_items = raw_items if isinstance(raw_items, list) else []
        items = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            doc = it.get("documentation")
            if isinstance(doc, dict):
                doc = doc.get("value", "")
            label = str(it.get("label") or "").strip()
            insert = it.get("insertText") or label
            text_edit = it.get("textEdit") if isinstance(it.get("textEdit"), dict) else None
            edit_range = None
            if text_edit is not None:
                nt = text_edit.get("newText")
                if isinstance(nt, str) and nt:
                    insert = nt
                rng = text_edit.get("range") or text_edit.get("replace") or text_edit.get("insert")
                if isinstance(rng, dict):
                    s, e = rng.get("start") or {}, rng.get("end") or {}
                    edit_range = {
                        "start_line": int(s.get("line", 0) or 0) + 1, "start_col": int(s.get("character", 0) or 0) + 1,
                        "end_line": int(e.get("line", 0) or 0) + 1, "end_col": int(e.get("character", 0) or 0) + 1,
                    }
            items.append({
                "label": label,
                "insertText": str(insert or ""),
                "detail": it.get("detail") or "",
                "documentation": str(doc or ""),
                "kind": it.get("kind") or 1,
                "sortText": it.get("sortText") or label,
                "filterText": it.get("filterText") or label,
                "is_snippet": int(it.get("insertTextFormat") or 1) == 2,
                "range": edit_range,
            })
        return {
            "ok": r.get("error") is None,
            "items": items,
            "count": len(items),
            "is_incomplete": bool(isinstance(res, dict) and res.get("isIncomplete")),
            "elapsed_ms": r.get("elapsed_ms", 0),
            "error": r.get("error"),
        }

    def signature_help(self, path: str, line: int, character: int) -> dict[str, Any]:
        p = self.ensure_open(path)
        params = {"textDocument": self._doc_param(p), "position": _local_to_lsp(line, character)}
        r = self.request("textDocument/signatureHelp", params)
        res = r.get("result") if isinstance(r.get("result"), dict) else {}
        sigs = res.get("signatures") if isinstance(res.get("signatures"), list) else []
        return {
            "ok": r.get("error") is None,
            "signatures": sigs,
            "activeSignature": res.get("activeSignature") if res.get("activeSignature") is not None else 0,
            "activeParameter": res.get("activeParameter") if res.get("activeParameter") is not None else 0,
            "elapsed_ms": r.get("elapsed_ms", 0),
            "error": r.get("error"),
        }

    def document_symbol(self, path: str) -> dict[str, Any]:
        p = self.ensure_open(path)
        params = {"textDocument": self._doc_param(p)}
        r = self.request("textDocument/documentSymbol", params, timeout=30)
        res = r.get("result") if isinstance(r.get("result"), list) else []
        out: list[dict[str, Any]] = []

        def walk(node: dict[str, Any], container: str = "") -> None:
            name = str(node.get("name") or "")
            loc = node.get("location") if isinstance(node.get("location"), dict) else {}
            rng = node.get("range") or loc.get("range") or {}
            s = rng.get("start") or {}
            e = rng.get("end") or {}
            out.append({
                "name": name,
                "kind": node.get("kind", 0),
                "line": int(s.get("line", 0) or 0) + 1,
                "character": int(s.get("character", 0) or 0) + 1,
                "end_line": int(e.get("line", 0) or 0) + 1,
                "end_character": int(e.get("character", 0) or 0) + 1,
                "container": container or node.get("containerName") or "",
                "detail": node.get("detail") or "",
            })
            for ch in node.get("children") or []:
                if isinstance(ch, dict):
                    walk(ch, name)

        for item in res:
            if isinstance(item, dict):
                walk(item)
        return {"ok": r.get("error") is None, "symbols": out, "count": len(out), "elapsed_ms": r.get("elapsed_ms", 0), "error": r.get("error")}

    def workspace_symbol(self, query: str = "") -> dict[str, Any]:
        r = self.request("workspace/symbol", {"query": query or ""}, timeout=25)
        raw = r.get("result") if isinstance(r.get("result"), list) else []
        out = []
        for s in raw:
            if not isinstance(s, dict):
                continue
            loc = s.get("location") or {}
            it = self._loc_item(loc)
            if it:
                out.append({"name": s.get("name"), "kind": s.get("kind"), "container": s.get("containerName") or "", **it})
        return {"ok": r.get("error") is None, "symbols": out, "count": len(out), "elapsed_ms": r.get("elapsed_ms", 0), "error": r.get("error")}

    @staticmethod
    def _normalize_edits(edit: dict[str, Any] | None) -> list[dict[str, Any]]:
        if not isinstance(edit, dict) or not edit:
            return []
        by_file: dict[str, list[dict[str, Any]]] = {}

        def add_text_edits(uri: str, eds: list[dict[str, Any]]) -> None:
            if not uri:
                return
            p = uri_to_path(uri)
            bucket = by_file.setdefault(p, [])
            for e in eds or []:
                if not isinstance(e, dict):
                    continue
                rng = e.get("range") or {}
                s, en = rng.get("start") or {}, rng.get("end") or {}
                bucket.append({
                    "start_line": int(s.get("line", 0) or 0) + 1,
                    "start_col": int(s.get("character", 0) or 0) + 1,
                    "end_line": int(en.get("line", 0) or 0) + 1,
                    "end_col": int(en.get("character", 0) or 0) + 1,
                    "new_text": e.get("newText", ""),
                })

        if isinstance(edit.get("changes"), dict):
            for uri, eds in edit["changes"].items():
                add_text_edits(uri, eds)
        for dc in edit.get("documentChanges") or []:
            if isinstance(dc, dict) and isinstance(dc.get("textDocument"), dict):
                add_text_edits(dc["textDocument"].get("uri", ""), dc.get("edits") or [])
        return [{"file": f, "edits": eds} for f, eds in by_file.items()]

    def rename(self, path: str, line: int, character: int, new_name: str) -> dict[str, Any]:
        p = self.ensure_open(path)
        params = {"textDocument": self._doc_param(p), "position": _local_to_lsp(line, character), "newName": new_name}
        r = self.request("textDocument/rename", params, timeout=30)
        return {"ok": r.get("error") is None, "file_edits": self._normalize_edits(r.get("result")), "error": r.get("error"), "elapsed_ms": r.get("elapsed_ms", 0)}

    def code_action(self, path: str, line: int, character: int, diagnostics: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        p = self.ensure_open(path)
        if diagnostics is None:
            dk = _find_key(self.diagnostics, p)
            stored = self.diagnostics.get(dk, []) if dk is not None else []
            on_line = [d for d in stored if int(((d.get("range") or {}).get("start") or {}).get("line", -1) or 0) + 1 == int(line)]
            diags = on_line or stored
        else:
            diags = diagnostics
        lsp_diags = [x for x in (_to_lsp_diag(d) for d in (diags or [])) if x is not None]
        start_lsp = _local_to_lsp(line, character)
        end_lsp = dict(start_lsp)
        if lsp_diags:
            starts = [(d["range"]["start"]["line"], d["range"]["start"]["character"]) for d in lsp_diags]
            ends = [(d["range"]["end"]["line"], d["range"]["end"]["character"]) for d in lsp_diags]
            start_lsp = {"line": min(x[0] for x in starts), "character": min(x[1] for x in starts)}
            end_lsp = {"line": max(x[0] for x in ends), "character": max(x[1] for x in ends)}
        params = {
            "textDocument": self._doc_param(p),
            "range": {"start": start_lsp, "end": end_lsp},
            "context": {"diagnostics": lsp_diags},
        }
        r = self.request("textDocument/codeAction", params)
        out = []
        raw_res = r.get("result") if isinstance(r.get("result"), list) else []
        for a in raw_res:
            if isinstance(a, dict) and a.get("title"):
                cmd = a.get("command")
                cmd_str = cmd if isinstance(cmd, str) else (cmd.get("command") if isinstance(cmd, dict) else None)
                out.append({
                    "title": a.get("title"),
                    "kind": a.get("kind") or "",
                    "file_edits": self._normalize_edits(a.get("edit")),
                    "command": cmd_str,
                })
        return {"ok": r.get("error") is None, "actions": out, "elapsed_ms": r.get("elapsed_ms", 0), "error": r.get("error")}

    def format_text(self, path: str, content: str | None = None) -> dict[str, Any]:
        if not CLANG_FORMAT_EXE.is_file():
            raise FileNotFoundError(f"clang-format.exe missing: {CLANG_FORMAT_EXE}")
        p = Path(path).resolve()
        if content is None:
            k = _find_key(self.docs, str(p))
            content = self.docs[k]["text"] if k is not None else p.read_text(encoding="utf-8", errors="replace")
        proj_root = self.root_dir or str(p.parent)
        has_style = False
        cur = p.parent
        for _ in range(6):
            if (cur / ".clang-format").is_file():
                has_style = True
                break
            if os.path.normcase(str(cur)) == os.path.normcase(str(proj_root)):
                break
            cur = cur.parent
        style = "file" if has_style else "{BasedOnStyle: LLVM, IndentWidth: 4, ColumnLimit: 120}"
        t0 = time.time()
        pr = subprocess.run(
            [str(CLANG_FORMAT_EXE), f"-style={style}", f"-assume-filename={p}"],
            input=content, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        return {
            "ok": pr.returncode == 0,
            "formatted": pr.stdout,
            "original": content,
            "error": pr.stderr,
            "elapsed_ms": int((time.time() - t0) * 1000),
            "style": style,
        }


class LspManager:
    def __init__(self, bus=None) -> None:
        self.bus = bus
        self.session = ClangdSession()
        self.session.add_diagnostics_listener(self._on_diagnostics)
        self.last_queries: list[dict[str, Any]] = []

    def _on_diagnostics(self, path: str, raw_diags: list[dict[str, Any]]) -> None:
        items = []
        for d in raw_diags or []:
            rng = d.get("range") or {}
            s, e = rng.get("start") or {}, rng.get("end") or {}
            sev = int(d.get("severity") or 1)
            items.append({
                "file": path,
                "start_line": int(s.get("line", 0) or 0) + 1,
                "start_col": int(s.get("character", 0) or 0) + 1,
                "end_line": int(e.get("line", 0) or 0) + 1,
                "end_col": int(e.get("character", 0) or 0) + 1,
                "severity": sev,
                "severity_name": {1: "error", 2: "warning", 3: "information", 4: "hint"}.get(sev, "info"),
                "message": str(d.get("message") or ""),
                "source": d.get("source") or "clangd",
                "code": d.get("code"),
                "raw": d,
            })
        if self.bus is not None:
            try:
                self.bus.publish("lsp_diagnostics", {"file": path, "diagnostics": items, "count": len(items)})
            except Exception:
                pass
        return items

    def get_diagnostics(self, path: str) -> list[dict[str, Any]]:
        p = _norm_path(path)
        dk = _find_key(self.session.diagnostics, p)
        raw = self.session.diagnostics.get(dk, []) if dk is not None else []
        out = []
        for d in raw:
            rng = d.get("range") or {}
            s, e = rng.get("start") or {}, rng.get("end") or {}
            sev = int(d.get("severity") or 1)
            out.append({
                "file": p, "start_line": int(s.get("line", 0) or 0) + 1, "start_col": int(s.get("character", 0) or 0) + 1,
                "end_line": int(e.get("line", 0) or 0) + 1, "end_col": int(e.get("character", 0) or 0) + 1,
                "severity": sev, "severity_name": {1: "error", 2: "warning", 3: "information", 4: "hint"}.get(sev, "info"),
                "message": str(d.get("message") or ""), "source": d.get("source") or "clangd", "code": d.get("code"),
            })
        return out

    def stop(self) -> None:
        self.session.stop()

    def ensure_started(self, xcodeproj: str, target: str | None = None, configuration: str = "Debug", sdk: str = "iphonesimulator", force: bool = False) -> dict[str, Any]:
        return self.session.ensure_started(xcodeproj, target=target, configuration=configuration, sdk=sdk, force=force)

    def start(self, xcodeproj: str, target: str | None = None, configuration: str = "Debug", sdk: str = "iphonesimulator", force: bool = False) -> dict[str, Any]:
        return self.ensure_started(xcodeproj, target=target, configuration=configuration, sdk=sdk, force=force)

    def restart(self, xcodeproj: str | None = None, target: str | None = None, configuration: str | None = None, sdk: str | None = None) -> dict[str, Any]:
        return self.session.restart(xcodeproj=xcodeproj, target=target, configuration=configuration, sdk=sdk)

    def status(self) -> dict[str, Any]:
        return self.session.status()

    def did_open(self, path: str, text: str | None = None) -> dict[str, Any]:
        return self.session.did_open(path, text)

    def did_change(self, path: str, text: str) -> dict[str, Any]:
        return self.session.did_change(path, text)

    def did_save(self, path: str) -> None:
        return self.session.did_save(path)

    def did_close(self, path: str) -> None:
        return self.session.did_close(path)

    def definition(self, path: str, line: int, character: int) -> dict[str, Any]:
        return self.session.definition(path, line, character)

    def declaration(self, path: str, line: int, character: int) -> dict[str, Any]:
        return self.session.declaration(path, line, character)

    def references(self, path: str, line: int, character: int, include_declaration: bool = True) -> dict[str, Any]:
        return self.session.references(path, line, character, include_declaration=include_declaration)

    def hover(self, path: str, line: int, character: int) -> dict[str, Any]:
        return self.session.hover(path, line, character)

    def completion(self, path: str, line: int, character: int, trigger_char: str = "") -> dict[str, Any]:
        return self.session.completion(path, line, character, trigger_char=trigger_char)

    def signature_help(self, path: str, line: int, character: int) -> dict[str, Any]:
        return self.session.signature_help(path, line, character)

    def document_symbol(self, path: str) -> dict[str, Any]:
        return self.session.document_symbol(path)

    def workspace_symbol(self, query: str = "") -> dict[str, Any]:
        return self.session.workspace_symbol(query)

    def rename(self, path: str, line: int, character: int, new_name: str) -> dict[str, Any]:
        return self.session.rename(path, line, character, new_name)

    def code_action(self, path: str, line: int, character: int, diagnostics: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        return self.session.code_action(path, line, character, diagnostics=diagnostics)

    def format_text(self, path: str, content: str | None = None) -> dict[str, Any]:
        return self.session.format_text(path, content=content)


_LSP_SINGLETON: LspManager | None = None


def get_lsp_manager(bus=None) -> LspManager:
    global _LSP_SINGLETON
    if _LSP_SINGLETON is None:
        _LSP_SINGLETON = LspManager(bus=bus)
    elif bus is not None and _LSP_SINGLETON.bus is None:
        _LSP_SINGLETON.bus = bus
    return _LSP_SINGLETON
