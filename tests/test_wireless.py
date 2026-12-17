"""Exercise Android startup and reconnect without a phone, Tk or a real ADB server."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import myperfdog as app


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

    def run_now(self, work, done):
        self.assertFalse(self.ui._busy)
        self.ui._busy = True
        try:
            result, error = work(), None
        except app.ToolError as exc:
            result, error = None, str(exc)
        self.ui._finish_async(done, result, error)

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
