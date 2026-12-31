"""Exercise the installed stdio entry point. With a path, do one real resume and spawn."""

import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    args = StdioServerParameters(
        command=str(Path.home() / ".local/bin/ds-worker"), args=["mcp"]
    )
    async with (
        stdio_client(args) as (read, write),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        names = sorted(t.name for t in (await client.list_tools()).tools)
        print(names, flush=True)
        assert names == sorted(
            [
                "ds_apply",
                "ds_diff",
                "ds_logs",
                "ds_summary",
                "ds_project",
                "ds_pipeline",
                "ds_rollback",
                "ds_send",
                "ds_test",
                "ds_usage",
                "ds_wait_any",
                "ds_list",
                "ds_resume",
                "ds_spawn",
                "ds_stop",
                "ds_wait",
            ]
        )

        async def call(tool, **kw):
            res = await client.call_tool(tool, kw)
            assert not res.isError, res.content
            print(tool, str(res.structuredContent)[:650], flush=True)
            return res.structuredContent

        await call("ds_list", limit=2)
        invalid = await client.call_tool("ds_spawn", {"task": "no", "cwd": "relative"})
        assert invalid.isError
        if len(sys.argv) == 3:
            key, cwd = sys.argv[1:]
            before = (await call("ds_wait", id=key, seconds=0))["session"]
            a = await call(
                "ds_resume",
                id=key,
                task="Add one unittest for the same function in test_example.py. Use only the standard library.",
                wait_seconds=0,
            )
            b = await call(
                "ds_spawn",
                task="Review the staged file only. In one sentence state what is wrong. Do not edit any files.",
                cwd=cwd,
                files=["example.py"],
                mode="review",
                name="review",
                wait_seconds=0,
            )
            await call("ds_list")
            for job in (a, b):
                data = await call("ds_wait", id=job["id"], seconds=40)
                assert data["status"] == "done", data
                if job == a:
                    assert data["session"] == before
                    assert set(data["changed"]) == {"example.py", "test_example.py"}
                else:
                    assert not data["changed"]
                await call("ds_diff", id=job["id"])
        elif len(sys.argv) == 2:
            raise ValueError("For a reviewed application, pass --apply ID REVISION")
        elif len(sys.argv) == 4 and sys.argv[1] == "--apply":
            await call("ds_apply", id=sys.argv[2], revision=sys.argv[3])


if __name__ == "__main__":
    asyncio.run(main())
