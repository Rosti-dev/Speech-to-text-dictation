"""Focused tests for recording-archive integration hooks and pairing removal."""

from __future__ import annotations

import io
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

import src.main as main_module
from src import api_server
from src import settings_dialog as settings_module
from src.main import Application
from src.state import AppState
from src.user_prefs import load_user_prefs, reset_user_prefs, update_pref


@pytest.fixture(autouse=True)
def _clean_prefs():
    reset_user_prefs()
    yield
    reset_user_prefs()


def _wav_bytes(seconds: float = 0.25) -> bytes:
    buffer = io.BytesIO()
    sf.write(
        buffer,
        np.zeros(int(16000 * seconds), dtype=np.float32),
        16000,
        format="WAV",
    )
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# API `/asr` and `/v1` remote archive hook
# ---------------------------------------------------------------------------


@pytest.fixture
def api_host(tmp_path, monkeypatch):
    monkeypatch.setattr(api_server, "PAIRING_STORAGE_PATH", tmp_path / "paired.json")
    monkeypatch.setattr(api_server, "_pairing", None)
    api_server.set_api_key(None)
    api_server._reset_asr_dedupe()
    api_server._reset_host_paste_state()
    service = MagicMock()
    service.is_stopping = False
    service.is_model_loaded = True
    service.model_name = "parakeet"
    service.available_models = ["parakeet"]
    service.language = "auto"
    service.inference_status = {"ready": True, "phase": "ready"}
    service.transcribe.return_value = "hello world"
    service.try_transcribe_preview.return_value = "preview text"
    monkeypatch.setattr(api_server, "_local_lan_ips", lambda: [])
    monkeypatch.setattr(api_server, "_save_failed_upload", MagicMock())
    monkeypatch.setattr(api_server, "_save_empty_transcript_upload", MagicMock())
    api_server.set_external_service(service)
    try:
        with TestClient(api_server.app) as client:
            yield client, service
    finally:
        api_server.set_external_service(None)
        api_server.set_api_key(None)
        api_server._reset_asr_dedupe()
        api_server._reset_host_paste_state()


def test_asr_route_archives_upload_bytes_with_request_id_and_model(
    api_host, monkeypatch
):
    client, service = api_host
    archive = MagicMock(return_value=None)
    monkeypatch.setattr(api_server.recording_archive, "archive_upload", archive)
    data = _wav_bytes()

    response = client.post(
        "/asr",
        files={"file": ("Voice Note.WAV", data, "audio/wav")},
        headers={api_server.REQUEST_ID_HEADER: "rid-asr"},
    )

    assert response.status_code == 200
    assert response.json()["text"] == "hello world"
    archive.assert_called_once()
    kwargs = archive.call_args.kwargs
    assert kwargs["original_bytes"] == data
    assert "original_path" not in kwargs
    assert kwargs["filename"] == "Voice Note.WAV"
    assert kwargs["source"] == "remote"
    assert kwargs["model"] == service.model_name == "parakeet"
    assert kwargs["request_id"] == "rid-asr"


def test_openai_route_archives_upload_with_request_id(api_host, monkeypatch):
    client, service = api_host
    archive = MagicMock(return_value=None)
    monkeypatch.setattr(api_server.recording_archive, "archive_upload", archive)
    data = _wav_bytes()

    response = client.post(
        "/v1/audio/transcriptions",
        files={"file": ("clip.wav", data, "audio/wav")},
        headers={api_server.REQUEST_ID_HEADER: "rid-openai"},
    )

    assert response.status_code == 200
    assert response.text == "hello world"
    archive.assert_called_once()
    kwargs = archive.call_args.kwargs
    assert kwargs["original_bytes"] == data
    assert kwargs["filename"] == "clip.wav"
    assert kwargs["source"] == "remote"
    assert kwargs["model"] == service.model_name
    assert kwargs["request_id"] == "rid-openai"


def test_spilled_upload_archives_original_path_before_job_cleanup(
    api_host, monkeypatch
):
    client, _service = api_host
    monkeypatch.setattr(api_server, "SPILL_THRESHOLD_BYTES", 16)
    seen: dict = {}

    def _archive(**kwargs):
        seen.update(kwargs)
        path = kwargs.get("original_path")
        seen["exists_at_archive"] = bool(path is not None and path.is_file())
        return None

    monkeypatch.setattr(api_server.recording_archive, "archive_upload", _archive)
    data = _wav_bytes()

    response = client.post(
        "/asr",
        files={"file": ("spilled.wav", data, "audio/wav")},
        headers={api_server.REQUEST_ID_HEADER: "rid-spilled"},
    )

    assert response.status_code == 200
    assert seen["exists_at_archive"] is True
    assert seen["original_path"] is not None
    deadline = time.time() + 1.0
    while seen["original_path"].exists() and time.time() < deadline:
        time.sleep(0.01)
    assert not seen["original_path"].exists()
    assert "original_bytes" not in seen
    assert seen["filename"] == "spilled.wav"
    assert seen["source"] == "remote"
    assert seen["model"] == "parakeet"
    assert seen["request_id"] == "rid-spilled"


