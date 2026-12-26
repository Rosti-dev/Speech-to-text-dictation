"""Tests for workstream W6: src/main.py macOS integration.

Covers:
- optional-model availability probe (NeMo-less hosts hide parakeet/canary)
- disconnect fallback and _select_model fallback skip unselectable models
- macOS hotkey registration failure prompts + continues (Windows still exits)
- archive folder opener goes through platform_support.open_path
- pairing-code labels use platform_support.default_monospace_font
- system-audio device id validation accepts live input ids
- OS-aware missing-system-audio messages mention BlackHole on macOS
"""

from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import src.main as main_module
import src.platform_support as platform_support
from src.main import Application
from src.state import AppState
from src.user_prefs import reset_user_prefs


def _current_hotkey_module():
    """Resolve the live ``src.hotkey`` module.

    Some test modules pop/reimport ``src.hotkey`` (to inject a stub
    ``keyboard`` module); production does ``from src import hotkey`` lazily,
    so resolve the current module at test time too.
    """
    return importlib.import_module("src.hotkey")


@pytest.fixture(autouse=True)
def _clean_prefs():
    reset_user_prefs()
    yield
    reset_user_prefs()


# ---------------------------------------------------------------------------
# 1a. Optional-model availability (NeMo / moondream)
# ---------------------------------------------------------------------------


def test_unavailable_optional_models_hides_nemo_models_when_nemo_missing():
    nemo_models = {"parakeet", "parakeet_speakers", "canary"}

    def fake_find_spec(name):
        # nemo missing, moondream present
        return object() if name == "moondream" else None

    result = main_module._unavailable_optional_models(find_spec=fake_find_spec)
    assert nemo_models <= result
    assert "parakeet_redux" not in result
    # transformers-backed models stay available
    assert not ({"qwen", "granite", "cohere", "api_endpoint"} & result)


def test_unavailable_optional_models_keeps_nemo_models_when_present():
    def fake_find_spec(name):
        return object() if name == "nemo" else None

    result = main_module._unavailable_optional_models(find_spec=fake_find_spec)
    assert not ({"parakeet", "parakeet_speakers", "canary"} & result)
    assert "parakeet_redux" in result


def test_unavailable_optional_models_empty_when_both_runtimes_present():
    assert (
        main_module._unavailable_optional_models(lambda _name: object())
        == frozenset()
    )


def test_unavailable_optional_models_probe_exception_is_missing():
    def fake_find_spec(name):
        if name == "nemo":
            raise ImportError("half-installed nemo")
        return object()

    result = main_module._unavailable_optional_models(find_spec=fake_find_spec)
    assert {"parakeet", "parakeet_speakers", "canary"} <= result


# ---------------------------------------------------------------------------
# 1b. Disconnect candidate filter
# ---------------------------------------------------------------------------


def _stub_disconnect_app(monkeypatch, tmp_path):
    monkeypatch.setattr(main_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(main_module, "clear_host_pin", lambda _root: None)
    app = Application.__new__(Application)
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            active="api_endpoint",
            api_endpoint=SimpleNamespace(
                token="test-token", url="https://1.2.3.4", port=9000
            ),
            device="auto",
            parakeet=SimpleNamespace(
                chunk_seconds=10.0, chunk_overlap_seconds=1.0
            ),
        )
    )
    app.logger = MagicMock()
    app.tray = MagicMock()
    app.state = SimpleNamespace(state=AppState.IDLE)
    app._select_model = MagicMock()
    app._update_tray_state = MagicMock()
    return app


def _set_disconnect_registry(monkeypatch):
    import src.models.base as models_base

    monkeypatch.setattr(
        models_base,
        "MODEL_REGISTRY",
        {name: object() for name in (
            "parakeet",
            "moonshine",
            "qwen",
            "canary",
            "granite",
            "cohere",
            "api_endpoint",
        )},
    )


def test_disconnect_skips_unavailable_and_broken_models_picks_qwen(
    monkeypatch, tmp_path
):
    _set_disconnect_registry(monkeypatch)
    monkeypatch.setattr(
        main_module,
        "_NOT_SELECTABLE",
        frozenset(
            {
                "parakeet",
                "parakeet_speakers",
                "canary",
                "moonshine",
                "parakeet_redux",
            }
        ),
    )
    app = _stub_disconnect_app(monkeypatch, tmp_path)
    app._disconnect_from_host()
    app._select_model.assert_called_once_with("qwen")


