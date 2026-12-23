Work on main unless asked for a branch or sharing the checkout.

- Run `make check` before committing. Use targeted tests while editing.
- Treat `./cipher` JSON as a public contract: bump `SCHEMA_VERSION` for breaking changes and update README and tests together.
- Keep originals untouched. Write to a new folder and keep local paths out of shared packs.
- Use generated WAVs in tests. Never commit `analysis/`, `media/`, `exports/` or personal audio.
- For UI changes, check light and dark mode in a browser.
