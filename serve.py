"""Local dev server for Cipher: serves all the reports plus a homepage listing
analyzed songs and a form to start an analysis from a link or audio file."""

import html
import http.server
import io
import json
import os
import platform
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import tomllib
import uuid
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import marks
import pd2027
from fs_utils import CODE_ROOT, DATA_ROOT, resolve_stored_input
from job_store import ACTIVE_STATUSES, job_path, load_jobs, process_exists, save_job, stop_process_group
from ui_common import FAVICON_SVG, display_title, nav_bar

ROOT = DATA_ROOT
JOBS_DIR = ROOT / ".jobs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
MORE_SAMPLES_LOCK = threading.Lock()
MAX_REQUEST_BYTES = 64 * 1024
REGION_PAD_SEC = 4.0  # stem audio around a sample that the trim bar can reach into
MAX_UPLOAD_BYTES = 500_000_000
AUDIO_EXTENSIONS = {".aac", ".aif", ".aiff", ".flac", ".m4a", ".mp3", ".mp4", ".ogg", ".opus", ".wav", ".webm"}
# shown on an empty library so a first run has something to click
SUGGESTIONS = (
    ("Rock", "Led Zeppelin – Whole Lotta Love", "https://www.youtube.com/watch?v=HibBnC6SVk8"),
    ("Italo disco", "Gazebo – I Like Chopin", "https://www.youtube.com/watch?v=Dtrgwqei7ww"),
    ("Modern classical", "Max Richter – On the Nature of Daylight", "https://www.youtube.com/watch?v=InyT9Gyoz_o"),
    ("Jazz", "Miles Davis – So What", "https://www.youtube.com/watch?v=ylXk1LBvIqU"),
    ("Funk break", "The Winstons – Amen, Brother", "https://www.youtube.com/watch?v=GxZuq57_bYM"),
    ("French house", "Daft Punk – Around the World", "https://www.youtube.com/watch?v=K0HSD_i2DvA"),
)
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
PUBLIC_ROOTS = (ROOT / "analysis", ROOT / "media", ROOT / "exports")
# Filled in by desktop.py: native actions the pages can ask for with POST /api/shell/<name>
# (file dialog, clipboard, Finder). Each returns {"go": url} to navigate, {"message": text}
# to show, or {}. Non-empty means we run inside the desktop app, which changes the chrome.
SHELL_ACTIONS: dict[str, Callable[[], dict]] = {}


def _persist_job(job: dict) -> None:
    """Atomically persist one job without contending with other runners."""
    try:
        save_job(JOBS_DIR, job)
    except Exception as e:
        print(f"  [jobs] persist failed: {e}", file=sys.stderr)


def _refresh_jobs() -> list[dict]:
    """Refresh the in-memory view from durable per-job records."""
    try:
        jobs = load_jobs(JOBS_DIR)
        with JOBS_LOCK:
            JOBS.clear()
            JOBS.update((job["id"], job) for job in jobs)
        return jobs
    except Exception as e:
        print(f"  [jobs] refresh failed: {e}", file=sys.stderr)
        return list(JOBS.values())


def _load_jobs() -> None:
    jobs = _refresh_jobs()
    if jobs:
        print(f"  [jobs] restored {len(jobs)} durable job(s)")


def _source_key(src: str) -> str:
    """Stable identity for duplicate protection, ignoring YouTube tracking data."""
    if not re.match(r"^https?://", src):
        return f"file:{Path(src).resolve()}"
    parts = urlsplit(src)
    host = parts.netloc.lower().removeprefix("www.")
    query = parse_qs(parts.query)
    if host == pd2027.HOST:
        return pd2027.source_key(src)
    if host in {"youtube.com", "m.youtube.com", "music.youtube.com"}:
        if query.get("v"):
            return f"youtube:{query['v'][0]}"
        # /shorts/<id>, /embed/<id>, /live/<id> are the same video as watch?v=<id>
        m = re.match(r"^/(?:shorts|embed|live)/([^/?#]+)", parts.path)
        if m:
            return f"youtube:{m.group(1)}"
    if host == "youtu.be" and parts.path.strip("/"):
        return f"youtube:{parts.path.strip('/').split('/')[0]}"
    return f"url:{parts.scheme.lower()}://{host}{parts.path}?{parts.query}"


def _song_source_keys(input_path: str) -> set[str]:
    """The source keys a library song answers to: its file, and the YouTube video it was downloaded from."""
    if not input_path:
        return set()
    keys = {_source_key(input_path)}
    if m := re.search(r"\[(pd27-[\w.-]+)\]$", Path(input_path).stem):
        keys.add(m[1])
    elif m := re.search(r"\[([\w-]{11})\]$", Path(input_path).stem):
        keys.add(f"youtube:{m.group(1)}")
    return keys


def _validated_web_source(src: str) -> tuple[str, bool]:
    """Validate browser-submitted sources and return the canonical value and URL flag."""
    parts = urlsplit(src)
    if parts.scheme in {"http", "https"}:
        if page := pd2027.canonical_url(src):
            return page, True
        if (parts.hostname or "").lower() not in YOUTUBE_HOSTS:
            raise ValueError("Paste a YouTube link or a PD2027 recording link.")
        return src, True
    path = Path(src).expanduser().resolve()
    media_root = (ROOT / "media").resolve()
    # files outside media/ are allowed only when they back a library song, so the
    # homepage re-analyze button works for analyses whose audio lives elsewhere
    if not path.is_file() or not (path.is_relative_to(media_root) or path in _library_inputs()):
        raise ValueError("Local web analyses must use an existing file inside media/.")
    return str(path), False


def _library_inputs() -> set[Path]:
    return {Path(s["input"]).resolve() for s in list_songs() if s["input"]}


def _queue_job(src: str, is_url: bool, profile: str, old_record: bool = False) -> str:
    """Start a detached analysis job for a validated source and return its id.
    A source that is already running returns that job instead of a second one."""
    source_key = _source_key(src)
    for existing in _refresh_jobs():
        if existing.get("status") in ACTIVE_STATUSES and existing.get("source_key") == source_key:
            return existing["id"]
    jid = uuid.uuid4().hex[:8]
    log_path = JOBS_DIR / f"{jid}.log"
    events_path = JOBS_DIR / f"{jid}.events.jsonl"
    # store a short label for the jobs table — file basename for local analyses
    label = src if is_url else Path(src).name
    job = {
        "id": jid,
        "url": label,
        "src": src,
        "is_url": is_url,
        "profile": profile,
        "old_record": old_record,
        "source_key": source_key,
        "status": "queued",
        "log": str(log_path),
        "events": str(events_path),
        "stage": "queued",
        "progress": 0,
        "started": time.time(),
        "pid": None,
        "child_pid": None,
        "rc": None,
    }
    _persist_job(job)
    print(f"  [job {jid}] queued · {label} · log → {log_path.relative_to(ROOT)}")
    try:
        proc = subprocess.Popen(
            [sys.executable, str(CODE_ROOT / "job_runner.py"), str(job_path(JOBS_DIR, jid))],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        # reap the runner so its pid stops existing when it exits; a zombie
        # still passes os.kill(pid, 0) and would hide a crashed runner
        RUNNER_PIDS[jid] = proc.pid

        def reap() -> None:
            proc.wait()
            RUNNER_PIDS.pop(jid, None)

        threading.Thread(target=reap, daemon=True).start()
    except Exception as e:
        job.update(
            {
                "status": "error",
                "error": f"Could not start the job runner: {e}",
                "ended": time.time(),
            }
        )
        _persist_job(job)
    return jid


# runners this server started, by job id, so Cancel works before a runner saves its pid
RUNNER_PIDS: dict[str, int] = {}


def cancel_job(jid: str) -> dict | None:
    """Stop a queued or running job and mark it canceled. Stops the runner's whole process
    group (it leads its own session), so analyze.py and its tools stop too. A job that
    already finished keeps its status. Returns the job, or None if there is no such job."""
    _refresh_jobs()
    job = JOBS.get(jid)
    if not job or job.get("status") not in ACTIVE_STATUSES:
        return job
    pid = job.get("pid") or RUNNER_PIDS.get(jid)
    if pid and process_exists(pid):
        stop_process_group(int(pid))
    # reread: the runner may have saved a final status before it stopped
    try:
        job = json.loads(job_path(JOBS_DIR, jid).read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        pass
    if job.get("status") != "done":
        job.pop("error", None)
        job.update({"status": "canceled", "ended": time.time(), "message": "Canceled"})
        _persist_job(job)
    with JOBS_LOCK:
        JOBS[jid] = job
    return job


def _media_dest(name: str, size: int) -> Path:
    """Where an incoming audio file of this name and size goes in media/. The same name
    and size is the same song again, so it reuses that file (and its analysis)."""
    media = ROOT / "media"
    media.mkdir(parents=True, exist_ok=True)
    dest = media / name
    n = 2
    while dest.exists() and dest.stat().st_size != size:
        dest = media / f"{Path(name).stem} ({n}){Path(name).suffix}"
        n += 1
    return dest


def _check_audio_name(name: str) -> None:
    if name.startswith(".") or Path(name).suffix.lower() not in AUDIO_EXTENSIONS:
        raise ValueError("Pick an audio file: " + ", ".join(sorted(AUDIO_EXTENSIONS)))


def import_audio_file(src: Path, profile: str = "standard") -> str:
    """Copy a local audio file into media/ and start analyzing it; returns the job id.
    The desktop app's File > Analyze File… uses this, like an upload without the HTTP."""
    src = src.expanduser().resolve()
    _check_audio_name(src.name)
    if not src.is_relative_to((ROOT / "media").resolve()):
        dest = _media_dest(src.name, src.stat().st_size)
        if not dest.exists():
            tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.uploading")
            shutil.copyfile(src, tmp)
            os.replace(tmp, dest)
            print(f"  [import] {dest.name}")
        src = dest.resolve()
    return _queue_job(str(src), False, profile)


def _tail(path: Path, n: int = 12) -> str:
    """Return the last n lines of a log file. Empty string if the file is missing."""
    if not path.exists():
        return ""
    try:
        # cap read at 64KB so a runaway log doesn't blow our memory
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 65536))
            data = f.read().decode("utf-8", errors="replace")
        # progress bars redraw with \r; keep only the final redraw of each line
        lines = [line.rsplit("\r", 1)[-1] for line in data.split("\n")]
        return "\n".join(lines[-n:]).rstrip("\n")
    except Exception:
        return ""


# hot-reload a sibling module when its source changes, so edits to
# analyze.py show up without restarting the server
_module_mtimes: dict[str, float] = {}


def _fresh_module(name: str):
    import importlib

    mod = importlib.import_module(name)
    try:
        mt = (CODE_ROOT / f"{name}.py").stat().st_mtime
    except FileNotFoundError:
        return mod
    last = _module_mtimes.get(name)
    if last is None:
        _module_mtimes[name] = mt  # first import is already fresh
    elif mt > last:
        _module_mtimes[name] = mt
        importlib.reload(mod)
    return mod


# poor-man HMR: injected into report and homepage responses. polls the max mtime
# of the python sources so the browser reloads when any of them changes.


_HMR_SCRIPT = """<script>
(function() {
  let last = null;
  setInterval(async () => {
    if (document.visibilityState !== 'visible') return;
    try {
      const r = await fetch('/api/mtime', { cache: 'no-store' });
      if (!r.ok) return;
      const { mtime } = await r.json();
      if (last === null) { last = mtime; return; }
      if (mtime !== last) {
        console.log('[hmr] source changed, reloading');
        location.reload();
      }
    } catch (e) {}
  }, 2500);
})();
</script>"""


def _shell_os() -> str | None:
    """The OS name the desktop chrome styles for, or None in a plain browser."""
    if not SHELL_ACTIONS:
        return None
    return {"darwin": "mac", "win32": "windows"}.get(sys.platform, "linux")


def _with_chrome(page: str, here: str, subtitle: str | None = None) -> str:
    """Add the shared nav bar after <body> and the HMR poll before </body>. In the
    desktop app <html> also gets data-shell/data-os so the pages can make room for the
    toolbar, which shows `here` with `subtitle` under it (see ui_common.nav_bar)."""
    shell = _shell_os()
    if shell:
        page = re.sub(r"<html\b", f'<html data-shell="desktop" data-os="{shell}"', page, count=1)
    recent = [(s["title"], s["report"]) for s in list_songs()[:6] if s.get("report")] if shell else None
    page = re.sub(r"<body[^>]*>", lambda m: m.group(0) + nav_bar(here, shell, recent, subtitle), page, count=1)
    return page.replace("</body>", _HMR_SCRIPT + "</body>", 1)


def _load_song(slug_dir: Path) -> dict | None:
    aj = slug_dir / "analysis.json"
    if not aj.exists():
        return None
    # skip on ANY failure (unparseable, missing keys from a job killed mid-write,
    # older schema) — one bad analysis.json must not 500 the whole homepage
    try:
        return _song_meta(slug_dir, aj)
    except Exception as e:
        print(f"  [warn] skipping {slug_dir.name}: {e}", file=sys.stderr)
        return None


def _song_meta(slug_dir: Path, aj: Path) -> dict:
    data = json.loads(aj.read_text())
    cover = None
    for c in ("cover.jpg", "cover.svg"):
        if (slug_dir / c).exists():
            cover = c
            break
    # analysis.json stores the input as an absolute path, which goes stale when
    # the repo or media moves; resolve it the same way analyze.py does
    stored = data.get("input", "")
    src = resolve_stored_input(stored, ROOT)
    return {
        "slug": slug_dir.name,
        "title": display_title(Path(stored).stem),
        "input": str(src) if src else "",
        "key": data["key"]["key"],
        "key_conf": data["key"]["confidence"],
        "bpm": data["bpm"],
        "duration": data["duration_sec"],
        "n_chord_segments": data.get("n_chord_segments", 0),
        "report": f"analysis/{slug_dir.name}/report.html",
        "cover": f"analysis/{slug_dir.name}/{cover}" if cover else None,
        "mtime": aj.stat().st_mtime,
        "old_record": bool(data.get("old_record")),
        "has_samples": (slug_dir / "samples").exists(),
        "has_lyrics": (slug_dir / "lyrics.json").exists(),
    }


def list_songs() -> list[dict]:
    out = []
    analysis_dir = ROOT / "analysis"
    if not analysis_dir.exists():
        return out
    for d in sorted(analysis_dir.iterdir()):
        if d.is_dir() and d.name != "stems":
            s = _load_song(d)
            if s:
                out.append(s)
    out.sort(key=lambda s: -s["mtime"])
    return out


def _sharp(s: str) -> str:
    return s.replace("#", "♯")


def _fmt_mss(t: float) -> str:
    return f"{int(t // 60)}:{int(t % 60):02d}"


def _job_report_url(job: dict) -> str | None:
    """Report URL for a finished job, from the slug its `complete` event recorded."""
    slug = job.get("slug")
    if job.get("status") != "done" or not slug or not re.fullmatch(r"[\w.-]+", slug):
        return None
    return f"/analysis/{slug}/report.html" if (ROOT / "analysis" / slug / "report.html").exists() else None


JOB_BANNER = r"""  ___ ___ ___ _  _ ___ ___
 / __|_ _| _ \ || | __| _ \
| (__ | ||  _/ __ | _||   /
 \___|___|_| |_||_|___|_|_\ """

# pipeline stages in order, as analyze.py reports them, with the label the job page shows
JOB_STAGES = (
    ("download", "Download audio"),
    ("stems", "Split into stems"),
    ("audio", "Measure loudness"),
    ("music", "Find key and beat grid"),
    ("chords", "Detect chords"),
    ("midi", "Transcribe MIDI"),
    ("samples", "Cut samples"),
    ("lyrics", "Transcribe lyrics"),
    ("report", "Build report"),
)
JOB_SUBTITLES = {
    "queued": "Analyzing…",
    "running": "Analyzing…",
    "done": "Finished",
    "error": "Failed",
    "interrupted": "Failed",
    "canceled": "Canceled",
}


def _job_title(job: dict) -> str:
    """The song a job analyzes, named the way the library will name it."""
    slug = job.get("slug")
    if slug and re.fullmatch(r"[\w.-]+", slug) and (song := _load_song(ROOT / "analysis" / slug)):
        return song["title"]
    if not job.get("is_url"):
        return display_title(Path(str(job.get("src") or job.get("url", ""))).stem)
    # a link has a name once it's downloaded, and analyze.py logs the file name then
    try:
        with open(job["log"], encoding="utf-8", errors="replace") as log:
            head = log.read(65536)
    except OSError, KeyError:
        head = ""
    m = re.search(r"^→ (?:saved|analyzing): (.+)$", head, re.M)
    return display_title(Path(m.group(1).strip()).stem) if m else "Recording link"


def _job_subtitle(job: dict) -> str:
    return JOB_SUBTITLES.get(job.get("status", ""), "")


