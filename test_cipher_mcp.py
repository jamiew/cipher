import asyncio
import sys
from pathlib import Path

import pretty_midi
from mcp import Client, StdioServerParameters


def test_local_agent_can_split_midi_but_not_leave_its_folder(tmp_path):
    folder = tmp_path / "recordings"
    folder.mkdir()
    midi = pretty_midi.PrettyMIDI()
    drums = pretty_midi.Instrument(0, is_drum=True)
    drums.notes.append(pretty_midi.Note(90, 42, 0, 0.2))
    midi.instruments.append(drums)
    midi.write(str(folder / "loop.mid"))
    midi.write(str(tmp_path / "outside.mid"))

    async def exercise():
        script = Path(__file__).with_name("cipher_mcp.py")
        params = StdioServerParameters(command=sys.executable, args=[str(script), str(folder)])
        async with Client(params) as client:
            for source, out, reason in [
                ("../outside.mid", "bad", "Choose a file in the configured folder"),
                ("loop.mid", "../bad", "Choose a new output folder name"),
            ]:
                response = await client.call_tool("midi", {"source": source, "out": out})
                assert response.is_error and reason in str(response.content)
            result = await client.call_tool("inspect", {"source": "loop.mid"})
            assert result.structured_content and result.structured_content["samples"][0]["tracks"][0]["name"] == "drums"
            assert [p.name for p in folder.iterdir()] == ["loop.mid"]
            # the CLI's own explanation reaches the agent
            response = await client.call_tool("midi", {"source": "loop.mid", "out": "none", "tracks": "tuba"})
            assert response.is_error and "tuba" in str(response.content)
            args = {"source": "loop.mid", "out": "parts", "split": True}
            result = await client.call_tool("midi", args)
            assert not result.is_error and result.structured_content
            track = result.structured_content["samples"][0]["tracks"][0]
            assert track["drums"] and (folder / "parts" / track["path"]).is_file()
            assert (await client.call_tool("midi", args)).is_error

    asyncio.run(exercise())
    assert not (tmp_path / "bad").exists() and not (folder / "bad").exists()
