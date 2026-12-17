"""Sanity tests for the requirements.txt pin set.

These guard against accidental changes to the Windows-native-dep
workaround pins (``pyarrow>=21`` for ``pa.json_()``/datasets 5.x
compatibility and the MSVC runtime fix from pyarrow 19.0.0,
``datasets<6`` to avoid future major-version breakage) and the
Xet fallback package (``hf_xet``).  See the comment block in
requirements.txt for the rationale.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS_TXT = PROJECT_ROOT / "requirements.txt"


def _read_requirements_lines():
    return REQUIREMENTS_TXT.read_text(encoding="utf-8").splitlines()


def _find_spec(name: str) -> str:
    """Return the raw requirements line that pins ``name`` (case-insensitive)."""
    name_lc = name.lower()
    for raw in _read_requirements_lines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # Split on the first comparison / equality operator.
        m = re.match(rf"^{re.escape(name_lc)}\s*([<>=!~].*)?$", line, re.IGNORECASE)
        if m:
            return line
    pytest.fail(f"{name!r} not found in {REQUIREMENTS_TXT}")


def test_pyarrow_has_lower_bound_at_least_21():
    """pyarrow >= 21 is required for ``pa.json_()`` (used by datasets 5.x).

    The MSVC runtime crash (apache/arrow#44855) was fixed in
    pyarrow 19.0.0, so we pin >= 21 to also pick up the fix and
    satisfy datasets 5.x's pyarrow >= 21 requirement.
    """
    line = _find_spec("pyarrow")
    m = re.search(r">=\s*(\d+)", line)
    assert m is not None, f"pyarrow must have a lower bound, got: {line!r}"
    lower = int(m.group(1))
    assert lower >= 21, (
        f"pyarrow lower bound must be >= 21 to satisfy datasets 5.x "
        f"and pick up the MSVC runtime fix; got: {line!r}"
    )


def test_pyarrow_has_upper_bound_below_25():
    """pyarrow < 25 keeps the pin bounded against future major versions."""
    line = _find_spec("pyarrow")
    m = re.search(r"<\s*(\d+)", line)
    assert m is not None, f"pyarrow must have an upper bound, got: {line!r}"
    upper = int(m.group(1))
    assert upper <= 25, (
        f"pyarrow upper bound must be <= 25 to avoid future major versions; "
        f"got: {line!r}"
    )


def test_datasets_pinned_below_major_version_6():
    """datasets < 6 prevents future major-version compat surprises."""
    line = _find_spec("datasets")
    m = re.search(r"<\s*(\d+)", line)
    assert m is not None, f"datasets must have an upper bound, got: {line!r}"
    upper = int(m.group(1))
    assert upper <= 6, (
        f"datasets upper bound must be <= 6; got: {line!r}"
    )


def test_hf_xet_is_a_runtime_dependency():
    """hf_xet avoids the unstable Arrow IPC fallback during model download."""
    line = _find_spec("hf_xet")
    # Must be a real pin, not just a comment.
    assert "<" in line or ">" in line or "=" in line, (
        f"hf_xet must be pinned, got: {line!r}"
    )


def test_pyarrow_pin_documented_with_comment():
    """The pin must be explained so future devs don't relax it by accident."""
    contents = REQUIREMENTS_TXT.read_text(encoding="utf-8")
    lines = contents.splitlines()
    for i, line in enumerate(lines):
        if line.strip().lower().startswith("pyarrow"):
            ctx = "\n".join(lines[max(0, i - 6):i]).lower()
            assert "windows" in ctx or "arrow" in ctx or "datasets" in ctx, (
                f"pyarrow pin must have a comment explaining the rationale; "
                f"context: {ctx!r}"
            )
            return
    pytest.fail("pyarrow line not found")
