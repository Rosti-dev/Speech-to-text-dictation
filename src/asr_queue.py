"""Bounded, FIFO API work independent of HTTP connections and worker pools."""

import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable


class AsrQueueFull(RuntimeError):
    """The host cannot accept another unique job without growing its backlog."""


class AsrQueueStopped(RuntimeError):
    """Admission is paused or the process is shutting down."""


class AsrJobQueue:
    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr-job")
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}
        self._accepting = True
        self._closed = False

    def submit(
        self, client: str, work: Callable, *, max_jobs: int = 64,
        max_jobs_per_client: int = 32,
        on_cancel: Callable[[], None] | None = None,
    ) -> Future:
        """Reserve before decoding; HTTP retries never submit a second job.

        The queue owns accepted work until completion, even if its HTTP caller
        disconnects. Its future must not be cancelled by an HTTP timeout.
        """
        with self._lock:
            if not self._accepting or self._closed:
                raise AsrQueueStopped("Host is stopping; retain the recording and retry later")
            client_jobs = sum(job["client"] == client for job in self._jobs.values())
            if len(self._jobs) >= max(1, max_jobs) or client_jobs >= max(1, max_jobs_per_client):
                raise AsrQueueFull("Host ASR queue is full; retry the same recording later")
            token = uuid.uuid4().hex
            self._jobs[token] = {
                "client": client, "created": time.monotonic(), "running": False,
            }
        # Submit OUTSIDE the admission lock.  ThreadPoolExecutor.shutdown()
        # holds its own _shutdown_lock while cancelling futures, and those
        # futures' done-callbacks take self._lock -- holding self._lock
        # across executor.submit() is the other half of that lock-order
        # inversion and can hang both shutdown and /asr forever.
        try:
            future = self._executor.submit(self._run, token, work)
        except BaseException:
            with self._lock:
                self._jobs.pop(token, None)
            raise
        # NOT-YET-RUN work releases uploads and its dedupe owner on cancellation.
        # Cleanup must never run while holding the admission lock.
        def cancelled(done):
            if done.cancelled():
                with self._lock:
                    self._jobs.pop(token, None)
                if on_cancel is not None:
                    on_cancel()

        future.add_done_callback(cancelled)
        return future

    def pause(self) -> None:
        """Stop admission; accepted jobs continue on their original service."""
        with self._lock:
            self._accepting = False

    def resume(self) -> None:
        with self._lock:
            if self._closed:
                raise AsrQueueStopped("ASR queue is closed for process shutdown")
            self._accepting = True

    def _run(self, token: str, work: Callable):
        try:
            with self._lock:
                self._jobs[token]["running"] = True
            return work()
        finally:
            with self._lock:
                self._jobs.pop(token, None)

    def snapshot(self) -> dict:
        with self._lock:
            jobs = list(self._jobs.values())
            return {
                "accepting": self._accepting and not self._closed,
                "active": len(jobs),
                "running": sum(job["running"] for job in jobs),
                "queued": sum(not job["running"] for job in jobs),
                "oldest_age_seconds": round(
                    max((time.monotonic() - job["created"] for job in jobs), default=0.0), 3
                ),
            }

    def shutdown(self, *, cancel_pending: bool = False) -> None:
        with self._lock:
            self._accepting = False
            self._closed = True
        # Full process shutdown may reject waiting jobs with a retryable result;
        # clients retain their recordings. NEVER cancel/unload a running native
        # call. An HTTP timeout is not process shutdown.
        self._executor.shutdown(wait=False, cancel_futures=cancel_pending)
