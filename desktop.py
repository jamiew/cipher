"""Cipher in a native window: serve.py on a free local port inside the system web view.

macOS uses WebKit and Windows uses Edge WebView2, so nothing browser-sized ships
with the app. Linux needs GTK or Qt bindings for that; without them we open the
default browser, like serve.sh.

On macOS the page's toolbar sits in a transparent title bar under the traffic
lights, and the menu bar gets File, View, Go, Window and Help menus with the usual
shortcuts. Windows shows the same menus in the window; the page handles the keys.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import webview
from webview.errors import WebViewException
from webview.menu import Menu, MenuAction, MenuSeparator

import serve
from job_store import ACTIVE_STATUSES

HOME_TITLE = "Sonic Cipher · music analysis library"
SMOKE_TIMEOUT_S = 120
ICON = Path(__file__).with_name("assets") / "icon.png"
AUDIO_FILE_TYPES = ("Audio files (" + ";".join(f"*{e}" for e in sorted(serve.AUDIO_EXTENSIONS)) + ")",)


def _mac_identity() -> None:
    """The window lives inside a python process, so name it Cipher (not python3.14)
    and give it the Cipher icon in the Dock and menu bar."""
    if sys.platform != "darwin":  # also tells the type checker these imports are macOS-only
        return
    # pyobjc builds these classes at runtime (and only exists on macOS), so the type
    # checker can't see them
    from AppKit import NSApplication, NSImage  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from Foundation import NSBundle, NSProcessInfo  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]

    NSProcessInfo.processInfo().setProcessName_("Sonic Cipher")
    info = NSBundle.mainBundle().infoDictionary()
    if info is not None:
        info["CFBundleName"] = "Sonic Cipher"
    app = NSApplication.sharedApplication()
    app.setApplicationIconImage_(NSImage.alloc().initWithContentsOfFile_(str(ICON)))


def _mac_window_chrome(window: webview.Window) -> None:
    """Runs on the main thread just before the window first shows: hide the title and
    let the page run up under a transparent title bar, so the page's toolbar (see
    ui_common.nav_bar) sits next to the traffic lights like a native unified toolbar."""
    from AppKit import NSColor, NSToolbar, NSWindowTitleHidden  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from AppKit import NSWindowStyleMaskFullSizeContentView as FULL_SIZE  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from AppKit import NSWindowToolbarStyleUnified as UNIFIED  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]

    win: Any = window.native
    win.setStyleMask_(win.styleMask() | FULL_SIZE)
    win.setTitlebarAppearsTransparent_(True)
    win.setTitleVisibility_(NSWindowTitleHidden)
    # pywebview paints the title bar in the window colour; clear it so the page shows through
    win.contentView().superview().subviews().lastObject().setBackgroundColor_(NSColor.clearColor())
    # an empty unified toolbar makes the strip 52pt tall (the page's --cx-bar) and
    # centres the traffic lights in it, over the page's sidebar
    toolbar = NSToolbar.alloc().initWithIdentifier_("cipher")
    toolbar.setShowsBaselineSeparator_(False)
    win.setToolbar_(toolbar)
    win.setToolbarStyle_(UNIFIED)
    # pywebview rebuilds the menu bar the first time the window becomes key, which would
    # undo _mac_menu_polish; tell it this window's menu is already the one showing
    from webview.platforms.cocoa import BrowserView

    view = BrowserView.instances.get(window.uid)
    if view is not None:
        BrowserView.current_menu = view.menu


def _serve(server: serve.ThreadedServer) -> threading.Thread:
    def run():
        serve._refresh_stale_reports()
        server.serve_forever()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def _open_folder(path: Path) -> None:
    opener = {"darwin": ["open"], "win32": ["explorer"]}.get(sys.platform, ["xdg-open"])
    subprocess.Popen([*opener, str(path)])


def _clipboard_text() -> str:
    if sys.platform == "darwin":
        from AppKit import NSPasteboard, NSPasteboardTypeString  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]

        return NSPasteboard.generalPasteboard().stringForType_(NSPasteboardTypeString) or ""
    if sys.platform == "win32":
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return out.stdout
    return ""


class Shell:
    """The native side of the app: menu commands and the actions pages call through
    POST /api/shell/<name>. Actions return {"go": path}, {"message": text} or {}."""

    def __init__(self, window: webview.Window, url: str):
        self.window = window
        self.url = url

    def actions(self) -> dict[str, Callable[[], dict]]:
        acts = {
            "open-file": self.open_file,
            "analyze-clipboard": self.analyze_clipboard,
            "open-folder": self.open_folder,
        }
        if sys.platform == "darwin":
            acts["zoom"] = self.zoom
            # the page reports its sidebar state, so the View menu can name the next step
            acts["sidebar-shown"] = lambda: _mac_sidebar_title(shown=True)
            acts["sidebar-hidden"] = lambda: _mac_sidebar_title(shown=False)
        return acts

    def open_file(self) -> dict:
        paths = self.window.create_file_dialog(webview.FileDialog.OPEN, file_types=AUDIO_FILE_TYPES)
        if not paths:
            return {}
        try:
            return {"go": f"/jobs/{serve.import_audio_file(Path(paths[0]))}"}
        except ValueError as e:
            return {"message": str(e)}

    def analyze_clipboard(self) -> dict:
        text = _clipboard_text().strip()
        try:
            if urlsplit(text).scheme not in {"http", "https"}:
                raise ValueError(text)
            src, _ = serve._validated_web_source(text)
        except ValueError:
            return {"message": "No YouTube link on the clipboard"}
        return {"go": f"/jobs/{serve._queue_job(src, True, 'standard')}"}

    def open_folder(self) -> dict:
        _open_folder(serve.ROOT)
        return {}

    def zoom(self) -> dict:
        """Double-clicking the toolbar does what the user picked for title bars in System Settings."""
        from AppKit import NSUserDefaults  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
        from PyObjCTools import AppHelper  # pyright: ignore[reportMissingImports]

        pref = NSUserDefaults.standardUserDefaults().stringForKey_("AppleActionOnDoubleClick")
        win: Any = self.window.native
        if pref == "Minimize":
            AppHelper.callAfter(win.miniaturize_, None)
        elif pref != "None":
            AppHelper.callAfter(win.zoom_, None)
        return {}

    def run(self, action: Callable[[], dict]) -> Callable[[], None]:
        """A menu command for an action: navigate or show its message in the page."""

        def command():
            out = action()
            if out.get("go"):
                self.go(out["go"])
            elif out.get("message"):
                self.window.run_js(f"window.cipherToast && cipherToast({json.dumps(out['message'])})")

        return command

    def go(self, path: str) -> None:
        self.window.load_url(self.url + path.lstrip("/"))

    def js(self, script: str) -> Callable[[], None]:
        # run_js goes straight to the web view, so unlike evaluate_js the page's CSP allows it
        return lambda: self.window.run_js(script)


# The macOS sidebar item names what it will do next, like Finder's; the page reports
# each change (see _mac_sidebar_title). pywebview can't retitle menus elsewhere.
SIDEBAR_ITEM = "Hide Sidebar" if sys.platform == "darwin" else "Toggle Sidebar"
SIDEBAR_TITLES = ("Hide Sidebar", "Show Sidebar")
FOLDER_ITEM = {"darwin": "Show Library in Finder", "win32": "Show Library in File Explorer"}.get(
    sys.platform, "Show Library Folder"
)


# The menus, with the key each item gets in the macOS menu bar (⌘ plus this; Windows
# and Linux have no menu shortcuts in pywebview, so the page handles the same keys).
def _menu_spec(shell: Shell) -> list[tuple[str, list[tuple[str, Callable[[], None], str] | None]]]:
    def go(path: str):
        return lambda: shell.go(path)

    return [
        (
            "File",
            [
                ("Analyze File…", shell.run(shell.open_file), "o"),
                ("Analyze Link from Clipboard", shell.run(shell.analyze_clipboard), "shift+v"),
                None,
                (FOLDER_ITEM, shell.run(shell.open_folder), "shift+f"),
            ],
        ),
        (
            "View",
            [
                ("Reload", shell.js("location.reload()"), "r"),
                (SIDEBAR_ITEM, shell.js("document.querySelector('.cx-toggle')?.click()"), "ctrl+s"),
            ],
        ),
        (
            "Go",
            [
                ("Back", shell.js("history.back()"), "["),
                ("Forward", shell.js("history.forward()"), "]"),
                None,
                ("Library", go("/"), "1"),
                ("Samples", go("/samples"), "2"),
                ("Digitakt Packs", go("/digitakt"), "3"),
            ],
        ),
        ("Help", [("Keyboard Shortcuts", shell.js("window.cipherShortcuts && cipherShortcuts()"), "?")]),
    ]


def _native_menu(spec) -> list[Menu]:
    return [
        Menu(title, [MenuSeparator() if item is None else MenuAction(item[0], item[1]) for item in items])
        for title, items in spec
    ]


def _mac_menus() -> list[tuple[str, Any]]:
    """(name, item) for each menu in the macOS menu bar. pywebview leaves its default
    menus' bar items untitled; their submenus carry the name."""
    from AppKit import NSApp  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]

    items = NSApp.mainMenu().itemArray()
    return [(item.submenu().title(), item) for item in items if item.submenu() is not None]


