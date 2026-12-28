"""
tests/test_v22_features.py - Unit tests for Pravda Translations v2.2.0:
- clamp_ui_scale() bounds, snapping, and invalid input fallbacks
- updater version parsing/comparison & mocked GitHub Releases API responses
- SettingsDialog ui_scale RESTART_KEYS staging, compact elided update header,
  and 9-step interactive Settings tutorial (immediate persistence outside RESTART_KEYS)
- CaptionOverlayWindow positioning, idle hide/clear, Win32 exstyle safeguard,
  rail_cc placement under rail_apps, and subtitle-credit filtering on CC

Run with: python -m unittest tests/test_v22_features.py -v
"""

import os
import sys
import unittest
from unittest.mock import patch, MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import requests
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtWidgets import QApplication, QComboBox, QSlider, QSpinBox

import config
import updater
import app as pravda_app
from ui_components import SettingsDialog, CaptionOverlayWindow

_QT_APP = QApplication.instance() or QApplication([])


class TestUiScaleClamp(unittest.TestCase):
    def test_clamp_ui_scale_values(self):
        self.assertEqual(config.clamp_ui_scale(0.1), 0.75)
        self.assertEqual(config.clamp_ui_scale(0.75), 0.75)
        self.assertEqual(config.clamp_ui_scale(1.0), 1.0)
        self.assertEqual(config.clamp_ui_scale(1.23), 1.25)
        self.assertEqual(config.clamp_ui_scale(1.5), 1.5)
        self.assertEqual(config.clamp_ui_scale(3.0), 1.5)
        self.assertEqual(config.clamp_ui_scale("bad"), 1.0)
        self.assertEqual(config.clamp_ui_scale(None), 1.0)
        self.assertEqual(config.clamp_ui_scale(float("nan")), 1.0)
        self.assertEqual(config.clamp_ui_scale(float("inf")), 1.0)

    def test_clamp_cc_dimensions(self):
        self.assertEqual(config.clamp_cc_width(100), 360)
        self.assertEqual(config.clamp_cc_width(760), 760)
        self.assertEqual(config.clamp_cc_width(9999), 1400)
        self.assertEqual(config.clamp_cc_width("bad"), 760)
        self.assertEqual(config.clamp_cc_width(None), 760)
        self.assertEqual(config.clamp_cc_height(10), 56)
        self.assertEqual(config.clamp_cc_height(96), 96)
        self.assertEqual(config.clamp_cc_height(999), 240)
        self.assertEqual(config.clamp_cc_height(float("nan")), 96)
        self.assertEqual(config.clamp_cc_font_size(5), 14)
        self.assertEqual(config.clamp_cc_font_size(22), 22)
        self.assertEqual(config.clamp_cc_font_size(99), 38)
        self.assertEqual(config.clamp_cc_font_size("bad"), 22)


class TestRelaunchCommand(unittest.TestCase):
    def test_build_relaunch_command_frozen_and_dev(self):
        self.assertEqual(
            pravda_app.build_relaunch_command(True, r"C:\Apps\Pravda Translations.exe", r"C:\dev\app.py", ["--reset-scale", "--relaunch", "--foo"]),
            [r"C:\Apps\Pravda Translations.exe", "--foo", "--relaunch"],
        )
        cmd = pravda_app.build_relaunch_command(False, r"C:\Python\python.exe", r"C:\dev\app.py", ["--reset-scale"])
        self.assertEqual(cmd[0], r"C:\Python\python.exe")
        self.assertTrue(cmd[1].endswith("app.py"))
        self.assertEqual(cmd[2], "--relaunch")
        self.assertEqual(len(cmd), 3)

    def test_build_relaunch_env_strips_qt_scale_factor(self):
        env = pravda_app.build_relaunch_env({"PATH": "C:\\bin", "QT_SCALE_FACTOR": "1.25", "FOO": "bar"})
        self.assertNotIn("QT_SCALE_FACTOR", env)
        self.assertEqual(env["PATH"], "C:\\bin")
        self.assertEqual(env["FOO"], "bar")


