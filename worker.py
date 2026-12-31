"""Shared CLI and MCP job manager for a local OpenCode Go worker."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess as sp
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

if __name__ == "__main__":
    sys.modules["worker"] = sys.modules[__name__]

import stages
import throttle
import usage

HERE = Path(__file__).resolve().parent
ROOT = Path.home() / ".local/state/ds-worker/jobs"
MODEL = "opencode-go/deepseek-v4.1-flash"
ACTIVE = {"starting", "running"}
MAX_SIZE = 512 * 1024
PREVIEW = 3000
PAGE = 12000
os.umask(0o077)
os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


@contextmanager
def lock():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (ROOT / ".lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def jobdir(key):
    require(re.fullmatch(r"[a-f0-9]{10}", key), "Use a job ID from ds-worker status")
    folder = ROOT / key
    require((folder / "job.json").is_file(), "Unknown job")
    return folder


def load(folder):
    return json.loads((folder / "job.json").read_text())


def store(folder, job):
    save(folder / "job.json", job)


def outcome(j):
    if j.get("applied"):
        return "applied"
    status = j["status"]
    if status == "done":
        if j.get("passed") is False:
            return "test_failed"
        if j.get("incomplete"):
            return "partial"
        return "needs_review" if j.get("changed") or j.get("blocked") else "done"
    if status == "failed":
        error = j.get("error", "").lower()
        if re.search(
            r"\b429\b|rate[ _-]?limit|quota exceeded|too many requests", error
        ):
            return "rate_limited"
        if re.search(
            r"context[ _-]?(length|window|limit)|too many tokens|prompt too long", error
        ):
            return "context_limit"
        if j.get("changed"):
            return "partial"
    return status


def finish(folder, j, status, **details):
    """Record all terminal states, so waiters remain pinned to the requested turn."""
    j.pop("retry_at", None)
    j.update(status=status, phase=status, end=time.time(), **details)
    run = folder / str(j["turn"])
    if run.is_dir():
        save(run / "result.json", j)
    store(folder, j)


def save_partial(folder, j):
    """Discard stale check claims and capture any valid stage after an interruption."""
    for field in ("passed", "checks", "revision", "changed", "review_required"):
        j.pop(field, None)
    try:
        changed, data = patch(folder)
        j.update(changed=changed, revision=stages.checkpoint(folder, data))
    except (OSError, ValueError, sp.SubprocessError):
        j["blocked"] = "Staging validation failed. Inspect working copy."


def state(folder):
    """An exclusive advisory lock tracks the running process even after client exit.
    Called under the store lock. No systemd calls on the status path.
    """
    job = load(folder)
    if job["status"] not in ACTIVE:
        return job
    run = folder / str(job["turn"])
    if job.get("lease"):
        if job["status"] == "starting" and time.time() - job["start"] < 30:
            return job
        with (run / "lease").open("a") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return job
    else:
        # Compatibility with processes launched by a previous build.
        try:
            proc = sp.run(
                ["systemctl", "--user", "is-active", job["unit"]],
                check=False,
                capture_output=True,
                text=True,
                timeout=0.5,
            )
        except (OSError, sp.TimeoutExpired):
            return job
        if proc.stdout.strip() not in ("failed", "inactive"):
            return job
    save_partial(folder, job)
    if (run / "cancel").exists():
        finish(folder, job, "stopped")
    else:
        finish(
            folder,
            job,
            "failed",
            error="Service exited before completion. Resume the session or retry with fresh=True.",
        )
    return job


def recent():
    records = []
    for path in ROOT.glob("*/job.json"):
        if not re.fullmatch("[a-f0-9]{10}", path.parent.name):
            continue
        try:
            job = state(path.parent)
            if (
                job.get("id") != path.parent.name
                or not isinstance(job.get("start"), (int, float))
                or not all(field in job for field in ("name", "turn", "tools"))
            ):
                raise ValueError("incomplete record")
        except (ValueError, KeyError, TypeError, AttributeError, OSError):
            job = {
                "id": path.parent.name,
                "name": "invalid record",
                "start": 0,
                "end": 0,
                "status": "failed",
                "turn": 0,
                "tools": 0,
                "error": "Unreadable job metadata. Inspect job.json.",
            }
        records.append(job)
    return sorted(
        records, key=lambda j: (j["status"] in ACTIVE, j["start"]), reverse=True
    )


def status(limit=20, active_only=False):
    require(1 <= limit <= 100, "Use a limit of 1-100")
    with lock():
        jobs = recent()
        if active_only:
            jobs = [j for j in jobs if j["status"] in ACTIVE]
        return [summary(j, False) for j in jobs[:limit]]


def summary(j, detail=True):
    result = {
        k: j[k]
        for k in (
            "id",
            "name",
            "status",
            "turn",
            "tools",
            "tool_errors",
            "last_tool",
            "changed",
            "error",
            "applied",
            "mode",
            "effort",
            "outcome",
            "continuations",
            "phase",
            "steps",
            "max_steps",
            "revision",
            "passed",
            "blocked",
            "parent",
            "team",
            "team_steps",
            "depth",
            "repeated_reads",
            "budget_hit",
            "fix_attempts",
            "recoveries",
            "rate_retries",
            "retry_at",
            "last_success",
        )
        if k in j
    }
    result["outcome"] = outcome(j)
    result["seconds"] = round(max(0, j.get("end", time.time()) - j["start"]), 1)
    if detail:
        result.update(model=MODEL, work=str(ROOT / j["id"] / "work"), cwd=j["cwd"])
        for key in (
            "answer",
            "tokens",
            "session",
            "answer_truncated",
            "checks",
            "attempts",
            "policy",
            "messages",
            "review_required",
        ):
            if key in j:
                result[key] = j[key]
    return result


def result(key, turn=None, offset=0, check=True, full=False):
    require(turn is None or turn > 0, "Turn must be positive")
    require(offset >= 0, "Negative offset")
    require(
        not offset or turn is not None,
        "Pass turn from the first page when continuing an answer",
    )
    folder = jobdir(key)
    with lock():
        job = load(folder)
        old = turn is not None and turn != job["turn"]
        if old:
            record = folder / str(turn) / "result.json"
            require(record.is_file(), "No saved result for this turn")
            job = json.loads(record.read_text())
        elif check and job["status"] in ACTIVE:
            job = state(folder)
        out = summary(job)
        receipts = messages(folder / str(job["turn"]))
        if receipts:
            out["messages"] = receipts
        if old:
            out["historical"] = True
            out.pop("work", None)  # There is only one live staging directory.
        if (offset or full or job.get("answer_truncated")) and job["status"] == "done":
            answer = folder / str(job["turn"]) / "answer.txt"
            require(
                not job.get("answer_truncated") or answer.is_file(),
                "Full answer missing. Inspect events.jsonl",
            )
            text = (
                answer.read_bytes().decode()
                if answer.is_file()
                else job.get("answer", "")
            )
            require(offset <= len(text), "Answer offset out of range")
            end = len(text) if full else offset + PREVIEW
            out.update(
                answer=text[offset:end],
                answer_truncated=end < len(text),
                next_offset=end if end < len(text) else None,
            )
        elif offset:
            raise ValueError("Wait for a completed answer")
        return out


def safe_file(root, name):
    path = Path(name)
    require(
        name
        and path.parts
        and not path.is_absolute()
        and ".." not in path.parts
        and path.as_posix() == name
        and not any(ord(c) < 32 for c in name),
        "Use a simple project-relative filename",
    )
    for segment in path.parts:
        low = segment.lower()
        require(
            low
            not in {
                ".git",
                ".opencode",
                ".codex",
                ".agents",
                ".ssh",
                ".gnupg",
                ".aws",
                ".netrc",
                "agents.md",
                "opencode.json",
                "opencode.jsonc",
                "id_rsa",
                "id_ed25519",
                "credentials",
                "credentials.json",
                ".cargo",
                ".gitconfig",
                ".gitmodules",
                ".git-credentials",
                ".docker",
                ".kube",
                ".config",
                ".secrets",
                "secrets.json",
                "secrets.toml",
                "credentials.toml",
                "auth.json",
                ".npmrc",
                ".pypirc",
            }
            and not low.startswith(".env")
            and not low.endswith(
                (".pem", ".key", ".p12", ".pfx", ".kdbx", ".log", ".jsonl")
            ),
            f"Restricted file: {name}",
        )
        root = root / segment
        require(not root.is_symlink(), "Symlinks are not supported")
    return root


def read_text_file(path):
    require(
        path.is_file() and path.stat().st_size <= MAX_SIZE,
        f"Missing, non-regular or oversized file: {path.name}",
    )
    with path.open("rb") as handle:
        data = handle.read(MAX_SIZE + 1)
    require(b"\x00" not in data and len(data) <= MAX_SIZE, "Expected UTF-8 source text")
    data.decode()
    return data


def snapshot(folder):
    result = {}
    size = 0
    require(
        folder.is_dir() and not folder.is_symlink(),
        "Staging directory is missing or invalid",
    )
    for path in folder.rglob("*"):
        name = path.relative_to(folder).as_posix()
        safe_file(folder, name)
        if path.is_dir():
            continue
        data = read_text_file(path)
        size += len(data)
        require(
            size <= MAX_SIZE and len(result) < 64,
            "Staged files exceed 64 files or 512 KiB",
        )
        result[name] = data
    return result


def stage(folder, cwd, files):
    size = 0
    require(len(files) <= 64, "At most 64 files")
    base = folder / "base"
    base.mkdir()
    for name in dict.fromkeys(files):
        src = safe_file(cwd, name)
        data = read_text_file(src)
        size += len(data)
        require(size <= MAX_SIZE, "512 KiB total file limit")
        dest = base / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        dest.chmod(0o700 if src.stat().st_mode & 0o100 else 0o600)
    shutil.copytree(base, folder / "work")


def git(folder, *args, data=None):
    env = {
        "PATH": "/usr/bin",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CEILING_DIRECTORIES": str(folder.parent),
    }
    return sp.run(
        ["/usr/bin/git", *args],
        cwd=folder,
        input=data,
        check=False,
        capture_output=True,
        env=env,
        timeout=10,
    )


def patch(folder):
    base, work = snapshot(folder / "base"), snapshot(folder / "work")
    for name in base.keys() & work.keys():
        before = (folder / "base" / name).stat().st_mode
        after = (folder / "work" / name).stat().st_mode
        require(
            (before ^ after) & 0o100 == 0, f"Unexpected executable mode change: {name}"
        )
    changed = sorted(k for k in base.keys() | work.keys() if base.get(k) != work.get(k))
    p = git(
        folder,
        "diff",
        "--no-index",
        "--text",
        "--no-prefix",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--",
        "base",
        "work",
    )
    require(p.returncode in (0, 1), p.stderr.decode(errors="replace")[:500])
    require(bool(p.stdout) == bool(changed), "Diff and snapshot do not agree")
    return changed, p.stdout


def diff(key, since=None):
    with lock():
        folder = jobdir(key)
        j = state(folder)
        require(j["status"] == "done", "Wait for a successful run before reviewing")
        data = (folder / "changes.diff").read_bytes()
        if since:
            return stages.delta(folder, since, revision(data)), revision(data)
        return data.decode()


def revision(data):
    return hashlib.sha256(data).hexdigest()[:16]


def diff_page(key, offset=0, expected=None, since=None):
    if since:
        text, rev = diff(key, since)
    else:
        text = diff(key)
        rev = revision(text.encode())
    require(
        not offset or expected is not None,
        "Pass the first page revision when continuing",
    )
    require(
        expected is None or expected == rev,
        "Diff changed. Read the latest patch from offset 0",
    )
    require(0 <= offset <= len(text), "Patch offset out of range")
    return {
        "since_revision": since,
        "patch": text[offset : offset + PAGE],
        "revision": rev,
        "next_offset": offset + PAGE if offset + PAGE < len(text) else None,
    }


def apply(key, expected=None):
    """Only apply a complete reviewed patch on an unchanged base."""
    with lock():
        folder = jobdir(key)
        j = state(folder)
        require(
            j["status"] == "done" and not j.get("applied"), "Job not ready to apply"
        )
        require(not j.get("incomplete"), "Incomplete result. Resume before applying")
        require(j.get("mode") != "review", "Review jobs are read-only")
        root = Path(j["cwd"])
        require(root.resolve(strict=True) == root, "Source directory moved")
        changed, data = patch(folder)
        require(
            expected is None or revision(data) == expected,
            "Stale revision. Review the latest diff",
        )
        patch_path = folder / "changes.diff"
        require(
            data and data == patch_path.read_bytes(),
            "No changes or staging changed after review",
        )
        base = snapshot(folder / "base")
        local = stages.local_files(folder, original=True)
        require(not local.keys() & set(changed), "Local build file collision")
        modes = {}
        for name in base.keys() | set(changed):
            path = safe_file(root, name)
            require(
                (read_text_file(path) if path.exists() else None) == base.get(name),
                f"Local conflict: {name}",
            )
            if name in changed and name in base:
                modes[name] = path.stat().st_mode & 0o777
        for flags in (["--check"], []):
            p = git(root, "apply", "--whitespace=nowarn", *flags, "-", data=data)
            require(p.returncode == 0, p.stderr.decode(errors="replace")[:600])
        # The private job umask must not narrow permissions on pre-existing project files.
        for name, mode in modes.items():
            path = safe_file(root, name)
            if path.is_file():
                path.chmod(mode)
        staged = snapshot(folder / "work")
        for name in changed:
            path = safe_file(root, name)
            require(
                (read_text_file(path) if path.exists() else None) == staged.get(name),
                f"Post-apply verification failed for {name}. Inspect the working directory",
            )
        j["applied"] = True
        store(folder, j)
        return {"id": key, "applied": changed}


def start(
    task,
    cwd=None,
    files=None,
    name="",
    timeout=0,
    resume=None,
    mode="edit",
    expected_turn=None,
    fresh=False,
    request_id=None,
    effort=None,
    workspace="files",
    build_files=None,
    checks=None,
    max_fix_attempts=0,
    size="unlimited",
    max_steps=None,
    limits=None,
    parent=None,
    team_steps=None,
    auto_continue=True,
    notify=False,
    context=None,
    upstream=None,
):
    require(effort in (None, "default", "low"), "Choose default or low effort")
    require(mode in ("edit", "review"), "Use edit or review mode")
    require(
        bool(task.strip()) and len(task) <= 32000,
        "Need 1-32000 characters for the task",
    )
    require(timeout == 0 or timeout >= 5, "Use 0 (no timeout) or at least 5 seconds")
    require(resume is None or bool(resume), "Need a job ID for resume")
    require((len(name) <= 50 and name.isprintable()) or name == "", "Invalid label")
    require(not fresh or resume, "Fresh retry requires an existing job")
    shared = None
    if context:
        import projects

        require(
            not resume and not parent and not files,
            "Context replaces files for a new job",
        )
        shared, meta = projects.project(context)
        require(
            str(Path(cwd or os.getcwd()).resolve()) == meta["cwd"],
            "Context is scoped to one directory",
        )
        files = meta["files"]
        if meta["brief"]:
            task = "Shared project brief:\n" + meta["brief"] + "\nAssignment:\n" + task
        require(len(task) <= 32000, "Task plus shared brief exceeds 32000 characters")
    require(not upstream or context, "Dependencies require a project context")
    files = files or []
    build_files = build_files or []
    policy = stages.options(
        files,
        workspace,
        build_files,
        checks or [],
        max_fix_attempts,
        size,
        max_steps,
        limits or {},
    )
    require(not max_fix_attempts or mode == "edit", "Auto-fix requires edit mode")
    require(
        team_steps is None or (not parent and team_steps >= 3),
        "Invalid team budget",
    )
    request_hash = None
    if request_id is not None:
        require(
            not resume and re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", request_id),
            "Invalid request_id",
        )
        request_hash = hashlib.sha256(
            json.dumps(
                [
                    request_id,
                    task,
                    str(Path(cwd or os.getcwd()).resolve()),
                    files or [],
                    name,
                    timeout,
                    mode,
                    *([context, upstream] if context else []),
                    *([] if auto_continue and not notify else [auto_continue, notify]),
                    *(["low"] if effort == "low" else []),
                    *(
                        [policy, build_files, parent, team_steps]
                        if build_files
                        or checks
                        or limits
                        or max_steps
                        or size != "adaptive"
                        or workspace != "files"
                        or parent
                        or team_steps
                        else []
                    ),
                ]
            ).encode()
        ).hexdigest()
        prior_key = hashlib.sha256(request_id.encode()).hexdigest()[:10]
    policy.update(auto_continue=auto_continue, notify=notify)
    with lock():
        if request_hash and (ROOT / prior_key).exists():
            existing = state(jobdir(prior_key))
            require(
                existing.get("request_hash") == request_hash,
                "request_id already used with different arguments",
            )
            return {**summary(existing), "reused": True}
        team = {}
        if resume:
            folder = jobdir(resume)
            prev = state(folder)
            require(
                expected_turn is None or expected_turn == prev["turn"],
                "Stale turn. Check current status",
            )
            mode = prev.get("mode", "edit")
            if effort is None:
                effort = prev.get("effort")
            require(
                prev["status"] not in ACTIVE and not prev.get("applied"),
                "Resume after the session goes idle and before applying its changes",
            )
            require(
                prev.get("session") or fresh,
                "No session was created. Retry with fresh=True and a complete task",
            )
            require(
                not fresh
                or prev.get("incomplete")
                or prev["status"] in ("failed", "timeout", "stopped"),
                "Fresh retry only after a failure, timeout or stop",
            )
            snapshot(folder / "work")
            policy = prev.get("policy", policy)
            team = {
                k: prev[k]
                for k in ("team", "parent", "team_steps", "depth")
                if k in prev
            }
            if prev["status"] == "done" and not prev.get("revision"):
                old = (folder / "changes.diff").read_bytes()
                require(patch(folder)[1] == old, "Staging changed")
                stages.checkpoint(folder, old)
            key, name, cwd = resume, prev["name"], prev["cwd"]
            turn = prev["turn"] + 1
        else:
            key, turn = (prior_key if request_hash else uuid.uuid4().hex[:10]), 1
            folder = ROOT / key
            cwd = Path(cwd or os.getcwd()).resolve(strict=True)
            require(cwd.is_dir(), "Need a working directory")
            if parent:
                ancestor = state(jobdir(parent))
                require(
                    ancestor.get("team")
                    and ancestor["depth"] < 2
                    and not ancestor.get("applied"),
                    "Need a team parent below depth 2",
                )
                require(
                    str(cwd) == ancestor["cwd"]
                    and not build_files
                    and workspace == "files"
                    and not checks,
                    "Child must use parent project, files only, no checks",
                )
                require(
                    ancestor["mode"] == "edit" or mode == "review",
                    "Parent is read-only",
                )
                require(
                    set(files) <= snapshot(jobdir(parent) / "base").keys(),
                    "Child context exceeds parent",
                )
                team = {
                    "parent": parent,
                    "team": ancestor["team"],
                    "team_steps": ancestor["team_steps"],
                    "depth": ancestor["depth"] + 1,
                }
            elif team_steps:
                team = {"team": key, "team_steps": team_steps, "depth": 0}
        if team:
            root = ROOT / team["team"]
            require(not (root / "cancel-tree").exists(), "Team cancelled")
            if not policy["max_steps"]:
                policy["max_steps"] = min(team["team_steps"], 30)
            reserved = sum(
                record.get("max_steps", 0)
                for record in history(
                    [x["id"] for x in recent() if x.get("team") == team["team"]]
                )
            )
            require(
                reserved + policy["max_steps"] <= team["team_steps"],
                "Team step budget exhausted",
            )
        if not resume:
            folder.mkdir()
            try:
                source = (
                    shared / "base"
                    if shared
                    else jobdir(parent) / "base"
                    if parent
                    else cwd
                )
                stage(folder, source, files)
                stages.prepare(folder, cwd, build_files)
                stages.checkpoint(folder, b"")
                if upstream:
                    projects.seed(folder, context, upstream, mode)
            except Exception:
                shutil.rmtree(folder)
                raise
        j = {
            "id": key,
            **team,
            "policy": policy,
            "context": prev.get("context") if resume else context,
            "upstream": prev.get("upstream") if resume else upstream,
            "max_steps": policy["max_steps"],
            "steps": 0,
            "mode": mode,
            "effort": effort or "default",
            "turn": turn,
            "name": name or key,
            "start": time.time(),
            "cwd": str(cwd),
            "status": "starting",
            "lease": True,
            "timeout": timeout,
            "tools": 0,
            "unit": f"ds-worker-{key}-{turn}.service",
        }
        if resume and not fresh:
            j["session"] = prev["session"]
            j["reads"] = prev.get("reads", {})
        if resume:
            request_hash = prev.get("request_hash")
        if request_hash:
            j["request_hash"] = request_hash
        run = folder / str(turn)
        require(
            not run.exists(), "Unexpected existing turn directory. Inspect job history."
        )
        try:
            run.mkdir()
            (run / "task.txt").write_text(task)
            store(folder, j)
        except OSError:
            if not resume:
                shutil.rmtree(folder, ignore_errors=True)
            elif run.exists() and not (run / "result.json").exists():
                shutil.rmtree(run, ignore_errors=True)
            raise
        try:
            p = sp.run(
                [
                    "systemd-run",
                    "--user",
                    "--quiet",
                    "--collect",
                    "--service-type=exec",
                    "--unit",
                    j["unit"],
                    "-p",
                    f"RuntimeMaxSec={timeout + 30}"
                    if timeout
                    else "RuntimeMaxSec=infinity",
                    "-p",
                    "TimeoutStopSec=3",
                    "-p",
                    "UMask=0077",
                    sys.executable,
                    str(HERE / "worker.py"),
                    key,
                    str(turn),
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            require(p.returncode == 0, p.stderr[:500])
        except Exception as exc:
            finish(folder, j, "failed", error=str(exc))
            raise RuntimeError(f"Could not launch job {key}: {exc}") from exc
        return summary(j)


def wait(key, seconds=30, turn=None):
    require(seconds is None or seconds >= 0, "Invalid wait duration")
    deadline = time.monotonic() + seconds if seconds is not None else float("inf")
    next_check = 0
    while True:
        now = time.monotonic()
        check = now >= next_check or now >= deadline
        current = result(key, turn, check=check)
        if current["status"] not in ACTIVE or now >= deadline:
            return current
        if check:
            next_check = now + 2
        turn = current["turn"]
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))


def stop(key, turn=None):
    with lock():
        folder = jobdir(key)
        j = state(folder)
        require(turn is None or turn == j["turn"], "Refusing to stop a newer turn")
        if j["status"] not in ACTIVE:
            return summary(j)
        if j["status"] == "starting":
            save_partial(folder, j)
            finish(folder, j, "stopped")
            return summary(j)
        if j.get("lease"):
            (folder / str(j["turn"]) / "cancel").touch()
        else:
            # Older workers do not monitor a cancellation marker.
            sp.run(
                ["systemctl", "--user", "stop", j["unit"]],
                check=True,
                timeout=6,
                capture_output=True,
            )
            finish(folder, j, "stopped")
            return summary(j)
    return wait(key, 8, j["turn"])


@contextmanager
def cancellation(proc, run):
    """Stop only the model subprocess. A finished answer can still be committed."""
    done = threading.Event()

    def monitor():
        while not done.wait(0.1):
            if (run / "cancel").exists():
                proc.terminate()
                if not done.wait(3):
                    proc.kill()
                return

    thread = threading.Thread(target=monitor, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


def consume(j, line, chunks=None):
    event = json.loads(line)
    kind = event.get("type")
    part = event.get("part") or {}
    session = event.get("sessionID")
    if session:
        require(session == j.get("session", session), "Unexpected session ID")
        j["session"] = session
    if kind == "error":
        delay = throttle.retry_delay(event)
        if delay is not None:
            raise throttle.RateLimited(delay)
        raise RuntimeError(str(event.get("error", event))[:700])
    if kind == "step_start":
        for key in ("answer", "answer_truncated", "reason"):
            j.pop(key, None)
        if chunks is not None:
            chunks.clear()
    if kind == "tool_use":
        j["tools"] += 1
        j["last_tool"] = part.get("tool", "?")
        if (part.get("state") or {}).get("status") == "error":
            j["tool_errors"] = j.get("tool_errors", 0) + 1
        else:
            j["last_success"] = j["last_tool"]
            args = (part.get("state") or {}).get("input") or {}
            path = args.get("path", "").removeprefix("/work/")
            if j["last_tool"] in ("patch", "apply_patch"):
                j.pop("reads", None)
            elif j["last_tool"] in ("edit", "write"):
                j.setdefault("reads", {}).pop(path, None)
            elif j["last_tool"] == "read" and path:
                span = [args.get("offset", 1), args.get("limit")]
                ranges = j.setdefault("reads", {}).setdefault(path, [])
                if span in ranges:
                    j["repeated_reads"] = j.get("repeated_reads", 0) + 1
                elif len(ranges) < 64:
                    ranges.append(span)
    if kind == "text":
        value = part.get("text", "")
        if chunks is not None:
            chunks.append(value)
        preview = j.get("answer", "") + value
        j["answer"] = preview[:PREVIEW]
        if len(preview) > PREVIEW:
            j["answer_truncated"] = True

    if kind == "step_finish":
        j["steps"] = j.get("steps", 0) + 1
        j["reason"] = part.get("reason")
        tokens = part.get("tokens") or {}
        total = j.setdefault("tokens", {})
        for key in ("input", "output", "reasoning"):
            total[key] = total.get(key, 0) + tokens.get(key, 0)
        total["cache_write"] = total.get("cache_write", 0) + tokens.get(
            "cache", {}
        ).get("write", 0)
        total["cache_read"] = total.get("cache_read", 0) + tokens.get("cache", {}).get(
            "read", 0
        )


def run_job(key, turn):
    folder = jobdir(key)
    run = folder / str(turn)
    with (run / "lease").open("a") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        execute(folder, run, key, turn)


def execute(folder, run, key, turn):
    with lock():
        j = load(folder)
        if turn != j["turn"] or j["status"] != "starting":
            return
        j.update(status="running")
        store(folder, j)
    from pipeline import drive

    try:
        drive(folder, run, j)
    except Exception as exc:  # noqa: BLE001 - job boundary
        save_partial(folder, j)
        if (run / "cancel").exists():
            j.update(status="stopped")
        else:
            j.update(
                status="timeout" if isinstance(exc, TimeoutError) else "failed",
                error=str(exc)[:800],
            )
    with lock():
        current = load(folder)
        if current["turn"] == turn and current["status"] in ACTIVE:
            j.update(phase=j["status"])
            finish(folder, j, j["status"])
    if j.get("policy", {}).get("notify"):
        desktop(j["id"], outcome(j))


def desktop(key, result):
    """No paths, generated text, or project names in notifications."""
    try:
        return (
            sp.run(
                [
                    "/usr/bin/notify-send",
                    "--app-name=DeepSeek Worker",
                    "DeepSeek " + key,
                    result,
                ],
                timeout=3,
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
    except (OSError, sp.SubprocessError):
        return False


def history(ids):
    for key in dict.fromkeys(ids):
        folder = jobdir(key)
        live = state(folder)
        for n in range(1, live["turn"]):
            path = folder / str(n) / "result.json"
            if path.is_file():
                yield json.loads(path.read_text())
        yield live


def stats(ids):
    with lock():
        return usage.aggregate(history(ids))


def stop_tree(key, turn):
    with lock():
        j = state(jobdir(key))
        require(
            turn == j["turn"] and j.get("team") == key, "Need current team root turn"
        )
        (jobdir(key) / "cancel-tree").touch()
        jobs = [
            (x["id"], x["turn"])
            for x in recent()
            if x.get("team") == key and x["status"] in ACTIVE
        ]
        for child, n in jobs:
            (jobdir(child) / str(n) / "cancel").touch()
    return {"team": key, "stopped": [stop(child, n)["id"] for child, n in jobs]}


def ready(turns):
    rows = [result(key, n) for key, n in turns.items()]
    return [
        {
            k: r[k]
            for k in (
                "id",
                "turn",
                "status",
                "blocked",
                "outcome",
                "revision",
                "passed",
                "historical",
            )
            if k in r
        }
        for r in rows
        if r["status"] not in ACTIVE or r.get("blocked")
    ]


def messages(run):
    return [{k: v for k, v in item.items() if k != "message"} for item in inbox(run)]


def logs(key, turn=None):
    with lock():
        folder = jobdir(key)
        j = state(folder)
        run = folder / str(turn or j["turn"])
        if turn is not None and turn != j["turn"]:
            require(
                type(turn) is int and turn > 0 and (run / "result.json").is_file(),
                "Unknown turn",
            )
            j = json.loads((run / "result.json").read_text())
        info = summary(j, False)
        info.pop("error", None)
        info["messages"] = messages(run)
        info["attempts"] = j.get("attempts", [])
        info["reads"] = j.get("reads", {})
        info["checkpoints"] = sorted(
            p.name
            for p in (folder / "versions").glob("*")
            if re.fullmatch("[0-9a-f]{16}", p.name)
        )
        info["checks"] = []
        log = run / "checks.jsonl"
        if log.exists():
            for line in log.read_text().splitlines():
                try:
                    rows = json.loads(line)
                except ValueError:
                    continue
                info["checks"].append(
                    [
                        {k: v for k, v in row.items() if k != "diagnostic"}
                        for row in rows
                    ]
                )
        return info


def send(key, turn, message, priority="normal", source=None, rev=None):
    require(bool(source) == bool(rev), "Provide source and revision together")
    require(
        priority in ("normal", "high") and 0 < len(message.strip()) <= 4000,
        "Invalid message",
    )
    with lock():
        folder = jobdir(key)
        j = state(folder)
        require(
            j["turn"] == turn and j["status"] in ACTIVE and j.get("phase") != "closing",
            "Need active turn; use resume when idle",
        )
        run = folder / str(turn)
        if source:
            src = state(jobdir(source))
            require(
                src["status"] == "done"
                and src.get("revision") == rev
                and src["cwd"] == j["cwd"],
                "Need completed source revision in same project",
            )
            origin = snapshot(jobdir(source) / "base")
            dest = snapshot(folder / "base")
            require(
                origin.items() <= dest.items(),
                "Shared source exceeds destination context",
            )
        messages = inbox(run)
        require(len(messages) < 12, "Queue full")
        item = {
            "number": len(messages) + 1,
            "priority": priority,
            "source": source,
            "revision": rev,
            "status": "queued",
            "message": message,
        }
        messages.append(item)
        save(run / "inbox.json", messages)
        return {k: v for k, v in item.items() if k != "message"}


def inbox(run):
    path = run / "inbox.json"
    return json.loads(path.read_text()) if path.exists() else []


if __name__ == "__main__":
    run_job(sys.argv[1], int(sys.argv[2]))
