"""Fast regression checks for durable jobs, output swaps and telemetry."""

from __future__ import annotations

import json
import os
import signal
import tempfile
import threading
import time
from collections import Counter
from http.client import HTTPMessage
from io import BytesIO
from pathlib import Path
from urllib.request import Request

import numpy as np
import pretty_midi
import pytest
import soundfile as sf

import analyze
import job_runner
import pd2027
from chop import chop_stems
from chop_strategies import CURATED_PER_STEM_CAP, DRUM_LOOP_CAP
from fs_utils import atomic_build_directory
from job_store import load_jobs, save_job
from telemetry import emit


def test_pd2027_rejects_external_audio_and_redirects():
    page = "https://pd2027.evan-roth.com/recording/dc-123/"
    assert pd2027._audio_url(page, "/audio/yt/abcdefghijk.m4a") == (
        "https://pd2027.evan-roth.com/audio/yt/abcdefghijk.m4a",
        ".m4a",
    )
    archive = "https://archive.org/download/example/Side%20A.mp3"
    assert pd2027._audio_url(page, archive) == (archive, ".mp3")
    with pytest.raises(ValueError, match="Unsupported audio"):
        pd2027._audio_url(page, "//example.org/track.mp3")
    with pytest.raises(ValueError, match="Unexpected redirect"):
        pd2027._ArchiveRedirects().redirect_request(
            Request(archive), BytesIO(), 302, "", HTTPMessage(), "https://archive.org.example.org/"
        )


def test_job_roundtrip_is_atomic():
    with tempfile.TemporaryDirectory() as value:
        jobs_dir = Path(value)
        job = {
            "id": "abc12345",
            "status": "running",
            "started": time.time(),
            "pid": os.getpid(),
        }
        save_job(jobs_dir, job)
        loaded = load_jobs(jobs_dir)
        assert len(loaded) == 1
        assert loaded[0]["status"] == "running"
        assert not list(jobs_dir.glob("*.tmp"))


def test_dead_runner_is_recovered():
    with tempfile.TemporaryDirectory() as value:
        jobs_dir = Path(value)
        save_job(
            jobs_dir,
            {
                "id": "deadbeef",
                "status": "running",
                "started": time.time() - 30,
                "pid": 999_999_999,
            },
        )
        loaded = load_jobs(jobs_dir)
        assert loaded[0]["status"] == "interrupted"
        assert loaded[0]["ended"]


def test_latest_event_enriches_job():
    with tempfile.TemporaryDirectory() as value:
        jobs_dir = Path(value)
        events = jobs_dir / "cafebabe.events.jsonl"
        job = {
            "id": "cafebabe",
            "status": "running",
            "started": time.time(),
            "pid": os.getpid(),
            "events": str(events),
        }
        save_job(jobs_dir, job)
        previous = os.environ.get("CIPHER_EVENT_LOG")
        os.environ["CIPHER_EVENT_LOG"] = str(events)
        try:
            emit("samples", 84, "Extracting curated samples")
        finally:
            if previous is None:
                os.environ.pop("CIPHER_EVENT_LOG", None)
            else:
                os.environ["CIPHER_EVENT_LOG"] = previous
        loaded = load_jobs(jobs_dir)[0]
        assert loaded["stage"] == "samples"
        assert loaded["progress"] == 84
        assert json.loads(events.read_text())["message"] == "Extracting curated samples"


