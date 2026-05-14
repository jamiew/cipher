"""Auto-chop stems into a sample library: grid slices, transient one-shots, and detected loops.
Plus a curated 'highlights' layer that selects the best/most-novel samples per song."""

import json
import os
import shutil
import time
from contextlib import contextmanager
from pathlib import Path

import librosa
import numpy as np
import soundfile as sf

# stems we expect from htdemucs_6s
STEMS = ["drums", "bass", "vocals", "guitar", "piano", "other"]

# per-stem max one-shot duration (seconds)
ONESHOT_MAX = {
    "drums": 0.5,
    "bass": 1.0,
    "vocals": 1.5,
    "guitar": 1.5,
    "piano": 1.5,
    "other": 1.5,
}

ONESHOT_CAP = 500           # don't write more than this many oneshots per stem
SILENCE_DBFS = -50.0        # drop slices quieter than this
FADE_MS = 5.0
LOOP_CANDIDATES = [2, 4, 8]   # bar lengths to search
LOOP_TOP_K = 10             # keep top-K loops per stem per length
BACKTRACK_MAX_MS = 30.0     # cap onset backtrack so we don't land in previous-note decay
PREROLL_TRIM_MS = 80.0      # look in first N ms for the real peak when trimming pre-roll
PREROLL_DROP_DB = 20.0      # trim leading audio if it's this much quieter than the peak


@contextmanager
def _timer(label: str, sink: dict | None = None, key: str | None = None):
    t0 = time.perf_counter()
    yield
    dt = time.perf_counter() - t0
    if sink is not None and key is not None:
        sink[key] = sink.get(key, 0.0) + dt
    print(f"      {label:<22} {dt:6.2f}s")


def _db_rms(y: np.ndarray) -> float:
    rms = float(np.sqrt(np.mean(y.astype(np.float64) ** 2)) + 1e-12)
    return 20.0 * np.log10(rms)


def _apply_fade(y: np.ndarray, sr: int) -> np.ndarray:
    n = int(sr * FADE_MS / 1000.0)
    if n <= 0 or y.shape[0] < 2 * n:
        return y
    ramp = np.linspace(0.0, 1.0, n, dtype=y.dtype)
    out = y.copy()
    if out.ndim == 1:
        out[:n] *= ramp
        out[-n:] *= ramp[::-1]
    else:
        out[:n] *= ramp[:, None]
        out[-n:] *= ramp[::-1, None]
    return out


def _trim_preroll(chunk: np.ndarray, sr: int) -> tuple[np.ndarray, int]:
    """Trim leading quiet samples if the chunk doesn't start near its initial peak.
    Returns (trimmed_chunk, n_samples_trimmed)."""
    look = min(int(sr * PREROLL_TRIM_MS / 1000.0), chunk.shape[0] // 2)
    if look < 8:
        return chunk, 0
    head = np.abs(chunk[:look])
    peak_idx = int(np.argmax(head))
    peak = float(head[peak_idx])
    if peak <= 1e-6:
        return chunk, 0
    drop = 10 ** (-PREROLL_DROP_DB / 20.0)
    # walk backward from the peak; find the first sample (going forward from 0)
    # that crosses peak*drop. Trim everything before it.
    threshold = peak * drop
    # earliest sample at-or-above threshold in [0, peak_idx]
    above = np.where(head[:peak_idx + 1] >= threshold)[0]
    if above.size == 0:
        return chunk, 0
    cut = int(above[0])
    # keep a tiny lead-in (2ms) so the attack doesn't get clipped
    cut = max(0, cut - int(sr * 0.002))
    return chunk[cut:], cut


def _write_slice(y: np.ndarray, sr: int, start_s: float, end_s: float, path: Path, trim: bool = True) -> dict | None:
    """Write a slice if it passes the silence gate. Returns manifest entry or None."""
    s0 = max(0, int(start_s * sr))
    s1 = min(y.shape[0], int(end_s * sr))
    if s1 - s0 < int(sr * 0.02):  # < 20ms — too short
        return None
    chunk = y[s0:s1]
    if _db_rms(chunk) < SILENCE_DBFS:
        return None
    trimmed = 0
    if trim:
        chunk, trimmed = _trim_preroll(chunk, sr)
    chunk = _apply_fade(chunk, sr)
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), chunk, sr)
    return {
        "file": str(path),
        "start_sec": round((s0 + trimmed) / sr, 4),
        "dur_sec": round(chunk.shape[0] / sr, 4),
    }


