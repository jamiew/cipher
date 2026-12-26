# Stems and beat grids: what Cipher took from phrase-dj

> **A snapshot from November 2026.** For what Cipher uses today, see [stems](stems.md) and [beat grid](beat-grid.md).

Jamie, with Claude · 2026-11-26 · ideas and benchmarks from phrase-dj's stem bench (PR #7) and [beat grid PR #9](https://github.com/evanroth/phrase-dj/pull/9)

**The short version:** Cipher now splits vocals with Mel-Band RoFormer and everything else with Demucs, and builds its beat grid from beatgrid + Beat This! instead of librosa. Stems are cleaner on every stem, and beats line up with djay Pro's far more often. The costs: separation is slower, and horn-led instrumentals leak into the vocal stem.

![Stems before vs now](stems-and-grids/simple-stems.png)

![Beat grid before vs now](stems-and-grids/simple-grid.png)

(Stems: SDR against the real studio stems of the 50 MUSDB18 test songs, higher is cleaner, every 3 dB halves the error. Grid: songs from Jamie's djay library, djay Pro's grid as the answer key.)

The same before/after with audio previews (click tracks on each grid, looped bars, vocal and other stems) is in [stems-and-grids/report/index.html](stems-and-grids/report/index.html). Open it in a browser.

## What changed

```mermaid
flowchart LR
  subgraph before
    A1[song] --> D1[Demucs 6s] --> S1[6 stems]
    A1 --> L1[librosa beat tracker] --> N1[snap each beat onto a drum hit] --> G1[grid]
    S1 --> P1[bar 1 = loudest drum beat]
  end
  subgraph now
    A2[song] --> R2[Mel-Band RoFormer] --> V2[vocals]
    A2 -- minus vocals --> D2[Demucs 6s] --> S2[drums, bass, guitar, piano, other]
    A2 --> BG[beatgrid] & BT[Beat This!]
    BG & BT --> Q{85% of beats agree?}
    Q -- yes --> G2[beatgrid's exact grid]
    Q -- no --> G3[Beat This!'s grid]
    BT --> P2[bar 1 from its downbeats]
  end
```

- **Stems:** `separate.py`. The RoFormer takes the vocals; Demucs splits what's left. The six stems still add up to the song. Stems now live in `analysis/stems/roformer_6s/`.
- **Grid:** `beats.py`, a port of phrase-dj's estimator. Bar 1 comes from the tracker's downbeats (`downbeat_phase` in `analysis.json`), not from guessing the loudest drum beat.
- **Gone:** the step that snapped every beat onto a drum hit (`beatgrid.py`, renamed `attacks.py` and cut down to the one-hit attack finder) and `beats_raw.txt`.
- All 31 songs in the library were re-analysed. Starred, trimmed and chained samples carried over as before.

## 1. Stems

**Why this combo.** phrase-dj's bench showed the RoFormers win vocals by about 2 dB and Demucs wins bass. Cipher also needs Demucs 6s's guitar and piano stems. So: RoFormer for vocals, Demucs on the rest. It's the "RoFormer vocals with Demucs bass" idea the phrase-dj report flagged as untested. Tested here, it beats every engine in that report on vocals and on the four-stem average.

![Every engine on MUSDB18](stems-and-grids/musdb-all.png)

![Per-song gain on MUSDB18](stems-and-grids/musdb-per-song.png)

| MUSDB18, median dB | vocals | drums | bass | other | 4-stem average |
|---|---|---|---|---|---|
| Cipher before (Demucs 6s) | 8.5 | 9.0 | 8.2 | 4.6 | 7.3 |
| **Cipher now** | **11.4** | **9.6** | **8.3** | **6.0** | **8.4** |
| Demucs ft (4 stems only) | 8.4 | 9.7 | 8.9 | 5.3 | 7.9 |
| BS-RoFormer (phrase-dj live) | 10.5 | 9.8 | 7.3 | 5.8 | 8.1 |
| Best (phrase-dj saved) | 10.7 | 10.1 | 7.1 | 6.3 | 8.5 |

