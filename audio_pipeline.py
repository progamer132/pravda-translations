"""
audio_pipeline.py - Shared streaming audio processing for Pravda Translations.

Provides:
- StreamingResampler: stateful resampler (soxr.ResampleStream if installed,
  otherwise buffered scipy.signal.resample_poly with overlap continuity).
- SileroVAD: single-pass ONNX Silero VAD reusing faster-whisper's bundled
  silero_vad_v6.onnx model on exact 32ms (512-sample @ 16 kHz) frames (0 VRAM).
- SpeechSegmenter: Speech Mode (Silero VAD + ~416ms pre-roll ring buffer) and
  Music/Lyrics Mode (bypass VAD, emit rolling ~3.5s overlapping windows).
- mix_pcm_streams: aligns/pads multi-PID streams to max length and soft-clips.
"""

import os
import math
import time
import logging
import threading
from collections import deque
from typing import Callable, Optional

import numpy as np
import scipy.signal

from pipeline_sync import SentenceIdCounter

logger = logging.getLogger(__name__)

TARGET_SAMPLE_RATE = 16000
VAD_FRAME_SAMPLES = 512      # 32ms @ 16 kHz (required by Silero VAD)
VAD_CONTEXT_SAMPLES = 64     # Silero v6 rolling context window
PREROLL_FRAMES = 13          # 13 * 32ms = 416ms pre-roll buffer

try:
    import soxr  # type: ignore
    _HAS_SOXR = True
except Exception:
    soxr = None
    _HAS_SOXR = False


def _find_silero_onnx() -> Optional[str]:
    import sys
    candidates = []
    if getattr(sys, "frozen", False):
        bundle_dir = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
        candidates.append(os.path.join(bundle_dir, "faster_whisper", "assets", "silero_vad_v6.onnx"))
    try:
        import faster_whisper
        candidates.append(os.path.join(os.path.dirname(faster_whisper.__file__), "assets", "silero_vad_v6.onnx"))
    except Exception:
        pass
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


