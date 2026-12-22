"""Preview inference is bounded, serialized, optional and never delivery."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.audio.capture import AudioCapture
from src.models.service import TranscriptionService
from src.host_identity import generate_host_identity
from src.models.api_endpoint import APIEndpointAdapter
from src.recording_preview import RecordingPreview


def preview_stub():
    audio = SimpleNamespace(sample_rate=16000, snapshot_range=MagicMock(return_value=np.ones(32000)))
    service = MagicMock()
    service.try_transcribe_preview.return_value = "heard words"
    publish = MagicMock()
    preview = RecordingPreview(audio, service, lambda: True, lambda text: text, publish)
    preview._active = True
    return preview, service, publish


def test_preview_appends_complete_display_text_in_bounded_slices():
    preview, service, publish = preview_stub()
    preview.tick()
    preview.tick()
    assert publish.call_args.args[0] == "heard words heard words"
    assert preview._cursor == 64000
    preview.audio.snapshot_range.assert_called_with(32000, 128000)
    assert service.try_transcribe_preview.call_count == 2
    assert publish.call_args.args[1]() is True


def test_busy_preview_keeps_cursor_and_never_queues_an_extra_job():
    preview, service, publish = preview_stub()
    service.try_transcribe_preview.return_value = None
    preview.tick()
    assert preview._cursor == 0
    publish.assert_not_called()
    service.transcribe.assert_not_called()


def test_silence_is_skipped_without_inference():
    preview, service, publish = preview_stub()
    preview.audio.snapshot_range.return_value = np.zeros(32000)
    preview.tick()
    service.try_transcribe_preview.assert_not_called()
    assert preview._cursor == 32000


def test_short_audio_waits_without_inference():
    preview, service, publish = preview_stub()
    preview.audio.snapshot_range.return_value = np.ones(16000)
    preview.tick()
    service.try_transcribe_preview.assert_not_called()
    assert preview._cursor == 0


def test_stop_during_inference_discards_result_without_native_cancellation():
    preview, service, publish = preview_stub()
    service.try_transcribe_preview.side_effect = lambda audio: (preview.stop(), "late words")[1]
    preview.tick()
    publish.assert_not_called()
    assert preview._cursor == 0
    service.unload_model.assert_not_called()


def test_guard_invalidates_already_queued_result_after_stop_or_close():
    preview, service, publish = preview_stub()
    preview.tick()
    guard = publish.call_args.args[1]
    preview.close()
    assert guard() is False
    preview.tick()
    assert service.try_transcribe_preview.call_count == 1


def test_service_preview_does_not_load_and_skips_lock_owned_by_other_inference():
    service = TranscriptionService("parakeet")
    service._ensure_loaded = MagicMock()
    try:
        assert service.try_transcribe_preview(np.ones(8)) is None
        service._ensure_loaded.assert_not_called()
        service._adapter = MagicMock()
        service._adapter.is_loaded = True
        service._transcribe_lock.acquire()
        try:
            assert service.try_transcribe_preview(np.ones(8)) is None
            service._adapter.transcribe.assert_not_called()
        finally:
            service._transcribe_lock.release()
    finally:
        service.shutdown(unload=False)


def test_preview_oom_never_unloads_or_reloads_model_for_cpu_fallback():
    service = TranscriptionService("parakeet", device="cuda")
    service._adapter = MagicMock()
    service._adapter.is_loaded = True
    service._adapter.transcribe.side_effect = RuntimeError("CUDA out of memory")
    service._ensure_loaded = MagicMock()
    service._unload_adapter = MagicMock()
    try:
        with pytest.raises(RuntimeError):
            service.try_transcribe_preview(np.ones(8))
        service._ensure_loaded.assert_not_called()
        service._unload_adapter.assert_not_called()
        assert service._device == "cuda"
    finally:
        service.shutdown(unload=False)


def test_native_preview_failure_disables_only_optional_preview_for_current_session():
    preview, service, publish = preview_stub()
    service.try_transcribe_preview.side_effect = RuntimeError("CUDA out of memory")
    with pytest.raises(RuntimeError):
        preview.tick()
    preview.tick()
    assert service.try_transcribe_preview.call_count == 1
    publish.assert_not_called()


def test_transient_remote_busy_reply_does_not_disable_preview_or_advance_cursor():
    from src.models.api_endpoint import RemoteAsrError

    preview, service, publish = preview_stub()
    service.try_transcribe_preview.side_effect = RemoteAsrError("busy", 503)
    with pytest.raises(RemoteAsrError):
        preview.tick()
    assert preview._active and preview._cursor == 0


def test_remote_preview_forces_display_only_without_changing_persisted_target():
    service = TranscriptionService("api_endpoint", output_destination="host")
    service._adapter = MagicMock()
    service._adapter.is_loaded = True
    service._adapter.transcribe.return_value = "preview"
    service._adapter.supports_preview = True
    audio = np.ones(8)
    try:
        assert service.try_transcribe_preview(audio) == "preview"
        service._adapter.transcribe.assert_called_once_with(audio, preview=True)
        assert service._load_kwargs["output_destination"] == "host"
        service._adapter.update_output_destination.assert_not_called()
    finally:
        service.shutdown(unload=False)


def test_old_host_without_preview_capability_does_not_receive_extra_asr_work():
    service = TranscriptionService("api_endpoint")
    service._adapter = MagicMock()
    service._adapter.is_loaded = True
    service._adapter.supports_preview = False
    try:
        assert service.try_transcribe_preview(np.ones(8)) is None
        service._adapter.transcribe.assert_not_called()
    finally:
        service.shutdown(unload=False)


@pytest.mark.parametrize("supported", [True, False])
def test_remote_preview_capability_is_negotiated_during_normal_health_load(supported):
    adapter = APIEndpointAdapter()
    adapter._request_json = MagicMock(return_value={
        "model_loaded": True, "model_ready": True, "preview_supported": supported,
    })
    adapter.load(url="https://host", port=9000, token="token", pinned_cert_pem=generate_host_identity().cert_pem)
    assert adapter.supports_preview is supported
    assert adapter.is_loaded
    assert adapter._request_json.call_args.args == ("GET", "/health")


def test_bounded_capture_slice_never_copies_whole_long_recording():
    capture = AudioCapture(sample_rate=16000)
    capture._frames = [np.arange(10), np.arange(10, 20), np.arange(20, 30)]
    assert np.array_equal(capture.snapshot_range(8, 5), np.arange(8, 13))
    assert np.array_equal(capture.snapshot_range(25, 8), np.arange(25, 30))
    assert len(capture.snapshot_range(100, 8)) == 0
