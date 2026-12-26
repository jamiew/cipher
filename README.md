# Cipher

Paste a YouTube link and Cipher splits the song into stems, finds its key, chords and lyrics, and cuts a set of samples from every part.

![Cipher demo](docs/demo.gif)

## Quick start

**Desktop app:** download the build for your OS from [Releases](https://github.com/jamiew/cipher/releases) and open it. The first launch downloads Python and the audio libraries, about 1 GB.

**From source:** you need [uv](https://docs.astral.sh/uv/). The scripts are for macOS and Linux.

Until Pillow releases its ImageMath security fix, Cipher builds a patched revision from source. You need a C compiler, JPEG and zlib headers. On macOS install the Xcode command line tools and `brew install jpeg-turbo`. On Debian or Ubuntu use `sudo apt install build-essential libjpeg-dev zlib1g-dev`. On Windows use MSVC, run `vcpkg install zlib:x64-windows-static-md libjpeg-turbo:x64-windows-static-md`, and set `ZLIB_ROOT` and `JPEG_ROOT` to vcpkg's `installed\x64-windows-static-md` folder. If zlib's library is named `libzs.lib` there, copy it to `zlib.lib`.

```bash
./serve.sh                     # opens http://127.0.0.1:8765 in your browser
./app.sh                       # or the same UI in its own window
```

1. Paste a YouTube link, click **Choose file**, or drop an audio file on the box. An empty library also suggests a few songs to try.
2. The job page shows progress, then opens the report. A song takes about 2-4 minutes, most of it separating the vocals.
3. Like a part? Click **+ samples** on a stem or **+ similar** on a sample to cut more. **whole stem** cuts all of it, and **Cut Samples at Playhead** cuts right where the stem is playing. New samples show up in place. Select one and its other versions and Similar matches light up. **Analyze Again** keeps your starred, trimmed and chained samples as the older version (v1) and cuts a new version of each starred one.
4. On **samples**, star the ones you like. Drag the handles under the player to trim a sample while it loops. Handles snap to beats, hits and zero crossings. Hold Option to move one freely, and use the arrow keys to nudge it (Shift for a 16th note, Shift + Option for 1 ms). Pick **Chain** in the trim bar to turn a sample into a Digitakt sample chain: 4 to 64 equal slices, or your own cues (C at the playhead, double-click, or **Beats** and **Hits**). Click a piece or press 1 to 9 to hear it, and **↓ Chain** downloads the WAV.
5. **Dig** (D) cuts a random part of the song nobody has sampled yet and plays it. Drop a dead end with X: the next sample plays, and Dig won't go back there.
6. The bar at the top of every page gets you back, to **samples** across every song, and to **digitakt** packs.

### Pick a profile

Choose one next to the link box, or pass `--profile`.

- **standard** (default) adds lyrics and MIDI for each stem.
- **quick** skips both.
- **full** also writes one MIDI file with every instrument and the drums on separate tracks.

Tick **Old record** for a crackly transfer. Cipher takes off clicks and hiss first, and saves them as a Crackle stem. The song's page suggests it when a recording sounds old.

## Command line

```bash
./analyze.sh "https://www.youtube.com/watch?v=..."     # analyze a link or a file into your library
./cipher stems song.wav --only vocals,bass --out parts # just the stems
./cipher midi song.mp3 --split --out performance       # just the MIDI
./cipher chords song.wav --out harmony                 # just the key and chords
./cipher --help --json                                 # every command, for scripts and agents
```

`./cipher` answers in JSON. The [command line guide](docs/cli.md) has every command.

To change songs already in your library:

```bash
./chop.sh <song>                                       # re-cut one song's samples
uv run python more_samples.py <song> more --stem bass  # cut a few more from one stem
uv run python more_samples.py <song> dig               # cut one random unexplored window
uv run python notes.py --all                           # name the note of every drum hit and stab
uv run python refresh_samples.py --all                 # re-cut every song
```

## What's inside

| Part | Uses |
|---|---|
| [Stems](docs/stems.md) | [Mel-Band RoFormer](https://huggingface.co/KimberleyJSN/melbandroformer) for vocals, [Demucs](https://github.com/facebookresearch/demucs) for the rest, [SCNet](https://github.com/ZFTurbo/Music-Source-Separation-Training) to improve bass |
| [Beat grid](docs/beat-grid.md) | [beatgrid](https://github.com/tha23rd/beatgrid) and [Beat This!](https://github.com/CPJKU/beat_this) |
| [Key and chords](docs/key-and-chords.md) | [S-KEY](https://huggingface.co/musetric/skey-onnx) for key, [librosa](https://github.com/librosa/librosa) for chords |
| [MIDI](docs/midi.md) | [Dettato](https://huggingface.co/kobimusic/dettato) and [basic-pitch](https://github.com/spotify/basic-pitch) |
| [Lyrics](docs/lyrics.md) | [WhisperKit](https://github.com/argmaxinc/argmax-oss-swift) |
| [Old records](docs/old-records.md), [samples](docs/samples.md) | Our own code |

Each page says how well it works, what we tried before and what to watch for. The models download on first use and run on your computer.

## Optional extras

`./cipher doctor` shows which of these you have.

- **Lyrics:** `brew install whisperkit-cli`. Its speech model is about 1.6 GB.
- **Tighter loops:** `brew install rubberband`. Without it, loops get one even stretch and drum hits sound a little softer.
- **Send samples to a Digitakt:** `brew install elektroid`. See [Digitakt packs](docs/digitakt.md).

## Where things go

- `media/` holds downloaded audio.
- `analysis/<song>/` holds the report, stems, MIDI and samples.
- `exports/<pack>/` holds Digitakt packs and their zips.
- The desktop app keeps all three in its own folder ([where](docs/desktop.md)).

## More

[All docs](docs/README.md) · [Desktop app](docs/desktop.md) · [Digitakt packs](docs/digitakt.md) · [Finding new models](docs/research.md) · [What's next](PLAN.md) · [Changelog](CHANGELOG.md)

Working on Cipher? Run `make check` for lint, types and tests.
