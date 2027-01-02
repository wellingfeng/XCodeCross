#!/usr/bin/env python3
"""Metal GPU Frame Capture backend bridge (/api/gpu/capture/*) for XCodeCross IDE.

Capture backend uses Xcode's native DYMTLGuestAppSession (GPUToolsCapture.framework)
through a resident per-simulator session host, so recorded traces contain zero
third-party in-process hooks and match Xcode's own GPU Frame Capture pipeline.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from sim_tunnel import is_protected_udid, ssh_exec

_IDE_DIR = Path(__file__).resolve().parent
XCROSS_ROOT = _IDE_DIR.parents[1]
LOCAL_DIR = XCROSS_ROOT / "tools" / "xcross-sim-agent" / "gpuhelper"
LOCAL_HOST_M = LOCAL_DIR / "xc_gpu_session_host.m"
LOCAL_RPC_PY = LOCAL_DIR / "native_host_rpc.py"
LOCAL_PY = LOCAL_DIR / "xc_gpu_capture.py"
LOCAL_CAPTURE_DIR = XCROSS_ROOT / "captures"

REMOTE_BASE = "/Users/fengwei/Library/XCrossSimAgent"
REMOTE_NATIVE_DIR = REMOTE_BASE + "/NativeHost"
REMOTE_HOST_M = REMOTE_NATIVE_DIR + "/xc_gpu_session_host.m"
REMOTE_RPC_PY = REMOTE_NATIVE_DIR + "/native_host_rpc.py"
REMOTE_HOST_APP = REMOTE_NATIVE_DIR + "/XCNativeHost.app"
REMOTE_HOST_BIN = REMOTE_HOST_APP + "/Contents/MacOS/XCNativeHost"
REMOTE_HOST_HASH = REMOTE_NATIVE_DIR + "/.src.sha256"
REMOTE_INSTANCES_DIR = REMOTE_NATIVE_DIR + "/instances"
REMOTE_PY = REMOTE_BASE + "/xc_gpu_capture.py"
REMOTE_CAP_DIR = REMOTE_BASE + "/Captures"
DEVELOPER_DIR = "/Applications/Xcode.app/Contents/Developer"
MIN_SETTLE_SECONDS = 25.0

REPLAY_HINT = (
    "所有 RDG 依赖图、RT 纹理预览与 TBDR 带宽洞察均在 Windows 本地 XCodeCross IDE 内直接完成。"
)
OTHER_LANE_UDIDS = {
    "A4C34B16-ACC7-4EB6-BC79-5F4D56899D2B",
    "CC15E30C-5406-462A-A379-3285F79869BF",
}
OTHER_LANE_PREFIXES = ("A25E5598",)

_deploy_lock = threading.Lock()
_deploy_cache: dict[str, Any] = {"ts": 0.0, "sha": ""}
_capture_lock = threading.Lock()
_launch_lock = threading.Lock()
_status_locks_guard = threading.Lock()
_status_locks: dict[str, threading.Lock] = {}
_status_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_STATUS_CACHE_TTL = 1.2
_apps_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_APPS_CACHE_TTL = 3.0


def _udid_status_lock(udid: str) -> threading.Lock:
    key = udid.strip().upper()
    with _status_locks_guard:
        lk = _status_locks.get(key)
        if lk is None:
            lk = threading.Lock()
            _status_locks[key] = lk
        return lk


def _invalidate_status_cache(udid: str) -> None:
    u = udid.strip().upper()
    with _status_locks_guard:
        for k in [k for k in _status_cache if k[0] == u]:
            _status_cache.pop(k, None)
        _apps_cache.pop(u, None)


def _shq(s: Any) -> str:
    return shlex.quote(str(s))


def _ssh(remote_cmd: str, timeout: float = 40, stdin_data: bytes | None = None):
    try:
        return ssh_exec(remote_cmd, timeout=timeout, stdin_data=stdin_data), None
    except subprocess.TimeoutExpired:
        return None, f"SSH 到 Mac 执行超时（>{int(timeout)}s）：可能是局域网链路抖动或 ARP 冲突，请稍后重试"
    except Exception as exc:
        return None, f"SSH 调用失败：{exc}"


def _ssh_text(remote_cmd: str, timeout: float = 30) -> tuple[str | None, str | None, int]:
    cp, err = _ssh(remote_cmd, timeout=timeout)
    if err or cp is None:
        return None, err or "SSH 无返回", -1
    out = (cp.stdout or b"").decode("utf-8", "replace")
    serr = (cp.stderr or b"").decode("utf-8", "replace")
    return out, (serr.strip() or None), cp.returncode


def _source_hash() -> str:
    h = hashlib.sha256()
    for p in (LOCAL_HOST_M, LOCAL_RPC_PY, LOCAL_PY):
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


_PLIST_TEXT = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleIdentifier</key><string>com.xcross.nativecapturehost</string>
    <key>CFBundleName</key><string>XCNativeHost</string>
    <key>CFBundleExecutable</key><string>XCNativeHost</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleVersion</key><string>2</string>
    <key>CFBundleShortVersionString</key><string>1.1</string>
    <key>LSMinimumSystemVersion</key><string>14.0</string>
    <key>LSUIElement</key><true/>
</dict>
</plist>
"""


def _build_host_cmd() -> str:
    a = shlex.quote(REMOTE_HOST_APP)
    m_src = shlex.quote(REMOTE_HOST_M)
    bin_dst = shlex.quote(REMOTE_HOST_BIN)
    bin_tmp = shlex.quote(REMOTE_HOST_BIN + ".new")
    plist_b64 = base64.b64encode(_PLIST_TEXT.encode("utf-8")).decode("ascii")
    plist_cmd = (
        f"/usr/bin/python3 -c \"import base64;open('{REMOTE_HOST_APP}/Contents/Info.plist','wb')"
        f".write(base64.b64decode('{plist_b64}'))\""
    )
    xp = "/Applications/Xcode.app/Contents/PlugIns/GPUDebugger.ideplugin/Contents/Frameworks/GPUToolsTransportAgents.framework/Versions/A/XPCServices"
    return (
        "export PATH=/usr/bin:/bin:/usr/sbin:/sbin; "
        f"mkdir -p {a}/Contents/MacOS {a}/Contents/XPCServices && "
        'SDK=$(xcrun --sdk macosx --show-sdk-path) && '
        'xcrun -sdk macosx clang -fobjc-arc -O2 -Wall -Wno-unused-variable -Wno-unused-function '
        '-framework Foundation -framework CoreFoundation -isysroot "$SDK" '
        "-Wl,-rpath,/Applications/Xcode.app/Contents/SharedFrameworks "
        "-Wl,-rpath,/Applications/Xcode.app/Contents/PlugIns/GPUDebugger.ideplugin/Contents/Frameworks "
        "-Wl,-rpath,/Library/Developer/PrivateFrameworks "
        f"{m_src} -o {bin_tmp} && "
        f"mv -f {bin_tmp} {bin_dst} && "
        f'(test -d {a}/Contents/XPCServices/GPUToolsCompatService.xpc || ditto "{xp}/GPUToolsCompatService.xpc" {a}/Contents/XPCServices/GPUToolsCompatService.xpc) && '
        f'(test -d {a}/Contents/XPCServices/GPUToolsAgentService.xpc || ditto "{xp}/GPUToolsAgentService.xpc" {a}/Contents/XPCServices/GPUToolsAgentService.xpc) && '
        f"{plist_cmd} && "
        f"/usr/bin/python3 -m py_compile {_shq(REMOTE_RPC_PY)} {_shq(REMOTE_PY)} && echo BUILD_OK"
    )


