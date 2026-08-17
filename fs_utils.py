"""Small filesystem helpers for replacing generated output safely."""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar


T = TypeVar("T")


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
