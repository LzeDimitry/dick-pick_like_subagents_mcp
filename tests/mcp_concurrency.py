"""Measure responsiveness on ONE stdio connection. No model, no real job access."""

import asyncio
import sys
import tempfile
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
KEY = "0000000aaa"


def fixture():
    import server
    import worker as w

    with tempfile.TemporaryDirectory() as tmp:
        w.ROOT = Path(tmp)
        job = w.ROOT / KEY
        job.mkdir()
        w.store(
            job,
            {
                "id": KEY,
                "turn": 1,
                "name": "long task",
                "status": "running",
                "cwd": tmp,
                "start": time.time(),
                "unit": "simulated",
                "tools": 0,
            },
        )
        w.state = w.load
        server.mcp.run()


async def check():
    config = StdioServerParameters(
        command=sys.executable, args=[str(Path(__file__).resolve()), "serve"]
    )
    async with stdio_client(config) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        pending = asyncio.create_task(
            session.call_tool("ds_wait", {"id": KEY, "seconds": 2})
        )
        await asyncio.sleep(0.15)
        start = time.monotonic()
        listing = await session.call_tool("ds_list", {"limit": 1})
        delay = time.monotonic() - start
        print(f"ds_list during 2s ds_wait: {delay:.3f}s")
        assert not listing.isError and KEY in str(listing.content)
        first = not pending.done()
        result = await pending
        assert result.structuredContent["status"] == "running"
        return first


if __name__ == "__main__":
    if "serve" in sys.argv:
        fixture()
    else:
        assert asyncio.run(check()), "ds_wait blocked ds_list"
