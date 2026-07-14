"""Local dev server for Cipher: serves all the reports plus a homepage listing
analyzed songs and a form to kick off a new analysis from a youtube URL."""

import http.server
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
from urllib.parse import parse_qs

from analyze import FAVICON_SVG

ROOT = Path(__file__).parent.resolve()
JOBS_DIR = ROOT / ".jobs"
JOBS_DIR.mkdir(exist_ok=True)
JOBS: dict[str, dict] = {}
JOBS_INDEX = JOBS_DIR / "jobs.json"
JOBS_LOCK = threading.Lock()


def _persist_jobs() -> None:
    """Write JOBS to .jobs/jobs.json so they survive a server restart.
    Called whenever a job changes state. Best-effort — failures shouldn't break the request."""
    try:
        with JOBS_LOCK:
            JOBS_INDEX.write_text(json.dumps(list(JOBS.values()), indent=2, default=str))
    except Exception as e:
        print(f"  [jobs] persist failed: {e}", file=sys.stderr)


def _load_jobs() -> None:
    """Restore JOBS from disk on server start. Any 'running' jobs from a previous
    run are marked as 'orphaned' since their subprocess is gone with the old server."""
    if not JOBS_INDEX.exists():
        return
    try:
        for j in json.loads(JOBS_INDEX.read_text()):
            if j.get("status") == "running":
                j["status"] = "orphaned"
                j["ended"] = j.get("ended") or time.time()
            JOBS[j["id"]] = j
        print(f"  [jobs] restored {len(JOBS)} job(s) from {JOBS_INDEX.relative_to(ROOT)}")
    except Exception as e:
        print(f"  [jobs] failed to restore: {e}", file=sys.stderr)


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
        lines = data.splitlines()
        return "\n".join(lines[-n:])
    except Exception:
        return ""

# poor-man HMR: injected into report and homepage responses. polls the max mtime
# of the python sources so the browser reloads when any of them changes.
_rate_mtime = 0.0
def _rate_module():
    """Get rate module, hot-reloading if rate.py changed since last call."""
    import importlib
    import rate as _r
    global _rate_mtime
    try:
        mt = (ROOT / "rate.py").stat().st_mtime
    except FileNotFoundError:
        return _r
    if mt > _rate_mtime:
        _rate_mtime = mt
        importlib.reload(_r)
    return _r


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