def render_job_log(job: dict) -> str:
    """Job page: the steps with a progress bar and Cancel, and the console log under a
    disclosure. While the job runs it polls /api/status for the stage and progress, and the
    log tail; on success it jumps to the song's report. Job id, PID and log path only show
    in a browser."""
    log_path = Path(job["log"])
    log_label = log_path.relative_to(ROOT) if log_path.is_relative_to(ROOT) else log_path
    title = _job_title(job)
    retry_field, retry_value = ("url", job.get("url", "")) if job.get("is_url") else ("src", str(job.get("src", "")))
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml;utf8,{FAVICON_SVG}">
<style>
  :root {{
    color-scheme:light dark;
    --paper:#fcfcfe; --paper-2:#f5f6fa; --paper-3:#eceef5;
    --ink:#16171d; --ink-soft:#545866; --ink-faint:#6e7280;
    --rule:#d9dce6; --rule-soft:#e8eaf1;
    --accent:#6a4fd8;
    --ok:#28a745; --bad:#e0453a;
    --rainbow:linear-gradient(90deg,#ff8fab,#ffb86b,#ffe27a,#8fe3a1,#7cc8ff,#a99bff);
    --ui:-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;
    /* the log is a console, so it keeps dark console colours in both modes */
    --con-bg:#1c1d22; --con-ink:#ececf1; --con-dim:#8a8e9b; --con-bad:#ff7b72; --con-step:#f08ab8; --con-arrow:#ffe27a;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --paper:#1c1d22; --paper-2:#24252c; --paper-3:#2c2e36;
      --ink:#ececf1; --ink-soft:#b0b3bf; --ink-faint:#8a8e9b;
      --rule:#3a3d48; --rule-soft:#2e3039;
      --accent:#a99bff;
      --ok:#30d158; --bad:#ff6961;
      --con-bg:#16171b;
    }}
  }}
  * {{ box-sizing:border-box; }}
  body {{ background:var(--paper); color:var(--ink); margin:0; font:13px/1.3 var(--ui); -webkit-font-smoothing:antialiased; }}
  html[data-shell="desktop"] button {{ cursor:default; }}
  main {{ max-width:680px; margin:0 auto; padding:24px 24px 48px; }}
  a {{ color:var(--accent); }}

  /* browser only: an in-page heading and the developer details */
  .head {{ display:flex; gap:24px; align-items:flex-start; margin-bottom:20px; }}
  .head > div {{ flex:1; min-width:0; }}
  h1 {{ margin:0 0 4px; font:700 22px/1.25 var(--ui); overflow-wrap:anywhere; display:flex; align-items:center; gap:10px; }}
  .dev {{ font-size:11px; color:var(--ink-faint); font-variant-numeric:tabular-nums; }}
  .dev code {{ font:11px ui-monospace,Menlo,monospace; }}
  .banner {{ margin:0; font:700 7px/1.15 ui-monospace,Menlo,monospace; white-space:pre; opacity:0.85;
    background:linear-gradient(90deg,#ff8fab,#ffb86b,#ffe27a,#8fe3a1,#7cc8ff,#a99bff,#ff8fab); background-size:300% 100%;
    -webkit-background-clip:text; background-clip:text; color:transparent; animation:shimmer 6s linear infinite; }}
  @media (prefers-color-scheme: light) {{ .banner {{ filter:saturate(1.6) brightness(0.82); }} }}
  @keyframes shimmer {{ to {{ background-position:-300% 0; }} }}
  .badge {{ flex:none; padding:2px 8px; border-radius:999px; font:600 11px/1.4 var(--ui); color:var(--ink-soft); background:var(--paper-3); }}
  .badge.queued, .badge.running {{ color:var(--accent); background:color-mix(in srgb,var(--accent) 16%,transparent); }}
  .badge.done {{ color:var(--ok); background:color-mix(in srgb,var(--ok) 16%,transparent); }}
  .badge.error, .badge.interrupted {{ color:var(--bad); background:color-mix(in srgb,var(--bad) 16%,transparent); }}
  /* the app's toolbar already shows the song and status */
  html[data-shell="desktop"] .head {{ display:none; }}

  /* progress: a rainbow determinate bar, with Cancel beside it like a Finder copy */
  .bar-row {{ display:flex; align-items:center; gap:12px; }}
  .progress {{ flex:1; height:6px; border-radius:3px; background:var(--rule-soft); overflow:hidden; }}
  /* the gradient spans the whole track, so a short bar shows only its pink end */
  .progress span {{ display:block; height:100%; width:0; border-radius:3px; background:var(--rainbow);
    background-size:calc(10000% / var(--p, 100)) 100%; transition:width 0.4s ease; }}
  .progress.failed span {{ background:var(--bad); }}
  .progress.canceled span {{ background:var(--ink-faint); }}
  /* still waiting for a first percentage: a soft sweep instead of an empty bar */
  .progress.waiting span {{ width:30% !important; background-size:100% 100%; animation:sweep 1.3s ease-in-out infinite; }}
  @keyframes sweep {{ from {{ transform:translateX(-100%); }} to {{ transform:translateX(340%); }} }}
  .push {{ font:13px var(--ui); height:24px; padding:0 12px; border:1px solid var(--rule); border-radius:6px; color:var(--ink);
    background:var(--paper); box-shadow:0 1px 1px rgba(0,0,0,0.05); }}
  .push:hover {{ background:var(--paper-3); }}
  .push:disabled {{ color:var(--ink-faint); }}
  .status {{ display:flex; gap:8px; margin-top:6px; font-size:12px; color:var(--ink-soft); font-variant-numeric:tabular-nums; }}
  .status #elapsed {{ margin-left:auto; color:var(--ink-faint); }}

  /* steps: a grouped list, one 28px row per step */
  .stages {{ margin:20px 0 0; padding:0 12px; list-style:none; border:1px solid var(--rule-soft); border-radius:10px; background:var(--paper-2); }}
  .stages li {{ display:flex; align-items:center; gap:10px; height:30px; color:var(--ink-faint); }}
  .stages li + li {{ border-top:1px solid var(--rule-soft); }}
  .stages li.done, .stages li.now {{ color:var(--ink); }}
  .stages li.now {{ font-weight:600; }}
  .stages li.failed {{ color:var(--bad); font-weight:600; }}
  .stages .t {{ margin-left:auto; font-size:11px; color:var(--ink-faint); font-weight:400; font-variant-numeric:tabular-nums; }}
  .ic {{ flex:none; width:15px; height:15px; border-radius:50%; border:1.5px solid var(--rule); display:inline-flex; align-items:center; justify-content:center; }}
  .done .ic {{ border:0; background:var(--ok); }}
  .done .ic::after {{ content:""; width:7px; height:4px; margin-top:-2px; border:solid #fff; border-width:0 0 1.6px 1.6px; transform:rotate(-45deg); }}
  .now .ic {{ border-color:color-mix(in srgb,var(--accent) 25%,transparent); border-top-color:var(--accent); animation:spin 0.8s linear infinite; }}
  .failed .ic {{ border:0; background:var(--bad); color:#fff; font:700 10px/1 var(--ui); }}
  .failed .ic::after {{ content:"!"; }}
  .stopped .ic {{ border:0; background:var(--ink-faint); }}
  .stopped .ic::after {{ content:""; width:7px; height:1.6px; background:var(--paper); }}
  @keyframes spin {{ to {{ transform:rotate(360deg); }} }}

  #error {{ margin-top:16px; padding:8px 12px; border-radius:8px; background:color-mix(in srgb,var(--bad) 12%,transparent); color:var(--ink); font-size:12px; }}

  /* the console log, behind a disclosure */
  details {{ margin-top:20px; }}
  summary {{ display:inline-flex; align-items:center; gap:6px; list-style:none; font-size:13px; color:var(--ink-soft); cursor:default; user-select:none; }}
  summary::-webkit-details-marker {{ display:none; }}
  summary::before {{ content:""; width:0; height:0; border-style:solid; border-width:4px 0 4px 6px; border-color:transparent transparent transparent currentColor; transition:transform 0.15s; }}
  details[open] summary::before {{ transform:rotate(90deg); }}
  summary:focus-visible {{ outline:2px solid var(--accent); outline-offset:2px; border-radius:4px; }}
  pre#log {{ margin:10px 0 0; padding:12px 14px; max-height:55vh; overflow:auto; border-radius:8px; background:var(--con-bg); color:var(--con-ink);
    white-space:pre-wrap; word-wrap:break-word; font:12px/1.5 'JetBrains Mono',ui-monospace,Menlo,monospace; }}
  #log .arrow {{ color:var(--con-arrow); }}
  #log .step {{ color:var(--con-step); font-weight:700; }}
  #log .dim {{ color:var(--con-dim); }}
  #log .bad {{ color:var(--con-bad); }}
  @media (max-width:720px) {{ main {{ padding:16px 14px 40px; }} .banner {{ display:none; }} }}
</style></head><body>
<main>
<header class="head">
  <div>
    <h1 class="page-title"><span id="name">{html.escape(title)}</span><span class="badge" id="badge"></span></h1>
    <div class="dev">Job <code>{job["id"]}</code> · PID <span id="pid">–</span> · Log <code>{html.escape(str(log_label))}</code></div>
  </div>
  <pre class="banner" aria-hidden="true">{html.escape(JOB_BANNER)}</pre>
</header>
<div class="bar-row">
  <div class="progress" id="progress" role="progressbar" aria-label="Progress" aria-valuemin="0" aria-valuemax="100"><span id="bar"></span></div>
  <button type="button" class="push" id="cancel" hidden>Cancel</button>
  <form method="POST" action="/analyze" id="retry" hidden><input type="hidden" name="{retry_field}" value="{html.escape(retry_value, quote=True)}">{OLD_RECORD_FIELD if job.get("old_record") else ""}<button type="submit" class="push">Try Again</button></form>
</div>
<div class="status"><span id="msg"></span><span id="elapsed"></span></div>
<ol class="stages" id="stages"></ol>
<div id="error" hidden></div>
<details id="logbox"><summary>Show Log</summary><pre id="log">Loading…</pre></details>
</main>
<script>
const jid = {json.dumps(job["id"])};
const STAGES = {json.dumps(JOB_STAGES)};
const SUBTITLES = {json.dumps(JOB_SUBTITLES)};
const $ = (id) => document.getElementById(id);
// the spinner is a CSS animation; a negative delay keeps its phase steady when the list is redrawn
const spinDelay = () => `animation-delay:-${{((performance.now() / 1000) % 0.8).toFixed(3)}}s`;
const seen = {{}};  // stage -> first time we saw it, for per-stage timings
let job = null, timer = null, lastAt = -1, openedOnFailure = false;
let name = {json.dumps(title)};
const esc = s => s.replace(/[&<>]/g, c => ({{'&': '&amp;', '<': '&lt;', '>': '&gt;'}})[c]);
const mss = s => `${{Math.floor(s / 60)}}:${{String(Math.floor(s % 60)).padStart(2, '0')}}`;
const isLive = j => j.status === 'queued' || j.status === 'running';
const isFailed = j => j.status === 'error' || j.status === 'interrupted';

function colour(line) {{
  const e = esc(line);
  if (/error|traceback|failed|exception/i.test(line)) return `<span class="bad">${{e}}</span>`;
  if (/^\\s*\\[\\d\\/\\d\\]/.test(line)) return `<span class="step">${{e}}</span>`;
  if (/^\\s*→/.test(line)) return `<span class="arrow">${{e}}</span>`;
  if (/^\\s*(#|\\[timing\\])|\\d+%\\|/.test(line)) return `<span class="dim">${{e}}</span>`;
  return e;
}}

// the disclosure names what a click does, and opens at the newest lines
$('logbox').addEventListener('toggle', () => {{
  const open = $('logbox').open;
  $('logbox').querySelector('summary').textContent = open ? 'Hide Log' : 'Show Log';
  if (open) $('log').scrollTop = $('log').scrollHeight;
}});

// toolbar title and subtitle in the app; the in-page heading in a browser
function setHeading() {{
  const sub = SUBTITLES[job.status] || '';
  document.title = name;
  $('name').textContent = name;
  $('badge').textContent = sub;
  $('badge').className = 'badge ' + job.status;
  const t = document.querySelector('.cx-bar .cx-name'), s = document.querySelector('.cx-bar .cx-subtitle');
  if (t) t.textContent = name;
  if (s) s.textContent = sub;
}}

// redrawn ~8 times a second so the timers and spinner stay current
function paint() {{
  if (!job) return;
  const live = isLive(job), failed = isFailed(job), canceled = job.status === 'canceled';
  const now = Date.now() / 1000;
  $('elapsed').textContent = mss((job.ended || now) - job.started);
  const order = STAGES.map(s => s[0]).filter(s => job.is_url || s !== 'download');
  let at = job.status === 'done' ? order.length : order.indexOf(job.stage);
  if (at >= 0) lastAt = at;
  else if (!live) at = lastAt;  // a failure or cancel reports its own stage; keep the step it stopped on
  $('stages').innerHTML = order.map((s, i) => {{
    const label = STAGES.find(x => x[0] === s)[1];
    const next = seen[order[i + 1]] || (job.ended || now);
    const took = seen[s] && i < at ? `<span class="t">${{mss(next - seen[s])}}</span>` : '';
    if (i < at) return `<li class="done"><i class="ic"></i>${{label}}${{took}}</li>`;
    if (i === at && live) return `<li class="now"><i class="ic" style="${{spinDelay()}}"></i>${{label}}<span class="t">${{seen[s] ? mss(now - seen[s]) : ''}}</span></li>`;
    if (i === at && failed) return `<li class="failed"><i class="ic"></i>${{label}}</li>`;
    if (i === at && canceled) return `<li class="stopped"><i class="ic"></i>${{label}}</li>`;
    return `<li><i class="ic"></i>${{label}}</li>`;
  }}).join('');
  const p = job.status === 'done' ? 100 : (job.progress || 0);
  $('progress').className = 'progress' + (failed ? ' failed' : canceled ? ' canceled' : live && !p ? ' waiting' : '');
  $('progress').setAttribute('aria-valuenow', p);
  $('bar').style.width = p + '%';
  $('bar').style.setProperty('--p', Math.max(p, 1));
  $('msg').textContent = job.status === 'done' ? 'Finished. Opening the report…'
    : failed ? 'The analysis stopped with an error.'
    : canceled ? 'Canceled'
    : job.status === 'queued' ? 'Waiting to start…'
    : p ? p + '%' : 'Starting…';
  $('cancel').hidden = !live;
  $('retry').hidden = !(failed || canceled);
}}

async function refresh() {{
  try {{
    const [s, l] = await Promise.all([
      fetch('/api/status', {{ cache: 'no-store' }}).then(r => r.json()),
      fetch('/api/jobs/' + jid + '/log?n=300', {{ cache: 'no-store' }}).then(r => r.text()),
    ]);
    job = s.find(x => x.id === jid);
    // follow the log while the job runs and the log is scrolled to its end
    const log = $('log');
    const stick = job && isLive(job) && log.scrollTop + log.clientHeight >= log.scrollHeight - 40;
    log.innerHTML = l ? l.split('\\n').map(colour).join('\\n') : 'The log is empty.';
    if (stick) log.scrollTop = log.scrollHeight;
    if (!job) return;
    if (job.title) name = job.title;
    if (job.stage && !seen[job.stage]) seen[job.stage] = Date.now() / 1000;
    $('pid').textContent = job.pid || '–';
    setHeading();
    if (isFailed(job)) {{
      $('error').textContent = job.error || 'The analysis stopped before it finished.';
      $('error').hidden = false;
      if (!openedOnFailure) {{ openedOnFailure = true; $('logbox').open = true; log.scrollTop = log.scrollHeight; }}
    }}
    paint();
    if (job.status === 'done' && job.report_url) setTimeout(() => location.href = job.report_url, 1400);
    if (!isLive(job)) clearInterval(timer);
  }} catch (e) {{ /* server restarting; try again next tick */ }}
}}

$('cancel').addEventListener('click', async () => {{
  const stop = await cipherConfirm(`Stop analyzing “${{name}}”?`, {{
    message: 'The steps that already finished are kept.', ok: 'Stop', cancel: 'Keep Going', danger: true }});
  if (!stop) return;
  const button = $('cancel');
  button.disabled = true;
  button.textContent = 'Canceling…';
  try {{
    const r = await fetch('/api/jobs/' + jid + '/cancel', {{ method: 'POST' }});
    if (!r.ok) throw new Error(r.statusText);
  }} catch (e) {{
    cipherToast('Could not stop the analysis: ' + e.message);
  }}
  button.disabled = false;
  button.textContent = 'Cancel';
  refresh();
}});

refresh();
timer = setInterval(refresh, 2000);
setInterval(paint, 120);
</script>
</body></html>"""


APP_VERSION = tomllib.loads((CODE_ROOT / "pyproject.toml").read_text())["project"]["version"]


def _git_sha() -> str:
    """Short commit for a source checkout; empty in the desktop app, which has no .git."""
    if not (CODE_ROOT / ".git").exists():
        return ""
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=CODE_ROOT, capture_output=True, text=True, timeout=2
        ).stdout.strip()
    except OSError, subprocess.SubprocessError:
        return ""


GIT_SHA = _git_sha()
_stats_cache: tuple[float, int, int] = (0.0, 0, 0)


def _library_files() -> tuple[int, int]:
    """File count and bytes under analysis/, media/ and exports/. Walking thousands of
    sample WAVs takes a moment, so the result is reused for 30 seconds."""
    global _stats_cache
    when, files, size = _stats_cache
    if time.time() - when < 30:
        return files, size
    files = size = 0
    for sub in ("analysis", "media", "exports"):
        for dirpath, _, names in os.walk(ROOT / sub):
            for name in names:
                try:
                    size += os.stat(os.path.join(dirpath, name)).st_size
                    files += 1
                except OSError:
                    pass
    _stats_cache = (time.time(), files, size)
    return files, size


def _fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1000:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.2f} GB"


def _mast_info(port: int, n_songs: int) -> str:
    """Console-style readout for the homepage header: build, runtime, server, data."""
    files, size = _library_files()
    home = str(Path.home())
    data = str(ROOT)
    data = "~" + data[len(home) :] if data.startswith(home) else data
    lines = [
        f"cipher {APP_VERSION}" + (f" · {GIT_SHA}" if GIT_SHA else ""),
        f"python {platform.python_version()} · {sys.platform} {platform.machine()}",
        f"127.0.0.1:{port} · pid {os.getpid()}",
        data,
        f"{n_songs} song{'s' if n_songs != 1 else ''} · {files:,} file{'s' if files != 1 else ''} · {_fmt_size(size)}",
    ]
    return html.escape("\n".join(lines))


def _songs_label(n: int) -> str:
    return f"{n} song{'s' if n != 1 else ''}"


# keeps old record mode on when a song or a failed job runs again
OLD_RECORD_FIELD = '<input type="hidden" name="old_record" value="1">'

# "Analyze again" glyph over a song's artwork: a clockwise arrow
_REANALYZE_ICON = (
    '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" fill="none" stroke="currentColor" '
    'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M13 8a5 5 0 1 1-1.46-3.54"/><path d="M12 1.8v3h-3"/></svg>'
)


def render_homepage(port: int = 8765, songs: list[dict] | None = None) -> str:
    songs = list_songs() if songs is None else songs
    jobs = _refresh_jobs()
    active_jobs = [j for j in jobs if j.get("status") in ACTIVE_STATUSES]
    # Finished songs are in the library, so the jobs row shows only running jobs and the
    # latest failure per source. A retry that worked or was canceled hides older failures.
    seen_sources = {j.get("source_key") or _source_key(j.get("src", j.get("url", ""))) for j in active_jobs}
    # when each source was last analysed, so a failure fixed since (by a later run or the CLI) drops off
    analysed: dict[str, float] = {}
    for s in songs:
        for key in _song_source_keys(s["input"]):
            analysed[key] = max(analysed.get(key, 0.0), s["mtime"])
    failed_recent = []
    for job in reversed(jobs):
        if job.get("status") in ACTIVE_STATUSES:
            continue
        source = job.get("source_key") or _source_key(job.get("src", job.get("url", "")))
        if source in seen_sources:
            continue
        seen_sources.add(source)
        if job.get("status") in ("error", "interrupted") and analysed.get(source, 0.0) <= (job.get("ended") or 0):
            failed_recent.append(job)
            if len(failed_recent) == 5:
                break

    song_cards = ""
    for s in songs:
        cover_html = (
            f'<img src="{html.escape(s["cover"], quote=True)}" alt="" loading="lazy">'
            if s["cover"]
            else '<div class="placeholder">♪</div>'
        )
        # re-analyze form runs the existing local audio file again (no re-download)
        # `input` may be missing on legacy entries; in that case skip the button
        reanalyze_html = ""
        if s.get("input"):
            title = html.escape(f"Analyze “{s['title']}” again?", quote=True)
            reanalyze_html = (
                f'<form class="reanalyze" method="POST" action="/analyze" data-confirm="{title}" '
                f'data-confirm-message="This cuts a fresh set of samples. Starred, trimmed and chained samples '
                f'are kept as the older version, and each starred one gets a new version too." data-confirm-ok="Analyze">'
                f'<input type="hidden" name="src" value="{html.escape(s["input"], quote=True)}">'
                f"{OLD_RECORD_FIELD if s['old_record'] else ''}"
                f'<button type="submit" title="Analyze Again" aria-label="Analyze again">{_REANALYZE_ICON}</button>'
                f"</form>"
            )
        sub = f"{_sharp(s['key'])} · {s['bpm']:.0f} BPM · {_fmt_mss(s['duration'])}"
        song_cards += f"""
    <div class="song-card" data-title="{html.escape(s["title"].lower(), quote=True)}">
      <a class="song-link" href="{html.escape(s["report"], quote=True)}">
        <div class="cover">{cover_html}</div>
        <div class="title">{html.escape(s["title"])}</div>
        <div class="song-sub">{html.escape(sub)}</div>
      </a>
      {reanalyze_html}
    </div>"""

    jobs_html = ""
    if active_jobs or failed_recent:
        stage_labels = dict(JOB_STAGES)

        def render_card(j: dict) -> str:
            live = j["status"] in ACTIVE_STATUSES
            name = _job_title(j)
            if j["status"] == "queued":
                meta = "Waiting to start…"
            elif live:
                meta = stage_labels.get(j.get("stage") or "", "Starting") + "…"
            else:
                meta = "Failed"
            progress = (
                f'<div class="job-progress"><span style="width:{int(j.get("progress", 0) or 0)}%"></span></div>'
                if live
                else ""
            )
            return (
                f'<a class="job-card {"running" if live else "err"}" href="/jobs/{j["id"]}" title="{html.escape(name, quote=True)}">'
                f'<span class="job-name"><i class="job-dot"></i>{html.escape(name)}</span>'
                f'<span class="job-meta">{html.escape(meta)}</span>{progress}</a>'
            )

        cards = "".join(render_card(j) for j in [*active_jobs, *failed_recent])
        jobs_html = (
            f'<section class="jobs"><div class="sec-head"><h2 class="small">Recent Jobs</h2></div>'
            f'<div class="job-row">{cards}</div></section>'
        )

    suggestion_cards = "".join(
        f'<form method="POST" action="/analyze">'
        f'<input type="hidden" name="url" value="{html.escape(url, quote=True)}">'
        f'<button type="submit"><span class="genre">{html.escape(genre)}</span>'
        f'<span class="song">{html.escape(title)}</span></button></form>'
        for genre, title, url in SUGGESTIONS
    )
    empty = (
        (
            '<p class="empty">No songs yet. Paste a link, choose an audio file, or try one of these.</p>'
            f'<div class="suggestions">{suggestion_cards}</div>'
        )
        if not songs
        else ""
    )
    n_label = _songs_label(len(songs))
    # the app's toolbar names the page, so the developer readout only shows in a browser
    mast_info = "" if _shell_os() else f'<pre class="mast-info">{_mast_info(port, len(songs))}</pre>'
    search = (
        (
            '<input type="search" class="lib-search" data-toolbar-search data-shortcut="filter" '
            'placeholder="Search" aria-label="Search the library">'
        )
        if songs
        else ""
    )

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Cipher · music analysis library</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml;utf8,{FAVICON_SVG}">
<style>
  :root {{
    color-scheme:light dark;
    --paper:#fcfcfe; --paper-2:#f5f6fa; --paper-3:#eceef5;
    --ink:#16171d; --ink-soft:#545866; --ink-faint:#6e7280;
    --rule:#d9dce6; --rule-soft:#e8eaf1;
    --accent:#6a4fd8; --accent-2:#d6488a; --gold:#f2994a; --gold-soft:#fdf0e3;
    --rainbow:linear-gradient(90deg,#ff8fab,#ffb86b,#ffe27a,#8fe3a1,#7cc8ff,#a99bff);
    /* page-local: text on an accent fill, and card shadows that read on both backgrounds */
    --on-accent:#fff;
    --card-shadow:0 1px 2px rgba(0,0,0,0.06),0 2px 8px rgba(0,0,0,0.04);
    --ui:-apple-system,BlinkMacSystemFont,system-ui,'Segoe UI',sans-serif;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --paper:#1c1d22; --paper-2:#24252c; --paper-3:#2c2e36;
      --ink:#ececf1; --ink-soft:#b0b3bf; --ink-faint:#8a8e9b;
      --rule:#3a3d48; --rule-soft:#2e3039;
      --accent:#a99bff; --accent-2:#f08ab8; --gold:#ffb86b; --gold-soft:#4a3d24;
      --on-accent:#16171d;
      --card-shadow:0 1px 2px rgba(0,0,0,0.35),0 2px 8px rgba(0,0,0,0.25);
    }}
  }}
  *{{box-sizing:border-box}}
  html,body{{background:var(--paper);color:var(--ink);margin:0;font-family:var(--ui);font-size:13px;line-height:1.3;-webkit-font-smoothing:antialiased}}
  .wrap{{max-width:1240px;margin:0 auto;padding:8px 24px 64px}}
  html[data-shell="desktop"] :is(button,.file-pick){{cursor:default}}

  /* MASTHEAD: a wide, short ribbon, plus a console readout in a browser */
  .mast{{display:flex;gap:20px;align-items:center;height:64px;margin:0 0 12px}}
  .mast-art{{flex:1;min-width:0;height:100%;display:block}}
  .mast-info{{margin:0;font:10.5px/1.55 'JetBrains Mono',ui-monospace,Menlo,monospace;color:var(--ink-soft);text-align:right;white-space:pre}}

  /* ANALYZE: a grouped form, like a macOS settings pane. The rainbow edge is the one flourish. */
  .new-form{{position:relative;margin:0 0 32px;padding:16px 18px 14px;border-radius:10px;border:1.5px solid transparent;
    background:linear-gradient(var(--paper-2),var(--paper-2)) padding-box,var(--rainbow) border-box;
    box-shadow:0 8px 32px -18px color-mix(in srgb,var(--accent) 55%,transparent)}}
  .new-form h2{{margin:0 0 2px;font:600 15px/1.3 var(--ui);color:var(--ink)}}
  .new-form .sub{{margin:0 0 12px;color:var(--ink-soft);font-size:12px}}
  .new-form .row{{display:flex;gap:8px;align-items:stretch}}
  .new-form input[type=url]{{flex:1;min-width:0;font:13px var(--ui);height:32px;padding:0 10px;border:1px solid var(--rule);background:var(--paper);color:var(--ink);border-radius:6px;box-shadow:inset 0 1px 1px rgba(0,0,0,0.04)}}
  .new-form input[type=url]::placeholder{{color:var(--ink-faint)}}
  .new-form input[type=url]:focus{{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 35%,transparent)}}
  .new-form .go{{font:500 13px/1 var(--ui);height:32px;padding:0 18px;border:0;border-radius:6px;cursor:pointer;color:var(--on-accent);background:var(--accent);
    box-shadow:0 1px 2px rgba(0,0,0,0.15),inset 0 1px 0 rgba(255,255,255,0.15);transition:filter 0.15s}}
  .new-form .go:hover{{filter:brightness(1.08)}}
  .new-form .go:active{{filter:brightness(0.92)}}
  /* in the desktop app use the user's system accent, where the web view knows it */
  @supports (color:AccentColor) {{
    html[data-shell="desktop"] .new-form .go{{background:AccentColor;color:AccentColorText}}
    html[data-shell="desktop"] .new-form input[type=url]:focus{{border-color:AccentColor;box-shadow:0 0 0 3px color-mix(in srgb,AccentColor 35%,transparent)}}
  }}
  .new-form .drop-row{{display:flex;align-items:center;gap:10px;margin-top:10px;padding:8px 10px;border:1px dashed var(--rule);border-radius:8px;color:var(--ink-soft);font-size:12px}}
  .new-form .drop-row .or{{flex:1}}
  .new-form .old-rec{{display:inline-flex;align-items:center;gap:5px;white-space:nowrap}}
  .new-form .old-rec input{{margin:0;accent-color:var(--accent)}}
  .new-form select{{margin-left:auto;font:13px var(--ui);height:24px;padding:0 6px;border:1px solid var(--rule);background:var(--paper);color:var(--ink);border-radius:6px}}
  .new-form .file-pick{{font:13px/22px var(--ui);height:24px;border:1px solid var(--rule);background:var(--paper);color:var(--ink);padding:0 10px;border-radius:6px;cursor:pointer;white-space:nowrap;box-shadow:0 1px 1px rgba(0,0,0,0.05)}}
  .new-form .file-pick:hover{{background:var(--paper-3)}}
  .new-form.drop .drop-row{{border-color:var(--accent);background:color-mix(in srgb,var(--accent) 10%,transparent);color:var(--ink)}}
  .new-form.busy{{opacity:0.7;pointer-events:none}}
  .new-form .upload-status{{margin-top:8px;font-size:12px;color:var(--ink-soft)}}

  /* section headers, macOS style: a semibold title with a secondary count */
  .sec-head{{display:flex;align-items:baseline;gap:8px;margin:0 0 10px}}
  .sec-head h2{{margin:0;font:700 22px/1.2 var(--ui);letter-spacing:-0.01em;color:var(--ink)}}
  .sec-head h2.small{{font:600 15px/1.3 var(--ui);letter-spacing:0}}
  .sec-head .count{{font-size:13px;color:var(--ink-faint)}}

  /* JOBS: small tiles that wrap onto more rows */
  .jobs{{margin:0 0 32px}}
  .job-row{{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:8px}}
  .job-card{{min-width:0;display:flex;flex-direction:column;gap:4px;padding:8px 10px;border:1px solid var(--rule-soft);border-radius:10px;background:var(--paper-2);color:var(--ink);text-decoration:none}}
  .job-card:hover{{background:var(--paper-3)}}
  .job-name{{display:flex;align-items:center;gap:6px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
  .job-dot{{flex:none;width:8px;height:8px;border-radius:50%;background:var(--ink-faint)}}
  .job-card.err .job-dot{{background:#ff453a}}
  .job-card.running .job-dot{{background:var(--accent);animation:job-pulse 1.2s ease-in-out infinite}}
  @keyframes job-pulse{{50%{{opacity:0.35}}}}
  .job-meta{{font-size:11px;color:var(--ink-soft);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
  .job-progress{{height:3px;border-radius:2px;background:var(--rule-soft);overflow:hidden}}
  .job-progress span{{display:block;height:100%;background:var(--rainbow);transition:width 0.3s}}

  /* SONG GRID: artwork with a title and a secondary line, like Apple Music */
  .lib-head{{margin:0 0 12px;align-items:center}}
  .app-only{{display:none}}
  html[data-shell="desktop"] .app-only{{display:block}}
  html[data-shell="desktop"] .page-title,html[data-shell="desktop"] .lib-head.none{{display:none}}
  html:not([data-shell]) .lib-search{{margin-left:auto;width:200px;height:24px;padding:0 8px 0 26px;font:13px var(--ui);color:var(--ink);border:1px solid var(--rule);border-radius:6px;
    background:var(--paper) url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='none' stroke='%238a8e9b' stroke-width='1.6' stroke-linecap='round'><circle cx='7' cy='7' r='4.5'/><path d='m10.5 10.5 3 3'/></svg>") no-repeat 8px center/12px}}
  html:not([data-shell]) .lib-search:focus{{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 35%,transparent)}}
  .songs{{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:24px 20px}}
  .song-card{{position:relative;min-width:0}}
  .song-link{{display:block;text-decoration:none;color:var(--ink);outline:none}}
  .cover{{aspect-ratio:1/1;border-radius:8px;overflow:hidden;background:var(--paper-3);
    box-shadow:0 1px 2px rgba(0,0,0,0.1),0 4px 14px rgba(0,0,0,0.08)}}
  @media (prefers-color-scheme: dark) {{ .cover{{box-shadow:0 1px 2px rgba(0,0,0,0.4),0 4px 14px rgba(0,0,0,0.35)}} }}
  .song-link:focus-visible .cover{{outline:3px solid color-mix(in srgb,var(--accent) 70%,transparent);outline-offset:2px}}
  .cover img{{width:100%;height:100%;object-fit:cover;display:block}}
  .placeholder{{display:flex;align-items:center;justify-content:center;width:100%;height:100%;font:40px var(--ui);color:var(--ink-faint)}}
  .title{{margin-top:8px;font:600 13px/1.3 var(--ui);color:var(--ink);overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}}
  .song-sub{{margin-top:2px;font-size:12px;color:var(--ink-soft);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
  /* analyze again: a small round button on the artwork's corner, on hover or keyboard focus */
  .reanalyze{{position:absolute;top:6px;right:6px;margin:0;opacity:0;transition:opacity 0.15s}}
  .song-card:hover .reanalyze,.song-card:focus-within .reanalyze{{opacity:1}}
  .reanalyze button{{display:flex;align-items:center;justify-content:center;width:24px;height:24px;padding:0;border:0;border-radius:50%;cursor:pointer;
    color:#fff;background:rgba(0,0,0,0.45);backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px)}}
  .reanalyze button:hover{{background:rgba(0,0,0,0.6)}}
  .reanalyze button:focus-visible{{outline:2px solid var(--accent);outline-offset:2px}}
  .no-match{{padding:32px 0;text-align:center;color:var(--ink-soft);font-size:13px}}

  .empty{{text-align:center;padding:2rem 1rem 1.2rem;color:var(--ink-soft);font-size:13px}}
  .suggestions{{display:grid;grid-template-columns:repeat(auto-fill,minmax(15rem,1fr));gap:10px;margin:0 0 3rem;--gl:42%}}
  @media (prefers-color-scheme: dark) {{ .suggestions{{--gl:72%}} }}
  .suggestions button{{width:100%;height:100%;text-align:left;background:var(--paper-2);border:1px solid var(--rule-soft);border-top:3px solid hsl(var(--h),75%,72%);border-radius:8px;padding:10px 12px;cursor:pointer;display:flex;flex-direction:column;gap:3px;color:var(--ink);font-family:var(--ui);box-shadow:var(--card-shadow)}}
  .suggestions button:hover{{background:var(--paper-3)}}
  .suggestions .genre{{font-size:11px;font-weight:500;color:hsl(var(--h),60%,var(--gl))}}
  .suggestions form:nth-child(6n+1){{--h:340}} .suggestions form:nth-child(6n+2){{--h:25}} .suggestions form:nth-child(6n+3){{--h:45}}
  .suggestions form:nth-child(6n+4){{--h:140}} .suggestions form:nth-child(6n+5){{--h:205}} .suggestions form:nth-child(6n){{--h:260}}
  .suggestions .song{{font-size:13px;font-weight:600}}
  @media (max-width:720px){{
    .wrap{{padding:8px 16px 48px}}
    .mast{{height:52px;gap:12px}}
    .mast-info{{font-size:9px}}
    .new-form{{padding:14px}}
    .new-form .row{{flex-direction:column;gap:8px}}
    .new-form input[type=url]{{flex:none;width:100%;height:38px}}
    .new-form .go{{min-height:38px}}
    .new-form .drop-row{{flex-wrap:wrap}}
    .new-form .drop-row .or{{order:1;flex-basis:100%}}
    html:not([data-shell]) .lib-search{{width:140px}}
    .songs{{grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:20px 14px}}
  }}
  /* touch screens: no hover to reveal Analyze Again, and nothing to drop a file from */
  @media (hover:none) {{
    .reanalyze{{opacity:1}}
    .new-form .drop-row .or{{display:none}}
  }}
</style>
</head><body>
<div class="wrap">

<header class="mast">
  <canvas class="mast-art" aria-hidden="true"></canvas>
  {mast_info}
</header>

<main>
<form class="new-form" method="POST" action="/analyze">
  <h2>Analyze a song</h2>
  <p class="sub">Paste a YouTube or PD2027 recording link, or bring your own audio. Cipher splits it into stems and cuts samples.</p>
  <div class="row">
    <input type="url" name="url" placeholder="YouTube or PD2027 recording URL" required autofocus data-shortcut="url" aria-label="YouTube or PD2027 recording link">
    <button type="submit" class="go">Analyze</button>
  </div>
  <div class="drop-row">
    <label class="file-pick" title="Analyze an audio file from this computer">Choose a file…<input type="file" accept="audio/*,.webm,.mp4,.opus,.flac" hidden data-shortcut="file"></label>
    <span class="or">or drop one here: mp3, wav, flac, m4a…</span>
    <select name="profile" aria-label="Analysis profile" title="Quick skips lyrics and polyphonic MIDI. Full adds Dettato multitrack MIDI.">
      <option value="standard">Standard</option>
      <option value="quick">Quick</option>
      <option value="full">Full</option>
    </select>
    <label class="old-rec" title="Takes off clicks and hiss before splitting the stems, and saves them as a Crackle stem"><input type="checkbox" name="old_record" value="1"> Old record</label>
  </div>
  <div class="upload-status" role="status" hidden></div>
</form>

{jobs_html}

<div class="sec-head lib-head{"" if songs else " none"}">
  <h2 class="page-title">Library</h2>
  <span class="count page-title">{n_label}</span>
  <h2 class="small app-only">Recently Added</h2>
  {search}
</div>

{empty}
<div class="songs">{song_cards}</div>
<p class="no-match" hidden></p>
</main>

</div>
<script>
  // refresh while jobs run so they show progress, but never over a URL or search being typed, or an upload
  if ({("true" if active_jobs else "false")}) setInterval(() => {{
    const search = document.querySelector('[data-toolbar-search]');
    if (!document.querySelector('.new-form input[type=url]').value && !document.querySelector('.new-form.busy')
        && !(search && search.value)) location.reload();
  }}, 5000);
</script>
<script>
// library search: filter the artwork grid by title as you type. In the app the field sits in
// the toolbar and the toolbar subtitle shows the count.
(() => {{
  const field = document.querySelector('[data-toolbar-search]');
  if (!field) return;
  const cards = [...document.querySelectorAll('.song-card')];
  const none = document.querySelector('.no-match');
  const label = n => n + (n === 1 ? ' song' : ' songs');
  field.addEventListener('input', () => {{
    const words = field.value.toLowerCase().split(/\\s+/).filter(Boolean);
    let shown = 0;
    for (const card of cards) {{
      const hit = words.every(w => card.dataset.title.includes(w));
      card.hidden = !hit;
      shown += hit;
    }}
    none.hidden = shown > 0;
    none.textContent = `No songs match “${{field.value.trim()}}”`;
    const text = words.length ? `${{shown}} of ${{label(cards.length)}}` : label(cards.length);
    const count = document.querySelector('.lib-head .count'), sub = document.querySelector('.cx-bar .cx-subtitle');
    if (count) count.textContent = text;
    if (sub) sub.textContent = text;
  }});
}})();
</script>
<script>
// local files: the picker or a drop sends the file to /upload, which starts the job
(() => {{
  const form = document.querySelector('.new-form');
  const link = new URLSearchParams(location.search).get('url');
  if (link && link.startsWith('https://{pd2027.HOST}/')) form.elements.url.value = link;
  const pick = form.querySelector('input[type=file]');
  const status = form.querySelector('.upload-status');
  async function upload(file) {{
    const profile = form.querySelector('select[name=profile]').value;
    const old = form.querySelector('input[name=old_record]').checked ? '&old_record=1' : '';
    status.hidden = false;
    status.textContent = 'Uploading ' + file.name + '…';
    form.classList.add('busy');
    try {{
      const r = await fetch('/upload?name=' + encodeURIComponent(file.name) + '&profile=' + encodeURIComponent(profile) + old,
                            {{method: 'POST', body: file}});
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || r.statusText);
      location.href = data.job;
    }} catch (e) {{
      status.textContent = 'Upload failed: ' + e.message;
      form.classList.remove('busy');
    }}
  }}
  pick.addEventListener('change', () => {{ if (pick.files[0]) upload(pick.files[0]); }});
  // a file dropped anywhere else would replace the page with the raw file
  addEventListener('dragover', e => e.preventDefault());
  addEventListener('drop', e => e.preventDefault());
  form.addEventListener('dragover', () => form.classList.add('drop'));
  form.addEventListener('dragleave', () => form.classList.remove('drop'));
  form.addEventListener('drop', e => {{
    form.classList.remove('drop');
    const f = e.dataTransfer.files[0];
    if (f) upload(f);
  }});
}})();
</script>
<script>
// Header: a harmonograph ribbon. Threads of layered sines, tapered to points at both ends
// and twisted so neighbours cross into loops; they swell on the beat like a waveform.
// The pointer combs the threads: near it they bend toward it and fan apart, and a click
// sends a ripple out from where you clicked.
(() => {{
  const canvas = document.querySelector('.mast-art');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
  // ruler ink and thread lightness follow the color scheme; the loop reads them every frame
  const darkMq = matchMedia('(prefers-color-scheme: dark)');
  let INK = '22,23,29', LIGHT = [55, 62, 52];
  function scheme() {{
    INK = darkMq.matches ? '236,236,241' : '22,23,29';
    LIGHT = darkMq.matches ? [68, 70, 66] : [55, 62, 52];  // accent thread, plain thread, dot
    if (reduced && W) draw();
  }}
  darkMq.addEventListener('change', scheme);
  const BEAT = 60 / 96, BEAT_PX = 64, TOP = 4, THREADS = 22;
  const ACCENT = new Set([6, 15]);  // two stronger threads carry travelling dots
  // a gentle rainbow across the ribbon: pink, peach, butter, mint, sky, lavender
  const hue = i => (340 + i / (THREADS - 1) * 280) % 360;
  let W = 0, H = 0, dpr = 1;
  // pointer state, eased every frame so the ribbon glides instead of snapping
  const mouse = {{ x: 0.5, y: 0, pull: 0, tx: 0.5, ty: 0, tpull: 0 }};
  let ripple = {{ x: 0.5, at: -10 }};
  canvas.addEventListener('pointermove', e => {{
    const r = canvas.getBoundingClientRect();
    mouse.tx = (e.clientX - r.left) / r.width;
    mouse.ty = Math.max(-1, Math.min(1, ((e.clientY - r.top) / r.height - 0.5) * 2));
    mouse.tpull = 1;
  }});
  canvas.addEventListener('pointerleave', () => {{ mouse.tpull = 0; }});
  canvas.addEventListener('pointerdown', e => {{
    const r = canvas.getBoundingClientRect();
    ripple = {{ x: (e.clientX - r.left) / r.width, at: performance.now() / 1000 }};
  }});

  function resize() {{
    dpr = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
    const r = canvas.getBoundingClientRect();
    W = r.width; H = r.height;
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }}

  function thread(v, u, t) {{
    const taper = Math.pow(Math.sin(Math.PI * u), 0.7);
    const pulse = 0.78 + 0.22 * Math.abs(Math.sin(Math.PI * (u * W / BEAT_PX - t / BEAT)));
    const wave = Math.sin(2 * Math.PI * u * 2.5 + t * 0.55 + v * 2.4) * 0.62
               + Math.sin(2 * Math.PI * u * 7 - t * 0.9 + v * 5.1) * 0.22
               + Math.sin(2 * Math.PI * u * 13 + t * 1.7) * 0.06;
    const twist = Math.cos(2 * Math.PI * u * 1.5 - t * 0.25) * v * 1.4;
    // comb: a soft bump around the pointer that pulls threads toward it and fans them out
    const near = Math.exp(-((u - mouse.x) ** 2) / 0.006) * mouse.pull;
    const comb = near * (mouse.y * 0.9 + v * 1.6);
    // ripple: a ring moving out from the click, fading over about two seconds
    const age = t - ripple.at, dist = Math.abs(u - ripple.x);
    const ring = age > 0 && age < 2 ? Math.exp(-((dist - age * 0.35) ** 2) / 0.002) * (1 - age / 2) : 0;
    return taper * (wave * pulse + twist) * (1 - near * 0.6) + comb + ring * Math.sin(v * 9 + t * 6) * 0.5;
  }}

  function draw(now = 20000) {{
    const t = reduced ? 20 : now / 1000;
    mouse.x += (mouse.tx - mouse.x) * 0.12;
    mouse.y += (mouse.ty - mouse.y) * 0.12;
    mouse.pull += (mouse.tpull - mouse.pull) * 0.06;
    const mid = TOP + (H - TOP) / 2, span = (H - TOP) / 2 - 3;
    ctx.clearRect(0, 0, W, H);

    // ruler: beat ticks drifting left along the bottom, taller on each bar
    const beat = Math.floor(t / BEAT), shift = (t / BEAT - beat) * BEAT_PX;
    ctx.fillStyle = `rgba(${{INK}},0.22)`;
    for (let k = 0, x = -shift; x < W; k++, x += BEAT_PX) {{
      const tall = (beat + k) % 4 === 0;
      ctx.fillRect(Math.round(x), H - (tall ? 6 : 3), 1, tall ? 6 : 3);
    }}

    ctx.lineJoin = 'round';
    for (let i = 0; i < THREADS; i++) {{
      const v = i / (THREADS - 1) - 0.5;
      const accent = ACCENT.has(i), h = hue(i);
      const y = x => mid + thread(v, x / W, t) * span;
      ctx.beginPath();
      for (let x = 0; x <= W; x += 2) x ? ctx.lineTo(x, y(x)) : ctx.moveTo(x, y(x));
      ctx.lineWidth = accent ? 1.4 : 0.9;
      ctx.strokeStyle = `hsla(${{h}},78%,${{accent ? LIGHT[0] : LIGHT[1]}}%,${{accent ? 0.9 : 0.22 + 0.25 * (1 - Math.abs(v) * 2)}})`;
      ctx.stroke();
      if (accent) {{
        const x = ((t * 0.035 + i * 0.37) % 1) * W;
        ctx.fillStyle = `hsl(${{h}},78%,${{LIGHT[2]}}%)`;
        ctx.beginPath();
        ctx.arc(x, y(x), 2.4, 0, Math.PI * 2);
        ctx.fill();
      }}
    }}

    if (!reduced) requestAnimationFrame(draw);
  }}

  scheme();
  resize();
  window.addEventListener('resize', () => {{ resize(); if (reduced) draw(); }});
  draw();
}})();
</script>
</body></html>"""


def _aggregate_samples() -> dict:
    """Walk analysis/*/samples/index.json and collect every sample row into one list.
    Each row gets `song_slug` + a serveable `audio_url` so the browser can preview directly,
    and the `filename` it downloads as."""
    import names  # lazy: pulls in librosa

    rows: list[dict] = []
    saved = marks.load(ROOT / "analysis")
    for idx_path in sorted((ROOT / "analysis").glob("*/samples/index.json")):
        song_slug = idx_path.parent.parent.name
        try:
            data = json.loads(idx_path.read_text())
        except Exception:
            continue
        samples = data.get("samples", [])
        song = names.load_song(ROOT / "analysis", song_slug)
        for e in samples:
            # one malformed row must not 500 the whole list
            if not isinstance(e, dict) or not isinstance(e.get("file"), str):
                continue
            row = dict(e)
            row["song_slug"] = song_slug
            row["audio_url"] = f"/analysis/{song_slug}/samples/{e['file']}"
            row["filename"] = names.library_file(song, e)
            # your edits ride along; the original row is untouched
            mark = saved.get(marks.key(song_slug, e["file"]), {})
            row["star"] = bool(mark.get("star"))
            row["dropped"] = bool(mark.get("drop"))
            row["trim"] = mark.get("trim")
            row["chain"] = mark.get("chain")
            # a trim has its own note (or none); otherwise the note the chop found, if any
            row["note"] = mark.get("note") if mark.get("trim") else e.get("note")
            row["origin"] = e.get("added_by") or "curated"
            row["generation"] = e.get("generation") or 1
            rows.append(row)
    # collect facet values for filter UI
    songs = sorted({r["song_slug"] for r in rows})
    stems = sorted({r.get("stem", "") for r in rows if r.get("stem")})
    modes = sorted({r.get("mode", "") for r in rows if r.get("mode")})
    return {"n": len(rows), "songs": songs, "stems": stems, "modes": modes, "samples": rows}


def render_samples_browser() -> str:
    """Self-contained HTML page: fetches /api/samples on load, renders a filterable table
    with audio previews. All JS is inline so there's no build step. Song titles are
    baked in so rows can show a readable name instead of the folder slug."""
    titles = {s["slug"]: s["title"] for s in list_songs()}
    page = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Samples · Cipher</title>
<style>
  :root {
    color-scheme: light dark;
    --paper:#fcfcfe; --paper-2:#f5f6fa; --paper-3:#eceef5;
    --ink:#16171d; --ink-soft:#545866; --ink-faint:#6e7280;
    --rule:#d9dce6; --rule-soft:#e8eaf1;
    --accent:#6a4fd8; --accent-2:#d6488a; --gold:#f2994a;
    --on-accent:#fff;
    /* same hex as analyze.stem_colors, so stems match the song page */
    --stem-drums:#6c757d; --stem-bass:#8b5cf6; --stem-vocals:#e35d6a; --stem-guitar:#f59e0b; --stem-piano:#10b981; --stem-other:#5b8def;
    /* fonts and push buttons as on the song page */
    --ui:-apple-system, BlinkMacSystemFont, system-ui, 'Helvetica Neue', sans-serif;
    --control-bg:#ffffff; --control-border:rgba(0,0,0,0.14); --control-shadow:0 0.5px 1.5px rgba(0,0,0,0.12);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --paper:#1c1d22; --paper-2:#24252c; --paper-3:#2c2e36;
      --ink:#ececf1; --ink-soft:#b0b3bf; --ink-faint:#8a8e9b;
      --rule:#3a3d48; --rule-soft:#2e3039;
      --accent:#a99bff; --accent-2:#f08ab8; --gold:#ffb86b;
      --on-accent:#16171d;
      --control-bg:#33353e; --control-border:rgba(255,255,255,0.1); --control-shadow:0 0.5px 1.5px rgba(0,0,0,0.45);
    }
  }
  body { font: 13px/1.3 var(--ui); margin: 0; padding: 0 0 64px; background: var(--paper); color: var(--ink); overflow-x:hidden; -webkit-font-smoothing:antialiased; }
  main { padding: 24px 24px 0; }  /* the song page's column padding; the nav bar spans the full width */
  html[data-shell=desktop] main { padding-top: 0; }
  html[data-shell=desktop] .page-title { display:none; }  /* the toolbar already shows the title and count */
  .head { display:flex; align-items:baseline; gap:8px; margin:4px 0 8px; }
  h1 { font-size: 22px; font-weight: 700; letter-spacing:-0.01em; margin: 0; }
  .count { color: var(--ink-faint); font-size: 13px; font-variant-numeric: tabular-nums; }
  button, select { cursor:default; }

  /* filter bar: one quiet row of pop-up buttons; the rest sits behind More Filters */
  .filters { display:flex; flex-wrap:wrap; gap:6px 10px; align-items:center; min-height:40px; padding:0 2px;
    background:var(--paper); box-shadow:0 1px 0 var(--rule-soft); position:sticky; top:var(--cx-bar, 0px); z-index:10; }
  .filters label { display:inline-flex; gap:6px; align-items:center; font-size:12px; color:var(--ink-soft); white-space:nowrap; }
  .filters select, .pop-btn, .more-pop input[type=number], .filters input[type=search] { font:13px var(--ui); height:24px; color:var(--ink); background-color:var(--control-bg);
    border:0.5px solid var(--control-border); border-radius:6px; box-shadow:var(--control-shadow); }
  .filters select { -webkit-appearance:none; appearance:none; padding:0 22px 0 8px; max-width:200px; text-overflow:ellipsis;
    background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 8 12'%3E%3Cpath d='M1.5 4.5 4 2l2.5 2.5M1.5 7.5 4 10l2.5-2.5' fill='none' stroke='%238a8e9b' stroke-width='1.3' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
    background-repeat:no-repeat; background-position:right 6px center; background-size:8px 12px; }
  .pop-btn { padding:0 10px; }
  .pop-btn.on, .pop-btn[aria-pressed=true] { color:var(--accent); border-color:color-mix(in srgb, var(--accent) 50%, var(--rule)); }
  .pop-btn:disabled { opacity:0.5; }
  .more { position:relative; }
  .more-pop { position:absolute; top:calc(100% + 6px); left:0; z-index:20; display:grid; grid-template-columns:max-content auto; gap:8px 12px; align-items:center;
    min-width:240px; padding:12px 14px; background:var(--paper); border:1px solid var(--rule); border-radius:10px; box-shadow:0 10px 30px rgba(0,0,0,0.18); }
  .more-pop[hidden] { display:none; }
  .more-pop label { display:contents; font-size:13px; color:var(--ink); }
  .more-pop .field { display:inline-flex; gap:4px; align-items:center; color:var(--ink-soft); font-size:12px; }
  .more-pop input[type=number] { width:64px; padding:0 4px 0 6px; font-variant-numeric:tabular-nums; }
  .more-pop .check { grid-column:1 / -1; display:flex; gap:6px; align-items:center; font-size:13px; color:var(--ink); }
  .more-pop input[type=checkbox] { accent-color:var(--accent); margin:0; }
  .more-pop .reset { grid-column:1 / -1; justify-self:end; border:0; background:none; padding:0; color:var(--accent); font:12px var(--ui); }
  /* the search box shrinks before it wraps onto its own line */
  .filters .search { margin-left:auto; flex:1 0 110px; max-width:200px; }
  .filters input[type=search] { width:100%; box-sizing:border-box; padding:0 8px 0 24px; border-radius:7px;
    background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12'%3E%3Ccircle cx='5' cy='5' r='3.6' fill='none' stroke='%238a8e9b' stroke-width='1.3'/%3E%3Cpath d='m7.7 7.7 2.8 2.8' stroke='%238a8e9b' stroke-width='1.3' stroke-linecap='round'/%3E%3C/svg%3E");
    background-repeat:no-repeat; background-position:8px center; background-size:12px; }
  .filters select:focus, .filters input:focus, .pop-btn:focus-visible { outline:none; border-color:var(--accent); box-shadow:0 0 0 3px color-mix(in srgb, var(--accent) 35%, transparent); }

  /* table, like a Finder list: no grid lines, alternating row tint, accent selection */
  table { width:100%; border-collapse:separate; border-spacing:0; font-size:13px; margin-top:4px; }
  th, td { text-align:left; padding:0 8px; white-space:nowrap; }
  td { height:24px; }
  th { height:24px; font-size:11px; font-weight:600; color:var(--ink-soft); cursor:default; user-select:none;
    background:color-mix(in srgb, var(--paper) 86%, transparent); -webkit-backdrop-filter:saturate(180%) blur(20px); backdrop-filter:saturate(180%) blur(20px);
    box-shadow:inset 0 -1px 0 var(--rule); position:sticky; top:calc(var(--filters-h, 40px) + var(--cx-bar, 0px)); z-index:5; }
  th[title] { text-decoration:underline dotted color-mix(in srgb, var(--ink-faint) 60%, transparent); text-underline-offset:3px; }
  td.num, th.num { font-variant-numeric:tabular-nums; text-align:right; }
  tbody tr { user-select:none; }
  /* scrolling a row into view keeps it clear of the sticky header and the player and trim bars */
  tbody tr { scroll-margin:calc(var(--filters-h, 40px) + var(--cx-bar, 0px) + 28px) 0 var(--dock); }
  tbody tr:nth-child(even) td { background:color-mix(in srgb, var(--ink) 3.5%, var(--paper)); }
  tbody tr:hover td { background:color-mix(in srgb, var(--ink) 6%, var(--paper)); }
  tbody td:first-child { border-radius:5px 0 0 5px; } tbody td:last-child { border-radius:0 5px 5px 0; }
  tbody tr.sel td { background:var(--accent); color:#fff; }
  tbody tr.sel td.dim, tbody tr.sel .icon-btn { color:rgba(255,255,255,0.85); }
  tbody tr.sel .preview { background:rgba(255,255,255,0.25); color:#fff; box-shadow:none; }
  @media (prefers-color-scheme: dark) {
    /* the browser fallback accent is light in dark mode, so selected text goes dark there */
    html:not([data-shell=desktop]) tbody tr.sel td, html:not([data-shell=desktop]) tbody tr.sel td.dim,
    html:not([data-shell=desktop]) tbody tr.sel .icon-btn, html:not([data-shell=desktop]) tbody tr.sel .preview,
    html:not([data-shell=desktop]) tbody tr.sel .star, html:not([data-shell=desktop]) tbody tr.sel .star.on,
    html:not([data-shell=desktop]) tbody tr.sel .tag, html:not([data-shell=desktop]) tbody tr.sel .rel-chip { color:var(--on-accent); }
  }
  /* the song column takes the slack and ellipsizes, so the table fits and labels don't make rows jump */
  td.song { width:24%; max-width:0; overflow:hidden; text-overflow:ellipsis; font-weight:500; }
  td.song .song-in { display:flex; gap:6px; align-items:baseline; min-width:0; }
  td.song .song-t { min-width:0; overflow:hidden; text-overflow:ellipsis; }
  td.song .rel-label { display:none; min-width:0; overflow:hidden; text-overflow:ellipsis; font-size:11px; font-weight:500; }
  tbody tr.rel-ver .song-t, tbody tr.rel-sim .song-t { display:none; }
  tbody tr.rel-ver .rel-label, tbody tr.rel-sim .rel-label { display:block; }
  .rel-chip { flex:none; padding:0 5px; border:0; border-radius:4px; font:500 10px/14px var(--ui); color:var(--accent); background:color-mix(in srgb, var(--accent) 12%, transparent); }
  .rel-chip:hover { text-decoration:underline; }
  tbody tr.sel .rel-chip { color:#fff; background:rgba(255,255,255,0.22); }
  /* other versions of the selected row: gold; its Similar origin and results: pink */
  tbody tr.rel-ver td, tbody tr.rel-ver:hover td { background:color-mix(in srgb, var(--gold) 15%, var(--paper)); }
  tbody tr.rel-ver td:first-child { box-shadow:inset 3px 0 0 var(--gold); }
  tbody tr.rel-ver .rel-label { color:color-mix(in srgb, var(--gold) 55%, var(--ink)); }
  tbody tr.rel-sim td, tbody tr.rel-sim:hover td { background:color-mix(in srgb, var(--accent-2) 11%, var(--paper)); }
  tbody tr.rel-sim td:first-child { box-shadow:inset 3px 0 0 var(--accent-2); }
  tbody tr.rel-sim .rel-label { color:color-mix(in srgb, var(--accent-2) 60%, var(--ink)); }
  td.dim { color:var(--ink-soft); }
  td.empty { height:64px; text-align:center; color:var(--ink-faint); background:none !important; }
  /* no song has folded duplicates yet: hide the empty Similar column */
  table.no-dups .c-sim { display:none; }
  /* small waveform per row, in the stem color */
  td.wave { padding:0 8px; width:120px; position:relative; }
  td.wave canvas { display:block; width:120px; height:20px; }
  /* hover a row for a play / pause button over its waveform */
  .wave-play { position:absolute; left:50%; top:50%; width:22px; height:22px; margin:-11px 0 0 -11px; padding:0; border:0; border-radius:50%;
    background:var(--ink); color:var(--paper); font-size:9px; line-height:22px; opacity:0; pointer-events:none; transition:opacity .12s; box-shadow:var(--control-shadow); }
  .wave-play::before { content:'▶'; margin-left:1px; }
  .wave-play.playing::before { content:''; display:inline-block; width:8px; height:9px; margin:0; vertical-align:-1px;
    background:linear-gradient(90deg, currentColor 0 3px, transparent 3px 5px, currentColor 5px 8px); }
  tbody tr:hover .wave-play { opacity:1; pointer-events:auto; }
  .wave-play:hover { background:var(--accent); color:var(--on-accent); }
  tbody tr.sel td.wave canvas { background:color-mix(in srgb, var(--paper) 88%, transparent); border-radius:3px; }
  .preview { width:18px; height:18px; padding:0 0 0 1px; border:0; border-radius:50%; background:var(--paper-3); color:var(--ink); font-size:8px; line-height:18px;
    box-shadow:inset 0 0 0 1px var(--rule-soft); vertical-align:middle; }
  .preview:hover { background:color-mix(in srgb, var(--ink) 10%, var(--paper-3)); }
  .preview.playing, tbody tr.sel .preview.playing { background:var(--accent); color:var(--on-accent); box-shadow:none; }
  html[data-shell=desktop] .preview.playing { color:#fff; }
  tbody tr.sel .preview.playing { background:#fff; color:var(--accent); }
  .icon-btn { display:inline-flex; align-items:center; justify-content:center; width:20px; height:20px; padding:0; border:0; border-radius:5px; background:none; color:var(--ink-faint); text-decoration:none; font-size:12px; vertical-align:middle; }
  .icon-btn:hover { background:color-mix(in srgb, var(--ink) 8%, transparent); }
  .preview:focus-visible, .star:focus-visible, .icon-btn:focus-visible, .rel-chip:focus-visible, #note button:focus-visible, .info-pop .link:focus-visible {
    outline:2px solid var(--accent); outline-offset:1px; }
  tbody tr.sel :focus-visible { outline-color:currentColor; }
  .score-bar { display:inline-block; height:5px; background:linear-gradient(90deg, #ffb86b, #8fe3a1); border-radius:3px; vertical-align:middle; margin-right:6px; }
  .dot { display:inline-block; width:8px; height:8px; border-radius:50%; margin-right:6px; vertical-align:0; background:var(--c, var(--ink-faint)); }
  .stem-drums { --c:var(--stem-drums); } .stem-bass { --c:var(--stem-bass); } .stem-vocals { --c:var(--stem-vocals); }
  .stem-guitar { --c:var(--stem-guitar); } .stem-piano { --c:var(--stem-piano); } .stem-other { --c:var(--stem-other); }

  /* player: a translucent bar across the bottom of the window */
  #playerbar { position:fixed; left:0; right:0; bottom:0; z-index:30; display:flex; gap:12px; align-items:center; height:52px; padding:0 16px;
    background:color-mix(in srgb, var(--paper-2) 78%, transparent); -webkit-backdrop-filter:saturate(180%) blur(24px); backdrop-filter:saturate(180%) blur(24px);
    border-top:1px solid var(--rule); color:var(--ink); }
  html[data-shell=desktop] body #playerbar { left:var(--cx-side, 0px); }
  #playerbar audio { width:min(520px,70vw); height:32px; }
  #now { overflow:hidden; white-space:nowrap; text-overflow:ellipsis; flex:1; font-weight:500; }
  #now.idle { color:var(--ink-faint); font-weight:400; }
  .star { width:18px; height:18px; padding:0; margin-left:4px; border:0; border-radius:50%; background:none; color:var(--ink-faint); font-size:13px; line-height:18px; vertical-align:middle; }
  .star:hover { background:color-mix(in srgb, var(--ink) 8%, transparent); }
  .star.on { color:var(--gold); }
  tbody tr.sel .star { color:rgba(255,255,255,0.85); }
  tbody tr.sel .star.on { color:#ffd27a; }
  .tag { display:inline-block; margin-right:5px; padding:0 4px; border-radius:4px; font-size:10px; line-height:14px; color:var(--accent); background:color-mix(in srgb, var(--accent) 12%, transparent); }
  /* which cut of the song a row is from (v1, v2), when the song has been cut more than once */
  .tag.gen { margin:0 0 0 5px; color:var(--ink-soft); background:color-mix(in srgb, var(--ink) 8%, transparent); }
  tbody tr.sel .tag { color:#fff; background:rgba(255,255,255,0.22); }
  .drop { font-size:11px; margin-left:0; }
  /* message above the player and trim bars, with an optional Undo */
  #note { position:fixed; left:50%; bottom:calc(var(--dock) + 12px); transform:translateX(-50%); z-index:40; display:flex; gap:12px; align-items:center; padding:7px 14px; border-radius:9px;
    max-width:calc(100vw - 24px); box-sizing:border-box; background:color-mix(in srgb, var(--ink) 90%, transparent); color:var(--paper); box-shadow:0 8px 30px rgba(0,0,0,0.25); font-size:13px; white-space:nowrap; transition:opacity .25s; }
  #note[hidden] { display:flex; opacity:0; pointer-events:none; }
  #note button { border:0; padding:0; background:none; color:inherit; font:600 13px var(--ui); text-decoration:underline; text-underline-offset:2px; }

  /* trim bar (assets/trim-bar.js): the stem around the selected sample, with drag handles for its edges.
     --dock is how much of the window bottom the player (and trim) bars cover */
  body { --dock:52px; }
  body.trim-on { --dock:128px; padding-bottom:calc(var(--dock) + 12px); }
  #trimbar { position:fixed; left:0; right:0; bottom:52px; z-index:30; height:76px; padding:8px 16px;
    background:color-mix(in srgb, var(--paper-2) 78%, transparent); -webkit-backdrop-filter:saturate(180%) blur(24px); backdrop-filter:saturate(180%) blur(24px);
    border-top:1px solid var(--rule); }
  html[data-shell=desktop] body #trimbar { left:var(--cx-side, 0px); }
  #trimbar[hidden] { display:none; }

  .info-pop { position:fixed; z-index:50; max-width:min(460px, calc(100vw - 16px)); box-sizing:border-box; max-height:60vh; overflow:auto; background:var(--paper); color:var(--ink); border:1px solid var(--rule); border-radius:10px; padding:10px 12px;
    box-shadow:0 10px 30px rgba(0,0,0,0.22); font:11px/1.4 ui-monospace, Menlo, monospace; white-space:pre-wrap; }
  .info-pop h4 { margin:0 0 4px; font:600 12px/1.2 var(--ui); color:var(--ink); }
  .info-pop .kv { display:grid; grid-template-columns:max-content 1fr; gap:2px 10px; }
  .info-pop .kv b { font-weight:500; color:var(--ink-soft); }
  .info-pop .kv span { color:var(--ink); word-break:break-word; }
  .info-pop .raw { font-size:10px; color:var(--ink-soft); }
  .info-pop .link { grid-column:1 / -1; justify-self:start; padding:0; border:0; background:none; color:var(--accent); font:inherit; text-align:left; text-decoration:none; }
  .info-pop .link:hover { text-decoration:underline; }
  .info-pop button.link:disabled { color:var(--ink-faint); text-decoration:none; }

  /* the list: analytic columns fold away as it narrows; below 720 px each row stacks into two lines */
  .list { container:list / inline-size; }
  @container list (max-width:1199px) { .c-sec, .c-nov, .c-sim { display:none; } }
  @container list (max-width:1079px) { .c-att, .c-tail { display:none; } }
  @container list (max-width:979px) { .c-score { display:none; } }
  @container list (max-width:879px) { .c-wave { display:none; } }
  @container list (max-width:719px) {
    #t, #tb { display:block; }
    #t thead { display:none; }
    #tb td { display:block; height:auto; padding:0; background:none; }
    #tb .c-wave, #tb .c-score, #tb .c-sec, #tb .c-att, #tb .c-tail, #tb .c-nov, #tb .c-sim { display:none; }
    /* first line: song, star, drop; then stem, type, length, BPM, key and the links, wrapping as needed. Play sits at the left */
    #tb tr[data-i] { position:relative; display:flex; flex-wrap:wrap; align-items:center; gap:0 10px; min-height:56px; padding:4px 4px 4px 54px; border-radius:6px; }
    #tb tr:nth-child(even) { background:color-mix(in srgb, var(--ink) 3.5%, var(--paper)); }
    #tb tr.rel-ver { background:color-mix(in srgb, var(--gold) 15%, var(--paper)); box-shadow:inset 3px 0 0 var(--gold); }
    #tb tr.rel-sim { background:color-mix(in srgb, var(--accent-2) 11%, var(--paper)); box-shadow:inset 3px 0 0 var(--accent-2); }
    #tb tr.sel { background:var(--accent); }
    #tb td.c-ctl { display:contents; }
    #tb td.c-ctl::after { content:''; order:3; flex-basis:100%; }
    #tb .preview { position:absolute; left:8px; top:50%; width:36px; height:36px; margin-top:-18px; line-height:36px; font-size:11px; }
    #tb td.song { order:1; flex:1 1 0; width:auto; max-width:none; min-width:0; font-size:14px; }
    #tb .star { order:2; width:32px; height:32px; margin:0; font-size:17px; line-height:32px; }
    #tb .drop { font-size:13px; }
    #tb td.c-stem, #tb td.c-type, #tb td.c-len, #tb td.c-bpm, #tb td.c-key { order:4; font-size:12px; line-height:24px; }
    #tb td.c-len .tag { display:none; }
    #tb td.c-bpm:not(:empty)::after { content:' BPM'; }
    #tb td.c-act { order:5; margin-left:auto; display:flex; }
    #tb .icon-btn { width:28px; height:28px; font-size:14px; }
    #tb td.empty { padding:24px 0; }
  }
  @media (max-width: 700px) {
    main { padding:10px 8px 0; }
    /* two filters a line, then the buttons, then the search */
    .filters { position:static; gap:8px; padding:8px 0; }
    .filters label { flex:1 1 40%; min-width:0; }
    .filters label:first-child { flex-basis:100%; }
    .filters select { flex:1; min-width:0; max-width:none; }
    .filters select, .filters .pop-btn, .filters input[type=search] { height:32px; }
    .filters > .pop-btn, .filters .more { flex:1 1 auto; }
    .filters .more .pop-btn { width:100%; }
    .more-pop { left:auto; right:0; }
    .filters .search { margin-left:0; flex:1 1 100%; max-width:none; }
    #note { white-space:normal; }
    #playerbar { gap:8px; padding:0 8px; }
    #playerbar audio { width:60vw; }
    /* the trim bar stacks its controls under the wave here (see trim-bar.js) */
    body.trim-on { --dock:164px; }
    #trimbar { height:112px; padding:6px 8px; }
  }
</style></head>
<body>
<main>
<div class="head page-title"><h1>Samples</h1><span class="count" id="count"></span></div>
<div class="filters">
  <label>Song <select id="f-song"><option value="">All Songs</option></select></label>
  <label>Stem <select id="f-stem"><option value="">All Stems</option></select></label>
  <label>Type <select id="f-mode"><option value="">All Types</option></select></label>
  <label>Found <select id="f-origin"><option value="">Any Way</option><option value="curated">First cut</option><option value="more">More</option><option value="like">Similar</option><option value="dig">Dug</option></select></label>
  <label>Sort <select id="f-sort">
    <option value="score">Score</option>
    <option value="transient_quality">Attack</option>
    <option value="tail_quality">Tail</option>
    <option value="novelty">Novelty</option>
    <option value="loudness">Loudness</option>
    <option value="dur_sec">Length</option>
    <option value="bpm">BPM</option>
  </select></label>
  <button type="button" class="pop-btn" id="f-star" aria-pressed="false" title="Show only starred samples">★ Starred</button>
  <button type="button" class="pop-btn" id="f-drop" aria-pressed="false" title="Show only dropped samples">Dropped</button>
  <button type="button" class="pop-btn" id="dig" title="Cut a new beat-aligned sample from a stem nobody has sampled yet (D)">Dig</button>
  <div class="more">
    <button type="button" class="pop-btn" id="more-btn" aria-haspopup="true" aria-expanded="false" aria-controls="more-pop">More Filters</button>
    <div class="more-pop" id="more-pop" hidden>
      <label for="f-score">Minimum score</label><span class="field"><input id="f-score" type="number" step="0.05" min="0" max="1" value="0"> of 1</span>
      <label for="f-maxlen">Longest length</label><span class="field"><input id="f-maxlen" type="number" step="0.5" min="0" value="" placeholder="Any"> seconds</span>
      <span class="check"><input id="f-downbeats" type="checkbox"> <label for="f-downbeats">Has a downbeat</label></span>
      <span class="check"><input id="f-latest" type="checkbox"> <label for="f-latest" title="Hide the older versions of samples that were cut again">Latest version only</label></span>
      <button type="button" class="reset" id="f-reset">Reset</button>
    </div>
  </div>
  <label class="search"><input id="f-q" type="search" data-toolbar-search data-shortcut="filter" placeholder="Search" aria-label="Search samples"></label>
</div>
<div class="list"><table id="t">
  <thead><tr>
    <th scope="col" class="c-ctl" aria-label="Play, star and drop"></th>
    <th scope="col">Song</th>
    <th scope="col" class="c-stem">Stem</th>
    <th scope="col" class="c-wave" aria-label="Waveform"></th>
    <th scope="col" class="c-type">Type</th>
    <th scope="col" class="num c-score" title="Overall quality, from 0 to 1.">Score</th>
    <th scope="col" class="num c-len">Length</th>
    <th scope="col" class="num c-bpm">BPM</th>
    <th scope="col" class="c-key">Key</th>
    <th scope="col" class="c-sec">Section</th>
    <th scope="col" class="num c-att" title="How sharp and clean the start is, from 0 to 1.">Attack</th>
    <th scope="col" class="num c-tail" title="How cleanly the sound fades out, from 0 to 1.">Tail</th>
    <th scope="col" class="num c-nov" title="How unlike the rest of this stem it sounds, from 0 to 1.">Novelty</th>
    <th scope="col" class="num c-sim" title="Near-identical takes folded into this one.">Similar</th>
    <th scope="col" class="c-act" aria-label="Open, download and details"></th>
  </tr></thead>
  <tbody id="tb"></tbody>
</table></div>
<div id="info-pop" class="info-pop" style="display:none"></div>
</main>
<div id="trimbar" hidden></div>
<footer id="playerbar"><span id="now" class="idle">Choose a sample</span><audio id="player" controls preload="none"></audio></footer>
<div id="note" role="status" hidden></div>
<script src="/assets/trim-bar.js"></script>
<script>
// the filters wrap onto more lines on narrow windows; keep the sticky table header just below them
new ResizeObserver(([e]) => document.body.style.setProperty('--filters-h', e.target.offsetHeight + 'px'))
  .observe(document.querySelector('.filters'));
const TITLES = __TITLES__;
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'})[c]);
const songTitle = slug => TITLES[slug] || slug;
const TYPES = { oneshot: 'One-shot', loop: 'Loop', phrase: 'Phrase', vocal_phrase: 'Vocal phrase' };
const ORIGINS = { curated: 'First cut', more: 'More', whole: 'More', like: 'Similar', dig: 'Dug' };
const human = v => { const s = String(v || '').replace(/_/g, ' '); return s.charAt(0).toUpperCase() + s.slice(1); };
const typeName = v => TYPES[v] || human(v);
const shortName = f => String(f || '').split('/').pop().replace('.wav', '');
// length after the saved trim
const lenOf = r => r.trim ? r.trim.end - r.trim.start : r.dur_sec;
// "2 bars", or beats for dug phrases with odd lengths
const lenLabel = r => r.bars ? r.bars + (r.bars == 1 ? ' bar' : ' bars') : r.beats ? r.beats + (r.beats == 1 ? ' beat' : ' beats') : '';
// a hit or stab with a steady pitch shows its note; everything else just its type
const typeCell = r => r.note ? (r.mode === 'oneshot' ? typeName(r.mode) : 'Stab') + ' · ' + r.note.note
  : typeName(r.mode) + (lenLabel(r) ? ' · ' + lenLabel(r) : '');
const rowKey = r => r.song_slug + '|' + r.file;
const $ = id => document.getElementById(id);
let DATA = null, SEL = null;
async function getSamples() {
  const r = await fetch('/api/samples');
  if (!r.ok) throw new Error(r.statusText);
  return r.json();
}
async function load() {
  DATA = await getSamples();
  DATA.samples.forEach((s, i) => s._i = i);  // stable index for selection and the info popover
  lineage();
  addOptions(DATA);
  $('t').classList.toggle('no-dups', !DATA.samples.some(s => s.dup_cluster_size));
  refresh();
  openFromUrl();
}
// /samples?song=<slug>&file=<file>: filter to the song, then select the file and open its trim bar
function openFromUrl() {
  const q = new URLSearchParams(location.search), song = q.get('song'), file = q.get('file');
  if (song && [...$('f-song').options].some(o => o.value === song)) { $('f-song').value = song; refresh(); }
  const r = file && DATA.samples.find(s => s.file === file && (!song || s.song_slug === song));
  if (!r) return;
  reveal(r);
  const tr = rowEl(r._i);
  select(tr);
  if (tr) tr.scrollIntoView({ block: 'center' });
}
// fetch again after a dig; new rows go on the end so indexes (selection, playback, cached audio) stay valid
async function reload() {
  const fresh = await getSamples(), have = new Set(DATA.samples.map(rowKey));
  fresh.samples.forEach(s => { if (!have.has(rowKey(s))) { s._i = DATA.samples.length; DATA.samples.push(s); } });
  lineage();
  addOptions(fresh);
}
// versions and Similar families (see lineage.py). A newer version names the older one in
// `recut_of`; a Similar result names the sample its search started from in `like_of`.
// MULTI: songs cut more than once (their rows show v1, v2); NEWER: rows that have a newer version.
let MULTI = new Set(), NEWER = new Set(), BYKEY = new Map();
function lineage() {
  const gens = new Map();
  DATA.samples.forEach(r => gens.set(r.song_slug, (gens.get(r.song_slug) || new Set()).add(r.generation || 1)));
  MULTI = new Set([...gens].filter(([, g]) => g.size > 1).map(([song]) => song));
  NEWER = new Set(DATA.samples.filter(r => r.recut_of).map(r => r.song_slug + '|' + r.recut_of));
  BYKEY = new Map(DATA.samples.map(r => [rowKey(r), r]));
}
// rows related to row i: 'ver' (another version, any number of cuts away), 'origin' (where its
// Similar search started) or 'result' (a Similar result started from it)
function relatedOf(i) {
  const s = DATA.samples[i], song = DATA.samples.filter(r => r.song_slug === s.song_slug), out = new Map(), queue = [s];
  while (queue.length) {
    const f = queue.shift();
    song.forEach(o => {
      if (o === s || out.has(o._i) || !(o.file === f.recut_of || (o.recut_of && o.recut_of === f.file))) return;
      out.set(o._i, 'ver');
      queue.push(o);
    });
  }
  song.forEach(o => {
    if (o === s || out.has(o._i)) return;
    if (s.like_of && o.file === s.like_of) out.set(o._i, 'origin');
    else if (o.like_of && o.like_of === s.file) out.set(o._i, 'result');
  });
  return out;
}
const clock = t => Math.floor(t / 60) + ':' + String(Math.floor(t % 60)).padStart(2, '0');
// trim edges, live from the trim bar while it shows the row
const edgesOf = r => TB.edges(r);
// how row j differs from row i: "starts 12 ms earlier · 0.3 s shorter", trims included
function diffOf(i, j) {
  const ri = DATA.samples[i], rj = DATA.samples[j], ei = edgesOf(ri), ej = edgesOf(rj), parts = [];
  const ds = ((rj.start_sec || 0) + ej.a) - ((ri.start_sec || 0) + ei.a), dl = (ej.b - ej.a) - (ei.b - ei.a);
  const at = Math.abs(ds), len = Math.abs(dl);
  if (at >= 0.001) parts.push('starts ' + (at < 1 ? Math.round(at * 1000) + ' ms' : +at.toFixed(2) + ' s') + (ds < 0 ? ' earlier' : ' later'));
  if (len >= 0.01) parts.push(+len.toFixed(2) + ' s ' + (dl < 0 ? 'shorter' : 'longer'));
  return parts.join(' · ') || 'same cut';
}
function relLabel(i, j, kind) {
  if (kind === 'origin') return 'similar search started here';
  const ri = DATA.samples[i], rj = DATA.samples[j];
  if (kind === 'result') {
    const d = (rj.start_sec || 0) - (ri.start_sec || 0);
    return 'similar to the selected one · ' + (d < 0 ? '-' : '+') + clock(Math.abs(d)) + ' in the song';
  }
  const gi = ri.generation || 1, gj = rj.generation || 1;
  return (gj < gi ? 'older version' : gj > gi ? 'newer version' : 'other version') + ' · ' + diffOf(i, j);
}
// light up the selected (or playing) row's relatives and give it a chip that steps through them
let PLAY_I = null, REL = [], REL_NEXT = 0, REL_OF = null;
function paintRel() {
  const tb = $('tb'), i = SEL !== null ? SEL : PLAY_I;
  tb.querySelectorAll('tr.rel-ver, tr.rel-sim').forEach(tr => tr.classList.remove('rel-ver', 'rel-sim'));
  tb.querySelectorAll('.rel-label').forEach(el => { if (el.firstChild) { el.textContent = ''; el.removeAttribute('title'); } });
  tb.querySelectorAll('.rel-chip:not([hidden])').forEach(b => { b.hidden = true; });
  if (i !== REL_OF) { REL_OF = i; REL_NEXT = 0; }
  const rel = i !== null && rowEl(i) ? [...relatedOf(i)].filter(([j]) => rowEl(j)) : [];
  const order = [...tb.querySelectorAll('tr[data-i]')].map(tr => Number(tr.dataset.i));
  REL = rel.map(([j]) => j).sort((a, b) => order.indexOf(a) - order.indexOf(b));
  if (!rel.length) return;
  rel.forEach(([j, kind]) => {
    const tr = rowEl(j), label = tr.querySelector('.rel-label');
    tr.classList.add(kind === 'ver' ? 'rel-ver' : 'rel-sim');
    label.textContent = label.title = relLabel(i, j, kind);
  });
  const nv = rel.filter(([, k]) => k === 'ver').length, ns = rel.length - nv;
  const chip = rowEl(i).querySelector('.rel-chip');
  chip.textContent = [nv ? (nv + 1) + ' versions' : '', ns ? ns + ' similar' : ''].filter(Boolean).join(' · ');
  chip.hidden = false;
}
// each click on the chip brings the next related row into view
function relGo() {
  if (!REL.length) return;
  const tr = rowEl(REL[REL_NEXT++ % REL.length]);
  tr.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  tr.animate([{ opacity: 0.35 }, { opacity: 1 }], 700);
}
// add the songs, stems and types the filter menus don't have yet
function addOptions(src) {
  const label = { song: songTitle, stem: human, mode: typeName };
  ['song','stem','mode'].forEach(k => {
    const sel = $('f-'+k), have = new Set([...sel.options].map(o => o.value));
    const vals = (src[k+'s']||[]).filter(v => !have.has(v));
    if (k === 'song') vals.sort((a, b) => songTitle(a).localeCompare(songTitle(b)));
    vals.forEach(v => sel.add(new Option(label[k](v), v)));
    DATA[k+'s'] = [...new Set([...(DATA[k+'s']||[]), ...vals])];
  });
}
function num(v, d=2) { return (v==null||isNaN(v)) ? '' : Number(v).toFixed(d); }
const plural = n => n === 1 ? '1 sample' : `${n} samples`;
function setCount(shown, total, dropped) {
  const all = dropped ? `${total} dropped` : plural(total);
  const text = shown === total ? all : `${shown} of ${all}`;
  $('count').textContent = text;
  const sub = document.querySelector('.cx-bar .cx-subtitle');
  if (sub) sub.textContent = text;
}
function extraFilters() {
  const n = (parseFloat($('f-score').value) > 0) + ($('f-maxlen').value !== '') + $('f-downbeats').checked + $('f-latest').checked;
  $('more-btn').textContent = n ? `More Filters (${n})` : 'More Filters';
  $('more-btn').classList.toggle('on', n > 0);
}
// the filter values, read once per refresh
function filterState() {
  return {
    song: $('f-song').value, stem: $('f-stem').value, mode: $('f-mode').value, origin: $('f-origin').value,
    starred: $('f-star').getAttribute('aria-pressed') === 'true',
    dropped: $('f-drop').getAttribute('aria-pressed') === 'true',
    minS: parseFloat($('f-score').value) || 0, maxL: parseFloat($('f-maxlen').value),
    db: $('f-downbeats').checked, latest: $('f-latest').checked, q: $('f-q').value.trim().toLowerCase(),
  };
}
// each filter: does row r pass it, and how to turn it off
const FILTERS = [
  [(r, f) => !f.song || r.song_slug === f.song, () => { $('f-song').value = ''; }],
  [(r, f) => !f.stem || r.stem === f.stem, () => { $('f-stem').value = ''; }],
  [(r, f) => !f.mode || r.mode === f.mode, () => { $('f-mode').value = ''; }],
  [(r, f) => !f.starred || r.star, () => $('f-star').setAttribute('aria-pressed', 'false')],
  [(r, f) => !!r.dropped === f.dropped, () => $('f-drop').setAttribute('aria-pressed', 'false')],
  [(r, f) => !f.origin || (f.origin === 'more' ? ['more', 'whole'].includes(r.origin) : r.origin === f.origin), () => { $('f-origin').value = ''; }],
  [(r, f) => (r.score||0) >= f.minS, () => { $('f-score').value = '0'; }],
  [(r, f) => isNaN(f.maxL) || (lenOf(r)||0) <= f.maxL, () => { $('f-maxlen').value = ''; }],
  [(r, f) => !f.db || !!(r.downbeats_in_sample && r.downbeats_in_sample.length), () => { $('f-downbeats').checked = false; }],
  [(r, f) => !f.latest || !NEWER.has(rowKey(r)), () => { $('f-latest').checked = false; }],
  [(r, f) => !f.q || [songTitle(r.song_slug), r.stem, typeName(r.mode), r.key, r.section].join(' ').toLowerCase().includes(f.q), () => { $('f-q').value = ''; }],
];
// turn off just the filters that would hide row r
function reveal(r) {
  const f = filterState();
  FILTERS.forEach(([ok, off]) => { if (!ok(r, f)) off(); });
  refresh();
}
function refresh() {
  const f = filterState(), sortK = $('f-sort').value;
  extraFilters();
  // dropped rows only show in the Dropped view, and count apart from the rest
  const pool = DATA.samples.filter(r => !!r.dropped === f.dropped);
  const rows = pool.filter(r => FILTERS.every(([ok]) => ok(r, f)));
  const val = r => sortK === 'dur_sec' ? lenOf(r) : r[sortK];
  rows.sort((a,b) => (val(b)||0) - (val(a)||0));
  setCount(rows.length, pool.length, f.dropped);
  const tb = $('tb');
  if (!rows.length) {
    const why = f.dropped && !pool.length ? 'Nothing dropped yet.' : DATA.samples.length ? 'No samples match these filters.' : 'No samples yet. Analyze a song from the library first.';
    tb.innerHTML = `<tr><td class="empty" colspan="15">${why}</td></tr>`;
    return;
  }
  tb.innerHTML = rows.map(rowHtml).join('');
  watchWaves();
  paintRel();
}
function rowHtml(r) {
  const widthScore = Math.max(2, Math.round((r.score||0) * 40));
  const title = esc(songTitle(r.song_slug)), stemName = esc(human(r.stem)), name = `${title} ${stemName}`, on = isPlaying(r._i);
  const trimmed = r.trim ? `<span class="tag" title="Trimmed. The original is ${num(r.dur_sec)} s.">trimmed</span>` : '';
  return `<tr data-i="${r._i}"${SEL === r._i ? ' class="sel" aria-current="true"' : ''}>
    <td class="c-ctl"><button type="button" class="preview${on ? ' playing' : ''}" data-play="${r._i}" aria-pressed="${on}" aria-label="Play ${name}">▶</button><button type="button" class="star${r.star ? ' on' : ''}" data-star="${r._i}" aria-pressed="${!!r.star}" title="Star (S)" aria-label="Star ${name}">${r.star ? '★' : '☆'}</button><button type="button" class="star drop" data-drop="${r._i}" title="${r.dropped ? 'Restore (X)' : 'Drop (X)'}" aria-label="${r.dropped ? 'Restore' : 'Drop'} ${name}">${r.dropped ? '↺' : '✕'}</button></td>
    <td class="song" title="${title}"><span class="song-in"><span class="song-t">${title}</span><span class="rel-label"></span><button type="button" class="rel-chip" title="Show them" hidden></button></span></td>
    <td class="c-stem stem-${esc(r.stem||'')}"><i class="dot"></i>${stemName}</td>
    <td class="c-wave wave"><canvas data-wave="${r._i}" aria-hidden="true"></canvas><button type="button" class="wave-play${on ? ' playing' : ''}" data-play="${r._i}" tabindex="-1" aria-hidden="true"></button></td>
    <td class="c-type dim">${esc(typeCell(r))}${MULTI.has(r.song_slug) ? `<span class="tag gen" title="Which cut of this song it comes from">v${r.generation || 1}</span>` : ''}</td>
    <td class="num c-score"><span class="score-bar" style="width:${widthScore}px"></span>${num(r.score)}</td>
    <td class="num c-len">${trimmed}${num(lenOf(r))} s</td>
    <td class="num c-bpm">${num(r.bpm,0)}</td>
    <td class="c-key">${esc(r.key||'')}</td>
    <td class="c-sec dim">${esc(r.section||'')}</td>
    <td class="num c-att">${num(r.transient_quality)}</td>
    <td class="num c-tail">${num(r.tail_quality)}</td>
    <td class="num c-nov">${num(r.novelty)}</td>
    <td class="num c-sim">${r.dup_cluster_size||''}</td>
    <td class="c-act"><a class="icon-btn" href="${esc(songLink(r))}" title="Open in song" aria-label="Open ${name} in its song">↗</a><a class="icon-btn" href="${esc(r.audio_url)}" download="${esc(r.filename)}" title="Download" aria-label="Download ${name}">⬇</a><button type="button" class="icon-btn" data-info="${r._i}" title="Details" aria-label="Details for ${name}" aria-haspopup="dialog">ⓘ</button></td>
  </tr>`;
}
const rowEl = i => $('tb').querySelector(`tr[data-i="${i}"]`);
function updateRow(i) { const tr = rowEl(i); if (tr) { tr.outerHTML = rowHtml(DATA.samples[i]); watchWaves(); paintRel(); } }
// the song page, scrolled to this sample's card
const songLink = r => `/analysis/${encodeURIComponent(r.song_slug)}/report.html#sample=${encodeURIComponent(r.file)}`;

// row waveforms: decode each sample once when its row nears the viewport, draw peaks in the stem color
const PEAKS = new Map(), STEM_RGB = {};
let waveQ = [], waveBusy = 0;
const waveIO = new IntersectionObserver(entries => entries.forEach(e => {
  if (!e.isIntersecting) return;
  waveIO.unobserve(e.target);
  const i = Number(e.target.dataset.wave);
  if (PEAKS.has(i)) drawWave(i); else { waveQ.push(i); pumpWaves(); }
}), { rootMargin: '400px 0px' });
function watchWaves() { $('tb').querySelectorAll('canvas[data-wave]').forEach(c => { const i = Number(c.dataset.wave); if (PEAKS.get(i)) drawWave(i); else waveIO.observe(c); }); }
// a few decodes at a time, so a fast scroll doesn't flood the server
function pumpWaves() {
  while (waveBusy < 4 && waveQ.length) {
    const i = waveQ.shift();
    if (PEAKS.has(i)) continue;
    PEAKS.set(i, null);
    waveBusy++;
    loadPeaks(DATA.samples[i]).then(p => { PEAKS.set(i, p); drawWave(i); })
      .catch(() => PEAKS.delete(i)).finally(() => { waveBusy--; pumpWaves(); });
  }
}
async function loadPeaks(r) {
  const buf = await (await fetch(r.audio_url)).arrayBuffer();
  const ch = (await new OfflineAudioContext(1, 1, 44100).decodeAudioData(buf)).getChannelData(0);
  const n = 120, step = Math.max(1, Math.floor(ch.length / n)), p = new Float32Array(n);
  let top = 1e-6;
  for (let k = 0; k < n; k++) {
    let m = 0;
    for (let j = k * step, e = Math.min(ch.length, j + step); j < e; j++) m = Math.max(m, Math.abs(ch[j]));
    p[k] = m; top = Math.max(top, m);
  }
  return p.map(v => v / top);
}
function stemColor(stem) {
  const key = stem || 'other';
  if (!STEM_RGB[key]) { const p = document.createElement('i'); p.className = 'stem-' + key; p.style.color = 'var(--c, var(--stem-other))'; document.body.append(p); STEM_RGB[key] = getComputedStyle(p).color; p.remove(); }
  return STEM_RGB[key];
}
// bars like the song page's sample cards; dim outside the trim, solid up to the play position
function drawWave(i) {
  const cv = $('tb').querySelector(`canvas[data-wave="${i}"]`), p = PEAKS.get(i);
  if (!cv) return;
  const w = cv.clientWidth, h = cv.clientHeight, dpr = devicePixelRatio || 1;
  if (!w || !h) return;
  if (cv.width !== Math.round(w * dpr)) { cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr); }
  const g = cv.getContext('2d'), r = DATA.samples[i], color = stemColor(r.stem);
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, w, h);
  g.fillStyle = color;
  if (!p) { g.globalAlpha = 0.35; g.fillRect(0, h / 2, w, 1); g.globalAlpha = 1; return; }
  // live edges from the trim bar while dragging, else the saved trim
  const e = edgesOf(r), d = r.dur_sec || 1, a = e.a / d, b = e.b / d;
  const pos = playPos(i), played = pos == null ? -1 : pos / d;
  const dark = matchMedia('(prefers-color-scheme: dark)').matches, bars = Math.floor(w / 3);
  for (let k = 0; k < bars; k++) {
    const f = k / bars, bh = Math.max(1, p[Math.floor(f * p.length)] * (h - 2));
    g.globalAlpha = f < a || f >= b ? 0.18 : played >= 0 && f < played ? 1 : dark ? 0.66 : 0.5;
    g.fillRect(k * 3, (h - bh) / 2, 2, bh);
  }
  g.globalAlpha = 1;
}
// called by the player once per frame while a row plays, and when it stops
let WAVE_PLAYING = null;
function onPlayFrame(i) {
  if (WAVE_PLAYING !== null && WAVE_PLAYING !== i) { const was = WAVE_PLAYING; WAVE_PLAYING = null; drawWave(was); }
  WAVE_PLAYING = i;
  drawWave(i);
}
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => { for (const k in STEM_RGB) delete STEM_RGB[k]; PEAKS.forEach((_, i) => drawWave(i)); });

// stars, drops and trims live in the library's marks file
async function postMark(r, change) {
  const res = await fetch('/api/marks', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ song: r.song_slug, file: r.file, ...change }) });
  const out = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(out.error || res.statusText);
  return out;
}
function paintStar(i) {
  const b = $('tb').querySelector(`button[data-star="${i}"]`), on = !!DATA.samples[i].star;
  if (!b) return;
  b.classList.toggle('on', on); b.setAttribute('aria-pressed', String(on)); b.textContent = on ? '★' : '☆';
}
async function toggleStar(i) {
  const r = DATA.samples[i], want = !r.star;
  r.star = want; paintStar(i);
  try { r.star = (await postMark(r, { star: want })).star; } catch (e) { r.star = !want; }
  paintStar(i);
}

// short message above the players, with an optional Undo
let noteT = 0;
function note(text, undo) {
  const n = $('note');
  n.textContent = text;
  if (undo) {
    const b = document.createElement('button');
    b.type = 'button'; b.textContent = 'Undo';
    b.addEventListener('click', () => { n.hidden = true; undo(); });
    n.append(b);
  }
  n.hidden = false;
  clearTimeout(noteT);
  noteT = setTimeout(() => { n.hidden = true; }, undo ? 6000 : 2600);
}
const audioOn = () => !!TB.playing() || !player.paused;

// X drops a row (or restores it in the Dropped view); the next row takes its place,
// and keeps playing if something was playing, so X works as "skip this forever"
async function drop(i) {
  const r = DATA.samples[i], want = !r.dropped, tr = rowEl(i);
  if (!tr) return;
  const wasSel = SEL === i, wasOn = audioOn();
  const sib = tr.nextElementSibling || tr.previousElementSibling;
  const next = sib && sib.dataset.i !== undefined ? Number(sib.dataset.i) : null;
  if (isPlaying(i)) stopAll();
  r.dropped = want;
  if (wasSel) SEL = next;
  refresh();
  if (wasSel) {
    select(next === null ? null : rowEl(next));
    if (wasOn && next !== null) play(next);
  }
  try { r.dropped = (await postMark(r, { drop: want })).dropped; }
  catch (e) { r.dropped = !want; refresh(); note(`Not saved: ${e.message}`); return; }
  note(want ? 'Dropped' : 'Restored', () => undoDrop(i, want));
}
async function undoDrop(i, was) {
  const r = DATA.samples[i];
  try { r.dropped = (await postMark(r, { drop: !was })).dropped; }
  catch (e) { note(`Not saved: ${e.message}`); return; }
  const on = audioOn();
  SEL = i;
  refresh();
  const tr = rowEl(i);
  select(tr);
  if (tr && on) play(i);
}

// D digs: cut a random, never-sampled, beat-aligned window from a stem, then play it
let DIGGING = false;
const shuffled = a => a.map(v => [Math.random(), v]).sort((x, y) => x[0] - y[0]).map(p => p[1]);
function digBusy(on) {
  const b = $('dig');
  DIGGING = on; b.disabled = on; b.setAttribute('aria-busy', String(on));
  b.textContent = on ? 'Digging…' : 'Dig';
}
async function dig() {
  if (DIGGING || !DATA) return;
  TB.resume();  // inside the key press or click, so sound is allowed later
  const stem = $('f-stem').value, cur = SEL === null ? null : DATA.samples[SEL];
  const fixed = $('f-song').value || (cur && cur.song_slug);
  // no song picked: try a random one, and a few others if it has no stems
  const songs = fixed ? [fixed] : shuffled(DATA.songs || []).slice(0, 4);
  if (!songs.length) { note('No songs to dig in yet'); return; }
  digBusy(true);
  try {
    for (const song of songs) {
      const res = await fetch('/api/samples/more', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ song, action: 'dig', ...(stem ? { stem } : {}) }) });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (!fixed && /no stems/i.test(out.error || '')) continue;
        throw new Error(out.error || res.statusText);
      }
      if (!(out.added || []).length) { note(`Nothing left to dig in ${songTitle(song)}${stem ? ' ' + stem : ''}`); return; }
      await reload();
      const r = DATA.samples.find(s => s.song_slug === song && s.file === out.added[0]);
      if (!r) throw new Error('The new sample is not in the list');
      reveal(r);
      select(rowEl(r._i));
      play(r._i);
      const stemWord = r.stem === 'other' ? 'the other stem' : String(r.stem || 'audio').replace(/_/g, ' ');
      note(`Dug ${lenLabel(r) || num(lenOf(r), 1) + ' s'} of ${stemWord} from ${songTitle(song)}`);
      return;
    }
    note('None of those songs have stems to dig in');
  } catch (e) {
    note(e.message);
  } finally {
    digBusy(false);
  }
}

