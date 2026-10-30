"""Line the beat grid up with the hits you can hear.

librosa's beat tracker lands a steady 30-50 ms after the drum hits (it marks the peak of
its onset envelope, not where the hit starts). So samples cut on its beats start late.
`refine` fixes that in two steps:

1. Shift the whole grid by the song's typical lag to the nearest hit start.
2. Move each beat onto a hit that starts within SNAP_SEC of it.

Beats with no hit nearby stay where the shift put them, so a loose or drifting song keeps
its feel; nothing forces a straight tempo. A song with too few hits near its beats (no
drums, ambient, rubato) keeps its grid as it was.

    uv run python beatgrid.py --all   # re-align the samples already in the library
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import librosa
import numpy as np
import soundfile as sf

MATCH_SEC = 0.06      # a hit this close to a beat counts when measuring the lag
SNAP_SEC = 0.02       # after the shift, beats move onto a hit this close
MIN_MATCHED = 0.3     # share of beats that need a nearby hit before the grid is touched
MIN_MATCHES = 16
ALIGNED_SEC = 0.01    # a sample edge this close to an old beat was cut on that beat
HOP = 64
BLEED_DB = 20.0       # a drum stem this far below the loudest stem is only bleed


RISE = 0.2           # a hit starts where its level first reaches this share of its peak
PREROLL_SEC = 0.001  # cut this much before that, so the very front of the hit survives


def hit_starts(y: np.ndarray, sr: int) -> np.ndarray:
    """Where each hit starts, in seconds: librosa finds the hits, then each one moves to
    where its level starts rising (a 1 ms envelope), minus PREROLL_SEC. The onset detector
    alone lands anywhere from a few ms before to well after that point."""
    env = librosa.onset.onset_strength(y=y, sr=sr, hop_length=HOP)
    frames = librosa.onset.onset_detect(onset_envelope=env, sr=sr, hop_length=HOP, backtrack=True)
    onsets = librosa.frames_to_time(frames, sr=sr, hop_length=HOP)
    k = max(1, int(sr * 0.001))
    level = np.convolve(np.abs(y), np.ones(k) / k, mode="same")
    out = []
    ends = np.append(onsets[1:], np.inf)
    for t, nxt in zip(onsets, ends):
        # this hit's window: from just before its onset to the next hit (60 ms at most)
        a, b = max(0, int((t - 0.005) * sr)), min(len(level), int(min(t + 0.06, nxt) * sr))
        seg = level[a:b]
        if seg.size < 2 or seg.max() <= 0:
            continue
        peak = int(np.argmax(seg))
        # walk back from the peak to where the level was last below RISE of it
        below = np.nonzero(seg[:peak + 1] < RISE * seg[peak])[0]
        rise = int(below[-1]) + 1 if below.size else 0
        out.append(max(0.0, (a + rise) / sr - PREROLL_SEC))
    return np.unique(np.round(out, 5))


def attack_start(y: np.ndarray, sr: int, t: float, back: float = 0.012, ahead: float = 0.03) -> float:
    """Where the hit near `t` starts, minus PREROLL_SEC. Within `back` before and `ahead`
    after t it takes the first rise in level that's at least half as steep as the steepest
    one, then walks back to where the level first left what was ringing before it: 15% of
    the way from that bed up to the hit's peak. The level is a trailing 5 ms peak: smooth
    enough that a kick's slow wave doesn't look like rises, but it jumps the moment a hit
    arrives. The first strong rise, not the steepest, because a kick's body or a snare's
    second crack often rises harder than its click. A plain level threshold can't do this
    on a busy stem: the kit is often still ringing at 30-40% of the next hit, so it trips
    too early or the cut lands late."""
    from scipy.ndimage import maximum_filter1d
    step = max(1, int(sr * 0.00025))
    k = max(1, int(sr * 0.001))
    pad = 0.015  # audio before the window, to measure the bed the hit rises out of
    a = max(0, int((t - back - pad) * sr))
    b = min(len(y), int((t + ahead + 0.005) * sr))
    if b - a < 8 * k:
        return t
    w = 5 * k
    level = maximum_filter1d(np.abs(y[a:b]), size=w, origin=(w - 1) // 2)[::step]
    span = max(1, k // step)  # rise over 1 ms, so noise doesn't win
    rise = level[span:] - level[:-span]
    lo = max(0, int(((t - back) * sr - a) // step))
    hi = len(rise) - int(0.005 * sr // step)
    if hi <= lo or rise[lo:hi].max() <= 0:
        return t
    strong = np.nonzero(rise[lo:hi] >= 0.5 * rise[lo:hi].max())[0]
    m = lo + int(strong[0])
    while m + 1 < hi and rise[m + 1] > rise[m]:  # climb to the top of that rise
        m += 1
    peak = float(level[m:m + 2 * span + int(0.005 * sr // step)].max())
    bed = float(np.median(level[max(0, m - int(0.01 * sr // step)):max(1, m - span)]))
    below = np.nonzero(level[:m + span + 1] <= bed + 0.15 * (peak - bed))[0]
    i = int(below[-1]) + 1 if below.size else m
    return max(0.0, (a + i * step) / sr - PREROLL_SEC)


def _nearest(beats: np.ndarray, hits: np.ndarray) -> np.ndarray:
    i = np.clip(np.searchsorted(hits, beats), 1, len(hits) - 1)
    return np.where(np.abs(hits[i - 1] - beats) < np.abs(hits[i] - beats), hits[i - 1], hits[i])


def refine(beats: list[float], hits: np.ndarray) -> tuple[list[float], dict]:
    """The grid shifted onto the hits, then each beat snapped to a hit within SNAP_SEC.
    Returns (beats, info) where info says how far it moved and how much of it snapped."""
    b = np.asarray(beats, dtype=float)
    if len(b) < MIN_MATCHES or len(hits) < 2:
        return list(beats), {"lag_ms": 0.0, "snapped": 0.0, "changed": False}
    d = _nearest(b, hits) - b
    close = np.abs(d) <= MATCH_SEC
    if close.sum() < max(MIN_MATCHES, MIN_MATCHED * len(b)):
        return list(beats), {"lag_ms": 0.0, "snapped": 0.0, "changed": False}
    lag = float(np.median(d[close]))
    shifted = b + lag
    near = _nearest(shifted, hits)
    snap = np.abs(near - shifted) <= SNAP_SEC
    out = np.where(snap, near, shifted)
    # two beats snapping onto one hit (a flam, a fast fill) keep the second where it was
    dup = np.diff(out, prepend=-np.inf) <= 1e-4
    out = np.where(dup, shifted, out)
    out = np.maximum.accumulate(np.clip(out, 0, None))
    return [round(float(t), 4) for t in out], {
        "lag_ms": round(lag * 1000, 1), "snapped": round(float(snap.mean()), 2), "changed": True}


def onset_audio(stem_dir: Path) -> list[tuple[str, np.ndarray, int]]:
    """Audio to find hits in, best first: the drum stem, then the mix of every stem (for
    songs whose drums are missing, only bleed, or too sparse to line a grid up with)."""
    stems = {}
    sr = 0
    for wav in sorted(stem_dir.glob("*.wav")):
        y, sr = sf.read(str(wav), dtype="float32", always_2d=True)
        stems[wav.stem] = y.mean(axis=1)
    if not stems:
        raise FileNotFoundError(f"No stems in {stem_dir}")

    def level(y: np.ndarray) -> float:
        rms = librosa.feature.rms(y=y, frame_length=2048, hop_length=1024)[0]
        return float(20 * np.log10(np.percentile(rms, 90) + 1e-12))

    n = min(len(v) for v in stems.values())
    mix = np.sum([v[:n] for v in stems.values()], axis=0)
    real_drums = "drums" in stems and level(stems["drums"]) >= max(level(v) for v in stems.values()) - BLEED_DB
    return ([("drums", stems["drums"], sr)] if real_drums else []) + [("mix", mix, sr)]


def correct(beats: list[float], stem_dir: Path) -> tuple[list[float], dict]:
    """`refine` against the drum hits, or the mix's when the drums can't place the grid."""
    info: dict = {}
    for which, y, sr in onset_audio(stem_dir):
        out, info = refine(beats, hit_starts(y, sr))
        if info["changed"]:
            return out, info | {"from": which}
    return list(beats), info | {"from": "none"}


def _phase(rows: list[dict], beats: list[float]) -> int:
    """Which beat (0-3) started a bar on the old grid, from the bar lines the samples kept,
    so re-aligned loops still start on their downbeat."""
    b = np.asarray(beats)
    votes = [int(np.argmin(np.abs(b - (float(r["start_sec"]) + float(d["offset_sec"]))))) % 4
             for r in rows for d in r.get("downbeats_in_sample") or []]
    return max(range(4), key=votes.count) if votes else 0


def realign_song(song_dir: Path) -> dict:
    """Correct one analysed song's grid and move every sample that was cut on a beat onto
    the new grid, keeping each sample's file name. Your trims and cues keep pointing at the
    same audio. beats_raw.txt keeps the tracker's original grid, so this can run again."""
    import marks
    from chop import _downbeats, _finalize_wavs, _write_slice, load_song_stems
    from refresh_samples import find_stem_dir

    analysis = json.loads((song_dir / "analysis.json").read_text())
    stem_dir = find_stem_dir(song_dir, analysis)
    raw_path = song_dir / "beats_raw.txt"
    current = [float(v) for v in (song_dir / "beats.txt").read_text().split()]  # what samples sit on
    if not raw_path.exists():
        raw_path.write_text((song_dir / "beats.txt").read_text())
    raw = [float(v) for v in raw_path.read_text().split()]
    new, info = correct(raw, stem_dir)
    (song_dir / "beats.txt").write_text("\n".join(f"{t:.4f}" for t in new))

    index_path = song_dir / "samples" / "index.json"
    if not index_path.exists() or len(current) != len(new) or np.allclose(current, new, atol=5e-4):
        return info | {"moved": 0}
    index = json.loads(index_path.read_text())
    rows: list[dict] = index.get("samples", [])
    phase = _phase(rows, current)
    stems, sr, ctx = load_song_stems(stem_dir, song_dir, new, analysis)
    ctx.downbeats = _downbeats(new, phase)
    grid = np.asarray(current)

    def on_grid(t: float) -> int | None:
        i = int(np.argmin(np.abs(grid - t)))
        return i if abs(grid[i] - t) <= ALIGNED_SEC else None

    moved, shifts = [], []
    for r in rows:
        if r.get("mode") not in ("loop", "phrase") or r.get("stem") not in stems:
            continue
        s, e = float(r["start_sec"]), float(r["start_sec"]) + float(r["dur_sec"])
        i = on_grid(s)
        if i is None:
            continue
        j = on_grid(e)
        ns = new[i]
        ne = new[j] if j is not None else e + (ns - s)
        if abs(ns - s) < 5e-4 and abs(ne - e) < 5e-4:
            continue
        fresh = _write_slice(stems[r["stem"]], sr, ns, ne, song_dir / "samples" / r["file"], ctx=ctx,
                             stem=r["stem"], trim=False, want_fingerprint=False)
        if fresh is None:
            continue
        r.pop("downbeats_in_sample", None)
        r.update({k: v for k, v in fresh.items() if k != "file"})
        delta = float(r["start_sec"]) - s
        marks.shift(song_dir.parent, song_dir.name, r["file"], delta)
        moved.append(r)
        shifts.append(abs(delta))
    _finalize_wavs(song_dir / "samples", moved)
    tmp = index_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, indent=2))
    os.replace(tmp, index_path)
    return info | {"moved": len(moved), "mean_shift_ms": round(1000 * float(np.mean(shifts)), 1) if shifts else 0.0}