def _downbeats(beat_times: list[float], phase: int = 0) -> list[float]:
    """4/4 downbeats: every 4th beat starting from `phase` (0..3)."""
    return [beat_times[i] for i in range(phase, len(beat_times), 4)]


def _pick_grid_phase(drums_y: np.ndarray, sr: int, beats: list[float]) -> int:
    """Pick the phase offset (0..3) that maximizes onset-strength at downbeat positions
    in the drum stem. Falls back to 0 if drums are silent or sparse."""
    if len(beats) < 8:
        return 0
    env = librosa.onset.onset_strength(y=drums_y, sr=sr)
    hop = 512  # librosa default
    n_frames = env.shape[0]
    best_phase, best_score = 0, -np.inf
    for phase in range(4):
        dbs = beats[phase::4]
        frames = np.clip([int(t * sr / hop) for t in dbs], 0, n_frames - 1)
        score = float(np.mean(env[frames])) if len(frames) else -np.inf
        if score > best_score:
            best_score, best_phase = score, phase
    return best_phase


def _clamped_backtrack(y_mono: np.ndarray, sr: int, onset_frames: np.ndarray) -> np.ndarray:
    """Like librosa.onset.onset_backtrack but only looks back up to BACKTRACK_MAX_MS.
    Walks back from each onset frame, stopping at the local energy minimum within the window."""
    hop = 512
    max_lookback_frames = max(1, int(sr * BACKTRACK_MAX_MS / 1000.0 / hop))
    # sample-level abs envelope smoothed to hop grid
    rms = librosa.feature.rms(y=y_mono, hop_length=hop, frame_length=2048)[0]
    out = []
    for f in onset_frames:
        f = int(f)
        lo = max(0, f - max_lookback_frames)
        window = rms[lo:f + 1]
        if window.size == 0:
            out.append(f)
            continue
        out.append(lo + int(np.argmin(window)))
    return np.array(out, dtype=int)


def _grid_chops(stem_name: str, y: np.ndarray, sr: int, beats: list[float], downbeats: list[float], out_root: Path) -> list[dict]:
    entries: list[dict] = []

    # 1-beat slices
    for i in range(len(beats) - 1):
        path = out_root / "grid" / "beat" / f"{i+1:04d}_beat{i+1:04d}_{beats[i]:.3f}.wav"
        e = _write_slice(y, sr, beats[i], beats[i + 1], path)
        if e:
            e.update({"stem": stem_name, "mode": "grid", "grid": "beat"})
            entries.append(e)

    # bar-aligned slices: 1, 2, 4 bars
    for bars in (1, 2, 4):
        sub = f"{bars}bar"
        n = len(downbeats)
        for i in range(n - bars):
            start = downbeats[i]
            end = downbeats[i + bars]
            path = out_root / "grid" / sub / f"{i+1:04d}_bar{i+1:04d}_{start:.3f}.wav"
            e = _write_slice(y, sr, start, end, path)
            if e:
                e.update({"stem": stem_name, "mode": "grid", "grid": sub, "bars": bars})
                entries.append(e)
    return entries


def _oneshot_chops(stem_name: str, y: np.ndarray, sr: int, out_root: Path) -> list[dict]:
    y_mono = y if y.ndim == 1 else y.mean(axis=1)
    hop = 512
    env = librosa.onset.onset_strength(y=y_mono, sr=sr, hop_length=hop)
    raw_frames = librosa.onset.onset_detect(onset_envelope=env, sr=sr, hop_length=hop, backtrack=False)
    if raw_frames.size == 0:
        return []
    # rank by transient strength so we keep the best ones when capped
    strengths = env[np.clip(raw_frames, 0, env.shape[0] - 1)]
    order = np.argsort(-strengths)
    keep_idx = sorted(order[:ONESHOT_CAP * 2])  # over-collect; some will fail silence gate
    raw_frames = raw_frames[keep_idx]
    strengths = strengths[keep_idx]
    cut_frames = _clamped_backtrack(y_mono, sr, raw_frames)
    cut_times = librosa.frames_to_time(cut_frames, sr=sr, hop_length=hop)
    onset_times = librosa.frames_to_time(raw_frames, sr=sr, hop_length=hop)

    max_len = ONESHOT_MAX.get(stem_name, 1.0)
    duration = y.shape[0] / sr
    # sort by onset time for next-onset boundary calc
    order_t = np.argsort(cut_times)
    cut_times = cut_times[order_t]
    onset_times = onset_times[order_t]
    strengths = strengths[order_t]
    entries: list[dict] = []
    for i, t in enumerate(cut_times):
        if len(entries) >= ONESHOT_CAP:
            break
        next_t = cut_times[i + 1] if i + 1 < len(cut_times) else duration
        end = min(next_t, float(onset_times[i]) + max_len)
        ms = int((end - float(t)) * 1000)
        path = out_root / "oneshots" / f"{i+1:04d}_t{t:.3f}_{ms}ms.wav"
        e = _write_slice(y, sr, float(t), float(end), path)
        if e:
            e.update({"stem": stem_name, "mode": "oneshot", "strength": round(float(strengths[i]), 4)})
            entries.append(e)
    return entries


