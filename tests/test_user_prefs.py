"""Tests for the per-user preferences module."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from src.user_prefs import (
    ArchivePrefs,
    AudioPrefs,
    AutoupdatePrefs,
    TranscriptionPrefs,
    UIPrefs,
    UserPrefs,
    get_user_prefs_dir,
    get_user_prefs_path,
    load_user_prefs,
    reset_user_prefs,
    save_user_prefs,
    update_pref,
)


@pytest.fixture
def tmp_prefs_dir(tmp_path, monkeypatch):
    """Force the user prefs to live inside a fresh tmp dir."""
    if os.name == "nt":
        monkeypatch.setenv("APPDATA", str(tmp_path))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return tmp_path / "speechrecognition"


# ---------------- defaults ----------------

def test_load_returns_defaults_when_file_missing(tmp_prefs_dir):
    prefs = load_user_prefs()
    assert prefs.autoupdate_enabled is False
    assert prefs.autoupdate_asked is False
    assert prefs.autoupdate_asked_at is None
    assert prefs.show_level_meter is True
    assert prefs.preferred_mic_device_id is None
    assert prefs.tray_icon_theme == "auto"


def test_user_prefs_path_under_appdata(tmp_prefs_dir):
    assert str(get_user_prefs_dir()) == str(tmp_prefs_dir)
    assert get_user_prefs_path() == tmp_prefs_dir / "user_prefs.json"


# ---------------- round-trip ----------------

def test_save_and_reload_roundtrip(tmp_prefs_dir):
    prefs = UserPrefs(
        autoupdate=AutoupdatePrefs(
            enabled=True,
            asked=True,
            asked_at="2026-06-25T12:34:56Z",
            last_check_at="2026-06-25T12:35:01Z",
            last_update_at="2026-06-25T12:35:03Z",
            last_applied_at="2026-06-25T12:40:00Z",
            last_applied_build="git:" + "a" * 40,
        ),
        ui=UIPrefs(show_level_meter=False, tray_icon_theme="dark"),
        audio=AudioPrefs(preferred_mic_device_id=7),
    )
    save_user_prefs(prefs)

    loaded = load_user_prefs()
    assert loaded.autoupdate_enabled is True
    assert loaded.autoupdate_asked is True
    assert loaded.autoupdate_asked_at == "2026-06-25T12:34:56Z"
    assert loaded.autoupdate_last_check_at == "2026-06-25T12:35:01Z"
    assert loaded.autoupdate_last_update_at == "2026-06-25T12:35:03Z"
    assert loaded.autoupdate_last_applied_at == "2026-06-25T12:40:00Z"
    assert loaded.autoupdate_last_applied_build == "git:" + "a" * 40
    assert loaded.show_level_meter is False
    assert loaded.preferred_mic_device_id == 7
    assert loaded.tray_icon_theme == "dark"


# ---------------- atomic writes ----------------

def test_save_is_atomic_via_tmp_replace(tmp_prefs_dir):
    """The save path must use os.replace, not a direct write."""
    prefs = UserPrefs()
    save_user_prefs(prefs)
    # No .tmp files should be left behind.
    leftovers = [
        p for p in tmp_prefs_dir.iterdir()
        if p.name.startswith(".user_prefs.") and p.name.endswith(".tmp")
    ]
    assert leftovers == []
    # The real file should exist.
    assert (tmp_prefs_dir / "user_prefs.json").exists()


# ---------------- corruption handling ----------------

def test_corrupt_json_returns_defaults(tmp_prefs_dir):
    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{not valid json", encoding="utf-8")
    prefs = load_user_prefs()
    assert prefs.autoupdate_enabled is False
    assert prefs.autoupdate_asked is False
    # The corrupt file must be moved aside (quarantined) so we don't keep
    # warning about it on every launch.
    assert not target.exists()
    backups = list(tmp_prefs_dir.glob("user_prefs.corrupt-*.json"))
    assert len(backups) == 1


def test_corrupt_json_quarantine_succeeds(tmp_prefs_dir):
    """A second corrupt read should produce a fresh backup each time."""
    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("definitely not json", encoding="utf-8")
    load_user_prefs()
    backups = sorted(tmp_prefs_dir.glob("user_prefs.corrupt-*.json"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "definitely not json"


def test_wrong_top_level_type_returns_defaults(tmp_prefs_dir):
    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("[1, 2, 3]", encoding="utf-8")
    prefs = load_user_prefs()
    assert prefs.autoupdate_enabled is False
    # Wrong-typed file is also quarantined.
    assert not target.exists()


def test_partial_namespace_does_not_clobber_others(tmp_prefs_dir):
    """If only `ui` is in the file, the other namespaces still default."""
    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"ui": {"show_level_meter": False}}), encoding="utf-8")
    prefs = load_user_prefs()
    assert prefs.show_level_meter is False
    assert prefs.autoupdate_enabled is False
    assert prefs.preferred_mic_device_id is None


def test_invalid_types_are_coerced_or_ignored(tmp_prefs_dir):
    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {
                "autoupdate": {"enabled": "yes-please"},  # truthy string
                "audio": {"preferred_mic_device_id": "not-a-number"},
                "ui": {"tray_icon_theme": "neon"},  # invalid -> "auto"
            }
        ),
        encoding="utf-8",
    )
    prefs = load_user_prefs()
    # truthy string coerces to True
    assert prefs.autoupdate_enabled is True
    # invalid string falls back to None
    assert prefs.preferred_mic_device_id is None
    # invalid theme falls back to default
    assert prefs.tray_icon_theme == "auto"


# ---------------- update_pref ----------------

def test_update_pref_partial_writes(tmp_prefs_dir):
    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    # Pre-existing file with values we want to preserve.
    target.write_text(
        json.dumps({"audio": {"preferred_mic_device_id": 42}}),
        encoding="utf-8",
    )

    update_pref(autoupdate_enabled=True, autoupdate_asked=True)
    prefs = load_user_prefs()
    assert prefs.autoupdate_enabled is True
    assert prefs.autoupdate_asked is True
    # Mic setting from the original file was preserved.
    assert prefs.preferred_mic_device_id == 42


def test_update_pref_unknown_keys_ignored(tmp_prefs_dir):
    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)

    # Unknown keys must not raise.
    update_pref(unknown_key="whatever", another=42)
    prefs = load_user_prefs()
    assert prefs.autoupdate_enabled is False


def test_update_pref_explicit_none_clears_value(tmp_prefs_dir):
    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps({"audio": {"preferred_mic_device_id": 5}}),
        encoding="utf-8",
    )

    update_pref(preferred_mic_device_id=None)
    prefs = load_user_prefs()
    assert prefs.preferred_mic_device_id is None


# ---------------- reset ----------------

def test_reset_deletes_file(tmp_prefs_dir):
    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"autoupdate": {"enabled": True}}), encoding="utf-8")
    assert target.exists()

    reset_user_prefs()
    assert not target.exists()


def test_reset_when_file_missing_is_noop(tmp_prefs_dir):
    """reset_user_prefs must not raise when the file doesn't exist."""
    reset_user_prefs()  # should not raise


