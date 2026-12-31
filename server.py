"""Nonblocking stdio interface to the local OpenCode worker."""

import asyncio
import os
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

import compact
import projects
import scheduler
import stages
import worker as w

mcp = FastMCP("deepseek-worker", log_level="WARNING")
Read = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
Run = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
Local = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
Wait = Annotated[int, Field(ge=0, le=45)]
Timeout = Annotated[int, Field(ge=0)]
Offset = Annotated[int, Field(ge=0)]
Turn = Annotated[int, Field(ge=1)]
Job = Annotated[str, Field(pattern="^[a-f0-9]{10}$")]
Prompt = Annotated[str, Field(min_length=1, max_length=32000)]
Revision = Annotated[str, Field(pattern="^[a-f0-9]{16}$")]


Check = Literal["npm", "pytest", "check", "test", "fmt", "clippy", "diff"]
Positive = Annotated[int, Field(ge=1)]


View = Literal["compact", "patch", "full"]
DEFAULT_VIEW: View = "compact" if os.environ.get("DS_WORKER_COMPACT") == "1" else "full"


async def present(job, view, offset=0):
    if view == "full":
        return job
    out = compact.job(job)
    if (
        view == "patch"
        and not offset
        and job["status"] == "done"
        and job.get("changed")
        and job.get("revision")
        and not job.get("historical")
        and not job.get("applied")
    ):
        try:
            page = await asyncio.to_thread(w.diff_page, job["id"], 0, job["revision"])
        except (ValueError, OSError):
            out["patch_pending"] = True
        else:
            if page["next_offset"] is None and len(page["patch"]) <= 4000:
                out["patch"] = page["patch"]
            else:
                out["patch_pending"] = True
                try:
                    summary = await asyncio.to_thread(
                        stages.describe, job["id"], job["revision"]
                    )
                except (OSError, ValueError):
                    pass
                else:
                    out["summary"] = {
                        k: summary[k]
                        for k in (
                            "file_count",
                            "symbol_count",
                            "tests_added",
                            "added",
                            "removed",
                        )
                    }
    return out


async def report(job, seconds, view):
    if not seconds:
        return await present(job, view)
    value = await ds_wait(job["id"], seconds, turn=job["turn"], view=view)
    if job.get("reused"):
        value["reused"] = True
    return value


@mcp.tool(annotations=Run)
async def ds_spawn(
    task: Prompt,
    cwd: str,
    files: Annotated[list[str], Field(max_length=64)] | None = None,
    name: Annotated[str, Field(max_length=50)] = "",
    wait_seconds: Wait = 40,
    view: View = DEFAULT_VIEW,
    timeout: Timeout = 0,
    mode: Literal["edit", "review"] = "edit",
    effort: Literal["low", "default"] = "default",
    checks: list[Check] | None = None,
    context: Annotated[str, Field(pattern="^[0-9a-f]{12}$")] | None = None,
    auto_continue: bool = True,
    notify: bool = False,
    max_fix_attempts: Annotated[int, Field(ge=0)] = 0,
    workspace: Literal["files", "workspace", "worktree"] = "files",
    build_files: Annotated[list[str], Field(max_length=2048)] | None = None,
    size: Literal["unlimited", "adaptive", "small", "medium", "large"] = "unlimited",
    max_steps: Annotated[int, Field(ge=3)] | None = None,
    max_input_tokens: Positive | None = None,
    max_output_tokens: Positive | None = None,
    max_cost: float | None = None,
    max_reasoning_tokens: Positive | None = None,
    max_tool_calls: Positive | None = None,
    parent: Job | None = None,
    team_steps: Annotated[int, Field(ge=3)] | None = None,
    request_id: Annotated[str, Field(pattern="^[a-zA-Z0-9._-]{1,80}$")] | None = None,
) -> dict[str, Any]:
    """DeepSeek Go receives task and selected non-sensitive files. build_files stay local.
    Trusted Rust, npm or pytest checks run offline. max_fix_attempts shares diagnostics unless build_files exist.
    view=patch includes complete small diffs. full adds logs and usage. Wait 0 for background.
    No default job time or step cap. HTTP 429 backs off and resumes automatically.
    context from ds_project replaces files. notify enables a desktop event. Reuse request_id only for identical retries. Token caps are event-based. No cost caps."""
    w.require(
        max_cost is None,
        "Cost limits unavailable with OpenCode Go. Set token limits instead.",
    )
    w.require(Path(cwd).is_absolute(), "Specify absolute cwd")
    job = await asyncio.to_thread(
        w.start,
        task,
        cwd,
        files,
        name,
        timeout,
        mode=mode,
        checks=checks,
        context=context,
        max_fix_attempts=max_fix_attempts,
        auto_continue=auto_continue,
        notify=notify,
        workspace=workspace,
        build_files=build_files,
        size=size,
        max_steps=max_steps,
        parent=parent,
        team_steps=team_steps,
        limits={
            k: v
            for k, v in {
                "max_input_tokens": max_input_tokens,
                "max_output_tokens": max_output_tokens,
                "max_reasoning_tokens": max_reasoning_tokens,
                "max_tool_calls": max_tool_calls,
            }.items()
            if v is not None
        },
        request_id=request_id,
        effort=effort,
    )
    return await report(job, wait_seconds, view)