def test_preview_is_not_archived(api_host, monkeypatch):
    client, _service = api_host
    archive = MagicMock(return_value=None)
    monkeypatch.setattr(api_server.recording_archive, "archive_upload", archive)

    response = client.post(
        "/asr",
        files={"file": ("preview.wav", _wav_bytes(0.1), "audio/wav")},
        headers={"X-SpeechRecognitionSystem-Preview": "on"},
    )

    assert response.status_code == 200
    assert response.json()["text"] == "preview text"
    archive.assert_not_called()


def test_invalid_and_over_limit_uploads_are_not_archived(api_host, monkeypatch):
    client, _service = api_host
    archive = MagicMock(return_value=None)
    monkeypatch.setattr(api_server.recording_archive, "archive_upload", archive)

    bad = client.post(
        "/asr",
        files={"file": ("not-audio.wav", b"not audio", "audio/wav")},
        headers={api_server.REQUEST_ID_HEADER: "rid-bad"},
    )
    assert bad.status_code == 400
    archive.assert_not_called()

    monkeypatch.setattr(api_server, "_max_audio_seconds", lambda: 0.05)
    long = client.post(
        "/asr",
        files={"file": ("long.wav", _wav_bytes(0.5), "audio/wav")},
        headers={api_server.REQUEST_ID_HEADER: "rid-long"},
    )
    assert long.status_code == 413
    archive.assert_not_called()


def test_empty_transcript_valid_audio_is_still_archived(api_host, monkeypatch):
    client, service = api_host
    service.transcribe.return_value = ""
    archive = MagicMock(return_value=None)
    monkeypatch.setattr(api_server.recording_archive, "archive_upload", archive)

    response = client.post(
        "/asr",
        files={"file": ("empty.wav", _wav_bytes(), "audio/wav")},
        headers={api_server.REQUEST_ID_HEADER: "rid-empty"},
    )

    assert response.status_code == 200
    archive.assert_called_once()


def test_archive_upload_failure_never_breaks_transcription(api_host, monkeypatch):
    client, _service = api_host
    archive = MagicMock(side_effect=RuntimeError("archive boom"))
    monkeypatch.setattr(api_server.recording_archive, "archive_upload", archive)

    response = client.post(
        "/asr",
        files={"file": ("clip.wav", _wav_bytes(), "audio/wav")},
        headers={api_server.REQUEST_ID_HEADER: "rid-fail"},
    )

    assert response.status_code == 200
    assert response.json()["text"] == "hello world"
    archive.assert_called_once()


def test_direct_process_asr_request_keeps_request_id_default_none(monkeypatch):
    service = MagicMock()
    service.model_name = "parakeet"
    service.is_model_loaded = True
    service.language = "auto"
    service.available_models = ["parakeet"]
    service.transcribe.return_value = "direct text"
    monkeypatch.setattr(api_server, "_external_service", service)
    monkeypatch.setattr(api_server, "_hosted_service_required", False)
    monkeypatch.setattr(api_server, "_host_filler_filter_enabled", lambda: False)
    archive = MagicMock(return_value=None)
    monkeypatch.setattr(api_server.recording_archive, "archive_upload", archive)
    api_server._reset_host_paste_state()

    data = _wav_bytes()
    payload = api_server._process_asr_request(
        data, "direct.wav", None, None, "192.0.2.1", None, False
    )

    assert payload["text"] == "direct text"
    archive.assert_called_once()
    assert archive.call_args.kwargs["request_id"] is None
    assert archive.call_args.kwargs["original_bytes"] == data


# ---------------------------------------------------------------------------
# Main local archive hooks
# ---------------------------------------------------------------------------


