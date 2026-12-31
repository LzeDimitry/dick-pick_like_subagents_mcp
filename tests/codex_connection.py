"""Start an ephemeral Codex thread and verify the real MCP transport without any model turn."""

import json
import subprocess
import sys
from pathlib import Path

p = subprocess.Popen(
    ["codex", "app-server", "--stdio"],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    text=True,
    stderr=subprocess.DEVNULL,
)


def send(payload):
    p.stdin.write(json.dumps(payload) + "\n")
    p.stdin.flush()


def request(seq, method, **params):
    send({"id": seq, "method": method, "params": params})
    for line in p.stdout:
        r = json.loads(line)
        if r.get("id") == seq:
            if "error" in r:
                raise RuntimeError(r["error"])
            return r["result"]
    raise RuntimeError("Server exited")


try:
    request(
        1,
        "initialize",
        clientInfo={"name": "ds_worker_check", "version": "0.1"},
        capabilities={"experimentalApi": True},
    )
    send({"method": "initialized", "params": {}})
    home = str(Path.home())
    skills = request(2, "skills/list", cwds=[home], forceReload=True)["data"]
    print(
        "skill",
        [
            (s["name"], s.get("enabled"))
            for x in skills
            for s in x["skills"]
            if s["name"] == "deepseek-delegate"
        ],
        flush=True,
    )
    assert any(
        s["name"] == "deepseek-delegate" and s.get("enabled")
        for x in skills
        for s in x["skills"]
    )
    thread = request(3, "thread/start", cwd=home, ephemeral=True)["thread"]["id"]
    tools = request(
        4,
        "mcpServerStatus/list",
        serverName="deepseek-worker",
        threadId=thread,
        detail="toolsAndAuthOnly",
    )
    print("Codex tools", [sorted(s["tools"]) for s in tools["data"]], flush=True)
    assert set(tools["data"][0]["tools"]) == {
        "ds_list",
        "ds_wait",
        "ds_spawn",
        "ds_stop",
        "ds_resume",
        "ds_apply",
        "ds_diff",
        "ds_logs",
        "ds_summary",
        "ds_project",
        "ds_pipeline",
        "ds_rollback",
        "ds_send",
        "ds_test",
        "ds_usage",
        "ds_wait_any",
    }
    result = request(
        5,
        "mcpServer/tool/call",
        threadId=thread,
        server="deepseek-worker",
        tool="ds_list",
        arguments={"limit": 1},
    )
    print("ds_list", str(result)[:360])
    assert not result.get("isError")
    if "--live-review" in sys.argv:
        review = request(
            6,
            "mcpServer/tool/call",
            threadId=thread,
            server="deepseek-worker",
            tool="ds_spawn",
            arguments={
                "cwd": str(Path(__file__).resolve().parent),
                "name": "stream-review",
                "mode": "review",
                "effort": "low",
                "files": ["test_streams.py"],
                "wait_seconds": 35,
                "task": "Стисло назви три випадки, які перевіряє test_streams.py. Файли не змінюй.",
            },
        )
        print(str(review.get("structuredContent", review))[:1200])
        assert not review.get("isError")

finally:
    p.stdin.close()
    try:
        p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        p.terminate()
