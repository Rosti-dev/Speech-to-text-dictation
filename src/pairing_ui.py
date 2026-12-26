"""UI helpers for pairing v3 (matching code + host Allow, PIN legacy fallback).

The host side (``Pair New Device`` in the tray) lives in the same process
as the API server, so it can call :func:`src.api_server.get_pairing`
directly without going over the network.  The client side (``Connect to
Host...`` in the laptop's tray) speaks HTTPS to the host's ``/pair/begin``,
``/pair/complete`` and ``/pair/me`` endpoints.

Security notes
--------------
* Public API is HTTPS-only.  Explicit ``http://`` URLs are rejected at every
  client entrypoint with a re-pair / use-https error.
* The bootstrap TLS handshake accepts the host's self-signed certificate
  only to observe it (no token or cookie is sent).  The observed certificate
  DER is converted to PEM and its SPKI SHA-256 becomes ``host_id``; the
  ``/pair/begin`` request is sent on that same TLS connection, and every
  later request (``/pair/complete`` polls, ``/pair/me``) uses an SSLContext
  pinned to that exact certificate (``check_hostname=False``, no system CA
  trust).
* The matching code is computed locally from the observed certificate SPKI
  plus the ``/pair/begin`` response values; the server-supplied code (if
  any) is never trusted.
* Tokens, PINs, claim tokens and pairing codes are never logged.

The helpers in this module are intentionally split out from the dialog
code so they are trivial to unit-test and so the dialog code stays focused
on presentation.
"""

from __future__ import annotations

import hmac
import http.client
import ipaddress
import json
import logging
import secrets
import ssl
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass
from typing import Any, Dict, Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from src import host_addresses
from src.host_pin import (
    CHANGED_PIN_MESSAGE,
    HostPinError,
    build_pinned_ssl_context,
    cert_pem_from_der,
    compute_host_id_from_cert_der,
    compute_host_id_from_cert_pem,
    normalize_https_base_url,
    spki_der_from_cert_der,
)
from src.pairing import (
    PHONE_NONCE_BYTES,
    VALID_PLATFORMS,
    PairingProtocolError,
    b64url_encode,
    compute_sas_code,
)

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 0.75
PAIR_REQUEST_TIMEOUT_SECONDS = 15.0
COMPLETE_POLL_TIMEOUT_SECONDS = 130.0

CANCELABLE_SESSION_STATES = frozenset(
    {"created", "claimed", "phone_confirmed"}
)
# Live request states that warrant a host popup when pairing mode is on.
POPUP_REQUEST_STATES = frozenset({"claimed", "phone_confirmed"})


def role_label(role: str) -> str:
    """Return the human-readable role label used in host dialog copy."""
    return (
        "Owner (PC output)"
        if str(role or "").strip().lower() == "owner"
        else "Guest (transcription only)"
    )


def should_show_request_popup(
    mode_enabled: bool,
    live_requests: list[dict],
    seen_ids: set[str],
) -> Optional[dict]:
    """Return the oldest unseen phone request that should open a popup.

    ``live_requests`` is expected in oldest-first order (as returned by
    :func:`list_live_sessions_local`). Only ``claimed`` and
    ``phone_confirmed`` requests are eligible; nothing is shown while pairing
    mode is off, and already-seen session ids are skipped.
    """
    if not mode_enabled:
        return None
    for request in live_requests or []:
        if not isinstance(request, dict):
            continue
        state = str(request.get("state") or "").strip().lower()
        if state not in POPUP_REQUEST_STATES:
            continue
        session_id = str(request.get("session_id") or "")
        if not session_id or session_id in seen_ids:
            continue
        return request
    return None


def can_cancel_session(state: str) -> bool:
    """True when closing the host dialog may cancel a session in ``state``."""
    return str(state or "").strip().lower() in CANCELABLE_SESSION_STATES


def should_auto_renew_session(
    state: str,
    *,
    auto_renews_used: int,
    max_auto_renews: int = 1,
) -> bool:
    """True only for an expired session that still has an auto-renew left."""
    if str(state or "").strip().lower() != "expired":
        return False
    try:
        used = int(auto_renews_used)
        limit = int(max_auto_renews)
    except (TypeError, ValueError):
        return False
    return used < limit


class PairingClientError(Exception):
    """Raised when a remote pairing call fails.

    The message is safe to display to the user; it contains the HTTP
    status (when available) and the server's ``detail`` message/code, but
    never the plaintext token/PIN/claim token/code.  ``status`` is the HTTP
    status when the host answered (even with an error), and ``None`` for
    network/local failures -- callers use this to decide whether trying
    another route can help.
    """

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        code: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass
class RemotePairingCandidate:
    """Result of a successful ``/pair/begin`` claim (method 3)."""

    host: str
    port: int
    base_url: str
    cert_pem: str
    host_id: str
    session_id: str
    claim_token: str
    role: str
    code: str
    device_name: str
    platform: str


@dataclass
class HostEndpointRow:
    """One host HTTPS endpoint offered to a phone in the pairing dialog."""

    url: str
    ip: str
    label: str
    reachable: bool
    recommended: bool


