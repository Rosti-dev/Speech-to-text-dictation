"""Regression tests for two field bugs found in the streaming client:

1. **Stale finalizer paste.** A finalizer from a session stopped before
   the model reloaded kept waiting on the model (up to 300s) while a NEW
   session started. When the model finally loaded it transcribed the OLD
   session's tail and pasted it into the new session (observed: a 59-char
   tail pasted 78s after stop, right as the next session began). The
   finalizer now re-checks the session id AFTER the model wait.

2. **Host model unload churn.** Enabling Remote Mode unloaded the host's
   parakeet model even though the host serves /asr with it, forcing a
   79s reload before the next request. The unload is now skipped while
   the API host is running.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from src.main import Application


def _bare_app() -> Application:
    """A bare Application instance with just the finalizer state wired up."""
    app = Application.__new__(Application)
    app._streaming_lock = threading.RLock()
    app._streaming_transcribe_lock = threading.Lock()
    app._streaming_finalize_lock = threading.RLock()
    app._streaming_processed_samples = 0
    app._streaming_text_parts = []
    app._streaming_session_id = 1
    app._streaming_finalize_thread = None
    app._streaming_finalize_session = None
    app._shutdown_event = threading.Event()
    app._streaming_active = True
    app._model_is_loaded = True
    app.vad = SimpleNamespace(is_loaded=False)
    app.config = SimpleNamespace(
        model=SimpleNamespace(active="parakeet"),
        audio=SimpleNamespace(sample_rate=16000),
        output=SimpleNamespace(clipboard_restore_delay=0.5),
    )
    app.tray = SimpleNamespace(
        set_model_ready=lambda *a, **k: None,
        set_last_text=lambda *a, **k: None,
        update_menu=lambda *a, **k: None,
    )
    app.transcription = MagicMock()
    app.transcription.transcribe.return_value = "tail text"
    app.logger = SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
        debug=lambda *a, **k: None,
        exception=lambda *a, **k: None,
    )
    app._is_remote_client_output_host = lambda: False
    app._save_failed_audio = lambda *a, **k: None
    app._queue_local_remote_text = MagicMock()
    app._finalize_streaming_history = MagicMock()
    return app


class TestFinalizerSessionGuard:
    @pytest.mark.parametrize("enabled,expected", [
        (True, "hello world. Er kommt um 8 Uhr."),
        (False, "uh hello Uh world. Er kommt um 8 Uhr."),
    ])
    def test_final_tail_filters_before_paste_and_history(self, enabled, expected, monkeypatch):
        from src.user_prefs import update_pref

        update_pref(filter_filler_uh=enabled)
        app = _bare_app()
        app._wait_for_model_ready = lambda timeout: True
        app.transcription.transcribe.return_value = "uh hello Uh world. Er kommt um 8 Uhr."
        with patch("src.main.paste_text") as paste:
            app._streaming_finalize_async(
                np.ones(16000, dtype=np.float32), session_id=1, processed=0,
                parts=[], parts_offset=0,
            )
        assert paste.call_args.args[0] == expected
        assert app._last_transcription == expected
        app._finalize_streaming_history.assert_called_once_with([expected])

    def test_filler_only_tail_is_not_pasted_or_added_to_history(self):
        from src.user_prefs import update_pref

        update_pref(filter_filler_uh=True)
        app = _bare_app()
        app._wait_for_model_ready = lambda timeout: True
        app.transcription.transcribe.return_value = "Uh uh."
        with patch("src.main.paste_text") as paste:
            app._streaming_finalize_async(
                np.ones(16000, dtype=np.float32), session_id=1, processed=0,
                parts=[], parts_offset=0,
            )
        paste.assert_not_called()
        app._finalize_streaming_history.assert_called_once_with([])

    def test_stale_tail_not_transcribed_when_session_changed_during_wait(self):
        app = _bare_app()
        audio = np.zeros(16000 * 5, dtype=np.float32)

        def _wait_and_start_new_session(timeout):
            # A NEW streaming session begins while the finalizer waits
            # for the model -- the observed 78s stale-paste scenario.
            app._streaming_session_id = 2
            return True

        app._wait_for_model_ready = _wait_and_start_new_session

        with patch("src.main.paste_text") as paste:
            app._streaming_finalize_async(
                audio, session_id=1, processed=0, parts=["old chunk"], parts_offset=1
            )

        # The stale tail must never be transcribed nor pasted, but the old
        # session's history is still finalized (nothing is lost).
        app.transcription.transcribe.assert_not_called()
        paste.assert_not_called()
        app._finalize_streaming_history.assert_called_once()

    def test_current_session_tail_still_transcribed_and_pasted(self):
        app = _bare_app()
        audio = np.zeros(16000 * 5, dtype=np.float32)
        app._wait_for_model_ready = lambda timeout: True

        with patch("src.main.paste_text") as paste:
            app._streaming_finalize_async(
                audio, session_id=1, processed=0, parts=[], parts_offset=0
            )

        # When the session is unchanged the normal tail flow still runs.
        app.transcription.transcribe.assert_called_once()
        paste.assert_called_once()

    def test_remote_mode_tail_recorded_in_history_not_pasted(self):
        """Remote-output sessions must still build client history: the
        host pastes, but an empty parts list used to leave tray History
        (and Copy Last) blank after every remote session."""
        app = _bare_app()
        app._is_remote_client_output_host = lambda: True
        audio = np.zeros(16000 * 5, dtype=np.float32)
        app._wait_for_model_ready = lambda timeout: True

        with patch("src.main.paste_text") as paste:
            app._streaming_finalize_async(
                audio, session_id=1, processed=0, parts=["old chunk"], parts_offset=1
            )

        paste.assert_not_called()
        app.transcription.transcribe.assert_called_once()
        app._finalize_streaming_history.assert_called_once()
        assert app._finalize_streaming_history.call_args.args[0] == [
            "old chunk",
            "tail text",
        ]

    def test_session_moved_on_before_transcribe_keeps_chunks(self):
        """A finalizer that waited on the transcribe lock while newer
        sessions started must still write its session's chunks to
        history (only the stale tail is discarded)."""
        app = _bare_app()
        app._streaming_session_id = 5  # newer session already active
        audio = np.zeros(16000 * 5, dtype=np.float32)

        with patch("src.main.paste_text") as paste:
            app._streaming_finalize_async(
                audio, session_id=4, processed=0, parts=["old chunk"], parts_offset=1
            )

        app.transcription.transcribe.assert_not_called()
        paste.assert_not_called()
        app._finalize_streaming_history.assert_called_once_with(["old chunk"])


class TestFinalizerSkipPreservesSessions:
    """The old skip-on-lock-contention silently dropped the whole new
    session whenever an older finalizer was stuck in flight (field
    observation: every stop logged "skipping duplicate", no output ever)."""

    def _hold_finalize_lock(self, app):
        """Hold the finalize lock from a DIFFERENT thread (production
        shape). The lock is an RLock -- acquiring it from the calling
        thread would succeed reentrantly and defeat the test."""
        holder_ready = threading.Event()
        release_holder = threading.Event()

        def _holder():
            app._streaming_finalize_lock.acquire()
            try:
                holder_ready.set()
                release_holder.wait(timeout=10)
            finally:
                app._streaming_finalize_lock.release()

        thread = threading.Thread(target=_holder, daemon=True)
        thread.start()
        assert holder_ready.wait(timeout=5.0)
        return thread, release_holder

    def test_older_finalizer_in_flight_runs_new_session_detached(self):
        app = _bare_app()
        app._streaming_finalize_session = 1
        holder, release_holder = self._hold_finalize_lock(app)
        try:
            done = threading.Event()
            base = app._finalize_streaming_history

            def _record(parts=None):
                base(parts)
                done.set()

            app._finalize_streaming_history = MagicMock(side_effect=_record)

            app._start_streaming_finalizer(
                np.zeros(1600, dtype=np.float32),
                session_id=2,
                processed=0,
                parts=["kept"],
                parts_offset=0,
            )

            # The detached finalizer must finalize the new session's
            # chunks instead of dropping them.
            assert done.wait(timeout=5.0), "detached finalizer did not run"
        finally:
            release_holder.set()
            holder.join(timeout=5.0)

        args, _ = app._finalize_streaming_history.call_args
        assert args[0] == ["kept"]
        # Bookkeeping still belongs to the registered (older) finalizer.
        assert app._streaming_finalize_session == 1

    def test_same_session_duplicate_still_skipped(self):
        app = _bare_app()
        app._streaming_finalize_session = 3
        holder, release_holder = self._hold_finalize_lock(app)
        try:
            app._start_streaming_finalizer(
                np.zeros(1600, dtype=np.float32),
                session_id=3,
                processed=0,
                parts=[],
                parts_offset=0,
            )
            time.sleep(0.2)
        finally:
            release_holder.set()
            holder.join(timeout=5.0)

        # A genuine duplicate of the in-flight session is still skipped.
        app._finalize_streaming_history.assert_not_called()
        assert app._streaming_finalize_thread is None


class TestHostLivenessMonitor:
    def _monitor_app(self):
        app = Application.__new__(Application)
        app._running = True
        app._shutdown_event = threading.Event()
        app._model_is_loaded = True
        app._client_is_connecting = False
        app._host_liveness_thread = None
        app._host_liveness_interval = 30.0
        app.config = SimpleNamespace(model=SimpleNamespace(active="api_endpoint"))
        app.transcription = MagicMock()
        app.transcription._adapter.check_host_alive.return_value = True
        app.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        )
        app._update_tray_state = MagicMock()
        app._retry_api_endpoint_async = MagicMock()
        app._api_endpoint_kwargs = lambda: {"url": "https://host:9000"}
        return app

    def test_alive_probe_keeps_monitoring(self):
        app = self._monitor_app()
        assert app._host_liveness_check_once() is True
        assert app._model_is_loaded is True
        assert app._client_is_connecting is False
        app._retry_api_endpoint_async.assert_not_called()

    def test_dead_probe_flips_disconnected_and_schedules_retry(self):
        app = self._monitor_app()
        app.transcription._adapter.check_host_alive.return_value = False

        assert app._host_liveness_check_once() is False
        assert app._model_is_loaded is False
        assert app._client_is_connecting is True
        app._update_tray_state.assert_called_once()
        app._retry_api_endpoint_async.assert_called_once()

    def test_monitor_thread_not_duplicated(self):
        app = self._monitor_app()
        app._start_host_liveness_monitor()
        first = app._host_liveness_thread
        assert first is not None and first.is_alive()

        app._start_host_liveness_monitor()
        assert app._host_liveness_thread is first


class TestMidDictationConnectionFailure:
    """A host that dies MID-DICTATION must flip the client to the red
    disconnected state immediately -- not keep showing green "recording
    via host" while every chunk POST fails."""

    def _app(self, active_model: str = "api_endpoint"):
        app = Application.__new__(Application)
        app.config = SimpleNamespace(model=SimpleNamespace(active=active_model))
        app._client_is_connecting = False
        app._last_client_connect_error = None
        app._model_is_loaded = True
        app.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        )
        app._update_tray_state = MagicMock()
        app._retry_api_endpoint_async = MagicMock()
        return app

    def test_failure_flips_client_disconnected(self):
        app = self._app()
        app._note_client_connection_failure(RuntimeError("connection timed out"))

        assert app._client_is_connecting is True
        assert app._model_is_loaded is False
        assert "timed out" in app._last_client_connect_error
        app._update_tray_state.assert_called_once()
        app._retry_api_endpoint_async.assert_called_once()

    def test_local_model_failures_do_not_touch_client_state(self):
        app = self._app(active_model="parakeet")
        app._note_client_connection_failure(RuntimeError("boom"))

        assert app._client_is_connecting is False
        assert app._model_is_loaded is True
        app._update_tray_state.assert_not_called()
        app._retry_api_endpoint_async.assert_not_called()

    def test_recording_tray_shows_red_when_connection_dead(self):
        from src.main import AppState

        app = Application.__new__(Application)
        app.state = SimpleNamespace(state=AppState.RECORDING)
        app.config = SimpleNamespace(model=SimpleNamespace(active="api_endpoint"))
        app._client_is_connecting = True
        app._last_client_connect_error = "timeout"
        app._model_is_loaded = False
        app._client_host_loading = False
        seen = []
        app.tray = SimpleNamespace(set_state=lambda s, **k: seen.append(s))

        # The recording branch of _update_tray_state; stub everything the
        # earlier branches might touch.
        app._model_is_loading = False
        app._is_in_error_window = lambda: False
        app._client_host_loading = False
        app.host = SimpleNamespace(is_running=False)
        app._update_floating_state = lambda: None
        app._update_tray_state()

        assert seen[-1] == "client_disconnected"


