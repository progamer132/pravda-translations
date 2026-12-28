"""
app_audio_capture.py - Per-Process Audio Capture for Windows
Uses pycaw to discover audio sessions and proctap.ProcTap (WASAPI process loopback)
to capture specific apps (e.g. Discord, browsers, Spotify) and delegates streaming
resampling, multi-PID mixing, and Silero VAD segmentation to audio_pipeline.py.
"""

import os
import time
import queue
import logging
import threading
import psutil
import numpy as np

from pipeline_sync import SentenceIdCounter
from audio_pipeline import (
    TARGET_SAMPLE_RATE,
    StreamingResampler,
    SpeechSegmenter,
    decode_interleaved_pcm,
    mix_pcm_streams,
)

logger = logging.getLogger(__name__)

try:
    import proctap
    if not hasattr(proctap, "ProcTap"):
        proctap.ProcTap = proctap.ProcessAudioCapture
    PROCTAP_AVAILABLE = True
except Exception as e:
    PROCTAP_AVAILABLE = False
    PROCTAP_ERROR = str(e)

from pycaw.pycaw import AudioUtilities

PROCTAP_SAMPLE_RATE = 48000
PROCTAP_CHANNELS = 2
PID_WATCH_INTERVAL_SEC = 3.0


def _visible_window_titles() -> dict:
    """Returns {pid: title} for every visible top-level window that has a title."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    titles = {}
    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value and pid.value not in titles:
            titles[pid.value] = buf.value
        return True

    try:
        user32.EnumWindows(EnumProc(_cb), 0)
    except Exception as e:
        logger.warning("Window enumeration failed: %s", e)
    return titles


def get_active_audio_apps():
    """
    Lists apps that can be isolated for translation. Combines:
      * processes that own a Windows audio session (pycaw), flagged 'active' when playing
      * processes with a visible window (so apps that are silent right now still show up)
    Returns a list of dicts sorted with playing apps first:
        {"name", "pids", "active", "has_audio", "title", "exe", "display"}
    """
    own_pid = os.getpid()
    apps = {}

    def _entry(name):
        return apps.setdefault(name, {
            "name": name, "active_pids": set(), "audio_pids": set(), "window_pids": set(),
            "active": False, "has_audio": False, "title": "", "exe": "",
        })

    try:
        for session in AudioUtilities.GetAllSessions():
            proc = session.Process
            if not proc:
                continue
            try:
                pid = proc.pid
                if pid in (0, 4, own_pid):
                    continue
                name = proc.name()
                entry = _entry(name)
                entry["audio_pids"].add(pid)
                entry["has_audio"] = True
                if session.State == 1:   # 1 = Active (playing right now)
                    entry["active"] = True
                    entry["active_pids"].add(pid)
            except Exception:
                continue
    except Exception as e:
        logger.warning("Error enumerating audio sessions: %s", e)

    titles = _visible_window_titles()
    for pid, title in titles.items():
        if pid in (0, 4, own_pid):
            continue
        try:
            proc = psutil.Process(pid)
            name = proc.name()
        except Exception:
            continue
        entry = _entry(name)
        entry["window_pids"].add(pid)
        if not entry["title"]:
            entry["title"] = title
        if not entry["exe"]:
            try:
                entry["exe"] = proc.exe()
            except Exception:
                pass

    result = []
    for name, data in apps.items():
        active_pids = sorted(data["active_pids"])
        audio_only_pids = sorted(data["audio_pids"] - data["active_pids"])
        window_only_pids = sorted(data["window_pids"] - data["audio_pids"])
        pids = active_pids + audio_only_pids + window_only_pids
        if not pids:
            continue
        tag = "Playing" if data["active"] else ("Audio" if data["has_audio"] else "Window")
        result.append({
            "name": name,
            "pids": pids,
            "audio_pids": active_pids + audio_only_pids,
            "active": data["active"],
            "has_audio": data["has_audio"],
            "title": data["title"],
            "exe": data["exe"],
            "display": f"{name} ({tag})",
        })

    rank = lambda x: (0 if x["active"] else 1 if x["has_audio"] else 2, x["name"].lower())
    result.sort(key=rank)
    return result


def _all_ancestors(pid: int) -> set[int]:
    """Returns strict ancestor PIDs for pid (cycle-safe, excluding 0/4)."""
    ancestors = set()
    seen = {pid}
    try:
        cur = psutil.Process(pid)
    except Exception:
        return ancestors
    while True:
        try:
            parent = cur.parent()
        except Exception:
            break
        if parent is None:
            break
        ppid = parent.pid
        if ppid in (0, 4) or ppid in seen:
            break
        seen.add(ppid)
        ancestors.add(ppid)
        cur = parent
    return ancestors


def _top_same_name_ancestor(pid: int, target_lower: str | None) -> int:
    """
    Walks parent() upward while parent matches target_lower (and is not 0/4/own_pid).
    Returns the highest matching same-name ancestor PID, or pid itself.
    """
    if not target_lower:
        return pid
    own_pid = os.getpid()
    seen = {pid}
    top = pid
    try:
        cur = psutil.Process(pid)
    except Exception:
        return pid
    while True:
        try:
            parent = cur.parent()
        except Exception:
            break
        if parent is None:
            break
        ppid = parent.pid
        if ppid in (0, 4, own_pid) or ppid in seen:
            break
        try:
            pname = (parent.name() or "").lower()
        except Exception:
            break
        if pname != target_lower:
            break
        seen.add(ppid)
        top = ppid
        cur = parent
    return top


def _is_covered_by(pid: int, root_pids: set[int]) -> bool:
    """True when pid equals or descends from any PID in root_pids."""
    if not root_pids:
        return False
    if pid in root_pids:
        return True
    return bool(_all_ancestors(pid) & root_pids)


def _select_independent_roots(pids: list[int], app_name: str | None = None) -> list[int]:
    """
    Prunes candidate PIDs to independent top-most process-tree roots so WASAPI
    PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE captures every audio subtree
    exactly once (zero parent+child echo, zero missed sibling subtrees).

    - When app_name is provided, each candidate walks up to its top-most same-name
      ancestor (e.g., Discord's sibling renderer + AudioService both collapse to the
      main Discord.exe root PID, without climbing into explorer.exe/Steam.exe).
    - Separate subtrees that do not share a same-name ancestor remain as distinct roots.
    - Non-existent/inaccessible PIDs are preserved without raising.
    """
    own_pid = os.getpid()
    unique = [int(p) for p in dict.fromkeys(pids) if p not in (0, 4, own_pid)]
    if not unique:
        return []

    target_lower = app_name.lower() if app_name else None
    promoted = []
    for pid in unique:
        root = _top_same_name_ancestor(pid, target_lower) if target_lower else pid
        if root not in promoted:
            promoted.append(root)

    if len(promoted) <= 1:
        return promoted

    # Remove any candidate that is already a descendant of another candidate root.
    ancestor_map = {pid: _all_ancestors(pid) for pid in promoted}
    promoted_set = set(promoted)
    roots = [pid for pid in promoted if not (ancestor_map[pid] & (promoted_set - {pid}))]
    return roots or promoted


def _discover_audio_session_pids(app_name: str) -> tuple[list[int], list[int]]:
    """
    Queries Windows audio sessions matching app_name.
    Returns (active_pids, all_audio_pids), both sorted and excluding 0/4/own_pid.
    Initializes COM on worker threads when needed so GetAllSessions() succeeds.
    """
    if not app_name:
        return ([], [])
    target = app_name.lower()
    own_pid = os.getpid()
    active_pids = set()
    all_pids = set()
    com_inited = False
    try:
        try:
            import comtypes
            comtypes.CoInitialize()
            com_inited = True
        except Exception:
            pass
        for session in AudioUtilities.GetAllSessions():
            proc = session.Process
            if not proc:
                continue
            try:
                pid = proc.pid
                if pid in (0, 4, own_pid):
                    continue
                if (proc.name() or "").lower() != target:
                    continue
                all_pids.add(pid)
                if session.State == 1:
                    active_pids.add(pid)
            except Exception:
                continue
    except Exception as e:
        logger.debug("Audio session discovery warning (%s): %s", app_name, e)
    finally:
        if com_inited:
            try:
                import comtypes
                comtypes.CoUninitialize()
            except Exception:
                pass
    return (sorted(active_pids), sorted(all_pids))


def _discover_pids_for_name(app_name: str) -> list[int]:
    """Finds currently running PIDs matching an executable name (for child PID restart recovery)."""
    if not app_name:
        return []
    target = app_name.lower()
    own_pid = os.getpid()
    pids = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            pid = proc.info["pid"]
            name = (proc.info["name"] or "").lower()
            if pid not in (0, 4, own_pid) and name == target:
                pids.append(pid)
        except Exception:
            continue
    return pids


class ProcessLoopbackCapture(threading.Thread):
    """
    Captures audio from one or multiple specific application PIDs using proctap.ProcTap.
    Each PID owns a stateful StreamingResampler; streams are padded/aligned and soft-clipped
    via mix_pcm_streams before single-pass Silero VAD (or Music/Lyrics rolling windows).
    """

    def __init__(
        self,
        selected_pids: list[int],
        audio_queue,
        status_callback=None,
        level_callback=None,
        silence_pause: float = 0.5,
        music_mode: bool = False,
        app_name: str = None,
        id_counter: SentenceIdCounter = None,
        audio_activity_callback=None,
        vad_activity_callback=None,
        error_callback=None,
    ):
        super().__init__(daemon=True)
        self._fallback_pids = list(dict.fromkeys(selected_pids))
        self.app_name = app_name
        self.selected_pids = _select_independent_roots(self._fallback_pids, app_name=app_name)
        logger.info(
            "App capture init (%s): discovered PIDs=%s -> independent root(s)=%s",
            self.app_name or "unknown", self._fallback_pids, self.selected_pids,
        )
        self.audio_queue = audio_queue
        self.status_callback = status_callback
        self.level_callback = level_callback
        self.audio_activity_callback = audio_activity_callback
        self.error_callback = error_callback
        self.running = False
        self._id_counter = id_counter or SentenceIdCounter()
        self._logged_nonzero = False

        self.pid_queues = {}
        self.pid_resamplers = {}
        self.pid_formats = {}  # pid -> (sample_rate, channels, dtype)
        self.taps = {}
        self.lock = threading.Lock()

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

    def _make_callback(self, pid: int):
        def on_data(data, *args):
            if not self.running or data is None or len(data) == 0:
                return
            try:
                with self.lock:
                    q = self.pid_queues.get(pid)
                    resampler = self.pid_resamplers.get(pid)
                    fmt = self.pid_formats.get(pid, (PROCTAP_SAMPLE_RATE, PROCTAP_CHANNELS, np.float32))
                if q is None or resampler is None:
                    return
                _sr, channels, dtype = fmt
                mono = decode_interleaved_pcm(data, channels=channels, dtype=dtype)
                if len(mono) == 0:
                    return
                chunk_16k = resampler.process(mono)
                if len(chunk_16k) == 0:
                    return
                try:
                    q.put_nowait(chunk_16k)
                except queue.Full:
                    pass
            except Exception as e:
                logger.debug("ProcTap callback error (PID %s): %s", pid, e)
        return on_data

    def _inspect_tap_format(self, tap):
        sample_rate = int(getattr(tap, "sample_rate", PROCTAP_SAMPLE_RATE) or PROCTAP_SAMPLE_RATE)
        channels = int(getattr(tap, "channels", PROCTAP_CHANNELS) or PROCTAP_CHANNELS)
        return (sample_rate, max(1, channels), np.float32)

    def attach_pid(self, pid: int) -> bool:
        """Attaches a ProcTap capture stream and stateful resampler to a specific PID."""
        if not psutil.pid_exists(pid):
            logger.warning("PID %s does not exist, skipping", pid)
            return False

        proc_name = "Unknown"
        try:
            proc_name = psutil.Process(pid).name()
        except Exception:
            pass

        try:
            with self.lock:
                if pid in self.pid_queues:
                    return True
                self.pid_queues[pid] = queue.Queue(maxsize=40)
                self.pid_resamplers[pid] = StreamingResampler(PROCTAP_SAMPLE_RATE, TARGET_SAMPLE_RATE)
                self.pid_formats[pid] = (PROCTAP_SAMPLE_RATE, PROCTAP_CHANNELS, np.float32)

            cb = self._make_callback(pid)
            tap = proctap.ProcTap(pid=pid, on_data=cb)
            sr, ch, dt = self._inspect_tap_format(tap)
            if sr != PROCTAP_SAMPLE_RATE or ch != PROCTAP_CHANNELS:
                with self.lock:
                    self.pid_formats[pid] = (sr, ch, dt)
                    self.pid_resamplers[pid] = StreamingResampler(sr, TARGET_SAMPLE_RATE)
            tap.start()
            with self.lock:
                self.taps[pid] = tap
            logger.info("Attached ProcTap to PID %s (%s) @ %dHz %dch", pid, proc_name, sr, ch)
            return True
        except Exception as e:
            logger.warning("Error attaching ProcTap to PID %s (%s): %s", pid, proc_name, e)
            with self.lock:
                self.pid_queues.pop(pid, None)
                self.pid_resamplers.pop(pid, None)
                self.pid_formats.pop(pid, None)
            return False

    def detach_pid(self, pid: int) -> None:
        """Detaches and cleans up the ProcTap stream for the specified PID."""
        tap = None
        with self.lock:
            self.pid_queues.pop(pid, None)
            self.pid_resamplers.pop(pid, None)
            self.pid_formats.pop(pid, None)
            tap = self.taps.pop(pid, None)
        if tap:
            try:
                tap.stop()
                tap.close()
            except Exception:
                pass
            logger.info("Detached ProcTap from PID %s", pid)

    attach = attach_pid
    detach = detach_pid

    def _refresh_pids(self) -> None:
        """
        Detaches exited PIDs and attaches any newly spawned or uncovered audio-session
        subtrees for self.app_name without creating overlapping parent+child taps.
        """
        with self.lock:
            current_pids = list(self.taps.keys())
        for pid in current_pids:
            if not psutil.pid_exists(pid):
                self.detach_pid(pid)

        if not self.app_name:
            return

        active_audio, all_audio = _discover_audio_session_pids(self.app_name)
        ordered_audio = active_audio + [p for p in all_audio if p not in active_audio]

        with self.lock:
            attached_set = set(self.taps.keys())

        if not attached_set:
            candidates = ordered_audio or _discover_pids_for_name(self.app_name)
            roots = _select_independent_roots(candidates, app_name=self.app_name)
            if roots:
                logger.info(
                    "No active tap for %s; discovered PIDs=%s (active audio=%s) -> attaching root(s)=%s",
                    self.app_name, candidates, active_audio, roots,
                )
            for root in roots:
                with self.lock:
                    if _is_covered_by(root, set(self.taps.keys())):
                        continue
                self.attach_pid(root)
            return

        if not ordered_audio:
            return

        uncovered = [p for p in ordered_audio if not _is_covered_by(p, attached_set)]
        if not uncovered:
            return

        uncovered_active = [p for p in uncovered if p in active_audio]
        new_roots = _select_independent_roots(uncovered, app_name=self.app_name)
        logger.info(
            "Uncovered %s audio session(s) detected: %s (active=%s) while attached=%s -> target root(s)=%s",
            self.app_name, uncovered, uncovered_active, sorted(attached_set), new_roots,
        )

        for new_root in new_roots:
            with self.lock:
                attached_set = set(self.taps.keys())
            if _is_covered_by(new_root, attached_set):
                continue

            # If promoting to a shared same-name ancestor covers existing child tap(s),
            # detach those child tap(s) first so parent+child never echo each other.
            covered_existing = [old for old in sorted(attached_set) if old != new_root and _is_covered_by(old, {new_root})]
            if covered_existing:
                for old in covered_existing:
                    self.detach_pid(old)
                if self.attach_pid(new_root):
                    logger.info(
                        "Promoted %s tap(s) %s -> common root PID %s to cover audio session(s) %s",
                        self.app_name, covered_existing, new_root, uncovered,
                    )
                    continue
                # Promotion failed: restore detached taps and attach uncovered leaf PIDs directly.
                for old in covered_existing:
                    self.attach_pid(old)
                for leaf in uncovered:
                    if not _is_covered_by(leaf, {new_root}):
                        continue
                    with self.lock:
                        already_covered = _is_covered_by(leaf, set(self.taps.keys()))
                    if not already_covered and self.attach_pid(leaf):
                        logger.info(
                            "Attached %s uncovered leaf audio session PID %s directly",
                            self.app_name, leaf,
                        )
                continue

            if self.attach_pid(new_root):
                logger.info(
                    "Attached new %s audio-session subtree root PID %s (covering %s)",
                    self.app_name, new_root, uncovered,
                )

    def run(self):
        if not PROCTAP_AVAILABLE:
            msg = f"proc-tap not available: {PROCTAP_ERROR}"
            logger.error(msg)
            if self.status_callback:
                self.status_callback(msg)
            return

        if not self.selected_pids:
            if self.status_callback:
                self.status_callback("No apps selected")
            return

        self.running = True

        for pid in self.selected_pids:
            with self.lock:
                if _is_covered_by(pid, set(self.taps.keys())):
                    continue
            self.attach_pid(pid)

        if not self.taps:
            for pid in self._fallback_pids:
                if pid in self.selected_pids:
                    continue
                with self.lock:
                    if _is_covered_by(pid, set(self.taps.keys())):
                        continue
                if self.attach_pid(pid):
                    break

        with self.lock:
            attached_now = sorted(self.taps.keys())
        if attached_now:
            logger.info(
                "Capture started for %s with independent root tap(s): %s",
                self.app_name or self.selected_pids, attached_now,
            )

        if not self.taps:
            if self.status_callback:
                self.status_callback("Failed to attach to selected app(s)")
            if self.error_callback:
                try:
                    self.error_callback("Failed to attach to selected app(s)")
                except Exception:
                    pass
            self.running = False
            return

        if self.status_callback:
            self.status_callback(f"Listening to {len(self.taps)} app session(s)")

        last_pid_check = time.monotonic()

        try:
            while self.running:
                now = time.monotonic()
                if now - last_pid_check >= PID_WATCH_INTERVAL_SEC:
                    last_pid_check = now
                    try:
                        self._refresh_pids()
                    except Exception as e:
                        logger.debug("PID refresh warning: %s", e)

                available_chunks = []
                with self.lock:
                    queue_items = list(self.pid_queues.items())

                for _pid, q in queue_items:
                    # Drain up to one pending chunk per PID per tick and mix without truncation.
                    try:
                        chunk = q.get_nowait()
                        available_chunks.append(chunk)
                    except queue.Empty:
                        pass

                if not available_chunks:
                    time.sleep(0.005)
                    continue

                mixed_chunk = mix_pcm_streams(available_chunks)
                if len(mixed_chunk) == 0:
                    continue

                rms = float(np.sqrt(np.mean(mixed_chunk ** 2)))
                if rms > 0.0005:
                    if not self._logged_nonzero:
                        self._logged_nonzero = True
                        logger.info("Receiving non-zero app audio (%s, rms=%.4f)", self.app_name or self.selected_pids, rms)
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

                self.segmenter.push_audio(mixed_chunk)

        except Exception as e:
            logger.exception("App audio capture loop error: %s", e)
            if self.error_callback:
                try:
                    self.error_callback(f"App capture error: {e}")
                except Exception:
                    pass
        finally:
            self.running = False
            self._cleanup_taps()
            if self.status_callback:
                self.status_callback("Stopped")

    def _cleanup_taps(self):
        with self.lock:
            taps_to_clean = list(self.taps.values())
            self.taps.clear()
            self.pid_queues.clear()
            self.pid_resamplers.clear()
            self.pid_formats.clear()

        for tap in taps_to_clean:
            try:
                tap.stop()
                tap.close()
            except Exception:
                pass

    def stop(self):
        self.running = False
