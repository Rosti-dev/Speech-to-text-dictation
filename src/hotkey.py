"""Global hotkey registration using the keyboard library."""

import logging
import sys
import threading
import time
from typing import Any, Callable, List, Optional, Tuple

if sys.platform == "darwin":
    # macOS uses pynput (Quartz) so global hotkeys work without root.
    from src import hotkey_darwin as keyboard
else:
    import keyboard

IS_DARWIN = sys.platform == "darwin"


def _is_darwin() -> bool:
    """True on macOS (also allows tests to simulate the Darwin code path)."""
    return bool(IS_DARWIN) or sys.platform == "darwin"

try:
    import win32gui
    import win32api
    import win32ts
    WIN32_AVAILABLE = True
except ImportError:
    WIN32_AVAILABLE = False
    win32gui: Any = None
    win32api: Any = None
    win32ts: Any = None

logger = logging.getLogger(__name__)

MAX_RETRIES = 2
RETRY_DELAY = 0.2  # seconds

WM_WTSSESSION_CHANGE = 0x02B1
WTS_SESSION_UNLOCK = 0x0008
WM_POWERBROADCAST = 0x0218
PBT_APMRESUMEAUTOMATIC = 0x0012
PBT_APMRESUMESUSPEND = 0x0007

HEALTH_CHECK_INTERVAL = 300  # seconds
FORCED_REREGISTER_INTERVAL = 10 * 60  # seconds
HOOK_REFRESH_INTERVAL = 60  # seconds

# Bare "alt gr" hotkeys use clean-tap detection instead of a plain
# add_hotkey() hook: AltGr is a *character modifier* on European layouts
# (@ { } \ € ...), so a keydown-triggered hook fires on every such
# keystroke and toggled recording mid-typing. A tap only counts when
# AltGr goes down and back up with no real key pressed in between.
_ALTGR_CANONICAL = "alt gr"
# Windows emulates AltGr as Ctrl+Alt at the scan-code level, so phantom
# 'ctrl'/'alt' events legally surround every genuine AltGr tap. Only a
# non-modifier keypress (the '@', the '{', ...) invalidates a tap.
_ALTGR_TAP_IGNORABLE_KEYS = frozenset({
    _ALTGR_CANONICAL,
    "altgr",
    "right alt",
    "ctrl",
    "left ctrl",
    "right ctrl",
    "alt",
    "left alt",
    "right alt",
})
# Names the keyboard library reports for the AltGr key across layouts.
_ALTGR_KEY_NAMES = frozenset({_ALTGR_CANONICAL, "altgr", "right alt"})
# Holding AltGr longer than this is navigation/typing, not a toggle.
_ALTGR_TAP_MAX_SECONDS = 2.0
# AltGr clean-tap detection is Windows-only; log the Darwin skip once.
_altgr_darwin_notice_lock = threading.Lock()
_altgr_darwin_notice_logged = False


# Aliases that users (and the `keyboard` package) accept for common modifiers.
# Keys are lowercased canonical aliases, values are the `keyboard` package's
# preferred name. Aliases for "alt gr" intentionally use the form with a space,
# which is what the `keyboard` package registers internally for the right Alt
# key (see keyboard._winkeyboard._setup_name_tables).
_MODIFIER_ALIASES = {
    "control": "ctrl",
    "ctrl": "ctrl",
    "left ctrl": "left ctrl",
    "right ctrl": "right ctrl",
    "shift": "shift",
    "left shift": "left shift",
    "right shift": "right shift",
    "alt": "alt",
    "left alt": "left alt",
    "right alt": "right alt",
    "option": "alt",
    "left option": "left alt",
    "right option": "right alt",
    "alt gr": "alt gr",
    "altgr": "alt gr",
    "alt_gr": "alt gr",
    "win": "windows",
    "windows": "windows",
    "left windows": "left windows",
    "right windows": "right windows",
    "super": "windows",
    "cmd": "windows",
    "command": "windows",
    "meta": "windows",
    "esc": "esc",
    "escape": "esc",
}

# Symbols that the `keyboard` package may or may not accept depending on the
# active keyboard layout. For each entry we provide a list of fallback names
# to try, in order, after the literal character. The first entry (the
# literal) is always tried first; subsequent entries are fallbacks. We also
# include a few common multi-word names for layout-specific keys (for
# example "oem 102" for the European ``<``/``>``/``\|`` key).
_SYMBOL_FALLBACKS = {
    "<": ["oem 102"],
    ">": ["oem 102"],
    "\\": ["oem 102", "oem 5", "backslash", "\\"],
    ",": [",", "comma"],
    ".": [".", "period"],
    "/": ["/", "slash", "divide"],
    ";": [";", "semicolon"],
    "'": ["'", "apostrophe", "quoteright"],
    "`": ["`", "grave"],
    "-": ["-", "minus"],
    "=": ["=", "equals", "plus"],
    "[": ["[", "open bracket"],
    "]": ["]", "close bracket"],
}


def _normalize_token(token: str) -> str:
    """Normalize a single '+' separated token into the canonical form the
    ``keyboard`` package expects.

    Handles:
    * lowercasing and whitespace stripping
    * modifier aliases (``control`` -> ``ctrl``, ``cmd`` -> ``windows``,
      ``altgr``/``alt_gr`` -> ``alt gr``, ``escape`` -> ``esc``)
    * whitespace inside the token (e.g. ``alt gr`` already canonical)
    """
    t = token.strip().lower()
    if not t:
        return t
    # Multi-word keys like "page up", "caps lock", "num lock", "left ctrl",
    # "alt gr", "scroll lock". The `keyboard` package accepts these with
    # spaces. Collapse runs of internal whitespace to a single space.
    t = " ".join(t.split())
    if t in _MODIFIER_ALIASES:
        return _MODIFIER_ALIASES[t]
    return t


