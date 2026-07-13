"""Music analysis pipeline: stems (Demucs) + key/BPM/beats/chords/bass-MIDI (librosa) + polyphonic MIDI (Basic Pitch)."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import argparse

import imageio_ffmpeg
import librosa

from chop import chop_stems
import matplotlib
import matplotlib.pyplot as plt
import numpy as np
import pretty_midi
import soundfile as sf

matplotlib.use("Agg")
plt.rcParams.update({
    "font.family": "serif",
    "font.serif": ["Georgia", "DejaVu Serif"],
    "axes.edgecolor": "#56524a",
    "axes.labelcolor": "#56524a",
    "xtick.color": "#56524a",
    "ytick.color": "#56524a",
    "text.color": "#16140f",
    "axes.titlesize": 11,
    "axes.titleweight": "normal",
    "axes.titlecolor": "#16140f",
    "axes.spines.top": False,
    "axes.spines.right": False,
})

# put bundled ffmpeg on PATH so subprocesses (demucs, basic-pitch) find it
os.environ["PATH"] = os.path.dirname(imageio_ffmpeg.get_ffmpeg_exe()) + os.pathsep + os.environ["PATH"]

SR = 22050  # librosa default; fine for analysis


def load_audio(path, sr: int = SR, mono: bool = True):
    """Decode any audio/video file through ffmpeg → raw float32 → numpy.
    Replaces librosa.load for non-wav sources to dodge the deprecated
    audioread fallback (gone in librosa 1.0). Returns (y, sr) like librosa."""
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    channels = 1 if mono else 2
    cmd = [
        ffmpeg, "-v", "error", "-nostdin", "-y",
        "-i", str(path),
        "-f", "f32le", "-acodec", "pcm_f32le",
        "-ar", str(sr), "-ac", str(channels),
        "pipe:1",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    y = np.frombuffer(proc.stdout, dtype=np.float32).copy()
    if not mono and channels == 2:
        y = y.reshape(-1, 2).T
    return y, sr

# tiny cream-on-red waveform mark — inlined as a data URI in each report's <head>
FAVICON_SVG = (
    "%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E"
    "%3Crect width='64' height='64' rx='12' fill='%237a1b14'/%3E"
    "%3Cg fill='%23fbfaf7'%3E"
    "%3Crect x='10' y='28' width='4' height='8' rx='2'/%3E"
    "%3Crect x='18' y='22' width='4' height='20' rx='2'/%3E"
    "%3Crect x='26' y='14' width='4' height='36' rx='2'/%3E"
    "%3Crect x='34' y='20' width='4' height='24' rx='2'/%3E"
    "%3Crect x='42' y='10' width='4' height='44' rx='2'/%3E"
    "%3Crect x='50' y='26' width='4' height='12' rx='2'/%3E"
    "%3C/g%3E%3C/svg%3E"
)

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
}
# section colors used by both matplotlib and wavesurfer regions
section_colors = ["#fde2e2", "#e2f0fd", "#e2fde9", "#fdf5e2", "#f0e2fd", "#e2fdf5", "#fdede2", "#edfde2"]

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


def run_demucs(input_path: Path, stems_dir: Path) -> Path:
    """Run Demucs htdemucs_6s. Returns path to the song's stem folder."""
    stems_dir.mkdir(parents=True, exist_ok=True)
    expected = stems_dir / "htdemucs_6s" / input_path.stem
    if expected.exists() and any(expected.glob("*.wav")):
        print(f"  [skip] stems already at {expected}")
        return expected
    subprocess.run(
        ["uv", "run", "demucs", "-n", "htdemucs_6s", "-o", str(stems_dir), str(input_path)],
        check=True,
    )
    return expected


def detect_key(y: np.ndarray, sr: int) -> dict:
    """Krumhansl–Schmuckler key estimation from chroma."""
    chroma = librosa.feature.chroma_cqt(y=y, sr=sr)
    avg = chroma.mean(axis=1)
    correlations = []
    for i in range(12):
        maj = np.corrcoef(np.roll(KRUMHANSL_MAJOR, i), avg)[0, 1]
        minr = np.corrcoef(np.roll(KRUMHANSL_MINOR, i), avg)[0, 1]
        correlations.append((PITCH_CLASSES[i] + " major", maj))
        correlations.append((PITCH_CLASSES[i] + " minor", minr))
    correlations.sort(key=lambda x: x[1], reverse=True)
    best, score = correlations[0]
    return {"key": best, "confidence": float(score), "alternatives": [{"key": k, "score": float(s)} for k, s in correlations[:5]]}


def detect_tempo_and_beats(y: np.ndarray, sr: int) -> dict:
    tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr)
    beat_times = librosa.frames_to_time(beat_frames, sr=sr)
    return {"bpm": float(np.atleast_1d(tempo)[0]), "beats": beat_times.tolist()}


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


def bass_to_midi(bass_wav: Path, out_midi: Path) -> int:
    """Monophonic bass pitch tracking via pyin → MIDI. Returns note count."""
    y, sr = librosa.load(str(bass_wav), sr=SR, mono=True)
    f0, voiced, _ = librosa.pyin(
        y,
        fmin=librosa.note_to_hz("E1"),  # bass range
        fmax=librosa.note_to_hz("E4"),
        sr=sr,
        frame_length=4096,
    )
    times = librosa.times_like(f0, sr=sr)
    # collapse voiced contour into notes by quantizing pitch and merging consecutive same-pitch frames
    midi_notes = np.where(voiced & ~np.isnan(f0), np.round(librosa.hz_to_midi(f0)), -1)
    pm = pretty_midi.PrettyMIDI()
    inst = pretty_midi.Instrument(program=33)  # electric bass (finger)
    cur_note = -1
    cur_start = 0.0
    for i, n in enumerate(midi_notes):
        if n != cur_note:
            if cur_note > 0 and (times[i] - cur_start) > 0.08:  # >80ms threshold to filter glitches
                inst.notes.append(pretty_midi.Note(velocity=90, pitch=int(cur_note), start=cur_start, end=float(times[i])))
            cur_note = int(n) if n > 0 else -1
            cur_start = float(times[i])
    if cur_note > 0:
        inst.notes.append(pretty_midi.Note(velocity=90, pitch=int(cur_note), start=cur_start, end=float(times[-1])))
    pm.instruments.append(inst)
    pm.write(str(out_midi))
    return len(inst.notes)


