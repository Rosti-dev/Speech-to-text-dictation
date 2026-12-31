"""Settings dialog (tkinter).

A small, scrollable settings window that exposes the most-toggled
user preferences as controls inside the running app. Settings can also
still be edited by hand in ``config.yaml`` and ``user_prefs.json`` --
the dialog is a convenience, not the only source of truth.

Layout
------
- Title bar with the app name + Close button.
- A vertical stack of sections (one per namespace: General, Audio,
  Transcription, Advanced). Each section is a labelled frame with a
  short description and the controls for that namespace.
- Changes save immediately; Close / Reset-all footer.

Thread safety
-------------
The dialog is built on the main thread (see
``Application._run_dialog_on_main``). Save handlers call
``update_pref`` which is thread-safe. The dialog itself does not
spawn background threads; if a save triggers a reload (e.g. toggling
the API host) the caller wires that up via the ``on_change`` callback
the dialog exposes.
"""

from __future__ import annotations

import logging
import tkinter as tk
from dataclasses import dataclass
from tkinter import ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.host_pin import require_https_url
from src.user_prefs import (
    UserPrefs,
    load_user_prefs,
    reset_user_prefs,
    update_pref,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Section descriptor
# ---------------------------------------------------------------------------


@dataclass
class SettingsSection:
    """One labelled group of controls inside the settings dialog."""

    title: str
    description: str
    # A list of (label, current_value_getter, on_change_callback) tuples.
    # on_change_callback receives the new value as its only argument;
    # the callback is responsible for persisting via update_pref.
    controls: List[Dict[str, Any]]


# ---------------------------------------------------------------------------
# Dialog window
# ---------------------------------------------------------------------------


class SettingsDialog:
    """The settings dialog window. Call ``.show()`` to display it.

    The desktop uses a modeless window pumped on the main thread, so keeping
    settings open does not stop recording supervision or other tray actions.
    Standalone callers can still use the blocking default.
    """

    def __init__(
        self,
        sections: List[SettingsSection],
        on_apply: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.sections = sections
        self.on_apply = on_apply
        self._root: Optional[tk.Tk] = None
        # (kind, get_value, var, to_display) tuples, so refresh_values()
        # can re-read state that changed outside the dialog. ``kind`` is
        # "checkbox" or "select"; ``to_display`` maps a raw select value
        # to its option label (None for checkboxes).
        self._bound_controls: List[Tuple[str, Callable[[], Any], Any, Optional[Callable[[Any], Any]]]] = []
        # Labels whose wraplength follows the scroll canvas width.
        self._wrap_labels: List[Any] = []

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def refresh_values(self) -> None:
        """Re-read every control's current value.

        The floating window can be closed from its own X button while
        this dialog is open; without a refresh the checkbox kept showing
        it as enabled and the user had to click it twice. Checkboxes are
        bool-coerced; select controls keep their raw value and map it to
        the matching display label.
        """
        for kind, get_value, var, to_display in list(self._bound_controls):
            if get_value is None:
                continue
            try:
                raw = get_value()
                if kind == "checkbox":
                    var.set(bool(raw))
                else:
                    var.set(to_display(raw) if to_display is not None else raw)
            except Exception:
                logger.debug("Could not refresh a settings control", exc_info=True)

    def show(self, *, block: bool = True) -> None:
        """Display until explicitly closed, without an automatic close timer."""
        if self.is_open:
            self.focus()
            return
        root = tk.Tk()
        self._root = root
        root.title("VoxNote - Settings")
        self._apply_window_geometry(root)
        root.attributes("-topmost", True)
        root.protocol("WM_DELETE_WINDOW", self.close)
        try:
            root.lift()
            root.focus_force()
        except Exception:
            pass

        try:
            self._build(root)
        except Exception:
            logger.exception("Failed to build settings dialog")
            self.close()
            return

        if not block:
            return
        try:
            root.mainloop()
        except Exception:
            logger.exception("Settings dialog mainloop failed")
        finally:
            self.close()

    @staticmethod
    def _apply_window_geometry(root: tk.Tk) -> None:
        """Size the dialog to fit the screen, falling back to a fixed size."""
        try:
            screen_width = int(root.winfo_screenwidth())
            screen_height = int(root.winfo_screenheight())
            width = max(560, min(760, screen_width - 80))
            height = max(520, min(760, screen_height - 80))
            root.geometry(f"{width}x{height}")
            root.minsize(560, 520)
        except Exception:
            try:
                root.geometry("560x520")
            except Exception:
                pass

    @property
    def is_open(self) -> bool:
        if self._root is None:
            return False
        try:
            return bool(self._root.winfo_exists())
        except tk.TclError:
            return False

    def focus(self) -> None:
        if self.is_open:
            try:
                self._root.lift()
                self._root.focus_force()
            except tk.TclError:
                pass

    def pump_once(self) -> None:
        """Called by the desktop main thread, never from model/tray workers."""
        root = self._root
        if root is None:
            return
        try:
            root.update_idletasks()
            root.update()
        except tk.TclError:
            self.close()

    def close(self) -> None:
        root = self._root
        self._root = None
        if root is not None:
            try:
                root.destroy()
            except tk.TclError:
                pass

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _configure_styles(self, root: tk.Tk) -> str:
        """Apply ttk styles and return the window background colour."""
        background = "#f3f4f6"
        try:
            style = ttk.Style(root)
            try:
                themes = set(style.theme_names())
                current = style.theme_use()
                if current not in ("vista", "clam"):
                    for preferred in ("vista", "clam"):
                        if preferred in themes:
                            style.theme_use(preferred)
                            break
            except Exception:
                pass
            try:
                found = style.lookup("TFrame", "background")
                if found:
                    background = str(found)
            except Exception:
                pass
            style.configure("TFrame", background=background)
            style.configure(
                "Card.TLabelframe",
                background="#ffffff",
                relief="solid",
                borderwidth=1,
            )
            style.configure(
                "Card.TLabelframe.Label",
                background=background,
                foreground="#111827",
                font=("", 10, "bold"),
            )
            style.configure(
                "Title.TLabel",
                background=background,
                foreground="#111827",
                font=("", 16, "bold"),
            )
            style.configure(
                "Subtitle.TLabel",
                background=background,
                foreground="#6b7280",
            )
            style.configure(
                "Muted.TLabel",
                background="#ffffff",
                foreground="#6b7280",
            )
            style.configure("Footer.TFrame", background=background)
        except Exception:
            logger.debug("Could not configure settings dialog styles", exc_info=True)
        return background

    def _build(self, root: tk.Tk) -> None:
        # A re-shown instance must not keep variables from the previous
        # (destroyed) widgets.
        self._bound_controls.clear()
        self._wrap_labels = []
        background = self._configure_styles(root)
        try:
            root.configure(background=background)
        except Exception:
            pass

        outer = ttk.Frame(root, padding=(16, 12, 16, 12))
        outer.pack(fill="both", expand=True)

        # Header row (outside the scrollable content).
        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 10))
        ttk.Label(header, text="Settings", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            header,
            text="Changes save automatically. Close this window when you are done.",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(2, 0))

        # Sticky footer outside the scrollable content.
        footer = ttk.Frame(outer, style="Footer.TFrame")
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        ttk.Separator(footer, orient="horizontal").pack(fill="x", pady=(0, 8))
        ttk.Button(footer, text="Close", command=self.close).pack(side="right")
        # Destructive action sits alone on the opposite side of the footer,
        # away from Close, and still requires confirmation.
        ttk.Button(
            footer,
            text="Reset all preferences...",
            command=self._confirm_reset,
        ).pack(side="left")

        # Scrollable body: only the sections scroll.
        body = ttk.Frame(outer)
        body.pack(fill="both", expand=True)
        canvas = tk.Canvas(body, highlightthickness=0, bd=0)
        try:
            canvas.configure(background=background)
        except Exception:
            pass
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)

        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        scroll_frame = ttk.Frame(canvas)
        scroll_frame_id = canvas.create_window((0, 0), window=scroll_frame, anchor="nw")

        state = {"width": 0, "scrollregion": None}

        def _on_frame_configure(_event: object) -> None:
            try:
                region = canvas.bbox("all")
                if region is not None and region != state["scrollregion"]:
                    state["scrollregion"] = region
                    canvas.configure(scrollregion=region)
            except Exception:
                pass

        def _apply_wraplength(width: int) -> None:
            wrap = max(240, width - 72)
            for label in list(self._wrap_labels):
                try:
                    label.configure(wraplength=wrap)
                except Exception:
                    pass

        def _on_canvas_configure(event: tk.Event) -> None:
            try:
                width = int(event.width)
            except Exception:
                return
            if width <= 0 or width == state["width"]:
                return
            state["width"] = width
            try:
                canvas.itemconfigure(scroll_frame_id, width=width)
            except Exception:
                pass
            _apply_wraplength(width)

        def _on_mousewheel(event: tk.Event) -> Optional[str]:
            try:
                widget = getattr(event, "widget", None)
                widget_class = ""
                if widget is not None:
                    try:
                        widget_class = str(widget.winfo_class())
                    except Exception:
                        widget_class = ""
                # Leave dropdown/list widgets to their own wheel handling.
                if widget_class in (
                    "TCombobox",
                    "Listbox",
                    "Entry",
                    "TEntry",
                    "Text",
                    "Treeview",
                ):
                    return None
                num = getattr(event, "num", None)
                if num == 4:
                    delta = -1
                elif num == 5:
                    delta = 1
                else:
                    raw_delta = getattr(event, "delta", 0) or 0
                    if not raw_delta:
                        return None
                    delta = -int(raw_delta / 120)
                    if delta == 0:
                        delta = -1 if raw_delta > 0 else 1
                canvas.yview_scroll(delta, "units")
            except Exception:
                pass
            return "break"

        scroll_frame.bind("<Configure>", _on_frame_configure)
        canvas.bind("<Configure>", _on_canvas_configure)
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            try:
                root.bind(sequence, _on_mousewheel, add="+")
            except Exception:
                pass

        # Render each section.
        for section in self.sections:
            self._render_section(scroll_frame, section)

        # Always-on-top keyboard shortcut: Escape closes.
        root.bind("<Escape>", lambda _e: self.close())

    def _render_section(
        self,
        parent: ttk.Frame,
        section: SettingsSection,
    ) -> None:
        frame = ttk.LabelFrame(
            parent,
            text=section.title,
            padding=(12, 10, 12, 12),
            style="Card.TLabelframe",
        )
        frame.pack(fill="x", pady=(0, 12))
        if section.description:
            description = ttk.Label(
                frame,
                text=section.description,
                style="Muted.TLabel",
                wraplength=520,
                justify="left",
            )
            description.pack(anchor="w", fill="x", pady=(0, 8))
            self._wrap_labels.append(description)

        for control in section.controls:
            self._render_control(frame, control)
            hint = control.get("hint") or control.get("description")
            if hint:
                hint_label = ttk.Label(
                    frame,
                    text=str(hint),
                    style="Muted.TLabel",
                    wraplength=520,
                    justify="left",
                )
                hint_label.pack(anchor="w", fill="x", padx=(20, 0), pady=(0, 4))
                self._wrap_labels.append(hint_label)

    def _render_control(
        self,
        parent: ttk.Frame,
        control: Dict[str, Any],
    ) -> None:
        kind = control.get("kind", "checkbox")
        label = control.get("label", "")
        get_value = control.get("get_value")
        on_change = control.get("on_change")

        if kind == "endpoint":
            self._render_endpoint_control(parent, control)
            return

        row = ttk.Frame(parent)
        row.pack(fill="x", pady=2)

        if kind == "checkbox":
            # The floating island can own a different Tk interpreter. Explicit
            # master prevents a checkbox reading a variable from the wrong root.
            var = tk.BooleanVar(master=parent, value=bool(get_value() if get_value else False))
            check = ttk.Checkbutton(
                row,
                text=label,
                variable=var,
                command=lambda v=var, cb=on_change: self._on_checkbox(v, cb),
            )
            check.pack(side="left")
            # Remember the binding so external changes (the floating
            # window's own X button, the tray) can be reflected while the
            # dialog is open.  Without this the checkbox kept claiming the
            # island was still enabled and the user had to click it twice.
            self._bound_controls.append(("checkbox", get_value, var, None))
        elif kind == "select":
            self._render_select_control(parent, row, control)
        elif kind == "button":
            ttk.Button(
                row,
                text=label,
                command=lambda cb=on_change: self._safe_callback(cb),
            ).pack(side="left")
        elif kind == "label":
            value = get_value() if get_value else ""
            ttk.Label(row, text=f"{label} {value}").pack(side="left")
        else:  # pragma: no cover - defensive
            logger.warning("Unknown settings control kind: %s", kind)

    def _render_select_control(
        self,
        parent: ttk.Frame,
        row: ttk.Frame,
        control: Dict[str, Any],
    ) -> None:
        """Readonly combobox backed by a list of (display_label, value)."""
        label = control.get("label", "")
        options = _normalize_select_options(control.get("options"))
        get_value = control.get("get_value")
        on_change = control.get("on_change")
        disabled = bool(control.get("disabled")) or not options

        if label:
            ttk.Label(row, text=label).pack(side="left", padx=(0, 6))

        labels = [display for display, _value in options]
        try:
            current = get_value() if get_value else None
        except Exception:
            logger.debug("Could not read settings select value", exc_info=True)
            current = None
        current_label = _select_label_for_value(options, current)

        var = tk.StringVar(master=parent, value=current_label)
        combo = ttk.Combobox(
            row,
            textvariable=var,
            values=labels,
            state="disabled" if disabled else "readonly",
            width=32,
        )
        combo.pack(side="left", fill="x", expand=True)

        def _on_select(_event: object = None) -> None:
            selected = var.get()
            for display, value in options:
                if display == selected:
                    self._safe_callback(on_change, value)
                    return None
            # Fallback: map the combobox index when the variable does not
            # hold the display string (e.g. after external updates).
            try:
                index = int(combo.current())
            except Exception:
                return None
            if 0 <= index < len(options):
                self._safe_callback(on_change, options[index][1])
            return None

        if not disabled:
            combo.bind("<<ComboboxSelected>>", _on_select)
            self._bound_controls.append(
                (
                    "select",
                    get_value,
                    var,
                    lambda value, opts=options: _select_label_for_value(opts, value),
                )
            )

    def _render_endpoint_control(
        self, parent: ttk.Frame, control: Dict[str, Any]
    ) -> None:
        """Primary host URL/port plus an editable alternate-route list."""
        get_value = control.get("get_value")
        on_change = control.get("on_change")
        try:
            current = get_value() if get_value else ("", 9000, [])
        except Exception:
            logger.exception("Could not read API endpoint settings")
            current = ("", 9000, [])
        if isinstance(current, tuple) and len(current) == 3:
            url0, port0, fallbacks0 = current
        else:
            url0, port0, fallbacks0 = "", 9000, []

        box = ttk.Frame(parent)
        box.pack(fill="x", pady=(2, 6))
        grid = ttk.Frame(box)
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)

        ttk.Label(grid, text="Host URL (https://):").grid(
            row=0, column=0, sticky="w", pady=2
        )
        url_var = tk.StringVar(master=parent, value=str(url0 or ""))
        ttk.Entry(grid, textvariable=url_var).grid(
            row=0, column=1, sticky="ew", padx=(8, 0), pady=2
        )

        ttk.Label(grid, text="Port:").grid(
            row=1, column=0, sticky="w", pady=2
        )
        port_var = tk.StringVar(master=parent, value=str(port0))
        ttk.Entry(grid, textvariable=port_var, width=10).grid(
            row=1, column=1, sticky="w", padx=(8, 0), pady=2
        )

        ttk.Label(grid, text="Alternate addresses:").grid(
            row=2, column=0, sticky="nw", pady=2
        )
        list_row = ttk.Frame(grid)
        list_row.grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=2)
        listbox = tk.Listbox(
            list_row, height=3, exportselection=False
        )
        listbox.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(
            list_row, orient="vertical", command=listbox.yview
        )
        scrollbar.pack(side="right", fill="y")
        listbox.configure(yscrollcommand=scrollbar.set)
        for item in list(fallbacks0 or []):
            listbox.insert("end", str(item))

        add_row = ttk.Frame(box)
        add_row.pack(fill="x", pady=(4, 0))
        add_var = tk.StringVar(master=parent)
        add_entry = ttk.Entry(add_row, textvariable=add_var)
        add_entry.pack(side="left", fill="x", expand=True)

        def _add(_event=None):
            raw = add_var.get().strip()
            if not raw:
                return "break"
            existing = set(listbox.get(0, "end"))
            for token in raw.replace(",", " ").replace(";", " ").split():
                if token and token not in existing:
                    listbox.insert("end", token)
                    existing.add(token)
            add_var.set("")
            return "break"

        def _remove():
            for index in reversed(list(listbox.curselection())):
                listbox.delete(index)

        add_entry.bind("<Return>", _add)
        ttk.Button(add_row, text="Add", command=_add, width=6).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(add_row, text="Remove", command=_remove, width=8).pack(
            side="left", padx=(6, 0)
        )

        ttk.Label(
            box,
            text=(
                "HTTPS only (an explicit http:// address is rejected; "
                "re-pair after changing the URL scheme). Alternate routes "
                "are tried in order after the primary; use this for "
                "Tailscale, WireGuard or a second LAN address. The add box "
                "accepts comma-separated values."
            ),
            foreground="#555555",
            wraplength=500,
            justify="left",
        ).pack(anchor="w", pady=(4, 0))

        save_row = ttk.Frame(box)
        save_row.pack(fill="x", pady=(8, 0))
        status_var = tk.StringVar(master=parent, value="")
        status_label = ttk.Label(
            save_row,
            textvariable=status_var,
            foreground="#555555",
            wraplength=360,
        )

        def _set_status(text: str, *, error: bool = False) -> None:
            status_var.set(text)
            status_label.configure(
                foreground="#B00020" if error else "#2E7D32"
            )

        def _save() -> None:
            url_text = url_var.get().strip()
            port_text = port_var.get().strip()
            if not url_text:
                _set_status("Host URL/IP is required.", error=True)
                return
            try:
                url_text, port_value = _validate_endpoint_input(
                    url_text, port_text
                )
            except ValueError as exc:
                _set_status(str(exc), error=True)
                return
            fallbacks = list(listbox.get(0, "end"))
            try:
                result = (
                    on_change(url_text, port_value, fallbacks)
                    if on_change
                    else None
                )
            except Exception as exc:
                _set_status(
                    str(exc) or "Could not save the endpoint settings.",
                    error=True,
                )
                return
            if isinstance(result, tuple) and len(result) == 3:
                new_url, new_port, new_fallbacks = result
                url_var.set(str(new_url))
                port_var.set(str(new_port))
                listbox.delete(0, "end")
                for item in new_fallbacks or []:
                    listbox.insert("end", str(item))
            _set_status("Saved. Reconnecting if API Endpoint is active.")

        ttk.Button(
            save_row, text="Save & reconnect", command=_save
        ).pack(side="left")
        status_label.pack(side="left", padx=(10, 0))

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    def _on_checkbox(self, var: tk.BooleanVar, callback: Optional[Callable[[bool], None]]) -> None:
        self._safe_callback(callback, var.get())

    def _safe_callback(
        self,
        callback: Optional[Callable[..., None]],
        *args: Any,
    ) -> None:
        if callback is None:
            return
        try:
            callback(*args)
        except Exception:
            logger.exception("Settings dialog callback failed")
        if self.on_apply is not None:
            try:
                self.on_apply({})
            except Exception:
                logger.exception("Settings on_apply hook failed")

    def _confirm_reset(self) -> None:
        """Show a small confirmation dialog before wiping prefs."""
        if not self._root:
            return
        dlg = tk.Toplevel(self._root)
        dlg.title("Reset all preferences?")
        dlg.attributes("-topmost", True)
        dlg.geometry("380x180")

        ttk.Label(
            dlg,
            text="Reset all preferences?",
            font=("", 11, "bold"),
        ).pack(anchor="w", padx=16, pady=(16, 4))

        ttk.Label(
            dlg,
            text=(
                "This deletes your local user_prefs.json:\n"
                "  - Auto-update opt-in\n"
                "  - Preferred microphone and audio input\n"
                "  - Dictation language\n"
                "  - Recording archive preferences\n"
                "  - Filler-word filter\n"
                "  - Level meter\n\n"
                "On next launch you'll be re-prompted for auto-update."
            ),
            justify="left",
        ).pack(anchor="w", padx=16)

        buttons = ttk.Frame(dlg)
        buttons.pack(side="bottom", fill="x", padx=16, pady=12)

        def _do_reset() -> None:
            try:
                reset_user_prefs()
                logger.info("User preferences reset from settings dialog")
            except Exception:
                logger.exception("Failed to reset user prefs from dialog")
            try:
                dlg.destroy()
            except Exception:
                pass

        ttk.Button(buttons, text="Cancel", command=dlg.destroy).pack(side="right")
        ttk.Button(buttons, text="Reset", command=_do_reset).pack(side="right", padx=(0, 8))

        dlg.bind("<Escape>", lambda _e: dlg.destroy())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _normalize_select_options(
    options: Any,
) -> List[Tuple[str, Any]]:
    """Normalize select options to ``(display_label, value)`` pairs.

    Accepts an iterable of ``(display_label, value)`` pairs, a list of
    ``{"label": ..., "value": ...}`` dicts, or a mapping of
    ``{display_label: value}``.
    """
    if options is None:
        return []
    result: List[Tuple[str, Any]] = []
    if isinstance(options, dict):
        for display, value in options.items():
            result.append((str(display), value))
        return result
    for item in options:
        if isinstance(item, dict):
            if "value" not in item:
                continue
            display = item.get("label", item.get("display", item.get("text", "")))
            result.append((str(display), item["value"]))
            continue
        try:
            display, value = item
        except (TypeError, ValueError):
            continue
        result.append((str(display), value))
    return result