@mcp.tool(annotations=Read)
async def ds_list(
    limit: Annotated[int, Field(ge=1, le=100)] = 15, active_only: bool = False
) -> list[dict]:
    """List shared jobs, active first. Includes turn, elapsed seconds and last tool."""
    return await asyncio.to_thread(w.status, limit, active_only)


@mcp.tool(annotations=Read)
async def ds_wait(
    id: Job,
    seconds: Wait = 40,
    turn: Turn | None = None,
    offset: Offset = 0,
    view: View = DEFAULT_VIEW,
) -> dict[str, Any]:
    """Wait for one turn, or check now with seconds=0. A wait timeout leaves the job running.
    For prior results supply turn. Read long answers using the returned next_offset and turn.
    view=patch includes small complete diffs. full includes diagnostics. Check passed and blocked."""
    # Only the short read runs in a thread. An interrupted wait never leaves a sleeper behind.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    check_at = 0
    while True:
        now = loop.time()
        check = now >= check_at or now >= deadline
        job = await asyncio.to_thread(w.result, id, turn, offset, check)
        if job["status"] not in w.ACTIVE or now >= deadline:
            return await present(job, view, offset)
        turn = job["turn"]
        if check:
            check_at = now + 2
        await asyncio.sleep(max(0, min(0.25, deadline - loop.time())))


@mcp.tool(annotations=Run)
async def ds_resume(
    id: Job,
    task: Prompt,
    wait_seconds: Wait = 40,
    view: View = DEFAULT_VIEW,
    timeout: Timeout = 0,
    turn: Turn | None = None,
    fresh: bool = False,
    effort: Literal["low", "default"] | None = None,
) -> dict[str, Any]:
    """Continue an idle, unapplied session with the same mode and staged files.
    Pass turn to guard retries. Use view=patch for small edits. After failure or stop use fresh=true with a complete task."""
    job = await asyncio.to_thread(
        w.start,
        task,
        timeout=timeout,
        resume=id,
        expected_turn=turn,
        fresh=fresh,
        effort=effort,
    )
    return await report(job, wait_seconds, view)


@mcp.tool(annotations=Local)
async def ds_stop(
    id: Job, turn: Turn | None = None, tree: bool = False
) -> dict[str, Any]:
    """Cancel a job and its subprocesses. Pass turn to avoid stopping a newer run."""
    return await asyncio.to_thread(w.stop_tree if tree else w.stop, id, turn)


@mcp.tool(annotations=Read)
async def ds_diff(
    id: Job,
    offset: Offset = 0,
    revision: Revision | None = None,
    since_revision: Revision | None = None,
) -> dict[str, Any]:
    """Read full patch or delta since a previous checkpoint. Keep both revisions for pagination.
    Review all pages. Use the returned revision with ds_apply to reject stale edits."""
    return await asyncio.to_thread(w.diff_page, id, offset, revision, since_revision)


@mcp.tool(annotations=Local)
async def ds_apply(id: Job, revision: Revision) -> dict[str, Any]:
    """Apply the exact reviewed revision from ds_diff to the original directory.
    This can add, modify or delete files. Check scope before applying and verify afterwards."""
    return await asyncio.to_thread(w.apply, id, revision)


@mcp.tool(annotations=Read)
async def ds_wait_any(turns: dict[Job, Turn], seconds: Wait = 30) -> dict[str, Any]:
    """Wait for any specified id:turn to finish, fail, stop or request help. Empty ready on timeout."""
    w.require(bool(turns), "Provide turns")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while True:
        ready = await asyncio.to_thread(w.ready, turns)
        if ready or loop.time() >= deadline:
            return {"ready": ready}
        await asyncio.sleep(min(0.3, deadline - loop.time()))


