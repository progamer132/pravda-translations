"""
tests/test_phase1.py - Unit tests for Phase 1 stability fixes.
Run with: python -m unittest tests/test_phase1.py -v
"""

import os
import sys
import json
import tempfile
import unittest
from unittest.mock import patch, MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import numpy as np
from PyQt6.QtWidgets import QApplication

import config
from pipeline_sync import SentenceIdCounter, AudioPacketQueue
from loopback_capture import WASAPILoopbackCapture
from app_audio_capture import ProcessLoopbackCapture
from transcriber import is_repetition_hallucination, TranscriberWorker
from translators import FastTranslator, FallbackTranslator, unmask_profanity
import app as pravda_app

_QT_APP = QApplication.instance() or QApplication([])


class TestSentenceIdCounter(unittest.TestCase):
    def test_monotonic_across_capture_restarts(self):
        counter = SentenceIdCounter()
        dummy_dev = {"index": 0, "name": "Test", "defaultSampleRate": 16000, "maxInputChannels": 1}
        q = AudioPacketQueue()

        cap1 = WASAPILoopbackCapture(dummy_dev, q, id_counter=counter)
        id1 = cap1.sentence_id
        id2 = cap1._next_sentence_id()

        # Simulate stopping and starting a different capture source.
        cap2 = ProcessLoopbackCapture([1234], q, id_counter=counter)
        id3 = cap2.sentence_id
        id4 = cap2._next_sentence_id()

        self.assertEqual([id1, id2, id3, id4], [1, 2, 3, 4])
        self.assertEqual(counter.current(), 4)


class TestAudioPacketQueue(unittest.TestCase):
    def test_draft_coalescing_and_final_ordering(self):
        q = AudioPacketQueue(max_finals=10)
        q.put_packet(1, "d1a", False)
        q.put_packet(1, "d1b", False)  # coalesces over d1a
        q.put_packet(1, "f1", True)    # clears draft for sid 1
        q.put_packet(2, "d2a", False)
        q.put_packet(2, "f2", True)
        q.put_packet(3, "d3", False)
        q.put_packet(1, "stale", False)  # ignored because sid <= min_draft_sid (2)

        items = [q.get(timeout=0.1) for _ in range(3)]
        self.assertEqual(items, [(1, "f1", True), (2, "f2", True), (3, "d3", False)])

    def test_flush_drops_stale_packets(self):
        q = AudioPacketQueue()
        q.put_packet(1, "f1", True)
        q.put_packet(2, "d2", False)
        self.assertEqual(q.flush(), 2)
        self.assertTrue(q.empty())
        with self.assertRaises(TimeoutError):
            q.get(timeout=0.05)

    def test_stop_wakes_consumer_without_full_queue_deadlock(self):
        q = AudioPacketQueue(max_finals=2)
        q.put_packet(1, "f1", True)
        q.put_packet(2, "f2", True)
        q.put_packet(3, "f3", True)  # drops oldest without blocking
        q.request_stop()
        self.assertIsNone(q.get(timeout=0.1))
        q.reset_stop()
        self.assertEqual(q.get(timeout=0.1)[0], 2)


class TestRepetitionFilterAndProfanity(unittest.TestCase):
    def test_gaming_callouts_preserved(self):
        for phrase in ("go go go", "go go go go", "back back back", "back back back back", "mid mid mid"):
            self.assertFalse(is_repetition_hallucination(phrase), f"Should allow callout: {phrase}")

    def test_runaway_loops_dropped(self):
        self.assertTrue(is_repetition_hallucination("you you you you you you"))
        self.assertTrue(is_repetition_hallucination("thank you thank you thank you thank you"))

    def test_profanity_unmasking_preserved(self):
        self.assertEqual(unmask_profanity("what the f**k is that s*t"), "what the fuck is that shit")


class TestSettingsDialogStaging(unittest.TestCase):
    def test_restart_notice_dynamic_toggle_and_revert(self):
        from ui_components import SettingsDialog
        dlg = SettingsDialog(dict(config.DEFAULT_SETTINGS))
        live_events = []
        restart_events = []
        dlg.settingsChanged.connect(live_events.append)
        dlg.applyRestartRequested.connect(restart_events.append)

        # Initial clean state: only "Close" is visible; Apply button and notice stay hidden
        self.assertTrue(dlg.apply_btn.isHidden())
        self.assertFalse(dlg.close_btn.isHidden())
        self.assertEqual(dlg.close_btn.text(), "Close")
        self.assertTrue(dlg.restart_notice.isHidden())

        # Changing a restart key shows "Apply && Restart" and notice
        dlg._stage_nested("api_keys", "openai", "sk-test")
        dlg._stage_nested("api_keys", "openai", "sk-test-123")
        self.assertEqual(live_events, [])
        self.assertEqual(restart_events, [])
        self.assertFalse(dlg.apply_btn.isHidden())
        self.assertEqual(dlg.apply_btn.text(), "Apply && Restart")
        self.assertFalse(dlg.restart_notice.isHidden())
        self.assertEqual(dlg.restart_notice.text(), "App will restart to apply changes")

        # Reverting hides Apply button and notice again
        dlg._stage_nested("api_keys", "openai", "")
        self.assertTrue(dlg.apply_btn.isHidden())
        self.assertTrue(dlg.restart_notice.isHidden())

        # Changing again and clicking Apply emits save payload and resets dirty state
        dlg._stage_nested("api_keys", "openai", "sk-final")
        dlg._on_apply_clicked()
        self.assertEqual(len(restart_events), 1)
        self.assertEqual(restart_events[0]["api_keys"]["openai"], "sk-final")
        self.assertTrue(dlg.apply_btn.isHidden())
        self.assertTrue(dlg.restart_notice.isHidden())


