"""
pipeline_sync.py - Thread-safe synchronization primitives shared by capture threads,
TranscriberWorker, and PravdaWindow.
"""

import time
import threading
from collections import deque


class SentenceIdCounter:
    """Thread-safe monotonic counter for sentence IDs across capture restarts."""

    def __init__(self, start: int = 1):
        self._lock = threading.Lock()
        self._next = max(1, int(start))

    def next(self) -> int:
        with self._lock:
            val = self._next
            self._next += 1
            return val

    def current(self) -> int:
        with self._lock:
            return self._next - 1


class AudioPacketQueue:
    """
    Thread-safe packet buffer that separates ordered finalized commits from a single
    coalesced latest-draft slot. Eliminates lockless queue draining, draft backlog,
    out-of-order re-enqueueing, and blocked shutdown sentinels.
    """

    def __init__(self, max_finals: int = 40):
        self._cond = threading.Condition()
        self._max_finals = max(1, int(max_finals))
        self._finals = deque()      # FIFO of (sentence_id, audio, True)
        self._draft = None          # Latest (sentence_id, audio, False) or None
        self._min_draft_sid = 0     # Drafts with sid <= this are already finalized/flushed
        self._stop = False

    def put_packet(self, sentence_id: int, audio, is_final: bool) -> None:
        with self._cond:
            if is_final:
                if len(self._finals) >= self._max_finals:
                    # Drop the oldest buffered final only under extreme overload so capture never blocks.
                    self._finals.popleft()
                self._finals.append((sentence_id, audio, True))
                if sentence_id > self._min_draft_sid:
                    self._min_draft_sid = sentence_id
                if self._draft is not None and self._draft[0] <= self._min_draft_sid:
                    self._draft = None
            else:
                if sentence_id <= self._min_draft_sid:
                    return
                if self._draft is None or sentence_id >= self._draft[0]:
                    self._draft = (sentence_id, audio, False)
            self._cond.notify()

    def put(self, item, timeout=None) -> None:
        """Compatibility wrapper for (sid, audio, is_final) tuples or None sentinel."""
        if item is None:
            self.request_stop()
            return
        if isinstance(item, tuple) and len(item) == 3:
            sid, audio, is_final = item
            self.put_packet(sid, audio, bool(is_final))
        else:
            self.put_packet(0, item, True)

    def mark_finalized(self, sentence_id: int) -> None:
        with self._cond:
            if sentence_id > self._min_draft_sid:
                self._min_draft_sid = sentence_id
            if self._draft is not None and self._draft[0] <= self._min_draft_sid:
                self._draft = None

    def request_stop(self) -> None:
        """Signals consumers to exit cleanly after draining no further packets."""
        with self._cond:
            self._stop = True
            self._cond.notify_all()

    def reset_stop(self) -> None:
        """Clears the stop flag before launching a fresh worker thread."""
        with self._cond:
            self._stop = False

    def flush(self) -> int:
        """Atomically discards all queued drafts and finals; returns count dropped."""
        with self._cond:
            dropped = len(self._finals) + (1 if self._draft is not None else 0)
            self._finals.clear()
            self._draft = None
            return dropped

    def get(self, timeout: float = None):
        """
        Returns the next (sentence_id, audio, is_final) packet, or None if stop was requested.
        Always prioritizes oldest finalized commits in strict FIFO order ahead of drafts.
        Raises TimeoutError when timeout expires with no item available (caller may treat like queue.Empty).
        """
        end = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._cond:
            while True:
                if self._stop:
                    return None
                if self._finals:
                    return self._finals.popleft()
                if self._draft is not None:
                    item = self._draft
                    self._draft = None
                    if item[0] > self._min_draft_sid:
                        return item
                if end is not None:
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("AudioPacketQueue.get timed out")
                    self._cond.wait(timeout=remaining)
                else:
                    self._cond.wait()

    def qsize(self) -> int:
        with self._cond:
            return len(self._finals) + (1 if self._draft is not None else 0)

    def empty(self) -> bool:
        return self.qsize() == 0

    def task_done(self) -> None:
        # No-op compatibility hook for callers expecting queue.Queue interface.
        pass
