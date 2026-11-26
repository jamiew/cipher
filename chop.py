"""Auto-chop stems into a sample library: grid slices, transient one-shots, and detected loops.
Plus a curated 'highlights' layer that selects the best/most-novel samples per song."""

import json
import os
import shutil
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import librosa
import numpy as np
import pyloudnorm as pyln
import soundfile as sf

from chop_meta import append_metadata

# the six stems separate.py makes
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

# per-stem target/typical sample length for `length_fit` scoring (seconds)
LENGTH_TARGET = {
    "drums": 0.20,
    "bass": 0.50,
    "vocals": 0.80,
    "guitar": 0.60,
    "piano": 0.60,
    "other": 0.50,
}

ONESHOT_CAP = 500           # don't write more than this many oneshots per stem
SILENCE_DBFS = -50.0        # drop slices quieter than this
PEAK_CEILING = 10 ** (-1.0 / 20.0)  # -1 dBFS; written slices never go above this
FADE_MS = 5.0
LOOP_CANDIDATES = [2, 4, 8]   # bar lengths to search
LOOP_TOP_K = 10             # keep top-K loops per stem per length
BACKTRACK_MAX_MS = 30.0     # cap onset backtrack so we don't land in previous-note decay
PREROLL_TRIM_MS = 80.0      # look in first N ms for the real peak when trimming pre-roll
PREROLL_DROP_DB_DEFAULT = 20.0  # default: trim leading audio quieter than peak - 20 dB
# tighter trim for percussive stems — keep only audio within 12 dB of the peak
PREROLL_DROP_DB_BY_STEM = {"drums": 12.0, "bass": 15.0}
PREROLL_LEADIN_MS_DEFAULT = 2.0
PREROLL_LEADIN_MS_TIGHT = 1.0
SHORT_ONESHOT_SEC = 0.4     # below this dur, force tight trim regardless of stem

# per-song loudness normalization: target integrated LUFS, with gain clamped
LOUDNESS_TARGET_LUFS = -14.0
LOUDNESS_GAIN_CLAMP_DB = 12.0
TAIL_EXTEND_DROP_DB = 40.0  # extend oneshot end until RMS drops this far below attack peak
TAIL_EXTEND_GUARD_MS = 5.0  # but stop this far before the next onset
LOOP_SEAM_CROSSFADE_MS = 3.0  # equal-power crossfade applied when loop seam mismatch > 3dB
LOOP_SEAM_SNAP_MS = 5.0     # snap loop end to nearest zero-crossing within this window
DEDUP_DIST = 0.18           # cosine distance threshold for merging near-duplicates per (song, stem)

# unified score weights — tunable. Components are normalized to roughly 0–1 before weighting.
SCORE_WEIGHTS = {
    "transient_quality": 0.20,
    "tail_quality": 0.10,
    "loudness": 0.10,
    "length_fit": 0.10,
    "novelty": 0.20,
    "repeat_score": 0.15,     # only loops contribute; others get 0
    "distinctiveness": 0.10,  # only loops
    "contrast": 0.05,         # only loops
}


@dataclass
class ChopCtx:
    """Per-song context shared across chop passes — provenance + grid + sections."""
    source_song: str = ""
    source_dir: str = ""
    bpm: float = 0.0
    key: str = ""
    key_confidence: float = 0.0
    beats: list[float] = field(default_factory=list)
    downbeats: list[float] = field(default_factory=list)
    sections: list[dict] = field(default_factory=list)
    song_gain_db: float = 0.0
    song_lufs_measured: float = 0.0

    def section_at(self, t: float) -> str | None:
        for s in self.sections:
            if s["start"] <= t < s["end"]:
                return s.get("label")
        return None

    def downbeats_in(self, t0: float, t1: float) -> list[tuple[float, int]]:
        """Returns [(offset_from_t0, downbeat_index)] for downbeats falling inside [t0, t1)."""
        return [(d - t0, i) for i, d in enumerate(self.downbeats) if t0 <= d < t1]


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


