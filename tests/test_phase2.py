"""
tests/test_phase2.py - Unit tests for audio/VAD pipeline, hallucination filter,
startup language fidelity, Music Mode, pipeline dots, chat history slider,
click-to-copy rows, LocalCT2Backend, and GUI overhaul.
Run with: python -m unittest tests/test_phase1.py tests/test_phase2.py -v
"""

import os
import sys
import unittest
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import numpy as np
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

import config
from pipeline_sync import AudioPacketQueue, SentenceIdCounter
from audio_pipeline import (
    TARGET_SAMPLE_RATE,
    VAD_FRAME_SAMPLES,
    PREROLL_FRAMES,
    StreamingResampler,
    SileroVAD,
    SpeechSegmenter,
    mix_pcm_streams,
)
from app_audio_capture import ProcessLoopbackCapture
from transcriber import (
    is_subtitle_hallucination,
    is_repetition_hallucination,
    build_whisper_context_prompt,
    TranscriberWorker,
)
from translators import make_translator, FallbackTranslator, LocalCT2Backend, _interpreter_prompt
from ui_components import PipelineDots
import app as pravda_app

_QT_APP = QApplication.instance() or QApplication([])


class TestSubtitleHallucinationFilter(unittest.TestCase):
    def test_blocks_dimatorzok_and_credit_variants(self):
        samples = [
            "Субтитры сделал DimaTorzok",
            "Субтитры создавал DimaTorzok",
            "Subtitles made by DimaTorzok",
            "Subtitles by DimaTorzok",
            "dimatorzok",
            "Субтитры добавил Иван",
            "Редактор субтитров А.Синецкая",
            "Продолжение следует...",
            "Subtitles by the Amara.org community",
        ]
        for s in samples:
            self.assertTrue(is_subtitle_hallucination(s), f"Should drop hallucination: {s!r}")

    def test_preserves_normal_speech_and_callouts(self):
        samples = [
            "go go go",
            "back back back",
            "Идём на точку Б, быстрее!",
            "What the fuck is he doing on mid?",
            "We need to rotate right now",
        ]
        for s in samples:
            self.assertFalse(is_subtitle_hallucination(s), f"Should keep real speech: {s!r}")
            self.assertFalse(is_repetition_hallucination(s), f"Should keep callout: {s!r}")


class TestStartupLanguageAndPrompt(unittest.TestCase):
    def test_first_transcribe_uses_configured_src_lang_prompt_and_no_word_ts(self):
        stt_hits = []
        worker = TranscriberWorker(
            AudioPacketQueue(), None, None,
            source_lang="ru", target_lang="en",
            initial_prompt="CS2 callouts: mid, banana, palace",
            stt_activity_callback=lambda: stt_hits.append(1),
        )
        fake_seg = MagicMock(
            text="Привет", no_speech_prob=0.1, compression_ratio=1.0, avg_logprob=-0.2
        )
        fake_info = MagicMock(language="ru")
        worker.model = MagicMock()
        worker.model.transcribe.return_value = ([fake_seg], fake_info)
        worker.executor = MagicMock()

        worker._transcribe_packet(1, np.ones(16000, dtype=np.float32) * 0.05, is_final=True)
        _, kwargs = worker.model.transcribe.call_args
        self.assertEqual(kwargs["language"], "ru")
        self.assertEqual(kwargs["initial_prompt"], "CS2 callouts: mid, banana, palace")
        self.assertFalse(kwargs["vad_filter"])
        self.assertFalse(kwargs["word_timestamps"])
        self.assertTrue(kwargs["without_timestamps"])
        self.assertEqual(len(stt_hits), 1)

    def test_auto_mode_passes_none_language(self):
        worker = TranscriberWorker(AudioPacketQueue(), None, None, source_lang="auto", target_lang="en")
        worker.model = MagicMock()
        worker.model.transcribe.return_value = ([], MagicMock(language="en"))
        worker._transcribe_packet(1, np.ones(16000, dtype=np.float32) * 0.05, is_final=True)
        _, kwargs = worker.model.transcribe.call_args
        self.assertIsNone(kwargs["language"])
        self.assertFalse(kwargs["vad_filter"])