def ensure_deployed(force: bool = False) -> dict[str, Any]:
    try:
        sha = _source_hash()
    except Exception as exc:
        return {"ok": False, "error": f"读取本地抓帧源码失败：{exc}"}

    now = time.time()
    with _deploy_lock:
        if not force and _deploy_cache.get("sha") == sha and now - _deploy_cache.get("ts", 0.0) < 60.0:
            return {"ok": True, "cached": True}

        check_cmd = (
            f"cat {_shq(REMOTE_HOST_HASH)} 2>/dev/null; echo; "
            f"test -x {_shq(REMOTE_HOST_BIN)} && test -f {_shq(REMOTE_RPC_PY)} "
            f"&& test -f {_shq(REMOTE_PY)} && test -d {_shq(REMOTE_HOST_APP + '/Contents/XPCServices/GPUToolsAgentService.xpc')} "
            "&& echo FILES_OK"
        )
        cp, err = _ssh(check_cmd, timeout=20)
        if err:
            return {"ok": False, "error": err}
        out = (cp.stdout or b"").decode("utf-8", "replace")
        if not force and sha in out and "FILES_OK" in out:
            _deploy_cache.update({"ts": time.time(), "sha": sha})
            return {"ok": True, "remoteChecked": True}

        cp, err = _ssh(
            f"mkdir -p {_shq(REMOTE_NATIVE_DIR)} {_shq(REMOTE_INSTANCES_DIR)} {_shq(REMOTE_CAP_DIR + '/zips')}",
            timeout=20,
        )
        if err or cp.returncode != 0:
            return {"ok": False, "error": err or (cp.stderr or b"").decode("utf-8", "replace")}

        for local_p, remote_p in (
            (LOCAL_HOST_M, REMOTE_HOST_M),
            (LOCAL_RPC_PY, REMOTE_RPC_PY),
            (LOCAL_PY, REMOTE_PY),
        ):
            cp, err = _ssh(f"cat > {_shq(remote_p)}", timeout=45, stdin_data=local_p.read_bytes())
            if err or cp.returncode != 0:
                msg = (cp.stderr or b"").decode("utf-8", "replace") if cp else ""
                return {"ok": False, "error": err or f"上传 {remote_p} 失败：{msg}"}

        cp, err = _ssh(_build_host_cmd(), timeout=120)
        out = (cp.stdout or b"").decode("utf-8", "replace") if cp else ""
        serr = (cp.stderr or b"").decode("utf-8", "replace") if cp else ""
        if err or cp.returncode != 0 or "BUILD_OK" not in out:
            return {"ok": False, "error": err or f"Mac 端编译原生抓帧宿主失败：{(out + serr)[-1500:]}"}

        cp, err = _ssh(f"cat > {_shq(REMOTE_HOST_HASH)}", timeout=20, stdin_data=(sha + "\n").encode("ascii"))
        if err or cp.returncode != 0:
            return {"ok": False, "error": err or "写入源码校验哈希失败"}

        _deploy_cache.update({"ts": time.time(), "sha": sha})
        return {"ok": True, "deployed": True}


def _parse_last_json(text: str) -> dict[str, Any] | None:
    for ln in reversed(text.splitlines()):
        s = ln.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                continue
    return None


def _remote_py(args: list[str], timeout: float = 60.0) -> dict[str, Any]:
    dep = ensure_deployed()
    if not dep.get("ok"):
        return dep
    cmd = (
        f"export DEVELOPER_DIR={DEVELOPER_DIR}; "
        f"/usr/bin/python3 {_shq(REMOTE_PY)} "
        + " ".join(_shq(a) for a in args)
    )
    cp, err = _ssh(cmd, timeout=timeout)
    if err:
        return {"ok": False, "code": "ssh_timeout", "error": err}
    out = (cp.stdout or b"").decode("utf-8", "replace")
    serr = (cp.stderr or b"").decode("utf-8", "replace")
    obj = _parse_last_json(out)
    if obj is not None:
        return obj
    tail = (serr.strip() or out.strip() or f"exit={cp.returncode}")[-1000:]
    return {"ok": False, "code": "bad_output", "error": f"抓帧辅助脚本未返回有效结果：{tail}"}


