# Key, chords and sections

*Last checked 2026-12-29.*

**The short version:** the key now comes from S-KEY, a tiny model that agrees with djay Pro twice as often as our old method. Chords and song sections still use simple signal processing, and both have room to improve.

## Key

Cipher uses a 330 KB [ONNX version](https://huggingface.co/musetric/skey-onnx) of Deezer’s [S-KEY](https://github.com/deezer/skey) to pick one of 24 major and minor keys. For silence, clips under a second or unavailable weights, it compares the recording’s pitch mix with major and minor profiles instead.

![Songs whose key matches djay Pro's](charts/key.png)

| 50 songs from one library, Dec 2026 | Same key as djay | Same or closely related |
|---|---:|---:|
| **S-KEY** | **37** | **45** |
| Pitch profiles (before) | 18 | 30 |

- S-KEY matched 19 more songs overall. In a separate 30-song test, phrase-dj saw 22 matches against 14.
- "Closely related" means the relative key or a fifth away, which still mixes well.
- djay's label isn't a human's. Some misses may be djay's.

The [paper](https://arxiv.org/abs/2501.12907) reports 72.1% against 53.4% for pitch profiles on 5,489 songs. Its MIREX score gives partial credit for related keys, so it isn't directly comparable to our exact matches.

**Don't read `confidence` as a percentage.** S-KEY's winner usually scores only 0.05 to 0.10, because of [how its scores are scaled](https://huggingface.co/musetric/skey-onnx). The old method gave numbers near 0.8. Use the order of `alternatives` instead.

**Known limits:** one key per song, so key changes are missed. Modes like Dorian come out as major or minor.

## Chords

No model. Cipher measures how strongly each of the 12 notes sounds, then picks the closest of 24 major and minor triads.

- On four generated exercises it was right 97 to 98% of the time. Those are clean chords, so expect less from real songs.
- **Only major and minor.** Sevenths, suspended and diminished chords become the nearest triad.
- **Always an answer.** It names a chord even over a drum break.

## Sections

Cipher asks librosa for eight sections and labels them A through H in time order. The report groups shared chord progressions separately. If segmentation fails, there are no section labels.

| Six joined-up songs with 18 known joins, Dec 2026 | Joins found | Extra cuts | F1 |
|---|---:|---:|---:|
| Cipher | 10 | 32 | 33% |
| [LinkSeg](https://huggingface.co/elicwhite/linkseg-7c-onnx) | 10 | 14 | 48% |

Always cutting 8 sections is why Cipher has so many extra cuts.

## Tried and dropped

| What | When | Why |
|---|---|---|
| Pitch profiles for key | until 2026-12-26 | 18 of 50 against 37. Kept as the fallback. |
| [Keysh](https://huggingface.co/dmckean44/keysh) | 2026-12 | 6 of 10, the same as S-KEY, and noncommercial. It names intro and outro keys separately. |
| [Sonata Cadence](https://huggingface.co/mehmetcanwt/sonata-cadence) | 2026-12 | 7 of 10 for key, but only tested on 10 songs, and noncommercial. |
| [SheetSage2](https://huggingface.co/m-a-p/SheetSage2) | 2026-12 | 100% on the generated chords and it knows sevenths. Noncommercial, so it's on hold. |
| LinkSeg | 2026-12 | Cleaner cuts and real section names, but the names were guesses on our songs. Worth another look (CC BY 4.0). |

## What to watch for

- **Try S-KEY on the song minus vocals.** Its [model card](https://huggingface.co/musetric/skey-onnx) recommends the instrumental. We feed it the full mix.
- **A chord model we can ship.** The [chord-recognition tag](https://huggingface.co/models?other=chord-recognition) is busy, mostly with noncommercial or unproven models.