def _compute_song_gain(stems: dict[str, np.ndarray], sr: int) -> tuple[float, float, float, bool]:
    """Sum all stems → mono full mix → integrated LUFS via pyloudnorm.
    Returns (linear_gain, measured_lufs, gain_db, clamped). Silent or invalid mixes
    return gain=1.0."""
    if not stems:
        return 1.0, -120.0, 0.0, False
    # all stems are same length & sr from demucs; sum into a mono mix
    length = min(s.shape[0] for s in stems.values())
    mix = np.zeros(length, dtype=np.float32)
    for s in stems.values():
        mix += s[:length] if s.ndim == 1 else s[:length].mean(axis=1).astype(np.float32)
    if not np.any(np.isfinite(mix)) or float(np.max(np.abs(mix))) < 1e-6:
        return 1.0, -120.0, 0.0, False
    meter = pyln.Meter(sr)
    measured = float(meter.integrated_loudness(mix.astype(np.float64)))
    if not np.isfinite(measured):
        return 1.0, -120.0, 0.0, False
    raw_gain_db = LOUDNESS_TARGET_LUFS - measured
    clamped = abs(raw_gain_db) > LOUDNESS_GAIN_CLAMP_DB
    gain_db = float(np.clip(raw_gain_db, -LOUDNESS_GAIN_CLAMP_DB, LOUDNESS_GAIN_CLAMP_DB))
    return float(10 ** (gain_db / 20.0)), measured, gain_db, clamped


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


def _trim_preroll(chunk: np.ndarray, sr: int, stem: str = "", tight: bool = False) -> tuple[np.ndarray, int]:
    """Trim leading quiet samples if the chunk doesn't start near its initial peak.
    Returns (trimmed_chunk, n_samples_trimmed).

    `tight` forces the percussive thresholds (smaller drop-db window, shorter lead-in)
    regardless of stem — used for short oneshots in non-percussive stems."""
    look = min(int(sr * PREROLL_TRIM_MS / 1000.0), chunk.shape[0] // 2)
    if look < 8:
        return chunk, 0
    head = np.abs(chunk[:look])
    peak_idx = int(np.argmax(head))
    peak = float(head[peak_idx])
    if peak <= 1e-6:
        return chunk, 0
    if tight:
        drop_db = PREROLL_DROP_DB_BY_STEM.get("drums", PREROLL_DROP_DB_DEFAULT)
        leadin_ms = PREROLL_LEADIN_MS_TIGHT
    else:
        drop_db = PREROLL_DROP_DB_BY_STEM.get(stem, PREROLL_DROP_DB_DEFAULT)
        leadin_ms = PREROLL_LEADIN_MS_TIGHT if stem in PREROLL_DROP_DB_BY_STEM else PREROLL_LEADIN_MS_DEFAULT
    drop = 10 ** (-drop_db / 20.0)
    threshold = peak * drop
    # earliest sample at-or-above threshold in [0, peak_idx]
    above = np.where(head[:peak_idx + 1] >= threshold)[0]
    if above.size == 0:
        return chunk, 0
    cut = int(above[0])
    cut = max(0, cut - int(sr * leadin_ms / 1000.0))
    return chunk[cut:], cut


def _audio_stats(chunk: np.ndarray, sr: int) -> dict:
    """Cheap per-slice audio stats used by scoring + provenance metadata."""
    mono = chunk if chunk.ndim == 1 else chunk.mean(axis=1)
    n = mono.shape[0]
    peak = float(np.max(np.abs(mono))) if n else 0.0
    rms = float(np.sqrt(np.mean(mono.astype(np.float64) ** 2)) + 1e-12)
    peak_db = 20.0 * np.log10(peak + 1e-12)
    rms_db = 20.0 * np.log10(rms)
    dc = float(np.mean(mono))
    head_n = min(n, int(sr * 0.030))
    tail_n = min(n, int(sr * 0.050))
    head_peak_db = 20.0 * np.log10(float(np.max(np.abs(mono[:head_n]))) + 1e-12) if head_n else -120.0
    tail_rms = float(np.sqrt(np.mean(mono[-tail_n:].astype(np.float64) ** 2)) + 1e-12) if tail_n else 1e-12
    tail_rms_db = 20.0 * np.log10(tail_rms)
    # loop seam: |first 10ms RMS − last 10ms RMS| in dB
    seam_n = min(n // 2, int(sr * 0.010))
    if seam_n > 0:
        a = float(np.sqrt(np.mean(mono[:seam_n].astype(np.float64) ** 2)) + 1e-12)
        b = float(np.sqrt(np.mean(mono[-seam_n:].astype(np.float64) ** 2)) + 1e-12)
        seam_delta_db = abs(20.0 * np.log10(a / b))
    else:
        seam_delta_db = 0.0
    return {
        "peak_dbfs": round(peak_db, 2),
        "rms_dbfs": round(rms_db, 2),
        "attack_db": round(head_peak_db, 2),     # peak in first 30ms
        "tail_db": round(tail_rms_db, 2),        # RMS in last 50ms
        "seam_delta_db": round(seam_delta_db, 2),
        "dc_offset": round(dc, 5),
    }


def _fingerprint(chunk: np.ndarray, sr: int) -> np.ndarray:
    """13-d MFCC-mean fingerprint for dedup + novelty. chroma_cqt is 50x slower and adds
    little discrimination here (most stems are timbral, not harmonic)."""
    mono = chunk if chunk.ndim == 1 else chunk.mean(axis=1)
    mono = mono.astype(np.float32)
    if mono.shape[0] < int(sr * 0.05):
        return np.zeros(13, dtype=np.float32)
    return librosa.feature.mfcc(y=mono, sr=sr, n_mfcc=13).mean(axis=1).astype(np.float32)


def _write_slice(y: np.ndarray, sr: int, start_s: float, end_s: float, path: Path,
                 ctx: ChopCtx | None = None, stem: str = "", trim: bool = True,
                 tight_trim: bool = False, want_fingerprint: bool = True) -> dict | None:
    """Write a slice if it passes the silence gate. Returns manifest entry or None.
    Entry carries full provenance + audio stats; fingerprint stashed in `_fp` (not serialized)."""
    s0 = max(0, int(start_s * sr))
    s1 = min(y.shape[0], int(end_s * sr))
    if s1 - s0 < int(sr * 0.02):  # < 20ms — too short
        return None
    chunk = y[s0:s1]
    if _db_rms(chunk) < SILENCE_DBFS:
        return None
    trimmed = 0
    if trim:
        # short slices in any stem should be tightly trimmed too
        force_tight = tight_trim or ((end_s - start_s) < SHORT_ONESHOT_SEC)
        chunk, trimmed = _trim_preroll(chunk, sr, stem=stem, tight=force_tight)
    chunk = _apply_fade(chunk, sr)
    # song-level loudness gain can push loud slices past full scale, and the
    # 16-bit write would hard-clip them; turn those down to -1 dBFS instead
    peak = float(np.max(np.abs(chunk))) if chunk.size else 0.0
    if peak > PEAK_CEILING:
        chunk = chunk * (PEAK_CEILING / peak)
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), chunk, sr)

    start_sample = s0 + trimmed
    end_sample = start_sample + chunk.shape[0]
    start_sec = start_sample / sr
    dur_sec = chunk.shape[0] / sr

    entry: dict = {
        "file": str(path),
        "start_sec": round(start_sec, 4),
        "dur_sec": round(dur_sec, 4),
        "start_sample": int(start_sample),
        "end_sample": int(end_sample),
        "sr": int(sr),
    }
    if stem:
        entry["stem"] = stem
    entry.update(_audio_stats(chunk, sr))

    if ctx is not None:
        entry["source_song"] = ctx.source_song
        entry["source_file"] = str(Path(ctx.source_dir) / f"{stem}.wav") if stem else ctx.source_dir
        if ctx.song_gain_db or ctx.song_lufs_measured:
            entry["song_gain_db"] = round(ctx.song_gain_db, 2)
            entry["song_lufs_measured"] = round(ctx.song_lufs_measured, 2)
        if ctx.bpm:
            entry["bpm"] = round(ctx.bpm, 2)
            entry["bar_count_float"] = round(dur_sec * ctx.bpm / 60.0 / 4.0, 3)
        if ctx.key:
            entry["key"] = ctx.key
            entry["key_confidence"] = round(ctx.key_confidence, 3)
        sec = ctx.section_at(start_sec)
        if sec is not None:
            entry["section"] = sec
        dbs = ctx.downbeats_in(start_sec, start_sec + dur_sec)
        if dbs:
            entry["downbeats_in_sample"] = [
                {"offset_sec": round(o, 4), "offset_sample": int(round(o * sr)), "downbeat_idx": idx}
                for o, idx in dbs
            ]

    if want_fingerprint:
        entry["_fp"] = _fingerprint(chunk, sr)
    return entry


