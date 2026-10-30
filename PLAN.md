# How Cipher works

Start with the [README](README.md). This page covers the pipeline, the samples and what's next.

## Pipeline

```
YouTube link or audio file
  → analyze.py   download, 6 Demucs stems, beats, key, sections, chords, lyrics, MIDI
  → chop.py      about 20-30 curated samples per song
  → report.html  one page per song, served by serve.py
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

Sample writes build in a staging folder and swap in at the end. A failed run keeps the last good set.

More on demand: `more_samples.py` adds to a song's set without touching what's there. The report calls it through `POST /api/samples/more`.

- **+ samples** (stem): the next 4. Drums give a new groove and 3 different hits. Other stems give patterns the first pass skipped, then other bars.
- **whole stem**: back-to-back 2-bar pieces over every part that isn't silent. Vocals give every phrase.
- **+ similar** (sample): 4 other takes that sound closest. Hits compare tone; phrases and loops compare MFCCs.

Re-running `chop.sh` or `refresh_samples.py` replaces these with a fresh curated set.

`chop.py --mode` still has the old raw modes (`grid`, `oneshots`, `loops`, `highlights`). They write thousands of slices per song. `evaluate_chops.py` compares the `phrase`, `onset-snap` and `musical` strategies with `mir_eval` onset scores and writes `eval/review.html`.

## Digitakt packs

`digitakt.py` re-cuts each picked sample from its full stereo stem, so packs never inherit the mono slice.

- **Loop check (`loop_plan`):** a loop or phrase qualifies when it holds 1, 2, 4, 8 or 16 bars and has one downbeat per bar. Its bars must be within 8% of each other, and its length within 6% of the song's whole-number BPM.
- **Stretch:** Rubber Band gets a key-frame map that puts every downbeat on the grid. Without it, librosa does one even stretch. Then the file is resampled to 48 kHz and cut to the exact frame count.
- **Send:** `elektroid-cli ld` finds the device. Then `elektron:sample:mkdir` and `elektron:sample:ul` copy each song folder to `+Drive/cipher/<pack>/`.
- **Chains:** both Digitakts have a Slice machine whose GRID cuts a file into 4, 8, 16, 32 or 64 equal slices at the nearest zero crossing. A hit chain puts each one-shot at the start of its own slice and pads it with silence, so every cut lands in silence. A sliced loop gets a 0.5 ms fade to zero on each side of every slice line, so cuts land exactly on the beat grid.
- **Where files came from:** `pack.json` records each file's song, original sample, trim and `origin`, and each chain's parts in slice order.

## Beat grid

librosa's beat tracker lands 30-50 ms after the drum hits, so samples cut on its beats started late. `beatgrid.py` fixes the grid right after tracking, and the old grid stays in `beats_raw.txt`.

- **Hit starts:** librosa finds the hits, then each one moves back to where its level starts rising (20% of its peak on a 1 ms envelope), minus 1 ms.
- **Shift, then snap:** the whole grid moves by the song's typical lag to those hits, then each beat moves onto a hit within 20 ms. Beats with no hit nearby keep the shift, so a loose or drifting song keeps its feel.
- **Source:** the drum stem, or the mix when the drums are bleed or too sparse. A song with too few hits near its beats (under 30%) keeps its grid.
- **Result:** on the 10 drum loops in the library, cuts went from a median 37 ms after the hit to 1 ms before it. 90% now land 0-5 ms before the hit. Other stems moved with the shared grid; their notes don't always start on the beat, which is normal.
- `beatgrid.py --all` re-aligns existing songs in place. It keeps file names, moves only samples cut on a beat, and shifts trims and cues so they still point at the same audio.
- **One-hits** aren't on the grid; they start at their own attack. `attack_start` takes the first rise (on a trailing 5 ms peak envelope) at least half as steep as the steepest one within 12 ms before and 30 ms after the cut, then walks back to where the level left the bed it rose from, minus 1 ms. The old trim used a level threshold, which tripped early or late on a kit that was still ringing. Re-cutting the library moved 13 of 42 hits: 4 by 9-13 ms (2 were cut too late, 2 too early on a ringing kit), the rest by 1-6 ms.

## Notes

`notes.py` names the note of drum hits and stabs (any sample, or trim, of 1 second or less) with pYIN. It keeps a note only when half the frames are pitched, the pitch spreads less than 0.3 semitones, and it isn't pinned to the search edge. Drums only search 32-600 Hz, since higher "pitches" in a drum stem are cymbal ring or bleed. On 46 library hits it named 3 (a kick and two toms). Loops and phrases never get a note: a 2-bar slice matched the song key only 13 times in 40.

## Stars, drops, trims and origins

`marks.py` keeps your edits in `analysis/_marks.json`, keyed by `<song>/<file>`. Original samples and `index.json` never change.

- **Star:** `{"star": true}`.
- **Drop:** `{"drop": true}` hides a dead end. The sample stays in `index.json`, so Dig still sees its span as explored.
- **Trim:** `{"trim": {"start", "end"}}`, in seconds from the original sample's start. It can reach past the sample into the stem around it. Packs re-cut the stem at the trim. A trimmed loop stays a loop only when it starts on a beat, and its bar lines are every 4th beat from there.
- **Chain:** `{"chain": {"slices": N}}` cuts the trimmed sample into N equal slices (a loop is stretched to the BPM first, so the lines fall on the beat grid). `{"chain": {"cues": [t]}}` cuts it at each cue, in the same seconds as trims. The Slice machine only does equal slices, so each cue piece goes at the start of its own equal slot, padded with silence. The sample is normalized once, so the pieces keep their levels. Packs add `<label> chain <N> slices.wav`, and `/api/samples/chain.wav` downloads one.
- **Origin:** `more_samples.py` tags what it adds with `added_by` (`more`, `whole`, `like` or `dig`) and `like_of` for **+ similar**. Rows without a tag are the first automatic cut, shown as `curated`.
- **Dig:** tries random windows on the beat grid: mostly 1, 2 or 4 bars starting on a downbeat, sometimes 3, 5, 6 or 7 beats starting on any beat. It keeps the first window that overlaps no sample from that stem and is louder than -32 dBFS. Without a stem, it tries every stem that isn't bleed, in random order.
- **Generations:** `lineage.py` tags each cut of a song with `generation`. On Analyze Again or `refresh_samples.py`, the new set is the next generation. Samples with a star, trim or chain are copied to `samples/v<N>/` and their marks follow the new path. Each kept starred sample gets `recut_of` on a new-generation version: an existing new cut of the same spot (edges within 60 ms), or a fresh cut with loop edges on the new grid and hits at their attack. A sandbox run on Atoll kept all 19 stars (plus 3 trimmed or chained samples), found 1 matching new cut and made 18 recuts.
- **At playhead:** the `at` action cuts 1- and 2-bar windows from the bar line at or before the time, plus the latest drum hit within 300 ms before it, or the vocal phrase around it.

## Next

1. Move the large inline HTML in `serve.py` into static files.
2. Cache key, chord and beat analysis per source file.
3. Add CLAP embeddings per sample, for text search ("snappy 808 snare") and finding similar sounds.
4. Replace the 4/4 assumption with real downbeat tracking, such as `madmom`.
5. Store stems as FLAC once decode cost is measured.
6. Play samples as regions of the source stem and only render WAVs on download. That saves about 1 GB per song.
7. Let a Digitakt loop run 8 or 16 bars from the same downbeat, using the song's full beat grid.