class TestUpdater(unittest.TestCase):
    def test_version_comparisons(self):
        self.assertFalse(updater.is_newer_version("v2.2.0", "2.2.0"))
        self.assertFalse(updater.is_newer_version("v2.2", "2.2.0"))
        self.assertTrue(updater.is_newer_version("v2.3.0", "2.2.0"))
        self.assertTrue(updater.is_newer_version("v2.10.0", "2.2.0"))
        self.assertFalse(updater.is_newer_version("v2.1.9", "2.2.0"))
        self.assertTrue(updater.is_newer_version("v2.3.0-beta", "2.2.0"))
        self.assertFalse(updater.is_newer_version("not-a-version", "2.2.0"))

    def test_check_latest_release_responses(self):
        # 200 newer
        resp_new = MagicMock(status_code=200)
        resp_new.json.return_value = {"tag_name": "v2.3.0", "html_url": "https://github.com/progamer132/pravda-translations/releases/tag/v2.3.0"}
        r = updater.check_latest_release("2.2.0", getter=lambda *a, **k: resp_new)
        self.assertEqual(r["status"], "update_available")
        self.assertEqual(r["latest_version"], "v2.3.0")
        self.assertIn("v2.3.0", r["url"])

        # 200 current
        resp_cur = MagicMock(status_code=200)
        resp_cur.json.return_value = {"tag_name": "v2.2.0", "html_url": "https://example.com/r"}
        r = updater.check_latest_release("2.2.0", getter=lambda *a, **k: resp_cur)
        self.assertEqual(r["status"], "up_to_date")
        self.assertIn("2.2.0", r["message"])

        # 404
        resp_404 = MagicMock(status_code=404)
        r = updater.check_latest_release("2.2.0", getter=lambda *a, **k: resp_404)
        self.assertEqual(r["status"], "error")
        self.assertIn("No published releases", r["message"])

        # 403 / 429
        for code in (403, 429):
            resp_rl = MagicMock(status_code=code)
            r = updater.check_latest_release("2.2.0", getter=lambda *a, **k: resp_rl)
            self.assertEqual(r["status"], "error")
            self.assertIn("rate limit", r["message"].lower())

        # Timeout
        def raise_timeout(*_a, **_k):
            raise requests.exceptions.Timeout("timed out")

        r = updater.check_latest_release("2.2.0", getter=raise_timeout)
        self.assertEqual(r["status"], "error")
        self.assertIn("Couldn't reach GitHub", r["message"])


class TestSettingsDialogV22(unittest.TestCase):
    def test_ui_scale_restart_staging_and_revert(self):
        cfg = {**config.DEFAULT_SETTINGS, "has_seen_settings_tutorial": True, "ui_scale": 1.0}
        dlg = SettingsDialog(cfg)
        self.assertIn("ui_scale", dlg.RESTART_KEYS)
        self.assertTrue(dlg.apply_btn.isHidden())
        self.assertEqual(dlg.close_btn.text(), "Close")
        self.assertTrue(dlg.restart_notice.isHidden())

        idx_125 = dlg.ui_scale_combo.findData(1.25)
        dlg.ui_scale_combo.setCurrentIndex(idx_125)
        self.assertFalse(dlg.apply_btn.isHidden())
        self.assertEqual(dlg.apply_btn.text(), "Apply && Restart")
        self.assertFalse(dlg.restart_notice.isHidden())
        self.assertEqual(dlg.restart_notice.text(), "App will restart to apply changes")
        self.assertNotIn("cc_width", dlg.RESTART_KEYS)
        self.assertNotIn("cc_height", dlg.RESTART_KEYS)
        self.assertNotIn("cc_font_size", dlg.RESTART_KEYS)
        # Reverting ui_scale hides Apply button again
        idx_100 = dlg.ui_scale_combo.findData(1.0)
        dlg.ui_scale_combo.setCurrentIndex(idx_100)
        self.assertTrue(dlg.apply_btn.isHidden())
        self.assertTrue(dlg.restart_notice.isHidden())
        # Adjusting live CC sliders reveals "Apply && Close" without restart notice
        dlg.cc_width_slider.setValue(45)
        dlg.cc_height_slider.setValue(30)
        dlg.cc_font_slider.setValue(26)
        self.assertFalse(dlg.apply_btn.isHidden())
        self.assertEqual(dlg.apply_btn.text(), "Apply && Close")
        self.assertTrue(dlg.restart_notice.isHidden())
        dlg.close()

    def test_five_tabs_order_and_advanced_engine(self):
        cfg = {**config.DEFAULT_SETTINGS, "has_seen_settings_tutorial": True}
        dlg = SettingsDialog(cfg)
        dlg.show()
        names = [dlg.tabs.tabText(i) for i in range(dlg.tabs.count())]
        self.assertEqual(names, ["APPEARANCE", "TRANSLATION", "VOICE", "HOTKEYS", "ADVANCED"])
        self.assertEqual(dlg.tabs.currentIndex(), 0)
        self.assertTrue(dlg.tabs.widget(4).isAncestorOf(dlg.model_combo))
        tb = dlg.tabs.tabBar()
        self.assertLessEqual(tb.tabRect(4).right(), dlg.tabs.width())
        dlg.close()

    def test_apply_restart_triggers_relaunch_after_exec(self):
        with patch.object(pravda_app, "save_settings"), \
             patch.object(pravda_app, "load_settings", return_value={**config.DEFAULT_SETTINGS, "has_seen_tutorial": True, "has_seen_settings_tutorial": True}), \
             patch.object(pravda_app.keyboard, "add_hotkey", return_value=1), \
             patch.object(pravda_app.keyboard, "remove_hotkey"):
            win = pravda_app.PravdaWindow()
        try:
            def fake_exec(self_dlg):
                self_dlg.ui_scale_combo.setCurrentIndex(self_dlg.ui_scale_combo.findData(1.25))
                self_dlg._on_apply_clicked()
                return 1

            with patch.object(SettingsDialog, "exec", fake_exec), \
                 patch.object(pravda_app.QTimer, "singleShot") as mock_shot:
                win._open_settings()
                self.assertTrue(any(call.args[1] == win._restart_application for call in mock_shot.call_args_list))
        finally:
            win.close()

    def test_update_status_elided_with_tooltip_and_compact_header(self):
        cfg = {**config.DEFAULT_SETTINGS, "has_seen_settings_tutorial": True}
        dlg = SettingsDialog(cfg)
        dlg.show()
        long_msg = "GitHub rate limit reached. Try again in a few minutes."
        dlg._on_update_check_done({"status": "update_available", "message": long_msg, "url": "https://example.com/v2.3.0"})
        self.assertEqual(dlg.update_status_lbl.toolTip(), long_msg)
        self.assertLessEqual(dlg.update_status_lbl.maximumWidth(), 170)
        self.assertFalse(dlg.download_update_btn.isHidden())
        dlg.close()

    def test_settings_tutorial_8_steps_and_immediate_signal(self):
        cfg = {**config.DEFAULT_SETTINGS, "has_seen_settings_tutorial": True}
        dlg = SettingsDialog(cfg)
        self.assertNotIn("has_seen_settings_tutorial", dlg.RESTART_KEYS)
        seen_signals = []
        dlg.settingsTutorialDone.connect(lambda: seen_signals.append(True))
        dlg.tabs.setCurrentIndex(2)
        dlg._launch_settings_tutorial()
        tut = dlg._tutorial
        self.assertIsNotNone(tut)
        self.assertEqual(len(tut._steps), 8)
        self.assertEqual(tut.step_lbl.text(), "STEP 1 OF 8")
        for i in range(1, 8):
            tut.next_step()
            self.assertEqual(tut.current_step_index, i)
        self.assertEqual(tut.next_btn.text(), "Done")
        tut.next_step()
        self.assertTrue(dlg.s["has_seen_settings_tutorial"])
        self.assertEqual(seen_signals, [True])
        self.assertEqual(dlg.tabs.currentIndex(), 2)
        dlg.close()


