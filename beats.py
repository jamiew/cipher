"""The beat grid: beatgrid's exact tempo for steady music, Beat This!'s beats for music that drifts.

Both come from phrase-dj's grid benchmark (1,171 songs against djay Pro's grids, PR #9 there):
- beatgrid (github.com/tha23rd/beatgrid) fits one exact tempo, or a few: 94-98% of beats within 15 ms
  of djay's on dance, hip hop and drum & bass, but about half on a live band.
- Beat This! (github.com/CPJKU/beat_this) places every beat on its own, so it follows a drummer.
  Its beats land 7.6 ms late and wobble on its 20 ms frames, so they're moved earlier, smoothed,
  and each bar is held at one tempo.
We keep beatgrid's grid when 85% of its beats agree with Beat This!'s within 25 ms, else Beat This!'s.
librosa's tracker, which this replaces, put 1% of beats within 15 ms of djay's.
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import numpy as np

SHIFT_SEC = 0.0076  # Beat This! lands this much after the attack (the benchmark's median song)
SMOOTH_BEATS = 9  # its beats smoothed over this many
AGREE_SEC, AGREE_SHARE = 0.025, 0.85
TEMPO_LO, TEMPO_HI = 72.0, 180.0  # DJ tempo range: a half- or double-time count is folded into it
BEATS_PER_BAR = 4
MIN_BEATS = 18

_tracker = None


def _beat_this():
    global _tracker
    if _tracker is None:
        import torch
        from beat_this.inference import Audio2Beats

        device = "mps" if torch.backends.mps.is_available() else "cuda" if torch.cuda.is_available() else "cpu"
        _tracker = Audio2Beats(checkpoint_path="final0", device=device, dbn=False)
    return _tracker


def beat_step(beats: np.ndarray) -> float:
    """Seconds per beat: the mean of the gaps near the median one (one gap is up to 20 ms out)."""
    gaps = np.diff(beats)
    med = float(np.median(gaps))
    near = gaps[np.abs(gaps - med) < 0.15 * med]
    return float(near.mean()) if len(near) else med


def phase_of(beats: np.ndarray, downbeats: np.ndarray) -> int:
    """Which beat (0-3) starts the bars: the one most of the tracker's downbeats land nearest."""
    if not len(downbeats) or len(beats) < 2:
        return 0
    idx = np.abs(beats[None, :] - downbeats[:, None]).argmin(axis=1) % BEATS_PER_BAR
    return int(np.bincount(idx, minlength=BEATS_PER_BAR).argmax())


def bars(beats: np.ndarray, downbeats: np.ndarray) -> tuple[np.ndarray, int]:
    """The beats rebuilt bar by bar between the tracker's downbeats, so one missed or extra beat can't move every bar
    after it. Downbeats are chained where each gap is about a whole number of bars at the local tempo (a stray one is
    skipped); a bar keeps the tracker's beats when it has the right number, else they're spread evenly. Returns the
    beats and which one (0-3) starts the bars."""
    gaps = np.diff(beats)
    d = np.sort(downbeats)
    if len(beats) < 8 or len(d) < 4:
        return beats, phase_of(beats, d)

    def bar_len(t: float) -> float:
        i = int(np.searchsorted(beats, t))
        return BEATS_PER_BAR * float(np.median(gaps[max(0, i - 8) : i + 8]))

    # the longest chain of downbeats a whole number of bars apart (a skipped bar costs a little)
    score, prev = np.ones(len(d)), np.full(len(d), -1)
    for j in range(1, len(d)):
        for i in range(max(0, j - 9), j):
            span, length = d[j] - d[i], bar_len(d[i])
            k = max(1, round(span / length))
            gain = (1.0 if abs(span / k - length) / length < 0.12 else -1.5) - 0.25 * (k - 1)
            if score[i] + gain > score[j]:
                score[j], prev[j] = score[i] + gain, i
    chain, j = [], int(np.argmax(score))
    while j >= 0:
        chain.append(float(d[j]))
        j = int(prev[j])
    chain.reverse()
    if len(chain) < 4:
        return beats, phase_of(beats, d)
    lead = beats[beats < chain[0] - 0.03]
    out = [lead]
    for a, b in zip(chain, chain[1:]):
        n = BEATS_PER_BAR * max(1, round((b - a) / bar_len(a)))
        inner = beats[(beats >= a - 0.03) & (beats < b - 0.03)]
        out.append(inner if len(inner) == n else np.linspace(a, b, n, endpoint=False))
    out.append(beats[beats >= chain[-1] - 0.03])
    return np.concatenate(out), len(lead) % BEATS_PER_BAR


def fold(beats: np.ndarray, phase: int) -> tuple[np.ndarray, int]:
    """The grid at a tempo in TEMPO_LO-TEMPO_HI: every other beat dropped (keeping the downbeats) while too fast, one
    added halfway between each two while too slow."""
    for _ in range(3):
        bpm = 60 / beat_step(beats)
        if bpm >= TEMPO_HI and len(beats) >= 2 * MIN_BEATS:
            beats, phase = beats[phase % 2 :: 2], phase // 2
        elif bpm < TEMPO_LO:
            mid = (beats[:-1] + beats[1:]) / 2
            beats = np.insert(beats, np.arange(1, len(beats)), mid)
            phase *= 2
        else:
            break
    return beats, phase % BEATS_PER_BAR


