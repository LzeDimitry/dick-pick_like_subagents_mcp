"""Respect a provider 429 across workers sharing the local job store."""

import json
import math
import random
import re
import time
from email.utils import parsedate_to_datetime

HTTP429 = re.compile(
    r'(?i)(?:\bHTTP(?:/\d(?:\.\d)?)?|\bstatus(?:[ _-]?code)?|\berror)\b["\s:=\[]*429\b'
    r"|\b429\s*(?:too many requests|rate[ _-]?limit)|^\s*429(?:\s|:|$)"
)
HEADER = re.compile(r"(?im)\bretry-after[\x22']?\s*[:=]\s*[\x22']?([^\r\n\x22']+)")


class RateLimited(RuntimeError):
    def __init__(self, delay):
        super().__init__("HTTP 429 Too Many Requests")
        self.delay = delay


def retry_delay(error, now=None):
    """Return None for other errors, zero if the server supplied no valid delay."""
    now = time.time() if now is None else now
    pending = [error]
    delays = [0]
    found = False
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for key, item in value.items():
                name = key.lower().replace("_", "").replace("-", "")
                if (
                    name
                    in ("statuscode", "status", "code", "httpstatus", "httpstatuscode")
                    and str(item) == "429"
                ):
                    found = True
                elif name in ("retryafter", "retryafterms"):
                    delays.append(_delay(item, now, name == "retryafterms"))
                elif name in (
                    "data",
                    "error",
                    "message",
                    "response",
                    "headers",
                    "responseheaders",
                    "cause",
                    "details",
                ):
                    pending.append(item)
        elif isinstance(value, str):
            if HTTP429.search(value):
                found = True
            delays.extend(_delay(m[1], now) for m in HEADER.finditer(value))
    return max(delays) if found else None


def _delay(value, now, millis=False):
    raw = str(value).strip()
    if re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]+)?", raw):
        return math.ceil(float(raw) / (1000 if millis else 1))
    try:
        return max(0, math.ceil(parsedate_to_datetime(raw).timestamp() - now))
    except (OverflowError, OSError, TypeError, ValueError):
        return 0


def _until(root):
    try:
        return json.loads((root / ".cooldown.json").read_text())["until"]
    except FileNotFoundError:
        return 0


def postpone(store, minimum, streak):
    # Never shorten a Retry-After, even if it exceeds the fallback backoff.
    delay = max(minimum, min(300, 5 * 2 ** min(6, streak - 1)))
    with store.lock():
        until = max(_until(store.ROOT), time.time() + delay)
        store.save(store.ROOT / ".cooldown.json", {"until": until})


def wait(store, folder, run, job, deadline):
    marker = run / "cancel"
    previous = 0
    while True:
        if marker.exists():
            raise InterruptedError("Stopped during provider cooldown")
        if time.monotonic() >= deadline:
            raise TimeoutError("Configured time limit reached")
        until = _until(store.ROOT)
        if until > previous and until > time.time():
            previous = until
            # Spread simultaneous retries behind the shared minimum.
            job.update(phase="rate_limited", retry_at=until + random.uniform(0.1, 2.0))
            with store.lock():
                store.store(folder, job)
        left = job.get("retry_at", 0) - time.time()
        if left <= 0:
            job.pop("retry_at", None)
            return
        time.sleep(min(left, 0.25))
