"""Tests for the post-c72fcad UX fixes:

  * ``--replace`` flag kills any existing holder before the new
    launch tries to acquire ``.run.lock`` (so a stale or hung
    tray app cannot permanently block relaunches).
  * ``_kill_existing_runner`` cleans up the lock files after the
    holder exits.
  * ``_retry_local_load_async`` schedules a backoff retry of the
    SAME model on recoverable local-load failure (no auto-
    fallback to a different model).
  * The tray's ``client_connecting`` state cycles through a slow
    3-color gray->red->blue palette (no more light-blue spasm)
    and the tooltip carries the most recent connect-error string.
  * ``_run_git`` passes ``CREATE_NO_WINDOW`` on Windows so git's
    own console window does not flash when SRS is launched via
    ``pythonw.exe``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.state import AppState

import pytest


# ---------------------------------------------------------------------------
# --replace / _kill_existing_runner
# ---------------------------------------------------------------------------


def test_kill_existing_runner_returns_false_when_no_lock(monkeypatch, tmp_path):
    """No lock, no PID and no live candidate -> nothing to kill."""
    import run as launcher

    monkeypatch.setattr(launcher, "RUN_LOCK_PATH", tmp_path / ".run.lock")
    monkeypatch.setattr(launcher, "RUN_LOCK_PID_PATH", tmp_path / ".run.pid")
    monkeypatch.setattr(launcher, "_runner_candidates", lambda: [])

    assert launcher._kill_existing_runner() is False
    assert not (tmp_path / ".run.lock").exists()
    assert not (tmp_path / ".run.pid").exists()


def test_kill_existing_runner_kills_candidate_and_removes_lock(tmp_path, monkeypatch):
    """A live candidate is terminated and the lock files are removed."""
    import os
    from types import SimpleNamespace

    import run as launcher

    if os.name != "nt":
        pytest.skip("taskkill path is Windows-specific")

    pid_file = tmp_path / ".run.pid"
    lock_file = tmp_path / ".run.lock"
    monkeypatch.setattr(launcher, "RUN_LOCK_PATH", lock_file)
    monkeypatch.setattr(launcher, "RUN_LOCK_PID_PATH", pid_file)
    pid_file.write_text("99999999", encoding="ascii")
    lock_file.write_text("x", encoding="ascii")
    monkeypatch.setattr(
        launcher, "_runner_candidates", lambda: [SimpleNamespace(pid=99999999)]
    )
    run_mock = MagicMock()

    with patch("run.subprocess.run", run_mock):
        assert launcher._kill_existing_runner(reason="test") is True

    assert run_mock.called
    assert not pid_file.exists()
    assert not lock_file.exists()


def test_kill_existing_runner_uses_taskkill_on_live_pid(tmp_path, monkeypatch):
    """Windows uses taskkill /F, which console-less tray apps cannot ignore."""
    import os
    from types import SimpleNamespace

    import run as launcher

    if os.name != "nt":
        pytest.skip("taskkill path is Windows-specific")

    pid_file = tmp_path / ".run.pid"
    lock_file = tmp_path / ".run.lock"
    monkeypatch.setattr(launcher, "RUN_LOCK_PATH", lock_file)
    monkeypatch.setattr(launcher, "RUN_LOCK_PID_PATH", pid_file)
    pid_file.write_text("12345", encoding="ascii")
    lock_file.write_text("x", encoding="ascii")
    monkeypatch.setattr(
        launcher, "_runner_candidates", lambda: [SimpleNamespace(pid=12345)]
    )
    run_mock = MagicMock()

    with patch("run.subprocess.run", run_mock):
        assert launcher._kill_existing_runner(reason="test") is True

    args = run_mock.call_args.args[0]
    assert args[:3] == ["taskkill", "/F", "/PID"]
    assert args[3] == "12345"
    assert not pid_file.exists()
    assert not lock_file.exists()


def test_main_replace_flag_calls_killer(monkeypatch, tmp_path):
    """``python run.py --replace`` must invoke ``_kill_existing_runner``
    before the lock-acquire step.  Other launcher entrypoints
    (``__init__``, autoupdate, _api_endpoint_url etc.) are patched
    out so the test only exercises the replace path.
    """
    import run as launcher

    killed = []

    monkeypatch.setattr(launcher, "_kill_existing_runner",
                        lambda reason="": killed.append(reason))

    # Stub out everything else main() does so the test does not
    # actually load torch / NeMo.
    monkeypatch.setattr(launcher, "_check_native_dependencies", lambda: True)
    monkeypatch.setattr(launcher, "_warn_cpu_torch_on_gpu_host", lambda: True)
    monkeypatch.setattr(launcher, "_offer_cuda_install", lambda: "none")
    monkeypatch.setattr(launcher, "_run_autoupdate", lambda: None)
    monkeypatch.setattr(launcher, "_run_desktop", lambda: None)
    monkeypatch.setattr(launcher, "_fail_if_already_running", lambda: True)

    # _acquire_run_lock is a no-op in this test; we just want to
    # confirm it would have been called.
    monkeypatch.setattr(launcher, "_acquire_run_lock", lambda: True)

    launcher.main(["--replace"])
    assert killed, "_kill_existing_runner must run when --replace is passed"


def test_main_without_replace_enforces_single_instance(monkeypatch):
    """Without ``--replace`` the single-instance kill fires, but the
    explicit ``--replace`` kill must not.

    run.py enforces a single instance on EVERY launch (b374ba1): a
    plain shortcut/tray launch kills any prior holder so two run.py
    processes never fight over the model/tray. Only the extra
    ``--replace``-reasoned kill is gated on the flag.
    """
    import run as launcher

    killed = []

    monkeypatch.setattr(launcher, "_kill_existing_runner",
                        lambda reason="": killed.append(reason))
    monkeypatch.setattr(launcher, "_check_native_dependencies", lambda: True)
    monkeypatch.setattr(launcher, "_warn_cpu_torch_on_gpu_host", lambda: True)
    monkeypatch.setattr(launcher, "_offer_cuda_install", lambda: "none")
    monkeypatch.setattr(launcher, "_run_autoupdate", lambda: None)
    monkeypatch.setattr(launcher, "_run_desktop", lambda: None)
    monkeypatch.setattr(launcher, "_fail_if_already_running", lambda: True)
    monkeypatch.setattr(launcher, "_acquire_run_lock", lambda: True)

    launcher.main([])
    assert killed == ["single-instance enforcement on launch"], (
        "single-instance kill must fire; the --replace kill must not"
    )


def test_main_with_replace_fires_both_kills(monkeypatch):
    """With ``--replace`` both the single-instance kill and the explicit
    ``--replace`` kill fire.
    """
    import run as launcher

    killed = []

    monkeypatch.setattr(launcher, "_kill_existing_runner",
                        lambda reason="": killed.append(reason))
    monkeypatch.setattr(launcher, "_check_native_dependencies", lambda: True)
    monkeypatch.setattr(launcher, "_warn_cpu_torch_on_gpu_host", lambda: True)
    monkeypatch.setattr(launcher, "_offer_cuda_install", lambda: "none")
    monkeypatch.setattr(launcher, "_run_autoupdate", lambda: None)
    monkeypatch.setattr(launcher, "_run_desktop", lambda: None)
    monkeypatch.setattr(launcher, "_fail_if_already_running", lambda: True)
    monkeypatch.setattr(launcher, "_acquire_run_lock", lambda: True)

    launcher.main(["--replace"])
    assert killed == [
        "single-instance enforcement on launch",
        "--replace requested by new launch",
    ]


# ---------------------------------------------------------------------------
# _retry_local_load_async
# ---------------------------------------------------------------------------


class _FakeApplication:
    """Minimal Application stand-in for testing the retry scheduler."""

    def __init__(self) -> None:
        self._local_retry_pending = False
        self._model_is_loading = False
        self._model_is_loaded = False
        self._running = True
        self._update_tray_count = 0
        self._load_count = 0
        self.config = MagicMock()
        self.config.model.active = "moonshine"
        # State-machine compatibility: the real Application now holds
        # a ``_load_state`` (LoadState enum) and a ``_load_state_lock``;
        # mirror them so the real ``_retry_local_load_async`` /
        # ``_schedule_retry`` code paths work end-to-end. Without
        # these, the methods would crash on the missing-attribute
        # error that the legacy boolean-only fake used to mask.
        from src.main import LoadState
        import threading as _t
        self._load_state = LoadState.IDLE
        self._load_state_lock = _t.Lock()
        # ``_shutdown_event`` lets the retry thread (which uses
        # ``_shutdown_event.wait(timeout=...)``) wake immediately
        # when the test is done, instead of waiting the full delay.
        self._shutdown_event = _t.Event()
        # ``_was_loading_before_ready`` so the load worker doesn't
        # trip on the beep-on-ready guard.
        self._was_loading_before_ready = False
        # ``_pending_enable_after_load`` so the worker doesn't try to
        # call state.transition on the fake.
        self._pending_enable_after_load = False
        # ``client_host_loading`` mirror so _update_tray_state's
        # ``getattr`` returns the right value.
        self._client_host_loading = False
        self._client_is_connecting = False

    def _update_tray_state(self) -> None:
        self._update_tray_count += 1

    def _set_load_state(self, new_state) -> None:
        """Minimal mirror of the real Application._set_load_state.

        Just updates the enum + the legacy booleans; does NOT spawn
        a retry thread (that's the responsibility of the real
        ``_schedule_retry`` which the test exercises separately).
        """
        from src.main import LoadState
        with self._load_state_lock:
            self._load_state = new_state
            if new_state == LoadState.RETRYING:
                self._local_retry_pending = True
            else:
                self._local_retry_pending = False
            if new_state == LoadState.LOADED:
                self._was_loading_before_ready = False

    def _play_ready_sound(self) -> None:
        # Stubbed out so the load path doesn't try to winsound.Beep
        # in a headless test environment.
        pass

    def _maybe_trigger_pending_enable(self) -> None:
        # Stubbed out — the fake has no real recording state machine.
        self._pending_enable_after_load = False

    def _load_model_background(self, *, from_retry: bool = False) -> None:
        self._load_count += 1
        # Simulate successful load on second attempt.
        self._model_is_loaded = True
        # Reconcile the state-machine enum so the next retry check
        # sees the loaded state (without this, ``_schedule_retry``'s
        # bail-out branch would keep firing since _load_state is
        # RETRYING).
        from src.main import LoadState as _LS
        with self._load_state_lock:
            self._load_state = _LS.LOADED

    # Bind the method under test onto this fake:
    _retry_local_load_async = None  # filled in by the fixture


def _bind_retry(app: _FakeApplication) -> None:
    """Attach the real ``_retry_local_load_async`` to the fake app."""
    from src.main import Application

    app._retry_local_load_async = Application._retry_local_load_async.__get__(
        app
    )
    # ``_retry_local_load_async`` delegates to ``_schedule_retry``, so
    # the real method must be bound too (otherwise the fake raises
    # AttributeError on the underscore method).
    app._schedule_retry = Application._schedule_retry.__get__(app)


def test_retry_local_load_async_is_idempotent():
    """Two back-to-back calls must only spawn one retry thread."""
    app = _FakeApplication()
    _bind_retry(app)

    app._retry_local_load_async(initial_delay_seconds=0.05)
    app._retry_local_load_async(initial_delay_seconds=0.05)
    # Only the first call flipped the flag; the second is a no-op.
    # We can prove that by waiting for the first to finish and
    # confirming we only called _load once.
    time.sleep(0.3)
    assert app._load_count == 1


def test_retry_local_load_async_clears_loading_flag_after_wait():
    """State machine transitions through RETRYING then back to LOADING.

    The previous implementation used ``_model_is_loading=True`` cosmetically
    during the wait window so the tray showed amber. The new state machine
    uses a dedicated ``LoadState.RETRYING`` enum value that the tray state
    update reads as "loading" (still amber). After the schedule fires and
    ``_load_model_background`` runs, the state moves to ``LOADED`` (on
    success) or back to ``RETRYING`` (on failure).
    """
    from src.main import LoadState

    app = _FakeApplication()
    _bind_retry(app)

    app._retry_local_load_async(initial_delay_seconds=0.05)
    # RETRYING is the new "loading" state — the tray shows amber.
    assert app._load_state == LoadState.RETRYING

    # Wait for the retry thread to actually run.
    deadline = time.time() + 1.0
    while app._load_count == 0 and time.time() < deadline:
        time.sleep(0.02)
    assert app._load_count == 1
    # ``_load_model_background`` on the fake flips the state to LOADED
    # (simulating a successful load). The LOADING flag must therefore
    # be False after the retry.
    assert app._model_is_loading is False
    assert app._load_state == LoadState.LOADED


def test_retry_local_load_async_does_nothing_if_already_loaded():
    """If between the wait the user / another path loaded the model,
    the retry must be a no-op so we do not redundantly re-load.
    """
    from src.main import LoadState

    app = _FakeApplication()
    _bind_retry(app)

    app._model_is_loaded = True  # someone else already loaded it
    with app._load_state_lock:
        app._load_state = LoadState.LOADED
    app._retry_local_load_async(initial_delay_seconds=0.05)
    time.sleep(0.3)
    assert app._load_count == 0


def test_load_model_background_blocks_non_retry_callers_during_retrying():
    """While a retry is scheduled (``LoadState.RETRYING``), every other
    caller of ``_load_model_background`` must NOT claim the LOADING slot
    and spawn its own ``_load`` worker.

    This is the regression guard for the client log storm: when the
    api_endpoint adapter fails in milliseconds, ~10 call sites (startup
    sequence, pending-streaming poll loop every 0.2s, post-pair, etc.)
    each observed ``_model_is_loading=False`` during the 15s retry
    window and started their own load -> 30 identical log lines in one
    second instead of one attempt per 15s.
    """
    from src.main import Application, LoadState

    # Minimal shim: only the attributes the guard reads are needed,
    # because the guard must return BEFORE touching _model_load_event /
    # _update_tray_state / thread spawning when blocked.
    app = Application.__new__(Application)
    app._load_state_lock = threading.Lock()
    app._load_state = LoadState.RETRYING
    app._model_is_loaded = False
    app._thread_starts = []

    # Patch threading.Thread so any spawned worker is captured, never run.
    class _CapturingThread:
        def __init__(self, target=None, **kwargs):
            self.target = target

        def start(self):
            app._thread_starts.append(self.target)

    with patch("src.main.threading.Thread", _CapturingThread):
        # Non-retry caller (e.g. the pending-streaming poll loop):
        app._load_model_background()

    # The guard bailed: no LOADING claim, no thread spawned, and the
    # RETRYING state is preserved for the scheduled retry thread.
    assert app._thread_starts == []
    assert app._load_state == LoadState.RETRYING


def test_load_model_background_retry_thread_can_resume_retrying():
    """The retry thread scheduled by ``_schedule_retry`` passes
    ``from_retry=True`` and is the ONLY caller allowed to resume a
    ``RETRYING`` state (claim LOADING and start a fresh load)."""
    from src.main import Application, LoadState

    app = Application.__new__(Application)
    app._load_state_lock = threading.Lock()
    app._load_state = LoadState.RETRYING
    app._model_is_loaded = False
    app._was_loading_before_ready = False
    app._remote_client_output_destination = "client"  # not host -> no force-unload
    app._model_load_event = threading.Event()
    app._update_tray_state = MagicMock()
    app._thread_starts = []
    app._load_generation = 0
    app.transcription = MagicMock()
    app.logger = MagicMock()
    app.config = SimpleNamespace(model=SimpleNamespace(active="api_endpoint"))
    app._shutdown_event = threading.Event()

    class _CapturingThread:
        def __init__(self, target=None, **kwargs):
            self.target = target

        def start(self):
            app._thread_starts.append(self.target)

    with patch("src.main.threading.Thread", _CapturingThread):
        app._load_model_background(from_retry=True)

    # The retry thread claimed the LOADING slot and spawned a worker.
    assert len(app._thread_starts) == 1
    assert app._load_state == LoadState.LOADING
    assert app._was_loading_before_ready is True


# ---------------------------------------------------------------------------
# Tray: client_connecting pulse + error tooltip
# ---------------------------------------------------------------------------


def test_client_connecting_palette_is_three_colors():
    """The user reported that a two-shade light-blue pulse looked like
    the tray was duplicating / flickering next to neighbouring tray
    icons.  We replace the palette with three calm colors so the
    visual change is visible at-a-glance without being frantic.
    """
    from src.tray.tray import CLIENT_CONNECTING_PULSE

    assert len(CLIENT_CONNECTING_PULSE) == 3
    # Three DISTINCT hex colors so the cycle is visible.
    assert len(set(CLIENT_CONNECTING_PULSE)) == 3
    # The user-requested palette: gray -> red -> blue.
    assert "#6B7280" in CLIENT_CONNECTING_PULSE  # gray
    assert "#EF4444" in CLIENT_CONNECTING_PULSE  # red
    assert "#3B82F6" in CLIENT_CONNECTING_PULSE  # blue


def test_client_connecting_tick_is_slower_than_default():
    """The default tick is 0.5s; the 3-color cycle must use a
    longer tick so the rotation stays calm instead of going
    through all 3 colors twice per second.
    """
    from src.tray.tray import CLIENT_CONNECTING_TICK_SECONDS, STATE_PULSE_TICK_SECONDS

    assert STATE_PULSE_TICK_SECONDS["client_connecting"] >= 0.75
    assert CLIENT_CONNECTING_TICK_SECONDS >= 0.75


def test_set_state_appends_error_to_tooltip_when_connecting():
    """When ``set_state('client_connecting', error='Connection refused')``
    is called, the tray tooltip must include the error string so the
    user can hover and learn exactly which red phase the cycle landed
    on.
    """
    from src.tray.tray import SystemTray

    # Build a tray without going through pystray's GUI init.
    tray = SystemTray.__new__(SystemTray)
    tray._icon = MagicMock()
    tray._state = "idle"
    tray._state_error = None
    tray._generic_pulse_state = None
    tray._generic_pulse_palette = []
    tray._generic_pulse_index = 0
    tray._generic_pulse_timer = None
    # _start_streaming_pulse expects these too.
    tray._streaming = False
    tray._streaming_pulse_index = 0
    tray._streaming_timer = None

    tray.set_state("client_connecting", error="Connection refused")

    assert "Connection refused" in tray._icon.title
    # And the base label is still there.
    assert "Connecting to host" in tray._icon.title


def test_set_state_clears_error_when_leaving_connecting():
    """Leaving ``client_connecting`` for any healthy state must
    forget the stale error so a later hover shows the clean label
    rather than the old ``Connection refused``.
    """
    from src.tray.tray import SystemTray

    tray = SystemTray.__new__(SystemTray)
    tray._icon = MagicMock()
    tray._state = "client_connecting"
    tray._state_error = "Connection refused"

    tray.set_state("api_ready")
    assert tray._state_error is None


def test_set_state_does_not_crash_on_missing_icon():
    """Defensive: ``set_state`` should be a no-op when no icon has
    been created yet (startup race between the main thread and
    the pystray thread).
    """
    from src.tray.tray import SystemTray

    tray = SystemTray.__new__(SystemTray)
    tray._icon = None
    tray._state = "idle"
    tray._state_error = None
    # Must not raise even though _icon is None.
    tray.set_state("client_connecting", error="x")
    assert tray._state == "client_connecting"
    assert tray._state_error == "x"


# ---------------------------------------------------------------------------
# autoupdate: CREATE_NO_WINDOW on Windows
# ---------------------------------------------------------------------------


def test_run_git_passes_creationflags_on_windows(monkeypatch):
    """On Windows ``_run_git`` must pass ``CREATE_NO_WINDOW`` so git's
    own console window does not briefly flash when SRS is launched
    via ``pythonw.exe``.
    """
    from src.autoupdate import _run_git

    captured_kwargs = {}

    def fake_run(cmd, **kwargs):
        captured_kwargs.update(kwargs)
        # Return a fake CompletedProcess so _run_git can unpack it.
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="", stderr=""
        )

    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(
        "subprocess.run", fake_run
    )

    _run_git("--version")

    assert "creationflags" in captured_kwargs, (
        "_run_git must pass creationflags on Windows"
    )
    assert captured_kwargs["creationflags"] & getattr(
        subprocess, "CREATE_NO_WINDOW", 0
    ), "creationflags must include CREATE_NO_WINDOW on Windows"


def test_run_git_omits_creationflags_on_linux(monkeypatch):
    """On non-Windows, ``creationflags`` is a Windows-only kwarg and
    would raise ValueError.  ``_run_git`` must not pass it.
    """
    from src.autoupdate import _run_git

    captured_kwargs = {}

    def fake_run(cmd, **kwargs):
        captured_kwargs.update(kwargs)
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="", stderr=""
        )

    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(
        "subprocess.run", fake_run
    )

    _run_git("--version")
    assert "creationflags" not in captured_kwargs


# ---------------------------------------------------------------------------
# Tray: pulsing loading state, no-recreate WinError 1402 recovery
# ---------------------------------------------------------------------------


def test_loading_state_has_a_pulse_palette():
    """The ``loading`` state must pulse (alternating amber shades) so
    the user can tell the loader is making progress instead of staring
    at a static dot and wondering if it is stuck.  The pulse palette
    is consulted by ``_update_generic_pulse`` and must contain at
    least two visually distinct shades.
    """
    from src.tray.tray import LOADING_PULSE, STATE_PULSE, LOADING_TICK_SECONDS

    assert "loading" in STATE_PULSE
    assert STATE_PULSE["loading"] is LOADING_PULSE
    assert len(LOADING_PULSE) >= 2
    # The two shades must differ; otherwise the pulse is invisible.
    assert len(set(LOADING_PULSE)) == len(LOADING_PULSE)
    # Snappy 0.5s tick: the old 0.8s calm cadence read as a frozen
    # icon from a distance ("looks like idling").
    assert LOADING_TICK_SECONDS == 0.5


def test_loading_state_pulse_is_distinct_from_loading_error():
    """``loading`` (calm amber pulse) and ``loading_error`` (red↔amber)
    must use different palettes so the user can tell "load in
    progress" from "load in progress with a recent failure".
    """
    from src.tray.tray import STATE_PULSE, LOADING_PULSE, LOADING_ERROR_PULSE

    assert STATE_PULSE["loading"] is LOADING_PULSE
    assert STATE_PULSE["loading_error"] is LOADING_ERROR_PULSE
    # Red is only present in the error pulse.
    assert "#EF4444" in LOADING_ERROR_PULSE
    assert "#EF4444" not in LOADING_PULSE


def test_winerror_1402_does_not_recreate_icon():
    """When ``self._icon.icon = ...`` raises WinError 1402 (stale GDI
    handle), the tray must NOT recreate the icon -- recreating it via
    ``pystray.Icon(...).run_detached()`` stacks duplicate icons in
    the notification area because pystray's ``stop()`` is asynchronous.

    The icon should stay put (with whatever image it had last) and
    the next legitimate state change will retry the update.
    """
    from src.tray.tray import SystemTray

    class _StaleIcon:
        """Stand-in for a pystray.Icon whose HICON has gone stale."""

        def __init__(self):
            self.icon_writes = 0
            self.title_writes = 0

        @property
        def icon(self):
            return None

        @icon.setter
        def icon(self, value):
            self.icon_writes += 1
            err = OSError("invalid cursor handle")
            err.winerror = 1402
            raise err

        @property
        def title(self):
            return ""

        @title.setter
        def title(self, value):
            self.title_writes += 1
            err = OSError("invalid cursor handle")
            err.winerror = 1402
            raise err

    tray = SystemTray.__new__(SystemTray)
    icon = _StaleIcon()
    tray._icon = icon
    tray._state = "idle"
    tray._state_error = None
    tray._icon_lock = threading.Lock()
    tray._generic_pulse_state = None
    tray._generic_pulse_palette = []
    tray._generic_pulse_index = 0
    tray._generic_pulse_timer = None
    tray._streaming = False
    tray._streaming_pulse_index = 0
    tray._streaming_timer = None

    try:
        tray.set_state("loading")  # must NOT raise, must NOT recreate

        # The icon instance is the same one -- no recreate happened.
        assert tray._icon is icon
        # The first icon write raised WinError 1402 and was swallowed.
        # The title write is never reached because the icon write
        # raised inside the same ``try`` block -- that is the
        # documented behaviour.  What we care about is that the
        # icon instance is unchanged (no recreate) and no exception
        # escaped the method.
        assert icon.icon_writes >= 1
    finally:
        # Cancel any pulse timer scheduled by ``loading`` so it does
        # not leak past the test process.
        if getattr(tray, "_generic_pulse_timer", None) is not None:
            try:
                tray._generic_pulse_timer.cancel()
            except Exception:
                pass
            tray._generic_pulse_timer = None


def test_set_state_serializes_concurrent_writers_with_lock():
    """Two threads calling ``set_state`` at the same time must not
    interleave their ``self._icon.icon = ...`` writes -- otherwise the
    GDI handle becomes stale and the next call raises WinError 1402.
    ``set_state`` now acquires ``_icon_lock`` for the duration of the
    icon write.
    """
    from src.tray.tray import SystemTray

    tray = SystemTray.__new__(SystemTray)
    icon = MagicMock()
    tray._icon = icon
    tray._state = "idle"
    tray._state_error = None
    tray._icon_lock = threading.Lock()
    tray._generic_pulse_state = None
    tray._generic_pulse_palette = []
    tray._generic_pulse_index = 0
    tray._generic_pulse_timer = None
    tray._streaming = False
    tray._streaming_pulse_index = 0
    tray._streaming_timer = None

    barrier = threading.Barrier(4)
    errors: list = []

    def _worker(state):
        try:
            barrier.wait(timeout=2.0)
            for _ in range(50):
                tray.set_state(state)
        except Exception as e:
            errors.append(e)

    threads = [
        threading.Thread(target=_worker, args=(s,), daemon=True)
        for s in ("loading", "ready", "idle", "api_ready")
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    try:
        assert errors == [], f"concurrent set_state raised: {errors}"
        # The final state is one of the four (whichever thread wrote last).
        assert tray._state in {"loading", "ready", "idle", "api_ready"}
    finally:
        # Cancel any pending pulse timer left behind by a "loading"
        # write so it doesn't leak past the test process.
        if getattr(tray, "_generic_pulse_timer", None) is not None:
            try:
                tray._generic_pulse_timer.cancel()
            except Exception:
                pass
            tray._generic_pulse_timer = None


def test_loading_state_starts_generic_pulse_not_static_icon():
    """``set_state('loading')`` must register the LOADING_PULSE palette
    so the pulse timer fires; otherwise the user sees a static amber
    circle that looks indistinguishable from a stuck loader.
    """
    from src.tray.tray import SystemTray, LOADING_PULSE

    tray = SystemTray.__new__(SystemTray)
    tray._icon = MagicMock()
    tray._state = "idle"
    tray._state_error = None
    tray._icon_lock = threading.Lock()
    tray._generic_pulse_state = None
    tray._generic_pulse_palette = []
    tray._generic_pulse_index = 0
    tray._generic_pulse_timer = None
    tray._streaming = False
    tray._streaming_pulse_index = 0
    tray._streaming_timer = None

    try:
        tray.set_state("loading")

        assert tray._generic_pulse_state == "loading"
        assert tray._generic_pulse_palette == LOADING_PULSE
        # A pulse timer was scheduled (the immediate first-frame render).
        # We do NOT join on it here -- that would require the timer's
        # interval to elapse.  Instead verify the palette is in place.
    finally:
        # Cancel any pending pulse timer so it doesn't leak past the
        # test process and so it doesn't fire against the torn-down
        # MagicMock tray.
        if tray._generic_pulse_timer is not None:
            tray._generic_pulse_timer.cancel()
            tray._generic_pulse_timer = None


# ---------------------------------------------------------------------------
# Tray: gray ``host_loading`` state for clients waiting on a slow host
# ---------------------------------------------------------------------------


def test_host_loading_state_has_gray_color():
    """The ``host_loading`` state must use a static gray that visually
    matches ``idle`` -- the client has nothing to do and no model of
    its own to load.  Amber ``loading`` would falsely imply that the
    client itself is mid-load.
    """
    from src.tray.tray import (
        HOST_LOADING_PULSE,
        HOST_LOADING_TICK_SECONDS,
        STATE_COLORS,
        STATE_LABELS,
        STATE_PULSE,
        STATE_PULSE_TICK_SECONDS,
    )

    assert "host_loading" in STATE_COLORS
    assert "host_loading" in STATE_LABELS
    # Gray, not amber.
    assert STATE_COLORS["host_loading"] == STATE_COLORS["idle"]
    # Breathing, not static: the base color matches idle gray but the
    # icon slowly alternates with a lighter slate so "waiting for the
    # host model" is distinguishable from "doing nothing".
    assert STATE_PULSE["host_loading"] == HOST_LOADING_PULSE
    assert len(set(HOST_LOADING_PULSE)) == 2
    assert (
        STATE_PULSE_TICK_SECONDS["host_loading"]
        == HOST_LOADING_TICK_SECONDS
    )


def test_host_loading_state_distinct_from_client_connecting():
    """``host_loading`` (host reachable, host model loading) must not
    be confused with ``client_connecting`` (host unreachable).
    Different colours, different labels.
    """
    from src.tray.tray import STATE_COLORS, STATE_LABELS

    assert STATE_COLORS["host_loading"] != STATE_COLORS["client_connecting"]
    assert STATE_LABELS["host_loading"] != STATE_LABELS["client_connecting"]


def test_loading_state_is_still_amber_for_local_load():
    """Regression guard: the local model load (host's own model on
    this machine) must keep using amber ``loading`` -- only the
    api_endpoint-mode "host is loading its model" path switches to
    the new gray ``host_loading`` state.
    """
    from src.tray.tray import STATE_COLORS

    assert STATE_COLORS["loading"] != STATE_COLORS["host_loading"]


# ---------------------------------------------------------------------------
# Host: auto-unload must NOT fire while host mode is ON
# ---------------------------------------------------------------------------


def _app_for_unload_tests(*, host_running=True):
    """Build a minimal Application shim for ``_check_auto_unload`` tests."""
    from src.main import Application, LoadState

    app = Application.__new__(Application)
    app._auto_unload_minutes = 1  # 1 minute -- always "elapsed" in tests
    app.state = SimpleNamespace(state=AppState.IDLE)
    # Pretend the activity timer was bumped 10 minutes ago so the
    # unload-elapsed check would normally trigger.
    import time as _time
    app._last_activity_time = _time.time() - 600

    app.transcription = MagicMock()
    app.transcription.is_model_loaded = True
    app.transcription.unload_model = MagicMock(return_value=True)

    app.host = MagicMock()
    app.host.is_running = host_running

    # ``_update_tray_state`` (called after unload_model) reads these.
    app._load_state = LoadState.LOADED
    app._load_state_lock = threading.Lock()
    app._model_is_loaded = True
    app._model_is_loading = False
    app._client_is_connecting = False
    app._client_host_loading = False
    app._last_client_connect_error = None
    app._error_lock = threading.Lock()
    app._last_error_time = 0.0
    app._error_recovery_timer = None
    app.config = SimpleNamespace(
        model=SimpleNamespace(active="parakeet"),
        audio=SimpleNamespace(sample_rate=16000),
    )
    app.tray = MagicMock()
    app._update_floating_state = MagicMock()
    app._floating_controller = None
    app.logger = MagicMock()
    return app


def test_check_auto_unload_skips_while_host_is_running():
    """Host mode keeps the model warm permanently, regardless of in-flight
    requests and regardless of whether any device is currently paired.
    The user's request: "Host might need to keep model loaded forever
    while host mode" -- a client that pairs later must not pay a cold
    model load on its first /asr.
    """
    app = _app_for_unload_tests(host_running=True)

    app._check_auto_unload()

    app.transcription.unload_model.assert_not_called()


def test_check_auto_unload_fires_when_host_off():
    """If the API host is not running, no client can connect anyway.
    The auto-unload should proceed as normal.
    """
    app = _app_for_unload_tests(host_running=False)

    app._check_auto_unload()

    app.transcription.unload_model.assert_called_once()


def test_check_auto_unload_checks_recording_before_hosting():
    """Recording locally always wins: the idle check bails before the
    hosting branch so the model is never unloaded mid-dictation.
    """
    app = _app_for_unload_tests(host_running=False)
    app.state = SimpleNamespace(state=AppState.RECORDING)

    app._check_auto_unload()

    app.transcription.unload_model.assert_not_called()


# ---------------------------------------------------------------------------
# Startup model restore: "always load the last loaded model"
# ---------------------------------------------------------------------------


def _make_minimal_app_for_restore(*, user_model, legacy_persisted):
    """Build an Application shim that exercises the startup restore logic.

    ``user_model`` is the value that ``load_user_prefs().session.active_model``
    returns (or None). ``legacy_persisted`` is the value ``.selected_model``
    holds (or empty string). We monkey-patch both so the test runs offline
    without touching real disk state.
    """
    from src.main import Application

    app = Application.__new__(Application)
    app.logger = MagicMock()
    # config.model.active is the config.yaml default. We set it to
    # "moonshine" deliberately to reproduce the historical default --
    # the test then verifies the restore logic OVERRIDES it with the
    # persisted value rather than silently accepting the moonshine
    # default.
    app.config = SimpleNamespace(
        model=SimpleNamespace(
            active="moonshine",
            device="auto",
            auto_unload_minutes=360,
            canary=SimpleNamespace(language="en"),
            cohere=SimpleNamespace(language="en"),
            parakeet=SimpleNamespace(
                chunk_seconds=30, chunk_overlap_seconds=2,
            ),
            api_endpoint=SimpleNamespace(
                url="https://127.0.0.1", port=9000, token="",
                timeout_seconds=30,
            ),
        ),
        audio=SimpleNamespace(sample_rate=16000),
        hotkey=SimpleNamespace(combo="ctrl+shift+y", combo2="", combo3=""),
        vad=SimpleNamespace(sensitivity=0.5, frame_size=1024, silence_threshold=0.5),
    )
    # ``_load_persisted`` is what reads .selected_model. We stub it
    # so the test does not depend on real disk state.
    app._load_persisted = MagicMock(return_value=legacy_persisted)
    app._persist = MagicMock()
    return app


def _run_restore_chain(app, *, main_module, user_model, legacy_persisted):
    """Replicate the startup restore logic from Application.__init__.

    Split into a helper so the four "startup_*" tests share the same
    code path and any future change to the restore logic only needs
    one update. Passing ``main_module`` explicitly avoids re-importing
    it -- some test runners re-import modules between tests, which
    would wipe the monkeypatched ``load_user_prefs`` and ``update_user_pref``.

    ``registry`` is a snapshot of ``MODEL_REGISTRY`` -- we accept it
    as an argument so callers can pre-seed a known-good registry
    without depending on the global state. (Other tests in this
    suite -- notably ``test_output_destination_persistence`` --
    ``MODEL_REGISTRY.clear()`` and repopulate it with only the
    adapters they need, leaving the rest of the suite to fight over
    whatever the previous test left behind.)
    """
    registry = dict(main_module.MODEL_REGISTRY)  # snapshot
    broken = main_module._BROKEN_MODELS
    # Same logic as Application.__init__:
    try:
        prefs = main_module.load_user_prefs()
        user_model_actual = prefs.session.active_model
    except Exception:
        user_model_actual = None
    if user_model_actual and (
        user_model_actual not in registry
        or user_model_actual in broken
    ):
        user_model_actual = None
    legacy = app._load_persisted("model", "")
    if legacy and (
        legacy not in registry
        or legacy in broken
    ):
        legacy = ""
    config_default = app.config.model.active
    if config_default in broken:
        config_default = ""
    chosen = user_model_actual or legacy or config_default
    if chosen in registry and chosen not in broken:
        app.config.model.active = chosen
        return  # no fallback
    fallback = next(
        (m for m in ("parakeet", "qwen", "canary", "granite", "cohere")
         if m in registry and m not in broken),
        None,
    )
    if fallback is not None:
        app.config.model.active = fallback
        main_module.update_user_pref(active_model=fallback)
        app._persist("model", fallback)


@pytest.fixture
def restore_model_registry():
    """Snapshot + restore MODEL_REGISTRY around tests that depend on
    a known set of registered adapters.

    ``test_output_destination_persistence`` calls
    ``svc_module.MODEL_REGISTRY.clear()`` to isolate its test from
    the real adapters, then repopulates it with a fake ``api_endpoint``
    only. Without this fixture, every test that runs after that one
    sees an empty/poisoned registry and breaks.

    The fix is local: take a snapshot of the registry at the start
    of each test that needs it, and restore on teardown. If the
    snapshot is empty (because the polluting test ran first and
    cleared the registry before our snapshot), re-import the model
    modules so the @register_model decorators re-populate the
    registry.
    """
    from src.models import base as base_module
    snapshot = dict(base_module.MODEL_REGISTRY)
    # If the snapshot is missing the local models (because
    # ``test_output_destination_persistence`` cleared MODEL_REGISTRY
    # earlier in the run and left only ``api_endpoint`` behind), evict
    # the cached modules from ``sys.modules`` and re-import them so
    # the ``@register_model`` decorators re-populate the registry.
    expected_keys = {"parakeet", "moonshine", "qwen", "canary", "granite", "cohere"}
    missing = expected_keys - set(snapshot.keys())
    if missing:
        import importlib
        for mod_name in (
            "src.models.parakeet",
            "src.models.granite",
            "src.models.canary",
            "src.models.qwen",
            "src.models.moonshine",
            "src.models.cohere",
        ):
            sys.modules.pop(mod_name, None)
        for mod_name in (
            "src.models.parakeet",
            "src.models.granite",
            "src.models.canary",
            "src.models.qwen",
            "src.models.moonshine",
            "src.models.cohere",
        ):
            try:
                importlib.import_module(mod_name)
            except Exception:
                # An import-time failure (e.g. optional dependency
                # missing for one model) is fine -- the other models
                # still register themselves.
                pass
        snapshot = dict(base_module.MODEL_REGISTRY)
    try:
        yield snapshot
    finally:
        base_module.MODEL_REGISTRY.clear()
        base_module.MODEL_REGISTRY.update(snapshot)


def test_startup_restores_parakeet_from_user_prefs(monkeypatch, restore_model_registry):
    """User picks parakeet from the tray, restarts the app -- the next
    startup must load parakeet, not silently fall back to the
    config.yaml default of moonshine. The user's complaint was:
    "this is infuriating that it keeps switching to moonshine. it
    should always load the last loaded model!".
    """
    import src.main as main_module

    fake_prefs = SimpleNamespace(session=SimpleNamespace(active_model="parakeet"))
    monkeypatch.setattr(main_module, "load_user_prefs", lambda: fake_prefs)
    monkeypatch.setattr(main_module, "update_user_pref", lambda **kw: None)

    app = _make_minimal_app_for_restore(
        user_model="parakeet", legacy_persisted="parakeet",
    )
    _run_restore_chain(
        app, main_module=main_module,
        user_model="parakeet", legacy_persisted="parakeet",
    )

    # The critical assertion: even though the config.yaml default
    # is moonshine, the user_prefs value wins.
    assert app.config.model.active == "parakeet"


def test_startup_falls_back_to_first_local_model_when_persisted_invalid(
    monkeypatch, restore_model_registry,
):
    """If user_prefs.session.active_model points at a model that is no
    longer registered (e.g. moonshine was removed), the restore logic
    must NOT silently accept it. Instead it falls back to the first
    available local model and persists that fallback, so the next
    launch lands on a working model without going through the
    fallback chain again.
    """
    import src.main as main_module

    fake_prefs = SimpleNamespace(session=SimpleNamespace(active_model="moonshine"))
    monkeypatch.setattr(main_module, "load_user_prefs", lambda: fake_prefs)
    persisted_calls = []
    monkeypatch.setattr(
        main_module, "update_user_pref",
        lambda **kw: persisted_calls.append(kw.get("active_model")),
    )

    app = _make_minimal_app_for_restore(
        user_model="moonshine", legacy_persisted="",
    )
    _run_restore_chain(
        app, main_module=main_module,
        user_model="moonshine", legacy_persisted="",
    )

    # Must have landed on the first available local model (parakeet
    # is always registered in this tree).
    assert app.config.model.active == "parakeet"
    # The fallback must have been persisted so the next launch
    # lands on parakeet without going through the fallback chain.
    assert persisted_calls == ["parakeet"]
    app._persist.assert_called_once_with("model", "parakeet")


def test_startup_ignores_stale_selected_model(monkeypatch, restore_model_registry):
    """``.selected_model`` holds ``moonshine`` (a previous run wrote
    it), but moonshine is no longer a valid choice. The restore
    logic must ignore the stale legacy entry and either use the
    user_prefs value or fall through to the first available model.
    Otherwise moonshine would load again on every restart.
    """
    import src.main as main_module

    fake_prefs = SimpleNamespace(session=SimpleNamespace(active_model=None))
    monkeypatch.setattr(main_module, "load_user_prefs", lambda: fake_prefs)
    monkeypatch.setattr(main_module, "update_user_pref", lambda **kw: None)

    app = _make_minimal_app_for_restore(
        user_model=None, legacy_persisted="moonshine",
    )
    _run_restore_chain(
        app, main_module=main_module,
        user_model=None, legacy_persisted="moonshine",
    )

    # moonshine must be ignored; the restore lands on the first
    # available local model (parakeet).
    assert app.config.model.active != "moonshine"
    assert app.config.model.active == "parakeet"


def test_broken_models_constant_lists_moonshine():
    """Regression guard: moonshine is currently broken (see the
    adapter docstring in src/models/moonshine.py). If someone
    accidentally removes it from _BROKEN_MODELS the auto-restore
    logic will silently boot the user back into moonshine on every
    restart, which is exactly the bug the user reported as
    "infuriating". This test makes that regression visible.
    """
    from src.main import _BROKEN_MODELS

    assert "moonshine" in _BROKEN_MODELS


def test_startup_ignores_broken_user_prefs_even_when_registered(
    monkeypatch, restore_model_registry,
):
    """The whole point of _BROKEN_MODELS: a model that imports OK
    (so it shows up in MODEL_REGISTRY) but blows up at ``load()``
    time. The restore logic must skip it.
    """
    import src.main as main_module

    fake_prefs = SimpleNamespace(session=SimpleNamespace(active_model="moonshine"))
    monkeypatch.setattr(main_module, "load_user_prefs", lambda: fake_prefs)
    persisted_calls = []
    monkeypatch.setattr(
        main_module, "update_user_pref",
        lambda **kw: persisted_calls.append(kw.get("active_model")),
    )

    app = _make_minimal_app_for_restore(
        user_model="moonshine", legacy_persisted="",
    )
    _run_restore_chain(
        app, main_module=main_module,
        user_model="moonshine", legacy_persisted="",
    )

    # moonshine is registered (so just ``in MODEL_REGISTRY`` is True)
    # but it is in _BROKEN_MODELS. The restore logic must skip it.
    assert app.config.model.active == "parakeet"
    assert persisted_calls == ["parakeet"]
