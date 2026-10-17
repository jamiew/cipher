# Cipher

Paste a YouTube link and Cipher splits the song into stems, finds its key, chords and lyrics, and cuts a small set of samples you can rate.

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
4. Use **Browse samples**, **Rate samples** and **Favorites** to dig through what it cut.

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

## Optional extras

- **Lyrics:** `brew install whisperkit-cli`. Without it, Cipher skips lyrics.
- **Full profile:** accept the [MuScriptor license](https://huggingface.co/MuScriptor/muscriptor-medium), then run `uvx hf auth login`.

## Where things go

- `media/` holds downloaded audio.
- `analysis/<song>/` holds the report, stems, MIDI and samples.
- `analysis/_rate/` holds your ratings and the model trained on them.

[PLAN.md](PLAN.md) covers how the pipeline works and what's next.
