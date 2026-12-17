"""Tests for the pairing-UI helpers in :mod:`src.pairing_ui`.

Covers:

* :func:`start_pairing_local` round-trips through the in-process pairing
  manager and returns a session dict with the expected shape.
* :func:`complete_pairing_remote` happy path mints a token against a
  real loopback HTTP server running the FastAPI app.
* :func:`complete_pairing_remote` raises :class:`PairingClientError`
  with a user-readable message on wrong PIN, unreachable host, and
  malformed responses.
* The plaintext token never appears in any log output emitted by the
  helper.

A real :class:`HTTPServer` is preferred over :class:`TestClient` for
this module because :class:`TestClient`'s transport only intercepts the
``testserver`` hostname without a port; the helper appends the user-
supplied port to bare hostnames, which the TestClient transport rejects.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src import api_server
from src.pairing_ui import (
    PairingClientError,
    _build_pair_complete_url,
    complete_pairing_remote,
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
    api_server.set_external_service(_mock_service())
    yield path
    api_server.set_external_service(None)
    api_server.set_pairing_storage_path(None)
    api_server._pair_start_hits.clear()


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
        response_started = threading.Event()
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
                response_started.set()
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    sent_status["status"] = response_status_holder["status"]
                    sent_status["body"] = bytes(response_body)

        import asyncio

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


@pytest.fixture
def api_server_running(pairing_store: Path):
    server = HTTPServer(("127.0.0.1", 0), _ApiProxyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


class TestStartPairingLocal:
    def test_returns_session_dict(self) -> None:
        result = start_pairing_local(name_hint="unit-test")
        assert set(result.keys()) >= {
            "session_id",
            "pin",
            "expires_at",
            "expires_in",
            "max_attempts",
        }
        assert isinstance(result["pin"], str)
        assert len(result["pin"]) == 12
        assert result["pin"].isalnum()
        assert result["pin"] == result["pin"].upper()
        assert isinstance(result["session_id"], str)
        assert result["expires_in"] > 0


class TestBuildPairCompleteUrl:
    @pytest.mark.parametrize(
        "host, port, expected",
        [
            ("http://127.0.0.1", 9000, "http://127.0.0.1:9000/pair/complete"),
            ("192.0.2.10", 9000, "http://192.0.2.10:9000/pair/complete"),
            ("example.com", 1234, "http://example.com:1234/pair/complete"),
            ("https://host.example", 443, "https://host.example:443/pair/complete"),
            ("", 9000, "http://127.0.0.1:9000/pair/complete"),
        ],
    )
    def test_url_construction(self, host: str, port: int, expected: str) -> None:
        assert _build_pair_complete_url(host, port) == expected

    def test_preserves_explicit_port(self) -> None:
        # Caller already passed host:port, must not be doubled.
        assert (
            _build_pair_complete_url("http://10.0.0.5:7777", 9000)
            == "http://10.0.0.5:7777/pair/complete"
        )


class TestCompletePairingRemoteHappyPath:
    def test_mints_token_via_real_server(self, api_server_running: int) -> None:
        started = start_pairing_local()
        result = complete_pairing_remote(
            host="127.0.0.1",
            port=api_server_running,
            pin=started["pin"],
            device_name="Laptop",
        )
        assert "token" in result
        assert isinstance(result["token"], str)
        assert result["token"]

    def test_uses_default_device_name_when_blank(
        self, api_server_running: int
    ) -> None:
        started = start_pairing_local()
        result = complete_pairing_remote(
            host="127.0.0.1",
            port=api_server_running,
            pin=started["pin"],
            device_name="   ",
        )
        assert result["token"]


class TestCompletePairingRemoteErrors:
    def test_wrong_pin_raises(self, api_server_running: int) -> None:
        started = start_pairing_local()
        with pytest.raises(PairingClientError) as exc_info:
            complete_pairing_remote(
                host="127.0.0.1",
                port=api_server_running,
                pin="000000",
                device_name="X",
            )
        # HTTP 400 mapped to PairingClientError with a user-readable msg.
        assert "400" in str(exc_info.value)
        assert "PIN" in str(exc_info.value)

    def test_unknown_pin_raises(self, api_server_running: int) -> None:
        # With no active session matching, a PIN-only call is rejected.
        with pytest.raises(PairingClientError) as exc_info:
            complete_pairing_remote(
                host="127.0.0.1",
                port=api_server_running,
                pin="123456",
                device_name="X",
            )
        assert "400" in str(exc_info.value)

    def test_unreachable_host_raises(self) -> None:
        # Port 1 is reserved/unbound on every reasonable host; the helper
        # should refuse with a clean error rather than crashing.
        with pytest.raises(PairingClientError) as exc_info:
            complete_pairing_remote(
                host="127.0.0.1",
                port=1,
                pin="123456",
                device_name="X",
                timeout=2.0,
            )
        # urllib error is wrapped; the message must mention reachability.
        assert "reach" in str(exc_info.value).lower() or "fail" in str(exc_info.value).lower()


class _MalformedHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"not-json")

    def log_message(self, format, *args):  # silence
        return


class TestCompletePairingRemoteMalformedResponse:
    def test_invalid_json_raises(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), _MalformedHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(PairingClientError) as exc_info:
                complete_pairing_remote(
                    host="127.0.0.1",
                    port=server.server_address[1],
                    pin="123456",
                    device_name="X",
                    timeout=5.0,
                )
            assert "JSON" in str(exc_info.value) or "token" in str(exc_info.value).lower()
        finally:
            server.shutdown()
            server.server_close()


class TestTokenNeverLogged:
    def test_plaintext_token_not_emitted_to_logs(
        self,
        api_server_running: int,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        started = start_pairing_local()
        with caplog.at_level(logging.DEBUG):
            result = complete_pairing_remote(
                host="127.0.0.1",
                port=api_server_running,
                pin=started["pin"],
                device_name="LogProbe",
            )
        token = result["token"]
        # The token must appear in the return value (the only way to
        # persist it) but never in any log record produced by the
        # helper module.
        for record in caplog.records:
            assert token not in record.getMessage(), (
                f"Token leaked into log record: {record.getMessage()!r}"
            )


class _PayloadCapturingHandler(BaseHTTPRequestHandler):
    """Records the JSON body of any POST so the payload shape can be asserted."""

    captured: dict = {}

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            self.captured["json"] = json.loads(raw.decode("utf-8"))
        except Exception:
            self.captured["raw"] = raw
        body = json.dumps({"device_id": "dev", "token": "tok", "name": "x"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # silence
        return


class TestCompletePairingRemotePinOnlyPayload:
    """The default payload must NOT include ``session_id``.

    This is the regression guard for the user-facing UX: the laptop only
    knows the PIN, so the request body cannot require a long session id.
    The host's ``/pair/complete`` endpoint accepts the PIN-only body
    and looks up the unique active session by PIN hash.
    """

    def setup_method(self) -> None:
        _PayloadCapturingHandler.captured = {}

    def test_payload_omits_session_id_by_default(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), _PayloadCapturingHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = complete_pairing_remote(
                host="127.0.0.1",
                port=server.server_address[1],
                pin="654321",
                device_name="Laptop",
                timeout=5.0,
            )
            assert result["token"] == "tok"
            payload = _PayloadCapturingHandler.captured.get("json", {})
            assert "session_id" not in payload, (
                f"Default PIN-only payload must not include session_id; got {payload!r}"
            )
            assert payload.get("pin") == "654321"
            assert payload.get("device_name") == "Laptop"
        finally:
            server.shutdown()
            server.server_close()

    def test_payload_includes_session_id_when_explicitly_provided(
        self,
    ) -> None:
        """Backwards compatibility: callers that still pass ``session_id``
        should have it forwarded. The default is PIN-only, but the helper
        remains a valid shim for the old explicit-session path."""
        server = HTTPServer(("127.0.0.1", 0), _PayloadCapturingHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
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
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
