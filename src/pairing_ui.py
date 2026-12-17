"""UI helpers for the PIN-based device pairing flow.

The host side (``Pair New Device`` in the tray) lives in the same process
as the API server, so it can call :func:`src.api_server.get_pairing`
directly without going over the network. The client side (``Connect to
Host...`` in the laptop's tray) must POST to the host's
``/pair/complete`` endpoint because the laptop runs on a different
machine.

The helpers in this module are intentionally split out from the dialog
code so they are trivial to unit-test and so the dialog code stays
focused on presentation. The plaintext bearer token is *never* logged
or echoed back through these helpers; callers receive it from the
return value and are responsible for persisting it locally via the
existing ``_persist`` flow.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


class PairingClientError(Exception):
    """Raised when a remote ``/pair/complete`` call fails.

    The message is safe to display to the user; it contains the HTTP
    status (when available) and the server's ``detail`` field, but never
    the plaintext token. ``status`` is the HTTP status when the host
    answered (even with an error), and ``None`` for network failures --
    callers use this to decide whether trying another route can help.
    """

    def __init__(self, message: str, *, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


def start_pairing_local(name_hint: str = "") -> Dict[str, Any]:
    """In-process call to mint a fresh PIN.

    Returns a dict with the same shape as the ``/pair/start`` response:
    ``session_id``, ``pin``, ``expires_at``, ``expires_in``,
    ``max_attempts``. The plaintext ``pin`` is the only copy ever
    produced; the manager stores only its SHA-256 hash.
    """
    from src.api_server import get_pairing

    return get_pairing().start_pairing(name_hint=name_hint)


def _build_pair_complete_url(host: str, port: int) -> str:
    """Return a normalized ``http(s)://host[:port]/pair/complete`` URL.

    Accepts bare hostnames, ``host:port`` strings, or full URLs. If the
    caller supplies only a scheme+host, the configured ``port`` is
    appended. The result has no trailing slash.
    """
    value = (host or "").strip().rstrip("/")
    if not value:
        value = "http://127.0.0.1"
    if "://" not in value:
        value = f"http://{value}"
    after_scheme = value.split("://", 1)[1]
    host_part = after_scheme.split("/", 1)[0]
    if ":" not in host_part:
        try:
            value = value.replace(host_part, f"{host_part}:{int(port)}", 1)
        except (TypeError, ValueError):
            pass
    return f"{value}/pair/complete"


def complete_pairing_remote(
    host: str,
    port: int,
    pin: str,
    device_name: str,
    session_id: Optional[str] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """POST to a host's ``/pair/complete`` and return the response body.

    Raises :class:`PairingClientError` on network errors, HTTP errors,
    or malformed responses. The plaintext token is the only copy the
    host ever produces; the caller is responsible for persisting it
    locally. The token is included in the returned dict but never
    logged by this module.

    The default payload is PIN-only (``{"pin", "device_name"}``); the
    host uses the PIN to locate the unique active session and mints a
    bearer token. ``session_id`` is accepted for backwards compatibility
    with older hosts/clients but is not required: when omitted the
    payload does not include the field at all, so the laptop never has
    to copy a long session id.
    """
    url = _build_pair_complete_url(host, port)
    payload: Dict[str, Any] = {
        "pin": (pin or "").strip(),
        "device_name": ((device_name or "").strip() or "LAN device")[:64],
    }
    if session_id:
        payload["session_id"] = session_id.strip()
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        message = _extract_http_detail(exc)
        raise PairingClientError(
            f"Host returned HTTP {exc.code}: {message}",
            status=exc.code,
        ) from exc
    except urllib.error.URLError as exc:
        raise PairingClientError(
            f"Cannot reach host at {url}: {exc.reason}"
        ) from exc
    except Exception as exc:
        raise PairingClientError(
            f"Pairing request to {url} failed: {exc}"
        ) from exc

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise PairingClientError(
            f"Host returned invalid JSON: {exc}"
        ) from exc
    if not isinstance(parsed, dict) or "token" not in parsed:
        raise PairingClientError("Host response did not include a token.")
    return parsed


def _extract_http_detail(exc: urllib.error.HTTPError) -> str:
    """Best-effort extraction of the server's ``detail`` message.

    Falls back to the raw body when JSON parsing fails. Always returns
    a string the user can read; never raises.
    """
    try:
        body = exc.read().decode("utf-8", errors="replace")
    except Exception:
        return ""
    try:
        parsed = json.loads(body)
    except Exception:
        return body.strip() or ""
    if isinstance(parsed, dict):
        detail = parsed.get("detail")
        if detail:
            return str(detail)
    return body.strip() or ""


__all__ = [
    "PairingClientError",
    "start_pairing_local",
    "complete_pairing_remote",
    "_build_pair_complete_url",
]