def test_disconnect_prefers_parakeet_when_selectable(monkeypatch, tmp_path):
    _set_disconnect_registry(monkeypatch)
    monkeypatch.setattr(
        main_module, "_NOT_SELECTABLE", frozenset({"moonshine"})
    )
    app = _stub_disconnect_app(monkeypatch, tmp_path)
    app._disconnect_from_host()
    app._select_model.assert_called_once_with("parakeet")


# ---------------------------------------------------------------------------
# 1c. _select_model fallback for unavailable / broken models
# ---------------------------------------------------------------------------


def _stub_select_app():
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.state = SimpleNamespace(state=AppState.IDLE)
    app.transcription = MagicMock()
    app.tray = MagicMock()
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            active="parakeet",
            device="cpu",
            parakeet=SimpleNamespace(
                chunk_seconds=10.0, chunk_overlap_seconds=1.0
            ),
        )
    )
    app._set_load_state = MagicMock()
    app._load_model_background = MagicMock()
    app._update_tray_state = MagicMock()
    app._persist = MagicMock()
    app._client_is_connecting = False
    app._model_is_loaded = True
    app._pending_language_reload = None
    app._current_requested_language = MagicMock(return_value="auto")
    return app


def test_select_model_unavailable_falls_back(monkeypatch):
    app = _stub_select_app()
    monkeypatch.setattr(
        main_module,
        "MODEL_REGISTRY",
        {
            "parakeet": object(),
            "parakeet_speakers": object(),
            "qwen": object(),
            "canary": object(),
            "moonshine": object(),
        },
    )
    monkeypatch.setattr(
        main_module,
        "_UNAVAILABLE_MODELS",
        frozenset({"parakeet", "parakeet_speakers", "canary"}),
    )
    monkeypatch.setattr(main_module, "_BROKEN_MODELS", frozenset({"moonshine"}))
    persisted = []
    monkeypatch.setattr(
        main_module, "update_user_pref", lambda **kw: persisted.append(kw)
    )

    app._select_model("parakeet")

    app.transcription.switch_model.assert_called_once()
    assert app.transcription.switch_model.call_args.args[0] == "qwen"
    assert app.config.model.active == "qwen"
    app._load_model_background.assert_called_once()
    assert {"active_model": "qwen"} in persisted
    assert any(
        "not selectable" in str(call.args[0])
        for call in app.logger.warning.call_args_list
    )


def test_select_model_broken_falls_back_to_parakeet(monkeypatch):
    app = _stub_select_app()
    monkeypatch.setattr(
        main_module,
        "MODEL_REGISTRY",
        {"parakeet": object(), "qwen": object(), "moonshine": object()},
    )
    monkeypatch.setattr(main_module, "_UNAVAILABLE_MODELS", frozenset())
    monkeypatch.setattr(main_module, "_BROKEN_MODELS", frozenset({"moonshine"}))
    monkeypatch.setattr(main_module, "update_user_pref", lambda **_kw: None)

    app._select_model("moonshine")

    app.transcription.switch_model.assert_called_once()
    assert app.transcription.switch_model.call_args.args[0] == "parakeet"
    assert app.config.model.active == "parakeet"


def test_select_model_unavailable_without_fallback_does_not_load(monkeypatch):
    app = _stub_select_app()
    monkeypatch.setattr(
        main_module, "MODEL_REGISTRY", {"parakeet": object()}
    )
    monkeypatch.setattr(
        main_module, "_UNAVAILABLE_MODELS", frozenset({"parakeet"})
    )
    monkeypatch.setattr(main_module, "_BROKEN_MODELS", frozenset())

    app._select_model("parakeet")

    app.transcription.switch_model.assert_not_called()
    app._load_model_background.assert_not_called()


# ---------------------------------------------------------------------------
# 2. macOS hotkey registration failure helper
# ---------------------------------------------------------------------------


