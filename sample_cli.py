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
    "chords": ("Find key and timed chord changes without separating stems.", "cipher chords song.wav --out harmony"),
    "analyze": ("Analyze a recording in a new library.", "cipher analyze song.wav --profile quick --out session"),
    "stems": ("Separate audio into WAV tracks.", "cipher stems song.wav --only vocals,bass --out parts"),
    "inspect": (
        "Read audio headers, spot old records or list MIDI tracks without writing files.",
        "cipher inspect song.wav",
    ),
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


def old_record_option(cmd: argparse.ArgumentParser) -> None:
    cmd.add_argument(
        "--old-record", action="store_true", help="take off clicks and hiss first; saves them as crackle.wav"
    )


def _request_schema(cmd: argparse.ArgumentParser) -> dict:
    """Derive the request shape from the flags so agents don't have to parse prose."""
    properties = {}
    required = []
    for action in cmd._actions:
        if action.dest == "help":
            continue
        kind = "boolean" if action.nargs == 0 else {int: "integer", float: "number"}.get(action.type, "string")
        prop: dict[str, object] = {"type": kind, "description": (action.help or "").replace("%%", "%")}
        if action.choices is not None:
            prop["enum"] = list(action.choices)
        if action.default is not None:
            prop["default"] = action.default
        if action.required:
            required.append(action.dest)
        properties[action.dest] = prop
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def arguments(argv: list[str]) -> argparse.Namespace:
    examples = "\n".join(f"  {example}" for _, example in COMMANDS.values())
    parser = Parser(
        prog="cipher",
        usage="cipher COMMAND INPUT [--out DIR] [options]",
        description="Cipher | Transcribe audio, check, repair and package WAV samples.\n\n"
        "Run several requests with cipher batch --json FILE (or - for stdin).\n"
        "Use cipher models list or cipher models install dettato to manage MIDI weights.\n"
        "Run cipher doctor for local dependencies and disk space.\n"
        "Run cipher cache status to measure library storage without changing files.\n"
        "Inspect one audio or MIDI file without --out. For exports, use a new folder\n"
        "outside the input tree. Paths start in the current directory.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"Examples\n{examples}\n\n{AUTOMATION}\n\nRun cipher COMMAND --help for flags or cipher --help --json for machine-readable help.",
    )
    commands = parser.add_subparsers(dest="command", required=True, title="commands", metavar="COMMAND")
    inputs = {
        "inspect": "audio or MIDI file",
        "midi": "audio, video or MIDI file",
        "analyze": "local audio or video file",
        "stems": "audio or video file",
        "chords": "audio or video file",
    }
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
        cmd.add_argument("input", help=inputs.get(name, "WAV file or folder (recursive)"))
        if name != "inspect":
            cmd.add_argument("--out", required=True, help="new folder outside the input tree")
        if name == "midi":
            cmd.add_argument("--bpm", type=float, help="override detected audio tempo (not for MIDI input)")
            cmd.add_argument("--tracks", help="keep comma-separated name fragments or 1-based track numbers")
            cmd.add_argument("--exclude", help="drop matching tracks after selection, e.g. drums,voice")
            cmd.add_argument("--split", action="store_true", help="also write one MIDI per selected track")
        elif name == "stems":
            from separate import FISSION_MODELS, STEM_NAMES

            cmd.add_argument("--model", choices=("cipher", *FISSION_MODELS), default="cipher")
            cmd.add_argument(
                "--only", help=f"comma-separated stems: {','.join(STEM_NAMES)} (guitar and piano: cipher only)"
            )
            old_record_option(cmd)
        elif name == "analyze":
            cmd.add_argument("--profile", choices=("quick", "standard", "full"), default="standard")
            old_record_option(cmd)
        elif name not in inputs:
            sample_options(cmd, name)
        if argv == ["--help", "--json"]:
            request = vars(cmd.parse_args(example.split()[2:]))
            catalog[name] = {
                "summary": summary,
                "required": ["input"] if name == "inspect" else ["input", "out"],
                "example": example,
                "json_example": {key: value for key, value in request.items() if value is not None},
                "input_schema": _request_schema(cmd),
                "help": cmd.format_help(),
            }
    if catalog:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "commands": catalog,
                    "batch": "cipher batch --json FILE",
                    "models": {"list": "cipher models list", "install": "cipher models install dettato"},
                    "diagnostics": "cipher doctor",
                    "cache": "cipher cache status",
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
        argv = _request(argv[0], data)
    args = parser.parse_args(argv or ["--help"])
    if args.command in {"inspect", "stems", "chords", "analyze"}:
        return args
    if args.bpm is not None and not 1 <= args.bpm <= 1000:
        raise ValueError("BPM must be between 1 and 1000")
    if args.command == "midi":
        return args
    if args.bars is not None and (not args.bpm or not 1 <= args.bars <= 1024 or getattr(args, "hit", False)):
        raise ValueError("Use 1 to 1024 bars with --bpm and without --hit")
    return args


