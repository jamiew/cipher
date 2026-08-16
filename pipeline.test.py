"""Fast regression checks for durable jobs and local telemetry."""

from __future__ import annotations

import json
import os
import tempfile
import time
import traceback
from pathlib import Path

from job_store import load_jobs, save_job
from telemetry import emit


def test_job_roundtrip_is_atomic():
    with tempfile.TemporaryDirectory() as value:
        jobs_dir = Path(value)
        job = {
            "id": "abc12345",
            "status": "running",
            "started": time.time(),
            "pid": os.getpid(),
        }
        save_job(jobs_dir, job)
        loaded = load_jobs(jobs_dir)
        assert len(loaded) == 1
        assert loaded[0]["status"] == "running"
        assert not list(jobs_dir.glob("*.tmp"))


def test_dead_runner_is_recovered():
    with tempfile.TemporaryDirectory() as value:
        jobs_dir = Path(value)
        save_job(jobs_dir, {
            "id": "deadbeef",
            "status": "running",
            "started": time.time() - 30,
            "pid": 999_999_999,
        })
        loaded = load_jobs(jobs_dir)
        assert loaded[0]["status"] == "interrupted"
        assert loaded[0]["ended"]


def test_latest_event_enriches_job():
    with tempfile.TemporaryDirectory() as value:
        jobs_dir = Path(value)
        events = jobs_dir / "cafebabe.events.jsonl"
        job = {
            "id": "cafebabe",
            "status": "running",
            "started": time.time(),
            "pid": os.getpid(),
            "events": str(events),
        }
        save_job(jobs_dir, job)
        previous = os.environ.get("CIPHER_EVENT_LOG")
        os.environ["CIPHER_EVENT_LOG"] = str(events)
        try:
            emit("samples", 84, "Extracting curated samples")
        finally:
            if previous is None:
                os.environ.pop("CIPHER_EVENT_LOG", None)
            else:
                os.environ["CIPHER_EVENT_LOG"] = previous
        loaded = load_jobs(jobs_dir)[0]
        assert loaded["stage"] == "samples"
        assert loaded["progress"] == 84
        assert json.loads(events.read_text())["message"] == "Extracting curated samples"


if __name__ == "__main__":
    tests = [value for name, value in globals().items() if name.startswith("test_")]
    failures = 0
    for test in tests:
        try:
            test()
            print(f"  ✓ {test.__name__}")
        except Exception:
            failures += 1
            print(f"  ✗ {test.__name__}")
            traceback.print_exc()
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    raise SystemExit(failures)