def _bar_features(y_mono: np.ndarray, sr: int, downbeats: list[float]) -> np.ndarray:
    """Per-bar MFCC+chroma mean. Empty bars get zero vectors."""
    feats: list[np.ndarray | None] = []
    for i in range(len(downbeats) - 1):
        s0 = int(downbeats[i] * sr)
        s1 = int(downbeats[i + 1] * sr)
        if s1 - s0 < sr * 0.1:
            feats.append(None)
            continue
        seg = y_mono[s0:s1]
        mfcc = librosa.feature.mfcc(y=seg, sr=sr, n_mfcc=13).mean(axis=1)
        chroma = librosa.feature.chroma_cqt(y=seg, sr=sr).mean(axis=1)
        feats.append(np.concatenate([mfcc, chroma]))
    dim = next((f.shape[0] for f in feats if f is not None), 25)
    return np.stack([f if f is not None else np.zeros(dim) for f in feats])


def _loop_chops(stem_name: str, y: np.ndarray, sr: int, downbeats: list[float], out_root: Path) -> list[dict]:
    if len(downbeats) < max(LOOP_CANDIDATES) + 2:
        return []
    y_mono = y if y.ndim == 1 else y.mean(axis=1)
    feats = _bar_features(y_mono, sr, downbeats)
    norms = np.linalg.norm(feats, axis=1, keepdims=True) + 1e-9
    feats_n = feats / norms
    sim = feats_n @ feats_n.T
    n_bars = sim.shape[0]

    # global inner-variance normalizer: per-bar distance from the song's mean feature.
    # used to reward "musically distinct" bars over sustained drones.
    mean_feat = feats.mean(axis=0, keepdims=True)
    bar_distinctiveness = np.linalg.norm(feats - mean_feat, axis=1)
    if bar_distinctiveness.max() > 1e-9:
        bar_distinctiveness = bar_distinctiveness / bar_distinctiveness.max()
    else:
        bar_distinctiveness = np.zeros(n_bars)

    entries: list[dict] = []
    seen_ranges: list[tuple[int, int]] = []

    for L in LOOP_CANDIDATES:
        if n_bars < 2 * L:
            continue
        scores = []
        for i in range(n_bars - L):
            # similarity to repeat positions (i+L, i+2L, ...)
            repeats = []
            for off in range(L, n_bars - i - L + 1, L):
                block = sim[i:i + L, i + off:i + off + L]
                if block.size:
                    repeats.append(float(np.mean(np.diag(block))))
            if not repeats:
                continue
            repeat_score = float(np.mean(repeats))
            n_reps = len(repeats)
            # distinctiveness: are the bars in this loop musically interesting?
            loop_distinctiveness = float(np.mean(bar_distinctiveness[i:i + L]))
            # contrast: low avg similarity to NON-repeat bars (so the loop stands out from rest)
            mask = np.ones(n_bars, dtype=bool)
            for off in range(0, n_bars - i, L):
                lo, hi = i + off, min(n_bars, i + off + L)
                if lo < n_bars:
                    mask[lo:hi] = False
            off_repeat = sim[i:i + L][:, mask]
            contrast = 1.0 - float(np.mean(off_repeat)) if off_repeat.size else 0.0
            # combined: repetition AND musical content AND contrast against the rest
            final = repeat_score * (0.3 + 0.7 * loop_distinctiveness) * max(0.0, contrast + 0.5)
            scores.append((i, final, repeat_score, n_reps, loop_distinctiveness, contrast))
        scores.sort(key=lambda x: x[1], reverse=True)

        picks = 0
        for i, final, repeat_score, n_reps, distinct, contrast in scores:
            if picks >= LOOP_TOP_K:
                break
            rng = (i, i + L)
            if any(not (rng[1] <= a or rng[0] >= b) for a, b in seen_ranges):
                continue
            start = downbeats[i]
            end = downbeats[i + L]
            score_str = f"{int(round(final * 100)):03d}"
            path = out_root / "loops" / f"{picks+1:03d}_{L}bar_{start:.3f}_score{score_str}.wav"
            e = _write_slice(y, sr, start, end, path, trim=False)
            if e:
                e.update({
                    "stem": stem_name, "mode": "loop", "bars": L,
                    "score": round(final, 4),
                    "repeat_score": round(repeat_score, 4),
                    "distinctiveness": round(distinct, 4),
                    "contrast": round(contrast, 4),
                    "n_repeats": n_reps,
                })
                entries.append(e)
                seen_ranges.append(rng)
                picks += 1
    return entries


