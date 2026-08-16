"""Small local event stream used by analysis jobs and the UI."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path


def emit(stage: str, progress: int, message: str, **details) -> None:
    path_value = os.environ.get("CIPHER_EVENT_LOG")
    if not path_value:
        return
    event = {
        "time": time.time(),
        "job_id": os.environ.get("CIPHER_JOB_ID"),
        "stage": stage,
        "progress": max(0, min(100, int(progress))),
        "message": message,
        **details,
    }
    path = Path(path_value)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, default=str) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
