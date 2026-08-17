"""Detached runner for one durable Cipher analysis job."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

from job_store import save_job


ROOT = Path(__file__).parent.resolve()


def main(job_file: str) -> int:
    path = Path(job_file).resolve()
    jobs_dir = path.parent
    job = json.loads(path.read_text(encoding="utf-8"))
    log_path = Path(job["log"])
    events_path = Path(job["events"])
    profile = job.get("profile", "standard")

    job.update({"status": "running", "pid": os.getpid(), "stage": "starting"})
    save_job(jobs_dir, job)

    env = os.environ.copy()
    env.update({
        "PYTHONUNBUFFERED": "1",
        "CIPHER_JOB_ID": job["id"],
        "CIPHER_EVENT_LOG": str(events_path),
    })

    try:
        with log_path.open("w", encoding="utf-8", buffering=1) as log:
            log.write(f"# job {job['id']}\n")
            log.write(f"# started {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            log.write(f"# source {job['src']}\n")
            log.write(f"# mode curated · profile {profile}\n\n")
            proc = subprocess.Popen(
                ["./analyze.sh", job["src"], "--chop-mode", "curated", "--profile", profile],
                cwd=ROOT,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
            )
            job["child_pid"] = proc.pid
            save_job(jobs_dir, job)
            rc = proc.wait()
        job["rc"] = rc
        job["status"] = "done" if rc == 0 else "error"
        if rc != 0:
            job["error"] = f"Analysis exited with status {rc}."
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
