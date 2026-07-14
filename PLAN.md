# Sample-slicing pipeline (`chop.py` / `chop.sh`)

> See `README.md` for the elevator-pitch / quickstart.

## Current state — 2026-07-13 (after modernization pass)

**Corpus**: 14 songs analyzed; all 14 have strategy outputs (`eval/samples-{phrase,onset-snap,musical}/index.json`). Source media lives in `media/` (yt-dlp downloads land there).

**Eval harness**: `evaluate_chops.py` computes `mir_eval` onset precision/recall/F1 per (strategy, stem), cached per source-stem wav. Precision surfaces in `review.html` summary table.

**Vocal onset gap: fixed.** Vocal phrase starts now snap to spectral-flux onsets within 250ms (`_vocal_phrases`) and record `onset_align_ms`. Measured: confused 0.562 → 0.75, jolene 0.812 → 0.938. Other stems remain 1.00 by construction. Re-run `evaluate_chops.py` per song to refresh metrics.

**Reward model**: `ratings.json` is back (journal + `.bak` + backup-on-write shipped in `rate.py`); `reward_model.npz` / `training_summary.json` still quarantined as `.stale` — rate fresh pairs and press `T` to retrain. The first-rating duplication bug in `_append_entry` is fixed and the journal was purged of pre-isolation test fixtures.

**Rating UI**: feed / lanes / table / pads view modes (`M` cycles), vote counts, tweak + loop toggles — the July UI wave. Phase 1 of the virtual-samples plan (tweak handles + reason tags) shipped earlier.

**Working slash command**: `/self-improve` runs the full eval+diagnose+ship+journal loop. State persists to `.claude/skills/self-improve/journal.md`.

### Next-run priorities (live)

1. **Retrain the reward model** — rate fresh pairs, press `T`; unquarantine the `.stale` files once retrained.
2. **Re-chop the corpus** so all 14 songs pick up the vocal onset snap (`./chop.sh --all`).
3. **MuScriptor: shipped.** Runs in the analyze pipeline after basic-pitch, producing `mix_muscriptor.mid` — labeled per-instrument tracks (incl. drums) from the full mix at the detected tempo, ~3.7x realtime on CPU. Trial verdict vs basic-pitch: complementary, keep both (muscriptor gets drums + instrument names; basic-pitch is per-stem and 10x faster). Weights are a gated one-time HF download (`run_muscriptor` docstring has the steps; `HF_HUB_DISABLE_XET=1` is set automatically — the xet backend 401s on gated repos). Possible next: use the labeled note events for chop metadata / phrase alignment (PLAN §virtual-samples).

### Recently shipped (2026-07-13)

- Bug-fix wave: rating-store duplication, vocal onset snap, `chop.sh --mode` parse, lyrics gated on vocals stem, homepage survives malformed `analysis.json`, yt-dlp/whisperkit stderr surfaced.
- `report_template.html` extracted from analyze.py's 2300-line f-string (byte-identical output; analyze.py 3461 → 1167 lines).
- Tooling: pyproject renamed to `cipher`, 3.11 pin documented (basic-pitch/tensorflow-macos), explicit `mir-eval`, ruff dev dep + `make check`/`make test`, repo debris deleted.

### Virtual samples — Phase 2 (not started)

Phase 1 (tweak handles, reason tags, `/api/rate/tweak`) shipped. Phase 2 would make samples JSON-only manifests played live from source stems via wavesurfer regions, with an `export.py` that renders WAVs only for keepers (up-voted or tweaked), saving ~1GB/song. Decide after tag data accumulates whether the architecture lift is worth it. (Full sketch lived in `VIRTUAL_SAMPLES_PLAN.md`, folded here 2026-07-13 — see git history for details.)

---

Companion to the main analyzer in `analyze.py`. After Demucs splits a song into 6 stems, this layer chops each stem into a browsable sample library — three "raw" modes (grid, oneshots, loops) plus a curated `highlights/` folder.

## Files