def transcribe_vocals(vocals_wav: Path, out_dir: Path) -> list[dict] | None:
    """Run whisperkit-cli on the vocals stem. Returns list of {start, end, text} segments, or None if unavailable."""
    import shutil

    if not shutil.which("whisperkit-cli"):
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "vocals.json"
    if not json_path.exists():
        try:
            subprocess.run(
                [
                    "whisperkit-cli", "transcribe",
                    "--audio-path", str(vocals_wav),
                    "--word-timestamps",
                    "--skip-special-tokens",
                    "--report", "--report-path", str(out_dir),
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
    raw = json.loads(json_path.read_text())
    segments = []
    for s in raw.get("segments", []):
        text = s["text"].strip()
        # whisperkit sometimes prefixes hash-like tokens; strip leading non-word junk
        text = re.sub(r"^[#\s]+", "", text)
        if not text:
            continue
        segments.append({"start": float(s["start"]), "end": float(s["end"]), "text": text})
    return segments


def run_basic_pitch(input_path: Path, out_dir: Path) -> Path:
    """Polyphonic transcription of full mix to MIDI."""
    out_dir.mkdir(parents=True, exist_ok=True)
    midi_path = out_dir / (input_path.stem + "_basic_pitch.mid")
    if midi_path.exists():
        print(f"  [skip] basic pitch MIDI already at {midi_path}")
        return midi_path
    subprocess.run(
        ["uv", "run", "basic-pitch", "--save-midi", "--model-serialization", "coreml", str(out_dir), str(input_path)],
        check=True,
    )
    return midi_path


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
    for i, c in enumerate(merged):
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
        return [{"start": float(edges[i]), "end": float(edges[i + 1]), "label": labels[i]} for i in range(len(edges) - 1)]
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
        summary.append({"chord": c["chord"], "start": c["start"], "duration": dur, "beats": beats, "notes": _chord_to_notes(c["chord"])})
    return summary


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
        (l for l in (lyrics or []) if not _hallu.match((l.get("text") or "").strip())),
        key=lambda x: x["start"],
    )
    P = sorted(prog or [], key=lambda x: x["start"])
    li = ci = 0
    cur_lyric = None  # ref to the last lyric row we appended (still accepting chord chips)
    cur_instr = None  # ref to the last instrumental row (coalesces consecutive non-lyric chords)
    while li < len(L) or ci < len(P):
        next_l = L[li] if li < len(L) else None
        next_c = P[ci] if ci < len(P) else None
        take_lyric = next_l is not None and (next_c is None or next_l["start"] <= next_c["start"])
        if take_lyric:
            cur_lyric = {"kind": "lyric", "time": next_l["start"], "end": next_l.get("end", next_l["start"] + 4), "lyric": next_l, "chords": []}
            rows.append(cur_lyric)
            cur_instr = None
            li += 1
        else:
            center = next_c["start"] + next_c["duration"] / 2
            if cur_lyric is not None and cur_lyric["time"] <= center < cur_lyric["end"]:
                cur_lyric["chords"].append(next_c)
            else:
                if cur_instr is None:
                    cur_instr = {"kind": "instr", "time": next_c["start"], "end": next_c["start"] + next_c["duration"], "chords": []}
                    rows.append(cur_instr)
                cur_instr["chords"].append(next_c)
                cur_instr["end"] = next_c["start"] + next_c["duration"]
                cur_lyric = None
            ci += 1
    return rows


def _info(html: str) -> str:
    """Inline (i) icon that toggles a popover with the given explainer HTML.
    Uses <details>/<summary> so it works without JS and is keyboard-accessible."""
    icon = ('<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">'
            '<circle cx="8" cy="8" r="7" fill="none" stroke="currentColor" stroke-width="1.2"/>'
            '<circle cx="8" cy="4.5" r="0.9" fill="currentColor"/>'
            '<path d="M8 7v5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" fill="none"/>'
            '</svg>')
    return (f'<details class="block-info"><summary aria-label="about this section" title="about this section">{icon}</summary>'
            f'<div class="block-info-body">{html}</div></details>')


def _fmt_mss(t: float, _pos: int | None = None) -> str:
    return f"{int(t // 60)}:{int(t % 60):02d}"


def _compute_peaks(y: np.ndarray, n: int = 2000) -> list[float]:
    """Bucket audio into N max-abs amplitudes for waveform display."""
    if len(y) == 0:
        return [0.0] * n
    bucket = max(1, len(y) // n)
    peaks = []
    for i in range(n):
        chunk = y[i * bucket:(i + 1) * bucket]
        peaks.append(float(np.max(np.abs(chunk))) if len(chunk) else 0.0)
    # normalize to [0, 1]
    pk_max = max(peaks) or 1.0
    return [round(p / pk_max, 4) for p in peaks]


def _sharp(s: str) -> str:
    """Replace ASCII # with proper sharp symbol for display."""
    return s.replace("#", "♯")


def _apply_mss(ax):
    from matplotlib.ticker import FuncFormatter

    ax.xaxis.set_major_formatter(FuncFormatter(_fmt_mss))
    ax.set_xlabel("time (m:ss)")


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


def render_report(out: Path, src: Path, y: np.ndarray | None, sr: int, summary: dict, chords: list[dict], beats: list[float], lyrics: list[dict] | None = None, cover: Path | None = None):
    """Render plots and write a self-contained HTML report.

    `y` is optional: when None we lazily load the audio only if a plot or cache
    miss actually requires it. This keeps HMR rebuilds fast — template-only edits
    skip librosa.load entirely when ws_cache.json and the plot pngs are fresh."""
    t_render_start = time.perf_counter()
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
            print(f"  [timing] load_audio: {time.perf_counter()-t0:.2f}s")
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
                ax.text(c["start"] + w / 2, 0, c["chord"], ha="center", va="center", fontsize=9, color="black")
        ax.set_xlim(0, duration)
        ax.set_ylim(-0.5, 0.5)
        ax.set_yticks([])
        _apply_mss(ax)
        ax.set_title(f"chord progression — {len(merged)} segments (merged from {len(chords)})")
        fig.tight_layout()
        fig.savefig(plots / "chords.png", bbox_inches="tight", transparent=True)
        plt.close(fig)
        print(f"  [timing] plot chords: {time.perf_counter()-t0:.2f}s")

    # 3. chromagram — needs y, expensive (chroma_cqt)
    if not plot_fresh("chromagram.png"):
        t0 = time.perf_counter()
        fig, ax = plt.subplots(figsize=(16, 3), dpi=110)
        chroma = librosa.feature.chroma_cqt(y=need_y(), sr=sr, hop_length=2048)
        img = librosa.display.specshow(chroma, y_axis="chroma", x_axis="time", sr=sr, hop_length=2048, ax=ax, cmap="magma")
        fig.colorbar(img, ax=ax)
        _apply_mss(ax)
        ax.set_title("chromagram (pitch class energy over time)")
        fig.tight_layout()
        fig.savefig(plots / "chromagram.png", bbox_inches="tight", transparent=True)
        plt.close(fig)
        print(f"  [timing] plot chromagram: {time.perf_counter()-t0:.2f}s")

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
        ax1.set_ylabel("loudness (dB)")
        ax1.set_title("loudness & brightness over time")
        ax1.grid(True, alpha=0.2)
        ax2.plot(t_frames, centroid, color="#6a8de3", linewidth=1.1)
        ax2.fill_between(t_frames, centroid, 0, color="#6a8de3", alpha=0.15)
        ax2.set_ylabel("brightness (Hz)")
        ax2.set_xlim(0, duration)
        ax2.grid(True, alpha=0.2)
        _apply_mss(ax2)
        fig.tight_layout()
        fig.savefig(plots / "energy.png", bbox_inches="tight", transparent=True)
        plt.close(fig)
        print(f"  [timing] plot energy: {time.perf_counter()-t0:.2f}s")

    # 5. tempogram (rhythmic structure)
    if not plot_fresh("tempogram.png"):
        t0 = time.perf_counter()
        fig, ax = plt.subplots(figsize=(16, 3), dpi=110)
        tempogram = librosa.feature.tempogram(y=need_y(), sr=sr, hop_length=512)
        librosa.display.specshow(tempogram, sr=sr, hop_length=512, x_axis="time", y_axis="tempo", ax=ax, cmap="magma")
        _apply_mss(ax)
        ax.set_title("tempogram (rhythmic energy by BPM over time)")
        fig.tight_layout()
        fig.savefig(plots / "tempogram.png", bbox_inches="tight", transparent=True)
        plt.close(fig)
        print(f"  [timing] plot tempogram: {time.perf_counter()-t0:.2f}s")

    # chord progression — merged with lyrics into a lead-sheet view (rendered below)
    prog = _chord_progression_summary(merged, beat_dur)
    def _chord_chip(entry: dict) -> str:
        notes_attr = " ".join(entry["notes"])
        return (f'<span class="chord" data-notes="{notes_attr}" data-chord="{entry["chord"]}" '
                f'data-start="{entry["start"]:.3f}" data-end="{entry["start"] + entry["duration"]:.3f}">'
                f'{_sharp(entry["chord"])}<sub>{entry["beats"]}</sub></span>')

    # tempo display: detect probable half-tempo
    bpm = summary["bpm"]
    half_tempo_note = ""
    if bpm > 140:
        half_tempo_note = f" (possibly half-tempo: {bpm/2:.1f})"

    # write HTML
    key = summary["key"]["key"]
    conf = summary["key"]["confidence"]
    alts = ", ".join(f"{a['key']} ({a['score']:.2f})" for a in summary["key"]["alternatives"][1:4])
    midi_files = sorted((out / "midi").glob("*.mid"))
    midi_links = "".join(f'<li><a href="midi/{m.name}">{m.name}</a></li>' for m in midi_files)
    # custom stem order: rhythm section first, then leads, then catch-all
    _stem_order = ["drums", "vocals", "bass", "guitar", "piano", "other"]
    stem_files = sorted(
        Path(summary["stems_dir"]).glob("*.wav"),
        key=lambda p: (_stem_order.index(p.stem) if p.stem in _stem_order else len(_stem_order), p.stem),
    )
    stems_rel = os.path.relpath(summary["stems_dir"], start=out)
    stem_link_lis = "".join(
        f'        <li><a href="{stems_rel}/{s.name}">{s.stem}.wav</a> — {s.stem}</li>\n'
        for s in stem_files
    )
    lyric_link_li = '        <li><a href="lyrics.json">lyrics.json</a> — transcript</li>\n' if (out / "lyrics.json").exists() else ""
    stem_descriptions = {
        "vocals.wav": "isolated vocals",
        "drums.wav": "drum kit only",
        "bass.wav": "bassline",
        "guitar.wav": "guitar parts",
        "piano.wav": "piano / keys",
        "other.wav": "everything else",
    }
    # audio-derived data (sections + main/stem peaks). this is the expensive bit
    # to recompute on every HMR rebuild, so cache it keyed on src/stem mtimes.
    cached = _load_ws_cache_if_fresh(out, src, stem_files)
    if cached is not None:
        sections = cached["sections"]
        main_peaks = cached["main_peaks"]
        stems_peaks = cached["stems"]  # {name: {peaks, duration}}
        print(f"  [timing] ws_cache hit ({_ws_cache_path(out).name})")
    else:
        t0 = time.perf_counter()
        sections = _detect_song_sections(need_y(), sr, n_sections=8)
        print(f"  [timing] _detect_song_sections: {time.perf_counter()-t0:.2f}s")
        t0 = time.perf_counter()
        main_peaks = _compute_peaks(need_y(), n=2400)
        stems_peaks = {}
        for s in stem_files:
            ys, _ = librosa.load(str(s), sr=8000, mono=True)
            name = s.name.replace(".wav", "")
            stems_peaks[name] = {
                "peaks": _compute_peaks(ys, n=1400),
                "duration": float(len(ys) / 8000),
            }
        print(f"  [timing] peaks (main + {len(stem_files)} stems): {time.perf_counter()-t0:.2f}s")
        _save_ws_cache(out, {"sections": sections, "main_peaks": main_peaks, "stems": stems_peaks})

    stems_data = []
    for s in stem_files:
        name = s.name.replace(".wav", "")
        sp = stems_peaks.get(name, {"peaks": [], "duration": 0.0})
        stems_data.append({
            "name": name,
            "label": name,
            "desc": stem_descriptions.get(s.name, ""),
            "url": f"{stems_rel}/{s.name}",
            "color": stem_colors.get(s.name, "#5b8def"),
            "peaks": sp["peaks"],
            "duration": sp["duration"],
        })
    # load sample manifest(s) from the chop tool (if it has run)
    samples_dir = out / "samples"
    sample_data = []
    try:
        idx = json.loads((samples_dir / "index.json").read_text())
        highlights_idx = {}
        hl_path = samples_dir / "highlights" / "highlights.json"
        if hl_path.exists():
            hl = json.loads(hl_path.read_text())
            for p in hl.get("picks", []):
                highlights_idx[p["file"]] = p
        for s in idx.get("samples", []):
            hl_info = highlights_idx.get(s["file"])
            sample_data.append({
                "file": s["file"],
                "url": f"samples/{s['file']}",
                "stem": s["stem"],
                "mode": s["mode"],
                "start": round(float(s.get("start_sec", 0)), 3),
                "dur": round(float(s.get("dur_sec", 0)), 3),
                "grid": s.get("grid"),
                "bars": s.get("bars"),
                # loops carry a composite "score"; oneshots carry "strength" (onset transient loudness).
                # surface either as `score` so sort-by-score ranks oneshots within their mode too.
                "score": round(float(s["score"]), 3) if s.get("score") is not None
                    else round(float(s["strength"]), 3) if s.get("strength") is not None
                    else None,
                "hl": {
                    "category": hl_info["highlight_category"],
                    "label": hl_info["highlight_label"],
                    "reason": hl_info["highlight_reason"],
                } if hl_info else None,
            })
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"  [warn] failed to load samples manifest: {e}")

    # rollup counts used by the masthead quick-stats chips
    n_stems_count = len(stems_data)
    n_samples_count = len(sample_data)
    n_highlights_count = sum(1 for s in sample_data if s.get("hl"))
    n_loops_count = sum(1 for s in sample_data if s.get("mode") == "loop")
    n_oneshots_count = sum(1 for s in sample_data if s.get("mode") == "oneshot")

    ws_data = {
        "main": {
            "url": f"../../{src.name}",
            "peaks": main_peaks,
            "duration": duration,
        },
        "sections": sections,
        "stems": stems_data,
        "stem_colors": {k.replace(".wav", ""): v for k, v in stem_colors.items()},
        "section_palette": section_palette,
        "samples": sample_data,
        "n_highlights": n_highlights_count,
        "slug": slugify(src.name),
    }
    ws_data_json = json.dumps(ws_data, separators=(",", ":"))

    # interactive stem players (wavesurfer mounts into these divs)
    stem_blocks = "".join(
        f'    <div class="stem" data-name="{s["name"]}">'
        f'<button class="ws-play" data-target="stem-{s["name"]}" aria-label="play {s["name"]}"><svg viewBox="0 0 16 16" width="14" height="14"><path class="play-icon" d="M3 2 L13 8 L3 14 Z"/><path class="pause-icon" d="M3 2 H6 V14 H3 Z M10 2 H13 V14 H10 Z" style="display:none"/></svg></button>'
        f'<div class="stem-meta"><div class="stem-label">{s["label"]}</div></div>'
        f'<div class="stem-ws" id="ws-stem-{s["name"]}"></div>'
        f'<div class="stem-time" id="time-stem-{s["name"]}">0:00</div>'
        f'<a class="stem-dl" href="{s["url"]}" download title="download {s["name"]}.wav" aria-label="download {s["name"]}.wav">'
        f'<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M8 1 V10 M4 7 L8 11 L12 7 M2 13 H14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>'
        f'<span class="stem-dl-label">wav</span>'
        f'</a>'
        f'</div>\n'
        for s in stems_data
    )

    leadsheet_rows = _build_leadsheet(lyrics, prog)
    if leadsheet_rows:
        _ls_parts: list[str] = []
        for r in leadsheet_rows:
            row_classes = "ls-row" + (" ls-instr" if r["kind"] == "instr" else "")
            time_lbl = _fmt_mss(r["time"])
            if r["kind"] == "lyric":
                # space chord chips along the lyric line proportionally to their start times —
                # whisper only gives line-level timing so this is "chord falls roughly here"
                # rather than per-word alignment, but it makes the changes line up with the lyric.
                lyr_start = r["lyric"]["start"]
                lyr_end = r["lyric"].get("end", lyr_start + 4)
                span = max(lyr_end - lyr_start, 0.5)
                chip_parts = []
                for c in r["chords"]:
                    frac = max(0.0, min(0.95, (c["start"] - lyr_start) / span))
                    notes_attr = " ".join(c["notes"])
                    chip_parts.append(
                        f'<span class="chord chord-pos" style="left:{frac*100:.1f}%" '
                        f'data-notes="{notes_attr}" data-chord="{c["chord"]}" '
                        f'data-start="{c["start"]:.3f}" data-end="{c["start"] + c["duration"]:.3f}">'
                        f'{_sharp(c["chord"])}<sub>{c["beats"]}</sub></span>'
                    )
                chips_html = "".join(chip_parts)
                body = f'<div class="ls-chords ls-chords-aligned">{chips_html}</div><div class="ls-lyric">{r["lyric"]["text"]}</div>'
            else:
                chips = " → ".join(_chord_chip(c) for c in r["chords"]) if r["chords"] else "—"
                body = f'<div class="ls-chords">{chips}</div>'
            _ls_parts.append(
                f'<div class="{row_classes}" data-start="{r["time"]:.3f}" data-end="{r["end"]:.3f}">'
                f'<div class="ls-time">{time_lbl}</div><div class="ls-body">{body}</div></div>'
            )
        prog_html = "".join(_ls_parts)
    else:
        prog_html = "(no chords detected)"
    sections_html = "".join(
        f'<button class="sect-btn" data-start="{s["start"]:.3f}" data-end="{s["end"]:.3f}" '
        f'style="--sc:{section_palette[i % len(section_palette)]}" '
        f'title="play from {_fmt_mss(s["start"])}">'
        f'<span class="sect-dot" aria-hidden="true"></span>'
        f'<span class="sect-name">{s["label"]}</span>'
        f'<span class="sect-time">{_fmt_mss(s["start"])}</span>'
        f'</button>'
        for i, s in enumerate(sections)
    ) or "(none)"

    # lyrics are merged into the chord lead-sheet above, so the standalone Lyrics section is gone
    lyrics_section = ""

    title_html = re.sub(r' \[([A-Za-z0-9_-]{11})\]', r' <span class="title-id">\1</span>', src.stem)

    # section explainers — surfaced via (i) popovers instead of inline prose
    info_shape = "A bird's-eye view of the recording. Click anywhere on the waveform to jump there. Colored bands are the auto-detected structural sections."
    info_stems = "Demucs's six-source model decomposes the mix into vocals, drums, bass, guitar, piano, and a catch-all <em>other</em>. Stems can play together; starting the main mix pauses all stems, and vice versa."
    info_midi = "<code>bass.mid</code> is monophonic pitch from the isolated bass stem (librosa pyin). <code>basic_pitch.mid</code> is Spotify's polyphonic transcription of the full mix."
    info_chords = "Chord labels inferred from chroma + template matching. Hue encodes the root note; saturation distinguishes major (vivid) from minor (muted)."
    info_voicings = "Two octaves of keyboard. Click any chord below; the triad lights up. Useful for studying transitions or learning the changes by ear."
    info_samples = ('Auto-chopped samples from each stem: <em>highlights</em> (curated), <em>oneshots</em> (transient hits), '
                    '<em>loops</em> (repeating phrases), <em>grid</em> (beat-aligned slices). '
                    'The preview here shows top picks. Press <code class="kbd">F</code> '
                    'or click <em>View full browser</em> to crate-dig everything.')
    info_chroma = "Energy in each of the 12 pitch classes across time. Bright horizontal bands reveal which notes dominate when; the brightest rows often correlate with the song's tonal center."
    info_energy = "Top: RMS loudness in decibels — peaks mark emotional crescendos. Bottom: spectral centroid in Hz — rises with treble content, cymbals, distortion, vocal sibilance."
    info_tempo = "Rhythmic energy by candidate BPM at each moment. The brightest horizontal band is the song's tempo; harmonics appear at half- and double-time. Wobbles reveal tempo drift or ambiguous downbeats."

    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{src.stem} — analysis</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml;utf8,{FAVICON_SVG}">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Fraunces:ital,opsz,wght,SOFT@0,9..144,300..900,0..100;1,9..144,300..900,0..100&family=Instrument+Sans:ital,wght@0,400..700;1,400..700&family=JetBrains+Mono:wght@300..600&display=swap">
<style>
  :root {{
    --paper:      #fbfaf7;
    --paper-2:    #f4f2ec;
    --paper-3:    #ebe8e0;
    --ink:        #16140f;
    --ink-soft:   #56524a;
    --ink-faint:  #a09c92;
    --rule:       #d4d0c4;
    --rule-soft:  #e4e0d4;
    --accent:     #7a1b14;
    --accent-2:   #b8431e;
    --gold:       #c89529;
    --gold-soft:  #f4dc92;
  }}

  * {{ box-sizing: border-box; }}

  html, body {{
    background: var(--paper);
    color: var(--ink);
    margin: 0;
    padding: 0;
    font-family: 'Instrument Sans', -apple-system, system-ui, sans-serif;
    font-size: 16.5px;
    line-height: 1.55;
    font-feature-settings: "ss01", "cv11";
    -webkit-font-smoothing: antialiased;
  }}
  body {{
    background-image:
      radial-gradient(ellipse at 15% 0%, rgba(200,149,41,0.04), transparent 55%),
      radial-gradient(ellipse at 85% 100%, rgba(122,27,20,0.025), transparent 55%);
    background-attachment: fixed;
  }}

  .wrap {{ max-width: 1180px; margin: 0 auto; padding: 4rem 2.5rem 8rem; }}

  /* TOPBAR --------------------------------------------------- */
  .topbar-wrap {{
    position: sticky; top: 0; z-index: 60;
    background: rgba(251, 250, 247, 0.92);
    -webkit-backdrop-filter: blur(8px);
    backdrop-filter: blur(8px);
    border-bottom: 1px solid var(--rule);
  }}
  .topbar {{
    max-width: 1300px; margin: 0 auto;
    padding: 0.4rem 2.5rem 0.5rem;
  }}
  .topbar-row {{
    display: grid;
    grid-template-columns: 2.4rem minmax(140px, 1fr) minmax(220px, 2fr) 5rem;
    gap: 0.9rem; align-items: center;
    max-height: 0; overflow: hidden;
    opacity: 0;
    transition: max-height 0.25s ease, opacity 0.2s ease, margin-top 0.25s ease;
    margin-top: 0;
  }}
  .topbar-wrap.with-mini .topbar-row {{
    max-height: 3.2rem;
    opacity: 1;
    margin-top: 0.5rem;
  }}
  .topbar-brand {{
    font-family: 'Fraunces', Georgia, serif;
    font-weight: 420; font-style: italic;
    font-size: 1.05rem; line-height: 1;
    color: var(--ink); text-decoration: none;
    letter-spacing: -0.01em;
    padding: 0.25rem 0.55rem 0.25rem 0;
    margin-right: 0.6rem;
    border-right: 1px solid var(--rule);
    flex-shrink: 0;
    display: inline-flex; align-items: center; gap: 0.35rem;
  }}
  .topbar-brand:hover {{ color: var(--accent); }}
  .topbar-brand-dot {{
    width: 0.55rem; height: 0.55rem; border-radius: 50%;
    background: var(--accent); display: inline-block;
  }}
  .topbar-play {{
    width: 2.2rem; height: 2.2rem; border-radius: 50%;
    background: var(--ink); color: var(--paper);
    border: none; cursor: pointer; padding: 0;
    display: flex; align-items: center; justify-content: center;
    transition: background 0.15s, transform 0.1s;
  }}
  .topbar-play:hover {{ background: var(--accent); transform: scale(1.06); }}
  .topbar-play svg {{ fill: var(--paper); margin-left: 1px; pointer-events: none; }}
  .topbar-play.playing svg {{ margin-left: 0; }}
  .topbar-title {{
    font-family: 'Fraunces', Georgia, serif;
    font-style: italic; font-weight: 420;
    font-size: 0.98rem; line-height: 1.15;
    color: var(--ink);
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }}
  .topbar-title .topbar-sub {{
    display: block;
    font-family: 'JetBrains Mono', monospace;
    font-style: normal; font-weight: 400;
    font-size: 0.62rem; text-transform: uppercase; letter-spacing: 0.15em;
    color: var(--ink-faint); margin-top: 0.1rem;
  }}
  .topbar-ws {{ min-width: 0; }}
  #ws-mini {{ height: 32px; cursor: pointer; }}
  .topbar-time {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.72rem; color: var(--ink-soft);
    text-align: right; letter-spacing: 0.04em;
  }}
  .topbar-tabs {{
    display: flex; gap: 0; overflow-x: auto;
    align-items: center;
    padding-bottom: 0.15rem;
    scrollbar-width: thin;
  }}
  .tab {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.68rem; text-transform: uppercase; letter-spacing: 0.14em;
    color: var(--ink-faint); text-decoration: none;
    padding: 0.4rem 0.85rem 0.35rem;
    border-bottom: 2px solid transparent;
    transition: color 0.12s, border-color 0.12s;
    flex-shrink: 0;
    white-space: nowrap;
  }}
  .tab:hover {{ color: var(--ink); }}
  .tab .tab-num {{ color: var(--ink-faint); margin-right: 0.4em; font-size: 0.85em; }}
  .tab.active {{ color: var(--ink); border-bottom-color: var(--accent); }}
  .tab.active .tab-num {{ color: var(--accent); }}

  /* offset for sticky topbar when jumping to anchors */
  section.block {{ scroll-margin-top: 7rem; }}
  .topbar-wrap.with-mini ~ * section.block,
  .topbar-wrap.with-mini ~ .wrap section.block {{ scroll-margin-top: 10.5rem; }}

  /* MASTHEAD ------------------------------------------------- */
  .mast {{ border-top: 1px solid var(--ink); padding-top: 1.2rem; margin-bottom: 3.5rem; position: relative; }}
  .mast-grid {{
    display: grid; grid-template-columns: minmax(180px, 220px) 1fr; gap: 1.8rem; align-items: start;
  }}
  .mast-art {{
    width: 100%; aspect-ratio: 1 / 1; display: block;
    border: 1px solid var(--ink); object-fit: cover;
    box-shadow: 4px 4px 0 var(--ink); background: var(--paper);
  }}
  /* re-analyze button: small ↻ at top-right of the masthead. matches the homepage. */
  .mast-reanalyze {{ position: absolute; top: 1.4rem; right: 0; margin: 0; }}
  .mast-reanalyze button {{
    font-family: 'JetBrains Mono', monospace; font-size: 0.95rem;
    width: 1.9rem; height: 1.9rem; line-height: 1;
    border: 1px solid var(--rule); background: var(--paper); color: var(--ink-soft);
    border-radius: 50%; cursor: pointer;
    transition: background 0.12s, color 0.12s, border-color 0.12s;
  }}
  .mast-reanalyze button:hover {{ background: var(--paper); color: var(--accent); border-color: var(--accent); }}
  @media (max-width: 640px) {{
    .mast-grid {{ grid-template-columns: 1fr; }}
    .mast-art {{ max-width: 220px; }}
  }}
  .mast-meta {{
    display: flex; justify-content: space-between; align-items: baseline;
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.18em;
    color: var(--ink-soft);
    padding-bottom: 0.5rem;
  }}
  .mast-meta strong {{ color: var(--ink); font-weight: 500; letter-spacing: 0.22em; }}
  h1.title {{
    font-family: 'Fraunces', Georgia, serif;
    font-weight: 380;
    font-variation-settings: "opsz" 144, "SOFT" 100;
    font-size: clamp(2.8rem, 7vw, 5.2rem);
    line-height: 0.96;
    letter-spacing: -0.022em;
    margin: 1.2rem 0 0.6rem;
    color: var(--ink);
  }}
  h1.title em {{
    font-style: italic;
    font-weight: 320;
    color: var(--accent);
    font-variation-settings: "opsz" 144, "SOFT" 100;
  }}
  h1.title .title-link {{ color: inherit; text-decoration: none; }}
  h1.title .title-link:hover {{ color: var(--accent); }}
  h1.title .title-id {{
    font-family: 'JetBrains Mono', monospace;
    font-style: normal;
    font-weight: 400;
    color: var(--ink-faint);
    font-size: 0.26em;
    letter-spacing: 0.04em;
    vertical-align: 0.7em;
    margin-left: 0.5em;
  }}
  .dek {{
    font-family: 'Fraunces', Georgia, serif;
    font-style: italic;
    font-weight: 350;
    font-size: 1.15rem;
    color: var(--ink-soft);
    margin: 0 0 2rem;
    max-width: 56ch;
    line-height: 1.45;
  }}
  .player-wrap {{
    background: var(--paper-2);
    border: 1px solid var(--rule);
    padding: 1rem 1.25rem;
    margin: 2rem 0 3rem;
  }}
  .player-wrap audio {{ width: 100%; display: block; }}
  .player-wrap .player-label {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.2em;
    color: var(--ink-soft); margin-bottom: 0.55rem;
  }}

  /* STATS GRID ----------------------------------------------- */
  .stats {{
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 0;
    margin: 0 0 2rem;
    border-top: 1px solid var(--ink);
    border-bottom: 1px solid var(--ink);
  }}
  .stat {{ padding: 1.2rem 1.5rem 1.4rem; border-right: 1px solid var(--rule); }}
  .stat:last-child {{ border-right: none; }}
  .stat .label {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.68rem; text-transform: uppercase; letter-spacing: 0.2em;
    color: var(--ink-faint); margin-bottom: 0.5rem;
  }}
  .stat .val {{
    font-family: 'Fraunces', Georgia, serif;
    font-variation-settings: "opsz" 96, "SOFT" 50;
    font-weight: 320;
    font-size: 2.4rem; line-height: 1; letter-spacing: -0.015em;
    color: var(--ink);
  }}
  .stat .sub {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.7rem; margin-top: 0.5rem; color: var(--ink-soft);
    letter-spacing: 0.03em;
  }}

  /* META LINES ----------------------------------------------- */
  .meta-line {{
    font-family: 'Fraunces', Georgia, serif;
    font-style: italic; font-weight: 380;
    color: var(--ink-soft);
    margin: 0.4rem 0;
    font-size: 0.98rem;
  }}
  .meta-line .meta-label {{
    font-family: 'JetBrains Mono', monospace;
    font-style: normal; font-weight: 500;
    font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.18em;
    color: var(--ink); margin-right: 0.5rem;
  }}
  /* quick-stats chips: metadata + clickable jumps */
  .quick-stats {{
    display: flex; flex-wrap: wrap; gap: 0.5rem;
    margin: 1.4rem 0 1rem;
  }}
  .qs-chip {{
    display: inline-flex; align-items: baseline; gap: 0.45rem;
    padding: 0.5rem 0.8rem 0.45rem;
    background: transparent;
    border: 1px solid var(--rule);
    color: var(--ink);
    text-decoration: none;
    font-family: 'JetBrains Mono', monospace;
    cursor: pointer;
    transition: background 0.12s, border-color 0.12s, color 0.12s, transform 0.05s;
  }}
  .qs-chip:hover {{ border-color: var(--ink); background: var(--ink); color: var(--paper); }}
  .qs-chip:hover .qs-l {{ color: var(--paper); opacity: 0.85; }}
  .qs-chip:active {{ transform: translateY(1px); }}
  .qs-chip .qs-n {{
    font-family: 'Fraunces', Georgia, serif;
    font-weight: 420; font-size: 1.1rem;
    font-variation-settings: "opsz" 36;
    line-height: 1; color: inherit;
  }}
  .qs-chip .qs-l {{
    font-size: 0.66rem; text-transform: uppercase; letter-spacing: 0.16em;
    color: var(--ink-soft);
  }}

  .sect-btn {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.72rem; letter-spacing: 0.04em;
    display: inline-flex; align-items: center; gap: 0.4rem;
    padding: 0.28rem 0.55rem 0.28rem 0.45rem;
    margin: 0 0.3rem 0.35rem 0;
    background: transparent;
    border: 1px solid var(--rule);
    border-left: 3px solid var(--sc, var(--ink-soft));
    color: var(--ink-soft);
    cursor: pointer;
    transition: background 0.12s, border-color 0.12s, color 0.12s, transform 0.05s;
    border-radius: 1px;
  }}
  .sect-btn:hover {{ background: var(--sc, var(--ink)); color: var(--paper); border-color: var(--sc); }}
  .sect-btn:hover .sect-dot {{ background: var(--paper); }}
  .sect-btn:hover .sect-time {{ color: var(--paper); opacity: 0.85; }}
  .sect-btn:active {{ transform: translateY(1px); }}
  .sect-btn.active {{ background: color-mix(in srgb, var(--sc) 14%, transparent); color: var(--ink); border-color: var(--sc); }}
  .sect-btn .sect-dot {{
    width: 6px; height: 6px; border-radius: 50%;
    background: var(--sc, var(--ink-soft));
    flex: 0 0 6px;
  }}
  .sect-btn .sect-name {{ font-weight: 500; color: inherit; }}
  .sect-btn .sect-time {{ color: var(--ink-faint); }}

  /* larger, more inviting variant when rendered inside the song-shape section */
  .sect-btns-row {{ display: flex; flex-wrap: wrap; gap: 0.5rem; margin: 0.4rem 0 1rem; }}
  .sect-btns-row .sect-btn {{
    font-size: 0.82rem; letter-spacing: 0.02em;
    gap: 0.55rem;
    padding: 0.55rem 0.95rem 0.55rem 0.7rem;
    margin: 0;
    border: 1px solid var(--ink-soft);
    border-left-width: 4px;
    background: var(--paper);
    color: var(--ink);
    box-shadow: 2px 2px 0 var(--rule);
  }}
  .sect-btns-row .sect-btn:hover {{ box-shadow: 3px 3px 0 var(--sc); transform: translate(-1px, -1px); }}
  .sect-btns-row .sect-btn:active {{ transform: translate(1px, 1px); box-shadow: 1px 1px 0 var(--sc); }}
  .sect-btns-row .sect-btn .sect-dot {{ width: 9px; height: 9px; flex-basis: 9px; }}
  .sect-btns-row .sect-btn .sect-name {{ font-weight: 500; }}
  .sect-btns-row .sect-btn .sect-time {{ font-size: 0.78rem; }}

  /* (i) info popovers on section headers */
  .block-info {{ position: relative; display: inline-block; margin-left: 0.4rem; vertical-align: 0.1em; }}
  .block-info > summary {{
    list-style: none; cursor: pointer; user-select: none;
    display: inline-flex; align-items: center; justify-content: center;
    width: 22px; height: 22px; border-radius: 50%;
    color: var(--ink-faint);
    transition: color 0.12s, background 0.12s, transform 0.05s;
  }}
  .block-info > summary::-webkit-details-marker {{ display: none; }}
  .block-info > summary::marker {{ display: none; content: ""; }}
  .block-info > summary:hover {{ color: var(--ink); background: rgba(0,0,0,0.05); }}
  .block-info[open] > summary {{ color: var(--accent); }}
  .block-info-body {{
    position: absolute; top: calc(100% + 4px); left: -4px;
    z-index: 20; min-width: 260px; max-width: 380px;
    background: var(--paper); border: 1px solid var(--ink);
    box-shadow: 4px 4px 0 var(--ink);
    padding: 0.8rem 1rem; font-size: 0.92rem; line-height: 1.5;
    font-family: 'Fraunces', Georgia, serif; font-style: italic;
    color: var(--ink-soft);
    animation: info-pop 0.15s ease-out;
  }}
  @keyframes info-pop {{
    from {{ opacity: 0; transform: translateY(-4px); }}
    to {{ opacity: 1; transform: translateY(0); }}
  }}
  @media (max-width: 640px) {{
    .block-info-body {{
      position: fixed; left: 1rem; right: 1rem; top: auto; bottom: 1rem;
      max-width: none; min-width: 0;
    }}
  }}

  /* SECTION BLOCKS ------------------------------------------- */
  section.block {{ margin: 4.5rem 0 0; padding-top: 1.4rem; border-top: 1px solid var(--rule); }}
  .block-head {{ display: flex; align-items: baseline; gap: 1.5rem; margin-bottom: 0.4rem; }}
  .block-head .num {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.78rem; font-weight: 500;
    color: var(--accent); letter-spacing: 0.1em;
    padding-top: 0.5rem;
  }}
  h2.display {{
    font-family: 'Fraunces', Georgia, serif;
    font-weight: 380;
    font-variation-settings: "opsz" 72, "SOFT" 50;
    font-size: clamp(1.7rem, 3.5vw, 2.4rem);
    line-height: 1.05; letter-spacing: -0.012em;
    margin: 0; color: var(--ink);
    border: none; padding: 0;
  }}
  h2.display em {{ font-style: italic; color: var(--ink-soft); font-weight: 340; }}
  .sec-anchor {{
    font-family: 'JetBrains Mono', monospace;
    color: var(--ink-faint); text-decoration: none;
    font-size: 1rem; opacity: 0;
    transition: opacity 0.15s, color 0.15s;
    align-self: center;
  }}
  .block-head:hover .sec-anchor {{ opacity: 1; }}
  .sec-anchor:hover {{ color: var(--accent); }}
  .dek-sub {{
    font-family: 'Fraunces', Georgia, serif;
    font-style: italic; font-weight: 360;
    color: var(--ink-soft);
    font-size: 1rem;
    margin: 0.3rem 0 1.5rem;
    max-width: 64ch;
  }}

  /* PLOTS ---------------------------------------------------- */
  .plot {{
    background: transparent;
    border: 1px solid var(--rule);
    padding: 0.75rem 1rem 0.4rem;
    margin: 1.4rem 0 2rem;
  }}
  .plot img {{ display: block; width: 100%; margin: 0; }}
  .charts-sub {{ margin: 2rem 0 0; scroll-margin-top: 9.5rem; }}
  .charts-sub-h {{
    font-family: 'Fraunces', Georgia, serif;
    font-weight: 400; font-size: 1.15rem; margin: 0 0 0.4rem;
    color: var(--ink); display: flex; align-items: baseline; gap: 0.5rem;
  }}
  .charts-sub-h em {{ font-style: italic; color: var(--ink-soft); font-weight: 340; font-size: 0.85em; }}

  /* STEMS LIST ----------------------------------------------- */
  .stems-list {{ border-top: 1px solid var(--rule-soft); }}
  .stem {{
    display: grid;
    grid-template-columns: 2.4rem 9rem 1fr 4rem auto;
    align-items: center; gap: 1rem;
    padding: 0.9rem 0;
    border-bottom: 1px solid var(--rule-soft);
  }}
  .stem-dl {{
    display: inline-flex; align-items: center; gap: 0.4rem;
    padding: 0.35rem 0.7rem;
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.65rem; text-transform: uppercase; letter-spacing: 0.12em;
    color: var(--ink-soft);
    background: var(--paper-2, transparent);
    border: 1px solid var(--rule);
    border-radius: 999px;
    text-decoration: none;
    transition: background 0.15s, color 0.15s, border-color 0.15s;
    flex-shrink: 0;
  }}
  .stem-dl:hover {{ color: var(--paper); background: var(--accent); border-color: var(--accent); }}
  .stem-dl svg {{ flex-shrink: 0; }}
  .stem-meta {{ min-width: 0; }}
  .stem-label {{
    font-family: 'Fraunces', Georgia, serif;
    font-style: italic; font-weight: 420;
    font-size: 1.15rem;
    color: var(--ink);
    text-transform: lowercase;
    line-height: 1.1;
  }}
  .stem-desc {{
    display: block;
    font-family: 'JetBrains Mono', monospace;
    font-style: normal; font-weight: 400;
    font-size: 0.65rem; text-transform: uppercase; letter-spacing: 0.15em;
    color: var(--ink-faint); margin-top: 0.25rem;
  }}
  .stem-ws {{ min-height: 48px; cursor: pointer; }}
  .stem-time {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.78rem; color: var(--ink-soft);
    text-align: right;
    letter-spacing: 0.04em;
  }}

  /* WAVESURFER PLAY BUTTON ----------------------------------- */
  .ws-play {{
    width: 2.2rem; height: 2.2rem;
    border-radius: 50%;
    background: var(--ink); color: var(--paper);
    border: none; cursor: pointer;
    display: flex; align-items: center; justify-content: center;
    transition: background 0.15s, transform 0.1s;
    padding: 0; flex-shrink: 0;
  }}
  .ws-play:hover {{ background: var(--accent); transform: scale(1.06); }}
  .ws-play:active {{ transform: scale(0.96); }}
  .ws-play svg {{ fill: var(--paper); pointer-events: none; margin-left: 1px; }}
  .ws-play.playing svg {{ margin-left: 0; }}

  /* MAIN WAVEFORM -------------------------------------------- */
  .ws-main-wrap {{
    display: flex; gap: 1.2rem; align-items: center;
    background: var(--paper-2);
    border: 1px solid var(--rule);
    padding: 1.4rem 1.6rem;
    margin: 1.5rem 0 2rem;
  }}
  .ws-main-wrap .ws-play {{ width: 3rem; height: 3rem; }}
  .ws-main-inner {{ flex: 1; min-width: 0; }}
  #ws-main {{ min-height: 110px; cursor: pointer; }}
  .ws-meta {{
    margin-top: 0.5rem;
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.75rem;
    color: var(--ink-soft);
    letter-spacing: 0.05em;
    display: flex; gap: 0.6rem;
  }}
  .ws-divider {{ color: var(--ink-faint); }}

  /* TWO COLUMN CARDS ----------------------------------------- */
  .two-col {{ display: grid; grid-template-columns: 1fr 1fr; gap: 1.5rem; }}
  .card {{
    background: var(--paper-2);
    border: 1px solid var(--rule);
    padding: 1.4rem 1.6rem 1.6rem;
  }}
  .card h3 {{
    font-family: 'JetBrains Mono', monospace;
    font-weight: 500; font-size: 0.72rem;
    text-transform: uppercase; letter-spacing: 0.2em;
    color: var(--accent);
    margin: 0 0 1rem; padding: 0;
    border-bottom: 1px solid var(--rule); padding-bottom: 0.6rem;
  }}
  .card ul {{ list-style: none; padding: 0; margin: 0; }}
  .card li {{ padding: 0.32rem 0; border-bottom: 1px dotted var(--rule-soft); }}
  .card li:last-child {{ border-bottom: none; }}
  .card li a {{
    color: var(--ink);
    text-decoration: none;
    border-bottom: 1px solid transparent;
    font-family: 'Fraunces', Georgia, serif; font-style: italic; font-weight: 400;
    font-size: 1rem;
  }}
  .card li a:hover {{ border-bottom-color: var(--accent); color: var(--accent); }}
  .card p.dek-sub {{ margin-top: 0.7rem; font-size: 0.92rem; }}

  /* CHORD PROGRESSION ---------------------------------------- */
  /* piano widget sticks to top *while inside* the voicings section so the
     current chord is always visible as the prog-box scrolls past below it.
     sticky disengages naturally once you scroll past sec-voicings. */
  .piano-wrap {{
    background: var(--paper-2);
    border: 1px solid var(--rule);
    padding: 1.4rem 1.6rem;
    margin: 1.6rem 0;
    text-align: center;
    position: sticky;
    top: var(--sticky-top, 3rem);
    z-index: 5;
  }}
  .piano-label {{
    font-family: 'JetBrains Mono', monospace;
    color: var(--ink-soft);
    margin-bottom: 1rem;
    min-height: 1.5rem;
    font-size: 0.85rem; letter-spacing: 0.05em;
    text-transform: uppercase;
  }}
  .piano-label .ch-name {{
    font-family: 'Fraunces', Georgia, serif;
    font-style: italic; font-weight: 420;
    font-size: 1.5rem; text-transform: none;
    letter-spacing: 0; color: var(--ink);
    margin-right: 0.6rem;
  }}
  #piano {{ display: block; margin: 0 auto; max-width: 100%; }}
  .key-white {{ fill: #ffffff; stroke: #56524a; stroke-width: 1.1; transition: fill 0.12s; }}
  .key-black {{ fill: #16140f; stroke: #000; transition: fill 0.12s; }}
  .key-white.lit {{ fill: var(--gold-soft); }}
  .key-black.lit {{ fill: var(--accent); }}
  .key-label {{ font-family: 'JetBrains Mono', monospace; font-size: 10px; }}

  /* prog-box is now an inline lead-sheet (no scroll containment — that fought the sticky piano).
     each row is a timestamp + chord-chip strip + lyric line (when transcription overlaps). */
  .prog-box {{
    background: var(--paper-2);
    border: 1px solid var(--rule);
    padding: 1rem 1.2rem;
    margin: 1.6rem 0;
    font-family: 'Fraunces', Georgia, serif;
    color: var(--ink);
    letter-spacing: -0.005em;
  }}
  .ls-row {{
    display: grid; grid-template-columns: 3.6rem 1fr;
    gap: 1.1rem; align-items: baseline;
    padding: 0.55rem 0.4rem;
    border-bottom: 1px solid var(--rule-soft);
    cursor: pointer;
    transition: background 0.12s;
  }}
  .ls-row:last-child {{ border-bottom: none; }}
  .ls-row:hover {{ background: var(--paper-3); }}
  .ls-row.active {{ background: var(--gold-soft); box-shadow: inset 3px 0 0 var(--accent); }}
  .ls-time {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.72rem; color: var(--ink-faint);
    letter-spacing: 0.04em;
    padding-top: 0.15rem;
  }}
  .ls-body {{ min-width: 0; }}
  .ls-chords {{
    font-size: 1.05rem; line-height: 1.5;
    color: var(--ink); margin-bottom: 0.1rem;
  }}
  /* lyric rows: chips are absolutely positioned along the line at their actual start-time fraction */
  .ls-chords-aligned {{ position: relative; height: 1.6em; }}
  .chord-pos {{ position: absolute; top: 0; transform: translateX(-2px); white-space: nowrap; }}
  .ls-lyric {{
    font-size: 1.05rem; line-height: 1.4;
    font-style: italic; color: var(--ink-soft);
  }}
  .ls-row.ls-instr .ls-chords {{ color: var(--ink-soft); }}
  .ls-row.ls-instr {{ background: transparent; }}
  .prog-box sub {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.5em; color: var(--ink-faint);
    font-style: normal; font-weight: 400; vertical-align: super; bottom: 0;
    margin-left: 1px;
  }}
  .chord {{
    cursor: pointer;
    display: inline-block;
    padding: 0.1em 0.4em;
    margin: 0 0.05em;
    border-radius: 3px;
    font-style: italic; font-weight: 420;
    transition: background 0.12s, color 0.12s;
    user-select: none;
  }}
  .chord:hover {{ background: var(--paper-3); }}
  .chord.active {{ background: var(--accent); color: var(--paper); }}
  .chord.active sub {{ color: var(--gold-soft); }}

  /* LYRICS --------------------------------------------------- */
  /* lyrics-box sticks while inside the lyrics section so the active line
     stays in view as you scroll past. */
  .lyrics-box {{
    background: var(--paper-2);
    border: 1px solid var(--rule);
    padding: 0.6rem 0;
    max-height: 60vh;
    overflow-y: auto;
    column-rule: 1px solid var(--rule-soft);
    position: sticky;
    top: var(--sticky-top, 3rem);
    z-index: 5;
  }}
  .lyric-row {{
    display: grid; grid-template-columns: 4rem 1fr;
    gap: 1.2rem;
    padding: 0.5rem 1.6rem;
    border-bottom: 1px solid var(--rule-soft);
    align-items: baseline;
  }}
  .lyric-row:last-child {{ border-bottom: none; }}
  .lyric-row {{ cursor: pointer; }}
  .lyric-row:hover {{ background: var(--paper-3); }}
  .lyric-row.active {{
    background: var(--gold-soft);
    box-shadow: inset 3px 0 0 var(--accent);
  }}
  .lyric-row.active .lyric-text {{ color: var(--ink); font-weight: 420; }}
  .lyric-t {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.72rem;
    color: var(--ink-faint);
    letter-spacing: 0.05em;
  }}
  .lyric-text {{
    font-family: 'Fraunces', Georgia, serif;
    font-style: italic; font-weight: 380;
    font-size: 1.1rem;
    line-height: 1.45;
    color: var(--ink);
  }}

  /* SAMPLE BROWSER ------------------------------------------- */
  .kbd {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.78em;
    padding: 1px 5px;
    background: var(--paper-2);
    border: 1px solid var(--rule);
    border-radius: 3px;
    color: var(--ink);
  }}
  .sb-toolbar {{
    display: flex; align-items: center; gap: 1.2rem;
    background: var(--paper-2);
    border: 1px solid var(--rule);
    padding: 0.9rem 1.2rem;
    margin: 1.5rem 0 0.6rem;
    flex-wrap: wrap;
  }}
  .sb-filters {{ display: flex; gap: 0.5rem; flex-wrap: wrap; align-items: center; }}
  .sb-toolbar label {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.68rem; text-transform: uppercase; letter-spacing: 0.12em;
    color: var(--ink-soft);
    display: flex; align-items: center; gap: 0.35rem;
  }}
  .sb-toolbar select {{
    font-family: 'Fraunces', Georgia, serif; font-style: italic; font-weight: 420;
    font-size: 0.9rem; padding: 0.2rem 0.4rem;
    border: 1px solid var(--rule); background: var(--paper);
    color: var(--ink); border-radius: 3px;
    text-transform: lowercase; letter-spacing: 0;
  }}
  /* segmented toggle groups — used by mode + stem filters */
  .sb-mode-toggles, .sb-stem-toggles {{
    display: flex; gap: 0; border: 1px solid var(--rule); border-radius: 3px; overflow: hidden;
  }}
  .sb-mode-btn, .sb-stem-btn {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.68rem; text-transform: uppercase; letter-spacing: 0.12em;
    padding: 0.32rem 0.5rem;
    background: var(--paper); border: none; border-right: 1px solid var(--rule);
    color: var(--ink-soft); cursor: pointer;
    display: inline-flex; align-items: center; gap: 0.3rem;
    transition: background 0.12s, color 0.12s;
  }}
  .sb-mode-btn:last-child, .sb-stem-btn:last-child {{ border-right: none; }}
  .sb-mode-btn:hover, .sb-stem-btn:hover {{ background: var(--paper-3); color: var(--ink); }}
  .sb-mode-btn.active, .sb-stem-btn.active {{ background: var(--ink); color: var(--paper); }}
  /* colored stem dot uses inline --stem-color from the button */
  .sb-stem-dot {{
    display: inline-block; width: 0.55rem; height: 0.55rem; border-radius: 50%;
    background: var(--stem-color, var(--ink-faint));
    box-shadow: 0 0 0 1px rgba(0,0,0,0.05);
  }}
  /* heart-shaped saved-only toggle */
  .sb-saved-btn {{
    border: 1px solid var(--rule); background: var(--paper);
    color: var(--ink-faint); cursor: pointer; border-radius: 3px;
    padding: 0.28rem 0.42rem; display: inline-flex; align-items: center;
    transition: all 0.12s;
  }}
  .sb-saved-btn:hover {{ background: var(--paper-3); color: var(--accent); }}
  .sb-saved-btn[data-active="true"] {{ background: var(--accent); border-color: var(--accent); color: var(--paper); }}
  .sb-toggle {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.14em;
    padding: 0.4rem 0.7rem;
    border: 1px solid var(--rule); background: var(--paper);
    color: var(--ink-soft); cursor: pointer; border-radius: 3px;
    transition: all 0.15s;
  }}
  .sb-toggle:hover {{ background: var(--paper-3); }}
  .sb-toggle[data-active="true"] {{ background: var(--accent); color: var(--paper); border-color: var(--accent); }}

  .sb-counts {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.14em;
    color: var(--ink-faint); margin: 0.4rem 0 0.8rem;
  }}

  .sb-container {{ outline: none; min-height: 200px; }}
  .sb-container:focus-visible {{ outline: 1px dashed var(--accent); outline-offset: 4px; }}
  .sb-container[data-view="grid"] {{
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(var(--sb-tile, 120px), 1fr));
    gap: 0.6rem;
  }}
  .sb-container[data-view="list"] {{ display: flex; flex-direction: column; gap: 0.3rem; }}
  .sb-container[data-view="gallery"] {{
    display: grid; grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
    gap: 0.5rem;
  }}

  .sb-tile {{
    content-visibility: auto;
    contain-intrinsic-size: 0 90px;
    cursor: pointer;
    border: 1px solid var(--rule-soft);
    background: var(--paper-2);
    padding: 0.5rem 0.6rem;
    border-radius: 4px;
    position: relative;
    transition: border-color 0.1s, background 0.1s;
    display: flex; flex-direction: column; gap: 0.35rem;
    user-select: none;
  }}
  .sb-tile:hover {{ border-color: var(--ink-soft); background: var(--paper); }}
  .sb-tile.selected {{ border-color: var(--accent); border-width: 2px; padding: calc(0.5rem - 1px) calc(0.6rem - 1px); }}
  .sb-tile.saved::after {{ content: "★"; position: absolute; top: 0.3rem; right: 0.45rem; color: var(--gold); font-size: 0.9rem; }}
  .sb-tile-bar {{
    height: calc(var(--sb-tile, 120px) * 0.18);
    min-height: 18px;
    background: linear-gradient(90deg, var(--stem-color, var(--ink-soft)) 0%, var(--stem-color, var(--ink-soft)) var(--bar-width, 100%), transparent var(--bar-width, 100%));
    border-radius: 2px;
    opacity: 0.7;
  }}
  .sb-tile-meta {{ display: flex; justify-content: space-between; align-items: baseline; gap: 0.4rem; }}
  .sb-tile-mode {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.62rem; text-transform: uppercase; letter-spacing: 0.1em;
    color: var(--stem-color, var(--ink-soft));
    font-weight: 500;
  }}
  .sb-tile-time {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.62rem;
    color: var(--ink-faint);
  }}
  .sb-tile-stem {{
    font-family: 'Fraunces', Georgia, serif;
    font-style: italic; font-size: 0.95rem;
    color: var(--ink);
    line-height: 1.1;
  }}
  .sb-tile-sub {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.6rem;
    color: var(--ink-faint);
    text-transform: uppercase; letter-spacing: 0.08em;
  }}

  /* list view tile */
  .sb-container[data-view="list"] .sb-tile {{
    display: grid;
    grid-template-columns: 6rem 7rem 1fr 4rem 4rem 2rem;
    align-items: center;
    gap: 0.8rem;
    padding: 0.45rem 0.8rem;
    contain-intrinsic-size: 0 36px;
  }}
  .sb-container[data-view="list"] .sb-tile-bar {{ height: 16px; min-height: 16px; margin: 0; }}
  .sb-container[data-view="list"] .sb-tile-mode {{ font-size: 0.68rem; }}
  .sb-container[data-view="list"] .sb-tile-time {{ text-align: right; font-size: 0.72rem; }}
  .sb-container[data-view="list"] .sb-tile-stem {{ font-size: 1rem; }}
  .sb-container[data-view="list"] .sb-tile-sub {{ font-size: 0.65rem; }}
  .sb-container[data-view="list"] .sb-tile.saved::after {{ position: static; }}

  /* gallery view: same as grid but bigger */
  .sb-container[data-view="gallery"] {{ --sb-tile: 200px; }}
  .sb-container[data-view="gallery"] .sb-tile-bar {{ height: 38px; }}

  /* now playing panel */
  .sb-nowplaying {{
    position: sticky;
    bottom: 1rem;
    margin: 1.5rem 0 0;
    background: var(--ink);
    color: var(--paper);
    border-radius: 6px;
    padding: 1rem 1.2rem;
    display: grid;
    grid-template-columns: 1fr auto;
    gap: 1rem;
    align-items: center;
    z-index: 5;
    box-shadow: 0 8px 32px rgba(0,0,0,0.2);
  }}
  .sb-np-meta {{ min-width: 0; }}
  .sb-np-title {{
    font-family: 'Fraunces', Georgia, serif;
    font-style: italic; font-weight: 420;
    font-size: 1.15rem;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }}
  .sb-np-sub {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.14em;
    color: var(--paper-3); opacity: 0.7;
    margin-top: 0.2rem;
  }}
  .sb-np-controls {{ display: flex; gap: 0.6rem; align-items: center; grid-column: 2; }}
  .sb-np-controls .ws-play {{ background: var(--paper); color: var(--ink); }}
  .sb-np-controls .ws-play svg {{ fill: var(--ink); }}
  .sb-np-controls .ws-play:hover {{ background: var(--gold-soft); }}
  .sb-save-btn {{
    background: transparent; border: 1px solid var(--paper); color: var(--paper);
    width: 2rem; height: 2rem; border-radius: 50%; cursor: pointer; font-size: 1rem;
    transition: all 0.12s;
  }}
  .sb-save-btn:hover {{ background: var(--paper); color: var(--ink); }}
  .sb-save-btn.saved {{ background: var(--gold); border-color: var(--gold); color: var(--ink); }}
  .sb-dl {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.1em;
    color: var(--paper); text-decoration: none;
    border: 1px solid var(--paper); padding: 0.35rem 0.7rem;
    border-radius: 3px;
    transition: all 0.12s;
  }}
  .sb-dl:hover {{ background: var(--paper); color: var(--ink); }}
  .sb-np-ws {{
    grid-column: 1 / -1; min-height: 50px;
  }}
  #ws-np {{ min-height: 50px; }}

  .sb-empty {{
    text-align: center; padding: 3rem 1rem;
    font-family: 'Fraunces', Georgia, serif; font-style: italic;
    color: var(--ink-soft);
    font-size: 1.1rem;
  }}

  /* sample browser: compact (in-report preview) vs fullscreen (dedicated mode) */
  .sb-header-actions {{ margin-left: auto; display: inline-flex; gap: 0.5rem; align-items: center; }}
  .sb-fullscreen-open, .sb-fullscreen-close, .sb-viewmore {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.74rem; letter-spacing: 0.06em;
    padding: 0.4rem 0.8rem;
    background: transparent; color: var(--ink);
    border: 1px solid var(--ink); cursor: pointer;
    transition: background 0.12s, color 0.12s, transform 0.05s;
  }}
  .sb-fullscreen-open:hover, .sb-viewmore:hover {{ background: var(--ink); color: var(--paper); }}
  .sb-fullscreen-close {{ width: 36px; height: 32px; padding: 0; font-size: 1.2rem; line-height: 1; border-radius: 0; }}
  .sb-fullscreen-close:hover {{ background: var(--accent); color: var(--paper); border-color: var(--accent); }}
  .sb-compact-cta {{
    display: flex; align-items: center; justify-content: space-between;
    gap: 1rem; padding: 1rem 0 0;
    border-top: 1px dashed var(--rule); margin-top: 1rem;
  }}
  .sb-compact-hint {{
    font-family: 'Fraunces', Georgia, serif; font-style: italic; font-size: 0.92rem;
    color: var(--ink-soft);
  }}
  .sb-viewmore {{ padding: 0.55rem 1.1rem; font-size: 0.78rem; }}

  /* compact mode (default in-page): keep toolbar + now-playing so tiles are tappable
     and colored just like the full browser; hide only the shortcuts guide + close btn,
     which belong to the fullscreen overlay */
  /* new /rate iframe embed — sits above the legacy browser inside the samples section */
  .rate-embed {{
    margin: 0 0 1.25rem 0;
    border: 1px solid var(--rule);
    border-radius: 8px;
    overflow: hidden;
    background: var(--paper);
  }}
  .rate-embed-bar {{
    display: flex; align-items: center; gap: 0.6rem;
    padding: 0.45rem 0.75rem;
    background: var(--paper-2);
    border-bottom: 1px solid var(--rule);
    font-size: 0.78rem; color: var(--ink-soft);
  }}
  .rate-embed-bar strong {{ color: var(--accent); font-weight: 600; letter-spacing: 0.04em; text-transform: uppercase; font-size: 0.72rem; }}
  .rate-embed-hint {{ color: var(--ink-faint); font-size: 0.72rem; }}
  .rate-embed-open {{
    color: var(--accent); text-decoration: none;
    border: 1px solid var(--accent); border-radius: 3px;
    padding: 3px 9px; font-size: 0.72rem;
  }}
  .rate-embed-open:hover {{ background: var(--accent); color: var(--paper); }}
  .rate-embed-frame {{
    width: 100%; height: 640px;
    border: none; display: block;
    background: var(--paper);
  }}
  /* legacy browser collapsed by default — click summary to open */
  .sb-legacy {{ margin-top: 0.75rem; }}
  .sb-legacy-summary {{
    cursor: pointer; padding: 0.5rem 0.75rem;
    background: var(--paper-2); border: 1px solid var(--rule); border-radius: 6px;
    font-size: 0.85rem; color: var(--ink-soft);
    list-style: none;
  }}
  .sb-legacy-summary::-webkit-details-marker {{ display: none; }}
  .sb-legacy-summary::before {{
    content: "▸ "; color: var(--ink-faint); font-size: 0.75rem;
    display: inline-block; transition: transform 0.15s; transform-origin: 0.3em 0.5em;
  }}
  .sb-legacy[open] > .sb-legacy-summary::before {{ transform: rotate(90deg); }}
  .sb-legacy-summary:hover {{ border-color: var(--accent); color: var(--accent); }}
  .sb-legacy[open] > .sb-legacy-summary {{ margin-bottom: 0.75rem; }}

  .samples-section.compact .sb-shortcuts,
  .samples-section.compact .sb-fullscreen-close {{ display: none; }}
  .samples-section.compact .sb-container {{ max-height: none; }}

  /* fullscreen mode: takes over the viewport */
  .samples-section:not(.compact) .sb-compact-cta,
  .samples-section:not(.compact) .sb-fullscreen-open {{ display: none; }}
  .samples-section.fullscreen {{
    position: fixed; inset: 0; z-index: 200;
    background: var(--paper);
    margin: 0; padding: 1.5rem 2rem 2rem;
    border-top: none;
    overflow: auto;
    display: grid; grid-template-columns: 1fr 220px; grid-template-rows: auto auto 1fr auto;
    grid-template-areas: "head head" "tools shortcuts" "container shortcuts" "nowplaying nowplaying";
    gap: 1rem 1.5rem;
  }}
  .samples-section.fullscreen > .block-head {{ grid-area: head; margin: 0; }}
  .samples-section.fullscreen .sb-toolbar {{ grid-area: tools; margin: 0; }}
  .samples-section.fullscreen .sb-counts {{ grid-column: 1 / 2; margin: 0; }}
  .samples-section.fullscreen .sb-container {{ grid-area: container; min-height: 0; overflow: auto; }}
  .samples-section.fullscreen .sb-shortcuts {{ grid-area: shortcuts; }}
  .samples-section.fullscreen .sb-nowplaying {{ grid-area: nowplaying; }}
  body.samples-fullscreen {{ overflow: hidden; }}
  @media (max-width: 880px) {{
    .samples-section.fullscreen {{
      grid-template-columns: 1fr; grid-template-areas: "head" "tools" "container" "nowplaying" "shortcuts";
    }}
  }}

  /* keyboard shortcuts panel */
  .sb-shortcuts {{
    background: var(--paper);
    border: 1px solid var(--ink);
    box-shadow: 4px 4px 0 var(--ink);
    padding: 0.9rem 1rem; font-family: 'JetBrains Mono', monospace;
    font-size: 0.72rem; color: var(--ink-soft);
    align-self: start;
  }}
  .sb-shortcuts .sb-sc-title {{
    font-size: 0.62rem; text-transform: uppercase; letter-spacing: 0.2em;
    color: var(--ink); margin-bottom: 0.55rem;
    padding-bottom: 0.4rem; border-bottom: 1px solid var(--rule);
  }}
  .sb-shortcuts dl {{ display: grid; grid-template-columns: auto 1fr; gap: 0.35rem 0.7rem; margin: 0; }}
  .sb-shortcuts dt {{ display: flex; gap: 0.25rem; align-items: center; }}
  .sb-shortcuts dd {{ margin: 0; align-self: center; }}
  .sb-shortcuts kbd {{
    display: inline-block;
    font-family: inherit; font-size: 0.7rem;
    padding: 0.08rem 0.38rem;
    background: var(--paper); color: var(--ink);
    border: 1px solid var(--ink-soft);
    box-shadow: 1px 1px 0 var(--ink-soft);
    border-radius: 2px;
    line-height: 1;
  }}

  /* COLOPHON ------------------------------------------------- */
  .colophon {{
    margin: 6rem 0 0;
    padding-top: 1.5rem;
    border-top: 1px solid var(--ink);
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.18em;
    color: var(--ink-soft);
    display: flex; justify-content: space-between; flex-wrap: wrap;
    gap: 0.6rem;
  }}

  /* LOAD ANIMATION ------------------------------------------- */
  @media (prefers-reduced-motion: no-preference) {{
    .wrap > * {{ opacity: 0; transform: translateY(8px); animation: fade 0.7s cubic-bezier(.2,.7,.3,1) forwards; }}
    .wrap > *:nth-child(1) {{ animation-delay: 0.05s; }}
    .wrap > *:nth-child(2) {{ animation-delay: 0.15s; }}
    .wrap > *:nth-child(3) {{ animation-delay: 0.25s; }}
    .wrap > *:nth-child(4) {{ animation-delay: 0.35s; }}
    .wrap > *:nth-child(n+5) {{ animation-delay: 0.45s; }}
    @keyframes fade {{ to {{ opacity: 1; transform: none; }} }}
  }}

  /* RESPONSIVE ----------------------------------------------- */
  @media (max-width: 760px) {{
    .wrap {{ padding: 2.5rem 1.2rem 5rem; }}
    .stats {{ grid-template-columns: repeat(2, 1fr); }}
    .stat {{ border-bottom: 1px solid var(--rule); }}
    .stat:nth-child(odd) {{ border-right: 1px solid var(--rule); }}
    .stat:nth-child(even) {{ border-right: none; }}
    .two-col, .stems-grid {{ grid-template-columns: 1fr; }}
    .stem {{ grid-template-columns: 1fr; gap: 0.4rem; }}
    .block-head {{ flex-wrap: wrap; gap: 0.5rem 1rem; }}
    .topbar {{ padding: 0.35rem 1rem 0.4rem; }}
    .topbar-brand {{ font-size: 0.95rem; padding-right: 0.4rem; margin-right: 0.4rem; }}
    .topbar-row {{
      grid-template-columns: 2.2rem 1fr 4rem;
      gap: 0.55rem;
    }}
    .topbar-wrap.with-mini .topbar-row {{ max-height: 3rem; }}
    .topbar-ws {{ display: none; }}
    .tab {{ padding: 0.35rem 0.6rem 0.3rem; font-size: 0.62rem; letter-spacing: 0.1em; }}
    .topbar-title {{ font-size: 0.88rem; }}
    .topbar-title .topbar-sub {{ font-size: 0.55rem; }}
    section.block {{ scroll-margin-top: 7rem; margin-top: 3rem; }}
    .sec-anchor {{ opacity: 0.5; }}  /* visible on mobile (no hover) */
    h1.title {{ font-size: clamp(2rem, 9vw, 3.2rem); }}
    .quick-stats {{ gap: 0.4rem; }}
    .plot {{ padding: 0.4rem 0.5rem 0.2rem; }}
  }}