def test_concurrent_saves_keep_the_job_readable():
    with tempfile.TemporaryDirectory() as value:
        jobs_dir = Path(value)
        job = {"id": "abcdef12", "status": "done", "started": time.time()}
        errors: list[BaseException] = []

        def hammer():
            try:
                for _ in range(25):
                    save_job(jobs_dir, dict(job))
            except BaseException as exc:  # noqa: BLE001 - surfaced by the assert below
                errors.append(exc)

        threads = [threading.Thread(target=hammer) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        assert [j["id"] for j in load_jobs(jobs_dir)] == ["abcdef12"]
        assert not list(jobs_dir.glob("*.tmp"))


def test_finished_job_picks_up_the_report_slug_once():
    """The job page redirects to the report using the slug from the final `complete` event."""
    with tempfile.TemporaryDirectory() as value:
        jobs_dir = Path(value)
        events = jobs_dir / "feedface.events.jsonl"
        events.write_text(
            json.dumps({"stage": "report", "progress": 96})
            + "\n"
            + json.dumps({"stage": "complete", "progress": 100, "slug": "my-song"})
            + "\n"
        )
        save_job(
            jobs_dir,
            {"id": "feedface", "status": "done", "started": time.time(), "ended": time.time(), "events": str(events)},
        )
        job = load_jobs(jobs_dir)[0]
        assert (job["stage"], job["progress"], job["slug"]) == ("complete", 100, "my-song")
        # folded and persisted: later events no longer change a finished job
        events.write_text(json.dumps({"stage": "late", "slug": "other"}) + "\n")
        assert load_jobs(jobs_dir)[0]["slug"] == "my-song"


@pytest.mark.parametrize("outcome, status", [(0, "done"), (3, "error"), (OSError("no python"), "error")])
def test_runner_records_how_the_analysis_ended(tmp_path, monkeypatch, outcome, status):
    calls = []

    class FakeProc:
        pid = 4242

        def wait(self):
            return outcome

    def fake_popen(*args, **kwargs):
        calls.append(args)
        if isinstance(outcome, BaseException):
            raise outcome
        return FakeProc()

    monkeypatch.setattr(job_runner.subprocess, "Popen", fake_popen)
    job_file = tmp_path / "0badc0de.json"
    save_job(
        tmp_path,
        {
            "id": "0badc0de",
            "status": "queued",
            "src": "https://youtu.be/x",
            "log": str(tmp_path / "job.log"),
            "events": str(tmp_path / "ev.jsonl"),
        },
    )
    assert job_runner.main(str(job_file)) == (0 if status == "done" else 1)
    job = json.loads(job_file.read_text())
    assert job["status"] == status and job["ended"]
    assert len(calls) == 1
    if status == "error":
        assert job["error"]


@pytest.mark.parametrize(
    ("retry_outcome", "status"),
    [(0, "done"), (-signal.SIGSEGV, "error")],
)
def test_runner_retries_one_segmentation_fault(tmp_path, monkeypatch, retry_outcome, status):
    outcomes = iter((-signal.SIGSEGV, retry_outcome))
    calls = []

    class FakeProc:
        pid = 4242

        def __init__(self):
            self.outcome = next(outcomes)

        def wait(self):
            return self.outcome

    def fake_popen(*args, **kwargs):
        calls.append(args)
        return FakeProc()

    monkeypatch.setattr(job_runner.subprocess, "Popen", fake_popen)
    job_file = tmp_path / "0badc0de.json"
    log_file = tmp_path / "job.log"
    save_job(
        tmp_path,
        {
            "id": "0badc0de",
            "status": "queued",
            "src": "https://youtu.be/x",
            "log": str(log_file),
            "events": str(tmp_path / "ev.jsonl"),
        },
    )

    assert job_runner.main(str(job_file)) == (0 if status == "done" else 1)
    job = json.loads(job_file.read_text())
    assert job["status"] == status
    assert job["attempt"] == 2
    assert len(calls) == 2
    assert "retrying once with cached work" in log_file.read_text()
    if status == "error":
        assert job["error"] == "Analysis crashed with SIGSEGV after one automatic retry."


def test_bass_blend_preserves_the_combined_stems():
    import numpy as np

    from separate import _blend_bass

    bass = np.array([[0.6, -0.4], [0.1, 0.5]])
    other = np.array([[0.2, 0.1], [-0.2, -0.3]])
    original = bass + other
    stems = {"bass": bass, "other": other}
    _blend_bass(stems, np.array([[0.2, 0.2], [-0.3, 0.5]]))
    np.testing.assert_allclose(stems["bass"], [[0.4, -0.1], [-0.1, 0.5]])
    np.testing.assert_allclose(stems["bass"] + stems["other"], original)


def test_optional_model_rejects_corruption_and_reuses_verified_weights_offline(tmp_path, monkeypatch):
    import hashlib

    from model_cache import optional_weights

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    src = tmp_path / "weights.bin"
    digest = hashlib.sha256(b"valid").hexdigest()
    src.write_bytes(b"partial")
    assert optional_weights(src.as_uri(), digest) is None
    src.write_bytes(b"valid")
    path = optional_weights(src.as_uri(), digest)
    assert path and path.read_bytes() == b"valid"
    src.unlink()
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    assert optional_weights(src.as_uri(), digest) == path
    path.write_bytes(b"corrupt")
    assert optional_weights(src.as_uri(), digest) is None


def test_basic_pitch_transcribes_a_pitched_stem(tmp_path):
    """Runs basic-pitch's ONNX model, the only one installed, on a held A3."""
    sr = 44100
    t = np.arange(3 * sr) / sr
    harmonics = np.array([[1], [2], [3]])
    tone = (np.sin(2 * np.pi * 220.0 * harmonics * t) / harmonics).sum(axis=0)
    stem_dir = tmp_path / "stems"
    stem_dir.mkdir()
    sf.write(stem_dir / "piano.wav", (0.3 * tone).astype(np.float32), sr)

    written = analyze.run_basic_pitch(stem_dir, tmp_path / "midi", bpm=120.0)

    assert written == [tmp_path / "midi" / "piano_basic_pitch.mid"]
    pitches = {note.pitch for inst in pretty_midi.PrettyMIDI(str(written[0])).instruments for note in inst.notes}
    assert 57 in pitches


def test_failed_directory_build_keeps_previous_output():
    with tempfile.TemporaryDirectory() as value:
        target = Path(value) / "samples"
        target.mkdir()
        (target / "index.json").write_text("old")

        def fail(staging: Path):
            (staging / "index.json").write_text("partial")
            raise RuntimeError("failed")

        try:
            atomic_build_directory(target, fail)
        except RuntimeError:
            pass
        else:
            raise AssertionError("build should fail")
        assert (target / "index.json").read_text() == "old"
        assert not list(target.parent.glob(".samples.*"))


SR = 22050
BEATS = [i * 0.5 for i in range(33)]  # 120 bpm, 8 bars


def _synthetic_stems(stems: Path) -> None:
    """Write a small song: kick/hat drums, a repeating guitar, short vocal bursts, a piano
    that never repeats and an "other" stem that is only faint guitar bleed."""
    sr, beats = SR, BEATS
    n = int(16.5 * sr)
    t = np.arange(n) / sr
    rng = np.random.default_rng(0)
    decay = np.exp(-np.arange(2000) / 300)
    kick = (np.sin(2 * np.pi * 60 * np.arange(2000) / sr) * decay).astype(np.float32)
    hat = (np.diff(rng.standard_normal(2001)) * decay * 0.5).astype(np.float32)
    # two drum sounds, sixteen hits each
    drums = np.zeros(n, dtype=np.float32)
    for k, b in enumerate(beats):
        s = int(b * sr)
        hit = kick if k % 2 == 0 else hat
        drums[s : s + 2000] += 0.8 * hit[: n - s]
    # bar patterns A/B alternate so every phrase repeats
    guitar = np.zeros(n, dtype=np.float32)
    for k, b in enumerate(beats[:-1]):
        s, e = int(b * sr), int((b + 0.5) * sr)
        freq = (220, 330, 262, 294)[k % 4] * (1.5 if (k // 4) % 2 else 1.0)
        guitar[s:e] = 0.3 * np.sin(2 * np.pi * freq * t[s:e]) * np.exp(-np.arange(e - s) / 4000)
    # 30 short vocal bursts separated by silence — far more than the curated budget
    vocals = np.zeros(n, dtype=np.float32)
    for k in range(30):
        s = int((0.2 + k * 0.53) * sr)
        vocals[s : s + int(0.35 * sr)] = 0.3 * np.sin(2 * np.pi * 220 * t[s : s + int(0.35 * sr)])
    # a different note every bar: a real part that never repeats
    piano = np.zeros(n, dtype=np.float32)
    for k, b in enumerate(beats[:-1:4]):
        s, e = int(b * sr), int((b + 2.0) * sr)
        freq = 196.0 * 2 ** (k * 5 / 12)
        piano[s:e] = 0.3 * np.sin(2 * np.pi * freq * t[s:e]) * np.exp(-np.arange(e - s) / 8000)
    # bleed: a faint copy of the guitar, far below every other stem
    other = guitar * 0.003
    stems.mkdir(parents=True)
    for name, audio in {"drums": drums, "guitar": guitar, "vocals": vocals, "piano": piano, "other": other}.items():
        sf.write(stems / f"{name}.wav", audio, sr)


def test_curated_chop_samples_every_playing_stem():
    beats = BEATS
    with tempfile.TemporaryDirectory() as value:
        stems = Path(value) / "stems"
        _synthetic_stems(stems)
        target = Path(value) / "my-song" / "samples"
        index = atomic_build_directory(target, lambda staging: chop_stems(stems, staging, beats))
        samples = json.loads(index.read_text())["samples"]

        assert {s["source_song"] for s in samples} == {"my-song"}
        hits = [s for s in samples if s["stem"] == "drums" and s["mode"] == "oneshot"]
        assert len(hits) == 2  # one kick, one hat
        assert sum(s["stem"] == "drums" and s["mode"] == "loop" for s in samples) <= DRUM_LOOP_CAP
        others = [s for s in samples if s["stem"] != "drums"]
        assert {s["stem"] for s in others} == {"guitar", "vocals", "piano"}
        assert max(Counter(s["stem"] for s in others).values()) <= CURATED_PER_STEM_CAP
        on_disk = {str(p.relative_to(target)) for p in target.rglob("*.wav")}
        assert on_disk == {s["file"] for s in samples}


@pytest.fixture
def curated_song(tmp_path, monkeypatch):
    """A synthetic song with its curated sample set, under a throwaway analysis root."""
    import more_samples

    stems = tmp_path / "stems"
    _synthetic_stems(stems)
    song = tmp_path / "analysis" / "my-song"
    song.mkdir(parents=True)
    (song / "analysis.json").write_text(json.dumps({"stems_dir": str(stems)}))
    (song / "beats.txt").write_text("\n".join(map(str, BEATS)))
    chop_stems(stems, song / "samples", BEATS)
    monkeypatch.setattr(more_samples, "ANALYSIS_ROOT", tmp_path / "analysis")
    return song


def _index(song: Path) -> list[dict]:
    return json.loads((song / "samples" / "index.json").read_text())["samples"]


def test_more_samples_appends_new_cuts_that_do_not_overlap(curated_song):
    from more_samples import add_samples

    before = _index(curated_song)
    first = add_samples("my-song", "more", stem="vocals")
    second = add_samples("my-song", "more", stem="vocals")
    after = _index(curated_song)

    assert first and second
    assert after == before + first + second
    spans = sorted((r["start_sec"], r["start_sec"] + r["dur_sec"]) for r in after if r["stem"] == "vocals")
    assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))
    on_disk = {str(p.relative_to(curated_song / "samples")) for p in (curated_song / "samples").rglob("*.wav")}
    assert on_disk == {r["file"] for r in after}


def test_like_a_drum_hit_cuts_more_of_the_same_drum(curated_song):
    from more_samples import add_samples

    hits = [r for r in _index(curated_song) if r["mode"] == "oneshot"]
    kick = min(hits, key=lambda r: r["spectral_centroid_hz"])
    rows = add_samples("my-song", "like", file=kick["file"])

    assert rows and {r["like_of"] for r in rows} == {kick["file"]}
    # kicks land on even beats, hats on odd ones
    assert all(round(r["start_sec"] / 0.5) % 2 == 0 for r in rows)


def test_like_a_loop_cuts_its_neighbours_and_other_lengths_on_the_bar_grid(curated_song):
    from more_samples import add_samples

    add_samples("my-song", "at", stem="guitar", at=4.0)  # 1- and 2-bar cuts from bar 3 (bars are 2 s)
    two = next(
        r
        for r in _index(curated_song)
        if r["stem"] == "guitar" and r.get("bars") == 2 and abs(r["start_sec"] - 4.0) < 0.01
    )
    before = {(round(r["start_sec"], 2), r.get("bars")) for r in _index(curated_song) if r["stem"] == "guitar"}
    rows = add_samples("my-song", "like", file=two["file"])
    got = {(round(r["start_sec"], 2), r.get("bars")) for r in rows}

    # 2 bars either side and the 4-bar version; the 1-bar one was already cut, so not again
    assert {(0.0, 2), (8.0, 2), (4.0, 4)} - before <= got
    assert not got & before
    assert {r["like_of"] for r in rows} == {two["file"]}


def test_whole_stem_cuts_back_to_back_pieces_once(curated_song):
    from more_samples import add_samples

    rows = add_samples("my-song", "whole", stem="guitar")

    assert rows and {r["bars"] for r in rows} == {2}
    # with any identical 2-bar cut the curated set already had, the pieces tile the stem
    pieces = sorted(
        (r for r in _index(curated_song) if r["stem"] == "guitar" and r.get("bars") == 2), key=lambda r: r["start_sec"]
    )
    assert len(pieces) == 4  # 8 bars
    assert all(abs(a["start_sec"] + a["dur_sec"] - b["start_sec"]) < 0.01 for a, b in zip(pieces, pieces[1:]))
    assert add_samples("my-song", "whole", stem="guitar") == []


def test_curated_phrases_prefer_takes_the_song_loops(curated_song):
    # the guitar plays bar A then bar B over and over: a 2-bar take loops like the song, a 1-bar one doesn't
    rows = [r for r in _index(curated_song) if r["stem"] == "guitar" and r["mode"] == "phrase"]
    assert any(r.get("seamless") for r in rows)
    assert all(r["bars"] % 2 == 0 for r in rows if r.get("seamless"))


def test_dig_cuts_fresh_beat_aligned_windows_until_the_stem_runs_out(curated_song):
    from more_samples import add_samples

    dug = []
    for _ in range(40):
        rows = add_samples("my-song", "dig", stem="guitar")
        if not rows:
            break
        dug += rows
    else:
        pytest.fail("dig never ran out of guitar")
    assert dug and {r["added_by"] for r in dug} == {"dig"}
    assert all(any(abs(r["start_sec"] - b) < 0.01 for b in BEATS) for r in dug)
    spans = sorted(
        (r["start_sec"], r["start_sec"] + r["dur_sec"]) for r in _index(curated_song) if r["stem"] == "guitar"
    )
    assert all(a[1] <= b[0] + 0.01 for a, b in zip(spans, spans[1:]))  # nothing dug twice
    # anywhere: any stem but the bleed one
    assert all(r["stem"] != "other" for _ in range(5) for r in add_samples("my-song", "dig"))


def test_add_samples_rejects_unknown_input(curated_song):
    from more_samples import add_samples

    with pytest.raises(ValueError):
        add_samples("../my-song", "more", stem="guitar")
    with pytest.raises(ValueError):
        add_samples("my-song", "more", stem="kazoo")
    with pytest.raises(ValueError):
        add_samples("my-song", "like", file="drums/nope.wav")


def test_a_new_generation_keeps_marked_samples_and_recuts_the_starred_ones(curated_song):
    import lineage
    import marks
    from more_samples import add_samples

    root, song = curated_song.parent, curated_song.name
    old = _index(curated_song)
    star = next(r for r in old if r["stem"] == "guitar")
    hit = next(r for r in old if r["mode"] == "oneshot")
    dug = add_samples(song, "dig", stem="piano")[0]
    marks.update(root, song, star["file"], {"star": True})
    marks.update(root, song, hit["file"], {"trim": {"start": 0.0, "end": 0.1}})

    analysis = json.loads((curated_song / "analysis.json").read_text())
    lineage.rebuild(
        curated_song,
        lambda staging: chop_stems(Path(analysis["stems_dir"]), staging, BEATS),
        Path(analysis["stems_dir"]),
        BEATS,
        analysis,
    )
    rows = {r["file"]: r for r in _index(curated_song)}
    saved = marks.load(root)
    # the starred and trimmed samples are kept as v1, with their marks
    assert rows[f"v1/{star['file']}"]["generation"] == 1 and saved[f"{song}/v1/{star['file']}"] == {"star": True}
    assert saved[f"{song}/v1/{hit['file']}"]["trim"] == {"start": 0.0, "end": 0.1}
    assert (curated_song / "samples" / "v1" / star["file"]).is_file()
    # everything else is the new cut, and the unmarked dug sample is gone
    assert {r["generation"] for f, r in rows.items() if not f.startswith("v1/")} == {2}
    assert dug["file"] not in rows and f"v1/{dug['file']}" not in rows
    # the starred one has exactly one new version: the matching fresh cut, or a recut
    assert [r["generation"] for r in rows.values() if r.get("recut_of") == f"v1/{star['file']}"] == [2]
    assert not [r for r in rows.values() if r.get("recut_of") == f"v1/{hit['file']}"]  # only trimmed: no recut


def test_cutting_at_the_playhead_takes_the_bar_there_and_the_hit_just_heard(curated_song):
    from more_samples import add_samples

    t = BEATS[9] + 0.1  # 100 ms after the third bar's second beat
    rows = add_samples("my-song", "at", stem="drums", at=t)
    bar = BEATS[8]  # that bar's line
    loops = sorted((r["bars"], round(r["start_sec"], 2)) for r in rows if r["mode"] != "oneshot")
    assert loops == [(1, round(bar, 2)), (2, round(bar, 2))]
    hit = [r for r in rows if r["mode"] == "oneshot"]
    assert len(hit) == 1 and t - 0.3 <= hit[0]["start_sec"] <= t
    with pytest.raises(ValueError):  # the same cuts again: nothing new
        add_samples("my-song", "at", stem="drums", at=t)
