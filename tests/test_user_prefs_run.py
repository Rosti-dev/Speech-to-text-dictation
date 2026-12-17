"""Tests for the autoupdate prompt and run.py wiring."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import run as launcher


@pytest.fixture
def fake_prefs_dir(tmp_path, monkeypatch):
    """Redirect user prefs to a tmp dir for the duration of the test."""
    if os.name == "nt":
        monkeypatch.setenv("APPDATA", str(tmp_path))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return tmp_path


def _write_prefs(path: Path, payload: dict) -> None:
    import json
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_should_prompt_autoupdate_default_is_false(monkeypatch):
    """By default (no env flag, no CI), we don't prompt.

    Headless / CI environments must never block on a modal dialog.
    """
    monkeypatch.delenv("SRS_AUTO_UPDATE_PROMPT", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert launcher._should_prompt_autoupdate() is False


def test_should_prompt_autoupdate_when_env_flag_is_1(monkeypatch):
    monkeypatch.setenv("SRS_AUTO_UPDATE_PROMPT", "1")
    assert launcher._should_prompt_autoupdate() is True


def test_should_prompt_autoupdate_when_ci_is_set(monkeypatch):
    """CI flag alone (no env flag) must force the answer to no."""
    monkeypatch.delenv("SRS_AUTO_UPDATE_PROMPT", raising=False)
    monkeypatch.setenv("CI", "true")
    assert launcher._should_prompt_autoupdate() is False


def test_should_prompt_autoupdate_pytest_marker_blocks(monkeypatch):
    """When pytest is the caller we must never block on a modal."""
    monkeypatch.delenv("SRS_AUTO_UPDATE_PROMPT", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_user_prefs_run.py::test_x")
    assert launcher._should_prompt_autoupdate() is False


def test_should_prompt_autoupdate_explicit_0(monkeypatch):
    monkeypatch.setenv("SRS_AUTO_UPDATE_PROMPT", "0")
    assert launcher._should_prompt_autoupdate() is False


def test_run_autoupdate_disabled_does_not_call_check(monkeypatch, fake_prefs_dir):
    """When prefs.autoupdate_enabled is False we never call check_and_update."""
    from src.user_prefs import save_user_prefs, UserPrefs, AutoupdatePrefs

    prefs = UserPrefs(autoupdate=AutoupdatePrefs(asked=True, enabled=False))
    save_user_prefs(prefs)

    called = {"n": 0}

    def fake_check(enabled, force_check=False):
        called["n"] += 1
        return False

    with patch.object(launcher, "check_and_update", side_effect=fake_check):
        launcher._run_autoupdate()
    assert called["n"] == 0


def test_run_autoupdate_enabled_calls_check(monkeypatch, fake_prefs_dir):
    from src.user_prefs import save_user_prefs, UserPrefs, AutoupdatePrefs

    prefs = UserPrefs(autoupdate=AutoupdatePrefs(asked=True, enabled=True))
    save_user_prefs(prefs)

    called = {"n": 0}

    def fake_check(enabled, force_check=False):
        called["n"] += 1
        # Pretend we did not pull (already up to date).
        return False

    with patch.object(launcher, "check_and_update", side_effect=fake_check):
        launcher._run_autoupdate()
    assert called["n"] == 1


def test_run_autoupdate_marks_last_update_at_on_pull(monkeypatch, fake_prefs_dir):
    from src.user_prefs import save_user_prefs, UserPrefs, AutoupdatePrefs, load_user_prefs

    prefs = UserPrefs(autoupdate=AutoupdatePrefs(asked=True, enabled=True))
    save_user_prefs(prefs)

    def fake_check(enabled, force_check=False):
        return True  # moved HEAD

    with patch.object(launcher, "check_and_update", side_effect=fake_check):
        launcher._run_autoupdate()

    reloaded = load_user_prefs()
    assert reloaded.autoupdate_last_check_at is not None
    assert reloaded.autoupdate_last_update_at is not None


def test_run_autoupdate_skips_prompt_when_asked(monkeypatch, fake_prefs_dir):
    """If asked=True already, we must NOT show the modal even if env=1."""
    from src.user_prefs import save_user_prefs, UserPrefs, AutoupdatePrefs

    prefs = UserPrefs(autoupdate=AutoupdatePrefs(asked=True, enabled=False))
    save_user_prefs(prefs)
    monkeypatch.setenv("SRS_AUTO_UPDATE_PROMPT", "1")

    prompted = {"n": 0}

    def fake_prompt(prefs):
        prompted["n"] += 1
        prefs.autoupdate_enabled = True
        prefs.autoupdate_asked = True
        return prefs

    with (
        patch.object(launcher, "_prompt_autoupdate_first_run", side_effect=fake_prompt),
        patch.object(launcher, "check_and_update", return_value=False),
    ):
        launcher._run_autoupdate()
    assert prompted["n"] == 0


def test_run_autoupdate_prompts_when_not_asked(monkeypatch, fake_prefs_dir):
    """If asked=False and env=1, the prompt runs once."""
    monkeypatch.setenv("SRS_AUTO_UPDATE_PROMPT", "1")

    prompted = {"n": 0}

    def fake_prompt(prefs):
        prompted["n"] += 1
        prefs.autoupdate_enabled = False
        prefs.autoupdate_asked = True
        return prefs

    with (
        patch.object(launcher, "_prompt_autoupdate_first_run", side_effect=fake_prompt),
        patch.object(launcher, "check_and_update", return_value=False),
    ):
        launcher._run_autoupdate()
    assert prompted["n"] == 1


def test_run_autoupdate_prompt_failure_does_not_block(monkeypatch, fake_prefs_dir):
    """If tkinter raises, treat as 'not now' and proceed."""
    monkeypatch.setenv("SRS_AUTO_UPDATE_PROMPT", "1")

    def bad_prompt(prefs):
        raise RuntimeError("no display")

    with (
        patch.object(launcher, "_prompt_autoupdate_first_run", side_effect=bad_prompt),
        patch.object(launcher, "check_and_update", return_value=False),
    ):
        launcher._run_autoupdate()  # must not raise


def test_run_autoupdate_logs_warning_when_config_disagrees(monkeypatch, fake_prefs_dir, caplog):
    """If config.yaml::autoupdate != user prefs, log a one-time warning."""
    import logging
    from src.user_prefs import save_user_prefs, UserPrefs, AutoupdatePrefs

    prefs = UserPrefs(autoupdate=AutoupdatePrefs(asked=True, enabled=False))
    save_user_prefs(prefs)

    # Make config.yaml return autoupdate=True.
    fake_cfg = MagicMock()
    fake_cfg.app.autoupdate = True
    with (
        patch.object(launcher, "load_config", return_value=fake_cfg),
        patch.object(launcher, "check_and_update", return_value=False),
    ):
        with caplog.at_level(logging.WARNING):
            launcher._run_autoupdate()

    assert any(
        "config.yaml::app.autoupdate" in rec.message for rec in caplog.records
    )


def test_run_autoupdate_typed_updated_bumps_last_update_at(
    monkeypatch, fake_prefs_dir
):
    from src.autoupdate import UpdateResult
    from src.user_prefs import (
        AutoupdatePrefs,
        UserPrefs,
        load_user_prefs,
        save_user_prefs,
    )

    save_user_prefs(UserPrefs(autoupdate=AutoupdatePrefs(asked=True, enabled=True)))

    with patch.object(
        launcher,
        "check_and_update",
        return_value=UpdateResult(status="updated", detail="pulled"),
    ):
        launcher._run_autoupdate()

    reloaded = load_user_prefs()
    assert reloaded.autoupdate_last_check_at is not None
    assert reloaded.autoupdate_last_update_at is not None


def test_run_autoupdate_failure_logs_warning_and_does_not_mark_update(
    monkeypatch, fake_prefs_dir, caplog
):
    import logging

    from src.autoupdate import UpdateResult
    from src.user_prefs import (
        AutoupdatePrefs,
        UserPrefs,
        load_user_prefs,
        save_user_prefs,
    )

    save_user_prefs(UserPrefs(autoupdate=AutoupdatePrefs(asked=True, enabled=True)))

    with (
        patch.object(
            launcher,
            "check_and_update",
            return_value=UpdateResult(
                status="fetch_failed",
                detail="fatal: https://***@github.com/org/repo.git unreachable",
            ),
        ),
        caplog.at_level(logging.WARNING, logger="run"),
    ):
        launcher._run_autoupdate()

    assert any(
        "fetch_failed" in rec.message and "unreachable" in rec.message
        for rec in caplog.records
    )
    reloaded = load_user_prefs()
    assert reloaded.autoupdate_last_check_at is not None
    assert reloaded.autoupdate_last_update_at is None


@pytest.mark.parametrize(
    "status", ["up_to_date", "disabled", "updated"]
)
def test_run_autoupdate_non_failure_statuses_do_not_warn(
    monkeypatch, fake_prefs_dir, caplog, status
):
    import logging

    from src.autoupdate import UpdateResult
    from src.user_prefs import AutoupdatePrefs, UserPrefs, save_user_prefs

    save_user_prefs(UserPrefs(autoupdate=AutoupdatePrefs(asked=True, enabled=True)))

    with (
        patch.object(
            launcher,
            "check_and_update",
            return_value=UpdateResult(status=status, detail=""),
        ),
        caplog.at_level(logging.WARNING, logger="run"),
    ):
        launcher._run_autoupdate()

    assert not any(
        "Autoupdate failed" in rec.message for rec in caplog.records
    )


@pytest.mark.parametrize(
    "status",
    ["fetch_failed", "pull_failed", "error", "head_unknown"],
)
def test_run_autoupdate_failure_statuses_warn(
    monkeypatch, fake_prefs_dir, caplog, status
):
    import logging

    from src.autoupdate import UpdateResult
    from src.user_prefs import AutoupdatePrefs, UserPrefs, save_user_prefs

    save_user_prefs(UserPrefs(autoupdate=AutoupdatePrefs(asked=True, enabled=True)))

    with (
        patch.object(
            launcher,
            "check_and_update",
            return_value=UpdateResult(status=status, detail="some detail"),
        ),
        caplog.at_level(logging.WARNING, logger="run"),
    ):
        launcher._run_autoupdate()

    assert any(
        status in rec.message and "some detail" in rec.message
        for rec in caplog.records
    )


def test_run_autoupdate_skips_installed_build_without_git(
    monkeypatch, fake_prefs_dir, tmp_path, caplog
):
    """Installed builds without .git are updated by the installer, not git."""
    import logging

    from src.user_prefs import AutoupdatePrefs, UserPrefs, save_user_prefs

    save_user_prefs(
        UserPrefs(autoupdate=AutoupdatePrefs(asked=True, enabled=True))
    )
    monkeypatch.setattr(launcher, "PROJECT_ROOT", tmp_path)
    assert not (tmp_path / ".git").exists()

    fake_cfg = MagicMock()
    fake_cfg.app.autoupdate = True
    check = MagicMock(return_value=False)
    with (
        patch.object(launcher, "load_config", return_value=fake_cfg),
        patch.object(launcher, "check_and_update", check),
        caplog.at_level(logging.INFO, logger="run"),
    ):
        launcher._run_autoupdate()

    check.assert_not_called()
    assert not any(rec.levelno >= logging.WARNING for rec in caplog.records)
    assert any("Installed build" in rec.message for rec in caplog.records)