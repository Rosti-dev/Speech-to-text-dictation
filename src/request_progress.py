"""Client-side elapsed time for logical API requests, including retries.

Pure status bookkeeping: no inference, network, Tk calls or timer threads.
"""

import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional


@dataclass(frozen=True)
class RequestProgressSnapshot:
    phase: str
    elapsed_seconds: float
    active_count: int = 0

    @property
    def caption(self) -> str:
        label = {
            "working": "Working…",
            "retrying": "Waiting / retrying…",
            "done": "Done in",
            "unfinished": "No result yet ·",
        }[self.phase]
        return f"{label} {self.elapsed_seconds:.1f} s"


class RequestProgress:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._sequence = 0
        self._active: dict[int, tuple[float, str]] = {}
        self._last_result: Optional[tuple[int, RequestProgressSnapshot]] = None

    def begin(self) -> int:
        with self._lock:
            self._sequence += 1
            token = self._sequence
            self._active[token] = (self._clock(), "working")
            return token

    def set_phase(self, token: int, phase: str) -> None:
        if phase not in ("working", "retrying"):
            raise ValueError("Invalid active request phase")
        with self._lock:
            if token in self._active:
                started, _ = self._active[token]
                self._active[token] = (started, phase)

    def finish(self, token: int, *, success: bool) -> None:
        with self._lock:
            entry = self._active.pop(token, None)
            if entry is None:
                return  # an old/double finish must not clear a newer request
            started, _ = entry
            result = RequestProgressSnapshot(
                "done" if success else "unfinished", max(0.0, self._clock() - started),
            )
            if self._last_result is None or token > self._last_result[0]:
                self._last_result = (token, result)

    def snapshot(self) -> Optional[RequestProgressSnapshot]:
        with self._lock:
            if self._active:
                token = next(reversed(self._active))
                started, phase = self._active[token]
                return RequestProgressSnapshot(
                    phase, max(0.0, self._clock() - started), len(self._active),
                )
            return self._last_result[1] if self._last_result is not None else None
