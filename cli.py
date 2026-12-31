#!/usr/bin/python3
"""Terminal access to the same jobs as the DeepSeek MCP tools."""

import argparse
import json
import os
import sys

import worker as w


def parser():
    p = argparse.ArgumentParser(
        prog="ds-worker",
        description="DeepSeek Flash via OpenCode Go. Only explicitly selected files are staged.",
        epilog='Example: ds-worker run review "Check the parser" --review -f parser.py --wait',
    )
    sub = p.add_subparsers(dest="action", required=True)
    for action, help_text in [
        ("run", "start a staged task"),
        ("resume", "continue an idle session before applying"),
        ("status", "list jobs, active first"),
        ("wait", "wait for a turn"),
        ("result", "read a saved answer"),
        ("diff", "review the cumulative patch"),
        ("apply", "apply a reviewed patch"),
        ("stop", "cancel one task"),
        ("project", "freeze selected files as reusable context"),
        ("pipeline", "start tasks from a JSON array or check a pipeline"),
        ("summary", "list changed symbols or read selected hunks"),
        ("logs", "turn activity without raw output"),
        ("codex-usage", "local Codex accounting for completed turns in this thread"),
        ("usage", "usage across jobs"),
        ("test", "test reviewed revisions together in an offline sandbox"),
        ("send", "queue guidance for an active turn"),
        ("rollback", "restore a staging checkpoint"),
        ("cache", "import public crates verified against a trusted Cargo.lock"),
        ("check", "verify installation without model calls"),
        ("mcp", "serve MCP over stdio"),
    ]:
        a = sub.add_parser(action, help=help_text, description=help_text)
        if action == "mcp":
            a.add_argument(
                "--compact",
                action="store_true",
                help="Prefer short MCP replies for Codex",
            )
            continue
        a.add_argument(
            "--json", action="store_true", help="machine-readable output and errors"
        )
        if action == "check":
            continue
        if action == "codex-usage":
            a.add_argument("--limit", type=int, default=1)
            continue
        if action == "project":
            a.add_argument("--cwd", default=os.getcwd())
            a.add_argument("-f", "--file", action="append", default=[])
            a.add_argument("--brief", default="")
            continue
        if action == "pipeline":
            a.add_argument("id", nargs="?")
            a.add_argument("--context")
            a.add_argument("--tasks", help="JSON array file or - for stdin")
            a.add_argument("--timeout", type=int, default=0)
            a.add_argument("--budget", type=int)
            a.add_argument("--seconds", type=int, default=0)
            a.add_argument("--notify", action="store_true")
            a.add_argument("--cancel", action="store_true")
            continue
        if action == "run":
            a.add_argument(
                "--checks",
                nargs="+",
                choices=["npm", "pytest", "check", "test", "clippy", "fmt", "diff"],
            )
            a.add_argument("--no-auto-continue", action="store_true")
            a.add_argument("--notify", action="store_true")
            a.add_argument("--context")
            a.add_argument("--max-fix-attempts", type=int, default=0)
            a.add_argument(
                "--workspace",
                default="files",
                choices=["files", "workspace", "worktree"],
            )
            a.add_argument("--build-file", action="append")
            a.add_argument(
                "--size",
                default="unlimited",
                choices=["unlimited", "adaptive", "small", "medium", "large"],
            )
            a.add_argument("--parent")
            for option in (
                "max-steps",
                "team-steps",
                "max-input-tokens",
                "max-output-tokens",
                "max-reasoning-tokens",
                "max-tool-calls",
            ):
                a.add_argument("--" + option, type=int)
            a.add_argument("name")
            a.add_argument("--cwd", default=".")
            a.add_argument(
                "--request-id",
                help="unique identifier for deduplicating identical launches",
            )
            a.add_argument(
                "-f",
                "--file",
                action="append",
                default=[],
                help="relative UTF-8 file, repeat for more",
            )
            a.add_argument(
                "--review", action="store_true", help="mount staged files read-only"
            )
        elif action == "cache":
            a.add_argument("id", metavar="Cargo.lock")
        elif action == "usage":
            a.add_argument("ids", nargs="+")
        elif action == "test":
            a.add_argument("revisions", nargs="+", metavar="ID=REV")
            a.add_argument("--checks", nargs="+", required=True)
        elif action == "status":
            a.add_argument("--limit", type=int, default=20)
            a.add_argument(
                "--active", action="store_true", help="only starting and running jobs"
            )
        else:
            a.add_argument("id")
        if action in ("run", "resume"):
            a.add_argument(
                "--effort",
                choices=["default", "low"],
                help="OpenCode reasoning variant",
            )
            a.add_argument("task", help="prompt or - to read from stdin")
            a.add_argument(
                "--timeout",
                type=int,
                default=0,
                help="seconds, 0 disables job timeout (default)",
            )
            a.add_argument(
                "--wait", action="store_true", help="also wait for the final report"
            )
        if action in ("wait", "result", "resume", "stop"):
            a.add_argument(
                "--turn", type=int, help="select a turn or guard against a newer one"
            )
        if action == "resume":
            a.add_argument(
                "--fresh",
                action="store_true",
                help="retry an interrupted job without prior conversation",
            )
        if action == "wait":
            a.add_argument("--seconds", type=int, default=960)
        if action == "result":
            a.add_argument("--full", action="store_true", help="return the full answer")
        if action == "stop":
            a.add_argument("--tree", action="store_true")
        if action == "logs":
            a.add_argument("--turn", type=int)
        if action == "send":
            a.add_argument("message")
            a.add_argument("--priority", choices=["normal", "high"], default="normal")
            a.add_argument("--turn", type=int, required=True)
        if action == "summary":
            a.add_argument("--path")
            a.add_argument("--symbol")
            a.add_argument("--revision")
            a.add_argument("--offset", type=int, default=0)
        if action == "diff":
            a.add_argument("--since-revision")
        if action == "rollback":
            a.add_argument(
                "--target",
                help="Omit only for an applied job to prepare a reverse patch",
            )
        if action in ("apply", "rollback"):
            a.add_argument(
                "--revision",
                required=True,
                help="require the revision displayed by diff",
            )
    return p


