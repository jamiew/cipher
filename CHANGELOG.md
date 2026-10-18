# Changelog

## 2026-10-18

- Make the desktop app feel native. On macOS the nav bar becomes a translucent toolbar in the title bar, with the system font, back and forward chevrons, and light and dark mode. File, View, Go, Window and Help menus get the usual shortcuts, like ⌘O to analyze a file, ⇧⌘V to analyze a copied YouTube link and ⌘1/2/3 to switch pages. The Dock icon bounces and shows a badge when an analysis finishes in the background.
- Add keyboard shortcuts on every page: `?` lists them, `/` focuses the samples filter, Esc stops audio.
- Add a desktop app for macOS, Windows and Linux. It opens Cipher in the system web view, so it's a small download. CI builds and tests all three, and `v*` tags draft a GitHub release.
- Analyze audio files from your computer: **Choose file**, or drop one on the analyze box.
- Suggest six songs to try when the library is empty.
- Shrink the homepage header to a generative ribbon animation plus a readout of the version, server, data folder and library size.
- Add a nav bar to every page with back, a breadcrumb, and links to the library, samples and Digitakt pages. The desktop app also gets a native **Go** menu and window titles that follow the page.
- Give the job page a terminal look: ASCII banner, stage checklist with spinners and timings, a block progress meter and a colored log.
- Give the desktop app its own name and icon in the Dock and menu bar instead of Python's.
- Fix Windows: text files, job saves, process checks, and stem MIDI without Core ML.
- Cut more samples on demand from the report. **+ samples** on a stem cuts the next 4. **whole stem** cuts all of it into 2-bar pieces. **+ similar** on a sample cuts 4 more that sound like it.
- Send Digitakt packs straight to the device over USB with `elektroid-cli`.

## 2026-10-17

- Add a Digitakt packs page. Pick samples, and loops come out locked to the song's BPM.
- Add server, report and job tests, plus type checking.
- Drop the rating game, favorites and reward model.
- Cut about twice as many samples, from every stem that plays.
- Rewrite the README around the web app.

## 2026-10-10

- Faster analysis. The job page now opens the report when it's done.
- Skip stems that are only bleed from the others.
- Simplify the report's sample browser.

## 2026-10-09

- Cut about 12 curated samples per song instead of thousands, and fix the analyze form.
