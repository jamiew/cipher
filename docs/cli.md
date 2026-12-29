# Command line

`./cipher` runs each part of Cipher on its own and answers in JSON, so it suits scripts and agents. Run it from the checkout, or use its full path from anywhere. Paths start in your current folder.

| Command | What it does |
|---|---|
| `inspect` | Read a file's length and format, or a MIDI file's tracks |
| `chords` | Key and timed chords |
| `stems` | Split audio into WAVs |
| `midi` | Transcribe audio, or pick tracks from a MIDI file |
| `analyze` | The full report, as files and JSON |
| `verify`, `repair`, `export` | Check, fix and package WAVs |
| `batch` | Run several of these in one go |
| `models`, `doctor`, `cache` | Weights, installed tools and disk use |

## JSON in and out

`./cipher` shows examples, `./cipher midi --help` shows one command, and `./cipher --help --json` is the same for programs. None of them read audio or write files.

Use `--json request.json` or `--json -` instead of arguments with any command. Use `input` for the source and flag names without `--` for the other keys, e.g. `"hit": true`.

Agents can read `./cipher --help --json | jq '.commands.midi.input_schema'` to build a request without scraping help text. Each command includes a JSON Schema for field types, required keys, defaults and choices. Cipher still checks file paths, numeric limits and combinations of flags when the request runs.

Success prints one JSON object to stdout with `schema_version` (1), `status` (`ok`), `command`, `out` and `samples`. Each sample has an absolute `source` and a relative `path`. Use these fields to find files under `out`:

- `midi`: `path` points to `mix.mid`. Each entry in `tracks` includes its own `path` when you use `--split`.
- `verify`: open `report` or play a sample's `preview.before` and `preview.after` files (`loop` and `metronome`). The sample's `path` identifies the input, not a repaired WAV.
- `repair`: `path` points to the corrected WAV.
- `export`: `manifest` and `archive` point to the pack JSON and ZIP. Each `path` points to a WAV. Local source paths stay out of both shared files.

On failure the CLI exits 1 and prints JSON to stderr with `status: "error"`, `error.message` and `error.code` (`invalid_request`, `io_error` or `tool_failed`).

## Inspect

`./cipher inspect song.wav` reads the header for duration in seconds, sample rate and channels, and listens to a minute of it to set `old_record_likely`. It supports formats readable by libsndfile, not video. `./cipher inspect song.mid` lists track numbers you can pass to `midi --tracks`. Neither runs a model or creates files. The JSON response has `out: null` and one entry in `samples`.

## Chords

`./cipher chords song.wav --out harmony` finds the key and chords without separating stems. Read `samples[0].key` in stdout for the estimated key and alternatives. `harmony/chords.json` lists each chord with `start` and `end` in seconds. The detector chooses among 24 major and minor triads, even over drums or pauses.

Rank keys by the order of `alternatives`, not by `confidence`, which is low even for a sure answer. [How the key and chords work](key-and-chords.md).

## Stems

Run `./cipher stems song.wav --only vocals,bass --out parts` to get two stereo WAVs without generating a report. Omit `--only` for all six: vocals, drums, bass, guitar, piano and other.

Use `--model fission-small` or `--model fission-large` for Meta's Stem Fission. Both give you vocals, drums, bass and other. Guitar and piano stay in other. The first run downloads the weights (1.8 or 4.1 GB). With Large, `--only vocals` skips the drums and bass models. In JSON, set `"model": "fission-small"` or `"model": "fission-large"`. The default is `cipher`.

Add `--old-record` to clean a crackly transfer first and get a `crackle.wav` too. [How the stems work](stems.md), and [how old record mode works](old-records.md).

```bash
./cipher stems transfer.mp3 --old-record --out parts
echo '{"input":"transfer.mp3","out":"parts","only":"drums","old_record":true}' | ./cipher stems --json -
```

Set `HF_HUB_OFFLINE=1` to use only cached S-KEY and SCNet weights. Other models still need their own caches.

## MIDI

```bash
./cipher midi song.mp3 --out performance
./cipher midi performance/mix.mid --tracks bass,drums --split --out rhythm
./cipher midi song.wav --bpm 98 --exclude voice --out backing
```

Pass one audio or video file. Cipher detects tempo unless you set `--bpm`. Pass a MIDI file instead to keep its tempo map and skip transcription. Use a new output folder each time.

For a smaller install, start with `./cipher midi song.mid --split --out parts` in a fresh checkout. Put the `.mid` or `.midi` file immediately after `midi`. This installs only the MIDI editing dependencies. Audio input, JSON requests and flags before the filename use the full environment. Switching back to editing doesn't uninstall the full stack.

