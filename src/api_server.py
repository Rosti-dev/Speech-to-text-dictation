"""FastAPI server for remote speech recognition.

Exposes the SpeechRecognitionSystem transcription engine as an HTTP API
compatible with Whisper ASR Webservice and OpenAI audio transcription endpoints.

Two run modes are supported:

1. Standalone fallback (``python -m src.api_server`` or
   ``uvicorn src.api_server:app``): constructs its own
   :class:`TranscriptionService` from ``config.yaml``. Useful for headless
   deployments. Binds to a single port and exposes the full API.

2. In-process hosting from the desktop tray: ``src.host.HostedApiServer``
   calls :func:`set_external_service` to inject the desktop app's already
   loaded :class:`TranscriptionService`, and :func:`set_activity_listener`
   to receive ``begin``/``end`` callbacks on every HTTP request so the
   desktop app can keep its model warm while remote clients are active.

   In this mode the host starts **two** ASGI apps on two ports:
     - **public** (LAN-reachable, HTTPS only, user-configurable bind; default
       ``0.0.0.0:9000``): ``/health``, ``/asr``, ``/v1/audio/transcriptions``,
       ``/pair/begin``, ``/pair/complete``, ``/pair/me`` are mounted.
     - **admin** (loopback only, plain HTTP, default ``127.0.0.1:9001``):
       pairing session control (``POST /pair/start``,
       ``GET /pair/session/{id}``, ``POST /pair/session/{id}/decision``),
       pairing mode control (``GET /pair/mode``, ``POST /pair/mode``),
       ``/pair/devices`` (GET, PATCH, DELETE) and ``/model/switch`` are
       mounted. Only the desktop tray and tools on the host machine can
       reach it.

   Splitting the admin surface onto loopback means a remote attacker who
   reaches the public port cannot enumerate or revoke paired devices, start
   pairing sessions, or silently switch the host's model. ``/health``,
   ``/pair/begin`` and ``/pair/complete`` respond without a paired bearer
   token; everything else requires a paired-device bearer (recommended LAN
   path - see ``src/pairing.py``) or the legacy ``API_KEY`` bearer
   (advanced/headless fallback).

The module is import-safe: importing it does not start a server or load any
model. Models are only loaded on the first transcription request.

Pairing flow (pairing v3, matching code + host Allow):
    1. Host user picks Guest/Owner and clicks "Pair New Device"; the host
       calls admin ``POST /pair/start`` (state ``created``). Alternatively the
       host can turn on time-limited **pairing mode** via admin
       ``POST /pair/mode`` (bounded TTL, optional ``allow_owner``).
    2. Phone calls public ``POST /pair/begin`` over HTTPS with its ephemeral
       P-256 key + nonce (and optional ``role`` ``guest``/``owner``); gets
       ``session_id``, ``claim_token``, host nonce and ephemeral key; both
       sides derive the same ``XXXX-XXXX-XXXX`` code from the ECDH material
       plus the host certificate SPKI. With a host-origin ``created`` session
       the phone claims it (host role wins). Without one: pairing mode off or
       expired -> 409 ``pair_mode_off`` and nothing is created; mode on ->
       a phone-origin request (up to 4 pending, 429 ``pair_busy`` beyond);
       ``owner`` requests need ``allow_owner`` else 403
       ``pair_role_not_allowed``.
    3. Phone user taps "Codes match" -> first ``POST /pair/complete`` poll
       marks phone-confirmed; host operator clicks Allow ->
       ``POST /pair/session/{id}/decision``; the next poll returns the token.
    4. Phone calls authenticated ``GET /pair/me`` to confirm the device
       (persists ``confirmed_at``); unconfirmed devices auto-revoke after
       15 minutes.

The hidden legacy PIN fallback on ``POST /pair/complete`` is accepted only
while the shared host-origin session is still ``created`` (never claimed) so
a PIN can never bypass the host Allow gate. Session ids, PINs, claim tokens
and codes are never logged.

Standalone combined app: ``run.py --api`` serves both routers on one HTTPS
port; admin routes remain protected by ``_is_admin_request`` (loopback or
API_KEY). Direct ``uvicorn src.api_server:app`` without SSL flags is
unsupported for LAN use and has no HTTP fallback.

Usage:
    python run.py --api --host 127.0.0.1 --port 9000
"""

import asyncio
import hashlib
import hmac
import io
import json
import logging
import os
import tempfile
import threading
import time
import uuid

from collections import OrderedDict, defaultdict
from concurrent.futures import Future
from pathlib import Path
from threading import Lock
from typing import Callable, Optional, Union
from urllib.parse import urlsplit

import numpy as np
import soundfile as sf
from fastapi import (
    APIRouter,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    UploadFile,
)
from starlette.requests import Request as StarletteRequest
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

from src.output.clipboard import paste_text
from src.output.history import HistoryManager
from src import __version__
from src import platform_support
from src import recording_archive
from src.asr_budget import host_wait_seconds
from src.asr_queue import AsrJobQueue, AsrQueueFull, AsrQueueStopped
from src.model_languages import MODEL_LANGUAGE_INFO
from src.pairing import (
    VALID_ROLES,
    PairingError,
    PairingManager,
    PairingProtocolError,
    is_loopback_host,
)
from src.host_identity import get_identity as get_host_identity

# Upload handling for /asr and /v1/audio/transcriptions. A long
# recording is never held in host RAM as one blob and never decoded as
# one giant array: uploads above ``SPILL_THRESHOLD_BYTES`` stream to a
# temp file, and that file is decoded into ``SEGMENT_SECONDS`` windows
# which are transcribed in turn and joined into a single transcript.
# The raw upload therefore never adds to decode memory; the decoded
# windows still coexist, bounded by the decoded-audio cap (≈1.4 GB at
# the 6 h default). The caps below are absolute safety valves
# (disk/timeout guards), not the old practical 50 MiB / 30 min limits:
# ``api_host.max_upload_mb`` / ``api_host.max_audio_minutes`` override
# them when set positive.
MAX_UPLOAD_BYTES: int = 2 * 1024 ** 3  # 2 GiB raw upload (disk guard)
MAX_AUDIO_SECONDS: int = 6 * 3600  # 6 h decoded audio (runtime guard)
SEGMENT_SECONDS: int = 1800  # 30-minute transcription windows
# Upper bound for the whole-file libsndfile fallback (used only when
# ffmpeg is missing).  Loading more than this as one float32 array can
# exhaust a 16 GB host.

# The degradation sentinel compares processing time against the audio
# length: a three-hour recording legitimately needs minutes of GPU time
# (~27x realtime measured), so only a far worse rate is "degraded".
DEGRADED_REALTIME_FACTOR: float = 10.0
SPILL_THRESHOLD_BYTES: int = 8 * 1024 * 1024  # above this, spill to disk
# Only uploads above this size are probed for a duration before decoding
# (the probe costs an ffprobe subprocess; small uploads decode instantly).
_PROBE_MIN_BYTES: int = 32 * 1024 * 1024
# ffmpeg must decode the whole file to segment it; give a multi-hour
# recording a generous ceiling without ever hanging a request forever.
FFMPEG_SEGMENT_TIMEOUT_SECONDS: int = 3600
TARGET_SAMPLE_RATE: int = 16000
UPLOAD_CHUNK_BYTES: int = 1024 * 1024
OUTPUT_DESTINATION_HEADER = "X-SpeechRecognitionSystem-Output-Destination"
HOST_OUTPUT_DESTINATION = "host"

# Optional /asr client headers:
#
# * Request id: a stable identifier for one logical chunk that the
#   client reuses when it retries the SAME audio after a lost response
#   (network drop, timeout, host restart). The host remembers the first
#   result and returns it instead of transcribing -- and, for
#   ``output_destination: host``, instead of pasting a second time.
#   Without it, retries are recognized by a SHA-256 of the raw upload
#   bytes, which costs nothing and needs no client changes.
#
# * Text filters: opt-in post-processing (filler-word removal etc.).
#   API clients (the Android keyboard) get the host's full filter
#   pipeline applied to the returned text; the desktop client keeps
#   applying its own locally-configured filters.
REQUEST_ID_HEADER = "X-SpeechRecognitionSystem-Request-Id"
TEXT_FILTERS_HEADER = "X-SpeechRecognitionSystem-Text-Filters"

# Retry-dedupe windows. Explicit request ids are exact, so they live
# longer; content-hash keys exist to make unchanged client retries safe,
# and stay short so a deliberate re-send of the same file much later is
# not swallowed. Entries are bounded and pruned on insertion.
ASR_DEDUPE_TTL_SECONDS = 600.0
ASR_DEDUPE_CONTENT_TTL_SECONDS = 180.0
ASR_DEDUPE_MAX_ENTRIES = 128
# HTTP waiting is bounded, NOT the lifetime of accepted model work. A slow
# job remains owned; timeout replies are retryable 503, never a second job.
ASR_DEDUPE_WAIT_SECONDS = 25.0
# Terminal failed/cancelled job status is retained briefly (bounded) so a
# remote client can distinguish "failed/cancelled" from "unknown" after the
# active dedupe entry has been dropped for retry safety.
ASR_JOB_TOMBSTONE_TTL_SECONDS = 600.0
ASR_JOB_TOMBSTONE_MAX_ENTRIES = 128
_asr_jobs = AsrJobQueue()

# Per-IP rate limit for ``POST /pair/start``.  Pairing minting is gated by
# loopback/admin in the first place, but a malicious local process could
# otherwise spam PINs and exhaust the in-memory session store.  The token
# bucket is a sliding window: at most N requests per WINDOW_SECONDS.
PAIR_START_RATE_LIMIT: int = 5
PAIR_START_RATE_WINDOW_SECONDS: float = 60.0

# Per-IP rate limit for the public ``POST /pair/begin`` endpoint: 10/min.
PAIR_BEGIN_RATE_LIMIT: int = 10
PAIR_BEGIN_RATE_WINDOW_SECONDS: float = 60.0
PAIR_REQUEST_MAX_BODY_BYTES: int = 16 * 1024

# Per-IP rate limit for ``POST /client/logs``.  The Android client ships debug
# logs + per-transcription quality reports back to the host; a misbehaving or
# malicious client must not be able to fill the host's disk.  Sliding window:
# at most N calls per WINDOW_SECONDS per client IP.
CLIENT_LOGS_RATE_LIMIT: int = 10
CLIENT_LOGS_RATE_WINDOW_SECONDS: float = 60.0

# Cap the request body so a single log call cannot exhaust memory.  Logs are
# short JSON lines; 64 KiB per call is generous.
CLIENT_LOGS_MAX_BODY_BYTES: int = 64 * 1024

# Guard-middleware body caps and timing limits.  Every HTTP request crosses the
# outer ASGI guard before FastAPI parses a body, so oversized or stalled uploads
# are rejected with a bounded response instead of pinning an AnyIO worker.
CLIENT_KEY_MAX_BODY_BYTES: int = 64 * 1024
CLIENT_TEXT_MAX_BODY_BYTES: int = 4 * 1024 * 1024
DEFAULT_POST_MAX_BODY_BYTES: int = 1024 * 1024
ASR_BODY_OVERHEAD_BYTES: int = 2 * 1024 * 1024
SAFE_GET_MAX_BODY_BYTES: int = 64 * 1024
REQUEST_GUARD_IDLE_TIMEOUT_SECONDS: float = 30.0
REQUEST_GUARD_PAIR_TOTAL_TIMEOUT_SECONDS: float = 30.0
REQUEST_GUARD_CLIENT_TOTAL_TIMEOUT_SECONDS: float = 30.0
REQUEST_GUARD_DEFAULT_TOTAL_TIMEOUT_SECONDS: float = 60.0

# Guard-middleware rate limits for public endpoints (remote clients only;
# loopback/TestClient callers are exempt).
PAIR_COMPLETE_RATE_LIMIT: int = 180
HEALTH_RATE_LIMIT: int = 120
READY_RATE_LIMIT: int = 120
PUBLIC_RATE_WINDOW_SECONDS: float = 60.0

# Redirect HF/torch caches to the fixed project folder BEFORE any model
# module is imported (this file is the standalone ``python -m src.api_server``
# entry point; without this, weights would land in ~/.cache on the system
# drive instead of the project's models/ folder).
from src.model_cache import configure_model_cache  # noqa: E402

configure_model_cache()

from src.config import load_config
from src.models import canary, cohere, granite, moonshine, parakeet, qwen  # noqa: F401
from src.models.base import MODEL_REGISTRY
from src.models.service import TranscriptionService

logger = logging.getLogger("api_server")

# ---------------------------------------------------------------------------
# ASGI apps
# ---------------------------------------------------------------------------
#
# Two FastAPI apps share the same module-level state (``_api_key``,
# ``_external_service``, ``_pairing``, rate-limit table, etc.).  The desktop
# host starts two uvicorn instances binding to two ports; the standalone
# fallback mounts both routers onto a single ``app`` so legacy
# ``uvicorn src.api_server:app`` users keep working.