def _select_label_for_value(
    options: List[Tuple[str, Any]], value: Any
) -> str:
    for display, option_value in options:
        if option_value == value:
            return display
    return ""


def _validate_endpoint_input(url_text: str, port_text: str) -> Tuple[str, int]:
    """Validate the Remote Host endpoint fields (HTTPS only).

    Missing scheme defaults to ``https://``; an explicit non-HTTPS scheme is
    rejected with a clear use-https / re-pair error. Returns the normalized
    URL and integer port.
    """
    normalized = require_https_url(str(url_text or "").strip())
    try:
        port_value = int(str(port_text or "").strip())
    except (TypeError, ValueError):
        raise ValueError("Port must be a number.") from None
    if not (1 <= port_value <= 65535):
        raise ValueError("Port must be between 1 and 65535.")
    return normalized, port_value


def _safe_load_prefs() -> Optional[UserPrefs]:
    """Load prefs, returning None on any failure so the dialog still opens."""
    try:
        return load_user_prefs()
    except Exception:
        logger.exception("Settings dialog: load_user_prefs failed")
        return None


def build_default_sections() -> List[SettingsSection]:
    """Construct the default section list. Lives in its own function so
    the dialog itself is reusable without the app wiring.
    """
    prefs = _safe_load_prefs()

    def _get_pref(attr: str, default: bool = False) -> bool:
        if prefs is None:
            return default
        try:
            return bool(getattr(prefs, attr, default))
        except Exception:
            return default

    def _toggle_pref(attr: str) -> Callable[[bool], None]:
        def _cb(new_value: bool) -> None:
            try:
                update_pref(**{attr: bool(new_value)})
            except Exception:
                logger.exception("Failed to persist %s", attr)
        return _cb

    return [
        SettingsSection(
            title="General",
            description="Behaviour that applies to all transcription modes.",
            controls=[
                {
                    "kind": "checkbox",
                    "label": "Show level meter (CLI output)",
                    "get_value": lambda: _get_pref("show_level_meter", True),
                    "on_change": _toggle_pref("show_level_meter"),
                },
                {
                    "kind": "checkbox",
                    "label": (
                        "Show floating control window "
                        "(Win11-style floating island)"
                    ),
                    "get_value": lambda: _get_pref(
                        "show_floating_window", False
                    ),
                    "on_change": _toggle_pref("show_floating_window"),
                },
                {
                    "kind": "checkbox",
                    "label": (
                        "Load the model on startup "
                        "(off = load only on first use)"
                    ),
                    "get_value": lambda: _get_pref(
                        "load_model_on_startup", True
                    ),
                    "on_change": _toggle_pref("load_model_on_startup"),
                },
            ],
        ),
        SettingsSection(
            title="Transcription",
            description="Post-processing applied to the model's output before paste.",
            controls=[
                {
                    "kind": "checkbox",
                    "label": (
                        "Strip thinking sounds "
                        "(uh/umm/erm/äh/hmm; German 'er'/'um' kept)"
                    ),
                    "get_value": lambda: _get_pref("filter_filler_uh", False),
                    "on_change": _toggle_pref("filter_filler_uh"),
                },
            ],
        ),
        SettingsSection(
            title="Updates",
            description=(
                "Auto-update from GitHub. Use Check for updates now to run "
                "a check immediately; Last checked shows the most recent "
                "check."
            ),
            controls=[
                {
                    "kind": "checkbox",
                    "label": "Automatically check for updates on launch",
                    "get_value": lambda: _get_pref("autoupdate_enabled", False),
                    "on_change": _toggle_pref("autoupdate_enabled"),
                },
            ],
        ),
    ]


