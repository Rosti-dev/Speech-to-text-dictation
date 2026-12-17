"""Remote /asr job status, queued-only cancel, health caps and continuity keys."""

from __future__ import annotations

import asyncio
import io
import threading
import time
import wave
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import UploadFile
from starlette.requests import Request

from src import api_server
from src.asr_queue import AsrJobQueue
from src.config import APIHostConfig
from src.output.history import HistoryManager


def wav_bytes(value=1):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(np.full(800, value, dtype=np.int16).tobytes())
    return buffer.getvalue()


def auth(token="tok-a"):
    return {"Authorization": f"Bearer {token}"}


def post_asr(client, rid, *, token="tok-a", output="client", endpoint="/asr"):
    return client.post(
        endpoint,
        files={"file": ("probe.wav", wav_bytes(), "audio/wav")},
        headers={
            **auth(token),
            api_server.REQUEST_ID_HEADER: rid,
            api_server.OUTPUT_DESTINATION_HEADER: output,
        },
    )


def block_service(service, releases, text="safe test text"):
    entered = threading.Event()
    release = threading.Event()
    releases.append(release)

    def transcribe(audio):
        entered.set()
        assert release.wait(5)
        return text

    service.transcribe.side_effect = transcribe
    return entered, release


def wait_until(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def api_env(monkeypatch, tmp_path):
    queue = AsrJobQueue()
    releases = []
    monkeypatch.setattr(api_server, "_asr_jobs", queue)
    monkeypatch.setattr(api_server, "_asr_dedupe", api_server.AsrDedupeCache())
    monkeypatch.setattr(api_server, "_text_dedupe", api_server.AsrDedupeCache())
    monkeypatch.setattr(api_server, "ASR_DEDUPE_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(api_server, "_api_key", "tok-admin")
    tokens = {
        "tok-a": "device:phone-a",
        "tok-b": "device:phone-b",
        "tok-admin": "admin:192.0.2.99",
    }

    def fake_auth(authorization, request):
        bearer = api_server._extract_bearer(authorization)
        if bearer in tokens:
            return tokens[bearer]
        raise api_server.HTTPException(status_code=401, detail="auth required")

    monkeypatch.setattr(api_server, "_authorize_request", fake_auth)
    monkeypatch.setattr(
        api_server, "_principal_allows_remote_output", lambda principal: True
    )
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
    service.available_models = ["parakeet"]
    service.is_stopping = False
    service.transcribe.return_value = "safe test text"
    monkeypatch.setattr(api_server, "_external_service", service)
    monkeypatch.setattr(api_server, "_host_output_history", MagicMock())
    api_server._reset_asr_dedupe()
    api_server._reset_host_paste_state()
    with TestClient(api_server.app, client=("192.0.2.50", 50000)) as client:
        yield SimpleNamespace(
            client=client, service=service, queue=queue, releases=releases
        )
    for release in releases:
        release.set()
    queue._executor.shutdown(wait=True)
    api_server._reset_asr_dedupe()
    api_server._reset_host_paste_state()


# ---------------------------------------------------------------------------
# /health capabilities
# ---------------------------------------------------------------------------


def test_health_and_ready_advertise_effective_audio_caps(api_env, monkeypatch):
    env = api_env
    monkeypatch.setattr(api_server.config.api_host, "max_upload_mb", 0)
    monkeypatch.setattr(api_server.config.api_host, "max_audio_minutes", 0)
    health = env.client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["max_upload_bytes"] == api_server.MAX_UPLOAD_BYTES
    assert body["max_audio_seconds"] == api_server.MAX_AUDIO_SECONDS
    ready = env.client.get("/ready")
    assert ready.json()["max_upload_bytes"] == api_server.MAX_UPLOAD_BYTES
    assert ready.json()["max_audio_seconds"] == api_server.MAX_AUDIO_SECONDS

    monkeypatch.setattr(api_server.config.api_host, "max_upload_mb", 3)
    monkeypatch.setattr(api_server.config.api_host, "max_audio_minutes", 2)
    body = env.client.get("/health").json()
    assert body["max_upload_bytes"] == 3 * 1024 * 1024
    assert body["max_audio_seconds"] == 120
    ready = env.client.get("/ready").json()
    assert ready["max_upload_bytes"] == 3 * 1024 * 1024
    assert ready["max_audio_seconds"] == 120


# ---------------------------------------------------------------------------
# Principal-keyed paste/history continuity
# ---------------------------------------------------------------------------


def test_continuity_key_principal_rules():
    assert api_server._continuity_key("device:abc", "10.0.0.1") == "device:abc"
    assert api_server._continuity_key("device:abc", "10.0.0.99") == "device:abc"
    assert api_server._continuity_key("admin:10.0.0.1", "10.0.0.1") == "admin"
    assert api_server._continuity_key("admin:10.0.0.2", "10.0.0.2") == "admin"
    assert api_server._continuity_key("loopback", "127.0.0.1") == "loopback"
    assert api_server._continuity_key(None, "10.0.0.5") == "10.0.0.5"
    assert api_server._continuity_key(None, None) == "unknown"


def test_same_paired_device_from_two_ips_joins_paste_and_history(api_env, tmp_path):
    env = api_env
    env.service.transcribe.side_effect = ["hello", "world"]
    mgr = HistoryManager(max_entries=50, persist_path=tmp_path / "history.json")
    api_server.set_history_manager(mgr)
    try:
        with TestClient(
            api_server.app, client=("192.0.2.10", 40000)
        ) as first_client:
            assert post_asr(
                first_client, "chunk-1", output="host"
            ).status_code == 200
        with TestClient(
            api_server.app, client=("192.0.2.11", 40000)
        ) as second_client:
            assert post_asr(
                second_client, "chunk-2", output="host"
            ).status_code == 200
        pasted = [call.args[0] for call in api_server.paste_text.call_args_list]
        assert pasted == ["hello", " world"]
        assert [entry.text for entry in mgr.get_recent(10)] == ["hello world"]
    finally:
        api_server.set_history_manager(None)


def test_different_devices_do_not_share_continuity(api_env, tmp_path):
    env = api_env
    env.service.transcribe.side_effect = ["hello", "world"]
    mgr = HistoryManager(max_entries=50, persist_path=tmp_path / "history.json")
    api_server.set_history_manager(mgr)
    try:
        assert post_asr(env.client, "a-1", token="tok-a", output="host").status_code == 200
        assert post_asr(env.client, "b-1", token="tok-b", output="host").status_code == 200
        pasted = [call.args[0] for call in api_server.paste_text.call_args_list]
        assert pasted == ["hello", "world"]
        assert [entry.text for entry in mgr.get_recent(10)] == ["hello", "world"]
    finally:
        api_server.set_history_manager(None)


def test_admin_principal_normalizes_across_ips_for_client_text(api_env):
    env = api_env
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(
            api_server,
            "_authorize_request",
            lambda authorization, request: f"admin:{request.client.host}",
        )
        with TestClient(
            api_server.app, client=("192.0.2.20", 40000)
        ) as first_client:
            first = first_client.post(
                "/client/text",
                data={"text": "hello", "model": "local"},
                headers={
                    **auth("tok-admin"),
                    api_server.REQUEST_ID_HEADER: "text-1",
                },
            )
        with TestClient(
            api_server.app, client=("192.0.2.21", 40000)
        ) as second_client:
            second = second_client.post(
                "/client/text",
                data={"text": "world", "model": "local"},
                headers={
                    **auth("tok-admin"),
                    api_server.REQUEST_ID_HEADER: "text-2",
                },
            )
        assert first.status_code == second.status_code == 200
        pasted = [call.args[0] for call in api_server.paste_text.call_args_list]
        assert pasted == ["hello", " world"]
    finally:
        monkeypatch.undo()


def test_admin_and_unknown_principals_use_continuity_key_in_jobs(api_env):
    env = api_env
    assert api_server._continuity_key("admin:192.0.2.1", "192.0.2.1") == "admin"
    assert api_server._continuity_key("admin:192.0.2.2", "192.0.2.2") == "admin"
    assert post_asr(env.client, "admin-job", token="tok-admin").status_code == 200
    entry = api_server._asr_dedupe.find_matching("admin-job")[0]
    assert entry.principal == "admin:192.0.2.99"


# ---------------------------------------------------------------------------
# Dedupe lookup and tombstone retention
# ---------------------------------------------------------------------------


def test_dedupe_find_matching_scopes_request_id_variant_and_principal():
    cache = api_server.AsrDedupeCache()
    entry, _ = cache.claim("k-a", 600)
    entry.principal = "device:a"
    entry.request_id = "rid-1"
    entry.variant = "asr"

    other, _ = cache.claim("k-b", 600)
    other.principal = "device:b"
    other.request_id = "rid-1"
    other.variant = "asr"

    openai, _ = cache.claim("k-c", 600)
    openai.principal = "device:a"
    openai.request_id = "rid-1"
    openai.variant = "openai"

    text, _ = cache.claim("k-d", 600)
    text.principal = "device:a"
    text.request_id = "rid-1"
    text.variant = "text"

    assert cache.find_matching("rid-1", principal="device:a") == [entry, openai]
    assert cache.find_matching("rid-1", variants=("asr",), principal="device:a") == [entry]
    assert cache.find_matching("rid-1", principal="device:b") == [other]
    assert cache.find_matching("rid-1", principal=None) == [entry, other, openai]
    assert cache.find_matching("rid-2", principal=None) == []
    assert cache.find_matching("", principal=None) == []

    content, _ = cache.claim("k-e", 600)
    content.principal = "device:a"
    content.variant = "asr"  # request_id stays None (content hash)
    assert content not in cache.find_matching("rid-1", principal=None)


def test_tombstones_are_scoped_bounded_and_expire(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(api_server.time, "monotonic", lambda: clock[0])
    cache = api_server.AsrDedupeCache(
        tombstone_ttl_seconds=10.0, tombstone_max_entries=2
    )
    cache.record_tombstone(
        "device:a",
        "rid-1",
        "asr",
        {"status": "cancelled", "error": {"code": "job_cancelled", "message": "x"}},
    )
    cache.record_tombstone(
        "device:b", "rid-1", "asr", {"status": "failed", "error": {"code": "e"}}
    )
    assert cache.find_tombstone("rid-1", principal="device:a")["status"] == "cancelled"
    assert cache.find_tombstone("rid-1", principal="device:b")["status"] == "failed"
    assert len(cache.find_tombstones("rid-1", principal=None)) == 2
    assert cache.find_tombstone("rid-1", principal="device:c") is None

    cache.record_tombstone(
        "device:a", "rid-2", "asr", {"status": "failed", "error": {"code": "e"}}
    )
    assert len(cache._tombstones) == 2
    # Oldest tombstone (device:a / rid-1) was evicted; the newer one stays.
    assert cache.find_tombstone("rid-1", principal="device:a") is None
    assert cache.find_tombstone("rid-1", principal="device:b") is not None
    assert cache.find_tombstone("rid-2", principal="device:a") is not None

    clock[0] += 11.0
    assert cache.find_tombstones("rid-2", principal=None) == []
    assert cache._tombstones == {}
    cache.clear()
    clock[0] -= 100.0
    cache.record_tombstone("device:a", "rid-3", "asr", {"status": "failed"})
    assert cache.find_tombstone("rid-3") is not None
    cache.clear()
    assert cache.find_tombstone("rid-3") is None


# ---------------------------------------------------------------------------
# Job status endpoint
# ---------------------------------------------------------------------------


def test_status_queued_running_done_and_cancel(api_env):
    env = api_env
    entered, release = block_service(env.service, env.releases, text="first text")
    assert post_asr(env.client, "run-1", output="host").status_code == 503
    assert entered.wait(2)

    running = env.client.get("/asr/jobs/run-1", headers=auth())
    assert running.status_code == 200
    assert running.json() == {
        "request_id": "run-1",
        "status": "running",
        "cancellable": False,
    }

    assert post_asr(env.client, "queue-1", output="host").status_code == 503
    assert env.queue.snapshot()["queued"] == 1
    queued = env.client.get("/asr/jobs/queue-1", headers=auth())
    assert queued.json() == {
        "request_id": "queue-1",
        "status": "queued",
        "cancellable": True,
    }

    cancel = env.client.post("/asr/jobs/queue-1/cancel", headers=auth())
    assert cancel.status_code == 200
    assert cancel.json() == {
        "request_id": "queue-1",
        "status": "cancelled",
        "cancellable": False,
    }
    cancelled = env.client.get("/asr/jobs/queue-1", headers=auth()).json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["cancellable"] is False
    assert cancelled["error"]["code"] == "job_cancelled"

    release.set()
    entry = api_server._asr_dedupe.find_matching("run-1")[0]
    assert entry.event.wait(2)
    done = env.client.get("/asr/jobs/run-1", headers=auth()).json()
    assert done["status"] == "done"
    assert done["cancellable"] is False
    assert done["payload"]["text"] == "first text"


def test_status_failed_records_tombstone(api_env):
    env = api_env
    env.service.transcribe.side_effect = RuntimeError("boom")
    assert post_asr(env.client, "fail-1").status_code == 500
    failed = env.client.get("/asr/jobs/fail-1", headers=auth())
    assert failed.status_code == 200
    body = failed.json()
    assert body["status"] == "failed"
    assert body["cancellable"] is False
    assert body["error"]["code"] == "job_failed"
    assert body["error"]["message"]


def test_status_scoped_to_owner_with_admin_bypass(api_env):
    env = api_env
    assert post_asr(env.client, "owned-1", token="tok-a").status_code == 200
    own = env.client.get("/asr/jobs/owned-1", headers=auth("tok-a"))
    assert own.status_code == 200 and own.json()["status"] == "done"
    assert own.json()["payload"]["text"] == "safe test text"

    assert env.client.get("/asr/jobs/owned-1", headers=auth("tok-b")).status_code == 404
    assert env.client.get("/asr/jobs/unknown", headers=auth("tok-a")).status_code == 404
    assert env.client.post("/asr/jobs/unknown/cancel", headers=auth("tok-a")).status_code == 404
    assert env.client.get("/asr/jobs/" + "x" * 129, headers=auth("tok-a")).status_code == 400
    assert env.client.post("/asr/jobs/" + "x" * 129 + "/cancel", headers=auth("tok-a")).status_code == 400

    admin = env.client.get("/asr/jobs/owned-1", headers=auth("tok-admin"))
    assert admin.status_code == 200 and admin.json()["status"] == "done"

    entered, release = block_service(env.service, env.releases)
    assert post_asr(env.client, "blocker-2", token="tok-a").status_code == 503
    assert entered.wait(2)
    assert post_asr(env.client, "admin-target", token="tok-a").status_code == 503
    assert env.client.post("/asr/jobs/admin-target/cancel", headers=auth("tok-b")).status_code == 404
    admin_cancel = env.client.post(
        "/asr/jobs/admin-target/cancel", headers=auth("tok-admin")
    )
    assert admin_cancel.status_code == 200
    assert admin_cancel.json()["status"] == "cancelled"
    release.set()


def test_no_header_content_hash_jobs_are_not_addressable(api_env):
    env = api_env
    response = env.client.post(
        "/asr",
        files={"file": ("probe.wav", wav_bytes(), "audio/wav")},
        headers=auth(),
    )
    assert response.status_code == 200
    entries = [
        (key, entry)
        for key, (_created, _ttl, entry) in api_server._asr_dedupe._entries.items()
    ]
    assert entries
    key, entry = next(
        (key, entry) for key, entry in entries if key.startswith("sha|")
    )
    assert entry.request_id is None
    digest = key.rsplit("|", 1)[-1]
    assert env.client.get(f"/asr/jobs/{digest}", headers=auth()).status_code == 404
    assert env.client.post(
        f"/asr/jobs/{digest}/cancel", headers=auth()
    ).status_code == 404


# ---------------------------------------------------------------------------
# Cancellation semantics
# ---------------------------------------------------------------------------


def test_cancel_queued_job_unblocks_duplicate_waiters_and_frees_slot(
    api_env, monkeypatch
):
    env = api_env
    monkeypatch.setattr(api_server.config.api_host, "max_pending_jobs", 2)
    monkeypatch.setattr(
        api_server.config.api_host, "max_pending_jobs_per_client", 2
    )
    entered, release = block_service(env.service, env.releases, text="first text")
    assert post_asr(env.client, "first-1", output="host").status_code == 503
    assert entered.wait(2)

    monkeypatch.setattr(api_server, "ASR_DEDUPE_WAIT_SECONDS", 5.0)
    responses = {}

    def waiter(name):
        responses[name] = post_asr(
            env.client, "queued-1", output="host", token="tok-a"
        )

    owner_thread = threading.Thread(target=waiter, args=("owner",))
    owner_thread.start()
    assert wait_until(lambda: env.queue.snapshot()["queued"] == 1)
    duplicate_thread = threading.Thread(target=waiter, args=("duplicate",))
    duplicate_thread.start()
    assert wait_until(
        lambda: len(
            api_server._asr_dedupe.find_matching(
                "queued-1", principal="device:phone-a"
            )
        )
        == 1
    )
    entry = api_server._asr_dedupe.find_matching(
        "queued-1", principal="device:phone-a"
    )[0]
    future = entry.queue_future
    assert future is not None and not future.running()
    # Give the duplicate request time to attach as a second waiter.
    time.sleep(0.05)

    cancel = env.client.post("/asr/jobs/queued-1/cancel", headers=auth())
    assert cancel.status_code == 200
    assert cancel.json() == {
        "request_id": "queued-1",
        "status": "cancelled",
        "cancellable": False,
    }
    owner_thread.join(3)
    duplicate_thread.join(3)
    assert not owner_thread.is_alive() and not duplicate_thread.is_alive()
    for name in ("owner", "duplicate"):
        response = responses[name]
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "job_cancelled"
    assert future.cancelled()
    assert entry.event.is_set() and entry.payload is None
    assert entry.error.status_code == 409
    assert entry.error.detail["code"] == "job_cancelled"
    assert env.queue.snapshot()["active"] == 1
    assert env.queue.snapshot()["queued"] == 0
    assert env.service.transcribe.call_count == 1
    assert api_server.paste_text.call_count == 0

    tombstone = api_server._asr_dedupe.find_matching("queued-1")
    assert tombstone == []

    monkeypatch.setattr(api_server, "ASR_DEDUPE_WAIT_SECONDS", 0.05)
    assert post_asr(env.client, "third-1", output="host", token="tok-a").status_code == 503
    assert env.queue.snapshot()["queued"] == 1

    release.set()
    first_entry = api_server._asr_dedupe.find_matching("first-1")[0]
    assert first_entry.event.wait(2)
    assert first_entry.payload["text"] == "first text"


def test_cancel_running_job_reports_running_and_keeps_inference(api_env):
    env = api_env
    entered, release = block_service(env.service, env.releases, text="still here")
    assert post_asr(env.client, "running-1").status_code == 503
    assert entered.wait(2)
    entry = api_server._asr_dedupe.find_matching("running-1")[0]
    future = entry.queue_future
    assert future is not None

    started = time.monotonic()
    response = env.client.post("/asr/jobs/running-1/cancel", headers=auth())
    elapsed = time.monotonic() - started
    assert elapsed < 2.0
    assert response.status_code == 200
    assert response.json() == {
        "request_id": "running-1",
        "status": "running",
        "cancellable": False,
    }
    assert not future.cancelled()
    assert not entry.event.is_set()
    assert not entry.cancel_requested.is_set()
    assert env.queue.snapshot()["running"] == 1

    release.set()
    assert entry.event.wait(2)
    assert entry.payload["text"] == "still here"
    status = env.client.get("/asr/jobs/running-1", headers=auth()).json()
    assert status["status"] == "done"
    assert status["payload"]["text"] == "still here"


def test_cancel_before_submit_keeps_pending_cancel_and_queued_status(api_env):
    env = api_env
    cache = api_server._asr_dedupe
    entry, _ = cache.claim("manual-key", 600)
    entry.principal = "device:phone-a"
    entry.request_id = "pre-1"
    entry.variant = "asr"
    try:
        response = env.client.post("/asr/jobs/pre-1/cancel", headers=auth())
        assert response.status_code == 200
        assert response.json() == {
            "request_id": "pre-1",
            "status": "queued",
            "cancellable": True,
        }
        assert entry.cancel_requested.is_set()
        status = env.client.get("/asr/jobs/pre-1", headers=auth()).json()
        assert status == {
            "request_id": "pre-1",
            "status": "queued",
            "cancellable": True,
        }
    finally:
        cache.clear()


def test_pre_submit_cancel_race_cancels_future_after_submit(api_env, monkeypatch):
    env = api_env
    blocker_entered = threading.Event()
    blocker_release = threading.Event()
    env.releases.append(blocker_release)
    env.queue.submit(
        "blocker",
        lambda: (blocker_entered.set(), blocker_release.wait(3)),
        max_jobs=4,
    )
    assert blocker_entered.wait(2)

    original_submit = env.queue.submit

    def racing_submit(client, work, **kwargs):
        future = original_submit(client, work, **kwargs)
        matches = api_server._asr_dedupe.find_matching(
            "race-1", variants=("asr", "openai"), principal=None
        )
        assert matches
        matches[0].cancel_requested.set()
        return future

    monkeypatch.setattr(env.queue, "submit", racing_submit)
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/asr",
            "headers": [],
            "client": ("192.0.2.5", 12345),
            "server": ("test", 9000),
            "scheme": "http",
            "query_string": b"",
        }
    )
    upload = UploadFile(io.BytesIO(wav_bytes()), filename="a.wav")

    async def run():
        with pytest.raises(api_server.HTTPException) as exc:
            await api_server._queued_asr_request(
                request,
                upload,
                None,
                None,
                "Bearer tok-a",
                None,
                "race-1",
                None,
            )
        return exc.value

    error = asyncio.run(run())
    assert error.status_code == 409
    assert error.detail["code"] == "job_cancelled"
    assert env.queue.snapshot()["active"] == 1
    assert env.queue.snapshot()["queued"] == 0
    assert api_server._asr_dedupe.find_matching("race-1") == []
    tombstones = api_server._asr_dedupe.find_tombstones(
        "race-1", principal="device:phone-a"
    )
    assert tombstones and tombstones[0][2]["status"] == "cancelled"
    blocker_release.set()


def test_shutdown_cancel_still_reports_host_stopping(api_env):
    env = api_env
    entered, release = block_service(env.service, env.releases)
    assert post_asr(env.client, "active-1").status_code == 503
    assert entered.wait(2)
    assert post_asr(env.client, "waiting-shutdown").status_code == 503
    owner = api_server._asr_dedupe.find_matching("waiting-shutdown")[0]

    api_server.shutdown_asr_jobs()
    assert owner.event.is_set() and owner.payload is None
    assert owner.error.status_code == 503
    assert owner.error.detail["code"] == "host_stopping"
    status = env.client.get("/asr/jobs/waiting-shutdown", headers=auth()).json()
    assert status["status"] == "failed"
    assert status["error"]["code"] == "host_stopping"
    release.set()
