"""A bounded local DAG runner. Only workers call a model, never the scheduler."""

import fcntl
import json
import re
import subprocess as sp
import sys
import time
import uuid

import checks
import projects
import worker as w

TERMINAL = {"done", "blocked", "failed", "stopped", "timeout"}


def validate(tasks, budget):
    w.require(
        bool(tasks) and (budget is None or budget >= 3),
        "Supply tasks and a valid optional budget",
    )
    names = {item["name"] for item in tasks}
    w.require(len(names) == len(tasks), "Duplicate task names")
    for item in tasks:
        w.require(
            re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", item["name"]) and item["task"].strip(),
            "Invalid task",
        )
        w.require(set(item["after"]) <= names, "Unknown dependency")
        w.require(
            (item["max_steps"] is None or item["max_steps"] >= 3)
            and item["mode"] in ("review", "edit"),
            "Invalid step limit or mode",
        )
        w.require(
            set(item["checks"]) <= checks.COMMANDS.keys()
            and len(item["checks"]) == len(set(item["checks"])),
            "Invalid checks",
        )
        w.require(
            item["max_fix_attempts"] >= 0
            and (
                not item["max_fix_attempts"]
                or (item["checks"] and item["mode"] == "edit")
            ),
            "Invalid fix policy",
        )
    w.require(
        budget is None or sum(t["max_steps"] or 30 for t in tasks) <= budget,
        "Pipeline step budget exceeded",
    )
    pending = names
    while pending:
        ready = {
            t["name"]
            for t in tasks
            if t["name"] in pending and not pending.intersection(t["after"])
        }
        w.require(ready, "Cyclic dependencies")
        pending = pending - ready


def directory(key):
    w.require(re.fullmatch("[a-f0-9]{12}", key), "Invalid pipeline")
    folder = w.ROOT / ".pipelines" / key
    w.require((folder / "state.json").is_file(), "Unknown pipeline")
    return folder


def launch(context, tasks, budget=None, timeout=0, notify=False):
    _, meta = projects.project(context)
    if budget is not None:
        tasks = [{**t, "max_steps": t["max_steps"] or 30} for t in tasks]
    validate(tasks, budget)
    w.require(timeout == 0 or timeout >= 5, "Invalid timeout")
    key = uuid.uuid4().hex[:12]
    folder = w.ROOT / ".pipelines" / key
    folder.mkdir(parents=True)
    state = {
        "pipeline": key,
        "status": "running",
        "tasks": {t["name"]: {"status": "waiting", "after": t["after"]} for t in tasks},
    }
    w.save(
        folder / "settings.json",
        {
            "cwd": meta["cwd"],
            "context": context,
            "tasks": tasks,
            "timeout": timeout,
            "notify": notify,
        },
    )
    w.save(folder / "state.json", state)
    try:
        sp.run(
            [
                "systemd-run",
                "--user",
                "--quiet",
                "--collect",
                "--service-type=exec",
                "--unit",
                "ds-plan-" + key,
                "-p",
                f"RuntimeMaxSec={timeout + 45}"
                if timeout
                else "RuntimeMaxSec=infinity",
                "-p",
                "UMask=0077",
                sys.executable,
                str(w.HERE / "scheduler.py"),
                key,
            ],
            timeout=10,
            capture_output=True,
            check=True,
        )
    except (OSError, sp.SubprocessError):
        state["status"] = "failed"
        w.save(folder / "state.json", state)
        raise
    return state


def status(key, seconds=0, cancel=False):
    folder = directory(key)
    if cancel:
        (folder / "cancel").touch()
    end = time.monotonic() + seconds
    while True:
        state = json.loads((folder / "state.json").read_text())
        if state["status"] in TERMINAL:
            return state
        if time.time() - (folder / "state.json").stat().st_mtime > 30:
            with (folder / "lease").open("a") as lease:
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    state = json.loads((folder / "state.json").read_text())
                    if state["status"] == "running":
                        state.update(
                            status="failed",
                            error="Scheduler exited. Check listed worker IDs.",
                        )
                    return state
        if time.monotonic() >= end:
            return state
        time.sleep(0.25)


def advance(plan, state, remaining):
    rows = state["tasks"]
    for task in plan["tasks"]:
        row = rows[task["name"]]
        if row["status"] == "running":
            job = w.result(row["id"], 1)
            for field in ("phase", "retry_at", "rate_retries"):
                row.pop(field, None)
                if field in job:
                    row[field] = job[field]
            if job["status"] not in w.ACTIVE:
                ok = (
                    job["status"] == "done"
                    and not job.get("blocked")
                    and job.get("passed") is not False
                    and not job.get("historical")
                )
                row.update(
                    status="done" if ok else "failed",
                    outcome=job.get("outcome"),
                    revision=job.get("revision"),
                )
        if row["status"] != "waiting":
            continue
        deps = [rows[name] for name in task["after"]]
        if any(x["status"] in TERMINAL - {"done"} for x in deps):
            row.update(status="blocked", reason="Dependency failed")
            continue
        if remaining < 5 or any(x["status"] != "done" for x in deps):
            continue
        # Keep the nearest edit for each branch. Review-only gates carry their inputs forward.
        upstream = {}
        for dep in deps:
            upstream.update(dep.get("inputs", {}))
        for dep in deps:
            if dep["mode"] == "edit":
                upstream[dep["id"]] = dep["revision"]
        try:
            job = w.start(
                task["task"],
                plan["cwd"],
                context=plan["context"],
                upstream=upstream,
                name=task["name"],
                mode=task["mode"],
                max_steps=task["max_steps"],
                effort=task["effort"],
                timeout=0 if remaining == float("inf") else int(remaining),
                checks=task["checks"],
                max_fix_attempts=task["max_fix_attempts"],
            )
        except (OSError, ValueError, RuntimeError, sp.SubprocessError) as exc:
            row.update(status="failed", reason=str(exc)[:240])
        else:
            row.pop("reason", None)
            row.update(id=job["id"], turn=1, status="running", mode=task["mode"])
            if task["mode"] == "review":
                row["inputs"] = upstream
    if all(x["status"] in TERMINAL for x in rows.values()):
        state["status"] = (
            "done" if all(x["status"] == "done" for x in rows.values()) else "failed"
        )


def run(key):
    folder = directory(key)
    with (folder / "lease").open("a") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan = json.loads((folder / "settings.json").read_text())
        state = json.loads((folder / "state.json").read_text())
        deadline = (
            time.monotonic() + plan["timeout"] if plan["timeout"] else float("inf")
        )
        while state["status"] == "running":
            remaining = deadline - time.monotonic()
            if (folder / "cancel").exists() or remaining <= 0:
                result = "timeout" if remaining <= 0 else "stopped"
                for row in state["tasks"].values():
                    if row["status"] == "running":
                        try:
                            w.stop(row["id"], 1)
                        except ValueError:
                            row["reason"] = "Newer turn left untouched"
                    if row["status"] not in TERMINAL:
                        row["status"] = result
                state["status"] = result
            else:
                advance(plan, state, remaining)
            w.save(folder / "state.json", state)
            if state["status"] == "running":
                time.sleep(0.4)
        if plan["notify"]:
            w.desktop(key, state["status"])


if __name__ == "__main__":
    run(sys.argv[1])
