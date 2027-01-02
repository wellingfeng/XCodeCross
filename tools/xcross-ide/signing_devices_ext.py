from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from mac_bridge import (
    LANE_UDIDS,
    PROTECTED_UDIDS,
    assert_not_protected,
    get_bridge,
    resolve_lane_udid,
)

_ROOT = Path(os.environ.get("XCROSS_ROOT") or Path(__file__).resolve().parents[2])
_CLI = _ROOT / "tools" / "xcross-cli" / "xcross.py"
_DEPLOY = _ROOT / "tools" / "xcross-deploy"
_TEMP = _ROOT / ".ultragamestudio" / "temp"
_SYMBOLIZER = _ROOT / "toolchain" / "llvm" / "bin" / "llvm-symbolizer.exe"

_MACHO_MAGICS = {
    b"\xcf\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
}


def _json_safe(obj):
    if isinstance(obj, bytes):
        try:
            s = obj.decode("utf-8")
            if all(ch.isprintable() or ch in "\r\n\t" for ch in s):
                return s
        except UnicodeDecodeError:
            pass
        return obj.hex()
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_json_safe(v) for v in obj]
    return obj


def _extract_json(text: str):
    s = text.find("{")
    e = text.rfind("}")
    if s != -1 and e > s:
        try:
            return json.loads(text[s : e + 1])
        except Exception:
            pass
    return None


def _xcross_cli(args: list[str], timeout: int = 120) -> dict:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [sys.executable, str(_CLI), *[str(a) for a in args], "--json"]
    stdout = ""
    stderr = ""
    rc = -1
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(_ROOT),
            env=env,
        )
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        rc = proc.returncode
    except subprocess.TimeoutExpired as exc:
        raw_out = exc.stdout or ""
        raw_err = exc.stderr or ""
        stdout = raw_out.decode("utf-8", "replace") if isinstance(raw_out, bytes) else str(raw_out)
        stderr = raw_err.decode("utf-8", "replace") if isinstance(raw_err, bytes) else str(raw_err)
        parsed = _extract_json(stdout)
        out = dict(parsed) if isinstance(parsed, dict) else {}
        out["ok"] = False
        out["error"] = f"xcross CLI 超时 ({timeout}s)"
        out["raw_stdout_tail"] = stdout[-1500:]
        out["rc"] = -1
        out["stderr_tail"] = stderr[-1500:]
        return out

    parsed = _extract_json(stdout)
    if not isinstance(parsed, dict):
        for line in stdout.splitlines():
            ls = line.strip()
            idx = ls.find("{")
            if idx < 0:
                continue
            try:
                obj = json.loads(ls[idx:])
            except Exception:
                continue
            if isinstance(obj, dict):
                parsed = obj
    out = dict(parsed) if isinstance(parsed, dict) else {"ok": False, "error": "CLI 输出中未找到有效 JSON"}
    out["raw_stdout_tail"] = stdout[-1500:]
    out["rc"] = rc
    out["stderr_tail"] = stderr[-1500:]
    return out


def _cli_ok(cli: dict) -> bool:
    return bool(cli.get("ok")) and cli.get("rc", 1) == 0


def _cert_dict(cert, kind: str, path: Path, has_private_key: bool) -> dict:
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import NameOID

    cn_attrs = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    common_name = cn_attrs[0].value if cn_attrs else ""
    ou_attrs = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)
    ou = ou_attrs[0].value if ou_attrs else ""
    team_id = ou
    if not team_id:
        for attr in cert.subject:
            val = str(attr.value or "")
            if attr.oid != NameOID.COMMON_NAME and re.fullmatch(r"[A-Z0-9]{10}", val):
                team_id = val
                break
    if not team_id:
        org_attrs = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)
        team_id = org_attrs[0].value if org_attrs else ""

    nb = getattr(cert, "not_valid_before_utc", None) or cert.not_valid_before
    na = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after
    if nb.tzinfo is None:
        nb = nb.replace(tzinfo=timezone.utc)
    else:
        nb = nb.astimezone(timezone.utc)
    if na.tzinfo is None:
        na = na.replace(tzinfo=timezone.utc)
    else:
        na = na.astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    fp = cert.fingerprint(hashes.SHA1()).hex().upper()
    sha1_colon = ":".join(fp[i : i + 2] for i in range(0, len(fp), 2))
    return {
        "ok": True,
        "kind": kind,
        "path": str(path),
        "name": path.name,
        "common_name": common_name,
        "team_id": team_id,
        "subject": cert.subject.rfc4514_string(),
        "issuer": cert.issuer.rfc4514_string(),
        "serial": hex(cert.serial_number),
        "sha1": sha1_colon,
        "not_before": nb.isoformat(),
        "not_after": na.isoformat(),
        "days_left": int((na - now).days),
        "expired": bool(now > na),
        "has_private_key": bool(has_private_key),
    }


def inspect_certificate_file(path: str, password: str = "") -> dict:
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import pkcs12

    p = Path(path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"证书文件不存在: {p}")
    data = p.read_bytes()
    suf = p.suffix.lower()
    if suf in (".p12", ".pfx"):
        try:
            private_key, cert, _extra = pkcs12.load_key_and_certificates(
                data, password.encode("utf-8") if password else None
            )
        except Exception as exc:
            raise ValueError(f"P12 密码错误或文件损坏: {exc}") from exc
        if cert is None:
            raise ValueError(f"P12 密码错误或文件损坏: 文件内无证书 ({p.name})")
        return _cert_dict(cert, "p12", p, private_key is not None)
    if suf in (".cer", ".crt", ".der"):
        try:
            cert = x509.load_der_x509_certificate(data)
        except Exception:
            try:
                cert = x509.load_pem_x509_certificate(data)
            except Exception as exc:
                raise ValueError(f"无法解析证书文件 (非 DER/PEM X509): {exc}") from exc
        return _cert_dict(cert, "cer", p, False)

    try:
        private_key, cert, _extra = pkcs12.load_key_and_certificates(
            data, password.encode("utf-8") if password else None
        )
        if cert is not None:
            return _cert_dict(cert, "p12", p, private_key is not None)
    except Exception:
        pass
    try:
        cert = x509.load_der_x509_certificate(data)
    except Exception:
        cert = x509.load_pem_x509_certificate(data)
    return _cert_dict(cert, "cer", p, False)


