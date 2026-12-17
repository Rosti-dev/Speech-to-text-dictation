"""Timeout budgets for long audio uploads (client <-> host).

The 2026-10-20 incident: a three-hour recording was uploaded to the
host.  The host needed 398 s of GPU time for it, but its HTTP request
gave up after a fixed 25 s and answered "still processing" (503).  The
client re-uploaded the 345 MB file, gave up after two attempts and
reported "Transcription failed (see log)" -- while the host kept
working and produced an 89 519-character transcript that nobody was
waiting for any more.
"""

from __future__ import annotations

import io
import threading
import time
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastapi.testclient import TestClient

from src import api_server
from src import asr_budget
from src.asr_queue import AsrJobQueue
from src.config import APIHostConfig
from src.models.api_endpoint import APIEndpointAdapter


def _wav_bytes() -> bytes:
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(np.full(800, 1, dtype=np.int16).tobytes())
    return buffer.getvalue()


@pytest.fixture
def api_env(monkeypatch, tmp_path):
    """A host with a tiny wait budget and a service we can block."""
    queue = AsrJobQueue()
    releases = []
    monkeypatch.setattr(api_server, "_asr_jobs", queue)
    monkeypatch.setattr(api_server, "_asr_dedupe", api_server.AsrDedupeCache())
    monkeypatch.setattr(api_server, "ASR_DEDUPE_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(api_server, "_authorize_request", lambda auth, req: "device:testing")
    defaults = APIHostConfig()
    monkeypatch.setattr(
        api_server.config.api_host, "max_pending_jobs", defaults.max_pending_jobs
    )
    monkeypatch.setattr(
        api_server.config.api_host,
        "max_pending_jobs_per_client",
        defaults.max_pending_jobs_per_client,
    )
    service = MagicMock()
    service.model_name = "parakeet"
    service.is_model_loaded = True
    service.inference_status = {"ready": True, "phase": "ready"}
    service.language = "auto"
    service.transcribe.return_value = "safe test text"
    monkeypatch.setattr(api_server, "_external_service", service)
    monkeypatch.setattr(api_server, "_host_output_history", MagicMock())
    api_server._reset_host_paste_state()
    with TestClient(api_server.app) as client:
        yield client, service, queue, releases
    for release in releases:
        release.set()
    queue._executor.shutdown(wait=True)


# ---------------------------------------------------------------------------
# The budget itself
# ---------------------------------------------------------------------------


def test_short_audio_keeps_the_previous_budget():
    """Dictation and streaming chunks must not wait for minutes."""
    for duration in (0.0, 5.0, 20.0, 60.0, 120.0):
        assert asr_budget.host_wait_seconds(duration) == asr_budget.BASE_WAIT_SECONDS
        # The host's configured base wait is respected, not replaced.
        assert asr_budget.host_wait_seconds(duration, 0.01) == 0.01
        assert asr_budget.client_timeout_seconds(duration, 120.0) == min(
            120.0, max(45.0, duration * 2.0 + 10.0)
        )


def test_long_audio_scales_the_host_wait():
    # Measured on this machine: 10 786 s of audio needed 398 s of GPU.
    duration = 10786.667
    wait = asr_budget.host_wait_seconds(duration)
    assert wait > 398.0
    assert wait <= asr_budget.MAX_WAIT_SECONDS
    # The budget grows relative to the configured base.
    assert asr_budget.host_wait_seconds(duration, 0.01) < wait


def test_client_always_outlasts_the_host():
    for duration in (0.0, 30.0, 300.0, 3600.0, 10786.667, 21600.0):
        assert (
            asr_budget.client_timeout_seconds(duration, 120.0)
            >= asr_budget.host_wait_seconds(duration)
        )


def test_budgets_are_capped():
    assert (
        asr_budget.host_wait_seconds(10 ** 6)
        <= asr_budget.MAX_WAIT_SECONDS
    )
    assert (
        asr_budget.client_timeout_seconds(10 ** 6, 120.0)
        <= asr_budget.MAX_CLIENT_TIMEOUT_SECONDS
    )


# ---------------------------------------------------------------------------
# The client adapter
# ---------------------------------------------------------------------------


def _adapter(timeout: float = 120.0) -> APIEndpointAdapter:
    adapter = APIEndpointAdapter()
    adapter._sample_rate = 16000
    adapter._timeout = timeout
    return adapter


def test_client_timeout_is_unchanged_for_a_streaming_chunk():
    import numpy as np

    adapter = _adapter()
    chunk = np.zeros(20 * 16000, dtype=np.float32)
    assert adapter._asr_timeout(chunk) == 50.0


def test_client_timeout_grows_for_a_long_upload():
    import numpy as np

    adapter = _adapter()
    three_hours = np.zeros(int(10786.667 * 16000), dtype=np.float32)
    timeout = adapter._asr_timeout(three_hours)
    assert timeout > asr_budget.host_wait_seconds(10786.667)
    assert timeout <= asr_budget.MAX_CLIENT_TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# The host
# ---------------------------------------------------------------------------


def test_degradation_sentinel_ignores_proportionally_slow_long_files():
    from src.api_server import _is_degraded_inference

    # 3 h of audio in 398 s is normal, not degradation.
    assert not _is_degraded_inference(398.0, 10786.667)
    # A 2.2 s clip that takes 51.6 s is degradation.
    assert _is_degraded_inference(51.6, 2.176)
    # Quick work is never degradation.
    assert not _is_degraded_inference(0.3, 2.176)


def test_host_waits_longer_for_a_long_recording(api_env, monkeypatch):
    """The wait budget must grow once the job published its length."""
    import src.api_server as api_server

    client, service, queue, releases = api_env
    monkeypatch.setattr(api_server, "host_wait_seconds", lambda *_args: 1.0)

    entered = threading.Event()
    release = threading.Event()
    releases.append(release)

    def transcribe(audio):
        # The job publishes the decoded length before transcribing.
        entry = next(iter(api_server._asr_dedupe._entries.values()))[2]
        entry.audio_seconds = 10786.667
        entered.set()
        assert release.wait(3)
        return "safe test text"

    service.transcribe.side_effect = transcribe

    result = {}

    def run():
        result["response"] = client.post(
            "/asr",
            files={"file": ("probe.wav", _wav_bytes(), "audio/wav")},
            headers={api_server.REQUEST_ID_HEADER: "long-job"},
        )

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(2)
        # The base budget is 0.01 s in this fixture; the request must
        # still be waiting a moment later because the audio is long.
        time.sleep(0.3)
        assert "response" not in result, "the wait budget was not extended"
    finally:
        release.set()
        thread.join(5)

    assert result["response"].status_code == 200


def test_the_job_publishes_its_decoded_length(api_env):
    """The waiter learns the audio length from the job itself."""
    client, service, queue, releases = api_env
    seen: list[float] = []
    api_server._process_asr_request(
        _wav_bytes(),
        "a.wav",
        None,
        None,
        "192.0.2.16",
        "client",
        False,
        audio_duration_callback=seen.append,
    )
    assert seen, "the decoded duration was never published"
    assert seen[0] > 0
