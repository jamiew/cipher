"""RoFormer vocals, Demucs instruments and a second bass estimate from SCNet. Scores and what we tried: docs/stems.md."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

import old_record
from model_cache import optional_weights

STEM_NAMES = ("drums", "bass", "vocals", "guitar", "piano", "other")
FISSION_STEMS = ("drums", "bass", "vocals", "other")
FISSION_MODELS = {"fission-small": "v1-Small", "fission-large": "v1-Large"}
SR = 44100

# Kimberley Jensen's vocal Mel-Band RoFormer (MIT), in lucidrains' bs-roformer 0.3.10 layout
VOCAL_CKPT_URL = "https://huggingface.co/KimberleyJSN/melbandroformer/resolve/main/MelBandRoformer.ckpt"
VOCAL_CKPT_FILE = "vocals_mel_band_roformer.ckpt"
VOCAL_CONFIG: dict[str, Any] = dict(
    dim=384,
    depth=6,
    stereo=True,
    num_stems=1,
    time_transformer_depth=1,
    freq_transformer_depth=1,
    num_bands=60,
    dim_head=64,
    heads=8,
    attn_dropout=0.0,
    ff_dropout=0.0,
    flash_attn=True,
    dim_freqs_in=1025,
    sample_rate=SR,
    stft_n_fft=2048,
    stft_hop_length=441,
    stft_win_length=2048,
    stft_normalized=False,
    mask_estimator_depth=2,
)
CHUNK = 352800  # 8 s, what the model was trained on
OVERLAP = 2  # each sample is in two chunks, cross-faded
BATCH = 4

_model = None


def _device():
    import torch

    return "mps" if torch.backends.mps.is_available() else "cuda" if torch.cuda.is_available() else "cpu"


def _vocal_model():
    global _model
    if _model is None:
        import torch
        from bs_roformer import MelBandRoformer

        state = torch.hub.load_state_dict_from_url(
            VOCAL_CKPT_URL, file_name=VOCAL_CKPT_FILE, map_location="cpu", weights_only=True
        )
        model = MelBandRoformer(**VOCAL_CONFIG)
        model.load_state_dict(state)
        _model = model.to(_device()).eval()
    return _model


def _fade_window(n: int) -> np.ndarray:
    fade = n // 10
    w = np.ones(n, np.float32)
    w[:fade] = np.linspace(0, 1, fade, dtype=np.float32)
    w[-fade:] = np.linspace(1, 0, fade, dtype=np.float32)
    return w


def roformer_vocals(mix: np.ndarray) -> np.ndarray:
    """Vocals from a stereo mix, (2, n) float32 at 44.1 kHz, same shape out. Overlapping chunks, cross-faded."""
    import torch

    model = _vocal_model()
    step = CHUNK // OVERLAP
    n = mix.shape[1]
    lead = CHUNK - step  # zeros before the song, so its start is a full chunk's middle too
    total = lead + n + CHUNK
    x = np.zeros((2, total), np.float32)
    x[:, lead : lead + n] = mix
    starts = list(range(0, total - CHUNK + 1, step))
    win = _fade_window(CHUNK)
    out = np.zeros_like(x)
    weight = np.zeros(total, np.float32)
    with torch.inference_mode():
        for i in range(0, len(starts), BATCH):
            group = starts[i : i + BATCH]
            batch = torch.from_numpy(np.stack([x[:, s : s + CHUNK] for s in group])).to(_device())
            y = model(batch).float().cpu().numpy()  # (b, 2, CHUNK)
            for s, part in zip(group, y):
                out[:, s : s + CHUNK] += part[:, :CHUNK] * win
                weight[s : s + CHUNK] += win
    return out[:, lead : lead + n] / np.maximum(weight[lead : lead + n], 1e-6)


def decode(path: Path, start: float = 0, seconds: float | None = None) -> np.ndarray:
    """Any audio or video file, or part of one, as (2, n) float32 at 44.1 kHz."""
    import imageio_ffmpeg

    proc = subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-v",
            "error",
            "-nostdin",
            "-ss",
            str(start),
            *(("-t", str(seconds)) if seconds else ()),
            "-i",
            str(path),
            "-vn",
            "-f",
            "f32le",
            "-acodec",
            "pcm_f32le",
            "-ar",
            str(SR),
            "-ac",
            "2",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
    )
    return np.frombuffer(proc.stdout, dtype=np.float32).reshape(-1, 2).T.copy()


def run_demucs_float(wav: Path, out_dir: Path, model: str = "htdemucs_6s") -> Path:
    """Demucs on one file, float output with nothing rescaled, so the stems still sum to the input."""
    subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("demucs_compat.py")),
            "-n",
            model,
            "-o",
            str(out_dir),
            "--float32",
            "--clip-mode",
            "none",
            str(wav),
        ],
        check=True,
    )
    return out_dir / model / wav.stem


def bass_weights() -> Path | None:
    return optional_weights(
        "https://github.com/ZFTurbo/Music-Source-Separation-Training/releases/download/v.1.0.6/scnet_checkpoint_musdb18.ckpt",
        "1bc0d1abb20bfdf966dcd07637bafd03e4bc13653d09ef18bc9b3e342eafe2aa",
    )


def _scnet_bass(inst: np.ndarray, weights: Path) -> np.ndarray:
    """Average four overlapping predictions per sample using SCNet small's 11-second window."""
    import torch

    from scnet import SCNet

    model = SCNet()
    model.load_state_dict(torch.load(weights, map_location="cpu", weights_only=True))
    device = _device()
    model.to(device).eval()
    size = 11 * SR
    step = size // 4
    border = size - step if inst.shape[1] > 2 * (size - step) else 0
    if border:
        inst = np.pad(inst, ((0, 0), (border, border)), mode="reflect")
    n = inst.shape[1]
    out = np.zeros_like(inst)
    count = np.zeros(n, np.float32)
    window = _fade_window(size)
    with torch.inference_mode():
        for start in range(0, n, step):
            part = inst[:, start : start + size]
            length = part.shape[1]
            if length < size:
                part = np.pad(part, ((0, 0), (0, size - length)), mode="reflect" if length > size // 2 else "constant")
            bass = model(torch.from_numpy(part[None]).to(device))[0, 1].cpu().numpy()
            w = window[:length]
            if not start:
                w = w.copy()
                w[: size // 10] = 1
            out[:, start : start + length] += bass[:, :length] * w
            count[start : start + length] += w
    out /= count
    return out[:, border : n - border]


def _blend_bass(stems: dict[str, np.ndarray], estimate: np.ndarray) -> None:
    # Transfer only the difference so the combined stems still sound the same.
    delta = (estimate - stems["bass"]) * 0.5
    stems["bass"] += delta
    stems["other"] -= delta


def split(mix: np.ndarray, work: Path, *, refine_bass: bool = True) -> tuple[dict[str, np.ndarray], dict]:
    """The six stems of a (2, n) mix, float and unscaled, plus seconds per step. `work` holds Demucs's files."""
    t0 = time.time()
    vocals = roformer_vocals(mix)
    t1 = time.time()
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    inst_wav = work / "instrumental.wav"
    instrumental = mix - vocals
    sf.write(inst_wav, instrumental.T, SR, subtype="FLOAT")
    demucs_dir = run_demucs_float(inst_wav, work)
    n = mix.shape[1]
    stems = {k: _fit(sf.read(demucs_dir / f"{k}.wav", dtype="float32", always_2d=True)[0].T, n) for k in STEM_NAMES}
    shutil.rmtree(work, ignore_errors=True)
    # what Demucs still hears as voice in the instrumental is mostly horns, organ and reverb: keep it with the band
    stems["other"] = stems["other"] + stems["vocals"]
    stems["vocals"] = vocals
    seconds = {"vocals": round(t1 - t0, 1), "demucs": round(time.time() - t1, 1)}
    if refine_bass and (weights := bass_weights()):
        start = time.monotonic()
        _blend_bass(stems, _scnet_bass(instrumental, weights))
        seconds["scnet"] = round(time.monotonic() - start, 1)
    return stems, seconds


def fission(mix: np.ndarray, model: str, only: tuple[str, ...] = FISSION_STEMS) -> dict[str, np.ndarray]:
    import torch
    from stem_fission import StemSeparator

    device = _device()
    separator = StemSeparator.from_pretrained(
        FISSION_MODELS[model], stems=only, device=device, dtype=torch.bfloat16 if device == "mps" else None
    )
    result = separator.separate(torch.from_numpy(mix), SR)
    return {name: audio.numpy() for name, audio in result.items()}


def separate(
    src: Path, dest: Path, only: tuple[str, ...] | None = None, old: bool = False, *, model: str = "cipher"
) -> dict:
    """Write selected stems as 16-bit WAVs, scaling down only those that would clip.
    `old` cleans the recording first and saves what came off as crackle.wav."""
    mix = decode(src)
    crackle = None
    if old:
        mix, crackle = old_record.clean(mix)
    if only is None:
        only = STEM_NAMES if model == "cipher" else FISSION_STEMS
    if model != "cipher":
        start = time.perf_counter()
        stems = fission(mix, model, only)
        seconds = {model: time.perf_counter() - start}
    elif only == ("vocals",):
        start = time.perf_counter()
        stems = {"vocals": roformer_vocals(mix)}
        seconds = {"vocals": time.perf_counter() - start}
    else:
        stems, seconds = split(mix, dest / ".work", refine_bass="bass" in only or "other" in only)
    written = {k: stems[k] for k in only}
    if crackle is not None:
        written["crackle"] = crackle
    for k, v in written.items():
        peak = float(np.abs(v).max()) if v.size else 0.0
        sf.write(dest / f"{k}.wav", (v / peak if peak > 1.0 else v).T, SR, subtype="PCM_16")
    return {"seconds": seconds}


def _fit(x: np.ndarray, n: int) -> np.ndarray:
    return x[:, :n] if x.shape[1] >= n else np.pad(x, ((0, 0), (0, n - x.shape[1])))


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("dest", type=Path)
    parser.add_argument("stems", nargs="+", choices=STEM_NAMES)
    parser.add_argument("--old-record", action="store_true")
    parser.add_argument("--model", choices=("cipher", *FISSION_MODELS), default="cipher")
    args = parser.parse_args()
    if any(args.dest.iterdir()):
        parser.error("Choose an empty output directory")
    separate(args.source, args.dest, tuple(args.stems), args.old_record, model=args.model)
