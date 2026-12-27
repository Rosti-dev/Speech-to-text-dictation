"""HTTP hardening: guard middleware, pre-body auth, body caps/timeouts, rates.

Covers the approved hardening matrix:
* docs/openapi disabled on every app
* admin Host/Origin/Sec-Fetch-Site guard + API_KEY short-circuit
* public loopback-source guard (DNS-rebinding / CSRF defense)
* pre-body auth for protected POST endpoints (body never read)
* body caps + Content-Length early reject + chunked caps + timeouts
* guard-middleware rate limits and bucket pruning
* health address TTL cache (rest of payload still per-request)
* bounded pairing body reader and pairing log sanitization
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src import api_server
from src.pairing import PairingManager, _log_safe


ADMIN_DETAIL = "Admin access is only available from the host machine."
LOOPBACK_DETAIL = "Loopback access is only available directly on the host machine."
AUTH_REQUIRED_DETAIL = (
    "Authentication required. Pair a device with the host's PIN, or present "
    "the API_KEY bearer token."
)


def _reset_rate_buckets() -> None:
    for attr in (
        "_pair_start_hits",
        "_pair_begin_hits",
        "_client_logs_hits",
        "_pair_complete_hits",
        "_health_hits",
        "_ready_hits",
    ):
        getattr(api_server, attr).clear()


@pytest.fixture
def security_env(tmp_path, monkeypatch):
    monkeypatch.setattr(
        api_server, "PAIRING_STORAGE_PATH", tmp_path / "paired.json"
    )
    monkeypatch.setattr(api_server, "_pairing", None)
    monkeypatch.setattr(api_server, "_api_key", None)
    monkeypatch.setattr(
        api_server, "PHONE_CLIENT_LOGS_DIR", tmp_path / "phone_clients"
    )
    monkeypatch.setattr(api_server, "_local_lan_ips", lambda: [])
    monkeypatch.setattr(api_server, "_hosted_service_required", False)
    monkeypatch.setattr(api_server, "_allow_remote_host_output", True)
    api_server._clear_health_addresses_cache()
    api_server._reset_asr_dedupe()
    api_server._reset_host_paste_state()
    _reset_rate_buckets()
    service = MagicMock()
    service.is_stopping = False
    service.is_model_loaded = True
    service.model_name = "parakeet"
    service.available_models = ["parakeet", "moonshine"]
    service.language = "auto"
    service.inference_status = {"ready": True, "phase": "ready"}
    service.transcribe.return_value = "hardening text"
    service.try_transcribe_preview.return_value = "preview text"
    service.switch_model.return_value = None
    monkeypatch.setattr(api_server, "_external_service", service)
    try:
        yield service
    finally:
        api_server._clear_health_addresses_cache()
        api_server._reset_asr_dedupe()
        api_server._reset_host_paste_state()
        _reset_rate_buckets()


# ---------------------------------------------------------------------------
# Direct ASGI harness helpers
# ---------------------------------------------------------------------------


def _make_scope(
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    client: tuple[str, int] = ("127.0.0.1", 50000),
    scheme: str = "http",
) -> dict:
    raw_headers = [
        (str(k).lower().encode("latin-1"), str(v).encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": raw_headers,
        "client": client,
        "server": client,
    }


def _receive_from_chunks(
    chunks: list[bytes],
    *,
    counter: list[int] | None = None,
    stall_after_chunks: bool = False,
):
    pending = list(chunks)

    async def receive() -> dict:
        if counter is not None:
            counter.append(1)
        if pending:
            body = pending.pop(0)
            return {
                "type": "http.request",
                "body": body,
                "more_body": bool(pending) or stall_after_chunks,
            }
        if stall_after_chunks:
            await asyncio.Event().wait()
        return {"type": "http.request", "body": b"", "more_body": False}

    return receive


async def _call_app(app, scope: dict, receive) -> tuple[int, bytes, list[dict]]:
    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    await app(scope, receive, send)
    start = next(m for m in sent if m.get("type") == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in sent if m.get("type") == "http.response.body"
    )
    return int(start["status"]), body, sent


def _run_asgi(
    app,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    chunks: list[bytes] | None = None,
    receive=None,
    client: tuple[str, int] = ("127.0.0.1", 50000),
) -> tuple[int, bytes]:
    scope = _make_scope(method, path, headers=headers, client=client)
    if receive is None:
        receive = _receive_from_chunks(chunks or [])
    status, body, _sent = asyncio.run(_call_app(app, scope, receive))
    return status, body


def _json_body(body: bytes) -> dict:
    return json.loads(body.decode("utf-8"))


# ---------------------------------------------------------------------------
# Documentation endpoints disabled
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "app_obj",
    [api_server.public_app, api_server.admin_app, api_server.app],
    ids=["public", "admin", "combined"],
)
def test_docs_openapi_redoc_disabled(app_obj, security_env):
    with TestClient(app_obj) as client:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert client.get(path).status_code == 404, path


# ---------------------------------------------------------------------------
# Admin guard (Host/Origin/Sec-Fetch-Site + API_KEY short-circuit)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "app_obj", [api_server.admin_app, api_server.app], ids=["admin", "combined"]
)
@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.0.0.1:9001",
        "localhost",
        "localhost:9001",
        "[::1]:9001",
        "testserver",
    ],
)
def test_admin_guard_allows_loopback_hosts(app_obj, host, security_env):
    with TestClient(app_obj) as client:
        resp = client.get("/pair/mode", headers={"Host": host})
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False


@pytest.mark.parametrize(
    "app_obj", [api_server.admin_app, api_server.app], ids=["admin", "combined"]
)
@pytest.mark.parametrize(
    "host", ["evil.com", "127.evil.com", "127.0.0.1.evil.com", "localhost.evil.com"]
)
def test_admin_guard_rejects_non_loopback_hosts(app_obj, host, security_env):
    with TestClient(app_obj) as client:
        resp = client.get("/pair/mode", headers={"Host": host})
    assert resp.status_code == 403
    assert resp.json() == {"detail": ADMIN_DETAIL}


@pytest.mark.parametrize(
    "path,method",
    [
        ("/model/switch", "post"),
        ("/pair/start", "post"),
        ("/pair/session/does-not-exist", "get"),
        ("/pair/devices", "get"),
        ("/pair/mode", "get"),
    ],
)
def test_combined_app_guards_every_admin_prefix(path, method, security_env):
    with TestClient(api_server.app) as client:
        if method == "post":
            resp = client.post(path, headers={"Host": "evil.com"}, json={})
        else:
            resp = client.get(path, headers={"Host": "evil.com"})
    assert resp.status_code == 403
    assert resp.json() == {"detail": ADMIN_DETAIL}


@pytest.mark.parametrize(
    "app_obj", [api_server.admin_app, api_server.app], ids=["admin", "combined"]
)
@pytest.mark.parametrize(
    "headers,expected",
    [
        (
            {"Host": "127.0.0.1:9001", "Origin": "http://127.0.0.1:9001"},
            200,
        ),
        (
            {"Host": "127.0.0.1:9001", "Origin": "https://127.0.0.1:9001"},
            200,
        ),
        (
            {"Host": "localhost:9001", "Origin": "http://localhost:9001"},
            200,
        ),
        (
            {"Host": "127.0.0.1:9001", "Origin": "http://127.0.0.1:3000"},
            403,
        ),
        (
            {"Host": "127.0.0.1:9001", "Origin": "http://evil.com"},
            403,
        ),
        (
            {"Host": "127.0.0.1:9001", "Origin": "http://localhost:9001"},
            403,
        ),
        (
            {"Host": "127.0.0.1:9001", "Origin": "null"},
            403,
        ),
        (
            {"Host": "127.0.0.1:9001", "Origin": ""},
            403,
        ),
        (
            {"Host": "127.0.0.1:9001", "Sec-Fetch-Site": "cross-site"},
            403,
        ),
        (
            {"Host": "127.0.0.1:9001", "Sec-Fetch-Site": "same-site"},
            403,
        ),
        (
            {"Host": "127.0.0.1:9001", "Sec-Fetch-Site": "same-origin"},
            200,
        ),
        (
            {"Host": "127.0.0.1:9001", "Sec-Fetch-Site": "none"},
            200,
        ),
    ],
)
def test_admin_guard_origin_and_fetch_metadata(
    app_obj, headers, expected, security_env
):
    with TestClient(app_obj) as client:
        resp = client.get("/pair/mode", headers=headers)
    assert resp.status_code == expected
    if expected == 403:
        assert resp.json() == {"detail": ADMIN_DETAIL}


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "[::1", "Origin": "http://[::1"},
        {"Host": "[::1"},
        {"Host": "127.0.0.1:9001", "Origin": "http://[::1"},
        {"Host": "127.0.0.1:notaport"},
        {"Host": ""},
        {"Host": "user@127.0.0.1"},
        {"Host": "127.0.0.1:9001", "Origin": "http://127.0.0.1:badport"},
        {"Host": "127.0.0.1:9001", "Origin": "file://127.0.0.1"},
    ],
)
def test_admin_guard_malformed_headers_are_403_not_500(headers, security_env):
    with TestClient(api_server.admin_app) as client:
        resp = client.get("/pair/mode", headers=headers)
    assert resp.status_code == 403
    assert resp.json() == {"detail": ADMIN_DETAIL}


def test_safe_loopback_origin_never_raises():
    long_value = "a" * 10000
    cases = [
        (None, None, None),
        ("", None, None),
        ("[::1", None, None),
        ("127.0.0.1", "http://[::1", None),
        ("127.0.0.1", "null", None),
        ("127.0.0.1", "", None),
        ("127.0.0.1", "\ud800", None),
        (long_value, long_value, long_value),
        ("127.0.0.1", None, "cross-site"),
    ]
    for host, origin, sfs in cases:
        assert api_server._safe_loopback_origin(host, origin, sfs) is False


def test_admin_guard_api_key_short_circuits_headers(security_env, monkeypatch):
    monkeypatch.setattr(api_server, "_api_key", "strong-key")
    headers = {
        "Host": "evil.com",
        "Origin": "http://evil.com",
        "Sec-Fetch-Site": "cross-site",
        "Authorization": "Bearer strong-key",
    }
    with TestClient(api_server.admin_app) as admin_client:
        ok = admin_client.get("/pair/mode", headers=headers)
    assert ok.status_code == 200

    bad_headers = {**headers, "Authorization": "Bearer wrong-key"}
    with TestClient(api_server.admin_app) as admin_client:
        rejected = admin_client.get("/pair/mode", headers=bad_headers)
    assert rejected.status_code == 403
    assert rejected.json() == {"detail": ADMIN_DETAIL}

    # API_KEY short-circuit also applies on the combined app's admin prefixes.
    with TestClient(api_server.app) as combined_client:
        ok_combined = combined_client.get("/pair/devices", headers=headers)
        bad_combined = combined_client.get("/pair/devices", headers=bad_headers)
    assert ok_combined.status_code == 200
    assert bad_combined.status_code == 403
    assert bad_combined.json() == {"detail": ADMIN_DETAIL}


# ---------------------------------------------------------------------------
# Public loopback-source guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "app_obj", [api_server.public_app, api_server.app], ids=["public", "combined"]
)
def test_public_loopback_guard_allows_valid_hosts(app_obj, security_env):
    with TestClient(app_obj, client=("127.0.0.1", 50101)) as client:
        assert client.get("/health").status_code == 200  # Host: testserver
        assert (
            client.get("/health", headers={"Host": "127.0.0.1:9000"}).status_code
            == 200
        )
        assert (
            client.get("/health", headers={"Host": "localhost:9000"}).status_code
            == 200
        )
        assert (
            client.get(
                "/health",
                headers={
                    "Host": "127.0.0.1:9000",
                    "Origin": "http://127.0.0.1:9000",
                    "Sec-Fetch-Site": "same-origin",
                },
            ).status_code
            == 200
        )


@pytest.mark.parametrize(
    "app_obj", [api_server.public_app, api_server.app], ids=["public", "combined"]
)
@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "evil.com"},
        {"Host": "127.evil.com"},
        {"Host": "127.0.0.1:9000", "Origin": "http://evil.com"},
        {"Host": "127.0.0.1:9000", "Origin": "null"},
        {"Host": "127.0.0.1:9000", "Origin": ""},
        {"Host": "127.0.0.1:9000", "Origin": "http://localhost:9000"},
        {"Host": "127.0.0.1:9000", "Origin": "http://127.0.0.1:3000"},
        {"Host": "127.0.0.1:9000", "Sec-Fetch-Site": "cross-site"},
        {"Host": "127.0.0.1:9000", "Sec-Fetch-Site": "same-site"},
    ],
)
def test_public_loopback_guard_rejects_browser_rebinding(app_obj, headers, security_env):
    with TestClient(app_obj, client=("127.0.0.1", 50102)) as client:
        resp = client.get("/health", headers=headers)
    assert resp.status_code == 403
    assert resp.json() == {"detail": LOOPBACK_DETAIL}


def test_non_loopback_source_with_evil_host_is_not_loopback_blocked(security_env):
    with TestClient(api_server.app, client=("192.0.2.60", 40060)) as client:
        resp = client.post(
            "/asr",
            files={"file": ("a.wav", b"not audio", "audio/wav")},
            headers={"Host": "evil.com"},
        )
    assert resp.status_code == 401
    assert resp.json() == {"detail": AUTH_REQUIRED_DETAIL}


# ---------------------------------------------------------------------------
# Pre-body auth (before any body read)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/asr", "/client/text"])
def test_prebody_auth_lan_missing_bearer_401_without_reading_body(
    path, security_env
):
    counter: list[int] = []
    receive = _receive_from_chunks([b"x" * 1024], counter=counter)
    status, body = _run_asgi(
        api_server.app,
        "POST",
        path,
        headers={
            "Host": "192.0.2.61:9000",
            "Content-Type": "application/octet-stream",
        },
        receive=receive,
        client=("192.0.2.61", 40061),
    )
    assert status == 401
    assert _json_body(body) == {"detail": AUTH_REQUIRED_DETAIL}
    assert counter == []


@pytest.mark.parametrize("path", ["/asr", "/client/text", "/client/logs"])
def test_prebody_auth_lan_invalid_bearer_403_without_reading_body(
    path, security_env, monkeypatch
):
    monkeypatch.setattr(api_server, "_api_key", "strong-key")
    counter: list[int] = []
    receive = _receive_from_chunks([b"x" * 1024], counter=counter)
    status, body = _run_asgi(
        api_server.app,
        "POST",
        path,
        headers={
            "Host": "192.0.2.62:9000",
            "Authorization": "Bearer wrong-key",
            "Content-Type": "application/octet-stream",
        },
        receive=receive,
        client=("192.0.2.62", 40062),
    )
    assert status == 403
    assert _json_body(body) == {"detail": "Invalid bearer token"}
    assert counter == []


def test_prebody_auth_loopback_without_api_key_is_allowed(security_env):
    with TestClient(api_server.app) as client:
        resp = client.post(
            "/client/key",
            data={"key": "space"},
        )
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_same_bearer_is_not_validated_twice_in_route(security_env, monkeypatch):
    manager = api_server.get_pairing()
    started = manager.start_pairing(role="owner")
    _device_id, token = manager.complete_pairing(
        started["session_id"], started["pin"], "Cache Test"
    )
    validations = 0
    real_validate = manager.validate_bearer

    def counting_validate(bearer):
        nonlocal validations
        validations += 1
        return real_validate(bearer)

    monkeypatch.setattr(manager, "validate_bearer", counting_validate)
    with TestClient(api_server.app) as client:
        resp = client.post(
            "/client/key",
            data={"key": "space"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200
    # Pre-body guard validates once; the route's call returns the cached
    # principal from request.state without a second validate_bearer call.
    assert validations == 1


# ---------------------------------------------------------------------------
# Body caps, chunked limits, early Content-Length reject
# ---------------------------------------------------------------------------


def test_pair_complete_body_cap_boundary(security_env):
    base = b'{"pin":"000000","device_name":"x","pad":"'
    suffix = b'"}'
    body_ok = base + b"a" * (
        api_server.PAIR_REQUEST_MAX_BODY_BYTES - len(base) - len(suffix)
    ) + suffix
    assert len(body_ok) == api_server.PAIR_REQUEST_MAX_BODY_BYTES

    with TestClient(api_server.app) as client:
        ok = client.post(
            "/pair/complete",
            content=body_ok,
            headers={"Content-Type": "application/json"},
        )
        too_big = client.post(
            "/pair/complete",
            content=body_ok + b" ",
            headers={"Content-Type": "application/json"},
        )
    assert ok.status_code == 400
    assert ok.json()["detail"] == "Invalid PIN"
    assert too_big.status_code == 400
    assert too_big.json() == {
        "detail": {
            "code": "pair_invalid_claim",
            "message": "Request body is too large",
        }
    }


def test_content_length_oversize_rejected_without_reading_body(security_env):
    counter: list[int] = []
    receive = _receive_from_chunks([b"x" * 1024], counter=counter)
    status, body = _run_asgi(
        api_server.app,
        "POST",
        "/pair/complete",
        headers={
            "Host": "testserver",
            "Content-Type": "application/json",
            "Content-Length": str(api_server.PAIR_REQUEST_MAX_BODY_BYTES + 1),
        },
        receive=receive,
    )
    assert status == 400
    assert _json_body(body) == {
        "detail": {
            "code": "pair_invalid_claim",
            "message": "Request body is too large",
        }
    }
    assert counter == []

    status, body = _run_asgi(
        api_server.app,
        "POST",
        "/client/logs",
        headers={
            "Host": "testserver",
            "Content-Type": "application/x-www-form-urlencoded",
            "Content-Length": str(api_server.CLIENT_LOGS_MAX_BODY_BYTES + 1),
        },
        receive=_receive_from_chunks([b"x"], counter=counter),
    )
    assert status == 413
    assert _json_body(body) == {"detail": "Request body is too large"}
    assert counter == []


def test_pair_complete_chunked_oversize_returns_pair_shape(security_env):
    chunks = [b"a" * 5000 for _ in range(4)]  # 20000 > 16 KiB, no CL
    counter: list[int] = []
    status, body = _run_asgi(
        api_server.app,
        "POST",
        "/pair/complete",
        headers={
            "Host": "testserver",
            "Content-Type": "application/json",
        },
        receive=_receive_from_chunks(chunks, counter=counter),
    )
    assert status == 400
    assert _json_body(body) == {
        "detail": {
            "code": "pair_invalid_claim",
            "message": "Request body is too large",
        }
    }
    assert 1 <= len(counter) <= 4


def test_client_logs_chunked_oversize_returns_413(security_env):
    chunks = [b"x" * (16 * 1024) for _ in range(5)]  # 80 KiB > 64 KiB
    counter: list[int] = []
    status, body = _run_asgi(
        api_server.app,
        "POST",
        "/client/logs",
        headers={
            "Host": "testserver",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        receive=_receive_from_chunks(chunks, counter=counter),
    )
    assert status == 413
    assert _json_body(body) == {"detail": "Request body is too large"}
    assert len(counter) == 5


def test_client_text_worst_case_utf8_accepted_and_over_cap_rejected(
    security_env, monkeypatch
):
    # 200000 four-byte UTF-8 code points, percent-encoded in a form body:
    # roughly 2.4 MB, well under the 4 MiB guard cap.
    text = "\U0001f600" * 200000
    from urllib.parse import urlencode

    body = urlencode({"text": text, "model": "local"}).encode("ascii")
    assert 2_000_000 < len(body) < api_server.CLIENT_TEXT_MAX_BODY_BYTES
    monkeypatch.setattr(api_server, "_paste_on_host", lambda *a, **k: None)
    monkeypatch.setattr(api_server, "_host_filler_filter_enabled", lambda: False)

    with TestClient(api_server.app) as client:
        # Percent-encoded 2.4 MB body passes the 4 MiB guard cap (Starlette's
        # own 1 MB FormParser part limit may still return 400; the point here
        # is that the guard does not reject with 413).
        percent_encoded = client.post(
            "/client/text",
            content=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                api_server.REQUEST_ID_HEADER: "utf8-max",
            },
        )
        # Raw multipart UTF-8 (800 KB) exercises the full 200000-char value
        # through form parsing and succeeds.
        boundary = b"----voxnote"
        multipart_body = (
            b"--"
            + boundary
            + b'\r\nContent-Disposition: form-data; name="text"\r\n\r\n'
            + text.encode("utf-8")
            + b"\r\n--"
            + boundary
            + b'\r\nContent-Disposition: form-data; name="model"\r\n\r\nlocal'
            + b"\r\n--"
            + boundary
            + b"--\r\n"
        )
        ok = client.post(
            "/client/text",
            content=multipart_body,
            headers={
                "Content-Type": (
                    "multipart/form-data; boundary=" + boundary.decode("ascii")
                ),
                api_server.REQUEST_ID_HEADER: "utf8-max-multipart",
            },
        )
    assert percent_encoded.status_code != 413
    assert "Request body is too large" not in percent_encoded.text
    assert ok.status_code == 200
    assert ok.json()["text"] == text

    # Five <1 MiB fields keep Starlette's per-part FormParser limit happy while
    # the total body (~4.5 MiB) crosses the guard's 4 MiB cap.
    over_body = b"&".join(
        b"pad%d=" % i + b"a" * 900_000 for i in range(5)
    )
    assert len(over_body) > api_server.CLIENT_TEXT_MAX_BODY_BYTES
    one_mib = 1024 * 1024
    chunks = [
        over_body[i : i + one_mib] for i in range(0, len(over_body), one_mib)
    ]
    counter: list[int] = []
    status, err_body = _run_asgi(
        api_server.app,
        "POST",
        "/client/text",
        headers={
            "Host": "testserver",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        receive=_receive_from_chunks(chunks, counter=counter),
    )
    assert status == 413
    assert _json_body(err_body) == {"detail": "Request body is too large"}
    assert len(counter) == 5


def test_asr_dynamic_cap_content_length_and_chunked(security_env, monkeypatch):
    monkeypatch.setattr(api_server, "_max_upload_bytes", lambda: 1024)
    cap = 1024 + api_server.ASR_BODY_OVERHEAD_BYTES

    # Content-Length early reject (no upstream receive).
    counter: list[int] = []
    status, body = _run_asgi(
        api_server.app,
        "POST",
        "/asr",
        headers={
            "Host": "testserver",
            "Content-Type": "multipart/form-data; boundary=----x",
            "Content-Length": str(cap + 1),
        },
        receive=_receive_from_chunks([b"x"], counter=counter),
    )
    assert status == 413
    assert _json_body(body) == {"detail": "Request body is too large"}
    assert counter == []

    # Chunked/absent Content-Length: guard aborts at the cap and never drains
    # the rest or reaches the route handler.
    queued = MagicMock()
    monkeypatch.setattr(api_server, "_queued_asr_request", queued)
    boundary = b"----voxnote-hardening"
    prefix = (
        b"--"
        + boundary
        + b'\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
        + b"Content-Type: audio/wav\r\n\r\n"
    )
    suffix = b"\r\n--" + boundary + b"--\r\n"
    # 3 MiB valid file part (> 2 MiB + 1024 cap) split into 64 KiB chunks.
    full_body = prefix + (b"y" * (3 * 1024 * 1024)) + suffix
    chunk = 64 * 1024
    chunks = [
        full_body[i : i + chunk] for i in range(0, len(full_body), chunk)
    ]
    counter = []
    status, body = _run_asgi(
        api_server.app,
        "POST",
        "/asr",
        headers={
            "Host": "testserver",
            "Content-Type": "multipart/form-data; boundary="
            + boundary.decode("ascii"),
        },
        receive=_receive_from_chunks(chunks, counter=counter),
    )
    assert status == 413
    assert _json_body(body) == {"detail": "Request body is too large"}
    expected_max_receives = (cap // chunk) + 2
    assert len(counter) <= expected_max_receives
    assert len(counter) < len(chunks)
    queued.assert_not_called()
    security_env.transcribe.assert_not_called()


class _CountingChunkApp:
    def __init__(self, *, catch_abort: bool = False) -> None:
        self.catch_abort = catch_abort
        self.body_chunks = 0
        self.sent_response = True

    async def __call__(self, scope, receive, send):
        try:
            while True:
                message = await receive()
                if message["type"] != "http.request":
                    continue
                self.body_chunks += len(message.get("body", b""))
                if not message.get("more_body", False):
                    break
        except Exception:
            if not self.catch_abort:
                raise
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"app-response"})


@pytest.mark.parametrize(
    "method,path,expected_cap,expected_total",
    [
        ("POST", "/pair/begin", api_server.PAIR_REQUEST_MAX_BODY_BYTES, 30.0),
        ("POST", "/pair/complete", api_server.PAIR_REQUEST_MAX_BODY_BYTES, 30.0),
        ("POST", "/client/logs", api_server.CLIENT_LOGS_MAX_BODY_BYTES, 30.0),
        ("POST", "/client/key", api_server.CLIENT_KEY_MAX_BODY_BYTES, 30.0),
        ("POST", "/client/text", api_server.CLIENT_TEXT_MAX_BODY_BYTES, None),
        ("POST", "/model/switch", api_server.DEFAULT_POST_MAX_BODY_BYTES, 60.0),
        ("PUT", "/model/switch", api_server.DEFAULT_POST_MAX_BODY_BYTES, 60.0),
        ("PATCH", "/pair/devices/x", api_server.DEFAULT_POST_MAX_BODY_BYTES, 60.0),
        ("GET", "/health", api_server.SAFE_GET_MAX_BODY_BYTES, None),
        ("HEAD", "/health", api_server.SAFE_GET_MAX_BODY_BYTES, None),
        ("DELETE", "/pair/devices/x", api_server.SAFE_GET_MAX_BODY_BYTES, None),
        ("OPTIONS", "/asr", api_server.SAFE_GET_MAX_BODY_BYTES, None),
    ],
)
def test_body_guard_limit_table(method, path, expected_cap, expected_total):
    cap, idle, total = api_server._body_guard_limits(method, path)
    assert cap == expected_cap
    assert idle == api_server.REQUEST_GUARD_IDLE_TIMEOUT_SECONDS
    assert total == expected_total


def test_asr_and_openai_dynamic_body_caps(monkeypatch):
    monkeypatch.setattr(api_server, "_max_upload_bytes", lambda: 1234)
    expected = 1234 + api_server.ASR_BODY_OVERHEAD_BYTES
    for path in ("/asr", "/v1/audio/transcriptions"):
        cap, idle, total = api_server._body_guard_limits("POST", path)
        assert cap == expected
        assert idle == api_server.REQUEST_GUARD_IDLE_TIMEOUT_SECONDS
        assert total is None


@pytest.mark.parametrize(
    "method,path,headers",
    [
        (
            "POST",
            "/client/key",
            {
                "Host": "testserver",
                "Content-Type": "application/x-www-form-urlencoded",
                "Content-Length": str(api_server.CLIENT_KEY_MAX_BODY_BYTES + 1),
            },
        ),
        (
            "POST",
            "/model/switch",
            {
                "Host": "testserver",
                "Content-Type": "application/json",
                "Content-Length": str(api_server.DEFAULT_POST_MAX_BODY_BYTES + 1),
            },
        ),
        (
            "PUT",
            "/client/key",
            {
                "Host": "testserver",
                "Content-Length": str(api_server.DEFAULT_POST_MAX_BODY_BYTES + 1),
            },
        ),
        (
            "GET",
            "/health",
            {
                "Host": "testserver",
                "Content-Length": str(api_server.SAFE_GET_MAX_BODY_BYTES + 1),
            },
        ),
    ],
)
def test_other_method_caps_reject_content_length_early(
    method, path, headers, security_env
):
    fake_app = _CountingChunkApp(catch_abort=True)
    guarded = api_server.VoxNoteGuardMiddleware(fake_app, mode="combined")
    counter: list[int] = []
    scope = _make_scope(method, path, headers=headers)
    receive = _receive_from_chunks([b"x"], counter=counter)
    status, body, _sent = asyncio.run(_call_app(guarded, scope, receive))
    assert status == 413
    assert _json_body(body) == {"detail": "Request body is too large"}
    assert counter == []
    assert fake_app.body_chunks == 0


@pytest.mark.parametrize("catch_abort", [False, True])
def test_middleware_body_cap_aborts_and_does_not_drain_upstream(
    catch_abort, security_env
):
    fake_app = _CountingChunkApp(catch_abort=catch_abort)
    guarded = api_server.VoxNoteGuardMiddleware(fake_app, mode="public")
    cap = api_server.CLIENT_LOGS_MAX_BODY_BYTES
    chunks = [b"z" * (16 * 1024) for _ in range(20)]  # 320 KiB
    upstream_calls: list[int] = []
    scope = _make_scope(
        "POST",
        "/client/logs",
        headers={
            "Host": "testserver",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    receive = _receive_from_chunks(chunks, counter=upstream_calls)
    status, body, sent = asyncio.run(_call_app(guarded, scope, receive))
    assert status == 413
    assert _json_body(body) == {"detail": "Request body is too large"}
    # 64 KiB cap with 16 KiB chunks: abort on the 5th chunk, never drain rest.
    assert len(upstream_calls) == (cap // (16 * 1024)) + 1
    assert len(upstream_calls) < len(chunks)
    assert b"app-response" not in body
    assert all(m.get("body", b"") != b"app-response" for m in sent)


# ---------------------------------------------------------------------------
# Read timeouts (idle) and 408 responses
# ---------------------------------------------------------------------------


def test_middleware_idle_timeout_sends_408_and_suppresses_app(
    security_env, monkeypatch
):
    monkeypatch.setattr(api_server, "REQUEST_GUARD_IDLE_TIMEOUT_SECONDS", 0.05)
    fake_app = _CountingChunkApp(catch_abort=True)
    guarded = api_server.VoxNoteGuardMiddleware(fake_app, mode="public")
    scope = _make_scope(
        "POST",
        "/pair/complete",
        headers={"Host": "testserver", "Content-Type": "application/json"},
    )

    async def stalled_receive():
        await asyncio.Event().wait()

    status, body, sent = asyncio.run(
        _call_app(guarded, scope, stalled_receive)
    )
    assert status == 408
    assert _json_body(body) == {"detail": "Request timed out"}
    assert all(m.get("body", b"") != b"app-response" for m in sent)


def test_pair_complete_stalled_body_returns_408(security_env, monkeypatch):
    monkeypatch.setattr(api_server, "REQUEST_GUARD_IDLE_TIMEOUT_SECONDS", 0.05)
    status, body = _run_asgi(
        api_server.app,
        "POST",
        "/pair/complete",
        headers={
            "Host": "testserver",
            "Content-Type": "application/json",
        },
        receive=_receive_from_chunks([], stall_after_chunks=True),
    )
    assert status == 408
    assert _json_body(body) == {"detail": "Request timed out"}


def test_asr_stalled_body_returns_408_not_500(security_env, monkeypatch):
    monkeypatch.setattr(api_server, "REQUEST_GUARD_IDLE_TIMEOUT_SECONDS", 0.05)
    status, body = _run_asgi(
        api_server.app,
        "POST",
        "/asr",
        headers={
            "Host": "testserver",
            "Content-Type": "multipart/form-data; boundary=----x",
        },
        receive=_receive_from_chunks([], stall_after_chunks=True),
    )
    assert status == 408
    assert _json_body(body) == {"detail": "Request timed out"}
    security_env.transcribe.assert_not_called()


# ---------------------------------------------------------------------------
# Rate limits (remote only) and bucket pruning
# ---------------------------------------------------------------------------


def test_pair_complete_rate_limit_181st_returns_429(security_env):
    with TestClient(api_server.app, client=("192.0.2.71", 40071)) as client:
        for _ in range(api_server.PAIR_COMPLETE_RATE_LIMIT):
            resp = client.post(
                "/pair/complete",
                json={"pin": "000000", "device_name": "rate-test"},
            )
            assert resp.status_code != 429
        limited = client.post(
            "/pair/complete",
            json={"pin": "000000", "device_name": "rate-test"},
        )
    assert limited.status_code == 429
    assert limited.json()["detail"].startswith("Too many requests. Retry in ")
    assert limited.json()["detail"].endswith(" seconds.")
    assert int(limited.headers["Retry-After"]) >= 1


@pytest.mark.parametrize("path", ["/health", "/ready"])
def test_health_ready_rate_limit_121st_returns_429(path, security_env):
    with TestClient(api_server.app, client=("192.0.2.72", 40072)) as client:
        for _ in range(api_server.HEALTH_RATE_LIMIT):
            assert client.get(path).status_code != 429
        limited = client.get(path)
    assert limited.status_code == 429
    assert limited.json()["detail"].startswith("Too many requests. Retry in ")
    assert int(limited.headers["Retry-After"]) >= 1


def test_rate_limits_exempt_loopback_and_testclient(security_env):
    with TestClient(api_server.app) as testclient:
        for _ in range(api_server.HEALTH_RATE_LIMIT + 5):
            assert testclient.get("/health").status_code == 200
    with TestClient(
        api_server.app, client=("127.0.0.1", 40073)
    ) as loopback_client:
        for _ in range(api_server.HEALTH_RATE_LIMIT + 5):
            assert loopback_client.get("/health").status_code == 200


def test_rate_limit_bucket_pruning_and_cap(monkeypatch):
    buckets: dict[str, list[float]] = defaultdict(list)
    now = time.time()
    buckets["stale-key"] = [now - 120.0]
    monkeypatch.setattr(api_server, "_RATE_LIMIT_SWEEP_EVERY", 1)
    retry = api_server._record_guarded_rate_limit(
        buckets, "fresh-key", 5, 60.0
    )
    assert retry is None
    assert "stale-key" not in buckets
    assert buckets["fresh-key"]

    # Current key's out-of-window hits are dropped as well.
    buckets2: dict[str, list[float]] = defaultdict(list)
    buckets2["ip"] = [now - 100.0, now - 90.0]
    assert api_server._record_guarded_rate_limit(buckets2, "ip", 5, 60.0) is None
    assert len(buckets2["ip"]) == 1

    # Dict-size cap: active keys beyond the cap are evicted, keeping the caller.
    buckets3: dict[str, list[float]] = defaultdict(list)
    monkeypatch.setattr(api_server, "_RATE_LIMIT_MAX_KEYS", 3)
    for i in range(3):
        buckets3[f"old-{i}"] = [now]
    assert api_server._record_guarded_rate_limit(buckets3, "new", 5, 60.0) is None
    assert len(buckets3) <= 3
    assert "new" in buckets3


# ---------------------------------------------------------------------------
# Health addresses cache
# ---------------------------------------------------------------------------


def test_health_addresses_cached_but_capabilities_not_cached(
    security_env, monkeypatch
):
    calls: list[int] = []

    def fake_ips():
        calls.append(1)
        return ["192.0.2.100"]

    monkeypatch.setattr(api_server, "_local_lan_ips", fake_ips)
    monkeypatch.setattr(api_server, "_api_key", "health-key")
    with TestClient(api_server.app) as client:
        anonymous = client.get("/health")
        first = client.get(
            "/health", headers={"Authorization": "Bearer health-key"}
        )
        second = client.get(
            "/health", headers={"Authorization": "Bearer health-key"}
        )
        invalid = client.get(
            "/health", headers={"Authorization": "Bearer bogus"}
        )
    assert anonymous.json()["remote_output_allowed"] is False
    assert first.json()["addresses"] == ["192.0.2.100"]
    assert second.json()["addresses"] == ["192.0.2.100"]
    assert first.json()["remote_output_allowed"] is True
    assert invalid.status_code == 401
    assert len(calls) == 1

    monkeypatch.setattr(api_server, "_allow_remote_host_output", False)
    with TestClient(api_server.app) as client:
        off = client.get(
            "/health", headers={"Authorization": "Bearer health-key"}
        )
        monkeypatch.setattr(api_server, "_allow_remote_host_output", True)
        on = client.get(
            "/health", headers={"Authorization": "Bearer health-key"}
        )
        no_bearer = client.get("/health")
    assert off.json()["remote_output_allowed"] is False
    assert on.json()["remote_output_allowed"] is True
    assert no_bearer.json()["remote_output_allowed"] is False
    assert len(calls) == 1

    api_server._clear_health_addresses_cache()
    with TestClient(api_server.app) as client:
        after_clear = client.get(
            "/health", headers={"Authorization": "Bearer health-key"}
        )
    assert after_clear.json()["addresses"] == ["192.0.2.100"]
    assert len(calls) == 2

    returned = api_server._health_addresses_cached()
    returned.append("mutated")
    assert "mutated" not in api_server._health_addresses_cached()


# ---------------------------------------------------------------------------
# Bounded pairing reader and log sanitization
# ---------------------------------------------------------------------------


def test_read_pair_json_object_bounded_and_rejects_early(security_env):
    from starlette.requests import Request

    # Content-Length over cap rejects before any receive call.
    counter: list[int] = []
    scope = _make_scope(
        "POST",
        "/pair/complete",
        headers={
            "Host": "testserver",
            "Content-Type": "application/json",
            "Content-Length": str(api_server.PAIR_REQUEST_MAX_BODY_BYTES + 10),
        },
    )
    req = Request(scope, _receive_from_chunks([b"{}"], counter=counter))
    with pytest.raises(api_server.HTTPException) as exc_info:
        asyncio.run(api_server._read_pair_json_object(req))
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == {
        "code": "pair_invalid_claim",
        "message": "Request body is too large",
    }
    assert counter == []

    # Chunked body over cap stops at the cap.
    counter = []
    scope = _make_scope(
        "POST",
        "/pair/complete",
        headers={"Host": "testserver", "Content-Type": "application/json"},
    )
    chunks = [b"a" * 4096 for _ in range(6)]  # 24 KiB > 16 KiB
    req = Request(scope, _receive_from_chunks(chunks, counter=counter))
    with pytest.raises(api_server.HTTPException) as exc_info:
        asyncio.run(api_server._read_pair_json_object(req))
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["message"] == "Request body is too large"
    assert 1 <= len(counter) <= len(chunks)

    # Guard abort sentinel is re-raised, not wrapped as pair_invalid_claim.
    scope = _make_scope(
        "POST",
        "/pair/complete",
        headers={"Host": "testserver", "Content-Type": "application/json"},
    )

    async def aborting_receive():
        raise api_server._RequestGuardAbort()

    req = Request(scope, aborting_receive)
    with pytest.raises(api_server._RequestGuardAbort):
        asyncio.run(api_server._read_pair_json_object(req))


def test_pairing_log_sanitization(caplog, tmp_path):
    assert _log_safe("bad\nname\twith\rcontrol") == "bad name with control"
    assert len(_log_safe("x" * 200)) == 64
    assert _log_safe(None) == ""

    manager = PairingManager(storage_path=tmp_path / "pair.json")
    started = manager.start_pairing(role="guest")
    with caplog.at_level(logging.INFO, logger="src.pairing"):
        manager.complete_pairing(
            started["session_id"],
            started["pin"],
            device_name="Bad\nName\tInjected",
        )
    messages = [record.getMessage() for record in caplog.records]
    assert any("Pairing completed for device" in m for m in messages)
    for message in messages:
        assert "\n" not in message
        assert "\t" not in message
        assert "\r" not in message
    assert any("Bad Name Injected" in m for m in messages)
