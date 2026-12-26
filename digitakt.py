"""Build Digitakt-ready sample packs and send them over USB with elektroid-cli.

A pack is a folder per song of 48 kHz 16-bit WAVs (mono for Digitakt, stereo for
Digitakt II), each peak-normalized to -1 dBFS, plus a zip of the same files.
Bar-aligned phrases become loops when the tempo inside them is steady: they are
stretched so every bar lands exactly on the song's whole-number BPM grid.

Chains are single files for the Digitakt's Slice machine, whose GRID cuts a file into
4-64 equal slices at the nearest zero crossing. A hit chain puts one sample in each
slice, padded with silence. A sliced loop gets a sub-millisecond dip to zero on every
slice line, so the device cuts exactly on the beat grid.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import librosa
import numpy as np
import soundfile as sf

import marks
import names
import notes
from chop import loop_wrap, loop_wrap_ms
from fs_utils import DATA_ROOT, atomic_build_directory

SR = 48_000
PEAK = 10 ** (-1 / 20)  # -1 dBFS
LOOP_BARS = (1, 2, 4, 8, 16)
MAX_STRETCH = 0.06  # past ±6% a loop sounds stretched; keep it a phrase
MAX_BAR_SPREAD = 0.08  # bars inside a loop may differ by this much before stretching
MODELS = {"digitakt": ("Digitakt", 1), "digitakt2": ("Digitakt II", 2)}
STEM_WORD = {"drums": "drum", "vocals": "vocal"}
DEVICE_DIR = "/cipher"  # where packs land on the +Drive
GRIDS = marks.GRIDS  # the Slice machine's GRID values
SLICES_PER_BAR = (0, 4, 8, 16)  # 0: don't slice loops
MAX_SLOT_SEC = 8.0  # a longer sample is cut to fit its slice
CUT_FADE = 24  # frames (0.5 ms) faded to zero on each side of a slice line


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
    """Short device-friendly name. Only real loops are called "loop"; hits and stabs end
    with their note when it's steady ("bass stab A2")."""
    stem = sample.get("stem") or "sample"
    word = STEM_WORD.get(stem, stem)
    note = f" {sample['note']['note']}" if sample.get("note") else ""
    if loop:
        return f"{word} loop {loop['bars']}bar {loop['bpm']}bpm"
    if sample.get("mode") == "oneshot" or (stem == "drums" and notes.wants_note(sample)):
        return f"{word} hit{note}"
    if notes.wants_note(sample):
        return f"{word} stab{note}"
    if sample.get("bars"):
        return f"{word} phrase {sample['bars']}bar"
    return f"{word} phrase"


