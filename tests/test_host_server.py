"""Tests for the in-process hosted API server controller.

Focuses on the lifecycle around the preflight port-binding check:
without it, ``start()`` returns silently even when a worker thread
fails to bind, leaving the tray showing "api_hosting" while the
actual server is dead.

These tests are not exhaustive -- they verify the contract that
``start()`` either reaches a working dual-server state or raises
explicitly, and that ``is_running`` reflects the truth either way.
"""

from __future__ import annotations

import socket
import time
from unittest.mock import MagicMock

import pytest

from src.host.server import HostedApiServer
from src.models.service import TranscriptionService


class TestUvicornHardening:
    """Socket-level limits must never masquerade as client rejection."""

    def _config(self):
        import uvicorn

        from src.host.server import _build_uvicorn_config

        return _build_uvicorn_config(
            uvicorn, lambda *args: None, "127.0.0.1", 0, "warning"
        )

    def test_concurrency_high_enough_for_multiple_clients(self):
        # uvicorn answers excess connections with a bare HTTP 503 that
        # never reaches the app (invisible in the host log, seen by the
        # client as "rejected"). The app-level inference queue is the
        # real bound; 16 was too low for several clients + retries.
        cfg = self._config()
        assert cfg.limit_concurrency >= 128

    def test_worker_is_not_restarted_by_request_count(self):
        # The phone polls /health every 3s (~1200 requests/hour); the
        # old 1000-request cap bounced the public port mid-dictation
        # roughly every 50 minutes.
        cfg = self._config()
        assert cfg.limit_max_requests is None


def _make_service() -> TranscriptionService:
    """Return a TranscriptionService that does not try to load a model.

    ``TranscriptionService.__init__`` itself is lightweight; the heavy
    import of torch happens lazily on first ``transcribe()`` call.  We
    never call ``transcribe()`` in these tests, so this is safe.
    """
    return TranscriptionService("parakeet", "auto")


def _grab_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestPreflightPortCheck:
    """``start()`` must not return success when a port is already in use."""

    def setup_method(self) -> None:
        # Hold only the admin port; the public port is allocated per
        # test from a free OS-assigned port.  Holding both would make
        # the public preflight fail too, hiding the admin-path test.
        self._held: list[socket.socket] = [self._open_holder()]

    def teardown_method(self) -> None:
        for s in self._held:
            try:
                s.close()
            except Exception:
                pass

    @staticmethod
    def _open_holder() -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        return s

    def test_start_raises_when_public_port_in_use(self) -> None:
        held_public = self._held[0]
        port = held_public.getsockname()[1]
        admin_port = _grab_free_port()

        host = HostedApiServer()
        try:
            with pytest.raises(RuntimeError) as exc_info:
                host.start(
                    service=_make_service(),
                    host="127.0.0.1",
                    port=port,
                    log_level="warning",
                    admin_host="127.0.0.1",
                    admin_port=admin_port,
                )
        finally:
            # Cleanup any workers that might have partially started.
            try:
                host.stop(timeout=2.0)
            except Exception:
                pass

        assert "public" in str(exc_info.value).lower()
        assert "port" in str(exc_info.value).lower()
        # Critical: state must report NOT running so the next call to
        # start() can actually retry.
        assert host.is_running is False, (
            "is_running should be False after a failed start; "
            "a phantom-True state would silently break the tray toggle."
        )

    def test_start_raises_when_admin_port_in_use(self) -> None:
        public_port = _grab_free_port()
        held_admin = self._held[0]
        admin_port = held_admin.getsockname()[1]

        host = HostedApiServer()
        try:
            with pytest.raises(RuntimeError) as exc_info:
                host.start(
                    service=_make_service(),
                    host="127.0.0.1",
                    port=public_port,
                    log_level="warning",
                    admin_host="127.0.0.1",
                    admin_port=admin_port,
                )
        finally:
            try:
                host.stop(timeout=2.0)
            except Exception:
                pass

        assert "admin" in str(exc_info.value).lower()
        assert "port" in str(exc_info.value).lower()
        assert host.is_running is False

    def test_is_running_false_after_failed_start(self) -> None:
        """After a preflight failure, is_running must be False so the
        next start() can actually run instead of short-circuiting.
        """
        held = self._held[0]
        port = held.getsockname()[1]
        admin_port = _grab_free_port()

        host = HostedApiServer()
        try:
            with pytest.raises(RuntimeError):
                host.start(
                    service=_make_service(),
                    host="127.0.0.1",
                    port=port,
                    log_level="warning",
                    admin_host="127.0.0.1",
                    admin_port=admin_port,
                )
        finally:
            try:
                host.stop(timeout=2.0)
            except Exception:
                pass

        assert host.is_running is False
        # The endpoint should also be reset so the tray menu doesn't
        # display a stale URL.
        assert host.endpoint == ""


