import json
import struct
import zipfile
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from pack_export import export


def test_matched_stems_share_gain_length_and_wav_cues(tmp_path):
    source, drums = tmp_path / "mix.wav", tmp_path / "kit.wav"
    rel = Path("set/beat.wav")
    # Both files span 100 ms. Drums are quieter and arrive at the same time as the mix.
    sf.write(source, np.r_[np.zeros(2205), np.full(2205, 0.5)], 44100)
    sf.write(drums, np.r_[np.zeros(2400), np.full(2400, 0.125)], 48000)
    out = tmp_path / "out"
    pack = export([(source, rel)], out, "studio24", "By Zoë", 7, 117.5, 1, drums={rel: drums})
    row = pack["samples"][0]
    mix, rate = sf.read(out / rel)
    kit, _ = sf.read(out / row["drums"])
    assert rate == 48000 and kit.shape == mix.shape == (4800, 2)
    assert np.argmax(kit[:, 0] > 0.1) == np.argmax(mix[:, 0] > 0.4) == 2400
    np.testing.assert_allclose(kit[3000] * 4, mix[3000], atol=0.0001)
    expected = [0, 686, 1371, 2057, 2743, 3429, 4114]
    assert row["slice_frames"] == expected
    with zipfile.ZipFile(out / pack["archive"]) as archive:
        manifest = json.loads(archive.read("pack.json"))
        assert "source" not in manifest["samples"][0] and "drums_source" not in manifest["samples"][0]
        assert manifest["schema_version"] == 1 and manifest["credits"] == "By Zoë" and manifest["samples"] == [row]
        for name in (row["path"], row["drums"]):
            assert sf.info(out / name).subtype == "PCM_24"
            wav = archive.read(name)
            assert struct.unpack_from("<I", wav, 4)[0] == len(wav) - 8
            cue = wav.index(b"cue ")
            assert struct.unpack_from("<I", wav, cue + 8)[0] == 7
            offsets = [struct.unpack_from("<I", wav, cue + 32 + i * 24)[0] for i in range(7)]
            assert offsets == expected


@pytest.mark.parametrize("profile, channels", [("digitakt", 1), ("digitakt2", 2)])
def test_device_export_keeps_short_hits_and_channel_balance(tmp_path, profile, channels):
    source = tmp_path / "hit.wav"
    sf.write(source, np.array([[0.5, -0.25], [0, 0.25]]), 48000)
    path = tmp_path / "out" / source.name
    export([(source, Path(source.name))], path.parent, profile, "", 0, None, None)
    y, sr = sf.read(path, always_2d=True)
    assert y.shape == (2, channels) and sr == 48000 and sf.info(path).subtype == "PCM_16"
    expected = [[1], [1]] if channels == 1 else [[1, -0.5], [0, 0.5]]
    np.testing.assert_allclose(y, np.array(expected) * 10 ** (-1 / 20), atol=1 / 32768)


def test_rejects_mistimed_drums_and_colliding_names_before_writing_pair(tmp_path):
    mix, drums = tmp_path / "mix.wav", tmp_path / "drums.wav"
    sf.write(mix, np.ones(480), 48000)
    sf.write(drums, np.ones(479), 48000)
    rel = Path("loop.wav")
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="duration"):
        export([(mix, rel)], out, "studio24", "", 4, None, None, {rel: drums})
    with pytest.raises(ValueError, match="Duplicate"):
        export([(mix, rel), (drums, Path("loop drums.wav"))], out, "studio24", "", 4, None, None, {rel: drums})
    assert not (out / rel).exists()