def _extend_tail(y_mono: np.ndarray, sr: int, start_sample: int, nominal_end: int,
                 next_onset_sample: int, attack_peak: float) -> int:
    """Walk forward from nominal_end in 5ms windows. Stop when RMS falls TAIL_EXTEND_DROP_DB
    below attack_peak, or we'd hit (next_onset - TAIL_EXTEND_GUARD_MS). Returns new end sample."""
    if attack_peak <= 1e-6:
        return nominal_end
    target = attack_peak * (10 ** (-TAIL_EXTEND_DROP_DB / 20.0))
    guard = int(sr * TAIL_EXTEND_GUARD_MS / 1000.0)
    hard_cap = max(nominal_end, next_onset_sample - guard)
    win = max(1, int(sr * 0.005))
    pos = nominal_end
    while pos + win < hard_cap and pos + win < y_mono.shape[0]:
        window = y_mono[pos:pos + win]
        if window.size == 0:
            break
        rms = float(np.sqrt(np.mean(window.astype(np.float64) ** 2)))
        if rms < target:
            break
        pos += win
    return min(pos, hard_cap, y_mono.shape[0])


def _snap_zero_cross(y_mono: np.ndarray, sr: int, target_sample: int) -> int:
    """Find the closest zero-crossing within ±LOOP_SEAM_SNAP_MS of target."""
    win = int(sr * LOOP_SEAM_SNAP_MS / 1000.0)
    lo = max(1, target_sample - win)
    hi = min(y_mono.shape[0] - 1, target_sample + win)
    if hi <= lo:
        return target_sample
    seg = y_mono[lo:hi]
    signs = np.sign(seg)
    zc = np.where(np.diff(signs) != 0)[0]
    if zc.size == 0:
        return target_sample
    return int(lo + zc[np.argmin(np.abs(zc + lo - target_sample))])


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


