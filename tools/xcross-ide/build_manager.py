#!/usr/bin/env python3
"""
XCodeCross IDE Build / Pack / Sign / Deploy Manager

Executes real XCodeCross CLI builds (BuildPlan IR -> Ninja -> Mach-O / Universal / .app / .ipa / .dmg),
streams live logs over SSE, parses Clang/LLD/xcross diagnostics into Xcode Issue Navigator items,
and supports pure-Windows local cross builds and USB iPhone/iPad deploy over xcross-device.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

_IDE_DIR = Path(__file__).resolve().parent
XCROSS_ROOT = _IDE_DIR.parents[1]
XCROSS_CLI = XCROSS_ROOT / "tools" / "xcross-cli" / "xcross.py"

# Clang / LLD / Swift / xcross diagnostic regex:
# e.g. D:\path\AAPLRenderer.m:42:15: error: use of undeclared identifier 'foo'
_DIAG_RE = re.compile(
    r"^(?P<file>(?:[A-Za-z]:)?[^:\r\n]+?\.(?:m|mm|h|hpp|c|cc|cpp|cxx|metal|swift|xcconfig|plist)):(?P<line>\d+)(?::(?P<col>\d+))?:\s*(?P<severity>fatal error|error|warning|note):\s*(?P<message>.+)$"
)


class EventBus:
    """Thread-safe pub/sub bus for SSE streaming to browser tabs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: list[queue.Queue[dict[str, Any]]] = []

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1000)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, event: str, data: dict[str, Any]) -> None:
        msg = {"event": event, "data": data, "ts": time.time()}
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(msg)
                except Exception:
                    pass


