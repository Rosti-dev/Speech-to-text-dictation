"""LAN device pairing manager for the hosted API.

Security model
--------------
The host exposes two stages of credential:

1. **PIN (bootstrap only)**: a short-lived, 12-character alphanumeric code
   returned to the host's tray UI when the user clicks "Pair New Device". The PIN is
   single-use, expires after a few minutes, and locks after a small number of
   failed attempts. The PIN is the *bootstrap* secret; it lets a fresh client
   complete the pairing flow without already having a token.

2. **Bearer token (long-lived credential)**: a high-entropy URL-safe random
   string. The plaintext token is returned to the client exactly once at
   successful pairing completion and is never re-disclosed. The server stores
   only the SHA-256 hash of the token on disk. The client re-presents the
   plaintext on every subsequent request and the server re-hashes for
   comparison.

Only token hashes are persisted. The on-disk store lives at the project root
in a gitignored JSON file (``PROJECT_ROOT/.paired_api_clients.json``). Atomic
writes (temp file + ``os.replace``) protect against torn writes on crash.

The pairing flow intentionally avoids MAC allowlists, IP allowlists, and
long-lived PINs. ``API_KEY`` remains as an advanced/headless fallback for
deployments that need to bypass the pairing flow.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_PIN_TTL_SECONDS: int = 120
DEFAULT_PIN_MAX_ATTEMPTS: int = 5
DEFAULT_TOKEN_BYTES: int = 32

# Bumped when the on-disk schema changes in a breaking way. v1 is the original
# {version, devices:[...]} layout introduced with pairing. v2 adds the
# per-device ``allow_remote_host_output`` permission.
PAIRING_STORE_VERSION: int = 2


def _hash_secret(value: str) -> str:
    """Return a stable SHA-256 hex digest of ``value``."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _generate_pin() -> str:
    """Return a fresh 12-character alphanumeric PIN (uppercase + digits).

    ``secrets.token_hex(6)`` gives 12 hex chars (0-9, a-f).  We uppercase
    them so the result is easy to read aloud: e.g. ``"A3F1B9E02C7D"``.
    """
    return secrets.token_hex(6).upper()


def _generate_token() -> str:
    """Return a high-entropy URL-safe token (~43 chars from 32 random bytes)."""
    return secrets.token_urlsafe(DEFAULT_TOKEN_BYTES)


@dataclass
class PairingSession:
    """In-memory record of a started-but-not-completed pairing flow.

    Only the PIN hash is stored; the plaintext PIN is returned to the caller
    once at start and never re-disclosed. Sessions are not persisted across
    restarts: a process crash invalidates all live PINs, which is the
    desired fail-closed behavior for a bootstrap secret.
    """

    session_id: str
    pin_hash: str
    created_at: float
    expires_at: float
    max_attempts: int
    name_hint: str = ""
    attempts: int = 0
    consumed: bool = False

    def is_expired(self, now: Optional[float] = None) -> bool:
        if now is None:
            now = time.time()
        return now >= self.expires_at

    def attempts_exhausted(self) -> bool:
        return self.attempts >= self.max_attempts


@dataclass
class PairedDevice:
    """Persistent record of a paired LAN client.

    ``token_hash`` is the only credential stored; the plaintext bearer lives
    on the client side and is re-presented on every request.
    """

    device_id: str
    name: str
    token_hash: str
    paired_at: float
    last_used: Optional[float] = None
    revoked: bool = False
    revoked_at: Optional[float] = None
    # SECURITY: remote typing is host-owned and per-device. New devices
    # start denied; the host operator approves each one explicitly.
    allow_remote_host_output: bool = False

    def to_dict(self) -> dict:
        return {
            "device_id": self.device_id,
            "name": self.name,
            "token_hash": self.token_hash,
            "paired_at": self.paired_at,
            "last_used": self.last_used,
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
        )


class PairingError(Exception):
    """User-facing pairing error. Maps to an HTTP 4xx response."""


