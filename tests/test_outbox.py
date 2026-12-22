"""Offline outbox: recovered dictation from a previous run.

``Application._save_failed_audio`` writes ``transcripts/pending_*.wav``
instead of dropping the audio; ``_outbox_worker_loop`` drains the folder
one file at a time while the app is idle, delivering the transcript
(paste + history) and deleting the file. Historical ``failed_*.wav``
debug artifacts are deliberately ignored.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import soundfile as sf

from src import main as main_module
from src.outbox import default_outbox_dir, list_pending
from src.state import AppState


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestListPending:
    def test_orders_oldest_first_and_ignores_non_pending(self, tmp_path):
        (tmp_path / "pending_20260101_000002.wav").write_bytes(b"b")
        (tmp_path / "pending_20260101_000001.wav").write_bytes(b"a")
        # Historical debug artifacts must never be drained.
        (tmp_path / "failed_20260101_000003.wav").write_bytes(b"old")
        (tmp_path / "other.wav").write_bytes(b"x")

        names = [p.name for p in list_pending(tmp_path)]
        assert names == [
            "pending_20260101_000001.wav",
            "pending_20260101_000002.wav",
        ]

    def test_missing_directory_is_empty(self, tmp_path):
        assert list_pending(tmp_path / "nope") == []

    def test_default_outbox_dir(self, tmp_path):
        assert default_outbox_dir(tmp_path) == tmp_path / "transcripts"


# ---------------------------------------------------------------------------
# Application-level delivery
# ---------------------------------------------------------------------------


def _make_outbox_app(outbox_dir: Path):
    """Minimal Application shim for outbox tests."""
    from src.main import Application

    app = Application.__new__(Application)
    app.config = SimpleNamespace(
        audio=SimpleNamespace(sample_rate=16000),
        output=SimpleNamespace(clipboard_restore_delay=0.0),
        model=SimpleNamespace(active="parakeet"),
    )
    app.state = SimpleNamespace(state=AppState.IDLE)
    app._pending_streaming_start = False
    app._shutdown_event = threading.Event()
    app._outbox_wake = threading.Event()
    app._outbox_thread = None
    app.transcription = MagicMock()
    app.transcription.transcribe.return_value = "recovered text"
    app.tray = MagicMock()
    app.history = MagicMock()
    app.logger = MagicMock()
    app._last_transcription = ""
    app._last_activity_time = 0.0
    app._update_floating_text = MagicMock()
    app._queue_local_remote_text = MagicMock()
    app._is_remote_client_output_host = lambda: False
    app._apply_text_filters = lambda text: text
    app._outbox_dir = lambda: outbox_dir
    return app


def _write_pending(directory: Path, name: str = "pending_20260101_000000.wav") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    sf.write(str(path), np.full(1600, 0.1, dtype=np.float32), 16000)
    return path


class TestSaveFailedAudio:
    def test_writes_pending_file_and_wakes_worker(self, tmp_path, monkeypatch):
        app = _make_outbox_app(tmp_path)
        monkeypatch.setattr(main_module, "PROJECT_ROOT", tmp_path)

        app._save_failed_audio(np.zeros(1600, dtype=np.float32))

        saved = list((tmp_path / "transcripts").glob("pending_*.wav"))
        assert len(saved) == 1
        assert app._outbox_wake.is_set()


class TestOutboxDeliver:
    def test_delivers_pastes_and_deletes(self, tmp_path):
        app = _make_outbox_app(tmp_path)
        path = _write_pending(tmp_path)

        with patch("src.main.paste_text") as paste_text:
            app._outbox_deliver(path)

        assert not path.exists()
        paste_text.assert_called_once()
        assert paste_text.call_args.args[0] == "recovered text"
        app.tray.set_last_text.assert_called_once_with("recovered text")
        app.history.add.assert_called_once_with("recovered text", "parakeet")

    def test_remote_output_mode_lets_host_paste_but_keeps_history(self, tmp_path):
        app = _make_outbox_app(tmp_path)
        app._is_remote_client_output_host = lambda: True
        path = _write_pending(tmp_path)

        with (
            patch("src.main.paste_text") as paste_text,
            patch(
                "src.output.clipboard.copy_to_clipboard", return_value=True
            ) as copy_to_clipboard,
        ):
            app._outbox_deliver(path)

        assert not path.exists()
        paste_text.assert_not_called()
        # Recovered text is always recorded locally, even when the host
        # did the pasting (same rule as streaming chunks).
        app.history.add.assert_called_once_with("recovered text", "parakeet")
        # ...and stays on this device's clipboard too.
        copy_to_clipboard.assert_called_once_with("recovered text")

    def test_empty_transcript_is_success_and_file_leaves_queue(self, tmp_path):
        app = _make_outbox_app(tmp_path)
        app.transcription.transcribe.return_value = ""
        path = _write_pending(tmp_path)

        with patch("src.main.paste_text") as paste_text:
            app._outbox_deliver(path)

        assert not path.exists()
        paste_text.assert_not_called()
        app.history.add.assert_not_called()

    def test_transient_failure_is_retried_by_machinery(self, tmp_path):
        """``_transcribe_with_retry`` holds the file until the host
        returns; the file must survive a retryable error + shutdown."""
        app = _make_outbox_app(tmp_path)
        app.transcription.transcribe.side_effect = RuntimeError(
            "API endpoint is not reachable: https://host"
        )
        path = _write_pending(tmp_path)

        # Shutdown is already requested, so the retry wait returns
        # immediately and the audio is left for the next start instead
        # of being deleted.
        app._shutdown_event.set()
        with patch("src.main.paste_text") as paste_text:
            try:
                app._outbox_deliver(path)
            except RuntimeError:
                pass

        assert path.exists()
        paste_text.assert_not_called()


class TestOutboxWorkerLoop:
    def test_drains_pending_file_then_exits_on_shutdown(self, tmp_path):
        app = _make_outbox_app(tmp_path)
        path = _write_pending(tmp_path)

        def deliver_then_stop(*_args, **_kwargs):
            app._shutdown_event.set()

        with patch("src.main.paste_text", side_effect=deliver_then_stop):
            app._outbox_worker_loop()

        assert not path.exists()
        app.history.add.assert_called_once()

    def test_waits_while_recording(self, tmp_path):
        app = _make_outbox_app(tmp_path)
        app.state = SimpleNamespace(state=AppState.RECORDING)
        path = _write_pending(tmp_path)

        with patch("src.main.paste_text") as paste_text:
            thread = threading.Thread(target=app._outbox_worker_loop, daemon=True)
            thread.start()
            time.sleep(0.3)
            app._shutdown_event.set()
            app._outbox_wake.set()
            thread.join(timeout=3.0)

        assert not thread.is_alive()
        assert path.exists()
        paste_text.assert_not_called()

class TestNoDuplicateDelivery:
    def test_locked_file_is_marked_delivered_and_never_repasted(self, tmp_path):
        """A locked WAV used to be re-transcribed and re-pasted every pass."""
        import os
        import stat

        app = _make_outbox_app(tmp_path)
        path = _write_pending(tmp_path)

        with patch("src.main.paste_text") as paste_text:
            os.chmod(path, stat.S_IREAD)
            try:
                app._outbox_deliver(path)
            finally:
                os.chmod(path, stat.S_IWRITE)

        paste_text.assert_called_once()
        assert path.exists()  # the lock kept it on disk...
        assert list_pending(tmp_path) == []  # ...but it must not be queued

    def test_cleanup_delivered_removes_the_marked_file(self, tmp_path):
        from src.outbox import cleanup_delivered, is_delivered, mark_delivered

        path = _write_pending(tmp_path)
        assert mark_delivered(path)
        assert is_delivered(path)
        assert list_pending(tmp_path) == []

        cleanup_delivered(tmp_path)
        assert not path.exists()

    def test_a_permanently_failing_file_is_quarantined_not_blocking(self, tmp_path, monkeypatch):
        """One corrupt head file must not starve every later dictation."""
        app = _make_outbox_app(tmp_path)
        bad = _write_pending(tmp_path, "pending_20260101_000001.wav")
        good = _write_pending(tmp_path, "pending_20260101_000002.wav")
        monkeypatch.setattr(main_module, "_OUTBOX_MAX_ATTEMPTS", 2)
        monkeypatch.setattr(main_module, "_OUTBOX_FAILURE_BASE_SECONDS", 0.01)

        real_deliver = app._outbox_deliver

        def deliver(path):
            if path.name == bad.name:
                raise ValueError("corrupt pending dictation")
            return real_deliver(path)

        app._outbox_deliver = deliver
        thread = threading.Thread(target=app._outbox_worker_loop, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 10
            while time.time() < deadline and good.exists():
                time.sleep(0.02)
            assert not good.exists(), "the good dictation was never delivered"
            assert (tmp_path / (bad.name + ".failed")).exists()
        finally:
            app._shutdown_event.set()
            app._outbox_wake.set()
            thread.join(timeout=5)
