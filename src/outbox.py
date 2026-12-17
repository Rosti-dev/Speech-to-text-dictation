"""Offline outbox for dictation audio that was never transcribed.

When the host is unreachable at shutdown (or transcription fails
permanently), the audio is written to ``transcripts/pending_*.wav`` by
:meth:`src.main.Application._save_failed_audio`. On the next start the
application drains that folder: each file is transcribed with the
regular retry machinery, pasted (or handed to the host), added to
history, and deleted.

Request IDs and filter mode survive client retries/restarts. Host result
receipts remain bounded/in-memory; this is not an exactly-once paste guarantee
across host restarts or arbitrary crashes.
"""

from __future__ import annotations

import logging
import datetime
import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import List

logger = logging.getLogger(__name__)

# Prefix written by Application._save_failed_audio. Only files matching
# this pattern are drained; historical ``failed_*.wav`` debug artifacts
# from older versions are deliberately left alone.
PENDING_GLOB = "pending_*.wav"


def _store_request_id(path: Path, request_id: str, text_filters: bool = False) -> None:
    """Publish metadata atomically, before exposing a new pending WAV."""
    metadata = path.with_suffix(".json")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump({"request_id": request_id, "text_filters": text_filters}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, metadata)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _read_metadata(path: Path) -> dict:
    metadata = path.with_suffix(".json")
    if not metadata.exists():
        return {}
    try:
        payload = json.loads(metadata.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def is_delivered(path: Path) -> bool:
    """True when this item was delivered but could not be removed."""
    return _read_metadata(path).get("delivered") is True


def mark_delivered(path: Path) -> bool:
    """Durably stop a pending item from being delivered a second time.

    Written *after* the paste and *before* the unlink: Windows can hold
    a lock on the WAV (indexer, antivirus), and when the unlink fails
    the worker used to re-transcribe and re-paste the same text on every
    pass.  Returns False when the metadata cannot be written; the caller
    then backs off instead of spinning.
    """
    metadata = path.with_suffix(".json")
    temporary = None
    try:
        payload = _read_metadata(path)
        payload["delivered"] = True
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=metadata.parent,
            suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, metadata)
        return True
    except Exception:
        logger.warning("Could not mark %s delivered", path, exc_info=True)
        return False
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def cleanup_delivered(directory: Path) -> None:
    """Remove items that were marked delivered while still locked."""
    directory = Path(directory)
    if not directory.exists():
        return
    for path in directory.glob(PENDING_GLOB):
        if not is_delivered(path):
            continue
        try:
            path.unlink()
            path.with_suffix(".json").unlink(missing_ok=True)
        except OSError:
            pass  # still locked; try again next pass


def pending_request_id(path: Path) -> str:
    metadata = path.with_suffix(".json")
    if metadata.exists():
        payload = json.loads(metadata.read_text(encoding="utf-8"))
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
            raise ValueError("Invalid pending dictation request ID")
        return request_id
    # Upgrade a legacy recording once. The single outbox worker reuses this
    # identity across attempts, re-encoding, shutdown and subsequent starts.
    request_id = uuid.uuid4().hex
    _store_request_id(path, request_id)
    return request_id


def pending_text_filters(path: Path) -> bool:
    """Legacy IDs were sent without a filter header; retain that job scope."""
    payload = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    value = payload.get("text_filters", False)
    if not isinstance(value, bool):
        raise ValueError("Invalid pending dictation filter mode")
    return value


def save_pending(
    directory: Path, audio, sample_rate: int, request_id=None,
    *, text_filters: bool = False,
) -> Path:
    import soundfile as sf

    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    path = directory / f"pending_{stamp}_{uuid.uuid4().hex}.wav"
    temporary = path.with_suffix(".wav.tmp")
    try:
        sf.write(str(temporary), audio, sample_rate, format="WAV")
        _store_request_id(path, request_id or uuid.uuid4().hex, text_filters)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        path.with_suffix(".json").unlink(missing_ok=True)
        raise
    return path


def default_outbox_dir(project_root: Path) -> Path:
    """Folder holding recovered dictation files for ``project_root``."""
    return Path(project_root) / "transcripts"


def list_pending(directory: Path) -> List[Path]:
    """Pending dictation files, oldest first.

    Names are timestamp-prefixed (``pending_YYYYmmdd_HHMMSS.wav``) so a
    plain name sort is chronological. A missing directory means an
    empty outbox.
    """
    directory = Path(directory)
    if not directory.exists():
        return []
    # A delivered-but-locked item must never be queued again: the worker
    # would paste the same transcript twice.
    return sorted(
        path for path in directory.glob(PENDING_GLOB) if not is_delivered(path)
    )
