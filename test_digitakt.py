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
import marks
from fs_utils import STEM_MODEL

SRC_SR = 44_100


def _loop_row(bars=2, bpm=90.0, bar_sec=2.7, spread=0.0, mode="loop"):
    offsets = [round(i * bar_sec * (1 + (spread if i == bars - 1 else 0)), 4) for i in range(bars)]
    return {
        "mode": mode,
        "stem": "drums",
        "bars": bars,
        "bpm": bpm,
        "dur_sec": bar_sec * bars,
        "downbeats_in_sample": [{"offset_sec": o} for o in offsets],
    }


@pytest.mark.parametrize(
    "row, loops",
    [
        (_loop_row(), True),  # 2.7s bars vs 2.667s grid: 1.25% stretch
        (_loop_row(mode="phrase", bars=4), True),
        (_loop_row(bar_sec=3.0), False),  # 12.5% off the 90 bpm grid
        (_loop_row(bars=3), False),  # not a power-of-two loop length
        (_loop_row(spread=0.2), False),  # one bar much longer: unsteady tempo
        (_loop_row() | {"downbeats_in_sample": []}, False),  # no bar grid inside the sample
        ({"mode": "oneshot", "stem": "drums", "dur_sec": 0.3, "bpm": 90.0}, False),
    ],
)
def test_only_steady_bar_aligned_phrases_become_loops(row, loops):
    assert (digitakt.loop_plan(row) is not None) == loops


def test_short_hit_keeps_its_peak_between_fades(tmp_path):
    folder = tmp_path / "song" / "samples"
    folder.mkdir(parents=True)
    sf.write(folder / "tiny.wav", np.ones(20), digitakt.SR)
    y, _ = digitakt.render({"song": "song", "file": "tiny.wav", "mode": "oneshot"}, 1, tmp_path)
    assert y.shape == (20, 1)
    assert y[0, 0] == y[-1, 0] == 0
    assert y.max() == pytest.approx(digitakt.PEAK)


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
    stems = analysis / "stems" / STEM_MODEL / "Song [x1]"
    stems.mkdir(parents=True)
    bar = 2.7
    n = int(10 * SRC_SR)
    drums = np.zeros((n, 2), dtype=np.float32)
    decay = np.exp(-np.arange(3000) / 400)
    for beat in range(14):
        s = int(beat * bar / 4 * SRC_SR)
        drums[s : s + 3000, 0] += 0.5 * decay
        drums[s : s + 3000, 1] += 0.25 * decay  # quieter right channel: stereo survives on Digitakt II
    sf.write(stems / "drums.wav", drums, SRC_SR)
    song = analysis / "song-x1"
    (song / "samples").mkdir(parents=True)
    (song / "analysis.json").write_text(json.dumps({"input": "/gone/Song (Official Audio) [x1].webm"}))
    (song / "beats.txt").write_text("\n".join(f"{i * bar / 4:.4f}" for i in range(15)))
    start = int(bar * SRC_SR)
    rows = [
        {
            "file": "drums/loops/2bar/a.wav",
            "mode": "loop",
            "stem": "drums",
            "bars": 2,
            "bpm": 90.0,
            "start_sec": bar,
            "dur_sec": 2 * bar,
            "sr": SRC_SR,
            "start_sample": start,
            "end_sample": start + int(2 * bar * SRC_SR),
            "source_file": "/moved/away/Song [x1]/drums.wav",
            "downbeats_in_sample": [{"offset_sec": 0.0}, {"offset_sec": bar}],
        },
        {
            "file": "drums/oneshots/001.wav",
            "mode": "oneshot",
            "stem": "drums",
            "start_sec": bar,
            "dur_sec": 0.2,
            "sr": SRC_SR,
            "start_sample": start,
            "end_sample": start + int(0.2 * SRC_SR),
            "source_file": str(stems / "drums.wav"),
        },
    ]
    (song / "samples" / "index.json").write_text(json.dumps({"samples": rows}))
    return analysis


