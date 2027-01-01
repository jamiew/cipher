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

_NAV_LINKS = (("Library", "/"), ("Samples", "/samples"), ("Digitakt Packs", "/digitakt"))

# ---- browser: a terminal-flavoured strip pinned to the top of every page ----

# --cx-bar is the height of the chrome pinned at the top in both modes (see _BAR_STYLE),
# so pages add it to their own sticky offsets and anchor margins.
_NAV_STYLE = """<style>
:root{--rainbow:linear-gradient(90deg,#ff8fab,#ffb86b,#ffe27a,#8fe3a1,#7cc8ff,#a99bff);--cx-bar:34px}
/* px, not rem: the pages set different root font sizes, and the strip should look the same on all of them */
.cx-nav{position:sticky;top:0;z-index:100;display:flex;align-items:center;gap:14px;height:var(--cx-bar);padding:0 12px 2px 18px;box-sizing:border-box;
  background:#f5f6fa var(--rainbow) no-repeat bottom/100% 2px;font:12px/1 'JetBrains Mono',ui-monospace,monospace;color:#545866}
.cx-nav a,.cx-nav button{color:#545866;text-decoration:none;background:none;border:0;padding:0;font:inherit;cursor:pointer;white-space:nowrap}
.cx-nav a:hover,.cx-nav button:hover{color:#6a4fd8}
.cx-nav .cx-back{flex:none}
.cx-nav .cx-crumb{display:flex;align-items:center;gap:6px;min-width:0;overflow:hidden;white-space:nowrap}
.cx-nav .cx-crumb .cx-here{color:#16171d;overflow:hidden;text-overflow:ellipsis}
/* the app's areas: a small segmented control, the same shape as a song page's section tabs */
.cx-nav .cx-links{display:flex;gap:2px;padding:2px;margin-left:auto;flex:none;background:rgba(0,0,0,.06);border-radius:7px}
.cx-nav .cx-links a{padding:4px 10px;border-radius:5px;line-height:14px}
.cx-nav .cx-links a[aria-current]{color:#16171d;background:#fff;box-shadow:0 .5px 1.5px rgba(0,0,0,.14)}
@media (prefers-color-scheme:dark){
  .cx-nav{background-color:#24252c;color:#b0b3bf}
  .cx-nav a,.cx-nav button{color:#b0b3bf}
  .cx-nav a:hover,.cx-nav button:hover{color:#a99bff}
  .cx-nav .cx-crumb .cx-here{color:#ececf1}
  .cx-nav .cx-links{background:rgba(255,255,255,.07)}
  .cx-nav .cx-links a[aria-current]{color:#ececf1;background:#5a5d6a;box-shadow:0 .5px 1.5px rgba(0,0,0,.45)}
}
/* phones: shorter links, no "library /" in the crumb (the links show it), and no back button (phones have their own) */
@media (max-width:600px){
  .cx-nav{gap:8px;padding:0 8px 2px 10px}
  .cx-nav .cx-links a{padding:4px 7px}
  .cx-nav .cx-wide,.cx-nav .cx-back{display:none}
}
</style>"""

# Back shows only when the previous page was one of ours, so it never leads off-site or
# to a blank tab. On sub-pages the page name decodes out of random glyphs.
_NAV_SCRIPT = """<script>
(() => {
  const back = document.querySelector('.cx-back');
  let fromHere = false;
  try { fromHere = history.length > 1 && new URL(document.referrer).origin === location.origin; } catch {}
  back.hidden = !fromHere;
  back.addEventListener('click', () => history.back());
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const GLYPHS = '░▒▓█/\\\\|<>=+*#%@0123456789ABCDEFXYZ';
  for (const el of document.querySelectorAll('.cx-crumb .cx-here')) {
    const text = el.textContent;
    let tick = 0;
    const id = setInterval(() => {
      tick++;
      el.textContent = [...text].map((c, i) => c === ' ' || i < tick - 4 ? c : GLYPHS[Math.floor(Math.random() * GLYPHS.length)]).join('');
      if (tick - 4 >= text.length) { el.textContent = text; clearInterval(id); }
    }, 28);
  }
})();
</script>"""

