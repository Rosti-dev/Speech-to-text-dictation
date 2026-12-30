"""System tray icon and context menu using pystray."""

import logging
import os
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pystray
from PIL import Image, ImageDraw

from src.output.history import HistoryManager, StreamingHistoryManager
from src.utils.logging import get_log_dir

logger = logging.getLogger(__name__)


def _streaming_flag_path() -> Path:
    """Path of the persisted streaming-mode flag file.

    Windows keeps the historical location
    ``%LOCALAPPDATA%\\speechrecognition\\.selected_streaming`` (which is
    ``get_log_dir().parent / ".selected_streaming"``).  On macOS/Linux the
    same ``get_log_dir().parent`` based location is used instead of the old
    relative-to-cwd path.
    """
    log_dir = Path(get_log_dir())
    return log_dir.parent / ".selected_streaming"


def _logs_open(log_dir: Any) -> None:
    """Open the log directory in the platform's file manager."""
    target = str(log_dir)
    if sys.platform == "win32":
        os.startfile(target)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", target])
    else:
        subprocess.Popen(["xdg-open", target])


def _create_circle_icon(color: str, size: int = 64) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    margin = 4
    draw.ellipse([margin, margin, size - margin, size - margin], fill=color)
    return img


# Voice-meter overlay buckets. The tray repaint only happens when the
# bucket changes, so feeding live audio level at 10 Hz costs ~zero
# repaints while silent and a handful per second while speaking.
_METER_BUCKETS = 5


def _create_meter_icon(color: str, fraction: float, size: int = 64) -> Image.Image:
    """Base state circle plus a white level arc (0.0-1.0 of the ring)."""
    img = _create_circle_icon(color, size)
    fraction = max(0.0, min(1.0, fraction))
    if fraction <= 0.0:
        return img
    draw = ImageDraw.Draw(img)
    margin = 4
    draw.arc(
        [margin, margin, size - margin, size - margin],
        start=-90,
        end=-90 + 360.0 * fraction,
        fill="white",
        width=4,
    )
    return img


# Tray icon palette.
#
# Design rules:
#   - Color family encodes the MODE (server vs client vs local vs idle).
#   - Pulse encodes ACTIVITY (two things at once, or a streaming / triggered
#     state). Static colors mean idle / steady-state.
#   - Each non-pulsing color has a unique hue so a glance at the tray
#     tells the user which mode they are in.
#
# Modes:
#   gray         = nothing loaded (idle)
#   amber        = loading (work in progress, attention needed)
#   cyan         = local model loaded, ready to record
#   green        = active local: recording, streaming (pulses)
#   purple       = processing / transcribing
#   orange       = hosting a server (pulses when a client is actively using it)
#   green        = connected as a client to a remote host (idle)
#   light-blue   = client trying to connect (pulses)
#   red          = error
STATE_COLORS = {
    "idle": "#6B7280",          # cool gray
    "loading": "#F59E0B",       # amber
    "loading_error": "#EF4444", # red (pulses to amber - see LOADING_ERROR_PULSE)
    "ready": "#06B6D4",         # cyan
    "listening": "#22C55E",     # vivid green
    "processing": "#A855F7",    # purple
    "streaming": "#22C55E",     # green (pulses - see STREAMING_PULSE)
    "api_hosting": "#F97316",   # orange
    "hosting_active": "#F97316",  # orange (pulses - see HOSTING_ACTIVE_PULSE)
    "api_ready": "#22C55E",     # green (connected to host, idle)
    "api_listening": "#16A34A",  # deep green (pulses - see API_LISTENING_PULSE)
    "client_connecting": "#60A5FA",  # light blue (pulses - see CLIENT_CONNECTING_PULSE)
    # When the client is paired to a host whose own model is still
    # loading, the client itself has no work to do -- nothing is
    # failing, nothing is in progress. The amber ``loading`` colour
    # would suggest this client is loading a local model, which it
    # isn't. A static gray matches the visual semantics of ``idle``
    # ("nothing happening here yet") while the tooltip clarifies what
    # is actually happening on the host. The user asked for this
    # distinction explicitly: "show better if a model is not loaded
    # yet on the host. maybe gray icon?".
    "host_loading": "#6B7280",  # cool gray (static; no pulse)
    # Client retried the host and FAILED (unreachable / refused / timed
    # out). Solid red -- the user explicitly asked for an unmistakable
    # "not going good" signal instead of the ambiguous gray-red-blue
    # connecting cycle that read as "still fine" from a distance.
    "client_disconnected": "#EF4444",  # solid red (static; no pulse)
    "error": "#EF4444",         # red
}

# Pulse palettes: list of hex colors to cycle between for states that need
# to convey "actively doing something". Order does not matter; the index
# advances on every tick. Two shades are enough; using two clearly
# distinguishable shades is what makes the pulse obvious at-a-glance.
STREAMING_PULSE = ["#16A34A", "#86EFAC"]        # dark green ↔ light green
HOSTING_ACTIVE_PULSE = ["#EA580C", "#FCD34D"]   # orange ↔ amber
# Client trying to reach the host. The previous two-shade light-blue
# pulse changed colors 4x a second and looked like the tray was
# "spasming" or duplicating next to the other tray icons; the three
# colors below cycle once every ~3 seconds so the visual change is
# obvious without being frantic. Gray = "no host signal yet",
# red = "host responded with an error", blue = "host is reachable".
CLIENT_CONNECTING_PULSE = ["#6B7280", "#EF4444", "#3B82F6"]  # gray → red → blue
# Tick interval for the slow client_connecting pulse. The default 0.5s
# tick used by the other palettes is too fast for a 3-color cycle --
# it would oscillate visibly ~6x/s. 1.0s keeps each color on screen
# long enough to read.
CLIENT_CONNECTING_TICK_SECONDS = 1.0
# Client connected to a host and actively recording/streaming through it.
# Green-pulsing (same family as local "listening"/"streaming") so the
# tray reads consistently: green = recording, whether local or via host.
# The tooltip ("Recording via host...") still clarifies the audio is
# leaving this device for a remote model.
API_LISTENING_PULSE = ["#16A34A", "#86EFAC"]     # deep green ↔ light green
# Loading+recent error: solid red pulses to amber so the user sees BOTH
# that the model is still loading AND that a recent error happened. Using
# two colors instead of solid red disambiguates "loading with error"
# from a hard-failed "error" state where the loading has stopped.
LOADING_ERROR_PULSE = ["#EF4444", "#F59E0B"]    # red ↔ amber
# Generic loading pulse. Previously amber ↔ light amber at a calm 0.8s,
# which several users read as a static icon ("looks like idling").
# Now amber ↔ burnt orange at 0.5s: same amber family (so it still
# reads as "loading" rather than "recording" or "hosting"), but the
# contrast and cadence make progress unmistakable at a glance.
LOADING_PULSE = ["#F59E0B", "#EA580C"]          # amber ↔ burnt orange
# Tick interval for the loading pulse.
LOADING_TICK_SECONDS = 0.5
# Host-model-waiting pulse. ``host_loading`` used to be a static gray
# identical to ``idle`` gray, so "waiting for the host model" was
# visually indistinguishable from "doing nothing". A slow gray ↔
# light-slate breathe keeps the calm semantics while proving alive.
HOST_LOADING_PULSE = ["#6B7280", "#9CA3AF"]    # gray ↔ light slate
HOST_LOADING_TICK_SECONDS = 1.0

# Convenience: state -> pulse palette (None = no pulse).
STATE_PULSE = {
    "streaming": STREAMING_PULSE,
    "hosting_active": HOSTING_ACTIVE_PULSE,
    "client_connecting": CLIENT_CONNECTING_PULSE,
    "api_listening": API_LISTENING_PULSE,
    "loading_error": LOADING_ERROR_PULSE,
    "loading": LOADING_PULSE,
    "host_loading": HOST_LOADING_PULSE,
}

# Per-state tick override. Default is 0.5s; client_connecting wants a
# slower cycle so the rotation stays calm instead of frantic at the
# user's eye, and host_loading breathes slowly to stay distinct from
# the static idle gray.
STATE_PULSE_TICK_SECONDS = {
    "client_connecting": CLIENT_CONNECTING_TICK_SECONDS,
    "loading": LOADING_TICK_SECONDS,
    "host_loading": HOST_LOADING_TICK_SECONDS,
}

# Friendly labels used in the tooltip.
STATE_LABELS = {
    "idle": "Idle",
    "loading": "Loading model (waiting...)",
    "loading_error": "Loading model (recent error)",
    "ready": "Ready",
    "listening": "Recording...",
    "processing": "Transcribing...",
    "streaming": "Streaming...",
    "api_hosting": "Hosting",
    "hosting_active": "Hosting (active)",
    "api_ready": "Connected to host",
    "api_listening": "Recording via host...",
    "client_connecting": "Connecting to host...",
    # Client retried the host and failed; retrying every 15s in the
    # background. Hover shows the underlying error (refused/timeout).
    "client_disconnected": "Host unreachable - retrying...",
    # Shown on the client when paired to a host whose model isn't loaded yet.
    # Distinct from the client's own ``loading`` (which would be misleading
    # -- this client isn't loading anything; the host is).
    "host_loading": "Host model loading...",
    "error": "Error",
}


