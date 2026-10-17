# How Cipher works

Start with the [README](README.md). This page covers the pipeline, the rating model and what's next.

## Pipeline

```
YouTube link or audio file
  → analyze.py   download, 6 Demucs stems, beats, key, sections, chords, lyrics, MIDI
  → chop.py      about 20-30 curated samples per song
  → report.html  one page per song, served by serve.py
  → rate.py      thumbs and pair votes train a reward model
```

- `serve.py` runs each web job through `analyze.sh` as a background process. Jobs live in `.jobs/` and survive a server restart.
- Demucs runs on the Mac GPU (`mps`). Lyrics (whisperkit) and basic-pitch run in the background while librosa works. A standard run takes about 45s.
- Profiles: `quick` skips lyrics and MIDI. `standard` adds them. `full` also runs MuScriptor on the CPU.

## Samples

`curate_song` in `chop_strategies.py` picks one set per song, from every stem that really plays:

- **Drums:** up to 10 distinct hits, plus up to 2 grooves that sound different (say, verse and chorus).
- **Every other stem:** up to 4 phrases each. Repeating patterns come first. One-off bars fill the rest, so a part that never repeats still gets samples.
- **Bleed:** stems more than 20 dB below the loudest one are skipped, like the "vocals" of an instrumental.
- **Clean edges:** vocal phrases end at the quietest point, so they don't cut mid-word. Clipping slices are turned down to -1 dBFS.

Sample writes build in a staging folder and swap in at the end. A failed run keeps the last good set. Stable sample IDs keep ratings attached across re-cuts.

`chop.py --mode` still has the old raw modes (`grid`, `oneshots`, `loops`, `highlights`). They write thousands of slices per song. `evaluate_chops.py` compares the `phrase`, `onset-snap` and `musical` strategies with `mir_eval` onset scores and writes `eval/review.html`.

## Rating

The rating page (`/rate`) has feed, lanes, table and pad views. Every vote goes to `analysis/_rate/ratings.journal.jsonl`, the source of truth.

- Pair votes become a Bradley-Terry score per sample.
- Thumbs votes count as +1 or -1.
- Training fits a ridge regression from sample features (loudness, attack, tail, stem, MFCC) to those scores. It needs 20 usable votes.
- Pair picks are random for the first 30 ratings, then favor close calls near the top.

## Next

1. Move the large inline HTML in `serve.py` and `rate.py` into static files.
2. Cache key, chord and beat analysis per source file.
3. Swap the MFCC features for CLAP embeddings. This should help the reward model most, and it enables text search.
4. Replace the 4/4 assumption with real downbeat tracking, such as `madmom`.
5. Store stems as FLAC once decode cost is measured.
6. Play samples as regions of the source stem and only render WAVs for keepers. That saves about 1 GB per song.
