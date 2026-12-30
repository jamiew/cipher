# Research

*Last scan 2026-12-26.*

`uv run --no-project python research/scan.py` searches arXiv, Hugging Face, Hacker News and GitHub. Add `--save` to remember those results. Run the printed X and Reddit queries separately. Search terms live in `research/topics.toml`.

## Leads

Found but not tested.

| What | For | Why it's interesting | Catch |
|---|---|---|---|
| [LvW-DeCrackle](https://huggingface.co/Lucasgitguy-co/LvW-DeCrackle) | [old records](old-records.md) | Made for crackle and hiss, Apache-2.0 | Missed its own quality target |
| [Gaborformer](https://huggingface.co/sevagh/gaborformer) | [stems](stems.md) | Six stems with guitar and piano, a possible Demucs replacement | Check the license |
| [verso-lyrics-qwen3-asr](https://huggingface.co/tensorkelechi/verso-lyrics-qwen3-asr) | [lyrics](lyrics.md) | Made for sung words | Brand new, no users yet |
| [Overtone](https://huggingface.co/mrfakename/overtone) | [old records](old-records.md) | Popular, small, Apache-2.0 | Built for bad MP3s, not records |
| [Notra](https://huggingface.co/cyfrit/notra-1) | [MIDI](midi.md) | Whole-band MIDI | Large, custom license |
| [GlobalTap](https://arxiv.org/abs/2611.11137) | [beat grid](beat-grid.md) | A public test set to replace djay's grids | Loose, tapped timing |
| [SubRoformer](https://arxiv.org/abs/2611.08130) | [stems](stems.md) | A new take on the model family we use | Paper only, as far as we've seen |

## Decided

The numbers are in each deep dive.

| What | Verdict | Date |
|---|---|---|
| [Stem Fission](https://huggingface.co/facebook/stem-fission) | Optional [four-stem CLI models](stems.md#stem-fission-for-four-stems), Small and Large | 2026-12-29 |
| [S-KEY](https://huggingface.co/musetric/skey-onnx) | Integrated for [key](key-and-chords.md#key) | 2026-12-26 |
| [SCNet small](https://github.com/ZFTurbo/Music-Source-Separation-Training/releases/tag/v.1.0.6) | Integrated for [bass](stems.md) | 2026-12-26 |
| [Dettato](https://huggingface.co/kobimusic/dettato) | **Shipped** for [MIDI](midi.md) | 2026-12-25 |
| [BS-RoFormer-SW](https://huggingface.co/ssmall256/mlx-audio-separator) | On hold: great drums, unknown license | 2026-12-26 |
| [SheetSage2](https://huggingface.co/m-a-p/SheetSage2) | On hold: better chords, noncommercial | 2026-12-26 |
| [LinkSeg](https://huggingface.co/elicwhite/linkseg-7c-onnx) | On hold: cleaner sections, unreliable names | 2026-12-26 |
| [Breakbone](https://huggingface.co/seandearnaley/breakbone) | On hold: needs listening, custom license | 2026-12-26 |
| [DeFormer](https://huggingface.co/facebook/DeFormer) | No: slow, weaker vocals, noncommercial | 2026-12-26 |
| [Explore This!](https://huggingface.co/jenila-ai/explore-this-final0-onnx) | No: beats less accurate than ours | 2026-12-26 |
| [Sonata Cadence](https://huggingface.co/mehmetcanwt/sonata-cadence) | No: no better at bars, noncommercial | 2026-12-26 |
| [Keysh](https://huggingface.co/dmckean44/keysh) | No: no better than S-KEY, noncommercial | 2026-12-26 |
| [PHRASER](https://huggingface.co/TuneyCompany/phraser) | No: found 1 of 3 cues on the one song tried, noncommercial | 2026-12-26 |
| [dettato.cpp](https://github.com/hidude562/dettato.cpp) | Not yet: slower on a short clip | 2026-12-25 |
| [MuScriptor](https://huggingface.co/MuScriptor/muscriptor-large) | Replaced by Dettato | 2026-12-25 |

## Scan log

| Date | Covered | What came of it |
|---|---|---|
| 2026-12-26 | Four automated sources, plus X and Reddit queries | First scan. Seven leads above. |
| 2026-12-25 | X, Hugging Face, web | Tests with phrase-dj led to S-KEY and SCNet integration the next day. |
| 2026-11-26 | Web | Beat grids, for phrase-dj. Led to beatgrid and Beat This!. |
| 2026-11-25 | Web | Live stem separation, for phrase-dj. |
