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

import json
import socket
import ssl
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.host import server as server_module
from src.host.server import HostedApiServer
from src.host_identity import get_identity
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


def _tls_http_get(port: int, path: str = "/health") -> tuple[str, bytes]:
    identity = get_identity()
    ctx = ssl.create_default_context(cadata=identity.cert_pem)
    ctx.check_hostname = False
    raw = socket.create_connection(("127.0.0.1", port), timeout=5.0)
    tls = ctx.wrap_socket(raw, server_hostname="voxnote-host")
    try:
        version = tls.version()
        tls.sendall(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Connection: close\r\n\r\n".encode("ascii")
        )
        chunks: list[bytes] = []
        while True:
            try:
                chunk = tls.recv(65536)
            except (socket.timeout, OSError):
                break
            if not chunk:
                break
            chunks.append(chunk)
        return version, b"".join(chunks)
    finally:
        tls.close()


def _plain_http_raw(port: int, path: str = "/health") -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as s:
        s.settimeout(3.0)
        s.sendall(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Connection: close\r\n\r\n".encode("ascii")
        )
        chunks: list[bytes] = []
        while True:
            try:
                chunk = s.recv(65536)
            except (socket.timeout, ConnectionResetError, OSError):
                break
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)


class TestTlsConfiguration:
    def test_build_config_forwards_ssl_and_enforces_min_tls(self):
        import uvicorn

        cfg = server_module._build_uvicorn_config(
            uvicorn,
            lambda *args: None,
            "127.0.0.1",
            0,
            "warning",
            ssl_certfile="C:/tmp/cert.pem",
            ssl_keyfile="C:/tmp/key.pem",
        )
        assert cfg.ssl_certfile == "C:/tmp/cert.pem"
        assert cfg.ssl_keyfile == "C:/tmp/key.pem"
        assert cfg.ssl_version == ssl.PROTOCOL_TLS_SERVER

    def test_build_config_fails_closed_without_ssl_support(self):
        class FakeConfig:
            def __init__(
                self,
                app,
                host,
                port,
                log_level=None,
                access_log=None,
                lifespan=None,
                log_config=None,
            ):
                self.app = app

        class FakeConfigModule:
            LOGGING_CONFIG = {
                "formatters": {"default": {}, "access": {}},
            }

        class FakeUvicorn:
            Config = FakeConfig
            config = FakeConfigModule()

        with pytest.raises(server_module.HostUnavailableError):
            server_module._build_uvicorn_config(
                FakeUvicorn,
                lambda *args: None,
                "127.0.0.1",
                0,
                "warning",
                ssl_certfile="cert.pem",
                ssl_keyfile="key.pem",
            )

    def test_build_config_requires_both_ssl_paths(self):
        import uvicorn

        with pytest.raises(server_module.HostUnavailableError):
            server_module._build_uvicorn_config(
                uvicorn,
                lambda *args: None,
                "127.0.0.1",
                0,
                "warning",
                ssl_certfile="cert.pem",
            )

    def test_failed_config_closes_materialized_tls_files(self, monkeypatch):
        captured: dict = {}

        def fake_build(
            uvicorn_module,
            app,
            host,
            port,
            log_level,
            ssl_certfile=None,
            ssl_keyfile=None,
        ):
            captured["cert"] = ssl_certfile
            captured["key"] = ssl_keyfile
            raise server_module.HostUnavailableError("simulated no TLS")

        monkeypatch.setattr(server_module, "_build_uvicorn_config", fake_build)
        public_port = _grab_free_port()
        admin_port = _grab_free_port()
        host = HostedApiServer()
        try:
            with pytest.raises(server_module.HostUnavailableError):
                host.start(
                    service=_make_service(),
                    host="127.0.0.1",
                    port=public_port,
                    log_level="warning",
                    admin_host="127.0.0.1",
                    admin_port=admin_port,
                )
            assert captured["cert"] and captured["key"]
            assert not Path(captured["cert"]).exists()
            assert not Path(captured["key"]).exists()
            assert host._ssl_certfile is None
            assert host._ssl_keyfile is None
            assert host.is_running is False
        finally:
            host.stop(timeout=2.0)


class TestHostedTls:
    def test_public_endpoint_is_https_and_negotiates_tls12_plus(self):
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
            assert host.endpoint == f"https://127.0.0.1:{public_port}"
            assert host.admin_endpoint == f"http://127.0.0.1:{admin_port}"
            certfile = host._ssl_certfile
            keyfile = host._ssl_keyfile
            assert certfile and Path(certfile).is_file()
            assert keyfile and Path(keyfile).is_file()

            version, response = _tls_http_get(public_port, "/health")
            assert version in ("TLSv1.2", "TLSv1.3")
            assert response.startswith(b"HTTP/1.1 200")
            head, body = response.split(b"\r\n\r\n", 1)
            payload = json.loads(body.decode("utf-8"))
            assert payload["host_id"] == get_identity().host_id

            # Plain HTTP against the public port must not produce an HTTP response.
            plain = _plain_http_raw(public_port, "/health")
            assert not plain.startswith(b"HTTP/")

            # Admin surface stays loopback plain HTTP.
            admin_plain = _plain_http_raw(admin_port, "/pair/devices")
            assert admin_plain.startswith(b"HTTP/1.1 200")
        finally:
            host.stop(timeout=3.0)
        assert host.endpoint == ""
        assert host._ssl_certfile is None
        assert not Path(certfile).exists()
        assert not Path(keyfile).exists()

    def test_watchdog_restart_keeps_tls(self):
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
            certfile = host._ssl_certfile
            old_thread = host._public_thread
            host._public_server.should_exit = True
            old_thread.join(timeout=5.0)
            assert not old_thread.is_alive()

            assert host._restart_worker("public") is True
            assert host._ssl_certfile == certfile
            assert Path(certfile).is_file()
            version, response = _tls_http_get(public_port, "/health")
            assert version in ("TLSv1.2", "TLSv1.3")
            assert response.startswith(b"HTTP/1.1 200")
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

    def test_run_api_standalone_uses_materialized_https_files(self, monkeypatch):
        import run as run_module
        import uvicorn

        captured: dict = {}

        def fake_run(app, **kwargs):
            captured["app"] = app
            captured.update(kwargs)
            cert_path = Path(kwargs["ssl_certfile"])
            key_path = Path(kwargs["ssl_keyfile"])
            identity = get_identity()
            assert cert_path.is_file()
            assert key_path.is_file()
            assert cert_path.read_text(encoding="ascii") == identity.cert_pem
            assert key_path.read_text(encoding="ascii") == identity.key_pem
            captured["cert_path"] = cert_path
            captured["key_path"] = key_path

        monkeypatch.setattr(uvicorn, "run", fake_run)
        run_module._run_api("127.0.0.1", 9000)
        assert captured["app"] == "src.api_server:app"
        assert captured["ssl_version"] == ssl.PROTOCOL_TLS_SERVER
        assert not captured["cert_path"].exists()
        assert not captured["key_path"].exists()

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
