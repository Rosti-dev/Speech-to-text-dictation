"""Client API-endpoint fallback policy tests.

Covers the strict fallback allowlist (no loopback/link-local/172.16/12),
deterministic failover probe order, Tailscale-only learned routes, scoped
learned-route persistence/suppression, and liveness-persist wiring.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.host_identity import generate_host_identity
from src.models import api_endpoint

TEST_CERT_PEM = generate_host_identity().cert_pem


def _policy_adapter() -> api_endpoint.APIEndpointAdapter:
    adapter = api_endpoint.APIEndpointAdapter()
    adapter._pinned_cert_pem = TEST_CERT_PEM
    return adapter


def _health(loaded: bool = True, **extra) -> dict:
    payload = {
        "status": "ok",
        "model": "parakeet",
        "model_loaded": loaded,
        "model_ready": loaded,
    }
    payload.update(extra)
    return payload


def _record_sleeps(monkeypatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(
        api_endpoint.time, "sleep", lambda seconds: sleeps.append(seconds)
    )
    return sleeps


def _make_app(
    persisted: dict | None = None,
    *,
    url: str = "https://192.168.1.9",
    port: int = 9000,
    fallbacks: list[str] | None = None,
    active: str = "api_endpoint",
):
    from src.main import Application

    app = Application.__new__(Application)
    store = dict(persisted or {})
    app._load_persisted = lambda key, default="": store.get(key, default)
    app._persist = lambda key, value: store.__setitem__(key, value)
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            active=active,
            api_endpoint=SimpleNamespace(
                url=url,
                port=port,
                token="tok",
                timeout_seconds=120.0,
                fallback_urls=list(fallbacks or []),
            ),
        ),
        audio=SimpleNamespace(sample_rate=16000),
    )
    app.logger = MagicMock()
    app.transcription = MagicMock()
    app.transcription._adapter.advertised_base_urls = []
    app.state = SimpleNamespace(state="idle")
    app.tray = MagicMock()
    app._select_model = MagicMock()
    app._store = store
    return app


# ---------------------------------------------------------------------
# Fallback URL validation
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "",
        "127.0.0.1",
        "127.1",
        "2130706433",
        "0x7f.0.0.1",
        "0x7f.1",
        "0177.0.0.1",
        "localhost",
        "localhost.",
        "foo.localhost",
        "0.0.0.0",
        "169.254.1.1",
        "224.0.0.1",
        "172.16.5.4",
        "172.31.255.1",
        "https://127.0.0.1:9000",
        "https://localhost:9000",
        "https://localhost.:9000",
        "https://[::1]:9000",
        "https://[::ffff:172.17.16.1]:9000",
        "https://[::ffff:127.0.0.1]:9000",
        "https://[fe80::1]:9000",
        "https://[ff02::1]:9000",
        "http://192.168.1.9:9000",
    ],
)
def test_is_valid_fallback_url_rejects_unsafe_targets(value):
    assert api_endpoint.is_valid_fallback_url(value) is False


@pytest.mark.parametrize(
    "value",
    [
        "192.168.1.9",
        "10.0.0.2",
        "100.64.0.1",
        "100.83.5.81",
        "host.example",
        "otherhost",
        "mypc.tailnet.ts.net",
        "172.15.255.254",
        "172.32.0.1",
        "https://192.168.1.9:9000",
        "https://100.64.0.5:9100",
    ],
)
def test_is_valid_fallback_url_allows_safe_targets(value):
    assert api_endpoint.is_valid_fallback_url(value) is True


def test_canonical_host_strips_case_dots_brackets():
    assert api_endpoint._canonical_host("Example.COM.") == "example.com"
    assert api_endpoint._canonical_host("[::1]") == "::1"


def test_sanitize_fallback_urls_normalizes_filters_and_dedupes():
    assert api_endpoint.sanitize_fallback_urls(
        [
            "100.64.0.5",
            "https://100.64.0.5:9000",
            "https://192.168.1.9",  # primary
            "127.0.0.1",
            "http://insecure:9000",
            "https://otherhost:9100",
        ],
        9000,
        "https://192.168.1.9",
    ) == ["https://100.64.0.5:9000", "https://otherhost:9100"]


def test_is_tailscale_ip_only_matches_cgnat_range():
    assert api_endpoint._is_tailscale_ip("100.64.0.1") is True
    assert api_endpoint._is_tailscale_ip("100.127.255.254") is True
    assert api_endpoint._is_tailscale_ip("100.63.255.255") is False
    assert api_endpoint._is_tailscale_ip("100.128.0.1") is False
    assert api_endpoint._is_tailscale_ip("192.168.1.9") is False
    assert api_endpoint._is_tailscale_ip("not-an-ip") is False


# ---------------------------------------------------------------------
# load(): drop unsafe fallbacks, deterministic probe order
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "primary",
    ["https://172.20.0.5", "https://127.0.0.1"],
)
def test_load_drops_invalid_fallbacks_with_warning_and_uses_primary(
    primary, monkeypatch, caplog
):
    adapter = _policy_adapter()
    request = MagicMock(return_value=_health(True))
    monkeypatch.setattr(adapter, "_request_json", request)
    fallbacks = [
        "https://127.0.0.1:9000",
        "https://localhost:9000",
        "https://[::1]:9000",
        "https://172.17.16.1:9000",
        "http://bad:9000",
        "https://192.168.1.50:9000",
    ]
    with caplog.at_level(
        logging.WARNING, logger="src.models.api_endpoint"
    ):
        adapter.load(
            url=primary,
            port=9000,
            pinned_cert_pem=TEST_CERT_PEM,
            fallback_urls=fallbacks,
        )
    assert adapter.is_loaded is True
    assert adapter._base_url == f"{primary}:9000"
    assert adapter._fallback_urls == ["https://192.168.1.50:9000"]
    request.assert_called_once()
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert sum("Ignoring invalid fallback route" in m for m in warnings) >= 5


def test_load_primary_dead_fallback_ready_wins_without_sleep(monkeypatch):
    adapter = _policy_adapter()
    sleeps = _record_sleeps(monkeypatch)

    def route(*_a, **_kw):
        if adapter._base_url.startswith("https://192.168.1.9"):
            raise RuntimeError("connection refused")
        return _health(True)

    monkeypatch.setattr(adapter, "_request_json", route)
    adapter.load(
        url="https://192.168.1.9",
        port=9000,
        pinned_cert_pem=TEST_CERT_PEM,
        fallback_urls=["https://100.64.0.5:9000"],
    )
    assert adapter.is_loaded is True
    assert adapter._base_url == "https://100.64.0.5:9000"
    assert sleeps == []


def test_load_primary_dead_fallback_loading_raises_without_sleep(monkeypatch):
    adapter = _policy_adapter()
    sleeps = _record_sleeps(monkeypatch)

    def route(*_a, **_kw):
        if adapter._base_url.startswith("https://192.168.1.9"):
            raise RuntimeError("connection refused")
        return _health(False)

    monkeypatch.setattr(adapter, "_request_json", route)
    with pytest.raises(RuntimeError, match="still loading"):
        adapter.load(
            url="https://192.168.1.9",
            port=9000,
            pinned_cert_pem=TEST_CERT_PEM,
            fallback_urls=["https://100.64.0.5:9000"],
        )
    assert adapter.is_host_model_loading is True
    assert adapter.is_loaded is False
    assert adapter._base_url == "https://100.64.0.5:9000"
    assert sleeps == []


def test_load_primary_loading_fallback_dead_raises_without_sleep(monkeypatch):
    adapter = _policy_adapter()
    sleeps = _record_sleeps(monkeypatch)

    def route(*_a, **_kw):
        if adapter._base_url.startswith("https://192.168.1.9"):
            return _health(False)
        raise RuntimeError("connection refused")

    monkeypatch.setattr(adapter, "_request_json", route)
    with pytest.raises(RuntimeError, match="still loading"):
        adapter.load(
            url="https://192.168.1.9",
            port=9000,
            pinned_cert_pem=TEST_CERT_PEM,
            fallback_urls=["https://100.64.0.5:9000"],
        )
    assert adapter.is_host_model_loading is True
    assert adapter.is_loaded is False
    assert adapter._base_url == "https://192.168.1.9:9000"
    assert sleeps == []


def test_load_all_dead_retries_primary_with_2s_and_4s_sleeps(monkeypatch):
    adapter = _policy_adapter()
    sleeps = _record_sleeps(monkeypatch)

    def route(*_a, **_kw):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(adapter, "_request_json", route)
    with pytest.raises(RuntimeError) as exc_info:
        adapter.load(
            url="https://192.168.1.9",
            port=9000,
            pinned_cert_pem=TEST_CERT_PEM,
            fallback_urls=["https://100.64.0.5:9000"],
        )
    assert str(exc_info.value) == (
        "API endpoint is not reachable: https://192.168.1.9:9000"
    )
    assert exc_info.value.__cause__ is not None
    assert sleeps == [2, 4]
    assert adapter.is_loaded is False
    assert adapter.is_host_model_loading is False
    assert adapter._base_url == "https://192.168.1.9:9000"


def test_load_api_endpoint_error_from_fallback_propagates(monkeypatch):
    adapter = _policy_adapter()
    sleeps = _record_sleeps(monkeypatch)

    def route(*_a, **_kw):
        if adapter._base_url.startswith("https://192.168.1.9"):
            raise RuntimeError("connection refused")
        raise api_endpoint.APIEndpointError("Host identity changed; re-pair.")

    monkeypatch.setattr(adapter, "_request_json", route)
    with pytest.raises(api_endpoint.APIEndpointError, match="re-pair"):
        adapter.load(
            url="https://192.168.1.9",
            port=9000,
            pinned_cert_pem=TEST_CERT_PEM,
            fallback_urls=["https://100.64.0.5:9000"],
        )
    assert adapter._base_url == "https://192.168.1.9:9000"
    assert sleeps == []


def test_load_api_endpoint_error_from_loading_reprobe_propagates(monkeypatch):
    adapter = _policy_adapter()
    sleeps = _record_sleeps(monkeypatch)
    calls = {"n": 0}

    def route(*_a, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return _health(False)
        raise api_endpoint.APIEndpointError("Host identity changed; re-pair.")

    monkeypatch.setattr(adapter, "_request_json", route)
    with pytest.raises(api_endpoint.APIEndpointError, match="re-pair"):
        adapter.load(
            url="https://192.168.1.9",
            port=9000,
            pinned_cert_pem=TEST_CERT_PEM,
        )
    assert calls["n"] == 2
    assert adapter._base_url == "https://192.168.1.9:9000"
    assert sleeps == []


def test_load_learns_only_tailscale_even_when_equal_to_current_base(monkeypatch):
    adapter = _policy_adapter()
    payload = _health(
        True,
        addresses=["192.168.1.5", "100.64.0.1", "100.64.0.1", "10.0.0.5"],
    )
    monkeypatch.setattr(adapter, "_request_json", lambda *a, **kw: payload)
    adapter.load(
        url="https://100.64.0.1",
        port=9000,
        pinned_cert_pem=TEST_CERT_PEM,
    )
    assert adapter.advertised_base_urls == ["https://100.64.0.1:9000"]


# ---------------------------------------------------------------------
# Learned-route scope persistence / suppression
# ---------------------------------------------------------------------


def test_persist_learned_endpoint_urls_records_primary_scope():
    app = _make_app(
        {
            "api_endpoint_url": "https://192.168.1.9",
            "api_endpoint_port": "9000",
        }
    )
    app.transcription._adapter.advertised_base_urls = [
        "https://10.0.0.5:9000",
        "https://100.64.0.9:9000",
    ]
    app._persist_learned_endpoint_urls()
    assert json.loads(app._store["api_endpoint_learned_urls"]) == [
        "https://100.64.0.9:9000"
    ]
    assert app._store["api_endpoint_learned_host"] == "192.168.1.9:9000"


def test_failover_via_tailscale_persists_and_reconnects(monkeypatch):
    app = _make_app(
        {
            "api_endpoint_url": "https://192.168.1.9",
            "api_endpoint_port": "9000",
            "api_endpoint_urls": json.dumps(["https://100.64.0.5:9000"]),
        }
    )
    adapter = _policy_adapter()

    def route(*_a, **_kw):
        if adapter._base_url.startswith("https://192.168.1.9"):
            raise RuntimeError("LAN dead")
        return _health(
            True,
            addresses=["192.168.1.9", "100.64.0.5"],
        )

    monkeypatch.setattr(adapter, "_request_json", route)
    sleeps = _record_sleeps(monkeypatch)
    first_fallbacks = app._all_api_endpoint_fallback_urls()
    assert first_fallbacks == ["https://100.64.0.5:9000"]
    adapter.load(
        url="https://192.168.1.9",
        port=9000,
        pinned_cert_pem=TEST_CERT_PEM,
        fallback_urls=first_fallbacks,
    )
    assert adapter._base_url == "https://100.64.0.5:9000"
    assert sleeps == []

    app.transcription._adapter = adapter
    app._persist_learned_endpoint_urls()
    assert json.loads(app._store["api_endpoint_learned_urls"]) == [
        "https://100.64.0.5:9000"
    ]
    assert app._store["api_endpoint_learned_host"] == "192.168.1.9:9000"

    next_fallbacks = app._all_api_endpoint_fallback_urls()
    assert next_fallbacks == ["https://100.64.0.5:9000"]
    second = _policy_adapter()

    def second_route(*_a, **_kw):
        if second._base_url.startswith("https://192.168.1.9"):
            raise RuntimeError("LAN dead")
        return _health(True)

    monkeypatch.setattr(second, "_request_json", second_route)
    second.load(
        url="https://192.168.1.9",
        port=9000,
        pinned_cert_pem=TEST_CERT_PEM,
        fallback_urls=next_fallbacks,
    )
    assert second._base_url == "https://100.64.0.5:9000"
    assert sleeps == []


def test_ui_removal_suppresses_route_and_relearn_does_not_readd():
    app = _make_app(
        {
            "api_endpoint_url": "https://192.168.1.9",
            "api_endpoint_port": "9000",
            "api_endpoint_urls": "[]",
            "api_endpoint_learned_urls": json.dumps(
                ["https://100.64.0.5:9000"]
            ),
            "api_endpoint_learned_host": "192.168.1.9:9000",
        },
        active="parakeet",
    )
    app._set_api_endpoint_settings("192.168.1.9", 9000, [])
    assert json.loads(app._store["api_endpoint_learned_urls"]) == []
    assert app._store["api_endpoint_learned_host"] == ""
    assert json.loads(app._store["api_endpoint_learned_suppressed"]) == [
        "100.64.0.5"
    ]
    assert (
        app._store["api_endpoint_learned_suppressed_scope"]
        == "192.168.1.9:9000"
    )
    assert app._all_api_endpoint_fallback_urls() == []

    # A later /health advertisement must not resurrect the removed route.
    app.transcription._adapter.advertised_base_urls = [
        "https://100.64.0.5:9000"
    ]
    app._persist_learned_endpoint_urls()
    assert json.loads(app._store["api_endpoint_learned_urls"]) == []
    assert app._all_api_endpoint_fallback_urls() == []


def test_repair_to_new_host_clears_learned_and_suppressed():
    app = _make_app(
        {
            "api_endpoint_url": "https://192.168.1.9",
            "api_endpoint_port": "9000",
            "api_endpoint_urls": "[]",
            "api_endpoint_learned_urls": json.dumps(
                ["https://100.64.0.5:9000"]
            ),
            "api_endpoint_learned_host": "192.168.1.9:9000",
            "api_endpoint_learned_suppressed": json.dumps(["100.64.0.6"]),
            "api_endpoint_learned_suppressed_scope": "192.168.1.9:9000",
        }
    )
    app._persist_paired_endpoint(
        "https://192.168.1.20",
        9443,
        ["https://100.64.0.9:9443"],
        "new-token",
    )
    assert json.loads(app._store["api_endpoint_learned_urls"]) == []
    assert app._store["api_endpoint_learned_host"] == ""
    assert json.loads(app._store["api_endpoint_learned_suppressed"]) == []
    assert (
        app._store["api_endpoint_learned_suppressed_scope"]
        == "192.168.1.20:9443"
    )
    assert app._store["api_endpoint_url"] == "https://192.168.1.20"
    assert app._store["api_endpoint_port"] == "9443"
    assert json.loads(app._store["api_endpoint_urls"]) == [
        "https://100.64.0.9:9443"
    ]
    assert app.config.model.api_endpoint.url == "https://192.168.1.20"
    assert app.config.model.api_endpoint.port == 9443
    assert app.config.model.api_endpoint.token == "new-token"
    assert app._all_api_endpoint_fallback_urls() == [
        "https://100.64.0.9:9443"
    ]


def test_config_primary_installs_scope_matching_effective_primary():
    app = _make_app(
        {},
        url="https://192.168.1.9",
        port=9000,
    )
    app.transcription._adapter.advertised_base_urls = [
        "https://100.64.0.7:9000"
    ]
    app._persist_learned_endpoint_urls()
    assert app._store["api_endpoint_learned_host"] == "192.168.1.9:9000"
    assert app._all_api_endpoint_fallback_urls() == [
        "https://100.64.0.7:9000"
    ]


def test_port_change_invalidates_old_scope_and_suppression():
    app = _make_app(
        {
            "api_endpoint_url": "https://192.168.1.9",
            "api_endpoint_port": "9000",
            "api_endpoint_urls": "[]",
            "api_endpoint_learned_urls": json.dumps(
                ["https://100.64.0.5:9000"]
            ),
            "api_endpoint_learned_host": "192.168.1.9:9000",
            "api_endpoint_learned_suppressed": json.dumps(["100.64.0.6"]),
            "api_endpoint_learned_suppressed_scope": "192.168.1.9:9000",
        },
        active="parakeet",
    )
    app._set_api_endpoint_settings("192.168.1.9", 9001, [])
    assert json.loads(app._store["api_endpoint_learned_urls"]) == []
    assert app._store["api_endpoint_learned_host"] == ""
    assert json.loads(app._store["api_endpoint_learned_suppressed"]) == []
    assert (
        app._store["api_endpoint_learned_suppressed_scope"]
        == "192.168.1.9:9001"
    )
    assert app._all_api_endpoint_fallback_urls() == []

    # Old-scope learned data is ignored even if it lingers on disk.
    stale = _make_app(
        {
            "api_endpoint_url": "https://192.168.1.9",
            "api_endpoint_port": "9000",
            "api_endpoint_learned_urls": json.dumps(
                ["https://100.64.0.5:9000"]
            ),
            "api_endpoint_learned_host": "192.168.1.9:9001",
        }
    )
    assert stale._all_api_endpoint_fallback_urls() == []


def test_legacy_persisted_junk_is_cleaned_and_rewritten():
    app = _make_app(
        {
            "api_endpoint_url": "https://192.168.1.9",
            "api_endpoint_urls": "{not-json",
        },
        fallbacks=["https://10.0.0.2:9000"],
    )
    assert app._all_api_endpoint_fallback_urls() == []
    assert app._store["api_endpoint_urls"] == "[]"

    app2 = _make_app(
        {
            "api_endpoint_url": "https://192.168.1.9",
            "api_endpoint_urls": json.dumps(
                [
                    "http://insecure:9000",
                    "127.0.0.1",
                    "100.64.0.5",
                    "https://100.64.0.5:9000",
                ]
            ),
        }
    )
    assert app2._all_api_endpoint_fallback_urls() == [
        "https://100.64.0.5:9000"
    ]
    assert json.loads(app2._store["api_endpoint_urls"]) == [
        "https://100.64.0.5:9000"
    ]


def test_legacy_persisted_same_lan_stale_addresses_are_dropped_once():
    app = _make_app(
        {
            "api_endpoint_url": "https://192.168.1.9",
            "api_endpoint_port": "9000",
            "api_endpoint_urls": json.dumps(
                [
                    "https://192.168.1.204:9000",
                    "https://192.168.1.9:9000",
                    "https://100.64.0.5:9000",
                    "https://10.0.0.2:9000",
                ]
            ),
        }
    )
    assert app._all_api_endpoint_fallback_urls() == [
        "https://100.64.0.5:9000",
        "https://10.0.0.2:9000",
    ]
    assert json.loads(app._store["api_endpoint_urls"]) == [
        "https://100.64.0.5:9000",
        "https://10.0.0.2:9000",
    ]

    # A list saved by current code (learned keys present, even empty) is
    # authoritative: the user can explicitly keep a same-/24 alternate.
    explicit = _make_app(
        {
            "api_endpoint_url": "https://192.168.1.9",
            "api_endpoint_port": "9000",
            "api_endpoint_urls": json.dumps(
                ["https://192.168.1.204:9000"]
            ),
            "api_endpoint_learned_host": "",
            "api_endpoint_learned_urls": "[]",
            "api_endpoint_learned_suppressed": "[]",
            "api_endpoint_learned_suppressed_scope": "192.168.1.9:9000",
        }
    )
    assert explicit._all_api_endpoint_fallback_urls() == [
        "https://192.168.1.204:9000"
    ]


def test_persisted_empty_list_is_authoritative_over_config_fallbacks():
    app = _make_app(
        {
            "api_endpoint_url": "https://192.168.1.9",
            "api_endpoint_urls": "[]",
        },
        fallbacks=["100.64.0.5"],
    )
    assert app._all_api_endpoint_fallback_urls() == []
    assert app._store["api_endpoint_urls"] == "[]"


# ---------------------------------------------------------------------
# Liveness persistence hook
# ---------------------------------------------------------------------


def test_liveness_check_persists_learned_urls_when_alive():
    app = _make_app({})
    app._enforce_remote_output_permission = MagicMock()
    app._persist_learned_endpoint_urls = MagicMock()
    adapter = MagicMock()
    adapter.check_host_alive.return_value = True
    app.transcription._adapter = adapter

    assert app._host_liveness_check_once() is True
    app._enforce_remote_output_permission.assert_called_once()
    app._persist_learned_endpoint_urls.assert_called_once()


def test_liveness_check_persists_learned_urls_when_dead():
    app = _make_app({})
    app._persist_learned_endpoint_urls = MagicMock()
    app._api_endpoint_kwargs = lambda: {"url": "https://192.168.1.9"}
    app._update_tray_state = MagicMock()
    app._retry_api_endpoint_async = MagicMock()
    app._model_is_loaded = True
    app._client_is_connecting = False
    adapter = MagicMock()
    adapter.check_host_alive.return_value = False
    app.transcription._adapter = adapter

    assert app._host_liveness_check_once() is False
    app._persist_learned_endpoint_urls.assert_called_once()
    app._retry_api_endpoint_async.assert_called_once()
