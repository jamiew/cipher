"""Where a hit starts, so one-hits and recut hits begin just before their attack."""

from __future__ import annotations

import numpy as np

PREROLL_SEC = 0.001  # cut this much before the attack, so the very front of the hit survives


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
    level = maximum_filter1d(np.abs(y[a:b]), size=w, origin=(w - 1) // 2)[::step]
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
    peak = float(level[m:m + 2 * span + int(0.005 * sr // step)].max())
    bed = float(np.median(level[max(0, m - int(0.01 * sr // step)):max(1, m - span)]))
    below = np.nonzero(level[:m + span + 1] <= bed + 0.15 * (peak - bed))[0]
    i = int(below[-1]) + 1 if below.size else m
    return max(0.0, (a + i * step) / sr - PREROLL_SEC)