@pytest.mark.parametrize("model, channels", [("digitakt", 1), ("digitakt2", 2)])
def test_pack_holds_device_ready_wavs_and_a_matching_zip(library, tmp_path, model, channels):
    items = [
        {"song": "song-x1", "file": "drums/loops/2bar/a.wav"},
        {"song": "song-x1", "file": "drums/oneshots/001.wav"},
    ]
    pack = digitakt.build_pack("My Pack!", items, model, library, tmp_path / "exports")

    assert pack["name"] == "My Pack"
    manifest = (Path(pack["dir"]) / "pack.json").read_text()
    for private in (str(library), "/gone/", "/moved/away/"):
        assert json.dumps(private)[1:-1] not in manifest
    by_name = {s["name"]: s for s in pack["samples"]}
    assert set(by_name) == {"drum loop 2bar 90bpm", "drum hit"}
    loop = Path(pack["dir"]) / "Song" / "Song - drums loop 2bar 90bpm 2.70-8.10 [x1].wav"
    hit = by_name["drum hit"]
    assert (hit["recording_id"], hit["start_sec"], hit["end_sec"]) == ("x1", 2.7, 2.9)
    info = sf.info(str(loop))
    assert (info.samplerate, info.channels, info.subtype) == (48_000, channels, "PCM_16")
    assert info.frames == round(2 * 240 / 90 * 48_000)  # exactly two bars at 90 bpm
    y, _ = sf.read(str(loop), always_2d=True)
    assert abs(20 * np.log10(np.abs(y).max()) + 1.0) < 0.1  # peak at -1 dBFS
    if channels == 2:
        assert np.abs(y[:, 1]).max() < np.abs(y[:, 0]).max() * 0.7
    with zipfile.ZipFile(tmp_path / "exports" / pack["zip"]) as z:
        assert sorted(z.namelist()) == [
            "My Pack/Song/Song - drums loop 2bar 90bpm 2.70-8.10 [x1].wav",
            "My Pack/Song/Song - drums one-shot 2.70-2.90 [x1].wav",
        ]


def test_same_label_twice_gets_numbered(library, tmp_path):
    item = {"song": "song-x1", "file": "drums/oneshots/001.wav"}
    pack = digitakt.build_pack("p", [item, item], "digitakt", library, tmp_path / "exports")
    assert [s["name"] for s in pack["samples"]] == ["drum hit 1", "drum hit 2"]
    assert all((Path(pack["dir"]) / s["path"]).is_file() for s in pack["samples"])
    assert len({s["path"] for s in pack["samples"]}) == 2


@pytest.mark.parametrize(
    "item",
    [
        {"song": "../..", "file": "x.wav"},
        {"song": "song-x1", "file": "../../../etc/passwd"},
        {"song": "nope", "file": "drums/oneshots/001.wav"},
    ],
)
def test_pack_rejects_samples_outside_the_library(library, tmp_path, item):
    with pytest.raises(ValueError):
        digitakt.build_pack("p", [item], "digitakt", library, tmp_path / "exports")
    assert not (tmp_path / "exports" / "p").exists()


LOOP = ("song-x1", "drums/loops/2bar/a.wav")
HIT = ("song-x1", "drums/oneshots/001.wav")


def test_marks_sit_on_top_of_the_library_and_clear_away(library):
    index = (library / "song-x1" / "samples" / "index.json").read_text()
    assert marks.update(library, *HIT, {"star": True}) == {"star": True}
    marks.update(library, *HIT, {"trim": {"start": -0.1, "end": 0.15}})
    assert marks.load(library) == {
        "song-x1/drums/oneshots/001.wav": {"star": True, "trim": {"start": -0.1, "end": 0.15}}
    }
    marks.update(library, *HIT, {"star": False, "trim": None})
    assert marks.load(library) == {}
    with pytest.raises(ValueError):
        marks.update(library, *HIT, {"trim": {"start": -3.0, "end": 0.2}})  # before the song starts
    with pytest.raises(ValueError):
        marks.update(library, "song-x1", "drums/nope.wav", {"star": True})
    assert (library / "song-x1" / "samples" / "index.json").read_text() == index


