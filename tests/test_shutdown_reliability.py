"""No native/GPU teardown, second model load, or work revival during shutdown."""
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from src import api_server
from src.asr_queue import AsrJobQueue, AsrQueueStopped
from src.host.server import HostedApiServer
from src.main import Application
from src.models.service import TranscriptionService
from src.models import service as service_module


def service_with_adapter():
    svc = TranscriptionService("parakeet")
    adapter = MagicMock()
    adapter.is_loaded = True
    adapter.device = "cuda"
    adapter.transcribe.return_value = "safe mock text"
    svc._adapter = adapter
    return svc, adapter


def test_process_shutdown_retains_gpu_refs_and_fences_all_new_work():
    svc, adapter = service_with_adapter()
    svc.shutdown(unload=False)
    assert svc._adapter is adapter and svc.is_stopping
    adapter.unload.assert_not_called()
    assert svc.inference_status["phase"] == "stopping"
    assert not svc.inference_status["ready"]
    for operation in (
        svc.load_model,
        lambda: svc.transcribe(np.ones(8)),
        lambda: svc.switch_model("parakeet"),
    ):
        with pytest.raises(RuntimeError, match="stopping"):
            operation()
    adapter.transcribe.assert_not_called()
    assert svc.unload_model() is False


def test_model_lock_waiter_cannot_start_inference_after_quit():
    svc, adapter = service_with_adapter()
    entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
    errors = []
    original_check = svc._check_running

    def check():
        original_check()
        if threading.current_thread().name == "waiting-inference":
            waiting.set()

    svc._check_running = check

    def transcribe(audio):
        entered.set()
        assert release.wait(3)
        return "ok"

    adapter.transcribe.side_effect = transcribe

    def run():
        try:
            svc.transcribe(np.ones(8))
        except RuntimeError as exc:
            errors.append(exc)

    first = threading.Thread(target=run)
    second = threading.Thread(target=run, name="waiting-inference")
    first.start()
    try:
        assert entered.wait(2)
        second.start()
        assert waiting.wait(2)
        svc.shutdown(unload=False)
        assert svc.inference_status["activity"] == "inference"
        adapter.unload.assert_not_called()
    finally:
        release.set()
        first.join(3)
        if second.ident is not None:
            second.join(3)
    assert adapter.transcribe.call_count == 1
    assert len(errors) == 1 and "stopping" in str(errors[0])


def test_quit_during_cold_load_skips_warmup_and_native_unload(monkeypatch):
    from src.utils import native_deps

    monkeypatch.setattr(native_deps, "check_native_dependencies", lambda **kw: (True, None))
    monkeypatch.setattr(native_deps, "check_cpu_only_parakeet_compatible", lambda **kw: (True, None))
    svc = TranscriptionService("parakeet")
    adapter = MagicMock()
    adapter.device = "cuda"
    entered, release = threading.Event(), threading.Event()

    def load(**kwargs):
        entered.set()
        assert release.wait(3)

    adapter.load.side_effect = load
    monkeypatch.setattr(service_module, "get_adapter", lambda name: adapter)
    thread = threading.Thread(target=svc.load_model)
    thread.start()
    try:
        assert entered.wait(2)
        assert svc.inference_status["phase"] == "loading"
        svc.shutdown(unload=False)
        release.set()
        thread.join(3)
        assert not thread.is_alive() and svc._adapter is adapter
        assert not svc.inference_status["ready"]
        adapter.warmup.assert_not_called()
        adapter.unload.assert_not_called()
    finally:
        release.set()
        thread.join(3)


def test_queue_pause_drains_accepted_jobs_but_process_shutdown_cancels_waiting():
    queue = AsrJobQueue()
    entered, release = threading.Event(), threading.Event()
    cancelled = MagicMock()
    work = MagicMock()

    def running():
        entered.set()
        assert release.wait(3)
        return "finished"

    try:
        first = queue.submit("a", running)
        assert entered.wait(2)
        second = queue.submit("b", work, on_cancel=cancelled)
        queue.pause()
        with pytest.raises(AsrQueueStopped):
            queue.submit("c", work)
        assert not first.cancelled() and not second.cancelled()
        queue.shutdown(cancel_pending=True)
        assert second.cancelled() and not first.cancelled()
        cancelled.assert_called_once()
        assert queue.snapshot()["active"] == 1
        release.set()
        assert first.result(timeout=3) == "finished"
        work.assert_not_called()
        assert queue.snapshot()["active"] == 0
        with pytest.raises(AsrQueueStopped):
            queue.resume()
    finally:
        release.set()
        queue._executor.shutdown(wait=True)


