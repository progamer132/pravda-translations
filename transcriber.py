"""
transcriber.py - High-Speed Uncensored Faster-Whisper + Async Translation
Features:
- 100% Uncensored: Dynamically suppresses asterisk tokens so Whisper cannot censor words.
- Startup language fidelity: Uses configured src_lang immediately on boot (None only for 'auto').
- Single-pass VAD: Capture thread owns Silero VAD; vad_filter=False here (no duplicate VAD).
- Reliable standard draft/final decoding (no LocalAgreement word-timestamp trimming).
- Optional initial_prompt to steer vocabulary / callouts and curb subtitle hallucinations.
- Filters DimaTorzok & standalone subtitle-credit hallucinations without blocking real callouts.
"""

import cuda_setup  # noqa: F401  (must stay imported before ctranslate2 / faster-whisper)

import re
import time
import queue
import logging
import threading
from collections import deque
import numpy as np
from concurrent.futures import ThreadPoolExecutor
import ctranslate2
from faster_whisper import WhisperModel

from translators import FastTranslator

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000

# Known Whisper subtitle-credit hallucinations (Russian & English).
_SUBTITLE_HALLUCINATION_PATTERNS = [
    re.compile(r"dimatorzok", re.IGNORECASE),
    re.compile(r"amara\.org", re.IGNORECASE),
    re.compile(
        r"^\s*(?:субтитры\s+(?:сделал|создавал|добавил|подготовил|предоставил|перевёл|перевел)|"
        r"редактор\s+субтитров|"
        r"продолжение\s+следует|"
        r"subtitles\s+(?:made\s+)?by|"
        r"thank\s+you\s+for\s+watching|"
        r"thanks\s+for\s+watching)\b.*$",
        re.IGNORECASE,
    ),
]


def is_subtitle_hallucination(text: str) -> bool:
    """
    Case-insensitive filter for known Whisper subtitle credit hallucinations
    (DimaTorzok Russian/English variants, Amara, standalone 'Продолжение следует...', etc.).
    """
    if not text:
        return False
    stripped = text.strip()
    if not stripped:
        return False
    for pat in _SUBTITLE_HALLUCINATION_PATTERNS:
        if pat.search(stripped):
            return True
    return False


def is_repetition_hallucination(text: str) -> bool:
    """
    Detects runaway Whisper repetition loops while allowing short gaming callouts
    (e.g. "go go go", "back back back", "go go go go").
    - Single-word phrases (k=1): requires 6+ consecutive repeats.
    - Multi-word phrases (k=2..4): requires 4+ consecutive repeats.
    """
    if not text:
        return False
    words = re.findall(r"[\w'-]+", text.lower())
    n = len(words)
    if n < 6:
        return False
    for k in range(1, 5):
        needed = 6 if k == 1 else 4
        if needed * k > n:
            continue
        for i in range(n - needed * k + 1):
            phrase = words[i : i + k]
            if all(words[i + r * k : i + (r + 1) * k] == phrase for r in range(1, needed)):
                return True
    return False


def build_whisper_context_prompt(base_prompt: str, recent_orig: list[str], max_chars: int = 200) -> str | None:
    """
    Combines optional user initial_prompt with the most recent finalized utterances
    so Whisper can disambiguate mumbled, clipped, or slang words from context.
    Strictly capped to max_chars to prevent prompt poisoning.
    """
    base = (base_prompt or "").strip()
    tail_parts = []
    for s in recent_orig:
        clean = re.sub(r"\s+", " ", (s or "")).strip()
        if clean and not is_subtitle_hallucination(clean) and not is_repetition_hallucination(clean):
            tail_parts.append(clean)

    # Keep the newest utterances that fit within the remaining budget.
    budget = max_chars - (len(base) + 1 if base else 0)
    chosen = []
    used = 0
    for part in reversed(tail_parts):
        cost = len(part) + (1 if chosen else 0)
        if budget <= 0 or used + cost > budget:
            if not chosen and budget > 16:
                chosen.append(part[-budget:].lstrip())
            break
        chosen.append(part)
        used += cost
    chosen.reverse()

    combined = " ".join([p for p in (base, " ".join(chosen)) if p]).strip()
    return combined or None


