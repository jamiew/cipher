# How Cipher works

Start with the [README](README.md). This page covers the pipeline, the samples and what's next.

## Pipeline

```
YouTube link or audio file
  → analyze.py   download, 6 stems (RoFormer vocals + Demucs), beat grid, key, sections, chords, lyrics, MIDI
  → chop.py      about 20-30 curated samples per song
  → report.html  one page per song, served by serve.py
```

- `serve.py` runs each web job through `analyze.sh` as a background process. Jobs live in `.jobs/` and survive a server restart.
- Stems (`separate.py`): Mel-Band RoFormer takes the vocals, then Demucs `htdemucs_6s` splits the rest (mix minus vocals) into drums, bass, guitar, piano and other. Both run on the Mac GPU (`mps`); the vocal pass is the slow part. Lyrics (whisperkit) and basic-pitch run in the background while librosa works. Why, and how much better: [docs/stems-and-grids.md](docs/stems-and-grids.md).
- Profiles: `quick` skips lyrics and MIDI. `standard` adds them. `full` also runs MuScriptor on the CPU.

## Samples

`curate_song` in `chop_strategies.py` picks one set per song, from every stem that really plays:

- **Drums:** up to 10 distinct hits, plus up to 2 grooves that sound different (say, verse and chorus). Each hit starts just before its attack and ends 15 ms before the next hit's (`attacks.clean_end`), so it holds one sound.
- **Every other stem:** up to 4 phrases each. Repeating patterns come first. One-off bars fill the rest, so a part that never repeats still gets samples.
- **Loops:** loops and phrases on the beat grid start just before their first hit and end just before the next bar's hit, so each lasts the real hit-to-hit time. Their last 10 ms (drums) or 30 ms (other stems) blend into the audio just before the start, so the end flows into the start the way the song did. Digitakt packs stretch that audio along with the loop and blend after stretching, since Rubber Band rebuilds the waveform. Takes the song plays twice in a row come first: they loop the way the song does, at the pattern's real length.
- **Bleed:** stems more than 20 dB below the loudest one are skipped, like the "vocals" of an instrumental.
- **Clean edges:** vocal phrases end at the quietest point, so they don't cut mid-word. Clipping slices are turned down to -1 dBFS.

Sample writes build in a staging folder and swap in at the end. A failed run keeps the last good set.

More on demand: `more_samples.py` adds to a song's set without touching what's there. The report calls it through `POST /api/samples/more`.

- **+ samples** (stem): the next 4. Drums give a new groove and 3 different hits. Other stems give patterns the first pass skipped, then other bars.
- **whole stem**: back-to-back 2-bar pieces over every part that isn't silent. Vocals give every phrase.
- **+ similar** (sample): on a loop or phrase, first its variations on the bar grid: the same length just before and after, then half and double length from the same bar line (a 2-bar loop gives 2 bars either side, 1 bar and 4 bars). Then 2 takes from elsewhere that sound closest (MFCCs). On a hit or a vocal phrase, 4 takes that sound closest.

Re-running `chop.sh` or `refresh_samples.py` replaces these with a fresh curated set.

## Digitakt packs

`digitakt.py` re-cuts each picked sample from its full stereo stem, so packs never inherit the mono slice.

- **Loop check (`loop_plan`):** a loop or phrase qualifies when it holds 1, 2, 4, 8 or 16 bars and has one downbeat per bar. Its bars must be within 8% of each other, and its length within 6% of the song's whole-number BPM.
- **Stretch:** Rubber Band gets a key-frame map that puts every downbeat on the grid. Without it, librosa does one even stretch. Then the file is resampled to 48 kHz and cut to the exact frame count.
- **Send:** `elektroid-cli ld` finds the device. Then `elektron:sample:mkdir` and `elektron:sample:ul` copy each song folder to `+Drive/cipher/<pack>/`.
- **Chains:** both Digitakts have a Slice machine whose GRID cuts a file into 4, 8, 16, 32 or 64 equal slices at the nearest zero crossing. A hit chain puts each one-shot at the start of its own slice and pads it with silence, so every cut lands in silence. A sliced loop gets a 0.5 ms fade to zero on each side of every slice line, so cuts land exactly on the beat grid.
- **Where files came from:** `pack.json` records each file's song, original sample, trim and `origin`, and each chain's parts in slice order.

## Beat grid

`beats.py` makes the grid the way phrase-dj's PR #9 does: beatgrid's exact tempo where it agrees with Beat This! (85% of beats within 25 ms), Beat This!'s own beats everywhere else. Against djay Pro's grids it puts 77% of beats within 15 ms, against 46% for librosa plus the old snap-to-hits step. Details: [docs/stems-and-grids.md](docs/stems-and-grids.md).

- **Beat This!:** bars are built from its downbeats, so a missed beat can't shift every later bar. Then the tempo is folded into 72-180 BPM, the grid is carried through beatless intros and outros, and the beats move 7.6 ms earlier, get smoothed over 9 beats and are spread evenly inside each bar.
- **Bars:** `analysis.json` keeps `downbeat_phase`, the beat (0-3) the tracker's downbeats start on, and `chop.py` cuts bars from it. Songs analysed before it guess from the drum stem.
- **No snapping:** the old grid moved each beat onto a drum hit. On this grid that made it worse, so it's gone.
- **One-hits** aren't on the grid; they start at their own attack. `attacks.attack_start` takes the first rise (on a trailing 5 ms peak envelope) at least half as steep as the steepest one within 12 ms before and 30 ms after the cut, then walks back to where the level left the bed it rose from, minus 1 ms.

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
4. Downbeats: bar 1 matches djay's on about two thirds of songs. Try combining beatgrid's and Beat This!'s downbeat votes.
5. Store stems as FLAC once decode cost is measured.
6. Play samples as regions of the source stem and only render WAVs on download. That saves about 1 GB per song.
7. Let a Digitakt loop run 8 or 16 bars from the same downbeat, using the song's full beat grid.
