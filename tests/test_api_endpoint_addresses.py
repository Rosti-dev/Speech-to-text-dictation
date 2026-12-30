"""Alternate client routes for the API endpoint model."""

from __future__ import annotations

import textwrap

import pytest

from src.config import load_config
from src.models.api_endpoint import parse_endpoint_urls
from src.pairing_ui import PairingClientError


def test_parse_alternates_accepts_commas_spaces_and_semicolons():
    assert parse_endpoint_urls(
        "100.64.0.5, https://192.168.1.5:9100; 10.0.0.2\notherhost",
        9000,
    ) == [
        "https://100.64.0.5:9000",
        "https://192.168.1.5:9100",
        "https://10.0.0.2:9000",
        "https://otherhost:9000",
    ]


def test_parse_alternates_excludes_primary_and_deduplicates():
    assert parse_endpoint_urls(
        "192.168.1.5, 192.168.1.5, https://192.168.1.5:9000, 100.64.0.5",
        9000,
        exclude="https://192.168.1.5",
    ) == ["https://100.64.0.5:9000"]


def test_parse_alternates_empty_input():
    assert parse_endpoint_urls("", 9000) == []
    assert parse_endpoint_urls(" , ; \n", 9000) == []


def test_parse_alternates_rejects_unsafe_targets_and_invalid_ports():
    for bad in (
        "127.0.0.1",
        "localhost",
        "172.20.1.5",
        "[::1]",
        "192.168.1.9:99999",
    ):
        with pytest.raises(ValueError):
            parse_endpoint_urls(f"100.64.0.5, {bad}", 9000)


def test_pairing_error_exposes_http_status():
    assert PairingClientError("network down").status is None
    assert PairingClientError("bad pin", status=401).status == 401


def _config(tmp_path, body: str):
    path = tmp_path / "config.yaml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return load_config(str(path))


def test_config_accepts_fallback_url_list(tmp_path):
    cfg = _config(
        tmp_path,
        """
        model:
          active: api_endpoint
          api_endpoint:
            url: "https://192.0.2.9"
            fallback_urls:
              - "100.64.0.5"
              - "https://192.0.2.9:9000"
        """,
    )

    assert cfg.model.api_endpoint.fallback_urls == [
        "100.64.0.5",
        "https://192.0.2.9:9000",
    ]


def test_config_accepts_comma_separated_fallback_urls(tmp_path):
    cfg = _config(
        tmp_path,
        """
        model:
          active: api_endpoint
          api_endpoint:
            fallback_urls: "100.64.0.5, 10.0.0.2"
        """,
    )

    assert cfg.model.api_endpoint.fallback_urls == [
        "100.64.0.5",
        "10.0.0.2",
    ]


def test_all_fallbacks_use_persisted_when_present():
    import json
    from types import SimpleNamespace

    from src.main import Application

    app = Application.__new__(Application)
    app._load_persisted = lambda key, default="": (
        json.dumps(["https://100.64.0.5:9000"])
        if key == "api_endpoint_urls"
        else default
    )
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            api_endpoint=SimpleNamespace(
                fallback_urls=["https://10.0.0.2:9000"]
            )
        )
    )

    # A saved list is authoritative; config defaults are only the seed.
    assert app._all_api_endpoint_fallback_urls() == [
        "https://100.64.0.5:9000"
    ]


def test_all_fallbacks_seed_from_config_without_persisted_list():
    from types import SimpleNamespace

    from src.main import Application

    app = Application.__new__(Application)
    app._load_persisted = lambda key, default="": default
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            api_endpoint=SimpleNamespace(
                fallback_urls=["https://10.0.0.2:9000"]
            )
        )
    )

    assert app._all_api_endpoint_fallback_urls() == [
        "https://10.0.0.2:9000"
    ]


