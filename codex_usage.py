"""Read only local Codex accounting events. Never emit conversation content."""

import json
import os
import re
from collections import deque
from pathlib import Path

KEYS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)


def turns(lines, limit):
    rows = deque(maxlen=limit)
    latest = dict.fromkeys(KEYS, 0)
    start = None
    for line in lines:
        if '"event_msg"' not in line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "event_msg":
            continue
        p = event["payload"]
        kind = p.get("type")
        if kind == "task_started":
            start = latest
            turn = p.get("turn_id")
            when = event.get("timestamp")
        elif kind == "token_count":
            counters = (p.get("info") or {}).get("total_token_usage")
            if counters:
                latest = {k: counters.get(k, 0) for k in KEYS}
        elif kind in ("task_complete", "turn_aborted") and start is not None:
            delta = {k: latest[k] - start[k] for k in KEYS}
            if (
                p.get("turn_id") == turn
                and min(delta.values()) >= 0
                and delta["total_tokens"]
                and delta["cached_input_tokens"] <= delta["input_tokens"]
            ):
                rows.append(
                    {
                        "started_utc": when,
                        "event": kind,
                        **delta,
                        "uncached_input_tokens": delta["input_tokens"]
                        - delta["cached_input_tokens"],
                    }
                )
            start = None
    return list(rows)


def report(limit=1):
    thread = os.environ.get("CODEX_THREAD_ID", "")
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", thread) or not 1 <= limit <= 100:
        raise ValueError("Run inside the intended Codex thread with --limit 1-100")
    root = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "sessions"
    matched = list(root.glob("*/*/*/rollout-*-" + thread + ".jsonl"))
    if len(matched) != 1 or matched[0].is_symlink():
        raise ValueError("No unique local rollout for this Codex thread")
    with matched[0].open() as stream:
        return {"codex_turns": turns(stream, limit)}