def _request(command: str, data: dict) -> list[str]:
    if not isinstance(data, dict) or not isinstance(data.get("input"), str):
        raise ValueError("Expected an object with an input path")
    switch = {"midi": "split", "stems": "old_record", "analyze": "old_record"}.get(command, "hit")
    argv = [command]
    for key, value in data.items():
        if key == "input":
            continue
        if key == switch and isinstance(value, bool):
            if value:
                argv.append(f"--{key.replace('_', '-')}")
        elif type(value) in (str, int, float):
            argv.append(f"--{key}={value}")
        else:
            raise ValueError(f"Invalid {key}")
    return [*argv, "--", data["input"]]


def process(args: argparse.Namespace, files: list[tuple[Path, Path]], out: Path) -> dict:
    if args.command == "chords":
        from analyze import detect_chords, detect_key, load_audio

        src = files[0][0]
        y, sr = load_audio(src)
        if len(y) < sr or not np.isfinite(y).all() or not np.any(y):
            raise ValueError("Supply at least one second of non-silent, finite audio")
        key = detect_key(y, sr)
        chords = detect_chords(y, sr)
        path = out / "chords.json"
        path.write_text(json.dumps(chords, allow_nan=False))
        return {"samples": [{"source": str(src), "path": path.name, "key": key, "duration_sec": len(y) / sr}]}

    if args.command == "analyze":
        source = files[0][0]
        out = out.resolve()
        events = out / "events.jsonl"
        env = dict(os.environ, CIPHER_HOME=str(out), CIPHER_EVENT_LOG=str(events), PYTHONUTF8="1")
        old = ["--old-record"] if args.old_record else []
        with (out / "analysis.log").open("wb") as log:
            job = subprocess.run(
                [sys.executable, Path(__file__).with_name("analyze.py"), source, "--profile", args.profile, *old],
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
        import names

        song = names.load_song(folder.parent, folder.name)
        for row in rows:
            row["filename"] = names.library_file(song, row)
            row["source"] = str(source)
            row["path"] = (index.parent / row["file"]).relative_to(out).as_posix()
        return {
            "report": (folder / "report.html").relative_to(out).as_posix(),
            "analysis": (folder / "analysis.json").relative_to(out).as_posix(),
            "key": summary["key"],
            "bpm": summary["bpm"],
            "old_record_likely": summary["old_record_likely"],
            "midi": [p.relative_to(out).as_posix() for p in sorted((folder / "midi").glob("*.mid"))],
            "samples": rows,
        }

    if args.command == "stems":
        import separate

        available = separate.STEM_NAMES if args.model == "cipher" else separate.FISSION_STEMS
        stems: list[str] = (
            list(available)
            if args.only is None
            else list(dict.fromkeys(s.strip().lower() for s in args.only.split(",")))
        )
        if not set(stems).issubset(available):
            raise ValueError("Choose stems from " + ", ".join(available))
        source = files[0][0]
        old = ["--old-record"] if args.old_record else []
        cmd = [sys.executable, separate.__file__, source, out, *stems, "--model", args.model, *old]
        subprocess.run(cmd, check=True, capture_output=True)
        if args.old_record:
            stems.append("crackle")
        return {"samples": [{"source": str(source), "path": f"{stem}.wav", "stem": stem} for stem in stems]}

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
    if args.command == "inspect":
        if not source.is_file():
            raise ValueError("Supply one audio or MIDI file")
        row: dict = {"source": str(source), "path": source.name, "bytes": source.stat().st_size}
        if source.suffix.lower() in {".mid", ".midi"}:
            from midi_export import inspect_midi

            row.update(inspect_midi(source))
        else:
            import old_record

            info = sf.info(source)
            row.update(format=info.format, channels=info.channels, sample_rate=info.samplerate, duration=info.duration)
            row["old_record_likely"] = old_record.likely(source)
        return {"schema_version": SCHEMA_VERSION, "status": "ok", "command": "inspect", "out": None, "samples": [row]}
    out = Path(args.out).expanduser().absolute()
    if args.command in {"midi", "stems", "analyze", "chords"}:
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


def _models(argv: list[str]) -> dict:
    parser = Parser(prog="cipher models", description="Check or download Dettato weights without running inference.")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="check the local cache without network access")
    commands.add_parser("install", help="download missing weights").add_argument("model", choices=["dettato"])
    args = parser.parse_args(argv)
    from model_cache import dettato_cache

    return {"schema_version": SCHEMA_VERSION, "status": "ok", "command": "models", **dettato_cache(args.action)}


