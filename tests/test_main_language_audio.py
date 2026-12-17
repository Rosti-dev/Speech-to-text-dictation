"""Focused tests for host language/audio preference integration in main.py."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import src.main as main_module
from src.main import Application, LoadState
from src.models.service import TranscriptionService
from src.state import AppState
from src.user_prefs import load_user_prefs, reset_user_prefs, update_pref


@pytest.fixture(autouse=True)
def _clean_prefs():
    reset_user_prefs()
    yield
    reset_user_prefs()


def _stub_app(model_name="canary", *, canary_lang="fr", cohere_lang="fr"):
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            active=model_name,
            device="cpu",
            canary=SimpleNamespace(language=canary_lang),
            cohere=SimpleNamespace(language=cohere_lang),
            parakeet=SimpleNamespace(
                chunk_seconds=10.0, chunk_overlap_seconds=1.0
            ),
            parakeet_speakers=SimpleNamespace(
                diarization_model="x",
                min_seconds=1.0,
                include_timestamps=False,
            ),
            ark_asr=SimpleNamespace(
                chunk_seconds=10.0, chunk_overlap_seconds=1.0
            ),
        ),
        audio=SimpleNamespace(sample_rate=16000),
    )
    app.state = SimpleNamespace(
        state=AppState.IDLE,
        transition=MagicMock(return_value=True),
    )
    app.host = SimpleNamespace(is_running=False, has_active_requests=False)
    app.tray = MagicMock()
    app.audio = MagicMock()
    app.audio.device_id = None
    app.audio.system_device_id = None
    app.audio.source_mode = "mic"
    app.transcription = MagicMock()
    app._load_state = LoadState.IDLE
    app._load_state_lock = threading.Lock()
    app._load_generation = 0
    app._was_loading_before_ready = False
    app._model_is_loaded = False
    app._client_is_connecting = False
    app._client_host_loading = False
    app._shutdown_event = threading.Event()
    app._model_load_event = threading.Event()
    app._inflight_transcriptions = 0
    app._inflight_lock = threading.Lock()
    app._streaming_finalize_thread = None
    app._pending_language_reload = None
    app._language_reload_in_progress = False
    app._update_tray_state = MagicMock()
    app._load_model_background = MagicMock()
    app._persist = MagicMock()
    return app


# ---------------------------------------------------------------------------
# Load kwargs builder
# ---------------------------------------------------------------------------


def test_build_load_kwargs_canary_auto_vs_explicit():
    app = _stub_app("canary", canary_lang="fr")
    assert app._build_load_kwargs_for_model("canary") == {"language": "fr"}
    update_pref(language="uk")
    assert app._build_load_kwargs_for_model("canary") == {"language": "uk"}


def test_build_load_kwargs_cohere_auto_vs_explicit():
    app = _stub_app("cohere", cohere_lang="fr")
    assert app._build_load_kwargs_for_model("cohere") == {"language": "fr"}
    update_pref(language="de")
    assert app._build_load_kwargs_for_model("cohere") == {"language": "de"}
    # ru is not supported by Cohere: falls back to configured language.
    update_pref(language="ru")
    assert app._build_load_kwargs_for_model("cohere") == {"language": "fr"}


def test_build_load_kwargs_parakeet_speakers_and_other_models():
    app = _stub_app("parakeet_speakers")
    kwargs = app._build_load_kwargs_for_model("parakeet_speakers")
    assert kwargs["diarization_model"] == "x"
    assert "chunk_seconds" in kwargs
    assert app._build_load_kwargs_for_model("qwen") == {}
    assert app._build_load_kwargs_for_model("moonshine") == {}


# ---------------------------------------------------------------------------
# Cohere effective language / tray behavior
# ---------------------------------------------------------------------------


def test_get_cohere_language_uses_effective_language():
    app = _stub_app("cohere", cohere_lang="fr")
    assert app._get_cohere_language() == "fr"
    update_pref(language="de")
    assert app._get_cohere_language() == "de"
    update_pref(language="ru")
    assert app._get_cohere_language() == "fr"


def test_select_cohere_language_updates_global_pref_in_en_de():
    app = _stub_app("parakeet", cohere_lang="fr")
    app._select_model = MagicMock()
    update_pref(language="ru")
    app._select_cohere_language("en")
    assert app.config.model.cohere.language == "en"
    assert load_user_prefs().language == "en"
    app._select_model.assert_not_called()
    app.tray.update_menu.assert_called()


def test_select_cohere_language_non_shared_resets_global_to_auto_and_logs():
    app = _stub_app("cohere", cohere_lang="de")
    app._select_model = MagicMock()
    update_pref(language="de")
    app._select_cohere_language("fr")
    assert app.config.model.cohere.language == "fr"
    assert load_user_prefs().language == "auto"
    app._select_model.assert_called_once_with("cohere")
    messages = [
        str(call.args[0]) for call in app.logger.info.call_args_list if call.args
    ]
    assert any("moved dictation language to Auto" in msg for msg in messages)


def test_select_cohere_language_auto_pref_stays_auto():
    app = _stub_app("parakeet", cohere_lang="fr")
    app._select_model = MagicMock()
    app._select_cohere_language("fr")
    assert load_user_prefs().language == "auto"


# ---------------------------------------------------------------------------
# Stage load kwargs service method
# ---------------------------------------------------------------------------


def test_stage_load_kwargs_updates_when_unloaded():
    service = TranscriptionService(model_name="canary", device="cpu", language="fr")
    desired, needs_reload = service.stage_load_kwargs({"language": "de"})
    assert desired == {"language": "de"}
    assert needs_reload is False
    assert service._load_kwargs == {"language": "de"}


def test_stage_load_kwargs_noop_when_loaded_and_same():
    service = TranscriptionService(model_name="canary", device="cpu", language="de")
    service._adapter = SimpleNamespace(is_loaded=True)
    desired, needs_reload = service.stage_load_kwargs({"language": "de"})
    assert desired == {"language": "de"}
    assert needs_reload is False
    assert service._load_kwargs == {"language": "de"}


def test_stage_load_kwargs_requests_reload_without_mutating_when_loaded():
    service = TranscriptionService(model_name="canary", device="cpu", language="de")
    service._adapter = SimpleNamespace(is_loaded=True)
    desired, needs_reload = service.stage_load_kwargs({"language": "en"})
    assert desired == {"language": "en"}
    assert needs_reload is True
    assert service._load_kwargs == {"language": "de"}


# ---------------------------------------------------------------------------
# Safe language reload
# ---------------------------------------------------------------------------


def test_apply_language_change_no_reload_is_noop():
    app = _stub_app("cohere")
    app._launch_language_reload_worker = MagicMock()
    app.transcription.stage_load_kwargs.return_value = ({"language": "fr"}, False)
    app._apply_dictation_language_change()
    app._launch_language_reload_worker.assert_not_called()
    app.transcription.switch_model.assert_not_called()
    assert app._pending_language_reload is None


def test_apply_language_change_idle_launches_worker_and_switches():
    app = _stub_app("canary")
    update_pref(language="de")
    app.transcription.stage_load_kwargs.return_value = ({"language": "de"}, True)
    switched = threading.Event()
    reloaded = threading.Event()

    def _switch(*args, **kwargs):
        switched.set()

    app.transcription.switch_model.side_effect = _switch
    app._load_model_background.side_effect = lambda *a, **k: reloaded.set()

    app._apply_dictation_language_change()
    assert switched.wait(timeout=2.0)
    assert reloaded.wait(timeout=2.0)
    deadline = time.time() + 2.0
    while app._language_reload_in_progress and time.time() < deadline:
        time.sleep(0.01)
    app.transcription.switch_model.assert_called_once_with(
        "canary", "cpu", language="de"
    )
    app.transcription.unload_model.assert_not_called()
    assert app._model_is_loaded is False
    assert app._load_state == LoadState.IDLE
    assert app._pending_language_reload is None


def test_busy_deferred_change_applies_via_main_loop_when_idle():
    app = _stub_app("canary")
    update_pref(language="uk")
    app.state.state = AppState.RECORDING
    app.transcription.stage_load_kwargs.return_value = ({"language": "uk"}, True)
    switched = threading.Event()
    reloaded = threading.Event()

    def _switch(*args, **kwargs):
        switched.set()

    app.transcription.switch_model.side_effect = _switch
    app._load_model_background.side_effect = lambda *a, **k: reloaded.set()

    app._apply_dictation_language_change()
    assert app._pending_language_reload == {"language": "uk"}
    app.transcription.switch_model.assert_not_called()

    # Still busy: pending must not apply.
    app._maybe_apply_pending_language()
    assert app._pending_language_reload == {"language": "uk"}

    app.state.state = AppState.IDLE
    app._maybe_apply_pending_language()
    assert switched.wait(timeout=2.0)
    assert reloaded.wait(timeout=2.0)
    assert app._pending_language_reload is None
    app.transcription.switch_model.assert_called_once_with(
        "canary", "cpu", language="uk"
    )


def test_set_dictation_language_validates_persists_and_logs_cohere_warning():
    app = _stub_app("cohere")
    app._apply_dictation_language_change = MagicMock()
    app._set_dictation_language("ru")
    assert load_user_prefs().language == "ru"
    app._apply_dictation_language_change.assert_called_once()
    app.tray.update_menu.assert_called()
    assert any(
        "Cohere" in str(call.args[0])
        for call in app.logger.warning.call_args_list
        if call.args
    )

    app._apply_dictation_language_change.reset_mock()
    app._set_dictation_language("xx")
    assert load_user_prefs().language == "ru"
    app._apply_dictation_language_change.assert_not_called()


def test_select_model_clears_pending_language_reload(monkeypatch):
    app = _stub_app("canary")
    app._pending_language_reload = {"language": "de"}
    app._language_reload_busy = lambda: False
    app._load_model_background = MagicMock()
    monkeypatch.setattr(main_module, "MODEL_REGISTRY", {"parakeet": object()})
    app._select_model("parakeet")
    assert app._pending_language_reload is None


# ---------------------------------------------------------------------------
# Startup / audio prefs
# ---------------------------------------------------------------------------


def test_apply_audio_prefs_to_capture_restores_source(monkeypatch):
    update_pref(input_source="system", system_audio_device_id=5)
    app = _stub_app()
    monkeypatch.setattr(
        main_module, "list_system_audio_devices", lambda: [(5, "Stereo Mix")]
    )
    app._apply_audio_prefs_to_capture()
    app.audio.configure_sources.assert_called_once_with("system", 5)


def test_apply_audio_prefs_clears_stale_system_device(monkeypatch):
    update_pref(input_source="mic+system", system_audio_device_id=99)
    app = _stub_app()
    monkeypatch.setattr(
        main_module, "list_system_audio_devices", lambda: [(5, "Stereo Mix")]
    )
    app._apply_audio_prefs_to_capture()
    app.audio.configure_sources.assert_called_once_with("mic+system", None)
    assert load_user_prefs().system_audio_device_id is None


def test_validate_startup_audio_prefs_clears_stale_and_warns_missing(monkeypatch):
    update_pref(input_source="system", system_audio_device_id=99)
    app = _stub_app()
    app.audio.source_mode = "system"
    app.audio.system_device_id = 99
    monkeypatch.setattr(main_module, "list_system_audio_devices", lambda: [])
    app._validate_startup_audio_prefs()
    app.audio.configure_sources.assert_called_once_with("system", None)
    assert load_user_prefs().system_audio_device_id is None
    assert any(
        "requires a system-audio" in str(call.args[0])
        for call in app.logger.warning.call_args_list
        if call.args
    )


def test_validate_startup_audio_prefs_keeps_valid_device(monkeypatch):
    update_pref(input_source="mic+system", system_audio_device_id=5)
    app = _stub_app()
    app.audio.source_mode = "mic+system"
    app.audio.system_device_id = 5
    monkeypatch.setattr(
        main_module, "list_system_audio_devices", lambda: [(5, "Stereo Mix")]
    )
    app._validate_startup_audio_prefs()
    app.audio.configure_sources.assert_not_called()
    assert load_user_prefs().system_audio_device_id == 5


def test_select_mic_none_updates_persistence():
    app = _stub_app()
    app._select_mic(None)
    app.audio.switch_device.assert_called_once_with(None)
    app._persist.assert_called_once_with("mic", "")
    assert load_user_prefs().preferred_mic_device_id is None


def test_audio_settings_setters_and_getters(monkeypatch):
    app = _stub_app()
    app.audio.system_device_id = None
    monkeypatch.setattr(
        main_module, "list_system_audio_devices", lambda: [(5, "Stereo Mix")]
    )
    app._set_audio_input_source("system")
    assert load_user_prefs().input_source == "system"
    app.audio.configure_sources.assert_called_with("system", None)
    assert app._get_audio_input_source() == "system"

    app.audio.configure_sources.side_effect = (
        lambda source, device_id: setattr(app.audio, "system_device_id", device_id)
    )
    app._set_audio_system_device(5)
    assert load_user_prefs().system_audio_device_id == 5
    app.audio.configure_sources.assert_called_with("system", 5)
    assert app._get_audio_system_device() == 5

    app.audio.device_id = 3
    assert app._get_audio_mic_device() == 3
    app._set_audio_mic_device(None)
    app.audio.switch_device.assert_called_with(None)
    assert load_user_prefs().preferred_mic_device_id is None

    app._set_audio_input_source("bogus")
    assert load_user_prefs().input_source == "system"


# ---------------------------------------------------------------------------
# Settings dialog wiring
# ---------------------------------------------------------------------------


def test_settings_dialog_includes_language_and_audio_sections(monkeypatch):
    import src.settings_dialog as settings_module

    app = _stub_app("parakeet")
    monkeypatch.setattr(main_module, "list_input_devices", lambda: [(1, "Mic")])
    monkeypatch.setattr(
        main_module,
        "list_system_audio_devices",
        lambda: [(5, "Stereo Mix")],
    )
    app._get_dictation_language = app.__class__._get_dictation_language.__get__(app)
    app._apply_dictation_language_change = MagicMock()
    app._apply_audio_prefs_to_capture = MagicMock()

    factory = MagicMock()
    monkeypatch.setattr(settings_module, "SettingsDialog", factory)
    monkeypatch.setattr(settings_module, "build_default_sections", lambda: [])

    app._show_settings_dialog_impl()
    sections = factory.call_args.kwargs["sections"]
    titles = [s.title for s in sections]
    assert "Dictation Language" in titles
    assert "Audio Input" in titles

    lang_section = next(s for s in sections if s.title == "Dictation Language")
    audio_section = next(s for s in sections if s.title == "Audio Input")
    assert len(audio_section.controls) == 3
    # Options were captured at dialog open.
    mic_opts = audio_section.controls[1]["options"]
    sys_opts = audio_section.controls[2]["options"]
    assert ("Mic", 1) in mic_opts
    assert ("Stereo Mix", 5) in sys_opts

    lang_section.controls[0]["on_change"]("de")
    assert load_user_prefs().language == "de"
    app._apply_dictation_language_change.assert_called_once()

    audio_section.controls[0]["on_change"]("mic+system")
    assert load_user_prefs().input_source == "mic+system"


# ---------------------------------------------------------------------------
# Source-aware microphone/system refresh
# ---------------------------------------------------------------------------


def test_refresh_validates_mic_and_system_for_mic_plus_system(monkeypatch):
    app = _stub_app()
    app.audio.source_mode = "mic+system"
    app.audio.device_id = 99
    app.audio.system_device_id = 99
    app._last_mics = None
    monkeypatch.setattr(
        main_module, "list_input_devices", lambda: [(0, "Mic")]
    )
    monkeypatch.setattr(
        main_module, "list_system_audio_devices", lambda: [(5, "Stereo Mix")]
    )
    app._refresh_microphones_if_changed()
    assert app.audio.device_id is None
    app.audio.configure_sources.assert_called_once_with("mic+system", None)
    assert load_user_prefs().preferred_mic_device_id is None
    assert load_user_prefs().system_audio_device_id is None
    app.tray.set_microphones.assert_called_once_with([(0, "Mic")], -1)


def test_refresh_system_only_leaves_mic_preference_untouched(monkeypatch):
    app = _stub_app()
    app.audio.source_mode = "system"
    app.audio.device_id = 99
    app.audio.system_device_id = 5
    app._last_mics = None
    monkeypatch.setattr(
        main_module, "list_input_devices", lambda: [(0, "Mic")]
    )
    monkeypatch.setattr(
        main_module, "list_system_audio_devices", lambda: [(5, "Stereo Mix")]
    )
    app._refresh_microphones_if_changed()
    # Mic preference is untouched, system device is valid.
    assert app.audio.device_id == 99
    app.audio.configure_sources.assert_not_called()
    app.tray.set_microphones.assert_called_once_with([(0, "Mic")], 99)


def test_refresh_system_only_clears_stale_and_warns_no_candidates(monkeypatch):
    app = _stub_app()
    app.audio.source_mode = "system"
    app.audio.device_id = None
    app.audio.system_device_id = 5
    app._last_mics = None
    monkeypatch.setattr(
        main_module, "list_input_devices", lambda: [(0, "Mic")]
    )
    monkeypatch.setattr(main_module, "list_system_audio_devices", lambda: [])
    app._refresh_microphones_if_changed()
    app.audio.configure_sources.assert_called_once_with("system", None)
    assert load_user_prefs().system_audio_device_id is None
    assert any(
        "no Stereo Mix" in str(call.args[0])
        for call in app.logger.warning.call_args_list
        if call.args
    )


# ---------------------------------------------------------------------------
# Reset preferences
# ---------------------------------------------------------------------------


def test_apply_prefs_after_reset_reapplies_audio_and_language():
    app = _stub_app()
    app._apply_audio_prefs_to_capture = MagicMock()
    app._apply_dictation_language_change = MagicMock()
    app._apply_prefs_after_reset()
    app._apply_audio_prefs_to_capture.assert_called_once()
    app._apply_dictation_language_change.assert_called_once()
