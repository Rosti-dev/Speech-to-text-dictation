"""Enter-forwarding regressions for the floating control window.

No real Tk or Win32 calls are made here; the handler logic is exercised
with a bare window and a mocked forwarder.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.floating_window import FloatingWindow


def _window(*, remote_on: bool) -> FloatingWindow:
    window = FloatingWindow.__new__(FloatingWindow)
    window._remote_on = remote_on
    window._previous_hwnd = None
    window._forward_enter = MagicMock()
    return window


def test_enter_is_forwarded_in_remote_mode():
    window = _window(remote_on=True)

    result = window._handle_return(None)

    assert result == "break"
    window._forward_enter.assert_called_once_with()


def test_enter_is_not_forwarded_in_local_mode():
    window = _window(remote_on=False)

    result = window._handle_return(None)

    assert result is None
    window._forward_enter.assert_not_called()


def test_enter_is_not_swallowed_on_non_windows(monkeypatch):
    window = _window(remote_on=True)
    monkeypatch.setattr(
        "src.floating_window.os", SimpleNamespace(name="posix")
    )

    result = window._handle_return(None)

    assert result is None
    window._forward_enter.assert_not_called()


def test_return_from_another_toplevel_is_ignored():
    window = _window(remote_on=True)
    window._root = object()
    widget = MagicMock()
    widget.winfo_toplevel.return_value = object()
    event = SimpleNamespace(widget=widget)

    result = window._handle_return(event)

    assert result is None
    window._forward_enter.assert_not_called()


def test_return_from_the_floating_toplevel_is_forwarded():
    window = _window(remote_on=True)
    window._root = object()
    widget = MagicMock()
    widget.winfo_toplevel.return_value = window._root
    event = SimpleNamespace(widget=widget)

    result = window._handle_return(event)

    assert result == "break"
    window._forward_enter.assert_called_once_with()


def _bare_window_for_forward():
    window = FloatingWindow.__new__(FloatingWindow)
    window._previous_hwnd = 12345
    window._root = None
    window._hwnd = lambda: 99999
    return window


def _fake_win32(*, foreground=12345):
    fake = MagicMock()
    fake.IsWindow.return_value = 1
    fake.IsWindowVisible.return_value = 1
    fake.IsIconic.return_value = 0
    fake.GetAncestor.return_value = 12345
    fake.GetClassNameW.return_value = 0
    fake.SetForegroundWindow.return_value = 1
    fake.GetForegroundWindow.return_value = foreground
    return fake


@pytest.mark.skipif(os.name != "nt", reason="Win32-only path")
def test_forward_enter_skips_when_focus_did_not_move(monkeypatch):
    fake = _fake_win32(foreground=456)
    kernel = SimpleNamespace(GetCurrentProcessId=lambda: 999)
    monkeypatch.setattr(
        "ctypes.windll", SimpleNamespace(user32=fake, kernel32=kernel)
    )
    window = _bare_window_for_forward()

    window._forward_enter()

    fake.keybd_event.assert_not_called()


@pytest.mark.skipif(os.name != "nt", reason="Win32-only path")
def test_forward_enter_sends_when_target_has_focus(monkeypatch):
    fake = _fake_win32(foreground=12345)
    kernel = SimpleNamespace(GetCurrentProcessId=lambda: 999)
    monkeypatch.setattr(
        "ctypes.windll", SimpleNamespace(user32=fake, kernel32=kernel)
    )
    window = _bare_window_for_forward()

    window._forward_enter()

    assert fake.keybd_event.call_count == 2


@pytest.mark.skipif(os.name != "nt", reason="Win32-only path")
def test_forward_enter_rejects_own_process_window(monkeypatch):
    fake = _fake_win32(foreground=12345)
    # GetWindowThreadProcessId is not stubbed to write the pid, so the
    # DWORD stays 0; make that equal the current process id.
    kernel = SimpleNamespace(GetCurrentProcessId=lambda: 0)
    monkeypatch.setattr(
        "ctypes.windll", SimpleNamespace(user32=fake, kernel32=kernel)
    )
    window = _bare_window_for_forward()

    window._forward_enter()

    fake.SetForegroundWindow.assert_not_called()
    fake.keybd_event.assert_not_called()
