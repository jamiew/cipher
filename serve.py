"""Local dev server for Cipher: serves all the reports plus a homepage listing
analyzed songs and a form to kick off a new analysis from a youtube URL."""

import http.server
import html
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

from fs_utils import CODE_ROOT, DATA_ROOT, resolve_stored_input
from job_store import ACTIVE_STATUSES, job_path, load_jobs, save_job
from ui_common import FAVICON_SVG, display_title, nav_bar

ROOT = DATA_ROOT
JOBS_DIR = ROOT / ".jobs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
MORE_SAMPLES_LOCK = threading.Lock()
MAX_REQUEST_BYTES = 64 * 1024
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


def _validated_web_source(src: str) -> tuple[str, bool]:
    """Validate browser-submitted sources and return the canonical value and URL flag."""
    parts = urlsplit(src)
    if parts.scheme in {"http", "https"}:
        if (parts.hostname or "").lower() not in YOUTUBE_HOSTS:
            raise ValueError("Only YouTube URLs are accepted in the web interface.")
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


def _queue_job(src: str, is_url: bool, profile: str) -> str:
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
        "id": jid, "url": label, "src": src, "is_url": is_url,
        "profile": profile,
        "source_key": source_key,
        "status": "queued", "log": str(log_path), "events": str(events_path),
        "stage": "queued", "progress": 0,
        "started": time.time(), "pid": None, "child_pid": None, "rc": None,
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
        threading.Thread(target=proc.wait, daemon=True).start()
    except Exception as e:
        job.update({
            "status": "error", "error": f"Could not start the job runner: {e}",
            "ended": time.time(),
        })
        _persist_job(job)
    return jid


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


def _with_chrome(page: str, here: str) -> str:
    """Add the shared nav bar after <body> and the HMR poll before </body>. In the
    desktop app <html> also gets data-shell/data-os so the pages can make room for the toolbar."""
    shell = _shell_os()
    if shell:
        page = re.sub(r"<html\b", f'<html data-shell="desktop" data-os="{shell}"', page, count=1)
    recent = [(s["title"], s["report"]) for s in list_songs()[:6] if s.get("report")] if shell else None
    page = re.sub(r"<body[^>]*>", lambda m: m.group(0) + nav_bar(here, shell, recent), page, count=1)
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

# pipeline stages in order, as analyze.py reports them
JOB_STAGES = (
    ("download", "fetch audio"), ("stems", "split 6 stems"), ("audio", "measure audio"),
    ("music", "key · tempo · beats"), ("chords", "chords"), ("midi", "midi"),
    ("samples", "cut samples"), ("lyrics", "lyrics"), ("report", "render report"),
)


