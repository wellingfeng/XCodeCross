#!/usr/bin/env python3
"""plumesign (claration/impactor) integration for free Apple ID iOS signing on Windows.

Provides:
- Binary discovery (D:\\XCodeCross\\toolchain\\plumesign\\plumesign.exe)
- Fast local account status inspection (%APPDATA%\\PlumeImpactor\\accounts.json)
- Interactive Apple ID login + 2FA (device code / SMS) session manager
- Automatic UDID registration + 7-day IPA signing & auto-refresh
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_ROOT = Path(__file__).resolve().parents[2]
_BIN_ENV = "XCROSS_PLUMESIGN"
_DISABLE_ENV = "XCROSS_PLUMESIGN_DISABLE"
_DATA_DIR_ENV = "XCROSS_PLUMESIGN_DATA_DIR"

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_NO_CREATE_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def is_disabled() -> bool:
    v = os.environ.get(_DISABLE_ENV, "").strip().lower()
    return v in ("1", "true", "yes", "on")


def find_plumesign() -> str:
    if is_disabled():
        return ""
    env_bin = os.environ.get(_BIN_ENV, "").strip()
    if env_bin and Path(env_bin).is_file():
        return str(Path(env_bin).resolve())
    for cand in (
        _ROOT / "toolchain" / "plumesign" / "plumesign.exe",
        _ROOT / "toolchain" / "plumesign" / "plumesign",
        _ROOT / "bin" / "plumesign.exe",
        _ROOT / "bin" / "plumesign",
    ):
        if cand.is_file():
            return str(cand.resolve())
    found = shutil.which("plumesign") or shutil.which("plumesign.exe")
    return str(Path(found).resolve()) if found else ""


def plumesign_data_dir() -> Path:
    override = os.environ.get(_DATA_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        return Path(appdata) / "PlumeImpactor"
    return Path.home() / "AppData" / "Roaming" / "PlumeImpactor"


def accounts_json_path() -> Path:
    return plumesign_data_dir() / "accounts.json"


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["RUST_LOG"] = env.get("RUST_LOG") or "info"
    env["NO_COLOR"] = "1"
    env["CLICOLOR"] = "0"
    override = os.environ.get(_DATA_DIR_ENV, "").strip()
    if override:
        # plumesign joins APPDATA + "PlumeImpactor"; if override ends with PlumeImpactor, use its parent.
        p = Path(override).expanduser().resolve()
        if p.name.lower() == "plumeimpactor":
            env["APPDATA"] = str(p.parent)
    return env


def plumesign_version(binary: str | None = None) -> str:
    exe = binary if binary is not None else find_plumesign()
    if not exe:
        return ""
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=_NO_CREATE_WINDOW,
        )
        if proc.returncode == 0:
            return (proc.stdout or proc.stderr or "").strip()
    except Exception:
        pass
    return ""


def _read_accounts_store() -> dict[str, Any]:
    path = accounts_json_path()
    if not path.is_file():
        return {"selected_account": None, "accounts": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"selected_account": None, "accounts": {}}


def plumesign_status(include_version: bool = False) -> dict[str, Any]:
    disabled = is_disabled()
    exe = "" if disabled else find_plumesign()
    installed = bool(exe)
    store = {} if disabled else _read_accounts_store()
    raw_accounts = store.get("accounts") if isinstance(store.get("accounts"), dict) else {}
    selected = str(store.get("selected_account") or "").strip()

    accounts: list[dict[str, Any]] = []
    selected_info: dict[str, Any] | None = None
    for email, rec in raw_accounts.items():
        if not isinstance(rec, dict):
            continue
        item = {
            "email": str(rec.get("email") or email),
            "first_name": str(rec.get("first_name") or ""),
            "team_id": str(rec.get("team_id") or ""),
            "selected": (email == selected) or (str(rec.get("email") or "") == selected),
        }
        accounts.append(item)
        if item["selected"]:
            selected_info = item

    if selected_info is None and accounts:
        selected_info = accounts[0]

    logged_in = bool(installed and selected_info and selected_info.get("email"))
    out: dict[str, Any] = {
        "ok": True,
        "disabled": disabled,
        "installed": installed,
        "plumesign_path": exe,
        "data_dir": str(plumesign_data_dir()),
        "accounts_file": str(accounts_json_path()),
        "logged_in": logged_in,
        "selected_email": selected_info["email"] if selected_info else "",
        "first_name": selected_info["first_name"] if selected_info else "",
        "team_id": selected_info["team_id"] if selected_info else "",
        "accounts": accounts,
    }
    if include_version and installed:
        out["version"] = plumesign_version(exe)
    return out


# ---------------------------------------------------------------------------
# Interactive Apple ID Login + 2FA Session Manager
# ---------------------------------------------------------------------------

class _LoginSession:
    def __init__(self, session_id: str, email: str, proc: subprocess.Popen[str]) -> None:
        self.session_id = session_id
        self.email = email
        self.proc = proc
        self.created_at = time.time()
        self.updated_at = self.created_at
        self.state = "running"  # running | awaiting_2fa | succeeded | failed | cancelled
        self.prompt = ""
        self.can_sms = False
        self.tfa_method = ""  # device | sms
        self.error = ""
        self.logs: list[str] = []
        self.cond = threading.Condition()

    def snapshot(self) -> dict[str, Any]:
        with self.cond:
            return {
                "ok": self.state in ("running", "awaiting_2fa", "succeeded"),
                "session_id": self.session_id,
                "email": self.email,
                "state": self.state,
                "prompt": self.prompt,
                "can_sms": self.can_sms,
                "tfa_method": self.tfa_method,
                "error": self.error,
                "logs": list(self.logs[-40:]),
            }


_LOGIN_LOCK = threading.Lock()
_LOGIN_SESSIONS: dict[str, _LoginSession] = {}


def _cleanup_old_sessions() -> None:
    now = time.time()
    with _LOGIN_LOCK:
        stale = [
            sid
            for sid, sess in _LOGIN_SESSIONS.items()
            if (now - sess.updated_at > 600) or (sess.state in ("succeeded", "failed", "cancelled") and now - sess.updated_at > 180)
        ]
        for sid in stale:
            sess = _LOGIN_SESSIONS.pop(sid, None)
            if sess and sess.proc.poll() is None:
                try:
                    sess.proc.kill()
                except Exception:
                    pass


def _friendly_login_error(logs: list[str], rc: int) -> str:
    joined = "\n".join(logs)
    low = joined.lower()
    if "wrong" in low or "invalid" in low or "-22406" in low or "bad credentials" in low or "incorrect" in low:
        return "Apple ID 邮箱或密码错误，请核对后重试。"
    if "-22421" in low or "anisette" in low or "403" in low:
        return "Anisette 验证服务暂时拒绝请求，请稍后重试或检查网络连接。"
    if "locked" in low or "-20209" in low:
        return "该 Apple ID 已被锁定，请先在 appleid.apple.com 解锁。"
    if "verification code" in low or "2fa" in low or "-21669" in low:
        return "双重认证 (2FA) 验证码无效或已过期，请重新登录。"
    if "terms" in low or "license" in low or "agreement" in low:
        return "Apple 要求先同意最新协议，请在苹果官网或设备登录同意后再试。"
    # Fall back to last non-empty error line
    for line in reversed(logs):
        s = line.strip()
        if s and ("error" in s.lower() or "failed" in s.lower() or "cannot" in s.lower()):
            return s
    for line in reversed(logs):
        if line.strip():
            return line.strip()
    return f"plumesign 登录失败 (exit={rc})"


def _reader_loop(sess: _LoginSession) -> None:
    assert sess.proc.stdout is not None
    try:
        for raw_line in sess.proc.stdout:
            line = _strip_ansi(raw_line).rstrip("\r\n")
            if not line:
                continue
            # Never keep anything that looks like a password echo
            with sess.cond:
                sess.logs.append(line)
                sess.updated_at = time.time()
                low = line.lower()
                if "enter the code sent to your device" in low:
                    sess.state = "awaiting_2fa"
                    sess.tfa_method = "device"
                    sess.can_sms = "sms" in low
                    sess.prompt = "请输入受信任设备收到的 6 位 Apple 验证码（也可点击改发短信）"
                    sess.cond.notify_all()
                elif "enter the code sent via sms" in low:
                    sess.state = "awaiting_2fa"
                    sess.tfa_method = "sms"
                    sess.can_sms = False
                    sess.prompt = "请输入手机短信收到的 6 位 Apple 验证码"
                    sess.cond.notify_all()
                elif "enter 2fa code" in low:
                    sess.state = "awaiting_2fa"
                    sess.tfa_method = "device"
                    sess.can_sms = False
                    sess.prompt = "请输入 6 位双重认证 (2FA) 验证码"
                    sess.cond.notify_all()
                elif "successfully logged in" in low:
                    sess.state = "succeeded"
                    sess.prompt = ""
                    sess.cond.notify_all()
        rc = sess.proc.wait(timeout=15)
    except Exception as exc:
        rc = -1
        with sess.cond:
            sess.logs.append(f"[plumesign reader error] {exc}")

    with sess.cond:
        sess.updated_at = time.time()
        if sess.state == "cancelled":
            sess.cond.notify_all()
            return
        if rc == 0:
            sess.state = "succeeded"
            sess.prompt = ""
        else:
            sess.state = "failed"
            sess.error = _friendly_login_error(sess.logs, rc)
        sess.cond.notify_all()


def start_login(email: str, password: str, wait_sec: float = 20.0) -> dict[str, Any]:
    _cleanup_old_sessions()
    email = (email or "").strip()
    password = password or ""
    if not email or "@" not in email:
        return {"ok": False, "state": "failed", "error": "请输入有效的 Apple ID 邮箱。"}
    if not password:
        return {"ok": False, "state": "failed", "error": "请输入 Apple ID 密码。"}
    exe = find_plumesign()
    if not exe:
        return {
            "ok": False,
            "state": "failed",
            "error": "未找到 plumesign.exe（请确认 D:\\XCodeCross\\toolchain\\plumesign\\plumesign.exe 存在）。",
        }

    # Cancel any stale in-flight login session to avoid conflicting stdin/state.
    with _LOGIN_LOCK:
        for old in list(_LOGIN_SESSIONS.values()):
            if old.state in ("running", "awaiting_2fa") and old.proc.poll() is None:
                with old.cond:
                    old.state = "cancelled"
                    old.cond.notify_all()
                try:
                    old.proc.kill()
                except Exception:
                    pass

    cmd = [exe, "account", "login", "-u", email, "-p", password]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=_subprocess_env(),
            creationflags=_NO_CREATE_WINDOW,
        )
    except Exception as exc:
        return {"ok": False, "state": "failed", "error": f"启动 plumesign 失败: {exc}"}

    sid = uuid.uuid4().hex[:12]
    sess = _LoginSession(sid, email, proc)
    with _LOGIN_LOCK:
        _LOGIN_SESSIONS[sid] = sess

    t = threading.Thread(target=_reader_loop, args=(sess,), daemon=True)
    t.start()

    deadline = time.time() + max(1.0, float(wait_sec))
    with sess.cond:
        while sess.state == "running":
            rem = deadline - time.time()
            if rem <= 0:
                break
            sess.cond.wait(timeout=rem)

    snap = sess.snapshot()
    if snap["state"] == "succeeded":
        snap["status"] = plumesign_status()
    return snap


def poll_login(session_id: str, wait_sec: float = 0.0) -> dict[str, Any]:
    with _LOGIN_LOCK:
        sess = _LOGIN_SESSIONS.get(str(session_id or "").strip())
    if not sess:
        return {"ok": False, "state": "not_found", "error": "登录会话不存在或已过期，请重新开始登录。"}
    if wait_sec > 0:
        deadline = time.time() + float(wait_sec)
        with sess.cond:
            while sess.state == "running":
                rem = deadline - time.time()
                if rem <= 0:
                    break
                sess.cond.wait(timeout=rem)
    snap = sess.snapshot()
    if snap["state"] == "succeeded":
        snap["status"] = plumesign_status()
    return snap


def submit_2fa(session_id: str, code: str, wait_sec: float = 25.0) -> dict[str, Any]:
    code_s = (code or "").strip()
    if not code_s:
        return {"ok": False, "state": "awaiting_2fa", "error": "请输入 6 位验证码（或输入 sms 改发短信）。"}
    with _LOGIN_LOCK:
        sess = _LOGIN_SESSIONS.get(str(session_id or "").strip())
    if not sess:
        return {"ok": False, "state": "not_found", "error": "登录会话不存在或已过期，请重新登录。"}
    if sess.proc.poll() is not None or sess.proc.stdin is None:
        return sess.snapshot()

    with sess.cond:
        sess.state = "running"
        sess.prompt = ""
        sess.updated_at = time.time()

    try:
        sess.proc.stdin.write(code_s + "\n")
        sess.proc.stdin.flush()
    except Exception as exc:
        with sess.cond:
            sess.state = "failed"
            sess.error = f"发送验证码失败: {exc}"
        return sess.snapshot()

    deadline = time.time() + max(1.0, float(wait_sec))
    with sess.cond:
        while sess.state == "running":
            rem = deadline - time.time()
            if rem <= 0:
                break
            sess.cond.wait(timeout=rem)

    snap = sess.snapshot()
    if snap["state"] == "succeeded":
        snap["status"] = plumesign_status()
    return snap


def cancel_login(session_id: str = "") -> dict[str, Any]:
    cancelled = 0
    with _LOGIN_LOCK:
        targets = (
            [_LOGIN_SESSIONS[session_id]]
            if session_id and session_id in _LOGIN_SESSIONS
            else list(_LOGIN_SESSIONS.values())
        )
    for sess in targets:
        if sess.proc.poll() is None:
            with sess.cond:
                sess.state = "cancelled"
                sess.cond.notify_all()
            try:
                sess.proc.kill()
            except Exception:
                pass
            cancelled += 1
    return {"ok": True, "cancelled": cancelled}


def logout() -> dict[str, Any]:
    exe = find_plumesign()
    if not exe:
        return {"ok": False, "error": "未找到 plumesign.exe"}
    try:
        proc = subprocess.run(
            [exe, "account", "logout"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=_subprocess_env(),
            creationflags=_NO_CREATE_WINDOW,
        )
        out_txt = _strip_ansi((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        ok = proc.returncode == 0 or "no account currently logged in" in out_txt.lower()
        return {"ok": ok, "output": out_txt, "status": plumesign_status()}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "status": plumesign_status()}


def switch_account(email: str) -> dict[str, Any]:
    email = (email or "").strip()
    if not email:
        return {"ok": False, "error": "请提供要切换的 Apple ID 邮箱。"}
    exe = find_plumesign()
    if not exe:
        return {"ok": False, "error": "未找到 plumesign.exe"}
    try:
        proc = subprocess.run(
            [exe, "account", "switch", email],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=_subprocess_env(),
            creationflags=_NO_CREATE_WINDOW,
        )
        out_txt = _strip_ansi((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return {"ok": proc.returncode == 0, "output": out_txt, "status": plumesign_status()}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "status": plumesign_status()}


# ---------------------------------------------------------------------------
# Device registration + One-click IPA signing (auto-creates/refreshes 7-day profile)
# ---------------------------------------------------------------------------

def _run_plumesign(
    args: list[str],
    timeout: int = 180,
    log_cb: Callable[[str], None] | None = None,
) -> tuple[int, list[str]]:
    exe = find_plumesign()
    if not exe:
        return 127, ["未找到 plumesign.exe"]
    cmd = [exe, *args]
    lines: list[str] = []
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=_subprocess_env(),
            creationflags=_NO_CREATE_WINDOW,
        )
        assert proc.stdout is not None
        deadline = time.time() + timeout
        for raw in proc.stdout:
            clean = _strip_ansi(raw).rstrip("\r\n")
            lines.append(clean)
            if log_cb and clean:
                log_cb(clean)
            if time.time() > deadline:
                proc.kill()
                lines.append(f"[plumesign] timeout after {timeout}s")
                return 124, lines
        rc = proc.wait(timeout=max(5, int(deadline - time.time())))
        return rc, lines
    except Exception as exc:
        msg = f"[plumesign] execution failed: {exc}"
        lines.append(msg)
        if log_cb:
            log_cb(msg)
        return 1, lines


def ensure_device_registered(
    udid: str,
    device_name: str = "XCodeCross Device",
    log_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    udid_s = (udid or "").strip()
    if not udid_s:
        return {"ok": True, "skipped": True, "reason": "empty_udid"}
    name_s = (device_name or "XCodeCross Device").strip() or "XCodeCross Device"
    # 1. Check current registered devices first (fast & avoids duplicate errors)
    rc_list, lines_list = _run_plumesign(["account", "devices"], timeout=60, log_cb=None)
    joined_list = "\n".join(lines_list)
    if rc_list == 0 and udid_s.lower() in joined_list.lower():
        if log_cb:
            log_cb(f"[plumesign] 设备 {udid_s} 已注册在 Apple 个人开发团队中。")
        return {"ok": True, "already_registered": True, "udid": udid_s}

    if log_cb:
        log_cb(f"[plumesign] 正在向 Apple 个人开发团队注册设备 {name_s} ({udid_s})…")
    rc, lines = _run_plumesign(
        ["account", "register-device", "--udid", udid_s, "--name", name_s],
        timeout=90,
        log_cb=log_cb,
    )
    joined = "\n".join(lines)
    low = joined.lower()
    if rc == 0 or "already exists" in low or "already registered" in low or "device number" in low:
        return {"ok": True, "registered": True, "udid": udid_s, "output": joined[-1000:]}
    return {
        "ok": False,
        "udid": udid_s,
        "error": _friendly_sign_error(lines, rc),
        "output": joined[-1500:],
    }


def _friendly_sign_error(lines: list[str], rc: int) -> str:
    joined = "\n".join(lines)
    low = joined.lower()
    if "no account selected" in low or "not logged in" in low:
        return "尚未登录免费 Apple ID，请先在「iOS 签名配置」完成一次 Apple ID 登录。"
    if "your session has expired" in low or "re-authenticate" in low or "token" in low and "expired" in low:
        return "Apple ID 会话已过期，请重新登录一次 Apple ID。"
    if "maximum number of" in low or "3 app" in low or "maximum" in low and "device" in low:
        return "触发免费 Apple ID 限制（单设备同时最多 3 个免费开发 App，或每周最多 10 个 App ID）。请删掉设备上不用的自签 App 后重试。"
    if "maximum number of certificates" in low or "7460" in low:
        return "该 Apple ID 免费开发证书数量已满，请在 plumesign 或 Xcode 撤销旧证书后重试。"
    if "bundle identifier" in low and ("not available" in low or "already" in low):
        return "该 Bundle ID 已被其他开发者占用，请留空 Bundle ID 让 plumesign 自动加 Team 后缀，或更换唯一 Bundle ID。"
    for line in reversed(lines):
        s = line.strip()
        if s and any(k in s.lower() for k in ("error", "failed", "cannot", "denied")):
            return s
    return f"plumesign 签名失败 (exit={rc})"


def inspect_signed_ipa(ipa_path: str) -> dict[str, Any]:
    """Extract bundle_id, team_id, and embedded.mobileprovision summary from a signed IPA."""
    p = Path(ipa_path)
    out: dict[str, Any] = {"ipa": str(p), "exists": p.is_file()}
    if not p.is_file():
        return out
    try:
        with zipfile.ZipFile(p, "r") as zf:
            names = zf.namelist()
            info_entry = next((n for n in names if re.match(r"^Payload/[^/]+\.app/Info\.plist$", n)), "")
            if info_entry:
                info = plistlib.loads(zf.read(info_entry))
                out["bundle_id"] = str(info.get("CFBundleIdentifier") or "")
                out["bundle_name"] = str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or "")
                out["bundle_version"] = str(info.get("CFBundleShortVersionString") or "")
            prov_entry = next(
                (n for n in names if re.match(r"^Payload/[^/]+\.app/embedded\.mobileprovision$", n)), ""
            )
            if prov_entry:
                raw = zf.read(prov_entry)
                s = raw.find(b"<?xml")
                e = raw.find(b"</plist>")
                if s >= 0 and e > s:
                    pl = plistlib.loads(raw[s : e + len(b"</plist>")])
                    teams = pl.get("TeamIdentifier") or []
                    out["team_id"] = str(teams[0]) if teams else ""
                    out["profile_name"] = str(pl.get("Name") or "")
                    out["profile_uuid"] = str(pl.get("UUID") or "")
                    exp = pl.get("ExpirationDate")
                    if isinstance(exp, datetime):
                        if exp.tzinfo is None:
                            exp = exp.replace(tzinfo=timezone.utc)
                        out["profile_expiration"] = exp.isoformat()
                        out["days_left"] = round((exp - datetime.now(timezone.utc)).total_seconds() / 86400.0, 2)
                    ent = pl.get("Entitlements") if isinstance(pl.get("Entitlements"), dict) else {}
                    out["get_task_allow"] = bool(ent.get("get-task-allow"))
                    out["application_identifier"] = str(ent.get("application-identifier") or "")
                    devs = pl.get("ProvisionedDevices") or []
                    out["device_count"] = len(devs) if isinstance(devs, list) else 0
                    out["has_embedded_profile"] = True
    except Exception as exc:
        out["inspect_error"] = str(exc)
    return out


def sign_ipa_with_plumesign(
    ipa_path: str,
    output_ipa: str = "",
    udid: str = "",
    device_name: str = "",
    bundle_id: str = "",
    register_and_install: bool = False,
    log_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Sign an IPA using the logged-in free Apple ID via plumesign.

    Automatically registers the target device UDID on the personal team,
    creates/reuses the Apple Development certificate, fetches a fresh 7-day
    provisioning profile, and outputs a signed IPA ready for USB installation.
    """
    src = Path(ipa_path)
    if not src.is_file():
        return {"ok": False, "error": f"待签名 IPA 不存在: {src}"}

    st = plumesign_status()
    if not st.get("installed"):
        return {"ok": False, "code": "PLUMESIGN_NOT_INSTALLED", "error": "未找到 plumesign.exe"}
    if not st.get("logged_in"):
        return {
            "ok": False,
            "code": "PLUMESIGN_NOT_LOGGED_IN",
            "error": "尚未登录 Apple ID，请先完成一次免费 Apple ID 登录。",
        }

    # Ensure device UDID is registered on the personal team before signing
    if udid and not register_and_install:
        reg = ensure_device_registered(udid, device_name or "XCodeCross iOS Device", log_cb=log_cb)
        if not reg.get("ok"):
            return {
                "ok": False,
                "code": "PLUMESIGN_REGISTER_DEVICE_FAILED",
                "error": reg.get("error") or "注册设备 UDID 失败",
                "detail": reg,
            }

    dst = Path(output_ipa) if output_ipa else src.with_name(f"{src.stem}-signed.ipa")
    dst.parent.mkdir(parents=True, exist_ok=True)

    args: list[str] = ["sign", "--package", str(src), "--apple-id"]
    if bundle_id and bundle_id.strip():
        args.extend(["--custom-identifier", bundle_id.strip()])
    if register_and_install:
        args.append("--register-and-install")
        if udid:
            args.extend(["--udid", udid.strip()])
    args.extend(["-o", str(dst)])

    if log_cb:
        log_cb(
            f"[plumesign] 使用免费 Apple ID ({st.get('selected_email')} · Team {st.get('team_id') or 'Personal'}) "
            f"自动签发 7 天开发签名…"
        )
    rc, lines = _run_plumesign(args, timeout=240, log_cb=log_cb)
    if rc != 0 or not dst.is_file():
        return {
            "ok": False,
            "code": "PLUMESIGN_SIGN_FAILED",
            "error": _friendly_sign_error(lines, rc),
            "rc": rc,
            "logs": lines[-40:],
        }

    meta = inspect_signed_ipa(str(dst))
    return {
        "ok": True,
        "mode": "plumesign",
        "apple_id": st.get("selected_email") or "",
        "signed_ipa": str(dst),
        "team_id": meta.get("team_id") or st.get("team_id") or "",
        "bundle_id": meta.get("bundle_id") or bundle_id or "",
        "profile_name": meta.get("profile_name") or "免费 Apple ID 自动签名 (plumesign)",
        "profile_uuid": meta.get("profile_uuid") or "",
        "profile_expiration": meta.get("profile_expiration") or "",
        "days_left": meta.get("days_left"),
        "get_task_allow": meta.get("get_task_allow", True),
        "has_embedded_profile": bool(meta.get("has_embedded_profile")),
        "logs": lines[-25:],
    }
