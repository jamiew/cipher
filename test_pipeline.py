"""Fast regression checks for durable jobs, output swaps and telemetry."""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections import Counter
from pathlib import Path

import numpy as np
import soundfile as sf

from chop import chop_stems
from chop_strategies import CURATED_PER_STEM_CAP, DRUM_LOOP_CAP
from fs_utils import atomic_build_directory
from job_store import load_jobs, save_job
from telemetry import emit


def test_job_roundtrip_is_atomic():
    with tempfile.TemporaryDirectory() as value:
        jobs_dir = Path(value)
        job = {
            "id": "abc12345",
            "status": "running",
            "started": time.time(),
            "pid": os.getpid(),
        }
        save_job(jobs_dir, job)
        loaded = load_jobs(jobs_dir)
        assert len(loaded) == 1
        assert loaded[0]["status"] == "running"
        assert not list(jobs_dir.glob("*.tmp"))


def test_dead_runner_is_recovered():
    with tempfile.TemporaryDirectory() as value:
        jobs_dir = Path(value)
        save_job(jobs_dir, {
            "id": "deadbeef",
            "status": "running",
            "started": time.time() - 30,
            "pid": 999_999_999,
        })
        loaded = load_jobs(jobs_dir)
        assert loaded[0]["status"] == "interrupted"
        assert loaded[0]["ended"]


def test_latest_event_enriches_job():
    with tempfile.TemporaryDirectory() as value:
        jobs_dir = Path(value)
        events = jobs_dir / "cafebabe.events.jsonl"
        job = {
            "id": "cafebabe",
            "status": "running",
            "started": time.time(),
            "pid": os.getpid(),
            "events": str(events),
        }
        save_job(jobs_dir, job)
        previous = os.environ.get("CIPHER_EVENT_LOG")
        os.environ["CIPHER_EVENT_LOG"] = str(events)
        try:
            emit("samples", 84, "Extracting curated samples")
        finally:
            if previous is None:
                os.environ.pop("CIPHER_EVENT_LOG", None)
            else:
                os.environ["CIPHER_EVENT_LOG"] = previous
        loaded = load_jobs(jobs_dir)[0]
        assert loaded["stage"] == "samples"
        assert loaded["progress"] == 84
        assert json.loads(events.read_text())["message"] == "Extracting curated samples"


def test_failed_directory_build_keeps_previous_output():
    with tempfile.TemporaryDirectory() as value:
        target = Path(value) / "samples"
        target.mkdir()
        (target / "index.json").write_text("old")

        def fail(staging: Path):
            (staging / "index.json").write_text("partial")
            raise RuntimeError("failed")

        try:
            atomic_build_directory(target, fail)
        except RuntimeError:
            pass
        else:
            raise AssertionError("build should fail")
        assert (target / "index.json").read_text() == "old"
        assert not list(target.parent.glob(".samples.*"))


def test_curated_chop_samples_every_playing_stem():
    sr = 22050
    beats = [i * 0.5 for i in range(33)]  # 120 bpm, 8 bars
    n = int(16.5 * sr)
    t = np.arange(n) / sr
    rng = np.random.default_rng(0)
    decay = np.exp(-np.arange(2000) / 300)
    kick = (np.sin(2 * np.pi * 60 * np.arange(2000) / sr) * decay).astype(np.float32)
    hat = (np.diff(rng.standard_normal(2001)) * decay * 0.5).astype(np.float32)
    # two drum sounds, sixteen hits each
    drums = np.zeros(n, dtype=np.float32)
    for k, b in enumerate(beats):
        s = int(b * sr)
        hit = kick if k % 2 == 0 else hat
        drums[s:s + 2000] += 0.8 * hit[: n - s]
    # bar patterns A/B alternate so every phrase repeats
    guitar = np.zeros(n, dtype=np.float32)
    for k, b in enumerate(beats[:-1]):
        s, e = int(b * sr), int((b + 0.5) * sr)
        freq = (220, 330, 262, 294)[k % 4] * (1.5 if (k // 4) % 2 else 1.0)
        guitar[s:e] = 0.3 * np.sin(2 * np.pi * freq * t[s:e]) * np.exp(-np.arange(e - s) / 4000)
    # 30 short vocal bursts separated by silence — far more than the curated budget
    vocals = np.zeros(n, dtype=np.float32)
    for k in range(30):
        s = int((0.2 + k * 0.53) * sr)
        vocals[s:s + int(0.35 * sr)] = 0.3 * np.sin(2 * np.pi * 220 * t[s:s + int(0.35 * sr)])
    # a different note every bar: a real part that never repeats
    piano = np.zeros(n, dtype=np.float32)
    for k, b in enumerate(beats[:-1:4]):
        s, e = int(b * sr), int((b + 2.0) * sr)
        freq = 196.0 * 2 ** (k * 5 / 12)
        piano[s:e] = 0.3 * np.sin(2 * np.pi * freq * t[s:e]) * np.exp(-np.arange(e - s) / 8000)
    # bleed: a faint copy of the guitar, far below every other stem
    other = guitar * 0.003
    with tempfile.TemporaryDirectory() as value:
        stems = Path(value) / "stems"
        stems.mkdir()
        for name, audio in {"drums": drums, "guitar": guitar, "vocals": vocals,
                            "piano": piano, "other": other}.items():
            sf.write(stems / f"{name}.wav", audio, sr)
        target = Path(value) / "my-song" / "samples"
        index = atomic_build_directory(
            target, lambda staging: chop_stems(stems, staging, beats, set(), strategy="musical"))
        samples = json.loads(index.read_text())["samples"]

        assert {s["source_song"] for s in samples} == {"my-song"}
        hits = [s for s in samples if s["stem"] == "drums" and s["mode"] == "oneshot"]
        assert len(hits) == 2  # one kick, one hat
        assert sum(s["stem"] == "drums" and s["mode"] == "loop" for s in samples) <= DRUM_LOOP_CAP
        others = [s for s in samples if s["stem"] != "drums"]
        assert {s["stem"] for s in others} == {"guitar", "vocals", "piano"}
        assert max(Counter(s["stem"] for s in others).values()) <= CURATED_PER_STEM_CAP
        on_disk = {str(p.relative_to(target)) for p in target.rglob("*.wav")}
        assert on_disk == {s["file"] for s in samples}
