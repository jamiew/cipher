"""Pairwise sample rating game — RLHF-style reward modeling for chopped audio samples.

You rate pairs (A vs B). We solve Bradley-Terry on the rating history to get per-sample
"skill" scores. Then we fit a feature-based regressor (features → skill) so we can predict
quality for samples you've never rated. That model is then used to (a) score future strategy
outputs without listening and (b) drive active-learning pair selection.

Storage:
  ratings.json    — list of {a_id, b_id, winner, ts, stem, song} entries (winner ∈ {a, b, both, neither})
  samples.json    — flat index of every rateable sample with its features + provenance
  bt_scores.json  — solved BT skill per sample_id (rebuilt from ratings.json)
  reward_model.npz — numpy weights for the ridge regressor on features (optional)

Sample IDs are stable: f"{song_slug}|{strategy}|{relative_path}".
"""

from __future__ import annotations

import json
import math
import random
import threading
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).parent.resolve()
RATE_DIR = ROOT / "analysis" / "_rate"
RATE_DIR.mkdir(parents=True, exist_ok=True)

RATINGS_PATH = RATE_DIR / "ratings.json"
SAMPLES_PATH = RATE_DIR / "samples.json"
BT_PATH = RATE_DIR / "bt_scores.json"
MODEL_PATH = RATE_DIR / "reward_model.npz"

_lock = threading.Lock()

# feature vector used by the reward model — derived from chop manifest entries
FEATURE_KEYS = [
    "dur_sec", "rms_dbfs", "peak_dbfs", "attack_db", "tail_db",
    "seam_delta_db", "transient_quality_db", "tail_drop_db", "onset_align_ms",
]


# --- sample index discovery ---------------------------------------------------------------------


def discover_samples(force: bool = False, include_raw: bool = False) -> list[dict]:
    """Walk analysis/*/eval/samples-*/index.json and build a flat catalog of rateable samples.
    By default skips the legacy raw `samples/` dirs — they have 4-8k samples per song without
    full audio stats, which swamp the rating pool. Pass include_raw=True to include them."""
    if not force and SAMPLES_PATH.exists():
        return json.loads(SAMPLES_PATH.read_text())

    out: list[dict] = []
    analysis_root = ROOT / "analysis"
    for song_dir in sorted(analysis_root.iterdir()):
        if not song_dir.is_dir() or song_dir.name == "_rate":
            continue
        # focus on strategy outputs by default — they're already curated
        candidates = list((song_dir / "eval").glob("samples-*")) if (song_dir / "eval").exists() else []
        if include_raw and (song_dir / "samples").exists():
            candidates.append(song_dir / "samples")
        for samples_dir in candidates:
            idx = samples_dir / "index.json"
            if not idx.exists():
                continue
            strategy = samples_dir.name.replace("samples-", "") if samples_dir.name.startswith("samples-") else "raw"
            manifest = json.loads(idx.read_text())
            for s in manifest.get("samples", []):
                sid = f"{song_dir.name}|{strategy}|{s['file']}"
                wav_path = samples_dir / s["file"]
                if not wav_path.exists():
                    continue
                # synthesize the derived features used by the reward model
                tq = max(0.0, s.get("attack_db", -120) - s.get("rms_dbfs", -120))
                td = max(0.0, s.get("peak_dbfs", -120) - s.get("tail_db", -120))
                out.append({
                    "id": sid,
                    "song": song_dir.name,
                    "strategy": strategy,
                    "stem": s.get("stem", "?"),
                    "mode": s.get("mode", "?"),
                    "bars": s.get("bars"),
                    "wav_url": "/" + str(wav_path.relative_to(ROOT)),
                    "rel_path": s["file"],
                    "mfcc_mean": s.get("mfcc_mean"),
                    "features": {
                        "dur_sec": s.get("dur_sec", 0.0),
                        "rms_dbfs": s.get("rms_dbfs", -60),
                        "peak_dbfs": s.get("peak_dbfs", -60),
                        "attack_db": s.get("attack_db", -60),
                        "tail_db": s.get("tail_db", -60),
                        "seam_delta_db": s.get("seam_delta_db", 0.0),
                        "transient_quality_db": tq,
                        "tail_drop_db": td,
                        "onset_align_ms": s.get("onset_align_ms", -1),
                    },
                })
    SAMPLES_PATH.write_text(json.dumps(out, indent=2))
    return out


