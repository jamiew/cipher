# Cipher

Paste a YouTube link and Cipher splits the song into stems, finds its key, chords and lyrics, and cuts a set of samples from every part.

![Cipher demo](docs/demo.gif)

## Quick start

You need a Mac and [uv](https://docs.astral.sh/uv/). The first run installs everything else.

**Use the web UI:**

```bash
./serve.sh
```

1. It opens http://127.0.0.1:8765.
2. Paste a YouTube link and click **Run analysis**. A song takes about a minute.
3. The job page shows progress, then opens the report.
4. Use **Browse samples** to dig through what it cut across every song.

**Or use the CLI:**

```bash
./analyze.sh "https://www.youtube.com/watch?v=..."   # analyze a link
./analyze.sh path/to/song.mp3                        # or a local file
./chop.sh <song>                                     # re-cut one song's samples
uv run python refresh_samples.py --all               # re-cut every song
make check                                           # lint and tests
```

Both take a profile: pick it next to the link box, or pass `--profile`.

- **standard** (default) adds lyrics and MIDI for each stem.
- **quick** skips both.
- **full** also runs MuScriptor, a slower model that writes multi-instrument MIDI.

## Desktop app

`uv run python desktop.py` opens the same UI in a native window. It uses the system web view, so no browser ships with it. On Linux without GTK or Qt bindings it opens your browser instead.

`uv run python packaging/build.py` builds a small app for your OS into `dist/`. It holds the launcher, the source and uv. The first launch installs Python and the libraries, about 1 GB. After that it starts in a second.

- The app keeps its library outside the repo: `~/Library/Application Support/Cipher` on macOS, `%LOCALAPPDATA%\Cipher` on Windows, `~/.local/share/Cipher` on Linux. Set `CIPHER_HOME` to use another folder.
- The Mac build is only ad-hoc signed. The first time you open it, macOS blocks it. Allow it under System Settings → Privacy & Security.
- To release, bump `version` in `pyproject.toml` and push a matching tag, such as `v0.2.0`. CI then builds macOS, Windows and Linux, and attaches them to a draft release for you to publish.

## Optional extras

- **Lyrics:** `brew install whisperkit-cli`. Without it, Cipher skips lyrics.
- **Full profile:** accept the [MuScriptor license](https://huggingface.co/MuScriptor/muscriptor-medium), then run `uvx hf auth login`.

## Where things go

- `media/` holds downloaded audio.
- `analysis/<song>/` holds the report, stems, MIDI and samples.
- The desktop app keeps both in its own folder (see above).

[PLAN.md](PLAN.md) covers how the pipeline works and what's next.
