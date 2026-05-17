# Virtual samples + tweak loop — Phase 1 & Phase 2

## Why

Right now every strategy run writes ~50–500 small WAVs per song. Most end up unused.
The user listens, often likes the *idea* of a sample but wants slightly different boundaries.
Today there's no way to express "this one's good but trim 60ms off the start" — and no
structured signal flowing back to `chop_strategies.py` about *why* something is bad.

Goal: make samples mostly metadata, let the user nudge boundaries while listening, capture
*reasons* for thumbs-down votes as structured tags, and only render WAVs for the keepers.

## Phase 1 — tweak handles + reason tags (this PR)

**Scope**: pure additions on top of the current single-sample rate UI. No change to the chop
pipeline output format. The samples on disk stay the same; tweaks are recorded as deltas in
`ratings.json` and applied at export time.

### Backend changes (`rate.py` + `serve.py`)

1. **New rating kinds** in `ratings.json` (additive — old entries untouched):
   - `{kind:'tweak', sample_id, start_offset_ms, end_offset_ms, loop, ts}` — boundary adjustment for a sample
   - Extend `single` votes with `reason_tags: [...]` and `note: ''` (optional fields, default empty)

2. **New helpers in `rate.py`**:
   - `save_tweak(sample_id, start_offset_ms, end_offset_ms, loop=None)` — appends a tweak entry, last-write-wins on read
   - `load_tweaks() -> dict[sample_id, tweak]` — collapses to most recent tweak per sample
   - `tag_counts() -> dict` — `{by_strategy_stem_category: {tag: count}}` aggregation for diagnostics
   - Extend `save_vote(...)` signature to accept `reason_tags`, `note`

3. **Fixed tag vocabulary** (constant at top of `rate.py`):
   ```python
   REASON_TAGS = [
       "too-short", "too-long",
       "cuts-attack", "cuts-tail",
       "wrong-onset", "starts-mid-decay",
       "noisy", "silent",
       "boring", "off-key", "off-tempo",
       "perfect",      # positive tag on up-votes
       "loop-mismatch" # for loop samples that don't seamlessly repeat
   ]
   ```
   Tag list lives in one place; UI fetches it via `/api/rate/tags`.

4. **New endpoints in `serve.py`**:
   - `GET  /api/rate/tags` → `{tags: [...], descriptions: {...}}`
   - `POST /api/rate/tweak` → body `{sample_id, start_offset_ms, end_offset_ms, loop?}`
   - `GET  /api/rate/diagnostics` → tag aggregation table (also reachable from standings panel)

### Rate UI changes (`RATING_HTML`)

1. **Wavesurfer Regions plugin** — wraps the whole sample with a draggable region whose
   handles set `start_offset_ms` and `end_offset_ms` (relative to the sample's existing
   bounds, so 0/0 means "no tweak"). Region visible only when "tweak mode" is on (toggle key
   `E` for edit, or a button).

2. **Keyboard nudge** (always available, no tweak-mode required):
   - `[` / `]` — start −/+ 20ms
   - `{` / `}` — end −/+ 20ms
   - `Shift+[` / `Shift+]` — start −/+ 100ms
   - `<` / `>` — snap start to prev/next onset (uses `_ref_onsets` cached in `evaluate_chops`)
   - `Backspace` — reset to original (clear tweak for this sample)

3. **Visual tweak indicator** — when offsets are non-zero, show `±NN ms` next to the time
   readout in accent color; pressing `S` saves (or autosave on debounce).

4. **Reason-tag chips** below the vote buttons. On thumbs-up or thumbs-down, the relevant
   subset of tags appears as small selectable chips (multi-select):
   - down-vote chips: `too-short`, `cuts-attack`, `cuts-tail`, `wrong-onset`, `noisy`, `boring`, `off-key`, `loop-mismatch`
   - up-vote chips: `perfect`, `loop-mismatch` (rare positive case where they like it despite the flaw)
   - Free-text `note` input (one line, optional)
   - `Enter` confirms vote with selected tags; vote submitted with no tags if Enter pressed immediately
   - Number keys `1`–`9` quick-toggle the first 9 visible chips

5. **Diagnostics tab** in the standings panel — table of `(strategy, stem, category) × tag`
   counts sorted by count desc. Click a row to filter the rate queue to only samples matching
   that bucket so you can confirm the pattern.

### Files touched (Phase 1)

- `rate.py`:
  - Add `REASON_TAGS`, `save_tweak`, `load_tweaks`, `tag_counts`
  - Extend `save_vote` signature with `reason_tags`, `note`
  - Update BT solver to skip `tweak` entries too
  - Update `RATING_HTML` (Regions plugin import, tweak UI, tag chips)