class TestTranscribeWithRetry:
    """Mid-dictation host dropouts must never truncate a session:
    failed audio is held and retried until the host returns."""

    def _app(self):
        app = Application.__new__(Application)
        app.config = SimpleNamespace(model=SimpleNamespace(active="api_endpoint"))
        app._client_is_connecting = False
        app._last_client_connect_error = None
        app._model_is_loaded = True
        app._shutdown_event = threading.Event()
        app.transcription = MagicMock()
        app.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        )
        app._update_tray_state = MagicMock()
        app._retry_api_endpoint_async = MagicMock()
        # Real backoff sleeps would slow tests; shrink to nothing.
        app._TRANSCRIBE_RETRY_BASE_SECONDS = 0.001
        app._TRANSCRIBE_RETRY_MAX_SECONDS = 0.002
        return app

    def test_classification(self):
        import urllib.error

        app = self._app()
        cls = app._is_retryable_transcription_error
        assert cls(urllib.error.URLError("conn refused")) is True
        assert cls(TimeoutError("timed out")) is True
        assert cls(ConnectionError("reset")) is True
        assert cls(RuntimeError(
            "API endpoint request failed: <urlopen error timeout>"
        )) is True
        assert cls(RuntimeError(
            "Host https://x is reachable but its model is still loading."
        )) is True
        assert cls(RuntimeError("API endpoint returned HTTP 500: boom")) is True
        # Permanent errors must NOT loop.
        assert cls(RuntimeError("API endpoint returned HTTP 401: bad token")) is False
        assert cls(ValueError("bad audio")) is False

    def test_retries_until_success(self):
        app = self._app()
        responses = iter([
            RuntimeError("API endpoint request failed: timeout"),
            RuntimeError("API endpoint request failed: refused"),
            "finally",
        ])

        def _fake(audio, **kwargs):
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result

        app.transcription.transcribe.side_effect = _fake
        text = app._transcribe_with_retry(b"x", source="t")
        assert text == "finally"
        assert app._client_is_connecting is True
        assert app._retry_api_endpoint_async.call_count == 2

    def test_stop_event_interrupts_retry(self):
        app = self._app()
        stop = threading.Event()
        stop.set()

        def _fail(audio, **kwargs):
            raise RuntimeError("API endpoint request failed: timeout")

        app.transcription.transcribe.side_effect = _fail
        try:
            app._transcribe_with_retry(b"x", source="t", stop_event=stop)
            raised = False
        except RuntimeError:
            raised = True
        assert raised is True
        # The caller (worker) leaves the range untranscribed so the
        # finalizer retries it -- only ONE attempt happened here.
        assert app.transcription.transcribe.call_count == 1

    def test_permanent_error_raises_immediately(self):
        app = self._app()

        def _perm(audio, **kwargs):
            raise ValueError("API endpoint returned HTTP 400: bad")

        app.transcription.transcribe.side_effect = _perm
        try:
            app._transcribe_with_retry(b"x", source="t")
            raised = False
        except ValueError:
            raised = True
        assert raised is True
        assert app.transcription.transcribe.call_count == 1
        app._retry_api_endpoint_async.assert_not_called()


