"""In-process FastAPI/Uvicorn host server controller.

Owns the lifecycle of two Uvicorn servers that host the SpeechRecognitionSystem
HTTP API in the same process as the desktop app.  The two surfaces run on
separate ports:

* **public** (user-configurable bind; default ``0.0.0.0:9000``, HTTPS only):
  only the transcription endpoints (``/asr``, ``/v1/audio/transcriptions``),
  ``/health``, and the pairing endpoints (``/pair/begin``,
  ``/pair/complete``, ``/pair/me``).  The public listener uses the host's
  self-signed certificate (TLS >= 1.2) and has no HTTP fallback; it starts
  only if uvicorn supports SSL config and the host identity is readable.  The
  public surface exposes nothing that lets a LAN caller enumerate or revoke
  paired devices, silently switch the host's model, or start a session.
* **admin** (loopback only; default ``127.0.0.1:9001``, plain HTTP): pairing
  session control (``POST /pair/start``, ``GET /pair/session/{id}``,
  ``POST /pair/session/{id}/decision``), paired-device
  listing/permission/revocation (``GET /pair/devices``,
  ``PATCH /pair/devices/{id}``, ``DELETE /pair/devices/{id}``) and
  ``POST /model/switch``.  Binding to ``127.0.0.1`` keeps the admin
  surface off the LAN; only processes on the host machine can reach it.

Both servers share the desktop app's :class:`TranscriptionService` so the
same loaded model serves local dictation and remote API requests.
Activity from API requests updates the host's in-flight counter and
last-request timestamp so the desktop app can defer auto-unload while
remote clients are active.

fastapi and uvicorn are lazy-imported inside ``start()`` so this module can be
imported even when the optional API extras are not installed. An informative
``HostUnavailableError`` is raised only when the user attempts to enable
hosting without the required dependencies. ``python -m src.api_server``
continues to work as a standalone fallback that exposes both routers on a
single combined ``app``.

Security defaults: loopback binds (``127.0.0.1``, ``localhost``, ``::1``) may
run unauthenticated for local UX. Non-loopback binds no longer require an
``API_KEY``: the host offers device pairing (matching-code SAS flow plus the
hidden legacy PIN fallback) so the host UI can mint per-device bearer tokens
without the user ever hand-authoring a credential. The transcription
endpoints still require a paired-device bearer (or the legacy ``API_KEY``)
for non-loopback callers; see :mod:`src.pairing` and the auth flow in
:mod:`src.api_server`. If the operator does not start API hosting on a
non-loopback bind, this controller is never reached.
"""

import inspect
import logging
import os
import ssl
import sys
import threading
import time
from contextlib import ExitStack
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_UVICORN_SERVER_CLS: Any = None


def _uvicorn_server_cls(uvicorn_module: Any) -> Any:
    """Return (and cache) a uvicorn.Server subclass that ignores signals.

    Signal handling is owned by the desktop app; two servers share one
    process, so each must not install its own handlers. Kept at module
    level so the watchdog can rebuild dead workers with the same class.
    """
    global _UVICORN_SERVER_CLS
    if _UVICORN_SERVER_CLS is None:
        class _UvicornServer(uvicorn_module.Server):
            def install_signal_handlers(self) -> None:
                return None

        _UVICORN_SERVER_CLS = _UvicornServer
    return _UVICORN_SERVER_CLS


def _is_loopback(host: str) -> bool:
    normalized = (host or "").strip().lower().strip("[]")
    return normalized in {"localhost", "::1"} or normalized.startswith("127.")


def _raise_port_in_use(surface: str, host: str, port: int) -> None:
    """Raise a clear ``RuntimeError`` when a port is already in use.

    Used by ``HostedApiServer.start`` to surface a useful error to
    the tray when the public or admin port is occupied by another
    process -- without this the worker thread dies silently and the
    user sees the host toggle as "broken".
    """
    raise RuntimeError(
        f"Cannot start {surface} API server on {host}:{port}: "
        f"the port is already in use by another process. "
        f"Stop the other process, or change the bind address / port "
        f"in config.yaml and try again."
    )


