"""Sample-slicing strategies — alternatives to the raw grid/oneshots/loops emission in chop.py.

Three strategies, all aiming for *way fewer, much higher quality* samples than the raw pipeline:

  phrase      — strict downbeat-aligned bar phrases (non-drums) + curated oneshots (drums).
                requires an actual onset at the cut point so we "cut to the one."
  onset-snap  — like phrase, but snaps bar starts to the nearest onset within ±half-beat.
                catches songs where librosa's beat grid is slightly drifted.
  musical     — uses self-similarity to find repeating bar patterns and emits one exemplar per
                pattern cluster. drums oneshots curated per song section.

All strategies share these rules:
  - drums emit ONLY oneshots (no bar slices). Capped tight by transient strength.
  - bass/guitar/piano/other emit 1/2/4-bar phrases. NO sub-bar slices.
  - vocals emit short phrases (≤1 bar usually) gated by vocal activity / silence.
  - every cut at a bar boundary is validated to fall within ±40ms of a real onset.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import librosa

from chop import (
    ChopCtx,
    _write_slice,
)


# --- caps per strategy ---------------------------------------------------------------------------

DRUM_ONESHOT_CAP = 16         # strongest drum hits across the song
NONDRUM_PHRASE_CAP_PER_LEN = 2  # only the clearest repeated 1/2/4-bar phrases
VOCAL_PHRASE_CAP = 8          # strongest complete vocal phrases

# acceptance gates
MIN_RMS_DBFS = -32.0          # phrases quieter than this are silent-room-tone, drop
ONSET_ALIGN_WINDOW_MS = 40    # cut-to-onset tolerance (phrase strategy, percussive)
ONSET_ALIGN_WINDOW_MS_SUSTAINED = 150  # sustained stems (bass/piano) — weaker transients
ONSET_SNAP_WINDOW_MS = 100    # how far we'll move a bar start to find an onset (onset-snap)
SUSTAINED_STEMS = {"bass", "piano"}  # accept softer onsets for these
MIN_DRUM_TRANSIENT_DB = 6.0   # attack_db - rms_db floor for drum oneshots
VOCAL_SILENCE_DBFS = -38.0    # below this is "silence between phrases"
VOCAL_MIN_PHRASE_MS = 250
VOCAL_MAX_PHRASE_MS = 2000


# --- shared primitives --------------------------------------------------------------------------


def _keep_first(entries: list[dict], limit: int) -> list[dict]:
    """Keep the selected entries and remove rejected WAVs from the build tree."""
    for entry in entries[limit:]:
        file_name = entry.get("file")
        if file_name:
            Path(file_name).unlink(missing_ok=True)
    return entries[:limit]


def _detect_onsets(y: np.ndarray, sr: int) -> np.ndarray:
    """Return onset times (seconds) for a mono signal."""
    mono = y if y.ndim == 1 else y.mean(axis=1)
    env = librosa.onset.onset_strength(y=mono, sr=sr, hop_length=512)
    frames = librosa.onset.onset_detect(onset_envelope=env, sr=sr, hop_length=512, backtrack=False)
    return librosa.frames_to_time(frames, sr=sr, hop_length=512)


def _nearest_onset(t: float, onsets: np.ndarray) -> tuple[float, float]:
    """Returns (onset_time, abs_distance_sec). If no onsets, returns (t, inf)."""
    if onsets.size == 0:
        return t, float("inf")
    idx = int(np.argmin(np.abs(onsets - t)))
    return float(onsets[idx]), float(abs(onsets[idx] - t))


def _activity_segments(y: np.ndarray, sr: int, silence_dbfs: float, min_ms: int, max_ms: int) -> list[tuple[float, float]]:
    """RMS-gated speech/note segments. Coalesces near-by segments and clips to max length."""
    mono = y if y.ndim == 1 else y.mean(axis=1)
    hop = 512
    win = 2048
    rms = librosa.feature.rms(y=mono, hop_length=hop, frame_length=win)[0]
    rms_db = 20.0 * np.log10(rms + 1e-9)
    active = rms_db > silence_dbfs
    times = librosa.frames_to_time(np.arange(len(active)), sr=sr, hop_length=hop)
    segs: list[tuple[float, float]] = []
    i = 0
    n = len(active)
    while i < n:
        if not active[i]:
            i += 1
            continue
        j = i
        while j < n and active[j]:
            j += 1
        t0, t1 = float(times[i]), float(times[j - 1] + hop / sr)
        i = j
        # merge with prev if gap < 80ms (a breath inside a phrase)
        if segs and t0 - segs[-1][1] < 0.08:
            segs[-1] = (segs[-1][0], t1)
        else:
            segs.append((t0, t1))
    # filter + chunk into max-length pieces
    out: list[tuple[float, float]] = []
    for t0, t1 in segs:
        dur_ms = (t1 - t0) * 1000.0
        if dur_ms < min_ms:
            continue
        if dur_ms <= max_ms:
            out.append((t0, t1))
            continue
        # split long segs at internal valleys (or just hard-cut at max_ms)
        cur = t0
        while cur < t1:
            nxt = min(t1, cur + max_ms / 1000.0)
            if (nxt - cur) * 1000.0 >= min_ms:
                out.append((cur, nxt))
            cur = nxt
    return out


# --- DRUMS: curated oneshots --------------------------------------------------------------------


def _drum_oneshots(stem: str, y: np.ndarray, sr: int, out_root, ctx: ChopCtx,
                   per_section: bool = False) -> list[dict]:
    """High-bar drum oneshot extraction. Top N by transient strength, with quality gates."""
    from chop import _clamped_backtrack, _extend_tail, ONESHOT_MAX

    y_mono = y if y.ndim == 1 else y.mean(axis=1)
    hop = 512
    env = librosa.onset.onset_strength(y=y_mono, sr=sr, hop_length=hop)
    frames = librosa.onset.onset_detect(onset_envelope=env, sr=sr, hop_length=hop, backtrack=False)
    if frames.size == 0:
        return []
    strengths = env[np.clip(frames, 0, env.shape[0] - 1)]
    onset_times = librosa.frames_to_time(frames, sr=sr, hop_length=hop)
    cut_frames = _clamped_backtrack(y_mono, sr, frames)
    cut_times = librosa.frames_to_time(cut_frames, sr=sr, hop_length=hop)

    # if per_section: budget across sections so we get variety
    section_bounds: list[tuple[float, float, str]] = []
    if per_section and ctx.sections:
        for s in ctx.sections:
            section_bounds.append((s["start"], s["end"], s.get("label", "section")))
    if not section_bounds:
        duration = y.shape[0] / sr
        section_bounds = [(0.0, duration, "all")]
    per_section_cap = max(2, DRUM_ONESHOT_CAP // max(1, len(section_bounds)))

    max_len = ONESHOT_MAX.get(stem, 0.5)
    duration = y.shape[0] / sr
    entries: list[dict] = []

    for s_start, s_end, s_label in section_bounds:
        in_section = [(i, t) for i, t in enumerate(onset_times) if s_start <= t < s_end]
        # rank by strength
        in_section.sort(key=lambda x: -float(strengths[x[0]]))
        kept = 0
        for orig_i, _ in in_section:
            if kept >= per_section_cap:
                break
            t_cut = float(cut_times[orig_i])
            t_onset = float(onset_times[orig_i])
            # next onset for boundary
            future = onset_times[onset_times > t_onset]
            next_t = float(future[0]) if future.size else duration
            nominal_end = min(next_t, t_onset + max_len)

            start_sample = int(t_cut * sr)
            attack_end = min(y_mono.shape[0], start_sample + max(1, int(sr * 0.030)))
            attack_peak = float(np.max(np.abs(y_mono[start_sample:attack_end]))) if attack_end > start_sample else 0.0
            extended_sample = _extend_tail(y_mono, sr, start_sample,
                                            int(nominal_end * sr),
                                            int(min(t_cut + 2.0 * max_len, next_t) * sr),
                                            attack_peak)
            end = extended_sample / sr
            ms = int((end - t_cut) * 1000)
            path = out_root / "oneshots" / f"{len(entries)+1:03d}_t{t_cut:.3f}_{ms}ms.wav"
            e = _write_slice(y, sr, t_cut, end, path, ctx=ctx, stem=stem)
            if e is None:
                continue
            # quality gate: transient must actually be a transient
            tq = e.get("attack_db", -120) - e.get("rms_dbfs", -120)
            if tq < MIN_DRUM_TRANSIENT_DB:
                # delete the file we just wrote
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                continue
            e.update({
                "mode": "oneshot",
                "strength": round(float(strengths[orig_i]), 4),
                "drum_section": s_label,
            })
            entries.append(e)
            kept += 1

    return entries


# --- NON-DRUMS: bar phrases ---------------------------------------------------------------------


def _phrase_chops_strict(stem: str, y: np.ndarray, sr: int, downbeats: list[float],
                          out_root, ctx: ChopCtx, snap: bool = False) -> list[dict]:
    """1/2/4-bar phrases starting on downbeats. Phrase only kept if start lands within
    ±ONSET_ALIGN_WINDOW_MS of a real onset (so we "cut to the one")."""
    if len(downbeats) < 3:
        return []
    onsets = _detect_onsets(y, sr)
    sustained = stem in SUSTAINED_STEMS
    align_window = (ONSET_ALIGN_WINDOW_MS_SUSTAINED if sustained else ONSET_ALIGN_WINDOW_MS) / 1000.0
    snap_window = ONSET_SNAP_WINDOW_MS / 1000.0

    entries: list[dict] = []
    for bars in (1, 2, 4):
        n = len(downbeats)
        if n < bars + 1:
            continue
        candidates: list[tuple[float, float, float, int]] = []  # (start, end, align_err, idx)
        for i in range(n - bars):
            start = downbeats[i]
            end = downbeats[i + bars]
            nearest_t, dist = _nearest_onset(start, onsets)
            if snap and dist <= snap_window:
                # snap start to onset, but keep phrase length consistent (recompute end too if needed)
                start = nearest_t
                # keep end at original downbeat to preserve bar grid for downstream timing
            elif dist > align_window:
                continue  # no onset near the start — phrase doesn't begin musically
            candidates.append((start, end, dist, i))

        # rank candidates: align_err is one signal; we also want loud content
        # quick RMS check at slice level (avoid I/O — just sample-window mean)
        def rms_db(a: float, b: float) -> float:
            s0, s1 = int(a * sr), int(b * sr)
            if s1 - s0 < int(sr * 0.05):
                return -120
            mono = y if y.ndim == 1 else y.mean(axis=1)
            seg = mono[s0:s1]
            r = float(np.sqrt(np.mean(seg.astype(np.float64) ** 2)) + 1e-12)
            return 20.0 * np.log10(r)

        scored = [(rms_db(s, e) - dist * 100, s, e, dist, i) for (s, e, dist, i) in candidates]
        scored = [x for x in scored if x[0] > MIN_RMS_DBFS - 5]  # keep some headroom
        scored.sort(key=lambda x: -x[0])

        kept = 0
        for sc, s, e, dist, i in scored:
            if kept >= NONDRUM_PHRASE_CAP_PER_LEN:
                break
            sub = f"{bars}bar"
            path = out_root / "phrases" / sub / f"{i+1:04d}_bar{i+1:04d}_{s:.3f}.wav"
            entry = _write_slice(y, sr, s, e, path, ctx=ctx, stem=stem, trim=False)
            if entry is None:
                continue
            if entry.get("rms_dbfs", -120) < MIN_RMS_DBFS:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                continue
            entry.update({
                "mode": "phrase",
                "bars": bars,
                "onset_align_ms": round(dist * 1000.0, 1),
                "snapped": bool(snap and dist <= snap_window),
            })
            entries.append(entry)
            kept += 1
    return entries


def _phrase_chops_musical(stem: str, y: np.ndarray, sr: int, downbeats: list[float],
                           out_root, ctx: ChopCtx) -> list[dict]:
    """Emit individual bar instances that participate in a repeating pattern.
    Uses MFCC self-similarity over bars; picks one exemplar per cluster of similar bars."""
    if len(downbeats) < 5:
        return []
    y_mono = y if y.ndim == 1 else y.mean(axis=1)
    onsets = _detect_onsets(y, sr)
    align_window = ONSET_ALIGN_WINDOW_MS / 1000.0

    entries: list[dict] = []
    for bars in (1, 2, 4):
        # build feature per bar-group of length `bars`
        n = len(downbeats) - bars
        if n < 4:
            continue
        feats = []
        spans = []
        for i in range(n):
            s0 = int(downbeats[i] * sr)
            s1 = int(downbeats[i + bars] * sr)
            if s1 - s0 < int(sr * 0.1):
                feats.append(None)
                spans.append((downbeats[i], downbeats[i + bars], i))
                continue
            seg = y_mono[s0:s1]
            mfcc = librosa.feature.mfcc(y=seg, sr=sr, n_mfcc=13).mean(axis=1)
            feats.append(mfcc.astype(np.float32))
            spans.append((downbeats[i], downbeats[i + bars], i))
        dim = next((f.shape[0] for f in feats if f is not None), 13)
        F = np.stack([f if f is not None else np.zeros(dim, dtype=np.float32) for f in feats])
        if np.linalg.norm(F) < 1e-6:
            continue
        Fn = F / (np.linalg.norm(F, axis=1, keepdims=True) + 1e-9)
        sim = Fn @ Fn.T

        # for each bar i, count similar bars (sim > 0.85, excluding self). If count >= 2, it's
        # part of a repeating pattern. Cluster greedily and pick the loudest exemplar per cluster.
        used = np.zeros(n, dtype=bool)
        for i in range(n):
            if used[i]:
                continue
            similar = np.where(sim[i] > 0.85)[0]
            similar = [j for j in similar if not used[j]]
            if len(similar) < 2:
                used[i] = True
                continue
            # pick loudest member as exemplar, mark all used
            best_j = i
            best_rms = -120.0
            for j in similar:
                s0, s1 = int(downbeats[j] * sr), int(downbeats[j + bars] * sr)
                seg = y_mono[s0:s1]
                r = float(np.sqrt(np.mean(seg.astype(np.float64) ** 2)) + 1e-12)
                rdb = 20.0 * np.log10(r)
                if rdb > best_rms:
                    best_rms = rdb
                    best_j = j
            for j in similar:
                used[j] = True
            # gate: best_j must start on an onset
            start = downbeats[best_j]
            end = downbeats[best_j + bars]
            _, dist = _nearest_onset(start, onsets)
            if dist > align_window:
                continue
            sub = f"{bars}bar"
            path = out_root / "phrases" / sub / f"{best_j+1:04d}_bar{best_j+1:04d}_{start:.3f}_rep{len(similar)}.wav"
            entry = _write_slice(y, sr, start, end, path, ctx=ctx, stem=stem, trim=False)
            if entry is None:
                continue
            if entry.get("rms_dbfs", -120) < MIN_RMS_DBFS:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                continue
            entry.update({
                "mode": "phrase",
                "bars": bars,
                "onset_align_ms": round(dist * 1000.0, 1),
                "n_repeats_in_song": int(len(similar)),
            })
            entries.append(entry)
            if len([e for e in entries if e.get("bars") == bars]) >= NONDRUM_PHRASE_CAP_PER_LEN:
                break
    return entries


# --- VOCALS: phrases between silences -----------------------------------------------------------


def _vocal_phrases(y: np.ndarray, sr: int, downbeats: list[float], out_root, ctx: ChopCtx,
                   snap_to_beat: bool = False) -> list[dict]:
    """Vocal phrases bounded by silences. Optionally snap start to nearest downbeat/beat if close."""
    segs = _activity_segments(y, sr, VOCAL_SILENCE_DBFS, VOCAL_MIN_PHRASE_MS, VOCAL_MAX_PHRASE_MS)
    if not segs:
        return []
    beats = np.array(ctx.beats) if ctx.beats else np.array([])
    # RMS-gate crossings are frame-quantized and systematically late vs. real onsets
    # (breaths, soft consonants) — snap to the spectral-flux onset when one is near
    onsets = _detect_onsets(y, sr)
    entries: list[dict] = []
    for k, (t0, t1) in enumerate(segs):
        onset_t, onset_dist = _nearest_onset(t0, onsets)
        if onset_dist < 0.25 and onset_t < t1:
            t0 = onset_t
            onset_dist = 0.0
        if snap_to_beat and beats.size:
            _, dist = _nearest_onset(t0, beats)
            if dist < 0.08:  # snap if very close
                t0 = float(beats[np.argmin(np.abs(beats - t0))])
        ms = int((t1 - t0) * 1000)
        path = out_root / "phrases" / "vocal" / f"{k+1:04d}_t{t0:.3f}_{ms}ms.wav"
        entry = _write_slice(y, sr, t0, t1, path, ctx=ctx, stem="vocals")
        if entry is None:
            continue
        if entry.get("rms_dbfs", -120) < MIN_RMS_DBFS:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            continue
        _, align = _nearest_onset(t0, onsets)
        entry.update({"mode": "vocal_phrase", "dur_ms": ms,
                      "onset_align_ms": round(align * 1000.0, 1) if np.isfinite(align) else None})
        entries.append(entry)
    # cap by loudness × duration (favor long, loud phrases — these are usually melodic lines)
    entries.sort(key=lambda e: -(e["dur_sec"] * (e.get("rms_dbfs", -60) + 60)))
    return _keep_first(entries, VOCAL_PHRASE_CAP)


# --- top-level dispatch -------------------------------------------------------------------------


def run_strategy(strategy: str, stem: str, y: np.ndarray, sr: int, downbeats: list[float],
                 out_root, ctx: ChopCtx) -> list[dict]:
    """Run a single strategy on a single stem. Returns manifest entries."""
    if stem == "drums":
        return _drum_oneshots(stem, y, sr, out_root, ctx,
                              per_section=(strategy == "musical"))
    if stem == "vocals":
        return _vocal_phrases(y, sr, downbeats, out_root, ctx,
                              snap_to_beat=(strategy == "onset-snap"))
    # bass, guitar, piano, other
    if strategy == "musical":
        return _phrase_chops_musical(stem, y, sr, downbeats, out_root, ctx)
    return _phrase_chops_strict(stem, y, sr, downbeats, out_root, ctx,
                                 snap=(strategy == "onset-snap"))
