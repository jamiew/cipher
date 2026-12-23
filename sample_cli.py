"""Check, repair and package standalone WAVs. Paths are relative to the caller."""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

SCHEMA_VERSION = 1


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def arguments(argv: list[str]) -> argparse.Namespace:
    parser = Parser(
        prog="cipher", description=__doc__, epilog="JSON request: cipher COMMAND --json FILE or --json - for stdin."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("verify", "repair", "export"):
        cmd = commands.add_parser(name)
        cmd.add_argument("input", help="WAV file or folder")
        cmd.add_argument("--out", required=True, help="new output folder")
        cmd.add_argument("--bpm", type=float)
        cmd.add_argument("--bars", type=int)
        if name == "export":
            cmd.add_argument("--profile", default="studio24", choices=("studio24", "digitakt", "digitakt2"))
            cmd.add_argument("--credits", default="")
            cmd.add_argument("--slices", type=int, default=0)
            cmd.add_argument("--drums", help="matching drum WAV or parallel folder")
        else:
            cmd.add_argument("--hit", action="store_true", help="trim to one attack, not a phrase")
    if argv[1:2] == ["--json"]:
        if len(argv) != 3:
            raise ValueError("Use cipher COMMAND --json FILE (or - for stdin)")
        data = json.loads(sys.stdin.read() if argv[2] == "-" else Path(argv[2]).read_text())
        if not isinstance(data, dict) or not isinstance(data.get("input"), str):
            raise ValueError("Expected an object with an input path")
        source = data.pop("input")
        argv = [argv[0]]
        for key, value in data.items():
            if key == "hit" and isinstance(value, bool):
                if value:
                    argv.append("--hit")
            elif type(value) in (str, int, float):
                argv.append(f"--{key}={value}")
            else:
                raise ValueError(f"Invalid {key}")
        argv.extend(["--", source])
    args = parser.parse_args(argv)
    if args.bpm is not None and not 1 <= args.bpm <= 1000:
        raise ValueError("BPM must be between 1 and 1000")
    if args.bars is not None and (not args.bpm or not 1 <= args.bars <= 1024 or getattr(args, "hit", False)):
        raise ValueError("Use 1 to 1024 bars with --bpm and without --hit")
    return args


def process(args: argparse.Namespace, files: list[tuple[Path, Path]], out: Path) -> dict:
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
    if source.is_dir():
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
    except subprocess.CalledProcessError as error:
        code, message = "tool_failed", f"{Path(str(error.cmd[0])).name} exited with {error.returncode}"
    print(
        json.dumps({"schema_version": SCHEMA_VERSION, "status": "error", "error": {"code": code, "message": message}}),
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
