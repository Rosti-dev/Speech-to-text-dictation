"""Tests for the kernel-level single-instance guard.

The named mutex is process-wide: a second process attempting to acquire
it while another instance holds it must be refused. The roundtrip and
subprocess tests below verify both directions without ever blocking a
genuinely-running app (they skip if the mutex is already held by a real
instance).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from src.single_instance import acquire, release

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_ACQUIRE_CODE = (
    "import sys; "
    "from src.single_instance import acquire; "
    "sys.exit(0 if acquire() else 3)"
)


@pytest.fixture()
def single_instance_mutex():
    """Acquire the mutex for a test, or skip if a real app holds it."""
    if not acquire():
        pytest.skip("single-instance mutex is held by a running app")
    try:
        yield
    finally:
        release()


def _spawn_probe() -> int:
    proc = subprocess.run(
        [sys.executable, "-c", _ACQUIRE_CODE],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        timeout=30,
    )
    return proc.returncode


def test_acquire_then_release_roundtrip(single_instance_mutex):
    # Idempotent within the same process: the module caches the handle.
    assert acquire() is True


def test_second_process_is_refused_while_held(single_instance_mutex):
    # A subprocess attempting to acquire while we hold the mutex must be
    # refused (exit code 3 from the probe), proving the guard is
    # cross-process and not just an in-process flag.
    assert _spawn_probe() == 3


def test_after_release_a_new_process_can_acquire(single_instance_mutex):
    release()
    # Once released, a fresh process can acquire the mutex.
    assert _spawn_probe() == 0
    # Re-acquire so the fixture teardown releases cleanly.
    assert acquire() is True