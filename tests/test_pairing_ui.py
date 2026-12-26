"""Tests for the pairing-UI helpers in :mod:`src.pairing_ui`.

Covers:

* In-process host helpers (start/status/decide/cancel, session_view).
* URL normalization (HTTPS default, explicit http rejected).
* Method 3 client flow against a real TLS server running the FastAPI app:
  begin -> locally computed matching code == host session code -> phone
  confirm -> host Allow -> /pair/me confirmation -> token returned only
  after /pair/me succeeds.
* Wrong certificate / host_id mismatches fail closed.
* Denied / expired / cancel errors.
* Legacy hidden PIN fallback over HTTPS, including payload shape and
  /pair/me confirmation.
* Tokens/codes/claim tokens never appear in log output.

A real TLS :class:`HTTPServer` is used for this module because the helper
pins the host certificate from the TLS handshake and appends the user-supplied
port to bare hostnames.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src import api_server
from src.host_identity import generate_host_identity, get_identity
from src.pairing_ui import (
    CANCELABLE_SESSION_STATES,
    POPUP_REQUEST_STATES,
    HostEndpointRow,
    PairingClientError,
    RemotePairingCandidate,
    _build_pair_complete_url,
    begin_remote_pairing,
    build_host_endpoint_urls,
    can_cancel_session,
    cancel_session_local,
    complete_pairing_remote,
    complete_remote_pairing,
    current_session_local,
    decide_session_local,
    enumerate_host_endpoint_rows,
    list_live_sessions_local,
    pairing_mode_status_local,
    role_label,
    session_status_local,
    session_view,
    set_pairing_mode_local,
    should_auto_renew_session,
    should_show_request_popup,
    start_pairing_local,
)


def _mock_service() -> MagicMock:
    svc = MagicMock()
    svc.model_name = "parakeet"
    svc.is_model_loaded = True
    svc.available_models = ["parakeet", "moonshine"]
    svc.transcribe.return_value = "mock transcript"
    return svc


@pytest.fixture
def pairing_store(tmp_path: Path) -> Path:
    path = tmp_path / ".paired_api_clients.json"
    api_server.set_pairing_storage_path(path)
    api_server.set_api_key(None)
    api_server._pair_start_hits.clear()
    api_server._pair_begin_hits.clear()
    api_server.set_external_service(_mock_service())
    api_server._pairing = None
    yield path
    api_server.set_external_service(None)
    api_server.set_pairing_storage_path(None)
    api_server._pair_start_hits.clear()
    api_server._pair_begin_hits.clear()
    api_server._pairing = None


def _claim_phone(
    device_name: str = "Pixel", platform: str = "android"
) -> dict:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from src.pairing import b64url_encode

    key = ec.generate_private_key(ec.SECP256R1())
    der = key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return api_server.get_pairing().begin_pairing(
        device_name,
        platform,
        b64url_encode(os.urandom(16)),
        b64url_encode(der),
    )


class _ApiProxyHandler(BaseHTTPRequestHandler):
    """Forwards ``/pair/*`` calls to the in-process FastAPI app."""

    def do_GET(self):  # noqa: N802
        self._proxy("GET")

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length) if length else b""
        self._proxy("POST", body)

    def _proxy(self, method: str, body: bytes = b"") -> None:
        app = api_server.app
        scope = {
            "type": "http",
            "method": method,
            "path": self.path,
            "raw_path": self.path.encode("latin-1"),
            "query_string": b"",
            "headers": [
                (k.lower().encode("latin-1"), v.encode("latin-1"))
                for k, v in self.headers.items()
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
        }

        sent_status = {"status": 500, "body": b""}
        response_body = bytearray()
        response_status_holder = {"status": 500}
        response_headers_holder: dict[str, str] = {}

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                response_status_holder["status"] = int(message["status"])
                for k, v in message.get("headers", []):
                    response_headers_holder[k.decode("latin-1").lower()] = v.decode("latin-1")
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    sent_status["status"] = response_status_holder["status"]
                    sent_status["body"] = bytes(response_body)

        async def call_app():
            await app(scope, receive, send)

        try:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(call_app())
            finally:
                loop.close()
        except Exception as exc:  # pragma: no cover - defensive
            sent_status["status"] = 502
            sent_status["body"] = f"proxy error: {exc}".encode("utf-8")

        self.send_response(sent_status["status"])
        if "content-type" not in response_headers_holder:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(sent_status["body"])))
        self.end_headers()
        self.wfile.write(sent_status["body"])

    def log_message(self, format, *args):  # silence the test server
        return


def _serve_tls(identity, handler_cls):
    materialized = identity.materialize_ssl_files()
    certfile, keyfile = materialized.__enter__()
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile, keyfile)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def stop() -> None:
        server.shutdown()
        server.server_close()
        try:
            materialized.__exit__(None, None, None)
        except Exception:
            pass

    return server, stop


@pytest.fixture
def api_server_running(pairing_store: Path):
    """Real TLS server proxying /pair/* to the in-process FastAPI app."""
    identity = get_identity()
    server = HTTPServer(("127.0.0.1", 0), _ApiProxyHandler)
    materialized = identity.materialize_ssl_files()
    certfile, keyfile = materialized.__enter__()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile, keyfile)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], identity
    finally:
        server.shutdown()
        server.server_close()
        try:
            materialized.__exit__(None, None, None)
        except Exception:
            pass


class TestLocalSessionHelpers:
    def test_start_returns_session_dict_and_role(self) -> None:
        result = start_pairing_local(name_hint="unit-test")
        assert set(result.keys()) >= {
            "session_id",
            "pin",
            "expires_at",
            "expires_in",
            "max_attempts",
            "role",
        }
        assert result["role"] == "guest"
        assert isinstance(result["pin"], str)
        assert len(result["pin"]) == 12
        assert isinstance(result["session_id"], str)
        assert result["expires_in"] > 0

        owner = start_pairing_local(role="owner")
        assert owner["role"] == "owner"
        # Starting a new session cancels the previous one.
        old = session_status_local(result["session_id"])
        assert old is not None and old["state"] == "cancelled"

    def test_session_status_decide_and_cancel(self) -> None:
        started = start_pairing_local(role="guest")
        sid = started["session_id"]
        status = session_status_local(sid)
        assert status is not None
        assert status["state"] == "created"
        assert status["code"] is None

        decided = decide_session_local(sid, False)
        assert decided["state"] == "denied"
        assert session_status_local(sid)["state"] == "denied"
        # cancel is idempotent on terminal sessions
        assert cancel_session_local(sid) is None


@pytest.mark.usefixtures("pairing_store")
class TestCancelSessionLocal:
    def test_cancel_created_returns_cancelled_status(self) -> None:
        started = start_pairing_local()
        sid = started["session_id"]
        result = cancel_session_local(sid)
        assert result is not None
        assert result["state"] == "cancelled"
        assert session_status_local(sid)["state"] == "cancelled"
        assert cancel_session_local(sid) is None

    def test_cancel_approved_returns_none_and_keeps_approved(self) -> None:
        started = start_pairing_local(role="owner")
        sid = started["session_id"]
        begun = _claim_phone()
        manager = api_server.get_pairing()
        manager.complete_pairing_sas(sid, begun["claim_token"])
        decide_session_local(sid, True)
        assert session_status_local(sid)["state"] == "approved"

        assert cancel_session_local(sid) is None
        assert session_status_local(sid)["state"] == "approved"

        # The phone can still complete the already-approved session.
        completed = manager.complete_pairing_sas(sid, begun["claim_token"])
        assert completed["status"] == "approved"
        assert completed["token"]
        assert session_status_local(sid)["state"] == "consumed"

    def test_cancel_terminal_returns_none(self) -> None:
        started = start_pairing_local()
        sid = started["session_id"]
        decide_session_local(sid, False)
        assert cancel_session_local(sid) is None
        assert session_status_local(sid)["state"] == "denied"

        started2 = start_pairing_local()
        sid2 = started2["session_id"]
        begun = _claim_phone()
        manager = api_server.get_pairing()
        manager.complete_pairing_sas(sid2, begun["claim_token"])
        decide_session_local(sid2, True)
        manager.complete_pairing_sas(sid2, begun["claim_token"])
        assert session_status_local(sid2)["state"] == "consumed"
        assert cancel_session_local(sid2) is None
        assert session_status_local(sid2)["state"] == "consumed"


@pytest.mark.usefixtures("pairing_store")
class TestCurrentSessionLocal:
    def test_current_session_tracks_live_session_until_consumed(self) -> None:
        assert current_session_local() is None

        started = start_pairing_local(role="owner")
        sid = started["session_id"]
        current = current_session_local()
        assert current is not None
        assert current["session_id"] == sid
        assert current["state"] == "created"
        assert current["role"] == "owner"

        begun = _claim_phone()
        assert current_session_local()["state"] == "claimed"

        manager = api_server.get_pairing()
        manager.complete_pairing_sas(sid, begun["claim_token"])
        assert current_session_local()["state"] == "phone_confirmed"

        decide_session_local(sid, True)
        assert current_session_local()["state"] == "approved"

        manager.complete_pairing_sas(sid, begun["claim_token"])
        assert current_session_local() is None

        denied = start_pairing_local()
        decide_session_local(denied["session_id"], False)
        assert current_session_local() is None


@pytest.mark.usefixtures("pairing_store")
class TestPairingModeLocalHelpers:
    def test_status_set_and_live_sessions_wrappers(self) -> None:
        status = pairing_mode_status_local()
        assert status == {
            "enabled": False,
            "expires_at": None,
            "expires_in": 0,
            "indefinite": False,
            "pending_requests": 0,
            "allow_owner": False,
        }
        enabled = set_pairing_mode_local(
            True, ttl_seconds=60, allow_owner=True
        )
        assert enabled["enabled"] is True
        assert enabled["expires_in"] == 60
        assert enabled["indefinite"] is False
        assert enabled["allow_owner"] is True
        assert pairing_mode_status_local()["enabled"] is True

        begun = _claim_phone()
        live = list_live_sessions_local()
        assert len(live) == 1
        assert live[0]["session_id"] == begun["session_id"]
        assert live[0]["origin"] == "phone"
        assert live[0]["state"] == "claimed"
        assert live[0]["role"] == "guest"
        assert "claim_token" not in live[0]
        assert pairing_mode_status_local()["pending_requests"] == 1

        disabled = set_pairing_mode_local(False, allow_owner=False)
        assert disabled["enabled"] is False
        assert disabled["expires_in"] == 0
        assert disabled["allow_owner"] is False
        assert list_live_sessions_local() == []
        status = session_status_local(begun["session_id"])
        assert status is not None and status["state"] == "cancelled"

    def test_set_invalid_ttl_wraps_protocol_error(self) -> None:
        with pytest.raises(PairingClientError) as exc_info:
            set_pairing_mode_local(True, ttl_seconds=7201)
        assert exc_info.value.status == 400
        assert exc_info.value.code == "pair_invalid_claim"
        assert pairing_mode_status_local()["enabled"] is False

    def test_set_enabled_true_indefinite_and_owner_toggle(self) -> None:
        status = set_pairing_mode_local(True)
        assert status["enabled"] is True
        assert status["indefinite"] is True
        assert status["expires_at"] is None
        assert status["expires_in"] is None
        assert status["allow_owner"] is False

        toggled = set_pairing_mode_local(False, allow_owner=True)
        assert toggled["enabled"] is False
        assert toggled["allow_owner"] is True

    def test_should_show_request_popup(self) -> None:
        assert POPUP_REQUEST_STATES == frozenset(
            {"claimed", "phone_confirmed"}
        )
        requests = [
            {"session_id": "s0", "state": "created", "origin": "host"},
            {"session_id": "s1", "state": "claimed", "origin": "phone"},
            {
                "session_id": "s2",
                "state": "phone_confirmed",
                "origin": "phone",
            },
            {"session_id": "s3", "state": "approved", "origin": "phone"},
            {"session_id": "s4", "state": "claimed", "origin": "phone"},
        ]
        assert should_show_request_popup(False, requests, set()) is None
        assert (
            should_show_request_popup(True, requests, set())["session_id"]
            == "s1"
        )
        assert (
            should_show_request_popup(True, requests, {"s1"})["session_id"]
            == "s2"
        )
        assert (
            should_show_request_popup(
                True, requests, {"s1", "s2"}
            )["session_id"]
            == "s4"
        )
        assert (
            should_show_request_popup(
                True, requests, {"s1", "s2", "s4"}
            )
            is None
        )
        assert (
            should_show_request_popup(
                True, [{"session_id": "a", "state": "approved"}], set()
            )
            is None
        )
        assert should_show_request_popup(True, [], set()) is None
        # Mode off stays silent even with an unseen eligible request.
        assert (
            should_show_request_popup(
                False, [{"session_id": "s1", "state": "claimed"}], set()
            )
            is None
        )


class TestSessionPolicyHelpers:
    def test_cancelable_states_constant(self) -> None:
        assert CANCELABLE_SESSION_STATES == frozenset(
            {"created", "claimed", "phone_confirmed"}
        )

    @pytest.mark.parametrize(
        "state", ["created", "claimed", "phone_confirmed"]
    )
    def test_can_cancel_live_states(self, state: str) -> None:
        assert can_cancel_session(state) is True

    @pytest.mark.parametrize(
        "state",
        [
            "approved",
            "denied",
            "cancelled",
            "expired",
            "consumed",
            "missing",
            "",
        ],
    )
    def test_cannot_cancel_other_states(self, state: str) -> None:
        assert can_cancel_session(state) is False

    def test_auto_renew_only_expired_with_remaining_budget(self) -> None:
        assert should_auto_renew_session("expired", auto_renews_used=0) is True
        assert should_auto_renew_session("expired", auto_renews_used=1) is False
        assert (
            should_auto_renew_session(
                "expired", auto_renews_used=1, max_auto_renews=2
            )
            is True
        )
        for state in (
            "created",
            "claimed",
            "phone_confirmed",
            "approved",
            "denied",
            "cancelled",
            "consumed",
            "missing",
        ):
            assert (
                should_auto_renew_session(state, auto_renews_used=0) is False
            )


class TestHostEndpointRows:
    def test_wildcard_orders_lan_before_tailscale_and_recommends_lan(
        self,
    ) -> None:
        entries = [
            ("100.83.5.81", "Tailscale"),
            ("172.31.224.1", "vEthernet"),
            ("192.168.1.9", "WLAN"),
        ]
        rows = enumerate_host_endpoint_rows(
            "0.0.0.0", 9000, entries=entries
        )
        assert [row.ip for row in rows] == [
            "192.168.1.9",
            "172.31.224.1",
            "100.83.5.81",
        ]
        assert rows[0] == HostEndpointRow(
            url="https://192.168.1.9:9000",
            ip="192.168.1.9",
            label="LAN",
            reachable=True,
            recommended=True,
        )
        assert rows[1].label == "LAN"
        assert rows[1].recommended is False

        tailscale = next(
            row for row in rows if row.ip == "100.83.5.81"
        )
        assert tailscale.label == "Tailscale"
        assert tailscale.url == "https://100.83.5.81:9000"
        assert tailscale.reachable is True
        assert tailscale.recommended is False
        assert all(row.reachable for row in rows)
        assert sum(1 for row in rows if row.recommended) == 1

    def test_specific_bind_returns_only_bound_row(self) -> None:
        rows = enumerate_host_endpoint_rows(
            "192.168.1.9",
            9443,
            entries=[
                ("192.168.1.9", "WLAN"),
                ("100.83.5.81", "Tailscale"),
            ],
        )
        assert rows == [
            HostEndpointRow(
                url="https://192.168.1.9:9443",
                ip="192.168.1.9",
                label="LAN",
                reachable=True,
                recommended=True,
            )
        ]

    def test_loopback_bind_marks_rows_unreachable(self) -> None:
        entries = [
            ("192.168.1.9", "WLAN"),
            ("100.83.5.81", "Tailscale"),
        ]
        rows = enumerate_host_endpoint_rows(
            "127.0.0.1", 9000, entries=entries
        )
        assert len(rows) == 3
        assert rows[0].url == "https://127.0.0.1:9000"
        assert rows[0].reachable is False
        assert rows[0].recommended is False
        assert all(row.reachable is False for row in rows)
        assert rows[1].ip == "192.168.1.9"
        assert rows[1].recommended is True
        assert [row.ip for row in rows[1:]] == [
            "192.168.1.9",
            "100.83.5.81",
        ]

    def test_tailscale_interface_name_labels_row(self) -> None:
        rows = enumerate_host_endpoint_rows(
            "0.0.0.0",
            9000,
            entries=[("192.168.1.9", "Tailscale")],
        )
        assert rows[0].label == "Tailscale"
        assert rows[0].recommended is True

    def test_default_entries_use_host_addresses(self, monkeypatch) -> None:
        from src import host_addresses

        monkeypatch.setattr(
            host_addresses,
            "enumerate_host_ipv4_entries",
            lambda: [("192.168.1.9", "WLAN")],
        )
        rows = enumerate_host_endpoint_rows("0.0.0.0", 9000)
        assert len(rows) == 1
        assert rows[0].url == "https://192.168.1.9:9000"
        assert rows[0].label == "LAN"
        assert rows[0].recommended is True


class TestHostAddresses:
    def test_filters_virtual_and_link_local_adapters(
        self, monkeypatch
    ) -> None:
        import socket
        from types import SimpleNamespace

        import psutil

        from src import host_addresses

        def _addr(ip):
            return SimpleNamespace(family=socket.AF_INET, address=ip)

        monkeypatch.setattr(
            psutil,
            "net_if_addrs",
            lambda: {
                "vEthernet (Default Switch)": [_addr("172.17.128.1")],
                "wgpia0": [_addr("10.14.7.211")],
                "Open-VPN": [_addr("10.8.0.6")],
                "WLAN": [_addr("192.168.1.9")],
                "Tailscale": [_addr("100.83.5.81")],
                "Loopback Pseudo-Interface 1": [_addr("127.0.0.1")],
                "Ethernet": [_addr("169.254.209.107")],
            },
        )
        assert host_addresses.enumerate_host_ipv4_entries() == [
            ("192.168.1.9", "WLAN"),
            ("100.83.5.81", "Tailscale"),
        ]
        assert host_addresses.host_lan_ips() == [
            "192.168.1.9",
            "100.83.5.81",
        ]


class TestSessionView:
    def test_created_hides_code_and_disables_allow(self) -> None:
        view = session_view(
            {
                "state": "created",
                "role": "guest",
                "code": None,
                "phone_confirmed": False,
                "expires_in": 120,
            }
        )
        assert view.state == "created"
        assert view.code_visible is False
        assert view.code == ""
        assert view.allow_enabled is False
        assert view.deny_enabled is True
        assert view.terminal is False
        assert "Pair with host" in view.detail
        assert "Codes match" in view.detail
        assert "Allow here" in view.detail

    def test_claimed_shows_code_but_allow_disabled(self) -> None:
        view = session_view(
            {
                "state": "claimed",
                "role": "owner",
                "device_name": "Pixel",
                "platform": "android",
                "source_ip": "192.0.2.7",
                "code": "ABCD-EFGH-JK23",
                "phone_confirmed": False,
                "expires_in": 90,
            }
        )
        assert view.code == "ABCD-EFGH-JK23"
        assert view.code_visible is True
        assert "Pixel" in view.detail
        assert "android" in view.detail
        assert "192.0.2.7" in view.detail
        assert "On the phone tap 'Codes match'" in view.detail
        assert "Allow here" in view.detail
        assert view.allow_enabled is False
        assert view.deny_enabled is True
        assert view.role == "owner"

    def test_approved_waits_for_phone_and_stays_open(self) -> None:
        view = session_view(
            {
                "state": "approved",
                "role": "guest",
                "device_name": "Pixel",
                "platform": "android",
                "code": "ABCD-EFGH-JK23",
                "phone_confirmed": True,
                "expires_in": 30,
            }
        )
        assert view.terminal is False
        assert view.allow_enabled is False
        assert view.deny_enabled is False
        assert "Keep this window open" in view.detail
        assert "waiting for the phone to finish" in view.detail

    def test_phone_confirmed_enables_allow(self) -> None:
        view = session_view(
            {
                "state": "phone_confirmed",
                "role": "guest",
                "device_name": "Pixel",
                "platform": "android",
                "source_ip": "192.0.2.7",
                "code": "ABCD-EFGH-JK23",
                "phone_confirmed": True,
                "expires_in": 60,
            }
        )
        assert view.allow_enabled is True
        assert view.deny_enabled is True
        assert view.terminal is False

    def test_allow_requires_phone_confirmed_flag(self) -> None:
        view = session_view(
            {
                "state": "phone_confirmed",
                "role": "guest",
                "code": "ABCD-EFGH-JK23",
                "phone_confirmed": False,
                "expires_in": 60,
            }
        )
        assert view.allow_enabled is False

    @pytest.mark.parametrize(
        "state", ["consumed", "denied", "expired", "cancelled", "approved"]
    )
    def test_terminal_or_decided_states_disable_allow(self, state: str) -> None:
        view = session_view(
            {
                "state": state,
                "role": "guest",
                "code": "ABCD-EFGH-JK23",
                "phone_confirmed": True,
                "expires_in": 0,
            }
        )
        assert view.allow_enabled is False
        if state == "approved":
            assert view.terminal is False
        else:
            assert view.terminal is True

    def test_missing_status(self) -> None:
        view = session_view(None)
        assert view.state == "missing"
        assert view.allow_enabled is False
        assert view.terminal is True
        assert view.code_visible is False

    def test_claimed_detail_includes_role_guest_and_owner(self) -> None:
        guest = session_view(
            {
                "state": "claimed",
                "role": "guest",
                "device_name": "Pixel",
                "platform": "android",
                "source_ip": "192.0.2.7",
                "code": "ABCD-EFGH-JK23",
                "phone_confirmed": False,
                "expires_in": 90,
            }
        )
        assert (
            "wants to pair as Guest (transcription only)" in guest.detail
        )
        owner = session_view(
            {
                "state": "claimed",
                "role": "owner",
                "device_name": "Pixel",
                "platform": "android",
                "source_ip": "192.0.2.7",
                "code": "ABCD-EFGH-JK23",
                "phone_confirmed": False,
                "expires_in": 90,
            }
        )
        assert (
            "wants to pair as Owner device (PC output)" in owner.detail
        )
        for view in (guest, owner):
            assert "Pixel" in view.detail
            assert "android" in view.detail
            assert "192.0.2.7" in view.detail
            assert "Compare the code" in view.detail
            assert "Codes match" in view.detail
            assert "On the phone tap 'Codes match'" in view.detail
            assert "Allow here" in view.detail
            assert view.allow_enabled is False
            assert view.deny_enabled is True

    def test_phone_confirmed_and_approved_detail_include_role(self) -> None:
        confirmed = session_view(
            {
                "state": "phone_confirmed",
                "role": "owner",
                "device_name": "Pixel",
                "platform": "android",
                "source_ip": "192.0.2.7",
                "code": "ABCD-EFGH-JK23",
                "phone_confirmed": True,
                "expires_in": 60,
            }
        )
        assert "On the phone tap 'Codes match'" in confirmed.detail
        assert (
            "wants to pair as Owner device (PC output)" in confirmed.detail
        )
        assert "Owner (PC output)" in confirmed.detail
        assert confirmed.allow_enabled is True
        assert confirmed.deny_enabled is True

        approved = session_view(
            {
                "state": "approved",
                "role": "guest",
                "device_name": "Pixel",
                "platform": "android",
                "source_ip": "192.0.2.7",
                "code": "ABCD-EFGH-JK23",
                "phone_confirmed": True,
                "expires_in": 30,
            }
        )
        assert (
            "wants to pair as Guest (transcription only)" in approved.detail
        )
        assert "waiting for the phone to finish" in approved.detail
        assert "Keep this window open" in approved.detail
        assert approved.allow_enabled is False
        assert approved.deny_enabled is False

    def test_role_label_helper(self) -> None:
        assert role_label("guest") == "Guest (transcription only)"
        assert role_label("owner") == "Owner (PC output)"
        assert role_label("") == "Guest (transcription only)"
        assert role_label(None) == "Guest (transcription only)"


class TestHostEndpointUrls:
    def test_any_bind_uses_https_lan_rows(self) -> None:
        rows = build_host_endpoint_urls(
            "0.0.0.0", 9000, ["192.168.1.20", "100.64.0.5"]
        )
        assert rows == [
            ("https://192.168.1.20:9000", True),
            ("https://100.64.0.5:9000", True),
        ]

    def test_loopback_bind_warns_unreachable_and_uses_https(self) -> None:
        rows = build_host_endpoint_urls("127.0.0.1", 9000, ["192.168.1.20"])
        assert rows == [
            ("https://127.0.0.1:9000", False),
            ("https://192.168.1.20:9000", False),
        ]

    def test_specific_lan_bind(self) -> None:
        rows = build_host_endpoint_urls("192.168.1.50", 9000, [])
        assert rows == [("https://192.168.1.50:9000", True)]


class TestBuildPairCompleteUrl:
    @pytest.mark.parametrize(
        "host, port, expected",
        [
            ("127.0.0.1", 9000, "https://127.0.0.1:9000/pair/complete"),
            ("192.0.2.10", 9000, "https://192.0.2.10:9000/pair/complete"),
            ("example.com", 1234, "https://example.com:1234/pair/complete"),
            (
                "https://host.example",
                443,
                "https://host.example:443/pair/complete",
            ),
            ("", 9000, "https://127.0.0.1:9000/pair/complete"),
        ],
    )
    def test_url_construction(self, host: str, port: int, expected: str) -> None:
        assert _build_pair_complete_url(host, port) == expected

    def test_preserves_explicit_port(self) -> None:
        assert (
            _build_pair_complete_url("https://10.0.0.5:7777", 9000)
            == "https://10.0.0.5:7777/pair/complete"
        )

    @pytest.mark.parametrize(
        "host",
        ["http://10.0.0.5", "http://127.0.0.1:9000", "ftp://host"],
    )
    def test_rejects_non_https(self, host: str) -> None:
        with pytest.raises(ValueError) as exc_info:
            _build_pair_complete_url(host, 9000)
        assert "https" in str(exc_info.value).lower()


class TestBeginRemotePairing:
    def test_begin_returns_candidate_matching_host_session(
        self, api_server_running
    ) -> None:
        port, identity = api_server_running
        started = start_pairing_local(role="owner")
        candidate = begin_remote_pairing(
            host="127.0.0.1", port=port, device_name="Laptop"
        )
        assert isinstance(candidate, RemotePairingCandidate)
        assert candidate.host_id == identity.host_id
        assert candidate.base_url == f"https://127.0.0.1:{port}"
        assert candidate.role == "owner"
        assert candidate.device_name == "Laptop"
        assert candidate.platform == "windows"
        assert candidate.cert_pem.strip() == identity.cert_pem.strip()
        assert len(candidate.code) == 14
        parts = candidate.code.split("-")
        assert [len(p) for p in parts] == [4, 4, 4]
        assert candidate.code.replace("-", "").isalnum()

        status = session_status_local(candidate.session_id)
        assert status is not None
        assert status["state"] == "claimed"
        assert status["device_name"] == "Laptop"
        assert status["code"] == candidate.code
        assert candidate.session_id == started["session_id"]

    def test_begin_rejects_http_url(self) -> None:
        with pytest.raises(PairingClientError) as exc_info:
            begin_remote_pairing("http://127.0.0.1", 9000, "Laptop")
        assert "https" in str(exc_info.value).lower()
        assert exc_info.value.code == "https_required"

    def test_begin_owner_request_with_mode_allow_owner(
        self, api_server_running
    ) -> None:
        port, _identity = api_server_running
        set_pairing_mode_local(True, ttl_seconds=60, allow_owner=True)
        candidate = begin_remote_pairing(
            "127.0.0.1", port, "Owner Phone", role="owner"
        )
        assert candidate.role == "owner"
        status = session_status_local(candidate.session_id)
        assert status is not None
        assert status["state"] == "claimed"
        assert status["role"] == "owner"
        assert status["code"] == candidate.code

    def test_begin_owner_request_denied_maps_403(self, api_server_running) -> None:
        port, _identity = api_server_running
        set_pairing_mode_local(True, ttl_seconds=60, allow_owner=False)
        with pytest.raises(PairingClientError) as exc_info:
            begin_remote_pairing(
                "127.0.0.1", port, "Owner Phone", role="owner"
            )
        assert exc_info.value.status == 403
        assert exc_info.value.code == "pair_role_not_allowed"
        assert "owner" in str(exc_info.value).lower()

    def test_begin_host_origin_role_wins_over_requested_role(
        self, api_server_running
    ) -> None:
        port, _identity = api_server_running
        started = start_pairing_local(role="guest")
        candidate = begin_remote_pairing(
            "127.0.0.1", port, "Laptop", role="owner"
        )
        assert candidate.session_id == started["session_id"]
        assert candidate.role == "guest"
        status = session_status_local(candidate.session_id)
        assert status is not None
        assert status["role"] == "guest"
        assert status["code"] == candidate.code

    def test_begin_invalid_requested_role_falls_back_to_guest(
        self, api_server_running
    ) -> None:
        port, _identity = api_server_running
        set_pairing_mode_local(True, ttl_seconds=60, allow_owner=True)
        candidate = begin_remote_pairing(
            "127.0.0.1", port, "Laptop", role="admin"
        )
        assert candidate.role == "guest"
        status = session_status_local(candidate.session_id)
        assert status is not None
        assert status["role"] == "guest"
        assert status["code"] == candidate.code

    def test_begin_phone_origin_busy_maps_429(
        self, api_server_running
    ) -> None:
        port, _identity = api_server_running
        set_pairing_mode_local(True, ttl_seconds=60)
        for index in range(4):
            _claim_phone(device_name=f"Phone {index}")
        with pytest.raises(PairingClientError) as exc_info:
            begin_remote_pairing("127.0.0.1", port, "Laptop")
        assert exc_info.value.status == 429
        assert exc_info.value.code == "pair_busy"

    def test_begin_without_active_session_or_mode_reports_mode_off(
        self, api_server_running
    ) -> None:
        port, _identity = api_server_running
        with pytest.raises(PairingClientError) as exc_info:
            begin_remote_pairing("127.0.0.1", port, "Laptop")
        assert exc_info.value.status == 409
        assert exc_info.value.code == "pair_mode_off"

    def test_begin_rejects_host_id_mismatch(self) -> None:
        server_identity = generate_host_identity()
        other_identity = generate_host_identity()

        class _MismatchHandler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                self.rfile.read(length)
                body = json.dumps(
                    {
                        "session_id": "a" * 32,
                        "claim_token": "b" * 43,
                        "role": "guest",
                        "host_id": other_identity.host_id,
                        "host_nonce": "nonce",
                        "host_eph_pub": "pub",
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                return

        server, stop = _serve_tls(server_identity, _MismatchHandler)
        try:
            with pytest.raises(PairingClientError) as exc_info:
                begin_remote_pairing(
                    "127.0.0.1", server.server_address[1], "Laptop", timeout=5
                )
            assert exc_info.value.code == "pair_host_id_mismatch"
            assert "identity" in str(exc_info.value).lower()
        finally:
            stop()


class TestCompleteRemotePairing:
    def test_sas_flow_approves_after_phone_confirm_and_allow(
        self, api_server_running
    ) -> None:
        port, identity = api_server_running
        start_pairing_local(role="owner")
        candidate = begin_remote_pairing(
            host="127.0.0.1", port=port, device_name="Laptop"
        )

        outcome: dict[str, object] = {}

        def _complete() -> None:
            try:
                outcome["response"] = complete_remote_pairing(
                    candidate, timeout=10.0, poll_interval=0.05
                )
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = exc

        thread = threading.Thread(target=_complete, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            status = session_status_local(candidate.session_id)
            if status and status.get("phone_confirmed"):
                break
            time.sleep(0.03)
        status = session_status_local(candidate.session_id)
        assert status is not None and status["phone_confirmed"] is True
        assert status["state"] == "phone_confirmed"
        decide_session_local(candidate.session_id, True)
        thread.join(10.0)
        assert "error" not in outcome, outcome.get("error")
        response = outcome["response"]
        assert isinstance(response, dict)
        assert response["token"]
        assert response["device_id"]
        assert response["name"] == "Laptop"
        assert response["role"] == "owner"
        assert response["host_id"] == identity.host_id
        assert response["cert_pem"].strip() == identity.cert_pem.strip()
        assert response["scopes"] == ["transcribe", "remote_output"]
        assert response["remote_output_allowed"] is True

        # /pair/me must have run and confirmed the device.
        devices = api_server.get_pairing().list_devices()
        assert len(devices) == 1
        assert devices[0]["device_id"] == response["device_id"]
        assert devices[0]["confirmed_at"] is not None

    def test_denied_raises_clear_error(self, api_server_running) -> None:
        port, _identity = api_server_running
        start_pairing_local()
        candidate = begin_remote_pairing("127.0.0.1", port, "Laptop")
        decide_session_local(candidate.session_id, False)
        with pytest.raises(PairingClientError) as exc_info:
            complete_remote_pairing(
                candidate, timeout=2.0, poll_interval=0.05
            )
        assert exc_info.value.status == 403
        assert exc_info.value.code == "pair_denied"
        assert "denied" in str(exc_info.value).lower()

    def test_pair_expired_error_maps_status_and_code(self) -> None:
        identity = generate_host_identity()

        class _ExpiredHandler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                self.rfile.read(length)
                body = json.dumps(
                    {
                        "detail": {
                            "code": "pair_expired",
                            "message": "Pairing session expired",
                        }
                    }
                ).encode("utf-8")
                self.send_response(410)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                return

        server, stop = _serve_tls(identity, _ExpiredHandler)
        try:
            candidate = RemotePairingCandidate(
                host="127.0.0.1",
                port=server.server_address[1],
                base_url=f"https://127.0.0.1:{server.server_address[1]}",
                cert_pem=identity.cert_pem,
                host_id=identity.host_id,
                session_id="a" * 32,
                claim_token="b" * 43,
                role="guest",
                code="ABCD-EFGH-JK23",
                device_name="Laptop",
                platform="windows",
            )
            with pytest.raises(PairingClientError) as exc_info:
                complete_remote_pairing(
                    candidate, timeout=2.0, poll_interval=0.05
                )
            assert exc_info.value.status == 410
            assert exc_info.value.code == "pair_expired"
        finally:
            stop()

    def test_wrong_pinned_cert_rejected_fail_closed(self) -> None:
        server_identity = generate_host_identity()
        candidate_identity = generate_host_identity()

        class _OkHandler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = b"{}"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                return

        server, stop = _serve_tls(server_identity, _OkHandler)
        try:
            port = server.server_address[1]
            candidate = RemotePairingCandidate(
                host="127.0.0.1",
                port=port,
                base_url=f"https://127.0.0.1:{port}",
                cert_pem=candidate_identity.cert_pem,
                host_id=candidate_identity.host_id,
                session_id="a" * 32,
                claim_token="b" * 43,
                role="guest",
                code="ABCD-EFGH-JK23",
                device_name="Laptop",
                platform="windows",
            )
            with pytest.raises(PairingClientError) as exc_info:
                complete_remote_pairing(
                    candidate, timeout=2.0, poll_interval=0.05
                )
            assert exc_info.value.code == "pair_cert_mismatch"
            assert "re-pair" in str(exc_info.value).lower()
        finally:
            stop()

    def test_pair_me_failure_prevents_token_return(self) -> None:
        identity = generate_host_identity()
        paths: list[str] = []

        class _PairMeFails(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                paths.append(f"POST {self.path}")
                length = int(self.headers.get("Content-Length", "0") or 0)
                self.rfile.read(length)
                body = json.dumps(
                    {
                        "status": "approved",
                        "device_id": "d" * 32,
                        "token": "secret-token",
                        "name": "Laptop",
                        "role": "guest",
                        "host_id": identity.host_id,
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                paths.append(f"GET {self.path}")
                body = json.dumps(
                    {
                        "detail": {
                            "code": "device_token_required",
                            "message": "nope",
                        }
                    }
                ).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                return

        server, stop = _serve_tls(identity, _PairMeFails)
        try:
            port = server.server_address[1]
            candidate = RemotePairingCandidate(
                host="127.0.0.1",
                port=port,
                base_url=f"https://127.0.0.1:{port}",
                cert_pem=identity.cert_pem,
                host_id=identity.host_id,
                session_id="a" * 32,
                claim_token="b" * 43,
                role="guest",
                code="ABCD-EFGH-JK23",
                device_name="Laptop",
                platform="windows",
            )
            with pytest.raises(PairingClientError) as exc_info:
                complete_remote_pairing(
                    candidate, timeout=2.0, poll_interval=0.05
                )
            assert exc_info.value.status == 500
            assert "secret-token" not in str(exc_info.value)
            assert paths == ["POST /pair/complete", "GET /pair/me"]
        finally:
            stop()

    def test_cancel_event_stops_polling(self, api_server_running) -> None:
        port, _identity = api_server_running
        start_pairing_local()
        candidate = begin_remote_pairing("127.0.0.1", port, "Laptop")
        cancel_event = threading.Event()
        cancel_event.set()
        with pytest.raises(PairingClientError) as exc_info:
            complete_remote_pairing(
                candidate,
                timeout=2.0,
                cancel_event=cancel_event,
                poll_interval=0.05,
            )
        assert exc_info.value.code == "pair_cancelled"


class TestLegacyCompletePairingRemote:
    def test_happy_path_confirm_via_pair_me(self, api_server_running) -> None:
        port, identity = api_server_running
        started = start_pairing_local()
        result = complete_pairing_remote(
            host="127.0.0.1",
            port=port,
            pin=started["pin"],
            device_name="Laptop",
        )
        assert result["token"]
        assert result["device_id"]
        assert result["name"] == "Laptop"
        assert result["role"] == "guest"
        assert result["role"] == "guest"
        assert result["host_id"] == identity.host_id
        assert result["cert_pem"].strip() == identity.cert_pem.strip()
        devices = api_server.get_pairing().list_devices()
        assert len(devices) == 1
        assert devices[0]["confirmed_at"] is not None

    def test_uses_default_device_name_when_blank(
        self, api_server_running
    ) -> None:
        port, _identity = api_server_running
        started = start_pairing_local()
        result = complete_pairing_remote(
            host="127.0.0.1",
            port=port,
            pin=started["pin"],
            device_name="   ",
        )
        assert result["token"]
        assert result["name"] == "LAN device"

    def test_rejects_http_url(self, api_server_running) -> None:
        port, _identity = api_server_running
        started = start_pairing_local()
        with pytest.raises(PairingClientError) as exc_info:
            complete_pairing_remote(
                host="http://127.0.0.1",
                port=port,
                pin=started["pin"],
                device_name="X",
            )
        assert exc_info.value.code == "https_required"
        assert "https" in str(exc_info.value).lower()

    def test_wrong_pin_raises(self, api_server_running) -> None:
        port, _identity = api_server_running
        start_pairing_local()
        with pytest.raises(PairingClientError) as exc_info:
            complete_pairing_remote(
                host="127.0.0.1",
                port=port,
                pin="000000000000",
                device_name="X",
            )
        assert exc_info.value.status == 400
        assert "400" in str(exc_info.value)
        assert "PIN" in str(exc_info.value)

    def test_unknown_pin_raises(self, api_server_running) -> None:
        port, _identity = api_server_running
        with pytest.raises(PairingClientError) as exc_info:
            complete_pairing_remote(
                host="127.0.0.1",
                port=port,
                pin="123456789012",
                device_name="X",
            )
        assert exc_info.value.status == 400

    def test_unreachable_host_raises(self) -> None:
        with pytest.raises(PairingClientError) as exc_info:
            complete_pairing_remote(
                host="127.0.0.1",
                port=1,
                pin="123456789012",
                device_name="X",
                timeout=2.0,
            )
        assert (
            "reach" in str(exc_info.value).lower()
            or "fail" in str(exc_info.value).lower()
        )

    def test_with_explicit_pinned_cert(self, api_server_running) -> None:
        port, identity = api_server_running
        started = start_pairing_local(role="owner")
        result = complete_pairing_remote(
            host="127.0.0.1",
            port=port,
            pin=started["pin"],
            device_name="Laptop",
            cert_pem=identity.cert_pem,
        )
        assert result["token"]
        assert result["role"] == "owner"
        assert result["host_id"] == identity.host_id


class _MalformedHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        body = b"not-json"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        return


class TestMalformedResponse:
    def test_invalid_json_raises(self) -> None:
        identity = generate_host_identity()
        server, stop = _serve_tls(identity, _MalformedHandler)
        try:
            with pytest.raises(PairingClientError) as exc_info:
                complete_pairing_remote(
                    host="127.0.0.1",
                    port=server.server_address[1],
                    pin="123456789012",
                    device_name="X",
                    timeout=5.0,
                )
            assert (
                "JSON" in str(exc_info.value)
                or "token" in str(exc_info.value).lower()
            )
        finally:
            stop()


class _PayloadCapturingHandler(BaseHTTPRequestHandler):
    """Records POST payload + /pair/me call; serves the legacy flow."""

    identity = None
    captured: dict = {}
    paths: list = []
    pair_me_status = 200

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        type(self).paths.append(f"POST {self.path}")
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            type(self).captured["json"] = json.loads(raw.decode("utf-8"))
        except Exception:
            type(self).captured["raw"] = raw
        identity = type(self).identity
        self._send_json(
            200,
            {
                "device_id": "dev-1",
                "token": "tok-legacy",
                "name": "Laptop",
                "role": "guest",
                "host_id": identity.host_id,
            },
        )

    def do_GET(self) -> None:  # noqa: N802
        type(self).paths.append(f"GET {self.path}")
        type(self).captured["auth"] = self.headers.get("Authorization", "")
        identity = type(self).identity
        if self.path == "/pair/me" and type(self).pair_me_status == 200:
            self._send_json(
                200,
                {
                    "device_id": "dev-1",
                    "name": "Laptop",
                    "role": "guest",
                    "scopes": ["transcribe"],
                    "host_id": identity.host_id,
                    "spki_sha256": identity.host_id,
                    "remote_output_allowed": False,
                },
            )
            return
        self._send_json(
            500, {"detail": {"code": "device_token_required", "message": "nope"}}
        )

    def log_message(self, format, *args):  # noqa: A002
        return


class TestLegacyPayloadAndPairMe:
    def setup_method(self) -> None:
        _PayloadCapturingHandler.identity = generate_host_identity()
        _PayloadCapturingHandler.captured = {}
        _PayloadCapturingHandler.paths = []
        _PayloadCapturingHandler.pair_me_status = 200

    def test_payload_omits_session_id_and_calls_pair_me(self) -> None:
        server, stop = _serve_tls(
            _PayloadCapturingHandler.identity, _PayloadCapturingHandler
        )
        try:
            result = complete_pairing_remote(
                host="127.0.0.1",
                port=server.server_address[1],
                pin="654321",
                device_name="Laptop",
                timeout=5.0,
            )
            assert result["token"] == "tok-legacy"
            assert result["host_id"] == _PayloadCapturingHandler.identity.host_id
            payload = _PayloadCapturingHandler.captured.get("json", {})
            assert "session_id" not in payload
            assert payload.get("pin") == "654321"
            assert payload.get("device_name") == "Laptop"
            assert _PayloadCapturingHandler.paths == [
                "POST /pair/complete",
                "GET /pair/me",
            ]
            assert (
                _PayloadCapturingHandler.captured.get("auth")
                == "Bearer tok-legacy"
            )
        finally:
            stop()

    def test_payload_includes_session_id_when_explicitly_provided(self) -> None:
        server, stop = _serve_tls(
            _PayloadCapturingHandler.identity, _PayloadCapturingHandler
        )
        try:
            complete_pairing_remote(
                host="127.0.0.1",
                port=server.server_address[1],
                pin="654321",
                device_name="Laptop",
                session_id="abc123",
                timeout=5.0,
            )
            payload = _PayloadCapturingHandler.captured.get("json", {})
            assert payload.get("session_id") == "abc123"
            assert payload.get("pin") == "654321"
        finally:
            stop()

    def test_pair_me_failure_does_not_return_token(self) -> None:
        _PayloadCapturingHandler.pair_me_status = 500
        server, stop = _serve_tls(
            _PayloadCapturingHandler.identity, _PayloadCapturingHandler
        )
        try:
            with pytest.raises(PairingClientError) as exc_info:
                complete_pairing_remote(
                    host="127.0.0.1",
                    port=server.server_address[1],
                    pin="654321",
                    device_name="Laptop",
                    timeout=5.0,
                )
            assert "tok-legacy" not in str(exc_info.value)
            assert _PayloadCapturingHandler.paths == [
                "POST /pair/complete",
                "GET /pair/me",
            ]
        finally:
            stop()


class TestSecretsNeverLogged:
    def test_legacy_token_not_emitted_to_logs(
        self,
        api_server_running,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        port, _identity = api_server_running
        started = start_pairing_local()
        with caplog.at_level(logging.DEBUG):
            result = complete_pairing_remote(
                host="127.0.0.1",
                port=port,
                pin=started["pin"],
                device_name="LogProbe",
            )
        token = result["token"]
        for record in caplog.records:
            message = record.getMessage()
            assert token not in message
            assert started["pin"] not in message

    def test_sas_code_claim_token_and_token_not_logged(
        self,
        api_server_running,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        port, _identity = api_server_running
        with caplog.at_level(logging.DEBUG):
            start_pairing_local()
            candidate = begin_remote_pairing("127.0.0.1", port, "LogProbe")
            outcome: dict[str, object] = {}

            def _complete() -> None:
                try:
                    outcome["response"] = complete_remote_pairing(
                        candidate, timeout=10.0, poll_interval=0.05
                    )
                except Exception as exc:  # noqa: BLE001
                    outcome["error"] = exc

            thread = threading.Thread(target=_complete, daemon=True)
            thread.start()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                status = session_status_local(candidate.session_id)
                if status and status.get("phone_confirmed"):
                    break
                time.sleep(0.03)
            decide_session_local(candidate.session_id, True)
            thread.join(10.0)
        assert "error" not in outcome, outcome.get("error")
        response = outcome["response"]
        assert isinstance(response, dict)
        secrets = [
            candidate.code,
            candidate.claim_token,
            candidate.session_id,
            str(response["token"]),
        ]
        for record in caplog.records:
            message = record.getMessage()
            for secret in secrets:
                assert secret not in message, (
                    f"Secret leaked into logs: {message!r}"
                )


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
