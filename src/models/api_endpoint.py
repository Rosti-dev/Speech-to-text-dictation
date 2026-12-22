"""Remote API endpoint adapter.

This adapter lets a low-power client machine use a SpeechRecognitionSystem
host running the FastAPI API instead of loading an ASR model locally.
"""

import io
import json
import logging
import queue
import ssl
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Optional

import numpy as np

from src.host_pin import (
    CHANGED_PIN_MESSAGE,
    MISSING_PIN_MESSAGE,
    HostPinError,
    build_pinned_ssl_context,
    normalize_https_base_url,
)
from src.models.base import BaseModelAdapter, register_model

logger = logging.getLogger(__name__)


OUTPUT_DESTINATION_HEADER = "X-SpeechRecognitionSystem-Output-Destination"
REQUEST_ID_HEADER = "X-SpeechRecognitionSystem-Request-Id"
TEXT_FILTERS_HEADER = "X-SpeechRecognitionSystem-Text-Filters"
PREVIEW_HEADER = "X-SpeechRecognitionSystem-Preview"

# Health probes are cheap liveness pings and must fail fast: when the
# host is down we want the client to reach the "connecting..." state
# within a few seconds, not after the full transcription timeout (120s,
# which is sized for /asr audio uploads + model inference). A short
# probe timeout keeps the client's retry cadence snappy (~5s per
# attempt instead of up to 120s), which is what makes the tray show
# "Connecting to host..." instead of a misleading amber "loading".
PROBE_TIMEOUT_SECONDS = 5.0


class RemoteAsrError(RuntimeError):
    def __init__(self, message: str, status_code: int, retry_after: float = 0.0):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


class APIEndpointError(RuntimeError):
    """Pinned HTTPS endpoint configuration/transport error (fail closed)."""


def _normalize_base_url(url: str, port: int) -> str:
    """Normalize an endpoint base URL: HTTPS default, reject non-HTTPS."""
    return normalize_https_base_url(url, port)


def parse_endpoint_urls(
    text: str, port: int, *, exclude: str = ""
) -> list[str]:
    """Parse a user-entered list of alternate host routes.

    Accepts commas, semicolons, whitespace and newlines. Each token may
    be a bare hostname/IP or a full ``https://`` URL; a token without an
    explicit port gets ``port``. Explicit non-HTTPS schemes are rejected
    (``ValueError``) so cleartext routes can never be persisted. The
    primary address (``exclude``) is removed so the adapter never retries
    it as a fallback.
    """
    normalized_exclude = (
        _normalize_base_url(exclude, port)
        if str(exclude or "").strip()
        else ""
    )

    urls: list[str] = []
    cleaned = str(text or "").replace(",", " ").replace(";", " ")
    for token in cleaned.split():
        candidate = _normalize_base_url(token, port)
        if not candidate or candidate == normalized_exclude:
            continue
        if candidate not in urls:
            urls.append(candidate)
    return urls


