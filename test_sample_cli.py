import json
import subprocess
import sys
import zipfile
from pathlib import Path

import numpy as np
import pretty_midi
import pytest
import soundfile as sf

from sample_cli import arguments, main, run


def test_midi_selection_preserves_timing_drums_and_source_order(tmp_path, capsys):
    src = tmp_path / "mix.mid"
    midi = pretty_midi.PrettyMIDI(initial_tempo=96)
    for name in ("Double Bass", "Synth Bass", "Kit"):
        inst = pretty_midi.Instrument(0, is_drum=name == "Kit", name=name)
        inst.notes.append(pretty_midi.Note(80, 42, 0.25, 0.5))
        midi.instruments.append(inst)
    midi.write(str(src))
    out = tmp_path / "parts"
    request = {"input": str(src), "out": str(out), "tracks": "3,BASS,1", "exclude": "synth", "split": True}
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request))
    assert main(["midi", "--json", str(path)]) == 0
    sample = json.loads(capsys.readouterr().out)["samples"][0]
    mix = pretty_midi.PrettyMIDI(str(out / sample["path"]))
    assert [i.name for i in mix.instruments] == ["Double Bass", "Kit"]
    assert [row["number"] for row in sample["tracks"]] == [1, 3]
    for row in sample["tracks"]:
        part = pretty_midi.PrettyMIDI(str(out / row["path"]))
        (inst,) = part.instruments
        assert inst.is_drum == (row["number"] == 3)
        assert part.get_tempo_changes()[1][0] == pytest.approx(96)
        assert inst.notes[0].start == pytest.approx(0.25)
    for flags in (["--tracks", "bass,missing"], ["--exclude", "bass,drums"], ["--tracks", "0"]):
        dest = tmp_path / "failed"
        with pytest.raises(ValueError):
            run(arguments(["midi", str(src), "--out", str(dest), *flags]))
        assert not dest.exists()


def test_inspect_audio_and_selectable_midi_parts(tmp_path, capsys):
    audio = tmp_path / "audio.wav"
    sf.write(audio, np.zeros((8000, 2)), 16000)
    assert main(["inspect", str(audio)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema_version"] == 1 and data["status"] == "ok" and data["command"] == "inspect"
    assert data["out"] is None
    row = data["samples"][0]
    assert row["source"] == str(audio.resolve()) and row["path"] == audio.name
    assert (row["channels"], row["sample_rate"], row["duration"]) == (2, 16000, 0.5)
    midi = pretty_midi.PrettyMIDI()
    inst = pretty_midi.Instrument(0, is_drum=True)
    inst.notes.append(pretty_midi.Note(80, 42, 0.25, 0.5))
    midi.instruments.append(inst)
    src = tmp_path / "beat.mid"
    midi.write(str(src))
    assert main(["inspect", str(src)]) == 0
    row = json.loads(capsys.readouterr().out)["samples"][0]
    assert row["tracks"] == [{"number": 1, "name": "drums", "notes": 1, "drums": True}]
    assert set(tmp_path.iterdir()) == {audio, src}


def test_nested_repair_preserves_original_and_existing_output(tmp_path):
    root = tmp_path / "hits"
    src = root / "kit" / "snare.WAV"
    src.parent.mkdir(parents=True)
    y = np.zeros(48000)
    y[4800:5400] = 0.8
    y[12000:13000] = 0.7
    sf.write(src, y, 48000)
    original = src.read_bytes()
    out = tmp_path / "clean"
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"input": str(root), "out": str(out), "hit": True}))
    args = arguments(["repair", "--json", str(request)])
    result = run(args)
    row = result["samples"][0]
    assert result["schema_version"] == 1 and result["command"] == "repair"
    assert row["path"] == "kit/snare.WAV" and row["source"] == str(src.resolve())
    assert {"second hit", "late attack"} <= set(row["before"]["flags"])
    fixed, _ = sf.read(out / "kit" / src.name)
    assert 0 < np.argmax(fixed) < 100 and 5000 < len(fixed) < 7200
    assert src.read_bytes() == original
    with pytest.raises(FileExistsError):
        run(args)
    np.testing.assert_array_equal(sf.read(out / "kit" / src.name)[0], fixed)