def _grid_chops(stem_name: str, y: np.ndarray, sr: int, beats: list[float], downbeats: list[float],
                out_root: Path, ctx: ChopCtx) -> list[dict]:
    entries: list[dict] = []

    # 1-beat slices
    for i in range(len(beats) - 1):
        path = out_root / "grid" / "beat" / f"{i+1:04d}_beat{i+1:04d}_{beats[i]:.3f}.wav"
        e = _write_slice(y, sr, beats[i], beats[i + 1], path, ctx=ctx, stem=stem_name, tight_trim=True)
        if e:
            e.update({"mode": "grid", "grid": "beat"})
            entries.append(e)

    # bar-aligned slices: 1, 2, 4 bars
    for bars in (1, 2, 4):
        sub = f"{bars}bar"
        n = len(downbeats)
        for i in range(n - bars):
            start = downbeats[i]
            end = downbeats[i + bars]
            path = out_root / "grid" / sub / f"{i+1:04d}_bar{i+1:04d}_{start:.3f}.wav"
            e = _write_slice(y, sr, start, end, path, ctx=ctx, stem=stem_name)
            if e:
                e.update({"mode": "grid", "grid": sub, "bars": bars})
                entries.append(e)
    return entries


def _oneshot_chops(stem_name: str, y: np.ndarray, sr: int, out_root: Path, ctx: ChopCtx) -> list[dict]:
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
        nominal_end = min(next_t, float(onset_times[i]) + max_len)
        # tail extension: walk forward until RMS drops 40dB below the attack peak.
        # caps at 2*max_len and stops 5ms before next onset to avoid bleed.
        start_sample = int(float(t) * sr)
        attack_end = min(y_mono.shape[0], start_sample + max(1, int(sr * 0.030)))
        attack_peak = float(np.max(np.abs(y_mono[start_sample:attack_end]))) if attack_end > start_sample else 0.0
        hard_cap_t = float(t) + 2.0 * max_len
        extend_end_t = min(hard_cap_t, next_t)
        nominal_end_sample = int(nominal_end * sr)
        next_onset_sample = int(extend_end_t * sr)
        extended_sample = _extend_tail(y_mono, sr, start_sample, nominal_end_sample, next_onset_sample, attack_peak)
        end = extended_sample / sr
        ms = int((end - float(t)) * 1000)
        path = out_root / "oneshots" / f"{i+1:04d}_t{t:.3f}_{ms}ms.wav"
        e = _write_slice(y, sr, float(t), float(end), path, ctx=ctx, stem=stem_name, tight_trim=True)
        if e:
            e.update({"mode": "oneshot", "strength": round(float(strengths[i]), 4)})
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


def _loop_chops(stem_name: str, y: np.ndarray, sr: int, downbeats: list[float], out_root: Path,
                ctx: ChopCtx) -> list[dict]:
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
            # snap loop end to nearest zero-crossing within ±5ms — cleaner seam for looping
            y_mono = y if y.ndim == 1 else y.mean(axis=1)
            snapped_end_sample = _snap_zero_cross(y_mono, sr, int(end * sr))
            end = snapped_end_sample / sr
            score_str = f"{int(round(final * 100)):03d}"
            path = out_root / "loops" / f"{picks+1:03d}_{L}bar_{start:.3f}_score{score_str}.wav"
            e = _write_slice(y, sr, start, end, path, ctx=ctx, stem=stem_name, trim=False)
            if e:
                e.update({
                    "mode": "loop", "bars": L,
                    "loop_repeat_score": round(repeat_score, 4),
                    "loop_distinctiveness": round(distinct, 4),
                    "loop_contrast": round(contrast, 4),
                    "n_repeats": n_reps,
                })
                # crossfade the seam if mismatched — produces a *_loopable.wav sibling
                if e.get("seam_delta_db", 0.0) > 3.0:
                    _write_loopable_variant(path, sr)
                    e["loopable_variant"] = path.stem + "_loopable.wav"  # filename only, sibling to loop
                entries.append(e)
                seen_ranges.append(rng)
                picks += 1
    return entries


