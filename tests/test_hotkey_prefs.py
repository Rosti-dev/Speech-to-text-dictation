"""Tests for dynamic hotkey preferences (src/hotkey_prefs.py) and main wiring."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src import hotkey_prefs as hp


def _config(combo="ctrl+alt+f9", combo2="", combo3="", ptt=None):
    return SimpleNamespace(
        combo=combo, combo2=combo2, combo3=combo3, ptt_combo=ptt
    )


def _always_valid(_combo):
    return None


def _phantom_gt(combo):
    if _combo_trigger(combo) == ">":
        return (
            "This key combination cannot be registered on this keyboard "
            "layout; choose another key."
        )
    return None


def _combo_trigger(combo):
    parts = [p.strip().lower() for p in str(combo).split("+") if p.strip()]
    return parts[-1] if parts else ""


# ---------------------------------------------------------------------------
# Encoding / decoding
# ---------------------------------------------------------------------------


def test_encode_decode_roundtrip():
    payload = hp.encode_entries(["ctrl+alt+f9", "f13", "ctrl+shift+y"], "ctrl+space")
    data = json.loads(payload)
    assert data == {
        "version": 1,
        "toggles": ["ctrl+alt+f9", "f13", "ctrl+shift+y"],
        "ptt": "ctrl+space",
    }
    assert hp.decode_entries(payload) == (
        ["ctrl+alt+f9", "f13", "ctrl+shift+y"],
        "ctrl+space",
    )


def test_encode_drops_empty_and_decode_empty_ptt():
    payload = hp.encode_entries(["ctrl+alt+f9", "", "  "], "")
    assert json.loads(payload)["toggles"] == ["ctrl+alt+f9"]
    assert json.loads(payload)["ptt"] is None
    assert hp.decode_entries(payload) == (["ctrl+alt+f9"], None)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        "[]",
        '{"version": 2, "toggles": [], "ptt": null}',
        '{"version": 1, "toggles": "ctrl+alt+f9"}',
        '{"version": 1, "toggles": [], "ptt": 5}',
    ],
)
def test_decode_rejects_corrupt_payloads(text):
    assert hp.decode_entries(text) is None


# ---------------------------------------------------------------------------
# Pure add/remove row helpers
# ---------------------------------------------------------------------------


def test_add_toggle_appends_and_caps():
    added, rows = hp.add_toggle(["ctrl+alt+f9"], "f13")
    assert added is True
    assert rows == ["ctrl+alt+f9", "f13"]
    full = [f"f{i}" for i in range(1, hp.MAX_TOGGLES + 1)]
    added, rows = hp.add_toggle(full, "ctrl+space")
    assert added is False
    assert rows == full


def test_remove_toggle_never_removes_primary_or_empties():
    removed, rows = hp.remove_toggle(["ctrl+alt+f9"], 0)
    assert removed is False and rows == ["ctrl+alt+f9"]
    removed, rows = hp.remove_toggle(["ctrl+alt+f9", "f13"], 0)
    assert removed is False
    removed, rows = hp.remove_toggle(["ctrl+alt+f9", "f13"], 99)
    assert removed is False
    removed, rows = hp.remove_toggle(["ctrl+alt+f9", "f13", "ctrl+space"], 1)
    assert removed is True and rows == ["ctrl+alt+f9", "ctrl+space"]


# ---------------------------------------------------------------------------
# validate_entries (repair)
# ---------------------------------------------------------------------------


def test_validate_entries_repairs_invalid_primary_to_default():
    toggles, ptt = hp.validate_entries(
        ["ctrl+shift+>", "f13"],
        None,
        defaults=["ctrl+alt+f9"],
        validate=_phantom_gt,
        log=None,
    )
    assert toggles == ["ctrl+alt+f9", "f13"]
    assert ptt is None


def test_validate_entries_repairs_invalid_default_primary_to_builtin():
    toggles, _ = hp.validate_entries(
        ["ctrl+shift+>"],
        None,
        defaults=["ctrl+shift+>"],
        validate=_phantom_gt,
        log=None,
    )
    assert toggles == [hp.DEFAULT_PRIMARY]


def test_validate_entries_drops_invalid_optional_and_duplicates():
    toggles, _ = hp.validate_entries(
        ["ctrl+alt+f9", "f13", "f13", "ctrl+shift+>", "ctrl+space"],
        None,
        validate=_phantom_gt,
        log=None,
    )
    assert toggles == ["ctrl+alt+f9", "f13", "ctrl+space"]


def test_validate_entries_dedupes_normalized_forms():
    toggles, _ = hp.validate_entries(
        ["Control+Alt+F9", "ctrl+alt+f9", "F13"],
        None,
        validate=_always_valid,
        log=None,
    )
    assert toggles == ["Control+Alt+F9", "F13"]


def test_validate_entries_ensures_at_least_one_toggle():
    toggles, ptt = hp.validate_entries([], None, validate=_always_valid, log=None)
    assert toggles == [hp.DEFAULT_PRIMARY]
    assert ptt is None


def test_validate_entries_drops_ptt_bare_altgr_invalid_and_collision():
    _, ptt = hp.validate_entries(
        ["ctrl+alt+f9"], "alt_gr", validate=_always_valid, log=None
    )
    assert ptt is None
    _, ptt = hp.validate_entries(
        ["ctrl+alt+f9"], "alt gr", validate=_always_valid, log=None
    )
    assert ptt is None
    _, ptt = hp.validate_entries(
        ["ctrl+alt+f9"], "ctrl+shift+>", validate=_phantom_gt, log=None
    )
    assert ptt is None
    _, ptt = hp.validate_entries(
        ["ctrl+alt+f9"], "Control+Alt+F9", validate=_always_valid, log=None
    )
    assert ptt is None
    _, ptt = hp.validate_entries(
        ["ctrl+alt+f9"], "ctrl+space", validate=_always_valid, log=None
    )
    assert ptt == "ctrl+space"


# ---------------------------------------------------------------------------
# validate_bindings (dialog validation, never silently repairs)
# ---------------------------------------------------------------------------


def test_validate_bindings_accepts_valid_and_empty_optional():
    assert hp.validate_bindings(["ctrl+alt+f9", "", "f13"], None) is None
    assert hp.validate_bindings(["ctrl+alt+f9"], "ctrl+space") is None


def test_validate_bindings_requires_primary():
    err = hp.validate_bindings(["", "f13"], None)
    assert err == "Hotkey 1 is the primary toggle and cannot be empty."
    err = hp.validate_bindings([], None)
    assert err == "Hotkey 1 is the primary toggle and cannot be empty."


def test_validate_bindings_rejects_phantom_combo():
    err = hp.validate_bindings(["ctrl+alt+f9", "ctrl+shift+>"], validate=_phantom_gt)
    assert err == (
        "This key combination cannot be registered on this keyboard layout; "
        "choose another key."
    )


def test_validate_bindings_rejects_duplicate_toggles():
    err = hp.validate_bindings(["ctrl+alt+f9", "f13", "f13"])
    assert err is not None and "duplicates" in err
    err = hp.validate_bindings(["Control+Alt+F9", "ctrl+alt+f9"])
    assert err is not None and "duplicates" in err


def test_validate_bindings_surfaces_ptt_errors():
    err = hp.validate_bindings(["ctrl+alt+f9"], "alt_gr")
    assert err == "Push-to-Talk cannot be bare AltGr; pick a chord instead."
    err = hp.validate_bindings(["ctrl+alt+f9"], "ctrl+alt+f9")
    assert err is not None and "duplicates" in err
    err = hp.validate_bindings(
        ["ctrl+alt+f9"], "ctrl+shift+>", validate=_phantom_gt
    )
    assert err is not None and "cannot be registered" in err


def test_validate_bindings_allows_swapping_values():
    # Old values were (ctrl+alt+f9, f13); swapped are (f13, ctrl+alt+f9).
    assert hp.validate_bindings(["f13", "ctrl+alt+f9"], "ctrl+alt+f9") is not None
    assert hp.validate_bindings(["f13", "ctrl+alt+f9"], None) is None


# ---------------------------------------------------------------------------
# load_entries migration precedence
# ---------------------------------------------------------------------------


def test_load_entries_new_json_wins_over_legacy_and_config(tmp_path):
    (tmp_path / hp.NEW_FILENAME).write_text(
        hp.encode_entries(["ctrl+alt+f9", "f13", "ctrl+space"], "f9"),
        encoding="utf-8",
    )
    (tmp_path / ".selected_hotkey1").write_text("f1", encoding="utf-8")
    (tmp_path / ".selected_hotkey_ptt").write_text("f2", encoding="utf-8")
    toggles, ptt = hp.load_entries(
        tmp_path, _config(combo="ctrl+alt+r"), validate=_always_valid, log=None
    )
    assert toggles == ["ctrl+alt+f9", "f13", "ctrl+space"]
    assert ptt == "f9"


def test_load_entries_corrupt_new_json_falls_back_to_legacy(tmp_path):
    (tmp_path / hp.NEW_FILENAME).write_text("{broken", encoding="utf-8")
    (tmp_path / ".selected_hotkey1").write_text("f13", encoding="utf-8")
    toggles, ptt = hp.load_entries(
        tmp_path, _config(combo="ctrl+alt+f9"), validate=_always_valid, log=None
    )
    assert toggles == ["f13"]
    assert ptt is None


def test_load_entries_legacy_existing_empty_beats_config_and_absent_uses_config(
    tmp_path,
):
    # slot1 exists and is EMPTY -> cleared -> primary repaired to default;
    # slot2 absent -> config default combo2; slot3 exists "f15" -> used;
    # ptt absent -> config default ptt.
    (tmp_path / ".selected_hotkey1").write_text("", encoding="utf-8")
    (tmp_path / ".selected_hotkey3").write_text("f15", encoding="utf-8")
    config = _config(
        combo="ctrl+shift+y",
        combo2="f13",
        combo3="f12",
        ptt="ctrl+space",
    )
    toggles, ptt = hp.load_entries(
        tmp_path, config, validate=_always_valid, log=None
    )
    assert toggles == ["ctrl+shift+y", "f13", "f15"]
    assert ptt == "ctrl+space"


def test_load_entries_legacy_absent_file_uses_config_default(tmp_path):
    # Only ptt file exists -> toggles come from config defaults.
    (tmp_path / ".selected_hotkey_ptt").write_text("ctrl+shift+u", encoding="utf-8")
    config = _config(combo="ctrl+alt+f9", combo2="f13", combo3="", ptt="f9")
    toggles, ptt = hp.load_entries(
        tmp_path, config, validate=_always_valid, log=None
    )
    assert toggles == ["ctrl+alt+f9", "f13"]
    assert ptt == "ctrl+shift+u"


def test_load_entries_legacy_phantom_primary_repaired(tmp_path):
    (tmp_path / ".selected_hotkey1").write_text("ctrl+shift+>", encoding="utf-8")
    (tmp_path / ".selected_hotkey2").write_text("f13", encoding="utf-8")
    config = _config(combo="ctrl+alt+f9")
    toggles, ptt = hp.load_entries(
        tmp_path, config, validate=_phantom_gt, log=None
    )
    assert toggles == ["ctrl+alt+f9", "f13"]
    assert ptt is None


def test_load_entries_legacy_ptt_duplicate_is_dropped(tmp_path):
    (tmp_path / ".selected_hotkey1").write_text("ctrl+alt+f9", encoding="utf-8")
    (tmp_path / ".selected_hotkey_ptt").write_text(
        "Control+Alt+F9", encoding="utf-8"
    )
    toggles, ptt = hp.load_entries(
        tmp_path, _config(combo="ctrl+alt+f9"), validate=_always_valid, log=None
    )
    assert toggles == ["ctrl+alt+f9"]
    assert ptt is None


def test_load_entries_no_files_uses_config_defaults(tmp_path):
    config = _config(combo="ctrl+alt+f9", combo2="f13", ptt="ctrl+space")
    toggles, ptt = hp.load_entries(
        tmp_path, config, validate=_always_valid, log=None
    )
    assert toggles == ["ctrl+alt+f9", "f13"]
    assert ptt == "ctrl+space"


def test_load_entries_repairs_invalid_new_json_entries(tmp_path):
    (tmp_path / hp.NEW_FILENAME).write_text(
        json.dumps(
            {
                "version": 1,
                "toggles": ["ctrl+shift+>", "f13", "f13", "f15"],
                "ptt": "f13",
            }
        ),
        encoding="utf-8",
    )
    toggles, ptt = hp.load_entries(
        tmp_path,
        _config(combo="ctrl+alt+f9"),
        validate=_phantom_gt,
        log=None,
    )
    assert toggles == ["ctrl+alt+f9", "f13", "f15"]
    assert ptt is None


def test_real_validator_accepts_defaults_and_rejects_phantom(tmp_path):
    """Live backend defaults stay valid; phantom '>' rejected on German layout."""
    hotkey_mod = hp.hotkey_mod
    config = _config(combo="ctrl+alt+f9")
    toggles, ptt = hp.load_entries(tmp_path, config, log=None)
    assert toggles == ["ctrl+alt+f9"]
    assert ptt is None
    key_to_scan_codes = getattr(hotkey_mod.keyboard, "key_to_scan_codes", None)
    if not callable(key_to_scan_codes):
        pytest.skip("keyboard backend has no scan-code table in this test env")
    if key_to_scan_codes(">") == (-226,):
        toggles, _ = hp.validate_entries(
            ["ctrl+shift+>"], None, defaults=["ctrl+alt+f9"], log=None
        )
        assert toggles == ["ctrl+alt+f9"]


# ---------------------------------------------------------------------------
# Application integration (save/delete legacy, reregister reads store)
# ---------------------------------------------------------------------------


def _make_app(tmp_path, monkeypatch):
    import src.main as main_module
    from src.main import Application

    monkeypatch.setattr(main_module, "PROJECT_ROOT", Path(tmp_path))
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app.tray = MagicMock()
    app.config = SimpleNamespace(hotkey=_config(combo="ctrl+alt+f9"))
    app.hotkey = MagicMock()
    app._on_hotkey = MagicMock()
    app._on_ptt_press = MagicMock()
    app._on_ptt_release = MagicMock()
    return app


def test_persist_hotkey_entries_saves_new_file_and_deletes_legacy(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    for name in hp.LEGACY_FILENAMES.values():
        (tmp_path / name).write_text("f1", encoding="utf-8")

    assert app._persist_hotkey_entries(
        ["ctrl+alt+f9", "f13", "ctrl+space"], "f9"
    ) is True

    assert (tmp_path / hp.NEW_FILENAME).exists()
    assert not any((tmp_path / name).exists() for name in hp.LEGACY_FILENAMES.values())
    toggles, ptt = hp.load_entries(
        tmp_path, app.config.hotkey, validate=_always_valid, log=None
    )
    assert toggles == ["ctrl+alt+f9", "f13", "ctrl+space"]
    assert ptt == "f9"


def test_reregister_hotkeys_reads_saved_entries_not_config(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "src.hotkey.validate_hotkey_combo", lambda combo: None
    )
    # Saved store has FOUR toggles; config.hotkey only knows three fields.
    (tmp_path / hp.NEW_FILENAME).write_text(
        hp.encode_entries(
            ["ctrl+alt+f9", "f13", "ctrl+space", "ctrl+shift+y"], "f9"
        ),
        encoding="utf-8",
    )
    app._reregister_hotkeys()

    app.hotkey.set_combos.assert_called_once_with(
        ["ctrl+alt+f9", "f13", "ctrl+space", "ctrl+shift+y"], "f9"
    )
    app.hotkey.unregister.assert_called_once_with()
    app.hotkey.register.assert_called_once_with(
        app._on_hotkey,
        on_ptt_press=app._on_ptt_press,
        on_ptt_release=app._on_ptt_release,
    )
    assert app._hotkey_toggles == [
        "ctrl+alt+f9", "f13", "ctrl+space", "ctrl+shift+y"
    ]
    assert app._hotkey_ptt == "f9"
    # Config mirrors updated for compatibility (first three + ptt).
    assert app.config.hotkey.combo == "ctrl+alt+f9"
    assert app.config.hotkey.combo2 == "f13"
    assert app.config.hotkey.combo3 == "ctrl+space"
    assert app.config.hotkey.ptt_combo == "f9"


def test_legacy_single_slot_dialogs_redirect_to_unified(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    unified = MagicMock()
    app._show_hotkeys_dialog_impl = unified
    app._show_hotkey_dialog_impl()
    app._show_ptt_hotkey_dialog_impl()
    assert unified.call_count == 2
    # No legacy files were written by the old single-slot paths.
    assert not any((tmp_path / name).exists() for name in hp.LEGACY_FILENAMES.values())


def test_dialog_add_remove_rows_and_save_with_isolated_project_root(
    tmp_path, monkeypatch
):
    import tkinter as tk
    from tkinter import ttk

    app = _make_app(tmp_path, monkeypatch)
    app.config.hotkey = _config(
        combo="ctrl+alt+f9", combo2="f13", combo3="ctrl+space"
    )
    app._persist_hotkey_entries = MagicMock(
        wraps=app._persist_hotkey_entries
    )
    app._reregister_hotkeys = MagicMock()

    root = MagicMock()
    monkeypatch.setattr(tk, "Tk", MagicMock(return_value=root))
    monkeypatch.setattr(tk, "StringVar", MagicMock())
    for widget in ("Frame", "Label", "Button"):
        monkeypatch.setattr(ttk, widget, MagicMock())

    def _commands(text):
        return [
            call.kwargs["command"]
            for call in ttk.Button.call_args_list
            if call.kwargs.get("text") == text
        ]

    observations = {}

    def _simulate_user():
        # Three toggle rows loaded from config: the primary row has no
        # Remove button, the two optional rows do.
        observes = {
            "remove_initial": len(_commands("Remove")),
            "add_initial": len(_commands("Add Hotkey")),
        }
        # Remove the third (optional) row, then add a new empty row.
        _commands("Remove")[-1]()
        observes["add_after_add"] = len(_commands("Add Hotkey"))
        _commands("Add Hotkey")[0]()
        observes["remove_after_add"] = len(_commands("Remove"))
        observations.update(observes)
        # Empty optional rows are dropped on save; primary + f13 remain.
        _commands("OK")[0]()

    root.mainloop.side_effect = _simulate_user
    app._show_hotkeys_dialog_impl()

    assert observations["remove_initial"] == 2
    assert observations["add_initial"] == 1
    # Button call history keeps removed widgets; the add created one more.
    assert observations["remove_after_add"] == observations["remove_initial"] + 1
    app._persist_hotkey_entries.assert_called_once_with(
        ["ctrl+alt+f9", "f13"], None
    )
    app._reregister_hotkeys.assert_called_once_with()
    toggles, ptt = hp.load_entries(
        tmp_path, app.config.hotkey, validate=_always_valid, log=None
    )
    assert toggles == ["ctrl+alt+f9", "f13"]
    assert ptt is None