</style>
</head><body>
<div class="topbar-wrap">
  <div class="topbar">
    <nav class="topbar-tabs">
      <a class="topbar-brand" href="../../" title="back to all songs"><span class="topbar-brand-dot"></span>Cipher</a>
      <a class="tab" href="#sec-song" data-target="sec-song"><span class="tab-num">01</span>song</a>
      <a class="tab" href="#sec-stems" data-target="sec-stems"><span class="tab-num">02</span>stems</a>
      <a class="tab" href="#samples-section" data-target="samples-section"><span class="tab-num">03</span>samples</a>
      <a class="tab" href="#sec-chords" data-target="sec-chords"><span class="tab-num">04</span>chords &amp; lyrics</a>
      <a class="tab" href="#sec-charts" data-target="sec-charts"><span class="tab-num">05</span>charts</a>
      <a class="tab" href="#sec-data" data-target="sec-data"><span class="tab-num">06</span>data</a>
    </nav>
    <div class="topbar-row">
      <button class="topbar-play" id="topbar-play" aria-label="play"><svg viewBox="0 0 16 16" width="14" height="14"><path class="play-icon" d="M3 2 L13 8 L3 14 Z"/><path class="pause-icon" d="M3 2 H6 V14 H3 Z M10 2 H13 V14 H10 Z" style="display:none"/></svg></button>
      <div class="topbar-title">{src.stem.split(' [')[0]}<span class="topbar-sub">{_sharp(key)} · {bpm:.0f} bpm · {_fmt_mss(duration)}</span></div>
      <div class="topbar-ws"><div id="ws-mini"></div></div>
      <div class="topbar-time"><span id="time-mini">0:00</span></div>
    </div>
  </div>
