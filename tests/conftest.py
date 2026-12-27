"""Pytest session guard: warn when the live SRS app is running.

The full suite is a multi-minute CPU/socket burn on this box: it
imports torch-adjacent modules, starts and kills real uvicorn servers,
and opens hundreds of connections. On the machine that is currently
*serving* dictation (host holding :9000, or a client mid-session) that
load can starve inference past client timeouts or trip the accept
loop -- the field report was "host disconnected while I ran the
tests". Targeted test files are seconds-long and harmless; this
warning only fires for runs launched while the app holds the
single-instance mutex.

Warning-only by design: it never skips or fails anything.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile

import pytest

_DARWIN_TEST_HOME: str | None = None


def _isolate_darwin_home() -> None:
    """On macOS, redirect HOME and XDG dirs to a throwaway folder.

    Runs at conftest import time (before any test module or src.main import)
    so settings, history, logs and caches never touch the real user profile.
    Windows and Linux are left alone; the Windows APPDATA isolation stays in
    the autouse fixture below.
    """
    global _DARWIN_TEST_HOME
    if sys.platform != "darwin" or _DARWIN_TEST_HOME is not None:
        return
    home = tempfile.mkdtemp(prefix="voxnote-test-home-")
    _DARWIN_TEST_HOME = home
    try:
        os.environ["HOME"] = home
        os.environ["XDG_CONFIG_HOME"] = os.path.join(home, ".config")
        os.environ["XDG_DATA_HOME"] = os.path.join(home, ".local", "share")
        os.environ["XDG_STATE_HOME"] = os.path.join(home, ".local", "state")
        os.environ["XDG_CACHE_HOME"] = os.path.join(home, ".cache")
        for sub in (
            ".config",
            ".local/share",
            ".local/state",
            ".cache",
            "Library/Application Support",
            "Library/Caches",
            "Library/Logs",
            "Library/Preferences",
        ):
            os.makedirs(os.path.join(home, *sub.split("/")), exist_ok=True)
    finally:
        atexit.register(shutil.rmtree, home, True)


_isolate_darwin_home()


def _live_app_running() -> bool:
    """True if another process currently holds the instance mutex."""
    try:
        from src.single_instance import acquire, release
    except Exception:
        return False
    try:
        if acquire():
            try:
                release()
            except Exception:
                pass
            return False
        return True
    except Exception:
        return False


@pytest.fixture(autouse=True)
def _never_drive_real_input(monkeypatch, tmp_path):
    """Keep every test off the user's real clipboard and keyboard.

    Regression guard (2026-09-16): a streaming-finalizer test used the
    fake transcript ``"late tail"`` without mocking ``paste_text``, so
    every suite run typed that string into whatever window was focused
    and (with the test's zero restore delay) left it in the clipboard.
    Mocking the input primitives here covers every current and future
    test by default. Tests that assert paste behavior patch the same
    names themselves; their patch wins for the duration of the test.
    """
    from unittest.mock import MagicMock

    import src.api_server as api_server_module
    import src.main as main_module
    import src.output.clipboard as clipboard_module
    import src.output.keys as keys_module
    import src.output.history as history_module
    import pyperclip

    # Settings/filter integration tests must not read or update real user
    # preferences. Individual fixtures can still override these paths.
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    # Debug WAVs, failed audio and .selected_* files must also remain private
    # to the test, not overwrite recordings/preferences of the running app.
    monkeypatch.setattr(main_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(main_module.Application, "_outbox_dir", lambda self: tmp_path / "transcripts")

    # Hosting-stop tests pause admission and fence standalone fallback. Keep
    # that process-global lifecycle state from leaking into unrelated tests.
    monkeypatch.setattr(api_server_module, "_hosted_service_required", False)
    monkeypatch.setattr(api_server_module._asr_jobs, "_accepting", True)
    # Never touch the real pairing store from a test. Several generic API
    # tests call get_pairing(); without this they loaded the user's real
    # device file.
    monkeypatch.setattr(
        api_server_module,
        "PAIRING_STORAGE_PATH",
        tmp_path / ".paired_api_clients.json",
    )
    monkeypatch.setattr(api_server_module, "_pairing", None)
    # Never touch the user's real host identity (DPAPI/temp files). Every test
    # gets an isolated identity path and a fresh in-process cache.
    monkeypatch.setenv(
        "SRS_HOST_IDENTITY_PATH", str(tmp_path / "host_identity.bin")
    )
    try:
        import src.host_identity as host_identity_module

        host_identity_module.reset_identity_cache()
    except Exception:
        pass
    # Reset the pairing endpoint rate-limit buckets so TestClient's shared
    # "testclient" bucket never leaks across tests.
    for attr in (
        "_pair_start_hits",
        "_pair_begin_hits",
        "_client_logs_hits",
        "_pair_complete_hits",
        "_health_hits",
        "_ready_hits",
    ):
        try:
            getattr(api_server_module, attr).clear()
        except Exception:
            pass
    try:
        api_server_module._clear_health_addresses_cache()
    except Exception:
        pass
    # Never let a test scan/kill live SRS processes (the user's running app).
    # The candidate scan alone is not enough: launcher.main() also reads the
    # real .run.pid and taskkills its holder. Field report (2026-12-03): a
    # full-suite run of the --install-cuda tests killed the live host.
    try:
        import run as run_module

        monkeypatch.setattr(run_module, "_runner_candidates", lambda: [])
        monkeypatch.setattr(
            run_module, "RUN_LOCK_PATH", tmp_path / ".run.lock"
        )
        monkeypatch.setattr(
            run_module, "RUN_LOCK_PID_PATH", tmp_path / ".run.pid"
        )
    except Exception:
        pass
    # Host-side paste is host-owned and default-off in production. Existing
    # tests exercise the allowed path; denial tests override this to False.
    monkeypatch.setattr(api_server_module, "_allow_remote_host_output", True)

    # Direct copy/read helpers and API history used to escape the paste guard.
    # Keep a process-local fake clipboard, not the user's real clipboard.
    clipboard = {"text": ""}
    monkeypatch.setattr(pyperclip, "copy", lambda text: clipboard.update(text=text))
    monkeypatch.setattr(pyperclip, "paste", lambda: clipboard["text"])
    monkeypatch.setattr(history_module, "_get_history_path", lambda: tmp_path / "history.json")

    monkeypatch.setattr(main_module, "paste_text", MagicMock(name="paste_text"))
    monkeypatch.setattr(
        api_server_module, "paste_text", MagicMock(name="paste_text")
    )
    monkeypatch.setattr(
        clipboard_module, "simulate_paste", MagicMock(name="simulate_paste")
    )
    monkeypatch.setattr(keys_module, "send_key", MagicMock(name="send_key"))


@pytest.fixture(autouse=True)
def _isolate_recording_archive(monkeypatch, tmp_path):
    """Never let a test write into the repo's real recordings/ archive."""
    try:
        import src.recording_archive as recording_archive_module
    except Exception:
        return
    monkeypatch.setattr(
        recording_archive_module, "ARCHIVE_DIR", tmp_path / "recordings"
    )


def pytest_sessionstart(session) -> None:
    if not _live_app_running():
        return
    message = (
        "\n"
        "WARNING: SpeechRecognitionSystem app is RUNNING while the test\n"
        "suite starts. The full suite burns CPU/sockets for ~2 minutes\n"
        "and can starve live transcription past client timeouts or trip\n"
        "the host accept loop. Prefer targeted files, or quit the app\n"
        "first. Continuing anyway...\n"
    )
    try:
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    except Exception:
        reporter = None
    if reporter is not None:
        try:
            reporter.write_line(message)
            return
        except Exception:
            pass
    print(message)
