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

Sample IDs use song, stem, sample kind and a 100ms source-time bucket. A saved
alias map reconnects older path-based IDs after sample rebuilds.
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

from sample_ids import apply_aliases, build_alias_map, legacy_sample_id, stable_sample_id

ROOT = Path(__file__).parent.resolve()
RATE_DIR = ROOT / "analysis" / "_rate"
RATE_DIR.mkdir(parents=True, exist_ok=True)

RATINGS_PATH = RATE_DIR / "ratings.json"
SAMPLES_PATH = RATE_DIR / "samples.json"
BT_PATH = RATE_DIR / "bt_scores.json"
MODEL_PATH = RATE_DIR / "reward_model.npz"
SAMPLE_ID_MAP_PATH = RATE_DIR / "sample_id_map.json"

_lock = threading.Lock()
_cache: dict[str, tuple] = {}


def _stamp(*paths: Path) -> tuple:
    """Change token for a set of files: (mtime_ns, size) or None when missing."""
    out = []
    for p in paths:
        try:
            st = p.stat()
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _cached(key: str, paths: tuple[Path, ...], build):
    """Return build() memoized until any of `paths` changes on disk. Results are shared;
    callers must not mutate them."""
    stamp = (paths, _stamp(*paths))
    hit = _cache.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    value = build()
    _cache[key] = (stamp, value)
    return value


# feature vector used by the reward model — derived from chop manifest entries
FEATURE_KEYS = [
    "dur_sec", "rms_dbfs", "peak_dbfs", "attack_db", "tail_db",
    "seam_delta_db", "transient_quality_db", "tail_drop_db", "onset_align_ms",
]

# Fixed vocabulary of reason tags users can attach to votes — small on purpose so the
# diagnostics aggregation stays readable. Description doubles as the UI tooltip.
REASON_TAGS = {
    "too-short":         "cut off before the sample's natural end",
    "too-long":          "drags past the musical content",
    "cuts-attack":       "starts after the transient — missing the initial hit",
    "cuts-tail":         "ends mid-decay — clipped release",
    "wrong-onset":       "boundary doesn't land on a musical event",
    "starts-mid-decay":  "starts during another note's release",
    "noisy":             "audible artifacts, clicks, or bleed",
    "silent":            "mostly silence, no usable content",
    "boring":            "musically uninteresting — fine but skippable",
    "off-key":           "wrong key for the song / harmonic mismatch",
    "off-tempo":         "doesn't sit on the grid / phase issue",
    "loop-mismatch":     "seams audibly when looped",
    "perfect":           "positive flag — this is what we want more of",
}
DOWN_TAGS = ["too-short","too-long","cuts-attack","cuts-tail","wrong-onset","starts-mid-decay","noisy","silent","boring","off-key","off-tempo","loop-mismatch"]
UP_TAGS   = ["perfect","loop-mismatch"]


# --- sample index discovery ---------------------------------------------------------------------


def _categorize(stem: str, mode: str, bars, dur_sec: float) -> str:
    """Bucket a sample into a category for filtering. First match wins."""
    if stem == "drums" and (mode == "oneshot" or (mode == "?" and dur_sec < 0.6)):
        return "drum-oneshot"
    if stem != "drums" and mode == "oneshot" and dur_sec < 1.0:
        return "pitched-oneshot"
    if stem == "vocals" and mode not in ("grid", "?"):
        return "vocal-phrase"
    if mode == "loop":
        return "loop"
    if bars in (1, 2, 4, 8):
        return f"{bars}-bar"
    return "other"


def discover_samples(force: bool = False, include_raw: bool = False) -> list[dict]:
    """Build a flat catalog from curated outputs and legacy strategy evaluations.

    New analyses keep one small musical strategy in ``samples/``. Older analyses
    keep their strategy experiments under ``eval/``. Raw grid outputs stay out of
    the rating pool unless explicitly requested.
    """
    if not force and SAMPLES_PATH.exists():
        cached = _cached("samples", (SAMPLES_PATH,), lambda: json.loads(SAMPLES_PATH.read_text()))
        if all("|v2|" in sample.get("id", "") for sample in cached):
            return cached

    out: list[dict] = []
    analysis_root = ROOT / "analysis"
    for song_dir in sorted(analysis_root.iterdir()):
        if not song_dir.is_dir() or song_dir.name == "_rate":
            continue
        candidates = []
        primary = song_dir / "samples"
        primary_idx = primary / "index.json"
        primary_strategy = None
        if primary_idx.exists():
            try:
                primary_strategy = json.loads(primary_idx.read_text()).get("strategy")
            except (OSError, json.JSONDecodeError):
                pass
        if primary_strategy or include_raw:
            candidates.append(primary)
        # A curated primary replaces the older A/B strategy set for that song.
        if not primary_strategy and (song_dir / "eval").exists():
            candidates.extend((song_dir / "eval").glob("samples-*"))
        for samples_dir in candidates:
            idx = samples_dir / "index.json"
            if not idx.exists():
                continue
            manifest = json.loads(idx.read_text())
            strategy = (
                samples_dir.name.replace("samples-", "")
                if samples_dir.name.startswith("samples-")
                else manifest.get("strategy") or "raw"
            )
            for s in manifest.get("samples", []):
                sid = stable_sample_id(song_dir.name, s)
                old_id = legacy_sample_id(song_dir.name, strategy, s["file"])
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
                    "legacy_id": old_id,
                    "song": song_dir.name,
                    "strategy": strategy,
                    "stem": stem,
                    "mode": mode,
                    "bars": bars,
                    "category": _categorize(stem, mode, bars, dur_sec),
                    "wav_url": "/" + str(wav_path.relative_to(ROOT)),
                    "rel_path": s["file"],
                    "start_sec": float(s.get("start_sec", 0.0) or 0.0),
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
    aliases, health = build_alias_map(_load_ratings_raw(), out)
    SAMPLE_ID_MAP_PATH.write_text(json.dumps({"version": 2, "health": health, "aliases": aliases}, indent=2))
    return out


def _samples_by_id() -> dict[str, dict]:
    return {s["id"]: s for s in discover_samples()}


# --- rating store --------------------------------------------------------------------------------


RATINGS_BAK_PATH = RATE_DIR / "ratings.json.bak"
RATINGS_JOURNAL_PATH = RATE_DIR / "ratings.journal.jsonl"


def _load_ratings_raw() -> list[dict]:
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


def load_ratings() -> list[dict]:
    """Load ratings and resolve legacy sample IDs through the saved alias map.
    Memoized on file mtimes; the returned list is shared, don't mutate it."""
    return _cached("ratings", (RATINGS_PATH, RATINGS_BAK_PATH, RATINGS_JOURNAL_PATH, SAMPLE_ID_MAP_PATH),
                   _load_ratings_uncached)


def _load_ratings_uncached() -> list[dict]:
    ratings = _load_ratings_raw()
    if not SAMPLE_ID_MAP_PATH.exists():
        return ratings
    try:
        aliases = json.loads(SAMPLE_ID_MAP_PATH.read_text()).get("aliases", {})
    except (OSError, json.JSONDecodeError):
        return ratings
    return apply_aliases(ratings, aliases)


def rating_health() -> dict:
    """Describe how much saved feedback still resolves to the current catalog."""
    discover_samples()
    if not SAMPLE_ID_MAP_PATH.exists():
        return {"referenced": 0, "resolved": 0, "unresolved": 0}
    return json.loads(SAMPLE_ID_MAP_PATH.read_text()).get("health", {})


def _append_entry(entry: dict) -> None:
    """Persist one rating with three layers of safety:
      1. append to the journal (atomic, single line write)
      2. atomic-rename a fresh ratings.json (tmp → final via os.replace)
      3. keep the previous ratings.json as .bak so corruption is recoverable
    Callers must hold _lock."""
    RATE_DIR.mkdir(parents=True, exist_ok=True)
    # read current state BEFORE journaling: if ratings.json is absent, the loader
    # falls back to the journal, and reading after the append would return the new
    # entry too — double-counting the first rating on a fresh/recovered store.
    # Raw, not load_ratings(): persisting aliased entries would rewrite history.
    ratings = _load_ratings_raw()
    # 1) journal — append-only, the source of truth if everything else explodes
    with RATINGS_JOURNAL_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
        f.flush()
        os.fsync(f.fileno())
    # 2) append, atomic-write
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


def save_vote(sample_id: str, vote: str, stem: str | None = None, song: str | None = None,
              reason_tags: list[str] | None = None, note: str = "") -> dict:
    """Single-sample thumbs vote. vote ∈ {'up', 'down'}.
    Optional reason_tags (filtered against REASON_TAGS) + free-text note feed the
    diagnostics aggregation. Unknown tags are silently dropped."""
    if vote not in ("up", "down"):
        raise ValueError(f"bad vote: {vote}")
    tags = [t for t in (reason_tags or []) if t in REASON_TAGS]
    entry = {
        "kind": "single", "sample_id": sample_id, "vote": vote,
        "ts": time.time(), "stem": stem, "song": song,
        "reason_tags": tags, "note": note or "",
    }
    with _lock:
        _append_entry(entry)
    return entry


def save_tweak(sample_id: str, start_offset_ms: float, end_offset_ms: float,
               loop: bool | None = None, stem: str | None = None, song: str | None = None) -> dict:
    """Record a boundary adjustment for a sample. Offsets are deltas in ms from the chop
    manifest's original start/end. Multiple tweaks per sample allowed; load_tweaks() returns
    the latest."""
    entry = {
        "kind": "tweak", "sample_id": sample_id,
        "start_offset_ms": float(start_offset_ms),
        "end_offset_ms": float(end_offset_ms),
        "loop": loop,
        "ts": time.time(), "stem": stem, "song": song,
    }
    with _lock:
        _append_entry(entry)
    return entry


def load_tweaks() -> dict[str, dict]:
    """Most recent tweak per sample_id."""
    out: dict[str, dict] = {}
    for r in load_ratings():
        if r.get("kind") == "tweak" and r.get("sample_id"):
            out[r["sample_id"]] = r
    return out


def tag_counts() -> dict:
    """Aggregate reason-tag counts across rated samples, broken down by
    (strategy, stem, category) — the diagnostic table to hand to an LLM (or read yourself)
    when deciding which chop-strategy knob to turn next."""
    by_id = _samples_by_id()
    by_bucket: dict[str, dict[str, int]] = {}
    totals: dict[str, int] = {}
    for r in load_ratings():
        if r.get("kind") != "single":
            continue
        tags = r.get("reason_tags") or []
        if not tags:
            continue
        s = by_id.get(r.get("sample_id", ""), {})
        bucket = f"{s.get('strategy','?')}/{s.get('stem','?')}/{s.get('category','?')}"
        d = by_bucket.setdefault(bucket, {})
        for t in tags:
            d[t] = d.get(t, 0) + 1
            totals[t] = totals.get(t, 0) + 1
    by_bucket_sorted = dict(sorted(by_bucket.items(), key=lambda kv: -sum(kv[1].values())))
    return {"by_bucket": by_bucket_sorted, "totals": totals}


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
        if v not in ("up", "down"):
            continue
        sid = r.get("sample_id")
        stem = r.get("stem") or "?"
        if v == "up":
            ups[sid] = ups.get(sid, 0) + 1
            n_up += 1
        else:
            downs[sid] = downs.get(sid, 0) + 1
            n_down += 1
        bucket = by_stem.setdefault(stem, {"up": 0, "down": 0})
        bucket[v] = bucket.get(v, 0) + 1
    return {"n_up": n_up, "n_down": n_down, "by_stem": by_stem, "ups": ups, "downs": downs}


def filtered_samples(stem_filter: str | None = None, strategy_filter: str | None = None,
                     song_filter: str | None = None, category_filter: str | None = None,
                     exclude_voted: bool = True) -> list[dict]:
    """Return the current catalog after applying the shared UI filters."""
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
    return samples


def list_samples(limit: int = 100, **filters) -> list[dict]:
    """Return one unique shuffled batch for dense browser views."""
    samples = list(filtered_samples(**filters))
    random.shuffle(samples)
    return samples[:max(1, min(500, limit))]


def pick_sample(stem_filter: str | None = None, strategy_filter: str | None = None,
                song_filter: str | None = None, category_filter: str | None = None,
                exclude_voted: bool = True) -> dict | None:
    """Pick one sample, favouring predicted high scorers when a model exists."""
    samples = filtered_samples(
        stem_filter=stem_filter, strategy_filter=strategy_filter,
        song_filter=song_filter, category_filter=category_filter,
        exclude_voted=exclude_voted,
    )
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
    samples = filtered_samples(stem_filter=stem_filter, strategy_filter=strategy_filter,
                               song_filter=song_filter, category_filter=category_filter,
                               exclude_voted=False)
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
    wins: dict[str, float] = {}
    # per-id opponent list so each MM step is O(contests), not O(ids*contests)
    opp: dict[str, list[str]] = {}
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
        # "neither" contributes to the denominator but no wins
        opp.setdefault(a, []).append(b)
        opp.setdefault(b, []).append(a)

    ids = sorted(opp)
    if not ids:
        return {}
    pi = {i: 1.0 for i in ids}
    for _ in range(n_iter):
        new_pi = {}
        for i in ids:
            num = wins.get(i, 0) + reg  # ridge prior so unrated samples don't blow up
            denom = reg + sum(1.0 / (pi[i] + pi[j]) for j in opp[i])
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
    return _cached("bt", (BT_PATH,), lambda: json.loads(BT_PATH.read_text()))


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