@register_model("api_endpoint")
class APIEndpointAdapter(BaseModelAdapter):
    """Adapter that sends audio to a remote SpeechRecognitionSystem API."""

    def __init__(self, pinned_cert_pem: Optional[str] = None) -> None:
        self._base_url = "https://127.0.0.1:9000"
        self._preview_supported = False
        self._token = ""
        self._pinned_cert_pem: Optional[str] = (
            str(pinned_cert_pem).strip() if pinned_cert_pem else None
        )
        self._timeout = 120.0
        self._sample_rate = 16000
        self._output_destination = "client"
        self._loaded = False
        # Distinguish ``host reachable but its model is still loading``
        # from ``host not reachable at all``. The /health endpoint
        # returns ``{"model_loaded": true/false, ...}``; if the host
        # responds but says it is still loading, this adapter stays
        # ``_loaded=False`` (so transcribe refuses to send audio)
        # while exposing ``is_host_model_loading=True`` so the client
        # app can show the waiting state instead of an error.
        self._host_model_loaded = False
        self._host_model_loading = False
        # Host-owned permission for remote typing (output=host). Fail
        # closed: a host that does not advertise the flag is treated as
        # "not allowed".
        self._remote_output_allowed = False
        # Alternate base URLs for the same host (LAN IP, Tailscale IP,
        # WireGuard IP, ...), tried in order after the primary. The
        # first candidate whose /health reports a ready model wins and
        # becomes ``_base_url``.
        self._fallback_urls: list[str] = []
        # Base URLs learned from a host's /health ``addresses`` field.
        self._advertised_urls: list[str] = []

    def _pinned_ssl_context(self) -> ssl.SSLContext:
        cert_pem = self._pinned_cert_pem
        if not isinstance(cert_pem, str) or not cert_pem.strip():
            raise APIEndpointError(MISSING_PIN_MESSAGE)
        try:
            return build_pinned_ssl_context(cert_pem)
        except HostPinError as exc:
            raise APIEndpointError(str(exc)) from exc

    def load(
        self,
        device: str = "auto",
        pinned_cert_pem: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        raw_cert = (
            pinned_cert_pem
            if pinned_cert_pem is not None
            else kwargs.get("pinned_cert_pem")
        )
        if raw_cert is None:
            raw_cert = kwargs.get("cert_pem")
        self._pinned_cert_pem = (
            str(raw_cert).strip() if raw_cert is not None else ""
        )
        if not self._pinned_cert_pem:
            raise APIEndpointError(MISSING_PIN_MESSAGE)
        # Fail closed on an invalid pin before probing anything.
        try:
            build_pinned_ssl_context(self._pinned_cert_pem)
        except HostPinError as exc:
            raise APIEndpointError(str(exc)) from exc

        url = str(kwargs.get("url") or "https://127.0.0.1")
        port = int(kwargs.get("port") or 9000)
        try:
            self._base_url = _normalize_base_url(url, port)
        except HostPinError as exc:
            raise APIEndpointError(str(exc)) from exc
        self._token = str(kwargs.get("token") or "").strip()
        self._timeout = float(kwargs.get("timeout_seconds") or 120.0)
        self._output_destination = str(
            kwargs.get("output_destination") or kwargs.get("remote_output_destination") or "client"
        ).strip().lower() or "client"
        # Alternate routes to the same host (Tailscale / WireGuard / LAN
        # IPs). Tried in order after the primary so one dead network no
        # longer strands the client; the winner becomes ``_base_url``.
        raw_fallbacks = kwargs.get("fallback_urls") or []
        if isinstance(raw_fallbacks, str):
            raw_fallbacks = [u for u in raw_fallbacks.split(",")]
        self._fallback_urls = []
        for fallback in raw_fallbacks:
            try:
                normalized = _normalize_base_url(str(fallback or ""), port)
            except HostPinError as exc:
                raise APIEndpointError(str(exc)) from exc
            if normalized and normalized != self._base_url \
                    and normalized not in self._fallback_urls:
                self._fallback_urls.append(normalized)

        # Reset the host-status probes; previously-true values must
        # not leak across load() calls (e.g. model switch).
        self._host_model_loaded = False
        self._host_model_loading = False
        self._advertised_urls = []
        self._remote_output_allowed = False

        # Retry health check with exponential backoff so a host that
        # comes online shortly after the client survives without error.
        # The probe distinguishes three states:
        #   - host up + model ready    -> adapter ready
        #   - host up + model loading  -> adapter refuses, set loading flag
        #   - host down                -> adapter refuses, raise RuntimeError
        last_exc: Optional[Exception] = None
        loading_candidate: Optional[str] = None
        # A dead/DNS-blackholed candidate must not hold the whole load
        # thread (and therefore the retry that would recover) forever.
        scan_deadline = time.monotonic() + 90.0
        for base_url in [self._base_url, *self._fallback_urls]:
            if time.monotonic() >= scan_deadline:
                logger.info(
                    "API endpoint scan budget exhausted after %.0fs; "
                    "will retry",
                    90.0,
                )
                break
            self._base_url = base_url
            logger.info("Probing API endpoint: %s", base_url)
            for attempt in range(3):
                if time.monotonic() >= scan_deadline:
                    break
                try:
                    payload = self._probe_health(PROBE_TIMEOUT_SECONDS)
                    self._learn_advertised_addresses(payload, port)
                    if isinstance(payload, dict):
                        self._remote_output_allowed = bool(
                            payload.get("remote_output_allowed")
                        )
                    if not isinstance(payload, dict):
                        raise RuntimeError("invalid /health response")
                    host_model_loaded = bool(payload.get("model_loaded")) and bool(
                        payload.get("model_ready", True)
                    )
                    if host_model_loaded:
                        self._preview_supported = payload.get("preview_supported") is True
                        self._host_model_loaded = True
                        self._host_model_loading = False
                        self._loaded = True
                        logger.info(
                            "API endpoint model ready at %s (host model loaded)",
                            self._base_url,
                        )
                        return
                    # Host is reachable but its model is still loading.
                    # Stay ``_loaded=False`` so transcribe refuses to send
                    # audio (the host would return HTTP 500 from /asr if we
                    # did). Remember it and keep scanning the remaining
                    # candidates: a *ready* host elsewhere beats a
                    # merely-reachable one.
                    if loading_candidate is None:
                        loading_candidate = base_url
                    # INFO (not WARNING): the user explicitly does not want
                    # this transient state surfaced as a warning or error;
                    # the client tray already shows an amber loading color
                    # for it. Logging it as WARNING also triggered the
                    # ``_ErrorHighlightHandler`` that flipped the tray red,
                    # which contradicted the amber loading state.
                    logger.info(
                        "Host %s reachable but its model is still loading; "
                        "main.py will retry every 15s",
                        self._base_url,
                    )
                    break
                except APIEndpointError:
                    # Missing/invalid pin or changed host identity: fail
                    # closed immediately, never retry or fall back.
                    raise
                except Exception as exc:
                    last_exc = exc
                    if attempt < 2:
                        delay = (2 ** attempt) * 2  # 2s, 4s
                        logger.info(
                            "Waiting %ds to retry %s (attempt %d/3)...",
                            delay, self._base_url, attempt + 1,
                        )
                        time.sleep(delay)

        if loading_candidate is not None:
            # Every reachable host is still warming up its model. Surface
            # the amber waiting state (not an error) and let main.py's
            # 15s retry cycle drive recovery.
            self._base_url = loading_candidate
            self._host_model_loading = True
            self._loaded = False
            raise RuntimeError(
                f"Host {loading_candidate} reachable but its model "
                f"is still loading; will retry"
            )

        # All retries failed on every candidate.  Mark loaded=False so
        # transcribe() rejects early.  The caller (main.py) drives
        # reconnection via _retry_api_endpoint_async() — keeping the
        # recovery loop out of the adapter avoids threading-leak risks
        # and lets the tray show a clean "Connecting to host..." state
        # in the meantime.
        # INFO (not WARNING): the client tray already shows the amber
        # ``loading`` state or the slow ``client_connecting`` pulse for
        # this case; logging it as WARNING would flip the tray red via
        # the _ErrorHighlightHandler, contradicting the calm state.
        logger.info(
            "API endpoint %s not reachable after 3 attempts; "
            "main.py will retry every 15s",
            self._base_url,
        )
        self._loaded = False
        if last_exc is not None:
            raise RuntimeError(
                f"API endpoint is not reachable: {self._base_url}"
            ) from last_exc

    def _learn_advertised_addresses(
        self, payload: Any, port: int
    ) -> None:
        """Collect the host's self-reported interface addresses.

        ``/health`` may carry ``addresses: [ip, ...]`` (LAN, Tailscale,
        WireGuard). Stored as full base URLs on ``advertised_base_urls``
        so the app can persist them as future failover candidates.
        Never raises; a missing/odd field just yields nothing.
        """
        try:
            if not isinstance(payload, dict):
                return
            learned: list[str] = []
            for ip in payload.get("addresses") or []:
                if not isinstance(ip, str) or not ip.strip():
                    continue
                try:
                    url = _normalize_base_url(ip.strip(), port)
                except HostPinError:
                    # Never learn a non-HTTPS route from /health.
                    continue
                if url != self._base_url and url not in learned:
                    learned.append(url)
            self._advertised_urls = learned
        except Exception:
            logger.debug("Failed to learn advertised addresses", exc_info=True)

    @property
    def advertised_base_urls(self) -> list[str]:
        """Base URLs learned from the host's latest /health response."""
        return list(self._advertised_urls)

    @property
    def remote_output_allowed(self) -> bool:
        """True only if the host explicitly allows remote typing."""
        return bool(self._remote_output_allowed)

    @property
    def is_host_model_loading(self) -> bool:
        """True if the host responded to /health with ``model_loaded=false``.

        Distinct from ``is_loaded`` (which is only True when the host
        is reachable AND its model is ready) and from the absence of a
        connection (which is ``_loaded=False`` AND
        ``is_host_model_loading=False``). The client tray uses this
        flag to pick between an amber waiting colour (host loading)
        and the light-blue pulsing "connecting..." colour (host down).
        """
        return self._host_model_loading

    def update_output_destination(self, output_destination: str) -> None:
        self._output_destination = str(output_destination).strip().lower() or "client"

    def _asr_timeout(self, audio: np.ndarray) -> float:
        """Socket timeout for one /asr call, bounded by audio duration.

        The full ``_timeout`` (120s) is sized for long batch uploads.
        Streaming chunks are <= ~20s; waiting the full 120s on a
        black-holed connection (host IP changed, silent firewall drop)
        stalls the streaming worker and the finalizer queued behind it
        for two minutes per attempt -- observed in the field as
        "finalization already in progress; skipping duplicate" on every
        stop with all session output lost.

        A long upload (a dropped recording of hours) needs more: the host
        transcribes it in 30-minute windows and answers only when the
        job is done, so the timeout has to outlast the host's own wait
        budget -- otherwise the client gives up while the host is still
        working and the finished transcript is lost.  Short audio keeps
        the previous, short budget exactly.
        """
        from src import asr_budget

        duration = len(audio) / float(self._sample_rate)
        return asr_budget.client_timeout_seconds(duration, self._timeout)

    def check_host_alive(self) -> bool:
        """Cheap liveness probe for an already-loaded adapter.

        The client used to keep ``_loaded=True`` forever after a
        successful load, so a host that went away (reboot, WLAN/IP
        change) left the tray showing connected while every /asr POST
        black-holed until the socket timeout. The app polls this every
        ~30s while idle: a failed probe flips ``_loaded`` off so the
        next recording takes the connecting/retry path instead of
        hanging, and the tray shows the disconnected state.
        """
        try:
            payload = self._probe_health(PROBE_TIMEOUT_SECONDS)
        except Exception:
            self._loaded = False
            self._host_model_loaded = False
            self._host_model_loading = False
            return False
        self._learn_advertised_addresses(payload, self._current_port())
        if isinstance(payload, dict):
            self._remote_output_allowed = bool(
                payload.get("remote_output_allowed")
            )
        else:
            self._remote_output_allowed = False
        if isinstance(payload, dict) and payload.get("model_loaded") and payload.get("model_ready", True):
            self._host_model_loaded = True
            self._host_model_loading = False
            return True
        # Host reachable but its model is (no longer) ready.
        self._loaded = False
        self._host_model_loaded = False
        self._host_model_loading = isinstance(payload, dict)
        return False

    def _current_port(self) -> int:
        """Port of the currently probed base URL (for learned URLs)."""
        try:
            after_scheme = self._base_url.split("://", 1)[1]
            host_part = after_scheme.split("/", 1)[0]
            if ":" in host_part:
                return int(host_part.rsplit(":", 1)[1])
        except (ValueError, IndexError):
            pass
        return 9000

    def warmup(self) -> None:
        """Readiness is owned by the host; never POST synthetic audio."""

    def transcribe(
        self, audio: np.ndarray, request_id: Optional[str] = None,
        *, text_filters: bool = False,
        preview: bool = False,
    ) -> str:
        if not self._loaded:
            if self._host_model_loading:
                raise RuntimeError(
                    f"Host {self._base_url} is reachable but its model "
                    f"is still loading. Please wait and try again."
                )
            raise RuntimeError(
                f"API endpoint not reachable: {self._base_url}. "
                "Main loop will retry."
            )
        if len(audio) == 0:
            return ""
        if float(np.max(np.abs(audio))) < 1e-7:
            return ""

        import soundfile as sf

        wav_buffer = io.BytesIO()
        sf.write(wav_buffer, audio.astype(np.float32), self._sample_rate, format="WAV")
        wav_bytes = wav_buffer.getvalue()
        boundary = f"----SpeechRecognitionSystem{uuid.uuid4().hex}"
        body = self._multipart_body(boundary, wav_bytes)
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        headers[REQUEST_ID_HEADER] = request_id or uuid.uuid4().hex
        if text_filters:
            # Must happen on the server BEFORE host-side paste, not merely
            # on the returned text after it has already been delivered there.
            headers[TEXT_FILTERS_HEADER] = "on"
        if preview:
            headers[PREVIEW_HEADER] = "on"
        if not preview and self._output_destination == "host":
            headers[OUTPUT_DESTINATION_HEADER] = "host"
        raw = self._request("POST", "/asr", data=body, headers=headers,
                            timeout=10.0 if preview else self._asr_timeout(audio))

        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            return raw.decode("utf-8", errors="replace").strip()

        if isinstance(payload, dict) and "text" in payload:
            return str(payload.get("text") or "").strip()
        return str(payload).strip()

    def unload(self) -> None:
        self._loaded = False
        self._host_model_loaded = False
        self._host_model_loading = False
        self._remote_output_allowed = False

    @property
    def name(self) -> str:
        return self._base_url

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def supports_preview(self) -> bool:
        return self._preview_supported

    @property
    def device(self) -> str:
        return "api"

    def _request(
        self,
        method: str,
        path: str,
        data: Optional[bytes] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> bytes:
        context = self._pinned_ssl_context()
        req_headers = dict(headers or {})
        if self._token:
            req_headers["Authorization"] = f"Bearer {self._token}"
        request = urllib.request.Request(
            f"{self._base_url}{path}",
            data=data,
            headers=req_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(
                request,
                timeout=timeout if timeout is not None else self._timeout,
                context=context,
            ) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            try:
                retry_after = min(30.0, max(0.0, float(exc.headers.get("Retry-After", "0"))))
            except (TypeError, ValueError, AttributeError):
                retry_after = 0.0
            raise RemoteAsrError(
                f"API endpoint returned HTTP {exc.code}: {detail}",
                status_code=exc.code, retry_after=retry_after,
            ) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, ssl.SSLError) or "certificate" in str(reason).lower():
                raise APIEndpointError(CHANGED_PIN_MESSAGE) from exc
            raise RuntimeError(f"API endpoint request failed: {exc}") from exc
        except ssl.SSLError as exc:
            raise APIEndpointError(CHANGED_PIN_MESSAGE) from exc

    def _probe_health(self, timeout: float = PROBE_TIMEOUT_SECONDS) -> Any:
        """GET /health with a hard wall-clock deadline.

        ``urllib``'s timeout covers connect/read but not DNS resolution.
        A stale MagicDNS/LAN name can block the whole model-load thread
        indefinitely, leaving the client stuck on "waiting host". Run the
        probe in a daemon thread and abandon it after ``timeout + 1``s.
        """
        results: "queue.Queue[tuple[bool, Any]]" = queue.Queue(maxsize=1)

        def _work() -> None:
            try:
                results.put(
                    (
                        True,
                        self._request_json(
                            "GET", "/health", timeout=timeout
                        ),
                    )
                )
            except BaseException as exc:  # noqa: BLE001 - forwarded to caller
                try:
                    results.put((False, exc))
                except Exception:
                    pass

        threading.Thread(
            target=_work,
            name="api-endpoint-health-probe",
            daemon=True,
        ).start()
        try:
            ok, value = results.get(timeout=timeout + 1.0)
        except queue.Empty:
            raise TimeoutError(
                f"/health probe to {self._base_url} timed out after "
                f"{timeout + 1.0:.1f}s"
            ) from None
        if not ok:
            raise value
        return value

    def _request_json(
        self,
        method: str,
        path: str,
        data: Optional[bytes] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        """Wrapper around ``_request`` that JSON-decodes the response.

        Raises ``RuntimeError`` if the response is not valid JSON so
        callers can distinguish "host unreachable" from "host returned
        a non-JSON body" (e.g. an HTML proxy error page).
        """
        raw = self._request(method, path, data=data, headers=headers, timeout=timeout)
        try:
            return json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError(
                f"API endpoint returned non-JSON response "
                f"({len(raw)} bytes): {raw[:200]!r}"
            ) from exc

    @staticmethod
    def _multipart_body(boundary: str, wav_bytes: bytes) -> bytes:
        head = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
        return head + wav_bytes + tail
