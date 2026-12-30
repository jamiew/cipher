# Changelog

## Unreleased

- `./cipher stems` now offers Meta's Stem Fission with `--model fission-small` or `--model fission-large`. Both keep guitar and piano in “other.” The default six stems haven't changed.
- Cipher now uses S-KEY for key detection and blends SCNet with Demucs for bass. Both download on first use and fall back to the previous methods if the weights are unavailable.
- **Old record** takes clicks and hiss off a transfer before splitting the stems, and saves them as a Crackle stem. Tick it when you analyze a song, or pass `--old-record` to `./cipher analyze` or `stems`. Song pages suggest it when a recording sounds like an old record, and `./cipher inspect` reports `old_record_likely`.
- Sample file names now lead back to the recording: performer, title, stem, loop or one-shot, BPM, key, start and end times, and the recording ID. This covers sample, chain, stem and MIDI downloads and Digitakt packs. Files sent to a Digitakt keep their short names.
- YouTube downloads save the credited artist, so songs whose title leaves it out still get a performer in their file names. Songs you already have get it when you analyze their link again.
- `pack.json` for Digitakt packs lists each sample's recording ID and exact start and end. `./cipher analyze` adds a `filename` to each sample.
- `./cipher` can now do each part on its own: `inspect` a file, find `chords`, split `stems` or `analyze` a whole song into a new folder. `batch` runs several requests in one go.
- `./cipher models` checks and downloads Dettato's weights for offline use, `doctor` lists what's installed, and `cache status` shows disk use. `./cipher --help --json` describes every command's input.
- The desktop app runs the same commands with `--cli`. Editing an existing MIDI file no longer installs the audio models.
- Desktop builds are made by hand now, not in CI.

## 0.2.0 (2026-12-25)

- Full analysis now uses Dettato instead of MuScriptor for multitrack MIDI. It runs locally without a Hugging Face login.
- `./cipher midi` transcribes a recording or filters existing MIDI. Pick instruments by name or number and save separate files with `--split`.
- `./cipher verify`, `repair` and `export` make listening reports, save corrected WAVs and build sample packs with matching drums, cue points and credits. Each command returns versioned JSON with file paths or a structured error.
- Very short hits and cues no longer break Digitakt pack exports.
- Per-stem MIDI now uses basic-pitch's ONNX model on every OS. It writes the same notes as before, so Windows and Linux no longer install TensorFlow and macOS no longer installs coremltools. The first-launch download is smaller, and the security alerts for the old keras and protobuf are gone.
- Cipher runs on Python 3.14 instead of 3.11. The desktop app downloads it and reinstalls its libraries on the next launch.
- Dig no longer says a stem is used up while it still has unsampled windows. It used to give up after 300 random tries, which missed the last few gaps in a well-dug stem.

## 2026-11-26

- Cleaner stems. A Mel-Band RoFormer model now takes the vocals, and Demucs splits the rest. On the MUSDB18 test songs vocals are 2.9 dB cleaner, and drums, bass and other are cleaner too. Horn- or organ-led instrumentals can now leak into the vocal stem. Separation takes a few minutes per song instead of under one. Report: [docs/stems-and-grids.md](docs/stems-and-grids.md).
- A better beat grid, from phrase-dj's benchmark: beatgrid for steady music, Beat This! for bands that drift. Against djay Pro's grids, 77% of beats now land within 15 ms (46% before), and bars start on the real bar 1 on 3 songs in 5 (1 in 10 before). The step that snapped beats onto drum hits is gone, along with `beatgrid.py --all`; use Analyze Again for older songs.
- Analyze Again with new stems now redoes lyrics and per-stem MIDI. Before, it kept the ones made from the old stems.
- **+ similar** on a loop or phrase now cuts its neighbours on the bar grid first: the bars just before and after, and a half- and double-length version from the same bar line. Then two sound-alikes from elsewhere in the song.
- Loops and phrases start just before their first hit. A cut on the bar line now moves onto the attack there, a couple of ms early, keeping its length. Drum loops that clipped the front of their first hit went from 60% to 5%.
- Loops repeat seamlessly. Each one ends just before the next bar's hit, and its last few ms blend into the audio before its start, in Digitakt packs too. Drum loops whose length was off by more than 3 ms went from 67% to 12%, and flams at the loop point from 40% to 14%. Takes the song plays twice in a row now come first, which also picks the pattern's real length: 44% of loops and phrases are followed by the same pattern, up from about a third.
- Drum one-hits hold one sound. They used to run up to the next hit the onset detector found, which lands a frame or two into that hit, so 72% caught the front of it. Now each ends 15 ms before the next hit's attack, found in the audio itself.
- Works on a phone: the library, job page, song report, samples list and Digitakt packs fit a narrow screen with no sideways scroll. The samples list stacks each sample, and Digitakt packs keep Build Pack pinned to the bottom.
- Easier with a keyboard and a screen reader: visible focus rings, named icon buttons, chords and lyric lines you can tab to, and play buttons that say whether they're playing.
- Failed jobs drop off the library once their song has been analysed since.
- Removed the old raw chop modes (`--mode grid` and friends), the `phrase` and `onset-snap` comparison strategies, and `evaluate_chops.py`.

## 2026-11-22