class TestStreamingResampler(unittest.TestCase):
    def _check_sine_continuity(self, src_rate: int):
        resampler = StreamingResampler(src_rate, TARGET_SAMPLE_RATE)
        freq = 440.0
        total_sec = 0.5
        n_src = int(src_rate * total_sec)
        t = np.arange(n_src, dtype=np.float64) / src_rate
        sig = (0.5 * np.sin(2 * np.pi * freq * t)).astype(np.float32)

        outs = [resampler.process(sig[i : i + 1024]) for i in range(0, len(sig), 1024)]
        out = np.concatenate(outs)
        expected_min = int(TARGET_SAMPLE_RATE * total_sec) - 320
        self.assertGreater(len(out), expected_min)

        max_expected_step = 2 * np.pi * freq * 0.5 / TARGET_SAMPLE_RATE * 1.4
        steady = out[200:-200]
        max_step = float(np.max(np.abs(np.diff(steady))))
        self.assertLess(max_step, max_expected_step, f"Boundary click detected for {src_rate}Hz: {max_step}")

    def test_continuity_48k_and_44k1(self):
        self._check_sine_continuity(48000)
        self._check_sine_continuity(44100)


class TestMultiPidDedupAndMixing(unittest.TestCase):
    def test_independent_roots_selected_to_avoid_echo_and_missed_siblings(self):
        # Non-existent PIDs are preserved as independent candidates (no blind [:1] truncation).
        cap = ProcessLoopbackCapture([1111, 2222, 3333], AudioPacketQueue(), app_name="Discord.exe")
        self.assertEqual(cap.selected_pids, [1111, 2222, 3333])
        self.assertEqual(cap._fallback_pids, [1111, 2222, 3333])

        # Real-shaped tree: explorer(100) -> Discord(18268) -> [16796, 14496]
        # and a separate subtree: explorer(100) -> Discord(20000) -> [20001]
        class FakeProc:
            def __init__(self, pid, name, ppid=None, pmap=None):
                self.pid = pid
                self._name = name
                self._ppid = ppid
                self._pmap = pmap or {}

            def name(self):
                return self._name

            def parent(self):
                return self._pmap.get(self._ppid)

        procs = {}
        procs[100] = FakeProc(100, "explorer.exe", None, procs)
        procs[18268] = FakeProc(18268, "Discord.exe", 100, procs)
        procs[16796] = FakeProc(16796, "Discord.exe", 18268, procs)
        procs[14496] = FakeProc(14496, "Discord.exe", 18268, procs)
        procs[20000] = FakeProc(20000, "Discord.exe", 100, procs)
        procs[20001] = FakeProc(20001, "Discord.exe", 20000, procs)

        from unittest.mock import patch
        with patch("app_audio_capture.psutil.Process", side_effect=lambda p: procs[p]):
            cap_tree = ProcessLoopbackCapture([16796, 14496, 18268], AudioPacketQueue(), app_name="Discord.exe")
            self.assertEqual(cap_tree.selected_pids, [18268])
            cap_split = ProcessLoopbackCapture([16796, 20001], AudioPacketQueue(), app_name="Discord.exe")
            self.assertEqual(cap_split.selected_pids, [18268, 20000])

    def test_pads_without_truncating_and_soft_clips(self):
        a = np.full(10, 0.8, dtype=np.float32)
        b = np.full(20, 0.8, dtype=np.float32)
        mixed = mix_pcm_streams([a, b])
        self.assertEqual(len(mixed), 20)
        self.assertLessEqual(float(np.max(np.abs(mixed))), 1.0)
        self.assertGreater(float(np.mean(np.abs(mixed[10:]))), 0.1)