def _mac_sidebar_title(shown: bool) -> dict:
    """A shell action: retitle View > Hide/Show Sidebar to match the page's sidebar."""
    from PyObjCTools import AppHelper  # pyright: ignore[reportMissingImports]

    def retitle():
        for _, menu in _mac_menus():
            for item in menu.submenu().itemArray():
                if item.title() in SIDEBAR_TITLES:
                    item.setTitle_(SIDEBAR_TITLES[0] if shown else SIDEBAR_TITLES[1])

    AppHelper.callAfter(retitle)
    return {}


COPYRIGHT = "© 2026 Jamie Wilkinson"
# AppKit holds a menu item's target weakly, so the About item's target lives here
_about_target: Any = None


def _mac_show_about() -> None:
    """The standard About panel with the app icon, version and copyright. Source checkouts
    add the commit, as in "Version 0.1.1 (ab22204)"; the packaged app has no .git, so
    GIT_SHA is empty and AppKit leaves the parentheses out."""
    from AppKit import NSAboutPanelOptionApplicationIcon as ICON_KEY  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from AppKit import NSAboutPanelOptionApplicationName as NAME_KEY  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from AppKit import NSAboutPanelOptionApplicationVersion as APP_VERSION_KEY  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from AppKit import NSAboutPanelOptionVersion as BUILD_KEY  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from AppKit import NSApp, NSImage  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]

    options = {
        NAME_KEY: "Sonic Cipher",
        APP_VERSION_KEY: serve.APP_VERSION,
        BUILD_KEY: serve.GIT_SHA,
        "Copyright": COPYRIGHT,
    }
    icon = NSImage.alloc().initWithContentsOfFile_(str(ICON))
    if icon is not None:
        options[ICON_KEY] = icon
    NSApp.orderFrontStandardAboutPanelWithOptions_(options)


