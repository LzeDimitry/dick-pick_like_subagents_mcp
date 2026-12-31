"""Regression tests for isolation, coordination, budgets and feedback."""

import json
import subprocess as sp
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_lifecycle import process

import checks
import stages
import worker as w


class Upgrade(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        saved = patch.object(w, "ROOT", self.root / "jobs")
        saved.start()
        self.addCleanup(saved.stop)
        self.src = self.root / "src"
        self.src.mkdir()
        (self.src / "a").write_text("old\n")
        (self.src / "b").write_text("local secret\n")

    def launch(self, **kwargs):
        original = sp.run

        def service(cmd, **kw):
            if cmd[0] == "systemd-run":
                return sp.CompletedProcess(cmd, 0, stderr="")
            return original(cmd, **kw)

        with patch.object(w.sp, "run", side_effect=service):
            result = w.start("task", self.src, **kwargs)
        self.key = result["id"]
        self.job = w.jobdir(self.key)
        return result

    def drive(self, side_effect):
        # Keep Git subprocesses real while replacing OpenCode only.
        original = sp.Popen

        def select(argv, *args, **kwargs):
            if argv[0] == "/usr/bin/timeout":
                return side_effect(argv, kwargs["stdin"].read().decode())
            return original(argv, *args, **kwargs)

        with patch.object(w.sp, "Popen", side_effect=select):
            w.run_job(self.key, w.load(self.job)["turn"])
        return w.result(self.key)

    def test_report_recovery_is_read_only(self):
        self.launch(files=["a"])

        def fake(argv, prompt):
            if "--read-only" in argv:
                self.assertIn("--session", argv)
                return process("recovered")
            (self.job / "work/a").write_text("new")
            return process("")

        result = self.drive(fake)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["recoveries"], 1)
        self.assertEqual(result["steps"], 2)
        self.assertEqual(result["answer"], "recovered")
        self.assertEqual(result["changed"], ["a"])
        self.assertEqual((self.src / "a").read_text(), "old\n")

    def test_empty_stop_never_falsely_succeeds(self):
        self.launch()
        result = self.drive(lambda *a: process(""))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["attempts"]), 2)

    def test_project_feedback_and_revision(self):
        self.launch(files=["a"], checks=["test"], max_fix_attempts=3)

        def fake(argv, prompt):
            if "fix this" in prompt:
                (self.job / "work/a").write_text("good")
            else:
                (self.job / "work/a").write_text("wrong")
            return process()

        def suite(base, work, names, rev, *args):
            return [
                {
                    "status": "passed" if work["a"] != b"wrong" else "project",
                    "diagnostic": "fix this",
                    "revision": rev,
                }
            ]

        with patch.object(stages, "suite", side_effect=suite):
            result = self.drive(fake)
        self.assertEqual(result["fix_attempts"], 1)
        self.assertTrue(result["passed"])
        self.assertEqual(
            result["checks"][0]["revision"], w.diff_page(self.key)["revision"]
        )
        self.assertNotIn("fix this", str(w.logs(self.key)))
        self.assertEqual(len(w.logs(self.key)["checkpoints"]), 3)

    def test_stall_and_attempt_cap(self):
        for change in (False, True):
            self.launch(files=["a"], checks=["test"], max_fix_attempts=3)

            def fake(argv, prompt, change=change):
                if change:
                    a = self.job / "work/a"
                    a.write_text(a.read_text() + "x")
                return process()

            with patch.object(stages, "suite", return_value=[{"status": "project"}]):
                result = self.drive(fake)
            self.assertFalse(result["passed"])
            self.assertEqual(len(result["attempts"]), 4 if change else 1)
            self.assertIn("blocked", result)

    def test_build_only_context(self):
        self.launch(
            files=["a"],
            build_files=["b"],
            workspace="workspace",
            checks=["check"],
            max_fix_attempts=3,
        )
        self.assertFalse((self.job / "work/b").exists())

        def fake(argv, prompt):
            self.assertNotIn("secret", prompt)
            (self.job / "work/a").write_text("change")
            return process()

        with patch.object(
            stages,
            "suite",
            return_value=[{"status": "project", "diagnostic": "secret"}],
        ):
            result = self.drive(fake)
        self.assertNotIn("secret", str(result))
        self.assertEqual(len(result["attempts"]), 1)
        (self.src / "b").write_text("changed")
        with self.assertRaisesRegex(ValueError, "build input"):
            w.apply(self.key, result["revision"])

    def test_reject_sensitive_build_files(self):
        (self.src / "link").symlink_to(self.src / "b")
        for path in (
            "link",
            ".env",
            "../a",
            ".git/config",
            ".cargo/credentials.toml",
            "trace.log",
        ):
            with self.assertRaises(ValueError):
                self.launch(workspace="workspace", build_files=[path])
        with self.assertRaises(ValueError):
            self.launch(build_files=["b"])

    def test_integration_conflicts(self):
        def edit(name, value):
            self.launch(files=[name])
            (self.job / "work" / name).write_text(value)
            return self.key, self.drive(lambda *a: process())["revision"]

        one = edit("a", "one\n")
        two = edit("b", "two\n")
        other = edit("a", "other\n")
        result = stages.integrated(dict([one, two]), ["diff"])
        self.assertTrue(result["passed"])
        self.assertEqual(result["changed"], ["a", "b"])
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            stages.integrated(dict([one, other]), ["diff"])
        with self.assertRaisesRegex(ValueError, "Stale"):
            stages.integrated({one[0]: other[1]}, ["diff"])

    def test_limits_and_read_tracking(self):
        import pipeline

        self.launch(limits={"max_input_tokens": 30, "max_tool_calls": 2}, size="large")
        j = w.load(self.job)
        self.assertEqual(j["max_steps"], 150)
        w.consume(
            j, json.dumps({"type": "step_finish", "part": {"tokens": {"input": 30}}})
        )
        self.assertEqual(pipeline.exhausted(j), "max_input_tokens")
        for tool in ["read", "read", "edit", "read"]:
            w.consume(
                j,
                json.dumps(
                    {
                        "type": "tool_use",
                        "part": {
                            "tool": tool,
                            "state": {"input": {"path": "a", "limit": 5}},
                        },
                    }
                ),
            )
        self.assertEqual(j["repeated_reads"], 1)
        with self.assertRaises(ValueError):
            self.launch(limits={"max_cost": 2})

    def test_tree_restrictions_and_cancellation(self):
        parent = self.launch(mode="review", files=["a"], team_steps=60)["id"]
        with self.assertRaisesRegex(ValueError, "read-only"):
            self.launch(parent=parent)
        with self.assertRaisesRegex(ValueError, "exceeds"):
            self.launch(parent=parent, mode="review", files=["b"])
        (self.src / "a").write_text("replacement")
        child = self.launch(parent=parent, files=["a"], mode="review")["id"]
        self.assertEqual((self.job / "work/a").read_text(), "old\n")
        with self.assertRaisesRegex(ValueError, "budget"):
            self.launch(parent=parent, mode="review")
        self.assertEqual(set(w.stop_tree(parent, 1)["stopped"]), {parent, child})
        with self.assertRaisesRegex(ValueError, "cancelled"):
            self.launch(parent=parent, mode="review")

    def test_network_home_and_worktree(self):
        (self.src / "b").unlink()
        (self.src / "Cargo.toml").write_text(
            '[package]\nname="isolation"\nversion="0.1.0"\nedition="2021"\n'
        )
        (self.src / "src").mkdir()
        (self.src / "src/lib.rs").write_text("""
#[test]
fn isolated() {
    assert_eq!(std::env::var("HOME").unwrap(), "/tmp/home");
    assert!(std::env::var("SSH_AUTH_SOCK").is_err());
    assert!(!std::path::Path::new("/home").exists());
    assert!(std::path::Path::new(".git").is_file());
    assert!(std::net::UdpSocket::bind("0.0.0.0:0").unwrap().connect("192.0.2.1:1234").is_err());
    std::fs::write("throwaway","discard").unwrap();
}
""")
        rows = checks.run(
            self.src,
            self.src,
            ["test"],
            "fixture",
            time.monotonic() + 10,
            worktree=True,
        )
        self.assertEqual(rows[0]["status"], "passed", rows)
        self.assertEqual(rows[0]["tests"]["passed"], 1)
        self.assertFalse((self.src / "throwaway").exists())
        self.assertFalse((self.src / "target").exists())

    def test_classification_and_deadline(self):
        self.assertEqual(checks.classify(101, "no matching package"), "dependencies")
        self.assertEqual(checks.classify(124, ""), "environment")
        self.assertEqual(checks.classify(101, "error[E0308]"), "project")
        self.assertEqual(
            checks.run(self.src, self.src, ["check"], "fixture", 0)[0]["status"],
            "skipped",
        )

    def test_lease_lost_mid_edit_keeps_checkpoint(self):
        self.launch(files=["a"])
        job = w.load(self.job)
        job.update(status="running", passed=True, checks=[{"status": "passed"}])
        w.store(self.job, job)
        (self.job / "work/a").write_text("partial")
        failed = w.result(self.key)
        self.assertEqual(failed["status"], "failed")
        self.assertNotIn("passed", failed)
        restored = stages.version(self.job, failed["revision"])
        self.assertEqual((restored / "a").read_text(), "partial")
        with self.assertRaises(ValueError):
            w.apply(self.key, failed["revision"])

    def test_share_needs_matching_context(self):
        self.launch(files=["a", "b"])
        source = self.drive(lambda *a: process())
        self.launch(files=["a"])
        with self.assertRaisesRegex(ValueError, "exceeds"):
            w.send(self.key, 1, "decision", source=source["id"], rev=source["revision"])
        with self.assertRaises(ValueError):
            w.send(self.key, 2, "too late")
        self.launch(files=["a", "b"])
        receipt = w.send(
            self.key, 1, "decision", source=source["id"], rev=source["revision"]
        )
        self.assertEqual(receipt["status"], "queued")
        self.assertNotIn("decision", str(w.logs(self.key)))

    def test_cache_verifies_approved_crates_only(self):
        import hashlib

        import registry

        dest = self.root / "approved"
        index = Path("index") / registry.INDEX / ".cache" / "3" / "f" / "foo"
        archive = Path("cache") / registry.INDEX / "foo-1.0.0.crate"
        for path in [index, archive]:
            (self.src / path).parent.mkdir(parents=True)
            (self.src / path).write_bytes(b"public")
        lock = self.root / "Cargo.lock"
        lock.write_text(
            '[[package]]\nname="foo"\nversion="1.0.0"\nsource="registry+https://github.com/rust-lang/crates.io-index"\nchecksum="'
            + hashlib.sha256(b"public").hexdigest()
            + '"\n'
        )
        self.assertEqual(registry.import_locked(lock, self.src, dest)["copied"], 1)
        self.assertFalse((dest / "b").exists())
        (self.src / archive).write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "Checksum"):
            registry.import_locked(lock, self.src, dest)
        self.assertEqual((dest / archive).read_bytes(), b"public")

    def test_continue_on_boundary(self):
        self.launch(files=["a"], max_steps=10)

        def generate(argv, prompt):
            if "Continue the unfinished" in prompt:
                self.assertIn("--session", argv)
                self.assertEqual((self.job / "work/a").read_text(), "saved")
                (self.job / "work/a").write_text("complete")
                return process("DONE")
            (self.job / "work/a").write_text("saved")
            return process("CONTINUE: next change")

        result = self.drive(generate)
        self.assertEqual(result["continuations"], 1)
        self.assertEqual(result["outcome"], "needs_review")
        self.assertEqual((self.job / "work/a").read_text(), "complete")

    def test_capped_no_text_uses_remaining_steps(self):
        import io

        self.launch(files=["a"], max_steps=12)

        def generate(argv, prompt):
            if "--session" in argv:
                return process("DONE")
            (self.job / "work/a").write_text("progress")
            proc = process("", end="tool-calls")
            proc.stdout = io.BytesIO(proc.stdout.read() * 6)
            return proc

        result = self.drive(generate)
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["steps"], 7)
        self.assertEqual(result["continuations"], 1)

    def test_partial_not_applicable_and_no_loop(self):
        for auto in [False, True]:
            self.launch(files=["a"], auto_continue=auto)
            (self.job / "work/a").write_text("partial")
            result = self.drive(lambda *args: process("CONTINUE"))
            self.assertEqual(result["outcome"], "partial")
            self.assertEqual(len(result["attempts"]), 2 if auto else 1)
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                w.apply(self.key, result["revision"])

    def test_empty_report_with_edits_is_reviewable(self):
        self.launch(files=["a"])
        (self.job / "work/a").write_text("partial")
        result = self.drive(lambda *args: process(""))
        self.assertEqual(result["outcome"], "partial")
        self.assertIn("+partial", w.diff(self.key))
        self.assertTrue(result["review_required"])

    def test_outcomes(self):
        for detail, label in [
            ("HTTP 429", "rate_limited"),
            ("context_length_exceeded", "context_limit"),
            ("other", "failed"),
        ]:
            self.assertEqual(w.outcome({"status": "failed", "error": detail}), label)
        self.assertEqual(w.outcome({"status": "done", "passed": False}), "test_failed")

    def test_pytest_npm_isolation(self):
        (self.src / "test_local.py").write_text(
            'import os\ndef test_home(): assert os.environ["HOME"]=="/tmp/home"'
        )
        (self.src / "package.json").write_text('{"scripts":{"test":"node --test"}}')
        (self.src / "sample.test.js").write_text(
            "require('node:test')('home',()=>require('node:assert').equal(process.env.HOME,'/tmp/home'))"
        )
        rows = checks.run(
            self.src, self.src, ["pytest", "npm"], "test", time.monotonic() + 10
        )
        for row in rows:
            self.assertEqual(row["status"], "passed", row)
            self.assertEqual(row["tests"]["passed"], 1)
        self.assertFalse((self.src / "node_modules").exists())
        self.assertFalse((self.src / ".pytest_cache").exists())

    def test_project_is_frozen_and_handoff_is_pinned(self):
        import projects

        ctx = projects.create(str(self.src), ["a"], "use the current API")["context"]
        (self.src / "a").write_text("outside changes")
        self.launch(context=ctx)
        self.assertEqual(w.snapshot(self.job / "work"), {"a": b"old\n"})
        (self.job / "work/a").write_text("upstream")
        job = self.drive(lambda *args: process("done"))
        with self.assertRaisesRegex(ValueError, "Dependency"):
            self.launch(context=ctx, upstream={job["id"]: "0" * 16})
        self.launch(context=ctx, upstream={job["id"]: job["revision"]})
        self.assertEqual((self.job / "work/a").read_text(), "upstream")
        self.assertEqual((self.job / "base/a").read_text(), "old\n")
        self.assertFalse((self.job / "work/b").exists())

    def test_reverse_patch_is_manual(self):
        import projects

        self.launch(files=["a"])
        (self.job / "work/a").write_text("after\n")
        result = self.drive(lambda *args: process())
        rev = result["revision"]
        w.apply(self.key, rev)
        undo = projects.inverse(self.key, rev)
        self.assertEqual((self.src / "a").read_text(), "after\n")
        self.assertIn("+old", w.diff(undo["id"]))
        w.apply(undo["id"], undo["revision"])
        self.assertEqual((self.src / "a").read_text(), "old\n")
        with self.assertRaisesRegex(ValueError, "conflict"):
            projects.inverse(self.key, rev)

    def test_dependencies_validate_acyclic_and_fail_closed(self):
        import scheduler

        first = {
            "name": "a",
            "task": "a",
            "after": [],
            "max_steps": 10,
            "checks": [],
            "max_fix_attempts": 0,
            "mode": "edit",
            "effort": "low",
        }
        second = {**first, "name": "b", "after": ["a"]}
        with self.assertRaisesRegex(ValueError, "Cyclic"):
            scheduler.validate([{**first, "after": ["b"]}, second], 30)
        scheduler.validate([first, second], 20)
        plan = {"tasks": [first, second]}
        state = {"tasks": {"a": {"status": "failed"}, "b": {"status": "waiting"}}}
        scheduler.advance(plan, state, 60)
        self.assertEqual(state["tasks"]["b"]["status"], "blocked")
        self.assertEqual(state["status"], "failed")

    def test_selected_preview_pinned_and_scoped(self):
        (self.src / "lib.py").write_text(
            "def left():\n    return 1\n\ndef right():\n    return 2\n"
        )
        self.launch(files=["lib.py"])
        (self.job / "work/lib.py").write_text(
            "def left():\n    return 3\n\ndef right():\n    return 4\n"
        )
        result = self.drive(lambda *args: process("done"))
        info = stages.describe(self.key)
        self.assertEqual(info["files"][0]["symbols"], ["left", "right"])
        view = stages.describe(self.key, result["revision"], "lib.py", "left")
        self.assertIn("return 3", view["preview"])
        self.assertNotIn("right", view["preview"])
        with self.assertRaisesRegex(ValueError, "Stale"):
            stages.describe(self.key, "0" * 16)

    def test_desktop_notification_only_id_and_outcome(self):
        self.launch(notify=True)
        with patch.object(w, "desktop") as notify:
            self.drive(lambda *args: process("private text"))
        notify.assert_called_once_with(self.key, "done")

    def test_merge_same_file_independent_functions(self):
        old = "def one():\n    return 1\n\ndef two():\n    return 2\n"
        (self.src / "lib.py").write_text(old)
        revisions = {}
        for a, b in [("1", "10"), ("2", "20")]:
            self.launch(files=["lib.py"])
            (self.job / "work/lib.py").write_text(old.replace(a, b))
            revisions[self.key] = self.drive(lambda *args: process())["revision"]
        with patch.object(stages, "suite", return_value=[]) as suite:
            stages.integrated(revisions, ["diff"])
        self.assertEqual(
            suite.call_args.args[1]["lib.py"],
            old.replace("1", "10").replace("2", "20").encode(),
        )
        self.assertEqual((self.src / "lib.py").read_text(), old)

    def test_conflicting_function(self):
        from merge_edits import merge

        base = b"def f():\n    n=1\n    return n\n"
        with self.assertRaisesRegex(ValueError, "Overlapping edits"):
            merge(
                "lib.py",
                base,
                base.replace(b"1", b"2"),
                base.replace(b"return n", b"return n+1"),
            )

    def test_rate_retry_preserves_progress_and_turn(self):
        import io

        import throttle

        self.launch(files=["a"])
        now = [100.0]
        attempts = []

        def generate(argv, prompt):
            self.assertEqual(argv[2], "0")
            attempts.append(now[0])
            if len(attempts) <= 5:
                proc = process()
                events = []
                if len(attempts) == 1:
                    (self.job / "work/a").write_text("saved")
                    events.append({"type": "tool_use", "part": {"tool": "edit"}})
                events.append(
                    {
                        "type": "error",
                        "error": {
                            "data": {
                                "statusCode": 429,
                                "responseHeaders": {"Retry-After": "20"},
                            }
                        },
                    }
                )
                proc.stdout = io.BytesIO(
                    b"".join(
                        json.dumps(dict(e, sessionID="session")).encode() + b"\n"
                        for e in events
                    )
                )
                return proc
            self.assertIn("--session", argv)
            self.assertIn("Continue the interrupted", prompt)
            self.assertEqual((self.job / "work/a").read_text(), "saved")
            return process("DONE")

        def advance(dt):
            now[0] += dt

        with (
            patch.object(throttle.time, "time", side_effect=lambda: now[0]),
            patch.object(throttle.time, "sleep", side_effect=advance),
            patch.object(throttle.random, "uniform", return_value=0.25),
        ):
            result = self.drive(generate)
        self.assertEqual(result["status"], "done", result)
        self.assertEqual(result["turn"], 1)
        self.assertEqual(result["rate_retries"], 5)
        self.assertEqual(w.stats([self.key])["activity"]["retries"], 5)
        self.assertEqual(attempts, [100, 120.25, 140.5, 160.75, 201, 281.25])
        self.assertNotIn("retry_at", result)
        self.assertEqual((self.src / "a").read_text(), "old\n")

    def test_shared_cooldown_cancellable(self):
        import throttle

        self.launch()
        throttle.postpone(w, 90, 1)
        throttle.postpone(w, 10, 1)
        run = self.job / "1"

        def cancel(_):
            current = w.load(self.job)
            self.assertEqual(current["phase"], "rate_limited")
            self.assertGreater(current["retry_at"], time.time() + 80)
            (run / "cancel").touch()

        with patch.object(throttle.time, "sleep", side_effect=cancel):
            result = self.drive(lambda *_: self.fail("Provider called during cooldown"))
        self.assertEqual(result["status"], "stopped")
        self.assertNotIn("retry_at", result)

    def test_more_than_twelve_tasks(self):
        import scheduler

        tasks = [
            {
                "name": "job" + str(i),
                "task": "task",
                "after": [],
                "max_steps": None,
                "checks": [],
                "max_fix_attempts": 0,
                "mode": "edit",
            }
            for i in range(20)
        ]
        scheduler.validate(tasks, None)
        tasks[0]["max_steps"] = 900
        scheduler.validate(tasks, None)

    def test_continue_more_than_three_times(self):
        self.launch(files=["a"])

        def generate(argv, prompt):
            doc = self.job / "work/a"
            doc.write_text(doc.read_text() + "x")
            return process("CONTINUE" if doc.read_text().count("x") < 6 else "done")

        result = self.drive(generate)
        self.assertEqual(result["continuations"], 5)
        self.assertEqual(result["outcome"], "needs_review")

    def test_explicit_timeout_while_waiting(self):
        import throttle

        self.launch(timeout=5)
        throttle.postpone(w, 100, 1)
        clock = [100]
        with (
            patch.object(throttle.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(
                throttle.time, "sleep", side_effect=lambda _: clock.__setitem__(0, 106)
            ),
        ):
            result = self.drive(lambda *_: self.fail("unexpected provider call"))
        self.assertEqual(result["status"], "timeout")