class TestFinalizerHoldsTailUntilHostReturns:
    """One failed model-load cycle must NOT drop the tail: the retry
    machinery cycles every 15s, so the finalizer holds the tail until
    the host truly returns (or the app shuts down)."""

    def _app(self):
        app = Application.__new__(Application)
        app.config = SimpleNamespace(
            audio=SimpleNamespace(sample_rate=16000),
            model=SimpleNamespace(active="api_endpoint"),
            output=SimpleNamespace(clipboard_restore_delay=0),
        )
        app.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        )
        app.vad = MagicMock()
        app.transcription = MagicMock()
        app.transcription.transcribe.return_value = "late tail"
        app.tray = MagicMock()
        app.history = MagicMock()
        app._model_is_loaded = False
        app._model_load_event = threading.Event()
        app._shutdown_event = threading.Event()
        app._streaming_session_id = 9
        app._streaming_processed_samples = 0
        app._streaming_text_parts = []
        app._streaming_lock = threading.RLock()
        app._streaming_transcribe_lock = threading.Lock()
        app._streaming_finalize_lock = threading.RLock()
        app._streaming_finalize_thread = threading.current_thread()
        app._streaming_finalize_session = 9
        app._is_transcription_candidate = MagicMock(return_value=True)
        app._save_failed_audio = MagicMock()
        app._finalize_streaming_history = MagicMock()
        app._client_is_connecting = False
        app._last_client_connect_error = None
        app._update_tray_state = MagicMock()
        app._retry_api_endpoint_async = MagicMock()
        return app

    def test_tail_held_through_failed_cycles_then_transcribed(self):
        app = self._app()
        # Two failed load cycles, then the host returns.
        wait_results = iter([False, False, True])
        app._wait_for_model_ready = lambda timeout: next(wait_results)

        app._streaming_finalize_async(
            np.zeros(16000 * 3, dtype=np.float32),
            session_id=9,
            processed=0,
            parts=["kept"],
            parts_offset=0,
        )

        app.transcription.transcribe.assert_called_once()
        assert app._save_failed_audio.called is False
        app._finalize_streaming_history.assert_called_once()

    def test_shutdown_while_host_down_saves_tail(self):
        app = self._app()
        app._wait_for_model_ready = lambda timeout: False
        app._shutdown_event.set()  # shutdown fires during the hold

        app._streaming_finalize_async(
            np.zeros(16000 * 3, dtype=np.float32),
            session_id=9,
            processed=0,
            parts=["kept"],
            parts_offset=0,
        )

        app.transcription.transcribe.assert_not_called()
        app._save_failed_audio.assert_called_once()
        app._finalize_streaming_history.assert_called_once()


