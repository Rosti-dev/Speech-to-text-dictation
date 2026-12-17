"""Floating always-on-top control window ("floating island").

A small, frameless tkinter window that sits on top of other apps and
gives the user a single tap target to toggle speech recognition. It
also surfaces the most-recently-transcribed text (including streaming
chunks as they arrive) so the user can see what the model is hearing
without alt-tabbing back to the host app.

Visual states
-------------
The window has two visual states that the caller flips between:

- **compact**: mic, meter, delivery controls and selectable transcript, 340x138.
- **hidden**: the window is destroyed; nothing is shown.

Layout (compact)
----------------

    +--------------------------------------------+
    |                  [History] [Copy last] [x] |
    | [mic]  Listening...                       |
    | [vol]  selectable, scrollable transcript   |
    | stream                                    |
    | target                                    |
    +--------------------------------------------+

Where:
  - ``[mic]`` is the big round toggle button. Pressing it fires the
    caller-supplied on_toggle callback (which by default invokes the
    same path the global hotkey uses).
  - The status line ("Listening...", "Ready", "Streaming...") is a
    label above the text preview.
   - The text reader scrolls the full transcript and supports passage copying.
   - Local/Remote refers to text delivery, not the selected inference model.
   - Batch previews are provisional; Copy last copies completed dictation.
  - ``[x]`` hides the window (does NOT quit the app).
   - The free title-bar strip is drag-to-move, bounded to monitor work areas.

Thread safety
-------------
Like every other tkinter dialog in this app, the window is built and
driven from the main thread (see ``Application._run_dialog_on_main``).
The caller is responsible for marshalling updates onto that thread
via the same queue mechanism. The :class:`FloatingController` below
exposes ``update_*`` methods that are safe to call from any thread --
they internally ``after()`` onto the underlying ``Tk`` root.

The controller does not spawn any background threads of its own.
"""

from __future__ import annotations

import logging
import os
import queue
import time
import tkinter as tk
from typing import Callable, Optional

from src.request_progress import RequestProgressSnapshot

logger = logging.getLogger(__name__)

# Win32 messages/keys used for remote-mode Enter forwarding. WM_ACTIVATE's
# lParam is the window being deactivated when a window is activated, which
# is the window we want to send Enter to when the island has focus.
WM_ACTIVATE = 0x0006
WA_ACTIVE = 1
WA_CLICKACTIVE = 2
VK_RETURN = 0x0D
KEYEVENTF_KEYUP = 0x0002

# Audio/video container types we know how to decode. Anything else is
# rejected with a clear message instead of crashing the decoder.
#
# The plain audio containers are read by libsndfile; the video ones
# (MP4/MKV/AVI/MOV/WEBM/TS -- including OBS's default MKV recordings)
# are decoded with ffmpeg, see ``src/audio/decode.py``.
SUPPORTED_DROP_EXTENSIONS = {
    # Audio
    ".wav", ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus",
    ".flac", ".wma", ".aiff", ".aif", ".amr", ".m4b",
    # Video (audio track is extracted)
    ".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".wmv",
    ".flv", ".ts", ".m2ts", ".mts", ".ogv", ".3gp",
}


# ---------------------------------------------------------------------------
# Window class
# ---------------------------------------------------------------------------


def clamp_window_position(x, y, width, height, area):
    """Pure geometry helper, including monitors left/above the primary one."""
    left, top, right, bottom = area
    return (max(left, min(x, max(left, right - width))),
            max(top, min(y, max(top, bottom - height))))


