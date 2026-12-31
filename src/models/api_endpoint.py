"""Remote API endpoint adapter.

This adapter lets a low-power client machine use a SpeechRecognitionSystem
host running the FastAPI API instead of loading an ASR model locally.
"""

import ipaddress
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
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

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


_TAILSCALE_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_PRIVATE_172_NETWORK = ipaddress.ip_network("172.16.0.0/12")


def _canonical_host(host: str) -> str:
    """Normalize a hostname for validation: lowercase, no dots/brackets."""
    try:
        value = str(host or "").strip().lower().rstrip(". ").strip()
        if value.startswith("[") and value.endswith("]"):
            value = value[1:-1].strip()
        return value
    except Exception:
        return ""


def _is_numeric_like_label(label: str) -> bool:
    if not label:
        return False
    if label.isdigit():
        return True
    lowered = label.lower()
    if lowered.startswith("0x") and len(lowered) > 2:
        try:
            int(lowered, 16)
            return all(ch in "0123456789abcdef" for ch in lowered[2:])
        except ValueError:
            return False
    # Octal-looking labels (leading zero + digits) are already caught by
    # isdigit(); keep explicit check for clarity.
    if lowered.startswith("0") and all(ch in "01234567" for ch in lowered):
        return True
    return False


def _is_disallowed_ip(ip: Any) -> bool:
    try:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return _is_disallowed_ip(ip.ipv4_mapped)
        if (
            ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return True
        if isinstance(ip, ipaddress.IPv4Address) and ip in _PRIVATE_172_NETWORK:
            return True
        return False
    except Exception:
        return True


def is_valid_fallback_url(url: str) -> bool:
    """True when ``url`` is a safe failover target (never loopback/link-local).

    Accepts a full URL or a bare host/IP; non-HTTPS URLs are rejected. Never
    raises: a malformed value simply returns False.
    """
    try:
        raw = str(url or "").strip()
        if not raw:
            return False
        if "://" not in raw:
            raw = "https://" + raw
        parts = urlsplit(raw)
        if parts.scheme.lower() != "https":
            return False
        try:
            explicit_port = parts.port
        except ValueError:
            return False
        if explicit_port is not None and not (1 <= explicit_port <= 65535):
            return False
        host = _canonical_host(parts.hostname or "")
        if not host:
            return False
        if host == "localhost" or host.endswith(".localhost"):
            return False
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None:
            return not _is_disallowed_ip(ip)
        labels = [label for label in host.split(".") if label]
        if labels and all(_is_numeric_like_label(label) for label in labels):
            # Shorthand/integer/hex/octal IPv4 spellings (127.1,
            # 2130706433, 0x7f.1, 0177.0.0.1) must never be treated as
            # ordinary MagicDNS-style hostnames.
            return False
        return True
    except Exception:
        return False


def _is_tailscale_ip(ip: str) -> bool:
    """True for Tailscale CGNAT IPv4 addresses (100.64.0.0/10)."""
    try:
        addr = ipaddress.ip_address(str(ip or "").strip())
        return isinstance(addr, ipaddress.IPv4Address) and addr in _TAILSCALE_NETWORK
    except Exception:
        return False


def _url_host(url: str) -> str:
    try:
        parts = urlsplit(str(url or "").strip())
        return _canonical_host(parts.hostname or "")
    except Exception:
        return ""


def sanitize_fallback_urls(
    values: Iterable[str], port: int, primary_url: str
) -> list[str]:
    """Normalize, validate, deduplicate and filter alternate endpoint routes.

    Never raises: bad tokens (non-HTTPS, loopback/link-local/localhost or
    shorthand IPs) are silently skipped, as is the primary URL itself.
    """
    result: list[str] = []
    try:
        normalized_primary = ""
        if str(primary_url or "").strip():
            try:
                normalized_primary = _normalize_base_url(primary_url, port)
            except Exception:
                normalized_primary = ""
        if isinstance(values, str):
            iterable: Iterable[Any] = [values]
        else:
            iterable = values or []
        for raw in iterable:
            try:
                token = str(raw or "").strip()
                if not token:
                    continue
                normalized = _normalize_base_url(token, port)
                if not normalized or not is_valid_fallback_url(normalized):
                    continue
                if normalized_primary and normalized == normalized_primary:
                    continue
                if normalized not in result:
                    result.append(normalized)
            except Exception:
                continue
    except Exception:
        return []
    return result


def parse_endpoint_urls(
    text: str, port: int, *, exclude: str = ""
) -> list[str]:
    """Parse a user-entered list of alternate host routes.

    Accepts commas, semicolons, whitespace and newlines. Each token may
    be a bare hostname/IP or a full ``https://`` URL; a token without an
    explicit port gets ``port``. Explicit non-HTTPS schemes are rejected
    (``ValueError``) so cleartext routes can never be persisted, and so
    are fallback targets the adapter would refuse to probe (loopback,
    link-local, ``localhost``, shorthand/hex IPv4, multicast/reserved,
    ``172.16.0.0/12``, invalid ports). The primary address (``exclude``)
    is removed so the adapter never retries it as a fallback.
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
        if not is_valid_fallback_url(candidate):
            raise ValueError(f"Alternate URL/IP is not allowed: {token}")
        if candidate not in urls:
            urls.append(candidate)
    return urls


@register_model("api_endpoint")
class APIEndpointAdapter(BaseModelAdapter):
    """Adapter that sends audio to a remote SpeechRecognitionSystem API."""

    def __init__(self, pinned_cert_pem: Optional[str] = None) -> None:
        self._base_url = "https://127.0.0.1:9000"
        # Configured primary route set by load(); None means "use the
        # current _base_url" for adapters configured directly (remote_text).
        self._primary_url: Optional[str] = None
        # Protects route publication (base url + flags) and snapshots.
        self._route_lock = threading.RLock()
        self._route_epoch = 0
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
        # True only when the latest successful /health payload explicitly
        # carried an ``addresses`` list (even if empty).  Failed probes and
        # payloads without the key leave this False so callers keep stored
        # learned routes instead of clearing them on missing data.
        self._advertised_addresses_present = False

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
        pin_error = str(kwargs.get("pin_error") or "").strip()
        if pin_error:
            # Shared resolver (src.host_pin.resolve_host_pin_state) reports
            # the exact reason (legacy token-only, incomplete, corrupt,
            # mismatch, unreadable) instead of a generic missing-pin text.
            raise APIEndpointError(pin_error)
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
            normalized_primary = _normalize_base_url(url, port)
        except HostPinError as exc:
            raise APIEndpointError(str(exc)) from exc
        with self._route_lock:
            self._base_url = normalized_primary
            self._primary_url = normalized_primary
            self._route_epoch += 1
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
        self._fallback_urls = sanitize_fallback_urls(
            raw_fallbacks, port, self._base_url
        )
        excluded_primary = self._base_url
        for fallback in raw_fallbacks:
            token = str(fallback or "").strip()
            candidate = ""
            if token:
                try:
                    candidate = _normalize_base_url(token, port)
                except Exception:
                    candidate = ""
            if (
                not candidate
                or not is_valid_fallback_url(candidate)
                or candidate == excluded_primary
            ):
                logger.warning("Ignoring invalid fallback route: %r", fallback)

        # Reset the host-status probes; previously-true values must
        # not leak across load() calls (e.g. model switch).
        with self._route_lock:
            self._host_model_loaded = False
            self._host_model_loading = False
            self._advertised_urls = []
            self._advertised_addresses_present = False
            self._remote_output_allowed = False

        # Deterministic failover scan: try the entered primary first,
        # then user alternates, then learned (Tailscale-only) routes.
        # Each candidate is probed once per round with no sleeps so a
        # dead route can never stall the scan; the host stay-alive retry
        # sleeps only apply to re-probing the primary when nothing else
        # is reachable. The probe distinguishes three states:
        #   - host up + model ready    -> adapter ready
        #   - host up + model loading  -> adapter refuses, set loading flag
        #   - host down                -> adapter refuses, raise RuntimeError
        primary_url = self._base_url
        candidates = [primary_url, *self._fallback_urls]
        last_exc: Optional[Exception] = None
        loading_candidates: list[str] = []

        def _probe(candidate: str) -> bool:
            """Probe one candidate. True = ready, False = still loading.

            The candidate is addressed explicitly (``base_url=``); shared
            route state (``_base_url``/flags) is only published once a
            winner is chosen, so a probe can never redirect an in-flight
            transcribe request.
            """
            with self._route_lock:
                self._advertised_addresses_present = False
            logger.info("Probing API endpoint: %s", candidate)
            payload = self._probe_health(
                PROBE_TIMEOUT_SECONDS, base_url=candidate
            )
            self._learn_advertised_addresses(payload, port)
            if not isinstance(payload, dict):
                raise RuntimeError("invalid /health response")
            host_model_loaded = bool(payload.get("model_loaded")) and bool(
                payload.get("model_ready", True)
            )
            if host_model_loaded:
                with self._route_lock:
                    self._base_url = candidate
                    self._route_epoch += 1
                    self._preview_supported = (
                        payload.get("preview_supported") is True
                    )
                    self._host_model_loaded = True
                    self._host_model_loading = False
                    self._loaded = True
                    self._remote_output_allowed = bool(
                        payload.get("remote_output_allowed")
                    )
                logger.info(
                    "API endpoint model ready at %s (host model loaded)",
                    candidate,
                )
                return True
            # Host is reachable but its model is still loading.
            # Stay ``_loaded=False`` so transcribe refuses to send
            # audio (the host would return HTTP 500 from /asr if we
            # did). Remember it and keep scanning the remaining
            # candidates: a *ready* host elsewhere beats a
            # merely-reachable one.
            #
            # INFO (not WARNING): the user explicitly does not want
            # this transient state surfaced as a warning or error;
            # the client tray already shows an amber loading color
            # for it. Logging it as WARNING also triggered the
            # ``_ErrorHighlightHandler`` that flipped the tray red,
            # which contradicted the amber loading state.
            logger.info(
                "Host %s reachable but its model is still loading; "
                "main.py will retry every 15s",
                candidate,
            )
            return False

        # Round 1: primary, then alternates/learned, one probe each.
        for candidate in candidates:
            try:
                if _probe(candidate):
                    return
                if candidate not in loading_candidates:
                    loading_candidates.append(candidate)
            except APIEndpointError:
                # Missing/invalid pin or changed host identity: fail
                # closed immediately, never retry or fall back.
                with self._route_lock:
                    self._base_url = primary_url
                    self._route_epoch += 1
                raise
            except Exception as exc:
                last_exc = exc

        # Round 2 (only if a reachable candidate reported loading):
        # re-probe each loading candidate once, in order.
        if loading_candidates:
            still_loading: list[str] = []
            for candidate in loading_candidates:
                try:
                    if _probe(candidate):
                        return
                    if candidate not in still_loading:
                        still_loading.append(candidate)
                except APIEndpointError:
                    with self._route_lock:
                        self._base_url = primary_url
                        self._route_epoch += 1
                    raise
                except Exception as exc:
                    last_exc = exc
            if still_loading:
                # Every reachable host is still warming up its model.
                # Surface the amber waiting state (not an error) and let
                # main.py's 15s retry cycle drive recovery.
                chosen = still_loading[0]
                with self._route_lock:
                    self._base_url = chosen
                    self._route_epoch += 1
                    self._host_model_loading = True
                    self._host_model_loaded = False
                    self._loaded = False
                raise RuntimeError(
                    f"Host {chosen} reachable but its model "
                    f"is still loading; will retry"
                )

        # No reachable candidate left: give the primary two more chances
        # with explicit backoff (2s then 4s) before reporting failure.
        for delay in (2, 4):
            time.sleep(delay)
            try:
                ready = _probe(primary_url)
            except APIEndpointError:
                with self._route_lock:
                    self._base_url = primary_url
                    self._route_epoch += 1
                raise
            except Exception as exc:
                last_exc = exc
                continue
            if ready:
                return
            with self._route_lock:
                self._base_url = primary_url
                self._route_epoch += 1
                self._host_model_loading = True
                self._host_model_loaded = False
                self._loaded = False
            raise RuntimeError(
                f"Host {primary_url} reachable but its model "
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
        with self._route_lock:
            self._base_url = primary_url
            self._route_epoch += 1
            self._host_model_loading = False
            self._host_model_loaded = False
            self._loaded = False
        logger.info(
            "API endpoint %s not reachable after probing %s",
            primary_url,
            ", ".join(candidates),
        )
        if last_exc is not None:
            raise RuntimeError(
                f"API endpoint is not reachable: {primary_url}"
            ) from last_exc
        raise RuntimeError(
            f"API endpoint is not reachable: {primary_url}"
        )

    def _learn_advertised_addresses(
        self, payload: Any, port: int
    ) -> None:
        """Collect the host's self-reported Tailscale addresses.

        ``/health`` may carry ``addresses: [ip, ...]`` (LAN, Tailscale,
        WireGuard). Only Tailscale CGNAT addresses (100.64.0.0/10) are
        learned, stored as full base URLs on ``advertised_base_urls`` so
        the app can persist them as future failover candidates. The
        current base URL is included if advertised (the app decides
        whether it is a user alternate or a learned route). Never raises;
        a missing/odd field just yields nothing.
        """
        learned: list[str] = []
        present = False
        try:
            if isinstance(payload, dict):
                raw_addresses = payload.get("addresses")
                present = isinstance(raw_addresses, list)
                entries = raw_addresses if present else []
                for ip in entries:
                    if not isinstance(ip, str) or not ip.strip():
                        continue
                    try:
                        url = _normalize_base_url(ip.strip(), port)
                    except HostPinError:
                        # Never learn a non-HTTPS route from /health.
                        continue
                    host = _url_host(url)
                    if not _is_tailscale_ip(host):
                        continue
                    if url not in learned:
                        learned.append(url)
        except Exception:
            logger.debug(
                "Failed to learn advertised addresses", exc_info=True
            )
            learned = []
            present = False
        with self._route_lock:
            self._advertised_urls = learned
            self._advertised_addresses_present = present

    @property
    def advertised_base_urls(self) -> list[str]:
        """Base URLs learned from the host's latest /health response."""
        with self._route_lock:
            return list(self._advertised_urls)

    @property
    def advertised_addresses_present(self) -> bool:
        """True if latest successful /health explicitly had ``addresses``."""
        with self._route_lock:
            return bool(self._advertised_addresses_present)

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

    def _route_state_snapshot(self) -> tuple[str, str, int]:
        with self._route_lock:
            primary = self._primary_url or self._base_url
            return self._base_url, primary, self._route_epoch

    def _route_matches_locked(self, epoch: int, primary_url: str) -> bool:
        return self._route_epoch == epoch and (
            self._primary_url or self._base_url
        ) == primary_url

    def _probe_for_liveness(self, url: str) -> Any:
        # A failed probe must not leave a stale "addresses present" flag.
        with self._route_lock:
            self._advertised_addresses_present = False
        return self._probe_health(PROBE_TIMEOUT_SECONDS, base_url=url)

    @staticmethod
    def _payload_ready(payload: Any) -> bool:
        return (
            isinstance(payload, dict)
            and bool(payload.get("model_loaded"))
            and bool(payload.get("model_ready", True))
        )

    def _current_loaded(self) -> bool:
        with self._route_lock:
            return bool(self._loaded)

    def _publish_liveness_ready(
        self,
        *,
        epoch: int,
        primary_url: str,
        switch_base_url: Optional[str],
        payload: Any,
        port: int,
    ) -> bool:
        with self._route_lock:
            if not self._route_matches_locked(epoch, primary_url):
                return False
            if (
                switch_base_url is not None
                and switch_base_url != self._base_url
            ):
                old_base = self._base_url
                self._base_url = switch_base_url
                self._route_epoch += 1
                if switch_base_url == primary_url:
                    logger.info(
                        "Primary API endpoint %s is reachable again; "
                        "switching back from %s",
                        switch_base_url,
                        old_base,
                    )
            self._loaded = True
            self._host_model_loaded = True
            self._host_model_loading = False
            self._remote_output_allowed = (
                bool(payload.get("remote_output_allowed"))
                if isinstance(payload, dict)
                else False
            )
            if isinstance(payload, dict):
                self._preview_supported = (
                    payload.get("preview_supported") is True
                )
            self._learn_advertised_addresses(payload, port)
            return True

    def _publish_liveness_waiting(
        self, *, epoch: int, primary_url: str, payload: Any, port: int
    ) -> bool:
        with self._route_lock:
            if not self._route_matches_locked(epoch, primary_url):
                return False
            self._loaded = False
            self._host_model_loaded = False
            self._host_model_loading = isinstance(payload, dict)
            self._remote_output_allowed = (
                bool(payload.get("remote_output_allowed"))
                if isinstance(payload, dict)
                else False
            )
            self._learn_advertised_addresses(payload, port)
            return True

    def _publish_liveness_disconnected(
        self, *, epoch: int, primary_url: str
    ) -> bool:
        with self._route_lock:
            if not self._route_matches_locked(epoch, primary_url):
                return False
            self._loaded = False
            self._host_model_loaded = False
            self._host_model_loading = False
            return True

    def check_host_alive(self) -> bool:
        """Cheap liveness probe for an already-loaded adapter.

        The client used to keep ``_loaded=True`` forever after a
        successful load, so a host that went away (reboot, WLAN/IP
        change) left the tray showing connected while every /asr POST
        black-holed until the socket timeout. The app polls this every
        ~30s while idle: a failed probe flips ``_loaded`` off so the
        next recording takes the connecting/retry path instead of
        hanging, and the tray shows the disconnected state.

        When the active route is a fallback (persisted primary differs),
        the configured primary is probed first at an explicit URL so a
        recovered LAN route wins again.  Failure/loading/cert errors on
        the primary never clear ``_loaded`` while the fallback answers.
        Stale in-flight probes (route epoch/primary changed) never
        publish state.
        """
        active_url, primary_url, epoch = self._route_state_snapshot()
        if active_url != primary_url:
            primary_payload: Any = None
            try:
                primary_payload = self._probe_for_liveness(primary_url)
            except Exception:
                primary_payload = None
            if self._payload_ready(primary_payload):
                if self._publish_liveness_ready(
                    epoch=epoch,
                    primary_url=primary_url,
                    switch_base_url=primary_url,
                    payload=primary_payload,
                    port=self._port_from_url(primary_url),
                ):
                    return True
                return self._current_loaded()
            # Primary failed, is loading, or hit a cert/pin error: keep
            # the fallback untouched and probe the active route.
            try:
                fallback_payload = self._probe_for_liveness(active_url)
            except Exception:
                self._publish_liveness_disconnected(
                    epoch=epoch, primary_url=primary_url
                )
                return False
            if self._payload_ready(fallback_payload):
                if self._publish_liveness_ready(
                    epoch=epoch,
                    primary_url=primary_url,
                    switch_base_url=None,
                    payload=fallback_payload,
                    port=self._port_from_url(active_url),
                ):
                    return True
                return self._current_loaded()
            self._publish_liveness_waiting(
                epoch=epoch,
                primary_url=primary_url,
                payload=fallback_payload,
                port=self._port_from_url(active_url),
            )
            return False
        # Active route is the primary: existing liveness behavior.
        try:
            payload = self._probe_for_liveness(active_url)
        except Exception:
            self._publish_liveness_disconnected(
                epoch=epoch, primary_url=primary_url
            )
            return False
        if self._payload_ready(payload):
            if self._publish_liveness_ready(
                epoch=epoch,
                primary_url=primary_url,
                switch_base_url=None,
                payload=payload,
                port=self._port_from_url(active_url),
            ):
                return True
            return self._current_loaded()
        # Host reachable but its model is (no longer) ready.
        self._publish_liveness_waiting(
            epoch=epoch,
            primary_url=primary_url,
            payload=payload,
            port=self._port_from_url(active_url),
        )
        return False

    @staticmethod
    def _port_from_url(url: str) -> int:
        """Port of a base URL (for learned URLs)."""
        try:
            after_scheme = str(url).split("://", 1)[1]
            host_part = after_scheme.split("/", 1)[0]
            if ":" in host_part:
                return int(host_part.rsplit(":", 1)[1])
        except (ValueError, IndexError):
            pass
        return 9000

    def _current_port(self) -> int:
        """Port of the currently probed base URL (for learned URLs)."""
        with self._route_lock:
            base = self._base_url
        return self._port_from_url(base)

    def warmup(self) -> None:
        """Readiness is owned by the host; never POST synthetic audio."""

    def transcribe(
        self, audio: np.ndarray, request_id: Optional[str] = None,
        *, text_filters: bool = False,
        preview: bool = False,
    ) -> str:
        with self._route_lock:
            loaded = self._loaded
            host_loading = self._host_model_loading
            base_url = self._base_url
        if not loaded:
            if host_loading:
                raise RuntimeError(
                    f"Host {base_url} is reachable but its model "
                    f"is still loading. Please wait and try again."
                )
            raise RuntimeError(
                f"API endpoint not reachable: {base_url}. "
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
        with self._route_lock:
            self._loaded = False
            self._host_model_loaded = False
            self._host_model_loading = False
            self._remote_output_allowed = False
            self._advertised_addresses_present = False

    @property
    def name(self) -> str:
        with self._route_lock:
            return self._base_url

    @property
    def is_loaded(self) -> bool:
        with self._route_lock:
            return self._loaded

    @property
    def supports_preview(self) -> bool:
        with self._route_lock:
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
        base_url: Optional[str] = None,
    ) -> bytes:
        # Snapshot route + token once at request start: a concurrent
        # check_host_alive switch must never split one request across
        # two hosts.
        with self._route_lock:
            request_base = (
                base_url if base_url is not None else self._base_url
            )
            token = self._token
        context = self._pinned_ssl_context()
        req_headers = dict(headers or {})
        if token:
            req_headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            f"{request_base}{path}",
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

    def _probe_health(
        self,
        timeout: float = PROBE_TIMEOUT_SECONDS,
        base_url: Optional[str] = None,
    ) -> Any:
        """GET /health with a hard wall-clock deadline.

        ``urllib``'s timeout covers connect/read but not DNS resolution.
        A stale MagicDNS/LAN name can block the whole model-load thread
        indefinitely, leaving the client stuck on "waiting host". Run the
        probe in a daemon thread and abandon it after ``timeout + 1``s.
        """
        if base_url is None:
            with self._route_lock:
                request_base = self._base_url
        else:
            request_base = base_url
        results: "queue.Queue[tuple[bool, Any]]" = queue.Queue(maxsize=1)

        def _work() -> None:
            try:
                results.put(
                    (
                        True,
                        self._request_json(
                            "GET",
                            "/health",
                            timeout=timeout,
                            base_url=request_base,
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
                f"/health probe to {request_base} timed out after "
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
        base_url: Optional[str] = None,
    ) -> Any:
        """Wrapper around ``_request`` that JSON-decodes the response.

        Raises ``RuntimeError`` if the response is not valid JSON so
        callers can distinguish "host unreachable" from "host returned
        a non-JSON body" (e.g. an HTML proxy error page).
        """
        if base_url is None:
            with self._route_lock:
                request_base = self._base_url
        else:
            request_base = base_url
        raw = self._request(
            method,
            path,
            data=data,
            headers=headers,
            timeout=timeout,
            base_url=request_base,
        )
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
