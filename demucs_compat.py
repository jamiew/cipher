"""Run Demucs without TorchCodec's system FFmpeg version dependency.

Demucs reads through the FFmpeg command line, which supports FFmpeg 9. Its WAV
writer now routes through TorchCodec, which currently supports FFmpeg 4 to 8.
Use SoundFile for lossless WAV and FLAC output instead.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Literal

import soundfile as sf
import torch
from demucs import audio, separate

_demucs_save_audio = audio.save_audio


def save_audio(
    wav,
    path,
    samplerate,
    bitrate=320,
    clip: Literal["rescale", "clamp", "tanh", "none"] = "rescale",
    bits_per_sample: Literal[16, 24, 32] = 16,
    as_float=False,
    preset: Literal[2, 3, 4, 5, 6, 7] = 2,
):
    target = Path(path)
    suffix = target.suffix.lower()
    if suffix == ".mp3":
        return _demucs_save_audio(wav, target, samplerate, bitrate, clip, bits_per_sample, as_float, preset)
    if suffix not in {".wav", ".flac"}:
        raise ValueError(f"Unsupported Demucs output format: {suffix}")

    wav = audio.prevent_clip(wav, mode=clip)
    samples = wav.detach().cpu().transpose(0, 1).numpy()
    if as_float and suffix == ".wav":
        subtype = "FLOAT"
    elif bits_per_sample == 24:
        subtype = "PCM_24"
    else:
        subtype = "PCM_16"
    target.parent.mkdir(parents=True, exist_ok=True)
    sf.write(target, samples, samplerate, subtype=subtype)


def main() -> None:
    # demucs.separate imported the original symbol directly, so patch both.
    audio.save_audio = save_audio
    setattr(separate, "save_audio", save_audio)  # noqa: B010 -- the name is private to Demucs' type stubs.
    args = sys.argv[1:]
    # Demucs only picks cuda or cpu by itself. On Apple silicon mps is ~5x faster
    # (10s vs 50s for a 2-minute song) with stems equal to cpu within 16-bit rounding.
    if torch.backends.mps.is_available():
        args = ["-d", "mps", *args]
    separate.main(args)


if __name__ == "__main__":
    main()