public_app = FastAPI(
    title="VoxNote API",
    description="Public LAN surface: transcription + pairing bootstrap",
    version=__version__,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

admin_app = FastAPI(
    title="VoxNote Admin",
    description=(
        "Loopback-only management surface: pair-device listing/revocation "
        "and model switching. Not reachable from the LAN."
    ),
    version=__version__,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# Legacy alias.  ``TestClient(api_server.app)`` and ``uvicorn
# src.api_server:app`` users get the union of both routers.  The desktop
# tray no longer binds to this combined app - it uses ``public_app`` and
# ``admin_app`` directly.
app = FastAPI(
    title="VoxNote API (combined)",
    description=(
        "Combined app for backwards compatibility. New deployments should "
        "use public_app + admin_app separately."
    ),
    version=__version__,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# Pairing-start rate limiter.  Per client-IP sliding window.
_pair_start_lock = threading.Lock()
_pair_start_hits: dict[str, list[float]] = defaultdict(list)
# Pairing-begin rate limiter (public endpoint), per client-IP sliding window.
_pair_begin_lock = threading.Lock()
_pair_begin_hits: dict[str, list[float]] = defaultdict(list)
# Guard-middleware public rate-limit buckets (remote clients only).
_pair_complete_hits: dict[str, list[float]] = defaultdict(list)
_health_hits: dict[str, list[float]] = defaultdict(list)
_ready_hits: dict[str, list[float]] = defaultdict(list)
_middleware_rate_lock = threading.Lock()
_RATE_LIMIT_MAX_KEYS: int = 2048
_RATE_LIMIT_SWEEP_EVERY: int = 256
_rate_limit_checks: int = 0

config = load_config()
service: Optional[TranscriptionService] = None
_api_key: Optional[str] = os.environ.get("API_KEY")
_external_service: Optional[TranscriptionService] = None
_activity_listener: Optional[Callable[[str], None]] = None
_host_output_history: Optional[HistoryManager] = None
_host_output_history_lock = Lock()

# Pairing storage lives at the project root so it survives CLI runs and
# tray runs alike. Atomic writes go through PairingManager; only token
# hashes are persisted to disk.
PROJECT_ROOT = Path(__file__).parent.parent
PAIRING_STORAGE_PATH = PROJECT_ROOT / ".paired_api_clients.json"
_pairing: Optional[PairingManager] = None
# The public and admin apps run in separate threads in hosted mode; a
# check-then-create race built two managers with separate in-memory
# device/session maps, so a PIN or token minted by one was rejected by
# the other.
_pairing_init_lock = threading.Lock()

# Directory (under the project root) holding per-device phone client logs.
PHONE_CLIENT_LOGS_DIR = PROJECT_ROOT / "logs" / "phone_clients"


def get_pairing() -> PairingManager:
    """Return the module-level pairing manager, initializing it lazily.

    Split out from module import so tests can override the storage path
    via :func:`set_pairing_storage_path` before the first call. Legacy
    v1/v2 pairing stores are refused by the manager (no migration, no
    rewrite on read). The host identity is resolved lazily from
    :mod:`src.host_identity` so tests isolate it via
    ``SRS_HOST_IDENTITY_PATH``.
    """
    global _pairing
    if _pairing is None:
        with _pairing_init_lock:
            if _pairing is None:
                _pairing = PairingManager(storage_path=PAIRING_STORAGE_PATH)
    return _pairing


def set_pairing_storage_path(path: Optional[Path]) -> None:
    """Override the pairing storage path. ``None`` resets to the default
    and forces a fresh :class:`PairingManager` on next use. Intended for
    tests and for advanced deployments that want a custom file location.
    """
    global _pairing, PAIRING_STORAGE_PATH
    if path is None:
        PAIRING_STORAGE_PATH = PROJECT_ROOT / ".paired_api_clients.json"
    else:
        PAIRING_STORAGE_PATH = Path(path)
    _pairing = None


_hosted_service_required = False


def set_external_service(
    svc: Optional[TranscriptionService], *, allow_standalone: bool = True,
) -> None:
    """Inject an externally-managed TranscriptionService.

    When set, all endpoints use this service instead of constructing their own.
    Pass ``None`` to detach. Hosted stop uses ``allow_standalone=False`` so
    old HTTP workers cannot accidentally load a second model while unwinding.
    The default True permits an explicit return to standalone mode/tests.
    """
    global _external_service, _hosted_service_required
    _external_service = svc
    _hosted_service_required = svc is not None or not allow_standalone
    if svc is not None or allow_standalone:
        _asr_jobs.resume()
    else:
        _asr_jobs.pause()


# Host-owned permission for remote typing. A paired client can ask the
# host to paste text (``output=host`` on /asr, or POST /client/text), but
# the host must opt in first. This is deliberately separate from pairing:
# knowing a bearer token must never be enough to type on the host desktop.
_allow_remote_host_output: Optional[bool] = None


def _remote_host_output_allowed() -> bool:
    """True only when the host operator explicitly allows remote typing."""
    if _allow_remote_host_output is not None:
        return bool(_allow_remote_host_output)
    return bool(
        getattr(config.api_host, "allow_remote_host_output", False)
    )


def set_remote_host_output_allowed(value: Optional[bool]) -> None:
    """Override the config flag (tests/runtime tray toggle); None = config."""
    global _allow_remote_host_output
    _allow_remote_host_output = None if value is None else bool(value)


def _remote_output_disabled_error() -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={
            "code": "remote_output_disabled",
            "message": (
                "This host does not allow remote output for this device. "
                "Ask the host operator to approve remote typing for this "
                "paired device, or use client-side output."
            ),
        },
    )


def _principal_allows_remote_output(principal: Optional[str]) -> bool:
    """Whether ``principal`` may type/paste on the host desktop.

    Remote output requires BOTH the host-wide master switch
    (``api_host.allow_remote_host_output``) AND, for paired devices, that
    device's own approval. API-key/loopback (host operator) principals
    follow the master switch only.
    """
    try:
        if principal and principal.startswith("device:"):
            device_id = principal.split(":", 1)[1]
            return (
                _remote_host_output_allowed()
                and get_pairing().device_allows_remote_host_output(device_id)
            )
        return _remote_host_output_allowed()
    except Exception:
        return False


def _is_owner_principal(principal: Optional[str]) -> bool:
    """True for the host operator or a paired device approved for remote output.

    Used for host-side retention (recording archive, failed/empty upload
    backups, transcript previews in quality logs). Loopback and API-key
    principals are the host operator (owner). Paired devices are owners
    only while they pass :func:`_principal_allows_remote_output` (master
    switch AND per-device approval). ``None`` is the internal direct-call
    default and keeps legacy behavior.
    """
    if not principal:
        return True
    if principal.startswith("device:"):
        return _principal_allows_remote_output(principal)
    return True


def _health_remote_output_allowed(http_request: Request) -> bool:
    """Resolve ``remote_output_allowed`` for a /health caller.

    * No bearer (public health poll): ``False``. The public payload still
      reports model/capability status, but never advertises the host-wide
      opt-in to anonymous callers.
    * Valid paired-device bearer: master switch AND that device's own
      approval flag (the host-wide switch alone is not enough).
    * API_KEY bearer: host-wide master switch.
    * Any other bearer (invalid/revoked device token or unknown token):
      ``401`` so clients can distinguish a revoked pairing from a healthy
      host that simply disallows remote output.

    The running host has the same pairing manager instance that handled
    pairing, so an admin approval is visible on the device's next poll
    without a restart.
    """
    allowed = _remote_host_output_allowed()
    bearer = _extract_bearer(http_request.headers.get("authorization"))
    if bearer is None:
        return False
    try:
        device_allowed = get_pairing().device_allowed_by_token(bearer)
    except Exception:
        logger.debug(
            "Could not resolve per-device health permission", exc_info=True
        )
        device_allowed = None
    if device_allowed is not None:
        return allowed and bool(device_allowed)
    if _api_key is not None:
        try:
            if hmac.compare_digest(bearer, _api_key):
                return allowed
        except Exception:
            pass
    raise HTTPException(
        status_code=401, detail="Invalid or revoked bearer token"
    )


def shutdown_asr_jobs() -> None:
    """Process exit only: reject admission and waiting work, never native work."""
    _asr_jobs.shutdown(cancel_pending=True)


def set_activity_listener(cb: Optional[Callable[[str], None]]) -> None:
    """Set a callback invoked with ``'begin'`` or ``'end'`` on each HTTP request.

    Used by :class:`src.host.HostedApiServer` to track in-flight API activity
    and keep the desktop app's model loaded while clients are connected.
    """
    global _activity_listener
    _activity_listener = cb


# History manager shared with the desktop app (injected by
# ``Application`` at startup). The tray History submenu and Copy
# actions read the app's instance; without this injection the host
# kept a SECOND manager on the same history.json file and the two
# instances overwrote each other's entries on every save (last
# writer wins), so entries seemingly vanished from History. When no
# manager is injected (standalone ``--api`` mode, tests), a private
# instance is created lazily, preserving the old behavior.
_external_history_manager: Optional[HistoryManager] = None

# Per-client session accumulators for host-side history: consecutive
# chunks of one client session update a single growing history entry
# (same 60 s session gap as the paste-continuity tracker) instead of
# one fragment entry per chunk.
_host_history_sessions: dict = {}
_host_history_sessions_lock = Lock()


def set_history_manager(hm: Optional[HistoryManager]) -> None:
    """Inject the desktop app's HistoryManager. ``None`` detaches."""
    global _external_history_manager
    _external_history_manager = hm


def _get_host_history_manager() -> HistoryManager:
    """Shared (injected) history manager, or a lazy private fallback."""
    if _external_history_manager is not None:
        return _external_history_manager
    global _host_output_history
    with _host_output_history_lock:
        if _host_output_history is None:
            _host_output_history = HistoryManager(max_entries=config.history.max_entries)
        return _host_output_history


def _reset_host_history_state() -> None:
    """Clear injected manager, lazy instance and session accumulators."""
    global _external_history_manager, _host_output_history
    with _host_output_history_lock:
        _external_history_manager = None
        _host_output_history = None
    with _host_history_sessions_lock:
        _host_history_sessions.clear()


# Installed by the desktop app so a host-pasted remote transcript is
# mirrored into Copy Last / the island / the tray History immediately
# (the shared HistoryManager already stores it; this is the UI refresh).
_host_history_changed_callback: Optional[Callable[[str, str], None]] = None


def set_host_history_changed_callback(
    callback: Optional[Callable[[str, str], None]],
) -> None:
    """Register a listener for host-pasted remote transcripts."""
    global _host_history_changed_callback
    _host_history_changed_callback = callback


def _notify_host_history_changed(text: str, model_name: str) -> None:
    callback = _host_history_changed_callback
    if callback is None or not text:
        return
    try:
        callback(text, model_name)
    except Exception:
        logger.debug("Host history changed callback failed", exc_info=True)


def _record_host_history(
    text: str, model_name: str, client_host: Optional[str] = None
) -> None:
    """Record a host-pasted transcript in history.

    Direct calls (no client) keep the old behavior: one entry per
    call. Remote-client chunks are session-combined: while chunks
    arrive within the session gap they update a single growing entry
    (via :meth:`HistoryManager.update_last`), so one dictation shows
    as one history entry instead of fragment soup. A new session
    (gap expired) starts a fresh entry.
    """
    if not text or not str(text).strip():
        return
    recorded = str(text).strip()
    try:
        mgr = _get_host_history_manager()
        update_last = getattr(mgr, "update_last", None)
        if not client_host or update_last is None:
            mgr.add(text, model_name)
            # Explicit save: the real manager already persisted inside
            # add(), but the historical contract (asserted by tests) is
            # add-then-save per call.
            mgr.save()
            _notify_host_history_changed(recorded, model_name)
            return
        from src.text_filters import join_transcript_chunks

        now = time.time()
        with _host_history_sessions_lock:
            sess = _host_history_sessions.get(client_host)
            if (
                sess is None
                # Manager swapped (tests, re-injection): the stored
                # entry belongs to a different manager instance, so
                # the old session can never be updated -- start fresh.
                or sess.get("mgr") is not mgr
                or (now - sess.get("last_time", 0.0)) > _PASTE_SESSION_GAP_SECONDS
            ):
                sess = {"entry": None, "parts": [], "last_time": now, "mgr": mgr}
                _host_history_sessions[client_host] = sess
            sess["last_time"] = now
            sess["parts"].append(recorded)
            combined = join_transcript_chunks(sess["parts"])
            entry = sess.get("entry")
            if entry is None or not update_last(entry, combined):
                sess["entry"] = mgr.add(combined, model_name)
                mgr.save()
        _notify_host_history_changed(combined, model_name)
    except Exception:
        logger.exception("Failed to save host output history")


# ---------------------------------------------------------------------------
# Retry-safe /asr delivery (idempotent transcription + paste)
# ---------------------------------------------------------------------------
#
# Clients retry a chunk when the response is lost (Wi-Fi blip, host
# restart, socket timeout). Without this cache a retry re-ran inference
# and, for ``output_destination: host``, pasted the transcript a second
# time -- duplicated words on the host screen. The cache stores the first
# response per (client identity, output destination, chunk identity) for a short
# window. Chunk identity is the explicit request-id header when the
# client sends one, else a SHA-256 of the raw upload bytes: a retry
# re-uploads the same file byte for byte, so retries are safe with no
# client changes at all.


class _AsrDedupeEntry:
    """One in-flight or finished /asr dedupe slot."""

    __slots__ = (
        "event", "payload", "error", "job_id", "audio_seconds",
        "principal", "request_id", "variant", "queue_future",
        "cancel_requested",
    )

    def __init__(self) -> None:
        self.event = threading.Event()
        self.payload: Optional[dict] = None
        self.error: Optional[HTTPException] = None
        self.job_id = uuid.uuid4().hex
        # Decoded audio length, published by the job once it is known.
        # The HTTP waiter uses it to size its budget: a three-hour
        # recording needs minutes, not the fixed 25 s.
        self.audio_seconds: float = 0.0
        # Remote job-status metadata. Set after claim by the /asr and
        # /v1/audio/transcriptions request handler; entries keyed only by
        # content hash keep request_id None and are not addressable.
        self.principal: Optional[str] = None
        self.request_id: Optional[str] = None
        self.variant: str = ""
        self.queue_future: Optional[Future] = None
        self.cancel_requested = threading.Event()


def _hash_upload(raw: Union[bytes, Path]) -> str:
    """SHA-256 of an upload, reading a spilled file in 1 MiB chunks.

    Hashing by streaming keeps the dedupe key cheap for multi-gigabyte
    uploads: the file is never re-materialized in RAM just to identify
    a retry.
    """
    hasher = hashlib.sha256()
    if isinstance(raw, (bytes, bytearray, memoryview)):
        hasher.update(raw)
        return hasher.hexdigest()
    with open(raw, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


class AsrDedupeCache:
    """Bounded, TTL'd lookup of recently processed /asr uploads."""

    def __init__(
        self,
        ttl_seconds: float = ASR_DEDUPE_TTL_SECONDS,
        content_ttl_seconds: float = ASR_DEDUPE_CONTENT_TTL_SECONDS,
        max_entries: int = ASR_DEDUPE_MAX_ENTRIES,
        tombstone_ttl_seconds: float = ASR_JOB_TOMBSTONE_TTL_SECONDS,
        tombstone_max_entries: int = ASR_JOB_TOMBSTONE_MAX_ENTRIES,
    ) -> None:
        self._ttl = float(ttl_seconds)
        self._content_ttl = float(content_ttl_seconds)
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        # key -> (claimed_at / completed_at, result_ttl, entry).
        # Active work never expires; only completed results are pruned.
        self._entries: "OrderedDict[str, tuple[float, float, _AsrDedupeEntry]]" = (
            OrderedDict()
        )
        # (principal, request_id, variant) -> (recorded_at, status_payload).
        # Failed/cancelled entries are dropped from _entries so a retry can
        # run; the tombstone lets the status endpoint report the terminal
        # outcome for a short bounded window.
        self._tombstone_ttl = float(tombstone_ttl_seconds)
        self._tombstone_max_entries = max(1, int(tombstone_max_entries))
        self._tombstone_lock = threading.Lock()
        self._tombstones: "OrderedDict[tuple[str, str, str], tuple[float, dict]]" = (
            OrderedDict()
        )

    def make_key(
        self,
        client_host: Optional[str],
        output_destination: Optional[str],
        request_id: Optional[str],
        raw: Union[bytes, Path],
        variant: str = "",
    ) -> tuple[str, float]:
        """Return ``(key, ttl)`` for one upload.

        ``raw`` is the in-memory body for a small upload or the spilled
        temp-file :class:`Path` for a large one; either way it is keyed
        the same so a retry that spills (or doesn't) still dedupes. The
        key is scoped per authenticated client identity (legacy: IP), destination, and request
        variant (e.g. text filters on/off) so one request can never
        suppress a different one's transcription.
        """
        destination = (output_destination or "client").strip().lower()
        scope = f"{client_host or 'unknown'}|{destination}|{variant}"
        rid = (request_id or "").strip()
        if rid:
            return f"req|{scope}|{rid[:128]}", self._ttl
        return f"sha|{scope}|{_hash_upload(raw)}", self._content_ttl

    def claim(self, key: str, ttl: float) -> tuple[_AsrDedupeEntry, bool]:
        """Return ``(entry, is_first)``.

        ``is_first is True`` for the caller that must do the work; every
        other caller gets the existing entry and can wait on its event.
        """
        with self._lock:
            now = time.monotonic()
            self._prune_locked(now)
            existing = self._entries.get(key)
            if existing is not None:
                self._entries.move_to_end(key)
                return existing[2], False
            # Evict finished results only. If all slots are owned by active
            # jobs, backpressure beats starting untracked duplicate work.
            while len(self._entries) >= self._max_entries:
                finished = next(
                    (k for k, (_, _, e) in self._entries.items() if e.event.is_set()),
                    None,
                )
                if finished is None:
                    raise HTTPException(
                        status_code=503, detail="Host ASR cache is busy; retry later",
                        headers={"Retry-After": "2"},
                    )
                self._entries.pop(finished)
            entry = _AsrDedupeEntry()
            self._entries[key] = (now, float(ttl), entry)
            self._entries.move_to_end(key)
            self._prune_locked(now)
            return entry, True

    def finish(self, key: str, owner: _AsrDedupeEntry, payload: dict) -> None:
        """Store a successful result and wake any waiters."""
        with self._lock:
            existing = self._entries.get(key)
            if existing is None or existing[2] is not owner:
                return
            entry = existing[2]
            entry.payload = dict(payload)
            self._entries[key] = (time.monotonic(), existing[1], entry)
            entry.event.set()

    def fail(
        self, key: str, owner: _AsrDedupeEntry, error: Optional[HTTPException] = None,
    ) -> None:
        """Drop a failed attempt so the next request retries it."""
        with self._lock:
            existing = self._entries.get(key)
            if existing is None or existing[2] is not owner:
                return
            owner.error = error
            self._entries.pop(key)
        if existing is not None:
            existing[2].event.set()

    def owns(self, key: str, owner: _AsrDedupeEntry) -> bool:
        with self._lock:
            existing = self._entries.get(key)
            return existing is not None and existing[2] is owner

    def completed(self, key: str, owner: Optional[_AsrDedupeEntry] = None) -> Optional[dict]:
        """Return a copy of the finished payload for ``key``, or None."""
        with self._lock:
            existing = self._entries.get(key)
            if existing is None or (owner is not None and existing[2] is not owner):
                return None
            entry = existing[2]
            if not entry.event.is_set() or entry.payload is None:
                return None
            return dict(entry.payload)

    def find_matching(
        self,
        request_id: Optional[str],
        variants: tuple[str, ...] = ("asr", "openai"),
        principal: Optional[str] = None,
    ) -> list[_AsrDedupeEntry]:
        """Return active/cached entries matching an explicit request id.

        Read-only scan under the cache lock. Matches are exact on the
        stored explicit request id and endpoint variant; when ``principal``
        is a string only that owner's entries match. ``principal=None`` is
        the admin lookup and searches every principal. Expired finished
        entries are skipped without mutating the cache.
        """
        rid = (request_id or "").strip()
        if not rid:
            return []
        variant_set = {str(item) for item in variants}
        now = time.monotonic()
        matches: list[_AsrDedupeEntry] = []
        with self._lock:
            for created, ttl, entry in self._entries.values():
                if entry.request_id != rid:
                    continue
                if entry.variant not in variant_set:
                    continue
                if principal is not None and entry.principal != principal:
                    continue
                if entry.event.is_set() and now - created > ttl:
                    continue
                matches.append(entry)
        return matches

    def record_tombstone(
        self,
        principal: Optional[str],
        request_id: Optional[str],
        variant: Optional[str],
        payload: dict,
    ) -> None:
        """Remember a terminal failed/cancelled status for an explicit id."""
        rid = (request_id or "").strip()
        if not rid:
            return
        key = (principal or "", rid[:128], variant or "")
        now = time.monotonic()
        state = dict(payload)
        with self._tombstone_lock:
            self._prune_tombstones_locked(now)
            self._tombstones[key] = (now, state)
            self._tombstones.move_to_end(key)
            while len(self._tombstones) > self._tombstone_max_entries:
                self._tombstones.popitem(last=False)

    def prune_tombstones(self, now: Optional[float] = None) -> None:
        """Drop expired tombstones (best-effort maintenance/tests)."""
        current = time.monotonic() if now is None else float(now)
        with self._tombstone_lock:
            self._prune_tombstones_locked(current)

    def find_tombstones(
        self,
        request_id: Optional[str],
        variants: tuple[str, ...] = ("asr", "openai"),
        principal: Optional[str] = None,
    ) -> list[tuple[str, str, dict]]:
        """Return matching ``(principal, variant, payload)`` tombstones."""
        rid = (request_id or "").strip()
        if not rid:
            return []
        variant_set = {str(item) for item in variants}
        now = time.monotonic()
        matches: list[tuple[str, str, dict]] = []
        with self._tombstone_lock:
            self._prune_tombstones_locked(now)
            for (entry_principal, entry_rid, entry_variant), (_ts, payload) in (
                self._tombstones.items()
            ):
                if entry_rid != rid:
                    continue
                if entry_variant not in variant_set:
                    continue
                if principal is not None and entry_principal != principal:
                    continue
                matches.append((entry_principal, entry_variant, dict(payload)))
        return matches

    def find_tombstone(
        self,
        request_id: Optional[str],
        variants: tuple[str, ...] = ("asr", "openai"),
        principal: Optional[str] = None,
    ) -> Optional[dict]:
        """Return one matching tombstone payload, or ``None``."""
        matches = self.find_tombstones(
            request_id, variants=variants, principal=principal
        )
        if not matches:
            return None
        return matches[-1][2]

    def clear(self) -> None:
        """Drop every entry (tests / shutdown)."""
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
        with self._tombstone_lock:
            self._tombstones.clear()
        for _, _, entry in entries:
            entry.event.set()

    def _prune_locked(self, now: float) -> None:
        expired = [
            key
            for key, (created, ttl, _entry) in self._entries.items()
            if _entry.event.is_set() and now - created > ttl
        ]
        for key in expired:
            self._entries.pop(key, None)

    def _prune_tombstones_locked(self, now: float) -> None:
        expired = [
            key
            for key, (recorded, _payload) in self._tombstones.items()
            if now - recorded > self._tombstone_ttl
        ]
        for key in expired:
            self._tombstones.pop(key, None)


_asr_dedupe = AsrDedupeCache()
_text_dedupe = AsrDedupeCache()


def _reset_asr_dedupe() -> None:
    """Clear the retry-dedupe cache (tests / shutdown)."""
    _asr_dedupe.clear()
    _text_dedupe.clear()


# Per-client paste continuity for streaming dictation: client IP ->
# (last pasted char, timestamp). Consecutive /asr chunks from one
# streaming session must join like local streaming paste does
# ("word1" + "word2" -> "word1 word2", "hello" + ", world" ->
# "hello, world"); without this every chunk pasted back-to-back and
# words glued together on the host screen.
_host_paste_state: dict[str, tuple[str, float]] = {}
# Gap after which a new chunk counts as a fresh dictation (no leading
# space), even from the same client.
_PASTE_SESSION_GAP_SECONDS = 60.0

# Serializes the clipboard + Ctrl+V sequence across CLIENTS. Two
# remote clients dictating to the host at the same time used to race:
# client A copies its text, client B replaces the clipboard before A's
# Ctrl+V fires, so A pastes B's text -- or the verification fails and
# the paste is skipped with "clipboard did not contain dictation text".
_host_paste_lock = threading.Lock()


def _reset_host_paste_state() -> None:
    """Clear per-client paste continuity (tests / shutdown)."""
    _host_paste_state.clear()
    # History session accumulators are keyed the same way; a stale one
    # would otherwise keep appending to a previous session.
    with _host_history_sessions_lock:
        _host_history_sessions.clear()


def _continuity_key(principal: Optional[str], client_ip: Optional[str]) -> str:
    """Stable paste/history continuity key for one remote caller.

    Paired devices keep their ``device:<id>`` identity even when their
    LAN/VPN source IP changes; legacy API_KEY callers normalize all
    ``admin:<ip>`` principals to a single ``admin`` bucket; any other
    principal is used as-is. Without a principal the source IP (or
    ``"unknown"``) is the legacy fallback.
    """
    if principal:
        if principal.startswith("device:"):
            return principal
        if principal.startswith("admin:"):
            return "admin"
        return principal
    return client_ip or "unknown"


def _paste_on_host(
    text: str, model_name: str, client_host: Optional[str] = None, *, strict: bool = False,
) -> None:
    """Insert remote-client dictation into the host desktop session.

    ``client_host`` is the continuity key (normally
    :func:`_continuity_key`): when given, consecutive chunks from the
    same key join with the same smart separator the client uses for
    local streaming paste, and share a growing host-history session.
    Without it (direct calls, old tests) the text pastes exactly as-is
    for full backward compatibility.
    """
    if not text:
        # Empty is the NORM when the client's mic delivers noise: make
        # it explicit so "nothing appears on the host" is diagnosable
        # from this log alone (observed 2026-08-26: [output=host]
        # headers flowed perfectly but every transcript was empty).
        logger.info("Host output paste skipped: transcript is empty")
        return

    stripped = text.strip()
    if client_host:
        from src.text_filters import chunk_separator

        now = time.time()
        last_char, last_time = _host_paste_state.get(client_host, ("", 0.0))
        if last_char and (now - last_time) <= _PASTE_SESSION_GAP_SECONDS:
            payload = chunk_separator(last_char, stripped) + stripped
        else:
            payload = stripped
    else:
        payload = text

    paste_error: Optional[BaseException] = None
    try:
        # Serialized across clients: the clipboard is a single shared
        # resource on the host desktop.
        with _host_paste_lock:
            pasted = paste_text(
                payload,
                restore_delay=config.output.clipboard_restore_delay,
                # Remote mode keeps the transcript on the host clipboard
                # so it survives the paste and can be recovered with
                # Ctrl+V / Win+V. Local dictation still restores the
                # previous clipboard after its configured delay.
                retain_clipboard=True,
            )
            if strict and pasted is False:
                raise RuntimeError("Clipboard paste was not performed")
        # Log where the text went: without this, "nothing appears on the
        # host" is undebuggable -- the paste may have succeeded into a
        # window the user was not watching.
        target = "?"
        try:
            import win32gui

            hwnd = win32gui.GetForegroundWindow()
            if hwnd:
                target = win32gui.GetWindowText(hwnd)[:80] or "unnamed window"
        except Exception:
            pass
        logger.info(
            "Host output paste: %d chars (%d words) into %r",
            len(text),
            len(text.split()),
            target,
        )
        # Record continuity for the next chunk from this client so a
        # streaming session joins with proper spacing.
        if client_host and stripped:
            _host_paste_state[client_host] = (stripped[-1], time.time())
    except Exception as exc:
        logger.exception("Host output paste failed")
        paste_error = exc

    # Session-combined history (one entry per client dictation, shared
    # manager with the tray so entries never clobber each other).
    # Record even when the paste failed: a remote transcript that could
    # not be inserted must still be recoverable from History/Copy Last,
    # and /client/text is strict about reporting a failed paste.
    _record_host_history(text, model_name, client_host)

    if paste_error is not None and strict:
        raise paste_error


def set_api_key(token: Optional[str]) -> None:
    """Override the bearer token used to authenticate API requests.

    Defaults to the ``API_KEY`` environment variable. When set to ``None`` and
    no environment variable is present, the API is unauthenticated.
    """
    global _api_key
    _api_key = token


def _make_activity_middleware():
    async def _activity_middleware(request, call_next):
        cb = _activity_listener
        if cb is not None:
            try:
                cb("begin")
            except Exception:
                logger.exception("activity_listener('begin') raised")
        try:
            return await call_next(request)
        finally:
            if cb is not None:
                try:
                    cb("end")
                except Exception:
                    logger.exception("activity_listener('end') raised")

    return _activity_middleware


public_app.middleware("http")(_make_activity_middleware())
admin_app.middleware("http")(_make_activity_middleware())


def _make_request_log_middleware():
    """Lightweight host-side logger for client<->host communication.

    Logs one INFO line per HTTP request handled by the API server so the
    host operator can diagnose client issues (pairing failures, /asr
    errors, timeouts) directly from this machine's log without touching
    the client.  Captures client IP, method, path, status code, duration,
    and any raised detail.  Cheap: a single formatted line, no body copy.
    """
    import time as _time

    async def _request_log_middleware(request, call_next):
        client = request.client.host if request.client else "?"
        method = request.method
        path = request.url.path
        log_path = (
            "/pair/session/<redacted>"
            if path.startswith("/pair/session/")
            else path
        )
        # Output-routing header: without this the host operator cannot
        # tell whether a client actually asked for host-side pasting --
        # the #1 question when "text should appear on the host" fails.
        output_destination = request.headers.get(OUTPUT_DESTINATION_HEADER)
        start = _time.time()
        status = "?"
        detail = None
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        except Exception as exc:  # noqa: BLE001
            status = "500"
            detail = str(exc)[:300]
            logger.exception(
                "API request %s %s from %s failed", method, log_path, client
            )
            raise
        finally:
            dur_ms = int((_time.time() - start) * 1000)
            line = (
                f"API {method} {log_path} from {client} -> {status} "
                f"({dur_ms}ms)"
            )
            if output_destination:
                line += f" [output={output_destination}]"
            if detail:
                line += f" | {detail}"
            logger.info("API request: %s", line)

    return _request_log_middleware


public_app.middleware("http")(_make_request_log_middleware())
admin_app.middleware("http")(_make_request_log_middleware())
app.middleware("http")(_make_request_log_middleware())


def _get_service() -> TranscriptionService:
    global service
    if _external_service is not None:
        return _external_service
    if _hosted_service_required:
        raise _asr_retry_later("host_stopping", "Hosted API is stopping; retain the recording")
    if service is None:
        model_name = config.model.active
        device = config.model.device
        load_kwargs = {}
        if model_name == "canary":
            load_kwargs["language"] = config.model.canary.language
        elif model_name == "cohere":
            load_kwargs["language"] = config.model.cohere.language
        elif model_name == "ark_asr_small":
            ark_cfg = getattr(config.model, "ark_asr", None)
            if ark_cfg is not None:
                load_kwargs["chunk_seconds"] = ark_cfg.chunk_seconds
                load_kwargs["chunk_overlap_seconds"] = ark_cfg.chunk_overlap_seconds
        service = TranscriptionService(
            model_name=model_name, device=device, **load_kwargs
        )
    return service


def _extract_bearer(authorization: Optional[str]) -> Optional[str]:
    """Return the bearer token from an ``Authorization`` header, or ``None``.

    Returns ``None`` for any header that is missing, malformed, or does not
    use the ``Bearer`` scheme. Callers should treat ``None`` as "no credentials
    presented" rather than an error in itself.

    Accepts ``None``, an empty string, or any non-``str`` value (e.g. the
    FastAPI :class:`Header` placeholder produced when a coroutine is called
    directly without the dependency-injection layer).
    """
    if not isinstance(authorization, str) or not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    value = value.strip()
    return value or None


def _cached_request_principal(request: Optional[Request]) -> Optional[str]:
    """Return a principal already resolved by the pre-body guard, if any."""
    if request is None:
        return None
    try:
        state = getattr(request, "state", None)
        if state is None:
            return None
        value = getattr(state, "voxnote_principal", None)
        if isinstance(value, str) and value:
            return value
    except Exception:
        return None
    return None


def _authorize_request(
    authorization: Optional[str], request: Optional[Request]
) -> str:
    """Unified auth check for the protected endpoints.

    Order of evaluation:

    1. A valid paired-device bearer token (the recommended LAN path) is
       always accepted, even if ``API_KEY`` is also configured. A revoked
       device's token is treated as no token.
    2. If ``API_KEY`` is configured, the same bearer value is compared
       against it; mismatches yield ``403`` and missing tokens yield ``401``.
    3. With no ``API_KEY`` configured, loopback callers are allowed through
       so local development keeps working without auth.
    4. Non-loopback callers with neither a paired token nor a matching
       ``API_KEY`` are rejected with ``401`` and a hint to pair or set the
       environment variable.

    The guard middleware resolves this once before reading a protected
    request body and stores the result in ``request.state``; later calls in
    the same request return that cached principal without re-validating the
    bearer token.
    """
    cached = _cached_request_principal(request)
    if cached is not None:
        return cached

    bearer = _extract_bearer(authorization)

    # 1) Paired-device bearer is the primary LAN credential.
    if bearer is not None:
        device_id = get_pairing().validate_bearer(bearer)
        if device_id is not None:
            return f"device:{device_id}"

    # 2) API_KEY fallback for advanced / headless deployments.
    if _api_key is not None:
        if bearer is None:
            raise HTTPException(
                status_code=401,
                detail=(
                    "Authentication required. Pair a device with the host's "
                    "PIN, or present the API_KEY bearer token."
                ),
            )
        if not hmac.compare_digest(bearer, _api_key):
            raise HTTPException(status_code=403, detail="Invalid bearer token")
        client_host = request.client.host if request and request.client else "unknown"
        return f"admin:{client_host}"

    # 3) No API_KEY configured: allow loopback (covers local dev and tests).
    client_host = request.client.host if request and request.client else None
    if is_loopback_host(client_host):
        return "loopback"

    # 4) LAN callers without a paired token or API_KEY are refused.
    raise HTTPException(
        status_code=401,
        detail=(
            "Authentication required. Pair a device with the host's PIN, "
            "or present the API_KEY bearer token."
        ),
    )


def _is_admin_request(authorization: Optional[str], client_host: Optional[str]) -> bool:
    """Return ``True`` if the caller may hit management endpoints.

    Admin access is granted to callers presenting the ``API_KEY`` bearer
    token (when configured) and to loopback callers regardless of ``API_KEY``.
    Non-loopback LAN clients cannot manage paired devices even if they hold
    a valid device token; the host UI is the source of truth for who is on
    the network.
    """
    bearer = _extract_bearer(authorization)
    if _api_key and bearer is not None and hmac.compare_digest(bearer, _api_key):
        return True
    if is_loopback_host(client_host):
        return True
    return False


# ---------------------------------------------------------------------------
# Outer HTTP guard middleware
# ---------------------------------------------------------------------------
#
# Registered last on every ASGI app so it wraps the existing activity and
# request-log middleware and runs before FastAPI routes, dependencies, or
# body parsing.  It is pure ASGI (no BaseHTTPMiddleware streaming buffers)
# and does only constant-time header parsing and per-request checks.
#
# Responsibilities:
#   * Admin guard: Host/Origin/Sec-Fetch-Site must name a loopback host (plus
#     ``testserver`` for Starlette's TestClient).  A valid API_KEY bearer
#     short-circuits the browser-header checks for headless/admin tools.
#   * Public loopback guard: requests whose TCP source is loopback are only
#     accepted when Host/Origin/Sec-Fetch-Site prove same-origin loopback,
#     closing browser DNS-rebinding/CSRF against loopback-auth endpoints.
#   * Pre-body auth for protected POST endpoints so unauthenticated LAN
#     clients get the normal 401/403 before any multipart/form parsing.
#   * Per-route request body caps and idle/total read timeouts; aborting the
#     receive() wrapper stops draining the upstream body and sends one JSON
#     error from the middleware (never from inside receive()).
#   * Per-IP sliding-window limits for remote /pair/complete, /health, /ready.

_ADMIN_PATH_PREFIXES = (
    "/model/switch",
    "/pair/start",
    "/pair/session",
    "/pair/devices",
    "/pair/mode",
)
_ADMIN_GUARD_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})
_LOOPBACK_ORIGIN_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PREBODY_AUTH_PATHS = frozenset(
    {
        "/asr",
        "/v1/audio/transcriptions",
        "/client/text",
        "/client/key",
        "/client/logs",
    }
)
_GUARD_HEADER_VALUE_LIMIT = 2048


class _RequestGuardAbort(Exception):
    """Private sentinel raised when the body guard aborts a request."""


def _scope_header_values(scope: dict, name: str) -> list[str]:
    target = name.lower().encode("latin-1")
    values: list[str] = []
    try:
        for raw_key, raw_value in scope.get("headers") or []:
            try:
                if raw_key.lower() == target:
                    values.append(raw_value.decode("latin-1"))
            except Exception:
                continue
    except Exception:
        return []
    return values


def _scope_header(scope: dict, name: str) -> Optional[str]:
    values = _scope_header_values(scope, name)
    return values[-1] if values else None


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _parse_host_header(host_header: Optional[str]) -> tuple[str, int]:
    if (
        not isinstance(host_header, str)
        or not host_header
        or len(host_header) > _GUARD_HEADER_VALUE_LIMIT
        or _has_control_chars(host_header)
    ):
        raise ValueError("invalid Host header")
    parts = urlsplit("//" + host_header)
    if parts.username is not None or parts.password is not None:
        raise ValueError("userinfo in Host header")
    if parts.path or parts.query or parts.fragment:
        raise ValueError("path/query/fragment in Host header")
    hostname = parts.hostname
    if not hostname:
        raise ValueError("missing Host hostname")
    hostname = hostname.lower()
    port = parts.port  # raises ValueError for invalid/out-of-range ports
    return hostname, int(port if port is not None else 80)


def _parse_origin_header(origin_header: str) -> tuple[str, str, int]:
    if not isinstance(origin_header, str):
        raise ValueError("invalid Origin header")
    if not origin_header or not origin_header.strip():
        raise ValueError("empty Origin header")
    if len(origin_header) > _GUARD_HEADER_VALUE_LIMIT:
        raise ValueError("oversized Origin header")
    if _has_control_chars(origin_header):
        raise ValueError("control character in Origin header")
    if origin_header.strip().lower() == "null":
        raise ValueError("opaque Origin")
    parts = urlsplit(origin_header.strip())
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("unsupported Origin scheme")
    if parts.username is not None or parts.password is not None:
        raise ValueError("userinfo in Origin header")
    if parts.path or parts.query or parts.fragment:
        raise ValueError("path/query/fragment in Origin header")
    hostname = parts.hostname
    if not hostname:
        raise ValueError("missing Origin hostname")
    hostname = hostname.lower()
    if hostname not in _LOOPBACK_ORIGIN_HOSTS:
        raise ValueError("non-loopback Origin hostname")
    port = parts.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, hostname, int(port)


def _safe_loopback_origin(
    host_header: Optional[str],
    origin_header: Optional[str],
    sec_fetch_site: Optional[str],
) -> bool:
    """Return ``True`` only for an allowed loopback Host/Origin pair.

    Parses headers defensively and never raises: malformed, oversized,
    non-ASCII/control or otherwise unparseable values fail closed.
    """
    try:
        hostname, host_port = _parse_host_header(host_header)
        if hostname not in _ADMIN_GUARD_HOSTS:
            return False
        if origin_header is not None:
            _scheme, origin_host, origin_port = _parse_origin_header(origin_header)
            if origin_host not in _LOOPBACK_ORIGIN_HOSTS:
                return False
            if origin_host != hostname or origin_port != host_port:
                return False
        if sec_fetch_site is not None:
            value = sec_fetch_site.strip().lower()
            if value not in ("same-origin", "none"):
                return False
        return True
    except Exception:
        return False


def _admin_api_key_matches(authorization: Optional[str]) -> bool:
    key = _api_key
    if key is None:
        return False
    try:
        bearer = _extract_bearer(authorization)
        if bearer is None:
            return False
        return hmac.compare_digest(bearer, key)
    except Exception:
        return False


def _is_admin_path(path: str) -> bool:
    return any(path.startswith(prefix) for prefix in _ADMIN_PATH_PREFIXES)


def _body_guard_limits(method: str, path: str) -> tuple[int, float, Optional[float]]:
    """Return ``(max_body_bytes, idle_timeout, total_deadline)`` for a request."""
    upper = (method or "").upper()
    idle = float(REQUEST_GUARD_IDLE_TIMEOUT_SECONDS)
    if upper == "POST":
        if path in ("/pair/begin", "/pair/complete"):
            return (
                int(PAIR_REQUEST_MAX_BODY_BYTES),
                idle,
                float(REQUEST_GUARD_PAIR_TOTAL_TIMEOUT_SECONDS),
            )
        if path == "/client/logs":
            return (
                int(CLIENT_LOGS_MAX_BODY_BYTES),
                idle,
                float(REQUEST_GUARD_CLIENT_TOTAL_TIMEOUT_SECONDS),
            )
        if path == "/client/key":
            return (
                int(CLIENT_KEY_MAX_BODY_BYTES),
                idle,
                float(REQUEST_GUARD_CLIENT_TOTAL_TIMEOUT_SECONDS),
            )
        if path == "/client/text":
            return int(CLIENT_TEXT_MAX_BODY_BYTES), idle, None
        if path in ("/asr", "/v1/audio/transcriptions"):
            try:
                upload_cap = int(_max_upload_bytes())
            except Exception:
                upload_cap = int(MAX_UPLOAD_BYTES)
            return upload_cap + int(ASR_BODY_OVERHEAD_BYTES), idle, None
        return (
            int(DEFAULT_POST_MAX_BODY_BYTES),
            idle,
            float(REQUEST_GUARD_DEFAULT_TOTAL_TIMEOUT_SECONDS),
        )
    if upper in ("PUT", "PATCH"):
        return (
            int(DEFAULT_POST_MAX_BODY_BYTES),
            idle,
            float(REQUEST_GUARD_DEFAULT_TOTAL_TIMEOUT_SECONDS),
        )
    return int(SAFE_GET_MAX_BODY_BYTES), idle, None


def _guard_abort_response(kind: str, method: str, path: str) -> tuple[int, dict]:
    if kind == "timeout":
        return 408, {"detail": "Request timed out"}
    if (method or "").upper() == "POST" and path in ("/pair/begin", "/pair/complete"):
        return 400, {
            "detail": {
                "code": "pair_invalid_claim",
                "message": "Request body is too large",
            }
        }
    return 413, {"detail": "Request body is too large"}


def _content_length_exceeds(scope: dict, cap: int) -> bool:
    for raw_length in _scope_header_values(scope, "content-length"):
        try:
            length = int(raw_length.strip())
        except (TypeError, ValueError):
            continue
        if length > cap:
            return True
    return False


async def _send_guard_json(
    send: Callable,
    status_code: int,
    payload: dict,
    headers: Optional[list[tuple[bytes, bytes]]] = None,
) -> None:
    body = json.dumps(payload).encode("utf-8")
    response_headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if headers:
        response_headers.extend(headers)
    try:
        await send(
            {
                "type": "http.response.start",
                "status": int(status_code),
                "headers": response_headers,
            }
        )
        await send({"type": "http.response.body", "body": body})
    except Exception:
        # Client went away; nothing useful to send and no error response is
        # possible anymore.
        logger.debug("Could not send request-guard response", exc_info=True)


def _guard_headers_from_http_exception(
    exc: HTTPException,
) -> list[tuple[bytes, bytes]]:
    headers = getattr(exc, "headers", None)
    if not headers:
        return []
    out: list[tuple[bytes, bytes]] = []
    try:
        for key, value in headers.items():
            out.append(
                (
                    str(key).lower().encode("latin-1"),
                    str(value).encode("latin-1"),
                )
            )
    except Exception:
        return []
    return out


def _prune_rate_limit_buckets(
    buckets: dict[str, list[float]], cutoff: float
) -> None:
    stale = [
        key
        for key, hits in list(buckets.items())
        if not hits or hits[-1] < cutoff
    ]
    for key in stale:
        buckets.pop(key, None)


def _record_guarded_rate_limit(
    buckets: dict[str, list[float]],
    client_host: Optional[str],
    limit: int,
    window: float,
) -> Optional[int]:
    """Record one hit; return retry-after seconds when over quota, else None."""
    global _rate_limit_checks
    key = client_host or "unknown"
    now = time.time()
    cutoff = now - window
    with _middleware_rate_lock:
        _rate_limit_checks += 1
        if _rate_limit_checks >= int(_RATE_LIMIT_SWEEP_EVERY):
            _rate_limit_checks = 0
            _prune_rate_limit_buckets(buckets, cutoff)
        hits = buckets[key]
        while hits and hits[0] < cutoff:
            hits.pop(0)
        if len(hits) >= limit:
            retry_after = max(1.0, hits[0] + window - now)
            return int(retry_after) + 1
        hits.append(now)
        max_keys = int(_RATE_LIMIT_MAX_KEYS)
        if len(buckets) > max_keys:
            _prune_rate_limit_buckets(buckets, cutoff)
            while len(buckets) > max_keys:
                oldest = next(iter(buckets))
                if oldest == key:
                    try:
                        oldest = next(k for k in buckets if k != key)
                    except StopIteration:
                        break
                buckets.pop(oldest, None)
        return None


def _guarded_rate_limit_spec(
    method: str, path: str
) -> Optional[tuple[dict[str, list[float]], int, float]]:
    upper = (method or "").upper()
    window = float(PUBLIC_RATE_WINDOW_SECONDS)
    if upper == "POST" and path == "/pair/complete":
        return _pair_complete_hits, int(PAIR_COMPLETE_RATE_LIMIT), window
    if upper == "GET" and path == "/health":
        return _health_hits, int(HEALTH_RATE_LIMIT), window
    if upper == "GET" and path == "/ready":
        return _ready_hits, int(READY_RATE_LIMIT), window
    return None


class VoxNoteGuardMiddleware:
    """Pure-ASGI HTTP hardening guard (see section comment above)."""

    def __init__(self, app: Callable, mode: str = "public") -> None:
        self.app = app
        if mode not in ("public", "admin", "combined"):
            mode = "public"
        self.mode = mode

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = (scope.get("method") or "GET").upper()
        path = scope.get("path") or ""
        host_header = _scope_header(scope, "host")
        origin_header = _scope_header(scope, "origin")
        sec_fetch_site = _scope_header(scope, "sec-fetch-site")
        authorization = _scope_header(scope, "authorization")
        client = scope.get("client")
        client_host = client[0] if client else None
        is_loopback_source = bool(is_loopback_host(client_host))

        admin_guard = self.mode == "admin" or (
            self.mode == "combined" and _is_admin_path(path)
        )
        if admin_guard:
            if not _admin_api_key_matches(authorization):
                if not _safe_loopback_origin(
                    host_header, origin_header, sec_fetch_site
                ):
                    await _send_guard_json(
                        send,
                        403,
                        {
                            "detail": (
                                "Admin access is only available from the host "
                                "machine."
                            )
                        },
                    )
                    return
        elif self.mode in ("public", "combined"):
            if is_loopback_source and not _safe_loopback_origin(
                host_header, origin_header, sec_fetch_site
            ):
                await _send_guard_json(
                    send,
                    403,
                    {
                        "detail": (
                            "Loopback access is only available directly on the "
                            "host machine."
                        )
                    },
                )
                return

        rate_spec = _guarded_rate_limit_spec(method, path)
        if rate_spec is not None and not is_loopback_source:
            buckets, limit, window = rate_spec
            retry_after = _record_guarded_rate_limit(
                buckets, client_host, limit, window
            )
            if retry_after is not None:
                await _send_guard_json(
                    send,
                    429,
                    {
                        "detail": (
                            f"Too many requests. Retry in {retry_after} "
                            "seconds."
                        )
                    },
                    headers=[(b"retry-after", str(retry_after).encode("ascii"))],
                )
                return

        if method == "POST" and path in _PREBODY_AUTH_PATHS:
            try:
                principal = _authorize_request(
                    authorization, StarletteRequest(scope)
                )
            except HTTPException as exc:
                await _send_guard_json(
                    send,
                    exc.status_code,
                    {"detail": exc.detail},
                    headers=_guard_headers_from_http_exception(exc),
                )
                return
            scope.setdefault("state", {})["voxnote_principal"] = principal

        cap, idle, total = _body_guard_limits(method, path)
        if _content_length_exceeds(scope, cap):
            status, payload = _guard_abort_response("too_large", method, path)
            await _send_guard_json(send, status, payload)
            return

        await self._call_with_body_guard(
            scope, receive, send, cap, idle, total, method, path
        )

    async def _call_with_body_guard(
        self,
        scope: dict,
        receive: Callable,
        send: Callable,
        cap: int,
        idle: float,
        total: Optional[float],
        method: str,
        path: str,
    ) -> None:
        abort_state: Optional[str] = None
        response_started = False
        received = 0
        deadline: Optional[float] = None
        started = False

        async def guarded_receive() -> dict:
            nonlocal abort_state, received, deadline, started
            if abort_state is not None:
                raise _RequestGuardAbort()
            if not started:
                started = True
                if total is not None:
                    deadline = time.monotonic() + float(total)
            timeout = float(idle)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    abort_state = "timeout"
                    raise _RequestGuardAbort()
                timeout = min(timeout, remaining)
            try:
                message = await asyncio.wait_for(receive(), timeout=timeout)
            except asyncio.TimeoutError:
                abort_state = "timeout"
                raise _RequestGuardAbort()
            if abort_state is not None:
                raise _RequestGuardAbort()
            if message.get("type") == "http.request":
                body = message.get("body") or b""
                if body:
                    received += len(body)
                    if received > cap:
                        abort_state = "too_large"
                        raise _RequestGuardAbort()
            return message

        async def guarded_send(message: dict) -> None:
            nonlocal response_started
            if abort_state is not None:
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, guarded_receive, guarded_send)
        except _RequestGuardAbort:
            pass
        except Exception:
            if abort_state is None:
                raise
            logger.debug(
                "Downstream app raised while request guard aborted",
                exc_info=True,
            )

        if abort_state is not None:
            if not response_started:
                status, payload = _guard_abort_response(abort_state, method, path)
                await _send_guard_json(send, status, payload)
            return


