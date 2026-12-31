"""Tests for the Settings dialog (tkinter)."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.settings_dialog import (
    DICTATION_LANGUAGE_OPTIONS,
    INPUT_SOURCE_OPTIONS,
    SettingsDialog,
    SettingsSection,
    build_audio_input_section,
    build_default_sections,
    build_dictation_language_section,
)
from src.user_prefs import (
    UserPrefs,
    AutoupdatePrefs,
    UIPrefs,
    AudioPrefs,
    TranscriptionPrefs,
    load_user_prefs,
    reset_user_prefs,
    save_user_prefs,
)


@pytest.fixture
def tmp_prefs_dir(tmp_path, monkeypatch):
    """Force user_prefs to live in a tmp dir."""
    if os.name == "nt":
        monkeypatch.setenv("APPDATA", str(tmp_path))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return tmp_path / "speechrecognition"


# ---------------------------------------------------------------------------
# build_default_sections
# ---------------------------------------------------------------------------


class TestBuildDefaultSections:
    def test_returns_three_sections(self, tmp_prefs_dir):
        reset_user_prefs()
        sections = build_default_sections()
        assert len(sections) == 3
        titles = [s.title for s in sections]
        assert titles == ["General", "Transcription", "Updates"]
        assert "Audio" not in titles

    def test_uh_filter_control_reflects_prefs(self, tmp_prefs_dir):
        reset_user_prefs()
        # Disabled by default
        sections = build_default_sections()
        transcription = next(s for s in sections if s.title == "Transcription")
        uh_control = transcription.controls[0]
        assert uh_control["kind"] == "checkbox"
        assert uh_control["get_value"]() is False

        # Now enable it
        prefs = load_user_prefs()
        prefs.filter_filler_uh = True
        save_user_prefs(prefs)

        sections = build_default_sections()
        transcription = next(s for s in sections if s.title == "Transcription")
        uh_control = transcription.controls[0]
        assert uh_control["get_value"]() is True

    def test_autoupdate_control_reflects_prefs(self, tmp_prefs_dir):
        reset_user_prefs()
        prefs = load_user_prefs()
        prefs.autoupdate_enabled = True
        save_user_prefs(prefs)
        sections = build_default_sections()
        updates = next(s for s in sections if s.title == "Updates")
        assert updates.controls[0]["get_value"]() is True

    def test_general_section_has_floating_startup_and_level_meter(
        self, tmp_prefs_dir
    ):
        reset_user_prefs()
        sections = build_default_sections()
        general = next(s for s in sections if s.title == "General")
        labels = [c["label"] for c in general.controls]
        assert any("level meter" in label.lower() for label in labels)
        assert any("floating control window" in label.lower() for label in labels)
        assert any("load the model on startup" in label.lower() for label in labels)


def test_desktop_settings_updates_section_has_check_now_and_last_checked(
    tmp_prefs_dir, monkeypatch
):
    """Check for updates now / Last checked moved from the tray into the
    Settings dialog's Updates section."""
    import src.settings_dialog as module
    from src.main import Application

    reset_user_prefs()
    captured = {}

    def factory(*, sections, on_apply=None):
        captured["sections"] = sections
        dialog = MagicMock()
        dialog.is_open = False
        return dialog

    monkeypatch.setattr(module, "SettingsDialog", factory)
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.tray = MagicMock()
    app._settings_dialog = None
    app._check_for_updates_now = MagicMock()
    app._get_autoupdate_last_check = lambda: None

    app._show_settings_dialog_impl()

    updates = next(
        s for s in captured["sections"] if s.title == "Updates"
    )
    controls = updates.controls
    assert controls[0]["kind"] == "checkbox"
    assert controls[0]["label"] == "Automatically check for updates on launch"

    check_now = next(
        c for c in controls if c.get("label") == "Check for updates now"
    )
    assert check_now["kind"] == "button"
    assert callable(check_now["on_change"])
    check_now["on_change"]()
    app._check_for_updates_now.assert_called_once_with()

    last_checked = next(
        c for c in controls if c.get("label") == "Last checked:"
    )
    assert last_checked["kind"] == "label"
    assert last_checked["get_value"]() == "never"

    app._get_autoupdate_last_check = lambda: "2026-06-25T12:00:00Z"
    import datetime as _dt

    expected = (
        _dt.datetime.fromisoformat("2026-06-25T12:00:00+00:00")
        .astimezone()
        .strftime("%Y-%m-%d %H:%M")
    )
    assert last_checked["get_value"]() == expected

    # About section still shows the last update applied label.
    about = next(
        s for s in captured["sections"] if s.title == "About VoxNote"
    )
    applied = next(
        c for c in about.controls if c.get("label") == "Last update applied:"
    )
    assert applied["kind"] == "label"
    assert applied["get_value"]() == "never"


