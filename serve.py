"""Local dev server for Cipher: serves all the reports plus a homepage listing
analyzed songs and a form to kick off a new analysis from a youtube URL."""

import http.server
import html
import json
import os
import re
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from job_store import ACTIVE_STATUSES, job_path, load_jobs, save_job
from ui_common import FAVICON_SVG

ROOT = Path(__file__).parent.resolve()
JOBS_DIR = ROOT / ".jobs"
JOBS_DIR.mkdir(exist_ok=True)
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
MAX_REQUEST_BYTES = 64 * 1024
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
PUBLIC_ROOTS = (ROOT / "analysis", ROOT / "media")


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
    if host in {"youtube.com", "m.youtube.com"} and query.get("v"):
        return f"youtube:{query['v'][0]}"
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
    if not path.is_file() or not path.is_relative_to(media_root):
        raise ValueError("Local web analyses must use an existing file inside media/.")
    return str(path), False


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

# hot-reload a sibling module when its source changes, so edits to rate.py /
# analyze.py show up without restarting the server
_module_mtimes: dict[str, float] = {}
def _fresh_module(name: str):
    import importlib
    mod = importlib.import_module(name)
    try:
        mt = (ROOT / f"{name}.py").stat().st_mtime
    except FileNotFoundError:
        return mod
    last = _module_mtimes.get(name)
    if last is None:
        _module_mtimes[name] = mt  # first import is already fresh
    elif mt > last:
        _module_mtimes[name] = mt
        importlib.reload(mod)
    return mod


