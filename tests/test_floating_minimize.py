"""The floating island minimizes to the taskbar, not into the void.

Tk refuses ``wm iconify`` on override-redirect windows, so the island
minimizes through Win32 and keeps a taskbar button of its own.  These
tests use fake Win32/Tk objects: no real window is created.
"""

from __future__ import annotations

import ctypes
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.floating_window import FloatingWindow
from src.main import Application

WS_EX_APPWINDOW = 0x00040000
WS_EX_TOOLWINDOW = 0x00000080
GWL_EXSTYLE = -20


@pytest.fixture
def fake_tk(monkeypatch):
    import src.floating_window as module

    for name in ("Tk", "Frame", "Canvas", "Text", "Scrollbar", "Menu"):
        monkeypatch.setattr(module.tk, name, MagicMock())
    created = []

    def make_label(*args, **kwargs):
        widget = MagicMock()
        created.append((kwargs, widget))
        return widget

    monkeypatch.setattr(module.tk, "Label", MagicMock(side_effect=make_label))
    monkeypatch.setattr(FloatingWindow, "_register_drop_target", lambda self: None)
    monkeypatch.setattr(FloatingWindow, "_keep_on_screen", lambda self: None)
    module.created_labels = created
    return module


def _label(fake_tk, text):
    for kwargs, widget in fake_tk.created_labels:
        if kwargs.get("text") == text:
            return kwargs, widget
    raise AssertionError(f"no label with text {text!r}")


def test_minimize_button_sits_next_to_close(fake_tk):
    window = FloatingWindow(on_toggle=lambda: None)
    window.build()
    close_kwargs, _ = _label(fake_tk, "×")
    minimize_kwargs, _ = _label(fake_tk, "–")
    assert close_kwargs["cursor"] == "hand2"
    assert minimize_kwargs["cursor"] == "hand2"
    # Both live in the title bar, packed to the right.
    assert minimize_kwargs["bg"] == close_kwargs["bg"]


def test_minimize_button_is_wired_to_the_minimize_handler(fake_tk):
    window = FloatingWindow(on_toggle=lambda: None)
    calls = []
    window._handle_minimize = lambda: calls.append("minimized")
    window.build()
    _, widget = _label(fake_tk, "–")
    widget.bind.assert_called_once()
    event, callback = widget.bind.call_args.args
    assert event == "<Button-1>"
    callback(object())
    assert calls == ["minimized"]


def test_minimize_handler_uses_the_taskbar_button_and_minimizes(monkeypatch):
    window = FloatingWindow(on_toggle=lambda: None)
    calls = []
    monkeypatch.setattr(window, "_enable_taskbar_button", lambda: calls.append("taskbar"))
    monkeypatch.setattr(window, "_set_minimized", lambda on: calls.append(("min", on)))
    window._handle_minimize()
    assert calls == ["taskbar", ("min", True)]


def test_taskbar_button_sets_the_appwindow_style(monkeypatch):
    """The island must get a real taskbar button (WS_EX_APPWINDOW)."""
    recorded = {}

    class FakeUser32:
        def GetWindowLongW(self, _hwnd, _index):
            return 0x4  # WS_EX_NOPARENTNOTIFY only

        def SetWindowLongW(self, _hwnd, _index, value):
            recorded["style"] = value
            return value

        def SetWindowPos(self, *args):
            recorded["pos"] = args
            return True

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=FakeUser32()))

    window = FloatingWindow(on_toggle=lambda: None)
    window._root = MagicMock()
    window._hwnd_value = 4242
    window._enable_taskbar_button()

    style = recorded["style"]
    assert style & WS_EX_APPWINDOW
    assert not style & WS_EX_TOOLWINDOW
    # The shell is nudged so it re-evaluates the taskbar presence.
    assert recorded["pos"]