def inspect_mobileprovision(path: str) -> dict:
    p = Path(path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"mobileprovision 文件不存在: {p}")
    data = p.read_bytes()
    starts = [i for i in (data.find(b"<?xml"), data.find(b"<plist")) if i >= 0]
    if not starts:
        raise ValueError(f"无效的 mobileprovision（未找到 plist XML 起始标记）: {p.name}")
    start = min(starts)
    end_tag = b"</plist>"
    end_idx = data.find(end_tag, start)
    if end_idx < 0:
        trimmed = data.rstrip(b"\x00 \r\n\t")
        end_idx = trimmed.find(end_tag, start)
        if end_idx < 0:
            raise ValueError(f"无效的 mobileprovision（缺少 </plist> 结束标记）: {p.name}")
    try:
        payload = plistlib.loads(data[start : end_idx + len(end_tag)])
    except Exception as exc:
        raise ValueError(f"mobileprovision plist 解析失败: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("mobileprovision payload 不是字典结构")

    ent_raw = payload.get("Entitlements") or {}
    ent = _json_safe(ent_raw) if isinstance(ent_raw, dict) else {}
    team_list = payload.get("TeamIdentifier") or []
    team_id = team_list[0] if isinstance(team_list, list) and team_list else str(team_list or "")
    team_id = str(team_id or "")
    devices = payload.get("ProvisionedDevices") or []
    if not isinstance(devices, list):
        devices = list(devices) if isinstance(devices, (tuple, set)) else [devices]

    exp = payload.get("ExpirationDate")
    now = datetime.now(timezone.utc)
    if isinstance(exp, datetime):
        exp_dt = exp.replace(tzinfo=timezone.utc) if exp.tzinfo is None else exp.astimezone(timezone.utc)
        exp_iso = exp_dt.isoformat()
        expired = bool(now > exp_dt)
    else:
        exp_iso = str(exp or "")
        expired = False
        if isinstance(exp, str) and exp.strip():
            try:
                parsed_exp = datetime.fromisoformat(exp.replace("Z", "+00:00"))
                if parsed_exp.tzinfo is None:
                    parsed_exp = parsed_exp.replace(tzinfo=timezone.utc)
                expired = bool(now > parsed_exp)
            except ValueError:
                expired = False

    created = payload.get("CreationDate")
    created_iso = created.isoformat() if isinstance(created, datetime) else str(created or "")

    app_id = str(ent.get("application-identifier", "") or "")
    if team_id and app_id.startswith(team_id + "."):
        bundle_id = app_id[len(team_id) + 1 :]
    elif "." in app_id:
        bundle_id = app_id.split(".", 1)[1]
    else:
        bundle_id = app_id

    return {
        "ok": True,
        "path": str(p),
        "name": payload.get("Name"),
        "uuid": payload.get("UUID"),
        "team_id": team_id,
        "team_name": payload.get("TeamName"),
        "app_id_name": payload.get("AppIDName"),
        "app_id": app_id,
        "bundle_id": bundle_id,
        "expiration_date": exp_iso,
        "created_at": created_iso,
        "expired": expired,
        "get_task_allow": bool(ent.get("get-task-allow", False)),
        "provisions_all_devices": bool(payload.get("ProvisionsAllDevices", False)),
        "devices": _json_safe(devices),
        "device_count": len(devices),
        "entitlements": ent,
    }

def scan_signing_assets(extra_dirs: list[str] | None = None, max_results: int = 40) -> dict:
    max_results = max(1, int(max_results))
    p12_paths: list[Path] = []
    cer_paths: list[Path] = []
    prof_paths: list[Path] = []
    seen: set[str] = set()

    def _add_file(fp: Path) -> None:
        try:
            key = str(fp.resolve()).lower()
        except OSError:
            key = str(fp).lower()
        if key in seen:
            return
        suf = fp.suffix.lower()
        if suf in (".p12", ".pfx"):
            bucket = p12_paths
        elif suf in (".cer", ".crt", ".der"):
            bucket = cer_paths
        elif suf in (".mobileprovision", ".provisionprofile"):
            bucket = prof_paths
        else:
            return
        if len(bucket) >= max_results:
            return
        seen.add(key)
        bucket.append(fp)

    xc_skip = {"toolchain", "sdks", "profiles", "build", ".git", "node_modules", "tools"}
    user_skip = {".git", "node_modules"}

    def _walk(root: Path, mode: str) -> None:
        if not root.is_dir():
            return
        stack: list[Path] = [root]
        visited_dirs = 0
        while stack:
            cur = stack.pop()
            visited_dirs += 1
            if visited_dirs > 30000:
                break
            if (
                mode != "extra"
                and len(p12_paths) >= max_results
                and len(cer_paths) >= max_results
                and len(prof_paths) >= max_results
            ):
                break
            try:
                entries = list(os.scandir(cur))
            except OSError:
                continue
            for entry in entries:
                name = entry.name
                low = name.lower()
                child = Path(entry.path)
                try:
                    if entry.is_file(follow_symlinks=False):
                        _add_file(child)
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if entry.is_symlink():
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if getattr(st, "st_file_attributes", 0) & 0x400:
                        continue
                except OSError:
                    continue
                if cur == root:
                    rel_parts = (name,)
                else:
                    try:
                        rel_parts = child.relative_to(root).parts
                    except ValueError:
                        continue
                depth = len(rel_parts)
                if mode == "extra":
                    if depth > 12:
                        continue
                elif mode == "xc":
                    if low in xc_skip and not (depth == 1 and low == ".ultragamestudio"):
                        continue
                    if rel_parts[0].lower() == ".ultragamestudio":
                        if depth == 2 and low != "temp":
                            continue
                        if depth > 6:
                            continue
                    elif depth > 4:
                        continue
                else:
                    if depth > 4 or low in user_skip:
                        continue
                stack.append(child)

    for r in (
        Path(r"C:\Users\FW\Downloads"),
        Path(r"C:\Users\FW\Documents"),
        Path(r"C:\Users\FW\Desktop"),
    ):
        _walk(r, "user")
    _walk(_ROOT, "xc")
    for d in extra_dirs or []:
        if d:
            _walk(Path(d), "extra")

    p12_out = []
    for p in p12_paths:
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        p12_out.append({"path": str(p), "name": p.name, "size": size})

    cer_out = []
    for p in cer_paths:
        try:
            cer_out.append(inspect_certificate_file(str(p)))
        except Exception:
            continue

    prof_out = []
    for p in prof_paths:
        try:
            prof_out.append(inspect_mobileprovision(str(p)))
        except Exception:
            prof_out.append({"path": str(p), "name": p.name})

    return {"ok": True, "p12": p12_out, "cer": cer_out, "profiles": prof_out}


def _password_temp_file(password: str) -> str:
    tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8")
    try:
        tmp.write(password)
        tmp.flush()
    finally:
        tmp.close()
    return tmp.name


def _remove_quiet(path: str) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def sign_resign_ipa(
    ipa_path: str,
    out_ipa: str = "",
    p12_path: str = "",
    p12_password: str = "",
    mobileprovision: str = "",
    entitlements: str = "",
    bundle_id: str = "",
    adhoc: bool = False,
) -> dict:
    ipa = Path(ipa_path).resolve()
    if out_ipa:
        out_p = Path(out_ipa).resolve()
    else:
        out_p = ipa.with_name(f"{ipa.stem}_resigned.ipa")
        try:
            if not os.access(str(out_p.parent), os.W_OK):
                out_p = _TEMP / "signed_out" / f"{ipa.stem}_resigned.ipa"
        except OSError:
            out_p = _TEMP / "signed_out" / f"{ipa.stem}_resigned.ipa"
    out_p.parent.mkdir(parents=True, exist_ok=True)

    args = ["sign", "resign-ipa", "--ipa", str(ipa), "--out", str(out_p)]
    if bundle_id:
        args += ["--bundle-id", bundle_id]
    if p12_path:
        args += ["--p12-file", str(Path(p12_path).resolve())]
    if mobileprovision:
        args += ["--mobileprovision", str(Path(mobileprovision).resolve())]
    if entitlements:
        args += ["--entitlements", str(Path(entitlements).resolve())]
    if adhoc:
        args.append("--adhoc")

    pw_file = ""
    try:
        if p12_password:
            pw_file = _password_temp_file(p12_password)
            args += ["--p12-password-file", pw_file]
        cli = _xcross_cli(args, timeout=240)
    finally:
        _remove_quiet(pw_file)

    return {
        "ok": _cli_ok(cli),
        "out_ipa": str(out_p),
        "cli": cli,
        "stderr_tail": cli.get("stderr_tail", ""),
    }


def sign_bundle(
    target: str,
    bundle_id: str = "",
    p12_path: str = "",
    p12_password: str = "",
    mobileprovision: str = "",
    entitlements: str = "",
    adhoc: bool = True,
) -> dict:
    target_p = Path(target).resolve()
    args = ["sign", "bundle", "--target", str(target_p)]
    if bundle_id:
        args += ["--bundle-id", bundle_id]
    if p12_path:
        args += ["--p12-file", str(Path(p12_path).resolve())]
    if mobileprovision:
        args += ["--mobileprovision", str(Path(mobileprovision).resolve())]
    if entitlements:
        args += ["--entitlements", str(Path(entitlements).resolve())]
    if adhoc:
        args.append("--adhoc")

    pw_file = ""
    try:
        if p12_password:
            pw_file = _password_temp_file(p12_password)
            args += ["--p12-password-file", pw_file]
        cli = _xcross_cli(args, timeout=240)
    finally:
        _remove_quiet(pw_file)

    return {"ok": _cli_ok(cli), "cli": cli, "target": str(target_p)}


def sign_inspect(target: str) -> dict:
    target_p = Path(target).resolve()
    cli = _xcross_cli(["sign", "inspect", "--target", str(target_p)], timeout=120)
    return {"ok": _cli_ok(cli), "result": cli, "target": target}


def _runtime_label(runtime_id: str) -> str:
    s = str(runtime_id or "")
    tail = s.split("SimRuntime.")[-1] if "SimRuntime." in s else s
    parts = tail.split("-")
    if len(parts) >= 2 and parts[0].isalpha():
        return f"{parts[0]} {'.'.join(parts[1:])}"
    return tail or s


def sim_list() -> dict:
    return {
        "ok": False,
        "disabled": True,
        "devices": [],
        "lanes": {},
        "protected_udids": [],
        "error": "XCodeCross IDE 运行于纯 Windows 本地模式，不连接远程 Mac 模拟器。",
    }


def sim_action(
    action: str,
    udid: str = "",
    lane: str = "",
    bundle_id: str = "",
    app_path: str = "",
    out_dir: str = "",
) -> dict:
    return {
        "ok": False,
        "disabled": True,
        "action": (action or "").strip().lower(),
        "udid": (udid or "").strip(),
        "error": "XCodeCross IDE 运行于纯 Windows 本地模式，不连接远程 Mac 模拟器。",
    }


def _legacy_sim_action_unused(
    action: str,
    udid: str = "",
    lane: str = "",
    bundle_id: str = "",
    app_path: str = "",
    out_dir: str = "",
) -> dict:
    act = (action or "").strip().lower()
    target_udid = resolve_lane_udid(lane) if lane else (udid or "").strip()

    if act not in ("list", "list_booted"):
        assert_not_protected(target_udid)
        protected_upper = {str(u).upper() for u in PROTECTED_UDIDS}
        if target_udid.upper() in protected_upper:
            raise ValueError(f"Simulator {target_udid} is protected")
        if not target_udid:
            raise ValueError("必须指定模拟器 UDID 或 lane")

    if act in ("list", "list_booted"):
        cmd = ["xcrun", "simctl", "list", "devices"]
        if act == "list_booted":
            cmd.append("booted")
        try:
            rc, out, err = get_bridge().run(cmd, timeout=45)
            return {"ok": rc == 0, "action": act, "udid": target_udid, "stdout": out.strip(), "stderr": err.strip()}
        except Exception as exc:
            return {"ok": False, "action": act, "udid": target_udid, "stdout": "", "stderr": str(exc), "error": str(exc)}

    remote_app_path = ""
    remote_png = ""
    if act in ("uninstall", "launch", "terminate", "get_container") and not bundle_id:
        raise ValueError(f"{act} 需要指定 bundle_id")

    local_app = None
    if act == "install":
        if not app_path:
            raise ValueError("install 需要指定 app_path")
        candidate = Path(app_path)
        if candidate.exists():
            if not candidate.is_dir() or candidate.suffix.lower() != ".app":
                raise ValueError(f"install 的本地 app_path 必须是 .app 目录: {app_path}")
            local_app = candidate.resolve()
        elif not app_path.startswith("/"):
            raise ValueError(f"本地 app_path 不存在且不是远端绝对路径: {app_path}")

    bridge = get_bridge()
    ok = False
    out = ""
    err = ""
    extra: dict = {}

    try:
        if act == "boot":
            rc, out, err = bridge.run(["xcrun", "simctl", "boot", target_udid], timeout=60)
            ok = rc == 0 or "already booted" in (out + err).lower()
        elif act == "shutdown":
            rc, out, err = bridge.run(["xcrun", "simctl", "shutdown", target_udid], timeout=60)
            ok = rc == 0
        elif act == "install":
            if local_app is not None:
                remote_dir = f"/Users/fengwei/Desktop/XCodeCross/tmp/ide_sim_apps/{uuid.uuid4().hex[:8]}"
                bridge.upload_path(str(local_app), remote_dir, timeout=180)
                remote_app_path = f"{remote_dir}/{local_app.name}"
            else:
                remote_app_path = app_path
            rc, out, err = bridge.run(["xcrun", "simctl", "install", target_udid, remote_app_path], timeout=180)
            ok = rc == 0
            extra["remote_app_path"] = remote_app_path
        elif act == "uninstall":
            rc, out, err = bridge.run(["xcrun", "simctl", "uninstall", target_udid, bundle_id], timeout=60)
            ok = rc == 0
        elif act == "launch":
            rc, out, err = bridge.run(["xcrun", "simctl", "launch", target_udid, bundle_id], timeout=60)
            ok = rc == 0
            m = re.search(r":\s*(\d+)", out) or re.search(r"\b(\d+)\b", out)
            extra["pid"] = int(m.group(1)) if m else None
        elif act == "terminate":
            rc, out, err = bridge.run(["xcrun", "simctl", "terminate", target_udid, bundle_id], timeout=60)
            ok = rc == 0
        elif act == "screenshot":
            remote_png = f"/tmp/xc_sim_{uuid.uuid4().hex[:8]}.png"
            rc, out, err = bridge.run(["xcrun", "simctl", "io", target_udid, "screenshot", remote_png], timeout=60)
            ok = rc == 0
            if ok:
                try:
                    png_bytes = bridge.fetch_bytes(remote_png, timeout=60)
                    save_dir = Path(out_dir).resolve() if out_dir else (_TEMP / "ide_sim_shots")
                    save_dir.mkdir(parents=True, exist_ok=True)
                    local_file = save_dir / f"{target_udid[:8]}_{int(time.time() * 1000)}.png"
                    local_file.write_bytes(png_bytes)
                    extra["local_path"] = str(local_file)
                finally:
                    try:
                        bridge.run(["rm", "-f", remote_png], timeout=15)
                    except Exception:
                        pass
        elif act == "get_container":
            rc, out, err = bridge.run(["xcrun", "simctl", "get_app_container", target_udid, bundle_id, "app"], timeout=30)
            ok = rc == 0
        else:
            raise ValueError(f"不支持的操作: {action}")
    except Exception as exc:
        return {
            "ok": False,
            "action": action,
            "udid": target_udid,
            "stdout": out.strip(),
            "stderr": err.strip(),
            "error": str(exc),
            **extra,
        }

    return {
        "ok": ok,
        "action": action,
        "udid": target_udid,
        "stdout": out.strip(),
        "stderr": err.strip(),
        **extra,
    }

def _extract_device_list(node, depth: int = 0) -> list:
    if depth > 4:
        return []
    if isinstance(node, list):
        return node
    if isinstance(node, dict):
        for key in ("devices", "data", "device_list", "udids"):
            val = node.get(key)
            if isinstance(val, list):
                return val
        for key in ("device_result", "result", "data"):
            val = node.get(key)
            if isinstance(val, (dict, list)):
                found = _extract_device_list(val, depth + 1)
                if found:
                    return found
    return []


def usb_devices() -> dict:
    cli = _xcross_cli(["install", "ios-device", "--action", "devices"], timeout=120)
    devices = _extract_device_list(cli)
    return {"ok": True, "cli": cli, "devices": devices, "raw": cli.get("raw_stdout_tail", "")}


def usb_action(
    action: str,
    udid: str = "",
    bundle_id: str = "",
    ipa_path: str = "",
    out_dir: str = "",
    auto_setup: bool = False,
) -> dict:
    allowed = {
        "devices",
        "doctor",
        "prepare",
        "install",
        "launch",
        "uninstall",
        "kill",
        "screenshot",
        "syslog",
        "crash",
        "verify-ipa",
        "redeploy",
    }
    act = (action or "").strip()
    if act not in allowed:
        raise ValueError(f"不支持的 usb_action: {action}")

    if out_dir:
        out_path = Path(out_dir).resolve()
    else:
        out_path = (_TEMP / "usb_actions" / uuid.uuid4().hex[:8]).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    args = ["install", "ios-device", "--action", act]
    if udid:
        args += ["--udid", udid]
    if auto_setup:
        args += ["--auto-setup"]
    if bundle_id:
        args += ["--bundle-id", bundle_id]
    if ipa_path:
        args += ["--ipa", str(Path(ipa_path).resolve())]
    args += ["--out-dir", str(out_path)]

    cli = _xcross_cli(args, timeout=180)
    return {"ok": _cli_ok(cli), "cli": cli, "action": act}


# ---------------------------------------------------------------------------
# iOS development signing resolver (P12 + .mobileprovision)
# ---------------------------------------------------------------------------
SIGNING_ENV_P12 = "XCROSS_IOS_P12"
SIGNING_ENV_P12_PASSWORD_FILE = "XCROSS_IOS_P12_PASSWORD_FILE"
SIGNING_ENV_MOBILEPROVISION = "XCROSS_IOS_MOBILEPROVISION"
SIGNING_ENV_BUNDLE_ID = "XCROSS_IOS_BUNDLE_ID"
SIGNING_ENV_DIR = "XCROSS_SIGNING_DIR"


def signing_search_dirs(extra_dirs: list[str] | None = None) -> list[str]:
    cands: list[Path] = []
    env_dir = os.environ.get(SIGNING_ENV_DIR, "").strip()
    if env_dir:
        cands.append(Path(env_dir))
    cands.append(_ROOT / ".ultragamestudio" / "signing")
    cands.append(_ROOT / "signing")
    for d in extra_dirs or []:
        if d:
            cands.append(Path(str(d)))
    out: list[str] = []
    seen: set[str] = set()
    for c in cands:
        try:
            rp = str(c.expanduser().resolve())
        except OSError:
            rp = str(c)
        key = rp.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(rp)
    return out


def _read_text_password(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8-sig").strip()
    except OSError:
        return ""


def _p12_password_candidates(p12_path: Path, explicit_password: str | None = None, explicit_file: str = "") -> list[tuple[str, str]]:
    """Return ordered (password, source_or_file) candidates without logging them."""
    out: list[tuple[str, str]] = []
    if explicit_password is not None:
        out.append((str(explicit_password), "explicit"))
    if explicit_file:
        fp = Path(explicit_file)
        if not fp.is_absolute():
            fp = p12_path.parent / fp
        if fp.is_file():
            out.append((_read_text_password(fp), str(fp)))
    stem = p12_path.stem
    for name in (
        f"{stem}.pass",
        f"{stem}.password",
        f"{stem}.pwd",
        f"{stem}.txt",
        "p12_password.txt",
        "p12-password.txt",
        "password.txt",
        "pass.txt",
    ):
        fp = p12_path.parent / name
        if fp.is_file():
            out.append((_read_text_password(fp), str(fp)))
    out.append(("", "empty"))
    deduped: list[tuple[str, str]] = []
    seen: set[str] = set()
    for pw, src in out:
        if pw in seen:
            continue
        seen.add(pw)
        deduped.append((pw, src))
    return deduped


def _signing_candidates(extra_dirs: list[str] | None = None) -> tuple[list[dict], list[str]]:
    """Collect declared and auto-discovered P12/profile pairs."""
    dirs = signing_search_dirs(extra_dirs)
    sets: list[dict] = []
    notes: list[str] = []

    env_p12 = os.environ.get(SIGNING_ENV_P12, "").strip()
    if env_p12:
        sets.append(
            {
                "source": "env",
                "p12": Path(env_p12),
                "password": None,
                "password_file": os.environ.get(SIGNING_ENV_P12_PASSWORD_FILE, "").strip(),
                "mobileprovision": os.environ.get(SIGNING_ENV_MOBILEPROVISION, "").strip(),
                "bundle_id": os.environ.get(SIGNING_ENV_BUNDLE_ID, "").strip(),
                "team_id": "",
            }
        )

    for d in dirs:
        dp = Path(d)
        if not dp.is_dir():
            continue
        for cfg_name in ("signing.json", "signing_config.json", "config.json"):
            cfg_path = dp / cfg_name
            if not cfg_path.is_file():
                continue
            try:
                raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            except Exception as exc:
                notes.append(f"无法解析 {cfg_path}: {exc}")
                continue
            entries = raw.get("sets") if isinstance(raw, dict) and isinstance(raw.get("sets"), list) else [raw]
            for idx, ent in enumerate(entries):
                if not isinstance(ent, dict):
                    continue
                p12_raw = str(ent.get("p12") or ent.get("p12_file") or ent.get("p12_path") or "").strip()
                prof_raw = str(
                    ent.get("mobileprovision")
                    or ent.get("provisioning_profile")
                    or ent.get("mobileprovision_path")
                    or ""
                ).strip()
                if not p12_raw:
                    continue
                p12_p = Path(p12_raw)
                if not p12_p.is_absolute():
                    p12_p = dp / p12_p
                prof_p = ""
                if prof_raw:
                    cand_prof = Path(prof_raw)
                    if not cand_prof.is_absolute():
                        cand_prof = dp / cand_prof
                    prof_p = str(cand_prof)
                pw_file = str(ent.get("p12_password_file") or ent.get("password_file") or "").strip()
                if pw_file:
                    wf = Path(pw_file)
                    if not wf.is_absolute():
                        wf = dp / wf
                    pw_file = str(wf)
                sets.append(
                    {
                        "source": f"config:{cfg_path.name}#{idx + 1}",
                        "p12": p12_p,
                        "password": ent.get("p12_password") if ent.get("p12_password") is not None else ent.get("password"),
                        "password_file": pw_file,
                        "mobileprovision": prof_p,
                        "bundle_id": str(ent.get("bundle_id") or "").strip(),
                        "team_id": str(ent.get("team_id") or "").strip(),
                    }
                )

        # Auto-discovery: every *.p12 / *.pfx paired with every profile in the same directory.
        try:
            entries = sorted(dp.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        p12s = [p for p in entries if p.is_file() and p.suffix.lower() in (".p12", ".pfx")]
        profs = [p for p in entries if p.is_file() and p.suffix.lower() in (".mobileprovision", ".provisionprofile")]
        for p12 in p12s:
            for prof in profs:
                sets.append(
                    {
                        "source": f"dir:{dp}",
                        "p12": p12,
                        "password": None,
                        "password_file": "",
                        "mobileprovision": str(prof),
                        "bundle_id": "",
                        "team_id": "",
                    }
                )
        if p12s and not profs:
            for p12 in p12s:
                sets.append(
                    {
                        "source": f"dir:{dp}",
                        "p12": p12,
                        "password": None,
                        "password_file": "",
                        "mobileprovision": "",
                        "bundle_id": "",
                        "team_id": "",
                    }
                )
        elif profs and not p12s:
            sets.append(
                {
                    "source": f"dir:{dp}",
                    "p12": None,
                    "password": None,
                    "password_file": "",
                    "mobileprovision": str(profs[0]),
                    "bundle_id": "",
                    "team_id": "",
                }
            )
    return sets, notes


def _bundle_matches(profile_bundle_id: str, requested: str) -> tuple[bool, str]:
    pb = (profile_bundle_id or "").strip()
    rq = (requested or "").strip()
    if not pb:
        return True, rq
    if pb.endswith("*"):
        prefix = pb[:-1]
        if rq:
            return rq.startswith(prefix), rq
        return True, ""
    if rq:
        return rq == pb, rq
    return True, pb


def resolve_ios_signing(
    udid: str = "",
    bundle_id: str = "",
    p12_path: str = "",
    p12_password: str | None = None,
    p12_password_file: str = "",
    mobileprovision: str = "",
    extra_dirs: list[str] | None = None,
) -> dict:
    """Resolve a usable Apple Development signing set for a device/bundle id.

    The returned dict may contain the P12 password for internal signing use;
    callers exposing HTTP data must use `public_signing_info()`.
    """
    dirs = signing_search_dirs(extra_dirs)
    notes: list[str] = []
    if p12_path:
        sets = [
            {
                "source": "request",
                "p12": Path(p12_path),
                "password": p12_password,
                "password_file": p12_password_file,
                "mobileprovision": mobileprovision,
                "bundle_id": bundle_id,
                "team_id": "",
            }
        ]
        if not mobileprovision:
            # fall back to profiles discovered in signing dirs
            extra_sets, extra_notes = _signing_candidates(extra_dirs)
            notes.extend(extra_notes)
            profs = [s.get("mobileprovision") for s in extra_sets if s.get("mobileprovision")]
            for pr in dict.fromkeys(profs):
                sets.append({**sets[0], "mobileprovision": pr, "source": "request+discovered"})
    else:
        sets, extra_notes = _signing_candidates(extra_dirs)
        notes.extend(extra_notes)

    searched = dirs

    def _plumesign_fallback_status() -> dict:
        try:
            import plumesign_ext as ps

            return ps.plumesign_status()
        except Exception:
            return {"installed": False, "logged_in": False}

    def _make_plumesign_ok(ps_st: dict) -> dict:
        team = str(ps_st.get("team_id") or "")
        email = str(ps_st.get("selected_email") or "")
        req_b = (bundle_id or "").strip()
        eff_b = req_b
        if req_b and team and not req_b.endswith("." + team):
            eff_b = f"{req_b}.{team}"
        return {
            "ok": True,
            "code": "OK",
            "mode": "plumesign",
            "signing_mode": "plumesign",
            "source": "plumesign",
            "apple_id": email,
            "first_name": str(ps_st.get("first_name") or ""),
            "team_id": team,
            "bundle_id": eff_b,
            "requested_bundle_id": req_b,
            "profile_name": "免费 Apple ID 自动签名 (plumesign · 7天自动续签)",
            "profile_expired": False,
            "get_task_allow": True,
            "device_registered": True,
            "auto_register_device": True,
            "plumesign_available": True,
            "plumesign_logged_in": True,
            "plumesign_path": str(ps_st.get("plumesign_path") or ""),
            "warnings": [],
            "searched": searched,
            "notes": notes,
        }

    if not sets:
        ps_st = _plumesign_fallback_status() if not p12_path else {"installed": False, "logged_in": False}
        if ps_st.get("logged_in"):
            return _make_plumesign_ok(ps_st)
        ps_avail = bool(ps_st.get("installed"))
        hint = (
            "可在「iOS 签名配置」中直接登录免费 Apple ID（0元 · plumesign 一键自动签装与续签），"
            "或把 developer.p12、密码文件（developer.pass）和 development.mobileprovision 放入 "
            f"{searched[0] if searched else _ROOT / '.ultragamestudio' / 'signing'}。"
            if ps_avail
            else (
                "把 developer.p12、密码文件（developer.pass）和 development.mobileprovision 放入 "
                f"{searched[0] if searched else _ROOT / '.ultragamestudio' / 'signing'}，"
                "或在同目录放置 signing.json 指定路径；也可设置环境变量 XCROSS_SIGNING_DIR。"
            )
        )
        return {
            "ok": False,
            "code": "NO_SIGNING_ASSETS",
            "mode": "none",
            "error": "未找到 iOS 开发签名材料（未登录免费 Apple ID，且未配置 .p12 与 .mobileprovision）。"
            if ps_avail
            else "未找到 iOS 开发签名材料（.p12 与 .mobileprovision）。",
            "hint": hint,
            "plumesign_available": ps_avail,
            "plumesign_logged_in": False,
            "plumesign_path": str(ps_st.get("plumesign_path") or ""),
            "searched": searched,
            "notes": notes,
        }

    failures: list[dict] = []
    best: dict | None = None
    best_score = -1
    seen_sets: set[tuple[str, str, str]] = set()
    device_udid = (udid or "").strip().upper()

    for s in sets:
        p12 = s.get("p12")
        prof_raw = s.get("mobileprovision") or ""
        key = (str(p12 or "").lower(), str(prof_raw).lower(), str(s.get("source", "")))
        if key in seen_sets:
            continue
        seen_sets.add(key)
        if not p12:
            failures.append({"source": s.get("source"), "reason": "missing_p12", "profile": prof_raw})
            continue
        p12p = Path(str(p12))
        if not p12p.is_file():
            failures.append({"source": s.get("source"), "reason": "p12_not_found", "p12": str(p12p)})
            continue
        cert_info: dict | None = None
        used_pw = ""
        if s.get("password") is not None or s.get("password_file"):
            pw_cands = _p12_password_candidates(p12p, s.get("password"), str(s.get("password_file") or ""))
        else:
            pw_cands = _p12_password_candidates(p12p)
        for pw, _src in pw_cands:
            try:
                cert_info = inspect_certificate_file(str(p12p), password=pw)
                if cert_info and cert_info.get("has_private_key"):
                    used_pw = pw
                    break
            except Exception:
                cert_info = None
        if not cert_info or not cert_info.get("has_private_key"):
            failures.append(
                {
                    "source": s.get("source"),
                    "reason": "p12_unreadable_or_no_private_key",
                    "p12": str(p12p),
                    "error": "P12 密码错误、文件损坏或不包含私钥",
                }
            )
            continue

        prof_list = [prof_raw] if prof_raw else []
        if not prof_list:
            failures.append({"source": s.get("source"), "reason": "missing_mobileprovision", "p12": str(p12p)})
            continue

        for prof_path in prof_list:
            pp = Path(str(prof_path))
            if not pp.is_file():
                failures.append({"source": s.get("source"), "reason": "mobileprovision_not_found", "profile": str(pp)})
                continue
            try:
                prof = inspect_mobileprovision(str(pp))
            except Exception as exc:
                failures.append(
                    {
                        "source": s.get("source"),
                        "reason": "mobileprovision_invalid",
                        "profile": str(pp),
                        "error": str(exc),
                    }
                )
                continue

            reasons: list[str] = []
            warnings: list[str] = []
            if prof.get("expired"):
                reasons.append("profile_expired")
            prof_team = str(prof.get("team_id") or "")
            cert_team = str(cert_info.get("team_id") or "")
            if prof_team and cert_team and prof_team != cert_team:
                reasons.append(f"team_mismatch({cert_team}!={prof_team})")
            declared_team = str(s.get("team_id") or "")
            if declared_team and prof_team and declared_team != prof_team:
                reasons.append(f"team_filter_mismatch({declared_team})")
            devices_upper = {str(x).upper() for x in (prof.get("devices") or [])}
            provision_all = bool(prof.get("provisions_all_devices"))
            if device_udid and not provision_all and device_udid not in devices_upper:
                reasons.append("device_not_registered")
            if not prof.get("get_task_allow"):
                warnings.append("描述文件未启用 get-task-allow，无法附加调试器")
            req_bundle = (s.get("bundle_id") or bundle_id or "").strip()
            bmatch, effective_bundle = _bundle_matches(str(prof.get("bundle_id") or ""), req_bundle)
            if not bmatch:
                reasons.append(f"bundle_id_mismatch({effective_bundle}!={req_bundle})")

            if reasons:
                failures.append(
                    {
                        "source": s.get("source"),
                        "p12": str(p12p),
                        "profile": str(pp),
                        "reasons": reasons,
                        "profile_name": prof.get("name"),
                        "profile_uuid": prof.get("uuid"),
                        "profile_expired": prof.get("expired"),
                        "device_count": prof.get("device_count"),
                        "team_id": prof_team,
                    }
                )
                continue

            score = 10
            if prof.get("get_task_allow"):
                score += 5
            if effective_bundle and req_bundle and effective_bundle == req_bundle:
                score += 3
            try:
                score += min(int(prof.get("days_left") or 0), 60) // 10
            except Exception:
                pass
            candidate = {
                "ok": True,
                "code": "OK",
                "mode": "p12",
                "signing_mode": "p12",
                "source": s.get("source"),
                "p12_file": str(p12p),
                "p12_password": used_pw,
                "p12_password_file": str(s.get("password_file") or ""),
                "mobileprovision": str(pp),
                "team_id": prof_team or cert_team,
                "bundle_id": effective_bundle,
                "requested_bundle_id": req_bundle,
                "profile_bundle_id": str(prof.get("bundle_id") or ""),
                "profile_name": prof.get("name"),
                "profile_uuid": prof.get("uuid"),
                "profile_expiration": prof.get("expiration_date"),
                "profile_expired": bool(prof.get("expired")),
                "get_task_allow": bool(prof.get("get_task_allow")),
                "device_registered": bool(provision_all or (device_udid and device_udid in devices_upper)),
                "profile": prof,
                "cert": {k: v for k, v in cert_info.items() if k != "path"},
                "warnings": warnings,
                "searched": searched,
                "notes": notes,
                "failures": failures,
            }
            if score > best_score:
                best = candidate
                best_score = score

    if best is not None:
        return best

    if not p12_path:
        ps_st = _plumesign_fallback_status()
        if ps_st.get("logged_in"):
            out_ps = _make_plumesign_ok(ps_st)
            out_ps["p12_failures"] = failures[:10]
            return out_ps

    # Summarize failure codes for a concise actionable error
    codes: list[str] = []
    for f in failures:
        for r in f.get("reasons") or [f.get("reason") or "unknown"]:
            code = str(r).split("(", 1)[0]
            if code not in codes:
                codes.append(code)
    if "device_not_registered" in codes:
        err = f"目标设备 {udid or '(未指定)'} 未包含在可用的 .mobileprovision 中。"
        hint = "请在 Apple Developer / Xcode / Sideloadly 中把此 iPad UDID 注册到描述文件（免费个人团队需通过 Sideloadly 或连接 Mac 的 Xcode 注册）。"
        code = "DEVICE_NOT_REGISTERED"
    elif "profile_expired" in codes:
        err = "找到的 .mobileprovision 已过期。"
        hint = "请重新生成或续签开发描述文件后放入签名目录。"
        code = "PROFILE_EXPIRED"
    elif any(c.startswith("team_mismatch") for c in codes):
        err = "P12 证书团队与描述文件 Team ID 不一致。"
        hint = "请使用同一开发团队的证书与描述文件。"
        code = "TEAM_MISMATCH"
    elif any(c.startswith("bundle_id_mismatch") for c in codes):
        err = f"描述文件的 App ID 与目标 Bundle ID（{bundle_id or '项目默认值'}）不匹配。"
        hint = "使用通配符描述文件，或把 signing.json 的 bundle_id 设为描述文件中的精确 App ID。"
        code = "BUNDLE_MISMATCH"
    elif "missing_mobileprovision" in codes or "mobileprovision_not_found" in codes:
        err = "找到 .p12，但缺少对应的 .mobileprovision。"
        hint = f"请把开发描述文件放入签名目录：{searched[0] if searched else ''}。"
        code = "NO_MOBILEPROVISION"
    elif "p12_unreadable_or_no_private_key" in codes:
        err = "找到 .p12，但密码错误、文件损坏或不包含私钥。"
        hint = "把密码写入同名 .pass 文件（如 developer.pass），或用 signing.json 的 p12_password_file 指定。"
        code = "P12_UNREADABLE"
    else:
        err = "未找到与目标设备匹配的可用 iOS 开发签名。"
        hint = f"请检查签名目录 {searched[0] if searched else ''} 中的 .p12 / .mobileprovision。"
        code = "NO_USABLE_SIGNING"
    return {
        "ok": False,
        "code": code,
        "error": err,
        "hint": hint,
        "searched": searched,
        "notes": notes,
        "failures": failures[:20],
        "reasons": codes,
    }


def public_signing_info(res: dict) -> dict:
    if not isinstance(res, dict):
        return {"ok": False, "error": "invalid signing result"}
    out = {k: v for k, v in res.items() if k not in ("p12_password", "p12_password_file")}
    out.pop("failures", None)
    prof = out.get("profile")
    if isinstance(prof, dict) and isinstance(prof.get("devices"), list) and len(prof["devices"]) > 8:
        out["profile"] = {**prof, "devices": prof["devices"][:8] + ["…"]}
    return out


def normalize_p12_for_rcodesign(p12_path: str, password: str, out_path: str) -> str:
    """Re-encode a PKCS#12 bundle into the legacy 3DES/SHA1 form rcodesign 0.29 accepts.

    OpenSSL 3 / recent `cryptography` default to PBES2 AES-256, which rcodesign
    0.29 cannot decrypt ("incorrect password given when decrypting PFX data").
    """
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.serialization import pkcs12

    src = Path(p12_path)
    data = src.read_bytes()
    pw_bytes = password.encode("utf-8") if password else None
    key, cert, extra = pkcs12.load_key_and_certificates(data, pw_bytes)
    if key is None or cert is None:
        raise ValueError("P12 中缺少私钥或证书")
    enc = (
        serialization.PrivateFormat.PKCS12.encryption_builder()
        .key_cert_algorithm(pkcs12.PBES.PBESv1SHA1And3KeyTripleDESCBC)
        .hmac_hash(hashes.SHA1())
        .kdf_rounds(2048)
        .build(password.encode("utf-8"))
    )
    out = pkcs12.serialize_key_and_certificates(
        src.stem.encode("utf-8", "replace")[:32],
        key,
        cert,
        list(extra) if extra else None,
        enc,
    )
    dst = Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(out)
    return str(dst)


def list_crashes(process_name: str = "", limit: int = 20) -> dict:
    """Scan local Windows directories for .ips / .crash reports (e.g. pulled from USB iOS devices)."""
    lim = max(1, int(limit))
    search_roots = [
        _ROOT / ".ultragamestudio" / "tests",
        _TEMP / "ide_crashes",
        _ROOT / "captures",
    ]
    found: list[tuple[float, int, str, str]] = []
    seen: set[str] = set()
    for root in search_roots:
        if not root.is_dir():
            continue
        for ext in ("*.ips", "*.crash"):
            try:
                for p in root.rglob(ext):
                    if not p.is_file():
                        continue
                    key = str(p.resolve()).lower()
                    if key in seen:
                        continue
                    seen.add(key)
                    try:
                        st = p.stat()
                        found.append((st.st_mtime, int(st.st_size), str(p.resolve()), p.name))
                    except OSError:
                        pass
            except OSError:
                continue

    found.sort(key=lambda x: x[0], reverse=True)
    clean_rows = [
        {"name": n, "path": p, "local_ips": p, "mtime": m, "size": s}
        for m, s, p, n in found[:200]
    ]

    if process_name:
        pn_low = process_name.lower()
        matched = [
            c for c in clean_rows
            if str(c["name"]).startswith(process_name + "-") or pn_low in str(c["name"]).lower()
        ]
        if matched:
            return {"ok": True, "crashes": matched[:lim], "filtered": True}
        return {
            "ok": True,
            "crashes": clean_rows[:lim],
            "filtered": False,
            "note": f"本地未找到匹配 '{process_name}' 的崩溃报告，已返回最近的本地崩溃文件",
        }

    return {"ok": True, "crashes": clean_rows[:lim], "filtered": False}


def _supplement_unresolved_frames(sym_dict: dict, fallback_sym_paths: list[Path] | None = None) -> None:
    if not _SYMBOLIZER.is_file():
        return
    matched = sym_dict.get("matched_symbols") or []
    bin_by_image: dict[str, tuple[str, int]] = {}
    for m in matched:
        if not isinstance(m, dict):
            continue
        img_name = m.get("image_name")
        local_bin = m.get("local_binary")
        if not img_name or not local_bin:
            continue
        try:
            text_vm = int(str(m.get("text_vmaddr") or "0"), 0)
        except ValueError:
            continue
        bin_by_image[str(img_name)] = (str(local_bin), text_vm)
    for sp in fallback_sym_paths or []:
        if sp.is_file() and sp.name not in bin_by_image:
            bin_by_image[sp.name] = (str(sp), 0x100000000)

    groups: dict[str, list[tuple[dict, int]]] = {}
    for th in sym_dict.get("threads") or []:
        for fr in th.get("frames") or []:
            if fr.get("source_file") and fr.get("source_line"):
                continue
            img_name = str(fr.get("image") or "")
            if img_name not in bin_by_image or fr.get("image_offset") is None:
                continue
            binary, text_vm = bin_by_image[img_name]
            try:
                qaddr = text_vm + int(fr["image_offset"])
            except (TypeError, ValueError):
                continue
            groups.setdefault(binary, []).append((fr, qaddr))

    for binary, items in list(groups.items())[:16]:
        batch = items[:128]
        hex_lines = "".join(f"0x{a:x}\n" for _, a in batch)
        try:
            res = subprocess.run(
                [
                    str(_SYMBOLIZER),
                    "--output-style=JSON",
                    "--demangle",
                    "--inlining=false",
                    f"--obj={binary}",
                ],
                input=hex_lines,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
        except Exception:
            continue
        if res.returncode != 0:
            continue
        parsed_rows = []
        for line in (res.stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                parsed_rows.append(json.loads(line))
            except Exception:
                parsed_rows.append({})
        for i, (fr, _addr) in enumerate(batch):
            if i >= len(parsed_rows):
                break
            syms = parsed_rows[i].get("Symbol") or []
            if not syms or not isinstance(syms[0], dict):
                continue
            s0 = syms[0]
            fn = s0.get("FunctionName")
            src = s0.get("FileName")
            ln = s0.get("Line")
            if fn and fn != "??":
                fr["symbol"] = fn
            if src and src != "??" and not fr.get("source_file"):
                fr["source_file"] = src
            if ln and not fr.get("source_line"):
                fr["source_line"] = ln


def _build_source_index(project_dir: Path) -> dict[str, list[Path]]:
    exts = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".m", ".mm", ".swift", ".metal", ".inl"}
    skip = {"build", ".git", "node_modules", "deriveddata", "intermediates", "sdks", "toolchain", "binaries"}
    idx: dict[str, list[Path]] = {}
    count = 0
    for dirpath, dirnames, filenames in os.walk(project_dir, followlinks=False):
        dirnames[:] = [d for d in dirnames if d.lower() not in skip and not d.startswith(".")]
        for fn in filenames:
            if Path(fn).suffix.lower() not in exts:
                continue
            fp = Path(dirpath) / fn
            idx.setdefault(fn.lower(), []).append(fp)
            count += 1
            if count >= 40000:
                return idx
    return idx


def _find_local_file(file_path: str, src_index: dict[str, list[Path]]) -> str:
    if not file_path:
        return ""
    norm = file_path.replace("\\", "/")
    if Path(file_path).is_file():
        try:
            return str(Path(file_path).resolve())
        except OSError:
            return file_path
    base = norm.rsplit("/", 1)[-1].lower()
    candidates = src_index.get(base) or []
    if not candidates:
        return ""
    if len(candidates) == 1:
        return str(candidates[0].resolve())
    parts = [p.lower() for p in norm.split("/") if p]
    for suffix_len in (3, 2):
        if len(parts) >= suffix_len:
            suffix = "/" + "/".join(parts[-suffix_len:])
            for cand in candidates:
                cand_norm = str(cand).replace("\\", "/").lower()
                if cand_norm.endswith(suffix):
                    return str(cand.resolve())
    return str(candidates[0].resolve())


def _collect_symbol_paths(symbol_paths, local_symbols_dir: str, process_name: str) -> list[Path]:
    sym_paths: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        try:
            if not p.exists():
                return
            key = str(p.resolve()).lower()
            resolved = p.resolve()
        except OSError:
            return
        if key not in seen and len(sym_paths) < 64:
            seen.add(key)
            sym_paths.append(resolved)

    for s in symbol_paths or []:
        if s:
            _add(Path(s))

    if local_symbols_dir:
        d = Path(local_symbols_dir)
        if d.is_file():
            _add(d)
        elif d.is_dir():
            try:
                pattern = f"{process_name}.dSYM/Contents/Resources/DWARF/*" if process_name else "*.dSYM/Contents/Resources/DWARF/*"
                for dw in sorted(d.rglob(pattern)):
                    if dw.is_file():
                        _add(dw)
            except OSError:
                pass
            if process_name:
                try:
                    for cand in sorted(d.rglob(process_name)):
                        if not cand.is_file():
                            continue
                        try:
                            with open(cand, "rb") as fh:
                                magic = fh.read(4)
                        except OSError:
                            continue
                        if magic in _MACHO_MAGICS:
                            _add(cand)
                except OSError:
                    pass
    return sym_paths


def _fallback_symbol_dict(ips_file: Path, report: dict, sym_err: str) -> dict:
    used_images = report.get("used_images") or []
    raw_threads = report.get("threads") or []
    fault_idx = report.get("faulting_thread")
    if isinstance(fault_idx, int) and 0 <= fault_idx < len(raw_threads):
        sel = [fault_idx]
    elif raw_threads:
        sel = [0]
    else:
        sel = []
    threads_out = []
    for ti in sel:
        th = raw_threads[ti]
        fr_out = []
        for fi, fr in enumerate(th.get("frames") or []):
            img_idx = fr.get("imageIndex")
            img_name = (
                used_images[img_idx].get("name", "?")
                if isinstance(img_idx, int) and 0 <= img_idx < len(used_images) and isinstance(used_images[img_idx], dict)
                else "?"
            )
            img_off = fr.get("imageOffset", 0)
            sym = fr.get("symbol") or (f"+0x{int(img_off):x}" if isinstance(img_off, int) else str(img_off))
            fr_out.append(
                {
                    "index": fi,
                    "image": img_name,
                    "image_offset": img_off,
                    "symbol": sym,
                    "source_file": fr.get("sourceFile"),
                    "source_line": fr.get("sourceLine"),
                }
            )
        threads_out.append(
            {
                "thread_index": ti,
                "name": th.get("name") or th.get("queue") or f"Thread {ti}",
                "triggered": ti == fault_idx,
                "frames": fr_out,
            }
        )
    return {
        "file": str(ips_file),
        "name": ips_file.name,
        "is_jetsam": bool(report.get("is_jetsam", False)),
        "bug_type": report.get("bug_type", ""),
        "app_name": report.get("app_name"),
        "bundle_id": report.get("bundle_id"),
        "os_version": report.get("os_version"),
        "exception": report.get("exception") or {},
        "termination": report.get("termination") or {},
        "faulting_thread": fault_idx,
        "matched_symbols": [],
        "threads": threads_out,
        "fallback_error": sym_err[:300],
    }


def fetch_and_symbolicate_crash(
    remote_path: str = "",
    local_ips: str = "",
    process_name: str = "",
    symbol_paths: list[str] | None = None,
    local_symbols_dir: str = "",
    project_dir: str = "",
) -> dict:
    if str(_DEPLOY) not in sys.path:
        sys.path.insert(0, str(_DEPLOY))
    from xcross_device.symbolizer import parse_ips_file, symbolicate_ips

    cand_path = local_ips or remote_path
    if cand_path and Path(cand_path).is_file():
        ips_file = Path(cand_path).resolve()
    else:
        raise ValueError("必须提供本地已存在的 .ips / .crash 文件路径（纯 Windows 本地模式不连接远程 Mac）")

    sym_paths = _collect_symbol_paths(symbol_paths, local_symbols_dir, process_name)

    report: dict = {}
    try:
        report = parse_ips_file(ips_file)
    except Exception:
        report = {}

    sym_dict = None
    sym_err = ""
    sym_tool = _SYMBOLIZER if _SYMBOLIZER.is_file() else None
    try:
        sym_dict = symbolicate_ips(ips_file, symbol_paths=sym_paths, symbolizer_path=sym_tool)
    except Exception as exc1:
        try:
            sym_dict = symbolicate_ips(ips_file, symbol_paths=sym_paths)
        except Exception as exc2:
            sym_err = f"{exc1}; {exc2}"
            sym_dict = None

    if not isinstance(sym_dict, dict):
        if not report:
            return {
                "ok": False,
                "error": f"无法解析 .ips 崩溃文件: {sym_err}",
                "local_ips": str(ips_file),
                "symbolicated": {},
                "frames": [],
                "text": f"无法解析 .ips: {sym_err}",
                "symbol_paths_used": [str(p) for p in sym_paths],
            }
        sym_dict = _fallback_symbol_dict(ips_file, report, sym_err)
    elif not sym_dict.get("is_jetsam") and not sym_dict.get("threads") and report.get("threads"):
        sym_dict = _fallback_symbol_dict(ips_file, report, "no symbolized threads returned")

    try:
        _supplement_unresolved_frames(sym_dict, fallback_sym_paths=sym_paths)
    except Exception:
        pass

    sym_dict_json_safe = _json_safe(sym_dict)
    image_bases: dict[str, int] = {}
    for img in report.get("used_images") or []:
        if isinstance(img, dict) and img.get("name") and img.get("base") is not None:
            try:
                image_bases[str(img["name"])] = int(img["base"])
            except (TypeError, ValueError):
                pass

    src_index: dict[str, list[Path]] = {}
    if project_dir:
        proj_p = Path(project_dir)
        if proj_p.is_dir():
            try:
                src_index = _build_source_index(proj_p)
            except Exception:
                src_index = {}

    frames: list[dict] = []
    lines: list[str] = []
    if sym_dict_json_safe.get("is_jetsam"):
        text = str(sym_dict_json_safe.get("text_summary") or "[Jetsam OOM] " + str(sym_dict_json_safe.get("name") or ""))
        return {
            "ok": True,
            "local_ips": str(ips_file),
            "symbolicated": sym_dict_json_safe,
            "frames": frames,
            "text": text,
            "symbol_paths_used": [str(p) for p in sym_paths],
        }

    lines.append(
        f"Crash: {sym_dict_json_safe.get('name') or ips_file.name} | "
        f"App: {sym_dict_json_safe.get('app_name')} ({sym_dict_json_safe.get('bundle_id')}) | "
        f"OS: {sym_dict_json_safe.get('os_version')}"
    )
    exc = sym_dict_json_safe.get("exception") or {}
    if exc:
        lines.append(f"Exception: {exc.get('type')} / {exc.get('signal')} ({exc.get('subtype', '')})")
    term = sym_dict_json_safe.get("termination") or {}
    if term:
        lines.append(f"Termination: {term.get('namespace')} code={term.get('code')} indicator={term.get('indicator', '')}")
    lines.append(f"Faulting Thread: {sym_dict_json_safe.get('faulting_thread')}")
    matched_syms = sym_dict_json_safe.get("matched_symbols") or []
    if matched_syms:
        lines.append(f"Matched Symbol Images: {len(matched_syms)}")

    for th in sym_dict_json_safe.get("threads") or []:
        t_idx = th.get("thread_index")
        t_name = th.get("name") or f"Thread {t_idx}"
        tag = " [CRASHED]" if th.get("triggered") else ""
        lines.append(f"\n--- Thread {t_idx} ({t_name}){tag} ---")
        for fr in th.get("frames") or []:
            f_idx = fr.get("index")
            img_name = str(fr.get("image") or "?")
            img_off = fr.get("image_offset")
            if fr.get("address"):
                addr_str = str(fr["address"])
            elif img_off is not None and img_name in image_bases:
                addr_str = hex(image_bases[img_name] + int(img_off))
            elif img_off is not None:
                try:
                    addr_str = hex(int(img_off))
                except (TypeError, ValueError):
                    addr_str = str(img_off)
            else:
                addr_str = ""
            symbol = str(fr.get("symbol") or "")
            src_file = str(fr.get("source_file") or fr.get("file") or "")
            src_line = fr.get("source_line")
            if src_line is None:
                src_line = fr.get("line")
            loc = f" ({src_file}:{src_line})" if src_file and src_line else ""

            item = {
                "index": f_idx,
                "thread": t_idx,
                "thread_name": t_name,
                "triggered": bool(th.get("triggered")),
                "symbol": symbol,
                "function": symbol,
                "image": img_name,
                "address": addr_str,
                "image_offset": img_off,
                "file": src_file,
                "line": src_line,
            }
            if src_index and src_file:
                local_file = _find_local_file(src_file, src_index)
                if local_file:
                    item["local_file"] = local_file
            frames.append(item)
            lines.append(f"  #{str(f_idx):<2s} {img_name:<24s} {addr_str}  {symbol}{loc}")

    sym_count = sum(
        1 for fr in frames
        if (fr.get("file") and fr.get("line"))
        or (fr.get("symbol") and not str(fr.get("symbol")).startswith("+0x") and fr.get("symbol") != "<unknown>")
    )
    src_sym_count = sum(1 for fr in frames if fr.get("file") and fr.get("line"))
    exc_type = exc.get("type") or ""
    exc_sig = exc.get("signal") or ""
    exc_display = f"{exc_type} ({exc_sig})" if (exc_type and exc_sig) else (exc_type or exc_sig or "Crash Report")
    app_nm = sym_dict_json_safe.get("app_name") or process_name or ips_file.stem.split("-")[0]

    return {
        "ok": True,
        "local_ips": str(ips_file),
        "process": app_nm,
        "process_name": app_nm,
        "app_name": app_nm,
        "bundle_id": sym_dict_json_safe.get("bundle_id") or "",
        "os_version": sym_dict_json_safe.get("os_version") or "",
        "exception_type": exc_display,
        "exception": exc,
        "symbolicated_count": sym_count,
        "source_symbolicated_count": src_sym_count,
        "matched_symbols": matched_syms,
        "symbolicated": sym_dict_json_safe,
        "frames": frames,
        "text": "\n".join(lines),
        "symbol_paths_used": [str(p) for p in sym_paths],
    }