def train_reward(min_ratings: int = 20) -> dict:
    """Fit a reward model from both thumbs votes and pair comparisons."""
    ratings = load_ratings()
    scores = update_bt()
    samples = {s["id"]: s for s in discover_samples()}

    targets: dict[str, list[float]] = {}
    usable_signals = 0
    for rating in ratings:
        if rating.get("kind") != "single":
            continue
        sid = rating.get("sample_id")
        if sid not in samples or rating.get("vote") not in ("up", "down"):
            continue
        targets.setdefault(sid, []).append(1.0 if rating["vote"] == "up" else -1.0)
        usable_signals += 1
    for sid, score in scores.items():
        if sid in samples:
            targets.setdefault(sid, []).append(float(score))
            usable_signals += 1

    if usable_signals < min_ratings:
        return {
            "status": "insufficient_data",
            "n_ratings": len(ratings),
            "n_usable_signals": usable_signals,
            "need": min_ratings,
        }

    X, y, ids = [], [], []
    for sid, values in targets.items():
        X.append(_feat_vec(samples[sid]))
        y.append(float(np.mean(values)))
        ids.append(sid)
    if len(X) < 8:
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
        "n_usable_signals": usable_signals,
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
    def build():
        d = np.load(MODEL_PATH)
        return {"w": d["w"], "mu": d["mu"], "sigma": d["sigma"]}
    return _cached("model", (MODEL_PATH,), build)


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
<html lang="en"><head><title>Cipher — Rate Samples</title>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{
  --paper:#fbfaf7; --paper-2:#f4f2ec; --paper-3:#ebe8e0;
  --ink:#16140f; --ink-soft:#56524a; --ink-faint:#706c63;
  --rule:#d4d0c4; --rule-soft:#e4e0d4;
  --accent:#7a1b14; --accent-2:#b8431e; --gold:#c89529; --gold-soft:#f4dc92;
  --good:#2d7a3e; --bad:#7a1b14;
  /* stem palette — matches analyze.py's stem_colors so the embed harmonizes with the surrounding song report */
  --stem-vocals:#ad3040; --stem-drums:#545b62; --stem-bass:#6132bf;
  --stem-guitar:#8a5200; --stem-piano:#087452; --stem-other:#35649e;
}
*{box-sizing:border-box}
body{font:14px/1.5 'JetBrains Mono', ui-monospace, monospace;background:var(--paper);color:var(--ink);margin:0;padding:0;min-height:100vh}
header{display:flex;justify-content:space-between;align-items:center;padding:10px 18px;border-bottom:1px solid var(--rule);background:var(--paper);position:sticky;top:0;z-index:5;gap:10px;flex-wrap:wrap}
h1{margin:0;font-size:13px;letter-spacing:0.12em;text-transform:uppercase;color:var(--accent);font-weight:600}
h1 a{color:inherit;text-decoration:none}
.hdrbtns{display:flex;gap:6px;flex-wrap:wrap}
.hdrbtns button{background:var(--paper);color:var(--ink-soft);border:1px solid var(--rule);padding:5px 11px;border-radius:3px;cursor:pointer;font-family:inherit;font-size:12px;transition:all 0.1s}
.hdrbtns button:hover{border-color:var(--accent);color:var(--accent)}
.hdrbtns button.on{background:var(--accent);color:var(--paper);border-color:var(--accent)}
.kbd{display:inline-block;padding:1px 5px;background:var(--paper-2);border:1px solid var(--rule);border-radius:3px;color:var(--ink-soft);font-size:10px;margin-left:6px;font-family:inherit}
.hdrbtns button .kbd{margin-left:8px;background:transparent;border-color:transparent;color:var(--ink-faint)}
.hdrbtns button.on .kbd{color:var(--paper)}
.readout{font-size:11px;color:var(--ink-soft);font-variant-numeric:tabular-nums}
.muted{color:var(--ink-faint)}
/* mode tabs */
.modeTabs{display:flex;gap:2px;background:var(--paper-2);border:1px solid var(--rule);border-radius:5px;padding:2px}
.modeTab{background:transparent;color:var(--ink-soft);border:none;padding:4px 12px;border-radius:3px;cursor:pointer;font-family:inherit;font-size:11px;transition:all 0.1s}
.modeTab:hover{color:var(--accent)}
.modeTab.on{background:var(--paper);color:var(--accent);box-shadow:0 1px 2px rgba(0,0,0,0.08)}
.modeTab .kbd{margin-left:6px;background:transparent;border-color:transparent;color:var(--ink-faint);padding:1px 4px}
.modeTab.on .kbd{color:var(--accent);opacity:0.5}
/* embedded mode (iframed inside the per-song report) — hide chrome */
body.embedded header{display:none}
body.embedded .shell,body.embedded #lanesView,body.embedded #tableView,body.embedded #padsView{padding-top:8px}
/* embedded mode: hide kbd hints since arrow/letter keys don't fire (parent page owns scroll) */
body.embedded .kbd{display:none}
body.embedded .padsHint{display:none}
/* hide the kbd-shortcut hints on right-rail action pads in embed (keys are disabled there);
   keep left-rail stem-pad .num spans alone since those are sample counts, not keys */
body.embedded #rightRail .pad .num{display:none}
/* embedded mode: compact the rail headers to save vertical space */
body.embedded .rail{padding:6px}
body.embedded .rail .rail-h{padding:2px 4px 4px 4px;font-size:8px}
body.embedded .pad{padding:5px 8px;font-size:10px}
/* embedded mode: dedupe the per-row song name when a ?song=… filter is active —
   class set by JS based on URL params */