# The desktop app follows the macOS layout people know from Music, Finder and Mail:
# a translucent sidebar on the leading edge for the app's areas (the traffic lights sit
# over it), and a toolbar with back/forward and the page title (plus an optional
# subtitle) on the leading side, and the page's search field and the primary action
# (+, analyze a song) on the trailing side. <html> gets padding for both; pages add
# --cx-bar to their own sticky offsets (in a browser it is the nav strip's height).
_BAR_STYLE = """<style>
html[data-shell=desktop]{--cx-bar:52px;--cx-side:212px;padding-top:var(--cx-bar);padding-left:var(--cx-side)}
/* in the app, accents follow the accent color picked in System Settings, like native apps */
@supports (color:AccentColor){html[data-shell=desktop]{--accent:AccentColor}}
html[data-shell=desktop].cx-noside{--cx-side:0px}
html[data-shell=desktop] #playerbar{left:calc(var(--cx-side) + 12px)}
.cx-side,.cx-bar{--ink:#1d1d22;--dim:#8a8d99;--fill:rgba(0,0,0,.06);--line:rgba(0,0,0,.09);--field:rgba(0,0,0,.05);
  --sel:rgba(106,79,216,.16);--tint:var(--accent,#6a4fd8);
  font:13px/1.2 -apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;color:var(--ink);
  -webkit-user-select:none;user-select:none;cursor:default;box-sizing:border-box}
.cx-side{position:fixed;top:0;left:0;bottom:0;width:var(--cx-side);z-index:1001;overflow:auto;
  padding:calc(var(--cx-bar) + 4px) 10px 16px;background:rgba(236,238,245,.82);
  -webkit-backdrop-filter:saturate(180%) blur(24px);backdrop-filter:saturate(180%) blur(24px);border-right:1px solid var(--line)}
html.cx-noside .cx-side{display:none}
.cx-side h3{margin:14px 8px 4px;padding:0;font:600 11px/1.2 -apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;
  text-transform:none;letter-spacing:normal;color:var(--dim)}
.cx-side a{display:flex;align-items:center;gap:8px;height:28px;padding:0 8px;border-radius:6px;color:inherit;text-decoration:none;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cx-side a:hover{background:var(--fill)}
.cx-side a[aria-current]{background:var(--sel);background:color-mix(in srgb,var(--tint) 22%,transparent)}
.cx-side svg{flex:none;width:16px;height:16px;fill:none;stroke:var(--tint);stroke-width:1.5;stroke-linecap:round;stroke-linejoin:round}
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
/* title and subtitle stack in the middle of the bar, like a macOS window subtitle; the
   text lets clicks through so the whole block stays a drag region */
.cx-bar .cx-title{flex:1;min-width:0;align-self:stretch;margin-left:4px;display:flex;flex-direction:column;justify-content:center;gap:1px}
.cx-bar .cx-name,.cx-bar .cx-subtitle{pointer-events:none;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cx-bar .cx-name{font-size:15px;font-weight:600;line-height:18px}
.cx-bar .cx-subtitle{font-size:11px;line-height:14px;color:var(--dim)}
.cx-bar .cx-subtitle:empty{display:none}
/* a page's <input type=search data-toolbar-search> moves here (see the script) */
.cx-bar .cx-search{flex:0 1 auto;min-width:0;display:flex;margin:0 2px 0 6px}
.cx-bar .cx-search:empty{display:none}
html[data-shell=desktop] [data-toolbar-search]{visibility:hidden}
.cx-bar .cx-search input{visibility:visible;-webkit-appearance:none;appearance:none;box-sizing:border-box;width:200px;min-width:96px;max-width:100%;
  height:28px;margin:0;padding:0 8px 0 27px;border:0;border-radius:7px;box-shadow:inset 0 0 0 .5px var(--line);outline:none;
  background:var(--field) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='none' stroke='%238a8d99' stroke-width='1.7' stroke-linecap='round'%3E%3Ccircle cx='6.8' cy='6.8' r='4.8'/%3E%3Cpath d='m10.4 10.4 4 4'/%3E%3C/svg%3E") no-repeat 9px 50%/13px 13px;
  font:13px/1.2 -apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;color:var(--ink);cursor:text;
  -webkit-user-select:text;user-select:text;transition:width .2s ease}
.cx-bar .cx-search input::placeholder{color:var(--dim)}
.cx-bar .cx-search input::-webkit-search-decoration{display:none}
.cx-bar .cx-search input:focus{width:260px;box-shadow:0 0 0 3px rgba(106,79,216,.4);box-shadow:0 0 0 3px color-mix(in srgb,var(--tint) 45%,transparent)}
@media (prefers-reduced-motion:reduce){.cx-bar .cx-search input{transition:none}}
html.cx-inactive .cx-bar,html.cx-inactive .cx-side{--ink:#a3a6b0;--tint:#a3a6b0}
/* the window chrome follows the system appearance, like the pages it frames */
@media (prefers-color-scheme:dark){
  .cx-side,.cx-bar{--ink:#ececf1;--dim:#8d909c;--fill:rgba(255,255,255,.07);--line:rgba(255,255,255,.1);--field:rgba(255,255,255,.08);
    --sel:rgba(169,155,255,.22);--tint:var(--accent,#a99bff)}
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
    "Digitakt Packs": '<path d="M8 1.8 14 5v6l-6 3.2L2 11V5z"/><path d="M2 5l6 3.2L14 5M8 8.2V14"/>',
    "song": '<path d="M6 12.5V3.5l7-1.5v9"/><circle cx="4.5" cy="12.5" r="1.8"/><circle cx="11.5" cy="11" r="1.8"/>',
    "back": '<path d="M10 3 5 8l5 5"/>',
    "forward": '<path d="M6 3l5 5-5 5"/>',
    "sidebar": '<rect x="1.8" y="2.8" width="12.4" height="10.4" rx="2"/><path d="M6 3v10"/>',
    "add": '<path d="M8 3v10M3 8h10"/>',
}


def _icon(name: str) -> str:
    return f'<svg viewBox="0 0 16 16" aria-hidden="true">{_ICONS[name]}</svg>'


# Back/forward grey out like native buttons when there is nowhere to go, the chrome dims
# while the window is in the background, the sidebar toggle remembers its state (and
# tells the macOS menu bar, so View reads Show Sidebar or Hide Sidebar), double-clicking
# the toolbar zooms the window, and the page's toolbar search field moves into the bar.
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
  // the toggle's tooltip and the macOS View menu name what clicking will do next
  const toggle = document.querySelector('.cx-toggle');
  const syncSide = () => {
    const hidden = root.classList.contains('cx-noside');
    toggle.title = hidden ? 'Show Sidebar' : 'Hide Sidebar';
    if (root.dataset.os === 'mac')
      fetch('/api/shell/sidebar-' + (hidden ? 'hidden' : 'shown'), { method: 'POST' }).catch(() => {});
  };
  toggle.addEventListener('click', () => {
    const hidden = root.classList.toggle('cx-noside');
    hidden ? localStorage.setItem('cx-noside', '1') : localStorage.removeItem('cx-noside');
    syncSide();
  });
  syncSide();
  const active = () => root.classList.toggle('cx-inactive', !document.hasFocus());
  addEventListener('focus', active); addEventListener('blur', active); active();
  if (root.dataset.os === 'mac') document.querySelector('.cx-bar').addEventListener('dblclick', e => {
    if (e.target.classList.contains('pywebview-drag-region')) fetch('/api/shell/zoom', { method: 'POST' });
  });
  // moving the node keeps the page's listeners on it
  const search = document.querySelector('.cx-search');
  const adopt = () => {
    const field = document.querySelector('input[data-toolbar-search]');
    if (field && !search.contains(field)) search.append(field);
  };
  document.readyState === 'loading' ? addEventListener('DOMContentLoaded', adopt) : adopt();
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
/* alerts in the style of a macOS NSAlert: icon, bold title, small text, verb buttons */
.cx-alert{position:fixed;inset:0;z-index:2002;display:grid;place-items:center;background:rgba(0,0,0,.18)}
.cx-alert .cx-box{width:260px;padding:20px 16px 16px;border-radius:12px;text-align:center;
  background:rgba(246,246,248,.92);color:#1d1d22;-webkit-backdrop-filter:blur(30px);backdrop-filter:blur(30px);
  box-shadow:0 0 0 .5px rgba(0,0,0,.18),0 18px 50px rgba(0,0,0,.3);font:13px/1.35 -apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif}
.cx-alert img{width:56px;height:56px;display:block;margin:0 auto 10px}
.cx-alert h2{font-size:13px;font-weight:700;margin:0 0 6px}
.cx-alert p{font-size:11px;margin:0 0 14px;color:#55585f}
.cx-alert .cx-btns{display:flex;gap:8px}
.cx-alert button{flex:1;height:28px;border-radius:7px;border:0;font:inherit;cursor:default;
  background:rgba(0,0,0,.07);color:inherit}
.cx-alert button.cx-ok{background:var(--accent,#0a84ff);background:AccentColor;color:#fff;font-weight:500}
.cx-alert button.cx-ok.cx-danger{background:#e5484d}
.cx-alert .cx-no:focus-visible{outline:3px solid color-mix(in srgb,AccentColor 50%,transparent);outline-offset:1px}
.cx-alert .cx-ok:focus-visible{outline:none}
@media (prefers-color-scheme:dark){
  .cx-sheet{--panel:#24252c;--ink:#ececf1;--dim:#8a8e9b;--key:#2c2e36;--line:#3a3d48;background:rgba(0,0,0,.45)}
  .cx-toast{background:rgba(44,46,54,.92);color:#ececf1;box-shadow:0 8px 30px rgba(0,0,0,.5)}
  html[data-shell=desktop] .cx-panel{background:rgba(36,37,44,.9)}
  .cx-alert{background:rgba(0,0,0,.35)}
  .cx-alert .cx-box{background:rgba(44,46,54,.92);color:#ececf1;box-shadow:0 0 0 .5px rgba(255,255,255,.14),0 18px 50px rgba(0,0,0,.55)}
  .cx-alert p{color:#a3a6b0}
  .cx-alert button{background:rgba(255,255,255,.12)}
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
  const RECORDING = /^https?:\\/\\/(((www|m|music)\\.)?(youtube\\.com|youtu\\.be)|pd2027\\.evan-roth\\.com)\\//i;

  const toast = document.createElement('div');
  toast.className = 'cx-toast'; toast.hidden = true; toast.setAttribute('role', 'status');
  let toastTimer = 0;
  window.cipherToast = text => {
    toast.textContent = text; toast.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(() => { toast.hidden = true; }, 2600);
  };

  // cipherConfirm('Stop Analyzing?', {message, ok: 'Stop', danger: true}) → Promise<boolean>.
  // A macOS-style alert with verb buttons, where window.confirm only offers OK and Cancel.
  window.cipherConfirm = (title, { message = '', ok = 'OK', cancel = 'Cancel', danger = false } = {}) =>
    new Promise(resolve => {
      const back = document.createElement('div');
      back.className = 'cx-alert';
      back.innerHTML = '<div class="cx-box" role="alertdialog" aria-modal="true"><img src="/assets/icon.png" alt="">'
        + '<h2></h2><p></p><div class="cx-btns"><button type="button" class="cx-no"></button>'
        + '<button type="button" class="cx-ok"></button></div></div>';
      back.querySelector('h2').textContent = title;
      const text = back.querySelector('p');
      message ? (text.textContent = message) : text.remove();
      const yes = back.querySelector('.cx-ok'), no = back.querySelector('.cx-no');
      yes.textContent = ok; no.textContent = cancel; yes.classList.toggle('cx-danger', danger);
      const prev = document.activeElement;
      const done = answer => {
        removeEventListener('keydown', keys, true); back.remove();
        if (prev instanceof HTMLElement) prev.focus();
        resolve(answer);
      };
      const keys = e => {
        if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); done(false); }
        else if (e.key === 'Enter' && document.activeElement !== no) { e.preventDefault(); e.stopPropagation(); done(true); }
      };
      yes.addEventListener('click', () => done(true));
      no.addEventListener('click', () => done(false));
      addEventListener('keydown', keys, true);
      document.body.append(back);
      yes.focus();
    });
  // <form data-confirm="Title" data-confirm-message="…" data-confirm-ok="Verb"> asks first
  document.addEventListener('submit', async e => {
    const form = e.target;
    if (!(form instanceof HTMLFormElement) || !form.dataset.confirm || form.dataset.confirmed) return;
    e.preventDefault();
    const d = form.dataset;
    if (await cipherConfirm(d.confirm, { message: d.confirmMessage, ok: d.confirmOk || 'OK' })) {
      d.confirmed = '1'; form.requestSubmit();
    }
  });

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
    if (RECORDING.test(text)) analyzeUrl(text); else cipherToast('No YouTube or PD2027 recording link on the clipboard');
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
      [['Mod', 'Shift', 'V'], 'Analyze the recording link on the clipboard', true],
      [['Mod', 'L'], 'Type a recording link (library)', desktop],
    ]],
    ['Go', [
      [['Mod', '1'], 'Library', desktop], [['Mod', '2'], 'Samples', desktop], [['Mod', '3'], 'Digitakt Packs', desktop],
      [['Mod', '['], 'Back', true], [['Mod', ']'], 'Forward', true],
      [['Mod', 'R'], 'Reload', desktop],
      [['Mod', 'Shift', 'F'], mac ? 'Show the library in Finder' : 'Show the library folder', desktop],
    ]],
    ['On this page', [
      [['/'], 'Search this page', '[data-shortcut=filter]'],
      [['Space'], 'Play or pause the song (report)', true],
      [['D'], 'Dig a new sample nobody has cut yet (samples)', '#dig'],
      [['S'], 'Star the selected sample (samples)', '#dig'],
      [['X'], 'Drop the selected sample and play the next (samples)', '#dig'],
      [['C'], 'Add a chain cue at the playhead (trim bar)', '.ctb'],
      [['1–9'], 'Hear that chain piece (trim bar)', '.ctb'],
      [['Shift', '←', '→'], 'Nudge the selected edge or cue by a 16th note (trim bar)', '.ctb'],
      [['Shift', 'Alt', '←', '→'], 'Nudge it by 1 ms (trim bar)', '.ctb'],
      [['T'], 'Send the sample to the Digitakt (trim bar)', '.ctb'],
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
    else if (e.altKey && !e.shiftKey && !mod && (key === 'ArrowLeft' || key === 'ArrowRight') && !typing)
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


def _link_text(label: str) -> str:
    """An area's link text; the words after the first ("packs") go on narrow screens."""
    first, _, rest = label.lower().partition(" ")
    return f'{first}<span class="cx-wide"> {rest}</span>' if rest else first


