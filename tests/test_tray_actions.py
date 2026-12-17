"""Tray actions for unloading/cancelling a model load and aborting audio."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from src.tray.tray import SystemTray


def _tray(*, loaded=False, loading=False, state="idle"):
    tray = SystemTray(
        history=MagicMock(),
        model_name="parakeet",
        model_labels={"parakeet": "Parakeet"},
        on_unload_model=MagicMock(),
        is_model_loaded=lambda: loaded,
        is_model_loading=lambda: loading,
        on_abort_recording=MagicMock(),
    )
    tray._state = state
    return tray


def _by_text(menu, text):
    for item in menu:
        if item.text == text:
            return item
    return None


def test_unload_item_enabled_when_model_is_loaded():
    menu = _tray(loaded=True)._build_menu()
    item = _by_text(menu, "Unload Model Until Next Use")

    assert item is not None
    assert item.enabled is True


def test_unload_item_is_a_cancel_while_loading():
    menu = _tray(loading=True)._build_menu()
    item = _by_text(menu, "Cancel Model Load (stay unloaded)")

    assert item is not None
    assert item.enabled is True


def test_unload_item_disabled_when_nothing_loaded():
    menu = _tray(loaded=False)._build_menu()
    item = _by_text(menu, "Unload Model (not loaded)")

    assert item is not None
    assert item.enabled is False


def test_unload_item_disabled_while_recording():
    menu = _tray(loaded=True, state="listening")._build_menu()
    item = _by_text(menu, "Unload Model Until Next Use")

    assert item is not None
    assert item.enabled is False


def test_abort_item_enabled_only_while_recording():
    tray = _tray(state="listening")
    item = _by_text(tray._build_menu(), "Abort Recording (discard, no transcription)")
    assert item is not None and item.enabled is True

    tray._state = "idle"
    item = _by_text(tray._build_menu(), "Abort Recording (discard, no transcription)")
    assert item is not None and item.enabled is False


def test_menu_callbacks_reach_the_application():
    tray = _tray(loaded=True, state="listening")

    tray._menu_unload_model(None, None)
    tray._menu_abort_recording(None, None)

    tray._on_unload_model.assert_called_once_with()
    tray._on_abort_recording.assert_called_once_with()