@dataclass(frozen=True)
class SessionView:
    """Pure display view of a host pairing session status."""

    state: str
    heading: str
    detail: str
    code: str
    code_visible: bool
    allow_enabled: bool
    deny_enabled: bool
    terminal: bool
    role: str
    device_name: str
    platform: str
    source_ip: str
    phone_confirmed: bool
    expires_in: int


# ---------------------------------------------------------------------------
# Host-side in-process helpers
# ---------------------------------------------------------------------------


def _wrap_protocol_error(exc: PairingProtocolError) -> PairingClientError:
    return PairingClientError(
        str(exc), status=exc.status, code=exc.code
    )


def start_pairing_local(name_hint: str = "", role: str = "guest") -> Dict[str, Any]:
    """In-process call to start a pairing session.

    Returns a dict with the same shape as the admin ``/pair/start``
    response: ``session_id``, ``pin``, ``expires_at``, ``expires_in``,
    ``max_attempts``, ``role``.  The plaintext ``pin`` is only for the
    hidden legacy fallback; the method 3 host dialog ignores and never
    displays it.
    """
    from src.api_server import get_pairing

    try:
        return get_pairing().start_pairing(name_hint=name_hint, role=role)
    except PairingProtocolError as exc:
        raise _wrap_protocol_error(exc) from exc


def session_status_local(session_id: str) -> Optional[Dict[str, Any]]:
    """In-process session status lookup (``None`` when unknown)."""
    from src.api_server import get_pairing

    try:
        return get_pairing().get_session_status(session_id)
    except PairingProtocolError as exc:
        raise _wrap_protocol_error(exc) from exc


def current_session_local() -> Optional[Dict[str, Any]]:
    """In-process lookup of the active live pairing session, or ``None``."""
    from src.api_server import get_pairing

    try:
        return get_pairing().current_session()
    except PairingProtocolError as exc:
        raise _wrap_protocol_error(exc) from exc


def decide_session_local(session_id: str, allow: bool) -> Dict[str, Any]:
    """In-process host operator Allow/Deny decision."""
    from src.api_server import get_pairing

    try:
        return get_pairing().decide_pairing(session_id, bool(allow))
    except PairingProtocolError as exc:
        raise _wrap_protocol_error(exc) from exc


def cancel_session_local(session_id: str) -> Optional[Dict[str, Any]]:
    """Cancel an in-flight local pairing session (dialog close/restart).

    Returns the status dict only when a live (created/claimed/phone_confirmed)
    session actually transitioned to ``cancelled``.  An ``approved`` session
    is deliberately left untouched (closing the host dialog must not deny a
    phone that is about to finish), and terminal/unknown sessions return
    ``None``.
    """
    from src.api_server import get_pairing

    try:
        status = get_pairing().cancel_pairing(session_id)
    except PairingProtocolError as exc:
        raise _wrap_protocol_error(exc) from exc
    if status is not None and status.get("state") == "cancelled":
        return status
    return None


def pairing_mode_status_local() -> Dict[str, Any]:
    """In-process lookup of host pairing-mode status."""
    from src.api_server import get_pairing

    try:
        return get_pairing().pairing_mode_status()
    except PairingProtocolError as exc:
        raise _wrap_protocol_error(exc) from exc


def set_pairing_mode_local(
    enabled: bool,
    ttl_seconds: Optional[int] = None,
    allow_owner: Optional[bool] = None,
) -> Dict[str, Any]:
    """In-process enable/disable of host pairing mode."""
    from src.api_server import get_pairing

    manager = get_pairing()
    try:
        if enabled:
            return manager.enable_pairing_mode(
                ttl_seconds=ttl_seconds, allow_owner=allow_owner
            )
        status = manager.disable_pairing_mode()
        if allow_owner is not None:
            status = manager.set_pairing_mode_allow_owner(bool(allow_owner))
        return status
    except PairingProtocolError as exc:
        raise _wrap_protocol_error(exc) from exc


def set_pairing_mode_allow_owner_local(value: bool) -> Dict[str, Any]:
    """In-process toggle of whether phone-origin ``owner`` requests are allowed."""
    from src.api_server import get_pairing

    try:
        return get_pairing().set_pairing_mode_allow_owner(bool(value))
    except PairingProtocolError as exc:
        raise _wrap_protocol_error(exc) from exc


def list_live_sessions_local() -> list[Dict[str, Any]]:
    """In-process list of all live sessions (oldest first, with origin)."""
    from src.api_server import get_pairing

    try:
        return get_pairing().list_live_sessions()
    except PairingProtocolError as exc:
        raise _wrap_protocol_error(exc) from exc