body.embedded.song-scoped .compact-title .song-name{display:none}
body.embedded.song-scoped .compact-title .song-sep{display:none}
/* view containers */
.view{display:none}
.view.on{display:block}
/* pads view: 4x4 grid of triggerable drum oneshots */
#padsView{padding:18px 14px}
.padsWrap{max-width:880px;margin:0 auto}
.padsBar{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:14px;flex-wrap:wrap}
.padsBar .padsTitle{font-size:13px;color:var(--ink-soft);font-weight:600}
.padsBar .padsHint{font-size:11px;color:var(--ink-faint)}
.padsBar button{background:var(--paper);color:var(--accent);border:1px solid var(--accent);padding:6px 12px;border-radius:4px;cursor:pointer;font-family:inherit;font-size:11px}
.padsBar button:hover{background:var(--accent);color:var(--paper)}
.padsStemSel button{background:var(--paper);color:var(--ink-soft);border:1px solid var(--rule);padding:4px 10px;border-radius:14px;cursor:pointer;font-family:inherit;font-size:11px;transition:all 0.1s}
.padsStemSel button:hover{border-color:var(--accent);color:var(--accent);background:var(--paper)}
.padsStemSel button.on{background:var(--accent);color:var(--paper);border-color:var(--accent)}
.padsGrid{display:grid;grid-template-columns:repeat(4, 1fr);gap:10px}
.pad-cell{aspect-ratio:1/1;background:var(--paper);border:1px solid var(--rule);border-radius:6px;padding:8px 10px;display:flex;flex-direction:column;justify-content:space-between;cursor:pointer;user-select:none;position:relative;overflow:hidden;transition:all 0.05s;font-family:inherit}
.pad-cell:hover{border-color:var(--accent)}
.pad-cell.triggered{background:var(--accent);color:var(--paper);border-color:var(--accent);transform:scale(0.97);box-shadow:0 0 24px rgba(122,27,20,0.4)}
.pad-cell.triggered .pad-key,.pad-cell.triggered .pad-name,.pad-cell.triggered .pad-meta{color:var(--paper)}
.pad-cell.empty{background:var(--paper-2);color:var(--ink-faint);cursor:default;border-style:dashed}
.pad-cell .pad-key{font-size:14px;font-weight:700;color:var(--accent);letter-spacing:0.04em}
.pad-cell .pad-name{font-size:10px;color:var(--ink);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;line-height:1.2}
.pad-cell .pad-meta{font-size:9px;color:var(--ink-soft);font-variant-numeric:tabular-nums;display:flex;justify-content:space-between}
.pad-cell .pad-vote{position:absolute;top:4px;right:6px;display:flex;gap:2px;opacity:0;transition:opacity 0.1s}
.pad-cell:hover .pad-vote{opacity:1}
.pad-cell.triggered .pad-vote{opacity:0.9}
.pad-cell .pad-vote button{background:transparent;border:1px solid var(--rule);color:var(--ink-soft);font-size:10px;padding:1px 5px;border-radius:3px;cursor:pointer;font-family:inherit;line-height:1}
.pad-cell .pad-vote .up:hover{border-color:var(--good);color:var(--good);background:rgba(45,122,62,0.1)}
.pad-cell .pad-vote .down:hover{border-color:var(--bad);color:var(--bad);background:rgba(122,27,20,0.1)}
.pad-cell.triggered .pad-vote button{border-color:var(--paper);color:var(--paper)}
.pad-cell.rated-up{box-shadow:inset 0 0 0 2px var(--good)}
.pad-cell.rated-down{opacity:0.5}
/* lanes view: one horizontal strip per stem */
.lane{background:var(--paper);border:1px solid var(--rule);border-radius:8px;padding:10px 12px}
.lane-h{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:8px}
.lane-h .lane-stem{font-weight:600;font-size:13px;color:var(--accent);text-transform:lowercase;letter-spacing:0.04em}
.lane-h .lane-stem.s-vocals{color:var(--stem-vocals)}
.lane-h .lane-stem.s-drums{color:var(--stem-drums)}
.lane-h .lane-stem.s-bass{color:var(--stem-bass)}
.lane-h .lane-stem.s-guitar{color:var(--stem-guitar)}
.lane-h .lane-stem.s-piano{color:var(--stem-piano)}
.lane-h .lane-stem.s-other{color:var(--stem-other)}
body.song-scoped .lc-title{display:none}
body.song-scoped .pad-cell .pad-name{display:none}
/* hide the song column in table view when the whole feed is one song */
body.song-scoped #tableView th[data-sort=song],
body.song-scoped #tableView td.col-song{display:none}
.lane-h .lane-count{font-size:10px;color:var(--ink-faint);font-variant-numeric:tabular-nums}
.lane-strip{display:flex;gap:8px;overflow-x:auto;padding:4px 2px 8px 2px;scrollbar-width:thin}
.lane-strip::-webkit-scrollbar{height:6px}
.lane-strip::-webkit-scrollbar-thumb{background:var(--rule);border-radius:3px}
.lane-card{flex:0 0 auto;width:170px;background:var(--paper-2);border:1px solid var(--rule-soft);border-radius:5px;padding:8px;cursor:pointer;display:flex;flex-direction:column;gap:5px;transition:all 0.1s;position:relative}
.lane-card:hover{border-color:var(--accent);background:#fffefb}
.lane-card.focus{border-color:var(--accent);background:#fffefb;box-shadow:inset 0 0 0 1px var(--accent)}
.lane-card.rated-up{background:linear-gradient(180deg, rgba(45,122,62,0.08), var(--paper-2));border-color:rgba(45,122,62,0.3)}
.lane-card.rated-down{opacity:0.55}
.lane-card .lc-title{font-size:10px;color:var(--ink-soft);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;line-height:1.25}
.lane-card .lc-wave{height:32px;background:var(--paper);border:1px solid var(--rule-soft);border-radius:3px}
.lane-card .lc-meta{font-size:9px;color:var(--ink-faint);display:flex;justify-content:space-between;font-variant-numeric:tabular-nums}
.lane-card .lc-actions{display:flex;gap:3px;justify-content:space-between;align-items:center;margin-top:2px}
.lane-card .lc-actions button{background:var(--paper);border:1px solid var(--rule);border-radius:3px;color:var(--ink-soft);font-size:10px;padding:2px 5px;cursor:pointer;font-family:inherit;line-height:1}
.lane-card .lc-actions button:hover{border-color:var(--accent);color:var(--accent)}
.lane-card .lc-actions .vote-up:hover{border-color:var(--good);color:var(--good)}
.lane-card .lc-actions .vote-down:hover{border-color:var(--bad);color:var(--bad)}
.lane-card .statusChip{position:absolute;top:6px;right:6px;font-size:9px;padding:1px 6px}
/* table rows */
#tableView tbody tr{cursor:pointer;border-bottom:1px solid var(--rule-soft)}
#tableView tbody tr:hover{background:var(--paper-2)}
#tableView tbody tr.focus{background:var(--gold-soft)}
#tableView tbody tr.rated-up{background:linear-gradient(90deg, rgba(45,122,62,0.08), transparent 60%)}
#tableView tbody tr.rated-down{opacity:0.55}
#tableView td{padding:5px 10px}
#tableView th[data-sort].sorted{color:var(--accent)}
#tableView .row-actions button{background:none;border:1px solid var(--rule);border-radius:3px;color:var(--ink-soft);font-size:10px;padding:2px 6px;cursor:pointer;font-family:inherit;margin:0 1px}
#tableView .row-actions button.up:hover{border-color:var(--good);color:var(--good)}
#tableView .row-actions button.down:hover{border-color:var(--bad);color:var(--bad)}
/* 3-column sampler layout: left rail (stem pads) · feed · right rail (action pads) */
.shell{display:grid;grid-template-columns:140px minmax(0, 1fr) 160px;gap:14px;max-width:1100px;margin:0 auto;padding:18px 14px 60vh 14px;align-items:start}
.rail{position:sticky;top:64px;display:flex;flex-direction:column;gap:6px;padding:10px;background:var(--paper);border:1px solid var(--rule);border-radius:8px}
.rail .rail-h{font-size:9px;text-transform:uppercase;letter-spacing:0.1em;color:var(--ink-faint);font-weight:600;padding:4px 4px 6px 4px;border-bottom:1px solid var(--rule-soft);margin-bottom:4px}
.pad{display:flex;align-items:center;justify-content:flex-start;gap:6px;padding:8px 10px;background:var(--paper);color:var(--ink);border:1px solid var(--rule);border-radius:5px;cursor:pointer;font-family:inherit;font-size:11px;text-align:left;transition:all 0.1s}
.pad:hover{border-color:var(--accent);color:var(--accent)}
.pad.on{background:var(--accent);color:var(--paper);border-color:var(--accent)}
.pad .num{font-size:9px;color:var(--ink-soft);font-variant-numeric:tabular-nums;margin-left:auto}
.pad.on .num{color:var(--paper)}
.pad.good:hover{border-color:var(--good);color:var(--good);background:rgba(45,122,62,0.06)}
.pad.bad:hover{border-color:var(--bad);color:var(--bad);background:rgba(122,27,20,0.06)}
.pad-separator{height:1px;background:var(--rule-soft);margin:4px 2px}
.feed{display:flex;flex-direction:column;gap:6px}
/* COMPACT row (default) — sampler row vibe */
.card{background:var(--paper);border:1px solid var(--rule);border-radius:5px;padding:7px 12px;transition:all 0.15s;position:relative;scroll-margin-top:80px;cursor:pointer;display:flex;align-items:center;gap:10px;min-height:34px}
.card:hover{border-color:var(--ink-faint)}
.card .compact-title{flex:1;min-width:0;display:flex;align-items:center;gap:8px;overflow:hidden}
.card .compact-title .song{font-size:12px;color:var(--ink-soft);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;min-width:0}
.card .compact-title .pill{font-size:10px}
.card .expanded{display:none;flex:1;min-width:0}
/* expanded body is the existing card content; flips on .focus */
.card.focus{flex-direction:column;align-items:stretch;cursor:default;border-color:var(--accent);box-shadow:0 4px 20px rgba(122,27,20,0.10),inset 4px 0 0 var(--accent);padding:16px 18px 14px 22px;background:#fffefb;min-height:auto}
.card.focus .compact-title{display:none}
.card.focus .expanded{display:block}
.card.rated-up{background:linear-gradient(90deg, rgba(45,122,62,0.08), transparent 60%);border-color:rgba(45,122,62,0.3)}
.card.rated-down{background:linear-gradient(90deg, rgba(122,27,20,0.06), transparent 60%);opacity:0.65}
.card.rated-skip{opacity:0.55}
.card.focus.rated-up{background:#fdfff9}
.card.focus.rated-down{background:#fffcfb;opacity:1}
.cardHead{display:flex;justify-content:space-between;align-items:flex-start;gap:10px;margin-bottom:8px}
.cardHead .title{flex:1;min-width:0}
.cardHead .song{font-weight:600;font-size:14px;color:var(--ink);line-height:1.3;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.cardHead .sub{font-size:11px;color:var(--ink-soft);display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:3px}
.pill{background:var(--paper-2);border:1px solid var(--rule);padding:1px 7px;border-radius:9px;font-size:10px}
.pill.cat{background:var(--gold-soft);border-color:var(--gold)}
.pill.stem{color:var(--accent);font-weight:600}
/* stem-typed pill colors — match analyze.py stem_colors palette */
.pill.stem.s-vocals{color:var(--stem-vocals)}
.pill.stem.s-drums{color:var(--stem-drums)}
.pill.stem.s-bass{color:var(--stem-bass)}
.pill.stem.s-guitar{color:var(--stem-guitar)}
.pill.stem.s-piano{color:var(--stem-piano)}
.pill.stem.s-other{color:var(--stem-other)}
.pill.stem[class*="s-"]{color:var(--ink)}
.pill.stem::before{content:"●";margin-right:5px;color:currentColor;font-size:7px;vertical-align:1px}
/* left-rail stem pads tint when active */
.stem-pad[data-stem=vocals].on{background:var(--stem-vocals);border-color:var(--stem-vocals)}
.stem-pad[data-stem=drums].on{background:var(--stem-drums);border-color:var(--stem-drums)}
.stem-pad[data-stem=bass].on{background:var(--stem-bass);border-color:var(--stem-bass)}
.stem-pad[data-stem=guitar].on{background:var(--stem-guitar);border-color:var(--stem-guitar)}
.stem-pad[data-stem=piano].on{background:var(--stem-piano);border-color:var(--stem-piano)}
.stem-pad[data-stem=other].on{background:var(--stem-other);border-color:var(--stem-other)}
/* pads-mode stem selector pills tint to match */
.padsStemSel button[data-stem=vocals].on{background:var(--stem-vocals);border-color:var(--stem-vocals)}
.padsStemSel button[data-stem=drums].on{background:var(--stem-drums);border-color:var(--stem-drums)}
.padsStemSel button[data-stem=bass].on{background:var(--stem-bass);border-color:var(--stem-bass)}
.padsStemSel button[data-stem=guitar].on{background:var(--stem-guitar);border-color:var(--stem-guitar)}
.padsStemSel button[data-stem=piano].on{background:var(--stem-piano);border-color:var(--stem-piano)}
.padsStemSel button[data-stem=other].on{background:var(--stem-other);border-color:var(--stem-other)}
.statusChip{font-size:11px;font-weight:600;padding:2px 8px;border-radius:10px;white-space:nowrap}
.statusChip.up{background:var(--good);color:var(--paper)}
.statusChip.down{background:var(--bad);color:var(--paper)}
.statusChip.skip{background:var(--paper-2);color:var(--ink-faint);border:1px solid var(--rule)}
.player{display:flex;align-items:center;gap:12px;margin:8px 0}
.playbtn{width:36px;height:36px;border-radius:50%;background:var(--accent);color:var(--paper);border:none;cursor:pointer;display:flex;align-items:center;justify-content:center;flex-shrink:0;transition:transform 0.1s}
.card.focus .playbtn{width:44px;height:44px}
.playbtn:hover{background:var(--accent-2);transform:scale(1.05)}
.playbtn svg{fill:var(--paper);margin-left:2px}
.playbtn.playing svg{margin-left:0}
.wsbox{flex:1;min-width:0}
.wsbox > div{width:100%}
.timeReadout{font-size:11px;color:var(--ink-soft);min-width:70px;text-align:right;font-variant-numeric:tabular-nums}
.metaInline{font-size:11px;color:var(--ink-soft);display:flex;gap:10px;flex-wrap:wrap;margin-top:2px}
.metaInline b{color:var(--ink);font-weight:500;font-variant-numeric:tabular-nums}
.cardFooter{display:flex;gap:8px;margin-top:10px;align-items:center;flex-wrap:wrap}
.cardFooter button{background:var(--paper);color:var(--ink-soft);border:1px solid var(--rule);padding:5px 12px;border-radius:4px;cursor:pointer;font-family:inherit;font-size:12px;transition:all 0.1s}
.cardFooter button:hover{border-color:var(--accent);color:var(--accent)}
.cardFooter button.good:hover{border-color:var(--good);color:var(--good);background:rgba(45,122,62,0.05)}
.cardFooter button.bad:hover{border-color:var(--bad);color:var(--bad);background:rgba(122,27,20,0.05)}
.cardFooter button.on{background:var(--gold-soft);border-color:var(--gold);color:var(--ink)}
.cardFooter .tweakReadout{font-size:11px;color:var(--accent);margin-left:auto;font-variant-numeric:tabular-nums}
.cardFooter .resetTweakBtn{display:none}
.cardFooter .resetTweakBtn.show{display:inline-block;color:var(--accent);border-color:var(--accent)}
.tagrow{margin-top:10px;padding:10px 12px;background:var(--paper-2);border-radius:6px;border:1px solid var(--rule-soft);display:none;flex-direction:column;gap:8px}
.tagrow.show{display:flex}
.tagrow-head{font-size:11px;color:var(--ink-soft)}
.chips{display:flex;flex-wrap:wrap;gap:5px}
.chip{padding:3px 9px;border-radius:12px;border:1px solid var(--rule);background:var(--paper);color:var(--ink-soft);font-size:11px;cursor:pointer;font-family:inherit;display:inline-flex;gap:4px;align-items:center;transition:all 0.1s}
.chip:hover{border-color:var(--accent);color:var(--accent)}
.chip.on{background:var(--accent);color:var(--paper);border-color:var(--accent)}
.chip.on.up{background:var(--good);border-color:var(--good)}
.chip .num{font-size:9px;opacity:0.55}
.noteInput{padding:4px 8px;border:1px solid var(--rule);border-radius:3px;background:var(--paper);color:var(--ink);font-family:inherit;font-size:12px}
.noteInput:focus{outline:none;border-color:var(--accent)}
.feedFooter{text-align:center;color:var(--ink-faint);font-size:11px;padding:20px 0}
.feedEmpty{text-align:center;color:var(--ink-faint);font-size:13px;padding:48px 0;line-height:2.2}
.feedEmpty code{background:var(--paper-2);border:1px solid var(--rule);border-radius:3px;padding:2px 6px;margin:0 2px}
.feedEmpty button{background:var(--paper);color:var(--ink-soft);border:1px solid var(--rule);border-radius:3px;padding:6px 14px;cursor:pointer;font-family:inherit;font-size:12px}
.feedEmpty button:hover{border-color:var(--accent);color:var(--accent)}
.flash{position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);font-size:120px;color:var(--accent);opacity:0;transition:opacity 0.2s;pointer-events:none;z-index:50;text-shadow:0 4px 16px rgba(0,0,0,0.15)}
.flash.good{color:var(--good)}.flash.bad{color:var(--bad)}
.flash.show{opacity:0.85}
/* slide-in side panels (filters/settings/standings/diagnostics/help) */
.panel{position:fixed;top:0;right:0;bottom:0;width:340px;background:var(--paper);border-left:1px solid var(--rule);box-shadow:-4px 0 16px rgba(0,0,0,0.08);transform:translateX(100%);transition:transform 0.18s ease-out;z-index:20;overflow-y:auto;padding:18px 20px;font-size:12px}
.panel.show{transform:translateX(0)}
.panel.wide{width:520px}
.panel h2{margin:0 0 14px 0;font-size:12px;text-transform:uppercase;letter-spacing:0.12em;color:var(--accent);font-weight:600;display:flex;justify-content:space-between;align-items:center}
.panel h2 .closebtn{background:none;border:none;font-size:18px;color:var(--ink-faint);cursor:pointer;padding:0;line-height:1}
.panel .row{display:grid;grid-template-columns:130px 1fr 44px;gap:8px;align-items:center;margin-bottom:8px}
.panel .row label{color:var(--ink-soft)}
.panel .row .val{color:var(--accent);text-align:right;font-variant-numeric:tabular-nums;font-size:11px}
.panel .row input[type=range]{width:100%}
.panel .row input[type=checkbox]{justify-self:start}
.panel .row select,.panel .filterRow select,.panel .filterRow input{background:var(--paper);color:var(--ink);border:1px solid var(--rule);padding:4px 6px;font-family:inherit;font-size:11px;border-radius:3px;width:100%}
.panel .filterRow{display:grid;grid-template-columns:80px 1fr;gap:8px;align-items:center;margin-bottom:8px}
.panel .actbtn{background:var(--paper);color:var(--accent);border:1px solid var(--accent);padding:6px 10px;border-radius:3px;cursor:pointer;font-family:inherit;font-size:11px}
.panel .actbtn:hover{background:var(--accent);color:var(--paper)}
.panel table{border-collapse:collapse;width:100%;font-size:11px;margin-top:6px}
.panel th,.panel td{padding:4px 6px;border-bottom:1px solid var(--rule-soft);text-align:left}
.panel th{color:var(--ink-faint);font-weight:500;font-size:10px;text-transform:uppercase}
.helpkeys{margin-top:18px;font-size:10px;color:var(--ink-faint);line-height:1.7}
/* tweak region cursor in wavesurfer */
.tweaking [part="region"]{cursor:ew-resize}
@media (max-width:700px){
  header{padding:7px 8px;gap:6px;align-items:center}
  header h1 .h1-label{display:none}
  .readout,.kbd{display:none}
  .modeTabs{order:1;overflow-x:auto;max-width:100%}
  .modeTab{padding:7px 10px}
  .hdrbtns{order:2;width:100%;overflow-x:auto;flex-wrap:nowrap}
  .hdrbtns button{min-height:38px;white-space:nowrap}
  .shell{display:block;padding:8px 8px 120px}
  #leftRail{position:sticky;top:88px;z-index:4;display:flex;flex-direction:row;overflow-x:auto;padding:6px;border-radius:6px;margin-bottom:8px;background:var(--paper)}
  #leftRail .rail-h,#leftRail .pad-separator{display:none}
  #leftRail .pad{flex:0 0 auto;min-height:38px;padding:6px 10px}
  #rightRail{position:fixed;z-index:12;left:0;right:0;top:auto;bottom:0;display:grid;grid-template-columns:repeat(4,1fr);gap:5px;border-radius:0;padding:7px 8px max(7px,env(safe-area-inset-bottom));box-shadow:0 -5px 18px #0002}
  #rightRail .rail-h,#rightRail .pad-separator,#rightRail .pad{display:none}
  #rightRail .pad[data-action="up"],#rightRail .pad[data-action="down"],#rightRail .pad[data-action="prev"],#rightRail .pad[data-action="next"]{display:flex;min-height:44px;justify-content:center}
  .card{padding:10px;min-height:46px}
  .card.focus{padding:13px}
  .cardHead .song{white-space:normal}
  .player{gap:7px}
  .timeReadout{min-width:55px}
  .panel,.panel.wide{width:100%;padding:16px}
  #tableView>div{overflow-x:auto;padding:10px 8px!important}
  #tableBody{min-width:720px}
  .padsGrid{grid-template-columns:repeat(2,1fr);gap:7px}
  #padsView{padding:10px 8px 100px}
  .feedFooter{display:none}
}
</style></head>
<body>
<header>
  <h1><a href="/" title="back to the library">← Cipher</a><span class="h1-label"> · sample rating</span></h1>
  <div class="modeTabs" id="modeTabs">
    <button class="modeTab on" data-mode="feed" title="vertical feed, focused card expanded">feed</button>
    <button class="modeTab" data-mode="lanes" title="horizontal lanes per stem">lanes</button>
    <button class="modeTab" data-mode="table" title="dense sortable table">table</button>
    <button class="modeTab" data-mode="pads" title="Akai-style 4×4 drum pads (drum-oneshots only)">pads</button>
  </div>
  <div class="readout" id="readout"></div>
  <div class="hdrbtns">
    <button id="filtersBtn" title="filter the sample pool (F)">filters <span class="kbd">F</span></button>
    <button id="settingsBtn" title="playback &amp; UX settings (S)">settings <span class="kbd">S</span></button>
    <button id="standingsBtn" title="vote tallies + BT standings (Tab)">standings <span class="kbd">Tab</span></button>
    <button id="diagBtn" title="reason-tag diagnostics (G)">diagnostics <span class="kbd">G</span></button>
    <button id="helpBtn" title="keyboard shortcuts (?)">? <span class="kbd">?</span></button>
  </div>
</header>
<main aria-label="Sample rating">
<div id="feedView" class="view on">
<div class="shell">
  <aside class="rail" id="leftRail" aria-label="Sample filters">
    <div class="rail-h">stem</div>
    <button class="pad stem-pad" data-stem="">all <span class="num"></span></button>
    <button class="pad stem-pad" data-stem="drums">drums <span class="num"></span></button>
    <button class="pad stem-pad" data-stem="bass">bass <span class="num"></span></button>
    <button class="pad stem-pad" data-stem="vocals">vocals <span class="num"></span></button>
    <button class="pad stem-pad" data-stem="guitar">guitar <span class="num"></span></button>
    <button class="pad stem-pad" data-stem="piano">piano <span class="num"></span></button>
    <button class="pad stem-pad" data-stem="other">other <span class="num"></span></button>
    <div class="pad-separator"></div>
    <div class="rail-h">category</div>
    <button class="pad cat-pad" data-cat="">all</button>
    <button class="pad cat-pad" data-cat="drum-oneshot">drum-1shot</button>
    <button class="pad cat-pad" data-cat="pitched-oneshot">pitched-1shot</button>
    <button class="pad cat-pad" data-cat="vocal-phrase">vocal-phrase</button>
    <button class="pad cat-pad" data-cat="1-bar">1-bar</button>
    <button class="pad cat-pad" data-cat="2-bar">2-bar</button>
    <button class="pad cat-pad" data-cat="4-bar">4-bar</button>
    <button class="pad cat-pad" data-cat="8-bar">8-bar</button>
    <button class="pad cat-pad" data-cat="loop">loop</button>
  </aside>

  <div class="feed" id="feed"></div>

  <aside class="rail" id="rightRail" aria-label="Sample actions">
    <div class="rail-h">vote</div>
    <button class="pad good" data-action="up" title="vote good (↑)">↑ good <span class="num">W</span></button>
    <button class="pad bad" data-action="down" title="vote bad (↓)">↓ bad <span class="num">X</span></button>
    <div class="pad-separator"></div>
    <div class="rail-h">navigate</div>
    <button class="pad" data-action="prev" title="prev (←)">← back <span class="num">A</span></button>
    <button class="pad" data-action="next" title="next (→)">→ skip <span class="num">D</span></button>
    <div class="pad-separator"></div>
    <div class="rail-h">player</div>
    <button class="pad" data-action="play" title="play/pause (Space)">▶/⏸ <span class="num">⎵</span></button>
    <button class="pad" data-action="loop" title="loop (L)">⟳ loop <span class="num">L</span></button>
    <button class="pad" data-action="restart" title="restart (0)">↺ start <span class="num">0</span></button>
    <div class="pad-separator"></div>
    <div class="rail-h">edit</div>
    <button class="pad" data-action="tweak" title="tweak handles (E)">✎ tweak <span class="num">E</span></button>
    <button class="pad" data-action="resetTweak" title="reset tweak (⌫)">⟲ reset</button>
  </aside>
</div>
<div class="feedFooter" id="feedFooter">scroll for more · ↑ good · ↓ bad · ← prev · → next · Space play</div>
</div><!-- /#feedView -->

<div id="lanesView" class="view">
  <div id="lanesBody" style="max-width:1200px;margin:0 auto;padding:18px 14px;display:flex;flex-direction:column;gap:18px"></div>
</div>

<div id="padsView" class="view">
  <div class="padsWrap">
    <div class="padsBar">
      <span class="padsTitle" id="padsTitle">DRUM PADS</span>
      <div class="padsStemSel" id="padsStemSel" style="display:flex;gap:4px"></div>
      <span class="padsHint">click or press <span class="kbd">1 2 3 4 / Q W E R / A S D F / Z X C V</span></span>
      <button id="padsReroll" title="reshuffle the 16 pads with new random oneshots">↻ reshuffle</button>
    </div>
    <div class="padsGrid" id="padsGrid"></div>
  </div>
</div>

<div id="tableView" class="view">
  <div style="max-width:1100px;margin:0 auto;padding:18px 14px">
    <table id="tableBody" style="width:100%;border-collapse:collapse;font-size:11px;background:var(--paper);border:1px solid var(--rule);border-radius:6px;overflow:hidden">
      <thead><tr style="background:var(--paper-2)">
        <th style="text-align:left;padding:8px 10px;border-bottom:1px solid var(--rule)">▶</th>
        <th style="text-align:left;padding:8px 10px;border-bottom:1px solid var(--rule);cursor:pointer" data-sort="song">song</th>
        <th style="text-align:left;padding:8px 10px;border-bottom:1px solid var(--rule);cursor:pointer" data-sort="stem">stem</th>
        <th style="text-align:left;padding:8px 10px;border-bottom:1px solid var(--rule);cursor:pointer" data-sort="strategy">strat</th>
        <th style="text-align:left;padding:8px 10px;border-bottom:1px solid var(--rule);cursor:pointer" data-sort="category">cat</th>
        <th style="text-align:right;padding:8px 10px;border-bottom:1px solid var(--rule);cursor:pointer" data-sort="dur_sec">dur</th>
        <th style="text-align:right;padding:8px 10px;border-bottom:1px solid var(--rule);cursor:pointer" data-sort="rms_dbfs">rms</th>
        <th style="text-align:right;padding:8px 10px;border-bottom:1px solid var(--rule);cursor:pointer" data-sort="transient_quality_db">tq</th>
        <th style="text-align:center;padding:8px 10px;border-bottom:1px solid var(--rule)">vote</th>
      </tr></thead>
      <tbody></tbody>
    </table>
    <p class="muted" style="margin-top:12px;font-size:11px;text-align:center">click row to play · click column header to sort · filters apply</p>
  </div>
</div>
<div class="flash" id="flash"></div>

<div class="panel" id="filtersPanel">
  <h2>filters <button class="closebtn" data-close>×</button></h2>
  <div class="filterRow"><label for="fStem">stem</label><select id="fStem" aria-label="Stem"></select></div>
  <div class="filterRow"><label for="fCategory">category</label><select id="fCategory" aria-label="Category"></select></div>
  <div class="filterRow"><label for="fStrategy">strategy</label><select id="fStrategy" aria-label="Strategy"></select></div>
  <div class="filterRow"><label for="fSong">song</label><select id="fSong" aria-label="Song"></select></div>
  <div class="filterRow"><label></label><button class="actbtn" id="clearFiltersBtn">clear all (Shift+F)</button></div>
  <div class="filterRow"><label></label><label style="display:flex;gap:6px;align-items:center"><input type="checkbox" id="excludeVotedCb" checked> hide already-voted</label></div>
  <p class="muted" style="margin-top:14px;font-size:10px">changing a filter reloads the feed from the top</p>
</div>
<div class="panel" id="settingsPanel">
  <h2>playback / UX <button class="closebtn" data-close>×</button></h2>
  <div id="settingsBody"></div>
</div>
<div class="panel wide" id="standingsPanel">
  <h2>standings <button class="closebtn" data-close>×</button></h2>
  <div id="standingsBody">loading…</div>
</div>
<div class="panel wide" id="diagPanel">
  <h2>diagnostics <button class="closebtn" data-close>×</button></h2>
  <div id="diagBody">loading…</div>
</div>
<div class="panel" id="helpPanel">
  <h2>keyboard shortcuts <button class="closebtn" data-close>×</button></h2>
  <table>
    <tr><th>key</th><th>action</th></tr>
    <tr><td><span class="kbd">↑</span> / <span class="kbd">W</span></td><td>vote <b>good</b> (advances)</td></tr>
    <tr><td><span class="kbd">↓</span> / <span class="kbd">X</span></td><td>vote <b>bad</b> (advances)</td></tr>
    <tr><td><span class="kbd">→</span> / <span class="kbd">D</span></td><td>next sample (no vote)</td></tr>
    <tr><td><span class="kbd">←</span> / <span class="kbd">A</span></td><td>previous sample</td></tr>
    <tr><td><span class="kbd">Space</span></td><td>play / pause focused</td></tr>
    <tr><td><span class="kbd">L</span></td><td>toggle loop on focused</td></tr>
    <tr><td><span class="kbd">0</span></td><td>restart focused from start</td></tr>
    <tr><td><span class="kbd">E</span></td><td>toggle tweak handles on focused waveform</td></tr>
    <tr><td><span class="kbd">[</span> / <span class="kbd">]</span></td><td>nudge tweak start −/+ 20ms (Shift = 100ms)</td></tr>
    <tr><td><span class="kbd">{</span> / <span class="kbd">}</span></td><td>nudge tweak end −/+ 20ms</td></tr>
    <tr><td><span class="kbd">⌫</span></td><td>reset tweak</td></tr>
    <tr><td><span class="kbd">1</span>–<span class="kbd">9</span></td><td>toggle reason chip (when tag-row open)</td></tr>
    <tr><td><span class="kbd">Enter</span></td><td>submit vote with selected tags</td></tr>
    <tr><td><span class="kbd">F</span></td><td>filters panel · <span class="kbd">Shift+F</span> clear</td></tr>
    <tr><td><span class="kbd">S</span></td><td>settings · <span class="kbd">G</span> diagnostics · <span class="kbd">Tab</span> standings</td></tr>
    <tr><td><span class="kbd">T</span></td><td>train reward model</td></tr>
    <tr><td><span class="kbd">M</span></td><td>cycle browse mode (feed → lanes → table → pads)</td></tr>
    <tr><td><span class="kbd">Esc</span></td><td>cancel tag row / close panel</td></tr>
  </table>
</div>
</main>

<script type="module">
import WaveSurfer from 'https://unpkg.com/wavesurfer.js@7/dist/wavesurfer.esm.js';
import RegionsPlugin from 'https://unpkg.com/wavesurfer.js@7/dist/plugins/regions.esm.js';

// --- settings (persisted) ---------------------------------------------------
const DEFAULTS = {
  loopMode: 'auto', loopThresholdSec: 1.5,
  autoplay: true, volume: 0.9, playbackRate: 1.0,
  gapMs: 200, autoAdvance: true,
  requireTags: false,        // false: vote immediately; true: pop chip row first
  pageSize: 4,
  filters: {stem:'', category:'', strategy:'', song:''},
  excludeVoted: true,
};
let settings = (() => {
  try {
    const raw = localStorage.getItem('rateSettings');
    const p = raw ? JSON.parse(raw) : {};
    const m = Object.assign({}, DEFAULTS, p);
    m.filters = Object.assign({}, DEFAULTS.filters, p.filters || {});
    return m;
  } catch(e){ return Object.assign({}, DEFAULTS); }
})();
function saveSettings(){ localStorage.setItem('rateSettings', JSON.stringify(settings)); }

// --- state ------------------------------------------------------------------
const feedEl = document.getElementById('feed');
const flash  = document.getElementById('flash');
const readoutEl = document.getElementById('readout');
const cards = [];   // {sample, el, ws, regionsPlugin, region, hydrated, voted, tweak, tweakMode, ratingChip}
let focusIdx = -1;
let counts = {n_up:0, n_down:0};
let loading = false;
let TAGS = {tags:{}, down:[], up:[]};
let pendingVote = null;   // {cardIdx, direction}
fetch('/api/rate/tags').then(r=>r.json()).then(t => TAGS = t);

// --- helpers ----------------------------------------------------------------
function fmt(t){ if (!isFinite(t)) return '0:00'; const m=Math.floor(t/60), s=Math.floor(t%60); return m+':'+String(s).padStart(2,'0'); }
function fmtN(v){ return (v==null||isNaN(v))?'—':(Number.isInteger(v)?String(v):Number(v).toFixed(2)); }
function flashIcon(s, cls){ flash.textContent = s; flash.className='flash show '+(cls||''); setTimeout(()=>flash.classList.remove('show'), 220); }
function updateReadout(){
  const filters = settings.filters;
  const fparts = [];
  if (filters.stem) fparts.push(filters.stem);
  if (filters.category) fparts.push(filters.category);
  if (filters.strategy) fparts.push(filters.strategy);
  if (filters.song) fparts.push(filters.song.slice(0,18));
  readoutEl.textContent = `↑${counts.n_up} · ↓${counts.n_down}` + (fparts.length ? ' · filter: '+fparts.join(' · ') : '');
}
function shouldLoop(sample, override){
  if (override === true || override === false) return override;
  if (settings.loopMode === 'off') return false;
  if (settings.loopMode === 'on') return true;
  return (sample?.features?.dur_sec ?? 0) >= settings.loopThresholdSec;
}

// --- card construction ------------------------------------------------------
function buildCard(sample, idx){
  const el = document.createElement('div');
  el.className = 'card';
  el.dataset.idx = idx;
  el.dataset.sid = sample.id;
  const cat = sample.category ? `<span class="pill cat">${sample.category}</span>` : '';
  const f = sample.features || {};
  el.innerHTML = `
    <div class="compact-title">
      <span class="pill stem s-${sample.stem}">${sample.stem}</span>
      <span class="song" title="${sample.song}"><span class="song-name">${sample.song}</span><span class="song-sep"> · </span><span class="muted">${sample.mode}${sample.bars?' '+sample.bars+'b':''}</span></span>
      ${cat}
      <span class="statusChip" style="display:none"></span>
    </div>
    <div class="expanded">
      <div class="cardHead">
        <div class="title">
          <div class="song" title="${sample.song}">${sample.song}</div>
          <div class="sub">
            <span class="pill stem s-${sample.stem}">${sample.stem}</span>
            <span class="pill">${sample.strategy}</span>
            <span class="pill">${sample.mode}${sample.bars?' '+sample.bars+'bar':''}</span>
            ${cat}
          </div>
        </div>
        <span class="statusChip" style="display:none"></span>
      </div>
      <div class="player">
        <button class="playbtn" title="play/pause (Space)">
          <svg viewBox="0 0 16 16" width="14" height="14"><path class="play-icon" d="M3 2 L13 8 L3 14 Z"/><path class="pause-icon" d="M3 2 H6 V14 H3 Z M10 2 H13 V14 H10 Z" style="display:none"/></svg>
        </button>
        <div class="wsbox"><div class="waveform"></div></div>
        <div class="timeReadout">0:00 / —</div>
      </div>
      <div class="metaInline">
        <span>dur <b>${fmtN(f.dur_sec)}s</b></span>
        <span>rms <b>${fmtN(f.rms_dbfs)}dB</b></span>
        <span>peak <b>${fmtN(f.peak_dbfs)}dB</b></span>
        <span>tq <b>${fmtN(f.transient_quality_db)}dB</b></span>
        <span>align <b>${fmtN(f.onset_align_ms)}ms</b></span>
      </div>
      <div class="cardFooter">
        <span class="tweakReadout"></span>
        <button class="resetTweakBtn" data-act="resetTweak" title="reset tweak (⌫)">⟲ reset</button>
      </div>
      <div class="tagrow">
        <div class="tagrow-head"></div>
        <div class="chips"></div>
        <input class="noteInput" type="text" placeholder="optional note (free text)">
      </div>
    </div>
  `;
  feedEl.appendChild(el);
  const card = {
    sample, el, ws: null, regionsPlugin: null, region: null,
    hydrated: false, voted: false, tweak: {start_ms:0, end_ms:0},
    tweakMode: false, paneLoopOverride: null,
  };
  cards.push(card);
  attachCardHandlers(card);
  observer.observe(el);
  return card;
}

function attachCardHandlers(card){
  const el = card.el;
  el.addEventListener('click', e => {
    if (e.target.closest('button,input')) return;
    setFocus(card, {scrollIntoView: !card.el.classList.contains('focus')});
  });
  const pb = el.querySelector('.playbtn');
  if (pb) pb.addEventListener('click', e => { e.stopPropagation(); ensureHydrated(card); togglePlay(card); setFocus(card); });
  const reset = el.querySelector('[data-act=resetTweak]');
  if (reset) reset.addEventListener('click', e => { e.stopPropagation(); resetTweak(card); });
  const noteInput = el.querySelector('.noteInput');
  if (noteInput) noteInput.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.metaKey && !e.ctrlKey) { e.preventDefault(); submitPendingVote(); }
    else if (e.key === 'Escape') { e.preventDefault(); closeTagRow(card); }
  });
}

// --- right rail action pads (operate on focused card) -----------------------
document.querySelectorAll('#rightRail [data-action]').forEach(btn => {
  btn.addEventListener('click', () => {
    const act = btn.dataset.action;
    const f = focusCard();
    if (act === 'up' || act === 'down') { if (f) vote(f, act); return; }
    if (act === 'prev') { flashIcon('←'); advance(-1); return; }
    if (act === 'next') { flashIcon('→'); advance(1); return; }
    if (!f) return;
    if (act === 'play') { ensureHydrated(f); togglePlay(f); }
    else if (act === 'loop') togglePaneLoop(f);
    else if (act === 'restart') restartCard(f);
    else if (act === 'tweak') toggleTweakMode(f);
    else if (act === 'resetTweak') resetTweak(f);
  });
});

// --- left rail stem + category pads -----------------------------------------
function refreshRailPadActive(){
  document.querySelectorAll('.stem-pad').forEach(b => b.classList.toggle('on', (settings.filters.stem || '') === b.dataset.stem));
  document.querySelectorAll('.cat-pad').forEach(b => b.classList.toggle('on', (settings.filters.category || '') === b.dataset.cat));
}
document.querySelectorAll('.stem-pad').forEach(btn => {
  btn.addEventListener('click', () => {
    settings.filters.stem = btn.dataset.stem;
    saveSettings(); refreshRailPadActive(); updateReadout();
    const sel = document.getElementById('fStem'); if (sel) sel.value = btn.dataset.stem;
    loadMore(true);
  });
});
document.querySelectorAll('.cat-pad').forEach(btn => {
  btn.addEventListener('click', () => {
    settings.filters.category = btn.dataset.cat;
    saveSettings(); refreshRailPadActive(); updateReadout();
    const sel = document.getElementById('fCategory'); if (sel) sel.value = btn.dataset.cat;
    loadMore(true);
  });
});

// --- player lifecycle (lazy, only for focused/near-focused cards) -----------
function ensureHydrated(card){
  if (card.hydrated) return;
  card.hydrated = true;
  const waveEl = card.el.querySelector('.waveform');
  card.regionsPlugin = RegionsPlugin.create();
  // pre-build the <Audio> and pass it via `media:` (same pattern as analyze.py). this gives
  // us a real MediaElement so playback unblocks on user gesture; `url:` was failing silently
  // because the WebAudio decode path needed the page interacted with first.
  const audio = new Audio();
  audio.preload = 'auto';
  audio.src = card.sample.wav_url;
  card.audioEl = audio;
  audio.addEventListener('error', () => console.warn('[audio-error]', card.sample.id, audio.error?.message));
  card.ws = WaveSurfer.create({
    container: waveEl, media: audio,
    waveColor:'#a09c92', progressColor:'#7a1b14', cursorColor:'#16140f', cursorWidth:1,
    height: 56, barWidth: 2, barGap: 1, barRadius: 1, normalize: true,
    plugins: [card.regionsPlugin],
  });
  card.ws.on('error', err => console.warn('[ws-error]', card.sample.id, err));
  card.ws.on('ready', async () => {
    card.ws.setVolume(settings.volume);
    card.ws.setPlaybackRate(settings.playbackRate);
    updateTimeReadout(card, 0);
    // pull any saved tweak for this sample
    try {
      const r = await fetch('/api/rate/tweak?sample_id=' + encodeURIComponent(card.sample.id));
      const t = await r.json();
      if (t && typeof t === 'object') card.tweak = {start_ms: t.start_offset_ms||0, end_ms: t.end_offset_ms||0};
    } catch(e){}
    updateTweakReadout(card); refreshRegion(card);
    if (card === focusCard() && settings.autoplay) play(card);
  });
  card.ws.on('play', () => setPlayingIcon(card, true));
  card.ws.on('pause', () => setPlayingIcon(card, false));
  card.ws.on('finish', () => {
    if (shouldLoop(card.sample, card.paneLoopOverride)) { seekToTweakStart(card); card.ws.play(); }
    else setPlayingIcon(card, false);
  });
  card.ws.on('timeupdate', t => {
    updateTimeReadout(card, t);
    if (tweakActive(card)) {
      const { end } = regionBounds(card);
      if (t >= end) { card.ws.pause(); card.ws.seekTo(regionBounds(card).start / card.ws.getDuration()); if (shouldLoop(card.sample, card.paneLoopOverride)) card.ws.play(); }
    }
  });
}
function destroyPlayer(card){
  if (card.ws) { try { card.ws.destroy(); } catch(e){} }
  card.ws = null; card.regionsPlugin = null; card.region = null; card.hydrated = false;
}
function setPlayingIcon(card, p){
  const btn = card.el.querySelector('.playbtn');
  btn.classList.toggle('playing', p);
  btn.querySelector('.play-icon').style.display = p ? 'none' : '';
  btn.querySelector('.pause-icon').style.display = p ? '' : 'none';
}
function updateTimeReadout(card, t){
  const el = card.el.querySelector('.timeReadout');
  const dur = card.ws ? card.ws.getDuration() : 0;
  el.textContent = fmt(t) + ' / ' + fmt(dur);
}
function play(card){ if (card.ws) { seekToTweakStart(card); card.ws.play().catch(()=>{}); } }
function togglePlay(card){
  if (!card.ws) return;
  if (card.ws.isPlaying()) card.ws.pause();
  else play(card);
}
function pauseAllExcept(skip){
  for (const c of cards) if (c !== skip && c.ws && c.ws.isPlaying()) c.ws.pause();
}

// --- focus management -------------------------------------------------------
function focusCard(){ return focusIdx >= 0 ? cards[focusIdx] : null; }
function setFocus(card, opts = {}){
  if (!card) return;
  const newIdx = cards.indexOf(card);
  if (newIdx === focusIdx) {
    if (opts.scrollIntoView) card.el.scrollIntoView({behavior:'smooth', block:'center'});
    return;
  }
  const prev = focusCard();
  if (prev) prev.el.classList.remove('focus');
  focusIdx = newIdx;
  card.el.classList.add('focus');
  ensureHydrated(card);
  // hydrate neighbors so play has low latency when user moves
  for (const offset of [-1, 1, 2]) {
    const n = cards[newIdx + offset];
    if (n) ensureHydrated(n);
  }
  // unhydrate far-away cards to save memory
  cards.forEach((c, i) => {
    if (Math.abs(i - newIdx) > 5 && c.hydrated) destroyPlayer(c);
  });
  pauseAllExcept(card);
  if (settings.autoplay && card.ws && card.ws.getDuration() > 0) play(card);
  if (opts.scrollIntoView) card.el.scrollIntoView({behavior:'smooth', block:'center'});
}

// IntersectionObserver: focus = the card whose center is closest to viewport center.
// Only updates focus on natural scroll (not when we're programmatically scrolling).
const observer = new IntersectionObserver((entries) => {
  // pick the most-visible card
  let best = null, bestRatio = 0;
  for (const e of entries) {
    if (e.intersectionRatio > bestRatio) { best = e; bestRatio = e.intersectionRatio; }
  }
  if (best && best.isIntersecting && bestRatio > 0.6) {
    const idx = parseInt(best.target.dataset.idx, 10);
    if (idx !== focusIdx && cards[idx]) setFocus(cards[idx]);
  }
}, { threshold: [0.3, 0.6, 0.9], rootMargin: '-20% 0px -40% 0px' });

// --- tweak ------------------------------------------------------------------
function tweakActive(card){ return card.tweak.start_ms !== 0 || card.tweak.end_ms !== 0; }
function updateTweakReadout(card){
  const el = card.el.querySelector('.tweakReadout');
  const btn = card.el.querySelector('[data-act=resetTweak]');
  if (!tweakActive(card)) { el.textContent = ''; btn.classList.remove('show'); }
  else {
    const s = (card.tweak.start_ms >= 0 ? '+' : '') + card.tweak.start_ms.toFixed(0);
    const e = (card.tweak.end_ms   >= 0 ? '+' : '') + card.tweak.end_ms.toFixed(0);
    el.textContent = `start ${s}ms · end ${e}ms`;
    btn.classList.add('show');
  }
}
function regionBounds(card){
  const dur = card.ws ? card.ws.getDuration() : 0;
  const start = Math.max(0, card.tweak.start_ms / 1000);
  const end = Math.min(dur, dur + card.tweak.end_ms / 1000);
  return { start, end: Math.max(start + 0.01, end) };
}
function refreshRegion(card){
  if (!card.ws || !card.regionsPlugin) return;
  if (card.region) { try { card.region.remove(); } catch(e){} card.region = null; }
  if (!(card.tweakMode || tweakActive(card))) return;
  const { start, end } = regionBounds(card);
  card.region = card.regionsPlugin.addRegion({
    start, end, color: 'rgba(122,27,20,0.10)',
    drag: false, resize: card.tweakMode, id: 'tweak',
  });
  card.region.on('update-end', () => {
    const dur = card.ws.getDuration();
    card.tweak.start_ms = +(card.region.start * 1000).toFixed(0);
    card.tweak.end_ms   = +((card.region.end - dur) * 1000).toFixed(0);
    updateTweakReadout(card); persistTweak(card);
  });
}
let saveTweakTimer = null;
function persistTweak(card){
  clearTimeout(saveTweakTimer);
  saveTweakTimer = setTimeout(() => {
    fetch('/api/rate/tweak', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({sample_id: card.sample.id, start_offset_ms: card.tweak.start_ms,
        end_offset_ms: card.tweak.end_ms, stem: card.sample.stem, song: card.sample.song})});
  }, 350);
}
function nudge(card, which, deltaMs){
  if (!card.ws) return;
  if (which === 'start') card.tweak.start_ms = +(card.tweak.start_ms + deltaMs).toFixed(0);
  else                   card.tweak.end_ms   = +(card.tweak.end_ms + deltaMs).toFixed(0);
  const dur = card.ws.getDuration() * 1000;
  card.tweak.start_ms = Math.max(0, Math.min(dur - 50, card.tweak.start_ms));
  card.tweak.end_ms   = Math.max(50 - dur, Math.min(0, card.tweak.end_ms));
  updateTweakReadout(card); refreshRegion(card); persistTweak(card);
}
function resetTweak(card){
  card.tweak = {start_ms: 0, end_ms: 0};
  updateTweakReadout(card); refreshRegion(card);
  fetch('/api/rate/tweak', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({sample_id: card.sample.id, start_offset_ms: 0, end_offset_ms: 0,
      stem: card.sample.stem, song: card.sample.song})});
}
function toggleTweakMode(card){
  card.tweakMode = !card.tweakMode;
  // tweak + loop controls live on the right rail now; reflect state there
  const tb = document.querySelector('#rightRail [data-action=tweak]');
  if (tb) tb.classList.toggle('on', card.tweakMode);
  document.body.classList.toggle('tweaking', card.tweakMode);
  refreshRegion(card);
}
function seekToTweakStart(card){
  if (!card.ws) return;
  const dur = card.ws.getDuration(); if (!dur) return;
  card.ws.seekTo(regionBounds(card).start / dur);
}
function togglePaneLoop(card){
  const cur = card.paneLoopOverride === null ? shouldLoop(card.sample, null) : card.paneLoopOverride;
  card.paneLoopOverride = !cur;
  const lb = document.querySelector('#rightRail [data-action=loop]');
  if (lb) lb.classList.toggle('on', card.paneLoopOverride);
}
function restartCard(card){
  ensureHydrated(card); if (!card.ws) return;
  seekToTweakStart(card); card.ws.play();
}

