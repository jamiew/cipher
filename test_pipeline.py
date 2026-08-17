"""Fast regression checks for durable jobs, output swaps and telemetry."""

from __future__ import annotations

import json
import os
import tempfile
import time
import traceback
from pathlib import Path

from chop_strategies import _keep_first
from fs_utils import atomic_build_directory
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


def test_failed_directory_build_keeps_previous_output():
    with tempfile.TemporaryDirectory() as value:
        target = Path(value) / "samples"
        target.mkdir()
        (target / "index.json").write_text("old")

        def fail(staging: Path):
            (staging / "index.json").write_text("partial")
            raise RuntimeError("failed")

        try:
            atomic_build_directory(target, fail)
        except RuntimeError:
            pass
        else:
            raise AssertionError("build should fail")
        assert (target / "index.json").read_text() == "old"
        assert not list(target.parent.glob(".samples.*"))


def test_curated_selection_removes_rejected_wavs():
    with tempfile.TemporaryDirectory() as value:
        files = [Path(value) / f"{index}.wav" for index in range(5)]
        for file_name in files:
            file_name.write_bytes(b"wav")

        kept = _keep_first([{"file": str(file_name)} for file_name in files], 2)

        assert [entry["file"] for entry in kept] == [str(file_name) for file_name in files[:2]]
        assert all(file_name.exists() for file_name in files[:2])
        assert not any(file_name.exists() for file_name in files[2:])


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