</div>

<div class="wrap">

<header class="mast">
  <form class="mast-reanalyze" method="POST" action="/analyze" onsubmit="return confirm('Re-analyze this song? Re-runs demucs + librosa on the existing audio (a few minutes).');">
    <input type="hidden" name="src" value="{summary['input'].replace('&', '&amp;').replace('"', '&quot;')}">
    <button type="submit" title="re-analyze (re-runs demucs + chops)">↻</button>
  </form>
  <div class="mast-grid">
    {f'<img class="mast-art" src="{cover.name}" alt="cover art for {src.stem}">' if cover else ''}
    <div class="mast-text">
      <div class="mast-meta">
        <span><strong>Cipher</strong> · Music Analysis Report</span>
        <span>{_fmt_mss(duration)} · {bpm:.0f} bpm · {_sharp(key)}</span>
      </div>
      <h1 class="title"><a href="#sec-song" class="title-link">{title_html}</a></h1>
    </div>
  </div>
</header>

<div class="stats">
  <div class="stat"><div class="label">key</div><div class="val">{_sharp(key)}</div><div class="sub">confidence {conf:.2f}</div></div>
  <div class="stat"><div class="label">tempo</div><div class="val">{bpm:.0f}<span style="font-size:0.6em; color:var(--ink-faint); margin-left:0.2em;">bpm</span></div><div class="sub">{summary['n_beats']} beats{half_tempo_note}</div></div>
  <div class="stat"><div class="label">duration</div><div class="val">{_fmt_mss(duration)}</div><div class="sub">{duration:.1f}s</div></div>
  <div class="stat"><div class="label">chord segs</div><div class="val">{len(merged)}</div><div class="sub">from {len(chords)}</div></div>
