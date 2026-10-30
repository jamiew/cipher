"""Sample-slicing strategies — alternatives to the raw grid/oneshots/loops emission in chop.py.

Three strategies, all aiming for *way fewer, much higher quality* samples than the raw pipeline:

  musical     — the curated default, chosen per song rather than per stem (see curate_song):
                each distinct drum hit once, the main drum groove, and the best handful of
                repeating bar phrases / vocal phrases across all other stems.
  phrase      — strict downbeat-aligned bar phrases (non-drums) + strongest oneshots (drums).
                requires an actual onset at the cut point so we "cut to the one."
  onset-snap  — like phrase, but snaps bar starts to the nearest onset within ±half-beat.
                catches songs where librosa's beat grid is slightly drifted.

phrase and onset-snap exist for A/B comparison in evaluate_chops.py. Shared rules:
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

DRUM_ONESHOT_CAP = 16         # phrase/onset-snap: strongest drum hits across the song
NONDRUM_PHRASE_CAP_PER_LEN = 2  # phrase/onset-snap: clearest 1/2/4-bar phrases per length
VOCAL_PHRASE_CAP = 8          # phrase/onset-snap: strongest complete vocal phrases

# musical (curated): ~20–30 samples per song, from every stem that really plays
DRUM_HIT_CAP = 10             # at most this many different-sounding drum hits
DRUM_HIT_MIN_DISTANCE = 1.5   # _drum_hit_features distance that counts as "a different drum"
DRUM_LOOP_BARS = 2            # groove length
DRUM_LOOP_CAP = 2             # main groove, plus a second one that sounds different
CURATED_PER_STEM_CAP = 4      # phrases from each non-drum stem
STEM_BLEED_DB = 20.0          # skip non-drum stems this much quieter than the loudest (active level)
SIMILAR_BARS = 0.85           # cosine similarity of bar MFCC means that counts as a repeat

# acceptance gates
MIN_RMS_DBFS = -32.0          # phrases quieter than this are silent-room-tone, drop
ONSET_ALIGN_WINDOW_MS = 40    # cut-to-onset tolerance (phrase strategy, percussive)
ONSET_ALIGN_WINDOW_MS_SUSTAINED = 150  # sustained stems (bass/piano) — weaker transients
ONSET_SNAP_WINDOW_MS = 100    # how far we'll move a bar start to find an onset (onset-snap)
SUSTAINED_STEMS = {"bass", "piano"}  # accept softer onsets for these
MIN_DRUM_TRANSIENT_DB = 6.0   # attack_db - rms_db floor for drum oneshots
VOCAL_SILENCE_DBFS = -38.0    # below this is "silence between phrases"
VOCAL_MIN_PHRASE_MS = 250
VOCAL_MAX_PHRASE_MS = 4000    # about one sung line


# --- shared primitives --------------------------------------------------------------------------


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


def _rms_db(y: np.ndarray, sr: int, a: float, b: float) -> float:
    """RMS dBFS of y between a and b seconds; -120 for spans under 50ms."""
    s0, s1 = int(a * sr), int(b * sr)
    if s1 - s0 < int(sr * 0.05):
        return -120.0
    seg = y[s0:s1]
    if seg.ndim > 1:
        seg = seg.mean(axis=1)
    return 20.0 * np.log10(float(np.sqrt(np.mean(seg.astype(np.float64) ** 2))) + 1e-12)


def _bar_group_feats(y_mono: np.ndarray, sr: int, downbeats: list[float], bars: int,
                     mfcc_frames: np.ndarray, hop: int = 512) -> np.ndarray | None:
    """Unit-norm MFCC mean per window of `bars` bars starting at each downbeat (row i covers
    downbeats[i]..downbeats[i+bars]); None when there are too few windows or all are silent.
    Drops MFCC 0 (loudness) and subtracts the song mean: otherwise the shared timbre makes
    nearly every pair of bars look >0.85 similar."""
    n = len(downbeats) - bars
    if n < 4:
        return None
    F = np.zeros((n, mfcc_frames.shape[0] - 1), dtype=np.float32)
    for i in range(n):
        s0, s1 = int(downbeats[i] * sr), int(downbeats[i + bars] * sr)
        f0, f1 = s0 // hop, min(s1 // hop, mfcc_frames.shape[1])
        if s1 - s0 >= int(sr * 0.1) and f1 > f0:
            F[i] = mfcc_frames[1:, f0:f1].mean(axis=1)
    if np.linalg.norm(F) < 1e-6:
        return None
    F -= F.mean(axis=0)
    return F / (np.linalg.norm(F, axis=1, keepdims=True) + 1e-9)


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
    # filter + split long segments at their quietest frame, so pieces end on a breath
    # instead of being hard-cut mid-word
    out: list[tuple[float, float]] = []
    for t0, t1 in segs:
        while (t1 - t0) * 1000.0 > max_ms:
            lo, hi = np.searchsorted(times, [t0 + min_ms / 1000.0, t0 + max_ms / 1000.0])
            if hi <= lo:
                break
            cut = float(times[lo + int(np.argmin(rms_db[lo:hi]))])
            out.append((t0, cut))
            t0 = cut
        if (t1 - t0) * 1000.0 >= min_ms:
            out.append((t0, min(t1, t0 + max_ms / 1000.0)))
    return out


# --- DRUMS: curated oneshots --------------------------------------------------------------------


def _drum_hit_features(seg: np.ndarray, sr: int) -> np.ndarray:
    """Rough "which drum is this" vector from the first 100ms: [octaves of spectral centroid,
    2×share of energy below 150Hz, 3×share above 5kHz]. Kick/snare/hat land ≥1.5 apart."""
    seg = seg[: int(sr * 0.1)]
    spec = np.abs(np.fft.rfft(seg * np.hanning(seg.size))) ** 2
    freqs = np.fft.rfftfreq(seg.size, 1.0 / sr)
    total = float(spec.sum()) + 1e-12
    centroid = float((freqs * spec).sum()) / total
    low = float(spec[freqs < 150].sum()) / total
    high = float(spec[freqs > 5000].sum()) / total
    return np.array([np.log2(centroid + 20.0), 2.0 * low, 3.0 * high])


def _drum_hit_candidates(stem: str, y_mono: np.ndarray, sr: int) -> list[dict]:
    """Every onset in a drum stem, strongest first, unwritten. Each carries its cut time,
    nominal end, tail guard and, when the body is long enough, its transient level and
    _drum_hit_features vector (`feat`)."""
    from chop import _clamped_backtrack, ONESHOT_MAX

    hop = 512
    env = librosa.onset.onset_strength(y=y_mono, sr=sr, hop_length=hop)
    frames = librosa.onset.onset_detect(onset_envelope=env, sr=sr, hop_length=hop, backtrack=False)
    if frames.size == 0:
        return []
    strengths = env[np.clip(frames, 0, env.shape[0] - 1)]
    onset_times = librosa.frames_to_time(frames, sr=sr, hop_length=hop)
    cut_times = librosa.frames_to_time(_clamped_backtrack(y_mono, sr, frames), sr=sr, hop_length=hop)
    max_len = ONESHOT_MAX.get(stem, 0.5)
    duration = y_mono.shape[0] / sr
    cands: list[dict] = []
    for i in np.argsort(-strengths, kind="stable"):
        t_cut = float(cut_times[i])
        # onsets are sorted, so the next one is simply the next index
        next_t = float(onset_times[i + 1]) if i + 1 < onset_times.size else duration
        nominal_end = min(next_t, float(onset_times[i]) + max_len)
        start_sample = int(t_cut * sr)
        attack_end = min(y_mono.shape[0], start_sample + max(1, int(sr * 0.030)))
        attack_peak = float(np.max(np.abs(y_mono[start_sample:attack_end]))) if attack_end > start_sample else 0.0
        body = y_mono[start_sample:int(nominal_end * sr)]
        transient_db = feat = None
        if body.size >= int(sr * 0.02):
            body_rms = float(np.sqrt(np.mean(body.astype(np.float64) ** 2))) + 1e-12
            transient_db = 20.0 * np.log10((attack_peak + 1e-12) / body_rms)
            feat = _drum_hit_features(body, sr)
        cands.append({
            # `end` is the nominal end; _write_drum_hit extends the tail up to `tail_guard`
            "start": t_cut, "end": nominal_end, "tail_guard": min(t_cut + 2.0 * max_len, next_t),
            "attack_peak": attack_peak, "strength": float(strengths[i]),
            "transient_db": transient_db, "feat": feat,
        })
    return cands


def _write_drum_hit(c: dict, stem: str, y: np.ndarray, y_mono: np.ndarray, sr: int, path: Path,
                    ctx: ChopCtx) -> dict | None:
    """Extend a hit candidate's tail, write it, and drop it unless the attack is a real transient."""
    from chop import _extend_tail

    end = _extend_tail(y_mono, sr, int(c["start"] * sr), int(c["end"] * sr),
                       int(c["tail_guard"] * sr), c["attack_peak"]) / sr
    path = path.with_name(path.name.format(ms=int((end - c["start"]) * 1000)))
    # start 1 ms before the attack; the level-threshold pre-roll trim misfires on a busy kit
    from beatgrid import attack_start
    start = attack_start(y_mono, sr, c["start"])
    e = _write_slice(y, sr, start, end, path, ctx=ctx, stem=stem, trim=False)
    if e is None:
        return None
    if e.get("attack_db", -120) - e.get("rms_dbfs", -120) < MIN_DRUM_TRANSIENT_DB:
        path.unlink(missing_ok=True)
        return None
    e.update({"mode": "oneshot", "strength": round(c["strength"], 4)})
    if c["feat"] is not None:
        e["spectral_centroid_hz"] = round(float(2.0 ** c["feat"][0] - 20.0), 1)
    return e


