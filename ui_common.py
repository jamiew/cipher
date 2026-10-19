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

# ---- browser: a terminal-flavoured strip that scrolls away with the page ----

_NAV_STYLE = """<style>
:root{--rainbow:linear-gradient(90deg,#ff8fab,#ffb86b,#ffe27a,#8fe3a1,#7cc8ff,#a99bff)}
.cx-nav{display:flex;align-items:center;gap:0.9rem;padding:0.45rem 1.2rem 0.5rem;background:#f5f6fa var(--rainbow) no-repeat bottom/100% 2px;
  font:0.82rem 'JetBrains Mono',ui-monospace,monospace;color:#545866;position:relative;z-index:50}
.cx-nav a,.cx-nav button{color:#545866;text-decoration:none;background:none;border:0;padding:0;font:inherit;cursor:pointer}
.cx-nav a:hover,.cx-nav button:hover{color:#6a4fd8}
.cx-nav .cx-crumb{display:flex;align-items:center;gap:0.4rem;min-width:0;overflow:hidden;white-space:nowrap}
.cx-nav .cx-crumb span{color:#16171d}
.cx-nav .cx-dbg{margin-left:auto;color:#8a8fa0;font-size:0.72rem;white-space:nowrap}
.cx-nav .cx-links{display:flex;gap:0.9rem}
.cx-nav .cx-links a[aria-current]{color:#6a4fd8}
.cx-nav .cx-links a[aria-current]::before{content:'▸'}
@media (max-width:720px){.cx-nav .cx-dbg{display:none}}
@media (prefers-color-scheme:dark){
  .cx-nav{background-color:#24252c;color:#b0b3bf}
  .cx-nav a,.cx-nav button{color:#b0b3bf}
  .cx-nav a:hover,.cx-nav button:hover,.cx-nav .cx-links a[aria-current]{color:#a99bff}
  .cx-nav .cx-crumb span{color:#ececf1}
  .cx-nav .cx-dbg{color:#8a8e9b}
}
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

# The desktop app follows the macOS layout people know from Music, Finder and Mail:
# a translucent sidebar on the leading edge for the app's areas (the traffic lights sit
# over it), and a toolbar with back/forward and the page title on the leading side and
# the primary action (+, analyze a song) on the trailing side. <html> gets padding for
# both; pages add --cx-bar to their own sticky offsets, and in a browser both are unset.
_BAR_STYLE = """<style>
html[data-shell=desktop]{--cx-bar:52px;--cx-side:212px;padding-top:var(--cx-bar);padding-left:var(--cx-side)}
/* in the app, accents follow the accent color picked in System Settings, like native apps */
@supports (color:AccentColor){html[data-shell=desktop]{--accent:AccentColor}}
html[data-shell=desktop].cx-noside{--cx-side:0px}
html[data-shell=desktop] #playerbar{left:calc(var(--cx-side) + 12px)}
.cx-side,.cx-bar{--ink:#1d1d22;--dim:#8a8d99;--fill:rgba(0,0,0,.06);--line:rgba(0,0,0,.09);--sel:rgba(106,79,216,.16);--tint:#6a4fd8;
  font:13px/1.2 -apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;color:var(--ink);
  -webkit-user-select:none;user-select:none;cursor:default;box-sizing:border-box}
.cx-side{position:fixed;top:0;left:0;bottom:0;width:var(--cx-side);z-index:1001;overflow:auto;
  padding:calc(var(--cx-bar) + 4px) 10px 16px;background:rgba(236,238,245,.82);
  -webkit-backdrop-filter:saturate(180%) blur(24px);backdrop-filter:saturate(180%) blur(24px);border-right:1px solid var(--line)}
html.cx-noside .cx-side{display:none}
.cx-side h3{margin:14px 8px 4px;padding:0;font:600 11px/1.2 -apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;
  text-transform:none;letter-spacing:normal;color:var(--dim)}
