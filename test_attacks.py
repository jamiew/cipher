"""A hit's cut lands just before its attack, even on a kit that's still ringing."""

from __future__ import annotations

import numpy as np

import attacks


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