def _rate_module():
    return _fresh_module("rate")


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
    # analysis.json stores the input as an absolute path; resolve stale ones
    # (pre-repo-move) against media/ then the repo root so reanalyze keeps working
    src = Path(data.get("input", ""))
    if src.name and not src.exists():
        src = next((c for c in (ROOT / "media" / src.name, ROOT / src.name) if c.exists()), src)
    return {
        "slug": slug_dir.name,
        "title": src.stem,
        "input": str(src) if src.name else "",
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


def render_job_log(job: dict) -> str:
    """Self-contained HTML job viewer. While the job runs it polls /api/status for
    stage/progress and the log tail; on success it jumps to the song's report."""
    log_path = Path(job["log"])
    log_label = log_path.relative_to(ROOT) if log_path.is_relative_to(ROOT) else log_path
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>job {job['id']} · {html.escape(str(job['url']))}</title>
<style>
  body {{ background:#16140f; color:#e9e6dd; margin:0; font-family:'JetBrains Mono',ui-monospace,monospace; font-size:13px; line-height:1.5; }}
  header {{ padding:1rem 1.5rem; border-bottom:1px solid #2a261d; background:#1d1a14; }}
  header h1 {{ margin:0 0 0.3rem; font-size:0.95rem; font-weight:500; overflow-wrap:anywhere; }}
  header .meta {{ font-size:0.78rem; color:#a09c92; }}
  .badge {{ display:inline-block; padding:1px 8px; border-radius:3px; background:#a09c92; color:#16140f; font-weight:600; text-transform:uppercase; letter-spacing:0.1em; font-size:0.7rem; }}
  .badge.queued, .badge.running {{ background:#c89529; }}
  .badge.done {{ background:#6fae7b; }}
  .badge.error {{ background:#e0645a; }}
  a {{ color:#c89529; }}
  .stage {{ margin-top:0.8rem; font-size:0.9rem; }}
  .bar {{ height:4px; margin-top:0.4rem; background:#2a261d; max-width:40rem; }}
  .bar span {{ display:block; height:100%; background:#c89529; transition:width 0.3s; }}
  .error {{ margin-top:0.8rem; padding:0.6rem 0.8rem; border-left:3px solid #e0645a; background:#2a1a17; color:#f2b8b0; white-space:pre-wrap; }}
  pre {{ margin:0; padding:1.2rem 1.5rem; white-space:pre-wrap; word-wrap:break-word; }}
</style></head><body>
<header>
  <h1><span class="badge" id="badge"></span> &nbsp; {html.escape(str(job['url']))}</h1>
  <div class="meta">job <code>{job['id']}</code> · <span id="elapsed"></span> · log: <code>{html.escape(str(log_label))}</code> · <a href="/">← home</a></div>
  <div class="stage" id="stage"></div>
  <div class="bar"><span id="bar"></span></div>
  <div class="error" id="error" hidden></div>
</header>
<pre id="log">loading…</pre>
<script>
const jid = {json.dumps(job['id'])};
const $ = (id) => document.getElementById(id);
let timer = null;
function show(j) {{
  $('badge').textContent = j.status;
  $('badge').className = 'badge ' + j.status;
  const end = j.ended || Date.now() / 1000;
  $('elapsed').textContent = Math.round(end - j.started) + 's';
  const p = j.status === 'done' ? 100 : (j.progress || 0);
  $('bar').style.width = p + '%';
  $('stage').textContent = j.status === 'done' ? 'Done.' : (j.message || j.stage || j.status);
  if (j.error) {{ $('error').textContent = j.error; $('error').hidden = false; }}
}}
async function refresh() {{
  try {{
    const [s, l] = await Promise.all([
      fetch('/api/status', {{ cache: 'no-store' }}).then(r => r.json()),
      fetch('/api/jobs/' + jid + '/log?n=300', {{ cache: 'no-store' }}).then(r => r.text()),
    ]);
    const j = s.find(x => x.id === jid);
    $('log').textContent = l || '(log empty)';
    window.scrollTo(0, document.body.scrollHeight);
    if (!j) return;
    show(j);
    if (j.status === 'done' && j.report_url) {{
      $('stage').innerHTML = 'Done. Opening the report… <a href="' + j.report_url + '">open now</a>';
      setTimeout(() => location.href = j.report_url, 1200);
    }}
    if (j.status !== 'queued' && j.status !== 'running') clearInterval(timer);
  }} catch (e) {{ /* server restarting; try again next tick */ }}
}}
refresh();
timer = setInterval(refresh, 2000);
</script>
</body></html>"""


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
        rows = []
        # icon + class per status
        status_icon = {"queued": "·", "running": "◌", "done": "✓", "error": "✗", "interrupted": "!"}
        status_cls = {"queued": "running", "running": "running", "done": "ok", "error": "err", "interrupted": "orphan"}

        def render_row(j: dict) -> str:
            elapsed = int((j.get("ended") or time.time()) - j["started"])
            icon = status_icon.get(j["status"], "·")
            cls = status_cls.get(j["status"], "")
            progress = int(j.get("progress", 0) or 0)
            stage = html.escape(str(j.get("message") or j.get("stage") or j["status"]))
            progress_html = (
                f'<div class="job-progress"><span style="width:{progress}%"></span></div>'
                f'<div class="job-stage">{stage}</div>'
            ) if j["status"] in ACTIVE_STATUSES else ""
            # failed jobs show their last log lines so the cause is visible here
            tail_html = ""
            if j["status"] in ("error", "interrupted"):
                tail = _tail(Path(j["log"]), 4)
                if tail:
                    tail_html = f'<div class="job-tail"><pre>{html.escape(tail)}</pre></div>'
            report_url = _job_report_url(j)
            if report_url:
                links = (f'<a href="{html.escape(report_url, quote=True)}" class="job-log-link">report</a> '
                         f'<a href="/api/jobs/{j["id"]}/log" class="job-log-link">log</a>')
            else:
                links = f'<a href="/jobs/{j["id"]}" class="job-log-link">log</a>'
            return (
                f'<tr class="job {cls}">'
                f'<td>{icon}</td>'
                f'<td><code>{html.escape(str(j["url"]))}</code>{progress_html}{tail_html}</td>'
                f'<td>{html.escape(j["status"])} ({elapsed}s)</td>'
                f'<td>{links}</td>'
                f'</tr>'
            )

        for j in active_jobs:
            rows.append(render_row(j))
        for j in done_recent:
            rows.append(render_row(j))
        jobs_html = (
            '<section class="jobs"><h2 class="display">Jobs</h2>'
            '<table>' + "".join(rows) + "</table></section>"
        )

    empty = '<p class="empty">no songs analyzed yet. paste a youtube URL above to start.</p>' if not songs else ""

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Cipher · music analysis library</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml;utf8,{FAVICON_SVG}">
<style>
  :root {{
    --paper:#fbfaf7; --paper-2:#f4f2ec; --paper-3:#ebe8e0;
    --ink:#16140f; --ink-soft:#56524a; --ink-faint:#706c63;
    --rule:#d4d0c4; --rule-soft:#e4e0d4;
    --accent:#7a1b14; --gold:#c89529;
  }}
  *{{box-sizing:border-box}}
  html,body{{background:var(--paper);color:var(--ink);margin:0;font-family:'Instrument Sans',system-ui,sans-serif;font-size:16px;line-height:1.5;-webkit-font-smoothing:antialiased}}
  body{{background-image:radial-gradient(ellipse at 15% 0%, rgba(200,149,41,0.05), transparent 55%),radial-gradient(ellipse at 85% 100%, rgba(122,27,20,0.03), transparent 55%);background-attachment:fixed}}
  .wrap{{max-width:1240px;margin:0 auto;padding:2rem 2.5rem 6rem}}

  /* MASTHEAD */
  .mast{{position:relative;border-top:1px solid var(--ink);padding-top:1rem;margin-bottom:1.2rem;min-height:210px;overflow:hidden}}
  .mast-meta{{position:relative;z-index:2;display:flex;justify-content:space-between;font-family:'JetBrains Mono',monospace;font-size:0.72rem;text-transform:uppercase;letter-spacing:0.2em;color:var(--ink-soft)}}
  .mast-meta strong{{color:var(--ink);font-weight:500}}
  h1.title{{position:relative;z-index:2;display:inline-block;font-family:'Fraunces',Georgia,serif;font-weight:380;font-variation-settings:"opsz" 144,"SOFT" 100;font-size:clamp(3rem,6vw,5rem);line-height:0.96;letter-spacing:-0.035em;margin:0.65rem 0 0}}
  h1.title em{{font-style:italic;color:var(--accent);font-weight:320}}
  .mast-art{{position:absolute;right:0;top:2.5rem;width:min(58%,640px);height:150px;pointer-events:none;z-index:1}}
  .dek{{font-family:'Fraunces',Georgia,serif;font-style:italic;font-weight:350;font-size:1.15rem;color:var(--ink-soft);margin:0 0 2rem;max-width:60ch}}

  /* SUBMIT FORM */
  .new-form{{background:var(--paper-2);border:1px solid var(--rule);padding:1.4rem 1.6rem;margin:2rem 0 3rem;border-radius:6px}}
  .new-form h2{{margin:0 0 0.5rem;font-family:'JetBrains Mono',monospace;font-size:0.72rem;text-transform:uppercase;letter-spacing:0.2em;color:var(--accent);font-weight:500}}
  .new-form .row{{display:flex;gap:0.7rem;align-items:stretch}}
  .new-form input[type=url]{{flex:1;font-family:'Fraunces',Georgia,serif;font-style:italic;font-size:1.15rem;padding:0.55rem 0.9rem;border:1px solid var(--rule);background:var(--paper);color:var(--ink);border-radius:3px}}
  .new-form select{{font:0.78rem 'JetBrains Mono',ui-monospace,monospace;padding:0 0.7rem;border:1px solid var(--rule);background:var(--paper);color:var(--ink);border-radius:3px}}
  .new-form input[type=url]:focus{{outline:none;border-color:var(--accent)}}
  .new-form button{{font-family:'JetBrains Mono',monospace;font-size:0.78rem;text-transform:uppercase;letter-spacing:0.16em;background:var(--ink);color:var(--paper);border:none;padding:0 1.4rem;cursor:pointer;border-radius:3px;transition:background 0.12s}}
  .new-form button:hover{{background:var(--accent)}}
  .new-form .hint{{margin-top:0.7rem;font-family:'Fraunces',Georgia,serif;font-style:italic;font-size:0.9rem;color:var(--ink-soft)}}
  .new-form .hint code{{font-family:'JetBrains Mono',monospace;font-style:normal;background:var(--paper);padding:1px 5px;border:1px solid var(--rule-soft);border-radius:3px;font-size:0.85em}}

  /* JOBS */
  .jobs{{margin:2rem 0}}
  .jobs h2{{font-family:'Fraunces',Georgia,serif;font-weight:380;font-variation-settings:"opsz" 72;font-size:1.4rem;margin:0 0 0.6rem;color:var(--ink)}}
  .jobs table{{width:100%;border-collapse:collapse;font-family:'JetBrains Mono',monospace;font-size:0.78rem}}
  .jobs td{{padding:0.45rem 0.6rem;border-bottom:1px solid var(--rule-soft)}}
  .jobs td:first-child{{width:1.8rem}}
  .jobs .running td:first-child{{color:var(--gold)}}
  .jobs .ok td:first-child{{color:#3a7a47}}
  .jobs .err td:first-child{{color:var(--accent)}}
  .jobs .orphan td:first-child{{color:var(--ink-faint)}}
  .jobs code{{background:var(--paper-2);padding:1px 6px;border-radius:3px}}
  .jobs .job-tail{{margin-top:0.4rem}}
  .jobs .job-tail pre{{margin:0;padding:0.5rem 0.7rem;background:var(--paper-3);border-left:2px solid var(--rule);font-size:0.7rem;color:var(--ink-soft);white-space:pre-wrap;word-wrap:break-word;max-height:6rem;overflow:auto;border-radius:2px}}
  .jobs .job-progress{{width:min(30rem,100%);height:3px;margin-top:0.55rem;background:var(--rule-soft);overflow:hidden}}
  .jobs .job-progress span{{display:block;height:100%;background:var(--gold);transition:width 0.3s}}
  .jobs .job-stage{{margin-top:0.25rem;color:var(--ink-soft);font-size:0.7rem}}
  .jobs .job-log-link{{color:var(--accent);text-decoration:none;border-bottom:1px dotted var(--accent)}}
  .jobs .job-log-link:hover{{color:var(--ink)}}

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

  .empty{{text-align:center;padding:3rem;font-family:'Fraunces',Georgia,serif;font-style:italic;color:var(--ink-soft);font-size:1.1rem}}
  .site-nav{{display:flex;gap:0.55rem;margin:0 0 1rem;flex-wrap:wrap}}
  .site-nav a{{color:var(--accent);text-decoration:none;border:1px solid var(--rule);border-radius:999px;padding:0.3rem 0.75rem;font-size:0.78rem}}
  .site-nav a:hover{{border-color:var(--accent);background:var(--paper-2)}}
  @media (max-width:720px){{
    html,body{{font-size:15px}}
    .wrap{{padding:1rem 1rem 4rem}}
    .mast{{min-height:145px;margin-bottom:0.5rem}}
    .mast-meta{{font-size:0.63rem;letter-spacing:0.13em}}
    .mast-meta span:last-child{{display:none}}
    h1.title{{font-size:3.5rem;margin-top:0.7rem}}
    .mast-art{{display:block;top:2.6rem;right:-2.5rem;width:70%;height:90px;opacity:0.7}}
    .new-form{{margin:0.75rem 0 2rem;padding:1rem}}
    .new-form .row{{flex-direction:column;gap:0.55rem}}
    .new-form input[type=url]{{min-width:0;width:100%;font-size:1rem;padding:0.7rem 0.75rem}}
    .new-form select{{min-height:44px}}
    .new-form button{{min-height:46px;padding:0 1rem}}
    .new-form .hint{{font-size:0.82rem}}
    .jobs table,.jobs tbody{{display:block}}
    .jobs tr{{display:grid;grid-template-columns:1.4rem 1fr auto;align-items:start;border-bottom:1px solid var(--rule-soft);padding:0.65rem 0}}
    .jobs td{{display:block;border:0;padding:0.1rem 0.25rem;min-width:0}}
    .jobs td:nth-child(3){{grid-column:2;font-size:0.68rem;color:var(--ink-soft)}}
    .jobs td:nth-child(4){{grid-column:3;grid-row:1}}
    .jobs code{{display:block;overflow-wrap:anywhere;white-space:normal}}
    .jobs .job-tail pre{{max-height:5rem}}
    .jobs .job-tail{{display:none}}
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
  <div class="mast-meta">
    <span>Music Analysis Tool</span>
    <span>127.0.0.1:{port}</span>
  </div>
  <h1 class="title">Cipher</h1>
  <canvas class="mast-art" aria-hidden="true"></canvas>
</header>

<nav class="site-nav" aria-label="Main navigation">
  <a href="/samples">Browse samples</a>
  <a href="/rate">Rate samples</a>
  <a href="/rate/favorites">Favorites</a>
</nav>

<main>
<form class="new-form" method="POST" action="/analyze">
  <h2>Analyze a new song</h2>
  <div class="row">
    <input type="url" name="url" placeholder="https://www.youtube.com/watch?v=..." required autofocus>
    <select name="profile" aria-label="Analysis profile">
      <option value="standard">Standard</option>
      <option value="quick">Quick</option>
      <option value="full">Full</option>
    </select>
    <button type="submit">Run analysis</button>
  </div>
  <div class="hint">Standard adds lyrics and stem MIDI. Quick skips them. Full also runs the slower MuScriptor model.</div>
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
  // refresh while jobs run so they show progress, but never over a URL being typed
  if ({('true' if active_jobs else 'false')}) setInterval(() => {{
    if (!document.querySelector('.new-form input[type=url]').value) location.reload();
  }}, 5000);
</script>
<script>
// Compact signal loops. Three clean paths replace the old full-width flock.
(() => {{
  const canvas = document.querySelector('.mast-art');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const colours = ['#7a1b14', '#c89529', '#16140f'];
  let W = 0, H = 0, dpr = 1;

  function resize() {{
    dpr = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
    const r = canvas.getBoundingClientRect();
    W = r.width; H = r.height;
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }}

  function point(loop, u, t) {{
    const phase = loop * 0.72;
    return [
      W * 0.52 + Math.sin(u * 2 + t + phase) * W * (0.29 - loop * 0.025)
        + Math.sin(u * 5 - t * 0.35) * W * 0.025,
      H * 0.50 + Math.sin(u * 3 - t * 0.7 + phase) * H * (0.31 - loop * 0.025),
    ];
  }}

  function draw(now = 9000) {{
    const t = reduced ? 1.1 : now * 0.00009;
    ctx.clearRect(0, 0, W, H);
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    for (let loop = 0; loop < 3; loop++) {{
      ctx.beginPath();
      for (let step = 0; step <= 150; step++) {{
        const u = step / 150 * Math.PI * 2;
        const [x, y] = point(loop, u, t);
        if (step === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }}
      ctx.globalAlpha = 0.26 + loop * 0.12;
      ctx.strokeStyle = colours[loop];
      ctx.lineWidth = 1 + loop * 0.35;
      ctx.stroke();

      const markerU = (t * (1.4 + loop * 0.18) + loop * 1.7) % (Math.PI * 2);
      const [mx, my] = point(loop, markerU, t);
      ctx.globalAlpha = 0.82;
      ctx.fillStyle = colours[loop];
      ctx.beginPath();
      ctx.arc(mx, my, 2.2 + loop * 0.35, 0, Math.PI * 2);
      ctx.fill();
    }}
    ctx.globalAlpha = 1;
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
            row = dict(e)
            row["song_slug"] = song_slug
            row["audio_url"] = f"/analysis/{song_slug}/samples/{e['file']}"
            rows.append(row)
    # collect facet values for filter UI
    songs = sorted({r["song_slug"] for r in rows})
    stems = sorted({r.get("stem", "") for r in rows if r.get("stem")})
    modes = sorted({r.get("mode", "") for r in rows if r.get("mode")})
    return {"n": len(rows), "songs": songs, "stems": stems, "modes": modes, "samples": rows}


def render_samples_browser() -> str:
    """Self-contained HTML page: fetches /api/samples on load, renders a filterable table
    with audio previews. All JS is inline so there's no build step."""
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Samples · Cipher</title>
<style>
  body { font: 13px/1.4 system-ui, sans-serif; margin: 0; padding: 16px 16px 76px; background: #fafafa; color: #222; overflow-x:hidden; }
  h1 { font-size: 16px; margin: 0 0 12px; }
  .filters { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; padding: 8px 12px; background: #fff; border: 1px solid #ddd; border-radius: 6px; margin-bottom: 12px; position: sticky; top: 0; z-index: 10; }
  .filters label { display: inline-flex; gap: 4px; align-items: center; font-size: 12px; color: #555; }
  .filters select, .filters input { font: inherit; padding: 2px 4px; border: 1px solid #ccc; border-radius: 3px; }
  table { width: 100%; border-collapse: collapse; background: #fff; font-size: 12px; }
  th, td { text-align: left; padding: 4px 8px; border-bottom: 1px solid #eee; white-space: nowrap; }
  th { background: #f0f0f0; cursor: pointer; user-select: none; position: sticky; top: 60px; z-index: 5; }
  th.sorted { color: #06f; }
  td.num { font-variant-numeric: tabular-nums; text-align: right; }
  .preview { min-width:42px; min-height:36px; border:1px solid #aaa; background:#fff; border-radius:999px; cursor:pointer; }
  .preview.playing { background:#7a1b14; color:#fff; border-color:#7a1b14; }
  #playerbar { position:fixed; left:12px; right:12px; bottom:10px; z-index:30; display:flex; gap:10px; align-items:center; padding:8px 12px; background:#16140f; color:#fff; border-radius:8px; box-shadow:0 4px 18px #0004; }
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
    body { padding:10px 8px 76px; }
    .filters { position:static; gap:8px; padding:10px; }
    .filters label { min-height:36px; min-width:0; }
    .filters select { max-width:210px; }
    .filters label:first-child { width:100%; }
    .filters label:first-child select { width:calc(100% - 38px); max-width:none; }
    table { table-layout:fixed; }
    th,td { padding:6px 4px; overflow:hidden; text-overflow:ellipsis; }
    th { top:0; }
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
<h1><a href="/" style="color:inherit">Cipher</a> · samples <span class="count" id="count"></span></h1>
<div class="filters">
  <label>song <select id="f-song"><option value="">all</option></select></label>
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
document.getElementById('player').addEventListener('ended', () => {
  document.querySelectorAll('.preview.playing').forEach(b => b.classList.remove('playing'));
});
document.querySelectorAll('.filters select, .filters input').forEach(el => {
  el.addEventListener('input', refresh);
  el.addEventListener('change', refresh);
});
load();
</script>
</body></html>"""


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, fmt, *args):
        # quieter than default
        sys.stderr.write(f"  {self.address_string()} - {fmt % args}\n")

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

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        expected = {
            f"http://127.0.0.1:{self.server.server_port}",
            f"http://localhost:{self.server.server_port}",
        }
        return origin.rstrip("/") in expected

    def _read_json_body(self, length: int) -> dict | None:
        try:
            value = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_error(400, "Request body must be valid JSON")
            return None
        if not isinstance(value, dict):
            self.send_error(400, "Request body must be a JSON object")
            return None
        return value

    def _safe_static_path(self) -> Path | None:
        path = (ROOT / unquote(urlsplit(self.path).path).lstrip("/")).resolve()
        if path.is_relative_to((ROOT / "analysis" / "_rate").resolve()):
            return None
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
        if self.path == "/" or self.path.startswith("/?"):
            html = render_homepage(port=self.server.server_port)
            # inject HMR poll on the homepage too — used to be only on report.html
            html = html.replace("</body>", _HMR_SCRIPT + "</body>", 1)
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
            html = render_job_log(job)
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
            paths = [ROOT / "analyze.py", ROOT / "serve.py", ROOT / "chop.py", ROOT / "rate.py",
                     ROOT / "report_template.html"]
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
            html = render_samples_browser().replace("</body>", _HMR_SCRIPT + "</body>", 1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html)
            return
        # rating game routes
        if self.path.split("?", 1)[0] == "/rate":
            rate = _rate_module()
            html = rate.RATING_HTML.replace("</body>", _HMR_SCRIPT + "</body>", 1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html)
            return
        if self.path == "/rate/favorites":
            rate = _rate_module()
            html = rate.FAVORITES_HTML.replace("</body>", _HMR_SCRIPT + "</body>", 1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html)
            return
        if self.path == "/api/rate/favorites":
            rate = _rate_module()
            favs = rate.favorited_samples()
            body = json.dumps({"n": len(favs), "samples": favs}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/rate/favorites.zip":
            rate = _rate_module()
            blob = rate.favorites_zip_bytes()
            ts = time.strftime("%Y%m%d-%H%M%S")
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="cipher-favorites-{ts}.zip"')
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)
            return
        if self.path.split("?", 1)[0] == "/api/rate/pair":
            rate = _rate_module()
            qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            def f(k):
                v = qs.get(k, [""])[0]
                return v or None
            pair = rate.sample_pair(
                stem_filter=f("stem"),
                category_filter=f("category"),
                strategy_filter=f("strategy"),
                song_filter=f("song"),
            )
            body = json.dumps({"a": pair[0], "b": pair[1]} if pair else None).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?", 1)[0] == "/api/rate/sample":
            rate = _rate_module()
            qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            def f(k):
                v = qs.get(k, [""])[0]
                return v or None
            s = rate.pick_sample(
                stem_filter=f("stem"),
                category_filter=f("category"),
                strategy_filter=f("strategy"),
                song_filter=f("song"),
                exclude_voted=(qs.get("exclude_voted", ["1"])[0] != "0"),
            )
            body = json.dumps(s).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?", 1)[0] == "/api/rate/samples":
            rate = _rate_module()
            qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}

            def f(key):
                value = qs.get(key, [""])[0]
                return value or None

            try:
                limit = int(qs.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            samples = rate.list_samples(
                limit=limit,
                stem_filter=f("stem"), category_filter=f("category"),
                strategy_filter=f("strategy"), song_filter=f("song"),
                exclude_voted=(qs.get("exclude_voted", ["1"])[0] != "0"),
            )
            body = json.dumps(samples).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/rate/vote-counts":
            rate = _rate_module()
            body = json.dumps(rate.vote_counts()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/rate/tags":
            rate = _rate_module()
            body = json.dumps({
                "tags": rate.REASON_TAGS,
                "down": rate.DOWN_TAGS,
                "up": rate.UP_TAGS,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/rate/diagnostics":
            rate = _rate_module()
            body = json.dumps(rate.tag_counts()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/rate/health":
            rate = _rate_module()
            body = json.dumps(rate.rating_health()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?", 1)[0] == "/api/rate/tweak":
            rate = _rate_module()
            sid = parse_qs(self.path.split("?", 1)[1]).get("sample_id", [""])[0] if "?" in self.path else ""
            tweaks = rate.load_tweaks()
            body = json.dumps(tweaks.get(sid) if sid else tweaks).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?", 1)[0] == "/api/rate/catalog-meta":
            rate = _rate_module()
            qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            body = json.dumps(rate.catalog_meta(qs.get("song", [None])[0])).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/rate/standings":
            rate = _rate_module()
            body = json.dumps(rate.standings()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/rate/refresh":
            rate = _rate_module()
            rate.discover_samples(force=True)
            self.send_response(200)
            self.end_headers()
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

    def _serve_report_with_hmr(self) -> bool:
        report_path = self._safe_static_path()
        if report_path is None or report_path.name != "report.html" or not report_path.is_file():
            return False
        try:
            html = report_path.read_text()
        except Exception:
            return False
        html = html.replace("</body>", _HMR_SCRIPT + "</body>", 1)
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
        if not self._same_origin():
            self.send_error(403, "Cross-origin requests are not allowed")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400, "Invalid Content-Length")
            return
        if length < 0 or length > MAX_REQUEST_BYTES:
            self.send_error(413, "Request body is too large")
            return
        if self.path == "/api/rate/submit":
            rate = _rate_module()
            data = self._read_json_body(length)
            if data is None:
                return
            try:
                entry = rate.save_rating(
                    data["a_id"], data["b_id"], data["winner"],
                    stem=data.get("stem"), song=data.get("song"),
                )
                # cheap online BT update on every vote — solver is fast at this scale
                rate.update_bt()
                body = json.dumps({"ok": True, "entry": entry}).encode()
            except Exception as e:
                body = json.dumps({"ok": False, "error": str(e)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/rate/vote":
            rate = _rate_module()
            data = self._read_json_body(length)
            if data is None:
                return
            try:
                entry = rate.save_vote(
                    data["sample_id"], data["vote"],
                    stem=data.get("stem"), song=data.get("song"),
                    reason_tags=data.get("reason_tags") or [],
                    note=data.get("note") or "",
                )
                body = json.dumps({"ok": True, "entry": entry}).encode()
            except Exception as e:
                body = json.dumps({"ok": False, "error": str(e)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/rate/tweak":
            rate = _rate_module()
            data = self._read_json_body(length)
            if data is None:
                return
            try:
                entry = rate.save_tweak(
                    data["sample_id"],
                    float(data.get("start_offset_ms", 0)),
                    float(data.get("end_offset_ms", 0)),
                    loop=data.get("loop"),
                    stem=data.get("stem"), song=data.get("song"),
                )
                body = json.dumps({"ok": True, "entry": entry}).encode()
            except Exception as e:
                body = json.dumps({"ok": False, "error": str(e)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/rate/train":
            rate = _rate_module()
            summary = rate.train_reward()
            body = json.dumps(summary).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path != "/analyze":
            self.send_error(404)
            return
        body = self.rfile.read(length).decode("utf-8", errors="replace")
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
        source_key = _source_key(src)
        for existing in _refresh_jobs():
            if existing.get("status") in ACTIVE_STATUSES and existing.get("source_key") == source_key:
                self.send_response(303)
                self.send_header("Location", f"/jobs/{existing['id']}")
                self.end_headers()
                return

        jid = uuid.uuid4().hex[:8]
        log_path = JOBS_DIR / f"{jid}.log"
        events_path = JOBS_DIR / f"{jid}.events.jsonl"
        # store a short label for the jobs table — file basename for local re-analyses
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
                [sys.executable, str(ROOT / "job_runner.py"), str(job_path(JOBS_DIR, jid))],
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
        self.send_response(303)
        self.send_header("Location", f"/jobs/{jid}")
        self.end_headers()


class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _report_sources_mtime(song_dir: Path) -> float:
    """Newest mtime of the files a rendered report depends on, including the song's
    sample index so a re-chop (chop.sh, refresh_samples.py) shows up in the report."""
    mt = max((ROOT / f).stat().st_mtime for f in ("analyze.py", "report_template.html"))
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


def main():
    port = int(os.environ.get("PORT", "8765"))
    _load_jobs()
    # bind first so the browser's connection queues instead of being refused
    # while stale reports re-render
    server = ThreadedServer(("127.0.0.1", port), Handler)
    _refresh_stale_reports()
    # print/open 127.0.0.1, not localhost: we only bind IPv4 and localhost may resolve to ::1 first
    print(f"→ Cipher server on http://127.0.0.1:{port}")
    print(f"→ {len(list_songs())} songs in library  ·  {len(JOBS)} job(s) on file  ·  ctrl+c to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n→ shutting down")
        server.shutdown()


if __name__ == "__main__":
    main()
