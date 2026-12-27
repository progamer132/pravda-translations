"""
loopback_capture.py - Windows WASAPI Loopback & Microphone Capture
Delegates streaming resampling and single-pass Silero VAD segmentation to audio_pipeline.py.
"""

import logging
import threading
import numpy as np
import pyaudiowpatch as pyaudio

from pipeline_sync import SentenceIdCounter
from audio_pipeline import (
    TARGET_SAMPLE_RATE,
    StreamingResampler,
    SpeechSegmenter,
    decode_interleaved_pcm,
)

logger = logging.getLogger(__name__)


def get_wasapi_loopback_devices():
    """
    Returns (devices_list, default_device_info).
    Populates ONLY WASAPI Loopback devices (desktop/headphone audio).
    """
    devices = []
    default_dev = None
    p = pyaudio.PyAudio()
    try:
        try:
            default_dev = p.get_default_wasapi_loopback()
        except Exception as e:
            logger.warning("Default WASAPI loopback query failed: %s", e)

        for dev in p.get_loopback_device_info_generator():
            devices.append({
                "index": dev["index"],
                "name": dev["name"],
                "defaultSampleRate": int(dev["defaultSampleRate"]),
                "maxInputChannels": int(dev["maxInputChannels"]),
            })
    finally:
        p.terminate()

    return devices, default_dev


def get_default_input_device():
    """Returns the default microphone in the same dict shape as loopback devices."""
    p = pyaudio.PyAudio()
    try:
        info = p.get_default_input_device_info()
    finally:
        p.terminate()
    return {
        "index": info["index"],
        "name": info["name"],
        "defaultSampleRate": int(info["defaultSampleRate"]),
        "maxInputChannels": int(info["maxInputChannels"]),
    }


def get_input_devices():
    """Returns all usable microphone/input devices (excluding WASAPI loopback devices)."""
    devices = []
    default_idx = None
    seen_names = set()
    p = pyaudio.PyAudio()
    try:
        try:
            default_idx = p.get_default_input_device_info().get("index")
        except Exception:
            default_idx = None

        count = p.get_device_count()
        for i in range(count):
            try:
                info = p.get_device_info_by_index(i)
            except Exception:
                continue
            if int(info.get("maxInputChannels", 0)) <= 0:
                continue
            if info.get("isLoopbackDevice", False):
                continue
            name = str(info.get("name", "")).strip()
            if not name or "[Loopback]" in name:
                continue
            # Prefer default device first; deduplicate identical names across host APIs.
            is_default = (info["index"] == default_idx)
            if name in seen_names and not is_default:
                continue
            seen_names.add(name)
            devices.append({
                "index": info["index"],
                "name": name,
                "defaultSampleRate": int(info["defaultSampleRate"]),
                "maxInputChannels": int(info["maxInputChannels"]),
                "is_default": is_default,
            })
    finally:
        p.terminate()

    devices.sort(key=lambda d: (0 if d.get("is_default") else 1, d["name"].lower()))
    return devices


class WASAPILoopbackCapture(threading.Thread):
    def __init__(
        self,
        device_info,
        audio_queue,
        status_callback=None,
        level_callback=None,
        silence_pause: float = 0.5,
        music_mode: bool = False,
        id_counter: SentenceIdCounter = None,
        audio_activity_callback=None,
        vad_activity_callback=None,
        error_callback=None,
    ):
        super().__init__(daemon=True)
        self.device_info = device_info
        self.audio_queue = audio_queue
        self.status_callback = status_callback
        self.level_callback = level_callback
        self.audio_activity_callback = audio_activity_callback
        self.error_callback = error_callback
        self.running = False
        self._id_counter = id_counter or SentenceIdCounter()
        self._logged_nonzero = False

        self.dev_index = self.device_info["index"]
        self.native_rate = int(self.device_info["defaultSampleRate"])
        self.channels = max(1, int(self.device_info["maxInputChannels"]))
        self.chunk_frames = 1024

        self.resampler = StreamingResampler(self.native_rate, TARGET_SAMPLE_RATE)
        self.segmenter = SpeechSegmenter(
            emit_callback=self._emit_packet,
            id_counter=self._id_counter,
            silence_pause=silence_pause,
            music_mode=music_mode,
            vad_activity_callback=vad_activity_callback,
        )

    @property
    def sentence_id(self) -> int:
        return self.segmenter.sentence_id

    @sentence_id.setter
    def sentence_id(self, value: int) -> None:
        self.segmenter.sentence_id = int(value)

    def _next_sentence_id(self) -> int:
        return self.segmenter._next_sentence_id()

    def set_silence_pause(self, seconds: float) -> None:
        self.segmenter.set_silence_pause(seconds)

    def _get_silence_pause(self) -> float:
        return self.segmenter.get_silence_pause()

    def set_music_mode(self, enabled: bool) -> None:
        self.segmenter.set_music_mode(enabled)

    def _emit_packet(self, sid: int, audio_buffer: np.ndarray, is_final: bool) -> None:
        if hasattr(self.audio_queue, "put_packet"):
            self.audio_queue.put_packet(sid, audio_buffer, bool(is_final))
        else:
            self.audio_queue.put((sid, audio_buffer, bool(is_final)))

    def run(self):
        self.running = True
        p = pyaudio.PyAudio()
        stream = None

        if self.status_callback:
            self.status_callback(f"Listening: {self.device_info['name']}")

        try:
            stream = p.open(
                format=pyaudio.paInt16,
                channels=self.channels,
                rate=self.native_rate,
                input=True,
                input_device_index=self.dev_index,
                frames_per_buffer=self.chunk_frames,
            )

            while self.running:
                try:
                    raw_data = stream.read(self.chunk_frames, exception_on_overflow=False)
                except Exception:
                    continue

                if not raw_data:
                    continue

                mono = decode_interleaved_pcm(raw_data, channels=self.channels, dtype=np.int16)
                chunk_16k = self.resampler.process(mono)
                if len(chunk_16k) == 0:
                    continue

                rms = float(np.sqrt(np.mean(chunk_16k ** 2)))
                if rms > 0.0005:
                    if not self._logged_nonzero:
                        self._logged_nonzero = True
                        logger.info("Receiving non-zero audio from %s (rms=%.4f)", self.device_info["name"], rms)
                    if self.audio_activity_callback:
                        try:
                            self.audio_activity_callback()
                        except Exception:
                            pass
                if self.level_callback:
                    try:
                        self.level_callback(rms)
                    except Exception:
                        pass

                self.segmenter.push_audio(chunk_16k)

        except Exception as e:
            logger.exception("WASAPI stream error: %s", e)
            if self.error_callback:
                try:
                    self.error_callback(f"Audio error: {e}")
                except Exception:
                    pass
            if self.status_callback:
                self.status_callback(f"Error: {e}")
        finally:
            self.running = False
            if stream:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            p.terminate()
            if self.status_callback:
                self.status_callback("Stopped")

    def stop(self):
        self.running = False