// info popover: full metadata dump for a single row, anchored to the (i) button
const pop = $('info-pop');
function fmtVal(v) {
  if (v === null || v === undefined) return '';
  if (typeof v === 'number') return Number.isInteger(v) ? String(v) : v.toFixed(4).replace(/0+$/,'').replace(/\\.$/,'');
  if (Array.isArray(v)) return v.length <= 6 ? v.map(fmtVal).join(', ') : `[${v.length} items]`;
  if (typeof v === 'object') return JSON.stringify(v);
  return String(v);
}
function showInfo(idx, anchor) {
  const r = DATA.samples[idx];
  // how Cipher found it, and your edits
  let found = `<b>found by</b><span>${esc(ORIGINS[r.origin] || human(r.origin))}</span>`;
  if (r.star) found += '<b>starred</b><span>yes</span>';
  if (r.dropped) found += '<b>dropped</b><span>yes</span>';
  if (r.trim) found += `<b>trim</b><span>${num(r.trim.start, 3)} to ${num(r.trim.end, 3)} s</span>`;
  if (r.like_of) {
    const parent = DATA.samples.find(s => s.song_slug === r.song_slug && s.file === r.like_of);
    const shown = parent && rowEl(parent._i);
    found += `<button type="button" class="link" data-parent="${parent ? parent._i : ''}"${shown ? '' : ' disabled title="Not in the list right now"'}>Similar to ${esc(shortName(r.like_of))}</button>`;
  }
  // group keys by category for legibility
  const groups = {
    'Source': ['song_slug','stem','mode','bars','file','source_file','source_song','section'],
    'Timing': ['start_sec','dur_sec','start_sample','end_sample','sr','bpm','bar_count_float','key','key_confidence'],
    'Audio': ['peak_dbfs','rms_dbfs','attack_db','tail_db','seam_delta_db','dc_offset','strength'],
    'Score': ['score','transient_quality','tail_quality','loudness','length_fit','novelty','n_repeats'],
    'Downbeats': ['downbeats_in_sample'],
  };
  found += `<a class="link" href="${esc(songLink(r))}">Open in song</a>`;
  let html = `<h4>Found</h4><div class="kv">${found}</div>`;
  for (const [g, keys] of Object.entries(groups)) {
    const rows = keys.filter(k => r[k] !== undefined && r[k] !== null && r[k] !== '').map(k => `<b>${k}</b><span>${esc(fmtVal(r[k]))}</span>`).join('');
    if (rows) html += `<h4>${g}</h4><div class="kv">${rows}</div>`;
  }
  pop.innerHTML = html + `<h4 style="margin-top:8px">Raw data</h4><div class="raw">${esc(JSON.stringify(r, (k,v) => k.startsWith('_')?undefined:v, 2))}</div>`;
  // below the button, or above it when there is more room there; never under the player and trim bars
  const rect = anchor.getBoundingClientRect(), dock = $('playerbar').offsetHeight + ($('trimbar').hidden ? 0 : $('trimbar').offsetHeight);
  pop.style.display = 'block';
  pop.style.maxHeight = '';
  const below = innerHeight - dock - rect.bottom - 12, above = rect.top - 12, down = below >= pop.offsetHeight || below >= above;
  pop.style.maxHeight = Math.min(down ? below : above, innerHeight * 0.6) + 'px';
  pop.style.left = Math.max(8, Math.min(rect.left, innerWidth - pop.offsetWidth - 8)) + 'px';
  pop.style.top = (down ? rect.bottom + 4 : rect.top - 4 - pop.offsetHeight) + 'px';
}

