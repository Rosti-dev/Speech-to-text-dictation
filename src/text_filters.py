"""Text post-processing for transcription output.

A small, pure-Python pipeline that runs *after* the model returns text
and *before* the text is pasted into the active app or appended to
history. All filters here must be idempotent and cheap; they run on
every transcription result, batch and streaming alike.

Adding a new filter
-------------------
1. Add a public function ``filter_<name>(text, enabled)`` to this module.
2. Call it from :func:`apply_text_filters` below. The wrapper checks
   the ``enabled`` flag for you, so a filter never has to guard against
   being called when the user has it disabled.
3. Add a unit test in ``tests/test_text_filters.py``.
"""

from __future__ import annotations

import re
from typing import Iterable, List, Optional


# ---------------------------------------------------------------------------
# Individual filters
# ---------------------------------------------------------------------------


_FILLER_WORDS_RE = re.compile(
    # NOTE: bare "er" is deliberately NOT matched -- it is the German
    # pronoun "he" ("Er wollte nach Hause gehen") and must never be
    # stripped. Only "erm"/"err..." (hesitation sounds) are removed.
    #
    # Bare "um" is ALSO deliberately NOT matched: it is the German word
    # "um" ("um 8 Uhr", "um zu gehen", "um die Ecke") and protecting it
    # matters more than removing the English hesitation. Only the
    # unambiguous doubled-m spellings "umm"/"ummm" are removed.
    # German "äh"/"ähm" are matched alongside the English sounds.
    r"(?<![\w-])\b(?:uh+m*|umm+|erm|err+m*|ah+|äh+m*|h[m]+)"
    r"(?:\s*[.,!?;:]{1,4})?(?:\s|\Z)",
    re.IGNORECASE,
)


def filter_filler_words(text: str, enabled: bool) -> str:
    """Remove standalone thinking-sound tokens from text.

    Covers the common ASR fillers ``uh`` / ``erm`` / ``ah`` / ``äh`` /
    ``hm`` and the doubled-m hesitation ``umm`` (and repeated variants
    such as ``uhh``, ``hmmm``, ``ummm``) in any case ("Uh", "UH", ...).
    Only *standalone* occurrences are removed: words that merely
    contain those letters (e.g. "huh", "yuh-uh", "buh-bye", "album",
    "humble", "person", "there", "term", "aha") are left alone.

    German words that collide with English fillers are protected
    unconditionally (no language detection is involved): the bare
    pronoun ``er`` is never stripped ("Er wollte nach Hause gehen"),
    and bare ``um`` is never stripped either -- it is the everyday
    German preposition ("um 8 Uhr", "um zu gehen", "um die Ecke").
    Only unambiguous hesitation spellings such as ``umm``/``ummm``
    are removed. Trailing punctuation and the whitespace following the
    filler are dropped so the next word ends up flush against the
    previous one (no double-spaces, no orphan spaces).

    Args:
        text: Raw transcription text.
        enabled: When False, ``text`` is returned unchanged.
    """
    if not enabled or not text:
        return text
    # Two-stage strip:
    #   1. Replace the filler + glue punctuation + ONE trailing
    #      whitespace with empty. If the filler was at end-of-text
    #      there is no trailing whitespace to consume -- the ``\Z``
    #      alt path covers that.
    out = _FILLER_WORDS_RE.sub("", text)
    # 2. Collapse any double-space or single-trailing-space artifacts
    #    left behind by the strip. We deliberately do NOT touch newlines
    #    so paragraph structure is preserved: "\n\n" stays "\n\n".
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"[ \t]+$", "", out)
    return out


# ---------------------------------------------------------------------------
# Chunk joining (streaming paste + history)
# ---------------------------------------------------------------------------


# Closing punctuation glues to the previous token: no space BEFORE these
# when a new chunk starts with one ("hello" + ", world" -> "hello, world",
# never "hello , world"). Plain ASCII quotes are deliberately absent:
# `"`/`'` can open or close, so spacing them is the readable default.
_NO_SPACE_BEFORE = frozenset(".,!?;:%)]}’”»…›")