# ---------------------------------------------------------------------------
# SettingsSection dataclass
# ---------------------------------------------------------------------------


class TestSettingsSection:
    def test_constructs_with_required_fields(self):
        sec = SettingsSection(
            title="X",
            description="",
            controls=[{"kind": "label", "label": "foo", "get_value": lambda: "bar"}],
        )
        assert sec.title == "X"
        assert len(sec.controls) == 1


# ---------------------------------------------------------------------------
# SettingsDialog construction
# ---------------------------------------------------------------------------


class TestSettingsDialogSmoke:
    """Smoke tests: don't actually run mainloop (no display)."""

    def test_constructs(self, tmp_prefs_dir):
        sections = build_default_sections()
        dialog = SettingsDialog(sections=sections)
        assert dialog.sections == sections
        assert dialog._root is None

    def test_accepts_optional_on_apply(self, tmp_prefs_dir):
        called = {"n": 0}

        def _on_apply(_changes: dict) -> None:
            called["n"] += 1

        dialog = SettingsDialog(
            sections=[],
            on_apply=_on_apply,
        )
        assert dialog.on_apply is _on_apply


# ---------------------------------------------------------------------------
# Toggle callback persistence
# ---------------------------------------------------------------------------


class TestToggleCallbackPersistence:
    """The checkboxes in the dialog persist via update_pref. We can't
    actually click a Tk checkbox in CI, so we verify the callback the
    dialog would call does the right thing."""

    def test_uh_toggle_callback_persists(self, tmp_prefs_dir):
        reset_user_prefs()
        sections = build_default_sections()
        transcription = next(s for s in sections if s.title == "Transcription")
        uh_control = transcription.controls[0]
        callback = uh_control["on_change"]

        callback(True)
        reloaded = load_user_prefs()
        assert reloaded.filter_filler_uh is True

        callback(False)
        reloaded = load_user_prefs()
        assert reloaded.filter_filler_uh is False

    def test_autoupdate_toggle_callback_persists(self, tmp_prefs_dir):
        reset_user_prefs()
        sections = build_default_sections()
        updates = next(s for s in sections if s.title == "Updates")
        callback = updates.controls[0]["on_change"]

        callback(True)
        assert load_user_prefs().autoupdate_enabled is True

    def test_invalid_toggle_value_is_coerced(self, tmp_prefs_dir):
        """Non-bool values are coerced to bool by update_pref."""
        reset_user_prefs()
        sections = build_default_sections()
        uh = next(
            c
            for s in sections if s.title == "Transcription"
            for c in s.controls
        )
        uh["on_change"](1)
        # 1 coerces to True
        assert load_user_prefs().filter_filler_uh is True


@pytest.fixture
def fake_root(monkeypatch):
    """Never create real Tk windows or touch the user's focused desktop."""
    import src.settings_dialog as module

    root = MagicMock()
    root.winfo_exists.return_value = True
    root.destroy.side_effect = lambda: setattr(root.winfo_exists, "return_value", False)
    factory = MagicMock(return_value=root)
    monkeypatch.setattr(module.tk, "Tk", factory)
    monkeypatch.setattr(SettingsDialog, "_build", lambda self, root: None)
    return root, factory