// playback: Web Audio through the trim bar when the stem window loads (so the trim can change live), else the <audio> element
const player = $('player');
const TB = CipherTrimBar.create($('trimbar'), {
  buttonClass: 'pop-btn',
  onToggle: open => document.body.classList.toggle('trim-on', open),
  onSaved: r => updateRow(r._i),
  onFrame: r => onPlayFrame(r._i),
  onEnd: r => { clearPlaying(); onPlayFrame(r._i); },
  // bars in the trim bar's grid come from the sample's first downbeat, when it has one
  downbeat: r => r.downbeats_in_sample && r.downbeats_in_sample.length ? r.downbeats_in_sample[0].offset_sec : null,
});
const isPlaying = i => TB.playing() === DATA.samples[i] || (player.dataset.i === String(i) && !player.paused);
// seconds into row i from its original start, or null when it isn't playing
function playPos(i) {
  if (TB.playing() === DATA.samples[i]) return TB.position();
  return player.dataset.i === String(i) && !player.paused ? player.currentTime : null;
}
const clearPlaying = () => {
  document.querySelectorAll('.preview.playing, .wave-play.playing').forEach(b => { b.classList.remove('playing'); if (b.classList.contains('preview')) b.setAttribute('aria-pressed', 'false'); });
  if (PLAY_I === null) return;
  PLAY_I = null;
  if (SEL === null) paintRel();
};
function stopAll() {
  const was = TB.playing();
  player.pause();
  TB.stop();
  clearPlaying();
  if (was) onPlayFrame(was._i);
}
async function play(i) {
  if (isPlaying(i)) { stopAll(); return; }
  stopAll();
  PLAY_I = i;
  if (SEL === null) paintRel();
  const r = DATA.samples[i];
  $('now').textContent = `${songTitle(r.song_slug)} · ${human(r.stem)}`;
  $('now').classList.remove('idle');
  $('tb').querySelectorAll(`button[data-play="${i}"]`).forEach(b => { b.classList.add('playing'); if (b.classList.contains('preview')) b.setAttribute('aria-pressed', 'true'); });
  if (await TB.play(r) !== false) return;  // playing, or stopped or replaced meanwhile
  player.src = r.audio_url;
  player.dataset.i = i;
  player.play().catch(() => {});
}
// the trim bar shows the selected row
const showTrim = i => TB.show(i == null ? null : DATA.samples[i]);

