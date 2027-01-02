#!/usr/bin/env python3
"""Unit tests for XCodeCross IDE USB device detection + iOS development signing wiring."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
IDE_DIR = ROOT / "tools" / "xcross-ide"
if str(IDE_DIR) not in sys.path:
    sys.path.insert(0, str(IDE_DIR))

import build_manager as bm_mod  # noqa: E402
import ide_extensions as ext_mod  # noqa: E402
import signing_devices_ext as sd  # noqa: E402
import usb_monitor as um_mod  # noqa: E402

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    HAVE_CRYPTO = True
except Exception:  # pragma: no cover
    HAVE_CRYPTO = False

DEVICE_UDID = "00008130-TEST-DEVICE-0001"
TEAM_ID = "ABCDE12345"


def _profile_xml(
    *,
    team_id: str = TEAM_ID,
    bundle_id: str = "*",
    devices: list[str] | None = None,
    expired: bool = False,
    get_task_allow: bool = True,
) -> bytes:
    exp = datetime(2020, 1, 1, tzinfo=timezone.utc) if expired else datetime(2030, 1, 1, tzinfo=timezone.utc)
    dev_xml = "".join(f"<string>{d}</string>" for d in (devices or []))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Name</key><string>IDE Test Profile</string>
<key>UUID</key><string>11111111-2222-3333-4444-555555555555</string>
<key>TeamIdentifier</key><array><string>{team_id}</string></array>
<key>ProvisionedDevices</key><array>{dev_xml}</array>
<key>ExpirationDate</key><date>{exp.isoformat().replace("+00:00", "Z")}</date>
<key>CreationDate</key><date>2026-01-01T00:00:00Z</date>
<key>Entitlements</key><dict>
  <key>application-identifier</key><string>{team_id}.{bundle_id}</string>
  <key>get-task-allow</key><{'true' if get_task_allow else 'false'}/>
</dict>
</dict></plist>""".encode("utf-8")


def _make_p12(password: str = "secret123") -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, f"Apple Development: Test ({TEAM_ID})"),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, TEAM_ID),
        ]
    )
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=300))
        .sign(key, hashes.SHA256())
    )
    return pkcs12.serialize_key_and_certificates(
        b"test", key, cert, None, serialization.BestAvailableEncryption(password.encode())
    )


def _make_signing_dir(root: Path, *, profile_kwargs: dict | None = None, password: str = "secret123") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "developer.p12").write_bytes(_make_p12(password))
    (root / "developer.pass").write_text(password, encoding="utf-8")
    (root / "development.mobileprovision").write_bytes(
        _profile_xml(**(profile_kwargs or {"devices": [DEVICE_UDID]}))
    )
    return root