def _valid_udid(udid: str) -> bool:
    return bool(re.fullmatch(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}", udid or ""))


def _lifecycle_guard(udid: str) -> tuple[int, dict[str, Any]] | None:
    u = (udid or "").strip().upper()
    if is_protected_udid(u):
        return 403, {"ok": False, "error": "protected_udid", "message": "受保护模拟器禁止执行抓帧启动/终止操作"}
    if u in OTHER_LANE_UDIDS or any(u.startswith(p) for p in OTHER_LANE_PREFIXES):
        return 409, {"ok": False, "error": "busy_lane_udid", "message": "该模拟器属于其它并行测试通道，已拒绝重启/终止其 App"}
    return None


def _valid_trace_arg(path: str) -> bool:
    if not path or ".." in path:
        return False
    try:
        lp = Path(path).resolve()
        if lp.suffix.lower() in (".gputrace", ".zip") or lp.name.lower().endswith(".gputrace"):
            if lp.exists():
                return True
            for root in (LOCAL_CAPTURE_DIR.resolve(), XCROSS_ROOT.resolve()):
                if lp == root or root in lp.parents:
                    return True
    except Exception:
        pass
    return False


def _inst_dir(udid: str) -> str:
    return REMOTE_INSTANCES_DIR + "/" + udid.strip().upper()


def _inst_status_path(udid: str) -> str:
    return _inst_dir(udid) + "/status.json"


def _inst_job_path(udid: str) -> str:
    return _inst_dir(udid) + "/job.json"


def _read_host_status(udid: str, timeout: float = 12.0) -> dict[str, Any] | None:
    out, _err, rc = _ssh_text(f"cat {_shq(_inst_status_path(udid))} 2>/dev/null", timeout=timeout)
    if rc != 0 or not out:
        return None
    try:
        obj = json.loads(out)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _native_rpc(udid: str, obj: dict[str, Any], timeout: float = 30.0, host_status: dict[str, Any] | None = None) -> dict[str, Any] | None:
    st = host_status if host_status is not None else _read_host_status(udid)
    if not st:
        return None
    port = int(st.get("port") or 0)
    if port <= 0 or port > 65535:
        return None
    payload = base64.b64encode(json.dumps(obj).encode("utf-8")).decode("ascii")
    cmd = f"/usr/bin/python3 {_shq(REMOTE_RPC_PY)} {port} {payload} {float(timeout):.1f}"
    cp, err = _ssh(cmd, timeout=timeout + 15.0)
    if err or cp is None or cp.returncode != 0:
        return None
    out = (cp.stdout or b"").decode("utf-8", "replace")
    return _parse_last_json(out)


def _stop_host_process(udid: str, wait_sec: float = 2.5) -> None:
    """Stop only the host process whose command line matches this UDID's exact instance job file."""
    job_path = _inst_job_path(udid)
    st_path = _inst_status_path(udid)
    py = (
        "import subprocess, time, os, signal, json\n"
        f"job = {job_path!r}\n"
        f"stp = {st_path!r}\n"
        "pid = 0\n"
        "try:\n"
        "    pid = int(json.load(open(stp)).get('hostPid') or 0)\n"
        "except Exception:\n"
        "    pid = 0\n"
        "def alive(p):\n"
        "    try:\n"
        "        os.kill(p, 0)\n"
        "    except Exception:\n"
        "        return False\n"
        "    r = subprocess.run(['/bin/ps', '-o', 'args=', '-p', str(p)], capture_output=True, text=True)\n"
        "    a = (r.stdout or '').strip()\n"
        "    return ('XCNativeHost.app/Contents/MacOS/XCNativeHost' in a) and (job in a)\n"
        "if pid > 1 and alive(pid):\n"
        "    try: os.kill(pid, signal.SIGTERM)\n"
        "    except Exception: pass\n"
        f"    end = time.time() + {float(wait_sec):.1f}\n"
        "    while time.time() < end and alive(pid):\n"
        "        time.sleep(0.15)\n"
        "    if alive(pid):\n"
        "        try: os.kill(pid, signal.SIGKILL)\n"
        "        except Exception: pass\n"
        "        time.sleep(0.2)\n"
        "try: os.remove(stp)\n"
        "except Exception: pass\n"
        "print('STOP_DONE')\n"
    )
    b64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
    _ssh(f"/usr/bin/python3 -c \"import base64;exec(base64.b64decode('{b64}').decode())\"", timeout=15.0)


def _ensure_sim_booted(udid: str) -> str | None:
    env = f"DEVELOPER_DIR={DEVELOPER_DIR} "
    out, _err, rc = _ssh_text(f"{env}xcrun simctl list devices -j", timeout=20)
    if rc != 0 or not out:
        return "无法查询模拟器状态"
    try:
        devs = json.loads(out).get("devices") or {}
    except Exception:
        return "模拟器列表解析失败"
    state = None
    for _rt, arr in devs.items():
        for d in arr:
            if str(d.get("udid", "")).upper() == udid.upper():
                state = str(d.get("state") or "")
                break
    if state is None:
        return f"未找到模拟器 {udid}"
    if state == "Booted":
        return None
    _ssh_text(f"{env}xcrun simctl boot {udid}", timeout=30)
    deadline = time.time() + 40.0
    while time.time() < deadline:
        time.sleep(1.5)
        out, _err, rc = _ssh_text(f"{env}xcrun simctl list devices -j", timeout=15)
        if rc == 0 and out:
            try:
                for _rt, arr in json.loads(out).get("devices", {}).items():
                    for d in arr:
                        if str(d.get("udid", "")).upper() == udid.upper() and d.get("state") == "Booted":
                            time.sleep(3.0)
                            return None
            except Exception:
                pass
    return f"模拟器 {udid} 启动超时"


def _has_unresolved_var(bundle: str) -> bool:
    s = (bundle or "").strip()
    return (not s) or ("$(" in s) or ("${" in s) or (" " in s)


def _strip_xcode_vars(bundle: str) -> str:
    s = re.sub(r"\$\([^)]*\)", "", bundle or "")
    s = re.sub(r"\$\{[^}]*\}", "", s)
    return s.strip()


def _fetch_installed_user_apps(udid: str, force: bool = False) -> list[dict[str, Any]]:
    u = udid.strip().upper()
    if not force:
        with _status_locks_guard:
            hit = _apps_cache.get(u)
            if hit and (time.time() - hit[0]) < _APPS_CACHE_TTL:
                return [dict(x) for x in hit[1]]
    py = (
        "import json, os, plistlib, subprocess\n"
        f"udid = {u!r}\n"
        f"env = dict(os.environ, DEVELOPER_DIR={DEVELOPER_DIR!r})\n"
        "r = subprocess.run(['/usr/bin/xcrun', 'simctl', 'listapps', udid], capture_output=True, env=env, timeout=12)\n"
        "if r.returncode != 0 or not r.stdout:\n"
        "    print(json.dumps({'ok': False, 'apps': []}))\n"
        "    raise SystemExit(0)\n"
        "p = subprocess.run(['/usr/bin/plutil', '-convert', 'xml1', '-o', '-', '-'], input=r.stdout, capture_output=True, timeout=8)\n"
        "if p.returncode != 0 or not p.stdout:\n"
        "    print(json.dumps({'ok': False, 'apps': []}))\n"
        "    raise SystemExit(0)\n"
        "data = plistlib.loads(p.stdout)\n"
        "running_pids = {}\n"
        "try:\n"
        "    rl = subprocess.run(['/usr/bin/xcrun', 'simctl', 'spawn', udid, 'launchctl', 'list'], capture_output=True, text=True, env=env, timeout=6)\n"
        "    if rl.returncode == 0:\n"
        "        for ln in rl.stdout.splitlines():\n"
        "            parts = ln.strip().split('\\t')\n"
        "            if len(parts) >= 3 and parts[0].strip().isdigit():\n"
        "                lbl = parts[-1]\n"
        "                running_pids[lbl] = int(parts[0].strip())\n"
        "except Exception:\n"
        "    pass\n"
        "apps = []\n"
        "for bid, info in (data or {}).items():\n"
        "    if not isinstance(info, dict):\n"
        "        continue\n"
        "    app_type = str(info.get('ApplicationType') or '')\n"
        "    if app_type and app_type != 'User':\n"
        "        continue\n"
        "    if not app_type and str(bid).startswith('com.apple.'):\n"
        "        continue\n"
        "    pid = 0\n"
        "    for lbl, lp in running_pids.items():\n"
        "        if str(bid) in lbl:\n"
        "            pid = lp\n"
        "            break\n"
        "    apps.append({\n"
        "        'bundleId': str(bid),\n"
        "        'name': str(info.get('CFBundleDisplayName') or info.get('CFBundleName') or info.get('CFBundleExecutable') or bid),\n"
        "        'executable': str(info.get('CFBundleExecutable') or ''),\n"
        "        'path': str(info.get('Path') or ''),\n"
        "        'running': pid > 0,\n"
        "        'pid': pid,\n"
        "    })\n"
        "apps.sort(key=lambda x: (0 if x['running'] else 1, x['bundleId'].lower()))\n"
        "print(json.dumps({'ok': True, 'apps': apps}, ensure_ascii=False))\n"
    )
    b64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
    out, _err, rc = _ssh_text(
        f"/usr/bin/python3 -c \"import base64;exec(base64.b64decode('{b64}').decode())\"",
        timeout=20.0,
    )
    if rc != 0 or not out:
        return []
    obj = _parse_last_json(out)
    apps = obj.get("apps") if isinstance(obj, dict) and isinstance(obj.get("apps"), list) else []
    with _status_locks_guard:
        _apps_cache[u] = (time.time(), [dict(x) for x in apps])
    return apps


def list_installed_apps(udid: str) -> dict[str, Any]:
    if not _valid_udid(udid):
        return {"ok": False, "error": "无效的模拟器 udid"}
    u = udid.strip().upper()
    apps = _fetch_installed_user_apps(u)
    st = _read_host_status(u)
    active_cap_bundle = str(st.get("bundle") or "") if (st and st.get("ready")) else ""
    if active_cap_bundle:
        for a in apps:
            if a.get("bundleId") == active_cap_bundle:
                a["activeCaptureSession"] = True
        apps.sort(key=lambda x: (0 if x.get("activeCaptureSession") else (1 if x.get("running") else 2), x["bundleId"].lower()))
    running = active_cap_bundle or next((a["bundleId"] for a in apps if a.get("running")), "")
    return {
        "ok": True,
        "udid": u,
        "apps": apps,
        "runningBundleId": running,
        "activeCaptureBundle": active_cap_bundle,
    }


def _resolve_bundle_id(udid: str, bundle: str, allow_running_fallback: bool = True) -> str:
    raw = (bundle or "").strip()
    unresolved = _has_unresolved_var(raw)
    cleaned = _strip_xcode_vars(raw)
    apps = _fetch_installed_user_apps(udid)
    if not apps:
        return cleaned or raw

    by_lower = {str(a.get("bundleId") or "").lower(): str(a.get("bundleId") or "") for a in apps}
    if raw and not unresolved and raw.lower() in by_lower:
        return by_lower[raw.lower()]
    if cleaned and cleaned.lower() in by_lower:
        return by_lower[cleaned.lower()]

    # Match by trailing bundle token / executable / display name (e.g. DeferredLighting -> com.xcross.deferredlighting)
    if cleaned:
        token = re.sub(r"[^a-z0-9]", "", cleaned.split(".")[-1].lower())
        if token:
            candidates = []
            for a in apps:
                bid = str(a.get("bundleId") or "")
                suffix = re.sub(r"[^a-z0-9]", "", bid.split(".")[-1].lower())
                name_tok = re.sub(r"[^a-z0-9]", "", str(a.get("name") or "").lower())
                exe_tok = re.sub(r"[^a-z0-9]", "", str(a.get("executable") or "").lower())
                if token in (suffix, name_tok, exe_tok) or (len(token) >= 5 and (token in suffix or suffix in token)):
                    candidates.append(a)
            if candidates:
                candidates.sort(key=lambda x: (0 if x.get("running") else 1, len(str(x.get("bundleId") or ""))))
                return str(candidates[0]["bundleId"])

    if allow_running_fallback and unresolved:
        running = [a for a in apps if a.get("running")]
        if running:
            return str(running[0]["bundleId"])
        if len(apps) == 1:
            return str(apps[0]["bundleId"])

    return cleaned or raw


def status(udid: str, bundle: str) -> dict[str, Any]:
    if not _valid_udid(udid):
        return {"ok": False, "error": "无效的模拟器 udid"}
    u = udid.strip().upper()
    orig_b = (bundle or "").strip()
    b = _resolve_bundle_id(u, orig_b, allow_running_fallback=True)
    cache_key = (u, b)
    with _udid_status_lock(u):
        cached = _status_cache.get(cache_key)
        if cached and (time.time() - cached[0]) < _STATUS_CACHE_TTL:
            out = dict(cached[1])
            if orig_b and b and b != orig_b:
                out["resolvedFrom"] = orig_b
            return out
        st = _read_host_status(u)
        if st and int(st.get("port") or 0) > 0:
            r = _native_rpc(u, {"cmd": "status"}, timeout=8.0, host_status=st)
            if r and r.get("ok"):
                r["backend"] = "native-dy-session"
                active_b = str(st.get("bundle") or "")
                r["bundle"] = b or active_b
                if b and active_b and b != active_b:
                    r["injected"] = False
                    r["activeBundle"] = active_b
                if orig_b and b and b != orig_b:
                    r["resolvedFrom"] = orig_b
                _status_cache[cache_key] = (time.time(), dict(r))
                return r
        args = ["status", "--udid", u]
        if b:
            args += ["--bundle", b]
        res = _remote_py(args, timeout=25)
        if isinstance(res, dict):
            res.setdefault("backend", "native-dy-session")
            if b:
                res["bundle"] = b
            if orig_b and b and b != orig_b:
                res["resolvedFrom"] = orig_b
            if res.get("ok"):
                _status_cache[cache_key] = (time.time(), dict(res))
        return res


def launch(udid: str, bundle: str, terminate: bool = True) -> dict[str, Any]:
    guard = _lifecycle_guard(udid)
    if guard:
        return guard[1]
    udid = udid.strip().upper()
    orig_bundle = (bundle or "").strip()
    if not _valid_udid(udid) or not orig_bundle:
        return {"ok": False, "error": "需要有效的 udid 和 bundleId"}

    if not _launch_lock.acquire(blocking=False):
        return {"ok": False, "code": "busy", "error": "另一个模拟器的抓帧会话正在启动，请稍候"}
    _invalidate_status_cache(udid)
    try:
        dep = ensure_deployed()
        if not dep.get("ok"):
            return dep

        boot_err = _ensure_sim_booted(udid)
        if boot_err:
            return {"ok": False, "error": boot_err}

        bundle = _resolve_bundle_id(udid, orig_bundle, allow_running_fallback=True)
        env = f"DEVELOPER_DIR={DEVELOPER_DIR} "
        out, serr, rc = _ssh_text(f"{env}xcrun simctl get_app_container {udid} {_shq(bundle)}", timeout=20)
        app_path = (out or "").strip().splitlines()[-1].strip() if out and out.strip() else ""
        if rc != 0 or not app_path.endswith(".app"):
            apps = _fetch_installed_user_apps(udid, force=True)
            avail = ", ".join(a["bundleId"] for a in apps[:6])
            hint = f"；该模拟器已安装的用户 App：{avail}" if avail else ""
            return {"ok": False, "error": f"在模拟器 {udid} 上找不到 {bundle}（请先安装该 App{hint}）：{(serr or out or '')[-300:]}"}

        _stop_host_process(udid)

        inst_dir = _inst_dir(udid)
        job = {
            "udid": udid,
            "bundle": bundle,
            "appPath": app_path,
            "port": 0,
            "minSettleSeconds": MIN_SETTLE_SECONDS,
            "settleMaxSeconds": 70.0,
            "terminateFirst": bool(terminate),
            "outDir": REMOTE_CAP_DIR,
            "statusPath": inst_dir + "/status.json",
            "logPath": inst_dir + "/host.log",
        }
        job_bytes = (json.dumps(job, ensure_ascii=False) + "\n").encode("utf-8")
        cp, err = _ssh(
            f"mkdir -p {_shq(inst_dir)} && rm -f {_shq(inst_dir + '/status.json')} && cat > {_shq(inst_dir + '/job.json')}",
            timeout=15,
            stdin_data=job_bytes,
        )
        if err or cp.returncode != 0:
            serr_w = (cp.stderr or b"").decode("utf-8", "replace") if cp else ""
            return {"ok": False, "error": err or f"写入宿主任务配置失败：{serr_w[-300:]}"}

        cp, err = _ssh(
            f"/usr/bin/open -g -n {_shq(REMOTE_HOST_APP)} --args {_shq(inst_dir + '/job.json')}",
            timeout=20,
        )
        if err or cp.returncode != 0:
            serr = (cp.stderr or b"").decode("utf-8", "replace") if cp else ""
            return {"ok": False, "error": err or f"启动原生抓帧宿主失败：{serr[-400:]}"}

        deadline = time.time() + 78.0
        last_phase = "starting"
        last_err = ""
        while time.time() < deadline:
            time.sleep(1.0)
            st = _read_host_status(udid, timeout=8.0)
            if st:
                last_phase = str(st.get("phase") or "")
                last_err = str(st.get("error") or "")
                if st.get("ready"):
                    r = _native_rpc(udid, {"cmd": "status"}, timeout=8.0, host_status=st) or {}
                    gpid = int(st.get("guestPid") or r.get("guestPid") or 0)
                    return {
                        "ok": True,
                        "pid": gpid,
                        "guestPid": gpid,
                        "hostPid": int(st.get("hostPid") or 0),
                        "injected": bool(r.get("injected", True)),
                        "bundle": bundle,
                        "resolvedFrom": orig_bundle if orig_bundle != bundle else "",
                        "udid": udid,
                        "backend": "native-dy-session",
                    }
                if last_phase in ("failed", "settle_timeout"):
                    log_tail = ""
                    lt, _e, _rc = _ssh_text(f"tail -c 1200 {_shq(inst_dir + '/host.log')} 2>/dev/null", timeout=8)
                    log_tail = (lt or "")[-800:]
                    return {"ok": False, "error": f"原生抓帧会话启动失败（{last_phase}）：{last_err or '未知错误'} {log_tail}"}
        return {
            "ok": False,
            "code": "launch_timeout",
            "error": f"原生抓帧会话启动超时（最后阶段：{last_phase} {last_err}）。请先确认调试器未停在断点后再重试。",
        }
    finally:
        _invalidate_status_cache(udid)
        _launch_lock.release()


def capture(udid: str, bundle: str, scope: str, count: int, seconds: float) -> dict[str, Any]:
    guard = _lifecycle_guard(udid)
    if guard and guard[0] == 403:
        return guard[1]
    if scope not in ("frame", "time"):
        return {"ok": False, "code": "bad_scope", "error": "scope 必须是 frame 或 time"}
    count = max(1, min(64, int(count or 1)))
    seconds = max(0.2, min(30.0, float(seconds or 1.0)))
    if not _capture_lock.acquire(blocking=False):
        return {"ok": False, "code": "busy", "error": "已有一个抓帧请求正在进行，请稍候"}
    try:
        udid = udid.strip().upper()
        st = _read_host_status(udid)
        if not st or not st.get("ready") or int(st.get("port") or 0) <= 0:
            return {"ok": False, "code": "not_injected", "error": "原生抓帧会话尚未就绪，请先点击「以抓帧模式启动 App」"}
        active_b = str(st.get("bundle") or "")
        resolved_b = _resolve_bundle_id(udid, bundle, allow_running_fallback=False) if bundle else active_b
        if resolved_b and active_b and resolved_b != active_b:
            return {"ok": False, "code": "bundle_mismatch", "error": f"当前抓帧会话绑定的是 {active_b}，与面板填写的 {resolved_b} 不一致，请重新以抓帧模式启动。"}

        req = {"cmd": "capture", "scope": scope, "count": count, "seconds": seconds}
        r = _native_rpc(udid, req, timeout=108.0, host_status=st)
        if not r:
            return {"ok": False, "code": "rpc_failed", "error": "抓帧宿主无响应（可能链路超时或 App 主线程被断点暂停）"}
        if r.get("ok") and r.get("path"):
            r["name"] = Path(str(r["path"])).name
        return r
    finally:
        _invalidate_status_cache(udid)
        _capture_lock.release()


def _dir_size_bytes(p: Path) -> int:
    if p.is_file():
        try:
            return int(p.stat().st_size)
        except OSError:
            return 0
    total = 0
    try:
        for child in p.rglob("*"):
            if child.is_file():
                try:
                    total += int(child.stat().st_size)
                except OSError:
                    pass
    except OSError:
        pass
    return total


def list_captures() -> dict[str, Any]:
    """List local Windows .gputrace bundles and .zip archives under D:\\XCodeCross\\captures\\."""
    LOCAL_CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    seen_stems: set[str] = set()
    entries: list[Path] = []
    try:
        entries = list(LOCAL_CAPTURE_DIR.iterdir())
    except OSError:
        entries = []
    # Prefer unpacked .gputrace directories over .zip when both share the same stem
    entries.sort(key=lambda x: (0 if x.is_dir() else 1, -x.stat().st_mtime if x.exists() else 0))
    for p in entries:
        low = p.name.lower()
        is_trace_dir = p.is_dir() and low.endswith(".gputrace")
        is_trace_zip = p.is_file() and (low.endswith(".gputrace.zip") or low.endswith(".zip"))
        if not (is_trace_dir or is_trace_zip):
            continue
        stem = p.name
        if low.endswith(".gputrace.zip"):
            stem = p.name[:-len(".gputrace.zip")]
        elif low.endswith(".gputrace"):
            stem = p.name[:-len(".gputrace")]
        elif low.endswith(".zip"):
            stem = p.name[:-len(".zip")]
        stem_key = stem.lower()
        if stem_key in seen_stems:
            continue
        seen_stems.add(stem_key)
        try:
            st = p.stat()
            mtime = float(st.st_mtime)
        except OSError:
            mtime = 0.0
        items.append({
            "name": p.name,
            "path": str(p.resolve()),
            "bytes": _dir_size_bytes(p),
            "mtime": mtime,
            "scope": "frame",
            "count": 1,
            "local": True,
        })
    items.sort(key=lambda x: float(x.get("mtime") or 0.0), reverse=True)
    return {"ok": True, "items": items, "captureDir": str(LOCAL_CAPTURE_DIR.resolve())}


def ensure_local_trace(path: str) -> tuple[bool, str, str]:
    """Resolve a local Windows .gputrace bundle or .zip archive without remote Mac access."""
    if not path:
        return False, "", "缺少 .gputrace 路径"
    p_obj = Path(path)
    if p_obj.exists():
        return True, str(p_obj.resolve()), ""
    leaf = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    stem = leaf[:-len(".gputrace")] if leaf.lower().endswith(".gputrace") else leaf
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem)
    LOCAL_CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
    for cand in (
        LOCAL_CAPTURE_DIR / leaf,
        LOCAL_CAPTURE_DIR / f"{safe_stem}.gputrace",
        LOCAL_CAPTURE_DIR / f"{safe_stem}.zip",
        LOCAL_CAPTURE_DIR / f"{stem}.zip",
    ):
        if cand.exists() and (cand.is_dir() or cand.stat().st_size > 1024):
            return True, str(cand.resolve()), ""
    return False, "", f"本地未找到 .gputrace 文件：{path}（请放置到 {LOCAL_CAPTURE_DIR} 或直接选择本地路径）"


