"""
tests/test_v2_features.py - Unit tests for:
- Display-only EN/RU/UK subtitle-credit filter & _on_orig/_on_trans row hiding + TTS suppression
- Pure-Qt snap zone math, tear-off restore proportional anchoring & snap state transitions
- TutorialOverlay 7-step flow, Skip/Finish persistence & SettingsDialog Replay button
- %APPDATA% frozen data dir resolution & one-time legacy settings.json migration

Run with: python -m unittest tests/test_v2_features.py -v
"""

import os
import sys
import json
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from PyQt6.QtCore import QRect
from PyQt6.QtWidgets import QApplication

import config
import app as pravda_app
from ui_components import (
    compute_snap_zone,
    snap_target_geometry,
    compute_tear_off_topleft,
    TutorialOverlay,
    SettingsDialog,
)

_QT_APP = QApplication.instance() or QApplication([])


class TestSubtitleCreditFilter(unittest.TestCase):
    def test_english_credits_blocked(self):
        credits = [
            "Subtitles by John Doe",
            "subtitling by Amara Studio",
            "Subtitled by Jane Smith",
            "Subtitles made by DimaTorzok",
            "Subtitles created by the community",
            "Subtitles adjusted by Alex",
            "Subtitles provided by TeamX",
            "Subtitles edited by EditorName",
            "Subtitles translated by TranslatorX",
            "Subtitles synced by Syncer",
            "Captions by StudioOne",
            "Captioned by CaptionTeam",
            "Translated by Maria Ivanova",
            "Subtitles by the Amara.org community",
            "amara.org",
            "DimaTorzok",
            "\"Subtitles by Someone.\"",
        ]
        for line in credits:
            with self.subTest(line=line):
                self.assertTrue(pravda_app.is_subtitle_credit_text(line))

    def test_russian_and_ukrainian_credits_blocked(self):
        credits = [
            "Субтитры сделал DimaTorzok",
            "Субтитры создавал Иван",
            "Субтитры подогнал Алексей",
            "Субтитры добавил Петр",
            "Субтитры подготовил Олег",
            "Субтитры предоставил Макс",
            "Субтитры перевел Юрий",
            "Субтитры перевёл Юрий",
            "Редактор субтитров А.Семкин",
            "Корректор А.Егорова",
            "Перевод субтитров В.Иванов",
            "Субтитри зробив Іван",
            "Субтитри створив Олексій",
            "Субтитри підготував Андрій",
            "Субтитри переклав Тарас",
            "Субтитри від Команди",
            "Субтитри: Олена Петренко",
        ]
        for line in credits:
            with self.subTest(line=line):
                self.assertTrue(pravda_app.is_subtitle_credit_text(line))

    def test_real_speech_preserved(self):
        normal = [
            "Can you turn on subtitles?",
            "Please turn off the subtitles.",
            "I hate subtitles in movies.",
            "We need better captions here.",
            "go go go",
            "back back back",
            "Субтитри не працюють",
            "What did he just say?",
            "Wait, I translated by myself yesterday after the match ended for everyone.",
        ]
        for line in normal:
            with self.subTest(line=line):
                self.assertFalse(pravda_app.is_subtitle_credit_text(line))


class TestWindowFilterAndTutorial(unittest.TestCase):
    def _make_window(self):
        with patch.object(pravda_app, "save_settings"), \
             patch.object(pravda_app, "load_settings", return_value={**config.DEFAULT_SETTINGS, "has_seen_tutorial": True}), \
             patch.object(pravda_app.keyboard, "add_hotkey", return_value=1), \
             patch.object(pravda_app.keyboard, "remove_hotkey"):
            win = pravda_app.PravdaWindow()
        win.resize(1120, 640)
        return win

    def test_orig_credit_hides_sid_and_blocks_tts(self):
        win = self._make_window()
        try:
            win.settings["tts_auto_read"] = True
            with patch.object(win, "_speak") as mock_speak:
                win._on_orig(10, "Subtitles by RandomPerson", True)
                win._on_trans(10, "Normal translation text", True)
                self.assertIn(10, win._hidden_sids)
                self.assertNotIn(10, win.transcript.rows)
                mock_speak.assert_not_called()
        finally:
            win.close()

    def test_trans_credit_removes_existing_draft_row_and_restores_empty_hint(self):
        win = self._make_window()
        try:
            win.settings["tts_auto_read"] = True
            with patch.object(win, "_speak") as mock_speak:
                win._on_orig(11, "Wait...", False)
                self.assertIn(11, win.transcript.rows)
                win._on_trans(11, "Subtitling by SomeStudio", True)
                self.assertIn(11, win._hidden_sids)
                self.assertNotIn(11, win.transcript.rows)
                self.assertFalse(win.transcript.empty_hint.isHidden())
                mock_speak.assert_not_called()
        finally:
            win.close()

    def test_normal_speech_renders_and_clears_hidden_sids(self):
        win = self._make_window()
        try:
            win._on_orig(12, "Can you turn on subtitles?", True)
            win._on_trans(12, "Can you turn on subtitles?", True)
            self.assertIn(12, win.transcript.rows)
            for sid in range(100, 650):
                win._hide_sid(sid)
            self.assertLessEqual(len(win._hidden_sids), 500)
            win._clear_chat()
            self.assertEqual(len(win._hidden_sids), 0)
        finally:
            win.close()

    def test_tutorial_flow_persistence_and_page_restore(self):
        win = self._make_window()
        saved = []
        try:
            win.settings["has_seen_tutorial"] = False
            win._show_picker()
            with patch.object(pravda_app, "save_settings", side_effect=lambda s: saved.append(dict(s))):
                win._launch_tutorial()
                tut = win.tutorial
                self.assertIsNotNone(tut)
                self.assertEqual(len(tut._steps), 8)
                self.assertEqual(tut.current_step_index, 0)
                self.assertEqual(tut.step_lbl.text(), "STEP 1 OF 8")
                self.assertFalse(tut.back_btn.isEnabled())

                # Walk all 8 steps
                for idx in range(1, 8):
                    tut.next_step()
                    self.assertEqual(tut.current_step_index, idx)
                self.assertEqual(tut.next_btn.text(), "Get Started")

                # Back button works
                tut.prev_step()
                self.assertEqual(tut.current_step_index, 6)
                tut.next_step()

                # Finishing marks seen & restores picker page
                tut.next_step()
                self.assertTrue(win.settings["has_seen_tutorial"])
                self.assertTrue(saved and saved[-1]["has_seen_tutorial"])
                self.assertIs(win.stack.currentWidget(), win.picker_page)
                self.assertIsNone(win.tutorial)

                # Skip also marks seen & closes cleanly
                win.settings["has_seen_tutorial"] = False
                win._show_live()
                win._launch_tutorial()
                win.tutorial.skip()
                self.assertTrue(win.settings["has_seen_tutorial"])
                self.assertIs(win.stack.currentWidget(), win.live_page)
        finally:
            win.close()

    def test_settings_dialog_replay_tutorial_signal(self):
        dlg = SettingsDialog(dict(config.DEFAULT_SETTINGS))
        fired = []
        dlg.replayTutorialRequested.connect(lambda: fired.append(True))
        dlg.replay_tutorial_btn.click()
        self.assertEqual(fired, [True])