def _relink(src: Path, dst: Path) -> None:
    """Symlink dst → src (relative). Falls back to copy on platforms without symlink support."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    try:
        rel = os.path.relpath(src, dst.parent)
        os.symlink(rel, dst)
    except OSError:
        shutil.copy2(src, dst)


def _farthest_point_pick(feats: np.ndarray, scores: np.ndarray, k: int) -> list[int]:
    """Pick k indices that maximize a tradeoff between high score and feature-space spread.
    Greedy: start with highest score, then iteratively pick the one maximizing score + 0.5 * min-distance to picked."""
    if feats.shape[0] == 0:
        return []
    k = min(k, feats.shape[0])
    picked = [int(np.argmax(scores))]
    s_norm = (scores - scores.min()) / (scores.max() - scores.min() + 1e-9)
    while len(picked) < k:
        d = np.full(feats.shape[0], np.inf)
        for p in picked:
            di = np.linalg.norm(feats - feats[p], axis=1)
            d = np.minimum(d, di)
        if d.max() > 0:
            d_norm = d / d.max()
        else:
            d_norm = d
        combined = s_norm + 0.5 * d_norm
        for p in picked:
            combined[p] = -np.inf
        nxt = int(np.argmax(combined))
        if combined[nxt] == -np.inf:
            break
        picked.append(nxt)
    return picked


def _highlights(out_dir: Path, manifest: list[dict], stem_dir: Path, n_sections: int = 6) -> list[dict]:
    """Curate a 'highlights/' folder by symlinking the best samples back into themed subdirs.
    Returns a manifest subset describing each highlight + the reason it was picked."""
    if not manifest:
        return []
    hl_root = out_dir / "highlights"
    if hl_root.exists():
        shutil.rmtree(hl_root)
    hl_root.mkdir(parents=True, exist_ok=True)

    picks: list[dict] = []

    def add(entry: dict, category: str, label: str, reason: str) -> None:
        src = out_dir / entry["file"]
        if not src.exists():
            return
        dst = hl_root / category / f"{label}.wav"
        _relink(src, dst)
        picks.append({
            **entry,
            "highlight_category": category,
            "highlight_label": label,
            "highlight_reason": reason,
            "highlight_file": str(dst.relative_to(out_dir)),
        })

    # song duration: max start+dur in manifest
    duration = max(e["start_sec"] + e["dur_sec"] for e in manifest)
    section_bounds = [(duration * i / n_sections, duration * (i + 1) / n_sections) for i in range(n_sections)]

    # 1) one drum loop per song section: best-scoring loop overlapping that window
    drum_loops = [e for e in manifest if e.get("mode") == "loop" and e.get("stem") == "drums"]
    for idx, (a, b) in enumerate(section_bounds):
        candidates = [e for e in drum_loops if a <= e["start_sec"] < b]
        if not candidates:
            continue
        best = max(candidates, key=lambda e: e["score"])
        add(best, "drum_loops_by_section",
            f"section{idx+1:02d}_{best['bars']}bar_{best['start_sec']:.2f}",
            f"best drum loop in section {idx+1}/{n_sections}")

    # 2) signature loop per stem: top-scored loop overall (across bar lengths)
    by_stem: dict[str, list[dict]] = {}
    for e in manifest:
        if e.get("mode") == "loop":
            by_stem.setdefault(e["stem"], []).append(e)
    for stem, loops in by_stem.items():
        best = max(loops, key=lambda e: e["score"])
        add(best, "signature_loops",
            f"{stem}_{best['bars']}bar_{best['start_sec']:.2f}_score{int(best['score']*100):03d}",
            f"top-scored loop for {stem}")

    # 3) diverse oneshots per stem: 8 per stem via farthest-point sampling on MFCC
    sr_default = 22050
    for stem in STEMS:
        shots = [e for e in manifest if e.get("mode") == "oneshot" and e.get("stem") == stem]
        if len(shots) < 3:
            continue
        # extract a quick MFCC fingerprint for each
        feats = []
        keep_shots = []
        for e in shots:
            p = out_dir / e["file"]
            try:
                y, sr = sf.read(str(p), always_2d=False)
            except Exception:
                continue
            if y.ndim > 1:
                y = y.mean(axis=1)
            if y.shape[0] < int(sr * 0.05):
                continue
            mfcc = librosa.feature.mfcc(y=y.astype(np.float32), sr=sr, n_mfcc=13).mean(axis=1)
            feats.append(mfcc)
            keep_shots.append(e)
            sr_default = sr
        if len(feats) < 3:
            continue
        feats_arr = np.stack(feats)
        scores_arr = np.array([e.get("strength", 0.0) for e in keep_shots])
        idxs = _farthest_point_pick(feats_arr, scores_arr, k=8)
        # also stash for global-novelty pass below
        for rank, j in enumerate(idxs):
            e = keep_shots[j]
            add(e, f"oneshots_{stem}",
                f"{rank+1:02d}_t{e['start_sec']:.2f}",
                f"diverse oneshot from {stem} (farthest-point pick)")

    # 4) "most novel" moments globally: oneshots farthest from their stem's mean MFCC
    novel_picks: list[tuple[float, dict]] = []
    for stem in STEMS:
        shots = [e for e in manifest if e.get("mode") == "oneshot" and e.get("stem") == stem]
        if len(shots) < 5:
            continue
        feats = []
        keep = []
        for e in shots:
            p = out_dir / e["file"]
            try:
                y, sr = sf.read(str(p), always_2d=False)
            except Exception:
                continue
            if y.ndim > 1:
                y = y.mean(axis=1)
            if y.shape[0] < int(sr * 0.05):
                continue
            mfcc = librosa.feature.mfcc(y=y.astype(np.float32), sr=sr, n_mfcc=13).mean(axis=1)
            feats.append(mfcc)
            keep.append(e)
        if len(feats) < 5:
            continue
        feats_arr = np.stack(feats)
        mean = feats_arr.mean(axis=0)
        dists = np.linalg.norm(feats_arr - mean, axis=1)
        for d, e in zip(dists, keep):
            novel_picks.append((float(d), e))
    novel_picks.sort(key=lambda x: -x[0])
    for rank, (d, e) in enumerate(novel_picks[:8]):
        add(e, "novel_moments",
            f"{rank+1:02d}_{e['stem']}_t{e['start_sec']:.2f}",
            f"unusual sound (distance {d:.2f} from {e['stem']} mean)")

    # 5) vocal phrases: vocal oneshots ≥0.4s with the highest dur × strength
    vocal_shots = [e for e in manifest if e.get("mode") == "oneshot" and e.get("stem") == "vocals" and e["dur_sec"] >= 0.4]
    vocal_shots.sort(key=lambda e: -(e["dur_sec"] * (e.get("strength", 0.0) + 0.1)))
    for rank, e in enumerate(vocal_shots[:8]):
        add(e, "vocal_phrases",
            f"{rank+1:02d}_t{e['start_sec']:.2f}_{int(e['dur_sec']*1000)}ms",
            f"long vocal phrase ({e['dur_sec']:.2f}s)")

    (hl_root / "highlights.json").write_text(json.dumps({"n_highlights": len(picks), "picks": picks}, indent=2))
    return picks


def chop_stems(stem_dir: Path, out_dir: Path, beat_times: list[float], modes: set[str]) -> Path:
    """Slice each stem in stem_dir into samples/ subdirs by mode. Writes index.json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    t_total = time.perf_counter()
    timings: dict = {"per_stem": {}, "totals": {}}

    # phase-align the downbeat grid using the drum stem (most reliable transients)
    phase = 0
    drums_path = stem_dir / "drums.wav"
    if drums_path.exists():
        t0 = time.perf_counter()
        d_y, d_sr = sf.read(str(drums_path), always_2d=False)
        if d_y.ndim > 1:
            d_y = d_y.mean(axis=1).astype(np.float32)
        phase = _pick_grid_phase(d_y.astype(np.float32), d_sr, beat_times)
        timings["totals"]["phase_detect"] = time.perf_counter() - t0
        print(f"  grid phase: {phase} (offset beats; chose in {timings['totals']['phase_detect']:.2f}s)")
    downbeats = _downbeats(beat_times, phase)

    manifest: list[dict] = []
    for stem in STEMS:
        wav = stem_dir / f"{stem}.wav"
        if not wav.exists():
            print(f"  [skip] {stem}: no file")
            continue
        t_stem = time.perf_counter()
        print(f"  → {stem}.wav")
        t0 = time.perf_counter()
        y, sr = sf.read(str(wav), always_2d=False)
        if y.ndim > 1:
            y = y.mean(axis=1).astype(np.float32)
        else:
            y = y.astype(np.float32)
        t_load = time.perf_counter() - t0
        print(f"      {'load':<22} {t_load:6.2f}s")
        stem_out = out_dir / stem
        stem_t = {"load": t_load}

        if "grid" in modes:
            with _timer("grid", stem_t, "grid"):
                entries = _grid_chops(stem, y, sr, beat_times, downbeats, stem_out)
            print(f"        ({len(entries)} slices)")
            manifest.extend(entries)
        if "oneshots" in modes:
            with _timer("oneshots", stem_t, "oneshots"):
                entries = _oneshot_chops(stem, y, sr, stem_out)
            print(f"        ({len(entries)} slices)")
            manifest.extend(entries)
        if "loops" in modes:
            with _timer("loops", stem_t, "loops"):
                entries = _loop_chops(stem, y, sr, downbeats, stem_out)
            print(f"        ({len(entries)} slices)")
            manifest.extend(entries)
        stem_t["total"] = time.perf_counter() - t_stem
        timings["per_stem"][stem] = {k: round(v, 3) for k, v in stem_t.items()}
        for k, v in stem_t.items():
            if k == "total":
                continue
            timings["totals"][k] = round(timings["totals"].get(k, 0.0) + v, 3)

    # make file paths relative to out_dir for portability (needed before _highlights walks them)
    for e in manifest:
        try:
            e["file"] = str(Path(e["file"]).relative_to(out_dir))
        except ValueError:
            pass

    if "highlights" in modes and manifest:
        print("  → curating highlights…")
        t0 = time.perf_counter()
        picks = _highlights(out_dir, manifest, stem_dir)
        timings["totals"]["highlights"] = round(time.perf_counter() - t0, 3)
        print(f"      highlights: {len(picks)} picks in {timings['totals']['highlights']:.2f}s")

    timings["totals"]["all"] = round(time.perf_counter() - t_total, 3)
    print(f"\n  ⏱  total: {timings['totals']['all']:.2f}s")
    for k, v in sorted(timings["totals"].items(), key=lambda x: -x[1]):
        if k == "all":
            continue
        pct = 100 * v / max(timings["totals"]["all"], 1e-9)
        print(f"      {k:<22} {v:6.2f}s  ({pct:4.1f}%)")

    index_path = out_dir / "index.json"
    index_path.write_text(json.dumps({"n_samples": len(manifest), "samples": manifest, "timings": timings}, indent=2))
    return index_path


def _cli():
    import argparse
    ap = argparse.ArgumentParser(description="Auto-chop demucs stems into a sample library.")
    ap.add_argument("stem_dir", help="dir with bass.wav, drums.wav, etc. (a demucs output folder)")
    ap.add_argument("beats_txt", help="path to beats.txt (one float per line)")
    ap.add_argument("out_dir", help="dir to write samples/ tree into")
    ap.add_argument("--mode", default="all", choices=["all", "grid", "oneshots", "loops", "highlights"])
    args = ap.parse_args()
    beats = [float(x) for x in Path(args.beats_txt).read_text().split() if x.strip()]
    if args.mode == "all":
        modes = {"grid", "oneshots", "loops", "highlights"}
    elif args.mode == "highlights":
        # highlights needs the other modes' outputs; run them all
        modes = {"grid", "oneshots", "loops", "highlights"}
    else:
        modes = {args.mode}
    idx = chop_stems(Path(args.stem_dir), Path(args.out_dir), beats, modes)
    print(f"wrote {idx}")


if __name__ == "__main__":
    _cli()