def test_hosted_detach_cannot_create_standalone_service(monkeypatch):
    queue = AsrJobQueue()
    monkeypatch.setattr(api_server, "_asr_jobs", queue)
    monkeypatch.setattr(api_server, "_external_service", None)
    monkeypatch.setattr(api_server, "service", None)
    constructor = MagicMock(side_effect=AssertionError("second model service"))
    monkeypatch.setattr(api_server, "TranscriptionService", constructor)
    try:
        api_server.set_external_service(None, allow_standalone=False)
        with pytest.raises(api_server.HTTPException) as exc:
            api_server._get_service()
        assert exc.value.status_code == 503
        assert exc.value.detail["code"] == "host_stopping"
        constructor.assert_not_called()
        assert not queue.snapshot()["accepting"]
    finally:
        queue.shutdown()


def test_stop_preserves_live_http_worker_and_prevents_overlapping_restart(monkeypatch):
    queue = AsrJobQueue()
    monkeypatch.setattr(api_server, "_asr_jobs", queue)
    monkeypatch.setattr(api_server, "_external_service", MagicMock())
    release = threading.Event()
    worker = threading.Thread(target=lambda: release.wait(3))
    host = HostedApiServer()
    host._public_server = SimpleNamespace(should_exit=False)
    host._public_thread = worker
    host._running = True
    worker.start()
    try:
        host.stop(timeout=0.01)
        assert not host.is_running and host._public_thread is worker
        assert host._public_server.should_exit
        assert not queue.snapshot()["accepting"]
        with pytest.raises(RuntimeError, match="still stopping"):
            host.start(MagicMock())
        release.set()
        worker.join(3)
        host.stop(timeout=0.01)
        assert host._public_thread is None
    finally:
        release.set()
        worker.join(3)
        queue.shutdown()


def test_application_fences_work_before_http_stop_and_skips_gpu_unload(monkeypatch):
    app = Application.__new__(Application)
    app._running = True
    for name in ("_shutdown_event", "_outbox_wake", "_streaming_stop_event"):
        setattr(app, name, threading.Event())
    app._load_state_lock = threading.Lock()
    app._floating_controller = None
    app._pending_streaming_start = False
    for name in ("_pending_streaming_thread", "_streaming_thread", "_streaming_finalize_thread", "_vad_thread", "_level_thread"):
        setattr(app, name, None)
    app.audio = SimpleNamespace(is_recording=False)
    app.transcription = MagicMock()
    app.hotkey = MagicMock()
    app.tray = MagicMock()
    app.logger = MagicMock()
    cancel_queue = MagicMock()
    monkeypatch.setattr(api_server, "shutdown_asr_jobs", cancel_queue)

    def stopped_http():
        assert app._shutdown_event.is_set()
        app.transcription.begin_shutdown.assert_called_once()
        cancel_queue.assert_called_once()

    app.host = SimpleNamespace(stop=stopped_http)
    app.shutdown()
    app.transcription.shutdown.assert_called_once_with(unload=False)
    app.shutdown()  # idempotent
    assert app.transcription.shutdown.call_count == 1


def test_single_instance_guard_survives_event_loop_stop_until_process_exit(monkeypatch):
    from src import main as main_module, single_instance

    stopped = threading.Event()
    stopped.set()
    app = SimpleNamespace(_shutdown_event=stopped, run=lambda: None)
    monkeypatch.setenv("SRS_FAULTHANDLER_FILE", "0")
    monkeypatch.setattr("faulthandler.enable", lambda: None)
    monkeypatch.setattr(main_module, "Application", lambda: app)
    monkeypatch.setattr(single_instance, "acquire", lambda: True)
    release = MagicMock()
    monkeypatch.setattr(single_instance, "release", release)
    main_module.main()
    release.assert_not_called()


