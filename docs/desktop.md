# Desktop app

The app runs the same server inside the system web view: WebKit on macOS and Edge WebView2 on Windows. No browser ships with it. On Linux without GTK or Qt bindings, it opens your browser instead.

On macOS the toolbar sits in the title bar next to the traffic lights, follows light and dark mode, and uses your System Settings accent color. The menu bar has **File → Analyze File…** (⌘O), **Analyze Link from Clipboard** (⇧⌘V) and **Show Library in Finder** (⇧⌘F), **Go** (⌘1/2/3 for the library, samples and Digitakt packs, ⌘[ and ⌘] for back and forward), and **View → Reload** (⌘R) and **Hide Sidebar**. Windows shows the same menus in the window and the same keys with Ctrl. Press `?` on any page for the full list. When an analysis finishes while the app is in the background, its Dock icon bounces and shows a badge.

The app keeps its library in `~/Library/Application Support/Cipher` on macOS, `%LOCALAPPDATA%\Cipher` on Windows and `~/.local/share/Cipher` on Linux. Set `CIPHER_HOME` to use another folder, such as this repo.

## Command line

The packaged launcher accepts `--cli` before any CLI command. It uses the app's Python environment without opening a window or sending results to the app log. First use still installs the audio libraries. Input and output paths start in your current directory.

```bash
# macOS
/Applications/Cipher.app/Contents/MacOS/Cipher --cli midi song.mid --split --out parts
# Linux, from the unpacked folder
./cipher --cli --help --json
# Windows (Command Prompt)
Cipher.cmd --cli --help --json
```

## Build and release

`uv run python packaging/build.py` builds a small app for your OS into `dist/`. It holds a launcher, the source and uv, which installs the rest on first launch.

- The Mac build is only ad-hoc signed, so macOS blocks it the first time. Allow it under System Settings → Privacy & Security.
- CI doesn't build the app. To release, bump `version` in `pyproject.toml`, run the build on each OS you want to ship, and attach the archives from `dist/` to a GitHub release with a matching tag, such as `v0.2.0`. Add `--smoke` to a build's launcher for a quick check that opens the window and quits.
