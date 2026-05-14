"""Music analysis pipeline: stems (Demucs) + key/BPM/beats/chords/bass-MIDI (librosa) + polyphonic MIDI (Basic Pitch)."""

import json
import os
import re
import subprocess
import sys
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
        )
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
    """Use librosa structural segmentation to find section boundaries."""
    try:
        bounds = librosa.segment.agglomerative(librosa.feature.chroma_cqt(y=y, sr=sr), n_sections)
        bound_times = librosa.frames_to_time(bounds, sr=sr)
        duration = librosa.get_duration(y=y, sr=sr)
        edges = list(bound_times) + [duration]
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


def render_report(out: Path, src: Path, y: np.ndarray, sr: int, summary: dict, chords: list[dict], beats: list[float], lyrics: list[dict] | None = None, cover: Path | None = None):
    """Render plots and write a self-contained HTML report."""
    duration = summary["duration_sec"]
    plots = out / "plots"
    plots.mkdir(exist_ok=True)
    sections = _detect_song_sections(y, sr, n_sections=8)
    beat_dur = 60.0 / summary["bpm"] if summary["bpm"] > 0 else 0.5

    # (waveform.png and stems_waveforms.png are now rendered interactively by wavesurfer.js in-browser)

    # 2. chord strip
    merged = _merge_short_chords(chords, min_dur=0.4)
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

    # 3. chromagram
    fig, ax = plt.subplots(figsize=(16, 3), dpi=110)
    chroma = librosa.feature.chroma_cqt(y=y, sr=sr, hop_length=2048)
    img = librosa.display.specshow(chroma, y_axis="chroma", x_axis="time", sr=sr, hop_length=2048, ax=ax, cmap="magma")
    fig.colorbar(img, ax=ax)
    _apply_mss(ax)
    ax.set_title("chromagram (pitch class energy over time)")
    fig.tight_layout()
    fig.savefig(plots / "chromagram.png", bbox_inches="tight", transparent=True)
    plt.close(fig)

    # 4. energy (RMS) + spectral centroid (brightness) over time
    hop = 2048
    rms = librosa.feature.rms(y=y, hop_length=hop)[0]
    rms_db = librosa.amplitude_to_db(rms, ref=np.max)
    centroid = librosa.feature.spectral_centroid(y=y, sr=sr, hop_length=hop)[0]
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

    # 5. tempogram (rhythmic structure)
    fig, ax = plt.subplots(figsize=(16, 3), dpi=110)
    tempogram = librosa.feature.tempogram(y=y, sr=sr, hop_length=512)
    librosa.display.specshow(tempogram, sr=sr, hop_length=512, x_axis="time", y_axis="tempo", ax=ax, cmap="magma")
    _apply_mss(ax)
    ax.set_title("tempogram (rhythmic energy by BPM over time)")
    fig.tight_layout()
    fig.savefig(plots / "tempogram.png", bbox_inches="tight", transparent=True)
    plt.close(fig)

    # chord progression summary (text) — group into rows of ~16 beats for readability
    prog = _chord_progression_summary(merged, beat_dur)
    prog_lines = []
    cur_line = []
    cur_beats = 0
    for entry in prog:
        notes_attr = " ".join(entry["notes"])
        chip = f'<span class="chord" data-notes="{notes_attr}" data-chord="{entry["chord"]}">{_sharp(entry["chord"])}<sub>{entry["beats"]}</sub></span>'
        cur_line.append(chip)
        cur_beats += entry["beats"]
        if cur_beats >= 16:
            prog_lines.append(" → ".join(cur_line))
            cur_line = []
            cur_beats = 0
    if cur_line:
        prog_lines.append(" → ".join(cur_line))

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
    stem_files = sorted(Path(summary["stems_dir"]).glob("*.wav"))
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
    # compute peaks for main + each stem; embed as JSON for wavesurfer instant render
    print("  computing waveform peaks…")
    main_peaks = _compute_peaks(y, n=2400)
    stems_data = []
    for s in stem_files:
        ys, _ = librosa.load(str(s), sr=8000, mono=True)
        name = s.name.replace(".wav", "")
        stems_data.append({
            "name": name,
            "label": name,
            "desc": stem_descriptions.get(s.name, ""),
            "url": f"{stems_rel}/{s.name}",
            "color": stem_colors.get(s.name, "#5b8def"),
            "peaks": _compute_peaks(ys, n=1400),
            "duration": float(len(ys) / 8000),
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
                "score": round(float(s.get("score", 0)), 3) if s.get("score") is not None else None,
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
        "slug": slugify(src.name),
    }
    ws_data_json = json.dumps(ws_data, separators=(",", ":"))

    # interactive stem players (wavesurfer mounts into these divs)
    stem_blocks = "".join(
        f'    <div class="stem" data-name="{s["name"]}">'
        f'<button class="ws-play" data-target="stem-{s["name"]}" aria-label="play {s["name"]}"><svg viewBox="0 0 16 16" width="14" height="14"><path class="play-icon" d="M3 2 L13 8 L3 14 Z"/><path class="pause-icon" d="M3 2 H6 V14 H3 Z M10 2 H13 V14 H10 Z" style="display:none"/></svg></button>'
        f'<div class="stem-meta"><div class="stem-label">{s["label"]}</div><div class="stem-desc">{s["desc"]}</div></div>'
        f'<div class="stem-ws" id="ws-stem-{s["name"]}"></div>'
        f'<div class="stem-time" id="time-stem-{s["name"]}">0:00</div>'
        f'</div>\n'
        for s in stems_data
    )

    prog_html = "<br>".join(prog_lines) if prog_lines else "(no chords detected)"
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

    # rebuild lyrics_section in new style if present
    if lyrics:
        lyric_rows = "".join(
            f'<div class="lyric-row"><span class="lyric-t">{_fmt_mss(l["start"])}</span><span class="lyric-text">{l["text"]}</span></div>'
            for l in lyrics
        )
        lyrics_info = _info("Whisper transcription of the isolated vocals stem. May skip instrumental passages or invent phrases when the model isn't sure.")
        lyrics_section = f'''
<section class="block" id="sec-lyrics">
  <header class="block-head">
    <span class="num">06</span>
    <h2 class="display">Lyrics<em> — transcribed</em></h2>
    {lyrics_info}
  </header>
  <div class="lyrics-box">{lyric_rows}</div>
</section>'''
    else:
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
                    'Click a tile to play. Keys: '
                    '<code class="kbd">S</code> save, <code class="kbd">F</code> filter to saved, '
                    '<code class="kbd">←↑→↓</code> navigate, <code class="kbd">space</code> play, '
                    '<code class="kbd">1/2/3</code> view, <code class="kbd">M/T</code> cycle mode/stem.')
    info_chroma = "Energy in each of the 12 pitch classes across time. Bright horizontal bands reveal which notes dominate when; the brightest rows often correlate with the song's tonal center."
    info_energy = "Top: RMS loudness in decibels — peaks mark emotional crescendos. Bottom: spectral centroid in Hz — rises with treble content, cymbals, distortion, vocal sibilance."
    info_tempo = "Rhythmic energy by candidate BPM at each moment. The brightest horizontal band is the song's tempo; harmonics appear at half- and double-time. Wobbles reveal tempo drift or ambiguous downbeats."

    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{src.stem} — analysis</title>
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
    padding: 0.55rem 2.5rem 0.5rem;
  }}
  .topbar-row {{
    display: grid;
    grid-template-columns: 2.4rem minmax(140px, 1fr) minmax(220px, 2fr) 5rem;
    gap: 0.9rem; align-items: center;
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
    margin-top: 0.45rem; padding-bottom: 0.15rem;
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
  section.block {{ scroll-margin-top: 8.5rem; }}

  /* MASTHEAD ------------------------------------------------- */
  .mast {{ border-top: 1px solid var(--ink); padding-top: 1.2rem; margin-bottom: 3.5rem; }}
  .mast-grid {{
    display: grid; grid-template-columns: minmax(180px, 220px) 1fr; gap: 1.8rem; align-items: start;
  }}
  .mast-art {{
    width: 100%; aspect-ratio: 1 / 1; display: block;
    border: 1px solid var(--ink); object-fit: cover;
    box-shadow: 4px 4px 0 var(--ink); background: var(--paper);
  }}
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

  /* STEMS LIST ----------------------------------------------- */
  .stems-list {{ border-top: 1px solid var(--rule-soft); }}
  .stem {{
    display: grid;
    grid-template-columns: 2.4rem 9rem 1fr 4rem;
    align-items: center; gap: 1rem;
    padding: 0.9rem 0;
    border-bottom: 1px solid var(--rule-soft);
  }}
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
  .piano-wrap {{
    background: var(--paper-2);
    border: 1px solid var(--rule);
    padding: 1.4rem 1.6rem;
    margin: 1.6rem 0;
    text-align: center;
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

  .prog-box {{
    background: var(--paper-2);
    border: 1px solid var(--rule);
    padding: 1.5rem 1.7rem;
    margin: 1.6rem 0;
    font-family: 'Fraunces', Georgia, serif;
    font-size: 1.4rem;
    line-height: 2.6;
    color: var(--ink);
    letter-spacing: -0.005em;
  }}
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
  .lyrics-box {{
    background: var(--paper-2);
    border: 1px solid var(--rule);
    padding: 0.6rem 0;
    max-height: 480px;
    overflow-y: auto;
    column-rule: 1px solid var(--rule-soft);
  }}
  .lyric-row {{
    display: grid; grid-template-columns: 4rem 1fr;
    gap: 1.2rem;
    padding: 0.5rem 1.6rem;
    border-bottom: 1px solid var(--rule-soft);
    align-items: baseline;
  }}
  .lyric-row:last-child {{ border-bottom: none; }}
  .lyric-row:hover {{ background: var(--paper-3); }}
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
  .sb-filters {{ display: flex; gap: 0.9rem; flex-wrap: wrap; align-items: center; }}
  .sb-toolbar label {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.7rem; text-transform: uppercase; letter-spacing: 0.14em;
    color: var(--ink-soft);
    display: flex; align-items: center; gap: 0.5rem;
  }}
  .sb-toolbar select {{
    font-family: 'Fraunces', Georgia, serif; font-style: italic; font-weight: 420;
    font-size: 0.95rem; padding: 0.25rem 0.5rem;
    border: 1px solid var(--rule); background: var(--paper);
    color: var(--ink); border-radius: 3px;
    text-transform: lowercase; letter-spacing: 0;
  }}
  .sb-toolbar input[type=range] {{ accent-color: var(--accent); width: 110px; }}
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
  .sb-zoom {{ flex: 1; }}
  .sb-views {{
    display: flex; gap: 0; border: 1px solid var(--rule); border-radius: 3px;
    overflow: hidden;
  }}
  .sb-view {{
    background: var(--paper); border: none; padding: 0.45rem 0.6rem;
    cursor: pointer; color: var(--ink-soft);
    border-right: 1px solid var(--rule);
    transition: background 0.12s, color 0.12s;
  }}
  .sb-view:last-child {{ border-right: none; }}
  .sb-view:hover {{ background: var(--paper-3); color: var(--ink); }}
  .sb-view.active {{ background: var(--ink); color: var(--paper); }}
  .sb-view svg {{ fill: currentColor; display: block; }}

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
    .block-head {{ flex-direction: column; gap: 0.2rem; }}
  }}
</style>
</head><body>
<div class="topbar-wrap">
  <div class="topbar">
    <div class="topbar-row">
      <button class="topbar-play" id="topbar-play" aria-label="play"><svg viewBox="0 0 16 16" width="14" height="14"><path class="play-icon" d="M3 2 L13 8 L3 14 Z"/><path class="pause-icon" d="M3 2 H6 V14 H3 Z M10 2 H13 V14 H10 Z" style="display:none"/></svg></button>
      <div class="topbar-title">{src.stem.split(' [')[0]}<span class="topbar-sub">{_sharp(key)} · {bpm:.0f} bpm · {_fmt_mss(duration)}</span></div>
      <div class="topbar-ws"><div id="ws-mini"></div></div>
      <div class="topbar-time"><span id="time-mini">0:00</span></div>
    </div>
    <nav class="topbar-tabs">
      <a class="tab" href="#sec-shape" data-target="sec-shape"><span class="tab-num">01</span>shape</a>
      <a class="tab" href="#sec-stems" data-target="sec-stems"><span class="tab-num">02</span>stems</a>
      <a class="tab" href="#sec-data" data-target="sec-data"><span class="tab-num">03</span>data</a>
      <a class="tab" href="#sec-chords" data-target="sec-chords"><span class="tab-num">04</span>chords</a>
      <a class="tab" href="#sec-voicings" data-target="sec-voicings"><span class="tab-num">05</span>piano</a>
      {'<a class="tab" href="#sec-lyrics" data-target="sec-lyrics"><span class="tab-num">06</span>lyrics</a>' if lyrics else ''}
      <a class="tab" href="#samples-section" data-target="samples-section"><span class="tab-num">07</span>samples</a>
      <a class="tab" href="#sec-chromagram" data-target="sec-chromagram"><span class="tab-num">08</span>chroma</a>
      <a class="tab" href="#sec-loudness" data-target="sec-loudness"><span class="tab-num">09</span>loudness</a>
      <a class="tab" href="#sec-tempogram" data-target="sec-tempogram"><span class="tab-num">10</span>tempo</a>
    </nav>
  </div>
</div>

<div class="wrap">

<header class="mast">
  <div class="mast-grid">
    {f'<img class="mast-art" src="{cover.name}" alt="cover art for {src.stem}">' if cover else ''}
    <div class="mast-text">
      <div class="mast-meta">
        <span><strong>Analisi</strong> · Music Analysis Report</span>
        <span>{_fmt_mss(duration)} · {bpm:.0f} bpm · {_sharp(key)}</span>
      </div>
      <h1 class="title">{title_html}</h1>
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
<p class="meta-line"><span class="meta-label">Sections</span> {sections_html}</p>

<section class="block" id="sec-shape">
  <header class="block-head">
    <span class="num">01</span>
    <h2 class="display">Song Shape<em> — interactive waveform &amp; sections</em></h2>
    {_info(info_shape)}
  </header>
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
    <h2 class="display">Isolated Stems<em> — six channels</em></h2>
    {_info(info_stems)}
  </header>
  <div class="stems-list">
{stem_blocks}
  </div>
</section>

<section class="block" id="sec-data">
  <header class="block-head">
    <span class="num">03</span>
    <h2 class="display">Data <em>&amp;</em> MIDI</h2>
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

<section class="block" id="sec-chords">
  <header class="block-head">
    <span class="num">04</span>
    <h2 class="display">Chord Progression<em> — over time</em></h2>
    {_info(info_chords)}
  </header>
  <div class="plot"><img src="plots/chords.png"></div>
</section>

<section class="block" id="sec-voicings">
  <header class="block-head">
    <span class="num">05</span>
    <h2 class="display">Voicings<em> — tap to play</em></h2>
    {_info(info_voicings)}
  </header>
  <div class="piano-wrap">
    <div class="piano-label" id="piano-label"><span class="ch-name">—</span><span id="piano-notes">tap a chord to highlight notes</span></div>
    <svg id="piano" width="700" height="120" viewBox="0 0 700 120"></svg>
  </div>
  <div class="prog-box" id="prog-box">{prog_html}</div>
</section>

{lyrics_section}

<section class="block" id="samples-section">
  <header class="block-head">
    <span class="num">07</span>
    <h2 class="display">Sample Browser<em> — chopped &amp; ready</em></h2>
    {_info(info_samples)}
  </header>

  <div class="sb-toolbar">
    <div class="sb-filters">
      <label>Mode <select id="sb-mode">
        <option value="all">all</option>
        <option value="highlight">highlights</option>
        <option value="oneshot">oneshots</option>
        <option value="loop">loops</option>
        <option value="grid">grid</option>
      </select></label>
      <label>Stem <select id="sb-stem">
        <option value="all">all</option>
        <option value="vocals">vocals</option>
        <option value="drums">drums</option>
        <option value="bass">bass</option>
        <option value="guitar">guitar</option>
        <option value="piano">piano</option>
        <option value="other">other</option>
      </select></label>
      <label>Sort <select id="sb-sort">
        <option value="time">time in song</option>
        <option value="dur-asc">duration ↑</option>
        <option value="dur-desc">duration ↓</option>
        <option value="score">score</option>
        <option value="stem">stem</option>
      </select></label>
      <button id="sb-saved-only" class="sb-toggle" data-active="false" title="show saved only (F)">★ saved only</button>
    </div>
    <div class="sb-zoom">
      <label>Zoom <input id="sb-zoom" type="range" min="60" max="280" value="120" step="10"></label>
    </div>
    <div class="sb-views" role="tablist">
      <button class="sb-view active" data-view="grid" title="grid view (1)"><svg viewBox="0 0 16 16" width="14" height="14"><rect x="1" y="1" width="6" height="6"/><rect x="9" y="1" width="6" height="6"/><rect x="1" y="9" width="6" height="6"/><rect x="9" y="9" width="6" height="6"/></svg></button>
      <button class="sb-view" data-view="list" title="list view (2)"><svg viewBox="0 0 16 16" width="14" height="14"><rect x="1" y="2" width="14" height="2"/><rect x="1" y="7" width="14" height="2"/><rect x="1" y="12" width="14" height="2"/></svg></button>
      <button class="sb-view" data-view="gallery" title="gallery view (3)"><svg viewBox="0 0 16 16" width="14" height="14"><rect x="1" y="1" width="14" height="9"/><rect x="1" y="12" width="4" height="3"/><rect x="6" y="12" width="4" height="3"/><rect x="11" y="12" width="4" height="3"/></svg></button>
    </div>
  </div>

  <div class="sb-counts" id="sb-counts"></div>
  <div class="sb-container" id="sb-container" data-view="grid" tabindex="0"></div>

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
</section>

<section class="block" id="sec-chromagram">
  <header class="block-head">
    <span class="num">08</span>
    <h2 class="display">Chromagram<em> — pitch class energy</em></h2>
    {_info(info_chroma)}
  </header>
  <div class="plot"><img src="plots/chromagram.png"></div>
</section>

<section class="block" id="sec-loudness">
  <header class="block-head">
    <span class="num">09</span>
    <h2 class="display">Loudness <em>&amp;</em> Brightness</h2>
    {_info(info_energy)}
  </header>
  <div class="plot"><img src="plots/energy.png"></div>
</section>

<section class="block" id="sec-tempogram">
  <header class="block-head">
    <span class="num">10</span>
    <h2 class="display">Tempogram<em> — rhythmic structure</em></h2>
    {_info(info_tempo)}
  </header>
  <div class="plot"><img src="plots/tempogram.png"></div>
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
  // pre-build our own <audio> so we control prefetch behavior
  const audio = new Audio();
  audio.preload = 'none';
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
// regions need the waveform to exist first; addRegion right after create works for peaks-only init
const sectionRegions = data.sections.map((s, i) => {{
  const c = SECT_PALETTE[i % SECT_PALETTE.length];
  return mainRegions.addRegion({{
    start: s.start, end: s.end,
    color: hexToRgba(c, 0.08),
    content: s.label,
    drag: false, resize: false,
    id: 'sect-' + i,
  }});
}});
// after regions render, paint a thin colored top-border on each so boundaries pop without obscuring the waveform.
queueMicrotask(() => {{
  document.querySelectorAll('#ws-main [part="region"]').forEach((el, i) => {{
    const c = SECT_PALETTE[i % SECT_PALETTE.length];
    el.style.borderTop = `2px solid ${{c}}`;
    el.style.borderRadius = '0';
    const content = el.querySelector('[part="region-content"]');
    if (content) {{
      content.style.cssText += `;font-family:'JetBrains Mono',monospace;font-size:0.62rem;letter-spacing:0.08em;text-transform:uppercase;color:${{c}};padding:2px 6px;background:rgba(251,250,247,0.85);border-left:2px solid ${{c}};margin:0;`;
    }}
  }});
}});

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
    onPlay: () => {{ mainWs.pause(); }},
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
const SAVED_KEY = 'analisi:saved:' + slug;

// merge highlights as a synthesized "highlight" mode for filtering
// (each sample is its real mode; if it has hl, also count as highlight)
function effectiveModes(s) {{
  const m = [s.mode];
  if (s.hl) m.push('highlight');
  return m;
}}

// state
const SB = {{
  mode: 'all',
  stem: 'all',
  sort: 'time',
  savedOnly: false,
  view: 'grid',
  zoom: 120,
  selected: null,
  filtered: [],
  saved: new Set(),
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
  }}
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
  if (SB.filtered.length === 0) {{
    container.innerHTML = '<div class="sb-empty">no samples match these filters.</div>';
  }} else {{
    container.innerHTML = SB.filtered.map(s => tileHtml(s, s.file === SB.selected)).join('');
  }}
  countsEl.textContent = SB.filtered.length + ' samples · '
    + (SB.savedOnly ? '★ saved only · ' : '')
    + 'mode: ' + SB.mode + ' · stem: ' + SB.stem + ' · sort: ' + SB.sort
    + ' · view: ' + SB.view;
  // re-find selected if still in filtered list
  if (SB.selected && !SB.filtered.find(s => s.file === SB.selected)) {{
    SB.selected = null;
  }}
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
  // build wavesurfer fresh per sample (small audio, fast)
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
document.getElementById('sb-mode').addEventListener('change', e => {{ SB.mode = e.target.value; render(); }});
document.getElementById('sb-stem').addEventListener('change', e => {{ SB.stem = e.target.value; render(); }});
document.getElementById('sb-sort').addEventListener('change', e => {{ SB.sort = e.target.value; render(); }});
document.getElementById('sb-saved-only').addEventListener('click', e => {{
  SB.savedOnly = !SB.savedOnly;
  e.target.dataset.active = SB.savedOnly;
  render();
}});
document.getElementById('sb-zoom').addEventListener('input', e => {{
  SB.zoom = parseInt(e.target.value);
  container.style.setProperty('--sb-tile', SB.zoom + 'px');
}});
document.querySelectorAll('.sb-view').forEach(btn => {{
  btn.addEventListener('click', () => {{
    document.querySelectorAll('.sb-view').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    SB.view = btn.dataset.view;
    render();
  }});
}});
npPlay.addEventListener('click', togglePlayNp);
npSave.addEventListener('click', () => toggleSaved(SB.selected));

// keyboard navigation when sample browser has focus (or no input focused)
function isTypingTarget(el) {{
  if (!el) return false;
  const tag = el.tagName;
  return tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA' || el.isContentEditable;
}}
document.addEventListener('keydown', e => {{
  if (isTypingTarget(e.target)) return;
  // require focus to be in or near the sample browser to avoid hijacking
  const inSb = document.activeElement === container || container.contains(document.activeElement) ||
               document.getElementById('samples-section').contains(document.activeElement) ||
               !document.activeElement || document.activeElement === document.body;
  if (!inSb) return;
  const key = e.key.toLowerCase();
  if (key === 's' && SB.selected) {{ toggleSaved(SB.selected); e.preventDefault(); return; }}
  if (key === 'f') {{
    SB.savedOnly = !SB.savedOnly;
    document.getElementById('sb-saved-only').dataset.active = SB.savedOnly;
    render(); e.preventDefault(); return;
  }}
  if (key === '1' || key === '2' || key === '3') {{
    const v = {{'1':'grid', '2':'list', '3':'gallery'}}[key];
    document.querySelectorAll('.sb-view').forEach(b => b.classList.toggle('active', b.dataset.view === v));
    SB.view = v; render(); e.preventDefault(); return;
  }}
  if (key === 'm') {{
    const modes = ['all','highlight','oneshot','loop','grid'];
    SB.mode = modes[(modes.indexOf(SB.mode) + 1) % modes.length];
    document.getElementById('sb-mode').value = SB.mode;
    render(); e.preventDefault(); return;
  }}
  if (key === 't') {{
    const stms = ['all','vocals','drums','bass','guitar','piano','other'];
    SB.stem = stms[(stms.indexOf(SB.stem) + 1) % stms.length];
    document.getElementById('sb-stem').value = SB.stem;
    render(); e.preventDefault(); return;
  }}
  if (key === ' ') {{ togglePlayNp(); e.preventDefault(); return; }}
  // navigation
  const idx = SB.filtered.findIndex(s => s.file === SB.selected);
  let next = idx;
  if (key === 'arrowright' || key === 'arrowdown') next = Math.min(SB.filtered.length - 1, idx + 1);
  else if (key === 'arrowleft' || key === 'arrowup') next = Math.max(0, idx - 1);
  else if (key === 'home') next = 0;
  else if (key === 'end') next = SB.filtered.length - 1;
  else return;
  e.preventDefault();
  if (next === -1) next = 0;
  if (SB.filtered[next]) selectSample(SB.filtered[next].file);
}});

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
      svg.appendChild(k);
    }}
  }}
  svg.setAttribute('width', octaves * 7 * W);
  svg.setAttribute('viewBox', `0 0 ${{octaves * 7 * W}} ${{H}}`);

  function highlight(notes, chord_text) {{
    svg.querySelectorAll('rect').forEach(r => r.classList.remove('lit'));
    notes.forEach(n => {{
      svg.querySelectorAll('rect[data-note="' + n + '"]').forEach(r => r.classList.add('lit'));
    }});
    if (chName) chName.textContent = chord_text.replace(/#/g, '♯');
    if (chNotes) chNotes.textContent = '· notes: ' + notes.map(n => n.replace('#', '♯')).join(', ');
  }}

  document.querySelectorAll('.chord').forEach(c => {{
    c.addEventListener('click', () => {{
      document.querySelectorAll('.chord.active').forEach(a => a.classList.remove('active'));
      c.classList.add('active');
      const notes = (c.dataset.notes || '').split(' ').filter(Boolean);
      highlight(notes, c.dataset.chord || '');
    }});
  }});
}})();
</script>

</body></html>"""
    (out / "report.html").write_text(html)


def download_youtube(url: str, target_dir: Path) -> Path:
    """Download audio from a YouTube (or other yt-dlp-supported) URL into target_dir. Returns the resulting file path."""
    target_dir.mkdir(parents=True, exist_ok=True)
    # use yt-dlp via its CLI for consistent behavior with --print after-download
    template = str(target_dir / "%(title)s [%(id)s].%(ext)s")
    print(f"  yt-dlp ← {url}")
    # extract just audio; webm or m4a depending on source. also grab the thumbnail.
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
    path_line = [l for l in result.stdout.strip().splitlines() if l.strip()][-1]
    return Path(path_line).resolve()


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
        src = download_youtube(input_path, Path.cwd())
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
    y, sr = librosa.load(str(src), sr=SR, mono=True)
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
    if bass_wav.exists():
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
            idx = chop_stems(stem_dir, out / "samples", tempo_info["beats"], modes)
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
