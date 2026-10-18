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
4. Like a part? Click **+ samples** on a stem or **+ similar** on a sample to cut more. **whole stem** cuts all of it.
5. Use **Browse samples** to dig through what it cut across every song.
6. Use **Digitakt packs** to pick samples and build a pack for your Digitakt.

**Or use the CLI:**

```bash
./analyze.sh "https://www.youtube.com/watch?v=..."   # analyze a link
./analyze.sh path/to/song.mp3                        # or a local file
./chop.sh <song>                                     # re-cut one song's samples
uv run python more_samples.py <song> more --stem bass  # cut a few more from one stem
uv run python refresh_samples.py --all               # re-cut every song
make check                                           # lint and tests
```

Both take a profile: pick it next to the link box, or pass `--profile`.

- **standard** (default) adds lyrics and MIDI for each stem.
- **quick** skips both.
- **full** also runs MuScriptor, a slower model that writes multi-instrument MIDI.

## Digitakt packs

Pick samples, choose Digitakt or Digitakt II, and click **Build pack**. You get a folder per song in `exports/<pack>/` and a zip you can drag into Elektron Transfer.

- Files are 48 kHz, 16-bit and normalized to -1 dBFS. They're mono for Digitakt and stereo for Digitakt II.
- Steady bar-length phrases become loops. Each bar is stretched onto the song's whole-number BPM and cut to the exact length, with names like `drum loop 2bar 89bpm`. Everything else keeps a plain name, like `drum hit` or `vocal phrase`.
- **Send to Digitakt** uploads the pack to `+Drive/cipher/<pack>/` over USB. It needs `brew install elektroid` and the Digitakt plugged in. Close Elektron Transfer first, since both can't use the USB port at once.

## Optional extras

- **Lyrics:** `brew install whisperkit-cli`. Without it, Cipher skips lyrics.
- **Full profile:** accept the [MuScriptor license](https://huggingface.co/MuScriptor/muscriptor-medium), then run `uvx hf auth login`.
- **Tighter loops:** `brew install rubberband`. Without it, loops get one even stretch and drum hits sound a little softer.

## Where things go

- `media/` holds downloaded audio.
- `analysis/<song>/` holds the report, stems, MIDI and samples.
- `exports/<pack>/` holds Digitakt packs and their zips.

[PLAN.md](PLAN.md) covers how the pipeline works and what's next.