def _batch_app(model: str = "parakeet"):
    app = Application.__new__(Application)
    app.config = SimpleNamespace(
        audio=SimpleNamespace(sample_rate=16000),
        model=SimpleNamespace(active=model),
        output=SimpleNamespace(clipboard_restore_delay=0),
    )
    app.logger = MagicMock()
    app.vad = MagicMock()
    app.vad.is_loaded = False
    app.transcription = MagicMock()
    app.transcription.transcribe.return_value = "text"
    app.tray = MagicMock()
    app.history = MagicMock()
    app._model_is_loaded = True
    app._model_is_loading = False
    app._load_state = main_module.LoadState.IDLE
    app._load_state_lock = threading.Lock()
    app._model_load_event = threading.Event()
    app._model_load_event.set()
    app._shutdown_event = threading.Event()
    app._last_transcription = ""
    app._queue_local_remote_text = MagicMock()
    app._save_failed_audio = MagicMock()
    app._transcribe_with_retry = MagicMock(return_value="text")
    return app


def _streaming_app(model: str = "parakeet", session_id: int = 7):
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.config = SimpleNamespace(
        audio=SimpleNamespace(sample_rate=16000),
        model=SimpleNamespace(active=model),
        output=SimpleNamespace(clipboard_restore_delay=0),
    )
    app.state = SimpleNamespace(
        state=AppState.RECORDING,
        transition=MagicMock(return_value=True),
    )
    app.tray = MagicMock()
    audio = np.ones(3200, dtype=np.float32)
    app.audio = MagicMock()
    app.audio.stop.return_value = audio
    app._streaming_stop_event = threading.Event()
    app._streaming_thread = None
    app._streaming_lock = threading.RLock()
    app._streaming_session_id = session_id
    app._streaming_processed_samples = 0
    app._streaming_text_parts = []
    app._streaming_active = True
    app._streaming_retry_ranges = {}
    app._aborted_stream_sessions = set()
    app._pending_streaming_start = False
    app._pending_enable_after_load = False
    app._recording_source = None
    app._start_streaming_finalizer = MagicMock()
    app._stop_batch_preview = MagicMock()
    app._update_floating_text = MagicMock()
    app._show_recording_discarded_notice = MagicMock()
    app._update_floating_state = MagicMock()
    app._is_streaming_mode_enabled = lambda: True
    return app, audio


class _RecordingThread:
    def __init__(self, *, target, args=(), kwargs=None, name=None, daemon=None):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}
        self.name = name
        self.daemon = daemon
        self.started = False

    def start(self):
        self.started = True


def test_batch_local_model_archives_samples(monkeypatch):
    app = _batch_app("parakeet")
    calls = []
    monkeypatch.setattr(
        main_module.recording_archive,
        "archive_samples",
        lambda *a, **k: calls.append((a, k)),
    )
    prune = MagicMock()
    monkeypatch.setattr(
        main_module.recording_archive, "prune_archive_if_enabled", prune
    )
    audio = np.ones(3200, dtype=np.float32)

    app._process_audio(audio, request_id="batch-rid")

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] is audio
    assert args[1] == 16000
    assert kwargs == {
        "source": "batch",
        "model": "parakeet",
        "request_id": "batch-rid",
    }
    prune.assert_called_once()


def test_batch_api_endpoint_skips_local_archive(monkeypatch):
    app = _batch_app("api_endpoint")
    app._transcribe_with_retry.return_value = "host text"
    archive = MagicMock()
    monkeypatch.setattr(
        main_module.recording_archive, "archive_samples", archive
    )
    prune = MagicMock()
    monkeypatch.setattr(
        main_module.recording_archive, "prune_archive_if_enabled", prune
    )

    app._process_audio(np.ones(3200, dtype=np.float32))

    archive.assert_not_called()
    prune.assert_not_called()


def test_batch_archive_only_after_candidate_check(monkeypatch):
    app = _batch_app("parakeet")
    archive = MagicMock()
    monkeypatch.setattr(
        main_module.recording_archive, "archive_samples", archive
    )

    app._process_audio(np.ones(10, dtype=np.float32))

    archive.assert_not_called()


def test_batch_archive_failure_is_swallowed(monkeypatch):
    app = _batch_app("parakeet")
    monkeypatch.setattr(
        main_module.recording_archive,
        "archive_samples",
        MagicMock(side_effect=RuntimeError("archive boom")),
    )

    app._process_audio(np.ones(3200, dtype=np.float32))

    app._transcribe_with_retry.assert_called_once()


