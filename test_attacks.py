"""Cuts land just before their attack: one-hits, and loops whose beat grid sits off the hits."""

from __future__ import annotations

import numpy as np
import pytest

import attacks
from chop import ChopCtx, write_on_grid


def test_a_hit_on_a_ringing_kit_is_cut_just_before_its_attack():
    sr = 44100
    rng = np.random.default_rng(5)
    y = (0.35 * rng.standard_normal(sr)).astype(np.float32)  # the kit still ringing
    attack = 0.5
    n = np.arange(int(0.2 * sr))
    hit = 1.5 * rng.standard_normal(len(n)) * np.minimum(1, n / (0.002 * sr)) * np.exp(-n / (0.05 * sr))
    y[int(attack * sr):int(attack * sr) + len(n)] += hit.astype(np.float32)
    for guess in (attack - 0.01, attack + 0.005):  # cut 10 ms early, or 5 ms into the hit
        assert abs(attacks.attack_start(y, sr, guess) - (attack - attacks.PREROLL_SEC)) < 0.0015


@pytest.mark.parametrize("grid_off", [0.008, -0.018])  # the bar line 8 ms after the hit, or 18 ms before it
def test_a_loop_starts_just_before_its_first_hit_and_keeps_its_bars(tmp_path, grid_off):
    sr, bar = 44100, 2.0
    rng = np.random.default_rng(1)
    y = (0.01 * rng.standard_normal(int(6 * sr))).astype(np.float32)
    n = np.arange(int(0.15 * sr))
    hit = (rng.standard_normal(len(n)) * np.minimum(1, n / (0.001 * sr)) * np.exp(-n / (0.03 * sr))).astype(np.float32)
    for k in range(3):  # a hit on every bar line
        s = int((1.0 + k * bar) * sr)
        y[s:s + len(n)] += hit
    downbeats = [1.0 + k * bar + grid_off for k in range(3)]
    ctx = ChopCtx(source_song="song", source_dir=str(tmp_path), downbeats=downbeats)

    e = write_on_grid(y, sr, downbeats[0], downbeats[1], tmp_path / "loop.wav", ctx=ctx, stem="drums")

    assert e is not None
    assert -0.006 <= e["start_sec"] - 1.0 <= 0.0      # a hair before the hit, never after it
    assert abs(e["dur_sec"] - bar) < 0.001             # still exactly a bar
    assert e["downbeats_in_sample"][0]["offset_sec"] == 0.0