def _symbol_candidates(token: str) -> List[str]:
    """Return a list of backend candidates to try for a non-modifier token.

    The first entry is the token as-given (lowercased, whitespace-normalized)
    so that well-known names like ``f9`` still work unchanged. Additional
    fallbacks are appended for symbols whose name varies by layout. The
    fallbacks are tried in the order listed, but only after the literal
    token has been tried and failed.
    """
    base = token.strip().lower()
    if not base:
        return [base]
    candidates = [base]
    for alt in _SYMBOL_FALLBACKS.get(base, ()):
        if alt not in candidates:
            candidates.append(alt)
    return candidates


def _combo_candidates(combo: str) -> List[str]:
    """Return backend-compatible candidates for a full combo string.

    The result is a list ordered from "most likely to succeed" to
    "least likely". Each entry is a fully-qualified combo that can be passed
    directly to ``keyboard.add_hotkey``.

    The first entry is always the fully-normalized version of the original
    string (lowercase, whitespace-collapsed, modifier aliases resolved). For
    each non-modifier token that is a layout-sensitive symbol, additional
    candidate combos are produced by swapping just that token for its
    fallback names, in order, so the registration layer can try them one at
    a time.
    """
    if combo is None:
        return []
    raw = str(combo).strip()
    if not raw:
        return [raw]

    parts = [p for p in raw.split("+") if p.strip()]
    if not parts:
        return [raw]

    normalized_parts = [_normalize_token(p) for p in parts]
    # Modifier-only combos (e.g. "ctrl+shift") aren't really hotkeys, but if
    # a user did configure one, just return the normalized form.
    if len(normalized_parts) <= 1:
        return ["+".join(normalized_parts)] if normalized_parts else [raw]

    # Split the tokens into modifiers and the trigger key. Modifiers are
    # anything in the alias table. The last token is conventionally the
    # trigger, but we keep all modifiers at the front for stability.
    modifier_indices = [i for i, p in enumerate(normalized_parts) if p in _MODIFIER_ALIASES.values()]
    last_index = len(normalized_parts) - 1
    # The trigger key is the last non-modifier token, or simply the last
    # token if everything is a modifier (degenerate, but be tolerant).
    trigger_index = last_index
    for i in range(last_index, -1, -1):
        if i not in modifier_indices:
            trigger_index = i
            break

    trigger = normalized_parts[trigger_index]
    trigger_candidates = _symbol_candidates(trigger)

    # Build the base modifier prefix in original order, excluding the trigger
    # token.
    prefix_parts = [
        p for idx, p in enumerate(normalized_parts) if idx != trigger_index
    ]
    prefix = "+".join(prefix_parts)

    combos: List[str] = []
    for cand in trigger_candidates:
        full = f"{prefix}+{cand}" if prefix else cand
        if full not in combos:
            combos.append(full)
    return combos


# Canonical base modifier for every name the backend may report. Used to
# decide whether a fired chord has EXTRA modifiers held (see
# ``HotkeyManager._pressed_modifiers``): ``keyboard.add_hotkey`` matches a
# chord even when additional modifiers are down, so Ctrl+Shift+Alt+Y used
# to fire a Ctrl+Shift+Y binding.
_MODIFIER_BASE_NAMES = {
    "ctrl": "ctrl",
    "left ctrl": "ctrl",
    "right ctrl": "ctrl",
    "shift": "shift",
    "left shift": "shift",
    "right shift": "shift",
    "alt": "alt",
    "left alt": "alt",
    "right alt": "alt",
    "option": "alt",
    "left option": "alt",
    "right option": "alt",
    "alt gr": "alt",
    "altgr": "alt",
    "windows": "windows",
    "left windows": "windows",
    "right windows": "windows",
}

# Names to probe with ``keyboard.is_pressed`` for each base modifier.
_PRESSED_MODIFIER_KEYS = {
    "ctrl": ("ctrl", "left ctrl", "right ctrl"),
    "shift": ("shift", "left shift", "right shift"),
    # "right alt" is unmapped in some keyboard versions (they call it
    # "alt gr"); probing every alias is harmless because a failing name
    # is skipped. macOS reports Option as "option"/"left option"/"right option".
    "alt": (
        "alt", "left alt", "right alt", "alt gr",
        "option", "left option", "right option",
    ),
    "windows": ("windows", "left windows", "right windows"),
}


def _combo_modifiers(combo: str) -> set[str]:
    """The set of base modifiers a combo requires (e.g. ``{"ctrl","shift"}``)."""
    modifiers: set[str] = set()
    for part in str(combo or "").split("+"):
        base = _MODIFIER_BASE_NAMES.get(_normalize_token(part))
        if base:
            modifiers.add(base)
    return modifiers


# ---------------------------------------------------------------------------
# Press-to-capture: "press the keys" hotkey setup
# ---------------------------------------------------------------------------

#: How long the capture dialog listens for a key press (user asked for 5 s).
CAPTURE_TIMEOUT_SECONDS = 5.0

#: Canonical modifier order so "shift+ctrl+x" and "ctrl+shift+x" collapse
#: to one stable combo string.
_CAPTURE_MODIFIER_ORDER = ("ctrl", "alt", "shift", "windows")

#: Event names that count as modifiers while capturing (left/right
#: variants collapse to the base name).
_CAPTURE_MODIFIERS = frozenset({
    "ctrl", "left ctrl", "right ctrl",
    "alt", "left alt", "right alt", "alt gr", "altgr",
    "option", "left option", "right option",
    "shift", "left shift", "right shift",
    "windows", "left windows", "right windows",
})