def session_view(status: Optional[Dict[str, Any]]) -> SessionView:
    """Turn a ``/pair/session`` status dict into display state.

    ``allow_enabled`` is true only when the phone has confirmed the matching
    code (``phone_confirmed`` / state ``phone_confirmed``) and the session is
    still live and undecided.  The code is never visible before ``claimed``.
    """
    if not status or not isinstance(status, dict):
        return SessionView(
            state="missing",
            heading="Pairing session not found",
            detail="Start a new pairing session.",
            code="",
            code_visible=False,
            allow_enabled=False,
            deny_enabled=False,
            terminal=True,
            role="",
            device_name="",
            platform="",
            source_ip="",
            phone_confirmed=False,
            expires_in=0,
        )

    state = str(status.get("state") or "unknown").lower()
    role = str(status.get("role") or "guest")
    device_name = str(status.get("device_name") or "")
    platform = str(status.get("platform") or "")
    source_ip = str(status.get("source_ip") or "")
    phone_confirmed = bool(status.get("phone_confirmed", False))
    try:
        expires_in = max(0, int(status.get("expires_in", 0) or 0))
    except (TypeError, ValueError):
        expires_in = 0
    raw_code = status.get("code")
    code = str(raw_code) if raw_code and state != "created" else ""
    code_visible = bool(code)
    terminal_states = {"consumed", "denied", "expired", "cancelled"}
    terminal = state in terminal_states or state == "missing"

    label = role_label(role)
    request_role_text = (
        "Owner device (PC output)"
        if role == "owner"
        else "Guest (transcription only)"
    )
    device_bits = " ".join(
        part for part in (device_name, f"({platform})" if platform else "") if part
    )
    claimed_detail = (
        f"{device_bits or 'A device'}"
        + (f" from {source_ip}" if source_ip else "")
        + f" wants to pair as {request_role_text}."
    )

    if state == "created":
        heading = "Waiting for a device to connect..."
        detail = (
            "Waiting for a device to connect. On the phone: Pair with host "
            "and enter the address, then compare the matching code and tap "
            "Codes match on the phone, then click Allow here."
        )
        allow_enabled = False
        deny_enabled = True
    elif state == "claimed":
        heading = "Device connected - compare the code"
        detail = (
            f"{claimed_detail} Compare the code shown on both screens. "
            "On the phone tap 'Codes match', then click Allow here."
        )
        allow_enabled = False
        deny_enabled = True
    elif state == "phone_confirmed":
        heading = "Codes match? Approve the device"
        detail = (
            f"{claimed_detail} On the phone tap 'Codes match'. The phone "
            f"confirmed the code; click Allow here to grant access ({label})."
        )
        allow_enabled = bool(phone_confirmed)
        deny_enabled = True
    elif state == "approved":
        heading = "Approved - waiting for the device to finish"
        detail = (
            f"{claimed_detail} Approved - waiting for the phone to finish. "
            "Keep this window open."
        )
        allow_enabled = False
        deny_enabled = False
    elif state == "consumed":
        heading = "Device paired"
        detail = (
            f"{device_name or 'The device'} paired successfully "
            f"({label})."
        )
        allow_enabled = False
        deny_enabled = False
    elif state == "denied":
        heading = "Pairing denied"
        detail = "The pairing request was denied. The device must start over."
        allow_enabled = False
        deny_enabled = False
    elif state == "expired":
        heading = "Pairing session expired"
        detail = "The pairing code expired. Start a new session on the host."
        allow_enabled = False
        deny_enabled = False
    elif state == "cancelled":
        heading = "Pairing cancelled"
        detail = "The pairing session was cancelled. Start a new session."
        allow_enabled = False
        deny_enabled = False
    else:
        heading = "Pairing status unavailable"
        detail = f"Unknown pairing state: {state}"
        allow_enabled = False
        deny_enabled = False

    # Defensive clamp: Allow can never be enabled on a terminal/decided
    # session or before the phone has confirmed the code.
    if terminal or state != "phone_confirmed":
        allow_enabled = False

    return SessionView(
        state=state,
        heading=heading,
        detail=detail,
        code=code,
        code_visible=code_visible,
        allow_enabled=allow_enabled,
        deny_enabled=deny_enabled,
        terminal=terminal,
        role=role,
        device_name=device_name,
        platform=platform,
        source_ip=source_ip,
        phone_confirmed=phone_confirmed,
        expires_in=expires_in,
    )


def build_host_endpoint_urls(
    bound_host: str, port: int, lan_ips: list[str]
) -> list[tuple[str, bool]]:
    """Return ``(https_url, reachable_from_lan)`` rows for the host dialog."""
    try:
        port_int = int(port)
    except (TypeError, ValueError):
        port_int = 9000
    bound = str(bound_host or "127.0.0.1").strip()
    bound_is_loopback = bound in ("127.0.0.1", "localhost", "::1")
    bound_is_any = bound in ("0.0.0.0", "::")
    rows: list[tuple[str, bool]] = []
    if bound_is_any:
        for ip in lan_ips:
            rows.append((f"https://{ip}:{port_int}", True))
    elif bound_is_loopback:
        rows.append((f"https://{bound}:{port_int}", False))
        for ip in lan_ips:
            rows.append((f"https://{ip}:{port_int}", False))
    else:
        rows.append((f"https://{bound}:{port_int}", True))
    return rows


_TAILSCALE_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_PRIVATE_NETWORKS = (
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
)


