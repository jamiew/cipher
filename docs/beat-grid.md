# Beat grid

*Last checked 2026-12-26.*

**The short version:** Cipher runs two beat trackers and keeps the better fit for each song. beatgrid suits steady, programmed music, and Beat This! suits live bands that drift. Beats are tight. Finding bar 1 is still the weak spot.

## What we use now

1. **[beatgrid](https://github.com/tha23rd/beatgrid)** fits one exact tempo, or a few. Pinned to commit `ae25ffb`.
2. **[Beat This!](https://github.com/CPJKU/beat_this)** ([paper](https://arxiv.org/abs/2407.21658), 78 MB `final0` weights, pinned to `b95c8ab`) places every beat on its own. Its beats land about 7.6 ms late, so Cipher moves them earlier and smooths them.
3. When 85% of the beats agree within 25 ms, Cipher keeps beatgrid's. Otherwise it keeps Beat This!'s.

This came from [phrase-dj's grid benchmark](https://github.com/evanroth/phrase-dj/pull/9). `analysis.json` says which one won, in `grid`.

## How well it works

"Right" here means within 15 ms of djay Pro 5's grid. That's about where two drum hits start to sound doubled. djay isn't always right, so treat it as a yardstick.

![Every grid method against djay](stems-and-grids/grid-all.png)

| 1,171 songs, phrase-dj, Nov 2026 | Beats within 15 ms | Bar 1 right |
|---|---:|---:|
| beatgrid, variable tempo, folded | 86.2% | 59.9% |
| **Both trackers combined** | **80.6%** | **61.8%** |
| Beat This!, shifted and smoothed | 79.2% | 62.3% |
| Mixxx beat map | 73.9% | not tried |
| essentia degara | 67.2% | not tried |
| librosa | 1.2% | 4.6% |

beatgrid wins overall because most of those songs are steady. On songs that drift 3 to 8%, the combination gets 69% and beatgrid gets 38%. Cipher's own version scored 77% on 120 of these songs, against 46% for what it used before.

In December we tried newer trackers on 36 short clips:

![Beats within 15 ms, 36 clips](charts/beat-trials.png)

| 36 clips, Dec 2026, median | F1 at 15 ms | F1 at 30 ms | Bars right |
|---|---:|---:|---:|
| **Cipher** | **93.7%** | **100%** | **25 of 36** |
| Beat This! alone | 68.2% | 96.2% | 23 of 36 |
| [Explore This!](https://github.com/CPJKU/explore_this) | 55.2% | 86.0% | 24 of 36 |

### Against the published claims

| Model | Claim | What we saw |
|---|---|---|
| Beat This! | 89.1% beat F1 and 78.3% downbeat F1 on GTZAN, [within 70 ms](https://arxiv.org/abs/2407.21658) | 70 ms is loose for loops. At 15 ms it drops to 68% before our fixes. |
| beatgrid | [73% of DJ-corrected tracks](https://github.com/tha23rd/beatgrid#accuracy) need no edits at 10 ms | 94 to 98% of beats within 15 ms on dance, hip hop and drum & bass, and 42 to 53% on live bands. |

## Known problems

- **Bar 1 is wrong on about 2 songs in 5.**
- **Half and double time.** Tempos are folded into 72 to 180 BPM, so a slow song can come out doubled.
- **4/4 only.** Songs in 3/4 or 6/8 get wrong bars.
- **Some beats sit off the drum hit.** Sample cuts look for the real hit nearby, see [samples](samples.md).

## Tried and dropped

| What | When | Why |
|---|---|---|
| librosa's beat tracker | until 2026-11-26 | 1.2% of beats within 15 ms. It also crashed on some songs. |
| Moving every beat onto the nearest drum hit | 2026-10-29 to 2026-11-26 | It fixed librosa's lateness, but cut the new grid from 77% to 59%. |
| Guessing bar 1 from the loudest beat | until 2026-11-26 | Right on 1 song in 10. |
| Mixxx and essentia | 2026-11, phrase-dj | Behind on accuracy, neither finds bar 1, and their licenses (GPL, AGPL) don't suit us. |
| Explore This! | 2026-12 | Less accurate. Moving it 9 ms earlier only got it to 62% on half the clips. |
| [Sonata Cadence](https://huggingface.co/mehmetcanwt/sonata-cadence), [diffusion tracker](https://github.com/fosfrancesco/md_beat_this) | 2026-12 | Neither beat our bars (7 of 10 songs, against 8 of 10). Both are noncommercial. |

## What to watch for

- **Better bar 1.** Letting Beat This! or Explore This! pick bar 1 for Cipher's beats got 26 of 36 instead of 25. Too small to ship, but the right direction.
- **[Beat This! Live](https://arxiv.org/abs/2611.34277)** tracks in real time, so it matters more to phrase-dj.
- **[GlobalTap](https://arxiv.org/abs/2611.11137)**, a public test set of music from around the world. We need one, because djay Pro 6 encrypts its grids and our yardstick is stuck on version 5.

## Test a change

Score at 15 ms, not the 70 ms that papers use. Keep steady and live music separate, and count bar 1 on its own. The full report is in [stems and beat grids](stems-and-grids.md).