@unittest.skipUnless(HAVE_CRYPTO, "cryptography not installed")
class SigningResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.sign_dir = _make_signing_dir(self.root / "signing")
        self.env_patch = mock.patch.dict(
            os.environ,
            {"XCROSS_SIGNING_DIR": str(self.sign_dir), "XCROSS_PLUMESIGN_DISABLE": "1"},
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.td.cleanup()

    def test_resolve_ok_and_public_hides_password(self) -> None:
        res = sd.resolve_ios_signing(udid=DEVICE_UDID, bundle_id="com.example.app")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["team_id"], TEAM_ID)
        self.assertEqual(res["bundle_id"], "com.example.app")
        self.assertEqual(res["p12_password"], "secret123")
        self.assertTrue(res["device_registered"])
        self.assertTrue(res["get_task_allow"])
        pub = sd.public_signing_info(res)
        self.assertNotIn("p12_password", pub)
        self.assertNotIn("p12_password_file", pub)
        self.assertNotIn("failures", pub)
        self.assertTrue(pub["ok"])

    def test_device_not_registered(self) -> None:
        res = sd.resolve_ios_signing(udid="00008130-OTHER", bundle_id="com.example.app")
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "DEVICE_NOT_REGISTERED")
        self.assertIn("device_not_registered", res["reasons"])

    def test_expired_profile_rejected(self) -> None:
        d = _make_signing_dir(self.root / "expired", profile_kwargs={"devices": [DEVICE_UDID], "expired": True})
        # Test against an isolated signing dir (the env dir from setUp holds a valid set)
        with mock.patch.dict(os.environ, {"XCROSS_SIGNING_DIR": str(d)}, clear=False):
            res2 = sd.resolve_ios_signing(udid=DEVICE_UDID, bundle_id="com.example.app")
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["code"], "PROFILE_EXPIRED")

    def test_bundle_mismatch_for_exact_profile(self) -> None:
        d = _make_signing_dir(
            self.root / "exact",
            profile_kwargs={"devices": [DEVICE_UDID], "bundle_id": "com.other.exact"},
        )
        with mock.patch.dict(os.environ, {"XCROSS_SIGNING_DIR": str(d)}, clear=False):
            bad = sd.resolve_ios_signing(udid=DEVICE_UDID, bundle_id="com.example.app")
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["code"], "BUNDLE_MISMATCH")
            ok = sd.resolve_ios_signing(udid=DEVICE_UDID, bundle_id="com.other.exact")
            self.assertTrue(ok["ok"], ok)
            self.assertEqual(ok["bundle_id"], "com.other.exact")

    def test_wrong_password_p12(self) -> None:
        d = _make_signing_dir(self.root / "wrongpw")
        (d / "developer.pass").write_text("wrong-password", encoding="utf-8")
        with mock.patch.dict(os.environ, {"XCROSS_SIGNING_DIR": str(d)}, clear=False):
            res = sd.resolve_ios_signing(udid=DEVICE_UDID, bundle_id="com.example.app")
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "P12_UNREADABLE")

    def test_no_assets(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"XCROSS_SIGNING_DIR": str(empty)}, clear=False):
            res = sd.resolve_ios_signing(udid=DEVICE_UDID, bundle_id="com.example.app")
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "NO_SIGNING_ASSETS")

    def test_config_file_declares_paths(self) -> None:
        d = _make_signing_dir(self.root / "cfg", profile_kwargs={"devices": [DEVICE_UDID], "bundle_id": "com.cfg.app"})
        (d / "signing.json").write_text(
            json.dumps({"p12": "developer.p12", "p12_password_file": "developer.pass", "mobileprovision": "development.mobileprovision"}),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"XCROSS_SIGNING_DIR": str(d)}, clear=False):
            res = sd.resolve_ios_signing(udid=DEVICE_UDID)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["bundle_id"], "com.cfg.app")
            self.assertIn("config:", res["source"])

    def test_normalize_p12_legacy_roundtrip(self) -> None:
        out = self.root / "legacy.p12"
        sd.normalize_p12_for_rcodesign(str(self.sign_dir / "developer.p12"), "secret123", str(out))
        self.assertTrue(out.is_file())
        info = sd.inspect_certificate_file(str(out), password="secret123")
        self.assertTrue(info["ok"])
        self.assertTrue(info["has_private_key"])
        self.assertEqual(info["team_id"], TEAM_ID)
        # PBES2 AES OID must be gone; legacy 3DES pbe OID must be present in the raw bytes
        raw = out.read_bytes()
        self.assertNotIn(b"\x2a\x86\x48\x86\xf7\x0d\x01\x05\x0d", raw)
        self.assertIn(b"\x2a\x86\x48\x86\xf7\x0d\x01\x0c\x01\x03", raw)


class UsbMonitorTests(unittest.TestCase):
    def test_normalize_device_fields(self) -> None:
        d = um_mod.normalize_device(
            {
                "udid": DEVICE_UDID,
                "name": "测试 iPad",
                "product_type": "iPad16,2",
                "product_version": "26.5",
                "connection_type": "USB",
            }
        )
        self.assertEqual(d["udid"], DEVICE_UDID)
        self.assertTrue(d["is_pad"])
        self.assertEqual(d["device_family"], "iPad")
        self.assertEqual(d["os_label"], "iOS 26.5")
        self.assertEqual(d["model_label"], "iPad16,2")

    def test_monitor_polls_and_auto_prepares(self) -> None:
        events: list[tuple[str, dict]] = []

        class Bus:
            def publish(self, ev: str, data: dict) -> None:
                events.append((ev, data))

        raw_dev = {
            "udid": DEVICE_UDID,
            "name": "测试 iPad",
            "product_type": "iPad16,2",
            "product_version": "26.5",
            "connection_type": "USB",
        }
        prepare_cli = {
            "ok": True,
            "device_result": {
                "ok": True,
                "data": {
                    "ready": True,
                    "developer_mode_enabled": True,
                    "ddi": {"status": "already_mounted"},
                    "tunnel": {"ok": True},
                },
            },
        }

        def fake_cli(args: list[str], timeout: int = 60) -> dict:
            self.assertIn("prepare", args)
            self.assertIn("--auto-setup", args)
            return prepare_cli

        mon = um_mod.UsbDeviceMonitor(Bus(), interval=60)
        done = threading.Event()
        orig_publish = mon._publish

        def wrapped_publish(devices, event_suffix=""):
            orig_publish(devices, event_suffix)
            if event_suffix == "prepared":
                done.set()

        mon._publish = wrapped_publish  # type: ignore[method-assign]
        with mock.patch.object(sd, "usb_devices", return_value={"ok": True, "devices": [raw_dev]}):
            with mock.patch.object(sd, "_xcross_cli", side_effect=fake_cli):
                snap = mon.get_state(force=True)
                self.assertEqual(snap["count"], 1)
                self.assertTrue(done.wait(5.0), "prepare probe did not finish")
                for _ in range(20):
                    snap2 = mon.snapshot()
                    if snap2["devices"][0].get("ready"):
                        break
                    threading.Event().wait(0.05)
        dev = snap2["devices"][0]
        self.assertEqual(dev["status"], "ready")
        self.assertTrue(dev["ready"])
        self.assertEqual(dev["ddi_status"], "already_mounted")
        self.assertTrue(dev["tunnel_ok"])
        self.assertTrue(any(ev == "usb_devices" for ev, _ in events))

    def test_route_usb_list_prefers_monitor_snapshot(self) -> None:
        snap = {"ok": True, "devices": [{"udid": DEVICE_UDID, "name": "测试 iPad", "ready": True}], "count": 1, "ts": 1.0, "monitoring": True}

        class Mon:
            def get_state(self, force: bool = False):
                return snap

        class App:
            usb_monitor = Mon()

        out = ext_mod._route_usb_list(App(), {})
        self.assertTrue(out["ok"])
        self.assertEqual(out["devices"][0]["udid"], DEVICE_UDID)
        self.assertEqual(out["count"], 1)