def test_modeless_settings_stays_open_without_five_second_close_timer(fake_root):
    root, factory = fake_root
    dialog = SettingsDialog([])
    dialog.show(block=False)
    for _ in range(20):  # desktop pump ticks well beyond the old 5 s lifetime
        dialog.pump_once()
    assert dialog.is_open
    root.after.assert_not_called()
    root.mainloop.assert_not_called()
    root.destroy.assert_not_called()
    dialog.show(block=False)
    factory.assert_called_once()  # reopen action focuses, not another Tk root
    dialog.close()
    dialog.close()
    root.destroy.assert_called_once()
    assert not dialog.is_open


def test_window_manager_close_ends_settings_only(fake_root):
    root, _ = fake_root
    dialog = SettingsDialog([])
    dialog.show(block=False)
    root.protocol.assert_called_once_with("WM_DELETE_WINDOW", dialog.close)
    root.protocol.call_args.args[1]()
    assert dialog._root is None


def test_blocking_standalone_dialog_has_no_auto_close(fake_root):
    root, _ = fake_root
    dialog = SettingsDialog([])
    dialog.show()
    root.mainloop.assert_called_once()
    root.after.assert_not_called()
    root.destroy.assert_called_once()
    assert dialog._root is None


def test_settings_build_failure_cleans_up_root(fake_root, monkeypatch):
    root, _ = fake_root
    monkeypatch.setattr(SettingsDialog, "_build", MagicMock(side_effect=RuntimeError("build failed")))
    dialog = SettingsDialog([])
    dialog.show(block=False)
    root.destroy.assert_called_once()
    assert dialog._root is None


def test_checkbox_variable_belongs_to_settings_parent_not_default_tk_root(monkeypatch):
    import src.settings_dialog as module

    parent = MagicMock()
    variable = MagicMock()
    variable.get.return_value = True
    make_variable = MagicMock(return_value=variable)
    checkbox = MagicMock()
    monkeypatch.setattr(module.tk, "BooleanVar", make_variable)
    monkeypatch.setattr(module.ttk, "Frame", MagicMock())
    monkeypatch.setattr(module.ttk, "Checkbutton", checkbox)
    change = MagicMock()
    dialog = SettingsDialog([])
    dialog._render_control(parent, {
        "kind": "checkbox", "get_value": lambda: True, "on_change": change,
    })
    make_variable.assert_called_once_with(master=parent, value=True)
    checkbox.call_args.kwargs["command"]()
    change.assert_called_once_with(True)


def test_desktop_opens_modeless_and_focuses_existing_settings(monkeypatch):
    import src.settings_dialog as module
    from src.main import Application

    dialog = MagicMock()
    dialog.is_open = True
    factory = MagicMock(return_value=dialog)
    monkeypatch.setattr(module, "SettingsDialog", factory)
    monkeypatch.setattr(module, "build_default_sections", lambda: [])
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.tray = MagicMock()
    app._show_settings_dialog_impl()
    dialog.show.assert_called_once_with(block=False)
    app._show_settings_dialog_impl()
    dialog.focus.assert_called_once()
    factory.assert_called_once()
    app._pump_settings_dialog()
    dialog.pump_once.assert_called_once()
    dialog.is_open = False
    app._pump_settings_dialog()
    assert app._settings_dialog is None


def test_settings_pump_error_does_not_crash_desktop_loop():
    from src.main import Application

    app = Application.__new__(Application)
    app.logger = MagicMock()
    app._settings_dialog = dialog = MagicMock()
    dialog.pump_once.side_effect = RuntimeError("Tk update failed")
    app._pump_settings_dialog()
    dialog.close.assert_called_once()
    assert app._settings_dialog is None

