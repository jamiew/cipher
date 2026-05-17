---
name: self-improve
description: Evaluate the chop/rate sample-pipeline end-to-end, diagnose what's working and what's broken, and ship 1-3 sized improvements. Also meta-improves the workflow itself by journaling lessons learned. Trigger with `/self-improve`, "evaluate the system", "how are we doing", or "improve the chopping/rating pipeline".
user-invocable: true
---

# /self-improve — repeatable evaluation + improvement loop

This skill exists because the sampling/rating system is a *moving target*: chopping strategies, the reward model, and the rating UI all evolve. Without a discipline for re-checking the whole thing periodically, regressions hide and improvements stall.

**Goal of one run**: produce a clear-eyed snapshot of system health, ship 1-3 sized improvements, and write down what we learned (including what to do differently next run).

## Files this skill reads/writes

- Reads: `analysis/*/eval/samples-*/index.json`, `analysis/_rate/{ratings,bt_scores,training_summary}.json`, `chop_strategies.py` constants, `rate.py` model code
- Writes: `.claude/skills/self-improve/journal.md` (append-only log of every run)
- Optionally writes: code patches, new tests, new eval scripts

## The loop

```
1. Snapshot system state
2. Run eval on real + synthetic data
3. Diagnose (rubric below)
4. Pick 1-3 improvements
5. Implement + verify
6. Journal what happened (including meta-notes on the skill itself)
```

Each step is below in order. Don't skip.

---

## Step 1 — Snapshot system state

Run this block verbatim and capture its output. It's the single source of truth for "where are we":

```bash
echo "=== songs analyzed ===" && ls analysis/ | grep -v '_rate\|stems' | wc -l
echo "=== strategy outputs ==="
for d in analysis/*/eval/samples-*/index.json; do
  n=$(python3 -c "import json; print(json.load(open('$d'))['n_samples'])" 2>/dev/null || echo "?")
  echo "  $(echo $d | sed 's|analysis/||;s|/eval/samples-|/|;s|/index.json||') → $n"
done
echo "=== rating state ==="
# orphan-model check: trained model present but ratings.json gone = data loss
if [ -f analysis/_rate/reward_model.npz ] && [ ! -f analysis/_rate/ratings.json ]; then
  echo "  ⚠️  ORPHAN MODEL: reward_model.npz exists but ratings.json is MISSING"
  echo "      → quarantine with .stale suffix or restore from backup"
fi
if [ -f analysis/_rate/ratings.json ]; then
  python3 -c "
import json
from collections import Counter
r = json.load(open('analysis/_rate/ratings.json'))
print(f'  ratings: {len(r)}')
print(f'  winners: {dict(Counter(x[\"winner\"] for x in r))}')
print(f'  stems:   {dict(Counter(x.get(\"stem\") for x in r))}')
print(f'  songs:   {dict(Counter(x.get(\"song\",\"?\")[:30] for x in r))}')"
else
  echo "  (no ratings.json — rate some pairs via /rate first)"
fi
[ -f analysis/_rate/training_summary.json ] && python3 -c "
import json
d = json.load(open('analysis/_rate/training_summary.json'))
print(f'=== reward model ===')
print(f'  status: {d[\"status\"]}, fit_residual_rms: {d.get(\"fit_residual_rms\")}')
print(f'  per_strategy_mean: {d.get(\"per_strategy_mean\")}')
print(f'  per_strategy_stem_mean: {d.get(\"per_strategy_stem_mean\")}')"
echo "=== tests ==="
uv run python rate.test.py 2>&1 | tail -3
echo "=== optional libs in uv.lock ==="
# grep uv.lock (works under sandbox; doesn't shell out to uv)
for lib in mir-eval madmom essentia laion-clap panns-inference basic-pitch crepe pyannote.audio; do
  grep -q "^name = \"$lib\"" uv.lock && echo "  ✓ $lib" || echo "  ✗ $lib"
done
```

## Step 2 — Run eval on real data

Pick one short well-known song (~3 min) and one already-analyzed song that has interesting content. Run:

```bash
# fresh eval on a candidate song — produces samples-{phrase,onset-snap,musical}/ and review.html
uv run python evaluate_chops.py analysis/<slug>
```

Open the resulting `analysis/<slug>/eval/review.html` and **describe** what's in each cell column (without claiming to listen). Look at: durations, waveform shapes (clipping? leading silence? abrupt cuts?), metric columns.

If no rated samples yet exist for the eval song, cast a few seed ratings yourself via `/rate` before continuing.

## Step 3 — Diagnose using this rubric

For each finding, classify as **BLOCKER** / **DEGRADATION** / **OPPORTUNITY** / **META**. Triage at the top of the journal entry.

### Data-quality checks

- **Bias detection.** If `winners` Counter has any single class > 70% of ratings, the user was hitting the same key repeatedly (testing artifact). Flag it; results from this rating set are unreliable for the reward model. Suggested fix: balance ratings or weight recent ratings more heavily.
- **Stem coverage.** If any stem has < 5 rated samples across all songs, the per-stem weight in the model is meaningless. List which stems need coverage.
- **Strategy coverage.** Same check for `(strategy, stem)` pairs. The matrix in `per_strategy_stem_mean` should not have empty cells.
- **Sample count distribution.** Per-stem sample counts inside each strategy should be balanced (drums ~30, others 5-20). Empty buckets ≠ "this strategy is bad" — could be the source stem is silent. Sanity-check by looking at the raw stem WAV's mean RMS.

### Model-quality checks

- **Fit residual.** `fit_residual_rms` should be < 0.5 × BT std after 100+ ratings. If equal-to or larger than std, model is fitting noise.
- **Feature weight sanity.** Look at `feature_weights`: which dominate? If `dur_sec` dominates everything else, the model is just learning "longer = better" which is rarely what the user means.
- **Stem one-hot leakage.** If `stem_weights` for some stem is much larger than others, ratings within that stem dominate the loss. Train per-stem regressors instead.
- **Held-out cross-validation** (worth adding if not present): hold out 20% of ratings, predict, compare. Add this as an improvement candidate if missing.

### UX checks

- Test the rating page in `agent-browser`: open, press each key (`←`, `→`, `↑`, `↓`, `Space`, `1`, `2`, `Q`, `R`, `T`, `Tab`), screenshot at each step. Verify active-side indicator updates correctly.
- Check standings overlay renders without error.
- If audio shows `0:00 / 0:00`, the autoplay-on-load + headless-browser combo blocks playback — that's expected, not a real bug.

### Strategy-quality checks (semi-subjective, structured)

For each strategy, eyeball `review.html`:
- Phrase: do bar-aligned phrases actually start on a transient? compare `onset_align_ms` distribution.
- Onset-snap: does it visibly improve on phrase (lower `onset_align_ms` p90)?
- Musical: how many phrases survive the repeat-cluster filter? if < 5 per song, the threshold (0.85 cosine) might be too strict.
- Vocal phrases: are durations bunched at 2000ms (the cap)? That means we're hard-cutting long phrases.

### Library / dep checks

If `mir_eval` is installed but not used: integrate it into `evaluate_chops.py` for proper onset F-measure. That's the cheapest win on the table.

If `laion_clap` or `panns_inference` is installed but not used: write `audio_embed.py` and replace the 13-d MFCC mean in `rate._feat_vec` with the 512-d embedding. This is the biggest available lift for reward-model quality.

## Step 4 — Pick 1-3 improvements

**Discipline**: pick at most 3. Score each candidate on:
- **Impact** (1-5): how much does this move the needle?
- **Cost** (1-5): how much code / time?
- **Risk** (1-5): how much could it break? (Lower is better.)

Take the top by `impact × (6-cost) × (6-risk)`. Be honest about cost — adding a heavy ML dep is cost 4-5, not 2.

Common candidates (already analyzed; pick from these or add new):