class TestSpeechSegmenterAndMusicMode(unittest.TestCase):
    def test_preroll_retains_400ms_before_speech_onset(self):
        class FakeVAD:
            def __init__(self, probs):
                self.probs = list(probs)
                self.idx = 0

            def is_speech_prob(self, _frame):
                p = self.probs[self.idx] if self.idx < len(self.probs) else 0.0
                self.idx += 1
                return p

            def reset(self):
                pass

        emitted = []
        vad_pulses = []
        probs = [0.0] * 15 + [0.9] * 15 + [0.0] * 25
        seg = SpeechSegmenter(
            emit_callback=lambda sid, buf, fin: emitted.append((sid, buf, fin)),
            id_counter=SentenceIdCounter(),
            silence_pause=0.5,
            music_mode=False,
            vad=FakeVAD(probs),
            vad_activity_callback=lambda a: vad_pulses.append(a),
        )
        for i in range(15):
            seg.push_audio(np.full(VAD_FRAME_SAMPLES, 0.001 * (i + 1), dtype=np.float32), now=i * 0.032)
        for i in range(15, 30):
            seg.push_audio(np.full(VAD_FRAME_SAMPLES, 0.5, dtype=np.float32), now=i * 0.032)
        for i in range(30, 55):
            seg.push_audio(np.zeros(VAD_FRAME_SAMPLES, dtype=np.float32), now=i * 0.032)

        finals = [buf for _sid, buf, fin in emitted if fin]
        self.assertEqual(len(finals), 1)
        self.assertAlmostEqual(float(finals[0][0]), 0.001 * (15 - PREROLL_FRAMES + 1), places=5)
        self.assertGreaterEqual(PREROLL_FRAMES * VAD_FRAME_SAMPLES / TARGET_SAMPLE_RATE, 0.4)
        self.assertTrue(vad_pulses)

    def test_music_mode_emits_rolling_windows(self):
        emitted = []
        seg = SpeechSegmenter(
            emit_callback=lambda sid, buf, fin: emitted.append((sid, len(buf), fin)),
            id_counter=SentenceIdCounter(),
            music_mode=True,
            music_window_sec=3.5,
            music_hop_sec=1.75,
        )
        for _ in range(6):
            seg.push_audio(np.full(TARGET_SAMPLE_RATE, 0.05, dtype=np.float32))
        self.assertGreaterEqual(len(emitted), 2)
        for _sid, length, is_final in emitted:
            self.assertTrue(is_final)
            self.assertEqual(length, int(3.5 * TARGET_SAMPLE_RATE))

    def test_silero_onnx_loads_and_scores_silence(self):
        vad = SileroVAD()
        self.assertTrue(vad.available)
        prob = vad.is_speech_prob(np.zeros(VAD_FRAME_SAMPLES, dtype=np.float32))
        self.assertGreaterEqual(prob, 0.0)
        self.assertLessEqual(prob, 1.0)
        self.assertLess(prob, 0.25)