// --- voting + tag chips -----------------------------------------------------
function openTagRow(card, direction){
  pendingVote = {card, direction};
  const list = direction === 'up' ? TAGS.up : TAGS.down;
  const tagrow = card.el.querySelector('.tagrow');
  tagrow.querySelector('.tagrow-head').innerHTML =
    `tag this <b style="color:${direction==='up'?'var(--good)':'var(--bad)'}">${direction==='up'?'↑ good':'↓ bad'}</b> · 1-9 toggle · Enter submit · Esc skip`;
  const chips = tagrow.querySelector('.chips');
  chips.innerHTML = list.map((t, i) => {
    const desc = (TAGS.tags||{})[t] || '';
    return `<button class="chip ${direction}" data-tag="${t}" title="${desc}"><span class="num">${i+1}</span> ${t}</button>`;
  }).join('');
  chips.querySelectorAll('.chip').forEach(btn => btn.addEventListener('click', e => { e.stopPropagation(); btn.classList.toggle('on'); }));
  tagrow.classList.add('show');
  setTimeout(() => tagrow.querySelector('.noteInput').focus(), 0);
}
function closeTagRow(card){
  card.el.querySelector('.tagrow').classList.remove('show');
  pendingVote = null;
}
function submitPendingVote(){
  if (!pendingVote) return;
  const {card, direction} = pendingVote;
  const tags = Array.from(card.el.querySelectorAll('.chip.on')).map(b => b.dataset.tag);
  const note = card.el.querySelector('.noteInput').value.trim();
  closeTagRow(card);
  finalizeVote(card, direction, tags, note);
}
async function vote(card, direction, opts = {}){
  // pressing up/down also kicks playback on the current focused sample so the user
  // *hears* what they're voting on. Counts as a user gesture so subsequent autoplay
  // (next card after advance) also unblocks.
  ensureHydrated(card);
  if (card.ws && !card.ws.isPlaying()) play(card);
  if (settings.requireTags && !opts.confirmed) { openTagRow(card, direction); return; }
  finalizeVote(card, direction, [], '');
}
async function finalizeVote(card, direction, reason_tags, note){
  if (card.voted) {
    // already voted — overwrite (server just appends a new entry, that's fine)
  }
  flashIcon(direction === 'up' ? '↑' : '↓', direction === 'up' ? 'good' : 'bad');
  await fetch('/api/rate/vote', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({sample_id: card.sample.id, vote: direction, stem: card.sample.stem,
      song: card.sample.song, reason_tags, note})});
  card.voted = direction;
  card.el.classList.remove('rated-up','rated-down','rated-skip');
  card.el.classList.add(direction === 'up' ? 'rated-up' : 'rated-down');
  const chip = card.el.querySelector('.statusChip');
  chip.className = 'statusChip ' + direction;
  chip.style.display = '';
  chip.textContent = direction === 'up' ? '↑ good' : '↓ bad';
  if (direction === 'up') counts.n_up++; else counts.n_down++;
  updateReadout();
  if (settings.autoAdvance) setTimeout(() => advance(1), settings.gapMs);
}