def execute(a):
    if a.action == "project":
        from projects import create

        return create(os.path.abspath(a.cwd), a.file, a.brief)
    if a.action == "pipeline":
        import scheduler

        w.require(a.seconds >= 0, "Invalid wait duration")
        if a.id:
            w.require(not a.tasks and not a.context, "Use id alone to query or cancel")
            return scheduler.status(a.id, a.seconds, a.cancel)
        w.require(a.tasks and a.context and not a.cancel, "Need --tasks and --context")
        if (
            sys.prefix != str(w.HERE / ".venv")
            and os.environ.get("DS_PLAN_VENV") != "1"
        ):
            python = str(w.HERE / ".venv/bin/python")
            os.environ["DS_PLAN_VENV"] = "1"
            os.execv(python, [python, str(w.HERE / "cli.py"), *sys.argv[1:]])
        from pathlib import Path

        from server import Task

        tasks = json.loads(
            sys.stdin.read() if a.tasks == "-" else Path(a.tasks).read_text()
        )
        w.require(isinstance(tasks, list), "Expected JSON array")
        plan = scheduler.launch(
            a.context,
            [Task.model_validate(t).model_dump() for t in tasks],
            a.budget,
            a.timeout,
            a.notify,
        )
        return scheduler.status(plan["pipeline"], a.seconds) if a.seconds else plan
    if a.action == "codex-usage":
        from codex_usage import report

        return report(a.limit)
    if a.action == "cache":
        from registry import import_locked

        return import_locked(a.id)
    if a.action == "check":
        from diagnostics import check

        return check(a.json)
    if a.action == "mcp":
        if a.compact:
            os.environ["DS_WORKER_COMPACT"] = "1"
        python = str(w.HERE / ".venv/bin/python")
        os.execv(python, [python, str(w.HERE / "server.py")])
    if a.action in ("run", "resume"):
        task = sys.stdin.read(32001) if a.task == "-" else a.task
        if a.action == "run":
            value = w.start(
                task,
                a.cwd,
                a.file,
                a.name,
                a.timeout,
                mode="review" if a.review else "edit",
                request_id=a.request_id,
                checks=a.checks,
                context=a.context,
                max_fix_attempts=a.max_fix_attempts,
                auto_continue=not a.no_auto_continue,
                notify=a.notify,
                size=a.size,
                max_steps=a.max_steps,
                workspace=a.workspace,
                build_files=a.build_file,
                parent=a.parent,
                team_steps=a.team_steps,
                limits={
                    k: v
                    for k, v in vars(a).items()
                    if (k.endswith("_tokens") or k == "max_tool_calls")
                    and v is not None
                },
                effort=a.effort,
            )
        else:
            value = w.start(
                task,
                timeout=a.timeout,
                resume=a.id,
                expected_turn=a.turn,
                fresh=a.fresh,
                effort=a.effort,
            )
        if a.wait:
            if not a.json:
                print(f"{value['id']}  {value['name']}", file=sys.stderr, flush=True)
            return w.wait(
                value["id"], a.timeout + 15 if a.timeout else None, value["turn"]
            )
        return value
    if a.action == "status":
        return w.status(a.limit, a.active)
    if a.action == "summary":
        return w.stages.describe(a.id, a.revision, a.path, a.symbol, a.offset)
    if a.action == "diff":
        if a.since_revision:
            data, rev = w.diff(a.id, a.since_revision)
        else:
            data = w.diff(a.id)
            rev = w.revision(data.encode())
        if a.json:
            return {"id": a.id, "revision": rev, "patch": data}
        if sys.stderr.isatty():
            print(f"Revision {rev}" if data else "No changes", file=sys.stderr)
        return data
    if a.action == "apply":
        return w.apply(a.id, a.revision)
    if a.action == "stop":
        return (w.stop_tree if a.tree else w.stop)(a.id, a.turn)
    if a.action == "logs":
        return w.logs(a.id, a.turn)
    if a.action == "usage":
        return w.stats(a.ids)
    if a.action == "test":
        return w.stages.integrated(
            dict(pair.split("=", 1) for pair in a.revisions), a.checks
        )
    if a.action == "send":
        return w.send(a.id, a.turn, a.message, a.priority)
    if a.action == "rollback":
        if not a.target:
            from projects import inverse

            return inverse(a.id, a.revision)
        return w.stages.rollback(a.id, a.revision, a.target)
    if a.action == "wait":
        return w.wait(a.id, a.seconds, a.turn)
    return w.result(a.id, a.turn, full=a.full)


