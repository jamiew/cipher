"""Export WAVs and optional matching drum stems without moving their transients."""

import json
import struct
import zipfile
from pathlib import Path

import numpy as np
import soundfile as sf

from digitakt import MODELS, SR, mix_channels, normalize, resample

PROFILES = {key: (channels, 16) for key, (_, channels) in MODELS.items()} | {"studio24": (2, 24)}


def _audio(path: Path, channels: int) -> np.ndarray:
    y, rate = sf.read(path, always_2d=True, dtype="float32")
    frames = round(len(y) * SR / rate)
    if not frames or not np.isfinite(y).all():
        raise ValueError(f"Empty or invalid audio: {path}")
    # librosa rounds up. Round to nearest so both stems use the same time base.
    if y.shape[1] > channels:
        y = mix_channels(y, channels)
    return mix_channels(resample(y, rate)[:frames], channels)


def _write(path: Path, y: np.ndarray, bits: int, markers: list[int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb+") as wav:
        sf.write(wav, y, SR, format="WAV", subtype=f"PCM_{bits}")
        if markers:
            # RIFF cue points are frame offsets, not byte offsets or interleaved sample indices.
            wav.seek(0, 2)
            wav.write(struct.pack("<4sII", b"cue ", 4 + 24 * len(markers), len(markers)))
            for index, frame in enumerate(markers, 1):
                wav.write(struct.pack("<II4sIII", index, frame, b"data", 0, 0, frame))
            size = wav.tell() - 8
            wav.seek(4)
            wav.write(struct.pack("<I", size))


def export(
    files: list[tuple[Path, Path]],
    out: Path,
    profile: str,
    credits: str,
    slices: int,
    bpm: float | None,
    bars: int | None,
    drums: dict[Path, Path] | None = None,
) -> dict:
    """Write a pack in a fresh directory. BPM and bars describe the audio; they don't stretch it."""
    if profile not in PROFILES:
        raise ValueError(f"Unknown profile: {profile}")
    if not 0 <= slices <= 64:
        raise ValueError("Slices must be between 0 and 64")
    if not files:
        raise ValueError("Pick at least one WAV")
    channels, bits = PROFILES[profile]
    drums = drums or {}
    stems = {rel: rel.with_name(f"{rel.stem} drums.wav") for rel in drums}
    paths = [rel for _, rel in files]
    if drums.keys() - set(paths):
        raise ValueError("Drum stem without a matching input")
    paths.extend(stems.values())
    if any(p.anchor or ".." in p.parts or p.suffix.lower() != ".wav" for p in paths):
        raise ValueError("Pack paths must be relative WAV paths")
    if len({p.as_posix().casefold() for p in paths}) != len(paths):
        raise ValueError("Duplicate pack path; check drum stem names")

    rows = []
    for source, rel in files:
        audio = {rel: _audio(source, channels)}
        frames = len(audio[rel])
        if slices > frames:
            raise ValueError(f"More slices than frames: {rel}")
        markers = [round(i * frames / slices) for i in range(slices)]
        if rel in drums:
            stem = _audio(drums[rel], channels)
            if len(stem) != frames:
                raise ValueError(f"Drum stem duration does not match {rel}: {drums[rel]}")
            audio[stems[rel]] = stem
        normalize(*audio.values())
        for path, y in audio.items():
            _write(out / path, y, bits, markers)
        rows.append(
            {
                "path": rel.as_posix(),
                "drums": stems[rel].as_posix() if rel in stems else None,
                "frames": frames,
                "seconds": frames / SR,
                "slice_frames": markers,
            }
        )

    manifest = {
        "schema_version": 1,
        "profile": profile,
        "sample_rate": SR,
        "channels": channels,
        "bit_depth": bits,
        "credits": credits,
        "slices": slices,
        "bpm": bpm,
        "bars": bars,
        "samples": rows,
    }
    with (out / "pack.json").open("x", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    with zipfile.ZipFile(out / "pack.zip", "x", zipfile.ZIP_DEFLATED) as archive:
        archive.write(out / "pack.json", "pack.json")
        for path in paths:
            archive.write(out / path, path.as_posix())
    return {"manifest": "pack.json", "archive": "pack.zip", **manifest}