</div>

<p class="meta-line"><span class="meta-label">Alt keys</span> {_sharp(alts)}</p>

<div class="quick-stats" role="navigation" aria-label="jump to data">
  <a class="qs-chip" href="#sec-stems"><span class="qs-n">{n_stems_count}</span><span class="qs-l">stems</span></a>
  <button class="qs-chip" data-target="samples-section"><span class="qs-n">{n_samples_count:,}</span><span class="qs-l">samples</span></button>
  <button class="qs-chip" data-target="samples-section" data-sb-mode="highlight"><span class="qs-n">{n_highlights_count}</span><span class="qs-l">highlights</span></button>
  <button class="qs-chip" data-target="samples-section" data-sb-mode="loop"><span class="qs-n">{n_loops_count}</span><span class="qs-l">loops</span></button>
  <button class="qs-chip" data-target="samples-section" data-sb-mode="oneshot"><span class="qs-n">{n_oneshots_count}</span><span class="qs-l">oneshots</span></button>
  <button class="qs-chip" data-target="samples-section" data-sb-saved-only="true" data-sb-fullscreen="true"><span class="qs-n" id="qs-saved-count">0</span><span class="qs-l">★ saved</span></button>
  <a class="qs-chip" href="#sec-song"><span class="qs-n">{len(sections)}</span><span class="qs-l">sections</span></a>
  <a class="qs-chip" href="#sec-chords"><span class="qs-n">{len(merged)}</span><span class="qs-l">chords</span></a>
</div>

<section class="block" id="sec-song">
  <header class="block-head">
    <span class="num">01</span>
    <h2 class="display">Song</h2>
    <a class="sec-anchor" href="#sec-song" aria-label="link to this section">#</a>
    {_info(info_shape)}
  </header>
  <div class="sect-btns-row" aria-label="song sections">{sections_html}</div>
  <div class="ws-main-wrap">
    <button class="ws-play ws-play-main" data-target="main" aria-label="play"><svg viewBox="0 0 16 16" width="16" height="16"><path class="play-icon" d="M3 2 L13 8 L3 14 Z"/><path class="pause-icon" d="M3 2 H6 V14 H3 Z M10 2 H13 V14 H10 Z" style="display:none"/></svg></button>
    <div class="ws-main-inner">
      <div id="ws-main"></div>
      <div class="ws-meta"><span id="time-main">0:00</span><span class="ws-divider">/</span><span id="dur-main">—</span></div>
    </div>
  </div>
</section>

<section class="block" id="sec-stems">
  <header class="block-head">
    <span class="num">02</span>
    <h2 class="display">Stems</h2>
    <a class="sec-anchor" href="#sec-stems" aria-label="link to this section">#</a>
    {_info(info_stems)}
  </header>
  <div class="stems-list">
{stem_blocks}
  </div>
</section>

<section class="block samples-section compact" id="samples-section">
  <header class="block-head">
    <span class="num">03</span>
    <h2 class="display">Samples</h2>
    <a class="sec-anchor" href="#samples-section" aria-label="link to this section">#</a>
    {_info(info_samples)}
    <div class="sb-header-actions">
      <button class="sb-fullscreen-open" title="open full browser (F)">view full browser <span aria-hidden="true">↗</span></button>
      <button class="sb-fullscreen-close" title="exit (Esc)" aria-label="close fullscreen browser">×</button>
    </div>
  </header>

  <!-- new /rate UI, embedded scoped to this song. existing browser stays below for A/B. -->
  <div class="rate-embed">
    <div class="rate-embed-bar">
      <strong>new sampler UI</strong>
      <span class="rate-embed-hint">feed / lanes / table / pads — all scoped to this song</span>
      <span style="flex:1"></span>
      <a class="rate-embed-open" href="/rate?song={out.name}&amp;mode=feed" target="_blank" title="open /rate in a new tab for this song">open full ↗</a>
    </div>
    <iframe class="rate-embed-frame" src="/rate?song={out.name}&amp;mode=feed&amp;embedded=1" loading="lazy" title="rate samples for this song" referrerpolicy="same-origin"></iframe>
  </div>

  <details class="sb-legacy">
    <summary class="sb-legacy-summary">classic sample browser <span class="muted">(legacy — kept for A/B comparison)</span></summary>

  <div class="sb-toolbar">
    <div class="sb-filters">
      <div class="sb-mode-toggles" id="sb-mode-toggles" role="group" aria-label="Mode">
        <button type="button" class="sb-mode-btn" data-mode="all">all</button>
        <button type="button" class="sb-mode-btn" data-mode="highlight">highlights</button>
        <button type="button" class="sb-mode-btn" data-mode="oneshot">oneshots</button>
        <button type="button" class="sb-mode-btn" data-mode="loop">loops</button>
        <button type="button" class="sb-mode-btn" data-mode="grid">grid</button>
      </div>
      <div class="sb-stem-toggles" id="sb-stem-toggles" role="group" aria-label="Stem">
        <button type="button" class="sb-stem-btn" data-stem="all" title="all stems">all</button>
        <button type="button" class="sb-stem-btn" data-stem="drums" style="--stem-color: {stem_colors['drums.wav']}"><span class="sb-stem-dot"></span>drums</button>
        <button type="button" class="sb-stem-btn" data-stem="vocals" style="--stem-color: {stem_colors['vocals.wav']}"><span class="sb-stem-dot"></span>vocals</button>
        <button type="button" class="sb-stem-btn" data-stem="bass" style="--stem-color: {stem_colors['bass.wav']}"><span class="sb-stem-dot"></span>bass</button>
        <button type="button" class="sb-stem-btn" data-stem="guitar" style="--stem-color: {stem_colors['guitar.wav']}"><span class="sb-stem-dot"></span>guitar</button>
        <button type="button" class="sb-stem-btn" data-stem="piano" style="--stem-color: {stem_colors['piano.wav']}"><span class="sb-stem-dot"></span>piano</button>
        <button type="button" class="sb-stem-btn" data-stem="other" style="--stem-color: {stem_colors['other.wav']}"><span class="sb-stem-dot"></span>other</button>
      </div>
      <select id="sb-sort" title="sort">
        <option value="score">sort: score</option>
        <option value="time">sort: time</option>
        <option value="dur-asc">sort: duration ↑</option>
        <option value="dur-desc">sort: duration ↓</option>
        <option value="stem">sort: stem</option>
        <option value="random">sort: random</option>
      </select>
      <button id="sb-saved-only" class="sb-saved-btn" data-active="false" title="show saved only (B)" aria-label="show saved only">
        <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><path d="M12 21s-7-4.5-9.5-9C1 8 3 4 7 4c2 0 3.5 1 5 3 1.5-2 3-3 5-3 4 0 6 4 4.5 8C19 16.5 12 21 12 21z" fill="currentColor"/></svg>
      </button>
      <button id="sb-dl-saved" class="sb-saved-btn" title="download all saved (D) · shift-click to copy file list" aria-label="download all saved">⤓</button>
    </div>
  </div>

  <div class="sb-counts" id="sb-counts"></div>
  <div class="sb-container" id="sb-container" data-view="grid" tabindex="0"></div>

  <div class="sb-compact-cta">
    <span class="sb-compact-hint">showing a curated preview — open the full browser to crate-dig</span>
    <button class="sb-viewmore" title="open full browser (F)">View full browser <span aria-hidden="true">→</span></button>
  </div>

  <div class="sb-nowplaying" id="sb-nowplaying">
    <div class="sb-np-meta">
      <div class="sb-np-title" id="sb-np-title">select a sample</div>
      <div class="sb-np-sub" id="sb-np-sub">click a tile or use arrow keys</div>
    </div>
    <div class="sb-np-controls">
      <button id="sb-np-play" class="ws-play" aria-label="play"><svg viewBox="0 0 16 16" width="14" height="14"><path class="play-icon" d="M3 2 L13 8 L3 14 Z"/><path class="pause-icon" d="M3 2 H6 V14 H3 Z M10 2 H13 V14 H10 Z" style="display:none"/></svg></button>
      <button id="sb-np-save" class="sb-save-btn" title="save (S)">☆</button>
      <a id="sb-np-dl" class="sb-dl" href="#" download>⤓ wav</a>
    </div>
    <div class="sb-np-ws"><div id="ws-np"></div></div>
  </div>

  <aside class="sb-shortcuts" aria-label="keyboard shortcuts">
    <div class="sb-sc-title">keys</div>
    <dl>
      <dt><kbd>F</kbd></dt><dd>exit fullscreen</dd>
      <dt><kbd>S</kbd></dt><dd>save sample</dd>
      <dt><kbd>B</kbd></dt><dd>filter saved</dd>
      <dt><kbd>D</kbd></dt><dd>download saved</dd>
      <dt><kbd>Space</kbd></dt><dd>play / pause</dd>
      <dt><kbd>← →</kbd></dt><dd>prev / next</dd>
      <dt><kbd>↑ ↓</kbd></dt><dd>row up / down</dd>
      <dt><kbd>M</kbd></dt><dd>cycle mode</dd>
      <dt><kbd>T</kbd></dt><dd>cycle stem</dd>
      <dt><kbd>Esc</kbd></dt><dd>exit</dd>
    </dl>
  </aside>

  </details><!-- /.sb-legacy -->
</section>

<section class="block" id="sec-chords">
  <header class="block-head">
    <span class="num">04</span>
    <h2 class="display">Chords <em>&amp;</em> Lyrics</h2>
    <a class="sec-anchor" href="#sec-chords" aria-label="link to this section">#</a>
    {_info(info_voicings)}
  </header>
  <div class="piano-wrap">
    <div class="piano-label" id="piano-label"><span class="ch-name">—</span><span id="piano-notes">tap a chord to highlight notes</span></div>
    <svg id="piano" width="700" height="120" viewBox="0 0 700 120"></svg>
  </div>
  <div class="prog-box" id="prog-box">{prog_html}</div>