class StreamingResampler:
    """
    Stateful mono float32 resampler preserving phase and filter continuity across chunks.
    Uses soxr.ResampleStream when available; falls back to buffered scipy.signal.resample_poly
    so chunk boundaries never produce clicks or fractional sample-rate drift.
    """

    def __init__(self, src_rate: int, dst_rate: int = TARGET_SAMPLE_RATE):
        self.src_rate = int(src_rate)
        self.dst_rate = int(dst_rate)
        self._passthrough = self.src_rate == self.dst_rate
        self._soxr_stream = None
        self._up = 1
        self._down = 1
        self._in_buf = np.empty(0, dtype=np.float32)
        self._tail_in = 0
        self._tail_out = 0

        if self._passthrough:
            return

        if _HAS_SOXR:
            try:
                self._soxr_stream = soxr.ResampleStream(
                    self.src_rate, self.dst_rate, num_channels=1, dtype="float32", quality="HQ"
                )
                return
            except Exception as e:
                logger.warning("soxr init failed (%s); falling back to resample_poly", e)
                self._soxr_stream = None

        g = math.gcd(self.src_rate, self.dst_rate)
        self._up = self.dst_rate // g
        self._down = self.src_rate // g
        # Carry exact-ratio input context so boundary transients of the FIR filter are discarded.
        # Ensure context is an exact multiple of _down for sample-accurate alignment.
        pad_blocks = max(2, math.ceil(64 / self._down))
        self._tail_in = pad_blocks * self._down
        self._tail_out = pad_blocks * self._up
        self._in_buf = np.zeros(self._tail_in, dtype=np.float32)

    @property
    def backend(self) -> str:
        if self._passthrough:
            return "passthrough"
        return "soxr" if self._soxr_stream is not None else "resample_poly"

    def process(self, chunk: np.ndarray) -> np.ndarray:
        if chunk is None or len(chunk) == 0:
            return np.empty(0, dtype=np.float32)
        x = np.asarray(chunk, dtype=np.float32).reshape(-1)
        if self._passthrough:
            return x
        if self._soxr_stream is not None:
            return np.asarray(self._soxr_stream.resample_chunk(x), dtype=np.float32)

        # Stateful resample_poly: keep _tail_in samples of left context and only emit
        # whole multiples of _down input samples beyond that context so every output
        # sample maps monotonically with zero drift or boundary discontinuity.
        combined = np.concatenate((self._in_buf, x))
        available = len(combined) - self._tail_in
        usable_new = (available // self._down) * self._down
        if usable_new <= 0:
            self._in_buf = combined
            return np.empty(0, dtype=np.float32)

        # Include a small right lookahead if already present so the FIR filter is smooth.
        right_avail = len(combined) - (self._tail_in + usable_new)
        right_pad = min(right_avail, self._tail_in)
        window = combined[: self._tail_in + usable_new + right_pad]
        resampled = scipy.signal.resample_poly(window, self._up, self._down).astype(np.float32)
        expected_out = (usable_new // self._down) * self._up
        out = resampled[self._tail_out : self._tail_out + expected_out]

        # Advance input buffer keeping exactly _tail_in samples before the next new sample.
        self._in_buf = combined[usable_new:]
        return out

    def reset(self) -> None:
        if self._soxr_stream is not None:
            try:
                self._soxr_stream.clear()
            except Exception:
                pass
        elif not self._passthrough:
            self._in_buf = np.zeros(self._tail_in, dtype=np.float32)


class SileroVAD:
    """
    Lightweight streaming Silero VAD (ONNX, CPU-only, 0 VRAM).
    Maintains recurrent state (h, c) and 64-sample context across 512-sample (32ms) frames.
    """

    def __init__(self, model_path: Optional[str] = None):
        self.available = False
        self._session = None
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, VAD_CONTEXT_SAMPLES), dtype=np.float32)

        path = model_path or _find_silero_onnx()
        if not path:
            logger.warning("Silero VAD ONNX model not found; falling back to energy VAD")
            return

        try:
            import onnxruntime
            opts = onnxruntime.SessionOptions()
            opts.inter_op_num_threads = 1
            opts.intra_op_num_threads = 1
            opts.enable_cpu_mem_arena = False
            opts.log_severity_level = 4
            self._session = onnxruntime.InferenceSession(
                path, providers=["CPUExecutionProvider"], sess_options=opts
            )
            self.available = True
            logger.info("Loaded Silero VAD ONNX (CPU, 0 VRAM): %s", os.path.basename(path))
        except Exception as e:
            logger.warning("Could not initialize Silero VAD (%s); falling back to energy VAD", e)

    def reset(self) -> None:
        self._h.fill(0.0)
        self._c.fill(0.0)
        self._context.fill(0.0)

    def is_speech_prob(self, frame_512: np.ndarray) -> float:
        """Returns speech probability in [0.0, 1.0] for one 512-sample float32 frame @ 16 kHz."""
        if not self.available or self._session is None:
            rms = float(np.sqrt(np.mean(frame_512 ** 2))) if len(frame_512) else 0.0
            return min(1.0, rms / 0.015)

        frame = np.asarray(frame_512, dtype=np.float32).reshape(1, VAD_FRAME_SAMPLES)
        inp = np.concatenate([self._context, frame], axis=1)
        out, h_next, c_next = self._session.run(
            None, {"input": inp, "h": self._h, "c": self._c}
        )
        self._h = h_next
        self._c = c_next
        self._context = frame[:, -VAD_CONTEXT_SAMPLES:]
        return float(np.squeeze(out))


def mix_pcm_streams(chunks: list[np.ndarray]) -> np.ndarray:
    """
    Mixes multiple 1D float32 chunks without truncating to min_len.
    Shorter streams are zero-padded to the longest chunk, summed, and soft-clipped
    when peak exceeds 1.0 so multi-PID audio stays clean without clipping.
    """
    if not chunks:
        return np.empty(0, dtype=np.float32)
    if len(chunks) == 1:
        return np.asarray(chunks[0], dtype=np.float32)

    max_len = max(len(c) for c in chunks)
    if max_len == 0:
        return np.empty(0, dtype=np.float32)

    acc = np.zeros(max_len, dtype=np.float32)
    for c in chunks:
        arr = np.asarray(c, dtype=np.float32)
        if len(arr) > 0:
            acc[: len(arr)] += arr

    peak = float(np.max(np.abs(acc)))
    if peak > 1.0:
        # Soft-clip smoothly into [-1.0, 1.0] without harsh digital clipping.
        acc = np.tanh(acc).astype(np.float32)
    return acc


