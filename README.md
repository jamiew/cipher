# Cipher

![Cipher: one waveform splits into six colored ribbons](docs/cipher-banner.jpg)

Turn a recording into a sample pack on your computer. Cipher separates vocals, drums, bass, guitar, piano and other sounds. Listen to each part, trim loops on the beat and export WAVs or a [Digitakt pack](docs/digitakt.md).

## What runs locally

Dates show when Cipher added each tool.

- **Vocals:** [Mel-Band RoFormer](https://huggingface.co/KimberleyJSN/melbandroformer) isolates the voice first (Nov 26, 2026).
- **Instruments:** [Demucs 6-stem](https://github.com/facebookresearch/demucs) separates drums, bass, guitar, piano and other sounds (May 14, 2026). [SCNet small](https://github.com/ZFTurbo/Music-Source-Separation-Training/releases/tag/v.1.0.6) refines the bass (Dec 26, 2026).
- **Four stems instead of six:** [Stem Fission Small or Large](https://huggingface.co/facebook/stem-fission) keeps guitar and piano in “other.” Opt in with [the CLI](docs/cli.md#stems) (Dec 29, 2026).
- **Tempo and beats:** [beatgrid](https://github.com/tha23rd/beatgrid) handles steady tempos. [Beat This!](https://github.com/CPJKU/beat_this) follows timing changes (both Nov 26, 2026).
- **Key:** [S-KEY](https://huggingface.co/musetric/skey-onnx) estimates the song’s key (Dec 26, 2026).
- **Chords and sections:** Cipher compares pitch patterns with [librosa](https://github.com/librosa/librosa), without a trained model (May 14, 2026).
- **MIDI per stem:** [Basic Pitch](https://github.com/spotify/basic-pitch) transcribes notes and chords (May 14, 2026, per stem since Jul 13, 2026).
- **Bass MIDI:** [pYIN](https://librosa.org/doc/0.11.0/generated/librosa.pyin.html) follows the bass one note at a time (May 14, 2026).
- **Multitrack MIDI:** [Dettato](https://huggingface.co/kobimusic/dettato) transcribes the whole mix into separate instrument and drum tracks (Dec 25, 2026).
- **Lyrics:** [WhisperKit](https://github.com/argmaxinc/argmax-oss-swift) picks a [Whisper model](https://huggingface.co/argmaxinc/whisperkit-coreml) for your Mac and transcribes the vocals (optional, May 14, 2026).

## Quick start

Use a recording you own or have permission to process. Analysis runs locally. The first run downloads the models it needs, which can take several gigabytes. Links contact the source site and its audio host.

**Desktop:** install the [build prerequisites](docs/desktop.md#first-launch), then open the [release for your platform](https://github.com/jamiew/cipher/releases). The launcher installs Python and the audio libraries on first use. This README describes the latest source, which may include features not in the release.

**From source (macOS or Linux):** install [uv](https://docs.astral.sh/uv/) and the same [build prerequisites](docs/desktop.md#first-launch). From the repository root:

```bash
uv sync --locked
uv run python serve.py
```

Open [127.0.0.1:8765](http://127.0.0.1:8765) in your browser. For a separate window, run `./app.sh` instead.

1. Drop an audio file on the library page or paste a YouTube link or an [Evan Roth PD2027](https://pd2027.evan-roth.com/browse/) recording page with playable audio. Pick **quick** for your first run.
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