class TestRemoteModeModelUnloadGuard:
    def _make_toggle_app(self, active_model: str = "parakeet"):
        app = Application.__new__(Application)
        app._remote_client_output_destination = "client"
        app.config = SimpleNamespace(model=SimpleNamespace(active=active_model))
        app.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
        )
        app.tray = SimpleNamespace(update_menu=lambda *a, **k: None)
        app._persist = MagicMock()
        app._update_active_api_endpoint_output_destination = MagicMock()
        app._force_unload_client_model = MagicMock()
        app._is_api_hosting_enabled = lambda: False
        return app

    def test_keeps_selected_local_model_when_not_hosting(self):
        """Remote now changes text delivery, never the inference model."""
        app = self._make_toggle_app(active_model="parakeet")
        app._toggle_remote_client_output()
        app._force_unload_client_model.assert_not_called()
        assert app.config.model.active == "parakeet"

    def test_keeps_api_endpoint_adapter_when_client_toggles_to_host(self):
        """Client with api_endpoint active: toggling destination to host
        must NOT unload the adapter -- that severed the host connection
        and forced a full reload (plus beep) on every flip."""
        app = self._make_toggle_app(active_model="api_endpoint")
        app.transcription = MagicMock()
        app.transcription._adapter.remote_output_allowed = True
        app._toggle_remote_client_output()
        app._force_unload_client_model.assert_not_called()

    def test_keeps_model_loaded_when_hosting(self):
        """API host: Remote Mode ON must NOT unload the serving model."""
        app = self._make_toggle_app(active_model="api_endpoint")
        app.transcription = MagicMock()
        app.transcription._adapter.remote_output_allowed = True
        app._is_api_hosting_enabled = lambda: True
        app._toggle_remote_client_output()
        app._force_unload_client_model.assert_not_called()

    def test_toggle_during_recording_retains_accepted_delivery_scope(self):
        """Finish dictation first: retries must not paste to both machines."""
        from src.main import AppState

        app = Application.__new__(Application)
        app._remote_client_output_destination = "client"
        app.config = SimpleNamespace(model=SimpleNamespace(active="api_endpoint"))
        app.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
        )
        app.tray = SimpleNamespace(update_menu=lambda *a, **k: None)
        app._persist = MagicMock()
        app._force_unload_client_model = MagicMock()
        app._is_api_hosting_enabled = lambda: False
        app.state = SimpleNamespace(state=AppState.RECORDING)
        app.transcription = MagicMock()
        app.transcription.update_api_endpoint_output_destination.return_value = True
        app._select_model = MagicMock()

        app._toggle_remote_client_output()

        app.transcription.update_api_endpoint_output_destination.assert_not_called()
        assert app._remote_client_output_destination == "client"
        app._select_model.assert_not_called()
        app._force_unload_client_model.assert_not_called()

    def test_persisted_remote_mode_downgraded_when_host_disallows(self):
        app = self._make_toggle_app(active_model="api_endpoint")
        app._remote_client_output_destination = "host"
        app.transcription = MagicMock()
        app.transcription._adapter.remote_output_allowed = False
        app._update_floating_state = MagicMock()
        app._notify_remote_output_disabled = MagicMock()

        app._enforce_remote_output_permission()

        assert app._remote_client_output_destination == "client"
        app._persist.assert_called_with(
            "remote_client_output_destination", "client"
        )
        app.transcription.update_api_endpoint_output_destination.assert_called_once_with(
            "client"
        )

    def test_toggle_to_host_blocked_when_host_disallows(self):
        app = self._make_toggle_app(active_model="api_endpoint")
        app.transcription = MagicMock()
        app.transcription._adapter.remote_output_allowed = False
        app._notify_remote_output_disabled = MagicMock()

        app._toggle_remote_client_output()

        assert app._remote_client_output_destination == "client"
        app._notify_remote_output_disabled.assert_called_once()
        app._update_active_api_endpoint_output_destination.assert_not_called()