def _block_hosted_model_switch() -> None:
    """Refuse model switches while hosted in-process with the desktop service.

    The desktop app owns the active model and would desync (config, tray,
    auto-unload bookkeeping) if a remote request silently reloaded it. Clients
    hosted in-process must transcribe using the host's current model; standalone
    (``python -m src.api_server``) callers are unaffected.
    """
    if _external_service is None:
        return
    current = _external_service.model_name
    raise HTTPException(
        status_code=409,
        detail=(
            f"Model switching is disabled while the API is hosted in-process "
            f"with the desktop app. The host is currently using '{current}'. "
            f"Switch models from the desktop tray, or transcribe using the "
            f"host's active model."
        ),
    )


def _block_hosted_model_override(
    model: Optional[str], current_model: str, *, hosted: Optional[bool] = None,
) -> None:
    if hosted is None:
        hosted = _external_service is not None
    if not hosted or not model or model == current_model:
        return
    raise HTTPException(
        status_code=409,
        detail=(
            "Per-request model override is disabled while the API is hosted "
            "from the desktop app. Select models from the host tray instead."
        ),
    )


# Client language hints that were ignored because the desktop host owns
# the language. Logged once per distinct value so a client sending the
# same language on every chunk/request does not flood the host log.
_hosted_language_hints_seen: set[str] = set()


