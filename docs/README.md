# Cipher's docs

What Cipher uses, how well it works, and what we tried and dropped. The [README](../README.md) covers how to use it.

| Feature | What we use now | License | Runs in | Deep dive |
|---|---|---|---|---|
| Vocal stem | [Mel-Band RoFormer](https://huggingface.co/KimberleyJSN/melbandroformer) | MIT | `separate.py` | [stems](stems.md) |
| Optional four stems | [Stem Fission Small and Large](https://huggingface.co/facebook/stem-fission) | MIT | `separate.py` | [stems](stems.md) |
| Other stems | [Demucs 6-stem](https://github.com/facebookresearch/demucs), plus [SCNet small](https://github.com/ZFTurbo/Music-Source-Separation-Training/releases/tag/v.1.0.6) for bass | MIT | `separate.py`, `scnet.py` | [stems](stems.md) |
| Beat grid | [beatgrid](https://github.com/tha23rd/beatgrid) and [Beat This!](https://github.com/CPJKU/beat_this) | Apache-2.0, MIT | `beats.py` | [beat grid](beat-grid.md) |
| Key | [S-KEY](https://huggingface.co/musetric/skey-onnx) | MIT | `analyze.py` | [key and chords](key-and-chords.md) |
| Chords, sections | [librosa](https://github.com/librosa/librosa) pitch features, no model | ISC | `analyze.py` | [key and chords](key-and-chords.md) |
| MIDI per stem | [basic-pitch](https://github.com/spotify/basic-pitch), and pYIN for bass | Apache-2.0, ISC | `analyze.py` | [MIDI](midi.md) |
| Multitrack MIDI | [Dettato](https://huggingface.co/kobimusic/dettato) | Apache-2.0 | `midi_export.py` | [MIDI](midi.md) |
| Lyrics | [WhisperKit](https://github.com/argmaxinc/argmax-oss-swift) | MIT | `analyze.py` | [lyrics](lyrics.md) |
| Old records | FFmpeg's `adeclick` and `afftdn` filters, no model | LGPL/GPL | `old_record.py` | [old records](old-records.md) |
| Samples | Our own cutting rules, no model | ours | `chop_strategies.py`, `chop.py` | [samples](samples.md) |

Reference: [command line](cli.md) · [desktop app](desktop.md) · [Digitakt packs](digitakt.md)

Looking for something better: [research](research.md) has the repeatable search, what it found and what we decided.

## Keep these current

- **Changed a model or a setting that came from a test?** Update its deep dive in the same PR: what we use, the numbers, and a dated line under "Tried and dropped" saying why the old one went.
- **Tried something and passed?** Write that down too, with the numbers. It saves the next person the same afternoon.
- **Say how it was measured:** what audio, how many clips, what counts as right, and the date. Don't mix numbers from different tests in one table.
- **Keep the test script** in `research/`. The November 2026 benchmark scripts weren't kept, so nobody can rerun them.
- **Keep private song names out.** MUSDB18 and public domain titles are fine.

## Ideas we closed

| Idea | When | What happened |
|---|---|---|
| Rating game and a model trained on votes | Oct 2026 | Removed. See [samples](samples.md#tried-and-dropped). |
| Native SwiftUI app ([#1](https://github.com/jamiew/cipher/pull/1)) | Dec 2026 | Closed. The web app in a native window stays. |
| "Sonic Cipher" rebrand ([#5](https://github.com/jamiew/cipher/pull/5)) | Dec 2026 | Closed. |
| Homebrew formula ([#11](https://github.com/jamiew/cipher/pull/11)) | Dec 2026 | It worked, but Cipher isn't going public. |
| MCP server ([#15](https://github.com/jamiew/cipher/pull/15)) | Dec 2026 | It worked, but we don't work that way yet. Agents use the [command line](cli.md). |
| Desktop builds in CI | Dec 2026 | Mac and Windows runners were most of the CI bill. [Build by hand](desktop.md#build-and-release) instead. |