def fill_ends(beats: np.ndarray, phase: int, duration: float) -> tuple[np.ndarray, int]:
    """Carry the grid through a beatless intro and outro at the nearby tempo, so the whole song is on a beat."""
    first, last = beat_step(beats[:17]), beat_step(beats[-17:])
    n = int(beats[0] / first)
    before = beats[0] - first * np.arange(n, 0, -1)
    after = beats[-1] + last * np.arange(1, int((duration - beats[-1]) / last) + 1)
    return np.concatenate([before, beats, after]), (phase + n) % BEATS_PER_BAR


def steady_bars(beats: np.ndarray, phase: int) -> np.ndarray:
    """Beats moved onto the attack, smoothed, then spread evenly inside each bar, so the tempo only changes on bar
    lines (steadier loops, no less accurate)."""
    from scipy.signal import savgol_filter

    b = beats - SHIFT_SEC
    if len(b) >= SMOOTH_BEATS:
        b = np.asarray(savgol_filter(b, SMOOTH_BEATS, 2), dtype=float)
    out = b.copy()
    for i in range(phase, len(b) - BEATS_PER_BAR, BEATS_PER_BAR):
        out[i : i + BEATS_PER_BAR] = np.linspace(b[i], b[i + BEATS_PER_BAR], BEATS_PER_BAR, endpoint=False)
    return out


def beat_this_grid(y: np.ndarray, sr: int) -> tuple[np.ndarray, int]:
    """Beat This!'s grid for a mono signal: bars from its downbeats, folded into DJ tempo, carried to both ends,
    steadied."""
    raw, down = _beat_this()(y, sr)
    beats = np.asarray(raw, dtype=float)
    if len(beats) < MIN_BEATS:
        raise ValueError("no steady beat found")
    beats, phase = fold(*bars(beats, np.asarray(down, dtype=float)))
    beats, phase = fill_ends(beats, phase, len(y) / sr)
    beats = steady_bars(beats, phase)
    keep = beats >= 0
    return beats[keep], (phase - int((~keep).sum())) % BEATS_PER_BAR


def beatgrid_grid(wav: Path) -> tuple[np.ndarray, int, list[str]] | None:
    """beatgrid's grid, with tempo segments where the song changes, folded into DJ tempo; None without a steady beat."""
    import beatgrid

    r = beatgrid.analyze(str(wav), tempo="variable")
    g = r.get("grid")
    if not g or len(g["beats"]) < 2 * MIN_BEATS:
        return None
    beats = np.asarray(g["beats"], dtype=float)
    down = beats[np.asarray(g["is_downbeat"], dtype=bool)]
    beats, phase = fold(beats, phase_of(beats, down))
    return beats, phase, list(r.get("review") or [])


def agreement(a: np.ndarray, b: np.ndarray, tol: float = AGREE_SEC) -> float:
    """F-measure of two grids' beats within `tol`, where both have beats (0-1)."""
    lo, hi = max(a[0], b[0]) - tol, min(a[-1], b[-1]) + tol
    a, b = a[(a >= lo) & (a <= hi)], b[(b >= lo) & (b <= hi)]
    if len(a) < 2 or len(b) < 2:
        return 0.0

    def near(ref: np.ndarray, x: np.ndarray) -> float:
        j = np.clip(np.searchsorted(ref, x), 1, len(ref) - 1)
        return float((np.minimum(np.abs(ref[j] - x), np.abs(ref[j - 1] - x)) <= tol).mean())

    p, q = near(a, b), near(b, a)
    return 2 * p * q / (p + q) if p + q else 0.0


def _wav_copy(src: Path, dest: Path) -> None:
    """beatgrid only decodes plain formats (no Opus/WebM): hand it a WAV."""
    import imageio_ffmpeg

    subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-i",
            str(src),
            "-vn",
            "-ac",
            "2",
            "-ar",
            "44100",
            "-c:a",
            "pcm_s16le",
            str(dest),
        ],
        check=True,
    )


def track(src: Path, y: np.ndarray, sr: int) -> dict:
    """The song's grid. `y` is its mono audio at `sr`. Returns beats, bpm, which beat starts the bars (downbeat_phase),
    which tracker's grid was kept, how well the two agreed, and beatgrid's reasons to check it by ear."""
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "song.wav"
        _wav_copy(src, wav)
        bg = beatgrid_grid(wav)
    try:
        bt = beat_this_grid(y, sr)
    except ValueError:
        if bg is None:
            raise
        bt = None
    agree = agreement(bt[0], bg[0]) if bt and bg else None
    if bg and (bt is None or (agree or 0) >= AGREE_SHARE):
        beats, phase, picked = bg[0], bg[1], "beatgrid"
    else:
        assert bt is not None
        beats, phase, picked = bt[0], bt[1], "beat_this"
    return {
        "beats": [round(float(b), 4) for b in beats],
        "bpm": round(60 / beat_step(beats), 2),
        "downbeat_phase": phase,
        "grid": picked,
        "agreement": None if agree is None else round(agree, 3),
        "review": bg[2] if bg else [],
    }
