"""Expose file-based CLI operations to a local stdio client."""

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError


def server(root: Path) -> MCPServer:
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Choose a folder of recordings")
    app = MCPServer("Cipher")

    def execute(command: str, source: str, out: str | None = None, **options) -> dict:
        path = (root / source).resolve()
        if Path(source).is_absolute() or not path.is_relative_to(root) or not path.is_file():
            raise ToolError("Choose a file in the configured folder")
        payload = {"input": str(path)}
        if out is not None:
            dest = root / out
            if not out or Path(out).name != out or out in {".", ".."} or dest.is_symlink() or dest.exists():
                raise ToolError("Choose a new output folder name")
            payload["out"] = str(dest)
        payload.update({k: v for k, v in options.items() if v is not None})
        # Isolate model logs from the protocol stream and release GPU memory after each job.
        result = subprocess.run(
            [sys.executable, Path(__file__).with_name("sample_cli.py"), command, "--json", "-"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
        )
        if result.returncode:
            try:
                message = json.loads(result.stderr)["error"]["message"]
            except json.JSONDecodeError as error:
                raise ToolError(f"{command} exited with code {result.returncode}") from error
            raise ToolError(message)
        return json.loads(result.stdout)

    @app.tool()
    def inspect(source: str) -> dict[str, Any]:
        """Read an audio file's length and format, or list a MIDI file's tracks. Writes nothing."""
        return execute("inspect", source)

    @app.tool()
    def chords(source: str, out: str) -> dict[str, Any]:
        """Estimate the key and write timed chord changes from a recording."""
        return execute("chords", source, out)

    @app.tool()
    def stems(source: str, out: str, only: str | None = None) -> dict[str, Any]:
        """Separate a recording into WAVs. Omit only for all stems, or list some, e.g. vocals,bass. Takes minutes."""
        return execute("stems", source, out, only=only)

    @app.tool()
    def midi(
        source: str,
        out: str,
        tracks: str | None = None,
        exclude: str | None = None,
        split: bool = False,
        bpm: float | None = None,
    ) -> dict[str, Any]:
        """Transcribe audio or filter MIDI. Use comma-separated track names or numbers. BPM is for audio only."""
        return execute("midi", source, out, tracks=tracks, exclude=exclude, split=split, bpm=bpm)

    @app.tool()
    def verify(
        source: str, out: str, hit: bool = False, bpm: float | None = None, bars: int | None = None
    ) -> dict[str, Any]:
        """Score a WAV and write a listening report. For loops set bpm and bars instead of hit."""
        return execute("verify", source, out, hit=hit, bpm=bpm, bars=bars)

    @app.tool()
    def repair(
        source: str, out: str, hit: bool = False, bpm: float | None = None, bars: int | None = None
    ) -> dict[str, Any]:
        """Write a corrected WAV without changing the original. Use hit for one-shots."""
        return execute("repair", source, out, hit=hit, bpm=bpm, bars=bars)

    @app.tool()
    def export(
        source: str, out: str, profile: Literal["studio24", "digitakt", "digitakt2"] = "studio24", slices: int = 0
    ) -> dict[str, Any]:
        """Build a sample pack from a WAV. Use 1 to 64 equal slices or 0 for no cues."""
        return execute("export", source, out, profile=profile, slices=slices)

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    server(parser.parse_args().folder).run()