def display(value):
    if isinstance(value, list):
        if not value:
            print("No matching jobs.")
            return
        print(
            "ID          NAME                  MODE    STATE     TURN   SECS  TOOLS  LAST"
        )
        for j in value:
            state = "applied" if j.get("applied") else j["status"]
            print(
                f"{j['id']}  {j['name'][:20]:20}  {j.get('mode', 'edit'):6}  {state:9} {j['turn']:3} {j['seconds']:6.1f} {j['tools']:6}  {j.get('last_tool', '')}"
            )
    elif isinstance(value, str):
        print(value, end="")
    else:
        print(json.dumps(value, ensure_ascii=False, indent=2))


def main():
    a = parser().parse_args()
    try:
        value = execute(a)
    except (ValueError, OSError, RuntimeError, w.sp.SubprocessError) as exc:
        if getattr(a, "json", False):
            print(
                json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)
            )
        else:
            print(f"ds-worker: {exc}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(value, ensure_ascii=False))
    elif a.action != "check":
        display(value)
    if isinstance(value, dict):
        if value.get("outcome") == "partial":
            return 1
        if value.get("passed") is False and value.get("status") not in w.ACTIVE:
            return 1
        status = value.get("status")
        if status in ("failed", "timeout") or (
            status == "stopped" and a.action not in ("stop", "rollback")
        ):
            return 1
        if status in w.ACTIVE and (a.action == "wait" or getattr(a, "wait", False)):
            return 3
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
