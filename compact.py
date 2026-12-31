"""Compact MCP replies for job manager results."""

import copy

_KEEP = (
    "id",
    "outcome",
    "continuations",
    "fix_attempts",
    "recoveries",
    "rate_retries",
    "retry_at",
    "turn",
    "status",
    "revision",
    "changed",
    "passed",
    "blocked",
    "reused",
    "review_required",
    "budget_hit",
    "applied",
    "historical",
    "answer_truncated",
    "next_offset",
    "phase",
    "seconds",
    "mode",
    "messages",
)


def _short(command):
    parts = command.split()
    return (
        parts[1]
        if len(parts) > 1 and parts[0] in ("cargo", "git")
        else (parts[0] if parts else command)
    )


def _checks(items):
    out = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("command"), str):
            continue
        status, code = item.get("status"), item.get("exit_code")
        entry = {"status": status}
        if "tests" in item:
            entry["tests"] = item["tests"]
        if status != "passed" and code is not None:
            entry["exit_code"] = code
        out[_short(item["command"])] = entry
    return out


def job(data: dict) -> dict:
    """Return a compact copy of a job reply without mutating data."""
    status = data.get("status")
    out = {key: copy.deepcopy(data[key]) for key in _KEEP if key in data}
    if out.get("phase") == status:
        out.pop("phase", None)
    if (
        data.get("mode") == "edit"
        and "work" in data
        and status not in ("running", "starting")
    ):
        out["work"] = copy.deepcopy(data["work"])
    if status == "done" and "answer" in data:
        out["answer"] = data["answer"]
    if (
        status in ("failed", "error", "timeout", "stopped")
        and data.get("error") is not None
    ):
        out["error"] = str(data["error"])[:300]
    if isinstance(data.get("checks"), list):
        out["checks"] = _checks(data["checks"])
    return out