def _parse_ipv4(ip: str) -> Optional[ipaddress.IPv4Address]:
    try:
        return ipaddress.IPv4Address(str(ip or "").strip())
    except ValueError:
        return None


def _is_tailscale(ip: str, interface_name: str = "") -> bool:
    if "tailscale" in str(interface_name or "").lower():
        return True
    addr = _parse_ipv4(ip)
    return bool(addr is not None and addr in _TAILSCALE_NETWORK)


def _is_private_rfc1918(ip: str) -> bool:
    addr = _parse_ipv4(ip)
    if addr is None:
        return False
    return any(addr in network for network in _PRIVATE_NETWORKS)


def _endpoint_label(ip: str, interface_name: str = "") -> str:
    if _is_tailscale(ip, interface_name):
        return "Tailscale"
    if _is_private_rfc1918(ip):
        return "LAN"
    name = str(interface_name or "").strip()
    return name or "Network"


def _endpoint_sort_key(index: int, ip: str, interface_name: str) -> tuple:
    if _is_tailscale(ip, interface_name):
        return (1, 0, index)
    if _is_private_rfc1918(ip):
        # Prefer the common 192.168.* home/office LANs before other RFC1918.
        preferred = 0 if ip.startswith("192.168.") else 1
        return (0, preferred, index)
    return (2, 0, index)


def enumerate_host_endpoint_rows(
    bound_host: str,
    port: int,
    entries: Optional[list[tuple[str, str]]] = None,
) -> list[HostEndpointRow]:
    """Build ordered endpoint rows for the host pairing dialog.

    ``entries`` is a list of ``(ip, interface_name)``; when omitted the host's
    filtered IPv4 enumeration is used. Non-loopback private LAN addresses are
    listed first (192.168.* preferred), then Tailscale, then everything else.
    """
    try:
        port_int = int(port)
    except (TypeError, ValueError):
        port_int = 9000
    bound = str(bound_host or "127.0.0.1").strip()
    bound_is_loopback = bound in ("127.0.0.1", "localhost", "::1")
    bound_is_any = bound in ("0.0.0.0", "::")

    if entries is None:
        try:
            entries = host_addresses.enumerate_host_ipv4_entries()
        except Exception:
            logger.debug(
                "Host endpoint enumeration failed; using no LAN endpoints",
                exc_info=True,
            )
            entries = []

    deduped: list[tuple[str, str]] = []
    seen: set[str] = set()
    for ip, interface_name in entries or []:
        ip_text = str(ip or "").strip()
        if not ip_text or ip_text in seen:
            continue
        seen.add(ip_text)
        deduped.append((ip_text, str(interface_name or "")))

    if not bound_is_any and not bound_is_loopback:
        interface_name = next(
            (name for ip, name in deduped if ip == bound), ""
        )
        return [
            HostEndpointRow(
                url=f"https://{bound}:{port_int}",
                ip=bound,
                label=_endpoint_label(bound, interface_name),
                reachable=True,
                recommended=True,
            )
        ]

    ordered = sorted(
        enumerate(deduped),
        key=lambda pair: _endpoint_sort_key(pair[0], pair[1][0], pair[1][1]),
    )
    ordered_entries = [pair[1] for pair in ordered]

    rows: list[HostEndpointRow] = []
    if bound_is_loopback:
        rows.append(
            HostEndpointRow(
                url=f"https://{bound}:{port_int}",
                ip=bound,
                label=_endpoint_label(bound),
                reachable=False,
                recommended=not ordered_entries,
            )
        )
        for ip, interface_name in ordered_entries:
            rows.append(
                HostEndpointRow(
                    url=f"https://{ip}:{port_int}",
                    ip=ip,
                    label=_endpoint_label(ip, interface_name),
                    reachable=False,
                    recommended=False,
                )
            )
        if ordered_entries:
            # The first LAN row is the useful one to show when the host is
            # reachable; loopback itself is not recommended.
            rows[1].recommended = True
        return rows

    for index, (ip, interface_name) in enumerate(ordered_entries):
        rows.append(
            HostEndpointRow(
                url=f"https://{ip}:{port_int}",
                ip=ip,
                label=_endpoint_label(ip, interface_name),
                reachable=True,
                recommended=index == 0,
            )
        )
    return rows


# ---------------------------------------------------------------------------
# HTTPS transport helpers
# ---------------------------------------------------------------------------


def _extract_detail_bytes(raw: bytes) -> tuple[str, Optional[str]]:
    """Extract ``(message, code)`` from an HTTP error body without raising."""
    try:
        text = raw.decode("utf-8", errors="replace").strip()
    except Exception:
        return "", None
    if not text:
        return "", None
    try:
        parsed = json.loads(text)
    except Exception:
        return text, None
    if isinstance(parsed, dict):
        detail = parsed.get("detail")
        if isinstance(detail, dict):
            code = detail.get("code")
            message = detail.get("message") or detail.get("msg") or ""
            if not message:
                message = str(detail)
            return str(message), (str(code) if code is not None else None)
        if detail is not None:
            return str(detail), None
        code = parsed.get("code")
        message = parsed.get("message") or ""
        return str(message or text), (str(code) if code is not None else None)
    return text, None


