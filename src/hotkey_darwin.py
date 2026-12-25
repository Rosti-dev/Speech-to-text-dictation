"""macOS global hotkey backend using pynput (Quartz), without root.

This module exposes the subset of the ``keyboard`` package API used by
``src.hotkey``:

* ``add_hotkey(combo, callback, suppress=False, trigger_on_release=False)``
* ``remove_hotkey(handle_or_combo)``
* ``unhook(handle)``
* ``hook(callback) -> handle``
* ``on_press(callback)`` / ``on_release(callback)``
* ``is_pressed(name)``
* ``listener_alive() -> bool``
* ``restart_listener()`` / ``reset_state()`` (health monitor support)

pynput/Quartz is imported lazily when the pynput runtime is created or
started (inside ``DarwinBackend._create_runtime`` / ``_PynputRuntime``), so
importing this module (or ``src.hotkey`` on Windows) never touches pynput.

The chord/capture logic lives in :class:`HotkeyEngine`, which has no pynput
dependency. Tests (and anything else) can drive it directly with fake key
objects:

    engine = HotkeyEngine()
    engine.add_hotkey("ctrl+alt+f9", callback)
    engine.process_press(FakeKey("ctrl_l"))
    engine.process_press(FakeKey("alt_l"))
    engine.process_press(FakeKey("f9"))
    engine.process_release(FakeKey("f9"))
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Set

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Canonical key names
# ---------------------------------------------------------------------------

# pynput Key member name -> canonical hotkey event name.
# macOS pynput maps right Option (vk 0x3D) to Key.alt_gr because alt_r and
# alt_gr share the same virtual keycode and the later enum member wins. We
# MUST report it as "right option", never "alt gr" / "right alt".
_CANONICAL_KEY_NAME_MAP: Dict[str, str] = {
    "alt": "option",
    "alt_l": "left option",
    "alt_r": "right option",
    "alt_gr": "right option",
    "ctrl": "ctrl",
    "ctrl_l": "left ctrl",
    "ctrl_r": "right ctrl",
    "shift": "shift",
    "shift_l": "left shift",
    "shift_r": "right shift",
    "cmd": "windows",
    "cmd_l": "left windows",
    "cmd_r": "right windows",
    "esc": "esc",
    "space": "space",
    "enter": "enter",
    "tab": "tab",
    "backspace": "backspace",
    "delete": "delete",
    "insert": "insert",
    "home": "home",
    "end": "end",
    "page_up": "page up",
    "page_down": "page down",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "caps_lock": "caps lock",
    "print_screen": "print screen",
    "scroll_lock": "scroll lock",
    "pause": "pause",
    "menu": "menu",
    "num_lock": "num lock",
}

for _fkey_index in range(1, 21):
    _CANONICAL_KEY_NAME_MAP[f"f{_fkey_index}"] = f"f{_fkey_index}"
del _fkey_index

# Canonical modifier base names (used by both parsing and event reporting).
_MODIFIER_BASE: Dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "left ctrl": "ctrl",
    "right ctrl": "ctrl",
    "shift": "shift",
    "left shift": "shift",
    "right shift": "shift",
    "alt": "alt",
    "left alt": "alt",
    "right alt": "alt",
    "alt gr": "alt",
    "altgr": "alt",
    "alt_gr": "alt",
    "option": "alt",
    "left option": "alt",
    "right option": "alt",
    "windows": "windows",
    "win": "windows",
    "cmd": "windows",
    "command": "windows",
    "super": "windows",
    "meta": "windows",
    "left windows": "windows",
    "right windows": "windows",
}

_CANONICAL_NAMES: Set[str] = set(_CANONICAL_KEY_NAME_MAP.values()) | set(
    _MODIFIER_BASE
)

# Named (multi-character) trigger keys accepted in combos. Anything else
# multi-character raises ValueError so HotkeyManager can try the next
# candidate from _combo_candidates().
_NAMED_KEYS: FrozenSet[str] = frozenset({
    "esc",
    "space",
    "enter",
    "tab",
    "backspace",
    "delete",
    "insert",
    "home",
    "end",
    "page up",
    "page down",
    "up",
    "down",
    "left",
    "right",
    "caps lock",
    "print screen",
    "scroll lock",
    "pause",
    "menu",
    "num lock",
    *[f"f{i}" for i in range(1, 21)],
})

# Layout-independent textual names for punctuation that hotkey.py's
# _SYMBOL_FALLBACKS may try. Single-character tokens are always accepted.
_NAMED_KEY_ALIASES: Dict[str, str] = {
    "escape": "esc",
    "return": "enter",
    "comma": ",",
    "period": ".",
    "slash": "/",
    "divide": "/",
    "semicolon": ";",
    "apostrophe": "'",
    "quoteright": "'",
    "grave": "`",
    "minus": "-",
    "equals": "=",
    "backslash": "\\",
    "open bracket": "[",
    "close bracket": "]",
    "spacebar": "space",
    "del": "delete",
    "pgup": "page up",
    "pgdn": "page down",
}

# macOS (ANSI) virtual keycodes -> base key token. pynput's KeyCode.vk on
# Darwin is the Carbon virtual keycode (e.g. 4 -> h, 101 -> f9).
_VK_NAMES: Dict[int, str] = {
    0: "a", 1: "s", 2: "d", 3: "f", 4: "h", 5: "g", 6: "z", 7: "x",
    8: "c", 9: "v", 11: "b", 12: "q", 13: "w", 14: "e", 15: "r",
    16: "y", 17: "t", 18: "1", 19: "2", 20: "3", 21: "4", 22: "6",
    23: "5", 24: "=", 25: "9", 26: "7", 27: "-", 28: "8", 29: "0",
    30: "]", 31: "o", 32: "u", 33: "[", 34: "i", 35: "p", 36: "enter",
    37: "l", 38: "j", 39: "'", 40: "k", 41: ";", 42: "\\", 43: ",",
    44: "/", 45: "n", 46: "m", 47: ".", 48: "tab", 49: "space",
    50: "`", 51: "backspace", 53: "esc",
    54: "right windows", 55: "left windows", 56: "left shift",
    57: "caps lock", 58: "left option", 59: "left ctrl",
    60: "right shift", 61: "right option", 62: "right ctrl",
    115: "home", 119: "end", 116: "page up", 121: "page down",
    117: "delete", 114: "insert", 123: "left", 124: "right",
    125: "down", 126: "up",
    122: "f1", 120: "f2", 99: "f3", 118: "f4", 96: "f5", 97: "f6",
    98: "f7", 100: "f8", 101: "f9", 109: "f10", 103: "f11", 111: "f12",
    105: "f13", 107: "f14", 113: "f15", 106: "f16", 64: "f17",
    79: "f18", 80: "f19", 90: "f20",
}

# is_pressed() modifier queries -> (base, side). Note "right alt" and
# "alt gr" are deliberately NOT aliases for right Option.
_MODIFIER_QUERIES: Dict[str, tuple] = {
    "ctrl": ("ctrl", None),
    "control": ("ctrl", None),
    "left ctrl": ("ctrl", "left"),
    "right ctrl": ("ctrl", "right"),
    "shift": ("shift", None),
    "left shift": ("shift", "left"),
    "right shift": ("shift", "right"),
    "alt": ("alt", None),
    "option": ("alt", None),
    "left alt": ("alt", "left"),
    "left option": ("alt", "left"),
    "right option": ("alt", "right"),
    "windows": ("windows", None),
    "win": ("windows", None),
    "cmd": ("windows", None),
    "command": ("windows", None),
    "super": ("windows", None),
    "meta": ("windows", None),
    "left windows": ("windows", "left"),
    "left cmd": ("windows", "left"),
    "left command": ("windows", "left"),
    "right windows": ("windows", "right"),
    "right cmd": ("windows", "right"),
    "right command": ("windows", "right"),
}


def _canonical_from_name(raw_name: Any) -> Optional[str]:
    if not isinstance(raw_name, str):
        return None
    name = " ".join(raw_name.strip().lower().split())
    if not name:
        return None
    mapped = _CANONICAL_KEY_NAME_MAP.get(name)
    if mapped:
        return mapped
    # Alternate spellings that should never leak out of the backend.
    if name in ("alt gr", "altgr", "right alt"):
        return "right option"
    if name == "left alt":
        return "left option"
    if name in ("alt", "option"):
        return "option"
    if name in _CANONICAL_NAMES:
        return name
    spaced = name.replace("_", " ")
    if spaced in _CANONICAL_NAMES:
        return spaced
    if spaced in ("alt gr",):
        return "right option"
    return spaced or None


def _modifier_side(canonical: str) -> Optional[str]:
    if canonical.startswith("left "):
        return "left"
    if canonical.startswith("right "):
        return "right"
    return None


# ---------------------------------------------------------------------------
# Key description (pynput objects and test fakes, duck-typed)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _KeyInfo:
    key_id: Any
    canonical: str
    base: Optional[str]
    side: Optional[str]
    primary_tokens: FrozenSet[str]
    char_token: Optional[str]
    vk: int


def _extract_vk(key: Any) -> Optional[int]:
    if key is None:
        return None
    vk = getattr(key, "vk", None)
    if isinstance(vk, int) and not isinstance(vk, bool):
        return vk
    # pynput Key enum members hold a KeyCode in .value.
    value = getattr(key, "value", None)
    if value is not None:
        vk = getattr(value, "vk", None)
        if isinstance(vk, int) and not isinstance(vk, bool):
            return vk
    return None


def _is_media_key(key: Any) -> bool:
    if getattr(key, "_is_media", None):
        return True
    value = getattr(key, "value", None)
    return bool(getattr(value, "_is_media", None))


def _key_info_from_name(key: Any, raw_name: str) -> _KeyInfo:
    canonical = _canonical_from_name(raw_name) or ""
    vk = _extract_vk(key if not isinstance(key, str) else None)
    base = _MODIFIER_BASE.get(canonical)
    side = _modifier_side(canonical) if base is not None else None
    if canonical == "option":
        side = None
    if vk is not None:
        key_id: Any = ("media" if _is_media_key(key) else "vk", vk)
    elif canonical:
        key_id = ("name", canonical)
    else:
        key_id = ("anon", id(key))
    primary = frozenset({canonical}) if canonical else frozenset()
    return _KeyInfo(
        key_id=key_id,
        canonical=canonical,
        base=base,
        side=side,
        primary_tokens=primary,
        char_token=None,
        vk=vk if vk is not None else 0,
    )


def _describe_key(key: Any) -> _KeyInfo:
    if isinstance(key, str):
        return _key_info_from_name(key, key)

    raw_name = getattr(key, "name", None)
    if isinstance(raw_name, str) and raw_name:
        return _key_info_from_name(key, raw_name)

    # KeyCode-like object: prefer the physical virtual keycode identity.
    vk = _extract_vk(key)
    char = getattr(key, "char", None)
    vk_name = _VK_NAMES.get(vk) if isinstance(vk, int) else None

    char_token: Optional[str] = None
    if isinstance(char, str) and len(char) == 1:
        if char == " ":
            char_token = "space"
        elif char.isprintable() and not char.isspace():
            char_token = char.lower()

    canonical = vk_name or char_token or ""
    base = _MODIFIER_BASE.get(canonical) if canonical else None
    side = _modifier_side(canonical) if base is not None else None

    # Only the physical vk token is a primary identity; the produced char is
    # a separate, Option-sensitive fallback (see _key_matches_token).
    primary: Set[str] = set()
    if vk_name:
        primary.add(vk_name)

    if vk is not None:
        key_id = ("vk", vk)
    elif char_token:
        key_id = ("char", char_token)
    else:
        key_id = ("anon", id(key))

    return _KeyInfo(
        key_id=key_id,
        canonical=canonical,
        base=base,
        side=side,
        primary_tokens=frozenset(primary),
        char_token=char_token,
        vk=vk if vk is not None else 0,
    )


def _key_matches_token(
    info: _KeyInfo,
    token: str,
    pressed_bases: Set[str],
    required_modifiers: FrozenSet[str],
) -> bool:
    if info.base is not None:
        return False
    if token in info.primary_tokens:
        return True
    if info.char_token is not None and token == info.char_token:
        # Option transforms the produced character, so the character is not
        # a reliable identity while Option is part of / held during the chord.
        if "alt" in pressed_bases or "alt" in required_modifiers:
            return False
        return True
    return False


# ---------------------------------------------------------------------------
# Combo parsing
# ---------------------------------------------------------------------------


def _combo_key(combo: str) -> str:
    parts = [
        " ".join(part.strip().lower().split())
        for part in str(combo).strip().split("+")
        if part.strip()
    ]
    return "+".join(parts)


def _normalize_trigger_token(token: str) -> str:
    t = " ".join(str(token).strip().lower().split())
    if not t:
        raise ValueError("Empty key token in hotkey combo")
    if t in _NAMED_KEY_ALIASES:
        return _NAMED_KEY_ALIASES[t]
    if t in _NAMED_KEYS:
        return t
    if len(t) == 1 and t.isprintable() and not t.isspace():
        return t
    raise ValueError(f"Unknown key token: '{token}'")


def _parse_combo(combo: str) -> tuple[FrozenSet[str], Optional[str]]:
    raw = str(combo).strip() if combo is not None else ""
    if not raw:
        raise ValueError("Empty hotkey combo")
    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"Empty hotkey combo: '{combo}'")
    modifiers: Set[str] = set()
    trigger: Optional[str] = None
    for part in parts:
        norm = " ".join(part.lower().split())
        base = _MODIFIER_BASE.get(norm)
        if base is not None:
            modifiers.add(base)
            continue
        token = _normalize_trigger_token(norm)
        if trigger is not None:
            raise ValueError(
                f"Hotkey '{combo}' has multiple trigger keys ('{trigger}', '{token}')"
            )
        trigger = token
    if trigger is None and not modifiers:
        raise ValueError(f"Hotkey '{combo}' has no keys")
    return frozenset(modifiers), trigger


# ---------------------------------------------------------------------------
# Events and handles
# ---------------------------------------------------------------------------


class KeyEvent:
    """Event object matching the attributes used by ``hotkey.py``."""

    __slots__ = ("name", "event_type", "scan_code", "time")

    def __init__(
        self, name: str, event_type: str, scan_code: int, time: float
    ) -> None:
        self.name = name
        self.event_type = event_type
        self.scan_code = int(scan_code)
        self.time = float(time)

    def __repr__(self) -> str:
        return (
            f"KeyEvent(name={self.name!r}, event_type={self.event_type!r}, "
            f"scan_code={self.scan_code!r}, time={self.time!r})"
        )


class _HotkeyHandle:
    __slots__ = ("_engine", "_hotkey_id", "combo")

    def __init__(self, engine: "HotkeyEngine", hotkey_id: int, combo: str) -> None:
        self._engine = engine
        self._hotkey_id = hotkey_id
        self.combo = combo

    def __call__(self) -> None:
        self._engine.remove_hotkey(self)

    def __repr__(self) -> str:
        return f"<HotkeyHandle combo={self.combo!r} id={self._hotkey_id}>"


class _HookHandle:
    __slots__ = ("_engine", "_hook_id")

    def __init__(self, engine: "HotkeyEngine", hook_id: int) -> None:
        self._engine = engine
        self._hook_id = hook_id

    def __call__(self) -> None:
        self._engine.unhook(self)


class _Hotkey:
    __slots__ = (
        "id",
        "combo",
        "combo_key",
        "modifiers",
        "trigger",
        "callback",
        "trigger_on_release",
        "fired_keys",
        "armed_keys",
        "armed_modifier_only",
    )

    def __init__(
        self,
        hotkey_id: int,
        combo: str,
        combo_key: str,
        modifiers: FrozenSet[str],
        trigger: Optional[str],
        callback: Callable[[], None],
        trigger_on_release: bool,
    ) -> None:
        self.id = hotkey_id
        self.combo = combo
        self.combo_key = combo_key
        self.modifiers = modifiers
        self.trigger = trigger
        self.callback = callback
        self.trigger_on_release = trigger_on_release
        self.fired_keys: Set[Any] = set()
        self.armed_keys: Set[Any] = set()
        self.armed_modifier_only = False


# ---------------------------------------------------------------------------
# Chord engine (no pynput dependency)
# ---------------------------------------------------------------------------


class HotkeyEngine:
    """Thread-safe chord/hook engine driven by raw key press/release events.

    Test fakes can call :meth:`process_press` and :meth:`process_release` with
    any object exposing pynput-like ``name`` (Key enum) or ``vk``/``char``
    (KeyCode) attributes.
    """

    def __init__(self, clock: Optional[Callable[[], float]] = None) -> None:
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._hotkeys: Dict[int, _Hotkey] = {}
        self._hotkey_seq = 0
        self._hooks: Dict[int, Callable[[KeyEvent], Any]] = {}
        self._hook_seq = 0
        self._pressed: Dict[Any, _KeyInfo] = {}

    # -- registration ------------------------------------------------------

    def add_hotkey(
        self,
        combo: str,
        callback: Callable[[], None],
        suppress: bool = False,
        trigger_on_release: bool = False,
    ) -> _HotkeyHandle:
        if not callable(callback):
            raise TypeError("callback must be callable")
        modifiers, trigger = _parse_combo(combo)
        combo_str = str(combo)
        with self._lock:
            self._hotkey_seq += 1
            hotkey_id = self._hotkey_seq
            hk = _Hotkey(
                hotkey_id=hotkey_id,
                combo=combo_str,
                combo_key=_combo_key(combo_str),
                modifiers=modifiers,
                trigger=trigger,
                callback=callback,
                trigger_on_release=bool(trigger_on_release),
            )
            self._hotkeys[hotkey_id] = hk
        return _HotkeyHandle(self, hotkey_id, combo_str)

    def remove_hotkey(self, handle_or_combo: Any) -> None:
        with self._lock:
            hotkey_id = getattr(handle_or_combo, "_hotkey_id", None)
            if isinstance(hotkey_id, int):
                self._hotkeys.pop(hotkey_id, None)
                return
            if isinstance(handle_or_combo, str):
                key = _combo_key(handle_or_combo)
                for hid, hk in list(self._hotkeys.items()):
                    if hk.combo_key == key:
                        del self._hotkeys[hid]

    def hook(self, callback: Callable[[KeyEvent], Any]) -> _HookHandle:
        if not callable(callback):
            raise TypeError("callback must be callable")
        with self._lock:
            self._hook_seq += 1
            hook_id = self._hook_seq
            self._hooks[hook_id] = callback
        return _HookHandle(self, hook_id)

    def unhook(self, handle: Any) -> None:
        hook_id = getattr(handle, "_hook_id", None)
        with self._lock:
            if isinstance(hook_id, int):
                self._hooks.pop(hook_id, None)

    def on_press(self, callback: Callable[[KeyEvent], Any]) -> _HookHandle:
        if not callable(callback):
            raise TypeError("callback must be callable")

        def _down(event: KeyEvent) -> Any:
            if event.event_type == "down":
                return callback(event)
            return None

        return self.hook(_down)

    def on_release(self, callback: Callable[[KeyEvent], Any]) -> _HookHandle:
        if not callable(callback):
            raise TypeError("callback must be callable")

        def _up(event: KeyEvent) -> Any:
            if event.event_type == "up":
                return callback(event)
            return None

        return self.hook(_up)

    # -- queries -----------------------------------------------------------

    def is_pressed(self, name: str) -> bool:
        if not isinstance(name, str):
            return False
        q = " ".join(name.strip().lower().split())
        if not q:
            return False
        with self._lock:
            query = _MODIFIER_QUERIES.get(q)
            if query is not None:
                base, side = query
                for info in self._pressed.values():
                    if info.base != base:
                        continue
                    if side is None or info.side is None or info.side == side:
                        return True
                return False
            token = self._normalize_query_token(q)
            if token is None:
                return False
            pressed_bases = self._pressed_bases_locked()
            for info in self._pressed.values():
                if info.base is not None:
                    continue
                if token in info.primary_tokens:
                    return True
                if info.char_token is not None and token == info.char_token:
                    if "alt" not in pressed_bases:
                        return True
            return False

    @staticmethod
    def _normalize_query_token(q: str) -> Optional[str]:
        if q in _NAMED_KEYS:
            return q
        if q in _NAMED_KEY_ALIASES:
            return _NAMED_KEY_ALIASES[q]
        if len(q) == 1 and q.isprintable() and not q.isspace():
            return q
        return None

    # -- event processing --------------------------------------------------

    def process_press(self, key: Any) -> KeyEvent:
        callbacks: List[Callable[[], None]] = []
        with self._lock:
            info = _describe_key(key)
            if info.key_id not in self._pressed:
                self._pressed[info.key_id] = info
                bases = self._pressed_bases_locked()
                self._evaluate_press_locked(bases, callbacks)
            event = self._make_event(info, "down")
            handlers = list(self._hooks.values())
        self._run_callbacks(callbacks)
        self._run_hooks(handlers, event)
        return event

    def process_release(self, key: Any) -> KeyEvent:
        callbacks: List[Callable[[], None]] = []
        with self._lock:
            info = _describe_key(key)
            stored = self._pressed.pop(info.key_id, None)
            event_info = stored if stored is not None else info
            if stored is not None:
                bases = self._pressed_bases_locked()
                for hk in self._hotkeys.values():
                    if hk.trigger is None:
                        if hk.armed_modifier_only and bases != hk.modifiers:
                            hk.armed_modifier_only = False
                            callbacks.append(hk.callback)
                    else:
                        if hk.trigger_on_release and info.key_id in hk.armed_keys:
                            hk.armed_keys.discard(info.key_id)
                            callbacks.append(hk.callback)
                        else:
                            hk.armed_keys.discard(info.key_id)
                        hk.fired_keys.discard(info.key_id)
            event = self._make_event(event_info, "up")
            handlers = list(self._hooks.values())
        self._run_callbacks(callbacks)
        self._run_hooks(handlers, event)
        return event

    def reset_state(self) -> None:
        with self._lock:
            self._pressed.clear()
            for hk in self._hotkeys.values():
                hk.fired_keys.clear()
                hk.armed_keys.clear()
                hk.armed_modifier_only = False

    # -- internals ---------------------------------------------------------

    def _pressed_bases_locked(self) -> Set[str]:
        return {info.base for info in self._pressed.values() if info.base}

    def _evaluate_press_locked(
        self, bases: Set[str], callbacks: List[Callable[[], None]]
    ) -> None:
        for hk in self._hotkeys.values():
            if hk.trigger is None:
                if bases == hk.modifiers:
                    hk.armed_modifier_only = True
                else:
                    hk.armed_modifier_only = False
                continue
            for key_id, key_info in self._pressed.items():
                if key_info.base is not None:
                    continue
                if not _key_matches_token(
                    key_info, hk.trigger, bases, hk.modifiers
                ):
                    continue
                if bases != hk.modifiers:
                    continue
                if hk.trigger_on_release:
                    if key_id not in hk.armed_keys:
                        hk.armed_keys.add(key_id)
                else:
                    if key_id not in hk.fired_keys:
                        hk.fired_keys.add(key_id)
                        callbacks.append(hk.callback)

    def _make_event(self, info: _KeyInfo, event_type: str) -> KeyEvent:
        return KeyEvent(
            name=info.canonical,
            event_type=event_type,
            scan_code=int(info.vk),
            time=float(self._clock()),
        )

    @staticmethod
    def _run_callbacks(callbacks: List[Callable[[], None]]) -> None:
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logger.exception("Error in hotkey callback")

    @staticmethod
    def _run_hooks(
        handlers: List[Callable[[KeyEvent], Any]], event: KeyEvent
    ) -> None:
        for handler in handlers:
            try:
                result = handler(event)
            except Exception:
                logger.exception("Error in keyboard hook callback")
                continue
            # Match the keyboard package: a truthy hook stops later hooks.
            if result:
                break


# ---------------------------------------------------------------------------
# pynput runtime (lazy import) and backend wrapper
# ---------------------------------------------------------------------------


class _PynputRuntime:
    """Owns the pynput Listener thread. Imports pynput lazily on creation."""

    def __init__(self, engine: HotkeyEngine) -> None:
        from pynput import keyboard as pynput_keyboard

        self._pynput_keyboard = pynput_keyboard
        self.engine = engine
        self._listener = None
        self._start_lock = threading.RLock()

    def start(self) -> None:
        with self._start_lock:
            listener = self._listener
            if listener is not None:
                try:
                    if listener.is_alive():
                        return
                except Exception:
                    pass
            new_listener = self._pynput_keyboard.Listener(
                on_press=self._on_press,
                on_release=self._on_release,
            )
            try:
                new_listener.daemon = True
            except Exception:
                pass
            self._listener = new_listener
            new_listener.start()

    def stop(self) -> None:
        with self._start_lock:
            listener = self._listener
            self._listener = None
        if listener is not None:
            try:
                listener.stop()
            except Exception:
                logger.debug("Error stopping pynput listener", exc_info=True)
            try:
                listener.join(timeout=1.0)
            except Exception:
                logger.debug("Error joining pynput listener", exc_info=True)

    def is_alive(self) -> bool:
        with self._start_lock:
            listener = self._listener
        if listener is None:
            return False
        try:
            return bool(listener.is_alive())
        except Exception:
            return False

    def _on_press(self, key: Any) -> None:
        try:
            self.engine.process_press(key)
        except Exception:
            logger.exception("Error processing macOS key press")
        return None

    def _on_release(self, key: Any) -> None:
        try:
            self.engine.process_release(key)
        except Exception:
            logger.exception("Error processing macOS key release")
        return None


class DarwinBackend:
    """Combines the pure engine with the lazily created pynput runtime."""

    def __init__(
        self,
        engine: Optional[HotkeyEngine] = None,
        runtime_factory: Optional[Callable[[HotkeyEngine], Any]] = None,
    ) -> None:
        self.engine = engine if engine is not None else HotkeyEngine()
        self._runtime_factory = runtime_factory
        self._runtime: Any = None
        self._listener_lock = threading.RLock()

    def _create_runtime(self) -> Any:
        if self._runtime_factory is not None:
            return self._runtime_factory(self.engine)
        return _PynputRuntime(self.engine)

    def _ensure_listener(self) -> None:
        with self._listener_lock:
            runtime = self._runtime
            if runtime is not None:
                try:
                    if runtime.is_alive():
                        return
                except Exception:
                    pass
            runtime = self._create_runtime()
            self._runtime = runtime
            try:
                runtime.start()
            except Exception:
                self._runtime = None
                raise

    def listener_alive(self) -> bool:
        with self._listener_lock:
            runtime = self._runtime
        if runtime is None:
            return False
        try:
            return bool(runtime.is_alive())
        except Exception:
            logger.debug("Failed to inspect macOS keyboard listener", exc_info=True)
            return False

    def restart_listener(self) -> bool:
        with self._listener_lock:
            old = self._runtime
            self._runtime = None
        if old is not None:
            try:
                old.stop()
            except Exception:
                logger.debug("Error stopping old keyboard listener", exc_info=True)
        self.engine.reset_state()
        try:
            self._ensure_listener()
            return True
        except Exception:
            logger.exception("Failed to restart macOS keyboard listener")
            return False

    def reset_state(self) -> None:
        self.engine.reset_state()

    def add_hotkey(
        self,
        combo: str,
        callback: Callable[[], None],
        suppress: bool = False,
        trigger_on_release: bool = False,
    ) -> _HotkeyHandle:
        handle = self.engine.add_hotkey(
            combo,
            callback,
            suppress=suppress,
            trigger_on_release=trigger_on_release,
        )
        try:
            self._ensure_listener()
        except Exception:
            self.engine.remove_hotkey(handle)
            raise
        return handle

    def remove_hotkey(self, handle_or_combo: Any) -> None:
        self.engine.remove_hotkey(handle_or_combo)

    def hook(self, callback: Callable[[KeyEvent], Any]) -> _HookHandle:
        handle = self.engine.hook(callback)
        try:
            self._ensure_listener()
        except Exception:
            self.engine.unhook(handle)
            raise
        return handle

    def unhook(self, handle: Any) -> None:
        self.engine.unhook(handle)

    def on_press(self, callback: Callable[[KeyEvent], Any]) -> _HookHandle:
        handle = self.engine.on_press(callback)
        try:
            self._ensure_listener()
        except Exception:
            self.engine.unhook(handle)
            raise
        return handle

    def on_release(self, callback: Callable[[KeyEvent], Any]) -> _HookHandle:
        handle = self.engine.on_release(callback)
        try:
            self._ensure_listener()
        except Exception:
            self.engine.unhook(handle)
            raise
        return handle

    def is_pressed(self, name: str) -> bool:
        return self.engine.is_pressed(name)


# ---------------------------------------------------------------------------
# Module-level API (mirrors the keyboard package subset)
# ---------------------------------------------------------------------------

_default_backend: Optional[DarwinBackend] = None
_default_backend_lock = threading.RLock()


def get_default_backend() -> DarwinBackend:
    global _default_backend
    with _default_backend_lock:
        if _default_backend is None:
            _default_backend = DarwinBackend()
        return _default_backend


def set_default_backend(backend: Optional[DarwinBackend]) -> None:
    global _default_backend
    with _default_backend_lock:
        _default_backend = backend


def add_hotkey(
    combo: str,
    callback: Callable[[], None],
    suppress: bool = False,
    trigger_on_release: bool = False,
) -> _HotkeyHandle:
    return get_default_backend().add_hotkey(
        combo,
        callback,
        suppress=suppress,
        trigger_on_release=trigger_on_release,
    )


def remove_hotkey(handle_or_combo: Any) -> None:
    get_default_backend().remove_hotkey(handle_or_combo)


def hook(callback: Callable[[KeyEvent], Any]) -> _HookHandle:
    return get_default_backend().hook(callback)


def unhook(handle: Any) -> None:
    get_default_backend().unhook(handle)


def on_press(callback: Callable[[KeyEvent], Any]) -> _HookHandle:
    return get_default_backend().on_press(callback)


def on_release(callback: Callable[[KeyEvent], Any]) -> _HookHandle:
    return get_default_backend().on_release(callback)


def is_pressed(name: str) -> bool:
    return get_default_backend().is_pressed(name)


def listener_alive() -> bool:
    with _default_backend_lock:
        backend = _default_backend
    if backend is None:
        return False
    return backend.listener_alive()


def restart_listener() -> bool:
    with _default_backend_lock:
        backend = _default_backend
    if backend is None:
        return False
    return backend.restart_listener()


def reset_state() -> None:
    with _default_backend_lock:
        backend = _default_backend
    if backend is not None:
        backend.reset_state()
