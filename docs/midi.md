# MIDI

*Last checked 2026-12-26.*

**The short version:** Cipher makes two kinds of MIDI. The standard profile turns each stem into notes with basic-pitch. The full profile and `./cipher midi` use Dettato, which hears the whole song and writes a track per instrument, drums included. We like Dettato a lot.

## What we use now

| File | Made by | Good for |
|---|---|---|
| `mix_dettato.mid` | [Dettato](https://github.com/kobimusic/dettato) on the original recording | Everything at once: instruments on their own tracks, and drums |
| `<stem>_basic_pitch.mid` | [basic-pitch](https://github.com/spotify/basic-pitch) on each stem except drums | One stem's notes and chords |
| `bass.mid` | pYIN pitch tracking on the bass stem | A clean, one-note-at-a-time bass line |

Dettato is four small models in a row, 28M parameters in all: [notes](https://huggingface.co/kobimusic/dettato), [repair](https://huggingface.co/kobimusic/dettato-evidence), [instruments](https://huggingface.co/kobimusic/dettato-grouper) and [drums](https://huggingface.co/kobimusic/dettato-drums).

All three keep the timing as played. Cipher sets the file's tempo to the song's but doesn't snap notes to the grid.

## How well it works

![Notes found in three generated tests](charts/midi.png)

| Generated tests, Dec 2026, F1 within 50 ms | Sustained | Plucked | Drums |
|---|---:|---:|---:|
| **Dettato** | **100%** | **100%** | **80%** |
| MuScriptor | 17% | 17% | 0% |

Dettato found all 18 drum hits and added 9 that weren't there. These are three short clips we generated, not real songs, so read them as a sanity check.

**Against the claim:** Dettato's author reports [59.2 against MuScriptor's 45.1](https://github.com/kobimusic/dettato#readme) on nine public test sets. We agree on the winner, and haven't tested real recordings with a known score. The author also warns that instrument names are only roughly right.

## Known problems

- **No drums below 40 kHz.** Dettato skips them on low-rate files.
- **Instrument names are a guess**, especially for synths.
- **basic-pitch hears bleed as notes**, so a leaky stem gives messy MIDI.
- basic-pitch and pYIN have never been scored here.

## Tried and dropped

| What | When | Why |
|---|---|---|
| basic-pitch on the full mix, at a fixed 120 BPM | until 2026-07-13 | It's made for one instrument at a time, and drums turned into stray notes. |
| [MuScriptor](https://huggingface.co/MuScriptor/muscriptor-large) for multitrack | 2026-07-13 to 2026-12-25 | Slow (about 5 minutes for a song, no faster on the GPU), needs a Hugging Face login, noncommercial, and less accurate than Dettato. |
| basic-pitch on TensorFlow | until 2026-12-13 | The ONNX version writes the same notes with a much smaller install. |
| [dettato.cpp](https://github.com/hidude562/dettato.cpp) ([#12](https://github.com/jamiew/cipher/pull/12)) | 2026-12 | The same model in C++. On one 4 s clip it found the same notes in 8.7 s against 6.1 s, and it needs its own build. |

Reports made before December 2026 still show their `mix_muscriptor.mid`.

## What to watch for

- **dettato.cpp getting faster.** It could drop the Python dependency for MIDI. Time it on a whole song next, since the 4 s test is mostly startup.
- **[Notra](https://huggingface.co/cyfrit/notra-1)**, a new 556M-parameter model with its own license. Untested.
- **[Aria](https://www.audioclear.app/aria)** claims to beat everyone on nine test sets, but it's a paid service, not a download.