class PairingManager:
    """Manages PIN bootstrap sessions and paired-device credentials.

    Thread-safe: in-memory session map and the on-disk device store are
    guarded by a single re-entrant lock. The store is tiny (handful of
    devices) so the lock is uncontended in practice.
    """

    def __init__(
        self,
        storage_path: Path,
        pin_ttl_seconds: int = DEFAULT_PIN_TTL_SECONDS,
        pin_max_attempts: int = DEFAULT_PIN_MAX_ATTEMPTS,
    ) -> None:
        self._storage_path = Path(storage_path)
        self._pin_ttl_seconds = int(pin_ttl_seconds)
        self._pin_max_attempts = int(pin_max_attempts)
        self._lock = threading.RLock()
        self._sessions: dict[str, PairingSession] = {}
        self._devices: dict[str, PairedDevice] = {}
        self._loaded_version = 1
        self._load()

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
        devices = raw.get("devices", []) if isinstance(raw, dict) else []
        try:
            version = int(raw.get("version", 1))
        except (TypeError, ValueError):
            version = 1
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
        self._devices, self._loaded_version = result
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
            parsed, version = result
            self._devices.update(parsed)
            self._loaded_version = max(self._loaded_version, version)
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

    # ---------------- PIN bootstrap ----------------

    def start_pairing(self, name_hint: str = "") -> dict:
        """Begin a pairing session.

        Returns ``{session_id, pin, expires_at, expires_in, max_attempts}``.
        ``pin`` is the plaintext to display in the host's tray UI; the manager
        stores only its hash. ``name_hint`` is purely cosmetic and not used
        for authentication.
        """
        with self._lock:
            self._purge_expired_sessions_locked()
            pin = _generate_pin()
            now = time.time()
            session = PairingSession(
                session_id=uuid.uuid4().hex,
                pin_hash=_hash_secret(pin),
                created_at=now,
                expires_at=now + self._pin_ttl_seconds,
                max_attempts=self._pin_max_attempts,
                name_hint=name_hint,
            )
            self._sessions[session.session_id] = session
            logger.info(
                "Pairing session started (id=%s..., ttl=%ds, max_attempts=%d)",
                session.session_id[:8],
                self._pin_ttl_seconds,
                self._pin_max_attempts,
            )
            return {
                "session_id": session.session_id,
                "pin": pin,
                "expires_at": session.expires_at,
                "expires_in": int(session.expires_at - now),
                "max_attempts": self._pin_max_attempts,
            }

    def _purge_expired_sessions_locked(self) -> None:
        for sid in [
            sid
            for sid, s in self._sessions.items()
            if s.is_expired() or s.consumed
        ]:
            self._sessions.pop(sid, None)

    def _bump_attempts_and_evict_locked(self) -> None:
        """Increment attempts on every active session; evict those that
        exceed the limit.

        Used by the PIN-only path where the wrong-PIN attempt cannot be
        attributed to a specific session. Penalizing all active sessions
        (and dropping the ones that hit max_attempts) closes the
        brute-force window faster than allowing per-session retries, and
        it remains safe when only one session is active (the common
        case). The caller must hold ``self._lock``.
        """
        for sid in list(self._sessions.keys()):
            session = self._sessions[sid]
            if session.consumed or session.is_expired():
                self._sessions.pop(sid, None)
                continue
            session.attempts += 1
            if session.attempts_exhausted():
                self._sessions.pop(sid, None)

    def complete_pairing(
        self, session_id: str, pin: str, device_name: str
    ) -> tuple[str, str]:
        """Complete a pairing session and mint a per-device bearer token.

        Returns ``(device_id, plaintext_token)``. The plaintext token is the
        *only* copy the server ever produces; the client must persist it
        locally. Increments the attempt counter on every PIN mismatch; raises
        :class:`PairingError` after the limit is reached.
        """
        with self._lock:
            self._purge_expired_sessions_locked()
            session = self._sessions.get(session_id)
            if session is None:
                raise PairingError("Pairing session not found or expired")
            if session.consumed:
                raise PairingError("Pairing session already used")
            if session.is_expired():
                self._sessions.pop(session_id, None)
                raise PairingError("Pairing session expired")
            if session.attempts_exhausted():
                self._sessions.pop(session_id, None)
                raise PairingError("Pairing session locked after too many attempts")

            session.attempts += 1
            # Normalize to the canonical form (see complete_pairing_by_pin).
            pin_normalized = (pin or "").strip().upper()
            if not hmac.compare_digest(
                _hash_secret(pin_normalized), session.pin_hash
            ):
                if session.attempts_exhausted():
                    self._sessions.pop(session_id, None)
                    raise PairingError(
                        "Too many invalid PIN attempts; session closed"
                    )
                raise PairingError("Invalid PIN")

            # Success: mint token, mark session consumed, persist device.
            session.consumed = True
            self._sessions.pop(session_id, None)
            token = _generate_token()
            device = PairedDevice(
                device_id=uuid.uuid4().hex,
                name=(device_name or "").strip()[:64] or "LAN device",
                token_hash=_hash_secret(token),
                paired_at=time.time(),
            )
            self._devices[device.device_id] = device
            self._save_locked()
            logger.info(
                "Pairing completed for device '%s' (id=%s...)",
                device.name,
                device.device_id[:8],
            )
            return device.device_id, token

    def complete_pairing_by_pin(
        self, pin: str, device_name: str
    ) -> tuple[str, str]:
        """Complete a pairing session using only the PIN (no session id).

        Finds the unique unexpired, unconsumed active session whose PIN
        hash matches the supplied PIN, consumes it, and mints a bearer
        token exactly once. The plaintext token is returned to the caller
        once; the server stores only its SHA-256 hash.

        On a wrong PIN the attempt cannot be attributed to a specific
        session, so :meth:`_bump_attempts_and_evict_locked` increments
        the attempt counter on every active session and evicts any that
        reach ``max_attempts``. This is intentionally conservative: with
        the typical 0-1 active sessions, one wrong guess brings the
        session close to lockout and a handful more drops it. The
        plaintext PIN is never logged, never stored, and never compared
        to stored PINs directly - all comparisons go through SHA-256
        hash + :func:`hmac.compare_digest`.

        Raises :class:`PairingError` on no match, on exhausted attempts,
        and on the (should-not-happen) ambiguous case where two active
        sessions share the same PIN hash.
        """
        with self._lock:
            self._purge_expired_sessions_locked()
            # Normalize PIN to match the canonical form produced by
            # _generate_pin(): upper-case hex, no surrounding whitespace.
            # Without this, a user who types the PIN in lowercase (or
            # pastes it with stray whitespace) gets a hash mismatch and
            # burns an attempt.
            pin_normalized = (pin or "").strip().upper()
            pin_hash = _hash_secret(pin_normalized)
            candidates = [
                s
                for s in self._sessions.values()
                if not s.consumed
                and not s.is_expired()
                and not s.attempts_exhausted()
                and hmac.compare_digest(pin_hash, s.pin_hash)
            ]
            if len(candidates) > 1:
                # PIN collision across active sessions. With proper entropy
                # this should not happen; fail closed by penalizing every
                # active session so a wrong guess cannot iterate.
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
                self._bump_attempts_and_evict_locked()
                raise PairingError("Invalid PIN")
            session = candidates[0]
            session.consumed = True
            self._sessions.pop(session.session_id, None)
            token = _generate_token()
            device = PairedDevice(
                device_id=uuid.uuid4().hex,
                name=(device_name or "").strip()[:64] or "LAN device",
                token_hash=_hash_secret(token),
                paired_at=time.time(),
            )
            self._devices[device.device_id] = device
            self._save_locked()
            logger.info(
                "PIN-only pairing completed for device '%s' (id=%s...)",
                device.name,
                device.device_id[:8],
            )
            return device.device_id, token

    # ---------------- bearer validation ----------------

    def validate_bearer(self, token: str) -> Optional[str]:
        """Return the ``device_id`` for a valid bearer token, else ``None``.

        Updates ``last_used`` on a successful match. The on-disk store is
        rewritten on each successful match; the store is tiny so this is
        cheap and keeps the timestamp durable across restarts.
        """
        if not token:
            return None
        token_hash = _hash_secret(token)
        now = time.time()
        with self._lock:
            for device in self._devices.values():
                if device.revoked:
                    continue
                if hmac.compare_digest(token_hash, device.token_hash):
                    device.last_used = now
                    self._save_locked()
                    return device.device_id
        return None

    # ---------------- management ----------------

    def list_devices(self) -> list[dict]:
        """Return device metadata; ``token_hash`` is never exposed."""
        with self._lock:
            return [
                {
                    "device_id": d.device_id,
                    "name": d.name,
                    "paired_at": d.paired_at,
                    "last_used": d.last_used,
                    "revoked": d.revoked,
                    "revoked_at": d.revoked_at,
                    "allow_remote_host_output": d.allow_remote_host_output,
                }
                for d in self._devices.values()
            ]

    def device_allows_remote_host_output(self, device_id: str) -> bool:
        with self._lock:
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
            device = self._devices.get(device_id)
            if device is None or device.revoked:
                return False
            device.allow_remote_host_output = bool(allowed)
            self._save_locked()
            logger.info(
                "Remote output %s for paired device '%s' (id=%s...)",
                "allowed" if allowed else "denied",
                device.name,
                device.device_id[:8],
            )
            return True

    def migrate_remote_output_v2(self, allow_existing: bool) -> None:
        """One-time v1 -> v2 migration.

        Existing devices do NOT inherit the old host-wide permission
        wholesale. At most one existing non-revoked device is promoted:
        only when there is exactly one non-revoked device, which is
        unambiguously the owner's device. With zero or multiple non-revoked
        devices nothing is granted and the host operator must approve each
        device explicitly. Devices paired after this migration start
        denied.
        """
        with self._lock:
            if self._loaded_version >= 2:
                return
            active = [d for d in self._devices.values() if not d.revoked]
            promoted = 0
            if allow_existing and len(active) == 1:
                active[0].allow_remote_host_output = True
                promoted = 1
            self._loaded_version = 2
            self._save_locked()
            logger.info(
                "Migrated paired-device store to v2 (legacy remote output=%s, "
                "active devices=%d, promoted=%d)",
                allow_existing,
                len(active),
                promoted,
            )

    def revoke_device(self, device_id: str) -> bool:
        """Mark a device revoked. Returns ``True`` on success, ``False`` if
        the device_id is unknown."""
        with self._lock:
            device = self._devices.get(device_id)
            if device is None:
                return False
            device.revoked = True
            device.revoked_at = time.time()
            self._save_locked()
            logger.info(
                "Revoked paired device '%s' (%s...)",
                device.name,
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
    "PairingSession",
    "is_loopback_host",
    "DEFAULT_PIN_TTL_SECONDS",
    "DEFAULT_PIN_MAX_ATTEMPTS",
    "DEFAULT_TOKEN_BYTES",
    "PAIRING_STORE_VERSION",
]