_CAPTURE_BASE_MODIFIER = {
    "left ctrl": "ctrl", "right ctrl": "ctrl",
    "left alt": "alt", "right alt": "alt", "alt gr": "alt", "altgr": "alt",
    "option": "alt", "left option": "alt", "right option": "alt",
    "left shift": "shift", "right shift": "shift",
    "left windows": "windows", "right windows": "windows",
}


def _capture_base_name(name: str) -> str:
    """Collapse left/right modifier variants to the base modifier name."""
    t = (name or "").strip().lower()
    t = " ".join(t.split())
    return _CAPTURE_BASE_MODIFIER.get(t, t)


def capture_combo(timeout: float = CAPTURE_TIMEOUT_SECONDS) -> Optional[str]:
    """Wait up to `timeout` seconds for the user to press a key combo.

    Listens globally (the setup dialog does not need focus) and returns
    a combo string like ``"ctrl+shift+y"`` or ``"ctrl+<"`` built from
    what the backend actually reported -- so layout-specific keys are
    captured by their real name instead of guessed typing.

    Returns None on timeout, when Escape is pressed (cancel), or when
    only modifiers were pressed (a trigger key is required). The global
    hook is always removed before returning.
    """
    pressed_order: List[str] = []
    pressed_set = set()
    finished = {"done": False, "cancelled": False}
    altgr_state = {"active": False, "clean": False}
    override = {"combo": None}

    def _on_event(event: Any) -> None:
        try:
            kind = getattr(event, "event_type", "")
            raw_name = " ".join(
                str(getattr(event, "name", "") or "").strip().lower().split()
            )
            name = _capture_base_name(raw_name)
        except Exception:
            return
        if not name:
            return
        is_altgr = raw_name in _ALTGR_KEY_NAMES
        if kind == "down":
            if raw_name == "esc" or name == "esc":
                # Escape cancels capture (it is never a hotkey here).
                finished["cancelled"] = True
                finished["done"] = True
                return
            if is_altgr:
                altgr_state["active"] = True
                altgr_state["clean"] = True
            elif altgr_state["active"] and name not in _CAPTURE_MODIFIERS:
                altgr_state["clean"] = False
            if name not in pressed_set:
                pressed_set.add(name)
                pressed_order.append(name)
        elif kind == "up":
            pressed_set.discard(name)
            if is_altgr:
                clean = altgr_state["active"] and altgr_state["clean"]
                altgr_state["active"] = False
                altgr_state["clean"] = False
                # A clean bare AltGr tap (only AltGr plus its phantom
                # Ctrl/Alt modifiers) is itself a valid hotkey: the
                # clean-tap detector supports "alt gr".
                if clean and not any(
                    p not in _CAPTURE_MODIFIERS for p in pressed_order
                ):
                    override["combo"] = "alt_gr"
                    finished["done"] = True
                    return
            # A released trigger key completes the chord: at that point
            # the user has pressed everything they intend (modifiers
            # are normally still held or were tapped first).
            if name not in _CAPTURE_MODIFIERS and name in pressed_order:
                finished["done"] = True
            elif not pressed_set and any(
                p not in _CAPTURE_MODIFIERS for p in pressed_order
            ):
                finished["done"] = True

    try:
        hook_handle = keyboard.hook(_on_event)
    except Exception:
        logger.exception("Hotkey capture: could not install keyboard hook")
        return None
    try:
        deadline = time.time() + max(0.0, timeout)
        while not finished["done"] and time.time() < deadline:
            time.sleep(0.02)
    finally:
        try:
            keyboard.unhook(hook_handle)
        except Exception:
            pass

    if finished["cancelled"]:
        return None
    if override["combo"]:
        combo = override["combo"]
    else:
        trigger = [p for p in pressed_order if p not in _CAPTURE_MODIFIERS]
        if not trigger:
            return None
        modifiers = [p for p in pressed_order if p in _CAPTURE_MODIFIERS]
        modifiers.sort(key=lambda m: _CAPTURE_MODIFIER_ORDER.index(m)
                       if m in _CAPTURE_MODIFIER_ORDER else 99)
        # De-dupe while keeping order (a modifier tapped twice, ...).
        ordered_modifiers = list(dict.fromkeys(modifiers))
        parts = ordered_modifiers + trigger
        combo = "+".join(parts)
    # Sanity: the captured combo must resolve to a backend candidate,
    # otherwise it could never register.
    if not _combo_candidates(combo):
        return None
    return combo