def test_all_fallbacks_sanitize_bare_config_fallback_without_persisted_key():
    from types import SimpleNamespace

    from src.main import Application

    app = Application.__new__(Application)
    app._load_persisted = lambda key, default="": default
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            api_endpoint=SimpleNamespace(
                url="https://192.0.2.9",
                port=9100,
                fallback_urls=["100.64.0.5"],
            )
        )
    )

    assert app._all_api_endpoint_fallback_urls() == [
        "https://100.64.0.5:9100"
    ]


def _app_for_endpoint_settings(*, active="parakeet"):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from src.main import Application

    app = Application.__new__(Application)
    store: dict[str, str] = {}
    app._load_persisted = lambda key, default="": store.get(key, default)
    app._persist = lambda key, value: store.__setitem__(key, value)
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            active=active,
            api_endpoint=SimpleNamespace(
                url="https://127.0.0.1",
                port=9000,
                token="",
                timeout_seconds=120.0,
                fallback_urls=[],
            ),
        )
    )
    app.state = SimpleNamespace(state="idle")
    app.logger = MagicMock()
    app.tray = MagicMock()
    app._select_model = MagicMock()
    app._store = store
    return app


def test_set_api_endpoint_settings_normalizes_and_persists():
    import json

    app = _app_for_endpoint_settings()

    result = app._set_api_endpoint_settings(
        "192.0.2.9",
        "9000",
        ["100.64.0.5", "https://192.0.2.9"],
        source="test",
    )

    assert result == (
        "https://192.0.2.9",
        9000,
        ["https://100.64.0.5:9000"],
    )
    assert app._store["api_endpoint_url"] == "https://192.0.2.9"
    assert app._store["api_endpoint_port"] == "9000"
    assert json.loads(app._store["api_endpoint_urls"]) == [
        "https://100.64.0.5:9000"
    ]
    app._select_model.assert_not_called()


