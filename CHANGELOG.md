# Changelog

## 2026-10-18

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
