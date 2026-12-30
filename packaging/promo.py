"""Build the promo page into dist/promo/ from one analyzed song, so every demo is Cipher's real output.

usage: uv run python packaging/promo.py LIBRARY
LIBRARY is a CIPHER_HOME holding one song analyzed with --profile full. The audio and the two
demo videos (.build/Cipher-*.mp4) stay out of Git. Use only a recording you can publish.
"""

from __future__ import annotations

import base64
import io
import json
import shutil
import sys
from pathlib import Path

import pretty_midi
import soundfile as sf
from scipy.signal import resample_poly

ROOT = Path(__file__).parent.parent.resolve()
sys.path.insert(0, str(ROOT))

import analyze  # noqa: E402
import separate  # noqa: E402
from fs_utils import STEM_MODEL  # noqa: E402

UP, DOWN = 80, 147  # 44.1 to 24 kHz: small enough to inline, so the page also works from file://
FIRST_BAR, BARS = 1, 4  # the stretch of the song the page plays
STEMS = {"drums": "Drums", "piano": "Keys", "guitar": "Guitar", "vocals": "Vocals"}


def clip(path: Path, start: float = 0, seconds: float | None = None) -> str:
    audio = separate.decode(path, start=start, seconds=seconds).mean(axis=0)
    wav = io.BytesIO()
    sf.write(wav, resample_poly(audio, UP, DOWN), separate.SR * UP // DOWN, format="WAV", subtype="PCM_16")
    return base64.b64encode(wav.getvalue()).decode()


def song_data(library: Path) -> dict:
    (analysis,) = (library / "analysis").glob("*/analysis.json")
    song = analysis.parent
    summary = json.loads(analysis.read_text())
    beats = [float(line) for line in (song / "beats.txt").read_text().split()]
    first = summary["downbeat_phase"] + FIRST_BAR * 4
    start, end = beats[first], beats[first + BARS * 4]

    def inside(a: float, b: float) -> tuple[float, float] | None:
        a, b = max(a, start), min(b, end)
        return (round(a - start, 3), round(b - start, 3)) if b - a > 0.02 else None

    chords = analyze._merge_short_chords(json.loads((song / "chords.json").read_text()))
    words = [w for line in json.loads((song / "lyrics.json").read_text()) for w in line["words"]]
    midi = pretty_midi.PrettyMIDI(str(song / "midi" / "mix_dettato.mid"))
    index = json.loads((song / "samples" / "index.json").read_text())["samples"]

    def cuts(stem: str, mode: str, count: int) -> list[str]:
        found = [s for s in index if s["stem"] == stem and s["mode"] == mode]
        found.sort(key=lambda s: s.get("bars") or 0)
        return [clip(song / "samples" / s["file"]) for s in found[:count]]

    stems = library / "analysis" / "stems" / STEM_MODEL / Path(summary["input"]).stem
    return {
        "key": summary["key"]["key"],
        "bpm": round(summary["bpm"]),
        "seconds": end - start,
        "stems": {name: clip(stems / f"{stem}.wav", start, end - start) for stem, name in STEMS.items()},
        "samples": {
            "Drum loop": cuts("drums", "loop", 1),
            "One-shots": cuts("drums", "oneshot", 4),
            "Keys": cuts("piano", "phrase", 1),
            "Guitar": cuts("guitar", "phrase", 1),
            "Vocals": cuts("vocals", "vocal_phrase", 3)[::2],  # the second is a repeat of the first
        },
        "chords": [(*t, c["chord"]) for c in chords if (t := inside(c["start"], c["end"]))],
        "words": [(*t, w["w"]) for w in words if (t := inside(w["start"], w["end"]))],
        "notes": [
            (*t, n.pitch, i.name)
            for i in midi.instruments
            if not i.is_drum
            for n in i.notes
            if (t := inside(n.start, n.end))
        ],
    }


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    out = ROOT / "dist" / "promo"
    data = song_data(Path(sys.argv[1]).resolve())
    out.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "packaging" / "promo.html", out / "index.html")
    for name in ("docs/cipher-banner.jpg", "assets/icon.png", "assets/hato-listening.png"):
        shutil.copy2(ROOT / name, out)
    for video in ("Cipher-landscape.mp4", "Cipher-portrait.mp4"):
        shutil.copy2(ROOT / ".build" / video, out)
    (out / "song.js").write_text(f"const SONG = {json.dumps(data)};\n")
    print(f"built {out.relative_to(ROOT)}/index.html")


if __name__ == "__main__":
    main()