def _write_loopable_variant(path: Path, sr: int) -> None:
    """Read back the just-written loop and write a *_loopable.wav with a 3ms equal-power
    crossfade between tail and head — makes the seam click-free when looped."""
    y, file_sr = sf.read(str(path), always_2d=False)
    if y.ndim > 1:
        y = y.mean(axis=1)
    n = int(file_sr * LOOP_SEAM_CROSSFADE_MS / 1000.0)
    if n <= 1 or y.shape[0] < 4 * n:
        return
    fade = np.linspace(0.0, 1.0, n, dtype=y.dtype)
    head = y[:n].copy()
    tail = y[-n:].copy()
    # equal-power crossfade: tail fades out as head fades in over the loop seam.
    # we apply the crossfade to the tail end, so the file's last samples blend to head.
    cross = np.sqrt(1 - fade) * tail + np.sqrt(fade) * head
    out = y.copy()
    out[-n:] = cross
    sf.write(str(path.with_name(path.stem + "_loopable.wav")), out, file_sr)


def _compute_novelty(entries: list[dict]) -> None:
    """Per-stem novelty: distance from stem mean fingerprint, normalized 0–1. In place."""
    by_stem: dict[str, list[dict]] = {}
    for e in entries:
        if "_fp" in e:
            by_stem.setdefault(e["stem"], []).append(e)
    for stem, group in by_stem.items():
        feats = np.stack([e["_fp"] for e in group])
        mean = feats.mean(axis=0)
        dists = np.linalg.norm(feats - mean, axis=1)
        denom = float(dists.max()) if dists.size and dists.max() > 1e-9 else 1.0
        for e, d in zip(group, dists):
            e["novelty"] = round(float(d) / denom, 4)


def _norm_clip(x: float, lo: float, hi: float) -> float:
    if hi <= lo:
        return 0.0
    return float(np.clip((x - lo) / (hi - lo), 0.0, 1.0))


def _compute_unified_score(entries: list[dict]) -> None:
    """Composite score across modes — components stored alongside, weighted sum becomes `score`."""
    for e in entries:
        # transient quality: head peak rising above RMS. -inf..+inf, typically 3..30dB. map 3->0, 30->1.
        tq_raw = e.get("attack_db", -120.0) - e.get("rms_dbfs", -120.0)
        e["transient_quality"] = round(_norm_clip(tq_raw, 3.0, 30.0), 4)
        # tail quality: lower tail RMS relative to peak ⇒ cleaner release. peak - tail in dB.
        tail_drop = e.get("peak_dbfs", -120.0) - e.get("tail_db", -120.0)
        e["tail_quality"] = round(_norm_clip(tail_drop, 0.0, 30.0), 4)
        # loudness: bell around -14 dBFS RMS. penalize very quiet AND clipped (>-3dBFS).
        rms_db = e.get("rms_dbfs", -120.0)
        e["loudness"] = round(max(0.0, 1.0 - abs(rms_db + 14.0) / 26.0), 4)
        # length fit: bell around stem-typical length.
        target = LENGTH_TARGET.get(e.get("stem", ""), 0.5)
        ratio = e.get("dur_sec", 0.0) / max(1e-3, target)
        e["length_fit"] = round(max(0.0, 1.0 - abs(np.log2(max(ratio, 1e-3)))), 4)
        # loops keep their existing structural metrics, normalized similarly
        rep = e.get("loop_repeat_score", 0.0)
        dist = e.get("loop_distinctiveness", 0.0)
        cont = max(0.0, e.get("loop_contrast", 0.0))
        components = {
            "transient_quality": e["transient_quality"],
            "tail_quality": e["tail_quality"],
            "loudness": e["loudness"],
            "length_fit": e["length_fit"],
            "novelty": e.get("novelty", 0.0),
            "repeat_score": rep,
            "distinctiveness": dist,
            "contrast": cont,
        }
        score = sum(SCORE_WEIGHTS[k] * components[k] for k in SCORE_WEIGHTS)
        e["score"] = round(float(score), 4)


