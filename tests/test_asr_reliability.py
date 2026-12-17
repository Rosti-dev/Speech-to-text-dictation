"""Retry-safe /asr delivery and opt-in API text filters.

Coverage:

* :class:`AsrDedupeCache` unit behavior: claim/finish/fail round trip,
  TTL expiry, bounded size, key scoping, waiter wake-up.
* HTTP-level: a retried upload (same bytes, or same request-id) is
  transcribed once and pasted once; different bytes/destinations are
  not deduplicated.
* ``X-SpeechRecognitionSystem-Text-Filters`` runs the host pipeline
  (filler removal, German words preserved) on the returned text.
"""

from __future__ import annotations

import io
import json
import threading
import time
import wave
from pathlib import Path
from typing import Iterator
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src import api_server
from src.api_server import AsrDedupeCache, _reset_asr_dedupe


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _make_wav_bytes(value: float = 0.0) -> bytes:
    """Minimal valid WAV; ``value`` varies the bytes between uploads."""
    import numpy as np

    sample_rate = 16000
    audio = np.full(int(0.05 * sample_rate), value, dtype=np.float32)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(audio.tobytes())
    return buf.getvalue()


@pytest.fixture
def asr_env(tmp_path: Path) -> Iterator[tuple[TestClient, MagicMock]]:
    """TestClient + mocked service with every /asr cache reset."""
    api_server.set_pairing_storage_path(tmp_path / ".paired_api_clients.json")
    api_server.set_api_key(None)
    api_server._pair_start_hits.clear()
    _reset_asr_dedupe()
    api_server._reset_host_paste_state()
    api_server._reset_hosted_language_hints()
    api_server._host_output_history = None

    svc = MagicMock(name="TranscriptionService")
    svc.model_name = "parakeet"
    svc.is_model_loaded = True
    svc.available_models = ["parakeet", "moonshine"]
    svc.transcribe.return_value = "hello world"
    api_server.set_external_service(svc)

    try:
        with TestClient(api_server.app) as tc:
            yield tc, svc
    finally:
        api_server.set_external_service(None)
        api_server.set_pairing_storage_path(None)
        api_server.set_api_key(None)
        api_server._pair_start_hits.clear()
        _reset_asr_dedupe()
        api_server._reset_host_paste_state()
        api_server._reset_hosted_language_hints()
        api_server._host_output_history = None


def _post_asr(client: TestClient, wav: bytes, **headers):
    return client.post(
        "/asr",
        files={"file": ("a.wav", wav, "audio/wav")},
        headers=headers or None,
    )


# ---------------------------------------------------------------------------
# AsrDedupeCache unit tests
# ---------------------------------------------------------------------------