def test_report_click_does_not_restart_on_join(tmp_path):
    src = tmp_path / "a&b.wav"
    out = tmp_path / "preview"
    sf.write(src, np.zeros(6000), 8000)
    result = run(arguments(["verify", str(src), "--out", str(out), "--bpm", "120", "--bars", "1"]))
    row = result["samples"][0]
    assert result["report"] == "index.html"
    assert row["preview"]["before"]["metronome"] == "audio/0000-before-metronome.wav"
    assert row["stretch_skipped"] and row["before"]["score"] == 0
    assert "a&amp;b.wav" in (out / "index.html").read_text()
    click, _ = sf.read(out / row["preview"]["before"]["metronome"])
    assert len(click) == 18000 and click[8000:8100].max() > 0.1 and not click[6000:6100].any()


def test_repair_stretches_stereo_and_smooths_the_join(tmp_path):
    src = tmp_path / "loop.wav"
    out = tmp_path / "fixed"
    y = np.linspace(-0.5, 0.5, 97000)
    sf.write(src, np.column_stack((y, -y)), 48000)
    row = run(arguments(["repair", str(src), "--out", str(out), "--bpm", "120", "--bars", "1"]))["samples"][0]
    assert row["before"]["drift_ms"] > 20 and row["after"]["drift_ms"] == 0
    fixed, _ = sf.read(out / src.name)
    assert fixed.shape == (96000, 2) and np.abs(fixed).max() > 0.1
    np.testing.assert_allclose(fixed[0], fixed[-1])


def test_no_args_shows_help_without_reading_stdin(capsys):
    with pytest.raises(SystemExit) as exit_status:
        main([])
    assert exit_status.value.code == 0
    output = capsys.readouterr()
    assert not output.err and "cipher verify" in output.out and "--json" in output.out


def test_agent_help_lists_runnable_examples(capsys, tmp_path):
    with pytest.raises(SystemExit) as exit_status:
        main(["--help", "--json"])
    assert exit_status.value.code == 0
    catalog = json.loads(capsys.readouterr().out)
    assert catalog["schema_version"] == 1
    assert {"schema_version", "status", "command", "out", "samples"} <= set(catalog["success"]["fields"])
    commands = catalog["commands"]
    for name in ("inspect", "chords", "analyze", "stems", "midi", "verify", "repair", "export"):
        args = arguments(commands[name]["example"].split()[1:])
        assert args.command == name
        request = tmp_path / "request.json"
        request.write_text(json.dumps(commands[name]["json_example"]))
        assert arguments([name, "--json", str(request)]) == args


def test_batch_keeps_successes_and_continues_after_errors(tmp_path, capsys):
    src = tmp_path / "hit.wav"
    sf.write(src, np.ones(2400) * 0.1, 48000)
    first = tmp_path / "one"
    last = tmp_path / "two"
    job = {"command": "repair", "input": str(src), "out": str(first), "hit": True}
    jobs = [job, job, {"command": "batch"}, {**job, "input": str(first / src.name), "out": str(last)}]
    path = tmp_path / "batch.json"
    path.write_text(json.dumps(jobs))
    assert main(["batch", "--json", str(path)]) == 1
    results = json.loads(capsys.readouterr().err)["results"]
    assert [r["status"] for r in results] == ["ok", "error", "error", "ok"]
    assert results[1]["error"]["code"] == "io_error"
    assert (last / src.name).is_file()


def test_machine_help_describes_json_value_types_and_choices(capsys):
    with pytest.raises(SystemExit):
        main(["--help", "--json"])
    commands = json.loads(capsys.readouterr().out)["commands"]
    for command in commands.values():
        schema = command["input_schema"]
        assert set(schema["required"]) <= command["json_example"].keys() <= schema["properties"].keys()
    props = commands["export"]["input_schema"]["properties"]
    assert props["profile"]["default"] in props["profile"]["enum"]
    assert props["slices"]["type"] == "integer"
    assert props["bpm"]["type"] == "number"
    midi = commands["midi"]["input_schema"]
    assert set(midi["required"]) == {"input", "out"}
    assert midi["properties"]["split"]["type"] == "boolean"
    assert midi["properties"]["tracks"]["type"] == "string"


