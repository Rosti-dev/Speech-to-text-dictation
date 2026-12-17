"""Pure alignment/formatting tests for speaker-labelled transcripts."""

from __future__ import annotations

from src.diarize import format_speaker_transcript, parse_diarization_lines


def test_parse_lines_ignores_malformed_and_sorts():
    turns = parse_diarization_lines(
        [
            "0.160 3.040 speaker_0",
            "not a line",
            "3.200 6.640 speaker_1",
            "5.0 4.0 speaker_2",
            "",
        ]
    )
    assert turns == [
        (0.16, 3.04, "speaker_0"),
        (3.2, 6.64, "speaker_1"),
        (4.0, 5.0, "speaker_2"),
    ]


def test_format_groups_words_by_speaker_with_timestamps():
    words = [
        {"word": "Hello", "start": 0.0, "end": 0.5},
        {"word": "there", "start": 0.5, "end": 1.0},
        {"word": "General", "start": 2.0, "end": 2.5},
        {"word": "Kenobi", "start": 2.5, "end": 3.0},
    ]
    turns = [(0.0, 1.2, "speaker_0"), (1.8, 3.2, "speaker_1")]

    text = format_speaker_transcript(words, turns, include_timestamps=True)

    assert text.splitlines() == [
        "Speaker 1 [00:00.000 - 00:01.000]: Hello there",
        "Speaker 2 [00:02.000 - 00:03.000]: General Kenobi",
    ]


def test_format_can_omit_timestamps():
    words = [
        {"word": "Hello", "start": 0.0, "end": 0.5},
        {"word": "there", "start": 0.5, "end": 1.0},
    ]
    turns = [(0.0, 1.5, "speaker_0")]

    text = format_speaker_transcript(words, turns, include_timestamps=False)

    assert text == "Speaker 1: Hello there"


def test_no_turns_returns_plain_text():
    words = [
        {"word": "Hello", "start": 0.0, "end": 0.5},
        {"word": "there", "start": 0.5, "end": 1.0},
    ]
    assert format_speaker_transcript(words, []) == "Hello there"


def test_word_without_overlap_uses_nearest_turn():
    words = [{"word": "Hi", "start": 5.0, "end": 5.5}]
    turns = [(0.0, 1.0, "speaker_0"), (6.0, 7.0, "speaker_1")]

    text = format_speaker_transcript(words, turns, include_timestamps=False)

    assert text == "Speaker 2: Hi"
