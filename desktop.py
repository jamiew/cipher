"""Cipher in a native window: serve.py on a free local port inside the system web view.

macOS uses WebKit and Windows uses Edge WebView2, so nothing browser-sized ships
with the app. Linux needs GTK or Qt bindings for that; without them we open the
default browser, like serve.sh.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import threading
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

import webview
from webview.errors import WebViewException
from webview.menu import Menu, MenuAction, MenuSeparator

import serve

HOME_TITLE = "Cipher · music analysis library"
SMOKE_TIMEOUT_S = 120
ICON = Path(__file__).with_name("assets") / "icon.png"


def _mac_identity() -> None:
    """The window lives inside a python process, so name it Cipher (not python3.11)
    and give it the Cipher icon in the Dock and menu bar."""
    if sys.platform != "darwin":  # also tells the type checker these imports are macOS-only
        return
    # pyobjc builds these classes at runtime (and only exists on macOS), so the type
    # checker can't see them
    from AppKit import NSApplication, NSImage  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from Foundation import NSBundle, NSProcessInfo  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]

    NSProcessInfo.processInfo().setProcessName_("Cipher")
    info = NSBundle.mainBundle().infoDictionary()
    if info is not None:
        info["CFBundleName"] = "Cipher"
    NSApplication.sharedApplication().setApplicationIconImage_(NSImage.alloc().initWithContentsOfFile_(str(ICON)))


def _serve(server: serve.ThreadedServer) -> threading.Thread:
    def run():
        serve._refresh_stale_reports()
        server.serve_forever()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def _smoke_http(url: str) -> bool:
    with urllib.request.urlopen(url, timeout=SMOKE_TIMEOUT_S) as resp:
        ok = f"<title>{HOME_TITLE}</title>" in resp.read().decode()
    print(f"smoke: homepage over HTTP {'ok' if ok else 'missing title'}")
    return ok


def _smoke_window(window: webview.Window, url: str, result: list[int]) -> None:
    """Runs on pywebview's worker thread: wait for the page, check it, close.
    The page's CSP blocks evaluate_js, so check the loaded URL natively instead."""
    try:
        if not window.events.loaded.wait(SMOKE_TIMEOUT_S):
            print("smoke: window never finished loading", file=sys.stderr)
            return
        current = window.get_current_url()
        print(f"smoke: window loaded {current}")
        if current == url and _smoke_http(url):
            result[0] = 0
    finally:
        window.destroy()


def _open_folder(path: Path) -> None:
    opener = {"darwin": ["open"], "win32": ["explorer"]}.get(sys.platform, ["xdg-open"])
    subprocess.Popen([*opener, str(path)])


def _native_menu(window: webview.Window, url: str) -> list[Menu]:
    """A Go menu in the OS menu bar, next to the in-page nav bar. Back and forward stay
    in the page (Cmd+[ / Cmd+]): its CSP blocks the script calls they would need."""
    def go(path: str):
        return lambda: window.load_url(url + path.lstrip("/"))

    return [
        Menu("Go", [
            MenuAction("Library", go("/")),
            MenuAction("Samples", go("/samples")),
            MenuAction("Digitakt Packs", go("/digitakt")),
            MenuSeparator(),
            MenuAction("Open Library Folder", lambda: _open_folder(serve.ROOT)),
        ]),
    ]


def _track_title(window: webview.Window) -> None:
    """Name the window after the page, since the page title can't be read (CSP)."""
    path = urlsplit(window.get_current_url() or "").path
    name = {"/": "Library", "/samples": "Samples", "/digitakt": "Digitakt"}.get(path)
    if name is None and path.startswith("/jobs/"):
        name = "Job " + path.rsplit("/", 1)[-1]
    elif name is None and path.endswith("/report.html"):
        name = path.split("/")[-2]
    window.set_title(f"Cipher — {name}" if name else "Cipher")



def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true",
                        help="open the window, check the homepage renders, then quit (used by CI)")
    args = parser.parse_args()

    server = serve.start_server(0)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"→ Cipher on {url}  ·  data in {serve.ROOT}")
    thread = _serve(server)

    # reports link stems and MIDI files for download
    webview.settings["ALLOW_DOWNLOADS"] = True
    _mac_identity()
    window = webview.create_window("Cipher", url, width=1280, height=860, min_size=(800, 600))
    if window is None:
        raise RuntimeError("pywebview did not create a window")
    window.events.loaded += lambda: _track_title(window)
    result = [1]
    try:
        if args.smoke:
            webview.start(_smoke_window, (window, url, result))
            return result[0]
        webview.start(menu=_native_menu(window, url))
        return 0
    except WebViewException as exc:
        print(f"→ no native web view ({exc}); using the default browser")
        if args.smoke:
            return 0 if _smoke_http(url) else 1
        webbrowser.open(url)
        thread.join()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
