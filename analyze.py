"""Music analysis pipeline for stems, beat grids, keys, chords and MIDI. Why each model: docs/README.md."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from html import escape
from pathlib import Path

import imageio_ffmpeg
import librosa
import matplotlib
import matplotlib.pyplot as plt
import numpy as np
import pretty_midi

import names
import old_record
import pd2027
import runtime_env  # noqa: F401  # configure caches before third-party imports
import separate
from fs_utils import DATA_ROOT, STEM_MODEL, atomic_build_directory, resolve_stored_input, stem_folder
from model_cache import optional_weights
from telemetry import emit
from ui_common import FAVICON_SVG, display_title

matplotlib.use("Agg")
plt.rcParams.update(
    {
        "font.family": "sans-serif",
        "font.sans-serif": ["Helvetica Neue", "Helvetica", "Arial", "DejaVu Sans"],
        "font.size": 9,
        "axes.edgecolor": "#c9cbd3",
        "axes.linewidth": 0.6,
        "axes.labelcolor": "#6b6f7b",
        "axes.labelsize": 9,
        "xtick.color": "#8a8e9a",
        "ytick.color": "#8a8e9a",
        "xtick.labelsize": 8,
        "ytick.labelsize": 8,
        "xtick.major.width": 0.6,
        "ytick.major.width": 0.6,
        "xtick.major.size": 3,
        "ytick.major.size": 3,
        "text.color": "#1d1d1f",
        "axes.titlesize": 10,
        "axes.titleweight": "semibold",
        "axes.titlecolor": "#1d1d1f",
        "axes.titlelocation": "left",
        "axes.spines.top": False,
        "axes.spines.right": False,
    }
)

# put bundled ffmpeg on PATH so subprocesses (demucs, basic-pitch, beatgrid's decode) find it
os.environ["PATH"] = os.path.dirname(imageio_ffmpeg.get_ffmpeg_exe()) + os.pathsep + os.environ["PATH"]

SR = 22050  # librosa default; fine for analysis
STEM_NAMES = separate.STEM_NAMES
PIPELINE_CACHE_VERSION = 4  # S-KEY and SCNet bass


def _source_signature(path: Path) -> dict:
    stat = path.stat()
    return {"path": str(path.resolve()), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _complete_stem_cache(path: Path) -> bool:
    return all((path / f"{stem}.wav").is_file() and (path / f"{stem}.wav").stat().st_size > 44 for stem in STEM_NAMES)


def load_audio(path, sr: int = SR, mono: bool = True):
    """Decode any audio/video file through ffmpeg → raw float32 → numpy.
    Replaces librosa.load for non-wav sources to dodge the deprecated
    audioread fallback (gone in librosa 1.0). Returns (y, sr) like librosa."""
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    channels = 1 if mono else 2
    cmd = [
        ffmpeg,
        "-v",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(path),
        "-f",
        "f32le",
        "-acodec",
        "pcm_f32le",
        "-ar",
        str(sr),
        "-ac",
        str(channels),
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=True)
    y = np.frombuffer(proc.stdout, dtype=np.float32).copy()
    if not mono and channels == 2:
        y = y.reshape(-1, 2).T
    return y, sr


PITCH_CLASSES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

# Krumhansl–Schmuckler key profiles
KRUMHANSL_MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
KRUMHANSL_MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])

# stem color palette shared between matplotlib stems plot and wavesurfer instances
stem_colors = {
    "vocals.wav": "#e35d6a",
    "drums.wav": "#6c757d",
    "bass.wav": "#8b5cf6",
    "guitar.wav": "#f59e0b",
    "piano.wav": "#10b981",
    "other.wav": "#5b8def",
    "crackle.wav": "#a3835b",
}
# section accent palette — same hue family as stem_colors so sections "rhyme" with the stems they highlight,
# but rotated through 8 distinct hues so consecutive sections never collide.
# order: warm → cool, with 5 echoes of stem hues (vocals/guitar/piano/other/bass) + 3 bridge hues.
section_palette = [
    "#e35d6a",  # vocals red
    "#f59e0b",  # guitar orange
    "#facc15",  # bridge: amber
    "#10b981",  # piano green
    "#06b6d4",  # bridge: cyan
    "#5b8def",  # other blue
    "#8b5cf6",  # bass purple
    "#ec4899",  # bridge: pink
]


def slugify(name: str) -> str:
    stem = Path(name).stem
    s = re.sub(r"[^\w\s-]", "", stem).strip().lower()
    return re.sub(r"[-\s]+", "-", s)


def run_stems(input_path: Path, stems_dir: Path, old: bool = False) -> Path:
    """Separate six stems (separate.py), reusing a complete cache for the same source and mode. Returns the stem folder."""
    expected = stems_dir / STEM_MODEL / input_path.stem
    manifest_path = expected / ".cipher-source.json"
    signature = _source_signature(input_path)
    if _complete_stem_cache(expected) and manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text())
            if (
                manifest.get("source") == signature
                and manifest.get("old_record", False) == old
                and (manifest.get("scnet") or not separate.bass_weights())
            ):
                print(f"  [skip] complete stem cache at {expected}")
                return expected
        except OSError, json.JSONDecodeError:
            pass

    def build(folder: Path):
        seconds = separate.separate(input_path, folder, old=old)["seconds"]
        print("  " + ", ".join(f"{name} {value:.0f} s" for name, value in seconds.items()))
        if not _complete_stem_cache(folder):
            raise RuntimeError(f"Separation did not produce all {len(STEM_NAMES)} stems at {expected}")
        data = {"source": signature, "model": STEM_MODEL, "old_record": old, "scnet": "scnet" in seconds}
        (folder / manifest_path.name).write_text(json.dumps(data, indent=2))

    atomic_build_directory(expected, build)
    return expected


def detect_key(y: np.ndarray, sr: int) -> dict:
    """S-KEY on the whole recording, or chroma profiles without the weights.
    The two put `confidence` on different scales (docs/key-and-chords.md)."""
    peak = max(float(y.max()), -float(y.min()))
    weights = None
    if sr == SR and len(y) >= sr and peak > 0:
        weights = optional_weights(
            "https://huggingface.co/musetric/skey-onnx/resolve/9d90d2a9ff6679df1d64000f4fa750643f247643/skey.onnx",
            "5113c1378c1007c8559fcb767593366ba9794397b060535eb80a113db50530fc",
        )
    if weights:
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        session = ort.InferenceSession(str(weights), options, providers=["CPUExecutionProvider"])
        probs = session.run(["probs"], {"audio": np.divide(y, peak, dtype=np.float32)[None, :]})[0]
        # The pinned export starts its major classes on A and its minor classes on B.
        labels = [
            PITCH_CLASSES[(root + i) % 12] + mode for root, mode in [(9, " major"), (11, " minor")] for i in range(12)
        ]
        scores = list(zip(labels, np.asarray(probs), strict=True))
    else:
        avg = librosa.feature.chroma_cqt(y=y, sr=sr).mean(axis=1)
        scores = []
        varying = np.ptp(avg) > 0
        for i, note in enumerate(PITCH_CLASSES):
            for mode, profile in [(" major", KRUMHANSL_MAJOR), (" minor", KRUMHANSL_MINOR)]:
                score = np.corrcoef(np.roll(profile, i), avg)[0, 1] if varying else 0.0
                scores.append((note + mode, score))
    scores.sort(key=lambda x: x[1], reverse=True)
    best, score = scores[0]
    return {
        "key": best,
        "confidence": float(score),
        "alternatives": [{"key": k, "score": float(s)} for k, s in scores[:5]],
    }


# 24 chord templates (12 major + 12 minor) as 12-d chroma vectors
def _chord_templates() -> tuple[list[str], np.ndarray]:
    labels = []
    templates = []
    for i in range(12):
        # major triad: root + maj3 + 5
        t = np.zeros(12)
        t[i] = 1.0
        t[(i + 4) % 12] = 1.0
        t[(i + 7) % 12] = 1.0
        templates.append(t)
        labels.append(PITCH_CLASSES[i])
    for i in range(12):
        # minor triad: root + min3 + 5
        t = np.zeros(12)
        t[i] = 1.0
        t[(i + 3) % 12] = 1.0
        t[(i + 7) % 12] = 1.0
        templates.append(t)
        labels.append(PITCH_CLASSES[i] + "m")
    return labels, np.array(templates)


def detect_chords(y: np.ndarray, sr: int, hop_length: int = 4096) -> list[dict]:
    """Frame-wise chord labels via chroma + template matching; merge consecutive same-chord frames."""
    chroma = librosa.feature.chroma_cqt(y=y, sr=sr, hop_length=hop_length)
    # smooth chroma to reduce noise (~half-second median filter)
    chroma = np.minimum(chroma, librosa.decompose.nn_filter(chroma, aggregate=np.median, metric="cosine"))
    labels, templates = _chord_templates()
    # normalize columns of chroma and rows of templates
    chroma_n = chroma / (np.linalg.norm(chroma, axis=0, keepdims=True) + 1e-9)
    templates_n = templates / (np.linalg.norm(templates, axis=1, keepdims=True) + 1e-9)
    similarities = templates_n @ chroma_n  # (24, frames)
    best_idx = similarities.argmax(axis=0)
    times = librosa.frames_to_time(np.arange(chroma.shape[1]), sr=sr, hop_length=hop_length)
    # collapse consecutive frames with same chord
    segments = []
    cur_label = labels[best_idx[0]]
    cur_start = float(times[0])
    for i in range(1, len(best_idx)):
        lbl = labels[best_idx[i]]
        if lbl != cur_label:
            segments.append({"start": cur_start, "end": float(times[i]), "chord": cur_label})
            cur_label = lbl
            cur_start = float(times[i])
    segments.append({"start": cur_start, "end": float(librosa.get_duration(y=y, sr=sr)), "chord": cur_label})
    return segments


def bass_to_midi(bass_wav: Path, out_midi: Path, bpm: float = 120.0) -> int:
    """Monophonic bass pitch tracking via pyin → MIDI. Returns note count."""
    y, sr = librosa.load(str(bass_wav), sr=SR, mono=True)
    f0, voiced, _ = librosa.pyin(
        y,
        fmin=float(librosa.note_to_hz("E1")),  # bass range
        fmax=float(librosa.note_to_hz("E4")),
        sr=sr,
        frame_length=4096,
    )
    times = librosa.times_like(f0, sr=sr)
    # collapse voiced contour into notes by quantizing pitch and merging consecutive same-pitch frames
    midi_notes = np.where(voiced & ~np.isnan(f0), np.round(librosa.hz_to_midi(f0)), -1)
    pm = pretty_midi.PrettyMIDI(initial_tempo=bpm)  # default 120 wouldn't sit on the DAW grid
    inst = pretty_midi.Instrument(program=33)  # electric bass (finger)
    cur_note = -1
    cur_start = 0.0
    for i, n in enumerate(midi_notes):
        if n != cur_note:
            if cur_note > 0 and (times[i] - cur_start) > 0.08:  # >80ms threshold to filter glitches
                inst.notes.append(
                    pretty_midi.Note(velocity=90, pitch=int(cur_note), start=cur_start, end=float(times[i]))
                )
            cur_note = int(n) if n > 0 else -1
            cur_start = float(times[i])
    if cur_note > 0:
        inst.notes.append(pretty_midi.Note(velocity=90, pitch=int(cur_note), start=cur_start, end=float(times[-1])))
    pm.instruments.append(inst)
    pm.write(str(out_midi))
    return len(inst.notes)


def transcribe_vocals(vocals_wav: Path, out_dir: Path) -> list[dict] | None:
    """Run whisperkit-cli on the vocals stem. Returns list of {start, end, text} segments, or None if unavailable."""
    if not shutil.which("whisperkit-cli"):
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "vocals.json"
    # reuse a transcription only of this vocal stem (a retry); new stems need a new one
    if not json_path.exists() or json_path.stat().st_mtime < vocals_wav.stat().st_mtime:
        # WhisperKit saves its models to ~/Documents/huggingface by default. Started from
        # the app, that makes macOS ask "python3.14 wants your Documents folder", and the
        # step hangs until someone answers. Keep the models with the rest of Cipher's data.
        models = DATA_ROOT / "analysis" / "_cache" / "whisperkit"
        try:
            subprocess.run(
                [
                    "whisperkit-cli",
                    "transcribe",
                    "--audio-path",
                    str(vocals_wav),
                    "--word-timestamps",
                    "--skip-special-tokens",
                    "--download-model-path",
                    str(models),
                    "--download-tokenizer-path",
                    str(models),
                    "--report",
                    "--report-path",
                    str(out_dir),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as e:
            # CalledProcessError's own message omits stderr — surface it or failures are undebuggable
            raise RuntimeError(f"whisperkit-cli failed (rc={e.returncode}): {(e.stderr or '').strip()[-2000:]}") from e
    if not json_path.exists():
        return None
    return parse_whisper(json_path)


def parse_whisper(json_path: Path) -> list[dict]:
    """whisperkit's report → [{start, end, text, words: [{w, start, end}]}] lyric lines.
    The word timings let the report put each chord over the word it lands on."""
    raw = json.loads(json_path.read_text())
    segments = []
    for s in raw.get("segments", []):
        text = s["text"].strip()
        # whisperkit sometimes prefixes hash-like tokens; strip leading non-word junk
        text = re.sub(r"^[#\s]+", "", text)
        if not text:
            continue
        words = [
            {"w": w["word"].strip(), "start": float(w["start"]), "end": float(w["end"])}
            for w in s.get("words") or []
            if w.get("word", "").strip()
        ]
        if words:
            words[0]["w"] = re.sub(r"^[#\s]+", "", words[0]["w"]) or words[0]["w"]
        segments.append({"start": float(s["start"]), "end": float(s["end"]), "text": text, "words": words})
    return segments


# stems basic-pitch can meaningfully transcribe — it's trained on isolated
# instruments (the full mix smears drums/vocals into note chatter) and can't do drums
PITCHED_STEMS = ("bass", "guitar", "piano", "other", "vocals")


def run_basic_pitch(stem_dir: Path, out_dir: Path, bpm: float) -> list[Path]:
    """Polyphonic transcription of each pitched stem to MIDI."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    missing: list[tuple[str, Path, Path]] = []
    for stem in PITCHED_STEMS:
        wav = stem_dir / f"{stem}.wav"
        if not wav.exists():
            continue
        midi_path = out_dir / f"{stem}_basic_pitch.mid"
        if midi_path.exists() and midi_path.stat().st_mtime >= wav.stat().st_mtime:  # (a retry on the same stems)
            written.append(midi_path)
            continue
        midi_path.unlink(missing_ok=True)  # basic-pitch won't overwrite, and would keep the old stems' MIDI
        missing.append((stem, wav, midi_path))

    executable = Path(sys.executable).with_name("basic-pitch")
    groups = [
        ([item for item in missing if item[0] == "bass"], ["--minimum-frequency", "30", "--maximum-frequency", "400"]),
        ([item for item in missing if item[0] != "bass"], []),
    ]
    # Both groups run at once: most of each call is model startup, so this
    # roughly halves the MIDI step.
    running = []
    for group, extra in groups:
        if not group:
            continue
        # onnxruntime is the only model runtime pyproject installs
        cmd = [
            str(executable),
            "--model-serialization",
            "onnx",
            "--midi-tempo",
            f"{bpm:.2f}",
            *extra,
            str(out_dir),
            *(str(item[1]) for item in group),
        ]
        running.append((subprocess.Popen(cmd), group))
    for proc, group in running:
        if proc.wait() != 0:
            raise subprocess.CalledProcessError(proc.returncode, proc.args)
        for _stem, wav, midi_path in group:
            if not midi_path.exists():
                raise RuntimeError(f"basic-pitch produced no MIDI for {wav.name}")
            written.append(midi_path)
    return written