def nav_bar(
    here: str, shell: str | None = None, recent: list[tuple[str, str]] | None = None, subtitle: str | None = None
) -> str:
    """The shared chrome plus keyboard shortcuts. In a browser: back button, a breadcrumb
    on sub-pages, and links. In the desktop app (`shell` names the OS: mac, windows or
    linux) a macOS-style sidebar with the app's areas and `recent` songs (title, url),
    and a toolbar in the window's title bar showing `here` with `subtitle` under it.
    The subtitle element is always there (empty hides it) so pages can update it live."""
    keys = _KEYS_STYLE + _KEYS_SCRIPT
    if shell:

        def row(label: str, href: str, icon: str, current: bool, cls: str = "") -> str:
            return (
                f'<a class="{cls}" href="{html.escape(href, quote=True)}"{" aria-current=page" if current else ""}>'
                f"{_icon(icon)}<span>{html.escape(label)}</span></a>"
            )

        areas = "".join(row(label, href, label, label == here) for label, href in _NAV_LINKS)
        songs = "".join(row(title, url, "song", title == here, "cx-song") for title, url in recent or [])
        drag = "pywebview-drag-region" if shell == "mac" else ""
        # a div, not <aside>: pages style their own <aside> (the Digitakt pack panel)
        # no header over the areas, like Music and Finder's top items
        side = (
            f'<div class="cx-side {drag}" role="navigation" aria-label="Sidebar">{areas}'
            + (f"<h3>Recent</h3>{songs}" if songs else "")
            + "</div>"
        )
        mod = "⌘" if shell == "mac" else "Ctrl+"
        # pywebview drags the window from elements with this class (see desktop.py); only
        # the macOS window lacks a normal title bar to drag
        return (
            f'{_BAR_STYLE}{side}<nav class="cx-bar {drag}" aria-label="Toolbar">'
            f'<button class="cx-toggle" type="button" title="Hide Sidebar" aria-label="Sidebar">{_icon("sidebar")}</button>'
            f'<button class="cx-back" type="button" title="Back ({mod}[)" aria-label="Back">{_icon("back")}</button>'
            f'<button class="cx-fwd" type="button" title="Forward ({mod}])" aria-label="Forward">{_icon("forward")}</button>'
            f'<div class="cx-title {drag}"><span class="cx-name">{html.escape(here)}</span>'
            f'<span class="cx-subtitle">{html.escape(subtitle or "")}</span></div>'
            '<div class="cx-search"></div>'
            f'<a class="cx-add" href="/" title="Analyze a song ({mod}O for a file)" aria-label="Analyze a song">{_icon("add")}</a>'
            f"</nav>{_BAR_SCRIPT}{keys}"
        )
    # the links already mark the app's areas, so the crumb only names pages below them
    areas = {label for label, _ in _NAV_LINKS}
    crumb = (
        f'<span class="cx-wide"><a href="/">library</a> /</span><span class="cx-here">{html.escape(here)}</span>'
        if here not in areas
        else ""
    )
    links = "".join(
        f'<a href="{href}"{" aria-current=page" if label == here else ""}>{_link_text(label)}</a>'
        for label, href in _NAV_LINKS
    )
    return (
        f'{_NAV_STYLE}<nav class="cx-nav" aria-label="Site">'
        f'<button class="cx-back" type="button" title="Back (⌘[)" hidden>‹ back</button>'
        f'<div class="cx-crumb">{crumb}</div><div class="cx-links">{links}</div></nav>'
        f"{_NAV_SCRIPT}{keys}"
    )