def _drum_oneshots(stem: str, y: np.ndarray, sr: int, out_root, ctx: ChopCtx,
                   distinct: bool = False) -> list[dict]:
    """Drum oneshots, strongest first, with a transient gate. `distinct` keeps only the
    strongest example of each different-sounding hit (kick/snare/hat…), up to DRUM_HIT_CAP;
    otherwise the DRUM_ONESHOT_CAP strongest hits."""
    y_mono = y if y.ndim == 1 else y.mean(axis=1)
    cap = DRUM_HIT_CAP if distinct else DRUM_ONESHOT_CAP
    entries: list[dict] = []
    picked_feats: list[np.ndarray] = []
    for c in _drum_hit_candidates(stem, y_mono, sr):
        if len(entries) >= cap:
            break
        if distinct:
            # gate and compare in memory so only kept hits get written
            if c["feat"] is None or c["transient_db"] < MIN_DRUM_TRANSIENT_DB:
                continue
            if any(np.linalg.norm(c["feat"] - f) < DRUM_HIT_MIN_DISTANCE for f in picked_feats):
                continue
        path = out_root / "oneshots" / f"{len(entries)+1:03d}_t{c['start']:.3f}_{{ms}}ms.wav"
        e = _write_drum_hit(c, stem, y, y_mono, sr, path, ctx)
        if e is None:
            continue
        if distinct:
            picked_feats.append(c["feat"])
        entries.append(e)
    return entries


