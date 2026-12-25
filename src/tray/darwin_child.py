"""macOS tray child process.

Runs pystray's darwin backend in its own process so the tray icon can own
``NSApplication`` on the main thread while the main application keeps its
cross-platform polling loop.  The parent (``src.tray.darwin_tray``) sends JSON
lines on stdin and this process writes protocol lines (ready/action/error/
exit) on stdout.  Stdout is reserved exclusively for protocol lines; all
logging goes to stderr.

Only macOS is supported.  The module deliberately imports only the standard
library at import time so it can be imported by tests on Windows; AppKit,
pystray and PyObjC are imported inside ``_run_macos`` after the platform
guard in ``main``.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import signal
import sys
import threading
from typing import Any, Dict, Optional

LOG = logging.getLogger("src.tray.darwin_child")

MSG_READY = "ready"
MSG_ACTION = "action"
MSG_ICON = "icon"
MSG_TITLE = "title"
MSG_MENU = "menu"
MSG_STOP = "stop"
MSG_ERROR = "error"
MSG_EXIT = "exit"


def _coerce_message(payload: Any) -> Optional[Dict[str, Any]]:
    """Turn a marshalled payload (JSON string or mapping) into a dict."""
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, (bytes, bytearray)):
        payload = bytes(payload).decode("utf-8", errors="replace")
    if isinstance(payload, str):
        try:
            message = json.loads(payload)
        except Exception:
            LOG.warning("Ignoring malformed marshalled message: %.200r", payload)
            return None
        return message if isinstance(message, dict) else None
    try:
        message = json.loads(str(payload))
    except Exception:
        return None
    return message if isinstance(message, dict) else None


def _run_macos() -> int:
    # Import macOS-only and pystray dependencies lazily, after main() has
    # verified the platform.
    import AppKit  # noqa: F401 - imported for side effects / NSApplication
    import Foundation
    import objc
    import pystray
    from PIL import Image

    from src.tray.darwin_tray import build_menu_from_spec

    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s | %(name)s | %(levelname)s | %(message)s",
    )

    stdout_lock = threading.Lock()

    def send_protocol(message: Dict[str, Any]) -> None:
        try:
            line = json.dumps(message, ensure_ascii=False)
            with stdout_lock:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
        except Exception:
            LOG.debug("Failed to write protocol line", exc_info=True)

    # Create the icon on the main thread.  NSStatusItem is created in
    # pystray._darwin.Icon.__init__, which is why this entire process exists.
    placeholder = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    icon = pystray.Icon("speechrecognition", placeholder, "VoxNote", menu=None)

    # Base Icon.__init__ sets _visible = False, and the default setup thread
    # passed to Icon.run() would set visible=True off the main thread (which
    # touches AppKit).  Show the placeholder here, on the main thread, and
    # pass setup=lambda icon: None to run() so the setup thread does nothing.
    icon.visible = True

    class TrayController:
        def __init__(self, tray_icon: Any) -> None:
            self.icon = tray_icon
            self._stopping = False

        def send_action(self, action_id: int) -> None:
            send_protocol({"type": MSG_ACTION, "id": action_id})

        def apply(self, payload: Any) -> None:
            message = _coerce_message(payload)
            if message is None:
                return
            message_type = message.get("type")
            try:
                if message_type == MSG_ICON:
                    self._apply_icon(message.get("image"))
                elif message_type == MSG_TITLE:
                    self.icon.title = str(message.get("title", ""))
                elif message_type == MSG_MENU:
                    items = message.get("items") or []
                    self.icon.menu = build_menu_from_spec(
                        items, self.send_action
                    )
                elif message_type == MSG_STOP:
                    self.stop()
            except Exception:
                LOG.exception(
                    "Failed to apply tray message of type %r", message_type
                )

        def _apply_icon(self, encoded: Any) -> None:
            if not encoded:
                # pystray hides the icon when set to a falsy value.
                self.icon.icon = None
                return
            raw = base64.b64decode(encoded)
            image = Image.open(io.BytesIO(raw))
            image.load()
            if image.mode != "RGBA":
                image = image.convert("RGBA")
            self.icon.icon = image
            if not self.icon.visible:
                self.icon.visible = True

        def stop(self) -> None:
            if self._stopping:
                return
            self._stopping = True
            try:
                self.icon.stop()
            except Exception:
                LOG.exception("Error stopping macOS tray icon")

    controller = TrayController(icon)

    class TrayBridge(Foundation.NSObject):
        def initWithController_(self, target_controller: Any) -> Any:
            self = objc.super(TrayBridge, self).init()
            if self is None:
                return None
            self._controller = target_controller
            return self

        def apply_(self, payload: Any) -> None:
            self._controller.apply(payload)

        def ready_(self, _payload: Any) -> None:
            send_protocol({"type": MSG_READY})

    bridge = TrayBridge.alloc().initWithController_(controller)

    def marshal(message: Dict[str, Any]) -> None:
        try:
            encoded = json.dumps(message, ensure_ascii=False)
            bridge.performSelectorOnMainThread_withObject_waitUntilDone_(
                b"apply:", encoded, False
            )
        except Exception:
            LOG.exception("Failed to marshal tray message to main thread")

    def reader_loop() -> None:
        stop_sent = False
        try:
            for raw_line in sys.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except Exception:
                    LOG.warning("Ignoring malformed stdin line: %.200r", line)
                    continue
                if not isinstance(message, dict):
                    continue
                if message.get("type") == MSG_STOP:
                    marshal({"type": MSG_STOP})
                    stop_sent = True
                    break
                marshal(message)
        except Exception:
            LOG.exception("Tray child stdin reader failed")
        finally:
            if not stop_sent:
                # stdin EOF (parent went away): shut the tray down cleanly.
                marshal({"type": MSG_STOP})

    def signal_stop(*_args: Any) -> None:
        marshal({"type": MSG_STOP})

    # Install signal handlers before blocking in NSApp.run().  MachSignals
    # lets the Cocoa run loop deliver signals on the main thread.
    for signal_name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, signal_name, None)
        if sig is None:
            continue
        try:
            from PyObjCTools import MachSignals

            MachSignals.signal(sig, signal_stop)
        except Exception:
            try:
                signal.signal(sig, signal_stop)
            except Exception:
                LOG.debug("Could not install %s handler", signal_name, exc_info=True)

    reader = threading.Thread(
        target=reader_loop,
        name="DarwinTrayChildStdin",
        daemon=True,
    )
    reader.start()

    # Queue the ready notification on the main run loop so it is emitted
    # once NSApp is actually running (and still from the main thread).
    try:
        bridge.performSelectorOnMainThread_withObject_waitUntilDone_(
            b"ready:", None, False
        )
    except Exception:
        send_protocol({"type": MSG_READY})
    LOG.info("Starting macOS tray NSApplication loop")

    try:
        # setup=lambda: the default setup would set icon.visible from the
        # setup thread, which touches AppKit off the main thread.
        icon.run(setup=lambda _icon: None)
    except KeyboardInterrupt:
        controller.stop()
    except Exception:
        LOG.exception("macOS tray icon run loop failed")
    finally:
        try:
            controller.stop()
        except Exception:
            LOG.debug("Error in final tray stop", exc_info=True)
        send_protocol({"type": MSG_EXIT})
        LOG.info("macOS tray child exited")
    return 0


def main(argv: Any = None) -> int:
    """Entry point for ``python -m src.tray.darwin_child``."""
    if sys.platform != "darwin":
        raise SystemExit(
            "src.tray.darwin_child only runs on macOS (platform=%r)"
            % (sys.platform,)
        )
    return _run_macos()


if __name__ == "__main__":  # pragma: no cover - requires macOS
    raise SystemExit(main())
