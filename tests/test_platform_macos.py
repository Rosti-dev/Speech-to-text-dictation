"""Tests for the macOS platform-support helpers (workstream W4).

Runtime behaviour of pynput / ApplicationServices / Quartz is exercised
through fake modules injected into ``sys.modules``; real macOS execution
still needs manual Mac verification.
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src import platform_support
from src.output import clipboard as clipboard_module
from src.output import keys as keys_module

# conftest's autouse guard replaces these module attributes with MagicMocks
# for every test; capture the real implementations at collection time.
_REAL_SIMULATE_PASTE = clipboard_module.simulate_paste
_REAL_SEND_KEY = keys_module.send_key


class _FakeKey:
    cmd = "Key.cmd"
    space = "Key.space"
    backspace = "Key.backspace"
    enter = "Key.enter"


def _install_fake_pynput(monkeypatch):
    events: list[tuple] = []
    created: list[object] = []

    class FakeController:
        def __init__(self):
            created.append(self)

        def press(self, key):
            events.append(("press", key))

        def release(self, key):
            events.append(("release", key))

        def type(self, text):
            events.append(("type", text))

    fake_keyboard = SimpleNamespace(Controller=FakeController, Key=_FakeKey)
    fake_pynput = SimpleNamespace(keyboard=fake_keyboard)
    monkeypatch.setitem(sys.modules, "pynput", fake_pynput)
    monkeypatch.setitem(sys.modules, "pynput.keyboard", fake_keyboard)
    return events, created


def _install_fake_application_services(monkeypatch, trusted: bool) -> None:
    monkeypatch.setitem(
        sys.modules,
        "ApplicationServices",
        SimpleNamespace(AXIsProcessTrusted=lambda: trusted),
    )


# ---------------------------------------------------------------------------
# platform_support helpers
# ---------------------------------------------------------------------------


def test_is_macos(monkeypatch):
    monkeypatch.setattr(platform_support.sys, "platform", "darwin")
    assert platform_support.is_macos() is True
    monkeypatch.setattr(platform_support.sys, "platform", "win32")
    assert platform_support.is_macos() is False


def test_open_path_windows_uses_startfile(monkeypatch):
    monkeypatch.setattr(platform_support.sys, "platform", "win32")
    calls: list[str] = []
    monkeypatch.setattr(
        platform_support.os,
        "startfile",
        lambda target: calls.append(target),
        raising=False,
    )
    assert platform_support.open_path("C:/tmp/file.txt") is True
    assert calls == ["C:/tmp/file.txt"]


def test_open_path_darwin_uses_open(monkeypatch):
    monkeypatch.setattr(platform_support.sys, "platform", "darwin")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        platform_support.subprocess,
        "Popen",
        lambda args, *a, **k: calls.append(args),
    )
    assert platform_support.open_path("/Users/me/file.pdf") is True
    assert calls == [["open", "/Users/me/file.pdf"]]


def test_open_path_linux_uses_xdg_open(monkeypatch):
    monkeypatch.setattr(platform_support.sys, "platform", "linux")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        platform_support.subprocess,
        "Popen",
        lambda args, *a, **k: calls.append(args),
    )
    assert platform_support.open_path("/home/me/file.txt") is True
    assert calls == [["xdg-open", "/home/me/file.txt"]]


def test_open_path_returns_false_on_failure(monkeypatch):
    monkeypatch.setattr(platform_support.sys, "platform", "darwin")

    def boom(*_args, **_kwargs):
        raise OSError("no opener")

    monkeypatch.setattr(platform_support.subprocess, "Popen", boom)
    assert platform_support.open_path("/missing") is False


def test_find_executable_prefers_shutil_which(monkeypatch):
    monkeypatch.setattr(
        platform_support.shutil,
        "which",
        lambda name: f"/usr/bin/{name}",
    )
    assert platform_support.find_executable("ffmpeg") == "/usr/bin/ffmpeg"


def test_find_executable_falls_back_to_homebrew(monkeypatch, tmp_path):
    monkeypatch.setattr(platform_support.shutil, "which", lambda _name: None)
    bindir = tmp_path / "homebrew_bin"
    bindir.mkdir()
    exe = bindir / "ffmpeg"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    if os.name != "nt":
        exe.chmod(0o755)
    assert (
        platform_support.find_executable("ffmpeg", extra_dirs=(str(bindir),))
        == str(exe)
    )


def test_find_executable_missing_returns_none(monkeypatch, tmp_path):
    monkeypatch.setattr(platform_support.shutil, "which", lambda _name: None)
    assert (
        platform_support.find_executable("ffmpeg", extra_dirs=(str(tmp_path),))
        is None
    )


def test_ffmpeg_and_ffprobe_paths_delegate_to_find_executable(monkeypatch):
    seen: list[str] = []

    def fake_find(name, *_args, **_kwargs):
        seen.append(name)
        return f"/opt/homebrew/bin/{name}"

    monkeypatch.setattr(platform_support, "find_executable", fake_find)
    assert platform_support.ffmpeg_path() == "/opt/homebrew/bin/ffmpeg"
    assert platform_support.ffprobe_path() == "/opt/homebrew/bin/ffprobe"
    assert seen == ["ffmpeg", "ffprobe"]


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("darwin", "Menlo"), ("win32", "Consolas"), ("linux", "Consolas")],
)
def test_default_monospace_font(monkeypatch, platform, expected):
    monkeypatch.setattr(platform_support.sys, "platform", platform)
    assert platform_support.default_monospace_font() == expected


# ---------------------------------------------------------------------------
# clipboard.simulate_paste / paste_text
# ---------------------------------------------------------------------------


def test_simulate_paste_darwin_success(monkeypatch):
    monkeypatch.setattr(clipboard_module.sys, "platform", "darwin")
    _install_fake_application_services(monkeypatch, True)
    events, created = _install_fake_pynput(monkeypatch)

    assert _REAL_SIMULATE_PASTE() is True
    assert events == [
        ("press", _FakeKey.cmd),
        ("press", "v"),
        ("release", "v"),
        ("release", _FakeKey.cmd),
    ]
    assert len(created) == 1


def test_simulate_paste_darwin_untrusted_accessibility_returns_false(monkeypatch):
    monkeypatch.setattr(clipboard_module.sys, "platform", "darwin")
    _install_fake_application_services(monkeypatch, False)
    events, created = _install_fake_pynput(monkeypatch)

    assert _REAL_SIMULATE_PASTE() is False
    assert events == []
    assert created == []


def test_simulate_paste_darwin_without_pynput_returns_false(monkeypatch):
    monkeypatch.setattr(clipboard_module.sys, "platform", "darwin")
    _install_fake_application_services(monkeypatch, True)
    monkeypatch.setitem(sys.modules, "pynput", None)
    monkeypatch.setitem(sys.modules, "pynput.keyboard", None)

    assert _REAL_SIMULATE_PASTE() is False


def test_darwin_accessibility_missing_framework_is_best_effort(monkeypatch):
    monkeypatch.setitem(sys.modules, "ApplicationServices", None)
    assert clipboard_module._darwin_accessibility_trusted() is True


def test_simulate_paste_windows_uses_keybd_event(monkeypatch):
    monkeypatch.setattr(clipboard_module.sys, "platform", "win32")
    calls: list[tuple] = []
    fake_user32 = SimpleNamespace(keybd_event=lambda *args: calls.append(args))
    monkeypatch.setattr(
        clipboard_module.ctypes,
        "windll",
        SimpleNamespace(user32=fake_user32),
        raising=False,
    )

    assert _REAL_SIMULATE_PASTE() is True
    assert len(calls) == 4
    assert calls[0] == (0x11, 0, 0, 0)
    assert calls[1] == (ord("V"), 0, 0, 0)
    assert calls[2] == (ord("V"), 0, 0x0002, 0)
    assert calls[3] == (0x11, 0, 0x0002, 0)


def test_simulate_paste_windows_failure_returns_false(monkeypatch):
    monkeypatch.setattr(clipboard_module.sys, "platform", "win32")

    def boom(*_args):
        raise OSError("keybd_event unavailable")

    monkeypatch.setattr(
        clipboard_module.ctypes,
        "windll",
        SimpleNamespace(user32=SimpleNamespace(keybd_event=boom)),
        raising=False,
    )
    assert _REAL_SIMULATE_PASTE() is False


def test_simulate_paste_other_os_returns_false(monkeypatch):
    monkeypatch.setattr(clipboard_module.sys, "platform", "linux")
    assert _REAL_SIMULATE_PASTE() is False


def test_paste_text_returns_false_when_simulate_paste_fails():
    with (
        patch("src.output.clipboard.get_clipboard", return_value="previous"),
        patch("src.output.clipboard.copy_to_clipboard", return_value=True),
        patch("src.output.clipboard.pyperclip.paste", return_value="dictated text"),
        patch("src.output.clipboard.simulate_paste", return_value=False),
        patch("src.output.clipboard.threading.Thread") as restore_thread,
    ):
        result = clipboard_module.paste_text("dictated text")

    assert result is False
    restore_thread.assert_not_called()


def test_paste_text_returns_true_when_simulate_paste_succeeds():
    with (
        patch("src.output.clipboard.get_clipboard", return_value="previous"),
        patch("src.output.clipboard.copy_to_clipboard", return_value=True),
        patch("src.output.clipboard.pyperclip.paste", return_value="dictated text"),
        patch("src.output.clipboard.simulate_paste", return_value=True),
        patch("src.output.clipboard.threading.Thread") as restore_thread,
    ):
        result = clipboard_module.paste_text("dictated text", retain_clipboard=True)

    assert result is True
    restore_thread.assert_not_called()


# ---------------------------------------------------------------------------
# keys.send_key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("space", _FakeKey.space),
        ("backspace", _FakeKey.backspace),
        ("enter", _FakeKey.enter),
        ("  ENTER ", _FakeKey.enter),
    ],
)
def test_send_key_darwin_maps_supported_keys(monkeypatch, name, key):
    monkeypatch.setattr(keys_module.sys, "platform", "darwin")
    _install_fake_application_services(monkeypatch, True)
    events, created = _install_fake_pynput(monkeypatch)

    assert _REAL_SEND_KEY(name) is True
    assert events == [("press", key), ("release", key)]
    assert len(created) == 1


def test_send_key_darwin_unsupported_name_returns_false(monkeypatch):
    monkeypatch.setattr(keys_module.sys, "platform", "darwin")
    _install_fake_application_services(monkeypatch, True)
    events, created = _install_fake_pynput(monkeypatch)

    assert _REAL_SEND_KEY("tab") is False
    assert events == []
    assert created == []


def test_send_key_darwin_untrusted_accessibility_returns_false(monkeypatch):
    monkeypatch.setattr(keys_module.sys, "platform", "darwin")
    _install_fake_application_services(monkeypatch, False)
    events, created = _install_fake_pynput(monkeypatch)

    assert _REAL_SEND_KEY("space") is False
    assert events == []
    assert created == []


def test_send_key_windows_uses_keybd_event(monkeypatch):
    monkeypatch.setattr(keys_module.sys, "platform", "win32")
    calls: list[tuple] = []
    fake_user32 = SimpleNamespace(keybd_event=lambda *args: calls.append(args))
    monkeypatch.setattr(
        keys_module.ctypes,
        "windll",
        SimpleNamespace(user32=fake_user32),
        raising=False,
    )

    assert _REAL_SEND_KEY("enter") is True
    assert calls == [
        (0x0D, 0, 0, 0),
        (0x0D, 0, keys_module.KEYEVENTF_KEYUP, 0),
    ]


def test_send_key_other_os_returns_false(monkeypatch):
    monkeypatch.setattr(keys_module.sys, "platform", "linux")
    assert _REAL_SEND_KEY("space") is False


def test_supported_keys_unchanged():
    assert keys_module.supported_keys() == ("space", "backspace", "enter")


# ---------------------------------------------------------------------------
# decode / run.py wiring
# ---------------------------------------------------------------------------


def test_decode_paths_delegate_to_platform_support(monkeypatch):
    from src.audio import decode

    monkeypatch.setattr(
        decode.platform_support,
        "ffmpeg_path",
        lambda: "/opt/homebrew/bin/ffmpeg",
    )
    monkeypatch.setattr(
        decode.platform_support,
        "ffprobe_path",
        lambda: "/opt/homebrew/bin/ffprobe",
    )
    assert decode.ffmpeg_path() == "/opt/homebrew/bin/ffmpeg"
    assert decode.ffprobe_path() == "/opt/homebrew/bin/ffprobe"


def test_switch_to_moonshine_uses_user_prefs_path(monkeypatch, tmp_path):
    import json

    import run as run_module

    monkeypatch.setattr(run_module, "PROJECT_ROOT", tmp_path)
    prefs_path = tmp_path / "Library" / "Application Support" / "speechrecognition" / "user_prefs.json"
    prefs_path.parent.mkdir(parents=True)
    prefs_path.write_text(
        json.dumps({"session": {"active_model": "parakeet"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(run_module, "get_user_prefs_path", lambda: prefs_path)

    run_module._switch_to_moonshine()

    assert (tmp_path / ".selected_model").read_text(encoding="utf-8") == "moonshine"
    data = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert data["session"]["active_model"] == "moonshine"