DICTATION_LANGUAGE_OPTIONS: List[Tuple[str, str]] = [
    ("Auto (model detects)", "auto"),
    ("English", "en"),
    ("German", "de"),
    ("Russian", "ru"),
    ("Ukrainian", "uk"),
]

INPUT_SOURCE_OPTIONS: List[Tuple[str, str]] = [
    ("Microphone only", "mic"),
    ("System audio only", "system"),
    ("Microphone + system audio", "mic+system"),
]

ARCHIVE_RETENTION_OPTIONS: List[Tuple[str, int]] = [
    ("1 month", 30),
    ("3 months", 90),
    ("6 months", 180),
    ("12 months", 365),
]

ARCHIVE_MAX_SIZE_OPTIONS: List[Tuple[str, int]] = [
    ("1 GB", 1024),
    ("2 GB", 2048),
    ("5 GB", 5120),
    ("10 GB", 10240),
    ("20 GB", 20480),
]


def build_dictation_language_section(
    get_value: Callable[[], str],
    on_change: Callable[[str], None],
    note: Optional[str] = None,
) -> SettingsSection:
    """App-wired dictation language selector (live getter/callback)."""
    description = (
        "Language used for dictation. Parakeet auto-detects these "
        "languages, Canary supports all four, Cohere supports "
        "English/German, and the API Endpoint host owns language."
    )
    if note:
        description = f"{description}\n{note}"
    return SettingsSection(
        title="Dictation Language",
        description=description,
        controls=[
            {
                "kind": "select",
                "label": "Language",
                "options": list(DICTATION_LANGUAGE_OPTIONS),
                "get_value": get_value,
                "on_change": on_change,
            }
        ],
    )


