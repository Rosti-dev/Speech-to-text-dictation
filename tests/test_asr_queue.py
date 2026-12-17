"""Bounded accepted work, generation ownership and HTTP-independent lifetime."""
import asyncio
import io
import threading
import wave
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import UploadFile
from starlette.requests import Request

from src import api_server
from src.asr_queue import AsrJobQueue, AsrQueueFull
from src.config import APIHostConfig


def wav_bytes(value=1):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(np.full(800, value, dtype=np.int16).tobytes())
    return buffer.getvalue()


def test_queue_is_fifo_bounded_and_shared_between_clients():
    queue = AsrJobQueue()
    release = threading.Event()
    entered = threading.Event()
    order = []

    def first():
        entered.set()
        assert release.wait(3)
        order.append("first")

    try:
        a = queue.submit("a", first, max_jobs=3, max_jobs_per_client=1)
        assert entered.wait(2)
        with pytest.raises(AsrQueueFull):
            queue.submit("a", lambda: None, max_jobs=3, max_jobs_per_client=1)
        b = queue.submit("b", lambda: order.append("second"), max_jobs=3)
        c = queue.submit("c", lambda: order.append("third"), max_jobs=3)
        with pytest.raises(AsrQueueFull):
            queue.submit("d", lambda: None, max_jobs=3)
        assert queue.snapshot()["queued"] == 2
        release.set()
        for future in (a, b, c):
            future.result(timeout=3)
        assert order == ["first", "second", "third"]
        assert queue.snapshot()["active"] == 0
    finally:
        release.set()
        queue.shutdown()


def test_failed_work_releases_admission_slot():
    queue = AsrJobQueue()
    try:
        def fail():
            raise ValueError("synthetic failure")

        with pytest.raises(ValueError):
            queue.submit("a", fail, max_jobs=1).result(timeout=2)
        assert queue.submit("a", lambda: "ok", max_jobs=1).result(timeout=2) == "ok"
    finally:
        queue.shutdown()


def test_larger_default_backlog_still_runs_only_one_job_at_a_time():
    defaults = APIHostConfig()
    assert defaults.max_pending_jobs == 64
    assert defaults.max_pending_jobs_per_client == 32
    queue = AsrJobQueue()
    release = threading.Event()
    entered = threading.Event()
    order = []

    def first():
        entered.set()
        assert release.wait(5)
        order.append(0)

    try:
        futures = [queue.submit("a", first)]
        assert entered.wait(2)
        for index in range(1, 32):
            futures.append(queue.submit("a", lambda i=index: order.append(i)))
        with pytest.raises(AsrQueueFull):
            queue.submit("a", lambda: None)  # one client cannot fill all 64 slots
        for index in range(32, 64):
            futures.append(queue.submit("b", lambda i=index: order.append(i)))
        assert queue.snapshot()["active"] == 64
        assert queue.snapshot()["running"] == 1
        assert queue.snapshot()["queued"] == 63
        assert order == []  # nothing else has started ahead of the blocked job
        with pytest.raises(AsrQueueFull):
            queue.submit("c", lambda: None)
        release.set()
        for future in futures:
            future.result(timeout=3)
        assert order == list(range(64))
        assert queue.snapshot()["active"] == 0
    finally:
        release.set()
        queue._executor.shutdown(wait=True)


