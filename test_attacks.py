"""Cuts land just before their attack: one-hits, and loops whose beat grid sits off the hits.
One-hits also end before the next hit's attack."""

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
    y[int(attack * sr) : int(attack * sr) + len(n)] += hit.astype(np.float32)
    for guess in (attack - 0.01, attack + 0.005):  # cut 10 ms early, or 5 ms into the hit
        assert abs(attacks.attack_start(y, sr, guess) - (attack - attacks.PREROLL_SEC)) < 0.0015


def test_stereo_hit_windows_match_the_mono_mix():
    sr = 48000
    y = np.zeros((sr, 2), dtype=np.float32)
    y[24000:24400, 0] = 0.7
    y[30000:30400, 1] = 0.9
    mono = y.mean(axis=1)
    assert attacks.find_attack(y, sr, 0.5) == attacks.find_attack(mono, sr, 0.5)
    assert attacks.clean_end(y, sr, 0.49, 0.7) == attacks.clean_end(mono, sr, 0.49, 0.7) < 0.625


@pytest.mark.parametrize("next_hit", [0.65, None])  # the next hit 150 ms later, or none
def test_a_one_hit_ends_before_the_next_hits_attack_and_keeps_its_tail_otherwise(next_hit):
    sr = 44100
    rng = np.random.default_rng(3)
    y = (0.002 * rng.standard_normal(sr)).astype(np.float32)
    n = np.arange(int(0.3 * sr))
    hit = (rng.standard_normal(len(n)) * np.minimum(1, n / (0.001 * sr)) * np.exp(-n / (0.04 * sr))).astype(np.float32)
    for t in [0.5] + ([next_hit] if next_hit else []):
        y[int(t * sr) : int(t * sr) + len(n)] += hit

    end = attacks.clean_end(y, sr, 0.499, 0.66)  # the tail guard let it run 10 ms into the next hit

    if next_hit:
        assert next_hit - 0.025 <= end <= next_hit - 0.005
    else:
        assert end == 0.66


@pytest.mark.parametrize("grid_off", [0.008, -0.018])  # the bar line 8 ms after the hit, or 18 ms before it
def test_a_loop_starts_just_before_its_first_hit_and_keeps_its_bars(tmp_path, grid_off):
    sr, bar = 44100, 2.0
    rng = np.random.default_rng(1)
    y = (0.01 * rng.standard_normal(int(6 * sr))).astype(np.float32)
    n = np.arange(int(0.15 * sr))
    hit = (rng.standard_normal(len(n)) * np.minimum(1, n / (0.001 * sr)) * np.exp(-n / (0.03 * sr))).astype(np.float32)
    for k in range(3):  # a hit on every bar line
        s = int((1.0 + k * bar) * sr)
        y[s : s + len(n)] += hit
    downbeats = [1.0 + k * bar + grid_off for k in range(3)]
    ctx = ChopCtx(source_song="song", source_dir=str(tmp_path), downbeats=downbeats)

    e = write_on_grid(y, sr, downbeats[0], downbeats[1], tmp_path / "loop.wav", ctx=ctx, stem="drums")

    assert e is not None
    assert -0.006 <= e["start_sec"] - 1.0 <= 0.0  # a hair before the hit, never after it
    assert abs(e["dur_sec"] - bar) < 0.001  # still exactly a bar
    assert e["downbeats_in_sample"][0]["offset_sec"] == 0.0


@pytest.mark.parametrize("second", [2.994, 3.012])  # a drummer: the second bar comes in 6 ms early, or 12 ms late
def test_a_drum_loop_ends_just_before_the_next_bars_hit_so_it_loops_without_a_flam(tmp_path, second):
    sr = 44100
    rng = np.random.default_rng(2)
    y = (0.01 * rng.standard_normal(int(6 * sr))).astype(np.float32)
    n = np.arange(int(0.15 * sr))
    hit = (rng.standard_normal(len(n)) * np.minimum(1, n / (0.001 * sr)) * np.exp(-n / (0.03 * sr))).astype(np.float32)
    hits = [1.0, second, 5.0]
    for t in hits:
        y[int(t * sr) : int(t * sr) + len(n)] += hit
    downbeats = [1.003, 3.003, 5.003]  # the grid, a little late on every bar
    ctx = ChopCtx(source_song="song", source_dir=str(tmp_path), downbeats=downbeats)

    e = write_on_grid(y, sr, downbeats[0], downbeats[1], tmp_path / "loop.wav", ctx=ctx, stem="drums")

    assert e is not None
    end = e["start_sec"] + e["dur_sec"]
    assert -0.006 <= end - hits[1] <= 0.0  # stops a hair before the next hit
    assert abs(e["dur_sec"] - (hits[1] - hits[0])) < 0.001  # one loop is the real hit-to-hit time
    assert len(e["downbeats_in_sample"]) == 1  # one bar, so Digitakt still calls it a loop