- `chop.py` — all the slicing logic. Standalone CLI; also imported by `analyze.py`.
- `chop.sh` — bash wrapper, same usage shape as `analyze.sh`. Resolves stem dir from `analysis.json` automatically.
- `analyze.py` — wires `chop_stems()` into the main pipeline after `run_demucs()` via the `--chop-mode` flag.

## Output layout

For each analyzed song at `analysis/<slug>/`:

```
samples/
  <stem>/                         # drums, bass, vocals, guitar, piano, other
    grid/
      beat/    NNNN_beat….wav    # 1-beat slices
      1bar/    NNNN_bar….wav
      2bar/
      4bar/
    oneshots/  NNNN_t<sec>_<dur>ms.wav
    loops/     NNN_<L>bar_<sec>_score<XX>.wav
  highlights/
    drum_loops_by_section/        # one drum loop per song section (~6 sections)
    signature_loops/              # top-scored loop per stem
    oneshots_<stem>/              # 8 diverse oneshots per stem (farthest-point sampled)
    novel_moments/                # 8 globally unusual sounds (outliers in MFCC space)
    vocal_phrases/                # 8 longest/strongest vocal oneshots
    highlights.json
  index.json                      # full manifest of every sample with metadata
```

`highlights/` entries are **symlinks** back into the main `samples/<stem>/…` tree (relative), so it adds ~0 disk. `highlights.json` records each pick with `highlight_category`, `highlight_label`, and `highlight_reason`.

## CLI

```bash
# inside analyze.py (auto-chop after stem separation):
./analyze.sh <audio>                              # default: --chop-mode all
./analyze.sh <audio> ... --chop-mode highlights   # full pipeline + curated layer
./analyze.sh <audio> ... --chop-mode none         # skip chopping

# standalone (post-hoc chopping of existing stems):
./chop.sh <slug>                                  # e.g. bob-dylan-lay-lady-lay-…
./chop.sh <analysis/path>                         # full path also works
./chop.sh --all                                   # every song under analysis/
./chop.sh <target> --mode loops                   # mode = all|grid|oneshots|loops|highlights

# raw python:
uv run python chop.py <stem_dir> <beats.txt> <out_dir> [--mode …]
```

`chop.sh` reads `analysis.json`'s `input` field to derive the matching stem directory under `analysis/stems/htdemucs_6s/`.

## Modes — what they do

### `grid`
Bar-aligned slices at 4 granularities: 1 beat, 1 bar, 2 bars, 4 bars. Uses `beats.txt` written by the main analyzer.

**Important quirk**: librosa's beat tracker gives a global beat grid but no phase / downbeat info. We assume 4/4 and compute downbeats as `beats[phase::4]`. The phase (0–3) is auto-detected by trying all 4 offsets and picking the one where the drum stem has the highest mean onset-strength envelope at those positions. So the "1bar" slices land on real downbeats most of the time, but on songs with strong off-beat snares or non-4/4 feel, this can still be off.

### `oneshots`
Transient-driven slices. Pipeline per stem:
1. `librosa.onset.onset_strength` envelope (hop=512).
2. `onset_detect` on that envelope **without** the default backtrack.
3. **Clamped backtrack**: for each onset, walk back at most `BACKTRACK_MAX_MS = 30ms` looking for the local RMS minimum. (librosa's default backtrack can rewind unboundedly into a previous note's decay, producing soft-starting samples — this was a real bug in the first pass.)
4. Slice from clamped-back cut point to `min(next_onset, raw_onset + max_len)`. `max_len` per stem: drums 0.5s, bass 1.0s, vocals/guitar/piano/other 1.5s.
5. Rank candidates by onset strength; keep top `ONESHOT_CAP = 500` per stem so vocals/other don't drown the library.
6. Each entry records `strength` for downstream highlight scoring.