def test_streaming_stop_archives_full_audio_in_daemon_thread(monkeypatch):
    app, audio = _streaming_app("parakeet", session_id=7)
    created = []
    monkeypatch.setattr(
        main_module,
        "threading",
        SimpleNamespace(
            Thread=lambda **kwargs: created.append(_RecordingThread(**kwargs))
            or created[-1]
        ),
    )
    archived = []
    monkeypatch.setattr(
        main_module.recording_archive, "archive_enabled", lambda: True
    )
    monkeypatch.setattr(
        main_module.recording_archive,
        "archive_samples",
        lambda *a, **k: archived.append((a, k)),
    )
    prune = MagicMock()
    monkeypatch.setattr(
        main_module.recording_archive, "prune_archive_if_enabled", prune
    )

    app._stop_recording_streaming()

    assert len(created) == 1
    thread = created[0]
    assert thread.started is True
    assert thread.daemon is True
    assert thread.name == "RecordingArchiveStreaming"
    assert archived == []  # spawning the thread did not block the stop path
    thread.target()
    assert len(archived) == 1
    args, kwargs = archived[0]
    assert args[0] is audio
    assert kwargs == {
        "sample_rate": 16000,
        "source": "streaming",
        "model": "parakeet",
        "request_id": "7",
    }
    prune.assert_called_once()
    app._start_streaming_finalizer.assert_called_once()


def test_streaming_stop_skips_archive_when_disabled(monkeypatch):
    app, _audio = _streaming_app("parakeet")
    archive = MagicMock()
    monkeypatch.setattr(
        main_module.recording_archive, "archive_enabled", lambda: False
    )
    monkeypatch.setattr(
        main_module.recording_archive, "archive_samples", archive
    )
    thread_factory = MagicMock()
    monkeypatch.setattr(
        main_module, "threading", SimpleNamespace(Thread=thread_factory)
    )

    app._stop_recording_streaming()

    archive.assert_not_called()
    thread_factory.assert_not_called()
    app._start_streaming_finalizer.assert_called_once()


def test_streaming_stop_skips_local_archive_for_api_endpoint(monkeypatch):
    app, _audio = _streaming_app("api_endpoint")
    archive = MagicMock()
    monkeypatch.setattr(
        main_module.recording_archive, "archive_enabled", lambda: True
    )
    monkeypatch.setattr(
        main_module.recording_archive, "archive_samples", archive
    )
    thread_factory = MagicMock()
    monkeypatch.setattr(
        main_module, "threading", SimpleNamespace(Thread=thread_factory)
    )

    app._stop_recording_streaming()

    archive.assert_not_called()
    thread_factory.assert_not_called()
    app._start_streaming_finalizer.assert_called_once()


def test_aborted_streaming_recording_is_not_archived(monkeypatch):
    app, audio = _streaming_app("parakeet", session_id=11)
    app._streaming_thread = None
    archive = MagicMock()
    monkeypatch.setattr(
        main_module.recording_archive, "archive_enabled", lambda: True
    )
    monkeypatch.setattr(
        main_module.recording_archive, "archive_samples", archive
    )

    app._abort_recording()

    app.audio.stop.assert_called_once()
    archive.assert_not_called()
    app._start_streaming_finalizer.assert_not_called()
    app._show_recording_discarded_notice.assert_called_once()


def test_startup_archive_cleanup_spawns_daemon_and_logs_errors(monkeypatch):
    app = Application.__new__(Application)
    app.logger = MagicMock()
    created = []
    monkeypatch.setattr(
        main_module,
        "threading",
        SimpleNamespace(
            Thread=lambda **kwargs: created.append(_RecordingThread(**kwargs))
            or created[-1]
        ),
    )
    prune = MagicMock()
    monkeypatch.setattr(
        main_module.recording_archive, "prune_archive_if_enabled", prune
    )

    app._start_archive_startup_cleanup()

    assert len(created) == 1
    thread = created[0]
    assert thread.started is True
    assert thread.daemon is True
    assert thread.name == "RecordingArchiveStartupCleanup"
    assert prune.call_count == 0  # startup is not delayed
    thread.target()
    prune.assert_called_once()

    prune.side_effect = RuntimeError("prune boom")
    thread.target()
    assert app.logger.warning.called


# ---------------------------------------------------------------------------
# Settings dialog archive section and callbacks
# ---------------------------------------------------------------------------


class _ImmediateThread:
    def __init__(self, *, target, args=(), kwargs=None, name=None, daemon=None):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}
        self.name = name
        self.daemon = daemon

    def start(self):
        self.target(*self.args, **self.kwargs)


def _archive_settings(monkeypatch):
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.tray = MagicMock()
    factory = MagicMock()
    monkeypatch.setattr(settings_module, "SettingsDialog", factory)
    monkeypatch.setattr(settings_module, "build_default_sections", lambda: [])
    monkeypatch.setattr(
        main_module,
        "threading",
        SimpleNamespace(Thread=_ImmediateThread),
    )
    app._show_settings_dialog_impl()
    sections = factory.call_args.kwargs["sections"]
    section = next(s for s in sections if s.title == "Recording Archive")
    return app, section