`--tracks` keeps matching tracks. `--exclude` removes matches after selection. Use comma-separated track numbers (starting at 1) or case-insensitive parts of names. The JSON result lists track numbers, names and note counts. Filtering changes the export, not what Dettato listens to.

### Work offline

Run `./cipher models list` to see which Dettato files are present and their sizes in bytes, without contacting Hugging Face. `./cipher models install dettato` fetches missing weights. Both return JSON with `ready`, `bytes` and `stages`. `ready` checks presence, not file integrity.

If you set `DETTATO_WEIGHTS`, Cipher checks that folder instead and never downloads into it. For offline transcription, set `HF_HUB_OFFLINE=1` and supply `--bpm` so beat detection doesn't need a separate model.

## Analyze

Run `./cipher analyze song.wav --profile full --out session` to create a new library without touching the current one. The same quick, standard and full profiles apply. Follow `session/events.jsonl` for progress. The result includes `key`, `bpm`, paths to the report and analysis JSON, and lists of MIDI files and curated samples. Optional steps can fail without failing the report. Check the returned files and `session/analysis.log` before assuming a part was found.

To open the interactive report, run `CIPHER_HOME="$PWD/session" ./serve.sh`. Each new output folder starts fresh rather than reusing a previous separation.

## Verify, repair and export

Pick a new output folder outside the input tree. Originals stay untouched.

```bash
./cipher verify loops --bpm 95 --bars 2 --out listening
./cipher repair hits --hit --out clean
./cipher export loops --drums drum-stems --slices 16 --credits "Example Band" --out pack
echo '{"input":"loop.wav","out":"fixed","bpm":95,"bars":2}' | ./cipher repair --json -
```

- **Verify:** open `index.html` to hear the proposed repairs against the original, with or without a click. The score starts at 100 and loses 20 per warning. Silence scores zero. Use it to pick what to listen to, not as a quality rating.
- **Repair:** writes 32-bit float WAVs. By default it smooths abrupt loop joins. Set `--bpm` for the click (default 120, not detected). Add `--bars` for a 4/4 length check and stretch. Cipher flags drift over 3 ms and skips stretches over 6%. For one-shots use `--hit` instead to trim leading space, stop before the next attack and fade hard edges.
- **Export:** `studio24` (default) writes 48 kHz stereo, 24-bit. `digitakt` and `digitakt2` use the [device formats](digitakt.md). Optional `--drums` takes a matching WAV or a folder with the same relative names and durations. Each pair shares one gain adjustment. `--slices` embeds up to 64 equal WAV cue points. The ZIP includes the audio and `pack.json` with credits and markers. BPM and bars here are labels only.

## Batch

`./cipher batch --json jobs.json` runs a JSON array in order in one process, so MIDI jobs can reuse loaded models. Use `-` for stdin. For example:

```json
[
  {"command":"midi","input":"song.wav","out":"all","bpm":98},
  {"command":"midi","input":"all/mix.mid","out":"kit","tracks":"drums"}
]
```

`results` contains one success or error per request, in order. A failed item doesn't undo earlier exports or stop later jobs, but jobs that read from its output folder are skipped, so they can't pick up old files. If any item fails, the whole summary goes to stderr and the exit code is 1. Otherwise it goes to stdout.

## File names

Every sample you download or export is named so you can trace it back to its recording:

`{performer} - {title} - {stem} {loop|one-shot|phrase} {bars}bar {bpm}bpm {key} {start}-{end} [{recording id}].wav`

For example, `Bob Dylan - Lay, Lady, Lay - drums loop 2bar 89bpm Amaj 61.30-66.69 [abcDEF12345].wav`. Start and end are seconds in the original recording. A one-shot shows its note instead of bars. Anything Cipher doesn't know is left out.

- The recording ID is the YouTube ID, or a one-word ID with a digit in brackets at the end of your own file's name, like `Song [DAHR-1234].mp3`. For your own files, put `Performer - Title` in the name too.
- Stem and MIDI downloads follow the same pattern without a time range.
- Files inside `analysis/` keep short names, because saved stars and trims point at them. In `./cipher analyze` output, each sample's `filename` is its full name.

## Cache

`./cipher cache status` reports file counts and bytes for stems, `analysis/_cache`, remaining analysis files (including samples), media and exports. Set `CIPHER_HOME` to inspect a different library. The scan skips symbolic links and counts unreadable entries in `skipped`. These are logical sizes, not reclaimable space. It doesn't include external model caches or delete files.

## Doctor

`./cipher doctor` returns JSON with Python, FFmpeg and package versions, optional tools on `PATH` and free bytes on the library volume. It doesn't run models or list your songs. `status: "ok"` means the check ran. Look for `null` package versions and `false` tools before scheduling jobs. The launcher can still install dependencies on a fresh checkout.