def _note_ignored_hosted_language(language: Optional[str]) -> None:
    """Log (once per value) that a client language hint is ignored.

    While hosted in-process the desktop app owns the model's language:
    the user may switch languages between utterances, and letting a
    client pin one made the model refuse (or mis-transcribe) everything
    else. No error is returned -- older clients that always send a
    language keep working; the field is simply dropped.
    """
    if not language:
        return
    hint = str(language).strip()[:64]
    if not hint or hint in _hosted_language_hints_seen:
        return
    # Bounded: the hint is client-controlled, so an endless stream of
    # unique values must not grow this set for the process lifetime.
    if len(_hosted_language_hints_seen) >= 64:
        _hosted_language_hints_seen.clear()
    _hosted_language_hints_seen.add(hint)
    logger.info(
        "Ignoring client language hint %r: the host owns the model "
        "language (tray selection). See docs/api.md.",
        hint,
    )


def _reset_hosted_language_hints() -> None:
    """Clear the once-per-value language-hint log state (tests/shutdown)."""
    _hosted_language_hints_seen.clear()


def _transcript_language(svc, load_kwargs: dict) -> str:
    """Language to report in a transcription response.

    Prefers kwargs the request actually applied (standalone callers),
    then the loaded model's own language (hosted: the tray-owned
    language), then ``"auto"``. Never echoes a client hint that was
    ignored.
    """
    value = load_kwargs.get("language")
    if value:
        return str(value)
    language = getattr(svc, "language", None)
    if isinstance(language, str) and language:
        return language
    return "auto"


def _decode_with_ffmpeg(audio_bytes: bytes) -> tuple[np.ndarray, int]:
    """Decode arbitrary audio bytes via an ffmpeg subprocess.

    Last-resort fallback when libsndfile cannot parse the upload
    (observed 2026-09-12: Android MediaRecorder OGG/Opus chunks that
    libsndfile calls "malformed" but ffmpeg accepts). Fixed argv, no
    shell, stdin/stdout pipes only; 60s timeout. Raises on failure.

    On Windows the child is spawned with ``CREATE_NO_WINDOW``: the host
    runs under ``pythonw.exe`` (no console), so without this flag every
    chunk that needs the fallback flashes a console window on the
    user's desktop -- observed as "a terminal pops up constantly while
    streaming".
    """
    import subprocess

    ffmpeg = platform_support.ffmpeg_path()
    if ffmpeg is None:
        raise RuntimeError("ffmpeg not available for fallback decode")
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error",
                "-i", "pipe:0",
                "-ac", "1", "-ar", str(TARGET_SAMPLE_RATE),
                "-f", "f32le", "pipe:1",
            ],
            input=audio_bytes,
            capture_output=True,
            timeout=60,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("ffmpeg decode timed out") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"ffmpeg decode failed: {detail}")
    data = np.frombuffer(proc.stdout, dtype=np.float32).copy()
    if data.size == 0:
        raise RuntimeError("ffmpeg produced no audio")
    return data, TARGET_SAMPLE_RATE


def _audio_level(segments: list[np.ndarray]) -> tuple[float, float]:
    """Return ``(peak, rms)`` across the decoded segments.

    Cheap (no concatenation) and used to tell "the client sent silence"
    apart from "the model found no words in real audio" when a
    transcription comes back empty.
    """
    peak = 0.0
    weighted = 0.0
    samples = 0
    for segment in segments:
        if segment is None or segment.size == 0:
            continue
        arr = np.asarray(segment, dtype=np.float32)
        peak = max(peak, float(np.max(np.abs(arr))))
        weighted += float(np.mean(np.square(arr, dtype=np.float64))) * arr.size
        samples += int(arr.size)
    rms = (weighted / samples) ** 0.5 if samples else 0.0
    return peak, float(rms)


def _save_empty_transcript_upload(
    audio_bytes: bytes,
    filename: str,
    duration: float,
    rms: float,
    *,
    principal: Optional[str] = None,
) -> None:
    """Keep a bounded copy of an upload that produced no words.

    Mirrors :func:`_save_failed_upload` for the other silent failure
    mode: the upload decodes fine but the transcript is empty.  Without
    the audio there is no way to tell a silent microphone from a codec
    mismatch after the fact.  Newest five files, 2 MiB each.

    Only owner principals are retained (see :func:`_is_owner_principal`);
    guest audio is discarded after transcription.
    """
    if not _is_owner_principal(principal):
        return
    try:
        transcripts = Path("transcripts")
        transcripts.mkdir(parents=True, exist_ok=True)
        for old in sorted(transcripts.glob("empty_transcript_*"))[:-4]:
            try:
                old.unlink()
            except OSError:
                pass
        from datetime import datetime, timezone

        safe = "".join(
            c if c.isalnum() or c in "._-" else "_"
            for c in (filename or "audio")
        )[:40] or "audio"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        path = transcripts / f"empty_transcript_{stamp}_{safe}"
        path.write_bytes(audio_bytes[: 2 * 1024 * 1024])
        logger.info(
            "Empty transcript for %s (%.2fs, rms=%.4f); kept the upload in %s",
            filename,
            duration,
            rms,
            path,
        )
    except Exception:
        logger.debug("Could not keep the empty-transcript upload", exc_info=True)


def _save_failed_upload(
    audio_bytes: bytes,
    filename: str,
    *,
    principal: Optional[str] = None,
) -> None:
    """Persist an undecodable upload for later byte-level inspection.

    Bounded (newest 10 files, 2 MiB each) so a broken client hammering
    /asr cannot fill the disk. The saved file lets us distinguish a
    corrupt/truncated upload from a decoder gap without guessing.

    Only owner principals are retained (see :func:`_is_owner_principal`);
    guest audio is discarded.
    """
    if not _is_owner_principal(principal):
        return
    try:
        transcripts = Path("transcripts")
        transcripts.mkdir(parents=True, exist_ok=True)
        for old in sorted(transcripts.glob("failed_upload_*"))[:-9]:
            try:
                old.unlink()
            except OSError:
                pass
        from datetime import datetime, timezone

        safe = "".join(
            c if c.isalnum() or c in "._-" else "_"
            for c in (filename or "audio")
        )[:40] or "audio"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        path = transcripts / f"failed_upload_{stamp}_{safe}"
        path.write_bytes(audio_bytes[: 2 * 1024 * 1024])
        logger.info(
            "Saved undecodable upload (%d bytes) to %s",
            len(audio_bytes),
            path,
        )
    except Exception:
        logger.debug("Failed to save undecodable upload", exc_info=True)


def _resample_mono(audio: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
    """Resample without depending on a working librosa install.

    librosa is currently unimportable in this venv (Numba requires
    NumPy<=2.4, env has 2.5), which turned EVERY non-16kHz upload into
    HTTP 400. Prefer librosa when it works, else fall back to
    scipy.signal.resample_poly (exact integer ratio, no numba).
    """
    try:
        import librosa

        return np.asarray(
            librosa.resample(audio, orig_sr=orig_sr, target_sr=target_sr),
            dtype=np.float32,
        )
    except ImportError:
        logger.debug("librosa unavailable, resampling with scipy", exc_info=True)
    from math import gcd

    from scipy import signal

    divisor = gcd(int(orig_sr), int(target_sr))
    out = signal.resample_poly(
        np.asarray(audio, dtype=np.float32),
        int(target_sr) // divisor,
        int(orig_sr) // divisor,
    )
    return np.asarray(out, dtype=np.float32)


def _looks_like_mp3(audio_bytes: bytes, filename: str) -> bool:
    """True for MPEG audio (by name or by magic bytes).

    libsndfile 1.2.x does not fail on a VBR MP3 with a Xing/Info
    header -- it returns the *first frame only* (0.86 s of a 4.7 s
    recording on this machine), so the transcript would cover a fraction
    of the upload.  ffmpeg decodes the whole file, so MP3 uploads go
    through ffmpeg first.
    """
    if str(filename or "").lower().endswith((".mp3", ".mp2")):
        return True
    head = audio_bytes[:3]
    if head == b"ID3":
        return True
    return len(audio_bytes) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0


def _to_16k_mono(audio: np.ndarray, sample_rate: int) -> np.ndarray:
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    if sample_rate != TARGET_SAMPLE_RATE:
        audio = _resample_mono(audio, sample_rate, TARGET_SAMPLE_RATE)
    if audio.dtype != np.float32:
        audio = audio.astype(np.float32)
    return audio


def _audio_bytes_to_numpy(audio_bytes: bytes, filename: str = "audio") -> np.ndarray:
    if _looks_like_mp3(audio_bytes, filename) and platform_support.ffmpeg_path():
        try:
            audio, sr = _decode_with_ffmpeg(audio_bytes)
            return _to_16k_mono(audio, sr)
        except Exception:
            logger.warning(
                "ffmpeg could not decode the MP3 upload %s; falling back to libsndfile",
                filename,
                exc_info=True,
            )
    try:
        audio, sr = sf.read(io.BytesIO(audio_bytes))
    except Exception:
        logger.warning(
            "soundfile could not decode %s (%d bytes); trying ffmpeg fallback",
            filename,
            len(audio_bytes),
        )
        audio, sr = _decode_with_ffmpeg(audio_bytes)
    return _to_16k_mono(audio, sr)


def _failed_upload_bytes(
    audio_bytes: Optional[bytes], audio_path: Optional[Path]
) -> bytes:
    """First bytes of a failed upload for :func:`_save_failed_upload`.

    For a spilled file only the first 2 MiB are read, so diagnosing a
    corrupt multi-gigabyte upload cannot itself exhaust host RAM.
    """
    if audio_bytes is not None:
        return audio_bytes
    if audio_path is not None:
        try:
            with open(audio_path, "rb") as handle:
                return handle.read(2 * 1024 * 1024)
        except OSError:
            return b""
    return b""


def _decode_path_blocks(
    audio_path: Path, block_seconds: float = 300.0
) -> list[np.ndarray]:
    """Decode a spilled file in bounded blocks with libsndfile.

    Fallback for when ffmpeg is unavailable or refuses the container.
    There is deliberately **no size cap**: only one block is in memory at
    a time, so a multi-gigabyte recording decodes without exhausting RAM.
    Block boundaries are sample-exact, so joining the parts is lossless.
    """
    parts: list[np.ndarray] = []
    total = 0
    limit = int(MAX_AUDIO_SECONDS * TARGET_SAMPLE_RATE)
    with sf.SoundFile(str(audio_path)) as handle:
        source_rate = int(handle.samplerate)
        block_samples = max(1, int(block_seconds * source_rate))
        while total < limit:
            data = handle.read(block_samples, dtype="float32", always_2d=True)
            if data is None or data.shape[0] == 0:
                break
            mono = data.mean(axis=1) if data.shape[1] > 1 else data[:, 0]
            if source_rate != TARGET_SAMPLE_RATE:
                mono = _resample_mono(mono, source_rate, TARGET_SAMPLE_RATE)
            chunk = np.asarray(mono, dtype=np.float32)
            parts.append(chunk)
            total += int(chunk.shape[0])
    return parts


def _decode_file_segments(audio_path: Path) -> list[np.ndarray]:
    """Cut a spilled audio file into bounded 16 kHz mono segments.

    ffmpeg decodes once and writes ``SEGMENT_SECONDS`` WAV parts into a
    temporary directory; the parts are then loaded as float32 arrays
    whose combined size is bounded by the decoded-audio cap (≈1.4 GB at
    the 6 h default). Keeping the parts on disk means the raw upload
    never adds to that. Returns the parts in order.
    """
    import subprocess

    ffmpeg = platform_support.ffmpeg_path()
    if ffmpeg is None:
        return _decode_path_blocks(audio_path)

    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    with tempfile.TemporaryDirectory(prefix="srs_segments_") as tmpdir:
        pattern = str(Path(tmpdir) / "part_%05d.wav")
        try:
            proc = subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error",
                    "-i", str(audio_path),
                    "-vn",
                    "-ac", "1", "-ar", str(TARGET_SAMPLE_RATE),
                    # Never decode more than the enforced ceiling: the
                    # raw upload cap alone allows a compressed file to
                    # expand to many GB of PCM on disk.
                    "-t", str(MAX_AUDIO_SECONDS),
                    "-f", "segment",
                    "-segment_time", str(SEGMENT_SECONDS),
                    "-c:a", "pcm_s16le",
                    pattern,
                ],
                capture_output=True,
                timeout=FFMPEG_SEGMENT_TIMEOUT_SECONDS,
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired:
            logger.warning("ffmpeg segmenting timed out; decoding whole file")
            return _decode_path_blocks(audio_path)
        if proc.returncode != 0:
            detail = (proc.stderr or b"").decode("utf-8", errors="replace")[:200]
            logger.warning(
                "ffmpeg segmenting failed (%s); decoding whole file", detail
            )
            return _decode_path_blocks(audio_path)

        max_samples = _max_audio_seconds() * TARGET_SAMPLE_RATE
        loaded = 0
        segments: list[np.ndarray] = []
        for part in sorted(Path(tmpdir).glob("part_*.wav")):
            audio, sr = sf.read(str(part), dtype="float32")
            if audio.ndim > 1:
                audio = audio.mean(axis=1)
            if sr != TARGET_SAMPLE_RATE:
                audio = _resample_mono(audio, sr, TARGET_SAMPLE_RATE)
            if audio.dtype != np.float32:
                audio = audio.astype(np.float32)
            if not audio.size:
                continue
            # Enforce the time cap as we load rather than after: a body
            # far past the cap must not be fully decoded into RAM first.
            loaded += int(audio.shape[0])
            if loaded > max_samples:
                raise HTTPException(
                    status_code=413, detail="Uploaded audio is too long"
                )
            segments.append(audio)
        if not segments:
            raise RuntimeError("ffmpeg produced no audio segments")
        return segments


