"""Last-update-applied timestamp tracking and display.

``autoupdate_last_update_at`` marks when a pull happened, not when the new
code actually took effect. The app records ``last_applied_at`` together with
the running build identity on startup and surfaces it in the tray, the tray
tooltip and the Settings dialog.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from src import autoupdate
from src import main as main_module
from src.autoupdate import current_build_identity
from src.main import Application
from src.tray.tray import SystemTray


def _app_stub() -> Application:
    app = Application.__new__(Application)
    app.logger = MagicMock()
    return app


def test_current_build_identity_prefers_git_head(monkeypatch):
    monkeypatch.setattr(autoupdate, "_get_local_head", lambda: "a" * 40)
    identity, label = current_build_identity()
    assert identity == "git:" + "a" * 40
    assert label == "a" * 8


def test_current_build_identity_installed_build_uses_version_and_mtime(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(autoupdate, "_get_local_head", lambda: None)
    monkeypatch.setattr(autoupdate, "PROJECT_ROOT", tmp_path)
    main_py = tmp_path / "src" / "main.py"
    main_py.parent.mkdir(parents=True)
    main_py.write_text("# test\n", encoding="utf-8")

    identity, label = current_build_identity()

    assert identity == f"install:1.0.0:{int(main_py.stat().st_mtime)}"
    assert label == "v1.0.0"


def test_record_update_applied_stamps_once_per_build(monkeypatch):
    app = _app_stub()
    prefs = SimpleNamespace(
        autoupdate_last_applied_at=None,
        autoupdate_last_applied_build=None,
    )
    calls = []

    def _update(**kwargs):
        calls.append(kwargs)
        for key, value in kwargs.items():
            setattr(prefs, key, value)

    monkeypatch.setattr(main_module, "load_user_prefs", lambda: prefs)
    monkeypatch.setattr(main_module, "update_user_pref", _update)
    monkeypatch.setattr(
        autoupdate,
        "current_build_identity",
        lambda: ("git:" + "b" * 40, "b" * 8),
    )

    app._record_update_applied()
    assert len(calls) == 1
    assert prefs.autoupdate_last_applied_build == "git:" + "b" * 40
    first_stamp = prefs.autoupdate_last_applied_at
    assert first_stamp

    # Same build: no rewrite on the next launch.
    app._record_update_applied()
    assert len(calls) == 1
    assert prefs.autoupdate_last_applied_at == first_stamp

    # New build (update pulled and app restarted): stamp again.
    monkeypatch.setattr(
        autoupdate,
        "current_build_identity",
        lambda: ("git:" + "c" * 40, "c" * 8),
    )
    app._record_update_applied()
    assert len(calls) == 2
    assert prefs.autoupdate_last_applied_build == "git:" + "c" * 40


def test_last_applied_label_git_and_installed(monkeypatch):
    app = _app_stub()
    iso = "2026-12-30T12:00:00Z"
    expected_time = (
        datetime.fromisoformat(iso.replace("Z", "+00:00"))
        .astimezone()
        .strftime("%Y-%m-%d %H:%M")
    )

    monkeypatch.setattr(
        main_module,
        "load_user_prefs",
        lambda: SimpleNamespace(
            autoupdate_last_applied_at=iso,
            autoupdate_last_applied_build="git:" + "d" * 40,
        ),
    )
    label = app._get_autoupdate_last_applied_label()
    assert label == f"{expected_time} (dddddddd)"
    assert expected_time in label

    monkeypatch.setattr(
        main_module,
        "load_user_prefs",
        lambda: SimpleNamespace(
            autoupdate_last_applied_at=iso,
            autoupdate_last_applied_build="install:1.0.0:12345",
        ),
    )
    assert app._get_autoupdate_last_applied_label() == f"{expected_time} (v1.0.0)"

    monkeypatch.setattr(
        main_module,
        "load_user_prefs",
        lambda: SimpleNamespace(
            autoupdate_last_applied_at=None,
            autoupdate_last_applied_build=None,
        ),
    )
    assert app._get_autoupdate_last_applied_label() is None


def _make_tray(**overrides):
    history = MagicMock()
    history.get_recent.return_value = []
    defaults = dict(
        history=history,
        model_name="parakeet",
        model_labels={"parakeet": "Parakeet v3"},
    )
    defaults.update(overrides)
    return SystemTray(**defaults)


def _flatten_menu(menu):
    found = []
    queue = list(getattr(menu, "items", []) or [])
    while queue:
        item = queue.pop(0)
        found.append(item)
        sub = getattr(item, "submenu", None)
        if sub is not None:
            queue.extend(getattr(sub, "items", []) or [])
    return found


def _capture_settings_sections(monkeypatch, app):
    import src.settings_dialog as settings_module

    captured = {}

    def factory(*, sections, on_apply=None):
        captured["sections"] = sections
        dialog = MagicMock()
        dialog.is_open = False
        return dialog

    monkeypatch.setattr(settings_module, "SettingsDialog", factory)
    app._show_settings_dialog_impl()
    return captured["sections"]


def test_settings_about_shows_absolute_last_update_applied_label(monkeypatch):
    app = _app_stub()
    app.tray = MagicMock()
    app._settings_dialog = None
    monkeypatch.setattr(
        main_module,
        "load_user_prefs",
        lambda: SimpleNamespace(
            autoupdate_last_applied_at="2026-12-30T14:05:00Z",
            autoupdate_last_applied_build="git:" + "e" * 40,
            autoupdate_last_check_at=None,
        ),
    )
    sections = _capture_settings_sections(monkeypatch, app)
    about = next(s for s in sections if s.title == "About VoxNote")
    applied = next(
        c for c in about.controls if c.get("label") == "Last update applied:"
    )
    assert applied["kind"] == "label"
    expected_time = (
        datetime.fromisoformat("2026-12-30T14:05:00+00:00")
        .astimezone()
        .strftime("%Y-%m-%d %H:%M")
    )
    assert applied["get_value"]() == f"{expected_time} (eeeeeeee)"


def test_settings_about_shows_last_update_applied_never_without_timestamp(
    monkeypatch,
):
    app = _app_stub()
    app.tray = MagicMock()
    app._settings_dialog = None
    monkeypatch.setattr(
        main_module,
        "load_user_prefs",
        lambda: SimpleNamespace(
            autoupdate_last_applied_at=None,
            autoupdate_last_applied_build=None,
            autoupdate_last_check_at=None,
        ),
    )
    sections = _capture_settings_sections(monkeypatch, app)
    about = next(s for s in sections if s.title == "About VoxNote")
    applied = next(
        c for c in about.controls if c.get("label") == "Last update applied:"
    )
    assert applied["get_value"]() == "never"


def test_tray_menu_no_longer_contains_last_update_applied_label():
    tray = _make_tray(
        get_autoupdate_last_applied=lambda: "2026-12-30 14:05 (e9ebb6f)",
    )
    items = _flatten_menu(tray._build_menu())
    assert not [
        it
        for it in items
        if "Last update applied" in getattr(it, "text", "")
    ]


def test_tray_tooltip_includes_last_update_applied():
    tray = _make_tray(
        get_autoupdate_last_applied=lambda: "2026-12-30 14:05 (e9ebb6f)",
    )
    tray._icon = MagicMock()
    tray.set_state("ready")
    assert "Last update applied: 2026-12-30 14:05 (e9ebb6f)" in tray._icon.title
