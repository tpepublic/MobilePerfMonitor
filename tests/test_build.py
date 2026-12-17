"""Exercise local builds with a tiny stand-in for the downloaded release."""

import hashlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))
import build_exe
import myperfdog


class BuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.build = Path(temp.name) / "test build"
        self.dist = self.build / "dist"
        self.dist.mkdir(parents=True)
        data = io.BytesIO()
        with ZipFile(data, "w") as archive:
            for path in build_exe.ADB + ("LICENSES/NOTICE.txt", "MyPerfdog.exe",
                                         "myperfdog_config.json", "sessions/demo.json"):
                archive.writestr("MobilePerfMonitor/" + path, b"release")
            for path in build_exe.IOS:
                archive.writestr("MobilePerfMonitor/MyPerfdogIOS/" + path, b"helper")
        self.package = data.getvalue()
        values = {"PACKAGE_SHA256": hashlib.sha256(self.package).hexdigest(),
                  "IOS_SHA256": hashlib.sha256((ROOT / "src/ios_helper.py").read_bytes()
                                               .replace(b"\r\n", b"\n")).hexdigest()}
        constants = patch.multiple(build_exe, **values)
        constants.start()
        self.addCleanup(constants.stop)

    def test_bootstrap_repair_and_preserve_local_data(self):
        local = ["MyPerfdog.exe", "myperfdog_config.json", "sessions/demo.json"]
        (self.dist / "sessions").mkdir()
        for name in local:
            (self.dist / name).write_bytes(b"local")
        with patch.object(build_exe, "urlopen", return_value=io.BytesIO(self.package)) as get:
            build_exe.prepare_runtime(self.build)
            get.assert_called_once()
        self.assertTrue((self.dist / "LICENSES/NOTICE.txt").exists())
        self.assertTrue((self.dist / "examples/sample_session.json").exists())
        (self.dist / "AdbWinApi.dll").unlink()
        with patch.object(build_exe, "urlopen", side_effect=AssertionError("offline")):
            build_exe.prepare_runtime(self.build)
        self.assertEqual((self.dist / "AdbWinApi.dll").read_bytes(), b"release")
        for name in local:
            self.assertEqual((self.dist / name).read_bytes(), b"local")

    def test_reject_incorrect_download(self):
        with patch.object(build_exe, "urlopen", return_value=io.BytesIO(b"wrong")):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                build_exe.prepare_runtime(self.build)
        self.assertFalse((self.build / build_exe.PACKAGE).exists())
        self.assertFalse((self.dist / "adb.exe").exists())

    def test_modified_helper_rebuilt_once(self):
        (self.build / build_exe.PACKAGE).write_bytes(self.package)
        build_exe.prepare_runtime(self.build)
        with patch.object(build_exe, "IOS_SHA256", "previous"), \
                patch.object(build_exe.subprocess, "check_call") as rebuild:
            (self.dist / "MyPerfdogIOS/.source-sha256").write_text("previous")
            build_exe.prepare_runtime(self.build)
            build_exe.prepare_runtime(self.build)
        rebuild.assert_called_once()
        self.assertTrue(rebuild.call_args[0][0][-1].endswith("build_ios_helper.ps1"))

    def test_source_and_exe_use_the_same_tools(self):
        (self.build / build_exe.PACKAGE).write_bytes(self.package)
        with patch.object(myperfdog, "BUILD_DIR", str(self.build)):
            self.assertEqual(myperfdog.default_adb(), "adb")
            build_exe.prepare_runtime(self.build)
            self.assertEqual(myperfdog.default_adb(), str(self.dist / "adb.exe"))
        with patch.object(sys, "frozen", True, create=True), \
                patch.object(sys, "executable", str(self.dist / "MyPerfdog.exe")), \
                patch.dict("os.environ", {"MYPERFDOG_PYMOBILEDEVICE3": ""}):
            self.assertEqual(myperfdog.default_adb(), str(self.dist / "adb.exe"))
            self.assertEqual(myperfdog.available_ios_modern_tool(),
                             str(self.dist / "MyPerfdogIOS/MyPerfdogIOS.exe"))
