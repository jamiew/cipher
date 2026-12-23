"""Cut more samples from one song on demand, on top of the small curated set the first chop made.

Each action appends to <song>/samples/index.json and never touches samples already there:
  more   the next best few from one stem. Drums: a new groove plus a few different hits.
         Other stems: patterns the curated set skipped, then other bars, loudest first.
  whole  the whole stem cut into back-to-back 2-bar pieces. Vocals: every sung phrase.
  like   other takes that sound like one sample: more hits of the same drum, other bars
         closest to the same riff, other sung lines closest to the same line.
  dig    one random beat-aligned window nobody has sampled yet, from a stem that isn't
         silent there. Without a stem, any stem that isn't bleed.

    uv run python more_samples.py <song> more --stem bass
    uv run python more_samples.py <song> like --file drums/oneshots/001_t8.615_278ms.wav
    uv run python more_samples.py <song> dig
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

import librosa
import numpy as np

import lineage
from chop import GRID_LEAD_SEC, GRID_SEARCH_SEC, STEMS, ChopCtx, _compute_unified_score, _finalize_wavs, load_song_stems
from chop_strategies import (
    DRUM_HIT_MIN_DISTANCE,
    MIN_DRUM_TRANSIENT_DB,
    MIN_RMS_DBFS,
    SIMILAR_BARS,
    _bar_windows,
    _drum_hit_candidates,
    _drum_hit_features,
    _musical_candidates,
    _rms_db,
    _vocal_candidates,
    _write_candidate,
    _write_drum_hit,
    bleed_stems,
)
from notes import label_entries
from refresh_samples import ANALYSIS_ROOT, find_stem_dir, refresh

ACTIONS = ("default", "more", "whole", "like", "dig", "at")
AT_HIT_BACK_SEC = 0.3  # "at": the drum hit you just heard can start this long before the playhead
MORE_COUNT = 4  # samples per "more" click; drums give 1 groove + 3 hits
LIKE_COUNT = 4  # samples per "like" click on a hit or a vocal phrase
LIKE_SOUNDALIKES = 2  # after a loop's or phrase's grid variations, this many that sound like it
WHOLE_STEM_BARS = 2  # piece length when cutting a whole stem
SAME_CUT_SEC = 0.05  # cuts whose start and end are both this close are the same cut
DIG_BEATS = (4, 4, 8, 8, 16, 3, 5, 6, 7)  # mostly 1, 2 or 4 bars; now and then an odd length
DIG_TRIES = 300  # free windows to try before the rest of a stem counts as silent

Span = tuple[float, float]


def song_dir_for(slug: str, need_index: bool = True) -> Path:
    """The analysis folder for a song slug, or ValueError when it isn't an analysed song
    (or, with `need_index`, has no sample index yet)."""
    if not re.fullmatch(r"\w[\w.-]*", slug):
        raise ValueError("Unknown song")
    song_dir = ANALYSIS_ROOT / slug
    has = (song_dir / "samples" / "index.json") if need_index else (song_dir / "analysis.json")
    if song_dir.is_symlink() or not has.is_file():
        raise ValueError("Unknown song")
    return song_dir


def _overlaps(a: Span, b: Span) -> bool:
    """Whether two cuts share audio. Cuts on the grid sit a few ms off it (chop.write_on_grid), so
    neighbouring bars may touch by that much without counting."""
    slack = GRID_SEARCH_SEC + GRID_LEAD_SEC
    return a[0] < b[1] - slack and b[0] < a[1] - slack


def _same_cut(a: Span, b: Span) -> bool:
    return abs(a[0] - b[0]) < SAME_CUT_SEC and abs(a[1] - b[1]) < SAME_CUT_SEC


def _take(
    cands: Iterable[dict],
    taken: list[Span],
    write: Callable[[dict], dict | None],
    limit: int | None,
    clash: Callable[[Span, Span], bool] = _overlaps,
    keep: Callable[[dict, list[dict]], bool] | None = None,
) -> list[dict]:
    """Write candidates in order until `limit` are written, skipping any that clash with a
    span in `taken` (which grows as samples are written) or that `keep` rejects."""
    entries: list[dict] = []
    picked: list[dict] = []
    for c in cands:
        if limit is not None and len(entries) >= limit:
            break
        span = (c["start"], c["end"])
        if any(clash(span, t) for t in taken) or (keep is not None and not keep(c, picked)):
            continue
        if (entry := write(c)) is None:
            continue
        taken.append(span)
        picked.append(c)
        entries.append(entry)
    return entries


def _windows(stem: str, y: np.ndarray, sr: int, downbeats: list[float], out_root: Path, bars: int) -> list[dict]:
    """Every `bars`-long window that isn't silent, in song order, with its feature row
    (`feat`), how typical it is of the stem (`centrality`) and whether its start lands on
    an onset (`on_onset`)."""
    drums = stem == "drums"
    cands: list[dict] = []
    for _, Fn, rms, dist, ok in _bar_windows(stem, y, sr, downbeats, (bars,)):
        centrality = (Fn @ Fn.T).mean(axis=1)
        for i in range(len(Fn)):
            if rms[i] < MIN_RMS_DBFS:
                continue
            start, end = downbeats[i], downbeats[i + bars]
            cands.append(
                {
                    "stem": stem,
                    "start": start,
                    "end": end,
                    "rms_db": float(rms[i]),
                    "trim": False,
                    "feat": Fn[i],
                    "centrality": float(centrality[i]),
                    "on_onset": bool(ok[i]),
                    "path": out_root
                    / ("loops" if drums else "phrases")
                    / f"{bars}bar"
                    / f"{i + 1:04d}_bar{i + 1:04d}_{start:.3f}.wav",
                    "extra": {
                        "mode": "loop" if drums else "phrase",
                        "bars": bars,
                        "onset_align_ms": round(float(dist[i]) * 1000.0, 1) if np.isfinite(dist[i]) else None,
                    },
                }
            )
    return cands


def _hits(y: np.ndarray, sr: int, out_root: Path) -> list[dict]:
    """Drum hits with a real transient, strongest first."""
    cands = [
        c for c in _drum_hit_candidates(y, sr) if c["feat"] is not None and c["transient_db"] >= MIN_DRUM_TRANSIENT_DB
    ]
    for c in cands:
        c["path"] = out_root / "oneshots" / f"more_t{c['start']:.3f}_{{ms}}ms.wav"
    return cands


def _span_feats(y: np.ndarray, sr: int, spans: list[Span]) -> np.ndarray:
    """Unit-norm MFCC mean per span, without MFCC 0 (loudness) and centered on the spans'
    mean, so the cosine between rows says how alike two spans sound."""
    hop = 512
    mfcc = librosa.feature.mfcc(y=y, sr=sr, n_mfcc=13, hop_length=hop)[1:]
    F = np.zeros((len(spans), mfcc.shape[0]), dtype=np.float32)
    for k, (a, b) in enumerate(spans):
        f0 = int(a * sr) // hop
        F[k] = mfcc[:, f0 : max(f0 + 1, int(b * sr) // hop)].mean(axis=1)
    F -= F.mean(axis=0)
    return F / (np.linalg.norm(F, axis=1, keepdims=True) + 1e-9)


class _Cutter:
    """One stem of one song, plus the spans its samples already cover (hits and longer
    spans are tracked apart, so a drum hit never blocks a groove over the same beat)."""

    def __init__(self, stem: str, y: np.ndarray, sr: int, ctx: ChopCtx, out_root: Path, existing: list[dict]):
        self.stem, self.y, self.sr, self.ctx, self.out_root = stem, y, sr, ctx, out_root
        self.hits: list[Span] = []
        self.spans: list[Span] = []
        for e in existing:
            if e.get("stem") == stem:
                span = (float(e["start_sec"]), float(e["start_sec"]) + float(e["dur_sec"]))
                (self.hits if e.get("mode") == "oneshot" else self.spans).append(span)

    def write_span(self, c: dict) -> dict | None:
        return _write_candidate(c, self.y, self.sr, self.ctx)

    def write_hit(self, c: dict) -> dict | None:
        return _write_drum_hit(c, self.stem, self.y, self.y, self.sr, c["path"], self.ctx)

    def windows(self, bars: int) -> list[dict]:
        return _windows(self.stem, self.y, self.sr, self.ctx.downbeats, self.out_root, bars)

    def more(self) -> list[dict]:
        if self.stem == "drums":
            grooves = [c for c in self.windows(2) if c["on_onset"]]
            kept = [c["feat"] for c in grooves if any(_same_cut((c["start"], c["end"]), t) for t in self.spans)]
            # grooves unlike every kept one first, then other takes of a kept groove
            grooves.sort(key=lambda c: (any(float(c["feat"] @ f) > SIMILAR_BARS for f in kept), -c["centrality"]))
            entries = _take(grooves, self.spans, self.write_span, 1)

            def distinct(c: dict, picked: list[dict]) -> bool:
                return all(np.linalg.norm(c["feat"] - p["feat"]) >= DRUM_HIT_MIN_DISTANCE for p in picked)

            return entries + _take(
                _hits(self.y, self.sr, self.out_root),
                self.hits,
                self.write_hit,
                MORE_COUNT - len(entries),
                keep=distinct,
            )
        if self.stem == "vocals":
            return _take(_vocal_candidates(self.y, self.sr, self.out_root), self.spans, self.write_span, MORE_COUNT)

        def ranked() -> Iterator[dict]:
            # the patterns curate_song ranks, then any other bar, loudest first (built only if needed)
            yield from sorted(
                _musical_candidates(self.stem, self.y, self.sr, self.ctx.downbeats, self.out_root),
                key=lambda c: (c["one_off"], -c["own_score"]),
            )
            yield from sorted((c for c in self.windows(WHOLE_STEM_BARS) if c["on_onset"]), key=lambda c: -c["rms_db"])

        return _take(ranked(), self.spans, self.write_span, MORE_COUNT)

    def whole(self) -> list[dict]:
        if self.stem == "vocals":
            phrases = sorted(_vocal_candidates(self.y, self.sr, self.out_root), key=lambda c: c["start"])
            return _take(phrases, self.spans, self.write_span, None)
        # back to back on the bar grid, restarting after silent stretches. Only an identical
        # cut already there is skipped, so a 1- or 4-bar sample doesn't leave a hole.
        grid: list[dict] = []
        for c in self.windows(WHOLE_STEM_BARS):
            if not grid or c["start"] >= grid[-1]["end"] - SAME_CUT_SEC:
                grid.append(c)
        return _take(grid, self.spans, self.write_span, None, clash=_same_cut)

    def like(self, target: dict) -> list[dict]:
        mode = target.get("mode")
        t0 = float(target["start_sec"])
        t1 = t0 + float(target["dur_sec"])
        if mode == "oneshot" and self.stem == "drums":
            want = _drum_hit_features(self.y[int(t0 * self.sr) : int(t1 * self.sr)], self.sr)
            hits = sorted(_hits(self.y, self.sr, self.out_root), key=lambda c: float(np.linalg.norm(c["feat"] - want)))
            return _take(hits, self.hits, self.write_hit, LIKE_COUNT)
        if mode in ("loop", "phrase"):
            bars = int(target.get("bars") or 1)
            downs = self.ctx.downbeats
            if not downs:
                return []
            i = min(range(len(downs)), key=lambda k: abs(downs[k] - t0))
            # variations on the bar grid first: the same length just before and after, then half and double
            # length from the same bar line (a 2-bar loop gives 2 bars either side, 1 bar and 4 bars)
            plan = [(i - bars, bars), (i + bars, bars), (i, max(1, bars // 2)), (i, bars * 2)]
            by_len = {n: {round(c["start"], 4): c for c in self.windows(n)} for n in {n for _, n in plan}}
            near = [c for j, n in plan if 0 <= j < len(downs) and (c := by_len[n].get(round(downs[j], 4)))]
            entries = _take(near, self.spans, self.write_span, None, clash=_same_cut)
            # then a couple that sound like it from elsewhere in the song
            every = list(by_len[bars].values())
            if not every:
                return entries
            want = min(every, key=lambda c: abs(c["start"] - t0))["feat"]
            ranked = sorted((c for c in every if c["on_onset"]), key=lambda c: -float(c["feat"] @ want))
            return entries + _take(ranked, self.spans, self.write_span, LIKE_SOUNDALIKES)
        if mode == "vocal_phrase":
            phrases = _vocal_candidates(self.y, self.sr, self.out_root)
            if not phrases:
                return []
            F = _span_feats(self.y, self.sr, [(c["start"], c["end"]) for c in phrases] + [(t0, t1)])
            order = np.argsort(-(F[:-1] @ F[-1]), kind="stable")
            return _take([phrases[i] for i in order], self.spans, self.write_span, LIKE_COUNT)
        raise ValueError(f"Can't find more like a {mode} sample")

    def dig(self, rng: random.Random) -> list[dict]:
        """One random window that overlaps nothing already cut from this stem (dropped samples
        count, so dead ends stay dug) and isn't silent. Whole bars start on a downbeat, so they
        can loop; odd lengths start on any beat, for weirder loops."""
        beats, downbeats = self.ctx.beats, set(self.ctx.downbeats)
        # Every window that's still free, in a random order weighted like one draw of a length from
        # DIG_BEATS and then a start beat, so a nearly dug stem still finds its last gaps.
        share: Counter[int] = Counter(DIG_BEATS)
        free = [
            (n, i)
            for n in share
            for i in range(len(beats) - n)
            if not (n % 4 == 0 and beats[i] not in downbeats)
            and not any(_overlaps((beats[i], beats[i + n]), t) for t in self.spans)
        ]
        free.sort(key=lambda w: rng.random() ** ((len(beats) - w[0]) / share[w[0]]), reverse=True)
        for n, i in free[:DIG_TRIES]:
            start, end = beats[i], beats[i + n]
            bars = n // 4 if n % 4 == 0 else None
            rms = _rms_db(self.y, self.sr, start, end)
            if rms < MIN_RMS_DBFS:
                continue
            c = {
                "stem": self.stem,
                "start": start,
                "end": end,
                "rms_db": rms,
                "trim": False,
                "path": self.out_root / "dug" / f"t{start:.3f}_{n}beats.wav",
                "extra": {"mode": "loop" if bars and self.stem == "drums" else "phrase", "bars": bars, "beats": n},
            }
            if (entry := self.write_span(c)) is not None:
                return [entry]
        return []

    def at(self, t: float) -> list[dict]:
        """Samples where you were listening at `t` seconds: 1- and 2-bar cuts from the bar
        line at or before t, plus the drum hit you just heard (drums) or the sung phrase
        around t (vocals). Overlapping what's already there is fine; the very same cut isn't."""
        entries: list[dict] = []
        if self.stem == "drums":
            hits = [
                c
                for c in _hits(self.y, self.sr, self.out_root)
                if t - AT_HIT_BACK_SEC <= c["start"] <= t + SAME_CUT_SEC
            ]
            if hits:
                latest = max(hits, key=lambda c: c["start"])
                entries += _take([latest], self.hits, self.write_hit, 1, clash=_same_cut)
        if self.stem == "vocals":
            around = [
                c
                for c in _vocal_candidates(self.y, self.sr, self.out_root)
                if c["start"] <= t + SAME_CUT_SEC and c["end"] >= t
            ]
            entries += _take(around[:1], self.spans, self.write_span, 1, clash=_same_cut)
        bar = max((d for d in self.ctx.downbeats if d <= t + SAME_CUT_SEC), default=None)
        if bar is not None:
            for bars in (1, 2):
                here = [c for c in self.windows(bars) if abs(c["start"] - bar) < 1e-6]
                entries += _take(here, self.spans, self.write_span, 1, clash=_same_cut)
        return entries


def add_samples(
    slug: str, action: str, stem: str | None = None, file: str | None = None, at: float | None = None
) -> list[dict]:
    """Run one action on one song and append what it cuts to the song's sample index.
    `default` replaces the samples with the usual curated set from every stem (for songs
    whose first chop never ran); `more` and `whole` need a stem; `like` needs a sample file;
    `dig` takes an optional stem; `at` needs a stem and a time in the song. Returns the new
    index rows (empty when there's nothing left)."""
    if action not in ACTIONS:
        raise ValueError(f"Unknown action {action!r}")
    if action == "default":
        song_dir = song_dir_for(slug, need_index=False)
        refresh(song_dir)
        return json.loads((song_dir / "samples" / "index.json").read_text())["samples"]
    song_dir = song_dir_for(slug)
    samples_dir = song_dir / "samples"
    index_path = samples_dir / "index.json"
    index = json.loads(index_path.read_text())
    existing: list[dict] = index.get("samples", [])
    target = None
    if action == "like":
        target = next((e for e in existing if e.get("file") == file), None)
        if target is None:
            raise ValueError("Unknown sample")
        stem = target.get("stem")
    analysis = json.loads((song_dir / "analysis.json").read_text())
    stem_dir = find_stem_dir(song_dir, analysis)
    dig_anywhere = action == "dig" and not stem
    if not dig_anywhere and (stem not in STEMS or not (stem_dir / f"{stem}.wav").is_file()):
        raise ValueError("Unknown stem")
    beats = [float(v) for v in (song_dir / "beats.txt").read_text().split()]

    stems, sr, ctx = load_song_stems(stem_dir, song_dir, beats, analysis)
    if action == "dig":
        rng = random.Random()
        if dig_anywhere:
            bleed = bleed_stems(stems)
            order = [s for s in stems if s not in bleed]
            rng.shuffle(order)
        else:
            order = [str(stem)]
        entries = []
        for s in order:  # the first stem with something left to dig
            if entries := _Cutter(s, stems[s], sr, ctx, samples_dir / s, existing).dig(rng):
                break
    else:
        cutter = _Cutter(str(stem), stems[str(stem)], sr, ctx, samples_dir / str(stem), existing)
        if action == "at":
            if not isinstance(at, (int, float)) or isinstance(at, bool) or not 0 <= at <= len(stems[str(stem)]) / sr:
                raise ValueError("at must be a time in the song, in seconds")
            entries = cutter.at(float(at))
            if not entries:
                m, s = divmod(int(at), 60)
                raise ValueError(f"Nothing new to cut in {stem} at {m}:{s:02d}")
        else:
            entries = cutter.like(target) if target is not None else getattr(cutter, action)()

    gen = max((lineage.generation(r) for r in existing), default=1)
    for e in entries:
        e["file"] = str(Path(e["file"]).relative_to(samples_dir))
        e["added_by"] = action
        e["generation"] = gen  # cuts made now belong to the song's newest set
        if target is not None:
            e["like_of"] = target["file"]
    _compute_unified_score(entries)
    label_entries(samples_dir, entries)
    _finalize_wavs(samples_dir, entries)
    rows = [{k: v for k, v in e.items() if not k.startswith("_")} for e in entries]
    index["samples"] = existing + rows
    index["n_samples"] = len(index["samples"])
    tmp = index_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, indent=2))
    os.replace(tmp, index_path)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Cut more samples from one analysed song.")
    parser.add_argument("song", help="folder name under analysis/")
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--stem", help="stem for more/whole")
    parser.add_argument("--file", help="sample file (as in samples/index.json) for like")
    args = parser.parse_args()
    rows = add_samples(args.song, args.action, stem=args.stem, file=args.file)
    for r in rows:
        print(f"  + {r['file']}  ({r['dur_sec']:.2f}s at {r['start_sec']:.2f}s)")
    print(f"{len(rows)} new samples")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