class TestAsrDedupeCache:
    def _cache(self, **kwargs) -> AsrDedupeCache:
        defaults = dict(ttl_seconds=60.0, content_ttl_seconds=10.0, max_entries=8)
        defaults.update(kwargs)
        return AsrDedupeCache(**defaults)

    def test_claim_finish_completed_round_trip(self):
        cache = self._cache()
        entry, is_first = cache.claim("k", 60.0)
        assert is_first is True

        entry2, is_first2 = cache.claim("k", 60.0)
        assert is_first2 is False
        assert entry2 is entry
        assert cache.completed("k") is None  # in flight

        cache.finish("k", entry, {"text": "hi"})
        assert entry.event.is_set()
        assert cache.completed("k") == {"text": "hi"}
        # A fresh copy each time: callers cannot mutate the cache.
        first = cache.completed("k")
        first["text"] = "mutated"
        assert cache.completed("k") == {"text": "hi"}

    def test_fail_drops_entry_so_retry_processes(self):
        cache = self._cache()
        owner, _ = cache.claim("k", 60.0)
        cache.fail("k", owner)
        entry, is_first = cache.claim("k", 60.0)
        assert is_first is True

    def test_ttl_expiry(self):
        cache = self._cache(ttl_seconds=0.01, content_ttl_seconds=0.01)
        owner, _ = cache.claim("k", 0.01)
        cache.finish("k", owner, {"text": "hi"})
        time.sleep(0.05)
        entry, is_first = cache.claim("k", 0.01)
        assert is_first is True

    def test_max_entries_preserves_active_and_evicts_finished(self):
        cache = self._cache(max_entries=2)
        owner, _ = cache.claim("k0", 60.0)
        cache.claim("k1", 60.0)
        with pytest.raises(api_server.HTTPException) as exc:
            cache.claim("k2", 60.0)
        assert exc.value.status_code == 503
        cache.finish("k0", owner, {"text": "done"})
        cache.claim("k2", 60.0)
        assert "k0" not in cache._entries  # only the finished result was evicted
        entry, is_first = cache.claim("k1", 60.0)
        assert is_first is False  # active job still owns its slot
        entry, is_first = cache.claim("k2", 60.0)
        assert is_first is False  # newest is still cached

    def test_waiter_gets_result_after_finish(self):
        cache = self._cache()
        owner, _ = cache.claim("k", 60.0)
        waiter_entry, is_first = cache.claim("k", 60.0)
        assert is_first is False

        result: dict = {}

        def wait_for_result() -> None:
            waiter_entry.event.wait(timeout=2.0)
            result["payload"] = cache.completed("k")

        thread = threading.Thread(target=wait_for_result)
        thread.start()
        time.sleep(0.02)
        cache.finish("k", owner, {"text": "done"})
        thread.join(timeout=2.0)
        assert result["payload"] == {"text": "done"}

    def test_make_key_scopes_by_client_and_destination(self):
        cache = self._cache()
        k1, _ = cache.make_key("10.0.0.1", "host", None, b"abc")
        k2, _ = cache.make_key("10.0.0.2", "host", None, b"abc")
        k3, _ = cache.make_key("10.0.0.1", "client", None, b"abc")
        assert len({k1, k2, k3}) == 3

        # Empty/whitespace request-id falls back to the content hash.
        k4, _ = cache.make_key("10.0.0.1", "host", "   ", b"abc")
        assert k4 == k1

        # Case-insensitive destination and filter variant scoping.
        k5, _ = cache.make_key("10.0.0.1", "HOST", None, b"abc")
        assert k5 == k1
        k6, _ = cache.make_key("10.0.0.1", "host", None, b"abc", variant="filters")
        assert k6 != k1

        # Request-id keys outlive content-hash keys.
        _, ttl_content = cache.make_key("10.0.0.1", "host", None, b"abc")
        _, ttl_request = cache.make_key("10.0.0.1", "host", "chunk-1", b"abc")
        assert ttl_request > ttl_content

    def test_clear_wakes_waiters_and_drops_entries(self):
        cache = self._cache()
        cache.claim("k", 60.0)
        waiter_entry, is_first = cache.claim("k", 60.0)
        assert is_first is False
        cache.clear()
        assert waiter_entry.event.is_set()
        assert cache.completed("k") is None


# ---------------------------------------------------------------------------
# HTTP-level retry safety
# ---------------------------------------------------------------------------


