"""Exercise local builds with a tiny stand-in for the downloaded release."""

import hashlib
import io
import os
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
import MobilePerfMonitor as app


class BuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.build = Path(temp.name) / "test build"
        self.runtime = self.build / "runtime"
        self.build.mkdir(parents=True)
        data = io.BytesIO()
        with ZipFile(data, "w") as archive:
            for path in build_exe.ADB + ("LICENSES/NOTICE.txt", "MobilePerfMonitor.exe",
                                         "MobilePerfMonitor_config.json", "sessions/demo.json"):
                archive.writestr("MobilePerfMonitor/" + path, b"release")
            for path in build_exe.IOS:
                if path == build_exe.IOS[0]:
                    path = build_exe.V1_IOS_DIR + ".exe"
                archive.writestr("MobilePerfMonitor/" + build_exe.V1_IOS_DIR + "/" + path, b"helper")
        self.package = data.getvalue()
        values = {"PACKAGE_SHA256": hashlib.sha256(self.package).hexdigest(),
                  "IOS_SHA256": hashlib.sha256((ROOT / "src/ios_helper.py").read_bytes()
                                               .replace(b"\r\n", b"\n")).hexdigest()}
        constants = patch.multiple(build_exe, **values)
        constants.start()
        self.addCleanup(constants.stop)

    def test_bootstrap_repair_and_preserve_local_data(self):
        local = ["MobilePerfMonitor.exe", "MobilePerfMonitor_config.json", "sessions/demo.json"]
        (self.build / "sessions").mkdir()
        for name in local:
            (self.build / name).write_bytes(b"local")
        with patch.object(build_exe, "urlopen", return_value=io.BytesIO(self.package)) as get:
            build_exe.prepare_runtime(self.build)
            get.assert_called_once()
        self.assertTrue((self.runtime / "LICENSES/NOTICE.txt").exists())
        self.assertTrue((self.build / "examples/sample_session.json").exists())
        helper = self.runtime / "MobilePerfMonitorIOS"
        self.assertEqual((helper / "MobilePerfMonitorIOS.exe").read_bytes(), b"helper")
        self.assertEqual((helper / ".source-sha256").read_text(), build_exe.V1_IOS_SHA256)
        self.assertFalse((self.runtime / build_exe.V1_IOS_DIR).exists())
        with patch.object(build_exe, "runtime_package", side_effect=AssertionError("unneeded")):
            build_exe.prepare_runtime(self.build)
        (self.runtime / "AdbWinApi.dll").unlink()
        with patch.object(build_exe, "urlopen", side_effect=AssertionError("offline")):
            build_exe.prepare_runtime(self.build)
        self.assertEqual((self.runtime / "AdbWinApi.dll").read_bytes(), b"release")
        for name in local:
            self.assertEqual((self.build / name).read_bytes(), b"local")

    def test_reject_incorrect_download(self):
        with patch.object(build_exe, "urlopen", return_value=io.BytesIO(b"wrong")):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                build_exe.prepare_runtime(self.build)
        self.assertFalse((self.build / build_exe.PACKAGE).exists())
        self.assertFalse((self.runtime / "adb.exe").exists())

    def test_default_build_uses_project_and_explicit_override_still_works(self):
        with patch.dict(os.environ, {"MOBILEPERFMONITOR_BUILD_DIR": ""}), \
                patch.object(sys, "argv", ["build_exe.py", "--prepare-only"]), \
                patch.object(build_exe, "prepare_runtime") as prepare:
            build_exe.main()
            prepare.assert_called_once_with(ROOT)
            os.environ["MOBILEPERFMONITOR_BUILD_DIR"] = str(self.build)
            build_exe.main()
            prepare.assert_called_with(self.build.resolve())

    def test_rebuild_replaces_only_root_executable(self):
        def package(command):
            self.assertEqual(Path(command[-1]), ROOT / "packaging/MobilePerfMonitor.spec")
            staging = Path(command[command.index("--distpath") + 1])
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "MobilePerfMonitor.exe").write_bytes(b"new")

        (self.build / build_exe.PACKAGE).write_bytes(self.package)
        (self.build / "MobilePerfMonitor.exe").write_bytes(b"old")
        with patch.dict(os.environ, {"MOBILEPERFMONITOR_BUILD_DIR": str(self.build)}), \
                patch.object(sys, "argv", ["build_exe.py"]), \
                patch.object(build_exe, "build_python", return_value=sys.executable), \
                patch.object(build_exe.subprocess, "check_call", side_effect=package):
            build_exe.main()
            recording = self.build / "sessions/demo.json"
            recording.write_bytes(b"previous session")
            build_exe.main()
        self.assertEqual((self.build / "MobilePerfMonitor.exe").read_bytes(), b"new")
        self.assertFalse((self.build / "dist").exists())
        self.assertFalse((self.runtime / "MobilePerfMonitor.exe").exists())
        self.assertEqual(recording.read_bytes(), b"previous session")

    def test_old_download_bootstraps_new_location_offline(self):
        previous = self.build / "local" / "MobilePerfMonitor"
        previous.mkdir(parents=True)
        (previous / build_exe.PACKAGE).write_bytes(self.package)
        with patch.dict(os.environ, {"LOCALAPPDATA": str(previous.parent)}), \
                patch.object(build_exe, "ROOT", self.build), \
                patch.object(build_exe, "urlopen", side_effect=AssertionError("offline")):
            self.assertEqual(build_exe.runtime_package(self.build), previous / build_exe.PACKAGE)

    def test_previous_settings_are_read_once_new_settings_take_priority(self):
        previous = self.build / (app.LEGACY_NAME.lower() + "_config.json")
        previous.write_text('{"interval": 2}', encoding="utf-8")
        config = self.build / "MobilePerfMonitor_config.json"
        with patch.object(app, "CONFIG_PATH", str(config)):
            self.assertEqual(app.load_config(), {"interval": 2})
            self.assertTrue(app.save_config({"interval": 1}))
            self.assertTrue(config.exists())
            self.assertEqual(app.load_config(), {"interval": 1})
            self.assertEqual(previous.read_text(encoding="utf-8"), '{"interval": 2}')

    def test_wifi_transport_works_with_source_and_v1_helper(self):
        with patch.dict(os.environ, {"MOBILEPERFMONITOR_IOS_DEBUG": "1"}):
            env = app.ios_modern_env("phone", "mobdev2")
        for prefix in ("MOBILEPERFMONITOR", app.LEGACY_NAME.upper()):
            self.assertEqual(env[prefix + "_IOS_TRANSPORT"], "mobdev2")
            self.assertEqual(env[prefix + "_IOS_DEBUG"], "1")
        self.assertEqual(env["PYMOBILEDEVICE3_UDID"], "phone")
        self.assertIsNone(app.ios_modern_env("phone", "usbmux"))

    def test_sessions_stay_beside_the_executable_after_relocation(self):
        previous = self.build / "local" / "MobilePerfMonitor"
        config = self.build / "MobilePerfMonitor_config.json"
        with patch.object(app, "LOCAL_DATA_DIR", str(previous)), \
                patch.object(app, "BUILD_DIR", str(self.build)), \
                patch.object(app, "CONFIG_PATH", str(config)):
            expected = self.build / "sessions"
            self.assertEqual(Path(app.session_directory({})), expected)
            for mode in ("dist", "data"):
                old = {"data_dir": str(previous / mode / "sessions")}
                self.assertEqual(Path(app.session_directory(old)), expected)
            target = app.new_session_path(str(expected), "com.example", "")
            app.save_session(target, {"source": "latency"}, {"fps": [60]})
            self.assertEqual(Path(target).parent, expected)
            self.assertEqual(app.recent_session_files(str(expected)), [target])
            self.assertTrue(app.save_config({"data_dir": str(expected)}))
            saved = app.load_config()
            self.assertEqual(saved["data_dir"], "sessions")
            moved = self.build / "another folder"
            with patch.object(sys, "frozen", True, create=True), \
                    patch.object(sys, "executable", str(moved / "MobilePerfMonitor.exe")):
                self.assertEqual(Path(app.session_directory(saved)), moved / "sessions")
                custom = {"data_dir": str(self.build / "custom")}
                self.assertEqual(app.session_directory(custom), custom["data_dir"])
            self.assertFalse(previous.exists())

    def test_unavailable_folder_does_not_redirect_recordings(self):
        blocked = self.build / "sessions"
        blocked.write_bytes(b"not a directory")
        with self.assertRaises(OSError):
            app.new_session_path(str(blocked), "com.example", "")
        self.assertEqual(blocked.read_bytes(), b"not a directory")

    def test_modified_helper_rebuilt_once(self):
        (self.build / build_exe.PACKAGE).write_bytes(self.package)
        build_exe.prepare_runtime(self.build)
        with patch.object(build_exe, "IOS_SHA256", "previous"), \
                patch.object(build_exe.subprocess, "check_call") as rebuild:
            (self.runtime / "MobilePerfMonitorIOS/.source-sha256").write_text("previous")
            build_exe.prepare_runtime(self.build)
            build_exe.prepare_runtime(self.build)
        rebuild.assert_called_once()
        self.assertTrue(rebuild.call_args[0][0][-1].endswith("build_ios_helper.ps1"))

    def test_source_and_exe_use_the_same_tools(self):
        (self.build / build_exe.PACKAGE).write_bytes(self.package)
        with patch.object(app, "BUILD_DIR", str(self.build)):
            self.assertEqual(app.default_adb(), "adb")
            build_exe.prepare_runtime(self.build)
            self.assertEqual(app.default_adb(), str(self.runtime / "adb.exe"))
        with patch.object(sys, "frozen", True, create=True), \
                patch.object(sys, "executable", str(self.build / "MobilePerfMonitor.exe")), \
                patch.dict("os.environ", {"MOBILEPERFMONITOR_PYMOBILEDEVICE3": ""}):
            self.assertEqual(app.default_adb(), str(self.runtime / "adb.exe"))
            self.assertEqual(app.available_ios_modern_tool(),
                             str(self.runtime / "MobilePerfMonitorIOS/MobilePerfMonitorIOS.exe"))
