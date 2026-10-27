// Trim bar, shared by /samples and the song report: the stem around one sample with drag handles
// for its edges, plus Web Audio playback whose loop follows the edges live (same source node,
// no restart). Times are seconds from the sample's original start. Rows look like /api/samples
// rows: { song_slug, file, dur_sec, mode, trim: {start, end} | null }.
//
//   const bar = CipherTrimBar.create(el, { onSaved, onFrame, onEnd, onEdges, onToggle, loops, buttonClass });
//   bar.show(row | null)   open the bar for a row (loads its stem window) or hide it
//   bar.play(row)          true: playing through Web Audio; false: no stem window (use plain audio); null: superseded
//   bar.stop(), bar.playing(), bar.position(), bar.edges(row), bar.nudge(dir, fine), bar.redraw(), bar.resume(), bar.running()
//   CipherTrimBar.load(row) and CipherTrimBar.peaks(row, from, to, n) share the decoded stem windows
(function () {
  'use strict';
  const CSS = `
.ctb { display:flex; gap:14px; align-items:center; box-sizing:border-box; color:var(--ink); }
.ctb[hidden] { display:none; }
.ctb.loading .ctb-wave { opacity:0.45; }
.ctb-wave { position:relative; flex:1; min-width:0; height:100%; touch-action:none; }
.ctb-wave canvas { display:block; width:100%; height:100%; }
.ctb-h { position:absolute; top:0; bottom:0; width:14px; margin-left:-7px; cursor:ew-resize; outline:none; touch-action:none; }
.ctb-h::before { content:''; position:absolute; left:6px; top:0; bottom:0; width:2px; background:var(--accent); }
.ctb-h::after { content:''; position:absolute; left:2px; top:0; width:10px; height:12px; border-radius:3px; background:var(--accent); }
.ctb-h.b::after { top:auto; bottom:0; }
.ctb-h:focus-visible::after { box-shadow:0 0 0 3px color-mix(in srgb, var(--accent) 40%, transparent); }
.ctb-snap { position:absolute; top:16px; transform:translateX(-50%); padding:0 5px; border-radius:4px; font-size:10px; line-height:15px; white-space:nowrap;
  color:var(--on-accent, #fff); background:var(--accent); pointer-events:none; opacity:0; transition:opacity .4s; }
.ctb-snap.show { opacity:1; transition:none; }
.ctb-ctl { display:flex; flex-direction:column; gap:6px; align-items:flex-end; font-size:11px; color:var(--ink-soft); font-variant-numeric:tabular-nums; white-space:nowrap; }
.ctb-btns { display:flex; gap:6px; }
.ctb-btn { font:12px var(--ui, -apple-system, BlinkMacSystemFont, system-ui, sans-serif); height:24px; padding:0 10px; color:var(--ink); background:var(--control-bg);
  border:0.5px solid var(--control-border); border-radius:6px; box-shadow:var(--control-shadow); }
.ctb-btn[aria-pressed=true] { color:var(--accent); border-color:color-mix(in srgb, var(--accent) 50%, var(--rule)); }
.ctb-btn:disabled { opacity:0.5; }
.ctb-btn:focus-visible { outline:none; border-color:var(--accent); box-shadow:0 0 0 3px color-mix(in srgb, var(--accent) 35%, transparent); }
.ctb-probe { display:none; }
`;
  const HELP = 'Drag an edge to trim. Hold Option for free moves. Left and right arrows nudge by a 16th note, with Shift by 1 ms.';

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
    el.innerHTML = `<div class="ctb-wave" title="${HELP}"><canvas></canvas>`
      + '<div class="ctb-h a" role="slider" tabindex="0" aria-label="Trim start"></div>'
      + '<div class="ctb-h b" role="slider" tabindex="0" aria-label="Trim end"></div><span class="ctb-snap"></span></div>'
      + `<div class="ctb-ctl"><span class="ctb-read"></span><span class="ctb-btns"><button type="button" class="${btn}" data-act="loop" aria-pressed="false" title="Loop the trimmed part">Loop</button>`
      + `<button type="button" class="${btn}" data-act="reset" title="Go back to the original edges">Reset</button></span></div><span class="ctb-probe"></span>`;
    const q = s => el.querySelector(s);
    const tw = q('.ctb-wave'), cv = q('canvas'), ha = q('.ctb-h.a'), hb = q('.ctb-h.b'), snapEl = q('.ctb-snap'),
      read = q('.ctb-read'), loopBtn = q('[data-act=loop]'), resetBtn = q('[data-act=reset]'), probe = q('.ctb-probe');
    const handle = { a: ha, b: hb };

    // TR: the row the bar shows; WA: what Web Audio is playing; PENDING: a row whose window is still loading
    let TR = null, WA = null, PENDING = null, RAF = 0, DRAG = null, EDGE = 'b', saveT = 0, flashT = 0, want = null;
    const same = (x, y) => !!x && !!y && keyOf(x) === keyOf(y);
    const setOpen = open => {
      if (el.hidden === !open) return;
      el.hidden = !open;
      if (opts.onToggle) opts.onToggle(open);
    };

    function show(r) {
      want = r;
      if (r && TR && same(TR.r, r)) { TR.r = r; return Promise.resolve(true); }
      TR = null;
      el.classList.add('loading');
      if (!r) { setOpen(false); return Promise.resolve(false); }
      return load(r).then(d => {
        if (want !== r) return false;
        if (!d) { setOpen(false); return false; }
        TR = { r, ...d, ...edgesOf(r), loop: loops(r), peaks: null };
        loopBtn.setAttribute('aria-pressed', String(TR.loop));
        el.classList.remove('loading');
        setOpen(true);
        draw();
        return true;
      });
    }

    function stop() {
      PENDING = null;
      if (WA) { WA.src.onended = null; try { WA.src.stop(); } catch (e) {} WA = null; }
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
    function start(r, d) {
      const t = TR && same(TR.r, r) ? TR : { ...edgesOf(r), loop: loops(r) };
      const off = -d.reg.start, src = AC.createBufferSource();
      src.buffer = d.buf;
      src.connect(AC.destination);
      src.loop = t.loop; src.loopStart = t.a + off; src.loopEnd = t.b + off;
      if (t.loop) src.start(0, t.a + off); else src.start(0, t.a + off, t.b - t.a);
      WA = { r, d, src, pos: t.a + off, at: AC.currentTime };
      src.onended = () => {
        if (!WA || WA.src !== src) return;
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

    const span = () => TR.reg.end - TR.reg.start;
    const xAt = t => (t - TR.reg.start) / span() * tw.clientWidth;
    const tAt = x => TR.reg.start + Math.min(Math.max(x / tw.clientWidth, 0), 1) * span();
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
      const xa = xAt(TR.a), xb = xAt(TR.b);
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.clearRect(0, 0, w, h);
      g.globalAlpha = 0.12; g.fillStyle = accent; g.fillRect(xa, 0, xb - xa, h);
      const wave = (from, to) => { for (let x = Math.max(0, Math.floor(from)); x < Math.min(w, Math.ceil(to)); x++) g.fillRect(x, mid - p[2 * x + 1] * amp, 1, Math.max(1, (p[2 * x + 1] - p[2 * x]) * amp)); };
      g.globalAlpha = 0.4; g.fillStyle = faint; wave(0, w);
      g.globalAlpha = 1; g.fillStyle = accent; wave(xa, xb);
      // beats as small ticks along the bottom
      g.globalAlpha = 0.7; g.fillStyle = faint;
      (TR.reg.beats || []).forEach(t => g.fillRect(Math.round(xAt(t)), h - 5, 1, 5));
      // the original sample's edges
      g.globalAlpha = 0.5; g.strokeStyle = ink; g.lineWidth = 1; g.setLineDash([3, 3]);
      g.beginPath();
      [0, TR.r.dur_sec].forEach(t => { const x = Math.round(xAt(t)) + 0.5; g.moveTo(x, 0); g.lineTo(x, h); });
      g.stroke(); g.setLineDash([]);
      if (WA && same(WA.r, TR.r)) {
        g.globalAlpha = 1; g.fillStyle = ink;
        g.fillRect(Math.round(xAt(position())) - 0.75, 0, 1.5, h);
      }
      g.globalAlpha = 1;
      ha.style.left = xa + 'px'; hb.style.left = xb + 'px';
      ha.setAttribute('aria-valuetext', `${TR.a.toFixed(3)} seconds`);
      hb.setAttribute('aria-valuetext', `${TR.b.toFixed(3)} seconds`);
      read.textContent = `${TR.a.toFixed(3)} to ${TR.b.toFixed(3)} s · ${(TR.b - TR.a).toFixed(3)} s`;
      resetBtn.disabled = isOrig(TR.r, TR.a, TR.b);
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
    function flash(text) {
      clearTimeout(flashT);
      if (!text) { snapEl.classList.remove('show'); return; }
      snapEl.textContent = text; snapEl.style.left = xAt(TR[EDGE]) + 'px'; snapEl.classList.add('show');
      flashT = setTimeout(() => snapEl.classList.remove('show'), 700);
    }
    function setEdge(h, t) {
      if (h === 'a') TR.a = Math.min(Math.max(t, TR.reg.start, TR.b - 64), TR.b - 0.01);
      else TR.b = Math.max(Math.min(t, TR.reg.end, TR.a + 64), TR.a + 0.01);
      // move the loop on the playing node: no restart, no gap
      if (WA && same(WA.r, TR.r)) { const off = -TR.reg.start; WA.src.loopStart = TR.a + off; WA.src.loopEnd = TR.b + off; }
      draw();
      const r = TR.r, a = TR.a, b = TR.b;
      if (opts.onEdges) opts.onEdges(r, a, b);
      clearTimeout(saveT);
      const round = v => Math.round(v * 1e5) / 1e5;
      saveT = setTimeout(() => save(r, isOrig(r, a, b) ? null : { start: round(a), end: round(b) }), 400);
    }
    // trims live in the library's marks file
    async function save(r, trim) {
      try {
        const res = await fetch('/api/marks', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ song: r.song_slug, file: r.file, trim }) });
        const out = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(out.error || res.statusText);
        r.trim = out.trim;
        if (opts.onSaved) opts.onSaved(r);
      } catch (e) {
        read.textContent = `Not saved: ${e.message}`;
      }
    }
    // a 16th note from the beats around t; 50 ms when there are none
    function sixteenth(t) {
      const b = TR.reg.beats || [];
      if (b.length < 2) return 0.05;
      let k = b.findIndex(x => x > t);
      if (k < 0) k = b.length - 1; else if (k === 0) k = 1;
      return (b[k] - b[k - 1]) / 4;
    }
    // nudge the last touched edge: a 16th note, or 1 ms when fine
    function nudge(dir, fine) {
      if (!TR) return false;
      const t = TR[EDGE];
      setEdge(EDGE, t + dir * (fine ? 0.001 : sixteenth(t)));
      flash(fine ? '1 ms' : '1/16');
      return true;
    }

    tw.addEventListener('pointerdown', e => {
      if (!TR || e.button !== 0) return;
      const x = e.clientX - tw.getBoundingClientRect().left, da = Math.abs(x - xAt(TR.a)), db = Math.abs(x - xAt(TR.b));
      const h = e.target === ha ? 'a' : e.target === hb ? 'b' : Math.min(da, db) <= 10 ? (da <= db ? 'a' : 'b') : null;
      if (!h) return;
      DRAG = EDGE = h;
      tw.setPointerCapture(e.pointerId);
      handle[h].focus({ preventScroll: true });
      e.preventDefault();
    });
    tw.addEventListener('pointermove', e => {
      if (!DRAG || !TR) return;
      const s = snapAt(tAt(e.clientX - tw.getBoundingClientRect().left), e.altKey);
      setEdge(DRAG, s.t);
      flash(s.label);
    });
    ['pointerup', 'pointercancel'].forEach(n => tw.addEventListener(n, () => { DRAG = null; }));
    ha.addEventListener('focus', () => { EDGE = 'a'; });
    hb.addEventListener('focus', () => { EDGE = 'b'; });
    // a focused handle owns left and right, unless the page already used the key
    [ha, hb].forEach(hd => hd.addEventListener('keydown', e => {
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight')) return;
      nudge(e.key === 'ArrowLeft' ? -1 : 1, e.shiftKey);
      e.preventDefault();
      e.stopPropagation();
    }));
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
      clearTimeout(saveT);
      save(r, null);
    });
    addEventListener('resize', draw);
    matchMedia('(prefers-color-scheme: dark)').addEventListener('change', draw);

    return {
      show, play, stop, nudge, redraw: draw, position,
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
