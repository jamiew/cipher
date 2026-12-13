"""Notes on drum hits and stabs: named only when the pitch is steady."""

from __future__ import annotations

import numpy as np
import pytest

import digitakt
import notes

SR = notes.SR


def _tone(hz, seconds=0.4, glide=1.0):
    t = np.arange(int(seconds * SR)) / SR
    f = hz * glide ** (t / seconds)  # glide: how far the pitch has moved by the end
    phase = 2 * np.pi * np.cumsum(f) / SR
    y = sum(np.sin(k * phase) / k for k in range(1, 5)) * np.exp(-t * 4)
    return (0.3 * y).astype(np.float32)


@pytest.mark.parametrize("hz, name", [(55.0, "A1"), (261.63, "C4"), (98.0, "G2")])
def test_a_steady_tone_gets_its_note_and_octave(hz, name):
    assert (notes.note_of(_tone(hz), SR) or {}).get("note") == name


def test_noise_and_a_pitch_slide_get_no_note():
    rng = np.random.default_rng(1)
    assert notes.note_of((0.3 * rng.standard_normal(SR // 3)).astype(np.float32), SR) is None
    assert notes.note_of(_tone(110.0, glide=2.0), SR) is None  # slides up an octave


def test_a_long_one_shot_still_gets_a_note():
    assert notes.wants_note({"mode": "oneshot", "stem": "drums", "dur_sec": 3.0})


@pytest.mark.parametrize("trimmed, expected", [(1.0, True), (1.001, False), (0.0, False)])
def test_the_trim_decides_whether_a_phrase_is_a_stab(trimmed, expected):
    assert notes.wants_note({"mode": "phrase", "dur_sec": 3.0}, trimmed) is expected


def test_only_hits_and_short_stabs_are_named():
    assert notes.wants_note({"mode": "oneshot", "stem": "drums", "dur_sec": 0.2})
    assert notes.wants_note({"mode": "phrase", "stem": "bass", "dur_sec": 0.6})
    assert not notes.wants_note({"mode": "phrase", "stem": "bass", "dur_sec": 4.0})
    stab = {"mode": "phrase", "stem": "bass", "dur_sec": 0.6, "note": {"note": "A1"}}
    assert digitakt.label(stab, None) == "bass stab A1"
    # a drum loop trimmed down to one hit is a hit
    assert digitakt.label({"mode": "loop", "stem": "drums", "dur_sec": 0.3}, None) == "drum hit"
