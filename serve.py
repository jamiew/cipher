"""Local dev server for Analisi: serves all the reports plus a homepage listing
analyzed songs and a form to kick off a new analysis from a youtube URL."""

import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs

ROOT = Path(__file__).parent.resolve()
JOBS_DIR = ROOT / ".jobs"
JOBS_DIR.mkdir(exist_ok=True)
JOBS: dict[str, dict] = {}

# poor-man HMR: injected into report.html responses. polls analyze.py's mtime
# and reloads when it changes so template edits show up without a manual refresh.
_HMR_SCRIPT = """<script>
(function() {
  let last = null;
  setInterval(async () => {
    try {
      const r = await fetch('/api/mtime', { cache: 'no-store' });
      if (!r.ok) return;
      const { mtime } = await r.json();
      if (last === null) { last = mtime; return; }
      if (mtime !== last) {
        console.log('[hmr] analyze.py changed, reloading');
        location.reload();
      }
    } catch (e) {}
  }, 1000);
})();
</script>"""


def _load_song(slug_dir: Path) -> dict | None:
    aj = slug_dir / "analysis.json"
    if not aj.exists():
        return None
    try:
        data = json.loads(aj.read_text())
    except Exception:
        return None
    cover = None
    for c in ("cover.jpg", "cover.svg"):
        if (slug_dir / c).exists():
            cover = c
            break
    return {
        "slug": slug_dir.name,
        "title": Path(data["input"]).stem,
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
        song_cards += f"""
    <a class="song-card" href="{s['report']}">
      <div class="cover">{cover_html}</div>
      <div class="meta">
        <div class="title">{s['title']}</div>
        <div class="stats"><span>{_sharp(s['key'])}</span><span>{s['bpm']:.0f} bpm</span><span>{_fmt_mss(s['duration'])}</span></div>
        <div class="badges">{badges}</div>
      </div>
    </a>"""

    jobs_html = ""
    if active_jobs or done_recent:
        rows = []
        for j in active_jobs:
            elapsed = int(time.time() - j["started"])
            rows.append(
                f'<tr class="job running"><td>⌛</td><td><code>{j["url"]}</code></td><td>running ({elapsed}s)</td></tr>'
            )
        for j in done_recent:
            icon = "✓" if j["status"] == "done" else "✗"
            cls = "ok" if j["status"] == "done" else "err"
            dur = int(j.get("ended", time.time()) - j["started"])
            rows.append(
                f'<tr class="job {cls}"><td>{icon}</td><td><code>{j["url"]}</code></td><td>{j["status"]} ({dur}s)</td></tr>'
            )
        jobs_html = (
            '<section class="jobs"><h2 class="display">Jobs</h2>'
            '<table>' + "".join(rows) + "</table></section>"
        )

    empty = '<p class="empty">no songs analyzed yet. paste a youtube URL above to start.</p>' if not songs else ""

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Analisi · music analysis library</title>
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
  .jobs code{{background:var(--paper-2);padding:1px 6px;border-radius:3px}}

  /* SONG GRID */
  .lib-head{{display:flex;align-items:baseline;justify-content:space-between;margin:3rem 0 1.2rem;border-top:1px solid var(--rule);padding-top:1rem}}
  .lib-head h2{{font-family:'Fraunces',Georgia,serif;font-weight:380;font-variation-settings:"opsz" 96;font-size:2.2rem;line-height:1;margin:0;color:var(--ink)}}
  .lib-head h2 em{{font-style:italic;color:var(--ink-soft);font-weight:340}}
  .lib-count{{font-family:'JetBrains Mono',monospace;font-size:0.72rem;text-transform:uppercase;letter-spacing:0.18em;color:var(--ink-faint)}}

  .songs{{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:1.4rem}}
  .song-card{{display:flex;flex-direction:column;text-decoration:none;color:var(--ink);background:var(--paper-2);border:1px solid var(--rule);border-radius:6px;overflow:hidden;transition:transform 0.15s,border-color 0.15s,box-shadow 0.15s}}
  .song-card:hover{{transform:translateY(-3px);border-color:var(--ink-soft);box-shadow:4px 6px 0 rgba(0,0,0,0.04)}}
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
  <h1 class="title">Analisi</h1>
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
// harmonograph — slow decaying coupled-pendulum figure, classy & musical
(() => {{
  const canvas = document.querySelector('.mast-art');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const PAPER = '#fbfaf7';
  const INK_PALETTE = [
    'rgba(22,20,15,0.40)', 'rgba(22,20,15,0.40)', 'rgba(22,20,15,0.40)',
    'rgba(122,27,20,0.46)', 'rgba(200,149,41,0.55)'
  ];
  let W = 0, H = 0, dpr = 1;

  function resize() {{
    dpr = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
    const r = canvas.getBoundingClientRect();
    W = r.width; H = r.height;
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = PAPER;
    ctx.fillRect(0, 0, W, H);
  }}
  resize();
  window.addEventListener('resize', () => {{ resize(); fig = makeFig(); t = 0; }});

  // ratios near small-integer harmonic ratios — the consonant ones
  const RATIOS = [[2,3],[3,4],[3,5],[4,5],[5,6],[5,7],[2,5]];
  function rand(a,b) {{ return a + Math.random() * (b - a); }}

  function makeFig() {{
    const [p, q] = RATIOS[(Math.random() * RATIOS.length) | 0];
    const base = rand(1.6, 2.4);
    // tiny detuning so the figure precesses slowly — never quite closes
    const fx1 = base * p * (1 + rand(-0.004, 0.004));
    const fy1 = base * q * (1 + rand(-0.004, 0.004));
    const fx2 = base * (p + (Math.random() < 0.5 ? 1 : -1)) * (1 + rand(-0.01, 0.01));
    const fy2 = base * (q + (Math.random() < 0.5 ? 1 : -1)) * (1 + rand(-0.01, 0.01));
    return {{
      fx1, fy1, fx2, fy2,
      px1: rand(0, Math.PI*2), py1: rand(0, Math.PI*2),
      px2: rand(0, Math.PI*2), py2: rand(0, Math.PI*2),
      d1: rand(0.012, 0.022),
      d2: rand(0.020, 0.040),
      stroke: INK_PALETTE[(Math.random() * INK_PALETTE.length) | 0],
      lifeMs: rand(20000, 28000),
    }};
  }}

  function pt(f, t) {{
    const A = Math.exp(-f.d1 * t), B = Math.exp(-f.d2 * t) * 0.55;
    const x = A * Math.sin(f.fx1 * t + f.px1) + B * Math.sin(f.fx2 * t + f.px2);
    const y = A * Math.sin(f.fy1 * t + f.py1) + B * Math.sin(f.fy2 * t + f.py2);
    return [x, y];
  }}

  let fig = makeFig();
  let t = 0;
  let phase = 'draw';  // 'draw' | 'fade'
  let fadeStart = 0;
  let last = performance.now();

  // origin anchored near the wordmark on the left; figure radiates out toward
  // the right/top/bottom. since a harmonograph is symmetric about origin, the
  // left half of the curve clips off-canvas — which is what we want.
  function origin() {{ return [W * 0.18, H * 0.58]; }}
  function scale() {{ return Math.min(W * 0.62, H * 0.95); }}

  function step(now) {{
    const dt = Math.min(0.05, (now - last) / 1000);  // seconds; clamp tab-switch jumps
    last = now;

    if (phase === 'draw') {{
      const [ox, oy] = origin();
      const s = scale();
      ctx.strokeStyle = fig.stroke;
      ctx.lineWidth = 1.1;
      ctx.lineCap = 'round';
      ctx.beginPath();
      // sub-step for smoothness
      const steps = 6;
      const sdt = dt / steps;
      const [x0, y0] = pt(fig, t);
      ctx.moveTo(ox + x0 * s, oy + y0 * s);
      for (let i = 1; i <= steps; i++) {{
        const [x, y] = pt(fig, t + i * sdt);
        ctx.lineTo(ox + x * s, oy + y * s);
      }}
      ctx.stroke();
      t += dt;
      if (t * 1000 > fig.lifeMs) {{ phase = 'fade'; fadeStart = now; }}
    }} else {{
      const k = Math.min(1, (now - fadeStart) / 2200);
      ctx.fillStyle = 'rgba(251,250,247,' + (0.04 + k * 0.08).toFixed(3) + ')';
      ctx.fillRect(0, 0, W, H);
      if (k >= 1) {{
        ctx.fillStyle = PAPER;
        ctx.fillRect(0, 0, W, H);
        fig = makeFig(); t = 0; phase = 'draw';
      }}
    }}
    raf = requestAnimationFrame(step);
  }}

  let raf;
  if (reduced) {{
    // draw a single static figure, no animation
    const [ox, oy] = origin();
    const s = scale();
    ctx.strokeStyle = fig.stroke;
    ctx.lineWidth = 0.9;
    ctx.beginPath();
    const [x0, y0] = pt(fig, 0);
    ctx.moveTo(ox + x0 * s, oy + y0 * s);
    for (let tt = 0; tt < 18; tt += 0.012) {{
      const [x, y] = pt(fig, tt);
      ctx.lineTo(ox + x * s, oy + y * s);
    }}
    ctx.stroke();
  }} else {{
    raf = requestAnimationFrame(step);
  }}
}})();
</script>
</body></html>"""


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, fmt, *args):
        # quieter than default
        sys.stderr.write(f"  {self.address_string()} - {fmt % args}\n")

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/?"):
            html = render_homepage(port=self.server.server_port)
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
        if self.path.startswith("/api/mtime"):
            # poor-man HMR: report mtimes of files the report depends on so the
            # browser can reload when analyze.py changes
            paths = [ROOT / "analyze.py"]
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
        super().do_GET()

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
            src_mt = (ROOT / "analyze.py").stat().st_mtime
            rep_mt = report_path.stat().st_mtime
            if src_mt <= rep_mt:
                return
            slug = report_path.parent.name
            t_total = time.perf_counter()
            # lazy import: avoids loading librosa/torch at server start
            t0 = time.perf_counter()
            import importlib, analyze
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
        if self.path != "/analyze":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8", errors="replace")
        params = parse_qs(body)
        url = params.get("url", [""])[0].strip()
        if not url or not re.match(r"^https?://", url):
            self.send_error(400, "url required")
            return
        jid = uuid.uuid4().hex[:8]
        log_path = JOBS_DIR / f"{jid}.log"
        job = {"id": jid, "url": url, "status": "running", "log": str(log_path), "started": time.time()}
        JOBS[jid] = job

        def run():
            try:
                with log_path.open("wb") as lf:
                    rc = subprocess.call(
                        ["./analyze.sh", url, "--chop-mode", "oneshots"],
                        cwd=str(ROOT),
                        stdout=lf, stderr=subprocess.STDOUT,
                    )
                job["status"] = "done" if rc == 0 else "error"
            except Exception as e:
                job["status"] = "error"
                job["error"] = str(e)
            job["ended"] = time.time()

        threading.Thread(target=run, daemon=True).start()
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()


class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    port = int(os.environ.get("PORT", "8765"))
    server = ThreadedServer(("127.0.0.1", port), Handler)
    print(f"→ Analisi server on http://localhost:{port}")
    print(f"→ {len(list_songs())} songs in library  ·  ctrl+c to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n→ shutting down")
        server.shutdown()


if __name__ == "__main__":
    main()
