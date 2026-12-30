"""Auto-update module for SpeechRecognitionSystem.

Checks the GitHub remote on startup and pulls the latest version
when autoupdate is enabled in config.yaml.
"""

import logging
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("autoupdate")

# Maximum length of a sanitized error detail surfaced to logs/dialogs.
_DETAIL_MAX_LEN = 300

# Credentials embedded in URLs (e.g. https://user:token@github.com/repo).
# Replace the userinfo section with "***" so tokens/passwords never leak
# into logs or dialog text.
_URL_CREDENTIALS_RE = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@]+@"
)


def redact_detail(text: str, limit: int = _DETAIL_MAX_LEN) -> str:
    """Trim, redact URL credentials, and cap a git error detail string."""
    if not text:
        return ""
    cleaned = _URL_CREDENTIALS_RE.sub(r"\1***@", str(text).strip())
    if len(cleaned) > limit:
        cleaned = cleaned[: max(0, limit - 3)] + "..."
    return cleaned


@dataclass
class UpdateResult:
    """Outcome of a :func:`check_and_update` attempt.

    ``status`` is one of:
    ``"updated"``, ``"up_to_date"``, ``"disabled"``, ``"not_git"``,
    ``"head_unknown"``, ``"fetch_failed"``, ``"pull_failed"``, ``"error"``.
    """

    status: str
    detail: str = ""
    local_head: Optional[str] = None
    remote_head: Optional[str] = None

    def __bool__(self) -> bool:
        # Backwards compatibility: callers that only care whether HEAD
        # moved can keep treating the result as a bool.
        return self.status == "updated"