@mcp.tool(annotations=Run)
async def ds_send(
    id: Job,
    turn: Turn,
    message: Annotated[str, Field(min_length=1, max_length=4000)],
    priority: Literal["normal", "high"] = "normal",
    source: Job | None = None,
    revision: Revision | None = None,
) -> dict[str, Any]:
    """Queue non-sensitive guidance for the next invocation within an active turn. Optional source+revision pins a shared decision. Check delivery via ds_logs."""
    return await asyncio.to_thread(
        w.send, id, turn, message, priority, source, revision
    )


@mcp.tool(annotations=Read)
async def ds_usage(
    ids: Annotated[list[Job], Field(min_length=1)],
) -> dict[str, Any]:
    """Token and activity totals across selected jobs, turns and attempts. No price estimate."""
    return await asyncio.to_thread(w.stats, ids)


@mcp.tool(annotations=Read)
async def ds_logs(id: Job, turn: Turn | None = None) -> dict[str, Any]:
    """Progress, checks, automatic checkpoints, read ranges and message receipts. Omits prompts and raw output."""
    return await asyncio.to_thread(w.logs, id, turn)


@mcp.tool(annotations=Local)
async def ds_test(
    revisions: dict[Job, Revision], checks: list[Check]
) -> dict[str, Any]:
    """Run fixed offline checks on reviewed revisions of a trusted project. Combines disjoint edits in a disposable copy. Never applies."""
    return await asyncio.to_thread(stages.integrated, revisions, checks)


@mcp.tool(annotations=Local)
async def ds_rollback(
    id: Job, revision: Revision, target: Revision | None = None
) -> dict[str, Any]:
    """Restore an idle stage to target and resume fresh. For applied jobs omit target to prepare a separate reverse patch for review."""
    if target is None:
        return await asyncio.to_thread(projects.inverse, id, revision)
    return await asyncio.to_thread(stages.rollback, id, revision, target)


@mcp.tool(annotations=Read)
async def ds_summary(
    id: Job,
    revision: Revision | None = None,
    path: str | None = None,
    symbol: str | None = None,
    offset: Offset = 0,
) -> dict[str, Any]:
    """Changed files and estimated symbols. Select path or symbol for filtered hunks. Use full ds_diff for final review."""
    return await asyncio.to_thread(stages.describe, id, revision, path, symbol, offset)


Context = Annotated[str, Field(pattern="^[0-9a-f]{12}$")]


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, openWorldHint=False
    )
)
async def ds_project(
    cwd: str,
    files: Annotated[list[str], Field(max_length=64)],
    brief: Annotated[str, Field(max_length=8000)] = "",
) -> dict[str, Any]:
    """Freeze explicit non-sensitive files and a shared brief locally for reuse as context. Workers receive all selected files."""
    return await asyncio.to_thread(projects.create, cwd, files, brief)


class Task(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(pattern="^[a-zA-Z0-9_-]{1,40}$")]
    task: Prompt
    after: list[str] = Field(default_factory=list)
    mode: Literal["review", "edit"] = "edit"
    effort: Literal["default", "low"] = "default"
    max_steps: Annotated[int, Field(ge=3)] | None = None
    checks: list[Check] = Field(default_factory=list)
    max_fix_attempts: Annotated[int, Field(ge=0)] = 0


@mcp.tool(annotations=Run)
async def ds_pipeline(
    context: Context | None = None,
    tasks: Annotated[list[Task], Field(min_length=1)] | None = None,
    id: Context | None = None,
    seconds: Wait = 0,
    cancel: bool = False,
    timeout: Timeout = 0,
    budget: Annotated[int, Field(ge=3)] | None = None,
    notify: bool = False,
) -> dict[str, Any]:
    """Start a batch with shared ds_project context. after lists prerequisites whose staged edits flow into dependent workers. No apply. Pass only id to poll, wait or cancel."""
    if id:
        w.require(not context and not tasks, "Do not mix launch and status")
        return await asyncio.to_thread(scheduler.status, id, seconds, cancel)
    w.require(context and tasks and not cancel, "Provide context and tasks")
    plan = await asyncio.to_thread(
        scheduler.launch,
        context,
        [t.model_dump() for t in tasks],
        budget,
        timeout,
        notify,
    )
    if seconds:
        return await asyncio.to_thread(scheduler.status, plan["pipeline"], seconds)
    return plan


if __name__ == "__main__":
    mcp.run()
