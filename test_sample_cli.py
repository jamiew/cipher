import json

import numpy as np
import pytest
import soundfile as sf

from sample_cli import arguments, run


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
    row = run(args)["samples"][0]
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
    row = run(arguments(["verify", str(src), "--out", str(out), "--bpm", "120", "--bars", "1"]))["samples"][0]
    assert row["stretch_skipped"] and row["before"]["score"] == 0
    assert "a&amp;b.wav" in (out / "index.html").read_text()
    click, _ = sf.read(out / "audio/0-before-click.wav")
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


def test_bad_file_does_not_leave_partial_pack(tmp_path):
    folder = tmp_path / "samples"
    folder.mkdir()
    sf.write(folder / "a.wav", np.ones(200), 48000)
    (folder / "b.wav").write_bytes(b"invalid")
    out = tmp_path / "pack"
    with pytest.raises(sf.SoundFileError):
        run(arguments(["export", str(folder), "--out", str(out)]))
    assert not out.exists()
