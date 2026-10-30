"""Stars, drops, trims and chains: your edits on top of the original samples.

Cipher never changes an original sample. A mark is keyed by "<song>/<file>" and holds
`star: true`, `drop: true` (a dead end: hidden, and dig never cuts there again),
`trim: {"start": s, "end": e}` and/or `chain: {"slices": N}` or `{"cues": [t]}` (how to cut
it into a Digitakt Slice machine file). Trim and cue times are seconds from the original
sample's start. They can go below 0 or past the sample, because the stem has the audio
around it.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

FILE = "_marks.json"
MIN_TRIM_SEC = 0.01
MAX_TRIM_SEC = 64.0
_LOCK = threading.Lock()


def key(song: str, file: str) -> str:
    return f"{song}/{file}"


def load_sample(analysis_root: Path, song: str, file: str) -> dict:
    """The manifest row for one sample. Raises ValueError for anything not in the library."""
    song_dir = (analysis_root / song).resolve()
    if not song or song_dir.parent != analysis_root.resolve() or not song_dir.is_dir():
        raise ValueError(f"Unknown song: {song}")
    try:
        rows = json.loads((song_dir / "samples" / "index.json").read_text())["samples"]
    except (OSError, KeyError, json.JSONDecodeError) as e:
        raise ValueError(f"No samples for {song}") from e
    for row in rows:
        if isinstance(row, dict) and row.get("file") == file:
            return {**row, "song": song}
    raise ValueError(f"Unknown sample: {song}/{file}")


def stem_path(sample: dict, analysis_root: Path) -> Path | None:
    """The full stem a sample was cut from, or None when it's gone."""
    src = Path(sample.get("source_file") or "")
    if not src.is_file():
        # the repo moved: same stem folder under this checkout
        src = analysis_root / "stems" / "htdemucs_6s" / src.parent.name / src.name
    return src if src.is_file() else None


def load(analysis_root: Path) -> dict[str, dict]:
    try:
        data = json.loads((analysis_root / FILE).read_text())
    except FileNotFoundError:
        return {}
    # a corrupt file raises: saving over it would wipe every star
    return data if isinstance(data, dict) else {}


def update(analysis_root: Path, song: str, file: str, changes: dict) -> dict:
    """Apply `star`/`drop` (bool), `trim` ({start, end}) and/or `chain` ({slices: N} or
    {cues: [seconds]}) to one sample; None resets trim or chain. Returns the sample's mark
    after the change ({} when nothing is left)."""
    sample = load_sample(analysis_root, song, file)
    with _LOCK:
        marks = load(analysis_root)
        mark = dict(marks.get(key(song, file), {}))
        for flag in ("star", "drop"):
            if flag not in changes:
                continue
            if not isinstance(changes[flag], bool):
                raise ValueError(f"{flag} must be true or false")
            if changes[flag]:
                mark[flag] = True
            else:
                mark.pop(flag, None)
        if "trim" in changes:
            trim = changes["trim"]
            mark.pop("note", None)  # the old trim's note; notes.label_trim works out the new one
            if trim is None:
                mark.pop("trim", None)
            else:
                mark["trim"] = _valid_trim(trim, sample)
        if "chain" in changes:
            chain = changes["chain"]
            if chain is None:
                mark.pop("chain", None)
            else:
                mark["chain"] = _valid_chain(chain, sample)
        if mark:
            marks[key(song, file)] = mark
        else:
            marks.pop(key(song, file), None)
        path = analysis_root / FILE
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(marks, indent=2, sort_keys=True))
        os.replace(tmp, path)
    return mark


def set_note(analysis_root: Path, song: str, file: str, note: dict | None) -> None:
    """Keep the note of a sample's trimmed span in its mark (None clears it). Only written
    by notes.label_trim, never by the browser."""
    with _LOCK:
        saved = load(analysis_root)
        mark = saved.get(key(song, file))
        if mark is None or (note is None and "note" not in mark):
            return
        if note is None:
            mark.pop("note")
        else:
            mark["note"] = note
        path = analysis_root / FILE
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(saved, indent=2, sort_keys=True))
        os.replace(tmp, path)


def shift(analysis_root: Path, song: str, file: str, delta: float) -> None:
    """The sample's start moved `delta` seconds later: move its trim and cues back by the
    same amount, so they keep pointing at the same audio in the song."""
    if not delta:
        return
    with _LOCK:
        saved = load(analysis_root)
        mark = saved.get(key(song, file))
        if not mark or not ({"trim", "chain"} & set(mark)):
            return
        if mark.get("trim"):
            mark["trim"] = {k: round(v - delta, 4) for k, v in mark["trim"].items()}
        if mark.get("chain", {}).get("cues"):
            mark["chain"] = {"cues": [round(c - delta, 4) for c in mark["chain"]["cues"]]}
        path = analysis_root / FILE
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(saved, indent=2, sort_keys=True))
        os.replace(tmp, path)


