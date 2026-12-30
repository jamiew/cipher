# Digitakt packs

Pick samples or click **Add Starred** to select favorites across the library, even outside the current filters. Choose Digitakt or Digitakt II and click **Build Pack**. Cipher applies your trims.

- `exports/<pack>/` has one folder per song. `pack.json` lists the [file names](cli.md#file-names), short device names, source times and recording IDs when available. For chains, look under `parts`.
- `exports/<pack>.zip` contains just the WAVs. Extract them for Elektron Transfer. The separate [CLI export](cli.md#verify-repair-and-export) includes its manifest in the ZIP.

## Loops and chains

Cipher renders 48 kHz, 16-bit WAVs, mono for Digitakt and stereo for Digitakt II. It normalizes non-silent samples to a peak of -1 dBFS.

- **Loops** need 1, 2, 4, 8 or 16 bars and a steady grid. If the stretch would exceed 6%, Cipher keeps a phrase instead. Rubber Band aligns individual bars. Without it, Cipher stretches evenly to the target length.
- **Chain the hits** groups two or more unchained one-shots into files of up to 64 hits each.
- **Slice loops** adds a copy with 4, 8 or 16 slices per bar, up to 64 total. Set the Slice machine’s GRID to the count in the filename.
- **Saved chains** replace automatic slicing. Cipher pads cue pieces to equal lengths and cuts pieces longer than 8 seconds to fit.

## Send over USB

Install `elektroid` (`brew install elektroid` on macOS), connect the Digitakt and close Elektron Transfer. **Send to Digitakt** uses short names under `+Drive/cipher/<pack>/`. Press **T** in the trim bar to send one trimmed sample and its saved chain to `+Drive/cipher/singles/<song>/`.

Cipher remembers uploads by device model, destination and file contents. It doesn't check the +Drive. Choose **Send all again** after deleting files or switching to another unit of the same model.