def test_refresh_values_reflects_state_changed_outside_the_dialog(monkeypatch):
    """Closing the island from its X must update an open Settings dialog."""
    import src.settings_dialog as module

    parent = MagicMock()
    variable = MagicMock()
    monkeypatch.setattr(module.tk, "BooleanVar", MagicMock(return_value=variable))
    monkeypatch.setattr(module.ttk, "Frame", MagicMock())
    monkeypatch.setattr(module.ttk, "Checkbutton", MagicMock())

    state = {"on": True}
    dialog = SettingsDialog([])
    dialog._render_control(parent, {
        "kind": "checkbox", "get_value": lambda: state["on"], "on_change": lambda v: None,
    })
    assert dialog._bound_controls  # bound for refresh

    state["on"] = False          # the floating window was closed behind the dialog
    dialog.refresh_values()
    variable.set.assert_called_with(False)
    state["on"] = True
    dialog.refresh_values()
    variable.set.assert_called_with(True)


def test_closing_the_floating_window_refreshes_the_open_settings_dialog():
    from src.main import Application

    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.tray = MagicMock()
    app._floating_visible = False
    app._floating_controller = None
    dialog = MagicMock()
    dialog.is_open = True
    app._settings_dialog = dialog
    app._refresh_settings_values()
    dialog.refresh_values.assert_called_once()


def test_stale_floating_flag_reopens_instead_of_hiding_nothing(monkeypatch):
    """A dead window behind a True flag must not turn the toggle into a no-op."""
    from src.main import Application

    app = Application.__new__(Application)
    app.logger = MagicMock()
    app._floating_visible = True
    app._floating_controller = MagicMock()
    app._floating_controller._window._root = None   # dead window
    app._hide_floating_window = MagicMock()
    app._open_floating_window = MagicMock()

    app._show_floating_window()

    app._open_floating_window.assert_called_once()
    app._hide_floating_window.assert_not_called()
    assert app._floating_visible is False


def test_visibility_flag_requires_a_live_window():
    from src.main import Application

    app = Application.__new__(Application)
    app._floating_visible = True
    app._floating_controller = MagicMock()
    app._floating_controller._window._root = None
    assert app._is_floating_visible() is False

    app._floating_controller._window._root = object()
    assert app._is_floating_visible() is True


# ---------------------------------------------------------------------------
# Select control + section builders
# ---------------------------------------------------------------------------