def _decode_upload_segments(
    audio_bytes: Optional[bytes],
    audio_path: Optional[Path],
    filename: str = "audio",
) -> list[np.ndarray]:
    """Decode an upload into one or more 16 kHz mono float32 segments.

    A small in-memory upload decodes exactly as before (one array). A
    spilled file is segmented by ffmpeg first so a multi-hour recording
    never materializes as a single giant array. Raises on undecodable
    input; the caller turns that into ``HTTPException(400)``.
    """
    if audio_path is not None:
        return _decode_file_segments(audio_path)
    if audio_bytes is None:
        raise HTTPException(status_code=400, detail="No audio data")
    return [_audio_bytes_to_numpy(audio_bytes, filename)]


def _build_load_kwargs(model_name: str, language: Optional[str]) -> dict:
    kwargs = {}
    info = MODEL_LANGUAGE_INFO.get(model_name, {})
    lang_type = info.get("type", "auto_detect")

    if lang_type == "english_only":
        pass
    elif lang_type == "requires_language":
        supported = info.get("languages", {})
        if language and language in supported:
            kwargs["language"] = language
        elif language and language not in supported:
            raise HTTPException(
                status_code=400,
                detail=f"Language '{language}' not supported by {model_name}. "
                f"Supported: {', '.join(supported.keys())}",
            )
        else:
            default = "en"
            kwargs["language"] = default
    return kwargs


def _max_upload_bytes() -> int:
    """Effective raw-upload cap in bytes.

    ``api_host.max_upload_mb`` overrides the built-in ceiling; an unset
    or non-positive value falls back to :data:`MAX_UPLOAD_BYTES` (2 GiB).
    """
    try:
        megabytes = int(getattr(config.api_host, "max_upload_mb", 0) or 0)
    except (TypeError, ValueError):
        megabytes = 0
    return megabytes * 1024 * 1024 if megabytes > 0 else MAX_UPLOAD_BYTES


def _max_audio_seconds() -> int:
    """Effective decoded-audio cap in seconds.

    ``api_host.max_audio_minutes`` overrides the built-in ceiling; an
    unset or non-positive value falls back to :data:`MAX_AUDIO_SECONDS`
    (6 h).
    """
    try:
        minutes = int(getattr(config.api_host, "max_audio_minutes", 0) or 0)
    except (TypeError, ValueError):
        minutes = 0
    return minutes * 60 if minutes > 0 else MAX_AUDIO_SECONDS


def _upload_suffix(filename: Optional[str]) -> str:
    """Best-effort file extension for a spilled upload's temp file."""
    suffix = Path(filename or "").suffix
    if len(suffix) > 10 or not suffix[1:].isalnum():
        return ".audio"
    return suffix.lower()


def _remove_file(path: Path) -> None:
    """Delete a spilled upload, ignoring races and lock errors."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logger.debug("Failed to remove temp upload %s", path, exc_info=True)


async def _read_upload_capped(
    file: UploadFile,
) -> tuple[Optional[bytes], Optional[Path]]:
    """Read an UploadFile, spilling to disk once it passes the threshold.

    Returns ``(bytes, None)`` for a small upload, or ``(None, Path)`` when
    the body was streamed to a temp file. The CALLER owns that file and
    must delete it (see :func:`_remove_file`).

    Memory stays bounded by :data:`SPILL_THRESHOLD_BYTES` regardless of
    upload size; the raw-size cap only protects the host's disk. Uses
    ``Content-Length`` for an early reject when the header is present and
    honest, and falls back to a chunked accumulation cap otherwise.
    Raises ``HTTPException(413)`` when the cap is exceeded and
    ``HTTPException(400)`` for an empty body.
    """
    max_bytes = _max_upload_bytes()

    content_length: Optional[int] = None
    try:
        raw_length = file.headers.get("content-length") if file.headers else None
        if raw_length is not None:
            content_length = int(raw_length)
    except (TypeError, ValueError):
        content_length = None
    if content_length is not None and content_length > max_bytes:
        raise HTTPException(status_code=413, detail="Upload too large")

    buffered = bytearray()
    spill_file = None
    spill_path: Optional[Path] = None
    total = 0
    suffix = _upload_suffix(file.filename)
    try:
        while True:
            chunk = await file.read(UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(status_code=413, detail="Upload too large")
            if spill_file is None:
                buffered.extend(chunk)
                if len(buffered) > SPILL_THRESHOLD_BYTES:
                    # Crossed the in-memory bound: flush what we have and
                    # keep streaming straight to disk from here on.
                    spill_file = tempfile.NamedTemporaryFile(
                        mode="wb", delete=False, suffix=suffix
                    )
                    spill_path = Path(spill_file.name)
                    spill_file.write(bytes(buffered))
                    buffered = bytearray()
            else:
                spill_file.write(chunk)
    except BaseException:
        # Never leak the temp file when the read fails mid-stream (cap
        # exceeded, client abort, ...): the caller never receives it.
        if spill_file is not None:
            try:
                spill_file.close()
            except OSError:
                pass
        if spill_path is not None:
            _remove_file(spill_path)
        raise

    if spill_file is not None:
        spill_file.close()
        return None, spill_path
    if not buffered:
        raise HTTPException(status_code=400, detail="No audio data")
    return bytes(buffered), None


def _enforce_audio_seconds(duration: float) -> None:
    """Reject a decoded recording longer than the effective time cap."""
    if duration > _max_audio_seconds():
        raise HTTPException(
            status_code=413,
            detail="Uploaded audio is too long",
        )


def _enforce_audio_duration(audio: np.ndarray) -> None:
    _enforce_audio_seconds(len(audio) / float(TARGET_SAMPLE_RATE))


class ModelInfo(BaseModel):
    name: str
    type: str
    languages: dict
    description: str
    is_loaded: bool = False


class ModelSwitchRequest(BaseModel):
    model: str
    language: Optional[str] = None
    device: str = "auto"


class HealthResponse(BaseModel):
    status: str
    model: str
    model_loaded: bool
    available_models: list[str]
    # Stable host identity fingerprint (lowercase hex SHA-256 of cert SPKI).
    host_id: str = ""
    # Non-loopback IPv4 addresses of this host (LAN, Tailscale,
    # WireGuard, ...). Lets a paired client learn every path to this
    # host from a single /health response so it can fail over when
    # e.g. the WLAN roams but Tailscale stays up. Empty when the
    # lookup fails; clients must treat it as a hint, not truth.
    addresses: list[str] = []
    model_ready: bool = False
    preview_supported: bool = True
    text_delivery_supported: bool = True
    # Host permission for remote typing (output=host / /client/text).
    # Clients must treat a missing/false value as "not allowed".
    remote_output_allowed: bool = False
    # Effective upload/decoded-audio safety caps after applying
    # api_host.max_upload_mb / api_host.max_audio_minutes overrides.
    max_upload_bytes: int = MAX_UPLOAD_BYTES
    max_audio_seconds: int = MAX_AUDIO_SECONDS
    inference: dict = {}
    queue: dict = {}


class PairStartRequest(BaseModel):
    name_hint: Optional[str] = None
    role: Optional[str] = None


class PairStartResponse(BaseModel):
    session_id: str
    pin: str
    expires_at: float
    expires_in: int
    max_attempts: int
    role: str = "guest"


class PairModeRequest(BaseModel):
    enabled: bool
    ttl_seconds: Optional[int] = None
    allow_owner: Optional[bool] = None


class PairModeResponse(BaseModel):
    enabled: bool
    expires_at: Optional[float] = None
    expires_in: Optional[int] = None
    indefinite: bool
    pending_requests: int
    allow_owner: bool


class PairCompleteRequest(BaseModel):
    session_id: Optional[str] = None
    pin: str
    device_name: str


class PairCompleteResponse(BaseModel):
    device_id: str
    token: str
    name: str
    role: str = "guest"
    host_id: str = ""


class PairedDeviceInfo(BaseModel):
    device_id: str
    name: str
    role: str = "guest"
    platform: str = ""
    paired_at: float
    last_used: Optional[float] = None
    confirmed_at: Optional[float] = None
    revoked: bool
    revoked_at: Optional[float] = None
    allow_remote_host_output: bool = False


class PairedDeviceRemoteOutputRequest(BaseModel):
    allow_remote_host_output: bool


def _make_lifespan(app_obj: FastAPI):
    """Return a FastAPI ``lifespan`` context manager for ``app_obj``.

    Logging is initialized on startup.  On shutdown, only the locally-
    constructed service is torn down; when an external service is injected
    by :mod:`src.host.HostedApiServer` the desktop app owns its lifecycle
    and must not be shut down from here.
    """
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _lifespan(_app):
        logging.basicConfig(
            level=getattr(logging, config.app.log_level, logging.INFO),
            format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        )
        logger.info(
            "%s starting up, default model: %s",
            app_obj.title,
            config.model.active,
        )
        try:
            yield
        finally:
            global service
            if service is not None and _external_service is None and not _hosted_service_required:
                service.shutdown(unload=False)
                service = None
            logger.info("%s shut down", app_obj.title)

    return _lifespan


# Wire the modern lifespan handler onto each ASGI app.  ``@app.on_event``
# was deprecated in FastAPI 0.106; the lifespan context manager is the
# supported replacement.
public_app.router.lifespan_context = _make_lifespan(public_app)
admin_app.router.lifespan_context = _make_lifespan(admin_app)
app.router.lifespan_context = _make_lifespan(app)

# ---------------------------------------------------------------------------
# Routers
# ---------------------------------------------------------------------------

public_router = APIRouter()
admin_router = APIRouter()


def _mount_routers() -> None:
    """Attach the public and admin routers to their target ASGI apps.

    Deferred until all decorator-based route registrations have run; the
    routers themselves are populated by the decorators further down this
    module, so we have to wait until the module body finishes before
    mounting them.
    """
    public_app.include_router(public_router)
    admin_app.include_router(admin_router)
    # Combined ``app`` mounts both routers so legacy callers (TestClient,
    # ``uvicorn src.api_server:app``) keep working.
    app.include_router(public_router)
    app.include_router(admin_router)


# ---------------------------------------------------------------------------
# Public surface
# ---------------------------------------------------------------------------

@public_router.get("/health", response_model=HealthResponse)
async def health(http_request: Request):
    svc = _get_service()
    inference = getattr(svc, "inference_status", None)
    if not isinstance(inference, dict):
        inference = {"ready": bool(svc.is_model_loaded)}
    queue_status = _asr_jobs.snapshot()
    # Health is public, but the remote-output capability is per-device
    # when the caller presents a paired token (master switch AND device
    # approval). No-bearer callers see remote_output_allowed=False;
    # invalid/revoked bearer tokens get 401.
    allowed = _health_remote_output_allowed(http_request)
    return HealthResponse(
        status="ok",
        model=svc.model_name,
        model_loaded=svc.is_model_loaded,
        available_models=svc.available_models,
        host_id=get_host_identity().host_id,
        addresses=_health_addresses_cached(),
        model_ready=bool(inference.get("ready")) and queue_status["accepting"],
        preview_supported=True,
        text_delivery_supported=allowed,
        remote_output_allowed=allowed,
        max_upload_bytes=_max_upload_bytes(),
        max_audio_seconds=_max_audio_seconds(),
        inference=inference,
        queue=queue_status,
    )


@public_router.get("/ready")
async def readiness(http_request: Request):
    payload = await health(http_request)
    return JSONResponse(
        content=payload.model_dump(), status_code=200 if payload.model_ready else 503,
    )


def _local_lan_ips() -> list[str]:
    """Best-effort list of this host's non-loopback IPv4 addresses.

    Mirrors the tray bind-picker logic (LAN + VPN interfaces, no
    loopback/link-local). Never raises: on failure the client simply
    gets no failover hints.
    """
    import socket

    found: list[str] = []
    try:
        import psutil

        virtual_markers = (
            "vethernet",
            "hyper-v",
            "wsl",
            "docker",
            "virtualbox",
            "vmware",
            "loopback",
            "default switch",
            "npcap",
            "tap-",
            "bluetooth",
            "vpn",
            "wgpia",
            "wireguard",
        )
        for name, addrs in psutil.net_if_addrs().items():
            if any(marker in name.lower() for marker in virtual_markers):
                continue
            for addr in addrs:
                if addr.family != socket.AF_INET:
                    continue
                ip = str(addr.address or "")
                if (
                    not ip
                    or ip.startswith("127.")
                    or ip == "0.0.0.0"
                    or ip.startswith("169.254.")
                ):
                    continue
                if ip not in found:
                    found.append(ip)
        if found:
            return found
    except Exception:
        logger.debug(
            "psutil host address enumeration failed; falling back",
            exc_info=True,
        )

    try:
        _, _, ipaddrlist = socket.gethostbyname_ex(socket.gethostname())
        for ip in ipaddrlist:
            if not isinstance(ip, str):
                continue
            if ip.startswith("127.") or ip == "0.0.0.0":
                continue
            if ip.startswith("169.254."):
                continue
            if ip not in found:
                found.append(ip)
    except Exception:
        logger.debug("Host address enumeration failed", exc_info=True)
    return found


# The LAN address enumeration can be mildly expensive (psutil interface walk
# plus a hostname lookup) and /health is polled often. Cache only the
# ``addresses`` hint for a short TTL; the rest of the health payload
# (remote_output_allowed / text_delivery_supported / bearer 401 semantics)
# stays per-request. Tests monkeypatch ``_local_lan_ips`` and rely on the
# conftest cache reset between tests.
HEALTH_ADDRESSES_CACHE_TTL_SECONDS: float = 30.0
_health_addresses_lock = threading.Lock()
_health_addresses_cache: Optional[tuple[float, list[str]]] = None


def _clear_health_addresses_cache() -> None:
    global _health_addresses_cache
    with _health_addresses_lock:
        _health_addresses_cache = None


def _health_addresses_cached() -> list[str]:
    global _health_addresses_cache
    try:
        ttl = float(HEALTH_ADDRESSES_CACHE_TTL_SECONDS)
    except (TypeError, ValueError):
        ttl = 30.0
    now = time.monotonic()
    with _health_addresses_lock:
        cached = _health_addresses_cache
        if cached is not None and (now - cached[0]) < ttl:
            return list(cached[1])
        try:
            addresses = list(_local_lan_ips())
        except Exception:
            addresses = []
        _health_addresses_cache = (now, list(addresses))
        return list(addresses)


@admin_router.post("/model/switch")
async def switch_model(
    request: ModelSwitchRequest,
    http_request: Request,
    authorization: Optional[str] = Header(None),
):
    client_host = (
        http_request.client.host if http_request and http_request.client else None
    )
    if not _is_admin_request(authorization, client_host):
        raise HTTPException(
            status_code=403,
            detail="Admin access required. Present the API_KEY or call from the host.",
        )
    _block_hosted_model_switch()
    svc = _get_service()
    if request.model not in svc.available_models:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown model: {request.model}. Available: {svc.available_models}",
        )
    load_kwargs = _build_load_kwargs(request.model, request.language)
    svc.switch_model(request.model, request.device, **load_kwargs)
    config.model.active = request.model
    try:
        (Path(__file__).parent.parent / ".selected_model").write_text(
            request.model, encoding="utf-8"
        )
    except Exception:
        pass
    return {
        "status": "ok",
        "model": request.model,
        "language": load_kwargs.get("language", "auto"),
    }


def _header_truthy(value: Optional[str]) -> bool:
    """True for the conventional opt-in header values ("on", "1", ...)."""
    if not isinstance(value, str):
        return False
    return value.strip().lower() in {"1", "true", "on", "yes"}


def _apply_api_text_filters(text: str) -> str:
    """Run filters for client opt-in or desktop-configured host paste.

    All registered filters run, independent of the host's own
    user_prefs when the client explicitly asks for cleaned text. Host-targeted
    output also opts in when its desktop filler-filter checkbox is enabled. The
    filler filter's "er" exclusion (German pronoun) applies here too.
    """
    if not text:
        return text
    try:
        from src.text_filters import apply_text_filters, registered_filter_labels

        return apply_text_filters(text, enabled_filters=registered_filter_labels())
    except Exception:
        logger.exception("API text filter pipeline failed; returning raw transcript")
        return text


def _host_filler_filter_enabled() -> bool:
    """Desktop host preferences also govern text pasted on that desktop."""
    try:
        from src.user_prefs import load_user_prefs

        return bool(load_user_prefs().filter_filler_uh)
    except Exception:
        logger.exception("Could not load desktop host text-filter preference")
        return False


def _transcribe_segments(svc, segments: list[np.ndarray]) -> str:
    """Transcribe each decoded segment and join them into one transcript.

    A long recording becomes several inference passes; joining with
    ``join_transcript_chunks`` uses the same punctuation-aware spacing as
    streaming paste, so the caller still sees one paste and one
    transcript.
    """
    parts: list[str] = []
    for segment in segments:
        if segment.size == 0:
            continue
        parts.append(svc.transcribe(segment))
    if len(parts) > 1:
        from src.text_filters import join_transcript_chunks

        return join_transcript_chunks(parts)
    return parts[0] if parts else ""


def _is_degraded_inference(processing_time: float, total_duration: float) -> bool:
    """True when inference is far slower than the audio length allows.

    A three-hour recording legitimately needs minutes of GPU time
    (~27x realtime measured), so an absolute threshold would cry wolf on
    every long file.  The comparison is against the *realtime rate*:
    only a ratio far worse than normal counts as degradation.
    """
    if processing_time <= 5.0:
        return False
    return processing_time > total_duration / DEGRADED_REALTIME_FACTOR


def _probe_upload_seconds(
    audio_bytes: Optional[bytes], audio_path: Optional[Path]
) -> float:
    """Best-effort media length before decoding; 0 when unknown.

    Only large spilled uploads are probed: decoding a normal dictation
    chunk is far quicker than the base HTTP wait, so an extra ffprobe
    subprocess there would only add latency. A multi-hour upload can take
    longer than the base wait just to decode/segment, so publishing the
    container duration up front lets the waiter apply the length-derived
    budget; the exact decoded length replaces it afterwards.
    """
    try:
        if audio_path is None:
            # In-memory uploads are capped at 8 MiB (spill threshold).
            return 0.0
        if audio_path.stat().st_size < _PROBE_MIN_BYTES:
            return 0.0
        from src.audio.decode import probe_duration_seconds

        return float(probe_duration_seconds(str(audio_path)) or 0.0)
    except Exception:
        logger.debug("Could not probe the upload duration", exc_info=True)
    return 0.0


def _process_asr_request(
    audio_bytes: Optional[bytes],
    filename: str,
    language: Optional[str],
    model: Optional[str],
    client_host: Optional[str],
    output_destination: Optional[str],
    run_text_filters: bool,
    audio_path: Optional[Path] = None,
    delivery_guard: Optional[Callable[[], bool]] = None,
    service_snapshot: Optional[TranscriptionService] = None,
    hosted: Optional[bool] = None,
    preview: bool = False,
    audio_duration_callback: Optional[Callable[[float], None]] = None,
    request_id: Optional[str] = None,
    principal: Optional[str] = None,
) -> dict:
    """Run the whole /asr pipeline for one upload.

    ``audio_bytes`` is the in-memory body for small uploads; for large
    ones it is ``None`` and ``audio_path`` points at the spilled temp
    file. Either way decoding yields bounded segments (see
    :func:`_decode_upload_segments`) that are transcribed in turn and
    joined into a single transcript.

    ``client_host`` is the paste/history continuity key (normally from
    :func:`_continuity_key`), not necessarily a raw source IP: paired
    devices keep their identity across LAN/VPN address changes and admin
    principals normalize to one bucket.

    Executed in the bounded API job worker so a slow model
    load or inference never blocks the event loop: /health and pairing
    keep answering while a multi-minute first transcription warms up,
    and the accept loop cannot collapse under long requests.
    """
    decoding_started = time.monotonic()
    if audio_duration_callback is not None:
        # Decoding a multi-hour upload can outlast the base wait; publish
        # the container length first so the waiter does not answer 503 at
        # 25 s while the job is still reading the file.
        hinted = _probe_upload_seconds(audio_bytes, audio_path)
        if hinted > 0:
            try:
                audio_duration_callback(float(hinted))
            except Exception:
                logger.debug("Could not publish the duration hint", exc_info=True)
    try:
        segments = _decode_upload_segments(
            audio_bytes, audio_path, filename or "audio"
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Invalid audio upload")
        logger.debug("Invalid audio details: %s", e)
        _save_failed_upload(
            _failed_upload_bytes(audio_bytes, audio_path),
            filename or "audio",
            principal=principal,
        )
        raise HTTPException(status_code=400, detail="Invalid audio data")

    total_duration = (
        sum(int(seg.shape[0]) for seg in segments) / float(TARGET_SAMPLE_RATE)
    )
    peak, rms = _audio_level(segments)
    _enforce_audio_seconds(total_duration)
    if preview and total_duration > 8.1:
        raise HTTPException(status_code=413, detail="Preview audio is limited to 8 seconds")

    # The level distinguishes the two ways an upload can transcribe to
    # nothing: the client sent silence (rms ~0), or it sent audio the
    # model could not turn into words.
    logger.info(
        "ASR audio decoded: duration=%.3fs elapsed=%.3fs peak=%.4f rms=%.4f",
        total_duration, time.monotonic() - decoding_started, peak, rms,
    )
    if audio_duration_callback is not None:
        # Tell the waiting HTTP request how long this job will need.
        try:
            audio_duration_callback(float(total_duration))
        except Exception:
            logger.debug("Could not publish the audio duration", exc_info=True)

    svc = service_snapshot if service_snapshot is not None else _get_service()
    if hosted is None:
        hosted = _external_service is not None
    if getattr(svc, "is_stopping", False) is True:
        raise _asr_retry_later("host_stopping", "Host is stopping; retry this recording later")
    _block_hosted_model_override(model, svc.model_name, hosted=hosted)

    if preview:
        # Optional previews must never load/switch, including language hints.
        load_kwargs = {}
    elif hosted:
        # Hosted in-process: the desktop app owns BOTH the model and its
        # language. Client-sent language hints are deliberately ignored
        # -- the user switches languages between utterances, and pinning
        # the model to whatever a client last sent made it refuse (or
        # mis-transcribe) everything else. The tray selection wins; no
        # switch_model call means no unload/reload churn per request.
        _note_ignored_hosted_language(language)
        load_kwargs = {}
    elif model and model != svc.model_name:
        if model not in svc.available_models:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown model: {model}. Available: {svc.available_models}",
            )
        load_kwargs = _build_load_kwargs(model, language)
        svc.switch_model(model, config.model.device, **load_kwargs)
    else:
        load_kwargs = _build_load_kwargs(svc.model_name, language)
        if load_kwargs:
            svc.switch_model(svc.model_name, config.model.device, **load_kwargs)

    if (
        not preview
        and _is_owner_principal(principal)
        and (audio_bytes is not None or audio_path is not None)
    ):
        # Owner valid non-preview uploads are archived (best-effort)
        # using the actually loaded model. Guest uploads are never
        # archived. For spilled uploads this must run before the owning
        # job removes ``audio_path`` in its finally.
        try:
            archive_kwargs = {
                "filename": filename,
                "source": "remote",
                "model": svc.model_name,
                "request_id": request_id,
            }
            if audio_bytes is not None:
                recording_archive.archive_upload(
                    original_bytes=audio_bytes, **archive_kwargs
                )
            else:
                recording_archive.archive_upload(
                    original_path=audio_path, **archive_kwargs
                )
            prune = getattr(
                recording_archive, "prune_archive_if_enabled", None
            )
            if callable(prune):
                prune()
        except Exception:
            logger.warning("Could not archive remote upload", exc_info=True)

    start = time.monotonic()
    try:
        if preview:
            text = svc.try_transcribe_preview(np.concatenate(segments))
            if text is None:
                raise _asr_retry_later("preview_busy", "Preview skipped: model busy or not ready")
        else:
            text = _transcribe_segments(svc, segments)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Transcription failed")
        raise HTTPException(
            status_code=500,
            detail=f"Transcription failed: {type(exc).__name__}: {exc}",
        )
    processing_time = time.monotonic() - start

    # Long-uptime degradation sentinel: inference that normally takes
    # ~300ms stretching into minutes (observed after 4 days of host
    # uptime: a 7s chunk took 74s, starving the event loop until socket
    # accepts failed). Surface it loudly so a restart is an informed
    # decision instead of a mystery. (The event loop itself no longer
    # starves -- this whole pipeline runs in a worker thread.)
    #
    # A long recording legitimately takes minutes (3 h of audio = ~400 s
    # of GPU time), so the sentinel compares against the *realtime rate*
    # instead of the absolute time: only a ratio far worse than normal
    # counts as degradation.
    if _is_degraded_inference(processing_time, total_duration):
        logger.warning(
            "Slow /asr transcription: %.1fs (%d chars from %.1fs audio, "
            "model=%s) -- host inference is degraded; consider restarting "
            "the host app",
            processing_time,
            len(text),
            total_duration,
            svc.model_name,
        )

    if text and (run_text_filters or (
        (output_destination or "").strip().lower() == HOST_OUTPUT_DESTINATION
        and _host_filler_filter_enabled()
    )):
        text = _apply_api_text_filters(text)

    if not text and not preview and total_duration >= 0.5:
        _save_empty_transcript_upload(
            _failed_upload_bytes(audio_bytes, audio_path),
            filename or "audio",
            total_duration,
            rms,
            principal=principal,
        )

    destination = (output_destination or "").strip().lower()
    if not preview and destination == HOST_OUTPUT_DESTINATION:
        if (
            (delivery_guard is None or delivery_guard())
            and getattr(svc, "is_stopping", False) is not True
        ):
            _paste_on_host(text, svc.model_name, client_host=client_host)

    return {
        "text": text,
        "language": _transcript_language(svc, load_kwargs),
        "model": svc.model_name,
        "duration": total_duration,
        "processing_time": round(processing_time, 3),
    }


def _asr_retry_later(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=503, detail={"code": code, "message": message},
        headers={"Retry-After": "2"},
    )


JOB_CANCELLED_DETAIL = {
    "code": "job_cancelled",
    "message": "Job was cancelled by the client.",
}


def _job_cancelled_error() -> HTTPException:
    return HTTPException(status_code=409, detail=dict(JOB_CANCELLED_DETAIL))


def _job_error_payload(error: Optional[HTTPException]) -> dict:
    """Normalize an HTTPException into the job-status error shape."""
    if error is None:
        return {"code": "job_failed", "message": "Job failed."}
    detail = getattr(error, "detail", None)
    if isinstance(detail, dict):
        code = detail.get("code") or "job_failed"
        message = detail.get("message") or detail.get("detail") or "Job failed."
        return {"code": str(code), "message": str(message)}
    status_code = getattr(error, "status_code", 500)
    code = "job_failed" if status_code == 500 else f"http_{status_code}"
    return {
        "code": code,
        "message": str(detail if detail is not None else "Job failed."),
    }


def _job_error_is_cancelled(error: Optional[HTTPException]) -> bool:
    if error is None:
        return False
    detail = getattr(error, "detail", None)
    return isinstance(detail, dict) and detail.get("code") == "job_cancelled"


def _record_job_tombstone(
    entry: _AsrDedupeEntry,
    error: Optional[HTTPException] = None,
    *,
    status: Optional[str] = None,
) -> None:
    """Best-effort terminal status retention for explicit-id jobs."""
    rid = getattr(entry, "request_id", None)
    if not rid:
        return
    try:
        if status is None:
            status = "cancelled" if _job_error_is_cancelled(error) else "failed"
        payload: dict = {"status": status}
        if error is not None:
            payload["error"] = _job_error_payload(error)
        elif status == "cancelled":
            payload["error"] = dict(JOB_CANCELLED_DETAIL)
        _asr_dedupe.record_tombstone(
            getattr(entry, "principal", None),
            rid,
            getattr(entry, "variant", None) or "",
            payload,
        )
    except Exception:
        logger.debug("Could not record ASR job tombstone", exc_info=True)


def _finished_entry_job_state(
    entry: _AsrDedupeEntry, future: Optional[Future] = None
) -> dict:
    if entry.payload is not None:
        return {"status": "done", "payload": dict(entry.payload)}
    error = entry.error
    if error is not None:
        payload = _job_error_payload(error)
        if payload["code"] == "job_cancelled":
            return {"status": "cancelled", "error": payload}
        return {"status": "failed", "error": payload}
    if future is not None:
        try:
            if future.cancelled():
                return {"status": "cancelled", "error": dict(JOB_CANCELLED_DETAIL)}
        except Exception:
            logger.debug("Could not inspect cancelled ASR future", exc_info=True)
    return {"status": "failed", "error": {"code": "job_failed", "message": "Job failed."}}


def _resolve_entry_job_state(entry: _AsrDedupeEntry) -> dict:
    """Resolve one dedupe entry's public job status without blocking."""
    future = getattr(entry, "queue_future", None)
    if entry.event.is_set():
        return _finished_entry_job_state(entry, future)
    if future is None:
        # Claimed but not submitted yet (or cancel requested pre-submit).
        return {"status": "queued"}
    try:
        if future.cancelled():
            return _finished_entry_job_state(entry, future)
        if future.running():
            return {"status": "running"}
        if future.done():
            return _finished_entry_job_state(entry, future)
    except Exception:
        logger.debug("Could not inspect ASR job future", exc_info=True)
    return {"status": "queued"}


