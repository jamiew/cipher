"""Transcribe audio and prepare WAV samples. Paths are relative to the caller."""

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
from contextlib import redirect_stderr
from pathlib import Path

import numpy as np
import soundfile as sf

SCHEMA_VERSION = 1


COMMANDS = {
    "analyze": ("Analyze a recording in a new library.", "cipher analyze song.wav --profile quick --out session"),
    "midi": (
        "Transcribe audio with Dettato or select tracks from existing MIDI.",
        "cipher midi song.mp3 --tracks bass,drums --split --out rhythm",
    ),
    "verify": (
        "Score cuts and build a before/after listening report.",
        "cipher verify loops --bpm 120 --bars 2 --out review",
    ),
    "repair": ("Save corrected WAVs without changing originals.", "cipher repair hits --hit --out clean"),
    "export": (
        "Build a sample pack with a manifest and ZIP.",
        "cipher export clean --profile studio24 --slices 8 --out pack",
    ),
}

AUTOMATION = f"""Automation
  cipher COMMAND --json FILE    Use a request file instead of flags, or - for stdin.
  echo '{{"input":"loop.wav","out":"review","bpm":120,"bars":2}}' | cipher verify --json -

  Use flag names without -- as JSON keys. Switches are booleans, e.g. "hit": true.
  Exit 0: JSON on stdout (schema_version {SCHEMA_VERSION}, status, command, out, samples).
  Exit 1: JSON on stderr (error.code, error.message). No prompts or overwrites.
  Resolve report, manifest, archive and preview paths relative to out."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def sample_options(cmd: argparse.ArgumentParser, name: str) -> None:
    cmd.add_argument(
        "--bpm", type=float, help="tempo label" if name == "export" else "click tempo (default: 120, not detected)"
    )
    cmd.add_argument(
        "--bars",
        type=int,
        help="bar count label (requires --bpm)"
        if name == "export"
        else "target 4/4 bars with --bpm; skips stretches over 6%%",
    )
    if name == "export":
        cmd.add_argument(
            "--profile",
            default="studio24",
            choices=("studio24", "digitakt", "digitakt2"),
            help="48 kHz stereo 24-bit (default), mono 16-bit or stereo 16-bit",
        )
        cmd.add_argument("--credits", default="", help="credit text for pack.json")
        cmd.add_argument("--slices", type=int, default=0, help="equal WAV cue points, 1 to 64 (0 disables)")
        cmd.add_argument("--drums", help="matching drum WAV or parallel folder")
    else:
        cmd.add_argument("--hit", action="store_true", help="trim to one attack, not a phrase")


def arguments(argv: list[str]) -> argparse.Namespace:
    examples = "\n".join(f"  {example}" for _, example in COMMANDS.values())
    parser = Parser(
        prog="cipher",
        usage="cipher COMMAND INPUT --out DIR [options]",
        description="Cipher | Transcribe audio, check, repair and package WAV samples.\n\n"
        "Use one file for analyze or midi, otherwise a WAV or folder of WAVs.\n"
        "Use a new folder outside the input tree. Paths start in the current directory.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"Examples\n{examples}\n\n{AUTOMATION}\n\nRun cipher COMMAND --help for flags or cipher --help --json for machine-readable help.",
    )
    commands = parser.add_subparsers(dest="command", required=True, title="commands", metavar="COMMAND")
    catalog = {}
    for name, (summary, example) in COMMANDS.items():
        cmd = commands.add_parser(
            name,
            prog=f"cipher {name}",
            help=summary,
            description=summary,
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog=f"Example\n  {example}\n\n{AUTOMATION}",
        )
        inputs = {"midi": "audio, video or MIDI file", "analyze": "local audio or video file"}
        cmd.add_argument("input", help=inputs.get(name, "WAV file or folder (recursive)"))
        cmd.add_argument("--out", required=True, help="new folder outside the input tree")
        if name == "analyze":
            cmd.add_argument("--profile", choices=("quick", "standard", "full"), default="standard")
        elif name == "midi":
            cmd.add_argument("--bpm", type=float, help="override detected audio tempo (not for MIDI input)")
            cmd.add_argument("--tracks", help="keep comma-separated name fragments or 1-based track numbers")
            cmd.add_argument("--exclude", help="drop matching tracks after selection, e.g. drums,voice")
            cmd.add_argument("--split", action="store_true", help="also write one MIDI per selected track")
        else:
            sample_options(cmd, name)
        if argv == ["--help", "--json"]:
            request = vars(cmd.parse_args(example.split()[2:]))
            catalog[name] = {
                "summary": summary,
                "example": example,
                "json_example": {key: value for key, value in request.items() if value is not None},
                "help": cmd.format_help(),
            }
    if catalog:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "commands": catalog,
                    "request": "cipher COMMAND --json FILE",
                    "stdin": "cipher COMMAND --json -",
                    "required": ["input", "out"],
                    "success": {
                        "exit": 0,
                        "stream": "stdout",
                        "fields": ["schema_version", "status", "command", "out", "samples"],
                    },
                    "failure": {"exit": 1, "stream": "stderr", "codes": ["invalid_request", "io_error", "tool_failed"]},
                }
            )
        )
        parser.exit()
    if argv[1:2] == ["--json"]:
        if len(argv) != 3:
            raise ValueError("Use cipher COMMAND --json FILE (or - for stdin)")
        data = json.loads(sys.stdin.read() if argv[2] == "-" else Path(argv[2]).read_text())
        if not isinstance(data, dict) or not isinstance(data.get("input"), str):
            raise ValueError("Expected an object with an input path")
        source = data.pop("input")
        argv = [argv[0]]
        for key, value in data.items():
            if key == ("split" if argv[0] == "midi" else "hit") and isinstance(value, bool):
                if value:
                    argv.append(f"--{key}")
            elif type(value) in (str, int, float):
                argv.append(f"--{key}={value}")
            else:
                raise ValueError(f"Invalid {key}")
        argv.extend(["--", source])
    args = parser.parse_args(argv or ["--help"])
    if args.command == "analyze":
        return args
    if args.bpm is not None and not 1 <= args.bpm <= 1000:
        raise ValueError("BPM must be between 1 and 1000")
    if args.command == "midi":
        return args
    if args.bars is not None and (not args.bpm or not 1 <= args.bars <= 1024 or getattr(args, "hit", False)):
        raise ValueError("Use 1 to 1024 bars with --bpm and without --hit")
    return args


def process(args: argparse.Namespace, files: list[tuple[Path, Path]], out: Path) -> dict:
    if args.command == "analyze":
        source = files[0][0]
        out = out.resolve()
        events = out / "events.jsonl"
        env = dict(os.environ, CIPHER_HOME=str(out), CIPHER_EVENT_LOG=str(events), PYTHONUTF8="1")
        with (out / "analysis.log").open("wb") as log:
            job = subprocess.run(
                [sys.executable, Path(__file__).with_name("analyze.py"), source, "--profile", args.profile],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        lines = events.read_text(encoding="utf-8").splitlines() if events.exists() else []
        last = json.loads(lines[-1]) if lines else {}
        if job.returncode or last.get("stage") != "complete":
            raise RuntimeError(last.get("error", "Analysis stopped before the report was ready"))
        folder = Path(last["report"]).parent
        summary = json.loads((folder / "analysis.json").read_text(encoding="utf-8"))
        index = folder / "samples" / "index.json"
        rows = json.loads(index.read_text(encoding="utf-8"))["samples"] if index.exists() else []
        for row in rows:
            row["source"] = str(source)
            row["path"] = (index.parent / row["file"]).relative_to(out).as_posix()
        return {
            "report": (folder / "report.html").relative_to(out).as_posix(),
            "analysis": (folder / "analysis.json").relative_to(out).as_posix(),
            "key": summary["key"],
            "bpm": summary["bpm"],
            "midi": [p.relative_to(out).as_posix() for p in sorted((folder / "midi").glob("*.mid"))],
            "samples": rows,
        }

    if args.command == "midi":
        from midi_export import export_midi

        # A failed request must emit only the structured error, not model download logs.
        with redirect_stderr(io.StringIO()) as logs:
            result = export_midi(files[0][0], out, args.bpm, args.tracks, args.exclude, args.split)
        sys.stderr.write(logs.getvalue())
        return result

    if args.command == "export":
        from pack_export import export

        drums = {}
        if args.drums:
            source = Path(args.drums).expanduser().resolve(strict=True)
            if source.is_file() and len(files) != 1:
                raise ValueError("Supply a parallel drum folder for multiple files")
            drums = {rel: source / rel if source.is_dir() else source for _, rel in files}
        pack = export(files, out, args.profile, args.credits, args.slices, args.bpm, args.bars, drums=drums)
        # Local provenance belongs in stdout, not in the shareable ZIP.
        for row, (path, rel) in zip(pack["samples"], files, strict=True):
            row["source"] = str(path)
            row["drums_source"] = str(drums[rel]) if rel in drums else None
        return pack

    import listening
    from sample_checks import check_sample

    rows = []
    for index, (path, rel) in enumerate(files):
        audio, sr = sf.read(path, dtype="float32", always_2d=True)
        if not len(audio) or not np.isfinite(audio).all():
            raise ValueError(f"Empty or non-finite audio: {rel}")
        result, fixed = check_sample(audio, sr, args.hit, args.bpm, args.bars)
        row = {"path": rel.as_posix(), "source": str(path), **result}
        if args.command == "verify":
            row["preview"] = listening.write_preview(out, index, audio, fixed, sr, row["bpm"])
        else:
            dest = out / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            sf.write(dest, fixed, sr, subtype="FLOAT")
        rows.append(row)
    if args.command == "verify":
        listening.write_report(out, rows)
        return {"report": "index.html", "samples": rows}
    return {"samples": rows}


def run(args: argparse.Namespace) -> dict:
    source = Path(args.input).expanduser().resolve(strict=True)
    out = Path(args.out).expanduser().absolute()
    if args.command in {"midi", "analyze"}:
        if not source.is_file():
            raise ValueError("Supply one file")
        files = [(source, Path(source.name))]
    elif source.is_dir():
        if out.resolve().is_relative_to(source):
            raise ValueError("Choose an output folder outside the input tree")
        files = [
            (p, p.relative_to(source)) for p in sorted(source.rglob("*")) if p.suffix.lower() == ".wav" and p.is_file()
        ]
    else:
        files = [(source, Path(source.name))] if source.suffix.lower() == ".wav" else []
    if not files:
        raise ValueError("No WAV files found")
    out.mkdir(parents=True, exist_ok=False)
    try:
        result = process(args, files, out)
    except BaseException:
        shutil.rmtree(out)
        raise
    return {**result, "schema_version": SCHEMA_VERSION, "status": "ok", "command": args.command, "out": str(out)}


def main(argv: list[str]) -> int:
    try:
        print(json.dumps(run(arguments(argv)), allow_nan=False))
        return 0
    except ValueError as error:
        code, message = "invalid_request", str(error)
    except (OSError, sf.SoundFileError) as error:
        code, message = "io_error", str(error)
    except RuntimeError as error:
        code, message = "tool_failed", str(error)
    except subprocess.CalledProcessError as error:
        code, message = "tool_failed", f"{Path(str(error.cmd[0])).name} exited with {error.returncode}"
    print(
        json.dumps({"schema_version": SCHEMA_VERSION, "status": "error", "error": {"code": code, "message": message}}),
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
