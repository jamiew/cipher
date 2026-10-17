"""Cipher in a native window: serve.py on a free local port inside the system web view.

macOS uses WebKit and Windows uses Edge WebView2, so nothing browser-sized ships
with the app. Linux needs GTK or Qt bindings for that; without them we open the
default browser, like serve.sh.
"""

from __future__ import annotations

import argparse
import sys
import threading
import urllib.request
import webbrowser

import webview
from webview.errors import WebViewException

import serve

HOME_TITLE = "Cipher · music analysis library"
SMOKE_TIMEOUT_S = 120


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
    window = webview.create_window("Cipher", url, width=1280, height=860, min_size=(800, 600))
    result = [1]
    try:
        if args.smoke:
            webview.start(_smoke_window, (window, url, result))
            return result[0]
        webview.start()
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
