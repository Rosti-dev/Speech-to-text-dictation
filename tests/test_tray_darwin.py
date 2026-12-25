"""Tests for the macOS tray child-process bridge.

These tests run on Windows (and Linux) without AppKit: they cover the pure
menu serialization helpers, ``DarwinTrayProxy`` against a fake subprocess,
and the ``SystemTray`` integration/path fixes.  Actual NSApplication/AppKit
behaviour in the child process needs verification on macOS.
"""

from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pystray
import pytest
from PIL import Image

from src.output.history import HistoryManager
from src.tray.darwin_tray import (
    PROJECT_ROOT,
    DarwinTrayProxy,
    build_menu_from_spec,
    serialize_menu,
)
from src.tray.tray import SystemTray


# ---------------------------------------------------------------------------
# Helpers / fakes
# ---------------------------------------------------------------------------


def _wait_until(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _icon_image(color=(34, 197, 94, 255)) -> Image.Image:
    return Image.new("RGBA", (8, 8), color)


class RecordingStdin(io.StringIO):
    """StringIO that records writes and remembers close() without losing data."""

    def __init__(self):
        super().__init__()
        self.writes = []
        self.closed_by_proxy = False

    def write(self, text):  # type: ignore[override]
        self.writes.append(text)
        return super().write(text)

    def close(self):  # type: ignore[override]
        self.closed_by_proxy = True

    def messages(self):
        joined = "".join(self.writes)
        return [
            json.loads(line)
            for line in joined.splitlines()
            if line.strip()
        ]


class FakeStdout:
    """Controllable line stream: feed protocol lines and close on demand."""

    def __init__(self, initial_lines=()):
        self._lines = []
        self._closed = False
        self._cond = threading.Condition()
        for line in initial_lines:
            self.feed(line)

    def feed(self, payload):
        if isinstance(payload, str):
            line = payload
        else:
            line = json.dumps(payload)
        if not line.endswith("\n"):
            line += "\n"
        with self._cond:
            self._lines.append(line)
            self._cond.notify_all()

    def close_eof(self):
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def readline(self):
        with self._cond:
            while not self._lines and not self._closed:
                self._cond.wait(timeout=0.05)
            if self._lines:
                return self._lines.pop(0)
            return ""


class FakeProc:
    def __init__(self, stdout=None, hang_on_wait=False):
        self.stdin = RecordingStdin()
        self.stdout = stdout if stdout is not None else FakeStdout()
        self.stderr = None
        self.hang_on_wait = hang_on_wait
        self.terminated = False
        self.killed = False
        self.returncode = None
        self.wait_calls = []

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if self.hang_on_wait and not self.terminated:
            raise subprocess.TimeoutExpired("cmd", timeout)
        self.returncode = 0
        return 0

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9


def _make_proxy(
    tmp_path,
    *,
    icon=None,
    title="",
    menu=None,
    stdout=None,
    hang_on_wait=False,
    refresh_callback=None,
    resolve_action=None,
):
    captured = {}

    def factory(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = dict(kwargs)
        proc = FakeProc(stdout=stdout, hang_on_wait=hang_on_wait)
        captured["proc"] = proc
        return proc

    proxy = DarwinTrayProxy(
        "speechrecognition",
        icon=icon,
        title=title,
        menu=menu,
        refresh_callback=refresh_callback,
        resolve_action=resolve_action,
        popen=factory,
        log_dir=tmp_path,
        stop_timeout=0.2,
    )
    return proxy, captured


# ---------------------------------------------------------------------------
# serialize_menu / build_menu_from_spec
# ---------------------------------------------------------------------------


def test_serialize_menu_tree_separator_collapse_and_dynamic_values():
    calls = []
    state = {"checked": True}

    def action(icon, item):
        calls.append((icon, item))

    menu = pystray.Menu(
        pystray.Menu.SEPARATOR,  # head separator: stripped
        pystray.MenuItem("Hidden", action, visible=False),
        pystray.MenuItem("First", action),
        pystray.Menu.SEPARATOR,
        pystray.Menu.SEPARATOR,  # consecutive: collapsed
        pystray.MenuItem("Dyn", action, checked=lambda item: state["checked"]),
        pystray.MenuItem(
            "Radio", action, checked=lambda item: True, radio=True
        ),
        pystray.MenuItem(
            "Sub",
            pystray.Menu(
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Child", action, enabled=False),
                pystray.Menu.SEPARATOR,
            ),
        ),
        pystray.Menu.SEPARATOR,  # tail separator: stripped
        pystray.MenuItem("Hidden2", action, visible=False),
    )

    spec, actions = serialize_menu(menu)

    assert [entry["type"] for entry in spec] == [
        "item",
        "separator",
        "item",
        "item",
        "item",
    ]
    first, separator, dyn, radio, sub = spec
    assert separator == {"type": "separator"}
    assert first["label"] == "First"
    assert first["enabled"] is True
    assert first["checked"] is None
    assert first["radio"] is False
    assert first["submenu"] == []
    assert dyn["label"] == "Dyn"
    assert dyn["checked"] is True
    assert radio["checked"] is True
    assert radio["radio"] is True

    assert [c["type"] for c in sub["submenu"]] == ["item"]
    child = sub["submenu"][0]
    assert child["label"] == "Child"
    assert child["enabled"] is False
    assert child["checked"] is None

    ids = [first["id"], dyn["id"], radio["id"], sub["id"], child["id"]]
    assert len(set(ids)) == 5
    assert set(actions) == set(ids)

    # Dynamic evaluation happens on every serialize call.
    state["checked"] = False
    spec2, _ = serialize_menu(menu)
    assert spec2[2]["checked"] is False

    # The stored descriptor is callable and gets icon=None.
    actions[first["id"]](None)
    assert calls and calls[-1][0] is None
    assert calls[-1][1] is actions[first["id"]]


class FakeItem:
    """Fake MenuItem-like descriptor for serializer compatibility tests."""

    def __init__(
        self,
        text,
        *,
        action=None,
        checked=None,
        radio=False,
        enabled=True,
        visible=True,
        submenu=None,
        default=False,
    ):
        self.text = text
        self._action = action
        self.checked = checked
        self.radio = radio
        self.enabled = enabled
        self.visible = visible
        self.submenu = submenu
        self.default = default

    def __call__(self, icon):
        if callable(self._action):
            return self._action(icon, self)


def test_serialize_menu_accepts_fake_descriptors_and_callable_props():
    hits = []
    fake_menu = SimpleNamespace(
        items=[
            FakeItem("Alpha", action=lambda icon, item: hits.append("alpha")),
            pystray.Menu.SEPARATOR,
            FakeItem("Gone", visible=False),
            FakeItem(
                lambda item: "Beta dynamic",
                enabled=lambda item: False,
                checked=False,
                radio=True,
                submenu=SimpleNamespace(items=[FakeItem("Child")]),
                default=True,
            ),
        ]
    )

    spec, actions = serialize_menu(fake_menu)
    assert [entry["type"] for entry in spec] == ["item", "separator", "item"]
    beta = spec[2]
    assert beta["label"] == "Beta dynamic"
    assert beta["enabled"] is False
    assert beta["checked"] is False
    assert beta["radio"] is True
    assert beta["submenu"][0]["label"] == "Child"

    actions[spec[0]["id"]](None)
    assert hits == ["alpha"]


def test_build_menu_from_spec_roundtrip_and_action_dispatch():
    sent = []
    menu = pystray.Menu(
        pystray.MenuItem("A", lambda icon, item: None),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "B",
            lambda icon, item: None,
            checked=lambda item: True,
            enabled=False,
        ),
        pystray.MenuItem(
            "Sub",
            pystray.Menu(pystray.MenuItem("Child", lambda icon, item: None)),
        ),
    )
    spec, _actions = serialize_menu(menu)
    rebuilt = build_menu_from_spec(spec, sent.append)
    items = list(rebuilt)

    assert items[0].text == "A"
    assert items[1] is pystray.Menu.SEPARATOR
    assert items[2].text == "B"
    assert items[2].enabled is False
    assert items[2].checked is True
    assert items[3].text == "Sub"
    assert items[3].submenu is not None
    child = list(items[3].submenu)[0]
    assert child.text == "Child"

    items[0](None)
    child(None)
    assert sent == [
        spec[0]["id"],
        spec[3]["submenu"][0]["id"],
    ]
    # A submenu parent has no action of its own.
    items[3](None)
    assert sent == [spec[0]["id"], spec[3]["submenu"][0]["id"]]


def test_build_menu_from_spec_preserves_unchecked_vs_checked():
    spec = [
        {
            "type": "item",
            "id": 5,
            "label": "Unchecked",
            "enabled": True,
            "checked": None,
            "radio": False,
            "submenu": [],
        },
        {
            "type": "item",
            "id": 6,
            "label": "Checked",
            "enabled": True,
            "checked": False,
            "radio": True,
            "submenu": [],
        },
    ]
    menu = build_menu_from_spec(spec, lambda _id: None)
    items = list(menu)
    assert items[0].checked is None
    assert items[0].radio is False
    assert items[1].checked is False
    assert items[1].radio is True


# ---------------------------------------------------------------------------
# DarwinTrayProxy
# ---------------------------------------------------------------------------


def test_proxy_spawn_command_cwd_and_initial_messages(tmp_path):
    menu = pystray.Menu(
        pystray.MenuItem("Start Recording", lambda icon, item: None)
    )
    image = _icon_image()
    proxy, captured = _make_proxy(
        tmp_path, menu=menu, icon=image, title="VoxNote - Ready"
    )
    try:
        assert captured["cmd"] == [
            sys.executable,
            "-m",
            "src.tray.darwin_child",
        ]
        kwargs = captured["kwargs"]
        assert Path(kwargs["cwd"]) == PROJECT_ROOT
        assert kwargs["stdin"] == subprocess.PIPE
        assert kwargs["stdout"] == subprocess.PIPE
        assert kwargs["text"] is True
        assert kwargs["bufsize"] == 1
        stderr = kwargs["stderr"]
        assert str(tmp_path) in str(getattr(stderr, "name", ""))
        assert str(getattr(stderr, "name", "")).endswith("tray_child.log")

        proc = captured["proc"]
        messages = proc.stdin.messages()
        assert [m["type"] for m in messages] == ["icon", "title", "menu"]
        assert messages[1]["title"] == "VoxNote - Ready"
        assert messages[2]["items"][0]["label"] == "Start Recording"
        raw = base64.b64decode(messages[0]["image"])
        decoded = Image.open(io.BytesIO(raw))
        decoded.load()
        assert decoded.size == image.size
        assert proxy.available is True
        assert (tmp_path / "tray_child.log").exists()
    finally:
        captured["proc"].stdout.close_eof()
        proxy.stop()


def test_proxy_property_updates_send_json_lines(tmp_path):
    proxy, captured = _make_proxy(tmp_path)
    proc = captured["proc"]
    try:
        proxy.icon = _icon_image((1, 2, 3, 255))
        proxy.title = "VoxNote - Loading..."
        proxy.title = "VoxNote - Loading..."  # unchanged: suppressed
        menu = pystray.Menu(pystray.MenuItem("Quit", lambda icon, item: None))
        proxy.menu = menu

        messages = proc.stdin.messages()
        assert [m["type"] for m in messages] == ["icon", "title", "menu"]
        assert Image.open(io.BytesIO(base64.b64decode(messages[0]["image"]))).size == (8, 8)
        assert messages[1] == {"type": "title", "title": "VoxNote - Loading..."}
        assert proxy.icon is not None
        assert proxy.title == "VoxNote - Loading..."
        assert proxy.menu is menu

        proxy.icon = None
        messages = proc.stdin.messages()
        assert messages[-1] == {"type": "icon", "image": None}
        assert proxy.icon is None
    finally:
        proc.stdout.close_eof()
        proxy.stop()


def test_proxy_action_received_invokes_callback_with_none_icon_and_refreshes(tmp_path):
    stdout = FakeStdout()
    calls = []
    state = {"checked": False}
    refreshed = threading.Event()
    holder = {}

    def action(icon, item):
        calls.append((icon, item))
        state["checked"] = True

    menu = pystray.Menu(
        pystray.MenuItem(
            "Toggle", action, checked=lambda item: state["checked"]
        )
    )

    def refresh():
        # Mimic SystemTray.update_menu rebuilding the menu descriptor.
        holder["proxy"].menu = pystray.Menu(
            pystray.MenuItem(
                "Toggle", action, checked=lambda item: state["checked"]
            )
        )
        refreshed.set()

    proxy, captured = _make_proxy(
        tmp_path,
        menu=menu,
        stdout=stdout,
        refresh_callback=refresh,
    )
    holder["proxy"] = proxy
    try:
        proc = captured["proc"]
        initial = proc.stdin.messages()
        assert initial[-1]["items"][0]["checked"] is False

        stdout.feed({"type": "ready"})
        stdout.feed({"type": "action", "id": 0})
        assert _wait_until(refreshed.is_set)
        assert _wait_until(lambda: len(calls) == 1)
        assert calls[0][0] is None
        assert calls[0][1] is menu.items[0]

        messages = proc.stdin.messages()
        assert messages[-1]["type"] == "menu"
        assert messages[-1]["items"][0]["checked"] is True
    finally:
        stdout.close_eof()
        proxy.stop()


def test_proxy_action_without_refresh_callback_resends_menu(tmp_path):
    stdout = FakeStdout()
    hits = []
    menu = pystray.Menu(
        pystray.MenuItem("A", lambda icon, item: hits.append(1))
    )
    proxy, captured = _make_proxy(tmp_path, menu=menu, stdout=stdout)
    try:
        proc = captured["proc"]
        assert len(proc.stdin.messages()) == 1
        stdout.feed({"type": "action", "id": 0})
        assert _wait_until(lambda: hits == [1])
        assert _wait_until(lambda: len(proc.stdin.messages()) == 2)
    finally:
        stdout.close_eof()
        proxy.stop()


def test_proxy_action_callback_reentrant_update_menu_is_deferred(tmp_path):
    stdout = FakeStdout()
    calls = []
    refreshes = []
    holder = {}

    def action(icon, item):
        calls.append(1)
        # Callbacks sometimes call SystemTray.update_menu() directly; while
        # an action is being dispatched this must not recurse.
        holder["proxy"].update_menu()

    def refresh():
        refreshes.append(1)
        holder["proxy"].update_menu()

    menu = pystray.Menu(pystray.MenuItem("A", action))
    proxy, captured = _make_proxy(
        tmp_path,
        menu=menu,
        stdout=stdout,
        refresh_callback=refresh,
    )
    holder["proxy"] = proxy
    try:
        proc = captured["proc"]
        assert len(proc.stdin.messages()) == 1
        stdout.feed({"type": "action", "id": 0})
        assert _wait_until(lambda: refreshes == [1])
        assert calls == [1]
        time.sleep(0.1)
        # Initial menu + exactly one refresh send; no loop.
        assert len(proc.stdin.messages()) == 2
    finally:
        stdout.close_eof()
        proxy.stop()


def test_proxy_unknown_action_and_callback_exception_do_not_kill_reader(tmp_path, caplog):
    stdout = FakeStdout()
    processed = []

    def broken(icon, item):
        processed.append(1)
        raise RuntimeError("action boom")

    menu = pystray.Menu(pystray.MenuItem("Broken", broken))
    proxy, captured = _make_proxy(tmp_path, menu=menu, stdout=stdout)
    try:
        with caplog.at_level("WARNING", logger="src.tray.darwin_tray"):
            stdout.feed({"type": "action", "id": 999})
            stdout.feed({"type": "action", "id": 0})
            assert _wait_until(lambda: processed == [1])
            assert _wait_until(
                lambda: any(
                    r.exc_info and "action boom" in str(r.exc_info[1])
                    for r in caplog.records
                )
            )
            assert any(
                "Unknown macOS tray action id" in r.getMessage()
                for r in caplog.records
            )
        # The reader thread survived both errors and still handles lines.
        stdout.feed({"type": "ready"})
        assert _wait_until(lambda: proxy.available is True)
    finally:
        stdout.close_eof()
        proxy.stop()


def test_proxy_reader_eof_marks_unavailable_and_warns(tmp_path, caplog):
    stdout = FakeStdout()
    proxy, captured = _make_proxy(tmp_path, stdout=stdout)
    try:
        assert proxy.available is True
        with caplog.at_level("WARNING", logger="src.tray.darwin_tray"):
            stdout.close_eof()
            assert _wait_until(lambda: proxy.available is False)
            assert any(
                "exited or closed stdout" in r.getMessage()
                for r in caplog.records
            )
    finally:
        proxy.stop()


def test_proxy_reader_handles_malformed_error_and_exit(tmp_path, caplog):
    stdout = FakeStdout()
    proxy, captured = _make_proxy(tmp_path, stdout=stdout)
    try:
        with caplog.at_level("WARNING", logger="src.tray.darwin_tray"):
            stdout.feed("not-json")
            stdout.feed({"type": "error", "message": "child boom"})
            stdout.feed({"type": "exit", "code": 0})
            assert _wait_until(lambda: proxy.available is False)
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "malformed" in text
        assert "child boom" in text
    finally:
        stdout.close_eof()
        proxy.stop()


def test_proxy_stop_sends_stop_closes_stdin_terminates_on_timeout(tmp_path):
    stdout = FakeStdout()
    proxy, captured = _make_proxy(tmp_path, stdout=stdout, hang_on_wait=True)
    proc = captured["proc"]
    try:
        assert proxy.available is True
        proxy.stop()

        messages = proc.stdin.messages()
        assert messages[-1] == {"type": "stop"}
        assert proc.stdin.closed_by_proxy is True
        assert proc.terminated is True
        assert len(proc.wait_calls) == 2
        assert proxy.available is False

        # Idempotent: no more writes/waits.
        proxy.stop()
        assert len(proc.wait_calls) == 2
    finally:
        stdout.close_eof()


def test_proxy_stop_graceful_does_not_terminate(tmp_path):
    stdout = FakeStdout()
    proxy, captured = _make_proxy(tmp_path, stdout=stdout)
    proc = captured["proc"]
    try:
        proxy.stop()
        assert proc.stdin.messages()[-1] == {"type": "stop"}
        assert proc.stdin.closed_by_proxy is True
        assert proc.terminated is False
        assert len(proc.wait_calls) == 1
    finally:
        stdout.close_eof()


def test_proxy_concurrent_writes_are_serialized(tmp_path):
    stdout = FakeStdout()
    proxy, captured = _make_proxy(tmp_path, stdout=stdout)
    proc = captured["proc"]
    image = _icon_image()
    try:
        def writer(index):
            for n in range(20):
                proxy.title = f"Title {index}-{n}"
                proxy.icon = image

        threads = [
            threading.Thread(target=writer, args=(i,)) for i in range(6)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            assert not thread.is_alive()

        messages = proc.stdin.messages()
        assert len(messages) == 6 * 20 * 2
        assert {m["type"] for m in messages} == {"title", "icon"}
        # Every line was valid JSON (messages() would have raised otherwise).
    finally:
        stdout.close_eof()
        proxy.stop()


def test_proxy_builtinmenus_with_stringio_stdout(tmp_path):
    """A plain StringIO stdout with preloaded protocol lines works too."""
    stdout = io.StringIO(
        json.dumps({"type": "ready"}) + "\n"
        + json.dumps({"type": "action", "id": 0}) + "\n"
    )
    hits = []
    menu = pystray.Menu(
        pystray.MenuItem("A", lambda icon, item: hits.append("hit"))
    )
    proxy, captured = _make_proxy(tmp_path, menu=menu, stdout=stdout)
    try:
        proc = captured["proc"]
        assert _wait_until(lambda: hits == ["hit"])
        # Reader reaches EOF after consuming both lines.
        assert _wait_until(lambda: proxy.available is False)
        assert proc.stdin.messages()[0]["type"] == "menu"
    finally:
        proxy.stop()


def test_child_module_imports_on_non_darwin_and_main_refuses(monkeypatch):
    import src.tray.darwin_child as child

    monkeypatch.setattr("sys.platform", "win32")
    with pytest.raises(SystemExit) as excinfo:
        child.main()
    assert "macOS" in str(excinfo.value)


def test_proxy_respects_disable_env(tmp_path, monkeypatch):
    monkeypatch.setenv("SRS_DISABLE_TRAY", "1")
    called = []

    def factory(*args, **kwargs):
        called.append(1)
        return FakeProc()

    proxy = DarwinTrayProxy(
        "speechrecognition",
        popen=factory,
        log_dir=tmp_path,
    )
    assert called == []
    assert proxy.available is False
    proxy.title = "ignored"
    proxy.stop()


# ---------------------------------------------------------------------------
# SystemTray integration and path fixes
# ---------------------------------------------------------------------------


def _menu_tray(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "src.tray.tray.get_log_dir",
        lambda: tmp_path / "speechrecognition" / "logs",
    )
    history = MagicMock(spec=HistoryManager)
    history.get_recent.return_value = []
    return SystemTray(history=history, model_labels={})


def test_system_tray_start_skips_tray_when_disable_env_set(monkeypatch):
    monkeypatch.setenv("SRS_DISABLE_TRAY", "1")
    icon_cls = MagicMock(
        side_effect=AssertionError("pystray.Icon must not be created")
    )
    monkeypatch.setattr("src.tray.tray.pystray.Icon", icon_cls)
    tray = SystemTray.__new__(SystemTray)
    tray.start()
    assert tray._icon is None
    icon_cls.assert_not_called()


def test_system_tray_start_on_darwin_uses_proxy_not_pystray_icon(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("SRS_DISABLE_TRAY", raising=False)
    monkeypatch.setattr("sys.platform", "darwin")
    created = {}

    class FakeProxy:
        def __init__(self, *args, **kwargs):
            created["args"] = args
            created["kwargs"] = kwargs
            self.available = True
            self.stopped = False

        def update_menu(self):
            created["updated"] = True

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(
        "src.tray.darwin_tray.DarwinTrayProxy", FakeProxy
    )
    icon_cls = MagicMock(
        side_effect=AssertionError(
            "pystray.Icon must not be created on darwin"
        )
    )
    monkeypatch.setattr("src.tray.tray.pystray.Icon", icon_cls)

    tray = _menu_tray(monkeypatch, tmp_path)
    tray.start()
    try:
        assert isinstance(tray._icon, FakeProxy)
        assert created["args"][0] == "speechrecognition"
        assert created["args"][2] == "VoxNote - Ready"
        assert callable(created["kwargs"]["refresh_callback"])
        assert created["kwargs"]["refresh_callback"] == tray.update_menu
        icon_cls.assert_not_called()
    finally:
        if tray._icon is not None:
            tray._icon.stop()


def test_system_tray_start_on_darwin_proxy_failure_is_non_fatal(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.delenv("SRS_DISABLE_TRAY", raising=False)
    monkeypatch.setattr("sys.platform", "darwin")

    def boom(*args, **kwargs):
        raise RuntimeError("spawn failed")

    monkeypatch.setattr("src.tray.darwin_tray.DarwinTrayProxy", boom)
    monkeypatch.setattr(
        "src.tray.tray.pystray.Icon",
        MagicMock(side_effect=AssertionError("no pystray.Icon on darwin")),
    )
    tray = _menu_tray(monkeypatch, tmp_path)
    with caplog.at_level("ERROR", logger="src.tray.tray"):
        tray.start()
    assert tray._icon is None
    assert any("continuing without tray" in r.getMessage() for r in caplog.records)


def test_system_tray_start_on_windows_still_uses_pystray_icon(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("SRS_DISABLE_TRAY", raising=False)
    monkeypatch.setattr("sys.platform", "win32")
    fake_icon = MagicMock()
    icon_cls = MagicMock(return_value=fake_icon)
    monkeypatch.setattr("src.tray.tray.pystray.Icon", icon_cls)
    tray = _menu_tray(monkeypatch, tmp_path)
    tray.start()
    icon_cls.assert_called_once()
    fake_icon.run_detached.assert_called_once_with()
    assert tray._icon is fake_icon


def test_streaming_flag_path_uses_log_dir_parent(monkeypatch, tmp_path):
    import src.tray.tray as tray_module

    log_dir = tmp_path / "speechrecognition" / "logs"
    monkeypatch.setattr(
        "src.tray.tray.get_log_dir", lambda: log_dir
    )
    expected = tmp_path / "speechrecognition" / ".selected_streaming"
    for platform in ("win32", "darwin", "linux"):
        monkeypatch.setattr("sys.platform", platform)
        path = tray_module._streaming_flag_path()
        assert Path(path) == expected
        assert Path(path).is_absolute()
        tray = SystemTray.__new__(SystemTray)
        assert Path(tray._streaming_flag_path()) == expected


def test_system_tray_loads_and_persists_streaming_flag(monkeypatch, tmp_path):
    log_dir = tmp_path / "speechrecognition" / "logs"
    log_dir.mkdir(parents=True)
    flag = tmp_path / "speechrecognition" / ".selected_streaming"
    flag.write_text("1", encoding="utf-8")
    monkeypatch.setattr("src.tray.tray.get_log_dir", lambda: log_dir)

    tray = SystemTray(
        history=MagicMock(spec=HistoryManager), model_labels={}
    )
    assert tray._streaming_mode is True

    toggled = []
    tray._on_toggle_streaming = lambda: toggled.append(1)
    tray._can_toggle_streaming = None
    tray._icon = None
    tray._menu_toggle_streaming(None, None)
    assert tray._streaming_mode is False
    assert flag.read_text(encoding="utf-8") == "0"
    assert toggled == [1]


def test_show_logs_opens_log_dir_per_platform(monkeypatch, tmp_path):
    log_dir = tmp_path / "speechrecognition" / "logs"
    log_dir.mkdir(parents=True)
    monkeypatch.setattr("src.tray.tray.get_log_dir", lambda: log_dir)
    tray = SystemTray.__new__(SystemTray)

    # Windows: os.startfile
    monkeypatch.setattr("sys.platform", "win32")
    startfile = MagicMock()
    monkeypatch.setattr("os.startfile", startfile, raising=False)
    tray._show_logs(None, None)
    startfile.assert_called_once_with(str(log_dir))

    # macOS: open
    monkeypatch.setattr("sys.platform", "darwin")
    popen = MagicMock()
    monkeypatch.setattr("subprocess.Popen", popen)
    tray._show_logs(None, None)
    popen.assert_called_once_with(["open", str(log_dir)])

    # Linux/other: xdg-open
    monkeypatch.setattr("sys.platform", "linux")
    popen = MagicMock()
    monkeypatch.setattr("subprocess.Popen", popen)
    tray._show_logs(None, None)
    popen.assert_called_once_with(["xdg-open", str(log_dir)])


def test_show_logs_missing_dir_logs_warning_without_launching(
    monkeypatch, tmp_path, caplog
):
    absent = tmp_path / "absent" / "logs"
    monkeypatch.setattr("src.tray.tray.get_log_dir", lambda: absent)
    monkeypatch.setattr("sys.platform", "darwin")
    popen = MagicMock()
    monkeypatch.setattr("subprocess.Popen", popen)
    tray = SystemTray.__new__(SystemTray)
    with caplog.at_level("WARNING", logger="src.tray.tray"):
        tray._show_logs(None, None)
    popen.assert_not_called()
    assert any("not found" in r.getMessage() for r in caplog.records)