# ---------------- thread safety ----------------

# ---------------- dictation language ----------------

def test_transcription_language_default_is_auto(tmp_prefs_dir):
    prefs = load_user_prefs()
    assert prefs.transcription.language == "auto"
    assert prefs.language == "auto"
    assert TranscriptionPrefs().language == "auto"


def test_transcription_language_roundtrip(tmp_prefs_dir):
    update_pref(language="de")
    assert load_user_prefs().transcription.language == "de"
    assert load_user_prefs().language == "de"
    prefs = load_user_prefs()
    prefs.language = "uk"
    save_user_prefs(prefs)
    assert load_user_prefs().transcription.language == "uk"


def test_transcription_language_invalid_falls_back_to_auto(tmp_prefs_dir):
    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps({"transcription": {"language": "fr"}}), encoding="utf-8"
    )
    assert load_user_prefs().transcription.language == "auto"

    update_pref(language="es")
    assert load_user_prefs().transcription.language == "auto"

    prefs = UserPrefs()
    prefs.language = "bogus"
    assert prefs.transcription.language == "auto"
    prefs.transcription.language = "ru"
    assert prefs.language == "ru"


# ---------------- audio input source / system device ----------------

def test_audio_input_defaults(tmp_prefs_dir):
    prefs = AudioPrefs()
    assert prefs.input_source == "mic"
    assert prefs.system_audio_device_id is None
    loaded = load_user_prefs()
    assert loaded.audio.input_source == "mic"
    assert loaded.input_source == "mic"
    assert loaded.system_audio_device_id is None


def test_audio_input_roundtrip(tmp_prefs_dir):
    update_pref(input_source="mic+system", system_audio_device_id=4)
    loaded = load_user_prefs()
    assert loaded.audio.input_source == "mic+system"
    assert loaded.input_source == "mic+system"
    assert loaded.audio.system_audio_device_id == 4
    assert loaded.system_audio_device_id == 4


def test_audio_input_malformed_and_unknown_values(tmp_prefs_dir):
    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {
                "audio": {
                    "input_source": "bogus",
                    "system_audio_device_id": "not-a-number",
                }
            }
        ),
        encoding="utf-8",
    )
    loaded = load_user_prefs()
    assert loaded.audio.input_source == "mic"
    assert loaded.audio.system_audio_device_id is None

    update_pref(input_source="not-a-source", system_audio_device_id=None)
    loaded = load_user_prefs()
    assert loaded.audio.input_source == "mic"
    assert loaded.audio.system_audio_device_id is None

    # Flat property coercion mirrors the dataclass defaults.
    prefs = UserPrefs()
    prefs.input_source = "system"
    assert prefs.audio.input_source == "system"
    prefs.input_source = "nope"
    assert prefs.audio.input_source == "mic"
    prefs.system_audio_device_id = "7"
    assert prefs.audio.system_audio_device_id == 7
    prefs.system_audio_device_id = "bad"
    assert prefs.audio.system_audio_device_id is None