def safe_name(text: str, limit: int = 40) -> str:
    text = re.sub(r"[^A-Za-z0-9 _-]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:limit].strip()


def song_title(analysis_root: Path, slug: str, for_files: bool = True) -> str:
    """ "Bob Dylan - Lay, Lady, Lay (Official Audio) [id]" → "Bob Dylan - Lay Lady Lay".
    With for_files=False, punctuation stays ("Lay, Lady, Lay") since it's only shown."""
    try:
        stem = Path(json.loads((analysis_root / slug / "analysis.json").read_text())["input"]).stem
    except OSError, KeyError, json.JSONDecodeError:
        stem = slug
    title = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", stem)
    if not for_files:
        return re.sub(r"\s+", " ", title).strip() or slug
    return safe_name(title) or slug


def _source_audio(sample: dict, analysis_root: Path, pre_sec: float = 0.0) -> tuple[np.ndarray, np.ndarray, int]:
    """The sample's span cut from its full-quality (stereo) stem, shape (frames, channels), plus
    up to `pre_sec` of the audio just before it (empty when there is none). Falls back to the
    sample's own WAV when the stem is gone."""
    src = marks.stem_path(sample, analysis_root)
    if src is not None and "start_sample" in sample and "end_sample" in sample:
        sr = sf.info(str(src)).samplerate
        scale = sr / float(sample.get("sr") or sr)
        start, stop = max(0, int(sample["start_sample"] * scale)), int(sample["end_sample"] * scale)
        first = max(0, start - int(pre_sec * sr))
        y, sr = sf.read(str(src), start=first, stop=stop, always_2d=True, dtype="float32")
        if len(y) > start - first:
            return y[: start - first], y[start - first :], sr
    y, sr = sf.read(str(analysis_root / sample["song"] / "samples" / sample["file"]), always_2d=True, dtype="float32")
    return y[:0], y, sr


def _stretch_loop(y: np.ndarray, sr: int, loop: dict, lead: int = 0) -> tuple[np.ndarray, np.ndarray]:
    """Stretch so each downbeat lands on the BPM grid. Rubber Band (if installed) moves every
    bar line to its exact spot and keeps drum hits crisp; otherwise one uniform stretch.
    `y` starts with `lead` frames of the audio before the loop. They go through the stretch
    too, since Rubber Band rebuilds the waveform and its loop start wouldn't join up with the
    raw audio before it. Returns (lead, loop)."""
    if abs(loop["ratio"] - 1) < 0.001:
        return y[:lead], y[lead:]
    bar = 240.0 / loop["bpm"]
    target = loop["bars"] * bar
    rubberband = shutil.which("rubberband")
    if rubberband:
        with tempfile.TemporaryDirectory() as tmp:
            src, out, keys = Path(tmp) / "in.wav", Path(tmp) / "out.wav", Path(tmp) / "map.txt"
            sf.write(str(src), y, sr, subtype="FLOAT")
            # key frames: source frame of each later downbeat → its frame on the grid; the lead
            # keeps its length, so the loop starts right after it
            args = [rubberband, "-q", "--fine"]
            if lead or len(loop["offsets"]) > 1:
                keys.write_text(
                    (f"{lead} {lead}\n" if lead else "")
                    + "".join(
                        f"{lead + round(o * sr)} {lead + round(i * bar * sr)}\n"
                        for i, o in enumerate(loop["offsets"])
                        if i
                    )
                )
                args.extend(["-M", str(keys)])
            subprocess.run(
                [*args, "-D", f"{target + lead / sr:.6f}", str(src), str(out)],
                check=True,
                capture_output=True,
            )
            stretched = sf.read(str(out), always_2d=True, dtype="float32")[0]
            return stretched[:lead], stretched[lead:]
    rate = (len(y) - lead) / (target * sr)
    stretched = np.stack(
        [librosa.effects.time_stretch(np.ascontiguousarray(y[:, c]), rate=rate) for c in range(y.shape[1])], axis=1
    )
    cut = round(lead / rate)
    return stretched[:cut], stretched[cut:]


def _fade(y: np.ndarray, in_ms: float, out_ms: float) -> np.ndarray:
    # Leave at least one frame at full gain even for very short cue pieces.
    limit = max(0, (len(y) - 1) // 2)
    n_in, n_out = min(limit, int(SR * in_ms / 1000)), min(limit, int(SR * out_ms / 1000))
    if n_in:
        y[:n_in] *= np.linspace(0, 1, n_in, dtype=np.float32)[:, None]
    if n_out:
        y[-n_out:] *= np.linspace(0, 1, n_out, dtype=np.float32)[::-1, None]
    return y


def resample(y: np.ndarray, sr: int) -> np.ndarray:
    """Convert a (frames, channels) array to the pack sample rate."""
    if sr == SR:
        return y
    return librosa.resample(np.ascontiguousarray(y.T), orig_sr=sr, target_sr=SR, res_type="soxr_hq").T


def mix_channels(y: np.ndarray, channels: int) -> np.ndarray:
    if channels == y.shape[1]:
        return y
    if channels == 1:
        return y.mean(axis=1, keepdims=True)
    if y.shape[1] == 1:
        return np.repeat(y, 2, axis=1)
    return y[:, :2]


def normalize(*clips: np.ndarray) -> None:
    """Apply one gain in place, keeping the balance between matched stems."""
    peak = max(max(float(y.max(initial=0)), -float(y.min(initial=0))) for y in clips)
    if peak > 1e-6:
        for y in clips:
            y *= PEAK / peak


def render(sample: dict, channels: int, analysis_root: Path) -> tuple[np.ndarray, dict | None]:
    """Device-ready audio at 48 kHz, shape (frames, channels), plus the loop plan it used."""
    loop = loop_plan(sample)
    pre_sec = loop_wrap_ms(sample.get("stem", "")) / 1000.0 if loop else 0.0
    pre, y, sr = _source_audio(sample, analysis_root, pre_sec)
    if loop:
        pre, y = _stretch_loop(np.concatenate([pre, y]), sr, loop, len(pre))
    if sr != SR:
        # together, so the resampler sees no edge where they meet
        both = resample(np.concatenate([pre, y]) if len(pre) else y, sr)
        cut = round(len(pre) * SR / sr)
        pre, y = both[:cut], both[cut:]
    y = np.asarray(y, dtype=np.float32)
    if loop:
        # exact length, so the loop stays in sync at that BPM
        n = round(loop["bars"] * 240.0 / loop["bpm"] * SR)
        y = y[:n] if len(y) >= n else np.pad(y, ((0, n - len(y)), (0, 0)))
        # its end blends into the audio before its start, so it loops seamlessly. Last, after the
        # stretch and trim, which would move the end off the blend; a few ms of `pre` needn't stretch.
        y = loop_wrap(y, np.asarray(pre, dtype=np.float32)) if len(pre) else _fade(y, 0.5, 3)
    else:
        y = _fade(y, 1, 8)
    y = mix_channels(y, channels)
    normalize(y)
    return y, loop


def hit_chain(clips: list[np.ndarray]) -> tuple[np.ndarray, int]:
    """Up to 64 clips in one file of equal slices, each clip at the start of its slice and
    padded with silence, so every slice line falls in silence. Returns the audio and its GRID."""
    grid = next(g for g in GRIDS if g >= len(clips))
    slot = min(max(len(c) for c in clips), int(MAX_SLOT_SEC * SR))
    out = np.zeros((grid * slot, clips[0].shape[1]), dtype=np.float32)
    for i, c in enumerate(clips):
        if len(c) > slot:
            c = _fade(c[:slot].copy(), 0, 10)
        out[i * slot : i * slot + len(c)] = c
    return out, grid


def sliced_loop(y: np.ndarray, slices: int) -> np.ndarray:
    """The loop with a 0.5 ms fade to zero on each side of every slice line."""
    y = y.copy()
    down = np.linspace(1, 0, CUT_FADE, dtype=np.float32)[:, None]
    for k in range(1, slices):
        at = round(k * len(y) / slices)
        y[at - CUT_FADE : at] *= down
        y[at : at + CUT_FADE] *= down[::-1]
    return y


def sample_chain(sample: dict, chain: dict, channels: int, analysis_root: Path) -> tuple[np.ndarray, int]:
    """One sample as a Slice machine file, from its saved chain mark. {slices: N} cuts it into
    N equal slices on the beat grid (loops are stretched to the BPM first). {cues: [t]} cuts it
    at each cue and gives each piece its own padded slice, so uneven cuts still line up with
    GRID. The sample is rendered and normalized once, so the pieces keep their levels."""
    if "slices" in chain:
        y, _ = render(sample, channels, analysis_root)
        return sliced_loop(y, chain["slices"]), chain["slices"]
    y, _ = render(sample | {"mode": "chain"}, channels, analysis_root)  # no stretch: cues stay put
    base = float((sample.get("trim") or {}).get("start", 0.0))  # cues count from the original start
    cuts = sorted({k for c in chain["cues"] if 0 < (k := round((c - base) * SR)) < len(y)})
    edges = [0, *cuts, len(y)]
    return hit_chain([_fade(y[a:b].copy(), 1, 3) for a, b in zip(edges, edges[1:])])


def _provenance(sample: dict, song: names.Song) -> dict:
    """Where a pack file came from: its span in the recording, the original sample, how Cipher
    found it, and your trim."""
    start, dur = sample.get("start_sec"), sample.get("dur_sec")
    info = {
        "song": sample["song"],
        "title": song.title,
        "recording_id": song.recording_id,
        "start_sec": start,
        "end_sec": round(start + dur, 4) if start is not None and dur is not None else None,
        "source": sample["file"],
        "origin": sample.get("added_by") or "curated",
        "like_of": sample.get("like_of"),
        "trim": sample.get("trim"),
        "chain": sample.get("chain"),
    }
    return {k: v for k, v in info.items() if v is not None}


def build_pack(
    name: str,
    items: list[dict],
    model: str,
    analysis_root: Path | None = None,
    export_root: Path | None = None,
    chain_hits: bool = False,
    slices_per_bar: int = 0,
) -> dict:
    """Write exports/<name>/<song>/ with one WAV per sample and exports/<name>.zip; return the
    pack manifest. Files get the full names from names.py. Each manifest row's `name` is the
    short one the Digitakt gets (see send_pack).
    `items` are {"song": slug, "file": manifest path} pairs from the library; saved trims apply,
    and a sample with a saved chain also gets a "chain <N> slices" copy. `chain_hits` also
    writes the one-shots as chains/hit chain <N> slices.wav. `slices_per_bar` also writes each
    loop without its own chain as a slice-ready "<N> slices" copy."""
    analysis_root = analysis_root or DATA_ROOT / "analysis"
    export_root = export_root or DATA_ROOT / "exports"
    if model not in MODELS:
        raise ValueError(f"Unknown model: {model}")
    if slices_per_bar not in SLICES_PER_BAR:
        raise ValueError(f"Slices per bar must be one of {SLICES_PER_BAR[1:]}")
    pack = safe_name(name) or "Cipher pack"
    saved = marks.load(analysis_root)
    beats: dict[str, list[float]] = {}
    samples = []
    for i in items:
        sample = marks.load_sample(analysis_root, str(i.get("song", "")), str(i.get("file", "")))
        mark = saved.get(marks.key(sample["song"], sample["file"]), {})
        if mark.get("trim") and sample["song"] not in beats:
            beats[sample["song"]] = marks.song_beats(analysis_root, sample["song"])
        sample = marks.applied(sample, mark, beats.get(sample["song"], []))
        samples.append(sample)
    if not samples:
        raise ValueError("Pick at least one sample")

    songs = {s["song"]: names.load_song(analysis_root, s["song"]) for s in samples}
    titles = {slug: song_title(analysis_root, slug) for slug in songs}
    loops = [loop_plan(s) for s in samples]
    keys = [(titles[s["song"]], label(s, loop)) for s, loop in zip(samples, loops)]
    counts, seen = Counter(keys), Counter()
    long_names = [names.sample_name(songs[s["song"]], s, bool(loop)) for s, loop in zip(samples, loops)]
    copies = Counter(long_names)
    channels = MODELS[model][1]
    rows: list[dict] = []

    def write(staging: Path) -> None:
        def save(rel: str, y: np.ndarray) -> None:
            path = staging / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            sf.write(str(path), y, SR, subtype="PCM_16")

        hits: list[tuple[np.ndarray, dict]] = []
        for sample, key, long_name in zip(samples, keys, long_names):
            seen[key] += 1
            folder, base = key
            stem = f"{base} {seen[key]}" if counts[key] > 1 else base
            song = songs[sample["song"]]
            copy = f" {seen[key]}" if copies[long_name] > 1 else ""
            y, loop = render(sample, channels, analysis_root)
            rel = f"{folder}/{long_name}{copy}.wav"
            save(rel, y)
            rows.append(
                {
                    "path": rel,
                    "name": stem,
                    "kind": "sample",
                    **_provenance(sample, song),
                    "loop": bool(loop),
                    "bars": loop["bars"] if loop else None,
                    "bpm": loop["bpm"] if loop else None,
                    "seconds": round(len(y) / SR, 3),
                }
            )
            if sample.get("chain"):
                cy, n = sample_chain(sample, sample["chain"], channels, analysis_root)
                rel = f"{folder}/{names.sample_name(song, sample, bool(loop), f'chain {n} slices')}{copy}.wav"
                save(rel, cy)
                rows.append(
                    {
                        "path": rel,
                        "name": f"{stem} chain {n} slices",
                        "kind": "chain",
                        "slices": n,
                        "slice_sec": round(len(cy) / SR / n, 4),
                        "seconds": round(len(cy) / SR, 3),
                        "parts": [_provenance(sample, song)],
                    }
                )
            elif loop and slices_per_bar:
                n = min(GRIDS[-1], loop["bars"] * slices_per_bar)
                rel = f"{folder}/{names.sample_name(song, sample, True, f'{n} slices')}{copy}.wav"
                save(rel, sliced_loop(y, n))
                rows.append(
                    {
                        "path": rel,
                        "name": f"{stem} {n} slices",
                        "kind": "chain",
                        "slices": n,
                        "slice_sec": round(len(y) / SR / n, 4),
                        "seconds": round(len(y) / SR, 3),
                        "parts": [_provenance(sample, song)],
                    }
                )
            if chain_hits and sample.get("mode") == "oneshot" and not sample.get("chain"):
                hits.append((y, _provenance(sample, song)))
        chunks = [hits[i : i + GRIDS[-1]] for i in range(0, len(hits), GRIDS[-1])] if len(hits) > 1 else []
        for c, chunk in enumerate(chunks, 1):
            y, grid = hit_chain([h[0] for h in chunk])
            name = f"hit chain {grid} slices" + (f" {c}" if len(chunks) > 1 else "")
            save(f"chains/{name}.wav", y)
            rows.append(
                {
                    "path": f"chains/{name}.wav",
                    "name": name,
                    "kind": "chain",
                    "slices": grid,
                    "slice_sec": round(len(y) / SR / grid, 4),
                    "seconds": round(len(y) / SR, 3),
                    "parts": [h[1] | {"slice": k + 1} for k, h in enumerate(chunk)],
                }
            )
        manifest = {"name": pack, "model": MODELS[model][0], "sample_rate": SR, "channels": channels, "samples": rows}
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
    except OSError, subprocess.SubprocessError:
        return {"cli": True, "device": None}
    for line in out.splitlines():
        m = re.match(r"\s*(\d+):.*\bDigitakt( II)?\b", line)
        if m:
            model = "digitakt2" if m.group(2) else "digitakt"
            return {"cli": True, "device": {"id": m.group(1), "model": model, "name": MODELS[model][0]}}
    return {"cli": True, "device": None}


SENT_LOG = ".sent.json"  # exports/.sent.json: what each Digitakt already has
SINGLES_DIR = "singles"  # single samples land in +Drive:/cipher/singles/<song>/


def _uploader(device_id: str) -> Callable[..., None]:
    if not re.fullmatch(r"\d+", device_id):
        raise ValueError("Bad device id")
    cli = shutil.which("elektroid-cli")
    if not cli:
        raise RuntimeError("elektroid-cli is not installed")

    def run(*args: str) -> None:
        r = subprocess.run([cli, *args], capture_output=True, text=True, timeout=600)
        if r.returncode:
            raise RuntimeError(f"elektroid-cli {args[0]} failed: {(r.stderr or r.stdout).strip()[-500:]}")

    return run


def _upload(files: list[tuple[Path, str, str]], device: dict, export_root: Path, force: bool) -> dict:
    """Upload (local wav, +Drive folder, name on the device) rows, skipping any file this
    Digitakt already got with the same content. Cipher can't list the +Drive reliably, so it
    keeps its own record per device model in exports/.sent.json; `force` sends everything
    again (e.g. after you deleted files on the device)."""
    run = _uploader(device["id"])
    log_path = export_root / SENT_LOG
    try:
        log = json.loads(log_path.read_text())
    except OSError, json.JSONDecodeError:
        log = {}
    sent = log.setdefault(device["model"], {})
    made: set[str] = set()
    uploaded = skipped = 0
    try:
        for wav, folder, name in files:
            remote = f"{folder}/{name}.wav"
            digest = hashlib.sha1(wav.read_bytes()).hexdigest()
            if not force and sent.get(remote) == digest:
                skipped += 1
                continue
            if folder not in made:
                run("elektron:sample:mkdir", f"{device['id']}:{folder}")
                made.add(folder)
            with tempfile.TemporaryDirectory() as tmp:  # elektroid names the upload after the local file
                run("elektron:sample:ul", shutil.copy(wav, Path(tmp) / f"{name}.wav"), f"{device['id']}:{folder}")
            sent[remote] = digest
            uploaded += 1
    finally:  # keep what did go through, even when a later upload fails
        export_root.mkdir(parents=True, exist_ok=True)
        tmp = log_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(log, indent=2, sort_keys=True))
        os.replace(tmp, log_path)
    return {"uploaded": uploaded, "skipped": skipped}


def send_pack(pack: str, device: dict, export_root: Path | None = None, force: bool = False) -> dict:
    """Upload exports/<pack> to +Drive:/cipher/<pack>/<song>/ on the Digitakt, skipping files
    it already has. Files go over under their short names: Elektron names are meant to fit 32
    characters, and the device screen shows fewer."""
    export_root = (export_root or DATA_ROOT / "exports").resolve()
    pack_dir = (export_root / pack).resolve()
    if pack_dir.parent != export_root or not (pack_dir / "pack.json").is_file():
        raise ValueError(f"Unknown pack: {pack}")
    files = [
        (pack_dir / row["path"], f"{DEVICE_DIR}/{pack_dir.name}/{Path(row['path']).parent}", row["name"])
        for row in json.loads((pack_dir / "pack.json").read_text())["samples"]
    ]
    return _upload(files, device, export_root, force) | {"dest": f"{DEVICE_DIR}/{pack_dir.name}"}


def send_sample(
    song: str, file: str, device: dict, analysis_root: Path | None = None, export_root: Path | None = None
) -> dict:
    """Render one sample (with its saved trim, plus its chain when it has one) for this
    Digitakt model and upload it to +Drive:/cipher/singles/<song>/. Names carry the time in
    the song ("drum hit 217.6s.wav"), so two hits from one song don't overwrite each other."""
    analysis_root = analysis_root or DATA_ROOT / "analysis"
    export_root = (export_root or DATA_ROOT / "exports").resolve()
    sample = marks.load_sample(analysis_root, song, file)
    mark = marks.load(analysis_root).get(marks.key(song, file), {})
    sample = marks.applied(sample, mark, marks.song_beats(analysis_root, song) if mark.get("trim") else [])
    channels = MODELS[device["model"]][1]
    base = f"{label(sample, loop_plan(sample))} {float(sample.get('start_sec') or 0):.1f}s"
    folder = f"{DEVICE_DIR}/{SINGLES_DIR}/{song_title(analysis_root, song)}"
    with tempfile.TemporaryDirectory() as tmp:
        y, _ = render(sample, channels, analysis_root)
        clips = [(base, y)]
        if mark.get("chain"):
            cy, n = sample_chain(sample, mark["chain"], channels, analysis_root)
            clips.append((f"{base} chain {n} slices", cy))
        files = [(Path(tmp) / f"{name}.wav", folder, name) for name, _ in clips]
        for (path, _, _), (_, audio) in zip(files, clips):
            sf.write(str(path), audio, SR, subtype="PCM_16")
        result = _upload(files, device, export_root, force=False)
    return result | {"dest": folder, "files": [path.name for path, _, _ in files]}