def _samples_by_id() -> dict[str, dict]:
    return {s["id"]: s for s in discover_samples()}


# --- rating store --------------------------------------------------------------------------------


def load_ratings() -> list[dict]:
    if not RATINGS_PATH.exists():
        return []
    return json.loads(RATINGS_PATH.read_text())


def save_rating(a_id: str, b_id: str, winner: str, stem: str | None = None, song: str | None = None) -> dict:
    """winner ∈ {'a', 'b', 'both', 'neither'}."""
    if winner not in ("a", "b", "both", "neither"):
        raise ValueError(f"bad winner: {winner}")
    entry = {
        "a_id": a_id, "b_id": b_id, "winner": winner,
        "ts": time.time(), "stem": stem, "song": song,
    }
    with _lock:
        ratings = load_ratings()
        ratings.append(entry)
        RATINGS_PATH.write_text(json.dumps(ratings, indent=2))
    return entry


# --- pair sampling -------------------------------------------------------------------------------


def sample_pair(stem_filter: str | None = None, strategy_filter: str | None = None,
                song_filter: str | None = None) -> tuple[dict, dict] | None:
    """Pick a pair. If we have a reward model, prefer pairs the model is uncertain about
    (close predicted scores). Otherwise random."""
    samples = discover_samples()
    if stem_filter:
        samples = [s for s in samples if s["stem"] == stem_filter]
    if strategy_filter:
        samples = [s for s in samples if s["strategy"] == strategy_filter]
    if song_filter:
        samples = [s for s in samples if s["song"] == song_filter]
    if len(samples) < 2:
        return None

    model = _load_model()
    if model is None or len(load_ratings()) < 30:
        # random pair; same stem preferred so comparisons are meaningful
        a = random.choice(samples)
        same_stem = [s for s in samples if s["stem"] == a["stem"] and s["id"] != a["id"]]
        b = random.choice(same_stem or samples)
        if b["id"] == a["id"]:
            return None
        return a, b

    # active learning: predict score for every sample, sample pairs weighted by 1/|Δscore|
    feats = np.array([_feat_vec(s) for s in samples])
    scores = _predict(feats, model)
    # pick anchor by softmax(high score) — focus on near-top candidates (where it matters)
    p_anchor = _softmax(scores * 1.5)
    a_idx = int(np.random.choice(len(samples), p=p_anchor))
    a = samples[a_idx]
    # opponent: same stem, score close to a
    candidates = [(i, s) for i, s in enumerate(samples) if s["stem"] == a["stem"] and s["id"] != a["id"]]
    if not candidates:
        return None
    diffs = np.array([abs(scores[i] - scores[a_idx]) for i, _ in candidates])
    weights = np.exp(-diffs * 5.0)  # prefer close scores
    weights /= weights.sum()
    b_idx_local = int(np.random.choice(len(candidates), p=weights))
    b = candidates[b_idx_local][1]
    return a, b


# --- Bradley-Terry skill solver -----------------------------------------------------------------


def solve_bt(ratings: list[dict], n_iter: int = 50, reg: float = 0.5) -> dict[str, float]:
    """Bradley-Terry MM algorithm (Hunter 2004). Returns log-skill per sample id.
    Treats 'both' as 0.5 win for each, 'neither' as 0.5 loss for each."""
    # count wins
    wins: dict[str, float] = {}
    contests: dict[tuple[str, str], float] = {}
    for r in ratings:
        a, b, w = r["a_id"], r["b_id"], r["winner"]
        if w == "a":
            wins[a] = wins.get(a, 0) + 1.0
        elif w == "b":
            wins[b] = wins.get(b, 0) + 1.0
        elif w == "both":
            wins[a] = wins.get(a, 0) + 0.5
            wins[b] = wins.get(b, 0) + 0.5
        elif w == "neither":
            # contributes to denominator but no wins
            pass
        contests[(a, b)] = contests.get((a, b), 0) + 1.0

    ids = sorted({i for pair in contests for i in pair})
    if not ids:
        return {}
    pi = {i: 1.0 for i in ids}
    for _ in range(n_iter):
        new_pi = {}
        for i in ids:
            num = wins.get(i, 0) + reg  # ridge prior so unrated samples don't blow up
            denom = reg / 1.0
            for (a, b), n in contests.items():
                if i == a:
                    denom += n / (pi[a] + pi[b])
                elif i == b:
                    denom += n / (pi[a] + pi[b])
            new_pi[i] = num / max(denom, 1e-9)
        # normalize so geometric mean = 1
        log_mean = np.mean([math.log(v) for v in new_pi.values()])
        pi = {i: v / math.exp(log_mean) for i, v in new_pi.items()}
    # return log-scores (zero-mean)
    return {i: math.log(v) for i, v in pi.items()}