.cx-side h3:first-child{margin-top:2px}
.cx-side a{display:flex;align-items:center;gap:8px;height:28px;padding:0 8px;border-radius:6px;color:inherit;text-decoration:none;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cx-side a:hover{background:var(--fill)}
.cx-side a[aria-current]{background:var(--sel);background:color-mix(in srgb,AccentColor 20%,transparent)}
.cx-side svg{flex:none;width:16px;height:16px;fill:none;stroke:var(--tint);stroke:AccentColor;stroke-width:1.5;stroke-linecap:round;stroke-linejoin:round}
.cx-side .cx-song svg{stroke:var(--dim)}
.cx-side .cx-song span{overflow:hidden;text-overflow:ellipsis}
.cx-bar{position:fixed;top:0;left:var(--cx-side);right:0;z-index:1000;height:var(--cx-bar);display:flex;align-items:center;gap:6px;
  padding:0 12px;background:rgba(250,250,253,.8);-webkit-backdrop-filter:saturate(180%) blur(20px);
  backdrop-filter:saturate(180%) blur(20px);border-bottom:1px solid var(--line)}
html[data-os=mac].cx-noside .cx-bar{padding-left:84px}
.cx-bar button,.cx-bar a{font:inherit;color:inherit;text-decoration:none;background:none;border:0;cursor:default;
  width:30px;height:28px;border-radius:7px;display:grid;place-items:center;flex:none}
.cx-bar button:hover:not(:disabled),.cx-bar a:hover{background:var(--fill)}
.cx-bar button:disabled{opacity:.35}
.cx-bar svg{width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:1.6;stroke-linecap:round;stroke-linejoin:round}
.cx-bar .cx-title{flex:1;min-width:0;margin-left:4px;font-size:14px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;padding:16px 0}
html.cx-inactive .cx-bar,html.cx-inactive .cx-side{--ink:#a3a6b0;--tint:#a3a6b0}
/* the window chrome follows the system appearance, like the pages it frames */
@media (prefers-color-scheme:dark){
  .cx-side,.cx-bar{--ink:#ececf1;--dim:#8d909c;--fill:rgba(255,255,255,.07);--line:rgba(255,255,255,.1);--sel:rgba(169,155,255,.22);--tint:#a99bff}
  .cx-side{background:rgba(36,37,44,.82)}
  .cx-bar{background:rgba(28,29,34,.82)}
  html.cx-inactive .cx-bar,html.cx-inactive .cx-side{--ink:#6c6f7b;--tint:#6c6f7b}
}
@media (max-width:760px){html[data-shell=desktop]{--cx-side:0px}html[data-shell=desktop] .cx-side{display:none}}
</style>"""

# 16px line glyphs in the spirit of SF Symbols
_ICONS = {
    "Library": '<rect x="2" y="2" width="5" height="5" rx="1"/><rect x="9" y="2" width="5" height="5" rx="1"/>'
               '<rect x="2" y="9" width="5" height="5" rx="1"/><rect x="9" y="9" width="5" height="5" rx="1"/>',
    "Samples": '<path d="M2 8h1M5 5v6M8 2v12M11 5v6M14 8h-1"/>',
    "Digitakt": '<path d="M8 1.8 14 5v6l-6 3.2L2 11V5z"/><path d="M2 5l6 3.2L14 5M8 8.2V14"/>',
    "song": '<path d="M6 12.5V3.5l7-1.5v9"/><circle cx="4.5" cy="12.5" r="1.8"/><circle cx="11.5" cy="11" r="1.8"/>',
    "back": '<path d="M10 3 5 8l5 5"/>',
    "forward": '<path d="M6 3l5 5-5 5"/>',
    "sidebar": '<rect x="1.8" y="2.8" width="12.4" height="10.4" rx="2"/><path d="M6 3v10"/>',
    "add": '<path d="M8 3v10M3 8h10"/>',
}


def _icon(name: str) -> str:
    return f'<svg viewBox="0 0 16 16" aria-hidden="true">{_ICONS[name]}</svg>'


# Back/forward grey out like native buttons when there is nowhere to go, the chrome dims
# while the window is in the background, the sidebar toggle remembers its state, and
# double-clicking the toolbar zooms the window.
_BAR_SCRIPT = """<script>
(() => {
  const root = document.documentElement;
  if (localStorage.getItem('cx-noside')) root.classList.add('cx-noside');
  const back = document.querySelector('.cx-back'), fwd = document.querySelector('.cx-fwd');
  const nav = window.navigation;
  back.disabled = nav && 'canGoBack' in nav ? !nav.canGoBack : history.length < 2;
  if (nav && 'canGoForward' in nav) fwd.disabled = !nav.canGoForward;
  back.addEventListener('click', () => history.back());
  fwd.addEventListener('click', () => history.forward());
  document.querySelector('.cx-toggle').addEventListener('click', () => {
    const hidden = root.classList.toggle('cx-noside');
    hidden ? localStorage.setItem('cx-noside', '1') : localStorage.removeItem('cx-noside');
  });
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
  max-height:calc(100vh - 80px);overflow:auto;font:13px/1.35 -apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif}
.cx-sheet h2{font-size:15px;font-weight:600;margin:0 0 12px;display:flex;justify-content:space-between}
.cx-sheet h2 small{font-weight:400;color:var(--dim);font-size:12px}
.cx-sheet h3{font-size:11px;color:var(--dim);margin:14px 0 6px;font-weight:600}
.cx-sheet dl{display:grid;grid-template-columns:6.5rem 1fr;gap:6px 16px;margin:0}
.cx-sheet dt{display:flex;gap:4px;justify-content:flex-end}
.cx-sheet dd{margin:0}
.cx-sheet kbd{font:inherit;font-size:12px;min-width:1.5em;text-align:center;padding:1px 6px;border-radius:5px;
  background:var(--key);border:1px solid var(--line);border-bottom-width:2px}
.cx-toast{position:fixed;left:50%;bottom:28px;transform:translateX(-50%);z-index:2001;padding:9px 16px;border-radius:9px;
  background:rgba(22,20,15,.88);color:#fbfaf7;font:13px/1.3 -apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;
  box-shadow:0 8px 30px rgba(0,0,0,.25);pointer-events:none;transition:opacity .25s}
.cx-toast[hidden]{display:block;opacity:0}
html[data-shell=desktop] .cx-panel{-webkit-backdrop-filter:blur(24px);backdrop-filter:blur(24px);background:rgba(251,250,247,.9)}
@media (prefers-color-scheme:dark){
  .cx-sheet{--panel:#24252c;--ink:#ececf1;--dim:#8a8e9b;--key:#2c2e36;--line:#3a3d48;background:rgba(0,0,0,.45)}
  .cx-toast{background:rgba(44,46,54,.92);color:#ececf1;box-shadow:0 8px 30px rgba(0,0,0,.5)}
  html[data-shell=desktop] .cx-panel{background:rgba(36,37,44,.9)}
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


def nav_bar(here: str, shell: str | None = None, recent: list[tuple[str, str]] | None = None) -> str:
    """The shared chrome plus keyboard shortcuts. In a browser: back button, a breadcrumb
    on sub-pages, and links. In the desktop app (`shell` names the OS: mac, windows or
    linux) a macOS-style sidebar with the app's areas and `recent` songs (title, url),
    and a toolbar in the window's title bar."""
    keys = _KEYS_STYLE + _KEYS_SCRIPT
    if shell:
        def row(label: str, href: str, icon: str, current: bool, cls: str = "") -> str:
            return (f'<a class="{cls}" href="{html.escape(href, quote=True)}"{" aria-current=page" if current else ""}>'
                    f'{_icon(icon)}<span>{html.escape(label)}</span></a>')
        areas = "".join(row("Digitakt Packs" if label == "Digitakt" else label, href, label, label == here)
                        for label, href in _NAV_LINKS)
        songs = "".join(row(title, url, "song", title == here, "cx-song") for title, url in recent or [])
        drag = "pywebview-drag-region" if shell == "mac" else ""
        # a div, not <aside>: pages style their own <aside> (the Digitakt pack panel)
        side = (f'<div class="cx-side {drag}" role="navigation" aria-label="Sidebar"><h3>Cipher</h3>{areas}'
                + (f'<h3>Recent</h3>{songs}' if songs else "") + '</div>')
        mod = "⌘" if shell == "mac" else "Ctrl+"
        # pywebview drags the window from elements with this class (see desktop.py); only
        # the macOS window lacks a normal title bar to drag
        return (f'{_BAR_STYLE}{side}<nav class="cx-bar {drag}" aria-label="Toolbar">'
                f'<button class="cx-toggle" type="button" title="Show or hide the sidebar" aria-label="Sidebar">{_icon("sidebar")}</button>'
                f'<button class="cx-back" type="button" title="Back ({mod}[)" aria-label="Back">{_icon("back")}</button>'
                f'<button class="cx-fwd" type="button" title="Forward ({mod}])" aria-label="Forward">{_icon("forward")}</button>'
                f'<div class="cx-title {drag}">{html.escape(here)}</div>'
                f'<a class="cx-add" href="/" title="Analyze a song ({mod}O for a file)" aria-label="Analyze a song">{_icon("add")}</a>'
                f'</nav>{_BAR_SCRIPT}{keys}')
    # the window or tab title already says Cipher, so the crumb only names sub-pages
    crumb = f'<a href="/">library</a> / <span>{html.escape(here)}</span>' if here != "Library" else ""
    links = "".join(
        f'<a href="{href}"{" aria-current=page" if label == here else ""}>{label.lower()}</a>'
        for label, href in _NAV_LINKS
    )
    return (f'{_NAV_STYLE}<nav class="cx-nav" aria-label="Site">'
            f'<button class="cx-back" type="button" title="Back (⌘[)">‹ back</button>'
            f'<div class="cx-crumb">{crumb}</div>'
            f'<span class="cx-dbg" aria-hidden="true"></span><div class="cx-links">{links}</div></nav>'
            f'{_NAV_SCRIPT}{keys}')


def display_title(stem: str) -> str:
    """A song file's name without the trailing YouTube id: "Song [dQw4w9WgXcQ]" → "Song"."""
    return re.sub(r"\s*\[[\w-]{11}\]$", "", stem) or stem
