"""
tests/test_v233_features.py - Unit tests for Pravda Translations v2.3.3:
- Draggable CC placement (lock/unlock mode, Win32 flags, drag emit, multi-monitor clamp,
  unplugged monitor fallback, preset reset, SettingsDialog auto-relock on close/reject/accept)
- Startup UpdateNotificationBanner (hidden by default, shown only on update_available,
  silent on up_to_date / error, click opens release URL + toast, dismiss hides banner)
- SingleInstanceGuard (blocks duplicate + emits showRequested, stale socket recovery,
  --relaunch waits for old instance release, build_relaunch_command dedupes --relaunch)

Run with: python -m unittest tests/test_v233_features.py -v
"""

import os
import sys
import time
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from PyQt6.QtCore import QPointF, QRect, Qt
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtNetwork import QLocalServer
from PyQt6.QtWidgets import QApplication

import config
import app as pravda_app
from ui_components import (
    CaptionOverlayWindow, SettingsDialog, UpdateNotificationBanner, compute_cc_position,
)

_QT_APP = QApplication.instance() or QApplication([])


class TestVersionAndDefaults(unittest.TestCase):
    def test_version_233_and_cc_defaults_outside_restart_keys(self):
        self.assertEqual(config.APP_VERSION, "2.3.5")
        self.assertIs(config.DEFAULT_SETTINGS["cc_custom_pos"], False)
        self.assertIsNone(config.DEFAULT_SETTINGS["cc_x"])
        self.assertIsNone(config.DEFAULT_SETTINGS["cc_y"])
        for k in ("cc_custom_pos", "cc_x", "cc_y"):
            self.assertNotIn(k, pravda_app.PravdaWindow.RESTART_KEYS)
            self.assertNotIn(k, SettingsDialog.RESTART_KEYS)

    def test_settings_apply_button_visibility_and_tutorial_flag(self):
        cfg = {**config.DEFAULT_SETTINGS, "has_seen_settings_tutorial": False, "font_size": 15}
        dlg = SettingsDialog(cfg)
        try:
            self.assertTrue(dlg.apply_btn.isHidden())
            self.assertFalse(dlg.close_btn.isHidden())
            # Tutorial completion flag does not dirty Settings or reveal Apply & Close
            dlg._set("has_seen_settings_tutorial", True)
            self.assertTrue(dlg.apply_btn.isHidden())
            # Live change reveals Apply & Close; reverting hides it again
            dlg._set("font_size", 18)
            self.assertFalse(dlg.apply_btn.isHidden())
            self.assertEqual(dlg.apply_btn.text(), "Apply && Close")
            self.assertTrue(dlg.restart_notice.isHidden())
            dlg._set("font_size", 15)
            self.assertTrue(dlg.apply_btn.isHidden())
        finally:
            dlg.close()

    def test_parse_optional_int(self):
        self.assertEqual(config.parse_optional_int(120), 120)
        self.assertEqual(config.parse_optional_int("45"), 45)
        self.assertEqual(config.parse_optional_int(-300.4), -300)
        self.assertIsNone(config.parse_optional_int(None))
        self.assertIsNone(config.parse_optional_int("bad"))
        self.assertIsNone(config.parse_optional_int(True))
        self.assertIsNone(config.parse_optional_int(float("nan")))