class HotkeyManager:
    def __init__(
        self,
        combos: Optional[List[str]] = None,
        ptt_combo: Optional[str] = None,
    ) -> None:
        self.combos = combos or ["ctrl+shift+h"]
        if isinstance(self.combos, str):
            self.combos = [self.combos]
        self._callback: Optional[Callable[[], None]] = None
        # Push-to-talk: hold-to-record on press, stop on release. Empty /
        # None disables it. Kept separate from ``combos`` (which are all
        # toggles) so PTT never disturbs the toggle lifecycle.
        self.ptt_combo: Optional[str] = ptt_combo
        self._ptt_press_cb: Optional[Callable[[], None]] = None
        self._ptt_release_cb: Optional[Callable[[], None]] = None
        # True when the last PTT press was rejected for extra modifiers;
        # its matching release must not stop someone else's recording.
        self._ptt_suppressed = False
        self._registered_ptt: Optional[Tuple[str, str, Callable[[], None]]] = None
        # The user-facing combo strings (as passed in by config). Used for
        # logs and exposed via ``registered_combos``.
        self._registered_combos: List[str] = []
        # The actual strings we passed to ``keyboard.add_hotkey``. These may
        # differ from the user-facing strings when normalization/fallback
        # changed them.
        self._registered_backend_combos: List[str] = []
        # The removal handles returned by ``keyboard.add_hotkey``. Prefer these
        # over string removal because ``keyboard`` stores aliases by the exact
        # hotkey string used for registration.
        self._registered_handlers: List[Callable[[], None]] = []
        self._primary_registered = False
        self._registration_lock = threading.RLock()
        self._health_monitor_running = False
        self._health_monitor_lock = threading.Lock()
        self._health_monitor_stop_event = threading.Event()
        self._health_monitor_thread: Optional[threading.Thread] = None
        self._health_monitor_generation = 0
        self._last_health_recover = time.monotonic()
        self._last_keyboard_refresh = time.monotonic()
        self._session_hwnd = None
        self._session_thread = None
        self._session_reset_callback = None

        # Clean-tap detection state for the bare "alt gr" hotkey.
        self._altgr_tap_lock = threading.Lock()
        self._altgr_tap_active = False   # alt gr currently held down
        self._altgr_tap_clean = False    # no real keypress since the tap began
        self._altgr_tap_started = 0.0

    def register(
        self,
        callback: Callable[[], None],
        *,
        on_ptt_press: Optional[Callable[[], None]] = None,
        on_ptt_release: Optional[Callable[[], None]] = None,
    ) -> bool:
        """Register hotkeys with retry logic. Returns True only if primary combo registered.

        PTT callbacks are sticky: passing None keeps the previously
        stored ones (so health-monitor re-registration does not need to
        know about them). To clear PTT, set ``ptt_combo = None`` first.
        """
        with self._registration_lock:
            if on_ptt_press is not None:
                self._ptt_press_cb = on_ptt_press
            if on_ptt_release is not None:
                self._ptt_release_cb = on_ptt_release
            return self._register_locked(callback)

    def _register_locked(self, callback: Callable[[], None]) -> bool:
        """Register hotkeys while ``_registration_lock`` is held."""
        self._callback = callback
        if self._registered_combos or self._registered_backend_combos or self._registered_handlers:
            self._unregister_locked()
        else:
            self._registered_combos = []
            self._registered_backend_combos = []
            self._registered_handlers = []
            self._primary_registered = False

        for index, combo in enumerate(self.combos):
            is_primary = index == 0
            ok, backend_combo, handler = self._register_combo(combo, is_primary=is_primary)
            if ok:
                self._registered_combos.append(combo)
                self._registered_backend_combos.append(backend_combo)
                if handler is not None:
                    self._registered_handlers.append(handler)
                if is_primary:
                    self._primary_registered = True
            elif is_primary:
                # Primary combo failed - this is a fatal error. Clean up any
                # optional hooks that may have registered before the failure so
                # ``is_registered`` and health-check state stay consistent.
                self._unregister_locked()
                logger.error("Primary hotkey '%s' failed to register - this is required", combo)
                return False
            else:
                logger.warning("Optional hotkey '%s' failed to register; continuing", combo)

        # Push-to-talk is optional and never fatal: a failed PTT hook
        # must not take down the toggle hotkeys.
        if self.ptt_combo and self._ptt_press_cb and self._ptt_release_cb:
            self._register_ptt_locked()

        logger.info(
            "Hotkeys registered: %s (backend=%s)",
            self._registered_combos,
            self._registered_backend_combos,
        )
        if self._primary_registered:
            self.start_health_check()
            self.register_session_notifications()
        return self._primary_registered

    def _register_ptt_locked(self) -> None:
        """Register the push-to-talk press/release hooks (lock held).

        Uses one ``add_hotkey`` for the press edge and one with
        ``trigger_on_release=True`` for the release edge, so chords work
        exactly like the toggle combos. Bare ``alt gr`` is refused: it
        is owned by the clean-tap detector, which would double-fire.
        A PTT combo identical to a toggle combo is refused for the same
        reason (press would toggle AND start).
        """
        assert self.ptt_combo is not None
        combo = self.ptt_combo.strip()
        if _normalize_token(combo) == _ALTGR_CANONICAL:
            logger.warning(
                "PTT hotkey '%s' refused: bare alt gr is tap-detected; "
                "pick a chord instead",
                combo,
            )
            return
        toggle_norms = {
            "+".join(_normalize_token(p) for p in str(c).split("+") if p.strip())
            for c in self.combos
        }
        ptt_norm = "+".join(
            _normalize_token(p) for p in combo.split("+") if p.strip()
        )
        if ptt_norm in toggle_norms:
            logger.warning(
                "PTT hotkey '%s' refused: identical to a toggle hotkey",
                combo,
            )
            return
        candidates = _combo_candidates(combo)
        if not candidates:
            logger.error("PTT hotkey '%s' resolved to no candidates", combo)
            return
        required_modifiers = frozenset(_combo_modifiers(combo))
        for backend_combo in candidates:
            press_handler = release_handler = None

            def _press(_required: frozenset = required_modifiers) -> None:
                extra = self._pressed_modifiers() - _required
                if extra:
                    self._ptt_suppressed = True
                    logger.debug(
                        "PTT ignored: extra modifier(s) %s held", sorted(extra)
                    )
                    return
                self._ptt_suppressed = False
                self._on_ptt_press()

            try:
                press_handler = keyboard.add_hotkey(
                    backend_combo, _press, suppress=False
                )
                release_handler = keyboard.add_hotkey(
                    backend_combo,
                    self._on_ptt_release,
                    suppress=False,
                    trigger_on_release=True,
                )
            except Exception as e:
                for hook in (press_handler, release_handler):
                    if hook is not None:
                        try:
                            hook()
                        except Exception:
                            pass
                logger.warning(
                    "Failed to register PTT candidate '%s': %s",
                    backend_combo,
                    e,
                )
                continue

            def _remove(
                _press=press_handler, _release=release_handler
            ) -> None:
                for hook in (_press, _release):
                    try:
                        if hook is not None:
                            hook()
                    except Exception:
                        logger.debug("PTT unhook failed", exc_info=True)

            self._registered_ptt = (combo, backend_combo, _remove)
            logger.info(
                "PTT hotkey registered: %s (backend='%s')",
                combo,
                backend_combo,
            )
            return
        logger.error("All backend candidates exhausted for PTT hotkey '%s'", combo)

    def _on_ptt_press(self) -> None:
        if self._ptt_press_cb:
            try:
                self._ptt_press_cb()
            except Exception:
                logger.exception("Error in PTT press callback")

    def _on_ptt_release(self) -> None:
        if self._ptt_suppressed:
            # The press was rejected (extra modifiers); its release must
            # not stop a recording started by someone else.
            self._ptt_suppressed = False
            return
        if self._ptt_release_cb:
            try:
                self._ptt_release_cb()
            except Exception:
                logger.exception("Error in PTT release callback")

    def _register_combo(self, combo: str, is_primary: bool) -> Tuple[bool, str, Optional[Callable[[], None]]]:
        """Try to register a single combo across all of its backend candidates.

        Returns (success, backend_combo_used, removal_handle). On failure
        ``backend_combo_used`` is the empty string and ``removal_handle`` is None.
        """
        # Bare "alt gr" gets clean-tap detection: a plain add_hotkey() on a
        # character modifier fires for every AltGr+<char> keystroke (@ { } \),
        # which toggled recording in the middle of normal typing.
        if _normalize_token(str(combo).strip()) == _ALTGR_CANONICAL:
            ok, backend_combo, handler = self._register_altgr_tap()
            if ok:
                logger.info(
                    "Hotkey registered via clean-tap detection: %s", combo
                )
                return True, backend_combo, handler
            logger.warning(
                "alt gr tap detection unavailable; falling back to plain hotkey"
            )

        candidates = _combo_candidates(combo)
        if not candidates:
            logger.error("Hotkey '%s' resolved to no candidates; cannot register", combo)
            return False, "", None

        last_error: Optional[BaseException] = None
        for backend_combo in candidates:
            for attempt in range(MAX_RETRIES):
                try:
                    # ``keyboard.add_hotkey`` fires even when EXTRA
                    # modifiers are held (Ctrl+Shift+Alt+Y used to toggle
                    # a Ctrl+Shift+Y binding). Reject those here so the
                    # chord means exactly what it says.
                    required_modifiers = frozenset(_combo_modifiers(combo))

                    def _fired(
                        _combo: str = combo,
                        _backend: str = backend_combo,
                        _required: frozenset = required_modifiers,
                    ) -> None:
                        extra = self._pressed_modifiers() - _required
                        if extra:
                            logger.debug(
                                "Hotkey %s ignored: extra modifier(s) %s held",
                                _combo,
                                sorted(extra),
                            )
                            return
                        logger.info(
                            "Hotkey fired: %s (backend='%s')",
                            _combo,
                            _backend,
                        )
                        self._on_hotkey()

                    handler = keyboard.add_hotkey(backend_combo, _fired, suppress=False)
                    if backend_combo != combo:
                        logger.info(
                            "Hotkey registered via fallback: '%s' -> '%s'",
                            combo,
                            backend_combo,
                        )
                    else:
                        logger.info("Hotkey registered: %s", backend_combo)
                    return True, backend_combo, handler
                except Exception as e:
                    last_error = e
                    if attempt < MAX_RETRIES - 1:
                        logger.warning(
                            "Failed to register '%s' (attempt %d/%d): %s, retrying...",
                            backend_combo, attempt + 1, MAX_RETRIES, e,
                        )
                        time.sleep(RETRY_DELAY)
                    else:
                        logger.error(
                            "Failed to register backend candidate '%s' for '%s' after %d attempts: %s",
                            backend_combo, combo, MAX_RETRIES, e,
                        )
            # Move on to the next candidate only after exhausting retries on
            # the current one. This avoids hammering the OS for combos with
            # many candidates.
        if is_primary:
            logger.error(
                "All backend candidates exhausted for primary hotkey '%s': %s",
                combo,
                last_error,
            )
        else:
            logger.warning(
                "All backend candidates exhausted for optional hotkey '%s': %s",
                combo,
                last_error,
            )
        return False, "", None

    def _on_altgr_tap_event(self, event: Any) -> None:
        """Dispatch one global keyboard event to the AltGr tap detector.

        Registered via ``keyboard.hook`` (not ``keyboard.on_press`` /
        ``keyboard.on_release``): those wrappers return True for the opposite
        event type, which makes the ``keyboard`` library stop invoking every
        later handler.  That starved the hotkey-capture hook (and any other
        hook added after registration), so the Capture dialog saw no keys
        whenever bare ``alt_gr`` was one of the active hotkeys.  Returning
        None keeps the handler chain alive while still observing every event.
        """
        kind = getattr(event, "event_type", "")
        if kind == "down":
            self._on_global_key_press(event)
        elif kind == "up":
            self._on_global_key_release(event)
        return None

    def _register_altgr_tap(self) -> Tuple[bool, str, Optional[Callable[[], None]]]:
        """Register the bare "alt gr" hotkey as a clean-tap detector.

        Hooks global keyboard events and fires the toggle only when AltGr is
        pressed and released with no real (non-modifier) key pressed in
        between, within ``_ALTGR_TAP_MAX_SECONDS``.  Uses a single
        ``keyboard.hook`` handler that returns None so other hooks (hotkey
        capture, etc.) keep receiving events.

        Returns (success, backend_combo_used, removal_handle) matching the
        ``_register_combo`` contract; the removal handle unhooks the global
        listener so the existing unregister/re-register machinery keeps
        working unchanged.

        On macOS the clean-tap detector is disabled (there is no Windows-style
        AltGr emulation, and pynput reports Option directly); the caller falls
        back to a plain backend hotkey.
        """
        if _is_darwin():
            global _altgr_darwin_notice_logged
            with _altgr_darwin_notice_lock:
                should_log = not _altgr_darwin_notice_logged
                _altgr_darwin_notice_logged = True
            if should_log:
                logger.info(
                    "AltGr clean-tap detection is Windows-only; disabled on macOS"
                )
            return False, "", None

        try:
            tap_hook = keyboard.hook(self._on_altgr_tap_event)
        except Exception as e:
            logger.error("Failed to register alt gr tap hook: %s", e)
            return False, "", None

        def _remove() -> None:
            try:
                if tap_hook is not None:
                    keyboard.unhook(tap_hook)
            except Exception:
                logger.debug("alt gr tap unhook failed", exc_info=True)

        return True, f"{_ALTGR_CANONICAL} (tap)", _remove

    @staticmethod
    def _is_altgr_key(name: Optional[str]) -> bool:
        return name is not None and name.lower() in _ALTGR_KEY_NAMES

    @staticmethod
    def _pressed_modifiers() -> set[str]:
        """Base modifiers currently held, as reported by the backend.

        Used to reject a chord that fires with extra modifiers (e.g.
        Ctrl+Shift+Alt+Y for a Ctrl+Shift+Y binding). A backend that
        cannot answer yields an empty set, in which case the chord is
        accepted exactly as before.
        """
        pressed: set[str] = set()
        for base, names in _PRESSED_MODIFIER_KEYS.items():
            for name in names:
                try:
                    if keyboard.is_pressed(name):
                        pressed.add(base)
                        break
                except Exception:
                    continue
        return pressed

    def _on_global_key_press(self, event) -> None:
        name = getattr(event, "name", None)
        if self._is_altgr_key(name):
            with self._altgr_tap_lock:
                if self._altgr_tap_active:
                    return  # key auto-repeat
                self._altgr_tap_active = True
                self._altgr_tap_clean = True
                self._altgr_tap_started = time.monotonic()
            return
        # Modifier presses (ctrl/alt -- including Windows' AltGr emulation)
        # are noise; any real keypress means the user is typing an
        # AltGr+<char> combination ('@', '{', '\\') -- not toggling.
        if name is None or name.lower() not in _ALTGR_TAP_IGNORABLE_KEYS:
            with self._altgr_tap_lock:
                if self._altgr_tap_active:
                    self._altgr_tap_clean = False

    def _on_global_key_release(self, event) -> None:
        if not self._is_altgr_key(getattr(event, "name", None)):
            return  # releases of other keys never invalidate the tap
        with self._altgr_tap_lock:
            if not self._altgr_tap_active:
                return
            self._altgr_tap_active = False
            clean = self._altgr_tap_clean
            duration = time.monotonic() - self._altgr_tap_started
        if clean and duration <= _ALTGR_TAP_MAX_SECONDS:
            logger.debug("Clean alt gr tap detected (%.2fs)", duration)
            self._on_hotkey()

    def _on_hotkey(self) -> None:
        if self._callback:
            try:
                self._callback()
            except Exception:
                logger.exception("Error in hotkey callback")

    def unregister(self) -> None:
        with self._registration_lock:
            self._unregister_locked()

    def _unregister_locked(self) -> None:
        """Remove registered hotkeys while ``_registration_lock`` is held."""
        with self._health_monitor_lock:
            self._health_monitor_running = False
            self._health_monitor_generation += 1
            self._health_monitor_stop_event.set()

        registered = list(zip(
            self._registered_combos,
            self._registered_backend_combos,
            self._registered_handlers,
        ))
        self._registered_combos = []
        self._registered_backend_combos = []
        self._registered_handlers = []
        self._primary_registered = False
        ptt, self._registered_ptt = self._registered_ptt, None
        if ptt is not None:
            _, backend_combo, handler = ptt
            self._remove_hotkey("ptt", backend_combo, handler)

        # Iterate in reverse so a partial failure still leaves us in a sane
        # state and we always try to remove what was actually registered.
        for combo, backend_combo, handler in reversed(registered):
            self._remove_hotkey(combo, backend_combo, handler)

    def _remove_hotkey(self, combo: str, backend_combo: str, handler: Optional[Callable[[], None]]) -> None:
        if handler is not None:
            try:
                handler()
                logger.info("Hotkey unregistered: %s (backend='%s')", combo, backend_combo)
                return
            except Exception as e:
                logger.warning(
                    "Error removing hotkey handler for '%s' (backend='%s', handler=%r): %s; "
                    "falling back to backend combo removal",
                    combo,
                    backend_combo,
                    handler,
                    e,
                )

        if not backend_combo:
            logger.error("Cannot remove hotkey '%s': no backend combo or handler is available", combo)
            return

        try:
            keyboard.remove_hotkey(backend_combo)
            logger.info("Hotkey unregistered: %s (backend='%s')", combo, backend_combo)
        except Exception as e:
            logger.error(
                "Error removing hotkey '%s' (backend='%s'): %s",
                combo,
                backend_combo,
                e,
            )

    def register_session_notifications(self) -> None:
        """Register for Windows session unlock to re-register hotkeys after sleep."""
        if _is_darwin() or not WIN32_AVAILABLE:
            logger.debug("Windows session notifications unavailable; session notifications disabled")
            return

        if self._session_thread is not None and self._session_thread.is_alive():
            logger.debug("Session notification thread already running")
            return

        thread = threading.Thread(
            target=self._session_notification_thread,
            name="HotkeySessionNotification",
            daemon=True,
        )
        self._session_thread = thread
        thread.start()

    def _session_notification_thread(self) -> None:
        """Create the session-notification window on the same thread that pumps it."""
        pythoncom = None
        try:
            import pythoncom

            pythoncom.CoInitialize()
            wc = win32gui.WNDCLASS()
            wc.lpfnWndProc = self._session_wnd_proc
            wc.lpszClassName = "HotkeyManagerSessionNotification"
            wc.hInstance = win32api.GetModuleHandle(None)
            hwnd = win32gui.CreateWindow(
                win32gui.RegisterClass(wc),
                wc.lpszClassName, 0, 0, 0, 0, 0, 0, 0,
                wc.hInstance, None
            )
            self._session_hwnd = hwnd
            win32ts.WTSRegisterSessionNotification(
                hwnd,
                win32ts.NOTIFY_FOR_THIS_SESSION
            )
            logger.info("Session notifications registered for hotkey recovery")
            pythoncom.PumpMessages()
        except Exception:
            logger.exception("Could not register session notifications")
        finally:
            if self._session_hwnd is not None:
                try:
                    win32ts.WTSUnRegisterSessionNotification(self._session_hwnd)
                except Exception:
                    pass
                try:
                    win32gui.DestroyWindow(self._session_hwnd)
                except Exception:
                    pass
                self._session_hwnd = None
            if pythoncom is not None:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

    def _session_wnd_proc(self, hwnd, msg, wparam, lparam) -> int:
        """Window procedure for session notifications."""
        if self._is_session_resume_event(msg, wparam):
            logger.info("Windows session/power event requested hotkey recovery")
            self._reregister(reason="Windows session/power event")
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    def _is_session_resume_event(self, msg: int, wparam: int) -> bool:
        return (
            (msg == WM_WTSSESSION_CHANGE and wparam == WTS_SESSION_UNLOCK)
            or (
                msg == WM_POWERBROADCAST
                and wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND)
            )
        )

    def _reset_keyboard_state(self) -> None:
        """Clear keyboard's internal pressed-key state after Windows lock/sleep.

        Windows sometimes swallows key-up events during lock/unlock and sleep.
        The keyboard library then believes a key is still held down. On Windows,
        the low-level hook can also be invalidated; ``listener.init()`` reinstalls
        that hook via the keyboard package's Windows backend.

        On macOS the pynput backend clears its own pressed-key tracking.
        """
        if _is_darwin():
            reset = getattr(keyboard, "reset_state", None)
            if callable(reset):
                try:
                    reset()
                except Exception:
                    logger.exception("Failed to reset keyboard internal state")
            return

        try:
            lock = getattr(keyboard, "_pressed_events_lock", None)
            pressed_events = getattr(keyboard, "_pressed_events", None)
            if lock is not None and pressed_events is not None:
                with lock:
                    pressed_events.clear()

            logically_pressed = getattr(keyboard, "_logically_pressed_keys", None)
            if logically_pressed is not None:
                logically_pressed.clear()

            listener = getattr(keyboard, "_listener", None)
            if listener is not None:
                init = getattr(listener, "init", None)
                if callable(init):
                    init()
                else:
                    for state_name in ("active_modifiers", "modifier_states"):
                        state = getattr(listener, state_name, None)
                        if state is not None:
                            state.clear()

                    start = getattr(listener, "start_if_necessary", None)
                    if callable(start):
                        start()
        except Exception:
            logger.exception("Failed to reset keyboard internal state")

    def _keyboard_listener_alive(self) -> bool:
        if _is_darwin():
            alive = getattr(keyboard, "listener_alive", None)
            if callable(alive):
                try:
                    return bool(alive())
                except Exception:
                    logger.exception("Failed to inspect keyboard listener state")
                    return True
            return True

        listener = getattr(keyboard, "_listener", None)
        if listener is None:
            return True

        is_alive = getattr(listener, "is_alive", None)
        if callable(is_alive):
            try:
                return bool(is_alive())
            except Exception:
                logger.exception("Failed to inspect keyboard listener state")
                return True

        return True

    def _refresh_keyboard_hook(self) -> None:
        """Lightweight refresh for long-running sessions.

        The periodic full re-registration below is intentionally heavier. This
        method only clears stale key state and reinstalls the low-level hook,
        which is enough for the common "hook went dead after hours" failure mode.
        """
        if _is_darwin():
            if not self._keyboard_listener_alive():
                logger.warning("Hotkey health: keyboard listener is not alive; restarting")
                restart = getattr(keyboard, "restart_listener", None)
                if callable(restart):
                    try:
                        restart()
                    except Exception:
                        logger.exception("Failed to restart macOS keyboard listener")
                return
            self._reset_keyboard_state()
            return

        if not self._keyboard_listener_alive():
            logger.warning("Hotkey health: keyboard listener is not alive")
        self._reset_keyboard_state()

    def start_health_check(self) -> None:
        """Start background thread to periodically verify and re-register hotkeys."""
        with self._health_monitor_lock:
            if self._health_monitor_thread is not None and self._health_monitor_thread.is_alive():
                if self._health_monitor_running:
                    logger.debug("Hotkey health monitor already running")
                    return
                logger.debug("Restarting hotkey health monitor thread")
                self._health_monitor_generation += 1
                self._health_monitor_running = True
                self._health_monitor_stop_event.set()
                return

            self._health_monitor_generation += 1
            generation = self._health_monitor_generation
            self._health_monitor_running = True
            self._health_monitor_stop_event.clear()
            self._last_health_recover = time.monotonic()
            thread = threading.Thread(
                target=self._health_monitor,
                args=(generation,),
                name="HotkeyHealthMonitor",
                daemon=True,
            )
            self._health_monitor_thread = thread
            thread.start()

    def _health_monitor(self, generation: Optional[int] = None) -> None:
        """Monitor hotkey health and force-refresh the OS hook periodically."""
        if generation is None:
            with self._health_monitor_lock:
                generation = self._health_monitor_generation

        while True:
            with self._health_monitor_lock:
                running = self._health_monitor_running
                current_generation = self._health_monitor_generation

            if generation != current_generation:
                return
            if not running:
                if self._health_monitor_stop_event.wait(1.0):
                    self._health_monitor_stop_event.clear()
                continue

            if self._health_monitor_stop_event.wait(HEALTH_CHECK_INTERVAL):
                self._health_monitor_stop_event.clear()
                continue

            try:
                now = time.monotonic()
                with self._registration_lock:
                    primary_registered = self._primary_registered
                    last_health_recover = self._last_health_recover
                    last_keyboard_refresh = self._last_keyboard_refresh
                    registered_combos = list(self._registered_combos)

                should_recover = not primary_registered
                if not should_recover:
                    should_recover = (
                        now - last_health_recover
                        >= FORCED_REREGISTER_INTERVAL
                    )
                if should_recover:
                    if not self._begin_health_recover(generation, now):
                        continue
                    logger.warning("Hotkey health: refreshing keyboard hooks")
                    self._reregister(reason="health monitor")
                    self.start_health_check()
                    return
                else:
                    if now - last_keyboard_refresh >= HOOK_REFRESH_INTERVAL:
                        logger.debug("Hotkey health: refreshing keyboard hook")
                        with self._registration_lock:
                            self._last_keyboard_refresh = now
                        self._refresh_keyboard_hook()
                    logger.debug("Hotkey health: OK, registered=%s", registered_combos)
            except Exception:
                logger.exception("Hotkey health monitor failed")

    def _begin_health_recover(self, generation: int, now: float) -> bool:
        with self._health_monitor_lock:
            if not self._health_monitor_running or generation != self._health_monitor_generation:
                return False
            self._health_monitor_running = False
            self._last_health_recover = now
            self._last_keyboard_refresh = now
            return True

    def _reregister(self, reason: str = "manual") -> None:
        """Re-register hotkeys to recover from corruption."""
        with self._registration_lock:
            if self._callback:
                try:
                    self.unregister()
                    self._reset_keyboard_state()
                    time.sleep(0.5)
                    if self.register(self._callback):
                        logger.info("Hotkey re-registration successful (%s)", reason)
                    else:
                        logger.error("Hotkey re-registration failed (%s)", reason)
                except Exception:
                    logger.exception("Hotkey re-registration failed (%s)", reason)

    @property
    def is_registered(self) -> bool:
        with self._registration_lock:
            return self._primary_registered

    @property
    def registered_combos(self) -> List[str]:
        with self._registration_lock:
            return list(self._registered_combos)