class TestSnapMath(unittest.TestCase):
    def test_snap_zones_multimonitor(self):
        avail = QRect(1920, 0, 2560, 1400)  # second monitor with 40px taskbar
        self.assertEqual(compute_snap_zone(3000, 5, avail), "max")
        self.assertEqual(compute_snap_zone(1925, 400, avail), "left")
        self.assertEqual(compute_snap_zone(4475, 400, avail), "right")
        self.assertIsNone(compute_snap_zone(3000, 400, avail))

        self.assertEqual(snap_target_geometry("max", avail), avail)
        self.assertEqual(snap_target_geometry("left", avail), QRect(1920, 0, 1280, 1400))
        self.assertEqual(snap_target_geometry("right", avail), QRect(3200, 0, 1280, 1400))

    def test_tear_off_anchor_ratio(self):
        # Grabbed at center (x=960) of 1920px maximized window -> restored 1000px centers around 960
        nx, ny = compute_tear_off_topleft(960, 20, 0, 0, 1920, 1000)
        self.assertEqual(nx, 460)
        self.assertEqual(ny, 0)
        # Grabbed at left edge -> ratio 0.0 -> nx == cursor_gx
        nx0, _ = compute_tear_off_topleft(100, 15, 100, 0, 1920, 1000)
        self.assertEqual(nx0, 100)
        # Grabbed at right edge -> ratio 1.0 -> nx == cursor_gx - normal_width
        nx1, _ = compute_tear_off_topleft(2020, 15, 100, 0, 1920, 1000)
        self.assertEqual(nx1, 1020)

    def test_window_snap_and_restore_states(self):
        with patch.object(pravda_app, "save_settings"), \
             patch.object(pravda_app, "load_settings", return_value={**config.DEFAULT_SETTINGS, "has_seen_tutorial": True}), \
             patch.object(pravda_app.keyboard, "add_hotkey", return_value=1), \
             patch.object(pravda_app.keyboard, "remove_hotkey"):
            win = pravda_app.PravdaWindow()
        try:
            avail = QRect(0, 0, 1600, 900)
            win.setGeometry(100, 80, 1000, 600)
            orig_geo = win.geometry()

            win._apply_snap_zone("left", avail)
            self.assertEqual(win._snap_state, "left")
            self.assertEqual(win.geometry(), QRect(0, 0, 800, 900))
            self.assertEqual(win.max_btn._icon, "max")

            # Toggle restores original geometry
            win._toggle_maximize()
            self.assertIsNone(win._snap_state)
            self.assertEqual(win.geometry(), orig_geo)
        finally:
            win.close()


class TestAppDataMigration(unittest.TestCase):
    def test_resolve_data_dir(self):
        self.assertEqual(
            config.resolve_data_dir(is_frozen=False, app_dir=r"C:\dev\Pravda", appdata_dir=r"C:\Users\x\AppData\Roaming"),
            r"C:\dev\Pravda",
        )
        self.assertEqual(
            config.resolve_data_dir(is_frozen=True, app_dir=r"C:\Apps\Pravda", appdata_dir=r"C:\Users\x\AppData\Roaming"),
            os.path.join(r"C:\Users\x\AppData\Roaming", "Pravda Translations"),
        )

    def test_migrate_legacy_settings_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy = os.path.join(tmp, "app", "settings.json")
            target = os.path.join(tmp, "appdata", "Pravda Translations", "settings.json")
            os.makedirs(os.path.dirname(legacy), exist_ok=True)
            with open(legacy, "w", encoding="utf-8") as f:
                json.dump({"theme": "Emerald", "history_limit": 42}, f)

            # First run migrates
            self.assertTrue(config.migrate_legacy_settings(legacy, target))
            with open(target, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f)["history_limit"], 42)

            # Second run does not overwrite user edits in target
            with open(target, "w", encoding="utf-8") as f:
                json.dump({"theme": "Pravda", "history_limit": 99}, f)
            self.assertFalse(config.migrate_legacy_settings(legacy, target))
            with open(target, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f)["history_limit"], 99)


if __name__ == "__main__":
    unittest.main()