# Opening brackets/quotes glue the next token to themselves: no space
# AFTER these when the previous chunk ends with one ("(test" + "weiter"
# -> "(test weiter", never "(testweiter"). German opening „ included;
# German closing " (U+201C) is intentionally absent (see above).
_NO_SPACE_AFTER = frozenset("([{‘„¿¡«")


def chunk_separator(prior_text: str, new_text: str) -> str:
    """Return ``""`` or ``" "`` to join two transcript fragments.

    Streaming transcription pastes chunk-by-chunk, so naive
    ``f" {text}"`` prefixes put spaces on the wrong side of
    punctuation (``"word ,next"``), while no separator glues words
    (``"word1word2"``). The separator depends only on the boundary
    characters: the last char of what is already there and the first
    char of the new fragment. Either side empty means "start of
    text" and yields no separator.
    """
    if not prior_text or not new_text:
        return ""
    if new_text[0] in _NO_SPACE_BEFORE:
        return ""
    if prior_text[-1] in _NO_SPACE_AFTER:
        return ""
    return " "


def join_transcript_chunks(parts) -> str:
    """Join chunk texts the way they should have been pasted.

    Single source of truth for history entries so stored history can
    never disagree with what the incremental paste produced.
    """
    out = ""
    for part in parts or []:
        part = (part or "").strip()
        if not part:
            continue
        out += chunk_separator(out, part) + part
    return out


# Backward-compatible alias: the filter used to handle only "uh"; it now
# covers the full set of thinking sounds, so the old name points at the
# expanded implementation.
filter_filler_uh = filter_filler_words


# ---------------------------------------------------------------------------
# Pipeline entry point
# ---------------------------------------------------------------------------

# Each entry is (filter_fn, pref_attr_name, human_label). The wrapper
# looks up the flag in user_prefs via the pref_attr_name and calls the
# filter only when enabled. Keeping the registry explicit means new
# filters drop in without touching the call sites in main.py.
_FILTER_REGISTRY: List[tuple] = [
    # (callable, user_prefs_attr, label)
    (
        filter_filler_words,
        "filter_filler_uh",
        # NOTE: the label is also the key ``apply_text_filters`` matches
        # on, and it must describe the REAL match set: bare "um" and
        # "er" are never stripped (German words), only doubled-m "umm".
        "Filter thinking sounds (uh/umm/erm/ah/äh/hmm)",
    ),
]


def label_for_pref(pref_attr: str) -> Optional[str]:
    """Return the registry label of the filter enabled by ``pref_attr``.

    ``user_prefs`` stores a boolean per filter (e.g.
    ``filter_filler_uh``); the label string is only the key
    :func:`apply_text_filters` matches on. Callers that enable filters
    from prefs use this lookup so the label text lives in exactly one
    place (changing it cannot silently stop filtering).
    """
    for _fn, attr, label in _FILTER_REGISTRY:
        if attr == pref_attr:
            return label
    return None


def apply_text_filters(
    text: str,
    enabled_filters: Optional[Iterable[str]] = None,
) -> str:
    """Run the configured filters in order, returning the cleaned text.

    Args:
        text: Raw transcription text.
        enabled_filters: An iterable of filter labels that should run.
            ``None`` and an empty iterable both mean "no filters
            enabled" -- the text is returned unchanged. Each label is
            the third tuple element in :data:`_FILTER_REGISTRY`. The
            caller is expected to derive this set from user_prefs; this
            module intentionally does not import user_prefs to keep the
            dependency graph one-way and the unit tests pure.
    """
    if not text:
        return text

    if not enabled_filters:
        return text

    active = set(enabled_filters)
    out = text
    for fn, _, label in _FILTER_REGISTRY:
        if label in active:
            out = fn(out, enabled=True)
    return out


def registered_filter_labels() -> List[str]:
    """Return the human-readable labels of every registered filter."""
    return [label for _, _, label in _FILTER_REGISTRY]


__all__ = [
    "apply_text_filters",
    "chunk_separator",
    "filter_filler_words",
    "filter_filler_uh",
    "join_transcript_chunks",
    "label_for_pref",
    "registered_filter_labels",
]