def _drum_loop(y: np.ndarray, sr: int, downbeats: list[float], out_root, ctx: ChopCtx) -> list[dict]:
    """Up to DRUM_LOOP_CAP grooves, cut on downbeats: the DRUM_LOOP_BARS window most similar to
    all others (the medoid of the bar-pattern self-similarity), then the most central window
    that doesn't sound like any groove already kept (verse vs. chorus beat)."""
    y_mono = y if y.ndim == 1 else y.mean(axis=1)
    mfcc_frames = librosa.feature.mfcc(y=y_mono, sr=sr, n_mfcc=13, hop_length=512)
    for bars in (DRUM_LOOP_BARS, 1):
        Fn = _bar_group_feats(y_mono, sr, downbeats, bars, mfcc_frames)
        if Fn is not None:
            break
    else:
        return []
    sim = Fn @ Fn.T
    onsets = _detect_onsets(y_mono, sr)
    entries: list[dict] = []
    kept: list[int] = []
    for i in np.argsort(-sim.mean(axis=1), kind="stable"):
        if len(entries) >= DRUM_LOOP_CAP:
            break
        if any(sim[i, k] > SIMILAR_BARS for k in kept):
            continue
        start, end = downbeats[i], downbeats[i + bars]
        _, dist = _nearest_onset(start, onsets)
        if dist > ONSET_ALIGN_WINDOW_MS / 1000.0 or _rms_db(y_mono, sr, start, end) < MIN_RMS_DBFS:
            continue
        path = out_root / "loops" / f"{bars}bar" / f"{i+1:04d}_bar{i+1:04d}_{start:.3f}.wav"
        entry = _write_slice(y, sr, start, end, path, ctx=ctx, stem="drums", trim=False)
        if entry is None:
            continue
        entry.update({
            "mode": "loop",
            "bars": bars,
            "onset_align_ms": round(dist * 1000.0, 1),
            "n_repeats_in_song": int((sim[i] > SIMILAR_BARS).sum()),
        })
        entries.append(entry)
        kept.append(int(i))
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
        scored = [(_rms_db(y, sr, s, e) - dist * 100, s, e, dist, i) for (s, e, dist, i) in candidates]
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