- Keep beat detection from crashing on some songs with long quiet intros or outros.
- Load the optional Digitakt and Digitone MCP servers when opening this project in an MCP client, without requiring connected hardware.

## 2026-11-21

- Keep every stem playhead aligned with the full-song player, so the track rows show the same point in the song.
- Retry once after a native analysis crash, reusing downloaded audio, separated stems and any completed transcription work.

## 2026-10-27

- Hover a sample card or row for a play / pause button, and press space to play the one under the mouse. **Send to Digitakt** in the trim bar (or T) sends one sample, and sends skip files the Digitakt already has (**Send all again** forces them). **Beats** on a song page draws beats and numbered bars over the waveform, and the trim bar shows bars, numbers and 16ths.
- Drum hits and stabs show their note when the pitch is steady, like "drum hit G2", and Digitakt packs use it in file names. Trim anything to 1 second or less and it gets classified as a stab. Loops and phrases don't get a note; go by the song key instead. Most drum hits get no note, which is the honest answer for snares and hats.
- Line the beat grid up with the drum hits. The beat tracker was landing 30-50 ms late, so drum loops started just after their first hit. Now 9 in 10 drum loops start 0-5 ms before the hit. Loose or drifting songs keep their feel, since beats only move onto a hit within 20 ms. Existing samples were re-aligned in place, and trims and cues still point at the same audio.
- One-hits start 1 ms before their attack, even on a busy kit. Before, a hit on a ringing kit could start 10 ms early, or after its attack had begun.
- Analyze Again keeps your work. Starred, trimmed and chained samples carry over as the older version, and every starred sample also gets a new version cut on the new grid, so you can compare them and unstar the one you don't want. Other old samples are replaced.
- **Cut Samples at Playhead** in a stem's **…** menu cuts right where that stem is playing: 1- and 2-bar samples from the bar line, plus the drum hit you just heard or the sung phrase around it.
- A song cut more than once shows **v1** or **v2** on each sample, and the samples page can show the latest version only. Select a sample and its other versions light up in gold with what changed (like "starts 12 ms earlier · 0.3 s shorter"), and the samples its Similar search found light up in pink. Similar, Cut More Samples, Use Whole Stem and Dig on the song page now add the new cards in place instead of reloading.

## 2026-10-25

- Turn any sample into a Digitakt sample chain from its trim bar: pick 4 to 64 equal slices, or **Cues** to cut where you want. C adds a cue at the playhead, double-click adds one, drag to move, Delete or Option-click to remove, and **Beats** or **Hits** place them for you. Click a piece or press 1 to 9 to hear it, **↓ Chain** downloads the WAV, and packs include it. Shift + left or right nudges the selected edge or cue by a 16th note on both pages, with Option by 1 ms.
- The song page's Samples section gets the samples page's tools. Click a card (or move with the arrow keys) and its trim bar docks under the grid, so trims play live and the top waveform marks the trimmed part. **✕** or X drops a card with Undo, S stars it, and **Dig** or D cuts a new sample from the song and plays it. Cards show **dug** and **trimmed**, and their waveforms show the trim. **Open in Samples** jumps to the samples page, and a `#sample=` link selects a card.
- The samples page draws a small waveform per row in its stem's color, uses the song page's fonts and controls, and links each row back to its card on the song page. `/samples?song=<slug>&file=<file>` opens one sample with its trim bar.
- The site nav stays pinned to the top of every page, with library, samples and digitakt packs as small pills like the report's tabs. A report's song bar sticks right under it, and its mini player is about 10% taller.
- The top of each report has a quick read on the song. Tags like **Vocals** or **Instrumental**, **No drums**, **Drum-heavy**, the instruments you can hear, tempo and key come from the stems and analysis. Below them, each section's main chords appear, with sections that play the same chords grouped and ↻ marking a chord loop. Click one to jump to that spot in Chords & Lyrics.
- The song waveform at the top of a report now follows whatever is playing. Play a stem and a playhead in the stem's color runs across the big waveform and the top bar, while the section buttons and lyrics follow along. While a stem plays, clicking the song waveform, a section or a lyric line moves that stem there instead of switching to the full mix. Samples get the same box and playhead on the big waveform.
- **Dig** (or press D) cuts a random part of a song that no sample covers yet. It starts on a beat and is 1, 2 or 4 bars long, or sometimes an odd 3, 5, 6 or 7 beats, then plays right away.
- **Drop** a dead end with ✕ (or X). It hides, the next sample plays, and Dig never cuts there again. Undo it from the toast, or restore it from **Dropped**.
- Star samples on the samples page, the report and the Digitakt page, then **Add starred** to a pack.
- Trim any sample with start and end handles under the player. The loop keeps playing while you drag, and handles snap to beats, hits and zero crossings. Trims can reach past the original cut, and packs use them.
- Filter samples by how Cipher found them: the first cut, **+ samples**, or **+ similar**.
- Digitakt packs can add chains for the Slice machine: **Chain the hits** puts one-shots into one file of 4 to 64 equal slices, and **Slice loops** adds a copy of each loop cut on the beat grid.

## 2026-10-19

- Tidy the browser nav: the same 12px size on every page, **‹ back** only when the last page was a Cipher page, a breadcrumb only on song and job pages, and no fps/clock readout.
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
