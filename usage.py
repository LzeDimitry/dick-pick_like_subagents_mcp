"""Aggregate token and activity usage across worker job turns."""

import time

FIELDS = (
    "input",
    "output",
    "reasoning",
    "cache_read",
    "cache_write",
    "steps",
    "tools",
    "repeated_reads",
)
TOKEN_FIELDS = FIELDS[:5]


def _flat(record):
    tokens = record.get("tokens") or {}
    values = {name: tokens.get(name, 0) or 0 for name in TOKEN_FIELDS}
    values.update({name: record.get(name, 0) or 0 for name in FIELDS[5:]})
    return values


def _add(target, values):
    for name in FIELDS:
        target[name] += values[name]


def _count(record, name):
    value = record.get(name, 0)
    return value if isinstance(value, (int, float)) else 0


def _seconds(record, now):
    start = record.get("start")
    if not isinstance(start, (int, float)):
        return 0
    end = record.get("end")
    if end is None and record.get("status") in ("active", "running", "starting"):
        end = now
    if not isinstance(end, (int, float)):
        return 0
    return max(0, end - start)


def aggregate(records, now=None):
    now = time.time() if now is None else now
    totals = dict.fromkeys(FIELDS, 0)
    jobs = {}
    turns = []
    activity = {
        "seconds": 0,
        "retries": 0,
        "resumes": 0,
        "quota_remaining": None,
        "per_job": {},
    }
    for record in records:
        flat = _flat(record)
        _add(totals, flat)
        job_id = record.get("id")
        _add(jobs.setdefault(job_id, dict.fromkeys(FIELDS, 0)), flat)
        seconds = _seconds(record, now)
        retries = sum(
            _count(record, name)
            for name in ("fix_attempts", "recoveries", "continuations", "rate_retries")
        )
        resume = 1 if (record.get("turn") or 0) > 1 else 0
        job = activity["per_job"].setdefault(
            job_id, {"seconds": 0, "retries": 0, "resumes": 0}
        )
        job["seconds"] += seconds
        job["retries"] += retries
        job["resumes"] += resume
        activity["seconds"] += seconds
        activity["retries"] += retries
        activity["resumes"] += resume
        turns.append(
            dict(
                flat,
                id=job_id,
                turn=record.get("turn"),
                status=record.get("status"),
                attempts=record.get("attempts", []),
                seconds=round(seconds, 2),
                retries=retries,
            )
        )
    turns.sort(key=lambda item: (item["id"], item["turn"]))
    activity["seconds"] = round(activity["seconds"], 2)
    for job in activity["per_job"].values():
        job["seconds"] = round(job["seconds"], 2)
    return {"totals": totals, "jobs": jobs, "turns": turns, "activity": activity}