def update_bt() -> dict[str, float]:
    """Recompute and persist BT scores."""
    scores = solve_bt(load_ratings())
    BT_PATH.write_text(json.dumps(scores, indent=2))
    return scores


def load_bt() -> dict[str, float]:
    if not BT_PATH.exists():
        return {}
    return json.loads(BT_PATH.read_text())


# --- reward model (ridge regression on features) ------------------------------------------------


N_MFCC = 13  # matches chop._fingerprint output dimensionality


def _feat_vec(sample: dict) -> np.ndarray:
    f = sample.get("features", {})
    stems = ["drums", "bass", "vocals", "guitar", "piano", "other"]
    stem_oh = [1.0 if sample.get("stem") == s else 0.0 for s in stems]
    vec = [f.get(k, 0.0) for k in FEATURE_KEYS]
    # 13-d MFCC-mean embedding if available (much richer than scalar audio stats)
    mfcc = sample.get("mfcc_mean") or [0.0] * N_MFCC
    if len(mfcc) < N_MFCC:
        mfcc = list(mfcc) + [0.0] * (N_MFCC - len(mfcc))
    return np.array(vec + stem_oh + list(mfcc[:N_MFCC]), dtype=np.float32)


def train_reward(min_ratings: int = 50) -> dict:
    """Solve BT → fit ridge regression on features → skill. Returns summary."""
    ratings = load_ratings()
    if len(ratings) < min_ratings:
        return {"status": "insufficient_data", "n_ratings": len(ratings), "need": min_ratings}
    scores = update_bt()
    samples = {s["id"]: s for s in discover_samples()}

    X, y, ids = [], [], []
    for sid, sk in scores.items():
        s = samples.get(sid)
        if s is None:
            continue
        X.append(_feat_vec(s))
        y.append(sk)
        ids.append(sid)
    if len(X) < 10:
        return {"status": "not_enough_rated_samples", "n": len(X)}
    X = np.stack(X)
    y = np.array(y, dtype=np.float32)

    # standardize, ridge regression
    mu, sigma = X.mean(0), X.std(0) + 1e-6
    Xn = (X - mu) / sigma
    Xb = np.hstack([Xn, np.ones((Xn.shape[0], 1))])
    lam = 1.0
    A = Xb.T @ Xb + lam * np.eye(Xb.shape[1])
    A[-1, -1] -= lam  # remove regularizer from bias term only (keep the data contribution)
    w = np.linalg.solve(A, Xb.T @ y)

    np.savez(MODEL_PATH, w=w, mu=mu, sigma=sigma)

    # report per-strategy mean predicted score across ALL samples (not just rated)
    all_samples = discover_samples()
    feats_all = np.stack([_feat_vec(s) for s in all_samples])
    preds = _predict(feats_all, {"w": w, "mu": mu, "sigma": sigma})
    by_strat: dict[str, list[float]] = {}
    by_strat_stem: dict[tuple[str, str], list[float]] = {}
    for s, p in zip(all_samples, preds):
        by_strat.setdefault(s["strategy"], []).append(float(p))
        by_strat_stem.setdefault((s["strategy"], s["stem"]), []).append(float(p))

    summary = {
        "status": "trained",
        "n_ratings": len(ratings),
        "n_rated_samples": len(X),
        "n_all_samples": len(all_samples),
        "fit_residual_rms": float(np.sqrt(np.mean((Xb @ w - y) ** 2))),
        "feature_weights": {k: float(w[i] / sigma[i]) for i, k in enumerate(FEATURE_KEYS)},
        "stem_weights": {s: float(w[len(FEATURE_KEYS) + i] / sigma[len(FEATURE_KEYS) + i])
                         for i, s in enumerate(["drums", "bass", "vocals", "guitar", "piano", "other"])},
        "per_strategy_mean": {k: round(float(np.mean(v)), 3) for k, v in by_strat.items()},
        "per_strategy_stem_mean": {f"{k[0]}/{k[1]}": round(float(np.mean(v)), 3)
                                    for k, v in by_strat_stem.items()},
    }
    (RATE_DIR / "training_summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def _load_model() -> dict | None:
    if not MODEL_PATH.exists():
        return None
    d = np.load(MODEL_PATH)
    return {"w": d["w"], "mu": d["mu"], "sigma": d["sigma"]}


def _predict(X: np.ndarray, model: dict) -> np.ndarray:
    Xn = (X - model["mu"]) / model["sigma"]
    Xb = np.hstack([Xn, np.ones((Xn.shape[0], 1))])
    return Xb @ model["w"]


def _softmax(x: np.ndarray) -> np.ndarray:
    x = x - x.max()
    e = np.exp(x)
    return e / e.sum()


# --- summary endpoints ---------------------------------------------------------------------------


RATING_HTML = """<!doctype html>
<html><head><title>Cipher — Rate Samples</title>
<style>
body{font-family:ui-monospace,monospace;background:#0a0a0a;color:#ddd;margin:0;padding:0;height:100vh;display:flex;flex-direction:column;overflow:hidden}
header{padding:10px 20px;border-bottom:1px solid #222;display:flex;justify-content:space-between;align-items:center;flex-shrink:0}
h1{margin:0;font-size:14px;color:#fa6;font-weight:normal}
.help{color:#666;font-size:11px}
.main{flex:1;display:grid;grid-template-columns:1fr 1fr;gap:0;overflow:hidden}
.pane{padding:30px;display:flex;flex-direction:column;justify-content:center;align-items:center;border-right:1px solid #222;position:relative;transition:background 0.1s}
.pane:last-child{border-right:none}
.pane.muted{opacity:0.3}
.pane.active{box-shadow:inset 0 0 0 2px #fa6}
.pane.active .label::before{content:"▶ ";color:#fa6}
.pane.selected{background:#1a2a1a}
.pane.rejected{background:#2a1a1a}
.label{font-size:48px;color:#444;margin-bottom:20px;font-weight:bold}
.meta{font-size:11px;color:#888;text-align:center;margin-bottom:20px;line-height:1.5}
.meta b{color:#fa6;font-weight:normal}
audio{width:90%;max-width:500px}
.wave{margin:20px 0;width:90%;max-width:500px}
footer{padding:10px 20px;border-top:1px solid #222;display:flex;justify-content:space-between;font-size:11px;color:#888;flex-shrink:0}
.standings{position:fixed;inset:40px;background:#111;border:1px solid #333;padding:30px;overflow:auto;z-index:10;display:none;border-radius:6px}
.standings.show{display:block}
.standings h2{margin-top:0;color:#fa6}
table{border-collapse:collapse;width:100%;font-size:11px}
th,td{padding:6px 10px;border-bottom:1px solid #222;text-align:left}
th{color:#888;font-weight:normal}
.kbd{display:inline-block;padding:2px 6px;background:#222;border-radius:3px;color:#fa6;font-size:10px;margin:0 2px}
.flash{position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);font-size:80px;color:#fa6;opacity:0;transition:opacity 0.2s;pointer-events:none;z-index:20}
.flash.show{opacity:1}
</style></head>
<body>
<header>
  <h1>SAMPLE RATING — pairwise</h1>
  <div class="help">
    <span class="kbd">←</span>A wins <span class="kbd">→</span>B wins <span class="kbd">↑</span>both <span class="kbd">↓</span>neither
    · <span class="kbd">Space</span>switch A/B · <span class="kbd">1</span>/<span class="kbd">2</span>jump · <span class="kbd">Q</span>peek · <span class="kbd">R</span>reroll · <span class="kbd">T</span>train · <span class="kbd">Tab</span>standings
  </div>
  <button id="standingsBtn" style="background:#222;color:#fa6;border:1px solid #444;padding:4px 10px;border-radius:3px;cursor:pointer;font-family:inherit">standings</button>
</header>
<div class="main">
  <div class="pane" id="paneA">
    <div class="label">A</div>
    <div class="meta" id="metaA">loading…</div>
    <div class="wave" id="waveA"></div>
    <audio id="audA" controls loop autoplay></audio>
  </div>
  <div class="pane" id="paneB">
    <div class="label">B</div>
    <div class="meta" id="metaB">loading…</div>
    <div class="wave" id="waveB"></div>
    <audio id="audB" controls loop autoplay></audio>
  </div>
</div>
<footer>
  <span id="status">ratings: 0</span>
  <span id="hint"></span>
</footer>
<div class="standings" id="standings"></div>
<div class="flash" id="flash"></div>
<script>
let pair = null, total = 0, active = 'a';  // which side is currently playing
const audA = document.getElementById('audA'), audB = document.getElementById('audB');
const paneA = document.getElementById('paneA'), paneB = document.getElementById('paneB');
const flash = document.getElementById('flash');

function setActive(which) {
  active = which;
  if (which === 'a') { audB.pause(); audA.currentTime = 0; audA.play().catch(()=>{}); paneA.classList.add('active'); paneB.classList.remove('active'); }
  else { audA.pause(); audB.currentTime = 0; audB.play().catch(()=>{}); paneB.classList.add('active'); paneA.classList.remove('active'); }
}

async function loadPair() {
  paneA.className = 'pane'; paneB.className = 'pane';
  const r = await fetch('/api/rate/pair');
  pair = await r.json();
  if (!pair || !pair.a) { document.getElementById('metaA').textContent = 'no pair available'; return; }
  document.getElementById('metaA').innerHTML = formatMeta(pair.a);
  document.getElementById('metaB').innerHTML = formatMeta(pair.b);
  audA.src = pair.a.wav_url; audB.src = pair.b.wav_url;
  audA.volume = 0.9; audB.volume = 0.9;
  setActive('a');
}

function formatMeta(s) {
  const f = s.features || {};
  return `<b>${s.song}</b><br>${s.strategy} / <b>${s.stem}</b> / ${s.mode}${s.bars ? ' '+s.bars+'bar' : ''}<br>` +
         `dur ${f.dur_sec?.toFixed?.(2)}s · rms ${f.rms_dbfs?.toFixed?.(1)}dB · tq ${f.transient_quality_db?.toFixed?.(1)}dB`;
}

async function submit(winner) {
  if (!pair) return;
  // visual feedback
  const a = document.getElementById('paneA'), b = document.getElementById('paneB');
  if (winner === 'a') { a.classList.add('selected'); b.classList.add('rejected'); flashIcon('A ✓'); }
  else if (winner === 'b') { b.classList.add('selected'); a.classList.add('rejected'); flashIcon('B ✓'); }
  else if (winner === 'both') { a.classList.add('selected'); b.classList.add('selected'); flashIcon('★★'); }
  else { a.classList.add('rejected'); b.classList.add('rejected'); flashIcon('✗'); }
  await fetch('/api/rate/submit', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({a_id: pair.a.id, b_id: pair.b.id, winner, stem: pair.a.stem, song: pair.a.song})});
  total++;
  document.getElementById('status').textContent = `ratings: ${total}`;
  setTimeout(loadPair, 250);
}

function flashIcon(s) { flash.textContent = s; flash.classList.add('show'); setTimeout(()=>flash.classList.remove('show'), 220); }

async function showStandings() {
  const r = await fetch('/api/rate/standings');
  const d = await r.json();
  const div = document.getElementById('standings');
  let html = `<h2>standings · ${d.n_ratings} ratings · ${d.n_rated_samples} rated samples</h2>`;
  html += '<h3>per strategy (mean BT skill)</h3><table><tr><th>strategy</th><th>mean</th></tr>';
  Object.entries(d.per_strategy_bt_mean).forEach(([k,v]) => { html += `<tr><td>${k}</td><td>${v}</td></tr>`; });
  html += '</table><h3>per strategy / stem</h3><table><tr><th>strategy/stem</th><th>mean</th></tr>';
  Object.entries(d.per_strategy_stem_bt_mean).forEach(([k,v]) => { html += `<tr><td>${k}</td><td>${v}</td></tr>`; });
  html += '</table><h3>top 10</h3><table><tr><th>BT</th><th>stem</th><th>strategy</th><th>song</th><th></th></tr>';
  d.top10.forEach(s => { html += `<tr><td>${s.bt}</td><td>${s.stem}</td><td>${s.strategy}</td><td>${s.song?.slice(0,30)}</td><td><audio controls src="${s.wav_url}" style="height:24px"></audio></td></tr>`; });
  html += '</table><h3>bottom 10</h3><table><tr><th>BT</th><th>stem</th><th>strategy</th><th>song</th><th></th></tr>';
  d.bottom10.forEach(s => { html += `<tr><td>${s.bt}</td><td>${s.stem}</td><td>${s.strategy}</td><td>${s.song?.slice(0,30)}</td><td><audio controls src="${s.wav_url}" style="height:24px"></audio></td></tr>`; });
  html += '</table>';
  div.innerHTML = html;
  div.classList.add('show');
}
function hideStandings() { document.getElementById('standings').classList.remove('show'); }

async function trainModel() {
  document.getElementById('hint').textContent = 'training…';
  const r = await fetch('/api/rate/train', {method: 'POST'});
  const d = await r.json();
  document.getElementById('hint').textContent = `model: ${d.status} (${d.n_ratings||0} ratings)`;
  setTimeout(()=>{document.getElementById('hint').textContent='';}, 4000);
}

document.addEventListener('keydown', e => {
  if (e.target.tagName === 'INPUT') return;
  const k = e.key.toLowerCase();
  if (k === 'arrowleft' || k === 'a') { e.preventDefault(); submit('a'); }
  else if (k === 'arrowright' || k === 'd') { e.preventDefault(); submit('b'); }
  else if (k === 'arrowup' || k === 'w') { e.preventDefault(); submit('both'); }
  else if (k === 'arrowdown' || k === 's') { e.preventDefault(); submit('neither'); }
  // Space = toggle which side is playing (A↔B). only one plays at a time.
  else if (k === ' ') { e.preventDefault(); setActive(active === 'a' ? 'b' : 'a'); }
  // 1 / 2 = jump-set active (no toggle, hard switch)
  else if (k === '1') { e.preventDefault(); setActive('a'); }
  else if (k === '2') { e.preventDefault(); setActive('b'); }
  // Q = peek at the other side for ~1.5s, then snap back
  else if (k === 'q') {
    e.preventDefault();
    const prev = active;
    setActive(prev === 'a' ? 'b' : 'a');
    setTimeout(() => setActive(prev), 1500);
  }
  else if (k === 'r') { loadPair(); }
  else if (k === 't') { trainModel(); }
  else if (k === 'tab') { e.preventDefault(); showStandings(); }
  else if (k === 'escape') { hideStandings(); }
});
// click on a pane to make it active
paneA.addEventListener('click', e => { if (e.target.tagName !== 'AUDIO') setActive('a'); });
paneB.addEventListener('click', e => { if (e.target.tagName !== 'AUDIO') setActive('b'); });
document.addEventListener('keyup', e => { if (e.key === 'Tab') hideStandings(); });

document.getElementById('standingsBtn').addEventListener('click', showStandings);
document.getElementById('standings').addEventListener('click', e => { if (e.target.id === 'standings') hideStandings(); });
// load initial total
fetch('/api/rate/standings').then(r=>r.json()).then(d => { total = d.n_ratings; document.getElementById('status').textContent = `ratings: ${total}`; });
loadPair();
</script></body></html>"""


def standings() -> dict:
    ratings = load_ratings()
    bt = load_bt()
    samples = _samples_by_id()
    # top/bottom 10 by BT
    rated = sorted(bt.items(), key=lambda x: -x[1])
    def row(sid, sk):
        s = samples.get(sid, {})
        return {"id": sid, "bt": round(sk, 3), "stem": s.get("stem"),
                "strategy": s.get("strategy"), "song": s.get("song"),
                "wav_url": s.get("wav_url")}
    # per-stem and per-strategy means
    by_strat: dict[str, list[float]] = {}
    by_strat_stem: dict[tuple[str, str], list[float]] = {}
    for sid, sk in bt.items():
        s = samples.get(sid)
        if s is None:
            continue
        by_strat.setdefault(s["strategy"], []).append(sk)
        by_strat_stem.setdefault((s["strategy"], s["stem"]), []).append(sk)
    return {
        "n_ratings": len(ratings),
        "n_rated_samples": len(bt),
        "top10": [row(i, s) for i, s in rated[:10]],
        "bottom10": [row(i, s) for i, s in rated[-10:][::-1]],
        "per_strategy_bt_mean": {k: round(float(np.mean(v)), 3) for k, v in by_strat.items()},
        "per_strategy_stem_bt_mean": {f"{k[0]}/{k[1]}": round(float(np.mean(v)), 3)
                                       for k, v in by_strat_stem.items()},
    }
