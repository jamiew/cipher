"""Old record mode: spot transfers of old records, and take their clicks and hiss off before separation.
Measurements and what we tried: docs/old-records.md."""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

SR = 44100
RMS = 0.1  # both the detector and the noise floor below assume this level
# Threshold 3: at 2 the crackle on a brass band starts to follow the music, and higher leaves more clicks
DECLICK = "adeclick=w=20:o=75:a=2:t=3:b=2"
DENOISE = "afftdn=nr=6:nf=-44:tn=1:gs=6"
DENOISE_DELAY = 1102  # samples afftdn holds back


def clean(mix: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Clean a (2, n) mix. Returns it with what came off; the two add back up to `mix`."""
    import imageio_ffmpeg

    level = float(np.sqrt(np.mean(mix**2)))
    if not level:
        return mix, np.zeros_like(mix)
    n = mix.shape[1]
    padded = np.pad(mix * (RMS / level), ((0, 0), (0, DENOISE_DELAY)))
    raw = ["-f", "f32le", "-ar", str(SR), "-ac", "2"]
    proc = subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(),
            *("-v", "error", "-nostdin", *raw, "-i", "pipe:0"),
            *("-af", f"{DECLICK},{DENOISE}", *raw, "pipe:1"),
        ],
        input=padded.T.astype("<f4").tobytes(),
        capture_output=True,
        check=True,
    )
    out = np.frombuffer(proc.stdout, dtype="<f4").reshape(-1, 2).T[:, DENOISE_DELAY : DENOISE_DELAY + n]
    if out.shape[1] != n:
        raise RuntimeError("Cleaning changed the length of the recording")
    cleaned = out * (level / RMS)
    return cleaned, mix - cleaned


def signs(audio: np.ndarray) -> tuple[float, float, float] | None:
    """Clicks per second, and bass and stereo width in dB against the whole. None if too short or silent."""
    from scipy import ndimage, signal

    mid = audio.mean(axis=0)
    level = float(np.sqrt(np.mean(mid**2))) if mid.size else 0.0
    if mid.size < 15 * SR or level < 1e-4:
        return None
    mid = mid / level
    side = (audio[0] - audio[1]) / (2 * level)
    freqs, power = signal.welch(mid, SR, nperseg=4096)
    bass = 10 * np.log10(power[(freqs >= 20) & (freqs < 150)].sum() / power.sum() + 1e-9)
    width = 10 * np.log10(np.mean(side**2) + 1e-9)
    # a click is a treble spike under 1.5 ms; drum hits ring for longer
    treble = np.abs(signal.sosfiltfilt(signal.butter(4, (3000, 9000), "band", fs=SR, output="sos"), mid))
    peaks = treble[: len(treble) // 22 * 22].reshape(-1, 22).max(axis=1)
    spikes = ndimage.binary_closing(peaks > 6 * ndimage.median_filter(peaks, 201) + 6e-6, iterations=2)
    edges = np.diff(np.concatenate(([False], spikes, [False])).astype(np.int8))
    lengths = np.flatnonzero(edges == -1) - np.flatnonzero(edges == 1)
    return float((lengths <= 3).sum() / (mid.size / SR)), float(bass), float(width)


def likely(path: Path) -> bool:
    """Whether the recording sounds like an old record: clicks, little bass, mono. Two stretches must agree,
    and at least one must have clicks to take off."""
    from separate import decode

    audio = decode(path, start=30, seconds=60)
    found = [s for part in (audio[:, : 30 * SR], audio[:, 30 * SR :]) if (s := signs(part))]
    if not found and (s := signs(decode(path, seconds=30))):
        found = [s]
    # weights fitted on 298 transfers of 1926 records against 400 songs from a modern library
    return any(clicks for clicks, _, _ in found) and all(
        3.4 * np.log10(clicks + 0.1) - 0.19 * bass - 0.066 * width > 5.1 for clicks, bass, width in found
    )
