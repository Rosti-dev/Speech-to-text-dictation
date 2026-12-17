"""Config coercion for the experimental parakeet_speakers section."""

from __future__ import annotations

import textwrap

from src.config import load_config


def _config(tmp_path, body: str):
    path = tmp_path / "config.yaml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return load_config(str(path))


def test_invalid_min_seconds_falls_back_and_string_bool_is_parsed(tmp_path):
    cfg = _config(
        tmp_path,
        """
        model:
          active: parakeet_speakers
          parakeet_speakers:
            min_seconds: "not-a-number"
            include_timestamps: "false"
        """,
    )

    section = cfg.model.parakeet_speakers
    assert section.min_seconds == 60.0
    assert section.include_timestamps is False


def test_numeric_strings_are_coerced(tmp_path):
    cfg = _config(
        tmp_path,
        """
        model:
          active: parakeet_speakers
          parakeet_speakers:
            min_seconds: "90.5"
            include_timestamps: "true"
        """,
    )

    section = cfg.model.parakeet_speakers
    assert section.min_seconds == 90.5
    assert section.include_timestamps is True


def test_negative_min_seconds_is_clamped(tmp_path):
    cfg = _config(
        tmp_path,
        """
        model:
          active: parakeet_speakers
          parakeet_speakers:
            min_seconds: -5
        """,
    )

    assert cfg.model.parakeet_speakers.min_seconds == 0.0