def _bring_windows_ide_to_front() -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        host_json = XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_state" / "host.json"
        if host_json.is_file():
            try:
                info = json.loads(host_json.read_text(encoding="utf-8"))
                hwnd = int(info.get("hwnd") or 0)
                if hwnd and user32.IsWindow(ctypes.c_void_p(hwnd)):
                    if user32.IsIconic(ctypes.c_void_p(hwnd)):
                        user32.ShowWindow(ctypes.c_void_p(hwnd), 9)  # SW_RESTORE
                    user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
                    return True
            except Exception:
                pass
        found: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value or ""
            if "XCodeCross IDE" in title and "Simulator" not in title:
                found.append(int(hwnd))
                return False
            return True

        user32.EnumWindows(_cb, 0)
        if not found:
            return False
        hwnd = found[0]
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


_RDG_WIN_LOCK = threading.Lock()
_RDG_WINDOWS: dict[str, dict[str, Any]] = {}
_RDG_WIN_SEQ = 0


def _rdg_win_dir() -> Path:
    d = XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_state" / "rdg_windows"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _hwnd_alive(hwnd: Any) -> bool:
    if os.name != "nt":
        return False
    try:
        h = int(hwnd or 0)
        if h <= 0:
            return False
        import ctypes
        user32 = ctypes.windll.user32
        user32.IsWindow.argtypes = [ctypes.c_void_p]
        return bool(user32.IsWindow(ctypes.c_void_p(h)))
    except Exception:
        return False


