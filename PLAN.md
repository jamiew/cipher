# Next

Read the [deep dive](docs/README.md) for a feature before changing its model. Untested leads are in [research](docs/research.md#leads).

**Sound**

1. Find a replacement for Demucs. Its repo is archived, and its piano is weak.
2. Fix bar 1, which is wrong on about 2 songs in 5. Try combining beatgrid's and Beat This!'s downbeat votes.
3. Listen to old record mode on good speakers, then try LvW-DeCrackle against it.
4. Try S-KEY on the song minus vocals, as its authors suggest.
5. Measure lyrics on songs with known words. We have no number yet.

**Samples**

6. Add CLAP embeddings per sample, for text search ("snappy 808 snare") and finding similar sounds.
7. Let a Digitakt loop run 8 or 16 bars from the same downbeat, using the song's full beat grid.

**Speed and upkeep**

8. Cache key, chord and beat analysis per source file.
9. Play samples as regions of the source stem and only render WAVs on download. That saves about 1 GB per song.
10. Store stems as FLAC once decode cost is measured.
11. Move the large inline HTML in `serve.py` into static files.