// --- navigation -------------------------------------------------------------
function advance(delta){
  let target = focusIdx + delta;
  if (target < 0) target = 0;
  if (target >= cards.length - 3 && !loading) loadMore();
  if (target >= cards.length) return;
  setFocus(cards[target], {scrollIntoView: true});
}

// --- feed loading -----------------------------------------------------------
async function loadMore(replace = false){
  if (loading) return;
  loading = true;
  const qs = new URLSearchParams();
  for (const [k,v] of Object.entries(settings.filters)) if (v) qs.set(k, v);
  qs.set('exclude_voted', settings.excludeVoted ? '1' : '0');
  // backend returns one at a time; loop pageSize times
  const seen = new Set(cards.map(c => c.sample.id));
  const additions = [];
  for (let i = 0; i < settings.pageSize; i++) {
    const r = await fetch('/api/rate/sample?' + qs.toString() + '&_t=' + Date.now());
    const s = await r.json();
    if (!s) break;
    if (seen.has(s.id)) continue;  // pick_sample is random, dedup
    seen.add(s.id);
    additions.push(s);
  }
  if (replace) {
    cards.forEach(c => destroyPlayer(c));
    cards.length = 0;
    feedEl.innerHTML = '';
    focusIdx = -1;
  }
  for (const s of additions) buildCard(s, cards.length);
  if (focusIdx === -1 && cards.length) setFocus(cards[0]);
  renderFeedEmptyState();
  document.getElementById('feedFooter').textContent = additions.length === 0
    ? 'no more samples match filters (or all voted)'
    : 'scroll for more · ↑ good · ↓ bad · ← prev · → next · Space play';
  loading = false;
}