@unittest.skipUnless(HAVE_CRYPTO, "cryptography not installed")
class BuildManagerIosSigningTests(unittest.TestCase):
    def test_start_build_command_uses_resolved_signing(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        sign_dir = _make_signing_dir(root / "signing")
        proj = root / "DemoApp.xcodeproj"
        proj.mkdir()
        captured: list[dict] = []

        class FakeThread:
            def __init__(self, target=None, args=(), kwargs=None, daemon=None):
                captured.append({"target": target, "args": args, "kwargs": kwargs or {}, "daemon": daemon})

            def start(self):
                pass

        mgr = bm_mod.BuildManager(bm_mod.EventBus())
        req = {
            "project": str(proj),
            "sdk": "iphoneos",
            "archs": ["arm64"],
            "configuration": "Debug",
            "action": "build",
            "run_after": False,
            "device_udid": DEVICE_UDID,
        }
        with mock.patch.dict(os.environ, {"XCROSS_SIGNING_DIR": str(sign_dir)}, clear=False):
            with mock.patch.object(bm_mod.threading, "Thread", FakeThread):
                res = mgr.start_build(req)
        self.assertTrue(res["ok"], res)
        cmd = res["command"]
        self.assertIn("--sdk iphoneos", cmd)
        self.assertIn("--p12-file", cmd)
        self.assertIn("--p12-password-file", cmd)
        self.assertIn("--mobileprovision", cmd)
        self.assertNotIn(" --adhoc", " " + cmd)
        self.assertEqual(res["device_udid"], DEVICE_UDID)
        self.assertTrue((res.get("signing") or {}).get("ok"))
        self.assertNotIn("p12_password", json.dumps(res.get("signing") or {}))
        # cleanup any temp signing files created in the workspace temp dir
        args = captured[0]["args"]
        temp_files = args[-1]
        self.assertIsInstance(temp_files, list)
        for tf in temp_files:
            try:
                Path(tf).unlink(missing_ok=True)
            except OSError:
                pass

    def test_start_build_without_signing_uses_adhoc(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        empty = root / "empty"
        empty.mkdir()
        proj = root / "DemoApp.xcodeproj"
        proj.mkdir()

        class FakeThread:
            def __init__(self, target=None, args=(), kwargs=None, daemon=None):
                self.args = args

            def start(self):
                pass

        mgr = bm_mod.BuildManager(bm_mod.EventBus())
        req = {
            "project": str(proj),
            "sdk": "iphoneos",
            "archs": ["arm64"],
            "configuration": "Debug",
            "action": "build",
            "run_after": False,
            "device_udid": DEVICE_UDID,
        }
        with mock.patch.dict(
            os.environ,
            {"XCROSS_SIGNING_DIR": str(empty), "XCROSS_PLUMESIGN_DISABLE": "1"},
            clear=False,
        ):
            with mock.patch.object(bm_mod.threading, "Thread", FakeThread):
                res = mgr.start_build(req)
        self.assertTrue(res["ok"], res)
        self.assertIn(" --adhoc", " " + res["command"])
        self.assertNotIn("--p12-file", res["command"])
        self.assertFalse((res.get("signing") or {}).get("ok"))
        self.assertEqual((res.get("signing") or {}).get("code"), "NO_SIGNING_ASSETS")


class PlumesignIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.empty_sign = self.root / "empty_signing"
        self.empty_sign.mkdir()
        self.plume_dir = self.root / "PlumeImpactor"
        self.plume_dir.mkdir()
        self.fake_exe = self.root / "plumesign.exe"
        self.fake_exe.write_bytes(b"MZ")

    def tearDown(self) -> None:
        self.td.cleanup()

    def _write_account(self, email: str = "demo@example.com", team_id: str = "FREE999999") -> None:
        data = {
            "selected_account": email,
            "accounts": {
                email: {
                    "email": email,
                    "first_name": "Demo",
                    "adsid": "001234-test",
                    "xcode_gs_token": "tok-test",
                    "team_id": team_id,
                }
            },
        }
        (self.plume_dir / "accounts.json").write_text(json.dumps(data), encoding="utf-8")

    def test_status_and_resolver_fallback_when_logged_in(self) -> None:
        import plumesign_ext as ps

        env = {
            "XCROSS_SIGNING_DIR": str(self.empty_sign),
            "XCROSS_PLUMESIGN": str(self.fake_exe),
            "XCROSS_PLUMESIGN_DATA_DIR": str(self.plume_dir),
            "XCROSS_PLUMESIGN_DISABLE": "0",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            st0 = ps.plumesign_status()
            self.assertTrue(st0["installed"])
            self.assertFalse(st0["logged_in"])
            r0 = sd.resolve_ios_signing(udid=DEVICE_UDID, bundle_id="com.xcross.demo")
            self.assertFalse(r0["ok"])
            self.assertTrue(r0.get("plumesign_available"))
            self.assertFalse(r0.get("plumesign_logged_in"))

            self._write_account()
            st1 = ps.plumesign_status()
            self.assertTrue(st1["logged_in"])
            self.assertEqual(st1["selected_email"], "demo@example.com")
            self.assertEqual(st1["team_id"], "FREE999999")

            r1 = sd.resolve_ios_signing(udid=DEVICE_UDID, bundle_id="com.xcross.demo")
            self.assertTrue(r1["ok"], r1)
            self.assertEqual(r1["mode"], "plumesign")
            self.assertEqual(r1["team_id"], "FREE999999")
            self.assertEqual(r1["bundle_id"], "com.xcross.demo.FREE999999")

    def test_build_manager_uses_plumesign_mode(self) -> None:
        self._write_account()
        proj = self.root / "DemoApp.xcodeproj"
        proj.mkdir()

        class FakeThread:
            def __init__(self, target=None, args=(), kwargs=None, daemon=None):
                self.args = args

            def start(self):
                pass

        mgr = bm_mod.BuildManager(bm_mod.EventBus())
        req = {
            "project": str(proj),
            "sdk": "iphoneos",
            "archs": ["arm64"],
            "configuration": "Debug",
            "action": "run",
            "run_after": True,
            "device_udid": DEVICE_UDID,
        }
        env = {
            "XCROSS_SIGNING_DIR": str(self.empty_sign),
            "XCROSS_PLUMESIGN": str(self.fake_exe),
            "XCROSS_PLUMESIGN_DATA_DIR": str(self.plume_dir),
            "XCROSS_PLUMESIGN_DISABLE": "0",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(bm_mod.threading, "Thread", FakeThread):
                res = mgr.start_build(req)
        self.assertTrue(res["ok"], res)
        self.assertIn(" --adhoc", " " + res["command"])
        self.assertTrue((res.get("signing") or {}).get("ok"))
        self.assertEqual((res.get("signing") or {}).get("mode"), "plumesign")

    def test_inspect_signed_ipa(self) -> None:
        import plistlib
        import zipfile
        import plumesign_ext as ps

        ipa = self.root / "signed.ipa"
        with zipfile.ZipFile(ipa, "w") as zf:
            zf.writestr(
                "Payload/Demo.app/Info.plist",
                plistlib.dumps({"CFBundleIdentifier": "com.xcross.demo.FREE999999", "CFBundleName": "Demo"}),
            )
            zf.writestr(
                "Payload/Demo.app/embedded.mobileprovision",
                _profile_xml(team_id="FREE999999", bundle_id="com.xcross.demo.FREE999999", devices=[DEVICE_UDID]),
            )
        meta = ps.inspect_signed_ipa(str(ipa))
        self.assertTrue(meta["has_embedded_profile"])
        self.assertEqual(meta["bundle_id"], "com.xcross.demo.FREE999999")
        self.assertEqual(meta["team_id"], "FREE999999")
        self.assertTrue(meta["get_task_allow"])


if __name__ == "__main__":
    unittest.main()
