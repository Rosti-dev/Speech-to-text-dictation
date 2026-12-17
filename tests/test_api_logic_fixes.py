"""Logic fixes found in the 2026-11-04 core audit.

Covers:
  * the /asr dedupe identity includes the requested model and language;
  * an output destination of "Host" pastes (case/space normalization);
  * the lazy pairing manager cannot be built twice by the two hosted
    uvicorn threads;
  * the client-controlled language-hint log set is bounded;
  * the upload duration is probed before decoding for the wait budget.
"""

from __future__ import annotations

import io
import threading
from unittest.mock import MagicMock

import numpy as np
import pytest

from src import api_server


def _wav_bytes(seconds: float = 1.0) -> bytes:
    import soundfile as sf

    samples = np.zeros(int(16000 * seconds), dtype=np.float32)
    buffer = io.BytesIO()
    sf.write(buffer, samples, 16000, format="WAV")
    return buffer.getvalue()


def test_dedupe_key_separates_model_and_language():
    """A request in German must not return the cached English result."""
    cache = api_server.AsrDedupeCache()
    session = {"model": "canary", "language": "de"}
    same = dict(session)
    other_language = {"model": "canary", "language": "en"}
    other_model = {"model": "cohere", "language": "de"}

    def key(state):
        variant = (
            f"|model={state['model']}|lang={state['language']}"
        )
        return cache.make_key("client", "client", "rid-1", b"audio", variant=variant)[0]

    assert key(session) == key(same)
    assert key(session) != key(other_language)
    assert key(session) != key(other_model)


def test_output_destination_is_normalized_before_pasting(monkeypatch):
    """A destination of "Host" was cached under the host key but never pasted."""
    service = MagicMock(
        model_name="parakeet", is_model_loaded=True,
        inference_status={"ready": True, "phase": "ready"},
        language="auto",
    )
    service.transcribe.return_value = "safe test text"
    monkeypatch.setattr(api_server, "_external_service", service)
    monkeypatch.setattr(api_server, "paste_text", MagicMock())
    monkeypatch.setattr(api_server, "_host_filler_filter_enabled", lambda: False)
    api_server._reset_host_paste_state()

    payload = api_server._process_asr_request(
        _wav_bytes(), "a.wav", None, None, "192.0.2.16", "Host", False,
    )

    assert payload["text"] == "safe test text"
    api_server.paste_text.assert_called_once()


