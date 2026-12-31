"""Local-only build inputs, immutable patch versions and integration checks."""

import json
import shutil
import tempfile
import time
from pathlib import Path

import checks
import worker as w


def options(files, workspace, build_files, names, fixes, size, steps, limits):
    w.require(workspace in ("files", "workspace", "worktree"), "Invalid workspace")
    w.require(
        not build_files or workspace != "files",
        "Use workspace or worktree for local build files",
    )
    w.require(
        len(build_files) <= 2048 and not set(files) & set(build_files),
        "Separate build_files from files",
    )
    w.require(
        len(names) == len(set(names)) and set(names) <= checks.COMMANDS.keys(),
        "Use distinct check, test, fmt, clippy, diff, npm or pytest",
    )
    w.require(
        fixes >= 0 and (not fixes or names),
        "Auto-fix requires checks and a nonnegative count",
    )
    budgets = {
        "unlimited": 0,
        "small": 30,
        "medium": 80,
        "large": 150,
        "adaptive": 30 if len(files) < 5 else 80 if len(files) < 20 else 150,
    }
    w.require(
        size in budgets and (steps is None or steps >= 3),
        "Step budget must be at least 3",
    )
    allowed = {
        "max_input_tokens",
        "max_output_tokens",
        "max_reasoning_tokens",
        "max_tool_calls",
    }
    w.require(
        limits.keys() <= allowed
        and all(type(n) is int and n > 0 for n in limits.values()),
        "Positive token/tool limits only. Cost is unavailable.",
    )
    return {
        "workspace": workspace,
        "checks": names,
        "fixes": fixes,
        "max_steps": steps or budgets[size],
        "limits": limits,
    }


def prepare(folder, cwd, files):
    manifest = {}
    total = 0
    for name in dict.fromkeys(files):
        src = w.safe_file(cwd, name)
        data = w.read_text_file(src)
        total += len(data)
        w.require(total <= 16 * 1024**2, "Local workspace exceeds 16 MiB")
        path = folder / "local" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        manifest[name] = w.revision(data)
    if manifest:
        w.save(folder / "local.json", manifest)


def local_files(folder, original=False):
    path = folder / "local.json"
    if not path.exists():
        return {}
    files = {}
    root = Path(w.load(folder)["cwd"]) if original else folder / "local"
    for name, digest in json.loads(path.read_text()).items():
        data = w.read_text_file(w.safe_file(root, name))
        w.require(w.revision(data) == digest, "Local build input changed: " + name)
        files[name] = data
    return files


def checkpoint(folder, data):
    rev = w.revision(data)
    dest = folder / "versions" / rev
    if not dest.exists():
        dest.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            tree = Path(tmp) / "tree"
            shutil.copytree(folder / "work", tree, symlinks=True)
            w.snapshot(tree)
            tree.rename(dest)
    return rev


def version(folder, rev):
    import re

    w.require(re.fullmatch("[0-9a-f]{16}", rev), "Invalid revision")
    path = folder / "versions" / rev
    w.require(path.is_dir(), "Unknown checkpoint for this job")
    w.snapshot(path)
    return path


def delta(folder, since, rev):
    old = version(folder, since)
    new = version(folder, rev)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        root = Path(tmp)
        shutil.copytree(old, root / "base")
        shutil.copytree(new, root / "work")
        return w.patch(root)[1].decode()


def rollback(key, expected, target):
    with w.lock():
        folder = w.jobdir(key)
        j = w.state(folder)
        w.require(
            j["status"] not in w.ACTIVE
            and not j.get("applied")
            and j["mode"] == "edit",
            "Need idle unapplied edit job",
        )
        w.require(w.revision(w.patch(folder)[1]) == expected, "Stale revision")
        tree = version(folder, target)
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            root = Path(tmp)
            shutil.copytree(folder / "base", root / "base")
            shutil.copytree(tree, root / "work")
            changed, data = w.patch(root)
            w.require(w.revision(data) == target, "Checkpoint modified")
            (folder / "work").rename(root / "old")
            try:
                (root / "work").rename(folder / "work")
            except Exception:
                (root / "old").rename(folder / "work")
                raise
        # A restore invalidates both the model's conversation and its previous checks.
        j.pop("session", None)
        for field in (
            "checks",
            "passed",
            "answer",
            "answer_truncated",
            "review_required",
            "blocked",
            "reads",
        ):
            j.pop(field, None)
        j.update(
            status="stopped",
            revision=target,
            changed=changed,
            phase="restored",
            error="Restored checkpoint. Resume with fresh=True.",
        )
        w.store(folder, j)
        return {"id": key, "revision": target, "changed": changed, "status": "stopped"}


def materialize(root, files):
    root.mkdir()
    for path, data in files.items():
        dest = w.safe_file(root, path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)


def inputs(folder):
    local = local_files(folder)
    base = w.snapshot(folder / "base")
    work = w.snapshot(folder / "work")
    w.require(
        not local.keys() & (base.keys() | work.keys()), "Local build input collision"
    )
    return {**local, **base}, {**local, **work}