class TestSettingsNoWheel(unittest.TestCase):
    def test_wheel_events_never_change_any_setting_control(self):
        cfg = {**config.DEFAULT_SETTINGS, "has_seen_settings_tutorial": True, "ui_scale": 1.0}
        dlg = SettingsDialog(cfg)
        try:
            dlg.show()
            combos = dlg.findChildren(QComboBox)
            sliders = dlg.findChildren(QSlider)
            spins = dlg.findChildren(QSpinBox)
            self.assertGreater(len(combos), 0)
            self.assertGreater(len(sliders), 0)
            self.assertGreater(len(spins), 0)

            def send_wheel(widget, delta_y: int):
                pos = QPointF(widget.rect().center())
                ev = QWheelEvent(
                    pos,
                    QPointF(widget.mapToGlobal(widget.rect().center())),
                    QPoint(0, 0),
                    QPoint(0, delta_y),
                    Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier,
                    Qt.ScrollPhase.NoScrollPhase,
                    False,
                )
                QApplication.sendEvent(widget, ev)
                return ev.isAccepted()

            for c in combos:
                before = c.currentIndex()
                accepted = send_wheel(c, 120)
                send_wheel(c, -120)
                self.assertFalse(accepted, f"ComboBox {c} accepted wheelEvent")
                self.assertEqual(c.currentIndex(), before)

            for s in sliders:
                before = s.value()
                accepted = send_wheel(s, 120)
                send_wheel(s, -120)
                self.assertFalse(accepted, f"Slider {s} accepted wheelEvent")
                self.assertEqual(s.value(), before)

            for sp in spins:
                before = sp.value()
                accepted = send_wheel(sp, 120)
                send_wheel(sp, -120)
                self.assertFalse(accepted, f"SpinBox {sp} accepted wheelEvent")
                self.assertEqual(sp.value(), before)

            self.assertTrue(dlg.apply_btn.isHidden())
            self.assertTrue(dlg.restart_notice.isHidden())
        finally:
            dlg.close()


