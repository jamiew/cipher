"""Durable, per-job storage for Cipher analysis runs."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path


ACTIVE_STATUSES = {"queued", "running"}
FINAL_STATUSES = {"done", "error", "interrupted", "canceled"}


def _atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # unique temp name: the server's threads share one pid and can save the same job at once
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, default=str)
        handle.flush()
        os.fsync(handle.fileno())
    # Windows refuses to replace a file another thread or process has open
    # (a reader, or a concurrent save); those holds last milliseconds
    for attempt in range(50):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == 49:
                raise
            time.sleep(0.01)


def job_path(jobs_dir: Path, job_id: str) -> Path:
    return jobs_dir / f"{job_id}.json"


def save_job(jobs_dir: Path, job: dict) -> None:
    job["updated"] = time.time()
    _atomic_json(job_path(jobs_dir, job["id"]), job)


def process_exists(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        pid = int(pid)
    except ValueError:
        return False
    if sys.platform == "win32":
        # os.kill(pid, 0) sends Ctrl+C on Windows, so ask the kernel instead
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def stop_process_group(pid: int, timeout: float = 5.0) -> None:
    """Stop a job runner and everything it started. The runner leads its own process
    group (the server starts it in a new session), so the whole group gets SIGTERM, then
    SIGKILL if anything is still there after `timeout` seconds."""
    if sys.platform == "win32":
        import subprocess
        # no process groups: taskkill /T takes the runner's process tree down
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, check=False)
        return
    import signal

    def alive() -> bool:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            return
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not alive():
                return
            time.sleep(0.05)


def _latest_event(path: Path, skip: frozenset[str] = frozenset()) -> dict | None:
    """The newest event in a job's event log, passing over events whose stage is in `skip`."""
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
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or event.get("stage") not in skip:
                return event
    except OSError:
        return None
    return None


def _load_one(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) and value.get("id") else None


def load_jobs(jobs_dir: Path) -> list[dict]:
    """Load jobs and recover runs whose runner process died."""
    jobs_dir.mkdir(parents=True, exist_ok=True)
    jobs: dict[str, dict] = {}

    for path in jobs_dir.glob("[0-9a-f]*.json"):
        job = _load_one(path)
        if job:
            jobs[job["id"]] = job

    now = time.time()
    for job_id, job in jobs.items():
        dirty = False
        if job.get("status") in ACTIVE_STATUSES and not process_exists(job.get("pid")):
            # A queued job gets a short launch grace period.
            if job.get("status") == "queued" and now - job.get("started", now) < 15:
                continue
            # the runner may have saved its final status after we read the file
            job = jobs[job_id] = _load_one(job_path(jobs_dir, job_id)) or job
            if job.get("status") in ACTIVE_STATUSES:
                job["status"] = "interrupted"
                job["ended"] = job.get("ended") or now
                job["error"] = job.get("error") or "The job runner stopped before completion."
                dirty = True

        active = job.get("status") in ACTIVE_STATUSES
        # finished jobs get no new events: fold the final one in once, then persist.
        # (the flag is set only after the job ended, so the `complete` event is caught)
        if job.get("events") and (active or not job.get("events_folded")):
            event = _latest_event(Path(job["events"]))
            # a failure is reported as its own event; keep the step and progress it failed at
            if event and event.get("stage") == "failed":
                event = _latest_event(Path(job["events"]), frozenset({"failed"})) or event
            if event:
                for key in ("stage", "progress", "message", "slug"):
                    if key in event:
                        job[key] = event[key]
            if not active:
                job["events_folded"] = True
                dirty = True
        if dirty:
            save_job(jobs_dir, job)

    return sorted(jobs.values(), key=lambda item: item.get("started", 0))
