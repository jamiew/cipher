"""Small UI pieces shared by the server's pages."""

import html
import re

FAVICON_SVG = (
    "%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E"
    "%3Crect width='64' height='64' rx='12' fill='%236a4fd8'/%3E"
    "%3Cg fill='%23fbfaf7'%3E"
    "%3Crect x='10' y='28' width='4' height='8' rx='2'/%3E"
    "%3Crect x='18' y='22' width='4' height='20' rx='2'/%3E"
    "%3Crect x='26' y='14' width='4' height='36' rx='2'/%3E"
    "%3Crect x='34' y='20' width='4' height='24' rx='2'/%3E"
    "%3Crect x='42' y='10' width='4' height='44' rx='2'/%3E"
    "%3Crect x='50' y='26' width='4' height='12' rx='2'/%3E"
    "%3C/g%3E%3C/svg%3E"
)

_NAV_LINKS = (("Library", "/"), ("Samples", "/samples"), ("Digitakt", "/digitakt"))

_NAV_STYLE = """<style>
:root{--rainbow:linear-gradient(90deg,#ff8fab,#ffb86b,#ffe27a,#8fe3a1,#7cc8ff,#a99bff)}
.cx-nav{display:flex;align-items:center;gap:0.9rem;padding:0.45rem 1.2rem 0.5rem;background:#f5f6fa var(--rainbow) no-repeat bottom/100% 2px;
  font:0.82rem 'JetBrains Mono',ui-monospace,monospace;color:#545866;position:relative;z-index:50}
.cx-nav a,.cx-nav button{color:#545866;text-decoration:none;background:none;border:0;padding:0;font:inherit;cursor:pointer}
.cx-nav a:hover,.cx-nav button:hover{color:#6a4fd8}
.cx-nav .cx-crumb{display:flex;align-items:center;gap:0.4rem;min-width:0;overflow:hidden;white-space:nowrap}
.cx-nav .cx-crumb span{color:#16171d}
.cx-nav .cx-cursor{width:0.55em;height:1.05em;background:#a99bff;animation:cx-blink 1.06s steps(1) infinite}
@keyframes cx-blink{50%{opacity:0}}
.cx-nav .cx-dbg{margin-left:auto;color:#8a8fa0;font-size:0.72rem;white-space:nowrap}
.cx-nav .cx-links{display:flex;gap:0.9rem}
.cx-nav .cx-links a[aria-current]{color:#6a4fd8}
.cx-nav .cx-links a[aria-current]::before{content:'▸'}
@media (max-width:720px){.cx-nav .cx-dbg{display:none}}
</style>"""

# The desktop window has no browser chrome, so back/forward live here too: the button,
# Cmd+[ / Cmd+], and Alt+arrows. The rest is terminal flavour: the page name decodes
# out of random glyphs, and a status readout ticks fps and the clock.
_NAV_SCRIPT = """<script>
(() => {
  const back = document.querySelector('.cx-back');
  if (history.length < 2) back.hidden = true;
  back.addEventListener('click', () => history.back());
  addEventListener('keydown', e => {
    if (e.target.closest('input,textarea,select,[contenteditable]')) return;
    const fwd = (e.metaKey && e.key === ']') || (e.altKey && e.key === 'ArrowRight');
    if ((e.metaKey && e.key === '[') || (e.altKey && e.key === 'ArrowLeft')) { e.preventDefault(); history.back(); }
    else if (fwd) { e.preventDefault(); history.forward(); }
  });
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const GLYPHS = '░▒▓█/\\\\|<>=+*#%@0123456789ABCDEFXYZ';
  for (const el of document.querySelectorAll('.cx-crumb span, [data-scramble]')) {
    const text = el.textContent;
    let tick = 0;
    const id = setInterval(() => {
      tick++;
      el.textContent = [...text].map((c, i) => c === ' ' || i < tick - 4 ? c : GLYPHS[Math.floor(Math.random() * GLYPHS.length)]).join('');
      if (tick - 4 >= text.length) { el.textContent = text; clearInterval(id); }
    }, 28);
  }
  const dbg = document.querySelector('.cx-dbg');
  let frames = 0, last = performance.now();
  (function count(now) {
    frames++;
    if (now - last >= 1000) {
      dbg.textContent = `${Math.round(frames * 1000 / (now - last))}fps · ${new Date().toTimeString().slice(0, 8)}`;
      frames = 0; last = now;
    }
    requestAnimationFrame(count);
  })(last);
})();
</script>"""


def nav_bar(here: str) -> str:
    """Back button, a `cipher / <page>` breadcrumb and links to the main pages."""
    crumb = '<a href="/">cipher</a>'
    if here != "Library":
        crumb += f" / <span>{html.escape(here)}</span>"
    links = "".join(
        f'<a href="{href}"{" aria-current=page" if label == here else ""}>{label.lower()}</a>'
        for label, href in _NAV_LINKS
    )
    return (f'{_NAV_STYLE}<nav class="cx-nav" aria-label="Site">'
            f'<button class="cx-back" type="button" title="Back (⌘[)">‹ back</button>'
            f'<div class="cx-crumb">{crumb}<i class="cx-cursor" aria-hidden="true"></i></div>'
            f'<span class="cx-dbg" aria-hidden="true"></span><div class="cx-links">{links}</div></nav>{_NAV_SCRIPT}')


def display_title(stem: str) -> str:
    """A song file's name without the trailing YouTube id: "Song [dQw4w9WgXcQ]" → "Song"."""
    return re.sub(r"\s*\[[\w-]{11}\]$", "", stem) or stem
