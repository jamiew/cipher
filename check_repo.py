"""Check the Git index for library files, including force-added ones."""

import os
import subprocess
from pathlib import Path, PurePosixPath

from sample_cli import SCHEMA_VERSION

AUDIO = set(".wav .wave .aif .aiff .flac .mp3 .mp4 .m4a .ogg .opus .webm .mid .midi".split())


def private_path(path: PurePosixPath) -> bool:
    if {"analysis", "exports", "media"}.intersection(part.casefold() for part in path.parts[:-1]):
        return True
    # The published listening report ships with MP3 examples.
    if path.parent == PurePosixPath("docs/stems-and-grids/report/audio") and path.suffix == ".mp3":
        return False
    return path.suffix.lower() in AUDIO


if __name__ == "__main__":
    tracked = subprocess.check_output(["git", "ls-files", "-z"])
    paths = (PurePosixPath(os.fsdecode(name)) for name in tracked.split(b"\0") if name)
    errors = [f"Private output or recording in Git: {path}" for path in paths if private_path(path)]
    if f"`schema_version` ({SCHEMA_VERSION})" not in Path("docs/cli.md").read_text(encoding="utf-8"):
        errors.append(f"Document CLI schema version {SCHEMA_VERSION} in docs/cli.md")
    if errors:
        raise SystemExit("\n".join(errors))
