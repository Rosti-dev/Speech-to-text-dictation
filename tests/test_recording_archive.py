"""Tests for src.recording_archive."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from src import recording_archive as ra
from src.user_prefs import ArchivePrefs, UserPrefs


def _set_prefs(monkeypatch, *, enabled=True, retention_days=90, max_total_mb=5120):
    prefs = UserPrefs(
        archive=ArchivePrefs(
            enabled=enabled,
            retention_days=retention_days,
            max_total_mb=max_total_mb,
        )
    )
    monkeypatch.setattr(ra, "load_user_prefs", lambda *a, **k: prefs)
    return prefs


def _touch_old(path: Path, days_ago: float) -> None:
    ts = time.time() - days_ago * 86400.0
    os.utime(path, (ts, ts))


def _sidecar_for(path: Path) -> Path:
    return path.with_suffix(".json")


def _write_rec(directory: Path, stem: str, *, audio_bytes: bytes = b"AUDIO", days_ago=0.0):
    directory.mkdir(parents=True, exist_ok=True)
    audio = directory / f"{stem}.wav"
    sidecar = directory / f"{stem}.json"
    audio.write_bytes(audio_bytes)
    sidecar.write_text(json.dumps({"source": "test"}), encoding="utf-8")
    if days_ago:
        _touch_old(audio, days_ago)
    return audio, sidecar


# ---------------- isolation / defaults ----------------

def test_conftest_isolates_archive_dir(tmp_path):
    archive_dir = ra.get_archive_dir()
    assert archive_dir == tmp_path / "recordings"
    assert archive_dir != ra.PROJECT_ROOT / "recordings"


def test_accessors_and_disabled_noop(tmp_path, monkeypatch):
    _set_prefs(monkeypatch, enabled=False)
    assert ra.archive_enabled() is False

    audio = np.ones(160, dtype=np.float32) * 0.1
    assert ra.archive_samples(audio, 16000, source="mic", model="m") is None
    assert (
        ra.archive_upload(
            original_bytes=b"123", filename="a.wav", model="m"
        )
        is None
    )
    assert not (tmp_path / "recordings").exists()


def test_archive_enabled_false_on_errors(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(ra, "load_user_prefs", _boom)
    assert ra.archive_enabled() is False

    monkeypatch.setattr(
        ra, "load_user_prefs", lambda *a, **k: SimpleNamespace(archive=None)
    )
    assert ra.archive_enabled() is False

    monkeypatch.setattr(
        ra,
        "load_user_prefs",
        lambda *a, **k: SimpleNamespace(
            archive=SimpleNamespace(enabled=True, retention_days=999, max_total_mb=-1)
        ),
    )
    assert ra.archive_enabled() is True


# ---------------- archive_samples ----------------

def test_archive_samples_wav_roundtrip_and_sidecar(monkeypatch, tmp_path):
    _set_prefs(monkeypatch)
    rate = 16000
    t = np.arange(rate // 2, dtype=np.float32) / rate
    signal = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)

    path = ra.archive_samples(
        signal,
        rate,
        source="mic",
        model="whisper-large-v3",
        request_id="req-123",
        filename="original.wav",
    )
    assert path is not None
    assert path.parent == tmp_path / "recordings"
    assert re.match(
        r"^rec_\d{8}-\d{6}-\d{3}_mic_whisper-large-v3_[0-9a-f]{8}\.wav$",
        path.name,
    )

    data, sr = sf.read(str(path), dtype="float32")
    assert sr == rate
    assert len(data) == len(signal)
    # PCM16 quantization tolerance.
    assert np.max(np.abs(data - signal)) < 1e-3

    sidecar = path.with_suffix(".json")
    assert sidecar.exists()
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    assert set(payload) == {
        "timestamp",
        "source",
        "model",
        "sample_rate",
        "duration_seconds",
        "request_id",
        "original_filename",
    }
    assert "transcript" not in payload
    assert payload["timestamp"].endswith("Z")
    assert payload["source"] == "mic"
    assert payload["model"] == "whisper-large-v3"
    assert payload["sample_rate"] == rate
    assert abs(payload["duration_seconds"] - 0.5) < 0.01
    assert payload["request_id"] == "req-123"
    assert payload["original_filename"] == "original.wav"

    # No temp files left behind.
    assert list((tmp_path / "recordings").glob(".archive-*")) == []


def test_archive_samples_honors_sample_rate(monkeypatch, tmp_path):
    _set_prefs(monkeypatch)
    signal = np.zeros(800, dtype=np.float32)
    path = ra.archive_samples(signal, 8000, source="system", model="m")
    assert path is not None
    _data, sr = sf.read(str(path))
    assert sr == 8000
    payload = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert payload["sample_rate"] == 8000
    assert abs(payload["duration_seconds"] - 0.1) < 1e-6


def test_archive_samples_flattens_2d(monkeypatch):
    _set_prefs(monkeypatch)
    signal2d = np.full((120, 2), 0.25, dtype=np.float32)
    path = ra.archive_samples(signal2d, 16000, source="mic", model="m")
    assert path is not None
    data, _sr = sf.read(str(path), dtype="float32")
    assert data.ndim == 1
    assert len(data) == 240
    assert np.allclose(data, 0.25, atol=1e-3)


def test_archive_samples_empty_is_noop(monkeypatch, tmp_path):
    _set_prefs(monkeypatch)
    assert ra.archive_samples(np.array([], dtype=np.float32), 16000, source="mic", model="m") is None
    assert ra.archive_samples(np.zeros((0, 2), dtype=np.float32), 16000, source="mic", model="m") is None
    assert not (tmp_path / "recordings").exists()


def test_archive_samples_sanitizes_tokens(monkeypatch):
    _set_prefs(monkeypatch)
    path = ra.archive_samples(
        np.zeros(10, dtype=np.float32),
        16000,
        source="mic/system",
        model="my model/v1..",
        request_id="r",
    )
    assert path is not None
    assert path.parent.name == "recordings"
    assert path.name.startswith("rec_")
    assert "mic_system" in path.name
    assert "my_model_v1" in path.name
    assert "system/" not in path.name
    # Sidecar keeps the raw values.
    payload = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert payload["source"] == "mic/system"
    assert payload["model"] == "my model/v1.."


# ---------------- archive_upload ----------------

def test_archive_upload_bytes_extension_and_sidecar(monkeypatch):
    _set_prefs(monkeypatch)
    data = b"OggS-fake-payload"
    path = ra.archive_upload(
        original_bytes=data,
        filename="Voice Note.OGG",
        source="remote",
        model="whisper-small",
        request_id="req-9",
    )
    assert path is not None
    assert path.suffix == ".ogg"
    assert re.match(
        r"^rec_\d{8}-\d{6}-\d{3}_remote_whisper-small_[0-9a-f]{8}\.ogg$",
        path.name,
    )
    assert path.read_bytes() == data

    payload = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert payload["source"] == "remote"
    assert payload["model"] == "whisper-small"
    assert payload["request_id"] == "req-9"
    assert payload["original_filename"] == "Voice Note.OGG"
    assert payload["sample_rate"] is None
    assert payload["duration_seconds"] is None
    assert "transcript" not in payload


def test_archive_upload_unknown_extension_becomes_bin(monkeypatch):
    _set_prefs(monkeypatch)
    path = ra.archive_upload(
        original_bytes=b"data", filename="weird.xyz", model="m"
    )
    assert path is not None
    assert path.suffix == ".bin"
    payload = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert payload["original_filename"] == "weird.xyz"


def test_archive_upload_from_path_stream_copy_and_fresh_mtime(
    monkeypatch, tmp_path
):
    _set_prefs(monkeypatch)
    src = tmp_path / "old_recording.flac"
    data = b"fLaC" + b"\x00" * 1000
    src.write_bytes(data)
    old_ts = time.time() - 5 * 365 * 86400.0
    os.utime(src, (old_ts, old_ts))

    path = ra.archive_upload(
        original_path=src,
        filename="uploaded.WAV",
        source="upload",
        model="m",
        request_id="req-path",
    )
    assert path is not None
    assert path.suffix == ".wav"
    assert path.read_bytes() == data
    fresh_mtime = path.stat().st_mtime
    assert abs(fresh_mtime - time.time()) < 120
    assert abs(fresh_mtime - old_ts) > 86400
    payload = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert payload["original_filename"] == "uploaded.WAV"
    assert payload["source"] == "upload"

    # Without filename, the source path's known extension/name is used.
    src2 = tmp_path / "song.mp3"
    src2.write_bytes(b"ID3")
    path2 = ra.archive_upload(original_path=src2, model="m")
    assert path2 is not None
    assert path2.suffix == ".mp3"
    payload2 = json.loads(path2.with_suffix(".json").read_text(encoding="utf-8"))
    assert payload2["original_filename"] == "song.mp3"
    assert payload2["source"] == "remote"


def test_archive_upload_no_payload_or_missing_path(monkeypatch, tmp_path):
    _set_prefs(monkeypatch)
    assert ra.archive_upload(model="m") is None
    assert ra.archive_upload(original_bytes=b"", model="m") is None
    assert ra.archive_upload(original_path=tmp_path / "missing.wav", model="m") is None
    assert not (tmp_path / "recordings").exists()


# ---------------- prune_archive ----------------

def test_prune_age_deletes_audio_and_sidecar(monkeypatch, tmp_path):
    _set_prefs(monkeypatch)
    directory = tmp_path / "archive"
    old_audio, old_sidecar = _write_rec(directory, "rec_old", days_ago=100)
    new_audio, new_sidecar = _write_rec(directory, "rec_new", days_ago=1)

    stats = ra.prune_archive(directory, retention_days=90, max_total_mb=5120)
    assert not old_audio.exists()
    assert not old_sidecar.exists()
    assert new_audio.exists()
    assert new_sidecar.exists()
    assert stats["deleted_age"] == 1
    assert stats["deleted_size"] == 0
    assert stats["deleted_orphans"] == 0
    assert stats["kept_count"] == 1
    assert stats["total_bytes"] == new_audio.stat().st_size + new_sidecar.stat().st_size


def test_prune_size_deletes_oldest_first(monkeypatch, tmp_path):
    _set_prefs(monkeypatch)
    directory = tmp_path / "archive"
    payload = b"\x00" * (400 * 1024)  # 400 KiB each
    oldest_a, oldest_s = _write_rec(directory, "rec_a", audio_bytes=payload, days_ago=3)
    middle_a, middle_s = _write_rec(directory, "rec_b", audio_bytes=payload, days_ago=2)
    newest_a, newest_s = _write_rec(directory, "rec_c", audio_bytes=payload, days_ago=1)

    # 3 * ~400 KiB > 1 MiB cap; deleting the oldest brings it under.
    stats = ra.prune_archive(directory, retention_days=90, max_total_mb=1)
    assert not oldest_a.exists()
    assert not oldest_s.exists()
    assert middle_a.exists() and middle_s.exists()
    assert newest_a.exists() and newest_s.exists()
    assert stats["deleted_age"] == 0
    assert stats["deleted_size"] == 1
    assert stats["kept_count"] == 2
    expected = sum(
        p.stat().st_size for p in (middle_a, middle_s, newest_a, newest_s)
    )
    assert stats["total_bytes"] == expected


def test_prune_keeps_newest_even_if_alone_over_cap(monkeypatch, tmp_path, caplog):
    _set_prefs(monkeypatch)
    directory = tmp_path / "archive"
    big = b"\x00" * (1200 * 1024)  # 1.2 MiB > 1 MiB cap
    audio, sidecar = _write_rec(directory, "rec_only", audio_bytes=big, days_ago=1)

    with caplog.at_level("WARNING", logger="recording_archive"):
        stats = ra.prune_archive(directory, retention_days=90, max_total_mb=1)
    assert audio.exists()
    assert sidecar.exists()
    assert stats["deleted_size"] == 0
    assert stats["kept_count"] == 1
    assert stats["total_bytes"] == audio.stat().st_size + sidecar.stat().st_size
    assert any("keeping newest" in rec.message.lower() for rec in caplog.records)

    # With an older over-cap recording too, only the older one goes.
    older_a, older_s = _write_rec(
        directory, "rec_older", audio_bytes=big, days_ago=5
    )
    stats2 = ra.prune_archive(directory, retention_days=90, max_total_mb=1)
    assert not older_a.exists()
    assert not older_s.exists()
    assert audio.exists()
    assert stats2["deleted_size"] == 1
    assert stats2["kept_count"] == 1


def test_prune_orphan_sidecars(monkeypatch, tmp_path):
    _set_prefs(monkeypatch)
    directory = tmp_path / "archive"
    audio, sidecar = _write_rec(directory, "rec_ok", days_ago=1)
    orphan = directory / "rec_gone.json"
    orphan.write_text("{}", encoding="utf-8")
    other = directory / "other.json"
    other.write_text("{}", encoding="utf-8")

    stats = ra.prune_archive(directory, retention_days=90, max_total_mb=5120)
    assert not orphan.exists()
    assert audio.exists() and sidecar.exists()
    assert other.exists()
    assert stats["deleted_orphans"] == 1
    assert stats["deleted_age"] == 0


def test_prune_only_touches_top_level_rec_regular_files(monkeypatch, tmp_path):
    _set_prefs(monkeypatch)
    directory = tmp_path / "archive"
    directory.mkdir()
    old_ts = time.time() - 400 * 86400.0

    # Non-rec files (even old/JSON) are never touched.
    other_wav = directory / "other.wav"
    other_wav.write_bytes(b"other")
    _touch_old(other_wav, 400)
    other_json = directory / "metadata.json"
    other_json.write_text("{}", encoding="utf-8")
    _touch_old(other_json, 400)

    # Temp files are not matched by the rec_* rule.
    temp = directory / ".archive-1234.tmp"
    temp.write_bytes(b"tmp")
    _touch_old(temp, 400)

    # Nested recordings under a directory are not managed.
    subdir = directory / "rec_folder"
    subdir.mkdir()
    nested = subdir / "rec_nested.wav"
    nested.write_bytes(b"nested")
    _touch_old(nested, 400)

    # A directory whose name starts with rec_ is not a regular file.
    rec_like_dir = directory / "rec_dir.json"
    rec_like_dir.mkdir()

    # Symlink named rec_* must not be followed/deleted (if supported).
    symlink_path = directory / "rec_link.wav"
    symlink_created = False
    try:
        os.symlink(other_wav, symlink_path)
        symlink_created = True
    except (OSError, NotImplementedError):
        pass

    # One genuinely old managed recording to prove prune ran.
    rec_old_a, rec_old_s = _write_rec(directory, "rec_old", days_ago=400)

    stats = ra.prune_archive(directory, retention_days=90, max_total_mb=5120)
    assert not rec_old_a.exists()
    assert not rec_old_s.exists()
    assert other_wav.exists()
    assert other_json.exists()
    assert temp.exists()
    assert nested.exists()
    assert rec_like_dir.is_dir()
    assert stats["deleted_age"] == 1
    if symlink_created:
        assert symlink_path.is_symlink()
        assert other_wav.exists()


def test_prune_missing_directory_returns_zeros(monkeypatch, tmp_path):
    _set_prefs(monkeypatch)
    stats = ra.prune_archive(tmp_path / "does-not-exist")
    assert stats == {
        "deleted_age": 0,
        "deleted_size": 0,
        "deleted_orphans": 0,
        "kept_count": 0,
        "total_bytes": 0,
    }


def test_prune_reads_defaults_from_prefs(monkeypatch, tmp_path):
    _set_prefs(monkeypatch, enabled=True, retention_days=30, max_total_mb=5120)
    directory = tmp_path / "archive"
    older, _ = _write_rec(directory, "rec_45d", days_ago=45)
    recent, _ = _write_rec(directory, "rec_10d", days_ago=10)

    stats = ra.prune_archive(directory)
    assert not older.exists()
    assert recent.exists()
    assert stats["deleted_age"] == 1

    # If prefs fail to load, hardcoded defaults (90/5120) apply.
    def _boom(*a, **k):
        raise RuntimeError("prefs unavailable")

    monkeypatch.setattr(ra, "load_user_prefs", _boom)
    mid, _ = _write_rec(directory, "rec_60d", days_ago=60)
    stats2 = ra.prune_archive(directory)
    assert mid.exists()
    assert stats2["deleted_age"] == 0


# ---------------- prune_archive_if_enabled ----------------

def test_prune_archive_if_enabled_disabled_skips(monkeypatch, tmp_path):
    _set_prefs(monkeypatch, enabled=False, retention_days=30)
    directory = tmp_path / "archive"
    old_audio, old_sidecar = _write_rec(directory, "rec_old", days_ago=100)

    assert ra.prune_archive_if_enabled() == {}
    assert ra.prune_archive_if_enabled(directory) == {}
    assert old_audio.exists() and old_sidecar.exists()


def test_prune_archive_if_enabled_runs_when_enabled(monkeypatch, tmp_path):
    _set_prefs(monkeypatch, enabled=True, retention_days=30)
    old_audio, old_sidecar = _write_rec(
        tmp_path / "recordings", "rec_old", days_ago=100
    )
    stats = ra.prune_archive_if_enabled()
    assert stats["deleted_age"] == 1
    assert not old_audio.exists()
    assert not old_sidecar.exists()


# ---------------- archive_usage ----------------

def test_archive_usage(monkeypatch, tmp_path):
    _set_prefs(monkeypatch)
    directory = tmp_path / "archive"
    directory.mkdir()
    a1, s1 = _write_rec(directory, "rec_a", audio_bytes=b"12345")
    a2, s2 = _write_rec(directory, "rec_b", audio_bytes=b"1234567")
    (directory / "nonrec.wav").write_bytes(b"ignored")
    (directory / ".archive-x.tmp").write_bytes(b"ignored")
    (directory / "rec_dir").mkdir()

    count, total = ra.archive_usage(directory)
    assert count == 2
    assert total == len(b"12345") + len(b"1234567")

    assert ra.archive_usage(tmp_path / "missing") == (0, 0)
    # Default directory resolves to ARCHIVE_DIR (isolated by conftest).
    assert ra.archive_usage() == (0, 0)


# ---------------- error tolerance ----------------

def test_archive_samples_errors_do_not_raise(monkeypatch, tmp_path):
    _set_prefs(monkeypatch)
    orig_write = ra.sf.write

    def _boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(ra.sf, "write", _boom)
    assert ra.archive_samples(np.ones(10, dtype=np.float32), 16000, source="mic", model="m") is None

    # No temp leftovers from the failed write.
    recordings = tmp_path / "recordings"
    if recordings.exists():
        assert list(recordings.glob(".archive-*")) == []

    # Bad sample rate is a no-op.
    monkeypatch.setattr(ra.sf, "write", orig_write)
    assert ra.archive_samples(np.ones(10, dtype=np.float32), 0, source="mic", model="m") is None
    assert ra.archive_samples(np.ones(10, dtype=np.float32), "bad", source="mic", model="m") is None


def test_archive_upload_errors_do_not_raise(monkeypatch, tmp_path):
    _set_prefs(monkeypatch)
    orig_copy = ra.shutil.copyfile

    def _boom(*a, **k):
        raise OSError("copy failed")

    monkeypatch.setattr(ra.shutil, "copyfile", _boom)
    src = tmp_path / "in.wav"
    src.write_bytes(b"data")
    assert ra.archive_upload(original_path=src, model="m") is None
    recordings = tmp_path / "recordings"
    if recordings.exists():
        assert list(recordings.glob(".archive-*")) == []

    # load_user_prefs raising during upload also returns None safely.
    monkeypatch.setattr(ra.shutil, "copyfile", orig_copy)

    def _prefs_boom(*a, **k):
        raise RuntimeError("prefs boom")

    monkeypatch.setattr(ra, "load_user_prefs", _prefs_boom)
    assert ra.archive_upload(original_bytes=b"x", filename="a.wav", model="m") is None
    assert ra.prune_archive_if_enabled(tmp_path) == {}


# ---------------- concurrency smoke ----------------

def test_concurrent_archive_and_prune_smoke(monkeypatch, tmp_path):
    _set_prefs(monkeypatch, enabled=True, retention_days=30, max_total_mb=1024)
    directory = tmp_path / "recordings"
    errors: list[Exception] = []
    created: list[Path] = []
    created_lock = threading.Lock()
    stop = threading.Event()

    def writer(i: int) -> None:
        try:
            for j in range(10):
                if j % 2 == 0:
                    p = ra.archive_samples(
                        np.full(64, 0.1, dtype=np.float32),
                        16000,
                        source="mic",
                        model=f"m{i}",
                        request_id=f"{i}-{j}",
                    )
                else:
                    p = ra.archive_upload(
                        original_bytes=b"x" * 32,
                        filename="a.wav",
                        source="remote",
                        model=f"m{i}",
                    )
                if p is not None:
                    with created_lock:
                        created.append(p)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def pruner() -> None:
        try:
            while not stop.is_set():
                ra.prune_archive(directory)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    prune_thread = threading.Thread(target=pruner)
    prune_thread.start()
    writers = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for t in writers:
        t.start()
    for t in writers:
        t.join(timeout=20)
    stop.set()
    prune_thread.join(timeout=20)

    assert not errors
    assert len(created) == 40
    assert all(p.exists() for p in created)
    assert all(p.with_suffix(".json").exists() for p in created)
    # All temp files were atomically replaced.
    assert list(directory.glob(".archive-*")) == []
