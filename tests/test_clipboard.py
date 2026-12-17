"""Clipboard paste safety tests."""

from unittest.mock import patch

from src.output import clipboard


def test_paste_text_skips_when_clipboard_copy_fails() -> None:
    with (
        patch("src.output.clipboard.get_clipboard", return_value="stale"),
        patch("src.output.clipboard.copy_to_clipboard", return_value=False),
        patch("src.output.clipboard.simulate_paste") as simulate_paste,
    ):
        result = clipboard.paste_text("dictated text")

    assert result is False
    simulate_paste.assert_not_called()


def test_paste_text_retries_until_clipboard_matches_text() -> None:
    with (
        patch("src.output.clipboard.get_clipboard", return_value="previous"),
        patch("src.output.clipboard.copy_to_clipboard", return_value=True),
        patch("src.output.clipboard.pyperclip.paste", side_effect=["stale", "dictated text"]),
        patch("src.output.clipboard.simulate_paste") as simulate_paste,
    ):
        result = clipboard.paste_text("dictated text")

    assert result is True
    simulate_paste.assert_called_once_with()


def test_paste_text_can_retain_text_for_remote_recovery() -> None:
    """Remote host output must survive on the clipboard (Ctrl+V / Win+V)."""
    with (
        patch("src.output.clipboard.get_clipboard", return_value="previous"),
        patch("src.output.clipboard.copy_to_clipboard", return_value=True),
        patch("src.output.clipboard.pyperclip.paste", return_value="remote text"),
        patch("src.output.clipboard.simulate_paste"),
        patch("src.output.clipboard.threading.Thread") as restore_thread,
    ):
        result = clipboard.paste_text("remote text", retain_clipboard=True)

    assert result is True
    restore_thread.assert_not_called()


def test_paste_text_restores_previous_clipboard_by_default() -> None:
    """Local dictation still restores the user's previous clipboard."""
    with (
        patch("src.output.clipboard.get_clipboard", return_value="previous"),
        patch("src.output.clipboard.copy_to_clipboard", return_value=True),
        patch("src.output.clipboard.pyperclip.paste", return_value="local text"),
        patch("src.output.clipboard.simulate_paste"),
        patch("src.output.clipboard.threading.Thread") as restore_thread,
    ):
        result = clipboard.paste_text("local text")

    assert result is True
    restore_thread.assert_called_once()
    restore_thread.return_value.start.assert_called_once()


def test_streaming_typer_type_text_skips_when_clipboard_copy_fails() -> None:
    typer = clipboard.StreamingTyper(chars_per_second=1000, paste_delay=0.1)

    with (
        patch("src.output.clipboard.copy_to_clipboard", return_value=False),
        patch("src.output.clipboard.simulate_paste") as simulate_paste,
    ):
        result = typer.type_text("dictated text")

    assert result is False
    simulate_paste.assert_not_called()


def test_suite_guard_mocks_every_real_input_path() -> None:
    """The autouse conftest guard must keep the suite off real input.

    Field report (2026-09-16): running the tests typed the fake
    transcript "late tail" (from a finalizer test that had not mocked
    ``paste_text``) into the focused window and left it in the
    clipboard. The guard mocks the paste/key primitives for every test.
    """
    from unittest.mock import MagicMock

    import src.api_server as api_server_module
    import src.main as main_module
    import src.output.clipboard as clipboard_module
    import src.output.keys as keys_module

    assert isinstance(main_module.paste_text, MagicMock)
    assert isinstance(api_server_module.paste_text, MagicMock)
    assert isinstance(clipboard_module.simulate_paste, MagicMock)
    assert isinstance(keys_module.send_key, MagicMock)
