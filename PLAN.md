# Next

See [the stem and beat grid measurements](docs/stems-and-grids.md) before
changing the models. The benchmark inputs aren't all available anymore.

1. Move the large inline HTML in `serve.py` into static files.
2. Cache key, chord and beat analysis per source file.
3. Add CLAP embeddings per sample, for text search ("snappy 808 snare") and finding similar sounds.
4. Downbeats: bar 1 matches djay's on about two thirds of songs. Try combining beatgrid's and Beat This!'s downbeat votes.
5. Store stems as FLAC once decode cost is measured.
6. Play samples as regions of the source stem and only render WAVs on download. That saves about 1 GB per song.
7. Let a Digitakt loop run 8 or 16 bars from the same downbeat, using the song's full beat grid.