class TestCaptionOverlayAndRailCC(unittest.TestCase):
    def test_caption_overlay_persistent_visible_and_win32_styles(self):
        cfg = {**config.DEFAULT_SETTINGS, "cc_position": "bottom", "cc_show_original": True, "cc_font_size": 24}
        ov = CaptionOverlayWindow(cfg)
        try:
            self.assertIsNone(ov.parent())
            self.assertFalse(hasattr(ov, "_fade_timer"))
            self.assertFalse(hasattr(ov, "_anim"))
            self.assertFalse(hasattr(ov, "IDLE_HIDE_MS"))

            ov.set_caption("Hello world", "Привет мир")
            self.assertFalse(ov.isVisible())  # disabled

            with patch.object(ov, "_apply_win32_styles") as mock_win32:
                ov.set_enabled(True)
                self.assertTrue(ov.isVisible())  # visible immediately even before speech arrives
                self.assertEqual(ov.orig_lbl.text(), "Closed captions active")
                self.assertGreaterEqual(mock_win32.call_count, 1)

                ov.set_caption("Hello world", "Привет мир")
                self.assertTrue(ov.isVisible())
                self.assertEqual(ov.trans_lbl.text(), "Hello world")
                self.assertFalse(ov.orig_lbl.isHidden())

                # Clear resets text but keeps CC window visible while CC is enabled!
                mock_win32.reset_mock()
                ov.clear()
                _QT_APP.processEvents()
                self.assertTrue(ov.isVisible())
                self.assertEqual(ov.trans_lbl.text(), "")
                self.assertEqual(ov.orig_lbl.text(), "Closed captions active")

                # Explicitly toggling OFF hides it
                ov.set_enabled(False)
                self.assertFalse(ov.isVisible())
        finally:
            ov.close()

    def test_fixed_size_no_left_accent_and_tail_trim(self):
        cfg = {
            **config.DEFAULT_SETTINGS,
            "cc_width": 640,
            "cc_height": 84,
            "cc_font_size": 22,
            "cc_show_original": False,
        }
        ov = CaptionOverlayWindow(cfg)
        try:
            self.assertNotIn("border-left", ov.pill.styleSheet())
            ov.set_enabled(True)
            ov.set_caption("Hi")
            short_sz = ov.size()
            long_text = " ".join(f"word{i}" for i in range(1, 90)) + " FINAL_TOKEN"
            ov.set_caption(long_text)
            self.assertEqual(ov.size(), short_sz)
            self.assertEqual(ov.width(), 640)
            self.assertEqual(ov.height(), 84)
            self.assertIn("FINAL_TOKEN", ov.trans_lbl.text())
            self.assertTrue(ov.trans_lbl.text().startswith("… "))

            # Live resize via apply_theme (clamped to primary screen availableGeometry - 32)
            scr = _QT_APP.primaryScreen()
            avail = scr.availableGeometry() if scr is not None else None
            expected_w = min(900, avail.width() - 32) if avail is not None else 900
            expected_h = min(120, avail.height() - 64) if avail is not None else 120
            ov.apply_theme({**cfg, "cc_width": 900, "cc_height": 120, "cc_font_size": 28})
            self.assertEqual(ov.width(), expected_w)
            self.assertEqual(ov.height(), expected_h)
            self.assertEqual(ov.trans_lbl.font().pixelSize(), 28)
            self.assertNotIn("#E5533D", ov.pill.styleSheet())
        finally:
            ov.close()

    def test_rail_cc_credit_filter_and_clear(self):
        with patch.object(pravda_app, "save_settings"), \
             patch.object(pravda_app, "load_settings", return_value={**config.DEFAULT_SETTINGS, "has_seen_tutorial": True, "cc_enabled": True}), \
             patch.object(pravda_app.keyboard, "add_hotkey", return_value=1), \
             patch.object(pravda_app.keyboard, "remove_hotkey"):
            win = pravda_app.PravdaWindow()
        try:
            # Verify rail_cc exists and starts hidden until restore_cc_state() post-splash
            self.assertFalse(win.caption_overlay.is_enabled())
            win.restore_cc_state()
            self.assertTrue(win.rail_cc.isChecked())
            self.assertTrue(win.caption_overlay.is_enabled())

            # Subtitle credit must never populate CC overlay
            win._on_orig(1, "Subtitles by RandomName", True)
            win._on_trans(1, "Subtitles by RandomName", True)
            self.assertTrue(win.caption_overlay.isVisible())
            self.assertEqual(win.caption_overlay._trans_text, "")

            # Real speech shows on CC; _clear_chat() clears text but keeps CC visible while ON
            win._on_orig(2, "Привет", True)
            win._on_trans(2, "Hello", True)
            self.assertTrue(win.caption_overlay.isVisible())
            self.assertEqual(win.caption_overlay.trans_lbl.text(), "Hello")
            win._clear_chat()
            self.assertTrue(win.caption_overlay.isVisible())
            self.assertEqual(win.caption_overlay.trans_lbl.text(), "")
            # Toggling CC off hides it
            win.rail_cc.setChecked(False)
            win._toggle_cc()
            self.assertFalse(win.caption_overlay.isVisible())
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
