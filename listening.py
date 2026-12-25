"""Offline before/after previews. Render the joins rather than relying on browser looping."""

from html import escape
from pathlib import Path

import numpy as np
import soundfile as sf


def write_preview(out: Path, index: int, before: np.ndarray, after: np.ndarray, sr: int, bpm: float) -> dict:
    assets = out / "audio"
    assets.mkdir(exist_ok=True)
    beat = sr * 60 / bpm
    t = np.arange(round(sr * 0.04), dtype=np.float32) / sr
    click = (0.2 * np.sin(2 * np.pi * min(1500, sr / 4) * t) * np.exp(-120 * t))[:, None]
    files = {}

    for side, audio in (("before", before), ("after", after)):
        if len(audio) <= 10 * sr:
            start = 0
            preview = np.tile(audio, (3, 1))
        else:
            # Keep a real wrap and its original beat phase even on song-length inputs.
            span = min(len(audio), 15 * sr)
            start = len(audio) - span
            preview = np.concatenate((audio[start:], audio[:span]))

        peak = max(1.0, float(preview.max()), -float(preview.min()))
        preview *= 0.8 / peak
        loop, metronome = f"audio/{index:04d}-{side}.wav", f"audio/{index:04d}-{side}-metronome.wav"
        sf.write(out / loop, preview, sr, subtype="PCM_16")

        # Never reset the click at a join: timing errors should accumulate audibly.
        n = int(start / beat)
        while (pos := round(n * beat) - start) < len(preview):
            if pos >= 0:
                segment = preview[pos : pos + len(click)]
                segment += click[: len(segment)]
            n += 1
        sf.write(out / metronome, preview, sr, subtype="PCM_16")
        files[side] = {"loop": loop, "metronome": metronome}
    return files


_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sonic Cipher · Listening report</title>
<style>
:root { color-scheme: light dark; font: 16px/1.5 system-ui, sans-serif }
body { max-width: 56rem; padding: 1rem; margin: auto }
article { margin-top: 2rem; padding-top: 1rem; border-top: 1px solid #8887 }
h2 { font: bold 1rem/1.5 monospace; overflow-wrap: anywhere; margin: 0 }
h3 { margin: 0 }
.compare { display: grid; gap: 1.5rem; grid-template-columns: repeat(auto-fit, minmax(min(100%, 20rem), 1fr)) }
section { display: flex; flex-direction: column }
.flags { flex: 1; margin: .5rem 0; overflow-wrap: anywhere }
audio { display: block; width: 100%; margin: .25rem 0 .75rem }
</style></head><body>
<h1>Listening report</h1>
<p>Listen for clicks at the joins and drift against the metronome. Each preview plays three passes.
For clips over 10 seconds, it plays up to 15 seconds on each side of one join.</p>
<script>
let active;
document.addEventListener('play', event => {
  if (active && active !== event.target) active.pause();
  active = event.target;
}, true);
</script>
"""


def write_report(out: Path, rows: list[dict]) -> None:
    with (out / "index.html").open("w", encoding="utf-8") as page:
        page.write(_PAGE)
        for row in rows:
            name = escape(row["path"])
            note = " · Stretch skipped: over 6%" if row["stretch_skipped"] else ""
            page.write(f'<article><h2>{name}</h2><p>Metronome: {row["bpm"]:g} BPM{note}</p><div class="compare">')
            for side in ("before", "after"):
                result = row[side]
                flags = escape(", ".join(result["flags"])) or "No flags"
                page.write(
                    f"<section><h3>{side.title()} · {result['score']}/100 · {result['duration_sec']:.3f} s</h3>"
                    f'<p class="flags">{flags}</p>'
                )
                for key, label in (("loop", "Loop"), ("metronome", "With metronome")):
                    page.write(
                        f'<label>{label}<audio controls preload="none" aria-label="{name}, {side}, {label}" '
                        f'src="{escape(row["preview"][side][key])}"></audio></label>'
                    )
                page.write("</section>")
            page.write("</div></article>\n")
        page.write("</body></html>\n")
