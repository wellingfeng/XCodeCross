#!/usr/bin/env python3
"""Compile, deploy and restart XCrossSimAgent on the remote Mac via LaunchAgent."""

from __future__ import annotations

import json
import plistlib
import shlex
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
IDE_DIR = REPO_ROOT / "tools" / "xcross-ide"
if str(IDE_DIR) not in sys.path:
    sys.path.insert(0, str(IDE_DIR))

import sim_tunnel  # noqa: E402

AGENT_REMOTE_DIR = "/Users/fengwei/Library/Application Support/XCrossSimAgent"
REMOTE_PORT = 18799
DEVELOPER_DIR = "/Applications/Xcode.app/Contents/Developer"
LABEL = "com.xcross.simagent"
PLIST_PATH = f"/Users/fengwei/Library/LaunchAgents/{LABEL}.plist"

M_FILES = [
    "ObjCGuard.m",
    "SimCommon.m",
    "CaptureEngine.m",
    "HIDInputEngine.m",
    "AXBridge.m",
    "ToolsEngine.m",
    "LogMonitor.m",
    "HTTPServer.m",
    "main.m",
]

FRAMEWORKS = [
    "Foundation",
    "AppKit",
    "CoreGraphics",
    "CoreVideo",
    "CoreMedia",
    "VideoToolbox",
    "IOSurface",
    "ImageIO",
    "QuartzCore",
    "Accelerate",
]


def log(msg: str) -> None:
    print(f"[deploy_agent] {msg}", file=sys.stderr, flush=True)


def sh(cmd: str, timeout: float = 60, stdin_data: bytes | None = None):
    return sim_tunnel.ssh_exec(cmd, timeout=timeout, stdin_data=stdin_data)