class TestDuplicateUploads:
    def test_same_bytes_transcribed_and_pasted_once(self, asr_env):
        client, svc = asr_env
        wav = _make_wav_bytes()
        headers = {api_server.OUTPUT_DESTINATION_HEADER: "host"}

        with patch("src.api_server.paste_text") as paste_text:
            first = _post_asr(client, wav, **headers)
            second = _post_asr(client, wav, **headers)

        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json()["text"] == second.json()["text"] == "hello world"
        assert first.json().get("duplicate") is None
        assert second.json().get("duplicate") is True
        assert svc.transcribe.call_count == 1
        assert paste_text.call_count == 1

    def test_request_id_wins_over_different_bytes(self, asr_env):
        """A client that re-encodes the audio between attempts must not
        be double-processed as long as it reuses its request id."""
        client, svc = asr_env
        headers = {api_server.REQUEST_ID_HEADER: "chunk-0001"}

        first = _post_asr(client, _make_wav_bytes(0.0), **headers)
        second = _post_asr(client, _make_wav_bytes(0.5), **headers)

        assert first.status_code == 200
        assert second.json()["duplicate"] is True
        assert svc.transcribe.call_count == 1

    def test_different_bytes_are_not_deduplicated(self, asr_env):
        client, svc = asr_env
        first = _post_asr(client, _make_wav_bytes(0.0))
        second = _post_asr(client, _make_wav_bytes(0.5))
        assert first.status_code == 200
        assert second.status_code == 200
        assert second.json().get("duplicate") is None
        assert svc.transcribe.call_count == 2

    def test_output_destination_is_part_of_the_key(self, asr_env):
        """The same bytes routed to a different destination must run
        again: skipping the host paste is only correct for the exact
        same (client, destination) pair."""
        client, svc = asr_env
        wav = _make_wav_bytes()
        with patch("src.api_server.paste_text") as paste_text:
            host = _post_asr(
                client, wav, **{api_server.OUTPUT_DESTINATION_HEADER: "host"}
            )
            client_out = _post_asr(client, wav)
        assert host.status_code == 200
        assert client_out.status_code == 200
        assert svc.transcribe.call_count == 2
        assert paste_text.call_count == 1

    def test_different_request_ids_are_not_deduplicated(self, asr_env):
        client, svc = asr_env
        wav = _make_wav_bytes()
        first = _post_asr(client, wav, **{api_server.REQUEST_ID_HEADER: "a"})
        second = _post_asr(client, wav, **{api_server.REQUEST_ID_HEADER: "b"})
        assert first.status_code == 200
        assert second.status_code == 200
        assert svc.transcribe.call_count == 2

    def test_invalid_audio_returns_400_through_worker_thread(self, asr_env):
        """HTTPException raised inside the threadpool pipeline still
        reaches the client as a clean 400 (not a generic 500)."""
        client, _svc = asr_env
        with patch("src.api_server._save_failed_upload"):
            resp = client.post(
                "/asr", files={"file": ("bad.ogg", b"not-audio", "audio/ogg")}
            )
        assert resp.status_code == 400
        assert "Invalid audio" in resp.json()["detail"]

    def test_failed_attempt_is_not_cached(self, asr_env):
        """A transient failure must not poison the dedupe slot: the
        client's retry of the same bytes runs again and succeeds."""
        client, svc = asr_env
        svc.transcribe.side_effect = [RuntimeError("boom"), "hello world"]
        wav = _make_wav_bytes()

        first = _post_asr(client, wav)
        second = _post_asr(client, wav)

        assert first.status_code == 500
        assert second.status_code == 200
        assert second.json()["text"] == "hello world"
        assert svc.transcribe.call_count == 2


# ---------------------------------------------------------------------------
# Opt-in text filters
# ---------------------------------------------------------------------------