</section>

{lyrics_section}


<section class="block" id="sec-charts">
  <header class="block-head">
    <span class="num">05</span>
    <h2 class="display">Charts</h2>
    <a class="sec-anchor" href="#sec-charts" aria-label="link to this section">#</a>
  </header>
  <div class="charts-sub" id="sec-chordmap">
    <h3 class="charts-sub-h">Chord map <em>— labels over time</em> {_info(info_chords)}</h3>
    <div class="plot"><img src="plots/chords.png"></div>
  </div>
  <div class="charts-sub" id="sec-chromagram">
    <h3 class="charts-sub-h">Chromagram <em>— pitch class energy</em> {_info(info_chroma)}</h3>
    <div class="plot"><img src="plots/chromagram.png"></div>
  </div>
  <div class="charts-sub" id="sec-loudness">
    <h3 class="charts-sub-h">Loudness &amp; Brightness {_info(info_energy)}</h3>
    <div class="plot"><img src="plots/energy.png"></div>
  </div>
  <div class="charts-sub" id="sec-tempogram">
    <h3 class="charts-sub-h">Tempogram <em>— rhythmic structure</em> {_info(info_tempo)}</h3>
    <div class="plot"><img src="plots/tempogram.png"></div>
  </div>
</section>

<section class="block" id="sec-data">
  <header class="block-head">
    <span class="num">06</span>
    <h2 class="display">Data <em>&amp;</em> MIDI</h2>
    <a class="sec-anchor" href="#sec-data" aria-label="link to this section">#</a>
    {_info(info_midi)}
  </header>
  <div class="two-col">
    <div class="card">
      <h3>Source &amp; stems</h3>
      <ul>
        <li><a href="../../{src.name}">{src.name}</a> — original</li>
{stem_link_lis}      </ul>
    </div>
    <div class="card">
      <h3>Analysis files</h3>
      <ul>
        <li><a href="analysis.json">analysis.json</a> — summary</li>
        <li><a href="chords.json">chords.json</a> — chord segments</li>
        <li><a href="beats.txt">beats.txt</a> — beat times</li>
{lyric_link_li}      </ul>
    </div>
  </div>
  <div class="two-col" style="margin-top:1.4rem;">
    <div class="card" style="grid-column: 1 / -1;">
      <h3>MIDI transcriptions</h3>
      <ul>{midi_links}</ul>
    </div>
  </div>
</section>

<footer class="colophon">
  <span>Stems · Demucs htdemucs_6s</span>
  <span>Analysis · librosa</span>
  <span>MIDI · Basic Pitch</span>
  <span>Lyrics · WhisperKit</span>
</footer>

</div>

<script id="ws-data" type="application/json">{ws_data_json}</script>
<script type="module">
import WaveSurfer from 'https://unpkg.com/wavesurfer.js@7/dist/wavesurfer.esm.js';
import RegionsPlugin from 'https://unpkg.com/wavesurfer.js@7/dist/plugins/regions.esm.js';

const data = JSON.parse(document.getElementById('ws-data').textContent);
const fmt = t => Math.floor(t/60) + ':' + String(Math.floor(t%60)).padStart(2,'0');

// Lazy-load pattern: peaks + duration render the waveform instantly;
// audio is wrapped in <audio preload="none"> so it only fetches when play is hit.
function makePlayer(opts) {{
  // pre-build our own <audio> so we control prefetch behavior.
  // 'metadata' (not 'none') so duration is known before the first click —
  // otherwise setting currentTime on an unloaded audio element silently snaps to 0
  // and clicking the waveform to seek lands on the wrong spot.
  const audio = new Audio();
  audio.preload = 'metadata';
  audio.src = opts.url;
  const cfg = Object.assign({{}}, opts.cfg, {{ media: audio }});
  const ws = WaveSurfer.create(cfg);
  const btn = document.querySelector('button[data-target="' + opts.target + '"]');
  const timeEl = document.getElementById('time-' + opts.target);
  const durEl = document.getElementById('dur-' + opts.target);
  function setPlaying(p) {{
    if (!btn) return;
    btn.classList.toggle('playing', p);
    btn.querySelector('.play-icon').style.display = p ? 'none' : '';
    btn.querySelector('.pause-icon').style.display = p ? '' : 'none';
  }}
  if (durEl) durEl.textContent = fmt(opts.cfg.duration);
  ws.on('play', () => setPlaying(true));
  ws.on('pause', () => setPlaying(false));
  ws.on('finish', () => setPlaying(false));
  ws.on('timeupdate', t => {{ if (timeEl) timeEl.textContent = fmt(t); }});
  if (btn) btn.addEventListener('click', () => {{
    if (ws.isPlaying()) ws.pause();
    else {{ opts.onPlay && opts.onPlay(); ws.play(); }}
  }});
  // clicking the waveform to seek should also start playback if paused.
  // 'click' (not 'interaction') so region drags on the main waveform don't auto-play.
  ws.on('click', () => {{
    if (!ws.isPlaying()) {{ opts.onPlay && opts.onPlay(); ws.play(); }}
  }});
  return ws;
}}

// MAIN WAVEFORM
const mainRegions = RegionsPlugin.create();
const mainWs = makePlayer({{
  target: 'main',
  url: data.main.url,
  cfg: {{
    container: '#ws-main',
    peaks: [data.main.peaks],
    duration: data.main.duration,
    waveColor: '#a09c92',
    progressColor: '#16140f',
    cursorColor: '#7a1b14',
    cursorWidth: 2,
    height: 110,
    barWidth: 2,
    barGap: 1,
    barRadius: 1,
    normalize: true,
    plugins: [mainRegions],
  }},
  onPlay: () => stemPlayers.forEach(p => p.pause()),
}});
// section palette (provided by python). minimalist: very low-alpha fill + a stronger top-border-only marker.
const SECT_PALETTE = data.section_palette || ['#e35d6a','#f59e0b','#facc15','#10b981','#06b6d4','#5b8def','#8b5cf6','#ec4899'];
function hexToRgba(hex, a) {{
  const h = hex.replace('#','');
  const n = parseInt(h.length === 3 ? h.split('').map(c => c+c).join('') : h, 16);
  return `rgba(${{(n>>16)&255}}, ${{(n>>8)&255}}, ${{n&255}}, ${{a}})`;
}}

const sectionRegions = data.sections.map((s, i) => {{
  const c = SECT_PALETTE[i % SECT_PALETTE.length];
  return mainRegions.addRegion({{
    start: s.start, end: s.end,
    color: hexToRgba(c, 0.06),
    content: s.label,
    drag: false, resize: false,
    id: 'sect-' + i,
  }});
}});

// thin colored top-border + label styling on each region
function styleRegionEls() {{
  document.querySelectorAll('#ws-main [part="region"]').forEach((el, i) => {{
    const c = SECT_PALETTE[i % SECT_PALETTE.length];
    el.style.borderTop = `2px solid ${{c}}`;
    el.style.borderRadius = '0';
    el.style.cursor = 'default';
    const content = el.querySelector('[part="region-content"]');
    if (content) {{
      content.style.cssText += `;font-family:'JetBrains Mono',monospace;font-size:0.62rem;letter-spacing:0.08em;text-transform:uppercase;color:${{c}};padding:2px 6px;background:rgba(251,250,247,0.85);border-left:2px solid ${{c}};margin:0;pointer-events:none;`;
    }}
  }});
}}
queueMicrotask(styleRegionEls);

// darken a #rrggbb hex toward black for progressColor (played-side tint)
function darkenHex(hex, factor) {{
  const h = hex.replace('#','');
  const n = parseInt(h.length === 3 ? h.split('').map(c => c+c).join('') : h, 16);
  const r = Math.round(((n>>16)&255) * factor);
  const g = Math.round(((n>>8)&255) * factor);
  const b = Math.round((n&255) * factor);
  return `rgb(${{r}}, ${{g}}, ${{b}})`;
}}
// build a horizontal CanvasGradient where each section gets its own band.
// uses the actual rendered-canvas pixel width so stops align with wavesurfer's bars.
function buildSectionGradient(canvas, makeColor) {{
  if (!canvas || !canvas.width || !data.sections || data.sections.length === 0) return null;
  const ctx = canvas.getContext('2d');
  const dur = data.main.duration || 1;
  const w = canvas.width;
  const g = ctx.createLinearGradient(0, 0, w, 0);
  data.sections.forEach((s, i) => {{
    const c = makeColor(SECT_PALETTE[i % SECT_PALETTE.length], i);
    const a = Math.max(0, Math.min(1, s.start / dur));
    const b = Math.max(0, Math.min(1, s.end / dur));
    g.addColorStop(a, c);
    g.addColorStop(Math.max(a, b - 0.0001), c);
  }});
  return g;
}}
// remember the canvas-width we last built each gradient against so we skip
// reapplying when nothing has changed — otherwise setOptions → redraw → setOptions loops
let mainGradientW = 0;
let miniGradientW = 0;
// wavesurfer 7 renders into a shadow root inside its container, so a regular
// querySelector('#ws-main canvas') returns nothing. dig through the shadow tree.
function widestCanvas(containerSel) {{
  const root = document.querySelector(containerSel);
  if (!root) return null;
  const canvases = [];
  function collect(node) {{
    if (!node) return;
    if (node.querySelectorAll) node.querySelectorAll('canvas').forEach(c => canvases.push(c));
    const walker = node.querySelectorAll ? node.querySelectorAll('*') : [];
    walker.forEach(el => {{ if (el.shadowRoot) collect(el.shadowRoot); }});
  }}
  collect(root);
  let best = null;
  canvases.forEach(c => {{ if (!best || c.width > best.width) best = c; }});
  return best;
}}
function applySectionGradient() {{
  const mainCanvas = widestCanvas('#ws-main');
  if (mainCanvas && mainCanvas.width && mainCanvas.width !== mainGradientW) {{
    const gMain = buildSectionGradient(mainCanvas, hex => hexToRgba(hex, 0.85));
    const gMainProg = buildSectionGradient(mainCanvas, hex => darkenHex(hex, 0.45));
    if (gMain) {{
      mainGradientW = mainCanvas.width;
      const opts = {{ waveColor: gMain }};
      if (gMainProg) opts.progressColor = gMainProg;
      mainWs.setOptions(opts);
    }}
  }}
  const miniCanvas = widestCanvas('#ws-mini');
  if (miniCanvas && miniCanvas.width && miniCanvas.width !== miniGradientW && typeof miniWs !== 'undefined') {{
    const gMini = buildSectionGradient(miniCanvas, hex => hexToRgba(hex, 0.6));
    const gMiniProg = buildSectionGradient(miniCanvas, hex => darkenHex(hex, 0.55));
    if (gMini) {{
      miniGradientW = miniCanvas.width;
      const o = {{ waveColor: gMini }};
      if (gMiniProg) o.progressColor = gMiniProg;
      miniWs.setOptions(o);
    }}
  }}
}}
mainWs.on('ready', () => applySectionGradient());
// 'redrawcomplete' fires after wavesurfer has painted to a sized canvas — the only
// reliable moment to grab canvas.width and rebuild a correctly-scaled gradient
mainWs.on('redrawcomplete', () => applySectionGradient());
setTimeout(() => applySectionGradient(), 100);

// wire .sect-btn buttons in the masthead to seek the main player
document.querySelectorAll('.sect-btn').forEach((btn, i) => {{
  btn.addEventListener('click', () => {{
    const start = parseFloat(btn.dataset.start);
    if (!Number.isFinite(start)) return;
    stemPlayers.forEach(p => p.pause());
    const dur = mainWs.getDuration() || data.main.duration || 1;
    mainWs.setTime(start);
    mainWs.play();
    document.getElementById('ws-main').scrollIntoView({{ behavior: 'smooth', block: 'center' }});
  }});
}});
// reflect active section in the buttons based on playhead
mainWs.on('timeupdate', t => {{
  const buttons = document.querySelectorAll('.sect-btn');
  buttons.forEach(b => {{
    const a = parseFloat(b.dataset.start), z = parseFloat(b.dataset.end);
    b.classList.toggle('active', t >= a && t < z);
  }});
}});

// STEM WAVEFORMS
const stemPlayers = [];
data.stems.forEach(s => {{
  const ws = makePlayer({{
    target: 'stem-' + s.name,
    url: s.url,
    cfg: {{
      container: '#ws-stem-' + s.name,
      peaks: [s.peaks],
      duration: s.duration,
      waveColor: s.color + '60',
      progressColor: s.color,
      cursorColor: '#16140f',
      cursorWidth: 1,
      height: 48,
      barWidth: 1.5,
      barGap: 0,
      barRadius: 0.5,
      normalize: true,
    }},
    onPlay: () => {{ mainWs.pause(); stemPlayers.forEach(p => p.pause()); }},
  }});
  stemPlayers.push(ws);
}});

// MINI WAVEFORM IN STICKY TOPBAR (shares audio with mainWs)
const miniWs = WaveSurfer.create({{
  container: '#ws-mini',
  media: mainWs.getMediaElement(),
  peaks: [data.main.peaks],
  duration: data.main.duration,
  waveColor: '#a09c92',
  progressColor: '#16140f',
  cursorColor: '#7a1b14',
  cursorWidth: 1.5,
  height: 32,
  barWidth: 1.5,
  barGap: 1,
  barRadius: 1,
  normalize: true,
}});
miniWs.on('ready', () => applySectionGradient());
miniWs.on('redrawcomplete', () => applySectionGradient());
setTimeout(() => applySectionGradient(), 120);
miniWs.on('interaction', () => {{
  if (!mainWs.isPlaying()) {{
    stemPlayers.forEach(p => p.pause());
    mainWs.play();
  }}
}});

const miniTime = document.getElementById('time-mini');
const topPlay = document.getElementById('topbar-play');
function setTopPlaying(p) {{
  topPlay.classList.toggle('playing', p);
  topPlay.querySelector('.play-icon').style.display = p ? 'none' : '';
  topPlay.querySelector('.pause-icon').style.display = p ? '' : 'none';
}}
mainWs.on('play', () => setTopPlaying(true));
mainWs.on('pause', () => setTopPlaying(false));
mainWs.on('finish', () => setTopPlaying(false));
mainWs.on('timeupdate', t => {{ if (miniTime) miniTime.textContent = fmt(t); }});
topPlay.addEventListener('click', () => {{
  if (mainWs.isPlaying()) mainWs.pause();
  else {{ stemPlayers.forEach(p => p.pause()); mainWs.play(); }}
}});

// spacebar toggles main play/pause (muscle memory from DAWs / youtube)
document.addEventListener('keydown', (e) => {{
  if (e.code !== 'Space' && e.key !== ' ') return;
  // don't hijack typing in inputs, textareas, or contenteditable surfaces
  const t = e.target;
  if (t && (t.matches('input, textarea, select, [contenteditable=""], [contenteditable="true"]'))) return;
  e.preventDefault();
  if (mainWs.isPlaying()) mainWs.pause();
  else {{ stemPlayers.forEach(p => p.pause()); mainWs.play(); }}
}});

// Sticky mini-waveform: reveal only once the main rainbow waveform has scrolled off-screen
const topbarWrap = document.querySelector('.topbar-wrap');
const wsMainEl = document.getElementById('ws-main');
if (topbarWrap && wsMainEl && 'IntersectionObserver' in window) {{
  const io = new IntersectionObserver(entries => {{
    for (const e of entries) {{
      // when main waveform's bottom passes above the topbar, show the mini bar
      const out = e.boundingClientRect.bottom < 80;
      topbarWrap.classList.toggle('with-mini', out);
    }}
  }}, {{ threshold: 0, rootMargin: '-80px 0px 0px 0px' }});
  io.observe(wsMainEl);
}}
// keep sticky offsets flush with the actual topbar height (varies as mini-bar toggles)
if (topbarWrap && 'ResizeObserver' in window) {{
  const syncStickyTop = () => {{
    document.documentElement.style.setProperty('--sticky-top', topbarWrap.offsetHeight + 'px');
  }};
  syncStickyTop();
  new ResizeObserver(syncStickyTop).observe(topbarWrap);
  window.addEventListener('resize', syncStickyTop);
}}

// Sync piano voicings + lead-sheet rows to the main song's playhead (main mix only — not stems/samples)
const lsRows = Array.from(document.querySelectorAll('.ls-row[data-start]'));
lsRows.forEach(row => {{
  row.addEventListener('click', (e) => {{
    // chord chips inside the row already have their own click for piano highlight; don't double-handle
    if (e.target.closest('.chord')) return;
    const t = parseFloat(row.dataset.start);
    if (!Number.isFinite(t)) return;
    stemPlayers.forEach(p => p.pause());
    mainWs.setTime(t);
    if (!mainWs.isPlaying()) mainWs.play();
  }});
}});
let lastLsRow = null;
function syncToMainTime(t) {{
  if (typeof window.__activateChordAtTime === 'function') window.__activateChordAtTime(t);
  if (!lsRows.length) return;
  let match = null;
  for (const r of lsRows) {{
    const a = parseFloat(r.dataset.start), z = parseFloat(r.dataset.end);
    if (t >= a && t < z) {{ match = r; break; }}
    if (a <= t) match = r;
  }}
  if (match !== lastLsRow) {{
    if (lastLsRow) lastLsRow.classList.remove('active');
    if (match) match.classList.add('active');
    lastLsRow = match;
  }}
}}
mainWs.on('timeupdate', syncToMainTime);
mainWs.on('seeking', t => syncToMainTime(t));