class TestDraggableCC(unittest.TestCase):
    def test_compute_cc_position_multi_monitor_and_fallback(self):
        s1 = QRect(0, 0, 1920, 1040)
        s2 = QRect(1920, 0, 1280, 1000)

        # Valid position on second monitor stays inside second monitor
        x, y, avail = compute_cc_position(500, 90, "bottom", True, 2100, 300, screens=[s1, s2])
        self.assertEqual((x, y), (2100, 300))
        self.assertEqual(avail, s2)

        # Partially off-edge clamps inside intersecting monitor
        x, y, avail = compute_cc_position(500, 90, "bottom", True, 3000, 980, screens=[s1, s2])
        self.assertEqual(x, s2.right() - 500 + 1)
        self.assertEqual(y, s2.bottom() - 90 + 1)

        # Disconnected monitor (no intersection) falls back to primaryScreen preset
        x, y, _ = compute_cc_position(500, 90, "top", True, 5000, 5000, screens=[s1])
        primary = _QT_APP.primaryScreen().availableGeometry()
        self.assertEqual(x, primary.x() + (primary.width() - 500) // 2)
        self.assertEqual(y, primary.y() + 32)

    def test_drag_mode_toggle_flags_placeholder_and_drag_emit(self):
        cfg = {**config.DEFAULT_SETTINGS, "cc_width": 500, "cc_height": 90}
        ov = CaptionOverlayWindow(cfg)
        try:
            ov.set_enabled(True)
            self.assertFalse(ov.is_drag_mode())
            self.assertEqual(ov.orig_lbl.text(), "Closed captions active")
            self.assertTrue(bool(ov.windowFlags() & Qt.WindowType.WindowTransparentForInput))
            self.assertTrue(bool(ov.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus))
            self.assertNotIn("dashed #E5533D", ov.pill.styleSheet())

            emitted = []
            ov.positionChanged.connect(lambda x, y: emitted.append((x, y)))

            ov.set_drag_mode(True)
            self.assertTrue(ov.is_drag_mode())
            self.assertTrue(ov.isVisible())
            self.assertEqual(ov.orig_lbl.text(), "Drag to reposition — lock when done")
            self.assertFalse(bool(ov.windowFlags() & Qt.WindowType.WindowTransparentForInput))
            self.assertFalse(bool(ov.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus))
            self.assertIn("dashed #E5533D", ov.pill.styleSheet())
            self.assertEqual(ov.cursor().shape(), Qt.CursorShape.SizeAllCursor)

            # Simulate drag gesture across widget
            start_pos = ov.pos()
            press_g = QPointF(start_pos.x() + 40, start_pos.y() + 20)
            move_g = QPointF(start_pos.x() + 120, start_pos.y() + 75)
            ov.mousePressEvent(QMouseEvent(
                QMouseEvent.Type.MouseButtonPress, QPointF(40, 20), press_g,
                Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
            ))
            ov.mouseMoveEvent(QMouseEvent(
                QMouseEvent.Type.MouseMove, QPointF(120, 75), move_g,
                Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
            ))
            ov.mouseReleaseEvent(QMouseEvent(
                QMouseEvent.Type.MouseButtonRelease, QPointF(120, 75), move_g,
                Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            ))
            self.assertEqual(len(emitted), 1)
            self.assertEqual(emitted[0], (start_pos.x() + 80, start_pos.y() + 55))

            # Locking back restores click-through flags and uniform border
            ov.set_drag_mode(False)
            self.assertFalse(ov.is_drag_mode())
            self.assertEqual(ov.orig_lbl.text(), "Closed captions active")
            self.assertTrue(bool(ov.windowFlags() & Qt.WindowType.WindowTransparentForInput))
            self.assertTrue(bool(ov.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus))
            self.assertNotIn("dashed #E5533D", ov.pill.styleSheet())
        finally:
            ov.close()

    def test_settings_dialog_move_reset_preset_and_auto_relock(self):
        cfg = {
            **config.DEFAULT_SETTINGS,
            "has_seen_settings_tutorial": True,
            "cc_enabled": False,
            "cc_custom_pos": True,
            "cc_x": 120,
            "cc_y": 140,
        }
        dlg = SettingsDialog(cfg)
        try:
            changes = []
            drags = []
            resets = []
            dlg.settingsChanged.connect(lambda c: changes.append(c))
            dlg.ccDragModeChanged.connect(lambda on: drags.append(on))
            dlg.ccResetPositionRequested.connect(lambda: resets.append(True))

            # Move CC Box auto-enables CC when off and enters drag mode
            dlg.cc_move_btn.setChecked(True)
            self.assertEqual(dlg.cc_move_btn.text(), "Lock CC Position")
            self.assertIn({"cc_enabled": True}, changes)
            self.assertEqual(drags[-1], True)

            # Reset Position clears custom coords
            dlg.cc_reset_pos_btn.click()
            self.assertEqual(len(resets), 1)
            self.assertFalse(dlg.s["cc_custom_pos"])
            self.assertIsNone(dlg.s["cc_x"])
            self.assertIsNone(dlg.s["cc_y"])

            # Changing Caption position preset clears custom coords
            dlg.s["cc_custom_pos"] = True
            dlg.s["cc_x"] = 50
            dlg.s["cc_y"] = 60
            dlg.cc_pos_combo.setCurrentIndex(dlg.cc_pos_combo.findData("top"))
            self.assertFalse(dlg.s["cc_custom_pos"])
            self.assertIsNone(dlg.s["cc_x"])

            # Auto-relock on close/reject/accept
            dlg.reject()
            self.assertEqual(drags[-1], False)
            self.assertFalse(dlg.cc_move_btn.isChecked())
            self.assertEqual(dlg.cc_move_btn.text(), "Move CC Box")

            dlg.cc_move_btn.setChecked(True)
            dlg.accept()
            self.assertEqual(drags[-1], False)
            self.assertFalse(dlg.cc_move_btn.isChecked())
        finally:
            dlg.close()


class TestUpdateNotificationBanner(unittest.TestCase):
    def test_banner_hidden_show_click_and_dismiss(self):
        banner = UpdateNotificationBanner()
        self.assertTrue(banner.isHidden())

        clicked_urls = []
        dismissed = []
        banner.updateClicked.connect(lambda u: clicked_urls.append(u))
        banner.dismissed.connect(lambda: dismissed.append(True))

        url = "https://github.com/progamer132/pravda-translations/releases/tag/v2.4.0"
        banner.show_update("v2.4.0", url)
        self.assertFalse(banner.isHidden())
        self.assertEqual(banner.action_btn.text(), "Update available (v2.4.0) — Click to update")

        banner.action_btn.click()
        self.assertEqual(clicked_urls, [url])

        # Dismiss does not fire updateClicked
        banner.dismiss_btn.click()
        self.assertTrue(banner.isHidden())
        self.assertEqual(clicked_urls, [url])
        self.assertEqual(dismissed, [True])

    def test_startup_update_handler_only_shows_on_newer(self):
        with patch.object(pravda_app, "save_settings"), \
             patch.object(pravda_app, "load_settings", return_value={**config.DEFAULT_SETTINGS, "has_seen_tutorial": True}), \
             patch.object(pravda_app.keyboard, "add_hotkey", return_value=1), \
             patch.object(pravda_app.keyboard, "remove_hotkey"):
            win = pravda_app.PravdaWindow()
        try:
            self.assertTrue(win.update_banner.isHidden())

            # Up-to-date and error responses remain silent & hidden
            win._on_startup_update_check_done({"status": "up_to_date", "message": "You're up to date"})
            self.assertTrue(win.update_banner.isHidden())
            win._on_startup_update_check_done({"status": "error", "message": "Offline"})
            self.assertTrue(win.update_banner.isHidden())

            # Newer version shows clickable banner and click opens browser + toast
            url = "https://github.com/progamer132/pravda-translations/releases/tag/v2.4.0"
            win._on_startup_update_check_done({"status": "update_available", "latest_version": "v2.4.0", "url": url})
            self.assertFalse(win.update_banner.isHidden())
            with patch.object(pravda_app.webbrowser, "open") as mock_open:
                win.update_banner.action_btn.click()
                mock_open.assert_called_once_with(url)
        finally:
            win.close()


class TestSingleInstanceGuard(unittest.TestCase):
    def _unique_name(self, tag: str) -> str:
        return f"PravdaTest_{tag}_{os.getpid()}_{time.monotonic_ns()}"

    def test_blocks_duplicate_and_signals_first_instance(self):
        name = self._unique_name("dup")
        g1 = pravda_app.SingleInstanceGuard(name)
        g2 = pravda_app.SingleInstanceGuard(name)
        signals = []
        g1.showRequested.connect(lambda: signals.append("SHOW"))
        try:
            self.assertTrue(g1.acquire(is_relaunch=False))

            # Run g2 in a helper thread so g1's Qt event loop processes newConnection
            result = {}

            def run_second():
                result["ok"] = g2.acquire(is_relaunch=False)

            t = threading.Thread(target=run_second)
            t.start()
            deadline = time.monotonic() + 2.0
            while t.is_alive() and time.monotonic() < deadline:
                _QT_APP.processEvents()
                time.sleep(0.01)
            t.join(timeout=1.0)
            for _ in range(10):
                _QT_APP.processEvents()
                time.sleep(0.01)

            self.assertFalse(result.get("ok"))
            self.assertEqual(signals, ["SHOW"])
        finally:
            g2.release()
            g1.release()

    def test_stale_socket_recovery_and_relaunch_wait(self):
        name = self._unique_name("relaunch")
        QLocalServer.removeServer(name)
        g1 = pravda_app.SingleInstanceGuard(name)
        g2 = pravda_app.SingleInstanceGuard(name)
        try:
            self.assertTrue(g1.acquire(is_relaunch=False))

            # Release g1 on the owning Qt thread after 200ms while g2 retries with is_relaunch=True
            from PyQt6.QtCore import QTimer
            QTimer.singleShot(200, g1.release)
            result = {}

            def run_relaunch():
                result["ok"] = g2.acquire(is_relaunch=True, retry_timeout_s=2.0, retry_interval_ms=60)

            t = threading.Thread(target=run_relaunch)
            t.start()
            deadline = time.monotonic() + 3.0
            while t.is_alive() and time.monotonic() < deadline:
                _QT_APP.processEvents()
                time.sleep(0.01)
            t.join(timeout=1.0)
            self.assertTrue(result.get("ok"))
        finally:
            g1.release()
            g2.release()

    def test_relaunch_releases_guard_before_spawn(self):
        name = self._unique_name("spawn_order")
        guard = pravda_app.SingleInstanceGuard(name)
        self.assertTrue(guard.acquire(is_relaunch=False))
        events = []
        orig_release = guard.release

        def tracked_release():
            events.append("release")
            orig_release()

        def fake_popen(cmd, **_kwargs):
            events.append(("popen", cmd))
            return None

        with patch.object(pravda_app, "save_settings"), \
             patch.object(pravda_app, "load_settings", return_value={**config.DEFAULT_SETTINGS, "has_seen_tutorial": True}), \
             patch.object(pravda_app.keyboard, "add_hotkey", return_value=1), \
             patch.object(pravda_app.keyboard, "remove_hotkey"):
            win = pravda_app.PravdaWindow()
        win.set_instance_guard(guard)
        try:
            with patch.object(guard, "release", side_effect=tracked_release), \
                 patch.object(pravda_app.subprocess, "Popen", side_effect=fake_popen):
                win._restart_application()
            self.assertEqual(events[0], "release")
            self.assertEqual(events[1][0], "popen")
            self.assertIn("--relaunch", events[1][1])
        finally:
            orig_release()


if __name__ == "__main__":
    unittest.main()