class TranscriberWorker(threading.Thread):
    def __init__(
        self,
        audio_queue,
        orig_callback,
        trans_callback,
        status_callback=None,
        source_lang="auto",
        target_lang="en",
        model_name="auto",
        device_callback=None,
        beam_size=2,
        translator=None,
        error_callback=None,
        music_mode: bool = False,
        initial_prompt: str = "",
        context_assist: bool = True,
        context_window: int = 4,
        stt_activity_callback=None,
        tl_activity_callback=None,
    ):
        super().__init__(daemon=True)
        self.audio_queue = audio_queue
        self.orig_callback = orig_callback
        self.trans_callback = trans_callback
        self.status_callback = status_callback
        self.device_callback = device_callback
        self.error_callback = error_callback
        self.stt_activity_callback = stt_activity_callback
        self.tl_activity_callback = tl_activity_callback

        self._lang_lock = threading.Lock()
        self.source_lang = (source_lang or "auto").strip().lower()
        self.target_lang = (target_lang or "en").strip().lower()
        self.music_mode = bool(music_mode)
        self.initial_prompt = (initial_prompt or "").strip()
        self.context_assist = bool(context_assist)
        self.context_window = max(1, min(8, int(context_window or 4)))
        self._context_history = deque(maxlen=self.context_window)  # [(orig, trans), ...]

        self.model_name = model_name
        self.beam_size = max(1, int(beam_size))
        self.running = False
        self.model = None
        self.device_used = "cpu"
        self.compute_type = "int8"
        self.asterisk_token_ids = [-1]
        self._logged_first_lang = False

        self.latest_finalized_sentence_id = 0
        self.last_draft_sid = -1
        self.last_draft_text = ""
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Translator")
        self.translator = translator or FastTranslator(error_callback=error_callback)
        if error_callback and getattr(self.translator, "error_callback", None) is None:
            self.translator.error_callback = error_callback

    def set_languages(self, source_lang, target_lang):
        with self._lang_lock:
            changed = (
                (source_lang or "auto").strip().lower() != self.source_lang
                or (target_lang or "en").strip().lower() != self.target_lang
            )
            self.source_lang = (source_lang or "auto").strip().lower()
            self.target_lang = (target_lang or "en").strip().lower()
            if changed:
                self._context_history.clear()
            src, tgt = self.source_lang, self.target_lang
        logger.info("Language updated: %s -> %s", src, tgt)

    def _get_languages(self) -> tuple[str, str]:
        with self._lang_lock:
            return self.source_lang, self.target_lang

    def set_music_mode(self, enabled: bool):
        with self._lang_lock:
            self.music_mode = bool(enabled)
        logger.info("Transcriber music mode: %s", enabled)

    def _get_music_mode(self) -> bool:
        with self._lang_lock:
            return self.music_mode

    def set_initial_prompt(self, prompt: str):
        with self._lang_lock:
            self.initial_prompt = (prompt or "").strip()

    def _get_initial_prompt(self) -> str:
        with self._lang_lock:
            return self.initial_prompt

    def set_context_assist(self, enabled: bool):
        with self._lang_lock:
            self.context_assist = bool(enabled)
        logger.info("Context assist: %s", enabled)

    def set_context_window(self, size: int):
        with self._lang_lock:
            new_size = max(1, min(8, int(size or 4)))
            if new_size != self.context_window:
                self.context_window = new_size
                self._context_history = deque(list(self._context_history)[-new_size:], maxlen=new_size)

    def reset_context(self):
        with self._lang_lock:
            self._context_history.clear()

    def _get_context_snapshot(self) -> tuple[bool, list[tuple[str, str]]]:
        with self._lang_lock:
            return self.context_assist, list(self._context_history)

    def _record_context(self, orig_text: str, trans_text: str):
        if not orig_text or not orig_text.strip():
            return
        with self._lang_lock:
            self._context_history.append((orig_text.strip(), (trans_text or "").strip()))

    def switch_model(self, model_name: str):
        if model_name != self.model_name:
            self.model_name = model_name
            self._load_model()

    def _extract_asterisk_tokens(self):
        """Suppresses all token IDs containing '*' so Whisper physically cannot censor words."""
        self.asterisk_token_ids = [-1]
        try:
            vocab = self.model.hf_tokenizer.get_vocab()
            for tok_str, tok_id in vocab.items():
                if "*" in tok_str:
                    self.asterisk_token_ids.append(tok_id)
        except Exception as e:
            logger.warning("Token suppression warning: %s", e)

    def resolve_model_name(self) -> str:
        if self.model_name and self.model_name != "auto":
            return self.model_name
        return "large-v3-turbo" if ctranslate2.get_cuda_device_count() > 0 else "small"

    def _warm_up(self):
        try:
            src, _tgt = self._get_languages()
            lang_param = None if src == "auto" else src
            self.model.transcribe(
                np.zeros(8000, dtype=np.float32),
                language=lang_param,
                beam_size=1,
                without_timestamps=True,
                vad_filter=False,
            )
        except Exception as e:
            logger.warning("Warm-up skipped: %s", e)

    def _load_model(self):
        self.loaded_model_name = self.resolve_model_name()
        cuda_available = ctranslate2.get_cuda_device_count() > 0
        if cuda_available:
            for ct in ["int8_float16", "float16"]:
                try:
                    if self.status_callback:
                        self.status_callback(f"Loading Whisper {self.loaded_model_name} (CUDA {ct})...")
                    self.model = WhisperModel(self.loaded_model_name, device="cuda", compute_type=ct)
                    self.device_used = "cuda"
                    self.compute_type = ct
                    self._extract_asterisk_tokens()
                    self._warm_up()
                    if self.status_callback:
                        self.status_callback(f"Model ready (CUDA {ct})")
                    if self.device_callback:
                        self.device_callback(self.device_used)
                    logger.info(
                        "Loaded %s on CUDA (%s) | Suppressed %d asterisk tokens | src_lang=%s",
                        self.loaded_model_name, ct, len(self.asterisk_token_ids), self._get_languages()[0],
                    )
                    return
                except Exception as e:
                    logger.warning("CUDA %s init failed: %s", ct, e)

        if self.model_name == "auto":
            self.loaded_model_name = "small"
        try:
            if self.status_callback:
                self.status_callback(f"Loading Whisper {self.loaded_model_name} (CPU int8)...")
            self.model = WhisperModel(self.loaded_model_name, device="cpu", compute_type="int8")
            self.device_used = "cpu"
            self.compute_type = "int8"
            self._extract_asterisk_tokens()
            if self.status_callback:
                self.status_callback("Model ready (CPU int8)")
            if self.device_callback:
                self.device_callback(self.device_used)
            logger.info("Loaded %s on CPU (int8) | src_lang=%s", self.loaded_model_name, self._get_languages()[0])
        except Exception as e:
            logger.exception("Model load fatal error: %s", e)
            if self.status_callback:
                self.status_callback(f"Load error: {e}")

    def _notify(self, cb, *args):
        if cb:
            try:
                cb(*args)
            except Exception:
                pass

    def _async_translate(
        self,
        sentence_id: int,
        clean_orig: str,
        effective_src: str,
        target_lang: str,
        audio_dur_s: float,
        whisper_ms: int,
        is_final: bool,
    ):
        if not is_final and sentence_id <= self.latest_finalized_sentence_id:
            return
        if not is_final and not getattr(self.translator, "draft_ok", True):
            return

        ctx_enabled, ctx_items = self._get_context_snapshot()
        t1 = time.time()
        try:
            if ctx_enabled and (
                getattr(self.translator, "supports_context", False)
                or hasattr(self.translator, "primary") and getattr(self.translator.primary, "supports_context", False)
            ):
                clean_trans = self.translator.translate(
                    clean_orig, effective_src, target_lang,
                    context=ctx_items, context_assist=True,
                )
            else:
                clean_trans = self.translator.translate(clean_orig, effective_src, target_lang)
        except Exception as e:
            logger.exception("Translation worker exception: %s", e)
            self._notify(self.error_callback, f"Translation error: {e}")
            clean_trans = clean_orig
        trans_ms = int((time.time() - t1) * 1000)

        if not is_final and sentence_id <= self.latest_finalized_sentence_id:
            return

        if is_final:
            self.latest_finalized_sentence_id = max(self.latest_finalized_sentence_id, sentence_id)
            self._record_context(clean_orig, clean_trans)
            if sentence_id == self.last_draft_sid:
                self.last_draft_sid = -1
                self.last_draft_text = ""

        if clean_trans:
            self._notify(self.tl_activity_callback)

        status_str = "FINAL" if is_final else "DRAFT"
        logger.info(
            "[Sentence #%s | %s | Audio: %.1fs | Whisper: %dms | Translate: %dms]",
            sentence_id, status_str, audio_dur_s, whisper_ms, trans_ms,
        )

        if self.trans_callback:
            self.trans_callback(sentence_id, clean_trans, is_final)

    def _transcribe_packet(self, sentence_id: int, audio_segment: np.ndarray, is_final: bool) -> None:
        if len(audio_segment) == 0:
            return
        if not is_final and sentence_id <= self.latest_finalized_sentence_id:
            return

        if is_final and hasattr(self.audio_queue, "mark_finalized"):
            self.audio_queue.mark_finalized(sentence_id)

        music_mode = self._get_music_mode()
        audio_dur_s = len(audio_segment) / SAMPLE_RATE
        src_lang, target_lang = self._get_languages()
        lang_param = None if src_lang == "auto" else src_lang
        base_prompt = self._get_initial_prompt()
        ctx_enabled, ctx_items = self._get_context_snapshot()
        if ctx_enabled and not music_mode and ctx_items:
            prompt = build_whisper_context_prompt(base_prompt, [o for o, _t in ctx_items])
        else:
            prompt = base_prompt or None

        if not self._logged_first_lang:
            self._logged_first_lang = True
            logger.info("First transcribe call using language=%r (configured src_lang=%r)", lang_param, src_lang)

        t0 = time.time()
        # Single-pass Silero VAD lives in capture; vad_filter=False here.
        # Standard reliable draft/final decoding without word-timestamp trimming.
        segments, info = self.model.transcribe(
            audio_segment,
            language=lang_param,
            initial_prompt=prompt,
            suppress_tokens=self.asterisk_token_ids,
            beam_size=self.beam_size,
            temperature=0.0,
            condition_on_previous_text=False,
            repetition_penalty=1.05,
            no_repeat_ngram_size=0,
            compression_ratio_threshold=2.2,
            log_prob_threshold=-1.0,
            no_speech_threshold=0.75 if music_mode else 0.65,
            word_timestamps=False,
            without_timestamps=True,
            vad_filter=False,
        )

        texts = []
        for s in segments:
            if not s.text or not s.text.strip():
                continue
            if not music_mode and s.no_speech_prob is not None and s.no_speech_prob > 0.7:
                continue
            if s.compression_ratio is not None and s.compression_ratio > 2.2:
                continue
            if s.avg_logprob is not None and s.avg_logprob < -1.0:
                continue
            texts.append(s.text.strip())

        clean_orig = re.sub(r"\s+", " ", " ".join(texts)).strip()
        if not clean_orig:
            return

        if is_subtitle_hallucination(clean_orig):
            logger.info("Dropped subtitle hallucination: %s", clean_orig)
            return

        if is_repetition_hallucination(clean_orig):
            logger.info("Dropped hallucination loop: %s", clean_orig)
            return

        if is_final:
            self.latest_finalized_sentence_id = max(self.latest_finalized_sentence_id, sentence_id)
        elif sentence_id <= self.latest_finalized_sentence_id:
            return

        whisper_ms = int((time.time() - t0) * 1000)
        self._notify(self.stt_activity_callback)

        if self.orig_callback:
            self.orig_callback(sentence_id, clean_orig, is_final)

        if not is_final:
            if sentence_id == self.last_draft_sid and clean_orig == self.last_draft_text:
                return
            self.last_draft_sid = sentence_id
            self.last_draft_text = clean_orig
        elif sentence_id == self.last_draft_sid:
            self.last_draft_sid = -1
            self.last_draft_text = ""

        detected_lang = getattr(info, "language", "auto")
        effective_src = detected_lang if src_lang == "auto" else src_lang

        self.executor.submit(
            self._async_translate,
            sentence_id,
            clean_orig,
            effective_src,
            target_lang,
            audio_dur_s,
            whisper_ms,
            is_final,
        )

    def run(self):
        self.running = True
        self._load_model()
        if not self.model:
            return

        while self.running:
            try:
                item = self.audio_queue.get(timeout=0.3)
            except (queue.Empty, TimeoutError):
                continue

            if item is None:
                break

            if isinstance(item, tuple) and len(item) == 3:
                sentence_id, audio_segment, is_final = item
            else:
                sentence_id, audio_segment, is_final = 0, item, True

            try:
                self._transcribe_packet(sentence_id, audio_segment, bool(is_final))
            except Exception as e:
                logger.exception("Transcriber loop error: %s", e)
                self._notify(self.error_callback, f"STT error: {e}")
            finally:
                self.audio_queue.task_done()

    def stop(self):
        self.running = False
        if hasattr(self.audio_queue, "request_stop"):
            self.audio_queue.request_stop()
        self.executor.shutdown(wait=False)