def test_pairing_manager_is_single_instance_under_concurrency(monkeypatch, tmp_path):
    monkeypatch.setattr(api_server, "_pairing", None)
    monkeypatch.setattr(api_server, "PAIRING_STORAGE_PATH", tmp_path / "pairing.json")

    results = []
    barrier = threading.Barrier(8)

    def get():
        barrier.wait()
        results.append(api_server.get_pairing())

    threads = [threading.Thread(target=get) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert len(results) == 8
    assert len({id(manager) for manager in results}) == 1
    monkeypatch.setattr(api_server, "_pairing", None)


def test_language_hint_log_set_is_bounded():
    api_server._reset_hosted_language_hints()
    try:
        for index in range(500):
            api_server._note_ignored_hosted_language(f"lang-{index}")
        assert len(api_server._hosted_language_hints_seen) <= 64
    finally:
        api_server._reset_hosted_language_hints()


def test_a_preview_never_pastes_on_the_host_even_if_asked(monkeypatch):
    """Live previews are display-only: streaming off must never type."""
    service = MagicMock(
        model_name="parakeet", is_model_loaded=True,
        inference_status={"ready": True, "phase": "ready"},
        language="auto",
    )
    service.try_transcribe_preview.return_value = "preview text"
    monkeypatch.setattr(api_server, "_external_service", service)
    monkeypatch.setattr(api_server, "paste_text", MagicMock())
    history = MagicMock()
    monkeypatch.setattr(api_server, "_host_output_history", history)
    monkeypatch.setattr(api_server, "_host_filler_filter_enabled", lambda: False)
    api_server._reset_host_paste_state()

    payload = api_server._process_asr_request(
        _wav_bytes(3.0), "a.wav", None, None, "192.0.2.13", "host", False,
        preview=True,
    )

    assert payload["text"] == "preview text"
    api_server.paste_text.assert_not_called()
    history.add.assert_not_called()


def test_a_paused_or_short_preview_is_still_display_only(monkeypatch):
    service = MagicMock(
        model_name="parakeet", is_model_loaded=True,
        inference_status={"ready": True, "phase": "ready"},
        language="auto",
    )
    service.try_transcribe_preview.return_value = "p"
    monkeypatch.setattr(api_server, "_external_service", service)
    monkeypatch.setattr(api_server, "paste_text", MagicMock())
    api_server._reset_host_paste_state()

    api_server._process_asr_request(
        _wav_bytes(1.5), "snapshot.ogg", None, None, "192.0.2.13", None, False,
        preview=True,
    )
    api_server.paste_text.assert_not_called()


def test_block_decoder_has_no_size_cap(tmp_path):
    """The no-ffmpeg fallback decodes a big file block by block."""
    import soundfile as sf

    path = tmp_path / "big.wav"
    sf.write(path, np.zeros((44100 * 2, 2), dtype=np.float32), 44100)

    parts = api_server._decode_path_blocks(path, block_seconds=0.5)

    assert len(parts) >= 3  # several bounded blocks, not one giant array
    assert sum(part.size for part in parts) / 16000 == pytest.approx(2, abs=0.05)
    assert all(part.dtype == np.float32 and part.ndim == 1 for part in parts)


def test_host_history_change_notifies_the_desktop(monkeypatch):
    """Remote text must reach the host's Copy Last/island/menu at once."""
    mgr = MagicMock()
    entry = object()
    mgr.add.return_value = entry
    mgr.update_last.return_value = True
    api_server.set_history_manager(mgr)
    seen = []
    api_server.set_host_history_changed_callback(
        lambda text, model: seen.append((text, model))
    )
    try:
        api_server._record_host_history(
            "hello from the laptop", "parakeet", client_host="192.0.2.13"
        )
    finally:
        api_server.set_host_history_changed_callback(None)
        api_server.set_history_manager(None)

    assert seen == [("hello from the laptop", "parakeet")]
    mgr.add.assert_called_once()


def test_strict_host_paste_failure_still_records_history(monkeypatch):
    """A /client/text paste that cannot reach the desktop is not lost."""
    mgr = MagicMock()
    mgr.add.return_value = object()
    monkeypatch.setattr(api_server, "paste_text", MagicMock(return_value=False))
    api_server.set_history_manager(mgr)
    api_server._reset_host_paste_state()
    try:
        with pytest.raises(RuntimeError):
            api_server._paste_on_host(
                "recoverable remote text",
                "parakeet",
                client_host="192.0.2.5",
                strict=True,
            )
    finally:
        api_server.set_history_manager(None)
        api_server._reset_host_paste_state()

    mgr.add.assert_called_once()
    assert mgr.add.call_args.args[0] == "recoverable remote text"


def test_host_mirrors_remote_text_into_copy_last_and_the_menu():
    from src.main import Application

    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.tray = MagicMock()
    app._update_floating_text = MagicMock()
    app._last_transcription = ""

    app._on_host_history_changed("shared text", "parakeet")

    assert app._last_transcription == "shared text"
    app.tray.set_last_text.assert_called_once_with("shared text")
    app._update_floating_text.assert_called_once_with("shared text")
    app.tray.update_menu.assert_called_once()


def test_upload_duration_is_known_before_decoding(tmp_path, monkeypatch):
    # In-memory/small uploads are not probed (an ffprobe would only add
    # latency to a request that decodes instantly).
    assert api_server._probe_upload_seconds(_wav_bytes(2.0), None) == 0.0
    path = tmp_path / "big.wav"
    path.write_bytes(_wav_bytes(2.0))
    assert api_server._probe_upload_seconds(None, path) == 0.0

    # A large spill is probed.
    monkeypatch.setattr(api_server, "_PROBE_MIN_BYTES", 0)
    assert api_server._probe_upload_seconds(None, path) == pytest.approx(2.0, abs=0.01)
    assert api_server._probe_upload_seconds(b"not audio", None) == 0.0


def test_duration_is_published_before_decode_runs(monkeypatch, tmp_path):
    """The waiter must learn the length even if decoding is slow."""
    published = []
    path = tmp_path / "upload.wav"
    path.write_bytes(_wav_bytes(3.0))
    monkeypatch.setattr(api_server, "_PROBE_MIN_BYTES", 0)

    def fake_decode(*_args, **_kwargs):
        # The hint must already be visible while the decode is running.
        assert published, "no duration was published before decoding"
        return [np.zeros(16000, dtype=np.float32)]

    monkeypatch.setattr(api_server, "_decode_upload_segments", fake_decode)
    monkeypatch.setattr(
        api_server, "_external_service", MagicMock(
            model_name="parakeet", is_model_loaded=True,
            inference_status={"ready": True, "phase": "ready"},
            language="auto",
        )
    )
    api_server._reset_host_paste_state()

    api_server._process_asr_request(
        None, "a.wav", None, None, "192.0.2.16", "client", False,
        audio_path=path,
        audio_duration_callback=published.append,
    )

    assert published and published[0] == pytest.approx(3.0, abs=0.01)
