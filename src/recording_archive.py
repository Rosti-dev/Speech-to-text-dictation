"""Best-effort local archive for recordings and uploaded audio.

Everything here is intentionally side-effect-only: a failure to archive,
read preferences, or prune old files must never break dictation or an API
request.  Public helpers return ``None``/empty stats and log warnings
instead of raising.

Managed files live directly in ``ARCHIVE_DIR`` and are named
``rec_<timestamp>_<source>_<model>_<shortid><ext>`` with a matching
``.json`` sidecar (same stem).  Only regular, non-symlink files starting
with ``rec_`` are touched by pruning; temporary writes use
``.archive-<uuid>.tmp`` in the same directory and are atomically swapped
into place with ``os.replace``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np
import soundfile as sf

from src.user_prefs import ArchivePrefs, load_user_prefs

logger = logging.getLogger("recording_archive")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ARCHIVE_DIR = PROJECT_ROOT / "recordings"

_LOCK = threading.RLock()

_ARCHIVE_SUFFIXES = (
    ".wav",
    ".ogg",
    ".opus",
    ".mp3",
    ".flac",
    ".m4a",
    ".aac",
    ".webm",
)
_ARCHIVE_RETENTION_DAYS = (30, 90, 180, 365)
_ARCHIVE_MAX_TOTAL_MB = (1024, 2048, 5120, 10240, 20480)

_BAD_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TMP_PREFIX = ".archive-"


def get_archive_dir() -> Path:
    """Return the configured archive directory (may not exist yet)."""
    return Path(ARCHIVE_DIR)


def _load_archive_prefs() -> ArchivePrefs:
    """Read archive preferences defensively; defaults on any error."""
    try:
        prefs = load_user_prefs()
        archive = getattr(prefs, "archive", None)
    except Exception:
        return ArchivePrefs()
    if archive is None:
        return ArchivePrefs()

    enabled = False
    try:
        enabled = bool(getattr(archive, "enabled", False))
    except Exception:
        enabled = False

    retention = 90
    try:
        days = int(getattr(archive, "retention_days", 90))
        if days in _ARCHIVE_RETENTION_DAYS:
            retention = days
    except (TypeError, ValueError):
        pass

    max_mb = 5120
    try:
        mb = int(getattr(archive, "max_total_mb", 5120))
        if mb in _ARCHIVE_MAX_TOTAL_MB:
            max_mb = mb
    except (TypeError, ValueError):
        pass

    return ArchivePrefs(
        enabled=enabled,
        retention_days=retention,
        max_total_mb=max_mb,
    )


def archive_enabled() -> bool:
    """True when local recording archiving is enabled in user prefs."""
    try:
        return _load_archive_prefs().enabled
    except Exception:
        return False


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _timestamp_slug() -> str:
    # YYYYMMDD-HHMMSS-mmm, e.g. 20261217-153012-042
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]


def _sanitize_token(value: object, default: str) -> str:
    text = "" if value is None else str(value)
    text = _BAD_TOKEN_RE.sub("_", text).strip("._-")
    if not text:
        return default
    return text[:64]


def _pick_extension(filename: object) -> str:
    if not filename:
        return ".bin"
    try:
        suffix = Path(str(filename)).suffix.lower()
    except Exception:
        return ".bin"
    if suffix in _ARCHIVE_SUFFIXES:
        return suffix
    return ".bin"


def _write_sidecar(
    audio_path: Path,
    *,
    timestamp: str,
    source: object,
    model: object,
    sample_rate: Optional[int],
    duration_seconds: Optional[float],
    request_id: Optional[str],
    original_filename: Optional[str],
) -> None:
    payload = {
        "timestamp": timestamp,
        "source": source,
        "model": model,
        "sample_rate": sample_rate,
        "duration_seconds": duration_seconds,
        "request_id": request_id,
        "original_filename": original_filename,
    }
    sidecar = audio_path.with_suffix(".json")
    tmp = audio_path.parent / f"{_TMP_PREFIX}{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, sidecar)
    except Exception:
        logger.warning("Could not write archive sidecar %s", sidecar, exc_info=True)
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def archive_samples(
    audio,
    sample_rate,
    *,
    source,
    model,
    request_id=None,
    filename=None,
) -> Optional[Path]:
    """Archive an in-memory audio buffer as a PCM16 WAV plus sidecar.

    No-op (returns ``None``) when archiving is disabled or the buffer is
    empty.  Errors are logged and swallowed.
    """
    try:
        if not archive_enabled():
            return None
        try:
            sr = int(sample_rate)
        except (TypeError, ValueError):
            return None
        if sr <= 0:
            return None

        arr = np.asarray(audio)
        if arr.size == 0:
            return None
        if arr.ndim > 1:
            arr = arr.reshape(-1)
        arr = np.ascontiguousarray(arr, dtype=np.float32)
        duration = float(arr.shape[0]) / float(sr)

        source_tok = _sanitize_token(source, "unknown")
        model_tok = _sanitize_token(model, "unknown")
        directory = get_archive_dir()

        with _LOCK:
            directory.mkdir(parents=True, exist_ok=True)
            tmp = directory / f"{_TMP_PREFIX}{uuid.uuid4().hex}.tmp"
            try:
                sf.write(str(tmp), arr, sr, format="WAV", subtype="PCM_16")
                final = (
                    directory
                    / f"rec_{_timestamp_slug()}_{source_tok}_{model_tok}_"
                    f"{uuid.uuid4().hex[:8]}.wav"
                )
                os.replace(tmp, final)
            except Exception:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise
            _write_sidecar(
                final,
                timestamp=_now_iso(),
                source=source,
                model=model,
                sample_rate=sr,
                duration_seconds=round(duration, 6),
                request_id=request_id,
                original_filename=filename,
            )
            return final
    except Exception:
        logger.warning("Failed to archive recorded samples", exc_info=True)
        return None


def archive_upload(
    *,
    original_bytes=None,
    original_path=None,
    filename=None,
    source="remote",
    model,
    request_id=None,
) -> Optional[Path]:
    """Archive raw uploaded audio bytes or an uploaded file path.

    Returns the stored path or ``None`` on no-op/error.  The source file
    is stream-copied without preserving its mtime, so the stored file's
    mtime reflects when it entered the archive.
    """
    try:
        if not archive_enabled():
            return None
        if original_bytes is None and original_path is None:
            return None
        if original_bytes is not None and len(original_bytes) == 0:
            return None

        raw_name = filename
        if raw_name is None and original_path is not None:
            raw_name = Path(original_path).name
        ext = _pick_extension(raw_name)

        source_tok = _sanitize_token(source, "remote")
        model_tok = _sanitize_token(model, "unknown")
        directory = get_archive_dir()

        with _LOCK:
            if original_bytes is None:
                src_path = Path(original_path)
                try:
                    if not src_path.is_file():
                        logger.warning(
                            "Archive upload source is not a file: %s", src_path
                        )
                        return None
                except OSError:
                    return None
            directory.mkdir(parents=True, exist_ok=True)
            tmp = directory / f"{_TMP_PREFIX}{uuid.uuid4().hex}.tmp"
            try:
                if original_bytes is not None:
                    with open(tmp, "wb") as f:
                        f.write(original_bytes)
                        f.flush()
                        try:
                            os.fsync(f.fileno())
                        except OSError:
                            pass
                else:
                    shutil.copyfile(Path(original_path), tmp)
                final = (
                    directory
                    / f"rec_{_timestamp_slug()}_{source_tok}_{model_tok}_"
                    f"{uuid.uuid4().hex[:8]}{ext}"
                )
                os.replace(tmp, final)
            except Exception:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise
            _write_sidecar(
                final,
                timestamp=_now_iso(),
                source=source,
                model=model,
                sample_rate=None,
                duration_seconds=None,
                request_id=request_id,
                original_filename=None if raw_name is None else str(raw_name),
            )
            return final
    except Exception:
        logger.warning("Failed to archive uploaded audio", exc_info=True)
        return None


def archive_usage(directory=None) -> tuple[int, int]:
    """Return ``(audio_file_count, total_bytes)`` for ``rec_*`` audio files."""
    target = Path(directory) if directory is not None else get_archive_dir()
    try:
        entries = list(target.iterdir())
    except OSError:
        return 0, 0
    count = 0
    total = 0
    for entry in entries:
        try:
            name = entry.name
            if not name.startswith("rec_") or name.endswith(".json"):
                continue
            if entry.is_symlink() or not entry.is_file():
                continue
            size = entry.stat().st_size
        except OSError:
            continue
        count += 1
        total += int(size)
    return count, total


def _is_managed_file(entry: Path) -> bool:
    try:
        if not entry.name.startswith("rec_"):
            return False
        if entry.is_symlink() or not entry.is_file():
            return False
        return True
    except OSError:
        return False


def _try_delete_file(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("Could not delete archive file %s: %s", path, exc)
        return False


def _delete_sidecar_for(audio: Path) -> bool:
    sidecar = audio.with_suffix(".json")
    if not _is_managed_file(sidecar):
        return False
    return _try_delete_file(sidecar)


def _scan_managed(target: Path) -> tuple[list[Path], list[Path]]:
    try:
        entries = list(target.iterdir())
    except OSError:
        return [], []
    audios: list[Path] = []
    sidecars: list[Path] = []
    for entry in entries:
        if not _is_managed_file(entry):
            continue
        if entry.name.endswith(".json"):
            sidecars.append(entry)
        else:
            audios.append(entry)
    return audios, sidecars


def prune_archive(
    directory=None,
    *,
    retention_days=None,
    max_total_mb=None,
) -> dict:
    """Prune archived recordings by age and total size.

    Stats keys: ``deleted_age`` (recordings deleted for age),
    ``deleted_size`` (recordings deleted to stay under the size cap),
    ``deleted_orphans`` (sidecars deleted without an audio file),
    ``kept_count`` (recordings remaining), ``total_bytes`` (remaining
    audio + sidecar bytes).
    """
    stats = {
        "deleted_age": 0,
        "deleted_size": 0,
        "deleted_orphans": 0,
        "kept_count": 0,
        "total_bytes": 0,
    }
    try:
        if retention_days is None or max_total_mb is None:
            cfg = _load_archive_prefs()
            if retention_days is None:
                retention_days = cfg.retention_days
            if max_total_mb is None:
                max_total_mb = cfg.max_total_mb
        try:
            retention_days = int(retention_days)
        except (TypeError, ValueError):
            retention_days = 90
        if retention_days <= 0:
            retention_days = 90
        try:
            max_total_mb = int(max_total_mb)
        except (TypeError, ValueError):
            max_total_mb = 5120
        if max_total_mb <= 0:
            max_total_mb = 5120

        target = Path(directory) if directory is not None else get_archive_dir()

        with _LOCK:
            try:
                if not target.is_dir():
                    return stats
            except OSError:
                return stats

            audios, sidecars = _scan_managed(target)
            cutoff = time.time() - retention_days * 86400.0

            surviving_audios: list[Path] = []
            for audio in audios:
                try:
                    mtime = audio.stat().st_mtime
                except OSError:
                    continue
                if mtime < cutoff:
                    if _try_delete_file(audio):
                        stats["deleted_age"] += 1
                        _delete_sidecar_for(audio)
                    else:
                        try:
                            if audio.exists():
                                surviving_audios.append(audio)
                        except OSError:
                            pass
                else:
                    surviving_audios.append(audio)

            remaining_stems = {a.stem for a in surviving_audios}
            for sidecar in sidecars:
                if sidecar.stem not in remaining_stems:
                    if _try_delete_file(sidecar):
                        stats["deleted_orphans"] += 1

            # Re-scan to get current survivors and byte total (audio + sidecar).
            audios_now, sidecars_now = _scan_managed(target)
            audio_infos: list[tuple[float, Path, int]] = []
            sidecar_sizes: dict[str, int] = {}
            total = 0
            for entry in audios_now + sidecars_now:
                try:
                    st = entry.stat()
                except OSError:
                    continue
                total += int(st.st_size)
                if entry.name.endswith(".json"):
                    sidecar_sizes[entry.stem] = int(st.st_size)
                else:
                    audio_infos.append((st.st_mtime, entry, int(st.st_size)))

            cap = max_total_mb * 1024 * 1024
            if total > cap and audio_infos:
                audio_infos.sort(key=lambda item: item[0])  # oldest first
                newest = audio_infos[-1][1]
                for _mtime, audio, audio_size in audio_infos:
                    if total <= cap:
                        break
                    if audio == newest:
                        break
                    if not _try_delete_file(audio):
                        continue
                    stats["deleted_size"] += 1
                    total -= audio_size
                    if _delete_sidecar_for(audio):
                        total -= sidecar_sizes.get(audio.stem, 0)
                if total > cap:
                    logger.warning(
                        "Archive is %d bytes, still above cap %d bytes; "
                        "keeping newest recording %s",
                        total,
                        cap,
                        newest,
                    )

            # Final authoritative stats from disk.
            final_audios, final_sidecars = _scan_managed(target)
            final_total = 0
            for entry in final_audios + final_sidecars:
                try:
                    final_total += int(entry.stat().st_size)
                except OSError:
                    continue
            stats["kept_count"] = len(final_audios)
            stats["total_bytes"] = final_total
            return stats
    except Exception:
        logger.warning("Archive pruning failed", exc_info=True)
        return stats


def prune_archive_if_enabled(directory=None) -> dict:
    """Run :func:`prune_archive` only when archiving is enabled."""
    try:
        if not archive_enabled():
            return {}
        return prune_archive(directory)
    except Exception:
        logger.warning("Archive pruning failed", exc_info=True)
        return {}


__all__ = [
    "ARCHIVE_DIR",
    "PROJECT_ROOT",
    "archive_enabled",
    "archive_samples",
    "archive_upload",
    "archive_usage",
    "get_archive_dir",
    "prune_archive",
    "prune_archive_if_enabled",
]