- Drums and "other" get better too, though Demucs makes them both times. That's because Demucs no longer has to pull the voice out first.
- What Demucs still hears as voice in the instrumental (horns, organ, reverb) goes to OTHER. Sending it to vocals instead scored 0.2 dB worse on vocals.
- Best edges us out on drums (BS-RoFormer's drums). Trying that is a cheap next step.

**On our songs.** No real stems here, so these charts show what moved, not what's right. Drums and bass barely changed (15-18 dB between old and new, nearly the same audio). Vocals moved more, and guitar, piano and other moved most, since the voice no longer bleeds into them.

![Vocal stem level per song](stems-and-grids/songs-vocals.png)

![How much each stem changed](stems-and-grids/songs-stem-change.png)

The leak the phrase-dj report warned about is real. On instrumentals with horns or organ, the RoFormer hears the lead as a voice:

| instrumental | vocal stem before | now |
|---|---|---|
| Miles Davis - So What (trumpet, sax) | -54 dB | -20 dB |
| The Meters - Cissy Strut (organ) | -25 dB | -18 dB |
| The Winstons - Amen Brother (horns) | -16 dB | -10 dB |

Amen Brother's "vocals" are now the horn line, clean, where Demucs's were a faint smear. Good for a sampler, but it isn't a voice:

![Amen Brother vocal stem](stems-and-grids/spectro-amen.png)

![So What vocal stem](stems-and-grids/spectro-so-what.png)

On a sung song, the new vocal stem is cleaner, with less band bleeding under the voice:

![Ain't No Sunshine vocal stem](stems-and-grids/spectro-sunshine.png)

![Samples cut per stem](stems-and-grids/songs-samples.png)

Sample counts barely moved: 350 before, 359 now, on the 16 songs that had samples. (The other 15 were analysed before Cipher cut samples.) A few more vocal and bass phrases, fewer piano ones.

**A bug the re-analysis turned up:** lyrics and basic-pitch MIDI were reused from the old stems. Their cache only checked that a file existed, and basic-pitch won't overwrite a file anyway. They now redo the work when the stem is newer, and all 31 songs were re-transcribed.

## 2. Beat grid

phrase-dj benchmarked 12 grid methods against djay Pro on 1,171 songs. librosa, which Cipher used, came last. Cipher's snap-to-hits step fixed most of librosa's lateness, so the fair "before" is librosa + snap, scored here on the same songs.

![Every grid method vs djay](stems-and-grids/grid-all.png)

- **Cipher now matches phrase-dj PR #9** within a point on every metric (77% vs 78% of beats within 15 ms). The port is faithful.
- **Snapping to drum hits now hurts.** On the new grid it cuts beats within 15 ms of djay's from 77% to 59%: the snap adds jitter where the tracker was already on time. So it's gone.
- **Bar 1:** the old guess (loudest drum beat) put bars on djay's bar 1 for 1 song in 10. The tracker's downbeats do it for about 3 in 5.
- **Tempo:** the new grid picks djay's tempo far more often (fewer half- and double-time counts).

![By kind of music](stems-and-grids/grid-by-genre.png)

![Where the beats land](stems-and-grids/grid-offsets.png)

![Which grid the hybrid kept](stems-and-grids/grid-picked.png)

**On our songs.** 12 of 31 songs changed tempo. Most of the old values were librosa's stock tempos (123.0 BPM six times, 129.2 four times), and most of the new ones look right where I know the song:

| song | before | now | grid |
|---|---|---|---|
| Bill Withers - Ain't No Sunshine | 162 | 78 | Beat This! |
| Ann Peebles - I Can't Stand the Rain | 162 | 80 | beatgrid |
| Bob Dylan - Lay, Lady, Lay | 152 | 78 | Beat This! |
| The Meters - Cissy Strut | 185 | 90 | Beat This! |
| Led Zeppelin - Whole Lotta Love | 172 | 93 | Beat This! |
| James Brown - Funky Drummer | 129 | 99 | Beat This! |
| Nia Archives - Sober Feels | 112 | 170 | beatgrid |
| FindMyName - rebel (k1ll the beat) | 86 | 170 | beatgrid |
| Lorde - Million Dollar Bills | 108 | 82 | Beat This! |
| Extase | 129 | 82 | Beat This! |
| Seal - Kiss From A Rose | 129 | 124 | Beat This! |
| Atoll | 123 | 118 | Beat This! |

![Tempo before vs now](stems-and-grids/songs-bpm.png)

**Where loops start.** Samples are cut on beats, so it matters where a beat sits against the drum hit. The old grid sat on the hits by construction (it was snapped there). Without the snap, 21 of 30 songs land between 6 ms before and 2 ms after the hit, which is fine. Four outliers in each direction:

- **Late, 6-7 ms** (So What, Amen Brother, Cissy Strut, Victory Lap): live drummers on Beat This!'s grid. A loop starts a few ms into the hit and loses a sliver of the attack.
- **Early, 10-21 ms** (CONFUSED!, Baddy On The Floor, Atoll, High-Flying): a loop starts with a sliver of the beat before.

![Where a loop cut on a beat starts](stems-and-grids/songs-drum-lag.png)

**Song structure.** Sections come from chroma segmentation, so they didn't move; the bar grid under them did. Section changes now land on a bar line twice as often (13% → 29% of changes), but how many sections run whole 4-bar phrases didn't change (32%). Snapping section edges to the nearest bar line is a cheap next step now that bar 1 is mostly right.

![Song structure on the bar grid](stems-and-grids/structure.png)

## 3. What it costs

![Where separation time goes](stems-and-grids/speed.png)

- **Speed:** a song takes 2-4 minutes, up from about a minute. Separation went from about 3 s to 40 s per minute of song, almost all of it the RoFormer vocal pass (two overlapping passes on the GPU). The grid adds about 3 s.
- **Downloads:** the vocal model is 913 MB (MIT, from Hugging Face) and Beat This! 81 MB. Both cache in `~/.cache/torch/hub/checkpoints`.
- **Build:** beatgrid compiles from source, so the desktop app's first-launch install needs a Rust toolchain on every OS. That's the biggest packaging risk.
- **Pins:** `bs-roformer==0.3.10` (later versions changed the layers and the weights don't load). This report also pinned `setuptools<81` for basic-pitch's old resampy; that pin is gone now that Cipher overrides resampy to 0.4.3.
- **Disk:** about the same per song as before. The old Demucs stems and the before-snapshot were deleted once this report was done.

## 4. Open questions

- **The horn leak.** I'd vote to keep it and label it: on an instrumental, the "vocals" stem is the lead line. Or gate the RoFormer's vocals where Demucs hears no voice. Either way, should Cipher call the stem "vocals / lead"?
- **Drums from BS-RoFormer?** Best's drums are 0.5 dB cleaner. It would cost another model pass.
- **Loops off the hit** on 8 of 30 songs (6-7 ms late or 10-21 ms early). I'd vote to start each loop at its first hit's attack, the way one-hits already do, keeping its length.
- **Downbeats** are still where djay wins: bar 1 is off on 2 songs in 5. phrase-dj's next step (combining both trackers' downbeat votes) would help Cipher too.

## Appendix

**How it was measured**

- **MUSDB18:** the same 50 seven-second test excerpts and the same mix file as phrase-dj's stem bench, scored the same way (SDR per excerpt over the whole 7 s, against the real stems; Demucs 6s's guitar and piano count as OTHER). The other engines' numbers are phrase-dj's own runs.
- **Grids:** 120 songs from phrase-dj's grid bench, its first 120 in a fixed random order, with djay Pro 5.6.11's grids as the answer key. "Before" is librosa's `beat_track` plus the old snap step on Demucs 6s drums, exactly as Cipher ran it. Scoring is phrase-dj's `eval_grid.py`: beats within 15/30 ms (median song), same tempo within 3%, bar 1 right (same tempo and 80% of bars start on djay's downbeats).
- **Our songs:** a snapshot of all 31 songs before re-analysis, compared per stem with the new stems. Snapshot and old stems were deleted afterwards.
- M3 Max, 36 GB, 2026-11-26.

**Files**

| file | what |
|---|---|
| `separate.py`, `beats.py`, `attacks.py` | the new stems, grid and one-hit attack finder |
| `stems-and-grids/` | every chart on this page, and the HTML report with audio previews |

The benchmark scripts were one-off and aren't kept; their inputs (phrase-dj's MUSDB18 excerpts and djay grids, and the old stems) live outside this repo or are gone.