def render_job_log(job: dict) -> str:
    """Terminal-style job viewer. While the job runs it polls /api/status for the stage
    and progress, and the log tail; on success it jumps to the song's report."""
    log_path = Path(job["log"])
    log_label = log_path.relative_to(ROOT) if log_path.is_relative_to(ROOT) else log_path
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>job {job['id']} · {html.escape(str(job['url']))}</title>
<style>
  body {{ background:#16171d; color:#e8e9ef; margin:0; font-family:'JetBrains Mono',ui-monospace,monospace; font-size:14.5px; line-height:1.55; }}
  header {{ padding:1.1rem 1.6rem 1.2rem; border-bottom:1px solid #2a2c36; background:#1c1d24; display:grid; grid-template-columns:auto 1fr; gap:0.4rem 2.2rem; }}
  .banner {{ margin:0; padding:0; font-size:12px; line-height:1.15; white-space:pre; font-weight:700;
    background:linear-gradient(90deg,#ff8fab,#ffb86b,#ffe27a,#8fe3a1,#7cc8ff,#a99bff,#ff8fab); background-size:300% 100%;
    -webkit-background-clip:text; background-clip:text; color:transparent; animation:shimmer 6s linear infinite; }}
  @keyframes shimmer {{ to {{ background-position:-300% 0; }} }}
  .head {{ min-width:0; }}
  h1 {{ margin:0 0 0.25rem; font-size:1rem; font-weight:500; overflow-wrap:anywhere; display:flex; align-items:center; gap:0.7rem; }}
  .meta {{ font-size:0.82rem; color:#9a9eae; }}
  .badge {{ display:inline-block; padding:1px 8px; background:#9a9eae; color:#16171d; font-weight:700; text-transform:uppercase; letter-spacing:0.1em; font-size:0.72rem; }}
  .badge.queued, .badge.running {{ background:#f2994a; }}
  .badge.done {{ background:#6fae7b; }}
  .badge.error {{ background:#e0645a; }}
  .eq {{ color:#f2994a; letter-spacing:1px; }}
  a {{ color:#f2994a; }}
  .stages {{ grid-column:1 / -1; margin:0.7rem 0 0; display:grid; grid-template-columns:repeat(auto-fill,minmax(13.5rem,1fr)); gap:0.15rem 1.4rem; font-size:0.86rem; }}
  .stages div {{ color:#5f6372; white-space:nowrap; }}
  .stages .done {{ color:#8fbf98; }}
  .stages .now {{ color:#f0d48a; }}
  .stages .t {{ color:#6c7080; margin-left:0.4rem; }}
  .meter {{ grid-column:1 / -1; margin-top:0.5rem; white-space:pre; color:#f2994a; font-size:0.9rem; overflow:hidden; }}
  .meter .msg {{ color:#e8e9ef; }}
  .error {{ grid-column:1 / -1; margin-top:0.6rem; padding:0.6rem 0.8rem; border-left:3px solid #e0645a; background:#2a1c24; color:#f2b8b0; white-space:pre-wrap; }}
  pre#log {{ margin:0; padding:1.2rem 1.6rem 3rem; white-space:pre-wrap; word-wrap:break-word; font-size:0.9rem; }}
  #log .arrow {{ color:#e9c46a; }}
  #log .step {{ color:#f08a7e; font-weight:700; }}
  #log .dim {{ color:#6c7080; }}
  #log .bad {{ color:#e0645a; }}
  .cursor {{ display:inline-block; width:0.6em; background:#f2994a; animation:blink 1s steps(1) infinite; }}
  @keyframes blink {{ 50% {{ opacity:0; }} }}
  @media (max-width:720px) {{ header {{ grid-template-columns:1fr; }} .banner {{ font-size:9px; }} }}
</style></head><body>
<header>
  <pre class="banner" aria-hidden="true">{html.escape(JOB_BANNER)}</pre>
  <div class="head">
    <h1><span class="badge" id="badge"></span><span class="eq" id="eq" aria-hidden="true"></span>{html.escape(str(job['url']))}</h1>
    <div class="meta">job <code>{job['id']}</code> · <span id="elapsed"></span> · pid <span id="pid">–</span> · log <code>{html.escape(str(log_label))}</code></div>
  </div>
  <div class="stages" id="stages"></div>
  <div class="meter" id="meter"></div>
  <div class="error" id="error" hidden></div>
</header>
<pre id="log">loading…</pre>
<script>
const jid = {json.dumps(job['id'])};
const STAGES = {json.dumps(JOB_STAGES)};
const $ = (id) => document.getElementById(id);
const SPIN = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏', EQ = '▁▂▃▄▅▆▇█';
const seen = {{}};  // stage -> first time we saw it, for per-stage timings
let job = null, timer = null, frame = 0;
const esc = s => s.replace(/[&<>]/g, c => ({{'&': '&amp;', '<': '&lt;', '>': '&gt;'}})[c]);
const mmss = s => `${{String(Math.floor(s / 60)).padStart(2, '0')}}:${{String(Math.floor(s % 60)).padStart(2, '0')}}`;

function colour(line) {{
  const e = esc(line);
  if (/error|traceback|failed|exception/i.test(line)) return `<span class="bad">${{e}}</span>`;
  if (/^\\s*\\[\\d\\/\\d\\]/.test(line)) return `<span class="step">${{e}}</span>`;
  if (/^\\s*→/.test(line)) return `<span class="arrow">${{e}}</span>`;
  if (/^\\s*(#|\\[timing\\])|\\d+%\\|/.test(line)) return `<span class="dim">${{e}}</span>`;
  return e;
}}

// redrawn ~8 times a second so the spinner, equalizer and cursor feel alive
function paint() {{
  frame++;
  if (!job) return;
  const live = job.status === 'queued' || job.status === 'running';
  const now = Date.now() / 1000;
  $('eq').textContent = live ? Array.from({{length: 10}}, (_, i) => EQ[Math.floor((Math.sin(frame * 0.6 + i * 1.3) * 0.5 + 0.5) * (Math.sin(frame * 0.23 + i) * 0.5 + 0.5) * 7.99)]).join('') : '';
  $('elapsed').textContent = mmss((job.ended || now) - job.started);
  const order = STAGES.map(s => s[0]).filter(s => job.is_url || s !== 'download');
  const at = job.status === 'done' ? order.length : order.indexOf(job.stage);
  $('stages').innerHTML = order.map((s, i) => {{
    const label = STAGES.find(x => x[0] === s)[1];
    const next = seen[order[i + 1]] || (job.ended || now);
    const took = seen[s] && i < at ? `<span class="t">${{mmss(next - seen[s])}}</span>` : '';
    if (i < at) return `<div class="done">[✓] ${{label}}${{took}}</div>`;
    if (i === at && live) return `<div class="now">[${{SPIN[frame % SPIN.length]}}] ${{label}}<span class="t">${{seen[s] ? mmss(now - seen[s]) : ''}}</span></div>`;
    return `<div>[ ] ${{label}}</div>`;
  }}).join('');
  const p = job.status === 'done' ? 100 : (job.progress || 0), cells = 36, full = Math.round(p / 100 * cells);
  const bar = '█'.repeat(full) + (full < cells ? (live && frame % 2 ? '▓' : '▒') : '') + '░'.repeat(Math.max(0, cells - full - 1));
  const msg = job.status === 'done' ? 'done. opening the report…' : (job.message || job.stage || job.status);
  $('meter').innerHTML = `${{bar}} ${{String(p).padStart(3)}}%  <span class="msg">${{esc(String(msg))}}</span>` + (live ? ' <span class="cursor">&nbsp;</span>' : '');
}}

async function refresh() {{
  try {{
    const [s, l] = await Promise.all([
      fetch('/api/status', {{ cache: 'no-store' }}).then(r => r.json()),
      fetch('/api/jobs/' + jid + '/log?n=300', {{ cache: 'no-store' }}).then(r => r.text()),
    ]);
    job = s.find(x => x.id === jid);
    // follow the log while the job runs; a finished job opens at the top
    const live = job && (job.status === 'queued' || job.status === 'running');
    const stick = live && innerHeight + scrollY >= document.body.scrollHeight - 40;
    $('log').innerHTML = l ? l.split('\\n').map(colour).join('\\n') : '(log empty)';
    if (stick) scrollTo(0, document.body.scrollHeight);
    if (!job) return;
    if (job.stage && !seen[job.stage]) seen[job.stage] = Date.now() / 1000;
    $('badge').textContent = job.status;
    $('badge').className = 'badge ' + job.status;
    $('pid').textContent = job.pid || '–';
    if (job.error) {{ $('error').textContent = job.error; $('error').hidden = false; }}
    paint();
    if (job.status === 'done' && job.report_url) setTimeout(() => location.href = job.report_url, 1400);
    if (job.status !== 'queued' && job.status !== 'running') clearInterval(timer);
  }} catch (e) {{ /* server restarting; try again next tick */ }}
}}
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
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=CODE_ROOT, capture_output=True,
                              text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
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
    data = "~" + data[len(home):] if data.startswith(home) else data
    lines = [
        f"cipher {APP_VERSION}" + (f" · {GIT_SHA}" if GIT_SHA else ""),
        f"python {platform.python_version()} · {sys.platform} {platform.machine()}",
        f"127.0.0.1:{port} · pid {os.getpid()}",
        data,
        f"{n_songs} song{'s' if n_songs != 1 else ''} · {files:,} file{'s' if files != 1 else ''} · {_fmt_size(size)}",
    ]
    return html.escape("\n".join(lines))


def render_homepage(port: int = 8765) -> str:
    songs = list_songs()
    jobs = _refresh_jobs()
    active_jobs = [j for j in jobs if j.get("status") in ACTIVE_STATUSES]
    # Keep the latest result for each source. A successful retry should replace
    # its earlier failures instead of leaving a wall of duplicate rows.
    seen_sources = {
        j.get("source_key") or _source_key(j.get("src", j.get("url", "")))
        for j in active_jobs
    }
    done_recent = []
    for job in reversed(jobs):
        if job.get("status") in ACTIVE_STATUSES:
            continue
        source = job.get("source_key") or _source_key(job.get("src", job.get("url", "")))
        if source in seen_sources:
            continue
        seen_sources.add(source)
        done_recent.append(job)
        if len(done_recent) == 5:
            break

    song_cards = ""
    for s in songs:
        cover_html = (
            f'<img src="{html.escape(s["cover"], quote=True)}" alt="" loading="lazy">'
            if s["cover"]
            else '<div class="placeholder">♪</div>'
        )
        badges = ""
        if s["has_samples"]:
            badges += '<span class="badge">samples</span>'
        if s["has_lyrics"]:
            badges += '<span class="badge">lyrics</span>'
        # re-analyze form runs the existing local audio file again (no re-download)
        # `input` may be missing on legacy entries; in that case skip the button
        reanalyze_html = ""
        if s.get("input"):
            confirm = html.escape(json.dumps(f"Re-analyze {s['title']}? This replaces its sample set."), quote=True)
            reanalyze_html = (
                f'<form class="reanalyze" method="POST" action="/analyze" '
                f'onsubmit="return confirm({confirm});">'
                f'<input type="hidden" name="src" value="{html.escape(s["input"], quote=True)}">'
                f'<button type="submit" title="re-analyze (re-runs demucs + chops)">↻</button>'
                f'</form>'
            )
        song_cards += f"""
    <div class="song-card">
      <a class="song-link" href="{html.escape(s['report'], quote=True)}">
        <div class="cover">{cover_html}</div>
        <div class="meta">
          <div class="title">{html.escape(s['title'])}</div>
          <div class="stats"><span>{html.escape(_sharp(s['key']))}</span><span>{s['bpm']:.0f} bpm</span><span>{_fmt_mss(s['duration'])}</span></div>
          <div class="badges">{badges}</div>
        </div>
      </a>
      {reanalyze_html}
    </div>"""

    jobs_html = ""
    if active_jobs or done_recent:
        titles = {s["slug"]: s["title"] for s in songs}
        status_cls = {"queued": "running", "running": "running", "done": "ok", "error": "err", "interrupted": "orphan"}

        def render_card(j: dict) -> str:
            elapsed = int((j.get("ended") or time.time()) - j["started"])
            cls = status_cls.get(j["status"], "")
            name = titles.get(j.get("slug") or "") or str(j["url"])
            live = j["status"] in ACTIVE_STATUSES
            meta = (html.escape(str(j.get("message") or j.get("stage") or j["status"])) if live
                    else f'{html.escape(j["status"])} · {elapsed}s')
            progress = (f'<div class="job-progress"><span style="width:{int(j.get("progress", 0) or 0)}%"></span></div>'
                        if live else "")
            # a failed job keeps its last log lines in the tooltip, so the cause is a hover away
            tip = _tail(Path(j["log"]), 4) if j["status"] in ("error", "interrupted") else name
            href = _job_report_url(j) or f'/jobs/{j["id"]}'
            return (f'<a class="job-card {cls}" href="{html.escape(href, quote=True)}" title="{html.escape(tip, quote=True)}">'
                    f'<span class="job-name"><i class="job-dot"></i>{html.escape(name)}</span>'
                    f'<span class="job-meta">{meta}</span>{progress}</a>')

        cards = "".join(render_card(j) for j in [*active_jobs, *done_recent])
        jobs_html = f'<section class="jobs"><h2>Recent jobs</h2><div class="job-row">{cards}</div></section>'

    suggestion_cards = "".join(
        f'<form method="POST" action="/analyze">'
        f'<input type="hidden" name="url" value="{html.escape(url, quote=True)}">'
        f'<button type="submit"><span class="genre">{html.escape(genre)}</span>'
        f'<span class="song">{html.escape(title)}</span></button></form>'
        for genre, title, url in SUGGESTIONS
    )
    empty = (
        '<p class="empty">No songs yet. Paste a YouTube link, choose an audio file, or try one of these.</p>'
        f'<div class="suggestions">{suggestion_cards}</div>'
    ) if not songs else ""

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Cipher · music analysis library</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml;utf8,{FAVICON_SVG}">
<style>
  :root {{
    --paper:#fcfcfe; --paper-2:#f5f6fa; --paper-3:#eceef5;
    --ink:#16171d; --ink-soft:#545866; --ink-faint:#6e7280;
    --rule:#d9dce6; --rule-soft:#e8eaf1;
    --accent:#6a4fd8; --gold:#f2994a;
    --rainbow:linear-gradient(90deg,#ff8fab,#ffb86b,#ffe27a,#8fe3a1,#7cc8ff,#a99bff);
  }}
  *{{box-sizing:border-box}}
  html,body{{background:var(--paper);color:var(--ink);margin:0;font-family:'Instrument Sans',system-ui,sans-serif;font-size:16px;line-height:1.5;-webkit-font-smoothing:antialiased}}
  body{{background-image:radial-gradient(ellipse at 15% 0%, rgba(242,153,74,0.05), transparent 55%),radial-gradient(ellipse at 85% 100%, rgba(106,79,216,0.03), transparent 55%);background-attachment:fixed}}
  .wrap{{max-width:1240px;margin:0 auto;padding:0.6rem 2.5rem 6rem}}

  /* MASTHEAD: wide, short animation plus a console readout */
  .mast{{display:flex;gap:1.4rem;align-items:center;height:84px;margin:0.4rem 0 1.4rem;border-bottom:1px solid var(--rule-soft)}}
  .mast-art{{flex:1;min-width:0;height:100%;display:block}}
  .mast-info{{margin:0;font:0.66rem/1.55 'JetBrains Mono',ui-monospace,monospace;color:var(--ink-soft);text-align:right;white-space:pre}}

  /* ANALYZE: the main thing to do here, so it leads the page */
  .new-form{{position:relative;margin:0.4rem 0 2.2rem;padding:1.8rem 2rem 1.5rem;border-radius:18px;border:2px solid transparent;
    background:linear-gradient(var(--paper),var(--paper)) padding-box,var(--rainbow) border-box;box-shadow:0 10px 40px -18px rgba(106,79,216,0.35)}}
  .new-form h2{{margin:0 0 0.2rem;font-family:'Fraunces',Georgia,serif;font-weight:400;font-size:2rem;letter-spacing:-0.02em;color:var(--ink)}}
  .new-form .sub{{margin:0 0 1.1rem;color:var(--ink-soft);font-size:0.98rem}}
  .new-form .row{{display:flex;gap:0.7rem;align-items:stretch}}
  .new-form input[type=url]{{flex:1;min-width:0;font-size:1.2rem;padding:0.85rem 1.1rem;border:1px solid var(--rule);background:var(--paper-2);color:var(--ink);border-radius:12px}}
  .new-form input[type=url]:focus{{outline:none;border-color:#a99bff;box-shadow:0 0 0 4px rgba(169,155,255,0.25);background:var(--paper)}}
  .new-form .go{{font:600 1rem/1 system-ui,sans-serif;padding:0 1.6rem;border:0;border-radius:12px;cursor:pointer;color:#16171d;background:var(--rainbow);background-size:160% 100%;transition:background-position 0.4s,transform 0.1s}}
  .new-form .go:hover{{background-position:100% 0}}
  .new-form .go:active{{transform:scale(0.98)}}
  .new-form .drop-row{{display:flex;align-items:center;gap:0.9rem;margin-top:0.9rem;padding:0.75rem 0.9rem;border:1.5px dashed var(--rule);border-radius:12px;color:var(--ink-soft);font-size:0.92rem}}
  .new-form .drop-row .or{{flex:1}}
  .new-form select{{font:0.8rem system-ui,sans-serif;padding:0.35rem 0.5rem;border:1px solid var(--rule);background:var(--paper);color:var(--ink);border-radius:8px}}

  /* JOBS: a quiet row of small cards */
  .jobs{{margin:0 0 2.4rem}}
  .jobs h2{{margin:0 0 0.5rem;font:0.68rem 'JetBrains Mono',monospace;text-transform:uppercase;letter-spacing:0.18em;color:var(--ink-faint);font-weight:400}}
  .job-row{{display:flex;gap:0.6rem;overflow-x:auto;padding-bottom:0.3rem;scrollbar-width:thin}}
  .job-card{{flex:0 0 14.5rem;display:flex;flex-direction:column;gap:0.25rem;padding:0.55rem 0.75rem;border:1px solid var(--rule-soft);border-radius:10px;background:var(--paper-2);color:var(--ink);text-decoration:none;font-size:0.82rem}}
  .job-card:hover{{border-color:#a99bff;background:var(--paper)}}
  .job-name{{display:flex;align-items:center;gap:0.45rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
  .job-dot{{flex:none;width:0.5rem;height:0.5rem;border-radius:50%;background:var(--ink-faint)}}
  .job-card.ok .job-dot{{background:#5cc98a}}
  .job-card.err .job-dot{{background:#e0645a}}
  .job-card.running .job-dot{{background:#a99bff;animation:job-pulse 1.2s ease-in-out infinite}}
  @keyframes job-pulse{{50%{{opacity:0.35}}}}
  .job-meta{{font:0.68rem 'JetBrains Mono',monospace;color:var(--ink-faint);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
  .job-progress{{height:3px;border-radius:2px;background:var(--rule-soft);overflow:hidden}}
  .job-progress span{{display:block;height:100%;background:var(--rainbow);transition:width 0.3s}}

  /* SONG GRID */
  .lib-head{{display:flex;align-items:baseline;justify-content:space-between;margin:3rem 0 1.2rem;border-top:1px solid var(--rule);padding-top:1rem}}
  .lib-head h2{{font-family:'Fraunces',Georgia,serif;font-weight:380;font-variation-settings:"opsz" 96;font-size:2.2rem;line-height:1;margin:0;color:var(--ink)}}
  .lib-head h2 em{{font-style:italic;color:var(--ink-soft);font-weight:340}}
  .lib-count{{font-family:'JetBrains Mono',monospace;font-size:0.72rem;text-transform:uppercase;letter-spacing:0.18em;color:var(--ink-faint)}}

  .songs{{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:1.4rem}}
  .song-card{{position:relative;display:flex;flex-direction:column;background:var(--paper-2);border:1px solid var(--rule);border-radius:6px;overflow:hidden;transition:transform 0.15s,border-color 0.15s,box-shadow 0.15s}}
  .song-card:hover{{transform:translateY(-3px);border-color:var(--ink-soft);box-shadow:4px 6px 0 rgba(0,0,0,0.04)}}
  .song-link{{display:flex;flex-direction:column;text-decoration:none;color:var(--ink)}}
  /* re-analyze button — small floating "↻" in the cover's top-right; only visible on hover */
  .reanalyze{{position:absolute;top:0.5rem;right:0.5rem;margin:0;opacity:0;transition:opacity 0.15s}}
  .song-card:hover .reanalyze,.reanalyze:focus-within{{opacity:1}}
  .reanalyze button{{font-family:'JetBrains Mono',monospace;font-size:0.95rem;width:1.9rem;height:1.9rem;line-height:1;border:1px solid var(--rule);background:rgba(251,250,247,0.92);color:var(--ink-soft);border-radius:50%;cursor:pointer;backdrop-filter:blur(4px)}}
  .reanalyze button:hover{{background:var(--paper);color:var(--accent);border-color:var(--accent)}}
  .cover{{aspect-ratio:1/1;background:var(--paper-3);position:relative;overflow:hidden}}
  .cover img{{width:100%;height:100%;object-fit:cover;display:block}}
  .placeholder{{display:flex;align-items:center;justify-content:center;width:100%;height:100%;font-family:'Fraunces',Georgia,serif;font-size:3rem;color:var(--ink-faint);font-style:italic}}
  .meta{{padding:0.9rem 1rem 1rem}}
  .title{{font-family:'Fraunces',Georgia,serif;font-style:italic;font-weight:420;font-size:1.05rem;line-height:1.25;color:var(--ink);overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;min-height:2.6em}}
  .stats{{display:flex;gap:0.7rem;margin-top:0.5rem;font-family:'JetBrains Mono',monospace;font-size:0.7rem;color:var(--ink-soft);text-transform:uppercase;letter-spacing:0.08em}}
  .badges{{display:flex;gap:0.3rem;margin-top:0.45rem}}
  .badge{{font-family:'JetBrains Mono',monospace;font-size:0.6rem;text-transform:uppercase;letter-spacing:0.14em;color:var(--ink-faint);border:1px solid var(--rule);padding:1px 6px;border-radius:2px}}

  .empty{{text-align:center;padding:2rem 1rem 1.2rem;font-family:'Fraunces',Georgia,serif;font-style:italic;color:var(--ink-soft);font-size:1.1rem}}
  .suggestions{{display:grid;grid-template-columns:repeat(auto-fill,minmax(15rem,1fr));gap:0.7rem;margin:0 0 3rem}}
  .suggestions button{{width:100%;height:100%;text-align:left;background:var(--paper-2);border:1px solid var(--rule);border-radius:6px;padding:0.9rem 1rem;cursor:pointer;display:flex;flex-direction:column;gap:0.3rem;color:var(--ink)}}
  .suggestions button:hover{{border-color:var(--accent);background:var(--paper)}}
  .suggestions .genre{{font:0.66rem 'JetBrains Mono',monospace;text-transform:uppercase;letter-spacing:0.18em;color:hsl(var(--h),60%,45%)}}
  .suggestions form:nth-child(6n+1){{--h:340}} .suggestions form:nth-child(6n+2){{--h:25}} .suggestions form:nth-child(6n+3){{--h:45}}
  .suggestions form:nth-child(6n+4){{--h:140}} .suggestions form:nth-child(6n+5){{--h:205}} .suggestions form:nth-child(6n){{--h:260}}
  .suggestions button{{border-top:3px solid hsl(var(--h),75%,72%)}}
  .suggestions .song{{font-family:'Fraunces',Georgia,serif;font-size:1.05rem}}
  .new-form .file-pick{{font:600 0.88rem system-ui,sans-serif;border:1px solid var(--rule);background:var(--paper-2);color:var(--ink);padding:0.45rem 0.9rem;border-radius:999px;cursor:pointer;white-space:nowrap}}
  .new-form .file-pick:hover{{border-color:#a99bff;background:var(--paper)}}
  .new-form.drop .drop-row{{border-color:#a99bff;background:rgba(169,155,255,0.1);color:var(--ink)}}
  .new-form.busy{{opacity:0.7;pointer-events:none}}
  .new-form .upload-status{{margin-top:0.7rem;font:0.85rem system-ui,sans-serif;color:var(--accent)}}
  @media (max-width:720px){{
    html,body{{font-size:15px}}
    .wrap{{padding:1rem 1rem 4rem}}
    .mast{{height:60px;gap:0.8rem}}
    .mast-info{{font-size:0.58rem}}
    .new-form{{margin:0.75rem 0 2rem;padding:1.1rem}}
    .new-form h2{{font-size:1.5rem}}
    .new-form .row{{flex-direction:column;gap:0.55rem}}
    .new-form input[type=url]{{width:100%;font-size:1rem;padding:0.75rem 0.85rem}}
    .new-form .go{{min-height:46px}}
    .new-form .drop-row{{flex-wrap:wrap}}
    .job-card{{flex-basis:12rem}}
    .lib-head{{margin-top:2.2rem}}
    .lib-head h2{{font-size:1.8rem}}
    .lib-count{{display:none}}
    .songs{{grid-template-columns:1fr;gap:1rem}}
    .song-link{{display:grid;grid-template-columns:7.5rem 1fr}}
    .cover{{aspect-ratio:1/1}}
    .meta{{padding:0.85rem}}
  }}
</style>
</head><body>
<div class="wrap">

<header class="mast">
  <canvas class="mast-art" aria-hidden="true"></canvas>
  <pre class="mast-info">{_mast_info(port, len(songs))}</pre>
</header>

<main>
<form class="new-form" method="POST" action="/analyze">
  <h2>Analyze a song</h2>
  <p class="sub">Paste a YouTube link, or bring your own audio. Cipher splits it into stems and cuts samples.</p>
  <div class="row">
    <input type="url" name="url" placeholder="https://www.youtube.com/watch?v=…" required autofocus data-shortcut="url" aria-label="YouTube link">
    <button type="submit" class="go">Analyze</button>
  </div>
  <div class="drop-row">
    <label class="file-pick" title="Analyze an audio file from this computer">Choose a file…<input type="file" accept="audio/*,.webm,.mp4,.opus,.flac" hidden data-shortcut="file"></label>
    <span class="or">or drop one here: mp3, wav, flac, m4a…</span>
    <select name="profile" aria-label="Analysis profile" title="Quick skips lyrics and MIDI. Full adds MuScriptor.">
      <option value="standard">Standard</option>
      <option value="quick">Quick</option>
      <option value="full">Full</option>
    </select>
  </div>
  <div class="upload-status" role="status" hidden></div>
</form>

{jobs_html}

<div class="lib-head">
  <h2>Library<em> — {len(songs)} song{'s' if len(songs) != 1 else ''}</em></h2>
  <span class="lib-count">sorted by most recent</span>
</div>

{empty}
<div class="songs">{song_cards}</div>
</main>

</div>
<script>
  // refresh while jobs run so they show progress, but never over a URL being typed or an upload
  if ({('true' if active_jobs else 'false')}) setInterval(() => {{
    if (!document.querySelector('.new-form input[type=url]').value && !document.querySelector('.new-form.busy')) location.reload();
  }}, 5000);
</script>
<script>
// local files: the picker or a drop sends the file to /upload, which starts the job
(() => {{
  const form = document.querySelector('.new-form');
  const pick = form.querySelector('input[type=file]');
  const status = form.querySelector('.upload-status');
  async function upload(file) {{
    const profile = form.querySelector('select[name=profile]').value;
    status.hidden = false;
    status.textContent = 'Uploading ' + file.name + '…';
    form.classList.add('busy');
    try {{
      const r = await fetch('/upload?name=' + encodeURIComponent(file.name) + '&profile=' + encodeURIComponent(profile),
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
  const INK = '22,23,29';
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
      ctx.strokeStyle = `hsla(${{h}},78%,${{accent ? 55 : 62}}%,${{accent ? 0.9 : 0.22 + 0.25 * (1 - Math.abs(v) * 2)}})`;
      ctx.stroke();
      if (accent) {{
        const x = ((t * 0.035 + i * 0.37) % 1) * W;
        ctx.fillStyle = `hsl(${{h}},78%,52%)`;
        ctx.beginPath();
        ctx.arc(x, y(x), 2.4, 0, Math.PI * 2);
        ctx.fill();
      }}
    }}

    if (!reduced) requestAnimationFrame(draw);
  }}

  resize();
  window.addEventListener('resize', () => {{ resize(); if (reduced) draw(); }});
  draw();
}})();
</script>
</body></html>"""


def _aggregate_samples() -> dict:
    """Walk analysis/*/samples/index.json and collect every sample row into one list.
    Each row gets `song_slug` + a serveable `audio_url` so the browser can preview directly."""
    rows: list[dict] = []
    for idx_path in sorted((ROOT / "analysis").glob("*/samples/index.json")):
        song_slug = idx_path.parent.parent.name
        try:
            data = json.loads(idx_path.read_text())
        except Exception:
            continue
        samples = data.get("samples", [])
        # Old analyses retain their large raw corpus on disk. Show only their
        # curated highlights here. New analyses already have a small strategy set.
        if not data.get("strategy"):
            highlights_path = idx_path.parent / "highlights" / "highlights.json"
            if highlights_path.exists():
                try:
                    samples = json.loads(highlights_path.read_text()).get("picks", samples)
                except (OSError, json.JSONDecodeError):
                    pass
        for e in samples:
            # one malformed row (e.g. a highlights pick without `file`) must not 500 the whole list
            if not isinstance(e, dict) or not isinstance(e.get("file"), str):
                continue
            row = dict(e)
            row["song_slug"] = song_slug
            row["audio_url"] = f"/analysis/{song_slug}/samples/{e['file']}"
            rows.append(row)
    # collect facet values for filter UI
    songs = sorted({r["song_slug"] for r in rows})
    stems = sorted({r.get("stem", "") for r in rows if r.get("stem")})
    modes = sorted({r.get("mode", "") for r in rows if r.get("mode")})
    return {"n": len(rows), "songs": songs, "stems": stems, "modes": modes, "samples": rows}


def library_json() -> dict:
    """Every analysed song with the URLs and counts a native client needs, plus the data
    root so it can find sample files on disk (it runs on the same machine)."""
    counts: dict[str, int] = {}
    for row in _aggregate_samples()["samples"]:
        counts[row["song_slug"]] = counts.get(row["song_slug"], 0) + 1
    songs = []
    for s in list_songs():
        slug = s["slug"]
        report = ROOT / "analysis" / slug / "report.html"
        songs.append({
            "slug": slug, "title": s["title"], "key": s["key"], "bpm": s["bpm"], "duration": s["duration"],
            "cover_url": "/" + quote(s["cover"]) if s["cover"] else None,
            "report_url": "/" + quote(s["report"]) if report.is_file() else None,
            "samples": counts.get(slug, 0), "has_lyrics": s["has_lyrics"], "added": s["mtime"],
        })
    return {"root": str(ROOT), "songs": songs}


def render_samples_browser() -> str:
    """Self-contained HTML page: fetches /api/samples on load, renders a filterable table
    with audio previews. All JS is inline so there's no build step."""
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Samples · Cipher</title>
<style>
  body { font: 13px/1.4 system-ui, sans-serif; margin: 0; padding: 0 0 76px; background: #fafafa; color: #222; overflow-x:hidden; }
  main { padding: 16px 16px 0; }  /* padding lives here so the shared nav bar spans the full width */
  h1 { font-size: 16px; margin: 0 0 12px; }
  .filters { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; padding: 8px 12px; background: #fff; border: 1px solid #ddd; border-radius: 6px; margin-bottom: 12px; position: sticky; top: var(--cx-bar, 0px); z-index: 10; }
  .filters label { display: inline-flex; gap: 4px; align-items: center; font-size: 12px; color: #555; }
  .filters select, .filters input { font: inherit; padding: 2px 4px; border: 1px solid #ccc; border-radius: 3px; }
  table { width: 100%; border-collapse: collapse; background: #fff; font-size: 12px; }
  th, td { text-align: left; padding: 4px 8px; border-bottom: 1px solid #eee; white-space: nowrap; }
  th { background: #f0f0f0; cursor: pointer; user-select: none; position: sticky; top: calc(var(--filters-h, 60px) + var(--cx-bar, 0px)); z-index: 5; }
  th.sorted { color: #06f; }
  td.num { font-variant-numeric: tabular-nums; text-align: right; }
  .preview { min-width:42px; min-height:36px; border:1px solid #aaa; background:#fff; border-radius:999px; cursor:pointer; }
  .preview.playing { background:#6a4fd8; color:#fff; border-color:#6a4fd8; }
  #playerbar { position:fixed; left:12px; right:12px; bottom:10px; z-index:30; display:flex; gap:10px; align-items:center; padding:8px 12px; background:#16171d; color:#fff; border-radius:8px; box-shadow:0 4px 18px #0004; }
  #playerbar audio { width:min(520px,70vw); height:34px; }
  #now { overflow:hidden; white-space:nowrap; text-overflow:ellipsis; flex:1; }
  .score-bar { display: inline-block; height: 10px; background: linear-gradient(90deg, #fc6, #6c6); border-radius: 2px; vertical-align: middle; margin-right: 4px; }
  tr:hover td { background: #f7f9ff; }
  .count { color: #595959; font-size: 11px; }
  .stem-drums { color: #c33; } .stem-bass { color: #06c; } .stem-vocals { color: #639; }
  .stem-guitar { color: #c60; } .stem-piano { color: #393; } .stem-other { color: #666; }
  .icon-btn { display: inline-flex; align-items: center; justify-content: center; width: 22px; height: 22px; border: 1px solid #ccc; border-radius: 3px; background: #fff; color: #555; text-decoration: none; cursor: pointer; font-size: 12px; }
  .icon-btn:hover { background: #eef; color: #06f; border-color: #06f; }
  .info-pop { position: fixed; z-index: 50; max-width: 460px; max-height: 60vh; overflow: auto; background: #fff; border: 1px solid #ccc; border-radius: 6px; padding: 10px 12px; box-shadow: 0 6px 24px rgba(0,0,0,0.18); font: 11px/1.4 ui-monospace, Menlo, monospace; white-space: pre-wrap; }
  .info-pop h4 { margin: 0 0 4px; font: 600 12px/1.2 -apple-system, sans-serif; color: #333; }
  .info-pop .kv { display: grid; grid-template-columns: max-content 1fr; gap: 2px 10px; }
  .info-pop .kv b { font-weight: 500; color: #666; }
  .info-pop .kv span { color: #222; word-break: break-word; }
  @media (max-width: 700px) {
    main { padding:10px 8px 0; }
    .filters { position:static; gap:8px; padding:10px; }
    .filters label { min-height:36px; min-width:0; }
    .filters select { max-width:210px; }
    .filters label:first-child { width:100%; }
    .filters label:first-child select { width:calc(100% - 38px); max-width:none; }
    table { table-layout:fixed; }
    th,td { padding:6px 4px; overflow:hidden; text-overflow:ellipsis; }
    th { top:var(--cx-bar, 0px); }
    th:nth-child(n+9),td:nth-child(n+9),th:nth-child(3),td:nth-child(3),th:nth-child(16),td:nth-child(16) { display:none; }
    th:nth-child(1),td:nth-child(1) { width:50px; }
    th:nth-child(2),td:nth-child(2) { width:34px; }
    th:nth-child(4),td:nth-child(4) { width:30%; }
    .score-bar { display:none; }
    #playerbar audio { width:56vw; }
  }
</style></head>
<body>
<main>
<h1>Samples <span class="count" id="count"></span></h1>
<div class="filters">
  <label>song <select id="f-song" data-shortcut="filter"><option value="">all</option></select></label>
  <label>stem <select id="f-stem"><option value="">all</option></select></label>
  <label>mode <select id="f-mode"><option value="">all</option></select></label>
  <label>min score <input id="f-score" type="number" step="0.01" min="0" max="1" value="0" style="width: 60px"></label>
  <label>max len <input id="f-maxlen" type="number" step="0.1" min="0" value="" placeholder="any" style="width: 60px"></label>
  <label><input id="f-exemplars" type="checkbox"> exemplars only</label>
  <label><input id="f-downbeats" type="checkbox"> has downbeats</label>
  <label>sort <select id="f-sort">
    <option value="score">score</option>
    <option value="transient_quality">transient_quality</option>
    <option value="tail_quality">tail_quality</option>
    <option value="novelty">novelty</option>
    <option value="loudness">loudness</option>
    <option value="dur_sec">duration</option>
    <option value="bpm">bpm</option>
  </select></label>
  <label>limit <input id="f-limit" type="number" value="40" min="10" max="200" style="width: 60px"></label>
</div>
<table id="t">
  <thead><tr>
    <th scope="col" data-k="audio">▶</th>
    <th scope="col" data-k="dl" title="download">⬇</th>
    <th scope="col" data-k="info" title="full metadata">ⓘ</th>
    <th scope="col" data-k="song_slug">song</th>
    <th scope="col" data-k="stem">stem</th>
    <th scope="col" data-k="mode">mode</th>
    <th scope="col" data-k="score" class="num">score</th>
    <th scope="col" data-k="dur_sec" class="num">len</th>
    <th scope="col" data-k="bpm" class="num">bpm</th>
    <th scope="col" data-k="key">key</th>
    <th scope="col" data-k="section">sec</th>
    <th scope="col" data-k="transient_quality" class="num">tq</th>
    <th scope="col" data-k="tail_quality" class="num">tail</th>
    <th scope="col" data-k="novelty" class="num">nov</th>
    <th scope="col" data-k="dup">dup</th>
    <th scope="col" data-k="file">file</th>
  </tr></thead>
  <tbody id="tb"></tbody>
</table>
<div id="info-pop" class="info-pop" style="display:none"></div>
</main>
<footer id="playerbar"><span id="now">Choose a sample</span><audio id="player" controls preload="none"></audio></footer>
<script>
// the filters wrap onto more lines on narrow windows; keep the sticky table header just below them
new ResizeObserver(([e]) => document.body.style.setProperty('--filters-h', e.target.offsetHeight + 'px'))
  .observe(document.querySelector('.filters'));
let DATA = null;
async function load() {
  const r = await fetch('/api/samples');
  DATA = await r.json();
  DATA.samples.forEach((s, i) => s._i = i);  // stable index for info popover
  ['song','stem','mode'].forEach(k => {
    const sel = document.getElementById('f-'+k);
    (DATA[k+'s']||[]).forEach(v => {
      const o = document.createElement('option'); o.value=v; o.textContent=v;
      sel.appendChild(o);
    });
  });
  refresh();
}
function num(v, d=2) { return (v==null||isNaN(v)) ? '' : Number(v).toFixed(d); }
function refresh() {
  const song = document.getElementById('f-song').value;
  const stem = document.getElementById('f-stem').value;
  const mode = document.getElementById('f-mode').value;
  const minS = parseFloat(document.getElementById('f-score').value) || 0;
  const maxL = parseFloat(document.getElementById('f-maxlen').value);
  const exem = document.getElementById('f-exemplars').checked;
  const db = document.getElementById('f-downbeats').checked;
  const sortK = document.getElementById('f-sort').value;
  const limit = parseInt(document.getElementById('f-limit').value) || 40;
  let rows = DATA.samples.filter(r => {
    if (song && r.song_slug !== song) return false;
    if (stem && r.stem !== stem) return false;
    if (mode && r.mode !== mode) return false;
    if ((r.score||0) < minS) return false;
    if (!isNaN(maxL) && (r.dur_sec||0) > maxL) return false;
    if (exem && !r.dup_cluster_size && !(r.mode === 'oneshot')) {/* keep all non-oneshots */}
    if (exem && r.mode === 'oneshot' && r.dup_cluster_size === undefined && r.representative_of === undefined) {
      // exemplars are either cluster reps OR singletons not in any cluster.
      // post-dedup, every survivor is an exemplar — so this filter only matters for raw uncurated views.
    }
    if (db && !(r.downbeats_in_sample && r.downbeats_in_sample.length)) return false;
    return true;
  });
  rows.sort((a,b) => (b[sortK]||0) - (a[sortK]||0));
  rows = rows.slice(0, limit);
  document.getElementById('count').textContent = `${rows.length} of ${DATA.samples.length}`;
  const tb = document.getElementById('tb');
  tb.innerHTML = '';
  for (const r of rows) {
    const tr = document.createElement('tr');
    const widthScore = Math.max(2, Math.round((r.score||0) * 60));
    // download filename: <song>_<stem>_<mode>_<basename> — keeps it identifiable on disk
    const base = (r.file||'').split('/').pop();
    const dlName = `${r.song_slug}_${r.stem||'x'}_${r.mode||'x'}_${base}`;
    tr.innerHTML = `
      <td><button class="preview" data-src="${r.audio_url}" data-name="${r.song_slug} · ${r.stem || ''}" aria-label="play ${r.song_slug} ${r.stem || ''}">▶</button></td>
      <td><a class="icon-btn" href="${r.audio_url}" download="${dlName}" title="download ${dlName}">⬇</a></td>
      <td><button class="icon-btn" data-i="${r._i}" title="show all metadata">ⓘ</button></td>
      <td title="${r.song_slug}">${r.song_slug.slice(0,32)}</td>
      <td class="stem-${r.stem}">${r.stem||''}</td>
      <td>${r.mode||''}${r.bars?'·'+r.bars+'b':''}</td>
      <td class="num"><span class="score-bar" style="width:${widthScore}px"></span>${num(r.score,3)}</td>
      <td class="num">${num(r.dur_sec)}s</td>
      <td class="num">${num(r.bpm,0)}</td>
      <td>${r.key||''}</td>
      <td>${r.section||''}</td>
      <td class="num">${num(r.transient_quality)}</td>
      <td class="num">${num(r.tail_quality)}</td>
      <td class="num">${num(r.novelty)}</td>
      <td class="num" title="${(r.representative_of||[]).join('\\n')}">${r.dup_cluster_size?'·'+r.dup_cluster_size:''}</td>
      <td><a href="${r.audio_url}" target="_blank">${r.file}</a></td>`;
    tb.appendChild(tr);
  }
}
// info popover: full metadata dump for a single row, anchored to the (i) button
const pop = document.getElementById('info-pop');
function fmtVal(v) {
  if (v === null || v === undefined) return '';
  if (typeof v === 'number') return Number.isInteger(v) ? String(v) : v.toFixed(4).replace(/0+$/,'').replace(/\\.$/,'');
  if (Array.isArray(v)) return v.length <= 6 ? v.map(fmtVal).join(', ') : `[${v.length} items]`;
  if (typeof v === 'object') return JSON.stringify(v);
  return String(v);
}
function showInfo(idx, anchor) {
  const r = DATA.samples[idx];
  // group keys by category for legibility
  const groups = {
    'provenance': ['song_slug','stem','mode','bars','grid','file','source_file','source_song','section'],
    'timing': ['start_sec','dur_sec','start_sample','end_sample','sr','bpm','bar_count_float','key','key_confidence'],
    'audio stats': ['peak_dbfs','rms_dbfs','attack_db','tail_db','seam_delta_db','dc_offset','strength'],
    'score': ['score','transient_quality','tail_quality','loudness','length_fit','novelty','loop_repeat_score','loop_distinctiveness','loop_contrast','n_repeats'],
    'dedup': ['dup_cluster_size','representative_of','loopable_variant'],
    'cues': ['downbeats_in_sample'],
  };
  let html = '';
  for (const [g, keys] of Object.entries(groups)) {
    const rows = keys.filter(k => r[k] !== undefined && r[k] !== null && r[k] !== '').map(k => `<b>${k}</b><span>${fmtVal(r[k])}</span>`).join('');
    if (rows) html += `<h4>${g}</h4><div class="kv">${rows}</div>`;
  }
  pop.innerHTML = html + `<h4 style="margin-top:8px">raw json</h4><div style="font-size:10px;color:#555">${JSON.stringify(r, (k,v) => k.startsWith('_')?undefined:v, 2)}</div>`;
  const rect = anchor.getBoundingClientRect();
  pop.style.display = 'block';
  pop.style.left = Math.min(rect.left, window.innerWidth - 480) + 'px';
  pop.style.top = Math.min(rect.bottom + 4, window.innerHeight - 100) + 'px';
}
document.addEventListener('click', e => {
  const preview = e.target.closest('button.preview');
  if (preview) {
    const player = document.getElementById('player');
    document.querySelectorAll('.preview.playing').forEach(b => b.classList.remove('playing'));
    if (player.dataset.src === preview.dataset.src && !player.paused) {
      player.pause();
      return;
    }
    player.src = preview.dataset.src;
    player.dataset.src = preview.dataset.src;
    document.getElementById('now').textContent = preview.dataset.name;
    preview.classList.add('playing');
    player.play().catch(() => {});
    return;
  }
  const btn = e.target.closest('button[data-i]');
  if (btn) { showInfo(parseInt(btn.dataset.i), btn); e.stopPropagation(); return; }
  if (!pop.contains(e.target)) pop.style.display = 'none';
});
const clearPlaying = () => document.querySelectorAll('.preview.playing').forEach(b => b.classList.remove('playing'));
document.getElementById('player').addEventListener('ended', clearPlaying);
// Esc (see ui_common) pauses the player
addEventListener('cipher:stop', clearPlaying);
document.querySelectorAll('.filters select, .filters input').forEach(el => {
  el.addEventListener('input', refresh);
  el.addEventListener('change', refresh);
});
load();
</script>
</body></html>"""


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
            "default-src 'self'; script-src 'self' 'unsafe-inline' https://unpkg.com; "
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

    def _digitakt_post(self, length: int) -> None:
        import digitakt  # lazy: pulls in librosa
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = None
        if not isinstance(data, dict):
            self._send_json(400, {"error": "Request body must be a JSON object"})
            return
        try:
            if self.path == "/api/digitakt/pack":
                items = data.get("items")
                if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                    raise ValueError("items must be a list of {song, file}")
                pack = digitakt.build_pack(str(data.get("name") or ""), items, str(data.get("model") or ""),
                                           ROOT / "analysis", ROOT / "exports")
                pack["zip_url"] = "/exports/" + quote(pack["zip"])
                self._send_json(200, pack)
                return
            device = digitakt.find_device()["device"]
            if device is None:
                self._send_json(409, {"error": "No Digitakt found. Connect it over USB and close Elektron Transfer."})
                return
            self._send_json(200, digitakt.send_pack(str(data.get("pack") or ""), device["id"], ROOT / "exports"))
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
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def do_GET(self):
        if not self._host_allowed():
            self.send_error(403, "Unexpected Host header")
            return
        if self.path == "/" or self.path.startswith("/?"):
            html = render_homepage(port=self.port)
            # nav bar plus the HMR poll, like every other page
            html = _with_chrome(html, "Library")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))
            return
        if self.path.split("?", 1)[0] == "/api/status":
            jobs = _refresh_jobs()
            public_jobs = [
                {key: value for key, value in job.items()
                 if key not in {"src", "log", "events", "traceback"}}
                | {"report_url": _job_report_url(job)}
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
            html = _with_chrome(render_job_log(job), f"job {jid}")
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
            paths = [CODE_ROOT / "analyze.py", CODE_ROOT / "serve.py", CODE_ROOT / "chop.py",
                     CODE_ROOT / "report_template.html", CODE_ROOT / "digitakt.html"]
            mt = max((p.stat().st_mtime for p in paths if p.exists()), default=0)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(json.dumps({"mtime": mt}).encode())
            return
        # report.html: regenerate if stale, then inject the HMR poll script. `?embed=1` skips
        # the nav bar and HMR poll, for the native app, which shows reports inside its own window.
        url = urlsplit(self.path)
        if url.path.startswith("/analysis/") and url.path.endswith("/report.html"):
            self._maybe_regenerate_report()
            if self._serve_report_with_hmr(bare=parse_qs(url.query).get("embed") == ["1"]):
                return
        if self.path == "/api/library":
            self._send_json(200, library_json())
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
            html = _with_chrome(render_samples_browser(), "Samples").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html)
            return
        if self.path == "/digitakt":
            html = (Path(__file__).parent / "digitakt.html").read_text()
            body = _with_chrome(html, "Digitakt").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/digitakt/samples":
            import digitakt  # lazy: pulls in librosa
            rows, titles = [], {}
            for row in _aggregate_samples()["samples"]:
                slug = row["song_slug"]
                if slug not in titles:
                    titles[slug] = digitakt.song_title(ROOT / "analysis", slug, for_files=False)
                loop = digitakt.loop_plan(row)
                rows.append({k: row.get(k) for k in ("song_slug", "file", "audio_url", "stem", "mode", "dur_sec",
                                                     "bpm", "key", "section")}
                            | {"song_title": titles[slug], "label": digitakt.label(row, loop), "loop": bool(loop)})
            self._send_json(200, {"samples": rows})
            return
        if self.path == "/api/digitakt/status":
            import digitakt
            self._send_json(200, digitakt.find_device())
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

    def _serve_report_with_hmr(self, bare: bool = False) -> bool:
        report_path = self._safe_static_path()
        if report_path is None or report_path.name != "report.html" or not report_path.is_file():
            return False
        try:
            html = report_path.read_text()
        except Exception:
            return False
        if not bare:
            try:
                title = display_title(Path(json.loads((report_path.parent / "analysis.json").read_text())["input"]).stem)
            except (OSError, ValueError, KeyError):
                title = report_path.parent.name
            html = _with_chrome(html, title)
        else:
            # embedded in the native app: no nav bar, but still hide the in-page brand
            html = re.sub(r"<html\b", '<html data-shell="desktop"', html, count=1)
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
                    print(f"  [hmr] {rel} regenerated in {time.perf_counter()-t_total:.2f}s (reload={t_reload*1000:.0f}ms, render={t_render*1000:.0f}ms)")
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
        if self.path in ("/api/digitakt/pack", "/api/digitakt/send"):
            self._digitakt_post(length)
            return
        body = self.rfile.read(length).decode("utf-8", errors="replace")
        if self.path == "/api/samples/more":
            self._post_more_samples(body)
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
        self._redirect_to_job(_queue_job(src, is_url, profile))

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
        self._send_json(200, {"job": f"/jobs/{_queue_job(str(dest.resolve()), False, profile)}"})

    def _post_more_samples(self, body: str) -> None:
        """Cut more samples for one song (see more_samples.py). Runs in the request, one at a
        time, since each cut rewrites the song's sample index; a click takes a few seconds."""
        try:
            params = json.loads(body)
            if not isinstance(params, dict):
                raise ValueError("Expected a JSON object")
            from more_samples import add_samples  # lazy: pulls in librosa
            with MORE_SAMPLES_LOCK:
                rows = add_samples(str(params.get("song", "")), str(params.get("action", "")),
                                   stem=params.get("stem"), file=params.get("file"))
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
        stale = [p for p in ROOT.glob("analysis/*/report.html")
                 if p.stat().st_mtime < _report_sources_mtime(p.parent)]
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
    print(f"  [refresh] done in {time.perf_counter()-t0:.1f}s")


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
