"""Exercise all 16 MCP tools with real user services and a deterministic local model stub."""

import asyncio
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

STUB = r"""#!/usr/bin/python3
import json,sys,time
from pathlib import Path
stage=Path(sys.argv[1])
prompt=sys.stdin.read()
def emit(kind,**part):
    print(json.dumps({"type":kind,"sessionID":"fixture","part":part}),flush=True)
emit("step_start")
if prompt=="rate" and "--session" not in sys.argv:
    (stage/"saved").write_text("partial")
    emit("tool_use",tool="write",state={"status":"completed","input":{"path":"saved"}})
    print(json.dumps({"type":"error","sessionID":"fixture","error":{"data":{"statusCode":429,"responseHeaders":{"Retry-After":"6"}}}}),flush=True)
    sys.exit(1)
if "Continue the interrupted" in prompt:
    assert "--session" in sys.argv and (stage/"saved").read_text()=="partial"
if prompt=="queue":
    time.sleep(1)
if prompt=="hold":
    time.sleep(20)
elif "--read-only" in sys.argv:
    assert "codex-review" in sys.argv
else:
    if prompt.endswith("consume"):
        assert (stage/"output.txt").read_text().endswith("produce")
        (stage/"second.txt").write_text("processed")
    else:
        (stage/"output.txt").write_text(prompt)
emit("text",text="Q"*3600)
emit("step_finish",reason="stop")
"""


def serve(root):
    import server
    import worker

    worker.ROOT = root / "jobs"
    worker.HERE = root
    (root / "worker.py").write_text(f"""import sys
from pathlib import Path
sys.path.insert(0,{str(HERE)!r})
import worker
worker.HERE=Path(__file__).parent
worker.ROOT=worker.HERE/"jobs"
worker.run_job(sys.argv[1],int(sys.argv[2]))
""")
    (root / "scheduler.py").write_text(f"""import sys
from pathlib import Path
sys.path.insert(0,{str(HERE)!r})
import worker,scheduler
worker.HERE=Path(__file__).parent
worker.ROOT=worker.HERE/"jobs"
scheduler.run(sys.argv[1])
""")
    (root / "sandbox").write_text(STUB)
    (root / "sandbox").chmod(0o700)
    server.mcp.run()


