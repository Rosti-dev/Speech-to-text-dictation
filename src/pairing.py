"""LAN device pairing manager for the hosted API (pairing v3).

Security model
--------------
The host exposes two pairing paths over the public HTTPS surface:

1. **Method 3 matching code (primary)**: ``POST /pair/begin`` binds one
   requester's P-256 ephemeral public key and nonce to the active session.
   There are two origins: a host-origin session started by the host
   (``POST /pair/start``, state ``created``) which a phone claims, or a
   phone-origin request created by ``POST /pair/begin`` while the host has
   time-limited **pairing mode** enabled (up to 4 pending requests). While
   pairing mode is off or expired, valid ``/pair/begin`` calls without a
   host session get a structured 409 ``pair_mode_off`` and create nothing.
   Role requests are ``guest`` (default) or ``owner``; an ``owner`` request
   is refused with 403 ``pair_role_not_allowed`` unless pairing mode allows
   owner requests, and for host-origin sessions the host-created role always
   wins over the requested role. Both sides derive the same 12-character
   ``XXXX-XXXX-XXXX`` code from the session id, role, nonces, ephemeral keys
   and the host certificate SPKI. The phone user taps "Codes match" and polls
   ``POST /pair/complete`` with the claim token; the host operator clicks
   Allow in the host dialog. A bearer token is minted only after both.
2. **Legacy PIN fallback (hidden/headless)**: only accepted while the shared
   host-origin session is still in state ``created`` (never claimed). A
   claimed session (including every phone-origin request) can never be
   completed with the PIN.

3. **Bearer token (long-lived credential)**: high-entropy URL-safe random
   string returned once at successful pairing; only its SHA-256 hash is
   persisted. Devices start unconfirmed (``confirmed_at is None``) until the
   first authenticated ``GET /pair/me``; unconfirmed devices older than
   15 minutes are automatically revoked on the next bearer lookup.

Roles are ``guest`` (default, transcribe only) and ``owner`` (transcribe +
remote host output allowed by default). ``allow_remote_host_output`` defaults
to ``role == "owner"`` for newly created devices.

Only token hashes are persisted. The on-disk store lives at the project root
in a gitignored JSON file (``PROJECT_ROOT/.paired_api_clients.json``). Store
version 3 is current; legacy v1/v2 files load zero devices and are not
rewritten on read (users must re-pair). Atomic writes (temp file +
``os.replace``) protect against torn writes on crash.

Session ids, claim tokens and SAS codes are never logged.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

logger = logging.getLogger(__name__)


def _log_safe(value: object, limit: int = 64) -> str:
    """Return ``value`` safe for one log line (no control chars/newlines)."""
    text = "" if value is None else str(value)
    cleaned = "".join(
        ch if (ch == " " or ch.isprintable()) else " " for ch in text
    )
    try:
        max_len = max(0, int(limit))
    except (TypeError, ValueError):
        max_len = 64
    return cleaned[:max_len]

DEFAULT_PIN_TTL_SECONDS: int = 120
DEFAULT_PIN_MAX_ATTEMPTS: int = 5
DEFAULT_TOKEN_BYTES: int = 32
DEFAULT_UNCONFIRMED_DEVICE_TTL_SECONDS: float = 900.0  # 15 minutes
DEFAULT_SESSION_RETENTION_SECONDS: float = 300.0  # 5 minutes
PHONE_NONCE_BYTES: int = 16
CLAIM_TOKEN_BYTES: int = 32
MAX_EPHEMERAL_SPKI_BYTES: int = 1024
# Phone-initiated pairing mode: how many pending phone-origin requests may
# exist at once, and the longest supported time limit for the mode itself.
MAX_PENDING_PAIRING_REQUESTS: int = 4
PAIRING_MODE_MAX_TTL_SECONDS: int = 7200

# Bumped when the on-disk schema changes in a breaking way. v1 is the original
# {version, devices:[...]} layout; v2 added per-device remote output; v3 adds
# roles, platform, confirmed_at and refuses legacy stores wholesale.
PAIRING_STORE_VERSION: int = 3

VALID_ROLES = frozenset({"guest", "owner"})
VALID_PLATFORMS = frozenset(
    {"android", "ios", "windows", "macos", "linux", "unknown"}
)

LIVE_SESSION_STATES = frozenset(
    {"created", "claimed", "phone_confirmed", "approved"}
)
TERMINAL_SESSION_STATES = frozenset(
    {"consumed", "denied", "expired", "cancelled"}
)

SAS_PREFIX = "voxnote-pair-v1\n"
SAS_CODE_LENGTH = 12
SAS_CODE_GROUP = 4

_B64URL_RE = re.compile(r"[A-Za-z0-9_-]+")


class PairingError(Exception):
    """Legacy user-facing pairing error. Maps to HTTP 400 (string detail)."""


class PairingProtocolError(Exception):
    """Structured pairing v3 protocol error (code/message/status)."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.status = int(status)


def _hash_secret(value: str) -> str:
    """Return a stable SHA-256 hex digest of ``value``."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _generate_pin() -> str:
    """Return a fresh 12-character uppercase hex PIN."""
    return secrets.token_hex(6).upper()


def _generate_token() -> str:
    """Return a high-entropy URL-safe token (~43 chars from 32 random bytes)."""
    return secrets.token_urlsafe(DEFAULT_TOKEN_BYTES)


def b64url_encode(data: bytes) -> str:
    """Canonical base64url WITHOUT padding (``-`` ``_``, no ``=``)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode_canonical(
    value: object,
    *,
    expected_len: Optional[int] = None,
    field: str = "value",
) -> bytes:
    """Decode canonical unpadded base64url (strict alphabet + round-trip).

    Raises :class:`PairingProtocolError` (400 ``pair_invalid_claim``) for
    padded, non-canonical, wrong-alphabet or wrong-length input.
    """
    if (
        not isinstance(value, str)
        or not value
        or "=" in value
        or _B64URL_RE.fullmatch(value) is None
    ):
        raise PairingProtocolError(
            "pair_invalid_claim", f"Invalid {field}", 400
        )
    if len(value) % 4 == 1:
        raise PairingProtocolError(
            "pair_invalid_claim", f"Invalid {field}", 400
        )
    padded = value + "=" * (-len(value) % 4)
    try:
        raw = base64.b64decode(
            padded.encode("ascii"), altchars=b"-_", validate=True
        )
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise PairingProtocolError(
            "pair_invalid_claim", f"Invalid {field}", 400
        ) from exc
    if b64url_encode(raw) != value:
        raise PairingProtocolError(
            "pair_invalid_claim", f"Non-canonical {field}", 400
        )
    if expected_len is not None and len(raw) != expected_len:
        raise PairingProtocolError(
            "pair_invalid_claim",
            f"Invalid {field} length (expected {expected_len} bytes)",
            400,
        )
    return raw