_JOB_STATUS_PRIORITY = {
    "running": 5,
    "queued": 4,
    "done": 3,
    "failed": 2,
    "cancelled": 1,
}


def _pick_job_state(states: list[dict]) -> dict:
    return max(states, key=lambda state: _JOB_STATUS_PRIORITY.get(state.get("status"), 0))


async def _queued_asr_request(
    http_request: Request, file: UploadFile, language: Optional[str],
    model: Optional[str], authorization: Optional[str],
    output_destination: Optional[str], request_id: Optional[str],
    text_filters: Optional[str], *, variant: str = "asr",
    preview: bool = False,
) -> dict:
    principal = _authorize_request(authorization, http_request)
    if preview:
        output_destination = None  # display-only, even if caller asks for host
    if (
        not preview
        and (output_destination or "").strip().lower()
        == HOST_OUTPUT_DESTINATION
        and not _principal_allows_remote_output(principal)
    ):
        raise _remote_output_disabled_error()
    if not _asr_jobs.snapshot()["accepting"]:
        raise _asr_retry_later("host_stopping", "Host is stopping; retain the recording and retry later")
    client_ip = http_request.client.host if http_request.client else None
    continuity = _continuity_key(principal, client_ip)
    audio_bytes, audio_path = await _read_upload_capped(file)
    submitted = False
    # Track the claim so an unexpected exception between claim and submit
    # cannot leave an entry "active" forever (128 of those would wedge the
    # bounded cache with "Host ASR cache is busy").
    dedupe_key: Optional[str] = None
    dedupe_entry = None
    dedupe_first = False
    try:
        if preview and (len(audio_bytes) if audio_bytes is not None else audio_path.stat().st_size) > 512 * 1024:
            raise HTTPException(status_code=413, detail="Preview uploads are limited to 512 KiB")
        run_text_filters = _header_truthy(text_filters)
        key, ttl = await run_in_threadpool(
            _asr_dedupe.make_key, principal or client_ip,
            output_destination, request_id,
            audio_bytes if audio_bytes is not None else audio_path,
            variant=(
                f"{variant}|{'filters' if run_text_filters else ''}"
                + ("|preview" if preview else "")
                + f"|model={model or ''}"
                + f"|lang={(language or '').strip().lower()}"
            ),
        )
        entry, is_first = _asr_dedupe.claim(key, ttl)
        dedupe_key, dedupe_entry, dedupe_first = key, entry, is_first
        rid = (request_id or "").strip()[:128] or None
        entry.principal = principal or client_ip or "unknown"
        entry.request_id = rid
        entry.variant = variant
        if is_first:
            try:
                svc = _get_service()
            except HTTPException as error:
                _asr_dedupe.fail(key, entry, error)
                _record_job_tombstone(entry, error)
                raise
            hosted = _external_service is not None or _hosted_service_required
            if getattr(svc, "is_stopping", False) is True:
                error = _asr_retry_later("host_stopping", "Host is stopping; retry later")
                _asr_dedupe.fail(key, entry, error)
                _record_job_tombstone(entry, error)
                raise error
            status = getattr(svc, "inference_status", None)
            if _external_service is not None and (
                not svc.is_model_loaded
                or (isinstance(status, dict) and not status.get("ready"))
            ):
                error = _asr_retry_later(
                    "model_not_ready", "Host model is loading, warming up or stalled",
                )
                _asr_dedupe.fail(key, entry, error)
                _record_job_tombstone(entry, error)
                raise error

            accepted_at = time.monotonic()

            def owned_job() -> None:
                try:
                    if not _asr_dedupe.owns(key, entry):
                        raise _asr_retry_later("job_invalidated", "Retry this recording")
                    logger.info(
                        "ASR job started: id=%s queue_wait=%.3fs",
                        entry.job_id, time.monotonic() - accepted_at,
                    )
                    payload = _process_asr_request(
                        audio_bytes, file.filename or "audio", language, model,
                        continuity, output_destination, run_text_filters,
                        audio_path=audio_path,
                        delivery_guard=lambda: _asr_dedupe.owns(key, entry),
                        service_snapshot=svc, hosted=hosted,
                        preview=preview,
                        audio_duration_callback=(
                            lambda seconds: setattr(
                                entry, "audio_seconds", float(seconds)
                            )
                        ),
                        request_id=request_id,
                        principal=principal,
                    )
                    _asr_dedupe.finish(key, entry, payload)
                    logger.info("ASR job finished: id=%s", entry.job_id)
                except BaseException as exc:
                    error = (
                        _asr_retry_later("host_stopping", "Host is stopping; retry this recording later")
                        if getattr(svc, "is_stopping", False) is True else
                        exc if isinstance(exc, HTTPException) else HTTPException(
                            status_code=500, detail="Transcription failed",
                        )
                    )
                    _asr_dedupe.fail(key, entry, error)
                    _record_job_tombstone(entry, error)
                    logger.warning("ASR job failed: id=%s type=%s", entry.job_id, type(exc).__name__)
                finally:
                    if audio_path is not None:
                        _remove_file(audio_path)

            def cancel_waiting_job() -> None:
                if entry.cancel_requested.is_set():
                    error = _job_cancelled_error()
                    _asr_dedupe.fail(key, entry, error)
                    _record_job_tombstone(entry, error, status="cancelled")
                    if audio_path is not None:
                        _remove_file(audio_path)
                    logger.info("ASR queued job cancelled by client: id=%s", entry.job_id)
                    return
                error = _asr_retry_later(
                    "host_stopping", "Waiting job stopped for process exit; retain audio and retry later",
                )
                _asr_dedupe.fail(key, entry, error)
                _record_job_tombstone(entry, error, status="failed")
                if audio_path is not None:
                    _remove_file(audio_path)
                logger.info("ASR queued job cancelled before inference: id=%s", entry.job_id)

            try:
                future = _asr_jobs.submit(
                    principal or client_ip or "unknown", owned_job,
                    max_jobs=1 if preview else config.api_host.max_pending_jobs,
                    max_jobs_per_client=1 if preview else config.api_host.max_pending_jobs_per_client,
                    on_cancel=cancel_waiting_job,
                )
                submitted = True
                entry.queue_future = future
                # Cancel may have arrived while the claim existed but before
                # submit returned; honor it now, outside queue/dedupe locks
                # and off the event loop (future.cancel runs callbacks).
                if entry.cancel_requested.is_set():
                    cancelled = await run_in_threadpool(future.cancel)
                    if not cancelled and not future.cancelled():
                        entry.cancel_requested.clear()
            except (AsrQueueFull, RuntimeError) as exc:
                error = _asr_retry_later("host_stopping" if isinstance(exc, AsrQueueStopped) else "queue_full", str(exc))
                _asr_dedupe.fail(key, entry, error)
                _record_job_tombstone(entry, error)
                raise error
        else:
            logger.info("ASR retry attached to existing job: id=%s", entry.job_id)

        # HTTP cancellation ends only this wait, not the accepted job. Waiting
        # retries do not occupy an AnyIO/model worker or hold decoded arrays.
        #
        # The budget grows with the audio length once the job has decoded
        # it: a three-hour recording needs minutes of GPU time, and a
        # fixed 25 s wait answered "still processing" over and over while
        # the client re-uploaded the whole file.  The job keeps running
        # either way; only the waiter's patience changes.
        deadline = time.monotonic() + ASR_DEDUPE_WAIT_SECONDS
        budget_applied = False
        while not entry.event.is_set():
            now = time.monotonic()
            if not budget_applied and entry.audio_seconds > 0:
                budget_applied = True
                deadline = max(
                    deadline,
                    now + host_wait_seconds(
                        entry.audio_seconds, ASR_DEDUPE_WAIT_SECONDS
                    ),
                )
            if now >= deadline:
                raise _asr_retry_later("asr_pending", "This recording is still processing; retry the same ID")
            await asyncio.sleep(0.05)
        # This waiter owns a reference to its exact generation. Finished-result
        # LRU eviction must not make it consume another generation's result.
        cached = dict(entry.payload) if entry.payload is not None else None
        if cached is None:
            raise entry.error or _asr_retry_later("job_invalidated", "Retry this recording")
        if not is_first:
            cached["duplicate"] = True
        return cached
    finally:
        # First upload belongs to its queued job, not the HTTP lifetime.
        # Duplicates and rejected requests clean up their own uploads here.
        if not submitted and audio_path is not None:
            _remove_file(audio_path)
        # A claim that never reached the queue must not stay active.
        if not submitted and dedupe_first and dedupe_entry is not None:
            _asr_dedupe.fail(dedupe_key, dedupe_entry)
            if getattr(dedupe_entry, "error", None) is not None:
                _record_job_tombstone(dedupe_entry, dedupe_entry.error)


@public_router.post("/asr")
async def transcribe_asr(
    http_request: Request,
    file: UploadFile = File(...),
    language: Optional[str] = Form(None),
    model: Optional[str] = Form(None),
    authorization: Optional[str] = Header(None),
    output_destination: Optional[str] = Header(None, alias=OUTPUT_DESTINATION_HEADER),
    request_id: Optional[str] = Header(None, alias=REQUEST_ID_HEADER),
    text_filters: Optional[str] = Header(None, alias=TEXT_FILTERS_HEADER),
    preview: Optional[str] = Header(None, alias="X-SpeechRecognitionSystem-Preview"),
):
    """Whisper ASR Webservice-compatible endpoint.

    Retry-safe: a client that re-uploads the SAME bytes (or the same
    request-id) after a lost response gets the first result back instead
    of a second transcription -- and, for ``output_destination: host``,
    instead of a second paste. The optional text-filters header runs the
    host's post-processing pipeline over the transcript.
    """
    return await _queued_asr_request(
        http_request, file, language, model, authorization,
        output_destination, request_id, text_filters,
        preview=_header_truthy(preview),
    )


