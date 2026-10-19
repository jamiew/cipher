# Cipher

Paste a YouTube link and Cipher splits the song into stems, finds its key, chords and lyrics, and cuts a set of samples from every part.

![Cipher demo](docs/demo.gif)

## Quick start

**Desktop app:** download the build for your OS from [Releases](https://github.com/jamiew/cipher/releases) and open it. The first launch downloads Python and the audio libraries, about 1 GB.

**From source:** you need [uv](https://docs.astral.sh/uv/). The scripts are for macOS and Linux.

```bash
./serve.sh                     # opens http://127.0.0.1:8765 in your browser
./app.sh                       # or the same UI in its own window
```

1. Paste a YouTube link, click **Choose file**, or drop an audio file on the box. An empty library also suggests a few songs to try.
2. The job page shows progress, then opens the report. A song takes about a minute.
3. Like a part? Click **+ samples** on a stem or **+ similar** on a sample to cut more. **whole stem** cuts all of it.
4. The bar at the top of every page gets you back, to **samples** across every song, and to **digitakt** packs.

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

## Desktop app

The app runs the same server inside the system web view: WebKit on macOS and Edge WebView2 on Windows. No browser ships with it. On Linux without GTK or Qt bindings, it opens your browser instead.

On macOS the toolbar sits in the title bar next to the traffic lights, follows light and dark mode, and uses your System Settings accent color. The menu bar has **File → Analyze File…** (⌘O), **Analyze Link from Clipboard** (⇧⌘V) and **Show Library in Finder** (⇧⌘F), **Go** (⌘1/2/3 for the library, samples and Digitakt packs, ⌘[ and ⌘] for back and forward), and **View → Reload** (⌘R) and **Hide Sidebar**. Windows shows the same menus in the window and the same keys with Ctrl. Press `?` on any page for the full list. When an analysis finishes while the app is in the background, its Dock icon bounces and shows a badge.

`uv run python packaging/build.py` builds a small app for your OS into `dist/`. It holds a launcher, the source and uv, which installs the rest on first launch.

- It keeps its library in `~/Library/Application Support/Cipher` on macOS, `%LOCALAPPDATA%\Cipher` on Windows and `~/.local/share/Cipher` on Linux. Set `CIPHER_HOME` to use another folder, such as this repo.
- The Mac build is only ad-hoc signed, so macOS blocks it the first time. Allow it under System Settings → Privacy & Security.
- CI builds and smoke-tests all three on every push. To release, bump `version` in `pyproject.toml` and push a matching tag, such as `v0.2.0`. CI attaches the builds to a draft release for you to publish.

### Native Mac app (experimental)

`native/` holds a SwiftUI version of the app. It needs macOS 26. It runs the same `serve.py` in the background and draws the library, samples and Digitakt packs with native controls. Song reports still show the web page.

```sh
native/build.sh                      # needs Xcode 26; writes native/build/Cipher Native.app
open native/build/Cipher\ Native.app
```

- Like the other Mac app, it carries Cipher's source and uv, so it runs without this checkout. The first launch shows a setup screen while uv downloads Python and the audio models (about 2 GB). Later launches take a few seconds.
- It shares the library and the Python environment with the other app in `~/Library/Application Support/Cipher`, so you can switch between them. Set `CIPHER_HOME` to use another folder (`open --env CIPHER_HOME=… native/build/Cipher\ Native.app`).
- To try changes without rebuilding, set `CIPHER_REPO` to a checkout. The app then runs `uv run python serve.py` there with the checkout's own environment.
- The menus match the other app: **⌘O** analyzes a file, **⇧⌘V** the link on the clipboard, **⇧⌘F** shows the library in Finder, **⌘R** reloads, **⌘[** and **⌘]** go back and forward, and **⌘1/2/3** switch areas. **⌘N** opens the Analyze sheet, **⌘F** searches and **⌃⌘S** toggles the sidebar. You can also drop audio files on the window. In Samples, Space or a double-click plays the selected sample.
- **Settings** (⌘,) shows the library folder and sets the analysis profile for new songs.
- The server log is in `~/Library/Logs/Cipher Native/server.log`.
- CI builds it on macOS 26, starts its server once with `--smoke`, and uploads the zipped app. Release tags attach it to the draft release.

## Digitakt packs

Pick samples, choose Digitakt or Digitakt II, and click **Build pack**. You get a folder per song in `exports/<pack>/` and a zip you can drag into Elektron Transfer.

- Files are 48 kHz, 16-bit and normalized to -1 dBFS. They're mono for Digitakt and stereo for Digitakt II.
- Steady bar-length phrases become loops. Each bar is stretched onto the song's whole-number BPM and cut to the exact length, with names like `drum loop 2bar 89bpm`. Everything else keeps a plain name, like `drum hit` or `vocal phrase`.
- **Send to Digitakt** uploads the pack to `+Drive/cipher/<pack>/` over USB. It needs `brew install elektroid` and the Digitakt plugged in. Close Elektron Transfer first, since both can't use the USB port at once.

## Optional extras

- **Lyrics:** `brew install whisperkit-cli`. Without it, Cipher skips lyrics. Its speech model (about 1.6 GB) downloads into `analysis/_cache/whisperkit` the first time.
- **Full profile:** accept the [MuScriptor license](https://huggingface.co/MuScriptor/muscriptor-medium), then run `uvx hf auth login`.
- **Tighter loops:** `brew install rubberband`. Without it, loops get one even stretch and drum hits sound a little softer.

## Where things go

- `media/` holds downloaded audio.
- `analysis/<song>/` holds the report, stems, MIDI and samples.
- `exports/<pack>/` holds Digitakt packs and their zips.
- The desktop app keeps all three in its own folder (see above).

[PLAN.md](PLAN.md) covers how the pipeline works and what's next.
