"""Failure handling for the isolated diarization worker client."""

from __future__ import annotations

import queue
import threading
from unittest.mock import MagicMock

import pytest

from src.diarize import DiarizationError, DiarizationWorker


class _FakeProc:
    def __init__(self) -> None:
        self.stdin = MagicMock()
        self.stdout = MagicMock()
        self._poll = None
        self.terminated = False

    def poll(self):
        return self._poll

    def terminate(self) -> None:
        self.terminated = True
        self._poll = 1

    def kill(self) -> None:
        self._poll = 1

    def wait(self, timeout=None):
        return 0


def _worker(proc: _FakeProc) -> DiarizationWorker:
    worker = DiarizationWorker.__new__(DiarizationWorker)
    worker._proc = proc
    worker._stderr_file = None
    worker._responses = queue.Queue()
    worker._lock = threading.Lock()
    worker._next_id = 0
    worker._closed = False
    return worker


def test_request_timeout_closes_the_worker():
    proc = _FakeProc()
    worker = _worker(proc)

    with pytest.raises(DiarizationError):
        worker._request({"cmd": "diarize"}, timeout=0.01)

    assert worker._closed is True
    assert worker._proc is None
    assert proc.terminated is True


def test_non_object_response_closes_the_worker():
    proc = _FakeProc()
    worker = _worker(proc)
    worker._responses.put(123)

    with pytest.raises(DiarizationError):
        worker._request({"cmd": "diarize"}, timeout=1.0)

    assert worker._closed is True
    assert worker._proc is None
    assert proc.terminated is True


def test_is_running_tracks_the_process():
    proc = _FakeProc()
    worker = _worker(proc)
    assert worker.is_running is True

    proc._poll = 1
    assert worker.is_running is False


def test_start_after_close_refuses_to_spawn():
    proc = _FakeProc()
    worker = _worker(proc)
    worker._proc = None
    worker._closed = True

    with pytest.raises(DiarizationError):
        worker.start()

    assert worker._proc is None