def test_chord_timeline_spans_the_recording_offline(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    src = tmp_path / "triad.wav"
    sr = 22050
    t = np.arange(4 * sr) / sr
    triad = np.sin(2 * np.pi * t[:, None] * np.array([261.63, 329.63, 392]))
    sf.write(src, 0.2 * triad.sum(axis=1), sr)
    out = tmp_path / "harmony"
    assert main(["chords", str(src), "--out", str(out)]) == 0
    row = json.loads(capsys.readouterr().out)["samples"][0]
    chords = json.loads((out / row["path"]).read_text())
    assert chords[0]["start"] == 0 and chords[-1]["end"] == 4
    assert sum(c["end"] - c["start"] for c in chords if c["chord"] == "C") > 3
    assert row["key"]["key"] == "C major"


@pytest.mark.parametrize("options", [["--only", "vocals,unknown"], ["--model", "fission-small", "--only", "piano"]])
def test_invalid_stem_leaves_no_output(tmp_path, capsys, options):
    src = tmp_path / "song.wav"
    sf.write(src, np.zeros(8000), 8000)
    out = tmp_path / "parts"
    assert main(["stems", str(src), *options, "--out", str(out)]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "invalid_request"
    assert not out.exists()


def test_incomplete_local_weights_never_download(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DETTATO_WEIGHTS", str(tmp_path))
    folder = tmp_path / "dettato"
    folder.mkdir()
    (folder / "config.json").write_bytes(b"{}")
    assert main(["models", "list"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert not result["ready"] and result["bytes"] == 2
    stage = next(s for s in result["stages"] if s["stage"] == "transcriber")
    assert stage["missing"] == ["model.safetensors"]
    assert main(["models", "install", "dettato"]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "io_error"
    assert not (folder / "model.safetensors").exists()


def test_doctor_does_not_create_a_missing_library(tmp_path, monkeypatch, capsys):
    import fs_utils

    root = tmp_path / "missing" / "library"
    monkeypatch.setattr(fs_utils, "DATA_ROOT", root)
    monkeypatch.setenv("PATH", "")
    assert main(["doctor"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert not result["optional_tools"]["whisperkit-cli"]
    assert result["free_bytes"] > 0
    assert not root.parent.exists()


def test_storage_counts_stems_separately_and_skips_links(tmp_path, monkeypatch, capsys):
    import fs_utils

    monkeypatch.setattr(fs_utils, "DATA_ROOT", tmp_path)
    for folder in ("analysis/stems/model/song", "analysis/_cache", "analysis/song/samples", "exports"):
        path = tmp_path / folder
        path.mkdir(parents=True)
        (path / "item").write_bytes(b"abc")
    if sys.platform != "win32":
        (tmp_path / "media").symlink_to(tmp_path / "exports", target_is_directory=True)
        (tmp_path / "exports" / "alias").symlink_to(tmp_path / "exports" / "item")
    assert main(["cache", "status"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["bytes"] == 12 and result["skipped"] == 0
    assert result["groups"]["media"]["bytes"] == 0
    assert result["groups"]["analysis"] == {"bytes": 3, "files": 1}
    assert result["groups"]["stems"]["bytes"] == result["groups"]["cache"]["bytes"] == 3


def test_batch_skips_jobs_that_would_read_a_failed_jobs_old_files(tmp_path, capsys):
    src = tmp_path / "hit.wav"
    stale = tmp_path / "clean"
    stale.mkdir()
    for path in (src, stale / src.name):
        sf.write(path, np.ones(2400) * 0.1, 48000)
    jobs = [
        {"command": "repair", "input": str(src), "out": str(stale), "hit": True},
        {"command": "repair", "input": str(stale / src.name), "out": str(tmp_path / "next"), "hit": True},
        {"command": "inspect", "input": str(src)},
    ]
    path = tmp_path / "batch.json"
    path.write_text(json.dumps(jobs))
    assert main(["batch", "--json", str(path)]) == 1
    results = json.loads(capsys.readouterr().err)["results"]
    assert [r["status"] for r in results] == ["error", "error", "ok"]
    assert "earlier job" in results[1]["error"]["message"]
    assert not (tmp_path / "next").exists()


def test_errors_are_versioned_json(capsys):
    assert main(["verify", "--json", "-", "extra"]) == 1
    error = json.loads(capsys.readouterr().err)
    assert error == {
        "schema_version": 1,
        "status": "error",
        "error": {"code": "invalid_request", "message": "Use cipher COMMAND --json FILE (or - for stdin)"},
    }


def test_wrapper_runs_from_another_directory(tmp_path):
    src = tmp_path / "hit.wav"
    sf.write(src, np.ones(480), 48000)
    root = Path(__file__).resolve().parent
    command = [sys.executable, root / "sample_cli.py"] if sys.platform == "win32" else [root / "cipher"]
    done = subprocess.run(
        [*command, "repair", src.name, "--out", "clean"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(done.stdout)["out"] == str(tmp_path / "clean")
    assert (tmp_path / "clean" / src.name).is_file()


def test_export_keeps_local_paths_out_of_shared_metadata(tmp_path):
    mix, drums, out = tmp_path / "mix.wav", tmp_path / "kit.wav", tmp_path / "pack"
    for src in (mix, drums):
        sf.write(src, np.ones(480), 48000)
    pack = run(arguments(["export", str(mix), "--drums", str(drums), "--out", str(out)]))
    row = pack["samples"][0]
    assert row["source"] == str(mix.resolve()) and row["drums_source"] == str(drums.resolve())
    manifest = (out / pack["manifest"]).read_bytes()
    with zipfile.ZipFile(out / pack["archive"]) as archive:
        assert archive.read("pack.json") == manifest
        assert set(archive.namelist()) == {"pack.json", "mix.wav", "mix drums.wav"}
    metadata = json.loads(manifest)
    assert json.dumps(str(tmp_path.resolve()))[1:-1] not in json.dumps(metadata)
    shared = metadata["samples"][0]
    assert "source" not in shared and "drums_source" not in shared
    assert (out / shared["path"]).is_file() and (out / shared["drums"]).is_file()


@pytest.mark.parametrize("command", ["verify", "repair", "export"])
def test_pack_commands_refuse_nested_or_existing_output(tmp_path, command):
    source = tmp_path / "source"
    source.mkdir()
    wav = source / "hit.wav"
    sf.write(wav, np.ones(480), 48000)
    existing = tmp_path / "existing"
    existing.mkdir()
    original = wav.read_bytes()
    with pytest.raises(ValueError, match="outside"):
        run(arguments([command, str(source), "--out", str(source / "new")]))
    with pytest.raises(FileExistsError):
        run(arguments([command, str(wav), "--out", str(existing)]))
    assert list(source.iterdir()) == [wav] and wav.read_bytes() == original
    assert not any(existing.iterdir())


def test_bad_file_does_not_leave_partial_pack(tmp_path):
    folder = tmp_path / "samples"
    folder.mkdir()
    sf.write(folder / "a.wav", np.ones(200), 48000)
    (folder / "b.wav").write_bytes(b"invalid")
    out = tmp_path / "pack"
    with pytest.raises(sf.SoundFileError):
        run(arguments(["export", str(folder), "--out", str(out)]))
    assert not out.exists()


def test_old_record_switch_from_json(tmp_path):
    request = tmp_path / "request.json"
    for command, value in (("stems", True), ("analyze", False)):
        request.write_text(json.dumps({"input": "a.wav", "out": "b", "old_record": value}))
        assert arguments([command, "--json", str(request)]).old_record is value
    request.write_text(json.dumps({"input": "a.wav", "out": "b", "old_record": True}))
    with pytest.raises(ValueError):
        arguments(["repair", "--json", str(request)])