def _stub_hotkey_app(register_results):
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app._on_hotkey = MagicMock()
    app._on_ptt_press = MagicMock()
    app._on_ptt_release = MagicMock()
    app.hotkey = MagicMock()
    app.hotkey.register.side_effect = register_results
    app._show_pairing_error_dialog = MagicMock()
    return app


def test_hotkey_failure_on_darwin_continues_and_shows_guidance(monkeypatch):
    hotkey_module = _current_hotkey_module()
    monkeypatch.setattr(main_module.sys, "platform", "darwin")
    acc = MagicMock(return_value=False)
    inp = MagicMock(return_value=False)
    hint = MagicMock(return_value="grant Accessibility")
    monkeypatch.setattr(hotkey_module, "ensure_accessibility", acc)
    monkeypatch.setattr(hotkey_module, "ensure_input_monitoring", inp)
    monkeypatch.setattr(hotkey_module, "permission_hint", hint)
    app = _stub_hotkey_app([False, False])

    continued = app._register_hotkeys_or_handle_failure()

    assert continued is True
    assert app.hotkey.register.call_count == 2
    acc.assert_called_once_with(prompt=True)
    inp.assert_called_once_with(prompt=True)
    app._show_pairing_error_dialog.assert_called_once()
    kwargs = app._show_pairing_error_dialog.call_args.kwargs
    assert kwargs["title"] == "Hotkeys"
    assert "Global hotkeys are not active" in kwargs["heading"]
    assert "Accessibility" in kwargs["body"]
    assert "Input Monitoring" in kwargs["body"]
    assert "System Settings" in kwargs["body"]


def test_hotkey_failure_on_darwin_retries_after_permission_prompt(monkeypatch):
    hotkey_module = _current_hotkey_module()
    monkeypatch.setattr(main_module.sys, "platform", "darwin")
    acc = MagicMock(return_value=True)
    inp = MagicMock(return_value=False)
    monkeypatch.setattr(hotkey_module, "ensure_accessibility", acc)
    monkeypatch.setattr(hotkey_module, "ensure_input_monitoring", inp)
    monkeypatch.setattr(hotkey_module, "permission_hint", lambda: "hint")
    app = _stub_hotkey_app([False, True])

    assert app._register_hotkeys_or_handle_failure() is True
    assert app.hotkey.register.call_count == 2
    app._show_pairing_error_dialog.assert_not_called()


def test_hotkey_failure_on_windows_stops_startup(monkeypatch):
    hotkey_module = _current_hotkey_module()
    monkeypatch.setattr(main_module.sys, "platform", "win32")
    monkeypatch.setattr(hotkey_module, "IS_DARWIN", False)
    acc = MagicMock()
    inp = MagicMock()
    monkeypatch.setattr(hotkey_module, "ensure_accessibility", acc)
    monkeypatch.setattr(hotkey_module, "ensure_input_monitoring", inp)
    app = _stub_hotkey_app([False])

    assert app._register_hotkeys_or_handle_failure() is False
    app.hotkey.register.assert_called_once()
    acc.assert_not_called()
    inp.assert_not_called()
    app._show_pairing_error_dialog.assert_not_called()
    app.logger.error.assert_any_call("Failed to register hotkey, exiting")


# ---------------------------------------------------------------------------
# 3. Archive folder opener uses platform_support.open_path
# ---------------------------------------------------------------------------


def test_archive_open_folder_uses_platform_open_path(monkeypatch, tmp_path):
    import src.settings_dialog as settings_module

    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.tray = MagicMock()
    factory = MagicMock()
    monkeypatch.setattr(settings_module, "SettingsDialog", factory)
    monkeypatch.setattr(settings_module, "build_default_sections", lambda: [])
    app._show_settings_dialog_impl()
    section = next(
        s
        for s in factory.call_args.kwargs["sections"]
        if s.title == "Recording Archive"
    )
    open_btn = section.controls[5]
    target = tmp_path / "recordings_open"
    monkeypatch.setattr(
        main_module.recording_archive, "get_archive_dir", lambda: target
    )
    calls = []
    monkeypatch.setattr(
        platform_support, "open_path", lambda p: calls.append(p) or True
    )

    open_btn["on_change"]()

    assert target.is_dir()
    assert calls == [target]