class TestContextAssist(unittest.TestCase):
    def test_whisper_context_prompt_combines_and_caps(self):
        prompt = build_whisper_context_prompt(
            "CS2 callouts",
            ["Субтитры сделал DimaTorzok", "Они идут на мид", "Бро, флешку дай"],
            max_chars=200,
        )
        self.assertIsNotNone(prompt)
        self.assertIn("CS2 callouts", prompt)
        self.assertIn("Бро, флешку дай", prompt)
        self.assertNotIn("DimaTorzok", prompt)
        self.assertLessEqual(len(prompt), 200)

        long_prompt = build_whisper_context_prompt("base", ["word " * 80], max_chars=120)
        self.assertLessEqual(len(long_prompt), 120)

    def test_interpreter_prompt_includes_context_guessing(self):
        p = _interpreter_prompt(
            "ru", "en",
            context_assist=True,
            context=[("Иду на мид", "Going mid"), ("Флешу", "Flashing")],
        )
        self.assertIn("speech-to-text", p)
        self.assertIn("Иду на мид -> Going mid", p)
        self.assertIn("without censoring", p)

    def test_worker_feeds_context_to_next_whisper_and_resets(self):
        worker = TranscriberWorker(
            AudioPacketQueue(), None, None,
            source_lang="ru", target_lang="en",
            context_assist=True, context_window=3,
        )
        worker.model = MagicMock()
        worker.model.transcribe.return_value = (
            [MagicMock(text="Принял", no_speech_prob=0.1, compression_ratio=1.0, avg_logprob=-0.2)],
            MagicMock(language="ru"),
        )
        worker.executor = MagicMock()
        worker._record_context("Они пушат банан", "They are pushing banana")

        worker._transcribe_packet(1, np.ones(16000, dtype=np.float32) * 0.05, is_final=True)
        _, kwargs = worker.model.transcribe.call_args
        self.assertIn("Они пушат банан", kwargs["initial_prompt"])

        worker.reset_context()
        worker._transcribe_packet(2, np.ones(16000, dtype=np.float32) * 0.05, is_final=True)
        _, kwargs = worker.model.transcribe.call_args
        self.assertIsNone(kwargs["initial_prompt"])

    def test_fallback_passes_context_only_when_supported(self):
        primary = MagicMock()
        primary.name = "deepseek"
        primary.supports_context = True
        primary.supports.return_value = True
        primary.translate.return_value = "Going mid"
        fb = FallbackTranslator(primary, MagicMock())
        out = fb.translate("иду на мит", "ru", "en", context=[("мид", "mid")], context_assist=True)
        self.assertEqual(out, "Going mid")
        primary.translate.assert_called_once_with(
            "иду на мит", "ru", "en", context=[("мид", "mid")], context_assist=True
        )


class TestLocalCT2Factory(unittest.TestCase):
    def test_make_translator_builds_local_ct2_without_downloading(self):
        t = make_translator({"translator_backend": "local_ct2", "local_ct2_model": "dummy/model"})
        self.assertIsInstance(t, FallbackTranslator)
        self.assertIsInstance(t.primary, LocalCT2Backend)
        self.assertTrue(t.primary.supports("ru", "en"))

    def test_make_translator_builds_deepseek_backend(self):
        t = make_translator({
            "translator_backend": "deepseek",
            "api_keys": {"deepseek": "sk-test-key"},
        })
        self.assertIsInstance(t, FallbackTranslator)
        self.assertEqual(t.name, "deepseek")
        self.assertEqual(t.primary.base_url, "https://api.deepseek.com/v1")
        self.assertEqual(t.primary.model, "deepseek-chat")
        self.assertEqual(t.primary.api_key, "sk-test-key")