class BuildManager:
    def __init__(self, bus: EventBus) -> None:
        self.bus = bus
        self.sim_workbench: Any = None
        self.usb_monitor: Any = None
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self.state: dict[str, Any] = {
            "status": "idle",  # idle | building | succeeded | failed | stopped
            "action": "",
            "started_at": None,
            "finished_at": None,
            "duration_sec": 0.0,
            "last_command": "",
            "last_output_app": "",
            "last_output_ipa": "",
            "last_output_dmg": "",
            "last_binary": "",
            "last_build_dir": "",
            "last_out_dir": "",
            "last_device_udid": "",
            "last_signing": None,
            "last_run": None,
            "diagnostics": [],
            "reports": [],
        }

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self.state))

    def stop(self) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            with self._lock:
                self.state["status"] = "stopped"
            self.bus.publish("build_status", {"status": "stopped", "message": "Build stopped by user"})
            return {"ok": True, "stopped": True}
        return {"ok": True, "stopped": False}

    def _detect_prebuilt_resources(self, project_path: Path, sdk: str) -> list[str]:
        """
        Detect prebuilt Apple closed-source resources (.car / .storyboardc / .metallib)
        if already harvested alongside the project or in showcase_batch2/native_build/prebuilt.
        """
        res_args: list[str] = []
        proj_dir = project_path.parent
        sdk_tag = "res_mac" if sdk == "macosx" else "res_ios"
        candidates = [
            proj_dir / "prebuilt" / sdk_tag,
            proj_dir.parent / "native_build" / "prebuilt" / sdk_tag,
            proj_dir / "build" / "prebuilt" / sdk_tag,
        ]
        for cdir in candidates:
            if not cdir.is_dir():
                continue
            for item_name in ("Assets.car", "Main.storyboardc", "MSL20Shaders.metallib", "MSL23Shaders.metallib"):
                p = cdir / item_name
                if p.exists():
                    res_args.extend(["--resource", str(p)])
            if res_args:
                break
        return res_args

    def _infer_extra_ldflags(self, project_path: Path, sdk: str) -> str | None:
        """
        Projects relying on @import MetalKit / ModelIO / AppKit / UIKit auto-linking
        (which Apple ld64 handles via LC_LINKER_OPTION) benefit from explicit framework
        flags when linked with Windows ld64.lld.
        """
        proj_dir = project_path.parent
        has_metal = any(proj_dir.rglob("*.metal"))
        if not has_metal:
            return None
        if sdk == "macosx":
            return "-framework Foundation -framework AppKit -framework Cocoa -framework Metal -framework MetalKit -framework ModelIO -framework QuartzCore -framework CoreGraphics"
        return "-framework Foundation -framework UIKit -framework Metal -framework MetalKit -framework ModelIO -framework QuartzCore -framework CoreGraphics"

    def _resolve_single_device_udid(self, prefer_live: bool = False) -> str:
        """Return the UDID when exactly one usable USB iOS device is connected."""
        devices: list[dict[str, Any]] = []
        mon = self.usb_monitor
        if mon is not None and not prefer_live:
            try:
                snap = mon.get_state(force=False) if hasattr(mon, "get_state") else {}
                devices = list((snap or {}).get("devices") or [])
            except Exception:
                devices = []
        if prefer_live or not devices:
            try:
                import signing_devices_ext as sd

                devices = list((sd.usb_devices() or {}).get("devices") or [])
            except Exception:
                devices = devices or []
        usable = [
            d
            for d in devices
            if isinstance(d, dict) and str(d.get("udid") or "").strip() and not d.get("probe_warning")
        ]
        if not usable:
            usable = [d for d in devices if isinstance(d, dict) and str(d.get("udid") or "").strip()]
        if len(usable) == 1:
            return str(usable[0].get("udid") or "").strip()
        return ""

    def _resolve_device_signing(
        self,
        device_udid: str,
        bundle_id: str,
        req: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            import signing_devices_ext as sd
        except Exception as exc:
            return {"ok": False, "code": "SIGNING_IMPORT_ERROR", "error": str(exc)}
        try:
            return sd.resolve_ios_signing(
                udid=device_udid,
                bundle_id=bundle_id,
                p12_path=str(req.get("p12_file") or ""),
                p12_password=req.get("p12_password"),
                p12_password_file=str(req.get("p12_password_file") or ""),
                mobileprovision=str(req.get("mobileprovision") or ""),
                extra_dirs=req.get("signing_dirs") or None,
            )
        except Exception as exc:
            return {"ok": False, "code": "SIGNING_RESOLVER_ERROR", "error": str(exc)}

    def start_build(self, req: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                return {"ok": False, "error": "Another build is already running"}

        project = Path(req["project"]).resolve()
        action = req.get("action", "build")  # build | clean | rebuild | archive | run
        scheme = req.get("scheme") or ""
        target = req.get("target") or ""
        configuration = req.get("configuration") or "Debug"
        sdk = req.get("sdk") or "iphoneos"
        archs = req.get("archs") or (["arm64", "x86_64"] if sdk == "macosx" else ["arm64"])
        if isinstance(archs, str):
            archs = [a.strip() for a in archs.split(",") if a.strip()]
        bundle_id = req.get("bundle_id") or ""
        device_udid = str(
            req.get("device_udid") or req.get("target_udid") or req.get("udid") or ""
        ).strip()
        make_dmg = bool(req.get("dmg", False))
        deploy_host = ""
        run_after = bool(req.get("run_after", action == "run"))
        sim_lane = ""
        sim_udid = ""

        device_name = str(req.get("device_name") or "").strip()
        if sdk == "iphoneos" and not device_udid:
            device_udid = self._resolve_single_device_udid(prefer_live=False)
        if sdk == "iphoneos" and action == "run" and not device_udid:
            device_udid = self._resolve_single_device_udid(prefer_live=True)
        if sdk == "iphoneos" and device_udid and not device_name and self.usb_monitor is not None:
            try:
                snap = self.usb_monitor.snapshot()
                for d in (snap.get("devices") or []):
                    if isinstance(d, dict) and str(d.get("udid") or "").strip().lower() == device_udid.lower():
                        device_name = str(d.get("name") or d.get("DeviceName") or "").strip()
                        break
            except Exception:
                pass

        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", project.stem).strip("_") or "project"
        work_root = XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_builds" / slug / f"{sdk}-{configuration}"
        build_dir = work_root / "build"
        out_dir = work_root / "out"

        if action in ("clean", "rebuild"):
            import shutil
            if build_dir.exists():
                shutil.rmtree(build_dir, ignore_errors=True)
            if out_dir.exists():
                shutil.rmtree(out_dir, ignore_errors=True)
            if action == "clean":
                with self._lock:
                    self.state["status"] = "succeeded"
                    self.state["action"] = "clean"
                    self.state["diagnostics"] = []
                self.bus.publish("build_log", {"line": f"[XCodeCross] Cleaned {work_root}\n", "stream": "stdout"})
                self.bus.publish("build_status", {"status": "succeeded", "action": "clean", "message": "Clean Succeeded"})
                return {"ok": True, "action": "clean", "cleaned": str(work_root)}

        build_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)

        cmd: list[str] = [
            sys.executable,
            str(XCROSS_CLI),
            "build",
            "-p", str(project),
            "-c", configuration,
            "--sdk", sdk,
            "--build-dir", str(build_dir),
            "--out-dir", str(out_dir),
        ]
        if scheme:
            cmd.extend(["-s", scheme])
        elif target:
            cmd.extend(["-t", target])
        for a in archs:
            cmd.extend(["--arch", a])

        default_bundle = ""
        if "deferred" in project.stem.lower():
            default_bundle = "com.xcross.deferredlighting.mac" if sdk == "macosx" else "com.xcross.deferredlighting"
        requested_bundle = (bundle_id or default_bundle or "").strip()

        signing: dict[str, Any] = {}
        signing_public: dict[str, Any] | None = None
        temp_sign_files: list[str] = []
        if sdk == "iphoneos":
            signing = self._resolve_device_signing(device_udid, requested_bundle, req)
            try:
                import signing_devices_ext as sd

                signing_public = sd.public_signing_info(signing)
            except Exception:
                signing_public = {"ok": bool(signing.get("ok"))}
            if signing.get("ok") and signing.get("mode") == "plumesign":
                # Build ad-hoc IPA first, then sign & auto-refresh with plumesign after build succeeds.
                cmd.append("--adhoc")
                if not bundle_id and default_bundle:
                    bundle_id = default_bundle
            elif signing.get("ok"):
                eff = str(signing.get("bundle_id") or "").strip() or requested_bundle
                if eff:
                    bundle_id = eff
                sign_dir = work_root / "signing"
                sign_dir.mkdir(parents=True, exist_ok=True)
                pw_file = sign_dir / "p12.pass"
                pw_file.write_text(str(signing.get("p12_password") or ""), encoding="utf-8")
                temp_sign_files.append(str(pw_file))
                p12_to_use = str(signing.get("p12_file") or "")
                try:
                    from signing_devices_ext import normalize_p12_for_rcodesign

                    norm_p12 = normalize_p12_for_rcodesign(
                        p12_to_use,
                        str(signing.get("p12_password") or ""),
                        str(sign_dir / "developer.p12"),
                    )
                    temp_sign_files.append(norm_p12)
                    p12_to_use = norm_p12
                except Exception as exc:
                    if signing_public is not None:
                        signing_public["p12_normalize_warning"] = f"P12 旧格式转换失败，使用原文件: {exc}"
                cmd.extend(["--p12-file", p12_to_use])
                cmd.extend(["--p12-password-file", str(pw_file)])
                cmd.extend(["--mobileprovision", str(signing.get("mobileprovision") or "")])
            else:
                cmd.append("--adhoc")
                if not bundle_id and default_bundle:
                    bundle_id = default_bundle
        else:
            cmd.append("--adhoc")
            if not bundle_id and default_bundle:
                bundle_id = default_bundle
        if bundle_id:
            cmd.extend(["--bundle-id", bundle_id])

        # For Deferred Lighting or projects with space-heavy PRODUCT_NAME, normalize cleanly if needed
        if "deferred" in project.stem.lower():
            cmd.extend(["--override", "PRODUCT_NAME=DeferredLighting"])
            cmd.extend(["--override", "EXECUTABLE_NAME=DeferredLighting"])
            if configuration.lower() == "debug":
                cmd.extend(["--override", "GCC_GENERATE_DEBUGGING_SYMBOLS=YES"])
                cmd.extend(["--override", "GCC_OPTIMIZATION_LEVEL=0"])

        extra_ld = self._infer_extra_ldflags(project, sdk)
        if extra_ld:
            cmd.extend(["--override", f"OTHER_LDFLAGS={extra_ld}"])

        res_args = self._detect_prebuilt_resources(project, sdk)
        cmd.extend(res_args)

        if sdk == "macosx" and make_dmg:
            cmd.append("--dmg")
        elif sdk in ("iphonesimulator", "iphoneos"):
            cmd.extend(["--ipa-out", str(out_dir / f"{slug}.ipa")])

        t = threading.Thread(
            target=self._run_build_thread,
            args=(
                cmd,
                project,
                sdk,
                configuration,
                build_dir,
                out_dir,
                run_after,
                deploy_host,
                sim_lane,
                action,
                sim_udid,
                device_udid,
                signing_public,
                temp_sign_files,
            ),
            kwargs={"device_name": device_name},
            daemon=True,
        )
        t.start()
        return {
            "ok": True,
            "started": True,
            "action": action,
            "command": " ".join(cmd),
            "build_dir": str(build_dir),
            "out_dir": str(out_dir),
            "device_udid": device_udid,
            "signing": signing_public,
        }

    def _run_build_thread(
        self,
        cmd: list[str],
        project: Path,
        sdk: str,
        configuration: str,
        build_dir: Path,
        out_dir: Path,
        run_after: bool,
        deploy_host: str,
        sim_lane: str,
        action: str,
        sim_udid: str = "",
        device_udid: str = "",
        signing_public: dict[str, Any] | None = None,
        temp_sign_files: list[str] | None = None,
        device_name: str = "",
    ) -> None:
        t0 = time.time()
        diags: list[dict[str, Any]] = []
        log_lines: list[str] = []

        with self._lock:
            self.state.update({
                "status": "building",
                "action": action,
                "started_at": t0,
                "finished_at": None,
                "last_command": " ".join(cmd),
                "last_build_dir": str(build_dir),
                "last_out_dir": str(out_dir),
                "last_device_udid": device_udid,
                "last_signing": signing_public,
                "last_run": None,
                "diagnostics": [],
            })

        self.bus.publish("build_status", {
            "status": "building",
            "action": action,
            "message": f"Building {project.stem} ({sdk} / {configuration})...",
        })
        self.bus.publish("build_log", {"line": f"$ {' '.join(cmd)}\n", "stream": "meta"})
        if sdk == "iphoneos" and signing_public and not signing_public.get("ok"):
            hint = str(signing_public.get("hint") or "")
            err = str(signing_public.get("error") or "未找到可用的 iOS 开发签名")
            self.bus.publish(
                "build_log",
                {
                    "line": (
                        f"[Signing] {err}{(' ' + hint) if hint else ''}\n"
                        "[Signing] 本次构建产出 ad-hoc 未签名 IPA；真机安装会被 iOS 验签拒绝 (0xe8008014)。\n"
                    ),
                    "stream": "stderr",
                },
            )
            if signing_public:
                log_lines.append(f"[Signing] {err}\n")

        env = dict(os.environ)
        env["XCROSS_ROOT"] = str(XCROSS_ROOT)
        env["PYTHONUTF8"] = "1"
        env["PYTHONUNBUFFERED"] = "1"

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(XCROSS_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            with self._lock:
                self._proc = proc

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                log_lines.append(raw_line)
                self.bus.publish("build_log", {"line": raw_line, "stream": "stdout"})
                m = _DIAG_RE.match(raw_line.strip())
                if m:
                    sev = "error" if "error" in m.group("severity") else m.group("severity")
                    diag = {
                        "file": m.group("file"),
                        "line": int(m.group("line")),
                        "col": int(m.group("col") or 1),
                        "severity": sev,
                        "message": m.group("message").strip(),
                    }
                    diags.append(diag)
                    self.bus.publish("build_diagnostic", diag)

            rc = proc.wait()
        except Exception as exc:
            rc = 1
            err_line = f"[XCodeCross Build Error] {exc}\n"
            log_lines.append(err_line)
            self.bus.publish("build_log", {"line": err_line, "stream": "stderr"})
        finally:
            with self._lock:
                self._proc = None
            for tf in (temp_sign_files or []):
                try:
                    Path(tf).unlink(missing_ok=True)
                except OSError:
                    pass

        # Locate output artifacts
        out_app = ""
        out_ipa = ""
        out_dmg = ""
        out_bin = ""
        if out_dir.exists():
            apps = list(out_dir.glob("*.app")) + list((out_dir / "Payload").glob("*.app") if (out_dir / "Payload").exists() else [])
            if apps:
                out_app = str(apps[0])
                mac_exe_dir = apps[0] / "Contents" / "MacOS"
                if mac_exe_dir.is_dir():
                    exes = [p for p in mac_exe_dir.iterdir() if p.is_file()]
                    if exes:
                        out_bin = str(exes[0])
                else:
                    cand = apps[0] / apps[0].stem
                    if cand.exists():
                        out_bin = str(cand)
            ipas = list(out_dir.glob("*.ipa"))
            if ipas:
                out_ipa = str(ipas[0])
            dmgs = list(out_dir.glob("*.dmg"))
            if dmgs:
                out_dmg = str(dmgs[0])

        # Post-build automatic free Apple ID signing via plumesign
        plumesign_ok = True
        if rc == 0 and sdk == "iphoneos" and signing_public and signing_public.get("mode") == "plumesign":
            if out_ipa and Path(out_ipa).is_file():
                try:
                    import plumesign_ext as ps

                    signed_out = str(Path(out_ipa).with_name(f"{Path(out_ipa).stem}-signed.ipa"))

                    def _ps_log(line: str) -> None:
                        s = line if line.endswith("\n") else line + "\n"
                        log_lines.append(s)
                        self.bus.publish("build_log", {"line": s, "stream": "stdout"})

                    ps_res = ps.sign_ipa_with_plumesign(
                        out_ipa,
                        output_ipa=signed_out,
                        udid=device_udid,
                        device_name=device_name,
                        log_cb=_ps_log,
                    )
                    if ps_res.get("ok") and Path(str(ps_res.get("signed_ipa") or "")).is_file():
                        out_ipa = str(ps_res["signed_ipa"])
                        signing_public = {
                            **signing_public,
                            "signed_ipa": out_ipa,
                            "bundle_id": ps_res.get("bundle_id") or signing_public.get("bundle_id") or "",
                            "team_id": ps_res.get("team_id") or signing_public.get("team_id") or "",
                            "profile_name": ps_res.get("profile_name") or signing_public.get("profile_name") or "",
                            "profile_expiration": ps_res.get("profile_expiration") or "",
                            "days_left": ps_res.get("days_left"),
                        }
                        _ps_log(
                            f"[plumesign] 签名完成：bundle={signing_public.get('bundle_id') or '?'} "
                            f"team={signing_public.get('team_id') or '?'} ipa={out_ipa}"
                        )
                    else:
                        plumesign_ok = False
                        err_msg = str(ps_res.get("error") or "plumesign 自动签名失败")
                        signing_public = {**signing_public, "ok": False, "error": err_msg}
                        self.bus.publish("build_log", {"line": f"[plumesign] 失败：{err_msg}\n", "stream": "stderr"})
                        log_lines.append(f"[plumesign] 失败：{err_msg}\n")
                except Exception as exc:
                    plumesign_ok = False
                    self.bus.publish("build_log", {"line": f"[plumesign] 异常：{exc}\n", "stream": "stderr"})
                    log_lines.append(f"[plumesign] 异常：{exc}\n")
            else:
                plumesign_ok = False
                msg = "[plumesign] 构建未产出 .ipa，无法执行自动签名\n"
                self.bus.publish("build_log", {"line": msg, "stream": "stderr"})
                log_lines.append(msg)

        # Optional deploy/run step after successful build
        deploy_ok = plumesign_ok
        run_info: dict[str, Any] | None = None
        if rc == 0 and deploy_ok and run_after:
            if sdk == "iphoneos":
                if not device_udid:
                    msg = (
                        "[Run/Device] 本地交叉编译已完成；未检测到 USB 连接的 iPhone / iPad，未执行真机安装。"
                        "（纯 Windows 本地模式，不连接远程 Mac 或模拟器）\n"
                    )
                    self.bus.publish("build_log", {"line": msg, "stream": "meta"})
                    log_lines.append(msg)
                elif not (signing_public and signing_public.get("ok")):
                    reason = str((signing_public or {}).get("error") or "未配置 iOS 开发签名")
                    hint = str((signing_public or {}).get("hint") or "")
                    msg = f"[Run/Device] 无法安装到真机：{reason}{(' ' + hint) if hint else ''}\n"
                    self.bus.publish("build_log", {"line": msg, "stream": "stderr"})
                    log_lines.append(msg)
                    deploy_ok = False
                else:
                    deploy_ok, run_info = self._deploy_to_ios_device(device_udid, out_ipa, out_app, log_lines)
            else:
                deploy_ok = self._deploy_and_launch(
                    sdk, out_app, out_ipa, out_dmg, deploy_host, sim_lane, log_lines, sim_udid=sim_udid
                )

        dt = round(time.time() - t0, 2)
        final_status = "succeeded" if (rc == 0 and deploy_ok) else "failed"
        report_entry = {
            "id": f"rep-{int(t0 * 1000)}",
            "title": f"{'Run' if run_after else 'Build'} {project.stem} ({sdk} / {configuration})",
            "status": final_status,
            "started_at": t0,
            "duration_sec": dt,
            "errors": sum(1 for d in diags if d["severity"] == "error"),
            "warnings": sum(1 for d in diags if d["severity"] == "warning"),
            "output_app": out_app,
            "output_ipa": out_ipa,
            "output_dmg": out_dmg,
            "log_tail": "".join(log_lines[-120:]),
        }

        with self._lock:
            self.state.update({
                "status": final_status,
                "finished_at": time.time(),
                "duration_sec": dt,
                "last_output_app": out_app,
                "last_output_ipa": out_ipa,
                "last_output_dmg": out_dmg,
                "last_binary": out_bin,
                "last_signing": signing_public,
                "last_run": run_info,
                "diagnostics": diags,
            })
            self.state["reports"] = [report_entry] + self.state["reports"][:19]

        self.bus.publish("build_status", {
            "status": final_status,
            "action": action,
            "duration_sec": dt,
            "errors": report_entry["errors"],
            "warnings": report_entry["warnings"],
            "output_app": out_app,
            "output_ipa": out_ipa,
            "output_dmg": out_dmg,
            "output_binary": out_bin,
            "message": f"{'Run' if run_after else 'Build'} {'Succeeded' if final_status == 'succeeded' else 'Failed'} ({dt}s)",
        })

    def _deploy_to_ios_device(
        self,
        device_udid: str,
        out_ipa: str,
        out_app: str,
        log_lines: list[str],
    ) -> tuple[bool, dict[str, Any] | None]:
        def _log(line: str, stream: str = "stdout") -> None:
            log_lines.append(line)
            self.bus.publish("build_log", {"line": line if line.endswith("\n") else line + "\n", "stream": stream})

        ipa = out_ipa
        if not ipa and out_app and Path(out_app).is_dir():
            # Prefer explicit IPA; fall back to .app upload only if IPA missing.
            ipa = out_app
        if not ipa:
            _log("[Run/Device] 构建未产出 .ipa / .app，无法安装到真机\n", "stderr")
            return False, None

        ts = int(time.time())
        dev_out = XCROSS_ROOT / ".ultragamestudio" / "tests" / f"ide_dev_{ts}"
        cmd = [
            sys.executable,
            str(XCROSS_CLI),
            "install",
            "ios-device",
            "--action",
            "redeploy",
            "--udid",
            device_udid,
            "--out-dir",
            str(dev_out),
            "--duration",
            "8",
            "--json",
            "--ipa",
            ipa,
        ]

        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        _log(f"\n[Run/Device] $ {' '.join(cmd)}\n", "meta")
        _log(f"[Run/Device] 安装并启动到真机 {device_udid}（含 syslog / 性能 / 截屏 / 崩溃检查）…\n", "meta")
        raw_lines: list[str] = []
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(XCROSS_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                raw_lines.append(line)
                log_lines.append(line)
                self.bus.publish("build_log", {"line": line, "stream": "stdout"})
            rc = proc.wait()
        except Exception as exc:
            _log(f"[Run/Device] 执行失败: {exc}\n", "stderr")
            return False, None

        raw = "".join(raw_lines)
        parsed: dict[str, Any] = {}
        s = raw.find("{")
        e = raw.rfind("}")
        if s >= 0 and e > s:
            try:
                parsed = json.loads(raw[s : e + 1])
            except Exception:
                parsed = {}
        dr = parsed.get("device_result") if isinstance(parsed, dict) else None
        data = dr.get("data") if isinstance(dr, dict) and isinstance(dr.get("data"), dict) else {}
        status = str(data.get("status") or "")
        ok = bool(rc == 0 and parsed.get("ok") and status != "crashed")
        shots = data.get("screenshots") if isinstance(data, dict) else None
        shot_paths: list[str] = []
        if isinstance(shots, list):
            for sh in shots:
                if isinstance(sh, dict) and sh.get("path"):
                    shot_paths.append(str(sh["path"]))
                elif isinstance(sh, str):
                    shot_paths.append(sh)
        run_info = {
            "ok": ok,
            "udid": device_udid,
            "ipa": ipa,
            "out_dir": str(dev_out),
            "run_dir": data.get("run_dir") or "",
            "bundle_id": data.get("bundle_id") or "",
            "pid": data.get("pid"),
            "status": status or ("ok" if ok else "failed"),
            "screenshots": shot_paths,
            "syslog": (data.get("syslog") or {}).get("path") if isinstance(data.get("syslog"), dict) else "",
            "new_crashes": data.get("new_crashes_relevant") or [],
            "error": "",
        }
        if not ok:
            err = ""
            if isinstance(dr, dict):
                err = str(dr.get("error") or "")
            if not err and isinstance(data, dict):
                err = str(data.get("error") or "")
            if not err and isinstance(parsed, dict):
                err = str(parsed.get("error") or "")
            if not err and status == "crashed":
                err = "应用启动后崩溃"
            run_info["error"] = err or f"redeploy 失败 (rc={rc})"
            _log(f"[Run/Device] 失败：{run_info['error']}\n", "stderr")
            if isinstance(dr, dict) and dr.get("error"):
                _log(f"[Run/Device] 设备返回：{dr.get('error')}\n", "stderr")
        else:
            _log(
                f"[Run/Device] 成功：bundle={run_info['bundle_id'] or '?'} pid={run_info['pid']} "
                f"screenshots={len(shot_paths)} crashes={len(run_info['new_crashes'])}\n"
            )
            if shot_paths:
                _log(f"[Run/Device] 截屏：{shot_paths[0]}\n")
            if run_info.get("syslog"):
                _log(f"[Run/Device] 日志：{run_info['syslog']}\n")
        try:
            self.bus.publish("usb_run_started", run_info)
        except Exception:
            pass
        return ok, run_info

    def _deploy_to_sim_udid(self, sim_udid: str, out_app: str, out_ipa: str, log_lines: list[str]) -> bool:
        def _log(line: str, stream: str = "stdout") -> None:
            log_lines.append(line)
            self.bus.publish("build_log", {"line": line if line.endswith("\n") else line + "\n", "stream": stream})

        sw = self.sim_workbench
        if sw is None:
            _log("[Run] 纯 Windows 本地模式不支持远端模拟器运行；请使用 USB iOS 真机目标", "stderr")
            return False
        udid = str(sim_udid or "").strip()
        if not udid or udid.upper() == "9F85E5B9-C9B8-47F5-87A3-B6164FD8D5CB":
            _log(f"[Run/Sim] Refusing protected/empty simulator UDID: {udid}", "stderr")
            return False
        artifact = out_app if (out_app and Path(out_app).is_dir()) else out_ipa
        if not artifact:
            _log("[Run/Sim] No .app or .ipa artifact produced by build", "stderr")
            return False

        try:
            _log(f"[Run/Sim] Booting simulator {udid}…", "meta")
            open_win = getattr(sw, "open_sim_window", None)
            if callable(open_win):
                try:
                    wr = open_win({"udid": udid, "focus": True})
                    if wr and not wr.get("ok"):
                        _log(f"[Run/Sim] Local simulator window: {(wr or {}).get('error') or wr}", "stderr")
                except Exception as wexc:
                    _log(f"[Run/Sim] Local simulator window exception: {wexc}", "stderr")
            bres = sw.ensure_booted(udid, timeout_s=120.0, open_window=False)
            if not bres or not bres.get("ok"):
                _log(f"[Run/Sim] Boot failed: {(bres or {}).get('error') or bres}", "stderr")
                return False

            _log(f"[Run/Sim] Syncing & installing {artifact} → {udid}", "meta")
            ir = sw.sync_install({"app_path": artifact, "udid": udid, "clean_install": False, "timeout_s": 900})
            if not ir or not ir.get("ok"):
                _log(f"[Run/Sim] Install failed: {(ir or {}).get('error') or ir}", "stderr")
                return False
            bid = str(ir.get("bundleId") or ir.get("bundle_id") or "").strip()
            if not bid:
                import plistlib
                app_dir = Path(ir.get("appDir") or artifact)
                plist_path = app_dir / "Info.plist"
                if plist_path.is_file():
                    with open(plist_path, "rb") as f:
                        bid = str(plistlib.load(f).get("CFBundleIdentifier") or "").strip()
            if not bid:
                _log("[Run/Sim] Could not determine CFBundleIdentifier", "stderr")
                return False

            _log(f"[Run/Sim] Launching {bid} on {udid}", "meta")
            lr = sw.tool(udid, "launch", {"bundleId": bid, "waitForDebugger": False}, timeout=60.0)
            pid_val = 0
            try:
                pid_val = int((lr or {}).get("pid") or 0)
            except Exception:
                pid_val = 0
            if not lr or lr.get("ok") is not True or pid_val <= 0:
                _log(f"[Run/Sim] Launch failed: {(lr or {}).get('error') or lr}", "stderr")
                return False
            _log(f"[Run/Sim] Running {bid} (pid={pid_val}) on simulator {udid}\n")
            self.bus.publish("sim_run_started", {"udid": udid, "bundle_id": bid, "app_path": artifact})
            return True
        except Exception as exc:
            _log(f"[Run/Sim] Exception: {exc}", "stderr")
            return False

    def _deploy_and_launch(
        self,
        sdk: str,
        out_app: str,
        out_ipa: str,
        out_dmg: str,
        host: str,
        sim_lane: str,
        log_lines: list[str],
        sim_udid: str = "",
    ) -> bool:
        if sdk == "iphoneos" and out_ipa:
            ts = int(time.time())
            dev_out = XCROSS_ROOT / ".ultragamestudio" / "tests" / f"ide_dev_{ts}"
            cmd = [
                sys.executable, str(XCROSS_CLI),
                "install", "ios-device",
                "--action", "redeploy",
                "--ipa", out_ipa,
                "--out-dir", str(dev_out),
                "--duration", "8",
            ]
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            self.bus.publish("build_log", {"line": f"\n[Run/Device] $ {' '.join(cmd)}\n", "stream": "meta"})
            proc = subprocess.Popen(
                cmd,
                cwd=str(XCROSS_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                log_lines.append(line)
                self.bus.publish("build_log", {"line": line, "stream": "stdout"})
            return proc.wait() == 0

        artifact = out_dmg or out_app or out_ipa
        if artifact:
            msg = (
                f"\n[Windows Build] 已完成本地交叉编译产物：{artifact}\n"
                "[Windows Build] 当前为纯 Windows 本地模式，不连接远程 Mac 或模拟器；"
                "如需在设备运行，请通过 USB 连接 iPhone / iPad 并在顶部切换为 iOS 真机目标。\n"
            )
            log_lines.append(msg)
            self.bus.publish("build_log", {"line": msg, "stream": "meta"})
            return True

        msg = f"[Run] 未找到可交付的本地构建产物 (sdk={sdk})\n"
        log_lines.append(msg)
        self.bus.publish("build_log", {"line": msg, "stream": "stderr"})
        return False
