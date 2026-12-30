# Samples

*Last checked 2026-12-29.*

Cipher uses hand-written rules to pick drum hits, loops and phrases. Expect roughly 20 to 30 cuts, fewer for short recordings or quiet stems. Use **Dig** to try an unexplored part or **More → Cut More Samples** on a stem.

The trim bar plays a region of the stem, up to 64 seconds. **WAV** downloads the original cut. To keep a trim, star the sample and [build a pack](digitakt.md).

## How well it works

| Measured on our songs, Nov 2026 | Before | After |
|---|---:|---:|
| Drum loops that clip their first hit | 60% | 5% |
| Drum loops more than 3 ms off their length | 67% | 12% |
| Double hits at the loop point | 40% | 14% |

Before trimming to the next hit, 72% of one-shot drums caught the front of the following sound.

## Tried and dropped

| What | When | Why |
|---|---|---|
| Cutting everything: every beat, bar, hit and loop | May to Oct 2026 | Thousands of files per song that nobody could go through. |
| Three competing strategies, compared by a script | May to Nov 2026 | We kept `musical` and removed `phrase` and `onset-snap`. All three hit the attack equally well, and all missed vocal starts about a third of the time until vocal cuts got their own rule. |
| A rating game and a model trained on the votes | May to Oct 2026 | An early version mostly learned that longer is better, and the votes got lost once. Stars, trims and drops replaced it. |
| About 12 samples per song | Oct 2026 | Too few. Doubled a week later. |

## What to watch for

- **Search by sound or words.** [CLAP](https://huggingface.co/laion/clap-htsat-unfused) puts sounds and text in the same space, so "snappy 808 snare" could find one. It's on the [plan](../PLAN.md).
- **Splitting the drum kit.** [Breakbone](https://huggingface.co/seandearnaley/breakbone) makes eight drum stems, such as kick, snare and hats. We tried it on three clips and haven't judged it by ear.
