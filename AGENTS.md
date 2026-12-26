Work on main unless asked for a branch or sharing the checkout.

- Run `make check` before committing. Use targeted tests while editing.
- Before changing a model or a tuned setting, read its page below. It says what was already tried. Update it in the same PR with the numbers and why the old choice went.
- Treat `./cipher` JSON as a public contract: bump `SCHEMA_VERSION` for breaking changes and update [docs/cli.md](docs/cli.md) and tests together.
- Keep the README short. Details go in `docs/`, and user-visible changes in [CHANGELOG.md](CHANGELOG.md).
- Keep originals untouched. Write to a new folder and keep local paths out of shared packs.
- Use generated WAVs in tests. Never commit `analysis/`, `media/`, `exports/`, personal audio or private song names.
- For UI changes, check light and dark mode in a browser.

## Where to look

- [docs/README.md](docs/README.md): every model we use, its license and code, how to keep the docs current, and ideas we closed
- [docs/stems.md](docs/stems.md): splitting vocals, drums, bass and the rest (`separate.py`, `scnet.py`)
- [docs/beat-grid.md](docs/beat-grid.md): beats, tempo and bar 1 (`beats.py`)
- [docs/key-and-chords.md](docs/key-and-chords.md): key, chords and song sections (`analyze.py`)
- [docs/midi.md](docs/midi.md): Dettato, basic-pitch and bass notes (`midi_export.py`, `analyze.py`)
- [docs/lyrics.md](docs/lyrics.md): WhisperKit and word timing (`analyze.py`)
- [docs/old-records.md](docs/old-records.md): click and hiss removal, the Crackle stem and spotting old transfers (`old_record.py`)
- [docs/samples.md](docs/samples.md): how samples and loops are cut (`chop_strategies.py`, `chop.py`, `attacks.py`, `notes.py`)
- [docs/cli.md](docs/cli.md): every `./cipher` command, its JSON, and file names (`sample_cli.py`, `names.py`)
- [docs/desktop.md](docs/desktop.md): the desktop app, builds and releases (`desktop.py`, `packaging/`)
- [docs/digitakt.md](docs/digitakt.md): Digitakt packs, USB sending and the MCP servers in `.mcp.json` (`digitakt.py`)
- [docs/research.md](docs/research.md): find new models and tools, and record the verdict (`research/scan.py`)
- [docs/stems-and-grids.md](docs/stems-and-grids.md): the full November 2026 benchmark, kept as history
- [PLAN.md](PLAN.md): what's next