def test_a_trim_recuts_the_pack_file_and_stays_a_loop_only_from_a_beat(library, tmp_path):
    item = {"song": LOOP[0], "file": LOOP[1]}
    marks.update(library, *LOOP, {"trim": {"start": 2.7, "end": 5.4}})  # just its second bar
    row = digitakt.build_pack("p", [item], "digitakt", library, tmp_path / "exports")["samples"][0]
    assert (row["name"], row["trim"]) == ("drum loop 1bar 90bpm", {"start": 2.7, "end": 5.4})
    assert sf.info(str(tmp_path / "exports" / "p" / row["path"])).frames == round(240 / 90 * 48_000)
    marks.update(library, *LOOP, {"trim": {"start": 0.3, "end": 3.0}})  # starts between two beats
    assert (
        digitakt.build_pack("p", [item], "digitakt", library, tmp_path / "exports")["samples"][0]["name"]
        == "drum phrase"
    )


def test_every_chain_slice_line_lands_on_a_zero(library, tmp_path):
    loop, hit = {"song": LOOP[0], "file": LOOP[1]}, {"song": HIT[0], "file": HIT[1]}
    pack = digitakt.build_pack(
        "p", [loop, hit, hit], "digitakt2", library, tmp_path / "exports", chain_hits=True, slices_per_bar=8
    )
    chains = {s["path"]: s for s in pack["samples"] if s["kind"] == "chain"}
    assert set(chains) == {
        "Song/Song - drums loop 2bar 16 slices 90bpm 2.70-8.10 [x1].wav",
        "chains/hit chain 4 slices.wav",
    }
    for path, row in chains.items():
        y, _ = sf.read(str(Path(pack["dir"]) / path), always_2d=True)
        lines = [round(k * len(y) / row["slices"]) for k in range(1, row["slices"])]
        assert all(not y[at].any() for at in lines), path
    hits = chains["chains/hit chain 4 slices.wav"]
    assert [p["slice"] for p in hits["parts"]] == [1, 2]
    y, _ = sf.read(str(Path(pack["dir"]) / hits["path"]), always_2d=True)
    slot = len(y) // 4
    assert np.abs(y[slot : slot + 200]).max() > 0.1 and not y[2 * slot :].any()  # hit 2 opens slice 2; 3-4 are empty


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


@pytest.mark.parametrize(
    "line, device",
    [
        (
            "2: id: hw:2,0,0; name: hw:2,0,0: Elektron Digitakt, Elektron Digitakt MIDI 1",
            {"id": "2", "model": "digitakt", "name": "Digitakt"},
        ),
        (
            "2: id: Elektron Digitakt II; name: Elektron Digitakt II",
            {"id": "2", "model": "digitakt2", "name": "Digitakt II"},
        ),
        ("1: id: volca-sample; name: KORG Volca Sample", None),
    ],
)
def test_finds_the_connected_digitakt(tmp_path, monkeypatch, line, device):
    _fake_elektroid(tmp_path, monkeypatch, f"0: id: SYSTEM_ID; name: m3max.local\n{line}\n")
    assert digitakt.find_device() == {"cli": True, "device": device}


DEVICE = {"id": "3", "model": "digitakt", "name": "Digitakt"}


