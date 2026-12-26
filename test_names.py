"""Download names: what they say, and that any song title gives a file name every OS accepts."""

from __future__ import annotations

import json

import pytest

import names


def _song(root, stem, **analysis):
    folder = root / "song"
    folder.mkdir()
    (folder / "analysis.json").write_text(json.dumps({"input": f"/gone/{stem}.webm"} | analysis))
    return names.load_song(root, "song")


def test_a_sample_name_carries_everything_known(tmp_path):
    song = _song(tmp_path, "Seal - Kiss (Official Video) [hDd2G_V1rzc]", bpm=129.2, key={"key": "C# minor"})
    loop = {"stem": "bass", "mode": "loop", "bars": 2, "start_sec": 61.3, "dur_sec": 3.72}
    assert names.library_file(song, loop) == "Seal - Kiss - bass loop 2bar 129bpm C#min 61.30-65.02 [hDd2G_V1rzc].wav"
    stab = {"stem": "bass", "mode": "phrase", "bars": 1, "start_sec": 0, "dur_sec": 0.5, "note": {"note": "A1"}}
    assert names.sample_name(song, stab, False) == "Seal - Kiss - bass one-shot A1 129bpm C#min 0.00-0.50 [hDd2G_V1rzc]"
    assert names.track_name(song, "vocals stem") == "Seal - Kiss - vocals stem 129bpm C#min [hDd2G_V1rzc]"


def test_unknown_parts_are_left_out(tmp_path):
    assert names.library_file(names.load_song(tmp_path, "gone"), {"stem": "drums"}) == "gone - drums phrase.wav"


@pytest.mark.parametrize(
    "stem, performer, title, recording_id",
    [
        ("Two Faced [abcDEF12345]", "Linkin Park", "Linkin Park - Two Faced", "abcDEF12345"),
        ("Linkin Park – Two Faced [abcDEF12345]", "Linkin Park", "Linkin Park - Two Faced", "abcDEF12345"),
        ("Black Bottom Stomp [DAHR-1926]", None, "Black Bottom Stomp", "DAHR-1926"),
        ("Song [Remix]", None, "Song (Remix)", None),
        ("Song [4K]", None, "Song", None),
        (".hidden - What？ 1⧸2 🎶 ＂Live＂ [abcDEF12345]", None, "hidden - What 1 2 Live", "abcDEF12345"),
        ("サカナクション - 新宝島 [abcDEF12345]", None, "サカナクション - 新宝島", "abcDEF12345"),
    ],
)
def test_song_titles_become_safe_names(tmp_path, stem, performer, title, recording_id):
    song = _song(tmp_path, stem, performer=performer)
    assert (song.title, song.recording_id) == (title, recording_id)


def test_the_longest_title_still_fits_in_a_file_name(tmp_path):
    song = _song(tmp_path, f"{'宝' * 80} [{'a1' * 16}]", bpm=120.0, key={"key": "C# minor"})
    row = {"stem": "vocals", "mode": "phrase", "bars": 16, "start_sec": 1234.5, "dur_sec": 32}
    name = names.sample_name(song, row, False, "chain 64 slices") + ".wav"
    assert len(name.encode()) <= 255
    assert name.endswith("1234.50-1266.50 [" + "a1" * 16 + "].wav")