def _device_select_options(
    options: Any,
    *,
    empty_label: str = "(none detected)",
) -> Tuple[List[Tuple[str, Any]], bool]:
    """Convert ``[(device_id, label), ...]`` to select ``(label, value)``.

    Returns ``(select_options, disabled)``. Device ids are ints (or None
    for the explicit "(default)" entry). When the list is empty a single
    non-selectable placeholder is returned.
    """
    converted: List[Tuple[str, Any]] = []
    for item in options or []:
        if isinstance(item, dict):
            value = item.get("value", item.get("id", item.get("device_id")))
            display = item.get("label", item.get("name", ""))
        else:
            try:
                value, display = item
            except (TypeError, ValueError):
                continue
        if value is not None:
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
        converted.append((str(display), value))
    if not converted:
        return [(empty_label, None)], True
    if not any(value is None for _display, value in converted):
        converted.insert(0, ("(default)", None))
    return converted, False


def build_audio_input_section(
    get_source: Callable[[], str],
    on_source_change: Callable[[str], None],
    get_mic: Callable[[], Any],
    on_mic_change: Callable[[Any], None],
    mic_options: Any,
    get_system: Callable[[], Any],
    on_system_change: Callable[[Any], None],
    system_options: Any,
    note: Optional[str] = None,
) -> SettingsSection:
    """App-wired audio input section built from live getters/callbacks.

    ``mic_options`` and ``system_options`` are iterables of
    ``(device_id, label)`` pairs (int device id, display string; value
    first, matching the tray's microphone tuples). A ``(None, ...)``
    entry, or an auto-prepended ``("(default)", None)`` option, selects
    the system default device. Empty option lists render a disabled
    "(none detected)" placeholder.
    """
    mic_select_options, mic_disabled = _device_select_options(mic_options)
    system_select_options, system_disabled = _device_select_options(
        system_options
    )
    description = (
        "Choose where dictation audio comes from. 'Microphone + system "
        "audio' mixes both inputs.\n"
        "System audio input on Windows requires an enabled Stereo Mix or "
        "virtual loopback input (e.g. Realtek Stereomix or VB-Cable)."
    )
    if note:
        description = f"{description}\n{note}"
    controls: List[Dict[str, Any]] = [
        {
            "kind": "select",
            "label": "Input source",
            "options": list(INPUT_SOURCE_OPTIONS),
            "get_value": get_source,
            "on_change": on_source_change,
        },
        {
            "kind": "select",
            "label": "Microphone",
            "options": mic_select_options,
            "get_value": get_mic,
            "on_change": on_mic_change,
            "disabled": mic_disabled,
        },
        {
            "kind": "select",
            "label": "System audio input",
            "options": system_select_options,
            "get_value": get_system,
            "on_change": on_system_change,
            "disabled": system_disabled,
        },
    ]
    return SettingsSection(
        title="Audio Input",
        description=description,
        controls=controls,
    )