# ---------------------------------------------------------------------------
# macOS permission helpers (used by main.py; no-ops on other platforms)
# ---------------------------------------------------------------------------


def ensure_accessibility(prompt: bool = True) -> bool:
    """Ensure the app is trusted for Accessibility on macOS.

    Global event taps and synthetic keys need Accessibility permission on
    macOS. Returns True on non-macOS platforms or when PyObjC is unavailable
    (best-effort). Imports ApplicationServices lazily so Windows/Linux tests
    never touch PyObjC.
    """
    if not _is_darwin():
        return True
    try:
        from ApplicationServices import AXIsProcessTrustedWithOptions
    except Exception:
        logger.debug(
            "ApplicationServices unavailable; cannot check Accessibility permission",
            exc_info=True,
        )
        return True
    try:
        if not prompt:
            try:
                from ApplicationServices import AXIsProcessTrusted

                return bool(AXIsProcessTrusted())
            except Exception:
                pass
        try:
            from ApplicationServices import kAXTrustedCheckOptionPrompt
        except Exception:
            kAXTrustedCheckOptionPrompt = "AXTrustedCheckOptionPrompt"
        options = {kAXTrustedCheckOptionPrompt: bool(prompt)}
        return bool(AXIsProcessTrustedWithOptions(options))
    except Exception:
        logger.debug("Failed to check Accessibility permission", exc_info=True)
        return True


