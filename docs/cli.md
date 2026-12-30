# Command line

`./cipher` runs each part of Cipher on its own and answers in JSON, so it suits scripts and agents. Run it from the checkout, or use its full path from anywhere. Paths start in your current folder.

## JSON in and out

`./cipher` shows examples. `./cipher midi --help` explains one command. Help doesn't analyze audio, but uv may install dependencies.

The eight file commands accept `--json request.json` or `--json -` for stdin. Use `input` for the source and underscores for hyphens, e.g. `"old_record": true`. `batch` takes an array. `models`, `cache` and `doctor` use command-line arguments.

For a request schema, run `./cipher --help --json | jq '.commands.midi.input_schema'`. Cipher checks paths, limits and flag combinations at runtime.

Successful file commands print JSON to stdout with `schema_version` (1), `status` (`ok`), `command`, `out` and `samples`. Paths are relative to `out` unless noted. `source`, when present, is an absolute input path.

- `midi`: `path` points to `mix.mid`. Each entry in `tracks` includes its own `path` when you use `--split`.
- `verify`: open `report` or play a sample's `preview.before` and `preview.after` files (`loop` and `metronome`). The sample's `path` identifies the input, not a repaired WAV.
- `repair`: `path` points to the corrected WAV.
- `export`: `manifest` and `archive` point to the pack JSON and ZIP. Each `path` points to a WAV. Local source paths stay out of both shared files.

Handled command errors exit 1 and print JSON to stderr with `status: "error"`, `error.message` and `error.code` (`invalid_request`, `io_error` or `tool_failed`). Setup errors can be plain text.

## Inspect

`./cipher inspect song.wav` reads duration, sample rate and channels with libsndfile. FFmpeg decodes up to a minute for `old_record_likely`. Use audio, not video. `./cipher inspect song.mid` lists track numbers for `midi --tracks`. Neither runs a model. Both return `out: null` and one entry in `samples`.

## Chords

`./cipher chords song.wav --out harmony` finds the key and chords without separating stems. Read `samples[0].key` in stdout for the estimated key and alternatives. `harmony/chords.json` lists each chord with `start` and `end` in seconds. The detector chooses among 24 major and minor triads, even over drums or pauses.

