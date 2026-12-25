"""macOS tray bridge: parent-side proxy and pure protocol helpers.

On macOS, pystray's darwin backend needs an ``NSApplication`` run loop on the
main thread.  The application's own main loop is a cross-platform Python
polling loop with Tk dialogs, so pystray cannot be driven inside the main
process.  Instead the tray runs in a child process (``src.tray.darwin_child``)
that owns the main thread and NSApp, and the parent talks to it over JSON
lines on the child's stdin/stdout.

This module is deliberately free of macOS-only imports (AppKit/objc): it is
importable and testable on Windows and Linux.  The child module imports the
pystray/AppKit pieces lazily inside its ``main``.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pystray
from PIL import Image

from src.utils.logging import get_log_dir

logger = logging.getLogger(__name__)

#: Repository root, used as cwd when spawning the child so ``-m
#: src.tray.darwin_child`` resolves the package.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CHILD_MODULE = "src.tray.darwin_child"
DISABLE_ENV_VAR = "SRS_DISABLE_TRAY"
TRAY_CHILD_LOG_NAME = "tray_child.log"
DEFAULT_STOP_TIMEOUT = 2.0

# JSON line protocol message types.
MSG_READY = "ready"
MSG_ACTION = "action"
MSG_ICON = "icon"
MSG_TITLE = "title"
MSG_MENU = "menu"
MSG_STOP = "stop"
MSG_ERROR = "error"
MSG_EXIT = "exit"


def is_tray_disabled() -> bool:
    """True when the ``SRS_DISABLE_TRAY=1`` kill switch is set."""
    return os.environ.get(DISABLE_ENV_VAR, "").strip() == "1"


# ---------------------------------------------------------------------------
# Menu serialization / deserialization (pure helpers)
# ---------------------------------------------------------------------------


def _eval_prop(item: Any, name: str, default: Any = None) -> Any:
    """Read a descriptor property, calling it with the item if callable.

    pystray's ``MenuItem`` properties already evaluate their internal
    callables with ``self``; this also supports simple fake descriptors that
    store raw callables (as used in tests).
    """
    value = getattr(item, name, default)
    # ``pystray.Menu`` is itself callable (it activates the default item);
    # never treat a submenu descriptor as a dynamic property callable.
    if callable(value) and not isinstance(value, pystray.Menu):
        value = value(item)
    return value


def _safe_eval(item: Any, name: str, default: Any = None) -> Any:
    try:
        return _eval_prop(item, name, default)
    except Exception:
        logger.exception("Failed to evaluate tray menu item property %r", name)
        return default


def _raw_menu_items(menu: Any) -> List[Any]:
    if menu is None:
        return []
    if isinstance(menu, (list, tuple)):
        return list(menu)
    items = getattr(menu, "items", None)
    if items is not None:
        try:
            if callable(items):
                items = items()
            return list(items)
        except TypeError:
            # ``items`` was not iterable; fall back to iterating the menu.
            pass
    try:
        return list(menu)
    except TypeError:
        return []


def _is_separator(item: Any, menu: Any = None) -> bool:
    separator = getattr(pystray.Menu, "SEPARATOR", None)
    if separator is not None and item is separator:
        return True
    menu_separator = getattr(menu, "SEPARATOR", None)
    if menu_separator is not None and item is menu_separator:
        return True
    return bool(getattr(item, "is_separator", False))


def visible_menu_items(menu: Any) -> List[Any]:
    """Return visible items using pystray's ``Menu`` iteration semantics.

    Invisible items are dropped, consecutive separators collapse to one, and
    separators at the head or tail are removed.
    """
    raw = _raw_menu_items(menu)
    visible: List[Any] = []
    for item in raw:
        if not bool(_safe_eval(item, "visible", True)):
            continue
        visible.append(item)

    collapsed: List[Any] = []
    was_separator = False
    for item in visible:
        if _is_separator(item, menu):
            if was_separator:
                continue
            was_separator = True
        else:
            was_separator = False
        collapsed.append(item)

    while collapsed and _is_separator(collapsed[0], menu):
        collapsed.pop(0)
    while collapsed and _is_separator(collapsed[-1], menu):
        collapsed.pop()
    return collapsed


def _serialize_items(
    menu: Any,
    actions: Dict[int, Any],
    counter: List[int],
    depth: int = 0,
) -> List[Dict[str, Any]]:
    if depth > 20:
        logger.warning("Tray menu nesting too deep; truncating submenu")
        return []
    spec: List[Dict[str, Any]] = []
    for item in visible_menu_items(menu):
        if _is_separator(item, menu):
            spec.append({"type": "separator"})
            continue

        item_id = counter[0]
        counter[0] += 1
        actions[item_id] = item

        label = str(_safe_eval(item, "text", ""))
        enabled = bool(_safe_eval(item, "enabled", True))
        checked_raw = _safe_eval(item, "checked", None)
        checked = None if checked_raw is None else bool(checked_raw)
        radio = bool(_safe_eval(item, "radio", False)) if checked is not None else False
        # pystray evaluates ``default`` when building the native menu; touch
        # it here so dynamic callables are resolved (the child rebuilds a
        # descriptor from the evaluated spec).
        _safe_eval(item, "default", False)

        submenu = _safe_eval(item, "submenu", None)
        sub_spec = (
            _serialize_items(submenu, actions, counter, depth + 1)
            if submenu is not None
            else []
        )

        spec.append(
            {
                "type": "item",
                "id": item_id,
                "label": label,
                "enabled": enabled,
                "checked": checked,
                "radio": radio,
                "submenu": sub_spec,
            }
        )
    return spec


def serialize_menu(menu: Any) -> Tuple[List[Dict[str, Any]], Dict[int, Any]]:
    """Serialize a pystray ``Menu`` descriptor into a JSON-safe tree.

    Returns ``(spec, actions)`` where ``spec`` is the list of item dicts sent
    to the child and ``actions`` maps item ids back to their descriptor
    objects (used by the parent to dispatch action messages).

    Items are emitted for every visible entry; separators are emitted as
    ``{"type": "separator"}``.  ``submenu`` is always a list (empty for leaf
    items).
    """
    actions: Dict[int, Any] = {}
    counter = [0]
    return _serialize_items(menu, actions, counter), actions


def build_menu_from_spec(
    items: List[Dict[str, Any]],
    action_sender: Callable[[int], None],
) -> Any:
    """Rebuild a pystray ``Menu`` from a serialized spec (child side).

    ``action_sender`` is called with the item id when the user activates an
    item.  This function only depends on pystray (no AppKit), so it can be
    tested on Windows.
    """
    built: List[Any] = []
    for entry in items or []:
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get("type")
        if entry_type == "separator":
            built.append(pystray.Menu.SEPARATOR)
            continue
        if entry_type != "item":
            continue

        action_id = entry.get("id")
        sub_items = entry.get("submenu") or []
        if sub_items:
            action: Any = build_menu_from_spec(sub_items, action_sender)
        else:
            def _make_callback(item_id: Any = action_id) -> Callable[..., None]:
                def _callback(icon: Any, item: Any) -> None:
                    try:
                        if item_id is None:
                            return
                        action_sender(int(item_id))
                    except Exception:
                        logger.exception(
                            "Failed to send tray action %r to parent", item_id
                        )

                return _callback

            action = _make_callback()

        checked_value = entry.get("checked", None)
        if checked_value is None:
            checked_arg: Any = None
        else:
            def _checked(item: Any, value: bool = bool(checked_value)) -> bool:
                return value

            checked_arg = _checked

        built.append(
            pystray.MenuItem(
                str(entry.get("label", "")),
                action,
                checked=checked_arg,
                radio=bool(entry.get("radio", False)),
                enabled=bool(entry.get("enabled", True)),
            )
        )
    return pystray.Menu(*built)


# ---------------------------------------------------------------------------
# Parent-side proxy
# ---------------------------------------------------------------------------


class DarwinTrayProxy:
    """Drop-in ``pystray.Icon`` replacement backed by a child process.

    ``SystemTray`` only uses ``icon``, ``title``, ``menu``, ``update_menu()``
    and ``stop()``; this class implements those and marshals changes as JSON
    lines to the macOS tray child.
    """

    def __init__(
        self,
        name: str = "speechrecognition",
        icon: Optional[Image.Image] = None,
        title: str = "",
        menu: Any = None,
        *,
        resolve_action: Optional[Callable[[int], Any]] = None,
        refresh_callback: Optional[Callable[[], None]] = None,
        popen: Optional[Callable[..., Any]] = None,
        log_dir: Optional[Path] = None,
        stop_timeout: float = DEFAULT_STOP_TIMEOUT,
    ) -> None:
        self.name = name
        self._icon: Optional[Image.Image] = icon
        self._title: str = title or ""
        self._menu: Any = menu
        self._resolve_action = resolve_action
        self._refresh_callback = refresh_callback
        self._popen_factory = popen
        self._log_dir = log_dir
        self._stop_timeout = stop_timeout

        self._write_lock = threading.RLock()
        self._actions_lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._actions: Dict[int, Any] = {}
        self._available = False
        self._stopped = False
        self._stop_called = False
        self._proc: Any = None
        self._log_file: Any = None
        self._reader_thread: Optional[threading.Thread] = None
        self._tl = threading.local()

        if is_tray_disabled():
            logger.info(
                "Tray disabled via %s=1; not spawning macOS tray child",
                DISABLE_ENV_VAR,
            )
            self._stopped = True
            return

        try:
            self._spawn()
        except Exception:
            logger.exception("Failed to start macOS tray child process")
            self._available = False
            self._proc = None
            self._close_log_file()
            return

        # Send the initial state before the reader thread starts so the
        # action-id map is populated before any preloaded stdout line (or a
        # very fast child) can deliver an action.
        self._send_initial()
        self._start_reader()

    # -- properties mirroring pystray.Icon -------------------------------

    @property
    def available(self) -> bool:
        """True while the child process is alive and speaking the protocol."""
        return self._available

    @property
    def icon(self) -> Optional[Image.Image]:
        return self._icon

    @icon.setter
    def icon(self, value: Optional[Image.Image]) -> None:
        self._icon = value
        self._send_icon(value)

    @property
    def title(self) -> str:
        return self._title

    @title.setter
    def title(self, value: str) -> None:
        text = "" if value is None else str(value)
        with self._write_lock:
            if text == self._title:
                return
            self._title = text
            self._send({"type": MSG_TITLE, "title": text})

    @property
    def menu(self) -> Any:
        return self._menu

    @menu.setter
    def menu(self, value: Any) -> None:
        self._menu = value
        self.update_menu()

    def update_menu(self) -> None:
        if getattr(self._tl, "in_action", False):
            # A user callback running inside an action may call back into
            # SystemTray.update_menu(); defer the send until the action
            # dispatch finishes so we do not re-enter the callback loop.
            self._tl.refresh_pending = True
            return
        menu = self._menu
        if menu is None:
            return
        try:
            spec, actions = serialize_menu(menu)
        except Exception:
            logger.exception("Failed to serialize macOS tray menu")
            return
        with self._actions_lock:
            self._actions = actions
        self._send({"type": MSG_MENU, "items": spec})

    # -- child process management ---------------------------------------

    def _spawn(self) -> None:
        cmd = [sys.executable, "-m", CHILD_MODULE]
        stderr_target: Any = subprocess.DEVNULL
        try:
            log_dir = (
                Path(self._log_dir) if self._log_dir is not None else get_log_dir()
            )
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / TRAY_CHILD_LOG_NAME
            self._log_file = open(log_path, "a", encoding="utf-8", errors="replace")
            stderr_target = self._log_file
        except Exception:
            logger.exception("Could not open tray child log; using DEVNULL")
            self._log_file = None
            stderr_target = subprocess.DEVNULL

        factory = self._popen_factory or subprocess.Popen
        proc = factory(
            cmd,
            cwd=str(PROJECT_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_target,
            text=True,
            bufsize=1,
            encoding="utf-8",
            errors="replace",
        )
        self._proc = proc
        self._available = True

    def _start_reader(self) -> None:
        reader = threading.Thread(
            target=self._reader_loop,
            name="DarwinTrayProxyReader",
            daemon=True,
        )
        self._reader_thread = reader
        reader.start()

    def _send_initial(self) -> None:
        if self._icon is not None:
            self._send_icon(self._icon)
        if self._title:
            self._send({"type": MSG_TITLE, "title": self._title})
        if self._menu is not None:
            self.update_menu()

    def _send_icon(self, value: Any) -> None:
        if value is None:
            self._send({"type": MSG_ICON, "image": None})
            return
        try:
            if isinstance(value, (bytes, bytearray)):
                raw = bytes(value)
            else:
                buf = io.BytesIO()
                value.save(buf, format="PNG")
                raw = buf.getvalue()
            encoded = base64.b64encode(raw).decode("ascii")
        except Exception:
            logger.exception("Failed to encode tray icon for macOS child")
            return
        self._send({"type": MSG_ICON, "image": encoded})

    def _send(self, message: Dict[str, Any]) -> bool:
        with self._write_lock:
            proc = self._proc
            if proc is None or self._stopped:
                return False
            stdin = getattr(proc, "stdin", None)
            if stdin is None:
                return False
            try:
                stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                try:
                    stdin.flush()
                except Exception:
                    pass
                return True
            except Exception:
                logger.warning("Failed to write to macOS tray child", exc_info=True)
                self._available = False
                return False

    def _reader_loop(self) -> None:
        proc = self._proc
        stdout = getattr(proc, "stdout", None)
        try:
            while True:
                try:
                    line = stdout.readline() if stdout is not None else ""
                except Exception:
                    logger.exception("Error reading from macOS tray child")
                    break
                if isinstance(line, (bytes, bytearray)):
                    line = bytes(line).decode("utf-8", errors="replace")
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                self._handle_line(line)
        except Exception:
            logger.exception("macOS tray child reader failed")
        finally:
            self._available = False
            if self._stopped or self._stop_called:
                logger.debug("macOS tray child stdout closed after stop")
            else:
                logger.warning("macOS tray child exited or closed stdout")

    def _handle_line(self, line: str) -> None:
        try:
            message = json.loads(line)
        except Exception:
            logger.warning(
                "Ignoring malformed line from macOS tray child: %.200r", line
            )
            return
        if not isinstance(message, dict):
            return
        message_type = message.get("type")
        if message_type == MSG_READY:
            self._available = True
            logger.info("macOS tray child is ready")
        elif message_type == MSG_ACTION:
            raw_id = message.get("id")
            try:
                action_id = int(raw_id)
            except (TypeError, ValueError):
                logger.warning("Invalid tray action id from child: %r", raw_id)
                return
            self._dispatch_action(action_id)
        elif message_type == MSG_ERROR:
            logger.warning(
                "macOS tray child reported an error: %s",
                message.get("message", message),
            )
        elif message_type == MSG_EXIT:
            self._available = False
            logger.warning("macOS tray child reported exit: %r", message)
        else:
            logger.debug("Ignoring unknown macOS tray child message: %r", message)

    def _lookup_action(self, action_id: int) -> Any:
        if self._resolve_action is not None:
            try:
                descriptor = self._resolve_action(action_id)
                if descriptor is not None:
                    return descriptor
            except Exception:
                logger.exception(
                    "resolve_action callback failed for tray action %s", action_id
                )
        with self._actions_lock:
            return self._actions.get(action_id)

    @staticmethod
    def _invoke_descriptor(descriptor: Any) -> None:
        if callable(descriptor):
            descriptor(None)
            return
        action = getattr(descriptor, "_action", None) or getattr(
            descriptor, "action", None
        )
        if callable(action):
            action(None, descriptor)
            return
        raise TypeError(f"Tray action descriptor is not callable: {descriptor!r}")

    def _dispatch_action(self, action_id: int) -> None:
        if getattr(self._tl, "in_action", False):
            logger.debug("Ignoring re-entrant tray action %s", action_id)
            return
        descriptor = self._lookup_action(action_id)
        if descriptor is None:
            logger.warning("Unknown macOS tray action id: %s", action_id)
            return
        self._tl.in_action = True
        self._tl.refresh_pending = False
        try:
            self._invoke_descriptor(descriptor)
        except Exception:
            logger.exception("macOS tray action %s failed", action_id)
        finally:
            self._tl.in_action = False
        self._refresh_after_action()

    def _refresh_after_action(self) -> None:
        if getattr(self._tl, "refreshing", False):
            return
        self._tl.refreshing = True
        try:
            callback = self._refresh_callback
            if callback is not None:
                callback()
            else:
                self.update_menu()
        except Exception:
            logger.exception("Failed to refresh macOS tray menu after action")
        finally:
            self._tl.refreshing = False

    def _close_log_file(self) -> None:
        log_file = self._log_file
        self._log_file = None
        if log_file is not None:
            try:
                log_file.close()
            except Exception:
                pass

    def stop(self) -> None:
        """Ask the child to exit, then close/terminate it with a timeout."""
        with self._stop_lock:
            if self._stop_called:
                return
            self._stop_called = True
            self._stopped = True
        self._available = False

        proc = self._proc
        if proc is None:
            self._close_log_file()
            return

        # Send stop and close stdin under the write lock so no concurrent
        # icon/title/menu write can land after the stop message.
        with self._write_lock:
            stdin = getattr(proc, "stdin", None)
            if stdin is not None:
                try:
                    stdin.write(json.dumps({"type": MSG_STOP}) + "\n")
                    try:
                        stdin.flush()
                    except Exception:
                        pass
                except Exception:
                    logger.debug(
                        "Failed to send stop to macOS tray child", exc_info=True
                    )
                try:
                    stdin.close()
                except Exception:
                    pass

        try:
            proc.wait(timeout=self._stop_timeout)
        except subprocess.TimeoutExpired:
            logger.warning(
                "macOS tray child did not exit after stop; terminating"
            )
            try:
                proc.terminate()
            except Exception:
                logger.debug("Failed to terminate macOS tray child", exc_info=True)
            try:
                proc.wait(timeout=self._stop_timeout)
            except Exception:
                logger.warning("macOS tray child did not exit after terminate")
        except Exception:
            logger.debug("Error waiting for macOS tray child", exc_info=True)
            try:
                proc.terminate()
            except Exception:
                pass

        reader = self._reader_thread
        if (
            reader is not None
            and reader.is_alive()
            and reader is not threading.current_thread()
        ):
            reader.join(timeout=self._stop_timeout)
        self._reader_thread = None
        self._proc = None
        self._close_log_file()


def main() -> int:
    """Diagnostic entry point: run the macOS tray child in the foreground."""
    if is_tray_disabled():
        logger.info("Tray disabled via %s=1", DISABLE_ENV_VAR)
        return 0
    if sys.platform != "darwin":
        logger.error("The macOS tray child only runs on macOS")
        return 1
    from src.tray import darwin_child

    result = darwin_child.main()
    return int(result or 0)


if __name__ == "__main__":  # pragma: no cover - manual debugging only
    raise SystemExit(main())
