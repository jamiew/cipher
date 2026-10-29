"""The note a short sample plays, when its pitch is steady enough to name.

Only drum hits and stabs (non-drum samples up to STAB_MAX_SEC) get a note. Loops and
phrases move through several notes, so they keep the song's key instead. A note is
kept only when most of the sample is pitched and the pitch barely wanders, so a snare
or a noisy hit gets no note rather than a wrong one.

    uv run python notes.py --all     # label the samples already in the library
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import librosa
import numpy as np

import marks
from fs_utils import DATA_ROOT

SR = 22050
STAB_MAX_SEC = 1.0        # a non-drum sample this short is a stab
MIN_VOICED = 0.5          # at least half the frames must have a pitch
MIN_STEADY = 0.75         # share of pitched frames within half a semitone of the median pitch
MIN_CONFIDENCE = 0.2      # pYIN's average confidence over the pitched frames (drums read low)
FMIN = 32.0               # just under C1: the lowest 808s and kicks
DRUM_FMAX = 600.0         # drum fundamentals sit below this (kicks, toms, 808s)
NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def wants_note(sample: dict, dur: float | None = None) -> bool:
    """Drum hits and stabs get a note (a sample trimmed to STAB_MAX_SEC or less counts);
    everything else keeps the song key."""
    dur = float(sample.get("dur_sec") or 0) if dur is None else dur
    return sample.get("mode") == "oneshot" or 0 < dur <= STAB_MAX_SEC


def note_of(y: np.ndarray, sr: int, drums: bool = False) -> dict | None:
    """{"note": "A2", "midi": 45, "cents": -12} for a steady pitch, else None. Drums only
    look between FMIN and DRUM_FMAX (kicks, toms, 808s): higher "pitches" in a drum stem
    are cymbal ring or bleed from other parts."""
    if y.ndim > 1:
        y = y.mean(axis=1)
    if sr != SR:
        y = librosa.resample(y, orig_sr=sr, target_sr=SR)
    if len(y) < 2048:
        y = np.pad(y, (0, 2048 - len(y)))
    fmax = DRUM_FMAX if drums else 2000.0
    f0, voiced, prob = librosa.pyin(y, fmin=FMIN, fmax=fmax, sr=SR, frame_length=2048, hop_length=256)
    voiced = voiced & np.isfinite(f0)
    if not voiced.any() or voiced.mean() < MIN_VOICED or float(np.mean(prob[voiced])) < MIN_CONFIDENCE:
        return None
    hz = float(np.median(f0[voiced]))
    if hz < FMIN * 1.1 or hz > fmax * 0.95:  # pinned to the search edge: not a real pitch
        return None
    pitch = librosa.hz_to_midi(f0[voiced])
    m = float(np.median(pitch))
    # most frames sit on one note; a few odd ones (the attack, an octave slip) are fine
    if float(np.mean(np.abs(pitch - m) <= 0.5)) < MIN_STEADY:
        return None
    midi = int(round(m))
    return {"note": f"{NAMES[midi % 12]}{midi // 12 - 1}", "midi": midi, "cents": int(round((m - midi) * 100))}


def note_for_span(stem: Path, start: float, end: float, drums: bool = False) -> dict | None:
    """The note of [start, end) seconds of a stem file."""
    import soundfile as sf
    sr = sf.info(str(stem)).samplerate
    y, _ = sf.read(str(stem), start=max(0, int(start * sr)), stop=int(end * sr), dtype="float32", always_2d=True)
    return note_of(y, sr, drums) if len(y) else None


def label_entries(samples_dir: Path, entries: list[dict]) -> None:
    """Add `note` (or None) to every drum hit and stab in `entries`, from its WAV."""
    for e in entries:
        if not wants_note(e):
            e.pop("note", None)
            continue
        path = samples_dir / e["file"]
        if path.is_file():
            y, sr = librosa.load(str(path), sr=SR, mono=True)
            e["note"] = note_of(y, int(sr), drums=e.get("stem") == "drums")


def label_trim(analysis_root: Path, song: str, file: str) -> dict | None:
    """Work out the note for a sample's saved trim and keep it in its mark (only short
    trims of hits and stabs get one). Returns the note or None."""
    sample = marks.load_sample(analysis_root, song, file)
    trim = marks.load(analysis_root).get(marks.key(song, file), {}).get("trim")
    note = None
    stem = marks.stem_path(sample, analysis_root)
    if trim and stem is not None and wants_note(sample, trim["end"] - trim["start"]):
        t0 = float(sample.get("start_sec") or 0)
        note = note_for_span(stem, t0 + trim["start"], t0 + trim["end"], drums=sample.get("stem") == "drums")
    marks.set_note(analysis_root, song, file, note)
    return note


def main() -> int:
    parser = argparse.ArgumentParser(description="Label drum hits and stabs with their note.")
    parser.add_argument("--all", action="store_true", required=True, help="every song in the library")
    parser.parse_args()
    root = DATA_ROOT / "analysis"
    for index_path in sorted(root.glob("*/samples/index.json")):
        index = json.loads(index_path.read_text())
        label_entries(index_path.parent, index.get("samples", []))
        tmp = index_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(index, indent=2))
        os.replace(tmp, index_path)
        named = sum(1 for e in index.get("samples", []) if e.get("note"))
        print(f"  {index_path.parent.parent.name}: {named} notes")
    for k, mark in marks.load(root).items():
        if mark.get("trim"):
            song, file = k.split("/", 1)
            label_trim(root, song, file)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
