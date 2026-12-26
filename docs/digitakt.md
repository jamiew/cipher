# Digitakt packs

Pick samples, choose Digitakt or Digitakt II, and click **Build pack**. You get a folder per song in `exports/<pack>/` and a zip you can drag into Elektron Transfer.

- Files are 48 kHz, 16-bit and normalized to -1 dBFS. They're mono for Digitakt and stereo for Digitakt II.
- Steady bar-length phrases become loops. Each bar is stretched onto the song's whole-number BPM and cut to the exact length, with short names like `drum loop 2bar 89bpm`. Everything else keeps a plain short name, like `drum hit` or `vocal phrase`.
- Trims apply. **Add starred** picks everything you starred.
- For the Slice machine, **Chain the hits** puts up to 64 one-shots in `chains/hit chain 16 slices.wav`. **Slice loops** adds a copy of each loop with `32 slices` in its name. On the Digitakt, load the file into a Slice track and set GRID to the number in its name.
- A sample with its own chain from the trim bar also gets a copy with `chain 16 slices` in its name. Cue pieces each start their own equal slice, padded with silence, so GRID still lines up.
- Files get their full [names](cli.md#file-names). `pack.json` also lists each file's recording ID, exact start and end, and short name.
- **Send to Digitakt** uploads the pack to `+Drive/cipher/<pack>/` over USB, under the short names so they stay readable on the device. It needs `brew install elektroid` and the Digitakt plugged in. Close Elektron Transfer first, since both can't use the USB port at once.
- Sends skip files the Digitakt already has unchanged. Click **Send all again** to send everything anyway, for example after deleting files on the device. **Send to Digitakt** in a sample's trim bar (or T) sends just that sample to `+Drive/cipher/singles/<song>/`.

## Play the Digitakt from an agent

The project `.mcp.json` also loads the optional Digitakt and Digitone servers in MCP clients. It uses a local checkout at `$HOME/dev/mcp/digitakt-midi-mcp`; adjust that path if yours lives elsewhere. Neither device needs to be plugged in for the servers to start, and Cipher's app and web server stay independent of them. In OMP, run `/mcp reload` after adding the configuration, or `/mcp reconnect digitakt` after plugging in the device. These servers target the original machines, not Digitakt II or Digitone II.