// visible empty state when filters (often from the URL) match nothing
function renderFeedEmptyState(){
  document.getElementById('feedEmpty')?.remove();
  if (cards.length > 0) return;
  const div = document.createElement('div');
  div.id = 'feedEmpty';
  div.className = 'feedEmpty';
  const active = Object.entries(settings.filters).filter(([,v]) => v);
  div.append('no samples match ');
  if (active.length) {
    for (const [k,v] of active) {
      const code = document.createElement('code');
      code.textContent = k + '=' + v;   // textContent: filter values come from the URL
      div.append(code, ' ');
    }
  } else {
    div.append('the current filters ');
  }
  if (settings.excludeVoted) div.append('(voted samples are hidden — toggle in settings) ');
  div.append(document.createElement('br'));
  const btn = document.createElement('button');
  btn.textContent = 'clear filters';
  btn.addEventListener('click', clearFilters);
  div.append(btn);
  feedEl.appendChild(div);
}

// auto-load when scrolled near the bottom
let scrollIdle = null;
window.addEventListener('scroll', () => {
  clearTimeout(scrollIdle);
  scrollIdle = setTimeout(() => {
    const remaining = document.documentElement.scrollHeight - window.scrollY - window.innerHeight;
    if (remaining < 600 && !loading) loadMore();
  }, 80);
});

// --- panels -----------------------------------------------------------------
let panelOpen = null;
function openPanel(id){
  if (panelOpen === id) { closePanel(); return; }
  closePanel();
  document.getElementById(id).classList.add('show');
  panelOpen = id;
  document.querySelectorAll('.hdrbtns button').forEach(b => b.classList.remove('on'));
  const map = {filtersPanel:'filtersBtn', settingsPanel:'settingsBtn', standingsPanel:'standingsBtn', diagPanel:'diagBtn', helpPanel:'helpBtn'};
  const b = document.getElementById(map[id]); if (b) b.classList.add('on');
  if (id === 'standingsPanel') refreshStandings();
  if (id === 'diagPanel') refreshDiag();
  if (id === 'settingsPanel') renderSettings();
}
function closePanel(){
  if (panelOpen) document.getElementById(panelOpen).classList.remove('show');
  panelOpen = null;
  document.querySelectorAll('.hdrbtns button').forEach(b => b.classList.remove('on'));
}
document.querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', closePanel));
document.getElementById('filtersBtn').addEventListener('click', () => openPanel('filtersPanel'));
document.getElementById('settingsBtn').addEventListener('click', () => openPanel('settingsPanel'));
document.getElementById('standingsBtn').addEventListener('click', () => openPanel('standingsPanel'));
document.getElementById('diagBtn').addEventListener('click', () => openPanel('diagPanel'));
document.getElementById('helpBtn').addEventListener('click', () => openPanel('helpPanel'));

// --- filters ----------------------------------------------------------------
async function loadFilters(){
  const r = await fetch('/api/rate/catalog-meta' + (settings.filters.song ? '?song=' + encodeURIComponent(settings.filters.song) : ''));
  const d = await r.json();
  const fill = (id, src, fk) => {
    const sel = document.getElementById(id);
    sel.innerHTML = `<option value="">any</option>` +
      Object.entries(d[src]||{}).map(([k,n]) => `<option value="${k}">${k} (${n})</option>`).join('');
    sel.value = settings.filters[fk] || '';
    sel.addEventListener('change', () => {
      settings.filters[fk] = sel.value; saveSettings(); updateReadout(); loadMore(true);
    });
  };
  fill('fStem','stems','stem'); fill('fCategory','categories','category');
  fill('fStrategy','strategies','strategy'); fill('fSong','songs','song');
  // populate counts on left-rail pads
  document.querySelectorAll('.stem-pad').forEach(b => {
    const stem = b.dataset.stem;
    const n = stem ? (d.stems||{})[stem] : (d.n_total||0);
    const numEl = b.querySelector('.num'); if (numEl) numEl.textContent = n || '';
  });
  refreshRailPadActive();
  document.getElementById('excludeVotedCb').checked = settings.excludeVoted;
  document.getElementById('excludeVotedCb').addEventListener('change', e => {
    settings.excludeVoted = e.target.checked; saveSettings(); loadMore(true);
  });
  document.getElementById('clearFiltersBtn').addEventListener('click', clearFilters);
}
function clearFilters(){
  settings.filters = Object.assign({}, DEFAULTS.filters);
  saveSettings();
  ['fStem','fCategory','fStrategy','fSong'].forEach(id => { const el = document.getElementById(id); if (el) el.value = ''; });
  updateReadout(); loadMore(true);
}

// --- settings panel ---------------------------------------------------------
function renderSettings(){
  const body = document.getElementById('settingsBody');
  const rows = [
    {k:'loopMode', label:'loop mode', type:'select', opts:['off','auto','on']},
    {k:'loopThresholdSec', label:'auto-loop ≥ (s)', type:'range', min:0, max:5, step:0.1},
    {k:'autoplay', label:'autoplay on focus', type:'bool'},
    {k:'volume', label:'volume', type:'range', min:0, max:1, step:0.05},
    {k:'playbackRate', label:'playback rate', type:'range', min:0.5, max:2, step:0.05},
    {k:'gapMs', label:'gap after vote (ms)', type:'range', min:0, max:1500, step:50},
    {k:'autoAdvance', label:'auto-advance on vote', type:'bool'},
    {k:'requireTags', label:'tag chips before vote', type:'bool'},
    {k:'pageSize', label:'feed page size', type:'range', min:4, max:40, step:1},
  ];
  let html = '';
  for (const r of rows) {
    const v = settings[r.k];
    let input='', valStr='';
    if (r.type === 'range') { input = `<input type="range" aria-label="${r.label}" data-k="${r.k}" min="${r.min}" max="${r.max}" step="${r.step}" value="${v}">`; valStr = (typeof v==='number')?(Number.isInteger(v)?v:v.toFixed(2)):v; }
    else if (r.type === 'bool') { input = `<input type="checkbox" aria-label="${r.label}" data-k="${r.k}" ${v?'checked':''}>`; valStr = v?'on':'off'; }
    else if (r.type === 'select') { input = `<select aria-label="${r.label}" data-k="${r.k}">${r.opts.map(o => `<option value="${o}" ${o===v?'selected':''}>${o}</option>`).join('')}</select>`; valStr = v; }
    html += `<div class="row"><label>${r.label}</label>${input}<span class="val" id="val_${r.k}">${valStr}</span></div>`;
  }
  html += `<div class="row"><label></label><button class="actbtn" id="resetSetBtn">reset to defaults</button><span></span></div>`;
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
      const vs = document.getElementById('val_'+k);
      if (vs) vs.textContent = (typeof v==='number')?(Number.isInteger(v)?v:v.toFixed(2)):(typeof v==='boolean'?(v?'on':'off'):v);
      saveSettings();
      // live-apply where it matters
      for (const c of cards) { if (c.ws) { c.ws.setVolume(settings.volume); c.ws.setPlaybackRate(settings.playbackRate); } }
    });
  });
  document.getElementById('resetSetBtn').addEventListener('click', () => {
    const keepFilters = settings.filters;
    settings = Object.assign({}, DEFAULTS); settings.filters = keepFilters;
    saveSettings(); renderSettings();
  });
  document.getElementById('trainBtn').addEventListener('click', trainModel);
}