class SystemTray:
    def __init__(
        self,
        history: HistoryManager,
        streaming_history: Optional[StreamingHistoryManager] = None,
        model_name: str = "",
        model_labels: Optional[Dict[str, str]] = None,
        on_start_recording: Optional[Callable[[], None]] = None,
        on_stop_recording: Optional[Callable[[], None]] = None,
        on_abort_recording: Optional[Callable[[], None]] = None,
        can_abort_recording: Optional[Callable[[], bool]] = None,
        on_unload_model: Optional[Callable[[], None]] = None,
        is_model_loaded: Optional[Callable[[], bool]] = None,
        is_model_loading: Optional[Callable[[], bool]] = None,
        on_toggle_recording: Optional[Callable[[], None]] = None,
        on_select_mic: Optional[Callable[[int], None]] = None,
        on_select_model: Optional[Callable[[str], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
        on_select_cohere_lang: Optional[Callable[[str], None]] = None,
        get_cohere_lang: Optional[Callable[[], str]] = None,
        cohere_languages: Optional[Dict[str, str]] = None,
        on_set_hf_token: Optional[Callable[[], None]] = None,
        has_hf_token: Optional[Callable[[], bool]] = None,
        on_set_hotkey: Optional[Callable[[], None]] = None,
        on_set_ptt_hotkey: Optional[Callable[[], None]] = None,
        get_ptt_hotkey: Optional[Callable[[], str]] = None,
        on_toggle_streaming: Optional[Callable[[], None]] = None,
        can_toggle_streaming: Optional[Callable[[], bool]] = None,
        on_toggle_api_hosting: Optional[Callable[[], None]] = None,
        is_api_hosting_enabled: Optional[Callable[[], bool]] = None,
        get_api_endpoint: Optional[Callable[[], str]] = None,
        on_set_api_endpoint: Optional[Callable[[], None]] = None,
        get_api_endpoint_target: Optional[Callable[[], str]] = None,
        on_pair_new_device: Optional[Callable[[], None]] = None,
        on_manage_paired_devices: Optional[Callable[[], None]] = None,
        get_pairing_mode: Optional[Callable[[], Dict[str, Any]]] = None,
        on_enable_pairing_mode: Optional[Callable[[Optional[int]], None]] = None,
        on_disable_pairing_mode: Optional[Callable[[], None]] = None,
        on_set_pairing_allow_owner: Optional[Callable[[bool], None]] = None,
        on_pair_with_host: Optional[Callable[[], None]] = None,
        is_paired_with_host: Optional[Callable[[], bool]] = None,
        on_disconnect_from_host: Optional[Callable[[], None]] = None,
        on_toggle_remote_client_output: Optional[Callable[[], None]] = None,
        is_remote_client_output_host_enabled: Optional[Callable[[], bool]] = None,
        get_api_host_bind_options: Optional[Callable[[], List[str]]] = None,
        get_api_host_bind: Optional[Callable[[], str]] = None,
        on_select_api_host_bind: Optional[Callable[[str], None]] = None,
        # Settings submenu (user prefs, autoupdate, mic, etc.)
        on_open_settings: Optional[Callable[[], None]] = None,
        get_autoupdate_enabled: Optional[Callable[[], bool]] = None,
        on_toggle_autoupdate: Optional[Callable[[], None]] = None,
        get_autoupdate_last_check: Optional[Callable[[], Optional[str]]] = None,
        get_autoupdate_last_update: Optional[Callable[[], Optional[str]]] = None,
        get_autoupdate_last_applied: Optional[Callable[[], Optional[str]]] = None,
        on_check_for_updates_now: Optional[Callable[[], None]] = None,
        on_toggle_load_on_startup: Optional[Callable[[], None]] = None,
        get_load_model_on_startup: Optional[Callable[[], bool]] = None,
        get_show_level_meter: Optional[Callable[[], bool]] = None,
        on_toggle_level_meter: Optional[Callable[[], None]] = None,
        on_reset_preferences: Optional[Callable[[], None]] = None,
        on_show_floating: Optional[Callable[[], None]] = None,
        is_floating_visible: Optional[Callable[[], bool]] = None,
        on_transcribe_file: Optional[Callable[[], None]] = None,
        on_resend_pending: Optional[Callable[[], None]] = None,
        get_pending_count: Optional[Callable[[], int]] = None,
        on_restart_to_update: Optional[Callable[[], None]] = None,
        get_restart_update_label: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self._history = history
        self._streaming_history = streaming_history
        self._model_name = model_name
        self._model_labels = model_labels or {}
        self._on_start_recording = on_start_recording
        self._on_stop_recording = on_stop_recording
        self._on_abort_recording = on_abort_recording
        self._can_abort_recording = can_abort_recording
        self._on_unload_model = on_unload_model
        self._is_model_loaded_callback = is_model_loaded
        self._is_model_loading_callback = is_model_loading
        self._on_toggle_recording = on_toggle_recording
        self._on_select_mic = on_select_mic
        self._on_select_model = on_select_model
        self._on_quit = on_quit
        self._on_select_cohere_lang = on_select_cohere_lang
        self._get_cohere_lang = get_cohere_lang
        self._cohere_languages = cohere_languages or {}
        self._on_set_hf_token = on_set_hf_token
        self._has_hf_token = has_hf_token
        self._on_hotkey = on_set_hotkey
        self._on_set_ptt_hotkey = on_set_ptt_hotkey
        self._get_ptt_hotkey = get_ptt_hotkey
        self._on_toggle_streaming = on_toggle_streaming
        self._can_toggle_streaming = can_toggle_streaming
        self._on_toggle_api_hosting = on_toggle_api_hosting
        self._is_api_hosting_enabled = is_api_hosting_enabled
        self._get_api_endpoint = get_api_endpoint
        self._on_set_api_endpoint = on_set_api_endpoint
        self._get_api_endpoint_target = get_api_endpoint_target
        self._on_pair_new_device = on_pair_new_device
        self._on_manage_paired_devices = on_manage_paired_devices
        self._get_pairing_mode = get_pairing_mode
        self._on_enable_pairing_mode = on_enable_pairing_mode
        self._on_disable_pairing_mode = on_disable_pairing_mode
        self._on_set_pairing_allow_owner = on_set_pairing_allow_owner
        self._on_pair_with_host = on_pair_with_host
        self._is_paired_with_host = is_paired_with_host
        self._on_disconnect_from_host = on_disconnect_from_host
        self._on_toggle_remote_client_output = on_toggle_remote_client_output
        self._remote_client_output_host_enabled_callback: Optional[Callable[[], bool]] = (
            is_remote_client_output_host_enabled
        )
        self._get_api_host_bind_options = get_api_host_bind_options
        self._get_api_host_bind = get_api_host_bind
        self._on_select_api_host_bind = on_select_api_host_bind
        # Settings submenu callbacks
        self._on_open_settings = on_open_settings
        self._get_autoupdate_enabled = get_autoupdate_enabled
        self._on_toggle_autoupdate = on_toggle_autoupdate
        self._get_autoupdate_last_check = get_autoupdate_last_check
        self._get_autoupdate_last_update = get_autoupdate_last_update
        self._get_autoupdate_last_applied = get_autoupdate_last_applied
        self._on_check_for_updates_now = on_check_for_updates_now
        self._on_toggle_load_on_startup = on_toggle_load_on_startup
        self._get_load_model_on_startup = get_load_model_on_startup
        self._get_show_level_meter = get_show_level_meter
        self._on_toggle_level_meter = on_toggle_level_meter
        self._on_reset_preferences = on_reset_preferences
        self._on_show_floating = on_show_floating
        self._is_floating_visible = is_floating_visible
        self._on_transcribe_file = on_transcribe_file
        self._on_resend_pending = on_resend_pending
        self._get_pending_count = get_pending_count
        self._on_restart_to_update = on_restart_to_update
        self._get_restart_update_label = get_restart_update_label
        self._icon: Any = None
        self._state = "idle"
        # Most recent error context, surfaced in the tray tooltip so a
        # hover tells the user *why* the tray is in ``client_connecting``
        # (e.g. "Connection refused", "Timeout", "Name or service not
        # known").  Reset to None the next time the tray transitions to
        # a healthy state.
        self._state_error: Optional[str] = None
        self._thread: Optional[threading.Thread] = None
        self._last_text: str = ""
        self._current_mic_id: int = -1
        self._mics: List[Tuple[int, str]] = []
        self._streaming = False
        self._streaming_pulse_index = 0
        self._streaming_timer: Optional[threading.Timer] = None
        self._saved_state: Optional[str] = None  # Save state before streaming

        # Generic pulse for any state registered in STATE_PULSE (e.g.
        # client_connecting).  Streaming owns its own pipeline so it
        # never reaches here.
        self._generic_pulse_state: Optional[str] = None
        self._generic_pulse_palette: list = []
        self._generic_pulse_index: int = 0
        self._generic_pulse_timer: Optional[threading.Timer] = None

        # Serialize all writes to the pystray Icon handle.  Without this,
        # two threads calling ``set_state`` at the same moment -- e.g.
        # the main thread reporting "loading" and the model-load worker
        # reporting "ready" within microseconds -- both end up doing
        # ``self._icon.icon = ...`` simultaneously, which on Windows
        # corrupts the GDI handle and produces WinError 1402 (invalid
        # cursor/icon handle).  Holding this lock for the duration of
        # the icon update ensures only one thread is touching the
        # handle at a time.
        self._icon_lock: threading.Lock = threading.Lock()

        # Load streaming mode from persisted state
        self._streaming_mode = False
        streaming_file = self._streaming_flag_path()
        try:
            if os.path.exists(streaming_file):
                with open(streaming_file, "r") as f:
                    self._streaming_mode = f.read().strip() == "1"
        except Exception:
            pass

    def set_state(self, state: str, *, error: Optional[str] = None) -> None:
        # Serialize every write to the pystray Icon handle.  Without the
        # lock, two threads calling set_state at the same moment (e.g.
        # the main thread reporting "loading" while the model-load
        # worker reports "ready" or "error") both write to the GDI
        # handle at the same time, which on Windows produces
        # WinError 1402 (invalid cursor/icon handle) -- and historically
        # the recovery path then recreated the icon in a tight loop,
        # leaving several icons stacked in the notification area.
        #
        # Defensive: tests construct SystemTray via __new__ and skip
        # __init__, so ``_icon_lock`` may not exist. ``getattr`` with
        # a fallback Lock keeps the test paths working without
        # forcing every test to know about the lock.
        lock = getattr(self, "_icon_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._icon_lock = lock
        with lock:
            self._set_state_locked(state, error=error)

    def _set_state_locked(self, state: str, *, error: Optional[str]) -> None:
        self._state = state
        # A state change invalidates the meter overlay: the next
        # set_meter_level call repaints from the new base colour.
        self._meter_bucket = None
        # Stash the error so a later pulse-frame re-render still shows it
        # (we re-paint the icon from ``_update_generic_pulse`` but do not
        # re-touch the tooltip there -- ``set_state`` is the one place
        # that owns the ``self._icon.title`` write for normal states).
        if error is not None:
            self._state_error = str(error).strip() or None
        elif state != "client_connecting":
            # Leaving the connecting state for anything healthy: forget
            # the stale error so the next hover shows the clean label.
            self._state_error = None
        if self._icon:
            try:
                color = STATE_COLORS.get(state, "#606060")
                self._paint_state_icon_locked(color)
                # STATE_LABELS is the single source of truth for tooltips;
                # fall back to title-case so unknown states still render.
                label = STATE_LABELS.get(state, state.replace("_", " ").capitalize())
                tooltip = f"VoxNote - {label}"
                if state in ("client_connecting", "client_disconnected") and self._state_error:
                    tooltip += f"\n{self._state_error}"
                applied = self._update_applied_label_now()
                if applied:
                    tooltip += f"\nLast update applied: {applied}"
                self._icon.title = tooltip
            except OSError as e:
                # WinError 1402 (invalid cursor handle) occurs when pystray's
                # GDI handle has gone stale.  Earlier versions of this code
                # recreated the icon by calling ``pystray.Icon(...).run_detached()``
                # again, but pystray's ``stop()`` is asynchronous (it posts
                # ``WM_STOP`` and waits for the message loop's ``finally`` to
                # send ``NIM_DELETE``) so the "old" icon stays visible while
                # the new one is registered.  With rapid-fire 1402 events
                # during model loading this stacked 3+ icons in the
                # notification area, none of which would ever disappear.
                #
                # Instead: log the failure, leave the existing icon in place
                # (the user still sees *something*), and let the next state
                # change retry.  pystray itself listens for Explorer's
                # ``TaskbarCreated`` broadcast and re-shows the icon if the
                # shell goes through a restart, so the icon recovers
                # naturally once Windows catches up.
                if getattr(e, "winerror", None) == 1402:
                    logger.warning(
                        "Stale icon handle (WinError 1402); "
                        "skipping icon update, will retry on next state change"
                    )
                else:
                    logger.exception("Failed to update tray icon")
            except Exception:
                logger.exception("Failed to update tray icon")

        # Drive pulse animation for any state with a registered palette.
        # The streaming pulse is owned by set_streaming_icon() and must not
        # be clobbered here; anything else in STATE_PULSE gets its own timer.
        if state == "streaming":
            # Streaming already manages its own pulse; nothing to do.
            self._stop_generic_pulse()
        elif state in STATE_PULSE:
            self._start_generic_pulse(state, STATE_PULSE[state])
        else:
            self._stop_generic_pulse()

    # Recording states whose icon may carry the live voice-meter overlay.
    _METER_STATES = frozenset({"listening", "api_listening", "streaming"})

    def set_meter_level(self, level: float) -> None:
        """Overlay live input level on the tray icon (0.0-1.0).

        Bucketed to ``_METER_BUCKETS`` steps and repainted ONLY when the
        bucket changes and only while a recording state is active -- so
        a 10 Hz level feed costs ~zero repaints while silent. Uses the
        same icon lock as ``set_state`` (WinError 1402-safe). States
        with an active pulse timer skip the immediate repaint: the next
        tick (<=0.5s) paints base+meter via ``_paint_state_icon_locked``.
        """
        try:
            level = max(0.0, min(1.0, float(level)))
        except (TypeError, ValueError):
            return
        state = getattr(self, "_state", None)
        if state not in self._METER_STATES:
            return
        bucket = min(_METER_BUCKETS - 1, int(level * _METER_BUCKETS))
        if getattr(self, "_meter_bucket", None) == bucket:
            return
        self._meter_bucket = bucket
        lock = getattr(self, "_icon_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._icon_lock = lock
        with lock:
            icon = getattr(self, "_icon", None)
            if icon is None:
                return
            if self._pulse_drives_repaint(state):
                return
            try:
                base = STATE_COLORS.get(state, "#606060")
                self._paint_state_icon_locked(base)
            except OSError as e:
                if getattr(e, "winerror", None) == 1402:
                    logger.warning(
                        "Stale icon handle in meter overlay; "
                        "skipping until next state change"
                    )
                else:
                    logger.exception("Failed to update tray meter icon")
            except Exception:
                logger.exception("Failed to update tray meter icon")

    def _paint_state_icon_locked(self, color: str) -> None:
        """Paint the icon, overlaying the voice-meter bucket if relevant.

        Must be called with ``_icon_lock`` held. Centralizes painting so
        the three repaint sites (state change, generic pulse tick,
        streaming pulse tick) never fight over the icon.
        """
        bucket = getattr(self, "_meter_bucket", None)
        if bucket is not None and getattr(self, "_state", None) in self._METER_STATES:
            self._icon.icon = _create_meter_icon(
                color, bucket / max(1, _METER_BUCKETS - 1)
            )
        else:
            self._icon.icon = _create_circle_icon(color)

    def _pulse_drives_repaint(self, state: str) -> bool:
        """True if a pulse timer will repaint this state within ~0.5s."""
        if state == "streaming" and bool(getattr(self, "_streaming", False)):
            timer = getattr(self, "_streaming_timer", None)
            return timer is not None and timer.is_alive()
        if getattr(self, "_generic_pulse_state", None) == state:
            timer = getattr(self, "_generic_pulse_timer", None)
            return timer is not None and timer.is_alive()
        return False

    def set_streaming_icon(self, streaming: bool) -> None:
        """Set streaming mode on/off. When on, shows pulsing green icon."""
        self._streaming = streaming
        if not self._icon:
            return

        if streaming:
            # Save current state to restore when streaming stops
            self._saved_state = self._state
            self._start_streaming_pulse()
        else:
            self._stop_streaming_pulse()
            # Restore to saved state or default to ready/idle
            restore_state = self._saved_state if self._saved_state else "ready"
            self.set_state(restore_state)
            self._saved_state = None

    def _start_streaming_pulse(self) -> None:
        """Start the streaming pulse animation.

        Note: this method does NOT render the first pulse frame. The
        first frame is scheduled via the Timer below; ``set_state``
        (or whoever set ``_streaming = True``) is responsible for
        writing the base color first. This split avoids a deadlock
        with ``_icon_lock`` -- the lock is acquired by the pulse
        timer on each tick, never by the caller of ``_start_*``.
        """
        self._streaming_pulse_index = 0
        self._streaming_timer = threading.Timer(0.5, self._update_streaming_icon)
        self._streaming_timer.daemon = True
        self._streaming_timer.start()

    def _update_streaming_icon(self) -> None:
        """Update streaming icon to next pulse color."""
        if not self._streaming or not self._icon:
            return
        # Acquire the icon lock so we never race with ``set_state``.
        lock = getattr(self, "_icon_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._icon_lock = lock
        with lock:
            self._update_streaming_icon_locked()

    def _update_streaming_icon_locked(self) -> None:
        """Locked body of _update_streaming_icon. Caller owns _icon_lock."""
        try:
            color = STREAMING_PULSE[self._streaming_pulse_index]
            self._paint_state_icon_locked(color)
            self._icon.title = "VoxNote - Streaming..."
            # Alternate color index
            self._streaming_pulse_index = (self._streaming_pulse_index + 1) % len(STREAMING_PULSE)
            # Schedule next update
            self._streaming_timer = threading.Timer(0.5, self._update_streaming_icon)
            self._streaming_timer.daemon = True
            self._streaming_timer.start()
        except OSError as e:
            # WinError 1402 (invalid cursor handle) can fire if the icon's
            # underlying GDI handle has gone stale.  We do NOT recreate
            # the icon from here -- recreating it re-triggers 1402 and
            # causes the tray icon to flicker in a tight loop, which
            # confuses the Windows shell and freezes the system tray.
            # Instead we log the error and stop the pulse; the user can
            # quit and relaunch the app if they want a working icon.
            if getattr(e, "winerror", None) == 1402:
                logger.warning(
                    "Stale icon handle in streaming pulse; "
                    "stopping pulse to avoid feedback loop"
                )
                self._streaming_timer = None
            else:
                logger.exception("Failed to update streaming icon")
        except Exception:
            logger.exception("Failed to update streaming icon")

    def _stop_streaming_pulse(self) -> None:
        """Stop the streaming pulse animation and clean up."""
        if self._streaming_timer:
            self._streaming_timer.cancel()
            self._streaming_timer = None
        self._streaming_pulse_index = 0

    # ----------------- generic pulse (any state in STATE_PULSE) -----------------

    def _start_generic_pulse(self, state: str, palette: list) -> None:
        """Pulse the tray icon by cycling colors from ``palette``.

        Used by states other than ``streaming`` (which has its own pipeline
        so streaming-mode bookkeeping is not disturbed). The streaming
        state is filtered out in :meth:`set_state`.

        Note: this method does NOT render the first pulse frame. The
        first frame is scheduled via the Timer below; ``set_state``
        already wrote the state's base color into the icon before
        calling us, so the user sees the right color immediately and
        the pulse animation begins ``tick`` seconds later. This split
        avoids a deadlock with ``_icon_lock`` -- ``_set_state_locked``
        holds the lock for the base-color write, and the pulse timer
        acquires the lock independently on each tick.
        """
        # Cancel any prior generic pulse before starting a new one.
        self._stop_generic_pulse()
        self._generic_pulse_state = state
        self._generic_pulse_palette = list(palette)
        self._generic_pulse_index = 0
        tick = STATE_PULSE_TICK_SECONDS.get(state, 0.5)
        self._generic_pulse_timer = threading.Timer(
            tick, self._update_generic_pulse
        )
        self._generic_pulse_timer.daemon = True
        self._generic_pulse_timer.start()

    def _update_generic_pulse(self) -> None:
        if not self._icon:
            return
        # Acquire the icon lock so we never race with ``set_state`` --
        # otherwise a pulse tick firing at the same moment as a state
        # transition would have both threads writing to the GDI handle
        # at once and immediately producing WinError 1402.
        lock = getattr(self, "_icon_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._icon_lock = lock
        with lock:
            self._update_generic_pulse_locked()

    def _update_generic_pulse_locked(self) -> None:
        # If state changed under us, the new call to set_state() will
        # either restart us or stop us.
        if self._state != self._generic_pulse_state:
            self._generic_pulse_timer = None
            return
        palette = self._generic_pulse_palette
        if not palette:
            self._generic_pulse_timer = None
            return
        try:
            color = palette[self._generic_pulse_index]
            self._paint_state_icon_locked(color)
            self._generic_pulse_index = (self._generic_pulse_index + 1) % len(palette)
            # Per-state tick override (e.g. ``client_connecting`` is
            # intentionally slow so the three-color cycle stays calm
            # and does not look like a spasm next to neighboring
            # tray icons).
            tick = STATE_PULSE_TICK_SECONDS.get(
                self._generic_pulse_state, 0.5
            )
            self._generic_pulse_timer = threading.Timer(
                tick, self._update_generic_pulse
            )
            self._generic_pulse_timer.daemon = True
            self._generic_pulse_timer.start()
        except OSError as e:
            # WinError 1402: stale GDI handle.  In the previous
            # implementation this triggered a full icon recreate,
            # which stacked icons in the notification area.  The
            # current policy is to leave the existing icon in place
            # and stop the pulse; pystray's ``_on_taskbarcreated``
            # handler will re-show the icon after an Explorer
            # restart, which is the only legitimate way out of a
            # permanently stale handle.
            if getattr(e, "winerror", None) == 1402:
                logger.warning(
                    "Stale icon handle in generic pulse; "
                    "stopping pulse until next state change"
                )
                self._generic_pulse_timer = None
                self._generic_pulse_palette = []
            else:
                logger.exception("Failed to update generic pulse icon")
        except Exception:
            logger.exception("Failed to update generic pulse icon")

    def _stop_generic_pulse(self) -> None:
        # Defensive against __new__-based tests that skip __init__.
        if getattr(self, "_generic_pulse_timer", None) is not None:
            try:
                self._generic_pulse_timer.cancel()
            except Exception:
                pass
            self._generic_pulse_timer = None
        self._generic_pulse_index = 0
        self._generic_pulse_palette = []

    def set_model_ready(self, model_name: str) -> None:
        self._model_name = model_name
        if self._state == "idle":
            self.set_state("ready")

    def set_model_name(self, model_name: str) -> None:
        self._model_name = model_name

    def set_last_text(self, text: str) -> None:
        self._last_text = text

    def set_microphones(
        self, mics: List[Tuple[int, str]], current_id: int = -1
    ) -> None:
        self._mics = mics
        self._current_mic_id = current_id

    def _build_menu(self) -> pystray.Menu:
        items = []

        # Default action (activates on left-click on Windows)
        if self._state == "listening":
            items.append(
                pystray.MenuItem(
                    "Stop Recording",
                    self._menu_stop_recording,
                    default=True,
                )
            )
        elif self._state in ("client_connecting", "host_loading"):
            # The default action is intentionally NOT "Start Recording":
            # audio cannot be transcribed while the host is unreachable
            # or still warming up, and a hotkey press in this state
            # queues the request until the host model is ready. Show
            # the reason instead of a misleadingly-enabled default.
            menu_label = (
                "Host model loading..."
                if self._state == "host_loading"
                else "Connecting to host..."
            )
            items.append(
                pystray.MenuItem(menu_label, None, enabled=False, default=True)
            )
        elif self._state not in ("processing",):
            items.append(
                pystray.MenuItem(
                    "Start Recording",
                    self._menu_toggle_recording,
                    default=True,
                )
            )

        if self._state == "listening":
            items.append(pystray.MenuItem("Stop Recording", self._menu_stop_recording))
        elif self._state == "processing":
            items.append(pystray.MenuItem("Transcribing...", None, enabled=False))
        elif self._state in ("client_connecting", "host_loading"):
            menu_label = (
                "Host model loading..."
                if self._state == "host_loading"
                else "Connecting to host..."
            )
            items.append(
                pystray.MenuItem(menu_label, None, enabled=False)
            )
        elif self._state == "loading":
            items.append(
                pystray.MenuItem(
                    "Start Recording (model loading)", self._menu_start_recording
                )
            )
        elif self._state in ("ready", "error"):
            items.append(
                pystray.MenuItem("Start Recording", self._menu_start_recording)
            )
        else:
            items.append(pystray.MenuItem("Waiting...", None, enabled=False))

        # Abort is a destructive sibling of Stop: it stops capture and
        # throws the buffered audio away instead of transcribing it.
        # Kept visible (but disabled) outside a recording so the action
        # is discoverable rather than appearing only mid-dictation.
        if getattr(self, "_on_abort_recording", None):
            abort_enabled = self._state == "listening"
            try:
                can_abort = getattr(self, "_can_abort_recording", None)
                if can_abort is not None:
                    abort_enabled = bool(can_abort())
            except Exception:
                abort_enabled = self._state == "listening"
            items.append(
                pystray.MenuItem(
                    "Abort Recording (discard, no transcription)",
                    self._menu_abort_recording,
                    enabled=abort_enabled,
                )
            )

        # A silently pulled update awaits a restart: surface it as a
        # top-level action so the user applies it at a safe moment
        # instead of hunting through Settings.
        restart_label = self._restart_update_label()
        if restart_label and getattr(self, "_on_restart_to_update", None):
            items.append(
                pystray.MenuItem(
                    f"Restart to apply update ({restart_label})",
                    self._menu_restart_to_update,
                )
            )

        history_entries = self._history.get_recent(len(self._history))
        if history_entries:
            count = len(history_entries)
            preview_entry = history_entries[-1].text
            display = preview_entry[:80]
            if len(preview_entry) > 80:
                display += "..."
            display = display.replace("\n", " ")
            # Two separate actions: the latest transcript alone, and the
            # whole history. They used to share one handler that always
            # dumped everything, so "Copy Last" pasted far more than the
            # user asked for.
            items.append(
                pystray.MenuItem(
                    f'Copy Last: "{display}"', self._copy_last
                )
            )
            items.append(
                pystray.MenuItem(
                    f"Copy History ({count})", self._copy_history_all
                )
            )
        elif self._last_text:
            display = self._last_text[:80]
            if len(self._last_text) > 80:
                display += "..."
            display = display.replace("\n", " ")
            items.append(pystray.MenuItem(f'Copy Last: "{display}"', self._copy_last))

        # Offline outbox: dictation recovered from a previous run that
        # has not been delivered yet (host was unreachable at the time).
        pending_count = self._pending_dictation_count()
        if pending_count > 0 and getattr(self, "_on_resend_pending", None) is not None:
            items.append(
                pystray.MenuItem(
                    f"Resend pending dictation ({pending_count})",
                    self._menu_resend_pending,
                )
            )

        items.append(pystray.Menu.SEPARATOR)

        # Model submenu
        if self._model_labels:
            model_items = []
            for key, label in self._model_labels.items():
                check = "✓ " if key == self._model_name else "  "
                model_items.append(
                    pystray.MenuItem(
                        f"{check}{label}",
                        self._make_model_callback(key),
                    )
                )
            items.append(pystray.MenuItem("Model", pystray.Menu(*model_items)))

        # Free the model's RAM/VRAM on demand without changing the
        # selected model. The next dictation/API request lazily reloads
        # it through the normal path, so this is purely "unload now,
        # keep my choice".
        if getattr(self, "_on_unload_model", None):
            model_loaded = False
            model_loading = False
            try:
                loaded_cb = getattr(self, "_is_model_loaded_callback", None)
                loading_cb = getattr(self, "_is_model_loading_callback", None)
                if loaded_cb is not None:
                    model_loaded = bool(loaded_cb())
                if loading_cb is not None:
                    model_loading = bool(loading_cb())
            except Exception:
                model_loaded = False
                model_loading = False
            busy = self._state in (
                "listening",
                "api_listening",
                "processing",
                "streaming",
                "hosting_active",
            )
            if model_loading:
                label = "Cancel Model Load (stay unloaded)"
            elif model_loaded:
                label = "Unload Model Until Next Use"
            else:
                label = "Unload Model (not loaded)"
            items.append(
                pystray.MenuItem(
                    label,
                    self._menu_unload_model,
                    enabled=(model_loaded or model_loading) and not busy,
                )
            )

        # Cohere language submenu (only when Cohere model is selected)
        if (
            self._model_name == "cohere"
            and self._cohere_languages
            and self._get_cohere_lang
        ):
            current_lang = self._get_cohere_lang()
            lang_items = []
            for code, name in self._cohere_languages.items():
                check = "✓ " if code == current_lang else "  "
                lang_items.append(
                    pystray.MenuItem(
                        f"{check}{name} ({code})",
                        self._make_lang_callback(code),
                    )
                )
            items.append(pystray.MenuItem("Language", pystray.Menu(*lang_items)))

        # Microphone submenu
        if self._mics:
            mic_items = []
            for dev_id, name in self._mics:
                check = "✓ " if dev_id == self._current_mic_id else "  "
                short_name = name[:50] + ("..." if len(name) > 50 else "")
                mic_items.append(
                    pystray.MenuItem(
                        f"{check}{short_name}",
                        self._make_mic_callback(dev_id),
                    )
                )
            items.append(pystray.MenuItem("Microphone", pystray.Menu(*mic_items)))

        history_entries = self._history.get_recent(50)
        if history_entries:
            history_items = []
            # Latest transcript on top, older ones below (display order
            # only -- storage stays chronological for Copy History).
            for entry in reversed(history_entries):
                # Format timestamp: HH:MM for today, MM/DD for older
                now = datetime.now()
                if entry.timestamp.date() == now.date():
                    ts_str = entry.timestamp.strftime("%H:%M")
                else:
                    ts_str = entry.timestamp.strftime("%m/%d")
                
                display = f"[{ts_str}] {entry.text[:55]}"
                if len(entry.text) > 55:
                    display += "..."
                display = display.replace("\n", " ")
                history_items.append(
                    pystray.MenuItem(
                        display,
                        self._make_history_callback(entry.text),
                    )
                )
            # Add Clear History at the end of History submenu
            history_items.append(pystray.Menu.SEPARATOR)
            history_items.append(
                pystray.MenuItem("Clear History", self._menu_clear_history)
            )
            items.append(pystray.MenuItem("History", pystray.Menu(*history_items)))

        # Streaming History submenu
        if self._streaming_history:
            streaming_sessions = self._streaming_history.get_sessions()
            if streaming_sessions:
                streaming_items = []
                # Latest session on top, older ones below.
                for session in reversed(streaming_sessions):
                    # Format timestamp: HH:MM for today, MM/DD for older
                    now = datetime.now()
                    if session.timestamp.date() == now.date():
                        ts_str = session.timestamp.strftime("%H:%M")
                    else:
                        ts_str = session.timestamp.strftime("%m/%d")

                    preview = session.text[:50] if len(session.text) > 50 else session.text
                    display = f"[{ts_str}] {preview}"
                    if len(session.text) > 50:
                        display += "..."
                    display = display.replace("\n", " ")
                    streaming_items.append(
                        pystray.MenuItem(
                            display,
                            self._make_streaming_callback(session.text),
                        )
                    )
                # Add Clear Streaming History at the end
                streaming_items.append(pystray.Menu.SEPARATOR)
                streaming_items.append(
                    pystray.MenuItem("Clear Streaming History", self._menu_clear_streaming_history)
                )
                items.append(pystray.MenuItem("Streaming History", pystray.Menu(*streaming_items)))

        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem("Show Logs", self._show_logs))
        if self._on_transcribe_file:
            items.append(
                pystray.MenuItem(
                    "Transcribe audio file...",
                    self._on_transcribe_file,
                )
            )
        if self._on_set_hf_token:
            check = "✓ " if (self._has_hf_token and self._has_hf_token()) else "  "
            items.append(
                pystray.MenuItem(
                    f"{check}Set HuggingFace Token...",
                    self._on_set_hf_token,
                )
            )
        if self._on_hotkey:
            items.append(
                pystray.MenuItem(
                    "Hotkeys...",
                    self._on_hotkey,
                )
            )
        if self._on_set_ptt_hotkey:
            current = ""
            try:
                if self._get_ptt_hotkey is not None:
                    current = (self._get_ptt_hotkey() or "").strip()
            except Exception:
                current = ""
            label = (
                f"Set Push-to-Talk Hotkey ({current})..."
                if current
                else "Set Push-to-Talk Hotkey (off)..."
            )
            items.append(
                pystray.MenuItem(
                    label,
                    self._on_set_ptt_hotkey,
                )
            )
        if self._on_toggle_api_hosting:
            hosting_on = bool(
                self._is_api_hosting_enabled and self._is_api_hosting_enabled()
            )
            endpoint = (
                self._get_api_endpoint() if self._get_api_endpoint else ""
            ) or ""
            items.append(pystray.Menu.SEPARATOR)
            # Build "Host API Server" submenu. The first item toggles on/off.
            # Below it, the user can pick which bind address the host listens
            # on: "All interfaces (0.0.0.0)" plus each detected LAN IP, with a
            # check mark on the currently active one.
            host_submenu_items: list = []
            # Top-level toggle: turn off if on, otherwise just show current
            # bind state.
            if hosting_on:
                host_submenu_items.append(
                    pystray.MenuItem(
                        "Turn off",
                        self._menu_toggle_api_hosting,
                    )
                )
            else:
                host_submenu_items.append(
                    pystray.MenuItem(
                        "Turn on...",
                        self._menu_toggle_api_hosting,
                    )
                )
            host_submenu_items.append(pystray.Menu.SEPARATOR)
            # Bind-address options
            if (
                self._get_api_host_bind_options
                and self._get_api_host_bind
                and self._on_select_api_host_bind
            ):
                current_bind = self._get_api_host_bind() or ""
                bind_options = self._get_api_host_bind_options() or []
                for bind in bind_options:
                    label = self._format_bind_label(bind)
                    check = "✓ " if bind == current_bind else "  "
                    host_submenu_items.append(
                        pystray.MenuItem(
                            f"{check}{label}",
                            self._make_select_bind_callback(bind),
                        )
                    )
            items.append(
                pystray.MenuItem(
                    "Host API Server",
                    pystray.Menu(*host_submenu_items),
                )
            )
            if self._on_pair_new_device:
                items.append(
                    pystray.MenuItem(
                        "Pair New Device...",
                        self._on_pair_new_device,
                    )
                )
            pairing_mode_item = self._build_pairing_mode_submenu()
            if pairing_mode_item is not None:
                items.append(pairing_mode_item)
            if self._on_manage_paired_devices:
                items.append(
                    pystray.MenuItem(
                        "Manage Paired Devices...",
                        self._on_manage_paired_devices,
                    )
                )
            if hosting_on and endpoint:
                items.append(
                    pystray.MenuItem(
                        f"Endpoint: {endpoint}",
                        None,
                        enabled=False,
                    )
                )
                items.append(
                    pystray.MenuItem(
                        "Copy API Endpoint",
                        self._menu_copy_api_endpoint,
                    )
                )
            elif hosting_on:
                items.append(
                    pystray.MenuItem(
                        "Endpoint: (starting...)",
                        None,
                        enabled=False,
                    )
                )
        if self._on_pair_with_host:
            items.append(self._build_host_connection_menu_item())
        if self._on_set_api_endpoint:
            target = (
                self._get_api_endpoint_target()
                if self._get_api_endpoint_target
                else ""
            ) or ""
            label = f"API Endpoint: {target}" if target else "Set API Endpoint..."
            items.append(
                pystray.MenuItem(
                    label,
                    self._on_set_api_endpoint,
                )
            )
        if self._on_toggle_remote_client_output:
            items.append(
                pystray.MenuItem(
                    "Remote Mode",
                    self._menu_toggle_remote_client_output,
                    checked=lambda item: self._remote_client_output_host_enabled(),
                )
            )
        if self._on_toggle_streaming:
            items.append(
                pystray.MenuItem(
                    "Streaming Mode",
                    self._menu_toggle_streaming,
                    checked=lambda item: self._streaming_mode,
                )
            )
        # Top-level shortcut to the settings dialog. Deliberately NOT the
        # default action so left-click keeps toggling Start/Stop recording.
        if self._on_open_settings:
            items.append(
                pystray.MenuItem("Settings...", self._on_open_settings)
            )
        # Settings submenu — single entry point for all user-facing
        # preferences (autoupdate, mic, level meter, reset). Adding a new
        # preference later should mean dropping a new line in here, not a
        # new top-level menu item.
        if (
            self._on_open_settings
            or self._on_toggle_autoupdate
            or self._on_check_for_updates_now
            or getattr(self, "_on_toggle_load_on_startup", None)
            or self._on_toggle_level_meter
            or self._on_reset_preferences
            or self._on_show_floating
        ):
            items.append(self._build_settings_submenu())
        items.append(pystray.MenuItem("Quit", self._quit))

        return pystray.Menu(*items)

    def _menu_start_recording(self, icon, item) -> None:
        logger.info("_menu_start_recording called, _state=%s", self._state)
        try:
            if self._on_start_recording:
                logger.info("Calling _on_start_recording")
                self._on_start_recording()
            else:
                logger.warning("_on_start_recording is None!")
        except Exception:
            logger.exception("Tray start recording callback failed")
        finally:
            if icon is not None:
                self.update_menu()

    def _menu_stop_recording(self, icon, item) -> None:
        logger.info("_menu_stop_recording called, _state=%s", self._state)
        try:
            if self._on_stop_recording:
                self._on_stop_recording()
        except Exception:
            logger.exception("Tray stop recording callback failed")
        finally:
            if icon is not None:
                self.update_menu()

    def _menu_abort_recording(self, icon, item) -> None:
        logger.info("_menu_abort_recording called, _state=%s", self._state)
        try:
            if self._on_abort_recording:
                self._on_abort_recording()
        except Exception:
            logger.exception("Tray abort recording callback failed")
        finally:
            if icon is not None:
                self.update_menu()

    def _menu_unload_model(self, icon, item) -> None:
        logger.info("_menu_unload_model called, _state=%s", self._state)
        try:
            if self._on_unload_model:
                self._on_unload_model()
        except Exception:
            logger.exception("Tray unload model callback failed")
        finally:
            if icon is not None:
                self.update_menu()

    def _menu_toggle_recording(self, icon, item) -> None:
        logger.info("_menu_toggle_recording called, _state=%s", self._state)
        try:
            if self._on_toggle_recording:
                logger.info("Calling _on_toggle_recording")
                self._on_toggle_recording()
        except Exception:
            logger.exception("Tray toggle recording callback failed")
        finally:
            if icon is not None:
                self.update_menu()

    def _menu_toggle_streaming(self, icon, item) -> None:
        try:
            if self._can_toggle_streaming and not self._can_toggle_streaming():
                self.show_toggle_rejected("Cannot toggle streaming while transcription is active")
                return

            self._streaming_mode = not self._streaming_mode
            try:
                streaming_file = self._streaming_flag_path()
                os.makedirs(os.path.dirname(str(streaming_file)), exist_ok=True)
                with open(streaming_file, "w") as f:
                    f.write("1" if self._streaming_mode else "0")
            except Exception:
                logger.exception("Failed to persist streaming mode state")
            if self._on_toggle_streaming:
                self._on_toggle_streaming()
        except Exception:
            logger.exception("Tray streaming toggle callback failed")
        finally:
            if icon is not None:
                self.update_menu()

    def _remote_client_output_host_enabled(self) -> bool:
        if not self._remote_client_output_host_enabled_callback:
            return False
        try:
            return bool(self._remote_client_output_host_enabled_callback())
        except Exception:
            return False

    def _is_floating_visible_now(self) -> bool:
        if not self._is_floating_visible:
            return False
        try:
            return bool(self._is_floating_visible())
        except Exception:
            return False

    def _menu_toggle_remote_client_output(self, icon, item) -> None:
        try:
            if self._on_toggle_remote_client_output:
                self._on_toggle_remote_client_output()
        except Exception:
            logger.exception("Tray remote client output toggle callback failed")
        finally:
            if icon is not None and self._icon is not None:
                self.update_menu()

    def _menu_toggle_floating(self, icon, item) -> None:
        try:
            if self._on_show_floating:
                self._on_show_floating()
        except Exception:
            logger.exception("Tray floating window toggle callback failed")
        finally:
            if icon is not None and self._icon is not None:
                self.update_menu()

    # ----------------- Settings submenu -----------------

    def _autoupdate_enabled_now(self) -> bool:
        if not self._get_autoupdate_enabled:
            return False
        try:
            return bool(self._get_autoupdate_enabled())
        except Exception:
            return False

    def _update_applied_label_now(self) -> Optional[str]:
        cb = getattr(self, "_get_autoupdate_last_applied", None)
        if cb is None:
            return None
        try:
            value = cb()
        except Exception:
            return None
        return str(value) if value else None

    def _level_meter_enabled_now(self) -> bool:
        if not self._get_show_level_meter:
            return False
        try:
            return bool(self._get_show_level_meter())
        except Exception:
            return False

    def _format_relative_iso(self, iso: Optional[str]) -> str:
        """Return a short human label for an ISO timestamp."""
        if not iso:
            return "never"
        try:
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            delta = now - dt
            seconds = int(delta.total_seconds())
            if seconds < 0:
                return iso
            if seconds < 60:
                return f"{seconds}s ago"
            minutes = seconds // 60
            if minutes < 60:
                return f"{minutes} min ago"
            hours = minutes // 60
            if hours < 24:
                return f"{hours}h ago"
            days = hours // 24
            return f"{days}d ago"
        except Exception:
            return iso

    def _get_pairing_mode_status_now(self) -> Dict[str, Any]:
        cb = getattr(self, "_get_pairing_mode", None)
        if cb is None:
            return {"enabled": False}
        try:
            status = cb()
        except Exception:
            logger.exception("Tray pairing-mode status callback failed")
            return {"enabled": False}
        return status if isinstance(status, dict) else {"enabled": False}

    def _build_pairing_mode_submenu(self) -> Optional["pystray.MenuItem"]:
        """Build the "Pairing Mode" submenu, or None when not wired.

        Purely Tk-free: status is queried through the callback (which must
        not start hosting); actions are invoked through the callbacks.
        """
        get_cb = getattr(self, "_get_pairing_mode", None)
        on_enable = getattr(self, "_on_enable_pairing_mode", None)
        on_disable = getattr(self, "_on_disable_pairing_mode", None)
        on_allow = getattr(self, "_on_set_pairing_allow_owner", None)
        if get_cb is None or not (on_enable or on_disable or on_allow):
            return None

        from src.pairing_mode_ui import mode_status_text

        status = self._get_pairing_mode_status_now()
        enabled = bool(status.get("enabled"))
        preset = status.get("preset")
        if not isinstance(preset, str):
            preset = None
        allow_owner = bool(status.get("allow_owner"))

        items: list = [
            pystray.MenuItem(
                mode_status_text(status), None, enabled=False
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Turn off",
                self._menu_disable_pairing_mode,
                enabled=enabled and on_disable is not None,
            ),
            pystray.Menu.SEPARATOR,
        ]
        for label, ttl, preset_key in (
            ("On for 5 minutes", 300, "5m"),
            ("On for 15 minutes", 900, "15m"),
            ("On for 60 minutes", 3600, "60m"),
            ("On until turned off", None, "indefinite"),
        ):
            items.append(
                pystray.MenuItem(
                    label,
                    self._make_pairing_mode_enable_callback(ttl),
                    checked=(
                        lambda _item, key=preset_key, current=preset: (
                            current == key
                        )
                    ),
                    enabled=on_enable is not None,
                )
            )
        items.append(pystray.Menu.SEPARATOR)
        items.append(
            pystray.MenuItem(
                "Allow Owner (PC output) requests",
                self._menu_toggle_pairing_allow_owner,
                checked=(
                    lambda _item, value=allow_owner: bool(value)
                ),
                enabled=on_allow is not None,
            )
        )
        return pystray.MenuItem("Pairing Mode", pystray.Menu(*items))

    def _make_pairing_mode_enable_callback(self, ttl: Optional[int]):
        def _callback(icon, item):
            cb = getattr(self, "_on_enable_pairing_mode", None)
            if cb is None:
                return
            try:
                cb(ttl)
            except Exception:
                logger.exception("Tray enable pairing mode callback failed")
            finally:
                if icon is not None:
                    self.update_menu()

        return _callback

    def _menu_disable_pairing_mode(self, icon, item) -> None:
        cb = getattr(self, "_on_disable_pairing_mode", None)
        if cb is None:
            return
        try:
            cb()
        except Exception:
            logger.exception("Tray disable pairing mode callback failed")
        finally:
            if icon is not None:
                self.update_menu()

    def _menu_toggle_pairing_allow_owner(self, icon, item) -> None:
        cb = getattr(self, "_on_set_pairing_allow_owner", None)
        if cb is None:
            return
        current = bool(
            self._get_pairing_mode_status_now().get("allow_owner")
        )
        try:
            cb(not current)
        except Exception:
            logger.exception("Tray allow owner pairing toggle failed")
        finally:
            if icon is not None:
                self.update_menu()

    def _build_host_connection_menu_item(self) -> "pystray.MenuItem":
        """Return the "Connect to Host..." or "Disconnect from Host" entry.

        Both paths are exposed through this helper so the parent
        ``_build_menu`` does not have to know the branching logic, and
        so unit tests can exercise the label/callback choice without
        constructing the entire tray (mic enumeration, history,
        model labels, etc.).
        """
        # ``is_paired_with_host`` is queried at menu-build time so the
        # label flips the next time the menu is opened after a pair or
        # unpair.  When the user disconnects we already rebuild the
        # menu inside the callback; when the user pairs the rebuild
        # happens at the end of the pairing dialog's on_ok.
        is_paired = bool(
            self._is_paired_with_host and self._is_paired_with_host()
        )
        if is_paired and self._on_disconnect_from_host:
            return pystray.MenuItem(
                "Disconnect from Host",
                self._menu_disconnect_from_host,
            )
        return pystray.MenuItem(
            "Connect to Host...",
            self._on_pair_with_host,
        )

    def _build_settings_submenu(self) -> "pystray.MenuItem":
        settings_items: list = []

        # Open the settings dialog (advanced view) if wired up.
        if self._on_open_settings:
            settings_items.append(
                pystray.MenuItem("Open Settings...", self._on_open_settings)
            )
            settings_items.append(pystray.Menu.SEPARATOR)

        # Floating window toggle. The same callback is used for show
        # and hide -- the app owns the visibility flag.  The label is
        # deliberately static: pystray renders the checkmark from
        # ``checked`` every time the menu opens, so baking a "✓ " prefix
        # into the text (as this item used to) goes stale the moment the
        # island is closed from its own X button, and the menu then
        # claims the window is still enabled.
        if self._on_show_floating:
            settings_items.append(
                pystray.MenuItem(
                    "Floating control window",
                    self._menu_toggle_floating,
                    checked=lambda _item: self._is_floating_visible_now(),
                )
            )

        # Model load on startup toggle
        if getattr(self, "_on_toggle_load_on_startup", None):
            settings_items.append(
                pystray.MenuItem(
                    "Load model on startup",
                    self._menu_toggle_load_on_startup,
                    checked=lambda _item: self._load_on_startup_now(),
                )
            )
            settings_items.append(pystray.Menu.SEPARATOR)

        # Auto-update toggle
        if self._on_toggle_autoupdate:
            enabled = self._autoupdate_enabled_now()
            label = f"{'✓ ' if enabled else '  '}Auto-update: {'On' if enabled else 'Off'}"
            settings_items.append(
                pystray.MenuItem(label, self._menu_toggle_autoupdate)
            )

        # Check for updates now (always available as an escape hatch)
        if self._on_check_for_updates_now:
            settings_items.append(
                pystray.MenuItem("Check for updates now", self._menu_check_for_updates_now)
            )

        # Last checked / updated timestamps (read-only labels)
        if self._get_autoupdate_last_check:
            try:
                last_check = self._get_autoupdate_last_check()
            except Exception:
                last_check = None
            settings_items.append(
                pystray.MenuItem(
                    f"Last checked: {self._format_relative_iso(last_check)}",
                    None,
                    enabled=False,
                )
            )
        applied_label = self._update_applied_label_now()
        if getattr(self, "_get_autoupdate_last_applied", None):
            settings_items.append(
                pystray.MenuItem(
                    f"Last update applied: {applied_label or 'never'}",
                    None,
                    enabled=False,
                )
            )
        elif self._get_autoupdate_last_update:
            try:
                last_update = self._get_autoupdate_last_update()
            except Exception:
                last_update = None
            settings_items.append(
                pystray.MenuItem(
                    f"Last update: {self._format_relative_iso(last_update)}",
                    None,
                    enabled=False,
                )
            )

        # Microphone is intentionally NOT duplicated here; it lives at
        # the top-level "Microphone" submenu. We just persist the choice
        # via user_prefs. Skip the duplicate item.

        # Level meter toggle
        if self._on_toggle_level_meter:
            show = self._level_meter_enabled_now()
            settings_items.append(pystray.Menu.SEPARATOR)
            settings_items.append(
                pystray.MenuItem(
                    f"{'✓ ' if show else '  '}Show level meter",
                    self._menu_toggle_level_meter,
                    checked=lambda item: self._level_meter_enabled_now(),
                )
            )

        # Reset all preferences
        if self._on_reset_preferences:
            settings_items.append(pystray.Menu.SEPARATOR)
            settings_items.append(
                pystray.MenuItem(
                    "Reset all preferences...",
                    self._menu_reset_preferences,
                )
            )

        return pystray.MenuItem("Settings", pystray.Menu(*settings_items))

    def _load_on_startup_now(self) -> bool:
        getter = getattr(self, "_get_load_model_on_startup", None)
        if not getter:
            return True
        try:
            return bool(getter())
        except Exception:
            return True

    def _menu_toggle_load_on_startup(self, icon, item) -> None:
        try:
            callback = getattr(self, "_on_toggle_load_on_startup", None)
            if callback:
                callback()
        except Exception:
            logger.exception("Tray load-on-startup toggle failed")
        finally:
            if icon is not None and self._icon is not None:
                self.update_menu()

    def _menu_toggle_autoupdate(self, icon, item) -> None:
        try:
            if self._on_toggle_autoupdate:
                self._on_toggle_autoupdate()
        except Exception:
            logger.exception("Tray autoupdate toggle callback failed")
        finally:
            if icon is not None and self._icon is not None:
                self.update_menu()

    def _menu_check_for_updates_now(self, icon, item) -> None:
        try:
            if self._on_check_for_updates_now:
                self._on_check_for_updates_now()
        except Exception:
            logger.exception("Tray check-for-updates callback failed")
        finally:
            if icon is not None and self._icon is not None:
                self.update_menu()

    def _menu_toggle_level_meter(self, icon, item) -> None:
        try:
            if self._on_toggle_level_meter:
                self._on_toggle_level_meter()
        except Exception:
            logger.exception("Tray level meter toggle callback failed")
        finally:
            if icon is not None and self._icon is not None:
                self.update_menu()

    def _menu_reset_preferences(self, icon, item) -> None:
        try:
            if self._on_reset_preferences:
                self._on_reset_preferences()
        except Exception:
            logger.exception("Tray reset preferences callback failed")
        finally:
            if icon is not None and self._icon is not None:
                self.update_menu()

    def _menu_toggle_api_hosting(self, icon, item) -> None:
        if not self._on_toggle_api_hosting:
            return
        try:
            self._on_toggle_api_hosting()
        except Exception:
            logger.exception("API hosting toggle callback failed")
        self.update_menu()

    def _menu_disconnect_from_host(self, icon, item) -> None:
        """Forget the paired host via the application callback.

        The actual file deletion + adapter reload lives in
        ``Application._disconnect_from_host``; the tray just hands off
        and re-renders the menu so the next right-click shows "Connect
        to Host..." again instead of "Disconnect from Host".
        """
        if not self._on_disconnect_from_host:
            return
        try:
            self._on_disconnect_from_host()
        except Exception:
            logger.exception("Disconnect-from-host callback failed")
        # Rebuild so the label flips back to "Connect to Host..."
        # on the very next menu open. The application callback may
        # have replaced the active model, which means set_state may
        # also need a refresh so the tray icon stops showing "api_ready".
        if icon is not None:
            self.update_menu()

    def _menu_copy_api_endpoint(self, icon, item) -> None:
        endpoint = self._get_api_endpoint() if self._get_api_endpoint else ""
        if not endpoint:
            return
        try:
            import pyperclip

            pyperclip.copy(endpoint)
            logger.info("Copied API endpoint to clipboard: %s", endpoint)
        except Exception:
            logger.exception("Failed to copy API endpoint")

    def _streaming_flag_path(self) -> Path:
        return _streaming_flag_path()

    def _logs_open(self, log_dir: Any) -> None:
        _logs_open(log_dir)

    def _show_logs(self, icon, item) -> None:
        try:
            log_dir = Path(get_log_dir())
            if os.path.exists(log_dir):
                self._logs_open(log_dir)
            else:
                logger.warning("Log directory not found: %s", log_dir)
        except Exception:
            logger.exception("Failed to open log directory")

    def _make_mic_callback(self, dev_id: int):
        def _callback(icon, item):
            self._select_mic(dev_id)

        return _callback

    def _make_select_bind_callback(self, bind: str):
        def _callback(icon, item):
            try:
                if self._on_select_api_host_bind:
                    self._on_select_api_host_bind(bind)
            except Exception:
                logger.exception("Tray select API host bind callback failed")
            finally:
                if icon is not None:
                    self.update_menu()

        return _callback

    def _format_bind_label(self, bind: str) -> str:
        """Make a human-readable label for a bind address."""
        if bind == "0.0.0.0":
            return "All interfaces (0.0.0.0)"
        if bind in ("127.0.0.1", "localhost"):
            return f"Loopback only ({bind})"
        return bind

    def _make_model_callback(self, model_name: str):
        def _callback(icon, item):
            try:
                if self._on_select_model:
                    self._on_select_model(model_name)
            except Exception:
                logger.exception("Tray model selection callback failed")
            finally:
                if icon is not None:
                    self.update_menu()

        return _callback

    def _make_lang_callback(self, lang_code: str):
        def _callback(icon, item):
            try:
                if self._on_select_cohere_lang:
                    self._on_select_cohere_lang(lang_code)
            except Exception:
                logger.exception("Tray language selection callback failed")
            finally:
                if icon is not None:
                    self.update_menu()

        return _callback

    def _make_history_callback(self, text: str):
        def _callback(icon, item):
            try:
                self._copy_entry(text)
            except Exception:
                logger.exception("Tray history copy callback failed")
            finally:
                if icon is not None:
                    self.update_menu()

        return _callback

    def _make_streaming_callback(self, text: str):
        def _callback(icon, item):
            try:
                self._copy_entry(text)
            except Exception:
                logger.exception("Tray streaming history copy callback failed")
            finally:
                if icon is not None:
                    self.update_menu()

        return _callback

    def _menu_clear_streaming_history(self, icon, item) -> None:
        try:
            if self._streaming_history:
                self._streaming_history.clear()
                logger.info("Streaming history cleared from tray menu")
        except Exception:
            logger.exception("Tray clear streaming history callback failed")
        finally:
            if icon is not None:
                self.update_menu()

    def _select_mic(self, device_id: int) -> None:
        self._current_mic_id = device_id
        logger.info("Microphone selected: device %d", device_id)
        try:
            if self._on_select_mic:
                self._on_select_mic(device_id)
        except Exception:
            logger.exception("Tray microphone selection callback failed")
        finally:
            self.update_menu()

    def _copy_last(self, icon, item) -> None:
        """Copy only the latest transcript to the clipboard.

        Falls back to the last raw text when history is still empty
        (e.g. a chunk arrived but the session has not finalized).
        """
        try:
            import pyperclip

            entries = self._history.get_recent(1)
            if entries and entries[0].text:
                pyperclip.copy(entries[0].text)
            elif self._last_text:
                pyperclip.copy(self._last_text)
        except Exception:
            logger.exception("Failed to copy last transcript")

    def _copy_history_all(self, icon, item) -> None:
        """Copy the full dictation history to the clipboard.

        History holds one entry per batch dictation and one combined
        entry per finalized streaming session, so this captures everything
        dictated (potentially 10+ minutes) in a single copy.
        """
        try:
            import pyperclip

            entries = self._history.get_recent(len(self._history))
            texts = [e.text for e in entries if e.text]
            if texts:
                pyperclip.copy("\n\n".join(texts))
            elif self._last_text:
                pyperclip.copy(self._last_text)
        except Exception:
            logger.exception("Failed to copy dictation history")

    def _copy_entry(self, text: str) -> None:
        try:
            import pyperclip

            pyperclip.copy(text)
        except Exception:
            logger.exception("Failed to copy history entry")

    def _pending_dictation_count(self) -> int:
        """Number of undelivered recovered dictations, 0 on any error."""
        getter = getattr(self, "_get_pending_count", None)
        if getter is None:
            return 0
        try:
            return max(0, int(getter() or 0))
        except Exception:
            logger.debug("Pending dictation count failed", exc_info=True)
            return 0

    def _menu_resend_pending(self, icon, item) -> None:
        """Nudge the outbox worker to retry pending dictation now."""
        try:
            callback = getattr(self, "_on_resend_pending", None)
            if callback:
                callback()
        except Exception:
            logger.exception("Resend pending dictation callback failed")

    def _restart_update_label(self) -> Optional[str]:
        """Short SHA to display when an update awaits a restart."""
        getter = getattr(self, "_get_restart_update_label", None)
        if getter is None:
            return None
        try:
            label = getter()
            return str(label) if label else None
        except Exception:
            logger.debug("Restart-update label failed", exc_info=True)
            return None

    def _menu_restart_to_update(self, icon, item) -> None:
        """Restart the app so a silently pulled update takes effect."""
        started = False
        try:
            callback = getattr(self, "_on_restart_to_update", None)
            if callback:
                started = callback() is True
        except Exception:
            logger.exception("Restart-to-update callback failed")
        if started:
            # Mirror _quit: shutdown can leave background threads alive, and
            # the successor waits for our locks/mutex. Force-exit shortly
            # after shutdown starts so the handoff always completes.
            threading.Thread(
                target=self._force_exit_after_delay, daemon=True
            ).start()

    def _menu_clear_history(self, icon, item) -> None:
        try:
            self._history.clear()
            logger.info("History cleared from tray menu")
        except Exception:
            logger.exception("Tray clear history callback failed")
        finally:
            if icon is not None:
                self.update_menu()

    def _quit(self, icon: Any, item) -> None:
        logger.info("Quit requested from tray")
        try:
            if icon is not None:
                icon.stop()
        except Exception:
            logger.exception("Tray icon stop callback failed")
        try:
            if self._on_quit:
                self._on_quit()
        except Exception:
            logger.exception("Tray quit callback failed")

        # Force-exit: pystray's icon.stop() signals the tray thread to exit,
        # but background threads (Uvicorn worker, model loader, hotkey
        # monitor) can keep the process alive even after Application.shutdown()
        # returns. os._exit() guarantees the whole process dies here.
        threading.Thread(target=self._force_exit_after_delay, daemon=True).start()

    def _force_exit_after_delay(self) -> None:
        import os as _os

        # Give Application.shutdown() a brief moment to flush logs and
        # unload the model, then force the process to exit. Without this
        # the tray icon disappears but python.exe stays alive holding the
        # model in RAM.
        import time as _time

        _time.sleep(1.5)
        logger.info("Force-exiting process")
        _os._exit(0)

    def start(self) -> None:
        if os.environ.get("SRS_DISABLE_TRAY", "").strip() == "1":
            logger.info("System tray disabled via SRS_DISABLE_TRAY=1")
            self._icon = None
            return

        icon_img = _create_circle_icon(STATE_COLORS["idle"])
        try:
            menu = self._build_menu()
        except Exception:
            logger.exception("Failed to build tray menu")
            menu = pystray.Menu(
                pystray.MenuItem("Menu unavailable", None, enabled=False),
                pystray.MenuItem("Quit", self._quit),
            )

        if sys.platform == "darwin":
            self._start_darwin_tray(icon_img, menu)
            return

        self._icon = pystray.Icon(
            "speechrecognition",
            icon_img,
            "VoxNote - Ready",
            menu=menu,
        )

        icon = self._icon
        if icon is None:
            logger.error("Failed to create tray icon")
            return

        # Use run_detached() instead of manual threading.
        # This lets pystray manage the icon lifecycle properly,
        # avoiding cross-thread GDI handle corruption (WinError 1402).
        try:
            icon.run_detached()
        except Exception:
            logger.exception("Failed to start tray icon detached")
            # Fallback to manual thread if run_detached is not available
            def _run():
                try:
                    icon.run()
                except Exception:
                    logger.exception("Tray icon error")

            self._thread = threading.Thread(target=_run, daemon=True)
            self._thread.start()
        logger.info("System tray started")

    def _start_darwin_tray(self, icon_img: Image.Image, menu: Any) -> None:
        """Start the macOS tray in a child process (NSApp main-thread owner).

        On macOS pystray needs ``NSApplication`` on the main thread, so we
        never create ``pystray.Icon`` in this process.  ``DarwinTrayProxy``
        behaves like the subset of ``Icon`` that SystemTray uses and talks
        JSON lines to ``src.tray.darwin_child``.
        """
        proxy = None
        try:
            from src.tray.darwin_tray import DarwinTrayProxy

            proxy = DarwinTrayProxy(
                "speechrecognition",
                icon_img,
                "VoxNote - Ready",
                menu,
                refresh_callback=self.update_menu,
            )
            available = bool(getattr(proxy, "available", True))
            if not available:
                logger.error(
                    "macOS tray proxy is unavailable; continuing without tray"
                )
                try:
                    proxy.stop()
                except Exception:
                    logger.debug("Failed to stop unavailable tray proxy", exc_info=True)
                self._icon = None
                return
            self._icon = proxy
            logger.info("System tray started (macOS child process)")
        except Exception:
            logger.exception("Failed to start macOS tray child; continuing without tray")
            if proxy is not None:
                try:
                    proxy.stop()
                except Exception:
                    pass
            self._icon = None

    def stop(self) -> None:
        # Stop any active pulse timers so they do not fire after the
        # icon has been torn down.
        timer = self._streaming_timer
        if timer is not None:
            timer.cancel()
            if timer.is_alive() and threading.current_thread() is not timer:
                timer.join(timeout=1.0)
            self._streaming_timer = None

        # Stop generic pulse if running
        self._stop_generic_pulse()

        # Detach under the SAME lock used by state rendering; icon.stop itself
        # stays outside it so its callback/message-loop join cannot deadlock.
        lock = getattr(self, "_icon_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._icon_lock = lock
        with lock:
            icon = self._icon
            self._icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                logger.exception("Tray icon stop failed")

        # Clean up thread if we used manual threading (fallback path)
        thread = self._thread
        if thread is not None:
            self._thread = None
            if thread.is_alive() and threading.current_thread() is not thread:
                thread.join(timeout=3.0)
                if thread.is_alive():
                    logger.warning("Tray thread did not exit cleanly")

    def update_menu(self) -> None:
        if self._icon:
            try:
                self._icon.menu = self._build_menu()
                update_menu = getattr(self._icon, "update_menu", None)
                if callable(update_menu):
                    update_menu()
            except Exception:
                logger.exception("Failed to update tray menu")

    def show_toggle_rejected(self, message: str) -> None:
        """Show notification when streaming toggle is rejected."""
        logger.warning("Streaming toggle rejected: %s", message)
        # pystray doesn't have native tooltip/notification, but we can log it
        # The tray menu item will remain checked/unchecked as before since we didn't change state