def build_api_endpoint_section(
    get_value: Callable[[], Tuple[str, int, List[str]]],
    on_change: Callable[[str, int, List[str]], Any],
) -> SettingsSection:
    """Build the Remote Host section used by the desktop client.

    ``get_value`` returns ``(url, port, fallback_urls)``; ``on_change``
    receives the edited tuple and should persist/apply it.
    """
    return SettingsSection(
        title="Remote Host (API Endpoint)",
        description=(
            "Host used when the active model is API Endpoint. The public "
            "API is HTTPS-only and the host certificate is pinned; an "
            "explicit http:// URL is rejected (re-pair over https://). "
            "Alternate routes are tried in order after the primary. Pairing "
            "and the bearer token stay in the tray's Connect to Host dialog."
        ),
        controls=[
            {
                "kind": "endpoint",
                "label": "Host connection",
                "get_value": get_value,
                "on_change": on_change,
            }
        ],
    )


def build_host_output_section(
    get_value: Callable[[], bool],
    on_change: Callable[[bool], None],
    on_manage_devices: Optional[Callable[[], None]] = None,
) -> SettingsSection:
    """Host-owned permission for remote typing (paste on this desktop)."""
    controls = [
        {
            "kind": "checkbox",
            "label": (
                "Allow API-key/headless clients to paste on this host "
                "(dangerous)"
            ),
            "get_value": get_value,
            "on_change": on_change,
        }
    ]
    if on_manage_devices is not None:
        controls.append(
            {
                "kind": "button",
                "label": "Manage paired devices...",
                "on_change": on_manage_devices,
            }
        )
    return SettingsSection(
        title="Host API (This Machine)",
        description=(
            "Permissions for devices paired to THIS machine's API host. "
            "These do not affect this client's connection to another host.\n"
            "Paired devices are approved individually under Manage paired "
            "devices; new devices start denied. Remote typing can land in "
            "whatever window is focused here -- including password fields, "
            "terminals and admin prompts."
        ),
        controls=controls,
    )