def render_job_log(job: dict) -> str:
    """Self-contained HTML log viewer for a single job. Auto-refreshes the log via
    /api/jobs/<jid>/log every 2s while the job is still running."""
    elapsed = int((job.get("ended") or time.time()) - job["started"])
    status = job["status"]
    badge_color = {
        "running": "var(--gold)", "done": "#3a7a47",
        "error": "var(--accent)", "orphaned": "var(--ink-faint)",
    }.get(status, "var(--ink-faint)")
    rc = job.get("rc")
    rc_html = f' · rc={rc}' if rc is not None else ''
    pid_html = f' · pid={job["pid"]}' if job.get("pid") else ''
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>job {job['id']} · {job['url']}</title>
<style>
  body {{ background:#16140f; color:#e9e6dd; margin:0; font-family:'JetBrains Mono',ui-monospace,monospace; font-size:13px; line-height:1.5; }}
  header {{ padding:1rem 1.5rem; border-bottom:1px solid #2a261d; background:#1d1a14; }}
  header h1 {{ margin:0 0 0.3rem; font-size:0.95rem; font-weight:500; }}
  header .meta {{ font-size:0.78rem; color:#a09c92; }}
  header .badge {{ display:inline-block; padding:1px 8px; border-radius:3px; background:{badge_color}; color:#16140f; font-weight:600; text-transform:uppercase; letter-spacing:0.1em; font-size:0.7rem; }}
  header a {{ color:#c89529; }}
  pre {{ margin:0; padding:1.2rem 1.5rem; white-space:pre-wrap; word-wrap:break-word; }}
</style></head><body>
<header>
  <h1><span class="badge">{status}</span> &nbsp; {job['url']}</h1>
  <div class="meta">job <code>{job['id']}</code>{pid_html} · {elapsed}s{rc_html} · log: <code>{Path(job['log']).relative_to(ROOT) if Path(job['log']).is_relative_to(ROOT) else job['log']}</code> · <a href="/">← home</a></div>
</header>
<pre id="log">loading…</pre>
<script>
const jid = {json.dumps(job['id'])};
const running = {json.dumps(status == 'running')};
const el = document.getElementById('log');
async function refresh() {{
  try {{
    const r = await fetch('/api/jobs/' + jid + '/log?n=2000', {{ cache: 'no-store' }});
    const t = await r.text();
    el.textContent = t || '(log empty)';
    window.scrollTo(0, document.body.scrollHeight);
  }} catch (e) {{ /* ignore */ }}
}}
refresh();
if (running) setInterval(refresh, 2000);
</script>
</body></html>"""


def render_homepage(port: int = 8765) -> str:
    songs = list_songs()
    active_jobs = [j for j in JOBS.values() if j["status"] == "running"]
    done_recent = [j for j in JOBS.values() if j["status"] != "running"][-5:]

    song_cards = ""
    for s in songs:
        cover_html = (
            f'<img src="{s["cover"]}" alt="" loading="lazy">'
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
            reanalyze_html = (
                f'<form class="reanalyze" method="POST" action="/analyze" '
                f'onsubmit="return confirm(\'Re-analyze {s["title"].replace(chr(39), chr(92)+chr(39))}? This will re-run demucs + librosa on the existing audio (a few minutes).\');">'
                f'<input type="hidden" name="src" value="{s["input"]}">'
                f'<button type="submit" title="re-analyze (re-runs demucs + chops)">↻</button>'
                f'</form>'
            )
        song_cards += f"""
    <div class="song-card">
      <a class="song-link" href="{s['report']}">
        <div class="cover">{cover_html}</div>
        <div class="meta">
          <div class="title">{s['title']}</div>
          <div class="stats"><span>{_sharp(s['key'])}</span><span>{s['bpm']:.0f} bpm</span><span>{_fmt_mss(s['duration'])}</span></div>
          <div class="badges">{badges}</div>
        </div>
      </a>
      {reanalyze_html}
    </div>"""

    jobs_html = ""
    if active_jobs or done_recent:
        rows = []
        # icon + class per status
        status_icon = {"running": "⌛", "done": "✓", "error": "✗", "orphaned": "⚠"}
        status_cls = {"running": "running", "done": "ok", "error": "err", "orphaned": "orphan"}

        def render_row(j: dict) -> str:
            elapsed = int((j.get("ended") or time.time()) - j["started"])
            icon = status_icon.get(j["status"], "·")
            cls = status_cls.get(j["status"], "")
            rc = j.get("rc")
            rc_html = f" · rc={rc}" if rc is not None else ""
            # show last few log lines for non-success jobs (and for running jobs) so the user
            # can see what's actually happening without opening a separate page
            tail_html = ""
            if j["status"] in ("running", "error", "orphaned"):
                tail = _tail(Path(j["log"]), 4)
                if tail:
                    # html-escape the bare-minimum chars so we don't break the table
                    safe = (tail.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
                    tail_html = f'<div class="job-tail"><pre>{safe}</pre></div>'
            return (
                f'<tr class="job {cls}">'
                f'<td>{icon}</td>'
                f'<td><code>{j["url"]}</code>{tail_html}</td>'
                f'<td>{j["status"]} ({elapsed}s){rc_html}</td>'
                f'<td><a href="/jobs/{j["id"]}" class="job-log-link">log</a></td>'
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
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Fraunces:ital,opsz,wght,SOFT@0,9..144,300..900,0..100;1,9..144,300..900,0..100&family=Instrument+Sans:ital,wght@0,400..700&family=JetBrains+Mono:wght@300..600&display=swap">
<style>
  :root {{
    --paper:#fbfaf7; --paper-2:#f4f2ec; --paper-3:#ebe8e0;
    --ink:#16140f; --ink-soft:#56524a; --ink-faint:#a09c92;
    --rule:#d4d0c4; --rule-soft:#e4e0d4;
    --accent:#7a1b14; --gold:#c89529;
  }}
  *{{box-sizing:border-box}}
  html,body{{background:var(--paper);color:var(--ink);margin:0;font-family:'Instrument Sans',system-ui,sans-serif;font-size:16px;line-height:1.5;-webkit-font-smoothing:antialiased}}
  body{{background-image:radial-gradient(ellipse at 15% 0%, rgba(200,149,41,0.05), transparent 55%),radial-gradient(ellipse at 85% 100%, rgba(122,27,20,0.03), transparent 55%);background-attachment:fixed}}
  .wrap{{max-width:1240px;margin:0 auto;padding:2rem 2.5rem 6rem}}

  /* MASTHEAD */
  .mast{{position:relative;border-top:1px solid var(--ink);padding-top:1.2rem;margin-bottom:1.6rem;min-height:360px}}
  .mast-meta{{position:relative;z-index:2;display:flex;justify-content:space-between;font-family:'JetBrains Mono',monospace;font-size:0.72rem;text-transform:uppercase;letter-spacing:0.2em;color:var(--ink-soft)}}
  .mast-meta strong{{color:var(--ink);font-weight:500}}
  h1.title{{position:relative;z-index:2;display:inline-block;font-family:'Fraunces',Georgia,serif;font-weight:380;font-variation-settings:"opsz" 144,"SOFT" 100;font-size:clamp(2.4rem,5.5vw,4rem);line-height:0.96;letter-spacing:-0.022em;margin:0.5rem 0 0}}
  h1.title em{{font-style:italic;color:var(--accent);font-weight:320}}
  .mast-art{{position:absolute;inset:0;width:100%;height:100%;pointer-events:none;z-index:1}}
  @media (max-width:720px){{.mast-art{{display:none}}.mast{{min-height:0}}}}
  .dek{{font-family:'Fraunces',Georgia,serif;font-style:italic;font-weight:350;font-size:1.15rem;color:var(--ink-soft);margin:0 0 2rem;max-width:60ch}}

  /* SUBMIT FORM */
  .new-form{{background:var(--paper-2);border:1px solid var(--rule);padding:1.4rem 1.6rem;margin:2rem 0 3rem;border-radius:6px}}
  .new-form h2{{margin:0 0 0.5rem;font-family:'JetBrains Mono',monospace;font-size:0.72rem;text-transform:uppercase;letter-spacing:0.2em;color:var(--accent);font-weight:500}}
  .new-form .row{{display:flex;gap:0.7rem;align-items:stretch}}
  .new-form input[type=url]{{flex:1;font-family:'Fraunces',Georgia,serif;font-style:italic;font-size:1.15rem;padding:0.55rem 0.9rem;border:1px solid var(--rule);background:var(--paper);color:var(--ink);border-radius:3px}}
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
</style>
</head><body>
<div class="wrap">

<header class="mast">
  <div class="mast-meta">
    <span>Music Analysis Tool</span>
    <span>localhost:{port}</span>
  </div>
  <h1 class="title">Cipher</h1>
  <canvas class="mast-art" aria-hidden="true"></canvas>
</header>

<form class="new-form" method="POST" action="/analyze">
  <h2>Analyze a new song</h2>
  <div class="row">
    <input type="url" name="url" placeholder="https://www.youtube.com/watch?v=..." required autofocus>
    <button type="submit">Run analysis</button>
  </div>
  <div class="hint">runs <code>./analyze.sh &lt;url&gt;</code> in the background. takes 2–8 min depending on chop mode. refresh the page to see progress.</div>
</form>

{jobs_html}

<div class="lib-head">
  <h2>Library<em> — {len(songs)} song{'s' if len(songs) != 1 else ''}</em></h2>
  <span class="lib-count">sorted by most recent</span>
</div>

{empty}
<div class="songs">{song_cards}</div>

</div>
<script>
  // auto-refresh page when there are running jobs so the user sees them complete
  const hasRunning = {('true' if active_jobs else 'false')};
  if (hasRunning) setTimeout(() => location.reload(), 5000);
</script>
<script>
// harmonograph flock — multiple coupled-pendulum figures drawing in parallel
(() => {{
  const canvas = document.querySelector('.mast-art');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const PAPER = '#fbfaf7';
  // richer palette — warm earth + a few bolder accents, all muted to keep it classy
  const INK_PALETTE = [
    'rgba(22,20,15,0.38)',     // ink black
    'rgba(122,27,20,0.50)',    // oxblood
    'rgba(200,149,41,0.55)',   // ochre
    'rgba(46,86,71,0.50)',     // forest
    'rgba(64,76,128,0.50)',    // indigo
    'rgba(168,82,46,0.52)',    // rust
    'rgba(110,60,128,0.48)',   // plum
    'rgba(36,98,112,0.50)',    // teal
  ];
  let W = 0, H = 0, dpr = 1;
  // logo bbox in canvas coords — birds burst out from this region
  let LOGO = {{ x: 60, y: 80, w: 200, h: 60 }};
  const titleEl = document.querySelector('h1.title');

  function recomputeLogo() {{
    if (!titleEl) return;
    const cr = canvas.getBoundingClientRect();
    const tr = titleEl.getBoundingClientRect();
    LOGO = {{
      x: tr.left - cr.left,
      y: tr.top - cr.top,
      w: tr.width,
      h: tr.height,
    }};
  }}

  function resize() {{
    dpr = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
    const r = canvas.getBoundingClientRect();
    W = r.width; H = r.height;
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = PAPER;
    ctx.fillRect(0, 0, W, H);
    recomputeLogo();
  }}
  resize();
  window.addEventListener('resize', () => {{ resize(); flock = makeFlock(); }});

  const RATIOS = [[2,3],[3,4],[3,5],[4,5],[5,6],[5,7],[2,5]];
  function rand(a,b) {{ return a + Math.random() * (b - a); }}
  function pick(arr) {{ return arr[(Math.random() * arr.length) | 0]; }}

  // a bird: 3-oscillator harmonograph (more curls than 2) + per-bird tempo
  // and modulation LFOs so each one moves and breathes a little differently
  function makeFig(baseRatio, baseFreq) {{
    const [p, q] = baseRatio;
    const c = pick(INK_PALETTE);
    return {{
      // primary — defines gross shape
      fx1: baseFreq * p * (1 + rand(-0.02, 0.02)),
      fy1: baseFreq * q * (1 + rand(-0.02, 0.02)),
      px1: rand(0, Math.PI*2), py1: rand(0, Math.PI*2),
      // secondary — alternate harmonic, mid amplitude
      fx2: baseFreq * (p + (Math.random() < 0.5 ? 1 : -1)) * (1 + rand(-0.03, 0.03)),
      fy2: baseFreq * (q + (Math.random() < 0.5 ? 1 : -1)) * (1 + rand(-0.03, 0.03)),
      px2: rand(0, Math.PI*2), py2: rand(0, Math.PI*2),
      // tertiary — higher freq small amplitude, adds curls and wiggles
      fx3: baseFreq * (p * 2 + rand(-0.5, 0.5)),
      fy3: baseFreq * (q * 2 + rand(-0.5, 0.5)),
      px3: rand(0, Math.PI*2), py3: rand(0, Math.PI*2),
      d1: rand(0.004, 0.010),
      d2: rand(0.008, 0.018),
      d3: rand(0.015, 0.030),
      stroke: c, shadow: c,
      lineWidth: rand(0.7, 1.5),
      tempo: rand(0.45, 1.85),  // wider per-bird speed spread for more variation
      aF: rand(0.05, 0.13), aP: rand(0, Math.PI*2),
      wF: rand(0.03, 0.07), wP: rand(0, Math.PI*2),
      gF: rand(0.02, 0.05), gP: rand(0, Math.PI*2),
      // per-bird baseline opacity — some birds are bold, some are whispers,
      // multiplied with the per-frame LFO to keep things breathing
      baseAlpha: rand(0.22, 0.95),
      // birth: every bird starts at the exact same logo-center pixel,
      // then exponentially settles into its natural harmonograph trajectory.
      // each bird's natural curve pulls in its own direction, so they burst
      // outward from a single dot without us picking angles.
      jitterFx: 0, jitterFy: 0,
      birthRate: rand(0.45, 0.95),  // higher = settle into natural curve faster
    }};
  }}

  function makeFlock() {{
    const ratio = pick(RATIOS);
    const base = rand(1.4, 2.2);
    const n = 9;  // bigger flock — busier first paint, more variation overall
    const birds = [];
    for (let i = 0; i < n; i++) birds.push(makeFig(ratio, base));
    // wandering origin: independent slow LFOs per axis so the figure roams
    const drift = {{
      oxF1: rand(0.04, 0.09), oxP1: rand(0, Math.PI*2), oxA1: rand(0.14, 0.26),
      oxF2: rand(0.02, 0.05), oxP2: rand(0, Math.PI*2), oxA2: rand(0.06, 0.14),
      oyF1: rand(0.03, 0.07), oyP1: rand(0, Math.PI*2), oyA1: rand(0.10, 0.20),
      oyF2: rand(0.05, 0.10), oyP2: rand(0, Math.PI*2), oyA2: rand(0.04, 0.10),
    }};
    return {{
      birds, drift, t: 0,
      lifeMs: rand(45000, 65000),
      phase: 'draw', fadeStart: 0,
    }};
  }}

  function pt(f, t) {{
    const tt = t * f.tempo;
    const A = Math.exp(-f.d1 * tt);
    const B = Math.exp(-f.d2 * tt) * 0.55;
    const C = Math.exp(-f.d3 * tt) * 0.22;
    const x = A * Math.sin(f.fx1 * tt + f.px1)
            + B * Math.sin(f.fx2 * tt + f.px2)
            + C * Math.sin(f.fx3 * tt + f.px3);
    const y = A * Math.sin(f.fy1 * tt + f.py1)
            + B * Math.sin(f.fy2 * tt + f.py2)
            + C * Math.sin(f.fy3 * tt + f.py3);
    return [x, y];
  }}

  // stretched horizontally (sx > sy) and drifting per LFOs — figure roams
  // across the masthead. excursion can leave the canvas occasionally, which
  // is intentional (looks ~70% contained, not boxed-in).
  function viewAt(t) {{
    const sx = W * 0.34;
    const sy = Math.min(H * 0.40, W * 0.17);
    const d = flock.drift;
    const ox = W * 0.5 + W * (d.oxA1 * Math.sin(t * d.oxF1 + d.oxP1)
                            + d.oxA2 * Math.sin(t * d.oxF2 + d.oxP2));
    const oy = H * 0.55 + H * (d.oyA1 * Math.sin(t * d.oyF1 + d.oyP1)
                             + d.oyA2 * Math.sin(t * d.oyF2 + d.oyP2));
    return {{ ox, oy, sx, sy }};
  }}

  // project a bird's curve coord to a screen point at curve-time t.
  // at t=0 each bird sits at the logo bbox (with small jitter so they don't all
  // stack on one pixel); as t grows the birth weight decays exponentially and
  // the bird settles into its natural harmonograph trajectory. since each bird
  // has unique oscillator frequencies, they burst outward in different directions.
  function projectAt(f, t, v) {{
    const [x, y] = pt(f, t);
    const natX = v.ox + x * v.sx;
    const natY = v.oy + y * v.sy;
    const k = Math.exp(-f.birthRate * t);  // 1 at birth → 0 once settled
    const logoX = LOGO.x + LOGO.w * (0.5 + f.jitterFx);
    const logoY = LOGO.y + LOGO.h * (0.5 + f.jitterFy);
    return [natX + (logoX - natX) * k, natY + (logoY - natY) * k];
  }}

  let flock = makeFlock();
  let last = performance.now();

  const PACE = 0.40;

  // small head-start so canvas isn't empty on load. kept short so it doesn't
  // dump a wad of curve onto the page before the user even sees it.
  function prerender(seconds) {{
    ctx.lineCap = 'round';
    const dt = 0.04;
    for (const f of flock.birds) {{
      ctx.strokeStyle = f.stroke;
      ctx.lineWidth = f.lineWidth;
      ctx.beginPath();
      let first = true;
      for (let tt = 0; tt <= seconds; tt += dt) {{
        const v = viewAt(tt);
        const [px, py] = projectAt(f, tt, v);
        if (first) {{ ctx.moveTo(px, py); first = false; }}
        else ctx.lineTo(px, py);
      }}
      ctx.stroke();
    }}
    flock.t = seconds;
  }}
  // no prerender — every bird starts as a single dot at the logo and the burst
  // happens entirely in real-time so there are no pre-drawn lines on load

  function step(now) {{
    const rawDt = Math.min(0.05, (now - last) / 1000);
    last = now;
    // global tempo LFO — speeds up and slows down ~every 60s
    const tempoLfo = 0.55 + 0.55 * (0.5 + 0.5 * Math.sin(flock.t * 0.10));
    const dt = rawDt * PACE * tempoLfo;

    if (flock.phase === 'draw') {{
      // continuous fade so tails clear; rate breathes via a slow LFO. higher
      // values here = ghost-trails actually disappear instead of asymptoting
      const tt = flock.t;
      const fadeAlpha = 0.0060 + 0.0050 * (0.5 + 0.5 * Math.sin(tt * 0.07));
      ctx.fillStyle = 'rgba(251,250,247,' + fadeAlpha.toFixed(4) + ')';
      ctx.fillRect(0, 0, W, H);

      const t = flock.t;
      const steps = 5;
      const sdt = dt / steps;
      ctx.lineCap = 'round';
      for (const f of flock.birds) {{
        const aLfo = 0.5 + 0.5 * Math.sin(tt * f.aF + f.aP);
        const wLfo = 0.5 + 0.5 * Math.sin(tt * f.wF + f.wP);
        const gLfo = Math.max(0, Math.sin(tt * f.gF + f.gP) - 0.55) / 0.45;
        ctx.globalAlpha = f.baseAlpha * (0.45 + 0.55 * aLfo);
        ctx.strokeStyle = f.stroke;
        ctx.lineWidth = f.lineWidth * (0.7 + 0.9 * wLfo);
        if (gLfo > 0) {{ ctx.shadowColor = f.shadow; ctx.shadowBlur = 10 * gLfo; }}
        else ctx.shadowBlur = 0;
        ctx.beginPath();
        const v0 = viewAt(t);
        const [px0, py0] = projectAt(f, t, v0);
        ctx.moveTo(px0, py0);
        for (let i = 1; i <= steps; i++) {{
          const tn = t + i * sdt;
          const v = viewAt(tn);
          const [pxn, pyn] = projectAt(f, tn, v);
          ctx.lineTo(pxn, pyn);
        }}
        ctx.stroke();
      }}
      ctx.globalAlpha = 1;
      ctx.shadowBlur = 0;
      flock.t += dt;
      if (flock.t * 1000 > flock.lifeMs) {{ flock.phase = 'fade'; flock.fadeStart = now; }}
    }} else {{
      const k = Math.min(1, (now - flock.fadeStart) / 2300);
      ctx.fillStyle = 'rgba(251,250,247,' + (0.040 + k * 0.080).toFixed(3) + ')';
      ctx.fillRect(0, 0, W, H);
      if (k >= 1) {{
        ctx.fillStyle = PAPER;
        ctx.fillRect(0, 0, W, H);
        flock = makeFlock();
      }}
    }}
    raf = requestAnimationFrame(step);
  }}

  let raf;
  if (reduced) {{
    for (const f of flock.birds) {{
      ctx.strokeStyle = f.stroke;
      ctx.lineWidth = f.lineWidth;
      ctx.beginPath();
      let first = true;
      for (let tt = 0; tt < 18; tt += 0.02) {{
        const v = viewAt(tt);
        const [px, py] = projectAt(f, tt, v);
        if (first) {{ ctx.moveTo(px, py); first = false; }}
        else ctx.lineTo(px, py);
      }}
      ctx.stroke();
    }}
  }} else {{
    raf = requestAnimationFrame(step);
  }}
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
        for e in data.get("samples", []):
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
<html><head><meta charset="utf-8"><title>samples — cross-song browser</title>
<style>
  body { font: 13px/1.4 -apple-system, sans-serif; margin: 0; padding: 16px; background: #fafafa; color: #222; }
  h1 { font-size: 16px; margin: 0 0 12px; }
  .filters { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; padding: 8px 12px; background: #fff; border: 1px solid #ddd; border-radius: 6px; margin-bottom: 12px; position: sticky; top: 0; z-index: 10; }
  .filters label { display: inline-flex; gap: 4px; align-items: center; font-size: 12px; color: #555; }
  .filters select, .filters input { font: inherit; padding: 2px 4px; border: 1px solid #ccc; border-radius: 3px; }
  table { width: 100%; border-collapse: collapse; background: #fff; font-size: 12px; }
  th, td { text-align: left; padding: 4px 8px; border-bottom: 1px solid #eee; white-space: nowrap; }
  th { background: #f0f0f0; cursor: pointer; user-select: none; position: sticky; top: 60px; z-index: 5; }
  th.sorted { color: #06f; }
  td.num { font-variant-numeric: tabular-nums; text-align: right; }
  audio { height: 24px; vertical-align: middle; }
  .score-bar { display: inline-block; height: 10px; background: linear-gradient(90deg, #fc6, #6c6); border-radius: 2px; vertical-align: middle; margin-right: 4px; }
  tr:hover td { background: #f7f9ff; }
  .count { color: #888; font-size: 11px; }
  .stem-drums { color: #c33; } .stem-bass { color: #06c; } .stem-vocals { color: #639; }
  .stem-guitar { color: #c60; } .stem-piano { color: #393; } .stem-other { color: #666; }
  .icon-btn { display: inline-flex; align-items: center; justify-content: center; width: 22px; height: 22px; border: 1px solid #ccc; border-radius: 3px; background: #fff; color: #555; text-decoration: none; cursor: pointer; font-size: 12px; }
  .icon-btn:hover { background: #eef; color: #06f; border-color: #06f; }
  .info-pop { position: fixed; z-index: 50; max-width: 460px; max-height: 60vh; overflow: auto; background: #fff; border: 1px solid #ccc; border-radius: 6px; padding: 10px 12px; box-shadow: 0 6px 24px rgba(0,0,0,0.18); font: 11px/1.4 ui-monospace, Menlo, monospace; white-space: pre-wrap; }
  .info-pop h4 { margin: 0 0 4px; font: 600 12px/1.2 -apple-system, sans-serif; color: #333; }
  .info-pop .kv { display: grid; grid-template-columns: max-content 1fr; gap: 2px 10px; }
  .info-pop .kv b { font-weight: 500; color: #666; }
  .info-pop .kv span { color: #222; word-break: break-word; }
</style></head>
<body>
<h1>samples <span class="count" id="count"></span></h1>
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
  <label>limit <input id="f-limit" type="number" value="200" min="10" max="5000" style="width: 60px"></label>
</div>
<table id="t">
  <thead><tr>
    <th data-k="audio">▶</th>
    <th data-k="dl" title="download">⬇</th>
    <th data-k="info" title="full metadata">ⓘ</th>
    <th data-k="song_slug">song</th>
    <th data-k="stem">stem</th>
    <th data-k="mode">mode</th>
    <th data-k="score" class="num">score</th>
    <th data-k="dur_sec" class="num">len</th>
    <th data-k="bpm" class="num">bpm</th>
    <th data-k="key">key</th>
    <th data-k="section">sec</th>
    <th data-k="transient_quality" class="num">tq</th>
    <th data-k="tail_quality" class="num">tail</th>
    <th data-k="novelty" class="num">nov</th>
    <th data-k="dup">dup</th>
    <th data-k="file">file</th>
  </tr></thead>
  <tbody id="tb"></tbody>
</table>
<div id="info-pop" class="info-pop" style="display:none"></div>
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
  const limit = parseInt(document.getElementById('f-limit').value) || 200;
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
      <td><audio controls preload="none" src="${r.audio_url}"></audio></td>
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
  const btn = e.target.closest('button[data-i]');
  if (btn) { showInfo(parseInt(btn.dataset.i), btn); e.stopPropagation(); return; }
  if (!pop.contains(e.target)) pop.style.display = 'none';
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
        if self.path.startswith("/api/status"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(list(JOBS.values())).encode())
            return
        # plain-text log tail for a single job — used by the /jobs/<jid> viewer
        # and curl-able directly. ?n=N caps the line count (default 200).
        m = re.match(r"^/api/jobs/([0-9a-f]{6,16})/log", self.path)
        if m:
            jid = m.group(1)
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
        if self.path == "/api/rate/catalog-meta":
            rate = _rate_module()
            body = json.dumps(rate.catalog_meta()).encode()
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
        if "Range" in self.headers:
            fs_path = Path(self.translate_path(self.path.split("?", 1)[0]))
            if fs_path.is_file() and self._serve_range(fs_path):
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
        rel = self.path.lstrip("/").split("?", 1)[0]
        report_path = ROOT / rel
        if not report_path.exists():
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
            rel = self.path.lstrip("/").split("?", 1)[0]
            report_path = ROOT / rel
            if not report_path.exists():
                return
            src_mt = _report_sources_mtime()
            rep_mt = report_path.stat().st_mtime
            if src_mt <= rep_mt:
                return
            t_total = time.perf_counter()
            # lazy import: avoids loading librosa/torch at server start
            t0 = time.perf_counter()
            import importlib
            import analyze
            importlib.reload(analyze)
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
        if self.path == "/api/rate/submit":
            rate = _rate_module()
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(length).decode("utf-8"))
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
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(length).decode("utf-8"))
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
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(length).decode("utf-8"))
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
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8", errors="replace")
        params = parse_qs(body)
        # accept either `src` (new, used by re-analyze) or `url` (existing form field)
        src = (params.get("src", [""])[0] or params.get("url", [""])[0]).strip()
        is_url = bool(re.match(r"^https?://", src))
        # for re-analysis we pass an absolute local file path; require it to exist
        if not src or (not is_url and not Path(src).is_file()):
            self.send_error(400, "src must be an http(s) URL or an existing audio file path")
            return
        jid = uuid.uuid4().hex[:8]
        log_path = JOBS_DIR / f"{jid}.log"
        # store a short label for the jobs table — file basename for local re-analyses
        label = src if is_url else Path(src).name
        job = {
            "id": jid, "url": label, "src": src, "is_url": is_url,
            "status": "running", "log": str(log_path),
            "started": time.time(), "pid": None, "rc": None,
        }
        JOBS[jid] = job
        _persist_jobs()
        print(f"  [job {jid}] start  · {label}  · log → {log_path.relative_to(ROOT)}")

        def run():
            try:
                with log_path.open("wb") as lf:
                    # echo command + start time at the top of the log so it's self-describing
                    header = (
                        f"# job {jid}\n# started {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                        f"# cmd: ./analyze.sh {src} --chop-mode highlights\n\n"
                    )
                    lf.write(header.encode())
                    lf.flush()
                    # `highlights` runs grid+oneshots+loops+curation so the report has
                    # scored loops and a curated "highlights" tab — without it the samples
                    # browser shows unscored oneshots only and looks empty per stem
                    proc = subprocess.Popen(
                        ["./analyze.sh", src, "--chop-mode", "highlights"],
                        cwd=str(ROOT),
                        stdout=lf, stderr=subprocess.STDOUT,
                    )
                    job["pid"] = proc.pid
                    _persist_jobs()
                    rc = proc.wait()
                job["rc"] = rc
                job["status"] = "done" if rc == 0 else "error"
            except Exception as e:
                job["status"] = "error"
                job["error"] = str(e)
                print(f"  [job {jid}] crashed · {e}", file=sys.stderr)
            job["ended"] = time.time()
            elapsed = int(job["ended"] - job["started"])
            print(f"  [job {jid}] {job['status']:7s} · {label}  · {elapsed}s  · rc={job.get('rc')}")
            _persist_jobs()

        threading.Thread(target=run, daemon=True).start()
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()


class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _report_sources_mtime() -> float:
    """Newest mtime of the files a rendered report depends on."""
    return max((ROOT / f).stat().st_mtime for f in ("analyze.py", "report_template.html"))


def _refresh_stale_reports():
    """At boot: regenerate every report.html that's older than analyze.py
    or the report template. Mirrors the per-request HMR path but eagerly,
    so reports aren't served stale just because nobody happened to visit them yet."""
    try:
        src_mt = _report_sources_mtime()
    except FileNotFoundError:
        return
    stale = [p for p in ROOT.glob("analysis/*/report.html") if p.stat().st_mtime < src_mt]
    if not stale:
        return
    print(f"→ refreshing {len(stale)} stale report(s)…")
    import importlib
    import analyze
    importlib.reload(analyze)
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
    _refresh_stale_reports()
    server = ThreadedServer(("127.0.0.1", port), Handler)
    print(f"→ Cipher server on http://localhost:{port}")
    print(f"→ {len(list_songs())} songs in library  ·  {len(JOBS)} job(s) on file  ·  ctrl+c to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n→ shutting down")
        server.shutdown()


if __name__ == "__main__":
    main()
