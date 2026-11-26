// Trim bar, shared by /samples and the song report: the stem around one sample with drag handles
// for its edges, plus Web Audio playback whose loop follows the edges live (same source node,
// no restart). Times are seconds from the sample's original start. Rows look like /api/samples
// rows: { song_slug, file, dur_sec, mode, trim: {start, end} | null, chain: {slices} | {cues} | null }.
// It also makes a Digitakt sample chain from the sample: N equal slices or cue points.
//
//   const bar = CipherTrimBar.create(el, { onSaved, onFrame, onEnd, onEdges, onToggle, loops, buttonClass, downbeat });
//   bar.show(row | null)   open the bar for a row (loads its stem window) or hide it
//   bar.play(row)          true: playing through Web Audio; false: no stem window (use plain audio); null: superseded
//   bar.key(event)         true when the bar used the key (C, T, 1 to 9, Delete, Shift + arrows); call it from the page's keydown
//   bar.stop(), bar.playing(), bar.position(), bar.edges(row), bar.nudge(dir, fine), bar.redraw(), bar.resume(), bar.running()
//   CipherTrimBar.load(row) and CipherTrimBar.peaks(row, from, to, n) share the decoded stem windows
// opts.downbeat(row): seconds from the row's start of any downbeat near it, or null; with it the grid marks bars.
// The Send button uploads the row to a connected Digitakt (POST /api/digitakt/send-sample); T does the same.
(function () {
  'use strict';
  const CSS = `
.ctb { display:flex; gap:14px; align-items:center; box-sizing:border-box; color:var(--ink); }
.ctb[hidden] { display:none; }
.ctb.loading .ctb-wave { opacity:0.45; }
.ctb-wave { position:relative; flex:1; min-width:0; height:100%; touch-action:none; outline:none; }
.ctb-wave canvas { display:block; width:100%; height:100%; }
.ctb-h { position:absolute; top:0; bottom:0; width:14px; margin-left:-7px; cursor:ew-resize; outline:none; touch-action:none; }
.ctb-h::before { content:''; position:absolute; left:6px; top:0; bottom:0; width:2px; background:var(--accent); }
.ctb-h::after { content:''; position:absolute; left:2px; top:0; width:10px; height:12px; border-radius:3px; background:var(--accent); }
.ctb-h.b::after { top:auto; bottom:0; }
.ctb-h.sel::after, .ctb-h:focus-visible::after { box-shadow:0 0 0 3px color-mix(in srgb, var(--accent) 40%, transparent); }
.ctb-snap { position:absolute; top:16px; transform:translateX(-50%); padding:0 5px; border-radius:4px; font-size:10px; line-height:15px; white-space:nowrap;
  color:var(--on-accent, #fff); background:var(--accent); pointer-events:none; opacity:0; transition:opacity .4s; }
.ctb-snap.show { opacity:1; transition:none; }
.ctb-ctl { display:flex; flex-direction:column; gap:6px; align-items:flex-end; font-size:11px; color:var(--ink-soft); font-variant-numeric:tabular-nums; white-space:nowrap; }
.ctb-hint { color:var(--accent); }
.ctb-hint:not(:empty)::before { content:'· '; color:var(--ink-soft); }
.ctb-btns { display:flex; gap:6px; align-items:center; }
.ctb-btns [hidden] { display:none; }
.ctb-btn { font:12px var(--ui, -apple-system, BlinkMacSystemFont, system-ui, sans-serif); height:24px; padding:0 10px; color:var(--ink); background:var(--control-bg);
  border:0.5px solid var(--control-border); border-radius:6px; box-shadow:var(--control-shadow); box-sizing:border-box; }
select.ctb-btn { padding:0 4px; }
a.ctb-btn { display:inline-flex; align-items:center; text-decoration:none; }
a.ctb-btn[aria-disabled=true] { opacity:0.5; pointer-events:none; }
.ctb-btn[aria-pressed=true] { color:var(--accent); border-color:color-mix(in srgb, var(--accent) 50%, var(--rule)); }
.ctb-btn:disabled { opacity:0.5; }
.ctb-btn:focus-visible { outline:none; border-color:var(--accent); box-shadow:0 0 0 3px color-mix(in srgb, var(--accent) 35%, transparent); }
.ctb-probe { display:none; }
/* narrow windows: the controls go under the wave in one row that scrolls sideways; the wave takes the
   rest of the bar's height. Handles get a wider grab area for fingers */
@media (max-width: 700px) {
  .ctb { flex-direction:column; align-items:stretch; gap:6px; }
  .ctb-wave { flex:1 1 auto; min-height:0; }
  .ctb-ctl { flex-direction:row; align-items:center; gap:10px; overflow-x:auto; scrollbar-width:none; }
  .ctb-btns { order:-1; }
  .ctb-ctl::-webkit-scrollbar { display:none; }
  .ctb-h { width:24px; margin-left:-12px; }
  .ctb-h::before { left:11px; }
  .ctb-h::after { left:7px; }
}
`;
  const HELP = 'Drag an edge to trim. Hold Option for free moves. Shift + left or right nudges the selected edge or cue by a 16th note, with Option by 1 ms.'
    + ' Chain: C adds a cue at the playhead, double-click adds one there, drag a cue to move it, Delete or Option-click removes it. Click a piece or press 1 to 9 to hear it.';
  // the Slice machine's GRID values; cues 10 ms apart at least, 63 at most (the server checks the same)
  const GRIDS = [4, 8, 16, 32, 64], MAX_CUES = 63, GAP = 0.0105;
  const gridFor = n => GRIDS.find(g => g >= n) || 64;
  // the Digitakt page's model choice: digitakt (mono) or digitakt2 (stereo)
  const modelOf = () => { try { return localStorage.getItem('cipher.digitakt.model') || 'digitakt2'; } catch (e) { return 'digitakt2'; } };
  // the Digitakt status, checked when the bar opens and kept for 10 s
  let STATUS = null;
  function digitaktStatus() {
    if (STATUS && performance.now() - STATUS.at < 10000) return STATUS.p;
    const p = fetch('/api/digitakt/status').then(r => r.ok ? r.json() : null).catch(() => null);
    STATUS = { at: performance.now(), p };
    return p;
  }
  const gridOn = () => { try { return localStorage.getItem('cipher.trim.grid') !== 'off'; } catch (e) { return true; } };

  let AC = null;
  const getAC = () => AC || (AC = new AudioContext());
  const keyOf = r => r.song_slug + '\n' + r.file;
  const edgesOf = r => r.trim ? { a: r.trim.start, b: r.trim.end } : { a: 0, b: r.dur_sec };
  const isOrig = (r, a, b) => Math.abs(a) < 0.0005 && Math.abs(b - r.dur_sec) < 0.0005;

  // the stem around a sample, decoded once, plus its hits for snapping
  const REGIONS = new Map();
  function load(r) {
    const k = keyOf(r);
    if (!REGIONS.has(k)) {
      REGIONS.set(k, (async () => {
        const res = await fetch(`/api/samples/region?song=${encodeURIComponent(r.song_slug)}&file=${encodeURIComponent(r.file)}`);
        if (!res.ok) return null;
        const reg = await res.json();
        const wav = await fetch(reg.wav_url);
        if (!wav.ok) return null;
        const buf = await getAC().decodeAudioData(await wav.arrayBuffer());
        const mono = new Float32Array(buf.length);
        for (let c = 0; c < buf.numberOfChannels; c++) {
          const ch = buf.getChannelData(c);
          for (let j = 0; j < ch.length; j++) mono[j] += ch[j] / buf.numberOfChannels;
        }
        const d = { reg, buf, mono, onsets: findOnsets(mono, buf.sampleRate, reg.start) };
        LOADED.set(k, d);
        return d;
      })().catch(() => null));
      // keep a few windows; each is a few MB once decoded
      if (REGIONS.size > 8) { const old = REGIONS.keys().next().value; REGIONS.delete(old); LOADED.delete(old); }
    }
    return REGIONS.get(k);
  }
  const LOADED = new Map();
  // hits: peaks in how fast the loudness rises
  function findOnsets(m, sr, t0) {
    const hop = 256, win = 512, n = Math.max(0, Math.floor((m.length - win) / hop));
    const rms = new Float32Array(n), flux = new Float32Array(n);
    for (let k = 0; k < n; k++) {
      let s = 0;
      for (let j = k * hop; j < k * hop + win; j++) s += m[j] * m[j];
      rms[k] = Math.sqrt(s / win);
    }
    let top = 0;
    for (let k = 1; k < n; k++) { flux[k] = Math.max(0, rms[k] - rms[k - 1]); top = Math.max(top, flux[k]); }
    const out = [], gap = Math.round(0.05 * sr / hop);
    let last = -gap;
    for (let k = 1; k < n - 1; k++) {
      const f = flux[k];
      if (f < 0.08 * top || f < flux[k - 1] || f < flux[k + 1] || k - last < gap) continue;
      let s = 0, c = 0;
      for (let j = Math.max(0, k - 10); j < Math.min(n, k + 11); j++) { s += flux[j]; c++; }
      if (f < 1.5 * s / c) continue;
      last = k;
      out.push(t0 + (k * hop + win - hop) / sr);  // where the new, louder audio starts
    }
    return out;
  }
  // loudness (0..1, max per bucket) of a loaded window from `from` to `to` seconds; null if not loaded
  function peaks(r, from, to, n) {
    const d = LOADED.get(keyOf(r));
    if (!d) return null;
    const sr = d.buf.sampleRate, m = d.mono, out = new Float32Array(n);
    let top = 1e-6;
    for (let k = 0; k < n; k++) {
      const j0 = Math.round((from + (to - from) * k / n - d.reg.start) * sr), j1 = Math.round((from + (to - from) * (k + 1) / n - d.reg.start) * sr);
      let v = 0;
      for (let j = Math.max(0, j0); j < Math.min(m.length, Math.max(j1, j0 + 1)); j++) v = Math.max(v, Math.abs(m[j]));
      out[k] = v; top = Math.max(top, v);
    }
    return out.map(v => v / top);
  }


  function create(el, opts = {}) {
    if (!document.getElementById('ctb-css')) {
      const s = document.createElement('style');
      s.id = 'ctb-css'; s.textContent = CSS;
      document.head.prepend(s);  // first, so page styles can override it
    }
    const loops = opts.loops || (r => r.mode === 'loop');
    const btn = 'ctb-btn' + (opts.buttonClass ? ' ' + opts.buttonClass : '');
    el.classList.add('ctb', 'loading');
    el.hidden = true;
    el.innerHTML = `<div class="ctb-wave" tabindex="-1" title="${HELP}"><canvas></canvas>`
      + '<div class="ctb-h a" role="slider" tabindex="0" aria-label="Trim start"></div>'
      + '<div class="ctb-h b" role="slider" tabindex="0" aria-label="Trim end"></div><span class="ctb-snap"></span></div>'
      + '<div class="ctb-ctl"><span><span class="ctb-read"></span> <span class="ctb-hint"></span></span><span class="ctb-btns">'
      + `<select class="${btn} ctb-chain" aria-label="Chain" title="Make a Digitakt sample chain: equal slices or your own cue points">`
      + '<option value="off">Chain off</option>' + GRIDS.map(n => `<option value="${n}">${n} slices</option>`).join('') + '<option value="cues">Cues</option></select>'
      + `<button type="button" class="${btn}" data-act="beats" title="A cue on every beat in the trim">Beats</button>`
      + `<button type="button" class="${btn}" data-act="hits" title="A cue on every hit in the trim">Hits</button>`
      + `<a class="${btn}" data-act="dl" download aria-disabled="true" title="Download the chain as a WAV for the Slice machine">↓ Chain</a>`
      + `<button type="button" class="${btn}" data-act="loop" aria-pressed="false" title="Loop the trimmed part">Loop</button>`
      + `<button type="button" class="${btn}" data-act="reset" title="Go back to the original edges">Reset</button>`
      + `<button type="button" class="${btn}" data-act="grid" aria-pressed="true" title="Show beats and bars">Grid</button>`
      + `<button type="button" class="${btn}" data-act="send" hidden disabled title="Send this sample to the Digitakt (T)">Send to Digitakt</button></span></div><span class="ctb-probe"></span>`;
    const q = s => el.querySelector(s);
    const tw = q('.ctb-wave'), cv = q('canvas'), ha = q('.ctb-h.a'), hb = q('.ctb-h.b'), snapEl = q('.ctb-snap'),
      read = q('.ctb-read'), hint = q('.ctb-hint'), chainSel = q('.ctb-chain'), beatsBtn = q('[data-act=beats]'), hitsBtn = q('[data-act=hits]'),
      dl = q('[data-act=dl]'), loopBtn = q('[data-act=loop]'), resetBtn = q('[data-act=reset]'), probe = q('.ctb-probe'),
      gridBtn = q('[data-act=grid]'), sendBtn = q('[data-act=send]');
    gridBtn.setAttribute('aria-pressed', String(gridOn()));
    const handle = { a: ha, b: hb };

    // TR: the row the bar shows; WA: what Web Audio is playing; PENDING: a row whose window is still loading;
    // SEL: the selected edge ('a' or 'b') or cue (an object in TR.cues); LAST: where the playhead last was
    let TR = null, WA = null, PENDING = null, RAF = 0, DRAG = null, PRESS = null, TAP = null, SEL = 'b', LAST = null,
      saveT = 0, chainT = 0, busy = 0, flashT = 0, want = null;
    const same = (x, y) => !!x && !!y && keyOf(x) === keyOf(y);
    const isCue = s => typeof s === 'object' && s !== null;
    const selT = () => SEL === 'a' ? TR.a : SEL === 'b' ? TR.b : SEL.t;
    const setOpen = open => {
      if (el.hidden === !open) return;
      el.hidden = !open;
      if (opts.onToggle) opts.onToggle(open);
    };
    // the saved chain as bar state: mode is 'off', 'cues' or a slice count
    const chainState = c => ({ mode: !c ? 'off' : c.slices ? c.slices : 'cues', cues: (c && c.cues || []).map(t => ({ t })) });

    function show(r) {
      want = r;
      if (r && TR && same(TR.r, r)) { TR.r = r; return Promise.resolve(true); }
      TR = null;
      el.classList.add('loading');
      if (!r) { setOpen(false); return Promise.resolve(false); }
      return load(r).then(d => {
        if (want !== r) return false;
        if (!d) { setOpen(false); return false; }
        TR = { r, ...d, ...edgesOf(r), loop: loops(r), peaks: null, ...chainState(r.chain), bar0: barStart(r, d.reg.beats || []) };
        checkSend();
        SEL = 'b';
        loopBtn.setAttribute('aria-pressed', String(TR.loop));
        el.classList.remove('loading');
        setOpen(true);
        draw();
        return true;
      });
    }

    function stop() {
      PENDING = null;
      if (WA) { LAST = { k: keyOf(WA.r), t: position() }; WA.src.onended = null; try { WA.src.stop(); } catch (e) {} WA = null; }
      cancelAnimationFrame(RAF);
      draw();
    }
    async function play(r) {
      stop();
      getAC().resume().catch(() => {});  // inside the click, so the browser allows sound
      PENDING = r;
      const d = await load(r);
      if (PENDING !== r) return null;  // stopped or another sample started meanwhile
      PENDING = null;
      if (!d) return false;
      start(r, d);
      return true;
    }
    // the trimmed part (looping or once), or one chain piece once
    function start(r, d, piece) {
      const t = piece ? { a: piece.from, b: piece.to, loop: false } : TR && same(TR.r, r) ? TR : { ...edgesOf(r), loop: loops(r) };
      const off = -d.reg.start, src = AC.createBufferSource();
      src.buffer = d.buf;
      src.connect(AC.destination);
      src.loop = t.loop; src.loopStart = t.a + off; src.loopEnd = t.b + off;
      if (t.loop) src.start(0, t.a + off); else src.start(0, t.a + off, t.b - t.a);
      WA = { r, d, src, pos: t.a + off, at: AC.currentTime, piece: piece ? piece.k : -1 };
      src.onended = () => {
        if (!WA || WA.src !== src) return;
        LAST = { k: keyOf(r), t: position() };
        WA = null;
        cancelAnimationFrame(RAF);
        draw();
        if (opts.onEnd) opts.onEnd(r);
      };
      cancelAnimationFrame(RAF);
      RAF = requestAnimationFrame(tick);
    }
    // follow the play position for the playhead, wrapping like the source node does
    function tick() {
      if (!WA) return;
      const now = AC.currentTime, s = WA.src;
      WA.pos += now - WA.at; WA.at = now;
      if (s.loop && s.loopEnd > s.loopStart && WA.pos >= s.loopEnd) WA.pos = s.loopStart + (WA.pos - s.loopEnd) % (s.loopEnd - s.loopStart);
      if (TR && same(TR.r, WA.r)) draw();
      if (opts.onFrame) opts.onFrame(WA.r, position());
      RAF = requestAnimationFrame(tick);
    }
    const position = () => WA ? WA.pos + WA.d.reg.start : null;
    // where C puts a cue: the playhead, or where it last stopped
    const playhead = () => WA && same(WA.r, TR.r) ? position() : LAST && LAST.k === keyOf(TR.r) ? LAST.t : null;

    // the chain's pieces as [from, to] seconds inside the trim; cues outside the trim don't count
    function pieces() {
      if (!TR || TR.mode === 'off') return [];
      const { a, b } = TR;
      if (TR.mode === 'cues') {
        const e = [a, ...TR.cues.map(c => c.t).filter(t => t > a && t < b).sort((x, y) => x - y), b];
        return e.slice(1).map((t, k) => [e[k], t]);
      }
      const n = TR.mode, w = (b - a) / n;
      return Array.from({ length: n }, (_, k) => [a + k * w, a + (k + 1) * w]);
    }
    // sorted cue times, 10 ms apart, at most 63
    function cleanCues(list) {
      const out = [];
      list.slice().sort((x, y) => x - y).forEach(t => { if (out.length < MAX_CUES && (!out.length || t - out[out.length - 1] >= GAP)) out.push(t); });
      return out;
    }
    function chainBody() {
      if (TR.mode === 'off') return null;
      if (TR.mode !== 'cues') return { slices: TR.mode };
      const cues = cleanCues(TR.cues.map(c => c.t)).map(t => Math.round(t * 1e5) / 1e5);
      return cues.length ? { cues } : null;
    }
    function chainHint() {
      if (TR.mode === 'off') return '';
      if (TR.mode !== 'cues') return `GRID ${TR.mode}`;
      const n = pieces().length;
      return TR.cues.length ? `${n} piece${n === 1 ? '' : 's'}, GRID ${gridFor(n)}` : 'C or double-click adds a cue';
    }
    const chainUrl = r => `/api/samples/chain.wav?song=${encodeURIComponent(r.song_slug)}&file=${encodeURIComponent(r.file)}&model=${modelOf()}`;

    const span = () => TR.reg.end - TR.reg.start;
    const xAt = t => (t - TR.reg.start) / span() * tw.clientWidth;
    const tAt = x => TR.reg.start + Math.min(Math.max(x / tw.clientWidth, 0), 1) * span();
    const xOf = e => e.clientX - tw.getBoundingClientRect().left;
    function cssColor(v) { probe.style.color = `var(${v})`; return getComputedStyle(probe).color; }
    function draw() {
      if (!TR || el.hidden) return;
      const w = cv.clientWidth, h = cv.clientHeight, dpr = devicePixelRatio || 1;
      if (!w || !h) return;
      if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) { cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr); }
      if (!TR.peaks || TR.peaks.length !== w * 2) {
        // min/max per pixel, scaled so quiet stems still show
        const m = TR.mono, per = m.length / w, p = new Float32Array(w * 2);
        let top = 1e-4;
        for (let x = 0; x < w; x++) {
          let lo = 0, hi = 0;
          for (let j = Math.floor(x * per), e = Math.min(m.length, Math.floor((x + 1) * per)); j < e; j++) { if (m[j] < lo) lo = m[j]; if (m[j] > hi) hi = m[j]; }
          p[2 * x] = lo; p[2 * x + 1] = hi; top = Math.max(top, -lo, hi);
        }
        for (let k = 0; k < p.length; k++) p[k] /= top;
        TR.peaks = p;
      }
      const g = cv.getContext('2d'), p = TR.peaks, mid = h / 2, amp = h / 2 - 1;
      const accent = cssColor('--accent'), faint = cssColor('--ink-faint'), ink = cssColor('--ink');
      const xa = xAt(TR.a), xb = xAt(TR.b), ps = pieces(), playing = WA && same(WA.r, TR.r);
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.clearRect(0, 0, w, h);
      g.globalAlpha = 0.12; g.fillStyle = accent; g.fillRect(xa, 0, xb - xa, h);
      // the chain piece being auditioned
      if (playing && ps[WA.piece]) { const x0 = xAt(ps[WA.piece][0]); g.fillRect(x0, 0, xAt(ps[WA.piece][1]) - x0, h); }
      const wave = (from, to) => { for (let x = Math.max(0, Math.floor(from)); x < Math.min(w, Math.ceil(to)); x++) g.fillRect(x, mid - p[2 * x + 1] * amp, 1, Math.max(1, (p[2 * x + 1] - p[2 * x]) * amp)); };
      g.globalAlpha = 0.4; g.fillStyle = faint; wave(0, w);
      g.globalAlpha = 1; g.fillStyle = accent; wave(xa, xb);
      if (gridOn()) drawGrid(g, w, h, faint, ink);
      // the original sample's edges
      g.globalAlpha = 0.5; g.strokeStyle = ink; g.lineWidth = 1; g.setLineDash([3, 3]);
      g.beginPath();
      [0, TR.r.dur_sec].forEach(t => { const x = Math.round(xAt(t)) + 0.5; g.moveTo(x, 0); g.lineTo(x, h); });
      g.stroke(); g.setLineDash([]);
      // chain: equal slice lines, or cue markers with a tab to grab; piece numbers along the top
      if (TR.mode === 'cues') {
        TR.cues.forEach(c => {
          const x = Math.round(xAt(c.t)), on = c === SEL, inside = c.t > TR.a && c.t < TR.b;
          g.globalAlpha = on ? 1 : inside ? 0.85 : 0.4; g.fillStyle = on ? accent : ink;
          g.fillRect(x - (on ? 1 : 0.5), 0, on ? 2 : 1, h);
          g.beginPath(); g.moveTo(x - 4, h); g.lineTo(x + 4, h); g.lineTo(x, h - 6); g.fill();
        });
      } else if (ps.length) {
        g.globalAlpha = 0.55; g.fillStyle = ink;
        ps.slice(1).forEach(([t]) => g.fillRect(Math.round(xAt(t)), 0, 1, h));
      }
      if (ps.length) {
        g.globalAlpha = 0.9; g.fillStyle = ink; g.font = '9px -apple-system, BlinkMacSystemFont, system-ui, sans-serif'; g.textAlign = 'center'; g.textBaseline = 'top';
        ps.forEach(([s, e], k) => { const x0 = xAt(s), x1 = xAt(e), label = String(k + 1); if (x1 - x0 >= g.measureText(label).width + 4) g.fillText(label, (x0 + x1) / 2, 2); });
      }
      if (playing) {
        g.globalAlpha = 1; g.fillStyle = ink;
        g.fillRect(Math.round(xAt(position())) - 0.75, 0, 1.5, h);
      }
      g.globalAlpha = 1;
      ha.style.left = xa + 'px'; hb.style.left = xb + 'px';
      ha.classList.toggle('sel', SEL === 'a'); hb.classList.toggle('sel', SEL === 'b');
      ha.setAttribute('aria-valuetext', `${TR.a.toFixed(3)} seconds`);
      hb.setAttribute('aria-valuetext', `${TR.b.toFixed(3)} seconds`);
      read.textContent = `${TR.a.toFixed(3)} to ${TR.b.toFixed(3)} s · ${(TR.b - TR.a).toFixed(3)} s`;
      resetBtn.disabled = isOrig(TR.r, TR.a, TR.b);
      // chain controls; the download waits until the chain and trim are saved
      const hintText = chainHint();
      if (hint.textContent !== hintText) hint.textContent = hintText;
      if (chainSel.value !== String(TR.mode)) chainSel.value = String(TR.mode);
      beatsBtn.hidden = hitsBtn.hidden = TR.mode !== 'cues';
      const ready = !!TR.r.chain && !saveT && !chainT && !busy;
      dl.setAttribute('aria-disabled', String(!ready));
      if (ready) dl.href = chainUrl(TR.r); else dl.removeAttribute('href');
    }
    // which of the window's beats start a bar: { phase, first } (first: index of bar 1), or null
    function barStart(r, beats) {
      const d = opts.downbeat ? opts.downbeat(r) : null;
      if (d === null || d === undefined || !beats.length) return null;
      let k = 0;
      beats.forEach((t, j) => { if (Math.abs(t - d) < Math.abs(beats[k] - d)) k = j; });
      const phase = k % 4;
      let first = phase;
      while (first < beats.length && beats[first] < -0.02) first += 4;
      return { phase, first };
    }
    // beat ticks, stronger bar lines with numbers, and 16ths when there's room
    function drawGrid(g, w, h, faint, ink) {
      const b = TR.reg.beats || [], bar = TR.bar0;
      g.fillStyle = faint;
      for (let k = 0; k < b.length; k++) {
        const x = Math.round(xAt(b[k]));
        if (k + 1 < b.length) {
          const step = (xAt(b[k + 1]) - xAt(b[k])) / 4;
          if (step > 6) { g.globalAlpha = 0.45; for (let s = 1; s < 4; s++) g.fillRect(Math.round(x + s * step), h - 3, 1, 3); }
        }
        if (bar && k % 4 === bar.phase) continue;
        g.globalAlpha = 0.7; g.fillRect(x, h - 6, 1, 6);
      }
      if (!bar) return;
      g.font = '9px -apple-system, BlinkMacSystemFont, system-ui, sans-serif'; g.textAlign = 'left'; g.textBaseline = 'bottom';
      for (let k = bar.phase; k < b.length; k += 4) {
        const x = Math.round(xAt(b[k]));
        g.globalAlpha = 0.35; g.fillStyle = ink; g.fillRect(x, 0, 1, h);
        const n = (k - bar.first) / 4 + 1;
        if (n >= 1 && x + 14 < w) { g.globalAlpha = 0.75; g.fillText(String(n), x + 3, h - 2); }
      }
    }
    // Send: shown when the server has elektroid-cli, enabled when a Digitakt is connected
    let sendT = 0;
    const sendLabel = text => { sendBtn.textContent = text; };
    function checkSend() {
      clearTimeout(sendT);
      if (sendBtn.dataset.busy) return;
      sendLabel('Send to Digitakt');
      digitaktStatus().then(s => {
        if (sendBtn.dataset.busy) return;
        sendBtn.hidden = !s || !s.cli;
        sendBtn.disabled = !(s && s.device);
        sendBtn.title = s && s.device ? `Send this sample to the ${s.device.name || 'Digitakt'} (T)` : 'Connect your Digitakt over USB';
      });
    }
    async function send() {
      if (!TR || sendBtn.hidden || sendBtn.dataset.busy) return;
      const r = TR.r;
      clearTimeout(sendT);
      sendBtn.dataset.busy = '1'; sendBtn.disabled = true;
      sendLabel('Sending…');
      let text, title;
      try {
        const res = await fetch('/api/digitakt/send-sample', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ song: r.song_slug, file: r.file }) });
        const out = await res.json().catch(() => ({}));
        if (res.status === 409) { STATUS = null; throw new Error('Connect your Digitakt'); }
        if (!res.ok) throw new Error(out.error || res.statusText);
        const n = (out.files || []).length || out.uploaded + out.skipped;
        text = out.skipped >= n ? 'Already there' : 'On Digitakt';
        title = `In +Drive${out.dest || ''}`;
      } catch (e) {
        text = e.message === 'Connect your Digitakt' ? e.message : `Not sent: ${e.message}`;
        title = e.message;
      }
      delete sendBtn.dataset.busy;
      if (!TR || TR.r !== r) { checkSend(); return; }
      sendLabel(text);
      sendBtn.title = title;
      sendBtn.disabled = false;
      sendT = setTimeout(checkSend, 4000);
    }
    // nearest zero crossing of the mono mix within 5 ms, so edges don't click
    function zeroCross(t) {
      const m = TR.mono, sr = TR.buf.sampleRate, at = Math.round((t - TR.reg.start) * sr), reach = Math.round(0.005 * sr);
      for (let k = 0; k <= reach; k++) {
        for (const j of [at - k, at + k]) {
          if (j >= 0 && j + 1 < m.length && (m[j] <= 0) !== (m[j + 1] <= 0)) return TR.reg.start + (Math.abs(m[j]) <= Math.abs(m[j + 1]) ? j : j + 1) / sr;
        }
      }
      return t;
    }
    // snap to the nearest beat, hit or original edge within 8 px, then to a zero crossing
    function snapAt(t, free) {
      if (free) return { t: zeroCross(t), label: 'free' };
      let best = 8 * span() / tw.clientWidth, to = null, label = '';
      const near = (list, name) => list.forEach(c => { const d = Math.abs(c - t); if (d < best) { best = d; to = c; label = name; } });
      near(TR.reg.beats || [], 'beat');
      near(TR.onsets, 'hit');
      near([0, TR.r.dur_sec], 'edge');
      if (label === 'edge') return { t: to, label };
      return { t: zeroCross(to === null ? t : to), label };
    }
    function flash(text, t = selT()) {
      clearTimeout(flashT);
      if (!text) { snapEl.classList.remove('show'); return; }
      snapEl.textContent = text; snapEl.style.left = Math.min(Math.max(xAt(t), 30), tw.clientWidth - 30) + 'px'; snapEl.classList.add('show');
      flashT = setTimeout(() => snapEl.classList.remove('show'), 700);
    }
    function setEdge(h, t) {
      if (h === 'a') TR.a = Math.min(Math.max(t, TR.reg.start, TR.b - 64), TR.b - 0.01);
      else TR.b = Math.max(Math.min(t, TR.reg.end, TR.a + 64), TR.a + 0.01);
      // move the loop on the playing node: no restart, no gap
      if (WA && same(WA.r, TR.r) && WA.piece < 0) { const off = -TR.reg.start; WA.src.loopStart = TR.a + off; WA.src.loopEnd = TR.b + off; }
      const r = TR.r, a = TR.a, b = TR.b;
      clearTimeout(saveT);
      const round = v => Math.round(v * 1e5) / 1e5;
      saveT = setTimeout(() => { saveT = 0; save(r, { trim: isOrig(r, a, b) ? null : { start: round(a), end: round(b) } }); }, 400);
      draw();
      if (opts.onEdges) opts.onEdges(r, a, b);
    }
    // trims and chains live in the library's marks file
    async function save(r, change) {
      busy++;
      try {
        const res = await fetch('/api/marks', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ song: r.song_slug, file: r.file, ...change }) });
        const out = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(out.error || res.statusText);
        r.trim = out.trim; r.chain = out.chain; r.note = out.note ?? null;
        if (opts.onSaved) opts.onSaved(r);
      } catch (e) {
        read.textContent = `Not saved: ${e.message}`;
      } finally {
        busy--;
        if (TR && TR.r === r) draw();
      }
    }
    // save the chain a moment after the last change, like trims
    function saveChain() {
      const r = TR.r, chain = chainBody();
      clearTimeout(chainT);
      chainT = setTimeout(() => { chainT = 0; save(r, { chain }); }, 400);
      draw();
    }
    function setMode(m) {
      TR.mode = m;
      if (m !== 'cues' && isCue(SEL)) SEL = 'b';
      saveChain();
    }
    function addCue(t, free) {
      if (TR.mode !== 'cues') setMode('cues');
      if (TR.cues.length >= MAX_CUES) { flash(`${MAX_CUES} cues at most`, t); return; }
      const s = snapAt(t, free), dup = TR.cues.find(c => Math.abs(c.t - s.t) < GAP);
      if (dup) { SEL = dup; draw(); flash('already a cue'); return; }
      const c = { t: Math.min(Math.max(s.t, TR.reg.start), TR.reg.end) };
      TR.cues.push(c);
      SEL = c;
      saveChain();
      flash(s.label || 'cue');
    }
    function removeCue(c) {
      TR.cues = TR.cues.filter(x => x !== c);
      if (SEL === c) SEL = 'b';
      saveChain();
    }
    // a cue on every beat or hit inside the trim, in place of the current cues
    function autoCues(kind) {
      const src = kind === 'beats' ? TR.reg.beats || [] : TR.onsets.map(zeroCross);
      const list = cleanCues(src.filter(t => t > TR.a + GAP && t < TR.b - GAP));
      const mid = (TR.a + TR.b) / 2;
      if (!list.length) { flash(`No ${kind} in the trim`, mid); return; }
      TR.cues = list.map(t => ({ t }));
      if (isCue(SEL)) SEL = 'b';
      setMode('cues');
      flash(`${list.length} cue${list.length === 1 ? '' : 's'}`, mid);
    }
    // play chain piece k once, so you hear what that Digitakt slice will be
    function playPiece(k) {
      const p = pieces()[k];
      if (!p) return false;
      stop();
      getAC().resume().catch(() => {});
      start(TR.r, TR, { from: p[0], to: p[1], k });
      return true;
    }
    // a 16th note from the beats around t; 50 ms when there are none
    function sixteenth(t) {
      const b = TR.reg.beats || [];
      if (b.length < 2) return 0.05;
      let k = b.findIndex(x => x > t);
      if (k < 0) k = b.length - 1; else if (k === 0) k = 1;
      return (b[k] - b[k - 1]) / 4;
    }
    // nudge the selected edge or cue: a 16th note, or 1 ms when fine
    function nudge(dir, fine) {
      if (!TR) return false;
      const t = selT(), to = t + dir * (fine ? 0.001 : sixteenth(t));
      if (isCue(SEL)) { SEL.t = Math.min(Math.max(to, TR.reg.start), TR.reg.end); saveChain(); } else setEdge(SEL, to);
      flash(fine ? '1 ms' : '1/16');
      return true;
    }
    // keys the bar owns while it shows a row; the page calls this first from its keydown
    function key(e) {
      if (!TR || el.hidden || e.defaultPrevented || e.metaKey || e.ctrlKey || e.isComposing) return false;
      if (e.target instanceof Element && e.target.closest('input,select,textarea,[contenteditable]')) return false;
      if ((e.key === 'ArrowLeft' || e.key === 'ArrowRight') && e.shiftKey) return nudge(e.key === 'ArrowLeft' ? -1 : 1, e.altKey);
      if (e.code === 'KeyC' && !e.shiftKey) {
        if (e.repeat) return true;
        const t = playhead();
        if (t === null) flash('Play it, then press C', (TR.a + TR.b) / 2); else addCue(t, e.altKey);
        return true;
      }
      if (e.code === 'KeyT' && !e.shiftKey && !e.altKey) {
        if (sendBtn.hidden) return false;
        if (!e.repeat) send();
        return true;
      }
      if ((e.key === 'Delete' || e.key === 'Backspace') && !e.altKey && !e.shiftKey && isCue(SEL)) { removeCue(SEL); return true; }
      const n = /^Digit([1-9])$/.exec(e.code);
      if (n && !e.altKey && !e.shiftKey && TR.mode !== 'off') { if (!e.repeat) playPiece(Number(n[1]) - 1); return true; }
      return false;
    }

    // the edge or cue under x: edges within 10 px, cues within 6 px
    function hitAt(x) {
      let best = Infinity, hit = null;
      const near = (h, t, reach) => { const d = Math.abs(x - xAt(t)); if (d <= reach && d < best) { best = d; hit = h; } };
      near('a', TR.a, 10); near('b', TR.b, 10);
      if (TR.mode === 'cues') TR.cues.forEach(c => near(c, c.t, 6));
      return hit;
    }
    tw.addEventListener('pointerdown', e => {
      if (!TR || e.button !== 0) return;
      const x = xOf(e), hit = e.target === ha ? 'a' : e.target === hb ? 'b' : hitAt(x);
      if (isCue(hit) && e.altKey) { removeCue(hit); e.preventDefault(); return; }  // Option-click removes a cue
      PRESS = { x, alt: e.altKey, moved: false };
      if (hit) { SEL = DRAG = hit; draw(); }
      tw.setPointerCapture(e.pointerId);
      (hit === 'a' || hit === 'b' ? handle[hit] : tw).focus({ preventScroll: true });
      e.preventDefault();
    });
    tw.addEventListener('pointermove', e => {
      if (!PRESS || !TR) return;
      if (Math.abs(xOf(e) - PRESS.x) > 3) PRESS.moved = true;
      if (!DRAG || !PRESS.moved) return;
      const s = snapAt(tAt(xOf(e)), e.altKey);
      if (isCue(DRAG)) { DRAG.t = s.t; draw(); } else setEdge(DRAG, s.t);
      flash(s.label);
    });
    tw.addEventListener('pointerup', e => {
      const p = PRESS, d = DRAG;
      PRESS = DRAG = null;
      if (!p || !TR) return;
      if (isCue(d)) {
        // a cue dropped on another one merges into it
        if (p.moved) { if (TR.cues.some(c => c !== d && Math.abs(c.t - d.t) < GAP)) removeCue(d); else saveChain(); }
        return;
      }
      if (d || p.moved) return;
      // a click plays the piece under it; a second click soon after adds a cue there
      const now = performance.now(), t = tAt(p.x);
      if (TAP && now - TAP.at < 400 && Math.abs(p.x - TAP.x) < 6) { TAP = null; addCue(t, p.alt); return; }
      TAP = { at: now, x: p.x };
      const k = pieces().findIndex(([s, e2]) => t >= s && t < e2);
      if (k >= 0) playPiece(k);
    });
    tw.addEventListener('pointercancel', () => { PRESS = DRAG = null; });
    ha.addEventListener('focus', () => { SEL = 'a'; draw(); });
    hb.addEventListener('focus', () => { SEL = 'b'; draw(); });
    // a focused handle owns left and right (Shift: 16th, Shift + Option: 1 ms), unless the page already used the key
    [ha, hb].forEach(hd => hd.addEventListener('keydown', e => {
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight')) return;
      if (e.altKey && !e.shiftKey) return;  // Option + arrows go back and forward
      SEL = hd === ha ? 'a' : 'b';
      nudge(e.key === 'ArrowLeft' ? -1 : 1, e.shiftKey && e.altKey);
      e.preventDefault();
      e.stopPropagation();
    }));
    chainSel.addEventListener('change', () => {
      if (!TR) return;
      const v = chainSel.value;
      setMode(v === 'off' || v === 'cues' ? v : Number(v));
      tw.focus({ preventScroll: true });  // so C and the number keys work right away
    });
    beatsBtn.addEventListener('click', () => { if (TR) autoCues('beats'); });
    hitsBtn.addEventListener('click', () => { if (TR) autoCues('hits'); });
    // the model can change on the Digitakt page meanwhile
    dl.addEventListener('click', () => { if (TR && dl.hasAttribute('href')) dl.href = chainUrl(TR.r); });
    loopBtn.addEventListener('click', () => {
      if (!TR) return;
      TR.loop = !TR.loop;
      loopBtn.setAttribute('aria-pressed', String(TR.loop));
      if (WA && same(WA.r, TR.r)) { const r = WA.r, d = WA.d; stop(); start(r, d); }
    });
    resetBtn.addEventListener('click', () => {
      if (!TR) return;
      const r = TR.r;
      setEdge('b', r.dur_sec); setEdge('a', 0); setEdge('b', r.dur_sec);
      clearTimeout(saveT); saveT = 0;
      save(r, { trim: null });
    });
    gridBtn.addEventListener('click', () => {
      const on = !gridOn();
      try { localStorage.setItem('cipher.trim.grid', on ? 'on' : 'off'); } catch (e) {}
      gridBtn.setAttribute('aria-pressed', String(on));
      draw();
    });
    sendBtn.addEventListener('click', send);
    addEventListener('resize', draw);
    matchMedia('(prefers-color-scheme: dark)').addEventListener('change', draw);

    return {
      show, play, stop, nudge, key, redraw: draw, position,
      current: () => TR && TR.r,
      // the row playing (or about to), else null
      playing: () => PENDING || (WA && WA.r) || null,
      // live edges while the bar shows the row, else its saved trim
      edges: r => TR && same(TR.r, r) ? { a: TR.a, b: TR.b } : edgesOf(r),
      resume: () => getAC().resume().catch(() => {}),
      // false while the browser holds sound back until the next click or key press
      running: () => !!AC && AC.state === 'running',
    };
  }

  window.CipherTrimBar = { create, load, peaks };
})();
