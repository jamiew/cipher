"""The report page renders from cached analysis files without leaving template gaps."""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import soundfile as sf

import analyze

SR = 22050


def _tone(seconds: float, freq: float) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    return (0.3 * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _song(tmp_path: Path, lyric: str) -> Path:
    src = tmp_path / "media" / "Test Song [abc123].wav"
    src.parent.mkdir()
    sf.write(src, _tone(4.0, 220), SR)
    stems = tmp_path / "stems" / src.stem
    stems.mkdir(parents=True)
    for name, freq in (("drums", 80), ("vocals", 440)):
        sf.write(stems / f"{name}.wav", _tone(4.0, freq), SR)
    out = tmp_path / "analysis" / "test-song-abc123"
    out.mkdir(parents=True)
    alts = [{"key": k, "score": c} for k, c in (("A minor", 0.6), ("C major", 0.5), ("E minor", 0.4), ("D minor", 0.3))]
    (out / "analysis.json").write_text(json.dumps({
        "input": str(src), "duration_sec": 4.0, "bpm": 120.0, "n_beats": 8, "n_chord_segments": 0,
        "key": {"key": "A minor", "confidence": 0.6, "alternatives": alts},
        "stems_dir": str(stems),
    }))
    (out / "beats.txt").write_text("\n".join(f"{i * 0.5:.3f}" for i in range(8)))
    (out / "lyrics.json").write_text(json.dumps([{"start": 0.5, "end": 2.0, "text": lyric}]))
    return out


def test_report_fills_every_placeholder_and_keeps_its_data_script_intact(tmp_path):
    lyric = "hello </script><b>world"
    out = _song(tmp_path, lyric)
    html = analyze.render_report_from_cache(out)
    assert html is not None
    assert not re.findall(r"@@[a-z_]+@@", html)
    # a lyric or title containing </script> must not end the data script early
    assert "</script><b>" not in html
    blob = re.search(r'<script id="ws-data" type="application/json">(.*?)</script>', html, re.S)
    assert blob, "report data script missing"
    data = json.loads(blob.group(1))
    assert {s["name"] for s in data["stems"]} == {"drums", "vocals"}
    assert data["slug"] == "test-song-abc123"


def test_chords_sit_over_the_word_sung_when_they_start(tmp_path):
    out = _song(tmp_path, "hello there world")
    words = [{"w": "hello", "start": 0.5, "end": 0.9}, {"w": "there", "start": 0.9, "end": 1.4},
             {"w": "world", "start": 1.4, "end": 2.0}]
    (out / "lyrics.json").write_text(json.dumps([{"start": 0.5, "end": 2.0, "text": "hello there world", "words": words}]))
    (out / "chords.json").write_text(json.dumps([
        {"start": 0.0, "end": 0.9, "chord": "C"}, {"start": 0.9, "end": 1.9, "chord": "G"},
        {"start": 1.9, "end": 4.0, "chord": "C"},
    ]))
    html = analyze.render_report_from_cache(out)
    assert html is not None
    over_there = re.search(r'<span class="ls-w"[^>]*><span class="ls-over">(.*?)</span>there</span>', html)
    assert over_there and 'data-chord="G"' in over_there.group(1)