class FloatingWindow:
    """The actual Tk window. Manipulate via :class:`FloatingController`."""

    WIDTH = 340
    HEIGHT = 138
    PADDING = 10
    BUTTON_SIZE = 56
    METER_HEIGHT = 6
    # Slight translucency so the always-on-top island interferes less
    # with the app underneath. Windows-only attribute; guarded.
    TRANSLUCENCY_ALPHA = 0.93

    # Colours keyed to the tray palette so the two surfaces agree.
    COLORS = {
        "bg": "#1F2937",          # dark slate
        "fg": "#F9FAFB",          # near-white text
        "muted": "#9CA3AF",       # dimmer text
        "accent_idle": "#6B7280",  # gray
        "accent_ready": "#06B6D4",  # cyan
        "accent_listening": "#22C55E",  # green
        "accent_streaming": "#22C55E",
        "accent_processing": "#A855F7",
        "accent_working": "#A855F7",
        "accent_error": "#EF4444",
        "accent_api_ready": "#06B6D4",
        "accent_api_listening": "#16A34A",
        "accent_api_hosting": "#F97316",
        "accent_hosting_active": "#F97316",
        "accent_host_loading": "#6B7280",
        "accent_client_connecting": "#60A5FA",
        "accent_client_disconnected": "#EF4444",
        "accent_loading": "#F59E0B",
        "accent_loading_error": "#EF4444",
        "meter_track": "#374151",
        "meter_fill": "#22C55E",
    }

    def __init__(
        self,
        on_toggle: Callable[[], None],
        on_hide: Optional[Callable[[], None]] = None,
        on_transcribe_file: Optional[Callable[[str], None]] = None,
        on_toggle_streaming: Optional[Callable[[], None]] = None,
        get_streaming_on: Optional[Callable[[], bool]] = None,
        on_toggle_remote: Optional[Callable[[], None]] = None,
        get_remote_on: Optional[Callable[[], bool]] = None,
        on_copy_last: Optional[Callable[[], None]] = None,
        on_show_history: Optional[Callable[[], None]] = None,
        position: Optional[tuple[int, int]] = None,
        on_move: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        self._on_toggle = on_toggle
        self._on_hide = on_hide
        self._on_transcribe_file = on_transcribe_file
        self._on_toggle_streaming = on_toggle_streaming
        self._get_streaming_on = get_streaming_on
        self._on_toggle_remote = on_toggle_remote
        self._get_remote_on = get_remote_on
        self._on_copy_last = on_copy_last
        self._on_show_history = on_show_history
        self._position = position
        self._on_move = on_move
        self._history_root = None
        self._rendered_text = ""
        self._root: Optional[tk.Tk] = None
        self._button: Optional[tk.Canvas] = None
        self._meter: Optional[tk.Canvas] = None
        self._stream_label: Optional[tk.Label] = None
        self._remote_label: Optional[tk.Label] = None
        self._status_label: Optional[tk.Label] = None
        self._request_label: Optional[tk.Label] = None
        self._request_caption = ""
        self._text_widget: Optional[tk.Text] = None
        self._scrollbar: Optional[tk.Scrollbar] = None
        self._scrollbar_visible = False
        self._title_bar: Optional[tk.Frame] = None
        self._drag_origin: Optional[tuple[int, int]] = None
        self._current_state = "idle"
        self._current_text = ""
        self._streaming_on = False
        self._remote_on = False
        self._last_level = 0.0
        self._drop_hwnd: Optional[int] = None
        self._drop_prev_wndproc: Optional[int] = None
        # Window that had focus before the island took it, captured from
        # WM_ACTIVATE. Used to forward Enter in remote mode.
        self._previous_hwnd: Optional[int] = None
        self._activate_hwnd: Optional[int] = None
        self._activate_prev_wndproc: Optional[int] = None
        self._activate_wndproc = None
        self._foreground_hook: Optional[int] = None
        self._foreground_hook_proc = None
        self._minimized = False
        self._minimize_btn: Optional[tk.Label] = None
        # Cached at build(): is_minimized is polled from the tray thread.
        self._hwnd_value: Optional[int] = None
        self._notice = ""
        self._notice_color = "muted"
        self._notice_after_id: Optional[str] = None

    # ------------------------------------------------------------------
    # Public lifecycle
    # ------------------------------------------------------------------

    def build(self) -> None:
        """Construct the Tk window. Must run on the main thread."""
        if self._root is not None:
            return
        root = tk.Tk()
        self._root = root
        root.title("Speech Recognition")
        root.geometry(f"{self.WIDTH}x{self.HEIGHT}")
        root.resizable(False, False)
        root.attributes("-topmost", True)
        root.protocol("WM_DELETE_WINDOW", self._handle_hide)
        # Frameless *without* ``overrideredirect``: Tk refuses ``wm
        # iconify`` on override-redirect windows, and ``ShowWindow
        # (SW_MINIMIZE)`` on a WS_POPUP only sets the iconic flag while
        # leaving the window on screen (that was the "minimize gets
        # stuck" bug).  Instead keep Tk's normal toplevel -- so iconify,
        # deiconify, taskbar restore and Alt+F4 all work -- and turn its
        # style into a borderless popup with a taskbar button.
        try:
            root.update_idletasks()
        except Exception:
            pass
        self._apply_frameless_style()
        self._enable_taskbar_button()
        # Translucent island (Windows supports -alpha; anything else
        # keeps the opaque window rather than failing the build).
        try:
            root.attributes("-alpha", self.TRANSLUCENCY_ALPHA)
        except Exception:
            logger.debug("Floating window translucency unsupported", exc_info=True)

        # Main container.
        container = tk.Frame(root, bg=self.COLORS["bg"])
        container.pack(fill="both", expand=True)

        # Drag-to-move strip (also holds the close button).
        title_bar = tk.Frame(container, bg=self.COLORS["bg"], height=18)
        title_bar.pack(fill="x", side="top")
        title_bar.bind("<Button-1>", self._start_drag)
        title_bar.bind("<B1-Motion>", self._on_drag)
        title_bar.bind("<ButtonRelease-1>", self._end_drag)
        self._title_bar = title_bar

        close_btn = tk.Label(
            title_bar,
            text="×",
            fg=self.COLORS["muted"],
            bg=self.COLORS["bg"],
            font=("", 12, "bold"),
            padx=8,
            cursor="hand2",
        )
        close_btn.pack(side="right")

        def _close_click(_event=None) -> str:
            self._handle_hide()
            return "break"  # keep the click away from the drag binding

        close_btn.bind("<Button-1>", _close_click)

        # Minimize: sends the island to the taskbar (it keeps a taskbar
        # button of its own), so one click brings it back.  The window
        # stays alive -- recording, hotkeys and hosting are untouched.
        minimize_btn = tk.Label(
            title_bar,
            text="–",
            fg=self.COLORS["muted"],
            bg=self.COLORS["bg"],
            font=("", 12, "bold"),
            padx=6,
            cursor="hand2",
        )
        minimize_btn.pack(side="right")

        def _minimize_click(_event=None) -> str:
            self._handle_minimize()
            return "break"  # keep the click away from the drag binding

        minimize_btn.bind("<Button-1>", _minimize_click)
        self._minimize_btn = minimize_btn
        if self._on_copy_last is not None:
            copy_btn = tk.Label(
                title_bar, text="Copy last", fg=self.COLORS["fg"],
                bg=self.COLORS["bg"], padx=8, cursor="hand2", font=("", 9),
            )
            copy_btn.pack(side="right")
            copy_btn.bind("<Button-1>", lambda _e: self._handle_copy_last())
        if self._on_show_history is not None:
            history_btn = tk.Label(title_bar, text="History", fg=self.COLORS["fg"],
                                   bg=self.COLORS["bg"], padx=8, cursor="hand2", font=("", 9))
            history_btn.pack(side="right")
            history_btn.bind("<Button-1>", lambda _e: self._on_show_history())

        # Body: left column (round mic button + level meter + streaming
        # toggle), status + text on the right.
        body = tk.Frame(container, bg=self.COLORS["bg"])
        body.pack(fill="both", expand=True, padx=self.PADDING, pady=(0, self.PADDING))

        left = tk.Frame(body, bg=self.COLORS["bg"])
        left.pack(side="left", padx=(0, 10))

        self._button = tk.Canvas(
            left,
            width=self.BUTTON_SIZE,
            height=self.BUTTON_SIZE,
            bg=self.COLORS["bg"],
            highlightthickness=0,
            cursor="hand2",
        )
        self._button.pack(side="top")
        self._button.bind("<Button-1>", lambda _e: self._handle_toggle())
        self._draw_button()

        # Voice meter: thin bar under the mic button, driven at ~10 Hz
        # by the existing audio level monitor. Redraws one rectangle;
        # cheap enough to update live without hurting efficiency.
        self._meter = tk.Canvas(
            left,
            width=self.BUTTON_SIZE,
            height=self.METER_HEIGHT,
            bg=self.COLORS["bg"],
            highlightthickness=0,
        )
        self._meter.pack(side="top", pady=(4, 0))
        self._draw_meter(0.0)

        # Streaming on/off toggle. Hidden when the caller did not supply
        # a toggle callback so embedders without streaming keep the
        # compact layout.
        if self._on_toggle_streaming is not None:
            self._stream_label = tk.Label(
                left,
                text=self._stream_text(),
                fg=self.COLORS["muted"],
                bg=self.COLORS["bg"],
                font=("", 8),
                cursor="hand2",
            )
            self._stream_label.pack(side="top", pady=(2, 0))
            self._stream_label.bind(
                "<Button-1>", lambda _e: self._handle_stream_toggle()
            )

        # Remote/local transcription target toggle. Hidden without a
        # callback, same as the streaming toggle above.
        if self._on_toggle_remote is not None:
            self._remote_label = tk.Label(
                left,
                text=self._remote_text(),
                fg=self.COLORS["muted"],
                bg=self.COLORS["bg"],
                font=("", 8, "bold"),
                cursor="hand2",
            )
            self._remote_label.pack(side="top", pady=(2, 0))
            self._remote_label.bind(
                "<Button-1>", lambda _e: self._handle_remote_toggle()
            )

        right = tk.Frame(body, bg=self.COLORS["bg"])
        right.pack(side="left", fill="both", expand=True)

        self._status_label = tk.Label(
            right,
            text="Idle",
            fg=self.COLORS["muted"],
            bg=self.COLORS["bg"],
            font=("", 9),
            anchor="w",
        )
        self._status_label.pack(anchor="w", fill="x")
        self._request_label = tk.Label(
            right, text="", fg=self.COLORS["muted"], bg=self.COLORS["bg"],
            font=("", 9), anchor="w",
        )
        self._request_label.pack(anchor="w", fill="x")

        text_frame = tk.Frame(right, bg=self.COLORS["bg"])
        text_frame.pack(fill="both", expand=True)
        scrollbar = tk.Scrollbar(text_frame, orient="vertical")
        self._scrollbar = scrollbar
        self._text_widget = tk.Text(
            text_frame, width=1, height=1, wrap="word", state="disabled",
            fg=self.COLORS["fg"],
            bg=self.COLORS["bg"],
            font=("", 10),
            relief="flat", highlightthickness=0, takefocus=True, exportselection=False,
            yscrollcommand=self._on_text_scroll,
        )
        self._text_widget.pack(side="left", fill="both", expand=True)
        scrollbar.configure(command=self._text_widget.yview)
        self._enable_selection(self._text_widget)
        self._text_widget.bind("<ButtonRelease-1>", lambda _e: self.set_text(self._current_text), add="+")
        # Widget-level binding outranks the Text class binding, so Return
        # never inserts a newline if the widget is temporarily editable.
        self._text_widget.bind("<Return>", self._handle_return, add="+")
        self._text_widget.bind("<KP_Enter>", self._handle_return, add="+")
        self.set_text(self._current_text)

        # Esc closes (mirrors the standard convention).
        root.bind("<Escape>", lambda _e: self._handle_hide())
        # In remote mode, Enter belongs to the application underneath.
        # The toplevel tag is in every child's bindtags, so root.bind
        # already covers the island's frames/labels; _handle_return also
        # ignores other toplevels (settings, history, dialogs).
        root.bind("<Return>", self._handle_return)
        root.bind("<KP_Enter>", self._handle_return)

        # Drag-and-drop a media file onto the floating island to
        # transcribe it.  No-op on platforms without the Win32 shell API.
        self._register_drop_target()
        # Ensure WM_ACTIVATE is tracked even if drag/drop registration
        # failed (its WndProc subclass normally does this for us).
        self._install_activate_tracking()
        # A real cross-process click often delivers WM_ACTIVATE with
        # lParam=0, so also track the system foreground changes.
        self._install_foreground_tracking()
        root.update_idletasks()
        if self._position is not None:
            x, y = self._screen_position(*self._position)
            self._move_to(x, y)
        else:
            self._keep_on_screen()

    def hide_now(self) -> None:
        """Make the window invisible immediately.

        Called from Tk callbacks (X / Escape / Alt+F4) *before* any
        teardown.  ``withdraw`` cannot hang and does not depend on the
        interpreter surviving, so the island disappears even if the
        destroy below is delayed or fails.
        """
        root = self._root
        if root is None:
            return
        try:
            root.withdraw()
        except Exception:
            logger.debug("Floating window withdraw failed", exc_info=True)

    def destroy(self) -> None:
        self._history_root = None  # child Toplevel is destroyed with its parent
        if self._root is not None:
            # Hide first: a failed teardown must never leave a visible,
            # unpumped dead window behind.
            self.hide_now()
            self._remember_position()
            try:
                self._unregister_drop_target()
            except Exception:
                pass
            try:
                self._unregister_activate_tracking()
            except Exception:
                pass
            try:
                self._unregister_foreground_tracking()
            except Exception:
                pass
            root = self._root
            # Drop the reference before destroying so a failure cannot
            # leave us pointing at a half-dead interpreter.
            self._root = None
            try:
                root.destroy()
            except Exception:
                logger.warning("Floating window teardown failed", exc_info=True)
        self._hwnd_value = None
        self._text_widget = None
        self._scrollbar = None
        self._scrollbar_visible = False
        self._minimized = False
        self._rendered_text = ""
        self._request_label = None
        self._request_caption = ""
        self._notice = ""
        self._notice_after_id = None

    # ------------------------------------------------------------------
    # State updates
    # ------------------------------------------------------------------

    def set_state(self, state: str) -> None:
        if self._current_state == state:
            return
        self._current_state = state
        self._draw_button()
        self._notice = ""
        self._apply_status()

    def _apply_status(self) -> None:
        """Render the status line: a pending notice wins over the state."""
        if self._status_label is None:
            return
        try:
            if self._notice:
                self._status_label.configure(
                    text=self._notice,
                    fg=self.COLORS.get(self._notice_color, self.COLORS["muted"]),
                )
                return
            self._status_label.configure(
                text=STATE_LABELS.get(self._current_state, self._current_state.title()),
                fg=self.COLORS.get(
                    f"accent_{self._current_state}", self.COLORS["muted"]
                ),
            )
        except Exception:
            pass

    def show_notice(self, text: str, *, error: bool = False, seconds: float = 6.0) -> None:
        """Show a short message in the status line.

        A dropped file that is rejected, a busy app or a decode failure
        used to be invisible: the island simply did nothing, which looks
        exactly like a broken drag-and-drop.  The notice is replaced by
        the state label again after a few seconds.
        """
        self._notice = text or ""
        self._notice_color = "accent_error" if error else "muted"
        self._apply_status()
        if self._root is None or not self._notice:
            return
        try:
            if self._notice_after_id is not None:
                self._root.after_cancel(self._notice_after_id)
            self._notice_after_id = self._root.after(
                int(max(1.0, seconds) * 1000), self._clear_notice
            )
        except Exception:
            logger.debug("Could not schedule the notice timer", exc_info=True)

    def _clear_notice(self) -> None:
        self._notice_after_id = None
        self._notice = ""
        self._apply_status()

    def _on_text_scroll(self, first, last) -> None:
        """Show a scrollbar only when the current text actually overflows."""
        if self._scrollbar is None or self._text_widget is None:
            return
        first, last = float(first), float(last)
        self._scrollbar.set(first, last)
        visible = first > 0.0 or last < 1.0
        if visible == self._scrollbar_visible:
            return
        self._scrollbar_visible = visible
        if visible:
            self._scrollbar.pack(side="right", fill="y", before=self._text_widget)
        else:
            self._scrollbar.pack_forget()

    def set_request_progress(self, progress: Optional[RequestProgressSnapshot]) -> None:
        caption = progress.caption if progress is not None else ""
        if self._request_label is None or caption == self._request_caption:
            return
        color = "accent_ready" if progress and progress.phase == "done" else "muted"
        if progress and progress.active_count:
            color = "accent_loading" if progress.phase == "retrying" else "accent_working"
        self._request_label.configure(text=caption, fg=self.COLORS[color])
        self._request_caption = caption

    def set_text(self, text: str) -> None:
        old_text = self._rendered_text
        self._current_text = text or ""
        if self._text_widget is not None:
            try:
                if self._current_text == old_text:
                    return
                append = self._current_text.startswith(old_text)
                if not append and self._text_widget.tag_ranges("sel"):
                    return  # keep selected passage stable until deselected
                # Follow live additions only if the reader was already at the
                # bottom. Scrolling up to read must not fight incoming chunks.
                first, last = self._text_widget.yview()
                follow = not old_text or last >= 0.99
                self._text_widget.configure(state="normal")
                if append:
                    self._text_widget.insert("end-1c", self._current_text[len(old_text):])
                else:
                    self._text_widget.delete("1.0", "end")
                    self._text_widget.insert("1.0", self._current_text)
                self._text_widget.configure(state="disabled")
                self._rendered_text = self._current_text
                if follow:
                    self._text_widget.see("end")
                else:
                    self._text_widget.yview_moveto(first)
            except Exception:
                pass

    @staticmethod
    def _enable_selection(widget) -> None:
        """Read-only means no editing, not no selecting/copying."""
        def copy(_event=None):
            try:
                import pyperclip

                pyperclip.copy(widget.get("sel.first", "sel.last"))
            except tk.TclError:
                pass
            except Exception:
                logger.exception("Could not copy selected transcript")
            return "break"

        def select_all(_event=None):
            widget.tag_add("sel", "1.0", "end-1c")
            return "break"

        widget.bind("<Control-c>", copy)
        widget.bind("<Control-C>", copy)
        widget.bind("<Control-a>", select_all)
        menu = tk.Menu(widget, tearoff=False)
        menu.add_command(label="Copy selection", command=copy)
        menu.add_command(label="Select all", command=select_all)

        def popup(event):
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()
        widget.bind("<Button-3>", popup)

    def show_history(self, text: str) -> None:
        """Small modeless history reader, sharing this window's Tk pump."""
        if self._root is None:
            return
        if self._history_root is not None:
            try:
                self._history_root.destroy()
            except tk.TclError:
                pass
        popup = tk.Toplevel(self._root)
        self._history_root = popup
        popup.title("Dictation history")
        popup.geometry("600x440")
        scrollbar = tk.Scrollbar(popup, orient="vertical")
        scrollbar.pack(side="right", fill="y")
        widget = tk.Text(popup, wrap="word", yscrollcommand=scrollbar.set, exportselection=False)
        widget.pack(fill="both", expand=True)
        scrollbar.configure(command=widget.yview)
        widget.insert("1.0", text or "No completed dictations yet.")
        widget.configure(state="disabled")
        self._enable_selection(widget)

    def _handle_copy_last(self) -> None:
        if self._on_copy_last is not None:
            try:
                self._on_copy_last()
            except Exception:
                logger.exception("Floating window copy failed")

    def set_streaming(self, on: bool) -> None:
        """Reflect the streaming-mode toggle. Safe to call pre-build."""
        on = bool(on)
        if on == self._streaming_on and self._stream_label is not None:
            return
        self._streaming_on = on
        if self._stream_label is not None:
            try:
                self._stream_label.configure(text=self._stream_text())
            except Exception:
                pass

    def set_level(self, level: float) -> None:
        """Update the voice meter (0.0-1.0, clamped). Safe pre-build.

        Redraws only on meaningful change to avoid canvas churn; the
        controller already funnels this through the 50ms UI pump, so
        ~10 Hz level updates stay cheap.
        """
        try:
            level = max(0.0, min(1.0, float(level)))
        except (TypeError, ValueError):
            return
        if self._meter is not None and (level == self._last_level or (
            level > 0.0 and abs(level ** 0.5 - self._last_level ** 0.5) < 0.02
        )):
            return
        self._last_level = level
        self._draw_meter(level)

    def _stream_text(self) -> str:
        return "STREAM ON" if self._streaming_on else "STREAM OFF"

    def _handle_stream_toggle(self) -> None:
        if self._on_toggle_streaming is None:
            return
        try:
            self._on_toggle_streaming()
        except Exception:
            logger.exception("Floating window streaming toggle failed")

    def set_remote(self, on: bool) -> None:
        """Reflect remote (vs local) transcription target. Safe pre-build."""
        on = bool(on)
        if on == self._remote_on and self._remote_label is not None:
            return
        self._remote_on = on
        if self._remote_label is not None:
            try:
                self._remote_label.configure(text=self._remote_text())
            except Exception:
                pass

    def _remote_text(self) -> str:
        return "REMOTE" if self._remote_on else "LOCAL"

    def _handle_remote_toggle(self) -> None:
        if self._on_toggle_remote is None:
            return
        try:
            self._on_toggle_remote()
        except Exception:
            logger.exception("Floating window remote toggle failed")

    def _handle_return(self, _event=None):
        """Pass Enter down to the app underneath while in remote mode.

        Text delivery in remote mode goes to the host, so Enter should
        submit in the focused application rather than being swallowed by
        Tk. Local mode keeps the normal behaviour.
        """
        # The toplevel binding is shared by the island's children; ignore
        # Return from any other Tk toplevel (settings, history, dialogs).
        widget = getattr(_event, "widget", None) if _event is not None else None
        if widget is not None:
            try:
                if widget.winfo_toplevel() is not self._root:
                    return None
            except Exception:
                pass

        # Log before the remote check so a user report can distinguish
        # "key never reached Tk" from "key arrived but remote mode is off".
        logger.info(
            "Floating Enter received: remote=%s widget=%s",
            self._remote_on,
            type(widget).__name__ if widget is not None else "synthetic",
        )

        if not self._remote_on or os.name != "nt":
            return None

        logger.info(
            "Floating Enter in remote mode: target_hwnd=%s",
            getattr(self, "_previous_hwnd", None),
        )
        self._forward_enter()
        return "break"

    @staticmethod
    def _enter_target_rejection(user32, kernel32, hwnd) -> str:
        """Return a short reason when ``hwnd`` must not receive Enter."""
        import ctypes
        from ctypes import wintypes

        try:
            # Owned windows (tooltips, menus) resolve to their owner, so
            # validate the window that would actually receive the key.
            root = int(user32.GetAncestor(hwnd, 4) or hwnd)  # GA_ROOTOWNER
            if not user32.IsWindow(root):
                return "not a window"
            if not user32.IsWindowVisible(root):
                return "invisible"
            if user32.IsIconic(root):
                return "minimized"
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
            if int(pid.value) == int(kernel32.GetCurrentProcessId()):
                # Settings/hotkey dialogs are our own Tk windows. Sending
                # Enter there would press their default button.
                return "belongs to this app"
            buf = ctypes.create_unicode_buffer(128)
            if user32.GetClassNameW(root, buf, len(buf)):
                if buf.value in {"#32768", "Shell_TrayWnd", "tooltips_class32"}:
                    return f"shell window {buf.value}"
            return ""
        except Exception:
            return "validation failed"

    def _forward_enter(self) -> None:
        if os.name != "nt":
            return
        import ctypes
        from ctypes import wintypes

        try:
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            user32.IsWindow.argtypes = [wintypes.HWND]
            user32.IsWindow.restype = wintypes.BOOL
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetAncestor.restype = wintypes.HWND
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
            ]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.IsIconic.argtypes = [wintypes.HWND]
            user32.IsIconic.restype = wintypes.BOOL
            user32.GetClassNameW.argtypes = [
                wintypes.HWND, wintypes.LPWSTR, ctypes.c_int
            ]
            user32.GetClassNameW.restype = ctypes.c_int
            kernel32.GetCurrentProcessId.restype = wintypes.DWORD

            own = self._hwnd()
            captured = self._previous_hwnd
            if captured is not None:
                # WinEvent may report a child; activate its top-level owner.
                captured = int(
                    user32.GetAncestor(captured, 4) or captured
                )
            if captured is not None and own is not None and captured == own:
                captured = None

            if captured is not None:
                reason = self._enter_target_rejection(
                    user32, kernel32, captured
                )
                if reason:
                    logger.info(
                        "Enter forward: target hwnd=%s rejected (%s); "
                        "skipping",
                        captured,
                        reason,
                    )
                    return
                try:
                    if not user32.SetForegroundWindow(captured):
                        logger.info(
                            "Enter forward: SetForegroundWindow refused "
                            "hwnd=%s; skipping",
                            captured,
                        )
                        return
                    time.sleep(0.05)
                    current = int(user32.GetForegroundWindow() or 0)
                    if current != captured:
                        logger.info(
                            "Enter forward: focus is hwnd=%s, expected %s; "
                            "skipping",
                            current,
                            captured,
                        )
                        return
                    self._send_enter(user32)
                except Exception:
                    logger.exception(
                        "Could not forward Enter to the captured window"
                    )
                return

            # No captured window: hide the island briefly so the app
            # underneath becomes foreground, then send Enter there. This
            # is the only path that sends to a window we did not record.
            root = self._root
            if root is None:
                return
            root.withdraw()
            fallback_target = 0
            try:
                root.update_idletasks()
                for _ in range(5):
                    time.sleep(0.05)
                    fallback_target = int(user32.GetForegroundWindow() or 0)
                    if fallback_target and (
                        own is None or fallback_target != own
                    ):
                        break
                if not fallback_target or (
                    own is not None and fallback_target == own
                ):
                    logger.info(
                        "Enter forward: no underlying window became "
                        "foreground; skipping"
                    )
                    return
                fallback_target = int(
                    user32.GetAncestor(fallback_target, 4) or fallback_target
                )
                reason = self._enter_target_rejection(
                    user32, kernel32, fallback_target
                )
                if reason:
                    logger.info(
                        "Enter forward: fallback target hwnd=%s rejected "
                        "(%s); skipping",
                        fallback_target,
                        reason,
                    )
                    return
                if not user32.SetForegroundWindow(fallback_target):
                    logger.info(
                        "Enter forward: SetForegroundWindow refused "
                        "fallback hwnd=%s; skipping",
                        fallback_target,
                    )
                    return
                time.sleep(0.05)
                current = int(user32.GetForegroundWindow() or 0)
                if current != fallback_target:
                    logger.info(
                        "Enter forward: fallback focus is hwnd=%s, "
                        "expected %s; skipping",
                        current,
                        fallback_target,
                    )
                    return
                self._send_enter(user32)
            finally:
                root.deiconify()
                if fallback_target and (
                    own is None or fallback_target != own
                ):
                    try:
                        user32.SetForegroundWindow(fallback_target)
                    except Exception:
                        logger.debug(
                            "Could not restore focus after Enter forwarding",
                            exc_info=True,
                        )
        except Exception:
            logger.exception("Could not forward Enter in remote mode")

    @staticmethod
    def _send_enter(user32) -> None:
        try:
            user32.keybd_event(VK_RETURN, 0, 0, 0)
            user32.keybd_event(VK_RETURN, 0, KEYEVENTF_KEYUP, 0)
            logger.info("Forwarded Enter to underlying window (remote mode)")
        except Exception:
            logger.exception("Could not send Enter keystroke")

    def _draw_meter(self, level: float) -> None:
        if self._meter is None:
            return
        try:
            self._meter.delete("all")
            w = self.BUTTON_SIZE
            h = self.METER_HEIGHT
            self._meter.create_rectangle(
                0, 0, w, h, fill=self.COLORS["meter_track"], outline=""
            )
            # A perceptual display curve makes quiet speech visible without
            # changing recorded audio or running additional DSP/model work.
            fill_w = int(w * max(0.0, min(1.0, level)) ** 0.5)
            if fill_w > 0:
                color = (
                    self.COLORS["meter_fill"]
                    if level < 0.8
                    else "#EF4444"
                )
                self._meter.create_rectangle(
                    0, 0, fill_w, h, fill=color, outline=""
                )
        except Exception:
            logger.exception("Floating window: failed to draw meter")

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _draw_button(self) -> None:
        if self._button is None:
            return
        try:
            self._button.delete("all")
            color = self.COLORS.get(
                f"accent_{self._current_state}",
                self.COLORS["accent_idle"],
            )
            pad = 4
            self._button.create_oval(
                pad,
                pad,
                self.BUTTON_SIZE - pad,
                self.BUTTON_SIZE - pad,
                fill=color,
                outline="",
            )
            # Microphone glyph (simple rectangle + stand) drawn in white.
            cx = self.BUTTON_SIZE / 2
            cy = self.BUTTON_SIZE / 2
            self._button.create_rectangle(
                cx - 6, cy - 10, cx + 6, cy + 4,
                fill="#FFFFFF", outline="",
            )
            self._button.create_arc(
                cx - 10, cy - 4, cx + 10, cy + 12,
                start=0, extent=-180, style="arc",
                outline="#FFFFFF", width=2,
            )
            self._button.create_line(
                cx, cy + 12, cx, cy + 18,
                fill="#FFFFFF", width=2,
            )
        except Exception:
            logger.exception("Floating window: failed to draw button")

    def _handle_toggle(self) -> None:
        try:
            self._on_toggle()
        except Exception:
            logger.exception("Floating window toggle handler failed")

    def _handle_hide(self) -> None:
        """Hide the island (X / Escape / Alt+F4). Never quits the app.

        The window is withdrawn *first*: even if the application's hide
        callback or the Tk teardown fails, the user must not be left
        with a frozen, unpumped window on screen.  When a callback owns
        the teardown (the normal case) it destroys the window itself;
        the fallback below only runs if it did not.
        """
        self.hide_now()
        if self._on_hide is not None:
            try:
                self._on_hide()
            except Exception:
                logger.exception("Floating window hide handler failed")
        if self._root is not None:
            # The callback returned without tearing the window down (or
            # raised): finish the job ourselves so no ghost remains.
            self.destroy()

    # ------------------------------------------------------------------
    # Minimize / restore (taskbar)
    # ------------------------------------------------------------------

    def _top_hwnd(self) -> Optional[int]:
        """The real top-level HWND (Tk's wrapper), or None."""
        root = self._root
        if root is None:
            return None
        try:
            frame = root.wm_frame()
            if isinstance(frame, str) and frame not in ("", "0x0"):
                return int(frame, 16)
        except Exception:
            logger.debug("Could not read wm_frame", exc_info=True)
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetAncestor.restype = wintypes.HWND
            hwnd = int(root.winfo_id())
            return int(user32.GetAncestor(hwnd, 2) or hwnd)
        except Exception:
            return None

    def _apply_frameless_style(self) -> None:
        """Make the toplevel borderless while keeping a taskbar button.

        ``overrideredirect(True)`` gives a frameless window but also makes
        ``wm iconify`` impossible (Tk raises "override-redirect flag is
        set") and turns the window into a WS_POPUP that Windows will not
        visually minimize.  Changing the *style* to a popup with a system
        menu and a minimize box keeps Tk's frame arithmetic at zero and
        leaves minimize/restore/taskbar/Alt+F4 working.
        """
        if os.name != "nt":
            # Other platforms: Tk has no way to combine the frameless look
            # with a taskbar button; keep the frameless behaviour.
            try:
                self._root.overrideredirect(True)
            except Exception:
                pass
            return
        hwnd = self._hwnd_value if self._hwnd_value is not None else self._top_hwnd()
        if hwnd is None:
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            GWL_STYLE = -16
            GWL_EXSTYLE = -20
            WS_POPUP = 0x80000000
            WS_SYSMENU = 0x00080000
            WS_MINIMIZEBOX = 0x00020000
            WS_CAPTION = 0x00C00000
            WS_THICKFRAME = 0x00040000
            WS_MAXIMIZEBOX = 0x00010000
            WS_EX_APPWINDOW = 0x00040000
            WS_EX_TOOLWINDOW = 0x00000080
            SWP_FRAMECHANGED = 0x0020
            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_NOZORDER = 0x0004
            SWP_NOACTIVATE = 0x0010
            try:
                for name, argtypes, restype in (
                    ("GetWindowLongW", [wintypes.HWND, ctypes.c_int], ctypes.c_long),
                    ("SetWindowLongW", [wintypes.HWND, ctypes.c_int, ctypes.c_long], ctypes.c_long),
                    ("SetWindowPos", [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, wintypes.UINT], wintypes.BOOL),
                ):
                    fn = getattr(user32, name)
                    fn.argtypes = argtypes
                    fn.restype = restype
            except Exception:
                # Signature hints are optional; the calls still work.
                logger.debug("Could not set Win32 signatures", exc_info=True)

            style = user32.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
            style &= ~(WS_CAPTION | WS_THICKFRAME | WS_MAXIMIZEBOX)
            style |= WS_POPUP | WS_SYSMENU | WS_MINIMIZEBOX
            user32.SetWindowLongW(hwnd, GWL_STYLE, style)
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
            ex = (ex | WS_EX_APPWINDOW) & ~WS_EX_TOOLWINDOW
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex)
            # Remove the frame and force the exact compact size: Tk's
            # cached frame extents would otherwise leave the window 16 px
            # wider after the style change.
            user32.SetWindowPos(
                hwnd, None, 0, 0, self.WIDTH, self.HEIGHT,
                SWP_FRAMECHANGED | SWP_NOMOVE
                | SWP_NOZORDER | SWP_NOACTIVATE,
            )
            self._hwnd_value = hwnd
        except Exception:
            logger.exception("Could not apply the frameless window style")

    def _hwnd(self) -> Optional[int]:
        # Prefer the value cached at build time; this is called from the
        # tray thread via is_minimized, where Tk calls are not safe.
        if self._hwnd_value is not None:
            return self._hwnd_value
        return self._top_hwnd()

    def _enable_taskbar_button(self) -> None:
        """Give the frameless island a normal taskbar button.

        A ``overrideredirect`` window has no caption, so Windows shows
        no taskbar entry for it: "minimize" would mean "gone with no way
        back".  ``WS_EX_APPWINDOW`` makes the shell treat the window as
        an application window, which gives it a taskbar button the user
        can click to restore it.  The island keeps its frameless look.
        """
        if os.name != "nt":
            return
        hwnd = self._hwnd()
        if hwnd is None:
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            GWL_EXSTYLE = -20
            WS_EX_APPWINDOW = 0x00040000
            WS_EX_TOOLWINDOW = 0x00000080
            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_NOZORDER = 0x0004
            SWP_NOACTIVATE = 0x0010
            SWP_FRAMECHANGED = 0x0020

            try:
                user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
                user32.GetWindowLongW.restype = ctypes.c_long
                user32.SetWindowLongW.argtypes = [
                    wintypes.HWND, ctypes.c_int, ctypes.c_long
                ]
                user32.SetWindowLongW.restype = ctypes.c_long
                user32.SetWindowPos.argtypes = [
                    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                    ctypes.c_int, ctypes.c_int, wintypes.UINT,
                ]
                user32.SetWindowPos.restype = wintypes.BOOL
            except Exception:
                # Signature hints are optional; a host that refuses them
                # still gets a working taskbar button.
                logger.debug("Could not set Win32 signatures", exc_info=True)

            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
            style |= WS_EX_APPWINDOW
            style &= ~WS_EX_TOOLWINDOW
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
            # Let the shell re-evaluate the taskbar presence.
            user32.SetWindowPos(
                hwnd, None, 0, 0, 0, 0,
                SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE
                | SWP_FRAMECHANGED,
            )
        except Exception:
            logger.debug(
                "Could not give the floating window a taskbar button",
                exc_info=True,
            )

    def _set_minimized(self, minimized: bool) -> None:
        """Minimize to the taskbar / restore from it.

        Tk refuses ``wm iconify`` on override-redirect windows ("can't
        iconify: override-redirect flag is set"), so the calls go
        straight to Win32.  The window is not destroyed: recording,
        hotkeys and the API host keep running while it is minimized.
        """
        if self._root is None:
            return
        # Tk's own iconify/deiconify: the window is a normal toplevel (the
        # borderless popup style keeps it minimizable), so Tk tracks the
        # state and a taskbar click restores it through WM_SYSCOMMAND.
        try:
            if minimized:
                self._root.iconify()
            else:
                self._root.deiconify()
            self._minimized = bool(minimized)
            return
        except Exception:
            logger.debug("Tk iconify/deiconify failed; using Win32", exc_info=True)
        if os.name != "nt":
            return
        hwnd = self._hwnd()
        if hwnd is None:
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            SW_MINIMIZE = 6
            SW_RESTORE = 9
            try:
                user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
                user32.ShowWindow.restype = wintypes.BOOL
            except Exception:
                logger.debug("Could not set Win32 signatures", exc_info=True)
            user32.ShowWindow(hwnd, SW_MINIMIZE if minimized else SW_RESTORE)
            self._minimized = bool(minimized)
        except Exception:
            logger.debug("Could not minimize the floating window", exc_info=True)

    def _handle_minimize(self) -> None:
        """Send the island to the taskbar without stopping anything."""
        try:
            self._enable_taskbar_button()
            self._set_minimized(True)
        except Exception:
            logger.exception("Floating window minimize handler failed")

    def restore(self) -> None:
        """Bring the island back from the taskbar. Safe from any thread."""
        if self._root is None:
            return
        try:
            self._root.after(0, lambda: self._set_minimized(False))
        except Exception:
            logger.debug("Could not schedule floating window restore", exc_info=True)

    @property
    def is_minimized(self) -> bool:
        """True when the island is actually minimized to the taskbar.

        The cached flag can lag behind a user restoring the window by
        clicking its taskbar button (that path never calls
        ``_set_minimized``), so ask Windows as well.
        """
        if os.name == "nt":
            hwnd = self._hwnd()
            if hwnd is not None:
                try:
                    import ctypes

                    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
                    user32.IsIconic.argtypes = [ctypes.c_void_p]
                    user32.IsIconic.restype = ctypes.c_int
                    return bool(user32.IsIconic(hwnd))
                except Exception:
                    logger.debug("Could not query the minimized state", exc_info=True)
        return bool(self._minimized)

    def _start_drag(self, event: tk.Event) -> None:
        if self._root is None:
            return
        self._drag_origin = (event.x_root, event.y_root)

    def _on_drag(self, event: tk.Event) -> None:
        if self._root is None or self._drag_origin is None:
            return
        dx = event.x_root - self._drag_origin[0]
        dy = event.y_root - self._drag_origin[1]
        x = self._root.winfo_x() + dx
        y = self._root.winfo_y() + dy
        x, y = self._screen_position(x, y, pointer=(event.x_root, event.y_root))
        self._move_to(x, y)
        self._drag_origin = (event.x_root, event.y_root)

    def _end_drag(self, _event: tk.Event) -> None:
        self._drag_origin = None
        self._remember_position()

    def _remember_position(self) -> None:
        if self._root is None or self._on_move is None:
            return
        try:
            x, y = self._root.winfo_x(), self._root.winfo_y()
            self._position = (x, y)
            self._on_move(x, y)
        except Exception:
            logger.debug("Could not remember floating window position", exc_info=True)

    def _screen_position(self, x: int, y: int, pointer=None) -> tuple[int, int]:
        """Clamp to the nearest monitor's work area; no display settings edits."""
        if self._root is None:
            return x, y
        try:
            width, height = self._root.winfo_width(), self._root.winfo_height()
            if os.name == "nt":
                import ctypes
                from ctypes import wintypes

                class MonitorInfo(ctypes.Structure):
                    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

                user32 = ctypes.windll.user32
                user32.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
                user32.MonitorFromRect.restype = wintypes.HANDLE
                user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
                user32.GetMonitorInfoW.restype = wintypes.BOOL
                rect = (wintypes.RECT(pointer[0], pointer[1], pointer[0] + 1, pointer[1] + 1)
                        if pointer else wintypes.RECT(x, y, x + width, y + height))
                monitor = user32.MonitorFromRect(ctypes.byref(rect), 2)  # nearest
                info = MonitorInfo()
                info.cbSize = ctypes.sizeof(info)
                if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                    return x, y  # fail open, never disrupt dragging
                bounds = info.rcWork
                area = (bounds.left, bounds.top, bounds.right, bounds.bottom)
            else:
                area = (self._root.winfo_vrootx(), self._root.winfo_vrooty(),
                        self._root.winfo_vrootx() + self._root.winfo_vrootwidth(),
                        self._root.winfo_vrooty() + self._root.winfo_vrootheight())
            return clamp_window_position(x, y, width, height, area)
        except Exception:
            return x, y

    def _move_to(self, x: int, y: int) -> None:
        if self._root is None:
            return
        if os.name == "nt":
            # Tk negative geometry offsets mean distance from the RIGHT edge,
            # not negative virtual-desktop coordinates. Use the window handle
            # for secondary monitors left/above primary, without activation.
            try:
                import ctypes
                from ctypes import wintypes

                user32 = ctypes.windll.user32
                user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
                user32.GetAncestor.restype = wintypes.HWND
                user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                               ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
                user32.SetWindowPos.restype = wintypes.BOOL
                hwnd = user32.GetAncestor(self._root.winfo_id(), 2)
                if user32.SetWindowPos(hwnd, None, x, y, 0, 0, 0x0015):
                    return  # NOSIZE | NOZORDER | NOACTIVATE
            except Exception:
                pass
        self._root.geometry(f"{x:+d}{y:+d}")

    def _keep_on_screen(self) -> None:
        if self._root is not None:
            x, y = self._screen_position(self._root.winfo_x(), self._root.winfo_y())
            self._move_to(x, y)

    # ------------------------------------------------------------------
    # File drag-and-drop (Windows Win32 shell drag-drop)
    # ------------------------------------------------------------------

    def _register_drop_target(self) -> None:
        """Enable dropping files onto this window (Windows only).

        Uses the Win32 ``DragAcceptFiles`` / ``WM_DROPFILES`` API via
        ctypes.  Other platforms silently skip this (tkinter has no
        built-in file DnD on the standalone build).
        """
        if self._root is None or os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]

            # 64-bit-safe signatures FIRST: without these, handles get
            # truncated to 32-bit ints and the process dies with an
            # access violation on the first forwarded window message.
            user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.GetWindowLongPtrW.restype = ctypes.c_void_p
            user32.SetWindowLongPtrW.argtypes = [
                wintypes.HWND, ctypes.c_int, ctypes.c_void_p
            ]
            user32.SetWindowLongPtrW.restype = ctypes.c_void_p
            user32.CallWindowProcW.argtypes = [
                ctypes.c_void_p, wintypes.HWND,
                wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
            ]
            user32.CallWindowProcW.restype = ctypes.c_ssize_t
            shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
            shell32.DragAcceptFiles.restype = None
            shell32.DragQueryFileW.argtypes = [
                wintypes.HANDLE, wintypes.UINT,
                wintypes.LPWSTR, wintypes.UINT,
            ]
            shell32.DragQueryFileW.restype = wintypes.UINT
            shell32.DragFinish.argtypes = [wintypes.HANDLE]
            shell32.DragFinish.restype = None

            WM_DROPFILES = 0x0233
            GWL_WNDPROC = -4
            GA_ROOT = 2

            hwnd = int(self._root.winfo_id())
            try:
                # The shell delivers the drop to the top-level window that
                # accepted files; resolve it the same way the move code
                # does so a child HWND can never be the target.
                user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
                user32.GetAncestor.restype = wintypes.HWND
                root_hwnd = int(user32.GetAncestor(hwnd, GA_ROOT) or 0)
                if root_hwnd:
                    hwnd = root_hwnd
            except Exception:
                logger.debug("Could not resolve the drop target HWND", exc_info=True)
            self._drop_hwnd = hwnd

            # Accept dropped files for this window.
            shell32.DragAcceptFiles(hwnd, True)

            # Subclass the window proc so we receive WM_DROPFILES.
            self._drop_prev_wndproc = user32.GetWindowLongPtrW(hwnd, GWL_WNDPROC)

            wndproc_type = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t,
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            )

            def _wndproc(
                h: wintypes.HWND,
                msg: wintypes.UINT,
                wp: wintypes.WPARAM,
                lp: wintypes.LPARAM,
            ) -> int:
                if msg == WM_ACTIVATE:
                    try:
                        state = int(wp) & 0xFFFF
                        if state in (WA_ACTIVE, WA_CLICKACTIVE):
                            deactivated = int(lp)
                            logger.debug(
                                "WM_ACTIVATE hwnd=%s state=%s deactivated=%s",
                                int(h),
                                state,
                                deactivated,
                            )
                            if deactivated and deactivated != int(h):
                                self._previous_hwnd = deactivated
                    except Exception:
                        logger.debug(
                            "Could not capture previous foreground window",
                            exc_info=True,
                        )
                if msg == WM_DROPFILES:
                    try:
                        self._on_drop_files(int(lp))
                    except Exception:
                        logger.exception("Floating window drop handling failed")
                    return 0
                if self._drop_prev_wndproc is not None:
                    try:
                        return user32.CallWindowProcW(
                            self._drop_prev_wndproc, h, msg, wp, lp
                        )
                    except Exception:
                        logger.exception(
                            "Floating window wndproc forward failed"
                        )
                        return 0
                return 0

            self._drop_wndproc = wndproc_type(_wndproc)
            if not user32.SetWindowLongPtrW(
                hwnd, GWL_WNDPROC,
                ctypes.cast(self._drop_wndproc, ctypes.c_void_p),
            ):
                raise OSError(
                    "SetWindowLongPtrW failed for the drop target"
                )
            try:
                # Read the style back: WS_EX_ACCEPTFILES must be set or the
                # shell refuses the drop before the message ever arrives.
                user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
                user32.GetWindowLongW.restype = ctypes.c_long
                style = user32.GetWindowLongW(hwnd, -20) & 0xFFFFFFFF
                if not style & 0x00000010:  # WS_EX_ACCEPTFILES
                    logger.warning(
                        "The floating window did not accept file drops "
                        "(WS_EX_ACCEPTFILES missing)"
                    )
            except Exception:
                logger.debug("Could not verify the drop target style", exc_info=True)
        except Exception:
            # Drag-and-drop is a nice-to-have: a broken shell API must
            # never take down the island (or the app). Leave DnD off, but
            # restore the original window proc if the subclass was already
            # installed -- otherwise its closure would keep running with
            # the original proc reference cleared below.
            try:
                self._unregister_drop_target()
            except Exception:
                self._drop_hwnd = None
                self._drop_prev_wndproc = None
                self._drop_wndproc = None
            logger.exception("Failed to register floating window drop target")

    def _install_activate_tracking(self) -> None:
        """Observe WM_ACTIVATE even when drag/drop registration failed.

        The drag/drop WndProc already tracks the previously focused window.
        On machines where that registration fails we install a minimal
        subclass that only records WM_ACTIVATE, so Enter forwarding still
        works without depending on shell drag/drop support.
        """
        if os.name != "nt" or self._root is None:
            return
        if getattr(self, "_drop_prev_wndproc", None) is not None:
            return
        if self._activate_prev_wndproc is not None:
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            GWL_WNDPROC = -4
            GA_ROOT = 2
            user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.GetWindowLongPtrW.restype = ctypes.c_void_p
            user32.SetWindowLongPtrW.argtypes = [
                wintypes.HWND, ctypes.c_int, ctypes.c_void_p
            ]
            user32.SetWindowLongPtrW.restype = ctypes.c_void_p
            user32.CallWindowProcW.argtypes = [
                ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                wintypes.WPARAM, wintypes.LPARAM,
            ]
            user32.CallWindowProcW.restype = ctypes.c_ssize_t
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetAncestor.restype = wintypes.HWND

            hwnd = int(self._root.winfo_id())
            root_hwnd = int(user32.GetAncestor(hwnd, GA_ROOT) or 0)
            if root_hwnd:
                hwnd = root_hwnd
            previous = user32.GetWindowLongPtrW(hwnd, GWL_WNDPROC)
            if not previous:
                return

            wndproc_type = ctypes.WINFUNCTYPE(
                ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                wintypes.WPARAM, wintypes.LPARAM,
            )

            def _wndproc(h, msg, wp, lp) -> int:
                if msg == WM_ACTIVATE:
                    try:
                        state = int(wp) & 0xFFFF
                        if state in (WA_ACTIVE, WA_CLICKACTIVE):
                            deactivated = int(lp)
                            logger.debug(
                                "WM_ACTIVATE hwnd=%s state=%s deactivated=%s",
                                int(h),
                                state,
                                deactivated,
                            )
                            if deactivated and deactivated != int(h):
                                self._previous_hwnd = deactivated
                    except Exception:
                        logger.debug(
                            "Could not capture previous foreground window",
                            exc_info=True,
                        )
                return user32.CallWindowProcW(previous, h, msg, wp, lp)

            self._activate_wndproc = wndproc_type(_wndproc)
            self._activate_prev_wndproc = previous
            result = user32.SetWindowLongPtrW(
                hwnd, GWL_WNDPROC,
                ctypes.cast(self._activate_wndproc, ctypes.c_void_p),
            )
            if not result:
                logger.debug(
                    "SetWindowLongPtrW refused WM_ACTIVATE tracking"
                )
                self._activate_wndproc = None
                self._activate_prev_wndproc = None
                return
            self._activate_hwnd = hwnd
        except Exception:
            logger.debug("Could not install WM_ACTIVATE tracking", exc_info=True)

    def _unregister_activate_tracking(self) -> None:
        """Restore the window proc installed by _install_activate_tracking."""
        if os.name != "nt" or self._activate_hwnd is None:
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            GWL_WNDPROC = -4
            user32.SetWindowLongPtrW.argtypes = [
                wintypes.HWND, ctypes.c_int, ctypes.c_void_p
            ]
            user32.SetWindowLongPtrW.restype = ctypes.c_void_p
            if self._activate_prev_wndproc is not None:
                user32.SetWindowLongPtrW(
                    self._activate_hwnd,
                    GWL_WNDPROC,
                    self._activate_prev_wndproc,
                )
        except Exception:
            pass
        finally:
            self._activate_hwnd = None
            self._activate_prev_wndproc = None
            self._activate_wndproc = None

    def _install_foreground_tracking(self) -> None:
        """Record every non-island foreground window.

        WM_ACTIVATE is not reliable for cross-process click activation:
        Windows often sends lParam=0. An out-of-context WinEvent hook
        gives us the window that was actually foreground before the
        island, so Enter forwarding can restore it without hiding.
        """
        if (
            os.name != "nt"
            or self._root is None
            or self._foreground_hook is not None
        ):
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            EVENT_SYSTEM_FOREGROUND = 0x0003
            WINEVENT_OUTOFCONTEXT = 0x0000
            OBJID_WINDOW = 0
            CHILDID_SELF = 0
            proc_type = ctypes.WINFUNCTYPE(
                None,
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.HWND,
                wintypes.LONG,
                wintypes.LONG,
                wintypes.DWORD,
                wintypes.DWORD,
            )

            def _on_foreground(
                _hook, _event, hwnd, id_object, id_child, _thread, _time
            ) -> None:
                try:
                    if (
                        int(id_object) != OBJID_WINDOW
                        or int(id_child) != CHILDID_SELF
                    ):
                        return
                    h = int(hwnd or 0)
                    own = self._hwnd()
                    if h and (own is None or h != own):
                        self._previous_hwnd = h
                except Exception:
                    pass

            self._foreground_hook_proc = proc_type(_on_foreground)
            user32.SetWinEventHook.argtypes = [
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HMODULE,
                proc_type,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
            ]
            user32.SetWinEventHook.restype = wintypes.HANDLE
            hook = user32.SetWinEventHook(
                EVENT_SYSTEM_FOREGROUND,
                EVENT_SYSTEM_FOREGROUND,
                0,
                self._foreground_hook_proc,
                0,
                0,
                WINEVENT_OUTOFCONTEXT,
            )
            if hook:
                self._foreground_hook = hook
            else:
                self._foreground_hook_proc = None
        except Exception:
            logger.debug(
                "Could not install foreground tracking", exc_info=True
            )

    def _unregister_foreground_tracking(self) -> None:
        if self._foreground_hook is None:
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
            user32.UnhookWinEvent.restype = wintypes.BOOL
            user32.UnhookWinEvent(self._foreground_hook)
        except Exception:
            pass
        finally:
            self._foreground_hook = None
            self._foreground_hook_proc = None

    def _unregister_drop_target(self) -> None:
        if self._drop_hwnd is None or os.name != "nt":
            return
        try:
            import ctypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
            GWL_WNDPROC = -4
            shell32.DragAcceptFiles(self._drop_hwnd, False)
            if self._drop_prev_wndproc is not None:
                user32.SetWindowLongPtrW(
                    self._drop_hwnd, GWL_WNDPROC, self._drop_prev_wndproc
                )
        except Exception:
            pass
        finally:
            self._drop_hwnd = None
            self._drop_prev_wndproc = None
            self._drop_wndproc = None

    def _on_drop_files(self, hdrop_ptr: int) -> None:
        """Decode the dropped files and forward the first audio/video."""
        import ctypes

        shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
        count = shell32.DragQueryFileW(hdrop_ptr, 0xFFFFFFFF, None, 0)
        paths: list[str] = []
        for i in range(count):
            # Ask for the real length first.  A fixed 260-byte buffer
            # silently truncates deep paths, and the truncated name has no
            # extension -- the file was then rejected as "unsupported".
            needed = shell32.DragQueryFileW(hdrop_ptr, i, None, 0)
            buf = ctypes.create_unicode_buffer(max(int(needed) + 1, 2))
            shell32.DragQueryFileW(hdrop_ptr, i, buf, len(buf))
            paths.append(buf.value)
        try:
            shell32.DragFinish(hdrop_ptr)
        except Exception:
            pass

        if not paths:
            self.show_notice("Nothing to transcribe", error=True)
            return
        # Transcribe each dropped media file in order; the callback shows
        # the "Transcribing..." state and pastes the result for us.
        accepted = 0
        for path in paths:
            ext = os.path.splitext(path)[1].lower()
            if ext not in SUPPORTED_DROP_EXTENSIONS:
                logger.warning("Ignoring unsupported dropped file: %s", path)
                self.show_notice(
                    f"Unsupported file: {os.path.basename(path) or ext or 'file'}",
                    error=True,
                )
                continue
            accepted += 1
            self._handle_transcribe_file(path)
        if accepted == 0:
            return
        if accepted > 1:
            self.show_notice(f"Transcribing {accepted} files…")

    def _handle_transcribe_file(self, path: str) -> None:
        if self._on_transcribe_file is None:
            logger.warning("File dropped but no transcribe handler is set")
            return
        try:
            self._on_transcribe_file(path)
        except Exception:
            logger.exception("Floating window transcribe-file handler failed")