// QUICK-STATS CHIPS — anchor-like jumps with optional sample-browser side effects
document.querySelectorAll('.qs-chip').forEach(chip => {{
  chip.addEventListener('click', e => {{
    const target = chip.dataset.target;
    if (!target) return; // <a> with href handles its own nav
    e.preventDefault();
    const sec = document.getElementById(target);
    if (!sec) return;
    if (target === 'samples-section') {{
      // apply optional filters
      if (chip.dataset.sbMode) {{
        SB.mode = chip.dataset.sbMode;
        if (typeof syncModeButtons === 'function') syncModeButtons();
      }}
      if (chip.dataset.sbSavedOnly === 'true') {{
        SB.savedOnly = true;
        const btn = document.getElementById('sb-saved-only');
        if (btn) btn.dataset.active = 'true';
      }}
      if (chip.dataset.sbFullscreen === 'true') {{
        if (typeof setSamplesFullscreen === 'function') setSamplesFullscreen(true);
      }} else {{
        if (typeof render === 'function') render();
        sec.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
      }}
    }} else {{
      sec.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
    }}
  }});
}});
// keep the ★ saved count fresh from localStorage
function updateSavedCount() {{
  try {{
    const s = JSON.parse(localStorage.getItem('cipher:saved:' + (data.slug || '')) || '[]');
    const el = document.getElementById('qs-saved-count');
    if (el) el.textContent = String(s.length);
  }} catch (e) {{}}
}}
updateSavedCount();
window.addEventListener('storage', updateSavedCount);

// TAB NAV / SCROLL SPY
const tabs = Array.from(document.querySelectorAll('.tab'));
let lastClickTs = 0;
tabs.forEach(t => t.addEventListener('click', e => {{
  e.preventDefault();
  const el = document.getElementById(t.dataset.target);
  if (!el) return;
  // mark active immediately and suppress scroll-spy for a moment;
  // content-visibility sections can report wrong height during scrollIntoView
  tabs.forEach(x => x.classList.toggle('active', x === t));
  lastClickTs = Date.now();
  el.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
}}));
const tabByTarget = new Map(tabs.map(t => [t.dataset.target, t]));
const sectionEls = Array.from(document.querySelectorAll('section.block[id]'));
function updateActiveTab() {{
  // suppress spy briefly after a tab click so smooth-scroll doesn't trigger flicker
  if (Date.now() - lastClickTs < 1500) return;
  const offset = 140;
  let current = sectionEls[0]?.id;
  for (const s of sectionEls) {{
    if (s.getBoundingClientRect().top - offset <= 10) current = s.id;
    else break;
  }}
  if (current && tabByTarget.has(current)) {{
    tabs.forEach(t => t.classList.toggle('active', t.dataset.target === current));
  }}
}}
let raf = null;
window.addEventListener('scroll', () => {{
  if (raf) return;
  raf = requestAnimationFrame(() => {{ updateActiveTab(); raf = null; }});
}}, {{ passive: true }});
updateActiveTab();

// =============================================================
// SAMPLE BROWSER
// =============================================================
const samples = data.samples || [];
const stemColors = data.stem_colors || {{}};
const slug = data.slug || 'song';
const SAVED_KEY = 'cipher:saved:' + slug;

// merge highlights as a synthesized "highlight" mode for filtering
// (each sample is its real mode; if it has hl, also count as highlight)
function effectiveModes(s) {{
  const m = [s.mode];
  if (s.hl) m.push('highlight');
  return m;
}}

// state
const COMPACT_LIMIT = 24;  // top-N samples shown in the report preview before "view full browser"
// stable per-session random key so 'random' sort doesn't reshuffle on every render
samples.forEach(s => {{ s._rand = Math.random(); }});
const SB = {{
  // prefer curated highlights when they exist; otherwise show everything
  mode: (data.n_highlights || 0) > 0 ? 'highlight' : 'all',
  stem: 'all',
  // longest-first by default — easier to preview than score-ranking when you don't yet trust the score
  sort: 'dur-desc',
  savedOnly: false,
  view: 'grid',
  zoom: 120,
  selected: null,
  filtered: [],
  saved: new Set(),
  compact: true,             // toggled by "view full browser" button or F key
}};
try {{
  const s = JSON.parse(localStorage.getItem(SAVED_KEY) || '[]');
  SB.saved = new Set(s);
}} catch (e) {{}}

function saveSaved() {{
  localStorage.setItem(SAVED_KEY, JSON.stringify([...SB.saved]));
}}

function applyFilters() {{
  SB.filtered = samples.filter(s => {{
    if (SB.mode !== 'all' && !effectiveModes(s).includes(SB.mode)) return false;
    if (SB.stem !== 'all' && s.stem !== SB.stem) return false;
    if (SB.savedOnly && !SB.saved.has(s.file)) return false;
    return true;
  }});
  switch (SB.sort) {{
    case 'time': SB.filtered.sort((a, b) => a.start - b.start); break;
    case 'dur-asc': SB.filtered.sort((a, b) => a.dur - b.dur); break;
    case 'dur-desc': SB.filtered.sort((a, b) => b.dur - a.dur); break;
    case 'score': SB.filtered.sort((a, b) => (b.score || 0) - (a.score || 0)); break;
    case 'stem': SB.filtered.sort((a, b) => a.stem.localeCompare(b.stem) || a.start - b.start); break;
    case 'random': SB.filtered.sort((a, b) => a._rand - b._rand); break;
  }}
}}

// count tiles in the first row of the current grid by comparing offsetTop;
// used for ↑/↓ row-jumping in keyboard nav. falls back to 1 (list view).
function gridColumns() {{
  if (SB.view === 'list') return 1;
  const tiles = container.querySelectorAll('.sb-tile');
  if (tiles.length < 2) return 1;
  const top0 = tiles[0].offsetTop;
  let n = 0;
  for (const t of tiles) {{ if (t.offsetTop === top0) n++; else break; }}
  return Math.max(1, n);
}}

function fmtSec(t) {{ return Math.floor(t/60) + ':' + String(Math.floor(t%60)).padStart(2,'0'); }}
function fmtDur(d) {{
  if (d < 1) return Math.round(d * 1000) + 'ms';
  return d.toFixed(2) + 's';
}}

function modeLabel(s) {{
  if (s.mode === 'loop') return 'loop ' + (s.bars || '?') + 'bar';
  if (s.mode === 'oneshot') return 'oneshot';
  if (s.mode === 'grid') return 'grid ' + (s.grid || '');
  if (s.mode === 'highlight') return 'highlight';
  return s.mode;
}}

const container = document.getElementById('sb-container');
const countsEl = document.getElementById('sb-counts');

// max duration across all (for relative bar width)
const maxDur = Math.max(0.5, ...samples.map(s => s.dur));

function tileHtml(s, isSelected) {{
  const stemCol = stemColors[s.stem] || '#888';
  const bw = Math.max(8, Math.min(100, (s.dur / maxDur) * 100)).toFixed(0) + '%';
  const saved = SB.saved.has(s.file);
  const sel = isSelected ? ' selected' : '';
  const sav = saved ? ' saved' : '';
  const hlTag = s.hl ? '★' : '';
  if (SB.view === 'list') {{
    return '<div class="sb-tile' + sel + sav + '" data-file="' + s.file + '" style="--stem-color: ' + stemCol + '; --bar-width: ' + bw + '">'
      + '<div class="sb-tile-mode">' + modeLabel(s) + '</div>'
      + '<div class="sb-tile-stem">' + s.stem + '</div>'
      + '<div class="sb-tile-bar"></div>'
      + '<div class="sb-tile-time">' + fmtSec(s.start) + '</div>'
      + '<div class="sb-tile-time">' + fmtDur(s.dur) + '</div>'
      + '<div class="sb-tile-sub" style="text-align:right">' + hlTag + (saved ? '★' : '') + '</div>'
      + '</div>';
  }}
  // grid + gallery share tile shape; gallery is just bigger via --sb-tile
  return '<div class="sb-tile' + sel + sav + '" data-file="' + s.file + '" style="--stem-color: ' + stemCol + '; --bar-width: ' + bw + '">'
    + '<div class="sb-tile-meta">'
    + '<span class="sb-tile-mode">' + modeLabel(s) + '</span>'
    + '<span class="sb-tile-time">' + fmtSec(s.start) + '</span>'
    + '</div>'
    + '<div class="sb-tile-bar"></div>'
    + '<div class="sb-tile-stem">' + s.stem + '</div>'
    + '<div class="sb-tile-sub">' + fmtDur(s.dur) + (s.score ? ' · score ' + s.score.toFixed(2) : '') + '</div>'
    + '</div>';
}}

function render() {{
  applyFilters();
  container.dataset.view = SB.view;
  container.style.setProperty('--sb-tile', SB.zoom + 'px');
  // compact mode shows just the top N picks
  const shown = SB.compact ? SB.filtered.slice(0, COMPACT_LIMIT) : SB.filtered;
  if (shown.length === 0) {{
    container.innerHTML = '<div class="sb-empty">no samples match these filters.</div>';
  }} else {{
    container.innerHTML = shown.map(s => tileHtml(s, s.file === SB.selected)).join('');
  }}
  countsEl.textContent = SB.filtered.length + ' samples · '
    + (SB.savedOnly ? '♥ saved only · ' : '')
    + 'mode: ' + SB.mode + ' · stem: ' + SB.stem + ' · sort: ' + SB.sort;
  // update the compact-mode hint to reflect actual counts
  const hint = document.querySelector('.sb-compact-hint');
  if (hint) {{
    hint.textContent = SB.filtered.length > COMPACT_LIMIT
      ? `showing top ${{COMPACT_LIMIT}} of ${{SB.filtered.length}} samples — open the full browser to crate-dig`
      : `${{SB.filtered.length}} samples — open the full browser to crate-dig`;
  }}
  // re-find selected if still in filtered list
  if (SB.selected && !SB.filtered.find(s => s.file === SB.selected)) {{
    SB.selected = null;
  }}
}}

// toggle between compact-preview and dedicated fullscreen browser
function setSamplesFullscreen(on) {{
  SB.compact = !on;
  const sec = document.getElementById('samples-section');
  sec.classList.toggle('compact', SB.compact);
  sec.classList.toggle('fullscreen', !SB.compact);
  document.body.classList.toggle('samples-fullscreen', !SB.compact);
  if (!SB.compact) {{
    // focus the container so keyboard nav works immediately; keep user's filter/sort (default: highlight + score)
    container.focus({{ preventScroll: true }});
  }} else {{
    sec.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
  }}
  render();
}}

// shared now-playing wavesurfer
let npWs = null;
let npAudio = null;
let npCurrent = null;
const npTitle = document.getElementById('sb-np-title');
const npSub = document.getElementById('sb-np-sub');
const npPlay = document.getElementById('sb-np-play');
const npSave = document.getElementById('sb-np-save');
const npDl = document.getElementById('sb-np-dl');

function selectSample(file) {{
  const s = samples.find(x => x.file === file);
  if (!s) return;
  SB.selected = file;
  // visual update
  container.querySelectorAll('.sb-tile').forEach(t => t.classList.toggle('selected', t.dataset.file === file));
  // scroll into view
  const tile = container.querySelector('.sb-tile.selected');
  if (tile) tile.scrollIntoView({{ block: 'nearest', behavior: 'smooth' }});
  // update np
  npTitle.textContent = s.stem + ' · ' + modeLabel(s) + (s.hl ? ' — ' + s.hl.reason : '');
  npSub.textContent = 'at ' + fmtSec(s.start) + ' · ' + fmtDur(s.dur) + (s.score ? ' · score ' + s.score.toFixed(2) : '') + ' · ' + s.file;
  npSave.textContent = SB.saved.has(file) ? '★' : '☆';
  npSave.classList.toggle('saved', SB.saved.has(file));
  npDl.href = s.url;
  npDl.download = s.file.split('/').pop();
  // choke-group: stop previous sample before swapping in the new one
  if (npAudio) {{ try {{ npAudio.pause(); npAudio.src = ''; }} catch (e) {{}} }}
  if (npWs) npWs.destroy();
  npAudio = new Audio();
  npAudio.preload = 'none';
  npAudio.src = s.url;
  npWs = WaveSurfer.create({{
    container: '#ws-np',
    media: npAudio,
    waveColor: (stemColors[s.stem] || '#888') + '90',
    progressColor: stemColors[s.stem] || '#fff',
    cursorColor: '#fff',
    cursorWidth: 1,
    height: 50,
    barWidth: 1.5, barGap: 0, barRadius: 0.5,
    normalize: true,
  }});
  npWs.on('play', () => setNpPlaying(true));
  npWs.on('pause', () => setNpPlaying(false));
  npWs.on('finish', () => setNpPlaying(false));
  npWs.on('click', () => {{
    if (!npWs.isPlaying()) {{ mainWs.pause(); stemPlayers.forEach(p => p.pause()); npWs.play(); }}
  }});
  npCurrent = file;
}}

function setNpPlaying(p) {{
  npPlay.classList.toggle('playing', p);
  npPlay.querySelector('.play-icon').style.display = p ? 'none' : '';
  npPlay.querySelector('.pause-icon').style.display = p ? '' : 'none';
}}

function togglePlayNp() {{
  if (!npWs) return;
  if (npWs.isPlaying()) npWs.pause();
  else {{ mainWs.pause(); stemPlayers.forEach(p => p.pause()); npWs.play(); }}
}}

function toggleSaved(file) {{
  if (!file) return;
  if (SB.saved.has(file)) SB.saved.delete(file);
  else SB.saved.add(file);
  saveSaved();
  if (typeof updateSavedCount === 'function') updateSavedCount();
  // update UI
  const tile = container.querySelector('.sb-tile[data-file="' + CSS.escape(file) + '"]');
  if (tile) tile.classList.toggle('saved', SB.saved.has(file));
  if (file === SB.selected) {{
    npSave.textContent = SB.saved.has(file) ? '★' : '☆';
    npSave.classList.toggle('saved', SB.saved.has(file));
  }}
  // if filter is "saved only", re-render so unsaved disappear
  if (SB.savedOnly) render();
}}

// event wiring
container.addEventListener('click', e => {{
  const tile = e.target.closest('.sb-tile');
  if (!tile) return;
  selectSample(tile.dataset.file);
  setTimeout(togglePlayNp, 30);
}});
// mode toggle buttons — segmented control, single-select
function syncModeButtons() {{
  document.querySelectorAll('#sb-mode-toggles .sb-mode-btn').forEach(b =>
    b.classList.toggle('active', b.dataset.mode === SB.mode));
}}
document.querySelectorAll('#sb-mode-toggles .sb-mode-btn').forEach(b => {{
  b.addEventListener('click', () => {{ SB.mode = b.dataset.mode; syncModeButtons(); render(); }});
}});
// stem toggle buttons — single-select segmented control, mirrors mode buttons
function syncStemButtons() {{
  document.querySelectorAll('#sb-stem-toggles .sb-stem-btn').forEach(b =>
    b.classList.toggle('active', b.dataset.stem === SB.stem));
}}
document.querySelectorAll('#sb-stem-toggles .sb-stem-btn').forEach(b => {{
  b.addEventListener('click', () => {{ SB.stem = b.dataset.stem; syncStemButtons(); render(); }});
}});
document.getElementById('sb-sort').addEventListener('change', e => {{ SB.sort = e.target.value; render(); }});
// saved-only is a heart toggle now — currentTarget is the button (click may land on the inner svg)
document.getElementById('sb-saved-only').addEventListener('click', e => {{
  SB.savedOnly = !SB.savedOnly;
  e.currentTarget.dataset.active = SB.savedOnly;
  render();
}});
// flash a small inline hint near the dl-saved button (auto-fades)
function flashDlSavedHint(msg) {{
  const btn = document.getElementById('sb-dl-saved');
  if (!btn) return;
  let hint = document.getElementById('sb-dl-saved-hint');
  if (!hint) {{
    hint = document.createElement('span');
    hint.id = 'sb-dl-saved-hint';
    hint.style.cssText = 'margin-left:8px;font-size:12px;opacity:.85';
    btn.insertAdjacentElement('afterend', hint);
  }}
  hint.textContent = msg;
  clearTimeout(flashDlSavedHint._t);
  flashDlSavedHint._t = setTimeout(() => {{ if (hint) hint.textContent = ''; }}, 2500);
}}
async function downloadAllSaved() {{
  const files = [...SB.saved];
  if (!files.length) {{ flashDlSavedHint('no saved samples yet'); return; }}
  flashDlSavedHint('downloading ' + files.length + '…');
  let ok = 0, fail = 0;
  for (const f of files) {{
    try {{
      const resp = await fetch('samples/' + f);
      if (!resp.ok) throw new Error('http ' + resp.status);
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = f.split('/').pop();
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      ok++;
    }} catch (err) {{
      fail++;
      console.warn('download failed', f, err);
    }}
    // stagger so chromium prompts once and doesn't choke on N parallel fetches
    await new Promise(r => setTimeout(r, 150));
  }}
  flashDlSavedHint('downloaded ' + ok + (fail ? ' · ' + fail + ' failed' : ''));
}}
document.getElementById('sb-dl-saved').addEventListener('click', e => {{
  if (e.shiftKey) {{
    const list = [...SB.saved].join('\\n');
    if (!list) {{ flashDlSavedHint('no saved samples yet'); return; }}
    navigator.clipboard.writeText(list).then(
      () => flashDlSavedHint('copied ' + SB.saved.size + ' paths'),
      () => flashDlSavedHint('clipboard blocked')
    );
    return;
  }}
  downloadAllSaved();
}});
npPlay.addEventListener('click', togglePlayNp);
npSave.addEventListener('click', () => toggleSaved(SB.selected));