def _bar_windows(stem: str, y_mono: np.ndarray, sr: int, downbeats: list[float],
                 bar_lengths: tuple[int, ...] = (1, 2, 4)):
    """For each bar length, yield (bars, Fn, rms, onset_dist, ok) over the windows that start
    on each downbeat: _bar_group_feats rows, RMS dBFS, seconds from the window start to the
    nearest onset, and whether the window passes the onset and loudness gates."""
    onsets = _detect_onsets(y_mono, sr)
    align_window = (ONSET_ALIGN_WINDOW_MS_SUSTAINED if stem in SUSTAINED_STEMS else ONSET_ALIGN_WINDOW_MS) / 1000.0
    mfcc_frames = librosa.feature.mfcc(y=y_mono, sr=sr, n_mfcc=13, hop_length=512)
    for bars in bar_lengths:
        Fn = _bar_group_feats(y_mono, sr, downbeats, bars, mfcc_frames)
        if Fn is None:
            continue
        rms = np.array([_rms_db(y_mono, sr, downbeats[j], downbeats[j + bars]) for j in range(len(Fn))])
        dist = np.array([_nearest_onset(downbeats[j], onsets)[1] for j in range(len(Fn))])
        yield bars, Fn, rms, dist, (dist <= align_window) & (rms >= MIN_RMS_DBFS)