function select(tr) {
  document.querySelectorAll('#tb tr.sel').forEach(t => { t.classList.remove('sel'); t.removeAttribute('aria-current'); });
  SEL = tr ? Number(tr.dataset.i) : null;
  if (tr) { tr.classList.add('sel'); tr.setAttribute('aria-current', 'true'); tr.scrollIntoView({ block: 'nearest' }); }
  showTrim(SEL);
  paintRel();
}
const morePop = $('more-pop'), moreBtn = $('more-btn');
function showMore(open) { morePop.hidden = !open; moreBtn.setAttribute('aria-expanded', String(open)); }
document.addEventListener('click', e => {
  if (e.target.closest('#more-btn')) { showMore(morePop.hidden); return; }
  if (!e.target.closest('.more')) showMore(false);
  if (e.target.closest('.rel-chip')) { relGo(); return; }
  const preview = e.target.closest('button[data-play]');
  if (preview) { select(preview.closest('tr')); play(Number(preview.dataset.play)); return; }
  const star = e.target.closest('button[data-star]');
  if (star) { select(star.closest('tr')); toggleStar(Number(star.dataset.star)); return; }
  const dropBtn = e.target.closest('button[data-drop]');
  if (dropBtn) { drop(Number(dropBtn.dataset.drop)); return; }
  const btn = e.target.closest('button[data-info]');
  if (btn) { select(btn.closest('tr')); showInfo(parseInt(btn.dataset.info), btn); e.stopPropagation(); return; }
  const parent = e.target.closest('button[data-parent]');
  if (parent) { const tr = rowEl(parent.dataset.parent); if (tr) { select(tr); pop.style.display = 'none'; } return; }
  if (!pop.contains(e.target)) pop.style.display = 'none';
  const tr = e.target.closest('#tb tr[data-i]');
  if (tr && !e.target.closest('a')) select(tr);
});
// double click plays a row, like opening a file in Finder
$('tb').addEventListener('dblclick', e => {
  const tr = e.target.closest('tr[data-i]');
  if (tr && !e.target.closest('a,button')) play(Number(tr.dataset.i));
});
// hovering a row: Space plays or stops that row instead of the selected one
let HOVER = null;
$('tb').addEventListener('mouseover', e => { const tr = e.target.closest('tr[data-i]'); HOVER = tr ? Number(tr.dataset.i) : null; });
$('tb').addEventListener('mouseleave', () => { HOVER = null; });
// arrow keys move the selection, Space plays it (or the hovered row), S stars it, X drops it (or restores it in
// the Dropped view), D digs a new sample, left/right nudge a trim edge (the trim bar takes C, T, 1 to 9,
// Delete and Shift + arrows first); capture so Esc closes the pop-up before ui_common stops audio
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !morePop.hidden) { showMore(false); moreBtn.focus(); e.preventDefault(); return; }
  if (e.key === 'Escape' && pop.style.display === 'block') {
    pop.style.display = 'none';
    const back = SEL !== null && rowEl(SEL) && rowEl(SEL).querySelector('button[data-info]');
    if (back) back.focus();
    e.preventDefault(); e.stopPropagation(); return;
  }
  if (TB.key(e)) { e.preventDefault(); e.stopPropagation(); return; }
  if (e.key === ' ' && HOVER !== null && rowEl(HOVER) && !e.metaKey && !e.ctrlKey && !e.altKey && !e.target.closest('input,select,textarea')) {
    if (!e.repeat) play(HOVER);
    e.preventDefault(); e.stopPropagation();
    return;
  }
  if (e.metaKey || e.ctrlKey || e.altKey || e.target.closest('input,select,textarea')) return;
  const cur = document.querySelector('#tb tr.sel');
  if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
    const next = cur ? (e.key === 'ArrowDown' ? cur.nextElementSibling : cur.previousElementSibling) : $('tb').querySelector('tr[data-i]');
    if (next && next.dataset.i !== undefined) select(next);
    e.preventDefault();
  } else if ((e.key === 'ArrowLeft' || e.key === 'ArrowRight') && TB.current()) {
    TB.nudge(e.key === 'ArrowLeft' ? -1 : 1, false);
    e.preventDefault();
  } else if ((e.key === 's' || e.key === 'S') && cur) {
    toggleStar(Number(cur.dataset.i));
    e.preventDefault();
  } else if ((e.key === 'x' || e.key === 'X') && cur) {
    if (!e.repeat) drop(Number(cur.dataset.i));
    e.preventDefault();
  } else if (e.key === 'd' || e.key === 'D') {
    if (!e.repeat) dig();
    e.preventDefault();
  } else if (e.key === ' ' && cur && !e.target.closest('button,a')) {
    play(Number(cur.dataset.i));
    e.preventDefault();
  }
}, true);
player.addEventListener('ended', clearPlaying);
// Esc (see ui_common) pauses the player
addEventListener('cipher:stop', stopAll);
$('f-reset').addEventListener('click', () => {
  $('f-score').value = '0'; $('f-maxlen').value = ''; $('f-downbeats').checked = false; $('f-latest').checked = false; refresh();
});
['f-star', 'f-drop'].forEach(id => $(id).addEventListener('click', e => {
  e.currentTarget.setAttribute('aria-pressed', String(e.currentTarget.getAttribute('aria-pressed') !== 'true'));
  refresh();
}));
$('dig').addEventListener('click', dig);
// the search field may be moved into the toolbar, so bind it by id, not by its place in the page
[...document.querySelectorAll('.filters select, .more-pop input'), $('f-q')].forEach(el => el.addEventListener('input', refresh));
// the <audio> fallback has no frame hook, so follow its time updates
['timeupdate', 'pause', 'ended'].forEach(n => $('player').addEventListener(n, () => { const i = Number($('player').dataset.i); if (!isNaN(i)) onPlayFrame(i); }));
load();
</script>
</body></html>"""
    # "</" is escaped so a title can never close the script tag early
    return page.replace("__TITLES__", json.dumps(titles).replace("</", "<\\/"), 1)


class Handler(http.server.SimpleHTTPRequestHandler):
    @property
    def port(self) -> int:
        assert isinstance(self.server, http.server.HTTPServer)
        return self.server.server_port

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, format, *args):  # name must match the base signature
        # quieter than default
        sys.stderr.write(f"  {self.address_string()} - {format % args}\n")

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        # not "no-referrer": that makes browsers send `Origin: null` on POSTs, which _same_origin rejects
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' blob:; "
            "connect-src 'self'; frame-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'self'",
        )
        super().end_headers()

    def do_HEAD(self):
        self.send_error(405, "HEAD is not supported")

    def _host_allowed(self) -> bool:
        # DNS-rebinding guard: a hostile page resolving its own name to 127.0.0.1
        # still sends its own Host header
        return self.headers.get("Host", "").lower() in {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        expected = {
            f"http://127.0.0.1:{self.port}",
            f"http://localhost:{self.port}",
        }
        return origin.rstrip("/") in expected

    def _send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self, length: int) -> dict | None:
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except UnicodeDecodeError, json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def _post_mark(self, length: int) -> None:
        """Star, drop, trim or chain one sample: {song, file, star?, drop?, trim?: {start, end} | null,
        chain?: {slices: N} | {cues: [seconds]} | null}."""
        data = self._read_json(length)
        if data is None:
            self._send_json(400, {"error": "Request body must be a JSON object"})
            return
        changes = {k: data[k] for k in ("star", "drop", "trim", "chain") if k in data}
        try:
            mark = marks.update(ROOT / "analysis", str(data.get("song") or ""), str(data.get("file") or ""), changes)
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        if "trim" in changes:  # a new trim may make a stab: name its note, or clear the old one
            import notes  # lazy: pulls in librosa

            mark["note"] = notes.label_trim(ROOT / "analysis", str(data["song"]), str(data["file"]))
        # the note the sample shows now: its trim's, or the one the chop found
        note = (
            mark.get("note")
            if mark.get("trim")
            else marks.load_sample(ROOT / "analysis", str(data["song"]), str(data["file"])).get("note")
        )
        self._send_json(
            200,
            {
                "star": bool(mark.get("star")),
                "dropped": bool(mark.get("drop")),
                "trim": mark.get("trim"),
                "chain": mark.get("chain"),
                "note": note,
            },
        )

    def _get_chain_wav(self) -> None:
        """?song=&file=&model=: the sample as a Digitakt Slice machine file, from its saved
        trim and chain, as a download with its full name (see names.py)."""
        import soundfile as sf

        import digitakt  # lazy: pulls in librosa
        import names

        q = parse_qs(urlsplit(self.path).query)
        model = q.get("model", ["digitakt2"])[0]
        try:
            if model not in digitakt.MODELS:
                raise ValueError(f"Unknown model: {model}")
            sample = marks.load_sample(ROOT / "analysis", q.get("song", [""])[0], q.get("file", [""])[0])
            mark = marks.load(ROOT / "analysis").get(marks.key(sample["song"], sample["file"]), {})
            if not mark.get("chain"):
                raise ValueError("This sample has no chain yet")
            sample = marks.applied(sample, mark, marks.song_beats(ROOT / "analysis", sample["song"]))
            y, n = digitakt.sample_chain(sample, mark["chain"], digitakt.MODELS[model][1], ROOT / "analysis")
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
            return
        buf = io.BytesIO()
        sf.write(buf, y, digitakt.SR, format="WAV", subtype="PCM_16")
        body = buf.getvalue()
        song = names.load_song(ROOT / "analysis", sample["song"])
        name = f"{names.sample_name(song, sample, bool(digitakt.loop_plan(sample)), f'chain {n} slices')}.wav"
        plain = name.encode("ascii", "ignore").decode()  # headers are Latin-1, so other alphabets go in filename*
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header(
            "Content-Disposition", f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sample_region(self) -> tuple[dict, Path, float, float] | None:
        """The sample in ?song=&file= plus a window of its stem around it, in song seconds:
        REGION_PAD_SEC either side of the sample or its trim, whichever is wider."""
        q = parse_qs(urlsplit(self.path).query)
        try:
            sample = marks.load_sample(ROOT / "analysis", q.get("song", [""])[0], q.get("file", [""])[0])
        except ValueError as e:
            self._send_json(404, {"error": str(e)})
            return None
        stem = marks.stem_path(sample, ROOT / "analysis")
        if stem is None:
            self._send_json(404, {"error": "The stem for this sample is gone"})
            return None
        import soundfile as sf

        info = sf.info(str(stem))
        t0 = float(sample.get("start_sec") or 0)
        trim = marks.load(ROOT / "analysis").get(marks.key(sample["song"], sample["file"]), {}).get("trim")
        lo, hi = (trim["start"], trim["end"]) if trim else (0.0, float(sample.get("dur_sec") or 0))
        lo, hi = min(lo, 0.0), max(hi, float(sample.get("dur_sec") or 0))
        return sample, stem, max(0.0, t0 + lo - REGION_PAD_SEC), min(info.duration, t0 + hi + REGION_PAD_SEC)

    def _get_region(self, wav: bool) -> None:
        region = self._sample_region()
        if region is None:
            return
        sample, stem, a, b = region
        import soundfile as sf

        if not wav:
            t0 = float(sample.get("start_sec") or 0)
            beats = [round(t - t0, 4) for t in marks.song_beats(ROOT / "analysis", sample["song"]) if a <= t <= b]
            q = urlsplit(self.path).query
            self._send_json(
                200,
                {
                    "wav_url": f"/api/samples/region.wav?{q}",
                    "start": round(a - t0, 4),
                    "end": round(b - t0, 4),
                    "dur": float(sample.get("dur_sec") or 0),
                    "beats": beats,
                },
            )
            return
        sr = sf.info(str(stem)).samplerate
        y, _ = sf.read(str(stem), start=int(a * sr), stop=int(b * sr), dtype="int16", always_2d=True)
        buf = io.BytesIO()
        sf.write(buf, y, sr, format="WAV", subtype="PCM_16")
        body = buf.getvalue()
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _digitakt_post(self, length: int) -> None:
        import digitakt  # lazy: pulls in librosa

        data = self._read_json(length)
        if data is None:
            self._send_json(400, {"error": "Request body must be a JSON object"})
            return
        try:
            if self.path == "/api/digitakt/pack":
                items = data.get("items")
                if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                    raise ValueError("items must be a list of {song, file}")
                slices = data.get("slices_per_bar", 0)
                if not isinstance(slices, int) or isinstance(slices, bool):
                    raise ValueError("slices_per_bar must be a number")
                pack = digitakt.build_pack(
                    str(data.get("name") or ""),
                    items,
                    str(data.get("model") or ""),
                    ROOT / "analysis",
                    ROOT / "exports",
                    chain_hits=data.get("chain_hits") is True,
                    slices_per_bar=slices,
                )
                pack["zip_url"] = "/exports/" + quote(pack["zip"])
                self._send_json(200, pack)
                return
            device = digitakt.find_device()["device"]
            if device is None:
                self._send_json(409, {"error": "No Digitakt found. Connect it over USB and close Elektron Transfer."})
                return
            if self.path == "/api/digitakt/send-sample":
                self._send_json(
                    200,
                    digitakt.send_sample(
                        str(data.get("song") or ""),
                        str(data.get("file") or ""),
                        device,
                        ROOT / "analysis",
                        ROOT / "exports",
                    ),
                )
                return
            self._send_json(
                200,
                digitakt.send_pack(
                    str(data.get("pack") or ""), device, ROOT / "exports", force=data.get("force") is True
                ),
            )
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
        except Exception as e:  # show audio or elektroid failures on the page, not a bare 500
            print(f"  [digitakt] {self.path} failed: {e}", file=sys.stderr)
            self._send_json(500, {"error": str(e)})

    def _safe_static_path(self) -> Path | None:
        path = (ROOT / unquote(urlsplit(self.path).path).lstrip("/")).resolve()
        if any(path.is_relative_to(root.resolve()) for root in PUBLIC_ROOTS):
            return path
        return None

    def handle_one_request(self):
        # client disconnects mid-response (browser navigated away, HMR reload, devtools panel closed)
        # surface as broken-pipe / connection-reset; harmless but spams the traceback log otherwise
        try:
            super().handle_one_request()
        except BrokenPipeError, ConnectionResetError:
            self.close_connection = True

    def do_GET(self):
        if not self._host_allowed():
            self.send_error(403, "Unexpected Host header")
            return
        if self.path == "/" or self.path.startswith("/?"):
            songs = list_songs()
            # nav bar plus the HMR poll, like every other page
            html = _with_chrome(render_homepage(port=self.port, songs=songs), "Library", _songs_label(len(songs)))
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))
            return
        if self.path.split("?", 1)[0] == "/api/status":
            jobs = _refresh_jobs()
            public_jobs = [
                {key: value for key, value in job.items() if key not in {"src", "log", "events", "traceback"}}
                | {"report_url": _job_report_url(job)}
                # a link's song name shows up once it's downloaded, so the job page asks again
                | ({"title": _job_title(job)} if job.get("status") in ACTIVE_STATUSES else {})
                for job in jobs
            ]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(public_jobs).encode())
            return
        # plain-text log tail for a single job — used by the /jobs/<jid> viewer
        # and curl-able directly. ?n=N caps the line count (default 200).
        m = re.match(r"^/api/jobs/([0-9a-f]{6,16})/log", self.path)
        if m:
            jid = m.group(1)
            _refresh_jobs()
            job = JOBS.get(jid)
            if not job:
                self.send_error(404, "no such job")
                return
            n = 200
            if "?" in self.path:
                qs = parse_qs(self.path.split("?", 1)[1])
                try:
                    n = max(1, min(5000, int(qs.get("n", ["200"])[0])))
                except ValueError:
                    pass
            body = _tail(Path(job["log"]), n).encode("utf-8", errors="replace")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        # tiny HTML log viewer that auto-refreshes while the job is still running
        m = re.match(r"^/jobs/([0-9a-f]{6,16})$", self.path)
        if m:
            jid = m.group(1)
            _refresh_jobs()
            job = JOBS.get(jid)
            if not job:
                self.send_error(404, "no such job")
                return
            html = _with_chrome(render_job_log(job), _job_title(job), _job_subtitle(job))
            data = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path.startswith("/api/mtime"):
            # poor-man HMR: report mtimes of every file that can affect rendered
            # output so the browser can reload when any of them changes
            paths = [
                CODE_ROOT / "analyze.py",
                CODE_ROOT / "serve.py",
                CODE_ROOT / "chop.py",
                CODE_ROOT / "report_template.html",
                CODE_ROOT / "digitakt.html",
            ]
            mt = max((p.stat().st_mtime for p in paths if p.exists()), default=0)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(json.dumps({"mtime": mt}).encode())
            return
        # report.html: regenerate if stale, then inject the HMR poll script
        if self.path.startswith("/analysis/") and self.path.endswith("/report.html"):
            self._maybe_regenerate_report()
            if self._serve_report_with_hmr():
                return
        # samples browser: aggregate index across all songs + browse UI
        if self.path == "/api/samples":
            body = json.dumps(_aggregate_samples()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/samples" or self.path.startswith("/samples?"):
            n = _aggregate_samples()["n"]
            subtitle = "1 sample" if n == 1 else f"{n} samples"
            html = _with_chrome(render_samples_browser(), "Samples", subtitle=subtitle).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html)
            return
        if self.path == "/digitakt":
            html = (Path(__file__).parent / "digitakt.html").read_text()
            # the page fills in "N selected" itself, since the picks live in the browser
            body = _with_chrome(html, "Digitakt Packs").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/digitakt/samples":
            import digitakt  # lazy: pulls in librosa

            rows, titles, beats = [], {}, {}
            for row in _aggregate_samples()["samples"]:
                slug = row["song_slug"]
                if slug not in titles:
                    titles[slug] = digitakt.song_title(ROOT / "analysis", slug, for_files=False)
                    beats[slug] = marks.song_beats(ROOT / "analysis", slug)
                # label and length as the pack will cut it, trim included
                cut = marks.trimmed(row, row["trim"], beats[slug]) if row["trim"] else row
                loop = digitakt.loop_plan(cut)
                rows.append(
                    {
                        k: row.get(k)
                        for k in (
                            "song_slug",
                            "file",
                            "audio_url",
                            "stem",
                            "mode",
                            "bpm",
                            "key",
                            "section",
                            "star",
                            "dropped",
                            "trim",
                            "chain",
                            "origin",
                            "like_of",
                            "note",
                        )
                    }
                    | {
                        "dur_sec": cut.get("dur_sec"),
                        "song_title": titles[slug],
                        "label": digitakt.label(cut, loop),
                        "loop": bool(loop),
                    }
                )
            self._send_json(200, {"samples": rows})
            return
        if self.path.startswith("/api/samples/region?"):
            self._get_region(wav=False)
            return
        if self.path.startswith("/api/samples/chain.wav?"):
            self._get_chain_wav()
            return
        if self.path.startswith("/api/samples/region.wav?"):
            self._get_region(wav=True)
            return
        if self.path == "/api/digitakt/status":
            import digitakt

            self._send_json(200, digitakt.find_device())
            return
        if self.path.startswith("/assets/"):
            self._serve_asset()
            return
        # media seeking needs 206 partial responses; stdlib http.server ignores
        # Range, which makes <audio> seeks (section buttons, waveform clicks)
        # snap to the buffered edge instead of the target time
        fs_path = self._safe_static_path()
        if "Range" in self.headers and fs_path is not None:
            if fs_path.is_file() and self._serve_range(fs_path):
                return
        if fs_path is None:
            self.send_error(404)
            return
        super().do_GET()

    def _serve_asset(self) -> None:
        """Files shipped with the app (vendored scripts like wavesurfer.js), so pages work offline."""
        assets = (CODE_ROOT / "assets").resolve()
        path = (assets / unquote(urlsplit(self.path).path).removeprefix("/assets/")).resolve()
        types = {".js": "text/javascript; charset=utf-8", ".png": "image/png"}
        if not path.is_relative_to(assets) or not path.is_file() or path.suffix not in types:
            self.send_error(404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", types[path.suffix])
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_range(self, path: Path) -> bool:
        """Serve a single-byte-range request with a 206. Returns False on unparseable Range."""
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
        if not m or (not m.group(1) and not m.group(2)):
            return False
        size = path.stat().st_size
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
        else:  # suffix form: bytes=-N (last N bytes)
            start = max(0, size - int(m.group(2)))
            end = size - 1
        if start >= size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return True
        end = min(end, size - 1)
        self.send_response(206)
        self.send_header("Content-Type", self.guess_type(str(path)))
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)
        return True

    def _serve_report_with_hmr(self) -> bool:
        report_path = self._safe_static_path()
        if report_path is None or report_path.name != "report.html" or not report_path.is_file():
            return False
        try:
            html = report_path.read_text()
        except Exception:
            return False
        subtitle = None
        try:
            info = json.loads((report_path.parent / "analysis.json").read_text())
            title = display_title(Path(info["input"]).stem)
            subtitle = f"{_sharp(info['key']['key'])} · {info['bpm']:.0f} BPM · {_fmt_mss(info['duration_sec'])}"
        except OSError, ValueError, KeyError, TypeError:
            title = report_path.parent.name
        html = _with_chrome(html, title, subtitle)
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        return True

    def _maybe_regenerate_report(self):
        try:
            report_path = self._safe_static_path()
            if report_path is None or report_path.name != "report.html" or not report_path.is_file():
                return
            rel = report_path.relative_to(ROOT)
            src_mt = _report_sources_mtime(report_path.parent)
            rep_mt = report_path.stat().st_mtime
            if src_mt <= rep_mt:
                return
            t_total = time.perf_counter()
            # lazy import: avoids loading librosa/torch at server start
            t0 = time.perf_counter()
            analyze = _fresh_module("analyze")
            t_reload = time.perf_counter() - t0
            if hasattr(analyze, "render_report_from_cache"):
                t0 = time.perf_counter()
                html = analyze.render_report_from_cache(report_path.parent)
                t_render = time.perf_counter() - t0
                if html:
                    report_path.write_text(html)
                    os.utime(report_path, None)
                    print(
                        f"  [hmr] {rel} regenerated in {time.perf_counter() - t_total:.2f}s (reload={t_reload * 1000:.0f}ms, render={t_render * 1000:.0f}ms)"
                    )
        except Exception as e:
            print(f"  [hmr] regenerate failed: {e}")

    def do_POST(self):
        if not self._host_allowed():
            self.send_error(403, "Unexpected Host header")
            return
        if not self._same_origin():
            self.send_error(403, "Cross-origin requests are not allowed")
            return
        path = urlsplit(self.path).path
        if path == "/upload":
            self._post_upload()
            return
        if path.startswith("/api/shell/"):
            self._post_shell(path.removeprefix("/api/shell/"))
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400, "Invalid Content-Length")
            return
        if length < 0 or length > MAX_REQUEST_BYTES:
            self.send_error(413, "Request body is too large")
            return
        if self.path in ("/api/digitakt/pack", "/api/digitakt/send", "/api/digitakt/send-sample"):
            self._digitakt_post(length)
            return
        if self.path == "/api/marks":
            self._post_mark(length)
            return
        body = self.rfile.read(length).decode("utf-8", errors="replace")
        if self.path == "/api/samples/more":
            self._post_more_samples(body)
            return
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{6,16})/cancel", self.path)
        if m:
            job = cancel_job(m.group(1))
            if job is None:
                self._send_json(404, {"error": "No such job"})
            else:
                self._send_json(200, {"status": job.get("status")})
            return
        if self.path != "/analyze":
            self.send_error(404)
            return
        params = parse_qs(body)
        # accept either `src` (new, used by re-analyze) or `url` (existing form field)
        src = (params.get("src", [""])[0] or params.get("url", [""])[0]).strip()
        profile = params.get("profile", ["standard"])[0]
        if profile not in {"quick", "standard", "full"}:
            self.send_error(400, "Unknown analysis profile")
            return
        try:
            src, is_url = _validated_web_source(src)
        except ValueError as exc:
            self.send_error(400, str(exc))
            return
        self._redirect_to_job(_queue_job(src, is_url, profile, params.get("old_record") == ["1"]))

    def _redirect_to_job(self, jid: str) -> None:
        self.send_response(303)
        self.send_header("Location", f"/jobs/{jid}")
        self.end_headers()

    def _post_shell(self, name: str) -> None:
        """Run a desktop app action (see SHELL_ACTIONS). It may block on a native dialog,
        which only holds up this request's thread."""
        action = SHELL_ACTIONS.get(name)
        if action is None:
            self._send_json(404, {"error": "Not running in the desktop app"})
            return
        try:
            self._send_json(200, action())
        except Exception as e:  # show it on the page rather than as a bare 500
            print(f"  [shell] {name} failed: {e}", file=sys.stderr)
            self._send_json(500, {"message": str(e)})

    def _post_upload(self) -> None:
        """Save an audio file sent as the raw request body into media/, then analyze it.
        The page sends the file name and profile in the query string."""
        qs = parse_qs(urlsplit(self.path).query)
        name = Path(qs.get("name", [""])[0]).name.strip()
        profile = qs.get("profile", ["standard"])[0]
        if profile not in {"quick", "standard", "full"}:
            self._send_json(400, {"error": "Unknown analysis profile"})
            return
        try:
            _check_audio_name(name)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if not 0 < length <= MAX_UPLOAD_BYTES:
            self._send_json(413, {"error": f"Files must be under {MAX_UPLOAD_BYTES // 1_000_000} MB"})
            return
        dest = _media_dest(name, length)
        tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.uploading")
        remaining = length
        with tmp.open("wb") as f:
            while remaining:
                chunk = self.rfile.read(min(1 << 20, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        if remaining:
            tmp.unlink()
            self._send_json(400, {"error": "The upload was cut short"})
            return
        os.replace(tmp, dest)
        print(f"  [upload] {dest.name} ({length / 1e6:.1f} MB)")
        jid = _queue_job(str(dest.resolve()), False, profile, qs.get("old_record") == ["1"])
        self._send_json(200, {"job": f"/jobs/{jid}"})

    def _post_more_samples(self, body: str) -> None:
        """Cut more samples for one song (see more_samples.py). Runs in the request, one at a
        time, since each cut rewrites the song's sample index; a click takes a few seconds."""
        try:
            params = json.loads(body)
            if not isinstance(params, dict):
                raise ValueError("Expected a JSON object")
            from more_samples import add_samples  # lazy: pulls in librosa

            with MORE_SAMPLES_LOCK:
                rows = add_samples(
                    str(params.get("song", "")),
                    str(params.get("action", "")),
                    stem=params.get("stem"),
                    file=params.get("file"),
                    at=params.get("at"),
                )
        except (ValueError, FileNotFoundError) as exc:
            self._send_json(400, {"error": str(exc)})
            return
        self._send_json(200, {"added": [r["file"] for r in rows]})


class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _report_sources_mtime(song_dir: Path) -> float:
    """Newest mtime of the files a rendered report depends on, including the song's
    sample index so a re-chop (chop.sh, refresh_samples.py) shows up in the report."""
    mt = max((CODE_ROOT / f).stat().st_mtime for f in ("analyze.py", "report_template.html"))
    index = song_dir / "samples" / "index.json"
    return max(mt, index.stat().st_mtime) if index.exists() else mt


def _refresh_stale_reports():
    """At boot: regenerate every report.html that's older than analyze.py
    or the report template. Mirrors the per-request HMR path but eagerly,
    so reports aren't served stale just because nobody happened to visit them yet."""
    try:
        stale = [p for p in ROOT.glob("analysis/*/report.html") if p.stat().st_mtime < _report_sources_mtime(p.parent)]
    except FileNotFoundError:
        return
    if not stale:
        return
    print(f"→ refreshing {len(stale)} stale report(s)…")
    analyze = _fresh_module("analyze")
    if not hasattr(analyze, "render_report_from_cache"):
        return
    t0 = time.perf_counter()
    for p in stale:
        try:
            html = analyze.render_report_from_cache(p.parent)
            if html:
                p.write_text(html)
                os.utime(p, None)
        except Exception as e:
            print(f"  [refresh] {p.parent.name}: {e}")
    print(f"  [refresh] done in {time.perf_counter() - t0:.1f}s")


def start_server(port: int) -> ThreadedServer:
    """Load jobs and bind. Binding before the slow report refresh lets a browser's
    first connection queue instead of being refused."""
    _load_jobs()
    return ThreadedServer(("127.0.0.1", port), Handler)


def main():
    server = start_server(int(os.environ.get("PORT", "8765")))
    _refresh_stale_reports()
    # print/open 127.0.0.1, not localhost: we only bind IPv4 and localhost may resolve to ::1 first
    print(f"→ Cipher server on http://127.0.0.1:{server.server_port}")
    print(f"→ {len(list_songs())} songs in library  ·  {len(JOBS)} job(s) on file  ·  ctrl+c to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n→ shutting down")
        server.shutdown()


if __name__ == "__main__":
    main()