def compute_sas_code(
    session_id: str,
    role: str,
    phone_nonce_b64: str,
    host_nonce_b64: str,
    phone_eph_pub_b64: str,
    host_eph_pub_b64: str,
    host_spki_der: bytes,
) -> str:
    """Compute the pairing v3 SAS matching code (exact contract formula).

    Inputs are the exact wire base64url strings for the nonces and ephemeral
    SPKI values; ``host_spki_der`` is the certificate's DER SubjectPublicKeyInfo.
    """
    material = (
        SAS_PREFIX
        + session_id
        + "\n"
        + role
        + "\n"
        + phone_nonce_b64
        + "\n"
        + host_nonce_b64
        + "\n"
        + phone_eph_pub_b64
        + "\n"
        + host_eph_pub_b64
        + "\n"
        + b64url_encode(host_spki_der)
    )
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    code_chars = (
        base64.b32encode(digest[:8]).decode("ascii").rstrip("=")[
            :SAS_CODE_LENGTH
        ]
    )
    g = SAS_CODE_GROUP
    return f"{code_chars[0:g]}-{code_chars[g:2 * g]}-{code_chars[2 * g:3 * g]}"


@dataclass
class PairingSession:
    """In-memory record of a pairing session (PIN and/or SAS claim)."""

    session_id: str
    pin_hash: str
    created_at: float
    expires_at: float
    max_attempts: int
    origin: str = "host"
    name_hint: str = ""
    attempts: int = 0
    consumed: bool = False
    role: str = "guest"
    state: str = "created"
    finished_at: Optional[float] = None
    # Claim bindings (populated by begin_pairing).
    device_name: str = ""
    platform: str = ""
    source_ip: str = ""
    phone_nonce: Optional[str] = None
    phone_eph_pub: Optional[str] = None
    phone_eph_spki: Optional[bytes] = None
    host_eph_private: Any = field(default=None, repr=False)
    host_nonce: Optional[bytes] = field(default=None, repr=False)
    host_nonce_b64: Optional[str] = None
    host_eph_pub_b64: Optional[str] = None
    claim_token_hash: Optional[str] = None
    phone_confirmed: bool = False
    decision: Optional[bool] = None
    issued: Optional[dict] = field(default=None, repr=False)
    sas_code: Optional[str] = field(default=None, repr=False)

    def is_expired(self, now: Optional[float] = None) -> bool:
        if now is None:
            now = time.time()
        return now >= self.expires_at

    def attempts_exhausted(self) -> bool:
        return self.attempts >= self.max_attempts