class TestEdgeHitTestingAndGUI(unittest.TestCase):
    def test_all_eight_border_zones_and_interior(self):
        w, h, b = 800, 600, 8
        cases = {
            (2, 2): Qt.Edge.TopEdge | Qt.Edge.LeftEdge,
            (w - 2, 2): Qt.Edge.TopEdge | Qt.Edge.RightEdge,
            (2, h - 2): Qt.Edge.BottomEdge | Qt.Edge.LeftEdge,
            (w - 2, h - 2): Qt.Edge.BottomEdge | Qt.Edge.RightEdge,
            (2, h // 2): Qt.Edge.LeftEdge,
            (w - 2, h // 2): Qt.Edge.RightEdge,
            (w // 2, 2): Qt.Edge.TopEdge,
            (w // 2, h - 2): Qt.Edge.BottomEdge,
            (w // 2, h // 2): Qt.Edge(0),
        }
        for (x, y), expected in cases.items():
            self.assertEqual(pravda_app.hit_test_edges(x, y, w, h, b), expected, f"Failed at ({x}, {y})")

    def test_pipeline_dots_states(self):
        dots = PipelineDots()
        dots.pulse("audio")
        self.assertEqual(dots._state["audio"], "ok")
        dots.set_error("tl", "timeout")
        self.assertEqual(dots._state["tl"], "error")
        self.assertIn("timeout", dots._dots["tl"].toolTip())
        dots.reset_all()
        self.assertEqual(dots._state["tl"], "idle")

    def test_ui_polish_header_cells_toast_infinite_slider_and_settings(self):
        from ui_components import SettingsDialog, PravdaCheckBox
        win = pravda_app.PravdaWindow()
        try:
            # Removed clutter widgets
            for removed in ("brand", "mic_btn", "status_lbl", "stop_btn", "limit_lbl",
                            "copy_orig_btn", "copy_trans_btn", "mode_pill", "pipeline_dots", "footer_lbl"):
                self.assertFalse(hasattr(win, removed), f"Widget {removed} should be removed")

            # Standard Windows header button order: Pin · Min (—) · Max (□) · Close (×)
            h_lay = win.header.layout()
            btn_order = [h_lay.itemAt(i).widget() for i in range(h_lay.count())
                         if h_lay.itemAt(i).widget() in (win.pin_btn, win.min_btn, win.max_btn, win.close_btn)]
            self.assertEqual(btn_order, [win.pin_btn, win.min_btn, win.max_btn, win.close_btn])

            # Single lower-left slider with Infinite at far right (101 -> 0)
            self.assertEqual((win.history_slider.minimum(), win.history_slider.maximum()), (5, 101))
            win.history_slider.setValue(101)
            self.assertEqual(win.settings["history_limit"], 0)
            self.assertEqual(win.transcript.limit, 0)
            self.assertEqual(win.footer_limit_lbl.text(), "Keep chats: Infinite")

            # Add 8 rows while Infinite — none trimmed
            for sid in range(1, 9):
                win.transcript.upsert("orig", sid, f"orig {sid}", True)
                win.transcript.upsert("trans", sid, f"trans {sid}", True)
            self.assertEqual(len(win.transcript.rows), 8)

            # Dragging back down to 5 trims immediately
            win.history_slider.setValue(5)
            self.assertEqual(win.settings["history_limit"], 5)
            self.assertEqual(len(win.transcript.rows), 5)
            self.assertEqual(win.footer_limit_lbl.text(), "Keep last 5 chats")

            # Transcript rows have no speaker icon; per-cell click copies that side + triggers toast
            row = win.transcript.rows[8]
            self.assertNotIn("speak", row)
            win.transcript._copy_cell(row, "trans")
            self.assertEqual(QApplication.clipboard().text(), "trans 8")
            self.assertFalse(win.toast.isHidden())
            self.assertEqual(win.toast._lbl.text(), "Copied")

            win.transcript._copy_cell(row, "orig")
            self.assertEqual(QApplication.clipboard().text(), "orig 8")

            # SettingsDialog has custom PravdaCheckBox, live Audio Mode toggle, and Read Aloud
            dlg = SettingsDialog(dict(win.settings), parent=win)
            cbs = dlg.findChildren(PravdaCheckBox)
            self.assertGreaterEqual(len(cbs), 4)
            live = []
            dlg.settingsChanged.connect(live.append)
            dlg._pick_audio_mode(True)
            self.assertIn({"music_mode": True}, live)
            self.assertNotIn("music_mode", win.RESTART_KEYS)
            dlg.read_aloud_check.setChecked(True)
            self.assertIn({"tts_auto_read": True}, live)
            self.assertIn("tts_auto_read", config.DEFAULT_SETTINGS)

            # Infinite persists when loaded back into a new slider window
            win.settings["history_limit"] = 0
            win._update_limit_label()
            self.assertEqual(win.history_slider.value(), 101)
            self.assertEqual(win.footer_limit_lbl.text(), "Keep chats: Infinite")
        finally:
            win._save_timer.stop()
            win.close()


if __name__ == "__main__":
    unittest.main()