// --- standings + diagnostics ------------------------------------------------
async function refreshStandings(){
  const [vR, sR] = await Promise.all([fetch('/api/rate/vote-counts'), fetch('/api/rate/standings')]);
  const v = await vR.json();
  const d = await sR.json();
  let html = `<p><b>${v.n_up}</b> up · <b>${v.n_down}</b> down · <span class="muted">${d.n_ratings||0} BT pair-ratings</span></p>`;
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
async function refreshDiag(){
  const r = await fetch('/api/rate/diagnostics');
  const d = await r.json();
  const totals = d.totals || {};
  const buckets = d.by_bucket || {};
  if (!Object.keys(buckets).length) {
    document.getElementById('diagBody').innerHTML = `<p class="muted">no tag votes yet. enable "tag chips before vote" in settings, then down-vote with tags to populate this.</p>`;
    return;
  }
  const sorted = Object.entries(totals).sort((a,b) => b[1] - a[1]);
  let html = '<h2 style="margin-top:0">totals across all rated samples</h2><table><tr><th>tag</th><th>count</th></tr>';
  for (const [t, n] of sorted) html += `<tr><td>${t}</td><td>${n}</td></tr>`;
  html += '</table><h2 style="margin-top:16px">by strategy / stem / category</h2>';
  html += '<table><tr><th>bucket</th>' + sorted.map(([t]) => `<th title="${t}">${t.slice(0,8)}</th>`).join('') + '<th>sum</th></tr>';
  for (const [bucket, counts] of Object.entries(buckets)) {
    const sum = Object.values(counts).reduce((a,b)=>a+b, 0);
    html += `<tr><td title="${bucket}">${bucket}</td>` + sorted.map(([t]) => `<td>${counts[t]||''}</td>`).join('') + `<td><b>${sum}</b></td></tr>`;
  }
  html += '</table><p class="muted" style="margin-top:14px;font-size:10px">hand this table to your favorite LLM (or read it yourself) — high counts in a bucket point to a chop-strategy knob to turn.</p>';
  document.getElementById('diagBody').innerHTML = html;
}
async function trainModel(){
  const out = document.getElementById('readout');
  const orig = out.textContent;
  out.textContent = 'training…';
  const r = await fetch('/api/rate/train', {method:'POST'});
  const d = await r.json();
  out.textContent = `model: ${d.status} (${d.n_ratings||0} BT ratings)`;
  setTimeout(updateReadout, 4000);
}

// --- keyboard ---------------------------------------------------------------
document.addEventListener('keydown', e => {
  if (e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT' || e.target.tagName === 'TEXTAREA') return;
  // never stomp on browser shortcuts — let Cmd-R / Ctrl-T / Cmd-A / Alt-+ etc. through
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  // embedded mode (inside an iframe on the per-song report): only the pad keys + tag-row
  // chip toggles fire. arrow keys + letter shortcuts pass through so the parent page can
  // scroll naturally and we don't fight the host page's own shortcuts.
  if (document.body.classList.contains('embedded')) {
    if (activeMode === 'pads' && !pendingVote) {
      const idx = PAD_KEYS.indexOf(e.key.toLowerCase());
      if (idx >= 0) { e.preventDefault(); triggerPad(idx); return; }
    }
    if (pendingVote) {
      if (e.key === 'Enter') { e.preventDefault(); submitPendingVote(); return; }
      if (e.key === 'Escape') { e.preventDefault(); closeTagRow(pendingVote.card); return; }
      if (/^[1-9]$/.test(e.key)) {
        e.preventDefault();
        const chips = pendingVote.card.el.querySelectorAll('.chip');
        const c = chips[parseInt(e.key, 10) - 1];
        if (c) c.classList.toggle('on');
        return;
      }
    }
    return;
  }
  const k = e.key;
  // pads mode: pad keys trigger oneshots — gets first shot at every key so it doesn't
  // collide with vote/nav letters when this view is up.
  if (activeMode === 'pads' && !pendingVote) {
    const idx = PAD_KEYS.indexOf(k.toLowerCase());
    if (idx >= 0) { e.preventDefault(); triggerPad(idx); return; }
  }
  // tag-chip row open: numbers toggle, Enter submits, Esc closes
  if (pendingVote) {
    if (k === 'Enter') { e.preventDefault(); submitPendingVote(); return; }
    if (k === 'Escape') { e.preventDefault(); closeTagRow(pendingVote.card); return; }
    if (/^[1-9]$/.test(k)) {
      e.preventDefault();
      const chips = pendingVote.card.el.querySelectorAll('.chip');
      const c = chips[parseInt(k,10)-1];
      if (c) c.classList.toggle('on');
      return;
    }
  }
  if (k === 'Escape') { closePanel(); return; }
  if (k === 'Tab') { e.preventDefault(); openPanel('standingsPanel'); return; }
  if (k === '?') { e.preventDefault(); openPanel('helpPanel'); return; }
  // Shift+F = clear filters; plain f/F = open panel
  if (k === 'F' && e.shiftKey) { e.preventDefault(); clearFilters(); return; }
  if (k === 'f' || k === 'F') { e.preventDefault(); openPanel('filtersPanel'); return; }
  if (k === 's' || k === 'S') {
    // 's' (no shift) votes down on focused card; 'S' (shift) opens settings panel
    if (e.shiftKey) { e.preventDefault(); openPanel('settingsPanel'); return; }
    const f = focusCard(); if (f) { e.preventDefault(); vote(f, 'down'); }
    return;
  }
  if (k === 'g' || k === 'G') { e.preventDefault(); openPanel('diagPanel'); return; }
  const f = focusCard();
  // tweak nudges (on focused card)
  if (f) {
    if (k === '[') { e.preventDefault(); nudge(f, 'start', e.shiftKey ? -100 : -20); return; }
    if (k === ']') { e.preventDefault(); nudge(f, 'start', e.shiftKey ?  100 :  20); return; }
    if (k === '{') { e.preventDefault(); nudge(f, 'end', -20); return; }
    if (k === '}') { e.preventDefault(); nudge(f, 'end',  20); return; }
    if (k === 'Backspace') { e.preventDefault(); resetTweak(f); return; }
    if (k === 'e' || k === 'E') { e.preventDefault(); toggleTweakMode(f); return; }
    if (k === 'l' || k === 'L') { e.preventDefault(); togglePaneLoop(f); return; }
    if (k === '0') { e.preventDefault(); restartCard(f); return; }
    // YouTube-style 1–9 = jump to 10%–90% of the sample. Only useful for samples long
    // enough to actually navigate — oneshots and sub-second clips skip the binding.
    if (/^[1-9]$/.test(k)) {
      const dur = (f.ws && f.ws.getDuration()) || (f.sample.features?.dur_sec || 0);
      const isOneshot = (f.sample.category || '').includes('oneshot');
      if (dur >= 1.5 && !isOneshot) {
        e.preventDefault();
        ensureHydrated(f);
        const frac = parseInt(k, 10) / 10;
        if (f.ws && f.ws.getDuration()) f.ws.seekTo(frac);
        if (f.ws && !f.ws.isPlaying()) f.ws.play();
        return;
      }
    }
  }
  if (k === 'ArrowUp' || k === 'w' || k === 'W') { e.preventDefault(); if (f) vote(f, 'up'); return; }
  if (k === 'ArrowDown' || k === 'x' || k === 'X') { e.preventDefault(); if (f) vote(f, 'down'); return; }
  if (k === 'ArrowRight' || k === 'd' || k === 'D') { e.preventDefault(); flashIcon('→'); advance(1); return; }
  if (k === 'ArrowLeft' || k === 'a' || k === 'A') { e.preventDefault(); flashIcon('←'); advance(-1); return; }
  if (k === ' ') { e.preventDefault(); if (f) { ensureHydrated(f); togglePlay(f); } return; }
  if (k === 'r' || k === 'R') { e.preventDefault(); advance(1); return; }
  if (k === 't' || k === 'T') { e.preventDefault(); trainModel(); return; }
  if (k === 'm' || k === 'M') {
    e.preventDefault();
    const order = ['feed','lanes','table','pads'];
    setMode(order[(order.indexOf(activeMode) + 1) % order.length]);
    return;
  }
});

// --- mode switching (feed | lanes | table) ----------------------------------
// shared state across modes: settings.filters drives all three views; vote counts shared.
const STEM_ORDER = ['drums','bass','vocals','guitar','piano','other'];
let activeMode = 'feed';
let tableSort = {key:'song', dir:1};

// URL param honoring: ?mode=lanes&song=<slug>&category=...&embedded=1
const params = new URLSearchParams(location.search);
if (params.get('embedded') === '1') document.body.classList.add('embedded');
if (params.get('song')) document.body.classList.add('song-scoped');
for (const k of ['stem','category','strategy','song']) {
  const v = params.get(k);
  if (v) settings.filters[k] = v;
}
const initialMode = params.get('mode');
if (initialMode && ['feed','lanes','table','pads'].includes(initialMode)) activeMode = initialMode;

function setMode(mode){
  if (!['feed','lanes','table','pads'].includes(mode)) return;
  activeMode = mode;
  document.querySelectorAll('.modeTab').forEach(b => b.classList.toggle('on', b.dataset.mode === mode));
  document.querySelectorAll('.view').forEach(v => v.classList.toggle('on', v.id === mode + 'View'));
  // pause everything when leaving a mode that has audio
  for (const c of cards) if (c.ws && c.ws.isPlaying()) c.ws.pause();
  for (const p of pads) if (p?.audio && !p.audio.paused) p.audio.pause();
  if (mode === 'lanes') renderLanes();
  else if (mode === 'table') renderTable();
  else if (mode === 'pads') renderPads();
  // reflect in URL without reloading
  const p = new URLSearchParams(location.search);
  p.set('mode', mode); history.replaceState(null, '', '?' + p.toString());
}
document.querySelectorAll('.modeTab').forEach(b => b.addEventListener('click', () => setMode(b.dataset.mode)));

// --- LANES view --------------------------------------------------------------
// One horizontal strip per stem (drums on top, bass, vocals, …). Each strip lazy-fetches
// up to LANE_LIMIT samples for that stem (respecting other active filters). Click any
// card to play (lazy wavesurfer); hover-vote buttons send up/down directly.
const LANE_LIMIT = 24;
const laneCards = {};  // stem -> [ {sample, el, ws, hydrated} ]

async function renderLanes(){
  const body = document.getElementById('lanesBody');
  body.innerHTML = '';
  // honor stem filter — if a single stem is selected, only show that lane
  const stems = settings.filters.stem ? [settings.filters.stem] : STEM_ORDER;
  for (const stem of stems) {
    const lane = document.createElement('div');
    lane.className = 'lane';
    lane.innerHTML = `<div class="lane-h"><span class="lane-stem s-${stem}">${stem}</span><span class="lane-count" id="lane-count-${stem}">…</span></div><div class="lane-strip" id="lane-strip-${stem}"></div>`;
    body.appendChild(lane);
    laneCards[stem] = [];
    populateLane(stem);
  }
}
async function populateLane(stem){
  const strip = document.getElementById('lane-strip-' + stem);
  if (!strip) return;
  strip.innerHTML = '';
  const qs = new URLSearchParams();
  for (const [k,v] of Object.entries(settings.filters)) if (v && k !== 'stem') qs.set(k, v);
  qs.set('stem', stem);
  qs.set('exclude_voted', settings.excludeVoted ? '1' : '0');
  qs.set('limit', LANE_LIMIT);
  const response = await fetch('/api/rate/samples?' + qs.toString());
  const batch = await response.json();
  let added = 0;
  for (const s of batch) {
    buildLaneCard(stem, s);
    added++;
  }
  const cc = document.getElementById('lane-count-' + stem);
  if (cc) cc.textContent = added + (added === LANE_LIMIT ? '+' : '') + ' samples';
}
function buildLaneCard(stem, sample){
  const strip = document.getElementById('lane-strip-' + stem);
  const f = sample.features || {};
  const el = document.createElement('div');
  el.className = 'lane-card';
  el.innerHTML = `
    <div class="lc-title" title="${sample.song}">${sample.song}</div>
    <div class="lc-wave"></div>
    <div class="lc-meta"><span>${sample.category || sample.mode}</span><span>${(f.dur_sec||0).toFixed(1)}s</span></div>
    <div class="lc-actions">
      <button class="vote-down" title="bad">↓</button>
      <button class="lc-play" title="play">▶</button>
      <button class="vote-up" title="good">↑</button>
    </div>
    <span class="statusChip" style="display:none"></span>
  `;
  strip.appendChild(el);
  const lc = {sample, el, ws: null, regionsPlugin: null, region: null, hydrated: false, voted: null, tweak:{start_ms:0,end_ms:0}, tweakMode:false, paneLoopOverride:null};
  laneCards[stem].push(lc);
  el.addEventListener('click', e => { if (e.target.closest('button')) return; hydrateLane(lc); playLane(lc); });
  el.querySelector('.lc-play').addEventListener('click', e => { e.stopPropagation(); hydrateLane(lc); playLane(lc); });
  el.querySelector('.vote-up').addEventListener('click', e => { e.stopPropagation(); laneVote(lc, 'up'); });
  el.querySelector('.vote-down').addEventListener('click', e => { e.stopPropagation(); laneVote(lc, 'down'); });
}
function hydrateLane(lc){
  if (lc.hydrated) return; lc.hydrated = true;
  const waveEl = lc.el.querySelector('.lc-wave');
  lc.regionsPlugin = RegionsPlugin.create();
  const audio = new Audio();
  audio.preload = 'metadata';
  audio.src = lc.sample.wav_url;
  lc.audioEl = audio;
  lc.ws = WaveSurfer.create({
    container: waveEl, media: audio,
    waveColor:'#a09c92', progressColor:'#7a1b14', cursorColor:'#16140f', cursorWidth:1,
    height: 32, barWidth: 1, barGap: 1, barRadius: 1, normalize: true,
    plugins: [lc.regionsPlugin],
  });
  lc.ws.on('ready', () => { lc.ws.setVolume(settings.volume); lc.ws.setPlaybackRate(settings.playbackRate); });
  lc.ws.on('finish', () => { if (shouldLoop(lc.sample, lc.paneLoopOverride)) { lc.ws.seekTo(0); lc.ws.play(); } });
}
function playLane(lc){
  // pause everything else
  for (const k of Object.keys(laneCards)) for (const c of laneCards[k]) if (c !== lc && c.ws && c.ws.isPlaying()) c.ws.pause();
  for (const c of cards) if (c.ws && c.ws.isPlaying()) c.ws.pause();
  document.querySelectorAll('.lane-card.focus').forEach(e => e.classList.remove('focus'));
  lc.el.classList.add('focus');
  if (!lc.ws) return;
  if (lc.ws.isPlaying()) lc.ws.pause();
  else lc.ws.play().catch(()=>{});
}
async function laneVote(lc, direction){
  flashIcon(direction === 'up' ? '↑' : '↓', direction === 'up' ? 'good' : 'bad');
  await fetch('/api/rate/vote', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({sample_id: lc.sample.id, vote: direction, stem: lc.sample.stem, song: lc.sample.song, reason_tags: [], note: ''})});
  lc.voted = direction;
  lc.el.classList.add(direction === 'up' ? 'rated-up' : 'rated-down');
  const chip = lc.el.querySelector('.statusChip');
  chip.className = 'statusChip ' + direction;
  chip.style.display = '';
  chip.textContent = direction === 'up' ? '↑' : '↓';
  if (direction === 'up') counts.n_up++; else counts.n_down++;
  updateReadout();
}

// --- PADS view (Akai-style 4x4 oneshot trigger grid) -------------------------
// Bottom-left to top-right keymap matches classic MPC / FL Studio layouts.
// Stem is switchable: drums (drum-oneshot), bass/guitar/piano/other (pitched-oneshot
// when available; falls back to any oneshot under the stem). Vocals usually doesn't
// have oneshots in the catalog, so it's still listed but may load empty.
const PAD_KEYS = ['1','2','3','4','q','w','e','r','a','s','d','f','z','x','c','v'];
const pads = [];   // 16 entries: {sample, audio, el, voted}
let padsStem = 'drums';   // user-selectable in the pads bar

// Pad stem strategies. drums has true oneshots in the catalog; other stems don't, so we
// take the shortest available bar-phrase as the pad sample and apply a duration cap
// client-side so triggers stay short and percussive-feeling.
const PAD_STEMS = [
  {stem:'drums',  category:'drum-oneshot', label:'drums',  maxDur: 2.0},
  {stem:'bass',   category:'1-bar',        label:'bass',   maxDur: 3.0},
  {stem:'guitar', category:'1-bar',        label:'guitar', maxDur: 3.0},
  {stem:'piano',  category:'1-bar',        label:'piano',  maxDur: 3.0},
  {stem:'other',  category:'1-bar',        label:'other',  maxDur: 3.0},
  {stem:'vocals', category:'vocal-phrase', label:'vocals', maxDur: 2.5},
];

function buildPadsStemSelector(){
  const wrap = document.getElementById('padsStemSel');
  if (!wrap) return;
  wrap.innerHTML = PAD_STEMS.map(s => `<button data-stem="${s.stem}" class="${s.stem===padsStem?'on':''}">${s.label}</button>`).join('');
  wrap.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
    padsStem = b.dataset.stem;
    wrap.querySelectorAll('button').forEach(x => x.classList.toggle('on', x.dataset.stem === padsStem));
    document.getElementById('padsTitle').textContent = 'PADS';
    renderPads();
  }));
  document.getElementById('padsTitle').textContent = 'PADS';
}

