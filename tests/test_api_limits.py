"""Upload handling for long recordings.

The old hard 50 MiB / 30 min caps rejected legitimate long batch
dictations from a PC client. Uploads now spill to disk past a threshold
and are transcribed in 30-minute windows; the built-in ceilings are
2 GiB / 6 h and ``api_host.max_upload_mb`` / ``api_host.max_audio_minutes``
override them when set positive.
"""

from __future__ import annotations

import asyncio
import io

import numpy as np
import pytest
import soundfile as sf
from fastapi import HTTPException

from src import api_server


class _FakeUpload:
    """Minimal UploadFile stand-in for ``_read_upload_capped``."""

    def __init__(self, data: bytes, content_length=None, filename="a.wav") -> None:
        self._data = data
        self.filename = filename
        self.headers = (
            {"content-length": str(content_length)}
            if content_length is not None
            else {}
        )
        self._pos = 0

    async def read(self, size: int) -> bytes:
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk


class TestConfiguredLimits:
    def test_defaults_use_builtin_ceiling(self, monkeypatch):
        monkeypatch.setattr(api_server.config.api_host, "max_upload_mb", 0)
        monkeypatch.setattr(api_server.config.api_host, "max_audio_minutes", 0)

        assert api_server._max_upload_bytes() == api_server.MAX_UPLOAD_BYTES
        assert api_server._max_audio_seconds() == api_server.MAX_AUDIO_SECONDS
        # A 1 h recording is far below the 6 h built-in ceiling.
        api_server._enforce_audio_duration(np.zeros(16000 * 3600, dtype=np.float32))

    def test_configured_values_convert(self, monkeypatch):
        monkeypatch.setattr(api_server.config.api_host, "max_upload_mb", 2)
        monkeypatch.setattr(api_server.config.api_host, "max_audio_minutes", 1)

        assert api_server._max_upload_bytes() == 2 * 1024 * 1024
        assert api_server._max_audio_seconds() == 60

    def test_configured_values_can_raise_above_builtin_ceilings(self, monkeypatch):
        """Positive config values override the 2 GiB / 6 h defaults in
        BOTH directions -- a host may allow even larger recordings."""
        monkeypatch.setattr(api_server.config.api_host, "max_upload_mb", 4096)
        monkeypatch.setattr(api_server.config.api_host, "max_audio_minutes", 600)

        assert api_server._max_upload_bytes() == 4096 * 1024 * 1024
        assert api_server._max_upload_bytes() > api_server.MAX_UPLOAD_BYTES
        assert api_server._max_audio_seconds() == 600 * 60
        assert api_server._max_audio_seconds() > api_server.MAX_AUDIO_SECONDS

    def test_audio_over_cap_raises_413(self, monkeypatch):
        monkeypatch.setattr(api_server.config.api_host, "max_audio_minutes", 1)

        with pytest.raises(HTTPException) as exc_info:
            api_server._enforce_audio_duration(
                np.zeros(16000 * 61, dtype=np.float32)
            )

        assert exc_info.value.status_code == 413

    def test_small_upload_stays_in_memory(self, monkeypatch):
        monkeypatch.setattr(api_server.config.api_host, "max_upload_mb", 0)
        payload = b"x" * (3 * 1024 * 1024)

        data, path = asyncio.run(
            api_server._read_upload_capped(_FakeUpload(payload))
        )

        assert path is None
        assert data == payload

    def test_upload_cap_rejects_large_content_length_early(self, monkeypatch):
        monkeypatch.setattr(api_server.config.api_host, "max_upload_mb", 1)
        payload = b"x" * (2 * 1024 * 1024)

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                api_server._read_upload_capped(
                    _FakeUpload(payload, content_length=len(payload))
                )
            )

        assert exc_info.value.status_code == 413

    def test_upload_cap_rejects_missing_content_length_by_accumulation(
        self, monkeypatch
    ):
        monkeypatch.setattr(api_server.config.api_host, "max_upload_mb", 1)
        payload = b"x" * (2 * 1024 * 1024)

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(api_server._read_upload_capped(_FakeUpload(payload)))

        assert exc_info.value.status_code == 413

    def test_empty_upload_raises_400(self, monkeypatch):
        monkeypatch.setattr(api_server.config.api_host, "max_upload_mb", 0)

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(api_server._read_upload_capped(_FakeUpload(b"")))

        assert exc_info.value.status_code == 400

    def test_large_upload_spills_to_disk(self, monkeypatch, tmp_path):
        monkeypatch.setattr(api_server.config.api_host, "max_upload_mb", 0)
        monkeypatch.setattr(api_server, "SPILL_THRESHOLD_BYTES", 1024)
        payload = b"y" * 5000

        data, path = asyncio.run(
            api_server._read_upload_capped(_FakeUpload(payload))
        )

        assert data is None
        assert path is not None
        try:
            assert path.read_bytes() == payload
        finally:
            api_server._remove_file(path)


def test_make_key_accepts_spilled_path(tmp_path):
    cache = api_server.AsrDedupeCache()
    raw = b"abc"
    spilled = tmp_path / "upload.wav"
    spilled.write_bytes(raw)

    key_bytes, _ = cache.make_key("10.0.0.1", "host", None, raw)
    key_path, _ = cache.make_key("10.0.0.1", "host", None, spilled)

    assert key_bytes == key_path


def test_decode_upload_segments_from_bytes_roundtrip():
    buffer = io.BytesIO()
    samples = np.zeros(16000, dtype=np.float32)
    sf.write(buffer, samples, 16000, format="WAV")

    segments = api_server._decode_upload_segments(
        buffer.getvalue(), None, "tiny.wav"
    )

    assert len(segments) == 1
    assert len(segments[0]) == len(samples)


def test_yaml_limits_are_parsed_and_clamped(tmp_path):
    from src.config import load_config

    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "api_host:\n"
        "  max_upload_mb: 5\n"
        "  max_audio_minutes: -3\n",
        encoding="utf-8",
    )

    cfg = load_config(str(config_file))

    assert cfg.api_host.max_upload_mb == 5
    assert cfg.api_host.max_audio_minutes == 0  # clamped from -3