class TestSelectControl:
    def test_select_renders_label_maps_current_and_calls_back(self, monkeypatch):
        import src.settings_dialog as module

        parent = MagicMock()
        variable = MagicMock()
        variable.get.return_value = "German"
        make_var = MagicMock(return_value=variable)
        combo = MagicMock()
        make_combo = MagicMock(return_value=combo)
        monkeypatch.setattr(module.tk, "StringVar", make_var)
        monkeypatch.setattr(module.ttk, "Frame", MagicMock())
        monkeypatch.setattr(module.ttk, "Label", MagicMock())
        monkeypatch.setattr(module.ttk, "Combobox", make_combo)

        changed = MagicMock()
        dialog = SettingsDialog([])
        dialog._render_control(
            parent,
            {
                "kind": "select",
                "label": "Language",
                "options": [
                    ("Auto (model detects)", "auto"),
                    ("English", "en"),
                    ("German", "de"),
                ],
                "get_value": lambda: "en",
                "on_change": changed,
            },
        )
        make_var.assert_called_once_with(master=parent, value="English")
        kwargs = make_combo.call_args.kwargs
        assert kwargs["values"] == ["Auto (model detects)", "English", "German"]
        assert kwargs["state"] == "readonly"
        assert kwargs["textvariable"] is variable
        handler = combo.bind.call_args.args[1]
        handler(None)
        changed.assert_called_once_with("de")

    def test_select_accepts_dict_options_and_disabled_placeholder(self, monkeypatch):
        import src.settings_dialog as module

        parent = MagicMock()
        variable = MagicMock(get=MagicMock(return_value="(none detected)"))
        monkeypatch.setattr(module.tk, "StringVar", MagicMock(return_value=variable))
        monkeypatch.setattr(module.ttk, "Frame", MagicMock())
        monkeypatch.setattr(module.ttk, "Label", MagicMock())
        combo = MagicMock()
        make_combo = MagicMock(return_value=combo)
        monkeypatch.setattr(module.ttk, "Combobox", make_combo)

        changed = MagicMock()
        dialog = SettingsDialog([])
        dialog._render_control(
            parent,
            {
                "kind": "select",
                "label": "Mic",
                "options": [
                    {"label": "Default", "value": None},
                    {"label": "USB", "value": 2},
                ],
                "get_value": lambda: 2,
                "on_change": changed,
            },
        )
        kwargs = make_combo.call_args.kwargs
        assert kwargs["values"] == ["Default", "USB"]
        assert kwargs["state"] == "readonly"
        combo.bind.call_args.args[1](None)
        changed.assert_called_once_with(2)

        dialog._render_control(
            parent,
            {
                "kind": "select",
                "label": "System audio",
                "options": [("(none detected)", None)],
                "get_value": lambda: None,
                "on_change": changed,
                "disabled": True,
            },
        )
        assert make_combo.call_args.kwargs["state"] == "disabled"
        combo.bind.assert_called_once()

    def test_refresh_values_bools_checkbox_and_maps_select_label(self, monkeypatch):
        import src.settings_dialog as module

        parent = MagicMock()
        bool_var = MagicMock()
        str_var = MagicMock()
        bool_maker = MagicMock(return_value=bool_var)
        str_maker = MagicMock(return_value=str_var)
        monkeypatch.setattr(module.tk, "BooleanVar", bool_maker)
        monkeypatch.setattr(module.tk, "StringVar", str_maker)
        monkeypatch.setattr(module.ttk, "Frame", MagicMock())
        monkeypatch.setattr(module.ttk, "Label", MagicMock())
        monkeypatch.setattr(module.ttk, "Checkbutton", MagicMock())
        monkeypatch.setattr(module.ttk, "Combobox", MagicMock())

        state = {"on": True, "lang": "en"}
        dialog = SettingsDialog([])
        dialog._render_control(
            parent,
            {
                "kind": "checkbox",
                "label": "On",
                "get_value": lambda: state["on"],
                "on_change": lambda v: None,
            },
        )
        dialog._render_control(
            parent,
            {
                "kind": "select",
                "label": "Language",
                "options": [
                    ("Auto (model detects)", "auto"),
                    ("English", "en"),
                    ("German", "de"),
                ],
                "get_value": lambda: state["lang"],
                "on_change": lambda v: None,
            },
        )
        bool_var.set.reset_mock()
        str_var.set.reset_mock()

        state["on"] = 0
        state["lang"] = "de"
        dialog.refresh_values()
        bool_var.set.assert_called_with(False)
        str_var.set.assert_called_with("German")
        # Select must never be bool-coerced to True.
        assert str_var.set.call_args.args[0] != True  # noqa: E712


