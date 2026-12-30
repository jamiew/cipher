# Cipher

![Cipher and Hato, a pigeon carrying a record across six colored ribbons](docs/cipher-banner.jpg)

**Sampling and song analysis toolkit.** Give Cipher a file or a YouTube link. Listen to the drums, bass, vocals, guitar, piano and everything else separately.

Cut loops and one-shots, slice them into beats and export WAVs or a [Digitakt pack](docs/digitakt.md).

## What you get from a song

| Feature | Model or tool | Added |
|---|---|---|
| [Stem separation](docs/stems.md) | [Demucs](https://github.com/facebookresearch/demucs) for instruments | May 14, 2026 |
| | [Mel-Band RoFormer](https://huggingface.co/KimberleyJSN/melbandroformer) for vocals | Nov 26, 2026 |
| | [SCNet small](https://github.com/ZFTurbo/Music-Source-Separation-Training/releases/tag/v.1.0.6) blended with Demucs for bass | Dec 26, 2026 |
| | [Stem Fission Small or Large](https://huggingface.co/facebook/stem-fission) for [four stems](docs/cli.md#stems) instead of six | Dec 29, 2026 |
| [Beat grids](docs/beat-grid.md) | [beatgrid](https://github.com/tha23rd/beatgrid) and [Beat This!](https://github.com/CPJKU/beat_this) | Nov 26, 2026 |
| [Key detection](docs/key-and-chords.md#key) | [S-KEY](https://huggingface.co/musetric/skey-onnx) | Dec 26, 2026 |
| [Chords and sections](docs/key-and-chords.md) | [librosa](https://github.com/librosa/librosa) pitch analysis | May 14, 2026 |
| [MIDI](docs/midi.md) | [pYIN](https://librosa.org/doc/0.11.0/generated/librosa.pyin.html) for bass | May 14, 2026 |
| | [Basic Pitch](https://github.com/spotify/basic-pitch) for notes and chords | May 14, 2026 (per stem July 13) |
| | [Dettato](https://huggingface.co/kobimusic/dettato) for the full mix, including drums | Dec 25, 2026 |
| [Lyrics](docs/lyrics.md) | [Whisper](https://huggingface.co/argmaxinc/whisperkit-coreml) via [WhisperKit](https://github.com/argmaxinc/argmax-oss-swift) on macOS | May 14, 2026 |

It all runs on your computer. [Sample cutting](docs/samples.md) uses beat positions and drum hits, not a trained model.

## Quick start

Use recordings you own or have permission to process. The first run downloads several GB of models.

**Desktop:** install the [build prerequisites](docs/desktop.md#first-launch), then open the [release for your platform](https://github.com/jamiew/cipher/releases). The launcher installs Python and the audio libraries on first use. This README describes the latest source, which may include features not in the release.

**From source (macOS or Linux):** install [uv](https://docs.astral.sh/uv/) and the same [build prerequisites](docs/desktop.md#first-launch). From the repository root:

```bash
uv sync --locked
uv run python serve.py
```

Open [127.0.0.1:8765](http://127.0.0.1:8765) in your browser. For a separate window, run `./app.sh` instead.

1. Drop an audio file on the library page or paste a YouTube link. Pick **quick** for your first run.
2. Play a stem in the report. Choose **More → Cut More Samples**, or try **Dig** for an unexplored part.
3. Star a sample and drag the handles while it loops. Hold Option or Alt to skip beat and hit snapping.
4. **WAV** downloads the original cut. To export your trims, open **Digitakt Packs**, choose **Add Starred**, then **Build Pack**.

![Waveforms cut into samples and arranged on a sampler](docs/cipher-sampler.jpg)

### Pick a profile

Choose one next to the link box, or pass `--profile`.

- **Quick** separates stems and cuts samples. It also writes bass MIDI when a bass stem is available.
- **Standard** (default) adds Basic Pitch MIDI for pitched stems and lyrics if WhisperKit is installed.
- **Full** also runs Dettato on the mix to put detected instruments and drums on separate MIDI tracks.

Tick **Old record** for a crackly transfer. Cipher takes off clicks and hiss first, and saves them as a Crackle stem. The song's page suggests it when a recording sounds old.

## Command line

```bash
./analyze.sh song.wav --profile quick                  # add a recording to your library
./cipher stems song.wav --only vocals,bass --out parts # just the stems
./cipher midi song.mp3 --split --out performance       # just the MIDI
./cipher chords song.wav --out harmony                 # just the key and chords
./cipher --help --json                                 # file command schemas and utility examples
```

`./cipher` answers in JSON. The [command line guide](docs/cli.md) has every command.

Use **Analyze Again** to keep starred, trimmed and chained samples. `./chop.sh SONG` replaces the sample folder instead.

See [model licenses and benchmarks](docs/README.md) for accuracy, trade-offs and alternatives.

## Optional extras

`./cipher doctor` shows which of these you have.

- **Lyrics on macOS:** `brew install whisperkit-cli`. The model varies by Mac.
- **Digitakt loops:** `brew install rubberband` to align individual bars. Without it, Cipher stretches the loop evenly.
- **Send samples to a Digitakt:** `brew install elektroid`. See [Digitakt packs](docs/digitakt.md).

## Where things go

- `media/` holds downloads and files imported through the app.
- `analysis/<song>/` holds the report, MIDI and samples. Stems live under `analysis/stems/`.
- `exports/` holds each Digitakt pack folder and its ZIP side by side.
- The desktop app keeps all three in its own folder ([where](docs/desktop.md)).

## More

[All docs](docs/README.md) · [Desktop app](docs/desktop.md) · [Digitakt packs](docs/digitakt.md) · [Finding new models](docs/research.md) · [What's next](PLAN.md) · [Changelog](CHANGELOG.md)

**Contributing:** run `make check` before opening a PR. Use generated audio in tests. Leave recordings, song names, reports, local settings and model weights out of Git. For bugs, include your OS, the command or steps and the error without personal paths.

**License:** [MIT](LICENSE) for Cipher's code. [Third-party models and libraries](docs/README.md) have their own terms. The license does not grant rights to recordings or samples.
