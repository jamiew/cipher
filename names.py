"""File names that lead back to the recording, for every sample, stem and MIDI file you download:

    {performer} - {title} - {stem} {loop|one-shot|phrase} {bars}bar {bpm}bpm {key} {start}-{end} [{recording id}].wav

Start and end are seconds in the original recording. Anything Cipher doesn't know is left out.
Files inside analysis/ keep their short names, since saved stars and trims point at them.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from notes import wants_note
from ui_common import display_title, is_title_junk

# A YouTube id, or any one-word id with a digit in it, so "[Remix]" stays part of the title
_RECORDING_ID = re.compile(r"\s*\[(pd27-[\w.-]+|[\w-]{11}|(?=[\w-]*\d)[\w-]{1,32})\]$")
# Square brackets are kept for the recording id. The rest can't be in a file name on every OS.
_SWAPS = str.maketrans(
    {"[": "(", "]": ")", "–": "-", "—": "-"} | dict.fromkeys(":/\\|⧸\t\n", " ") | dict.fromkeys('<>"?*\ufe0f')
)
MAX_TITLE_BYTES = 120  # leaves room for the rest within the 255 bytes a file name can have


@dataclass(frozen=True)
class Song:
    title: str  # "performer - title", safe for a file name
    recording_id: str | None = None
    performer: str | None = None  # from the download's own metadata
    bpm: float | None = None
    key: str | None = None


def load_song(analysis_root: Path, slug: str) -> Song:
    try:
        data = json.loads((analysis_root / slug / "analysis.json").read_text())
    except OSError, json.JSONDecodeError:
        data = {}
    stem = Path(data["input"]).stem if data.get("input") else slug
    found = _RECORDING_ID.search(stem)
    if found and is_title_junk(found[0]):  # "[4K]"
        found = None
    title = display_title(stem[: found.start()] if found else stem)
    performer = data.get("performer")
    if performer and performer.casefold() not in title.casefold():
        title = f"{performer} - {title}"
    return Song(
        title=clean_title(title) or slug,
        recording_id=found[1] if found else None,
        performer=performer,
        bpm=data.get("bpm"),
        key=(data.get("key") or {}).get("key"),
    )


def clean_title(text: str) -> str:
    text = unicodedata.normalize("NFC", text).translate(_SWAPS)
    # drop emoji and invisible characters, keep every alphabet
    text = "".join(c for c in text if unicodedata.category(c) not in ("So", "Cc", "Cf", "Co", "Cn"))
    text = re.sub(r"\s+", " ", text).strip(" .")  # a leading dot would hide the file
    return text.encode()[:MAX_TITLE_BYTES].decode(errors="ignore").rstrip(" .")


def _name(song: Song, parts: list[str], bpm: float | None, key: str | None, span: str = "") -> str:
    if bpm:
        parts.append(f"{round(bpm)}bpm")
    if key:
        root, _, mode = key.partition(" ")
        parts.append(root + mode[:3])  # "C# minor" → "C#min"
    if span:
        parts.append(span)
    if song.recording_id:
        parts.append(f"[{song.recording_id}]")
    return f"{song.title} - {' '.join(parts)}"


def sample_name(song: Song, sample: dict, loop: bool, extra: str = "") -> str:
    """A sample's name without the extension. `extra` says what was done to it, like "chain 16 slices"."""
    short = not loop and wants_note(sample)
    parts = [sample.get("stem") or "sample", "loop" if loop else "one-shot" if short else "phrase"]
    if short and sample.get("note"):
        parts.append(sample["note"]["note"])
    elif not short and sample.get("bars"):
        parts.append(f"{sample['bars']}bar")
    if extra:
        parts.append(extra)
    start, dur = sample.get("start_sec"), sample.get("dur_sec")
    span = f"{start:.2f}-{start + dur:.2f}" if start is not None and dur is not None else ""
    return _name(song, parts, sample.get("bpm") or song.bpm, sample.get("key") or song.key, span)


def library_file(song: Song, sample: dict) -> str:
    """The download name of a sample as Cipher cut it, before any trim."""
    return f"{sample_name(song, sample, loop=sample.get('mode') == 'loop')}.wav"


def track_name(song: Song, track: str) -> str:
    """The name of a whole-song file, like "bass stem", without the extension."""
    return _name(song, [track], song.bpm, song.key)