async def exercise(root):
    params = StdioServerParameters(
        command=sys.executable, args=[str(Path(__file__).resolve()), "serve", str(root)]
    )
    project = root / "example"
    project.mkdir()
    async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
        await session.initialize()

        async def call(name, fail=False, **kwargs):
            reply = await session.call_tool(name, kwargs)
            assert bool(reply.isError) == fail, (name, reply.content)
            return reply.structuredContent

        spec = {
            "task": "initial",
            "cwd": str(project),
            "wait_seconds": 4,
            "request_id": "roundtrip",
        }
        first = await call("ds_spawn", **spec)
        key = first["id"]
        assert first["status"] == "done" and first["next_offset"] == 3000, first
        assert (await call("ds_spawn", **spec))["reused"]
        before = await call("ds_diff", id=key)
        assert "+initial" in before["patch"] and not (project / "output.txt").exists()
        updated = await call(
            "ds_resume", id=key, turn=1, task="updated", wait_seconds=4
        )
        assert updated["turn"] == 2 and updated["session"] == "fixture"
        previous = await call("ds_wait", id=key, turn=1, offset=3000, seconds=0)
        assert previous["answer"] == "Q" * 600 and previous["historical"]
        await call("ds_wait", id=key, offset=3000, fail=True)
        await call("ds_apply", id=key, revision=before["revision"], fail=True)
        assert not (project / "output.txt").exists()
        after = await call("ds_diff", id=key)
        assert "+updated" in after["patch"]
        short = await call("ds_wait", id=key, turn=2, seconds=0, view="compact")
        assert (
            not {"session", "attempts", "cwd", "tokens", "policy", "patch"}
            & short.keys()
        )
        assert short["next_offset"] == 3000
        inline = await call("ds_wait", id=key, turn=2, seconds=0, view="patch")
        assert (
            inline["patch"] == after["patch"]
            and inline["revision"] == after["revision"]
        )
        old = await call("ds_wait", id=key, turn=1, seconds=0, view="patch")
        assert old["historical"] and "patch" not in old
        full = await call("ds_wait", id=key, turn=2, seconds=0, view="full")
        assert "attempts" in full and "patch" not in full
        delta = await call("ds_diff", id=key, since_revision=before["revision"])
        assert "-initial" in delta["patch"] and delta["revision"] == after["revision"]
        ready = await call("ds_wait_any", turns={key: 2}, seconds=0)
        assert ready["ready"][0]["id"] == key
        totals = await call("ds_usage", ids=[key])
        assert totals["totals"]["steps"] == 2
        test = await call(
            "ds_test", revisions={key: after["revision"]}, checks=["diff"]
        )
        assert test["passed"], test
        await call("ds_apply", id=key, revision=after["revision"])
        assert (project / "output.txt").read_text() == "updated"
        job = await call(
            "ds_spawn",
            cwd=str(project),
            task="hold",
            mode="review",
            timeout=10,
            wait_seconds=1,
        )
        key = job["id"]
        assert job["status"] == "running"
        assert (await call("ds_list", active_only=True))["result"][0]["id"] == key
        stopped = await call("ds_stop", id=key, turn=1)
        assert stopped["status"] == "stopped", stopped
        retry = await call(
            "ds_resume", id=key, turn=1, task="check", fresh=True, wait_seconds=4
        )
        assert retry["mode"] == "review" and retry["status"] == "done", retry
        await call("ds_apply", id=key, revision=after["revision"], fail=True)
        assert (await call("ds_list", active_only=True))["result"] == []
        job = await call("ds_spawn", cwd=str(project), task="queue", wait_seconds=0)
        key = job["id"]
        queued = await call("ds_send", id=key, turn=1, message="next", priority="high")
        assert queued["status"] == "queued"
        result = await call("ds_wait", id=key, turn=1, seconds=5)
        assert result["status"] == "done", result
        logs = await call("ds_logs", id=key)
        assert logs["messages"][0]["status"] == "delivered"
        (old,) = [
            rev
            for rev in logs["checkpoints"]
            if rev not in (result["revision"], "e3b0c44298fc1c14")
        ]
        restored = await call(
            "ds_rollback", id=key, revision=result["revision"], target=old
        )
        assert restored["status"] == "stopped"
        assert (project / "output.txt").read_text() == "updated"
        context = await call(
            "ds_project", cwd=str(project), files=[], brief="synthetic"
        )
        ctx = context["context"]
        tasks = [
            {"name": "create", "task": "produce"},
            {
                "name": "test",
                "task": "consume",
                "after": ["create"],
                "checks": ["diff"],
            },
        ]
        await call("ds_pipeline", context=ctx, tasks=tasks, budget=10, fail=True)
        plan = await call("ds_pipeline", context=ctx, tasks=tasks)
        result = await call("ds_pipeline", id=plan["pipeline"], seconds=10)
        assert result["status"] == "done", result
        key = result["tasks"]["test"]["id"]
        summary = await call("ds_summary", id=key)
        assert summary["file_count"] == 2, summary
        assert "processed" in (await call("ds_diff", id=key))["patch"]
        assert not (project / "second.txt").exists()
        assert (project / "output.txt").read_text() == "updated"
        await call(
            "ds_pipeline",
            context=ctx,
            tasks=[{"name": "cycle", "task": "test", "after": ["cycle"]}],
            fail=True,
        )
        hold = await call(
            "ds_pipeline", context=ctx, tasks=[{"name": "holding", "task": "hold"}]
        )
        stopped = await call("ds_pipeline", id=hold["pipeline"], cancel=True, seconds=6)
        assert stopped["status"] == "stopped", stopped
        batch = await call(
            "ds_pipeline",
            context=ctx,
            tasks=[{"name": "test" + str(i), "task": "ok"} for i in range(13)],
            seconds=12,
        )
        assert len(batch["tasks"]) == 13 and batch["status"] == "done", batch
        retry = await call("ds_spawn", cwd=str(project), task="rate", wait_seconds=1)
        assert retry["phase"] == "rate_limited" and retry["rate_retries"] == 1, retry
        other = await call("ds_spawn", cwd=str(project), task="other", wait_seconds=1)
        assert other["phase"] == "rate_limited", other
        cancelled = await call("ds_stop", id=other["id"], turn=1)
        assert cancelled["status"] == "stopped", cancelled
        final = await call("ds_wait", id=retry["id"], turn=1, seconds=12)
        assert (
            final["status"] == "done"
            and final["rate_retries"] == 1
            and final["seconds"] >= 6
        ), final
        assert (
            "saved" in final["changed"]
            and (project / "output.txt").read_text() == "updated"
        )
        print(
            "16 tools, 13-task batch, shared 429 cooldown, cancellation and resume OK. No remote model calls."
        )


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        serve(Path(sys.argv[2]))
    else:
        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(exercise(Path(directory)))
