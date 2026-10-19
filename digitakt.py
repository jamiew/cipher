"""Build Digitakt-ready sample packs and send them over USB with elektroid-cli.

A pack is a folder per song of 48 kHz 16-bit WAVs (mono for Digitakt, stereo for
Digitakt II), each peak-normalized to -1 dBFS, plus a zip of the same files.
Bar-aligned phrases become loops when the tempo inside them is steady: they are
stretched so every bar lands exactly on the song's whole-number BPM grid.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections import Counter
from pathlib import Path

import librosa
import numpy as np
import soundfile as sf

from fs_utils import DATA_ROOT, atomic_build_directory

SR = 48_000
PEAK = 10 ** (-1 / 20)                # -1 dBFS
LOOP_BARS = (1, 2, 4, 8, 16)
MAX_STRETCH = 0.06                    # past ±6% a loop sounds stretched; keep it a phrase
MAX_BAR_SPREAD = 0.08                 # bars inside a loop may differ by this much before stretching
MODELS = {"digitakt": ("Digitakt", 1), "digitakt2": ("Digitakt II", 2)}
STEM_WORD = {"drums": "drum", "vocals": "vocal"}
DEVICE_DIR = "/cipher"                # where packs land on the +Drive


def loop_plan(sample: dict) -> dict | None:
    """How a bar-aligned sample becomes a clean loop at the song's whole-number BPM,
    or None when it can't: no bar grid, unsteady tempo, or too far from the BPM."""
    bars, bpm, dur = sample.get("bars"), sample.get("bpm"), sample.get("dur_sec")
    if sample.get("mode") not in ("loop", "phrase") or bars not in LOOP_BARS or not bpm or not dur:
        return None
    offsets = [float(d["offset_sec"]) for d in sample.get("downbeats_in_sample") or []]
    if len(offsets) != bars or offsets[0] > 0.02:
        return None
    lengths = np.diff([*offsets, float(dur)])
    if lengths.min() <= 0 or lengths.max() / lengths.min() - 1 > MAX_BAR_SPREAD:
        return None
    target_bpm = int(round(bpm))
    ratio = float(dur) / (bars * 240.0 / target_bpm)
    if abs(ratio - 1) > MAX_STRETCH:
        return None
    return {"bars": bars, "bpm": target_bpm, "ratio": round(ratio, 4), "offsets": offsets}


def label(sample: dict, loop: dict | None) -> str:
    """Short device-friendly name. Only real loops are called "loop"."""
    stem = sample.get("stem") or "sample"
    word = STEM_WORD.get(stem, stem)
    if loop:
        return f"{word} loop {loop['bars']}bar {loop['bpm']}bpm"
    if sample.get("mode") == "oneshot":
        return f"{word} hit"
    if sample.get("bars"):
        return f"{word} phrase {sample['bars']}bar"
    return f"{word} phrase"


