# Sonic Cipher

Proposal for review · December 25, 2026

**The short version:** Make `cipher` the easiest way for a person or an agent to take a recording apart. Keep the web app, install only what each task needs, and measure before rewriting anything.

## 1. Try the name without breaking anyone's library

Use **Sonic Cipher** in the app and docs. Keep the `cipher` command, bundle ID, `CIPHER_HOME`, library locations and saved preferences. Check for name conflicts before renaming the repository or publishing packages.

Try a 90s hacker zine crossed with a kung fu rap sleeve: black ink, yellow vinyl grooves, a cut-paper wordmark and Needle, the record-slinging cat. Keep the rainbow ribbon, typography, waveform colors and controls. Put the loud art on the README and [cover](docs/sonic-cipher-cover.webp), not behind a waveform.

Review the empty library, a full grid and a song in light and dark mode. Can you still get to Analyze without scrolling? Does the icon read at 32 px?

## 2. Give agents the same tools as the app

`midi`, `verify`, `repair` and `export` already take JSON requests. Start with a local file and see whether an agent can discover, run and repeat this workflow without parsing HTML. These are proposed commands, not the current CLI:

```sh
cipher capabilities --json
cipher doctor
cipher inspect song.wav
cipher analyze song.wav --profile full --out analysis-run
cipher stems song.wav --only vocals,bass --out parts
cipher chords song.wav
cipher samples song.wav --type drums --count 12 --out hits
```

- Share the analysis functions with the app. Don't make CLI users start a server. Let one operation run without computing unrelated features.
- Keep versioned results on stdout, progress on stderr and a structured error on failure. Document cancellation, missing dependencies and empty results. Never prompt or overwrite inputs.
- Cache by recording, model version and settings. Test that a repeat skips inference, changing the source invalidates results and a failed job leaves no partial export. Reuse `cipher midi mix.mid` for track selection.
- Try a batch of files next. Add a thin MCP server only if clients need discovery or job control that the CLI can't provide.

## 3. Test a Homebrew install

Start with a private tap while the repo is private. Check access from a clean machine before promising a public install. Keep the desktop builds for macOS, Windows and Linux.

- Prototype `brew install jamiew/tap/cipher`. Follow [Homebrew's packaging rules](https://docs.brew.sh/Language-Specific-Formulae): pin code and dependencies at install time. Don't run `uv sync` on first command. Check whether we can ship prebuilt dependencies instead of asking users to build Pillow and beatgrid.
- Separate the base CLI, audio inference and optional lyrics. Filtering existing MIDI shouldn't install PyTorch. Dettato shouldn't require Demucs or WhisperKit. Try `cipher models list`, `cipher models install dettato` and `cipher cache status` with download sizes, cache paths and an offline check.
- Measure compressed download, installed code, model cache and per-song outputs separately. The v0.2.0 Mac archive was 16.7 MB, not the installed size. Record cold and warm timings for help, MIDI filtering, audio transcription and Full analysis. Test upgrade, uninstall and reuse of the existing library.

## 4. Decide what to port

Keep Python as the reference. Profile startup, decode, inference, export and peak memory separately on the same short fixtures. Compare output timing, pitches, drum assignments and track names, not just speed.

- First try lazy imports and smaller dependency groups. FFmpeg and beatgrid already run native code. Basic Pitch already uses ONNX.
- Compare a Rust launcher or sample cutter only if startup or cutting dominates. Compare [dettato.cpp](https://github.com/hidude562/dettato.cpp) on CPU and Metal against Python before replacing an inference backend. Check licensing and model conversion costs.
- Ship a native path only if it improves measured time or install size without losing accuracy or platform coverage. A different language won't shrink the weights.

**Decision for review:** Is a small MIDI-only install useful enough to support separately, or should the tap install the whole analysis stack?

## Existing backlog

See [the stem and beat grid measurements](docs/stems-and-grids.md) before
changing the models. The benchmark inputs aren't all available anymore.

1. Move the large inline HTML in `serve.py` into static files.
2. Cache key, chord and beat analysis per source file.
3. Add CLAP embeddings per sample, for text search ("snappy 808 snare") and finding similar sounds.
4. Downbeats: bar 1 matches djay's on about two thirds of songs. Try combining beatgrid's and Beat This!'s downbeat votes.
5. Store stems as FLAC once decode cost is measured.
6. Play samples as regions of the source stem and only render WAVs on download. That saves about 1 GB per song.
7. Let a Digitakt loop run 8 or 16 bars from the same downbeat, using the song's full beat grid.
