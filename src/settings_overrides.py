"""Apply user_prefs overrides on top of config.yaml at runtime.

The config.yaml values remain the canonical defaults. ``user_prefs.json``
records *user-level overrides* that the tray Settings dialog can flip
without restarting the app. This module is the single place that knows
how to layer the two.

When a user_prefs field is ``None`` (the default after a fresh install),
the config.yaml value wins. When the user sets a value from the tray,
that value wins for the rest of the session AND persists to disk so
the override survives a restart.
"""

from __future__ import annotations

import logging
from typing import Optional

from src.user_prefs import UserPrefs, load_user_prefs

logger = logging.getLogger(__name__)


def _safe_prefs() -> Optional[UserPrefs]:
    try:
        return load_user_prefs()
    except Exception:
        logger.exception("Failed to load user_prefs for runtime override")
        return None


def effective_silence_threshold(config_value: float) -> float:
    """Resolve the VAD silence threshold: user_prefs override > config.yaml."""
    prefs = _safe_prefs()
    if prefs is not None and prefs.audio.silence_threshold_seconds is not None:
        return float(prefs.audio.silence_threshold_seconds)
    return float(config_value)


def effective_vad_sensitivity(config_value: float) -> float:
    """Resolve the VAD sensitivity: user_prefs override > config.yaml."""
    prefs = _safe_prefs()
    if prefs is not None and prefs.audio.sensitivity is not None:
        return float(prefs.audio.sensitivity)
    return float(config_value)


def effective_clipboard_restore_delay(config_value: float) -> float:
    """Resolve the clipboard restore delay: user_prefs > config.yaml."""
    prefs = _safe_prefs()
    if prefs is not None and prefs.output.clipboard_restore_delay_seconds is not None:
        return float(prefs.output.clipboard_restore_delay_seconds)
    return float(config_value)


def effective_history_max_entries(config_value: int) -> int:
    """Resolve the dictation history size: user_prefs > config.yaml."""
    prefs = _safe_prefs()
    if prefs is not None and prefs.history.max_entries is not None:
        return int(prefs.history.max_entries)
    return int(config_value)


def effective_log_level(config_value: str) -> str:
    """Resolve the log level: user_prefs > config.yaml.

    The caller is responsible for applying the returned level to the
    root logger if they want it hot-reloaded.
    """
    prefs = _safe_prefs()
    if prefs is not None and prefs.logging.log_level:
        return str(prefs.logging.log_level)
    return str(config_value)


__all__ = [
    "effective_clipboard_restore_delay",
    "effective_history_max_entries",
    "effective_log_level",
    "effective_silence_threshold",
    "effective_vad_sensitivity",
]