def _dedup(entries: list[dict], out_dir: Path) -> tuple[list[dict], int]:
    """Greedy near-duplicate dedup per (song, stem, mode-family). Keeps highest-scoring exemplar,
    deletes others from disk. Returns (kept_entries, n_deleted).
    Records cluster_size + representative_of on the surviving exemplar."""
    groups: dict[tuple, list[dict]] = {}
    # grid slices are redundant by design; loops are already curated for non-overlap and tend
    # to fingerprint very similarly (that's their whole purpose). Only dedup oneshots.
    skip_modes = {"grid", "loop"}
    for e in entries:
        if e.get("mode") in skip_modes or "_fp" not in e:
            continue
        key = (e.get("source_song", ""), e.get("stem", ""), e.get("mode", ""))
        groups.setdefault(key, []).append(e)

    deleted: set[str] = set()
    for _, group in groups.items():
        group_sorted = sorted(group, key=lambda x: -x.get("score", 0.0))
        feats = np.stack([e["_fp"] for e in group_sorted])
        norms = np.linalg.norm(feats, axis=1, keepdims=True) + 1e-9
        feats_n = feats / norms
        assigned = [-1] * len(group_sorted)
        clusters: list[list[int]] = []
        for i in range(len(group_sorted)):
            best_c, best_d = -1, DEDUP_DIST
            for c_idx, members in enumerate(clusters):
                exemplar = members[0]
                d = 1.0 - float(np.dot(feats_n[i], feats_n[exemplar]))
                if d < best_d:
                    best_d, best_c = d, c_idx
            if best_c < 0:
                clusters.append([i])
                assigned[i] = len(clusters) - 1
            else:
                clusters[best_c].append(i)
                assigned[i] = best_c
        for members in clusters:
            exemplar = group_sorted[members[0]]
            dups = [group_sorted[j] for j in members[1:]]
            if dups:
                exemplar["dup_cluster_size"] = len(members)
                exemplar["representative_of"] = [d["file"] for d in dups]
            for d in dups:
                fpath = out_dir / d["file"]
                try:
                    fpath.unlink()
                except FileNotFoundError:
                    pass
                # also drop a *_loopable.wav sibling if it exists
                lv = d.get("loopable_variant")
                if lv:
                    try:
                        (out_dir / lv).unlink()
                    except FileNotFoundError:
                        pass
                deleted.add(d["file"])

    kept = [e for e in entries if e["file"] not in deleted]
    return kept, len(deleted)


def _finalize_wavs(out_dir: Path, entries: list[dict]) -> None:
    """Embed iXML provenance + cue markers (downbeats) in every surviving WAV."""
    for e in entries:
        path = out_dir / e["file"]
        if not path.exists():
            continue
        # build cues: optional sample-start cue + downbeats
        cues: list[tuple[int, str]] = []
        for db in e.get("downbeats_in_sample", []) or []:
            cues.append((int(db["offset_sample"]), f"db{db['downbeat_idx']}"))
        # provenance metadata: copy entry minus heavy/internal fields
        meta = {k: v for k, v in e.items() if not k.startswith("_")}
        try:
            append_metadata(path, meta, cues)
        except Exception as ex:
            print(f"  [warn] metadata embed failed for {e['file']}: {ex}")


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

    # 3) diverse oneshots per stem: 8 per stem via farthest-point sampling using cached fingerprints
    for stem in STEMS:
        shots = [e for e in manifest if e.get("mode") == "oneshot" and e.get("stem") == stem and "_fp" in e]
        if len(shots) < 3:
            continue
        feats_arr = np.stack([e["_fp"] for e in shots])
        scores_arr = np.array([e.get("score", e.get("strength", 0.0)) for e in shots])
        idxs = _farthest_point_pick(feats_arr, scores_arr, k=8)
        for rank, j in enumerate(idxs):
            e = shots[j]
            add(e, f"oneshots_{stem}",
                f"{rank+1:02d}_t{e['start_sec']:.2f}",
                f"diverse oneshot from {stem} (farthest-point pick)")

    # 4) "most novel" moments globally: oneshots farthest from their stem's mean fingerprint
    novel_picks: list[tuple[float, dict]] = []
    for stem in STEMS:
        shots = [e for e in manifest if e.get("mode") == "oneshot" and e.get("stem") == stem and "_fp" in e]
        if len(shots) < 5:
            continue
        feats_arr = np.stack([e["_fp"] for e in shots])
        keep = shots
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

    # strip non-serializable fingerprint before persisting
    picks_clean = [{k: v for k, v in p.items() if k != "_fp"} for p in picks]
    (hl_root / "highlights.json").write_text(json.dumps({"n_highlights": len(picks_clean), "picks": picks_clean}, indent=2))
    return picks_clean