def transcribe_mix(src: Path, bpm: float) -> pretty_midi.PrettyMIDI:
    """Transcribe the original mix. The analysis downsample can disable drum detection."""
    import dettato

    result = dettato.transcribe(src)
    if isinstance(result.info["drums"], str):
        print(f"  [warn] dettato drums {result.info['drums']}", file=sys.stderr)
    # Dettato uses 120 BPM. Set the song tempo without quantizing the performance.
    midi = pretty_midi.PrettyMIDI(initial_tempo=bpm)
    midi.instruments = result.to_midi().instruments
    return midi


def _merge_short_chords(chords: list[dict], min_dur: float = 0.4) -> list[dict]:
    """Merge consecutive same-chord segments and absorb short flickers into neighbors."""
    if not chords:
        return chords
    # pass 1: merge consecutive same-chord
    merged = [dict(chords[0])]
    for c in chords[1:]:
        if c["chord"] == merged[-1]["chord"]:
            merged[-1]["end"] = c["end"]
        else:
            merged.append(dict(c))
    # pass 2: absorb very short segments into longer neighbor
    out = []
    for c in merged:
        dur = c["end"] - c["start"]
        if dur < min_dur and out:
            out[-1]["end"] = c["end"]
        else:
            out.append(c)
    # pass 3: re-merge consecutive same-chord post-absorption
    final = [out[0]]
    for c in out[1:]:
        if c["chord"] == final[-1]["chord"]:
            final[-1]["end"] = c["end"]
        else:
            final.append(c)
    return final


def _chord_color(chord: str) -> tuple[float, float, float]:
    """Color by root (hue) and major/minor (saturation)."""
    import colorsys

    root = chord.rstrip("m")
    is_minor = chord.endswith("m")
    idx = PITCH_CLASSES.index(root)
    hue = idx / 12.0
    sat = 0.45 if is_minor else 0.72
    val = 0.85 if is_minor else 0.95
    return colorsys.hsv_to_rgb(hue, sat, val)


def _detect_song_sections(y: np.ndarray, sr: int, n_sections: int = 8) -> list[dict]:
    """Use librosa structural segmentation to find section boundaries.
    chroma-CQT's long analysis window and agglomerative clustering both bias
    boundaries late, so we nudge every detected edge back by ~100ms to land
    closer to the actual perceptual transition. clamps at 0 to avoid negatives."""
    NUDGE_S = 0.100
    try:
        bounds = librosa.segment.agglomerative(librosa.feature.chroma_cqt(y=y, sr=sr), n_sections)
        bound_times = librosa.frames_to_time(bounds, sr=sr)
        duration = librosa.get_duration(y=y, sr=sr)
        edges = [max(0.0, float(t) - NUDGE_S) for t in bound_times] + [duration]
        labels = [chr(ord("A") + i) for i in range(len(edges) - 1)]
        return [
            {"start": float(edges[i]), "end": float(edges[i + 1]), "label": labels[i]} for i in range(len(edges) - 1)
        ]
    except Exception:
        return []


