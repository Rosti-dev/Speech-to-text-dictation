"""Tests for the modernized settings dialog layout and archive section."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from src.settings_dialog import (
    ARCHIVE_MAX_SIZE_OPTIONS,
    ARCHIVE_RETENTION_OPTIONS,
    SettingsDialog,
    SettingsSection,
    build_recording_archive_section,
)


# ---------------------------------------------------------------------------
# Recording archive section builder
# ---------------------------------------------------------------------------


class TestRecordingArchiveSection:
    def _make_kwargs(self):
        return {
            "get_enabled": lambda: True,
            "on_enabled_change": MagicMock(),
            "get_retention_days": lambda: 90,
            "on_retention_change": MagicMock(),
            "get_max_total_mb": lambda: 2048,
            "on_max_total_mb_change": MagicMock(),
            "get_path": lambda: r"C:\recordings",
            "on_open_folder": MagicMock(),
            "on_cleanup_now": MagicMock(),
        }

    def test_constants(self):
        assert ARCHIVE_RETENTION_OPTIONS == [
            ("1 month", 30),
            ("3 months", 90),
            ("6 months", 180),
            ("12 months", 365),
        ]
        assert ARCHIVE_MAX_SIZE_OPTIONS == [
            ("1 GB", 1024),
            ("2 GB", 2048),
            ("5 GB", 5120),
            ("10 GB", 10240),
            ("20 GB", 20480),
        ]

    def test_controls_options_labels_and_callbacks(self):
        kwargs = self._make_kwargs()
        section = build_recording_archive_section(**kwargs)

        assert section.title == "Recording Archive"
        assert "local-only" in section.description.lower()
        assert "off by default" in section.description.lower()
        assert "older" in section.description.lower()
        assert "oldest" in section.description.lower()
        assert "stay on this machine" in section.description.lower()

        controls = section.controls
        # Without get_usage: checkbox, 2 selects, path label, 2 buttons.
        assert len(controls) == 6

        enabled, retention, max_size, path, open_btn, cleanup_btn = controls
        assert enabled["kind"] == "checkbox"
        assert enabled["label"] == "Keep original recordings (log audio)"
        assert enabled["get_value"]() is True
        assert enabled["on_change"] is kwargs["on_enabled_change"]

        assert retention["kind"] == "select"
        assert retention["label"] == "Delete recordings older than"
        assert retention["options"] == ARCHIVE_RETENTION_OPTIONS
        assert retention["get_value"]() == 90
        assert retention["on_change"] is kwargs["on_retention_change"]
        assert retention["label"] == "Delete recordings older than"

        assert max_size["kind"] == "select"
        assert max_size["label"] == "Maximum archive size"
        assert max_size["options"] == ARCHIVE_MAX_SIZE_OPTIONS
        assert max_size["get_value"]() == 2048
        assert max_size["on_change"] is kwargs["on_max_total_mb_change"]

        assert path["kind"] == "label"
        assert path["label"] == "Archive folder:"
        assert path["get_value"]() == r"C:\recordings"

        assert open_btn["kind"] == "button"
        assert open_btn["label"] == "Open recordings folder"
        assert open_btn["on_change"] is kwargs["on_open_folder"]

        assert cleanup_btn["kind"] == "button"
        assert cleanup_btn["label"] == "Clean up now"
        assert cleanup_btn["on_change"] is kwargs["on_cleanup_now"]

    def test_optional_usage_label_and_note(self):
        kwargs = self._make_kwargs()
        section = build_recording_archive_section(
            **kwargs,
            get_usage=lambda: "120 MB of 2 GB",
            note="Extra archive note.",
        )
        assert "Extra archive note." in section.description
        assert len(section.controls) == 7
        usage = section.controls[4]
        assert usage["kind"] == "label"
        assert usage["get_value"]() == "120 MB of 2 GB"
        assert section.controls[5]["label"] == "Open recordings folder"
        assert section.controls[6]["label"] == "Clean up now"


# ---------------------------------------------------------------------------
# Layout / style / hints
# ---------------------------------------------------------------------------


def test_render_section_uses_card_style_and_renders_hints(monkeypatch):
    import src.settings_dialog as module

    labels = []

    def make_label(*args, **kwargs):
        widget = MagicMock()
        widget._kwargs = kwargs
        labels.append(widget)
        return widget

    label_frames = []

    def make_labelframe(*args, **kwargs):
        widget = MagicMock()
        widget._kwargs = kwargs
        label_frames.append(widget)
        return widget

    monkeypatch.setattr(module.ttk, "LabelFrame", MagicMock(side_effect=make_labelframe))
    monkeypatch.setattr(module.ttk, "Label", MagicMock(side_effect=make_label))
    monkeypatch.setattr(module.ttk, "Frame", MagicMock())
    monkeypatch.setattr(module.ttk, "Checkbutton", MagicMock())
    monkeypatch.setattr(module.tk, "BooleanVar", MagicMock())

    dialog = SettingsDialog([])
    parent = MagicMock()
    section = SettingsSection(
        title="General",
        description="Section description.",
        controls=[
            {
                "kind": "checkbox",
                "label": "Option A",
                "get_value": lambda: False,
                "on_change": lambda v: None,
                "hint": "Hint for A.",
            }
        ],
    )
    dialog._render_section(parent, section)

    assert label_frames[0]._kwargs.get("style") == "Card.TLabelframe"
    texts = [w._kwargs.get("text") for w in labels]
    assert "Section description." in texts
    assert "Hint for A." in texts
    muted = [w for w in labels if w._kwargs.get("text") in ("Section description.", "Hint for A.")]
    assert all(w._kwargs.get("style") == "Muted.TLabel" for w in muted)
    assert len(dialog._wrap_labels) == 2


def test_render_section_without_hints_adds_only_description_label(monkeypatch):
    import src.settings_dialog as module

    labels = []

    def make_label(*args, **kwargs):
        widget = MagicMock()
        widget._kwargs = kwargs
        labels.append(widget)
        return widget

    monkeypatch.setattr(module.ttk, "LabelFrame", MagicMock())
    monkeypatch.setattr(module.ttk, "Label", MagicMock(side_effect=make_label))
    monkeypatch.setattr(module.ttk, "Frame", MagicMock())
    monkeypatch.setattr(module.ttk, "Checkbutton", MagicMock())
    monkeypatch.setattr(module.tk, "BooleanVar", MagicMock())

    dialog = SettingsDialog([])
    section = SettingsSection(
        title="General",
        description="Only description.",
        controls=[
            {
                "kind": "checkbox",
                "label": "Option A",
                "get_value": lambda: False,
                "on_change": lambda v: None,
            }
        ],
    )
    dialog._render_section(MagicMock(), section)
    texts = [w._kwargs.get("text") for w in labels]
    assert texts.count("Only description.") == 1
    assert len(texts) == 1


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------


def _patch_show(monkeypatch):
    import src.settings_dialog as module

    root = MagicMock()
    root.winfo_exists.return_value = True
    factory = MagicMock(return_value=root)
    monkeypatch.setattr(module.tk, "Tk", factory)
    monkeypatch.setattr(SettingsDialog, "_build", lambda self, root: None)
    return root, factory


def test_show_geometry_guarded_with_magicmock_root(monkeypatch):
    root, _factory = _patch_show(monkeypatch)
    dialog = SettingsDialog([])
    dialog.show(block=False)  # must not raise on MagicMock arithmetic
    root.title.assert_called_once_with("Speech Recognition - Settings")
    root.geometry.assert_called_once_with("560x520")
    root.protocol.assert_called_once_with("WM_DELETE_WINDOW", dialog.close)
    root.after.assert_not_called()
    dialog.close()


def test_show_geometry_uses_screen_size(monkeypatch):
    root, _factory = _patch_show(monkeypatch)
    root.winfo_screenwidth.return_value = 1920
    root.winfo_screenheight.return_value = 1080
    dialog = SettingsDialog([])
    dialog.show(block=False)
    root.geometry.assert_called_once_with("760x760")
    root.minsize.assert_called_once_with(560, 520)
    dialog.close()


def test_show_geometry_small_screen_and_minimums(monkeypatch):
    root, _factory = _patch_show(monkeypatch)
    root.winfo_screenwidth.return_value = 800
    root.winfo_screenheight.return_value = 600
    dialog = SettingsDialog([])
    dialog.show(block=False)
    root.geometry.assert_called_once_with("720x520")
    root.minsize.assert_called_once_with(560, 520)
    dialog.close()


# ---------------------------------------------------------------------------
# Sticky footer / scrolling / wheel
# ---------------------------------------------------------------------------


def test_build_layout_footer_wheel_and_wraplength(monkeypatch):
    import src.settings_dialog as module

    root = MagicMock()

    labels = []

    def make_label(*args, **kwargs):
        widget = MagicMock()
        widget._kwargs = kwargs
        labels.append(widget)
        return widget

    def make_widget(*args, **kwargs):
        widget = MagicMock()
        widget._args = args
        widget._kwargs = kwargs
        return widget

    buttons = []

    def make_button(*args, **kwargs):
        widget = make_widget(*args, **kwargs)
        buttons.append(widget)
        return widget

    monkeypatch.setattr(module.ttk, "Style", MagicMock())
    monkeypatch.setattr(module.ttk, "Frame", MagicMock(side_effect=make_widget))
    monkeypatch.setattr(module.ttk, "LabelFrame", MagicMock(side_effect=make_widget))
    monkeypatch.setattr(module.ttk, "Scrollbar", MagicMock(side_effect=make_widget))
    monkeypatch.setattr(module.ttk, "Separator", MagicMock(side_effect=make_widget))
    monkeypatch.setattr(module.ttk, "Button", MagicMock(side_effect=make_button))
    monkeypatch.setattr(module.ttk, "Label", MagicMock(side_effect=make_label))
    monkeypatch.setattr(module.ttk, "Checkbutton", MagicMock(side_effect=make_widget))
    monkeypatch.setattr(
        module.ttk, "Combobox", MagicMock(side_effect=make_widget)
    )
    monkeypatch.setattr(module.tk, "BooleanVar", MagicMock())
    monkeypatch.setattr(module.tk, "StringVar", MagicMock())

    canvas = MagicMock()
    canvas.bbox.return_value = (0, 0, 600, 800)
    monkeypatch.setattr(module.tk, "Canvas", MagicMock(return_value=canvas))

    dialog = SettingsDialog(
        [
            SettingsSection(
                title="General",
                description="Description text.",
                controls=[
                    {
                        "kind": "checkbox",
                        "label": "Option A",
                        "get_value": lambda: False,
                        "on_change": lambda v: None,
                        "hint": "Hint text.",
                    }
                ],
            )
        ]
    )
    dialog._build(root)

    bound_sequences = [call.args[0] for call in root.bind.call_args_list]
    assert "<Escape>" in bound_sequences
    assert "<MouseWheel>" in bound_sequences
    assert "<Button-4>" in bound_sequences
    assert "<Button-5>" in bound_sequences

    # Footer is outside the scrollable frame and packed to the bottom.
    scroll_frame = canvas.create_window.call_args.kwargs["window"]
    close_btn = next(b for b in buttons if b._kwargs.get("text") == "Close")
    reset_btn = next(
        b for b in buttons if b._kwargs.get("text") == "Reset all preferences..."
    )
    footer = close_btn._args[0]
    assert reset_btn._args[0] is footer
    assert footer is not scroll_frame
    assert footer.pack.call_args.kwargs.get("side") == "bottom"

    # Wheel handler scrolls canvas, but ignores combobox widgets.
    wheel_handler = next(
        call.args[1] for call in root.bind.call_args_list if call.args[0] == "<MouseWheel>"
    )
    event = MagicMock()
    event.delta = 120
    event.num = None
    event.widget = MagicMock()
    event.widget.winfo_class.return_value = "TFrame"
    assert wheel_handler(event) == "break"
    canvas.yview_scroll.assert_called_with(-1, "units")

    canvas.yview_scroll.reset_mock()
    event.widget.winfo_class.return_value = "TCombobox"
    assert wheel_handler(event) is None
    canvas.yview_scroll.assert_not_called()

    # Linux button events.
    canvas.yview_scroll.reset_mock()
    event.widget.winfo_class.return_value = "TFrame"
    event.num = 5
    wheel_handler(event)
    canvas.yview_scroll.assert_called_with(1, "units")

    # Canvas resize updates scroll frame width and wraplength of labels.
    canvas_config = next(
        call.args[1] for call in canvas.bind.call_args_list if call.args[0] == "<Configure>"
    )
    resize = MagicMock()
    resize.width = 600
    canvas_config(resize)
    canvas.itemconfigure.assert_called_with(
        canvas.create_window.return_value, width=600
    )
    for label in labels:
        if label._kwargs.get("text") in ("Description text.", "Hint text."):
            label.configure.assert_called_with(wraplength=528)
