# Samples

*Last checked 2026-12-26.*

**The short version:** Cipher cuts 20 to 30 samples per song with hand-written rules, then you ask for more where you like something. We used to cut thousands and train a model on votes. Fewer, better cuts won.

## What we use now

- **Drums:** up to 10 hits that sound different from each other, and up to 2 two-bar grooves.
- **Every other stem:** up to 4 phrases. Parts that repeat come first. Vocals are cut at the silences between lines.
- **Bleed is skipped.** A stem more than 20 dB quieter than the loudest one isn't sampled.
- **Cuts start just before the hit**, 1 to 3 ms early, even when the beat grid is slightly off. Early sounds better than late.
- **Loops repeat cleanly.** The end blends into the audio just before the start, and drum hits stop before the next hit begins.
- **Notes on hits:** a drum hit or stab gets a note name only when its pitch is steady. Most snares and hats get none, on purpose.

The settings are at the top of `chop_strategies.py`, `chop.py`, `attacks.py` and `notes.py`.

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