# ---------------------------------------------------------------------------
# 4. Pairing code labels use default_monospace_font
# ---------------------------------------------------------------------------


def test_main_uses_platform_monospace_font_for_pairing_codes():
    source = Path(main_module.__file__).read_text(encoding="utf-8")
    ui_source = (
        Path(main_module.__file__).parent / "pairing_mode_ui.py"
    ).read_text(encoding="utf-8")
    assert '"Consolas"' not in source
    assert '"Consolas"' not in ui_source
    # The desktop "Connect to Host" dialog still renders its code in
    # main.py; the host window + request popup live in pairing_mode_ui.py.
    assert source.count('font=(default_monospace_font(), 24, "bold")') == 1
    assert (
        source.count(
            "from src.platform_support import default_monospace_font"
        )
        == 1
    )
    assert ui_source.count("default_monospace_font()") == 2
    assert ui_source.count(', 24, "bold")') == 2


# ---------------------------------------------------------------------------
# 5. OS-aware system-audio messages / device validation
# ---------------------------------------------------------------------------


def test_system_audio_missing_message_darwin_mentions_blackhole():
    from src.audio.capture import system_audio_missing_message

    mac_msg = system_audio_missing_message("darwin")
    assert "BlackHole" in mac_msg
    assert "Loopback" in mac_msg
    assert "Aggregate" in mac_msg
    assert "Stereo Mix" not in mac_msg

    win_msg = system_audio_missing_message("win32")
    assert "Stereo Mix" in win_msg
    assert "VB-Audio Virtual Cable" in win_msg
    assert "BlackHole" not in win_msg


def test_system_audio_loopback_hint_is_os_aware(monkeypatch):
    monkeypatch.setattr(main_module.sys, "platform", "darwin")
    assert "BlackHole" in main_module._system_audio_loopback_hint()
    monkeypatch.setattr(main_module.sys, "platform", "win32")
    assert "Stereo Mix" in main_module._system_audio_loopback_hint()
    assert "VB-Cable" in main_module._system_audio_loopback_hint()


def test_validate_startup_warning_mentions_blackhole_on_darwin(monkeypatch):
    monkeypatch.setattr(main_module.sys, "platform", "darwin")
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.audio = MagicMock()
    app.audio.source_mode = "system"
    app.audio.system_device_id = None
    monkeypatch.setattr(
        main_module, "list_system_audio_devices", lambda: []
    )

    app._validate_startup_audio_prefs()

    warnings = " ".join(
        str(call.args) for call in app.logger.warning.call_args_list
    )
    assert "BlackHole" in warnings


def test_is_valid_system_audio_device_id_accepts_system_or_input_ids(monkeypatch):
    monkeypatch.setattr(
        main_module,
        "list_input_devices",
        lambda: [(7, "BlackHole 2ch"), (3, "Built-in Microphone")],
    )
    assert main_module._is_valid_system_audio_device_id(5, [(5, "Stereo Mix")])
    assert main_module._is_valid_system_audio_device_id(7, [(5, "Stereo Mix")])
    assert main_module._is_valid_system_audio_device_id(3, [])
    assert not main_module._is_valid_system_audio_device_id(99, [(5, "Stereo Mix")])
    assert not main_module._is_valid_system_audio_device_id(None, [(5, "Stereo Mix")])
    assert not main_module._is_valid_system_audio_device_id("bogus", [])


def test_is_valid_system_audio_device_id_handles_listing_failure(monkeypatch):
    def _boom():
        raise RuntimeError("no audio backend")

    monkeypatch.setattr(main_module, "list_input_devices", _boom)
    assert main_module._is_valid_system_audio_device_id(5, [(5, "Stereo Mix")])
    assert not main_module._is_valid_system_audio_device_id(6, [(5, "Stereo Mix")])


def test_validate_startup_keeps_explicit_input_device_id(monkeypatch):
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.audio = MagicMock()
    app.audio.source_mode = "system"
    app.audio.system_device_id = 7
    monkeypatch.setattr(
        main_module, "list_system_audio_devices", lambda: []
    )
    monkeypatch.setattr(
        main_module, "list_input_devices", lambda: [(7, "Loopback")]
    )

    app._validate_startup_audio_prefs()

    app.audio.configure_sources.assert_not_called()
