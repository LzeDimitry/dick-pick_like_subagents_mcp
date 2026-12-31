# DeepSeek Worker MCP for Codex

Delegate code edits, reviews and test runs to DeepSeek through OpenCode. Codex receives a short report and can inspect the patch before applying it. The worker edits a staged copy of selected files. Only `ds_apply` or `ds-worker apply` writes a reviewed revision back to the project.

The `ds-worker` CLI and the 16 MCP tools share the same jobs. You can start a task in Codex and check it from a terminal.

> **Before you delegate**
> DeepSeek receives the task, messages and selected context. Automatic fixes can also send test diagnostics. Check for secrets before sharing files. Run automated checks only on trusted code.

[Installation](#installation) · [CLI quick start](#cli-quick-start) · [Pipelines](#task-pipelines) · [Troubleshooting](#troubleshooting) · [Data and costs](#data-and-costs)

## Installation

### 1. Check the Linux prerequisites

Run the worker as your normal user in a Linux session with a working systemd user manager. The sandbox needs user namespaces and a version of Bubblewrap that supports `--disable-userns`.

| Component | What to install |
| --- | --- |
| System tools | Bash, Git, systemd, Bubblewrap and system Python with `tomllib` (Python 3.11+) |
| MCP runtime | `uv` to create a Python 3.13 virtual environment and install the pinned MCP package |
| Clients | Codex CLI and OpenCode with access to `opencode-go/deepseek-v4.1-flash`. Tested with Codex CLI 0.180.0 and OpenCode 2.2.7 |
| Full test suite | System installations of pytest, Node.js with npm, Rust with Cargo, rustfmt and Clippy |
| Desktop notifications | `notify-send` (optional) |

On Arch Linux, you can install the prerequisites with `sudo pacman -S --needed git python bubblewrap uv opencode openai-codex`. For the full test suite and desktop notifications, add `python-pytest nodejs npm rust libnotify` if you do not already have equivalent tools.

The sandbox uses absolute paths under `/usr/bin`. An OpenCode executable installed only in your home directory will be invisible inside the sandbox. Use a system installation that provides `/usr/bin/opencode`.

Run these checks in Bash. Resolve any missing programs or errors before continuing.

```bash
for tool in bash git python3 bwrap systemd-run opencode; do
  test -x "/usr/bin/$tool" || echo "Missing /usr/bin/$tool"
done
/usr/bin/python3 -c 'import tomllib'
/usr/bin/bwrap --help | grep -F -- --disable-userns
systemd-run --user --wait --quiet /usr/bin/true
uv --version
codex --version
/usr/bin/opencode --version
```

### 2. Connect OpenCode and clone the repository

Run `/usr/bin/opencode auth login` and choose OpenCode Go if you have not connected it yet. Keep credentials outside the checkout. The worker mounts OpenCode's data directory at `~/.local/share/opencode` and uses the agent configuration shipped in this repository.

```bash
git clone https://github.com/LzeDimitry/dick-pick_like_subagents_mcp.git
cd dick-pick_like_subagents_mcp
```

### 3. Install the CLI, skill and MCP server

Run the following block from the repository root for a **first install**. It checks for existing paths and an existing Codex registration before copying files. Use the same account you use for Codex. No `sudo` is needed.

```bash
(
  set -eu
  app="$HOME/.local/share/ds-worker"
  skill="$HOME/.agents/skills/deepseek-delegate"
  bin="$HOME/.local/bin/ds-worker"
  for path in "$app" "$skill" "$bin"; do
    if [ -e "$path" ] || [ -L "$path" ]; then
      printf 'Already exists: %s\n' "$path" >&2
      exit 1
    fi
  done
  if codex mcp get deepseek-worker >/dev/null 2>&1; then
    echo "Codex already has a deepseek-worker registration" >&2
    exit 1
  fi
  mkdir -p "$HOME/.local/bin" "$HOME/.agents/skills" "$app"
  cp -R ./*.py requirements.txt README.md sandbox config tests examples "$app/"
  uv venv --python 3.13 "$app/.venv"
  uv pip install --python "$app/.venv/bin/python" -r "$app/requirements.txt"
  ln -s "$app/cli.py" "$bin"
  cp -R skills/deepseek-delegate "$skill"
  codex mcp add deepseek-worker -- "$bin" mcp --compact
)
```

The installer copies the files. Updating the checkout alone leaves the installed version unchanged.

### 4. Verify the installation

```bash
export PATH="$HOME/.local/bin:$PATH"
codex mcp get deepseek-worker
ds-worker check
ds-worker status
```

If needed, add the `export` line to your shell profile. Look for `mcp --compact` in the registration and six `OK` lines from `ds-worker check`. The checks use a local model stub for the end-to-end test. They do not consume Go quota or verify your provider access.

### 5. Try it in Codex

Start a new Codex session in the repository root. For a first live request, try this prompt. It sends one public test file to DeepSeek and uses your Go quota.

> Use $deepseek-delegate to review only tests/test_streams.py with DeepSeek. Summarize three cases covered by the tests. Do not edit any files.

For automatic delegation, merge the [example instructions](examples/AGENTS.md.example) into `~/.codex/AGENTS.md`. Keep your existing project rules.

### Troubleshooting

| Symptom | What to check |
| --- | --- |
| `Already exists` | Inspect the reported path and run `codex mcp get deepseek-worker`. If the installation is complete, skip to step 4. |
| `ds-worker: command not found` | Check `~/.local/bin/ds-worker` and the `PATH` export in step 4. |
| Sandbox or systemd error | Repeat step 1 as the same user. Check user namespace support, the systemd user session and the location of OpenCode. |
| Codex cannot see the tools | Check the registration and `~/.agents/skills/deepseek-delegate/SKILL.md`, then start a fresh session. |
| Checks pass but live requests fail | Verify OpenCode Go authentication, model access and quota. For HTTP 429, let the existing job retry. |

## Keeping Codex responses compact

The installation above registers `ds-worker mcp --compact` with Codex. Running `ds-worker mcp` without that flag defaults to full responses. Override the default with `view` in `ds_spawn`, `ds_resume` or `ds_wait`.

- `view="compact"` returns the result, check status and revision. Logs, attempts and counters stay local. For long answers, pass the returned `next_offset` as `offset` and keep the same `turn`.
- `view="patch"` includes the entire patch on the first page if it fits within 4,000 characters. For larger changes, use `ds_diff`. Set `since_revision` to a revision you have already reviewed to see only subsequent changes.
- `view="full"` returns full diagnostics and statistics. By default the wait for one job is 40 seconds.

Run `ds-worker codex-usage --limit 3` inside a Codex session to see the last three completed turns. `input_tokens` includes `cached_input_tokens`. Use `uncached_input_tokens` for the remainder. `output_tokens` includes `reasoning_output_tokens`. Compare similar tasks using the same model and mode. Token counts alone cannot tell you the price or the remaining subscription quota.

## Automatic recovery after HTTP 429

On HTTP 429, the worker saves the current revision and waits at least as long as the provider requests in `Retry-After` (seconds or an HTTP date). The local delay grows from 5 seconds to 5 minutes, plus a small random offset. A longer provider delay takes precedence. Other local workers share this cooldown before making new calls.

While waiting, the job shows `status=running` and `phase=rate_limited`. Check `retry_at` (Unix time) and `rate_retries` through `ds_wait`, `ds_logs` or the CLI. The worker resumes the same job and turn, reusing the session when available. It never reapplies the patch. HTTP 429 retries have no fixed count. Cancel with `ds-worker stop ID --turn TURN`. Authentication errors, billing errors and timeouts do not trigger this retry loop.

An MCP wait can end while the job continues in the background. Explicit budgets, file safeguards, resource limits on checks and automatic stops for lack of progress still apply. Hardware and provider quotas determine practical concurrency.

## CLI quick start

Check the installation and list jobs without making a model call.

```bash
ds-worker check
ds-worker status
```

Review one file using your Go subscription.

```bash
cd ~/.local/share/ds-worker/tests
ds-worker run review "Explain what these tests check" --review --effort low -f test_streams.py --wait
```

Omit `--wait` to get the job ID immediately. Monitor progress with `watch -n 2 ds-worker status`. Read a long prompt from standard input with `ds-worker run name - < prompt.txt`. Add `--json` after a subcommand for machine-readable output.

| In Codex via MCP | In the terminal | What happens |
|---|---|---|
| ds_spawn | ds-worker run NAME "Task" -f src/main.py | Copies only the listed files, starts a new session |
| ds_list | ds-worker status | Recent jobs, time, call count and last tool |
| ds_wait | ds-worker wait ID | Waits, returns a short report, changed file names and counters |
| ds_wait with seconds=0 | ds-worker result ID | Shows the current state |
| ds_diff | ds-worker diff ID | Shows the cumulative difference from the initial snapshot |
| ds_resume | ds-worker resume ID "Clarification" --wait | Continues the same session until changes are applied |
| ds_apply with revision | ds-worker apply ID --revision REV | Checks the source files, applies the whole patch and checks the result |
| ds_stop | ds-worker stop ID | Stops the job's background service |

For `ds_spawn`, pass an absolute project path as `cwd`, a `task` and relative paths in `files`. The default wait is 40 seconds. Set `wait_seconds=0` to start work in the background. There is no local worker count limit. The default `timeout=0` disables the overall deadline. A positive timeout of at least five seconds covers the entire run, including HTTP 429 delays.

## Repeated requests and parallel work

- For code review choose `mode="review"` or `--review`. The copy is mounted read-only. For code that must change, leave the default `edit` mode.
- For short tasks you can set `effort="low"` or `--effort low`. New jobs without this parameter use the model's default mode. A continuation inherits the choice.
- For each new job you can assign a unique `request_id` or `--request-id`. If the connection breaks during startup, repeat the request with the same identifier and parameters. You will get the current state of the existing job with `reused=true`. Source file contents are not read again. For a new snapshot use a new key.
- `ds_list(active_only=true)` and `ds-worker status --active` show active jobs. Waiting for one job does not block other MCP calls. In the CLI exit code 3 means the wait window ended and work is still running.
- The run number `turn` lets you read a previous response and protect a newer run from a stale command. In the terminal use `ds-worker result ID --turn 1 --full`. MCP returns up to 3000 characters of the response per call. To continue, pass `next_offset` in the `offset` parameter with the same `turn`. Saved responses do not create separate working copies for each run.
- To retry after an early stop, run `ds-worker resume ID "Full task description" --turn 1 --fresh --wait`. In MCP this is `ds_resume` with `fresh=true`. This mode starts a new conversation and keeps existing files, including partial edits.

## Checking the result

OpenCode works in a separate directory. Without selected files or project context it starts empty. Each snapshot can contain up to 64 UTF-8 files totaling 512 KiB. The model can edit the staged copy in edit mode and has no shell access. The worker runs requested checks. A status of `done` means generation finished. Check `passed`, `checks`, `blocked` and `revision` before applying.

Review all edits, including new and deleted files. If the originals changed, start from a fresh snapshot. Applying a patch closes the staged copy for further edits. To continue an active job, wait for it to finish or stop it first. A normal resume requires the OpenCode session ID. After a failure, cancellation or timeout, use `fresh=true` to restart with the existing files.

### Patch version

`ds_diff` returns `revision` and up to 12,000 characters at a time. For later pages pass the received `revision` and `offset=next_offset`. The `ds_apply` call now requires `id` and `revision`. If the patch changes after checking, the server rejects the old version. Re-read the diff after each clarification.

Run `ds-worker diff ID --json` for the complete patch and its revision. Use that exact revision in `ds-worker apply ID --revision REV`.

Run tests that create files in a separate copy. Otherwise new files in the job working directory change the patch. For Python, `python3 -B -m unittest` is convenient.

## Autonomous work and context reuse

Use `ds_spawn` for a single job. With the default `auto_continue=true`, the worker divides the step budget into smaller runs. If the model signals `CONTINUE` or reaches the end of a run with an unfinished step, the worker saves the revision and resumes the same session. This continues until the task finishes, progress stops, the deadline expires or the budget runs out. Use `--no-auto-continue` to disable this behavior. Test-driven fixes have a separate retry budget.

Example for a trusted Python project. The code, shared description and test diagnostics must be suitable for an external service.

```bash
ds-worker run fix "Fix the cause of the error, keep the tests" \
  -f limits.py -f test_limits.py --checks pytest diff --max-fix-attempts 3 --notify
ds-worker summary ID
ds-worker summary ID --path limits.py --symbol bound --revision REV
```

Use `checks=["npm","diff"]` for Node.js or `checks=["pytest","diff"]` for Python. The worker runs `npm test` or `pytest` in the same offline sandbox as Cargo. The sandbox has access to system dependencies and explicitly supplied files. It cannot download packages, run arbitrary MCP commands or mount your personal `node_modules` or virtual environment. Pytest plugin autoloading is disabled. Test counts depend on the output format.

For compatibility, `status` tracks the job lifecycle. Use `outcome`, `passed`, `blocked` and `review_required` to decide what to do next.

| outcome | Action |
|---|---|
| done, needs_review | Check the requirements, test results and changes. If no checks were requested, passed may be absent |
| partial | There is unfinished work or a missing report. Review ds_summary, continue via ds_resume. Applying is blocked until completion |
| test_failed | Examine the error type in checks. For a missing dependency or environment error, fix the cause first |
| rate_limited | Wait for automatic recovery from HTTP 429. Check the provider quota if the wait persists |
| context_limit | Reduce the context before retrying |
| timeout, failed, stopped | Check the snapshots via ds_logs. If needed, run ds_resume with fresh=true and the full task |
| applied | Applied after an explicit revision choice. To cancel, prepare a separate reverse patch |

`ds_summary(id)` shows the number of changed lines, files, roughly identified functions and added tests. Heuristics are used for Rust, Python, JS and TS. The list contains up to 10 files per page and the first 10 names in a file. Specify `path` and/or `symbol` for a selective view. On the next page keep the revision and filters. A selective view does not cover all changes. Before applying, check the full patch or a sequence of checked diffs from a known base. For large patches view=patch also returns brief statistics.

### Task pipelines

1. Call `ds_project(cwd, files, brief)` to create an immutable local snapshot. It returns a context ID, a file count and an estimated list of imports. Include only approved files and a shareable architecture summary. For a single job, pass `context` in place of `files` to `ds_spawn` with the same `cwd`. Create a new snapshot when the project changes.
2. Call `ds_pipeline(context=..., tasks=..., notify=true)`. All workers receive the selected files and brief. Independent tasks can run concurrently. List task names in `after` to pass their checked edits to a dependent worker without routing the code through Codex. Use `ds_send` for additional instructions.
3. Call `ds_pipeline(id=..., seconds=40)` for status or `ds_pipeline(id=..., cancel=true)` to cancel. In the CLI there is `ds-worker pipeline ID --seconds 40` and `--cancel`. Do not pass id and tasks together. `notify=true` sends a local notification via notify-send with the ID and result. A desktop notification service is required for delivery.
4. Review and apply the cumulative patch from the final edit task once. Applying intermediate patches directly to the original files can cause the final base check to fail. Use `review` mode for read-only checks.

Example tasks array for MCP or for `ds-worker pipeline --context CONTEXT --tasks tasks.json --notify`.

```json
[
  {"name":"logic","task":"Fix the calculation. Keep the tests.","max_steps":60},
  {"name":"docs","task":"Clarify the example in README.md. Change only this file."},
  {"name":"integration","after":["logic","docs"],"task":"Check compatibility. Fix regressions.","checks":["pytest","diff"],"max_fix_attempts":3}
]
```

For the CLI create a snapshot via `ds-worker project -f limits.py -f test_limits.py -f README.md --brief "Module purpose and limits"`. Snapshots and results remain local in the ds-worker store. The group has no fixed limit on task count, duration or steps. If a budget is explicitly set, each task without max_steps reserves 30 steps. A failed dependency blocks its descendants. Merging independent edits works in a copy. An identical recognized symbol, ambiguous line overlap or an incompatible base may require a manual decision.

### Undoing changes

For an applied job, call `ds_rollback(id, revision)` without a target to propose a reverse patch. Inspect it with `ds_diff` and apply the new job ID and revision to undo the edit. The operation stops if a file changed locally. For an unapplied job, use `target` to restore a staged checkpoint.

## Automatic Rust checks

Example for a trusted module. The `--max-fix-attempts` parameter allows diagnostics to be sent to the external model. Make sure the code and test output contain no private data.

```bash
ds-worker run fix "Fix the cause of the test failure, keep the tests" \
  -f Cargo.toml -f src/lib.rs --effort low --checks check test fmt clippy diff \
  --max-fix-attempts 3 --wait
ds-worker logs ID
ds-worker diff ID --json
ds-worker test ID=REV --checks test fmt clippy diff
ds-worker apply ID --revision REV
```

In MCP pass `checks=["check","test","fmt","clippy","diff"]`, `max_fix_attempts=3`. By default the list is empty and the number of attempts is zero. With fixes enabled the first check runs before editing. After edits the worker repeats the check. Automatic fixes stop on an unchanged revision with an error, an exhausted budget, a block or missing dependencies. Test exit codes and counters are tied to the revision. Counters are read from the standard Rust report. Code 1 in `git diff --no-index --check` with no output means a clean diff. The CLI returns code 1 for failed requested checks.

- `files` uses the selected files. `workspace` adds separately listed `build_files` or repeated `--build-file`. The local input limit is 2048 UTF-8 files, 512 KiB each, 16 MiB total. They are available only to local checks. If such files exist, automatic diagnostic forwarding and fixes are disabled. The freshness of local inputs is checked before applying.
- `worktree` during a check creates a new in-memory Git repository with the selected files and a temporary branch. There is no history of the main project and no access to its Git directory.
- Each check has its own HOME, tmpfs, disabled network, access only to system programs, selected copies and an allowed cache. Limits are 3 GiB memory, 96 processes and threads, a two-core quota, 120 seconds and 16 KiB of output per command. For a separate `ds_test` the total time is 40 seconds. Automatic checks use the shared run timeout. A fixed command list is executed. For untrusted code use a separate VM.
- For approved public dependencies `ds-worker cache Cargo.lock` compares SHA-256 with the trusted lock file and copies local crates.io archives and index entries to `~/.local/state/ds-worker/cargo-public`. All Cargo checks have access to this separate cache. The command does not download missing packages. Check the `missing` field. Private registries and Git dependencies are not imported.
- `ds_test(revisions={ID: REV, ID2: REV2}, checks=["test"])` or `ds-worker test ID=REV ID2=REV2 --checks test` merges patches in a temporary copy and combines independent edits in one file. Conflicts and incompatible bases are rejected. Checks do not change the original. Applying each revision requires a separate Codex decision.

## Coordination and budgets

| MCP call | Behavior |
|---|---|
| `ds_wait_any(turns={ID: 1, ID2: 2}, seconds=40)` | First finished or blocked runs. An empty list means the wait ended |
| `ds_send(id, turn, message, priority="high")` | Queue of up to 12 clarifications. Delivery on the next OpenCode call within this run. If needed add `source` and `revision` of a compatible finished job. The agreed text is passed |
| `ds_logs(id, turn)` | Phases, read ranges, attempts, checks, snapshots and receipts without message text or diagnostics. CLI `ds-worker logs ID` |
| `ds_usage(ids=[ID, ID2])` | Counters by attempt, run, job and total. activity contains the sum of durations, retries and recoveries. quota_remaining=null means no reliable data. CLI `ds-worker usage ID ID2` |
| `ds_diff(id, since_revision=REV)` | Changes from the saved snapshot. Keep both revisions for later pages. CLI `ds-worker diff ID --since-revision REV --json` |
| `ds_rollback(id, revision, target)` | Restores an unapplied working copy. Then `ds_resume(fresh=true)` with the full task is needed |

The receipt `queued` means waiting, `delivered` records the start of an OpenCode step with the message, `unconfirmed` means no confirmation. If the job has already finished, check the last response and use `ds_resume` if needed. For the CLI the command `ds-worker send ID "Clarification" --turn 1 --priority high` is available.

By default, `size="unlimited"` runs in batches of 40 steps without an overall cap. Set `size` to `small`, `medium` or `large` for 30, 80 or 150 steps. Adaptive mode selects those budgets for fewer than 5 files, 5–19 files or 20+ files, respectively. An explicit `max_steps` must be at least 3. When the budget permits, the worker reserves two steps for recovery. If OpenCode exits with code 0, reason `stop` and an empty final answer, the worker can request a report once in read-only mode. It never retries patch application automatically.

`max_input_tokens`, `max_output_tokens`, `max_reasoning_tokens` and `max_tool_calls` are checked against OpenCode events. An overrun within an already executed step is possible. The monetary limit `max_cost` is rejected. Repeated read tracking records identical ranges before an edit or context reset.

Set `team_steps` on the root job to give the team a shared budget. For a child job, supply `parent`, the same `cwd` and a subset of the original parent files. The tree supports two levels of descendants. Each run reserves its full step budget. Children cannot expand file access or enable additional commands. Call `ds_stop(id, turn, tree=true)` on the root to cancel the tree and prevent new runs.

## Data and costs

The task text and selected context are processed by an external service. Check file contents before sending. The filter blocks a range of typical secret file names and symbolic links. It does not recognize all confidential data.

The initial copy, working directory, patch and run subdirectories with requests, JSONL events and reports remain in `~/.local/state/ds-worker/jobs/ID/`. There is no automatic cleanup. OpenCode also keeps archived sessions. Isolation uses bubblewrap and user systemd. The OpenCode client itself has access to the network and its data directory for current authorization and session continuation. Keys are not copied into the wrapper code.

The worker uses a fixed model and never switches to GPT automatically. Check the [Go balance setting](https://opencode.ai/docs/console/go) before running unattended jobs. If enabled, it may allow spending beyond your quota. Refer to the provider for actual charges.

## Local diagnostics

Run `ds-worker check` for a full diagnostic report or `ds-worker check --json` for automation. The suite checks the installation, sandbox, concurrent requests, MCP tools and Codex connection using a local model stub.

The following checks do not generate model responses.

```bash
cd ~/.local/share/ds-worker
python3 -m unittest discover -s tests
.venv/bin/python tests/mcp_smoke.py
.venv/bin/python tests/mcp_concurrency.py
.venv/bin/python tests/mcp_roundtrip.py
timeout 30 python3 tests/codex_connection.py
codex mcp get deepseek-worker
```

To restore MCP dependencies in the installed virtual environment, run `uv pip install --python .venv/bin/python -r requirements.txt` from `~/.local/share/ds-worker`.

## Disable the integration

1. Stop any active jobs with `ds-worker stop ID --turn TURN`.
2. If you added the example instructions, remove only the marked `deepseek-delegate` block from `~/.codex/AGENTS.md`.
3. Run `codex mcp remove deepseek-worker` and move `~/.agents/skills/deepseek-delegate` outside the skills directory.
4. Start a new Codex session. Your local job history and OpenCode credentials remain in place.