def _mac_hook_about() -> None:
    """Main thread: point pywebview's About Cipher item at _mac_show_about."""
    global _about_target
    from AppKit import NSApp  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from Foundation import NSObject  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]

    if _about_target is None:

        class CipherAbout(NSObject):  # an Objective-C class, so it can only be defined once
            def showAbout_(self, sender):
                _mac_show_about()

        _about_target = CipherAbout.alloc().init()
    app_menu = NSApp.mainMenu().itemAtIndex_(0).submenu()
    for item in app_menu.itemArray() if app_menu is not None else []:
        if item.title().startswith("About"):
            item.setTarget_(_about_target)
            item.setAction_("showAbout:")


def _mac_menu_polish(spec) -> None:
    """Main thread, once pywebview has built the menu bar: add the key equivalents
    pywebview can't, put File first, fold our View into the default one, and add the
    standard Undo/Redo, Close Window and Window menu, and give About its icon and version."""
    from AppKit import NSApp, NSMenu, NSMenuItem  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from AppKit import NSEventModifierFlagCommand as CMD  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from AppKit import NSEventModifierFlagControl as CONTROL  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from AppKit import NSEventModifierFlagShift as SHIFT  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]

    keys = {(menu, item[0]): item[2] for menu, items in spec for item in items if item}
    bar = NSApp.mainMenu()

    def top(title: str, last: bool = False):
        found = [item for name, item in _mac_menus() if name == title]
        return (found[-1] if last else found[0]) if found else None

    def add(menu, title: str, action: str, key: str = "", at: int | None = None):
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
        menu.insertItem_atIndex_(item, menu.numberOfItems() if at is None else at)
        return item

    for name, menu in _mac_menus():
        for item in menu.submenu().itemArray():
            # the page may already have retitled the sidebar item
            title = SIDEBAR_ITEM if item.title() in SIDEBAR_TITLES else item.title()
            key = keys.get((name, title))
            if key:
                parts = key.split("+")
                item.setKeyEquivalent_(parts[-1])
                item.setKeyEquivalentModifierMask_(
                    CMD | (SHIFT if "shift" in parts else 0) | (CONTROL if "ctrl" in parts else 0)
                )

    default_view, our_view = top("View"), top("View", last=True)
    if default_view is not None and our_view is not None and default_view is not our_view:
        dest = default_view.submenu()
        dest.insertItem_atIndex_(NSMenuItem.separatorItem(), 0)
        for item in reversed(list(our_view.submenu().itemArray())):
            our_view.submenu().removeItem_(item)
            dest.insertItem_atIndex_(item, 0)
        bar.removeItem_(our_view)

    file_menu = top("File")
    if file_menu is not None:
        bar.removeItem_(file_menu)
        bar.insertItem_atIndex_(file_menu, 1)
        file_menu.submenu().addItem_(NSMenuItem.separatorItem())
        add(file_menu.submenu(), "Close Window", "performClose:", "w")

    edit = top("Edit")
    if edit is not None:
        add(edit.submenu(), "Undo", "undo:", "z", at=0)
        add(edit.submenu(), "Redo", "redo:", "Z", at=1)
        edit.submenu().insertItem_atIndex_(NSMenuItem.separatorItem(), 2)

    windows = NSMenu.alloc().initWithTitle_("Window")
    add(windows, "Minimize", "performMiniaturize:", "m")
    add(windows, "Zoom", "performZoom:")
    windows.addItem_(NSMenuItem.separatorItem())
    add(windows, "Bring All to Front", "arrangeInFront:")
    holder = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Window", None, "")
    holder.setSubmenu_(windows)
    help_menu = top("Help")
    bar.insertItem_atIndex_(holder, bar.indexOfItem_(help_menu) if help_menu is not None else bar.numberOfItems())
    NSApp.setWindowsMenu_(windows)
    if help_menu is not None:
        NSApp.setHelpMenu_(help_menu.submenu())
    _mac_hook_about()