def _musical_candidates(stem: str, y: np.ndarray, sr: int, downbeats: list[float], out_root) -> list[dict]:
    """Unwritten 1/2/4-bar phrases, gated on a downbeat onset. Repeating patterns come first
    (MFCC self-similarity over bar groups, one loudest exemplar per cluster of similar bars);
    one-off bars follow, loudest first, so a stem that never repeats still gets samples."""
    y_mono = y if y.ndim == 1 else y.mean(axis=1)
    cands: list[dict] = []
    for bars, Fn, rms, dist, ok in _bar_windows(stem, y_mono, sr, downbeats):
        sim = Fn @ Fn.T
        # cluster greedily: a bar group with ≥2 unused similar groups is a repeating pattern
        used = np.zeros(len(Fn), dtype=bool)
        for i in range(len(Fn)):
            if used[i]:
                continue
            similar = [j for j in np.where(sim[i] > SIMILAR_BARS)[0] if not used[j]]
            used[i] = True
            repeats = len(similar) >= 2
            if repeats:
                used[similar] = True
            best = max(similar, key=lambda j: rms[j]) if repeats else i
            n_repeats = len(similar) if repeats else 1
            if not ok[best]:
                continue
            start, end = downbeats[best], downbeats[best + bars]
            cands.append({
                "stem": stem, "start": start, "end": end, "rms_db": float(rms[best]), "trim": False,
                "one_off": not repeats,
                # how much of the song this pattern covers; one-offs (always below 1) rank by loudness
                "own_score": n_repeats * bars if repeats else (rms[best] + 120.0) / 1000.0,
                "path": out_root / "phrases" / f"{bars}bar" / f"{best+1:04d}_bar{best+1:04d}_{start:.3f}_rep{n_repeats}.wav",
                "extra": {"mode": "phrase", "bars": bars, "onset_align_ms": round(float(dist[best]) * 1000.0, 1),
                          "n_repeats_in_song": n_repeats},
            })
    return cands


# --- VOCALS: phrases between silences -----------------------------------------------------------


def _vocal_candidates(y: np.ndarray, sr: int, out_root, ctx: ChopCtx, snap_to_beat: bool = False) -> list[dict]:
    """Unwritten vocal phrases bounded by silences, longest×loudest first. Optionally snap
    start to the nearest beat if close."""
    segs = _activity_segments(y, sr, VOCAL_SILENCE_DBFS, VOCAL_MIN_PHRASE_MS, VOCAL_MAX_PHRASE_MS)
    if not segs:
        return []
    beats = np.array(ctx.beats) if ctx.beats else np.array([])
    # RMS-gate crossings are frame-quantized and systematically late vs. real onsets
    # (breaths, soft consonants) — snap to the spectral-flux onset when one is near
    onsets = _detect_onsets(y, sr)
    cands: list[dict] = []
    for k, (t0, t1) in enumerate(segs):
        onset_t, onset_dist = _nearest_onset(t0, onsets)
        if onset_dist < 0.25 and onset_t < t1:
            t0 = onset_t
        if snap_to_beat and beats.size:
            _, dist = _nearest_onset(t0, beats)
            if dist < 0.08:  # snap if very close
                t0 = float(beats[np.argmin(np.abs(beats - t0))])
        rms_db = _rms_db(y, sr, t0, t1)
        if rms_db < MIN_RMS_DBFS:
            continue
        ms = int((t1 - t0) * 1000)
        _, align = _nearest_onset(t0, onsets)
        cands.append({
            "stem": "vocals", "start": t0, "end": t1, "rms_db": rms_db, "trim": True,
            # favor long, loud phrases — these are usually melodic lines
            "own_score": (t1 - t0) * (rms_db + 60),
            "path": out_root / "phrases" / "vocal" / f"{k+1:04d}_t{t0:.3f}_{ms}ms.wav",
            "extra": {"mode": "vocal_phrase", "dur_ms": ms,
                      "onset_align_ms": round(align * 1000.0, 1) if np.isfinite(align) else None},
        })
    cands.sort(key=lambda c: -c["own_score"])
    return cands


def _write_candidate(c: dict, y: np.ndarray, sr: int, ctx: ChopCtx) -> dict | None:
    entry = _write_slice(y, sr, c["start"], c["end"], c["path"], ctx=ctx, stem=c["stem"], trim=c["trim"])
    if entry is None:
        return None
    if entry.get("rms_dbfs", -120) < MIN_RMS_DBFS:
        c["path"].unlink(missing_ok=True)
        return None
    entry.update(c["extra"])
    return entry