# Upload labels that say nothing about the song: "(Official Audio)", "[HD]" and so on.
# "(Remastered)" names a different recording, so it stays, also when it trails a label.
_TITLE_JUNK = re.compile(
    r"\s*([(\[])\s*(?:official\s+(?:music\s+|lyric\s+)?video|official\s+audio|official\s+visuali[sz]er|"
    r"audio|lyrics|lyric\s+video|visuali[sz]er|hd|4k)"
    r"(?:\s+((?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?))?\s*[)\]]",
    re.IGNORECASE,
)
# yt-dlp swaps characters filenames can't hold for full-width look-alikes
_FULL_WIDTH = str.maketrans({"？": "?", "！": "!", "：": ":", "｜": "|", "＂": '"'})


def is_title_junk(text: str) -> bool:
    """Whether `text` is nothing but one upload label, like "[4K]"."""
    return bool(_TITLE_JUNK.fullmatch(text))


def display_title(stem: str) -> str:
    """A song file's name as people would write it: no trailing YouTube id, no upload
    labels, normal punctuation, single spaces.
    "Can I Kick It？ (Official Audio) [D-uV8TGjaGU]" → "Can I Kick It?"."""
    title = re.sub(r"\s*\[(?:[\w-]{11}|pd27-[\w.-]+)\]$", "", stem)
    title = _TITLE_JUNK.sub(lambda m: f" ({m.group(2)})" if m.group(2) else "", title)
    title = re.sub(r"\s+", " ", title.translate(_FULL_WIDTH)).strip()
    return title or stem