def decode_interleaved_pcm(data, channels: int = 2, dtype=np.float32) -> np.ndarray:
    """Converts raw bytes or ndarray PCM into mono float32 in [-1.0, 1.0]."""
    if data is None:
        return np.empty(0, dtype=np.float32)
    ch = max(1, int(channels))
    itemsize = np.dtype(dtype).itemsize
    frame_bytes = itemsize * ch

    if isinstance(data, np.ndarray):
        arr = data
        if arr.ndim == 2:
            if arr.shape[1] == 1:
                mono = arr[:, 0].astype(np.float32)
            else:
                mono = np.mean(arr, axis=1, dtype=np.float32)
        else:
            usable = (arr.size // ch) * ch
            if usable == 0:
                return np.empty(0, dtype=np.float32)
            mono = (
                np.mean(arr[:usable].reshape(-1, ch), axis=1, dtype=np.float32)
                if ch > 1
                else arr[:usable].astype(np.float32)
            )
    elif isinstance(data, (bytes, bytearray, memoryview)):
        usable_bytes = (len(data) // frame_bytes) * frame_bytes
        if usable_bytes == 0:
            return np.empty(0, dtype=np.float32)
        arr = np.frombuffer(data[:usable_bytes], dtype=dtype)
        mono = (
            np.mean(arr.reshape(-1, ch), axis=1, dtype=np.float32)
            if ch > 1
            else arr.astype(np.float32)
        )
    else:
        return np.empty(0, dtype=np.float32)

    if dtype == np.int16:
        mono = mono / 32768.0
    elif dtype == np.int32:
        mono = mono / 2147483648.0
    return np.asarray(mono, dtype=np.float32)


class SpeechSegmenter:
    """
    Single-pass capture segmenter supporting:
      - Speech Mode (default): Silero VAD on 32ms (512-sample) frames + ~416ms pre-roll
        ring buffer so word starts are never clipped and non-speech never reaches Whisper.
      - Music / Lyrics Mode: bypasses VAD gating and emits rolling ~3.5s overlapping
        windows directly to Whisper so songs/lyrics flow cleanly without 9.5s cuts.
    """

    def __init__(
        self,
        emit_callback: Callable[[int, np.ndarray, bool], None],
        id_counter: Optional[SentenceIdCounter] = None,
        silence_pause: float = 0.5,
        music_mode: bool = False,
        vad: Optional[SileroVAD] = None,
        vad_threshold: float = 0.28,
        preroll_frames: int = PREROLL_FRAMES,
        max_sentence_duration: float = 9.5,
        min_sentence_duration: float = 0.35,
        draft_interval: float = 0.85,
        min_draft_duration: float = 0.6,
        music_window_sec: float = 3.5,
        music_hop_sec: float = 1.75,
        vad_activity_callback: Optional[Callable[[bool], None]] = None,
    ):
        self.emit_callback = emit_callback
        self.vad_activity_callback = vad_activity_callback
        self._id_counter = id_counter or SentenceIdCounter()
        self._param_lock = threading.Lock()
        self.silence_pause = max(0.1, float(silence_pause))
        self.music_mode = bool(music_mode)
        self.vad = vad if vad is not None else SileroVAD()
        self.vad_threshold = float(vad_threshold)
        self.max_sentence_duration = float(max_sentence_duration)
        self.min_sentence_duration = float(min_sentence_duration)
        self.draft_interval = float(draft_interval)
        self.min_draft_duration = float(min_draft_duration)
        self.music_window_samples = int(music_window_sec * TARGET_SAMPLE_RATE)
        self.music_hop_samples = int(music_hop_sec * TARGET_SAMPLE_RATE)

        self.sentence_id = self._id_counter.next()
        self._remainder = np.empty(0, dtype=np.float32)
        self._preroll = deque(maxlen=max(1, int(preroll_frames)))
        self._speech_frames: list[np.ndarray] = []
        self._is_speaking = False
        self._silence_samples = 0
        self._last_draft_time = 0.0

        # Music mode rolling buffer
        self._music_buf = np.empty(0, dtype=np.float32)
        self._music_since_emit = 0

    def set_silence_pause(self, seconds: float) -> None:
        with self._param_lock:
            self.silence_pause = max(0.1, float(seconds))

    def get_silence_pause(self) -> float:
        with self._param_lock:
            return self.silence_pause

    def set_music_mode(self, enabled: bool) -> None:
        with self._param_lock:
            new_val = bool(enabled)
            if new_val == self.music_mode:
                return
            self.music_mode = new_val
        self.reset_state()
        logger.info("Capture mode switched to: %s", "Music/Lyrics" if new_val else "Speech (Silero VAD)")

    def get_music_mode(self) -> bool:
        with self._param_lock:
            return self.music_mode

    def _next_sentence_id(self) -> int:
        self.sentence_id = self._id_counter.next()
        return self.sentence_id

    def reset_state(self) -> None:
        self._preroll.clear()
        self._speech_frames.clear()
        self._is_speaking = False
        self._silence_samples = 0
        self._last_draft_time = 0.0
        self._music_buf = np.empty(0, dtype=np.float32)
        self._music_since_emit = 0
        if self.vad is not None:
            self.vad.reset()

    def push_audio(self, samples_16k: np.ndarray, now: Optional[float] = None) -> None:
        """Feeds arbitrarily sized 16 kHz mono float32 chunks into the segmenter."""
        if samples_16k is None or len(samples_16k) == 0:
            return
        if now is None:
            now = time.monotonic()

        x = np.asarray(samples_16k, dtype=np.float32).reshape(-1)
        if self.get_music_mode():
            self._push_music(x)
            return

        buf = np.concatenate((self._remainder, x)) if len(self._remainder) else x
        offset = 0
        total = len(buf)
        while offset + VAD_FRAME_SAMPLES <= total:
            frame = buf[offset : offset + VAD_FRAME_SAMPLES]
            offset += VAD_FRAME_SAMPLES
            self._process_speech_frame(frame, now)
        self._remainder = buf[offset:].copy()

    def _notify_vad(self, active: bool) -> None:
        if self.vad_activity_callback:
            try:
                self.vad_activity_callback(active)
            except Exception:
                pass

    def _push_music(self, x: np.ndarray) -> None:
        self._music_buf = np.concatenate((self._music_buf, x)) if len(self._music_buf) else x
        self._music_since_emit += len(x)

        # Keep at most music_window_samples in rolling buffer.
        if len(self._music_buf) > self.music_window_samples:
            self._music_buf = self._music_buf[-self.music_window_samples :]

        if (
            len(self._music_buf) >= self.music_window_samples
            and self._music_since_emit >= self.music_hop_samples
        ):
            # Skip emitting pure digital silence even in music mode.
            rms = float(np.sqrt(np.mean(self._music_buf ** 2)))
            if rms > 0.001:
                self._notify_vad(True)
                self.emit_callback(self.sentence_id, self._music_buf.copy(), True)
                self._next_sentence_id()
            self._music_since_emit = 0

    def _process_speech_frame(self, frame: np.ndarray, now: float) -> None:
        # Apply gentle adaptive gain ONLY to the copy fed into Silero VAD so quiet
        # compressed Discord voice still triggers speech detection without altering audio.
        rms = float(np.sqrt(np.mean(frame ** 2))) if len(frame) else 0.0
        if 0.002 < rms < 0.04:
            gain = min(4.0, 0.04 / rms)
            vad_frame = np.clip(frame * gain, -1.0, 1.0).astype(np.float32)
        else:
            vad_frame = frame

        prob = self.vad.is_speech_prob(vad_frame)
        # Mild hysteresis prevents rapid chattering right around threshold.
        thresh = self.vad_threshold * 0.65 if self._is_speaking else self.vad_threshold
        is_speech = prob >= thresh

        if is_speech:
            self._notify_vad(True)
            if not self._is_speaking:
                self._is_speaking = True
                self._silence_samples = 0
                self._last_draft_time = now
                # Prepend ~416ms pre-roll ring buffer so initial syllables are never clipped.
                self._speech_frames = list(self._preroll)
                self._preroll.clear()
            else:
                self._silence_samples = 0

            self._speech_frames.append(frame)
            cur_samples = len(self._speech_frames) * VAD_FRAME_SAMPLES
            cur_dur = cur_samples / TARGET_SAMPLE_RATE

            if cur_dur >= self.max_sentence_duration:
                audio_buffer = np.concatenate(self._speech_frames)
                self.emit_callback(self.sentence_id, audio_buffer, True)
                self._next_sentence_id()
                self._speech_frames.clear()
                self._is_speaking = False
                self._silence_samples = 0
                self._last_draft_time = 0.0
            elif cur_dur >= self.min_draft_duration and (now - self._last_draft_time) >= self.draft_interval:
                audio_buffer = np.concatenate(self._speech_frames)
                self.emit_callback(self.sentence_id, audio_buffer, False)
                self._last_draft_time = now
        else:
            if self._is_speaking:
                self._speech_frames.append(frame)
                self._silence_samples += VAD_FRAME_SAMPLES
                pause_samples = int(self.get_silence_pause() * TARGET_SAMPLE_RATE)
                if self._silence_samples >= pause_samples:
                    total_dur = (len(self._speech_frames) * VAD_FRAME_SAMPLES) / TARGET_SAMPLE_RATE
                    if total_dur >= self.min_sentence_duration:
                        audio_buffer = np.concatenate(self._speech_frames)
                        self.emit_callback(self.sentence_id, audio_buffer, True)
                        self._next_sentence_id()
                    self._speech_frames.clear()
                    self._is_speaking = False
                    self._silence_samples = 0
                    self._last_draft_time = 0.0
            else:
                self._preroll.append(frame)

    def flush(self) -> None:
        """Emits any trailing active speech buffer when stopping capture cleanly."""
        if self._is_speaking and self._speech_frames:
            total_dur = (len(self._speech_frames) * VAD_FRAME_SAMPLES) / TARGET_SAMPLE_RATE
            if total_dur >= self.min_sentence_duration:
                audio_buffer = np.concatenate(self._speech_frames)
                self.emit_callback(self.sentence_id, audio_buffer, True)
                self._next_sentence_id()
        self.reset_state()
