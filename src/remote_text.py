"""Durable delivery of locally recognized text to the configured SRS host.

No model is loaded on either side. Receipts are bounded/in-memory on the host,
so this does not promise exactly-once paste across host restarts/cache eviction.
"""

import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

from src.models.api_endpoint import APIEndpointAdapter, REQUEST_ID_HEADER, _normalize_base_url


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
    # HTTP adapter is only used as an authenticated transport. Never call load,
    # /health, warmup, transcribe or switch the application's active service.
    transport = APIEndpointAdapter()
    transport._base_url = base_url
    transport._token = endpoint.get("token", "")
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
