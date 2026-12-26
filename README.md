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

**Or use the CLI:**

```bash
./analyze.sh "https://www.youtube.com/watch?v=..."   # analyze a link
./analyze.sh path/to/song.mp3                        # or a local file
./chop.sh <song>                                     # re-cut one song's samples
uv run python more_samples.py <song> more --stem bass  # cut a few more from one stem
uv run python more_samples.py <song> dig             # cut one random unexplored window
uv run python notes.py --all                         # name the note of every drum hit and stab
uv run python refresh_samples.py --all               # re-cut every song
make check                                           # lint, format, type and test checks
```

Both take a profile: pick it next to the link box, or pass `--profile`.

- **standard** (default) adds lyrics and MIDI for each stem.
- **quick** skips both.
- **full** adds [Dettato](https://github.com/kobimusic/dettato). Download `mix_dettato.mid` from the report’s MIDI section for separate instrument and drum tracks at the detected tempo. Notes keep their original timing.

### Old records

Tick **Old record** next to the link box or on a song's page, or pass `--old-record`. Cipher takes off clicks and hiss before separating, so they don't end up in the drum stem. What it took off becomes a Crackle stem, so you can mix it back in. When a recording sounds like an old transfer, the song's page suggests the mode. It never turns on by itself.

```bash
./cipher inspect transfer.mp3                                # look for "old_record_likely": true
./cipher stems transfer.mp3 --old-record --out parts         # six stems plus crackle.wav
./cipher analyze transfer.mp3 --old-record --out session     # full report and samples
echo '{"input":"transfer.mp3","out":"parts","only":"drums","old_record":true}' | ./cipher stems --json -
```

## File names

Every sample you download or export is named so you can trace it back to its recording:

`{performer} - {title} - {stem} {loop|one-shot|phrase} {bars}bar {bpm}bpm {key} {start}-{end} [{recording id}].wav`

For example, `Bob Dylan - Lay, Lady, Lay - drums loop 2bar 89bpm Amaj 61.30-66.69 [abcDEF12345].wav`. Start and end are seconds in the original recording. A one-shot shows its note instead of bars. Anything Cipher doesn't know is left out.

- The recording ID is the YouTube ID, or a one-word ID with a digit in brackets at the end of your own file's name, like `Song [DAHR-1234].mp3`. For your own files, put `Performer - Title` in the name too.
- Stem and MIDI downloads follow the same pattern without a time range.
- Files inside `analysis/` keep short names, because saved stars and trims point at them. In `./cipher analyze` output, each sample's `filename` is its full name.

## Inspect a recording or MIDI file

`./cipher inspect song.wav` reads the header for duration in seconds, sample rate and channels, and listens to a minute of it to set `old_record_likely`. It supports formats readable by libsndfile, not video. `./cipher inspect song.mid` lists track numbers you can pass to `midi --tracks`. Neither runs a model or creates files. The JSON response has `out: null` and one entry in `samples`. Use each command's `required` list in `./cipher --help --json` rather than the legacy top-level export defaults.

## Key and chord changes

`./cipher chords song.wav --out harmony` finds the key and chords without separating stems. Read `samples[0].key` in stdout for the estimated key and alternatives. `harmony/chords.json` lists each chord with `start` and `end` in seconds. The detector chooses among 24 major and minor triads, even over drums or pauses.

Cipher uses [S-KEY](https://huggingface.co/musetric/skey-onnx) for the overall key in both reports and the CLI. It downloads about 330 KB on first use. Without the weights, Cipher estimates the key from the recording’s pitch distribution instead.

## Analyze a recording as JSON

Run `./cipher analyze song.wav --profile full --out session` to create a new library without touching the current one. The same quick, standard and full profiles apply. Follow `session/events.jsonl` for progress. The result includes `key`, `bpm`, paths to the report and analysis JSON, and lists of MIDI files and curated samples. Optional steps can fail without failing the report. Check the returned files and `session/analysis.log` before assuming a part was found.

To open the interactive report, run `CIPHER_HOME="$PWD/session" ./serve.sh`. Each new output folder starts fresh rather than reusing a previous separation.

## Separate audio stems

Run `./cipher stems song.wav --only vocals,bass --out parts` to get two stereo WAVs without generating a report. Omit `--only` for all six: vocals, drums, bass, guitar, piano and other.

[RoFormer](https://huggingface.co/KimberleyJSN/melbandroformer) isolates vocals. [Demucs](https://github.com/facebookresearch/demucs) splits the rest. When you request bass or other, Cipher averages the Demucs bass with [SCNet small](https://github.com/ZFTurbo/Music-Source-Separation-Training/releases/tag/v.1.0.6) and adjusts other to preserve the mix. SCNet downloads about 42 MB once. If unavailable, Cipher keeps the Demucs split.

Set `HF_HUB_OFFLINE=1` to use only cached S-KEY and SCNet weights. Other models still need their own caches.

## Audio to MIDI

```bash
./cipher midi song.mp3 --out performance
./cipher midi performance/mix.mid --tracks bass,drums --split --out rhythm
./cipher midi song.wav --bpm 98 --exclude voice --out backing
```

Pass one audio or video file. Cipher detects tempo unless you set `--bpm`. Pass a MIDI file instead to keep its tempo map and skip transcription. Use a new output folder each time.

For a smaller install, start with `./cipher midi song.mid --split --out parts` in a fresh checkout. Put the `.mid` or `.midi` file immediately after `midi`. This installs only the MIDI editing dependencies. Audio input, JSON requests and flags before the filename use the full environment. Switching back to editing doesn't uninstall the full stack.

`--tracks` keeps matching tracks. `--exclude` removes matches after selection. Use comma-separated track numbers (starting at 1) or case-insensitive parts of names. The JSON result lists track numbers, names and note counts. Filtering changes the export, not what Dettato listens to.

### Prepare Dettato for offline use

Run `./cipher models list` to see which Dettato files are present and their sizes in bytes, without contacting Hugging Face. `./cipher models install dettato` fetches missing weights. Both return JSON with `ready`, `bytes` and `stages`. `ready` checks presence, not file integrity.

If you set `DETTATO_WEIGHTS`, Cipher checks that folder instead and never downloads into it. For offline transcription, set `HF_HUB_OFFLINE=1` and supply `--bpm` so beat detection doesn't need a separate model.

## Check and export WAVs

Run `./cipher` for examples, `./cipher verify --help` for command options or `./cipher --help --json` for machine-readable help. All three exit successfully without reading audio or writing files.

Run `./cipher` from the checkout, or use the full path to the script from another folder. It doesn't install a global command. Input and output paths are relative to your current folder. Pick a new output folder outside the input tree. Originals stay untouched.

```bash
./cipher verify loops --bpm 95 --bars 2 --out listening
./cipher repair hits --hit --out clean
./cipher export loops --drums drum-stems --slices 16 --credits "Example Band" --out pack
echo '{"input":"loop.wav","out":"fixed","bpm":95,"bars":2}' | ./cipher repair --json -
```

- **Verify:** open `index.html` to hear the proposed repairs against the original, with or without a click. The score starts at 100 and loses 20 per warning. Silence scores zero. Use it to pick what to listen to, not as a quality rating.
- **Repair:** writes 32-bit float WAVs. By default it smooths abrupt loop joins. Set `--bpm` for the click (default 120, not detected). Add `--bars` for a 4/4 length check and stretch. Cipher flags drift over 3 ms and skips stretches over 6%. For one-shots use `--hit` instead to trim leading space, stop before the next attack and fade hard edges.
- **Export:** `studio24` (default) writes 48 kHz stereo, 24-bit. `digitakt` and `digitakt2` use the device formats below. Optional `--drums` takes a matching WAV or a folder with the same relative names and durations. Each pair shares one gain adjustment. `--slices` embeds up to 64 equal WAV cue points. The ZIP includes the audio and `pack.json` with credits and markers. BPM and bars here are labels only.

Use `--json request.json` or `--json -` instead of arguments with any command. Use `input` for the source and flag names without `--` for the other keys, e.g. `"hit": true`.

Agents can read `./cipher --help --json | jq '.commands.midi.input_schema'` to build a request without scraping help text. Each command includes a JSON Schema for field types, required keys, defaults and choices. Cipher still checks file paths, numeric limits and combinations of flags when the request runs.

Success prints one JSON object to stdout with `schema_version` (1), `status` (`ok`), `command`, `out` and `samples`. Each sample has an absolute `source` and a relative `path`. Use these fields to find files under `out`:

- `midi`: `path` points to `mix.mid`. Each entry in `tracks` includes its own `path` when you use `--split`.
- `verify`: open `report` or play a sample's `preview.before` and `preview.after` files (`loop` and `metronome`). The sample's `path` identifies the input, not a repaired WAV.
- `repair`: `path` points to the corrected WAV.
- `export`: `manifest` and `archive` point to the pack JSON and ZIP. Each `path` points to a WAV. Local source paths stay out of both shared files.

On failure the CLI exits 1 and prints JSON to stderr with `status: "error"`, `error.message` and `error.code` (`invalid_request`, `io_error` or `tool_failed`).

## Batch requests

`./cipher batch --json jobs.json` runs a JSON array in order in one process, so MIDI jobs can reuse loaded models. Use `-` for stdin. For example:

```json
[
  {"command":"midi","input":"song.wav","out":"all","bpm":98},
  {"command":"midi","input":"all/mix.mid","out":"kit","tracks":"drums"}
]
```

`results` contains one success or error per request, in order. A failed item doesn't undo earlier exports or stop later jobs, but jobs that read from its output folder are skipped, so they can't pick up old files. If any item fails, the whole summary goes to stderr and the exit code is 1. Otherwise it goes to stdout.

## Library storage

`./cipher cache status` reports file counts and bytes for stems, `analysis/_cache`, remaining analysis files (including samples), media and exports. Set `CIPHER_HOME` to inspect a different library. The scan skips symbolic links and counts unreadable entries in `skipped`. These are logical sizes, not reclaimable space. It doesn't include external model caches or delete files.

## Desktop app

The packaged launcher accepts `--cli` before any CLI command. It uses the app's Python environment without opening a window or sending results to the app log. First use still installs the audio libraries. Input and output paths start in your current directory.

```bash
# macOS
/Applications/Cipher.app/Contents/MacOS/Cipher --cli midi song.mid --split --out parts
# Linux, from the unpacked folder
./cipher --cli --help --json
# Windows (Command Prompt)
Cipher.cmd --cli --help --json
```

The app runs the same server inside the system web view: WebKit on macOS and Edge WebView2 on Windows. No browser ships with it. On Linux without GTK or Qt bindings, it opens your browser instead.

On macOS the toolbar sits in the title bar next to the traffic lights, follows light and dark mode, and uses your System Settings accent color. The menu bar has **File → Analyze File…** (⌘O), **Analyze Link from Clipboard** (⇧⌘V) and **Show Library in Finder** (⇧⌘F), **Go** (⌘1/2/3 for the library, samples and Digitakt packs, ⌘[ and ⌘] for back and forward), and **View → Reload** (⌘R) and **Hide Sidebar**. Windows shows the same menus in the window and the same keys with Ctrl. Press `?` on any page for the full list. When an analysis finishes while the app is in the background, its Dock icon bounces and shows a badge.

`uv run python packaging/build.py` builds a small app for your OS into `dist/`. It holds a launcher, the source and uv, which installs the rest on first launch.

- It keeps its library in `~/Library/Application Support/Cipher` on macOS, `%LOCALAPPDATA%\Cipher` on Windows and `~/.local/share/Cipher` on Linux. Set `CIPHER_HOME` to use another folder, such as this repo.
- The Mac build is only ad-hoc signed, so macOS blocks it the first time. Allow it under System Settings → Privacy & Security.
- CI doesn't build the app. To release, bump `version` in `pyproject.toml`, run the build on each OS you want to ship, and attach the archives from `dist/` to a GitHub release with a matching tag, such as `v0.2.0`. Add `--smoke` to a build's launcher for a quick check that opens the window and quits.

## Digitakt packs

Pick samples, choose Digitakt or Digitakt II, and click **Build pack**. You get a folder per song in `exports/<pack>/` and a zip you can drag into Elektron Transfer.

- Files are 48 kHz, 16-bit and normalized to -1 dBFS. They're mono for Digitakt and stereo for Digitakt II.
- Steady bar-length phrases become loops. Each bar is stretched onto the song's whole-number BPM and cut to the exact length, with short names like `drum loop 2bar 89bpm`. Everything else keeps a plain short name, like `drum hit` or `vocal phrase`.
- Trims apply. **Add starred** picks everything you starred.
- For the Slice machine, **Chain the hits** puts up to 64 one-shots in `chains/hit chain 16 slices.wav`. **Slice loops** adds a copy of each loop with `32 slices` in its name. On the Digitakt, load the file into a Slice track and set GRID to the number in its name.
- A sample with its own chain from the trim bar also gets a copy with `chain 16 slices` in its name. Cue pieces each start their own equal slice, padded with silence, so GRID still lines up.
- Files get their full [names](#file-names). `pack.json` also lists each file's recording ID, exact start and end, and short name.
- **Send to Digitakt** uploads the pack to `+Drive/cipher/<pack>/` over USB, under the short names so they stay readable on the device. It needs `brew install elektroid` and the Digitakt plugged in. Close Elektron Transfer first, since both can't use the USB port at once.
- Sends skip files the Digitakt already has unchanged. Click **Send all again** to send everything anyway, for example after deleting files on the device. **Send to Digitakt** in a sample's trim bar (or T) sends just that sample to `+Drive/cipher/singles/<song>/`.

The project `.mcp.json` also loads the optional Digitakt and Digitone servers in MCP clients. It uses a local checkout at `$HOME/dev/mcp/digitakt-midi-mcp`; adjust that path if yours lives elsewhere. Neither device needs to be plugged in for the servers to start, and Cipher's app and web server stay independent of them. In OMP, run `/mcp reload` after adding the configuration, or `/mcp reconnect digitakt` after plugging in the device. These servers target the original machines, not Digitakt II or Digitone II.

## Optional extras

`./cipher doctor` returns JSON with Python, FFmpeg and package versions, optional tools on `PATH` and free bytes on the library volume. It doesn't run models or list your songs. `status: "ok"` means the check ran. Look for `null` package versions and `false` tools before scheduling jobs. The launcher can still install dependencies on a fresh checkout.

- **Lyrics:** `brew install whisperkit-cli`. Without it, Cipher skips lyrics. Its speech model (about 1.6 GB) downloads into `analysis/_cache/whisperkit` the first time.
- **Full profile:** Dettato downloads its models on first use. No login required. It skips drums for recordings below 40 kHz.
- **Tighter loops:** `brew install rubberband`. Without it, loops get one even stretch and drum hits sound a little softer.

## Where things go

- `media/` holds downloaded audio.
- `analysis/<song>/` holds the report, stems, MIDI and samples.
- `exports/<pack>/` holds Digitakt packs and their zips.
- The desktop app keeps all three in its own folder (see above).

[What's next](PLAN.md)
