"""Tests for crash-recovery helpers in src/main.py.

These tests verify the safety net that catches future native crashes
(e.g. segfaults inside pyarrow's arrow.dll during NeMo model load on
Windows) so they don't take the whole app down silently.
"""

from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

import pytest


def test_faulthandler_is_enabled_in_main():
    """`faulthandler.enable()` must be called before anything else.

    A native crash before faulthandler is enabled produces zero Python
    output (just a Windows Event ID 1000 entry). With faulthandler on,
    the user gets a Python stack trace in the log on the next crash.
    """
    from src.main import main

    faulthandler_calls = {"n": 0}

    fake_faulthandler = MagicMock()

    def fake_enable(all_threads: bool = True):
        faulthandler_calls["n"] += 1

    fake_faulthandler.enable = fake_enable

    fake_app = MagicMock()

    with (
        patch.dict(sys.modules, {"faulthandler": fake_faulthandler}),
        patch("src.main.Application", return_value=fake_app),
        # Hermetic against a live app instance: when a real Speech-
        # RecognitionSystem process is running on this machine it holds
        # the single-instance mutex and main() would return before
        # Application() is ever constructed.
        patch("src.single_instance.acquire", return_value=True),
        patch("src.single_instance.release"),
    ):
        main()

    assert faulthandler_calls["n"] == 1


def test_main_swallows_faulthandler_enable_failure():
    """If faulthandler.enable() raises (rare), main() must still proceed."""
    from src.main import main

    fake_faulthandler = MagicMock()

    def bad_enable(all_threads: bool = True):
        raise RuntimeError("no faulthandler in this build")

    fake_faulthandler.enable = bad_enable

    fake_app = MagicMock()

    with (
        patch.dict(sys.modules, {"faulthandler": fake_faulthandler}),
        patch("src.main.Application", return_value=fake_app),
        # Hermetic against a live app instance holding the single-instance
        # mutex (see test_faulthandler_is_enabled_in_main).
        patch("src.single_instance.acquire", return_value=True),
        patch("src.single_instance.release"),
    ):
        # Must not raise even though faulthandler.enable() did.
        main()

    fake_app.run.assert_called_once()