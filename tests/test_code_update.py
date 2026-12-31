"""Only synthetic development identities and an in-memory iOS installation service."""

import asyncio
import datetime
import hashlib
import plistlib
import sys
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools/xcross-deploy"))
sys.path.insert(0, str(HERE))

from test_debug_package import IDENT, NEW, entitlement_blob, image  # noqa: E402
from xcross_device import code_update as update  # noqa: E402
from xcross_device.debug_cli import dispatch  # noqa: E402
from xcross_device.debug_config import load_config, parser  # noqa: E402
from xcross_device.errors import XCrossDeviceError  # noqa: E402

TEAM = "EXAMPLETEAM"
CLAIMS = {
    "application-identifier": TEAM + "." + IDENT,
    "com.apple.developer.team-identifier": TEAM,
    "get-task-allow": True,
    "keychain-access-groups": [TEAM + ".*"],
}
INFO = {
    "CFBundleIdentifier": IDENT,
    "CFBundleExecutable": "Sample",
    "CFBundleVersion": "42",
    "CFBundleShortVersionString": "1.0",
}


SEALS = {
    "files2": {"cookeddata/test.pak": {"hash2": b"x" * 32}, "Frameworks/Math.framework/Math": {"hash2": b"f" * 32}}
}
SEAL_BYTES = plistlib.dumps(SEALS)


def der_claims(*, app=TEAM + "." + IDENT, team=TEAM, debug=True, repeat=False):
    def tlv(tag, value):
        n = len(value)
        return bytes([tag]) + (bytes([n]) if n < 128 else bytes([0x81, n])) + value

    def entry(key, value):
        return tlv(0x30, tlv(0x0C, key.encode()) + value)

    items = entry("application-identifier", tlv(0x0C, app.encode()))
    items += entry("com.apple.developer.team-identifier", tlv(0x0C, team.encode()))
    items += entry("get-task-allow", tlv(1, b"\xff" if debug else b"\x00")) * (1 + repeat)
    items += entry("keychain-access-groups", tlv(0x30, tlv(0x0C, b"EXAMPLETEAM.*")))
    return tlv(0x70, b"\x02\x01\x01" + tlv(0xB0, items))


def executable(
    *,
    omit=None,
    cms=b"test-only",
    flags=0,
    resources=SEAL_BYTES,
    info=plistlib.dumps(INFO),
    der=None,
    cd_id=IDENT,
    cd_team=TEAM,
    bad_offset=False,
    alternate=None,
    deps=(),
    rpaths=(),
    **changes,
):
    # A structural sample, not a usable signature. No key, certificate or device involved.
    def blob(tag, payload):
        return struct.pack(">II", tag, len(payload) + 8) + payload

    parts = {
        5: blob(0xFADE7171, plistlib.dumps({**CLAIMS, **changes})),
        7: blob(0xFADE7172, der if der is not None else der_claims()),
        0x10000: blob(0xFADE0B01, cms),
    }
    slots = {1: info, 3: resources, 5: parts[5], 7: parts[7]}
    table = b"".join(hashlib.sha256(slots[i]).digest() if i in slots else bytes(32) for i in range(7, 0, -1))

    def directory(bundle):
        ident = bundle.encode() + b"\0"
        names = ident + cd_team.encode() + b"\0"
        offset = 52 + len(names) + len(table)
        header = struct.pack(
            ">9I2B10xI",
            0xFADE0C02,
            offset,
            0x20200,
            flags,
            offset,
            offset if bad_offset else 52,
            7,
            0,
            0,
            32,
            2,
            52 + len(ident),
        )
        return header + names + table

    parts[0] = directory(cd_id)
    if alternate is not None:
        parts[0x1000] = directory(alternate)
    if omit is not None:
        parts.pop(omit, None)
    index, data = b"", b""
    for slot, raw in sorted(parts.items()):
        index += struct.pack(">II", slot, 12 + 8 * len(parts) + len(data))
        data += raw
    header = struct.pack(">III", 0xFADE0CC0, 12 + len(index) + len(data), len(parts))
    return image(uid=NEW, sig=header + index + data, deps=deps, rpaths=rpaths)


def installed(seq=1):
    return {
        IDENT: {
            **INFO,
            "SequenceNumber": seq,
            "Path": f"/Bundle/{seq}/Sample.app",
            "ProfileValidated": True,
            "Entitlements": dict(CLAIMS),
        }
    }


