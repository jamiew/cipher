"""Run `uv run python -m research.stem_fission /path/to/MUSDB18-7/test` with cached weights."""

import argparse
import subprocess
import tempfile
import time
from pathlib import Path

import imageio_ffmpeg
import numpy as np

import separate

ORDER = ("drums", "bass", "other", "vocals")


def decode_track(path: Path, index: int) -> np.ndarray:
    raw = subprocess.check_output(
        [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            f"0:a:{index}",
            "-ar",
            str(separate.SR),
            "-ac",
            "2",
            "-f",
            "f32le",
            "-",
        ]
    )
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).T


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("test", type=Path)
    paths = sorted(parser.parse_args().test.glob("*.stem.mp4"))[::5]
    if not paths:
        parser.error("Expected MUSDB18-7 .stem.mp4 files")
    gap = np.zeros((2, 3 * separate.SR), np.float32)
    parts = []
    refs = {name: [] for name in ORDER}
    start = 0
    for path in paths:
        tracks = [decode_track(path, i) for i in range(5)]
        n = min(x.shape[1] for x in tracks)
        parts.extend((tracks[0][:, :n], gap))
        for name, audio in zip(ORDER, tracks[1:]):
            ref = audio[:, :n]
            power = np.square(ref).sum()
            if power > 1e-2:
                refs[name].append((slice(start, start + n), ref, power))
        start += n + gap.shape[1]
    mix = np.concatenate(parts, axis=1)
    print(f"{len(paths)} excerpts, {start / separate.SR:.2f} s with gaps, {separate._device()}")
    baseline = {}
    for model in ("cipher", *separate.FISSION_MODELS):
        before = time.monotonic()
        if model == "cipher":
            with tempfile.TemporaryDirectory() as tmp:
                stems, seconds = separate.split(mix, Path(tmp) / "work")
            if "scnet" not in seconds:
                raise RuntimeError("SCNet weights missing")
            stems["other"] += stems.pop("guitar") + stems.pop("piano")
        else:
            stems = separate.fission(mix, model)
        print(f"{model}: {time.monotonic() - before:.2f} s")
        for name, examples in refs.items():
            scores = np.array(
                [
                    10 * np.log10(power / max(1e-12, np.square(ref - stems[name][:, span]).sum()))
                    for span, ref, power in examples
                ]
            )
            delta = scores - baseline.setdefault(name, scores)
            print(
                f"{name}: {np.median(scores):.2f} dB, wins {sum(delta > 0)}/{len(scores)}, worst {delta.min():+.2f} dB"
            )


if __name__ == "__main__":
    main()
