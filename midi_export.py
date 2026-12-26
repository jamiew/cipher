"""Select instrument parts without running separation or re-transcribing existing MIDI."""

import re
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pretty_midi


def _read(src: Path, bpm: float | None) -> pretty_midi.PrettyMIDI:
    if src.suffix.lower() in {".mid", ".midi"}:
        if bpm is not None:
            raise ValueError("MIDI input keeps its tempo map. Use --bpm with audio only.")
        try:
            return pretty_midi.PrettyMIDI(str(src))
        except (EOFError, IndexError, KeyError) as error:
            raise ValueError("Invalid MIDI file") from error

    # Keep third-party progress messages off the CLI's JSON stream.
    with redirect_stdout(sys.stderr):
        import analyze
        import beats

        if bpm is None:
            y, sr = analyze.load_audio(src)
            try:
                bpm = float(beats.track(src, y, sr)["bpm"])
            except ValueError as error:
                raise ValueError("Could not detect tempo. Supply --bpm for short or unmetered audio.") from error
        return analyze.transcribe_mix(src, bpm)


def _name(inst: pretty_midi.Instrument) -> str:
    return "drums" if inst.is_drum else inst.name or pretty_midi.program_to_instrument_name(inst.program)


def inspect_midi(src: Path) -> dict:
    midi = _read(src, None)
    tracks = [
        {"number": i, "name": _name(inst), "notes": len(inst.notes), "drums": inst.is_drum}
        for i, inst in enumerate(midi.instruments, 1)
    ]
    return {"format": "MIDI", "duration": float(midi.get_end_time()), "tracks": tracks}


def _matching(names: list[str], selectors: str) -> set[int]:
    matches = set()
    for part in selectors.casefold().split(","):
        key = part.strip()
        if not key:
            raise ValueError("Empty track selector")
        if key.isdecimal():
            found = {int(key)} if 1 <= int(key) <= len(names) else set()
        else:
            found = {i for i, name in enumerate(names, 1) if key in name.casefold()}
        if not found:
            available = ", ".join(f"{i}: {name}" for i, name in enumerate(names, 1))
            raise ValueError(f"No track matches {key!r}. Available: {available}")
        matches.update(found)
    return matches


def export_midi(src: Path, out: Path, bpm: float | None, tracks: str | None, exclude: str | None, split: bool) -> dict:
    midi = _read(src, bpm)
    names = [_name(inst) for inst in midi.instruments]
    selected = set(range(1, len(names) + 1)) if tracks is None else _matching(names, tracks)
    if exclude is not None:
        selected -= _matching(names, exclude)
    if not selected:
        raise ValueError("No MIDI tracks to export")

    parts = [(i, inst) for i, inst in enumerate(midi.instruments, 1) if i in selected]
    midi.instruments = [inst for _, inst in parts]
    midi.write(str(out / "mix.mid"))
    rows = []
    for i, inst in parts:
        name = names[i - 1]
        row = {"number": i, "name": name, "notes": len(inst.notes), "program": int(inst.program), "drums": inst.is_drum}
        if split:
            slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64] or "track"
            row["path"] = f"{i:02d}-{slug}.mid"
            midi.instruments = [inst]
            midi.write(str(out / row["path"]))
        rows.append(row)
    sample = {"source": str(src), "path": "mix.mid", "tracks": rows, "bpm": float(midi.get_tempo_changes()[1][0])}
    return {"samples": [sample]}
