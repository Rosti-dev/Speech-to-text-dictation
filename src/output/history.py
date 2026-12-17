"""Dictation history manager with JSON persistence."""

import json
import logging
import os
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from threading import RLock
from typing import List, Optional, Tuple
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class StreamingEntry:
    text: str
    timestamp: datetime
    session_id: str

    def to_dict(self) -> dict:
        return {
            "text": self.text,
            "timestamp": self.timestamp.isoformat(),
            "session_id": self.session_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "StreamingEntry":
        return cls(
            text=data["text"],
            timestamp=datetime.fromisoformat(data["timestamp"]),
            session_id=data["session_id"],
        )


class StreamingHistoryManager:
    """In-memory history manager for streaming sessions. NOT persisted."""

    def __init__(self, max_sessions: int = 10) -> None:
        self._sessions: deque[StreamingEntry] = deque(maxlen=max_sessions)
        self._max_sessions = max_sessions
        self._session_counter = 0

    def add_session(self, transcript: str) -> str:
        """Add a streaming session transcript. Returns session_id."""
        if not transcript or not transcript.strip():
            return ""

        self._session_counter += 1
        session_id = f"session_{self._session_counter}"
        entry = StreamingEntry(
            text=transcript.strip(),
            timestamp=datetime.now(),
            session_id=session_id,
        )
        self._sessions.append(entry)
        logger.debug("Streaming session added: %s (%d chars)", session_id, len(transcript))
        return session_id

    def get_sessions(self) -> List[StreamingEntry]:
        """Return all sessions, oldest first."""
        return list(self._sessions)

    def clear(self) -> None:
        self._sessions.clear()
        logger.info("Streaming history cleared")


@dataclass
class DictationEntry:
    text: str
    timestamp: datetime
    model: str

    def to_dict(self) -> dict:
        return {
            "text": self.text,
            "timestamp": self.timestamp.isoformat(),
            "model": self.model,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DictationEntry":
        return cls(
            text=data["text"],
            timestamp=datetime.fromisoformat(data["timestamp"]),
            model=data["model"],
        )


def _get_history_path() -> Path:
    """Get the path to the history JSON file."""
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home()))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    config_dir = base / "speechrecognition"
    config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir / "history.json"


class HistoryManager:
    def __init__(self, max_entries: int = 50, persist_path: Optional[Path] = None) -> None:
        self._history: deque[DictationEntry] = deque(maxlen=max_entries)
        self._persist_path = persist_path or _get_history_path()
        self._max_entries = max_entries
        # Serializes add/clear/save/load: history is written from
        # several threads (batch processing, streaming finalizer, the
        # offline outbox). Without this, two concurrent saves could
        # interleave and corrupt the JSON file. Reentrant because
        # ``add``/``clear`` call ``save``.
        self._lock = RLock()
        self.load()

    def _entry_to_dict(self, entry: DictationEntry) -> dict:
        return entry.to_dict()

    def _dict_to_entry(self, data: dict) -> DictationEntry:
        return DictationEntry.from_dict(data)

    def save(self) -> None:
        """Save history to JSON file."""
        try:
            with self._lock:
                data = {
                    "entries": [self._entry_to_dict(e) for e in self._history],
                    "version": 1,
                }
                with open(self._persist_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
            logger.debug("History saved to %s", self._persist_path)
        except Exception:
            logger.exception("Failed to save history to %s", self._persist_path)

    def load(self) -> None:
        """Load history from JSON file, or start fresh if missing/corrupt."""
        if not self._persist_path.exists():
            logger.debug("No history file found, starting fresh")
            return

        try:
            with self._lock:
                with open(self._persist_path, "r", encoding="utf-8") as f:
                    data = json.load(f)

                entries_data = data.get("entries", [])
                self._history.clear()

                for entry_data in entries_data[-self._max_entries:]:
                    try:
                        entry = self._dict_to_entry(entry_data)
                        self._history.append(entry)
                    except Exception:
                        continue
            logger.info("History loaded: %d entries", len(self._history))
        except Exception:
            logger.warning("Failed to load history, starting fresh")
            self._history.clear()

    def add(self, text: str, model: str) -> Optional[DictationEntry]:
        """Append a history entry. Returns the entry, or None if skipped."""
        if not text or not text.strip():
            return None
        entry = DictationEntry(
            text=text.strip(),
            timestamp=datetime.now(),
            model=model,
        )
        with self._lock:
            self._history.append(entry)
        logger.debug(
            "History entry added: model=%s, %d chars (%d words)",
            model,
            len(entry.text),
            len(entry.text.split()),
        )
        self.save()
        return entry

    def update_last(self, entry: DictationEntry, text: str) -> bool:
        """Replace the newest entry's text, but only if it is still `entry`.

        Used by the host-side remote-chunk recorder: consecutive chunks
        of one client session update a single growing entry instead of
        one fragment entry per chunk. Returns True when the entry was
        updated (caller must NOT add), False when the newest entry is
        something else now (caller should add a fresh entry).
        """
        text = (text or "").strip()
        if not text:
            return True  # nothing to record; treat as handled
        with self._lock:
            if len(self._history) and self._history[-1] is entry:
                entry.text = text
                entry.timestamp = datetime.now()
            else:
                return False
        self.save()
        return True

    def get_recent(self, n: int = 50) -> List[DictationEntry]:
        with self._lock:
            items = list(self._history)
        return items[-n:]

    def clear(self) -> None:
        with self._lock:
            self._history.clear()
        self.save()
        logger.info("History cleared")

    def __len__(self) -> int:
        return len(self._history)