def load_song_stems(stem_dir: Path, song_dir: Path, beat_times: list[float], analysis: dict | None,
                    timings: dict | None = None) -> tuple[dict[str, np.ndarray], int, ChopCtx]:
    """Load every stem as mono float32, phase-align the downbeat grid on the drums and apply
    one song-level loudness gain. Returns (stems, sr, ctx). Shared by the first chop and by
    the on-demand "more samples" cuts, so both cut the same audio on the same grid."""
    totals = (timings if timings is not None else {}).setdefault("totals", {})
    a = analysis or {}
    ctx = ChopCtx(
        source_song=song_dir.name,
        source_dir=str(stem_dir),
        bpm=float(a.get("bpm", 0.0) or 0.0),
        key=str((a.get("key") or {}).get("key", "")),
        key_confidence=float((a.get("key") or {}).get("confidence", 0.0) or 0.0),
        beats=list(beat_times),
        sections=list(a.get("sections") or []),
    )

    # load every stem into memory so we can measure the full-mix loudness
    # and apply one shared gain across all stems before chopping.
    stems: dict[str, np.ndarray] = {}
    sr = 0
    for stem in STEMS:
        wav = stem_dir / f"{stem}.wav"
        if not wav.exists():
            print(f"  [skip] {stem}: no file")
            continue
        t0 = time.perf_counter()
        y, sr = sf.read(str(wav), always_2d=False)
        stems[stem] = (y.mean(axis=1) if y.ndim > 1 else y).astype(np.float32)
        if timings is not None:
            timings.setdefault("per_stem", {}).setdefault(stem, {})["load"] = round(time.perf_counter() - t0, 3)

    # bars start on the beat tracker's downbeats; songs analysed before it had them guess from the drum stem
    phase = a.get("downbeat_phase")
    if phase is None:
        phase = 0
        if "drums" in stems:
            t0 = time.perf_counter()
            phase = _pick_grid_phase(stems["drums"], sr, beat_times)
            totals["phase_detect"] = time.perf_counter() - t0
            print(f"  grid phase: {phase} (offset beats; chose in {totals['phase_detect']:.2f}s)")
    ctx.downbeats = _downbeats(beat_times, int(phase))

    # per-song loudness gain: measure the summed mix, derive one scalar, apply to every stem.
    if stems:
        t0 = time.perf_counter()
        gain, measured_lufs, gain_db, clamped = _compute_song_gain(stems, sr)
        totals["loudness"] = round(time.perf_counter() - t0, 3)
        ctx.song_lufs_measured = measured_lufs
        ctx.song_gain_db = gain_db
        clamp_str = " (clamped)" if clamped else ""
        print(f"  loudness: measured {measured_lufs:6.2f} LUFS → {gain_db:+5.2f} dB gain{clamp_str} "
              f"in {totals['loudness']:.2f}s")
        if gain != 1.0:
            stems = {k: y * gain for k, y in stems.items()}
    return stems, sr, ctx


