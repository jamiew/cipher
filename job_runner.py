"""Detached runner for one durable Cipher analysis job."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path

from fs_utils import CODE_ROOT, DATA_ROOT
from job_store import save_job


def main(job_file: str) -> int:
    path = Path(job_file).resolve()
    jobs_dir = path.parent
    job = json.loads(path.read_text(encoding="utf-8"))
    log_path = Path(job["log"])
    events_path = Path(job["events"])
    profile = job.get("profile", "standard")
    if job.get("status") == "canceled":
        return 1  # canceled before the runner got going

    job.update({"status": "running", "pid": os.getpid(), "stage": "starting"})
    save_job(jobs_dir, job)

    env = os.environ.copy()
    env.update(
        {
            "PYTHONUNBUFFERED": "1",
            "CIPHER_JOB_ID": job["id"],
            "CIPHER_EVENT_LOG": str(events_path),
        }
    )

    try:
        with log_path.open("w", encoding="utf-8", buffering=1) as log:
            log.write(f"# job {job['id']}\n")
            log.write(f"# started {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            log.write(f"# source {job['src']}\n")
            log.write(f"# profile {profile}\n\n")
            # same interpreter, not ./analyze.sh: no bash on Windows, and the
            # desktop app's code folder isn't where analysis/ should land
            command = [
                sys.executable,
                str(CODE_ROOT / "analyze.py"),
                job["src"],
                "--profile",
                profile,
                *(["--old-record"] if job.get("old_record") else []),
            ]
            retried_native_crash = False
            for attempt in (1, 2):
                proc = subprocess.Popen(
                    command,
                    cwd=DATA_ROOT,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    env=env,
                )
                job.update({"child_pid": proc.pid, "attempt": attempt})
                save_job(jobs_dir, job)
                rc = proc.wait()
                if rc != -signal.SIGSEGV or attempt == 2:
                    break
                retried_native_crash = True
                log.write("\n→ analysis crashed with SIGSEGV; retrying once with cached work…\n\n")
        job["rc"] = rc
        job["status"] = "done" if rc == 0 else "error"
        if rc == -signal.SIGSEGV and retried_native_crash:
            job["error"] = "Analysis crashed with SIGSEGV after one automatic retry."
        elif rc != 0:
            suffix = " after retrying a SIGSEGV" if retried_native_crash else ""
            job["error"] = f"Analysis exited with status {rc}{suffix}."
    except BaseException as exc:
        job["status"] = "error"
        job["error"] = str(exc)
        job["traceback"] = traceback.format_exc(limit=8)
        job["rc"] = None
    finally:
        job["ended"] = time.time()
        save_job(jobs_dir, job)
    return 0 if job["status"] == "done" else 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: job_runner.py <job.json>")
    raise SystemExit(main(sys.argv[1]))
