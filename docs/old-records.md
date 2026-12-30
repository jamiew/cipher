# Old records

*Last checked 2026-12-29.*

Select **Old record** to remove clicks and hiss before separation and save the difference as a Crackle stem. Cipher may suggest it but never enables it automatically. On three noisy clips, the drum stem had 39 to 66% fewer detected clicks. The clean control didn't change.

Cleaning before separation worked better because the noise otherwise spread across stems.

## How well it works

![Clicks left in the drum stem](charts/old-records.png)

| Clicks per second in the drum stem, 40 s each | Normal | Old record mode |
|---|---:|---:|
| Darby Hicks | 8.3 | 3.8 |
| Sage Leaf | 10.3 | 3.5 |
| The Rosary | 22.9 | 13.9 |
| In the Pines (already clean) | 0.5 | 0.5 |

| Does it spot old records? | Flagged |
|---|---:|
| 1926 records | 239 of 298 (80%) |
| Modern songs used for tuning | 4 of 400 (1.0%) |
| Modern songs it hadn't seen | 8 of 385 (2.1%) |

The 1926 records were also used for tuning, so 80% may be a little generous. A program counted the clicks, not a person.

## Known problems

- **It takes a little music too.** On brassy records some of the band ends up in Crackle.
- **It leaves clicks behind** on the worst records.
- **It missed 59 of 298 transfers** on the 1926 tuning set. We haven't measured misses on a separate set of old records.

## Tried and dropped

| What | Why |
|---|---|
| Separating first, cleaning after | The crackle was already in the drums. Cleaning first left fewer clicks on all three crackly records. |
| Stronger click removal (threshold 2) | Fewer clicks, but the Crackle stem started to follow the band. We use 3. |
| Gentler click removal (4 and up) | Left too many clicks. |
| Spotting old records without needing a click | Flagged clean mono recordings that had nothing to remove. |
| Turning it on for every song | Modern music has nothing to clean, and it adds a step. |

## What to watch for

- **[LvW-DeCrackle](https://huggingface.co/Lucasgitguy-co/LvW-DeCrackle)** is a small model made for this, with an open license (Apache-2.0). Its own card says it missed its quality target. Try it first.
- **[Overtone](https://huggingface.co/mrfakename/overtone)** (Apache-2.0) restores music damaged by heavy MP3 compression. People like it, but it's built for a different problem.
- **[wax-to-studio-78rpm](https://huggingface.co/integer256/wax-to-studio-78rpm-v3)** was trained on 78s from 1912 to 1925. It's noncommercial, and it generates new sound, so it may invent things that weren't on the record.