@public_router.post("/v1/audio/transcriptions", response_class=PlainTextResponse)
async def transcribe_openai(
    http_request: Request,
    file: UploadFile = File(...),
    model: Optional[str] = Form(None),
    language: Optional[str] = Form(None),
    response_format: Optional[str] = Form("text"),
    authorization: Optional[str] = Header(None),
    text_filters: Optional[str] = Header(None, alias=TEXT_FILTERS_HEADER),
    request_id: Optional[str] = Header(None, alias=REQUEST_ID_HEADER),
):
    """OpenAI API-compatible endpoint."""
    payload = await _queued_asr_request(
        http_request, file, language, model, authorization,
        None, request_id, text_filters, variant="openai",
    )
    if response_format == "json":
        return json.dumps({k: payload[k] for k in ("text", "language", "duration")})
    return payload["text"]


# ---------------------------------------------------------------------------
# Remote /asr job status and queued-only cancellation
# ---------------------------------------------------------------------------
#
# Jobs are addressable only by explicit X-SpeechRecognitionSystem-Request-Id
# on /asr and /v1/audio/transcriptions. Content-hash/no-header retries have no
# lookup id (404). /client/text is intentionally outside this surface.
#
# Status resolution: active entries first, then bounded failed/cancelled
# tombstones (TTL 600 s, max 128). If several entries match one request id,
# the aggregate priority is running > queued > done > failed > cancelled.
# Cancel only removes still-queued work (Future.cancel); a running native
# inference call is never interrupted. A cancelled waiter receives 409
# detail.code "job_cancelled".


def _job_lookup_principal(
    authorization: Optional[str], http_request: Request
) -> Optional[str]:
    resolved = _authorize_request(authorization, http_request)
    client_host = (
        http_request.client.host if http_request and http_request.client else None
    )
    if _is_admin_request(authorization, client_host):
        return None
    return resolved


def _validate_job_request_id(request_id: str) -> str:
    rid = (request_id or "").strip()
    if not rid or len(rid) > 128:
        raise HTTPException(
            status_code=400, detail="Request ID must be 1-128 characters"
        )
    return rid


def _job_status_response(
    request_id: str, state: dict, *, include_details: bool = True
) -> dict:
    status = state.get("status") or "failed"
    payload = {
        "request_id": request_id,
        "status": status,
        "cancellable": status == "queued",
    }
    if include_details:
        if status == "done":
            payload["payload"] = dict(state.get("payload") or {})
        elif status == "failed":
            payload["error"] = dict(
                state.get("error") or {"code": "job_failed", "message": "Job failed."}
            )
        elif status == "cancelled":
            payload["error"] = dict(state.get("error") or JOB_CANCELLED_DETAIL)
    return payload


def _tombstone_job_state(matches: list[tuple[str, str, dict]]) -> dict:
    states: list[dict] = []
    for _principal, _variant, stored in matches:
        state: dict = {"status": stored.get("status") or "failed"}
        if stored.get("error") is not None:
            state["error"] = dict(stored["error"])
        states.append(state)
    return _pick_job_state(states)


@public_router.get("/asr/jobs/{request_id}")
async def get_asr_job(
    request_id: str,
    http_request: Request,
    authorization: Optional[str] = Header(None),
):
    """Return status for an explicit-id /asr or OpenAI transcription job.

    Unknown ids and jobs owned by another device both return 404 so the
    endpoint does not leak existence. Admin callers (API_KEY or loopback)
    may inspect any device's job.
    """
    principal = _job_lookup_principal(authorization, http_request)
    rid = _validate_job_request_id(request_id)
    matches = _asr_dedupe.find_matching(
        rid, variants=("asr", "openai"), principal=principal
    )
    if matches:
        state = _pick_job_state(
            [_resolve_entry_job_state(entry) for entry in matches]
        )
        return _job_status_response(rid, state)
    tombstones = _asr_dedupe.find_tombstones(
        rid, variants=("asr", "openai"), principal=principal
    )
    if tombstones:
        return _job_status_response(rid, _tombstone_job_state(tombstones))
    raise HTTPException(status_code=404, detail="Job not found")


async def _cancel_active_job_entry(entry: _AsrDedupeEntry) -> dict:
    """Cancel one matching active entry without blocking the event loop."""
    if entry.event.is_set():
        return _resolve_entry_job_state(entry)
    entry.cancel_requested.set()
    future = entry.queue_future
    if future is None:
        # Claimed but not submitted yet: the request path will see the
        # cancel_requested flag after submit and cancel the future there.
        return _resolve_entry_job_state(entry)
    try:
        cancelled = await run_in_threadpool(future.cancel)
    except Exception:
        logger.debug("Could not cancel ASR future", exc_info=True)
        entry.cancel_requested.clear()
        return _resolve_entry_job_state(entry)
    if cancelled:
        # The queue's done-callback ran synchronously inside cancel():
        # dedupe entry failed with 409 job_cancelled and tombstone recorded.
        return _resolve_entry_job_state(entry)
    if future.running():
        entry.cancel_requested.clear()
        return {"status": "running"}
    if future.cancelled():
        return _resolve_entry_job_state(entry)
    # Finished between the initial check and cancel.
    entry.cancel_requested.clear()
    return _resolve_entry_job_state(entry)


@public_router.post("/asr/jobs/{request_id}/cancel")
async def cancel_asr_job(
    request_id: str,
    http_request: Request,
    authorization: Optional[str] = Header(None),
):
    """Cancel a still-queued explicit-id transcription job.

    Running inference is never interrupted: returns ``status: "running"``.
    Pre-submit cancellations stay queued and are honoured as soon as the
    queue future is created. Finished/tombstoned jobs report their status.
    """
    principal = _job_lookup_principal(authorization, http_request)
    rid = _validate_job_request_id(request_id)
    matches = _asr_dedupe.find_matching(
        rid, variants=("asr", "openai"), principal=principal
    )
    if not matches:
        tombstones = _asr_dedupe.find_tombstones(
            rid, variants=("asr", "openai"), principal=principal
        )
        if tombstones:
            state = _tombstone_job_state(tombstones)
            return _job_status_response(rid, state, include_details=False)
        raise HTTPException(status_code=404, detail="Job not found")
    states = [await _cancel_active_job_entry(entry) for entry in matches]
    state = _pick_job_state(states)
    return _job_status_response(rid, state, include_details=False)


# ---------------------------------------------------------------------------
# Device pairing endpoints
# ---------------------------------------------------------------------------
#
# Security model (pairing v3):
#   * ``/pair/start``, ``/pair/mode``, ``/pair/session/{id}`` and
#     ``/pair/session/{id}/decision`` are on ``admin_router`` only (loopback
#     or API_KEY bearer). A remote LAN client cannot start sessions, toggle
#     pairing mode, read session state/codes, or Allow/Deny.
#   * ``/pair/begin`` and ``/pair/complete`` are public over HTTPS. The SAS
#     flow binds one claim, requires the phone to confirm first and the host
#     operator to Allow before minting; no token before both. With a
#     host-origin ``created`` session the phone claims it (host role wins);
#     otherwise ``/pair/begin`` only creates a phone-origin request while
#     pairing mode is enabled (structured 409 ``pair_mode_off`` when off or
#     expired, 403 ``pair_role_not_allowed`` for disallowed ``owner``
#     requests, 429 ``pair_busy`` above the pending cap). The legacy PIN
#     fallback in ``/pair/complete`` is accepted only while the shared
#     host-origin session is still in state ``created`` (never claimed), so
#     a PIN can never bypass the host Allow gate.
#   * ``GET /pair/me`` requires a paired-device bearer; it confirms the
#     device and returns its role/scopes. API_KEY/loopback callers get 403
#     ``device_token_required``.
#   * ``/pair/devices`` and the per-device PATCH/DELETE require admin
#     access (API_KEY bearer or loopback) so LAN peers cannot enumerate,
#     approve, or revoke other devices.


def _pair_error(status: int, code: str, message: str) -> HTTPException:
    """Structured pairing v3 error: ``detail={"code":..., "message":...}``."""
    return HTTPException(
        status_code=int(status),
        detail={"code": str(code), "message": str(message)},
    )


def _http_from_pairing_error(exc: PairingProtocolError) -> HTTPException:
    return _pair_error(exc.status, exc.code, exc.message)


def _check_pair_start_rate_limit(client_host: Optional[str]) -> None:
    """Return ``None`` on success; raise ``HTTPException(429)`` if over quota.

    Sliding-window per-IP quota: at most :data:`PAIR_START_RATE_LIMIT` calls
    per :data:`PAIR_START_RATE_WINDOW_SECONDS` seconds.  Loopback callers
    share the ``127.0.0.1`` bucket, but the admin gate already restricts who
    can call this endpoint, so a single user mashing the tray button is the
    realistic worst case.
    """
    key = client_host or "unknown"
    now = time.time()
    cutoff = now - PAIR_START_RATE_WINDOW_SECONDS
    with _pair_start_lock:
        hits = _pair_start_hits[key]
        # Drop entries that fell out of the window.
        while hits and hits[0] < cutoff:
            hits.pop(0)
        if len(hits) >= PAIR_START_RATE_LIMIT:
            retry_after = max(1.0, hits[0] + PAIR_START_RATE_WINDOW_SECONDS - now)
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Too many pairing requests. Retry in "
                    f"{int(retry_after) + 1} seconds."
                ),
                headers={"Retry-After": str(int(retry_after) + 1)},
            )
        hits.append(now)


def _check_pair_begin_rate_limit(client_host: Optional[str]) -> None:
    """Per-IP sliding window for the public ``POST /pair/begin`` endpoint."""
    key = client_host or "unknown"
    now = time.time()
    cutoff = now - PAIR_BEGIN_RATE_WINDOW_SECONDS
    with _pair_begin_lock:
        hits = _pair_begin_hits[key]
        while hits and hits[0] < cutoff:
            hits.pop(0)
        if len(hits) >= PAIR_BEGIN_RATE_LIMIT:
            retry_after = max(
                1.0, hits[0] + PAIR_BEGIN_RATE_WINDOW_SECONDS - now
            )
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Too many pairing requests. Retry in "
                    f"{int(retry_after) + 1} seconds."
                ),
                headers={"Retry-After": str(int(retry_after) + 1)},
            )
        hits.append(now)


async def _read_pair_json_object(http_request: Request) -> dict:
    """Parse a pairing request body manually (never emit Pydantic 422).

    The body is read in bounded chunks so a chunked/absent Content-Length
    request cannot allocate more than :data:`PAIR_REQUEST_MAX_BODY_BYTES`.
    Guard-middleware aborts (413/408) are re-raised unchanged so the outer
    middleware can send its own response shape.
    """
    max_bytes = int(PAIR_REQUEST_MAX_BODY_BYTES)
    raw_length = http_request.headers.get("content-length")
    if raw_length is not None:
        try:
            content_length = int(raw_length)
        except (TypeError, ValueError):
            content_length = None
        if content_length is not None and content_length > max_bytes:
            raise _pair_error(
                400, "pair_invalid_claim", "Request body is too large"
            )
    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in http_request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise _pair_error(
                    400, "pair_invalid_claim", "Request body is too large"
                )
            chunks.append(chunk)
        raw = b"".join(chunks)
    except _RequestGuardAbort:
        raise
    except HTTPException:
        raise
    except Exception as exc:
        raise _pair_error(
            400, "pair_invalid_claim", "Could not read request body"
        ) from exc
    if len(raw) > max_bytes:
        raise _pair_error(
            400, "pair_invalid_claim", "Request body is too large"
        )
    if not raw:
        raise _pair_error(
            400, "pair_invalid_claim", "Request body must be a JSON object"
        )
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise _pair_error(
            400, "pair_invalid_claim", "Request body must be valid JSON"
        ) from exc
    if not isinstance(parsed, dict):
        raise _pair_error(
            400, "pair_invalid_claim", "Request body must be a JSON object"
        )
    return parsed


# Per-IP sliding-window quota for ``POST /client/logs``.  See
# :data:`CLIENT_LOGS_RATE_LIMIT` for the rationale (disk-exhaustion defense).
_client_logs_lock = threading.Lock()
_client_logs_hits: dict[str, list[float]] = defaultdict(list)


def _check_client_logs_rate_limit(client_host: Optional[str]) -> None:
    """Return ``None`` on success; raise ``HTTPException(429)`` if over quota.

    Sliding-window per-IP quota: at most :data:`CLIENT_LOGS_RATE_LIMIT` calls
    per :data:`CLIENT_LOGS_RATE_WINDOW_SECONDS` seconds.
    """
    key = client_host or "unknown"
    now = time.time()
    cutoff = now - CLIENT_LOGS_RATE_WINDOW_SECONDS
    with _client_logs_lock:
        hits = _client_logs_hits[key]
        while hits and hits[0] < cutoff:
            hits.pop(0)
        if len(hits) >= CLIENT_LOGS_RATE_LIMIT:
            retry_after = max(1.0, hits[0] + CLIENT_LOGS_RATE_WINDOW_SECONDS - now)
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Too many log submissions. Retry in "
                    f"{int(retry_after) + 1} seconds."
                ),
                headers={"Retry-After": str(int(retry_after) + 1)},
            )
        hits.append(now)


def _sanitize_device_id_for_filename(device_id: str) -> str:
    """Return ``device_id`` with every non [A-Za-z0-9-] char replaced by '_'.

    Used to build a safe on-disk filename so a hostile client cannot escape the
    logs directory or overwrite an unrelated file.
    """
    out = []
    for ch in device_id:
        out.append(ch if (ch.isalnum() or ch == "-") else "_")
    safe = "".join(out).strip("_") or "unknown"
    # Bound the length defensively.
    return safe[:128]


