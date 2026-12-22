"""Tests for the client-side pinned host certificate helpers."""

from __future__ import annotations

import http.client
import http.server
import ssl
import threading
from pathlib import Path

import pytest

from src.host_identity import generate_host_identity
from src.host_pin import (
    HostPinError,
    build_pinned_ssl_context,
    cert_pem_from_der,
    clear_host_pin,
    compute_host_id_from_cert_der,
    compute_host_id_from_cert_pem,
    has_host_pin,
    load_host_pin,
    normalize_https_base_url,
    require_https_url,
    save_host_pin,
)


def test_compute_host_id_matches_host_identity() -> None:
    identity = generate_host_identity()
    assert compute_host_id_from_cert_pem(identity.cert_pem) == identity.host_id
    cert_der = ssl.PEM_cert_to_DER_cert(identity.cert_pem)
    assert compute_host_id_from_cert_der(cert_der) == identity.host_id
    assert cert_pem_from_der(cert_der).strip() == identity.cert_pem.strip()


def test_save_load_has_clear_roundtrip(tmp_path: Path) -> None:
    identity = generate_host_identity()
    assert has_host_pin(tmp_path) is False
    pin = save_host_pin(
        tmp_path, "tok-123", identity.cert_pem, identity.host_id
    )
    assert pin.complete
    assert pin.token == "tok-123"
    assert has_host_pin(tmp_path) is True

    loaded = load_host_pin(tmp_path)
    assert loaded.token == "tok-123"
    assert loaded.cert_pem == identity.cert_pem.strip()
    assert loaded.host_id == identity.host_id
    assert loaded.complete is True

    clear_host_pin(tmp_path)
    assert not (tmp_path / ".selected_api_endpoint_token").exists()
    assert not (tmp_path / ".selected_api_endpoint_cert").exists()
    assert not (tmp_path / ".selected_api_endpoint_host_id").exists()
    assert has_host_pin(tmp_path) is False
    assert load_host_pin(tmp_path).complete is False


def test_save_rejects_certificate_host_id_mismatch(tmp_path: Path) -> None:
    first = generate_host_identity()
    second = generate_host_identity()
    with pytest.raises(HostPinError):
        save_host_pin(
            tmp_path, "tok", first.cert_pem, second.host_id
        )
    assert not has_host_pin(tmp_path)


def test_load_rejects_certificate_host_id_mismatch(tmp_path: Path) -> None:
    first = generate_host_identity()
    second = generate_host_identity()
    (tmp_path / ".selected_api_endpoint_token").write_text("tok", encoding="utf-8")
    (tmp_path / ".selected_api_endpoint_cert").write_text(
        first.cert_pem, encoding="utf-8"
    )
    (tmp_path / ".selected_api_endpoint_host_id").write_text(
        second.host_id, encoding="utf-8"
    )
    with pytest.raises(HostPinError):
        load_host_pin(tmp_path)
    assert has_host_pin(tmp_path) is False


def test_save_without_host_id_derives_it(tmp_path: Path) -> None:
    identity = generate_host_identity()
    pin = save_host_pin(tmp_path, "tok", identity.cert_pem, "")
    assert pin.host_id == identity.host_id
    assert load_host_pin(tmp_path).host_id == identity.host_id


@pytest.mark.parametrize(
    "value, port, expected",
    [
        ("", 9000, "https://127.0.0.1:9000"),
        ("192.0.2.10", 9000, "https://192.0.2.10:9000"),
        ("host.example", 443, "https://host.example:443"),
        ("https://host.example", 443, "https://host.example:443"),
        ("HTTPS://host.example/", 443, "https://host.example:443"),
        ("https://10.0.0.5:7777", 9000, "https://10.0.0.5:7777"),
        ("https://host.example/", 8443, "https://host.example:8443"),
    ],
)
def test_normalize_https_base_url(value: str, port: int, expected: str) -> None:
    assert normalize_https_base_url(value, port) == expected


@pytest.mark.parametrize(
    "value",
    [
        "http://127.0.0.1",
        "http://host.example:9000",
        "ftp://host.example",
        "ws://host.example",
    ],
)
def test_normalize_rejects_non_https_schemes(value: str) -> None:
    with pytest.raises(HostPinError) as exc_info:
        normalize_https_base_url(value, 9000)
    assert "https" in str(exc_info.value).lower()
    assert "re-pair" in str(exc_info.value).lower()


def test_require_https_url() -> None:
    assert require_https_url("192.0.2.9") == "https://192.0.2.9"
    assert require_https_url("https://host/") == "https://host"
    assert require_https_url("HTTPS://host:9000") == "https://host:9000"
    with pytest.raises(HostPinError):
        require_https_url("http://host")
    with pytest.raises(HostPinError):
        require_https_url("")


def test_pinned_context_missing_or_invalid_pin_raises() -> None:
    with pytest.raises(HostPinError):
        build_pinned_ssl_context("")
    with pytest.raises(HostPinError):
        build_pinned_ssl_context("not a certificate")


class _OkHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args) -> None:  # noqa: A002
        return


def _start_tls_server(identity):
    server = http.server.HTTPServer(("127.0.0.1", 0), _OkHandler)
    materialized = identity.materialize_ssl_files()
    certfile, keyfile = materialized.__enter__()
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


def test_pinned_context_accepts_matching_cert_and_rejects_other() -> None:
    identity = generate_host_identity()
    other = generate_host_identity()
    server, stop = _start_tls_server(identity)
    try:
        port = server.server_address[1]
        context = build_pinned_ssl_context(identity.cert_pem)
        assert context.check_hostname is False
        assert context.verify_mode == ssl.CERT_REQUIRED
        conn = http.client.HTTPSConnection(
            "127.0.0.1", port, timeout=5, context=context
        )
        conn.request("GET", "/")
        response = conn.getresponse()
        assert response.status == 200
        assert response.read() == b"ok"
        conn.close()

        # Hostname verification is disabled (pin is SPKI-based): connecting
        # via "localhost" (not in the cert SANs) still succeeds.
        conn2 = http.client.HTTPSConnection(
            "localhost",
            port,
            timeout=5,
            context=build_pinned_ssl_context(identity.cert_pem),
        )
        conn2.request("GET", "/")
        assert conn2.getresponse().status == 200
        conn2.close()

        # A different pinned certificate must reject this server.
        bad = http.client.HTTPSConnection(
            "127.0.0.1",
            port,
            timeout=5,
            context=build_pinned_ssl_context(other.cert_pem),
        )
        with pytest.raises(ssl.SSLError):
            bad.request("GET", "/")
            bad.getresponse()
        bad.close()
    finally:
        stop()