// fullscreen / compact toggles
document.querySelectorAll('.sb-fullscreen-open, .sb-viewmore').forEach(b => {{
  b.addEventListener('click', () => setSamplesFullscreen(true));
}});
document.querySelector('.sb-fullscreen-close').addEventListener('click', () => setSamplesFullscreen(false));

// keyboard navigation when sample browser has focus (or no input focused)
function isTypingTarget(el) {{
  if (!el) return false;
  const tag = el.tagName;
  return tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA' || el.isContentEditable;
}}
document.addEventListener('keydown', e => {{
  if (isTypingTarget(e.target)) return;
  const key = e.key.toLowerCase();
  // F is a page-level shortcut — opens/closes the dedicated sample browser from anywhere
  if (key === 'f') {{
    setSamplesFullscreen(SB.compact);  // compact → fullscreen; fullscreen → compact
    e.preventDefault();
    return;
  }}
  // Esc always closes fullscreen if open
  if (key === 'escape' && !SB.compact) {{
    setSamplesFullscreen(false);
    e.preventDefault();
    return;
  }}
  // remaining shortcuts only apply when sample browser has focus (or fullscreen is active)
  const inSb = !SB.compact || document.activeElement === container ||
               container.contains(document.activeElement) ||
               document.getElementById('samples-section').contains(document.activeElement);
  if (!inSb) return;
  if (key === 's' && SB.selected) {{ toggleSaved(SB.selected); e.preventDefault(); return; }}
  if (key === 'b') {{
    SB.savedOnly = !SB.savedOnly;
    document.getElementById('sb-saved-only').dataset.active = SB.savedOnly;
    render(); e.preventDefault(); return;
  }}
  if (key === 'd') {{ downloadAllSaved(); e.preventDefault(); return; }}
  if (key === 'm') {{
    const modes = ['all','highlight','oneshot','loop','grid'];
    SB.mode = modes[(modes.indexOf(SB.mode) + 1) % modes.length];
    syncModeButtons();
    render(); e.preventDefault(); return;
  }}
  if (key === 't') {{
    const stms = ['all','vocals','drums','bass','guitar','piano','other'];
    SB.stem = stms[(stms.indexOf(SB.stem) + 1) % stms.length];
    syncStemButtons();
    render(); e.preventDefault(); return;
  }}
  if (key === ' ') {{ togglePlayNp(); e.preventDefault(); return; }}
  // navigation — in grid view, ↑/↓ jump by a row's worth of tiles; in list/gallery they're ±1
  const idx = SB.filtered.findIndex(s => s.file === SB.selected);
  let next = idx;
  const step = (key === 'arrowup' || key === 'arrowdown') ? gridColumns() : 1;
  if (key === 'arrowright') next = Math.min(SB.filtered.length - 1, idx + 1);
  else if (key === 'arrowleft') next = Math.max(0, idx - 1);
  else if (key === 'arrowdown') next = Math.min(SB.filtered.length - 1, idx + step);
  else if (key === 'arrowup') next = Math.max(0, idx - step);
  else if (key === 'home') next = 0;
  else if (key === 'end') next = SB.filtered.length - 1;
  else return;
  e.preventDefault();
  if (next === -1) next = 0;
  if (SB.filtered[next]) selectSample(SB.filtered[next].file);
}});

// sync the toolbar with SB defaults so the visible UI matches state on first paint
syncModeButtons();
syncStemButtons();
document.getElementById('sb-sort').value = SB.sort;

// initial render (only if there are samples)
if (samples.length > 0) {{
  render();
}} else {{
  container.innerHTML = '<div class="sb-empty">no samples chopped yet. run <code class="kbd">./chop.sh ' + slug + '</code> to populate this section.</div>';
  countsEl.textContent = '0 samples';
}}
</script>
<script>
(function() {{
  const svg = document.getElementById('piano');
  const chName = document.querySelector('.ch-name');
  const chNotes = document.getElementById('piano-notes');
  const WHITE_NOTES = ['C','D','E','F','G','A','B'];
  const BLACK_NOTES = ['C#','D#','F#','G#','A#'];
  const W = 50, H = 120, BW = 30, BH = 78;
  const octaves = 2;
  let xCursor = 0;
  for (let o = 0; o < octaves; o++) {{
    for (const n of WHITE_NOTES) {{
      const k = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
      k.setAttribute('x', xCursor);
      k.setAttribute('y', 0);
      k.setAttribute('width', W);
      k.setAttribute('height', H);
      k.setAttribute('class', 'key-white');
      k.dataset.note = n;
      k.dataset.oct = o;
      svg.appendChild(k);
      const t = document.createElementNS('http://www.w3.org/2000/svg', 'text');
      t.setAttribute('x', xCursor + W/2);
      t.setAttribute('y', H - 8);
      t.setAttribute('text-anchor', 'middle');
      t.setAttribute('class', 'key-label');
      t.setAttribute('fill', '#a09c92');
      t.setAttribute('pointer-events', 'none');
      t.textContent = n.replace('#', '♯');
      svg.appendChild(t);
      xCursor += W;
    }}
  }}
  const blackOffsets = {{ 'C#': 1, 'D#': 2, 'F#': 4, 'G#': 5, 'A#': 6 }};
  for (let o = 0; o < octaves; o++) {{
    for (const n of BLACK_NOTES) {{
      const after = blackOffsets[n] - 1;
      const x = (o * 7 + after) * W + W - BW/2;
      const k = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
      k.setAttribute('x', x);
      k.setAttribute('y', 0);
      k.setAttribute('width', BW);
      k.setAttribute('height', BH);
      k.setAttribute('class', 'key-black');
      k.dataset.note = n;
      k.dataset.oct = o;
      svg.appendChild(k);
    }}
  }}
  svg.setAttribute('width', octaves * 7 * W);
  svg.setAttribute('viewBox', `0 0 ${{octaves * 7 * W}} ${{H}}`);

  // simple voicing: light each chord tone exactly once, ascending from the root.
  // chord notes arrive in root-position order (root, 3rd, 5th, ...); bump octave
  // whenever the next note's pitch class would otherwise sit below the previous.
  const PC = ['C','C#','D','D#','E','F','F#','G','G#','A','A#','B'];
  function simpleVoicing(notes) {{
    const out = [];
    let lastSemi = -1, oct = 0;
    for (const n of notes) {{
      let semi = PC.indexOf(n) + oct * 12;
      if (semi <= lastSemi) {{ oct++; semi += 12; }}
      if (oct >= octaves) break;
      out.push({{note: n, oct}});
      lastSemi = semi;
    }}
    return out;
  }}

  function highlight(notes, chord_text) {{
    svg.querySelectorAll('rect').forEach(r => r.classList.remove('lit'));
    simpleVoicing(notes).forEach(({{note, oct}}) => {{
      const r = svg.querySelector('rect[data-note="' + note + '"][data-oct="' + oct + '"]');
      if (r) r.classList.add('lit');
    }});
    if (chName) chName.textContent = chord_text.replace(/#/g, '♯');
    if (chNotes) chNotes.textContent = '· notes: ' + notes.map(n => n.replace('#', '♯')).join(', ');
  }}

  function activateChord(c) {{
    document.querySelectorAll('.chord.active').forEach(a => a.classList.remove('active'));
    if (!c) return;
    c.classList.add('active');
    const notes = (c.dataset.notes || '').split(' ').filter(Boolean);
    highlight(notes, c.dataset.chord || '');
  }}

  document.querySelectorAll('.chord').forEach(c => {{
    c.addEventListener('click', (e) => {{
      e.stopPropagation(); // don't double-fire the parent .ls-row click
      activateChord(c);
      const t = parseFloat(c.dataset.start);
      if (Number.isFinite(t) && typeof mainWs !== 'undefined') {{
        if (typeof stemPlayers !== 'undefined') stemPlayers.forEach(p => p.pause());
        mainWs.setTime(t);
        if (!mainWs.isPlaying()) mainWs.play();
      }}
    }});
  }});

  // expose for main-song timeupdate sync (lead-sheet auto-scroll lives on .ls-row, not chord chips)
  window.__activateChordAtTime = function(t) {{
    const chips = document.querySelectorAll('.chord[data-start]');
    let match = null;
    for (const c of chips) {{
      const a = parseFloat(c.dataset.start), z = parseFloat(c.dataset.end);
      if (t >= a && t < z) {{ match = c; break; }}
    }}
    if (match && !match.classList.contains('active')) activateChord(match);
  }};
}})();
</script>

</body></html>"""
    (out / "report.html").write_text(html)
    print(f"  [timing] render_report total: {time.perf_counter()-t_render_start:.2f}s")


def render_report_from_cache(out: Path) -> str | None:
    """Poor-man HMR: re-render report.html using cached intermediates on disk
    (analysis.json, chords.json, beats.txt, lyrics.json, original audio file).
    Returns the new HTML string, or None if the cache isn't populated yet."""
    summary_path = out / "analysis.json"
    if not summary_path.exists():
        return None
    summary = json.loads(summary_path.read_text())
    src = Path(summary["input"])
    if not src.exists():
        root = Path(__file__).parent
        src = next((c for c in (root / "media" / src.name, root / src.name) if c.exists()), None)
        if src is None:
            return None
        summary["input"] = str(src)  # keep the report's reanalyze form pointing at the live copy
    # same fallback for stems_dir — survives a repo move where the cached absolute path is stale
    if not Path(summary["stems_dir"]).is_dir():
        candidate = Path(__file__).parent / "analysis" / "stems" / "htdemucs_6s" / src.stem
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
    cover = next((out / c for c in ("cover.jpg", "cover.svg") if (out / c).exists()), None)
    # pass y=None so render_report only loads audio if it actually needs it
    # (i.e. ws_cache.json is stale or a plot png is older than the source)
    render_report(out, src, None, SR, summary, chords, beats, lyrics, cover)
    return (out / "report.html").read_text()


def download_youtube(url: str, target_dir: Path) -> Path:
    """Download audio from a YouTube (or other yt-dlp-supported) URL into target_dir. Returns the resulting file path."""
    target_dir.mkdir(parents=True, exist_ok=True)
    # use yt-dlp via its CLI for consistent behavior with --print after-download
    template = str(target_dir / "%(title)s [%(id)s].%(ext)s")
    print(f"  yt-dlp ← {url}")
    # extract just audio; webm or m4a depending on source. also grab the thumbnail.
    try:
        result = subprocess.run(
            [
                "uv", "run", "yt-dlp", "-f", "bestaudio",
                "--write-thumbnail", "--convert-thumbnails", "jpg",
                "-o", template, "--print", "after_move:filepath", "--no-simulate", url,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as e:
        # yt-dlp's real error (age-gated, geo-blocked, 403…) is on stderr — show it
        sys.exit(f"yt-dlp failed (rc={e.returncode}):\n{(e.stderr or '').strip()[-2000:]}")
    lines = [l for l in result.stdout.strip().splitlines() if l.strip()]
    if not lines:
        sys.exit(f"yt-dlp printed no output path for {url}")
    return Path(lines[-1]).resolve()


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
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
    return False


def _key_to_color(key: str) -> tuple[str, str]:
    """Map a key like 'G# major' / 'F minor' to two hex colors for the generative cover gradient."""
    root = key.split()[0]
    idx = PITCH_CLASSES.index(root) if root in PITCH_CLASSES else 0
    hue = (idx * 30) % 360                     # 12 keys → 12 hues around the wheel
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
    n_rings = max(4, min(12, int(round(bpm / 12))))   # 80bpm→7 rings, 140bpm→12, etc.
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
  {''.join(rings)}
  {''.join(dots)}
</svg>"""


def _ensure_cover(src: Path, out_dir: Path, key: str, bpm: float) -> Path | None:
    """Get a cover image for the song. Tries, in order:
      1. an existing image co-located with the source (jpg/png/webp from yt-dlp)
      2. fetching directly from i.ytimg.com using the YouTube ID in the filename
      3. a deterministic generative SVG fallback
    Returns the path to cover.{jpg,svg} in out_dir, or None if everything failed."""
    import shutil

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


def main(input_path: str, chop_mode: str = "all"):
    # if it's a URL, download first
    if input_path.startswith(("http://", "https://")):
        print(f"→ downloading: {input_path}")
        src = download_youtube(input_path, Path.cwd() / "media")
        print(f"→ saved: {src.name}")
    else:
        src = Path(input_path).resolve()
    if not src.exists():
        sys.exit(f"file not found: {src}")
    slug = slugify(src.name)
    out = Path("analysis") / slug
    out.mkdir(parents=True, exist_ok=True)
    (out / "stems").mkdir(exist_ok=True)
    (out / "midi").mkdir(exist_ok=True)

    print(f"→ analyzing: {src.name}")
    print(f"→ output:    {out}/")

    # 1. stems
    print("\n[1/5] demucs stem separation…")
    stems_root = (Path("analysis") / "stems").resolve()
    stem_dir = run_demucs(src, stems_root)
    bass_wav = stem_dir / "bass.wav"

    # 2. load audio once for librosa analysis
    print("\n[2/5] loading audio for analysis…")
    y, sr = load_audio(src, sr=SR, mono=True)
    duration = float(librosa.get_duration(y=y, sr=sr))
    print(f"  duration: {duration:.1f}s, sr: {sr}")

    # 3. key + tempo + beats
    print("\n[3/5] key, tempo, beats…")
    key_info = detect_key(y, sr)
    tempo_info = detect_tempo_and_beats(y, sr)
    print(f"  key: {key_info['key']} (conf {key_info['confidence']:.2f})")
    print(f"  bpm: {tempo_info['bpm']:.1f}, beats: {len(tempo_info['beats'])}")
    (out / "beats.txt").write_text("\n".join(f"{t:.4f}" for t in tempo_info["beats"]))

    # cover art: youtube thumbnail or deterministic generative fallback
    cover = _ensure_cover(src, out, key_info["key"], tempo_info["bpm"])
    if cover:
        print(f"  cover: {cover.name}")

    # 4. chord progression
    print("\n[4/5] chord progression…")
    chords = detect_chords(y, sr)
    (out / "chords.json").write_text(json.dumps(chords, indent=2))
    print(f"  {len(chords)} chord segments")

    # 5. MIDI: bass (pyin) + full (basic pitch)
    print("\n[5/5] MIDI transcription…")
    if bass_wav.exists():
        n_notes = bass_to_midi(bass_wav, out / "midi" / "bass.mid")
        print(f"  bass.mid: {n_notes} notes")
    else:
        print(f"  [skip] no bass stem at {bass_wav}")
    try:
        bp_midi = run_basic_pitch(src, out / "midi")
        print(f"  basic-pitch: {bp_midi.name}")
    except Exception as e:
        print(f"  [warn] basic-pitch failed: {e}")

    # 6. lyrics via whisperkit on isolated vocals
    print("\n[+] vocals → lyrics (whisperkit)…")
    lyrics = None
    vocals_wav = stem_dir / "vocals.wav"
    if vocals_wav.exists():
        try:
            lyrics = transcribe_vocals(vocals_wav, out / "lyrics")
            if lyrics is None:
                print("  [skip] whisperkit-cli not installed")
            else:
                (out / "lyrics.json").write_text(json.dumps(lyrics, indent=2))
                print(f"  {len(lyrics)} lyric segments")
        except Exception as e:
            print(f"  [warn] whisperkit failed: {e}")
    else:
        print(f"  [skip] no vocals stem at {vocals_wav}")

    # summary
    summary = {
        "input": str(src),
        "duration_sec": duration,
        "key": key_info,
        "bpm": tempo_info["bpm"],
        "n_beats": len(tempo_info["beats"]),
        "n_chord_segments": len(chords),
        "stems_dir": str(stem_dir),
    }
    (out / "analysis.json").write_text(json.dumps(summary, indent=2))

    # auto-chop samples from stems
    if chop_mode != "none":
        print(f"\n[+] chopping samples from stems (mode={chop_mode})…")
        all_modes = {"grid", "oneshots", "loops", "highlights"}
        modes = all_modes if chop_mode in ("all", "highlights") else {chop_mode}
        try:
            # provenance: thread sections through so each sample carries its section label
            try:
                sections = _detect_song_sections(y, sr, n_sections=8)
            except Exception:
                sections = []
            chop_analysis = {**summary, "sections": sections}
            idx = chop_stems(stem_dir, out / "samples", tempo_info["beats"], modes, analysis=chop_analysis)
            print(f"  index: {idx}")
        except Exception as e:
            print(f"  [warn] chop_stems failed: {e}")

    print("\n[+] rendering HTML report…")
    render_report(out, src, y, sr, summary, chords, tempo_info["beats"], lyrics, cover)

    print("\n=== summary ===")
    key = summary["key"]["key"]
    print(f"  key:      {key} (conf {summary['key']['confidence']:.2f})")
    print(f"  bpm:      {summary['bpm']:.1f}" + (f"  (half: {summary['bpm']/2:.1f})" if summary["bpm"] > 140 else ""))
    print(f"  duration: {int(duration//60)}:{int(duration%60):02d} ({duration:.1f}s)")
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


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("input", help="audio file or youtube URL")
    ap.add_argument("--chop-mode", default="all", choices=["all", "grid", "oneshots", "loops", "highlights", "none"])
    args = ap.parse_args()
    main(args.input, args.chop_mode)
