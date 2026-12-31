"""Installed integration checks without sending a prompt to a provider."""

import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def check(quiet=False):
    python = str(HERE / ".venv/bin/python")
    checks = [
        (
            "Unit tests",
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
        ),
        (
            "OpenCode sandbox",
            [
                str(HERE / "sandbox"),
                str(HERE / "tests"),
                "--read-only",
                "--version",
            ],
        ),
        ("MCP discovery", [python, "tests/mcp_smoke.py"]),
        ("Concurrent wait", [python, "tests/mcp_concurrency.py"]),
        ("All 16 tools with a model stub", [python, "tests/mcp_roundtrip.py"]),
        ("Codex integration", [sys.executable, "tests/codex_connection.py"]),
    ]
    rows = []
    for name, cmd in checks:
        start = time.monotonic()
        row = {"check": name}
        try:
            res = subprocess.run(
                cmd, cwd=HERE, capture_output=True, text=True, timeout=35, check=False
            )
            if res.returncode:
                row["error"] = (res.stderr or res.stdout)[
                    -800:
                ].strip() or f"exit {res.returncode}"
            elif name == "Unit tests":
                match = re.search(r"Ran (\d+) tests", res.stderr)
                if not match or not int(match[1]):
                    row["error"] = "No tests discovered"
                else:
                    row["detail"] = f"{match[1]} passed"
            elif name in {"Concurrent wait", "OpenCode sandbox"}:
                row["detail"] = res.stdout.strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            row["error"] = str(exc)
        row["seconds"] = round(time.monotonic() - start, 2)
        row["ok"] = "error" not in row
        rows.append(row)
        if not quiet:
            label = "OK" if row["ok"] else "FAIL"
            print(
                f"{label:4}  {name:30} {row.get('detail', row.get('error', ''))}",
                flush=True,
            )
    return {
        "status": "done" if all(x["ok"] for x in rows) else "failed",
        "checks": rows,
    }
