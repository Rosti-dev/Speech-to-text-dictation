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

logger = logging.getLogger(__name__)

KEYEVENTF_KEYUP = 0x0002

# Win32 virtual-key codes.
_VK = {
    "space": 0x20,
    "backspace": 0x08,
    "enter": 0x0D,
}


def supported_keys() -> tuple[str, ...]:
    """Names accepted by :func:`send_key`."""
    return tuple(_VK)


def send_key(name: str) -> bool:
    """Press+release one supported key in the active window.

    Returns ``False`` for unknown names or when the OS call fails; never
    raises so the API layer can turn a failure into a clean 500.
    """
    vk = _VK.get((name or "").strip().lower())
    if vk is None:
        return False
    try:
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
        ctypes.windll.user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        return True
    except Exception:
        logger.exception("Failed to send key %r", name)
        return False
