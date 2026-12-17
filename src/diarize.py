"""Speaker diarization client and transcript-alignment helpers.

Why this runs in a worker process
---------------------------------
NeMo's Sortformer modules must be imported before CUDA is initialized in
this Windows environment. Importing them after ``torch.cuda.is_available()``
triggers a heap-corruption crash (``0xC0000374``). The diarization worker
therefore imports NeMo first, then torch/soundfile, and the desktop app
never imports the diarization model into its own process. A model crash
can only take down the worker; dictation keeps working.

The protocol is one JSON object per line over the worker's stdin/stdout.
Model logs are redirected to stderr, so stdout stays machine-readable.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIARIZATION_MODEL = "nvidia/diar_streaming_sortformer_4spk-v2.1"


def _worker_executable() -> Path:
    """Prefer the project venv so the worker always has NeMo installed.

    The tray app can report the base interpreter in ``sys.executable``
    even when the venv's site-packages are active; spawning the venv
    python directly avoids a worker that cannot import NeMo.
    """
    if os.name == "nt":
        candidate = PROJECT_ROOT / "venv" / "Scripts" / "python.exe"
    else:
        candidate = PROJECT_ROOT / "venv" / "bin" / "python"
    if candidate.exists():
        return candidate

    executable = Path(sys.executable)
    if os.name == "nt" and executable.name.lower() == "pythonw.exe":
        console = executable.with_name("python.exe")
        if console.exists():
            return console
    return executable


class DiarizationError(RuntimeError):
    """Raised when the diarization worker is unavailable or fails."""


def parse_diarization_lines(lines: Iterable[str]) -> list[tuple[float, float, str]]:
    """Parse NeMo's ``"start end speaker_N"`` lines into tuples.

    Malformed or empty lines are ignored rather than failing the whole
    transcript. Intervals are sorted by start time.
    """
    turns: list[tuple[float, float, str]] = []
    for raw in lines or []:
        parts = str(raw).strip().split()
        if len(parts) < 3:
            continue
        try:
            start = float(parts[0])
            end = float(parts[1])
        except (TypeError, ValueError):
            continue
        speaker = parts[2].strip()
        if not speaker:
            continue
        if end < start:
            start, end = end, start
        turns.append((start, end, speaker))
    turns.sort(key=lambda item: (item[0], item[1]))
    return turns


def _speaker_label(speaker: str) -> str:
    """Turn ``speaker_0`` into ``Speaker 1`` for human-readable output."""
    value = str(speaker or "").strip()
    if not value:
        return "Speaker ?"
    lowered = value.lower()
    if lowered.startswith("speaker_"):
        suffix = value.split("_", 1)[1]
        try:
            return f"Speaker {int(suffix) + 1}"
        except (TypeError, ValueError):
            return value
    if lowered.startswith("speaker "):
        return value
    return value


def _format_timestamp(seconds: float) -> str:
    total = max(0.0, float(seconds))
    hours = int(total // 3600)
    minutes = int((total % 3600) // 60)
    secs = total % 60
    if hours:
        return f"{hours}:{minutes:02d}:{secs:06.3f}"
    return f"{minutes:02d}:{secs:06.3f}"


def _best_speaker(
    start: float, end: float, turns: list[tuple[float, float, str]]
) -> str:
    """Pick the speaker with the largest overlap, or the nearest turn."""
    midpoint = (start + end) / 2.0
    best_speaker = turns[0][2]
    best_overlap = -1.0
    for turn_start, turn_end, speaker in turns:
        overlap = max(0.0, min(end, turn_end) - max(start, turn_start))
        if overlap > best_overlap:
            best_overlap = overlap
            best_speaker = speaker
    if best_overlap > 0.0:
        return best_speaker

    def distance(turn: tuple[float, float, str]) -> float:
        turn_start, turn_end, _ = turn
        if turn_start <= midpoint <= turn_end:
            return 0.0
        return min(abs(midpoint - turn_start), abs(midpoint - turn_end))

    return min(turns, key=distance)[2]


def format_speaker_transcript(
    words: Iterable[dict[str, Any]],
    turns: Iterable[tuple[float, float, str]],
    *,
    include_timestamps: bool = True,
) -> str:
    """Merge word timestamps with speaker turns into labelled lines.

    ``words`` items use ``{"word", "start", "end"}`` seconds. ``turns``
    items use ``(start, end, speaker)`` seconds. Words with no matching
    turn are assigned to the nearest turn; with no turns at all the plain
    text is returned so a caller can fall back cleanly.
    """
    normalized: list[tuple[float, float, str]] = []
    for item in words or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("word") or "").strip()
        if not text:
            continue
        try:
            start = float(item["start"])
            end = float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if end < start:
            start, end = end, start
        normalized.append((start, end, text))
    normalized.sort(key=lambda entry: entry[0])

    if not normalized:
        return ""

    parsed_turns: list[tuple[float, float, str]] = []
    for turn in turns or []:
        if isinstance(turn, dict):
            values = (turn.get("start"), turn.get("end"), turn.get("speaker"))
        elif isinstance(turn, (tuple, list)) and len(turn) >= 3:
            values = (turn[0], turn[1], turn[2])
        else:
            continue
        try:
            start = float(values[0])
            end = float(values[1])
        except (TypeError, ValueError):
            continue
        speaker = str(values[2] or "").strip()
        if not speaker:
            continue
        if end < start:
            start, end = end, start
        parsed_turns.append((start, end, speaker))

    if not parsed_turns:
        return " ".join(text for _, _, text in normalized)

    groups: list[dict[str, Any]] = []
    current: Optional[dict[str, Any]] = None
    for start, end, text in normalized:
        speaker = _best_speaker(start, end, parsed_turns)
        if current is None or current["speaker"] != speaker:
            if current is not None:
                groups.append(current)
            current = {
                "speaker": speaker,
                "start": start,
                "end": end,
                "words": [text],
            }
        else:
            current["end"] = max(current["end"], end)
            current["words"].append(text)
    if current is not None:
        groups.append(current)

    lines: list[str] = []
    for group in groups:
        label = _speaker_label(group["speaker"])
        text = " ".join(group["words"]).strip()
        if not text:
            continue
        if include_timestamps:
            lines.append(
                f"{label} [{_format_timestamp(group['start'])} - "
                f"{_format_timestamp(group['end'])}]: {text}"
            )
        else:
            lines.append(f"{label}: {text}")
    return "\n".join(lines)


class DiarizationWorker:
    """Owns a short-lived subprocess that loads and runs the diarizer."""

    def __init__(
        self,
        model_id: str = DEFAULT_DIARIZATION_MODEL,
        *,
        startup_timeout: float = 600.0,
        request_timeout: float = 900.0,
    ) -> None:
        self.model_id = str(model_id or DEFAULT_DIARIZATION_MODEL)
        self.startup_timeout = float(startup_timeout)
        self.request_timeout = float(request_timeout)
        self._proc: Optional[subprocess.Popen[str]] = None
        self._stderr_file = None
        self._responses: "queue.Queue[Optional[dict[str, Any]]]" = queue.Queue()
        self._reader_thread: Optional[threading.Thread] = None
        self._next_id = 0
        self._lock = threading.Lock()
        self._closed = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._proc is not None:
            return
        if self._closed:
            # close() may race a shutdown during the first load. Never spawn
            # a child after the owner has already given up on this worker.
            raise DiarizationError("Diarization worker is closed")
        # A fresh object should start clean; a reused one must not consume a
        # stale EOF/error left by the previous child.
        self._responses = queue.Queue()

        executable = _worker_executable()

        try:
            from src.utils.logging import get_log_dir

            logs_dir = get_log_dir()
        except Exception:  # noqa: BLE001 - fall back to the project tree
            logs_dir = PROJECT_ROOT / "logs"
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            stderr_path = logs_dir / "diarize_worker.stderr.log"
            self._stderr_file = open(stderr_path, "a", encoding="utf-8")
        except OSError as exc:
            self._stderr_file = None
            raise DiarizationError(
                f"Could not open diarization worker log: {exc}"
            ) from exc

        env = os.environ.copy()
        env["SRS_DIARIZATION_MODEL"] = self.model_id
        env["PYTHONUNBUFFERED"] = "1"

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                [str(executable), "-m", "src.diarize_worker"],
                cwd=str(PROJECT_ROOT),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._stderr_file,
                text=True,
                encoding="utf-8",
                bufsize=1,
                env=env,
                creationflags=creationflags,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced as a feature error
            self.close()
            raise DiarizationError(f"Could not start diarization worker: {exc}") from exc

        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="DiarizationWorkerReader",
            daemon=True,
        )
        self._reader_thread.start()

        try:
            ready = self._receive(self.startup_timeout)
        except Exception:
            # Do not leave the child (and its GPU memory) behind when
            # startup times out or the reader dies.
            self.close()
            raise
        if not isinstance(ready, dict) or not ready.get("ready"):
            error = ""
            if isinstance(ready, dict):
                error = str(ready.get("error") or "")
            self.close()
            raise DiarizationError(
                "Diarization worker did not become ready"
                + (f": {error}" if error else "")
            )
        logger.info(
            "Diarization worker ready: model=%s device=%s",
            ready.get("model"),
            ready.get("device"),
        )

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self._responses.put(None)
            return
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("Ignoring non-JSON diarization output: %r", line[:200])
                    continue
                self._responses.put(payload)
        except Exception:  # noqa: BLE001 - process teardown
            logger.debug("Diarization reader stopped", exc_info=True)
        finally:
            self._responses.put(None)

    def _send(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise DiarizationError("Diarization worker is not running")
        try:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
        except Exception as exc:  # noqa: BLE001
            raise DiarizationError(f"Diarization worker write failed: {exc}") from exc

    def _receive(self, timeout: float) -> Optional[dict[str, Any]]:
        try:
            return self._responses.get(timeout=timeout)
        except queue.Empty:
            raise DiarizationError(
                f"Diarization worker timed out after {timeout:.0f}s"
            ) from None

    def _request(self, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            payload = dict(payload)
            payload["id"] = request_id
            try:
                self._send(payload)
            except DiarizationError:
                self.close()
                raise
            deadline = time.monotonic() + timeout
            while True:
                remaining = max(0.01, deadline - time.monotonic())
                try:
                    response = self._receive(remaining)
                except DiarizationError:
                    # A timed-out worker is still busy on this request; it
                    # would make the next request wait another full timeout.
                    # Kill it so the next call fails fast (and the adapter
                    # can start a fresh worker).
                    self.close()
                    raise
                if response is None:
                    self.close()
                    raise DiarizationError(
                        "Diarization worker exited unexpectedly"
                    )
                if not isinstance(response, dict):
                    self.close()
                    raise DiarizationError(
                        "Diarization worker returned a non-object response"
                    )
                if response.get("id") != request_id:
                    # Ignore anything not belonging to this request.
                    continue
                if not response.get("ok"):
                    raise DiarizationError(
                        str(response.get("error") or "Diarization failed")
                    )
                return response

    @property
    def is_running(self) -> bool:
        """True while the worker process is alive."""
        proc = self._proc
        if proc is None:
            return False
        try:
            return proc.poll() is None
        except Exception:  # noqa: BLE001 - treat a broken handle as dead
            return False

    def diarize(self, audio: Any) -> list[tuple[float, float, str]]:
        """Return ``(start, end, speaker)`` turns for a 16 kHz mono array."""
        import soundfile as sf

        if self._proc is None:
            raise DiarizationError("Diarization worker is not running")

        tmp_name = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp_name = tmp.name
            sf.write(tmp_name, audio, 16000, format="WAV")
            # A wedged request must not hold the global transcription lock
            # for the full 15-minute ceiling when the clip is short. Give
            # the worker a duration-aware budget with a floor.
            duration = float(len(audio)) / 16000.0
            timeout = max(
                60.0,
                min(self.request_timeout, duration * 2.0 + 60.0),
            )
            response = self._request(
                {"cmd": "diarize", "wav": tmp_name}, timeout
            )
            return parse_diarization_lines(response.get("segments") or [])
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def close(self) -> None:
        self._closed = True
        proc = self._proc
        self._proc = None
        if proc is not None:
            # If a request is in flight, do not write another JSON object
            # into stdin (it could interleave with the request) -- just
            # stop the child. An idle worker gets the polite quit first.
            busy = self._lock.locked()
            try:
                if proc.poll() is None and proc.stdin is not None and not busy:
                    try:
                        proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                        proc.stdin.flush()
                        proc.wait(timeout=1.0)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
            finally:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=1.0)
                except Exception:  # noqa: BLE001 - teardown must not raise
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
                for stream in (proc.stdin, proc.stdout):
                    try:
                        if stream is not None:
                            stream.close()
                    except Exception:  # noqa: BLE001
                        pass
        if self._stderr_file is not None:
            try:
                self._stderr_file.close()
            except Exception:  # noqa: BLE001
                pass
            self._stderr_file = None