### `loops`
Looks for repeating bar-aligned patterns at lengths `[2, 4, 8]` bars.
1. Per-bar feature vector = mean MFCC(13) ⊕ mean chroma(12) over the bar's audio.
2. Build cosine self-similarity matrix between bars.
3. Score each candidate start `i` of length `L`:
   - `repeat_score` = mean diagonal similarity at offsets L, 2L, 3L… (does it actually repeat?)
   - `distinctiveness` = how far this loop's bars sit from the song's mean feature (rewards "musical content" over sustained drone — the first pass scored sustained pads as 0.99 and that's the fix)
   - `contrast` = 1 − mean similarity to non-repeat bars (rewards loops that *stand out* from the rest of the song)
   - `final = repeat_score × (0.3 + 0.7 × distinctiveness) × max(0, contrast + 0.5)`
4. Keep top `LOOP_TOP_K = 10` non-overlapping picks per length per stem.
5. Loop slices use `trim=False` (no pre-roll trim) so they retain bar-aligned timing for re-arrangement in a DAW.

### `highlights` (curated layer)
Runs after the other modes finish. Doesn't make new audio — symlinks the best/most-novel existing samples into themed subfolders.

Categories:
- **`drum_loops_by_section`**: song is split into 6 equal-time bins; the best-scoring drum loop overlapping each bin is picked. Gives a quick "feel" of intro → verse → chorus → bridge → outro.
- **`signature_loops`**: top-scored loop per stem (across all bar-lengths).
- **`oneshots_<stem>`**: 8 oneshots per stem chosen via greedy farthest-point sampling in MFCC space, weighted by transient strength. Prevents "10 versions of the same snare."
- **`novel_moments`**: top 8 oneshots globally by MFCC distance from their stem's mean feature vector. The "weirdest" sounds in the track.
- **`vocal_phrases`**: top 8 vocal oneshots ranked by `dur × strength`, filtered to `dur ≥ 0.4s`. Gets ad-libs and melodic phrases rather than one-syllable stabs.

`highlights.json` records every pick with its reason for picking.

## Quality fixes shipped in v2 (vs. first pass)

1. **Pre-roll trim** (`_trim_preroll`) — applied in `_write_slice` for grid + oneshot chops. Looks at the first 80ms, finds the local peak, and trims leading audio that's >20dB quieter than the peak (keeping a 2ms lead-in so attacks aren't clipped). This fixes the "samples start quiet then hit" complaint.
2. **Clamped onset backtrack** — see oneshots above. Max 30ms lookback instead of librosa's default unbounded.
3. **Grid phase auto-detection** — picks the phase offset (0–3 beats) where drum onset strength is highest, instead of always starting at `beats[0]`. Fixes off-by-one-beat misalignment in grid chops.
4. **Loop scoring overhaul** — added distinctiveness + contrast multipliers so sustained drones don't score the same as real loops. (First pass had near-everything at score 0.99 due to MFCC saturation on consistent timbres.)

## Constants worth tuning

```python
ONESHOT_CAP = 500            # per-stem oneshot cap
ONESHOT_MAX = {              # max oneshot duration per stem (sec)
    "drums": 0.5, "bass": 1.0,
    "vocals": 1.5, "guitar": 1.5, "piano": 1.5, "other": 1.5,
}
SILENCE_DBFS = -50.0         # drop slices below this RMS
FADE_MS = 5.0                # in/out fade to prevent clicks
LOOP_CANDIDATES = [2, 4, 8]  # bar lengths to search
LOOP_TOP_K = 10              # top-K non-overlapping picks per L per stem
BACKTRACK_MAX_MS = 30.0      # onset backtrack ceiling
PREROLL_TRIM_MS = 80.0       # window for pre-roll peak detection
PREROLL_DROP_DB = 20.0       # trim leading audio this much below the peak
```

## Performance

Every run is instrumented with a `_timer` context manager. Per-stem and per-mode timings are printed during chopping and persisted into `index.json` under a `timings` key:

```json
"timings": {
  "per_stem": { "drums": {"load": 0.12, "grid": 0.60, "oneshots": 0.47, "loops": 5.10, "total": 6.29}, ... },
  "totals":   { "phase_detect": 1.11, "load": 0.57, "grid": 2.20, "oneshots": 1.97, "loops": 32.68, "highlights": 8.40, "all": 46.95 }
}
```

