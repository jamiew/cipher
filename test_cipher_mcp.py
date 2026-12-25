import asyncio
import sys
from pathlib import Path

import pretty_midi
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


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
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            for source, out in [("../outside.mid", "bad"), ("loop.mid", "../bad")]:
                response = await client.call_tool("midi", {"source": source, "out": out})
                assert response.isError
            args = {"source": "loop.mid", "out": "parts", "split": True}
            result = await client.call_tool("midi", args)
            assert not result.isError and result.structuredContent
            track = result.structuredContent["samples"][0]["tracks"][0]
            assert track["drums"] and (folder / "parts" / track["path"]).is_file()
            assert (await client.call_tool("midi", args)).isError

    asyncio.run(exercise())
    assert not (tmp_path / "bad").exists() and not (folder / "bad").exists()
