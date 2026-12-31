"""Fixed local Rust checks. Only disposable tmpfs is writable by project code."""

import os
import re
import selectors
import signal
import subprocess as sp
import time
from pathlib import Path

COMMANDS = {
    "pytest": ["pytest", "-q", "--disable-warnings"],
    "npm": ["npm", "--offline", "--no-audit", "--no-fund", "test"],
    "check": ["cargo", "check", "--offline"],
    "test": ["cargo", "test", "--offline"],
    "clippy": ["cargo", "clippy", "--offline", "--", "-D", "warnings"],
    "fmt": ["cargo", "fmt", "--all", "--", "--check"],
    "diff": ["git", "diff", "--check", "--no-index", "/base", "/input"],
}
CACHE = Path.home() / ".local/state/ds-worker/cargo-public"
LIMIT = 16384


def command(root, base, argv, worktree):
    setup = """
    mkdir /tmp/home /tmp/cargo
    if test -d /registry; then cp -R /registry /tmp/cargo/registry; fi
    if test "$1" = worktree; then
        git init -q /tmp/repo
        cd /tmp/repo
        cp -R /base/. .
        git add --force .
        git -c user.name=local -c user.email=local@localhost commit --allow-empty -qm baseline
        git worktree add -q -b staged /tmp/project
        cd /tmp/project
        git rm -qrf --ignore-unmatch .
    else
        mkdir /tmp/project
        cd /tmp/project
    fi
    cp -R /input/. .
    shift
    exec "$@"
    """
    cmd = [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "-p",
        "MemoryMax=3G",
        "-p",
        "MemorySwapMax=0",
        "-p",
        "TasksMax=96",
        "-p",
        "CPUQuota=200%",
        "-p",
        "RuntimeMaxSec=130",
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib",
        "/lib64",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        str(root),
        "/input",
        "--ro-bind",
        str(base),
        "/base",
        "--clearenv",
        "--setenv",
        "HOME",
        "/tmp/home",
        "--setenv",
        "PATH",
        "/usr/bin",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "CARGO_NET_OFFLINE",
        "true",
        "--setenv",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "1",
        "--setenv",
        "CARGO_BUILD_JOBS",
        "2",
        "--setenv",
        "CARGO_HOME",
        "/tmp/cargo",
        "--setenv",
        "CARGO_PROFILE_DEV_DEBUG",
        "0",
        "--chdir",
        "/tmp",
    ]
    if CACHE.is_dir() and not CACHE.is_symlink() and argv[0] == "cargo":
        cmd.extend(["--ro-bind", str(CACHE), "/registry"])
    return [
        *cmd,
        "/bin/bash",
        "-ec",
        setup,
        "check",
        "worktree" if worktree else "copy",
        *argv,
    ]


def invoke(cmd, deadline, cancel):
    buf = bytearray()
    with (
        sp.Popen(
            cmd,
            stdin=sp.DEVNULL,
            stdout=sp.PIPE,
            stderr=sp.STDOUT,
            start_new_session=True,
        ) as p,
        selectors.DefaultSelector() as poll,
    ):
        poll.register(p.stdout, selectors.EVENT_READ)
        try:
            while True:
                if cancel and cancel.exists():
                    raise InterruptedError("Stopped during checks")
                if time.monotonic() >= deadline:
                    return 124, "Check timeout"
                if not poll.select(0.2):
                    continue
                piece = os.read(p.stdout.fileno(), 8192)
                if not piece:
                    return p.wait(timeout=2), buf.decode(errors="replace")
                buf.extend(piece)
                if len(buf) > LIMIT:
                    return 125, "Output limit exceeded\n" + buf[:LIMIT].decode(
                        errors="replace"
                    )
        finally:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def classify(code, text):
    if not code:
        return "passed"
    if any(
        s in text
        for s in (
            "no matching package",
            "failed to download",
            "offline mode",
            "ModuleNotFoundError:",
            "Cannot find module",
            "ERR_MODULE_NOT_FOUND",
            "ENOTCACHED",
            "Unable to update",
            "failed to get ",
        )
    ):
        return "dependencies"
    if (
        code in (124, 125, 126, 127)
        or code < 0
        or any(
            s in text
            for s in (
                "bwrap:",
                "Failed to ",
                "could not find `Cargo.toml`",
                "no such command:",
                "No space left",
                "command not found",
                "no tests ran",
                "no tests collected",
                "Missing script:",
                "Could not read package.json",
            )
        )
    ):
        return "environment"
    return "project"


def run(root, base, names, revision, deadline, cancel=None, worktree=False):
    results = []
    for name in names:
        argv = COMMANDS[name]
        row = {
            "command": " ".join(argv),
            "revision": revision,
            "exit_code": None,
            "status": "skipped",
        }
        results.append(row)
        now = time.monotonic()
        if now >= deadline:
            row["reason"] = "Time budget exhausted"
            continue
        try:
            code, output = invoke(
                command(root, base, argv, worktree), min(deadline, now + 120), cancel
            )
        except InterruptedError:
            raise
        except (OSError, sp.SubprocessError) as exc:
            code, output = 126, str(exc)
        # --no-index returns 1 for clean differences and 3 for whitespace problems.
        if name == "diff" and code == 1 and not output:
            row["clean_diff"] = True
        row.update(
            exit_code=code,
            status=classify(0 if row.get("clean_diff") else code, output),
            seconds=round(time.monotonic() - now, 2),
        )
        if name == "test":
            counts = re.findall(
                r"^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored;",
                output,
                re.MULTILINE,
            )
            if counts:
                row["tests"] = dict(
                    zip(
                        ("passed", "failed", "ignored"),
                        map(sum, zip(*(map(int, m) for m in counts))),
                    )
                )
        if name == "pytest":
            counts = re.findall(
                r"(\d+) (passed|failed|skipped|errors?)\b",
                output.strip().split("\n")[-1],
            )
            if counts:
                row["tests"] = {k: int(n) for n, k in counts}
            if code == 5:
                row["status"] = "environment"
        if name == "npm":
            counts = re.findall(
                r"^(?:#|ℹ) (pass|fail|skipped) (\d+)\s*$", output, re.MULTILINE
            )
            if counts:
                row["tests"] = {
                    {"pass": "passed", "fail": "failed"}.get(k, k): int(n)
                    for k, n in counts
                }
        if row["status"] != "passed":
            row["diagnostic"] = output[-3500:]
    return results