def _chord_to_notes(chord: str) -> list[str]:
    """Return triad note names (e.g. 'Cm' → ['C','Eb','G'])."""
    root = chord.rstrip("m")
    is_minor = chord.endswith("m")
    idx = PITCH_CLASSES.index(root)
    intervals = [0, 3, 7] if is_minor else [0, 4, 7]
    return [PITCH_CLASSES[(idx + i) % 12] for i in intervals]


def _chord_progression_summary(merged: list[dict], beat_dur: float) -> list[dict]:
    """Group merged chords into beat-quantized entries for a human-readable summary."""
    summary = []
    for c in merged:
        dur = c["end"] - c["start"]
        beats = max(1, round(dur / beat_dur))
        summary.append(
            {
                "chord": c["chord"],
                "start": c["start"],
                "duration": dur,
                "beats": beats,
                "notes": _chord_to_notes(c["chord"]),
            }
        )
    return summary


def _chord_loop(names: list[str], max_len: int = 4) -> list[str] | None:
    """The shortest run of up to 4 chords that repeats through `names` at least twice with
    75% of chords matching, or None when nothing repeats."""
    for p in range(1, min(max_len, len(names) // 2) + 1):
        hits = sum(names[i] == names[i % p] for i in range(len(names)))
        if hits >= 0.75 * len(names):
            return names[:p]
    return None


def _section_chords(prog: list[dict], a: float, b: float) -> tuple[list[str], bool]:
    """The main chords played in [a, b): the ones held for at least 10% of it, at most 4.
    Returns them as a loop in playing order when they repeat (True), else in the order
    they first appear (False). Dropping brief chords first keeps detection flicker out."""
    held: dict[str, float] = {}
    seq: list[str] = []
    for c in prog:
        if a - 0.25 <= c["start"] < b - 0.25:
            held[c["chord"]] = held.get(c["chord"], 0.0) + c["duration"]
            seq.append(c["chord"])
    total = sum(held.values())
    main = [ch for ch, d in sorted(held.items(), key=lambda kv: -kv[1]) if d >= 0.1 * total][:4]
    names: list[str] = []
    for ch in seq:
        if ch in main and (not names or names[-1] != ch):
            names.append(ch)
    loop = _chord_loop(names)
    return (loop, True) if loop else (sorted(main, key=seq.index), False)


def _section_progressions(sections: list[dict], prog: list[dict], duration: float) -> list[dict]:
    """Each section's main chords, with sections that play the same ones grouped:
    [{"sections": [index], "start", "chords", "loops", "share"}], in song order. Loops that
    are rotations of each other (Am F C G vs F C G Am) count as the same."""
    groups: dict[tuple, dict] = {}
    for i, s in enumerate(sections):
        if s["end"] - s["start"] < 4:
            continue
        chords, loops = _section_chords(prog, s["start"], s["end"])
        if not chords:
            continue
        key = min(tuple(chords[k:] + chords[:k]) for k in range(len(chords))) if loops else ("set", *sorted(chords))
        g = groups.setdefault(
            key, {"sections": [], "start": s["start"], "chords": chords, "loops": loops, "share": 0.0}
        )
        g["sections"].append(i)
        g["share"] += (s["end"] - s["start"]) / max(duration, 1.0)
    return list(groups.values())


def _stem_levels(stem_files: list[Path]) -> dict[str, float]:
    """Each stem's 90th-percentile loudness in dBFS over 50 ms frames, so a sparse but
    real part still counts."""
    import soundfile as sf

    levels = {}
    for s in stem_files:
        y, sr = sf.read(str(s), dtype="float32", always_2d=True)
        mono = y.mean(axis=1)
        n = max(1, int(sr * 0.05))
        frames = mono[: len(mono) // n * n].reshape(-1, n)
        rms = np.sqrt((frames**2).mean(axis=1)) if len(frames) else np.zeros(1)
        levels[s.stem] = round(float(20 * np.log10(np.percentile(rms, 90) + 1e-12)), 1)
    return levels


# a stem this far below the loudest one is bleed from the others (same rule as
# chop_strategies.STEM_BLEED_DB, which decides what gets sampled)
BLEED_DB = 20.0


def _song_tags(
    levels: dict[str, float], key: str, bpm: float, n_chords: int, groups: list[dict], lyric_words: int | None
) -> list[str]:
    """A few plain words about the song, from what the stems, key, tempo and chords show.
    `lyric_words` is how many words the transcript has (None when lyrics didn't run): a
    loud vocal stem with almost no words is usually horns or synths, not singing."""
    loudest = max(levels.values(), default=0.0)
    heard = [s for s, db in sorted(levels.items(), key=lambda kv: -kv[1]) if db >= loudest - BLEED_DB]
    tags = []
    if levels:
        sung = "vocals" in heard and (lyric_words is None or lyric_words >= 30)
        tags.append("Vocals" if sung else "Instrumental")
        if "drums" not in heard:
            tags.append("No drums")
        elif levels["drums"] >= loudest - 3:
            tags.append("Drum-heavy")
        tags += [s.capitalize() for s in heard if s in ("bass", "guitar", "piano")]
    tags.append("Slow" if bpm < 90 else "Mid-tempo" if bpm < 115 else "Upbeat" if bpm < 140 else "Fast")
    tags.append("Minor key" if "minor" in key else "Major key")
    if n_chords <= 4:
        tags.append("Few chords")
    elif n_chords >= 12:
        tags.append("Lots of chords")
    loop_shares = [g["share"] for g in groups if g["loops"]]
    if loop_shares and max(loop_shares) >= 0.6:
        tags.append("One main loop")
    return tags


def _stem_menu(name: str, icon: str) -> str:
    """The More menu on a stem: ways to cut samples from it."""
    return (
        f'<details class="stem-menu"><summary class="icon-btn" title="More" aria-label="More actions for {name}">{icon}</summary>'
        f'<div class="menu" role="menu">'
        f'<button type="button" role="menuitem" class="stem-cut" data-action="more" data-stem="{name}">Cut More Samples</button>'
        f'<button type="button" role="menuitem" class="stem-cut" data-action="at" data-stem="{name}" '
        f'title="Cut a hit and 1- and 2-bar samples right where this stem is playing">Cut Samples at Playhead</button>'
        f'<button type="button" role="menuitem" class="stem-cut" data-action="whole" data-stem="{name}">Use Whole Stem as Sample</button>'
        f"</div></details>"
    )


def _build_leadsheet(lyrics: list[dict] | None, prog: list[dict]) -> list[dict]:
    """Merge lyric lines and chord-progression entries into a single time-ordered list of rows.

    Each row is either a 'lyric' row (a transcribed line with whatever chord chips
    overlap its [start,end) window stacked above it) or an 'instr' row (a run of
    chord chips that don't fall inside any lyric line — intros, breakdowns, outros).
    Whisper only gives line-level timestamps so we can't align chord chips to
    individual words; this is the next-best lead-sheet layout."""
    rows: list[dict] = []
    # whisper occasionally hallucinates closing-credits captions ("Sous-titrage…",
    # "Subtitles by the Amara.org community", etc.) at near-zero duration. drop them.
    _hallu = re.compile(r"^(sous-titrage|subtitle[sd]?\s+by|amara\.org|sub by|subbed by)", re.I)
    L = sorted(
        (seg for seg in (lyrics or []) if not _hallu.match((seg.get("text") or "").strip())),
        key=lambda x: x["start"],
    )
    P = sorted(prog or [], key=lambda x: x["start"])
    li = ci = 0
    cur_lyric = None  # ref to the last lyric row we appended (still accepting chord chips)
    cur_instr = None  # ref to the last instrumental row (coalesces consecutive non-lyric chords)
    while li < len(L) or ci < len(P):
        next_l = L[li] if li < len(L) else None
        next_c = P[ci] if ci < len(P) else None
        if next_l is not None and (next_c is None or next_l["start"] <= next_c["start"]):
            cur_lyric = {
                "kind": "lyric",
                "time": next_l["start"],
                "end": next_l.get("end", next_l["start"] + 4),
                "lyric": next_l,
                "chords": [],
            }
            rows.append(cur_lyric)
            cur_instr = None
            li += 1
        else:
            assert next_c is not None  # the loop only runs while one list has items left
            center = next_c["start"] + next_c["duration"] / 2
            if cur_lyric is not None and cur_lyric["time"] <= center < cur_lyric["end"]:
                cur_lyric["chords"].append(next_c)
            else:
                if cur_instr is None:
                    cur_instr = {
                        "kind": "instr",
                        "time": next_c["start"],
                        "end": next_c["start"] + next_c["duration"],
                        "chords": [],
                    }
                    rows.append(cur_instr)
                cur_instr["chords"].append(next_c)
                cur_instr["end"] = next_c["start"] + next_c["duration"]
                cur_lyric = None
            ci += 1
    return rows


def _info(html: str) -> str:
    """Inline (i) icon that toggles a popover with the given explainer HTML.
    Uses <details>/<summary> so it works without JS and is keyboard-accessible."""
    icon = (
        '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">'
        '<circle cx="8" cy="8" r="7" fill="none" stroke="currentColor" stroke-width="1.2"/>'
        '<circle cx="8" cy="4.5" r="0.9" fill="currentColor"/>'
        '<path d="M8 7v5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" fill="none"/>'
        "</svg>"
    )
    return (
        f'<details class="block-info"><summary aria-label="about this section" title="about this section">{icon}</summary>'
        f'<div class="block-info-body">{html}</div></details>'
    )


def _fmt_mss(t: float, _pos: int | None = None) -> str:
    return f"{int(t // 60)}:{int(t % 60):02d}"


def _compute_peaks(y: np.ndarray, n: int = 2000) -> list[float]:
    """Bucket audio into N max-abs amplitudes for waveform display."""
    if len(y) == 0:
        return [0.0] * n
    bucket = max(1, len(y) // n)
    peaks = []
    for i in range(n):
        chunk = y[i * bucket : (i + 1) * bucket]
        peaks.append(float(np.max(np.abs(chunk))) if len(chunk) else 0.0)
    return peaks


def _sharp(s: str) -> str:
    """Replace ASCII # with proper sharp symbol for display."""
    return s.replace("#", "♯")


def _beats_label(beats: int) -> str:
    """Tooltip for a chord chip: how long the chord lasts."""
    return "Lasts 1 beat" if beats == 1 else f"Lasts {beats} beats"


def _apply_mss(ax):
    from matplotlib.ticker import FuncFormatter

    ax.xaxis.set_major_formatter(FuncFormatter(_fmt_mss))
    ax.set_xlabel("Time")


def _ws_cache_path(out: Path) -> Path:
    return out / "ws_cache.json"


def _max_mtime(paths: list[Path]) -> float:
    return max((p.stat().st_mtime for p in paths if p.exists()), default=0.0)


def _load_ws_cache_if_fresh(out: Path, src: Path, stem_files: list[Path]) -> dict | None:
    """Return cached audio-derived ws data (sections, main_peaks, stems_data) if
    the cache is newer than every source file it depends on. None otherwise."""
    p = _ws_cache_path(out)
    if not p.exists():
        return None
    cache_mt = p.stat().st_mtime
    deps_mt = _max_mtime([src, *stem_files])
    if deps_mt > cache_mt:
        return None
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


def _save_ws_cache(out: Path, data: dict) -> None:
    _ws_cache_path(out).write_text(json.dumps(data, separators=(",", ":")))


def render_report(
    out: Path,
    src: Path,
    y: np.ndarray | None,
    sr: int,
    summary: dict,
    chords: list[dict],
    beats: list[float],
    lyrics: list[dict] | None = None,
    cover: Path | None = None,
    sections: list[dict] | None = None,
):
    """Render plots and write a self-contained HTML report.

    `y` is optional: when None we lazily load the audio only if a plot or cache
    miss actually requires it. This keeps HMR rebuilds fast — template-only edits
    skip librosa.load entirely when ws_cache.json and the plot pngs are fresh."""
    t_render_start = time.perf_counter()
    song = names.load_song(out.parent, out.name)
    duration = summary["duration_sec"]
    plots = out / "plots"
    plots.mkdir(exist_ok=True)
    beat_dur = 60.0 / summary["bpm"] if summary["bpm"] > 0 else 0.5

    # lazy audio loader — first caller pays the decode cost, the rest reuse
    _y_box = [y]

    def need_y() -> np.ndarray:
        if _y_box[0] is None:
            t0 = time.perf_counter()
            ya, _ = load_audio(src, sr=SR, mono=True)
            _y_box[0] = ya
            print(f"  [timing] load_audio: {time.perf_counter() - t0:.2f}s")
        return _y_box[0]

    src_mt = src.stat().st_mtime if src.exists() else 0.0

    def plot_fresh(name: str) -> bool:
        p = plots / name
        return p.exists() and p.stat().st_mtime >= src_mt

    # (waveform.png and stems_waveforms.png are now rendered interactively by wavesurfer.js in-browser)

    # 2. chord strip — cheap-ish (just bars), but skip if up to date
    merged = _merge_short_chords(chords, min_dur=0.4)
    if not plot_fresh("chords.png"):
        t0 = time.perf_counter()
        fig, ax = plt.subplots(figsize=(16, 2.2), dpi=110)
        for c in merged:
            w = c["end"] - c["start"]
            ax.barh(0, w, left=c["start"], height=1.0, color=_chord_color(c["chord"]), edgecolor="white", linewidth=0.3)
            if w > 1.5:
                ax.text(
                    c["start"] + w / 2, 0, _sharp(c["chord"]), ha="center", va="center", fontsize=8, color="#1d1d1f"
                )
        ax.set_xlim(0, duration)
        ax.set_ylim(-0.5, 0.5)
        ax.set_yticks([])
        _apply_mss(ax)
        ax.set_title(f"{len(merged)} chord changes")
        fig.tight_layout()
        fig.savefig(plots / "chords.png", bbox_inches="tight", transparent=True)
        plt.close(fig)
        print(f"  [timing] plot chords: {time.perf_counter() - t0:.2f}s")

    # 3. chromagram — needs y, expensive (chroma_cqt)
    if not plot_fresh("chromagram.png"):
        t0 = time.perf_counter()
        fig, ax = plt.subplots(figsize=(16, 3), dpi=110)
        chroma = librosa.feature.chroma_cqt(y=need_y(), sr=sr, hop_length=2048)
        img = librosa.display.specshow(
            chroma, y_axis="chroma", x_axis="time", sr=sr, hop_length=2048, ax=ax, cmap="magma"
        )
        fig.colorbar(img, ax=ax)
        _apply_mss(ax)
        ax.set_title("Pitch class energy over time")
        fig.tight_layout()
        fig.savefig(plots / "chromagram.png", bbox_inches="tight", transparent=True)
        plt.close(fig)
        print(f"  [timing] plot chromagram: {time.perf_counter() - t0:.2f}s")

    # 4. energy (RMS) + spectral centroid (brightness) over time
    if not plot_fresh("energy.png"):
        t0 = time.perf_counter()
        hop = 2048
        ya = need_y()
        rms = librosa.feature.rms(y=ya, hop_length=hop)[0]
        rms_db = librosa.amplitude_to_db(rms, ref=np.max)
        centroid = librosa.feature.spectral_centroid(y=ya, sr=sr, hop_length=hop)[0]
        t_frames = librosa.frames_to_time(np.arange(len(rms)), sr=sr, hop_length=hop)
        fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(16, 4), dpi=110, sharex=True)
        ax1.plot(t_frames, rms_db, color="#e35d6a", linewidth=1.1)
        ax1.fill_between(t_frames, rms_db, rms_db.min(), color="#e35d6a", alpha=0.15)
        ax1.set_ylabel("Loudness (dB)")
        ax1.set_title("Loudness and brightness over time")
        ax1.grid(True, alpha=0.15, linewidth=0.5)
        ax2.plot(t_frames, centroid, color="#6a8de3", linewidth=1.1)
        ax2.fill_between(t_frames, centroid, 0, color="#6a8de3", alpha=0.15)
        ax2.set_ylabel("Brightness (Hz)")
        ax2.set_xlim(0, duration)
        ax2.grid(True, alpha=0.15, linewidth=0.5)
        _apply_mss(ax2)
        fig.tight_layout()
        fig.savefig(plots / "energy.png", bbox_inches="tight", transparent=True)
        plt.close(fig)
        print(f"  [timing] plot energy: {time.perf_counter() - t0:.2f}s")

    # 5. tempogram (rhythmic structure)
    if not plot_fresh("tempogram.png"):
        t0 = time.perf_counter()
        fig, ax = plt.subplots(figsize=(16, 3), dpi=110)
        tempogram = librosa.feature.tempogram(y=need_y(), sr=sr, hop_length=512)
        librosa.display.specshow(tempogram, sr=sr, hop_length=512, x_axis="time", y_axis="tempo", ax=ax, cmap="magma")
        _apply_mss(ax)
        ax.set_title("Rhythmic energy by tempo over time")
        fig.tight_layout()
        fig.savefig(plots / "tempogram.png", bbox_inches="tight", transparent=True)
        plt.close(fig)
        print(f"  [timing] plot tempogram: {time.perf_counter() - t0:.2f}s")

    # chord progression, merged with lyrics into a lead-sheet view (rendered below)
    prog = _chord_progression_summary(merged, beat_dur)

    def _chord_chip(entry: dict) -> str:
        notes_attr = " ".join(entry["notes"])
        return (
            f'<span class="chord" data-notes="{notes_attr}" data-chord="{entry["chord"]}" '
            f'data-start="{entry["start"]:.3f}" data-end="{entry["start"] + entry["duration"]:.3f}" '
            f'title="{_beats_label(entry["beats"])}">{_sharp(entry["chord"])}</span>'
        )

    # tempo: a fast reading is often double time, so offer the half as well
    bpm = summary["bpm"]
    tempo_sub = f"or {bpm / 2:.0f} BPM" if bpm > 140 else ""

    # write HTML
    key = summary["key"]["key"]
    alt_keys = [_sharp(a["key"]) for a in summary["key"].get("alternatives", [])[1:3]]
    key_sub = f"Could also be {' or '.join(alt_keys)}" if alt_keys else ""
    n_distinct_chords = len({c["chord"] for c in merged})
    midi_files = sorted((out / "midi").glob("*.mid"))

    def _midi_engine(name: str) -> str:
        if name.endswith("_basic_pitch.mid"):
            return "basic-pitch"
        if name == "mix_dettato.mid":
            return "dettato"
        if name.endswith("_muscriptor.mid"):  # reports made before Dettato
            return "muscriptor"
        return "pyin" if name == "bass.mid" else "midi"

    midi_rows = []
    for m in midi_files:
        pm = None
        try:
            pm = pretty_midi.PrettyMIDI(str(m))
            notes_str = f"{sum(len(i.notes) for i in pm.instruments):,}"
        except Exception:
            notes_str = "?"
        engine = _midi_engine(m.name)
        multitrack = engine in {"dettato", "muscriptor"}
        track = "mix" if multitrack else m.stem.removesuffix("_basic_pitch")
        color = stem_colors.get(f"{track}.wav", "#a09c92")
        midi_rows.append(
            f'<tr><td class="midi-track"><span class="midi-dot" style="background:{color}"></span>{track}</td>'
            f'<td class="midi-engine">{engine}</td>'
            f'<td class="midi-notes">{notes_str}</td>'
            # break long file names after an underscore, not mid-word, on narrow screens
            f'<td><a href="midi/{m.name}" download="{escape(names.track_name(song, f"{track} {engine} MIDI"))}.mid">&#10515;&nbsp;{m.name.replace("_", "_<wbr>")}</a></td></tr>'
        )
        if pm is not None and multitrack:
            insts = sorted(pm.instruments, key=lambda i: -len(i.notes))
            shown = insts if engine == "dettato" else [i for i in insts if len(i.notes) >= 20]
            for inst in shown:
                label = (
                    "drums"
                    if inst.is_drum
                    else (inst.name or pretty_midi.program_to_instrument_name(inst.program)).lower()
                )
                midi_rows.append(
                    f'<tr class="midi-sub"><td class="midi-track">&#8627; {escape(label)}</td>'
                    f'<td class="midi-engine"></td>'
                    f'<td class="midi-notes">{len(inst.notes):,}</td><td></td></tr>'
                )
            hidden = len(insts) - len(shown)
            if hidden:
                midi_rows.append(
                    f'<tr class="midi-sub"><td class="midi-track">&#8627; +{hidden} minor track(s) &lt;20 notes</td>'
                    f'<td class="midi-engine"></td><td class="midi-notes"></td><td></td></tr>'
                )
    midi_rows_html = "".join(midi_rows) or '<tr><td colspan="4" class="midi-engine">(no MIDI extracted)</td></tr>'
    # custom stem order: rhythm section first, then leads, then catch-all
    _stem_order = ["drums", "vocals", "bass", "guitar", "piano", "other", "crackle"]
    stem_files = sorted(
        Path(summary["stems_dir"]).glob("*.wav"),
        key=lambda p: (_stem_order.index(p.stem) if p.stem in _stem_order else len(_stem_order), p.stem),
    )
    stems_rel = os.path.relpath(summary["stems_dir"], start=out)

    def _data_row(href: str, name: str, what: str) -> str:
        return f'        <li><a href="{href}">{escape(name)}</a><span class="data-what">{what}</span></li>\n'

    stem_link_lis = "".join(
        _data_row(f"{stems_rel}/{s.name}", s.name, f"{s.stem.capitalize()} stem") for s in stem_files
    )
    lyric_link_li = (
        _data_row("lyrics.json", "lyrics.json", "Lyrics with timings") if (out / "lyrics.json").exists() else ""
    )
    stem_descriptions = {
        "vocals.wav": "isolated vocals",
        "drums.wav": "drum kit only",
        "bass.wav": "bassline",
        "guitar.wav": "guitar parts",
        "piano.wav": "piano / keys",
        "other.wav": "everything else",
        "crackle.wav": "clicks and hiss taken off the record",
    }
    # audio-derived data (sections + main/stem peaks). this is the expensive bit
    # to recompute on every HMR rebuild, so cache it keyed on src/stem mtimes.
    cached = _load_ws_cache_if_fresh(out, src, stem_files)
    if cached is None:
        t0 = time.perf_counter()
        if sections is None:
            sections = _detect_song_sections(need_y(), sr, n_sections=8)
        print(f"  [timing] _detect_song_sections: {time.perf_counter() - t0:.2f}s")
        peaks = _compute_peaks(need_y(), n=2400)
        scale = max(peaks) or 1.0
        cached = {"sections": sections, "main_peaks": [round(p / scale, 4) for p in peaks]}
    sections = cached["sections"] or []
    main_peaks = cached["main_peaks"]
    # Older caches scaled each stem independently. Keep the mix and sections.
    if "shared_stems" not in cached or cached["shared_stems"].keys() != {s.stem for s in stem_files}:
        t0 = time.perf_counter()
        stems_peaks = {}
        for s in stem_files:
            ys, _ = librosa.load(str(s), sr=8000, mono=True)
            name = s.name.replace(".wav", "")
            stems_peaks[name] = {
                "peaks": _compute_peaks(ys, n=1400),
                "duration": float(len(ys) / 8000),
            }
        scale = max((max(sp["peaks"]) for sp in stems_peaks.values()), default=0.0) or 1.0
        for sp in stems_peaks.values():
            sp["peaks"] = [round(p / scale, 4) for p in sp["peaks"]]
        cached.pop("stems", None)
        cached["shared_stems"] = stems_peaks
        cached["levels"] = _stem_levels(stem_files)
        print(f"  [timing] peaks and levels ({len(stem_files)} stems): {time.perf_counter() - t0:.2f}s")
        _save_ws_cache(out, cached)
    stems_peaks = cached["shared_stems"]
    levels = cached["levels"]
    quiet_cutoff = max(levels.values(), default=0.0) - BLEED_DB

    stems_data = []
    for s in stem_files:
        name = s.name.replace(".wav", "")
        sp = stems_peaks[name]
        stems_data.append(
            {
                "name": name,
                "label": name,
                "desc": stem_descriptions.get(s.name, ""),
                "url": f"{stems_rel}/{s.name}",
                "color": stem_colors.get(s.name, "#5b8def"),
                "peaks": sp["peaks"],
                "duration": sp["duration"],
            }
        )
    # load sample manifest(s) from the chop tool (if it has run)
    samples_dir = out / "samples"
    sample_data = []
    phase_votes: list[int] = []  # which beat starts a bar, from the bar lines the chop used
    beat_arr = np.asarray(beats, dtype=float)
    try:
        idx = json.loads((samples_dir / "index.json").read_text())
        for s in idx.get("samples", []):
            for d in s.get("downbeats_in_sample") or []:
                if beat_arr.size:
                    t = float(s.get("start_sec", 0)) + float(d["offset_sec"])
                    phase_votes.append(int(np.argmin(np.abs(beat_arr - t))) % 4)
        for s in idx.get("samples", []):
            sample_data.append(
                {
                    "file": s["file"],
                    "url": f"samples/{s['file']}",
                    "filename": names.library_file(song, s),
                    "stem": s["stem"],
                    "mode": s["mode"],
                    "start": round(float(s.get("start_sec", 0)), 3),
                    "dur": round(float(s.get("dur_sec", 0)), 3),
                    "bars": s.get("bars"),
                    "beats": s.get("beats"),
                    # how Cipher found it: curated, more, whole, like or dig
                    "origin": s.get("added_by") or "curated",
                    "like_of": s.get("like_of"),
                    "generation": s.get("generation") or 1,  # which cut of the song (see lineage.py)
                    "recut_of": s.get("recut_of"),  # the older starred sample this is a new version of
                    "note": s.get("note"),  # drum hits and stabs with a steady pitch
                }
            )
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"  [warn] failed to load samples manifest: {e}")

    n_samples_count = len(sample_data)
    downbeat_phase = max(range(4), key=phase_votes.count) if phase_votes else 0

    ws_data = {
        "main": {
            # relative to the report dir; src usually lives in media/
            "url": os.path.relpath(src, start=out).replace(os.sep, "/"),
            "peaks": main_peaks,
            "duration": duration,
        },
        "sections": sections,
        "stems": stems_data,
        "stem_colors": {k.replace(".wav", ""): v for k, v in stem_colors.items()},
        "section_palette": section_palette,
        "samples": sample_data,
        "slug": slugify(src.name),
        # the beat grid, for the Beats toggle on the song waveform: every beat, with bars
        # starting on beats[downbeat_phase::4] (the same 4/4 grid the samples were cut on)
        "beats": [round(b, 3) for b in beats],
        "downbeat_phase": downbeat_phase,
    }
    # "</" can't appear inside a <script> block, or a title or lyric could end it early
    ws_data_json = json.dumps(ws_data, separators=(",", ":")).replace("</", "<\\/")

    # interactive stem players (wavesurfer mounts into these divs)
    dl_icon = (
        '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M8 2 V10.5 M4.5 7.5 L8 11 L11.5 7.5 M3 13.5 H13" '
        'fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    more_icon = (
        '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="3.5" cy="8" r="1.3"/>'
        '<circle cx="8" cy="8" r="1.3"/><circle cx="12.5" cy="8" r="1.3"/></svg>'
    )
    stem_blocks = "".join(
        f'    <div class="stem{" quiet" if levels[s["name"]] < quiet_cutoff else ""}" data-name="{s["name"]}">'
        f'<button class="ws-play" data-target="stem-{s["name"]}" aria-label="play {s["name"]}" aria-pressed="false"><svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path class="play-icon" d="M3 2 L13 8 L3 14 Z"/><path class="pause-icon" d="M3 2 H6 V14 H3 Z M10 2 H13 V14 H10 Z" style="display:none"/></svg></button>'
        f'<div class="stem-meta"><div class="stem-label">{s["label"]}</div><div class="stem-status" aria-live="polite"></div></div>'
        f'<div class="stem-ws" id="ws-stem-{s["name"]}"></div>'
        f'<div class="stem-time" id="time-stem-{s["name"]}">0:00</div>'
        f'<div class="stem-acts">'
        f'<a class="icon-btn" href="{s["url"]}" download="{escape(names.track_name(song, f"{s['name']} stem"))}.wav" title="Download {s["name"].capitalize()} as WAV" aria-label="Download {s["name"]} as WAV">{dl_icon}</a>'
        f"{'' if s['name'] == 'crackle' else _stem_menu(s['name'], more_icon)}"
        f"</div>"
        f"</div>\n"
        for s in stems_data
    )

    leadsheet_rows = _build_leadsheet(lyrics, prog)
    if leadsheet_rows:
        _ls_parts: list[str] = []
        for r in leadsheet_rows:
            row_classes = "ls-row" + (" ls-instr" if r["kind"] == "instr" else "")
            time_lbl = _fmt_mss(r["time"])
            if r["kind"] == "lyric" and r["lyric"].get("words"):
                # lead-sheet style: each chord sits over the word being sung when it starts
                words = r["lyric"]["words"]
                over: dict[int, list[dict]] = {}
                for c in r["chords"]:
                    k = max((i for i, w in enumerate(words) if w["start"] <= c["start"]), default=0)
                    over.setdefault(k, []).append(c)
                parts = []
                for i, w in enumerate(words):
                    if i not in over:
                        parts.append(escape(w["w"]))
                        continue
                    # make the word at least as wide as its chord names so neighbours don't collide
                    width = sum(len(_sharp(c["chord"])) + 1 for c in over[i])
                    chips = "".join(_chord_chip(c) for c in over[i])
                    parts.append(
                        f'<span class="ls-w" style="--cw:{width}"><span class="ls-over">{chips}</span>'
                        f"{escape(w['w'])}</span>"
                    )
                cls = "ls-lyric ls-words" + (" has-chords" if over else "")
                body = f'<div class="{cls}">{" ".join(parts)}</div>'
            elif r["kind"] == "lyric":
                # no word timings (older transcripts): space chords along the line by time.
                # The line box shrinks to the text, so the chords spread over the words.
                lyr_start = r["lyric"]["start"]
                lyr_end = r["lyric"].get("end", lyr_start + 4)
                span = max(lyr_end - lyr_start, 0.5)
                chip_parts = []
                for c in r["chords"]:
                    frac = max(0.0, min(0.95, (c["start"] - lyr_start) / span))
                    notes_attr = " ".join(c["notes"])
                    chip_parts.append(
                        f'<span class="chord chord-pos" style="left:{frac * 100:.1f}%" '
                        f'data-notes="{notes_attr}" data-chord="{c["chord"]}" '
                        f'data-start="{c["start"]:.3f}" data-end="{c["start"] + c["duration"]:.3f}" '
                        f'title="{_beats_label(c["beats"])}">{_sharp(c["chord"])}</span>'
                    )
                chips_html = "".join(chip_parts)
                body = (
                    f'<div class="ls-fit"><div class="ls-chords ls-chords-aligned">{chips_html}</div>'
                    f'<div class="ls-lyric">{escape(r["lyric"]["text"])}</div></div>'
                )
            else:
                chips = " → ".join(_chord_chip(c) for c in r["chords"]) if r["chords"] else "No chords"
                body = f'<div class="ls-chords">{chips}</div>'
            _ls_parts.append(
                f'<div class="{row_classes}" data-start="{r["time"]:.3f}" data-end="{r["end"]:.3f}">'
                f'<div class="ls-time">{time_lbl}</div><div class="ls-body">{body}</div></div>'
            )
        prog_html = "".join(_ls_parts)
    else:
        prog_html = "(no chords detected)"
    sections_html = (
        "".join(
            f'<button class="sect-btn" data-start="{s["start"]:.3f}" data-end="{s["end"]:.3f}" '
            f'style="--sc:{section_palette[i % len(section_palette)]}" '
            f'title="play from {_fmt_mss(s["start"])}">'
            f'<span class="sect-dot" aria-hidden="true"></span>'
            f'<span class="sect-name">{s["label"]}</span>'
            f'<span class="sect-time">{_fmt_mss(s["start"])}</span>'
            f"</button>"
            for i, s in enumerate(sections)
        )
        or "(none)"
    )

    # at-a-glance strip under the stats: plain tags, then each section's main chords, with
    # sections that share them together. A click scrolls to that spot in Chords & Lyrics.
    groups = _section_progressions(sections, prog, duration)
    lyric_words = sum(len((seg.get("text") or "").split()) for seg in lyrics) if lyrics is not None else None
    tags_html = "".join(
        f'<span class="tag">{escape(t)}</span>'
        for t in _song_tags(levels, key, bpm, n_distinct_chords, groups, lyric_words)
    )

    def _group_item(g: dict) -> str:
        dots = "".join(
            f'<span class="ps-sect" style="--sc:{section_palette[i % len(section_palette)]}">'
            f"{escape(str(sections[i]['label']))}</span>"
            for i in g["sections"]
        )
        chords = " ".join(_sharp(c) for c in g["chords"]) + (" ↻" if g["loops"] else "")
        hint = "these chords loop" if g["loops"] else "its main chords"
        return (
            f'<button type="button" class="ps-item" data-start="{g["start"]:.3f}" '
            f'title="{_fmt_mss(g["start"])}, {hint}. Show it in Chords &amp; Lyrics">'
            f'<span class="ps-sects">{dots}</span><span class="ps-chords">{escape(chords)}</span></button>'
        )

    prog_summary_html = "".join(_group_item(g) for g in groups[:6])
    if prog_summary_html:
        prog_summary_html += '<a class="ps-all" href="#sec-chords">All chords ↓</a>'

    # the YouTube id in the file name means nothing to a reader, so the title leaves it out
    title_html = escape(display_title(src.stem))

    # section explainers, surfaced via (i) popovers instead of inline prose
    info_shape = "The whole recording at a glance. Click anywhere on the waveform to jump there. The colored bands are the sections Cipher found."
    info_stems = (
        f"All stems share one waveform scale. Dimmed stems are more than {BLEED_DB:g} dB quieter than the loudest "
        "stem. You can still play them. Playing the full song pauses the stems, and the other way round."
    )
    info_midi = "<code>bass.mid</code> follows the bass line note by note. <code>&lt;stem&gt;_basic_pitch.mid</code> transcribes every note in that stem, at the song's tempo."
    info_midi += " Full adds <code>mix_dettato.mid</code> with separate instrument and drum tracks at the song's tempo."
    info_chords = (
        "Chords across the song. The color stands for the root note; major chords are brighter, minor chords softer."
    )
    info_voicings = (
        "Click a chord to hear the song from there and see its notes on the keyboard. "
        "Hover a chord to see how many beats it lasts."
    )
    info_samples = (
        "A few samples per song: distinct drum hits, the main drum loop and the best phrases "
        "from the other stems. Click a card to play it; loops repeat until you click again. "
        "<b>Similar</b> cuts other takes that sound like that sample. In a stem's menu above, "
        "<b>Cut More Samples</b> cuts a few more and <b>Use Whole Stem as Sample</b> cuts all of it into 2-bar pieces. "
        "Full Screen adds arrow-key browsing."
    )
    info_chroma = "How strongly each of the 12 notes sounds over time. Bright rows show which notes dominate; the brightest one is often the key."
    info_energy = "Top: loudness in decibels, where peaks mark the big moments. Bottom: brightness in Hz, which rises with cymbals, distortion and sharp vocals."
    info_tempo = "Rhythmic energy at each tempo over time. The brightest band is the song's tempo; fainter bands at half and double speed are normal. Wobbles mean the tempo drifts."

    # report_template.html holds the full page (CSS/JS editable as CSS/JS);
    # @@token@@ markers are replaced below; .replace hits every occurrence
    subs = {
        "@@src_stem@@": escape(display_title(src.stem)),
        "@@favicon_svg@@": str(FAVICON_SVG),
        "@@title_plain@@": escape(display_title(src.stem)),
        "@@sharp_key@@": str(_sharp(key)),
        "@@bpm@@": format(bpm, ".0f"),
        "@@fmt_mss_duration@@": str(_fmt_mss(duration)),
        "@@old_record_checked@@": "checked" if summary.get("old_record") else "",
        "@@old_record_hint@@": (
            '<p class="old-hint">This sounds like an old record. Tick <b>Old record</b> and analyze it again to '
            "take off clicks and hiss.</p>"
            if summary.get("old_record_likely") and not summary.get("old_record")
            else ""
        ),
        "@@reanalyze_src_attr@@": str(summary["input"].replace("&", "&amp;").replace('"', "&quot;")),
        "@@cover_img@@": str(
            f'<img class="mast-art" src="{cover.name}" alt="Cover art for {title_html}">' if cover else ""
        ),
        "@@title_html@@": str(title_html),
        "@@key_sub@@": escape(key_sub),
        "@@tempo_sub@@": tempo_sub,
        "@@n_distinct_chords@@": str(n_distinct_chords),
        "@@len_merged@@": str(len(merged)),
        "@@n_samples_count@@": format(n_samples_count, ","),
        "@@info_info_shape@@": str(_info(info_shape)),
        "@@sections_html@@": str(sections_html),
        "@@tags_html@@": tags_html,
        "@@prog_summary_html@@": prog_summary_html,
        "@@info_info_stems@@": str(_info(info_stems)),
        "@@stem_blocks@@": str(stem_blocks),
        "@@info_info_samples@@": str(_info(info_samples)),
        "@@info_info_voicings@@": str(_info(info_voicings)),
        "@@prog_html@@": str(prog_html),
        "@@info_info_chords@@": str(_info(info_chords)),
        "@@info_info_chroma@@": str(_info(info_chroma)),
        "@@info_info_energy@@": str(_info(info_energy)),
        "@@info_info_tempo@@": str(_info(info_tempo)),
        "@@info_info_midi@@": str(_info(info_midi)),
        "@@src_name@@": str(src.name),
        "@@src_rel_url@@": os.path.relpath(src, start=out).replace(os.sep, "/"),
        "@@stem_link_lis@@": str(stem_link_lis),
        "@@lyric_link_li@@": str(lyric_link_li),
        "@@midi_rows@@": midi_rows_html,
        "@@ws_data_json@@": str(ws_data_json),
    }
    html = (Path(__file__).parent / "report_template.html").read_text()
    for token, value in subs.items():
        html = html.replace(token, value)
    (out / "report.html").write_text(html)
    print(f"  [timing] render_report total: {time.perf_counter() - t_render_start:.2f}s")


def render_report_from_cache(out: Path) -> str | None:
    """Poor-man HMR: re-render report.html using cached intermediates on disk
    (analysis.json, chords.json, beats.txt, lyrics.json, original audio file).
    Returns the new HTML string, or None if the cache isn't populated yet."""
    summary_path = out / "analysis.json"
    if not summary_path.exists():
        return None
    summary = json.loads(summary_path.read_text())
    root = DATA_ROOT
    # shared with serve.py: prefers a repo-local copy so the report's relative
    # audio URLs stay serveable
    src = resolve_stored_input(summary["input"], root)
    if src is None:
        return None
    summary["input"] = str(src)  # keep the report's reanalyze form pointing at the live copy
    # same preference for stems_dir
    sd = Path(summary["stems_dir"])
    if not sd.is_relative_to(root) or not sd.is_dir():
        candidate = stem_folder(src.stem)
        if candidate.is_dir():
            summary["stems_dir"] = str(candidate)
    chords_path = out / "chords.json"
    chords = json.loads(chords_path.read_text()) if chords_path.exists() else []
    beats_path = out / "beats.txt"
    beats = [float(x) for x in beats_path.read_text().split()] if beats_path.exists() else []
    lyrics = None
    lyrics_path = out / "lyrics.json"
    if lyrics_path.exists():
        lyrics_data = json.loads(lyrics_path.read_text())
        lyrics = lyrics_data if isinstance(lyrics_data, list) else lyrics_data.get("segments")
    # lyrics.json from before word timings: re-read them from whisperkit's own report
    raw_whisper = out / "lyrics" / "vocals.json"
    if lyrics and not any(seg.get("words") for seg in lyrics) and raw_whisper.exists():
        lyrics = parse_whisper(raw_whisper)
    cover = next((out / c for c in ("cover.jpg", "cover.svg") if (out / c).exists()), None)
    # pass y=None so render_report only loads audio if it actually needs it
    # (i.e. ws_cache.json is stale or a plot png is older than the source)
    render_report(out, src, None, SR, summary, chords, beats, lyrics, cover)
    return (out / "report.html").read_text()


def download_youtube(url: str, target_dir: Path) -> tuple[Path, str]:
    """Download audio from a YouTube (or other yt-dlp-supported) URL into target_dir. Returns the
    resulting file path and the main artist the upload credits ("" when it doesn't say)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    # use yt-dlp via its CLI for consistent behavior with --print after-download
    template = str(target_dir / "%(title)s [%(id)s].%(ext)s")
    print(f"  yt-dlp ← {url}")
    # extract just audio; webm or m4a depending on source. also grab the thumbnail.
    try:
        result = subprocess.run(
            [
                "uv",
                "run",
                "yt-dlp",
                "-f",
                "bestaudio",
                "--write-thumbnail",
                "--convert-thumbnails",
                "jpg",
                "-o",
                template,
                "--print",
                "after_move:%(filepath)s\t%(artists.0|)s",
                "--no-simulate",
                url,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as e:
        # yt-dlp's real error (age-gated, geo-blocked, 403…) is on stderr — show it
        sys.exit(f"yt-dlp failed (rc={e.returncode}):\n{(e.stderr or '').strip()[-2000:]}")
    lines = [ln for ln in result.stdout.strip().splitlines() if ln.strip()]
    if not lines:
        sys.exit(f"yt-dlp printed no output path for {url}")
    path, _, performer = lines[-1].partition("\t")
    return Path(path).resolve(), performer.strip()


def _youtube_id(name: str) -> str | None:
    """Pull a YouTube ID out of a filename like 'Title [abcDEF12345].mp3'."""
    m = re.search(r"\[([A-Za-z0-9_-]{11})\]", name)
    return m.group(1) if m else None


def _fetch_youtube_thumb(video_id: str, dest: Path) -> bool:
    """Try maxres → hq YouTube thumbnail. Returns True on success."""
    import urllib.error
    import urllib.request

    for variant in ("maxresdefault", "hqdefault"):
        url = f"https://i.ytimg.com/vi/{video_id}/{variant}.jpg"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = r.read()
            if len(data) > 1000:  # hqdefault always exists; 404s come back as ~1KB grey placeholder
                dest.write_bytes(data)
                return True
        except urllib.error.URLError, TimeoutError, OSError:
            continue
    return False


def _key_to_color(key: str) -> tuple[str, str]:
    """Map a key like 'G# major' / 'F minor' to two hex colors for the generative cover gradient."""
    root = key.split()[0]
    idx = PITCH_CLASSES.index(root) if root in PITCH_CLASSES else 0
    hue = (idx * 30) % 360  # 12 keys → 12 hues around the wheel
    is_minor = "minor" in key
    sat1, sat2 = (45, 65) if is_minor else (60, 80)
    light1, light2 = (38, 22) if is_minor else (55, 30)
    return f"hsl({hue}, {sat1}%, {light1}%)", f"hsl({(hue + 35) % 360}, {sat2}%, {light2}%)"


def _generative_cover_svg(seed: str, key: str, bpm: float) -> str:
    """Deterministic generative cover art derived from the song's title, key, and bpm."""
    import hashlib

    h = hashlib.sha256(seed.encode()).digest()
    rand = [b / 255.0 for b in h]  # 32 deterministic floats in [0, 1]
    c1, c2 = _key_to_color(key)
    n_rings = max(4, min(12, int(round(bpm / 12))))  # 80bpm→7 rings, 140bpm→12, etc.
    cx, cy = 300 + (rand[0] - 0.5) * 60, 300 + (rand[1] - 0.5) * 60

    rings = []
    for i in range(n_rings):
        r = 40 + i * (220 / n_rings) + rand[2 + i] * 12
        opacity = 0.18 + rand[14 + i % 16] * 0.32
        stroke_w = 1 + rand[20 + i % 12] * 3.5
        offset = (rand[8 + i % 10] - 0.5) * 30
        rings.append(
            f'<circle cx="{cx + offset:.1f}" cy="{cy - offset:.1f}" r="{r:.1f}" '
            f'fill="none" stroke="white" stroke-opacity="{opacity:.2f}" stroke-width="{stroke_w:.1f}"/>'
        )

    # a few accent dots in the corners
    dots = []
    for i in range(6):
        x = 30 + rand[i] * 540
        y = 30 + rand[31 - i] * 540
        r = 2 + rand[(i * 3) % 32] * 6
        dots.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" fill="white" fill-opacity="0.55"/>')

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 600" width="600" height="600">
  <defs>
    <linearGradient id="bg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="{c1}"/>
      <stop offset="100%" stop-color="{c2}"/>
    </linearGradient>
  </defs>
  <rect width="600" height="600" fill="url(#bg)"/>
  {"".join(rings)}
  {"".join(dots)}
</svg>"""


def _ensure_cover(src: Path, out_dir: Path, key: str, bpm: float) -> Path | None:
    """Get a cover image for the song. Tries, in order:
      1. an existing image co-located with the source (jpg/png/webp from yt-dlp)
      2. fetching directly from i.ytimg.com using the YouTube ID in the filename
      3. a deterministic generative SVG fallback
    Returns the path to cover.{jpg,svg} in out_dir, or None if everything failed."""
    target_jpg = out_dir / "cover.jpg"
    if target_jpg.exists():
        return target_jpg
    target_svg = out_dir / "cover.svg"

    # 1. co-located image (yt-dlp writes <title> [<id>].jpg next to the audio)
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        candidate = src.with_suffix(ext)
        if candidate.exists():
            shutil.copy2(candidate, target_jpg)
            return target_jpg

    # 2. youtube thumbnail by ID
    vid = _youtube_id(src.name)
    if vid and _fetch_youtube_thumb(vid, target_jpg):
        return target_jpg

    # 3. generative fallback — always succeeds
    target_svg.write_text(_generative_cover_svg(src.stem, key, bpm))
    return target_svg


def main(input_path: str, profile: str = "standard", old: bool = False):
    if profile not in {"quick", "standard", "full"}:
        raise ValueError(f"Unknown analysis profile: {profile}")
    emit("starting", 1, "Preparing analysis", source=input_path, profile=profile)
    # if it's a URL, download first
    if input_path.startswith(("http://", "https://")):
        emit("download", 3, "Downloading audio")
        print(f"→ downloading: {input_path}")
        if page := pd2027.canonical_url(input_path):
            src, performer = pd2027.download(page, DATA_ROOT / "media")
        else:
            src, performer = download_youtube(input_path, DATA_ROOT / "media")
        print(f"→ saved: {src.name}")
    else:
        src, performer = Path(input_path).resolve(), ""
    if not src.exists():
        sys.exit(f"file not found: {src}")
    slug = slugify(src.name)
    out = DATA_ROOT / "analysis" / slug
    out.mkdir(parents=True, exist_ok=True)
    (out / "midi").mkdir(exist_ok=True)

    print(f"→ analyzing: {src.name}")
    print(f"→ output:    {out}/")

    # 1. stems
    emit("stems", 10, "Separating 6 stems", slug=slug)
    likely = old_record.likely(src)
    if old:
        print("→ old record mode: cleaning clicks and hiss first")
    elif likely:
        print("→ this sounds like an old record: try old record mode")
    print("\n[1/5] stem separation…")
    stems_root = DATA_ROOT / "analysis" / "stems"
    stem_dir = run_stems(src, stems_root, old)
    bass_wav = stem_dir / "bass.wav"
    vocals_wav = stem_dir / "vocals.wav"

    # whisperkit and basic-pitch are subprocesses, so threads just wait on them
    # while this thread does the librosa work.
    background = ThreadPoolExecutor(max_workers=2)
    # Lyrics only need the vocals stem, so start them now; joined before the report.
    lyrics_job = None
    if profile != "quick" and vocals_wav.exists():
        lyrics_job = background.submit(transcribe_vocals, vocals_wav, out / "lyrics")

    # 2. load audio once for librosa analysis
    emit("audio", 46, "Reading and measuring the source audio")
    print("\n[2/5] loading audio for analysis…")
    y, sr = load_audio(src, sr=SR, mono=True)
    duration = float(librosa.get_duration(y=y, sr=sr))
    print(f"  duration: {duration:.1f}s, sr: {sr}")

    # 3. key + beat grid
    emit("music", 52, "Detecting the key and the beat grid")
    print("\n[3/5] key, beat grid…")
    key_info = detect_key(y, sr)
    import beats as beat_grid  # lazy: pulls in torch, which serve.py never needs

    tempo_info = beat_grid.track(src, y, sr)
    print(f"  key: {key_info['key']} (conf {key_info['confidence']:.2f})")
    agree = "" if tempo_info["agreement"] is None else f", trackers agree {tempo_info['agreement']:.0%}"
    print(f"  bpm: {tempo_info['bpm']:.1f}, beats: {len(tempo_info['beats'])}, grid from {tempo_info['grid']}{agree}")
    (out / "beats.txt").write_text("\n".join(f"{t:.4f}" for t in tempo_info["beats"]))
    (out / "beats_raw.txt").unlink(missing_ok=True)  # the old tracker's grid, before it was snapped to the hits

    # cover art: youtube thumbnail or deterministic generative fallback
    cover = _ensure_cover(src, out, key_info["key"], tempo_info["bpm"])
    if cover:
        print(f"  cover: {cover.name}")

    # 4. chord progression
    emit("chords", 59, "Detecting the chord progression")
    print("\n[4/5] chord progression…")
    chords = detect_chords(y, sr)
    (out / "chords.json").write_text(json.dumps(chords, indent=2))
    print(f"  {len(chords)} chord segments")

    # 5. MIDI: bass (pyin) + full (basic pitch)
    emit("midi", 65, "Transcribing MIDI")
    print("\n[5/5] MIDI transcription…")
    bp_job = None
    if profile != "quick":
        bp_job = background.submit(run_basic_pitch, stem_dir, out / "midi", tempo_info["bpm"])
    if bass_wav.exists():
        n_notes = bass_to_midi(bass_wav, out / "midi" / "bass.mid", bpm=tempo_info["bpm"])
        print(f"  bass.mid: {n_notes} notes")
    else:
        print(f"  [skip] no bass stem at {bass_wav}")
    if bp_job is not None:
        try:
            bp_midis = bp_job.result()
            print(f"  basic-pitch: {', '.join(m.name for m in bp_midis) or 'no pitched stems'}")
        except Exception as e:
            print(f"  [warn] basic-pitch failed: {e}")
    else:
        print("  [skip] basic-pitch disabled by quick profile")
    if profile == "full":
        try:
            emit("midi", 70, "Transcribing instruments and drums with Dettato")
            mix_midi = out / "midi" / "mix_dettato.mid"
            mix_midi.unlink(missing_ok=True)
            transcribe_mix(src, tempo_info["bpm"]).write(str(mix_midi))
            print(f"  dettato: {mix_midi.name}")
        except Exception as e:
            print(f"  [warn] dettato failed: {e}")

    # summary
    summary = {
        "input": str(src),
        # Analyze Again starts from the local file, so keep what the download said
        "performer": performer or names.load_song(out.parent, slug).performer,
        "duration_sec": duration,
        "key": key_info,
        "bpm": tempo_info["bpm"],
        "n_beats": len(tempo_info["beats"]),
        # which beat (0-3) starts the bars, from the beat tracker's downbeats; chop.py cuts bars from it
        "downbeat_phase": tempo_info["downbeat_phase"],
        "beat_grid": {k: tempo_info[k] for k in ("grid", "agreement", "review")},
        "n_chord_segments": len(chords),
        "stems_dir": str(stem_dir),
        "profile": profile,
        "old_record": old,
        "old_record_likely": likely,
        "pipeline_version": PIPELINE_CACHE_VERSION,
        "source": _source_signature(src),
    }
    (out / "analysis.json").write_text(json.dumps(summary, indent=2))

    sections = None
    # auto-chop samples from stems
    emit("samples", 84, "Extracting a small set of clear samples")
    print("\n[+] chopping samples from stems…")
    from chop import chop_stems  # lazy: pulls in pyloudnorm/scipy, which serve.py never needs

    try:
        # provenance: thread sections through so each sample carries its section label
        try:
            sections = _detect_song_sections(y, sr, n_sections=8)
        except Exception:
            sections = []
        chop_analysis = {**summary, "sections": sections}
        # the next generation; starred, trimmed and chained samples carry over
        # (see lineage.py) and each starred one gets a new version on the new grid
        import lineage

        idx = lineage.rebuild(
            out,
            lambda staging: chop_stems(stem_dir, staging, tempo_info["beats"], analysis=chop_analysis),
            stem_dir,
            tempo_info["beats"],
            chop_analysis,
        )
        print(f"  index: {idx}")
    except Exception as e:
        raise RuntimeError(f"curated sample extraction failed: {e}") from e

    emit("lyrics", 90, "Finishing the lyrics transcription")
    print("\n[+] vocals → lyrics (whisperkit)…")
    lyrics = None
    if profile == "quick":
        print("  [skip] lyrics disabled by quick profile")
    elif lyrics_job is None:
        print(f"  [skip] no vocals stem at {vocals_wav}")
    else:
        try:
            lyrics = lyrics_job.result()
            if lyrics is None:
                print("  [skip] whisperkit-cli not installed")
            else:
                (out / "lyrics.json").write_text(json.dumps(lyrics, indent=2))
                print(f"  {len(lyrics)} lyric segments")
        except Exception as e:
            print(f"  [warn] whisperkit failed: {e}")

    emit("report", 96, "Rendering the analysis report")
    print("\n[+] rendering HTML report…")
    # reuse chop's sections ([] means detection failed there, so let render retry)
    render_report(out, src, y, sr, summary, chords, tempo_info["beats"], lyrics, cover, sections=sections or None)

    print("\n=== summary ===")
    key = summary["key"]["key"]
    print(f"  key:      {key} (conf {summary['key']['confidence']:.2f})")
    print(f"  bpm:      {summary['bpm']:.1f}" + (f"  (half: {summary['bpm'] / 2:.1f})" if summary["bpm"] > 140 else ""))
    print(f"  duration: {int(duration // 60)}:{int(duration % 60):02d} ({duration:.1f}s)")
    print(f"  beats:    {summary['n_beats']}")
    print(f"  chords:   {summary['n_chord_segments']} segments")

    def link(label: str, p: Path) -> str:
        return f"  {label:<14} file://{p.resolve()}"

    print("\n=== outputs ===")
    print(link("🎨 report:", out / "report.html"))
    print(link("📁 folder:", out))
    print(link("📊 summary:", out / "analysis.json"))
    print(link("🎼 chords:", out / "chords.json"))
    print(link("⏱  beats:", out / "beats.txt"))
    print(link("🎹 stems:", Path(summary["stems_dir"])))
    for m in sorted((out / "midi").glob("*.mid")):
        print(link("🎵 midi:", m))
    if (out / "lyrics.json").exists():
        print(link("🎤 lyrics:", out / "lyrics.json"))
    emit("complete", 100, "Analysis complete", slug=slug, report=str(out / "report.html"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("input", help="audio file, YouTube URL or PD2027 recording URL")
    ap.add_argument(
        "--profile",
        default="standard",
        choices=["quick", "standard", "full"],
        help="quick skips lyrics and polyphonic MIDI; full adds Dettato multitrack MIDI",
    )
    ap.add_argument("--old-record", action="store_true", help="clean clicks and hiss before separating the stems")
    args = ap.parse_args()
    try:
        main(args.input, args.profile, args.old_record)
    except BaseException as exc:
        emit("failed", 100, "Analysis failed", error=str(exc), error_type=type(exc).__name__)
        raise
