"""Tests for the Disconnect-from-Host tray action.

The Disconnect-from-Host menu item is the one-click way to forget the
host the user previously paired with.  It must:
- delete .selected_api_endpoint_token from the project root,
- clear ``config.model.api_endpoint.token`` in memory so the next
  /asr call from this same process fails fast instead of replaying
  the stale token,
- switch the active model away from ``api_endpoint`` so the tray
  icon stops showing the blue "api_ready" state,
- refresh the tray menu so the next right-click shows
  "Connect to Host..." instead of "Disconnect from Host".
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.host_identity import generate_host_identity
from src.host_pin import clear_host_pin, save_host_pin
from src.main import Application

_TEST_IDENTITY = generate_host_identity()


def _write_pin(root, token="test-token-123"):
    save_host_pin(root, token, _TEST_IDENTITY.cert_pem, _TEST_IDENTITY.host_id)


def _minimal_app_for_disconnect(tmp_path, monkeypatch):
    """Build an Application via __new__ with just enough state for disconnect."""
    # Patch PROJECT_ROOT so the disconnect path writes into tmp_path,
    # not the real project root.
    monkeypatch.setattr("src.main.PROJECT_ROOT", tmp_path)
    _write_pin(tmp_path)
    token_path = tmp_path / ".selected_api_endpoint_token"

    app = Application.__new__(Application)
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            active="api_endpoint",
            parakeet=SimpleNamespace(),
            api_endpoint=SimpleNamespace(token="test-token-123", url="https://1.2.3.4", port=9000),
            device="auto",
        ),
        app=SimpleNamespace(log_level="INFO"),
    )
    app.logger = MagicMock()
    app.tray = MagicMock()
    app.state = SimpleNamespace(state=__import__("src.state", fromlist=["AppState"]).AppState.IDLE)
    # _select_model is what the disconnect path calls when active was
    # api_endpoint. Mock it so the test does not actually rebuild the
    # TranscriptionService.
    app._select_model = MagicMock()
    app._update_tray_state = MagicMock()
    app._persist = MagicMock()
    return app, token_path


def test_is_paired_with_host_returns_true_when_token_and_pin_exist(tmp_path, monkeypatch):
    monkeypatch.setattr("src.main.PROJECT_ROOT", tmp_path)
    _write_pin(tmp_path, "abc")

    app = Application.__new__(Application)
    app.logger = MagicMock()
    assert app._is_paired_with_host() is True


def test_is_paired_with_host_returns_false_when_no_token_file(tmp_path, monkeypatch):
    monkeypatch.setattr("src.main.PROJECT_ROOT", tmp_path)
    app = Application.__new__(Application)
    app.logger = MagicMock()
    assert app._is_paired_with_host() is False


def test_is_paired_with_host_returns_false_when_token_file_is_blank(tmp_path, monkeypatch):
    monkeypatch.setattr("src.main.PROJECT_ROOT", tmp_path)
    _write_pin(tmp_path, "   \n")
    app = Application.__new__(Application)
    app.logger = MagicMock()
    assert app._is_paired_with_host() is False


def test_is_paired_with_host_requires_cert_and_host_id(tmp_path, monkeypatch):
    monkeypatch.setattr("src.main.PROJECT_ROOT", tmp_path)
    _write_pin(tmp_path, "abc")
    (tmp_path / ".selected_api_endpoint_cert").unlink()
    app = Application.__new__(Application)
    app.logger = MagicMock()
    assert app._is_paired_with_host() is False

    _write_pin(tmp_path, "abc")
    (tmp_path / ".selected_api_endpoint_host_id").unlink()
    assert app._is_paired_with_host() is False


def test_is_paired_with_host_rejects_mismatched_pin(tmp_path, monkeypatch):
    monkeypatch.setattr("src.main.PROJECT_ROOT", tmp_path)
    _write_pin(tmp_path, "abc")
    other = generate_host_identity()
    (tmp_path / ".selected_api_endpoint_host_id").write_text(
        other.host_id, encoding="utf-8"
    )
    app = Application.__new__(Application)
    app.logger = MagicMock()
    assert app._is_paired_with_host() is False


def test_is_paired_with_host_rejects_persisted_http_url(tmp_path, monkeypatch):
    monkeypatch.setattr("src.main.PROJECT_ROOT", tmp_path)
    _write_pin(tmp_path, "abc")
    (tmp_path / ".selected_api_endpoint_url").write_text(
        "http://1.2.3.4", encoding="utf-8"
    )
    app = Application.__new__(Application)
    app.logger = MagicMock()
    assert app._is_paired_with_host() is False


def test_is_paired_with_host_accepts_persisted_https_url(tmp_path, monkeypatch):
    monkeypatch.setattr("src.main.PROJECT_ROOT", tmp_path)
    _write_pin(tmp_path, "abc")
    (tmp_path / ".selected_api_endpoint_url").write_text(
        "https://1.2.3.4", encoding="utf-8"
    )
    app = Application.__new__(Application)
    app.logger = MagicMock()
    assert app._is_paired_with_host() is True


def test_disconnect_from_host_clears_token_cert_and_host_id(tmp_path, monkeypatch):
    app, token_path = _minimal_app_for_disconnect(tmp_path, monkeypatch)
    assert (tmp_path / ".selected_api_endpoint_cert").exists()
    assert (tmp_path / ".selected_api_endpoint_host_id").exists()
    app._disconnect_from_host()
    assert not token_path.exists()
    assert not (tmp_path / ".selected_api_endpoint_cert").exists()
    assert not (tmp_path / ".selected_api_endpoint_host_id").exists()


def test_disconnect_from_host_clears_in_memory_token(tmp_path, monkeypatch):
    app, _ = _minimal_app_for_disconnect(tmp_path, monkeypatch)
    app._disconnect_from_host()
    assert app.config.model.api_endpoint.token == ""


def test_disconnect_from_host_switches_active_model_away_from_api_endpoint(
    tmp_path, monkeypatch
):
    app, _ = _minimal_app_for_disconnect(tmp_path, monkeypatch)
    app._disconnect_from_host()
    # _select_model is called with a local model name (never api_endpoint).
    app._select_model.assert_called_once()
    called_with = app._select_model.call_args.args[0]
    assert called_with != "api_endpoint"


def test_disconnect_from_host_refreshes_tray(tmp_path, monkeypatch):
    app, _ = _minimal_app_for_disconnect(tmp_path, monkeypatch)
    app._disconnect_from_host()
    # The menu rebuilds so the label flips from "Disconnect" back to "Connect".
    app.tray.update_menu.assert_called_once()
    # And the icon color leaves the api_ready state.
    app._update_tray_state.assert_called_once()


def test_disconnect_from_host_handles_missing_token_file_gracefully(
    tmp_path, monkeypatch
):
    """Calling disconnect twice must not crash on the second call."""
    monkeypatch.setattr("src.main.PROJECT_ROOT", tmp_path)
    _write_pin(tmp_path, "abc")

    app = Application.__new__(Application)
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            active="api_endpoint",
            parakeet=SimpleNamespace(),
            api_endpoint=SimpleNamespace(token="abc", url="", port=0),
            device="auto",
        ),
        app=SimpleNamespace(log_level="INFO"),
    )
    app.logger = MagicMock()
    app.tray = MagicMock()
    app.state = SimpleNamespace(state=__import__("src.state", fromlist=["AppState"]).AppState.IDLE)
    app._select_model = MagicMock()
    app._update_tray_state = MagicMock()
    app._persist = MagicMock()

    # First call deletes the file.
    app._disconnect_from_host()
    # Second call on a now-missing file must be a clean no-op for the
    # unlink step; menu and tray state still refresh.
    app._disconnect_from_host()
    assert app.tray.update_menu.call_count == 2
