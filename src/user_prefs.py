"""Per-user preferences storage for SpeechRecognitionSystem.

User preferences live outside the tracked repo so that ``git pull --ff-only``
updates never overwrite the user's choices.  This module is the single
source of truth for non-tracked, per-user settings that survive updates:

- ``autoupdate.enabled`` / ``autoupdate.asked`` — does the user want us to
  auto-pull from GitHub, and have we asked yet?
- ``autoupdate.last_check_at`` / ``last_update_at`` — when did we last
  check / successfully update?
- ``preferred_mic_device_id`` — which microphone the user picked
- ``show_level_meter`` — show the live level meter in the CLI?
- ``tray_icon_theme`` — "auto" / "light" / "dark"

The file lives at:

- Windows: ``%APPDATA%\\speechrecognition\\user_prefs.json``
- macOS:   ``~/Library/Application Support/speechrecognition/user_prefs.json``
- Linux:   ``~/.config/speechrecognition/user_prefs.json``

Reads never raise: a missing or corrupt file falls back to defaults.
Writes are atomic via ``os.replace`` so a crash mid-write cannot leave a
half-written file.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger("user_prefs")

_SCHEMA_VERSION = 1
_FILE_NAME = "user_prefs.json"
_LOCK = threading.RLock()


@dataclass
class AutoupdatePrefs:
    enabled: bool = False
    asked: bool = False
    asked_at: Optional[str] = None
    last_check_at: Optional[str] = None
    last_update_at: Optional[str] = None
    # When the currently running build was first launched after an update
    # (the moment the update actually took effect) and its build identity.
    last_applied_at: Optional[str] = None
    last_applied_build: Optional[str] = None


@dataclass
class UIPrefs:
    show_level_meter: bool = True
    tray_icon_theme: str = "auto"  # "auto" | "light" | "dark"
    # Persist the floating control window visibility across restarts.
    # When True, the app auto-shows the floating window on launch.
    # The user can still hide it from the tray at any time; that flips
    # the flag back to False so the next launch starts hidden.
    show_floating_window: bool = False
    floating_window_position: Optional[tuple[int, int]] = None


_INPUT_SOURCES = ("mic", "system", "mic+system")
_TRANSCRIPTION_LANGUAGES = ("auto", "en", "de", "ru", "uk")


@dataclass
class AudioPrefs:
    preferred_mic_device_id: Optional[int] = None
    # Which audio input(s) dictation captures. ``"mic"`` is the classic
    # microphone-only path; ``"system"`` / ``"mic+system"`` add loopback
    # capture. Invalid values fall back to ``"mic"``.
    input_source: str = "mic"
    # Optional system-audio (loopback) device id. ``None`` = default device.
    system_audio_device_id: Optional[int] = None
    # VAD / silence-detection. ``None`` means "use config.yaml". When
    # set, the value is a hard override for the duration of the session
    # so the user can tune it from the tray without restarting.
    silence_threshold_seconds: Optional[float] = None
    sensitivity: Optional[float] = None


@dataclass
class OutputPrefs:
    # ``None`` means "use config.yaml". When set, override for the
    # current session.
    clipboard_restore_delay_seconds: Optional[float] = None


@dataclass
class HistoryPrefs:
    max_entries: Optional[int] = None  # None = use config.yaml


@dataclass
class LoggingPrefs:
    # ``None`` means "use config.yaml".  When set, override for the
    # current session.  Hot-applies to the root logger.
    log_level: Optional[str] = None


@dataclass
class TranscriptionPrefs:
    """Per-user transcription post-processing toggles.

    These mirror the labels exported by ``src.text_filters``. New
    filters drop in by adding a new field here and a matching entry in
    ``src.text_filters._FILTER_REGISTRY``.
    """
    filter_filler_uh: bool = False
    # Dictation language hint for local models: "auto" | "en" | "de" |
    # "ru" | "uk". Invalid values fall back to "auto".
    language: str = "auto"


@dataclass
class APIHostPrefs:
    """Last-known state of the in-process API host.

    The launcher reads these at startup so the user does not have to
    re-enable host mode or re-pick the bind address every time.
    ``None`` means "use config.yaml default". When the user toggles
    the host via the tray, both fields are written here.

    ``admin_port`` is the loopback-only port for the admin surface
    (``/pair/devices``, ``/model/switch``). Persisted so a user who
    moves the admin port off ``9001`` does not have to remember the
    new value across restarts; on a fresh checkout where the user has
    never changed it, this stays ``None`` and the dataclass default
    from ``config.yaml`` is used.
    """
    enabled: Optional[bool] = None
    host: Optional[str] = None
    port: Optional[int] = None
    admin_port: Optional[int] = None
    # SECURITY: host-owned permission for remote typing (output=host and
    # /client/text). None = use config.yaml; default is off there.
    allow_remote_host_output: Optional[bool] = None


@dataclass
class SessionPrefs:
    """The active transcription model and the active input device id.

    Persisted across restarts so the user's last working setup is
    restored on the next launch without re-selecting from the tray.
    """
    active_model: Optional[str] = None
    hotkey: Optional[str] = None
    hotkey2: Optional[str] = None
    hotkey3: Optional[str] = None


@dataclass
class ModelPrefs:
    """Model lifecycle preferences that survive restarts.

    ``load_on_startup`` defaults to True so existing users keep the
    immediate-dictation behaviour. Turning it off makes the app idle
    with no model in RAM/VRAM until the first recording or API request
    asks for it -- useful on machines where a cold load competes with a
    remote-desktop/encoder workload right after boot.
    """
    load_on_startup: bool = True


_ARCHIVE_RETENTION_DAYS = (30, 90, 180, 365)
_ARCHIVE_MAX_TOTAL_MB = (1024, 2048, 5120, 10240, 20480)


def _coerce_archive_retention(value: object) -> int:
    try:
        days = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 90
    return days if days in _ARCHIVE_RETENTION_DAYS else 90


def _coerce_archive_max_mb(value: object) -> int:
    try:
        mb = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 5120
    return mb if mb in _ARCHIVE_MAX_TOTAL_MB else 5120


@dataclass
class ArchivePrefs:
    """Local recording archive preferences.

    ``retention_days`` and ``max_total_mb`` are restricted to the values
    offered in the UI; anything else is coerced to the defaults.
    """
    enabled: bool = False
    retention_days: int = 90
    max_total_mb: int = 5120


@dataclass
class UserPrefs:
    autoupdate: AutoupdatePrefs = field(default_factory=AutoupdatePrefs)
    archive: ArchivePrefs = field(default_factory=ArchivePrefs)
    ui: UIPrefs = field(default_factory=UIPrefs)
    model: ModelPrefs = field(default_factory=ModelPrefs)
    audio: AudioPrefs = field(default_factory=AudioPrefs)
    output: OutputPrefs = field(default_factory=OutputPrefs)
    history: HistoryPrefs = field(default_factory=HistoryPrefs)
    logging: LoggingPrefs = field(default_factory=LoggingPrefs)
    transcription: TranscriptionPrefs = field(default_factory=TranscriptionPrefs)
    api_host: APIHostPrefs = field(default_factory=APIHostPrefs)
    session: SessionPrefs = field(default_factory=SessionPrefs)
    schema_version: int = _SCHEMA_VERSION

    # Convenience flat accessors (used by tray + run.py)
    @property
    def autoupdate_enabled(self) -> bool:
        return self.autoupdate.enabled

    @autoupdate_enabled.setter
    def autoupdate_enabled(self, value: bool) -> None:
        self.autoupdate.enabled = bool(value)

    @property
    def autoupdate_asked(self) -> bool:
        return self.autoupdate.asked

    @autoupdate_asked.setter
    def autoupdate_asked(self, value: bool) -> None:
        self.autoupdate.asked = bool(value)

    @property
    def autoupdate_asked_at(self) -> Optional[str]:
        return self.autoupdate.asked_at

    @autoupdate_asked_at.setter
    def autoupdate_asked_at(self, value: Optional[str]) -> None:
        self.autoupdate.asked_at = str(value) if value is not None else None

    @property
    def autoupdate_last_check_at(self) -> Optional[str]:
        return self.autoupdate.last_check_at

    @autoupdate_last_check_at.setter
    def autoupdate_last_check_at(self, value: Optional[str]) -> None:
        self.autoupdate.last_check_at = str(value) if value is not None else None

    @property
    def autoupdate_last_update_at(self) -> Optional[str]:
        return self.autoupdate.last_update_at

    @autoupdate_last_update_at.setter
    def autoupdate_last_update_at(self, value: Optional[str]) -> None:
        self.autoupdate.last_update_at = str(value) if value is not None else None

    @property
    def autoupdate_last_applied_at(self) -> Optional[str]:
        return self.autoupdate.last_applied_at

    @autoupdate_last_applied_at.setter
    def autoupdate_last_applied_at(self, value: Optional[str]) -> None:
        self.autoupdate.last_applied_at = str(value) if value is not None else None

    @property
    def autoupdate_last_applied_build(self) -> Optional[str]:
        return self.autoupdate.last_applied_build

    @autoupdate_last_applied_build.setter
    def autoupdate_last_applied_build(self, value: Optional[str]) -> None:
        self.autoupdate.last_applied_build = (
            str(value) if value is not None else None
        )

    @property
    def archive_enabled(self) -> bool:
        return self.archive.enabled

    @archive_enabled.setter
    def archive_enabled(self, value: bool) -> None:
        self.archive.enabled = bool(value)

    @property
    def archive_retention_days(self) -> int:
        return self.archive.retention_days

    @archive_retention_days.setter
    def archive_retention_days(self, value: int) -> None:
        self.archive.retention_days = _coerce_archive_retention(value)

    @property
    def archive_max_total_mb(self) -> int:
        return self.archive.max_total_mb

    @archive_max_total_mb.setter
    def archive_max_total_mb(self, value: int) -> None:
        self.archive.max_total_mb = _coerce_archive_max_mb(value)

    @property
    def show_level_meter(self) -> bool:
        return self.ui.show_level_meter

    @show_level_meter.setter
    def show_level_meter(self, value: bool) -> None:
        self.ui.show_level_meter = bool(value)

    @property
    def tray_icon_theme(self) -> str:
        return self.ui.tray_icon_theme

    @tray_icon_theme.setter
    def tray_icon_theme(self, value: str) -> None:
        if isinstance(value, str) and value in {"auto", "light", "dark"}:
            self.ui.tray_icon_theme = value

    @property
    def show_floating_window(self) -> bool:
        return self.ui.show_floating_window

    @show_floating_window.setter
    def show_floating_window(self, value: bool) -> None:
        self.ui.show_floating_window = bool(value)

    @property
    def load_model_on_startup(self) -> bool:
        return self.model.load_on_startup

    @load_model_on_startup.setter
    def load_model_on_startup(self, value: bool) -> None:
        self.model.load_on_startup = bool(value)

    @property
    def filter_filler_uh(self) -> bool:
        return self.transcription.filter_filler_uh

    @filter_filler_uh.setter
    def filter_filler_uh(self, value: bool) -> None:
        self.transcription.filter_filler_uh = bool(value)

    @property
    def preferred_mic_device_id(self) -> Optional[int]:
        return self.audio.preferred_mic_device_id

    @preferred_mic_device_id.setter
    def preferred_mic_device_id(self, value: Optional[int]) -> None:
        if value is None:
            self.audio.preferred_mic_device_id = None
        else:
            try:
                self.audio.preferred_mic_device_id = int(value)
            except (TypeError, ValueError):
                self.audio.preferred_mic_device_id = None

    @property
    def input_source(self) -> str:
        return self.audio.input_source

    @input_source.setter
    def input_source(self, value: str) -> None:
        if isinstance(value, str) and value in _INPUT_SOURCES:
            self.audio.input_source = value
        else:
            self.audio.input_source = "mic"

    @property
    def system_audio_device_id(self) -> Optional[int]:
        return self.audio.system_audio_device_id

    @system_audio_device_id.setter
    def system_audio_device_id(self, value: Optional[int]) -> None:
        if value is None:
            self.audio.system_audio_device_id = None
        else:
            try:
                self.audio.system_audio_device_id = int(value)
            except (TypeError, ValueError):
                self.audio.system_audio_device_id = None

    @property
    def language(self) -> str:
        return self.transcription.language

    @language.setter
    def language(self, value: str) -> None:
        if isinstance(value, str) and value in _TRANSCRIPTION_LANGUAGES:
            self.transcription.language = value
        else:
            self.transcription.language = "auto"


def get_user_prefs_dir() -> Path:
    """Return the per-user directory holding ``user_prefs.json``.

    Mirrors ``src.config.get_config_dir`` so tray/storage live next to each
    other, but is independent (no ``config.yaml`` fallback).
    """
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home()))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "speechrecognition"


def get_user_prefs_path() -> Path:
    return get_user_prefs_dir() / _FILE_NAME


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _coerce_autoupdate(raw: object) -> AutoupdatePrefs:
    if not isinstance(raw, dict):
        return AutoupdatePrefs()
    out = AutoupdatePrefs()
    if "enabled" in raw:
        out.enabled = bool(raw.get("enabled"))
    if "asked" in raw:
        out.asked = bool(raw.get("asked"))
    for ts_field in (
        "asked_at",
        "last_check_at",
        "last_update_at",
        "last_applied_at",
    ):
        val = raw.get(ts_field)
        if isinstance(val, str):
            setattr(out, ts_field, val)
    build = raw.get("last_applied_build")
    if isinstance(build, str):
        out.last_applied_build = build[:200]
    return out


def _coerce_archive(raw: object) -> ArchivePrefs:
    if not isinstance(raw, dict):
        return ArchivePrefs()
    out = ArchivePrefs()
    if "enabled" in raw:
        out.enabled = bool(raw.get("enabled"))
    if "retention_days" in raw:
        out.retention_days = _coerce_archive_retention(raw.get("retention_days"))
    if "max_total_mb" in raw:
        out.max_total_mb = _coerce_archive_max_mb(raw.get("max_total_mb"))
    return out


def _coerce_floating_position(value: object) -> Optional[tuple[int, int]]:
    if (isinstance(value, (list, tuple)) and len(value) == 2
            and all(type(item) is int and -(2 ** 30) <= item <= 2 ** 30 for item in value)):
        return value[0], value[1]
    return None


def _coerce_ui(raw: object) -> UIPrefs:
    if not isinstance(raw, dict):
        return UIPrefs()
    out = UIPrefs()
    if "show_level_meter" in raw:
        out.show_level_meter = bool(raw.get("show_level_meter"))
    theme = raw.get("tray_icon_theme")
    if isinstance(theme, str) and theme in {"auto", "light", "dark"}:
        out.tray_icon_theme = theme
    if "show_floating_window" in raw:
        out.show_floating_window = bool(raw.get("show_floating_window"))
    out.floating_window_position = _coerce_floating_position(raw.get("floating_window_position"))
    return out


def _coerce_model(raw: object) -> ModelPrefs:
    if not isinstance(raw, dict):
        return ModelPrefs()
    out = ModelPrefs()
    if "load_on_startup" in raw:
        out.load_on_startup = bool(raw.get("load_on_startup"))
    return out


def _coerce_audio(raw: object) -> AudioPrefs:
    if not isinstance(raw, dict):
        return AudioPrefs()
    out = AudioPrefs()
    if "preferred_mic_device_id" in raw:
        val = raw.get("preferred_mic_device_id")
        if val is None:
            out.preferred_mic_device_id = None
        else:
            try:
                out.preferred_mic_device_id = int(val)
            except (TypeError, ValueError):
                out.preferred_mic_device_id = None
    if "input_source" in raw:
        src = raw.get("input_source")
        if isinstance(src, str) and src in _INPUT_SOURCES:
            out.input_source = src
        else:
            out.input_source = "mic"
    if "system_audio_device_id" in raw:
        val = raw.get("system_audio_device_id")
        if val is None:
            out.system_audio_device_id = None
        else:
            try:
                out.system_audio_device_id = int(val)
            except (TypeError, ValueError):
                out.system_audio_device_id = None
    if "silence_threshold_seconds" in raw:
        v = raw.get("silence_threshold_seconds")
        if v is None:
            out.silence_threshold_seconds = None
        else:
            try:
                out.silence_threshold_seconds = float(v)
            except (TypeError, ValueError):
                out.silence_threshold_seconds = None
    if "sensitivity" in raw:
        v = raw.get("sensitivity")
        if v is None:
            out.sensitivity = None
        else:
            try:
                out.sensitivity = max(0.0, min(1.0, float(v)))
            except (TypeError, ValueError):
                out.sensitivity = None
    return out


def _coerce_output(raw: object) -> OutputPrefs:
    if not isinstance(raw, dict):
        return OutputPrefs()
    out = OutputPrefs()
    if "clipboard_restore_delay_seconds" in raw:
        v = raw.get("clipboard_restore_delay_seconds")
        if v is None:
            out.clipboard_restore_delay_seconds = None
        else:
            try:
                out.clipboard_restore_delay_seconds = float(v)
            except (TypeError, ValueError):
                out.clipboard_restore_delay_seconds = None
    return out


def _coerce_history(raw: object) -> HistoryPrefs:
    if not isinstance(raw, dict):
        return HistoryPrefs()
    out = HistoryPrefs()
    if "max_entries" in raw:
        v = raw.get("max_entries")
        if v is None:
            out.max_entries = None
        else:
            try:
                out.max_entries = max(1, min(1000, int(v)))
            except (TypeError, ValueError):
                out.max_entries = None
    return out


def _coerce_logging(raw: object) -> LoggingPrefs:
    if not isinstance(raw, dict):
        return LoggingPrefs()
    out = LoggingPrefs()
    if "log_level" in raw:
        v = raw.get("log_level")
        if v is None:
            out.log_level = None
        elif isinstance(v, str) and v.upper() in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            out.log_level = v.upper()
    return out


def _coerce_transcription(raw: object) -> TranscriptionPrefs:
    if not isinstance(raw, dict):
        return TranscriptionPrefs()
    out = TranscriptionPrefs()
    if "filter_filler_uh" in raw:
        out.filter_filler_uh = bool(raw.get("filter_filler_uh"))
    if "language" in raw:
        lang = raw.get("language")
        if isinstance(lang, str) and lang in _TRANSCRIPTION_LANGUAGES:
            out.language = lang
        else:
            out.language = "auto"
    return out


def _coerce_api_host(raw: object) -> APIHostPrefs:
    if not isinstance(raw, dict):
        return APIHostPrefs()
    out = APIHostPrefs()
    if "enabled" in raw and raw["enabled"] is not None:
        out.enabled = bool(raw.get("enabled"))
    if "host" in raw and raw["host"]:
        host_val = str(raw.get("host") or "").strip()
        if host_val:
            out.host = host_val
    if "port" in raw and raw["port"] is not None:
        try:
            p = int(raw["port"])
            if 1 <= p <= 65535:
                out.port = p
        except (TypeError, ValueError):
            pass
    if "admin_port" in raw and raw["admin_port"] is not None:
        try:
            ap = int(raw["admin_port"])
            if 1 <= ap <= 65535:
                out.admin_port = ap
        except (TypeError, ValueError):
            pass
    if (
        "allow_remote_host_output" in raw
        and raw["allow_remote_host_output"] is not None
    ):
        value = raw["allow_remote_host_output"]
        if isinstance(value, str):
            out.allow_remote_host_output = (
                value.strip().lower()
                not in {"0", "false", "no", "off", ""}
            )
        else:
            out.allow_remote_host_output = bool(value)
    return out


def _coerce_session(raw: object) -> SessionPrefs:
    if not isinstance(raw, dict):
        return SessionPrefs()
    out = SessionPrefs()
    if "active_model" in raw and raw["active_model"]:
        out.active_model = str(raw["active_model"]).strip() or None
    for src_attr, dst_attr in (
        ("hotkey", "hotkey"),
        ("hotkey2", "hotkey2"),
        ("hotkey3", "hotkey3"),
    ):
        v = raw.get(src_attr)
        if isinstance(v, str) and v.strip():
            setattr(out, dst_attr, v.strip())
    return out


def _from_dict(raw: dict) -> UserPrefs:
    return UserPrefs(
        autoupdate=_coerce_autoupdate(raw.get("autoupdate")),
        archive=_coerce_archive(raw.get("archive")),
        ui=_coerce_ui(raw.get("ui")),
        model=_coerce_model(raw.get("model")),
        audio=_coerce_audio(raw.get("audio")),
        output=_coerce_output(raw.get("output")),
        history=_coerce_history(raw.get("history")),
        logging=_coerce_logging(raw.get("logging")),
        transcription=_coerce_transcription(raw.get("transcription")),
        api_host=_coerce_api_host(raw.get("api_host")),
        session=_coerce_session(raw.get("session")),
        schema_version=int(raw.get("schema_version", _SCHEMA_VERSION)),
    )


def _to_dict(prefs: UserPrefs) -> dict:
    return {
        "schema_version": prefs.schema_version,
        "autoupdate": asdict(prefs.autoupdate),
        "archive": asdict(prefs.archive),
        "ui": asdict(prefs.ui),
        "model": asdict(prefs.model),
        "audio": asdict(prefs.audio),
        "output": asdict(prefs.output),
        "history": asdict(prefs.history),
        "logging": asdict(prefs.logging),
        "transcription": asdict(prefs.transcription),
        "api_host": asdict(prefs.api_host),
        "session": asdict(prefs.session),
    }


def load_user_prefs(path: Optional[Path] = None) -> UserPrefs:
    """Load preferences from disk, returning defaults on any error.

    Never raises: a missing file, a corrupt JSON, or a schema mismatch all
    fall back to a fresh ``UserPrefs`` so a broken prefs file can never
    block the app from starting.

    If the file exists but cannot be parsed (truncated write, manual edit
    gone wrong, etc.), it is moved aside as ``user_prefs.json.corrupt-<ts>``
    so the user can recover any salvageable data and the next launch is
    warning-free.
    """
    target = Path(path) if path else get_user_prefs_path()
    if not target.exists():
        return UserPrefs()

    try:
        with open(target, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        backup = _quarantine_corrupt_prefs(target)
        logger.warning(
            "User prefs at %s could not be parsed (%s); moved aside to %s. "
            "Falling back to defaults — set Auto-update from the tray "
            "Settings menu to recreate the file.",
            target,
            exc,
            backup,
        )
        return UserPrefs()

    if not isinstance(raw, dict):
        backup = _quarantine_corrupt_prefs(target)
        logger.warning(
            "User prefs at %s had unexpected top-level type %r; moved aside "
            "to %s. Falling back to defaults.",
            target,
            type(raw).__name__,
            backup,
        )
        return UserPrefs()

    return _from_dict(raw)


def _quarantine_corrupt_prefs(target: Path) -> Optional[Path]:
    """Move a corrupt prefs file aside so we don't keep warning about it.

    Returns the backup path on success, or None if the move failed.
    """
    try:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = target.with_suffix(f".corrupt-{ts}.json")
        counter = 1
        while backup.exists():
            backup = target.with_suffix(f".corrupt-{ts}-{counter}.json")
            counter += 1
        target.replace(backup)
        return backup
    except OSError as exc:
        logger.warning("Could not move corrupt prefs aside: %s", exc)
        return None


def save_user_prefs(prefs: UserPrefs, path: Optional[Path] = None) -> None:
    """Atomically write preferences to disk.

    The write uses ``tempfile.NamedTemporaryFile`` in the same directory
    and then ``os.replace`` to swap it in.  If the write fails we log and
    swallow so the user is never blocked.
    """
    target = Path(path) if path else get_user_prefs_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    payload = json.dumps(_to_dict(prefs), indent=2, sort_keys=True)

    with _LOCK:
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix=".user_prefs.", suffix=".tmp", dir=str(target.parent)
            )
        except OSError as exc:
            logger.warning("Could not create temp prefs file: %s", exc)
            return
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    # Not all filesystems / platforms support fsync; not fatal.
                    pass
            os.replace(tmp_path, target)
        except OSError as exc:
            logger.warning("Could not write user prefs to %s: %s", target, exc)
            # Clean up the temp file if it still exists
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def update_pref(
    path: Optional[Path] = None,
    **kwargs,
) -> UserPrefs:
    """Load, apply partial updates, save, and return the new prefs.

    Accepts both namespaced keys (``autoupdate_enabled``, ``ui_show_level_meter``,
    ``audio_preferred_mic_device_id``) and the legacy flat attribute names
    used by run.py (``autoupdate_last_check_at`` etc.).

    Unknown keys are ignored silently so future schema drift doesn't crash
    older callers.
    """
    # Keep partial updates from different threads from overwriting each other
    # (e.g. window position vs. auto-update/visibility). Save uses the same RLock.
    with _LOCK:
        prefs = load_user_prefs(path)
        _apply_updates(prefs, kwargs)
        save_user_prefs(prefs, path)
        return prefs


def _apply_updates(prefs: UserPrefs, kwargs: dict) -> None:
    autoupdate = prefs.autoupdate
    archive = prefs.archive
    ui = prefs.ui
    audio = prefs.audio
    output = prefs.output
    history = prefs.history
    logging_prefs = prefs.logging
    transcription = prefs.transcription

    for key, value in kwargs.items():
        if value is _SENTINEL_SKIP:
            continue
        if key == "autoupdate_enabled":
            autoupdate.enabled = bool(value)
        elif key == "autoupdate_asked":
            autoupdate.asked = bool(value)
        elif key == "autoupdate_asked_at":
            autoupdate.asked_at = str(value) if value is not None else None
        elif key == "autoupdate_last_check_at":
            autoupdate.last_check_at = str(value) if value is not None else None
        elif key == "autoupdate_last_update_at":
            autoupdate.last_update_at = str(value) if value is not None else None
        elif key == "autoupdate_last_applied_at":
            autoupdate.last_applied_at = str(value) if value is not None else None
        elif key == "autoupdate_last_applied_build":
            autoupdate.last_applied_build = (
                str(value)[:200] if value is not None else None
            )
        elif key == "archive_enabled":
            archive.enabled = bool(value)
        elif key == "archive_retention_days":
            archive.retention_days = _coerce_archive_retention(value)
        elif key == "archive_max_total_mb":
            archive.max_total_mb = _coerce_archive_max_mb(value)
        elif key == "show_level_meter":
            ui.show_level_meter = bool(value)
        elif key == "tray_icon_theme":
            if isinstance(value, str) and value in {"auto", "light", "dark"}:
                ui.tray_icon_theme = value
        elif key == "show_floating_window":
            ui.show_floating_window = bool(value)
        elif key == "load_model_on_startup":
            prefs.model.load_on_startup = bool(value)
        elif key == "floating_window_position":
            position = _coerce_floating_position(value)
            if value is None or position is not None:
                ui.floating_window_position = position
        elif key == "preferred_mic_device_id":
            if value is None:
                audio.preferred_mic_device_id = None
            else:
                try:
                    audio.preferred_mic_device_id = int(value)
                except (TypeError, ValueError):
                    pass
        elif key == "input_source":
            if isinstance(value, str) and value in _INPUT_SOURCES:
                audio.input_source = value
            else:
                audio.input_source = "mic"
        elif key == "system_audio_device_id":
            if value is None:
                audio.system_audio_device_id = None
            else:
                try:
                    audio.system_audio_device_id = int(value)
                except (TypeError, ValueError):
                    pass
        elif key == "silence_threshold_seconds":
            if value is None:
                audio.silence_threshold_seconds = None
            else:
                try:
                    audio.silence_threshold_seconds = float(value)
                except (TypeError, ValueError):
                    pass
        elif key == "sensitivity":
            if value is None:
                audio.sensitivity = None
            else:
                try:
                    audio.sensitivity = max(0.0, min(1.0, float(value)))
                except (TypeError, ValueError):
                    pass
        elif key == "clipboard_restore_delay_seconds":
            if value is None:
                output.clipboard_restore_delay_seconds = None
            else:
                try:
                    output.clipboard_restore_delay_seconds = float(value)
                except (TypeError, ValueError):
                    pass
        elif key == "max_entries":
            if value is None:
                history.max_entries = None
            else:
                try:
                    history.max_entries = max(1, min(1000, int(value)))
                except (TypeError, ValueError):
                    pass
        elif key == "log_level":
            if value is None:
                logging_prefs.log_level = None
            elif isinstance(value, str) and value.upper() in {
                "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL",
            }:
                logging_prefs.log_level = value.upper()
        elif key == "filter_filler_uh":
            transcription.filter_filler_uh = bool(value)
        elif key in ("language", "transcription_language"):
            if isinstance(value, str) and value in _TRANSCRIPTION_LANGUAGES:
                transcription.language = value
            else:
                transcription.language = "auto"
        elif key == "api_host_enabled":
            if value is None:
                prefs.api_host.enabled = None
            else:
                prefs.api_host.enabled = bool(value)
        elif key == "api_host_host":
            prefs.api_host.host = str(value) if value else None
        elif key == "api_host_port":
            if value is None:
                prefs.api_host.port = None
            else:
                try:
                    prefs.api_host.port = int(value)
                except (TypeError, ValueError):
                    pass
        elif key == "api_host_admin_port":
            if value is None:
                prefs.api_host.admin_port = None
            else:
                try:
                    ap = int(value)
                    if 1 <= ap <= 65535:
                        prefs.api_host.admin_port = ap
                except (TypeError, ValueError):
                    pass
        elif key == "api_host_allow_remote_host_output":
            prefs.api_host.allow_remote_host_output = (
                None if value is None else bool(value)
            )
        elif key == "active_model":
            prefs.session.active_model = str(value) if value else None
        elif key == "hotkey":
            prefs.session.hotkey = str(value) if value else None
        elif key == "hotkey2":
            prefs.session.hotkey2 = str(value) if value else None
        elif key == "hotkey3":
            prefs.session.hotkey3 = str(value) if value else None


# A sentinel for keys explicitly passed as "skip" in update_pref (lets run.py
# pass a value like autoupdate_last_update_at without unconditionally
# overwriting it).
_SENTINEL_SKIP = object()


def reset_user_prefs(path: Optional[Path] = None) -> None:
    """Delete the prefs file.  Next load returns defaults."""
    target = Path(path) if path else get_user_prefs_path()
    with _LOCK:
        try:
            if target.exists():
                target.unlink()
        except OSError as exc:
            logger.warning("Could not delete user prefs at %s: %s", target, exc)


__all__ = [
    "ArchivePrefs",
    "AudioPrefs",
    "AutoupdatePrefs",
    "ModelPrefs",
    "UIPrefs",
    "UserPrefs",
    "get_user_prefs_dir",
    "get_user_prefs_path",
    "load_user_prefs",
    "reset_user_prefs",
    "save_user_prefs",
    "update_pref",
]
