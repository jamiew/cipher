"""Small UI pieces shared by the server's pages."""

import html

FAVICON_SVG = (
    "%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E"
    "%3Crect width='64' height='64' rx='12' fill='%237a1b14'/%3E"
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

# ---- browser: a terminal-flavoured strip that scrolls away with the page ----

_NAV_STYLE = """<style>
.cx-nav{display:flex;align-items:center;gap:0.9rem;padding:0.45rem 1.2rem;border-bottom:1px solid #d9d2c3;
  background:#f3eee3;font:0.82rem 'JetBrains Mono',ui-monospace,monospace;color:#56524a;position:relative;z-index:50}
.cx-nav a,.cx-nav button{color:#56524a;text-decoration:none;background:none;border:0;padding:0;font:inherit;cursor:pointer}
.cx-nav a:hover,.cx-nav button:hover{color:#7a1b14}
.cx-nav .cx-mode{background:#16140f;color:#f3eee3;padding:0 0.45rem;font-weight:700;letter-spacing:0.08em;font-size:0.72rem}
.cx-nav .cx-crumb{display:flex;align-items:center;gap:0.4rem;min-width:0;overflow:hidden;white-space:nowrap}
.cx-nav .cx-crumb span{color:#16140f}
.cx-nav .cx-cursor{width:0.55em;height:1.05em;background:#7a1b14;animation:cx-blink 1.06s steps(1) infinite}
@keyframes cx-blink{50%{opacity:0}}
.cx-nav .cx-dbg{margin-left:auto;color:#a09a8c;font-size:0.72rem;white-space:nowrap}
.cx-nav .cx-links{display:flex;gap:0.9rem}
.cx-nav .cx-links a[aria-current]{color:#7a1b14}
.cx-nav .cx-links a[aria-current]::before{content:'▸'}
@media (max-width:720px){.cx-nav .cx-dbg,.cx-nav .cx-mode{display:none}}
</style>"""

# The page name decodes out of random glyphs, and a status readout ticks fps and the clock.
_NAV_SCRIPT = """<script>
(() => {
  const back = document.querySelector('.cx-back');
  if (history.length < 2) back.hidden = true;
  back.addEventListener('click', () => history.back());
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const GLYPHS = '░▒▓█/\\\\|<>=+*#%@0123456789ABCDEFXYZ';
  for (const el of document.querySelectorAll('.cx-crumb span')) {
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

# --cx-bar is the toolbar height. The toolbar is fixed to the top of the window and
# <html> gets that much padding, so it works whatever margins a page gives <body>. Pages
# add it to their own sticky offsets (top: var(--cx-bar, 0px)); in a browser it is unset.
_BAR_STYLE = """<style>
html[data-shell=desktop]{--cx-bar:38px;padding-top:var(--cx-bar)}
.cx-bar{--ink:#1d1b18;--dim:#86817a;--fill:rgba(0,0,0,.06);--seg:#fff;--line:rgba(0,0,0,.1);
  position:fixed;top:0;left:0;right:0;z-index:1000;box-sizing:border-box;height:var(--cx-bar);
  display:flex;align-items:center;gap:10px;
  padding:0 10px;background:rgba(246,243,236,.78);-webkit-backdrop-filter:saturate(180%) blur(20px);
  backdrop-filter:saturate(180%) blur(20px);border-bottom:1px solid var(--line);color:var(--ink);
  font:13px/1 -apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;
  -webkit-user-select:none;user-select:none;cursor:default}
html[data-os=mac] .cx-bar{padding-left:80px}
.cx-bar button,.cx-bar a{font:inherit;color:inherit;text-decoration:none;background:none;border:0;cursor:default}
.cx-bar .cx-hist{display:flex;gap:2px}
.cx-bar .cx-hist button{width:28px;height:24px;border-radius:6px;display:grid;place-items:center;color:var(--ink)}
.cx-bar .cx-hist button:hover:not(:disabled),.cx-bar .cx-help:hover{background:var(--fill)}
.cx-bar .cx-hist button:disabled{color:var(--dim);opacity:.55}
.cx-bar .cx-hist svg{width:9px;height:14px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.cx-bar .cx-title{flex:1;min-width:0;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;padding:12px 0}
.cx-bar .cx-seg{display:flex;padding:2px;border-radius:7px;background:var(--fill)}
.cx-bar .cx-seg a{padding:4px 11px;border-radius:5px;font-size:12px}
.cx-bar .cx-seg a[aria-current]{background:var(--seg);box-shadow:0 1px 2px rgba(0,0,0,.14),0 0 0 .5px rgba(0,0,0,.06)}
.cx-bar .cx-help{width:24px;height:24px;border-radius:50%;font-size:13px;font-weight:600;color:var(--dim)}
html.cx-inactive .cx-bar{--ink:#a7a29a;background:rgba(240,237,231,.9)}
html.cx-inactive .cx-bar .cx-seg a[aria-current]{box-shadow:none}
@media (prefers-color-scheme:dark){
  .cx-bar{--ink:#ebe7e0;--dim:#8f8a82;--fill:rgba(255,255,255,.08);--seg:rgba(255,255,255,.2);--line:rgba(0,0,0,.6);
    background:rgba(38,36,33,.8)}
  .cx-bar .cx-seg a[aria-current]{box-shadow:0 1px 2px rgba(0,0,0,.4)}
  html.cx-inactive .cx-bar{--ink:#8d887f;--seg:rgba(255,255,255,.1);background:rgba(32,30,28,.92)}
}
</style>"""

_CHEVRON = '<svg viewBox="0 0 9 14" aria-hidden="true"><path d="{}"/></svg>'

# Back/forward greyed out like native buttons when there is nowhere to go, the toolbar
# dims while the window is in the background, and double-clicking it zooms the window.
_BAR_SCRIPT = """<script>
(() => {
  const root = document.documentElement;
  const back = document.querySelector('.cx-back'), fwd = document.querySelector('.cx-fwd');
  const nav = window.navigation;
  back.disabled = nav && 'canGoBack' in nav ? !nav.canGoBack : history.length < 2;
  if (nav && 'canGoForward' in nav) fwd.disabled = !nav.canGoForward;
  back.addEventListener('click', () => history.back());
  fwd.addEventListener('click', () => history.forward());
  document.querySelector('.cx-help').addEventListener('click', () => window.cipherShortcuts());
  const active = () => root.classList.toggle('cx-inactive', !document.hasFocus());
  addEventListener('focus', active); addEventListener('blur', active); active();
  if (root.dataset.os === 'mac') document.querySelector('.cx-bar').addEventListener('dblclick', e => {
    if (e.target.classList.contains('pywebview-drag-region')) fetch('/api/shell/zoom', { method: 'POST' });
  });
})();
</script>"""

# ---- keyboard shortcuts and the `?` cheat sheet, in both modes ----

_KEYS_STYLE = """<style>
.cx-sheet{--panel:#fbfaf7;--ink:#16140f;--dim:#7c766c;--key:#efe9dc;--line:#d9d2c3;
  position:fixed;inset:0;z-index:2000;display:grid;place-items:center;background:rgba(22,20,15,.28)}
.cx-sheet[hidden]{display:none}
.cx-sheet .cx-panel{background:var(--panel);color:var(--ink);border:1px solid var(--line);border-radius:12px;
  box-shadow:0 18px 60px rgba(0,0,0,.28);padding:18px 22px 20px;width:min(560px,calc(100vw - 40px));
  max-height:calc(100vh - 80px);overflow:auto;font:13px/1.35 'JetBrains Mono',ui-monospace,monospace}
.cx-sheet h2{font-size:15px;font-weight:600;margin:0 0 12px;display:flex;justify-content:space-between}
.cx-sheet h2 small{font-weight:400;color:var(--dim);font-size:12px}
.cx-sheet h3{font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--dim);margin:14px 0 6px;font-weight:600}
.cx-sheet dl{display:grid;grid-template-columns:6.5rem 1fr;gap:6px 16px;margin:0}
.cx-sheet dt{display:flex;gap:4px;justify-content:flex-end}
.cx-sheet dd{margin:0}
.cx-sheet kbd{font:inherit;font-size:12px;min-width:1.5em;text-align:center;padding:1px 6px;border-radius:5px;
  background:var(--key);border:1px solid var(--line);border-bottom-width:2px}
.cx-toast{position:fixed;left:50%;bottom:28px;transform:translateX(-50%);z-index:2001;padding:9px 16px;border-radius:9px;
  background:rgba(22,20,15,.88);color:#fbfaf7;font:13px/1.3 'JetBrains Mono',ui-monospace,monospace;
  box-shadow:0 8px 30px rgba(0,0,0,.25);pointer-events:none;transition:opacity .25s}
.cx-toast[hidden]{display:block;opacity:0}
html[data-shell=desktop] .cx-panel,html[data-shell=desktop] .cx-toast{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif}
html[data-shell=desktop] .cx-panel{-webkit-backdrop-filter:blur(24px);backdrop-filter:blur(24px);background:rgba(251,250,247,.9)}
@media (prefers-color-scheme:dark){
  html[data-shell=desktop] .cx-sheet{--panel:#2a2825;--ink:#ebe7e0;--dim:#9a958c;--key:#3a3733;--line:#4a4640}
  html[data-shell=desktop] .cx-panel{background:rgba(42,40,37,.92)}
}
</style>"""

# Shortcuts the macOS app's menu bar already owns (data-os=mac in the app) are left to it,
# so one key press never runs twice. Elsewhere the page handles them, calling back into
# the app through /api/shell/<action> for the native parts (file dialog, clipboard, Finder).
_KEYS_SCRIPT = """<script>
(() => {
  const root = document.documentElement;
  const desktop = root.dataset.shell === 'desktop';
  const mac = /Mac|iPhone|iPad/.test(navigator.platform);
  const menuOwns = desktop && root.dataset.os === 'mac';
  const YOUTUBE = /^https?:\\/\\/((www|m|music)\\.)?(youtube\\.com|youtu\\.be)\\//i;

  const toast = document.createElement('div');
  toast.className = 'cx-toast'; toast.hidden = true; toast.setAttribute('role', 'status');
  let toastTimer = 0;
  window.cipherToast = text => {
    toast.textContent = text; toast.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(() => { toast.hidden = true; }, 2600);
  };

  async function shell(action) {
    const r = await fetch('/api/shell/' + action, { method: 'POST' });
    const out = r.ok ? await r.json() : { message: 'That only works in the Cipher app' };
    if (out.go) location.href = out.go; else if (out.message) cipherToast(out.message);
  }
  function analyzeUrl(url) {
    const form = Object.assign(document.createElement('form'), { method: 'POST', action: '/analyze' });
    form.append(Object.assign(document.createElement('input'), { type: 'hidden', name: 'url', value: url }));
    document.body.append(form); form.submit();
  }
  async function analyzeClipboard() {
    if (desktop) return shell('analyze-clipboard');
    let text = '';
    try { text = (await navigator.clipboard.readText()).trim(); } catch (e) {}
    if (YOUTUBE.test(text)) analyzeUrl(text); else cipherToast('No YouTube link on the clipboard');
  }
  function focusField(name) {
    const el = document.querySelector(`[data-shortcut="${name}"]`);
    if (!el) return false;
    el.focus(); if (el.select) el.select();
    return true;
  }
  function stopAudio() {
    document.querySelectorAll('audio,video').forEach(m => m.pause());
    // pages with players outside the DOM (the report's waveforms) listen for this
    dispatchEvent(new Event('cipher:stop'));
  }

  // [keys, what it does, shown when: true/false, or a selector the page must have];
  // Mod is ⌘ on a Mac and Ctrl elsewhere
  const SHEET = [
    ['Analyze', [
      [['Mod', 'O'], 'Analyze an audio file', desktop || '[data-shortcut=file]'],
      [['Mod', 'Shift', 'V'], 'Analyze the YouTube link on the clipboard', true],
      [['Mod', 'L'], 'Type a YouTube link (library)', desktop],
    ]],
    ['Go', [
      [['Mod', '1'], 'Library', desktop], [['Mod', '2'], 'Samples', desktop], [['Mod', '3'], 'Digitakt', desktop],
      [['Mod', '['], 'Back', true], [['Mod', ']'], 'Forward', true],
      [['Mod', 'R'], 'Reload', desktop],
      [['Mod', 'Shift', 'F'], 'Open the library folder', desktop],
    ]],
    ['On this page', [
      [['/'], 'Filter samples (samples, digitakt)', true],
      [['Space'], 'Play or pause the song (report)', true],
      [['Esc'], 'Stop audio', true],
      [['?'], 'Show these shortcuts', true],
    ]],
  ];
  const NAMES = mac ? { Mod: '⌘', Shift: '⇧', Alt: '⌥' } : { Mod: 'Ctrl', Shift: 'Shift', Alt: 'Alt' };
  const sheet = document.createElement('div');
  sheet.className = 'cx-sheet'; sheet.hidden = true;
  const shown = when => typeof when === 'string' ? !!document.querySelector(when) : when;
  sheet.addEventListener('click', e => { if (e.target === sheet) sheet.hidden = true; });
  window.cipherShortcuts = () => {
    // built on open, once the page below the bar exists
    sheet.innerHTML = '<div class="cx-panel" role="dialog" aria-modal="true" aria-label="Keyboard shortcuts">'
      + '<h2>Keyboard shortcuts <small>Esc to close</small></h2>'
      + SHEET.map(([title, rows]) => `<h3>${title}</h3><dl>` + rows.filter(r => shown(r[2])).map(([keys, label]) =>
          `<dt>${keys.map(k => `<kbd>${NAMES[k] || k}</kbd>`).join('')}</dt><dd>${label}</dd>`).join('') + '</dl>').join('')
      + '</div>';
    sheet.hidden = !sheet.hidden;
  };
  document.body.append(sheet, toast);

  addEventListener('keydown', e => {
    if (e.defaultPrevented || e.isComposing) return;
    const mod = mac ? e.metaKey && !e.ctrlKey : e.ctrlKey && !e.metaKey;
    const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
    const typing = e.target instanceof Element && e.target.closest('input,textarea,select,[contenteditable]');
    let run = null;
    if (!sheet.hidden && key === 'Escape') run = () => { sheet.hidden = true; };
    else if (e.altKey && !mod && (key === 'ArrowLeft' || key === 'ArrowRight') && !typing)
      run = () => key === 'ArrowLeft' ? history.back() : history.forward();
    else if (mod && !e.altKey && key === 'f' && !e.shiftKey && document.querySelector('[data-shortcut=filter]'))
      run = () => focusField('filter');
    else if (mod && !e.altKey && !e.shiftKey && key === 'l' && desktop && document.querySelector('[data-shortcut=url]'))
      run = () => focusField('url');
    else if (mod && !e.altKey && !menuOwns) {
      if (key === '[' || key === ']') run = () => key === '[' ? history.back() : history.forward();
      else if (key === 'o' && !e.shiftKey && desktop) run = () => shell('open-file');
      else if (key === 'o' && !e.shiftKey && document.querySelector('[data-shortcut=file]'))
        run = () => document.querySelector('[data-shortcut=file]').click();
      else if (key === 'v' && e.shiftKey) run = analyzeClipboard;
      else if (desktop && !e.shiftKey && ['1', '2', '3'].includes(key))
        run = () => { location.href = ['/', '/samples', '/digitakt'][Number(key) - 1]; };
      else if (desktop && key === 'f' && e.shiftKey) run = () => shell('open-folder');
      else if (desktop && key === 'r' && !e.shiftKey) run = () => location.reload();
    } else if (!mod && !e.ctrlKey && !e.metaKey && !e.altKey && !typing) {
      if (key === '?') run = window.cipherShortcuts;
      else if (key === '/' && document.querySelector('[data-shortcut=filter]')) run = () => focusField('filter');
      else if (key === 'Escape') run = stopAudio;
    }
    if (run) { e.preventDefault(); run(); }
  });
})();
</script>"""


def nav_bar(here: str, shell: str | None = None) -> str:
    """The shared top bar plus keyboard shortcuts. In a browser: back button, a
    `cipher / <page>` breadcrumb and links. In the desktop app (`shell` names the OS:
    mac, windows or linux) a toolbar that sits in the window's title bar instead."""
    keys = _KEYS_STYLE + _KEYS_SCRIPT
    if shell:
        links = "".join(
            f'<a href="{href}"{" aria-current=page" if label == here else ""}>{label}</a>'
            for label, href in _NAV_LINKS
        )
        mod = "⌘" if shell == "mac" else "Ctrl+"
        # pywebview drags the window from elements with this class (see desktop.py); only
        # the macOS window lacks a normal title bar to drag
        drag = "pywebview-drag-region" if shell == "mac" else ""
        return (f'{_BAR_STYLE}<nav class="cx-bar {drag}" aria-label="Site"><div class="cx-hist">'
                f'<button class="cx-back" type="button" title="Back ({mod}[)" aria-label="Back">'
                f'{_CHEVRON.format("M7.5 1.5 2 7l5.5 5.5")}</button>'
                f'<button class="cx-fwd" type="button" title="Forward ({mod}])" aria-label="Forward">'
                f'{_CHEVRON.format("M1.5 1.5 7 7l-5.5 5.5")}</button></div>'
                f'<div class="cx-title {drag}">{html.escape(here)}</div>'
                f'<div class="cx-seg">{links}</div>'
                f'<button class="cx-help" type="button" title="Keyboard shortcuts (?)" aria-label="Keyboard shortcuts">?</button>'
                f'</nav>{_BAR_SCRIPT}{keys}')
    crumb = '<a href="/">cipher</a>'
    if here != "Library":
        crumb += f" / <span>{html.escape(here)}</span>"
    links = "".join(
        f'<a href="{href}"{" aria-current=page" if label == here else ""}>{label.lower()}</a>'
        for label, href in _NAV_LINKS
    )
    return (f'{_NAV_STYLE}<nav class="cx-nav" aria-label="Site"><span class="cx-mode" aria-hidden="true">NORMAL</span>'
            f'<button class="cx-back" type="button" title="Back (⌘[)">‹ back</button>'
            f'<div class="cx-crumb">{crumb}<i class="cx-cursor" aria-hidden="true"></i></div>'
            f'<span class="cx-dbg" aria-hidden="true"></span><div class="cx-links">{links}</div></nav>'
            f'{_NAV_SCRIPT}{keys}')
