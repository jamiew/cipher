# Stems

*Last checked 2026-12-29.*

**The short version:** three models share the work. Mel-Band RoFormer takes the vocals, Demucs splits the rest into five stems, and SCNet gives a second opinion on bass. Every stem is cleaner than with Demucs alone. The weak spots are horns that land in the vocal stem, quiet singing that goes missing, and piano.

## What we use now

1. **Vocals:** [Mel-Band RoFormer](https://huggingface.co/KimberleyJSN/melbandroformer) by Kimberley Jensen (913 MB, MIT, [paper](https://arxiv.org/abs/2310.01809)).
2. **Drums, bass, guitar, piano, other:** [Demucs](https://github.com/facebookresearch/demucs) `htdemucs_6s`, run on the song minus the vocals.
3. **Bass, again:** [SCNet small](https://github.com/ZFTurbo/Music-Source-Separation-Training/releases/tag/v.1.0.6) (42 MB, MIT, [paper](https://arxiv.org/abs/2401.13276)). Cipher averages its bass with Demucs's and moves the difference to "other".

The stems still add up to the song, apart from tiny rounding and any stem turned down to avoid clipping. If SCNet can't download, Cipher keeps the Demucs bass.

## How well it works

SDR measures how close a stem is to the real studio stem. Higher is cleaner, and every 3 dB halves the error.

![Every engine on MUSDB18](stems-and-grids/musdb-all.png)

| 50 MUSDB18 test songs, 7 s each, median dB | Vocals | Drums | Bass | Other |
|---|---:|---:|---:|---:|
| Demucs 6-stem alone (before Nov 2026) | 8.5 | 9.0 | 8.2 | 4.6 |
| **RoFormer + Demucs** (Nov 2026) | **11.4** | **9.6** | **8.3** | **6.0** |

SCNet came later and was tested on 19 other clips, so it isn't in that table:

![Median change in stem quality](charts/stem-trials.png)

| 19 MUSDB18 clips, 6.8 s each, median change | Drums | Bass | Vocals | Other | Worst drop |
|---|---:|---:|---:|---:|---:|
| **SCNet bass blend** (shipped) | 0 | +0.76 (better on 15) | 0 | +0.12 (11) | -2.25, bass |
| BS-RoFormer-SW (not shipped) | +2.72 (17) | +1.69 (14) | -0.08 (7) | +1.63 (14) | -7.24, drums |

Jamie also voted blind on 16 pairs, on laptop speakers. The SCNet bass won 2, tied 2 and lost none.

### Stem Fission for four stems

Use `./cipher stems song.wav --model fission-small --out parts` when you don't need guitar and piano separately. Small was faster than Cipher and improved 36 of 40 estimates. Large improved 39, but took 47 minutes. Neither replaces the default six stems.

![Median stem quality on ten MUSDB18 excerpts](charts/fission.png)

![Separation time on an M3 Max](charts/fission-time.png)

| Model | Vocals | Drums | Bass | Other | Time | Worst change vs. Cipher |
|---|---:|---:|---:|---:|---:|---|
| Cipher with SCNet | 12.74 | 7.95 | 4.87 | 4.86 | 39.33 s | |
| Stem Fission Small | 12.75 | 11.20 | 7.88 | 8.47 | 28.62 s | −1.09 dB drums |
| Stem Fission Large | 15.11 | 13.00 | 8.54 | 9.84 | 2843.16 s | −0.12 dB bass |

Median SDR in dB, higher is cleaner. Small won 9 of 10 clips on each stem. Large won all except one bass clip. Large gets “other” by subtracting the three estimates from the song. We counted Cipher's guitar and piano in “other” too.

[Benchmark](../research/stem_fission.py), December 29, 2026: every fifth MUSDB18-7 test excerpt in filename order, starting with the first. Ten 6.8-second clips with 3 seconds of silence after each. One timed run per model with cached weights, including model loading. No blind listening test.

We used [Meta's defaults](https://github.com/facebookresearch/stem-fission#quality-settings) (Small medium, Large highest) with [BF16 on the Mac GPU](https://x.com/pratikg/status/2137771314656199063). The linked Mac benchmark used medium for Large, not highest.

### Against the published claims

| Model | Claim | What we saw |
|---|---|---|
| Mel-Band RoFormer | [10.98 dB vocals](https://github.com/ZFTurbo/Music-Source-Separation-Training/blob/main/docs/pretrained_models.md) on a different test set | 11.4 dB on MUSDB18. In line. |
| Demucs 6-stem | No score. The authors say guitar is okay and piano has ["a lot of bleeding and artifacts"](https://github.com/facebookresearch/demucs#demucs-music-source-separation) | Agreed on piano. |
| SCNet small | [8.89 dB bass](https://github.com/ZFTurbo/Music-Source-Separation-Training/blob/main/docs/pretrained_models.md) on MUSDB18 | 7.9 dB alone in phrase-dj's test of 50 excerpts. Averaging it helps more than swapping it in. |

## Known problems

- **Horns and organ land in the vocals.** On instrumentals the RoFormer hears the lead as a voice. *So What*'s vocal stem went from -54 dB with Demucs to -20 dB. It can be a nice sample, but it isn't singing.
- **Some quiet vocals vanish.** On one MUSDB18 clip (*Motor Tapes - Shore*) the vocal stem is silent and scores 0.0 dB. All the RoFormers we tried miss it. DeFormer got 2.1 dB.
- **Demucs is archived.** The last push was April 2024. It still works, but nobody will fix it.
- **Slow.** About 40 s per minute of song on an M3 Max in November 2026, mostly the RoFormer. SCNet added about 6 s to a 69 s test.

## Tried and dropped

| What | When | Why |
|---|---|---|
| Demucs for vocals | until 2026-11-26 | 8.5 dB against 11.4 dB. |
| Leftover voice sent to the vocal stem | 2026-11 | Scored 0.2 dB worse on vocals. It goes to "other". |
| A second vocal pass | 2026-12 | No gain on 7 clips, and about 20 s more on a 69 s test. |
| [BS-RoFormer-SW](https://huggingface.co/ssmall256/mlx-audio-separator) | 2026-12 | The best drums we've heard, but one clip fell 7.24 dB, votes went 2 to 1, and the license is "unknown". |
| [DeFormer S](https://huggingface.co/facebook/DeFormer) | 2026-12 | 12 stems. On 7 clips drums gained 1.06 dB and vocals lost 0.67 dB. It took 248 s against our 27 s (the Mac was short on memory), and it's noncommercial. |
| SCNet large | 2026-11, phrase-dj | 8.20 dB bass against 7.94 dB, but needs 9 GB of GPU memory against 4.3 GB. |
| StemgenRT | 2026-11 and 12, phrase-dj | Made for live use. 4 to 6 dB worse than BS-RoFormer on every stem. |

## What to watch for

- **A replacement for Demucs** with guitar and piano, and a clear license. [Gaborformer](https://huggingface.co/sevagh/gaborformer) has a six-stem version and reports better piano than its first release. Untested here.
- **BS-RoFormer-SW's license.** If it's settled, test its drums on more than 19 clips.
- **[SubRoformer](https://arxiv.org/abs/2611.08130)**, if weights come out.

## Test a change

Use MUSDB18 test songs, since they come with the real stems. Score every stem, not only the one you're changing, and report how many clips got better and the worst drop. Then listen blind, at matched loudness. The full November report, with audio, is in [stems and beat grids](stems-and-grids.md).
