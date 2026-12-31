"""Shared client-side host certificate pin and HTTPS URL helpers.

Paired desktop clients persist three files under the project root (all
gitignored via the ``.selected_*`` rule):

* ``.selected_api_endpoint_token`` -- bearer token for the paired host.
* ``.selected_api_endpoint_cert`` -- host certificate PEM (trust anchor).
* ``.selected_api_endpoint_host_id`` -- lowercase hex SHA-256 of the DER
  SubjectPublicKeyInfo of the host certificate.

The pin is fail-closed: a missing certificate/host id or a mismatch between
the certificate and the stored ``host_id`` means the client is treated as
unpaired and the user must Forget host and re-pair.  Every public API request
uses an :class:`ssl.SSLContext` built from the pinned certificate with
hostname verification disabled (clients pin SPKI, not SANs) and no system CA
trust.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from cryptography import x509
from cryptography.hazmat.primitives import serialization

logger = logging.getLogger(__name__)

TOKEN_FILENAME = ".selected_api_endpoint_token"
CERT_FILENAME = ".selected_api_endpoint_cert"
HOST_ID_FILENAME = ".selected_api_endpoint_host_id"

MISSING_PIN_MESSAGE = (
    "Host certificate pin missing; Forget host and re-pair."
)
LEGACY_PIN_MESSAGE = (
    "Saved host pairing is from an older VoxNote build; "
    "Forget host and re-pair."
)
INCOMPLETE_PIN_MESSAGE = (
    "Host pairing is incomplete; Forget host and re-pair."
)
INVALID_PIN_MESSAGE = (
    "Host certificate pin is invalid or corrupt; Forget host and re-pair."
)
MISMATCH_PIN_MESSAGE = (
    "Host identity changed (certificate pin mismatch); "
    "Forget host and re-pair."
)
UNREADABLE_PIN_MESSAGE = (
    "Host pairing files cannot be read; Forget host and re-pair."
)
CHANGED_PIN_MESSAGE = (
    "Host identity changed or certificate verification failed; "
    "Forget host and re-pair."
)
INSECURE_URL_MESSAGE = (
    "Insecure http:// URL is no longer supported; use https:// and "
    "re-pair the host."
)


class HostPinError(ValueError):
    """Invalid/missing host pin or non-HTTPS URL (fail closed)."""


@dataclass
class HostPin:
    """On-disk host pin state (token, certificate PEM, host id)."""

    token: str = ""
    cert_pem: str = ""
    host_id: str = ""

    @property
    def complete(self) -> bool:
        return bool(
            self.token.strip()
            and self.cert_pem.strip()
            and self.host_id.strip()
        )


def _resolve_root(root: Optional[os.PathLike | str]) -> Path:
    if root is not None:
        return Path(root)
    try:
        from src import config as config_module

        configured = getattr(config_module, "PROJECT_ROOT", None)
        if configured is not None:
            return Path(configured)
    except Exception:
        pass
    return Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Certificate helpers
# ---------------------------------------------------------------------------


def _looks_like_pem(value: object) -> bool:
    return isinstance(value, str) and "-----BEGIN CERTIFICATE-----" in value


def _load_cert_der(cert_der: bytes) -> x509.Certificate:
    if not isinstance(cert_der, (bytes, bytearray)) or not cert_der:
        raise HostPinError("Host certificate is missing or invalid")
    try:
        return x509.load_der_x509_certificate(bytes(cert_der))
    except Exception as exc:
        raise HostPinError("Host certificate DER is invalid") from exc


def _load_cert_pem(cert_pem: object) -> x509.Certificate:
    if not isinstance(cert_pem, str) or not cert_pem.strip():
        raise HostPinError("Host certificate PEM is missing")
    text = cert_pem.strip()
    try:
        return x509.load_pem_x509_certificate(text.encode("ascii"))
    except Exception as exc:
        raise HostPinError(
            "Host certificate PEM is invalid; Forget host and re-pair."
        ) from exc


def _spki_der(cert: x509.Certificate) -> bytes:
    try:
        return cert.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    except Exception as exc:
        raise HostPinError(
            "Host certificate public key cannot be encoded"
        ) from exc


def spki_der_from_cert_der(cert_der: bytes) -> bytes:
    """Return DER SubjectPublicKeyInfo of a DER-encoded certificate."""
    return _spki_der(_load_cert_der(cert_der))


def spki_der_from_cert_pem(cert_pem: str) -> bytes:
    """Return DER SubjectPublicKeyInfo of a PEM-encoded certificate."""
    return _spki_der(_load_cert_pem(cert_pem))


def cert_pem_from_der(cert_der: bytes) -> str:
    """Convert DER certificate bytes to PEM text."""
    cert = _load_cert_der(cert_der)
    try:
        return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    except Exception as exc:
        raise HostPinError("Host certificate cannot be encoded as PEM") from exc


def compute_host_id_from_cert_der(cert_der: bytes) -> str:
    """Return lowercase hex SHA-256 of the DER SPKI of ``cert_der``."""
    return hashlib.sha256(spki_der_from_cert_der(cert_der)).hexdigest()


def compute_host_id_from_cert_pem(cert_pem: str) -> str:
    """Return lowercase hex SHA-256 of the DER SPKI of ``cert_pem``.

    Matches :attr:`src.host_identity.HostIdentity.host_id`.
    """
    return hashlib.sha256(spki_der_from_cert_pem(cert_pem)).hexdigest()


# ---------------------------------------------------------------------------
# Pinned TLS context
# ---------------------------------------------------------------------------


def build_pinned_ssl_context(cert_pem: str) -> ssl.SSLContext:
    """Build an SSLContext that trusts ONLY the pinned host certificate.

    ``check_hostname`` is disabled because clients pin SPKI/host_id and the
    host certificate SANs are not relied upon (the host may be reached by
    LAN IP, Tailscale name, etc.).  The pinned certificate is still parsed and
    verified as the trust anchor (including validity dates).
    """
    if not isinstance(cert_pem, str) or not cert_pem.strip():
        raise HostPinError(MISSING_PIN_MESSAGE)
    try:
        context = ssl.create_default_context(cadata=cert_pem)
    except (ssl.SSLError, ValueError) as exc:
        raise HostPinError(
            "Host certificate pin is invalid; Forget host and re-pair."
        ) from exc
    context.check_hostname = False
    context.verify_mode = ssl.CERT_REQUIRED
    try:
        context.minimum_version = ssl.TLSVersion.TLSv1_2
    except Exception:
        pass
    return context


# ---------------------------------------------------------------------------
# HTTPS URL normalization
# ---------------------------------------------------------------------------


def require_https_url(url: object) -> str:
    """Normalize a URL to an explicit ``https://`` URL or raise.

    A missing scheme defaults to ``https://``; any explicit scheme other than
    ``https`` (case-insensitive) is rejected with a re-pair/use-https error.
    """
    value = str(url or "").strip().rstrip("/")
    if not value:
        raise HostPinError("Host URL is required.")
    if "://" in value:
        scheme, rest = value.split("://", 1)
        scheme_lower = scheme.strip().lower()
        if scheme_lower != "https":
            raise HostPinError(INSECURE_URL_MESSAGE)
        value = "https://" + rest
    else:
        value = "https://" + value
    after = value.split("://", 1)[1]
    if not after or after.startswith("/"):
        raise HostPinError("Host URL is missing a hostname.")
    return value


def _host_part_has_port(host_part: str) -> bool:
    if host_part.startswith("["):
        return "]:" in host_part
    return ":" in host_part


def normalize_https_base_url(url: object, port: int = 9000) -> str:
    """Return a normalized ``https://host[:port]`` base URL.

    Empty input defaults to ``https://127.0.0.1``.  A missing scheme defaults
    to ``https://``; explicit non-https schemes are rejected.  The configured
    ``port`` is appended when the host part has no explicit port; trailing
    slashes are removed.
    """
    value = str(url or "").strip()
    if not value:
        value = "https://127.0.0.1"
    value = require_https_url(value)
    after = value.split("://", 1)[1]
    if "/" in after:
        host_part, path_part = after.split("/", 1)
        path_part = "/" + path_part
    else:
        host_part, path_part = after, ""
    if not host_part:
        host_part = "127.0.0.1"
    if not _host_part_has_port(host_part):
        try:
            port_int = int(port)
        except (TypeError, ValueError):
            port_int = None
        if port_int is not None and 1 <= port_int <= 65535:
            host_part = f"{host_part}:{port_int}"
    normalized = f"https://{host_part}{path_part}".rstrip("/")
    if normalized == "https://" + host_part and not path_part:
        return normalized
    return normalized


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise HostPinError(f"Cannot read host pin file {path}: {exc}") from exc


def _atomic_write(path: Path, text: str) -> None:
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass


def load_host_pin(root: Optional[os.PathLike | str] = None) -> HostPin:
    """Load the pinned host state from ``root``.

    Missing files yield empty fields.  A stored certificate that does not
    match the stored ``host_id`` raises :class:`HostPinError` (fail closed).
    """
    base = _resolve_root(root)
    token = _read_text(base / TOKEN_FILENAME).strip()
    cert_pem = _read_text(base / CERT_FILENAME).strip()
    host_id = _read_text(base / HOST_ID_FILENAME).strip().lower()
    if cert_pem:
        computed = compute_host_id_from_cert_pem(cert_pem)
        if host_id and not hmac.compare_digest(computed, host_id):
            raise HostPinError(
                "Host identity changed (certificate pin mismatch); "
                "Forget host and re-pair."
            )
    return HostPin(token=token, cert_pem=cert_pem, host_id=host_id)


def _read_pin_component(path: Path) -> tuple[bool, str, str]:
    """Return ``(exists, text, problem)`` for one pin file.

    The problem message never includes file contents (only the file name).
    """
    try:
        exists = path.exists()
    except OSError:
        return False, "", (
            f"Host pairing file could not be accessed ({path.name}); "
            "Forget host and re-pair."
        )
    if not exists:
        return False, "", ""
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return True, "", (
            f"Host pairing file could not be read ({path.name}); "
            "Forget host and re-pair."
        )
    return True, text.strip(), ""


def resolve_host_pin_state(
    root: Optional[os.PathLike | str] = None,
) -> tuple[HostPin, str]:
    """Load the host pin and diagnose exactly why it is unusable.

    Returns ``(pin, problem_message)`` where ``problem_message`` is empty
    only when token, certificate PIN and matching host id are all present
    and valid.  Never raises and never includes token/certificate contents
    in the message.  Existing :func:`load_host_pin` behavior is unchanged.
    """
    try:
        base = _resolve_root(root)
        _, token, token_problem = _read_pin_component(base / TOKEN_FILENAME)
        _, cert_pem, cert_problem = _read_pin_component(base / CERT_FILENAME)
        _, host_id_raw, host_problem = _read_pin_component(
            base / HOST_ID_FILENAME
        )
        for problem in (token_problem, cert_problem, host_problem):
            if problem:
                return HostPin(), problem
        host_id = host_id_raw.lower()
        pin = HostPin(token=token, cert_pem=cert_pem, host_id=host_id)
        if not (token or cert_pem or host_id):
            # Missing or empty pin files: nothing usable was ever paired.
            return pin, MISSING_PIN_MESSAGE
        if token and not cert_pem and not host_id:
            # Legacy builds stored only the bearer token.
            return pin, LEGACY_PIN_MESSAGE
        missing: list[str] = []
        if not token:
            missing.append("bearer token")
        if not cert_pem:
            missing.append("certificate pin")
        if not host_id:
            missing.append("host id")
        if missing:
            return pin, (
                "Host pairing is incomplete (missing "
                + ", ".join(missing)
                + "); Forget host and re-pair."
            )
        try:
            computed = compute_host_id_from_cert_pem(cert_pem)
        except Exception:
            return pin, INVALID_PIN_MESSAGE
        if not hmac.compare_digest(computed, host_id):
            return pin, MISMATCH_PIN_MESSAGE
        return pin, ""
    except Exception:
        return HostPin(), UNREADABLE_PIN_MESSAGE


def save_host_pin(
    root: Optional[os.PathLike | str],
    token: str,
    cert_pem: str,
    host_id: str,
) -> HostPin:
    """Persist token + pinned certificate + host id under ``root``.

    Raises :class:`HostPinError` if the certificate is invalid or does not
    hash to ``host_id``.
    """
    base = _resolve_root(root)
    token_text = str(token or "").strip()
    cert_text = str(cert_pem or "").strip()
    host_id_text = str(host_id or "").strip().lower()
    if cert_text:
        computed = compute_host_id_from_cert_pem(cert_text)
        if host_id_text and not hmac.compare_digest(computed, host_id_text):
            raise HostPinError(
                "Host id does not match the host certificate; refusing to "
                "save an inconsistent pin."
            )
        if not host_id_text:
            host_id_text = computed
    elif host_id_text:
        raise HostPinError(
            "Cannot save a host id without the host certificate."
        )
    try:
        base.mkdir(parents=True, exist_ok=True)
        # Write the certificate and host id BEFORE the token.  A crash
        # mid-save then leaves a fail-closed state (new cert + old host_id
        # mismatch, or incomplete pin) instead of a silent "new token +
        # old cert" mix that would keep using the old pin.
        _atomic_write(base / CERT_FILENAME, cert_text)
        _atomic_write(base / HOST_ID_FILENAME, host_id_text)
        _atomic_write(base / TOKEN_FILENAME, token_text)
    except HostPinError:
        raise
    except OSError as exc:
        raise HostPinError(
            f"Cannot save host pin under {base}: {exc}"
        ) from exc
    return HostPin(token=token_text, cert_pem=cert_text, host_id=host_id_text)


def clear_host_pin(root: Optional[os.PathLike | str] = None) -> None:
    """Remove token, certificate pin and host id files (missing ones ok)."""
    base = _resolve_root(root)
    for name in (TOKEN_FILENAME, CERT_FILENAME, HOST_ID_FILENAME):
        path = base / name
        try:
            if path.exists():
                path.unlink()
        except Exception:
            logger.debug("Could not delete host pin file %s", name, exc_info=True)


def has_host_pin(root: Optional[os.PathLike | str] = None) -> bool:
    """True only when token + valid pinned certificate + matching id exist."""
    try:
        pin = load_host_pin(root)
    except HostPinError:
        return False
    if not pin.complete:
        return False
    try:
        computed = compute_host_id_from_cert_pem(pin.cert_pem)
    except HostPinError:
        return False
    return hmac.compare_digest(computed, pin.host_id)


__all__ = [
    "CERT_FILENAME",
    "CHANGED_PIN_MESSAGE",
    "HOST_ID_FILENAME",
    "HostPin",
    "HostPinError",
    "INCOMPLETE_PIN_MESSAGE",
    "INSECURE_URL_MESSAGE",
    "INVALID_PIN_MESSAGE",
    "LEGACY_PIN_MESSAGE",
    "MISMATCH_PIN_MESSAGE",
    "MISSING_PIN_MESSAGE",
    "TOKEN_FILENAME",
    "UNREADABLE_PIN_MESSAGE",
    "build_pinned_ssl_context",
    "cert_pem_from_der",
    "clear_host_pin",
    "compute_host_id_from_cert_der",
    "compute_host_id_from_cert_pem",
    "has_host_pin",
    "load_host_pin",
    "normalize_https_base_url",
    "require_https_url",
    "resolve_host_pin_state",
    "save_host_pin",
    "spki_der_from_cert_der",
    "spki_der_from_cert_pem",
]