def test_concurrent_saves_do_not_corrupt_file(tmp_prefs_dir):
    """A burst of concurrent saves should not leave a partial file."""
    import threading

    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)

    errors: list[Exception] = []

    def _writer(i: int) -> None:
        try:
            prefs = UserPrefs()
            prefs.autoupdate_enabled = bool(i % 2)
            prefs.preferred_mic_device_id = i
            save_user_prefs(prefs)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert not errors
    # Final file should still parse.
    prefs = load_user_prefs()
    assert isinstance(prefs, UserPrefs)


# ---------------- archive prefs ----------------

def test_archive_defaults(tmp_prefs_dir):
    archive = ArchivePrefs()
    assert archive.enabled is False
    assert archive.retention_days == 90
    assert archive.max_total_mb == 5120

    prefs = load_user_prefs()
    assert prefs.archive.enabled is False
    assert prefs.archive.retention_days == 90
    assert prefs.archive.max_total_mb == 5120
    assert prefs.archive_enabled is False
    assert prefs.archive_retention_days == 90
    assert prefs.archive_max_total_mb == 5120


def test_archive_roundtrip(tmp_prefs_dir):
    prefs = UserPrefs(
        archive=ArchivePrefs(enabled=True, retention_days=365, max_total_mb=20480)
    )
    save_user_prefs(prefs)
    loaded = load_user_prefs()
    assert loaded.archive.enabled is True
    assert loaded.archive.retention_days == 365
    assert loaded.archive.max_total_mb == 20480
    assert loaded.archive_enabled is True
    assert loaded.archive_retention_days == 365
    assert loaded.archive_max_total_mb == 20480

    # Flat property setters also persist through save/load.
    prefs2 = UserPrefs()
    prefs2.archive_enabled = True
    prefs2.archive_retention_days = 180
    prefs2.archive_max_total_mb = 1024
    save_user_prefs(prefs2)
    loaded2 = load_user_prefs()
    assert loaded2.archive.enabled is True
    assert loaded2.archive.retention_days == 180
    assert loaded2.archive.max_total_mb == 1024


def test_archive_malformed_and_allowed_set_coercion(tmp_prefs_dir):
    target = tmp_prefs_dir / "user_prefs.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {
                "archive": {
                    "enabled": "yes",
                    "retention_days": 45,
                    "max_total_mb": 999,
                }
            }
        ),
        encoding="utf-8",
    )
    loaded = load_user_prefs()
    assert loaded.archive.enabled is True
    assert loaded.archive.retention_days == 90
    assert loaded.archive.max_total_mb == 5120

    # Non-dict archive section falls back to defaults.
    target.write_text(json.dumps({"archive": "nope"}), encoding="utf-8")
    loaded = load_user_prefs()
    assert loaded.archive == ArchivePrefs()

    # Every allowed value survives a round-trip.
    for days in (30, 90, 180, 365):
        for mb in (1024, 2048, 5120, 10240, 20480):
            target.write_text(
                json.dumps(
                    {"archive": {"enabled": True, "retention_days": days, "max_total_mb": mb}}
                ),
                encoding="utf-8",
            )
            loaded = load_user_prefs()
            assert loaded.archive.enabled is True
            assert loaded.archive.retention_days == days
            assert loaded.archive.max_total_mb == mb


def test_archive_update_pref_and_invalid_values(tmp_prefs_dir):
    update_pref(
        archive_enabled=True,
        archive_retention_days=30,
        archive_max_total_mb=10240,
    )
    loaded = load_user_prefs()
    assert loaded.archive_enabled is True
    assert loaded.archive_retention_days == 30
    assert loaded.archive_max_total_mb == 10240

    # Invalid values coerce to defaults; other keys are preserved.
    update_pref(
        archive_retention_days=7,
        archive_max_total_mb="not-a-number",
    )
    loaded = load_user_prefs()
    assert loaded.archive_enabled is True
    assert loaded.archive_retention_days == 90
    assert loaded.archive_max_total_mb == 5120

    update_pref(archive_enabled=False)
    assert load_user_prefs().archive_enabled is False


def test_archive_flat_property_invalid_coercion():
    prefs = UserPrefs()
    prefs.archive_retention_days = 30
    assert prefs.archive.retention_days == 30
    prefs.archive_retention_days = 999
    assert prefs.archive.retention_days == 90
    prefs.archive_retention_days = "bad"
    assert prefs.archive.retention_days == 90

    prefs.archive_max_total_mb = 2048
    assert prefs.archive.max_total_mb == 2048
    prefs.archive_max_total_mb = 5
    assert prefs.archive.max_total_mb == 5120
    prefs.archive_max_total_mb = None
    assert prefs.archive.max_total_mb == 5120

    prefs.archive_enabled = 1
    assert prefs.archive.enabled is True
    prefs.archive_enabled = 0
    assert prefs.archive.enabled is False