def _mac_menu_state(spec) -> tuple[int, list[str]]:
    """Main thread: how many of our menu items have their shortcut, and the menu names."""
    ours = {(menu, item[0]) for menu, items in spec for item in items if item}
    # the sidebar item may already read Show Sidebar
    ours |= {("View", title) for title in SIDEBAR_TITLES}
    menus = _mac_menus()
    keyed = sum(
        1
        for name, menu in menus
        for item in menu.submenu().itemArray()
        if (name, item.title()) in ours and item.keyEquivalent()
    )
    return keyed, [name for name, _ in menus]


def _watch_jobs() -> None:
    """Badge the Dock icon and bounce it once when an analysis finishes while Cipher is
    in the background; the badge clears when the app comes to the front."""
    from AppKit import NSApp, NSInformationalRequest  # pyright: ignore[reportAttributeAccessIssue, reportMissingImports]
    from PyObjCTools import AppHelper  # pyright: ignore[reportMissingImports]

    status = {j["id"]: j.get("status") for j in serve._refresh_jobs()}
    unseen = 0

    def update(finished: int) -> None:
        nonlocal unseen
        if NSApp.isActive():
            unseen = 0
        elif finished:
            unseen += finished
            NSApp.requestUserAttention_(NSInformationalRequest)
        NSApp.dockTile().setBadgeLabel_(str(unseen) if unseen else None)

    while True:
        time.sleep(2)
        finished = 0
        for job in serve._refresh_jobs():
            now = job.get("status")
            if status.get(job["id"]) in ACTIVE_STATUSES and now not in ACTIVE_STATUSES:
                finished += 1
            status[job["id"]] = now
        AppHelper.callAfter(update, finished)


def _on_start(spec) -> None:
    """pywebview's worker thread, once the GUI loop runs."""
    if sys.platform != "darwin":
        return
    from PyObjCTools import AppHelper  # pyright: ignore[reportMissingImports]

    # AppKit resets the icon from the (python) bundle when launch finishes, which put a
    # folder icon on alerts and the About panel; set it again once the app runs
    AppHelper.callAfter(_mac_identity)
    AppHelper.callAfter(_mac_menu_polish, spec)
    threading.Thread(target=_watch_jobs, daemon=True).start()


