"""Exercise Android startup and reconnect without a phone, Tk or a real ADB server."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import MobilePerfMonitor as app


class AndroidWirelessTests(unittest.TestCase):
    usb = "test-phone"
    wifi = "192.0.2.10:5555"
    package = "com.example.game"
    layer = "SurfaceView[com.example.game/.Main](BLAST)#42"

    def setUp(self):
        ui = self.ui = app.NativeFPSApp.__new__(app.NativeFPSApp)
        ui.adb = "adb"
        ui.hub = app.CollectorHub("latency", "", self.package, 1, 60, ui.adb, self.wifi)
        ui._busy = ui._starting_ios = ui.explicit_layer = False
        ui._start_pending = ui._closed = False
        ui._refresh_pending = ui._ios_scanning = ui._adb_checking = False
        ui._device_scan = ui._next_adb_check = 0
        ui._resume_device_id = ui._retry_package_serial = None
        ui.root, ui.pkg_combo, ui.ios_tool = Mock(), {}, "ios"
        ui._preferred_serial = self.wifi
        ui._preferred_device_id = self.usb
        ui._known_wifi_targets = {self.usb: self.wifi}
        ui._device_map = {"Wi-Fi": self.wifi}
        ui._device_ids = {self.wifi: self.usb}
        ui._device_platforms = {self.wifi: "android"}
        ui.serial_var = Mock()
        ui.serial_var.get.return_value = "Wi-Fi"
        ui.serial_var.set.side_effect = lambda value: setattr(ui.serial_var.get, "return_value", value)
        ui.pkg_var = Mock()
        ui.pkg_var.get.return_value = self.package
        ui.source_var = Mock()
        ui.source_var.get.return_value = "auto"
        ui.layer_var, ui.status_var, ui.error_var = Mock(), Mock(), Mock()
        ui.messagebox, ui.wifi_button, ui.device_combo = Mock(), Mock(), {}
        ui._save_cfg, ui._begin_collection = Mock(), Mock()
        ui._async = self.run_now
        self.offline = app.ToolError("adb: device '%s' not found" % self.wifi)
        fake = patch.object(app, "_run_adb", side_effect=AssertionError("Unexpected ADB call"))
        fake.start()
        self.addCleanup(fake.stop)
        log = patch.object(app, "write_ui_log")
        log.start()
        self.addCleanup(log.stop)

    def run_now(self, work, done, concurrent=False):
        if concurrent:
            done(work(), None)
            return
        self.assertFalse(self.ui._busy)
        self.ui._busy = True
        try:
            result, error = work(), None
        except app.ToolError as exc:
            result, error = None, str(exc)
        self.ui._finish_async(done, result, error)

    def test_android_packages_show_before_ios_and_stay_selected(self):
        def scan_ios(tool):
            self.assertEqual(self.ui.pkg_combo["values"], [self.package])
            self.assertFalse(self.ui._busy)
            return [{"udid": "0" * 24, "name": "iPhone"}]

        with patch.object(app, "get_devices", return_value=[self.usb]), \
                patch.object(app, "adb_device_id", return_value=self.usb), \
                patch.object(app, "adb_shell", return_value="Phone"), \
                patch.object(app, "list_packages", return_value=[self.package]) as packages, \
                patch.object(app, "list_ios_devices", side_effect=scan_ios):
            self.ui._load_devices()
        self.assertEqual(self.ui._serial(), self.usb)
        self.assertEqual(len(self.ui.device_combo["values"]), 2)
        packages.assert_called_once_with("adb", self.usb)

    def test_usb_recovers_if_phone_disappears_between_detection_and_package_read(self):
        ui = self.ui
        ui._preferred_serial = self.usb
        ui._known_wifi_targets = {}
        ui._device_map = {"USB": self.usb}
        ui._device_platforms = {self.usb: "android"}
        ui._device_ids = {self.usb: self.usb}
        ui.serial_var.set("USB")
        with patch.object(app, "list_packages", side_effect=[
                app.ToolError("adb.exe: device 'test-phone' not found"), [self.package]]), \
                patch.object(app, "get_devices", return_value=[]), \
                patch.object(app, "connect_adb_mdns_devices"), \
                patch.object(app, "adb_device_id", return_value=self.usb), \
                patch.object(app, "adb_shell", return_value="Phone"), \
                patch.object(app, "adb_device_states", return_value={self.usb: "device"}):
            ui._load_packages()
            self.assertEqual(ui._serial(), "")
            self.assertFalse(ui.pkg_combo["values"])
            ui._next_adb_check = 0
            ui._watch_android()
        self.assertEqual(ui._serial(), self.usb)
        self.assertEqual(ui.pkg_combo["values"], [self.package])
        self.assertIsNone(ui._retry_package_serial)
        ui.error_var.set.assert_called_with("")
        ui._begin_collection.assert_not_called()

    def test_same_serial_recovers_after_package_retry_fails(self):
        ui = self.ui
        with patch.object(app, "list_packages", side_effect=[self.offline, [self.package]]), \
                patch.object(app, "adb_device_states", return_value={self.wifi: "device"}):
            ui._load_packages(reconnect=False)
            self.assertEqual(ui._retry_package_serial, self.wifi)
            ui._watch_android()
        self.assertEqual(ui.pkg_combo["values"], [self.package])
        self.assertIsNone(ui._retry_package_serial)

    def test_refresh_click_while_busy_is_queued(self):
        self.ui._busy = True
        self.ui._load_devices()
        self.ui._finish_async(lambda *_: None, None, None)
        self.ui.root.after.assert_called_once_with(0, self.ui._load_devices)

    def test_waiting_for_authorization_and_no_poll_during_recording_or_replay(self):
        ui = self.ui
        ui._device_map.clear()
        ui._device_platforms.clear()
        with patch.object(app, "run_cmd", return_value=(
                "List of devices attached\nphone\tunauthorized\nold\toffline\n")) as run:
            ui._watch_android()
            self.assertIn("USB", ui.status_var.set.call_args[0][0])
            ui._next_adb_check = 0
            ui.hub.running = True
            ui._watch_android()
            ui.hub.running = False
            ui.hub.replay_series = {}
            ui._watch_android()
            run.assert_called_once()

    def test_wireless_selection_wins_when_usb_is_listed_first(self):
        labels = {"USB": self.usb, "Wi-Fi": self.wifi}
        identities = {self.usb: self.usb, self.wifi: self.usb}
        self.assertEqual(app.match_device_label(labels, identities, self.wifi, self.usb), "Wi-Fi")

    def test_start_recovers_after_adb_server_restart(self):
        with patch.object(app, "adb_device_id", side_effect=[self.offline, self.usb, self.usb]), \
                patch.object(app, "get_devices", side_effect=[[], [self.wifi]]), \
                patch.object(app, "connect_adb_target", return_value=self.usb) as connect, \
                patch.object(app, "adb_shell", return_value="Phone"), \
                patch.object(app, "device_screen_asleep", return_value=False), \
                patch.object(app, "app_is_foreground", return_value=True), \
                patch.object(app, "fetch_app_pid", return_value=42), \
                patch.object(app, "pick_layer", return_value=(self.layer, [self.layer])), \
                patch.object(app, "fetch_latency", return_value=(16666666, [(1, 1, 1), (2, 2, 2)])):
            self.ui._start()
        connect.assert_called_once_with("adb", self.wifi, timeout=7)
        self.ui._begin_collection.assert_called_once_with(self.wifi, self.package, self.layer, "latency")
        self.ui.messagebox.showerror.assert_not_called()

    def test_different_phone_at_same_address_is_rejected_before_launch(self):
        with patch.object(app, "adb_device_id", return_value="other-phone"), \
                patch.object(app, "launch_android_app") as launch, patch.object(app, "write_ui_log"):
            self.ui._start()
        launch.assert_not_called()
        self.ui._begin_collection.assert_not_called()
        self.ui.messagebox.showerror.assert_called_once()

    def test_reconnect_attempts_are_bounded(self):
        with patch.object(app, "adb_device_id", side_effect=[self.offline, self.usb, self.offline]), \
                patch.object(app, "get_devices", return_value=[self.wifi]) as devices, \
                patch.object(app, "adb_shell", return_value="Phone"):
            self.ui._start()
        devices.assert_called_once()
        self.ui._begin_collection.assert_not_called()
        self.ui.messagebox.showerror.assert_called_once()


if __name__ == "__main__":
    unittest.main()