### Observed numbers (Bob Dylan — Lay, Lady, Lay, ~4:54, 6 stems, all modes)

```
  ⏱  total: 46.95s
      loops                   32.68s  (69.6%)
      highlights               8.40s  (17.9%)
      grid                     2.20s  ( 4.7%)
      oneshots                 1.97s  ( 4.2%)
      phase_detect             1.11s  ( 2.4%)
      load                     0.57s  ( 1.2%)
```

Where the time actually goes:
- **`loops` (70%)** — by far the dominant cost. Each stem runs `librosa.feature.mfcc` + `librosa.feature.chroma_cqt` once per *bar* (~70–80 bars × 6 stems = ~450 CQT calls). The CQT is the expensive one. Could be reduced by computing chroma+MFCC *once per stem* and then mean-pooling within bar boundaries (an order of magnitude speedup is realistic).
- **`highlights` (18%)** — re-extracts MFCC per oneshot file by re-reading the wav. Wasteful: those MFCCs could be cached during the oneshot pass itself. The fix is straightforward (stash `mfcc` into each oneshot manifest entry).
- **`grid`, `oneshots`** — cheap. Mostly `soundfile.write` I/O bound. Each grid pass writes 500–1100 small wavs per stem; that we're hitting 0.4s for that is actually fast.
- **`load`** — `sf.read` for the stem WAVs is negligible (~0.1s per stem).
- **`phase_detect`** — one-time cost, runs `onset_strength` on the drum stem.

### What would speed things up most (in priority order)

1. **Cache per-stem feature matrices**. Compute MFCC + chroma at high frame rate once per stem; reuse for both `_loop_chops` (mean-pool per bar) and the highlights MFCC re-extraction. Probably 3–5× faster overall.
2. **Parallelize per-stem work**. 6 stems × ~6s = embarrassingly parallel. A `concurrent.futures.ProcessPoolExecutor` over `STEMS` would bring total down toward the slowest single stem (~6s). Combined with #1 → ~5s total for typical songs.
3. **Skip loops on empty stems early**. The piano stem on Bob Dylan still spent 5.6s computing per-bar features that all evaluate to zero. A pre-check on stem RMS would short-circuit to 0s.
4. **`numpy.memmap` for stem reads** — minor; `sf.read` is already fast.

### Rough scaling

Per-bar feature extraction dominates → roughly linear in `(stems × bars)`, i.e. linear in song duration. The Bob Dylan track is 294s; expect ~10s/min of audio at the current implementation for `--mode all`, dropping to ~1–2s/min after the cache+parallelize fixes.

## Curated strategies (v3) — `--strategy {phrase, onset-snap, musical}`

The raw `grid/oneshots/loops` pipeline emits 4-8k samples per song; most are redundant. The strategy modes in `chop_strategies.py` replace that with a *much smaller, higher-quality* set built around three rules:

1. **Drums → oneshots only.** Top N (32) by transient strength, gated by `attack_db - rms_db ≥ 6dB`. `musical` strategy budgets oneshots per song-section so we get verse-kick / chorus-snare variety instead of 32 of the same hit.
2. **Bass / guitar / piano / other → 1/2/4-bar phrases only.** No sub-bar slices. Every phrase start is validated against detected onsets — must land within ±40ms of a real onset (±150ms for sustained stems like bass/piano) so the slice "cuts to the one." `onset-snap` additionally moves the start to the onset itself when one is within ±100ms.
3. **Vocals → silence-gated phrases.** Between-breath segments, 250ms–2000ms, capped at 16 per song. Length follows the vocal phrasing, not the bar grid (which is usually wrong for vocals).

`musical` adds one twist on top: it uses MFCC self-similarity over bar windows to identify repeating patterns, then emits *one exemplar per repeat-cluster* (rather than every instance). Bars that don't participate in a repeat are skipped, so highly improvised sections produce fewer (but more representative) samples.

Output: `samples-{strategy}/` rather than `samples/`. Highlights + dedup are skipped in strategy mode — strategies do their own curation.