def _focus_hwnd(hwnd: int) -> bool:
    if os.name != "nt" or hwnd <= 0:
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        user32.IsWindow.argtypes = [ctypes.c_void_p]
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        if not user32.IsWindow(ctypes.c_void_p(hwnd)):
            return False
        if user32.IsIconic(ctypes.c_void_p(hwnd)):
            user32.ShowWindow(ctypes.c_void_p(hwnd), 9)  # SW_RESTORE
        user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
        return True
    except Exception:
        return False


def _close_hwnd(hwnd: int) -> bool:
    if os.name != "nt" or hwnd <= 0:
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
        WM_CLOSE = 0x0010
        return bool(user32.PostMessageW(ctypes.c_void_p(hwnd), WM_CLOSE, None, None))
    except Exception:
        return False


def _work_area() -> tuple[int, int, int, int]:
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            rect = wintypes.RECT()
            SPI_GETWORKAREA = 0x0030
            if ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
                return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        except Exception:
            pass
    return (0, 0, 1920, 1040)


def _prune_rdg_windows_locked() -> None:
    dead: list[str] = []
    for wid, rec in list(_RDG_WINDOWS.items()):
        hwnd = int(rec.get("hwnd") or 0)
        proc = rec.get("proc")
        if hwnd > 0:
            if not _hwnd_alive(hwnd):
                dead.append(wid)
        elif proc is not None and proc.poll() is not None:
            dead.append(wid)
    for wid in dead:
        rec = _RDG_WINDOWS.pop(wid, None)
        if rec and rec.get("stateFile"):
            try:
                Path(rec["stateFile"]).unlink(missing_ok=True)
            except Exception:
                pass