def _wait_until(predicate, timeout=2.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def test_set_api_endpoint_settings_reconnects_when_active():
    app = _app_for_endpoint_settings(active="api_endpoint")

    app._set_api_endpoint_settings("100.64.0.5", 9000, [], source="test")

    assert _wait_until(lambda: app._select_model.called)
    app._select_model.assert_called_once_with("api_endpoint")


def test_set_api_endpoint_settings_reconnects_with_single_trimmed_fallback():
    """Settings "Save & reconnect" after removing most alternates."""
    app = _app_for_endpoint_settings(active="api_endpoint")

    result = app._set_api_endpoint_settings(
        "https://192.0.2.9",
        9000,
        ["100.64.0.5", "192.0.2.9"],
        source="settings_dialog",
    )

    assert result == (
        "https://192.0.2.9",
        9000,
        ["https://100.64.0.5:9000"],
    )
    assert _wait_until(lambda: app._select_model.called)
    app._select_model.assert_called_once_with("api_endpoint")


def test_set_api_endpoint_settings_does_not_block_on_reconnect():
    """Save & reconnect must return immediately even if reconnect stalls."""
    import threading
    import time

    app = _app_for_endpoint_settings(active="api_endpoint")
    started = threading.Event()
    release = threading.Event()

    def _slow_select(name):
        started.set()
        release.wait(5.0)

    app._select_model = _slow_select
    try:
        begin = time.monotonic()
        app._set_api_endpoint_settings(
            "100.64.0.5", 9000, [], source="settings_dialog"
        )
        elapsed = time.monotonic() - begin
        assert elapsed < 1.0
        assert started.wait(2.0)
    finally:
        release.set()


@pytest.mark.parametrize(
    "bad",
    [
        "127.0.0.1",
        "localhost",
        "172.20.1.5",
        "[::1]",
        "192.168.1.9:99999",
    ],
)
def test_set_api_endpoint_settings_rejects_unsafe_fallback(bad):
    app = _app_for_endpoint_settings()

    with pytest.raises(ValueError):
        app._set_api_endpoint_settings(
            "192.0.2.9", 9000, ["100.64.0.5", bad], source="settings_dialog"
        )

    assert "api_endpoint_url" not in app._store
    assert "api_endpoint_urls" not in app._store


def test_set_api_endpoint_settings_rejects_bad_port():
    import pytest

    app = _app_for_endpoint_settings()

    with pytest.raises(ValueError, match="Port must be"):
        app._set_api_endpoint_settings("192.0.2.9", "abc", [])


def test_build_api_endpoint_section_shape():
    from src.settings_dialog import build_api_endpoint_section

    section = build_api_endpoint_section(
        lambda: ("https://192.0.2.9", 9000, []),
        lambda url, port, fallbacks: (url, port, fallbacks),
    )

    assert section.title == "Remote Host (API Endpoint)"
    assert len(section.controls) == 1
    assert section.controls[0]["kind"] == "endpoint"


def test_build_host_output_section_shape():
    from src.settings_dialog import build_host_output_section

    section = build_host_output_section(
        lambda: False,
        lambda enabled: None,
    )

    assert section.title == "Host API (This Machine)"
    assert len(section.controls) == 1
    assert section.controls[0]["kind"] == "checkbox"
    assert "dangerous" in section.controls[0]["label"].lower()


def test_host_output_pref_is_applied_at_startup(monkeypatch):
    from types import SimpleNamespace

    from src import api_server
    from src.main import Application

    app = Application.__new__(Application)
    app.config = SimpleNamespace(
        api_host=SimpleNamespace(allow_remote_host_output=False)
    )
    app.logger = SimpleNamespace(info=lambda *a, **k: None)
    fake_prefs = SimpleNamespace(
        api_host=SimpleNamespace(allow_remote_host_output=True)
    )
    monkeypatch.setattr(
        "src.main.load_user_prefs", lambda: fake_prefs
    )
    monkeypatch.setattr(api_server, "_allow_remote_host_output", None)

    assert app._apply_remote_host_output_pref() is True
    assert app.config.api_host.allow_remote_host_output is True
    assert api_server._remote_host_output_allowed() is True


def test_host_remote_output_defaults_off(tmp_path):
    cfg = _config(
        tmp_path,
        """
        api_host:
          enabled: true
        """,
    )
    assert cfg.api_host.allow_remote_host_output is False


def test_host_remote_output_string_false_is_off(tmp_path):
    cfg = _config(
        tmp_path,
        """
        api_host:
          allow_remote_host_output: "false"
        """,
    )
    assert cfg.api_host.allow_remote_host_output is False


def test_host_remote_output_true_is_on(tmp_path):
    cfg = _config(
        tmp_path,
        """
        api_host:
          allow_remote_host_output: true
        """,
    )
    assert cfg.api_host.allow_remote_host_output is True


def test_parse_alternates_rejects_explicit_http():
    import pytest

    with pytest.raises(ValueError) as exc_info:
        parse_endpoint_urls("host, http://insecure:9000", 9000)
    assert "https" in str(exc_info.value).lower()


def test_set_api_endpoint_settings_rejects_http():
    import pytest

    app = _app_for_endpoint_settings()
    with pytest.raises(ValueError) as exc_info:
        app._set_api_endpoint_settings("http://192.0.2.9", 9000, [])
    assert "https" in str(exc_info.value).lower()
    assert "re-pair" in str(exc_info.value).lower()
    assert "api_endpoint_url" not in app._store


def test_set_api_endpoint_settings_rejects_http_fallback():
    import pytest

    app = _app_for_endpoint_settings()
    with pytest.raises(ValueError):
        app._set_api_endpoint_settings(
            "192.0.2.9", 9000, ["https://ok:9000", "http://insecure:9000"]
        )


def test_api_endpoint_section_mentions_https():
    from src.settings_dialog import build_api_endpoint_section

    section = build_api_endpoint_section(
        lambda: ("https://192.0.2.9", 9000, []),
        lambda url, port, fallbacks: (url, port, fallbacks),
    )
    assert "https" in section.description.lower()


def test_config_default_api_endpoint_url_is_https():
    from src.config import APIEndpointConfig

    assert APIEndpointConfig().url == "https://127.0.0.1"