def safe_name(text: str, limit: int = 40) -> str:
    text = re.sub(r"[^A-Za-z0-9 _-]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:limit].strip()


def song_title(analysis_root: Path, slug: str, for_files: bool = True) -> str:
    """"Bob Dylan - Lay, Lady, Lay (Official Audio) [id]" → "Bob Dylan - Lay Lady Lay".
    With for_files=False, punctuation stays ("Lay, Lady, Lay") since it's only shown."""
    try:
        stem = Path(json.loads((analysis_root / slug / "analysis.json").read_text())["input"]).stem
    except (OSError, KeyError, json.JSONDecodeError):
        stem = slug
    title = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", stem)
    if not for_files:
        return re.sub(r"\s+", " ", title).strip() or slug
    return safe_name(title) or slug


def load_sample(analysis_root: Path, song: str, file: str) -> dict:
    """The manifest row for one sample. Raises ValueError for anything not in the library."""
    song_dir = (analysis_root / song).resolve()
    if not song or song_dir.parent != analysis_root.resolve() or not song_dir.is_dir():
        raise ValueError(f"Unknown song: {song}")
    try:
        rows = json.loads((song_dir / "samples" / "index.json").read_text())["samples"]
    except (OSError, KeyError, json.JSONDecodeError) as e:
        raise ValueError(f"No samples for {song}") from e
    for row in rows:
        if isinstance(row, dict) and row.get("file") == file:
            return {**row, "song": song}
    raise ValueError(f"Unknown sample: {song}/{file}")


def _source_audio(sample: dict, analysis_root: Path) -> tuple[np.ndarray, int]:
    """The sample's span cut from its full-quality (stereo) stem, shape (frames, channels).
    Falls back to the sample's own WAV when the stem is gone."""
    src = Path(sample.get("source_file") or "")
    if not src.is_file():
        # the repo moved: same stem folder under this checkout
        src = analysis_root / "stems" / "htdemucs_6s" / src.parent.name / src.name
    if src.is_file() and "start_sample" in sample and "end_sample" in sample:
        sr = sf.info(str(src)).samplerate
        scale = sr / float(sample.get("sr") or sr)
        start, stop = int(sample["start_sample"] * scale), int(sample["end_sample"] * scale)
        y, sr = sf.read(str(src), start=start, stop=stop, always_2d=True, dtype="float32")
        if len(y):
            return y, sr
    y, sr = sf.read(str(analysis_root / sample["song"] / "samples" / sample["file"]),
                    always_2d=True, dtype="float32")
    return y, sr


def _stretch_loop(y: np.ndarray, sr: int, loop: dict) -> np.ndarray:
    """Stretch so each downbeat lands on the BPM grid. Rubber Band (if installed) moves every
    bar line to its exact spot and keeps drum hits crisp; otherwise one uniform stretch."""
    if abs(loop["ratio"] - 1) < 0.001:
        return y
    bar = 240.0 / loop["bpm"]
    target = loop["bars"] * bar
    rubberband = shutil.which("rubberband")
    if rubberband:
        with tempfile.TemporaryDirectory() as tmp:
            src, out, keys = Path(tmp) / "in.wav", Path(tmp) / "out.wav", Path(tmp) / "map.txt"
            sf.write(str(src), y, sr, subtype="FLOAT")
            # key frames: source frame of each later downbeat → its frame on the grid
            keys.write_text("".join(f"{round(o * sr)} {round(i * bar * sr)}\n"
                                    for i, o in enumerate(loop["offsets"]) if i))
            subprocess.run([rubberband, "-q", "--fine", "-M", str(keys), "-D", f"{target:.6f}", str(src), str(out)],
                           check=True, capture_output=True)
            return sf.read(str(out), always_2d=True, dtype="float32")[0]
    rate = len(y) / (target * sr)
    return np.stack([librosa.effects.time_stretch(np.ascontiguousarray(y[:, c]), rate=rate)
                     for c in range(y.shape[1])], axis=1)


def _fade(y: np.ndarray, in_ms: float, out_ms: float) -> np.ndarray:
    n_in, n_out = int(SR * in_ms / 1000), int(SR * out_ms / 1000)
    if n_in:
        y[:n_in] *= np.linspace(0, 1, n_in, dtype=np.float32)[:, None]
    if n_out:
        y[-n_out:] *= np.linspace(1, 0, n_out, dtype=np.float32)[:, None]
    return y


def render(sample: dict, channels: int, analysis_root: Path) -> tuple[np.ndarray, dict | None]:
    """Device-ready audio at 48 kHz, shape (frames, channels), plus the loop plan it used."""
    y, sr = _source_audio(sample, analysis_root)
    loop = loop_plan(sample)
    if loop:
        y = _stretch_loop(y, sr, loop)
    if sr != SR:
        y = librosa.resample(np.ascontiguousarray(y.T), orig_sr=sr, target_sr=SR, res_type="soxr_hq").T
    y = np.array(y, dtype=np.float32)
    if loop:
        # exact length, so the loop stays in sync at that BPM
        n = round(loop["bars"] * 240.0 / loop["bpm"] * SR)
        y = y[:n] if len(y) >= n else np.pad(y, ((0, n - len(y)), (0, 0)))
        y = _fade(y, 0.5, 3)  # starts on the downbeat; only soften the seam
    else:
        y = _fade(y, 1, 8)
    if channels == 1:
        y = y.mean(axis=1, keepdims=True)
    elif y.shape[1] == 1:
        y = np.repeat(y, 2, axis=1)
    else:
        y = y[:, :2]
    peak = float(np.abs(y).max()) if y.size else 0.0
    if peak > 1e-6:
        y = y * (PEAK / peak)
    return y, loop


def build_pack(name: str, items: list[dict], model: str, analysis_root: Path | None = None,
               export_root: Path | None = None) -> dict:
    """Write exports/<name>/<song>/<label>.wav and exports/<name>.zip; return the pack manifest.
    `items` are {"song": slug, "file": manifest path} pairs from the library."""
    analysis_root = analysis_root or DATA_ROOT / "analysis"
    export_root = export_root or DATA_ROOT / "exports"
    if model not in MODELS:
        raise ValueError(f"Unknown model: {model}")
    pack = safe_name(name) or "Cipher pack"
    samples = [load_sample(analysis_root, str(i.get("song", "")), str(i.get("file", ""))) for i in items]
    if not samples:
        raise ValueError("Pick at least one sample")

    titles = {s["song"]: song_title(analysis_root, s["song"]) for s in samples}
    keys = [(titles[s["song"]], label(s, loop_plan(s))) for s in samples]
    counts, seen = Counter(keys), Counter()
    channels = MODELS[model][1]
    rows: list[dict] = []

    def write(staging: Path) -> None:
        for sample, key in zip(samples, keys):
            seen[key] += 1
            folder, base = key
            stem = f"{base} {seen[key]}" if counts[key] > 1 else base
            y, loop = render(sample, channels, analysis_root)
            path = staging / folder / f"{stem}.wav"
            path.parent.mkdir(parents=True, exist_ok=True)
            sf.write(str(path), y, SR, subtype="PCM_16")
            rows.append({"path": f"{folder}/{stem}.wav", "name": stem, "song": sample["song"],
                         "source": sample["file"], "loop": bool(loop), "bars": loop["bars"] if loop else None,
                         "bpm": loop["bpm"] if loop else None, "seconds": round(len(y) / SR, 3)})
        manifest = {"name": pack, "model": MODELS[model][0], "sample_rate": SR, "channels": channels,
                    "samples": rows}
        (staging / "pack.json").write_text(json.dumps(manifest, indent=2))

    export_root.mkdir(parents=True, exist_ok=True)
    pack_dir = export_root / pack
    atomic_build_directory(pack_dir, write)
    zip_path = export_root / f"{pack}.zip"
    tmp_zip = zip_path.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(pack_dir.rglob("*.wav")):
            z.write(f, f"{pack}/{f.relative_to(pack_dir)}")
    tmp_zip.replace(zip_path)
    return json.loads((pack_dir / "pack.json").read_text()) | {"dir": str(pack_dir), "zip": zip_path.name}


def find_device() -> dict:
    """Whether elektroid-cli is installed and which Digitakt it sees over USB."""
    cli = shutil.which("elektroid-cli")
    if not cli:
        return {"cli": False, "device": None}
    try:
        out = subprocess.run([cli, "ld"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return {"cli": True, "device": None}
    for line in out.splitlines():
        m = re.match(r"\s*(\d+):.*\bDigitakt( II)?\b", line)
        if m:
            model = "digitakt2" if m.group(2) else "digitakt"
            return {"cli": True, "device": {"id": m.group(1), "model": model, "name": MODELS[model][0]}}
    return {"cli": True, "device": None}


def send_pack(pack: str, device_id: str, export_root: Path | None = None) -> dict:
    """Upload exports/<pack> to +Drive:/cipher/<pack>/<song>/ on the Digitakt."""
    export_root = (export_root or DATA_ROOT / "exports").resolve()
    pack_dir = (export_root / pack).resolve()
    if pack_dir.parent != export_root or not (pack_dir / "pack.json").is_file():
        raise ValueError(f"Unknown pack: {pack}")
    if not re.fullmatch(r"\d+", device_id):
        raise ValueError("Bad device id")
    cli = shutil.which("elektroid-cli")
    if not cli:
        raise RuntimeError("elektroid-cli is not installed")

    def run(*args: str) -> None:
        r = subprocess.run([cli, *args], capture_output=True, text=True, timeout=600)
        if r.returncode:
            raise RuntimeError(f"elektroid-cli {args[0]} failed: {(r.stderr or r.stdout).strip()[-500:]}")

    uploaded = 0
    for folder in sorted(p for p in pack_dir.iterdir() if p.is_dir()):
        dest = f"{device_id}:{DEVICE_DIR}/{pack_dir.name}/{folder.name}"
        run("elektron:sample:mkdir", dest)
        for wav in sorted(folder.glob("*.wav")):
            run("elektron:sample:ul", str(wav), dest)
            uploaded += 1
    return {"uploaded": uploaded, "dest": f"{DEVICE_DIR}/{pack_dir.name}"}
