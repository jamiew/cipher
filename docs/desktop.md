# Desktop app

The desktop app runs Cipher’s local server in a native window. It uses WebKit on macOS and prefers Edge WebView2 on Windows. If the web view can't start, for example on Linux without GTK or Qt bindings, Cipher opens your browser.

Press `?` for keyboard shortcuts. On macOS, use ⌘O to analyze a file, ⇧⌘V for a link on the clipboard and ⇧⌘F to open the library in Finder. ⌘1, ⌘2 and ⌘3 switch between the library, samples and Digitakt packs. On Windows use Ctrl instead of ⌘.

The packaged app keeps its library in `~/Library/Application Support/Cipher` on macOS, `%LOCALAPPDATA%\Cipher` on Windows and `$XDG_DATA_HOME/Cipher` on Linux (default `~/.local/share/Cipher`). Set `CIPHER_HOME` to choose another folder.

## First launch

The launcher includes uv, not a prebuilt Python environment. Install [Rust and Cargo](https://rustup.rs/) for beatgrid. The current source also builds a patched Pillow from source, so you need a C compiler and JPEG and zlib headers.

- **macOS (Apple silicon):** install the Xcode command line tools and run `brew install jpeg-turbo`. If you use rustup, make sure Cargo is on the launcher's PATH.
- **Debian or Ubuntu (x86-64):** `sudo apt install build-essential libjpeg-dev zlib1g-dev`.
- **Windows (x64):** install MSVC and run `vcpkg install zlib:x64-windows-static-md libjpeg-turbo:x64-windows-static-md`. Set `ZLIB_ROOT` and `JPEG_ROOT` to vcpkg's `installed\x64-windows-static-md` folder. If zlib's library is named `libzs.lib`, copy it to `zlib.lib`.

First launch needs internet access. If setup fails, check `cipher.log` in the library folder on macOS or Linux. Windows shows setup errors in the launcher console.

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

- The Mac build is ad hoc signed, not notarized. macOS may block it on first launch.
- CI doesn't build the app. Update `version` in `pyproject.toml` and run `uv lock`. Build on each target OS and attach the archives to a GitHub release with a matching tag, such as `v0.2.0`.
- Pass `--smoke` to the launcher to check the window and homepage. In browser fallback mode it checks the server without opening a browser.