def test_tray_stop_and_state_render_use_same_lock():
    from src.tray.tray import SystemTray

    tray = SystemTray.__new__(SystemTray)
    tray._icon_lock = threading.Lock()
    tray._icon = MagicMock()
    icon = tray._icon
    tray._streaming_timer = None
    tray._thread = None
    tray._stop_generic_pulse = MagicMock()
    tray._state_error = None
    entered, release, stopping = threading.Event(), threading.Event(), threading.Event()

    def paint(color):
        entered.set()
        assert release.wait(3)

    tray._paint_state_icon_locked = paint
    update = threading.Thread(target=lambda: tray.set_state("idle"))

    def stop():
        stopping.set()
        tray.stop()

    shutdown = threading.Thread(target=stop)
    update.start()
    try:
        assert entered.wait(2)
        shutdown.start()
        assert stopping.wait(2)
        assert tray._icon is icon  # cannot detach during the blocked render
    finally:
        release.set()
        update.join(3)
        if shutdown.ident is not None:
            shutdown.join(3)
    assert tray._icon is None
    icon.stop.assert_called_once()


def test_accepted_jobs_prevent_idle_unload_after_hosting_off(monkeypatch):
    from src.state import AppState

    queue = AsrJobQueue()
    monkeypatch.setattr(api_server, "_asr_jobs", queue)
    entered, release = threading.Event(), threading.Event()

    def work():
        entered.set()
        assert release.wait(3)

    host = HostedApiServer()
    app = Application.__new__(Application)
    app.host = host
    app.state = SimpleNamespace(state=AppState.IDLE)
    app._auto_unload_minutes = 1
    app._last_activity_time = 0
    app.transcription = MagicMock()
    app.transcription.is_model_loaded = True
    app.logger = MagicMock()
    app._update_tray_state = MagicMock()
    try:
        future = queue.submit("a", work)
        assert entered.wait(2)
        assert not host.is_running and host.in_flight_count == 0
        app._check_auto_unload()
        app.transcription.unload_model.assert_not_called()
        release.set()
        future.result(timeout=3)
        app._check_auto_unload()
        app.transcription.unload_model.assert_called_once()
    finally:
        release.set()
        queue._executor.shutdown(wait=True)


def test_unloading_is_not_ready_and_exposes_teardown_activity():
    svc, adapter = service_with_adapter()
    entered, release = threading.Event(), threading.Event()

    def unload():
        entered.set()
        assert release.wait(3)

    adapter.unload.side_effect = unload
    thread = threading.Thread(target=svc.unload_model)
    thread.start()
    try:
        assert entered.wait(2)
        assert svc.inference_status["activity"] == "unloading"
        assert not svc.inference_status["ready"]
        svc.shutdown(unload=False)  # must not contend with ongoing teardown
        adapter.unload.assert_called_once()
    finally:
        release.set()
        thread.join(3)


def test_quit_prevents_oom_fallback_unload_and_cpu_reload():
    svc, adapter = service_with_adapter()

    def oom(audio):
        svc.begin_shutdown()
        raise RuntimeError("CUDA out of memory")

    adapter.transcribe.side_effect = oom
    try:
        with pytest.raises(RuntimeError, match="stopping"):
            svc.transcribe(np.ones(8))
        adapter.unload.assert_not_called()
        assert adapter.transcribe.call_count == 1
    finally:
        svc.shutdown(unload=False)


def test_cpu_parakeet_unload_does_not_touch_cuda(monkeypatch):
    import sys
    from src.models.parakeet import ParakeetAdapter

    torch = MagicMock()
    monkeypatch.setitem(sys.modules, "torch", torch)
    adapter = ParakeetAdapter()
    adapter._model = object()
    adapter.unload()
    torch.cuda.empty_cache.assert_not_called()
    torch.cuda.is_available.assert_not_called()
    assert not adapter.is_loaded