### Evaluation harness — `evaluate_chops.py`

```bash
uv run python evaluate_chops.py analysis/<slug>
# → analysis/<slug>/eval/{samples-phrase, samples-onset-snap, samples-musical, metrics.json, review.html}
```

Runs all three strategies on the same song, computes per-stem metrics, and renders a self-contained HTML page with embedded audio + waveform SVGs in a 3-column A/B/C grid. Open `review.html` in a browser to listen-and-compare.

Metrics captured per (strategy, stem):
- `n` — sample count (lower is better when quality is held)
- `dur_sec_{mean, p10, p90}` — length distribution
- `rms_dbfs_{mean, p10}` — loudness floor; p10 too low ⇒ silent slices are leaking through
- `transient_quality_db_mean` — `attack_dB - rms_dB`. high for clean drums (~15+); low for sustained content
- `tail_drop_db_mean` — `peak_dB - tail_dB`. high ⇒ clean release; low ⇒ note cut mid-sustain
- `onset_align_ms_{mean, p90}` — "cut to the one" accuracy; lower is tighter

### Observations from initial run (Bob Dylan — Lay, Lady, Lay)

Raw mode: 4,800 samples. Strategy modes: 51-67 samples. ~75-100× fewer.

- `phrase` and `onset-snap` are nearly identical on this song because Dylan's beat grid is already clean (snap window ≥ alignment window matches the same onsets).
- `musical` produces fewer guitar phrases (3 vs 18) because Dylan's guitar mostly improvises — there aren't strong repeating-bar patterns. This is correct behavior: it's better to skip than emit weak phrases.
- Drum oneshots hit `transient_quality ≈ 18 dB` (well above the 6 dB gate). Vocals hit `tail_drop ≈ 17 dB` (phrases end on breath/silence).
- Vocal phrases are clipped at the 2s cap on a slow song — the long-melisma fix would be to split at internal valleys rather than hard-cut. Filed under "next steps."
- Piano and `other` produced 0 samples for Dylan — both stems are mostly silent in this track, so correctly skipped.

## Music-analysis libraries worth incorporating

Right now the pipeline leans entirely on **librosa** for onsets, beats, MFCC, chroma. Several specialized libraries would improve specific stages:

### `mir_eval` — eval-only, low cost. **Use first.**
The standard MIR evaluation library. Plug straight into `evaluate_chops.py` to compute:
- `mir_eval.onset.f_measure` between strategy cut points and a per-stem onset reference (drum hits are basically ground-truth onsets) — replaces our ad-hoc `onset_align_ms` mean with an industry-standard F1.
- `mir_eval.beat.f_measure` to sanity-check the underlying beat grid before we trust it for phrase alignment.

Tiny dep, pure-python. Worth adding immediately.

### `madmom` — better onset + downbeat detection
- `madmom.features.onsets.CNNOnsetProcessor` — neural-net onset detector. Catches softer onsets (legato bass, brushed snares) that librosa misses. Would meaningfully expand bass/piano coverage in our `phrase` strategy.
- `madmom.features.downbeats.DBNDownBeatTrackingProcessor` — proper downbeat tracking (handles 3/4, 6/8, tempo changes). Removes our hardcoded 4/4 assumption and the phase-guessing kludge.

Heavy-ish (pulls in old-school theano-style deps), but worth it. Already flagged as a known limitation in this PLAN.

### `essentia` — rich per-sample descriptors
The C++ MIR library from MTG-UPF. Their `MusicExtractor` computes ~100 features per audio file: danceability, dynamic complexity, BPM consistency, tonal stability, attack time, log-attack-time, temporal centroid, etc. For our purposes the killer features are:
- `essentia.standard.OnsetRate` — alternative onset detector; ensemble with librosa for stronger transients.
- `essentia.standard.LogAttackTime`, `TCToTotal` — quantify "how percussive" a slice is. Better drum-vs-pad discrimination than `attack_db - rms_db`.
- `essentia.standard.LoopBpmEstimator` — explicitly designed for loop validation. Tells us whether a 4-bar slice actually loops cleanly at our claimed BPM.
- `essentia.standard.DynamicComplexity` — captures "interesting" dynamics. Could feed directly into a sample-quality score.