def realign_hits(song_dir: Path) -> dict:
    """Re-cut every one-hit so its file starts PREROLL_SEC before the attack (see
    attack_start), keeping its end, file name and note. Trims and cues keep pointing at
    the same audio. Running it again changes nothing."""
    import marks
    import notes
    from chop import _finalize_wavs, _write_slice, load_song_stems
    from refresh_samples import find_stem_dir

    index_path = song_dir / "samples" / "index.json"
    if not index_path.exists():
        return {"hits_moved": 0}
    index = json.loads(index_path.read_text())
    rows = [r for r in index.get("samples", []) if r.get("mode") == "oneshot"]
    if not rows:
        return {"hits_moved": 0}
    analysis = json.loads((song_dir / "analysis.json").read_text())
    beats = [float(v) for v in (song_dir / "beats.txt").read_text().split()]
    stems, sr, ctx = load_song_stems(find_stem_dir(song_dir, analysis), song_dir, beats, analysis)
    moved, shifts = [], []
    for r in rows:
        if r.get("stem") not in stems:
            continue
        s, e = float(r["start_sec"]), float(r["start_sec"]) + float(r["dur_sec"])
        ns = attack_start(stems[r["stem"]], sr, s)
        if abs(ns - s) < 0.0005:
            continue
        fresh = _write_slice(stems[r["stem"]], sr, ns, e, song_dir / "samples" / r["file"], ctx=ctx,
                             stem=r["stem"], trim=False, want_fingerprint=False)
        if fresh is None:
            continue
        r.update({k: v for k, v in fresh.items() if k != "file"})
        delta = float(r["start_sec"]) - s
        marks.shift(song_dir.parent, song_dir.name, r["file"], delta)
        moved.append(r)
        shifts.append(delta)
    notes.label_entries(song_dir / "samples", moved)
    _finalize_wavs(song_dir / "samples", moved)
    tmp = index_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, indent=2))
    os.replace(tmp, index_path)
    ms = np.round(1000 * np.array(shifts), 1)
    return {"hits_moved": len(moved), "hit_shifts_ms": ms.tolist()}


def main() -> int:
    from fs_utils import DATA_ROOT
    parser = argparse.ArgumentParser(description="Line each song's beat grid and one-hits up with its hits.")
    parser.add_argument("--all", action="store_true", required=True, help="every song in the library")
    parser.parse_args()
    for song_dir in sorted(p.parent for p in (DATA_ROOT / "analysis").glob("*/beats.txt")):
        try:
            info = realign_song(song_dir) | realign_hits(song_dir)
        except (FileNotFoundError, ValueError) as e:
            print(f"  {song_dir.name}: skipped ({e})")
            continue
        print(f"  {song_dir.name}: {info}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