class TestSuccessfulStart:
    """When ports are free, ``start()`` brings both servers up and
    ``stop()`` tears them down cleanly."""

    def test_start_stop_round_trip(self) -> None:
        public_port = _grab_free_port()
        admin_port = _grab_free_port()

        host = HostedApiServer()
        try:
            host.start(
                service=_make_service(),
                host="127.0.0.1",
                port=public_port,
                log_level="warning",
                admin_host="127.0.0.1",
                admin_port=admin_port,
            )
            assert host.is_running is True
            # Both ports must be reachable.
            for port in (public_port, admin_port):
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(2.0)
                    s.connect(("127.0.0.1", port))
        finally:
            host.stop(timeout=3.0)

        assert host.is_running is False
        assert host.endpoint == ""

    def test_double_start_is_idempotent(self) -> None:
        """Calling start() while already running should be a no-op
        that does not raise and does not reset state.
        """
        public_port = _grab_free_port()
        admin_port = _grab_free_port()

        host = HostedApiServer()
        try:
            host.start(
                service=_make_service(),
                host="127.0.0.1",
                port=public_port,
                log_level="warning",
                admin_host="127.0.0.1",
                admin_port=admin_port,
            )
            first_endpoint = host.endpoint
            # Second start() is a no-op
            host.start(
                service=_make_service(),
                host="127.0.0.1",
                port=public_port,
                log_level="warning",
                admin_host="127.0.0.1",
                admin_port=admin_port,
            )
            assert host.endpoint == first_endpoint
        finally:
            host.stop(timeout=3.0)

    def test_recovery_after_failed_start(self) -> None:
        """A failed preflight should not poison the instance -- a
        subsequent successful start() on free ports must work.
        """
        public_port = _grab_free_port()
        admin_port = _grab_free_port()

        host = HostedApiServer()
        # 1. Fail with a held port
        held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        held.bind(("127.0.0.1", public_port))
        held.listen(1)
        try:
            with pytest.raises(RuntimeError):
                host.start(
                    service=_make_service(),
                    host="127.0.0.1",
                    port=public_port,
                    log_level="warning",
                    admin_host="127.0.0.1",
                    admin_port=admin_port,
                )
        finally:
            held.close()

        assert host.is_running is False

        # 2. Now succeed on the same ports
        try:
            host.start(
                service=_make_service(),
                host="127.0.0.1",
                port=public_port,
                log_level="warning",
                admin_host="127.0.0.1",
                admin_port=admin_port,
            )
            assert host.is_running is True
            # Both ports listening
            for port in (public_port, admin_port):
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(2.0)
                    s.connect(("127.0.0.1", port))
        finally:
            host.stop(timeout=3.0)


class TestWorkerWatchdog:
    """A dead uvicorn worker used to leave port 9000 permanently closed
    while the app lived on -- clients got connection-refused forever.
    The watchdog must rebuild the surface automatically."""

    def test_dead_public_worker_is_auto_restarted(self) -> None:
        import threading as th

        public_port = _grab_free_port()
        admin_port = _grab_free_port()

        host = HostedApiServer()
        try:
            host.start(
                service=_make_service(),
                host="127.0.0.1",
                port=public_port,
                log_level="warning",
                admin_host="127.0.0.1",
                admin_port=admin_port,
            )
            host._watchdog_interval = 0.3
            old_public_thread = host._public_thread

            # Kill ONLY the public surface gracefully (the exact failure
            # mode seen in the field: serve() returned, port closed).
            host._public_server.should_exit = True
            old_public_thread.join(timeout=5.0)
            assert not old_public_thread.is_alive()

            # Port must be down right now.
            with pytest.raises(OSError):
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(1.0)
                    s.connect(("127.0.0.1", public_port))

            # Watchdog revives it automatically.
            deadline = time.time() + 8.0
            revived = False
            while time.time() < deadline:
                thread = host._public_thread
                if (
                    thread is not None
                    and thread is not old_public_thread
                    and thread.is_alive()
                ):
                    try:
                        with socket.socket(
                            socket.AF_INET, socket.SOCK_STREAM
                        ) as s:
                            s.settimeout(1.0)
                            s.connect(("127.0.0.1", public_port))
                        revived = True
                        break
                    except OSError:
                        pass
                time.sleep(0.2)
            assert revived, "watchdog did not revive the dead public worker"
        finally:
            host.stop(timeout=3.0)

    def test_restart_budget_exhausted_short_circuits(self) -> None:
        host = HostedApiServer()
        host._worker_restart_times = [
            time.time()
        ] * host.MAX_WORKER_RESTARTS_PER_HOUR

        assert host._restart_worker("public") is False
        # Nothing was rebuilt (budget check precedes any rebuild work).
        assert host._public_thread is None

    def test_stop_signals_the_watchdog(self) -> None:
        public_port = _grab_free_port()
        admin_port = _grab_free_port()

        host = HostedApiServer()
        host.start(
            service=_make_service(),
            host="127.0.0.1",
            port=public_port,
            log_level="warning",
            admin_host="127.0.0.1",
            admin_port=admin_port,
        )
        watchdog = host._watchdog_thread
        assert watchdog is not None and watchdog.is_alive()

        host.stop(timeout=3.0)

        assert host._watchdog_stop.is_set()