def verify(folder, j, names, rev, deadline, cancel):
    base, work = inputs(folder)
    rows = suite(
        base, work, names, rev, deadline, cancel, j["policy"]["workspace"] == "worktree"
    )
    return redact(rows) if (folder / "local.json").exists() else rows


def redact(rows):
    for row in rows:
        if row.pop("diagnostic", None):
            row["withheld"] = True
    return rows


def suite(base, work, names, rev, deadline, cancel=None, worktree=False):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        materialize(root / "base", base)
        materialize(root / "work", work)
        return checks.run(
            root / "work", root / "base", names, rev, deadline, cancel, worktree
        )


def integrated(revisions, names):
    """Freeze a union under the job lock. Never run a build while holding it."""
    w.require(
        len(revisions) >= 1
        and names
        and set(names) <= checks.COMMANDS.keys()
        and len(names) == len(set(names)),
        "Need revisions and allowed checks",
    )
    base = {}
    changes = {}
    cwd = None
    worktree = False
    local = False
    with w.lock():
        for key, rev in revisions.items():
            folder = w.jobdir(key)
            j = w.state(folder)
            w.require(
                j["status"] == "done" and cwd in (None, j["cwd"]),
                "Need completed jobs for one project",
            )
            cwd = j["cwd"]
            local |= (folder / "local.json").exists()
            worktree |= j.get("policy", {}).get("workspace") == "worktree"
            changed, data = w.patch(folder)
            w.require(
                w.revision(data) == rev
                and data == (folder / "changes.diff").read_bytes(),
                "Stale revision",
            )
            original, work = inputs(folder)
            for name, content in original.items():
                w.require(
                    base.setdefault(name, content) == content, "Base conflict: " + name
                )
            for name in changed:
                before = original.get(name)
                after = work.get(name)
                if name in changes:
                    from merge_edits import merge

                    first, left = changes[name]
                    w.require(first == before, "Base conflict: " + name)
                    after = merge(name, before, left, after)
                changes[name] = (before, after)
    work = base.copy()
    for name, (before, after) in changes.items():
        w.require(base.get(name) == before, "Creation conflict: " + name)
        if after is None:
            del work[name]
        else:
            work[name] = after
    rev = (
        next(iter(revisions.values()))
        if len(revisions) == 1
        else w.revision(json.dumps(revisions, sort_keys=True).encode())
    )
    rows = suite(base, work, names, rev, time.monotonic() + 40, worktree=worktree)
    if local:
        redact(rows)
    return {
        "revisions": revisions,
        "revision": rev,
        "changed": sorted(changes),
        "checks": rows,
        "passed": all(r["status"] == "passed" for r in rows),
    }


def describe(key, expected=None, path=None, symbol=None, offset=0):
    """Summary and filtered previews are review aids only, never an apply payload."""
    from symbols import inspect_changes

    with w.lock():
        folder = w.jobdir(key)
        j = w.state(folder)
        w.require(j["status"] not in w.ACTIVE, "Wait for completion")
        changed, patch = w.patch(folder)
        rev = w.revision(patch)
        w.require(
            rev == j.get("revision", rev) and (expected is None or rev == expected),
            "Stale revision",
        )
        w.require(not offset or expected, "Pin the current revision for pagination")
        if path:
            w.require(path in changed, "Unknown changed path")
        base = w.snapshot(folder / "base")
        work = w.snapshot(folder / "work")
        if j["status"] == "done":
            w.require(
                patch == (folder / "changes.diff").read_bytes(), "Staging changed"
            )
    info = inspect_changes(base, work, path, symbol)
    out = {
        "id": key,
        "revision": rev,
        "outcome": w.outcome(j),
        "review_required": bool(changed) and not j.get("applied"),
        "retries": sum(
            j.get(k, 0)
            for k in ("recoveries", "continuations", "fix_attempts", "rate_retries")
        ),
        "checks": {
            row["command"]: {
                "status": row["status"],
                **({"tests": row["tests"]} if "tests" in row else {}),
            }
            for row in j.get("checks", [])
        },
    }
    if path or symbol:
        data = info.get("patch", "")
        w.require(0 <= offset <= len(data), "Bad offset")
        out.update(
            preview=data[offset : offset + w.PAGE],
            next_offset=(offset + w.PAGE if offset + w.PAGE < len(data) else None),
            filtered=True,
        )
    else:
        rows = info["files"]
        for row in rows:
            names = row["symbols"]
            row["symbol_count"] = len(names)
            row["symbols"] = [n[:80] for n in names[:10]]
        w.require(0 <= offset <= len(rows), "Bad file offset")
        out.update(
            file_count=len(rows),
            symbol_count=info["counts"]["symbols"],
            added=info["counts"]["added"],
            removed=info["counts"]["removed"],
            tests_added=info.get("tests_added"),
            files=rows[offset : offset + 10],
            next_offset=(offset + 10 if offset + 10 < len(rows) else None),
        )
    return out