class TestApiTextFilters:
    @pytest.mark.parametrize("enabled,expected", [
        (True, "battery state. Also LED, addressable LED. it works. Er kommt um 8 Uhr."),
        (False, "uh battery state. Also Uh LED, uh addressable LED. Uh it works. Er kommt um 8 Uhr."),
    ])
    def test_desktop_host_setting_filters_paste_without_client_header(self, asr_env, enabled, expected):
        from src.user_prefs import update_pref

        update_pref(filter_filler_uh=enabled)
        client, svc = asr_env
        svc.transcribe.return_value = "uh battery state. Also Uh LED, uh addressable LED. Uh it works. Er kommt um 8 Uhr."
        with patch("src.api_server.paste_text") as paste:
            response = _post_asr(client, _make_wav_bytes(), **{
                api_server.OUTPUT_DESTINATION_HEADER: "host",
            })
        assert response.status_code == 200 and response.json()["text"] == expected
        assert paste.call_args.args[0] == expected

    def test_host_setting_does_not_force_filters_for_client_only_response(self, asr_env):
        from src.user_prefs import update_pref

        update_pref(filter_filler_uh=True)
        client, svc = asr_env
        svc.transcribe.return_value = "uh hello Uh world"
        response = _post_asr(client, _make_wav_bytes())
        assert response.json()["text"] == "uh hello Uh world"

    def test_client_opt_in_still_filters_when_host_setting_is_off(self, asr_env):
        from src.user_prefs import update_pref

        update_pref(filter_filler_uh=False)
        client, svc = asr_env
        svc.transcribe.return_value = "uh hello Uh world"
        response = _post_asr(client, _make_wav_bytes(), **{
            api_server.OUTPUT_DESTINATION_HEADER: "host",
            api_server.TEXT_FILTERS_HEADER: "on",
        })
        assert response.json()["text"] == "hello world"

    def test_filters_header_cleans_fillers_and_keeps_german_words(self, asr_env):
        client, svc = asr_env
        svc.transcribe.return_value = "uh ich komme um 8 Uhr, er auch"

        resp = _post_asr(
            client,
            _make_wav_bytes(),
            **{api_server.TEXT_FILTERS_HEADER: "on"},
        )

        assert resp.status_code == 200
        assert resp.json()["text"] == "ich komme um 8 Uhr, er auch"

    def test_filters_header_runs_before_host_paste(self, asr_env):
        """The host screen must receive the same cleaned text as the
        client response, not the raw transcript."""
        client, svc = asr_env
        svc.transcribe.return_value = "uh hello"
        headers = {
            api_server.OUTPUT_DESTINATION_HEADER: "host",
            api_server.TEXT_FILTERS_HEADER: "true",
        }
        with patch("src.api_server.paste_text") as paste_text:
            resp = _post_asr(client, _make_wav_bytes(), **headers)

        assert resp.json()["text"] == "hello"
        paste_text.assert_called_once()
        assert paste_text.call_args.args[0] == "hello"

    def test_without_header_text_is_raw(self, asr_env):
        client, svc = asr_env
        svc.transcribe.return_value = "uh hello um world"
        resp = _post_asr(client, _make_wav_bytes())
        assert resp.json()["text"] == "uh hello um world"

    def test_garbage_header_value_is_off(self, asr_env):
        client, svc = asr_env
        svc.transcribe.return_value = "uh hello"
        resp = _post_asr(
            client,
            _make_wav_bytes(),
            **{api_server.TEXT_FILTERS_HEADER: "garbage"},
        )
        assert resp.json()["text"] == "uh hello"

    def test_openai_endpoint_supports_filters_header(self, asr_env):
        client, svc = asr_env
        svc.transcribe.return_value = "hmm hello"
        resp = client.post(
            "/v1/audio/transcriptions",
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
            headers={api_server.TEXT_FILTERS_HEADER: "on"},
        )
        assert resp.status_code == 200
        assert resp.text == "hello"


# ---------------------------------------------------------------------------
# Language ownership: clients must not pin the host's model language
# ---------------------------------------------------------------------------


class TestHostedLanguageOwnership:
    def test_client_language_is_ignored_and_never_switches(self, asr_env):
        """The host owns the language: a client hint must not trigger a
        model switch (which unloaded/reloaded per request) and must not
        come back in the response as if it had been applied."""
        client, svc = asr_env
        svc.model_name = "cohere"  # a model that *requires* a language

        resp = client.post(
            "/asr",
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
            data={"language": "de"},
        )

        assert resp.status_code == 200
        svc.switch_model.assert_not_called()
        assert resp.json()["language"] == "auto"

    def test_hosted_service_language_is_reported_when_available(self, asr_env):
        client, svc = asr_env
        svc.language = "de"  # the host's tray-selected language
        resp = client.post(
            "/asr",
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
            data={"language": "en"},
        )
        assert resp.status_code == 200
        assert resp.json()["language"] == "de"

    def test_openai_endpoint_ignores_language_too(self, asr_env):
        client, svc = asr_env
        svc.model_name = "cohere"
        resp = client.post(
            "/v1/audio/transcriptions",
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
            data={"language": "de", "response_format": "json"},
        )
        assert resp.status_code == 200
        assert json.loads(resp.text)["language"] == "auto"
        svc.switch_model.assert_not_called()

    def test_standalone_still_applies_language(self, asr_env, monkeypatch):
        """Headless deployments have no tray, so the documented per-request
        language stays functional there (and reports what was applied)."""
        _client, _svc = asr_env
        standalone = MagicMock()
        standalone.model_name = "cohere"
        standalone.available_models = ["cohere"]
        standalone.language = "auto"
        standalone.transcribe.return_value = "hallo"

        # Detach the desktop-hosted service: standalone path.
        api_server.set_external_service(None)
        monkeypatch.setattr(api_server, "_get_service", lambda: standalone)

        payload = api_server._process_asr_request(
            _make_wav_bytes(),
            "a.wav",
            "de",
            None,
            "testclient",
            None,
            False,
        )

        assert payload["text"] == "hallo"
        assert payload["language"] == "de"
        standalone.switch_model.assert_called_once_with(
            "cohere", api_server.config.model.device, language="de"
        )