def test_active_cache_ttl_and_completion_ttl_are_separate(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(api_server.time, "monotonic", lambda: clock[0])
    cache = api_server.AsrDedupeCache()
    owner, _ = cache.claim("job", 180)
    clock[0] += 650
    retry, first = cache.claim("job", 180)
    assert not first and retry is owner
    cache.finish("job", owner, {"text": "ok"})
    clock[0] += 179
    assert cache.claim("job", 180)[1] is False
    clock[0] += 2
    assert cache.claim("job", 180)[1] is True


def test_old_finish_and_fail_cannot_touch_new_generation():
    cache = api_server.AsrDedupeCache()
    old, _ = cache.claim("job", 600)
    cache.clear()
    new, _ = cache.claim("job", 600)
    cache.finish("job", old, {"text": "old"})
    cache.fail("job", old)
    assert cache.owns("job", new) and not new.event.is_set()
    cache.finish("job", new, {"text": "new"})
    assert cache.completed("job", new) == {"text": "new"}
    assert cache.completed("job", old) is None


@pytest.fixture
def api_env(monkeypatch, tmp_path):
    queue = AsrJobQueue()
    releases = []
    monkeypatch.setattr(api_server, "_asr_jobs", queue)
    monkeypatch.setattr(api_server, "_asr_dedupe", api_server.AsrDedupeCache())
    monkeypatch.setattr(api_server, "ASR_DEDUPE_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(api_server, "_authorize_request", lambda auth, req: "device:testing")
    # These tests exercise admission/queueing, not per-device permissions.
    monkeypatch.setattr(
        api_server, "_principal_allows_remote_output", lambda principal: True
    )
    defaults = APIHostConfig()
    monkeypatch.setattr(api_server.config.api_host, "max_pending_jobs", defaults.max_pending_jobs)
    monkeypatch.setattr(api_server.config.api_host, "max_pending_jobs_per_client", defaults.max_pending_jobs_per_client)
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


def post(client, rid, *, endpoint="/asr", output="client"):
    return client.post(
        endpoint, files={"file": ("probe.wav", wav_bytes(), "audio/wav")},
        headers={api_server.REQUEST_ID_HEADER: rid, api_server.OUTPUT_DESTINATION_HEADER: output},
    )


def block_service(service, releases):
    entered = threading.Event()
    release = threading.Event()
    releases.append(release)

    def transcribe(audio):
        entered.set()
        assert release.wait(3)
        return "safe test text"

    service.transcribe.side_effect = transcribe
    return entered, release


def test_pending_retry_never_creates_second_job_or_paste(api_env):
    client, service, queue, releases = api_env
    entered, release = block_service(service, releases)
    first = post(client, "same-job", output="host")
    assert entered.wait(2) and first.status_code == 503
    assert first.json()["detail"]["code"] == "asr_pending"
    retry = post(client, "same-job", output="host")
    assert retry.status_code == 503 and queue.snapshot()["active"] == 1
    assert service.transcribe.call_count == 1
    assert client.get("/health").status_code == 200
    owner = next(iter(api_server._asr_dedupe._entries.values()))[2]
    release.set()
    assert owner.event.wait(2)
    done = post(client, "same-job", output="host")
    assert done.status_code == 200 and done.json()["duplicate"]
    assert service.transcribe.call_count == 1
    api_server.paste_text.assert_called_once()


def test_openai_cannot_bypass_shared_queue_limit(api_env, monkeypatch):
    client, service, queue, releases = api_env
    _, release = block_service(service, releases)
    monkeypatch.setattr(api_server.config.api_host, "max_pending_jobs", 1)
    assert post(client, "running").status_code == 503
    rejected = post(client, "different", endpoint="/v1/audio/transcriptions")
    assert rejected.status_code == 503
    assert rejected.json()["detail"]["code"] == "queue_full"
    assert service.transcribe.call_count == 1
    release.set()


def test_readiness_and_warmup_do_not_trigger_inference(api_env):
    client, service, _, _ = api_env
    service.is_model_loaded = False
    service.inference_status = {"ready": False, "phase": "warmup"}
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["model_ready"] is False
    assert client.get("/ready").status_code == 503
    assert post(client, "not-ready").json()["detail"]["code"] == "model_not_ready"
    service.transcribe.assert_not_called()
    service.is_model_loaded = True
    service.inference_status = {"ready": True, "phase": "ready"}
    assert client.get("/ready").status_code == 200


def test_stalled_host_rejects_new_work_but_returns_completed_retry(api_env, monkeypatch):
    client, service, _, _ = api_env
    monkeypatch.setattr(api_server, "ASR_DEDUPE_WAIT_SECONDS", 1.0)
    assert post(client, "finished").status_code == 200
    service.inference_status = {"ready": False, "degraded": True}
    assert post(client, "finished").status_code == 200
    assert post(client, "new").status_code == 503
    assert service.transcribe.call_count == 1


def test_http_cancellation_keeps_upload_owned_by_job(api_env, monkeypatch, tmp_path):
    _, _, queue, releases = api_env
    path = tmp_path / "spilled.wav"
    path.write_bytes(b"owned bytes")
    release = threading.Event()
    entered = threading.Event()
    releases.append(release)

    async def upload(file):
        return None, path

    def pipeline(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        assert kwargs["audio_path"].read_bytes() == b"owned bytes"
        return {"text": "ok", "language": "auto", "duration": 1.0}

    monkeypatch.setattr(api_server, "_read_upload_capped", upload)
    monkeypatch.setattr(api_server, "_process_asr_request", pipeline)
    monkeypatch.setattr(api_server, "ASR_DEDUPE_WAIT_SECONDS", 1.0)

    async def run():
        request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})
        task = asyncio.create_task(api_server._queued_asr_request(
            request, UploadFile(io.BytesIO(), filename="probe.wav"),
            None, None, None, None, "cancelled-http", None,
        ))
        while not entered.is_set():
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert path.exists() and queue.snapshot()["active"] == 1

    asyncio.run(run())
    entry = next(iter(api_server._asr_dedupe._entries.values()))[2]
    release.set()
    assert entry.event.wait(2)
    queue._executor.shutdown(wait=True)
    assert entry.payload["text"] == "ok" and not path.exists()


def test_spilled_queued_upload_survives_http_wait_timeout(api_env, monkeypatch, tmp_path):
    client, service, queue, releases = api_env
    entered, release = block_service(service, releases)
    paths = []

    async def upload(file):
        path = tmp_path / f"upload_{len(paths)}.wav"
        path.write_bytes(wav_bytes())
        paths.append(path)
        return None, path

    monkeypatch.setattr(api_server, "_read_upload_capped", upload)
    assert post(client, "first").status_code == 503
    assert entered.wait(2)
    assert post(client, "queued").status_code == 503
    queued_path = paths[-1]
    assert queued_path.exists() and queue.snapshot()["queued"] == 1
    assert post(client, "queued").status_code == 503
    assert not paths[-1].exists()  # duplicate's own spill was discarded
    release.set()
    queue._executor.shutdown(wait=True)
    assert not queued_path.exists()
    assert all(e.payload is not None for _, _, e in api_server._asr_dedupe._entries.values())
    assert service.transcribe.call_count == 2


def test_queued_job_keeps_original_service_and_host_language_after_detach(api_env, monkeypatch):
    client, service, queue, releases = api_env
    _, release = block_service(service, releases)
    assert post(client, "running").status_code == 503
    response = client.post(
        "/asr", files={"file": ("a.wav", wav_bytes(), "audio/wav")},
        headers={api_server.REQUEST_ID_HEADER: "queued"}, data={"language": "de"},
    )
    assert response.status_code == 503 and queue.snapshot()["queued"] == 1
    constructor = MagicMock(side_effect=AssertionError("must not construct a second model"))
    monkeypatch.setattr(api_server, "TranscriptionService", constructor)
    api_server.set_external_service(None, allow_standalone=False)
    release.set()
    queue._executor.shutdown(wait=True)
    assert service.transcribe.call_count == 2
    service.switch_model.assert_not_called()
    constructor.assert_not_called()
    assert all(e.payload["language"] == "auto" for _, _, e in api_server._asr_dedupe._entries.values())


def test_full_shutdown_cancels_only_queued_job_and_cleans_its_spill(api_env, monkeypatch, tmp_path):
    client, service, queue, releases = api_env
    _, release = block_service(service, releases)
    paths = []

    async def upload(file):
        path = tmp_path / f"upload_{len(paths)}.wav"
        path.write_bytes(wav_bytes())
        paths.append(path)
        return None, path

    monkeypatch.setattr(api_server, "_read_upload_capped", upload)
    assert post(client, "running").status_code == 503
    assert post(client, "waiting").status_code == 503
    owner = list(api_server._asr_dedupe._entries.values())[-1][2]
    api_server.shutdown_asr_jobs()
    assert owner.event.is_set() and owner.payload is None
    assert owner.error.status_code == 503 and owner.error.detail["code"] == "host_stopping"
    assert not paths[-1].exists() and paths[0].exists()
    assert queue.snapshot()["running"] == 1 and queue.snapshot()["queued"] == 0
    release.set()
    queue._executor.shutdown(wait=True)
    assert not paths[0].exists() and service.transcribe.call_count == 1


def test_native_result_returning_after_quit_does_not_paste(api_env):
    client, service, queue, releases = api_env
    _, release = block_service(service, releases)
    assert post(client, "in-flight", output="host").status_code == 503
    service.is_stopping = True
    release.set()
    queue._executor.shutdown(wait=True)
    api_server.paste_text.assert_not_called()


def test_paused_admission_is_not_ready_and_rejects_before_reading_upload(api_env, monkeypatch):
    client, _, queue, _ = api_env
    read = MagicMock(side_effect=AssertionError("must reject before reading"))
    monkeypatch.setattr(api_server, "_read_upload_capped", read)
    queue.pause()
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 503
    assert post(client, "paused").json()["detail"]["code"] == "host_stopping"
    read.assert_not_called()
