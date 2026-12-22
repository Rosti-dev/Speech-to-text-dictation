"""Stable host identity (ECDSA P-256 key + self-signed X.509 v3 certificate).

The host presents this certificate on the public HTTPS API and pins
``host_id`` (lowercase hex SHA-256 of the DER SubjectPublicKeyInfo) to paired
clients.  Losing or replacing the identity file changes ``host_id`` and
forces every paired client to Forget host and re-pair.

Storage
-------
* Windows: ``%LOCALAPPDATA%\\speechrecognition\\host_identity.bin``, a JSON
  bundle ``{"version":1,"cert_pem":...,"key_pem":...}`` encrypted with DPAPI
  (user scope, ``CRYPTPROTECT_UI_FORBIDDEN``).  Best-effort user-only ACL via
  ``icacls``.  Never logged, never left in plaintext on disk.
* POSIX: ``$XDG_DATA_HOME/speechrecognition/host_identity.json`` (default
  ``~/.local/share/speechrecognition/host_identity.json``), directory 0700,
  file 0600.
* Tests/tools: ``SRS_HOST_IDENTITY_PATH`` overrides the path.

The identity file is created atomically and never overwritten.  A corrupt,
undecryptable or partial file raises :class:`HostIdentityError` and is left
untouched; the operator must restore or explicitly reset it.
"""

from __future__ import annotations

import ctypes
import getpass
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

logger = logging.getLogger(__name__)

HOST_IDENTITY_BUNDLE_VERSION = 1
CERT_COMMON_NAME = "VoxNote Host"
CERT_SAN_DNS = "voxnote-host"
CERT_SAN_IP = "127.0.0.1"
CERT_VALIDITY_DAYS = 3650  # 10 years
CERT_BACKDATE_DAYS = 1
IDENTITY_PATH_ENV = "SRS_HOST_IDENTITY_PATH"
CRYPTPROTECT_UI_FORBIDDEN = 0x1


class HostIdentityError(RuntimeError):
    """Host identity is missing/unreadable/corrupt or cannot be created."""


def resolve_identity_path() -> Path:
    """Return the host identity file path, honoring ``SRS_HOST_IDENTITY_PATH``."""
    override = os.environ.get(IDENTITY_PATH_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        if not base:
            base = str(Path.home() / "AppData" / "Local")
        return Path(base) / "speechrecognition" / "host_identity.bin"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        root = Path(xdg).expanduser()
    else:
        root = Path.home() / ".local" / "share"
    return root / "speechrecognition" / "host_identity.json"


# ---------------------------------------------------------------------------
# Windows DPAPI helpers (ctypes crypt32)
# ---------------------------------------------------------------------------


if os.name == "nt":
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]


def _dpapi_protect(data: bytes) -> bytes:
    """Encrypt ``data`` for the current Windows user via DPAPI."""
    if os.name != "nt":
        raise HostIdentityError("DPAPI is only available on Windows")
    try:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception as exc:  # pragma: no cover - Windows only
        raise HostIdentityError(f"DPAPI is unavailable: {exc}") from exc

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    if not data:
        raise HostIdentityError("Refusing to encrypt empty host identity payload")
    buf = ctypes.create_string_buffer(data)
    in_blob = _DATA_BLOB(
        len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    )
    out_blob = _DATA_BLOB()
    try:
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            "VoxNote Host Identity",
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            err = ctypes.get_last_error()
            raise HostIdentityError(f"DPAPI encryption failed (error {err})")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                try:
                    ctypes.memset(out_blob.pbData, 0, out_blob.cbData)
                except Exception:
                    pass
                kernel32.LocalFree(out_blob.pbData)
                out_blob.pbData = None  # type: ignore[assignment]
                out_blob.cbData = 0
    finally:
        try:
            ctypes.memset(buf, 0, ctypes.sizeof(buf))
        except Exception:
            pass


def _dpapi_unprotect(data: bytes) -> bytes:
    """Decrypt ``data`` with DPAPI (current Windows user)."""
    if os.name != "nt":
        raise HostIdentityError("DPAPI is only available on Windows")
    try:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception as exc:  # pragma: no cover - Windows only
        raise HostIdentityError(f"DPAPI is unavailable: {exc}") from exc

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    if not data:
        raise HostIdentityError("Host identity file is empty")
    buf = ctypes.create_string_buffer(data)
    in_blob = _DATA_BLOB(
        len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    )
    out_blob = _DATA_BLOB()
    try:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            err = ctypes.get_last_error()
            raise HostIdentityError(f"DPAPI decryption failed (error {err})")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                try:
                    ctypes.memset(out_blob.pbData, 0, out_blob.cbData)
                except Exception:
                    pass
                kernel32.LocalFree(out_blob.pbData)
                out_blob.pbData = None  # type: ignore[assignment]
                out_blob.cbData = 0
    finally:
        try:
            ctypes.memset(buf, 0, ctypes.sizeof(buf))
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Identity object
# ---------------------------------------------------------------------------


