import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from sample_cli import arguments, main, run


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
    commands = json.loads(capsys.readouterr().out)["commands"]
    for name in ("verify", "repair", "export"):
        args = arguments(commands[name]["example"].split()[1:])
        assert args.command == name and args.out
        request = tmp_path / "request.json"
        request.write_text(json.dumps(commands[name]["json_example"]))
        assert arguments([name, "--json", str(request)]) == args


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
    shared = json.loads((out / pack["manifest"]).read_text())["samples"][0]
    assert "source" not in shared and "drums_source" not in shared
    assert (out / shared["path"]).is_file() and (out / shared["drums"]).is_file()


def test_bad_file_does_not_leave_partial_pack(tmp_path):
    folder = tmp_path / "samples"
    folder.mkdir()
    sf.write(folder / "a.wav", np.ones(200), 48000)
    (folder / "b.wav").write_bytes(b"invalid")
    out = tmp_path / "pack"
    with pytest.raises(sf.SoundFileError):
        run(arguments(["export", str(folder), "--out", str(out)]))
    assert not out.exists()