def _on_main(fn: Callable[[], Any]) -> Any:
    """Run fn on the macOS main thread and wait for its result."""
    from PyObjCTools import AppHelper  # pyright: ignore[reportMissingImports]

    out, done = [], threading.Event()

    def run():
        try:
            out.append(fn())
        finally:
            done.set()

    AppHelper.callAfter(run)
    done.wait(SMOKE_TIMEOUT_S)
    return out[0] if out else None


def _smoke_http(url: str, desktop: bool) -> bool:
    with urllib.request.urlopen(url, timeout=SMOKE_TIMEOUT_S) as resp:
        page = resp.read().decode()
    # look at the <html> tag itself: the pages' CSS mentions data-shell="desktop" too
    ok = f"<title>{HOME_TITLE}</title>" in page and (('<html data-shell="desktop"' in page) == desktop)
    print(f"smoke: homepage over HTTP {'ok' if ok else 'missing title or wrong chrome'}")
    return ok


def _smoke_window(window: webview.Window, url: str, spec, result: list[int]) -> None:
    """Runs on pywebview's worker thread: wait for the page and the menus, check, close.
    The page's CSP blocks evaluate_js, so check the loaded URL natively instead."""
    _on_start(spec)
    try:
        if not window.events.loaded.wait(SMOKE_TIMEOUT_S):
            print("smoke: window never finished loading", file=sys.stderr)
            return
        current = window.get_current_url()
        print(f"smoke: window loaded {current}")
        menus_ok = True
        if sys.platform == "darwin":
            # give the window time to become key, when pywebview may rebuild the menu bar
            time.sleep(1)
            want = sum(1 for _, items in spec for item in items if item)
            keys, titles = _on_main(lambda: _mac_menu_state(spec)) or (0, [])
            print(f"smoke: menu bar {', '.join(titles[1:])} · {keys}/{want} shortcuts")
            menus_ok = keys == want and titles[1:2] == ["File"] and "Window" in titles and "Edit" in titles
        if current == url and menus_ok and _smoke_http(url, desktop=True):
            result[0] = 0
    finally:
        window.destroy()


def _track_title(window: webview.Window) -> None:
    """Name the window after the page (Window menu, Mission Control, taskbar), since the
    page title can't be read (CSP)."""
    path = urlsplit(window.get_current_url() or "").path
    name = {"/": "Library", "/samples": "Samples", "/digitakt": "Digitakt Packs"}.get(path)
    if name is None and path.startswith("/jobs/"):
        job_id = path.rsplit("/", 1)[-1]
        job = next((j for j in serve._refresh_jobs() if j["id"] == job_id), None)
        name = serve._job_title(job) if job else "Analysis"
    elif name is None and path.endswith("/report.html"):
        slug = path.split("/")[-2]
        name = next((s["title"] for s in serve.list_songs() if s["slug"] == slug), slug)
    # Apple's guidance: title windows by their content, not the app name
    window.set_title(name or "Sonic Cipher")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--smoke", action="store_true", help="open the window, check the homepage renders, then quit (used by CI)"
    )
    args = parser.parse_args()

    server = serve.start_server(0)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"→ Sonic Cipher on {url}  ·  data in {serve.ROOT}")
    thread = _serve(server)

    # reports link stems and MIDI files for download
    webview.settings["ALLOW_DOWNLOADS"] = True
    # drag the window by the toolbar's empty space, not by its buttons
    webview.settings["DRAG_REGION_DIRECT_TARGET_ONLY"] = True
    if sys.platform == "darwin":
        _mac_identity()
    window = webview.create_window("Sonic Cipher", url, width=1280, height=860, min_size=(800, 600))
    if window is None:
        raise RuntimeError("pywebview did not create a window")
    shell = Shell(window, url)
    # pages render the desktop toolbar and can call these once this is filled in
    serve.SHELL_ACTIONS.update(shell.actions())
    spec = _menu_spec(shell)
    if sys.platform == "darwin":
        window.events.before_show += _mac_window_chrome
    window.events.loaded += lambda: _track_title(window)
    result = [1]
    try:
        if args.smoke:
            webview.start(_smoke_window, (window, url, spec, result), menu=_native_menu(spec))
            return result[0]
        webview.start(_on_start, (spec,), menu=_native_menu(spec))
        return 0
    except WebViewException as exc:
        print(f"→ no native web view ({exc}); using the default browser")
        serve.SHELL_ACTIONS.clear()  # a browser gets the plain chrome
        if args.smoke:
            return 0 if _smoke_http(url, desktop=False) else 1
        webbrowser.open(url)
        thread.join()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