- `serve.py`:
  - New routes: `/api/rate/tags`, `/api/rate/tweak`, `/api/rate/diagnostics`
  - Extend `/api/rate/vote` POST handler to accept `reason_tags`, `note`
- `rate.test.py` — tests for save_tweak roundtrip, tag aggregation, BT-still-ignores-tweaks

### Phase 1 verification

```bash
PORT=8765 uv run python serve.py
# open /rate
```

- Load a drum-oneshot; press `[` four times → start nudges -80ms; waveform region moves; readout shows `-80ms`
- `Backspace` clears; readout returns to 0
- Down-vote → chip row appears → click `cuts-attack` → Enter → vote saved with tag
- Open standings → Diagnostics tab → see `(onset-snap, drums, drum-oneshot): cuts-attack 1`
- Load 50 more samples, tag them; diagnostics table grows; export it for review

### Out of scope for Phase 1

- Realtime virtual playback from source stems
- Re-rendering tweaked samples as new WAVs (deferred to Phase 2 / explicit export step)
- LLM feedback loop (the tag table is the input; using it is a separate task)

---

## Phase 2 — virtual samples + curated export

**Scope**: rearchitect so most samples are JSON-only, played live from source stems via
wavesurfer regions. Only "keeper" samples ever become WAV files, in a separate curated
library.

### New chop output: `samples-virtual/index.json`

`chop_strategies.py` gets a `--virtual` flag (or a separate `chop_virtual.py` if cleaner).
Output is one manifest per song per strategy, no WAVs written. Each entry:

```json
{
  "id": "...",
  "source_stem": "drums",
  "source_path": "analysis/stems/htdemucs_6s/<slug>/drums.wav",
  "start_sec": 12.345,
  "end_sec": 12.789,
  "loop": false,
  "fade_in_ms": 2,
  "fade_out_ms": 5,
  "features": {...},   // same audio stats as today
  "category": "drum-oneshot",
  "strategy": "onset-snap"
}
```

Same `features` block as today (computed at chop time from the windowed audio, no separate
WAV needed). Eval harness reads features from the manifest.

### Source-stem caching layer

The rate UI loads the source stem WAV once per song and reuses it across all samples from
that song. Use wavesurfer.js's `decodedData` to share an `AudioBuffer` across instances, OR
keep one wavesurfer per song mounted offscreen and just move regions when switching samples
within the same song.

Practical choice: one wavesurfer instance, swap `peaks` + `media` only when the *song*
changes; reuse otherwise. Add a tiny LRU (size=3) of decoded stems in browser memory.

Tradeoff: first-play per song is slower (must download the stem WAV — 5–30MB). Subsequent
samples from same song are instant.

### Playback

Wavesurfer Regions: one region per sample, region click-to-play, region drag = tweak
boundaries (carries over from Phase 1). Looping = wavesurfer `setTime(region.start)` on
region end if `loop=true`.

### Export

`uv run python export.py --library library/` reads `ratings.json` and writes WAVs to
`library/<song>/<stem>/<sample_id>_<tag>.wav` for every sample where:
- Most recent vote is `up`, OR
- Has a saved tweak (assume the user is curating that one)

Applies the tweak offsets before slicing. Embeds the same iXML+cue metadata as today via
`chop_meta.py`. Idempotent — only re-renders if the source mtime or tweak is newer than the
output.

### Files touched (Phase 2)

- New: `chop_virtual.py` (or `--virtual` mode in `chop_strategies.py`)
- New: `export.py`
- `evaluate_chops.py`: handle virtual manifests (features read from JSON, no WAV reads)
- `rate.py`: `pick_sample` works the same; `wav_url` field becomes `source_url` +
  `start_sec`/`end_sec`; UI handles both legacy WAV samples and virtual ones during the
  transition
- `RATING_HTML`: source-stem caching + region-based playback

### Phase 2 verification

- Run `uv run python chop_virtual.py <song>` → produces `samples-virtual/<strategy>/index.json`,
  zero WAVs, same feature numbers as the legacy run
- Open `/rate`, load 10 samples from the same song → only one network fetch for the stem;
  switching between them is instant
- Drag a region edge → readout shows tweak offset → save → `export.py` produces a WAV with
  the new bounds
- `evaluate_chops.py review.html` works against the virtual manifest

### Migration

Both formats coexist via a `source_url`-or-`wav_url` shim. Keep the current `samples-{strategy}/`
WAV layouts around until the user is happy with virtual; then `rm -rf` them for ~1GB/song
disk savings.

---

## Order of operations

1. **Now**: Phase 1 in this worktree → branch `worktree-virtual-samples-tweak`
2. After Phase 1 ships and tag data accumulates for a week of listening: decide if Phase 2
   is worth the architecture lift, or if the tag→chop-strategy feedback loop alone is enough
3. Phase 2 in a separate worktree if/when greenlit