class TestLogSetup(unittest.TestCase):
    def test_rotating_file_handler_writes_log(self):
        import logging
        from logging.handlers import RotatingFileHandler
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "test.log")
            h = RotatingFileHandler(log_path, maxBytes=1024, backupCount=1, encoding="utf-8")
            test_logger = logging.getLogger("pravda.test")
            test_logger.addHandler(h)
            test_logger.setLevel(logging.INFO)
            test_logger.info("hello log")
            h.flush()
            test_logger.removeHandler(h)
            h.close()
            with open(log_path, "r", encoding="utf-8") as f:
                self.assertIn("hello log", f.read())


class TestSilencePauseLiveUpdate(unittest.TestCase):
    def test_set_silence_pause_updates_active_capture(self):
        dummy_dev = {"index": 0, "name": "Test", "defaultSampleRate": 16000, "maxInputChannels": 1}
        cap = WASAPILoopbackCapture(dummy_dev, AudioPacketQueue(), silence_pause=0.6)
        cap.set_silence_pause(1.2)
        self.assertAlmostEqual(cap._get_silence_pause(), 1.2)
        cap.set_silence_pause(0.01)
        self.assertAlmostEqual(cap._get_silence_pause(), 0.1)


class TestTranscriberWarmup(unittest.TestCase):
    def test_warmup_does_not_hardcode_russian(self):
        w = TranscriberWorker(AudioPacketQueue(), None, None, source_lang="auto")
        w.model = MagicMock()
        w._warm_up()
        _, kwargs = w.model.transcribe.call_args
        self.assertIsNone(kwargs["language"])


class TestTranslatorErrorHandling(unittest.TestCase):
    def test_fresh_session_closed_and_error_reported(self):
        errors = []
        ft = FastTranslator(error_callback=errors.append)

        fake_resp = MagicMock(status_code=500, text="err")
        ft.session.get = MagicMock(return_value=fake_resp)

        mock_fresh = MagicMock()
        mock_fresh.__enter__.return_value = mock_fresh
        mock_fresh.__exit__.return_value = False
        mock_fresh.get.return_value = fake_resp

        with patch("translators.requests.Session", return_value=mock_fresh), \
             patch("deep_translator.GoogleTranslator") as mock_dt:
            mock_dt.return_value.translate.side_effect = RuntimeError("boom")
            out = ft.translate("hello", "en", "ru")

        self.assertEqual(out, "hello")
        mock_fresh.__exit__.assert_called_once()
        self.assertTrue(any("failed" in e.lower() for e in errors))

    def test_fallback_translator_reports_primary_error(self):
        errors = []
        primary = MagicMock()
        primary.name = "anthropic"
        primary.draft_ok = False
        primary.supports.return_value = True
        primary.translate.side_effect = RuntimeError("401 Unauthorized")
        fallback = MagicMock()
        fallback.translate.return_value = "privet"

        t = FallbackTranslator(primary, fallback, error_callback=errors.append)
        self.assertEqual(t.translate("hi", "en", "ru"), "privet")
        self.assertTrue(any("anthropic" in e for e in errors))


class TestTranscriptViewTrim(unittest.TestCase):
    def test_stuck_drafts_do_not_deadlock_trimming(self):
        view = pravda_app.TranscriptView(limit=3)
        # Insert 6 unfinalized drafts; older drafts must be evicted so rows stay bounded.
        for sid in range(1, 7):
            view.upsert("orig", sid, f"draft {sid}", is_final=False)
        self.assertLessEqual(len(view.rows), 3)
        self.assertIn(6, view.rows)

    def test_clear_advances_floor_and_monotonic_ids_keep_working(self):
        view = pravda_app.TranscriptView(limit=5)
        counter = SentenceIdCounter()
        s1, s2 = counter.next(), counter.next()
        view.upsert("orig", s1, "one", True)
        view.upsert("orig", s2, "two", True)
        view.clear()
        self.assertEqual(view.floor, s2)
        s3 = counter.next()
        view.upsert("orig", s3, "three", True)
        self.assertIn(s3, view.rows)


class TestConfigDefaults(unittest.TestCase):
    def test_defaults_include_beam_size_and_haiku_model(self):
        self.assertIn("beam_size", config.DEFAULT_SETTINGS)
        self.assertEqual(config.DEFAULT_SETTINGS["beam_size"], 2)
        self.assertEqual(config.DEFAULT_SETTINGS["anthropic_model"], "claude-haiku-5-5")


if __name__ == "__main__":
    unittest.main()
