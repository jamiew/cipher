"""Small filesystem helpers shared by the pipeline and the server."""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar


T = TypeVar("T")

# CODE_ROOT holds the source; DATA_ROOT holds analysis/, media/ and .jobs/.
# They match for a repo checkout. The desktop app sets CIPHER_HOME to a user
# data folder because its code folder is read-only.
CODE_ROOT = Path(__file__).parent.resolve()
DATA_ROOT = Path(os.environ.get("CIPHER_HOME") or CODE_ROOT).expanduser().resolve()
# analysis/stems/<STEM_MODEL>/<song>/ holds each song's stems (separate.py makes them)
STEM_MODEL = "roformer_6s"


def stem_folder(song_stem: str) -> Path:
    """Where a song's stems live under this checkout, by its source file's name without the extension."""
    return DATA_ROOT / "analysis" / "stems" / STEM_MODEL / song_stem


def atomic_build_directory(target: Path, build: Callable[[Path], T]) -> T:
    """Build beside target and swap it in only after a successful build."""
    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex[:10]
    staging = target.parent / f".{target.name}.building-{token}"
    backup = target.parent / f".{target.name}.previous-{token}"
    staging.mkdir()
    try:
        result = build(staging)
        relative_result = None
        if isinstance(result, Path) and result.is_relative_to(staging):
            relative_result = result.relative_to(staging)
        if target.exists():
            os.replace(target, backup)
        try:
            os.replace(staging, target)
        except BaseException:
            if backup.exists() and not target.exists():
                os.replace(backup, target)
            raise
        shutil.rmtree(backup, ignore_errors=True)
        if relative_result is not None:
            return target / relative_result  # type: ignore[return-value]
        return result
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def resolve_stored_input(stored: str, root: Path) -> Path | None:
    """Find the audio file an analysis.json `input` (absolute path) refers to.

    A path inside the repo is used as-is while it exists. Otherwise (stale or
    outside the repo) prefer a repo copy at media/<name> then <root>/<name>,
    because reports link audio relative to the served root. Falls back to the
    stored path if it still exists; None when nothing is found.
    """
    if not stored:
        return None
    src = Path(stored)
    if src.is_relative_to(root) and src.is_file():
        return src
    for candidate in (root / "media" / src.name, root / src.name):
        if candidate.is_file():
            return candidate
    return src if src.is_file() else None
