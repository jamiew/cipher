"""Use the same cut checks for both sides of a listening comparison."""

import numpy as np

import attacks
from chop import loop_wrap
from digitakt import MAX_STRETCH, _stretch_loop


def _measure(y: np.ndarray, sr: int, hit: bool, target: int | None) -> tuple[dict, int, int]:
    peak = max(float(y.max()), -float(y.min()))
    flags = []
    start, end = 0, len(y)
    jump = float(np.abs(y[-1] - y[0]).max())
    if peak < 1e-5:
        flags.append("silent")
    else:
        if peak >= 0.9999:
            flags.append("near clipping")
        if hit:
            # Search near the first audible frame, not the loudest hit in the file.
            level = np.max(np.abs(y), axis=1)
            first = int(np.argmax(level >= 0.01 * peak))
            onset = attacks.attack_start(level, sr, first / sr)
            if onset > 0.003 and first > 0.003 * sr:
                start = min(first, round(onset * sr))
                flags.append("late attack")
            end = round(attacks.clean_end(level, sr, start / sr, len(y) / sr) * sr)
            if end < len(y):
                flags.append("second hit")
            if np.abs(y[[0, -1]]).max() > 0.03 * peak:
                flags.append("hard cut")
        elif jump > 0.08 * peak:
            flags.append("abrupt join")
    drift = None if target is None else (len(y) - target) * 1000 / sr
    if drift is not None and abs(drift) > 3:
        flags.append("off grid")
    return (
        {
            "score": 0 if "silent" in flags else max(0, 100 - 20 * len(flags)),
            "flags": flags,
            "duration_sec": len(y) / sr,
            "join_delta": jump,
            "drift_ms": drift,
        },
        start,
        end,
    )


def check_sample(y: np.ndarray, sr: int, hit: bool, bpm: float | None, bars: int | None) -> tuple[dict, np.ndarray]:
    tempo = bpm or 120.0
    target = round(sr * bars * 240 / tempo) if bars else None
    before, start, end = _measure(y, sr, hit, target)
    fixed = y[start:end] if hit else y
    skipped = False
    if target and target != len(y):
        ratio = len(y) / target
        if abs(ratio - 1) <= MAX_STRETCH:
            plan = {"bars": bars, "bpm": tempo, "ratio": ratio, "offsets": [0.0]}
            _, stretched = _stretch_loop(y, sr, plan)
            fixed = (
                stretched[:target]
                if len(stretched) >= target
                else np.pad(stretched, ((0, target - len(stretched)), (0, 0)))
            )
        else:
            skipped = True
    if hit and len(fixed) >= 4 and (end != len(y) or start or "hard cut" in before["flags"]):
        fixed = fixed.copy()
        front = min(len(fixed) // 2, max(2, round(sr * 0.0005)))
        tail = min(len(fixed) // 2, max(2, round(sr * 0.003)))
        fixed[:front] *= np.linspace(0, 1, front)[:, None]
        fixed[-tail:] *= np.linspace(1, 0, tail)[:, None]
    elif not hit and ("abrupt join" in before["flags"] or fixed is not y):
        # A standalone cut has no pre-roll. Ease into its first value without moving beat one.
        n = min((len(fixed) - 1) // 2, round(sr * 0.002))
        if n >= 2:
            fixed = loop_wrap(fixed, np.broadcast_to(fixed[0], (n, fixed.shape[1])))
    after = before if fixed is y else _measure(fixed, sr, hit, target)[0]
    return {"bpm": tempo, "before": before, "after": after, "stretch_skipped": skipped}, fixed
