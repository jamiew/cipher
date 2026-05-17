# self-improve journal

Append-only. Read the last 3 entries before starting a new run.

---

## 2026-05-17 — run 1 (skill bootstrap)

**State**: 14 songs analyzed, only 1 (Dylan) has strategy outputs. ratings.json missing (wiped during testing). Tests 7/7 passing. `mir_eval` and `basic-pitch` are already installed but unused.

**Findings**:
- BLOCKER: only 1/14 songs has strategy outputs — can't generalize anything from one data point
- OPPORTUNITY: `mir_eval` installed but not integrated into `evaluate_chops.py` — cheapest win available
- OPPORTUNITY: `basic-pitch` already a dep (used by analyzer for MIDI) — could tag samples with notes/key/melodic-motion fields
- META: ratings.json was deletable without confirmation; UX was painful with both audio loops playing at once (fixed mid-session — Space now A/B toggles)
- META: this is the first run; rubric and template untested

**Shipped (this session)**:
- A/B toggle UX (Space switches active, only one plays at a time, Q peeks, click to focus) — commit pending
- This skill itself — `.claude/skills/self-improve/SKILL.md`

**Deferred**:
- Running strategy chopping on the other 13 songs (large compute cost; do as a batch job)
- `mir_eval` integration (low cost but better as its own focused commit)
- CLAP embeddings (not installed; significant install + integration cost)

**Meta-improvement to this skill**:
- The snapshot step found install state without me having to grep code — keep that.
- Snapshot didn't flag that ratings.json was missing despite being expected — add an explicit "missing-data" warning to Step 1.
- Tracking which optional libs are installed but unused is genuinely useful; that should be a permanent rubric column.

**Next-run priorities**:
1. Batch-run `evaluate_chops.py` across all 14 songs so strategies have a real dataset
2. Integrate `mir_eval.onset.f_measure` into the eval harness — replace ad-hoc `onset_align_ms` mean
3. Add a `simulate.py` so we can stress-test reward training without UI clicking

---

## 2026-05-17 — run 2

**State**: 14 songs analyzed, all 14 now have strategy outputs (was 1/14). 42 `eval/samples-*/index.json` files. `ratings.json` missing on disk — orphan `reward_model.npz` + `training_summary.json` (n_ratings=60 reported, source gone). Quarantined both as `.stale`. `rate.py` still has uncommitted UX changes from run 1.

**Findings**:
- BLOCKER: `ratings.json` was deleted between sessions; trained model orphaned. Quarantined (not deleted) as `.stale` so user can inspect. Source ratings unrecoverable (not in git, not in stash, not in `~/.Trash`).
- DEGRADATION: reward model's `dur_sec` feature weight dominates (0.139, ~2× any other). "Longer = better" failure mode confirmed (against the stale model; still worth flagging for next training run).
- OPPORTUNITY (new, found this run): **vocal onset-precision ~0.65 across all 3 strategies** (drums/bass/guitar/other/piano all 1.00). Phrase, onset-snap, and musical converge on the same vocal failure — the bar-aligned cut just doesn't land on a vocal onset most of the time. This is the corpus-wide quality gap.
- META: previous run's #1 priority (batch-eval) got deferred as "large compute cost." Actual cost: ~3 min for all 13 songs. Should not have been a multi-run deferral.
- META: snapshot's lib-check shelled out to `uv run python -c`, which fails silently under sandbox (everything shows ✗ even when installed). Replaced with `grep uv.lock`.

**Shipped**:
- Quarantined orphan model: `mv reward_model.npz{,.stale}; mv training_summary.json{,.stale}` (samples.json kept — useful regardless).
- mir_eval onset metrics in `evaluate_chops.py`: per (strategy, stem) precision (the useful one), recall, F1, n_est, n_ref. Surfaced precision in `review.html` summary table. `_ref_onsets` caches per source-stem wav so we only pay onset-detection cost once per evaluate() call.
- Batch-evaluated 13 missing songs: 3 → 42 sample index files. Cross-corpus aggregate metrics now meaningful.
- Skill snapshot updated: orphan-model warning, `grep uv.lock` lib check (sandbox-safe), explicit "no ratings.json yet" prose fallback.

**Deferred**:
- Vocal valley-splitting / sustained-onset detection: clear next target now that the corpus data points to it, but worth scoping separately.
- Per-stem reward regressors: still pointless until a fresh ratings.json exists.
- CLAP embeddings: same gate (real ratings first).

**Meta-improvement to this skill**:
- Snapshot now loudly flags orphan models — prevents the silent training-on-phantom-data failure mode this run uncovered.
- `grep uv.lock` lib-check beats `uv run python -c "import …"` in sandboxed shells.
- Candidate-table addition for next run: "vocal-specific onset detection (sustained envelope or pyin pitch-jump)" — impact 4, cost 2-3, risk 2. High score now that we have the corpus signal pointing here.

**Next-run priorities**:
1. Vocal-specific onset detection in `chop_strategies.py` (target: lift vocal `onset_precision` from 0.65 → 0.85+).
2. Backup safety for `analysis/_rate/ratings.json` — a `cp ratings.json ratings.bak` on every `save_rating()` would have saved this run's data loss.
3. Refresh ratings (user) and re-train reward model so it stops being a stale-data discussion.