FAILURE_STATUSES = frozenset(
    {"not_git", "head_unknown", "fetch_failed", "pull_failed", "error"}
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Serializes git operations: the silent periodic check and the manual
# "Check for updates now" action can fire at (nearly) the same moment,
# and two concurrent git pulls would race the index.
_GIT_LOCK = threading.Lock()


def _run_git(*args: str) -> subprocess.CompletedProcess[str]:
    """Run a git command and return the result.

    ``capture_output=True`` redirects stdout/stderr to pipes so
    git's own console output never flashes in our window.  On
    Windows we additionally pass ``CREATE_NO_WINDOW`` so the
    CreateProcess call inside Python does not allocate a console
    window for ``git.exe`` -- some versions of git briefly pop a
    cmd-shaped window on startup if the parent has no console,
    which is the case when SRS is launched via ``pythonw.exe``.
    """
    kwargs: dict = dict(
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if sys.platform == "win32":
        # On Windows ``subprocess.CREATE_NO_WINDOW`` is 0x08000000.
        # Guard with a getattr so non-Windows or older Python still
        # work.
        kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NO_WINDOW", 0
        )
    return subprocess.run(
        ["git"] + list(args),
        **kwargs,
    )


def _get_current_branch() -> str | None:
    """Return the current branch name, or None if not in a git repo."""
    result = _run_git("rev-parse", "--abbrev-ref", "HEAD")
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _get_local_head() -> str | None:
    """Return the current local HEAD commit hash."""
    result = _run_git("rev-parse", "HEAD")
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _get_remote_head(branch: str) -> str | None:
    """Return the remote HEAD commit hash for the given branch."""
    result = _run_git("ls-remote", "origin", f"refs/heads/{branch}")
    if result.returncode != 0:
        return None
    parts = result.stdout.strip().split()
    if not parts:
        return None
    return parts[0]


def current_head_short(length: int = 8) -> str:
    """Short hash of the local HEAD, or ``""`` outside a git repo.

    Used by the tray to label "Restart to apply update (<sha>)" after a
    silent pull.
    """
    head = _get_local_head()
    return head[:length] if head else ""


def current_build_identity() -> tuple[str, str]:
    """Return ``(stable_identity, short_label)`` for the running code.

    ``stable_identity`` changes whenever the running code changes, so the
    app can record the moment an update actually became active (first launch
    of the new build). Git checkouts use the full HEAD hash; installed builds
    without ``.git`` use the app version plus the source mtime. Never raises.
    """
    try:
        head = _get_local_head()
    except Exception:
        head = None
    if head:
        return f"git:{head}", head[:8]
    try:
        from src import __version__ as version
    except Exception:
        version = "unknown"
    newest = 0.0
    try:
        candidates = list((PROJECT_ROOT / "src").rglob("*.py"))
        candidates += [
            PROJECT_ROOT / "launch.pyw",
            PROJECT_ROOT / "run.py",
        ]
        for candidate in candidates:
            try:
                newest = max(newest, candidate.stat().st_mtime)
            except OSError:
                continue
    except OSError:
        pass
    if newest <= 0:
        try:
            newest = Path(sys.executable).stat().st_mtime
        except OSError:
            newest = 0.0
    return f"install:{version}:{int(newest)}", f"v{version}"


def check_and_update(enabled: bool, force_check: bool = False) -> UpdateResult:
    """Check GitHub and pull latest if autoupdate is enabled.

    Serialized against other callers (silent worker + manual check).

    Args:
        enabled: Whether autoupdate is enabled in user prefs.
        force_check: When True, always perform the check (and pull if
            updates are available), regardless of the ``enabled`` flag.
            Used by the "Check for updates now" tray menu item so users
            can opt into a manual pull even when auto-update is off.

    Returns:
        An :class:`UpdateResult`. It is truthy (``bool(result) is True``)
        only when a ``git pull`` actually moved HEAD (``status ==
        "updated"``).
    """
    with _GIT_LOCK:
        return _check_and_update_locked(enabled=enabled, force_check=force_check)


def _check_and_update_locked(
    enabled: bool, force_check: bool = False
) -> UpdateResult:
    """Body of :func:`check_and_update` (caller holds ``_GIT_LOCK``)."""
    if not enabled and not force_check:
        logger.debug("Autoupdate is disabled, skipping.")
        return UpdateResult(
            status="disabled", detail="Automatic updates are disabled."
        )

    if force_check and not enabled:
        logger.info("Manual update check requested (autoupdate off).")
    else:
        logger.info("Autoupdate is enabled, checking for updates...")

    try:
        # Check if we're in a git repo
        branch = _get_current_branch()
        if branch is None:
            logger.warning("Not a git repository, cannot auto-update.")
            return UpdateResult(
                status="not_git",
                detail="Not a git repository, cannot auto-update.",
            )

        # Get local and remote HEAD
        local_head = _get_local_head()
        remote_head = _get_remote_head(branch)

        if local_head is None or remote_head is None:
            logger.warning(
                "Could not determine local or remote HEAD, skipping update."
            )
            return UpdateResult(
                status="head_unknown",
                detail="Could not determine local or remote HEAD.",
                local_head=local_head,
                remote_head=remote_head,
            )

        if local_head == remote_head:
            logger.info("Already up to date (%s).", local_head[:8])
            return UpdateResult(
                status="up_to_date",
                detail="No new commits on the remote branch.",
                local_head=local_head,
                remote_head=remote_head,
            )

        logger.info(
            "Update available: local=%s, remote=%s. Pulling...",
            local_head[:8],
            remote_head[:8],
        )

        # Fetch and pull
        fetch_result = _run_git("fetch", "origin")
        if fetch_result.returncode != 0:
            detail = redact_detail(fetch_result.stderr or fetch_result.stdout)
            logger.warning("git fetch failed: %s", detail)
            return UpdateResult(
                status="fetch_failed",
                detail=detail or "git fetch failed.",
                local_head=local_head,
                remote_head=remote_head,
            )

        pull_result = _run_git("pull", "--ff-only", "origin", branch)
        if pull_result.returncode != 0:
            detail = redact_detail(pull_result.stderr or pull_result.stdout)
            logger.warning(
                "git pull --ff-only failed (may have local changes): %s",
                detail,
            )
            return UpdateResult(
                status="pull_failed",
                detail=detail or "git pull --ff-only failed.",
                local_head=local_head,
                remote_head=remote_head,
            )

        logger.info("Updated successfully: %s", pull_result.stdout.strip())

        # Inform user that restart may be needed
        logger.info(
            "Code updated. A restart may be required for changes to take effect."
        )
        return UpdateResult(
            status="updated",
            detail="New code was pulled.",
            local_head=local_head,
            remote_head=remote_head,
        )
    except subprocess.TimeoutExpired as exc:
        detail = redact_detail(f"git timed out: {exc}")
        logger.warning("Autoupdate check timed out: %s", detail)
        return UpdateResult(status="error", detail=detail)
    except FileNotFoundError as exc:
        detail = redact_detail(f"git executable not found: {exc}")
        logger.warning("Autoupdate failed: %s", detail)
        return UpdateResult(status="error", detail=detail)
    except OSError as exc:
        detail = redact_detail(f"{type(exc).__name__}: {exc}")
        logger.warning("Autoupdate failed: %s", detail)
        return UpdateResult(status="error", detail=detail)
    except Exception as exc:  # pragma: no cover - defensive
        detail = redact_detail(f"{type(exc).__name__}: {exc}")
        logger.warning("Autoupdate failed unexpectedly: %s", detail)
        return UpdateResult(status="error", detail=detail)
