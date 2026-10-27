"""Stars, drops and trims: your edits on top of the original samples.

Cipher never changes an original sample. A mark is keyed by "<song>/<file>" and holds
`star: true`, `drop: true` (a dead end: hidden, and dig never cuts there again) and/or
`trim: {"start": s, "end": e}`. Trim times are seconds from the original sample's start.
`start` can be negative and `end` can run past the sample, because the stem has the
audio around it.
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
    """Apply `star`/`drop` (bool) and/or `trim` ({start, end} or None to reset) to one sample.
    Returns the sample's mark after the change ({} when nothing is left)."""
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
            if trim is None:
                mark.pop("trim", None)
            else:
                mark["trim"] = _valid_trim(trim, sample)
        if mark:
            marks[key(song, file)] = mark
        else:
            marks.pop(key(song, file), None)
        path = analysis_root / FILE
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(marks, indent=2, sort_keys=True))
        os.replace(tmp, path)
    return mark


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


def song_beats(analysis_root: Path, song: str) -> list[float]:
    try:
        return [float(v) for v in (analysis_root / song / "beats.txt").read_text().split()]
    except (OSError, ValueError):
        return []