_RUNTIME_SERVER_PORT: int = 0


def set_server_port(port: int) -> None:
    global _RUNTIME_SERVER_PORT
    try:
        p = int(port or 0)
        if 1 <= p <= 65535:
            _RUNTIME_SERVER_PORT = p
    except Exception:
        pass


def _extract_handler_port(handler: Any = None, app: Any = None) -> int:
    if handler is not None:
        try:
            srv = getattr(handler, "server", None)
            p = int(getattr(srv, "server_port", 0) or 0)
            if not p and srv is not None:
                addr = getattr(srv, "server_address", None)
                if isinstance(addr, (tuple, list)) and len(addr) >= 2:
                    p = int(addr[1] or 0)
            if 1 <= p <= 65535:
                return p
        except Exception:
            pass
    if app is not None:
        try:
            p = int(getattr(app, "http_port", 0) or 0)
            if 1 <= p <= 65535:
                return p
        except Exception:
            pass
    return _RUNTIME_SERVER_PORT


def _probe_ide_port(port: int) -> bool:
    if not (1 <= int(port or 0) <= 65535):
        return False
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/api/health", timeout=0.6) as resp:
            return resp.status == 200
    except Exception:
        return False


def _resolve_ide_port(
    explicit_port: int | None = None,
    handler: Any = None,
    app: Any = None,
) -> int:
    for cand in (explicit_port, _extract_handler_port(handler, app), _RUNTIME_SERVER_PORT):
        try:
            p = int(cand or 0)
            if 1 <= p <= 65535:
                return p
        except Exception:
            pass
    state_port = 0
    try:
        state_file = XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_state" / "server.json"
        if state_file.is_file():
            meta = json.loads(state_file.read_text(encoding="utf-8"))
            state_port = int(meta.get("port") or 0)
    except Exception:
        state_port = 0
    if state_port and _probe_ide_port(state_port):
        return state_port
    if _probe_ide_port(18765):
        return 18765
    return state_port or 18765


def _trace_short_title(trace_path: str) -> str:
    if not trace_path:
        return "Metal RDG 调试器"
    name = Path(trace_path.replace("\\", "/")).name
    if name.endswith(".gputrace"):
        name = name[:-9]
    if len(name) > 48:
        name = name[:45] + "..."
    return f"Metal RDG — {name}"