async function renderPads(){
  buildPadsStemSelector();
  const grid = document.getElementById('padsGrid');
  grid.innerHTML = '';
  pads.length = 0;
  // build 16 placeholders so the layout shows up immediately
  for (let i = 0; i < 16; i++) {
    const el = document.createElement('div');
    el.className = 'pad-cell empty';
    el.dataset.idx = i;
    el.innerHTML = `<div class="pad-key">${PAD_KEYS[i].toUpperCase()}</div><div class="pad-name muted">loading…</div><div class="pad-meta"><span></span><span></span></div>`;
    grid.appendChild(el);
    pads.push({sample: null, audio: null, el, voted: null});
  }
  const sel = PAD_STEMS.find(x => x.stem === padsStem) || PAD_STEMS[0];
  const qs = new URLSearchParams();
  qs.set('stem', sel.stem);
  if (sel.category) qs.set('category', sel.category);
  if (settings.filters.strategy) qs.set('strategy', settings.filters.strategy);
  if (settings.filters.song) qs.set('song', settings.filters.song);
  qs.set('exclude_voted', settings.excludeVoted ? '1' : '0');
  qs.set('limit', 100);
  const response = await fetch('/api/rate/samples?' + qs.toString());
  const batch = await response.json();
  let filled = 0;
  for (const s of batch) {
    if (filled >= 16) break;
    // duration cap per stem keeps pad triggers feeling percussive
    if ((s.features?.dur_sec || 0) > sel.maxDur) continue;
    bindPad(filled, s);
    filled++;
  }
  if (filled === 0) {
    grid.innerHTML = `<div class="muted" style="grid-column:1/-1;text-align:center;padding:40px">no ${sel.label} oneshots match current filters</div>`;
  }
}

function bindPad(idx, sample){
  const pad = pads[idx];
  pad.sample = sample;
  const audio = new Audio();
  audio.preload = 'auto';
  audio.src = sample.wav_url;
  audio.volume = settings.volume;
  pad.audio = audio;
  const f = sample.features || {};
  pad.el.className = 'pad-cell';
  pad.el.innerHTML = `
    <div class="pad-vote">
      <button class="down" data-act="down" title="vote bad">↓</button>
      <button class="up" data-act="up" title="vote good">↑</button>
    </div>
    <div class="pad-key">${PAD_KEYS[idx].toUpperCase()}</div>
    <div class="pad-name" title="${sample.song}\n${sample.rel_path}">${sample.song.slice(0,18)}</div>
    <div class="pad-meta"><span>${(f.dur_sec||0).toFixed(2)}s</span><span>${(f.rms_dbfs||0).toFixed(0)}dB</span></div>
  `;
  pad.el.addEventListener('click', e => { if (e.target.closest('button')) return; triggerPad(idx); });
  pad.el.querySelectorAll('.pad-vote button').forEach(btn => {
    btn.addEventListener('click', e => { e.stopPropagation(); padVote(idx, btn.dataset.act); });
  });
}

function triggerPad(idx){
  const pad = pads[idx];
  if (!pad || !pad.audio) return;
  // re-trigger from zero — MPC-style
  pad.audio.currentTime = 0;
  pad.audio.play().catch(()=>{});
  pad.el.classList.add('triggered');
  // visual trigger duration ~ sample length but cap so it doesn't sit lit forever
  const ms = Math.min(600, ((pad.sample.features?.dur_sec || 0.3) * 1000));
  clearTimeout(pad._releaseTimer);
  pad._releaseTimer = setTimeout(() => pad.el.classList.remove('triggered'), ms);
}

async function padVote(idx, direction){
  const pad = pads[idx];
  if (!pad || !pad.sample) return;
  flashIcon(direction === 'up' ? '↑' : '↓', direction === 'up' ? 'good' : 'bad');
  await fetch('/api/rate/vote', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({sample_id: pad.sample.id, vote: direction, stem: 'drums', song: pad.sample.song, reason_tags: [], note: ''})});
  pad.voted = direction;
  pad.el.classList.add(direction === 'up' ? 'rated-up' : 'rated-down');
  if (direction === 'up') counts.n_up++; else counts.n_down++;
  updateReadout();
}

document.getElementById('padsReroll').addEventListener('click', () => renderPads());

// --- TABLE view --------------------------------------------------------------
// Dense scannable list — same filter pool as feed, but sortable. Click row to play
// (currently inline play via Audio API to avoid wavesurfer-per-row overhead).
let tableRows = [];     // pulled samples
let tableAudio = null;
let tableFocus = -1;

async function renderTable(){
  const tbody = document.querySelector('#tableBody tbody');
  tbody.innerHTML = '<tr><td colspan="9" style="padding:20px;text-align:center;color:var(--ink-faint)">loading…</td></tr>';
  // pull a big batch using the same filters
  const qs = new URLSearchParams();
  for (const [k,v] of Object.entries(settings.filters)) if (v) qs.set(k, v);
  qs.set('exclude_voted', settings.excludeVoted ? '1' : '0');
  qs.set('limit', 150);
  const response = await fetch('/api/rate/samples?' + qs.toString());
  tableRows = await response.json();
  paintTable();
}
function paintTable(){
  const tbody = document.querySelector('#tableBody tbody');
  // sort
  const k = tableSort.key, dir = tableSort.dir;
  const getter = r => {
    if (['dur_sec','rms_dbfs','transient_quality_db'].includes(k)) return r.features?.[k] ?? -Infinity;
    return r[k] ?? '';
  };
  tableRows.sort((a,b) => {
    const va = getter(a), vb = getter(b);
    if (va < vb) return -dir;
    if (va > vb) return dir;
    return 0;
  });
  document.querySelectorAll('#tableView th[data-sort]').forEach(th => th.classList.toggle('sorted', th.dataset.sort === k));
  if (!tableRows.length) {
    tbody.innerHTML = '<tr><td colspan="9" style="padding:20px;text-align:center;color:var(--ink-faint)">no samples match current filters</td></tr>';
    return;
  }
  tbody.innerHTML = tableRows.map((s, i) => {
    const f = s.features || {};
    return `<tr data-i="${i}">
      <td><button class="row-play" title="play">▶</button></td>
      <td class="col-song" style="max-width:280px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${s.song}">${s.song}</td>
      <td><span class="pill stem s-${s.stem}">${s.stem}</span></td>
      <td>${s.strategy}</td>
      <td>${s.category || ''}</td>
      <td style="text-align:right">${(f.dur_sec||0).toFixed(2)}s</td>
      <td style="text-align:right">${(f.rms_dbfs||0).toFixed(1)}</td>
      <td style="text-align:right">${(f.transient_quality_db||0).toFixed(1)}</td>
      <td style="text-align:center" class="row-actions"><button class="down" data-act="down">↓</button><button class="up" data-act="up">↑</button></td>
    </tr>`;
  }).join('');
  tbody.querySelectorAll('tr').forEach(tr => {
    const i = parseInt(tr.dataset.i, 10);
    tr.addEventListener('click', e => { if (e.target.closest('button')) return; playTableRow(i); });
    tr.querySelector('.row-play').addEventListener('click', e => { e.stopPropagation(); playTableRow(i); });
    tr.querySelectorAll('.row-actions button').forEach(btn => {
      btn.addEventListener('click', e => { e.stopPropagation(); tableVote(i, btn.dataset.act); });
    });
  });
}
function playTableRow(i){
  const s = tableRows[i]; if (!s) return;
  if (tableAudio) tableAudio.pause();
  tableAudio = new Audio(s.wav_url);
  tableAudio.volume = settings.volume;
  tableAudio.playbackRate = settings.playbackRate;
  tableAudio.play().catch(()=>{});
  document.querySelectorAll('#tableView tr.focus').forEach(t => t.classList.remove('focus'));
  const tr = document.querySelector('#tableView tr[data-i="' + i + '"]');
  if (tr) tr.classList.add('focus');
  tableFocus = i;
}
async function tableVote(i, direction){
  const s = tableRows[i]; if (!s) return;
  flashIcon(direction === 'up' ? '↑' : '↓', direction === 'up' ? 'good' : 'bad');
  await fetch('/api/rate/vote', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({sample_id: s.id, vote: direction, stem: s.stem, song: s.song, reason_tags: [], note: ''})});
  const tr = document.querySelector('#tableView tr[data-i="' + i + '"]');
  if (tr) tr.classList.add(direction === 'up' ? 'rated-up' : 'rated-down');
  if (direction === 'up') counts.n_up++; else counts.n_down++;
  updateReadout();
}
document.querySelectorAll('#tableView th[data-sort]').forEach(th => {
  th.addEventListener('click', () => {
    const k = th.dataset.sort;
    if (tableSort.key === k) tableSort.dir = -tableSort.dir;
    else { tableSort.key = k; tableSort.dir = 1; }
    paintTable();
  });
});

// When filters change, reload the active mode (feed already auto-reloads, just add lanes+table)
const origLoadMore = loadMore;
loadMore = async function(replace){
  if (activeMode === 'feed') return origLoadMore(replace);
  if (activeMode === 'lanes') return renderLanes();
  if (activeMode === 'table') return renderTable();
  if (activeMode === 'pads')  return renderPads();
};

// mode-switch keys: 1/2/3 jump between Feed/Lanes/Table when NOT in tag-row or hold sample focus
// (existing 1-9 chip toggles only fire when pendingVote is set; 1-9 YouTube seek only when focusCard exists and dur>=1.5 etc.)
// We slot the mode-tab keys into the always-on input handler.

// --- boot -------------------------------------------------------------------
updateReadout();
fetch('/api/rate/vote-counts').then(r=>r.json()).then(d => { counts.n_up=d.n_up; counts.n_down=d.n_down; updateReadout(); });
loadFilters().then(() => {
  // sync tab UI to the URL-derived activeMode then trigger the right loader
  document.querySelectorAll('.modeTab').forEach(b => b.classList.toggle('on', b.dataset.mode === activeMode));
  document.querySelectorAll('.view').forEach(v => v.classList.toggle('on', v.id === activeMode + 'View'));
  if (activeMode === 'feed') origLoadMore(false);
  else if (activeMode === 'lanes') renderLanes();
  else if (activeMode === 'table') renderTable();
  else if (activeMode === 'pads')  renderPads();
});
</script>
</body></html>"""



def catalog_meta(song: str | None = None) -> dict:
    """Counts per stem/category/strategy/song — feeds the filter dropdowns in the UI.
    With `song`, everything but the song list counts only that song's samples."""
    all_samples = discover_samples()
    samples = [s for s in all_samples if s.get("song") == song] if song else all_samples
    def tally(key, rows=samples):
        out: dict[str, int] = {}
        for s in rows:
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
        "songs": tally("song", all_samples),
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
<html lang="en"><head><title>Cipher — Favorites</title>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{
  --paper:#fbfaf7; --paper-2:#f4f2ec; --paper-3:#ebe8e0;
  --ink:#16140f; --ink-soft:#56524a; --ink-faint:#706c63;
  --rule:#d4d0c4; --rule-soft:#e4e0d4;
  --accent:#7a1b14; --accent-2:#b8431e; --gold:#c89529; --gold-soft:#f4dc92;
  --good:#1f6b33;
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
.stem-guitar{color:#8a5200}.stem-piano{color:#087452}.stem-other{color:#4f5963}
audio{height:28px;vertical-align:middle}
.preview{min-width:40px;min-height:36px;border:1px solid var(--rule);border-radius:999px;background:var(--paper);color:var(--accent);cursor:pointer}
#fav-playerbar{position:fixed;left:10px;right:10px;bottom:10px;z-index:8;display:flex;align-items:center;gap:10px;padding:8px 12px;background:var(--ink);color:var(--paper);border-radius:7px;box-shadow:0 4px 18px #0004}
#fav-playerbar audio{width:min(520px,70vw)}
#fav-now{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.song{font-size:11px;color:var(--ink-soft);max-width:240px;overflow:hidden;text-overflow:ellipsis;display:inline-block;vertical-align:middle}
.dl{font-size:11px;color:var(--accent);text-decoration:none;padding:4px 8px;border:1px solid var(--rule);border-radius:3px}
.dl:hover{background:var(--accent);color:var(--paper);border-color:var(--accent)}
.filters{display:flex;gap:8px;align-items:center;margin-bottom:12px;flex-wrap:wrap}
.filters label{font-size:11px;color:var(--ink-soft);display:inline-flex;gap:5px;align-items:center}
.filters select, .filters input{background:var(--paper);border:1px solid var(--rule);padding:4px 6px;font-family:inherit;font-size:12px;border-radius:3px}
.score{font-weight:600;color:var(--good)}
.score.neg{color:var(--accent)}
.muted{color:var(--ink-soft)}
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
#content{max-width:100%;overflow-x:auto}
@media (max-width:700px){
  header{padding:10px;align-items:flex-start;gap:8px;flex-wrap:wrap}
  .actions{width:100%;overflow-x:auto}
  .actions a{white-space:nowrap;min-height:42px}
  main{padding:12px 8px}
  .filters{align-items:stretch}
  .filters label{min-height:38px}
  .filters label{min-width:0}
  .filters label:nth-child(2){width:100%}
  .filters label:nth-child(2) select{width:calc(100% - 34px);max-width:none}
  .khint{display:none}
  table{min-width:850px}
}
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
<footer id="fav-playerbar"><span id="fav-now">Choose a favorite</span><audio id="fav-player" controls preload="none"></audio></footer>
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
    ['n_down','👎'], ['dur_sec','dur'], ['rel_path','file'], [null,'preview'], [null,'download']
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
      <td><button class="preview" type="button" aria-label="play ${r.rel_path}">▶</button></td>
      <td><a class="dl" href="${r.wav_url}" download title="download">↓</a></td>
    </tr>`;
  });
  html += '</tbody></table>';
  document.getElementById('content').innerHTML = html;
  // wire row interactions
  document.querySelectorAll('tbody tr').forEach(tr => {
    tr.addEventListener('click', e => {
      if (e.target.closest('a.dl')) return;
      focusIdx = Number(tr.dataset.i);
      playRow(focusIdx);
      updateFocus();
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
  const a = document.getElementById('fav-player');
  if (a.dataset.url === tr.dataset.url && !a.paused) {
    a.pause();
    return;
  }
  a.src = tr.dataset.url;
  a.dataset.url = tr.dataset.url;
  document.getElementById('fav-now').textContent = tr.querySelector('.song')?.textContent || 'Favorite';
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
