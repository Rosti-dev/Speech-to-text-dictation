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
    CERT_FILENAME,
    HOST_ID_FILENAME,
    INCOMPLETE_PIN_MESSAGE,
    INVALID_PIN_MESSAGE,
    LEGACY_PIN_MESSAGE,
    MISMATCH_PIN_MESSAGE,
    MISSING_PIN_MESSAGE,
    TOKEN_FILENAME,
    UNREADABLE_PIN_MESSAGE,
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
    resolve_host_pin_state,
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


# ---------------------------------------------------------------------------
# Pin diagnosis (resolve_host_pin_state)
# ---------------------------------------------------------------------------


def test_resolve_host_pin_state_distinguishes_every_failure(tmp_path: Path) -> None:
    identity = generate_host_identity()
    other = generate_host_identity()

    # No pairing files at all.
    empty = tmp_path / "empty"
    empty.mkdir()
    pin, problem = resolve_host_pin_state(empty)
    assert problem == MISSING_PIN_MESSAGE
    assert pin.complete is False

    # Empty legacy token file is treated as no pin (not a legacy pairing).
    empty_token = tmp_path / "empty_token"
    empty_token.mkdir()
    (empty_token / TOKEN_FILENAME).write_text("   \n", encoding="utf-8")
    _, problem = resolve_host_pin_state(empty_token)
    assert problem == MISSING_PIN_MESSAGE

    # Legacy token-only pairing (non-empty token, no cert/host id).
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / TOKEN_FILENAME).write_text("legacy-secret-token", encoding="utf-8")
    pin, problem = resolve_host_pin_state(legacy)
    assert problem == LEGACY_PIN_MESSAGE
    assert "older" in problem.lower()
    assert "re-pair" in problem.lower()
    assert "legacy-secret-token" not in problem
    assert pin.token == "legacy-secret-token"
    assert pin.complete is False

    # Incomplete: cert missing.
    no_cert = tmp_path / "no_cert"
    no_cert.mkdir()
    (no_cert / TOKEN_FILENAME).write_text("tok", encoding="utf-8")
    (no_cert / HOST_ID_FILENAME).write_text(identity.host_id, encoding="utf-8")
    _, problem = resolve_host_pin_state(no_cert)
    assert problem.startswith("Host pairing is incomplete")
    assert "certificate pin" in problem.lower()

    # Incomplete: host id missing.
    no_host_id = tmp_path / "no_host_id"
    no_host_id.mkdir()
    (no_host_id / TOKEN_FILENAME).write_text("tok", encoding="utf-8")
    (no_host_id / CERT_FILENAME).write_text(identity.cert_pem, encoding="utf-8")
    _, problem = resolve_host_pin_state(no_host_id)
    assert problem.startswith("Host pairing is incomplete")
    assert "host id" in problem.lower()

    # Incomplete: token missing.
    no_token = tmp_path / "no_token"
    no_token.mkdir()
    (no_token / CERT_FILENAME).write_text(identity.cert_pem, encoding="utf-8")
    (no_token / HOST_ID_FILENAME).write_text(identity.host_id, encoding="utf-8")
    _, problem = resolve_host_pin_state(no_token)
    assert problem.startswith("Host pairing is incomplete")
    assert "bearer token" in problem.lower()

    # Corrupt certificate PEM.
    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / TOKEN_FILENAME).write_text("tok", encoding="utf-8")
    (corrupt / CERT_FILENAME).write_text(
        "-----BEGIN CERTIFICATE-----\nnot-a-cert\n-----END CERTIFICATE-----",
        encoding="utf-8",
    )
    (corrupt / HOST_ID_FILENAME).write_text(identity.host_id, encoding="utf-8")
    _, problem = resolve_host_pin_state(corrupt)
    assert problem == INVALID_PIN_MESSAGE
    assert "invalid" in problem.lower() or "corrupt" in problem.lower()
    assert "not-a-cert" not in problem

    # Certificate / host id mismatch.
    mismatch = tmp_path / "mismatch"
    mismatch.mkdir()
    (mismatch / TOKEN_FILENAME).write_text("tok", encoding="utf-8")
    (mismatch / CERT_FILENAME).write_text(identity.cert_pem, encoding="utf-8")
    (mismatch / HOST_ID_FILENAME).write_text(other.host_id, encoding="utf-8")
    _, problem = resolve_host_pin_state(mismatch)
    assert problem == MISMATCH_PIN_MESSAGE
    assert "mismatch" in problem.lower()

    # Unreadable pin file (a directory where a file is expected).
    unreadable = tmp_path / "unreadable"
    unreadable.mkdir()
    (unreadable / TOKEN_FILENAME).write_text("tok", encoding="utf-8")
    (unreadable / HOST_ID_FILENAME).write_text(identity.host_id, encoding="utf-8")
    (unreadable / CERT_FILENAME).mkdir()
    _, problem = resolve_host_pin_state(unreadable)
    assert problem.startswith("Host pairing file could not be read")
    assert "read" in problem.lower()
    assert CERT_FILENAME in problem
    assert "tok" not in problem.replace(CERT_FILENAME, "")

    # Complete, matching pin.
    good = tmp_path / "good"
    good.mkdir()
    save_host_pin(good, "good-token", identity.cert_pem, identity.host_id)
    pin, problem = resolve_host_pin_state(good)
    assert problem == ""
    assert pin.complete is True
    assert pin.token == "good-token"

    # Every failure state has a distinct message.
    messages = [
        MISSING_PIN_MESSAGE,
        LEGACY_PIN_MESSAGE,
        INCOMPLETE_PIN_MESSAGE,
        INVALID_PIN_MESSAGE,
        MISMATCH_PIN_MESSAGE,
        UNREADABLE_PIN_MESSAGE,
    ]
    assert len(set(messages)) == len(messages)


def test_save_host_pin_writes_token_last(tmp_path: Path, monkeypatch) -> None:
    import src.host_pin as host_pin

    order: list[str] = []
    real_write = host_pin._atomic_write

    def recording_write(path, text):
        order.append(path.name)
        return real_write(path, text)

    monkeypatch.setattr(host_pin, "_atomic_write", recording_write)
    identity = generate_host_identity()
    save_host_pin(tmp_path, "tok", identity.cert_pem, identity.host_id)
    assert order == [CERT_FILENAME, HOST_ID_FILENAME, TOKEN_FILENAME]
