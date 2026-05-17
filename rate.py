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
import os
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


def _categorize(stem: str, mode: str, bars, dur_sec: float) -> str:
    """Bucket a sample into a category for filtering. First match wins."""
    if stem == "drums" and (mode == "oneshot" or (mode == "?" and dur_sec < 0.6)):
        return "drum-oneshot"
    if stem != "drums" and mode == "oneshot" and dur_sec < 1.0:
        return "pitched-oneshot"
    if stem == "vocals" and mode not in ("grid", "?"):
        return "vocal-phrase"
    if bars in (1, 2, 4, 8):
        return f"{bars}-bar"
    if mode == "loop":
        return "loop"
    return "other"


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
                stem = s.get("stem", "?")
                mode = s.get("mode", "?")
                bars = s.get("bars")
                dur_sec = float(s.get("dur_sec", 0.0) or 0.0)
                out.append({
                    "id": sid,
                    "song": song_dir.name,
                    "strategy": strategy,
                    "stem": stem,
                    "mode": mode,
                    "bars": bars,
                    "category": _categorize(stem, mode, bars, dur_sec),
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


RATINGS_BAK_PATH = RATE_DIR / "ratings.json.bak"
RATINGS_JOURNAL_PATH = RATE_DIR / "ratings.journal.jsonl"


def load_ratings() -> list[dict]:
    """Read ratings.json. If primary is missing or corrupt, fall back to .bak, then
    rebuild from the append-only journal as last resort. Never raises on user data."""
    for path in (RATINGS_PATH, RATINGS_BAK_PATH):
        if path.exists():
            try:
                return json.loads(path.read_text())
            except json.JSONDecodeError as e:
                print(f"  [rate] {path.name} unreadable ({e}); trying next fallback")
    # rebuild from journal as last resort
    if RATINGS_JOURNAL_PATH.exists():
        out: list[dict] = []
        for line in RATINGS_JOURNAL_PATH.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        if out:
            print(f"  [rate] recovered {len(out)} entries from journal")
            return out
    return []


def _append_entry(entry: dict) -> None:
    """Persist one rating with three layers of safety:
      1. append to the journal (atomic, single line write)
      2. atomic-rename a fresh ratings.json (tmp → final via os.replace)
      3. keep the previous ratings.json as .bak so corruption is recoverable
    Callers must hold _lock."""
    RATE_DIR.mkdir(parents=True, exist_ok=True)
    # 1) journal — append-only, the source of truth if everything else explodes
    with RATINGS_JOURNAL_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
        f.flush()
        os.fsync(f.fileno())
    # 2) read current, append, atomic-write
    ratings = load_ratings()
    ratings.append(entry)
    tmp = RATINGS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(ratings, indent=2))
    # 3) rotate previous → .bak before swap
    if RATINGS_PATH.exists():
        try:
            os.replace(RATINGS_PATH, RATINGS_BAK_PATH)
        except OSError:
            pass
    os.replace(tmp, RATINGS_PATH)


def save_rating(a_id: str, b_id: str, winner: str, stem: str | None = None, song: str | None = None) -> dict:
    """winner ∈ {'a', 'b', 'both', 'neither'}."""
    if winner not in ("a", "b", "both", "neither"):
        raise ValueError(f"bad winner: {winner}")
    entry = {
        "a_id": a_id, "b_id": b_id, "winner": winner,
        "ts": time.time(), "stem": stem, "song": song,
    }
    with _lock:
        _append_entry(entry)
    return entry


# --- single-sample voting ------------------------------------------------------------------------


def save_vote(sample_id: str, vote: str, stem: str | None = None, song: str | None = None) -> dict:
    """Single-sample thumbs vote. vote ∈ {'up', 'down'}."""
    if vote not in ("up", "down"):
        raise ValueError(f"bad vote: {vote}")
    entry = {
        "kind": "single", "sample_id": sample_id, "vote": vote,
        "ts": time.time(), "stem": stem, "song": song,
    }
    with _lock:
        _append_entry(entry)
    return entry


def voted_ids() -> set[str]:
    """Set of sample_ids that have a thumbs vote (up or down)."""
    return {r["sample_id"] for r in load_ratings() if r.get("kind") == "single" and r.get("sample_id")}


def favorited_samples() -> list[dict]:
    """Samples the user has signaled they like: thumbs-up singles plus A/B winners,
    excluding anything net-negative. Returned rows merge sample catalog metadata with
    vote tallies and BT score (when available), sorted best-first."""
    ratings = load_ratings()
    n_up: dict[str, int] = {}
    n_down: dict[str, int] = {}
    n_win: dict[str, int] = {}
    n_loss: dict[str, int] = {}
    last_ts: dict[str, float] = {}
    for r in ratings:
        ts = float(r.get("ts") or 0.0)
        if r.get("kind") == "single":
            sid = r.get("sample_id")
            if not sid:
                continue
            if r.get("vote") == "up":
                n_up[sid] = n_up.get(sid, 0) + 1
            elif r.get("vote") == "down":
                n_down[sid] = n_down.get(sid, 0) + 1
            last_ts[sid] = max(last_ts.get(sid, 0.0), ts)
            continue
        a, b = r.get("a_id"), r.get("b_id")
        w = r.get("winner")
        if not a or not b:
            continue
        if w == "both":
            n_win[a] = n_win.get(a, 0) + 1
            n_win[b] = n_win.get(b, 0) + 1
        elif w == "a":
            n_win[a] = n_win.get(a, 0) + 1
            n_loss[b] = n_loss.get(b, 0) + 1
        elif w == "b":
            n_win[b] = n_win.get(b, 0) + 1
            n_loss[a] = n_loss.get(a, 0) + 1
        # "neither" doesn't move the needle for favorites
        for sid in (a, b):
            last_ts[sid] = max(last_ts.get(sid, 0.0), ts)

    candidate_ids = set(n_up) | set(n_win)
    if not candidate_ids:
        return []
    catalog = _samples_by_id()
    bt_scores: dict[str, float] = {}
    if BT_PATH.exists():
        try:
            bt_scores = json.loads(BT_PATH.read_text())
        except Exception:
            bt_scores = {}

    out: list[dict] = []
    for sid in candidate_ids:
        up = n_up.get(sid, 0)
        down = n_down.get(sid, 0)
        # any net-negative thumbs disqualifies regardless of A/B wins
        if down > up and (up + n_win.get(sid, 0)) <= down + n_loss.get(sid, 0):
            continue
        s = catalog.get(sid)
        if not s:
            # sample was deleted/dedup'd since rating; skip silently
            continue
        out.append({
            **s,
            "n_up": up,
            "n_down": down,
            "n_win": n_win.get(sid, 0),
            "n_loss": n_loss.get(sid, 0),
            "bt_score": bt_scores.get(sid),
            "last_ts": last_ts.get(sid, 0.0),
        })

    def sort_key(r: dict) -> tuple:
        # best-first: BT score (if any), then signal balance, then recency
        bt = r["bt_score"] if r["bt_score"] is not None else -1e9
        signal = (r["n_up"] + r["n_win"]) - (r["n_down"] + r["n_loss"])
        return (-bt, -signal, -r["last_ts"])

    out.sort(key=sort_key)
    return out


def favorites_zip_bytes() -> bytes:
    """Bundle every favorited WAV into an in-memory zip. Returns the zip bytes.
    File names are prefixed with the song slug + stem so they stay legible after extraction."""
    import io
    import zipfile
    favs = favorited_samples()
    buf = io.BytesIO()
    seen: dict[str, int] = {}
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for r in favs:
            wav_url = r.get("wav_url") or ""
            wav_path = ROOT / wav_url.lstrip("/")
            if not wav_path.exists():
                continue
            stem_part = (r.get("stem") or "stem")
            base = Path(r["rel_path"]).name if r.get("rel_path") else wav_path.name
            arc = f"{r['song']}/{stem_part}/{base}"
            # avoid name collisions
            if arc in seen:
                seen[arc] += 1
                arc = arc.replace(".wav", f"_{seen[arc]}.wav")
            else:
                seen[arc] = 0
            zf.write(wav_path, arcname=arc)
    return buf.getvalue()


def vote_counts() -> dict:
    """Tally up/down votes per stem/category — fuels the standings panel."""
    ups: dict[str, int] = {}
    downs: dict[str, int] = {}
    by_stem: dict[str, dict[str, int]] = {}
    n_up = n_down = 0
    for r in load_ratings():
        if r.get("kind") != "single":
            continue
        v = r.get("vote")
        sid = r.get("sample_id")
        stem = r.get("stem") or "?"
        if v == "up":
            ups[sid] = ups.get(sid, 0) + 1
            n_up += 1
        elif v == "down":
            downs[sid] = downs.get(sid, 0) + 1
            n_down += 1
        by_stem.setdefault(stem, {"up": 0, "down": 0})[v] = by_stem[stem].get(v, 0) + 1
    return {"n_up": n_up, "n_down": n_down, "by_stem": by_stem, "ups": ups, "downs": downs}


def pick_sample(stem_filter: str | None = None, strategy_filter: str | None = None,
                song_filter: str | None = None, category_filter: str | None = None,
                exclude_voted: bool = True) -> dict | None:
    """Pick one sample for the single-sample UI. Honors filters and (by default) excludes
    samples already thumbs-voted on. If a reward model exists, uses softmax(score) to focus
    on the predicted-top region; else uniform random."""
    samples = discover_samples()
    if stem_filter:
        samples = [s for s in samples if s["stem"] == stem_filter]
    if strategy_filter:
        samples = [s for s in samples if s["strategy"] == strategy_filter]
    if song_filter:
        samples = [s for s in samples if s["song"] == song_filter]
    if category_filter:
        samples = [s for s in samples if s.get("category") == category_filter]
    if exclude_voted:
        skip = voted_ids()
        samples = [s for s in samples if s["id"] not in skip]
    if not samples:
        return None
    model = _load_model()
    if model is None:
        return random.choice(samples)
    feats = np.array([_feat_vec(s) for s in samples])
    scores = _predict(feats, model)
    p = _softmax(scores * 1.0)
    idx = int(np.random.choice(len(samples), p=p))
    return samples[idx]


# --- pair sampling -------------------------------------------------------------------------------


def sample_pair(stem_filter: str | None = None, strategy_filter: str | None = None,
                song_filter: str | None = None, category_filter: str | None = None) -> tuple[dict, dict] | None:
    """Pick a pair. If we have a reward model, prefer pairs the model is uncertain about
    (close predicted scores). Otherwise random."""
    samples = discover_samples()
    if stem_filter:
        samples = [s for s in samples if s["stem"] == stem_filter]
    if strategy_filter:
        samples = [s for s in samples if s["strategy"] == strategy_filter]
    if song_filter:
        samples = [s for s in samples if s["song"] == song_filter]
    if category_filter:
        samples = [s for s in samples if s.get("category") == category_filter]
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
        if r.get("kind") == "single" or "a_id" not in r:
            continue  # single-sample thumbs votes — not BT material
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


RATING_HTML = r"""<!doctype html>
<html><head><title>Cipher — Rate Samples</title>
<meta charset="utf-8">
<style>
:root{
  --paper:#fbfaf7; --paper-2:#f4f2ec; --paper-3:#ebe8e0;
  --ink:#16140f; --ink-soft:#56524a; --ink-faint:#a09c92;
  --rule:#d4d0c4; --rule-soft:#e4e0d4;
  --accent:#7a1b14; --accent-2:#b8431e; --gold:#c89529; --gold-soft:#f4dc92;
  --good:#2d7a3e; --bad:#7a1b14;
}
*{box-sizing:border-box}
body{font:14px/1.5 'JetBrains Mono', ui-monospace, monospace;background:var(--paper);color:var(--ink);margin:0;padding:0;min-height:100vh;display:flex;flex-direction:column}
header{display:flex;justify-content:space-between;align-items:center;padding:10px 18px;border-bottom:1px solid var(--rule);background:var(--paper);position:sticky;top:0;z-index:5}
h1{margin:0;font-size:13px;letter-spacing:0.12em;text-transform:uppercase;color:var(--accent);font-weight:600}
.hdrbtns{display:flex;gap:6px}
.hdrbtns button{background:var(--paper);color:var(--ink-soft);border:1px solid var(--rule);padding:5px 11px;border-radius:3px;cursor:pointer;font-family:inherit;font-size:12px;transition:all 0.1s}
.hdrbtns button:hover{border-color:var(--accent);color:var(--accent)}
.hdrbtns button.on{background:var(--accent);color:var(--paper);border-color:var(--accent)}
.kbd{display:inline-block;padding:1px 5px;background:var(--paper-2);border:1px solid var(--rule);border-radius:3px;color:var(--ink-soft);font-size:10px;margin-left:6px;font-family:inherit}
.hdrbtns button .kbd{margin-left:8px;background:transparent;border-color:transparent;color:var(--ink-faint)}
.hdrbtns button.on .kbd{color:var(--paper)}
main{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:24px 16px;gap:18px}
.card{width:100%;max-width:780px;background:var(--paper);border:1px solid var(--rule);border-radius:8px;padding:22px 26px;box-shadow:0 2px 8px rgba(0,0,0,0.04)}
.song{font-size:16px;font-weight:600;color:var(--ink);margin:0 0 4px 0;line-height:1.3}
.sub{font-size:12px;color:var(--ink-soft);margin-bottom:18px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.sub .pill{background:var(--paper-2);border:1px solid var(--rule);padding:2px 8px;border-radius:10px;font-size:11px}
.sub .pill.cat{background:var(--gold-soft);border-color:var(--gold)}
.sub .pill.stem{color:var(--accent);font-weight:600}
.player{display:flex;align-items:center;gap:14px;margin:6px 0 14px 0}
.playbtn{width:46px;height:46px;border-radius:50%;background:var(--accent);color:var(--paper);border:none;cursor:pointer;display:flex;align-items:center;justify-content:center;transition:transform 0.1s;flex-shrink:0}
.playbtn:hover{background:var(--accent-2);transform:scale(1.05)}
.playbtn:active{transform:scale(0.96)}
.playbtn svg{fill:var(--paper);margin-left:2px}
.playbtn.playing svg{margin-left:0}
.wsbox{flex:1;min-width:0}
#waveform{width:100%;height:64px;background:var(--paper-2);border-radius:4px}
.time{font-size:11px;color:var(--ink-soft);min-width:78px;text-align:right;font-variant-numeric:tabular-nums}
.toolbar{display:flex;gap:6px;margin:0 0 14px 0;flex-wrap:wrap}
.toolbar button{background:var(--paper);color:var(--ink-soft);border:1px solid var(--rule);padding:4px 10px;border-radius:3px;cursor:pointer;font-family:inherit;font-size:11px}
.toolbar button:hover{border-color:var(--accent);color:var(--accent)}
.toolbar button.on{background:var(--gold-soft);border-color:var(--gold);color:var(--ink)}
.metaTable{display:grid;grid-template-columns:max-content 1fr;gap:4px 12px;font-size:11px;padding:12px 14px;background:var(--paper-2);border-radius:4px;border:1px solid var(--rule-soft);margin-top:8px}
.metaTable b{color:var(--ink-soft);font-weight:500}
.metaTable span{color:var(--ink);font-variant-numeric:tabular-nums}
.metaTable h5{grid-column:1/-1;margin:6px 0 2px 0;font-size:10px;text-transform:uppercase;letter-spacing:0.1em;color:var(--ink-faint);font-weight:600}
.metaTable h5:first-child{margin-top:0}
.votes{display:flex;gap:10px;justify-content:center;width:100%;max-width:780px}
.votebtn{flex:1;padding:14px 16px;border-radius:6px;border:1px solid var(--rule);background:var(--paper);color:var(--ink);cursor:pointer;font-family:inherit;font-size:13px;display:flex;flex-direction:column;align-items:center;gap:4px;transition:all 0.1s}
.votebtn:hover{transform:translateY(-1px);box-shadow:0 2px 8px rgba(0,0,0,0.08)}
.votebtn.good:hover{border-color:var(--good);color:var(--good)}
.votebtn.bad:hover{border-color:var(--bad);color:var(--bad)}
.votebtn.nav:hover{border-color:var(--gold);color:var(--ink)}
.votebtn .label{font-weight:600;font-size:13px}
.votebtn .hint{font-size:10px;color:var(--ink-faint)}
.status{font-size:11px;color:var(--ink-soft);text-align:center;max-width:780px;width:100%}
.status .sep{color:var(--ink-faint);margin:0 6px}
.flash{position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);font-size:120px;color:var(--accent);opacity:0;transition:opacity 0.2s;pointer-events:none;z-index:50;text-shadow:0 4px 16px rgba(0,0,0,0.15)}
.flash.good{color:var(--good)}.flash.bad{color:var(--bad)}
.flash.show{opacity:0.85}
/* slide-in side panels — independent, only one open at a time, no scrim */
.panel{position:fixed;top:0;right:0;bottom:0;width:340px;background:var(--paper);border-left:1px solid var(--rule);box-shadow:-4px 0 16px rgba(0,0,0,0.08);transform:translateX(100%);transition:transform 0.18s ease-out;z-index:20;overflow-y:auto;padding:18px 20px;font-size:12px}
.panel.show{transform:translateX(0)}
.panel h2{margin:0 0 14px 0;font-size:12px;text-transform:uppercase;letter-spacing:0.12em;color:var(--accent);font-weight:600;display:flex;justify-content:space-between;align-items:center}
.panel h2 .closebtn{background:none;border:none;font-size:18px;color:var(--ink-faint);cursor:pointer;padding:0;line-height:1}
.panel h2 .closebtn:hover{color:var(--accent)}
.panel.standings{width:520px}
.panel .row{display:grid;grid-template-columns:120px 1fr 44px;gap:8px;align-items:center;margin-bottom:8px}
.panel .row label{color:var(--ink-soft)}
.panel .row input[type=range]{width:100%}
.panel .row .val{color:var(--accent);text-align:right;font-variant-numeric:tabular-nums;font-size:11px}
.panel .row input[type=checkbox]{justify-self:start}
.panel .row select{background:var(--paper);color:var(--ink);border:1px solid var(--rule);padding:3px 5px;font-family:inherit;font-size:11px;border-radius:3px;width:100%}
.panel .filterRow{display:grid;grid-template-columns:80px 1fr;gap:8px;align-items:center;margin-bottom:8px}
.panel .filterRow label{color:var(--ink-soft)}
.panel .filterRow select{background:var(--paper);color:var(--ink);border:1px solid var(--rule);padding:5px 6px;font-family:inherit;font-size:11px;border-radius:3px;width:100%}
.panel .helpkeys{margin-top:18px;font-size:10px;color:var(--ink-faint);line-height:1.7}
.panel .actbtn{background:var(--paper);color:var(--accent);border:1px solid var(--accent);padding:6px 10px;border-radius:3px;cursor:pointer;font-family:inherit;font-size:11px}
.panel .actbtn:hover{background:var(--accent);color:var(--paper)}
.panel table{border-collapse:collapse;width:100%;font-size:11px;margin-top:6px}
.panel th,.panel td{padding:4px 6px;border-bottom:1px solid var(--rule-soft);text-align:left}
.panel th{color:var(--ink-faint);font-weight:500;font-size:10px;text-transform:uppercase;letter-spacing:0.08em}
.muted{color:var(--ink-faint)}
</style></head>
<body>
<header>
  <h1>SAMPLE RATING — single</h1>
  <div class="hdrbtns">
    <button id="filtersBtn" title="filter the sample pool (F)">filters <span class="kbd">F</span></button>
    <button id="settingsBtn" title="playback &amp; UX settings (S)">settings <span class="kbd">S</span></button>
    <button id="standingsBtn" title="vote tallies + reward model standings (Tab)">standings <span class="kbd">Tab</span></button>
    <button onclick="location.href='/rate/favorites'" title="view + download your favorites">★ favorites</button>
    <button id="helpBtn" title="keyboard shortcuts (?)">? <span class="kbd">?</span></button>
  </div>
</header>
<main>
  <div class="card" id="card">
    <div class="song" id="song">loading…</div>
    <div class="sub" id="sub"></div>
    <div class="player">
      <button class="playbtn" id="playBtn" title="play / pause (Space)">
        <svg viewBox="0 0 16 16" width="16" height="16"><path class="play-icon" d="M3 2 L13 8 L3 14 Z"/><path class="pause-icon" d="M3 2 H6 V14 H3 Z M10 2 H13 V14 H10 Z" style="display:none"/></svg>
      </button>
      <div class="wsbox"><div id="waveform"></div></div>
      <div class="time" id="time">0:00 / 0:00</div>
    </div>
    <div class="toolbar">
      <button id="loopBtn" title="toggle loop on this sample (L)">⟳ loop <span class="kbd">L</span></button>
      <button id="restartBtn" title="restart from beginning (0)">↺ restart <span class="kbd">0</span></button>
      <button id="speedBtn" title="cycle playback speed (X)">1.00× <span class="kbd">X</span></button>
      <button id="metaBtn" title="show/hide all metadata (M)">▾ details <span class="kbd">M</span></button>
    </div>
    <div class="metaTable" id="metaTable" style="display:none"></div>
  </div>
  <div class="votes">
    <button class="votebtn nav" id="backBtn" title="previous sample (←)">
      <span class="label">← back</span><span class="hint">previous, no vote</span>
    </button>
    <button class="votebtn bad" id="badBtn" title="vote bad (↓)">
      <span class="label">↓ bad</span><span class="hint">don't keep</span>
    </button>
    <button class="votebtn good" id="goodBtn" title="vote good (↑)">
      <span class="label">↑ good</span><span class="hint">keep this one</span>
    </button>
    <button class="votebtn nav" id="skipBtn" title="skip without voting (→)">
      <span class="label">→ skip</span><span class="hint">next, no vote</span>
    </button>
  </div>
  <div class="status" id="status">
    <span id="counts">↑0 · ↓0</span><span class="sep">·</span>
    <span id="filterReadout">no filters</span><span class="sep">·</span>
    <span id="hint" class="muted"></span>
  </div>
</main>
<div class="flash" id="flash"></div>

<!-- panels (slide in from right, one at a time) -->
<div class="panel" id="filtersPanel">
  <h2>filters <button class="closebtn" data-close>×</button></h2>
  <div class="filterRow"><label>stem</label><select id="fStem"></select></div>
  <div class="filterRow"><label>category</label><select id="fCategory"></select></div>
  <div class="filterRow"><label>strategy</label><select id="fStrategy"></select></div>
  <div class="filterRow"><label>song</label><select id="fSong"></select></div>
  <div class="filterRow"><label></label><button class="actbtn" id="clearFiltersBtn">clear all (Shift+F)</button></div>
  <div class="filterRow"><label></label><label style="display:flex;gap:6px;align-items:center"><input type="checkbox" id="excludeVotedCb" checked> hide already-voted</label></div>
  <p class="muted" style="margin-top:14px;font-size:10px">selecting a filter loads a new sample matching it</p>
</div>

<div class="panel" id="settingsPanel">
  <h2>playback / UX <button class="closebtn" data-close>×</button></h2>
  <div id="settingsBody"></div>
</div>

<div class="panel standings" id="standingsPanel">
  <h2>standings <button class="closebtn" data-close>×</button></h2>
  <div id="standingsBody">loading…</div>
</div>

<div class="panel" id="helpPanel">
  <h2>keyboard shortcuts <button class="closebtn" data-close>×</button></h2>
  <table>
    <tr><th>key</th><th>action</th></tr>
    <tr><td><span class="kbd">↑</span> / <span class="kbd">W</span></td><td>vote <b>good</b></td></tr>
    <tr><td><span class="kbd">↓</span> / <span class="kbd">S</span></td><td>vote <b>bad</b></td></tr>
    <tr><td><span class="kbd">→</span> / <span class="kbd">D</span></td><td>skip (no vote)</td></tr>
    <tr><td><span class="kbd">←</span> / <span class="kbd">A</span></td><td>previous sample</td></tr>
    <tr><td><span class="kbd">Space</span></td><td>play / pause</td></tr>
    <tr><td><span class="kbd">L</span></td><td>toggle loop</td></tr>
    <tr><td><span class="kbd">0</span></td><td>restart from beginning</td></tr>
    <tr><td><span class="kbd">X</span></td><td>cycle playback speed</td></tr>
    <tr><td><span class="kbd">M</span></td><td>show/hide details</td></tr>
    <tr><td><span class="kbd">R</span></td><td>re-roll (new sample, no vote)</td></tr>
    <tr><td><span class="kbd">F</span></td><td>filters panel</td></tr>
    <tr><td><span class="kbd">Shift+F</span></td><td>clear filters</td></tr>
    <tr><td><span class="kbd">S</span></td><td>settings panel</td></tr>
    <tr><td><span class="kbd">Tab</span></td><td>standings panel</td></tr>
    <tr><td><span class="kbd">T</span></td><td>train reward model</td></tr>
    <tr><td><span class="kbd">?</span></td><td>this help</td></tr>
    <tr><td><span class="kbd">Esc</span></td><td>close panel</td></tr>
  </table>
</div>

<script type="module">
import WaveSurfer from 'https://unpkg.com/wavesurfer.js@7/dist/wavesurfer.esm.js';

// --- settings (persisted to localStorage) ------------------------------------
const DEFAULTS = {
  loopMode: 'auto',        // off | on | auto
  loopThresholdSec: 1.5,
  autoplay: true,
  volume: 0.9,
  playbackRate: 1.0,
  gapMs: 200,
  autoAdvance: true,
  showDetailsByDefault: false,
  speedCycle: [0.5, 0.75, 1.0, 1.25, 1.5, 2.0],
  filters: {stem:'', category:'', strategy:'', song:''},
  excludeVoted: true,
};
let settings = loadSettings();
function loadSettings(){
  try {
    const raw = localStorage.getItem('rateSettings');
    const parsed = raw ? JSON.parse(raw) : {};
    const merged = Object.assign({}, DEFAULTS, parsed);
    merged.filters = Object.assign({}, DEFAULTS.filters, parsed.filters || {});
    return merged;
  } catch(e){ return Object.assign({}, DEFAULTS); }
}
function saveSettings(){ localStorage.setItem('rateSettings', JSON.stringify(settings)); }

// --- state -------------------------------------------------------------------
let current = null;       // current sample
let history = [];         // stack of past samples (for ← back)
let ws = null;            // wavesurfer instance
let counts = {n_up:0, n_down:0};
let panelOpen = null;     // id of currently open panel
let paneLoopOverride = null;

const playBtn = document.getElementById('playBtn');
const loopBtn = document.getElementById('loopBtn');
const restartBtn = document.getElementById('restartBtn');
const speedBtn = document.getElementById('speedBtn');
const metaBtn = document.getElementById('metaBtn');
const timeEl = document.getElementById('time');
const songEl = document.getElementById('song');
const subEl = document.getElementById('sub');
const metaTable = document.getElementById('metaTable');
const flash = document.getElementById('flash');
const countsEl = document.getElementById('counts');
const filterReadoutEl = document.getElementById('filterReadout');
const hintEl = document.getElementById('hint');

// --- helpers ----------------------------------------------------------------
function fmt(t){ if (!isFinite(t)) return '0:00'; const m = Math.floor(t/60), s = Math.floor(t%60); return m + ':' + String(s).padStart(2,'0'); }
function setPlayBtn(playing){
  playBtn.classList.toggle('playing', playing);
  playBtn.querySelector('.play-icon').style.display = playing ? 'none' : '';
  playBtn.querySelector('.pause-icon').style.display = playing ? '' : 'none';
}
function shouldLoop(sample){
  if (paneLoopOverride !== null) return paneLoopOverride;
  if (settings.loopMode === 'off') return false;
  if (settings.loopMode === 'on') return true;
  return (sample?.features?.dur_sec ?? 0) >= settings.loopThresholdSec;
}
function flashIcon(s, cls){ flash.textContent = s; flash.className = 'flash show ' + (cls||''); setTimeout(()=>flash.classList.remove('show'), 220); }

// --- player -----------------------------------------------------------------
function destroyWs(){ if (ws) { try { ws.destroy(); } catch(e){} ws = null; } }
function buildPlayer(sample){
  destroyWs();
  ws = WaveSurfer.create({
    container: '#waveform',
    url: sample.wav_url,
    waveColor: '#a09c92',
    progressColor: '#7a1b14',
    cursorColor: '#16140f',
    cursorWidth: 1,
    height: 64,
    barWidth: 2,
    barGap: 1,
    barRadius: 1,
    normalize: true,
    autoplay: settings.autoplay,
  });
  ws.on('ready', () => {
    ws.setVolume(settings.volume);
    ws.setPlaybackRate(settings.playbackRate);
    const l = shouldLoop(sample);
    ws.setOptions({ /* no-op; wavesurfer media handles loop via underlying audio */ });
    // wavesurfer v7 uses an underlying <audio>, but it doesn't expose it directly.
    // we manage loop by listening to 'finish' and seeking+playing again.
    timeEl.textContent = '0:00 / ' + fmt(ws.getDuration());
    loopBtn.classList.toggle('on', l);
    if (settings.autoplay) { setPlayBtn(true); }
  });
  ws.on('play', () => setPlayBtn(true));
  ws.on('pause', () => setPlayBtn(false));
  ws.on('finish', () => {
    if (shouldLoop(current)) {
      ws.seekTo(0); ws.play();
    } else {
      setPlayBtn(false);
    }
  });
  ws.on('timeupdate', t => {
    timeEl.textContent = fmt(t) + ' / ' + fmt(ws.getDuration());
  });
}

playBtn.addEventListener('click', () => { if (!ws) return; if (ws.isPlaying()) ws.pause(); else ws.play(); });
loopBtn.addEventListener('click', () => { paneLoopOverride = !(loopBtn.classList.contains('on')); loopBtn.classList.toggle('on', paneLoopOverride); });
restartBtn.addEventListener('click', () => { if (!ws) return; ws.seekTo(0); ws.play(); });
speedBtn.addEventListener('click', cycleSpeed);
metaBtn.addEventListener('click', toggleMeta);

function cycleSpeed(){
  const cycle = settings.speedCycle;
  const i = cycle.indexOf(settings.playbackRate);
  settings.playbackRate = cycle[(i + 1) % cycle.length];
  speedBtn.textContent = settings.playbackRate.toFixed(2) + '× ';
  speedBtn.innerHTML = settings.playbackRate.toFixed(2) + '× <span class="kbd">X</span>';
  saveSettings();
  if (ws) ws.setPlaybackRate(settings.playbackRate);
}
function toggleMeta(){
  const open = metaTable.style.display !== 'none';
  metaTable.style.display = open ? 'none' : 'grid';
  metaBtn.innerHTML = (open ? '▾' : '▴') + ' details <span class="kbd">M</span>';
}

// --- sample loading ---------------------------------------------------------
async function loadNext(saveToHistory = true){
  if (saveToHistory && current) history.push(current);
  const qs = new URLSearchParams();
  for (const [k,v] of Object.entries(settings.filters)) if (v) qs.set(k, v);
  qs.set('exclude_voted', settings.excludeVoted ? '1' : '0');
  const r = await fetch('/api/rate/sample?' + qs.toString());
  const s = await r.json();
  if (!s) {
    songEl.textContent = 'no samples match the current filters (or all rated)';
    subEl.innerHTML = ''; destroyWs(); current = null;
    return;
  }
  current = s;
  renderSample(s);
}

async function loadPrev(){
  if (history.length === 0) { hintEl.textContent = 'no history'; setTimeout(()=>hintEl.textContent='', 1500); return; }
  const s = history.pop();
  current = s;
  renderSample(s);
}

function renderSample(s){
  paneLoopOverride = null;
  songEl.textContent = s.song;
  const cat = s.category ? `<span class="pill cat">${s.category}</span>` : '';
  subEl.innerHTML = `<span class="pill stem">${s.stem}</span><span class="pill">${s.strategy}</span><span class="pill">${s.mode}${s.bars?' '+s.bars+'bar':''}</span>${cat}`;
  renderMeta(s);
  speedBtn.innerHTML = settings.playbackRate.toFixed(2) + '× <span class="kbd">X</span>';
  buildPlayer(s);
}

function renderMeta(s){
  const f = s.features || {};
  const fmtN = v => (v == null || isNaN(v)) ? '—' : (Number.isInteger(v) ? String(v) : Number(v).toFixed(3));
  const rows = [
    ['provenance', [['song', s.song], ['stem', s.stem], ['strategy', s.strategy], ['category', s.category], ['mode', s.mode], ['bars', s.bars ?? '—'], ['file', s.rel_path]]],
    ['timing & dur', [['dur_sec', fmtN(f.dur_sec) + 's']]],
    ['audio stats', [['rms_dbfs', fmtN(f.rms_dbfs) + ' dB'], ['peak_dbfs', fmtN(f.peak_dbfs) + ' dB'], ['attack_db', fmtN(f.attack_db) + ' dB'], ['tail_db', fmtN(f.tail_db) + ' dB'], ['seam_delta_db', fmtN(f.seam_delta_db) + ' dB']]],
    ['quality', [['transient_quality_db', fmtN(f.transient_quality_db) + ' dB'], ['tail_drop_db', fmtN(f.tail_drop_db) + ' dB'], ['onset_align_ms', fmtN(f.onset_align_ms) + ' ms']]],
  ];
  let html = '';
  for (const [grp, kvs] of rows) {
    html += `<h5>${grp}</h5>`;
    for (const [k, v] of kvs) html += `<b>${k}</b><span>${v}</span>`;
  }
  metaTable.innerHTML = html;
  metaTable.style.display = settings.showDetailsByDefault ? 'grid' : 'none';
  metaBtn.innerHTML = (settings.showDetailsByDefault ? '▴' : '▾') + ' details <span class="kbd">M</span>';
}

// --- voting -----------------------------------------------------------------
async function vote(v){
  if (!current) return;
  flashIcon(v === 'up' ? '↑' : '↓', v === 'up' ? 'good' : 'bad');
  const sid = current.id, stem = current.stem, song = current.song;
  await fetch('/api/rate/vote', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({sample_id: sid, vote: v, stem, song})});
  if (v === 'up') counts.n_up++; else counts.n_down++;
  updateCounts();
  if (settings.autoAdvance) setTimeout(() => loadNext(true), settings.gapMs);
}

function updateCounts(){ countsEl.textContent = `↑${counts.n_up} · ↓${counts.n_down}`; }

document.getElementById('goodBtn').addEventListener('click', () => vote('up'));
document.getElementById('badBtn').addEventListener('click', () => vote('down'));
document.getElementById('skipBtn').addEventListener('click', () => { flashIcon('→'); loadNext(true); });
document.getElementById('backBtn').addEventListener('click', () => { flashIcon('←'); loadPrev(); });

// --- panels (one at a time, no scrim) ---------------------------------------
function openPanel(id){
  if (panelOpen === id) { closePanel(); return; }
  closePanel();
  document.getElementById(id).classList.add('show');
  panelOpen = id;
  document.querySelectorAll('.hdrbtns button').forEach(b => b.classList.remove('on'));
  const btnMap = {filtersPanel:'filtersBtn', settingsPanel:'settingsBtn', standingsPanel:'standingsBtn', helpPanel:'helpBtn'};
  const b = document.getElementById(btnMap[id]); if (b) b.classList.add('on');
  if (id === 'standingsPanel') refreshStandings();
  if (id === 'settingsPanel') renderSettings();
}
function closePanel(){
  if (panelOpen) document.getElementById(panelOpen).classList.remove('show');
  panelOpen = null;
  document.querySelectorAll('.hdrbtns button').forEach(b => b.classList.remove('on'));
}
document.getElementById('filtersBtn').addEventListener('click', () => openPanel('filtersPanel'));
document.getElementById('settingsBtn').addEventListener('click', () => openPanel('settingsPanel'));
document.getElementById('standingsBtn').addEventListener('click', () => openPanel('standingsPanel'));
document.getElementById('helpBtn').addEventListener('click', () => openPanel('helpPanel'));
document.querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', closePanel));

// --- filters panel ----------------------------------------------------------
async function loadFilterOptions(){
  const r = await fetch('/api/rate/catalog-meta');
  const d = await r.json();
  const fill = (id, src, fkey) => {
    const sel = document.getElementById(id);
    sel.innerHTML = `<option value="">any</option>` +
      Object.entries(d[src]||{}).map(([k,n]) => `<option value="${k}">${k} (${n})</option>`).join('');
    sel.value = settings.filters[fkey] || '';
    sel.addEventListener('change', () => {
      settings.filters[fkey] = sel.value;
      saveSettings();
      updateFilterReadout();
      loadNext(false);
    });
  };
  fill('fStem', 'stems', 'stem');
  fill('fCategory', 'categories', 'category');
  fill('fStrategy', 'strategies', 'strategy');
  fill('fSong', 'songs', 'song');
  document.getElementById('excludeVotedCb').checked = settings.excludeVoted;
  document.getElementById('excludeVotedCb').addEventListener('change', e => {
    settings.excludeVoted = e.target.checked; saveSettings(); loadNext(false);
  });
  document.getElementById('clearFiltersBtn').addEventListener('click', clearFilters);
  updateFilterReadout();
}
function clearFilters(){
  settings.filters = Object.assign({}, DEFAULTS.filters);
  saveSettings();
  ['fStem','fCategory','fStrategy','fSong'].forEach(id => { const el = document.getElementById(id); if (el) el.value = ''; });
  updateFilterReadout();
  loadNext(false);
}
function updateFilterReadout(){
  const f = settings.filters;
  const parts = [];
  if (f.stem) parts.push(f.stem);
  if (f.category) parts.push(f.category);
  if (f.strategy) parts.push(f.strategy);
  if (f.song) parts.push(f.song.slice(0,18));
  filterReadoutEl.textContent = parts.length ? 'filter: ' + parts.join(' · ') : 'no filters';
}

// --- settings panel ---------------------------------------------------------
function renderSettings(){
  const body = document.getElementById('settingsBody');
  const rows = [
    {k:'loopMode', label:'loop mode', type:'select', opts:['off','auto','on']},
    {k:'loopThresholdSec', label:'auto-loop ≥ (s)', type:'range', min:0, max:5, step:0.1},
    {k:'autoplay', label:'autoplay on load', type:'bool'},
    {k:'volume', label:'volume', type:'range', min:0, max:1, step:0.05},
    {k:'playbackRate', label:'playback rate', type:'range', min:0.5, max:2, step:0.05},
    {k:'gapMs', label:'gap after vote (ms)', type:'range', min:0, max:1500, step:50},
    {k:'autoAdvance', label:'auto-advance', type:'bool'},
    {k:'showDetailsByDefault', label:'details open by default', type:'bool'},
  ];
  let html = '';
  for (const r of rows) {
    const v = settings[r.k];
    let input = '', valStr = '';
    if (r.type === 'range') {
      input = `<input type="range" data-k="${r.k}" min="${r.min}" max="${r.max}" step="${r.step}" value="${v}">`;
      valStr = (typeof v === 'number') ? (Number.isInteger(v) ? v : v.toFixed(2)) : v;
    } else if (r.type === 'bool') {
      input = `<input type="checkbox" data-k="${r.k}" ${v ? 'checked' : ''}>`;
      valStr = v ? 'on' : 'off';
    } else if (r.type === 'select') {
      input = `<select data-k="${r.k}">${r.opts.map(o => `<option value="${o}" ${o===v?'selected':''}>${o}</option>`).join('')}</select>`;
      valStr = v;
    }
    html += `<div class="row"><label>${r.label}</label>${input}<span class="val" id="val_${r.k}">${valStr}</span></div>`;
  }
  html += `<div class="row"><label></label><button class="actbtn" id="resetBtn">reset to defaults</button><span></span></div>`;
  html += `<div class="row"><label></label><button class="actbtn" id="trainBtn">train reward model (T)</button><span></span></div>`;
  body.innerHTML = html;
  body.querySelectorAll('[data-k]').forEach(el => {
    el.addEventListener('input', () => {
      const k = el.dataset.k;
      let v;
      if (el.type === 'checkbox') v = el.checked;
      else if (el.type === 'range') v = parseFloat(el.value);
      else v = el.value;
      settings[k] = v;
      const valSpan = document.getElementById('val_' + k);
      if (valSpan) valSpan.textContent = (typeof v === 'number') ? (Number.isInteger(v) ? v : v.toFixed(2)) : (typeof v === 'boolean' ? (v?'on':'off') : v);
      saveSettings();
      applyLiveSettings();
    });
  });
  document.getElementById('resetBtn').addEventListener('click', () => {
    const keepFilters = settings.filters;
    settings = Object.assign({}, DEFAULTS);
    settings.filters = keepFilters;
    saveSettings();
    renderSettings();
    applyLiveSettings();
  });
  document.getElementById('trainBtn').addEventListener('click', trainModel);
}
function applyLiveSettings(){
  if (ws) { ws.setVolume(settings.volume); ws.setPlaybackRate(settings.playbackRate); }
  speedBtn.innerHTML = settings.playbackRate.toFixed(2) + '× <span class="kbd">X</span>';
  if (current) loopBtn.classList.toggle('on', shouldLoop(current));
}

// --- standings + train ------------------------------------------------------
async function refreshStandings(){
  const [vR, sR] = await Promise.all([fetch('/api/rate/vote-counts'), fetch('/api/rate/standings')]);
  const v = await vR.json();
  const d = await sR.json();
  let html = `<p><b>${v.n_up}</b> up · <b>${v.n_down}</b> down · <span class="muted">${d.n_ratings} BT pair-ratings</span></p>`;
  html += `<h2 style="margin-top:14px">votes by stem</h2><table><tr><th>stem</th><th>up</th><th>down</th></tr>`;
  Object.entries(v.by_stem||{}).forEach(([k,x]) => { html += `<tr><td>${k}</td><td>${x.up||0}</td><td>${x.down||0}</td></tr>`; });
  html += '</table>';
  if (d.per_strategy_bt_mean && Object.keys(d.per_strategy_bt_mean).length) {
    html += '<h2 style="margin-top:14px">BT mean per strategy</h2><table><tr><th>strategy</th><th>mean</th></tr>';
    Object.entries(d.per_strategy_bt_mean).forEach(([k,x]) => { html += `<tr><td>${k}</td><td>${x}</td></tr>`; });
    html += '</table>';
  }
  document.getElementById('standingsBody').innerHTML = html;
}
async function trainModel(){
  hintEl.textContent = 'training…';
  const r = await fetch('/api/rate/train', {method:'POST'});
  const d = await r.json();
  hintEl.textContent = `model: ${d.status} (${d.n_ratings||0} BT ratings)`;
  setTimeout(()=>{hintEl.textContent='';}, 4000);
}

// --- keyboard ---------------------------------------------------------------
document.addEventListener('keydown', e => {
  if (e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT' || e.target.tagName === 'TEXTAREA') return;
  const k = e.key;
  // panel toggles use unshifted lowercase letters; Shift+F clears filters
  if (k === 'Escape') { closePanel(); return; }
  if (k === 'Tab') { e.preventDefault(); openPanel('standingsPanel'); return; }
  if (k === '?') { e.preventDefault(); openPanel('helpPanel'); return; }
  if (k === 'F' && e.shiftKey) { e.preventDefault(); clearFilters(); return; }
  if (k === 'f' || k === 'F') { e.preventDefault(); openPanel('filtersPanel'); return; }
  // arrows + WASD: votes & navigation
  if (k === 'ArrowUp' || k === 'w' || k === 'W') { e.preventDefault(); vote('up'); return; }
  if (k === 'ArrowDown') { e.preventDefault(); vote('down'); return; }
  if (k === 'ArrowRight' || k === 'd' || k === 'D') { e.preventDefault(); flashIcon('→'); loadNext(true); return; }
  if (k === 'ArrowLeft' || k === 'a' || k === 'A') { e.preventDefault(); flashIcon('←'); loadPrev(); return; }
  // 's' is ambiguous: shift+S opens settings panel, plain 's' votes down (matches WASD)
  if (k === 'S') { e.preventDefault(); openPanel('settingsPanel'); return; }
  if (k === 's') { e.preventDefault(); vote('down'); return; }
  // player controls
  if (k === ' ') { e.preventDefault(); if (ws) { if (ws.isPlaying()) ws.pause(); else ws.play(); } return; }
  if (k === 'l' || k === 'L') { e.preventDefault(); loopBtn.click(); return; }
  if (k === '0') { e.preventDefault(); restartBtn.click(); return; }
  if (k === 'x' || k === 'X') { e.preventDefault(); cycleSpeed(); return; }
  if (k === 'm' || k === 'M') { e.preventDefault(); toggleMeta(); return; }
  if (k === 'r' || k === 'R') { e.preventDefault(); loadNext(true); return; }
  if (k === 't' || k === 'T') { e.preventDefault(); trainModel(); return; }
});

// --- boot -------------------------------------------------------------------
loadFilterOptions().then(() => loadNext(false));
fetch('/api/rate/vote-counts').then(r=>r.json()).then(d => { counts.n_up = d.n_up; counts.n_down = d.n_down; updateCounts(); });
</script>
</body></html>"""



def catalog_meta() -> dict:
    """Counts per stem/category/strategy/song — feeds the filter dropdowns in the UI."""
    samples = discover_samples()
    def tally(key):
        out: dict[str, int] = {}
        for s in samples:
            v = s.get(key)
            if v is None:
                continue
            out[str(v)] = out.get(str(v), 0) + 1
        return dict(sorted(out.items(), key=lambda x: -x[1]))
    return {
        "n_total": len(samples),
        "stems": tally("stem"),
        "categories": tally("category"),
        "strategies": tally("strategy"),
        "songs": tally("song"),
    }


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


FAVORITES_HTML = r"""<!doctype html>
<html><head><title>Cipher — Favorites</title>
<meta charset="utf-8">
<style>
:root{
  --paper:#fbfaf7; --paper-2:#f4f2ec; --paper-3:#ebe8e0;
  --ink:#16140f; --ink-soft:#56524a; --ink-faint:#a09c92;
  --rule:#d4d0c4; --rule-soft:#e4e0d4;
  --accent:#7a1b14; --accent-2:#b8431e; --gold:#c89529; --gold-soft:#f4dc92;
  --good:#2d7a3e;
}
*{box-sizing:border-box}
body{font:13px/1.5 'JetBrains Mono', ui-monospace, monospace;background:var(--paper);color:var(--ink);margin:0;padding:0}
header{display:flex;justify-content:space-between;align-items:center;padding:10px 18px;border-bottom:1px solid var(--rule);background:var(--paper);position:sticky;top:0;z-index:5}
h1{margin:0;font-size:13px;letter-spacing:0.12em;text-transform:uppercase;color:var(--accent);font-weight:600}
h1 .count{color:var(--ink-soft);font-weight:400;margin-left:8px;text-transform:none;letter-spacing:0}
.actions{display:flex;gap:8px;align-items:center}
.actions a, .actions button{background:var(--paper);color:var(--ink-soft);border:1px solid var(--rule);padding:6px 12px;border-radius:3px;cursor:pointer;font-family:inherit;font-size:12px;text-decoration:none;display:inline-flex;align-items:center;gap:6px}
.actions a:hover, .actions button:hover{border-color:var(--accent);color:var(--accent)}
.actions .primary{background:var(--accent);color:var(--paper);border-color:var(--accent)}
.actions .primary:hover{background:var(--accent-2);border-color:var(--accent-2);color:var(--paper)}
main{padding:18px;max-width:1100px;margin:0 auto}
.empty{text-align:center;padding:48px;color:var(--ink-faint);font-size:14px}
table{width:100%;border-collapse:collapse;background:var(--paper);border:1px solid var(--rule);border-radius:6px;overflow:hidden}
th, td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--rule-soft);font-size:12px;vertical-align:middle}
th{background:var(--paper-2);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:0.08em;color:var(--ink-soft);cursor:pointer;user-select:none;position:sticky;top:48px;z-index:1}
th.sorted{color:var(--accent)}
td.num{font-variant-numeric:tabular-nums;text-align:right;color:var(--ink-soft)}
tr:hover td{background:var(--paper-2)}
.stem{display:inline-block;padding:2px 7px;border-radius:10px;font-size:10px;font-weight:600;background:var(--paper-2);border:1px solid var(--rule)}
.stem-drums{color:#c33}.stem-bass{color:#06c}.stem-vocals{color:#639}
.stem-guitar{color:#c60}.stem-piano{color:#393}.stem-other{color:#666}
audio{height:28px;vertical-align:middle}
.song{font-size:11px;color:var(--ink-soft);max-width:240px;overflow:hidden;text-overflow:ellipsis;display:inline-block;vertical-align:middle}
.dl{font-size:11px;color:var(--accent);text-decoration:none;padding:4px 8px;border:1px solid var(--rule);border-radius:3px}
.dl:hover{background:var(--accent);color:var(--paper);border-color:var(--accent)}
.filters{display:flex;gap:8px;align-items:center;margin-bottom:12px;flex-wrap:wrap}
.filters label{font-size:11px;color:var(--ink-soft);display:inline-flex;gap:5px;align-items:center}
.filters select, .filters input{background:var(--paper);border:1px solid var(--rule);padding:4px 6px;font-family:inherit;font-size:12px;border-radius:3px}
.score{font-weight:600;color:var(--good)}
.score.neg{color:var(--accent)}
.muted{opacity:.65}
.stemstrip{display:flex;gap:6px;margin-bottom:10px;flex-wrap:wrap}
.stempill{background:var(--paper);border:1px solid var(--rule);padding:5px 11px;border-radius:14px;font-family:inherit;font-size:11px;cursor:pointer;color:var(--ink-soft);text-transform:lowercase;transition:all 0.1s}
.stempill b{font-weight:600;color:var(--ink);margin-left:4px;font-variant-numeric:tabular-nums}
.stempill:hover{border-color:var(--accent);color:var(--accent)}
.stempill.on{background:var(--accent);color:var(--paper);border-color:var(--accent)}
.stempill.on b{color:var(--paper)}
.khint{font-size:10px;color:var(--ink-faint);margin-left:auto}
tbody tr{cursor:pointer}
tbody tr.focused td{background:var(--gold-soft);box-shadow:inset 2px 0 0 var(--gold)}
tbody tr.focused:hover td{background:var(--gold-soft)}
tbody tr td b{color:var(--good)}
tbody tr td i{color:var(--accent);font-style:normal;font-weight:600}
</style></head>
<body>
<header>
  <h1>★ Favorites<span class="count" id="count"></span></h1>
  <div class="actions">
    <a href="/rate">← back to rating</a>
    <a id="dlAll" class="primary" href="/api/rate/favorites.zip">↓ download all (zip)</a>
  </div>
</header>
<main>
  <div class="stemstrip" id="stemstrip"></div>
  <div class="filters">
    <label>stem <select id="f-stem"><option value="">all</option></select></label>
    <label>song <select id="f-song"><option value="">all</option></select></label>
    <label>search <input id="f-q" type="search" placeholder="filename..." style="width:200px"></label>
    <span class="khint">↑/↓ navigate · space play · ↓+shift download · / focus search</span>
  </div>
  <div id="content"></div>
</main>
<script>
let rows = [];
const STATE_KEY = 'cipher.favorites.v1';
const state = Object.assign({sortKey:'bt_score', sortDir:-1, fStem:'', fSong:'', fQ:''},
  JSON.parse(localStorage.getItem(STATE_KEY) || '{}'));
let focusIdx = 0;       // index into the currently-rendered view
let currentAudio = null;

function saveState(){ localStorage.setItem(STATE_KEY, JSON.stringify(state)); }
function fmt(n, d=2){ return (n==null||isNaN(n))?'—':Number(n).toFixed(d); }
function stemSpan(s){ return `<span class="stem stem-${s}">${s}</span>`; }

function currentView(){
  return rows
    .filter(r => (!state.fStem || r.stem===state.fStem)
              && (!state.fSong || r.song===state.fSong)
              && (!state.fQ || (r.rel_path||'').toLowerCase().includes(state.fQ.toLowerCase())))
    .sort((a,b) => {
      const av = a[state.sortKey]; const bv = b[state.sortKey];
      if (av==null && bv==null) return 0;
      if (av==null) return 1;
      if (bv==null) return -1;
      if (typeof av === 'string') return state.sortDir * av.localeCompare(bv);
      return state.sortDir * (av - bv);
    });
}

function renderStemStrip(){
  const tallies = {};
  for (const r of rows) tallies[r.stem] = (tallies[r.stem]||0) + 1;
  const ordered = ['drums','bass','vocals','guitar','piano','other'].filter(s => tallies[s]);
  const strip = document.getElementById('stemstrip');
  strip.innerHTML = ordered.map(s =>
    `<button class="stempill stem-${s}${state.fStem===s?' on':''}" data-stem="${s}">${s} <b>${tallies[s]}</b></button>`
  ).join('') + `<button class="stempill${state.fStem===''?' on':''}" data-stem="">all <b>${rows.length}</b></button>`;
  strip.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
    state.fStem = b.dataset.stem;
    document.getElementById('f-stem').value = state.fStem;
    saveState(); render();
  }));
}

function render(){
  const view = currentView();
  focusIdx = Math.min(focusIdx, Math.max(0, view.length-1));
  document.getElementById('count').textContent =
    ` — ${view.length}${view.length!==rows.length?` / ${rows.length}`:''} samples`;
  renderStemStrip();
  if (!view.length) {
    document.getElementById('content').innerHTML =
      '<div class="empty">No favorites yet. Thumbs-up samples in the rating game and they will show up here.</div>';
    return;
  }
  const hdr = [
    ['bt_score','BT score'], ['stem','stem'], ['n_up','👍'], ['n_win','wins'],
    ['n_down','👎'], ['dur_sec','dur'], ['rel_path','file'], [null,'preview'], [null,'']
  ];
  let html = '<table><thead><tr>';
  for (const [k, label] of hdr) {
    const cls = (k===state.sortKey) ? ' class="sorted"' : '';
    const arrow = (k===state.sortKey) ? (state.sortDir<0?' ↓':' ↑') : '';
    const onclk = k ? ` onclick="setSort('${k}')"` : '';
    html += `<th${cls}${onclk}>${label}${arrow}</th>`;
  }
  html += '</tr></thead><tbody>';
  view.forEach((r, i) => {
    const score = r.bt_score;
    const scoreCls = score==null?'':(score<0?'score neg':'score');
    const dur = r.features ? r.features.dur_sec : null;
    html += `<tr data-i="${i}" data-url="${r.wav_url}" class="${i===focusIdx?'focused':''}">
      <td class="num"><span class="${scoreCls}">${fmt(score, 3)}</span></td>
      <td>${stemSpan(r.stem||'?')}</td>
      <td class="num"><b>${r.n_up||0}</b></td>
      <td class="num">${r.n_win||0}</td>
      <td class="num">${r.n_down?`<i>${r.n_down}</i>`:'<span style="color:var(--ink-faint)">0</span>'}</td>
      <td class="num">${fmt(dur, 2)}s</td>
      <td><div class="song" title="${r.song}">${r.rel_path}</div><div class="song muted">${r.song}</div></td>
      <td><audio controls preload="none" src="${r.wav_url}"></audio></td>
      <td><a class="dl" href="${r.wav_url}" download title="download">↓</a></td>
    </tr>`;
  });
  html += '</tbody></table>';
  document.getElementById('content').innerHTML = html;
  // wire row interactions
  document.querySelectorAll('tbody tr').forEach(tr => {
    tr.addEventListener('click', e => {
      if (e.target.closest('audio') || e.target.closest('a.dl')) return;
      focusIdx = Number(tr.dataset.i);
      playRow(focusIdx);
      updateFocus();
    });
  });
  // exclusive playback: pause everyone else when one starts
  document.querySelectorAll('audio').forEach(a => {
    a.addEventListener('play', () => {
      if (currentAudio && currentAudio !== a) currentAudio.pause();
      currentAudio = a;
    });
  });
}

function updateFocus(){
  document.querySelectorAll('tbody tr').forEach((tr, i) => tr.classList.toggle('focused', i===focusIdx));
  const tr = document.querySelector('tbody tr.focused');
  if (tr) tr.scrollIntoView({block:'nearest', behavior:'smooth'});
}

function playRow(i){
  const tr = document.querySelectorAll('tbody tr')[i];
  if (!tr) return;
  const a = tr.querySelector('audio');
  if (!a) return;
  if (currentAudio && currentAudio !== a) { currentAudio.pause(); }
  a.currentTime = 0;
  a.play().catch(()=>{});
  currentAudio = a;
}

function setSort(k){
  if (state.sortKey === k) state.sortDir = -state.sortDir;
  else { state.sortKey = k; state.sortDir = (['bt_score','n_up','n_win','dur_sec'].includes(k)) ? -1 : 1; }
  saveState(); render();
}

function populateFilters(){
  const stems = [...new Set(rows.map(r=>r.stem).filter(Boolean))].sort();
  const songs = [...new Set(rows.map(r=>r.song).filter(Boolean))].sort();
  const sStem = document.getElementById('f-stem');
  const sSong = document.getElementById('f-song');
  for (const s of stems) sStem.insertAdjacentHTML('beforeend', `<option value="${s}">${s}</option>`);
  for (const s of songs) sSong.insertAdjacentHTML('beforeend', `<option value="${s}">${s}</option>`);
  sStem.value = state.fStem; sSong.value = state.fSong;
  document.getElementById('f-q').value = state.fQ;
  sStem.addEventListener('change', () => { state.fStem = sStem.value; saveState(); render(); });
  sSong.addEventListener('change', () => { state.fSong = sSong.value; saveState(); render(); });
  document.getElementById('f-q').addEventListener('input', e => {
    state.fQ = e.target.value; saveState(); render();
  });
}

document.addEventListener('keydown', e => {
  const t = e.target;
  if (t && t.matches && t.matches('input, select, textarea')) {
    if (e.key === 'Escape') t.blur();
    return;
  }
  if (e.key === '/') { e.preventDefault(); document.getElementById('f-q').focus(); return; }
  if (e.key === 'j' || e.key === 'ArrowDown') {
    e.preventDefault();
    const n = document.querySelectorAll('tbody tr').length;
    if (n) { focusIdx = Math.min(n-1, focusIdx+1); updateFocus(); }
    return;
  }
  if (e.key === 'k' || e.key === 'ArrowUp') {
    e.preventDefault();
    focusIdx = Math.max(0, focusIdx-1); updateFocus();
    return;
  }
  if (e.key === ' ') {
    e.preventDefault();
    if (currentAudio && !currentAudio.paused) { currentAudio.pause(); }
    else { playRow(focusIdx); }
    return;
  }
  if (e.key === 'Enter') { e.preventDefault(); playRow(focusIdx); return; }
  if ((e.key === 'd' || e.key === 'ArrowDown') && e.shiftKey) {
    e.preventDefault();
    const tr = document.querySelectorAll('tbody tr')[focusIdx];
    if (tr) tr.querySelector('a.dl')?.click();
  }
});

fetch('/api/rate/favorites').then(r => r.json()).then(d => {
  rows = d.samples || [];
  populateFilters();
  render();
});
</script>
</body></html>"""