class HostIdentity:
    """Parsed host certificate/private key with derived identifiers."""

    def __init__(self, cert_pem: str, key_pem: str) -> None:
        if not isinstance(cert_pem, str) or not isinstance(key_pem, str):
            raise HostIdentityError("Host identity certificate/key must be text")
        if not cert_pem.strip() or not key_pem.strip():
            raise HostIdentityError("Host identity certificate/key is empty")
        self.cert_pem = cert_pem
        self.key_pem = key_pem
        try:
            cert = x509.load_pem_x509_certificate(cert_pem.encode("ascii"))
            key = serialization.load_pem_private_key(
                key_pem.encode("ascii"), password=None
            )
        except Exception as exc:
            raise HostIdentityError(
                "Host identity certificate or private key is corrupt"
            ) from exc
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise HostIdentityError("Host identity private key is not EC")
        try:
            cert_pub = cert.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            key_pub = key.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        except Exception as exc:
            raise HostIdentityError(
                "Host identity public key cannot be encoded"
            ) from exc
        if not hmac.compare_digest(cert_pub, key_pub):
            raise HostIdentityError(
                "Host identity certificate does not match its private key"
            )
        self._cert = cert
        self._key = key
        self.cert_der: bytes = cert.public_bytes(serialization.Encoding.DER)
        self.spki_der: bytes = cert_pub
        self.host_id: str = hashlib.sha256(cert_pub).hexdigest()

    @property
    def spki_sha256(self) -> str:
        return self.host_id

    def bundle_json(self) -> str:
        return json.dumps(
            {
                "version": HOST_IDENTITY_BUNDLE_VERSION,
                "cert_pem": self.cert_pem,
                "key_pem": self.key_pem,
            },
            sort_keys=True,
        )

    @contextmanager
    def materialize_ssl_files(self) -> Iterator[tuple[str, str]]:
        """Write cert/key PEM files into a private temp dir for the listener.

        Yields ``(certfile, keyfile)`` as strings, suitable for
        ``ssl_certfile``/``ssl_keyfile``.  The directory and files are removed
        on exit (cleanup errors are ignored).  Never logs key material.
        """
        tmpdir = tempfile.mkdtemp(prefix="voxnote-host-tls-")
        try:
            try:
                os.chmod(tmpdir, 0o700)
            except Exception:
                pass
            cert_path = Path(tmpdir) / "cert.pem"
            key_path = Path(tmpdir) / "key.pem"
            _write_secret_file(cert_path, self.cert_pem.encode("utf-8"))
            _write_secret_file(key_path, self.key_pem.encode("utf-8"))
            yield str(cert_path), str(key_path)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


def _write_secret_file(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=True) as handle:
            handle.write(data)
            handle.flush()
    except Exception:
        try:
            os.close(fd)
        except Exception:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def generate_host_identity() -> HostIdentity:
    """Generate a fresh ECDSA P-256 key + self-signed X.509 v3 certificate."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    not_before = now - timedelta(days=CERT_BACKDATE_DAYS)
    not_after = now + timedelta(days=CERT_VALIDITY_DAYS)
    serial = secrets.randbits(128) or 1
    subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, CERT_COMMON_NAME)]
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(serial)
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName(CERT_SAN_DNS),
                    x509.IPAddress(ipaddress.IPv4Address(CERT_SAN_IP)),
                ]
            ),
            critical=False,
        )
        .add_extension(
            x509.BasicConstraints(ca=False, path_length=None), critical=True
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    return HostIdentity(cert_pem=cert_pem, key_pem=key_pem)


def _identity_from_bundle_text(text: str) -> HostIdentity:
    try:
        raw = json.loads(text)
    except Exception as exc:
        raise HostIdentityError(
            "Host identity file is corrupt (invalid JSON)"
        ) from exc
    if not isinstance(raw, dict):
        raise HostIdentityError("Host identity file is corrupt (not an object)")
    if raw.get("version") != HOST_IDENTITY_BUNDLE_VERSION:
        raise HostIdentityError(
            "Host identity file has an unsupported bundle version"
        )
    cert_pem = raw.get("cert_pem")
    key_pem = raw.get("key_pem")
    if not isinstance(cert_pem, str) or not isinstance(key_pem, str):
        raise HostIdentityError("Host identity file is incomplete")
    return HostIdentity(cert_pem=cert_pem, key_pem=key_pem)


def _encode_identity_bytes(identity: HostIdentity) -> bytes:
    bundle = identity.bundle_json().encode("utf-8")
    if os.name == "nt":
        return _dpapi_protect(bundle)
    return bundle


def _decode_identity_bytes(data: bytes) -> HostIdentity:
    if not data:
        raise HostIdentityError("Host identity file is empty")
    if os.name == "nt":
        plaintext = _dpapi_unprotect(data)
        try:
            text = plaintext.decode("utf-8")
        except Exception as exc:
            raise HostIdentityError(
                "Host identity payload is corrupt (invalid UTF-8)"
            ) from exc
        return _identity_from_bundle_text(text)
    try:
        text = data.decode("utf-8")
    except Exception as exc:
        raise HostIdentityError(
            "Host identity file is corrupt (invalid UTF-8)"
        ) from exc
    return _identity_from_bundle_text(text)


def _read_identity_file(path: Path) -> Optional[HostIdentity]:
    """Read ``path``; return None only when it does not exist."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise HostIdentityError(
            f"Cannot read host identity file {path}: {exc}"
        ) from exc
    return _decode_identity_bytes(data)


