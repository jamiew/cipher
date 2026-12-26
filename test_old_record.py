"""Old record mode takes crackle off without losing the music, and only old transfers trigger the suggestion."""

import json

import numpy as np
import pytest
import soundfile as sf
from scipy import signal

import analyze
import old_record

SR = old_record.SR


def _music(seconds: int) -> np.ndarray:
    t = np.arange(seconds * SR) / SR
    chord = np.sum([np.sin(2 * np.pi * f * t) for f in (330, 495, 660)], axis=0)
    return chord * (0.6 + 0.4 * np.sin(2 * np.pi * 2 * t)) * 0.05


def _crackle(n: int, per_second: int = 20) -> np.ndarray:
    rng = np.random.default_rng(4)
    out = np.zeros(n + 50)
    for i in rng.integers(0, n, per_second * n // SR):
        out[i : i + 12] += rng.normal(size=12) * np.exp(-np.arange(12) / 3) * 0.2
    return out[:n]


@pytest.mark.parametrize("seconds, level", [(1, 1.0), (12, 0.02)])
def test_cleaning_removes_crackle_and_the_parts_add_back_up(seconds, level):
    music = np.tile(_music(seconds), (2, 1)).astype(np.float32) * level
    worn = music + (_crackle(music.shape[1]) * level).astype(np.float32)
    cleaned, crackle = old_record.clean(worn)
    assert cleaned.shape == worn.shape
    assert np.abs(cleaned + crackle - worn).max() < 1e-6
    assert np.mean((cleaned - music) ** 2) < 0.25 * np.mean((worn - music) ** 2)


def test_silence_survives_cleaning():
    cleaned, crackle = old_record.clean(np.zeros((2, SR), np.float32))
    assert not cleaned.any() and not crackle.any()


@pytest.mark.parametrize("seconds", [20, 95])
def test_only_a_crackly_mono_transfer_without_bass_sounds_old(tmp_path, seconds):
    music = _music(seconds)
    n = len(music)
    bass = 0.2 * np.sin(2 * np.pi * 60 * np.arange(n) / SR)
    hiss = np.random.default_rng(2).normal(size=n) * 0.002
    hits = np.zeros(n)
    hits[:: SR // 2] = 1
    drums = signal.lfilter([1], [1, -0.999], hits) * np.random.default_rng(1).normal(size=n) * 0.2
    cases = {
        "worn": np.stack([music + hiss + _crackle(n)] * 2),
        "clean": np.stack([music] * 2),
        "modern": np.stack([music + bass + drums, music * 0.4 + bass + drums]),
        "silent": np.zeros((2, n)),
    }
    for name, audio in cases.items():
        sf.write(tmp_path / f"{name}.wav", audio.T, SR)
        assert old_record.likely(tmp_path / f"{name}.wav") is (name == "worn"), name


def test_switching_the_mode_separates_again(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    src = tmp_path / "song.wav"
    sf.write(src, np.zeros((SR, 2)), SR)
    runs = []

    def fake_separate(_, dest, old=False):
        runs.append(old)
        for stem in (*analyze.STEM_NAMES, *(["crackle"] if old else [])):
            sf.write(dest / f"{stem}.wav", np.zeros((SR, 2)), SR)
        return {"seconds": {"vocals": 0, "demucs": 0}}

    monkeypatch.setattr(analyze.separate, "separate", fake_separate)
    for old in (False, False, True, True, False):
        stems = analyze.run_stems(src, tmp_path / "stems", old)
        assert (stems / "crackle.wav").exists() is old
    assert runs == [False, True, False]

    # stems from before the mode existed have no flag and still count as normal
    manifest = stems / ".cipher-source.json"
    data = json.loads(manifest.read_text())
    del data["old_record"]
    manifest.write_text(json.dumps(data))
    analyze.run_stems(src, tmp_path / "stems")
    assert len(runs) == 3