def _split_https_target(base_url: str) -> tuple[str, int, str]:
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme.lower() != "https":
        raise PairingClientError(
            "Insecure non-HTTPS URL; use https:// and re-pair the host.",
            code="https_required",
        )
    host = parsed.hostname
    if not host:
        raise PairingClientError(
            "Host URL is missing a hostname.", code="https_required"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise PairingClientError(f"Invalid host port: {exc}") from exc
    prefix = (parsed.path or "").rstrip("/")
    return host, int(port or 443), prefix


def _send_json_on_connection(
    conn: http.client.HTTPSConnection,
    method: str,
    path: str,
    payload: Optional[dict] = None,
    headers: Optional[dict[str, str]] = None,
    *,
    base_url: str,
) -> dict:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    body: Optional[bytes] = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=body, headers=req_headers)
        response = conn.getresponse()
        raw = response.read()
        status = int(response.status)
    except PairingClientError:
        raise
    except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
        raise PairingClientError(
            f"Cannot reach host at {base_url}: {exc}"
        ) from exc
    if status != 200:
        message, code = _extract_detail_bytes(raw)
        if message:
            text = f"Host returned HTTP {status}: {message}"
        else:
            text = f"Host returned HTTP {status}"
        raise PairingClientError(text, status=status, code=code)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise PairingClientError(
            f"Host returned invalid JSON: {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise PairingClientError("Host returned an unexpected response.")
    return parsed


def _pinned_json_request(
    base_url: str,
    cert_pem: str,
    method: str,
    path: str,
    payload: Optional[dict] = None,
    headers: Optional[dict[str, str]] = None,
    *,
    timeout: float = PAIR_REQUEST_TIMEOUT_SECONDS,
) -> dict:
    try:
        context = build_pinned_ssl_context(cert_pem)
    except HostPinError as exc:
        raise PairingClientError(str(exc), code="pair_invalid_pin") from exc
    host, port, prefix = _split_https_target(base_url)
    conn = http.client.HTTPSConnection(
        host, port, timeout=timeout, context=context
    )
    try:
        conn.connect()
    except ssl.SSLError as exc:
        conn.close()
        raise PairingClientError(
            CHANGED_PIN_MESSAGE, code="pair_cert_mismatch"
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        conn.close()
        raise PairingClientError(
            f"Cannot reach host at {base_url}: {exc}"
        ) from exc
    try:
        return _send_json_on_connection(
            conn,
            method,
            f"{prefix}{path}",
            payload,
            headers,
            base_url=base_url,
        )
    finally:
        conn.close()


def _open_bootstrap_connection(
    base_url: str, timeout: float
) -> tuple[
    http.client.HTTPSConnection,
    str,
    int,
    str,
    str,
    bytes,
    str,
]:
    """Open a TLS connection accepting the host's self-signed cert once.

    No credentials are sent on this bootstrap connection.  The exact peer
    certificate DER from the TLS handshake is captured and converted to PEM;
    its SPKI hash becomes the observed ``host_id``.
    """
    host, port, _prefix = _split_https_target(base_url)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        context.minimum_version = ssl.TLSVersion.TLSv1_2
    except Exception:
        pass
    conn = http.client.HTTPSConnection(
        host, port, timeout=timeout, context=context
    )
    try:
        conn.connect()
    except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
        conn.close()
        raise PairingClientError(
            f"Cannot reach host at {base_url}: {exc}"
        ) from exc
    try:
        der = (
            conn.sock.getpeercert(binary_form=True)
            if conn.sock is not None
            else None
        )
    except Exception as exc:
        conn.close()
        raise PairingClientError(
            f"Could not read host certificate from {base_url}: {exc}"
        ) from exc
    if not der:
        conn.close()
        raise PairingClientError(
            f"Host at {base_url} did not present a TLS certificate."
        )
    try:
        cert_pem = cert_pem_from_der(der)
        spki_der = spki_der_from_cert_der(der)
        host_id = compute_host_id_from_cert_der(der)
    except HostPinError as exc:
        conn.close()
        raise PairingClientError(
            f"Host certificate is invalid: {exc}"
        ) from exc
    return conn, host, port, cert_pem, host_id, spki_der, host_id


def _fetch_pair_me(
    base_url: str,
    cert_pem: str,
    token: str,
    *,
    expected_host_id: str,
    expected_device_id: Optional[str] = None,
    timeout: float = PAIR_REQUEST_TIMEOUT_SECONDS,
) -> dict:
    """Call ``GET /pair/me`` over pinned TLS and validate the response."""
    me = _pinned_json_request(
        base_url,
        cert_pem,
        "GET",
        "/pair/me",
        None,
        {"Authorization": f"Bearer {token}"},
        timeout=timeout,
    )
    me_device_id = str(me.get("device_id") or "").strip()
    if expected_device_id and me_device_id and me_device_id != expected_device_id:
        raise PairingClientError(
            "Host /pair/me returned a different device id; re-pair.",
            code="pair_invalid_response",
        )
    if not me_device_id and expected_device_id:
        raise PairingClientError(
            "Host /pair/me response did not include a device id.",
            code="pair_invalid_response",
        )
    me_host_id = str(me.get("host_id") or "").strip().lower()
    if not me_host_id or not hmac.compare_digest(
        me_host_id, str(expected_host_id).strip().lower()
    ):
        raise PairingClientError(
            "Host identity mismatch in /pair/me; Forget host and re-pair.",
            code="pair_host_id_mismatch",
        )
    spki = str(me.get("spki_sha256") or "").strip().lower()
    if spki and not hmac.compare_digest(
        spki, str(expected_host_id).strip().lower()
    ):
        raise PairingClientError(
            "Host identity mismatch in /pair/me; Forget host and re-pair.",
            code="pair_host_id_mismatch",
        )
    return me


# ---------------------------------------------------------------------------
# URL builders (https only)
# ---------------------------------------------------------------------------


def _build_pair_url(host: str, port: int, path: str) -> str:
    try:
        base = normalize_https_base_url(host, port)
    except HostPinError as exc:
        raise ValueError(str(exc)) from exc
    return f"{base}{path}"


def _build_pair_complete_url(host: str, port: int) -> str:
    """Return a normalized ``https://host[:port]/pair/complete`` URL.

    Accepts bare hostnames, ``host:port`` strings, or full URLs.  Missing
    scheme defaults to ``https://``; explicit non-https schemes are rejected.
    If the caller supplies only scheme+host, the configured ``port`` is
    appended.  The result has no trailing slash.
    """
    return _build_pair_url(host, port, "/pair/complete")


# ---------------------------------------------------------------------------
# Client method 3 flow
# ---------------------------------------------------------------------------


def begin_remote_pairing(
    host: str,
    port: int,
    device_name: str,
    timeout: float = PAIR_REQUEST_TIMEOUT_SECONDS,
    platform: str = "windows",
    role: str = "guest",
) -> RemotePairingCandidate:
    """Start the matching-code pairing flow with a host over HTTPS.

    1. Connect (accepting the self-signed host cert only for this bootstrap,
       sending no credentials) and capture the peer certificate DER.
    2. Send ``POST /pair/begin`` with a fresh P-256 ephemeral key + 16-byte
       nonce over the same TLS connection, plus the requested ``role``
       (``guest`` or ``owner``; anything else is sent as ``guest``).
    3. Validate the response (including ``host_id`` == observed cert SPKI
       hash) and compute the matching code locally from the observed cert.
       The response ``role`` is authoritative (host-origin sessions keep the
       host-created role regardless of the requested one) and is what SAS is
       derived from.
    """
    try:
        base_url = normalize_https_base_url(host, port)
    except HostPinError as exc:
        raise PairingClientError(str(exc), code="https_required") from exc

    clean_name = (str(device_name or "").strip() or "LAN device")[:64]
    platform_value = str(platform or "windows").strip().lower()
    if platform_value not in VALID_PLATFORMS:
        platform_value = "unknown"
    role_value = (
        role
        if isinstance(role, str) and role in ("guest", "owner")
        else "guest"
    )

    private_key = ec.generate_private_key(ec.SECP256R1())
    phone_eph_pub_der = private_key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    phone_nonce_b64 = b64url_encode(secrets.token_bytes(PHONE_NONCE_BYTES))
    phone_eph_pub_b64 = b64url_encode(phone_eph_pub_der)

    (
        conn,
        _host_only,
        parsed_port,
        cert_pem,
        observed_host_id,
        spki_der,
        _host_id_again,
    ) = _open_bootstrap_connection(base_url, timeout)
    try:
        _host, _port, prefix = _split_https_target(base_url)
        payload = {
            "device_name": clean_name,
            "platform": platform_value,
            "phone_nonce": phone_nonce_b64,
            "phone_eph_pub": phone_eph_pub_b64,
            "role": role_value,
        }
        response = _send_json_on_connection(
            conn,
            "POST",
            f"{prefix}/pair/begin",
            payload,
            None,
            base_url=base_url,
        )
    finally:
        conn.close()

    session_id = str(response.get("session_id") or "").strip()
    claim_token = str(response.get("claim_token") or "").strip()
    role = str(response.get("role") or "").strip()
    host_nonce = str(response.get("host_nonce") or "").strip()
    host_eph_pub = str(response.get("host_eph_pub") or "").strip()
    response_host_id = str(response.get("host_id") or "").strip().lower()
    if not session_id or not claim_token or not host_nonce or not host_eph_pub:
        raise PairingClientError(
            "Host /pair/begin response is incomplete.", code="pair_invalid_response"
        )
    if role not in ("guest", "owner"):
        raise PairingClientError(
            "Host /pair/begin response had an invalid role.",
            code="pair_invalid_response",
        )
    if not response_host_id or not hmac.compare_digest(
        response_host_id, observed_host_id
    ):
        raise PairingClientError(
            "Host identity mismatch: /pair/begin host_id does not match the "
            "certificate presented on the TLS connection. Re-pair.",
            code="pair_host_id_mismatch",
        )

    code = compute_sas_code(
        session_id=session_id,
        role=role,
        phone_nonce_b64=phone_nonce_b64,
        host_nonce_b64=host_nonce,
        phone_eph_pub_b64=phone_eph_pub_b64,
        host_eph_pub_b64=host_eph_pub,
        host_spki_der=spki_der,
    )
    return RemotePairingCandidate(
        host=str(host),
        port=parsed_port,
        base_url=base_url,
        cert_pem=cert_pem,
        host_id=observed_host_id,
        session_id=session_id,
        claim_token=claim_token,
        role=role,
        code=code,
        device_name=clean_name,
        platform=platform_value,
    )


def complete_remote_pairing(
    candidate: RemotePairingCandidate,
    timeout: float = COMPLETE_POLL_TIMEOUT_SECONDS,
    *,
    cancel_event: Optional[Any] = None,
    poll_interval: Optional[float] = None,
) -> Dict[str, Any]:
    """Poll ``POST /pair/complete`` until approved, then call ``GET /pair/me``.

    Returns the approved response merged with ``cert_pem``, ``host_id``,
    ``scopes`` and ``remote_output_allowed`` from ``/pair/me``.  The token
    is never returned if ``/pair/me`` fails.
    """
    if not candidate or not getattr(candidate, "base_url", ""):
        raise PairingClientError("Invalid pairing candidate.")
    try:
        expected_host_id = compute_host_id_from_cert_pem(candidate.cert_pem)
    except HostPinError as exc:
        raise PairingClientError(str(exc), code="pair_invalid_pin") from exc
    if not hmac.compare_digest(
        expected_host_id, str(candidate.host_id or "").strip().lower()
    ):
        raise PairingClientError(
            "Host identity changed (certificate pin mismatch); "
            "Forget host and re-pair.",
            code="pair_host_id_mismatch",
        )
    # Validate the pin/context up front so a bad pin fails before any poll.
    try:
        build_pinned_ssl_context(candidate.cert_pem)
    except HostPinError as exc:
        raise PairingClientError(str(exc), code="pair_invalid_pin") from exc

    deadline = time.monotonic() + max(0.0, float(timeout))
    interval = (
        POLL_INTERVAL_SECONDS
        if poll_interval is None
        else max(0.0, float(poll_interval))
    )
    response: Optional[dict] = None
    first = True
    while True:
        if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
            raise PairingClientError(
                "Pairing cancelled.", code="pair_cancelled"
            )
        remaining = deadline - time.monotonic()
        if not first and remaining <= 0:
            raise PairingClientError(
                "Timed out waiting for host approval.",
                code="pair_timeout",
            )
        request_timeout = (
            max(1.0, min(PAIR_REQUEST_TIMEOUT_SECONDS, remaining))
            if remaining > 0
            else 1.0
        )
        response = _pinned_json_request(
            candidate.base_url,
            candidate.cert_pem,
            "POST",
            "/pair/complete",
            {
                "session_id": candidate.session_id,
                "claim_token": candidate.claim_token,
            },
            timeout=request_timeout,
        )
        first = False
        status = str(response.get("status") or "").strip().lower()
        if status == "approved":
            break
        if status != "pending":
            raise PairingClientError(
                "Host returned an unexpected pairing status.",
                code="pair_invalid_response",
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PairingClientError(
                "Timed out waiting for host approval.",
                code="pair_timeout",
            )
        sleep_for = min(interval, remaining)
        if sleep_for > 0:
            time.sleep(sleep_for)

    assert response is not None
    device_id = str(response.get("device_id") or "").strip()
    token = str(response.get("token") or "").strip()
    if not device_id or not token:
        raise PairingClientError(
            "Host approval response did not include a device id/token.",
            code="pair_invalid_response",
        )
    response_host_id = str(response.get("host_id") or "").strip().lower()
    if response_host_id and not hmac.compare_digest(
        response_host_id, expected_host_id
    ):
        raise PairingClientError(
            "Host identity mismatch in pairing approval; Forget host and re-pair.",
            code="pair_host_id_mismatch",
        )

    me = _fetch_pair_me(
        candidate.base_url,
        candidate.cert_pem,
        token,
        expected_host_id=expected_host_id,
        expected_device_id=device_id,
        timeout=max(1.0, min(PAIR_REQUEST_TIMEOUT_SECONDS, deadline - time.monotonic() if deadline > time.monotonic() else PAIR_REQUEST_TIMEOUT_SECONDS)),
    )

    result = dict(response)
    result.update(
        {
            "device_id": device_id,
            "token": token,
            "name": response.get("name") or me.get("name") or candidate.device_name,
            "role": response.get("role") or me.get("role") or candidate.role,
            "host_id": expected_host_id,
            "cert_pem": candidate.cert_pem,
            "scopes": list(me.get("scopes") or []),
            "remote_output_allowed": bool(
                me.get("remote_output_allowed", False)
            ),
        }
    )
    return result


# ---------------------------------------------------------------------------
# Legacy hidden PIN fallback (HTTPS only)
# ---------------------------------------------------------------------------


def complete_pairing_remote(
    host: str,
    port: int,
    pin: str,
    device_name: str,
    session_id: Optional[str] = None,
    timeout: float = PAIR_REQUEST_TIMEOUT_SECONDS,
    cert_pem: Optional[str] = None,
) -> Dict[str, Any]:
    """POST a PIN to ``/pair/complete`` over HTTPS, then confirm via ``/pair/me``.

    Hidden legacy/headless fallback.  With ``cert_pem`` (the pinned host
    certificate) the request and ``/pair/me`` use pinned TLS.  Without it the
    bootstrap request observes the self-signed cert and ``/pair/me`` then
    runs over a pinned connection to that exact cert.  The token is only
    returned after ``/pair/me`` succeeds.
    """
    try:
        base_url = normalize_https_base_url(host, port)
    except HostPinError as exc:
        raise PairingClientError(str(exc), code="https_required") from exc

    payload: Dict[str, Any] = {
        "pin": (pin or "").strip(),
        "device_name": ((device_name or "").strip() or "LAN device")[:64],
    }
    if session_id:
        payload["session_id"] = session_id.strip()

    if cert_pem:
        observed_cert_pem = str(cert_pem).strip()
        try:
            observed_host_id = compute_host_id_from_cert_pem(observed_cert_pem)
        except HostPinError as exc:
            raise PairingClientError(str(exc), code="pair_invalid_pin") from exc
        parsed = _pinned_json_request(
            base_url,
            observed_cert_pem,
            "POST",
            "/pair/complete",
            payload,
            timeout=timeout,
        )
    else:
        (
            conn,
            _host_only,
            _parsed_port,
            observed_cert_pem,
            observed_host_id,
            _spki_der,
            _observed_again,
        ) = _open_bootstrap_connection(base_url, timeout)
        try:
            _host, _port, prefix = _split_https_target(base_url)
            parsed = _send_json_on_connection(
                conn,
                "POST",
                f"{prefix}/pair/complete",
                payload,
                None,
                base_url=base_url,
            )
        finally:
            conn.close()

    token = parsed.get("token")
    if not isinstance(token, str) or not token.strip():
        raise PairingClientError(
            "Host response did not include a token."
        )
    token = token.strip()
    response_host_id = str(parsed.get("host_id") or "").strip().lower()
    if response_host_id and not hmac.compare_digest(
        response_host_id, observed_host_id
    ):
        raise PairingClientError(
            "Host identity mismatch: /pair/complete host_id does not match "
            "the host certificate. Re-pair.",
            code="pair_host_id_mismatch",
        )

    response_device_id = str(parsed.get("device_id") or "").strip()
    me = _fetch_pair_me(
        base_url,
        observed_cert_pem,
        token,
        expected_host_id=observed_host_id,
        expected_device_id=response_device_id or None,
        timeout=timeout,
    )
    device_id = response_device_id or str(me.get("device_id") or "").strip()
    if not device_id:
        raise PairingClientError(
            "Host /pair/me response did not include a device id.",
            code="pair_invalid_response",
        )
    result = dict(parsed)
    result.update(
        {
            "device_id": device_id,
            "token": token,
            "name": parsed.get("name")
            or me.get("name")
            or payload["device_name"],
            "role": parsed.get("role") or me.get("role") or "guest",
            "host_id": observed_host_id,
            "cert_pem": observed_cert_pem,
            "scopes": list(me.get("scopes") or []),
            "remote_output_allowed": bool(
                me.get("remote_output_allowed", False)
            ),
        }
    )
    return result


def _extract_http_detail(exc: urllib.error.HTTPError) -> str:
    """Best-effort extraction of the server's ``detail`` message.

    Kept for backwards compatibility; the HTTPS client above parses the
    JSON body directly.  Never raises.
    """
    try:
        body = exc.read()
    except Exception:
        return ""
    message, _code = _extract_detail_bytes(body)
    return message


__all__ = [
    "CANCELABLE_SESSION_STATES",
    "COMPLETE_POLL_TIMEOUT_SECONDS",
    "POLL_INTERVAL_SECONDS",
    "POPUP_REQUEST_STATES",
    "HostEndpointRow",
    "PairingClientError",
    "RemotePairingCandidate",
    "SessionView",
    "begin_remote_pairing",
    "build_host_endpoint_urls",
    "can_cancel_session",
    "cancel_session_local",
    "complete_pairing_remote",
    "complete_remote_pairing",
    "current_session_local",
    "decide_session_local",
    "enumerate_host_endpoint_rows",
    "list_live_sessions_local",
    "pairing_mode_status_local",
    "role_label",
    "session_status_local",
    "session_view",
    "set_pairing_mode_allow_owner_local",
    "set_pairing_mode_local",
    "should_auto_renew_session",
    "should_show_request_popup",
    "start_pairing_local",
    "_build_pair_complete_url",
]