def test_send_uploads_each_song_folder_once_and_skips_what_the_device_has(library, tmp_path, monkeypatch):
    hit = {"song": "song-x1", "file": "drums/oneshots/001.wav"}
    digitakt.build_pack("p", [hit], "digitakt", library, tmp_path / "exports")
    log = _fake_elektroid(tmp_path, monkeypatch, "")
    result = digitakt.send_pack("p", DEVICE, tmp_path / "exports")
    calls = log.read_text().splitlines()
    assert calls[0] == "elektron:sample:mkdir 3:/cipher/p/Song"
    assert calls[1].startswith("elektron:sample:ul ") and calls[1].endswith("drum hit.wav 3:/cipher/p/Song")
    assert result == {"uploaded": 1, "skipped": 0, "dest": "/cipher/p"}
    # sending again skips the unchanged file; a changed one (a new trim) goes again
    assert digitakt.send_pack("p", DEVICE, tmp_path / "exports")["skipped"] == 1
    marks.update(library, *HIT, {"trim": {"start": 0.0, "end": 0.1}})
    digitakt.build_pack("p", [hit], "digitakt", library, tmp_path / "exports")
    assert digitakt.send_pack("p", DEVICE, tmp_path / "exports")["uploaded"] == 1
    assert digitakt.send_pack("p", DEVICE, tmp_path / "exports", force=True)["uploaded"] == 1
    with pytest.raises(ValueError):
        digitakt.send_pack("../p", DEVICE, tmp_path / "exports")


def test_send_one_sample_with_its_chain_into_the_singles_folder(library, tmp_path, monkeypatch):
    marks.update(library, *LOOP, {"chain": {"slices": 8}})
    log = _fake_elektroid(tmp_path, monkeypatch, "")
    result = digitakt.send_sample(*LOOP, DEVICE, library, tmp_path / "exports")
    assert result["files"] == ["drum loop 2bar 90bpm 2.7s.wav", "drum loop 2bar 90bpm 2.7s chain 8 slices.wav"]
    assert (result["dest"], result["uploaded"]) == ("/cipher/singles/Song", 2)
    assert log.read_text().splitlines()[0] == "elektron:sample:mkdir 3:/cipher/singles/Song"
    assert digitakt.send_sample(*LOOP, DEVICE, library, tmp_path / "exports")["skipped"] == 2


def test_a_cue_chain_gives_each_piece_its_own_slice_and_keeps_levels(library, tmp_path):
    # cues at 0.7 s and 2.0 s cut the 2-bar loop into three uneven pieces
    marks.update(library, *LOOP, {"chain": {"cues": [2.0, 0.7]}})
    assert marks.load(library)[marks.key(*LOOP)]["chain"] == {"cues": [0.7, 2.0]}
    pack = digitakt.build_pack("p", [{"song": LOOP[0], "file": LOOP[1]}], "digitakt", library, tmp_path / "exports")
    chain = next(s for s in pack["samples"] if s["kind"] == "chain")
    assert (chain["name"], chain["slices"]) == ("drum loop 2bar 90bpm chain 4 slices", 4)
    y, _ = sf.read(str(Path(pack["dir"]) / chain["path"]), always_2d=True)
    slot = len(y) // 4
    assert abs(slot - (5.4 - 2.0) * 48_000) <= 2  # the longest piece sets the slice length
    assert all(np.abs(y[k * slot : (k + 1) * slot]).max() > 0.1 for k in range(3))  # three pieces
    assert not y[3 * slot :].any()  # and an empty last slice
    assert all(not y[at].any() for at in (slot, 2 * slot, 3 * slot))


def test_an_even_chain_slices_on_the_grid_and_bad_chains_are_refused(library, tmp_path):
    marks.update(library, *LOOP, {"chain": {"slices": 8}})
    pack = digitakt.build_pack(
        "p", [{"song": LOOP[0], "file": LOOP[1]}], "digitakt", library, tmp_path / "exports", slices_per_bar=16
    )
    assert [s["slices"] for s in pack["samples"] if s["kind"] == "chain"] == [8]  # its own chain wins
    for bad in ({"slices": 12}, {"cues": []}, {"cues": [1.0, 1.001]}, {"cues": [-9.0]}, {"slices": 8, "cues": [1]}):
        with pytest.raises(ValueError):
            marks.update(library, *LOOP, {"chain": bad})
