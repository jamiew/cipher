"""Digitakt packs: which samples become loops, what lands on disk, and what gets sent."""

from __future__ import annotations

import json
import os
import stat
import sys
import zipfile
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

import digitakt

SRC_SR = 44_100


def _loop_row(bars=2, bpm=90.0, bar_sec=2.7, spread=0.0, mode="loop"):
    offsets = [round(i * bar_sec * (1 + (spread if i == bars - 1 else 0)), 4) for i in range(bars)]
    return {"mode": mode, "stem": "drums", "bars": bars, "bpm": bpm, "dur_sec": bar_sec * bars,
            "downbeats_in_sample": [{"offset_sec": o} for o in offsets]}


@pytest.mark.parametrize("row, loops", [
    (_loop_row(), True),                                  # 2.7s bars vs 2.667s grid: 1.25% stretch
    (_loop_row(mode="phrase", bars=4), True),
    (_loop_row(bar_sec=3.0), False),                      # 12.5% off the 90 bpm grid
    (_loop_row(bars=3), False),                           # not a power-of-two loop length
    (_loop_row(spread=0.2), False),                       # one bar much longer: unsteady tempo
    (_loop_row() | {"downbeats_in_sample": []}, False),   # no bar grid inside the sample
    ({"mode": "oneshot", "stem": "drums", "dur_sec": 0.3, "bpm": 90.0}, False),
])
def test_only_steady_bar_aligned_phrases_become_loops(row, loops):
    assert (digitakt.loop_plan(row) is not None) == loops


def test_labels_say_loop_only_for_real_loops():
    loop = digitakt.loop_plan(_loop_row())
    assert digitakt.label(_loop_row(), loop) == "drum loop 2bar 90bpm"
    assert digitakt.label(_loop_row(bar_sec=3.0), None) == "drum phrase 2bar"
    assert digitakt.label({"mode": "oneshot", "stem": "drums"}, None) == "drum hit"
    assert digitakt.label({"mode": "vocal_phrase", "stem": "vocals"}, None) == "vocal phrase"


@pytest.fixture
def library(tmp_path):
    """One song with a stereo drum stem: a 2-bar groove a little slower than 90 bpm, and a hit."""
    analysis = tmp_path / "analysis"
    stems = analysis / "stems" / "htdemucs_6s" / "Song [x1]"
    stems.mkdir(parents=True)
    bar = 2.7
    n = int(10 * SRC_SR)
    drums = np.zeros((n, 2), dtype=np.float32)
    decay = np.exp(-np.arange(3000) / 400)
    for beat in range(14):
        s = int(beat * bar / 4 * SRC_SR)
        drums[s:s + 3000, 0] += 0.5 * decay
        drums[s:s + 3000, 1] += 0.25 * decay  # quieter right channel: stereo survives on Digitakt II
    sf.write(stems / "drums.wav", drums, SRC_SR)
    song = analysis / "song-x1"
    (song / "samples").mkdir(parents=True)
    (song / "analysis.json").write_text(json.dumps({"input": "/gone/Song (Official Audio) [x1].webm"}))
    start = int(bar * SRC_SR)
    rows = [
        {"file": "drums/loops/2bar/a.wav", "mode": "loop", "stem": "drums", "bars": 2, "bpm": 90.0,
         "dur_sec": 2 * bar, "sr": SRC_SR, "start_sample": start, "end_sample": start + int(2 * bar * SRC_SR),
         "source_file": "/moved/away/Song [x1]/drums.wav",
         "downbeats_in_sample": [{"offset_sec": 0.0}, {"offset_sec": bar}]},
        {"file": "drums/oneshots/001.wav", "mode": "oneshot", "stem": "drums", "dur_sec": 0.2, "sr": SRC_SR,
         "start_sample": start, "end_sample": start + int(0.2 * SRC_SR), "source_file": str(stems / "drums.wav")},
    ]
    (song / "samples" / "index.json").write_text(json.dumps({"samples": rows}))
    return analysis