def chop_stems(stem_dir: Path, out_dir: Path, beat_times: list[float], modes: set[str],
               analysis: dict | None = None, strategy: str | None = None) -> Path:
    """Slice each stem in stem_dir into samples/ subdirs by mode. Writes index.json.
    `analysis` is the song-level summary dict (bpm, key, sections, …) — passed through to each
    sample's metadata for provenance + scoring."""
    out_dir.mkdir(parents=True, exist_ok=True)
    t_total = time.perf_counter()
    timings: dict = {"per_stem": {}, "totals": {}}

    # out_dir is <song>/samples, an atomic staging dir beside it, or <song>/eval/samples-<strategy>
    song_dir = out_dir.parent
    if song_dir.name == "eval":
        song_dir = song_dir.parent
    loaded, sr, ctx = load_song_stems(stem_dir, song_dir, beat_times, analysis, timings)
    downbeats = ctx.downbeats

    manifest: list[dict] = []
    if strategy == "musical":
        # curated selection competes across stems, so it runs once per song
        from chop_strategies import curate_song
        with _timer("strategy:musical", timings["totals"], "strategy"):
            manifest = curate_song(loaded, sr, downbeats, out_dir, ctx)
        print(f"        ({len(manifest)} slices)")
    for stem in STEMS:
        if stem not in loaded or strategy == "musical":
            continue
        y = loaded[stem]
        t_load = timings["per_stem"][stem]["load"]
        t_stem = time.perf_counter()
        print(f"  → {stem}.wav")
        print(f"      {'load':<22} {t_load:6.2f}s")
        stem_out = out_dir / stem
        stem_t = {"load": t_load}

        if strategy:
            # strategy mode replaces raw grid/oneshots/loops with curated slicing.
            from chop_strategies import run_strategy
            with _timer(f"strategy:{strategy}", stem_t, "strategy"):
                entries = run_strategy(strategy, stem, y, sr, downbeats, stem_out, ctx)
            print(f"        ({len(entries)} slices)")
            manifest.extend(entries)
        else:
            if "grid" in modes:
                with _timer("grid", stem_t, "grid"):
                    entries = _grid_chops(stem, y, sr, beat_times, downbeats, stem_out, ctx)
                print(f"        ({len(entries)} slices)")
                manifest.extend(entries)
            if "oneshots" in modes:
                with _timer("oneshots", stem_t, "oneshots"):
                    entries = _oneshot_chops(stem, y, sr, stem_out, ctx)
                print(f"        ({len(entries)} slices)")
                manifest.extend(entries)
            if "loops" in modes:
                with _timer("loops", stem_t, "loops"):
                    entries = _loop_chops(stem, y, sr, downbeats, stem_out, ctx)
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

    # scoring + dedup + finalize WAV metadata
    if manifest:
        t0 = time.perf_counter()
        _compute_novelty(manifest)
        _compute_unified_score(manifest)
        timings["totals"]["scoring"] = round(time.perf_counter() - t0, 3)
        print(f"  scoring: {timings['totals']['scoring']:.2f}s")

        # strategies already do their own selection / curation, so skip the raw-mode dedup.
        if not strategy:
            t0 = time.perf_counter()
            manifest, n_dedup = _dedup(manifest, out_dir)
            timings["totals"]["dedup"] = round(time.perf_counter() - t0, 3)
            print(f"  dedup: deleted {n_dedup} duplicates in {timings['totals']['dedup']:.2f}s")

        t0 = time.perf_counter()
        from notes import label_entries
        label_entries(out_dir, manifest)  # drum hits and stabs: their note, when it's steady
        timings["totals"]["notes"] = round(time.perf_counter() - t0, 3)
        print(f"  notes: {timings['totals']['notes']:.2f}s")

        t0 = time.perf_counter()
        _finalize_wavs(out_dir, manifest)
        timings["totals"]["embed_meta"] = round(time.perf_counter() - t0, 3)
        print(f"  embed_meta: {timings['totals']['embed_meta']:.2f}s")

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

    # strip in-memory-only fields (e.g. the `_fp` MFCC fingerprint)
    clean = [{k: v for k, v in e.items() if not k.startswith("_")} for e in manifest]
    index_path = out_dir / "index.json"
    index_path.write_text(json.dumps({
        "n_samples": len(clean),
        "strategy": strategy,
        "samples": clean,
        "timings": timings,
    }, indent=2))
    return index_path


def _cli():
    import argparse
    ap = argparse.ArgumentParser(description="Auto-chop demucs stems into a sample library.")
    ap.add_argument("stem_dir", help="dir with bass.wav, drums.wav, etc. (a demucs output folder)")
    ap.add_argument("beats_txt", help="path to beats.txt (one float per line)")
    ap.add_argument("out_dir", help="dir to write samples/ tree into")
    ap.add_argument("--mode", default="curated",
                    choices=["curated", "all", "grid", "oneshots", "loops", "highlights"])
    ap.add_argument("--strategy", default=None, choices=["phrase", "onset-snap", "musical"],
                    help="curated slicing strategy; replaces grid/oneshots/loops emission")
    ap.add_argument("--analysis-json", default=None, help="path to analysis.json — populates bpm/key/sections on every sample")
    args = ap.parse_args()
    beats = [float(x) for x in Path(args.beats_txt).read_text().split() if x.strip()]
    strategy = args.strategy
    if args.mode == "curated":
        modes = set()
        strategy = strategy or "musical"
    elif args.mode in ("all", "highlights"):
        # highlights needs the other modes' outputs; run them all
        modes = {"grid", "oneshots", "loops", "highlights"}
    else:
        modes = {args.mode}
    analysis = None
    if args.analysis_json:
        analysis = json.loads(Path(args.analysis_json).read_text())
    out_dir = Path(args.out_dir)
    if strategy:
        # build beside the old set and swap, so a re-chop never leaves stale slices behind
        from fs_utils import atomic_build_directory
        idx = atomic_build_directory(out_dir, lambda staging: chop_stems(
            Path(args.stem_dir), staging, beats, modes, analysis=analysis, strategy=strategy))
    else:
        idx = chop_stems(Path(args.stem_dir), out_dir, beats, modes, analysis=analysis)
    print(f"wrote {idx}")


if __name__ == "__main__":
    _cli()