def _apply_windows_acl(path: Path) -> None:
    """Best-effort user-only ACL on Windows via ``icacls``."""
    if os.name != "nt":
        return
    user = os.environ.get("USERNAME") or ""
    if not user:
        try:
            user = getpass.getuser()
        except Exception:
            user = ""
    if not user:
        logger.warning(
            "Could not determine current Windows user; host identity ACL not tightened"
        )
        return
    try:
        result = subprocess.run(
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"{user}:F",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if result.returncode != 0:
            logger.warning(
                "Best-effort ACL tightening of host identity failed (icacls exit %s)",
                result.returncode,
            )
    except Exception as exc:
        logger.warning(
            "Best-effort ACL tightening of host identity failed: %s", exc
        )


def _atomic_create_file(path: Path, data: bytes) -> None:
    """Create ``path`` atomically without overwriting an existing file.

    Raises ``FileExistsError`` if the target already exists.
    """
    parent = path.parent
    parent_existed = parent.exists()
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HostIdentityError(
            f"Cannot create host identity directory {parent}: {exc}"
        ) from exc
    if os.name != "nt" and not parent_existed:
        try:
            os.chmod(parent, 0o700)
        except Exception:
            pass

    tmp_name = f".{path.name}.{secrets.token_hex(8)}.tmp"
    tmp_path = parent / tmp_name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        fd = os.open(tmp_path, flags, 0o600)
        with os.fdopen(fd, "wb", closefd=True) as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_path, 0o600)
        except Exception:
            pass
        if os.name == "nt":
            # On Windows os.rename() refuses to overwrite an existing target.
            os.rename(tmp_path, path)
            _apply_windows_acl(path)
        else:
            try:
                os.link(tmp_path, path)
            except FileExistsError:
                raise
            except OSError:
                # Filesystems without hard links: exclusive create directly.
                direct_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                dfd = os.open(path, direct_flags, 0o600)
                with os.fdopen(dfd, "wb", closefd=True) as handle:
                    handle.write(data)
                    handle.flush()
                try:
                    os.chmod(path, 0o600)
                except Exception:
                    pass
    except FileExistsError:
        raise
    except HostIdentityError:
        raise
    except Exception as exc:
        raise HostIdentityError(
            f"Cannot create host identity file {path}: {exc}"
        ) from exc
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass


def ensure_identity(path: Optional[Path] = None) -> HostIdentity:
    """Load the identity at ``path`` or create it on first run.

    A corrupt/undecryptable/partial file raises :class:`HostIdentityError`
    and is never overwritten.
    """
    target = Path(path) if path is not None else resolve_identity_path()
    existing = _read_identity_file(target)
    if existing is not None:
        return existing

    identity = generate_host_identity()
    payload = _encode_identity_bytes(identity)
    try:
        _atomic_create_file(target, payload)
    except FileExistsError:
        # Lost a creation race: load the winner; never overwrite.
        existing = _read_identity_file(target)
        if existing is None:
            raise HostIdentityError(
                "Host identity disappeared while creating it"
            )
        return existing
    return identity


_identity_cache_lock = threading.Lock()
_identity_cache: dict[str, HostIdentity] = {}


def get_identity() -> HostIdentity:
    """Return the host identity for the currently resolved path.

    The environment is resolved on every call (so tests can point
    ``SRS_HOST_IDENTITY_PATH`` at a tmp file); results are cached per path.
    """
    path = resolve_identity_path()
    key = str(path)
    with _identity_cache_lock:
        cached = _identity_cache.get(key)
        if cached is not None:
            return cached
        identity = ensure_identity(path)
        _identity_cache[key] = identity
        return identity


def reset_identity_cache() -> None:
    """Clear the in-process identity cache (tests only)."""
    with _identity_cache_lock:
        _identity_cache.clear()


__all__ = [
    "HostIdentity",
    "HostIdentityError",
    "IDENTITY_PATH_ENV",
    "generate_host_identity",
    "ensure_identity",
    "get_identity",
    "reset_identity_cache",
    "resolve_identity_path",
]