| Candidate | Impact | Cost | Risk | Notes |
|-----------|--------|------|------|-------|
| Add CLAP embeddings as features | 5 | 4 | 2 | biggest lift; needs `laion-clap` install |
| Add `mir_eval` onset F1 to evaluator | 3 | 1 | 1 | low-hanging fruit; documents quality |
| Per-stem reward regressors | 4 | 2 | 2 | fixes drum-weight dominance |
| Held-out CV in train_reward | 3 | 2 | 1 | proves the model generalizes |
| Vocal phrase valley-splitting | 4 | 3 | 2 | fixes the 2-second cap problem |
| `madmom` downbeat tracking | 5 | 4 | 3 | fixes non-4/4 songs |
| Drum onset RMS floor | 2 | 1 | 1 | tightens drum_oneshots; raises min loudness |
| Synthetic rating sim for tests | 4 | 3 | 1 | meta-improvement; lets us iterate without rating |
| Per-song reward calibration | 3 | 2 | 2 | scores comparable across songs |
| Active-learning improvements | 3 | 2 | 2 | faster information gain per vote |

## Step 5 — Implement + verify

For each improvement chosen:
1. Write the code change.
2. Run `uv run python -m py_compile <changed files>` to catch syntax errors.
3. Run `uv run python rate.test.py` — must still pass.
4. If the change touches the UI, run `agent-browser` smoke (open, press 4 keys, screenshot).
5. If the change touches strategies, re-run `evaluate_chops.py` on the test song and diff metrics.

Don't commit until at least one of (a) the change is verifiably an improvement or (b) the change is a tooling/test improvement that doesn't need empirical proof.

## Step 6 — Journal

Append a dated entry to `.claude/skills/self-improve/journal.md` using this template. **Always**, even if nothing was changed.

```markdown
## YYYY-MM-DD — run N

**State**: <2-3 lines: songs analyzed, ratings count, model status>

**Findings**:
- BLOCKER: <thing that must be fixed>
- DEGRADATION: <regression from prior baseline>
- OPPORTUNITY: <a clear win>
- META: <something about this skill or process>

**Shipped**:
- <improvement> (commit <hash> if applicable)
- <improvement>

**Deferred**:
- <why postponed>

**Meta-improvement to this skill**:
- <what was harder than necessary this run? add a step, refine the rubric, etc.>

**Next-run priorities**:
- <2-3 bullets for next time>
```

## Meta-improvement loop (this skill itself)

This skill is *also* a target for improvement. Every run, ask:

- Did I rerun work I'd already run? → add caching / state to the snapshot step.
- Did I miss a check that bit me? → add to the rubric in Step 3.
- Did the candidate table miss something? → add a row.
- Did journaling feel like make-work? → trim the template.

The journal is the source of institutional memory. **Before starting any run, read the last 3 journal entries**, so you don't repeat what was already tried (and failed) or already concluded.

## Simulations — when you don't want to wait on real ratings

For testing the model side without rating in the UI, generate **synthetic ratings** from a "ground truth" oracle:

```python
# pseudo-oracle: prefer high-transient drum samples, prefer mid-loud vocals
import random, rate
samples = rate.discover_samples()
def oracle(s):
    f = s['features']
    if s['stem'] == 'drums': return f.get('transient_quality_db', 0)
    if s['stem'] == 'vocals': return -abs(f.get('rms_dbfs', -60) + 14)  # prefer ~-14 dB
    return f.get('rms_dbfs', -60)
for _ in range(200):
    a, b = random.sample(samples, 2)
    if a['stem'] != b['stem']: continue
    winner = 'a' if oracle(a) > oracle(b) else 'b'
    rate.save_rating(a['id'], b['id'], winner, stem=a['stem'], song=a['song'])
rate.train_reward()
```

This lets the skill iterate the modelling code without waiting on human ratings. Build a `simulate.py` helper if it gets used twice.

## Anti-patterns to avoid

- Don't add code "while you're in there" — limit each run to its picked improvements.
- Don't trust the BT scores after a biased rating session (one-key-mashing test runs). Snapshot exposes this; act on it.
- Don't claim subjective audio quality without listening. The user listens. You verify metric distributions and waveform shapes.
- Don't delete `ratings.json` or `bt_scores.json` without explicit user confirmation — that's the actual training data.
- Don't add heavy ML deps speculatively. Add them when they're used.
