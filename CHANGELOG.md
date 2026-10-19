# Changelog

## 2026-10-19

- The native Mac app (`native/build.sh`) runs on its own: like the other Mac app it carries Cipher's source and uv, shares that app's library and Python environment in Application Support, and shows a setup screen with uv's progress on first launch. It also gets a Settings window (library folder, analysis profile), the other app's File, View and Go menus, and a CI build that smoke-tests the server and attaches the zipped app to tagged releases.
- The native Mac app's report is now fully native: artwork header, stats, a waveform colored by section that you click or drag to seek, stem rows with **Cut More Samples**, sample cards that play and drag out to Finder or a DAW, the lead sheet with a keyboard, MIDI, data files and charts, under a pinned mini player and section picker. **Open in Browser** still shows the web report. It reads the server's new `/api/report/<slug>`, and songs downloaded as WebM play through an AAC copy made once.
- Give every page a Mac App Store polish. The toolbar shows the page title with a subtitle ("23 songs", "G minor · 89 BPM · 4:11") and holds the page's search field. The library is an artwork grid with search, the job page is a step list with a rainbow progress bar and the log tucked under **Show Log**, samples is a Finder-style list with one filter row, and the report has a compact header, plain-English stats and a **…** menu per stem.
- Stop a running analysis with **Cancel**, and **Try Again** after a failure.
- Confirmations are Mac-style alerts with real verbs ("Stop", "Analyze") instead of OK and Cancel.
- Strip "(Official Audio)", "[HD]" and similar from song titles.
- About Cipher shows the icon, version and copyright.
- Fix lyrics hanging forever in the app: WhisperKit kept its model in ~/Documents, so macOS stopped to ask for access. It now lives in the data folder.
- The report works offline: wavesurfer.js ships with the app instead of loading from unpkg.com. Charts use a sans-serif font.
- Prepare for the Mac App Store: Info.plist category, copyright and encryption keys, and a privacy manifest.

## 2026-10-18

- Put each chord over the word being sung when it starts, using the word timings the lyrics model already gives. Before, chords were spread across the full row and drifted away from the words.
- An empty Samples section now has a **cut a set from every stem** button, for songs whose first chop never ran.
- Make the desktop app feel native. On macOS the nav bar becomes a translucent toolbar in the title bar, with the system font, back and forward chevrons, and light and dark mode. File, View, Go, Window and Help menus get the usual shortcuts, like ⌘O to analyze a file, ⇧⌘V to analyze a copied YouTube link and ⌘1/2/3 to switch pages. The Dock icon bounces and shows a badge when an analysis finishes in the background.
- Add keyboard shortcuts on every page: `?` lists them, `/` focuses the samples filter, Esc stops audio.
- Add a desktop app for macOS, Windows and Linux. It opens Cipher in the system web view, so it's a small download. CI builds and tests all three, and `v*` tags draft a GitHub release.
- Analyze audio files from your computer: **Choose file**, or drop one on the analyze box.
- Suggest six songs to try when the library is empty.
- Shrink the homepage header to a generative ribbon animation plus a readout of the version, server, data folder and library size. The ribbon follows your mouse, and a click sends a ripple through it.
- Swap the beige and brown palette for cool neutrals with gentle rainbow accents, and a new app icon: a glass prism splitting a sound wave into rainbow stems. `./app.sh` now shows up as Cipher, with that icon, in the Dock.
- Add a nav bar to every page with back, a breadcrumb, and links to the library, samples and Digitakt pages. The desktop app also gets a native **Go** menu and window titles that follow the page.
- Give the job page a terminal look: ASCII banner, stage checklist with spinners and timings, a block progress meter and a colored log.
- Give the desktop app its own name and icon in the Dock and menu bar instead of Python's.
- Playing a sample in the report marks where it sits on the top-bar waveform and switches it to that stem. A **sections / stems** toggle switches the coloring by hand.
- Fix Windows: text files, job saves, process checks, and stem MIDI without Core ML.
- Cut more samples on demand from the report. **+ samples** on a stem cuts the next 4. **whole stem** cuts all of it into 2-bar pieces. **+ similar** on a sample cuts 4 more that sound like it.
- Send Digitakt packs straight to the device over USB with `elektroid-cli`.

## 2026-10-17

- Add a Digitakt packs page. Pick samples, and loops come out locked to the song's BPM.
- Add server, report and job tests, plus type checking. They caught and fixed:
  - job files that broke when two saves landed at once
  - other sites reading local files through the server
  - lyrics that could break the report page
  - duplicate jobs for the same YouTube video
- Drop the rating game, favorites and reward model.
- Cut about twice as many samples, from every stem that plays.
- Rewrite the README around the web app, with a demo GIF.

## 2026-10-10

- Faster analysis. The job page now opens the report when it's done.
- Skip stems that are only bleed from the others.
- Simplify the report's sample browser.

## 2026-10-09

- Cut about 12 curated samples per song instead of thousands, and fix the analyze form.