def _build_uvicorn_config(
    uvicorn_module: Any,
    app: Any,
    host: str,
    port: int,
    log_level: str,
    ssl_certfile: Optional[str] = None,
    ssl_keyfile: Optional[str] = None,
) -> Any:
    """Build a Uvicorn Config with conservative hardening flags.

    Each flag is gated on the installed Uvicorn version's ``Config`` signature
    so the same code works across the range of supported versions.

    When ``ssl_certfile``/``ssl_keyfile`` are requested, the installed
    Uvicorn ``Config`` MUST support both keys; otherwise
    :class:`HostUnavailableError` is raised so the public listener never
    silently falls back to plain HTTP.  TLS 1.2 is the minimum (via
    ``ssl.PROTOCOL_TLS_SERVER``); TLS 1.3 is used when both peers support it.

    The default ``LOGGING_CONFIG`` shipped with Uvicorn sets
    ``use_colors: None`` on the ``default`` formatter, which makes
    :class:`uvicorn.logging.DefaultFormatter` probe ``sys.stdout.isatty()``
    at instantiation time.  Under ``pythonw.exe`` (the silent Windows
    launcher used by ``start.bat`` and by the user's Desktop ``.lnk``)
    ``sys.stdout`` is ``None``, so that probe raises ``AttributeError``,
    which the stdlib ``logging.config`` machinery wraps as
    ``ValueError: Unable to configure formatter 'default'``.  We pass a
    shallow-copied ``log_config`` with ``use_colors`` pinned to ``False``
    so Uvicorn never touches ``sys.stdout`` from inside its formatter
    factory.  The redirect in ``launch.pyw`` is the broader safety net
    for the rest of the codebase; this is the targeted fix that keeps
    Uvicorn from being the corner case that surfaces the bug first.
    """
    log_config: dict = dict(uvicorn_module.config.LOGGING_CONFIG)
    formatters = dict(log_config.get("formatters") or {})
    if "default" in formatters:
        default_fmt = dict(formatters["default"])
        default_fmt["use_colors"] = False
        formatters["default"] = default_fmt
    if "access" in formatters:
        access_fmt = dict(formatters["access"])
        access_fmt["use_colors"] = False
        formatters["access"] = access_fmt
    log_config["formatters"] = formatters

    candidate_kwargs: dict = {
        "log_level": log_level,
        "access_log": False,
        "lifespan": "on",
        "log_config": log_config,
    }
    hardening: dict = {
        # Concurrency is governed by the app-level inference queue (one
        # model call at a time), NOT by the socket layer. 16 was too low
        # for several clients: uvicorn answers excess connections with a
        # bare HTTP 503 that never reaches the app, so the client sees
        # "rejected" with no host-side trace (reproduced 2026-09-13:
        # 30 parallel /health -> 2x503 while the log stayed clean).
        # 128 keeps an upper bound while never rejecting a realistic
        # number of paired clients, retries included.
        "limit_concurrency": 128,
        # Never restart the worker because of a request count. The
        # phone's 3s health polling alone is ~1200 requests/hour, which
        # tripped the old 1000-request cap and bounced the public port
        # mid-dictation roughly every 50 minutes (clients saw
        # connection-refused bursts they could not recover from). The
        # watchdog still rebuilds genuinely crashed workers.
        "limit_max_requests": None,
        "timeout_keep_alive": 15,
        "timeout_graceful_shutdown": 10,
        "h11_max_incomplete_event_size": 64 * 1024,
        "server_header": False,
        "date_header": False,
        "forwarded_allow_ips": "127.0.0.1",
    }
    try:
        config_params = inspect.signature(uvicorn_module.Config).parameters
    except (TypeError, ValueError):
        config_params = {}
    want_ssl = ssl_certfile is not None or ssl_keyfile is not None
    if want_ssl:
        if not ssl_certfile or not ssl_keyfile:
            raise HostUnavailableError(
                "TLS requested for the public API but ssl_certfile/"
                "ssl_keyfile are incomplete; refusing to start plain HTTP."
            )
        if "ssl_certfile" not in config_params or "ssl_keyfile" not in config_params:
            raise HostUnavailableError(
                "Installed uvicorn Config does not support ssl_certfile/"
                "ssl_keyfile; refusing to start the public API over plain HTTP."
            )
        candidate_kwargs["ssl_certfile"] = ssl_certfile
        candidate_kwargs["ssl_keyfile"] = ssl_keyfile
        if "ssl_version" in config_params:
            # PROTOCOL_TLS_SERVER enforces min TLS 1.2 on Python/OpenSSL.
            candidate_kwargs["ssl_version"] = ssl.PROTOCOL_TLS_SERVER
    for key, value in hardening.items():
        if key in config_params:
            candidate_kwargs[key] = value
    # Drop log_config if this Uvicorn version's Config does not accept
    # it (it has been present since 0.x; this is just defensive).
    if "log_config" not in config_params:
        candidate_kwargs.pop("log_config", None)
    return uvicorn_module.Config(app, host=host, port=port, **candidate_kwargs)


