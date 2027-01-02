"""Unit tests for XCodeCross installer builder, post-install helpers and verification helpers."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load module {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bi = _load_module("xcross_build_installer_test", ROOT / "installer" / "build_installer.py")
pi = _load_module("xcross_post_install_test", ROOT / "installer" / "post_install.py")
pr = _load_module("xcross_python_runtime_test", ROOT / "tools" / "xcross_core" / "python_runtime.py")
vi = _load_module("xcross_verify_installer_test", ROOT / "installer" / "verify_installer.py") if os.name == "nt" else None


class PathHelpersTests(unittest.TestCase):
    def test_merge_path_entries_idempotent_case_insensitive(self):
        existing = "C:\\Tools\\bin;D:\\Other\\"
        additions = ["c:\\tools\\bin\\", "D:\\X\\app\\bin", "D:\\X\\app\\bin", ""]
        merged = pi.merge_path_entries(existing, additions)
        self.assertEqual(merged, "C:\\Tools\\bin;D:\\Other\\;D:\\X\\app\\bin")
        self.assertEqual(pi.merge_path_entries(merged, additions), merged)

    def test_merge_path_entries_expands_env_vars_for_dedup(self):
        existing = r"%SystemRoot%\System32"
        additions = [os.path.expandvars(r"%SystemRoot%\System32") + "\\"]
        merged = pi.merge_path_entries(existing, additions)
        self.assertEqual(len([p for p in merged.split(";") if p]), 1)

    def test_remove_path_entries_preserves_unrelated(self):
        existing = "C:\\Keep\\bin;D:\\Install\\bin;D:\\Install\\toolchain\\llvm\\bin;C:\\AlsoKeep"
        out = pi.remove_path_entries(existing, ["d:\\install\\BIN", "D:\\install\\toolchain\\llvm\\bin\\"])
        self.assertEqual(out, "C:\\Keep\\bin;C:\\AlsoKeep")

    def test_install_path_values(self):
        root = Path("X:") / "App"
        vals = pi.install_path_values(root)
        self.assertEqual(
            vals,
            [
                str(root / "bin"),
                str(root / "toolchain" / "llvm" / "bin"),
                str(root / "runtime" / "python"),
            ],
        )


class VersionAndTextTests(unittest.TestCase):
    def test_sanitize_version(self):
        self.assertEqual(bi.sanitize_version("v1.2.3"), ("1.2.3", "1.2.3.0"))
        self.assertEqual(bi.sanitize_version("0.0.0-dev.12"), ("0.0.0-dev.12", "0.0.0.0"))
        self.assertEqual(bi.sanitize_version("1.2.3.4"), ("1.2.3.4", "1.2.3.4"))
        self.assertEqual(bi.sanitize_version("99999.2.3"), ("99999.2.3", "65535.2.3.0"))
        self.assertEqual(bi.sanitize_version('a"b\nc'), ("abc", "0.0.0.0"))
        self.assertEqual(bi.sanitize_version(""), ("0.0.0", "0.0.0.0"))

    def test_normalize_crlf_bytes(self):
        self.assertEqual(bi.normalize_crlf_bytes(b"a\nb\r\nc\n"), b"a\r\nb\r\nc\r\n")


class FilterAndCopyTests(unittest.TestCase):
    def test_tracked_catalog_gz_not_ignored(self):
        self.assertFalse(bi.is_ignored_file_name("gpu_catalog_data.json.gz"))
        self.assertFalse(bi.is_ignored_dir_name("vendor"))

    def test_secrets_and_artifacts_ignored(self):
        for name in ("cert.p12", "key.pem", "prov.mobileprovision", ".env", ".env.local", "api_key.json"):
            self.assertTrue(bi.is_secret_name(name), name)
        self.assertFalse(bi.is_secret_name(".env.example"))
        for d in (".venv", "target", "__pycache__", "xcross-ide-host.exe.WebView2", "certs"):
            self.assertTrue(bi.is_ignored_dir_name(d), d)
        for f in ("foo.pyc", "foo.log", "foo.ipa", "foo.dmg"):
            self.assertTrue(bi.is_ignored_file_name(f), f)

    def test_copy_source_tree_filters_and_preserves_vendor(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            dst = Path(td) / "dst"
            (src / ".venv" / "Scripts").mkdir(parents=True)
            (src / ".venv" / "Scripts" / "python.exe").write_bytes(b"bad")
            (src / "target" / "release").mkdir(parents=True)
            (src / "target" / "release" / "out.exe").write_bytes(b"bad")
            (src / "app" / "WebView2").parent.mkdir(parents=True, exist_ok=True)
            (src / "app" / "WebView2").write_text("file named WebView2 should copy")
            (src / "ui" / "vendor").mkdir(parents=True)
            (src / "ui" / "vendor" / "loader.js").write_text("console.log(1)")
            (src / "data").mkdir()
            (src / "data" / "gpu_catalog_data.json.gz").write_bytes(b"\x1f\x8bdata")
            (src / "cert.p12").write_bytes(b"secret")
            (src / "main.py").write_text("print(1)")

            res = bi.copy_source_tree(src, dst)
            self.assertEqual(res["files"], 4)
            self.assertTrue((dst / "main.py").is_file())
            self.assertTrue((dst / "ui" / "vendor" / "loader.js").is_file())
            self.assertTrue((dst / "data" / "gpu_catalog_data.json.gz").is_file())
            self.assertTrue((dst / "app" / "WebView2").is_file())
            self.assertFalse((dst / ".venv").exists())
            self.assertFalse((dst / "target").exists())
            self.assertFalse((dst / "cert.p12").exists())

    def test_preflight_sources_empty_dir_fails(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(RuntimeError, "Missing required source files"):
                bi.preflight_sources(Path(td), strict_git_tracked=True)

    def test_find_python310_command_on_path(self):
        with self.assertRaises((FileNotFoundError, RuntimeError)):
            bi.find_python310("definitely-missing-python-xyz-123.exe")

    def test_assert_stage_complete(self):
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td)
            with self.assertRaisesRegex(RuntimeError, "register-xcross-associations.bat"):
                bi.assert_stage_complete(stage)
            for rel in sorted(set(bi.STAGE_REQUIRED_FILES) | set(bi.REQUIRED_PATHS)):
                p = stage / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"stub")
            bi.assert_stage_complete(stage)


class ToolLookupTests(unittest.TestCase):
    def test_find_seven_zip_skips_shim_without_dll(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            shim_dir = base / "shim"
            real_dir = base / "real"
            shim_dir.mkdir()
            real_dir.mkdir()
            shim_exe = shim_dir / "7z.exe"
            shim_exe.write_bytes(b"shim")
            shim_exe.chmod(0o755)
            real_exe = real_dir / "7z.exe"
            real_exe.write_bytes(b"real")
            real_exe.chmod(0o755)
            (real_dir / "7z.dll").write_bytes(b"dll")
            env = {
                "PATH": str(shim_dir) + os.pathsep + str(real_dir),
                "ChocolateyInstall": str(base / "no-choco"),
            }
            with unittest.mock.patch.dict(os.environ, env):
                found = bi.find_seven_zip()
            self.assertEqual(found, real_exe.resolve())

    def test_find_seven_zip_explicit_shim_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            shim = Path(td) / "7z.exe"
            shim.write_bytes(b"shim")
            with self.assertRaises(FileNotFoundError):
                bi.find_seven_zip(str(shim))

    def test_cleanup_embed_runtime_never_deletes_top_level_scripts(self):
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td) / "stage"
            src_scripts = stage / "scripts"
            src_scripts.mkdir(parents=True)
            marker = src_scripts / "register-xcross-associations.bat"
            marker.write_bytes(b"@echo off\r\n")
            rt_dir = stage / "runtime" / "python"
            pip_scripts = rt_dir / "Scripts"
            pip_scripts.mkdir(parents=True)
            (pip_scripts / "pymobiledevice3.exe").write_bytes(b"stub")
            sp = rt_dir / "Lib" / "site-packages"
            (sp / "__pycache__").mkdir(parents=True)
            (sp / "__pycache__" / "x.pyc").write_bytes(b"c")
            bi.cleanup_embed_runtime_artifacts(rt_dir)
            self.assertTrue(marker.is_file(), "top-level stage/scripts must survive runtime cleanup")
            self.assertFalse(pip_scripts.exists())
            self.assertFalse((sp / "__pycache__").exists())

    def test_nsis_core_creates_profiles_dir_without_sdk(self):
        nsi = (ROOT / "installer" / "xcodecross.nsi").read_text(encoding="utf-8")
        start = nsi.index('Section "-Core" SecCore')
        end = nsi.index("SectionEnd", start)
        body = nsi[start:end]
        self.assertIn('CreateDirectory "$INSTDIR\\profiles"', body)
        self.assertLess(body.index("core-7z-extract"), body.index('CreateDirectory "$INSTDIR\\profiles"'))


class PayloadVerifyTests(unittest.TestCase):
    def test_verify_payload_file_checks_size_and_sha(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            f = base / "pkg.tar.gz"
            data = b"hello sdk payload"
            f.write_bytes(data)
            entry = {
                "archive": "pkg.tar.gz",
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
            self.assertEqual(pi.verify_payload_file(base, entry), f)
            with self.assertRaisesRegex(RuntimeError, "size mismatch"):
                pi.verify_payload_file(base, dict(entry, size=len(data) + 1))
            with self.assertRaisesRegex(RuntimeError, "SHA256 mismatch"):
                pi.verify_payload_file(base, dict(entry, sha256="0" * 64))
            with self.assertRaisesRegex(RuntimeError, "Invalid archive name"):
                pi.verify_payload_file(base, dict(entry, archive="../pkg.tar.gz"))
            with self.assertRaisesRegex(RuntimeError, "Missing SDK archive"):
                pi.verify_payload_file(base, dict(entry, archive="absent.tar.gz"))


class RuntimePythonTests(unittest.TestCase):
    def test_find_runtime_python_priority(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            venv_py = root / "tools" / "xcross-deploy" / ".venv" / "Scripts" / "python.exe"
            inst_py = root / "runtime" / "python" / "python.exe"
            venv_py.parent.mkdir(parents=True)
            venv_py.write_bytes(b"")
            inst_py.parent.mkdir(parents=True)
            inst_py.write_bytes(b"")

            self.assertEqual(pr.find_runtime_python(root), venv_py.resolve())
            venv_py.unlink()
            self.assertEqual(pr.find_runtime_python(root), inst_py.resolve())
            cmd = pr.pymobiledevice3_command(root, "usb", "list")
            self.assertEqual(
                cmd,
                [str(inst_py.resolve()), "-X", "utf8", "-m", "pymobiledevice3", "usb", "list"],
            )
            inst_py.unlink()
            self.assertEqual(pr.find_runtime_python(root), Path(sys.executable))


@unittest.skipUnless(os.name == "nt", "Windows-only registry/safe_rmtree helpers")
class VerifyHelpersWindowsTests(unittest.TestCase):
    def test_bytes_encode_decode_roundtrip(self):
        raw = bytes(range(256))
        enc = vi._encode_data(raw)
        self.assertIsInstance(enc, dict)
        self.assertEqual(vi._decode_data(enc), raw)
        self.assertEqual(vi._decode_data("plain"), "plain")

    def test_safe_rmtree_does_not_follow_junction(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            target = base / "outside_target"
            target.mkdir()
            marker = target / "keep.txt"
            marker.write_text("do not delete", encoding="utf-8")

            parent = base / "tree with spaces"
            parent.mkdir()
            link = parent / "linked_sdk"
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
            if r.returncode != 0:
                self.skipTest(f"mklink /J unavailable: {r.stderr!r}")

            vi.safe_rmtree(parent)
            self.assertFalse(os.path.lexists(str(parent)))
            self.assertTrue(marker.is_file(), "junction target content must survive safe_rmtree")

    def test_safe_rmtree_deep_paths_over_max_path(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            outside = base / "outside"
            outside.mkdir()
            (outside / "keep.txt").write_text("keep", encoding="utf-8")
            cur = base / "deep"
            long_lp = "\\\\?\\" + str(cur)
            os.makedirs(long_lp, exist_ok=True)
            for i in range(18):
                seg = f"segment_{i:02d}_abcdefghij"
                long_lp = long_lp + "\\" + seg
                os.mkdir(long_lp)
                if i == 2:
                    link_lp = long_lp + "\\jlink"
                    subprocess.run(["cmd", "/c", "mklink", "/J", link_lp, str(outside)], capture_output=True, check=True)
            leaf_file = long_lp + "\\leaf.txt"
            with open(leaf_file, "w", encoding="utf-8") as fp:
                fp.write("x")
            self.assertGreater(len(leaf_file), 300)

            vi.safe_rmtree(cur)
            self.assertFalse(os.path.lexists(str(cur)))
            self.assertTrue((outside / "keep.txt").is_file())


@unittest.skipUnless(os.name == "nt", "Windows-only NTFS junction tests")
class SdkExtractorJunctionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.xce = _load_module("xcross_sdk_extract_test", ROOT / "tools" / "sdk-extractor" / "xcross_sdk_extract.py")

    def test_native_junction_and_cyclic_symlink_guard(self):
        xce = self.xce
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "MacOSX.sdk"
            (root / "Versions" / "2.6" / "Headers" / "ruby").mkdir(parents=True)
            (root / "Versions" / "2.6" / "Headers" / "ruby" / "ruby.h").write_text("hdr", encoding="utf-8")
            stats = xce.MaterializeStats()
            syms = [
                xce.SymlinkRecord(rel_path="Versions/Current", target="2.6"),
                xce.SymlinkRecord(rel_path="Headers", target="Versions/Current/Headers"),
                xce.SymlinkRecord(rel_path="Versions/2.6/Headers/ruby/ruby", target="."),
            ]
            xce.materialize_symlinks(root, syms, stats)
            self.assertGreaterEqual(stats.junctions, 2)
            self.assertTrue(xce._is_junction(root / "Versions" / "Current"))
            self.assertTrue((root / "Headers" / "ruby" / "ruby.h").is_file())
            self.assertFalse(os.path.lexists(str(root / "Versions" / "2.6" / "Headers" / "ruby" / "ruby")))
            self.assertEqual(stats.unresolved_links, [])
            vi.safe_rmtree(root)
            self.assertFalse(os.path.lexists(str(root)))


if __name__ == "__main__":
    unittest.main()