# Labels for the status line. Kept in sync with the tray STATE_LABELS.
STATE_LABELS = {
    "idle": "Idle",
    "loading": "Loading model...",
    "loading_error": "Loading model (recent error)",
    "ready": "Ready - press to record",
    "listening": "Listening...",
    "processing": "Processing / waiting...",
    "working": "Waiting for host…",
    "streaming": "Streaming...",
    "api_hosting": "Hosting",
    "hosting_active": "Hosting (active)",
    "api_ready": "Connected to host",
    "api_listening": "Recording via host...",
    "host_loading": "Host model loading...",
    "client_connecting": "Connecting to host...",
    "client_disconnected": "Host unreachable",
    "error": "Error",
}


# ---------------------------------------------------------------------------
# Thread-safe controller
# ---------------------------------------------------------------------------


class FloatingController:
    """Cross-thread facade around :class:`FloatingWindow`.

    The Tk window can only be driven from the thread that created it
    (the main thread, in this app). ``FloatingController`` accepts
    updates from any thread and forwards them to the main thread via
    ``root.after`` (the standard tkinter-safe way to schedule UI work).

    Usage:

        window = FloatingWindow(on_toggle=app._on_hotkey,
                                on_hide=lambda: app._hide_floating())
        controller = FloatingController(window)
        # On the main thread, after the Application has booted its
        # dialog queue loop:
        controller.show()
        # Anywhere else (background thread, tray callback):
        controller.set_state("listening")
        controller.set_text("hello world")
        controller.hide()
    """

    def __init__(
        self, window: FloatingWindow,
        progress_provider: Optional[Callable[[], Optional[RequestProgressSnapshot]]] = None,
    ) -> None:
        self._window = window
        self._queue: "queue.Queue[Callable[[], None]]" = queue.Queue()
        self._pump_after_id: Optional[str] = None
        self._closed = False
        self._progress_provider = progress_provider
        self._next_progress_refresh = 0.0

    # ------------------------------------------------------------------
    # Main-thread setup
    # ------------------------------------------------------------------

    def show(self) -> None:
        """Build the window and start the pump. Call on the main thread."""
        if self._closed:
            return
        self._window.build()
        self._refresh_request_progress()
        self._schedule_pump()

    def hide(self) -> None:
        """Hide the window from any thread."""
        self._enqueue(self._window.destroy)

    def _cancel_pump(self) -> None:
        """Stop the 50 ms pump; a pending callback would fire on a dead root."""
        after_id = self._pump_after_id
        self._pump_after_id = None
        root = self._window._root
        if after_id is None or root is None:
            return
        try:
            root.after_cancel(after_id)
        except Exception:
            logger.debug("Could not cancel the floating pump", exc_info=True)

    def hide_now(self) -> None:
        """Make the island invisible from any thread (best effort)."""
        self._enqueue(self._window.hide_now)

    def destroy_on_main(self) -> None:
        """Final teardown after the owning application schedules this on Tk's thread."""
        self._closed = True
        self._window.hide_now()
        self._cancel_pump()
        self._window.destroy()

    def destroy(self) -> None:
        """Tear down the controller. Idempotent."""
        self._closed = True
        self._enqueue(self._window.destroy)

    # ------------------------------------------------------------------
    # Cross-thread state updates
    # ------------------------------------------------------------------

    def set_state(self, state: str) -> None:
        self._enqueue(lambda: self._window.set_state(state))

    def set_remote(self, on: bool) -> None:
        self._enqueue(lambda: self._window.set_remote(bool(on)))

    def pump_once(self) -> None:
        """Process pending Tk events. Call from the owning (main) thread.

        The island has no ``mainloop()`` of its own -- without this,
        ``after()`` callbacks (the 50ms update pump, meter redraws,
        clicks) never dispatch and the window appears frozen. Cheap
        and idempotent; safe to call every main-loop iteration.
        """
        if self._closed:
            return
        root = self._window._root
        if root is None:
            return
        try:
            root.update()
        except Exception:
            logger.debug("Floating window pump failed", exc_info=True)

    def set_text(self, text: str, guard: Optional[Callable[[], bool]] = None) -> None:
        # Snapshot the string so it can't mutate underneath the UI thread.
        self._enqueue(lambda t=text: self._window.set_text(t) if guard is None or guard() else None)

    def set_streaming(self, on: bool) -> None:
        self._enqueue(lambda: self._window.set_streaming(on))

    def show_history(self, text: str) -> None:
        self._enqueue(lambda: self._window.show_history(text))

    def restore(self) -> None:
        """Bring a minimized island back from the taskbar."""
        self._enqueue(lambda: self._window.restore())

    def is_minimized(self) -> bool:
        """True when the island is minimized to the taskbar."""
        return bool(self._window.is_minimized)

    def show_notice(self, text: str, *, error: bool = False) -> None:
        """Show a short message in the island's status line."""
        self._enqueue(lambda: self._window.show_notice(text, error=error))

    def set_level(self, level: float) -> None:
        try:
            level = max(0.0, min(1.0, float(level)))
        except (TypeError, ValueError):
            return
        self._enqueue(lambda v=level: self._window.set_level(v))    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _enqueue(self, fn: Callable[[], None]) -> None:
        try:
            self._queue.put_nowait(fn)
        except Exception:
            logger.exception("FloatingController queue full / closed")

    def _refresh_request_progress(self) -> None:
        """Refresh at 5 Hz on Tk's own pump, with no extra timer thread."""
        if self._progress_provider is None:
            return
        now = time.monotonic()
        if now < self._next_progress_refresh:
            return
        self._next_progress_refresh = now + 0.2
        try:
            self._window.set_request_progress(self._progress_provider())
        except Exception:
            logger.debug("Request status refresh failed", exc_info=True)

    def _schedule_pump(self) -> None:
        root = self._window._root
        if root is None:
            return
        try:
            self._pump_after_id = root.after(50, self._pump)
        except Exception:
            return

    def _pump(self) -> None:
        if self._closed:
            return
        # Drain the queue on the main thread.
        while True:
            try:
                fn = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                logger.exception("FloatingController queued fn failed")

        self._refresh_request_progress()
        # Re-arm. If the window has been destroyed, stop pumping.
        if self._window._root is None:
            return
        self._schedule_pump()


__all__ = [
    "FloatingController",
    "FloatingWindow",
    "STATE_LABELS",
]