def _append_jsonl(line: dict, filename: Path) -> None:
    """Atomically append one JSON object as a line to ``filename``.

    The directory (``logs/phone_clients``) is created on first use inside a
    lock so concurrent callers from the same device cannot race the mkdir.
    """
    try:
        filename.parent.mkdir(parents=True, exist_ok=True)
        with open(filename, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")
    except Exception:
        logger.exception("Failed to append client log line to %s", filename)


@admin_router.post("/pair/start", response_model=PairStartResponse)
async def pair_start(
    http_request: Request,
    body: Optional[PairStartRequest] = None,
    authorization: Optional[str] = Header(None),
) -> PairStartResponse:
    """Start a pairing session (admin-only) and return a one-shot PIN.

    Moved to ``admin_router`` in pairing v3: never reachable on the public
    LAN surface. The body accepts optional ``role`` (``guest`` default or
    ``owner``) and ``name_hint``. The PIN remains only for the hidden legacy
    fallback; the method 3 host dialog shows the SAS matching code instead
    and never logs session ids, PINs, claim tokens or codes.
    """
    client_host = (
        http_request.client.host if http_request and http_request.client else None
    )
    if not _is_admin_request(authorization=authorization, client_host=client_host):
        raise HTTPException(
            status_code=403,
            detail=(
                "Pairing can only be started by the host. Open the desktop "
                "tray and click 'Pair New Device', or present the API_KEY."
            ),
        )
    _check_pair_start_rate_limit(client_host)
    name_hint = (body.name_hint if body else "") or ""
    role = body.role if body and body.role is not None else "guest"
    if not isinstance(role, str) or role not in VALID_ROLES:
        raise _pair_error(400, "pair_invalid_claim", "Invalid pairing role")
    try:
        result = get_pairing().start_pairing(name_hint=name_hint, role=role)
    except PairingProtocolError as exc:
        raise _http_from_pairing_error(exc) from exc
    return PairStartResponse(**result)


@admin_router.get("/pair/mode", response_model=PairModeResponse)
async def get_pair_mode(
    http_request: Request,
    authorization: Optional[str] = Header(None),
) -> PairModeResponse:
    """Return host pairing-mode status (admin-only)."""
    client_host = (
        http_request.client.host if http_request and http_request.client else None
    )
    if not _is_admin_request(authorization=authorization, client_host=client_host):
        raise HTTPException(
            status_code=403,
            detail=(
                "Pairing mode can only be managed by the host. Open the "
                "desktop tray and toggle Pairing mode, or present the API_KEY."
            ),
        )
    return PairModeResponse(**get_pairing().pairing_mode_status())


@admin_router.post("/pair/mode", response_model=PairModeResponse)
async def set_pair_mode(
    http_request: Request,
    body: PairModeRequest,
    authorization: Optional[str] = Header(None),
) -> PairModeResponse:
    """Enable or disable host pairing mode (admin-only).

    ``enabled=true`` turns phone-initiated pairing on for ``ttl_seconds``
    (``null``/``0`` = indefinite, max 7200) and optionally toggles
    ``allow_owner``. ``enabled=false`` turns mode off (cancelling pending
    phone-origin requests, never host-origin ones) and optionally updates
    ``allow_owner`` for the next enable. Never reachable on the public LAN
    surface.
    """
    client_host = (
        http_request.client.host if http_request and http_request.client else None
    )
    if not _is_admin_request(authorization=authorization, client_host=client_host):
        raise HTTPException(
            status_code=403,
            detail=(
                "Pairing mode can only be managed by the host. Open the "
                "desktop tray and toggle Pairing mode, or present the API_KEY."
            ),
        )
    manager = get_pairing()
    try:
        if body.enabled:
            status = manager.enable_pairing_mode(
                ttl_seconds=(
                    body.ttl_seconds
                    if body.ttl_seconds not in (None, 0)
                    else None
                ),
                allow_owner=body.allow_owner,
            )
        else:
            status = manager.disable_pairing_mode()
            if body.allow_owner is not None:
                status = manager.set_pairing_mode_allow_owner(
                    bool(body.allow_owner)
                )
    except PairingProtocolError as exc:
        raise _http_from_pairing_error(exc) from exc
    logger.info(
        "Pairing mode changed via admin API (enabled=%s, allow_owner=%s, pending=%s)",
        bool(status.get("enabled")),
        bool(status.get("allow_owner")),
        int(status.get("pending_requests") or 0),
    )
    return PairModeResponse(**status)


@public_router.post("/pair/begin")
async def pair_begin(http_request: Request):
    """Bind a phone's ECDH claim to the active pairing session (public).

    Request JSON: ``{device_name, platform, phone_nonce, phone_eph_pub}``
    plus an optional ``role`` (``guest`` default or ``owner``); nonces/keys
    are canonical unpadded base64url. Body is parsed manually so malformed
    input yields structured 400 ``pair_invalid_claim`` instead of FastAPI's
    422. Without a host-origin ``created`` session this only creates a
    phone-origin request while the host has pairing mode enabled; otherwise
    the structured error is 409 ``pair_mode_off`` (plus 403
    ``pair_role_not_allowed`` / 429 ``pair_busy`` where applicable).
    """
    client_host = (
        http_request.client.host if http_request and http_request.client else None
    )
    _check_pair_begin_rate_limit(client_host)
    body = await _read_pair_json_object(http_request)
    try:
        return get_pairing().begin_pairing(
            device_name=body.get("device_name"),
            platform=body.get("platform"),
            phone_nonce_b64=body.get("phone_nonce"),
            phone_eph_pub_b64=body.get("phone_eph_pub"),
            source_ip=client_host or "",
            role=body.get("role"),
        )
    except PairingProtocolError as exc:
        raise _http_from_pairing_error(exc) from exc


@public_router.post("/pair/complete")
async def pair_complete(http_request: Request):
    """Complete pairing: SAS poll (Mode A) or legacy PIN fallback (Mode B).

    The JSON body is parsed manually (no Pydantic 422). Mode A is selected
    when ``claim_token`` is present or when ``session_id`` is present without
    ``pin``; its errors use structured ``detail={"code","message"}``. Mode B
    keeps the legacy PIN flow and its existing string ``detail`` messages,
    accepted only while the shared session is still in ``created`` state.
    """
    body = await _read_pair_json_object(http_request)
    wants_sas = ("claim_token" in body) or (
        body.get("session_id") not in (None, "") and "pin" not in body
    )
    if wants_sas:
        session_id = body.get("session_id")
        claim_token = body.get("claim_token")
        if (
            not isinstance(session_id, str)
            or not session_id
            or not isinstance(claim_token, str)
            or not claim_token
        ):
            raise _pair_error(
                403, "pair_invalid_claim", "Invalid pairing claim"
            )
        try:
            return get_pairing().complete_pairing_sas(session_id, claim_token)
        except PairingProtocolError as exc:
            raise _http_from_pairing_error(exc) from exc

    pin = body.get("pin")
    device_name = body.get("device_name")
    session_id = body.get("session_id")
    if not isinstance(pin, str) or not pin:
        raise HTTPException(status_code=400, detail="pin is required")
    if not isinstance(device_name, str):
        raise HTTPException(status_code=400, detail="device_name is required")
    if session_id is not None and not isinstance(session_id, str):
        raise HTTPException(
            status_code=400, detail="session_id must be a string"
        )
    manager = get_pairing()
    try:
        if session_id:
            device_id, token = manager.complete_pairing(
                session_id=session_id,
                pin=pin,
                device_name=device_name,
            )
        else:
            device_id, token = manager.complete_pairing_by_pin(
                pin=pin,
                device_name=device_name,
            )
    except PairingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PairingProtocolError as exc:
        raise _http_from_pairing_error(exc) from exc
    info = manager.get_device(device_id, include_revoked=True) or {}
    role = info.get("role", "guest")
    host_id = get_host_identity().host_id
    logger.info(
        "Pairing success: device '%s' (id=%s) joined the host",
        device_name,
        device_id,
    )
    return PairCompleteResponse(
        device_id=device_id,
        token=token,
        name=device_name,
        role=role,
        host_id=host_id,
    ).model_dump()


@public_router.get("/pair/me")
async def pair_me(
    http_request: Request,
    authorization: Optional[str] = Header(None),
):
    """Return the paired device's identity/scopes and confirm the device.

    Requires a paired-device bearer token (API_KEY/loopback callers get 403
    ``device_token_required``; invalid/revoked tokens get 401). First
    successful call persists ``confirmed_at``.
    """
    bearer = _extract_bearer(authorization)
    client_host = (
        http_request.client.host if http_request and http_request.client else None
    )
    # Loopback without a bearer and API_KEY admins are host operators, not
    # paired devices: report device_token_required (403) even when API_KEY is
    # configured (where _authorize_request would otherwise demand a bearer).
    if bearer is None and is_loopback_host(client_host):
        raise _pair_error(
            403,
            "device_token_required",
            "A paired device bearer token is required",
        )
    if bearer is not None and _api_key is not None:
        try:
            if hmac.compare_digest(bearer, _api_key):
                raise _pair_error(
                    403,
                    "device_token_required",
                    "A paired device bearer token is required",
                )
        except HTTPException:
            raise
        except Exception:
            pass
    principal = _authorize_request(authorization, http_request)
    if not principal.startswith("device:"):
        if bearer is not None:
            raise HTTPException(
                status_code=401, detail="Invalid or revoked bearer token"
            )
        raise _pair_error(
            403,
            "device_token_required",
            "A paired device bearer token is required",
        )
    device_id = principal.split(":", 1)[1]
    manager = get_pairing()
    if not manager.confirm_device(device_id):
        raise HTTPException(
            status_code=401, detail="Invalid or revoked bearer token"
        )
    info = manager.get_device(device_id)
    if info is None:
        raise HTTPException(
            status_code=401, detail="Invalid or revoked bearer token"
        )
    identity = get_host_identity()
    allow_remote = bool(info.get("allow_remote_host_output", False))
    scopes = ["transcribe"]
    if allow_remote:
        scopes.append("remote_output")
    return {
        "device_id": device_id,
        "name": info.get("name", ""),
        "role": info.get("role", "guest"),
        "scopes": scopes,
        "host_id": identity.host_id,
        "spki_sha256": identity.spki_sha256,
        "remote_output_allowed": allow_remote,
    }


# ---------------------------------------------------------------------------
# Remote-mode virtual keys (public surface)
# ---------------------------------------------------------------------------
#
# The Android keyboard forwards space/backspace/enter here while its dictation
# target is the PC, so those keys behave like a remote control for the active
# desktop window. Auth mirrors /asr and /client/logs. Unlike /asr these are
# user actions and are deliberately NOT deduplicated; every call presses the
# key once.


@public_router.post("/client/text")
async def client_text(
    http_request: Request,
    text: str = Form(..., max_length=200000),
    model: str = Form("local", max_length=128),
    authorization: Optional[str] = Header(None),
    request_id: str = Header(..., alias=REQUEST_ID_HEADER, min_length=1, max_length=128),
):
    """Paste already-recognized text; never load, unload or switch any model."""
    principal = _authorize_request(authorization, http_request)
    if not _principal_allows_remote_output(principal):
        raise _remote_output_disabled_error()
    if not request_id.strip():
        raise HTTPException(status_code=400, detail="Request ID must not be blank")
    if not _asr_jobs.snapshot()["accepting"]:
        raise _asr_retry_later("host_stopping", "Host is stopping; retain text and retry later")
    client_ip = http_request.client.host if http_request.client else None
    key, ttl = _text_dedupe.make_key(principal or client_ip, "host", request_id, b"", variant="text")
    accepted_service = _external_service
    entry, first = _text_dedupe.claim(key, ttl)
    if first:
        def work():
            try:
                if not _text_dedupe.owns(key, entry):
                    raise _asr_retry_later("job_invalidated", "Retry this text")
                if accepted_service is not None and accepted_service.is_stopping is True:
                    raise _asr_retry_later("host_stopping", "Retain text and retry later")
                cleaned = _apply_api_text_filters(text) if _host_filler_filter_enabled() else text.strip()
                _paste_on_host(
                    cleaned,
                    model,
                    client_host=_continuity_key(principal, client_ip),
                    strict=True,
                )
                _text_dedupe.finish(key, entry, {"status": "ok", "text": cleaned})
            except BaseException as exc:
                error = exc if isinstance(exc, HTTPException) else HTTPException(500, "Text delivery failed")
                _text_dedupe.fail(key, entry, error)

        def cancel():
            _text_dedupe.fail(key, entry, _asr_retry_later("host_stopping", "Retain text and retry later"))

        try:
            _asr_jobs.submit(
                principal or client_ip or "unknown", work,
                max_jobs=config.api_host.max_pending_jobs,
                max_jobs_per_client=config.api_host.max_pending_jobs_per_client,
                on_cancel=cancel,
            )
        except (AsrQueueFull, RuntimeError) as exc:
            error = _asr_retry_later("host_stopping" if isinstance(exc, AsrQueueStopped) else "queue_full", str(exc))
            _text_dedupe.fail(key, entry, error)
            raise error
    deadline = time.monotonic() + ASR_DEDUPE_WAIT_SECONDS
    while not entry.event.is_set():
        if time.monotonic() >= deadline:
            raise _asr_retry_later("asr_pending", "Text is still processing; retry the same ID")
        await asyncio.sleep(0.05)
    if entry.payload is None:
        raise entry.error or _asr_retry_later("job_invalidated", "Retry this text")
    return dict(entry.payload, duplicate=not first)


@public_router.post("/client/key")
async def client_key(
    http_request: Request,
    key: str = Form(...),
    authorization: Optional[str] = Header(None),
):
    """Press one virtual key ("space" | "backspace" | "enter") on the host.

    Auth and remote-output permission mirror :func:`client_text`: paired
    devices must be approved for remote output (``allow_remote_host_output``
    / ``remote_output``), and API-key/loopback callers follow the host-wide
    flag. Denied callers get 403 ``remote_output_disabled`` before key
    validation and before any OS key injection.

    Returns ``{"status": "ok", "key": <name>}``; unknown names are 400 and
    an OS-level failure is 500 so the phone can log a rejected press.
    """
    principal = _authorize_request(authorization, http_request)
    if not _principal_allows_remote_output(principal):
        raise _remote_output_disabled_error()
    normalized = (key or "").strip().lower()
    from src.output.keys import send_key, supported_keys

    if normalized not in supported_keys():
        raise HTTPException(status_code=400, detail=f"unsupported key: {key}")
    ok = await run_in_threadpool(send_key, normalized)
    if not ok:
        raise HTTPException(status_code=500, detail="key injection failed")
    return {"status": "ok", "key": normalized}


# ---------------------------------------------------------------------------
# Client log shipping (public surface)
# ---------------------------------------------------------------------------
#
# The Android client POSTs its rolling debug log + per-transcription quality
# reports here so the host operator can diagnose pairing / transcription /
# clipboard issues without pulling logcat off the phone. Auth matches /asr
# (paired bearer, API_KEY bearer, or loopback). Logs are appended as JSON
# lines under ``logs/phone_clients/<sanitized_device_id>.jsonl``; quality
# reports go to ``<id>.quality.jsonl``.

VALID_LOG_LEVELS = {
    "INFO", "WARN", "ERROR", "ASR", "COPY", "HEALTH", "PAIR", "REC", "APP",
}


def _log_metric_int(value: object, default: int = 0) -> int:
    """Validate/coerce a numeric quality-report field; invalid -> default."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        if isinstance(value, str):
            text = value.strip()
            if not text or not text.lstrip("-").isdigit():
                return default
            value = int(text)
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return max(0, number)


def _log_metric_str(value: object, default: str, limit: int) -> str:
    """Validate/coerce a string quality-report field; invalid -> default."""
    if isinstance(value, str):
        return value[:limit]
    return default


@public_router.post("/client/logs")
async def client_logs(
    http_request: Request,
    device_id: str = Form(...),
    device_name: str = Form(...),
    level: str = Form(...),
    message: str = Form(...),
    detail: Optional[str] = Form(None),
    app_version: str = Form(...),
    received_at: Optional[float] = Form(None),
    metrics: Optional[str] = Form(None),
    authorization: Optional[str] = Header(None),
):
    """Receive a debug-log line (and optional quality metrics) from a phone.

    Authorization mirrors :func:`_authorize_request` (paired token, API_KEY
    bearer, or loopback). The request body is capped at
    :data:`CLIENT_LOGS_MAX_BODY_BYTES` and each client IP is rate-limited at
    :data:`CLIENT_LOGS_RATE_LIMIT` calls per minute.

    For a paired device, the log filename comes from the authenticated
    principal (``device:<id>``); a mismatching ``device_id`` form field is
    ignored (older Android clients derived a local id from the token hash)
    and the entry is still written only to the authenticated device's file.
    API-key/loopback callers keep supplying their own id. Non-owner (guest)
    quality reports never store ``text_preview`` or other transcript-bearing
    fields; numeric/string fields are validated.

    Returns ``{"status": "ok", "lines": N}`` where ``N`` is the number of
    JSON lines written (1 for a normal log, 2 when a quality metrics block
    was also accepted).
    """
    client_host = (
        http_request.client.host if http_request and http_request.client else None
    )
    _check_client_logs_rate_limit(client_host)
    principal = _authorize_request(authorization, http_request)

    # Bound the body before we do any work with the payload.
    try:
        body_len = int(http_request.headers.get("content-length", "0") or "0")
    except (TypeError, ValueError):
        body_len = 0
    if body_len > CLIENT_LOGS_MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Log payload too large")

    if not device_id or not device_id.strip():
        raise HTTPException(status_code=400, detail="device_id is required")
    supplied_device_id = device_id.strip()
    if principal.startswith("device:"):
        # The authenticated token owns the log file. Older clients (Android
        # <= vc9) send a locally derived id here; ignore it rather than
        # rejecting every log line, and never write to another device's file.
        effective_device_id = principal.split(":", 1)[1]
    else:
        effective_device_id = supplied_device_id
    if not message or not message.strip():
        raise HTTPException(status_code=400, detail="message is required")
    if not app_version or not app_version.strip():
        raise HTTPException(status_code=400, detail="app_version is required")

    level = (level or "INFO").upper()
    if level not in VALID_LOG_LEVELS:
        level = "INFO"

    safe_id = _sanitize_device_id_for_filename(effective_device_id)
    is_owner = _is_owner_principal(principal)

    # Best-effort sanity check on the client clock; ignore implausible values.
    ts = None
    if isinstance(received_at, (int, float)) and 1_000_000_000 < received_at < 5_000_000_000:
        try:
            ts = time.strftime(
                "%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(received_at)
            )
        except (OverflowError, OSError, ValueError):
            ts = None
    if ts is None:
        ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())

    lines_written = 0
    log_line = {
        "ts": ts,
        "level": level,
        "device_id": safe_id,
        "device_name": (device_name or "").strip()[:128],
        "app_version": (app_version or "").strip()[:64],
        "message": message.strip()[:4096],
        "detail": (detail or "").strip()[:8192] if detail else None,
    }
    _append_jsonl(log_line, PHONE_CLIENT_LOGS_DIR / f"{safe_id}.jsonl")
    lines_written += 1

    if metrics and metrics.strip():
        try:
            parsed = json.loads(metrics)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            quality_line = {
                "ts": ts,
                "device_id": safe_id,
                "language": _log_metric_str(
                    parsed.get("language"), "auto", 16
                ),
                "audio_ms": _log_metric_int(parsed.get("audio_ms")),
                "transcribe_ms": _log_metric_int(parsed.get("transcribe_ms")),
                "text_length": _log_metric_int(parsed.get("text_length")),
                "model": _log_metric_str(
                    parsed.get("model"), "parakeet", 32
                ),
                "chunk_index": _log_metric_int(parsed.get("chunk_index")),
            }
            if is_owner:
                # Transcript preview is owner-only; guests keep metrics
                # metadata without any transcript text.
                quality_line["text_preview"] = _log_metric_str(
                    parsed.get("text_preview"), "", 80
                )
            _append_jsonl(
                quality_line,
                PHONE_CLIENT_LOGS_DIR / f"{safe_id}.quality.jsonl",
            )
            lines_written += 1
        elif parsed is not None:
            logger.warning("Dropping malformed metrics payload from %s", safe_id)
        else:
            logger.warning("Dropping non-JSON metrics payload from %s", safe_id)

    return {"status": "ok", "lines": lines_written}


@admin_router.get("/pair/session/{session_id}")
async def get_pair_session(
    session_id: str,
    request: Request,
    authorization: Optional[str] = Header(None),
):
    """Return pairing session status for the host dialog. Admin only."""
    client_host = request.client.host if request.client else None
    if not _is_admin_request(authorization, client_host):
        raise HTTPException(
            status_code=403,
            detail="Admin access required. Present the API_KEY or call from the host.",
        )
    status = get_pairing().get_session_status(session_id)
    if status is None:
        raise _pair_error(404, "pair_not_found", "Pairing session not found")
    if status.get("state") == "expired":
        raise _pair_error(410, "pair_expired", "Pairing session expired")
    return status


@admin_router.post("/pair/session/{session_id}/decision")
async def decide_pair_session(
    session_id: str,
    request: Request,
    authorization: Optional[str] = Header(None),
):
    """Host operator Allow/Deny for a claimed pairing session. Admin only."""
    client_host = request.client.host if request.client else None
    if not _is_admin_request(authorization, client_host):
        raise HTTPException(
            status_code=403,
            detail="Admin access required. Present the API_KEY or call from the host.",
        )
    body = await _read_pair_json_object(request)
    allow = body.get("allow")
    if not isinstance(allow, bool):
        raise _pair_error(
            400, "pair_invalid_claim", "'allow' must be a boolean"
        )
    try:
        status = get_pairing().decide_pairing(session_id, allow)
    except PairingProtocolError as exc:
        raise _http_from_pairing_error(exc) from exc
    return {**status, "status": status.get("state", "")}


@admin_router.get("/pair/devices", response_model=list[PairedDeviceInfo])
async def list_paired_devices(
    request: Request,
    authorization: Optional[str] = Header(None),
) -> list[PairedDeviceInfo]:
    """List paired devices. Admin only (API_KEY or loopback)."""
    client_host = request.client.host if request.client else None
    if not _is_admin_request(authorization, client_host):
        raise HTTPException(
            status_code=403,
            detail="Admin access required. Present the API_KEY or call from the host.",
        )
    manager = get_pairing()
    # Pick up devices paired/approved by another process without a restart.
    manager.reload_devices()
    return [PairedDeviceInfo(**d) for d in manager.list_devices()]


@admin_router.delete("/pair/devices/{device_id}")
async def revoke_paired_device(
    device_id: str,
    request: Request,
    authorization: Optional[str] = Header(None),
):
    """Revoke a paired device by id. Admin only (API_KEY or loopback)."""
    client_host = request.client.host if request.client else None
    if not _is_admin_request(authorization, client_host):
        raise HTTPException(
            status_code=403,
            detail="Admin access required. Present the API_KEY or call from the host.",
        )
    if not revoke_paired_device_by_id(device_id):
        raise HTTPException(status_code=404, detail="Device not found")
    return {"status": "ok", "device_id": device_id, "revoked": True}


def revoke_paired_device_by_id(device_id: str) -> bool:
    """Revoke a paired device, reloading the store once if it was paired
    or updated by another process.

    Shared by the admin DELETE endpoint and the host's Paired Devices
    dialog. Revoked entries stay in the store/listing with ``revoked=True``.
    """
    manager = get_pairing()
    if manager.revoke_device(device_id):
        return True
    manager.reload_devices()
    return manager.revoke_device(device_id)


def set_paired_device_remote_output(device_id: str, allowed: bool) -> bool:
    """Approve/deny remote typing for one paired device.

    Shared by the admin PATCH endpoint and the host's Paired Devices
    dialog. If the live manager has not seen a device paired by another
    process, reload the store once and retry.
    """
    manager = get_pairing()
    if manager.set_device_remote_host_output(device_id, bool(allowed)):
        return True
    manager.reload_devices()
    return manager.set_device_remote_host_output(device_id, bool(allowed))


@admin_router.patch("/pair/devices/{device_id}")
async def update_paired_device_remote_output(
    device_id: str,
    body: PairedDeviceRemoteOutputRequest,
    request: Request,
    authorization: Optional[str] = Header(None),
):
    """Approve/deny remote typing for a paired device. Admin only."""
    client_host = request.client.host if request.client else None
    if not _is_admin_request(authorization, client_host):
        raise HTTPException(
            status_code=403,
            detail="Admin access required. Present the API_KEY or call from the host.",
        )
    if not set_paired_device_remote_output(
        device_id, body.allow_remote_host_output
    ):
        raise HTTPException(status_code=404, detail="Device not found")
    return {
        "status": "ok",
        "device_id": device_id,
        "allow_remote_host_output": bool(body.allow_remote_host_output),
    }


# All decorator-based route registrations have run by now.  Mount the
# routers on the public, admin, and combined ASGI apps.
_mount_routers()

# Register the hardening guard LAST on every app.  Starlette's
# ``add_middleware`` inserts at index 0, so this becomes the outermost user
# middleware (outside the activity and request-log middleware registered
# above and outside FastAPI body parsing/dependencies).
public_app.add_middleware(VoxNoteGuardMiddleware, mode="public")
admin_app.add_middleware(VoxNoteGuardMiddleware, mode="admin")
app.add_middleware(VoxNoteGuardMiddleware, mode="combined")
