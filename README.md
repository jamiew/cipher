# cipher

A local pipeline that turns songs into stems and a small, rateable sample library. Its reward model learns from thumbs and pairwise ratings.

```
audio file
  → analyze.py      (6 stems, beats, key, sections, chords and optional lyrics)
  → chop.py         (about 10 per song: distinct drum hits, 1 drum loop, best 5 phrases)
  → rate.py         (thumbs and pairwise ratings train the reward model)
  → serve.py        (library, reports, samples, jobs and rating tools)
```

See `PLAN.md` for the full architecture, design rationale, and roadmap.

## Quickstart

```bash
# standard adds lyrics and stem MIDI
./analyze.sh path/to/audio.mp3
./analyze.sh "https://www.youtube.com/watch?v=..."

# quick skips lyrics and polyphonic MIDI; full also runs MuScriptor
./analyze.sh path/to/audio.mp3 --profile quick
./analyze.sh path/to/audio.mp3 --profile full

# replace old raw sample corpora with the current curated strategy
uv run python refresh_samples.py --all

# start the local web app
./serve.sh
# open http://localhost:8765
```

## Where things live

| Path                                 | What                                                  |
|--------------------------------------|--------------------------------------------------------|
| `analyze.py` / `analyze.sh`          | Top-level analyzer (stems, beats, key, lyrics, …)      |
| `chop.py` / `chop_strategies.py`     | Curated extraction and optional experiments            |
| `rate.py` + `serve.py`               | Local web app and learned sample ranking                |
| `test_rate.py` / `test_pipeline.py`  | Fast regression tests (`make test`)                    |
| `report_template.html`               | The analysis report page (filled by `analyze.py`)      |
| `media/`                             | Source audio + thumbnails (yt-dlp downloads land here) |
| `analysis/<slug>/`                   | Per-song outputs (stems, beats, samples, eval)         |
| `analysis/_rate/`                    | Cross-song ratings + reward model                      |

## Current state

- New analyses keep one curated sample set instead of thousands of raw slices.
- Sample writes use a staged swap. A failed run leaves the last complete set intact.
- Jobs persist on disk and recover cleanly after a server restart.
- Stable sample IDs preserve ratings across safe re-chops and file renames.
- The server only exposes generated analysis and source media on localhost.

## Conventions

- Python deps managed via `uv` (`uv sync`, `uv run python …`). Pinned to Python 3.11 — see the why-comment in `pyproject.toml`.
- `make check` = ruff + tests; run it before committing.
- Per-song outputs are addressable by *slug* (lowercase, dashes) — see folder names under `analysis/`.
