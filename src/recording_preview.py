"""Throttled display-only batch preview using the already selected model."""

import logging
import threading

import numpy as np

from src.text_filters import join_transcript_chunks

logger = logging.getLogger(__name__)


class RecordingPreview:
    INTERVAL_SECONDS = 3.0
    MAX_CHUNK_SECONDS = 8.0
    MIN_CHUNK_SECONDS = 1.5

    def __init__(self, audio, service, enabled, filter_text, publish):
        self.audio = audio
        self.service = service
        self.enabled = enabled
        self.filter_text = filter_text
        self.publish = publish
        self._lock = threading.Lock()
        self._generation = 0
        self._active = False
        self._cursor = 0
        self._parts = []
        self._closed = threading.Event()
        self._thread = None

    def start(self):
        with self._lock:
            self._generation += 1
            self._active = True
            self._cursor = 0
            self._parts = []
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="RecordingPreview", daemon=True)
                self._thread.start()

    def stop(self):
        with self._lock:
            self._generation += 1
            self._active = False

    def close(self):
        self.stop()
        self._closed.set()  # no native cancellation/unload, no blocking join

    def is_current(self, generation):
        with self._lock:
            return self._active and self._generation == generation and not self._closed.is_set()

    def tick(self):
        """One synchronous bounded attempt; also testable without a thread."""
        with self._lock:
            generation, cursor = self._generation, self._cursor
            if not self._active or self._closed.is_set():
                return
        if not self.enabled():
            return
        rate = self.audio.sample_rate
        audio = self.audio.snapshot_range(cursor, int(rate * self.MAX_CHUNK_SECONDS))
        if len(audio) < int(rate * self.MIN_CHUNK_SECONDS):
            return
        # Avoid inference on clearly silent audio. No separate VAD/model load.
        if float(np.sqrt(np.mean(audio ** 2))) < 0.003:
            text = ""
        else:
            try:
                text = self.service.try_transcribe_preview(audio)
            except Exception as exc:
                if not (getattr(exc, "status_code", None) in (429, 503)
                        or isinstance(exc, (TimeoutError, ConnectionError, OSError))):
                    # A native/model error should not cause repeated optional
                    # inference against that context for the rest of dictation.
                    self.stop()
                raise
            if text is None:  # busy/not-ready: no cursor advance or retry job
                return
            text = self.filter_text(str(text).strip())
        with self._lock:
            if not self._active or generation != self._generation or self._closed.is_set():
                return
            self._cursor = cursor + len(audio)
            if text:
                self._parts.append(text)
            combined = join_transcript_chunks(self._parts)
        self.publish(combined, lambda: self.is_current(generation))

    def _run(self):
        while not self._closed.wait(self.INTERVAL_SECONDS):
            try:
                self.tick()
            except Exception:
                # Preview is optional; never retry in a tight loop, save it as
                # dictation, change readiness or interrupt the actual recording.
                logger.debug("Recording preview skipped", exc_info=True)
