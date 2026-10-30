"""The beat grid lines up with the hits without forcing a straight tempo."""

from __future__ import annotations

import json

import numpy as np

import beatgrid
import marks


def test_a_late_grid_moves_onto_the_hits_and_keeps_the_swing():
    rng = np.random.default_rng(3)
    # a loose drummer: hits wander ±15 ms off a 120 bpm grid; the tracker lands 45 ms late
    hits = 1.0 + np.arange(64) * 0.5 + rng.uniform(-0.015, 0.015, 64)
    beats = list(hits + 0.045)
    hits = np.delete(hits, [10, 11, 40])  # a few beats nobody plays
    out, info = beatgrid.refine(beats, hits)
    assert info["changed"] and -50 < info["lag_ms"] < -40
    played = [i for i in range(64) if i not in (10, 11, 40)]
    assert max(abs(out[i] - h) for i, h in zip(played, hits)) < 1e-3  # every played beat sits on its hit
    assert abs(out[10] - (beats[10] + info["lag_ms"] / 1000)) < 1e-3  # a silent beat just shifts


def test_a_song_with_few_hits_near_its_beats_keeps_its_grid():
    beats = list(np.arange(64) * 0.5)
    hits = np.arange(5) * 7.3 + 0.21  # sparse, unrelated onsets: an ambient pad
    out, info = beatgrid.refine(beats, hits)
    assert out == beats and not info["changed"]


def test_moving_a_sample_keeps_its_trim_and_cues_on_the_same_audio(tmp_path):
    song = tmp_path / "song-x1"
    (song / "samples").mkdir(parents=True)
    (song / "samples" / "index.json").write_text(json.dumps({"samples": [
        {"file": "bass/a.wav", "stem": "bass", "mode": "phrase", "start_sec": 10.0, "dur_sec": 2.0}]}))
    marks.update(tmp_path, "song-x1", "bass/a.wav", {"trim": {"start": 0.5, "end": 1.5}, "chain": {"cues": [1.0]}})
    marks.shift(tmp_path, "song-x1", "bass/a.wav", -0.04)  # the sample now starts 40 ms earlier
    mark = marks.load(tmp_path)["song-x1/bass/a.wav"]
    assert mark["trim"] == {"start": 0.54, "end": 1.54} and mark["chain"] == {"cues": [1.04]}


def test_a_hit_on_a_ringing_kit_is_cut_just_before_its_attack():
    sr = 44100
    rng = np.random.default_rng(5)
    y = (0.35 * rng.standard_normal(sr)).astype(np.float32)  # the kit still ringing
    attack = 0.5
    n = np.arange(int(0.2 * sr))
    hit = 1.5 * rng.standard_normal(len(n)) * np.minimum(1, n / (0.002 * sr)) * np.exp(-n / (0.05 * sr))
    y[int(attack * sr):int(attack * sr) + len(n)] += hit.astype(np.float32)
    for guess in (attack - 0.01, attack + 0.005):  # cut 10 ms early, or 5 ms into the hit
        assert abs(beatgrid.attack_start(y, sr, guess) - (attack - beatgrid.PREROLL_SEC)) < 0.0015
