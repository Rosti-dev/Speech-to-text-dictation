"""Timeout budgets for long audio uploads (client <-> host).

Why this module exists
----------------------
A dropped recording can be hours long.  The host transcribes it in
30-minute windows, so three hours of audio needs several minutes of GPU
time -- measured on this machine: 3 h of audio produced six 30-minute
segments and the job needed 398 s in total (27x realtime).

The HTTP request that waits for that result used to give up after a
fixed 25 s (``ASR_DEDUPE_WAIT_SECONDS``).  The client then saw a
retryable 503, re-uploaded the whole file (345 MB for three hours),
the host started the work again, and after the client's second attempt
it reported "Transcription failed (see log)" -- while the host was
still busy transcribing a transcript nobody was waiting for any more.
The finished transcript was simply lost.

The host's wait budget and the client's socket timeout are therefore
derived from the same numbers here, so the two sides cannot drift
apart: the client always outlasts the host.

Short audio (dictation, streaming chunks) keeps the old behaviour
exactly -- the streaming worker must not be blocked for minutes.
"""

from __future__ import annotations

# Base HTTP wait for an accepted /asr job.  Unchanged for short audio.
BASE_WAIT_SECONDS = 25.0

# Assume the host manages 15x realtime.  Measured 27x on this machine
# (RTX 2070 SUPER, parakeet v3, 30-minute windows: 10 786 s of audio in
# 398 s); 15x leaves room for a slower or degraded host.
REALTIME_DIVISOR = 15.0

# Ceiling for one wait, so a huge recording cannot pin a request
# forever: six hours of audio at 15x is ~24 minutes.
MAX_WAIT_SECONDS = 1200.0

# The client must outlast the host's wait by the upload time plus a
# margin, otherwise it aborts while the host is still working.
CLIENT_MARGIN_SECONDS = 120.0
MAX_CLIENT_TIMEOUT_SECONDS = 1800.0

# Audio at or below this length keeps the previous, short-audio budget.
LONG_AUDIO_SECONDS = 120.0


def host_wait_seconds(
    duration: float, base_seconds: float = BASE_WAIT_SECONDS
) -> float:
    """How long the host's HTTP request waits for its own ASR job.

    ``duration`` is the decoded audio length in seconds; ``0`` (unknown
    yet) keeps the base budget.  ``base_seconds`` is the host's
    configured base wait, so the budget grows relative to it instead of
    replacing it.
    """
    base = float(base_seconds)
    if duration <= LONG_AUDIO_SECONDS:
        return base
    return min(
        MAX_WAIT_SECONDS,
        base + float(duration) / REALTIME_DIVISOR,
    )


def client_timeout_seconds(duration: float, base_timeout: float) -> float:
    """The client's socket timeout for one /asr call.

    Short audio keeps the previous formula, which bounds a black-holed
    connection to 45-120 s so the streaming finalizer is not stuck
    behind a dead socket.  Long uploads get a budget that outlasts the
    host's wait, so the transcript is not thrown away.
    """
    base = min(float(base_timeout), max(45.0, float(duration) * 2.0 + 10.0))
    if duration <= LONG_AUDIO_SECONDS:
        return base
    return min(
        MAX_CLIENT_TIMEOUT_SECONDS,
        max(base, host_wait_seconds(duration) + CLIENT_MARGIN_SECONDS),
    )


__all__ = [
    "BASE_WAIT_SECONDS",
    "CLIENT_MARGIN_SECONDS",
    "LONG_AUDIO_SECONDS",
    "MAX_CLIENT_TIMEOUT_SECONDS",
    "MAX_WAIT_SECONDS",
    "REALTIME_DIVISOR",
    "client_timeout_seconds",
    "host_wait_seconds",
]
