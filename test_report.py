"""The report page renders from cached analysis files without leaving template gaps."""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pretty_midi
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
    (out / "analysis.json").write_text(
        json.dumps(
            {
                "input": str(src),
                "duration_sec": 4.0,
                "bpm": 120.0,
                "n_beats": 8,
                "n_chord_segments": 0,
                "key": {"key": "A minor", "confidence": 0.6, "alternatives": alts},
                "stems_dir": str(stems),
            }
        )
    )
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
    assert 'download="Test Song - drums stem 120bpm Amin [abc123].wav"' in html


def test_mix_download_lists_even_short_instrument_and_drum_parts(tmp_path):
    out = _song(tmp_path, "")
    (out / "midi").mkdir()
    midi = pretty_midi.PrettyMIDI()
    for track in (pretty_midi.Instrument(40, name="Violin"), pretty_midi.Instrument(0, is_drum=True)):
        track.notes.append(pretty_midi.Note(90, 42, 0.1, 0.3))
        midi.instruments.append(track)
    midi.write(str(out / "midi" / "mix_dettato.mid"))
    html = analyze.render_report_from_cache(out)
    assert html is not None
    assert 'href="midi/mix_dettato.mid" download' in html
    assert "&#8627; violin" in html
    assert "&#8627; drums" in html


def test_stems_share_a_scale_and_only_dim_below_the_bleed_cutoff(tmp_path):
    out = _song(tmp_path, "hello")
    stems = Path(json.loads((out / "analysis.json").read_text())["stems_dir"])
    tone = _tone(4.0, 440)
    sf.write(stems / "vocals.wav", tone * 0.1, SR)
    sf.write(stems / "bass.wav", tone * 0.01, SR)
    for _ in range(2):  # fresh render and cache hit
        html = analyze.render_report_from_cache(out)
        assert html is not None
        blob = re.search(r'<script id="ws-data" type="application/json">(.*?)</script>', html, re.S)
        assert blob
        peaks = {s["name"]: max(s["peaks"]) for s in json.loads(blob.group(1))["stems"]}
        assert 0.095 < peaks["vocals"] / peaks["drums"] < 0.105
        assert 0.009 < peaks["bass"] / peaks["drums"] < 0.011
        assert re.findall(r'class="stem quiet" data-name="(\w+)"', html) == ["bass"]


def test_chords_sit_over_the_word_sung_when_they_start(tmp_path):
    out = _song(tmp_path, "hello there world")
    words = [
        {"w": "hello", "start": 0.5, "end": 0.9},
        {"w": "there", "start": 0.9, "end": 1.4},
        {"w": "world", "start": 1.4, "end": 2.0},
    ]
    (out / "lyrics.json").write_text(
        json.dumps([{"start": 0.5, "end": 2.0, "text": "hello there world", "words": words}])
    )
    (out / "chords.json").write_text(
        json.dumps(
            [
                {"start": 0.0, "end": 0.9, "chord": "C"},
                {"start": 0.9, "end": 1.9, "chord": "G"},
                {"start": 1.9, "end": 4.0, "chord": "C"},
            ]
        )
    )
    html = analyze.render_report_from_cache(out)
    assert html is not None
    over_there = re.search(r'<span class="ls-w"[^>]*><span class="ls-over">(.*?)</span>there</span>', html)
    assert over_there and 'data-chord="G"' in over_there.group(1)


def _chords(names_and_secs, t=0.0):
    out = []
    for name, dur in names_and_secs:
        out.append({"chord": name, "start": t, "duration": dur})
        t += dur
    return out


def test_sections_playing_the_same_loop_group_even_rotated_and_with_flicker():
    # section A loops Am F C G with a brief wrong chord; section B plays the same loop from F
    a = _chords([("Am", 2), ("F", 2), ("C", 2), ("Dm", 0.3), ("G", 2)] * 3)
    b = _chords([("F", 2), ("C", 2), ("G", 2), ("Am", 2)] * 3, t=30.0)
    c = _chords([("E", 4), ("B", 4), ("E", 4)], t=60.0)
    sections = [
        {"label": "A", "start": 0, "end": 25},
        {"label": "B", "start": 30, "end": 54},
        {"label": "C", "start": 60, "end": 72},
    ]
    groups = analyze._section_progressions(sections, a + b + c, 72.0)
    assert [(g["sections"], g["chords"], g["loops"]) for g in groups] == [
        ([0, 1], ["Am", "F", "C", "G"], True),
        ([2], ["E", "B"], False),
    ]


def test_a_loud_vocal_stem_with_no_words_is_instrumental():
    levels = {"drums": -20.0, "vocals": -22.0, "bass": -21.0, "guitar": -60.0}
    assert "Instrumental" in analyze._song_tags(levels, "C major", 100, 6, [], lyric_words=3)
    assert "Vocals" in analyze._song_tags(levels, "C major", 100, 6, [], lyric_words=200)
    quiet_drums = levels | {"drums": -70.0}
    assert "No drums" in analyze._song_tags(quiet_drums, "C major", 100, 6, [], lyric_words=None)


def test_old_record_is_suggested_until_it_is_on_and_crackle_cannot_be_sampled(tmp_path):
    out = _song(tmp_path, "hello")
    path = out / "analysis.json"
    data = json.loads(path.read_text())
    sf.write(Path(data["stems_dir"]) / "crackle.wav", _tone(4.0, 3000) * 0.01, SR)
    for flags, hint, checked in (
        ({}, False, False),
        ({"old_record_likely": True}, True, False),
        ({"old_record_likely": True, "old_record": True}, False, True),
    ):
        path.write_text(json.dumps(data | flags))
        html = analyze.render_report_from_cache(out)
        assert html is not None
        assert ("sounds like an old record" in html) is hint
        assert bool(re.search(r'name="old_record" value="1" checked', html)) is checked
        assert 'data-action="more" data-stem="drums"' in html
        assert 'data-stem="crackle"' not in html
