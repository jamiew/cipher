# Lyrics

*Last checked 2026-12-26.*

**The short version:** [WhisperKit](https://github.com/argmaxinc/argmax-oss-swift) transcribes the vocal stem on your Mac. It's optional, and we've never measured how accurate it is.

## What we use now

- `whisperkit-cli` runs on the vocal stem, not the full song, and gives a time for every word. The report uses those times to put each chord over the word being sung.
- Cipher doesn't pick a Whisper model. WhisperKit chooses one for your Mac (about 1.6 GB, from [these](https://huggingface.co/argmaxinc/whisperkit-coreml)), so two Macs can get different lyrics.
- Mac only. Without it, Cipher skips lyrics.
- The model is saved in `analysis/_cache/whisperkit`. WhisperKit's default is your Documents folder, which made macOS ask for access and hang the app.

## Known problems

- **Whisper was trained on speech.** Expect wrong words on fast, stacked or heavily processed vocals.
- **It can invent words** over instrumentals, because horns leak into the [vocal stem](stems.md#known-problems). Cipher uses this: a loud vocal stem with almost no words gets tagged as an instrumental.

## Tried and dropped

- **Lyrics gated on the bass stem** (a bug, fixed 2026-07-13). A song could lose its lyrics because its bass was quiet.
- **Chords spread evenly across each line** (until 2026-10-18). They drifted off the words, so now word times place them.

## What to watch for

- **Models made for singing.** Try [verso-lyrics-qwen3-asr](https://huggingface.co/tensorkelechi/verso-lyrics-qwen3-asr) against WhisperKit on ten songs with known lyrics. That would also give us our first accuracy number.
- **Aligning lyrics we already have.** [HyperSync](https://huggingface.co/HyperAGI/HyperSync-420M) times known lyrics to the singing. It's noncommercial.
