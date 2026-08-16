# cipher

A pipeline that turns full songs into a curated, rateable sample library — and a Bradley-Terry reward model that learns *your* taste in samples from pairwise ratings.

```
audio file
  → analyze.py        (Demucs 6-stem split + beats/key/sections/chords/lyrics)
  → chop_strategies   (curated repeating phrases + strong hits — ~20–35/song)
  → chop.py           (optional raw grid / oneshot / loop experiments)
  → evaluate_chops.py (per-strategy metrics + side-by-side HTML A/B/C review)
  → rate.py + /rate   (pairwise rating game → BT skill → ridge-regressed reward model)
```

See `PLAN.md` for the full architecture, design rationale, and roadmap.

## Quickstart

```bash
# analyze a song (chops + highlights are produced automatically)
./analyze.sh path/to/audio.mp3                 # curated samples by default
./analyze.sh "https://www.youtube.com/watch?v=..."   # downloads into media/ first

# evaluate the three curated strategies on an already-analyzed song
uv run python evaluate_chops.py analysis/<song-slug>
open  analysis/<song-slug>/eval/review.html

# replace old raw sample corpora with the current curated strategy
uv run python refresh_samples.py --all

# serve the reports + rating UI (also: make serve)
./serve.sh
# then open http://localhost:8765/rate to rate samples + train the reward model
```

## Where things live

| Path                                 | What                                                  |
|--------------------------------------|--------------------------------------------------------|
| `analyze.py` / `analyze.sh`          | Top-level analyzer (stems, beats, key, lyrics, …)      |
| `chop.py` / `chop.sh`                | Optional raw chopping experiments                       |
| `chop_strategies.py`                 | Small curated sample set used by new analyses            |
| `evaluate_chops.py`                  | Side-by-side metrics + HTML review                     |
| `rate.py` + `serve.py`               | Rating UI + Bradley-Terry + ridge-regressed reward     |
| `rate.test.py`                       | Smoke tests on the rating math (`make test`)           |
| `report_template.html`               | The analysis report page (filled by `analyze.py`)      |
| `media/`                             | Source audio + thumbnails (yt-dlp downloads land here) |
| `analysis/<slug>/`                   | Per-song outputs (stems, beats, samples, eval)         |
| `analysis/_rate/`                    | Cross-song ratings + reward model                      |
| `.claude/skills/self-improve/`       | `/self-improve` skill + run journal                    |

## Current state

- 14 songs analyzed; all 14 have strategy outputs (42 sample manifests).
- `evaluate_chops.py` reports `mir_eval` onset precision/recall/F1 per (strategy, stem).
- Reward model: **needs retrain** — `ratings.json` is back (with journal + backup-on-write), but `reward_model.npz` is still quarantined as `.stale`. Rate fresh pairs and press `T`.
- Vocal onset gap **fixed** (phrase starts snap to spectral-flux onsets); re-chop to apply corpus-wide. Details + next priorities in `PLAN.md`.

## Conventions

- Python deps managed via `uv` (`uv sync`, `uv run python …`). Pinned to Python 3.11 — see the why-comment in `pyproject.toml`.
- `make check` = ruff + tests; run it before committing.
- Per-song outputs are addressable by *slug* (lowercase, dashes) — see folder names under `analysis/`.
- Run `/self-improve` (inside Claude Code) to refresh the eval snapshot and ship 1-3 sized improvements. The journal at `.claude/skills/self-improve/journal.md` is the institutional memory.