def open_rdg_window(
    trace_path: str = "",
    view: str = "rdg",
    *,
    width: int | None = None,
    height: int | None = None,
    x: int | None = None,
    y: int | None = None,
    title: str | None = None,
    offline: bool = False,
    server_port: int | None = None,
) -> dict[str, Any]:
    """Spawn an independent native Windows RDG debugger window (supports multiple concurrent windows)."""
    global _RDG_WIN_SEQ
    import urllib.parse

    view_norm = str(view or "rdg").strip().lower() or "rdg"
    port = _resolve_ide_port(explicit_port=server_port)
    host_exe = _IDE_DIR / "bin" / "xcross-ide-host.exe"

    with _RDG_WIN_LOCK:
        _prune_rdg_windows_locked()
        _RDG_WIN_SEQ += 1
        seq = _RDG_WIN_SEQ
        win_id = f"rdg-{seq}-{int(time.time() * 1000) % 100000}"
        live_count = len(_RDG_WINDOWS)

    qs_params: dict[str, str] = {
        "standalone": "1",
        "winId": win_id,
        "winSeq": str(seq),
        "view": view_norm,
    }
    if trace_path:
        qs_params["trace"] = trace_path
    if offline:
        qs_params["offline"] = "1"
    url = f"http://127.0.0.1:{port}/rdg-window.html?{urllib.parse.urlencode(qs_params)}"
    if title and str(title).strip():
        win_title = str(title).strip()
    elif view_norm == "live":
        win_title = "实时 GPU Counters"
    else:
        win_title = f"{_trace_short_title(trace_path)} (#{seq})"

    if os.name != "nt" or not host_exe.is_file():
        return {
            "ok": True,
            "mode": "browser_fallback",
            "winId": win_id,
            "winSeq": seq,
            "view": view_norm,
            "path": trace_path,
            "url": f"/rdg-window.html?{urllib.parse.urlencode(qs_params)}",
            "hint": "已在新浏览器标签页中打开独立 RDG 调试器。",
        }

    wl, wt, wr, wb = _work_area()
    work_w = max(960, wr - wl)
    work_h = max(640, wb - wt)
    win_w = int(width) if width else min(1380, max(1080, int(work_w * 0.72)))
    win_h = int(height) if height else min(860, max(680, int(work_h * 0.80)))
    win_w = max(900, min(win_w, work_w - 24))
    win_h = max(580, min(win_h, work_h - 24))

    cascade = live_count % 6
    if x is not None and y is not None:
        pos_x, pos_y = int(x), int(y)
    else:
        base_x = wl + min(120, max(24, (work_w - win_w) // 3))
        base_y = wt + min(64, max(20, (work_h - win_h) // 4))
        pos_x = base_x + cascade * 42
        pos_y = base_y + cascade * 36
        if pos_x + win_w > wr - 12:
            pos_x = wl + 24 + (cascade % 3) * 36
        if pos_y + win_h > wb - 12:
            pos_y = wt + 24 + (cascade % 3) * 30
    pos_x = max(wl + 4, min(pos_x, max(wl + 4, wr - win_w - 4)))
    pos_y = max(wt + 4, min(pos_y, max(wt + 4, wb - win_h - 4)))

    win_dir = _rdg_win_dir()
    sf = win_dir / f"{win_id}.json"
    sf.unlink(missing_ok=True)
    # Assign an unused WebView2 user-data slot so concurrent RDG windows never contend on the same profile lock.
    with _RDG_WIN_LOCK:
        used_slots = {int(r.get("wv2Slot") or 0) for r in _RDG_WINDOWS.values()}
    wv2_slot = 1
    while wv2_slot in used_slots:
        wv2_slot += 1
    data_dir = win_dir / f"wv2_slot_{wv2_slot}"
    data_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        str(host_exe),
        "--url", url,
        "--title", win_title,
        "--width", str(win_w),
        "--height", str(win_h),
        "--min-width", "900",
        "--min-height", "580",
        "--position", f"{pos_x},{pos_y}",
        "--data-dir", str(data_dir),
        "--state-file", str(sf),
    ]
    icon = _IDE_DIR / "assets" / "xcross-ide.ico"
    if icon.is_file():
        cmd.extend(["--icon", str(icon)])

    child_env = dict(os.environ)

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(XCROSS_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=child_env,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    except Exception as exc:
        return {"ok": False, "error": f"启动独立 RDG 窗口失败：{exc}"}

    hwnd = 0
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        if sf.is_file():
            try:
                st_info = json.loads(sf.read_text(encoding="utf-8"))
                h = int(st_info.get("hwnd") or 0)
                if h > 0 and _hwnd_alive(h):
                    hwnd = h
                    break
            except Exception:
                pass
        if proc.poll() is not None:
            return {"ok": False, "error": f"独立 RDG 窗口进程提前退出（code={proc.returncode}）"}
        time.sleep(0.05)

    rec = {
        "winId": win_id,
        "winSeq": seq,
        "wv2Slot": wv2_slot,
        "title": win_title,
        "tracePath": trace_path,
        "view": view_norm,
        "pid": proc.pid,
        "hwnd": hwnd,
        "proc": proc,
        "stateFile": str(sf),
        "openedAt": time.time(),
        "x": pos_x,
        "y": pos_y,
        "width": win_w,
        "height": win_h,
    }
    with _RDG_WIN_LOCK:
        _RDG_WINDOWS[win_id] = rec
        total = len(_RDG_WINDOWS)

    if hwnd:
        _focus_hwnd(hwnd)

    return {
        "ok": True,
        "mode": "windows_rdg_window",
        "winId": win_id,
        "winSeq": seq,
        "title": win_title,
        "pid": proc.pid,
        "hwnd": hwnd,
        "windowCount": total,
        "view": view_norm,
        "path": trace_path,
        "url": url,
        "hint": f"已在 Windows 独立窗口打开 RDG 调试器（当前共 {total} 个 RDG 窗口，不遮挡 XCodeCross 主界面）。",
    }


def list_rdg_windows() -> dict[str, Any]:
    with _RDG_WIN_LOCK:
        _prune_rdg_windows_locked()
        items = [
            {
                "winId": rec["winId"],
                "winSeq": rec["winSeq"],
                "title": rec["title"],
                "tracePath": rec["tracePath"],
                "view": rec["view"],
                "pid": rec["pid"],
                "hwnd": rec["hwnd"],
                "openedAt": rec["openedAt"],
            }
            for rec in _RDG_WINDOWS.values()
        ]
    items.sort(key=lambda r: r["winSeq"])
    return {"ok": True, "count": len(items), "windows": items}


def focus_rdg_window(win_id: str) -> dict[str, Any]:
    with _RDG_WIN_LOCK:
        _prune_rdg_windows_locked()
        rec = _RDG_WINDOWS.get(win_id)
    if not rec:
        return {"ok": False, "error": f"未找到 RDG 窗口：{win_id}"}
    ok = _focus_hwnd(int(rec.get("hwnd") or 0))
    return {"ok": ok, "winId": win_id, "hwnd": rec.get("hwnd")}


def close_rdg_window(win_id: str) -> dict[str, Any]:
    with _RDG_WIN_LOCK:
        _prune_rdg_windows_locked()
        rec = _RDG_WINDOWS.get(win_id)
    if not rec:
        return {"ok": False, "error": f"未找到 RDG 窗口：{win_id}"}
    ok = _close_hwnd(int(rec.get("hwnd") or 0))
    return {"ok": ok, "winId": win_id}


def _move_hwnd(hwnd: int, x: int, y: int, w: int, h: int) -> bool:
    if os.name != "nt" or hwnd <= 0:
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        user32.IsWindow.argtypes = [ctypes.c_void_p]
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
        ]
        if not user32.IsWindow(ctypes.c_void_p(hwnd)):
            return False
        user32.ShowWindow(ctypes.c_void_p(hwnd), 9)  # SW_RESTORE
        SWP_NOZORDER = 0x0004
        SWP_SHOWWINDOW = 0x0040
        return bool(user32.SetWindowPos(
            ctypes.c_void_p(hwnd), None, int(x), int(y), int(w), int(h), SWP_NOZORDER | SWP_SHOWWINDOW
        ))
    except Exception:
        return False


def arrange_rdg_windows(mode: str = "tile", win_id: str = "") -> dict[str, Any]:
    """Arrange one or all open RDG windows on screen (tile, left, right, cascade, center)."""
    wl, wt, wr, wb = _work_area()
    work_w = max(960, wr - wl)
    work_h = max(600, wb - wt)
    mode = str(mode or "tile").strip().lower()

    with _RDG_WIN_LOCK:
        _prune_rdg_windows_locked()
        all_recs = sorted(_RDG_WINDOWS.values(), key=lambda r: r["winSeq"])
        target = _RDG_WINDOWS.get(win_id) if win_id else (all_recs[-1] if all_recs else None)

    if mode in ("left", "right", "center") and target:
        hwnd = int(target.get("hwnd") or 0)
        if mode == "left":
            ok = _move_hwnd(hwnd, wl + 8, wt + 8, work_w // 2 - 12, work_h - 16)
        elif mode == "right":
            half = work_w // 2
            ok = _move_hwnd(hwnd, wl + half + 4, wt + 8, work_w - half - 12, work_h - 16)
        else:
            cw = min(1360, work_w - 40)
            ch = min(860, work_h - 40)
            ok = _move_hwnd(hwnd, wl + (work_w - cw) // 2, wt + (work_h - ch) // 2, cw, ch)
        if ok:
            _focus_hwnd(hwnd)
        return {"ok": ok, "mode": mode, "winId": target["winId"]}

    if not all_recs:
        return {"ok": False, "error": "当前没有已打开的 RDG 窗口"}

    moved = 0
    if mode == "cascade":
        cw = min(1280, max(960, int(work_w * 0.68)))
        ch = min(820, max(640, int(work_h * 0.76)))
        for idx, rec in enumerate(all_recs):
            c = idx % 6
            px = wl + 48 + c * 42
            py = wt + 42 + c * 36
            if _move_hwnd(int(rec.get("hwnd") or 0), px, py, cw, ch):
                moved += 1
    else:
        n = len(all_recs)
        cols = 1 if n == 1 else (2 if n <= 4 else 3)
        rows = (n + cols - 1) // cols
        cell_w = max(560, (work_w - 16) // cols)
        cell_h = max(420, (work_h - 16) // rows)
        for idx, rec in enumerate(all_recs):
            r = idx // cols
            c = idx % cols
            px = wl + 8 + c * cell_w
            py = wt + 8 + r * cell_h
            if _move_hwnd(int(rec.get("hwnd") or 0), px, py, cell_w - 6, cell_h - 6):
                moved += 1
    return {"ok": moved > 0, "mode": mode, "moved": moved, "total": len(all_recs)}


def open_in_windows_ide(path: str, view: str = "rdg", app: Any = None, server_port: int | None = None) -> dict[str, Any]:
    """Open a captured .gputrace in an independent Windows RDG Debugger window (keeps IDE visible & supports multiple windows)."""
    resolved_port = server_port or _extract_handler_port(None, app) or None
    return open_rdg_window(trace_path=path, view=view, server_port=resolved_port)


def reveal_local_trace(path: str) -> dict[str, Any]:
    """Sync the .gputrace to Windows captures folder and highlight it in Windows Explorer."""
    ok, local_path, err = ensure_local_trace(path)
    if not ok:
        return {"ok": False, "error": err}
    if os.name == "nt":
        try:
            subprocess.Popen(
                ["explorer.exe", f"/select,{local_path}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            return {"ok": False, "error": f"打开 Windows 资源管理器失败：{exc}", "localPath": local_path}
    return {"ok": True, "localPath": local_path, "hint": f"已在 Windows 资源管理器中定位：{local_path}"}


def open_trace(path: str) -> dict[str, Any]:
    return open_in_windows_ide(path, view="rdg")


def reveal_trace(path: str) -> dict[str, Any]:
    return reveal_local_trace(path)


def download_trace(path: str) -> tuple[bool, bytes, str, str, str]:
    """Package a local Windows .gputrace directory (or read an existing .zip) for download."""
    import io
    import zipfile

    ok, local_path, err = ensure_local_trace(path)
    if not ok:
        return False, b"", "", "", err
    p = Path(local_path)
    if p.is_file() and p.suffix.lower() == ".zip":
        raw = p.read_bytes()
        dl_name = re.sub(r"[^A-Za-z0-9._-]+", "_", p.name)
        return True, raw, str(p), dl_name, ""
    if p.is_dir():
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fp in p.rglob("*"):
                if fp.is_file():
                    arc = f"{p.name}/{fp.relative_to(p).as_posix()}"
                    zf.write(fp, arcname=arc)
        raw = buf.getvalue()
        base = p.name[:-len(".gputrace")] if p.name.lower().endswith(".gputrace") else p.name
        dl_name = re.sub(r"[^A-Za-z0-9._-]+", "_", base) + ".zip"
        return True, raw, str(p), dl_name, ""
    return False, b"", "", "", f"不支持的本地 trace 文件：{p}"


def _send_zip(handler: Any, raw: bytes, filename: str) -> None:
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/zip")
        handler.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        handler.send_header("Content-Length", str(len(raw)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(raw)
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
        pass


def handle_get(handler: Any, path: str, qs: dict[str, list[str]]) -> bool:
    if path == "/api/gpu/rdg/windows":
        handler._send_json(list_rdg_windows())
        return True
    if not path.startswith("/api/gpu/capture"):
        return False
    if path in ("/api/gpu/capture/status", "/api/gpu/capture/apps"):
        handler._send_json({
            "ok": False,
            "disabled": True,
            "error": "纯 Windows 本地模式不连接远程 Mac 模拟器；请直接打开本地 .gputrace 文件或使用 USB 真机实时 GPU Counters 监控。",
        }, 410)
        return True
    if path == "/api/gpu/capture/list":
        handler._send_json(list_captures())
        return True
    if path == "/api/gpu/capture/download":
        p = str((qs.get("path") or [""])[0]).strip()
        if not _valid_trace_arg(p):
            handler._send_json({"ok": False, "error": "非法的 .gputrace 路径"}, 400)
            return True
        ok, raw, saved, dl_name, err = download_trace(p)
        if not ok:
            handler._send_json({"ok": False, "error": err}, 500)
            return True
        _send_zip(handler, raw, dl_name)
        return True
    return False


def handle_post(handler: Any, path: str, body: dict[str, Any], app: Any = None) -> bool:
    if path == "/api/gpu/rdg/window/open":
        raw_p = str(body.get("path") or body.get("trace") or "").strip()
        if raw_p and not _valid_trace_arg(raw_p):
            handler._send_json({"ok": False, "error": "非法的 .gputrace 路径"}, 400)
            return True
        view = str(body.get("view") or body.get("tab") or "rdg").strip()
        def _opt_int(v: Any) -> int | None:
            if v is None or v == "":
                return None
            try:
                return int(v)
            except Exception:
                return None
        res = open_rdg_window(
            trace_path=raw_p,
            view=view,
            width=_opt_int(body.get("width")),
            height=_opt_int(body.get("height")),
            x=_opt_int(body.get("x")),
            y=_opt_int(body.get("y")),
            title=str(body.get("title") or "").strip() or None,
            offline=bool(body.get("offline")),
            server_port=_extract_handler_port(handler, app) or None,
        )
        handler._send_json(res)
        return True
    if path == "/api/gpu/rdg/window/focus":
        wid = str(body.get("winId") or "").strip()
        handler._send_json(focus_rdg_window(wid))
        return True
    if path == "/api/gpu/rdg/window/close":
        wid = str(body.get("winId") or "").strip()
        handler._send_json(close_rdg_window(wid))
        return True
    if path == "/api/gpu/rdg/window/arrange":
        mode = str(body.get("mode") or "tile").strip()
        wid = str(body.get("winId") or "").strip()
        handler._send_json(arrange_rdg_windows(mode=mode, win_id=wid))
        return True
    if path == "/api/gpu/rdg/window/focus-ide":
        ok = _bring_windows_ide_to_front()
        handler._send_json({"ok": ok})
        return True
    if path == "/api/gpu/rdg/window/meta":
        wid = str(body.get("winId") or "").strip()
        with _RDG_WIN_LOCK:
            rec = _RDG_WINDOWS.get(wid)
            if rec:
                if body.get("tracePath") is not None:
                    rec["tracePath"] = str(body.get("tracePath") or "")
                if body.get("view") is not None:
                    rec["view"] = str(body.get("view") or "rdg")
                if body.get("title") is not None:
                    rec["title"] = str(body.get("title") or rec["title"])
        handler._send_json({"ok": True})
        return True
    if not path.startswith("/api/gpu/capture"):
        return False
    if path in ("/api/gpu/capture/ensure", "/api/gpu/capture/launch", "/api/gpu/capture/capture"):
        handler._send_json({
            "ok": False,
            "disabled": True,
            "error": "纯 Windows 本地模式不连接远程 Mac 模拟器抓帧；请在本地打开 .gputrace 分析，或通过 USB 真机查看实时 GPU Counters。",
        }, 410)
        return True
    if path in ("/api/gpu/capture/open", "/api/gpu/capture/open-local", "/api/gpu/capture/reveal", "/api/gpu/capture/reveal-local"):
        p = str(body.get("path") or "").strip()
        if not _valid_trace_arg(p):
            handler._send_json({"ok": False, "error": "非法的 .gputrace 路径"}, 400)
            return True
        if path.endswith("/open") or path.endswith("/open-local"):
            view = str(body.get("view") or "rdg").strip()
            res = open_in_windows_ide(
                p,
                view=view,
                app=app,
                server_port=_extract_handler_port(handler, app) or None,
            )
        else:
            res = reveal_local_trace(p)
        handler._send_json(res)
        return True
    return False
