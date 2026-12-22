"""Tests for the stable host identity (src/host_identity.py)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from src import host_identity
from src.host_identity import (
    HostIdentity,
    HostIdentityError,
    ensure_identity,
    get_identity,
    reset_identity_cache,
)


@pytest.fixture(autouse=True)
def _isolated_identity(tmp_path, monkeypatch):
    path = tmp_path / "identity" / "host_identity.bin"
    monkeypatch.setenv("SRS_HOST_IDENTITY_PATH", str(path))
    reset_identity_cache()
    yield path
    reset_identity_cache()


class TestHostIdentityCreation:
    def test_create_load_stable_host_id_and_spki(self, _isolated_identity):
        path = _isolated_identity
        assert not path.exists()
        first = get_identity()
        assert path.exists()
        raw = path.read_bytes()

        reset_identity_cache()
        second = get_identity()
        assert second.host_id == first.host_id
        assert second.cert_der == first.cert_der
        assert second.spki_der == first.spki_der
        assert path.read_bytes() == raw

        assert len(first.host_id) == 64
        assert first.host_id == first.host_id.lower()
        assert first.spki_sha256 == first.host_id
        assert first.host_id == hashlib.sha256(first.spki_der).hexdigest()

    def test_certificate_properties(self, _isolated_identity):
        identity = get_identity()
        cert = x509.load_pem_x509_certificate(identity.cert_pem.encode("ascii"))
        key = serialization.load_pem_private_key(
            identity.key_pem.encode("ascii"), password=None
        )
        assert isinstance(key, ec.EllipticCurvePrivateKey)
        assert isinstance(key.curve, ec.SECP256R1)

        cn = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        assert [a.value for a in cn] == ["VoxNote Host"]
        assert [a.value for a in cert.issuer.get_attributes_for_oid(NameOID.COMMON_NAME)] == [
            "VoxNote Host"
        ]

        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        assert san.get_values_for_type(x509.DNSName) == ["voxnote-host"]
        assert [
            str(ip) for ip in san.get_values_for_type(x509.IPAddress)
        ] == ["127.0.0.1"]

        now = datetime.now(timezone.utc)
        not_before = cert.not_valid_before_utc
        not_after = cert.not_valid_after_utc
        age = now - not_before
        assert 20 * 3600 < age.total_seconds() < 30 * 3600  # ~1 day backdated
        validity_days = (not_after - not_before).days
        assert 3640 <= validity_days <= 3660  # 10 years (+ backdate)
        serial = cert.serial_number
        assert 0 < serial.bit_length() <= 128

        spki = cert.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        assert spki == identity.spki_der

    def test_env_override_is_respected(self, tmp_path, monkeypatch):
        other = tmp_path / "override" / "id.bin"
        monkeypatch.setenv("SRS_HOST_IDENTITY_PATH", str(other))
        reset_identity_cache()
        identity = get_identity()
        assert other.exists()
        assert identity.cert_pem.startswith("-----BEGIN CERTIFICATE-----")
        assert identity.host_id == hashlib.sha256(identity.spki_der).hexdigest()


class TestHostIdentityPersistenceSafety:
    def test_atomic_create_never_overwrites(self, tmp_path):
        path = tmp_path / "store" / "identity.bin"
        host_identity._atomic_create_file(path, b"first")
        assert path.read_bytes() == b"first"
        with pytest.raises(FileExistsError):
            host_identity._atomic_create_file(path, b"second")
        assert path.read_bytes() == b"first"
        leftovers = [p for p in path.parent.iterdir() if p.name.endswith(".tmp")]
        assert leftovers == []

    def test_corrupt_file_fails_closed_and_is_not_overwritten(
        self, _isolated_identity
    ):
        path = _isolated_identity
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"definitely not a valid identity")
        before = path.read_bytes()
        with pytest.raises(HostIdentityError):
            get_identity()
        assert path.read_bytes() == before

        reset_identity_cache()
        with pytest.raises(HostIdentityError):
            ensure_identity(path)
        assert path.read_bytes() == before

    def test_partial_bundle_fails_closed(self, _isolated_identity):
        path = _isolated_identity
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = json.dumps(
            {"version": 1, "cert_pem": "-----BEGIN CERTIFICATE-----", "key_pem": ""}
        ).encode("utf-8")
        payload = (
            host_identity._dpapi_protect(partial)
            if os.name == "nt"
            else partial
        )
        path.write_bytes(payload)
        with pytest.raises(HostIdentityError):
            ensure_identity(path)
        assert path.read_bytes() == payload

    def test_empty_file_fails_closed(self, _isolated_identity):
        path = _isolated_identity
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        with pytest.raises(HostIdentityError):
            ensure_identity(path)
        assert path.read_bytes() == b""

    def test_wrong_bundle_version_fails_closed(self, _isolated_identity):
        path = _isolated_identity
        path.parent.mkdir(parents=True, exist_ok=True)
        bundle = json.dumps(
            {"version": 99, "cert_pem": "x", "key_pem": "y"}
        ).encode("utf-8")
        payload = (
            host_identity._dpapi_protect(bundle)
            if os.name == "nt"
            else bundle
        )
        path.write_bytes(payload)
        with pytest.raises(HostIdentityError):
            ensure_identity(path)

    @pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI only")
    def test_windows_dpapi_roundtrip(self, _isolated_identity):
        try:
            ciphertext = host_identity._dpapi_protect(b"secret plaintext")
            plaintext = host_identity._dpapi_unprotect(ciphertext)
        except HostIdentityError as exc:
            pytest.skip(f"crypt32 DPAPI unavailable: {exc}")
        assert plaintext == b"secret plaintext"
        assert ciphertext != b"secret plaintext"

        path = _isolated_identity
        identity = get_identity()
        raw = path.read_bytes()
        assert b"cert_pem" not in raw
        assert b"BEGIN PRIVATE KEY" not in raw
        assert identity.key_pem.encode("ascii") not in raw
        reset_identity_cache()
        assert get_identity().host_id == identity.host_id

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permissions only")
    def test_posix_file_dir_permissions(self, tmp_path, monkeypatch):
        path = tmp_path / "private_dir" / "host_identity.json"
        monkeypatch.setenv("SRS_HOST_IDENTITY_PATH", str(path))
        reset_identity_cache()
        get_identity()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


class TestMaterializeSslFiles:
    def test_files_exist_during_context_and_removed_after(self, _isolated_identity):
        identity = get_identity()
        with identity.materialize_ssl_files() as (certfile, keyfile):
            cert_path = Path(certfile)
            key_path = Path(keyfile)
            assert cert_path.is_file()
            assert key_path.is_file()
            assert cert_path.read_text(encoding="ascii") == identity.cert_pem
            assert key_path.read_text(encoding="ascii") == identity.key_pem
            assert cert_path.parent == key_path.parent
            if os.name != "nt":
                assert stat.S_IMODE(cert_path.stat().st_mode) == 0o600
                assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
                assert stat.S_IMODE(cert_path.parent.stat().st_mode) == 0o700
            tempdir = cert_path.parent
        assert not cert_path.exists()
        assert not key_path.exists()
        assert not tempdir.exists()

    def test_cleanup_on_exception(self, _isolated_identity):
        identity = get_identity()
        captured = {}
        with pytest.raises(RuntimeError):
            with identity.materialize_ssl_files() as (certfile, keyfile):
                captured["cert"] = Path(certfile)
                captured["key"] = Path(keyfile)
                raise RuntimeError("boom")
        assert not captured["cert"].exists()
        assert not captured["key"].exists()
        assert not captured["cert"].parent.exists()

    def test_never_logs_key_material(self, _isolated_identity, caplog):
        with caplog.at_level(logging.DEBUG):
            identity = get_identity()
            with identity.materialize_ssl_files() as (certfile, keyfile):
                assert Path(certfile).exists()
        assert "BEGIN PRIVATE KEY" not in caplog.text
        assert "BEGIN CERTIFICATE" not in caplog.text


class TestHostIdentityObjectValidation:
    def test_mismatched_key_and_cert_rejected(self, _isolated_identity):
        first = get_identity()
        second = host_identity.generate_host_identity()
        with pytest.raises(HostIdentityError):
            HostIdentity(cert_pem=first.cert_pem, key_pem=second.key_pem)

    def test_corrupt_pem_rejected(self):
        with pytest.raises(HostIdentityError):
            HostIdentity(cert_pem="not a cert", key_pem="not a key")