def _doctor(argv: list[str]) -> dict:
    import platform
    from importlib.metadata import PackageNotFoundError, version

    import imageio_ffmpeg

    from fs_utils import DATA_ROOT

    Parser(prog="cipher doctor", description="Check packages, tools and disk space.").parse_args(argv)
    tools = ("rubberband", "whisperkit-cli", "elektroid-cli")
    packages = {}
    for name in ("dettato", "torch", "basic-pitch", "onnxruntime", "beatgrid", "beat-this", "demucs", "bs-roformer"):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    disk = next(p for p in (DATA_ROOT, *DATA_ROOT.parents) if p.exists())
    return {
        "command": "doctor",
        "schema_version": SCHEMA_VERSION,
        "status": "ok",
        "python": platform.python_version(),
        "platform": sys.platform,
        "architecture": platform.machine(),
        "free_bytes": shutil.disk_usage(disk).free,
        "ffmpeg": imageio_ffmpeg.get_ffmpeg_version(),
        "packages": packages,
        "optional_tools": {name: bool(shutil.which(name)) for name in tools},
    }


def _cache_status(argv: list[str]) -> dict:
    import stat

    from fs_utils import DATA_ROOT

    parser = Parser(prog="cipher cache", description="Measure file sizes in the current library.")
    parser.add_argument("action", choices=["status"])
    parser.parse_args(argv)
    groups = {key: {"files": 0, "bytes": 0} for key in ("stems", "cache", "analysis", "media", "exports")}
    skipped = 0

    def inaccessible(error: OSError) -> None:
        nonlocal skipped
        skipped += 1

    for folder in ("analysis", "media", "exports"):
        base = DATA_ROOT / folder
        if base.is_symlink() or not base.exists():
            continue
        for directory, _, names in base.walk(on_error=inaccessible):
            parts = directory.relative_to(base).parts
            group = folder
            if folder == "analysis" and parts:
                group = {"stems": "stems", "_cache": "cache"}.get(parts[0], folder)
            for name in names:
                try:
                    info = (directory / name).lstat()
                except OSError as error:
                    inaccessible(error)
                    continue
                if stat.S_ISREG(info.st_mode):
                    groups[group]["files"] += 1
                    groups[group]["bytes"] += info.st_size
    return {
        "command": "cache",
        "schema_version": SCHEMA_VERSION,
        "status": "ok",
        "groups": groups,
        "bytes": sum(g["bytes"] for g in groups.values()),
        "skipped": skipped,
    }


def _batch(argv: list[str]) -> dict:
    parser = Parser(prog="cipher batch", description="Run a JSON array of command requests in order.")
    parser.add_argument("--json", required=True, help="request array file or - for stdin")
    path = parser.parse_args(argv).json
    jobs = json.loads(sys.stdin.read() if path == "-" else Path(path).read_text())
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("Supply a nonempty array of command requests")
    results = []
    written, failed = set(), set()
    for job in jobs:
        command = job.pop("command", None) if isinstance(job, dict) else None
        if not isinstance(command, str) or command not in COMMANDS:
            results.append(_error("invalid_request", "Unknown batch command"))
            continue
        paths = {
            k: Path(job[k]).expanduser().resolve() for k in ("input", "drums", "out") if isinstance(job.get(k), str)
        }
        out = paths.pop("out", None)
        # The folder may hold files from an earlier batch, which this job would take for new ones.
        if any(path.is_relative_to(folder) for path in paths.values() for folder in failed - written):
            result = _error("invalid_request", "Skipped: an earlier job didn't write this input's folder")
        else:
            with redirect_stderr(io.StringIO()) as logs:
                result = _execute([command], job)
            if logs.tell():
                result["log"] = logs.getvalue()
        if out:
            (written if result["status"] == "ok" else failed).add(out)
        results.append(result)
    status = "ok" if all(r["status"] == "ok" for r in results) else "error"
    return {"schema_version": SCHEMA_VERSION, "command": "batch", "status": status, "results": results}


def _error(code: str, message: str) -> dict:
    return {"schema_version": SCHEMA_VERSION, "status": "error", "error": {"code": code, "message": message}}


def _execute(argv: list[str], job: dict | None = None) -> dict:
    try:
        if job is not None:
            argv = _request(argv[0], job)
        utilities = {"models": _models, "doctor": _doctor, "cache": _cache_status, "batch": _batch}
        utility = utilities.get(argv[0]) if argv else None
        return utility(argv[1:]) if utility else run(arguments(argv))
    except ValueError as error:
        code, message = "invalid_request", str(error)
    except (OSError, sf.SoundFileError) as error:
        code, message = "io_error", str(error)
    except RuntimeError as error:
        code, message = "tool_failed", str(error)
    except subprocess.CalledProcessError as error:
        code, message = "tool_failed", f"{Path(str(error.cmd[0])).name} exited with {error.returncode}"
    return _error(code, message)


def main(argv: list[str]) -> int:
    result = _execute(argv)
    ok = result["status"] == "ok"
    print(json.dumps(result, allow_nan=False), file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    # cmd.exe passes the original %* even after SHIFT.
    sys.exit(main(sys.argv[2:] if sys.argv[1:2] == ["--cli"] else sys.argv[1:]))
