# Research

*Last scan 2026-12-26.*

**The short version:** run one script to see what's new since last time, add X and Reddit through an agent, then test the few things worth it. Write the verdict down here so we don't look twice.

## Run a scan

Once a month is plenty. It takes about three minutes.

1. **Scan.** This reads arXiv, Hugging Face, Hacker News and GitHub, and shows only what's new. It also flags changes to the projects we use.

   ```bash
   uv run --no-project python research/scan.py --save
   ```

2. **X and Reddit.** The scan ends with ready-made queries. Ask an agent with xpoz to run them with `getTwitterPostsByKeywords` and `getRedditPostsByKeywords`. New models often show up on X first, as an author's own post.
3. **Pick a few.** Use the checks below. Most of the list won't pass.
4. **Record it.** Add a line under "Leads" or "Decided", update the feature's deep dive, and commit `research/state.json` so the next scan starts from here.

To search for something new, edit `research/topics.toml`. To look further back, add `--days 90`.

## Is it worth testing?

- **Can we get it?** Open weights we can download, not a paid service or a paper with no code.
- **Can we ship it?** MIT, Apache-2.0 and CC BY are fine. Noncommercial or unknown licenses are for learning only.
- **Is it new, or a copy?** Hugging Face is full of the same model re-uploaded. The scan hides format conversions and puts models with no likes on one line.
- **Is the claim about music like ours?** Many scores come from piano, speech or a private test set.
- **Skip GitHub repos that offer paid apps for free**, such as DJ or audio software "for Windows". They show up in every scan, and they aren't safe to run.

## Test it

1. Use the same clips and scoring as the feature's deep dive, with Cipher as it is today as the baseline.
2. Tune on one half, then check on the other.
3. Report how many clips got better and the worst result, not only the average.
4. If the numbers are close, listen blind at matched loudness.
5. Keep the test script in `research/`.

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
| [S-KEY](https://huggingface.co/musetric/skey-onnx) | **Shipped** for [key](key-and-chords.md#key) | 2026-12-26 |
| [SCNet small](https://github.com/ZFTurbo/Music-Source-Separation-Training/releases/tag/v.1.0.6) | **Shipped** for [bass](stems.md) | 2026-12-26 |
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
| 2026-12-26 | All six sources, 60 days back | First run of the script. Seven leads above. |
| 2026-12-25 | X, Hugging Face, web | Ten or so models tested with phrase-dj. S-KEY and SCNet shipped. |
| 2026-11-26 | Web | Beat grids, for phrase-dj. Led to beatgrid and Beat This!. |
| 2026-11-25 | Web | Live stem separation, for phrase-dj. |