def ensure_input_monitoring(prompt: bool = True) -> bool:
    """Ensure the app may listen to global keyboard events on macOS.

    Uses Quartz's CGPreflightListenEventAccess / CGRequestListenEventAccess
    when available. Returns True on non-macOS platforms or when the API is
    unavailable (best-effort).
    """
    if not _is_darwin():
        return True
    try:
        import Quartz
    except Exception:
        logger.debug(
            "Quartz unavailable; cannot check Input Monitoring permission",
            exc_info=True,
        )
        return True
    try:
        preflight = getattr(Quartz, "CGPreflightListenEventAccess", None)
        if callable(preflight):
            try:
                if preflight():
                    return True
            except Exception:
                logger.debug("CGPreflightListenEventAccess failed", exc_info=True)
            if not prompt:
                return False
        request = getattr(Quartz, "CGRequestListenEventAccess", None)
        if callable(request):
            try:
                return bool(request())
            except Exception:
                logger.debug("CGRequestListenEventAccess failed", exc_info=True)
        return True
    except Exception:
        logger.debug("Failed to check Input Monitoring permission", exc_info=True)
        return True


def permission_hint() -> str:
    """Human-readable macOS permission hint for logs (empty elsewhere)."""
    if not _is_darwin():
        return ""
    return (
        "macOS global hotkeys require Accessibility and Input Monitoring "
        "permission: open System Settings > Privacy & Security > Accessibility "
        "and Input Monitoring, enable the app running SpeechRecognitionSystem, "
        "then restart it."
    )