def rename(analysis_root: Path, song: str, old: str, new: str) -> None:
    """A sample's file moved (an older generation kept under samples/v<N>/): its mark follows."""
    with _LOCK:
        saved = load(analysis_root)
        mark = saved.pop(key(song, old), None)
        if mark is None:
            return
        saved[key(song, new)] = mark
        path = analysis_root / FILE
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(saved, indent=2, sort_keys=True))
        os.replace(tmp, path)


def _valid_trim(trim: object, sample: dict) -> dict:
    if not isinstance(trim, dict):
        raise ValueError("trim must be {start, end}")
    try:
        start, end = float(trim["start"]), float(trim["end"])
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError("trim must be {start, end}") from e
    if start < -float(sample.get("start_sec") or 0) - 1e-3:
        raise ValueError("trim starts before the song")
    if not MIN_TRIM_SEC <= end - start <= MAX_TRIM_SEC:
        raise ValueError("trim is too short or too long")
    return {"start": round(start, 4), "end": round(end, 4)}


GRIDS = (4, 8, 16, 32, 64)  # the Digitakt Slice machine's GRID values
MIN_CUE_GAP_SEC = 0.01


def _valid_chain(chain: object, sample: dict) -> dict:
    """{slices: N}: cut the sample into N equal slices. {cues: [t]}: cut it at each cue
    (seconds from the original sample's start, like trims); each piece gets its own slice."""
    if isinstance(chain, dict) and set(chain) == {"slices"}:
        if chain["slices"] not in GRIDS or isinstance(chain["slices"], bool):
            raise ValueError(f"slices must be one of {GRIDS}")
        return {"slices": chain["slices"]}
    if isinstance(chain, dict) and set(chain) == {"cues"} and isinstance(chain["cues"], list):
        try:
            cues = sorted(round(float(c), 4) for c in chain["cues"])
        except (TypeError, ValueError) as e:
            raise ValueError("cues must be numbers") from e
        if not 1 <= len(cues) <= GRIDS[-1] - 1:
            raise ValueError(f"use 1 to {GRIDS[-1] - 1} cues")
        if cues[0] < -float(sample.get("start_sec") or 0) or cues[-1] - cues[0] > MAX_TRIM_SEC:
            raise ValueError("cues must sit inside the song, within 64 s")
        if any(b - a < MIN_CUE_GAP_SEC for a, b in zip(cues, cues[1:])):
            raise ValueError("cues are too close together")
        return {"cues": cues}
    raise ValueError("chain must be {slices} or {cues}")


def trimmed(sample: dict, trim: dict, beats: list[float]) -> dict:
    """The sample row as if it had been cut at the trim. A trimmed loop or phrase stays
    bar-aligned only when it starts on a beat; its bar lines are every 4th beat from there."""
    sr = float(sample.get("sr") or 44100)
    t0 = float(sample.get("start_sec") or 0) + trim["start"]
    t1 = float(sample.get("start_sec") or 0) + trim["end"]
    row = {k: v for k, v in sample.items() if k not in ("downbeats_in_sample", "bars")}
    base = int(sample.get("start_sample") or round(float(sample.get("start_sec") or 0) * sr))
    row |= {"start_sec": round(t0, 4), "dur_sec": round(t1 - t0, 4), "trim": trim,
            "start_sample": base + round(trim["start"] * sr), "end_sample": base + round(trim["end"] * sr)}
    first = next((i for i, b in enumerate(beats) if abs(b - t0) <= 0.02), None)
    if first is not None and sample.get("mode") in ("loop", "phrase"):
        bar_lines = [b for b in beats[first::4] if b < t1 - 0.05]
        row["bars"] = len(bar_lines)
        row["downbeats_in_sample"] = [{"offset_sec": round(max(0.0, b - t0), 4)} for b in bar_lines]
    return row


def applied(sample: dict, mark: dict, beats: list[float]) -> dict:
    """The sample row with your mark applied: cut at its trim (whose note replaces the
    original's, so a trimmed phrase only gets a note if its trim was classified) and
    carrying its chain."""
    if mark.get("trim"):
        sample = trimmed(sample, mark["trim"], beats) | {"note": mark.get("note")}
    if mark.get("chain"):
        sample = sample | {"chain": mark["chain"]}
    return sample


def song_beats(analysis_root: Path, song: str) -> list[float]:
    try:
        return [float(v) for v in (analysis_root / song / "beats.txt").read_text().split()]
    except (OSError, ValueError):
        return []
