# Lyrics

*Last checked 2026-12-29.*

**The short version:** [WhisperKit](https://github.com/argmaxinc/argmax-oss-swift) transcribes the vocal stem on your Mac. It's optional, and we've never measured how accurate it is.

Standard and Full use `whisperkit-cli` when installed. Quick skips lyrics. WhisperKit [chooses a model](https://huggingface.co/argmaxinc/whisperkit-coreml) for your Mac. Cipher caches it under `analysis/_cache/whisperkit/` rather than Documents.

## Known problems

- **Whisper was trained on speech.** Expect wrong words on fast, stacked or heavily processed vocals.
- **It can invent words** when horns leak into the [vocal stem](stems.md#known-problems). With a transcript, the Vocals tag requires an audible vocal stem and at least 30 words. Without one, only the stem level counts.

## Tried and dropped

- **Lyrics gated on the bass stem** (a bug, fixed 2026-07-13). A song could lose its lyrics because its bass was quiet.
- **Chords spread evenly across each line** (until 2026-10-18). Cipher now uses word timestamps when available and falls back to line timing.

## What to watch for

- **Models made for singing.** Try [verso-lyrics-qwen3-asr](https://huggingface.co/tensorkelechi/verso-lyrics-qwen3-asr) against WhisperKit on ten songs with known lyrics. That would also give us our first accuracy number.
- **Aligning lyrics we already have.** [HyperSync](https://huggingface.co/HyperAGI/HyperSync-420M) times known lyrics to the singing. It's noncommercial.
