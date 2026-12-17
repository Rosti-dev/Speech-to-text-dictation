"""Tests for the runtime user_prefs overrides."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from src.settings_overrides import (
    effective_clipboard_restore_delay,
    effective_history_max_entries,
    effective_log_level,
    effective_silence_threshold,
    effective_vad_sensitivity,
)
from src.user_prefs import (
    load_user_prefs,
    reset_user_prefs,
    save_user_prefs,
    update_pref,
)


@pytest.fixture
def tmp_prefs_dir(tmp_path, monkeypatch):
    if os.name == "nt":
        monkeypatch.setenv("APPDATA", str(tmp_path))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return tmp_path / "speechrecognition"


class TestEffectiveSilenceThreshold:
    def test_uses_config_when_no_override(self, tmp_prefs_dir):
        reset_user_prefs()
        assert effective_silence_threshold(7.5) == 7.5

    def test_override_wins(self, tmp_prefs_dir):
        update_pref(silence_threshold_seconds=12.0)
        assert effective_silence_threshold(7.5) == 12.0

    def test_none_override_uses_config(self, tmp_prefs_dir):
        # Force a None override (file with the key set to null).
        update_pref(silence_threshold_seconds=None)
        assert effective_silence_threshold(7.5) == 7.5


class TestEffectiveVADSensitivity:
    def test_uses_config_when_no_override(self, tmp_prefs_dir):
        reset_user_prefs()
        assert effective_vad_sensitivity(0.5) == 0.5

    def test_override_clamps_to_0_1(self, tmp_prefs_dir):
        update_pref(sensitivity=2.0)
        assert effective_vad_sensitivity(0.5) == 1.0

    def test_negative_clamps_to_0(self, tmp_prefs_dir):
        update_pref(sensitivity=-1.0)
        assert effective_vad_sensitivity(0.5) == 0.0


class TestEffectiveClipboardRestoreDelay:
    def test_uses_config_when_no_override(self, tmp_prefs_dir):
        reset_user_prefs()
        assert effective_clipboard_restore_delay(5.0) == 5.0

    def test_override_wins(self, tmp_prefs_dir):
        update_pref(clipboard_restore_delay_seconds=1.5)
        assert effective_clipboard_restore_delay(5.0) == 1.5


class TestEffectiveHistoryMaxEntries:
    def test_uses_config_when_no_override(self, tmp_prefs_dir):
        reset_user_prefs()
        assert effective_history_max_entries(20) == 20

    def test_override_wins(self, tmp_prefs_dir):
        update_pref(max_entries=42)
        assert effective_history_max_entries(20) == 42

    def test_negative_clamped_to_one(self, tmp_prefs_dir):
        update_pref(max_entries=-5)
        assert effective_history_max_entries(20) == 1

    def test_huge_clamped_to_1000(self, tmp_prefs_dir):
        update_pref(max_entries=10_000)
        assert effective_history_max_entries(20) == 1000


class TestEffectiveLogLevel:
    def test_uses_config_when_no_override(self, tmp_prefs_dir):
        reset_user_prefs()
        assert effective_log_level("INFO") == "INFO"

    def test_override_wins(self, tmp_prefs_dir):
        update_pref(log_level="DEBUG")
        assert effective_log_level("INFO") == "DEBUG"

    def test_invalid_value_falls_back_to_config(self, tmp_prefs_dir):
        # update_pref rejects bad log levels (silently keeps None).
        update_pref(log_level="BOGUS")
        assert effective_log_level("INFO") == "INFO"


class TestResilienceToCorruptPrefs:
    """The effective_* helpers must NEVER crash the caller even when
    the prefs file is unreadable. They degrade silently to config."""

    def test_corrupt_file_falls_back_to_config(self, tmp_prefs_dir):
        target = tmp_prefs_dir / "user_prefs.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{not valid json", encoding="utf-8")

        assert effective_silence_threshold(3.0) == 3.0
        assert effective_clipboard_restore_delay(2.0) == 2.0
        assert effective_history_max_entries(50) == 50
        assert effective_vad_sensitivity(0.7) == 0.7
        assert effective_log_level("WARNING") == "WARNING"