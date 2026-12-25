"""Clipboard management: copy, paste, and restore."""

import ctypes
import logging
import sys
import threading
import time

import pyperclip

logger = logging.getLogger(__name__)

_CLIPBOARD_COPY_RETRIES = 3
_CLIPBOARD_COPY_RETRY_DELAY = 0.05


def _clipboard_matches(expected: str, actual: str) -> bool:
    return actual == expected or actual.strip() == expected.strip()


def _copy_text_to_clipboard_verified(text: str) -> bool:
    for attempt in range(_CLIPBOARD_COPY_RETRIES):
        if not copy_to_clipboard(text):
            return False

        try:
            current = pyperclip.paste()
        except Exception:
            logger.exception("Failed to verify clipboard contents")
            return False

        if _clipboard_matches(text, current):
            return True

        logger.warning(
            "Clipboard verification failed before paste (attempt %d/%d): "
            "expected %d chars, found %d chars",
            attempt + 1,
            _CLIPBOARD_COPY_RETRIES,
            len(text),
            len(current),
        )
        time.sleep(_CLIPBOARD_COPY_RETRY_DELAY)

    return False


def copy_to_clipboard(text: str) -> bool:
    try:
        pyperclip.copy(text)
        logger.debug("Text copied to clipboard (%d chars)", len(text))
        return True
    except Exception:
        logger.exception("Failed to copy to clipboard")
        return False


def get_clipboard() -> str:
    try:
        return pyperclip.paste()
    except Exception:
        logger.exception("Failed to read clipboard")
        return ""


def _darwin_accessibility_trusted() -> bool:
    """Check macOS Accessibility permission (best-effort).

    Imports ApplicationServices lazily so Windows/Linux never touch PyObjC.
    When the framework is unavailable, returns True (cannot check).
    """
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


def _simulate_paste_windows() -> bool:
    """Simulate Ctrl+V on Windows via keybd_event (bypasses hook conflict).

    Correct sequence: Ctrl down, V down, V up, Ctrl up
    WARNING: Wrong sequence (Ctrl up before V up) causes stuck Ctrl key!
    """
    VK_CONTROL = 0x11
    VK_V = ord("V")
    KEYEVENTF_KEYUP = 0x0002

    try:
        user32 = ctypes.windll.user32
        # Key down: Ctrl
        user32.keybd_event(VK_CONTROL, 0, 0, 0)
        # Key down: V
        user32.keybd_event(VK_V, 0, 0, 0)
        # Key up: V
        user32.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
        # Key up: Ctrl (MUST be after V up, not before!)
        user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
        logger.debug("Paste keystroke simulated via keybd_event")
        return True
    except Exception:
        logger.exception("Failed to simulate paste")
        return False


def _simulate_paste_darwin() -> bool:
    """Simulate Cmd+V on macOS via pynput (lazy import)."""
    if not _darwin_accessibility_trusted():
        logger.warning(
            "macOS Accessibility permission not granted; cannot simulate paste"
        )
        return False
    try:
        from pynput.keyboard import Controller, Key
    except Exception:
        logger.exception("pynput unavailable; cannot simulate paste on macOS")
        return False
    try:
        controller = Controller()
        controller.press(Key.cmd)
        controller.press("v")
        controller.release("v")
        controller.release(Key.cmd)
        logger.debug("Paste keystroke simulated via pynput")
        return True
    except Exception:
        logger.exception("Failed to simulate paste on macOS")
        return False


def simulate_paste() -> bool:
    """Simulate Ctrl+V (Windows) or Cmd+V (macOS) paste.

    Returns ``True`` when the synthetic keystroke was sent, ``False`` on
    failure or on unsupported platforms.
    """
    if sys.platform == "darwin":
        return _simulate_paste_darwin()
    if sys.platform.startswith("win"):
        return _simulate_paste_windows()
    return False


def paste_text(
    text: str,
    restore_delay: float = 5.0,
    *,
    retain_clipboard: bool = False,
) -> bool:
    """Paste ``text`` into the focused window.

    By default the previous clipboard contents are restored after
    ``restore_delay`` seconds, so local dictation does not pollute the
    clipboard. ``retain_clipboard=True`` skips that restore: remote host
    output uses it so the transcript stays available for a manual paste
    and in the Windows clipboard history (Win+V) after the remote
    session ends.
    """
    if not text:
        return False

    previous = get_clipboard()
    if not _copy_text_to_clipboard_verified(text):
        logger.warning("Skipping paste because clipboard did not contain dictation text")
        return False

    if not simulate_paste():
        logger.warning("Paste simulation failed; leaving clipboard untouched")
        return False

    if not retain_clipboard and restore_delay > 0 and previous:

        def _restore():
            time.sleep(restore_delay)
            try:
                pyperclip.copy(previous)
                logger.debug("Clipboard restored")
            except Exception:
                logger.warning("Failed to restore clipboard")

        thread = threading.Thread(target=_restore, daemon=True)
        thread.start()

    return True


class StreamingTyper:
    """Types text into the active window via clipboard paste with rate limiting.

    Works by copying text to clipboard and simulating Ctrl+V paste, then clearing
    the clipboard so the user's clipboard isn't polluted. Rate limited to avoid
    overwhelming target applications (~3-5 chars/second).
    """

    def __init__(self, chars_per_second: float = 4.0, paste_delay: float = 1.0):
        """Initialize StreamingTyper.

        Args:
            chars_per_second: Max typing rate. Lower values = slower typing.
            paste_delay: Seconds to wait before clearing clipboard after paste.
        """
        self.chars_per_second = chars_per_second
        self.paste_delay = paste_delay
        self._last_paste_time = 0.0
        self._lock = threading.Lock()

    def _rate_limit(self, text_length: int) -> None:
        """Enforce rate limit between pastes."""
        if text_length <= 0:
            return

        min_interval = text_length / self.chars_per_second
        elapsed = time.time() - self._last_paste_time

        if elapsed < min_interval:
            sleep_time = min_interval - elapsed
            logger.debug("Rate limiting: sleeping %.2f seconds", sleep_time)
            time.sleep(sleep_time)

        self._last_paste_time = time.time()

    def type_text(self, text: str) -> bool:
        """Type text into the active window via clipboard paste.

        Args:
            text: The text to type. Copied to clipboard and pasted via Ctrl+V.

        Returns:
            True when paste was attempted, False if clipboard verification failed.
        """
        if not text:
            return False

        with self._lock:
            self._rate_limit(len(text))

            if not _copy_text_to_clipboard_verified(text):
                logger.warning(
                    "Skipping streaming paste because clipboard did not contain dictation text"
                )
                return False

            # Simulate paste
            simulate_paste()

            # Clear clipboard after delay (in thread to not block)
            def _clear():
                time.sleep(self.paste_delay)
                try:
                    # Clear clipboard by copying empty string
                    pyperclip.copy("")
                    logger.debug("Clipboard cleared after paste")
                except Exception:
                    logger.warning("Failed to clear clipboard")

            thread = threading.Thread(target=_clear, daemon=True)
            thread.start()

            # Note: we don't restore the previous clipboard here
            # because StreamingTyper is designed for transient pastes
            # that shouldn't pollute the user's clipboard
            # If user needs to preserve clipboard, use paste_text() instead
            return True