class TestAppWiredSectionBuilders:
    def test_dictation_language_section_shape(self):
        changed = MagicMock()
        section = build_dictation_language_section(lambda: "auto", changed)
        assert section.title == "Dictation Language"
        control = section.controls[0]
        assert control["kind"] == "select"
        assert control["options"] == DICTATION_LANGUAGE_OPTIONS
        assert control["options"] == [
            ("Auto (model detects)", "auto"),
            ("English", "en"),
            ("German", "de"),
            ("Russian", "ru"),
            ("Ukrainian", "uk"),
        ]
        assert callable(control.get("get_value"))
        assert control["get_value"]() == "auto"
        assert control["on_change"] is changed
        for expected in ("Parakeet", "Canary", "Cohere", "API Endpoint"):
            assert expected in section.description

    def test_dictation_language_section_note(self):
        section = build_dictation_language_section(
            lambda: "en", lambda v: None, note="Extra note here."
        )
        assert "Extra note here." in section.description

    def test_audio_input_section_controls_and_options(self):
        calls = {"source": MagicMock(), "mic": MagicMock(), "system": MagicMock()}
        section = build_audio_input_section(
            get_source=lambda: "mic",
            on_source_change=calls["source"],
            get_mic=lambda: 2,
            on_mic_change=calls["mic"],
            mic_options=[(2, "Yeti"), (5, "USB Mic")],
            get_system=lambda: None,
            on_system_change=calls["system"],
            system_options=[(None, "Default loopback"), (9, "Stereo Mix")],
        )
        assert section.title == "Audio Input"
        assert "Stereo Mix" in section.description
        assert "VB-Cable" in section.description
        assert len(section.controls) == 3

        source, mic, system = section.controls
        assert source["options"] == INPUT_SOURCE_OPTIONS
        assert source["options"] == [
            ("Microphone only", "mic"),
            ("System audio only", "system"),
            ("Microphone + system audio", "mic+system"),
        ]
        assert source["get_value"] is not None
        assert source["get_value"]() == "mic"
        assert source["on_change"] is calls["source"]

        # (device_id, label) input becomes (label, value); "(default)" prepended.
        assert mic["options"] == [
            ("(default)", None),
            ("Yeti", 2),
            ("USB Mic", 5),
        ]
        assert mic["get_value"]() == 2
        assert mic["on_change"] is calls["mic"]
        assert not mic.get("disabled")

        # Explicit None entry is preserved without duplicate "(default)".
        assert system["options"] == [
            ("Default loopback", None),
            ("Stereo Mix", 9),
        ]
        assert callable(system.get("get_value"))
        assert system["get_value"]() is None
        assert not system.get("disabled")

    def test_audio_input_section_empty_option_lists_are_disabled_placeholders(self):
        changed = MagicMock()
        section = build_audio_input_section(
            get_source=lambda: "system",
            on_source_change=changed,
            get_mic=lambda: None,
            on_mic_change=changed,
            mic_options=[],
            get_system=lambda: None,
            on_system_change=changed,
            system_options=[],
        )
        _source, mic, system = section.controls
        for control in (mic, system):
            assert control["options"] == [("(none detected)", None)]
            assert control["disabled"] is True

    def test_audio_input_section_note(self):
        section = build_audio_input_section(
            get_source=lambda: "mic",
            on_source_change=lambda v: None,
            get_mic=lambda: None,
            on_mic_change=lambda v: None,
            mic_options=[],
            get_system=lambda: None,
            on_system_change=lambda v: None,
            system_options=[],
            note="Custom audio note.",
        )
        assert "Custom audio note." in section.description

# ---------------------------------------------------------------------------
# Remote Host endpoint validation (HTTPS only)
# ---------------------------------------------------------------------------


class TestRemoteEndpointSection:
    def test_section_description_mentions_https_only(self):
        from src.settings_dialog import build_api_endpoint_section

        section = build_api_endpoint_section(
            lambda: ("https://192.0.2.9", 9000, []),
            lambda url, port, fallbacks: (url, port, fallbacks),
        )
        assert "https" in section.description.lower()
        assert "http://" in section.description
        assert "re-pair" in section.description.lower()

    def test_validate_endpoint_input_accepts_https_and_bare_host(self):
        from src.settings_dialog import _validate_endpoint_input

        assert _validate_endpoint_input("192.0.2.9", "9000") == (
            "https://192.0.2.9",
            9000,
        )
        assert _validate_endpoint_input(
            "https://host.example:9443", "9000"
        ) == ("https://host.example:9443", 9000)

    def test_validate_endpoint_input_rejects_http(self):
        from src.settings_dialog import _validate_endpoint_input

        with pytest.raises(ValueError) as exc_info:
            _validate_endpoint_input("http://192.0.2.9", "9000")
        message = str(exc_info.value).lower()
        assert "https" in message
        assert "re-pair" in message

    def test_validate_endpoint_input_rejects_bad_port(self):
        from src.settings_dialog import _validate_endpoint_input

        with pytest.raises(ValueError, match="Port must be"):
            _validate_endpoint_input("https://host", "abc")
        with pytest.raises(ValueError, match="between 1 and 65535"):
            _validate_endpoint_input("https://host", "70000")