Use the order of `alternatives` to rank keys. S-KEY and its fallback use different [confidence scales](key-and-chords.md#key).

## Stems

Run `./cipher stems song.wav --only vocals,bass --out parts` to get two stereo WAVs without generating a report. Omit `--only` for all six: vocals, drums, bass, guitar, piano and other.

Use `--model fission-small` or `--model fission-large` for Meta's Stem Fission. Both give you vocals, drums, bass and other. Guitar and piano stay in other. The first run downloads the weights (1.8 or 4.1 GB). With Large, `--only vocals` skips the drums and bass models. In JSON, set `"model": "fission-small"` or `"model": "fission-large"`. The default is `cipher`.

Add `--old-record` to clean a crackly transfer first and get a `crackle.wav` too. [How the stems work](stems.md), and [how old record mode works](old-records.md).

```bash
./cipher stems transfer.mp3 --old-record --out parts
echo '{"input":"transfer.mp3","out":"drum-parts","only":"drums","old_record":true}' | ./cipher stems --json -
```

Set `HF_HUB_OFFLINE=1` to use only cached S-KEY and SCNet weights. Other models still need their own caches.

## MIDI

```bash
./cipher midi song.mp3 --out performance
./cipher midi performance/mix.mid --tracks bass,drums --split --out rhythm
./cipher midi song.wav --bpm 98 --exclude voice --out backing
```

Pass one audio or video file. For video and formats libsndfile can't read, put `ffmpeg` on `PATH`. Cipher detects tempo unless you set `--bpm`. MIDI input keeps its tempo map and doesn't accept `--bpm`. Use a new output folder each time.

For a smaller install, run `./cipher midi song.mid --split --out parts` in a fresh checkout. Put a regular `.mid` or `.midi` file immediately after `midi`. Symlinks, JSON requests, flags before the filename and packaged launchers use the full environment.

`--tracks` keeps matching tracks. `--exclude` removes matches after selection. Use comma-separated track numbers (starting at 1) or case-insensitive parts of names. The JSON result lists track numbers, names and note counts. Filtering changes the export, not what Dettato listens to.

### Work offline

`./cipher models list` checks the local Dettato cache. `stages` lists missing files and byte totals per stage. `ready` means every file is present and nonempty, not that its contents are valid. `./cipher models install dettato` fetches missing weights.

If you set `DETTATO_WEIGHTS`, Cipher checks that folder instead and never downloads into it. For offline transcription, set `HF_HUB_OFFLINE=1` and supply `--bpm` so beat detection doesn't need a separate model.

## Analyze

Run `./cipher analyze song.wav --profile full --out session` to create a new library without touching the current one. The same quick, standard and full profiles apply. Follow `session/events.jsonl` for progress. The result includes `key`, `bpm`, paths to the report and analysis JSON, and lists of MIDI files and curated samples. Optional steps can fail without failing the report. Check the returned files and `session/analysis.log` before assuming a part was found.

Add `--old-record` to clean a noisy transfer. A fatal processing error removes the new folder, including its logs. After success, run `CIPHER_HOME="$PWD/session" uv run python serve.py` from the checkout and select the song at [127.0.0.1:8765](http://127.0.0.1:8765).

## Verify, repair and export

Pick a new output folder outside the input tree. Originals stay untouched.

```bash
./cipher verify loops --bpm 95 --bars 2 --out listening
./cipher repair hits --hit --out clean
./cipher export loops --drums drum-stems --slices 16 --credits "Example Band" --out pack
echo '{"input":"loop.wav","out":"fixed","bpm":95,"bars":2}' | ./cipher repair --json -
```

- **Verify:** open `index.html` to hear the proposed repairs against the original, with or without a click. The score starts at 100 and loses 20 per warning. Silence scores zero. Use it to pick what to listen to, not as a quality rating.
- **Repair:** writes 32-bit float WAVs and smooths abrupt joins. Use `--bars` (1 to 1024) with `--bpm` to check 4/4 length and stretch. Cipher flags drift over 3 ms and skips stretches over 6%. For one-shots use `--hit` instead of `--bars`. Only `verify` makes click previews (default 120 BPM).
- **Export:** `studio24` (default) writes 48 kHz stereo, 24-bit. `digitakt` and `digitakt2` use the [device formats](digitakt.md). Optional `--drums` takes a matching WAV or a folder with the same relative names and durations. Each pair shares one gain adjustment. `--slices` embeds up to 64 equal WAV cue points. The ZIP includes the audio and `pack.json` with credits and markers. BPM and bars here are labels only.

## Batch

`./cipher batch --json jobs.json` runs a JSON array in order in one process, so MIDI jobs can reuse loaded models. Use `-` for stdin. For example:

```json
[
  {"command":"midi","input":"song.wav","out":"all","bpm":98},
  {"command":"midi","input":"all/mix.mid","out":"kit","tracks":"drums"}
]
```

`results` lists successes and errors in order. A failure doesn't undo earlier exports or stop independent jobs. Cipher skips jobs whose `input` or `drums` depends on a failed output folder unless this batch also wrote it successfully. If any item fails, the summary goes to stderr and the exit code is 1. Otherwise it goes to stdout.

## File names

Library downloads and Digitakt pack samples use the recording name. Standalone `./cipher export` keeps input-relative WAV names instead.

`{performer} - {title} - {stem} {loop|one-shot|phrase} {bars}bar {bpm}bpm {key} {start}-{end} [{recording id}].wav`

For example, `Example Band - Signal - drums loop 2bar 120bpm Gmin 3.00-7.00 [demo-123].wav`. Start and end are seconds in the original recording. A one-shot shows its note instead of bars. Unknown fields are omitted.

- The recording ID is the YouTube ID, or a one-word ID with a digit in brackets at the end of your own file's name, like `Song [DAHR-1234].mp3`. For your own files, put `Performer - Title` in the name too.
- Stem and MIDI downloads follow the same pattern without a time range.
- Files inside `analysis/` keep short names, because saved stars and trims point at them. In `./cipher analyze` output, each sample's `filename` is its full name.

## Cache

`./cipher cache status` counts files and bytes for stems, `analysis/_cache`, other analysis files, media and exports. Set `CIPHER_HOME` to inspect another library. The scan ignores symlinks and counts traversal and file metadata errors in `skipped`. It doesn't include external model caches or delete files.

## Doctor

`./cipher doctor` returns JSON with Python, FFmpeg and package versions, optional tools on `PATH` and free bytes on the library volume. It doesn't run models or list your songs. `status: "ok"` means the check ran. Look for `null` package versions and `false` tools before scheduling jobs. The launcher can still install dependencies on a fresh checkout.
