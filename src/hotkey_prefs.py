"""Dynamic hotkey binding list: persistence, migration and validation helpers.

Storage file: ``.selected_hotkeys`` next to the other ``.selected_*`` files,
JSON encoded as::

    {"version": 1, "toggles": ["ctrl+alt+f9", "f13"], "ptt": "ctrl+space"}

Legacy single-slot files (``.selected_hotkey1``, ``.selected_hotkey2``,
``.selected_hotkey3``, ``.selected_hotkey_ptt``) are still read when the new
file does not exist, using existence-aware semantics: an existing empty file
means "cleared by the user", an absent file falls back to the config default
for that slot. Saving through the new format removes the legacy files so they
cannot resurrect stale bindings.

This module is pure (no Tk, no I/O besides the explicit ``project_root``
argument) so migration and validation can be unit tested without a UI.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src import hotkey as hotkey_mod

logger = logging.getLogger(__name__)

STORAGE_VERSION = 1
MAX_TOGGLES = 12
DEFAULT_PRIMARY = "ctrl+alt+f9"

NEW_FILENAME = ".selected_hotkeys"

# key -> legacy filename; order matters for migration slot semantics.
LEGACY_FILENAMES: Dict[str, str] = {
    "hotkey1": ".selected_hotkey1",
    "hotkey2": ".selected_hotkey2",
    "hotkey3": ".selected_hotkey3",
    "ptt": ".selected_hotkey_ptt",
}
LEGACY_SLOT_ORDER = ("hotkey1", "hotkey2", "hotkey3", "ptt")

Entries = Tuple[List[str], Optional[str]]
Validator = Callable[[str], Optional[str]]


def _log(
    log: Optional[logging.Logger], level: int, msg: str, *args: Any, **kwargs: Any
) -> None:
    if log is not None:
        log.log(level, msg, *args, **kwargs)


def normalize_combo(combo: Any) -> str:
    """Normalize a combo string the same way registration does."""
    return "+".join(
        hotkey_mod._normalize_token(part)
        for part in str(combo or "").split("+")
        if part.strip()
    )


def is_bare_altgr(combo: Any) -> bool:
    text = str(combo or "").strip()
    if not text:
        return False
    return hotkey_mod._normalize_token(text) == hotkey_mod._ALTGR_CANONICAL


def _clean_combo(combo: Any) -> str:
    if combo is None:
        return ""
    return str(combo).strip()


def _field(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def default_slots(config_hotkey: Any = None) -> Tuple[str, str, str, Optional[str]]:
    """Raw config defaults per legacy slot: (combo, combo2, combo3, ptt)."""
    combo = _clean_combo(_field(config_hotkey, "combo"))
    combo2 = _clean_combo(_field(config_hotkey, "combo2"))
    combo3 = _clean_combo(_field(config_hotkey, "combo3"))
    ptt = _clean_combo(_field(config_hotkey, "ptt_combo")) or None
    return combo, combo2, combo3, ptt


def defaults_from_config(config_hotkey: Any = None) -> Entries:
    """Config defaults as (toggles, ptt), dropping empty slots."""
    combo, combo2, combo3, ptt = default_slots(config_hotkey)
    toggles = [c for c in (combo, combo2, combo3) if c]
    return toggles, ptt


def _pick_default_primary(
    defaults: Sequence[str], validate: Validator
) -> str:
    candidates: List[str] = []
    for cand in list(defaults or []) + [DEFAULT_PRIMARY, "ctrl+alt+f9"]:
        cleaned = _clean_combo(cand)
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)
    for cand in candidates:
        try:
            if validate(cand) is None:
                return cand
        except Exception:
            continue
    return candidates[0] if candidates else DEFAULT_PRIMARY


def add_toggle(
    toggles: Sequence[Any],
    value: Any = "",
    *,
    max_toggles: int = MAX_TOGGLES,
) -> Tuple[bool, List[str]]:
    """Pure helper for the dialog's "Add Hotkey" action.

    Returns ``(added, new_list)``. Never exceeds ``max_toggles`` and never
    mutates the caller's sequence.
    """
    items = [_clean_combo(t) for t in (toggles or [])]
    if len(items) >= max_toggles:
        return False, items
    items.append(_clean_combo(value))
    return True, items


def remove_toggle(toggles: Sequence[Any], index: int) -> Tuple[bool, List[str]]:
    """Pure helper for a row's "Remove" action.

    The primary (index 0) can never be removed and the list never becomes
    empty. Returns ``(removed, new_list)``.
    """
    items = [_clean_combo(t) for t in (toggles or [])]
    try:
        idx = int(index)
    except (TypeError, ValueError):
        return False, items
    if idx <= 0 or idx >= len(items):
        return False, items
    del items[idx]
    return True, items


def validate_entries(
    toggles: Sequence[Any],
    ptt: Any = None,
    *,
    defaults: Optional[Sequence[str]] = None,
    validate: Optional[Validator] = None,
    log: Optional[logging.Logger] = logger,
) -> Entries:
    """Validate and repair raw toggle/PTT entries.

    Rules (in order, preserving order):
    * empty optional entries are dropped;
    * the first entry is primary: if missing or unusable on this layout it is
      replaced by a valid default (logged);
    * invalid optional entries are dropped (logged);
    * normalized duplicates are dropped across toggles (logged);
    * list length is capped at ``MAX_TOGGLES``;
    * PTT is dropped when invalid, bare ``alt_gr``, or colliding with a
      toggle (logged); at least one toggle always remains.
    """
    check = validate or hotkey_mod.validate_hotkey_combo
    default_list = [_clean_combo(d) for d in (defaults or []) if _clean_combo(d)]

    raw = [_clean_combo(t) for t in (toggles or [])]
    primary_raw = raw[0] if raw else ""
    optional_raw = raw[1:] if len(raw) > 1 else []

    primary = ""
    if primary_raw:
        try:
            primary_err = check(primary_raw)
        except Exception as exc:  # defensive: validator should not raise
            primary_err = str(exc)
        if primary_err is None:
            primary = primary_raw
        else:
            _log(
                log,
                logging.WARNING,
                "Primary hotkey %r is not usable (%s); replacing with default",
                primary_raw,
                primary_err,
            )
    if not primary:
        primary = _pick_default_primary(default_list, check)
        _log(
            log,
            logging.INFO,
            "Using default primary hotkey %r",
            primary,
        )

    result: List[str] = [primary]
    seen = {normalize_combo(primary)}
    for item in optional_raw:
        if not item:
            continue
        if len(result) >= MAX_TOGGLES:
            _log(
                log,
                logging.WARNING,
                "Dropping hotkey %r: maximum of %d toggles reached",
                item,
                MAX_TOGGLES,
            )
            continue
        try:
            err = check(item)
        except Exception as exc:
            err = str(exc)
        if err is not None:
            _log(
                log,
                logging.WARNING,
                "Dropping invalid optional hotkey %r: %s",
                item,
                err,
            )
            continue
        norm = normalize_combo(item)
        if norm in seen:
            _log(
                log,
                logging.WARNING,
                "Dropping duplicate hotkey %r",
                item,
            )
            continue
        seen.add(norm)
        result.append(item)

    ptt_clean = _clean_combo(ptt)
    ptt_result: Optional[str] = None
    if ptt_clean:
        if is_bare_altgr(ptt_clean):
            _log(
                log,
                logging.WARNING,
                "Dropping PTT hotkey %r: bare alt gr is tap-detected",
                ptt_clean,
            )
        else:
            try:
                ptt_err = check(ptt_clean)
            except Exception as exc:
                ptt_err = str(exc)
            if ptt_err is not None:
                _log(
                    log,
                    logging.WARNING,
                    "Dropping invalid PTT hotkey %r: %s",
                    ptt_clean,
                    ptt_err,
                )
            elif normalize_combo(ptt_clean) in seen:
                _log(
                    log,
                    logging.WARNING,
                    "Dropping PTT hotkey %r: identical to a toggle hotkey",
                    ptt_clean,
                )
            else:
                ptt_result = ptt_clean

    return result, ptt_result


def validate_bindings(
    toggles: Sequence[Any],
    ptt: Any = None,
    *,
    validate: Optional[Validator] = None,
) -> Optional[str]:
    """Validate EDITED dialog rows. Returns an error message or None.

    Unlike :func:`validate_entries` this never repairs silently: every
    problem is surfaced to the dialog. Empty optional toggles are treated as
    unset; the primary (first) toggle cannot be empty. Duplicate detection
    compares the new values only, so swapping two rows is allowed.
    """
    check = validate or hotkey_mod.validate_hotkey_combo

    raw_toggles = [_clean_combo(t) for t in (toggles or [])]
    primary = raw_toggles[0] if raw_toggles else ""
    if not primary:
        return "Hotkey 1 is the primary toggle and cannot be empty."
    try:
        err = check(primary)
    except Exception as exc:
        err = str(exc)
    if err is not None:
        return err

    seen: Dict[str, str] = {normalize_combo(primary): "Hotkey 1 (toggle)"}
    for index, item in enumerate(raw_toggles[1:], start=2):
        if not item:
            continue
        try:
            err = check(item)
        except Exception as exc:
            err = str(exc)
        if err is not None:
            return err
        norm = normalize_combo(item)
        label = f"Hotkey {index} (toggle)"
        if norm in seen:
            return f"'{item}' duplicates {seen[norm]}."
        seen[norm] = label

    ptt_clean = _clean_combo(ptt)
    if ptt_clean:
        if is_bare_altgr(ptt_clean):
            return "Push-to-Talk cannot be bare AltGr; pick a chord instead."
        try:
            err = check(ptt_clean)
        except Exception as exc:
            err = str(exc)
        if err is not None:
            return err
        norm = normalize_combo(ptt_clean)
        if norm in seen:
            return f"'{ptt_clean}' duplicates {seen[norm]}."
    return None


def encode_entries(toggles: Sequence[Any], ptt: Any = None) -> str:
    """Serialize entries to the JSON stored in ``.selected_hotkeys``."""
    clean_toggles = [_clean_combo(t) for t in (toggles or []) if _clean_combo(t)]
    clean_ptt = _clean_combo(ptt) or None
    data = {
        "version": STORAGE_VERSION,
        "toggles": clean_toggles,
        "ptt": clean_ptt,
    }
    return json.dumps(data, ensure_ascii=False, indent=2)


def decode_entries(text: str) -> Optional[Entries]:
    """Parse stored JSON. Returns None when the payload is corrupt."""
    try:
        data = json.loads(str(text))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    version = data.get("version", STORAGE_VERSION)
    if version != STORAGE_VERSION:
        return None
    toggles_raw = data.get("toggles")
    if not isinstance(toggles_raw, list):
        return None
    toggles = [
        str(item).strip()
        for item in toggles_raw
        if isinstance(item, str) and str(item).strip()
    ]
    ptt_raw = data.get("ptt")
    if ptt_raw is None:
        ptt: Optional[str] = None
    elif isinstance(ptt_raw, str):
        ptt = ptt_raw.strip() or None
    else:
        return None
    return toggles, ptt


def _read_file(path: Path, log: Optional[logging.Logger]) -> Optional[str]:
    """Read a persisted file; None when absent or unreadable."""
    try:
        if not path.exists():
            return None
        return path.read_text(encoding="utf-8").strip()
    except Exception:
        _log(log, logging.WARNING, "Could not read %s", path, exc_info=True)
        return None


def load_entries(
    project_root: Any,
    config_hotkey: Any = None,
    *,
    defaults: Optional[Entries] = None,
    validate: Optional[Validator] = None,
    log: Optional[logging.Logger] = logger,
) -> Entries:
    """Load hotkey entries with explicit migration precedence.

    1. ``.selected_hotkeys`` exists and parses as valid JSON -> use it
       (validated/repaired). Corrupt content is logged and falls through.
    2. Any legacy ``.selected_hotkey*`` file exists -> build the three toggle
       slots + PTT with existence-aware semantics (existing empty file =
       cleared, absent file = config default for that slot).
    3. Otherwise -> config defaults (validated/repaired).
    """
    root = Path(project_root)
    check = validate or hotkey_mod.validate_hotkey_combo

    if config_hotkey is not None:
        slot_defaults = default_slots(config_hotkey)
        default_toggles, default_ptt = defaults_from_config(config_hotkey)
    elif defaults is not None:
        default_toggles = [_clean_combo(t) for t in (defaults[0] or []) if _clean_combo(t)]
        default_ptt = _clean_combo(defaults[1]) or None
        slot_defaults = (
            default_toggles[0] if default_toggles else "",
            default_toggles[1] if len(default_toggles) > 1 else "",
            default_toggles[2] if len(default_toggles) > 2 else "",
            default_ptt,
        )
    else:
        default_toggles, default_ptt = [], None
        slot_defaults = ("", "", "", None)

    new_path = root / NEW_FILENAME
    if new_path.exists():
        text = _read_file(new_path, log)
        parsed = decode_entries(text) if text is not None else None
        if parsed is not None:
            toggles, ptt = parsed
            return validate_entries(
                toggles,
                ptt,
                defaults=default_toggles,
                validate=check,
                log=log,
            )
        _log(
            log,
            logging.WARNING,
            "Hotkey preferences file %s is corrupt; falling back to legacy/defaults",
            new_path,
        )

    legacy_paths = {
        key: root / filename for key, filename in LEGACY_FILENAMES.items()
    }
    if any(path.exists() for path in legacy_paths.values()):
        def _slot(key: str, default: Optional[str]) -> str:
            path = legacy_paths[key]
            if path.exists():
                value = _read_file(path, log)
                # Existing but unreadable is treated as cleared, never as
                # the default (which could resurrect an old binding).
                return (value or "") if value is not None else ""
            return _clean_combo(default)

        combo1 = _slot("hotkey1", slot_defaults[0])
        combo2 = _slot("hotkey2", slot_defaults[1])
        combo3 = _slot("hotkey3", slot_defaults[2])
        ptt_raw = _slot("ptt", slot_defaults[3] or "")
        return validate_entries(
            [combo1, combo2, combo3],
            ptt_raw or None,
            defaults=default_toggles,
            validate=check,
            log=log,
        )

    return validate_entries(
        default_toggles,
        default_ptt,
        defaults=default_toggles,
        validate=check,
        log=log,
    )


def delete_legacy_files(
    project_root: Any, *, log: Optional[logging.Logger] = logger
) -> List[str]:
    """Remove legacy hotkey files after a successful new-format save.

    Returns the names of files that were removed.
    """
    root = Path(project_root)
    removed: List[str] = []
    for key in LEGACY_SLOT_ORDER:
        filename = LEGACY_FILENAMES[key]
        path = root / filename
        try:
            if path.exists():
                path.unlink()
                removed.append(filename)
        except Exception:
            _log(log, logging.WARNING, "Could not remove legacy hotkey file %s", path)
    if removed:
        _log(log, logging.INFO, "Removed legacy hotkey preference files: %s", removed)
    return removed
