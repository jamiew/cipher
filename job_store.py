"""Durable, per-job storage for Cipher analysis runs."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path


ACTIVE_STATUSES = {"queued", "running"}
FINAL_STATUSES = {"done", "error", "interrupted"}


def _atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, default=str)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def job_path(jobs_dir: Path, job_id: str) -> Path:
    return jobs_dir / f"{job_id}.json"


def save_job(jobs_dir: Path, job: dict) -> None:
    job["updated"] = time.time()
    _atomic_json(job_path(jobs_dir, job["id"]), job)


def process_exists(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError):
        return False
    return True


def _latest_event(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 32_768))
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
        for line in reversed(lines):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    except OSError:
        return None
    return None


def _load_one(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) and value.get("id") else None


def load_jobs(jobs_dir: Path, legacy_index: Path | None = None) -> list[dict]:
    """Load jobs, migrate the old shared index and recover stale runs."""
    jobs_dir.mkdir(parents=True, exist_ok=True)
    jobs: dict[str, dict] = {}

    for path in jobs_dir.glob("[0-9a-f]*.json"):
        job = _load_one(path)
        if job:
            jobs[job["id"]] = job

    if legacy_index and legacy_index.exists():
        try:
            legacy = json.loads(legacy_index.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            legacy = []
        for job in legacy if isinstance(legacy, list) else []:
            if not isinstance(job, dict) or not job.get("id") or job["id"] in jobs:
                continue
            if job.get("status") == "orphaned":
                job["status"] = "interrupted"
            save_job(jobs_dir, job)
            jobs[job["id"]] = job

    now = time.time()
    for job in jobs.values():
        if job.get("status") in ACTIVE_STATUSES and not process_exists(job.get("pid")):
            # A queued job gets a short launch grace period.
            if job.get("status") == "queued" and now - job.get("started", now) < 15:
                continue
            job["status"] = "interrupted"
            job["ended"] = job.get("ended") or now
            job["error"] = job.get("error") or "The job runner stopped before completion."
            save_job(jobs_dir, job)

        event_path = Path(job.get("events", "")) if job.get("events") else None
        event = _latest_event(event_path) if event_path else None
        if event:
            for key in ("stage", "progress", "message"):
                if key in event:
                    job[key] = event[key]
            job["last_event"] = event.get("time")

    return sorted(jobs.values(), key=lambda item: item.get("started", 0))