def build_recording_archive_section(
    get_enabled: Callable[[], bool],
    on_enabled_change: Callable[[bool], None],
    get_retention_days: Callable[[], int],
    on_retention_change: Callable[[int], None],
    get_max_total_mb: Callable[[], int],
    on_max_total_mb_change: Callable[[int], None],
    get_path: Callable[[], str],
    on_open_folder: Callable[[], None],
    on_cleanup_now: Callable[[], None],
    get_usage: Optional[Callable[[], str]] = None,
    note: Optional[str] = None,
) -> SettingsSection:
    """App-wired local recording archive section."""

    description = (
        "Optional local-only archive of original recordings. Off by "
        "default. When enabled, recordings older than the selected age are "
        "deleted automatically, and the oldest recordings are trimmed when "
        "total size exceeds the selected maximum. Files stay on this machine."
    )
    if note:
        description = f"{description}\n{note}"

    controls: List[Dict[str, Any]] = [
        {
            "kind": "checkbox",
            "label": "Keep original recordings (log audio)",
            "get_value": get_enabled,
            "on_change": on_enabled_change,
        },
        {
            "kind": "select",
            "label": "Delete recordings older than",
            "options": list(ARCHIVE_RETENTION_OPTIONS),
            "get_value": get_retention_days,
            "on_change": on_retention_change,
        },
        {
            "kind": "select",
            "label": "Maximum archive size",
            "options": list(ARCHIVE_MAX_SIZE_OPTIONS),
            "get_value": get_max_total_mb,
            "on_change": on_max_total_mb_change,
        },
        {
            "kind": "label",
            "label": "Archive folder:",
            "get_value": get_path,
        },
    ]
    if get_usage is not None:
        controls.append(
            {
                "kind": "label",
                "label": "Storage used:",
                "get_value": get_usage,
            }
        )
    controls.extend(
        [
            {
                "kind": "button",
                "label": "Open recordings folder",
                "on_change": on_open_folder,
            },
            {
                "kind": "button",
                "label": "Clean up now",
                "on_change": on_cleanup_now,
            },
        ]
    )
    return SettingsSection(
        title="Recording Archive",
        description=description,
        controls=controls,
    )


__all__ = [
    "ARCHIVE_MAX_SIZE_OPTIONS",
    "ARCHIVE_RETENTION_OPTIONS",
    "DICTATION_LANGUAGE_OPTIONS",
    "INPUT_SOURCE_OPTIONS",
    "SettingsDialog",
    "SettingsSection",
    "build_api_endpoint_section",
    "build_audio_input_section",
    "build_default_sections",
    "build_dictation_language_section",
    "build_host_output_section",
    "build_recording_archive_section",
    "_validate_endpoint_input",
]