Heavy native dep but very capable. Right plug point: an optional per-sample enrichment pass in `evaluate_chops.py` (don't add to the hot path of `chop.py`).

### `basic-pitch` (Spotify) — polyphonic transcription
Converts audio to MIDI. For piano/guitar/bass stems, this gives us actual note onsets and pitches per slice. Two concrete uses:
- Phrase-alignment: a "1-bar slice" is more interesting if it *starts on a chord change*. We can detect that from the basic-pitch output.
- Sample tagging: every slice gets a `{notes, key_centroid, pitch_range}` field, which makes the sample browser more searchable.

PyPI install, depends on `tensorflow-lite`. Medium weight.

### `CREPE` — monophonic pitch tracking
Better than `librosa.pyin` for vocals/bass. Would let us tag vocal phrases by melodic motion (rising/falling/sustained) and reject "single-syllable" oneshots when we wanted melismas. Plug point: `_vocal_phrases` enrichment.

### Modern (2026) additions

- **`torchaudio` 2.11** — already pulled in transitively by Demucs. Modern GPU-capable replacement for librosa's heavy CPU paths. `torchaudio.functional.compute_kaldi_pitch`, `torchaudio.transforms.MFCC` (GPU), neural feature pipelines.
- **`pyannote.audio`** — neural voice activity detection. Replaces our RMS-gated `_activity_segments` for vocals. Much more accurate at phrase boundaries.
- **`CLAP`** (`laion-clap` or `msclap`) — joint text-audio embeddings. Hugely upgrades our reward-model features: a 512-d semantic embedding per sample → train the regressor on those instead of MFCC mean. Also unlocks text search ("find snappy 808-style snares") over the sample library.
- **`audiocraft`** (Meta) — EnCodec encoder gives compact embeddings; could feed into similarity / clustering.
- **`whisper-cpp` / `faster-whisper`** — fast on-device vocal transcription. Adds lyric content per vocal phrase.

The **biggest lift for sample quality**: swap MFCC-mean fingerprint for CLAP embeddings. That single change would let the reward model predict subjective quality (which is what the rating game captures) far better than spectral statistics. Concrete: add `audio_embed.py` with a `compute_embedding(wav_path)` that picks the best available backend (CLAP > PANNs > MFCC fallback) and persist a 512-d `embed` field in manifest entries. The Bradley-Terry-fitted ridge regressor then operates on `(embed, stem_oh)` ⇒ predicted skill, and we get rich generalization across songs.

## Pairwise sample rating game (`rate.py` + `/rate` UI)

RLHF-style reward modeling for chopped audio.

```
You rate pairs (←/→/↑/↓)  →  Bradley-Terry skill per sample  →  ridge regression on features  →  predict score for unseen samples
                                                                                                          │
                                                                  active-learning pair sampling  ←────────┘
```

### How to use

```bash
PORT=8765 uv run python serve.py
# open http://localhost:8765/rate
```

Keyboard:
- `←` / `A` — A wins; `→` / `D` — B wins; `↑` / `W` — both good; `↓` / `S` — both bad
- `1` / `2` — solo (mute the other side); `Space` — play/pause both
- `R` — re-roll pair; `T` — train reward model; `Tab` (or click button) — standings overlay

Backed by `analysis/_rate/`:
- `ratings.json` — append-only log of every vote
- `bt_scores.json` — solved Bradley-Terry skill per sample (rebuilt on every vote)
- `samples.json` — cached sample catalog (POST `/api/rate/refresh` to rebuild)
- `reward_model.npz` — fitted regressor weights (after `T`)
- `training_summary.json` — per-strategy / per-stem mean predicted score, feature weights

### Architecture

- **`solve_bt`** — Bradley-Terry MM algorithm (Hunter 2004). Pure numpy, ~50 iterations, converges fast at this scale. Handles `both` (split win) and `neither` (denominator-only).
- **`sample_pair`** — random pairing (same stem preferred) for the first ~30 ratings, then switches to active learning: pick anchors near the predicted top (softmax-weighted on score), opponent chosen close in predicted-score space (max information gain).
- **`train_reward`** — ridge regression on `[scalar audio stats, one-hot stem, 13-d MFCC mean]` → BT skill. Requires ≥ 50 ratings.
- **Feature vector**: `[dur_sec, rms_dbfs, peak_dbfs, attack_db, tail_db, seam_delta_db, transient_quality_db, tail_drop_db, onset_align_ms]` + 6 stems + 13 MFCC = **28-d**.

### Cross-strategy evaluation

After training, `training_summary.json.per_strategy_mean` reports the mean predicted reward across **all** samples per strategy — that's the cross-strategy verdict, computed without listening to most of them. The same broken out per-stem under `per_strategy_stem_mean` tells you which strategy works best for which instrument.

### Tests — `rate.test.py`

Smoke coverage on the math: BT recovery of synthetic orderings, both/neither handling, feature-vector shape stability, ridge weight recovery on synthetic data, softmax normalization, rating-store roundtrip, bad-input rejection. Run:

```bash
uv run python rate.test.py
```

## Known limitations / next steps

- **4/4 assumption** is hardcoded. Songs in 3/4, 6/8, 5/4 will get wrong bar boundaries. Long-term fix: integrate `madmom.features.downbeats` for proper downbeat tracking (would need adding `madmom` dep — it's heavy).
- **Beat tracker drift**: librosa's `beat_track` is global; tempo changes / rubato passages will drift. Loops/grids near tempo changes will be sloppy.
- **Loop scoring still saturates** on very consistent songs. The distinctiveness multiplier helps but a real fix would be to use beat-synchronous chroma+MFCC (`librosa.util.sync` with `beat_frames`) rather than per-bar means, capturing within-bar structure.
- **No bar-length cross-mode dedup**: a 4-bar grid chop and 4-bar loop pick at the same start time produce identical audio (different filenames). Currently the loop one is preserved in highlights so this is mostly fine, but the `samples/<stem>/grid/4bar/` and `samples/<stem>/loops/` directories will contain duplicates by content.
- **Vocal phrases heuristic is dumb**: `dur × strength` filter catches long melismas but doesn't reward melodic motion. A better version would use librosa's pyin output (already computed for bass) to count pitch changes within each vocal oneshot.
- **Silent stems just skip** (piano on Bob Dylan: 0 chops). The RMS gate is working — no false positives — but we could surface this in the highlights pass with a "no audible content" note.
- **Voicings panel is "simple voicing" only** — one note per pitch class, root-position close voicing, no inversions or doublings. A future toggle could offer "full voicing" (e.g. shell voicings, drop-2, or a guess at the recording's actual voicing inferred from the piano stem's note onsets).

- **Highlights drum_loops_by_section** uses naive time-equal bins (6 of them). Real song structure detection (intro/verse/chorus) exists in `_detect_song_sections` in `analyze.py` but isn't wired through; doing that would give "best drum loop in the chorus" semantics rather than "best in time-third-3."

## Verification

```bash
# clean re-run on Bob Dylan, all modes:
rm -rf "analysis/bob-dylan-lay-lady-lay-official-audio-lhzesb2tnbi/samples"
./chop.sh bob-dylan-lay-lady-lay-official-audio-lhzesb2tnbi

# spot-check:
open "analysis/bob-dylan-lay-lady-lay-official-audio-lhzesb2tnbi/samples/highlights"
afplay "analysis/.../samples/highlights/signature_loops/drums_*.wav"

# manifest sanity:
jq '.n_samples, (.samples | group_by(.mode) | map({(.[0].mode): length}))' \
   "analysis/.../samples/index.json"
```

Typical scale per song: ~4-8k raw samples (~500MB-1GB on disk; one wav per slice), ~60-70 curated highlights (symlinks, ~0 disk).
