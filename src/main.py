"""SpeechRecognitionSystem - Main entry point and event loop."""

import datetime
import functools
import io
import logging
import os
import queue
import signal
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Callable, List, Optional
from urllib.parse import urlsplit

if TYPE_CHECKING:
    import numpy as np

# Add project root to path
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Redirect all model caches to a fixed folder inside the project, so
# weights are never downloaded to the system drive's ~/.cache and all
# entry points (desktop, standalone API, scripts) share one cache.
# Imported before any huggingface_hub / torch / nemo import so the env
# vars are already in place when the model layers initialize.
from src.model_cache import configure_model_cache  # noqa: E402

configure_model_cache()

from src.config import load_config
from src.utils.logging import setup_logging, get_logger
from src.state import StateManager, AppState
from src.audio.capture import (
    AudioCapture,
    INPUT_SOURCES,
    SOURCE_MIC,
    SOURCE_MIC_SYSTEM,
    SOURCE_SYSTEM,
    list_input_devices,
    list_system_audio_devices,
    print_level_meter,
)
from src.audio.vad import VADManager
from src.hotkey import HotkeyManager
from src import hotkey_prefs
from src.models.service import ModelLoadCancelled, TranscriptionService
from src.models import parakeet, parakeet_speakers, granite, canary, qwen, moonshine, cohere, api_endpoint, parakeet_redux, ark_asr  # noqa: F401 - registers models
from src.models.base import MODEL_REGISTRY
from src.output.clipboard import paste_text
from src.output.history import HistoryManager
from src.tray.tray import SystemTray
from src.floating_window import (
    FloatingController,
    FloatingWindow,
)
from src.settings_overrides import (
    effective_clipboard_restore_delay,
    effective_history_max_entries,
    effective_log_level,
    effective_silence_threshold,
    effective_vad_sensitivity,
)
from src.text_filters import (
    apply_text_filters,
    chunk_separator,
    join_transcript_chunks,
    label_for_pref,
)
from src.request_progress import RequestProgress
from src import recording_archive
from src.user_prefs import (
    load_user_prefs,
    save_user_prefs,
    update_pref as update_user_pref,
    reset_user_prefs,
)
from src.model_languages import (
    DICTATION_LANGUAGE_CODES,
    build_language_load_kwargs,
    effective_language,
)
from src.auth import AuthPrompt, has_token, prompt_and_save_token
from src.host import HostedApiServer, HostUnavailableError
from src import pairing_ui
from src.pairing_ui import (
    COMPLETE_POLL_TIMEOUT_SECONDS,
    PairingClientError,
    RemotePairingCandidate,
    begin_remote_pairing,
    complete_remote_pairing,
)
from src.pairing_mode_ui import (
    PairingModeWindow,
    PairingRequestPopup,
    preset_for_ttl,
)
from src.host_pin import (
    MISSING_PIN_MESSAGE,
    HostPin,
    HostPinError,
    clear_host_pin,
    has_host_pin,
    load_host_pin,
    normalize_https_base_url,
    require_https_url,
    resolve_host_pin_state,
    save_host_pin,
)

# --- torch.hub / pythonw stdio workaround --------------------------------
# torch.hub.load() (used by Silero VAD) calls sys.stderr.write(...) at
# line 302 of torch/hub.py. Uvicorn's DefaultFormatter likewise probes
# sys.stdout.isatty() when use_colors is not pinned. Under pythonw.exe
# -- the silent Windows launcher that handles the .pyw extension and
# that start.bat / the Start Menu .lnk invoke -- both sys.stdout and
# sys.stderr (and the cached sys.__stdout__ / sys.__stderr__) are None
# because there is no console attached. The earlier fallback that
# assigned sys.__stderr__ back to sys.stderr was a no-op on pythonw
# because sys.__stderr__ is itself None, so torch still crashed with:
#
#     AttributeError: 'NoneType' object has no attribute 'write'
#
# Fix: point None std streams at os.devnull (a real writable file) so
# isatty() returns False and write() discards silently. launch.pyw
# applies the same redirect at process entry before run.py is even
# imported; this block is the backstop for anyone who imports
# src.main directly (e.g. ``python -m src.main`` from a console, or
# tests that stub the streams). We prefer os.devnull over io.StringIO
# because a real file descriptor returns False from isatty(), while
# StringIO returns True and would make Uvicorn think it has a TTY.
def _ensure_stdio_streams_for_module() -> None:
    for stream_name in ("stdout", "stderr"):
        if getattr(sys, stream_name, None) is None:
            try:
                devnull = open(os.devnull, "w", encoding="utf-8", errors="replace")
                setattr(sys, stream_name, devnull)
                continue
            except OSError:
                pass
            # Last-resort in-memory sink if devnull is somehow unavailable.
            setattr(sys, stream_name, io.StringIO())


_ensure_stdio_streams_for_module()


MODEL_LABELS = {
    "moonshine": "Moonshine (smallest, CPU)",
    "cohere": "Cohere 2B (14 langs, GPU/CPU)",
    "qwen": "Qwen3 0.6B (52 langs, CPU/GPU)",
    "canary": "Canary 1B (25 langs, GPU)",
    "granite": "Granite 4.0 1B (6 langs, GPU)",
    "parakeet": "Parakeet 0.6B (25 langs, CPU/GPU)",
    "parakeet_speakers": "Parakeet + Speakers (experimental)",
    "ark_asr_small": "ARK-ASR 0.6B (19 langs, CPU/GPU)",
    "parakeet_redux": "Parakeet Redux 178 MB (ternary, CPU/CUDA)",
    "api_endpoint": "API Endpoint (remote host)",
}


def _unavailable_optional_models(find_spec=None) -> frozenset[str]:
    """Models whose optional runtime is not installed in this environment.

    Unlike ``_BROKEN_MODELS`` this is environment-dependent.  Parakeet
    Redux runs on Moondream's Photon runtime (``pip install moondream``),
    which requires ``torch>=2.8``; a host pinned to torch 2.6 for NeMo
    must not install it.  The model is therefore registered but hidden
    from the menu (and from startup restore) until the runtime exists,
    so a broken choice can never be persisted into the next launch.
    """
    probe = find_spec
    if probe is None:
        from importlib.util import find_spec as probe

    unavailable: set[str] = set()
    try:
        if probe("moondream") is None:
            unavailable.add("parakeet_redux")
    except Exception:
        # A half-installed package (import machinery error) is not usable.
        unavailable.add("parakeet_redux")
    # NeMo-backed adapters: parakeet.py and canary.py import nemo at load
    # time (parakeet_speakers builds on parakeet).  qwen/granite/cohere use
    # transformers and stay available.  macOS installs exclude NeMo
    # (requirements-macos.txt), so hide these instead of offering choices
    # that cannot load.
    try:
        nemo_available = probe("nemo") is not None
    except Exception:
        nemo_available = False
    if not nemo_available:
        unavailable.update(("parakeet", "parakeet_speakers", "canary"))
    return frozenset(unavailable)



# Default model for first-time users (smallest download).  The
# historical default was ``moonshine`` but its current implementation
# in ``src/models/moonshine.py`` references a HuggingFace repo that is
# not present in the installed transformers version, so picking it
# silently on first run produced "the app keeps switching to moonshine"
# reports -- the user would see a broken model load instead of any
# working transcription path.  ``moonshine`` is listed in
# ``_BROKEN_MODELS`` below so it is never auto-selected by the startup
# restore logic.  The fallback list starts with parakeet (the strongest
# English accuracy/speed balance and the recommended model per
# ``README.md``), and walks through the rest of the local-only models
# in priority order.
DEFAULT_MODEL = "parakeet"

# Models that import OK and pass ``MODEL_REGISTRY`` membership but are
# known to fail at ``adapter.load()`` time on the current dependency
# versions.  The startup restore logic filters these out of the
# fallback chain and from any persisted value, so a stale
# ``.selected_model=moonshine`` (or any future broken entry) does not
# silently boot the user into a non-functional model.  Adding a model
# here is a deliberate "do not auto-pick this" decision; if you fix the
# underlying adapter, remove it from this set so it becomes selectable
# again.
_BROKEN_MODELS = frozenset({"moonshine"})

# Environment-dependent availability: a model whose optional runtime is
# missing is registered but not offered (see _unavailable_optional_models).
_UNAVAILABLE_MODELS = _unavailable_optional_models()
# Never auto-restore or auto-fall-back to these.
_NOT_SELECTABLE = _BROKEN_MODELS | _UNAVAILABLE_MODELS
for _optional_name in _UNAVAILABLE_MODELS:
    # Hide, don't just grey out: selecting it would enter the endless
    # local-load retry loop with no way for the user to fix it in-app.
    MODEL_LABELS.pop(_optional_name, None)

_MODEL_FALLBACK_ORDER = ("parakeet", "qwen", "canary", "granite", "cohere")


def _first_selectable_model(registry=None) -> Optional[str]:
    """First selectable local model in startup/tray priority order."""
    reg = MODEL_REGISTRY if registry is None else registry
    blocked = _BROKEN_MODELS | _UNAVAILABLE_MODELS
    return next(
        (m for m in _MODEL_FALLBACK_ORDER if m in reg and m not in blocked),
        None,
    )


def _system_audio_loopback_hint() -> str:
    """Short loopback-device examples for warning text (OS-aware)."""
    if sys.platform == "darwin":
        return "BlackHole / Loopback"
    return "Stereo Mix / VB-Cable"


def _is_valid_system_audio_device_id(system_id, system_devices) -> bool:
    """True when ``system_id`` is a live loopback or input device id.

    A persisted/explicit system audio id can be an ordinary input device
    (for example a Loopback/Aggregate device the name heuristic does not
    match), so accept ids present in either ``list_system_audio_devices()``
    or ``list_input_devices()``. Truly stale ids are still rejected.
    """
    try:
        sid = int(system_id)
    except (TypeError, ValueError):
        return False

    def _contains(devices) -> bool:
        for entry in devices or ():
            try:
                if int(entry[0]) == sid:
                    return True
            except Exception:
                continue
        return False

    if _contains(system_devices):
        return True
    try:
        input_devices = list_input_devices()
    except Exception:
        return False
    return _contains(input_devices)


MIN_TRANSCRIPTION_DURATION_SECONDS = 0.1

# Offline outbox pacing (see ``Application._outbox_worker_loop``).
# Pending dictation files are drained one at a time; while the queue is
# empty the worker wakes on this interval (or immediately when the tray
# "Resend" action / a fresh failed save sets the wake event).
_OUTBOX_POLL_SECONDS = 5.0
# Backoff after a NON-retryable delivery failure (transient host errors
# are retried forever inside ``_transcribe_with_retry``): 15s, 30s,
# 60s, 120s, capped at 5 minutes.
_OUTBOX_FAILURE_BASE_SECONDS = 15.0
_OUTBOX_FAILURE_MAX_SECONDS = 300.0
# After this many failed attempts the file is quarantined (renamed to
# *.failed) instead of blocking every later pending dictation forever.
_OUTBOX_MAX_ATTEMPTS = 5

# Silent self-update pacing (see ``_autoupdate_worker_loop``). The
# launcher already checks once at startup; the worker waits a little so
# the two do not overlap, then checks every 30 minutes while
# Auto-update is enabled. A successful pull never restarts under the
# user's hands -- it surfaces a tray "Restart to apply update" entry.
_AUTOUPDATE_STARTUP_DELAY_SECONDS = 120.0
_AUTOUPDATE_INTERVAL_SECONDS = 30 * 60.0

# How long the tray icon stays red after the most recent ERROR-level log
# record.  Chosen to be long enough that a user glancing at the tray
# notices the flash, but short enough that listening / streaming /
# hosting states are not obscured for too long.  See
# ``_ErrorHighlightHandler`` and ``Application._mark_tray_error``.
_ERROR_HIGHLIGHT_SECONDS = 10.0

# Serializes endpoint-state read-modify-write sequences and .selected_*
# file IO. Background load/retry/liveness threads read these files while
# the Settings dialog saves them; without a lock + atomic replace a reader
# could see a half-written list and rewrite it as "[]".
_PERSIST_LOCK = threading.RLock()


def _persist_locked(fn):
    """Run ``fn`` while holding ``_PERSIST_LOCK`` (reentrant)."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _PERSIST_LOCK:
            return fn(*args, **kwargs)

    return wrapper


# --- Media file transcription ---------------------------------------------
#
# A dropped recording longer than the threshold is streamed instead of
# being decoded in one piece: the decoder yields blocks of
# ``FILE_BLOCK_SECONDS`` and each block is its own request.  That keeps
# the client's memory flat, keeps every request small enough to finish
# in seconds, and lets other dictations interleave with a long file
# instead of queueing behind one enormous upload.  There is no file
# length limit any more: the limit is the caller's patience.
FILE_STREAM_THRESHOLD_SECONDS = 300.0
FILE_BLOCK_SECONDS = 600.0


# --- Model-load state machine ---------------------------------------------
#
# Replaces the trio of booleans ``_model_is_loading`` /
# ``_api_retry_pending`` / ``_local_retry_pending`` with a single
# mutex-protected enum so concurrent callers cannot stack up daemon
# threads. See ``_load_model_background`` for the only transition site;
# ``_model_is_loading`` and ``_model_is_loaded`` are kept as read-only
# properties so callers that still read the booleans (tests, legacy
# code paths) keep working.
from enum import Enum


class LoadState(Enum):
    IDLE = "idle"             # no load started / model not loaded
    LOADING = "loading"      # ``_load`` worker is running
    LOADED = "loaded"        # ``_load`` returned successfully
    FAILED = "failed"        # terminal failure (auth cancel, hard block)
    RETRYING = "retrying"    # failed and waiting for the next scheduled retry


class _ErrorHighlightHandler(logging.Handler):
    """Turn the tray icon red for ``_ERROR_HIGHLIGHT_SECONDS`` after any ERROR.

    Hooks into the root logger so a single ``logger.error(...)`` call
    anywhere in the app (streaming chunk transcription, host start
    failure, VAD load failure, pairing error, etc.) flips the tray
    icon to red without every call site having to know about the tray.
    Recovery from the red state is automatic: a 10s timer calls
    ``Application._clear_tray_error_if_stale`` which restores the icon
    to the application's actual state.

    The handler is a no-op if the Application has not yet finished its
    ``__init__`` (so the tray is missing) -- in that case the record is
    simply dropped so startup errors still go to the log file without
    crashing the handler.
    """

    def __init__(self, app: "Application") -> None:
        super().__init__(level=logging.ERROR)
        # We hold a weak-ish reference rather than weakref.ref because the
        # Application is always a singleton at module scope; a plain
        # reference is safe and avoids surprising the weakref machinery
        # during early import.
        self._app = app

    def emit(self, record: logging.LogRecord) -> None:
        try:
            app = self._app
            # Skip if the app is not ready yet -- never let logging crash
            # the app, and never raise out of emit().
            if getattr(app, "tray", None) is None:
                return
            # While a model is loading, do NOT flip the tray to solid
            # red. ``_mark_tray_error`` calls ``tray.set_state("error")``
            # directly, which would obscure the amber "loading"
            # indicator with no way for the user to tell that the load
            # is still progressing. We still record the error time so
            # ``_update_tray_state`` can flip to the pulsing amber↔red
            # ``"loading_error"`` state and so the recovery timer is
            # wired for after the load completes / fails.
            if getattr(app, "_model_is_loading", False):
                import threading as _threading
                with getattr(app, "_error_lock", _threading.Lock()):
                    app._last_error_time = time.time()
                    # Cancel any pending recovery timer so it doesn't
                    # fire while we're still loading and restore an
                    # incorrect icon.
                    if app._error_recovery_timer is not None:
                        try:
                            app._error_recovery_timer.cancel()
                        except Exception:
                            pass
                    # Start a fresh 10s recovery timer; if the load is
                    # still in progress when it fires, the timer's
                    # ``_clear_tray_error_if_stale`` will reevaluate.
                    timer = threading.Timer(
                        _ERROR_HIGHLIGHT_SECONDS,
                        app._clear_tray_error_if_stale,
                    )
                    timer.daemon = True
                    timer.start()
                    app._error_recovery_timer = timer
                # Trigger the amber↔red pulse update without going
                # through ``_mark_tray_error`` (which would set solid
                # red).
                app._update_tray_state()
                return
            app._mark_tray_error()
        except Exception:
            # logging.Handler.emit must never raise.  Swallow.
            return


def _endpoint_host_of(url: str) -> str:
    """Extract the lowercase host from an endpoint URL/IP (or bare host)."""
    try:
        raw = str(url or "").strip()
        if not raw:
            return ""
        if "://" not in raw:
            raw = "https://" + raw
        hostname = urlsplit(raw).hostname
        if hostname:
            return hostname.strip().lower().rstrip(".")
    except Exception:
        pass
    try:
        text = str(url or "").strip()
        if "://" in text:
            text = text.split("://", 1)[1]
        text = text.split("/", 1)[0]
        if text.startswith("["):
            end = text.find("]")
            if end != -1:
                return text[1:end].strip().lower().rstrip(".")
        if ":" in text:
            text = text.rsplit(":", 1)[0]
        return text.strip().lower().rstrip(".")
    except Exception:
        return ""


def _endpoint_scope(host: str, port: int) -> str:
    """Canonical ``host:port`` key for learned-route scope matching."""
    try:
        port_value = int(port)
    except (TypeError, ValueError):
        port_value = port
    host_text = str(host or "").strip().lower().strip("[]").rstrip(".")
    return f"{host_text}:{port_value}"


OWNER_PAIRING_DISALLOWED_HINT = (
    "The host's pairing mode is on but is not accepting Owner (PC output) "
    "devices. Choose Guest, or enable 'Allow Owner (PC output) requests' in "
    "the host's Pairing Mode tray menu."
)


def _pairing_begin_failure_message(
    candidates: list[str],
    errors: list[str],
    *,
    requested_role: str = "guest",
    owner_blocked: bool = False,
) -> str:
    """Build the client error shown when every ``/pair/begin`` attempt failed.

    Server messages are preserved verbatim; when the Owner role was refused
    with 403 (``pair_role_not_allowed``) an actionable hint is appended
    instead of rewording the host error.
    """
    detail = "\n".join(errors) or "No host address responded."
    message = (
        "Could not pair with the host.\nTried:\n"
        + "\n".join(candidates)
        + "\n\n"
        + detail
    )
    owner_role = str(requested_role or "").strip().lower() == "owner"
    if (
        owner_blocked
        or "pair_role_not_allowed" in detail
        or (owner_role and "HTTP 403" in detail)
    ):
        message += "\n\n" + OWNER_PAIRING_DISALLOWED_HINT
    return message


class Application:
    def __init__(self) -> None:
        self.config = load_config()
        setup_logging(self.config.app.log_level)
        self.logger = get_logger(__name__)

        # Load persisted model. Priority:
        #   1. user_prefs.session.active_model  (canonical, survives
        #      even if .selected_model is deleted)
        #   2. .selected_model                  (legacy fallback)
        #   3. config.yaml active               (developer default)
        #   4. first available local model      (last-resort fallback,
        #      NEVER silently pick moonshine)
        #
        # The previous implementation fell back to the config default
        # which is hard-coded to ``moonshine``; if the persistence
        # layer ever hiccuped (transient file error, partial write),
        # the user would see moonshine load instead of their last
        # working model. ``moonshine`` in particular is broken in this
        # tree (see the moonshine adapter notes), which made the
        # fallback visibly destructive.  Falling back to the first
        # available *local* model keeps the user on a working
        # transcription path and matches the tray's model order.
        try:
            prefs = load_user_prefs()
            user_model = prefs.session.active_model
        except Exception as exc:
            self.logger.warning(
                "Could not load user_prefs (using fallback chain): %s", exc
            )
            user_model = None
        # Strip stale or broken entries from each layer of the chain.
        # A user_prefs entry of "moonshine" would otherwise survive
        # even after we fixed moonshine, because the *adapter* still
        # imports cleanly -- only its ``load()`` blows up.
        if user_model and (
            user_model not in MODEL_REGISTRY or user_model in _NOT_SELECTABLE
        ):
            self.logger.warning(
                "Ignoring stale user_prefs.session.active_model=%r "
                "(not selectable: not in MODEL_REGISTRY or in "
                "_NOT_SELECTABLE=%s)",
                user_model, sorted(_NOT_SELECTABLE),
            )
            user_model = None
        legacy_persisted = self._load_persisted("model", "")
        if legacy_persisted and (
            legacy_persisted not in MODEL_REGISTRY
            or legacy_persisted in _NOT_SELECTABLE
        ):
            self.logger.warning(
                "Ignoring stale .selected_model=%r "
                "(not in MODEL_REGISTRY or in _NOT_SELECTABLE=%s)",
                legacy_persisted, sorted(_NOT_SELECTABLE),
            )
            legacy_persisted = ""
        # If the config.yaml default is itself broken (e.g. someone
        # ships the tree with the default still pointing at moonshine
        # before this fix lands), don't propagate that into the
        # fallback chain -- pick a working model instead.
        config_default = self.config.model.active
        if config_default in _NOT_SELECTABLE:
            self.logger.warning(
                "config.yaml active=%r is in _NOT_SELECTABLE=%s; "
                "ignoring it in the restore chain",
                config_default, sorted(_NOT_SELECTABLE),
            )
            config_default = ""
        chosen = user_model or legacy_persisted or config_default
        if chosen in MODEL_REGISTRY and chosen not in _NOT_SELECTABLE:
            self.config.model.active = chosen
            self.logger.info(
                "Restored active model: %s (source=%s)",
                chosen,
                "user_prefs" if user_model else (
                    ".selected_model" if legacy_persisted else "config.yaml"
                ),
            )
        else:
            # Everything we tried is invalid. Pick the first available
            # *working* local model so the user lands on *something*
            # usable, and log the choice loudly.  The priority order
            # matches the tray menu's "Model" submenu.
            fallback = _first_selectable_model()
            if fallback is None:
                # Absolute last resort -- no local models are
                # registered, which would mean an import-time
                # failure. Keep whatever config.model.active is
                # (still invalid, but at least visible in the tray).
                self.logger.error(
                    "No working local models available in MODEL_REGISTRY; "
                    "keeping invalid config.model.active=%r",
                    self.config.model.active,
                )
            else:
                self.logger.warning(
                    "Saved model %r is not selectable; "
                    "falling back to first available local model: %s",
                    chosen, fallback,
                )
                self.config.model.active = fallback
                # Mirror the fallback into user_prefs so the next
                # launch lands on this model without going through
                # the fallback chain again.
                try:
                    update_user_pref(active_model=fallback)
                except Exception:
                    self.logger.debug("Could not persist fallback active_model")
                self._persist("model", fallback)

        # Load persisted cohere language
        saved_lang = self._load_persisted("cohere_language", "")
        if saved_lang:
            self.config.model.cohere.language = saved_lang

        self.state = StateManager()
        try:
            _startup_prefs = load_user_prefs()
        except Exception:
            _startup_prefs = None
        _startup_source = getattr(_startup_prefs, "input_source", SOURCE_MIC)
        if _startup_source not in INPUT_SOURCES:
            _startup_source = SOURCE_MIC
        _startup_system_id = getattr(
            _startup_prefs, "system_audio_device_id", None
        )
        self.audio = AudioCapture(
            sample_rate=self.config.audio.sample_rate,
            source_mode=_startup_source,
            system_device_id=_startup_system_id,
        )
        self.vad = VADManager(
            sensitivity=self.config.vad.sensitivity,
            frame_size=self.config.vad.frame_size,
        )
        # Load hotkey entries (dynamic list with legacy migration).
        from src import hotkey_prefs as _hotkey_prefs

        hotkey_combos, hotkey_ptt = _hotkey_prefs.load_entries(
            PROJECT_ROOT,
            self.config.hotkey,
            log=self.logger,
        )
        self._hotkey_toggles = list(hotkey_combos)
        self._hotkey_ptt = hotkey_ptt
        self._sync_hotkey_config_mirrors(hotkey_combos, hotkey_ptt)
        self.hotkey = HotkeyManager(
            combos=list(hotkey_combos),
            ptt_combo=hotkey_ptt,
        )
        # Who started the current recording: "toggle", "ptt", or None.
        # PTT release must never stop a toggle-started session.
        self._recording_source: Optional[str] = None

        # Restore the Remote Mode output destination BEFORE building the
        # api_endpoint load kwargs below. A persisted "host" used to be
        # read too late: startup built the adapter with "client" while
        # the app suppressed its own local paste, so the first dictation
        # of a session went nowhere (the host never received the
        # output=host header).
        self._remote_client_output_destination = self._load_persisted(
            "remote_client_output_destination",
            "client",
        ).strip().lower() or "client"

        # Repair legacy pairings that stored a Tailscale route as the
        # primary: promote a valid LAN/config route before the endpoint
        # kwargs are built for model load. Idempotent and cheap.
        try:
            self._promote_non_tailscale_primary()
        except Exception:
            self.logger.debug(
                "Startup primary endpoint promotion check failed",
                exc_info=True,
            )

        load_kwargs = self._build_load_kwargs_for_model(
            self.config.model.active
        )

        self.transcription = TranscriptionService(
            model_name=self.config.model.active,
            device=self.config.model.device,
            **load_kwargs,
        )
        self.history = HistoryManager(max_entries=self.config.history.max_entries)
        # Share this instance with the API server module: remote-client
        # chunks pasted on the host must land in the SAME manager the
        # tray reads. A second manager on the same history.json file
        # overwrote the other's entries on every save (last writer
        # wins), which made History entries seemingly vanish.
        try:
            from src import api_server as _api_module

            _api_module.set_history_manager(self.history)
            # Remote dictation pasted on this host must also appear in
            # Copy Last / the island / the tray History immediately; the
            # shared manager stores it, this refreshes the UI.
            _api_module.set_host_history_changed_callback(
                self._on_host_history_changed
            )
        except ImportError:
            # API dependencies not installed; the server falls back to
            # its own lazy instance if hosting is ever enabled.
            self.logger.debug("api_server not importable; host history not shared")
        self.host = HostedApiServer()
        self.host.set_on_request_event(self._on_api_request_event)
        self.tray = SystemTray(
            history=self.history,
            model_name=self.config.model.active,
            model_labels=MODEL_LABELS,
            on_start_recording=self._start_recording,
            on_stop_recording=self._stop_recording,
            on_abort_recording=self._abort_recording,
            can_abort_recording=lambda: (
                self.state.state == AppState.RECORDING
                or self._pending_streaming_start
                or self._pending_enable_after_load
            ),
            on_unload_model=self._unload_model_until_next_use,
            is_model_loaded=lambda: self.transcription.is_model_loaded,
            is_model_loading=lambda: self._model_is_loading,
            on_toggle_recording=self._on_hotkey,
            on_select_mic=self._select_mic,
            on_select_model=self._select_model,
            on_quit=self.shutdown,
            on_select_cohere_lang=self._select_cohere_language,
            get_cohere_lang=self._get_cohere_language,
            cohere_languages=cohere.SUPPORTED_LANGUAGES,
            on_set_hf_token=self._show_hf_token_dialog,
            has_hf_token=self._has_hf_token,
            on_set_hotkey=self._show_hotkey_dialog,
            on_toggle_streaming=self._toggle_streaming_mode,
            can_toggle_streaming=self._can_toggle_streaming,
            on_toggle_api_hosting=self._toggle_api_hosting,
            is_api_hosting_enabled=self._is_api_hosting_enabled,
            get_api_endpoint=self._get_api_endpoint,
            on_set_api_endpoint=self._show_api_endpoint_dialog,
            get_api_endpoint_target=self._get_api_endpoint_target,
            on_pair_new_device=self._show_pair_new_device_dialog,
            on_manage_paired_devices=self._show_paired_devices_dialog,
            get_pairing_mode=self._get_pairing_mode_for_tray,
            on_enable_pairing_mode=self._on_tray_enable_pairing_mode,
            on_disable_pairing_mode=self._set_pairing_mode_disabled,
            on_set_pairing_allow_owner=self._set_pairing_allow_owner,
            on_pair_with_host=self._show_pair_with_host_dialog,
            is_paired_with_host=self._is_paired_with_host,
            on_disconnect_from_host=self._disconnect_from_host,
            on_toggle_remote_client_output=self._toggle_remote_client_output,
            is_remote_client_output_host_enabled=self._is_remote_client_output_host,
            get_api_host_bind_options=self._get_api_host_bind_options,
            get_api_host_bind=self._get_api_host_bind,
            on_select_api_host_bind=self._select_api_host_bind,
            # Settings dialog + tray tooltip timestamp
            on_open_settings=self._show_settings_dialog,
            get_autoupdate_last_applied=self._get_autoupdate_last_applied_label,
            on_transcribe_file=self._show_transcribe_file_dialog,
            on_resend_pending=self._resend_pending_now,
            get_pending_count=self._pending_audio_count,
            on_restart_to_update=self._restart_to_apply_update,
            get_restart_update_label=self._get_restart_update_label,
        )

        self._silence_threshold_samples = int(
            effective_silence_threshold(self.config.vad.silence_threshold)
            * self.config.audio.sample_rate
        )
        self._vad_thread: threading.Thread | None = None
        self._level_thread: threading.Thread | None = None
        self._running = False
        # Hosting state the current tray menu was built with; see
        # _sync_tray_menu_hosting_state().
        self._tray_menu_hosting_state: Optional[bool] = None
        self._tray_menu_hosting_pending: Optional[bool] = None
        self._last_transcription: str = ""
        # Batch/file transcriptions can overlap: the user may start a new
        # recording while the previous request is still running. The state
        # returns to IDLE only when the last one finishes.
        self._inflight_transcriptions = 0
        self._inflight_lock = threading.Lock()
        # Reason the last media file could not be decoded (shown in the UI).
        self._last_decode_error: str = ""
        self._last_activity_time: float = time.time()
        self._auto_unload_minutes = self.config.model.auto_unload_minutes
        self._model_is_loaded: bool = False
        # Single mutex-protected state for the model-load lifecycle.
        # All transitions go through ``_load_model_background`` /
        # the ``_load`` worker; reads go through the properties
        # ``_model_is_loading`` (LOADING) and ``_model_is_loaded``
        # (LOADING.succeeded -> True). Replaces the previous trio of
        # booleans ``_model_is_loading`` / ``_api_retry_pending`` /
        # ``_local_retry_pending`` that left a window between
        # "exception caught" and "retry thread spawned" in which a
        # parallel caller could start another ``_load`` worker, which
        # was the root cause of "Loading model: api_endpoint" spamming
        # the client log 20x in one second.
        self._load_state: LoadState = LoadState.IDLE
        self._load_state_lock = threading.Lock()
        # Deferred/safe dictation-language reload state (see
        # ``_apply_dictation_language_change`` / ``_maybe_apply_pending_language``).
        self._pending_language_reload: Optional[dict] = None
        self._language_reload_in_progress: bool = False
        # Set during shutdown so any pending retry thread using
        # ``_shutdown_event.wait(timeout=delay)`` wakes immediately
        # instead of sleeping for the full delay and re-triggering
        # loads after "Shutdown complete" was logged.
        self._shutdown_event = threading.Event()
        # Offline outbox: dictation from previous runs that never made
        # it through lives in ``transcripts/pending_*.wav`` and is
        # drained by a daemon worker (``_outbox_worker_loop``). The
        # wake event shortens the poll interval -- set by the tray
        # "Resend" action and by a fresh failed-audio save.
        self._outbox_wake = threading.Event()
        self._outbox_thread: threading.Thread | None = None
        # Silent self-update state: short SHA of the last pulled commit
        # that still needs a restart to take effect ("" = nothing
        # pending). The tray shows "Restart to apply update (<sha>)"
        # while set.
        self._update_restart_sha: str = ""
        self._restart_in_progress = False
        self._autoupdate_thread: threading.Thread | None = None
        # "Was loading before ready" — set True when the app enters
        # the LOADING state from any non-LOADED state and cleared when
        # leaving LOADING (to LOADED or RETRYING). The LOADED
        # transition plays a short ``winsound.Beep`` only when this
        # flag was True, so a fast first-time load at startup still
        # beeps (helpful for the user who pressed the hotkey) but a
        # redundant re-load after the model was already in memory
        # does not beep twice.
        self._was_loading_before_ready: bool = False
        # If the user toggles the recording hotkey while the model is
        # still loading (LOADING or client host-loading), record the
        # request so the ``_load`` worker auto-enables recording once
        # the LOADED transition fires. See ``_maybe_trigger_pending_enable``.
        self._pending_enable_after_load: bool = False
        self._client_is_connecting: bool = False
        # Set when this app is a client in api_endpoint mode and the
        # host responded to /health with model_loaded=false. The amber
        # "loading" tray state is shown until the host's model finishes
        # loading -- see ``_update_tray_state``.
        self._client_host_loading: bool = False
        # Legacy retry-guard flags, kept as readable booleans for tests
        # that still assert them (test_post_c72fcad_fixes.py). They are
        # now derived from ``_load_state``; setting them externally has
        # no effect on the state machine.
        self._api_retry_pending: bool = False
        # Last connect error string for the api_endpoint client.  Shown
        # in the tray tooltip on hover so the user knows whether the
        # tray's red phase means "host timed out" vs "host refused"
        # vs "DNS name unknown".  Cleared on a successful connect.
        self._last_client_connect_error: Optional[str] = None
        # Local-model load retry mirror (kept for legacy tests).
        self._local_retry_pending: bool = False
        self._model_load_event = threading.Event()
        self._auth_prompt = AuthPrompt()
        # Monotonic token for "which load attempt is current". A user
        # cancel bumps it; the worker that loses the race unloads its
        # adapter instead of publishing readiness.
        self._load_generation: int = 0
        self._active_load_generation: int = 0
        self._load_worker_thread: Optional[threading.Thread] = None
        self._endpoint_reconnect_thread: Optional[threading.Thread] = None
        # Persisted: pre-load the model during startup? Off means the
        # app boots with no model in RAM/VRAM and loads on first use.
        try:
            self._load_model_on_startup = bool(
                load_user_prefs().load_model_on_startup
            )
        except Exception:
            self._load_model_on_startup = True

        # Cross-thread dialog queue: pystray callbacks put callables here,
        # and the main thread loop processes them so tkinter runs on the
        # correct thread (required for keyboard input in Entry widgets).
        self._dialog_queue: queue.Queue[Callable] = queue.Queue()
        self._dialog_results: dict[int, threading.Event] = {}
        self._settings_dialog = None
        # Pairing-mode modeless UI state. Tray callbacks only set the
        # requested event and return; the main loop pumps/opens the Tk
        # windows on the main thread.
        self._pairing_window_requested = threading.Event()
        self._pairing_mode_window = None
        self._pairing_request_popup = None
        self._pairing_popup_session_id: Optional[str] = None
        self._pairing_popup_seen: set[str] = set()
        self._pairing_mode_preset: Optional[str] = None
        self._pairing_ui_dirty: bool = False
        # Set by a tray preset enable so an already-open Pairing Mode window
        # stops turning the mode off when it is closed.
        self._pairing_window_keep_on_close: bool = False

        # Streaming-mode (paste-as-we-go) state. Chunks are intentionally
        # large so the ASR sees full sentences (better punctuation/context)
        # instead of 2-6s fragments. A chunk is finalized when either the
        # hard cap (``_streaming_chunk_seconds``) is reached or the audio
        # ends with a trailing silence of ``_streaming_silence_seconds``
        # after the last speech burst (a natural pause / sentence boundary);
        # at least ``_streaming_min_chunk_seconds`` of new audio must have
        # accumulated before a cut is even considered. Audio below
        # ``_streaming_silence_rms_threshold`` (RMS) counts as silence.
        # Streaming cadence -- tuned for SNAPPY remote dictation. The
        # dominant perceived delay is waiting for a cut point: trailing
        # silence (was 4s), then the hard cap (was 20s!) before any text
        # appeared during continuous speech, plus the worker poll
        # interval quantizing every cut. Remote inference adds ~0.3-0.7s
        # per chunk, so worst-case text-after-speech was ~5s; now ~1.5s
        # typical / ~10s absolute ceiling during unbroken speech.
        self._streaming_chunk_seconds: float = 10.0
        self._streaming_min_chunk_seconds: float = 1.5
        self._streaming_worker_interval: float = 0.25
        self._streaming_silence_seconds: float = 2.5
        self._streaming_silence_rms_threshold: float = 0.01
        self._streaming_thread: threading.Thread | None = None
        self._streaming_lock = threading.Lock()
        self._streaming_transcribe_lock = threading.Lock()
        self._streaming_finalize_lock = threading.RLock()
        self._streaming_processed_samples: int = 0
        self._streaming_text_parts: list = []
        self._streaming_stop_event = threading.Event()
        self._streaming_active: bool = False
        self._streaming_session_id: int = 0
        self._streaming_retry_ranges: dict[int, tuple[int, int, Optional[str], bool]] = {}
        # Sessions the user explicitly ABORTED. A native transcribe call
        # cannot be cancelled once started, so its late result arrives
        # after the session id has moved on. Without this marker the
        # worker treats that as "idle recovery" and writes the discarded
        # chunk to the outbox -- exactly what Abort must never do.
        self._aborted_stream_sessions: set[int] = set()
        self._streaming_finalize_thread: threading.Thread | None = None
        # Session id the registered finalizer currently owns. Lets a new
        # stop distinguish "true duplicate of the same session" (skip)
        # from "older finalization still in flight" (run detached instead
        # of silently dropping the new session's dictated text).
        self._streaming_finalize_session: int | None = None

        # Host liveness monitor (api_endpoint clients): probes /health
        # every interval while the adapter reports loaded, so a host that
        # went away flips the tray to "connecting" instead of staying
        # green while every /asr POST black-holes.
        self._host_liveness_thread: threading.Thread | None = None
        self._host_liveness_interval: float = 30.0

        # Pending streaming start: in streaming mode, audio capture is deferred
        # until the model is fully loaded. The user can cancel the pending
        # start with another hotkey/stop press via the cancel event below.
        self._pending_streaming_start: bool = False
        self._pending_streaming_cancel_event: threading.Event = threading.Event()
        self._pending_streaming_thread: threading.Thread | None = None

        self.state.add_callback(self._on_state_change)

        # Floating always-on-top control window. None until the user
        # toggles it on from the tray Settings menu.
        self._floating_controller: Optional[FloatingController] = None
        self._batch_preview = None
        self._remote_text_sending = False
        self._request_progress = RequestProgress()
        self._floating_visible: bool = False

        # --- Error highlight on the tray icon ---------------------------
        # When ANY part of the app logs an ERROR level message (streaming
        # chunk failure, host start failure, VAD load failure, pairing
        # error, etc.) a logging Handler bumps ``_last_error_time`` and
        # flips the tray icon to red ("error" state) immediately.  A
        # 10-second recovery timer clears the red back to the actual app
        # state once 10s of silence have passed; any fresh ERROR during
        # the window resets the timer so a sustained stream of failures
        # keeps the icon pinned red until the failures actually stop.
        # The window is 10s because that is short enough for the user to
        # not lose track of the active state (listening / ready / idle)
        # and long enough to glance at the tray and notice the red flash
        # even if the error log scrolled away in seconds.
        self._last_error_time: float = 0.0
        self._error_lock = threading.Lock()
        self._error_recovery_timer: Optional[threading.Timer] = None
        # Wire the handler in once the logger is ready (this runs early
        # in __init__ so all subsequent log records are observed).
        logging.getLogger().addHandler(_ErrorHighlightHandler(self))

    # --- Model-load state machine: backward-compat properties ---------------
    # ``_model_is_loading`` used to be a plain boolean attribute. The new
    # state machine holds the truth in ``_load_state`` (with
    # ``_load_state_lock``); these properties keep the public read surface
    # stable so call sites (and tests) that still read the booleans keep
    # working. Writing them directly is *ignored* except where the legacy
    # tests assert it — those tests now go through ``_set_load_state``
    # which is the only safe mutator.
    @property
    def _model_is_loading(self) -> bool:
        return self._load_state == LoadState.LOADING

    @_model_is_loading.setter
    def _model_is_loading(self, value: bool) -> None:
        # Legacy callers (force-unload, error paths, tests) still write
        # the boolean. Translate to ``_set_load_state`` so the rest of
        # the app observes a single source of truth. Setting False
        # without further context maps to IDLE; setting True starts a
        # LOADING cycle *cosmetically* (the actual ``_load`` worker is
        # launched separately by ``_load_model_background`` — this
        # setter only reflects the state, it does not spawn work).
        # Defensive: tests construct Application via __new__ and skip
        # __init__, so the lock may not exist yet. In that case we
        # cache the value on the instance directly so the next read
        # works without crashing — the state machine is only
        # consistent once __init__ has run.
        lock = getattr(self, "_load_state_lock", None)
        if lock is None:
            # Pre-init or test path: store directly. ``_load_state`` is
            # a plain instance attribute (not a property), so direct
            # assignment is safe and does not recurse into this
            # property's setter.
            self._load_state = (
                LoadState.LOADING if value else LoadState.IDLE
            )
            return
        with lock:
            if value:
                if self._load_state not in (
                    LoadState.LOADING, LoadState.LOADED,
                ):
                    self._load_state = LoadState.LOADING
                    self._was_loading_before_ready = True
            else:
                if self._load_state == LoadState.LOADING:
                    self._load_state = LoadState.IDLE

    @property
    def _is_retry_pending(self) -> bool:
        """True if a background retry thread is sleeping before re-load."""
        return self._load_state == LoadState.RETRYING

    def _set_load_state(self, new_state: LoadState) -> None:
        """Mutate ``_load_state`` under the lock; mirror legacy booleans.

        This is the single safe mutator for the state machine.
        ``_load_model_background`` and the ``_load`` worker use it so
        all transitions are serialized. Legacy booleans
        (``_api_retry_pending``, ``_local_retry_pending``) are mirrored
        here so tests that read them keep passing.
        """
        with self._load_state_lock:
            prev = self._load_state
            self._load_state = new_state
            # Mirror legacy booleans.
            self._api_retry_pending = (
                new_state == LoadState.RETRYING
                and self.config.model.active == "api_endpoint"
            ) if hasattr(self, "config") else False
            self._local_retry_pending = (
                new_state == LoadState.RETRYING
                and getattr(self, "config", None) is not None
                and self.config.model.active != "api_endpoint"
            )
            # "Was loading" tracking: true once we have entered LOADING
            # from a non-LOADED state; cleared when leaving LOADING
            # for LOADED (so the beep fires) or RETRYING (we will set
            # it again on the next LOADING).
            if new_state == LoadState.LOADING and prev != LoadState.LOADED:
                self._was_loading_before_ready = True
            if new_state == LoadState.LOADED:
                self._was_loading_before_ready = False

    def _mark_tray_error(self) -> None:
        """Bump the error timestamp and flip the tray icon to red.

        Thread-safe; called from the logging handler on whatever thread
        emitted the ERROR record.  Recurring errors extend the red
        window instead of being throttled, because the user wants to see
        that the failure stream is ongoing, not just that it failed
        once and then succeeded.
        """
        now = time.time()
        with self._error_lock:
            self._last_error_time = now
            # Cancel the pending recovery timer so a sustained stream of
            # failures keeps the icon red until they stop for 10s.
            if self._error_recovery_timer is not None:
                try:
                    self._error_recovery_timer.cancel()
                except Exception:
                    pass
                self._error_recovery_timer = None
            timer = threading.Timer(
                _ERROR_HIGHLIGHT_SECONDS, self._clear_tray_error_if_stale
            )
            timer.daemon = True
            timer.start()
            self._error_recovery_timer = timer
        # Flip the icon to red immediately.  This deliberately overrides
        # listening / recording / hosting states briefly so the user can
        # see something went wrong even while audio is being captured;
        # the recovery timer restores the actual state after the 10s
        # silence window.
        try:
            self.tray.set_state("error")
        except Exception:
            self.logger.debug("Failed to flip tray icon to error state", exc_info=True)

    def _clear_tray_error_if_stale(self) -> None:
        """After 10s of ERROR silence, restore the tray icon to actual state.

        Runs on the recovery-timer thread.  If a newer error arrived
        between this timer being scheduled and firing, mark_tray_error
        has already cancelled this timer and started a fresh one -- so we
        only clear when no new errors have happened within the window.
        """
        with self._error_lock:
            # Already superseded by a newer error / newer timer.
            if self._error_recovery_timer is None:
                return
            # Sanity: only clear once the window has actually elapsed.
            if time.time() - self._last_error_time < _ERROR_HIGHLIGHT_SECONDS:
                return
            self._error_recovery_timer = None
        try:
            self._update_tray_state()
        except Exception:
            self.logger.debug("Failed to restore tray icon after error window", exc_info=True)

    def _sync_tray_menu_hosting_state(self) -> None:
        """Rebuild the tray menu whenever hosting start/stop changes it.

        The tray menu items ("Turn on..." / "Turn off" and the Endpoint
        line) are evaluated when pystray builds the menu, while
        ``tray.set_state`` only swaps the icon image.  Starting or
        stopping hosting outside a menu callback (startup restore,
        pairing-dialog auto-enable, watchdog transitions) therefore left
        the stale "Turn on..." entry next to an already-orange hosting
        icon; clicking it then toggled the live server OFF.  Track the
        hosting state the current menu was built with and rebuild once
        whenever it changes.  Runs at the top of ``_update_tray_state``
        so early-return branches (loading / error window) cannot skip it.
        """
        try:
            tray = getattr(self, "tray", None)
            host = getattr(self, "host", None)
            if tray is None or host is None:
                return
            hosting_now = bool(getattr(host, "is_running", False))
            previous = getattr(self, "_tray_menu_hosting_state", None)
            if previous is not hosting_now:
                # Rebuilding the native Win32 menu from a worker/liveness
                # thread can race TrackPopupMenuEx on pystray's thread.
                # Queue the rebuild for the main loop; on the main thread
                # rebuild immediately.
                self._tray_menu_hosting_pending = hosting_now
                if threading.current_thread() is threading.main_thread():
                    self._flush_tray_menu_hosting_sync()
        except Exception:
            logger = getattr(self, "logger", None)
            if logger is not None:
                logger.debug(
                    "Could not sync tray menu after hosting state change",
                    exc_info=True,
                )

    def _flush_tray_menu_hosting_sync(self) -> None:
        """Main-thread half of the hosting tray-menu rebuild."""
        pending = getattr(self, "_tray_menu_hosting_pending", None)
        if pending is None:
            return
        try:
            tray = getattr(self, "tray", None)
            host = getattr(self, "host", None)
            if tray is None or host is None:
                return
            current = bool(getattr(host, "is_running", False))
            if pending != current:
                self._tray_menu_hosting_pending = None
                return
            # Rebuild first; only remember the state once the menu rebuild
            # succeeded so a transient failure is retried on the next pass.
            tray.update_menu()
            self._tray_menu_hosting_state = pending
            self._tray_menu_hosting_pending = None
        except Exception:
            logger = getattr(self, "logger", None)
            if logger is not None:
                logger.debug(
                    "Could not sync tray menu after hosting state change",
                    exc_info=True,
                )

    def _update_tray_state(self) -> None:
        """Update tray icon based on current app state.

        Honors the recent-error window: if an ERROR-level log message
        was emitted within the last ``_ERROR_HIGHLIGHT_SECONDS`` seconds,
        the tray stays red (``"error"``) and this function is a no-op
        for icon state.  The recovery timer calls this again once the
        silence window elapses so the icon returns to the actual app
        state.  Without this, a state change caused by a status update
        (e.g. model loaded) would immediately clear the red flash the
        user just saw, defeating the purpose of the highlight.

        Exception: while a model is loading, the user must see the
        loading state (amber, or pulsing amber↔red if there is a
        recent error).  Suppressing the loading indicator just because
        a transient ``logger.error`` fired from some other subsystem
        (e.g. the hotkey health monitor) leaves the user staring at a
        red icon with no idea whether the load is still progressing
        or has failed.  When ``_model_is_loading`` is True the error
        window is signaled as a *pulse* (``"loading_error"``), not as
        a block on the loading state.
        """
        # Keep the menu's hosting labels in sync before any of the
        # early-return branches below (loading / host_loading / error
        # window) can skip the rest of this method.
        self._sync_tray_menu_hosting_state()

        # When a model is actively loading, the loading state wins
        # over the error window. Without this, a transient
        # logger.error anywhere in the app (hotkey health check,
        # VAD init, etc.) during the 10s error window would hide
        # the amber "loading" indicator and replace it with solid
        # red -- which reads to the user as "loading failed" even
        # though the load is still progressing.
        if self._model_is_loading:
            if self.config.model.active == "api_endpoint":
                # Client probing a remote host. Here "loading" does NOT
                # mean this client is loading a local model — it means
                # the adapter is pinging /health. The amber "loading"
                # colour would be misleading: the user asked "host is
                # not available at the time -> just say that and keep
                # trying to connect". Show the calm light-blue
                # connecting pulse ("Connecting to host..."), or the
                # static gray host_loading if a previous probe already
                # confirmed the host is warming up its model. A recent
                # error still wins as the amber↔red pulse so real
                # failures are never hidden.
                if getattr(self, "_client_host_loading", False):
                    if self._is_in_error_window():
                        self.tray.set_state("loading_error")
                    else:
                        self.tray.set_state("host_loading")
                elif self._is_in_error_window():
                    self.tray.set_state("loading_error")
                elif getattr(self, "_last_client_connect_error", None):
                    # A probe already FAILED (host unreachable / refused /
                    # timed out) and we are waiting out the retry delay:
                    # show solid red so "not going good" is unmistakable.
                    # The old gray-red-blue pulse read as "still fine".
                    self.tray.set_state(
                        "client_disconnected",
                        error=getattr(self, "_last_client_connect_error", None),
                    )
                else:
                    self.tray.set_state(
                        "client_connecting",
                        error=None,
                    )
            elif self._is_in_error_window():
                self.tray.set_state("loading_error")
            else:
                self.tray.set_state("loading")
            self._update_floating_state()
            return

        # Host model loading (client-side only): the host responded to
        # Client is paired to a host whose /health said model_loaded=false.
        # This is a transient state of the *host*, not of the client
        # itself -- the client has no model to load and no audio to
        # transcribe yet. The amber ``loading`` colour would be
        # misleading (it suggests *this* client is loading a local
        # model). Use a static gray ``host_loading`` instead so the
        # icon visually reads as "nothing happening here" while the
        # tooltip tells the user the host is still warming up. If the
        # host reports a recent error too, fall back to the pulsing
        # ``loading_error`` so the red flag still shows up.
        if getattr(self, "_client_host_loading", False) and not self._model_is_loaded:
            if self._is_in_error_window():
                self.tray.set_state("loading_error")
            else:
                self.tray.set_state("host_loading")
            self._update_floating_state()
            return

        # Keep the red icon visible while the error window is active.
        # The recovery timer is the only path that should call this
        # with the window already elapsed -- but other callers (the
        # model-load callback, the hotkey thread) must not stomp on
        # the red flash until 10s of silence have actually passed.
        if self._is_in_error_window():
            # Still inside the 10s error window; leave the icon red.
            # Don't touch the floating state mirror either -- it's
            # already been told we're in error state and will be
            # restored by the timer.
            return

        if self.state.state == AppState.RECORDING:
            # When the active model is ``api_endpoint`` the audio is being
            # sent to a remote host for transcription. Show a distinct
            # blue-pulsing state so the user understands the tray icon is
            # not the usual local-dictation green -- their audio is
            # leaving this machine and the host is doing the work.
            if self.config.model.active == "api_endpoint":
                if self._client_is_connecting and not self._model_is_loaded:
                    # The host went away MID-DICTATION (chunk POSTs are
                    # failing): red beats green -- the user must see the
                    # session is dead, not keep talking into it.
                    self.tray.set_state(
                        "client_disconnected",
                        error=getattr(self, "_last_client_connect_error", None),
                    )
                else:
                    self.tray.set_state("api_listening")
            else:
                self.tray.set_state("listening")
        elif self.state.state == AppState.ERROR:
            self.tray.set_state("error")
        elif self.state.state == AppState.PROCESSING:
            self.tray.set_state("processing")
        elif self._model_is_loading:
            self.tray.set_state("loading")
        elif self._client_is_connecting:
            # Host unreachable and retrying: solid red -- the user asked
            # for an unmistakable "not going good" signal instead of the
            # ambiguous gray-red-blue cycle. The error string (if any)
            # is stashed so a tray hover shows WHY (refused vs timeout).
            self.tray.set_state(
                "client_disconnected",
                error=getattr(self, "_last_client_connect_error", None),
            )
        elif self.host.is_running:
            # Hosting is teal regardless of model-loaded so the user can see
            # at-a-glance that the API is exposed; recording still beats it.
            self.tray.set_state("api_hosting")
        elif self.config.model.active == "api_endpoint" and self._model_is_loaded:
            self.tray.set_state("api_ready")
        elif self._model_is_loaded:
            self.tray.set_state("ready")
        else:
            self.tray.set_state("idle")

        # Mirror the new state to the floating window if it's open.
        self._update_floating_state()

    def _is_in_error_window(self) -> bool:
        """True if a recent ERROR has the tray pinned red.

        Defensive against being called before ``__init__`` has wired up
        the error-tracking fields: ``getattr`` defaults keep us safe
        when tests construct ``Application`` via ``__new__``.
        """
        last = getattr(self, "_last_error_time", 0.0)
        if not last:
            return False
        return (time.time() - last) < _ERROR_HIGHLIGHT_SECONDS

    # ----------------- Text filter helpers -----------------

    def _active_text_filter_labels(self) -> Optional[List[str]]:
        """Return the set of text filter labels enabled in user_prefs.

        ``None`` means "no filters enabled" (the filter pipeline treats
        ``None`` as a no-op, leaving text untouched); an empty list
        would also be a no-op. A populated list runs only those filters.
        """
        try:
            prefs = load_user_prefs()
        except Exception:
            self.logger.debug("Could not load user_prefs for filter lookup")
            return None

        active: list[str] = []
        # Each registry entry names the boolean user_prefs attribute that
        # enables it; the label (the key apply_text_filters matches on)
        # is looked up from the registry so there is exactly one copy of
        # the text. If a future filter has different semantics, this is
        # the place to teach the loader about it.
        for attr in ("filter_filler_uh",):
            if not bool(getattr(prefs, attr, False)):
                continue
            label = label_for_pref(attr)
            if label:
                active.append(label)
        return active if active else None

    def _apply_text_filters(self, text: str) -> str:
        """Apply the user-enabled post-processing filters to ``text``."""
        if not text:
            return text
        try:
            return apply_text_filters(
                text, enabled_filters=self._active_text_filter_labels()
            )
        except Exception:
            self.logger.exception("Text filter pipeline failed")
            return text
            self.tray.set_state("idle")

    def _on_state_change(self, old_state: AppState, new_state: AppState) -> None:
        # Hotkey, PTT, tray and island all use this state machine. Always mirror
        # actual recording/processing intent, even during a tray error flash.
        self._update_floating_state()
        self._update_tray_state()

    def _on_hotkey(self) -> None:
        self._last_activity_time = time.time()  # Reset activity timer on hotkey press

        # If a streaming start is pending, another hotkey press cancels it
        # instead of being swallowed by the IDLE state branch below.
        if self._pending_streaming_start:
            self.logger.info("Hotkey pressed: cancelling pending streaming start")
            self._cancel_pending_streaming_start()
            return

        # A batch recording queued while the model was loading must also
        # be cancellable with the toggle. Previously the second press
        # fell through to "start recording" again and left the queued
        # enable armed, so the microphone opened by itself when the load
        # finished even though the user had pressed Stop.
        if self._pending_enable_after_load:
            self.logger.info(
                "Hotkey pressed: cancelling queued recording request"
            )
            self._pending_enable_after_load = False
            return

        current_state = self.state.state
        if current_state == AppState.RECORDING:
            self.logger.info("Hotkey pressed: stopping recording")
            self._stop_recording()
        elif current_state in (AppState.IDLE, AppState.PROCESSING):
            if current_state == AppState.PROCESSING:
                if not self._can_start_over_lapping():
                    self.logger.info(
                        "Hotkey pressed but ignored (state=%s, streaming busy)",
                        current_state,
                    )
                    return
                self.logger.info(
                    "Hotkey pressed: starting a new recording while the "
                    "previous transcription is still running"
                )
            else:
                self.logger.info("Hotkey pressed: starting recording")
            self._recording_source = "toggle"
            self._start_recording()
        else:
            # INFO (not DEBUG): "the keybind does nothing" is only
            # diagnosable from the log -- the swallowed-press state is
            # exactly what we need to see.
            self.logger.info(
                "Hotkey pressed but ignored (state=%s)", current_state
            )

    def _can_start_over_lapping(self) -> bool:
        """Whether a new batch recording may start during PROCESSING.

        Only batch/file work can be overlapped: a streaming session or a
        running streaming finalizer already owns the model/audio state,
        and starting another session there used to stack workers.
        """
        if self._is_streaming_mode_enabled():
            return False
        finalizer = getattr(self, "_streaming_finalize_thread", None)
        if finalizer is not None and finalizer.is_alive():
            return False
        return True

    def _on_ptt_press(self) -> None:
        """Push-to-talk press edge: start recording (hold to talk).

        Ignores auto-repeat and any press while already recording or
        while a streaming start is pending -- PTT never cancels or
        restacks someone else's session.
        """
        self._last_activity_time = time.time()
        if self.state.state == AppState.RECORDING or self._pending_streaming_start:
            return
        if self.state.state == AppState.PROCESSING:
            if not self._can_start_over_lapping():
                self.logger.info(
                    "PTT pressed but ignored (state=%s, streaming busy)",
                    self.state.state,
                )
                return
            self.logger.info(
                "PTT pressed: starting while a previous transcription runs"
            )
        elif self.state.state != AppState.IDLE:
            self.logger.info(
                "PTT pressed but ignored (state=%s)", self.state.state
            )
            return
        self.logger.info("PTT pressed: starting recording")
        self._recording_source = "ptt"
        self._start_recording()

    def _on_ptt_release(self) -> None:
        """Push-to-talk release edge: stop only a PTT-started session."""
        if self._recording_source != "ptt":
            return
        self._recording_source = None
        if self.state.state == AppState.RECORDING:
            self.logger.info("PTT released: stopping recording")
            self._stop_recording()
        elif self._pending_streaming_start:
            self.logger.info("PTT released: cancelling pending streaming start")
            self._cancel_pending_streaming_start()
        elif self._pending_enable_after_load:
            # PTT press queued a batch recording because the model was
            # still loading; releasing the key must cancel that queue,
            # not arm it to start the microphone after the load.
            self.logger.info("PTT released: cancelling queued recording request")
            self._pending_enable_after_load = False

    def _start_recording(self) -> None:
        if self.state.state == AppState.RECORDING:
            return

        # Re-assert the Remote Mode output destination before every
        # session. Startup ordering and unloaded-adapter states both used
        # to hand the first dictation to an adapter built with a stale
        # "client" destination while the app suppressed its local paste,
        # so the text vanished. Synchronizing here makes the first
        # dictation of a session behave exactly like the rest.
        self._update_active_api_endpoint_output_destination()

        # If a streaming start is already pending, treat this as a cancel
        # toggle. The user pressing Start again (or hotkey/stop) before the
        # model is ready must abort the pending start, not stack another one.
        if self._pending_streaming_start:
            self._cancel_pending_streaming_start()
            return

        if self._is_streaming_mode_enabled():
            # Streaming mode: defer audio capture until the model is loaded.
            # A background thread waits for the load and then performs the
            # state transition + audio start + worker launch. The pending
            # start can be cancelled with another hotkey/stop press.
            if (
                self.config.model.active == "api_endpoint"
                and not self._model_is_loaded
                and not getattr(self, "_client_host_loading", False)
            ):
                # Host unreachable (or not probed yet). A streaming start
                # would keep the microphone closed until the host returns,
                # so the user could not dictate at all. Record offline in
                # batch mode instead: on stop the recording is queued in
                # the outbox and delivered as soon as the host is back.
                self.logger.info(
                    "Host not ready for streaming; recording offline and "
                    "queuing for delivery when the host returns"
                )
            else:
                self._begin_pending_streaming_start()
                return

        # Non-streaming: original mechanic - audio capture can begin while
        # the model loads in the background.
        if not self._model_is_loaded and not self._model_is_loading:
            self._load_model_background()

        # If the model is not yet loaded (still LOADING, or the host's
        # model is still loading in api_endpoint mode), the user's
        # request was: "if I enable it while its not loaded, then just
        # enable it once it is loaded and keep disabled till then."
        # Queue the enable on the pending flag so the ``_load`` worker
        # auto-triggers recording once the LOADED state is reached.
        # The api_endpoint host-loading case is the most important one:
        # without this guard, recording would start, send audio to a
        # host whose model is not ready, and get HTTP 500 back.
        # A host that is *down* is different (host_loading False): it must
        # never block dictation -- we record offline and outbox the audio.
        if (
            not self._model_is_loaded
            and (
                getattr(self, "_client_host_loading", False)
                or (
                    self.config.model.active != "api_endpoint"
                    and self._model_is_loading
                )
            )
        ):
            self._pending_enable_after_load = True
            if self.config.model.active == "api_endpoint":
                self.logger.info(
                    "Recording request queued: host not ready yet; "
                    "will auto-enable once the host model is ready"
                )
            else:
                self.logger.info(
                    "Recording request queued: model still loading; "
                    "will auto-enable once ready"
                )
            return

        if not self.state.transition(AppState.RECORDING):
            return

        try:
            self.vad.reset()
            self._apply_audio_prefs_to_capture()
            self.audio.start()
            self._update_floating_text("")
            self._start_batch_preview()
            self.tray.update_menu()
        except Exception:
            self.logger.exception("Failed to start recording")
            self.state.transition(AppState.ERROR)
            self.state.transition(AppState.IDLE)
            return

    def _stop_recording(self) -> None:
        # Any stop intent clears the recording source first: a later PTT
        # release must not act on a session it did not start.
        self._recording_source = None
        # If a streaming start is pending, cancel it instead of silently
        # returning (the user expects Stop to actually do something).
        if self._pending_streaming_start:
            self._cancel_pending_streaming_start()
            return

        # If the user queued an enable-while-loading and pressed Stop
        # before the model finished loading, cancel the queued enable
        # so the auto-trigger in the ``_load`` worker does not fire.
        if self._pending_enable_after_load:
            self.logger.info(
                "Cancelling queued recording request ( Stop pressed before "
                "model finished loading)"
            )
            self._pending_enable_after_load = False

        if self.state.state != AppState.RECORDING:
            return

        # Branch: streaming mode finalizes incrementally; batch mode keeps
        # the original full-recording path untouched.
        if self._is_streaming_mode_enabled():
            self._stop_recording_streaming()
            return

        self._stop_batch_preview()
        audio = self.audio.stop()
        print()

        if len(audio) == 0:
            self._update_floating_text(getattr(self, "_last_transcription", ""))
            self.state.transition(AppState.IDLE)
            self.tray.update_menu()
            return

        if not self._is_transcription_candidate(audio, source="Batch recording"):
            self._update_floating_text(getattr(self, "_last_transcription", ""))
            self.state.transition(AppState.IDLE)
            self.tray.update_menu()
            return

        self.state.transition(AppState.PROCESSING)
        self.tray.update_menu()
        # Process audio inline in a background thread
        thread = threading.Thread(
            target=self._process_batch_audio,
            args=(audio,),
            kwargs={"check_duration": False},
            daemon=True,
        )
        try:
            thread.start()
        except Exception:
            self.logger.exception("Could not start batch transcription worker")
            self._save_failed_audio(audio)
            self.state.transition(AppState.IDLE)
            self.tray.update_menu()

    def _abort_recording(self) -> None:
        """Stop capture and discard the buffered audio without transcribing.

        Unlike Stop this never starts a batch worker or a streaming
        finalizer, never queues the outbox, and never pastes or writes
        history. A native inference that already started cannot be
        killed; its late result is discarded through the session-id /
        abort marker instead of being saved as "recovered" audio.
        """
        self._recording_source = None
        self._pending_enable_after_load = False

        if self._pending_streaming_start:
            self._cancel_pending_streaming_start()
            self._update_floating_text("")
            self._show_recording_discarded_notice()
            self.tray.update_menu()
            self.logger.info("Pending recording request aborted before capture")
            return

        if self.state.state != AppState.RECORDING:
            self.logger.info("Abort recording ignored: not recording")
            return

        streaming = self._is_streaming_mode_enabled()
        discarded = 0
        try:
            if streaming:
                with self._streaming_lock:
                    session_id = self._streaming_session_id
                    # Mark BEFORE moving the id, so even a worker that
                    # fails in the same instant refuses to save audio.
                    self._aborted_stream_sessions.add(session_id)
                    self._streaming_active = False
                    self._streaming_text_parts = []
                    self._streaming_processed_samples = 0
                    self._streaming_session_id += 1
                    self._streaming_retry_ranges.pop(session_id, None)
                self._streaming_stop_event.set()
            else:
                self._stop_batch_preview()

            audio = self.audio.stop()
            discarded = len(audio) if audio is not None else 0

            if streaming:
                thread = getattr(self, "_streaming_thread", None)
                if (
                    thread is not None
                    and thread.is_alive()
                    and thread is not threading.current_thread()
                ):
                    # Never wait for the native inference; just give the
                    # worker a moment to observe the stop event.
                    thread.join(timeout=0.5)
        except Exception:
            self.logger.exception("Failed while aborting recording")
        finally:
            with self._streaming_lock:
                self._streaming_active = False
            self._pending_streaming_start = False
            self.state.transition(AppState.IDLE)
            self._update_floating_text("")
            self._show_recording_discarded_notice()
            try:
                self.tray.update_menu()
            except Exception:
                self.logger.debug("Tray refresh after abort failed", exc_info=True)
            self._update_floating_state()
        self.logger.info(
            "Recording aborted: %d samples (%.2fs) discarded without transcription",
            discarded,
            discarded / max(1, self.config.audio.sample_rate),
        )

    def _show_recording_discarded_notice(self) -> None:
        controller = getattr(self, "_floating_controller", None)
        if controller is None or not getattr(self, "_floating_visible", False):
            return
        try:
            controller.show_notice("Recording discarded")
        except Exception:
            self.logger.debug("Could not show abort notice", exc_info=True)

    def _inflight_state(self):
        """Lazily create the overlap counter (partial instances in tests)."""
        lock = getattr(self, "_inflight_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._inflight_lock = lock
            self._inflight_transcriptions = int(
                getattr(self, "_inflight_transcriptions", 0) or 0
            )
        return lock

    def _begin_processing_work(self) -> None:
        lock = self._inflight_state()
        with lock:
            self._inflight_transcriptions += 1

    def _inflight_processing_count(self) -> int:
        lock = self._inflight_state()
        with lock:
            return self._inflight_transcriptions

    def _end_processing_work(self) -> None:
        """Mark one transcription done; return to IDLE only when none remain."""
        lock = self._inflight_state()
        with lock:
            self._inflight_transcriptions = max(
                0, self._inflight_transcriptions - 1
            )
            remaining = self._inflight_transcriptions
        if remaining == 0 and self.state.state == AppState.PROCESSING:
            self.state.transition(AppState.IDLE)
            self.tray.update_menu()

    def _process_batch_audio(self, audio, **kwargs) -> None:
        self._begin_processing_work()
        try:
            self._process_audio(audio, **kwargs)
        finally:
            self._end_processing_work()

    def _is_transcription_candidate(self, audio, *, source: str) -> bool:
        duration = len(audio) / self.config.audio.sample_rate
        if duration < MIN_TRANSCRIPTION_DURATION_SECONDS:
            self.logger.info(
                "Skipping %s audio: %.2fs is below %.2fs minimum transcription duration",
                source,
                duration,
                MIN_TRANSCRIPTION_DURATION_SECONDS,
            )
            return False

        if self.vad.is_loaded and len(audio) > 1600:
            try:
                ts = self.vad.get_speech_timestamps(audio)
                if len(ts) == 0:
                    self.logger.info(
                        "%s audio: VAD found no speech (%.2fs); transcribing anyway",
                        source,
                        duration,
                    )
                return True
            except Exception:
                self.logger.warning(
                    "%s audio: VAD timestamp check failed; transcribing anyway",
                    source,
                )
                return True

        return True

    def _copy_transcript_to_clipboard(self, text: str) -> None:
        """Copy a transcript to this device's clipboard (no paste)."""
        try:
            from src.output.clipboard import copy_to_clipboard

            if copy_to_clipboard(text):
                self.logger.info("Transcript copied to this device's clipboard")
        except Exception:
            self.logger.debug(
                "Could not copy transcript to this device's clipboard",
                exc_info=True,
            )

    def _store_remote_transcript_locally(self, text: str, *, deliver: bool = True) -> None:
        """Keep a host-pasted transcript on THIS machine too.

        In Remote Mode the host pastes into its own focused window, and
        the client used to neither paste nor record anything, so remote
        dictation left no trace on the client ("remote transcripts don't
        stay in the client's clipboard nor history"). History gets the
        entry and the clipboard receives the text WITHOUT a simulated
        paste -- the host already typed it.
        """
        if not text:
            return
        if deliver:
            self._queue_local_remote_text(text)
        try:
            self.history.add(text, self.config.model.active)
        except Exception:
            self.logger.debug(
                "Failed to record remote transcript in history", exc_info=True
            )
        self._copy_transcript_to_clipboard(text)

    def _queue_local_remote_text(self, text: str) -> None:
        """For a local model, Remote delivers finished TEXT, not new inference."""
        if self.config.model.active == "api_endpoint" or not text:
            return  # /asr already delivered on the remote host
        from src.remote_text import save_pending_text

        save_pending_text(self._outbox_dir(), text, self.config.model.active, self._api_endpoint_kwargs())
        self._outbox_wake.set()

    def _process_audio(
        self,
        audio,
        *,
        check_duration: bool = True,
        request_id: Optional[str] = None,
    ) -> None:
        self._last_activity_time = time.time()

        if check_duration and not self._is_transcription_candidate(
            audio,
            source="Batch recording",
        ):
            return

        # Archive local-model batch recordings before the model wait so a
        # slow/loading model never loses the recording. API Endpoint
        # clients skip this: the host archives the upload it receives.
        if self.config.model.active != "api_endpoint":
            try:
                recording_archive.archive_samples(
                    audio,
                    self.config.audio.sample_rate,
                    source="batch",
                    model=self.config.model.active,
                    request_id=request_id,
                )
                prune = getattr(
                    recording_archive, "prune_archive_if_enabled", None
                )
                if callable(prune):
                    prune()
            except Exception:
                self.logger.warning(
                    "Failed to archive batch recording", exc_info=True
                )

        # Wait for background model loading to complete
        if self._model_is_loading:
            self.logger.info("Waiting for model to finish loading...")
            if not self._model_load_event.wait(timeout=300):
                self.logger.error("Model load timed out after 5 minutes")
                return

        # If still not loaded, trigger load (first use with no GPU)
        if not self._model_is_loaded and not self._model_is_loading:
            self._load_model_background()
            if not self._model_load_event.wait(timeout=300):
                self.logger.error("Model load timed out after 5 minutes")
                return

        try:
            import soundfile as sf

            debug_path = PROJECT_ROOT / "last_recording.wav"
            sf.write(str(debug_path), audio, self.config.audio.sample_rate)
        except Exception:
            pass

        try:
            if self.config.model.active == "api_endpoint":
                # Offline-friendly batch delivery: a brief bounded retry
                # covers a Wi-Fi blip; if the host is still unreachable the
                # recording is queued in the outbox (delivered in order,
                # with host/client paste routing, as soon as the host
                # returns) and we return to idle so the user can keep
                # dictating. The old infinite in-thread retry kept the
                # session "processing" for as long as the outage lasted.
                try:
                    text = self._transcribe_with_retry(
                        audio,
                        source="Batch transcription",
                        stop_event=None,
                        max_attempts=2,
                    )
                except Exception as exc:
                    if self._shutdown_event.is_set() or not (
                        self._is_retryable_transcription_error(exc)
                    ):
                        raise
                    self.logger.warning(
                        "Host unreachable; queuing recording in the outbox "
                        "for delivery when it returns (%s)",
                        str(exc)[:120],
                    )
                    self._save_failed_audio(
                        audio, request_id=getattr(exc, "asr_request_id", None),
                        text_filters=getattr(exc, "asr_text_filters", None),
                    )
                    self.tray.update_menu()
                    return
            else:
                # Local models: hold and retry (no server involved).
                text = self._transcribe_with_retry(
                    audio, source="Batch transcription", stop_event=None
                )
            self._model_is_loaded = True
            self.tray.set_model_ready(self.config.model.active)

            if isinstance(text, list):
                text = text[0] if text else ""

            text = str(text).strip()
            text = self._apply_text_filters(text)

            if text:
                self.logger.info(
                    "Transcribed %d chars (%d words)", len(text), len(text.split())
                )
                self._last_transcription = text
                self.tray.set_last_text(text)
                self._update_floating_text(text)
                if self._is_remote_client_output_host():
                    self.logger.info(
                        "Remote client output mode: host will paste transcript"
                    )
                    # Keep the transcript on this machine too: history +
                    # clipboard, so remote sessions are not a black hole.
                    self._store_remote_transcript_locally(text)
                else:
                    restore_delay = effective_clipboard_restore_delay(
                        self.config.output.clipboard_restore_delay
                    )
                    paste_text(text, restore_delay=restore_delay)
                    self.history.add(text, self.config.model.active)
            else:
                self.logger.info("Transcription returned empty text")
                self._update_floating_text("")
        except Exception as exc:
            self.logger.exception("Transcription failed")
            self._note_client_connection_failure(exc)
            self._save_failed_audio(
                audio, request_id=getattr(exc, "asr_request_id", None),
                text_filters=getattr(exc, "asr_text_filters", None),
            )

        self.tray.update_menu()

    # ------------------------------------------------------------------
    # Streaming mode (paste-as-we-go) helpers
    # ------------------------------------------------------------------

    def _begin_pending_streaming_start(self) -> None:
        """Defer the streaming recording start until the model is loaded.

        In streaming mode the microphone is NOT started until the model is
        fully loaded. A background thread waits for the load and then
        performs the state transition + audio capture + worker launch. The
        user can cancel the pending start with another hotkey/stop press
        (``_cancel_pending_streaming_start``).
        """
        if self._pending_streaming_start:
            return
        self._pending_streaming_cancel_event = threading.Event()
        self._pending_streaming_start = True
        self.logger.info(
            "Streaming start pending: waiting for model to load before recording"
        )

        # Kick off the model load immediately so the wait is shorter.
        if not self._model_is_loaded and not self._model_is_loading:
            self._load_model_background()
        self._update_tray_state()

        self._pending_streaming_thread = threading.Thread(
            target=self._pending_streaming_wait_and_start,
            name="PendingStreamingStart",
            daemon=True,
        )
        self._pending_streaming_thread.start()

    def _pending_streaming_wait_and_start(self) -> None:
        """Wait for the model to load (with cancel checks) and then start.

        Polls both the cancel event and the model-load event so a hotkey
        or stop press during loading aborts the pending start cleanly and
        no recording is started later.
        """
        try:
            deadline = time.time() + 300  # 5 minute hard cap, matches _wait_for_model_ready
            while time.time() < deadline:
                if self._pending_streaming_cancel_event.is_set():
                    self.logger.info("Pending streaming start: cancelled by user")
                    self._pending_streaming_start = False
                    self._update_tray_state()
                    return

                if self._model_is_loaded:
                    break

                if not self._model_is_loading:
                    # If a retry is already scheduled (RETRYING), this is
                    # a no-op (the state-machine guard bails). Otherwise
                    # it kicks off the first load.
                    self._load_model_background()

                # Always sleep before re-checking. Do NOT use
                # ``_model_load_event.wait(0.2)`` as the pacing here:
                # after a failed attempt the event is left SET (the
                # RETRYING path sets it to wake waiters), so wait()
                # returns instantly and this loop would hot-spin with no
                # sleep while the host model is loading.
                time.sleep(0.2)
            else:
                self.logger.error(
                    "Pending streaming start: model load timed out after 5 minutes"
                )
                self._pending_streaming_start = False
                self._update_tray_state()
                return

            if self._pending_streaming_cancel_event.is_set():
                self.logger.info("Pending streaming start: cancelled before start")
                self._pending_streaming_start = False
                self._update_tray_state()
                return

            if not self._pending_streaming_start:
                return

            if not self.state.transition(AppState.RECORDING):
                self._pending_streaming_start = False
                self._update_tray_state()
                return

            self._pending_streaming_start = False

            try:
                self.vad.reset()
                self._apply_audio_prefs_to_capture()
                self.audio.start()
                self.tray.update_menu()
            except Exception:
                self.logger.exception("Failed to start pending streaming recording")
                self.state.transition(AppState.ERROR)
                self.state.transition(AppState.IDLE)
                self._update_tray_state()
                return

            self._start_streaming_worker()
        except Exception:
            self.logger.exception("Pending streaming start failed")
            self._pending_streaming_start = False
            self._update_tray_state()

    def _cancel_pending_streaming_start(self) -> None:
        """Cancel a pending streaming start triggered by ``_begin_pending_streaming_start``.

        Safe to call when no pending start is active (no-op). Signals the
        wait thread via ``_pending_streaming_cancel_event`` and clears the
        flag so the start path is not taken.
        """
        if not self._pending_streaming_start:
            return
        self._pending_streaming_cancel_event.set()
        self._pending_streaming_start = False
        self.logger.info("Pending streaming start cancelled by user")
        self._update_tray_state()

    def _start_streaming_worker(self) -> None:
        """Reset streaming state and launch the background worker.

        Called from ``_start_recording`` when the user has streaming mode
        enabled. The worker is a daemon thread; it exits when ``stop_event``
        is set or when transcription of a chunk fails irrecoverably.
        """
        self._stop_batch_preview()
        self._update_floating_text("")
        with self._streaming_lock:
            self._streaming_session_id += 1
            self._streaming_processed_samples = 0
            self._streaming_text_parts = []
            # An older worker may still be unwinding a timed-out request.
            # Clearing its stop event would accidentally revive that worker.
            self._streaming_stop_event = threading.Event()
            self._streaming_active = True
            session_id = self._streaming_session_id
            stop_event = self._streaming_stop_event

        self._streaming_thread = threading.Thread(
            target=self._streaming_worker_loop,
            args=(session_id, stop_event),
            name="StreamingTranscriptionWorker",
            daemon=True,
        )
        self._streaming_thread.start()
        if self.config.model.active == "api_endpoint":
            # Make "where will my text appear" explicit per session --
            # the #1 confusion when Remote Mode output routing changes.
            if self._is_remote_client_output_host():
                self.logger.info(
                    "Streaming transcription worker started "
                    "(output -> HOST screen)"
                )
            else:
                self.logger.info(
                    "Streaming transcription worker started "
                    "(output -> this device)"
                )
        else:
            self.logger.info("Streaming transcription worker started")

    def _streaming_chunk_end(
        self,
        total: int,
        start: int,
        trailing_silence: int,
        *,
        chunk_samples: int,
        silence_samples: int,
    ) -> int | None:
        """Decide the end index of the next streaming chunk.

        Called by ``_streaming_worker_loop`` once the trailing-silence
        length is known. Prefers a natural cut at the end of the last
        speech burst (so the chunk is a whole sentence/utterance), then
        falls back to the hard ``chunk_samples`` cap. Returns ``None``
        when the worker should keep accumulating (or consume idle
        silence) instead of transcribing.

        Args:
            total: Absolute end index of the full audio buffer.
            start: Absolute index where the unprocessed range begins.
            trailing_silence: Number of trailing samples classified as
                silence (already computed from ``full[start:]``).
            chunk_samples: Hard cap in samples.
            silence_samples: Trailing silence in samples that counts as
                a natural pause.

        Returns:
            The absolute end index for the chunk, or ``None`` to keep
            accumulating / consume idle silence without transcribing.
        """
        available = total - start
        speech_end = total - trailing_silence

        if trailing_silence >= available:
            # Pure silence since the last chunk (the speaker is idle).
            # Consume it without a wasteful transcription call so the
            # buffer cannot grow unboundedly during an idle session.
            return None

        if trailing_silence >= silence_samples and speech_end > start:
            # Natural pause: cut right after the last speech so the
            # chunk is a complete utterance.
            return speech_end

        if available >= chunk_samples:
            # Hard cap: transcribe a bounded chunk.
            return start + chunk_samples

        # Keep accumulating until a pause or the cap.
        return None

    def _streaming_trailing_silence_samples(
        self,
        audio: "np.ndarray",
        sample_rate: int,
        rms_threshold: float,
    ) -> int:
        """Count trailing samples that look like silence (RMS below threshold).

        Used by the streaming worker to detect natural pauses: when the tail
        of the unprocessed audio has been silent for at least
        ``_streaming_silence_seconds``, the current utterance is considered
        complete and is cut exactly at the end of the last speech burst.

        The check is RMS-based (not VAD) so it works regardless of whether
        the Silero VAD model is loaded, and it is cheap enough to run every
        poll interval. A fixed frame (~100 ms) is used; every trailing frame
        whose RMS is below ``rms_threshold`` counts as silence.

        Args:
            audio: Unprocessed audio samples (mono, float).
            sample_rate: Samples per second.
            rms_threshold: RMS level below which a frame counts as silence.

        Returns:
            Number of trailing samples classified as silence (0 if the tail
            ends in speech).
        """
        if len(audio) == 0:
            return 0
        import numpy as np

        frame_size = max(1, int(sample_rate * 0.1))
        n_frames = len(audio) // frame_size
        if n_frames == 0:
            return 0
        frames = audio[: n_frames * frame_size].reshape(n_frames, frame_size)
        rms = np.sqrt(np.mean(frames.astype(np.float32) ** 2, axis=1))
        silent = 0
        for i in range(n_frames - 1, -1, -1):
            if rms[i] >= rms_threshold:
                break
            silent += frame_size
        return silent

    def _stream_session_was_aborted(self, session_id: int) -> bool:
        with self._streaming_lock:
            return session_id in getattr(self, "_aborted_stream_sessions", set())

    def _preserve_streaming_tail(self, tail, *, reason: str) -> None:
        """Save a tail that can no longer be delivered to the current session.

        A host dropout, a new session, or a finalizer race must never
        silently destroy recorded audio. The outbox retries it later.
        """
        try:
            if tail is None or len(tail) == 0:
                return
            if not self._is_transcription_candidate(
                tail, source=f"Stale streaming tail ({reason})"
            ):
                return
            self.logger.warning(
                "Preserving %d samples of streaming tail in the outbox (%s)",
                len(tail),
                reason,
            )
            self._save_failed_audio(
                tail,
                text_filters=bool(self._active_text_filter_labels()),
            )
        except Exception:
            self.logger.exception(
                "Could not preserve stale streaming tail (%s)", reason
            )

    def _streaming_worker_loop(self, session_id=None, stop_event=None) -> None:
        """Periodically transcribe newly captured audio chunks.

        Each iteration: snapshot frames, find the unprocessed range
        ``[processed_samples, total]``, transcribe a bounded chunk of that
        range, paste it, and advance the cursor. The transcribe call is
        guarded by ``_streaming_transcribe_lock`` so the finalizer (called
        from ``_stop_recording``) cannot run a concurrent transcribe.
        """
        sample_rate = self.config.audio.sample_rate
        import numpy as np
        import uuid

        session_id = self._streaming_session_id if session_id is None else session_id
        stop_event = self._streaming_stop_event if stop_event is None else stop_event

        chunk_samples = int(self._streaming_chunk_seconds * sample_rate)
        min_samples = int(self._streaming_min_chunk_seconds * sample_rate)
        silence_samples = int(self._streaming_silence_seconds * sample_rate)
        rms_threshold = self._streaming_silence_rms_threshold
        poll_interval = self._streaming_worker_interval
        paste_delay = effective_clipboard_restore_delay(
                    self.config.output.clipboard_restore_delay
                )

        # Wait for the model once at start; subsequent transcribe calls can
        # proceed immediately because the load is one-shot.
        if not self._wait_for_model_ready(timeout=300):
            self.logger.error(
                "Streaming worker: model load timed out, worker exiting"
            )
            return

        while not stop_event.is_set():
            try:
                frames = self.audio.get_frames()
                if not frames:
                    time.sleep(poll_interval)
                    continue

                full = np.concatenate(frames)
                total = len(full)

                with self._streaming_lock:
                    if self._streaming_session_id != session_id:
                        return
                    start = self._streaming_processed_samples

                available = total - start
                if available < min_samples:
                    time.sleep(poll_interval)
                    continue

                # Chunk boundary selection. Prefer a natural cut: if the
                # unprocessed audio ends with at least ``silence_samples`` of
                # silence AND there was speech before it, the speaker has
                # finished a thought -- cut exactly at the end of the speech
                # so the chunk is a whole sentence/utterance (better
                # punctuation + context). Otherwise fall back to the hard
                # ``chunk_samples`` cap so a long unbroken utterance (or an
                # idle buffer at recording start) stays bounded.
                trailing_silence = self._streaming_trailing_silence_samples(
                    full[start:], sample_rate, rms_threshold
                )
                end = self._streaming_chunk_end(
                    total,
                    start,
                    trailing_silence,
                    chunk_samples=chunk_samples,
                    silence_samples=silence_samples,
                )
                if end is None:
                    if trailing_silence >= total - start:
                        # Idle silence: consume it without transcribing so
                        # the buffer cannot grow unboundedly.
                        with self._streaming_lock:
                            if self._streaming_session_id != session_id:
                                return
                            self._streaming_processed_samples = total
                    time.sleep(poll_interval)
                    continue
                end = min(end, total)

                chunk = full[start:end]

                if len(chunk) == 0:
                    time.sleep(poll_interval)
                    continue

                # Serialize with the finalizer's transcribe call.
                with self._streaming_transcribe_lock:
                    if stop_event.is_set() or self._streaming_session_id != session_id:
                        return
                    request_id = uuid.uuid4().hex
                    text_filters = bool(self._active_text_filter_labels())
                    try:
                        text = self._transcribe_with_retry(
                            chunk,
                            source="Streaming chunk",
                            stop_event=stop_event,
                            request_id=request_id,
                            text_filters=text_filters,
                        )
                    except Exception as exc:
                        self.logger.exception(
                            "Streaming chunk transcription failed "
                            "(samples %d-%d, %d samples)",
                            start,
                            end,
                            len(chunk),
                        )
                        self._note_client_connection_failure(exc)
                        if self._streaming_session_id != session_id:
                            if not self._stream_session_was_aborted(session_id):
                                self._save_failed_audio(chunk, request_id=request_id, text_filters=text_filters)
                            else:
                                self.logger.info(
                                    "Discarding failed chunk from aborted streaming session"
                                )
                            return
                        if self._is_retryable_transcription_error(exc):
                            # Retryable failure and the user STOPPED while
                            # the host was down (or the app is shutting
                            # down): do NOT advance the cursor -- the
                            # untranscribed range stays owned by this
                            # session so the finalizer retries it until
                            # the host returns. Only a hard app shutdown
                            # falls back to the failed-audio file.
                            if self._shutdown_event.is_set():
                                try:
                                    self._save_failed_audio(
                                        chunk, request_id=getattr(exc, "asr_request_id", None),
                                        text_filters=getattr(exc, "asr_text_filters", text_filters),
                                    )
                                except Exception:
                                    pass
                                with self._streaming_lock:
                                    self._streaming_processed_samples = end
                            else:
                                # A timed-out prefix may still be accepted on
                                # the host. The finalizer must replay this EXACT
                                # range/ID before sending the remaining tail.
                                with self._streaming_lock:
                                    if not hasattr(self, "_streaming_retry_ranges"):
                                        self._streaming_retry_ranges = {}
                                    self._streaming_retry_ranges[session_id] = (
                                        start, end, getattr(exc, "asr_request_id", None),
                                        text_filters,
                                    )
                            return
                        # Permanent error (HTTP 4xx etc.): retrying will
                        # never help. Save + advance + exit as before.
                        try:
                            self._save_failed_audio(
                                chunk, request_id=getattr(exc, "asr_request_id", None),
                                text_filters=getattr(exc, "asr_text_filters", text_filters),
                            )
                        except Exception:
                            pass
                        with self._streaming_lock:
                            self._streaming_processed_samples = end
                        return

                if self._streaming_session_id != session_id:
                    # Preserve a late result's job identity for idle recovery,
                    # without pasting into or moving the new session's cursor.
                    # An ABORTED session is the exception: its audio and any
                    # late transcript must be thrown away, not queued.
                    if self._stream_session_was_aborted(session_id):
                        self.logger.info(
                            "Discarding late streaming result from aborted session"
                        )
                    else:
                        self._save_failed_audio(chunk, request_id=request_id, text_filters=text_filters)
                    return
                self._model_is_loaded = True
                self.tray.set_model_ready(self.config.model.active)

                if isinstance(text, list):
                    text = text[0] if text else ""
                text = self._apply_text_filters(str(text).strip())

                # Advance the cursor only after transcribe returned. This
                # keeps the worker's "in flight" range disjoint from the
                # finalizer's tail, even if the join times out.
                with self._streaming_lock:
                    if self._streaming_session_id != session_id:
                        self._save_failed_audio(chunk, request_id=request_id, text_filters=text_filters)
                        return
                    self._streaming_processed_samples = end

                if text:
                    self._last_activity_time = time.time()
                    if not self._is_remote_client_output_host():
                        with self._streaming_lock:
                            # Separator depends on boundary characters:
                            # chunks starting with punctuation glue to the
                            # previous word ("hello" + ", world"), plain
                            # words get a space. parts only holds stripped
                            # non-empty chunks, so the last entry's last
                            # char is the true boundary.
                            prior_last = ""
                            for p in reversed(self._streaming_text_parts):
                                if p:
                                    prior_last = p
                                    break
                            paste_payload = chunk_separator(prior_last, text) + text
                        try:
                            paste_text(paste_payload, restore_delay=paste_delay)
                        except Exception:
                            self.logger.exception("Streaming paste failed")
                    else:
                        self._queue_local_remote_text(text)
                    # Always record the chunk locally, even when the host
                    # does the pasting (remote-output mode): tray History
                    # and Copy Last are built from these parts, and they
                    # were silently empty before (nothing shown anywhere
                    # on the client after a remote session).
                    with self._streaming_lock:
                        self._streaming_text_parts.append(text)
                        combined = join_transcript_chunks(self._streaming_text_parts)
                    self._last_transcription = combined
                    self.tray.set_last_text(combined)
                    self._update_floating_text(combined)
                    self.logger.info(
                        "Streaming chunk pasted: %d chars (%d words)",
                        len(text),
                        len(text.split()),
                    )
                else:
                    self.logger.debug(
                        "Streaming chunk returned empty text (samples %d-%d)",
                        start,
                        end,
                    )

                time.sleep(poll_interval)
            except Exception:
                self.logger.exception("Streaming worker loop error")
                time.sleep(poll_interval)

    def _wait_for_model_ready(self, timeout: float = 300) -> bool:
        """Block until the model is loaded; trigger a load if needed."""
        if self._model_is_loaded:
            return True
        if self._model_is_loading:
            if not self._model_load_event.wait(timeout=timeout):
                self.logger.error(
                    "Model load timed out after %.0fs", timeout
                )
                return False
            return self._model_is_loaded
        self._load_model_background()
        if not self._model_load_event.wait(timeout=timeout):
            self.logger.error("Model load timed out after %.0fs", timeout)
            return False
        return self._model_is_loaded

    def _stop_recording_streaming(self) -> None:
        """Stop streaming capture and finalize the tail in the background."""
        self._streaming_stop_event.set()

        audio = self.audio.stop()
        print()

        self.state.transition(AppState.IDLE)
        self.tray.update_menu()

        active_model = self.config.model.active
        if active_model != "api_endpoint":
            try:
                should_archive = bool(recording_archive.archive_enabled())
            except Exception:
                self.logger.debug(
                    "Could not read recording archive preference", exc_info=True
                )
                should_archive = False
            if should_archive:
                with self._streaming_lock:
                    archive_session_id = self._streaming_session_id
                sample_rate = self.config.audio.sample_rate

                def _archive_streaming_audio() -> None:
                    try:
                        recording_archive.archive_samples(
                            audio,
                            sample_rate=sample_rate,
                            source="streaming",
                            model=active_model,
                            request_id=str(archive_session_id),
                        )
                        prune = getattr(
                            recording_archive, "prune_archive_if_enabled", None
                        )
                        if callable(prune):
                            prune()
                    except Exception:
                        self.logger.warning(
                            "Failed to archive streaming recording",
                            exc_info=True,
                        )

                try:
                    threading.Thread(
                        target=_archive_streaming_audio,
                        name="RecordingArchiveStreaming",
                        daemon=True,
                    ).start()
                except Exception:
                    self.logger.warning(
                        "Could not start streaming archive thread",
                        exc_info=True,
                    )

        if self._streaming_thread and self._streaming_thread.is_alive():
            self._streaming_thread.join(timeout=1.0)
            if self._streaming_thread.is_alive():
                self.logger.warning(
                    "Streaming worker did not exit within 1s; "
                    "finalizing in the background"
                )

        with self._streaming_lock:
            session_id = self._streaming_session_id
            processed = self._streaming_processed_samples
            parts = list(self._streaming_text_parts)
            parts_offset = len(parts)
            self._streaming_text_parts = []
            self._streaming_active = False

        self._start_streaming_finalizer(
            audio,
            session_id,
            processed,
            parts,
            parts_offset,
        )

    def _start_streaming_finalizer(
        self,
        audio,
        session_id: int,
        processed: int,
        parts: list,
        parts_offset: int,
    ) -> None:
        if not self._streaming_finalize_lock.acquire(blocking=False):
            in_flight = self._streaming_finalize_session
            if in_flight == session_id:
                self.logger.warning(
                    "Streaming finalization already in progress; skipping duplicate"
                )
                return
            # A finalizer for an OLDER session is still in flight (e.g.
            # stuck in a hung transcribe to an unreachable host). Its
            # parts are disjoint from ours, so run ours detached instead
            # of dropping the session: it serializes on the transcribe
            # lock and finalizes history under the finalize lock inside
            # _finalize_streaming_history. Skipping here silently
            # destroyed the session's dictated text (observed in the
            # field: every stop logged "skipping duplicate" and no
            # output ever appeared).
            self.logger.info(
                "Previous streaming finalization still in flight "
                "(session %s); finalizing session %s detached",
                in_flight,
                session_id,
            )
            threading.Thread(
                target=self._streaming_finalize_async,
                args=(audio, session_id, processed, parts, parts_offset),
                name="StreamingFinalizer-Detached",
                daemon=True,
            ).start()
            return

        try:
            self._streaming_finalize_session = session_id
            thread = threading.Thread(
                target=self._streaming_finalize_async,
                args=(audio, session_id, processed, parts, parts_offset),
                name="StreamingFinalizer",
                daemon=True,
            )
            self._streaming_finalize_thread = thread
            thread.start()
            self._update_floating_state()
        except Exception:
            self._streaming_finalize_thread = None
            self._streaming_finalize_session = None
            try:
                self._streaming_finalize_lock.release()
            except RuntimeError:
                self.logger.debug(
                    "Streaming finalizer lock was already released",
                    exc_info=True,
                )
            self.logger.exception("Failed to start streaming finalizer")

    def _recover_streaming_request(self, audio, session_id, processed, parts):
        """Retry a stopped worker's accepted prefix without widening its audio."""
        with self._streaming_lock:
            pending = getattr(self, "_streaming_retry_ranges", {}).pop(session_id, None)
        if pending is None:
            return processed
        start, end, request_id, *options = pending
        text_filters = options[0] if options else None
        if end <= processed:
            return processed
        if start != processed or end > len(audio):
            self.logger.error("Pending streaming range mismatch; preserving remaining audio")
            self._save_failed_audio(audio[processed:])
            return None
        chunk = audio[start:end]
        try:
            text = self._transcribe_with_retry(
                chunk, source="Pending streaming prefix", request_id=request_id,
                text_filters=text_filters,
            )
        except Exception as exc:
            self.logger.exception("Pending streaming prefix could not be delivered")
            self._save_failed_audio(
                chunk, request_id=getattr(exc, "asr_request_id", request_id),
                text_filters=getattr(exc, "asr_text_filters", text_filters),
            )
            if end < len(audio):
                self._save_failed_audio(audio[end:])
            return None
        if isinstance(text, list):
            text = text[0] if text else ""
        self._model_is_loaded = True
        self.tray.set_model_ready(self.config.model.active)
        text = self._apply_text_filters(str(text).strip())
        if text:
            if not self._is_remote_client_output_host():
                previous = next((p for p in reversed(parts) if p), "")
                paste_text(
                    chunk_separator(previous, text) + text,
                    restore_delay=self.config.output.clipboard_restore_delay,
                )
            else:
                self._queue_local_remote_text(text)
            parts.append(text)
        with self._streaming_lock:
            if self._streaming_session_id == session_id:
                self._streaming_processed_samples = end
        return end

    def _streaming_finalize_async(
        self,
        audio,
        session_id: int,
        processed: int,
        parts: list,
        parts_offset: int,
    ) -> None:
        current_thread = threading.current_thread()
        try:
            with self._streaming_transcribe_lock:
                with self._streaming_lock:
                    if self._streaming_session_id != session_id:
                        # The session moved on while we waited for the
                        # transcribe lock (e.g. this finalizer ran
                        # detached behind a stuck older one). The tail
                        # is stale audio, but the already-transcribed
                        # chunks in ``parts`` still belong to this
                        # session's history -- dropping them silently
                        # destroyed dictated text in the field.
                        self.logger.info(
                            "Final streaming tail: session moved on while "
                            "finalizer waited; keeping chunks, preserving tail"
                        )
                        getattr(self, "_streaming_retry_ranges", {}).pop(session_id, None)
                        self._preserve_streaming_tail(
                            audio[processed:],
                            reason="session moved on while finalizer waited",
                        )
                        self._finalize_streaming_history(parts)
                        return
                    parts.extend(self._streaming_text_parts[parts_offset:])
                    processed = max(processed, self._streaming_processed_samples)

                processed = self._recover_streaming_request(audio, session_id, processed, parts)
                if processed is None:
                    self._finalize_streaming_history(parts)
                    return
                if len(audio) == 0 or processed >= len(audio):
                    self._finalize_streaming_history(parts)
                    return

                tail = audio[processed:]

                if not self._is_transcription_candidate(
                    tail,
                    source="Final streaming tail",
                ):
                    self._finalize_streaming_history(parts)
                    return

                # Hold the tail until the model/host is truly ready. A
                # SINGLE failed load cycle used to drop the tail here
                # ("model load timed out, skipping tail") even though the
                # retry machinery keeps cycling every 15s -- the text was
                # lost while one more attempt would have succeeded.
                while True:
                    if self._wait_for_model_ready(timeout=60):
                        break
                    self.logger.warning(
                        "Final streaming tail: model not ready yet; "
                        "holding tail and retrying"
                    )
                    if self._shutdown_event.wait(timeout=15):
                        # App shutting down with the host still down:
                        # persist the tail audio as the last resort.
                        self.logger.error(
                            "Final streaming tail: shutdown while host "
                            "unreachable; saving tail audio"
                        )
                        try:
                            self._save_failed_audio(tail)
                        except Exception:
                            pass
                        self._finalize_streaming_history(parts)
                        return

                with self._streaming_lock:
                    if self._streaming_session_id != session_id:
                        # A new streaming session started while we waited for
                        # the model. The tail belongs to the OLD session;
                        # pasting it now would inject stale text into the new
                        # session (observed in the field: a 59-char tail pasted
                        # right as a new session began). Finalize the old
                        # session's history and stop without pasting.
                        self.logger.info(
                            "Final streaming tail: new session started while "
                            "model was loading; preserving stale tail"
                        )
                        self._preserve_streaming_tail(
                            tail,
                            reason="new session started while model was loading",
                        )
                        self._finalize_streaming_history(parts)
                        return

                try:
                    # No stop_event: the tail must survive a host dropout
                    # -- retry until the host returns or the app shuts
                    # down (shutdown falls through to failed-audio).
                    text = self._transcribe_with_retry(
                        tail,
                        source="Final streaming tail",
                        stop_event=None,
                    )
                except Exception as exc:
                    self.logger.exception("Final streaming tail transcription failed")
                    self._note_client_connection_failure(exc)
                    try:
                        self._save_failed_audio(
                            tail, request_id=getattr(exc, "asr_request_id", None),
                            text_filters=getattr(exc, "asr_text_filters", None),
                        )
                    except Exception:
                        pass
                    self._finalize_streaming_history(parts)
                    return

                self._model_is_loaded = True
                self.tray.set_model_ready(self.config.model.active)

                if isinstance(text, list):
                    text = text[0] if text else ""
                text = self._apply_text_filters(str(text).strip())

                if text:
                    self.logger.info(
                        "Final streaming tail transcribed: %d chars (%d words)",
                        len(text),
                        len(text.split()),
                    )
                    self._last_transcription = text
                    self.tray.set_last_text(text)
                    if not self._is_remote_client_output_host():
                        prior_last = ""
                        for p in reversed(parts):
                            if p:
                                prior_last = p
                                break
                        paste_payload = chunk_separator(prior_last, text) + text
                        paste_text(
                            paste_payload,
                            restore_delay=self.config.output.clipboard_restore_delay,
                        )
                    else:
                        self._queue_local_remote_text(text)
                        self.logger.info(
                            "Remote client output mode: host will paste final transcript"
                        )
                    # Record the tail locally in every mode (see worker
                    # above): otherwise remote sessions leave no history.
                    parts.append(text)
                else:
                    self.logger.debug(
                        "Final streaming tail returned empty text (samples %d-%d)",
                        processed,
                        len(audio),
                    )

            self._finalize_streaming_history(parts)
            self.tray.update_menu()
        finally:
            if self._streaming_finalize_thread is current_thread:
                self._streaming_finalize_thread = None
                self._streaming_finalize_session = None
            self._update_floating_state()
            try:
                self._streaming_finalize_lock.release()
            except RuntimeError:
                self.logger.debug("Streaming finalizer lock was already released", exc_info=True)

    def _finalize_streaming_history(self, parts: list | None = None) -> None:
        """Combine streamed chunks into a single history entry."""
        with self._streaming_finalize_lock:
            if parts is None:
                with self._streaming_lock:
                    parts = list(self._streaming_text_parts)
                    self._streaming_text_parts = []
                    self._streaming_active = False

            combined = join_transcript_chunks(parts)
            if combined:
                state = getattr(self, "state", None)
                if state is None or state.state != AppState.RECORDING:
                    # Older finalizers may still save history while the user
                    # records again. Do not overwrite the new live preview.
                    self._last_transcription = combined
                    self.tray.set_last_text(combined)
                    self._update_floating_text(combined)
                if self._is_remote_client_output_host():
                    # The host pasted the session in real time (also true
                    # for batch); keep the combined text on the client.
                    self._store_remote_transcript_locally(combined, deliver=False)
                else:
                    self.history.add(combined, self.config.model.active)
            self.tray.update_menu()

    def _load_model_background(self, *, from_retry: bool = False) -> None:
        """Start loading the model in background. Only one load at a time.

        Single entry point guarded by ``_load_state`` (mutex-backed) so
        concurrent callers (10+ call sites: startup, post-model-switch,
        post-pair, post-host-restart, retry callbacks, etc.) cannot
        stack up daemon threads. The previous boolean flag
        ``_model_is_loading`` left a window between "exception caught"
        and "retry thread spawned" in which another caller could
        observe ``_model_is_loading=False`` and start a second ``_load``
        worker — that was the root cause of "Loading model: api_endpoint"
        spamming the client log 20x in one second.

        ``from_retry`` marks the caller as the retry thread scheduled by
        ``_schedule_retry``. Only that thread may resume a ``RETRYING``
        state: if a retry is already scheduled, every other caller must
        wait for it instead of stacking another load. Without this, the
        ~10 startup call sites (plus the pending-streaming poll loop,
        which re-checks every 0.2s) each claim the LOADING slot while
        the state is RETRYING and spawn their own ``_load`` worker —
        api_endpoint fails in milliseconds, so this produced a 30-line
        log burst in a single second instead of one attempt per 15s.
        """
        # --- Guard: only one load at a time, only from a non-loading state.
        with self._load_state_lock:
            if self._model_is_loaded:
                return
            # LOADING means a worker is already running — bail.
            if self._load_state == LoadState.LOADING:
                return
            # RETRYING means a retry was scheduled by ``_schedule_retry``
            # and is waiting out its delay. Only the retry thread itself
            # (``from_retry=True``) may resume the cycle; any other caller
            # must let the scheduled retry do the work. This closes the
            # hole where every call site that fired during the RETRYING
            # window claimed the LOADING slot and started its own load.
            if self._load_state == LoadState.RETRYING and not from_retry:
                return
            # Claim the LOADING slot atomically. Even if another caller
            # races us with the property read above, only one wins the
            # transition because we hold the lock.
            self._load_state = LoadState.LOADING
            if not self._model_is_loaded:
                self._was_loading_before_ready = True
            # This attempt owns a fresh generation; a later cancel bumps
            # it and makes this worker release the adapter instead of
            # publishing "ready".
            self._load_generation += 1
            load_generation = self._load_generation
            self._active_load_generation = load_generation
            try:
                self.transcription.clear_load_cancel()
            except Exception:
                self.logger.debug(
                    "Could not clear stale model-load cancel", exc_info=True
                )
        # Output destination never changes where inference runs. Load the
        # selected model/adapter normally, including in Remote delivery mode.
        self._model_load_event.clear()
        self._update_tray_state()

        def _load():
            try:
                self.logger.info("Loading model: %s", self.config.model.active)
                # Ready means a serialized synthetic inference has completed,
                # not merely that weights exist. The service discards probe
                # output; it never reaches history, clipboard or host paste.
                self.transcription.load_model()
                if self._shutdown_event.is_set():
                    self.logger.info("Model load returned during shutdown; not publishing tray readiness")
                    return
                if load_generation != self._load_generation:
                    with self._load_state_lock:
                        newer_load_active = (
                            self._load_state == LoadState.LOADING
                            and getattr(self, "_active_load_generation", None)
                            != load_generation
                        )
                    self.logger.info(
                        "Model load superseded by an unload/cancel request; "
                        "releasing the adapter"
                    )
                    if newer_load_active:
                        # A newer worker owns the adapter and state machine;
                        # do not unload it or reset its LOADING state.
                        return
                    try:
                        self.transcription.unload_model()
                    except Exception:
                        self.logger.exception(
                            "Cleanup after superseded model load failed"
                        )
                    self._model_is_loaded = False
                    self._pending_enable_after_load = False
                    self._set_load_state(LoadState.IDLE)
                    self._update_tray_state()
                    return
                # Transition to LOADED under the lock; beep only if
                # this load cycle actually spent time in LOADING.
                was_loading = self._was_loading_before_ready
                self._set_load_state(LoadState.LOADED)
                self._model_is_loaded = True
                self._client_is_connecting = False
                self._client_host_loading = False
                self._last_client_connect_error = None
                self.tray.set_model_ready(self.config.model.active)
                self.logger.info("Model loaded and ready")
                # While connected as an api_endpoint client, keep an eye
                # on the host: a host that goes away must flip the tray
                # to "connecting" instead of staying green while every
                # transcribe black-holes.
                if self.config.model.active == "api_endpoint":
                    self._start_host_liveness_monitor()
                    # A persisted Remote Mode is only valid if this host
                    # explicitly allows remote typing.
                    self._enforce_remote_output_permission()
                    # Remember every route the host advertised so the
                    # next reconnect can fail over without user input.
                    self._persist_learned_endpoint_urls()
                # Play a short readiness beep so the user knows they
                # can start dictating. winsound.Beep is synchronous but
                # runs in this daemon thread — it does not block the UI.
                # See ``_play_ready_sound`` for platform fallbacks.
                # Retry-driven loads (host reconnect cycles while the host
                # is down) stay SILENT: beeping on every recovery made the
                # client chirp mysteriously throughout the day. The
                # api_endpoint client never beeps at all (even on the
                # first connect) — ``_play_ready_sound`` returns early
                # for it; the green tray icon is the ready signal.
                if was_loading and not from_retry:
                    self._play_ready_sound()
                # If the user toggled recording while the model was
                # loading, the hotkey handler stashed the request on
                # ``_pending_enable_after_load``. Trigger it now that
                # the model is ready.
                self._maybe_trigger_pending_enable()
            except ModelLoadCancelled:
                state_lock = getattr(self, "_load_state_lock", None)
                if state_lock is not None:
                    with state_lock:
                        newer_load_active = (
                            self._load_state == LoadState.LOADING
                            and getattr(self, "_active_load_generation", None)
                            != load_generation
                        )
                else:
                    newer_load_active = False
                if newer_load_active:
                    # A newer load replaced this cancelled worker; leave its
                    # state machine and adapter alone.
                    return
                # User pressed "Cancel model load" / unload while loading.
                # Stay quietly unloaded: no retry, no tray error, and no
                # queued recording that would immediately load it again.
                self.logger.info("Model load cancelled; staying unloaded")
                self._model_is_loaded = False
                self._pending_enable_after_load = False
                self._set_load_state(LoadState.IDLE)
                self._update_tray_state()
                return
            except Exception as e:
                if load_generation != self._load_generation:
                    with self._load_state_lock:
                        newer_load_active = (
                            self._load_state == LoadState.LOADING
                            and getattr(self, "_active_load_generation", None)
                            != load_generation
                        )
                    if newer_load_active:
                        # Another worker already owns the new load; leave
                        # its state machine alone.
                        return
                    # A cancel raced with a real load error. The user's
                    # intent wins: stay unloaded, do not schedule a retry
                    # that would immediately load the model again.
                    self.logger.info(
                        "Model load failed after a cancel request; staying "
                        "unloaded (%s)",
                        type(e).__name__,
                    )
                    self._model_is_loaded = False
                    self._pending_enable_after_load = False
                    self._set_load_state(LoadState.IDLE)
                    self._update_tray_state()
                    return
                # Check if this is a gated repo error (needs HuggingFace auth)
                if self._shutdown_event.is_set():
                    self.logger.info("Model load stopped during shutdown; no retry/tray readiness")
                    return
                err_name = type(e).__name__
                if "GatedRepoError" in err_name or "401" in str(e):
                    self.logger.warning(
                        "Model %s requires HuggingFace authentication",
                        self.config.model.active,
                    )
                    self._auth_prompt.request()
                    if self._auth_prompt.wait(timeout=120):
                        # Token saved, retry load
                        try:
                            self.logger.info("Retrying model load after auth...")
                            self.transcription.load_model()
                            if self._shutdown_event.is_set():
                                return
                            was_loading = self._was_loading_before_ready
                            self._set_load_state(LoadState.LOADED)
                            self._model_is_loaded = True
                            self._client_is_connecting = False
                            self._last_client_connect_error = None
                            self._client_host_loading = False
                            self.tray.set_model_ready(self.config.model.active)
                            self.logger.info("Model loaded and ready")
                            if self.config.model.active == "api_endpoint":
                                self._start_host_liveness_monitor()
                                self._enforce_remote_output_permission()
                                self._persist_learned_endpoint_urls()
                            if was_loading and not from_retry:
                                self._play_ready_sound()
                            self._maybe_trigger_pending_enable()
                            return
                        except Exception:
                            self.logger.exception("Model load failed after auth")
                    else:
                        self.logger.warning("Authentication cancelled by user")
                elif self.config.model.active == "api_endpoint":
                    # For api_endpoint, keep retrying in background so the
                    # client auto-connects once the host (or its model)
                    # comes online. The adapter now distinguishes "host
                    # unreachable" from "host reachable but its model
                    # is still loading": the latter is a transient
                    # state of the *host*, not of the client's transport,
                    # so we surface it via the loading (amber) tray
                    # colour rather than the generic
                    # client-connecting (light blue) one.
                    adapter = getattr(self.transcription, "_adapter", None)
                    host_loading = bool(adapter and adapter.is_host_model_loading)
                    self._client_host_loading = host_loading
                    # Stash the latest error on the instance so
                    # ``_update_tray_state`` can render it in the
                    # tray tooltip.  Strip noisy prefixes like
                    # "API endpoint request failed: " so the hover
                    # stays readable.
                    err_msg = str(e).strip() or "unknown error"
                    for prefix in (
                        "API endpoint request failed: ",
                        "API endpoint not reachable: ",
                        "API endpoint is not reachable: ",
                        "RuntimeError: ",
                    ):
                        if err_msg.startswith(prefix):
                            err_msg = err_msg[len(prefix):]
                    self._last_client_connect_error = err_msg[:160] or None
                    # The user explicitly does not want this logged as
                    # a WARNING: "if model not loaded, just show me with
                    # a diffeerent color. shouldnt be a warning or
                    # error." Use INFO so the line still appears in
                    # logs but does not trigger the error-highlight
                    # handler that flips the tray red.
                    if host_loading:
                        self.logger.info(
                            "Host %s reachable but its model is still "
                            "loading; will retry in background every 15s "
                            "until the host model is ready",
                            self._api_endpoint_kwargs().get("url", ""),
                        )
                    else:
                        self.logger.info(
                            "API endpoint %s not reachable; will keep "
                            "retrying in background every 15s",
                            self._api_endpoint_kwargs().get("url", ""),
                        )
                    # Transition to RETRYING atomically: prevents a
                    # concurrent caller from racing into LOADING while
                    # we are scheduling the retry (which was the
                    # 20-loads-per-second bug).
                    self._set_load_state(LoadState.RETRYING)
                    # Use the connecting flag for the generic host-down
                    # case; the host-loading case is signalled via
                    # ``_client_host_loading`` which makes the tray show
                    # amber.
                    self._client_is_connecting = not host_loading
                    self._model_load_event.set()
                    self._update_tray_state()
                    self._schedule_retry(
                        error=e, delay_seconds=15.0,
                        kind="api_endpoint",
                    )
                    return
                else:
                    self.logger.exception("Background model load failed")
                    # Surface version-specific native-dependency remediation
                    # without recommending an obsolete PyArrow downgrade.
                    # Keep logging the
                    # traceback so /asr 500 details stay accurate.
                    err_text = str(e)
                    err_lower = err_text.lower()
                    is_native_deps = (
                        "pyarrow" in err_lower
                        or "arrow.dll" in err_lower
                        or "json_" in err_text
                        or "Array2DExtensionType" in err_text
                        or "already defined" in err_lower
                        or "datasets" in err_lower and "import" in err_lower
                    )
                    if is_native_deps:
                        # Re-import here; utils.native_deps is cheap to
                        # import but the startup check already ran.
                        from src.utils.native_deps import MIN_OK_PYARROW
                        min_v = ".".join(str(p) for p in MIN_OK_PYARROW)
                        self._show_pairing_error_dialog(
                            title="VoxNote",
                            heading="Cannot load transcription model",
                            body=(
                                "A native dependency (likely pyarrow) is "
                                "incompatible with this build.\n\n"
                                f"Recommended fix:\n"
                                f"  pip install 'pyarrow>={min_v},<25'\n"
                                "or downgrade datasets:\n"
                                f"  pip install 'datasets<5.0'\n\n"
                                "Then restart the app. The pin is already in "
                                "requirements.txt for fresh installs.\n\n"
                                f"Underlying error: {type(e).__name__}: {e}"
                            ),
                        )
                    elif "Refusing to load Parakeet: CPU-only torch" in str(e):
                        # Parakeet-on-CPU guard fired. Show the user a
                        # dialog with the two options (install CUDA
                        # torch, or switch to moonshine) instead of
                        # letting them stare at a confusing silent tray.
                        self._show_pairing_error_dialog(
                            title="VoxNote",
                            heading="Parakeet cannot run on this machine",
                            body=(
                                "Parakeet TDT requires a CUDA-enabled "
                                "PyTorch build, but this machine has the "
                                "CPU-only wheel installed and no NVIDIA GPU "
                                "visible. NeMo 2.7.x Parakeet inference on "
                                "CPU deterministically crashes with a "
                                "Windows ACCESS_VIOLATION.\n\n"
                                "Pick one of the following fixes:\n\n"
                                "  Option A -- Install CUDA torch:\n"
                                "    pip install --force-reinstall "
                                "torch torchaudio \\\n"
                                "        --index-url "
                                "https://download.pytorch.org/whl/cu124\n"
                                "    then restart the app. (Requires an "
                                "NVIDIA GPU; you have an RTX 2070 SUPER on "
                                "this host.)\n\n"
                                "  Option B -- Switch to a CPU-friendly "
                                "local model:\n"
                                "    Right-click the tray icon and pick "
                                "'Moonshine' from the model menu. Moonshine "
                                "is designed to run on CPU.\n\n"
                                "The app stays alive; please pick a fix and "
                                "restart, or click the tray to switch model.",
                            ),
                        )
                    else:
                        # Anything else (e.g. ``moonshine_streaming`` not
                        # recognized by the installed transformers, or a
                        # transient HF Hub download failure) is treated
                        # as RECOVERABLE. The user's chosen model stays
                        # selected; we keep retrying the SAME model on
                        # a backoff rather than silently giving up or
                        # switching to a different one. The retry is
                        # gated by the LOADING/RETRYING state-machine
                        # so failed attempts never accumulate daemon
                        # threads.
                        self.logger.warning(
                            "Local model %r failed to load (%s: %s); "
                            "retrying the same model in 20s. The app "
                            "stays alive on its currently-selected "
                            "model -- choose 'Switch model' from the "
                            "tray menu if you would rather pick a "
                            "different one.",
                            self.config.model.active,
                            type(e).__name__,
                            str(e)[:300],
                        )
                        # Transition to RETRYING atomically.
                        self._set_load_state(LoadState.RETRYING)
                        self._schedule_retry(
                            error=e, delay_seconds=20.0,
                            kind="local",
                        )
            finally:
                # Set the event so any ``_model_load_event.wait()`` callers
                # wake up. ``_set_load_state`` was already called in the
                # try or except block above; in case of an unexpected
                # exception escape, fall back to IDLE so the next caller
                # can attempt another load.
                with self._load_state_lock:
                    if self._load_state == LoadState.LOADING:
                        # Unexpected path (an exception escaped both the
                        # try and the except branches without a state
                        # transition — defensive, should not happen).
                        self._load_state = LoadState.IDLE
                self._model_load_event.set()
                if not self._shutdown_event.is_set():
                    self._update_tray_state()

        t = threading.Thread(target=_load, daemon=True)
        self._load_worker_thread = t
        t.start()

    def _note_client_connection_failure(self, exc: Exception) -> None:
        """Surface a host-connection failure DURING dictation.

        Without this the tray kept showing the green "recording via
        host" state while every chunk POST was failing -- the user kept
        dictating into a dead session with no visual feedback ("client
        shows green connected even though host is offline"). Flips the
        client to the red disconnected state immediately and schedules
        the background reconnect.
        """
        if self.config.model.active != "api_endpoint" or getattr(exc, "status_code", None) == 503:
            return
        shutdown_event = getattr(self, "_shutdown_event", None)
        if shutdown_event is not None and shutdown_event.is_set() is True:
            return
        self._client_is_connecting = True
        err_msg = str(exc).strip() or "unknown error"
        for prefix in (
            "API endpoint request failed: ",
            "API endpoint not reachable: ",
            "API endpoint is not reachable: ",
            "RuntimeError: ",
        ):
            if err_msg.startswith(prefix):
                err_msg = err_msg[len(prefix):]
        self._last_client_connect_error = err_msg[:160] or None
        self._model_is_loaded = False
        self._update_tray_state()
        try:
            self._retry_api_endpoint_async()
        except Exception:
            self.logger.debug("Reconnect scheduling failed", exc_info=True)

    # Transcription retry constants: a mid-dictation host dropout must
    # NEVER truncate the session. Failed chunks/tails are held and
    # retried with capped exponential backoff until the host returns.
    _TRANSCRIBE_RETRY_BASE_SECONDS = 2.0
    _TRANSCRIBE_RETRY_MAX_SECONDS = 30.0

    @staticmethod
    def _is_retryable_transcription_error(exc: Exception) -> bool:
        """True for transport/server errors worth retrying.

        Connection failures (refused, timeout, unreachable) and HTTP 5xx
        are transient -- the audio is precious and the host may return
        seconds later. HTTP 4xx (bad request, auth) will never succeed
        by retrying and fails immediately.
        """
        import socket
        import urllib.error

        if isinstance(
            exc,
            (
                urllib.error.URLError,
                TimeoutError,
                ConnectionError,
                socket.timeout,
                OSError,
            ),
        ):
            return True
        msg = str(exc).lower()
        markers = (
            "request failed",      # adapter's transport wrap
            "not reachable",
            "timed out",
            "timeout",
            "still loading",       # host reachable, model warming up
            "http 500",
            "http 502",
            "http 503",
            "http 504",
            "temporarily",
        )
        return any(marker in msg for marker in markers)

    def _transcribe_with_retry(
        self,
        audio,
        source: str,
        stop_event=None,
        max_attempts: Optional[int] = None,
        request_id: Optional[str] = None,
        text_filters: Optional[bool] = None,
    ) -> str:
        """Time a logical desktop API request across all attempts/backoff."""
        kwargs = dict(source=source, stop_event=stop_event, max_attempts=max_attempts,
                      request_id=request_id, text_filters=text_filters)
        if self.config.model.active != "api_endpoint":
            return self._transcribe_with_retry_impl(audio, **kwargs)
        progress = getattr(self, "_request_progress", None)
        if progress is None:  # bare Application instances in isolated tests
            progress = self._request_progress = RequestProgress()
        token = progress.begin()
        self._update_floating_state()
        success = False
        try:
            text = self._transcribe_with_retry_impl(audio, _progress=(progress, token), **kwargs)
            success = True
            return text
        finally:
            progress.finish(token, success=success)
            self._update_floating_state()

    def _transcribe_with_retry_impl(
        self,
        audio,
        source: str,
        stop_event=None,
        max_attempts: Optional[int] = None,
        request_id: Optional[str] = None,
        text_filters: Optional[bool] = None,
        _progress=None,
    ) -> str:
        """Transcribe ``audio``, retrying transient host failures.

        Backoff doubles from ``_TRANSCRIBE_RETRY_BASE_SECONDS`` up to
        ``_TRANSCRIBE_RETRY_MAX_SECONDS``. The wait sleeps on
        ``stop_event`` (worker: session stop) or ``_shutdown_event``
        (finalizer/batch: app shutdown) so a stop/shutdown interrupts
        the sleep immediately -- the caller then decides whether to hand
        the range to the finalizer or persist it to failed-audio.
        Non-retryable errors raise immediately.

        ``max_attempts`` bounds transient retries (``None`` = forever,
        the default for streaming/finalizer/outbox paths). Remote batch
        dictation passes a small bound: when the host stays unreachable
        the caller queues the audio in the outbox and returns to idle,
        so the user can keep dictating instead of a hidden thread
        holding the session open indefinitely.
        """
        wait_event = (
            stop_event if stop_event is not None else self._shutdown_event
        )
        attempt = 0
        import uuid

        request_id = request_id or uuid.uuid4().hex
        # Filter mode is part of host job identity. Freeze it for this logical
        # recording so toggling Settings during a retry cannot start new work.
        if text_filters is None:
            text_filters = bool(self._active_text_filter_labels())
        while True:
            try:
                if self._shutdown_event.is_set() is True:
                    raise RuntimeError("Application is stopping; retain recording for later delivery")
                if _progress is not None:
                    _progress[0].set_phase(_progress[1], "working")
                if self.config.model.active == "api_endpoint":
                    text = self.transcription.transcribe(
                        audio, request_id=request_id, text_filters=text_filters,
                    )
                else:
                    text = self.transcription.transcribe(audio)
                if self._shutdown_event.is_set() is True:
                    raise RuntimeError("Application is stopping; retain recording for later delivery")
                return text
            except Exception as exc:
                # Preserve identity when callers save this recording to the
                # outbox after a timeout or shutdown.
                exc.asr_request_id = request_id
                exc.asr_text_filters = text_filters
                if not self._is_retryable_transcription_error(exc):
                    raise
                if getattr(exc, "status_code", None) != 503:
                    self._note_client_connection_failure(exc)
                attempt += 1
                if max_attempts is not None and attempt >= max_attempts:
                    # Bounded retries exhausted: surface the failure so
                    # the caller can queue the audio and move on.
                    raise
                delay = min(
                    self._TRANSCRIBE_RETRY_MAX_SECONDS,
                    self._TRANSCRIBE_RETRY_BASE_SECONDS
                    * (2 ** min(attempt - 1, 4)),
                )
                delay = min(30.0, max(delay, getattr(exc, "retry_after", 0.0)))
                self.logger.warning(
                    "%s: host unavailable or busy (%s); holding audio and "
                    "retrying in %.0fs (attempt %d)",
                    source,
                    str(exc)[:120],
                    delay,
                    attempt,
                )
                if _progress is not None:
                    _progress[0].set_phase(_progress[1], "retrying")
                if wait_event.wait(timeout=delay):
                    # Session stopped / app shutting down while the host
                    # is still down. Raise so the caller persists or
                    # hands off the audio; the finalizer keeps retrying.
                    raise

    def _save_failed_audio(
        self, audio, request_id: Optional[str] = None,
        *, text_filters: Optional[bool] = None,
    ) -> None:
        """Queue audio in the offline outbox after a transcription failure.

        Files are named ``pending_*.wav`` (not ``failed_*``): the outbox
        worker automatically retries them on the next start, or as soon
        as the host returns, and deletes each one after delivery. Old
        ``failed_*.wav`` debug artifacts from earlier versions are left
        alone on purpose -- only ``pending_*`` files are drained.
        """
        try:
            from src.outbox import save_pending

            filepath = save_pending(
                PROJECT_ROOT / "transcripts", audio, self.config.audio.sample_rate,
                request_id=request_id,
                text_filters=bool(self._active_text_filter_labels()) if text_filters is None else text_filters,
            )
            self.logger.info("Pending dictation saved to: %s", filepath)
            self._outbox_wake.set()
        except Exception:
            self.logger.exception("Could not save pending audio")

    # ------------------------------------------------------------------
    # Offline outbox (pending dictation recovery)
    # ------------------------------------------------------------------

    def _outbox_dir(self):
        """Folder the outbox worker drains (``transcripts/``)."""
        from src.outbox import default_outbox_dir

        return default_outbox_dir(PROJECT_ROOT)

    def _pending_audio_count(self) -> int:
        """Number of undelivered dictation files (tray menu label)."""
        try:
            from src.outbox import list_pending
            from src.remote_text import list_pending_text

            return len(list_pending(self._outbox_dir())) + len(list_pending_text(self._outbox_dir()))
        except Exception:
            return 0

    def _resend_pending_now(self) -> None:
        """Tray action: nudge the outbox worker to drain immediately."""
        self.logger.info("Resend pending dictation requested from tray")
        self._outbox_wake.set()

    def _outbox_worker_loop(self) -> None:
        """Deliver dictation audio recovered from previous runs.

        Runs as a daemon thread. One file at a time, only while the app
        is idle so recovered text never interleaves with live dictation.
        Transient host failures are retried forever inside
        ``_transcribe_with_retry`` (the file effectively pins the
        worker until the host returns); non-retryable failures back off
        and retry rather than discard audio. Shutdown leaves the file
        on disk for the next start.
        """
        from src.outbox import cleanup_delivered, list_pending
        from src.remote_text import list_pending_text

        failures: dict[str, int] = {}
        while not self._shutdown_event.is_set():
            try:
                # Files that were delivered but could not be unlinked are
                # marked; drop them as soon as the lock is gone.
                cleanup_delivered(self._outbox_dir())
                text_pending = list_pending_text(self._outbox_dir())
                pending = text_pending + list_pending(self._outbox_dir())
                if not pending:
                    self._outbox_wake.wait(timeout=_OUTBOX_POLL_SECONDS)
                    self._outbox_wake.clear()
                    continue
                if (
                    (self.state.state != AppState.IDLE and not text_pending)
                    or self._pending_streaming_start
                ):
                    # A live session owns the mic/model; deliver later.
                    self._outbox_wake.wait(timeout=1.0)
                    self._outbox_wake.clear()
                    continue

                path = pending[0]
                key = str(path)
                try:
                    self._outbox_deliver(path)
                    failures.pop(key, None)
                except Exception:
                    if self._shutdown_event.is_set():
                        break
                    count = failures.get(key, 0) + 1
                    failures[key] = count
                    if count >= _OUTBOX_MAX_ATTEMPTS:
                        # One permanently broken file must not block every
                        # later dictation.  Keep it (renamed) for inspection.
                        if self._quarantine_pending(path):
                            failures.pop(key, None)
                            continue
                    delay = min(
                        _OUTBOX_FAILURE_MAX_SECONDS,
                        _OUTBOX_FAILURE_BASE_SECONDS * (2 ** min(count - 1, 4)),
                    )
                    self.logger.exception(
                        "Pending dictation delivery failed (attempt %d); "
                        "retrying %s in %.0fs",
                        count,
                        path.name,
                        delay,
                    )
                    # Wake on "Resend pending now" (and on shutdown), not
                    # only after the full backoff.
                    self._outbox_wake.wait(timeout=delay)
                    self._outbox_wake.clear()
            except Exception:
                self.logger.exception("Outbox worker error")
                self._shutdown_event.wait(timeout=10.0)

    def _quarantine_pending(self, path) -> bool:
        """Move a permanently undeliverable item out of the queue.

        One corrupt or unreadable file must not starve every dictation
        queued behind it.  The item is renamed, never deleted, so it can
        still be inspected; ``pending_*.wav`` no longer matches it.
        """
        target = path.with_suffix(path.suffix + ".failed")
        try:
            path.rename(target)
        except OSError:
            self.logger.exception(
                "Could not quarantine pending dictation %s", path.name
            )
            return False
        if path.suffix != ".json":
            try:
                metadata = path.with_suffix(".json")
                if metadata.exists():
                    metadata.rename(metadata.with_suffix(metadata.suffix + ".failed"))
            except OSError:
                self.logger.warning(
                    "Could not quarantine metadata for %s", path.name
                )
        self.logger.error(
            "Pending dictation %s failed %d times and was moved to %s; "
            "later dictations are no longer blocked",
            path.name,
            _OUTBOX_MAX_ATTEMPTS,
            target.name,
        )
        return True

    def _outbox_deliver(self, path) -> None:
        """Transcribe one pending file and deliver it, then delete it.

        Success means the model processed the audio -- even an empty
        transcript is success (silence), so the file leaves the queue.
        Raises on failure; the worker decides whether to retry.
        """
        if path.name.startswith("pending_text_") and path.suffix == ".json":
            from src.remote_text import deliver_pending_text

            if not self._shutdown_event.is_set():
                self._remote_text_sending = True
                self._update_floating_state()
                try:
                    deliver_pending_text(path, self._api_endpoint_kwargs())
                    self.tray.update_menu()
                finally:
                    self._remote_text_sending = False
                    self._update_floating_state()
            return
        import numpy as np
        import soundfile as sf
        from src.outbox import mark_delivered, pending_request_id, pending_text_filters

        audio, sample_rate = sf.read(str(path), dtype="float32")
        if getattr(audio, "ndim", 1) > 1:
            audio = audio.mean(axis=1)
        target_rate = self.config.audio.sample_rate
        if sample_rate and target_rate and sample_rate != target_rate:
            # Recovered files are normally written at the configured
            # rate; resample defensively if the config changed.
            duration = len(audio) / float(sample_rate)
            target_len = max(1, int(duration * target_rate))
            audio = np.interp(
                np.linspace(0.0, duration, target_len, endpoint=False),
                np.arange(len(audio)) / float(sample_rate),
                audio,
            ).astype(np.float32)

        text = self._transcribe_with_retry(
            audio, source=f"Pending dictation {path.name}",
            request_id=pending_request_id(path),
            text_filters=pending_text_filters(path),
        )
        if isinstance(text, list):
            text = text[0] if text else ""
        text = self._apply_text_filters(str(text).strip())

        if self._shutdown_event.is_set():
            # Transcription won the race against shutdown, but the tray
            # may already be torn down. Keep the file: the next start
            # re-delivers it (the host's dedupe makes re-upload safe).
            self.logger.info(
                "Shutdown during pending dictation delivery; keeping %s "
                "for the next start",
                path.name,
            )
            return

        if text:
            self._last_activity_time = time.time()
            self.logger.info(
                "Pending dictation delivered: %d chars (%d words) from %s",
                len(text),
                len(text.split()),
                path.name,
            )
            self._last_transcription = text
            self.tray.set_last_text(text)
            self._update_floating_text(text)
            if self._is_remote_client_output_host():
                self._queue_local_remote_text(text)
                self.logger.info(
                    "Pending dictation: host pasted the transcript "
                    "(remote output mode)"
                )
            else:
                paste_text(
                    text,
                    restore_delay=effective_clipboard_restore_delay(
                        self.config.output.clipboard_restore_delay
                    ),
                )
            # Recovered text is always recorded locally, even when the
            # host did the pasting (same rule as streaming chunks), so
            # it is findable in History/Copy Last afterwards.
            self.history.add(text, self.config.model.active)
            if self._is_remote_client_output_host():
                # Same rule as batch/streaming remote mode: the host
                # pasted, but the text also stays on this device's
                # clipboard.
                self._copy_transcript_to_clipboard(text)
        else:
            self.logger.info(
                "Pending dictation %s produced empty text; dropping it",
                path.name,
            )

        # Mark the item delivered BEFORE touching the files.  A Windows
        # lock on the WAV used to make the unlink fail, after which the
        # worker re-transcribed and re-pasted the same text every pass.
        marked = mark_delivered(path)
        try:
            path.unlink()
            path.with_suffix(".json").unlink(missing_ok=True)
        except OSError:
            if not marked:
                # Neither the marker nor the delete worked: back off.
                raise
            self.logger.warning(
                "Delivered %s is still locked; it will be cleaned up later",
                path.name,
            )

    def _current_requested_language(self) -> str:
        """Requested dictation language pref, safely defaulting to auto."""
        try:
            lang = load_user_prefs().language
        except Exception:
            return "auto"
        if isinstance(lang, str) and lang in DICTATION_LANGUAGE_CODES:
            return lang
        return "auto"

    def _build_load_kwargs_for_model(self, model_name: str) -> dict:
        """Build the complete load kwargs for ``model_name``."""
        if model_name in ("canary", "cohere"):
            return build_language_load_kwargs(
                model_name,
                self._current_requested_language(),
                self.config,
            )
        if model_name == "parakeet":
            return self._parakeet_kwargs()
        if model_name == "parakeet_speakers":
            return self._parakeet_speakers_kwargs()
        if model_name == "ark_asr_small":
            return self._ark_asr_kwargs()
        if model_name == "api_endpoint":
            return self._api_endpoint_kwargs()
        return {}

    def _select_mic(self, device_id: Optional[int]) -> None:
        # Hot-switching is allowed while recording: AudioCapture.switch_device
        # stops the current stream and opens the new device without clearing
        # buffered frames, so both batch and streaming modes keep working.
        if device_id is not None:
            try:
                device_id = int(device_id)
            except (TypeError, ValueError):
                self.logger.warning(
                    "Ignoring invalid microphone device id: %r", device_id
                )
                return
        try:
            self.audio.switch_device(device_id)
        except Exception:
            self.logger.exception(
                "Failed to switch microphone to device %s", device_id
            )
            return
        self.logger.info("Switched to microphone device %s", device_id)
        self._persist("mic", "" if device_id is None else str(device_id))
        # Mirror into user_prefs.json so the choice is independent of any
        # tracked files (see user_prefs.py). The .selected_mic file remains
        # for backwards compatibility with earlier installs.
        try:
            update_user_pref(preferred_mic_device_id=device_id)
        except Exception:
            self.logger.debug("Could not update preferred_mic_device_id in user prefs")

    def _apply_audio_prefs_to_capture(self) -> None:
        """Apply persisted audio source prefs to the capture configuration.

        Safe at any time and idempotent: configure_sources only updates the
        desired configuration, which AudioCapture snapshots on next start().
        Stale persisted system-audio device ids are cleared.
        """
        try:
            prefs = load_user_prefs()
        except Exception:
            prefs = None
        source = getattr(prefs, "input_source", SOURCE_MIC)
        if source not in INPUT_SOURCES:
            source = SOURCE_MIC
        system_id = getattr(prefs, "system_audio_device_id", None)
        if system_id is not None:
            try:
                devices = list_system_audio_devices()
            except Exception:
                devices = []
            if not _is_valid_system_audio_device_id(system_id, devices):
                self.logger.warning(
                    "Persisted system audio device %s no longer available; "
                    "falling back to default",
                    system_id,
                )
                system_id = None
                try:
                    update_user_pref(system_audio_device_id=None)
                except Exception:
                    self.logger.debug(
                        "Could not clear stale system_audio_device_id in user prefs"
                    )
        try:
            self.audio.configure_sources(source, system_id)
        except Exception:
            self.logger.exception("Failed to apply audio source preferences")

    def _validate_startup_audio_prefs(self) -> None:
        """Validate the startup system-audio device against live devices.

        A stale persisted id is cleared and persisted as None; a source that
        includes system audio with no loopback candidates logs a warning (no
        crash).
        """
        try:
            system_devices = list_system_audio_devices()
        except Exception:
            system_devices = []
        try:
            source_mode = self.audio.source_mode
        except Exception:
            source_mode = SOURCE_MIC
        if source_mode not in INPUT_SOURCES:
            source_mode = SOURCE_MIC
        system_id = getattr(self.audio, "system_device_id", None)
        if system_id is not None and not _is_valid_system_audio_device_id(
            system_id, system_devices
        ):
            self.logger.warning(
                "Persisted system audio device %s no longer available; "
                "falling back to default",
                system_id,
            )
            try:
                self.audio.configure_sources(source_mode, None)
            except Exception:
                self.logger.exception(
                    "Failed to clear stale system audio device"
                )
            try:
                update_user_pref(system_audio_device_id=None)
            except Exception:
                self.logger.debug(
                    "Could not clear stale system_audio_device_id in user prefs"
                )
        if source_mode in (SOURCE_SYSTEM, SOURCE_MIC_SYSTEM) and not system_devices:
            self.logger.warning(
                "Audio input source %r requires a system-audio loopback "
                "input (%s) but none was detected",
                source_mode,
                _system_audio_loopback_hint(),
            )
        self._last_system_audio_devices = system_devices

    # --- Audio settings dialog getters/setters ---

    def _get_audio_input_source(self) -> str:
        try:
            source = load_user_prefs().input_source
            if source in INPUT_SOURCES:
                return source
        except Exception:
            pass
        try:
            source = self.audio.source_mode
            if source in INPUT_SOURCES:
                return source
        except Exception:
            pass
        return SOURCE_MIC

    def _set_audio_input_source(self, source: str) -> None:
        if source not in INPUT_SOURCES:
            self.logger.warning("Ignoring invalid audio input source: %r", source)
            return
        try:
            update_user_pref(input_source=source)
        except Exception:
            self.logger.exception("Failed to persist input_source")
        system_id = self._get_audio_system_device()
        try:
            self.audio.configure_sources(source, system_id)
        except Exception:
            self.logger.exception("Failed to configure audio input source")
        if source in (SOURCE_SYSTEM, SOURCE_MIC_SYSTEM):
            try:
                devices = list_system_audio_devices()
            except Exception:
                devices = []
            if not devices:
                self.logger.warning(
                    "Audio input source %r requires a system-audio loopback "
                    "device (e.g. %s), but none was detected",
                    source,
                    _system_audio_loopback_hint(),
                )
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def _get_audio_mic_device(self) -> Optional[int]:
        try:
            return self.audio.device_id
        except Exception:
            pass
        try:
            return load_user_prefs().preferred_mic_device_id
        except Exception:
            return None

    def _set_audio_mic_device(self, device_id: Optional[int]) -> None:
        if device_id is not None:
            try:
                device_id = int(device_id)
            except (TypeError, ValueError):
                self.logger.warning(
                    "Ignoring invalid microphone device id: %r", device_id
                )
                return
        self._select_mic(device_id)
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def _get_audio_system_device(self) -> Optional[int]:
        try:
            return self.audio.system_device_id
        except Exception:
            pass
        try:
            return load_user_prefs().system_audio_device_id
        except Exception:
            return None

    def _set_audio_system_device(self, device_id: Optional[int]) -> None:
        if device_id is not None:
            try:
                device_id = int(device_id)
            except (TypeError, ValueError):
                self.logger.warning(
                    "Ignoring invalid system audio device id: %r", device_id
                )
                return
        try:
            update_user_pref(system_audio_device_id=device_id)
        except Exception:
            self.logger.exception("Failed to persist system_audio_device_id")
        source = self._get_audio_input_source()
        try:
            self.audio.configure_sources(source, device_id)
        except Exception:
            self.logger.exception("Failed to configure system audio device")
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def _get_mic_options(self) -> list:
        try:
            return list_input_devices()
        except Exception:
            self.logger.debug("Failed to list input devices", exc_info=True)
            return []

    def _get_system_audio_options(self) -> list:
        try:
            return list_system_audio_devices()
        except Exception:
            self.logger.debug("Failed to list system audio devices", exc_info=True)
            return []

    # --- Dictation language / safe reload ---

    def _get_dictation_language(self) -> str:
        return self._current_requested_language()

    def _set_dictation_language(self, value: str) -> None:
        if value not in DICTATION_LANGUAGE_CODES:
            self.logger.warning("Ignoring invalid dictation language: %r", value)
            return
        try:
            update_user_pref(language=value)
        except Exception:
            self.logger.exception("Failed to persist dictation language")
            return
        self.logger.info("Dictation language set to: %s", value)
        try:
            active = self.config.model.active
        except Exception:
            active = None
        if active == "cohere" and value in ("ru", "uk"):
            self.logger.warning(
                "Dictation language %s is not supported by Cohere; "
                "Cohere falls back to its configured language",
                value,
            )
        self._apply_dictation_language_change()
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def _language_reload_busy(self) -> bool:
        """True when a model reload would disrupt active work."""
        try:
            if self.state.state != AppState.IDLE:
                return True
        except Exception:
            pass
        try:
            if self._model_is_loading:
                return True
        except Exception:
            pass
        try:
            if self._inflight_processing_count() > 0:
                return True
        except Exception:
            pass
        finalizer = getattr(self, "_streaming_finalize_thread", None)
        if finalizer is not None:
            try:
                if finalizer.is_alive():
                    return True
            except Exception:
                pass
        host = getattr(self, "host", None)
        if host is not None:
            try:
                if getattr(host, "is_running", False):
                    active = getattr(host, "has_active_requests", False)
                    if callable(active):
                        active = active()
                    if active:
                        return True
            except Exception:
                pass
        return False

    def _apply_dictation_language_change(self) -> None:
        try:
            active = self.config.model.active
        except Exception:
            return
        desired = self._build_load_kwargs_for_model(active)
        try:
            desired, needs_reload = self.transcription.stage_load_kwargs(desired)
        except Exception:
            self.logger.exception("Failed to stage dictation language load kwargs")
            return
        if not needs_reload:
            if getattr(self, "_pending_language_reload", None) is not None:
                self._pending_language_reload = None
            return
        if getattr(self, "_language_reload_in_progress", False):
            self._pending_language_reload = dict(desired)
            self.logger.info(
                "Dictation language change will apply when the current reload finishes"
            )
            return
        if self._language_reload_busy():
            self._pending_language_reload = dict(desired)
            self.logger.info(
                "Dictation language change will apply when idle"
            )
            return
        self._launch_language_reload_worker(desired)

    def _launch_language_reload_worker(self, desired: dict) -> None:
        if getattr(self, "_language_reload_in_progress", False):
            self._pending_language_reload = dict(desired)
            return
        self._language_reload_in_progress = True
        active_model = self.config.model.active
        desired = dict(desired)

        def _work() -> None:
            try:
                if self._language_reload_busy():
                    self._pending_language_reload = dict(desired)
                    self.logger.info(
                        "Dictation language change will apply when idle"
                    )
                    return
                with self._load_state_lock:
                    if self._load_state != LoadState.IDLE:
                        self._pending_language_reload = dict(desired)
                        return
                    self._load_state = LoadState.LOADING
                    self._was_loading_before_ready = True
                    self._load_generation += 1
                    self._model_is_loaded = False
                self._update_tray_state()
                self.logger.info(
                    "Applying dictation language change for model %s",
                    active_model,
                )
                # switch_model waits on the transcribe lock and unloads any
                # live adapter under it; never call unload_model() first.
                self.transcription.switch_model(
                    active_model,
                    self.config.model.device,
                    **desired,
                )
                self._model_is_loaded = False
                self._set_load_state(LoadState.IDLE)
                self._client_is_connecting = False
                pending = getattr(self, "_pending_language_reload", None)
                if pending is None or pending == desired:
                    self._pending_language_reload = None
                self._load_model_background()
            except Exception:
                self.logger.exception("Dictation language reload failed")
                try:
                    self._model_is_loaded = bool(
                        self.transcription.is_model_loaded
                    )
                except Exception:
                    self._model_is_loaded = False
                self._set_load_state(LoadState.IDLE)
                self._pending_language_reload = None
                try:
                    self.tray.update_menu()
                except Exception:
                    pass
                try:
                    self._update_tray_state()
                except Exception:
                    pass
            finally:
                self._language_reload_in_progress = False

        t = threading.Thread(
            target=_work,
            daemon=True,
            name="LanguageReloadWorker",
        )
        t.start()

    def _maybe_apply_pending_language(self) -> None:
        pending = getattr(self, "_pending_language_reload", None)
        if pending is None:
            return
        if getattr(self, "_language_reload_in_progress", False):
            return
        if self._language_reload_busy():
            return
        self._pending_language_reload = None
        self._launch_language_reload_worker(pending)

    def _select_model(self, model_name: str) -> None:
        if model_name not in MODEL_REGISTRY:
            self.logger.warning("Unknown model: %s", model_name)
            return
        if self.state.state == AppState.RECORDING:
            self.logger.warning("Cannot switch model while active")
            return
        if model_name in _UNAVAILABLE_MODELS or model_name in _BROKEN_MODELS:
            fallback = _first_selectable_model()
            if fallback is None:
                self.logger.warning(
                    "Model %s is not selectable in this environment "
                    "and no fallback model is available; ignoring",
                    model_name,
                )
                return
            self.logger.warning(
                "Model %s is not selectable in this environment "
                "(unavailable=%s, broken=%s); switching to fallback %s",
                model_name,
                sorted(_UNAVAILABLE_MODELS),
                sorted(_BROKEN_MODELS),
                fallback,
            )
            model_name = fallback

        if model_name == "api_endpoint":
            try:
                persisted_primary = str(
                    self._load_persisted(
                        "api_endpoint_url",
                        self.config.model.api_endpoint.url,
                    )
                ).strip()
                if persisted_primary and not persisted_primary.lower().startswith(
                    "https://"
                ):
                    self.logger.info(
                        "Persisted API endpoint %s is not https://; refusing "
                        "legacy HTTP primary. Re-pair via Connect to Host "
                        "over https://.",
                        persisted_primary,
                    )
            except Exception:
                pass

        # Invalidate any in-flight load worker and wait for it to exit before
        # tearing down the adapter. Without this, an old worker that finishes
        # after the switch can publish readiness for the old endpoint or its
        # stale-generation cleanup can reset the new load's state.
        state_lock = getattr(self, "_load_state_lock", None)
        if state_lock is not None:
            with state_lock:
                self._load_generation += 1
                old_worker = getattr(self, "_load_worker_thread", None)
        else:
            self._load_generation = getattr(self, "_load_generation", 0) + 1
            old_worker = getattr(self, "_load_worker_thread", None)
        try:
            self.transcription.request_load_cancel()
        except Exception:
            self.logger.debug(
                "Could not request model-load cancellation", exc_info=True
            )
        if (
            isinstance(old_worker, threading.Thread)
            and old_worker.is_alive()
            and old_worker is not threading.current_thread()
        ):
            old_worker.join()
        # Unload current model
        self.transcription.unload_model()
        self._model_is_loaded = False
        # Transition state machine back to IDLE so any in-flight retry
        # thread (scheduled by the previous model's failure path) sees
        # a clean state and bails. The retry thread checks
        # ``config.model.active`` after waking, but the state-machine
        # guard in ``_load_model_background`` is the primary dedup.
        self._set_load_state(LoadState.IDLE)
        # Clear any in-flight client-retry state from a previous api_endpoint
        # load attempt. The retry thread will see active_model != api_endpoint
        # and exit cleanly on its next wake.
        self._client_is_connecting = False

        # A model switch already uses current language prefs; drop any stale
        # deferred language reload that belonged to the previous model.
        self._pending_language_reload = None

        # Set up new model
        load_kwargs = self._build_load_kwargs_for_model(model_name)

        self.transcription.switch_model(
            model_name, self.config.model.device, **load_kwargs
        )
        self.config.model.active = model_name
        # Persist to BOTH the legacy ``.selected_model`` file and the
        # canonical ``user_prefs.json``.  ``_persist`` and
        # ``update_user_pref`` now log persistence failures at
        # WARNING themselves, so the user's choice being lost on the
        # next restart is visible in the log instead of silently
        # degrading back to the moonshine default.
        self._persist("model", model_name)
        try:
            update_user_pref(active_model=model_name)
        except Exception:
            self.logger.warning(
                "Failed to persist user_prefs.session.active_model=%s",
                model_name,
                exc_info=True,
            )
        self._update_tray_state()
        self.tray.set_model_name(model_name)
        self.logger.info("Switched to model: %s", model_name)

        # Pre-load new model in background
        self._load_model_background()

    def _select_cohere_language(self, lang_code: str) -> None:
        from src.models.cohere import SUPPORTED_LANGUAGES

        if lang_code not in SUPPORTED_LANGUAGES:
            return

        self.config.model.cohere.language = lang_code
        self._persist("cohere_language", lang_code)

        # Keep the global dictation language pref coherent with the
        # model-specific Cohere choice. A non-auto pref always drove the
        # effective Cohere language; move it to the new choice when it is one
        # of the shared options, otherwise reset to Auto so the Cohere
        # language menu keeps winning (logged because it is cross-model).
        if self._current_requested_language() != "auto":
            if lang_code in ("en", "de"):
                try:
                    update_user_pref(language=lang_code)
                except Exception:
                    self.logger.exception(
                        "Failed to persist dictation language for Cohere"
                    )
            else:
                try:
                    update_user_pref(language="auto")
                except Exception:
                    self.logger.exception(
                        "Failed to reset dictation language to auto"
                    )
                self.logger.info(
                    "Cohere language %s is outside the global dictation "
                    "options; moved dictation language to Auto",
                    lang_code,
                )

        self.logger.info("Cohere language set to: %s", lang_code)

        # If Cohere is currently active, reload with new language
        if self.config.model.active == "cohere":
            self._select_model("cohere")

        self.tray.update_menu()

    def _get_cohere_language(self) -> str:
        return effective_language(
            "cohere",
            self._current_requested_language(),
            self.config,
        )

    def _show_hf_token_dialog(self, icon=None, item=None) -> None:
        saved = self._run_dialog_on_main(self._show_hf_token_dialog_impl)
        if saved:
            self.tray.update_menu()
            self.logger.info("HuggingFace token configured")

    def _show_hf_token_dialog_impl(self) -> bool:
        return bool(prompt_and_save_token())

    def _show_hotkey_dialog(self, icon=None, item=None) -> None:
        """Delegates to the main thread so tkinter widgets accept input."""
        self._run_dialog_on_main(self._show_hotkeys_dialog_impl)

    def _show_hotkeys_dialog_impl(self) -> None:
        """Unified dynamic hotkey settings: toggle list + push-to-talk.

        The first toggle row is the primary binding (required); further
        toggle rows are optional, can be added with "Add Hotkey" (up to
        ``hotkey_prefs.MAX_TOGGLES``) and removed individually. Each row
        is set by pressing the keys (5 s capture window). Validation runs
        on the EDITED rows (so swapping values is allowed) and surfaces
        layout/phantom errors, duplicate toggles, PTT bare-AltGr and PTT
        collisions. Saving persists ``.selected_hotkeys`` via
        ``hotkey_prefs.encode_entries`` and removes legacy slot files.
        """
        import threading as _threading
        import time as _time
        import tkinter as tk
        from tkinter import ttk

        from src import hotkey as hotkey_mod
        from src import hotkey_prefs

        entries_toggles, entries_ptt = hotkey_prefs.load_entries(
            PROJECT_ROOT, self.config.hotkey, log=getattr(self, "logger", None)
        )
        initial_toggles = list(entries_toggles) or [
            hotkey_prefs.DEFAULT_PRIMARY
        ]

        def _dialog_height(row_count: int) -> int:
            # Header/status/buttons + one row per toggle/PTT binding.
            return max(360, min(760, 250 + 40 * max(1, row_count)))

        root = tk.Tk()
        root.title("Hotkeys")
        root.geometry(f"560x{_dialog_height(len(initial_toggles) + 1)}")
        root.attributes("-topmost", True)
        try:
            root.resizable(True, True)
        except Exception:
            pass

        frame = ttk.Frame(root, padding=20)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            frame,
            text="Press Capture, then press the keys within 5 seconds.\n"
            "Esc cancels. Hotkey 1 is the required primary toggle.",
        ).pack(anchor=tk.W)

        rows_frame = ttk.Frame(frame)
        rows_frame.pack(fill=tk.X)
        ptt_frame = ttk.Frame(frame)
        ptt_frame.pack(fill=tk.X, pady=(12, 0))

        status_var = tk.StringVar(master=root, value="")
        error_var = tk.StringVar(master=root, value="")
        result: dict = {"save": False, "toggles": [], "ptt": None}
        capture_state: dict = {"active": False}

        toggle_rows: list[dict] = []

        def _refresh_row(row: dict) -> None:
            try:
                row["var"].set(row["value"] or "(not set)")
            except Exception:
                pass

        def _set_row_value(row: dict, value: str) -> None:
            row["value"] = (value or "").strip()
            _refresh_row(row)
            error_var.set("")

        def _all_action_buttons() -> list:
            buttons = []
            for r in toggle_rows:
                for name in ("capture_btn", "remove_btn"):
                    btn = r.get(name)
                    if btn is not None:
                        buttons.append(btn)
            for name in ("capture_btn",):
                btn = ptt_row.get(name)
                if btn is not None:
                    buttons.append(btn)
            if add_btn is not None:
                buttons.append(add_btn)
            return buttons

        def _set_capturing(active: bool) -> None:
            capture_state["active"] = active
            for b in _all_action_buttons():
                try:
                    b.config(state=(tk.DISABLED if active else tk.NORMAL))
                except Exception:
                    pass

        def _build_row(
            parent,
            value: str,
            label_text: str,
            *,
            is_ptt: bool = False,
            removable: bool = False,
        ) -> dict:
            row_frame = ttk.Frame(parent)
            row_frame.pack(fill=tk.X, pady=(8, 0))
            label = ttk.Label(row_frame, text=label_text, width=22)
            label.pack(side=tk.LEFT)
            var = tk.StringVar(master=root, value=value or "(not set)")
            ttk.Label(row_frame, textvariable=var, width=24).pack(side=tk.LEFT)
            row: dict = {
                "frame": row_frame,
                "label": label,
                "var": var,
                "value": value or "",
                "is_ptt": is_ptt,
                "capture_btn": None,
                "clear_btn": None,
                "remove_btn": None,
            }
            remove_btn = None
            if not is_ptt and removable:
                remove_btn = ttk.Button(
                    row_frame,
                    text="Remove",
                    command=lambda r=row: _remove_row(r),
                    width=8,
                )
                remove_btn.pack(side=tk.RIGHT, padx=(4, 0))
            row["remove_btn"] = remove_btn
            ttk.Button(
                row_frame,
                text="Clear",
                command=lambda r=row: _set_row_value(r, ""),
                width=7,
            ).pack(side=tk.RIGHT)
            capture_btn = ttk.Button(
                row_frame,
                text="Capture",
                command=lambda r=row: _start_capture(r),
                width=9,
            )
            capture_btn.pack(side=tk.RIGHT, padx=(4, 0))
            row["capture_btn"] = capture_btn
            return row

        def _relabel_toggles() -> None:
            for index, row in enumerate(toggle_rows):
                try:
                    row["label"].config(text=f"Hotkey {index + 1} (toggle)")
                except Exception:
                    pass

        add_btn = None

        def _create_toggle_row(value: str) -> dict:
            # Only optional rows (everything after the required primary)
            # get a Remove button.
            row = _build_row(
                rows_frame,
                value,
                "Hotkey",
                is_ptt=False,
                removable=bool(toggle_rows),
            )
            toggle_rows.append(row)
            _relabel_toggles()
            return row

        def _add_row() -> None:
            added, _ = hotkey_prefs.add_toggle(
                [r["value"] for r in toggle_rows], ""
            )
            if not added:
                error_var.set(
                    f"Maximum of {hotkey_prefs.MAX_TOGGLES} hotkeys reached."
                )
                return
            _create_toggle_row("")
            try:
                root.geometry(
                    f"560x{_dialog_height(len(toggle_rows) + 1)}"
                )
            except Exception:
                pass
            error_var.set("")
            status_var.set("Added hotkey row; press Capture to set it.")

        def _remove_row(row: dict) -> None:
            if row.get("is_ptt"):
                return
            if row not in toggle_rows:
                return
            removed, _ = hotkey_prefs.remove_toggle(
                [r["value"] for r in toggle_rows], toggle_rows.index(row)
            )
            if not removed:
                error_var.set(
                    "Hotkey 1 is the primary toggle and cannot be removed."
                )
                return
            toggle_rows.remove(row)
            try:
                row["frame"].destroy()
            except Exception:
                pass
            _relabel_toggles()
            error_var.set("")
            status_var.set("")

        for value in initial_toggles:
            _create_toggle_row(value)
        ptt_row = _build_row(
            ptt_frame,
            entries_ptt or "",
            "Push-to-Talk (hold)",
            is_ptt=True,
        )

        add_frame = ttk.Frame(frame)
        add_frame.pack(fill=tk.X, pady=(8, 0))
        add_btn = ttk.Button(
            add_frame, text="Add Hotkey", command=_add_row, width=12
        )
        add_btn.pack(side=tk.LEFT)

        ttk.Label(frame, textvariable=status_var).pack(anchor=tk.W, pady=(10, 0))
        ttk.Label(frame, textvariable=error_var, foreground="red").pack(
            anchor=tk.W, pady=(4, 0)
        )

        def _start_capture(row: dict) -> None:
            if capture_state["active"]:
                return
            _set_capturing(True)
            error_var.set("")
            captured: dict = {"combo": None, "finished": False}
            deadline = _time.time() + hotkey_mod.CAPTURE_TIMEOUT_SECONDS

            def _worker() -> None:
                try:
                    captured["combo"] = hotkey_mod.capture_combo(
                        timeout=hotkey_mod.CAPTURE_TIMEOUT_SECONDS
                    )
                except Exception:
                    self.logger.exception("Hotkey capture failed")
                    captured["combo"] = None
                finally:
                    captured["finished"] = True

            _threading.Thread(target=_worker, daemon=True).start()

            def _poll() -> None:
                if captured["finished"]:
                    _set_capturing(False)
                    combo = captured["combo"]
                    if combo:
                        err = hotkey_mod.validate_hotkey_combo(combo)
                        if err is None and row.get("is_ptt") and hotkey_prefs.is_bare_altgr(combo):
                            err = "Push-to-Talk cannot be bare AltGr; pick a chord instead."
                        if err is not None:
                            error_var.set(err)
                            status_var.set("")
                        else:
                            _set_row_value(row, combo)
                            warning = hotkey_mod.hotkey_combo_warning(combo)
                            status_var.set(
                                f"Captured: {combo}"
                                + (f"  {warning}" if warning else "")
                            )
                    else:
                        status_var.set("No keys detected (timed out or Esc).")
                    return
                remaining = deadline - _time.time()
                if remaining <= 0:
                    # Worker will finish on its own timeout; keep polling
                    # briefly rather than hanging the countdown.
                    status_var.set("Press the keys now... (waiting)")
                    root.after(150, _poll)
                    return
                status_var.set(
                    f"Press the keys now... ({remaining:.0f}s, Esc cancels)"
                )
                root.after(150, _poll)

            _poll()

        def on_ok() -> None:
            toggles = [(row["value"] or "").strip() for row in toggle_rows]
            ptt = (ptt_row["value"] or "").strip()
            # Validate the EDITED rows, not the persisted config: swapping
            # two values in one session therefore produces no false errors.
            err = hotkey_prefs.validate_bindings(toggles, ptt or None)
            if err is not None:
                error_var.set(err)
                return
            result["toggles"] = [
                value for index, value in enumerate(toggles) if index == 0 or value
            ]
            result["ptt"] = ptt or None
            result["save"] = True
            root.destroy()

        def on_cancel() -> None:
            root.destroy()

        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill=tk.X, pady=(15, 0))
        ttk.Button(btn_frame, text="OK", command=on_ok, width=10).pack(
            side=tk.RIGHT, padx=(5, 0)
        )
        ttk.Button(btn_frame, text="Cancel", command=on_cancel, width=10).pack(
            side=tk.RIGHT
        )
        root.bind("<Escape>", lambda e: on_cancel())

        root.mainloop()
        if not result["save"]:
            return

        toggles = list(result["toggles"])
        ptt = result["ptt"]
        self._persist_hotkey_entries(toggles, ptt)
        self._reregister_hotkeys()
        self.tray.update_menu()
        self.logger.info(
            "Hotkeys updated: toggles=%s ptt=%s",
            toggles,
            ptt or "(off)",
        )

    def _validate_hotkey_combo(
        self, combo: str, *, allow_empty: bool = True,
        exclude: tuple = (),
    ) -> Optional[str]:
        """Validate a user-typed hotkey combo. Returns an error string or None.

        Checks that the combo resolves to at least one backend candidate
        (via the same normalization the registrar uses) and that it does
        not collide with another active hotkey. Empty means "unset" and
        is valid when ``allow_empty`` is set. ``exclude`` holds combo
        strings ignored by the collision check (the slot's own current
        value when re-capturing it in the unified dialog).
        """
        from src import hotkey as hotkey_mod

        text = (combo or "").strip()
        if not text:
            return None if allow_empty else "Enter a combination like ctrl+alt+f9."
        # Layout-aware validation: rejects phantom-only combos such as
        # ctrl+shift+> on a German layout (see hotkey.validate_hotkey_combo).
        layout_error = hotkey_mod.validate_hotkey_combo(text)
        if layout_error is not None:
            return layout_error
        exclude_norms = {
            "+".join(
                hotkey_mod._normalize_token(p)
                for p in str(e).split("+")
                if p.strip()
            )
            for e in exclude
            if e
        }
        norm = "+".join(
            hotkey_mod._normalize_token(p)
            for p in text.split("+")
            if p.strip()
        )
        occupied = {
            "+".join(
                hotkey_mod._normalize_token(p)
                for p in str(c).split("+")
                if p.strip()
            )
            for c in (
                self.config.hotkey.combo,
                self.config.hotkey.combo2,
                self.config.hotkey.combo3,
            )
            if c
        }
        if norm in (occupied - exclude_norms):
            return f"'{text}' is already used as a toggle hotkey."
        return None

    def _prompt_hotkey_dialog(
        self, title: str, initial: str, hint: str
    ) -> Optional[str]:
        """Generic press-the-keys hotkey dialog. Returns the typed combo or None.

        Shows an inline validation error and keeps the dialog open until
        the input is valid or the user cancels. Empty input clears the
        hotkey.
        """
        import tkinter as tk
        from tkinter import ttk

        result: dict[str, str | None] = {"hotkey": None}

        root = tk.Tk()
        root.title(title)
        root.geometry("400x190")
        root.attributes("-topmost", True)

        frame = ttk.Frame(root, padding=20)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text=hint).pack(anchor=tk.W)

        entry_frame = ttk.Frame(frame)
        entry_frame.pack(fill=tk.X, pady=(10, 0))

        hotkey_var = tk.StringVar(value=initial or "")
        entry = ttk.Entry(entry_frame, textvariable=hotkey_var, width=30)
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        entry.focus_set()

        error_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=error_var, foreground="red").pack(
            anchor=tk.W, pady=(4, 0)
        )

        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill=tk.X, pady=(15, 0))

        def on_ok():
            typed = hotkey_var.get().strip()
            err = self._validate_hotkey_combo(typed, allow_empty=True)
            if err is not None:
                error_var.set(err)
                return
            result["hotkey"] = typed
            root.destroy()

        def on_cancel():
            root.destroy()

        ttk.Button(btn_frame, text="OK", command=on_ok, width=10).pack(side=tk.RIGHT, padx=(5, 0))
        ttk.Button(btn_frame, text="Cancel", command=on_cancel, width=10).pack(side=tk.RIGHT)

        root.bind("<Return>", lambda e: on_ok())
        root.bind("<Escape>", lambda e: on_cancel())

        root.mainloop()
        return result["hotkey"]

    def _sync_hotkey_config_mirrors(
        self, toggles: list, ptt: Optional[str]
    ) -> None:
        """Keep the legacy ``config.hotkey`` fields in sync for compatibility.

        The dynamic list in ``.selected_hotkeys`` (and
        ``self._hotkey_toggles``) is the source of truth; the first three
        toggles and PTT are mirrored into ``config.hotkey`` for tray labels
        and older code paths.
        """
        self.config.hotkey.combo = (
            toggles[0] if toggles else "ctrl+alt+f9"
        )
        self.config.hotkey.combo2 = toggles[1] if len(toggles) > 1 else ""
        self.config.hotkey.combo3 = toggles[2] if len(toggles) > 2 else ""
        self.config.hotkey.ptt_combo = ptt

    def _persist_hotkey_entries(
        self, toggles: list, ptt: Optional[str]
    ) -> bool:
        """Persist hotkey entries to ``.selected_hotkeys`` and drop legacy files.

        Writes through ``_persist`` (atomic tmp + os.replace). Legacy
        ``.selected_hotkey*`` files are removed only after the new file is
        verified on disk, so they can never resurrect stale bindings.
        """
        from src import hotkey_prefs as hotkey_prefs

        payload = hotkey_prefs.encode_entries(toggles, ptt)
        self._persist("hotkeys", payload)
        written = False
        try:
            path = PROJECT_ROOT / hotkey_prefs.NEW_FILENAME
            written = path.read_text(encoding="utf-8") == payload
        except Exception:
            written = False
        if written:
            hotkey_prefs.delete_legacy_files(PROJECT_ROOT, log=self.logger)
        else:
            self.logger.warning(
                "Hotkey preferences were not written; keeping legacy hotkey files"
            )
        return written

    def _reregister_hotkeys(self) -> None:
        """Re-register toggles and PTT from the saved hotkey entries."""
        from src import hotkey_prefs as hotkey_prefs

        toggles, ptt = hotkey_prefs.load_entries(
            PROJECT_ROOT, self.config.hotkey, log=self.logger
        )
        self._hotkey_toggles = list(toggles)
        self._hotkey_ptt = ptt
        self._sync_hotkey_config_mirrors(toggles, ptt)
        # Locked setter: never mutate manager attributes while the health
        # monitor or a recovery worker may be reading them.
        self.hotkey.set_combos(list(toggles), ptt)
        self.hotkey.unregister()
        self.hotkey.register(
            self._on_hotkey,
            on_ptt_press=self._on_ptt_press,
            on_ptt_release=self._on_ptt_release,
        )

    def _show_hotkey_dialog_impl(self) -> None:
        """Legacy single-slot entry point; opens the unified dynamic dialog."""
        self._show_hotkeys_dialog_impl()

    def _show_ptt_hotkey_dialog(self, icon=None, item=None) -> None:
        """Open the unified hotkeys dialog (includes push-to-talk)."""
        self._run_dialog_on_main(self._show_hotkeys_dialog_impl)

    def _show_ptt_hotkey_dialog_impl(self) -> None:
        """Legacy PTT entry point; opens the unified dynamic dialog."""
        self._show_hotkeys_dialog_impl()

    def _has_hf_token(self) -> bool:
        return has_token()

    def _get_api_endpoint_target(self) -> str:
        """Return the current API endpoint target (URL:port) for tray display.

        Prefers the persisted local override so the user sees the value they
        actually set; falls back to the config default. While connected,
        shows the route actually in use (which may be an auto-learned
        Tailscale/WireGuard fallback rather than the primary URL).
        """
        cfg = self.config.model.api_endpoint
        url = self._load_persisted("api_endpoint_url", cfg.url).strip()
        port_text = self._load_persisted("api_endpoint_port", str(cfg.port))
        try:
            port = int(port_text)
        except ValueError:
            port = cfg.port
        if not url:
            return ""
        if "://" in url:
            host_part = url.split("://", 1)[1].split("/", 1)[0]
            if ":" in host_part:
                configured = url
            else:
                configured = f"{url}:{port}"
        else:
            configured = f"{url}:{port}"
        try:
            if getattr(self, "_model_is_loaded", False):
                adapter = getattr(self.transcription, "_adapter", None)
                active = (getattr(adapter, "_base_url", "") or "").strip()
                if active and active.rstrip("/") != configured.rstrip("/"):
                    return f"{active} (fallback)"
        except Exception:
            pass
        return configured

    def _schedule_retry(
        self, *, error: Optional[Exception], delay_seconds: float,
        kind: str = "local",
    ) -> None:
        """Schedule a single retry of ``_load_model_background`` after a delay.

        Replaces the previous ``_retry_api_endpoint_async`` and
        ``_retry_local_load_async`` methods. The retry sleep is done
        via ``_shutdown_event.wait(timeout=delay)`` instead of
        ``time.sleep(delay)`` so the retry wakes immediately when the
        app shuts down (the previous code kept firing retry threads
        after "Shutdown complete" was logged).

        The state-machine guard in ``_load_model_background`` ensures
        only one retry cycle is ever in flight: ``_set_load_state`` is
        called *before* this method runs (transitioning to
        ``LoadState.RETRYING``), and the retry wakes into
        ``_load_model_background`` which only proceeds if the state is
        still RETRYING (i.e. another caller did not race in and start a
        fresh load).
        """
        # Preserve the host-loading signal: if the host reported
        # ``model_loaded=false`` on the previous attempt, we want the
        # amber ``loading`` tray state to stay visible across the
        # +15s wait. Only flip the connecting flag on if we're in the
        # generic "host down" recovery path.
        if kind == "api_endpoint" and not self._client_host_loading:
            self._client_is_connecting = True
        elif kind == "local":
            # Mirror the previous cosmetic-loading behavior: the tray
            # stays amber during the wait. The state is already
            # RETRYING, which ``_update_tray_state`` does not directly
            # check for, so set the loading flag cosmetically. The
            # state machine will overwrite it on the actual load.
            with self._load_state_lock:
                if self._load_state == LoadState.RETRYING:
                    # Read-only mirror only — do NOT mutate _load_state
                    # here (the retry itself will transition back to
                    # LOADING inside _load_model_background).
                    pass
        self._update_tray_state()

        def _retry():
            # Use the shutdown event so retries are cancellable: setting
            # ``_shutdown_event`` in ``shutdown()`` wakes ALL pending
            # retry threads immediately instead of waiting for the full
            # 15s/20s delay.
            self._shutdown_event.wait(timeout=delay_seconds)
            if not self._running or self._shutdown_event.is_set():
                # App is shutting down. Clear the connecting/loading
                # signals so the tray does not flash an incomplete
                # state during teardown.
                self._client_is_connecting = False
                self._client_host_loading = False
                with self._load_state_lock:
                    if self._load_state == LoadState.RETRYING:
                        self._load_state = LoadState.IDLE
                self._update_tray_state()
                return
            if self._model_is_loaded:
                # A parallel path already succeeded.
                self._client_is_connecting = False
                self._client_host_loading = False
                with self._load_state_lock:
                    if self._load_state == LoadState.RETRYING:
                        self._load_state = LoadState.IDLE
                self._update_tray_state()
                return
            # The user may have switched models during the wait window.
            # _load_model_background reads config.model.active inside
            # _load, so just relaunch. Mark ourselves as the retry
            # thread so the state-machine guard lets us resume from
            # RETRYING (other callers must wait for this scheduled retry).
            self._load_model_background(from_retry=True)

        t = threading.Thread(target=_retry, daemon=True)
        t.start()

    def _retry_api_endpoint_async(self) -> None:
        """Legacy entry point; delegates to ``_schedule_retry``.

        Kept so older callers (and the test suite that exercises it
        directly) keep working. Internally the state machine drives
        deduplication; ``_api_retry_pending`` is mirrored from
        ``_load_state == RETRYING``.
        """
        # If we are already RETRYING with api_endpoint active, the
        # state machine has already scheduled a retry; bail.
        with self._load_state_lock:
            if (
                self._load_state == LoadState.RETRYING
                and getattr(self, "config", None) is not None
                and self.config.model.active == "api_endpoint"
            ):
                return
        # Transition to RETRYING so the state machine owns the
        # deduplication, then schedule.
        self._set_load_state(LoadState.RETRYING)
        self._schedule_retry(
            error=None, delay_seconds=15.0, kind="api_endpoint",
        )

    def _retry_local_load_async(
        self, *, initial_delay_seconds: float = 20.0,
    ) -> None:
        """Legacy entry point; delegates to ``_schedule_retry``.

        Kept for backward compatibility with tests
        (``test_post_c72fcad_fixes.py`` exercises the cosmetic-loading
        behavior). Internally the state machine handles deduplication.
        """
        with self._load_state_lock:
            if (
                self._load_state == LoadState.RETRYING
                and getattr(self, "config", None) is not None
                and self.config.model.active != "api_endpoint"
            ):
                return
        self._set_load_state(LoadState.RETRYING)
        self._schedule_retry(
            error=None, delay_seconds=initial_delay_seconds,
            kind="local",
        )

    def _start_host_liveness_monitor(self) -> None:
        """Watch an already-connected api_endpoint host while idle.

        Once the adapter reported ``_loaded=True`` nothing ever
        re-checked the host: a host that went away (reboot, WLAN/IP
        change) left the tray showing connected while every /asr POST
        black-holed until the socket timeout, and each streaming stop
        logged "finalization already in progress" while all output was
        silently dropped. The monitor probes /health every
        ``_host_liveness_interval`` seconds; on failure it flips the
        client to the disconnected state and hands recovery to the
        existing 15s retry cycle.
        """
        thread = self._host_liveness_thread
        if thread and thread.is_alive():
            return

        def _monitor() -> None:
            while True:
                if self._shutdown_event.wait(timeout=self._host_liveness_interval):
                    return
                if not self._running:
                    return
                if self.config.model.active != "api_endpoint":
                    # Model switched away; the load state machine owns
                    # everything from here.
                    return
                if not self._model_is_loaded:
                    # Unloaded by a switch or a previous failed probe;
                    # the retry machinery owns recovery now.
                    return
                if self._host_liveness_check_once():
                    continue
                return

        self._host_liveness_thread = threading.Thread(
            target=_monitor,
            daemon=True,
            name="HostLivenessMonitor",
        )
        self._host_liveness_thread.start()

    def _host_liveness_check_once(self) -> bool:
        """Single /health probe. True = host alive, keep monitoring."""
        adapter = getattr(self.transcription, "_adapter", None)
        if adapter is None or not hasattr(adapter, "check_host_alive"):
            return False
        if adapter.check_host_alive():
            # The host may have revoked remote output while connected.
            self._enforce_remote_output_permission()
            try:
                self._persist_learned_endpoint_urls()
            except Exception:
                self.logger.debug(
                    "Failed to persist learned endpoint URLs from liveness probe",
                    exc_info=True,
                )
            return True
        try:
            self._persist_learned_endpoint_urls()
        except Exception:
            self.logger.debug(
                "Failed to persist learned endpoint URLs from liveness probe",
                exc_info=True,
            )
        url = ""
        try:
            url = self._api_endpoint_kwargs().get("url", "")
        except Exception:
            pass
        self.logger.info(
            "API host %s stopped responding to /health; marking client "
            "disconnected and retrying in the background",
            url,
        )
        # Flip the load state machine to "not loaded" so the next
        # recording takes the pending-start/waiting path instead of
        # firing transcribe calls at a dead host, and so the tray shows
        # the connecting state rather than a stale green.
        self._model_is_loaded = False
        self._client_is_connecting = True
        self._update_tray_state()
        self._retry_api_endpoint_async()
        return False

    def _play_ready_sound(self) -> None:
        """Play a short tone to signal the model is ready.

        Uses ``winsound.Beep`` on Windows (synchronous, blocks the
        daemon thread for ~200ms — does NOT block the UI thread).
        Platform fallbacks are no-ops on non-Windows systems. failures
        are swallowed so a missing audio device never blocks the load
        completion path.

        The ``api_endpoint`` "model" is a connection to the remote
        host, not a local load: connecting (and reconnecting) stays
        silent by request — the tray icon turning green is the ready
        signal. Beeping on every host connect made the client chirp
        mysteriously throughout the day.
        """
        try:
            import sys as _sys
            if not _sys.platform.startswith("win"):
                return
            active = getattr(
                getattr(getattr(self, "config", None), "model", None),
                "active",
                None,
            )
            if active == "api_endpoint":
                return
            import winsound
            # 880 Hz (A5) for 200ms — pleasant, short, distinct
            # from any Windows system sound.
            winsound.Beep(880, 200)
        except Exception:
            # Never let the readiness beep propagate; it is a UX
            # nicety, not a functional requirement.
            self.logger.debug("Ready sound playback failed", exc_info=True)

    def _maybe_trigger_pending_enable(self) -> None:
        """Auto-enable recording if the user toggled the hotkey while loading.

        The user's request was: "if I enable it while its not loaded, then
        just enable it once it is loaded and keep disabled till then."

        When the hotkey fires during LOADING, ``_on_hotkey`` /
        ``_start_recording`` set ``_pending_enable_after_load = True``
        and return without starting audio capture. Once the ``_load``
        worker reaches LOADED, it calls this method. If the flag is
        set (and the app is still running, and the state is still
        IDLE — the user may have cancelled via another hotkey press),
        we kick off the actual recording.
        """
        if not self._pending_enable_after_load:
            return
        self._pending_enable_after_load = False
        if not self._running:
            return
        # Only auto-enable from IDLE. If the user pressed Stop during
        # the load, or if recording already started for another reason
        # (e.g. remote API request), do not disrupt the active state.
        from src.state import AppState
        if self.state.state != AppState.IDLE:
            return
        self.logger.info(
            "Auto-enabling recording after model-load completion"
        )
        try:
            self._start_recording()
        except Exception:
            self.logger.exception(
                "Auto-enable-after-load failed"
            )

    def _show_api_endpoint_dialog(self, icon=None, item=None) -> None:
        """Show a small tkinter dialog to edit the API endpoint URL/port.

        Also edits the optional alternate routes (Tailscale/WireGuard/LAN)
        tried after the primary. Validates input, persists via the existing
        ``_persist`` helper, and reloads the active ``api_endpoint`` model
        if the app is idle.
        Delegates to the main thread so tkinter Entry widgets accept input.
        """
        self._run_dialog_on_main(self._show_api_endpoint_dialog_impl)

    def _show_api_endpoint_dialog_impl(self) -> None:
        import tkinter as tk
        from tkinter import ttk

        cfg = self.config.model.api_endpoint
        current_url = self._load_persisted("api_endpoint_url", cfg.url).strip()
        current_port_text = self._load_persisted(
            "api_endpoint_port", str(cfg.port)
        )

        result: dict[str, str | int | list[str] | None] = {
            "url": None,
            "port": None,
            "alternates": None,
        }

        root = tk.Tk()
        root.title("Set API Endpoint")
        root.geometry("480x370")
        root.attributes("-topmost", True)

        frame = ttk.Frame(root, padding=20)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text="API Endpoint URL (https://):").pack(anchor=tk.W)
        url_var = tk.StringVar(value=current_url)
        url_entry = ttk.Entry(frame, textvariable=url_var, width=50)
        url_entry.pack(fill=tk.X, pady=(4, 12))
        url_entry.focus_set()

        ttk.Label(frame, text="Port:").pack(anchor=tk.W)
        port_var = tk.StringVar(value=current_port_text)
        port_entry = ttk.Entry(frame, textvariable=port_var, width=10)
        port_entry.pack(anchor=tk.W, pady=(4, 0))

        # Editable failover routes (Tailscale / WireGuard / extra LAN IPs).
        # The client tries the URL above first, then these in order.
        try:
            current_alternates = self._all_api_endpoint_fallback_urls()
        except Exception:
            current_alternates = []
        ttk.Label(
            frame,
            text="Alternate addresses (optional, comma/space separated):",
        ).pack(anchor=tk.W, pady=(12, 0))
        alt_var = tk.StringVar(value=", ".join(current_alternates))
        ttk.Entry(frame, textvariable=alt_var, width=50).pack(
            fill=tk.X, pady=(4, 0)
        )
        ttk.Label(
            frame,
            text="HTTPS only. Tried in order after the primary; use this for\n"
            "Tailscale or WireGuard when the LAN address is unreachable.",
            foreground="#555555",
            justify="left",
        ).pack(anchor=tk.W, pady=(4, 0))

        err_var = tk.StringVar(value="")
        ttk.Label(
            frame, textvariable=err_var, foreground="#B00020", wraplength=420
        ).pack(anchor=tk.W, pady=(4, 0))

        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill=tk.X, pady=(18, 0))

        def on_ok():
            err_var.set("")
            url_text = url_var.get().strip()
            port_text = port_var.get().strip()
            if not url_text:
                err_var.set("API endpoint URL is required.")
                return
            try:
                url_text = require_https_url(url_text)
            except ValueError as exc:
                err_var.set(str(exc))
                return
            try:
                port_value = int(port_text)
            except ValueError:
                err_var.set("Port must be a number.")
                return
            if not (1 <= port_value <= 65535):
                err_var.set("Port must be between 1 and 65535.")
                return
            try:
                from src.models.api_endpoint import parse_endpoint_urls

                alternates = parse_endpoint_urls(
                    alt_var.get(), port_value, exclude=url_text
                )
            except ValueError as exc:
                err_var.set(str(exc))
                return
            except Exception:
                self.logger.exception(
                    "Could not parse alternate endpoint addresses"
                )
                err_var.set("Alternate URL/IP is not valid.")
                return
            result["url"] = url_text
            result["port"] = port_value
            result["alternates"] = alternates
            root.destroy()

        def on_cancel():
            root.destroy()

        ttk.Button(btn_frame, text="OK", command=on_ok, width=10).pack(
            side=tk.RIGHT, padx=(5, 0)
        )
        ttk.Button(btn_frame, text="Cancel", command=on_cancel, width=10).pack(
            side=tk.RIGHT
        )

        root.bind("<Return>", lambda e: on_ok())
        root.bind("<Escape>", lambda e: on_cancel())

        root.mainloop()

        if (
            not isinstance(result["url"], str)
            or not isinstance(result["port"], int)
            or not isinstance(result["alternates"], list)
        ):
            return

        new_url = result["url"]
        new_port = result["port"]
        new_alternates = result["alternates"]
        try:
            self._set_api_endpoint_settings(
                new_url,
                new_port,
                new_alternates,
                source="api_endpoint_dialog",
            )
        except Exception:
            self.logger.exception("Could not apply API endpoint settings")
            self._show_pairing_error_dialog(
                title="Set API Endpoint",
                heading="Could not save",
                body=(
                    "The endpoint settings could not be applied.\n"
                    "See the logs for details."
                ),
            )

    def _request_pairing_window(self) -> None:
        """Ask the main loop to open or raise the Pairing Mode window.

        pystray callbacks run on a background thread, so this only sets a
        thread-safe event and returns immediately; the main loop opens or
        raises the Tk window on the next pump.
        """
        event = getattr(self, "_pairing_window_requested", None)
        if event is None:
            event = threading.Event()
            self._pairing_window_requested = event
        event.set()
        self.logger.debug("Pairing mode window requested from tray")

    def _show_pair_new_device_dialog(self, icon=None, item=None) -> None:
        """Request the modeless Pairing Mode window from the tray."""
        # Pair New Device keeps its own turn_off_on_close semantics
        # (enables 15m when was off, then turns mode off on close).
        self._pairing_window_keep_on_close = False
        self._request_pairing_window()

    def _ensure_hosting_for_pairing(self) -> bool:
        try:
            if self.host.is_running:
                return True
        except Exception:
            pass
        self.logger.info("Pairing mode: auto-enabling Host API Server")
        try:
            self._start_api_hosting()
        except Exception:
            self.logger.exception(
                "Pairing mode: failed to start Host API Server"
            )
        try:
            running = bool(self.host.is_running)
        except Exception:
            running = False
        if running:
            try:
                update_user_pref(api_host_enabled=True)
            except Exception:
                self.logger.debug("Could not persist api_host_enabled=True")
        return running

    def _set_pairing_mode_enabled(
        self, ttl_seconds: Optional[int], preset: Optional[str]
    ) -> bool:
        if not self._ensure_hosting_for_pairing():
            self.logger.warning(
                "Pairing mode not enabled: Host API Server did not start"
            )
            try:
                self.tray.update_menu()
            except Exception:
                pass
            return False
        try:
            pairing_ui.set_pairing_mode_local(
                True, ttl_seconds=ttl_seconds
            )
        except Exception:
            self.logger.exception("Could not enable pairing mode")
            try:
                self.tray.update_menu()
            except Exception:
                pass
            return False
        self._pairing_mode_preset = preset
        self.logger.info("Pairing mode enabled (ttl=%s)", ttl_seconds)
        try:
            self.tray.update_menu()
        except Exception:
            pass
        return True

    def _on_tray_enable_pairing_mode(self, ttl_seconds: Optional[int]) -> None:
        """Tray preset: enable pairing mode, then open the Pairing Mode hub.

        Only opens the window when enabling succeeded. The mode was turned
        on explicitly from the tray, so closing the window must keep it on
        (the window is opened with turn_off_on_close=False).
        """
        if not self._set_pairing_mode_enabled(
            ttl_seconds, preset_for_ttl(ttl_seconds)
        ):
            return
        self._pairing_window_keep_on_close = True
        self._request_pairing_window()

    def _set_pairing_mode_disabled(self) -> None:
        try:
            pairing_ui.set_pairing_mode_local(False)
        except Exception:
            self.logger.exception("Could not disable pairing mode")
        self._pairing_mode_preset = None
        self.logger.info("Pairing mode disabled")
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def _set_pairing_allow_owner(self, allowed: bool) -> None:
        try:
            pairing_ui.set_pairing_mode_allow_owner_local(bool(allowed))
        except Exception:
            self.logger.exception(
                "Could not update pairing mode allow_owner"
            )
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def _get_pairing_mode_for_tray(self) -> dict:
        try:
            status = pairing_ui.pairing_mode_status_local()
        except Exception:
            self.logger.debug(
                "Could not read pairing mode status for tray", exc_info=True
            )
            status = {
                "enabled": False,
                "expires_at": None,
                "expires_in": 0,
                "indefinite": False,
                "pending_requests": 0,
                "allow_owner": False,
            }
        if not isinstance(status, dict):
            status = {"enabled": False}
        result = dict(status)
        if result.get("enabled"):
            preset = getattr(self, "_pairing_mode_preset", None)
            if preset is None:
                preset = self._derive_pairing_preset(result)
            result["preset"] = preset
        else:
            result["preset"] = None
        return result

    @staticmethod
    def _derive_pairing_preset(status: dict) -> Optional[str]:
        """Map a pairing-mode status to a tray preset when none is stored.

        Admin-API enables do not touch ``_pairing_mode_preset``; derive the
        checked radio from the remaining TTL only when it matches one of the
        real tray presets. Unknown TTLs return None (no radio checked, the
        status line still shows the countdown).
        """
        if not isinstance(status, dict) or not status.get("enabled"):
            return None
        if status.get("indefinite") or status.get("expires_in") is None:
            return "indefinite"
        try:
            remaining = int(status.get("expires_in") or 0)
        except (TypeError, ValueError):
            return None
        # expires_in counts down from the chosen TTL; allow the first minute
        # of drift so an admin-enabled preset keeps its check mark.
        for preset, ttl in (("5m", 300), ("15m", 900), ("60m", 3600)):
            if ttl - 60 < remaining <= ttl:
                return preset
        return None

    def _get_pairing_endpoints(self) -> list:
        try:
            if not self.host.is_running:
                return []
            return pairing_ui.enumerate_host_endpoint_rows(
                self.host.host, self.host.port
            )
        except Exception:
            self.logger.exception("Failed to enumerate host endpoints")
            return []

    def _on_pairing_window_closed(self, turn_off: bool) -> None:
        self._pairing_mode_window = None
        if turn_off:
            self._set_pairing_mode_disabled()
        self._pairing_ui_dirty = True

    def _on_pairing_popup_closed(self, session_id: str) -> None:
        current = getattr(self, "_pairing_popup_session_id", None)
        if current is None or str(current) == str(session_id):
            self._pairing_request_popup = None
            self._pairing_popup_session_id = None
            self._pairing_ui_dirty = True

    def _open_pairing_mode_window_on_main(self) -> None:
        keep_on_close = bool(
            getattr(self, "_pairing_window_keep_on_close", False)
        )
        self._pairing_window_keep_on_close = False
        existing = getattr(self, "_pairing_mode_window", None)
        if existing is not None:
            try:
                if existing.is_open:
                    if keep_on_close:
                        try:
                            existing._turn_off_on_close = False
                        except Exception:
                            pass
                    existing.focus()
                    return
            except Exception:
                pass
            self._pairing_mode_window = None

        was_off = True
        try:
            status = pairing_ui.pairing_mode_status_local()
            if isinstance(status, dict):
                was_off = not bool(status.get("enabled"))
        except Exception:
            self.logger.debug(
                "Could not read pairing mode status", exc_info=True
            )
            was_off = True

        turn_off_on_close = False
        if was_off:
            if self._ensure_hosting_for_pairing():
                try:
                    pairing_ui.set_pairing_mode_local(
                        True, ttl_seconds=900
                    )
                    self._pairing_mode_preset = "15m"
                    self.logger.info("Pairing mode enabled (ttl=%s)", 900)
                    turn_off_on_close = True
                    try:
                        self.tray.update_menu()
                    except Exception:
                        pass
                except Exception:
                    self.logger.exception(
                        "Could not enable pairing mode from window"
                    )
            else:
                self.logger.warning(
                    "Pairing mode not enabled: Host API Server did not start"
                )
                try:
                    self.tray.update_menu()
                except Exception:
                    pass

        if keep_on_close:
            # Enabled explicitly from the tray (or requested by a tray
            # preset): closing the window must not turn mode off.
            turn_off_on_close = False

        try:
            window = PairingModeWindow(
                get_mode_status=pairing_ui.pairing_mode_status_local,
                list_requests=pairing_ui.list_live_sessions_local,
                decide=pairing_ui.decide_session_local,
                cancel=pairing_ui.cancel_session_local,
                enable_mode=lambda ttl: self._set_pairing_mode_enabled(
                    ttl, preset_for_ttl(ttl)
                ),
                disable_mode=self._set_pairing_mode_disabled,
                set_allow_owner=self._set_pairing_allow_owner,
                get_endpoints=self._get_pairing_endpoints,
                copy_text=self._copy_to_clipboard,
                on_close=self._on_pairing_window_closed,
            )
            self._pairing_mode_window = window
            window.show(turn_off_on_close=turn_off_on_close)
        except Exception:
            self.logger.exception("Failed to open Pairing Mode window")
            self._pairing_mode_window = None

    def _open_pairing_request_popup_on_main(self, session_id: str) -> None:
        sid = str(session_id or "")
        if not sid:
            return
        try:
            popup = PairingRequestPopup(
                sid,
                get_status=pairing_ui.session_status_local,
                decide=pairing_ui.decide_session_local,
                cancel=pairing_ui.cancel_session_local,
                on_closed=self._on_pairing_popup_closed,
            )
            self._pairing_request_popup = popup
            self._pairing_popup_session_id = sid
            popup.show()
        except Exception:
            self.logger.exception("Failed to open pairing request popup")
            self._pairing_request_popup = None
            self._pairing_popup_session_id = None
            self._collect_tk_garbage()

    def _pairing_ui_active(self) -> bool:
        event = getattr(self, "_pairing_window_requested", None)
        if event is not None:
            try:
                if event.is_set():
                    return True
            except Exception:
                pass
        if getattr(self, "_pairing_mode_window", None) is not None:
            return True
        if getattr(self, "_pairing_request_popup", None) is not None:
            return True
        return False

    def _pairing_mode_is_enabled(self) -> bool:
        try:
            status = pairing_ui.pairing_mode_status_local()
            return bool(
                isinstance(status, dict) and status.get("enabled")
            )
        except Exception:
            return False

    def _pump_pairing_ui(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        event = getattr(self, "_pairing_window_requested", None)
        if event is not None:
            try:
                requested = event.is_set()
            except Exception:
                requested = False
            if requested:
                try:
                    event.clear()
                except Exception:
                    pass
                try:
                    self._open_pairing_mode_window_on_main()
                except Exception:
                    self.logger.exception(
                        "Failed to open Pairing Mode window"
                    )

        window = getattr(self, "_pairing_mode_window", None)
        if window is not None:
            try:
                window.pump_once()
            except Exception:
                self.logger.exception("Pairing Mode window update failed")
                try:
                    window.close()
                except Exception:
                    pass
                self._pairing_mode_window = None
                self._pairing_ui_dirty = True
            else:
                try:
                    open_now = bool(window.is_open)
                except Exception:
                    open_now = False
                if not open_now:
                    if getattr(self, "_pairing_mode_window", None) is window:
                        self._pairing_mode_window = None
                    self._pairing_ui_dirty = True

        popup = getattr(self, "_pairing_request_popup", None)
        if popup is not None:
            try:
                popup.pump_once()
            except Exception:
                self.logger.exception(
                    "Pairing request popup update failed"
                )
                try:
                    popup.close()
                except Exception:
                    pass
                if getattr(self, "_pairing_request_popup", None) is popup:
                    self._pairing_request_popup = None
                    self._pairing_popup_session_id = None
                self._pairing_ui_dirty = True
            else:
                try:
                    open_now = bool(popup.is_open)
                except Exception:
                    open_now = False
                if not open_now:
                    if getattr(self, "_pairing_request_popup", None) is popup:
                        self._pairing_request_popup = None
                        self._pairing_popup_session_id = None
                    self._pairing_ui_dirty = True

        seen = getattr(self, "_pairing_popup_seen", None)
        if not isinstance(seen, set):
            seen = set()
            self._pairing_popup_seen = seen
        live_sessions = None
        try:
            live_sessions = pairing_ui.list_live_sessions_local()
        except Exception:
            self.logger.debug(
                "Could not list live pairing sessions", exc_info=True
            )
            live_sessions = None
        if live_sessions is not None:
            live_ids = {
                str(item.get("session_id") or "")
                for item in live_sessions
                if isinstance(item, dict)
            }
            live_ids.discard("")
            seen.intersection_update(live_ids)

        if getattr(self, "_pairing_request_popup", None) is None:
            try:
                status = pairing_ui.pairing_mode_status_local()
            except Exception:
                status = {}
            mode_enabled = bool(
                isinstance(status, dict) and status.get("enabled")
            )
            live_for_policy = (
                live_sessions if live_sessions is not None else []
            )
            try:
                candidate = pairing_ui.should_show_request_popup(
                    mode_enabled, live_for_policy, seen
                )
            except Exception:
                self.logger.debug(
                    "Could not evaluate pairing popup policy",
                    exc_info=True,
                )
                candidate = None
            if candidate:
                sid = str(candidate.get("session_id") or "")
                if sid:
                    seen.add(sid)
                    try:
                        self._open_pairing_request_popup_on_main(sid)
                    except Exception:
                        self.logger.exception(
                            "Failed to open pairing request popup"
                        )

        if getattr(self, "_pairing_ui_dirty", False):
            self._pairing_ui_dirty = False
            self._collect_tk_garbage()

    def _close_pairing_ui(self) -> None:
        popup = getattr(self, "_pairing_request_popup", None)
        if popup is not None:
            self._pairing_request_popup = None
            self._pairing_popup_session_id = None
            try:
                popup.close(notify=False)
            except TypeError:
                try:
                    popup.close()
                except Exception:
                    self.logger.exception(
                        "Failed to close pairing request popup"
                    )
            except Exception:
                self.logger.exception(
                    "Failed to close pairing request popup"
                )
        window = getattr(self, "_pairing_mode_window", None)
        if window is not None:
            self._pairing_mode_window = None
            try:
                window.close(notify=False)
            except TypeError:
                try:
                    window.close()
                except Exception:
                    self.logger.exception(
                        "Failed to close Pairing Mode window"
                    )
            except Exception:
                self.logger.exception(
                    "Failed to close Pairing Mode window"
                )
        event = getattr(self, "_pairing_window_requested", None)
        if event is not None:
            try:
                event.clear()
            except Exception:
                pass
        self._pairing_ui_dirty = False

    def _show_pairing_error_dialog(
        self, title: str, heading: str, body: str
    ) -> None:
        """Show a small modal tkinter error/info dialog.

        Delegates to the main thread for tkinter thread safety.
        """
        self._run_dialog_on_main(
            self._show_pairing_error_dialog_impl, title, heading, body
        )

    def _show_pairing_error_dialog_impl(
        self, title: str, heading: str, body: str
    ) -> None:
        import tkinter as tk
        from tkinter import ttk

        try:
            root = tk.Tk()
        except Exception:
            self.logger.error("%s: %s", heading, body)
            return
        root.title(title)
        root.attributes("-topmost", True)
        root.resizable(True, False)

        frame = ttk.Frame(root, padding=20)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text=heading, font=("", 11, "bold")).pack(anchor=tk.W)
        ttk.Label(frame, text=body, wraplength=420, justify=tk.LEFT).pack(
            anchor=tk.W, pady=(8, 12)
        )
        ttk.Button(frame, text="OK", command=root.destroy, width=10).pack(
            anchor=tk.E
        )
        root.bind("<Return>", lambda e: root.destroy())
        root.bind("<Escape>", lambda e: root.destroy())
        root.mainloop()

    def _copy_to_clipboard(self, text: str) -> None:
        """Copy ``text`` to the system clipboard, swallowing all errors.

        Used by the pairing dialogs; failures are logged and otherwise
        silent because the user can still read the values on screen.
        """
        if not text:
            return
        try:
            import pyperclip

            pyperclip.copy(text)
        except Exception:
            import tkinter as tk

            try:
                root = tk.Tk()
                root.withdraw()
                root.clipboard_clear()
                root.clipboard_append(text)
                root.update()
                root.destroy()
            except Exception:
                self.logger.exception("Clipboard copy failed")

    def _show_pair_with_host_dialog(self, icon=None, item=None) -> None:
        """Client-side pairing (method 3 matching code over pinned HTTPS).

        Collects the host URL (https default; http rejected), port, device
        name and optional alternate routes. Connects over HTTPS, observes
        the host certificate, claims the host session with ``/pair/begin``,
        shows the locally computed matching code, and on "Codes match" polls
        ``/pair/complete`` until the host allows; ``/pair/me`` must succeed
        before the token + pinned cert + host_id are persisted via
        ``src.host_pin``. Delegates to the main thread so tkinter widgets
        accept input.
        """
        self._run_dialog_on_main(self._show_pair_with_host_dialog_impl)

    def _show_pair_with_host_dialog_impl(self) -> None:
        import socket
        import threading
        import tkinter as tk
        from tkinter import ttk

        endpoint = self.config.model.api_endpoint
        default_url, default_port_value = (
            self._pairing_default_primary_endpoint()
        )
        if not str(default_url or "").strip():
            default_url = str(endpoint.url or "").strip()
        default_port = str(default_port_value)
        default_device = socket.gethostname() or "LAN device"
        # Prefill alternates from user-configured routes only (persisted
        # list or config seed), sanitized; never include learned/auto
        # Tailscale routes or trigger _all_api_endpoint_fallback_urls's
        # rewrite side effects.
        default_alternates = ", ".join(
            self._load_persisted_user_endpoint_urls(
                str(default_url or ""), default_port_value
            )
        )

        result: dict[str, object] = {
            "status": None,
            "error": None,
            "candidate": None,
            "response": None,
            "form": None,
        }
        ui: dict[str, object] = {
            "closed": False,
            "busy": False,
            "stage": "form",
            "cancel_event": threading.Event(),
            "candidate": None,
            "form": None,
        }

        root = tk.Tk()
        root.title("Connect to Host")
        root.geometry("540x620")
        root.attributes("-topmost", True)
        root.resizable(True, False)

        frame = ttk.Frame(root, padding=20)
        frame.pack(fill=tk.BOTH, expand=True)

        form_frame = ttk.Frame(frame)
        form_frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            form_frame,
            text=(
                "Enter the host endpoint shown in the host's Pairing Mode "
                "window (open 'Pair New Device...' in the host's tray)."
            ),
            font=("", 10),
        ).pack(anchor=tk.W)
        ttk.Label(
            form_frame,
            text=(
                "The host shows an https:// address; you will compare a "
                "matching code on both screens."
            ),
            font=("", 10),
        ).pack(anchor=tk.W, pady=(0, 12))

        grid = ttk.Frame(form_frame)
        grid.pack(fill=tk.X)
        grid.columnconfigure(1, weight=1)

        ttk.Label(grid, text="Host URL (https://):").grid(
            row=0, column=0, sticky=tk.W, pady=2
        )
        host_var = tk.StringVar(value=default_url)
        ttk.Entry(grid, textvariable=host_var).grid(
            row=0, column=1, sticky=tk.EW, padx=(8, 0), pady=2
        )

        ttk.Label(grid, text="Alternate URL/IP (optional):").grid(
            row=1, column=0, sticky=tk.W, pady=2
        )
        alt_var = tk.StringVar(value=default_alternates)
        ttk.Entry(grid, textvariable=alt_var).grid(
            row=1, column=1, sticky=tk.EW, padx=(8, 0), pady=2
        )

        ttk.Label(grid, text="Port:").grid(row=2, column=0, sticky=tk.W, pady=2)
        port_var = tk.StringVar(value=default_port)
        ttk.Entry(grid, textvariable=port_var, width=10).grid(
            row=2, column=1, sticky=tk.W, padx=(8, 0), pady=2
        )

        ttk.Label(grid, text="Device name:").grid(
            row=3, column=0, sticky=tk.W, pady=2
        )
        device_var = tk.StringVar(value=default_device)
        ttk.Entry(grid, textvariable=device_var).grid(
            row=3, column=1, sticky=tk.EW, padx=(8, 0), pady=2
        )

        role_frame = ttk.Frame(form_frame)
        role_frame.pack(anchor=tk.W, pady=(6, 0))
        ttk.Label(role_frame, text="This device will be:").pack(
            anchor=tk.W
        )
        requested_role_var = tk.StringVar(value="guest")
        ttk.Radiobutton(
            role_frame,
            text="Guest - transcription only",
            variable=requested_role_var,
            value="guest",
        ).pack(anchor=tk.W)
        ttk.Radiobutton(
            role_frame,
            text="Owner device - PC output",
            variable=requested_role_var,
            value="owner",
        ).pack(anchor=tk.W)

        ttk.Label(
            form_frame,
            text=(
                "HTTPS only (an explicit http:// URL is rejected; re-pair "
                "over https://).\nAlternates are tried when the host URL "
                "is unreachable; use Tailscale/WireGuard when the LAN "
                "address is down."
            ),
            foreground="#555555",
            justify="left",
        ).pack(anchor=tk.W, pady=(6, 0))

        code_frame = ttk.Frame(frame)
        ttk.Label(
            code_frame,
            text="Compare this code with the code on the host screen:",
            font=("", 11, "bold"),
        ).pack(anchor=tk.W, pady=(4, 4))
        code_var = tk.StringVar(value="")
        from src.platform_support import default_monospace_font

        ttk.Label(
            code_frame,
            textvariable=code_var,
            font=(default_monospace_font(), 24, "bold"),
            justify=tk.CENTER,
        ).pack(fill=tk.X, pady=(2, 8))
        role_var = tk.StringVar(value="")
        ttk.Label(
            code_frame,
            textvariable=role_var,
            foreground="#555555",
            wraplength=480,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(0, 6))
        ttk.Label(
            code_frame,
            text=(
                "If both screens show the same code, click 'Codes match'.\n"
                "Then wait for the host operator to click Allow."
            ),
            foreground="#555555",
            justify=tk.LEFT,
            wraplength=480,
        ).pack(anchor=tk.W)

        err_var = tk.StringVar(value="")
        err_label = ttk.Label(
            frame,
            textvariable=err_var,
            foreground="#B00020",
            wraplength=480,
            justify=tk.LEFT,
        )
        err_label.pack(anchor=tk.W, pady=(8, 0))

        status_var = tk.StringVar(value="")
        ttk.Label(
            frame,
            textvariable=status_var,
            foreground="#555555",
            wraplength=480,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(4, 0))

        btn_frame = ttk.Frame(frame)
        btn_frame.pack(fill=tk.X, pady=(14, 0))

        def close_dialog() -> None:
            if ui["closed"]:
                return
            ui["closed"] = True
            try:
                ui["cancel_event"].set()
            except Exception:
                pass
            try:
                root.destroy()
            except Exception:
                pass

        def finish_error(message: str) -> None:
            result["error"] = message
            close_dialog()

        def run_async(worker_fn, on_done) -> None:
            holder: dict[str, object] = {}

            def _worker() -> None:
                try:
                    holder["value"] = worker_fn()
                except Exception as exc:  # noqa: BLE001 - forwarded to UI
                    holder["error"] = exc

            def _poll() -> None:
                if ui["closed"]:
                    return
                if "value" in holder or "error" in holder:
                    on_done(holder.get("value"), holder.get("error"))
                    return
                try:
                    root.after(100, _poll)
                except Exception:
                    pass

            threading.Thread(target=_worker, daemon=True).start()
            try:
                root.after(100, _poll)
            except Exception:
                pass

        def show_code_stage(candidate: RemotePairingCandidate) -> None:
            ui["stage"] = "code"
            ui["candidate"] = candidate
            form_frame.pack_forget()
            code_frame.pack(
                fill=tk.BOTH, expand=True, before=err_label
            )
            connect_btn.pack_forget()
            match_btn.configure(state="normal")
            match_btn.pack(side=tk.LEFT, padx=(6, 6))

        def on_connect() -> None:
            if ui["busy"] or ui["closed"]:
                return
            err_var.set("")
            status_var.set("")
            host_text = host_var.get().strip()
            alt_text = alt_var.get().strip()
            port_text = port_var.get().strip()
            device_text = device_var.get().strip()
            if not host_text:
                err_var.set("Host URL/IP is required.")
                return
            try:
                host_text = require_https_url(host_text)
            except ValueError as exc:
                err_var.set(str(exc))
                return
            try:
                port_value = int(port_text)
            except ValueError:
                err_var.set("Port must be a number.")
                return
            if not (1 <= port_value <= 65535):
                err_var.set("Port must be between 1 and 65535.")
                return
            try:
                from src.models.api_endpoint import parse_endpoint_urls

                alternates = parse_endpoint_urls(
                    alt_text, port_value, exclude=host_text
                )
            except ValueError as exc:
                err_var.set(str(exc))
                return
            except Exception:
                err_var.set("Alternate URL/IP is not valid.")
                return
            device_name = device_text or default_device
            requested_role = (
                (requested_role_var.get() or "guest").strip().lower()
            )
            if requested_role not in ("guest", "owner"):
                requested_role = "guest"
            form = {
                "host": host_text,
                "port": port_value,
                "device_name": device_name,
                "role": requested_role,
                "alternates": alternates,
            }
            ui["form"] = form
            ui["busy"] = True
            connect_btn.configure(state="disabled")
            status_var.set("Connecting to host...")
            candidates: list[str] = []
            for candidate in [host_text, *alternates]:
                if candidate and candidate not in candidates:
                    candidates.append(candidate)

            def worker():
                errors: list[str] = []
                owner_blocked = False
                for candidate in candidates:
                    try:
                        return begin_remote_pairing(
                            host=candidate,
                            port=port_value,
                            device_name=device_name,
                            role=requested_role,
                        )
                    except PairingClientError as exc:
                        errors.append(f"{candidate}: {exc}")
                        self.logger.info(
                            "Pairing begin via %s failed: %s",
                            candidate,
                            exc,
                        )
                        if exc.code == "pair_role_not_allowed" or (
                            exc.status == 403 and requested_role == "owner"
                        ):
                            owner_blocked = True
                        if exc.status is not None:
                            break
                    except Exception as exc:
                        errors.append(f"{candidate}: {exc}")
                raise PairingClientError(
                    _pairing_begin_failure_message(
                        candidates,
                        errors,
                        requested_role=requested_role,
                        owner_blocked=owner_blocked,
                    )
                )

            def done(value, error) -> None:
                ui["busy"] = False
                if error is not None:
                    finish_error(str(error))
                    return
                candidate = value
                if not isinstance(candidate, RemotePairingCandidate):
                    finish_error("Pairing failed: invalid host response.")
                    return
                status_var.set("")
                code_var.set(candidate.code)
                if candidate.role == "owner":
                    role_text = "Owner (PC output - allowed by the host)"
                else:
                    role_text = "Guest (transcription only)"
                role_var.set(f"Granted role: {role_text}")
                show_code_stage(candidate)
                status_var.set(
                    "Codes match on the phone? Click 'Codes match' to continue."
                )

            run_async(worker, done)

        def on_codes_match() -> None:
            if ui["busy"] or ui["closed"]:
                return
            candidate = ui["candidate"]
            if not isinstance(candidate, RemotePairingCandidate):
                return
            ui["busy"] = True
            match_btn.configure(state="disabled")
            err_var.set("")
            status_var.set("Waiting for the host to allow this device...")
            cancel_event = ui["cancel_event"]
            if hasattr(cancel_event, "clear"):
                cancel_event.clear()

            def worker():
                return complete_remote_pairing(
                    candidate,
                    timeout=COMPLETE_POLL_TIMEOUT_SECONDS,
                    cancel_event=cancel_event,
                )

            def done(value, error) -> None:
                ui["busy"] = False
                if ui["closed"]:
                    return
                if error is not None:
                    if getattr(cancel_event, "is_set", lambda: False)():
                        return
                    finish_error(str(error))
                    return
                if not isinstance(value, dict) or not str(
                    value.get("token") or ""
                ).strip():
                    finish_error("The host did not return a usable token.")
                    return
                result["status"] = "paired"
                result["candidate"] = candidate
                result["response"] = value
                result["form"] = ui["form"]
                close_dialog()

            run_async(worker, done)

        def on_cancel() -> None:
            close_dialog()

        connect_btn = ttk.Button(
            btn_frame, text="Connect", command=on_connect, width=12
        )
        connect_btn.pack(side=tk.LEFT)
        match_btn = ttk.Button(
            btn_frame,
            text="Codes match",
            command=on_codes_match,
            width=14,
            state="disabled",
        )
        cancel_btn = ttk.Button(
            btn_frame, text="Cancel", command=on_cancel, width=10
        )
        cancel_btn.pack(side=tk.RIGHT)

        root.protocol("WM_DELETE_WINDOW", on_cancel)
        root.bind("<Escape>", lambda e: on_cancel())

        def on_return(_event=None):
            if ui["stage"] == "code":
                on_codes_match()
            else:
                on_connect()

        root.bind("<Return>", on_return)
        root.mainloop()

        if result.get("error"):
            self._show_pairing_error_dialog(
                title="Connect to Host",
                heading="Pairing failed",
                body=str(result["error"]),
            )
            return
        if result.get("status") != "paired":
            return

        candidate = result.get("candidate")
        response = result.get("response")
        form = result.get("form")
        if (
            not isinstance(candidate, RemotePairingCandidate)
            or not isinstance(response, dict)
            or not isinstance(form, dict)
        ):
            self._show_pairing_error_dialog(
                title="Connect to Host",
                heading="Pairing failed",
                body="The pairing dialog returned invalid values. Please try again.",
            )
            return

        token = str(response.get("token") or "").strip()
        cert_pem = str(response.get("cert_pem") or candidate.cert_pem).strip()
        host_id = str(response.get("host_id") or candidate.host_id).strip().lower()
        device_name = str(
            response.get("name") or candidate.device_name or default_device
        )
        role = str(response.get("role") or candidate.role or "guest")
        try:
            port_value = int(form.get("port") or candidate.port)
        except (TypeError, ValueError):
            port_value = int(candidate.port)
        try:
            # The entered Host URL is the configured primary; a pairing
            # that succeeded over another route (e.g. Tailscale) must not
            # silently become the stored primary. The winning route (if
            # different) becomes the first alternate.
            (
                primary_host,
                used_host,
                alternates_value,
            ) = self._resolve_paired_route_values(
                str(form.get("host") or ""),
                str(candidate.base_url or ""),
                form.get("alternates") or [],
                port_value,
            )
        except HostPinError as exc:
            self._show_pairing_error_dialog(
                title="Connect to Host",
                heading="Pairing failed",
                body=str(exc),
            )
            return

        if not token or not cert_pem or not host_id:
            self._show_pairing_error_dialog(
                title="Connect to Host",
                heading="Pairing failed",
                body="The host did not return a usable token or certificate pin.",
            )
            return

        try:
            save_host_pin(PROJECT_ROOT, token, cert_pem, host_id)
        except HostPinError as exc:
            self._show_pairing_error_dialog(
                title="Connect to Host",
                heading="Pairing failed",
                body=(
                    "The host pairing could not be saved securely.\n"
                    + str(exc)
                ),
            )
            return

        self._persist_paired_endpoint(
            primary_host, port_value, alternates_value, token
        )
        if used_host != primary_host:
            self.logger.info(
                "Paired with host %s (route used during pairing: %s) "
                "as '%s' (role=%s); %d alternate route(s) stored.",
                primary_host,
                used_host,
                device_name,
                role,
                len(alternates_value),
            )
        else:
            self.logger.info(
                "Paired with host %s as '%s' (role=%s); %d alternate "
                "route(s) stored.",
                primary_host,
                device_name,
                role,
                len(alternates_value),
            )

        previous_active = self.config.model.active
        if previous_active != "api_endpoint":
            self._select_model("api_endpoint")
        elif self.state.state != AppState.RECORDING:
            self._select_model("api_endpoint")

        role_text = (
            "Owner (PC output)"
            if role == "owner"
            else "Guest (transcription only)"
        )
        alt_line = (
            f"Alternate route(s): {len(alternates_value)}\n"
            if alternates_value
            else ""
        )
        used_line = (
            f"Connected via: {used_host}\n"
            if used_host != primary_host
            else ""
        )
        self._show_pairing_error_dialog(
            title="Connect to Host",
            heading="Connected",
            body=(
                f"Paired as '{device_name}' ({role_text}).\n"
                f"Switched to the API Endpoint model.\n"
                f"Endpoint: {primary_host}\n"
                f"{used_line}"
                f"{alt_line}"
            ),
        )
        self.tray.update_menu()

    def _is_paired_with_host(self) -> bool:
        """Return True iff a complete pinned host pairing is on disk.

        Pairing v3 requires the bearer token AND the pinned host certificate
        + matching ``host_id``; a missing/corrupt pin or a persisted
        ``http://`` URL is treated as unpaired / needs re-pair (fail closed).
        """
        try:
            if not has_host_pin(PROJECT_ROOT):
                return False
        except Exception:
            return False
        try:
            url = ""
            try:
                url = self._load_persisted("api_endpoint_url", "").strip()
            except Exception:
                url = ""
            if not url:
                try:
                    url = str(self.config.model.api_endpoint.url or "").strip()
                except Exception:
                    url = ""
            if url:
                require_https_url(url)
        except Exception:
            return False
        return True

    def _disconnect_from_host(self) -> None:
        """Forget the paired host: drop token + pin and switch to a local model.

        Implementation notes:
        - Deletes the on-disk token, pinned certificate and host_id files
          together (``clear_host_pin``).  The URL and port files are left in
          place so re-pairing with the same host is one dialog-click away.
        - Clears ``config.model.api_endpoint.token`` and forces the
          in-process ``api_endpoint`` adapter to reload with no token,
          so any in-flight /asr request from this host fails fast
          instead of replaying the stale token.
        - Switches the active model to the config default (``parakeet``
          by default, fallback ``moonshine``) so the tray icon stops
          showing the blue ``api_ready`` color and the next recording
          uses the local model.  We intentionally do NOT just stay on
          ``api_endpoint`` after disconnecting -- that would mean
          every subsequent recording tries to reach a host we just
          told the user we had forgotten.
        - Refreshes the tray menu so the next right-click shows
          "Connect to Host..." instead of "Disconnect from Host".
        """
        clear_host_pin(PROJECT_ROOT)

        # Null out the in-memory token so the api_endpoint adapter no
        # longer sends an Authorization header on the next request.
        try:
            self.config.model.api_endpoint.token = ""
        except Exception:
            pass

        # Switch active model away from api_endpoint. ``_select_model``
        # unloads the current model and rebuilds the adapter; passing
        # ``parakeet`` (or moonshine if parakeet isn't registered)
        # restores the tray icon to the local "ready" color.
        previous = self.config.model.active
        from src.models.base import MODEL_REGISTRY as _REG  # late import
        target_name: Optional[str] = None
        # Prefer parakeet; fall back through smaller / CPU-friendly
        # models; never pick api_endpoint.
        for candidate in (
            "parakeet",
            "moonshine",
            "qwen",
            "canary",
            "granite",
            "cohere",
        ):
            if (
                candidate in _REG
                and candidate not in _NOT_SELECTABLE
                and candidate != previous
            ):
                target_name = candidate
                break
        if target_name is None:
            target_name = previous
        if previous == "api_endpoint" and self.state.state != AppState.RECORDING:
            self._select_model(target_name)
        # Already on a local model (user toggled connect/disconnect
        # manually); just refresh the menu so the label flips.
        self.tray.update_menu()
        self._update_tray_state()
        self.logger.info("Disconnected from host; active model=%s", self.config.model.active)

    def _parakeet_kwargs(self) -> dict:
        return {
            "chunk_seconds": self.config.model.parakeet.chunk_seconds,
            "chunk_overlap_seconds": self.config.model.parakeet.chunk_overlap_seconds,
        }

    def _parakeet_speakers_kwargs(self) -> dict:
        cfg = self.config.model.parakeet_speakers
        return {
            "chunk_seconds": self.config.model.parakeet.chunk_seconds,
            "chunk_overlap_seconds": self.config.model.parakeet.chunk_overlap_seconds,
            "diarization_model": cfg.diarization_model,
            "min_seconds": cfg.min_seconds,
            "include_timestamps": cfg.include_timestamps,
        }

    def _ark_asr_kwargs(self) -> dict:
        return {
            "chunk_seconds": self.config.model.ark_asr.chunk_seconds,
            "chunk_overlap_seconds": self.config.model.ark_asr.chunk_overlap_seconds,
        }

    def _load_api_endpoint_fallback_urls(self) -> list[str]:
        """Alternate host routes (Tailscale / WireGuard / LAN IPs).

        Persisted as JSON in ``.selected_api_endpoint_urls``; learned
        automatically from the host's /health ``addresses`` field (see
        ``_persist_learned_endpoint_urls``) so one dead network no
        longer strands the client. The primary URL stays authoritative.
        """
        import json

        raw = self._load_persisted("api_endpoint_urls", "").strip()
        if not raw:
            return []
        try:
            items = json.loads(raw)
        except Exception:
            return []
        if not isinstance(items, list):
            return []
        return [u.strip() for u in items if isinstance(u, str) and u.strip()]

    def _effective_primary_endpoint(self) -> tuple[str, int]:
        """Host + port of the effective primary (persisted wins over config)."""
        cfg = getattr(
            getattr(getattr(self, "config", None), "model", None),
            "api_endpoint",
            None,
        )
        cfg_url = str(getattr(cfg, "url", "") or "")
        cfg_port = getattr(cfg, "port", 9000)
        try:
            url = self._load_persisted("api_endpoint_url", cfg_url)
        except Exception:
            url = cfg_url
        try:
            port_text = self._load_persisted("api_endpoint_port", str(cfg_port))
        except Exception:
            port_text = str(cfg_port)
        try:
            port = int(port_text)
        except (TypeError, ValueError):
            try:
                port = int(cfg_port)
            except (TypeError, ValueError):
                port = 9000
        return _endpoint_host_of(str(url or "")), port

    def _load_persisted_user_endpoint_urls(
        self, primary_url: str, port: int
    ) -> list[str]:
        """Sanitized user alternates only (no learned routes, no writes).

        A persisted ``api_endpoint_urls`` list is authoritative (corrupt
        JSON yields no routes, mirroring ``_all_api_endpoint_fallback_urls``
        without its rewrite side effect). When no list was ever persisted
        the config ``fallback_urls`` seed is used.
        """
        import json

        cfg = getattr(
            getattr(getattr(self, "config", None), "model", None),
            "api_endpoint",
            None,
        )
        raw = self._load_persisted("api_endpoint_urls", "").strip()
        if raw:
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None
            if isinstance(parsed, list):
                tokens = [
                    str(item).strip()
                    for item in parsed
                    if isinstance(item, str) and str(item).strip()
                ]
            else:
                tokens = []
        else:
            tokens = [
                str(url).strip()
                for url in (getattr(cfg, "fallback_urls", None) or [])
                if str(url).strip()
            ]
        return api_endpoint.sanitize_fallback_urls(tokens, port, primary_url)

    def _select_non_tailscale_primary_candidate(
        self, primary_url: str, port: int
    ) -> str:
        """Pick a valid HTTPS non-Tailscale route to replace a Tailscale primary.

        Preference: persisted user alternates (raw ``api_endpoint_urls``
        entries, in order), then the config ``model.api_endpoint.url``.
        Returns "" when none is safe/usable.
        """
        cfg = getattr(
            getattr(getattr(self, "config", None), "model", None),
            "api_endpoint",
            None,
        )
        candidates: list[str] = []
        try:
            candidates.extend(self._load_api_endpoint_fallback_urls())
        except Exception:
            pass
        cfg_url = str(getattr(cfg, "url", "") or "").strip()
        if cfg_url:
            candidates.append(cfg_url)
        try:
            primary_norm = (
                normalize_https_base_url(primary_url, port)
                if str(primary_url or "").strip()
                else ""
            )
        except HostPinError:
            primary_norm = str(primary_url or "").strip()
        for raw in candidates:
            if not isinstance(raw, str) or not raw.strip():
                continue
            try:
                normalized = normalize_https_base_url(raw.strip(), port)
            except HostPinError:
                continue
            host = _endpoint_host_of(normalized)
            if not host or api_endpoint._is_tailscale_ip(host):
                continue
            if not api_endpoint.is_valid_fallback_url(normalized):
                continue
            if primary_norm and normalized == primary_norm:
                continue
            return normalized
        return ""

    def _pairing_default_primary_endpoint(self) -> tuple[str, int]:
        """Default Host URL/port for the pairing dialog.

        If the persisted primary is a Tailscale CGNAT address and a valid
        non-Tailscale candidate exists, show that candidate instead (same
        preference as ``_promote_non_tailscale_primary``) without writing.
        """
        cfg = getattr(
            getattr(getattr(self, "config", None), "model", None),
            "api_endpoint",
            None,
        )
        cfg_url = str(getattr(cfg, "url", "") or "")
        cfg_port = getattr(cfg, "port", 9000)
        try:
            raw_url = self._load_persisted("api_endpoint_url", cfg_url).strip()
        except Exception:
            raw_url = cfg_url.strip()
        try:
            port_text = self._load_persisted("api_endpoint_port", str(cfg_port))
            port = int(port_text)
        except Exception:
            try:
                port = int(cfg_port)
            except Exception:
                port = 9000
        primary_host = _endpoint_host_of(raw_url)
        if primary_host and api_endpoint._is_tailscale_ip(primary_host):
            candidate = self._select_non_tailscale_primary_candidate(
                raw_url, port
            )
            if candidate:
                return candidate, port
        return raw_url, port

    @_persist_locked
    def _promote_non_tailscale_primary(self) -> bool:
        """Repair a Tailscale-stored primary by promoting a LAN route.

        Older pairings stored the route that won pairing (often Tailscale)
        as ``.selected_api_endpoint_url``. If a valid HTTPS non-Tailscale
        route exists (user alternate, else config URL), promote it to
        primary, demote the old Tailscale primary into user alternates
        (deduped) and persist. Idempotent and cheap: no-op unless the
        persisted primary host is Tailscale CGNAT.
        """
        import json

        try:
            cfg = getattr(
                getattr(getattr(self, "config", None), "model", None),
                "api_endpoint",
                None,
            )
            cfg_url = str(getattr(cfg, "url", "") or "")
            cfg_port = getattr(cfg, "port", 9000)
            try:
                raw_primary = (
                    self._load_persisted("api_endpoint_url", cfg_url).strip()
                    or cfg_url
                )
            except Exception:
                raw_primary = cfg_url.strip()
            try:
                port_text = self._load_persisted(
                    "api_endpoint_port", str(cfg_port)
                )
                port = int(port_text)
            except Exception:
                try:
                    port = int(cfg_port)
                except Exception:
                    port = 9000
            primary_host = _endpoint_host_of(raw_primary)
            if not (
                primary_host
                and api_endpoint._is_tailscale_ip(primary_host)
            ):
                return False
            candidate = self._select_non_tailscale_primary_candidate(
                raw_primary, port
            )
            if not candidate:
                return False
            try:
                old_primary_normalized = normalize_https_base_url(
                    raw_primary, port
                )
            except HostPinError:
                old_primary_normalized = raw_primary
            existing_user = self._load_persisted_user_endpoint_urls(
                candidate, port
            )
            new_alternates = api_endpoint.sanitize_fallback_urls(
                [old_primary_normalized, *existing_user], port, candidate
            )
            self._persist("api_endpoint_url", candidate)
            self._persist("api_endpoint_port", str(port))
            self._persist("api_endpoint_urls", json.dumps(new_alternates))
            if cfg is not None:
                try:
                    cfg.url = candidate
                    cfg.port = port
                except Exception:
                    pass
            self.logger.info(
                "Promoted non-Tailscale primary %s (was Tailscale %s); "
                "old primary kept as alternate route",
                candidate,
                raw_primary,
            )
            return True
        except Exception:
            self.logger.debug(
                "Failed to promote non-Tailscale primary endpoint",
                exc_info=True,
            )
            return False

    @_persist_locked
    def _update_learned_endpoint_scope(
        self,
        new_primary_url: str,
        new_user_urls: list[str],
        new_port: int | None = None,
        *,
        suppress_removed: bool = True,
    ) -> None:
        """Invalidate/learn-suppress old-scope learned routes on primary edits.

        Learned routes only belong to the primary ``host:port`` they were
        discovered for. When the primary stays on the same scope but the
        user edits alternates, any learned host the user removed is
        suppressed so a later /health probe cannot silently re-add it.
        Changing host or port clears learned + suppression because they
        belonged to a different endpoint.

        ``suppress_removed`` is only True for explicit settings edits.
        Fresh pairing passes False: it resets learned routes and same-scope
        suppressions so the new pairing can re-learn whatever the host
        advertises (including after a same-host re-pair).
        """
        import json

        try:
            old_host, old_port = self._effective_primary_endpoint()
            if new_port is None:
                new_port = old_port
            old_scope = _endpoint_scope(old_host, old_port)
            new_primary_host = _endpoint_host_of(new_primary_url)
            new_scope = _endpoint_scope(new_primary_host, new_port)

            old_learned: list[str] = []
            stored_learned_scope = self._load_persisted(
                "api_endpoint_learned_host", ""
            ).strip()
            if stored_learned_scope == old_scope:
                raw_learned = self._load_persisted(
                    "api_endpoint_learned_urls", ""
                )
                try:
                    parsed = json.loads(raw_learned) if raw_learned else []
                except Exception:
                    parsed = []
                if isinstance(parsed, list):
                    old_learned = [
                        str(item)
                        for item in parsed
                        if isinstance(item, str) and str(item).strip()
                    ]

            old_suppressed: list[str] = []
            stored_suppressed_scope = self._load_persisted(
                "api_endpoint_learned_suppressed_scope", ""
            ).strip()
            if stored_suppressed_scope == old_scope:
                raw_suppressed = self._load_persisted(
                    "api_endpoint_learned_suppressed", ""
                )
                try:
                    parsed = json.loads(raw_suppressed) if raw_suppressed else []
                except Exception:
                    parsed = []
                if isinstance(parsed, list):
                    for item in parsed:
                        host = _endpoint_host_of(str(item)) or str(item).strip().lower()
                        if host:
                            old_suppressed.append(host)

            if new_scope == old_scope and suppress_removed:
                new_user_hosts = {
                    _endpoint_host_of(u)
                    for u in (new_user_urls or [])
                    if str(u or "").strip()
                }
                new_suppressed = list(old_suppressed)
                for old_url in old_learned:
                    host = _endpoint_host_of(old_url)
                    if (
                        host
                        and host not in new_user_hosts
                        and host not in new_suppressed
                    ):
                        new_suppressed.append(host)
            else:
                new_suppressed = []

            self._persist("api_endpoint_learned_urls", "[]")
            self._persist("api_endpoint_learned_host", "")
            self._persist(
                "api_endpoint_learned_suppressed", json.dumps(new_suppressed)
            )
            self._persist("api_endpoint_learned_suppressed_scope", new_scope)
        except Exception:
            self.logger.debug(
                "Failed to update learned endpoint scope", exc_info=True
            )

    @staticmethod
    def _resolve_paired_route_values(
        form_host: str,
        candidate_base_url: str,
        raw_alternates: object,
        port_value: int,
    ) -> tuple[str, str, list[str]]:
        """Return ``(primary_host, used_host, alternates_value)``.

        The configured primary is always the Host URL the user entered in
        the pairing form (normalized with the port), never the route that
        happened to win ``begin_remote_pairing``. If pairing succeeded over
        a different route (e.g. an alternate/Tailscale address), that route
        is kept as the first alternate so failover tries it immediately
        after the primary. User alternates are preserved (normalized,
        deduped, primary excluded).
        """
        primary_host = normalize_https_base_url(
            str(form_host or candidate_base_url or ""), port_value
        )
        used_host = normalize_https_base_url(
            str(candidate_base_url or ""), port_value
        )
        alternates_value: list[str] = []
        if used_host != primary_host:
            alternates_value.append(used_host)
        if isinstance(raw_alternates, list):
            for alternate in raw_alternates:
                if not isinstance(alternate, str) or not alternate.strip():
                    continue
                try:
                    normalized_alt = normalize_https_base_url(
                        alternate.strip(), port_value
                    )
                except HostPinError:
                    continue
                if (
                    normalized_alt != primary_host
                    and normalized_alt not in alternates_value
                ):
                    alternates_value.append(normalized_alt)
        return primary_host, used_host, alternates_value

    @_persist_locked
    def _persist_paired_endpoint(
        self,
        used_host: str,
        port_value: int,
        alternates_value: list[str],
        token: str,
    ) -> None:
        """Persist a newly paired host (clearing stale learned routes).

        Fresh pairing deliberately does NOT suppress same-scope learned
        routes: the pairing is a new trust relationship, so whatever the
        host later advertises via /health may be re-learned.
        """
        import json

        self._update_learned_endpoint_scope(
            used_host,
            alternates_value,
            port_value,
            suppress_removed=False,
        )
        self._persist("api_endpoint_url", used_host)
        self._persist("api_endpoint_port", str(port_value))
        self._persist("api_endpoint_urls", json.dumps(alternates_value))
        self.config.model.api_endpoint.url = used_host
        self.config.model.api_endpoint.port = port_value
        self.config.model.api_endpoint.token = token

    @_persist_locked
    def _all_api_endpoint_fallback_urls(self) -> list[str]:
        """Effective alternate routes (user alternates, then learned Tailscale).

        A persisted user list (written by the settings/pairing dialogs) is
        authoritative, so removing an address in the UI sticks. The config
        ``fallback_urls`` are the initial defaults for a fresh/headless
        install with no persisted list yet. Learned Tailscale routes live in
        separate keys scoped to the primary ``host:port`` so they can never
        outlive a re-pair or pollute a different host's route list.
        """
        import json

        cfg = getattr(
            getattr(getattr(self, "config", None), "model", None),
            "api_endpoint",
            None,
        )
        cfg_url = str(getattr(cfg, "url", "") or "")
        _, port = self._effective_primary_endpoint()

        raw_primary = self._load_persisted("api_endpoint_url", cfg_url)
        if not str(raw_primary or "").strip():
            raw_primary = cfg_url
        primary_url = ""
        if str(raw_primary or "").strip():
            try:
                primary_url = normalize_https_base_url(raw_primary, port)
            except Exception:
                primary_url = ""
        primary_host = _endpoint_host_of(
            primary_url or str(raw_primary or "")
        )
        scope = _endpoint_scope(primary_host, port)

        persisted_raw = self._load_persisted("api_endpoint_urls", "").strip()
        stored_valid = False
        stored_list: list[str] = []
        if persisted_raw:
            try:
                parsed = json.loads(persisted_raw)
            except Exception:
                parsed = None
            if isinstance(parsed, list):
                stored_valid = True
                stored_list = [
                    str(item).strip()
                    for item in parsed
                    if isinstance(item, str) and str(item).strip()
                ]
            base_tokens = stored_list
        else:
            base_tokens = [
                str(url).strip()
                for url in (
                    getattr(cfg, "fallback_urls", None) or []
                )
                if str(url).strip()
            ]

        cleaned_base = api_endpoint.sanitize_fallback_urls(
            base_tokens, port, primary_url
        )
        if persisted_raw and not stored_valid:
            # Corrupt/partial JSON: keep the safe in-memory fallback list
            # but never rewrite the file from a read helper (a concurrent
            # save or transient read error must not wipe the user's list).
            self.logger.info(
                "Persisted alternate endpoint list is unreadable; ignoring it"
            )
        elif (
            persisted_raw
            and json.dumps(cleaned_base) != json.dumps(stored_list)
        ):
            self._persist("api_endpoint_urls", json.dumps(cleaned_base))

        # Learned routes only apply to the exact primary host:port scope
        # they were discovered for.
        try:
            learned_scope = self._load_persisted(
                "api_endpoint_learned_host", ""
            ).strip()
            if learned_scope == scope:
                raw_learned = self._load_persisted(
                    "api_endpoint_learned_urls", ""
                )
                try:
                    learned_parsed = (
                        json.loads(raw_learned) if raw_learned else []
                    )
                except Exception:
                    learned_parsed = []
                learned_tokens = (
                    [
                        str(item).strip()
                        for item in learned_parsed
                        if isinstance(item, str) and str(item).strip()
                    ]
                    if isinstance(learned_parsed, list)
                    else []
                )
                cleaned_learned = api_endpoint.sanitize_fallback_urls(
                    learned_tokens, port, primary_url
                )
                suppressed_hosts: set[str] = set()
                suppressed_scope = self._load_persisted(
                    "api_endpoint_learned_suppressed_scope", ""
                ).strip()
                if suppressed_scope == scope:
                    raw_suppressed = self._load_persisted(
                        "api_endpoint_learned_suppressed", ""
                    )
                    try:
                        suppressed_parsed = (
                            json.loads(raw_suppressed) if raw_suppressed else []
                        )
                    except Exception:
                        suppressed_parsed = []
                    if isinstance(suppressed_parsed, list):
                        for item in suppressed_parsed:
                            host = (
                                _endpoint_host_of(str(item))
                                or str(item).strip().lower()
                            )
                            if host:
                                suppressed_hosts.add(host)
                seen_hosts = {
                    _endpoint_host_of(url) for url in cleaned_base
                }
                for url in cleaned_learned:
                    host = _endpoint_host_of(url)
                    if (
                        not host
                        or host == primary_host
                        or host in seen_hosts
                        or host in suppressed_hosts
                    ):
                        continue
                    cleaned_base.append(url)
                    seen_hosts.add(host)
        except Exception:
            self.logger.debug(
                "Failed to merge learned endpoint URLs", exc_info=True
            )
        return cleaned_base

    def _get_api_endpoint_settings_values(self) -> tuple[str, int, list[str]]:
        """Current primary/port/fallbacks for the settings dialog."""
        cfg = self.config.model.api_endpoint
        url = self._load_persisted("api_endpoint_url", cfg.url).strip()
        port_text = self._load_persisted("api_endpoint_port", str(cfg.port))
        try:
            port = int(port_text)
        except (TypeError, ValueError):
            port = cfg.port
        return url, port, self._all_api_endpoint_fallback_urls()

    @_persist_locked
    def _set_api_endpoint_settings(
        self,
        url: str,
        port: int | str,
        fallbacks: list[str] | None,
        *,
        source: str = "api_endpoint",
    ) -> tuple[str, int, list[str]]:
        """Validate, persist, and apply the primary and alternate host routes.

        Shared by the tray "Set API Endpoint" dialog and the Settings
        window's Remote Host section. Returns the normalized tuple so the
        UI can display exactly what was stored. Raises ``ValueError`` for
        invalid input; the caller shows it to the user.
        """
        from src.models.api_endpoint import parse_endpoint_urls

        url_text = str(url or "").strip()
        if not url_text:
            raise ValueError("Host URL/IP is required.")
        try:
            url_text = require_https_url(url_text)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        try:
            port_value = int(port)
        except (TypeError, ValueError):
            raise ValueError("Port must be a number.") from None
        if not (1 <= port_value <= 65535):
            raise ValueError("Port must be between 1 and 65535.")

        raw_fallbacks = fallbacks or []
        if isinstance(raw_fallbacks, str):
            raw_fallbacks = [raw_fallbacks]
        normalized_fallbacks = parse_endpoint_urls(
            ", ".join(
                str(item).strip()
                for item in raw_fallbacks
                if str(item).strip()
            ),
            port_value,
            exclude=url_text,
        )

        # Update learned route scope BEFORE persisting the new primary so
        # the helper still sees the old effective primary/port.
        self._update_learned_endpoint_scope(
            url_text, normalized_fallbacks, port_value
        )
        self.config.model.api_endpoint.url = url_text
        self.config.model.api_endpoint.port = port_value
        self._persist("api_endpoint_url", url_text)
        self._persist("api_endpoint_port", str(port_value))
        import json

        self._persist(
            "api_endpoint_urls", json.dumps(normalized_fallbacks)
        )
        self.logger.info(
            "API endpoint set to %s:%d (%d alternate route(s), source=%s)",
            url_text,
            port_value,
            len(normalized_fallbacks),
            source,
        )

        if (
            self.config.model.active == "api_endpoint"
            and self.state.state != AppState.RECORDING
        ):
            self._schedule_api_endpoint_reconnect()
        try:
            self.tray.update_menu()
        except Exception:
            self.logger.debug(
                "Could not refresh tray after endpoint change", exc_info=True
            )
        return url_text, port_value, normalized_fallbacks

    def _schedule_api_endpoint_reconnect(self) -> None:
        """Reconnect the API endpoint without blocking the caller (Tk).

        ``_select_model`` waits for any in-flight load worker and for the
        inference lock, so calling it directly from the Settings dialog's
        Save button could freeze the Tk main thread for the whole probe
        budget of an unreachable host.
        """

        def _work() -> None:
            try:
                self._select_model("api_endpoint")
            except Exception:
                self.logger.exception("API endpoint reconnect failed")

        thread = threading.Thread(
            target=_work,
            name="ApiEndpointReconnect",
            daemon=True,
        )
        self._endpoint_reconnect_thread = thread
        thread.start()

    @_persist_locked
    def _persist_learned_endpoint_urls(self) -> None:
        """Persist host-advertised Tailscale routes in their own scoped keys.

        Advertised LAN addresses are ignored (only Tailscale CGNAT
        100.64.0.0/10 routes are learned). Routes the user removed in the
        settings UI stay suppressed for the same primary scope, and the
        primary host itself is never learned as a fallback.

        Stale stored learned routes are cleared only when the adapter's
        latest successful /health explicitly carried an ``addresses`` list
        (even an empty or LAN-only one). A payload without that key (older
        host) or a failed probe keeps the stored routes. When clearing, a
        learned route that is currently serving requests is retained so
        liveness updates do not delete the only working route mid-session.
        """
        import json

        try:
            adapter = getattr(self.transcription, "_adapter", None)
            primary_host, primary_port = self._effective_primary_endpoint()
            scope = _endpoint_scope(primary_host, primary_port)
            raw_adapter_base = getattr(adapter, "_base_url", "")
            adapter_base = (
                raw_adapter_base if isinstance(raw_adapter_base, str) else ""
            )
            adapter_host = _endpoint_host_of(adapter_base)
            if adapter_host:
                known_hosts = {primary_host}
                try:
                    for candidate in self._all_api_endpoint_fallback_urls():
                        known_hosts.add(_endpoint_host_of(candidate))
                except Exception:
                    pass
                if adapter_host not in known_hosts:
                    self.logger.debug(
                        "Skipping learned routes from stale adapter %s "
                        "(current primary %s)",
                        adapter_base,
                        scope,
                    )
                    return

            # Only act when the adapter's latest successful /health
            # payload explicitly carried an ``addresses`` list.
            if not bool(
                getattr(adapter, "advertised_addresses_present", False)
            ):
                return
            advertised = list(
                getattr(adapter, "advertised_base_urls", None) or []
            )

            suppressed_hosts: set[str] = set()
            suppressed_scope = self._load_persisted(
                "api_endpoint_learned_suppressed_scope", ""
            ).strip()
            if suppressed_scope == scope:
                raw_suppressed = self._load_persisted(
                    "api_endpoint_learned_suppressed", ""
                )
                try:
                    suppressed_parsed = (
                        json.loads(raw_suppressed) if raw_suppressed else []
                    )
                except Exception:
                    suppressed_parsed = []
                if isinstance(suppressed_parsed, list):
                    for item in suppressed_parsed:
                        host = (
                            _endpoint_host_of(str(item))
                            or str(item).strip().lower()
                        )
                        if host:
                            suppressed_hosts.add(host)

            learned: list[str] = []
            seen_hosts: set[str] = set()
            for raw_url in advertised:
                if not isinstance(raw_url, str) or not raw_url.strip():
                    continue
                candidate_host = _endpoint_host_of(raw_url)
                if not api_endpoint._is_tailscale_ip(candidate_host):
                    continue
                try:
                    normalized = normalize_https_base_url(
                        raw_url.strip(), primary_port
                    )
                except HostPinError:
                    continue
                host = _endpoint_host_of(normalized)
                if (
                    not host
                    or host == primary_host
                    or host in suppressed_hosts
                    or host in seen_hosts
                ):
                    continue
                seen_hosts.add(host)
                learned.append(normalized)

            if learned:
                self._persist(
                    "api_endpoint_learned_urls", json.dumps(learned)
                )
                self._persist("api_endpoint_learned_host", scope)
                self.logger.info(
                    "Learned %d Tailscale host route(s): %s",
                    len(learned),
                    ", ".join(learned),
                )
                return

            # Host no longer advertises any learnable route: clear stale
            # stored learned routes for this scope, but retain the learned
            # route currently serving requests (if any) so liveness
            # bookkeeping never deletes the only working route.
            retained: list[str] = []
            try:
                stored_scope = self._load_persisted(
                    "api_endpoint_learned_host", ""
                ).strip()
                if stored_scope == scope and adapter_base:
                    try:
                        adapter_base_norm = normalize_https_base_url(
                            adapter_base, primary_port
                        )
                    except HostPinError:
                        adapter_base_norm = adapter_base.strip()
                    raw_stored = self._load_persisted(
                        "api_endpoint_learned_urls", ""
                    )
                    try:
                        stored_parsed = (
                            json.loads(raw_stored) if raw_stored else []
                        )
                    except Exception:
                        stored_parsed = []
                    if isinstance(stored_parsed, list):
                        for item in stored_parsed:
                            if not isinstance(item, str) or not item.strip():
                                continue
                            try:
                                stored_norm = normalize_https_base_url(
                                    item.strip(), primary_port
                                )
                            except HostPinError:
                                stored_norm = item.strip()
                            if stored_norm == adapter_base_norm:
                                retained = [stored_norm]
                                break
            except Exception:
                retained = []
            if retained:
                self._persist(
                    "api_endpoint_learned_urls", json.dumps(retained)
                )
                self._persist("api_endpoint_learned_host", scope)
                self.logger.info(
                    "Keeping active learned Tailscale route %s while the "
                    "host advertises no learned routes",
                    retained[0],
                )
            else:
                self._persist("api_endpoint_learned_urls", "[]")
                self._persist("api_endpoint_learned_host", "")
                self.logger.info(
                    "Clearing stale learned Tailscale routes for %s "
                    "(host advertises none)",
                    scope,
                )
        except Exception:
            self.logger.debug(
                "Failed to persist learned endpoint URLs", exc_info=True
            )

    def _api_endpoint_kwargs(self) -> dict:
        endpoint = self.config.model.api_endpoint
        port_text = self._load_persisted("api_endpoint_port", str(endpoint.port))
        try:
            port = int(port_text)
        except ValueError:
            port = endpoint.port
        # Prefer the live attribute; fall back to the persisted file when
        # it does not exist yet. ``__init__`` may build these kwargs
        # before the attribute is restored (startup ordering), and a
        # persisted Remote Mode must never silently degrade to "client".
        destination = getattr(self, "_remote_client_output_destination", "")
        if not destination:
            destination = (
                self._load_persisted("remote_client_output_destination", "client")
                .strip()
                .lower()
                or "client"
            )
        # Config fallbacks (permanent/headless) plus addresses persisted by
        # the pairing/Set API Endpoint dialogs or learned from /health.
        fallback_urls = self._all_api_endpoint_fallback_urls()
        pin_error = ""
        try:
            pin, pin_problem = resolve_host_pin_state(PROJECT_ROOT)
        except Exception:
            pin, pin_problem = HostPin(), MISSING_PIN_MESSAGE
        if pin.complete and not pin_problem:
            token = pin.token
            pinned_cert_pem = pin.cert_pem
            host_id = pin.host_id
            pin_error = ""
        else:
            # Fail closed: without a complete pinned identity (token +
            # certificate + matching host_id) treat the client as unpaired:
            # pass no pin/token so the adapter refuses to send requests, and
            # carry the specific resolver diagnosis (legacy token-only,
            # incomplete, corrupt, mismatch, unreadable) so the adapter can
            # report it instead of a generic missing-pin message.
            token = ""
            pinned_cert_pem = ""
            host_id = ""
            pin_error = pin_problem or MISSING_PIN_MESSAGE
        return {
            "url": self._load_persisted("api_endpoint_url", endpoint.url),
            "port": port,
            "token": token,
            "pinned_cert_pem": pinned_cert_pem,
            "host_id": host_id,
            "pin_error": pin_error,
            "timeout_seconds": endpoint.timeout_seconds,
            "fallback_urls": fallback_urls,
            "output_destination": destination,
        }

    def _is_remote_client_output_host(self) -> bool:
        return getattr(self, "_remote_client_output_destination", "client") == "host"

    def _host_allows_remote_output(self) -> bool:
        """Host-owned permission for remote typing; fail closed."""
        if self.config.model.active != "api_endpoint":
            return False
        transcription = getattr(self, "transcription", None)
        adapter = getattr(transcription, "_adapter", None)
        return getattr(adapter, "remote_output_allowed", False) is True

    def _enforce_remote_output_permission(self) -> None:
        """Downgrade a persisted Remote Mode when the host forbids it."""
        if getattr(
            self, "_remote_client_output_destination", "client"
        ) != "host":
            return
        if self._host_allows_remote_output():
            return
        self._remote_client_output_destination = "client"
        try:
            self._persist("remote_client_output_destination", "client")
        except Exception:
            self.logger.debug(
                "Could not persist local output after host denied remote output",
                exc_info=True,
            )
        try:
            self.transcription.update_api_endpoint_output_destination("client")
        except Exception:
            self.logger.debug(
                "Could not downgrade the API adapter output destination",
                exc_info=True,
            )
        self.logger.warning(
            "Host does not allow remote output; switched this client to LOCAL"
        )
        self._notify_remote_output_disabled()
        try:
            self.tray.update_menu()
        except Exception:
            pass
        self._update_floating_state()

    def _notify_remote_output_disabled(self) -> None:
        text = (
            "Host does not allow remote output. Stay in LOCAL mode or ask "
            "the host operator to enable it."
        )
        controller = getattr(self, "_floating_controller", None)
        if controller is not None:
            try:
                controller.show_notice(text, error=True)
            except Exception:
                self.logger.debug(
                    "Could not show remote-output notice", exc_info=True
                )

    def _update_active_api_endpoint_output_destination(self) -> None:
        if self.config.model.active != "api_endpoint":
            return
        # Service updates both live adapter and future load kwargs, even when
        # unloaded. There is no reason to re-select/reload the model here.
        self.transcription.update_api_endpoint_output_destination(
            self._remote_client_output_destination
        )

    def _can_change_output_destination(self) -> bool:
        """Whether the Local/Remote text destination may change right now.

        The destination decides where the finished TEXT goes, not where
        the inference happens, so it may change while a recording is
        still running: the toggle applies from now on -- to the API
        request that starts when you stop, or to the paste that follows
        a local transcription.  Nothing is unloaded and no model is
        switched.

        It may *not* change while a streaming session runs (the session
        already negotiated its destination) or while a transcription is
        in flight (its delivery decision is already made).
        """
        state = getattr(self, "state", None)
        if state is None:
            return True
        current = state.state
        if current == AppState.IDLE:
            return True
        if current == AppState.RECORDING and not self._is_streaming_mode_enabled():
            return True
        return False

    def _toggle_remote_client_output(self) -> None:
        finalizer = getattr(self, "_streaming_finalize_thread", None)
        request = self._request_progress_snapshot()
        if (
            not self._can_change_output_destination()
            or (finalizer is not None and finalizer.is_alive())
            or (request is not None and request.active_count)
        ):
            self.logger.info("Finish current dictation before changing output target")
            return
        new_destination = (
            "host" if self._remote_client_output_destination == "client" else "client"
        )
        if new_destination == "host" and not self._host_allows_remote_output():
            self.logger.warning(
                "Host does not allow remote output; staying in LOCAL mode"
            )
            self._notify_remote_output_disabled()
            return
        self._remote_client_output_destination = new_destination
        self._persist("remote_client_output_destination", self._remote_client_output_destination)
        self.logger.info(
            "Remote client output destination: %s",
            self._remote_client_output_destination,
        )
        # Destination is not an inference location. Never unload/switch here.
        self._update_active_api_endpoint_output_destination()
        self.tray.update_menu()
        self._update_floating_state()

    def _force_unload_client_model(self, reason: str = "") -> None:
        """Unload any loaded model so the client does not waste RAM.

        Called when the client is in a state where the host does the
        transcription: paired to a host (api_endpoint active), or
        Remote Mode is on. Safe to call when nothing is loaded.
        """
        if self.transcription.is_model_loaded:
            if reason:
                self.logger.info("Unloading client model: %s", reason)
            else:
                self.logger.info("Unloading client model")
            self.transcription.unload_model()
            self._model_is_loaded = False
            # Transition state machine back to IDLE so any pending
            # retry thread sees a clean state and bails. The legacy
            # boolean mirror on ``_model_is_loading`` is updated by
            # ``_set_load_state``.
            self._set_load_state(LoadState.IDLE)
            self._update_tray_state()

    def _unload_model_until_next_use(self) -> None:
        """Tray action: free the local model now, keep the model choice.

        The next recording or API request loads the same model again
        through the normal lazy-load path. Native teardown can take a
        moment, so it runs off the tray thread; the tray is refreshed
        when the unload actually completed (an in-flight inference makes
        ``unload_model`` return False and the next attempt can retry).
        """
        if self.state.state in (AppState.RECORDING, AppState.PROCESSING):
            self.logger.info(
                "Unload ignored: app is busy (%s)", self.state.state
            )
            self.tray.update_menu()
            return

        # A queued recording/streaming start would immediately load the
        # model again; unload means "stay idle until I explicitly use it".
        self._pending_enable_after_load = False
        if self._pending_streaming_start:
            self._cancel_pending_streaming_start()

        if self._model_is_loading:
            # A native from_pretrained/warm-up call cannot be killed from
            # Python. Tell the service to abandon it at the next safe
            # checkpoint and invalidate this worker's generation so it
            # releases the adapter instead of publishing it as ready.
            with self._load_state_lock:
                self._load_generation += 1
            try:
                self.transcription.request_load_cancel()
            except Exception:
                self.logger.debug(
                    "Could not request model-load cancellation", exc_info=True
                )
            self._pending_enable_after_load = False
            if self._pending_streaming_start:
                self._cancel_pending_streaming_start()
            self.logger.info(
                "Model load cancellation requested; the model will be "
                "released as soon as the current native load step returns"
            )
            self.tray.update_menu()
            return

        if not self.transcription.is_model_loaded:
            self.logger.info("Unload ignored: no model loaded")
            self.tray.update_menu()
            return

        def _work() -> None:
            try:
                if not self.transcription.unload_model():
                    self.logger.info(
                        "Unload deferred: model work is in progress"
                    )
                    return
                self._model_is_loaded = False
                self._set_load_state(LoadState.IDLE)
                self.logger.info(
                    "Model unloaded until next use (model=%s)",
                    self.config.model.active,
                )
                self._update_tray_state()
                self._update_floating_state()
            except Exception:
                self.logger.exception("Tray unload model failed")
            finally:
                try:
                    self.tray.update_menu()
                except Exception:
                    self.logger.debug(
                        "Tray refresh after unload failed", exc_info=True
                    )

        threading.Thread(
            target=_work, name="UnloadModelUntilNextUse", daemon=True
        ).start()

    def _is_api_hosting_enabled(self) -> bool:
        return self.host.is_running

    def _is_remote_host_output_allowed(self) -> bool:
        """Host-owned permission for remote typing (host-side paste)."""
        return bool(
            getattr(self.config.api_host, "allow_remote_host_output", False)
        )

    def _set_remote_host_output_allowed(self, value: bool) -> None:
        """Persist and apply the host's remote-typing permission.

        This is deliberately host-side only: a paired client can never
        enable it. Default is off; enabling lets any paired device make
        this desktop type into the focused window.
        """
        enabled = bool(value)
        if enabled and not self._is_remote_host_output_allowed():
            try:
                from tkinter import messagebox

                confirmed = bool(
                    messagebox.askyesno(
                        "Enable remote typing?",
                        (
                            "Any paired device will be able to make this "
                            "host paste text into whatever window is "
                            "focused -- including password fields, "
                            "terminals and admin prompts.\n\n"
                            "Enable only if you trust every paired device."
                        ),
                        icon="warning",
                    )
                )
            except Exception:
                # Never enable a dangerous permission without a visible
                # confirmation.
                confirmed = False
            if not confirmed:
                dialog = getattr(self, "_settings_dialog", None)
                if dialog is not None:
                    try:
                        dialog.refresh_values()
                    except Exception:
                        pass
                return
        self.config.api_host.allow_remote_host_output = enabled
        try:
            from src import api_server as api_module

            api_module.set_remote_host_output_allowed(enabled)
        except Exception:
            self.logger.debug(
                "Could not apply remote host output permission at runtime",
                exc_info=True,
            )
        try:
            update_user_pref(
                api_host_allow_remote_host_output=enabled
            )
        except Exception:
            self.logger.debug(
                "Could not persist remote host output permission",
                exc_info=True,
            )
        self.logger.warning(
            "Remote typing (host-side paste) %s by the host operator",
            "ENABLED" if enabled else "disabled",
        )
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def _get_api_endpoint(self) -> str:
        return self.host.endpoint

    def _can_toggle_streaming(self) -> bool:
        if self.state.state in (AppState.RECORDING, AppState.PROCESSING):
            return False
        if self._model_is_loading:
            return False
        return True

    def _is_streaming_mode_enabled(self) -> bool:
        """Single isolated point of access for the streaming-mode toggle.

        Reads ``self.tray._streaming_mode`` because the tray is the source of
        truth (it persists to LOCALAPPDATA and flips the boolean). Kept in one
        helper so the rest of the application only needs to know "is streaming
        mode on right now?".
        """
        try:
            return bool(self.tray._streaming_mode)
        except Exception:
            return False

    def _toggle_streaming_mode(self) -> None:
        enabled = self.tray._streaming_mode
        self.logger.info("Streaming mode toggled: %s", "on" if enabled else "off")

    def _get_api_host_bind_options(self) -> list[str]:
        """Return the list of bind addresses the user can pick from.

        Includes "0.0.0.0" (all interfaces), "127.0.0.1" (loopback), and
        every detected non-loopback IPv4 address. The list order matches
        what the user is most likely to want: all-interfaces first, then
        the most useful specific IP.
        """
        import socket

        options: list[str] = ["0.0.0.0", "127.0.0.1"]
        try:
            _, _, ipaddrlist = socket.gethostbyname_ex(socket.gethostname())
            for ip in ipaddrlist:
                if ip.startswith("127."):
                    continue
                if ip == "0.0.0.0":
                    continue
                if ip.startswith("169.254."):
                    continue
                if ip not in options:
                    options.append(ip)
        except Exception:
            self.logger.exception("Failed to enumerate LAN IPs for bind picker")
        # If a persisted choice exists that is not in the discovered list
        # (e.g., custom IP), still include it so the user can re-pick it.
        persisted = self._load_persisted("api_host_host", "").strip()
        if persisted and persisted not in options:
            options.append(persisted)
        return options

    def _get_api_host_bind(self) -> str:
        """Return the bind address the host is currently using."""
        if self.host.is_running:
            return self.host.host
        # When not running, show the persisted choice or config default so
        # the check mark lines up with what will be used on next start.
        persisted = self._load_persisted("api_host_host", "").strip()
        if persisted:
            return persisted
        return self.config.api_host.host

    def _select_api_host_bind(self, bind: str) -> None:
        """Set a new bind address. Restarts the host if currently running."""
        self._persist("api_host_host", bind)
        self.config.api_host.host = bind
        # Persist into user_prefs so the choice survives a restart even
        # if the legacy .selected_api_host_host file is deleted.
        try:
            update_user_pref(api_host_host=bind)
        except Exception:
            self.logger.debug("Could not persist api_host_host to user_prefs")
        self.logger.info("Host API bind address set to %s", bind)
        if self.host.is_running:
            self._stop_api_hosting()
            self._start_api_hosting()
            self.logger.info("Host API restarted with bind %s", bind)
        else:
            self._update_tray_state()

    # ----------------- Settings / autoupdate helpers -----------------

    def _is_autoupdate_enabled(self) -> bool:
        try:
            prefs = load_user_prefs()
        except Exception:
            return False
        return bool(prefs.autoupdate_enabled)

    def _toggle_autoupdate(self) -> None:
        try:
            prefs = load_user_prefs()
        except Exception:
            self.logger.exception("Failed to load user prefs for autoupdate toggle")
            return
        prefs.autoupdate_enabled = not prefs.autoupdate_enabled
        prefs.autoupdate_asked = True
        try:
            save_user_prefs(prefs)
        except Exception:
            self.logger.exception("Failed to persist autoupdate setting")
            return
        self.logger.info(
            "Auto-update toggled to %s (asked=True)",
            "on" if prefs.autoupdate_enabled else "off",
        )

    def _get_autoupdate_last_check(self) -> Optional[str]:
        try:
            prefs = load_user_prefs()
        except Exception:
            return None
        return prefs.autoupdate_last_check_at

    def _get_autoupdate_last_update(self) -> Optional[str]:
        try:
            prefs = load_user_prefs()
        except Exception:
            return None
        return prefs.autoupdate_last_update_at

    def _format_last_checked_label(self) -> str:
        """Human label for the Settings "Last checked" row (local time or never)."""
        try:
            iso = self._get_autoupdate_last_check()
        except Exception:
            iso = None
        if not iso:
            return "never"
        try:
            dt = datetime.datetime.fromisoformat(
                str(iso).replace("Z", "+00:00")
            ).astimezone()
            return dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            return str(iso)

    def _record_update_applied(self) -> None:
        """Record when the currently running build first started.

        ``autoupdate_last_update_at`` marks a pull, not when the new code
        actually took effect. Each launch compares the running build
        identity with the last recorded one; a change (autoupdate restart,
        git pull, installer update) stamps ``last_applied_at`` with now.
        """
        try:
            from src.autoupdate import current_build_identity

            identity, _label = current_build_identity()
            prefs = load_user_prefs()
            if (
                prefs.autoupdate_last_applied_at
                and prefs.autoupdate_last_applied_build == identity
            ):
                return
            now_iso = datetime.datetime.now(datetime.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            update_user_pref(
                autoupdate_last_applied_at=now_iso,
                autoupdate_last_applied_build=identity,
            )
            self.logger.info(
                "Update applied: running %s since %s", identity, now_iso
            )
        except Exception:
            self.logger.debug(
                "Could not record applied update timestamp", exc_info=True
            )

    def _get_autoupdate_last_applied_label(self) -> Optional[str]:
        """Human label for the tray/Settings: local time plus build label."""
        try:
            prefs = load_user_prefs()
        except Exception:
            return None
        at = prefs.autoupdate_last_applied_at
        if not at:
            return None
        try:
            dt = datetime.datetime.fromisoformat(
                str(at).replace("Z", "+00:00")
            ).astimezone()
            when = dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            when = str(at)
        build = str(prefs.autoupdate_last_applied_build or "")
        label = ""
        if build.startswith("git:"):
            label = build.split(":", 1)[1][:8]
        elif build.startswith("install:"):
            parts = build.split(":")
            label = f"v{parts[1]}" if len(parts) > 1 else "installed"
        return f"{when} ({label})" if label else when

    def _get_restart_update_label(self) -> Optional[str]:
        """Short SHA shown in the tray while a pulled update awaits restart."""
        return self._update_restart_sha or None

    def _mark_update_applied(self) -> None:
        """Record that new code was pulled and surface the restart entry."""
        try:
            from src.autoupdate import current_head_short

            self._update_restart_sha = current_head_short() or "new"
        except Exception:
            self._update_restart_sha = "new"
        self.logger.info(
            "Update pulled (%s); restart required to apply it "
            "(tray -> Restart to apply update)",
            self._update_restart_sha,
        )
        try:
            self.tray.update_menu()
        except Exception:
            self.logger.debug("Could not refresh tray after update", exc_info=True)

    def _run_autoupdate_cycle(self, *, force_check: bool = False) -> bool:
        """Run one update check and record the outcome.

        The silent worker calls this with ``force_check=False`` (only
        runs when Auto-update is enabled); the tray's manual action
        calls it with ``force_check=True``. Returns True when new code
        was pulled (the caller/user then needs a restart).
        """
        from src.autoupdate import UpdateResult, check_and_update

        enabled = self._is_autoupdate_enabled()
        if not force_check and not enabled:
            result = UpdateResult(
                status="disabled", detail="Automatic updates are disabled."
            )
            self._last_update_result = result
            return False

        raw_result = check_and_update(enabled=enabled, force_check=force_check)
        if isinstance(raw_result, UpdateResult):
            result = raw_result
        elif isinstance(getattr(raw_result, "status", None), str):
            result = raw_result
        else:
            # Legacy bool mock compatibility: True -> updated, False -> up_to_date.
            result = UpdateResult(
                status="updated" if raw_result else "up_to_date"
            )
        self._last_update_result = result

        moved = bool(result.status == "updated")

        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        if moved:
            update_user_pref(
                autoupdate_last_check_at=now_iso,
                autoupdate_last_update_at=now_iso,
            )
            self._mark_update_applied()
        else:
            update_user_pref(autoupdate_last_check_at=now_iso)
        return moved

    def _check_for_updates_now(self) -> None:
        """Run a forced update check. Surfaces result via dialog."""
        self.logger.info("Manual update check requested from Settings")
        try:
            moved = self._run_autoupdate_cycle(force_check=True)
            result = getattr(self, "_last_update_result", None)
            status = getattr(result, "status", None)
            if not isinstance(status, str):
                status = "updated" if moved else "up_to_date"
            detail = getattr(result, "detail", "") or ""

            if status == "updated":
                self._show_pairing_error_dialog(
                    title="Check for updates",
                    heading="Update downloaded",
                    body=(
                        "New code was pulled.\n\n"
                        "Use Restart to apply update in the tray menu\n"
                        "to start running it now."
                    ),
                )
            elif status == "up_to_date":
                self._show_pairing_error_dialog(
                    title="Check for updates",
                    heading="Up to date",
                    body="No new commits on the remote branch.",
                )
            elif status == "disabled":
                self._show_pairing_error_dialog(
                    title="Check for updates",
                    heading="Updates disabled",
                    body="Automatic updates are disabled.",
                )
            elif status == "not_git":
                self._show_pairing_error_dialog(
                    title="Check for updates",
                    heading="Installed build",
                    body=(
                        "This VoxNote installation is not a git checkout.\n\n"
                        "Installed builds are updated by installing a new "
                        "release from GitHub Releases. Automatic updates "
                        "require a git checkout."
                    ),
                )
            else:
                self._show_pairing_error_dialog(
                    title="Check for updates",
                    heading="Update check failed",
                    body=f"Update check failed: {detail or status}",
                )
        except Exception:
            self.logger.exception("Manual update check failed")
            self._show_pairing_error_dialog(
                title="Check for updates",
                heading="Update check failed",
                body="See the logs for details.",
            )

    def _autoupdate_worker_loop(self) -> None:
        """Silently pull updates in the background (daemon thread).

        Runs only while Auto-update is enabled, checks every 30 minutes,
        and never restarts the app on its own: a successful pull sets
        the tray's "Restart to apply update" entry so the user applies
        it at a safe moment. Git operations are serialized inside
        ``src.autoupdate`` against the manual check.
        """
        if not (PROJECT_ROOT / ".git").exists():
            self.logger.info(
                "Installed build (no .git): automatic updates are managed by "
                "the installer; skipping background updater."
            )
            return
        # Give the launcher's own startup check time to finish first.
        if self._shutdown_event.wait(timeout=_AUTOUPDATE_STARTUP_DELAY_SECONDS):
            return
        while not self._shutdown_event.is_set():
            try:
                self._run_autoupdate_cycle()
            except Exception:
                self.logger.exception("Silent autoupdate check failed")
            if self._shutdown_event.wait(timeout=_AUTOUPDATE_INTERVAL_SECONDS):
                return

    def _restart_to_apply_update(self) -> bool:
        """Tray action: relaunch the app so pulled code takes effect.

        The fresh process is spawned detached first; it waits for this
        process to release the run lock/single-instance mutex (handoff)
        using the interpreter already running the app. We then shut down
        and the tray force-exits us shortly after so the successor can
        acquire everything promptly. Returns True only when a restart was
        actually initiated (False when deferred or spawn failed) so the
        tray knows to start its force-exit watchdog.
        """
        if self._restart_in_progress:
            return False
        from src.state import AppState as _AppState

        current_state = getattr(getattr(self, "state", None), "state", None)
        if current_state in (_AppState.RECORDING, _AppState.PROCESSING):
            self.logger.info(
                "Restart deferred: a dictation is still recording/processing"
            )
            self._notify_restart_deferred()
            return False
        finalizer = getattr(self, "_streaming_finalize_thread", None)
        if finalizer is not None and finalizer.is_alive():
            self.logger.info(
                "Restart deferred: streaming finalization still in progress"
            )
            self._notify_restart_deferred()
            return False
        try:
            request = self._request_progress_snapshot()
            if request is not None and request.active_count:
                self.logger.info(
                    "Restart deferred: %d transcription request(s) in flight",
                    request.active_count,
                )
                self._notify_restart_deferred()
                return False
        except Exception:
            pass

        self._restart_in_progress = True

        import subprocess

        # Reuse the interpreter that is actually running this app. Switching
        # to a different pythonw.exe (venv vs system) can land in a broken
        # environment and die silently before the tray appears.
        exe = str(sys.executable or "")
        if os.name == "nt" and exe:
            exe_path = Path(exe)
            if exe_path.name.lower() == "python.exe":
                pythonw = exe_path.with_name("pythonw.exe")
                if pythonw.exists():
                    exe = str(pythonw)
        if not exe:
            venv_pythonw = PROJECT_ROOT / "venv" / "Scripts" / "pythonw.exe"
            exe = str(venv_pythonw) if venv_pythonw.exists() else "pythonw"
        script = PROJECT_ROOT / "launch.pyw"
        forwarded = [
            a for a in sys.argv[1:] if a not in {"--in-process", "--background"}
        ]
        if script.exists():
            cmd = [exe, str(script), *forwarded]
        else:
            cmd = [exe, *sys.argv]

        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                subprocess, "DETACHED_PROCESS", 0
            )
        env = os.environ.copy()
        env["SRS_RESTART_HANDOFF"] = "1"
        env["SRS_RESTART_PARENT_PID"] = str(os.getpid())
        self.logger.info("Restarting to apply update: %s", " ".join(cmd))
        # Keep the successor's output for diagnostics instead of DEVNULL.
        stdout_handle = None
        try:
            logs_dir = PROJECT_ROOT / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            stdout_handle = open(
                logs_dir / "restart_child.log", "ab"
            )
        except Exception:
            stdout_handle = None
        try:
            subprocess.Popen(
                cmd,
                cwd=str(PROJECT_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=stdout_handle if stdout_handle is not None else subprocess.DEVNULL,
                stderr=subprocess.STDOUT if stdout_handle is not None else subprocess.DEVNULL,
                creationflags=creationflags,
                close_fds=True,
                env=env,
            )
        except Exception:
            self.logger.exception(
                "Could not spawn the restarted app; the update will apply "
                "on the next manual start"
            )
            self._restart_in_progress = False
            return False
        finally:
            if stdout_handle is not None:
                try:
                    stdout_handle.close()
                except Exception:
                    pass
        self.shutdown()
        return True

    def _notify_restart_deferred(self) -> None:
        controller = getattr(self, "_floating_controller", None)
        if controller is not None:
            try:
                controller.show_notice(
                    "Finish the current dictation before restarting.",
                    error=True,
                )
            except Exception:
                pass

    def _is_level_meter_enabled(self) -> bool:
        try:
            prefs = load_user_prefs()
        except Exception:
            return True
        return bool(prefs.show_level_meter)

    def _toggle_level_meter(self) -> None:
        try:
            prefs = load_user_prefs()
        except Exception:
            self.logger.exception("Failed to load user prefs for level meter toggle")
            return
        prefs.show_level_meter = not prefs.show_level_meter
        try:
            save_user_prefs(prefs)
        except Exception:
            self.logger.exception("Failed to persist level meter setting")
            return
        self.logger.info(
            "Level meter toggled to %s", "on" if prefs.show_level_meter else "off"
        )

    def _is_load_model_on_startup_enabled(self) -> bool:
        return bool(getattr(self, "_load_model_on_startup", True))

    def _toggle_load_model_on_startup(self) -> None:
        self._load_model_on_startup = not self._load_model_on_startup
        try:
            update_user_pref(
                load_model_on_startup=self._load_model_on_startup
            )
        except Exception:
            self.logger.exception(
                "Failed to persist load_model_on_startup setting"
            )
        self.logger.info(
            "Load model on startup: %s",
            "on" if self._load_model_on_startup else "off",
        )
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def _reset_user_preferences(self) -> None:
        """Reset all user preferences. Asks for confirmation via dialog."""
        self._run_dialog_on_main(self._show_reset_preferences_dialog_impl)

    def _apply_prefs_after_reset(self) -> None:
        """Re-apply reset audio/language preferences to live state."""
        try:
            self._apply_audio_prefs_to_capture()
        except Exception:
            self.logger.exception(
                "Failed to apply reset audio preferences to capture"
            )
        try:
            self._apply_dictation_language_change()
        except Exception:
            self.logger.exception(
                "Failed to apply reset dictation language preference"
            )

    def _show_reset_preferences_dialog_impl(self) -> None:
        import tkinter as tk
        from tkinter import ttk

        root = tk.Tk()
        root.title("Reset preferences")
        root.attributes("-topmost", True)
        try:
            root.lift()
            root.focus_force()
        except Exception:
            pass

        frame = ttk.Frame(root, padding=20)
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame,
            text="Reset all preferences?",
            font=("", 11, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            frame,
            text=(
                "This deletes the local user_prefs.json:\n"
                "  - Auto-update opt-in\n"
                "  - Preferred microphone\n"
                "  - Audio input source and system audio device\n"
                "  - Dictation language\n"
                "  - Level meter preference\n"
                "  - Tray icon theme\n\n"
                "On the next launch you'll be re-prompted for auto-update."
            ),
            justify="left",
        ).pack(anchor="w", pady=(8, 16))

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x")

        cancelled = {"value": True}

        def _confirm() -> None:
            cancelled["value"] = False
            try:
                root.destroy()
            except Exception:
                pass

        def _cancel() -> None:
            try:
                root.destroy()
            except Exception:
                pass

        ttk.Button(buttons, text="Cancel", command=_cancel).pack(
            side="right", padx=(8, 0)
        )
        ttk.Button(buttons, text="Reset", command=_confirm).pack(side="right")

        root.bind("<Escape>", lambda _e: _cancel())
        root.after(1500, root.destroy)  # safety timeout
        try:
            root.mainloop()
        except Exception:
            pass

        if not cancelled["value"]:
            try:
                reset_user_prefs()
                self.logger.info("User preferences reset (user_prefs.json deleted)")
            except Exception:
                self.logger.exception("Failed to reset user prefs")
            self._apply_prefs_after_reset()
        # Always refresh tray in case labels depended on prefs state.
        self.tray.update_menu()

    def _show_paired_devices_dialog(self, icon=None, item=None) -> None:
        """Approve/deny remote typing per paired device (host side)."""
        self._run_dialog_on_main(self._show_paired_devices_dialog_impl)

    def _show_paired_devices_dialog_impl(self) -> None:
        import time as _time
        import tkinter as tk
        from tkinter import messagebox, ttk

        from src import api_server as api_module

        try:
            manager = api_module.get_pairing()
            manager.reload_devices()
            manager.list_devices()
        except Exception:
            self.logger.exception("Could not list paired devices")
            self._show_pairing_error_dialog(
                title="Paired Devices",
                heading="Could not load devices",
                body="The paired-device store could not be read. See the logs.",
            )
            return

        def _fmt(ts) -> str:
            if not ts:
                return "never"
            try:
                return _time.strftime("%Y-%m-%d %H:%M", _time.localtime(float(ts)))
            except Exception:
                return "?"

        def _sorted_devices() -> list[dict]:
            manager.reload_devices()
            current = [
                d
                for d in manager.list_devices()
                if not bool(d.get("revoked"))
            ]
            # Newest first so a freshly paired phone sits at the top
            # instead of being clipped below the fold in a long list.
            return sorted(
                current,
                key=lambda d: float(d.get("paired_at") or 0.0),
                reverse=True,
            )

        def _device_name(device: dict) -> str:
            return str(device.get("name") or "LAN device")

        def _short_id(device: dict) -> str:
            return str(device.get("device_id") or "")[:8]

        def _allowed(device: dict) -> bool:
            return bool(device.get("allow_remote_host_output"))

        def _meta_text(device: dict) -> str:
            return (
                f"Paired: {_fmt(device.get('paired_at'))}    "
                f"Last used: {_fmt(device.get('last_used'))}"
            )

        def _summary_text(items: list[dict]) -> str:
            total = len(items)
            allowed = sum(1 for d in items if _allowed(d))
            return (
                f"{total} device(s): {allowed} allowed \u00b7 "
                f"{total - allowed} blocked"
            )

        root = tk.Tk()
        root.title("Paired Devices - Remote Typing")
        root.geometry("600x600")
        root.attributes("-topmost", True)
        frame = ttk.Frame(root, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            frame,
            text=(
                "Allowed devices may request remote typing on this host; "
                "blocked devices are paired but denied remote typing. New "
                "devices start blocked. Only allow devices you trust: text "
                "can land in password fields, terminals or admin prompts on "
                "this desktop. Removing a device revokes its pairing token."
            ),
            wraplength=550,
            justify="left",
        ).pack(anchor=tk.W, pady=(0, 8))

        summary_var = tk.StringVar(master=root, value=_summary_text([]))
        ttk.Label(
            frame,
            textvariable=summary_var,
            font=("", 10, "bold"),
        ).pack(anchor=tk.W, pady=(0, 8))

        status_var = tk.StringVar(master=root, value="")

        # The store can hold many devices; keep the list scrollable and
        # always reachable without restarting the host.
        list_outer = ttk.Frame(frame)
        list_outer.pack(fill=tk.BOTH, expand=True)
        canvas = tk.Canvas(
            list_outer, borderwidth=0, highlightthickness=0, height=330
        )
        scrollbar = ttk.Scrollbar(
            list_outer, orient="vertical", command=canvas.yview
        )
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        list_frame = ttk.Frame(canvas)
        list_window = canvas.create_window(
            (0, 0), window=list_frame, anchor="nw"
        )

        def _on_list_configure(_event=None) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))

        def _on_canvas_configure(event) -> None:
            canvas.itemconfigure(list_window, width=event.width)

        list_frame.bind("<Configure>", _on_list_configure)
        canvas.bind("<Configure>", _on_canvas_configure)

        closed = {"value": False}
        poll_paused = {"value": False}
        last_structure: list[object] = [None]
        vars_by_id: dict[str, tk.BooleanVar] = {}
        meta_vars_by_id: dict[str, tk.StringVar] = {}
        badges_by_id: dict[str, object] = {}
        poll_id: list[object] = [None]

        def _structure(items: list[dict]) -> tuple:
            # Only identity fields trigger a rebuild; allow/last_used
            # update in place so polling keeps the scroll position.
            return tuple(
                (d.get("device_id"), d.get("name"), d.get("paired_at"))
                for d in items
            )

        def _sync_device_fields(device: dict) -> None:
            device_id = str(device.get("device_id"))
            allowed = _allowed(device)
            var = vars_by_id.get(device_id)
            if var is not None:
                try:
                    var.set(allowed)
                except Exception:
                    pass
            meta_var = meta_vars_by_id.get(device_id)
            if meta_var is not None:
                try:
                    meta_var.set(_meta_text(device))
                except Exception:
                    pass
            badge = badges_by_id.get(device_id)
            if badge is not None:
                try:
                    badge.configure(
                        text="Allowed" if allowed else "Blocked",
                        foreground="#2E7D32" if allowed else "#C62828",
                    )
                except Exception:
                    pass

        def _populate(force: bool = False) -> None:
            try:
                current = _sorted_devices()
            except Exception:
                self.logger.exception("Could not refresh paired devices")
                status_var.set("Could not refresh the device list.")
                return
            summary_var.set(_summary_text(current))
            structure = _structure(current)
            if not force and structure == last_structure[0]:
                # Same devices: sync checkbox, last-used and status badge
                # in place so external changes show up without rebuilding
                # (and without resetting the scroll position).
                for device in current:
                    _sync_device_fields(device)
                return
            last_structure[0] = structure
            vars_by_id.clear()
            meta_vars_by_id.clear()
            badges_by_id.clear()
            for child in list_frame.winfo_children():
                child.destroy()
            if not current:
                ttk.Label(
                    list_frame,
                    text="No paired devices yet.",
                    foreground="#555555",
                ).pack(anchor=tk.W, padx=4, pady=8)
            else:
                for device in current:
                    device_id = str(device.get("device_id"))
                    name = _device_name(device)
                    allowed = _allowed(device)
                    box = ttk.Frame(
                        list_frame,
                        padding=8,
                        relief="solid",
                        borderwidth=1,
                    )
                    box.pack(fill=tk.X, padx=(0, 8), pady=(0, 6))
                    header = ttk.Frame(box)
                    header.pack(fill=tk.X)
                    ttk.Label(
                        header,
                        text=name,
                        font=("", 10, "bold"),
                    ).pack(side=tk.LEFT, anchor=tk.W)
                    badge = ttk.Label(
                        header,
                        text="Allowed" if allowed else "Blocked",
                        foreground="#2E7D32" if allowed else "#C62828",
                    )
                    badge.pack(side=tk.RIGHT, anchor=tk.E)
                    badges_by_id[device_id] = badge
                    ttk.Label(
                        box,
                        text=f"ID: {_short_id(device)}",
                        foreground="#555555",
                    ).pack(anchor=tk.W, pady=(2, 0))
                    meta_var = tk.StringVar(
                        master=root, value=_meta_text(device)
                    )
                    meta_vars_by_id[device_id] = meta_var
                    ttk.Label(
                        box,
                        textvariable=meta_var,
                        foreground="#555555",
                    ).pack(anchor=tk.W)
                    var = tk.BooleanVar(master=root, value=allowed)
                    vars_by_id[device_id] = var

                    def _toggle(var=var, device_id=device_id) -> None:
                        try:
                            ok = api_module.set_paired_device_remote_output(
                                device_id, bool(var.get())
                            )
                        except Exception:
                            self.logger.exception(
                                "Could not update device remote-output permission"
                            )
                            status_var.set("Could not save the device permission.")
                            return
                        if ok:
                            status_var.set("Saved.")
                            _populate(force=False)
                        else:
                            status_var.set(
                                "Device no longer exists; refresh this dialog."
                            )
                            _populate(force=True)

                    ttk.Checkbutton(
                        box,
                        text="Allow remote typing on this host",
                        variable=var,
                        command=_toggle,
                    ).pack(anchor=tk.W, pady=(4, 0))

                    def _remove(device_id=device_id, name=name) -> None:
                        # Pause polling while the modal confirm runs so a
                        # poll tick cannot rebuild cards underneath it.
                        poll_paused["value"] = True
                        try:
                            confirmed = bool(
                                messagebox.askyesno(
                                    parent=root,
                                    title="Remove paired device",
                                    message=(
                                        f"Remove '{name}' from this host?\n\n"
                                        "Its pairing token is revoked immediately "
                                        "and the device must pair again."
                                    ),
                                )
                            )
                        except Exception:
                            self.logger.exception(
                                "Could not show remove-device confirmation"
                            )
                            confirmed = False
                        if not confirmed:
                            poll_paused["value"] = False
                            return
                        try:
                            ok = bool(
                                api_module.revoke_paired_device_by_id(device_id)
                            )
                            if ok:
                                status_var.set(f"Removed {name}.")
                            else:
                                status_var.set(
                                    "Device no longer exists; refreshed this list."
                                )
                        except Exception:
                            self.logger.exception("Could not remove paired device")
                            status_var.set("Could not remove the device.")
                        finally:
                            poll_paused["value"] = False
                        _populate(force=True)

                    ttk.Button(
                        box,
                        text="Remove device...",
                        command=_remove,
                    ).pack(anchor=tk.E, pady=(4, 0))
            canvas.configure(scrollregion=canvas.bbox("all"))
            canvas.yview_moveto(0.0)

        def _poll() -> None:
            if closed["value"]:
                return
            if not poll_paused["value"]:
                _populate(force=False)
            try:
                poll_id[0] = root.after(2000, _poll)
            except Exception:
                poll_id[0] = None

        def _close() -> None:
            closed["value"] = True
            if poll_id[0] is not None:
                try:
                    root.after_cancel(poll_id[0])
                except Exception:
                    pass
                poll_id[0] = None
            try:
                root.destroy()
            except Exception:
                pass

        def _on_mousewheel(event) -> None:
            try:
                canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
            except Exception:
                pass

        ttk.Label(
            frame, textvariable=status_var, foreground="#2E7D32"
        ).pack(anchor=tk.W, pady=(6, 0))

        buttons = ttk.Frame(frame)
        buttons.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(
            buttons,
            text="Refresh",
            command=lambda: _populate(force=True),
        ).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Close", command=_close).pack(side=tk.RIGHT)

        root.protocol("WM_DELETE_WINDOW", _close)
        root.bind("<Escape>", lambda _e: _close())
        root.bind("<MouseWheel>", _on_mousewheel)

        # Initial fill, then poll so a phone paired while this window is
        # open appears without restarting the host.
        _populate(force=True)
        try:
            poll_id[0] = root.after(2000, _poll)
        except Exception:
            poll_id[0] = None
        root.mainloop()

    def _show_settings_dialog(self) -> None:
        """Open the settings dialog on the main thread.

        Uses :class:`src.settings_dialog.SettingsDialog` -- a scrollable
        window of controls backed by ``user_prefs.json``. Settings can
        also still be edited by hand in ``user_prefs.json`` or
        ``config.yaml``; the dialog is a convenience, not the only path.
        """
        self._run_dialog_on_main(self._show_settings_dialog_impl)

    def _show_settings_dialog_impl(self) -> None:
        from src.settings_dialog import SettingsDialog, build_default_sections

        existing = getattr(self, "_settings_dialog", None)
        if existing is not None and existing.is_open:
            existing.focus()
            return

        try:
            sections = build_default_sections()
        except Exception:
            self.logger.exception("Failed to build settings dialog sections")
            return
        try:
            from src.settings_dialog import build_api_endpoint_section

            sections.insert(
                1,
                build_api_endpoint_section(
                    self._get_api_endpoint_settings_values,
                    self._set_api_endpoint_settings,
                ),
            )
        except Exception:
            self.logger.exception(
                "Failed to add the Remote Host settings section"
            )
        try:
            from src.settings_dialog import build_host_output_section

            sections.insert(
                2,
                build_host_output_section(
                    self._is_remote_host_output_allowed,
                    self._set_remote_host_output_allowed,
                    self._show_paired_devices_dialog,
                ),
            )
        except Exception:
            self.logger.exception(
                "Failed to add the Host API settings section"
            )
        try:
            from src.settings_dialog import build_dictation_language_section

            sections.insert(
                3,
                build_dictation_language_section(
                    self._get_dictation_language,
                    self._set_dictation_language,
                    note=(
                        "Parakeet auto-detects en/de/ru/uk; Canary supports "
                        "all four; Cohere supports English/German; API "
                        "Endpoint host owns the language."
                    ),
                ),
            )
        except Exception:
            self.logger.exception(
                "Failed to add the Dictation Language settings section"
            )
        try:
            from src.settings_dialog import build_audio_input_section

            sections.insert(
                4,
                build_audio_input_section(
                    self._get_audio_input_source,
                    self._set_audio_input_source,
                    self._get_audio_mic_device,
                    self._set_audio_mic_device,
                    self._get_mic_options(),
                    self._get_audio_system_device,
                    self._set_audio_system_device,
                    self._get_system_audio_options(),
                    note=(
                        (
                            "System audio requires a virtual loopback input "
                            "(e.g. BlackHole or Loopback) on macOS. "
                            "VAD/silence auto-stop behavior is unchanged; "
                            "manual stop may be needed for system-inclusive "
                            "sources."
                        )
                        if sys.platform == "darwin"
                        else (
                            "System audio requires Windows Stereo Mix or a "
                            "virtual loopback input (e.g. Realtek Stereomix, "
                            "VB-Cable). VAD/silence auto-stop behavior is "
                            "unchanged; manual stop may be needed for "
                            "system-inclusive sources."
                        )
                    ),
                ),
            )
        except Exception:
            self.logger.exception(
                "Failed to add the Audio Input settings section"
            )
        try:
            from src.settings_dialog import build_recording_archive_section

            def _archive_get_enabled() -> bool:
                try:
                    return bool(load_user_prefs().archive_enabled)
                except Exception:
                    self.logger.debug(
                        "Could not read archive enabled preference",
                        exc_info=True,
                    )
                    return False

            def _archive_prune_async() -> None:
                def _prune() -> None:
                    try:
                        recording_archive.prune_archive()
                    except Exception:
                        self.logger.warning(
                            "Recording archive cleanup failed", exc_info=True
                        )

                try:
                    threading.Thread(
                        target=_prune,
                        name="RecordingArchivePrune",
                        daemon=True,
                    ).start()
                except Exception:
                    self.logger.debug(
                        "Could not start archive cleanup thread", exc_info=True
                    )

            def _archive_on_enabled_change(value) -> None:
                enabled = bool(value)
                try:
                    update_user_pref(archive_enabled=enabled)
                except Exception:
                    self.logger.exception(
                        "Failed to save recording archive preference"
                    )
                    return
                # Disabling archiving must never delete existing files.
                if enabled:
                    _archive_prune_async()

            def _archive_get_retention_days() -> int:
                try:
                    return int(load_user_prefs().archive_retention_days)
                except Exception:
                    return 90

            def _archive_on_retention_change(value) -> None:
                try:
                    update_user_pref(archive_retention_days=value)
                except Exception:
                    self.logger.exception(
                        "Failed to save recording archive retention"
                    )
                    return
                try:
                    if recording_archive.archive_enabled():
                        _archive_prune_async()
                except Exception:
                    self.logger.debug(
                        "Could not check archive enabled preference",
                        exc_info=True,
                    )

            def _archive_get_max_total_mb() -> int:
                try:
                    return int(load_user_prefs().archive_max_total_mb)
                except Exception:
                    return 5120

            def _archive_on_max_total_mb_change(value) -> None:
                try:
                    update_user_pref(archive_max_total_mb=value)
                except Exception:
                    self.logger.exception(
                        "Failed to save recording archive size cap"
                    )
                    return
                try:
                    if recording_archive.archive_enabled():
                        _archive_prune_async()
                except Exception:
                    self.logger.debug(
                        "Could not check archive enabled preference",
                        exc_info=True,
                    )

            def _archive_get_path() -> str:
                try:
                    return str(recording_archive.get_archive_dir())
                except Exception:
                    return ""

            def _archive_get_usage() -> str:
                try:
                    count, total_bytes = recording_archive.archive_usage()
                    return (
                        f"{int(count)} recording(s), "
                        f"{int(total_bytes) / 1048576:.1f} MB"
                    )
                except Exception:
                    return "Could not read archive usage"

            def _archive_on_open_folder() -> None:
                try:
                    path = Path(recording_archive.get_archive_dir())
                    path.mkdir(parents=True, exist_ok=True)
                    from src.platform_support import open_path

                    open_path(path)
                except Exception:
                    self.logger.exception(
                        "Could not open the recordings folder"
                    )

            def _archive_on_cleanup_now() -> None:
                try:
                    stats = recording_archive.prune_archive()
                    if not isinstance(stats, dict):
                        stats = {}
                    self.logger.info(
                        "Recording archive cleanup: removed %s old, "
                        "%s over size cap, %s orphan sidecar(s); "
                        "%s recording(s) kept",
                        stats.get("deleted_age", 0),
                        stats.get("deleted_size", 0),
                        stats.get("deleted_orphans", 0),
                        stats.get("kept_count", 0),
                    )
                except Exception:
                    self.logger.exception("Recording archive cleanup failed")

            sections.insert(
                5,
                build_recording_archive_section(
                    _archive_get_enabled,
                    _archive_on_enabled_change,
                    _archive_get_retention_days,
                    _archive_on_retention_change,
                    _archive_get_max_total_mb,
                    _archive_on_max_total_mb_change,
                    _archive_get_path,
                    _archive_on_open_folder,
                    _archive_on_cleanup_now,
                    get_usage=_archive_get_usage,
                    note=(
                        "Local only. Off by default. Cleanup runs after new "
                        "recordings and at startup: recordings older than the "
                        "selected age are deleted, then oldest recordings are "
                        "removed until the total size is under the cap "
                        "(newest recording is kept even if it alone exceeds "
                        "the cap)."
                    ),
                ),
            )
        except Exception:
            self.logger.exception(
                "Failed to add the Recording Archive settings section"
            )
        try:
            from src import __version__ as app_version
            from src.settings_dialog import SettingsSection

            def _about_version() -> str:
                return str(app_version)

            def _about_last_applied() -> str:
                return self._get_autoupdate_last_applied_label() or "never"

            sections.append(
                SettingsSection(
                    title="About VoxNote",
                    description=(
                        "Installed version and when the running build was "
                        "first started after the last update."
                    ),
                    controls=[
                        {
                            "kind": "label",
                            "label": "Version:",
                            "get_value": _about_version,
                        },
                        {
                            "kind": "label",
                            "label": "Last update applied:",
                            "get_value": _about_last_applied,
                        },
                    ],
                )
            )
        except Exception:
            self.logger.exception(
                "Failed to add the About VoxNote settings section"
            )

        # Updates section (from build_default_sections): the tray Settings
        # submenu was removed, so Check for updates now and Last checked
        # live here in the single Settings window.
        try:
            for _section in sections:
                if getattr(_section, "title", "") != "Updates":
                    continue
                _section.controls.append(
                    {
                        "kind": "button",
                        "label": "Check for updates now",
                        "on_change": getattr(
                            self, "_check_for_updates_now", None
                        ),
                    }
                )
                _section.controls.append(
                    {
                        "kind": "label",
                        "label": "Last checked:",
                        "get_value": lambda: (
                            self._format_last_checked_label()
                            if hasattr(self, "_format_last_checked_label")
                            else "never"
                        ),
                    }
                )
                break
        except Exception:
            self.logger.exception(
                "Failed to add update controls to the Settings dialog"
            )

        # on_apply: refresh the tray menu so labels (e.g. autoupdate
        # on/off check mark) update without needing a restart.
        def _on_apply(_changes: dict) -> None:
            try:
                wanted = load_user_prefs().show_floating_window
                visible = getattr(self, "_floating_visible", False)
                if wanted and not visible:
                    self._open_floating_window()
                elif wanted and self._floating_is_minimized():
                    # Checking the box means "show it", not "leave it in
                    # the taskbar".
                    controller = getattr(self, "_floating_controller", None)
                    if controller is not None:
                        controller.restore()
                elif not wanted and visible:
                    self._hide_floating_window()
                self.tray.update_menu()
            except Exception:
                self.logger.debug("Tray menu refresh after settings change failed")

        try:
            dialog = SettingsDialog(sections=sections, on_apply=_on_apply)
            self._settings_dialog = dialog
            dialog.show(block=False)
        except Exception:
            self.logger.exception("Settings dialog crashed")

    def _pump_settings_dialog(self) -> None:
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is not None:
            try:
                dialog.pump_once()
            except Exception:
                self.logger.exception("Settings window update failed")
                self._close_settings_dialog()
                self._collect_tk_garbage()
                return
            if not dialog.is_open:
                self._settings_dialog = None
                dialog = None
                self._collect_tk_garbage()

    def _close_settings_dialog(self) -> None:
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is not None:
            self._settings_dialog = None
            try:
                dialog.close()
            except Exception:
                self.logger.exception("Failed to close settings window")

    # ----------------- Floating window -----------------

    def _is_floating_visible(self) -> bool:
        """Return True if the floating control window is really shown.

        The visibility flag alone can lag behind a failed teardown; the
        tray checkmark must reflect an actual window, otherwise it
        claims the island is enabled when there is nothing on screen.
        """
        return bool(self._floating_visible) and self._floating_window_alive()

    def _refresh_settings_values(self) -> None:
        """Re-read the open Settings dialog after an external change.

        The dialog owns its own Tk interpreter, so this must run on the
        main thread -- the tray toggle calls the hide path from pystray's
        thread.
        """
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is None:
            return
        try:
            if dialog.is_open:
                dialog.refresh_values()
        except Exception:
            self.logger.debug("Could not refresh the settings dialog", exc_info=True)

    def _refresh_settings_values_async(self) -> None:
        """Thread-safe wrapper: refresh the dialog on the main thread."""
        if threading.current_thread() is threading.main_thread():
            self._refresh_settings_values()
            return
        try:
            self._dialog_queue.put_nowait(self._refresh_settings_values)
        except Exception:
            self.logger.debug("Could not queue a settings refresh", exc_info=True)

    def _show_floating_window(self) -> None:
        """Toggle the floating always-on-top control window on or off.

        Persists the new visibility state in user_prefs so the choice
        survives a restart. A user who wants the floating window to
        reappear on every launch leaves it toggled on; a user who
        dismisses it once (via this toggle or the window's own close
        button) stays hidden on the next launch.

        A window that is only *minimized* (parked in the taskbar) is
        restored instead of hidden -- the toggle always means "show me
        the island", never "lose it".
        """
        if self._floating_visible:
            if not self._floating_window_alive():
                # Stale flag: the flag says visible but there is no live
                # window. Treat the toggle as "show" instead of hiding
                # nothing (which looked like a dead button).
                self.logger.info("Floating window flag was stale; reopening")
                self._floating_controller = None
                self._floating_visible = False
                self._open_floating_window()
                return
            if self._floating_is_minimized():
                controller = getattr(self, "_floating_controller", None)
                if controller is not None:
                    controller.restore()
                    return
            self._hide_floating_window()
        else:
            self._open_floating_window()

    def _floating_window_alive(self) -> bool:
        """True when the floating window object still owns a Tk root."""
        controller = getattr(self, "_floating_controller", None)
        window = getattr(controller, "_window", None)
        return bool(window is not None and getattr(window, "_root", None) is not None)

    def _floating_is_minimized(self) -> bool:
        """True when the floating island is minimized to the taskbar."""
        controller = getattr(self, "_floating_controller", None)
        if controller is None:
            return False
        try:
            return bool(controller.is_minimized())
        except Exception:
            return False

    def _open_floating_window(self) -> None:
        """Build and display the floating window on the main thread."""
        if self._floating_visible:
            if self._floating_window_alive():
                return
            # Stale flag from a dead window: clear it and build a new one.
            self.logger.info("Floating window flag was stale; rebuilding it")
            self._floating_controller = None
            self._floating_visible = False

        def _build() -> None:
            controller = None
            try:
                position = load_user_prefs().ui.floating_window_position
                window = FloatingWindow(
                    on_toggle=self._on_hotkey,
                    on_hide=self._hide_floating_window,
                    on_transcribe_file=self._transcribe_dropped_file,
                    on_toggle_streaming=self._toggle_streaming_from_floating,
                    on_toggle_remote=self._toggle_remote_from_floating,
                    on_copy_last=self._copy_last_from_floating,
                    on_show_history=self._show_history_from_floating,
                    position=position,
                    on_move=self._save_floating_position,
                )
                controller = FloatingController(
                    window, progress_provider=self._request_progress_snapshot,
                )
                controller.show()
                if window._root is None:
                    raise RuntimeError("Floating window was not created")
                self._floating_controller = controller
                # Push the latest transcription so the window has
                # something to show right away.
                self._floating_controller.set_state(
                    self._floating_state_for_current()
                )
                self._floating_controller.set_text(self._last_transcription)
                try:
                    self._floating_controller.set_streaming(
                        self._is_streaming_mode_enabled()
                    )
                    self._floating_controller.set_remote(
                        self._is_remote_client_output_host()
                    )
                except Exception:
                    self.logger.debug(
                        "Floating streaming-state push failed"
                    )
                self._floating_visible = True
                self._refresh_settings_values()
                self.logger.info("Floating control window shown")
                # Persist only after actual creation, not merely queued intent.
                try:
                    update_user_pref(show_floating_window=True)
                    self.tray.update_menu()
                except Exception:
                    self.logger.exception("Could not persist/refresh floating window visibility")
                if self.state.state == AppState.RECORDING:
                    try:
                        self._start_batch_preview()
                    except Exception:
                        self.logger.debug("Optional floating preview did not start", exc_info=True)
            except Exception:
                self.logger.exception("Failed to open floating window")
                self._floating_controller = None
                self._floating_visible = False
                if controller is not None:
                    try:
                        controller.destroy_on_main()
                    except Exception:
                        self.logger.debug("Could not clean up floating window", exc_info=True)

        self._run_dialog_on_main(_build)

    def _save_floating_position(self, x: int, y: int) -> None:
        try:
            update_user_pref(floating_window_position=(x, y))
        except Exception:
            self.logger.debug("Could not persist floating window position", exc_info=True)

    def _restore_floating_window(self) -> None:
        """Restore the saved enabled state without blocking startup's UI thread."""
        try:
            if load_user_prefs().show_floating_window:
                self.logger.info("Restoring floating control window from previous session")
                self._open_floating_window()
        except Exception:
            self.logger.exception("Failed to restore floating window visibility")

    def _hide_floating_window(self) -> None:
        """Hide the floating window (does not quit the app).

        Idempotent, but it always finishes a teardown that is still
        pending: a window can already be withdrawn while its controller
        survives (e.g. a second X click during a queued close).  Leaving
        that combination behind used to strand a visible window that the
        main loop no longer pumped.
        """
        controller = self._floating_controller
        if controller is None and not self._floating_visible:
            return
        try:
            self._stop_batch_preview()
        except Exception:
            self.logger.debug("Optional floating preview did not stop", exc_info=True)
        if controller is not None:
            # destroy_on_main withdraws the window before tearing Tk down,
            # so it disappears even if the teardown is slow or fails.
            try:
                self._run_dialog_on_main(controller.destroy_on_main)
            except Exception:
                self.logger.exception("Failed to hide floating window")
        self._floating_controller = None
        self._floating_visible = False
        self._refresh_settings_values_async()
        self.logger.info("Floating control window hidden")

        # Persist the new visibility so the next launch starts hidden.
        try:
            update_user_pref(show_floating_window=False)
        except Exception:
            self.logger.exception(
                "Failed to persist show_floating_window=False"
            )

        try:
            self.tray.update_menu()
        except Exception:
            pass

    def _start_batch_preview(self) -> None:
        if not getattr(self, "_floating_visible", False) or self._is_streaming_mode_enabled():
            return
        if getattr(self, "_batch_preview", None) is None:
            from src.recording_preview import RecordingPreview

            def enabled():
                if (self._shutdown_event.is_set() or not self._floating_visible
                        or self.state.state != AppState.RECORDING or self._is_streaming_mode_enabled()):
                    return False
                api = sys.modules.get("src.api_server")
                return api is None or api._asr_jobs.snapshot()["active"] == 0

            def publish(text, guard):
                controller = getattr(self, "_floating_controller", None)
                if controller is not None:
                    controller.set_text(text, guard=guard)

            self._batch_preview = RecordingPreview(
                self.audio, self.transcription, enabled, self._apply_text_filters, publish,
            )
        self._batch_preview.start()

    def _stop_batch_preview(self) -> None:
        preview = getattr(self, "_batch_preview", None)
        if preview is not None:
            preview.stop()

    def _floating_state_for_current(self) -> str:
        """Map the app's current state to a floating-window state name."""
        if self.state.state == AppState.RECORDING:
            return "listening"
        if self.state.state == AppState.ERROR:
            return "error"
        request = self._request_progress_snapshot()
        if request is not None and request.active_count:
            return "working"
        if self.state.state == AppState.PROCESSING:
            return "processing"
        if getattr(self, "_remote_text_sending", False):
            return "processing"
        finalizer = getattr(self, "_streaming_finalize_thread", None)
        if finalizer is not None and finalizer.is_alive():
            return "processing"
        if getattr(self, "_client_is_connecting", False):
            return "client_connecting"
        if getattr(self, "_client_host_loading", False):
            return "host_loading"
        if self._model_is_loading:
            # In api_endpoint mode "loading" only means the adapter is
            # probing /health; the client has no local model to load.
            # Report connection setup rather than local-model loading.
            if self.config.model.active == "api_endpoint":
                return "client_connecting"
            return "loading"
        if self.host.is_running:
            return "api_hosting"
        if self.config.model.active == "api_endpoint" and self._model_is_loaded:
            return "api_ready"
        if self._model_is_loaded:
            return "ready"
        return "idle"

    def _request_progress_snapshot(self):
        progress = getattr(self, "_request_progress", None)
        return progress.snapshot() if progress is not None else None

    def _toggle_streaming_from_floating(self) -> None:
        """Streaming toggle entry point for the floating window.

        Reuses the tray menu's own toggle path (guard + persistence +
        menu refresh) so both surfaces stay in sync, then mirrors the
        new flag back into the floating window.
        """
        try:
            self.tray._menu_toggle_streaming(None, None)
        except Exception:
            self.logger.exception("Floating streaming toggle failed")
            return
        try:
            controller = getattr(self, "_floating_controller", None)
            if controller is not None and getattr(
                self, "_floating_visible", False
            ):
                controller.set_streaming(self._is_streaming_mode_enabled())
        except Exception:
            self.logger.debug("Floating streaming-state push failed")

    def _toggle_remote_from_floating(self) -> None:
        """Change text destination only; keep the selected inference model."""
        try:
            self._toggle_remote_client_output()
        except Exception:
            self.logger.exception("Floating remote toggle failed")

    def _copy_last_from_floating(self) -> None:
        """Copy the last completed transcript, never a provisional preview."""
        text = getattr(self, "_last_transcription", "")
        if text:
            self._copy_transcript_to_clipboard(text)

    def _show_history_from_floating(self) -> None:
        controller = getattr(self, "_floating_controller", None)
        if controller is None:
            return
        entries = reversed(self.history.get_recent(50))
        text = "\n\n".join(
            f"{entry.timestamp:%Y-%m-%d %H:%M} · {entry.model}\n{entry.text}" for entry in entries
        )
        controller.show_history(text)

    def _update_floating_state(self) -> None:
        """Push the current app state to the floating window, if shown."""
        controller = getattr(self, "_floating_controller", None)
        visible = bool(getattr(self, "_floating_visible", False))
        if not visible or controller is None:
            return
        try:
            controller.set_state(self._floating_state_for_current())
            controller.set_streaming(self._is_streaming_mode_enabled())
            controller.set_remote(self._is_remote_client_output_host())
        except Exception:
            self.logger.debug("Floating state push failed")

    def _update_floating_text(self, text: str) -> None:
        """Push the latest transcription to the floating window."""
        controller = getattr(self, "_floating_controller", None)
        visible = bool(getattr(self, "_floating_visible", False))
        if not visible or controller is None:
            return
        try:
            controller.set_text(text)
        except Exception:
            self.logger.debug("Floating text push failed")

    # ------------------------------------------------------------------
    # Drag-and-drop file transcription (floating window)
    # ------------------------------------------------------------------

    def _show_transcribe_file_dialog(self, icon=None, item=None) -> None:
        """Open a file picker, then transcribe via the drop-file path.

        Same worker pipeline as floating-window drag-and-drop
        (decode → transcribe → paste + preview); this entry point is
        just more discoverable than dragging onto the island.
        """
        self._run_dialog_on_main(self._show_transcribe_file_dialog_impl)

    def _show_transcribe_file_dialog_impl(self) -> None:
        import tkinter as tk
        from tkinter import filedialog

        from src.floating_window import SUPPORTED_DROP_EXTENSIONS

        exts = sorted(SUPPORTED_DROP_EXTENSIONS)
        filetypes = [
            ("Audio/video files", " ".join(f"*{e}" for e in exts)),
            ("All files", "*.*"),
        ]
        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        try:
            path = filedialog.askopenfilename(
                parent=root,
                title="Transcribe audio file",
                filetypes=filetypes,
            )
        finally:
            try:
                root.destroy()
            except Exception:
                pass
        if not path:
            return
        self.logger.info("Transcribing file from menu: %s", path)
        self._transcribe_dropped_file(path)

    def _transcribe_media_file(self, path: str, controller=None) -> str:
        """Transcribe a media file, streaming it in blocks when it is long.

        A short file is decoded in one piece and sent as one request.  A
        long one is streamed: the decoder yields ten-minute blocks, each
        block is its own request, and the transcripts are joined.  That
        keeps the client's memory flat, keeps every request small enough
        to finish quickly, and removes the file-length ceiling -- the
        host is never blocked behind one enormous upload.
        """
        from src.audio.decode import (
            MediaDecodeError,
            ffmpeg_path as ffmpeg_available,
            probe_media_seconds,
        )

        duration = probe_media_seconds(path)
        long_file = (
            duration is not None and duration > FILE_STREAM_THRESHOLD_SECONDS
        )
        # An unknown length is treated as long: the stream keeps the
        # memory flat whatever the file turns out to be.
        unknown_length = duration is None and ffmpeg_available()
        if long_file or unknown_length:
            try:
                return self._transcribe_streamed_media_file(
                    path, duration or 0.0, controller
                )
            except MediaDecodeError as exc:
                self.logger.info(
                    "Streaming %s failed (%s); falling back to a single decode",
                    os.path.basename(path), exc,
                )

        audio = self._decode_audio_file(path)
        if audio is None or len(audio) == 0:
            reason = (
                getattr(self, "_last_decode_error", "")
                or "unsupported or empty file"
            )
            self.logger.warning("Dropped file decoded to empty audio: %s", path)
            if controller is not None:
                try:
                    controller.set_text(f"Could not decode: {reason}")
                except Exception:
                    pass
            raise MediaDecodeError(reason)
        try:
            return self._transcribe_with_retry(
                audio, source="Dropped file", max_attempts=2
            )
        except Exception as exc:
            # Keep the audio for the outbox: a host that was unreachable
            # must not cost the user the recording.
            self._save_failed_audio(
                audio,
                request_id=getattr(exc, "asr_request_id", None),
                text_filters=getattr(exc, "asr_text_filters", None),
            )
            raise

    def _transcribe_streamed_media_file(
        self, path: str, duration: float, controller=None
    ) -> str:
        """Send a long media file to the host in blocks and join the result."""
        from src.audio.decode import MediaDecodeError, iter_media_blocks
        from src.text_filters import join_transcript_chunks

        name = os.path.basename(path)
        blocks = max(1, int(duration // FILE_BLOCK_SECONDS) + 1)
        parts: list[str] = []
        try:
            blocks_iter = iter_media_blocks(path, FILE_BLOCK_SECONDS)
            for index, block in enumerate(blocks_iter):
                if controller is not None:
                    try:
                        controller.set_text(
                            f"Transcribing {name} ({index + 1}/{blocks})..."
                        )
                    except Exception:
                        pass
                try:
                    text = self._transcribe_with_retry(
                        block, source="Dropped file block", max_attempts=2
                    )
                except Exception as exc:
                    # One failed block must not lose the rest of the file:
                    # the block goes to the outbox and the remaining blocks
                    # are still transcribed.
                    self.logger.warning(
                        "Block %d/%d of %s could not be transcribed: %s",
                        index + 1, blocks, name, exc,
                    )
                    self._save_failed_audio(
                        block,
                        request_id=getattr(exc, "asr_request_id", None),
                        text_filters=getattr(exc, "asr_text_filters", None),
                    )
                    continue
                text = str(text or "").strip()
                if text:
                    parts.append(text)
        except MediaDecodeError as exc:
            if not parts:
                raise
            self.logger.warning(
                "Stopped streaming %s after %d block(s): %s", name, len(parts), exc
            )
        if len(parts) == 1:
            return parts[0]
        return join_transcript_chunks(parts)

    def _transcribe_dropped_file(self, path: str) -> None:
        """Transcribe a dropped audio/video file and paste the result.

        Runs the (potentially slow) decode + model load + inference on a
        worker thread so the UI never blocks. The model is loaded on
        demand if it is not already resident. The transcript is pasted
        into the focused application -- the same destination as normal
        dictation -- and mirrored into the floating window preview.
        """
        if self.state.state != AppState.IDLE:
            self.logger.info("Finish current dictation before transcribing a file")
            controller = getattr(self, "_floating_controller", None)
            if controller is not None:
                try:
                    controller.show_notice(
                        "Finish the current dictation first", error=True
                    )
                except Exception:
                    pass
            return
        self.state.transition(AppState.PROCESSING)
        self._stop_batch_preview()
        self._update_active_api_endpoint_output_destination()
        controller = getattr(self, "_floating_controller", None)
        try:
            if controller is not None:
                controller.set_state("processing")
                controller.set_text(f"Transcribing {os.path.basename(path)}...")
                controller.show_notice(f"Transcribing {os.path.basename(path)}…")
        except Exception:
            pass

        def _work() -> None:
            from src.audio.decode import MediaDecodeError

            self._begin_processing_work()
            audio = None
            try:
                text = self._transcribe_media_file(path, controller)
                text = self._apply_text_filters(str(text).strip())
                if not text:
                    self._finish_dropped_transcription(
                        controller, "(no speech detected)", error=False
                    )
                    return
                if self._is_remote_client_output_host():
                    self._store_remote_transcript_locally(text)
                else:
                    paste_text(
                        text,
                        restore_delay=effective_clipboard_restore_delay(
                            self.config.output.clipboard_restore_delay
                        ),
                    )
                    self.history.add(text, self.config.model.active)
                self.tray.set_last_text(text)
                self._finish_dropped_transcription(controller, text, error=False)
            except MediaDecodeError as exc:
                self.logger.warning("Dropped file could not be decoded: %s", exc)
                self._finish_dropped_transcription(
                    controller, f"Could not decode: {exc}", error=True
                )
            except Exception as exc:
                self.logger.exception("Dropped-file transcription failed")
                if audio is not None and len(audio):
                    self._save_failed_audio(audio, request_id=getattr(exc, "asr_request_id", None),
                                            text_filters=getattr(exc, "asr_text_filters", None))
                self._finish_dropped_transcription(
                    controller, "Transcription failed (see log).", error=True
                )
            finally:
                self._end_processing_work()
                self._update_floating_state()
                self.tray.update_menu()

        try:
            import threading

            threading.Thread(target=_work, name="drop-transcribe", daemon=True).start()
        except Exception:
            self.logger.exception("Could not start drop-transcribe thread")
            # The worker never began, so nothing was counted; only return
            # to IDLE when no other transcription is still in flight.
            if (
                self._inflight_processing_count() == 0
                and self.state.state == AppState.PROCESSING
            ):
                self.state.transition(AppState.IDLE)
            self._update_floating_state()

    def _finish_dropped_transcription(
        self,
        controller: "Optional[FloatingController]",
        text: str,
        *,
        error: bool,
    ) -> None:
        """Push the final state/text back to the floating window."""
        try:
            if controller is not None:
                controller.set_text(text)
                controller.set_state("error" if error else self._floating_state_for_current())
        except Exception:
            pass
        # Also update the last-transcription mirror so the next state push
        # does not clobber what we just showed.
        if not error and text != "(no speech detected)":
            self._last_transcription = text

    def _decode_audio_file(self, path: str) -> "Optional[np.ndarray]":
        """Decode an audio/video file to a 16 kHz mono float32 array.

        libsndfile reads the plain audio containers (WAV/FLAC/OGG/MP3);
        the video ones -- MP4, MKV (OBS's default recording format),
        AVI, MOV, WEBM, TS -- need ffmpeg, which downmixes and resamples
        in the same pass.  Returns ``None`` if the file cannot be
        decoded; the reason is kept in ``_last_decode_error`` so the
        floating window can show something more useful than "failed".
        """
        from src.audio.decode import MediaDecodeError, decode_media_file

        try:
            return decode_media_file(path)
        except MediaDecodeError as exc:
            self.logger.warning("Could not decode %s: %s", path, exc)
            self._last_decode_error = str(exc)
            return None
        except Exception:
            self.logger.exception("Audio decode failed for %s", path)
            self._last_decode_error = "unexpected decoder error (see log)"
            return None

    def _toggle_api_hosting(self) -> None:
        """Toggle the in-process API host server on/off."""
        if self.host.is_running:
            self._stop_api_hosting()
            # Persist the new state so it survives restart.
            try:
                update_user_pref(api_host_enabled=False)
            except Exception:
                self.logger.debug("Could not persist api_host_enabled=False")
        else:
            self._start_api_hosting()
            # Only persist "on" when the server actually came up. A failed
            # start has already shown its error dialog; remembering a
            # non-running host as enabled would make the next launch retry a
            # broken bind instead of leaving the tray honestly off.
            if self.host.is_running:
                try:
                    update_user_pref(api_host_enabled=True)
                except Exception:
                    self.logger.debug("Could not persist api_host_enabled=True")

    def _apply_remote_host_output_pref(self) -> bool:
        """Apply the persisted host master switch before serving traffic."""
        try:
            prefs = load_user_prefs()
            if prefs.api_host.allow_remote_host_output is not None:
                self.config.api_host.allow_remote_host_output = bool(
                    prefs.api_host.allow_remote_host_output
                )
        except Exception:
            self.logger.debug(
                "Could not load remote host output preference",
                exc_info=True,
            )
        enabled = bool(
            getattr(self.config.api_host, "allow_remote_host_output", False)
        )
        try:
            from src import api_server as api_module

            api_module.set_remote_host_output_allowed(enabled)
        except Exception:
            self.logger.debug(
                "Could not apply remote host output permission",
                exc_info=True,
            )
        self.logger.info(
            "Remote host output master switch: %s", enabled
        )
        return enabled

    def _start_api_hosting(self) -> None:
        """Start the in-process API host and preload its model.

        A remote client cannot trigger the initial model load by itself:

        * ``/health`` reports ``model_loaded=false`` and the paired client
          refuses to send audio while that is true, and
        * this host's ``/asr`` returns 503 ``model_not_ready`` until a
          model is loaded.

        Waiting for the "first request to load it" therefore strands
        every remote client forever. Host mode is an explicit statement
        of intent to serve remote dictation (auto-unload is bypassed
        while it runs), so the model is always preloaded here regardless
        of the user's "Load model on startup" preference. That preference
        still governs local-only sessions, where the model loads on
        first use.
        """
        cfg = self.config.api_host
        # Host-side paste is a dangerous permission. Apply the persisted
        # host-operator choice (default off) before the API accepts traffic.
        self._apply_remote_host_output_pref()
        # Admin port: prefer config.yaml; fall back to the dataclass default
        # (the server itself defaults to 9001 if not provided).
        admin_port = getattr(cfg, "admin_port", None) or 9001
        try:
            self.host.start(
                service=self.transcription,
                host=cfg.host,
                port=cfg.port,
                log_level=self.config.app.log_level.lower(),
                admin_host="127.0.0.1",
                admin_port=admin_port,
            )
        except HostUnavailableError:
            self.logger.exception(
                "Cannot start API hosting: dependencies missing. "
                "Install with: pip install -r requirements-api.txt"
            )
            self._show_pairing_error_dialog(
                title="Host API Server",
                heading="Cannot start host mode",
                body=(
                    "The required API dependencies are missing.\n\n"
                    "Install them with:\n"
                    "  pip install -r requirements-api.txt\n\n"
                    "Then right-click the tray icon and try Turn on again."
                ),
            )
            self._update_tray_state()
            return
        except RuntimeError as exc:
            self.logger.exception("Failed to start API hosting: %s", exc)
            self._show_pairing_error_dialog(
                title="Host API Server",
                heading="Cannot start host mode",
                body=str(exc),
            )
            self._update_tray_state()
            return
        except Exception as exc:
            self.logger.exception("Failed to start API hosting: %s", exc)
            self._show_pairing_error_dialog(
                title="Host API Server",
                heading="Cannot start host mode",
                body=(
                    "An unexpected error occurred while starting the host:\n\n"
                    f"  {type(exc).__name__}: {exc}\n\n"
                    "See logs/run.stderr.log for details."
                ),
            )
            self._update_tray_state()
            return
        self._persist("api_hosting", "1")
        self.logger.info("API hosting enabled at %s", self.host.endpoint)
        self._update_tray_state()
        # Always preload. Remote clients cannot load the model on their
        # own (see the method docstring), so the local-only "load on
        # startup" preference intentionally does not apply once hosting
        # is on. The state guards just avoid stacking duplicate loads.
        if not self._model_is_loaded and not self._model_is_loading:
            self._load_model_background()

    def _stop_api_hosting(self) -> None:
        try:
            self.host.stop()
        except Exception:
            self.logger.exception("Failed to stop API hosting")
        # Hosting off means no phone can reach the host: turn pairing mode
        # off too so the tray does not keep showing an active countdown.
        try:
            if self._pairing_mode_is_enabled():
                self._set_pairing_mode_disabled()
        except Exception:
            self.logger.debug(
                "Could not disable pairing mode after stopping hosting",
                exc_info=True,
            )
        self._persist("api_hosting", "0")
        self.logger.info("API hosting disabled")
        self._update_tray_state()

    def _on_api_request_event(self, event: str) -> None:
        """Track API request activity for keepalive and tray state.

        Called from the Uvicorn worker thread. Must be brief and non-blocking.
        """
        self._last_activity_time = time.time()
        if event == "end":
            try:
                loaded = self.transcription.is_model_loaded
            except Exception:
                loaded = self._model_is_loaded
            if loaded != self._model_is_loaded:
                self._model_is_loaded = loaded
                self._update_tray_state()

    def _on_host_history_changed(self, text: str, model: str) -> None:
        """A client's Remote dictation was pasted on this host.

        Mirror it into the host's own "last transcript" surface so Copy
        Last, the island and the tray History all show the same text as
        the client. Called from the API worker thread.
        """
        if not text:
            return
        self._last_transcription = text
        try:
            self.tray.set_last_text(text)
        except Exception:
            self.logger.debug("Could not mirror remote text to the tray", exc_info=True)
        try:
            self._update_floating_text(text)
        except Exception:
            pass
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def _collect_tk_garbage(self) -> None:
        """Run a deterministic GC pass for main-thread Tcl/Tk objects.

        Automatic GC is disabled in :meth:`run` because Tcl objects must
        never be finalized on a background thread. Callers must invoke this
        only from the main thread.
        """
        import gc

        try:
            gc.collect()
        except Exception:
            self.logger.debug("Tk garbage collection failed", exc_info=True)

    def _run_dialog_on_main(self, dialog_fn, *args, **kwargs):
        """Schedule a dialog function to run on the main thread and wait for it.

        Pystray callbacks run on a background thread.  Tkinter requires all
        UI operations on the main thread; without this, Entry widgets on
        Windows do not accept keyboard input.  The callable is put on a
        queue; the main-thread loop picks it up, executes it, and stores
        the return value so this (blocking) caller can return it.
        """
        # Tk callbacks and startup already run here. Queueing and waiting for
        # ourselves freezes X/startup for 30 seconds and starves supervision.
        if threading.current_thread() is threading.main_thread():
            try:
                return dialog_fn(*args, **kwargs)
            except Exception:
                self.logger.exception("Dialog %s failed", dialog_fn.__name__)
                return None
            finally:
                self._collect_tk_garbage()
        result_holder: list[object] = [None]
        done = threading.Event()

        def _wrapper():
            try:
                result_holder[0] = dialog_fn(*args, **kwargs)
            except Exception:
                self.logger.exception("Dialog %s failed", dialog_fn.__name__)
            finally:
                self._collect_tk_garbage()
                done.set()

        self._dialog_queue.put(_wrapper)
        done.wait(timeout=30)
        return result_holder[0]

    def _process_dialog_queue(self) -> None:
        """Drain and execute queued dialog callables (runs on main thread)."""
        ran_any = False
        while True:
            try:
                fn = self._dialog_queue.get_nowait()
            except queue.Empty:
                break
            ran_any = True
            try:
                fn()
            except Exception:
                self.logger.exception("Queued dialog callable failed")
        if ran_any:
            self._collect_tk_garbage()

    def _load_persisted(self, key: str, default: str) -> str:
        path = PROJECT_ROOT / f".selected_{key}"
        with _PERSIST_LOCK:
            if path.exists():
                try:
                    return path.read_text(encoding="utf-8").strip()
                except Exception:
                    pass
        return default

    def _persist(self, key: str, value: str) -> None:
        # Surface persistence failures at WARNING rather than
        # silently swallowing them.  ``_select_model`` previously
        # wrapped this in its own try/except at debug level, which
        # made "the app keeps switching to moonshine" bugs invisible
        # -- the user's choice was lost on every restart but neither
        # the log nor the UI gave any hint.  Write + os.replace keeps
        # concurrent readers (background load/retry/liveness threads)
        # from seeing a truncated value.
        path = PROJECT_ROOT / f".selected_{key}"
        tmp = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            with _PERSIST_LOCK:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(value, encoding="utf-8")
                os.replace(tmp, path)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            self.logger.warning(
                "Failed to persist .%s=%s", f"selected_{key}", value,
                exc_info=True,
            )

    def _start_recording_monitors(self) -> None:
        if self.state.state != AppState.RECORDING:
            return
        if self.vad.is_loaded and (self._vad_thread is None or not self._vad_thread.is_alive()):
            self._vad_thread = threading.Thread(target=self._vad_monitor, daemon=True)
            self._vad_thread.start()
        # Independent of VAD readiness. The old nested guard could start a new
        # meter thread every loop tick while VAD was unloaded.
        if self._level_thread is None or not self._level_thread.is_alive():
            self._level_thread = threading.Thread(target=self._level_monitor, daemon=True)
            self._level_thread.start()

    def _level_monitor(self) -> None:
        try:
            while self._running and self.state.state == AppState.RECORDING:
                level = self.audio.current_level
                print_level_meter(level)
                controller = getattr(self, "_floating_controller", None)
                if controller is not None and getattr(
                    self, "_floating_visible", False
                ):
                    try:
                        controller.set_level(level)
                    except Exception:
                        pass
                # Tray voice meter: bucketed + repaint-on-change inside,
                # so this 10 Hz feed is ~free while silent.
                try:
                    tray = getattr(self, "tray", None)
                    if tray is not None:
                        tray.set_meter_level(level)
                except Exception:
                    pass
                time.sleep(0.1)
        finally:
            # Drop the floating meter back to zero when recording ends
            # so it never freezes mid-scale.
            try:
                controller = getattr(self, "_floating_controller", None)
                if controller is not None and getattr(
                    self, "_floating_visible", False
                ):
                    controller.set_level(0.0)
            except Exception:
                pass

    def _check_auto_unload(self) -> None:
        if self._auto_unload_minutes <= 0:
            return
        if self.state.state == AppState.RECORDING:
            return
        if not self.transcription.is_model_loaded:
            return
        # While host mode is ON the model stays loaded permanently.
        # A phone or laptop that pairs at any moment expects an
        # always-ready host: the first /asr hitting an unloaded model
        # pays a multi-minute cold start, and an idle-but-paired client
        # used to leave the host unloaded until the next request. Host
        # mode is an explicit user statement of intent ("serve remote
        # dictation"), so it supersedes the idle window entirely;
        # turning hosting off restores the regular auto_unload_minutes
        # semantics. The activity listener still bumps
        # _last_activity_time on every request, but it is no longer the
        # deciding factor while serving.
        if self.host.is_running or getattr(self.host, "has_active_requests", False) is True:
            return

        elapsed = (time.time() - self._last_activity_time) / 60.0
        if elapsed >= self._auto_unload_minutes:
            # ``unload_model`` is best-effort: if an inference is in
            # flight it skips instead of blocking this main loop for
            # the duration of the run. Mark the loaded flag only when
            # the unload actually happened.
            if self.transcription.unload_model():
                self.logger.info("Unloading model after %.0f minutes idle", elapsed)
                self._model_is_loaded = False
                self._update_tray_state()

    def _refresh_microphones_if_changed(self) -> None:
        """Poll sounddevice for hot-plug changes; update tray if list changed.

        USB/BT headsets changing index causes stale persisted IDs like
        'device 15 out of range'. Polling every ~30s keeps the tray menu
        accurate and auto-heals a stale selection by falling back to default.
        """
        try:
            mics = list_input_devices()
        except Exception:
            return
        try:
            system_devices = list_system_audio_devices()
        except Exception:
            system_devices = []
        last = getattr(self, "_last_mics", None)
        last_system = getattr(self, "_last_system_audio_devices", None)
        if last is not None and mics == last:
            if last_system is not None and system_devices == last_system:
                return
        # Determine configured source (audio holds the desired config).
        try:
            source = self.audio.source_mode
        except Exception:
            source = None
        if source not in INPUT_SOURCES:
            try:
                source = load_user_prefs().input_source
            except Exception:
                source = SOURCE_MIC
        if source not in INPUT_SOURCES:
            source = SOURCE_MIC
        includes_mic = source in (SOURCE_MIC, SOURCE_MIC_SYSTEM)
        includes_system = source in (SOURCE_SYSTEM, SOURCE_MIC_SYSTEM)

        # List changed - update tray
        current_id = self.audio.device_id if self.audio.device_id is not None else -1
        if includes_mic:
            valid_ids = {dev_id for dev_id, _ in mics}
            if current_id != -1 and current_id not in valid_ids:
                self.logger.warning(
                    "Current mic device %d disappeared; falling back to default",
                    current_id,
                )
                self.audio.device_id = None
                current_id = -1
                try:
                    self._persist("mic", "")
                    update_user_pref(preferred_mic_device_id=None)
                except Exception:
                    pass

        if includes_system:
            system_id = getattr(self.audio, "system_device_id", None)
            if system_id is not None and not _is_valid_system_audio_device_id(
                system_id, system_devices
            ):
                self.logger.warning(
                    "Current system audio device %s disappeared; falling back to default",
                    system_id,
                )
                try:
                    self.audio.configure_sources(source, None)
                except Exception:
                    self.logger.debug(
                        "Failed to configure system audio device fallback",
                        exc_info=True,
                    )
                try:
                    update_user_pref(system_audio_device_id=None)
                except Exception:
                    pass
            if not system_devices and source == SOURCE_SYSTEM:
                if sys.platform == "darwin":
                    self.logger.warning(
                        "Input source is system audio, but no BlackHole / "
                        "Loopback input device was detected"
                    )
                else:
                    self.logger.warning(
                        "Input source is system audio, but no Stereo Mix / "
                        "loopback input device was detected"
                    )

        self._last_mics = mics
        self._last_system_audio_devices = system_devices
        try:
            self.tray.set_microphones(mics, current_id)
        except Exception:
            self.logger.debug("Failed to update tray microphones", exc_info=True)
        self.logger.info("Microphone list refreshed: %d devices", len(mics))

    def _vad_monitor(self) -> None:
        frame_size = self.config.vad.frame_size
        silence_samples = 0
        speech_detected = False

        while self._running and self.state.state == AppState.RECORDING:
            try:
                frames = self.audio.get_frames()
                if not frames:
                    time.sleep(0.05)
                    continue

                last_frame = frames[-1]
                if len(last_frame) < frame_size:
                    time.sleep(0.05)
                    continue

                chunk = last_frame[-frame_size:]

                if self.vad.is_speech(chunk):
                    silence_samples = 0
                    speech_detected = True
                elif speech_detected:
                    silence_samples += frame_size
                    if silence_samples >= self._silence_threshold_samples:
                        self.logger.info(
                            "%.1fs silence detected, stopping recording",
                            self.config.vad.silence_threshold,
                        )
                        self._stop_recording()
                        return

                time.sleep(0.05)
            except Exception:
                self.logger.exception("VAD monitor error")
                time.sleep(0.1)

    def _run_autoupdate_async(self) -> None:
        """Run the synchronous ``run._run_autoupdate`` on a daemon thread.

        Used by the ``launch.pyw`` in-process fast path: ``run.py``
        sets ``SRS_DEFERRED_AUTOUPDATE=1`` when invoked with the
        internal ``--in-process`` flag, which skips the synchronous
        autoupdate at launcher startup so the tray icon can appear
        immediately instead of waiting for ``git fetch`` + ``git pull
        --ff-only``. Once the tray icon is up, this method spawns a
        daemon thread that runs the same check ``run.py`` would have
        run synchronously.

        The daemon thread will:
        - load user prefs
        - possibly show the first-run prompt (gated by env flag, with
          a 2-second hard timeout -- never blocks startup)
        - call ``check_and_update`` to fetch + pull
        - update ``autoupdate_last_check_at`` / ``autoupdate_last_update_at``

        Because the thread is daemon, it does not block process exit.
        Any exception inside the thread is logged and swallowed; the
        launcher never raises from this code path.
        """
        def _worker() -> None:
            try:
                from run import _run_autoupdate

                _run_autoupdate()
            except Exception:
                self.logger.exception(
                    "Deferred autoupdate check failed"
                )

        thread = threading.Thread(
            target=_worker,
            name="srs-autoupdate",
            daemon=True,
        )
        thread.start()

    def _start_archive_startup_cleanup(self) -> None:
        """Spawn a daemon thread for opt-in recording archive pruning."""
        def _worker() -> None:
            try:
                recording_archive.prune_archive_if_enabled()
            except Exception:
                self.logger.warning(
                    "Recording archive startup cleanup failed", exc_info=True
                )

        try:
            threading.Thread(
                target=_worker,
                name="RecordingArchiveStartupCleanup",
                daemon=True,
            ).start()
        except Exception:
            self.logger.warning(
                "Could not start recording archive startup cleanup",
                exc_info=True,
            )

    def _register_hotkeys_or_handle_failure(self) -> bool:
        """Register global hotkeys; return True when startup should continue.

        On Windows/Linux a failed registration is fatal (legacy behavior).
        On macOS a missing Accessibility / Input Monitoring permission can
        make the event tap fail; prompt for the permissions, retry once,
        and on continued failure show guidance instead of exiting so the
        tray, floating window and host API stay usable.
        """
        def _try_register() -> bool:
            try:
                return bool(
                    self.hotkey.register(
                        self._on_hotkey,
                        on_ptt_press=self._on_ptt_press,
                        on_ptt_release=self._on_ptt_release,
                    )
                )
            except Exception:
                self.logger.exception("Hotkey registration raised")
                return False

        if _try_register():
            return True

        from src import hotkey as hotkey_mod

        is_darwin = (
            sys.platform == "darwin"
            or bool(getattr(hotkey_mod, "IS_DARWIN", False))
        )
        if not is_darwin:
            self.logger.error("Failed to register hotkey, exiting")
            return False

        hint = ""
        try:
            hint = hotkey_mod.permission_hint() or ""
        except Exception:
            hint = ""
        self.logger.error(
            "Failed to register global hotkeys on macOS%s",
            f": {hint}" if hint else "",
        )
        newly_granted = False
        for probe_name in ("ensure_accessibility", "ensure_input_monitoring"):
            try:
                probe = getattr(hotkey_mod, probe_name, None)
                if probe is not None and probe(prompt=True):
                    newly_granted = True
            except Exception:
                self.logger.debug(
                    "macOS permission probe %s failed",
                    probe_name,
                    exc_info=True,
                )
        if (newly_granted or bool(hint)) and _try_register():
            return True

        body = (
            "Global hotkeys are not active because macOS blocked the "
            "keyboard event tap. Open System Settings > Privacy & Security "
            "> Accessibility and Input Monitoring, enable VoxNote (or "
            "Terminal when running from source), then restart the app. "
            "The tray icon, floating window and host API remain usable "
            "without global hotkeys."
        )
        try:
            self._show_pairing_error_dialog(
                title="Hotkeys",
                heading="Global hotkeys are not active",
                body=body,
            )
        except Exception:
            self.logger.debug(
                "Could not show hotkey permission dialog", exc_info=True
            )
        return True

    def run(self) -> None:
        # Tcl/Tk objects must never be finalized on a background thread;
        # GC on a pystray/Win32 thread crashed inside tcl86t.dll after a Tk
        # dialog closed. Disable automatic GC before any worker threads or
        # Tk windows start and collect deterministically on this (main)
        # thread instead (see _collect_tk_garbage).
        import gc

        gc.collect()
        gc.disable()
        self.logger.info("VoxNote starting...")
        # Record this build's first launch before the tray menu is built so
        # the "Last update applied" label reflects the running code.
        self._record_update_applied()
        self.logger.info("Model: %s", self.config.model.active)
        self.logger.info("Hotkey: %s", self.config.hotkey.combo)
        self.logger.info("Silence threshold: %.1fs", self.config.vad.silence_threshold)
        if self._auto_unload_minutes > 0:
            self.logger.info("Auto-unload after %d min idle", self._auto_unload_minutes)

        # Enumerate and deduplicate microphones
        mics = list_input_devices()

        # Load saved mic
        saved_mic_id = None
        mic_str = self._load_persisted("mic", "")
        if mic_str:
            try:
                saved_mic_id = int(mic_str)
            except ValueError:
                pass

        # Validate persisted mic still exists — indices shift when USB/BT
        # devices are unplugged, leaving a stale ID that causes
        # "Device ID out of range [MME error 2]" on next recording.
        valid_ids = {dev_id for dev_id, _ in mics}
        if saved_mic_id is not None and saved_mic_id not in valid_ids:
            self.logger.warning(
                "Persisted mic device %d no longer available; falling back to default",
                saved_mic_id,
            )
            saved_mic_id = None
            # Clear stale persistence so next startup doesn't retry it
            try:
                self._persist("mic", "")
            except Exception:
                pass
            try:
                from src.user_prefs import update_pref

                update_pref(preferred_mic_device_id=None)
            except Exception:
                pass

        if saved_mic_id is not None:
            self.audio.device_id = saved_mic_id
            self.logger.info("Restored last mic: device %d", saved_mic_id)

        # Validate the persisted/startup system-audio device against the
        # available loopback inputs. A stale id is cleared; a missing device
        # for a system-inclusive source is a warning, never a crash.
        self._validate_startup_audio_prefs()

        current_id = saved_mic_id if saved_mic_id is not None else -1
        self.tray.set_microphones(mics, current_id)
        # Keep for periodic refresh comparison
        self._last_mics = mics

        self.logger.info("Available microphones (%d):", len(mics))
        for dev_id, name in mics:
            prefix = ">" if dev_id == current_id else " "
            self.logger.info("  %s [%d] %s", prefix, dev_id, name)

        try:
            self.vad.load()
        except Exception:
            self.logger.exception("Failed to load VAD model")
            self.logger.warning("Continuing without VAD - manual stop only")

        if not self._register_hotkeys_or_handle_failure():
            return

        self._running = True
        self.tray.start()
        # tray.start() just built the menu from the current (not yet
        # restored) hosting state; record it so the later startup restore
        # via _start_api_hosting() triggers exactly one menu rebuild.
        self._tray_menu_hosting_state = bool(self.host.is_running)
        self.state.transition(AppState.IDLE)

        # Signal ``start.bat`` that the app is up. The marker is a
        # tiny file on disk whose presence proves the launcher reached
        # ``Application.run()`` without crashing on the heavy imports
        # (torch, NeMo, etc.). Without this, a startup crash looks
        # identical to a successful launch from the user's perspective.
        # Written immediately after ``tray.start()`` returns so any
        # wrapper polling the marker sees success as soon as the icon
        # is up -- the user no longer has to wait for model load or
        # autoupdate to finish before the launcher considers the app
        # ready.
        _ready_marker = os.environ.get("SRS_READY_MARKER")
        if _ready_marker:
            try:
                Path(_ready_marker).write_text(
                    f"{os.getpid()}\n{self.config.model.active}\n",
                    encoding="ascii",
                )
                self.logger.debug(
                    "Wrote ready-marker to %s", _ready_marker
                )
            except Exception:
                # Non-fatal: the launcher will time out and report
                # "did not start", which is still better than a silent
                # crash.
                self.logger.debug(
                    "Could not write ready-marker to %s", _ready_marker,
                    exc_info=True,
                )

        # If run.py was invoked via the in-process fast path (e.g. from
        # launch.pyw), it deferred the synchronous autoupdate check
        # (git fetch + git pull --ff-only) onto this daemon thread so
        # the tray icon could appear immediately. Kick it off now --
        # the tray is up, so a slow network is no longer in the user's
        # way.
        if os.environ.get("SRS_DEFERRED_AUTOUPDATE") == "1":
            self._run_autoupdate_async()

        # Pre-load model in background so user can dictate immediately.
        # A user who disabled "Load model on startup" (tray Settings)
        # boots with no model in RAM/VRAM; the first recording or API
        # request loads it through the normal lazy path. The remote
        # api_endpoint "load" is only a health probe, not a local model,
        # so it still connects at startup.
        if self._load_model_on_startup or self.config.model.active == "api_endpoint":
            self._load_model_background()
        else:
            self.logger.info(
                "Startup model load disabled; the model will load on first use"
            )
            self._model_is_loaded = False
            self._set_load_state(LoadState.IDLE)
            self._update_tray_state()

        # Drain dictation recovered from a previous run (the host was
        # down at shutdown etc.). The worker waits for the app to be
        # IDLE, retries until delivery, and never blocks startup.
        self._outbox_thread = threading.Thread(
            target=self._outbox_worker_loop,
            name="OutboxWorker",
            daemon=True,
        )
        self._outbox_thread.start()

        # Silent self-update: periodically pulls when Auto-update is on
        # and surfaces a tray "Restart to apply update" entry instead of
        # restarting under the user's hands.
        self._autoupdate_thread = threading.Thread(
            target=self._autoupdate_worker_loop,
            name="AutoUpdateWorker",
            daemon=True,
        )
        self._autoupdate_thread.start()

        # Auto-show the floating control window if the user left it
        # visible in a previous session. Done after tray.start() so the
        # tray menu's "Floating control window" check mark is in sync
        # with the window's actual visibility.
        self._restore_floating_window()

        # Restore persisted API hosting state. Priority:
#   1. user_prefs.api_host (per-user JSON outside repo)
#   2. .selected_api_hosting (legacy file)
#   3. config.yaml default
        api_should_start: Optional[bool] = None
        api_bind_override: Optional[str] = None
        api_port_override: Optional[int] = None
        api_admin_port_override: Optional[int] = None
        try:
            prefs = load_user_prefs()
            if prefs.api_host.enabled is not None:
                api_should_start = prefs.api_host.enabled
            if prefs.api_host.host:
                api_bind_override = prefs.api_host.host
            if prefs.api_host.port is not None:
                api_port_override = prefs.api_host.port
            if prefs.api_host.admin_port is not None:
                api_admin_port_override = prefs.api_host.admin_port
        except Exception:
            self.logger.debug("Could not load user_prefs for api_host restore")

        if api_should_start is None:
            api_persisted = self._load_persisted("api_hosting", "")
            if api_persisted == "1":
                api_should_start = True
            elif api_persisted == "0":
                api_should_start = False
            else:
                api_should_start = self.config.api_host.enabled

        # Fall back to .selected_api_host_host for the bind address if
        # user_prefs.json doesn't have it.  This covers the case where a
        # previous session wrote the legacy file but the user_prefs write
        # was skipped or failed silently.
        if not api_bind_override:
            persisted_bind = self._load_persisted("api_host_host", "").strip()
            if persisted_bind:
                api_bind_override = persisted_bind

        # Apply bind/port overrides before starting the host.
        if api_bind_override:
            self.config.api_host.host = api_bind_override
        if api_port_override:
            self.config.api_host.port = api_port_override
        if api_admin_port_override:
            self.config.api_host.admin_port = api_admin_port_override

        if api_should_start:
            # Host mode always preloads, regardless of the local-only
            # "Load model on startup" preference: a remote client cannot
            # trigger the initial load itself. See _start_api_hosting.
            self._start_api_hosting()

        self._start_archive_startup_cleanup()

        _ready_toggles = getattr(self, "_hotkey_toggles", None)
        if _ready_toggles is None:
            _ready_toggles = list(
                hotkey_prefs.load_entries(
                    PROJECT_ROOT, self.config.hotkey, log=self.logger
                )[0]
            )
        _ready_ptt = getattr(self, "_hotkey_ptt", self.config.hotkey.ptt_combo)
        self.logger.info(
            "Ready. Hotkeys: toggles=%s ptt=%s",
            _ready_toggles,
            _ready_ptt or "(off)",
        )

        try:
            signal.signal(signal.SIGINT, lambda s, f: self.shutdown())
            signal.signal(signal.SIGTERM, lambda s, f: self.shutdown())
        except Exception:
            pass

        try:
            next_housekeeping = time.monotonic() + 30.0
            next_gc_collect = time.monotonic() + 5.0
            while self._running:
                if (
                    getattr(self, "_floating_visible", False)
                    or getattr(self, "_settings_dialog", None)
                    or self._pairing_ui_active()
                ):
                    loop_sleep = 0.05
                elif self._pairing_mode_is_enabled():
                    loop_sleep = 0.25
                else:
                    loop_sleep = 0.5
                time.sleep(loop_sleep)

                # Process queued tkinter dialogs (must run on main thread)
                self._process_dialog_queue()
                self._flush_tray_menu_hosting_sync()
                self._pump_settings_dialog()
                self._pump_pairing_ui()

                # Pump the floating island's Tk event loop (it has no
                # mainloop() of its own -- without this, its after()
                # updates, clicks and meter never dispatch and the
                # island appears frozen).
                try:
                    controller = getattr(self, "_floating_controller", None)
                    if controller is not None and getattr(
                        self, "_floating_visible", False
                    ):
                        controller.pump_once()
                except Exception:
                    pass

                # Check if auth dialog was requested by background thread
                if self._auth_prompt.check_and_prompt():
                    self._collect_tk_garbage()

                if time.monotonic() >= next_gc_collect:
                    next_gc_collect = time.monotonic() + 5.0
                    self._collect_tk_garbage()

                self._start_recording_monitors()

                # Apply a deferred dictation-language reload once idle.
                self._maybe_apply_pending_language()

                if time.monotonic() >= next_housekeeping:
                    next_housekeeping = time.monotonic() + 30.0
                    self._check_auto_unload()
                    self._refresh_microphones_if_changed()
                    try:
                        if (
                            self._pairing_mode_is_enabled()
                            or self._pairing_ui_active()
                        ):
                            self.tray.update_menu()
                    except Exception:
                        self.logger.debug(
                            "Tray menu refresh for pairing mode failed"
                        )

        except KeyboardInterrupt:
            self.shutdown()
        finally:
            # Tk destruction stays on its creator thread even when Quit came
            # from a pystray callback. No timeout is needed to free the app loop.
            self._close_settings_dialog()
            self._close_pairing_ui()
            self._collect_tk_garbage()

    def shutdown(self) -> None:
        if not self._running:
            return
        self._running = False
        # Set the shutdown event FIRST so any retry threads sleeping
        # via ``_shutdown_event.wait(timeout=delay)`` wake immediately
        # instead of completing their 15s/20s delay after "Shutdown
        # complete" was logged. Previously the retry threads checked
        # ``_running`` AFTER their sleep, so they would wake, observe
        # ``_running=False``, and exit — but only after another 15s of
        # sleeping, during which they could trigger tray state updates
        # against a torn-down pystray icon.
        self._shutdown_event.set()
        preview = getattr(self, "_batch_preview", None)
        if preview is not None:
            preview.close()
        # Fence native work before HTTP joins/teardown; a worker waiting for the
        # model lock must not wake after quit and start a new model load.
        self.transcription.begin_shutdown()
        api_module = sys.modules.get("src.api_server")
        if api_module is not None:
            api_module.shutdown_asr_jobs()
        # Also wake the outbox worker so it exits its poll wait promptly.
        self._outbox_wake.set()
        # Transition the state machine to IDLE under the lock so any
        # concurrent caller that races in while we are tearing down
        # sees the shutdown state and does not try to start a new load.
        with self._load_state_lock:
            self._load_state = LoadState.IDLE
        self.logger.info("Shutting down...")

        # Tear down the floating window first so its close handler
        # doesn't try to call back into a half-torn-down app.
        if self._floating_controller is not None:
            try:
                self._floating_controller.hide()
            except Exception:
                pass
        self._floating_controller = None
        self._floating_visible = False

        # Cancel any pending streaming start and wait briefly for the wait
        # thread to exit before tearing everything else down.
        if self._pending_streaming_start:
            self._pending_streaming_cancel_event.set()
            self._pending_streaming_start = False
        if self._pending_streaming_thread and self._pending_streaming_thread.is_alive():
            self._pending_streaming_thread.join(timeout=2.0)

        # Signal streaming worker to exit before tearing audio down.
        self._streaming_stop_event.set()

        if self.audio.is_recording:
            self.audio.stop()

        # Join streaming worker if it is still running (best-effort).
        if self._streaming_thread and self._streaming_thread.is_alive():
            self._streaming_thread.join(timeout=2.0)

        if self._streaming_finalize_thread and self._streaming_finalize_thread.is_alive():
            self._streaming_finalize_thread.join(timeout=2.0)

        try:
            self.host.stop()
        except Exception:
            self.logger.exception("Failed to stop hosted API server during shutdown")

        self.hotkey.unregister()
        self.transcription.shutdown(unload=False)
        self.tray.stop()

        # Join background threads
        for thread in [self._vad_thread, self._level_thread]:
            if thread and thread.is_alive():
                thread.join(timeout=2.0)

        self.logger.info("Shutdown complete")


def main() -> None:
    # Enable faulthandler before anything else so that any future native
    # crash (e.g. a segfault inside pyarrow's arrow.dll during NeMo model
    # load on Windows) prints a Python-level stack trace to stderr before
    # the process is killed. Without this, native crashes are silent and
    # only show up as Windows Event ID 1000 in the Application log.
    #
    # Under ``pythonw.exe`` (which is how the Start Menu .lnk launches
    # the app), ``sys.stderr`` is None or a closed handle, so a plain
    # ``faulthandler.enable()`` produces no visible output. Redirect to
    # a file in the user's speechrecognition log directory so the dump
    # survives the crash and can be read from
    # %LOCALAPPDATA%\speechrecognition\logs\faulthandler.log.
    import faulthandler

    try:
        faulthandler.enable()
    except Exception:
        # faulthandler.enable() can fail in some embedded Python setups;
        # we never want this to block startup.
        pass

    try:
        import os as _os
        if _os.environ.get("SRS_FAULTHANDLER_FILE", "1") == "1":
            from src.utils.logging import get_log_dir

            try:
                dump_path = get_log_dir() / "faulthandler.log"
                faulthandler_log = open(dump_path, "a", encoding="utf-8")
                faulthandler_log.write(
                    f"\n=== faulthandler started pid={_os.getpid()} ===\n"
                )
                faulthandler_log.flush()
                faulthandler.enable(file=faulthandler_log, all_threads=True)
            except Exception:
                # Never let the crash-dump plumbing block startup.
                pass
    except Exception:
        pass

    # Single-instance guard. A second concurrent process means a second
    # keyboard hook, second microphone stream and second streaming worker
    # -- each transcribing and pasting the same audio (the duplicate-text
    # bug). The named mutex is released automatically by the OS when the
    # holder dies, so even a hard crash cannot leave a stale lock behind.
    try:
        from src.single_instance import acquire as _acquire_single_instance

        _handoff_wait = (
            60.0
            if os.environ.get("SRS_RESTART_HANDOFF") == "1"
            else 0.0
        )
        if not _acquire_single_instance(wait_seconds=_handoff_wait):
            print(
                "VoxNote is already running "
                "(single-instance mutex held by another process).",
                file=sys.stderr,
            )
            return
    except Exception:
        # Never block startup if the guard itself fails (exotic embedded
        # Python, restricted environments, etc.). The run.py .run.lock
        # mechanism is still in place for launcher-based starts.
        pass

    app = None
    try:
        app = Application()
        app.run()
    except Exception:
        # Under pythonw stderr is invisible: a fatal init/runtime error
        # used to kill the process with ZERO diagnostics (observed
        # 2026-08-21 19:56 -- a launch died between faulthandler-enable
        # and the first log line, leaving "why did it crash" unanswerable).
        # Persist the traceback next to the crash dumps, then re-raise.
        import traceback as _tb

        try:
            from src.utils.logging import get_log_dir

            crash_log = get_log_dir() / "startup_error.log"
            with open(crash_log, "a", encoding="utf-8") as fh:
                fh.write(
                    "\n=== fatal error %s ===\n"
                    % time.strftime("%Y-%m-%d %H:%M:%S")
                )
                fh.write(_tb.format_exc())
        except Exception:
            pass
        raise
    finally:
        # A stopped event loop is NOT a dead process: native workers/context
        # teardown may still exist. Hold the guard until OS process exit for a
        # real shutdown, avoiding a successor loading another GPU model early.
        try:
            from src.single_instance import release as _release_single_instance

            shutdown_event = getattr(app, "_shutdown_event", None)
            if shutdown_event is None or shutdown_event.is_set() is not True:
                _release_single_instance()
        except Exception:
            pass


if __name__ == "__main__":
    main()