def test_settings_dialog_inserts_recording_archive_section(monkeypatch):
    _app, section = _archive_settings(monkeypatch)
    assert section.title == "Recording Archive"
    assert "Local only. Off by default." in section.description
    assert "Cleanup runs after new recordings and at startup" in section.description
    assert "newest recording is kept even if it alone exceeds the cap" in (
        section.description
    )
    controls = section.controls
    assert len(controls) == 7
    enabled, retention, max_size, path, usage, open_btn, cleanup_btn = controls
    assert enabled["kind"] == "checkbox"
    assert enabled["get_value"]() is False
    assert retention["kind"] == "select"
    assert retention["get_value"]() == 90
    assert max_size["kind"] == "select"
    assert max_size["get_value"]() == 5120
    assert path["get_value"]().endswith("recordings")
    assert usage["get_value"]() == "0 recording(s), 0.0 MB"
    assert open_btn["label"] == "Open recordings folder"
    assert cleanup_btn["label"] == "Clean up now"


def test_archive_enabled_change_persists_and_only_prunes_when_enabled(
    monkeypatch,
):
    _app, section = _archive_settings(monkeypatch)
    enabled = section.controls[0]
    prune = MagicMock(return_value={})
    monkeypatch.setattr(main_module.recording_archive, "prune_archive", prune)

    enabled["on_change"](True)
    assert load_user_prefs().archive_enabled is True
    prune.assert_called_once()

    prune.reset_mock()
    enabled["on_change"](False)
    assert load_user_prefs().archive_enabled is False
    prune.assert_not_called()


def test_archive_retention_and_size_changes_skip_prune_while_disabled(
    monkeypatch,
):
    _app, section = _archive_settings(monkeypatch)
    _enabled, retention, max_size, *_rest = section.controls
    prune = MagicMock(return_value={})
    monkeypatch.setattr(main_module.recording_archive, "prune_archive", prune)
    update_pref(archive_enabled=False)

    retention["on_change"](180)
    assert load_user_prefs().archive_retention_days == 180
    prune.assert_not_called()

    max_size["on_change"](2048)
    assert load_user_prefs().archive_max_total_mb == 2048
    prune.assert_not_called()


def test_archive_retention_and_size_changes_prune_when_enabled(monkeypatch):
    _app, section = _archive_settings(monkeypatch)
    _enabled, retention, max_size, *_rest = section.controls
    prune = MagicMock(return_value={})
    monkeypatch.setattr(main_module.recording_archive, "prune_archive", prune)
    update_pref(archive_enabled=True)

    retention["on_change"](30)
    assert load_user_prefs().archive_retention_days == 30
    prune.assert_called_once()

    prune.reset_mock()
    max_size["on_change"](1024)
    assert load_user_prefs().archive_max_total_mb == 1024
    prune.assert_called_once()


def test_archive_cleanup_now_prunes_even_when_disabled(monkeypatch):
    app, section = _archive_settings(monkeypatch)
    cleanup_btn = section.controls[6]
    prune = MagicMock(
        return_value={
            "deleted_age": 2,
            "deleted_size": 1,
            "deleted_orphans": 0,
            "kept_count": 3,
            "total_bytes": 100,
        }
    )
    monkeypatch.setattr(main_module.recording_archive, "prune_archive", prune)
    update_pref(archive_enabled=False)

    cleanup_btn["on_change"]()

    prune.assert_called_once()
    assert app.logger.info.called


def test_archive_open_folder_creates_folder_and_handles_errors(
    monkeypatch, tmp_path
):
    app, section = _archive_settings(monkeypatch)
    open_btn = section.controls[5]
    target = tmp_path / "recordings_folder"
    monkeypatch.setattr(
        main_module.recording_archive, "get_archive_dir", lambda: target
    )
    monkeypatch.setattr(main_module.os, "name", "nt")
    startfile = MagicMock()
    monkeypatch.setattr(
        main_module.os, "startfile", startfile, raising=False
    )

    open_btn["on_change"]()

    assert target.is_dir()
    startfile.assert_called_once_with(str(target))

    def _boom():
        raise RuntimeError("no path")

    monkeypatch.setattr(
        main_module.recording_archive, "get_archive_dir", _boom
    )
    open_btn["on_change"]()
    assert app.logger.exception.called