class FakeStage:
    def __init__(self):
        self.dirs = {"/PublicStaging"}
        self.files = {}
        self.written = {}
        self.corrupt = False
        self.cleanup_failure = False

    async def exists(self, path):
        return path in self.dirs or path in self.files

    async def stat(self, path):
        if path in self.dirs:
            return {"st_ifmt": "S_IFDIR"}
        return {"st_ifmt": "S_IFREG", "st_size": len(self.files[path])}

    async def makedirs(self, path):
        assert path.rpartition("/")[0] in self.dirs
        self.dirs.add(path)

    async def fopen(self, path, mode):
        assert mode == "w" and path.rpartition("/")[0] in self.dirs and path not in self.files
        self.files[path] = b""
        return path

    async def fwrite(self, path, data):
        self.files[path] += data

    async def fclose(self, path):
        self.written[path] = self.files[path]

    async def get_file_hash(self, path):
        if self.corrupt:
            return b"damaged"
        return hashlib.sha1(self.files[path], usedforsecurity=False).digest()

    async def set_file_contents(self, path, data):
        self.files[path] = self.written[path] = data

    async def rm_single(self, path, force):
        if self.cleanup_failure:
            raise OSError("device disconnected")
        self.files.pop(path, None)
        self.dirs.discard(path)


class CodeUpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.old = Path(tmp.name) / "baseline"
        self.new = Path(tmp.name) / "Sample.app"
        for root in (self.old, self.new):
            (root / "_CodeSignature").mkdir(parents=True)
            (root / update.INFO).write_bytes(plistlib.dumps(INFO))
            (root / update.SEAL).write_bytes(SEAL_BYTES)
            (root / update.PROFILE).write_bytes(
                plistlib.dumps(
                    {
                        "ExpirationDate": datetime.datetime(2099, 1, 1),
                        "ProvisionedDevices": ["AA-BB"],
                        "TeamIdentifier": [TEAM],
                        "Entitlements": CLAIMS,
                    }
                )
            )
        (self.new / "Sample").write_bytes(executable())
        (self.new / "cookeddata").mkdir()
        (self.new / "cookeddata/test.pak").write_bytes(b"not transferred")
        self.service, self.afc = AsyncMock(), FakeStage()
        self.service.get_apps.side_effect = [installed(), installed(), installed(2)]

    def plan(self):
        return update.plan_update(self.old, self.new, IDENT, "AA-BB")

    def test_unchanged_assets_are_never_opened_or_transferred(self):
        result = asyncio.run(update._apply(self.plan(), self.service, self.afc))
        self.assertEqual(result["files"], ["Info.plist", "Sample"])
        self.assertEqual(result["resource_bytes"], 0)
        self.assertFalse(result["live_uuid_verified"])
        self.assertEqual(result["uuid"], str(NEW).upper())
        self.service.send_package.assert_awaited_once()
        command, opts, _, root = self.service.send_package.await_args.args
        self.assertEqual(command, "Install")
        self.assertEqual(opts["InstallDeltaTypeKey"], "InstallDeltaTypeSparseIPAFiles")
        self.assertEqual(opts["CFBundleIdentifier"], IDENT)
        self.assertEqual(opts["PackageType"], "Developer")
        self.assertEqual(
            self.afc.written,
            {
                root + "/Payload/Sample.app/Sample": (self.new / "Sample").read_bytes(),
                root + "/Payload/Sample.app/Info.plist": plistlib.dumps(INFO),
                root + "/com.apple.deltainstallcommands." + IDENT: b"ipaD\n1\n42 1.0\n+Info.plist\n+Sample\nxEOF\n",
            },
        )
        self.assertEqual(self.afc.files, {})
        self.assertEqual(self.afc.dirs, {"/PublicStaging"})
        self.service.uninstall.assert_not_called()

    def test_unsigned_disallowed_or_cross_team(self):
        target = self.new / "Sample"
        for binary in (
            image(),
            executable(**{"get-task-allow": False}),
            executable(**{"com.apple.developer.team-identifier": "ANOTHER"}),
            executable(**{"application-identifier": "OTHER." + IDENT}),
        ):
            target.write_bytes(binary)
            with self.assertRaises(ValueError):
                self.plan()

    def test_wrong_device_and_wrong_bundle_id(self):
        for ident, device in ((IDENT, "CC-DD"), (IDENT + ".qa", "AA-BB")):
            with self.assertRaises(ValueError):
                update.plan_update(self.old, self.new, ident, device)

    def test_new_required_framework_must_be_present_in_original_manifest(self):
        binary = self.new / "Sample"
        for dep in (
            "@rpath/Extra.framework/Extra",
            "@executable_path/Frameworks/Extra.framework/Extra",
            "@loader_path/Missing.dylib",
        ):
            binary.write_bytes(executable(deps=[dep]))
            with self.subTest(dep=dep), self.assertRaisesRegex(ValueError, "Missing required embedded library"):
                self.plan()
        binary.write_bytes(executable(deps=["@rpath/Math.framework/Math", "@rpath/libswiftCore.dylib"]))
        self.assertEqual(self.plan().files, (update.INFO, "Sample"))
        binary.write_bytes(executable(deps=["@rpath/Math.framework/Math"], rpaths=["@loader_path/Other"]))
        with self.assertRaisesRegex(ValueError, "Missing required embedded library"):
            self.plan()

    def test_nested_framework_signature_can_seal_the_framework_directory(self):
        seal = plistlib.dumps({"files2": {"Frameworks/Math.framework": {"cdhash": b"c" * 20, "requirement": "test"}}})
        for directory in (self.old, self.new):
            (directory / update.SEAL).write_bytes(seal)
        (self.new / "Sample").write_bytes(executable(deps=["@rpath/Math.framework/Math"], resources=seal))
        self.assertEqual(self.plan().files, (update.INFO, "Sample"))
        (self.new / "Sample").write_bytes(executable(deps=["@rpath/Math.framework/Missing"], resources=seal))
        with self.assertRaisesRegex(ValueError, "Missing required embedded library"):
            self.plan()

    def test_reject_different_seals_metadata_or_profile(self):
        for item in (update.INFO, update.SEAL, update.PROFILE):
            with self.subTest(item=item):
                path = self.new / item
                before = path.read_bytes()
                path.write_bytes(before + b"changed")
                with self.assertRaises(ValueError):
                    self.plan()
                path.write_bytes(before)

    def prepare_renewal(self, *, old_override=None, new_override=None):
        for directory, serial, overrides in [(self.old, "A", old_override), (self.new, "B", new_override)]:
            profile = {
                "UUID": serial,
                "TeamIdentifier": [TEAM],
                "ProvisionedDevices": ["AA-BB"],
                "ExpirationDate": datetime.datetime(2099, 2, 1),
                "Entitlements": CLAIMS,
            }
            raw = plistlib.dumps({**profile, **(overrides or {})})
            manifest = plistlib.loads(SEAL_BYTES)
            legacy = hashlib.sha1(raw, usedforsecurity=False).digest()
            manifest["files"] = {update.PROFILE: legacy}
            record = {"hash2": hashlib.sha256(raw).digest()}
            if directory == self.old:
                record["hash"] = legacy
            manifest["files2"][update.PROFILE] = record
            (directory / update.PROFILE).write_bytes(raw)
            (directory / update.SEAL).write_bytes(plistlib.dumps(manifest))
        (self.new / "Sample").write_bytes(executable(resources=(self.new / update.SEAL).read_bytes()))

    def renew(self):
        return update.plan_update(self.old, self.new, IDENT, "AA-BB", renew_profile=True)

    def test_profile_renewal_requires_opt_in_and_sends_no_resources(self):
        self.prepare_renewal()
        with self.assertRaisesRegex(ValueError, "embedded.mobileprovision"):
            self.plan()
        plan = self.renew()
        self.assertEqual(plan.files, (update.INFO, "Sample", update.SEAL, update.PROFILE))
        self.assertTrue(plan.report()["profile_changed"])
        self.assertEqual(plan.report()["resource_bytes"], 0)
        result = asyncio.run(update._apply(plan, self.service, self.afc))
        self.assertTrue(result["install_acknowledged"])
        self.assertIn(b"+embedded.mobileprovision\n", plan.manifest())
        self.assertEqual(sum(p.endswith("/" + update.PROFILE) for p in self.afc.written), 1)
        self.assertFalse(any("cookeddata" in p or "Frameworks" in p for p in self.afc.written))
        self.service.uninstall.assert_not_called()

    def test_profile_renewal_cannot_switch_team_device_or_debug_permission(self):
        for args in [
            {"old_override": {"TeamIdentifier": ["OTHER"]}},
            {"new_override": {"TeamIdentifier": ["OTHER"]}},
            {"new_override": {"ProvisionedDevices": ["OTHER"]}},
            {"old_override": {"Entitlements": {**CLAIMS, "get-task-allow": False}}},
            {"new_override": {"Entitlements": {**CLAIMS, "application-identifier": TEAM + ".*"}}},
            {"new_override": {"ExpirationDate": datetime.datetime(2003, 1, 1)}},
        ]:
            with self.subTest(args=args):
                self.prepare_renewal(**args)
                with self.assertRaises(ValueError):
                    self.renew()

    def test_renewal_rejects_invalid_profile_structure(self):
        for value in [[], "invalid", 1, {"Entitlements": []}, {"ProvisionedDevices": "AA-BB"}]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                if isinstance(value, dict):
                    self.prepare_renewal(new_override=value)
                    self.renew()
                else:
                    update._check_profile_change((self.old / update.PROFILE).read_bytes(), plistlib.dumps(value))

    def test_renewal_requires_matching_digests_and_unchanged_frameworks(self):
        self.prepare_renewal()
        for directory in [self.old, self.new]:
            path = directory / update.SEAL
            origin = path.read_bytes()
            for item in ("legacy", "hash", "hash2", "optional", "other"):
                data = plistlib.loads(origin)
                if item == "legacy":
                    data["files"][update.PROFILE] = bytes(20)
                elif item == "other":
                    data["files2"]["Frameworks/Math.framework/Math"]["hash2"] = bytes(32)
                else:
                    data["files2"][update.PROFILE][item] = bytes(32)
                path.write_bytes(plistlib.dumps(data))
                with self.subTest(directory=directory.name, item=item), self.assertRaises(ValueError):
                    self.renew()
                path.write_bytes(origin)

    def test_renewal_rejects_different_installed_keychain_access_groups(self):
        self.prepare_renewal()
        other = installed()
        other[IDENT]["Entitlements"]["keychain-access-groups"] = [TEAM + ".unexpected"]
        with self.assertRaises(ValueError):
            update._installed(self.renew(), other)

    def test_no_fallback_for_missing_wrong_or_changed_install(self):
        wrong = installed()
        wrong[IDENT]["Entitlements"]["application-identifier"] = "OTHER." + IDENT
        for state in ([{}], [wrong], [installed(), installed(3)]):
            with self.subTest(state=state):
                self.service.get_apps.side_effect = state
                with self.assertRaises(ValueError):
                    asyncio.run(update._apply(self.plan(), self.service, self.afc))
                self.service.send_package.assert_not_called()
                self.service.uninstall.assert_not_called()
                self.assertEqual(self.afc.files, {})

    def test_failure_never_falls_back_to_full_install(self):
        self.service.send_package.side_effect = RuntimeError("patch failed")
        with self.assertRaisesRegex(RuntimeError, "patch failed"):
            asyncio.run(update._apply(self.plan(), self.service, self.afc))
        self.service.send_package.assert_awaited_once()
        self.service.uninstall.assert_not_called()
        self.assertEqual(self.afc.files, {})

    def test_recheck_inputs_after_planning(self):
        plan = self.plan()
        (self.new / "Sample").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "上传期间"):
            asyncio.run(update._apply(plan, self.service, self.afc))
        self.service.send_package.assert_not_called()
        self.assertEqual(self.afc.files, {})

    def test_offline_and_symbol_mismatch(self):
        with patch.object(update, "lockdown_context") as connect:
            result = asyncio.run(update.update_code(self.old, self.new, IDENT, None, dry_run=True))
            self.assertEqual(result["sent_bytes"], 0)
            with self.assertRaisesRegex(ValueError, "UUID"):
                asyncio.run(
                    update.update_code(self.old, self.new, IDENT, "AA-BB", dry_run=False, expected_uuid="wrong")
                )
            connect.assert_not_called()

    def test_real_cli_contract_offline(self):
        dsym = self.old.parent / "symbols"
        dsym.write_bytes(image(uid=NEW, kind=10))
        args = parser().parse_args(
            [
                "code-update",
                "--baseline-app",
                str(self.old),
                "--signed-app",
                str(self.new),
                "--installed-bundle-id",
                IDENT,
                "--binary",
                str(self.new / "Sample"),
                "--dsym",
                str(dsym),
                "--dry-run",
            ]
        )
        with patch.object(update, "lockdown_context") as connect:
            value = asyncio.run(dispatch(args, load_config(args)))
            self.assertEqual(value["files"], ["Info.plist", "Sample"])
            self.assertEqual(value["sent_bytes"], 0)
            self.prepare_renewal()
            with self.assertRaises(ValueError):
                asyncio.run(dispatch(args, load_config(args)))
            args.renew_profile = True
            renewed = asyncio.run(dispatch(args, load_config(args)))
            self.assertTrue(renewed["profile_changed"])
            self.assertEqual(renewed["sent_bytes"], 0)
            connect.assert_not_called()
        for action in ("smoke", "install", "resources", "offline"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "renew-profile"):
                load_config(parser().parse_args([action, "--renew-profile"]))

    def test_damaged_upload_or_stale_result_is_not_success(self):
        self.afc.corrupt = True
        with self.assertRaises(XCrossDeviceError):
            asyncio.run(update._apply(self.plan(), self.service, self.afc))
        self.assertEqual(self.afc.files, {})
        self.service.send_package.assert_not_called()
        self.afc.corrupt = False
        self.service.get_apps.side_effect = [installed(), installed(), installed()]
        status = asyncio.run(update._apply(self.plan(), self.service, self.afc))
        self.assertTrue(status["install_acknowledged"])
        self.assertFalse(status["installation_record_changed"])
        self.assertFalse(status["live_uuid_verified"])
        self.service.send_package.assert_awaited_once()
        self.service.uninstall.assert_not_called()

    def test_signature_slots_are_required_before_upload(self):
        for value, expected in [
            (image(uid=NEW, sig=entitlement_blob(plistlib.dumps(CLAIMS))), "CodeDirectory"),
            (executable(omit=7), "DER"),
            (executable(omit=0x10000), "CMS"),
            (executable(cms=b""), "CMS"),
            (executable(flags=2), "ad-hoc"),
            (executable(info=b"different"), "槽位 -1"),
            (executable(resources=b"different"), "槽位 -3"),
        ]:
            with self.subTest(reason=expected):
                (self.new / "Sample").write_bytes(value)
                with patch.object(update, "lockdown_context") as connect:
                    with self.assertRaisesRegex(ValueError, expected):
                        asyncio.run(update.update_code(self.old, self.new, IDENT, "AA-BB", dry_run=False))
                    connect.assert_not_called()

    def test_reject_inconsistent_code_identity_before_connecting(self):
        for value, label in [
            (executable(cd_id=IDENT + ".other"), "CodeDirectory"),
            (executable(cd_team=TEAM + "X"), "CodeDirectory"),
            (executable(bad_offset=True), "CodeDirectory"),
            (executable(alternate="elsewhere"), "CodeDirectory"),
            (executable(der=der_claims(app="OTHER." + IDENT)), "DER"),
            (executable(der=der_claims(team="OTHER")), "DER"),
            (executable(der=der_claims(debug=False)), "DER"),
            (executable(der=der_claims(repeat=True)), "DER"),
            (executable(**{"keychain-access-groups": [TEAM + ".other"]}), "DER"),
            (executable(**{"keychain-access-groups": "invalid"}), "DER"),
            (executable(der=der_claims()[:-1]), "DER"),
            (executable(der=der_claims() + b"x"), "DER"),
            (executable(der=b"\x70\x80\x00\x00"), "DER"),
        ]:
            with self.subTest(reason=label):
                (self.new / "Sample").write_bytes(value)
                with patch.object(update, "lockdown_context") as connect:
                    with self.assertRaisesRegex(ValueError, label):
                        asyncio.run(update.update_code(self.old, self.new, IDENT, "AA-BB", dry_run=False))
                    connect.assert_not_called()

    def test_reencoded_seal_must_match_new_binary_and_all_original_resources(self):
        new_seal = plistlib.dumps(SEALS, fmt=plistlib.FMT_BINARY)
        (self.new / update.SEAL).write_bytes(new_seal)
        with self.assertRaisesRegex(ValueError, "槽位 -3"):
            self.plan()
        (self.new / "Sample").write_bytes(executable(resources=new_seal))
        status = asyncio.run(update._apply(self.plan(), self.service, self.afc))
        self.assertEqual(status["files"], ["Info.plist", "Sample", update.SEAL])
        self.assertEqual(status["resource_bytes"], 0)
        path = self.service.send_package.await_args.args[-1] + "/Payload/Sample.app/"
        self.assertEqual(self.afc.written[path + update.SEAL], new_seal)
        self.assertEqual(self.afc.dirs, {"/PublicStaging"})
        for name in SEALS["files2"]:
            changed = plistlib.loads(SEAL_BYTES)
            changed["files2"][name]["hash2"] = b"y" * 32
            self._reject_new_seal(changed)
        self._reject_new_seal({**SEALS, "rules2": {"extra": True}})

    def _reject_new_seal(self, entries):
        data = plistlib.dumps(entries)
        (self.new / update.SEAL).write_bytes(data)
        (self.new / "Sample").write_bytes(executable(resources=data))
        with self.assertRaisesRegex(ValueError, "CodeResources"):
            self.plan()

    def test_native_seal_can_omit_only_proven_duplicate_legacy_digests(self):
        # A native iPhoneOS signature may omit the duplicate SHA-1 from files2.
        a, b = "cookeddata/a.pak", "Frameworks/Example.framework/Example"
        old = {
            "files": {a: b"a" * 20, b: {"hash": b"b" * 20, "optional": True}},
            "files2": {
                a: {"hash": b"a" * 20, "hash2": b"A" * 32},
                b: {"hash": b"b" * 20, "hash2": b"B" * 32, "optional": True},
            },
            "rules": {"^.*": True},
            "rules2": {"^.*": True},
        }
        original = plistlib.dumps(old)
        (self.old / update.SEAL).write_bytes(original)
        candidate = plistlib.loads(original)
        for item in candidate["files2"].values():
            del item["hash"]
        data = plistlib.dumps(candidate)
        (self.new / update.SEAL).write_bytes(data)
        (self.new / "Sample").write_bytes(executable(resources=data))
        self.assertEqual(self.plan().files, ("Info.plist", "Sample", update.SEAL))

        for mode in ("missing", "mismatch", "short", "missing-sha256"):
            with self.subTest(mode=mode):
                base, incoming = plistlib.loads(original), plistlib.loads(data)
                if mode == "missing":
                    del base["files"][a]
                    del incoming["files"][a]
                elif mode == "mismatch":
                    base["files2"][a]["hash"] = b"z" * 20
                elif mode == "short":
                    base["files2"][a]["hash"] = base["files"][a] = incoming["files"][a] = b"x"
                else:
                    del base["files2"][a]["hash2"]
                    del incoming["files2"][a]["hash2"]
                (self.old / update.SEAL).write_bytes(plistlib.dumps(base))
                self._reject_new_seal(incoming)
        (self.old / update.SEAL).write_bytes(original)
        for name, key, value in [
            (a, "hash2", b"q" * 32),
            (b, "optional", False),
            (b, "extra", True),
            (a, "hash", b"q" * 20),
        ]:
            incoming = plistlib.loads(data)
            incoming["files2"][name][key] = value
            self._reject_new_seal(incoming)
        changed = plistlib.loads(data)
        del changed["files2"][a]
        self._reject_new_seal(changed)
        self._reject_new_seal({**candidate, "rules2": {}})

    def test_cleanup_failure_does_not_hide_install_failure(self):
        self.service.send_package.side_effect = RuntimeError("install rejected")
        self.afc.cleanup_failure = True
        with (
            self.assertWarnsRegex(RuntimeWarning, "暂存目录"),
            self.assertRaisesRegex(RuntimeError, "install rejected"),
        ):
            asyncio.run(update._apply(self.plan(), self.service, self.afc))
        self.service.send_package.assert_awaited_once()
        self.service.uninstall.assert_not_called()

    def test_bound_profile_and_distinct_baseline(self):
        with self.assertRaisesRegex(ValueError, "共用目录"):
            update.plan_update(self.new, self.new, IDENT)
        for root in (self.old, self.new):
            (root / update.SEAL).write_bytes(plistlib.dumps({"files2": {update.PROFILE: {"hash2": b"x" * 32}}}))
        with self.assertRaisesRegex(ValueError, "CodeResources"):
            self.plan()


if __name__ == "__main__":
    unittest.main()