@pytest.mark.parametrize("model, channels", [("digitakt", 1), ("digitakt2", 2)])
def test_pack_holds_device_ready_wavs_and_a_matching_zip(library, tmp_path, model, channels):
    items = [{"song": "song-x1", "file": "drums/loops/2bar/a.wav"}, {"song": "song-x1", "file": "drums/oneshots/001.wav"}]
    pack = digitakt.build_pack("My Pack!", items, model, library, tmp_path / "exports")

    assert pack["name"] == "My Pack"
    by_name = {s["name"]: s for s in pack["samples"]}
    assert set(by_name) == {"drum loop 2bar 90bpm", "drum hit"}
    loop = Path(pack["dir"]) / "Song" / "drum loop 2bar 90bpm.wav"
    info = sf.info(str(loop))
    assert (info.samplerate, info.channels, info.subtype) == (48_000, channels, "PCM_16")
    assert info.frames == round(2 * 240 / 90 * 48_000)  # exactly two bars at 90 bpm
    y, _ = sf.read(str(loop), always_2d=True)
    assert abs(20 * np.log10(np.abs(y).max()) + 1.0) < 0.1  # peak at -1 dBFS
    if channels == 2:
        assert np.abs(y[:, 1]).max() < np.abs(y[:, 0]).max() * 0.7
    with zipfile.ZipFile(tmp_path / "exports" / pack["zip"]) as z:
        assert sorted(z.namelist()) == ["My Pack/Song/drum hit.wav", "My Pack/Song/drum loop 2bar 90bpm.wav"]


def test_same_label_twice_gets_numbered(library, tmp_path):
    item = {"song": "song-x1", "file": "drums/oneshots/001.wav"}
    pack = digitakt.build_pack("p", [item, item], "digitakt", library, tmp_path / "exports")
    assert [s["name"] for s in pack["samples"]] == ["drum hit 1", "drum hit 2"]


@pytest.mark.parametrize("item", [
    {"song": "../..", "file": "x.wav"},
    {"song": "song-x1", "file": "../../../etc/passwd"},
    {"song": "nope", "file": "drums/oneshots/001.wav"},
])
def test_pack_rejects_samples_outside_the_library(library, tmp_path, item):
    with pytest.raises(ValueError):
        digitakt.build_pack("p", [item], "digitakt", library, tmp_path / "exports")
    assert not (tmp_path / "exports" / "p").exists()


def _fake_elektroid(tmp_path, monkeypatch, devices: str) -> Path:
    """A stand-in elektroid-cli that prints a device list and logs every call.
    Python, not sh, so it also runs on Windows (as a .cmd wrapper there)."""
    log = tmp_path / "calls.txt"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "fake_elektroid.py"
    script.write_text(
        "import sys\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"if sys.argv[1:2] == ['ld']:\n    sys.stdout.write({devices!r})\n"
    )
    if sys.platform == "win32":
        (bin_dir / "elektroid-cli.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        cli = bin_dir / "elektroid-cli"
        cli.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        cli.chmod(cli.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return log


@pytest.mark.parametrize("line, device", [
    ("2: id: hw:2,0,0; name: hw:2,0,0: Elektron Digitakt, Elektron Digitakt MIDI 1",
     {"id": "2", "model": "digitakt", "name": "Digitakt"}),
    ("2: id: Elektron Digitakt II; name: Elektron Digitakt II", {"id": "2", "model": "digitakt2", "name": "Digitakt II"}),
    ("1: id: volca-sample; name: KORG Volca Sample", None),
])
def test_finds_the_connected_digitakt(tmp_path, monkeypatch, line, device):
    _fake_elektroid(tmp_path, monkeypatch, f"0: id: SYSTEM_ID; name: m3max.local\n{line}\n")
    assert digitakt.find_device() == {"cli": True, "device": device}


def test_send_makes_each_song_folder_then_uploads_into_it(library, tmp_path, monkeypatch):
    items = [{"song": "song-x1", "file": "drums/oneshots/001.wav"}]
    digitakt.build_pack("p", items, "digitakt", library, tmp_path / "exports")
    log = _fake_elektroid(tmp_path, monkeypatch, "")
    result = digitakt.send_pack("p", "3", tmp_path / "exports")
    calls = log.read_text().splitlines()
    assert calls[0] == "elektron:sample:mkdir 3:/cipher/p/Song"
    assert calls[1].startswith("elektron:sample:ul ") and calls[1].endswith("drum hit.wav 3:/cipher/p/Song")
    assert result == {"uploaded": 1, "dest": "/cipher/p"}
    with pytest.raises(ValueError):
        digitakt.send_pack("../p", "3", tmp_path / "exports")
