"""Modeless Tk UI for host-side pairing mode (window + request popup).

The windows in this module are deliberately *modeless*: the desktop main
loop pumps them via :meth:`pump_once` (``update_idletasks`` + ``update``)
so recording supervision and tray actions keep running while the Pairing
Mode window or a pairing request popup is open.  Tkinter is imported lazily
inside the classes/methods so importing this module never requires a
display (unit tests and headless hosts can import it safely).

All business logic (pairing manager calls, mode policy, popup eligibility)
lives behind the callbacks passed to the controllers.  This module only
renders state and forwards user actions.  Errors are shown in the window's
status label instead of blocking dialogs.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.pairing_ui import (
    CANCELABLE_SESSION_STATES,
    role_label,
    session_view,
)

logger = logging.getLogger(__name__)

REFRESH_INTERVAL_SECONDS = 0.3
CONSUMED_AUTO_CLOSE_SECONDS = 1.5


# ---------------------------------------------------------------------------
# Pure helpers (testable without Tk)
# ---------------------------------------------------------------------------


def format_pairing_countdown(seconds: Optional[int]) -> str:
    """Return a short human countdown string for a remaining-seconds value."""
    if seconds is None:
        return "until turned off"
    try:
        value = int(seconds)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return "expired"
    if value < 60:
        return f"{value}s"
    minutes, secs = divmod(value, 60)
    if secs:
        return f"{minutes}m {secs:02d}s"
    return f"{minutes}m"


def mode_status_text(status: Optional[Dict[str, Any]]) -> str:
    """Human readable pairing-mode status line (window + tray)."""
    st = status if isinstance(status, dict) else {}
    if not st.get("enabled"):
        return "Pairing mode: Off"
    if st.get("indefinite") or st.get("expires_in") is None:
        return "Pairing mode: On until you turn it off"
    try:
        seconds = int(st.get("expires_in") or 0)
    except (TypeError, ValueError):
        seconds = 0
    if seconds < 60:
        return "Pairing mode: On - <1 min left"
    return f"Pairing mode: On - about {seconds // 60}m left"


def preset_for_ttl(ttl_seconds: Optional[int]) -> Optional[str]:
    """Map a mode TTL to the tray menu preset key."""
    if ttl_seconds is None:
        return "indefinite"
    if isinstance(ttl_seconds, bool):
        return None
    try:
        value = int(ttl_seconds)
    except (TypeError, ValueError):
        return None
    if value == 0:
        return "indefinite"
    if value == 300:
        return "5m"
    if value == 900:
        return "15m"
    if value == 3600:
        return "60m"
    return f"{value}s"


def request_role_text(role: str) -> str:
    """Role wording used in the request popup (matches host dialog copy)."""
    if str(role or "").strip().lower() == "owner":
        return "Owner device (PC output)"
    return "Guest (transcription only)"


def request_role_phrase(role: str) -> str:
    """Full popup headline phrase: 'wants to pair as ...'."""
    return f"wants to pair as {request_role_text(role)}"


def request_row_signature(
    session_id: str,
    view: Any,
    allow_enabled: bool,
    deny_enabled: bool,
) -> Tuple[str, str, str, str, bool, bool]:
    """Identity of one request row; rebuild only when this tuple changes."""
    return (
        str(session_id),
        str(getattr(view, "state", "") or ""),
        str(getattr(view, "role", "") or ""),
        str(getattr(view, "code", "") or ""),
        bool(allow_enabled),
        bool(deny_enabled),
    )


def request_state_text(view: Any) -> str:
    """State + countdown line for a request row."""
    heading = str(getattr(view, "heading", "") or "")
    if bool(getattr(view, "terminal", False)):
        return heading
    countdown = format_pairing_countdown(getattr(view, "expires_in", 0))
    if countdown:
        return f"{heading} - expires in {countdown}"
    return heading


# ---------------------------------------------------------------------------
# Pairing Mode window
# ---------------------------------------------------------------------------


class PairingModeWindow:
    """Modeless host Pairing Mode window (pumped by the main loop)."""

    REFRESH_INTERVAL = REFRESH_INTERVAL_SECONDS

    def __init__(
        self,
        get_mode_status: Callable[[], Dict[str, Any]],
        list_requests: Callable[[], List[Dict[str, Any]]],
        decide: Callable[[str, bool], Any],
        cancel: Callable[[str], Any],
        enable_mode: Callable[[Optional[int]], Any],
        disable_mode: Callable[[], Any],
        set_allow_owner: Callable[[bool], Any],
        get_endpoints: Callable[[], List[Any]],
        copy_text: Callable[[str], None],
        on_close: Callable[[bool], None],
        logger: Optional[logging.Logger] = None,
        monospace_font: Optional[str] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._get_mode_status = get_mode_status
        self._list_requests = list_requests
        self._decide = decide
        self._cancel = cancel
        self._enable_mode = enable_mode
        self._disable_mode = disable_mode
        self._set_allow_owner = set_allow_owner
        self._get_endpoints = get_endpoints
        self._copy_text = copy_text
        self._on_close = on_close
        self._logger = logger or logging.getLogger(__name__)
        self._monospace_font = monospace_font
        self._clock = clock or time.monotonic

        self._root: Any = None
        self._turn_off_on_close = False
        self._close_notified = False
        self._closing = False
        self._next_tick = 0.0
        self._rows_signature: Optional[Tuple[Tuple[str, str, str, str, bool, bool], ...]] = None
        self._row_widgets: Dict[str, Dict[str, Any]] = {}
        self._empty_requests_label: Any = None
        self._mode_var: Any = None
        self._allow_var: Any = None
        self._turn_off_btn: Any = None
        self._message_var: Any = None
        self._requests_frame: Any = None
        self._endpoints_frame: Any = None

    # -- lifecycle ------------------------------------------------------

    @property
    def is_open(self) -> bool:
        root = self._root
        if root is None:
            return False
        try:
            return bool(root.winfo_exists())
        except Exception:
            return False

    def focus(self) -> None:
        root = self._root
        if root is None:
            return
        try:
            root.lift()
            root.focus_force()
        except Exception:
            pass

    def show(self, turn_off_on_close: bool = False) -> None:
        if self.is_open:
            self.focus()
            return
        self._closing = False
        self._close_notified = False
        self._rows_signature = None
        self._row_widgets = {}
        self._turn_off_on_close = bool(turn_off_on_close)

        import tkinter as tk
        from tkinter import ttk

        root = tk.Tk()
        self._root = root
        try:
            root.title("Pair New Device - Pairing mode")
        except Exception:
            pass
        try:
            root.geometry("640x720")
            root.minsize(560, 600)
        except Exception:
            pass
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        try:
            root.protocol("WM_DELETE_WINDOW", self.close)
        except Exception:
            pass
        try:
            root.lift()
            root.focus_force()
        except Exception:
            pass

        try:
            self._build(tk, ttk, root)
        except Exception:
            self._logger.exception("Failed to build Pairing Mode window")
            try:
                self.close()
            except Exception:
                pass
            return

        try:
            self.refresh()
        except Exception:
            self._logger.exception("Initial Pairing Mode refresh failed")
        self._next_tick = self._clock() + self.REFRESH_INTERVAL

    def pump_once(self) -> None:
        """Called by the desktop main thread, never from model/tray workers."""
        root = self._root
        if root is None:
            return
        try:
            root.update_idletasks()
            root.update()
        except Exception:
            self.close()
            return
        if self._root is None:
            return
        now = self._clock()
        if now >= self._next_tick:
            self._next_tick = now + self.REFRESH_INTERVAL
            try:
                self.refresh()
            except Exception:
                self._logger.exception("Pairing Mode window refresh failed")
                self._show_message("Pairing Mode window refresh failed; see logs.")

    def close(self, *, notify: bool = True) -> None:
        root = self._root
        self._root = None
        self._closing = True
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass
        if notify and not self._close_notified:
            self._close_notified = True
            try:
                self._on_close(self._turn_off_on_close)
            except Exception:
                self._logger.exception("Pairing Mode close callback failed")
        elif not notify:
            self._close_notified = True

    # -- UI construction ------------------------------------------------

    def _font(self) -> str:
        if self._monospace_font:
            return str(self._monospace_font)
        from src.platform_support import default_monospace_font

        return default_monospace_font()

    def _build(self, tk: Any, ttk: Any, root: Any) -> None:
        frame = ttk.Frame(root, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)

        instructions = (
            "Phone: open VoxNote > Pair with host, enter one of the URLs "
            "below, choose Guest or Owner, tap Pair.\n"
            "When a request window shows the same 12-character code, "
            "compare it, tap Codes match on the phone, then click Allow "
            "here.\n"
            "No code is typed on either device."
        )
        ttk.Label(
            frame,
            text=instructions,
            font=("", 10),
            justify=tk.LEFT,
            wraplength=600,
        ).pack(anchor=tk.W)

        self._mode_var = tk.StringVar(
            master=root, value="Pairing mode: Off"
        )
        ttk.Label(
            frame,
            textvariable=self._mode_var,
            font=("", 11, "bold"),
        ).pack(anchor=tk.W, pady=(8, 2))

        self._allow_var = tk.BooleanVar(master=root, value=False)
        ttk.Checkbutton(
            frame,
            text="Allow Owner (PC output) requests",
            variable=self._allow_var,
            command=self._on_toggle_allow_owner,
        ).pack(anchor=tk.W, pady=(2, 4))

        self._endpoints_frame = ttk.Frame(frame)
        self._endpoints_frame.pack(fill=tk.X, pady=(2, 6))
        self._render_endpoints(tk, ttk)

        self._turn_off_btn = ttk.Button(
            frame,
            text="Turn off pairing mode",
            command=self._on_turn_off_mode,
            state="disabled",
        )
        self._turn_off_btn.pack(anchor=tk.W, pady=(2, 8))

        ttk.Separator(frame, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=(2, 6))
        ttk.Label(
            frame,
            text="Active pairing requests",
            font=("", 11, "bold"),
        ).pack(anchor=tk.W)
        self._requests_frame = ttk.Frame(frame)
        self._requests_frame.pack(fill=tk.BOTH, expand=True, pady=(4, 0))

        self._message_var = tk.StringVar(master=root, value="")
        ttk.Label(
            frame,
            textvariable=self._message_var,
            foreground="#B00020",
            wraplength=600,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(6, 0))

    def _render_endpoints(self, tk: Any, ttk: Any) -> None:
        parent = self._endpoints_frame
        if parent is None:
            return
        try:
            rows = list(self._get_endpoints() or [])
        except Exception:
            self._logger.exception("Failed to enumerate host endpoints")
            rows = []
        if not rows:
            ttk.Label(
                parent,
                text=(
                    "WARNING: Host API Server is not running. Pairing will "
                    "not work until it starts."
                ),
                foreground="#B00020",
                wraplength=600,
                justify=tk.LEFT,
                font=("", 9, "bold"),
            ).pack(anchor=tk.W, pady=(0, 4))
            return
        ordered = sorted(
            rows, key=lambda row: 0 if getattr(row, "recommended", False) else 1
        )
        ttk.Label(
            parent, text="Host endpoint (HTTPS, one of these):"
        ).pack(anchor=tk.W)
        has_tailscale = False
        for endpoint_row in ordered:
            url = str(getattr(endpoint_row, "url", "") or "")
            label = str(getattr(endpoint_row, "label", "") or "Network")
            if label == "Tailscale":
                has_tailscale = True
            row_frame = ttk.Frame(parent)
            row_frame.pack(fill=tk.X, pady=1)
            marker = " (recommended)" if getattr(endpoint_row, "recommended", False) else ""
            ttk.Label(
                row_frame, text=f"{label}: {url}{marker}"
            ).pack(side=tk.LEFT)
            ttk.Button(
                row_frame,
                text="Copy",
                width=8,
                command=lambda u=url: self._on_copy_endpoint(u),
            ).pack(side=tk.RIGHT)
        if has_tailscale:
            ttk.Label(
                parent,
                text=(
                    "Tailscale works from anywhere when both devices are on "
                    "your tailnet."
                ),
                foreground="#555555",
                wraplength=600,
                justify=tk.LEFT,
            ).pack(anchor=tk.W, pady=(2, 0))

    # -- refresh --------------------------------------------------------

    def _show_message(self, text: str) -> None:
        var = self._message_var
        if var is None:
            return
        try:
            var.set(str(text))
        except Exception:
            pass

    def _clear_message(self) -> None:
        self._show_message("")

    def refresh(self) -> None:
        if self._root is None:
            return
        try:
            status = self._get_mode_status()
        except Exception as exc:
            self._show_message(f"Pairing mode status unavailable: {exc}")
            status = {}
        if not isinstance(status, dict):
            status = {}
        enabled = bool(status.get("enabled"))

        if self._mode_var is not None:
            try:
                self._mode_var.set(mode_status_text(status))
            except Exception:
                pass
        if self._allow_var is not None:
            try:
                self._allow_var.set(bool(status.get("allow_owner")))
            except Exception:
                pass
        if self._turn_off_btn is not None:
            try:
                self._turn_off_btn.configure(
                    state="normal" if enabled else "disabled"
                )
            except Exception:
                pass

        try:
            requests = self._list_requests() or []
        except Exception as exc:
            self._show_message(f"Could not list pairing requests: {exc}")
            requests = []
        if not isinstance(requests, list):
            requests = []

        views: List[Tuple[str, Any, bool, bool]] = []
        for request in requests:
            if not isinstance(request, dict):
                continue
            session_id = str(request.get("session_id") or "")
            if not session_id:
                continue
            try:
                view = session_view(request)
            except Exception:
                continue
            allow = bool(view.allow_enabled) and enabled
            deny = bool(view.deny_enabled) and enabled
            views.append((session_id, view, allow, deny))

        signature = tuple(
            request_row_signature(session_id, view, allow, deny)
            for session_id, view, allow, deny in views
        )
        if signature != self._rows_signature:
            self._rows_signature = signature
            self._rebuild_rows(views)
        else:
            for session_id, view, _allow, _deny in views:
                widgets = self._row_widgets.get(session_id)
                if not widgets:
                    continue
                try:
                    widgets["countdown_var"].set(request_state_text(view))
                except Exception:
                    pass

    def _rebuild_rows(self, views: List[Tuple[str, Any, bool, bool]]) -> None:
        import tkinter as tk
        from tkinter import ttk

        parent = self._requests_frame
        if parent is None:
            return
        try:
            for child in list(parent.winfo_children()):
                try:
                    child.destroy()
                except Exception:
                    pass
        except Exception:
            pass
        self._row_widgets = {}
        self._empty_requests_label = None

        if not views:
            try:
                self._empty_requests_label = ttk.Label(
                    parent,
                    text="No active pairing requests.",
                    foreground="#555555",
                )
                self._empty_requests_label.pack(anchor=tk.W)
            except Exception:
                pass
            return

        for session_id, view, allow, deny in views:
            try:
                row = ttk.LabelFrame(
                    parent,
                    text=(view.device_name or "Pairing request"),
                    padding=8,
                )
                row.pack(fill=tk.X, pady=4)

                device_text = view.device_name or "Device"
                if view.platform:
                    device_text += f" ({view.platform})"
                if view.source_ip:
                    device_text += f" from {view.source_ip}"
                ttk.Label(
                    row, text=device_text, font=("", 10, "bold")
                ).pack(anchor=tk.W)
                ttk.Label(
                    row,
                    text=f"Wanted role: {role_label(view.role)}",
                    foreground="#333333",
                ).pack(anchor=tk.W)
                ttk.Label(
                    row,
                    text=view.detail,
                    wraplength=560,
                    justify=tk.LEFT,
                    foreground="#555555",
                ).pack(anchor=tk.W, pady=(2, 2))

                code_text = view.code if view.code_visible else ""
                ttk.Label(
                    row,
                    text=code_text,
                    font=(self._font(), 24, "bold"),
                    justify=tk.CENTER,
                ).pack(fill=tk.X, pady=(2, 2))

                countdown_var = tk.StringVar(
                    master=self._root, value=request_state_text(view)
                )
                ttk.Label(
                    row,
                    textvariable=countdown_var,
                    foreground="#666666",
                ).pack(anchor=tk.W)

                buttons = ttk.Frame(row)
                buttons.pack(fill=tk.X, pady=(4, 0))
                allow_btn = ttk.Button(
                    buttons,
                    text="Allow",
                    width=10,
                    state="normal" if allow else "disabled",
                    command=lambda s=session_id: self._on_decide(s, True),
                )
                allow_btn.pack(side=tk.LEFT)
                deny_btn = ttk.Button(
                    buttons,
                    text="Deny",
                    width=10,
                    state="normal" if deny else "disabled",
                    command=lambda s=session_id: self._on_decide(s, False),
                )
                deny_btn.pack(side=tk.LEFT, padx=(6, 0))

                self._row_widgets[session_id] = {
                    "frame": row,
                    "countdown_var": countdown_var,
                    "allow_btn": allow_btn,
                    "deny_btn": deny_btn,
                }
            except Exception:
                self._logger.exception("Failed to render pairing request row")
                continue

    # -- callbacks ------------------------------------------------------

    def _on_decide(self, session_id: str, allow: bool) -> None:
        self._clear_message()
        try:
            self._decide(session_id, allow)
        except Exception as exc:
            action = "approve" if allow else "deny"
            self._show_message(f"Could not {action} request: {exc}")
        try:
            self.refresh()
        except Exception:
            self._logger.exception("Pairing Mode refresh after decision failed")

    def _on_turn_off_mode(self) -> None:
        self._clear_message()
        try:
            self._disable_mode()
        except Exception as exc:
            self._show_message(f"Could not turn off pairing mode: {exc}")
        try:
            self.refresh()
        except Exception:
            self._logger.exception("Pairing Mode refresh after turn off failed")

    def _on_toggle_allow_owner(self) -> None:
        var = self._allow_var
        if var is None:
            return
        try:
            allowed = bool(var.get())
        except Exception:
            return
        self._clear_message()
        try:
            self._set_allow_owner(allowed)
        except Exception as exc:
            self._show_message(f"Could not update Owner requests: {exc}")
            try:
                var.set(not allowed)
            except Exception:
                pass
        try:
            self.refresh()
        except Exception:
            self._logger.exception("Pairing Mode refresh after allow toggle failed")

    def _on_copy_endpoint(self, url: str) -> None:
        if not url:
            return
        self._clear_message()
        try:
            self._copy_text(url)
        except Exception as exc:
            self._show_message(f"Could not copy endpoint: {exc}")
            return
        self._show_message(f"Copied {url}")


# ---------------------------------------------------------------------------
# Pairing request popup
# ---------------------------------------------------------------------------


class PairingRequestPopup:
    """One modeless popup per pending phone-origin pairing request."""

    REFRESH_INTERVAL = REFRESH_INTERVAL_SECONDS
    CONSUMED_CLOSE_DELAY = CONSUMED_AUTO_CLOSE_SECONDS

    def __init__(
        self,
        session_id: str,
        get_status: Callable[[str], Optional[Dict[str, Any]]],
        decide: Callable[[str, bool], Any],
        cancel: Callable[[str], Any],
        on_closed: Callable[[str], None],
        platform_monospace_font: Optional[str] = None,
        logger: Optional[logging.Logger] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.session_id = str(session_id)
        self._get_status = get_status
        self._decide = decide
        self._cancel = cancel
        self._on_closed = on_closed
        self._platform_monospace_font = platform_monospace_font
        self._logger = logger or logging.getLogger(__name__)
        self._clock = clock or time.monotonic

        self._root: Any = None
        self._notified = False
        self._closing = False
        self._next_tick = 0.0
        self._consumed_since: Optional[float] = None
        self._last_status: Optional[Dict[str, Any]] = None
        self._last_view: Any = None
        self._current_state = ""

        self._role_var: Any = None
        self._device_var: Any = None
        self._code_var: Any = None
        self._heading_var: Any = None
        self._detail_var: Any = None
        self._countdown_var: Any = None
        self._message_var: Any = None
        self._allow_btn: Any = None
        self._deny_btn: Any = None

    # -- lifecycle ------------------------------------------------------

    @property
    def is_open(self) -> bool:
        root = self._root
        if root is None:
            return False
        try:
            return bool(root.winfo_exists())
        except Exception:
            return False

    def focus(self) -> None:
        root = self._root
        if root is None:
            return
        try:
            root.lift()
            root.focus_force()
        except Exception:
            pass

    def show(self) -> None:
        if self.is_open:
            self.focus()
            return
        self._closing = False
        self._notified = False
        self._consumed_since = None
        self._next_tick = 0.0

        status: Any = None
        error: Optional[Exception] = None
        try:
            status = self._get_status(self.session_id)
        except Exception as exc:
            error = exc
            status = None
        if error is not None or not isinstance(status, dict):
            # Nothing to show (already gone); notify the app immediately.
            self._last_status = None
            self._notify_closed()
            return
        view = session_view(status)
        if view.terminal and view.state != "consumed":
            self._current_state = view.state
            self._last_status = status
            self._last_view = view
            self._notify_closed()
            return

        import tkinter as tk
        from tkinter import ttk

        root = tk.Tk()
        self._root = root
        try:
            root.title(
                f"Pairing request: {view.device_name or 'device'}"
            )
        except Exception:
            pass
        try:
            root.geometry("540x460")
            root.minsize(460, 400)
        except Exception:
            pass
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        try:
            root.protocol("WM_DELETE_WINDOW", self._handle_user_close)
        except Exception:
            pass
        try:
            root.lift()
            root.focus_force()
        except Exception:
            pass
        try:
            root.bell()
        except Exception:
            pass

        try:
            self._build(tk, ttk, root)
        except Exception:
            self._logger.exception("Failed to build pairing request popup")
            self.close()
            return

        self._apply_status(status, view)
        self._next_tick = self._clock() + self.REFRESH_INTERVAL

    def pump_once(self) -> None:
        root = self._root
        if root is None:
            return
        try:
            root.update_idletasks()
            root.update()
        except Exception:
            self.close()
            return
        if self._root is None:
            return
        now = self._clock()
        if now >= self._next_tick:
            self._next_tick = now + self.REFRESH_INTERVAL
            try:
                self.refresh()
            except Exception:
                self._logger.exception("Pairing request popup refresh failed")
                self._show_message("Pairing request update failed; see logs.")
        if self._root is None:
            return
        if (
            self._consumed_since is not None
            and (now - self._consumed_since) >= self.CONSUMED_CLOSE_DELAY
        ):
            self.close()

    def close(self, *, notify: bool = True) -> None:
        root = self._root
        self._root = None
        self._closing = True
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass
        if notify:
            self._notify_closed()
        else:
            self._notified = True

    def _notify_closed(self) -> None:
        if self._notified:
            return
        self._notified = True
        try:
            self._on_closed(self.session_id)
        except Exception:
            self._logger.exception("Pairing popup close callback failed")

    # -- UI construction ------------------------------------------------

    def _font(self) -> str:
        if self._platform_monospace_font:
            return str(self._platform_monospace_font)
        from src.platform_support import default_monospace_font

        return default_monospace_font()

    def _build(self, tk: Any, ttk: Any, root: Any) -> None:
        frame = ttk.Frame(root, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)

        self._role_var = tk.StringVar(master=root, value="")
        ttk.Label(
            frame,
            textvariable=self._role_var,
            font=("", 13, "bold"),
            wraplength=480,
            justify=tk.LEFT,
        ).pack(anchor=tk.W)

        self._device_var = tk.StringVar(master=root, value="")
        ttk.Label(
            frame,
            textvariable=self._device_var,
            foreground="#333333",
            wraplength=480,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(4, 6))

        self._code_var = tk.StringVar(master=root, value="")
        ttk.Label(
            frame,
            textvariable=self._code_var,
            font=(self._font(), 24, "bold"),
            justify=tk.CENTER,
        ).pack(fill=tk.X, pady=(4, 4))

        self._heading_var = tk.StringVar(master=root, value="")
        ttk.Label(
            frame,
            textvariable=self._heading_var,
            font=("", 11, "bold"),
            wraplength=480,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(4, 2))

        self._detail_var = tk.StringVar(master=root, value="")
        ttk.Label(
            frame,
            textvariable=self._detail_var,
            foreground="#555555",
            wraplength=480,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(0, 4))

        self._countdown_var = tk.StringVar(master=root, value="")
        ttk.Label(
            frame,
            textvariable=self._countdown_var,
            foreground="#666666",
        ).pack(anchor=tk.W)

        self._message_var = tk.StringVar(master=root, value="")
        ttk.Label(
            frame,
            textvariable=self._message_var,
            foreground="#B00020",
            wraplength=480,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(4, 0))

        buttons = ttk.Frame(frame)
        buttons.pack(fill=tk.X, pady=(12, 0))
        self._allow_btn = ttk.Button(
            buttons,
            text="Allow",
            width=10,
            state="disabled",
            command=self._on_allow,
        )
        self._allow_btn.pack(side=tk.LEFT)
        self._deny_btn = ttk.Button(
            buttons,
            text="Deny",
            width=10,
            state="disabled",
            command=self._on_deny,
        )
        self._deny_btn.pack(side=tk.LEFT, padx=(6, 0))

    # -- refresh --------------------------------------------------------

    def _show_message(self, text: str) -> None:
        var = self._message_var
        if var is None:
            return
        try:
            var.set(str(text))
        except Exception:
            pass

    def _clear_message(self) -> None:
        self._show_message("")

    def _apply_status(
        self, status: Dict[str, Any], view: Any = None
    ) -> None:
        if view is None:
            view = session_view(status)
        self._last_status = status
        self._last_view = view
        self._current_state = view.state

        if self._role_var is not None:
            try:
                self._role_var.set(
                    f"This device {request_role_phrase(view.role)}"
                )
            except Exception:
                pass
        if self._device_var is not None:
            device_text = view.device_name or "Device"
            if view.platform:
                device_text += f" ({view.platform})"
            if view.source_ip:
                device_text += f" from {view.source_ip}"
            try:
                self._device_var.set(device_text)
            except Exception:
                pass
        if self._code_var is not None:
            try:
                self._code_var.set(view.code if view.code_visible else "")
            except Exception:
                pass
        if self._heading_var is not None:
            try:
                self._heading_var.set(view.heading)
            except Exception:
                pass
        if self._detail_var is not None:
            try:
                self._detail_var.set(view.detail)
            except Exception:
                pass
        if self._countdown_var is not None:
            try:
                if view.terminal:
                    countdown = ""
                elif view.state == "approved":
                    countdown = (
                        "Waiting for the device to finish ("
                        + format_pairing_countdown(view.expires_in)
                        + ")"
                    )
                else:
                    countdown = (
                        "Request expires in "
                        + format_pairing_countdown(view.expires_in)
                    )
                self._countdown_var.set(countdown)
            except Exception:
                pass

        if view.state == "consumed":
            if self._consumed_since is None:
                self._consumed_since = self._clock()
        else:
            self._consumed_since = None

        allow_enabled = bool(view.allow_enabled)
        deny_enabled = bool(view.deny_enabled) and view.state in CANCELABLE_SESSION_STATES
        if self._allow_btn is not None:
            try:
                self._allow_btn.configure(
                    state="normal" if allow_enabled else "disabled"
                )
            except Exception:
                pass
        if self._deny_btn is not None:
            try:
                self._deny_btn.configure(
                    state="normal" if deny_enabled else "disabled"
                )
            except Exception:
                pass

    def refresh(self) -> None:
        if self._root is None:
            return
        try:
            status = self._get_status(self.session_id)
        except Exception as exc:
            self._show_message(f"Pairing status error: {exc}")
            return
        if not isinstance(status, dict):
            self.close()
            return
        view = session_view(status)
        if view.terminal and view.state != "consumed":
            self.close()
            return
        try:
            self._apply_status(status, view)
        except Exception:
            self._logger.exception("Failed to update pairing request popup")
            self._show_message("Could not update the pairing request popup.")

    # -- actions --------------------------------------------------------

    def _on_allow(self) -> None:
        self._clear_message()
        try:
            self._decide(self.session_id, True)
        except Exception as exc:
            self._show_message(f"Could not approve request: {exc}")
        try:
            self.refresh()
        except Exception:
            self._logger.exception("Pairing popup refresh after allow failed")

    def _on_deny(self) -> None:
        self._clear_message()
        try:
            self._decide(self.session_id, False)
        except Exception as exc:
            try:
                self._cancel(self.session_id)
            except Exception:
                pass
            self._show_message(f"Could not deny request: {exc}")
        try:
            self.refresh()
        except Exception:
            self._logger.exception("Pairing popup refresh after deny failed")

    def _handle_user_close(self) -> None:
        """X / Escape: never strand a pending request (act as Deny)."""
        state = ""
        status: Any = None
        try:
            status = self._get_status(self.session_id)
        except Exception:
            status = self._last_status
        if isinstance(status, dict):
            state = str(status.get("state") or "").strip().lower()
        if state in CANCELABLE_SESSION_STATES:
            try:
                self._decide(self.session_id, False)
            except Exception as exc:
                self._logger.debug(
                    "Pairing popup close could not deny session: %s", exc
                )
                try:
                    self._cancel(self.session_id)
                except Exception:
                    pass
        self.close()
