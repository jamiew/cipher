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
    """Job viewer: a native header with the stage checklist and progress, over a console
    log. While the job runs it polls /api/status for the stage and progress, and the log
    tail; on success it jumps to the song's report."""
    log_path = Path(job["log"])
    log_label = log_path.relative_to(ROOT) if log_path.is_relative_to(ROOT) else log_path
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>job {job['id']} · {html.escape(str(job['url']))}</title>
<style>
  :root {{
    color-scheme:light dark;
    --paper:#fcfcfe; --paper-2:#f5f6fa; --paper-3:#eceef5;
    --ink:#16171d; --ink-soft:#545866; --ink-faint:#6e7280;
    --rule:#d9dce6; --rule-soft:#e8eaf1;
    --accent:#6a4fd8; --accent-2:#d6488a; --gold:#f2994a; --gold-soft:#fdf0e3;
    --ok:#28a745; --bad:#e0453a;
    --ui:-apple-system,BlinkMacSystemFont,system-ui,'Segoe UI',sans-serif;
    /* the log is a console, so it keeps dark console colours in both modes */
    --con-bg:#1c1d22; --con-ink:#ececf1; --con-dim:#8a8e9b; --con-bad:#ff7b72; --con-step:#f08ab8; --con-arrow:#ffe27a;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --paper:#1c1d22; --paper-2:#24252c; --paper-3:#2c2e36;
      --ink:#ececf1; --ink-soft:#b0b3bf; --ink-faint:#8a8e9b;
      --rule:#3a3d48; --rule-soft:#2e3039;
      --accent:#a99bff; --accent-2:#f08ab8; --gold:#ffb86b; --gold-soft:#4a3d24;
      --ok:#8fe3a1; --bad:#ff7b72;
      --con-bg:#16171b;
    }}
  }}
  body {{ background:var(--con-bg); color:var(--ink); margin:0; font:13px/1.45 var(--ui); -webkit-font-smoothing:antialiased; }}
  header {{ padding:18px 24px 16px; border-bottom:1px solid var(--rule); background:var(--paper-2); color:var(--ink);
    display:grid; grid-template-columns:1fr auto; gap:4px 24px; }}
  .head {{ min-width:0; }}
  h1 {{ margin:0 0 3px; font:600 17px/1.3 var(--ui); overflow-wrap:anywhere; display:flex; align-items:center; gap:10px; }}
  .meta {{ font-size:12px; color:var(--ink-soft); font-variant-numeric:tabular-nums; }}
  .meta code {{ font:11.5px ui-monospace,Menlo,monospace; }}
  /* a small rainbow wordmark, the page's one flourish */
  .banner {{ margin:0; padding:0; font:700 7px/1.15 ui-monospace,Menlo,monospace; white-space:pre; align-self:start; opacity:0.85;
    background:linear-gradient(90deg,#ff8fab,#ffb86b,#ffe27a,#8fe3a1,#7cc8ff,#a99bff,#ff8fab); background-size:300% 100%;
    -webkit-background-clip:text; background-clip:text; color:transparent; animation:shimmer 6s linear infinite; }}
  @media (prefers-color-scheme: light) {{ .banner {{ filter:saturate(1.6) brightness(0.82); }} }}
  @keyframes shimmer {{ to {{ background-position:-300% 0; }} }}
  .badge {{ flex:none; padding:2px 9px; border-radius:999px; font:600 11px/1.4 var(--ui); text-transform:capitalize;
    color:var(--ink-soft); background:var(--paper-3); }}
  .badge.queued, .badge.running {{ color:var(--accent); background:color-mix(in srgb,var(--accent) 16%,transparent); }}
  .badge.done {{ color:var(--ok); background:color-mix(in srgb,var(--ok) 16%,transparent); }}
  .badge.error, .badge.interrupted {{ color:var(--bad); background:color-mix(in srgb,var(--bad) 16%,transparent); }}
  a {{ color:var(--accent); }}

  /* progress: a native-style determinate bar with a status line under it */
  .progress {{ grid-column:1 / -1; margin-top:12px; height:6px; border-radius:3px; background:var(--rule-soft); overflow:hidden; }}
  .progress span {{ display:block; height:100%; width:0; border-radius:3px; background:var(--accent); transition:width 0.4s ease; }}
  @supports (color:AccentColor) {{ html[data-shell="desktop"] .progress span {{ background:AccentColor; }} }}
  .progress.done span {{ background:var(--ok); }}
  .progress.failed span {{ background:var(--bad); }}
  /* still waiting for a first percentage: a soft sweep instead of an empty bar */
  .progress.waiting span {{ width:30% !important; animation:sweep 1.3s ease-in-out infinite; }}
  @keyframes sweep {{ from {{ transform:translateX(-100%); }} to {{ transform:translateX(340%); }} }}
  .status {{ grid-column:1 / -1; display:flex; gap:8px; font-size:12px; color:var(--ink-soft); font-variant-numeric:tabular-nums; }}
  .status #pct {{ color:var(--ink); font-weight:500; min-width:2.6em; }}

  /* stage checklist */
  .stages {{ grid-column:1 / -1; margin:12px 0 2px; padding:0; list-style:none; display:grid; grid-template-columns:repeat(auto-fill,minmax(190px,1fr)); gap:6px 20px; }}
  .stages li {{ display:flex; align-items:center; gap:8px; color:var(--ink-faint); white-space:nowrap; }}
  .stages li.done {{ color:var(--ink); }}
  .stages li.now {{ color:var(--ink); font-weight:500; }}
  .stages li.failed {{ color:var(--bad); font-weight:500; }}
  .stages .t {{ margin-left:auto; font-size:11px; color:var(--ink-faint); font-weight:400; font-variant-numeric:tabular-nums; }}
  .ic {{ flex:none; width:15px; height:15px; border-radius:50%; box-sizing:border-box; border:1.5px solid var(--rule); display:inline-flex; align-items:center; justify-content:center; }}
  .done .ic {{ border:0; background:var(--ok); }}
  .done .ic::after {{ content:""; width:7px; height:4px; margin-top:-2px; border:solid var(--paper); border-width:0 0 1.6px 1.6px; transform:rotate(-45deg); }}
  .now .ic {{ border-color:color-mix(in srgb,var(--accent) 25%,transparent); border-top-color:var(--accent); animation:spin 0.8s linear infinite; }}
  .failed .ic {{ border:0; background:var(--bad); color:var(--paper); font:700 10px/1 var(--ui); }}
  .failed .ic::after {{ content:"!"; }}
  @keyframes spin {{ to {{ transform:rotate(360deg); }} }}

  #error {{ grid-column:1 / -1; margin-top:10px; padding:8px 12px; border-radius:8px; background:color-mix(in srgb,var(--bad) 12%,transparent);
    color:var(--ink); font:12px/1.45 ui-monospace,Menlo,monospace; white-space:pre-wrap; }}
  pre#log {{ margin:0; padding:16px 24px 3rem; background:var(--con-bg); color:var(--con-ink); white-space:pre-wrap; word-wrap:break-word;
    font:13px/1.55 'JetBrains Mono',ui-monospace,Menlo,monospace; }}
  #log .arrow {{ color:var(--con-arrow); }}
  #log .step {{ color:var(--con-step); font-weight:700; }}
  #log .dim {{ color:var(--con-dim); }}
  #log .bad {{ color:var(--con-bad); }}
  @media (max-width:720px) {{ header {{ grid-template-columns:1fr; padding:14px 14px 12px; }} .banner {{ display:none; }} pre#log {{ padding:12px 14px 3rem; }} }}
</style></head><body>
<header>
  <div class="head">
    <h1><span class="badge" id="badge"></span>{html.escape(str(job['url']))}</h1>
    <div class="meta">Job <code>{job['id']}</code> · <span id="elapsed"></span> · PID <span id="pid">–</span> · Log <code>{html.escape(str(log_label))}</code></div>
  </div>
  <pre class="banner" aria-hidden="true">{html.escape(JOB_BANNER)}</pre>
  <ul class="stages" id="stages"></ul>
  <div class="progress" id="progress" role="progressbar" aria-valuemin="0" aria-valuemax="100"><span id="bar"></span></div>
  <div class="status"><span id="pct"></span><span id="msg"></span></div>
  <div class="error" id="error" hidden></div>
</header>
<pre id="log">loading…</pre>
<script>
const jid = {json.dumps(job['id'])};
const STAGES = {json.dumps(JOB_STAGES)};
const $ = (id) => document.getElementById(id);
// the spinner is a CSS animation; a negative delay keeps its phase steady when the list is redrawn
const spinDelay = () => `animation-delay:-${{((performance.now() / 1000) % 0.8).toFixed(3)}}s`;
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

// redrawn ~8 times a second so the timers and spinner stay current
function paint() {{
  frame++;
  if (!job) return;
  const live = job.status === 'queued' || job.status === 'running';
  const failed = job.status === 'error' || job.status === 'interrupted';
  const now = Date.now() / 1000;
  $('elapsed').textContent = mmss((job.ended || now) - job.started);
  const order = STAGES.map(s => s[0]).filter(s => job.is_url || s !== 'download');
  const at = job.status === 'done' ? order.length : order.indexOf(job.stage);
  $('stages').innerHTML = order.map((s, i) => {{
    const label = STAGES.find(x => x[0] === s)[1];
    const next = seen[order[i + 1]] || (job.ended || now);
    const took = seen[s] && i < at ? `<span class="t">${{mmss(next - seen[s])}}</span>` : '';
    if (i < at) return `<li class="done"><i class="ic"></i>${{label}}${{took}}</li>`;
    if (i === at && live) return `<li class="now"><i class="ic" style="${{spinDelay()}}"></i>${{label}}<span class="t">${{seen[s] ? mmss(now - seen[s]) : ''}}</span></li>`;
    if (i === at && failed) return `<li class="failed"><i class="ic"></i>${{label}}</li>`;
    return `<li><i class="ic"></i>${{label}}</li>`;
  }}).join('');
  const p = job.status === 'done' ? 100 : (job.progress || 0);
  $('progress').className = 'progress' + (job.status === 'done' ? ' done' : failed ? ' failed' : live && !p ? ' waiting' : '');
  $('progress').setAttribute('aria-valuenow', p);
  $('bar').style.width = p + '%';
  $('pct').textContent = p + '%';
  $('msg').textContent = job.status === 'done' ? 'Done. Opening the report…' : String(job.message || job.stage || job.status);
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
        n_jobs = len(active_jobs) + len(done_recent)
        jobs_html = (f'<section class="jobs"><div class="sec-head"><h2 class="small">Recent Jobs</h2>'
                     f'<span class="count">{n_jobs}</span></div><div class="job-row">{cards}</div></section>')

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
    color-scheme:light dark;
    --paper:#fcfcfe; --paper-2:#f5f6fa; --paper-3:#eceef5;
    --ink:#16171d; --ink-soft:#545866; --ink-faint:#6e7280;
    --rule:#d9dce6; --rule-soft:#e8eaf1;
    --accent:#6a4fd8; --accent-2:#d6488a; --gold:#f2994a; --gold-soft:#fdf0e3;
    --rainbow:linear-gradient(90deg,#ff8fab,#ffb86b,#ffe27a,#8fe3a1,#7cc8ff,#a99bff);
    /* page-local: text on an accent fill, and card shadows that read on both backgrounds */
    --on-accent:#fff;
    --card-shadow:0 1px 2px rgba(0,0,0,0.06),0 2px 8px rgba(0,0,0,0.04);
    --card-shadow-hover:0 2px 4px rgba(0,0,0,0.08),0 8px 24px rgba(0,0,0,0.08);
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
      --card-shadow-hover:0 2px 4px rgba(0,0,0,0.4),0 10px 28px rgba(0,0,0,0.4);
    }}
  }}
  *{{box-sizing:border-box}}
  html,body{{background:var(--paper);color:var(--ink);margin:0;font-family:var(--ui);font-size:13px;line-height:1.45;-webkit-font-smoothing:antialiased}}
  .wrap{{max-width:1240px;margin:0 auto;padding:0.6rem 2.5rem 6rem}}

  /* MASTHEAD: wide, short animation plus a console readout */
  .mast{{display:flex;gap:1.4rem;align-items:center;height:84px;margin:0.4rem 0 1.4rem;border-bottom:1px solid var(--rule-soft)}}
  .mast-art{{flex:1;min-width:0;height:100%;display:block}}
  .mast-info{{margin:0;font:10.5px/1.55 'JetBrains Mono',ui-monospace,Menlo,monospace;color:var(--ink-soft);text-align:right;white-space:pre}}

  /* ANALYZE: a grouped form, like a macOS settings pane. The rainbow edge is the one flourish. */
  .new-form{{position:relative;margin:0.4rem 0 2rem;padding:16px 18px 14px;border-radius:10px;border:1.5px solid transparent;
    background:linear-gradient(var(--paper-2),var(--paper-2)) padding-box,var(--rainbow) border-box;
    box-shadow:0 8px 32px -18px color-mix(in srgb,var(--accent) 55%,transparent)}}
  .new-form h2{{margin:0 0 2px;font:600 15px/1.3 var(--ui);color:var(--ink)}}
  .new-form .sub{{margin:0 0 12px;color:var(--ink-soft);font-size:12px}}
  .new-form .row{{display:flex;gap:8px;align-items:stretch}}
  .new-form input[type=url]{{flex:1;min-width:0;font:14px var(--ui);height:32px;padding:0 10px;border:1px solid var(--rule);background:var(--paper);color:var(--ink);border-radius:6px;box-shadow:inset 0 1px 1px rgba(0,0,0,0.04)}}
  .new-form input[type=url]::placeholder{{color:var(--ink-faint)}}
  .new-form input[type=url]:focus{{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 35%,transparent)}}
  .new-form .go{{font:500 13px/1 var(--ui);height:32px;padding:0 18px;border:0;border-radius:6px;cursor:pointer;color:var(--on-accent);background:var(--accent);
    box-shadow:0 1px 2px rgba(0,0,0,0.15),inset 0 1px 0 rgba(255,255,255,0.15);transition:filter 0.15s,transform 0.1s}}
  .new-form .go:hover{{filter:brightness(1.08)}}
  .new-form .go:active{{filter:brightness(0.92);transform:scale(0.98)}}
  /* in the desktop app use the user's system accent, where the web view knows it */
  @supports (color:AccentColor) {{
    html[data-shell="desktop"] .new-form .go{{background:AccentColor;color:AccentColorText}}
    html[data-shell="desktop"] .new-form input[type=url]:focus{{border-color:AccentColor;box-shadow:0 0 0 3px color-mix(in srgb,AccentColor 35%,transparent)}}
  }}
  .new-form .drop-row{{display:flex;align-items:center;gap:10px;margin-top:10px;padding:8px 10px;border:1px dashed var(--rule);border-radius:8px;color:var(--ink-soft);font-size:12px}}
  .new-form .drop-row .or{{flex:1}}
  .new-form select{{font:12px var(--ui);height:24px;padding:0 6px;border:1px solid var(--rule);background:var(--paper);color:var(--ink);border-radius:6px}}
  .new-form .file-pick{{font:500 12px var(--ui);border:1px solid var(--rule);background:var(--paper);color:var(--ink);padding:3px 10px;border-radius:6px;cursor:pointer;white-space:nowrap;box-shadow:0 1px 1px rgba(0,0,0,0.05)}}
  .new-form .file-pick:hover{{background:var(--paper-3)}}
  .new-form.drop .drop-row{{border-color:var(--accent);background:color-mix(in srgb,var(--accent) 10%,transparent);color:var(--ink)}}
  .new-form.busy{{opacity:0.7;pointer-events:none}}
  .new-form .upload-status{{margin-top:8px;font-size:12px;color:var(--accent)}}

  /* section headers, macOS style: a semibold title with a secondary count */
  .sec-head{{display:flex;align-items:baseline;gap:8px;margin:0 0 10px}}
  .sec-head h2{{margin:0;font:600 22px/1.2 var(--ui);letter-spacing:-0.01em;color:var(--ink)}}
  .sec-head h2.small{{font-size:15px}}
  .sec-head .count{{font-size:13px;color:var(--ink-faint)}}
  .sec-head .aside{{margin-left:auto;font-size:11px;color:var(--ink-faint)}}

  /* JOBS: small native list tiles */
  .jobs{{margin:0 0 2rem}}
  .job-row{{display:flex;gap:8px;overflow-x:auto;padding:2px 2px 6px;scrollbar-width:thin}}
  .job-card{{flex:0 0 14.5rem;display:flex;flex-direction:column;gap:3px;padding:8px 10px;border:1px solid var(--rule-soft);border-radius:8px;background:var(--paper-2);color:var(--ink);text-decoration:none;font-size:12px;box-shadow:0 1px 1px rgba(0,0,0,0.04)}}
  .job-card:hover{{background:var(--paper-3)}}
  .job-name{{display:flex;align-items:center;gap:6px;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
  .job-dot{{flex:none;width:8px;height:8px;border-radius:50%;background:var(--ink-faint)}}
  .job-card.ok .job-dot{{background:#34c759}}
  .job-card.err .job-dot{{background:#ff453a}}
  .job-card.running .job-dot{{background:var(--accent);animation:job-pulse 1.2s ease-in-out infinite}}
  @keyframes job-pulse{{50%{{opacity:0.35}}}}
  .job-meta{{font-size:11px;color:var(--ink-faint);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-variant-numeric:tabular-nums}}
  .job-progress{{height:3px;border-radius:2px;background:var(--rule-soft);overflow:hidden}}
  .job-progress span{{display:block;height:100%;background:var(--rainbow);transition:width 0.3s}}

  /* SONG GRID */
  .lib-head{{margin:2.4rem 0 12px}}
  .songs{{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:18px}}
  .song-card{{position:relative;display:flex;flex-direction:column;background:var(--paper-2);border:1px solid var(--rule-soft);border-radius:10px;overflow:hidden;box-shadow:var(--card-shadow);transition:transform 0.15s,box-shadow 0.15s}}
  .song-card:hover{{transform:translateY(-2px);box-shadow:var(--card-shadow-hover)}}
  .song-link{{display:flex;flex-direction:column;text-decoration:none;color:var(--ink)}}
  /* re-analyze button: a small floating "↻" in the cover's top-right, only visible on hover */
  .reanalyze{{position:absolute;top:8px;right:8px;margin:0;opacity:0;transition:opacity 0.15s}}
  .song-card:hover .reanalyze,.reanalyze:focus-within{{opacity:1}}
  .reanalyze button{{font:14px/1 var(--ui);width:26px;height:26px;border:1px solid var(--rule);background:color-mix(in srgb,var(--paper) 88%,transparent);color:var(--ink-soft);border-radius:50%;cursor:pointer;backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px)}}
  .reanalyze button:hover{{color:var(--accent);border-color:var(--accent)}}
  .cover{{aspect-ratio:1/1;background:var(--paper-3);position:relative;overflow:hidden}}
  .cover img{{width:100%;height:100%;object-fit:cover;display:block}}
  .placeholder{{display:flex;align-items:center;justify-content:center;width:100%;height:100%;font:40px var(--ui);color:var(--ink-faint)}}
  .meta{{padding:8px 10px 10px}}
  .title{{font:600 13px/1.3 var(--ui);color:var(--ink);overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;min-height:2.6em}}
  .stats{{display:flex;gap:8px;margin-top:3px;font-size:11px;color:var(--ink-soft);font-variant-numeric:tabular-nums}}
  .badges{{display:flex;gap:4px;margin-top:6px}}
  .badges:empty{{display:none}}
  .badge{{font-size:10px;font-weight:500;color:var(--ink-soft);background:var(--paper-3);padding:1px 6px;border-radius:4px}}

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
    .wrap{{padding:1rem 1rem 4rem}}
    .mast{{height:60px;gap:0.8rem}}
    .mast-info{{font-size:9px}}
    .new-form{{margin:0.75rem 0 2rem;padding:14px}}
    .new-form .row{{flex-direction:column;gap:8px}}
    .new-form input[type=url]{{flex:none;width:100%;height:38px}}
    .new-form .go{{min-height:38px}}
    .new-form .drop-row{{flex-wrap:wrap}}
    .job-card{{flex-basis:12rem}}
    .lib-head{{margin-top:2rem}}
    .sec-head .aside{{display:none}}
    .songs{{grid-template-columns:1fr;gap:12px}}
    .song-link{{display:grid;grid-template-columns:6.5rem 1fr}}
    .cover{{aspect-ratio:1/1}}
    .meta{{padding:10px}}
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

<div class="sec-head lib-head">
  <h2>Library</h2>
  <span class="count">{len(songs)} song{'s' if len(songs) != 1 else ''}</span>
  <span class="aside">Sorted by most recent</span>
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
    --accent:#6a4fd8; --accent-2:#d6488a; --gold:#f2994a; --gold-soft:#fdf0e3;
    --on-accent:#fff;
    --stem-drums:#c33; --stem-bass:#06c; --stem-vocals:#639; --stem-guitar:#c60; --stem-piano:#393; --stem-other:#666;
    --ui:-apple-system, BlinkMacSystemFont, system-ui, 'Segoe UI', sans-serif;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --paper:#1c1d22; --paper-2:#24252c; --paper-3:#2c2e36;
      --ink:#ececf1; --ink-soft:#b0b3bf; --ink-faint:#8a8e9b;
      --rule:#3a3d48; --rule-soft:#2e3039;
      --accent:#a99bff; --accent-2:#f08ab8; --gold:#ffb86b; --gold-soft:#4a3d24;
      --on-accent:#16171d;
      --stem-drums:#ff8fab; --stem-bass:#7cc8ff; --stem-vocals:#a99bff; --stem-guitar:#ffb86b; --stem-piano:#8fe3a1; --stem-other:#b0b3bf;
    }
  }
  body { font: 13px/1.4 var(--ui); margin: 0; padding: 0 0 64px; background: var(--paper); color: var(--ink); overflow-x:hidden; -webkit-font-smoothing:antialiased; }
  main { padding: 14px 16px 0; }  /* padding lives here so the shared nav bar spans the full width */
  .head { display:flex; align-items:baseline; gap:8px; margin:4px 0 12px; }
  h1 { font-size: 22px; font-weight: 600; letter-spacing:-0.01em; margin: 0; }
  .count { color: var(--ink-faint); font-size: 13px; font-variant-numeric: tabular-nums; }

  /* filter bar: one grouped toolbar row of compact pop-up buttons, fields and a search field */
  .filters { display:flex; flex-wrap:wrap; gap:8px 10px; align-items:center; padding:7px 10px; margin-bottom:12px;
    background:color-mix(in srgb, var(--paper-2) 88%, transparent); -webkit-backdrop-filter:saturate(180%) blur(20px); backdrop-filter:saturate(180%) blur(20px);
    border:1px solid var(--rule-soft); border-radius:10px; position:sticky; top:var(--cx-bar, 0px); z-index:10; }
  .filters label { display:inline-flex; gap:5px; align-items:center; font-size:12px; color:var(--ink-soft); white-space:nowrap; }
  .filters .sep { width:1px; align-self:stretch; margin:2px 2px; background:var(--rule); }
  .filters select, .filters input[type=number], .filters input[type=search] { font:12px var(--ui); height:22px; color:var(--ink); background-color:var(--paper);
    border:1px solid var(--rule); border-radius:5px; box-shadow:0 1px 1px rgba(0,0,0,0.05); }
  .filters select { -webkit-appearance:none; appearance:none; padding:0 22px 0 8px; max-width:180px; text-overflow:ellipsis;
    background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 8 12'%3E%3Cpath d='M1.5 4.5 4 2l2.5 2.5M1.5 7.5 4 10l2.5-2.5' fill='none' stroke='%238a8e9b' stroke-width='1.3' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
    background-repeat:no-repeat; background-position:right 6px center; background-size:8px 12px; }
  .filters input[type=number] { width:56px; padding:0 4px 0 6px; font-variant-numeric:tabular-nums; }
  .filters input[type=checkbox] { accent-color:var(--accent); margin:0; }
  .filters .search { margin-left:auto; }
  .filters input[type=search] { width:200px; height:24px; padding:0 8px 0 24px; border-radius:7px;
    background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12'%3E%3Ccircle cx='5' cy='5' r='3.6' fill='none' stroke='%238a8e9b' stroke-width='1.3'/%3E%3Cpath d='m7.7 7.7 2.8 2.8' stroke='%238a8e9b' stroke-width='1.3' stroke-linecap='round'/%3E%3C/svg%3E");
    background-repeat:no-repeat; background-position:8px center; background-size:12px; }
  .filters select:focus, .filters input:focus { outline:none; border-color:var(--accent); box-shadow:0 0 0 3px color-mix(in srgb, var(--accent) 35%, transparent); }

  /* table, like a macOS list: no grid lines, alternating row tint, translucent sticky header */
  table { width:100%; border-collapse:separate; border-spacing:0; font-size:13px; }
  th, td { text-align:left; padding:0 8px; white-space:nowrap; }
  td { height:30px; }
  th { height:28px; font-size:11px; font-weight:600; color:var(--ink-soft); cursor:default; user-select:none;
    background:color-mix(in srgb, var(--paper) 86%, transparent); -webkit-backdrop-filter:saturate(180%) blur(20px); backdrop-filter:saturate(180%) blur(20px);
    box-shadow:inset 0 -1px 0 var(--rule); position:sticky; top:calc(var(--filters-h, 48px) + 12px + var(--cx-bar, 0px)); z-index:5; }
  td.num, th.num { font-variant-numeric:tabular-nums; text-align:right; }
  tbody tr:nth-child(even) td { background:color-mix(in srgb, var(--ink) 3.5%, var(--paper)); }
  tbody tr:hover td { background:color-mix(in srgb, var(--accent) 10%, var(--paper)); }
  tbody td:first-child { border-radius:6px 0 0 6px; } tbody td:last-child { border-radius:0 6px 6px 0; }
  td.song { max-width:280px; overflow:hidden; text-overflow:ellipsis; font-weight:500; }
  td.dim { color:var(--ink-soft); }
  .preview { width:24px; height:24px; padding:0 0 0 2px; border:0; border-radius:50%; background:var(--paper-3); color:var(--ink); font-size:9px; line-height:24px; cursor:pointer;
    box-shadow:inset 0 0 0 1px var(--rule-soft); }
  .preview:hover { background:color-mix(in srgb, var(--accent) 18%, var(--paper-3)); }
  .preview.playing { background:var(--accent); color:var(--on-accent); box-shadow:none; }
  .icon-btn { display:inline-flex; align-items:center; justify-content:center; width:22px; height:22px; padding:0; border:0; border-radius:5px; background:none; color:var(--ink-faint); text-decoration:none; cursor:pointer; font-size:12px; }
  .icon-btn:hover { background:var(--paper-3); color:var(--accent); }
  .score-bar { display:inline-block; height:6px; background:linear-gradient(90deg, #ffb86b, #8fe3a1); border-radius:3px; vertical-align:middle; margin-right:6px; }
  .dot { display:inline-block; width:8px; height:8px; border-radius:50%; margin-right:6px; vertical-align:0; background:var(--c, var(--ink-faint)); }
  .stem-drums { --c:var(--stem-drums); } .stem-bass { --c:var(--stem-bass); } .stem-vocals { --c:var(--stem-vocals); }
  .stem-guitar { --c:var(--stem-guitar); } .stem-piano { --c:var(--stem-piano); } .stem-other { --c:var(--stem-other); }
  td.file { max-width:240px; overflow:hidden; text-overflow:ellipsis; }
  a.file { color:var(--ink-faint); text-decoration:none; font-size:12px; }
  a.file:hover { color:var(--accent); text-decoration:underline; }

  /* player: a translucent bar across the bottom of the window */
  #playerbar { position:fixed; left:0; right:0; bottom:0; z-index:30; display:flex; gap:12px; align-items:center; height:52px; padding:0 16px;
    background:color-mix(in srgb, var(--paper-2) 78%, transparent); -webkit-backdrop-filter:saturate(180%) blur(24px); backdrop-filter:saturate(180%) blur(24px);
    border-top:1px solid var(--rule); color:var(--ink); }
  html[data-shell=desktop] body #playerbar { left:var(--cx-side, 0px); }
  #playerbar audio { width:min(520px,70vw); height:32px; }
  #now { overflow:hidden; white-space:nowrap; text-overflow:ellipsis; flex:1; font-weight:500; }
  #now.idle { color:var(--ink-faint); font-weight:400; }

  .info-pop { position:fixed; z-index:50; max-width:460px; max-height:60vh; overflow:auto; background:var(--paper); color:var(--ink); border:1px solid var(--rule); border-radius:10px; padding:10px 12px;
    box-shadow:0 10px 30px rgba(0,0,0,0.22); font:11px/1.4 ui-monospace, Menlo, monospace; white-space:pre-wrap; }
  .info-pop h4 { margin:0 0 4px; font:600 12px/1.2 var(--ui); color:var(--ink); }
  .info-pop .kv { display:grid; grid-template-columns:max-content 1fr; gap:2px 10px; }
  .info-pop .kv b { font-weight:500; color:var(--ink-soft); }
  .info-pop .kv span { color:var(--ink); word-break:break-word; }
  .info-pop .raw { font-size:10px; color:var(--ink-soft); }
  @media (max-width: 700px) {
    main { padding:10px 8px 0; }
    .filters { position:static; gap:8px; padding:10px; }
    .filters .sep { display:none; }
    .filters label { min-height:32px; min-width:0; }
    .filters label:first-child { width:100%; }
    .filters label:first-child select { width:calc(100% - 38px); max-width:none; }
    .filters .search { margin-left:0; width:100%; } .filters input[type=search] { width:100%; height:32px; }
    table { table-layout:fixed; }
    th,td { padding:0 4px; overflow:hidden; text-overflow:ellipsis; }
    td { height:44px; }
    th { top:var(--cx-bar, 0px); }
    th:nth-child(n+9),td:nth-child(n+9),th:nth-child(3),td:nth-child(3),th:nth-child(16),td:nth-child(16) { display:none; }
    th:nth-child(1),td:nth-child(1) { width:50px; }
    th:nth-child(2),td:nth-child(2) { width:34px; }
    th:nth-child(4),td:nth-child(4) { width:30%; }
    .preview { width:36px; height:36px; line-height:36px; font-size:11px; }
    .score-bar { display:none; }
    #playerbar audio { width:56vw; }
  }
</style></head>
<body>
<main>
<div class="head"><h1>Samples</h1><span class="count" id="count"></span></div>
<div class="filters">
  <label>Song <select id="f-song" data-shortcut="filter"><option value="">All</option></select></label>
  <label>Stem <select id="f-stem"><option value="">All</option></select></label>
  <label>Mode <select id="f-mode"><option value="">All</option></select></label>
  <span class="sep"></span>
  <label>Min score <input id="f-score" type="number" step="0.01" min="0" max="1" value="0"></label>
  <label>Max length <input id="f-maxlen" type="number" step="0.1" min="0" value="" placeholder="Any"></label>
  <span class="sep"></span>
  <label><input id="f-exemplars" type="checkbox"> Exemplars only</label>
  <label><input id="f-downbeats" type="checkbox"> Has downbeats</label>
  <span class="sep"></span>
  <label>Sort by <select id="f-sort">
    <option value="score">Score</option>
    <option value="transient_quality">Transient quality</option>
    <option value="tail_quality">Tail quality</option>
    <option value="novelty">Novelty</option>
    <option value="loudness">Loudness</option>
    <option value="dur_sec">Duration</option>
    <option value="bpm">BPM</option>
  </select></label>
  <label>Limit <input id="f-limit" type="number" value="40" min="10" max="200"></label>
  <label class="search"><input id="f-q" type="search" placeholder="Search" aria-label="Search samples"></label>
</div>
<table id="t">
  <thead><tr>
    <th scope="col" data-k="audio" aria-label="play"></th>
    <th scope="col" data-k="dl" title="download" aria-label="download"></th>
    <th scope="col" data-k="info" title="full metadata" aria-label="info"></th>
    <th scope="col" data-k="song_slug">Song</th>
    <th scope="col" data-k="stem">Stem</th>
    <th scope="col" data-k="mode">Mode</th>
    <th scope="col" data-k="score" class="num">Score</th>
    <th scope="col" data-k="dur_sec" class="num">Length</th>
    <th scope="col" data-k="bpm" class="num">BPM</th>
    <th scope="col" data-k="key">Key</th>
    <th scope="col" data-k="section">Section</th>
    <th scope="col" data-k="transient_quality" class="num" title="transient quality">Attack</th>
    <th scope="col" data-k="tail_quality" class="num" title="tail quality">Tail</th>
    <th scope="col" data-k="novelty" class="num">Novelty</th>
    <th scope="col" data-k="dup" class="num" title="duplicates folded into this one">Dups</th>
    <th scope="col" data-k="file">File</th>
  </tr></thead>
  <tbody id="tb"></tbody>
</table>
<div id="info-pop" class="info-pop" style="display:none"></div>
</main>
<footer id="playerbar"><span id="now" class="idle">Choose a sample</span><audio id="player" controls preload="none"></audio></footer>
<script>
// the filters wrap onto more lines on narrow windows; keep the sticky table header just below them
new ResizeObserver(([e]) => document.body.style.setProperty('--filters-h', e.target.offsetHeight + 'px'))
  .observe(document.querySelector('.filters'));
const TITLES = __TITLES__;
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'})[c]);
const songTitle = slug => TITLES[slug] || slug;
let DATA = null;
async function load() {
  const r = await fetch('/api/samples');
  DATA = await r.json();
  DATA.samples.forEach((s, i) => s._i = i);  // stable index for info popover
  ['song','stem','mode'].forEach(k => {
    const sel = document.getElementById('f-'+k);
    (DATA[k+'s']||[]).forEach(v => {
      const o = document.createElement('option'); o.value=v; o.textContent = k === 'song' ? songTitle(v) : v;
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
  const q = document.getElementById('f-q').value.trim().toLowerCase();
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
    if (q && ![songTitle(r.song_slug), r.song_slug, r.file, r.stem, r.mode, r.key, r.section].join(' ').toLowerCase().includes(q)) return false;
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
      <td><button class="preview" data-src="${r.audio_url}" data-name="${esc(songTitle(r.song_slug))} · ${r.stem || ''}" aria-label="play ${esc(songTitle(r.song_slug))} ${r.stem || ''}">▶</button></td>
      <td><a class="icon-btn" href="${r.audio_url}" download="${dlName}" title="download ${dlName}">⬇</a></td>
      <td><button class="icon-btn" data-i="${r._i}" title="show all metadata">ⓘ</button></td>
      <td class="song" title="${esc(songTitle(r.song_slug))}">${esc(songTitle(r.song_slug))}</td>
      <td class="stem-${r.stem}"><i class="dot"></i>${r.stem||''}</td>
      <td class="dim">${r.mode||''}${r.bars?' · '+r.bars+(r.bars==1?' bar':' bars'):''}</td>
      <td class="num"><span class="score-bar" style="width:${widthScore}px"></span>${num(r.score,3)}</td>
      <td class="num">${num(r.dur_sec)}s</td>
      <td class="num">${num(r.bpm,0)}</td>
      <td>${r.key||''}</td>
      <td class="dim">${r.section||''}</td>
      <td class="num">${num(r.transient_quality)}</td>
      <td class="num">${num(r.tail_quality)}</td>
      <td class="num">${num(r.novelty)}</td>
      <td class="num" title="${(r.representative_of||[]).join('\\n')}">${r.dup_cluster_size?'·'+r.dup_cluster_size:''}</td>
      <td class="file" title="${r.file}"><a class="file" href="${r.audio_url}" target="_blank">${r.file}</a></td>`;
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
  pop.innerHTML = html + `<h4 style="margin-top:8px">raw json</h4><div class="raw">${JSON.stringify(r, (k,v) => k.startsWith('_')?undefined:v, 2)}</div>`;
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
    document.getElementById('now').classList.remove('idle');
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
