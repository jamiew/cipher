"""Where a hit starts, so one-hits and recut hits begin just before their attack, and where
the next one starts, so a one-hit ends before it."""

from __future__ import annotations

import numpy as np

PREROLL_SEC = 0.001  # cut this much before the attack, so the very front of the hit survives
NEXT_HIT_RISE_DB = 6.0  # a 2 ms window this much louder than all of the 10 ms before it is a new hit
NEXT_HIT_GAP_SEC = 0.015  # a one-hit ends this long before the next hit's jump (then fades out)
HIT_BODY_SEC = 0.03  # a hit's own first 30 ms can't hold the next hit


def clean_end(y: np.ndarray, sr: int, start: float, end: float) -> float:
    """`end`, pulled in to NEXT_HIT_GAP_SEC before the next hit when one starts before
    end + NEXT_HIT_GAP_SEC, so a one-hit holds one sound and none of the next one's attack. The
    next hit is the first sudden jump in level after the hit's own body, within 50 dB of its
    peak: a 2 ms window, slid every 0.5 ms so where the cut starts doesn't move the verdict.
    It works off the audio itself, because an onset detector marks a hit a frame or two into it."""
    from numpy.lib.stride_tricks import sliding_window_view

    w, hop = max(1, int(0.002 * sr)), max(1, int(0.0005 * sr))
    a, b = max(0, int(start * sr)), min(len(y), int((end + NEXT_HIT_GAP_SEC + 0.004) * sr))
    if b - a < int(HIT_BODY_SEC * sr) + w:
        return end
    mono = y[a:b] if y.ndim == 1 else y[a:b].mean(axis=1)
    energy = np.concatenate([[0.0], np.cumsum(mono.astype(np.float64) ** 2)])
    pos = np.arange(0, b - a - w + 1, hop)
    db = 10 * np.log10((energy[pos + w] - energy[pos]) / w + 1e-12)
    gap = w // hop  # the windows before one that don't overlap it ...
    span = int(0.01 * sr) // hop  # ... over the 10 ms before it
    if len(db) <= gap + span:
        return end
    before = sliding_window_view(db, span).max(axis=1)  # before[k] = loudest of db[k:k + span]
    j = np.arange(gap + span, len(db))
    jump = (
        (db[j] - before[j - gap - span] > NEXT_HIT_RISE_DB)
        & (db[j] > db.max() - 50)
        & (pos[j] >= int(HIT_BODY_SEC * sr))
    )
    if not jump.any():
        return end
    at = start + float(pos[j[int(np.argmax(jump))]]) / sr
    return min(end, max(start + HIT_BODY_SEC, at - NEXT_HIT_GAP_SEC))


def attack_start(y: np.ndarray, sr: int, t: float, back: float = 0.012, ahead: float = 0.03) -> float:
    """Where the hit near `t` starts, minus PREROLL_SEC; `t` itself when nothing rises there
    (see find_attack)."""
    found = find_attack(y, sr, t, back, ahead)
    return t if found is None else found


def find_attack(y: np.ndarray, sr: int, t: float, back: float = 0.012, ahead: float = 0.03) -> float | None:
    """Where the hit near `t` starts, minus PREROLL_SEC, or None when nothing rises there.
    Within `back` before and `ahead` after t it takes the first rise in level that's at least
    half as steep as the steepest one, then walks back to where the level first left what was
    ringing before it: 15% of the way from that bed up to the hit's peak. The level is a
    trailing 5 ms peak: smooth enough that a kick's slow wave doesn't look like rises, but it
    jumps the moment a hit arrives. The first strong rise, not the steepest, because a kick's
    body or a snare's second crack often rises harder than its click. A plain level threshold
    can't do this on a busy stem: the kit is often still ringing at 30-40% of the next hit,
    so it trips too early or the cut lands late."""
    from scipy.ndimage import maximum_filter1d

    step = max(1, int(sr * 0.00025))
    k = max(1, int(sr * 0.001))
    pad = 0.015  # audio before the window, to measure the bed the hit rises out of
    a = max(0, int((t - back - pad) * sr))
    b = min(len(y), int((t + ahead + 0.005) * sr))
    if b - a < 8 * k:
        return None
    w = 5 * k
    mono = y[a:b] if y.ndim == 1 else y[a:b].mean(axis=1)
    level = maximum_filter1d(np.abs(mono), size=w, origin=(w - 1) // 2)[::step]
    span = max(1, k // step)  # rise over 1 ms, so noise doesn't win
    rise = level[span:] - level[:-span]
    lo = max(0, int(((t - back) * sr - a) // step))
    hi = len(rise) - int(0.005 * sr // step)
    if hi <= lo or rise[lo:hi].max() <= 0:
        return None
    strong = np.nonzero(rise[lo:hi] >= 0.5 * rise[lo:hi].max())[0]
    m = lo + int(strong[0])
    while m + 1 < hi and rise[m + 1] > rise[m]:  # climb to the top of that rise
        m += 1
    peak = float(level[m : m + 2 * span + int(0.005 * sr // step)].max())
    bed = float(np.median(level[max(0, m - int(0.01 * sr // step)) : max(1, m - span)]))
    below = np.nonzero(level[: m + span + 1] <= bed + 0.15 * (peak - bed))[0]
    i = int(below[-1]) + 1 if below.size else m
    return max(0.0, (a + i * step) / sr - PREROLL_SEC)