@dataclass
class PairedDevice:
    """Persistent record of a paired LAN client (store version 3)."""

    device_id: str
    name: str
    token_hash: str
    paired_at: float
    last_used: Optional[float] = None
    revoked: bool = False
    revoked_at: Optional[float] = None
    allow_remote_host_output: bool = False
    role: str = "guest"
    platform: str = ""
    confirmed_at: Optional[float] = None

    def to_dict(self) -> dict:
        return {
            "device_id": self.device_id,
            "name": self.name,
            "platform": self.platform,
            "role": self.role,
            "token_hash": self.token_hash,
            "paired_at": self.paired_at,
            "last_used": self.last_used,
            "confirmed_at": self.confirmed_at,
            "revoked": self.revoked,
            "revoked_at": self.revoked_at,
            "allow_remote_host_output": self.allow_remote_host_output,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "PairedDevice":
        return cls(
            device_id=str(raw["device_id"]),
            name=str(raw.get("name", "")),
            token_hash=str(raw["token_hash"]),
            paired_at=float(raw.get("paired_at", 0.0)),
            last_used=(
                float(raw["last_used"]) if raw.get("last_used") is not None else None
            ),
            revoked=bool(raw.get("revoked", False)),
            revoked_at=(
                float(raw["revoked_at"]) if raw.get("revoked_at") is not None else None
            ),
            allow_remote_host_output=bool(
                raw.get("allow_remote_host_output", False)
            ),
            role=str(raw.get("role", "guest") or "guest"),
            platform=str(raw.get("platform", "") or ""),
            confirmed_at=(
                float(raw["confirmed_at"])
                if raw.get("confirmed_at") is not None
                else None
            ),
        )


class PairingManager:
    """Manages pairing sessions (SRP-style SAS + legacy PIN) and devices.

    Thread-safe: in-memory session map and the on-disk device store are
    guarded by a single re-entrant lock.
    """

    def __init__(
        self,
        storage_path: Path,
        pin_ttl_seconds: int = DEFAULT_PIN_TTL_SECONDS,
        pin_max_attempts: int = DEFAULT_PIN_MAX_ATTEMPTS,
        host_identity: Any = None,
        time_fn: Optional[Callable[[], float]] = None,
        unconfirmed_ttl_seconds: float = DEFAULT_UNCONFIRMED_DEVICE_TTL_SECONDS,
        session_retention_seconds: float = DEFAULT_SESSION_RETENTION_SECONDS,
    ) -> None:
        self._storage_path = Path(storage_path)
        self._pin_ttl_seconds = int(pin_ttl_seconds)
        self._pin_max_attempts = int(pin_max_attempts)
        self._injected_identity = host_identity
        self._time_fn: Callable[[], float] = time_fn or time.time
        self._unconfirmed_ttl_seconds = float(unconfirmed_ttl_seconds)
        self._session_retention_seconds = float(session_retention_seconds)
        self._lock = threading.RLock()
        self._sessions: dict[str, PairingSession] = {}
        self._devices: dict[str, PairedDevice] = {}
        self._loaded_version = PAIRING_STORE_VERSION
        # Phone-initiated pairing mode is purely in-memory and OFF at startup.
        self._pairing_mode_enabled: bool = False
        self._pairing_mode_expires_at: Optional[float] = None
        self._pairing_mode_ttl: Optional[int] = None
        self._pairing_mode_allow_owner: bool = False
        self._load()

    # ---------------- clock / identity helpers ----------------

    def _now(self) -> float:
        return float(self._time_fn())

    def _identity(self) -> Any:
        if self._injected_identity is not None:
            return self._injected_identity
        from src.host_identity import get_identity

        return get_identity()

    def _host_id_value(self) -> str:
        return str(self._identity().host_id)

    def _host_spki_der(self) -> bytes:
        spki = self._identity().spki_der
        if isinstance(spki, str):
            return base64.b64decode(spki)
        return bytes(spki)

    # ---------------- persistence ----------------

    def _read_store(self) -> Optional[tuple[dict[str, PairedDevice], int]]:
        """Parse the on-disk store. Returns None when missing/unreadable."""
        if not self._storage_path.exists():
            return None
        try:
            raw = json.loads(self._storage_path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception(
                "Failed to read paired-client store at %s; ignoring",
                self._storage_path,
            )
            return None
        if not isinstance(raw, dict):
            return {}, PAIRING_STORE_VERSION
        try:
            version = int(raw.get("version", 1))
        except (TypeError, ValueError):
            version = 1
        if version != PAIRING_STORE_VERSION:
            # Legacy v1/v2 stores are refused wholesale and never rewritten
            # on read. Unknown future versions also fail closed.
            logger.info(
                "Refusing to load pairing store version %s (current %s); "
                "devices must re-pair",
                version,
                PAIRING_STORE_VERSION,
            )
            return {}, version
        devices = raw.get("devices", [])
        if not isinstance(devices, list):
            devices = []
        parsed: dict[str, PairedDevice] = {}
        for entry in devices:
            try:
                device = PairedDevice.from_dict(entry)
            except Exception:
                logger.exception("Skipping invalid paired-device entry")
                continue
            parsed[device.device_id] = device
        return parsed, version

    def _load(self) -> None:
        result = self._read_store()
        if result is None:
            return
        self._devices, _version = result
        self._loaded_version = PAIRING_STORE_VERSION
        if self._devices:
            logger.info(
                "Loaded %d paired device(s) from %s",
                len(self._devices),
                self._storage_path,
            )

    def reload_devices(self) -> None:
        """Merge the on-disk device store into memory.

        Lets the host UI and admin API pick up devices paired or approved
        by another process without a restart. In-memory pairing sessions
        are untouched, and devices already known in memory stay present
        so an unsaved local pairing is never dropped by a refresh.
        """
        with self._lock:
            result = self._read_store()
            if result is None:
                return
            parsed, _version = result
            self._devices.update(parsed)
            self._loaded_version = PAIRING_STORE_VERSION
            logger.debug(
                "Reloaded %d paired device(s) from %s",
                len(parsed),
                self._storage_path,
            )

    def _save_locked(self) -> None:
        """Persist the device store atomically. Caller must hold the lock."""
        payload = {
            "version": PAIRING_STORE_VERSION,
            "devices": [d.to_dict() for d in self._devices.values()],
        }
        tmp_path = self._storage_path.with_suffix(
            self._storage_path.suffix + ".tmp"
        )
        try:
            self._storage_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8"
            )
            try:
                os.chmod(tmp_path, 0o600)
            except Exception:
                pass
            os.replace(tmp_path, self._storage_path)
        except Exception:
            logger.exception("Failed to persist paired-client store")
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except Exception:
                pass

    # ---------------- session lifecycle ----------------

    def _purge_expired_sessions_locked(self, now: Optional[float] = None) -> None:
        """Mark live sessions expired and purge terminal ones past retention."""
        if now is None:
            now = self._now()
        for sid in list(self._sessions):
            session = self._sessions[sid]
            if session.state in LIVE_SESSION_STATES and now >= session.expires_at:
                session.state = "expired"
                session.finished_at = session.expires_at
            if session.state in TERMINAL_SESSION_STATES:
                ref = (
                    session.finished_at
                    if session.finished_at is not None
                    else session.expires_at
                )
                if now > ref + self._session_retention_seconds:
                    self._sessions.pop(sid, None)

    def _cancel_phone_sessions_locked(self, now: float) -> int:
        """Cancel phone-origin sessions still awaiting a decision.

        Only ``claimed``/``phone_confirmed`` phone requests (and any
        ``created`` phone session, defensively) that have not already expired
        are cancelled; host-origin sessions and approved requests survive.
        Caller must hold the lock.
        """
        cancelled = 0
        for session in self._sessions.values():
            if session.origin != "phone":
                continue
            if session.state in ("created", "claimed", "phone_confirmed"):
                if now < session.expires_at:
                    session.state = "cancelled"
                    session.finished_at = now
                    cancelled += 1
        return cancelled

    def _expire_pairing_mode_locked(self, now: float) -> None:
        """Turn timed pairing mode off once its deadline has passed.

        Caller must hold the lock. Cancels pending phone-origin requests
        that are still live; sessions already marked ``expired`` by the
        session purge are left as ``expired``. Host-origin sessions are
        never touched.
        """
        if not self._pairing_mode_enabled:
            return
        if self._pairing_mode_expires_at is None:
            return
        if now < self._pairing_mode_expires_at:
            return
        self._pairing_mode_enabled = False
        self._pairing_mode_ttl = None
        self._pairing_mode_expires_at = None
        self._cancel_phone_sessions_locked(now)
        logger.info("Pairing mode expired; pending requests cancelled")

    def _advance_clock_locked(self, now: float) -> None:
        """Consistent clock ordering: session expiry first, then mode expiry.

        Caller must hold the lock. With equal deadlines the session purge
        wins (state ``expired``), so the poll returns 410 ``pair_expired``
        instead of 403 ``pair_cancelled``.
        """
        self._purge_expired_sessions_locked(now)
        self._expire_pairing_mode_locked(now)

    def _live_session_locked(self) -> Optional[PairingSession]:
        live = [
            s for s in self._sessions.values() if s.state in LIVE_SESSION_STATES
        ]
        if not live:
            return None
        return max(live, key=lambda s: s.created_at)

    def start_pairing(self, name_hint: str = "", role: str = "guest") -> dict:
        """Start a fresh pairing session (state ``created``).

        Cancels any previous live session. Returns
        ``{session_id, pin, expires_at, expires_in, max_attempts, role}``.
        The plaintext PIN is returned once for the hidden legacy fallback; the
        manager stores only its hash. Session ids/PINs are never logged.
        """
        if role is None:
            role = "guest"
        if role not in VALID_ROLES:
            raise PairingProtocolError(
                "pair_invalid_claim", "Invalid pairing role", 400
            )
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            for session in self._sessions.values():
                if session.state in LIVE_SESSION_STATES:
                    session.state = "cancelled"
                    session.finished_at = now
            pin = _generate_pin()
            session = PairingSession(
                session_id=uuid.uuid4().hex,
                pin_hash=_hash_secret(pin),
                created_at=now,
                expires_at=now + self._pin_ttl_seconds,
                max_attempts=self._pin_max_attempts,
                name_hint=name_hint,
                role=role,
                state="created",
                origin="host",
            )
            self._sessions[session.session_id] = session
            logger.info(
                "Pairing session started (role=%s, ttl=%ds, max_attempts=%d)",
                role,
                self._pin_ttl_seconds,
                self._pin_max_attempts,
            )
            return {
                "session_id": session.session_id,
                "pin": pin,
                "expires_at": session.expires_at,
                "expires_in": int(session.expires_at - now),
                "max_attempts": self._pin_max_attempts,
                "role": session.role,
            }

    # ---------------- phone-initiated pairing mode ----------------

    def enable_pairing_mode(
        self,
        ttl_seconds: Optional[int] = None,
        allow_owner: Optional[bool] = None,
    ) -> dict:
        """Turn phone-initiated pairing mode on (in-memory only).

        ``ttl_seconds`` is ``None`` (indefinite), ``0`` (also indefinite) or
        an int in ``1..PAIRING_MODE_MAX_TTL_SECONDS``. Re-enabling while
        already on resets the duration but never cancels pending requests.
        """
        if ttl_seconds is not None:
            if isinstance(ttl_seconds, bool) or not isinstance(
                ttl_seconds, int
            ):
                raise PairingProtocolError(
                    "pair_invalid_claim",
                    "ttl_seconds must be 1..7200 or null",
                    400,
                )
            if ttl_seconds == 0:
                ttl_seconds = None
            elif not (1 <= ttl_seconds <= PAIRING_MODE_MAX_TTL_SECONDS):
                raise PairingProtocolError(
                    "pair_invalid_claim",
                    "ttl_seconds must be 1..7200 or null",
                    400,
                )
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            self._pairing_mode_enabled = True
            if ttl_seconds is None:
                self._pairing_mode_ttl = None
                self._pairing_mode_expires_at = None
            else:
                self._pairing_mode_ttl = int(ttl_seconds)
                self._pairing_mode_expires_at = now + int(ttl_seconds)
            if allow_owner is not None:
                self._pairing_mode_allow_owner = bool(allow_owner)
            if self._pairing_mode_ttl is None:
                logger.info(
                    "Pairing mode enabled (indefinite, allow_owner=%s)",
                    self._pairing_mode_allow_owner,
                )
            else:
                logger.info(
                    "Pairing mode enabled (ttl=%s, allow_owner=%s)",
                    self._pairing_mode_ttl,
                    self._pairing_mode_allow_owner,
                )
        return self.pairing_mode_status()

    def disable_pairing_mode(self) -> dict:
        """Turn pairing mode off and cancel pending phone-origin requests.

        Host-origin sessions and already-approved requests survive. The
        ``allow_owner`` flag persists in memory for the next enable.
        """
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            if self._pairing_mode_enabled:
                self._pairing_mode_enabled = False
                self._pairing_mode_ttl = None
                self._pairing_mode_expires_at = None
                self._cancel_phone_sessions_locked(now)
                logger.info("Pairing mode disabled")
        return self.pairing_mode_status()

    def set_pairing_mode_allow_owner(self, value: bool) -> dict:
        """Toggle whether phone-origin ``owner`` requests are allowed."""
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            self._pairing_mode_allow_owner = bool(value)
        return self.pairing_mode_status()

    def pairing_mode_status(self) -> dict:
        """Return the current pairing-mode status snapshot."""
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            enabled = bool(self._pairing_mode_enabled)
            expires_at = (
                self._pairing_mode_expires_at if enabled else None
            )
            if not enabled:
                expires_in: Optional[int] = 0
                indefinite = False
            elif expires_at is None:
                expires_in = None
                indefinite = True
            else:
                expires_in = max(0, int(expires_at - now))
                indefinite = False
            pending = sum(
                1
                for session in self._sessions.values()
                if session.state in ("created", "claimed", "phone_confirmed")
            )
            return {
                "enabled": enabled,
                "expires_at": expires_at,
                "expires_in": expires_in,
                "indefinite": indefinite,
                "pending_requests": pending,
                "allow_owner": bool(self._pairing_mode_allow_owner),
            }

    # ---------------- SAS claim flow (method 3) ----------------

    def _bind_claim_locked(
        self,
        session: PairingSession,
        *,
        name: str,
        platform: str,
        source_ip: str,
        phone_nonce_b64: str,
        phone_eph_pub_b64: str,
        raw_phone_eph: bytes,
    ) -> dict:
        """Bind ephemeral claim material to ``session`` (caller holds lock)."""
        identity = self._identity()
        host_spki_der = self._host_spki_der()
        host_eph_key = ec.generate_private_key(ec.SECP256R1())
        host_nonce = secrets.token_bytes(PHONE_NONCE_BYTES)
        host_nonce_b64 = b64url_encode(host_nonce)
        host_eph_pub_der = host_eph_key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        host_eph_pub_b64 = b64url_encode(host_eph_pub_der)
        claim_token = b64url_encode(secrets.token_bytes(CLAIM_TOKEN_BYTES))
        session.device_name = name
        session.platform = platform
        session.source_ip = source_ip
        # Store the exact wire strings verbatim (never re-encode).
        session.phone_nonce = phone_nonce_b64
        session.phone_eph_pub = phone_eph_pub_b64
        session.phone_eph_spki = raw_phone_eph
        session.host_eph_private = host_eph_key
        session.host_nonce = host_nonce
        session.host_nonce_b64 = host_nonce_b64
        session.host_eph_pub_b64 = host_eph_pub_b64
        session.claim_token_hash = _hash_secret(claim_token)
        session.phone_confirmed = False
        session.decision = None
        session.issued = None
        session.sas_code = compute_sas_code(
            session_id=session.session_id,
            role=session.role,
            phone_nonce_b64=session.phone_nonce,
            host_nonce_b64=session.host_nonce_b64,
            phone_eph_pub_b64=session.phone_eph_pub,
            host_eph_pub_b64=session.host_eph_pub_b64,
            host_spki_der=host_spki_der,
        )
        session.state = "claimed"
        return {
            "session_id": session.session_id,
            "claim_token": claim_token,
            "role": session.role,
            "host_id": str(identity.host_id),
            "host_nonce": session.host_nonce_b64,
            "host_eph_pub": session.host_eph_pub_b64,
        }

    def begin_pairing(
        self,
        device_name: object,
        platform: object,
        phone_nonce_b64: object,
        phone_eph_pub_b64: object,
        source_ip: str = "",
        role: object = None,
    ) -> dict:
        """Bind a phone's ephemeral claim.

        A host-origin ``created`` session is claimed first (requested role is
        ignored; the host-created role wins). Without a host-origin live
        session, a phone-origin request is created only while pairing mode is
        on; otherwise the call fails with 409 ``pair_mode_off`` and changes
        nothing.
        """
        if not isinstance(device_name, str):
            raise PairingProtocolError(
                "pair_invalid_claim", "device_name must be a string", 400
            )
        name = device_name.strip()
        if not name:
            raise PairingProtocolError(
                "pair_invalid_claim", "device_name must not be empty", 400
            )
        if len(name) > 64:
            raise PairingProtocolError(
                "pair_invalid_claim",
                "device_name must be at most 64 characters",
                400,
            )
        if not isinstance(platform, str) or platform not in VALID_PLATFORMS:
            raise PairingProtocolError(
                "pair_invalid_claim", "Unsupported platform", 400
            )
        b64url_decode_canonical(
            phone_nonce_b64,
            expected_len=PHONE_NONCE_BYTES,
            field="phone_nonce",
        )
        raw_phone_eph = b64url_decode_canonical(
            phone_eph_pub_b64, field="phone_eph_pub"
        )
        if len(raw_phone_eph) > MAX_EPHEMERAL_SPKI_BYTES:
            raise PairingProtocolError(
                "pair_invalid_claim", "phone_eph_pub is too large", 400
            )
        try:
            phone_pub = serialization.load_der_public_key(raw_phone_eph)
        except Exception as exc:
            raise PairingProtocolError(
                "pair_invalid_claim",
                "phone_eph_pub is not a valid DER SPKI public key",
                400,
            ) from exc
        if not isinstance(phone_pub, ec.EllipticCurvePublicKey) or not isinstance(
            phone_pub.curve, ec.SECP256R1
        ):
            raise PairingProtocolError(
                "pair_invalid_claim",
                "phone_eph_pub must be an EC P-256 public key",
                400,
            )
        if role is not None and (
            not isinstance(role, str) or role not in VALID_ROLES
        ):
            raise PairingProtocolError(
                "pair_invalid_claim", "Invalid pairing role", 400
            )

        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            host_live_sessions = [
                s
                for s in self._sessions.values()
                if s.origin == "host" and s.state in LIVE_SESSION_STATES
            ]
            if host_live_sessions:
                live = max(host_live_sessions, key=lambda s: s.created_at)
                if live.state != "created":
                    raise PairingProtocolError(
                        "pair_session_claimed",
                        "Pairing session already claimed",
                        409,
                    )
                # Host-origin: the host-created role always wins.
                result = self._bind_claim_locked(
                    live,
                    name=name,
                    platform=platform,
                    source_ip=str(source_ip or ""),
                    phone_nonce_b64=str(phone_nonce_b64),
                    phone_eph_pub_b64=str(phone_eph_pub_b64),
                    raw_phone_eph=raw_phone_eph,
                )
                logger.info(
                    "Pairing session claimed by device '%s' (%s, role=%s)",
                    _log_safe(name),
                    _log_safe(platform),
                    live.role,
                )
                return result

            if not self._pairing_mode_enabled:
                raise PairingProtocolError(
                    "pair_mode_off",
                    "Pairing mode is off on the host. Turn on Pairing mode "
                    "on the PC first.",
                    409,
                )

            requested = role if role is not None else "guest"
            if requested == "owner" and not self._pairing_mode_allow_owner:
                raise PairingProtocolError(
                    "pair_role_not_allowed",
                    "Owner (PC output) pairing is disabled on the host. Turn "
                    "on 'Allow Owner requests' on the PC or choose Guest.",
                    403,
                )

            source = str(source_ip or "")
            if source:
                for existing in self._sessions.values():
                    if (
                        existing.origin == "phone"
                        and existing.state == "claimed"
                        and existing.source_ip == source
                        and existing.device_name == name
                    ):
                        existing.state = "cancelled"
                        existing.finished_at = now
                        logger.info(
                            "Replacing stale pairing request from '%s' (%s)",
                            _log_safe(existing.device_name),
                            source,
                        )

            pending_count = sum(
                1
                for existing in self._sessions.values()
                if existing.origin == "phone"
                and existing.state
                in ("claimed", "phone_confirmed", "approved")
            )
            if pending_count >= MAX_PENDING_PAIRING_REQUESTS:
                raise PairingProtocolError(
                    "pair_busy",
                    "Too many pairing requests are pending. Try again "
                    "shortly.",
                    429,
                )

            pin = _generate_pin()
            session = PairingSession(
                session_id=uuid.uuid4().hex,
                pin_hash=_hash_secret(pin),
                created_at=now,
                expires_at=now + self._pin_ttl_seconds,
                max_attempts=self._pin_max_attempts,
                role=requested,
                state="claimed",
                origin="phone",
                device_name=name,
                platform=platform,
                source_ip=source,
            )
            self._sessions[session.session_id] = session
            result = self._bind_claim_locked(
                session,
                name=name,
                platform=platform,
                source_ip=source,
                phone_nonce_b64=str(phone_nonce_b64),
                phone_eph_pub_b64=str(phone_eph_pub_b64),
                raw_phone_eph=raw_phone_eph,
            )
            logger.info(
                "Pairing request from device '%s' (%s, role=%s, source=%s)",
                _log_safe(name),
                _log_safe(platform),
                requested,
                source,
            )
            return result

    def complete_pairing_sas(self, session_id: object, claim_token: object) -> dict:
        """Phone poll for the SAS flow (pending / approved / errors).

        Not gated on pairing mode: approved sessions survive mode off/expiry
        and can still be completed. Cancelled phone requests fail with 403
        ``pair_cancelled``; expired ones with 410 ``pair_expired``.
        """
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            session = (
                self._sessions.get(session_id)
                if isinstance(session_id, str)
                else None
            )
            if session is None:
                raise PairingProtocolError(
                    "pair_invalid_claim", "Invalid pairing claim", 403
                )
            if session.state == "created":
                raise PairingProtocolError(
                    "pair_not_claimed",
                    "Pairing session has not been claimed",
                    409,
                )
            provided = claim_token if isinstance(claim_token, str) else ""
            expected = session.claim_token_hash
            if (
                not provided
                or not expected
                or not hmac.compare_digest(_hash_secret(provided), expected)
            ):
                raise PairingProtocolError(
                    "pair_invalid_claim", "Invalid pairing claim", 403
                )
            if session.state == "cancelled":
                raise PairingProtocolError(
                    "pair_cancelled", "Pairing session was cancelled", 403
                )
            if session.state == "denied":
                raise PairingProtocolError(
                    "pair_denied",
                    "Pairing request was denied by the host",
                    403,
                )
            if session.state == "expired":
                raise PairingProtocolError(
                    "pair_expired", "Pairing session expired", 410
                )
            if session.state in LIVE_SESSION_STATES and now >= session.expires_at:
                session.state = "expired"
                session.finished_at = session.expires_at
                raise PairingProtocolError(
                    "pair_expired", "Pairing session expired", 410
                )
            if session.state == "consumed":
                if session.issued is not None:
                    return dict(session.issued)
                raise PairingProtocolError(
                    "pair_invalid_claim", "Invalid pairing claim", 403
                )
            if session.state == "claimed":
                # First valid poll = phone user tapped "Codes match".
                session.phone_confirmed = True
                session.state = "phone_confirmed"
            if session.state not in ("phone_confirmed", "approved"):
                raise PairingProtocolError(
                    "pair_invalid_claim", "Invalid pairing state", 403
                )
            if session.decision is False:
                raise PairingProtocolError(
                    "pair_denied",
                    "Pairing request was denied by the host",
                    403,
                )
            if session.decision is not True:
                return {
                    "status": "pending",
                    "session_id": session.session_id,
                    "role": session.role,
                }
            # Operator allowed AND phone confirmed: mint once, persist.
            if not session.phone_confirmed:
                raise PairingProtocolError(
                    "pair_not_confirmed",
                    "Phone has not confirmed pairing",
                    409,
                )
            token = _generate_token()
            device_id = uuid.uuid4().hex
            device_name = (session.device_name or "").strip()[:64] or "LAN device"
            device = PairedDevice(
                device_id=device_id,
                name=device_name,
                token_hash=_hash_secret(token),
                paired_at=now,
                role=session.role,
                platform=session.platform,
                confirmed_at=None,
                allow_remote_host_output=(session.role == "owner"),
            )
            self._devices[device_id] = device
            self._save_locked()
            issued = {
                "status": "approved",
                "device_id": device_id,
                "token": token,
                "name": device_name,
                "role": session.role,
                "host_id": self._host_id_value(),
            }
            session.issued = issued
            session.state = "consumed"
            session.consumed = True
            session.finished_at = now
            logger.info(
                "Pairing approved for device '%s' (role=%s)",
                _log_safe(device_name),
                session.role,
            )
            return dict(issued)

    def current_session(self) -> Optional[dict]:
        """Return the status of the active live session, or ``None``."""
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            session = self._live_session_locked()
            if session is None:
                return None
            return self._session_status_locked(session, now)

    def list_live_sessions(self) -> list[dict]:
        """Return every live session (all origins), oldest first.

        Each entry is the same status shape as :meth:`current_session` plus
        an ``origin`` field (``host`` or ``phone``). Ticket secrets are never
        exposed.
        """
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            live = [
                session
                for session in self._sessions.values()
                if session.state in LIVE_SESSION_STATES
            ]
            live.sort(key=lambda session: session.created_at)
            return [
                {
                    **self._session_status_locked(session, now),
                    "origin": session.origin,
                }
                for session in live
            ]

    def cancel_pairing(self, session_id: object) -> Optional[dict]:
        """Cancel an in-flight pairing session without denying the phone.

        Only ``created``/``claimed``/``phone_confirmed`` sessions are
        transitioned to ``cancelled``. An ``approved`` session is left
        intact so the phone can still finish and receive its token; terminal
        or unknown sessions are left unchanged and return ``None``.
        """
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            session = (
                self._sessions.get(session_id)
                if isinstance(session_id, str)
                else None
            )
            if session is None:
                return None
            if session.state in ("created", "claimed", "phone_confirmed"):
                session.state = "cancelled"
                session.finished_at = now
                if session.device_name:
                    logger.info(
                        "Pairing cancelled for device '%s'",
                        _log_safe(session.device_name),
                    )
                else:
                    logger.info("Pairing session cancelled")
                return self._session_status_locked(session, now)
            if session.state == "approved":
                # Approval already happened: closing the host dialog must not
                # downgrade it to denied/cancelled. The phone consumes it.
                return self._session_status_locked(session, now)
            # Terminal states (denied/cancelled/expired/consumed): unchanged.
            return None

    def decide_pairing(self, session_id: object, allow: bool) -> dict:
        """Host operator Allow/Deny for a claimed session."""
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            session = (
                self._sessions.get(session_id)
                if isinstance(session_id, str)
                else None
            )
            if session is None:
                raise PairingProtocolError(
                    "pair_not_found", "Pairing session not found", 404
                )
            if session.state == "expired":
                raise PairingProtocolError(
                    "pair_expired", "Pairing session expired", 410
                )
            if session.state in LIVE_SESSION_STATES and now >= session.expires_at:
                session.state = "expired"
                session.finished_at = session.expires_at
                raise PairingProtocolError(
                    "pair_expired", "Pairing session expired", 410
                )
            if session.state == "cancelled":
                raise PairingProtocolError(
                    "pair_invalid_state",
                    "Pairing session was cancelled",
                    409,
                )
            if session.state == "denied":
                raise PairingProtocolError(
                    "pair_invalid_state",
                    "Pairing session was already denied",
                    409,
                )
            if session.state == "consumed":
                raise PairingProtocolError(
                    "pair_invalid_state",
                    "Pairing session is already completed",
                    409,
                )
            if allow:
                if session.state == "approved" and session.decision is True:
                    return self._session_status_locked(session, now)
                if not session.phone_confirmed or session.state != "phone_confirmed":
                    raise PairingProtocolError(
                        "pair_not_confirmed",
                        "Phone has not confirmed the pairing code yet",
                        409,
                    )
                session.decision = True
                session.state = "approved"
                logger.info(
                    "Pairing allowed for device '%s' (role=%s)",
                    _log_safe(session.device_name),
                    session.role,
                )
            else:
                if session.state == "approved":
                    raise PairingProtocolError(
                        "pair_invalid_state",
                        "Pairing session is already approved",
                        409,
                    )
                session.decision = False
                session.state = "denied"
                session.finished_at = now
                logger.info(
                    "Pairing denied for device '%s'",
                    _log_safe(session.device_name),
                )
            return self._session_status_locked(session, now)

    def get_session_status(self, session_id: object) -> Optional[dict]:
        """Return admin/status view for one session, or None if unknown."""
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            session = (
                self._sessions.get(session_id)
                if isinstance(session_id, str)
                else None
            )
            if session is None:
                return None
            return self._session_status_locked(session, now)

    def _session_status_locked(
        self, session: PairingSession, now: float
    ) -> dict:
        code = None
        if session.state != "created" and session.sas_code is not None:
            code = session.sas_code
        return {
            "session_id": session.session_id,
            "state": session.state,
            "role": session.role,
            "device_name": session.device_name,
            "platform": session.platform,
            "source_ip": session.source_ip,
            "code": code,
            "phone_confirmed": bool(session.phone_confirmed),
            "expires_in": max(0, int(session.expires_at - now)),
            "host_id": self._host_id_value(),
        }

    # ---------------- legacy PIN fallback ----------------

    def _bump_attempts_and_evict_locked(self) -> None:
        """Increment attempts on every ``created`` session; evict exhausted."""
        for sid in list(self._sessions.keys()):
            session = self._sessions[sid]
            if session.state != "created":
                continue
            session.attempts += 1
            if session.attempts_exhausted():
                self._sessions.pop(sid, None)

    def _consume_legacy_session_locked(
        self,
        session: PairingSession,
        device_name: object,
        now: float,
        *,
        log_prefix: str = "",
    ) -> tuple[str, str]:
        token = _generate_token()
        name = (
            (device_name.strip()[:64] if isinstance(device_name, str) else "")
            or "LAN device"
        )
        device = PairedDevice(
            device_id=uuid.uuid4().hex,
            name=name,
            token_hash=_hash_secret(token),
            paired_at=now,
            role=session.role,
            platform="",
            confirmed_at=None,
            allow_remote_host_output=(session.role == "owner"),
        )
        self._devices[device.device_id] = device
        session.consumed = True
        session.state = "consumed"
        session.finished_at = now
        session.issued = {
            "status": "approved",
            "device_id": device.device_id,
            "token": token,
            "name": device.name,
            "role": device.role,
            "host_id": self._host_id_value(),
        }
        self._save_locked()
        logger.info(
            "%sPairing completed for device '%s' (role=%s)",
            log_prefix,
            _log_safe(device.name),
            device.role,
        )
        return device.device_id, token

    def complete_pairing(
        self, session_id: str, pin: str, device_name: str
    ) -> tuple[str, str]:
        """Legacy PIN completion for an explicit session id.

        Accepted only while the shared session is still in state ``created``
        (never claimed by the SAS flow). Returns ``(device_id, token)``.
        """
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            session = self._sessions.get(session_id)
            if session is None:
                raise PairingError("Pairing session not found or expired")
            if session.state == "consumed":
                raise PairingError("Pairing session not found or expired")
            if session.state == "expired":
                raise PairingError("Pairing session expired")
            if session.state != "created" or session.origin != "host":
                raise PairingProtocolError(
                    "pair_invalid_claim",
                    "Pairing session is not available for PIN completion",
                    409,
                )
            if session.attempts_exhausted():
                self._sessions.pop(session_id, None)
                raise PairingError(
                    "Pairing session locked after too many attempts"
                )
            session.attempts += 1
            pin_normalized = (
                pin.strip().upper() if isinstance(pin, str) else ""
            )
            if not hmac.compare_digest(
                _hash_secret(pin_normalized), session.pin_hash
            ):
                if session.attempts_exhausted():
                    self._sessions.pop(session_id, None)
                    raise PairingError(
                        "Too many invalid PIN attempts; session closed"
                    )
                raise PairingError("Invalid PIN")
            return self._consume_legacy_session_locked(
                session, device_name, now
            )

    def complete_pairing_by_pin(
        self, pin: str, device_name: str
    ) -> tuple[str, str]:
        """Legacy PIN-only completion (no session id).

        Finds the active ``created`` session whose PIN hash matches. A
        claimed (SAS) session is never accepted via PIN.
        """
        with self._lock:
            now = self._now()
            self._advance_clock_locked(now)
            pin_normalized = (
                pin.strip().upper() if isinstance(pin, str) else ""
            )
            pin_hash = _hash_secret(pin_normalized)
            candidates = [
                s
                for s in self._sessions.values()
                if s.origin == "host"
                and s.state == "created"
                and not s.attempts_exhausted()
                and hmac.compare_digest(pin_hash, s.pin_hash)
            ]
            if len(candidates) > 1:
                logger.warning(
                    "PIN-only pairing found %d matching active sessions; "
                    "failing closed",
                    len(candidates),
                )
                self._bump_attempts_and_evict_locked()
                raise PairingError(
                    "Pairing PIN is ambiguous; please start a new session"
                )
            if len(candidates) == 0:
                claimed_match = [
                    s
                    for s in self._sessions.values()
                    if s.origin == "host"
                    and s.state in ("claimed", "phone_confirmed", "approved")
                    and hmac.compare_digest(pin_hash, s.pin_hash)
                ]
                if claimed_match:
                    raise PairingProtocolError(
                        "pair_invalid_claim",
                        "Pairing session was claimed by a device; use the "
                        "matching-code flow",
                        409,
                    )
                self._bump_attempts_and_evict_locked()
                raise PairingError("Invalid PIN")
            session = candidates[0]
            return self._consume_legacy_session_locked(
                session, device_name, now, log_prefix="PIN-only "
            )

    # ---------------- bearer validation / device store ----------------

    def _sweep_unconfirmed_locked(self, now: float) -> None:
        """Auto-revoke devices still unconfirmed 15 min after pairing."""
        changed = False
        for device in self._devices.values():
            if device.revoked:
                continue
            if device.confirmed_at is None and (
                device.paired_at + self._unconfirmed_ttl_seconds < now
            ):
                device.revoked = True
                device.revoked_at = now
                changed = True
        if changed:
            self._save_locked()

    def validate_bearer(self, token: str) -> Optional[str]:
        """Return the ``device_id`` for a valid bearer token, else ``None``."""
        if not token:
            return None
        token_hash = _hash_secret(token)
        with self._lock:
            now = self._now()
            self._sweep_unconfirmed_locked(now)
            for device in self._devices.values():
                if device.revoked:
                    continue
                if hmac.compare_digest(token_hash, device.token_hash):
                    device.last_used = now
                    self._save_locked()
                    return device.device_id
        return None

    def _device_dict(self, device: PairedDevice) -> dict:
        return {
            "device_id": device.device_id,
            "name": device.name,
            "role": device.role,
            "platform": device.platform,
            "paired_at": device.paired_at,
            "last_used": device.last_used,
            "confirmed_at": device.confirmed_at,
            "revoked": device.revoked,
            "revoked_at": device.revoked_at,
            "allow_remote_host_output": device.allow_remote_host_output,
        }

    def list_devices(self) -> list[dict]:
        """Return device metadata; ``token_hash`` is never exposed."""
        with self._lock:
            now = self._now()
            self._sweep_unconfirmed_locked(now)
            return [self._device_dict(d) for d in self._devices.values()]

    def get_device(
        self, device_id: str, *, include_revoked: bool = False
    ) -> Optional[dict]:
        with self._lock:
            now = self._now()
            self._sweep_unconfirmed_locked(now)
            device = self._devices.get(device_id)
            if device is None:
                return None
            if device.revoked and not include_revoked:
                return None
            return self._device_dict(device)

    def confirm_device(self, device_id: str) -> bool:
        """Mark a device confirmed (first successful ``GET /pair/me``)."""
        with self._lock:
            now = self._now()
            self._sweep_unconfirmed_locked(now)
            device = self._devices.get(device_id)
            if device is None or device.revoked:
                return False
            if device.confirmed_at is None:
                device.confirmed_at = now
                self._save_locked()
            return True

    def device_allows_remote_host_output(self, device_id: str) -> bool:
        with self._lock:
            now = self._now()
            self._sweep_unconfirmed_locked(now)
            device = self._devices.get(device_id)
            return bool(
                device is not None
                and not device.revoked
                and device.allow_remote_host_output
            )

    def device_allowed_by_token(self, token: str) -> Optional[bool]:
        """Read-only per-device permission lookup (no last_used write)."""
        if not token:
            return None
        token_hash = _hash_secret(token)
        with self._lock:
            now = self._now()
            self._sweep_unconfirmed_locked(now)
            for device in self._devices.values():
                if device.revoked:
                    continue
                if hmac.compare_digest(token_hash, device.token_hash):
                    return bool(device.allow_remote_host_output)
        return None

    def set_device_remote_host_output(
        self, device_id: str, allowed: bool
    ) -> bool:
        """Approve/deny remote typing for one paired device."""
        with self._lock:
            now = self._now()
            self._sweep_unconfirmed_locked(now)
            device = self._devices.get(device_id)
            if device is None or device.revoked:
                return False
            device.allow_remote_host_output = bool(allowed)
            self._save_locked()
            logger.info(
                "Remote output %s for paired device '%s' (id=%s...)",
                "allowed" if allowed else "denied",
                _log_safe(device.name),
                device.device_id[:8],
            )
            return True

    def revoke_device(self, device_id: str) -> bool:
        """Mark a device revoked. Returns ``True`` on success, ``False`` if
        the device_id is unknown."""
        with self._lock:
            now = self._now()
            device = self._devices.get(device_id)
            if device is None:
                return False
            device.revoked = True
            device.revoked_at = now
            self._save_locked()
            logger.info(
                "Revoked paired device '%s' (%s...)",
                _log_safe(device.name),
                device.device_id[:8],
            )
            return True


def is_loopback_host(client_host: Optional[str]) -> bool:
    """Return ``True`` if ``client_host`` should be treated as local admin.

    Accepts standard loopback literals and the FastAPI ``TestClient`` marker
    (``"testclient"``). Production traffic should never see ``testclient``;
    keeping it in the allowlist lets the integration tests exercise the
    loopback path without a real socket.
    """
    if not client_host:
        return False
    host = client_host.strip().lower().strip("[]")
    if host in {"localhost", "::1", "testclient"}:
        return True
    if host.startswith("127."):
        return True
    return False


__all__ = [
    "PairingManager",
    "PairingSession",
    "PairedDevice",
    "PairingError",
    "PairingProtocolError",
    "compute_sas_code",
    "b64url_encode",
    "b64url_decode_canonical",
    "is_loopback_host",
    "DEFAULT_PIN_TTL_SECONDS",
    "DEFAULT_PIN_MAX_ATTEMPTS",
    "DEFAULT_TOKEN_BYTES",
    "DEFAULT_UNCONFIRMED_DEVICE_TTL_SECONDS",
    "DEFAULT_SESSION_RETENTION_SECONDS",
    "MAX_PENDING_PAIRING_REQUESTS",
    "PAIRING_MODE_MAX_TTL_SECONDS",
    "PAIRING_STORE_VERSION",
    "VALID_ROLES",
    "VALID_PLATFORMS",
    "LIVE_SESSION_STATES",
    "TERMINAL_SESSION_STATES",
    "PHONE_NONCE_BYTES",
    "CLAIM_TOKEN_BYTES",
    "SAS_CODE_LENGTH",
    "SAS_PREFIX",
]