def deploy() -> dict:
    try:
        common_txt = (HERE / "src" / "SimCommon.m").read_text(encoding="utf-8")
        if sim_tunnel.PROTECTED_UDID not in common_txt:
            return {"ok": False, "error": "protected UDID mismatch in SimCommon.m"}

        src_dir = HERE / "src"
        r = sh(f"mkdir -p {shlex.quote(AGENT_REMOTE_DIR + '/src')} /Users/fengwei/Library/LaunchAgents", timeout=30)
        if r.returncode != 0:
            return {"ok": False, "error": f"mkdir failed: {r.stderr.decode('utf-8', errors='replace')[:300]}"}

        for p in sorted(src_dir.glob("*.h")) + [src_dir / m for m in M_FILES]:
            if not p.is_file():
                return {"ok": False, "error": f"missing source {p}"}
            dst = f"{AGENT_REMOTE_DIR}/src/{p.name}"
            ur = sh(f"cat > {shlex.quote(dst)}", timeout=40, stdin_data=p.read_bytes())
            if ur.returncode != 0:
                return {"ok": False, "error": f"upload failed {p.name}: {ur.stderr.decode('utf-8', errors='replace')[:200]}"}
        log(f"uploaded {len(M_FILES)} .m files and headers")

        tok_cmd = (
            f"if [ -s {shlex.quote(AGENT_REMOTE_DIR + '/token')} ]; then "
            f"cat {shlex.quote(AGENT_REMOTE_DIR + '/token')}; "
            f"else /usr/bin/python3 -c 'import secrets;print(secrets.token_hex(24))' > {shlex.quote(AGENT_REMOTE_DIR + '/token')} "
            f"&& chmod 600 {shlex.quote(AGENT_REMOTE_DIR + '/token')} && cat {shlex.quote(AGENT_REMOTE_DIR + '/token')}; fi"
        )
        tr = sh(tok_cmd, timeout=25)
        tok_lines = (tr.stdout or b"").decode("utf-8", errors="replace").strip().splitlines()
        tok = tok_lines[-1].strip() if tok_lines else ""
        if not tok:
            return {"ok": False, "error": "token generation failed"}

        m_paths = " ".join(shlex.quote(f"{AGENT_REMOTE_DIR}/src/{m}") for m in M_FILES)
        fw_args = " ".join(f"-framework {fw}" for fw in FRAMEWORKS)
        new_bin = f"{AGENT_REMOTE_DIR}/XCrossSimAgent.new"
        final_bin = f"{AGENT_REMOTE_DIR}/XCrossSimAgent"
        compile_cmd = (
            f"export DEVELOPER_DIR={DEVELOPER_DIR} && "
            f"/usr/bin/xcrun clang -fobjc-arc -fblocks -O2 -Wno-deprecated-declarations "
            f"{m_paths} -o {shlex.quote(new_bin)} {fw_args} 2>&1 && chmod 755 {shlex.quote(new_bin)}"
        )
        log("compiling on Mac ...")
        cr = sh(compile_cmd, timeout=240)
        clog = (cr.stdout or b"").decode("utf-8", errors="replace")
        if cr.returncode != 0:
            return {"ok": False, "error": "clang compile failed", "compile_log": clog[-12000:]}
        log("compile ok")

        plist = {
            "Label": LABEL,
            "ProgramArguments": [final_bin, "--port", str(REMOTE_PORT), "--token-file", f"{AGENT_REMOTE_DIR}/token"],
            "EnvironmentVariables": {
                "DEVELOPER_DIR": DEVELOPER_DIR,
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "HOME": "/Users/fengwei",
            },
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 2,
            "StandardOutPath": f"{AGENT_REMOTE_DIR}/agent.out.log",
            "StandardErrorPath": f"{AGENT_REMOTE_DIR}/agent.log",
            "WorkingDirectory": AGENT_REMOTE_DIR,
        }
        pdata = plistlib.dumps(plist, fmt=plistlib.FMT_XML)
        pr = sh(f"cat > {shlex.quote(PLIST_PATH)}", timeout=30, stdin_data=pdata)
        if pr.returncode != 0:
            return {"ok": False, "error": "plist write failed"}

        q_new = shlex.quote(new_bin)
        q_final = shlex.quote(final_bin)
        q_plist = shlex.quote(PLIST_PATH)
        q_log = shlex.quote(AGENT_REMOTE_DIR + '/agent.log')
        q_out = shlex.quote(AGENT_REMOTE_DIR + '/agent.out.log')
        restart_cmd = (
            f"launchctl bootout gui/501/{LABEL} 2>/dev/null || true; "
            f"i=0; while [ -n \"$(pgrep -x XCrossSimAgent)\" ] && [ $i -lt 12 ]; do sleep 1; i=$((i+1)); done; "
            f"if [ -n \"$(pgrep -x XCrossSimAgent)\" ]; then pkill -9 -x XCrossSimAgent || true; sleep 2; fi; "
            f"if [ -n \"$(pgrep -x XCrossSimAgent)\" ]; then echo 'old agent still alive'; ps aux | grep XCrossSimAgent | grep -v grep; exit 3; fi; "
            f"mv -f {q_new} {q_final} && chmod 755 {q_final}; "
            f": > {q_log}; : > {q_out}; "
            f"launchctl bootstrap gui/501 {q_plist} 2>&1 || (sleep 2 && launchctl bootstrap gui/501 {q_plist} 2>&1); "
            f"i=0; while [ $i -lt 30 ]; do "
            f"H=$(curl -s --noproxy '*' --max-time 2 http://127.0.0.1:{REMOTE_PORT}/health); "
            f"case \"$H\" in *'\"ok\":true'*) echo \"$H\"; exit 0;; esac; "
            f"i=$((i+1)); sleep 1; done; "
            f"echo '--- agent.log ---'; tail -n 60 {q_log}; "
            f"echo '--- agent.out.log ---'; tail -n 30 {q_out}; "
            f"exit 1"
        )
        rr = sh(restart_cmd, timeout=75)
        rtxt = (rr.stdout or b"").decode("utf-8", errors="replace")
        if rr.returncode != 0:
            return {"ok": False, "error": "agent health check failed", "health_log": rtxt[-8000:]}

        vcmd = f"curl -s --max-time 10 -H {shlex.quote('X-XCross-Token: ' + tok)} http://127.0.0.1:{REMOTE_PORT}/devices"
        vr = sh(vcmd, timeout=20)
        vtxt = (vr.stdout or b"").decode("utf-8", errors="replace")
        vobj = None
        try:
            vobj = json.loads(vtxt)
        except Exception:
            pass
        devs = vobj.get("devices", []) if isinstance(vobj, dict) else []
        log(f"health ok, devices={len(devs)}")
        return {
            "ok": True,
            "token": tok,
            "port": REMOTE_PORT,
            "device_count": len(devs),
            "devices": [{"udid": d.get("udid"), "name": d.get("name"), "state": d.get("state"), "protected": d.get("protected")} for d in devs[:12]],
        }
    except Exception as exc:
        return {"ok": False, "error": f"deploy exception: {exc}"}


def main() -> int:
    res = deploy()
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