class HostUnavailableError(RuntimeError):
    """Raised when FastAPI/Uvicorn dependencies are not installed."""


class HostedApiServer:
    """Manages the in-process Uvicorn servers hosting the speech recognition API.

    Starts two ASGI apps:

    * the public surface (transcription + pairing bootstrap) bound to a
      user-configurable host/port (defaults to ``0.0.0.0:9000``);
    * the admin surface (paired-device management, model switching) bound
      to ``127.0.0.1`` only, on a separate port (default 9001).

    The standalone CLI fallback (``python -m src.api_server``) exposes
    both routers on a single combined app for backwards compatibility; the
    desktop tray uses the split-port deployment to keep admin off the LAN.

    Thread-safe: start/stop and activity updates use internal locks.
    Designed to be called from the tray thread (start/stop) and the Uvicorn
    worker threads (activity middleware callback).
    """

    DEFAULT_ADMIN_HOST: str = "127.0.0.1"
    DEFAULT_ADMIN_PORT: int = 9001

    # Watchdog tuning: how often a dead worker is noticed, and how many
    # auto-restarts are allowed per hour before giving up (a permanently
    # broken port must not become a hot restart loop).
    WATCHDOG_INTERVAL_SECONDS: float = 5.0
    MAX_WORKER_RESTARTS_PER_HOUR: int = 6

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._public_server: Any = None
        self._public_thread: Optional[threading.Thread] = None
        self._admin_server: Any = None
        self._admin_thread: Optional[threading.Thread] = None
        self._running = False
        self._host = "127.0.0.1"
        self._port = 9000
        self._admin_host = self.DEFAULT_ADMIN_HOST
        self._admin_port = self.DEFAULT_ADMIN_PORT
        self._endpoint = ""
        self._in_flight_lock = threading.Lock()
        self._in_flight = 0
        self._last_request_time: float = 0.0
        self._on_request_event: Optional[Callable[[str], None]] = None
        # Watchdog: auto-restart dead uvicorn workers while hosting stays
        # enabled. Without it, an accept-loop collapse (Windows uvicorn
        # under a burst of concurrent uploads, 2026-08-27 04:22) closed
        # port 9000 permanently while the app process lived on healthy.
        self._watchdog_thread: Optional[threading.Thread] = None
        self._watchdog_stop = threading.Event()
        self._watchdog_interval: float = self.WATCHDOG_INTERVAL_SECONDS
        self._uvicorn_module: Any = None
        self._log_level = "info"
        self._state_by_name: dict[str, dict] = {}
        self._worker_restart_times: list[float] = []
        # Public TLS material: a private temp dir produced by
        # HostIdentity.materialize_ssl_files(), kept alive for the whole
        # listener lifetime (including watchdog restarts) and removed on stop
        # or failed start.
        self._ssl_stack: Optional[ExitStack] = None
        self._ssl_certfile: Optional[str] = None
        self._ssl_keyfile: Optional[str] = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def host(self) -> str:
        with self._lock:
            return self._host

    @property
    def port(self) -> int:
        with self._lock:
            return self._port

    @property
    def admin_host(self) -> str:
        with self._lock:
            return self._admin_host

    @property
    def admin_port(self) -> int:
        with self._lock:
            return self._admin_port

    @property
    def endpoint(self) -> str:
        with self._lock:
            return self._endpoint

    @property
    def admin_endpoint(self) -> str:
        with self._lock:
            return f"http://{self._admin_host}:{self._admin_port}"

    @property
    def in_flight_count(self) -> int:
        with self._in_flight_lock:
            return self._in_flight

    @property
    def has_active_requests(self) -> bool:
        if self.in_flight_count > 0:
            return True
        # A 503/pending HTTP response ends its connection, NOT accepted work.
        # Keep the model resident across segment-lock gaps after Hosting OFF.
        api_module = sys.modules.get("src.api_server")
        return api_module is not None and api_module._asr_jobs.snapshot()["active"] > 0

    @property
    def last_request_time(self) -> float:
        return self._last_request_time

    def _close_ssl_material(self) -> None:
        """Close the materialized TLS temp dir (idempotent, best effort)."""
        with self._lock:
            stack = self._ssl_stack
            self._ssl_stack = None
            self._ssl_certfile = None
            self._ssl_keyfile = None
        if stack is not None:
            try:
                stack.close()
            except Exception:
                logger.exception("Failed to clean up materialized TLS files")

    def set_on_request_event(self, cb: Optional[Callable[[str], None]]) -> None:
        """Set an optional callback invoked with 'begin' or 'end' per API request.

        The callback is invoked from the Uvicorn worker thread. Implementations
        must be brief and non-blocking. Exceptions raised by the callback are
        caught and logged.
        """
        self._on_request_event = cb

    def _record_event(self, event: str) -> None:
        now = time.time()
        with self._in_flight_lock:
            if event == "begin":
                self._in_flight += 1
            elif event == "end" and self._in_flight > 0:
                self._in_flight -= 1
            self._last_request_time = now
        cb = self._on_request_event
        if cb is not None:
            try:
                cb(event)
            except Exception:
                logger.exception("on_request_event callback failed (%s)", event)

    def start(
        self,
        service: Any,
        host: str = "127.0.0.1",
        port: int = 9000,
        log_level: str = "info",
        token: Optional[str] = None,
        admin_host: Optional[str] = None,
        admin_port: Optional[int] = None,
    ) -> None:
        """Start the public (HTTPS) + admin (loopback HTTP) API servers.

        The public surface binds to ``host``:``port`` over TLS using the
        host identity certificate (TLS >= 1.2, no HTTP fallback) and serves
        transcription plus pairing.  The admin surface always binds to
        loopback (``admin_host`` defaults to ``127.0.0.1``, ``admin_port``
        defaults to 9001) over plain HTTP and serves pairing session control,
        paired-device management and model switching.  ``admin_host`` is
        forced to loopback even if a non-loopback value is supplied, since
        admin access must never leave the host machine.

        Loopback hosts (``127.0.0.1``, ``localhost``, ``::1``) may run without a
        token for local UX. Non-loopback public binds are allowed without a
        token because the public surface exposes the pairing flow that mints
        per-device bearer tokens; remote clients without a paired token (and
        without the legacy ``API_KEY``) are rejected at request time by
        :mod:`src.api_server`. A warning is logged when the operator binds
        the public surface to a non-loopback host without any token
        configured.

        Raises:
            HostUnavailableError: if fastapi/uvicorn are not installed, the
                API server module cannot be imported, or uvicorn cannot be
                configured for TLS.
            HostIdentityError: if the host identity is corrupt/unreadable.
            OSError: if either port is already in use (raised from the
                worker thread; surface via ``is_running`` checks).
        """
        with self._lock:
            if self._running:
                logger.info(
                    "Hosted API server already running on %s:%d",
                    self._host,
                    self._port,
                )
                return
            if any(thread is not None and thread.is_alive() for thread in (
                self._public_thread, self._admin_thread, self._watchdog_thread,
            )):
                raise RuntimeError("Previous hosted API workers are still stopping; retry hosting after they exit")

            effective_token: Optional[str] = token
            if effective_token is None:
                env_token = os.environ.get("API_KEY")
                if env_token:
                    effective_token = env_token

            if not _is_loopback(host) and not (effective_token or "").strip():
                logger.warning(
                    "Starting HTTPS API on non-loopback host '%s' without an API "
                    "token. Devices must complete pairing (matching code or PIN) "
                    "to call /asr and /v1/audio/transcriptions; set the API_KEY "
                    "environment variable for an additional admin credential.",
                    host,
                )

            # Admin surface is always loopback-only.
            effective_admin_host = admin_host or self.DEFAULT_ADMIN_HOST
            effective_admin_port = admin_port or self.DEFAULT_ADMIN_PORT
            if not _is_loopback(effective_admin_host):
                logger.warning(
                    "Refusing to bind admin surface to non-loopback host "
                    "'%s'; forcing loopback.",
                    effective_admin_host,
                )
                effective_admin_host = self.DEFAULT_ADMIN_HOST

            try:
                import uvicorn  # type: ignore  # lazy import
            except ImportError as exc:
                raise HostUnavailableError(
                    "API hosting requires 'fastapi' and 'uvicorn'. "
                    "Install with: pip install -r requirements-api.txt"
                ) from exc

            try:
                from src import api_server as api_module  # lazy import
            except ImportError as exc:
                raise HostUnavailableError(
                    f"Failed to import API server module: {exc}"
                ) from exc

            # Pre-flight: try to bind each port ourselves before handing
            # it to uvicorn.  uvicorn's bind failure surfaces only from
            # the worker thread (via Server.started=False or an
            # OSError in Server.run()), which means our ``start()``
            # would otherwise return "success" with a dead server --
            # the previous behaviour that caused the host toggle to
            # silently fail when another process was already using
            # 9000 or 9001.
            if not self._precheck_port("public", host, port):
                _raise_port_in_use("public", host, port)
            if not self._precheck_port(
                "admin", effective_admin_host, effective_admin_port
            ):
                _raise_port_in_use(
                    "admin", effective_admin_host, effective_admin_port
                )

            # Load the host identity and materialize its cert/key into a
            # private temp dir for the PUBLIC listener only. The admin
            # surface stays loopback plain HTTP. A corrupt identity raises
            # HostIdentityError here (fail closed, no plain HTTP fallback).
            try:
                from src import host_identity as host_identity_module
            except ImportError as exc:
                raise HostUnavailableError(
                    f"Host identity module unavailable (install 'cryptography'): {exc}"
                ) from exc
            identity = host_identity_module.get_identity()
            ssl_stack = ExitStack()
            try:
                certfile, keyfile = ssl_stack.enter_context(
                    identity.materialize_ssl_files()
                )
            except Exception:
                ssl_stack.close()
                raise

            server_cls = _uvicorn_server_cls(uvicorn)
            try:
                public_config = _build_uvicorn_config(
                    uvicorn,
                    app=api_module.public_app,
                    host=host,
                    port=port,
                    log_level=log_level,
                    ssl_certfile=certfile,
                    ssl_keyfile=keyfile,
                )
                admin_config = _build_uvicorn_config(
                    uvicorn,
                    app=api_module.admin_app,
                    host=effective_admin_host,
                    port=effective_admin_port,
                    log_level=log_level,
                )
                public_server = server_cls(public_config)
                admin_server = server_cls(admin_config)
            except Exception:
                ssl_stack.close()
                raise

            api_module.set_external_service(service)
            api_module.set_activity_listener(self._record_event)
            if effective_token is not None:
                api_module.set_api_key(effective_token)
            elif _is_loopback(host):
                api_module.set_api_key(None)

            # Track whether each server actually reached the
            # ``started`` state.  Uvicorn's ``Server.started`` flag flips
            # to True when the socket is bound and the ASGI loop is
            # running; it flips back to False on graceful shutdown.  We
            # use it after the workers spin up to confirm the bind
            # actually succeeded.
            public_state = {"started": False, "exited": False, "exc": None}
            admin_state = {"started": False, "exited": False, "exc": None}

            public_thread = threading.Thread(
                target=self._run_worker,
                args=("public", public_server, public_state),
                name="HostedApiServer.public",
                daemon=True,
            )
            admin_thread = threading.Thread(
                target=self._run_worker,
                args=("admin", admin_server, admin_state),
                name="HostedApiServer.admin",
                daemon=True,
            )

            self._public_server = public_server
            self._admin_server = admin_server
            self._public_thread = public_thread
            self._admin_thread = admin_thread
            self._host = host
            self._port = port
            self._admin_host = effective_admin_host
            self._admin_port = effective_admin_port
            self._endpoint = f"https://{host}:{port}"
            self._ssl_stack = ssl_stack
            self._ssl_certfile = certfile
            self._ssl_keyfile = keyfile
            # Context the watchdog needs to rebuild a dead worker.
            self._uvicorn_module = uvicorn
            self._log_level = log_level
            self._state_by_name = {
                "public": public_state,
                "admin": admin_state,
            }

            public_thread.start()
            admin_thread.start()
            self._running = True

            # Wait for both workers to either reach ``started`` or die.
            # ``_wait_for_workers`` returns a list of (name, exception)
            # for any worker that failed to start.  On failure we tear
            # down the running worker(s), reset ``_running``, and raise
            # so the caller learns the truth instead of seeing a fake
            # "hosting enabled" state with a dead server behind it.
            failures = self._wait_for_workers(
                [
                    ("public", public_server, public_state),
                    ("admin", admin_server, admin_state),
                ],
                timeout=5.0,
            )
            if failures:
                self._cleanup_failed_start(failures)
                first_exc = failures[0][1]
                if first_exc is not None:
                    raise first_exc
                raise RuntimeError(
                    f"Hosted API failed to start: {failures[0][0]} worker "
                    f"did not reach the started state in time. Another "
                    f"process may be bound to the port."
                )

            logger.info(
                "Hosted API started. Public (HTTPS): %s. Admin: %s.",
                self._endpoint,
                self.admin_endpoint,
            )

            # Recovery net for accept-loop collapses (Windows uvicorn can
            # exit its serve loop under bursts; observed 2026-08-27 04:22:
            # port 9000 closed while the app lived on, refusing every
            # client request until a manual app restart).
            self._watchdog_stop.clear()
            if (
                self._watchdog_thread is None
                or not self._watchdog_thread.is_alive()
            ):
                self._watchdog_thread = threading.Thread(
                    target=self._host_watchdog,
                    name="HostedApiWatchdog",
                    daemon=True,
                )
                self._watchdog_thread.start()

    def _precheck_port(self, name: str, host: str, port: int) -> bool:
        """Try to bind ``host:port`` once.  Returns True on success, False on conflict.

        The probe socket is closed before this returns; the actual
        server socket belongs to uvicorn.  ``SO_REUSEADDR`` is not set
        on the probe so a port held by a TIME_WAIT socket (rare on
        Windows) does not falsely appear available -- it should still
        be bindable by uvicorn a moment later when SO_REUSEADDR is in
        effect.
        """
        import socket

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind((host, port))
            return True
        except OSError as exc:
            logger.warning(
                "Pre-flight bind failed for %s surface on %s:%d: %s",
                name, host, port, exc,
            )
            return False

    def _wait_for_workers(
        self,
        workers: list[tuple[str, Any, dict]],
        timeout: float = 5.0,
    ) -> list[tuple[str, Optional[Exception]]]:
        """Poll each worker's ``started``/``exited`` state until both are settled.

        Returns a list of (name, exception) for any worker that
        ``exited`` before reaching ``started``, or whose ``started``
        flag did not flip within ``timeout`` seconds.
        """
        deadline = time.time() + timeout
        failures: list[tuple[str, Optional[Exception]]] = []
        pending = {name: (srv, state) for name, srv, state in workers}
        while pending and time.time() < deadline:
            for name in list(pending):
                srv, state = pending[name]
                if state["exited"]:
                    pending.pop(name)
                    failures.append((name, state["exc"]))
                elif getattr(srv, "started", False):
                    state["started"] = True
                    pending.pop(name)
            if pending:
                time.sleep(0.05)
        for name, (srv, state) in pending.items():
            failures.append(
                (name, RuntimeError(
                    f"{name} worker did not reach started state in "
                    f"{timeout:.1f}s (port likely in use)"
                ))
            )
        return failures

    def _cleanup_failed_start(
        self, failures: list[tuple[str, Optional[Exception]]]
    ) -> None:
        """Tear down the running worker(s) when at least one failed to start.

        Signals the surviving workers to exit, joins them, and resets
        ``_running`` plus all the cached server/thread/endpoint state so
        the next call to ``start()`` does not see a phantom running
        server and short-circuit.
        """
        from src import api_server as api_module

        api_module._asr_jobs.pause()
        self._running = False
        for srv in (self._public_server, self._admin_server):
            if srv is None:
                continue
            try:
                srv.should_exit = True
            except Exception:
                logger.exception("Failed to signal uvicorn shutdown")
        for thread in (self._public_thread, self._admin_thread):
            if thread is None:
                continue
            thread.join(timeout=5.0)
        try:
            from src import api_server as api_module
            api_module.set_external_service(None, allow_standalone=False)
            api_module.set_activity_listener(None)
            env_token = os.environ.get("API_KEY")
            api_module.set_api_key(env_token if env_token else None)
        except Exception:
            logger.exception("Failed to detach hosted API server hooks")
        with self._lock:
            # Keep live worker refs: a failed start must not permit another
            # server generation to overlap workers still unwinding.
            if self._public_thread is None or not self._public_thread.is_alive():
                self._public_server = None
                self._public_thread = None
            if self._admin_thread is None or not self._admin_thread.is_alive():
                self._admin_server = None
                self._admin_thread = None
            self._running = False
            self._endpoint = ""
        self._close_ssl_material()
        for name, exc in failures:
            logger.error(
                "Hosted API %s worker failed to start: %s",
                name, exc,
            )

    def _run_worker(self, name: str, srv: Any, state: dict) -> None:
        """Serve one uvicorn surface; record exit state for the watchdog."""
        try:
            srv.run()
        except Exception as exc:
            state["exc"] = exc
            logger.exception("Hosted API %s server crashed", name)
        finally:
            state["exited"] = True
            logger.info(
                "Hosted API %s worker thread exited", name
            )

    def _host_watchdog(self) -> None:
        """Auto-restart dead uvicorn workers while hosting stays enabled.

        A dead worker used to mean a permanently closed port: the tray
        kept showing hosting-enabled, clients got connection-refused,
        and only a manual app restart fixed it. Budget-capped so a
        permanently broken port cannot become a hot restart loop.
        """
        logger.info("Hosted API watchdog active")
        while True:
            if self._watchdog_stop.wait(timeout=self._watchdog_interval):
                break
            with self._lock:
                if not self._running:
                    break
                dead = [
                    name
                    for name, thread in (
                        ("public", self._public_thread),
                        ("admin", self._admin_thread),
                    )
                    if thread is None or not thread.is_alive()
                ]
            for name in dead:
                try:
                    self._restart_worker(name)
                except Exception:
                    logger.exception(
                        "Watchdog restart of %s worker failed", name
                    )

    def _restart_worker(self, name: str) -> None:
        """Rebuild and start one uvicorn surface in place."""
        # Budget check FIRST (hermetic even if imports are unavailable).
        cutoff = time.time() - 3600.0
        self._worker_restart_times = [
            t for t in self._worker_restart_times if t > cutoff
        ]
        if (
            len(self._worker_restart_times)
            >= self.MAX_WORKER_RESTARTS_PER_HOUR
        ):
            logger.error(
                "Hosted API %s worker died again but the auto-restart "
                "budget is exhausted (%d restarts in the last hour); "
                "NOT restarting. Toggle hosting off/on or restart the app.",
                name,
                len(self._worker_restart_times),
            )
            return False

        from src import api_server as api_module  # lazy import

        um = self._uvicorn_module
        if um is None:
            return False
        app = (
            api_module.public_app
            if name == "public"
            else api_module.admin_app
        )
        host = self._host if name == "public" else self._admin_host
        port = self._port if name == "public" else self._admin_port
        ssl_kwargs: dict = {}
        if name == "public":
            certfile = self._ssl_certfile
            keyfile = self._ssl_keyfile
            if not certfile or not keyfile:
                logger.error(
                    "Cannot restart public worker: TLS material is no longer "
                    "available; refusing to restart over plain HTTP."
                )
                return False
            if not os.path.isfile(certfile) or not os.path.isfile(keyfile):
                logger.error(
                    "Cannot restart public worker: materialized TLS files are "
                    "missing; refusing to restart over plain HTTP."
                )
                return False
            ssl_kwargs = {
                "ssl_certfile": certfile,
                "ssl_keyfile": keyfile,
            }
        server_cls = _uvicorn_server_cls(um)
        try:
            config = _build_uvicorn_config(
                um,
                app=app,
                host=host,
                port=port,
                log_level=self._log_level,
                **ssl_kwargs,
            )
        except Exception:
            logger.exception(
                "Failed to rebuild uvicorn config for %s worker", name
            )
            return False
        srv = server_cls(config)
        state: dict = {"started": False, "exited": False, "exc": None}
        thread = threading.Thread(
            target=self._run_worker,
            args=(name, srv, state),
            name=f"HostedApiServer.{name}",
            daemon=True,
        )
        with self._lock:
            if not self._running:
                return False  # stopped while we were building
            if name == "public":
                self._public_server = srv
                self._public_thread = thread
            else:
                self._admin_server = srv
                self._admin_thread = thread
            self._state_by_name[name] = state
            thread.start()  # stop must never try to join a not-yet-started worker
        failures = self._wait_for_workers([(name, srv, state)], timeout=5.0)
        self._worker_restart_times.append(time.time())
        if failures:
            first_exc = failures[0][1]
            logger.error(
                "Hosted API %s worker auto-restart FAILED: %s",
                name,
                first_exc or "did not reach started state",
            )
            try:
                srv.should_exit = True
            except Exception:
                pass
            return False
        logger.warning(
            "Hosted API %s worker died and was auto-restarted "
            "(%d restarts in the last hour)",
            name,
            len(self._worker_restart_times),
        )
        return True

    def stop(self, timeout: float = 5.0) -> None:
        """Pause admission; drain HTTP workers within one total time budget.

        Accepted jobs retain their service even after HTTP detach. Hosting OFF
        does not unload it. Live worker references survive a bounded join.
        """
        # Kill the watchdog FIRST so it never races teardown.
        self._watchdog_stop.set()
        deadline = time.monotonic() + max(0.0, timeout)
        idle = False
        with self._lock:
            if not self._running and self._public_thread is None and self._admin_thread is None:
                idle = True
            else:
                self._running = False  # prevent watchdog rebuilds BEFORE joining
                self._endpoint = ""
                public_server = self._public_server
                admin_server = self._admin_server
                public_thread = self._public_thread
                admin_thread = self._admin_thread
                logger.info("Stopping hosted API servers")
        if idle:
            self._close_ssl_material()
            return

        try:
            from src import api_server as api_module
            api_module._asr_jobs.pause()
        except Exception:
            logger.exception("Failed to pause ASR admission")

        for srv in (public_server, admin_server):
            if srv is None:
                continue
            try:
                srv.should_exit = True
            except Exception:
                logger.exception("Failed to signal uvicorn shutdown")

        for thread in (public_thread, admin_thread, self._watchdog_thread):
            if thread is None:
                continue
            if thread is threading.current_thread():
                continue
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                logger.warning(
                    "Hosted API server worker thread did not exit within %.1fs",
                    timeout,
                )

        try:
            from src import api_server as api_module  # lazy import
            api_module.set_external_service(None, allow_standalone=False)
            api_module.set_activity_listener(None)
            env_token = os.environ.get("API_KEY")
            api_module.set_api_key(env_token if env_token else None)
        except Exception:
            logger.exception("Failed to detach hosted API server hooks")

        self._close_ssl_material()
        with self._lock:
            self._public_thread = public_thread if public_thread and public_thread.is_alive() else None
            self._admin_thread = admin_thread if admin_thread and admin_thread.is_alive() else None
            self._public_server = public_server if self._public_thread else None
            self._admin_server = admin_server if self._admin_thread else None
            self._running = False
            self._endpoint = ""
            self._worker_restart_times = []
        with self._in_flight_lock:
            self._in_flight = 0
        logger.info("Hosted API stopped admitting work; HTTP workers draining=%s", bool(self._public_thread or self._admin_thread))
