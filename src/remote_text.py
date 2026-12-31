"""Durable delivery of locally recognized text to the configured SRS host.

No model is loaded on either side. Receipts are bounded/in-memory on the host,
so this does not promise exactly-once paste across host restarts/cache eviction.
"""

import hmac
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

from src.host_pin import (
    CHANGED_PIN_MESSAGE,
    MISSING_PIN_MESSAGE,
    HostPinError,
    compute_host_id_from_cert_pem,
    resolve_host_pin_state,
)
from src.models.api_endpoint import (
    APIEndpointAdapter,
    APIEndpointError,
    REQUEST_ID_HEADER,
    _normalize_base_url,
)


def _resolve_pin_root():
    root = None
    main_module = sys.modules.get("src.main")
    if main_module is not None:
        root = getattr(main_module, "PROJECT_ROOT", None)
    return root


def _resolve_endpoint_pin(endpoint: dict) -> tuple[str, str]:
    """Return validated ``(cert_pem, host_id)`` for pending-text delivery.

    Fails closed when the pin is missing, inconsistent or when the shared
    pin files cannot be read.  The token is never used before this returns.
    Uses the shared resolver so the reported reason matches host pairing
    (legacy token-only, incomplete, corrupt, mismatch, unreadable).
    """
    cert_pem = str(endpoint.get("pinned_cert_pem") or "").strip()
    host_id = str(endpoint.get("host_id") or "").strip().lower()
    if not cert_pem or not host_id:
        pin, problem = resolve_host_pin_state(_resolve_pin_root())
        if problem:
            raise APIEndpointError(problem)
        cert_pem = cert_pem or pin.cert_pem
        host_id = host_id or pin.host_id
    if not cert_pem or not host_id:
        raise APIEndpointError(MISSING_PIN_MESSAGE)
    try:
        computed = compute_host_id_from_cert_pem(cert_pem)
    except HostPinError as exc:
        raise APIEndpointError(str(exc)) from exc
    if not hmac.compare_digest(computed, host_id):
        raise APIEndpointError(CHANGED_PIN_MESSAGE)
    return cert_pem, host_id


def list_pending_text(directory: Path) -> list[Path]:
    return sorted(directory.glob("pending_text_*.json")) if directory.exists() else []


def save_pending_text(directory: Path, text: str, model: str, endpoint: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    request_id = uuid.uuid4().hex
    path = directory / f"pending_text_{time.time_ns():020d}_{request_id}.json"
    payload = {
        "request_id": request_id, "text": text, "model": model,
        "base_url": _normalize_base_url(endpoint["url"], endpoint["port"]),
    }
    fd, temp = tempfile.mkstemp(prefix=".text_", suffix=".tmp", dir=str(directory))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return path


def deliver_pending_text(path: Path, endpoint: dict) -> str:
    payload = json.loads(path.read_text(encoding="utf-8"))
    base_url = _normalize_base_url(endpoint["url"], endpoint["port"])
    if payload["base_url"] != base_url:
        raise ValueError("Pending text belongs to another host; restore that endpoint to deliver it")
    cert_pem, host_id = _resolve_endpoint_pin(endpoint)
    token = str(endpoint.get("token") or "")
    if not token:
        pin, problem = resolve_host_pin_state(_resolve_pin_root())
        if problem:
            raise APIEndpointError(problem)
        token = pin.token
    if not token:
        raise APIEndpointError(
            "Host bearer token missing; Forget host and re-pair."
        )
    # HTTPS adapter is only used as a pinned authenticated transport. Never
    # call load, /health, warmup, transcribe or switch the application's
    # active service.
    transport = APIEndpointAdapter()
    transport._base_url = base_url
    transport._token = token
    transport._pinned_cert_pem = cert_pem
    raw = transport._request(
        "POST", "/client/text",
        data=urlencode({"text": payload["text"], "model": payload["model"]}).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded", REQUEST_ID_HEADER: payload["request_id"]},
        timeout=30.0,
    )
    result = json.loads(raw.decode("utf-8"))
    if result.get("status") != "ok":
        raise RuntimeError("Host did not acknowledge text delivery")
    path.unlink()  # only acknowledged delivery removes durable text
    return str(result.get("text") or "")