def _vocal_phrases(y: np.ndarray, sr: int, out_root, ctx: ChopCtx, snap_to_beat: bool = False) -> list[dict]:
    entries: list[dict] = []
    for c in _vocal_candidates(y, sr, out_root, ctx, snap_to_beat):
        if len(entries) >= VOCAL_PHRASE_CAP:
            break
        if (entry := _write_candidate(c, y, sr, ctx)) is not None:
            entries.append(entry)
    return entries


# --- top-level dispatch -------------------------------------------------------------------------


def bleed_stems(stems: dict[str, np.ndarray]) -> set[str]:
    """Non-drum stems far quieter than the loudest one, even where they play: mostly bleed
    from the others (e.g. the "vocals" of an instrumental), so never sampled. Uses the
    90th-percentile frame level, so a sparse but real part still counts."""
    stem_db = {s: 20.0 * np.log10(np.percentile(librosa.feature.rms(
                   y=y if y.ndim == 1 else y.mean(axis=1), frame_length=2048, hop_length=1024)[0], 90) + 1e-12)
               for s, y in stems.items()}
    loudest_db = max(stem_db.values(), default=0.0)
    return {s for s, db in stem_db.items() if s != "drums" and db < loudest_db - STEM_BLEED_DB}


def curate_song(stems: dict[str, np.ndarray], sr: int, downbeats: list[float], out_root: Path,
                ctx: ChopCtx) -> list[dict]:
    """The `musical` strategy: one set per song. Drums give their distinct hits plus up to
    DRUM_LOOP_CAP grooves; every other stem that isn't bleed gives up to CURATED_PER_STEM_CAP
    non-overlapping phrases, best first by rank within the stem plus loudness."""
    entries: list[dict] = []
    cands: list[dict] = []
    bleed = bleed_stems(stems)
    for stem, y in stems.items():
        stem_out = out_root / stem
        if stem == "drums":
            entries += _drum_oneshots(stem, y, sr, stem_out, ctx, distinct=True)
            entries += _drum_loop(y, sr, downbeats, stem_out, ctx)
            continue
        if stem in bleed:
            continue
        if stem == "vocals":
            stem_cands = _vocal_candidates(y, sr, stem_out, ctx)
        else:
            stem_cands = _musical_candidates(stem, y, sr, downbeats, stem_out)
        ranks = np.argsort(np.argsort([c["own_score"] for c in stem_cands], kind="stable"))
        for c, r in zip(stem_cands, ranks):
            c["score"] = (r + 1) / len(stem_cands) + float(np.clip((c["rms_db"] - MIN_RMS_DBFS) / 20.0, 0.0, 1.0))
        cands += stem_cands

    picked: list[dict] = []
    # one-off bars only fill slots that repeating patterns left open
    for c in sorted(cands, key=lambda c: (c.get("one_off", False), -c["score"])):
        same_stem = [p for p in picked if p["stem"] == c["stem"]]
        if len(same_stem) >= CURATED_PER_STEM_CAP:
            continue
        # 1-, 2- and 4-bar exemplars can cover the same audio; keep only one of them
        if any(p["start"] < c["end"] and c["start"] < p["end"] for p in same_stem):
            continue
        if (entry := _write_candidate(c, stems[c["stem"]], sr, ctx)) is not None:
            entry["curated_score"] = round(c["score"], 3)
            entries.append(entry)
            picked.append(c)
    return entries


def run_strategy(strategy: str, stem: str, y: np.ndarray, sr: int, downbeats: list[float],
                 out_root, ctx: ChopCtx) -> list[dict]:
    """Run the `phrase` or `onset-snap` comparison strategy on one stem (`musical` is
    song-level: see curate_song)."""
    if stem == "drums":
        return _drum_oneshots(stem, y, sr, out_root, ctx)
    if stem == "vocals":
        return _vocal_phrases(y, sr, out_root, ctx, snap_to_beat=(strategy == "onset-snap"))
    # bass, guitar, piano, other
    return _phrase_chops_strict(stem, y, sr, downbeats, out_root, ctx,
                                 snap=(strategy == "onset-snap"))