def test_frameless_style_keeps_minimize_and_taskbar(monkeypatch):
    """A borderless WS_POPUP with a sysmenu/minimizebox, plus APPWINDOW.

    ``overrideredirect`` made ``wm iconify`` impossible and Windows left
    the window on screen, which is why minimizing used to get stuck.
    """
    recorded = {}

    class FakeUser32:
        def GetWindowLongW(self, _hwnd, index):
            # style for GWL_STYLE, exstyle for GWL_EXSTYLE
            return 0x14C00000 if index == -16 else 0x4

        def SetWindowLongW(self, _hwnd, index, value):
            recorded["style" if index == -16 else "exstyle"] = value
            return value

        def SetWindowPos(self, *args):
            recorded["pos"] = args
            return True

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=FakeUser32()))
    window = FloatingWindow(on_toggle=lambda: None)
    window._root = MagicMock()
    window._hwnd_value = 4242
    window._apply_frameless_style()

    style = recorded["style"]
    assert style & 0x80000000          # WS_POPUP
    assert style & 0x00080000          # WS_SYSMENU (minimize/taskbar menu)
    assert style & 0x00020000          # WS_MINIMIZEBOX
    assert not style & 0x00C00000      # no caption
    assert recorded["exstyle"] & WS_EX_APPWINDOW


def test_minimize_uses_tk_iconify_and_keeps_the_window_alive(monkeypatch):
    class FakeUser32:
        def IsIconic(self, _hwnd):
            return 1

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=FakeUser32()))
    window = FloatingWindow(on_toggle=lambda: None)
    window._root = MagicMock()
    window._hwnd_value = 77
    window._set_minimized(True)

    window._root.iconify.assert_called_once()
    assert window.is_minimized is True
    # Minimizing must not tear the window down.
    window._root.destroy.assert_not_called()


def test_restore_uses_tk_deiconify():
    window = FloatingWindow(on_toggle=lambda: None)
    window._root = MagicMock()
    window._set_minimized(True)
    window._set_minimized(False)

    window._root.deiconify.assert_called_once()
    assert window.is_minimized is False


def test_minimize_is_reported_to_the_app_and_restored_from_the_tray():
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app._floating_visible = True
    controller = MagicMock()
    controller.is_minimized.return_value = True
    app._floating_controller = controller
    app._hide_floating_window = MagicMock()
    app._open_floating_window = MagicMock()

    app._show_floating_window()

    controller.restore.assert_called_once()
    app._hide_floating_window.assert_not_called()
    app._open_floating_window.assert_not_called()


def test_tray_toggle_still_hides_a_visible_window():
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app._floating_visible = True
    controller = MagicMock()
    controller.is_minimized.return_value = False
    app._floating_controller = controller
    app._hide_floating_window = MagicMock()
    app._open_floating_window = MagicMock()

    app._show_floating_window()

    controller.restore.assert_not_called()
    app._hide_floating_window.assert_called_once()


@pytest.mark.skipif(os.name != "nt", reason="Windows-only tray behaviour")
def test_minimize_does_not_stop_the_app():
    """Minimizing is presentation-only: nothing else is torn down."""
    app = Application.__new__(Application)
    app.logger = MagicMock()
    app._floating_visible = True
    controller = MagicMock()
    app._floating_controller = controller
    app._hide_floating_window = MagicMock()
    app._open_floating_window = MagicMock()
    app.shutdown = MagicMock()
    app.host = MagicMock()
    app.transcription = MagicMock()
    app.hotkey = MagicMock()
    app.audio = MagicMock()

    window = FloatingWindow(on_toggle=lambda: None, on_hide=app._hide_floating_window)
    window._root = MagicMock()
    window._root.winfo_id.return_value = 5
    window._set_minimized = MagicMock()

    window._handle_minimize()

    app.shutdown.assert_not_called()
    app.host.stop.assert_not_called()
    app.transcription.unload_model.assert_not_called()
    app.hotkey.unregister.assert_not_called()
    app.audio.stop.assert_not_called()
    app._hide_floating_window.assert_not_called()
