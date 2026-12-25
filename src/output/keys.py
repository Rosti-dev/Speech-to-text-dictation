"""Virtual key presses for the phone's remote-keyboard mode.

While the Android keyboard's dictation target is the PC, its space /
backspace / enter keys are forwarded here so they drive the active desktop
window instead of the phone's (otherwise empty) editor.

Uses the same ctypes ``keybd_event`` approach as
:func:`src.output.clipboard.simulate_paste` for Ctrl+V: no extra
dependency and no interference with the ``keyboard``-library hotkey hooks.
"""

from __future__ import annotations

import ctypes
import logging
import sys

logger = logging.getLogger(__name__)

KEYEVENTF_KEYUP = 0x0002

# Win32 virtual-key codes.
_VK = {
    "space": 0x20,
    "backspace": 0x08,
    "enter": 0x0D,
}

# pynput.keyboard.Key attribute names for the supported keys on macOS.
_DARWIN_KEYS = {
    "space": "space",
    "backspace": "backspace",
    "enter": "enter",
}


def supported_keys() -> tuple[str, ...]:
    """Names accepted by :func:`send_key`."""
    return tuple(_VK)


def _darwin_accessibility_trusted() -> bool:
    """Check macOS Accessibility permission (best-effort, lazy PyObjC)."""
    try:
        from ApplicationServices import AXIsProcessTrusted
    except Exception:
        logger.debug(
            "ApplicationServices unavailable; cannot check Accessibility permission",
            exc_info=True,
        )
        return True
    try:
        return bool(AXIsProcessTrusted())
    except Exception:
        logger.debug("Failed to check Accessibility permission", exc_info=True)
        return False


def _send_key_darwin(name: str) -> bool:
    """Press+release ``name`` on macOS via pynput (lazy import)."""
    if not _darwin_accessibility_trusted():
        logger.warning(
            "macOS Accessibility permission not granted; cannot send key %r", name
        )
        return False
    attr = _DARWIN_KEYS.get(name)
    if attr is None:
        return False
    try:
        from pynput.keyboard import Controller, Key
    except Exception:
        logger.exception("pynput unavailable; cannot send key %r on macOS", name)
        return False
    try:
        key = getattr(Key, attr)
        controller = Controller()
        controller.press(key)
        controller.release(key)
        return True
    except Exception:
        logger.exception("Failed to send key %r on macOS", name)
        return False


def send_key(name: str) -> bool:
    """Press+release one supported key in the active window.

    Returns ``False`` for unknown names or when the OS call fails; never
    raises so the API layer can turn a failure into a clean 500.
    """
    normalized = (name or "").strip().lower()
    vk = _VK.get(normalized)
    if vk is None:
        return False
    if sys.platform == "darwin":
        return _send_key_darwin(normalized)
    if not sys.platform.startswith("win"):
        return False
    try:
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
        ctypes.windll.user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        return True
    except Exception:
        logger.exception("Failed to send key %r", name)
        return False
