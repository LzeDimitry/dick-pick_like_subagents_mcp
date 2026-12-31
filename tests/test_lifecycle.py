"""Exercise coordination, retries, stale clients and result history without network access."""

import concurrent.futures
import fcntl
import io
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import worker as w


def process(text="finished", end="stop"):
    rows = [
        ("step_start", {}),
        ("text", {"text": text}),
        ("step_finish", {"reason": end}),
    ]
    lines = [
        json.dumps({"sessionID": "session", "type": kind, "part": part}).encode()
        + b"\n"
        for kind, part in rows
    ]
    p = mock.Mock(stdout=io.BytesIO(b"".join(lines)))
    p.poll.return_value = p.wait.return_value = 0
    return p


class JobTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        root = mock.patch.object(w, "ROOT", self.project / "jobs")
        root.start()
        self.addCleanup(root.stop)

    def launch(self, **kw):
        with mock.patch.object(
            w.sp, "run", return_value=subprocess.CompletedProcess([], 0, stderr="")
        ):
            job = w.start(kw.pop("task", "test"), self.project, **kw)
        self.id = job["id"]
        self.folder = w.jobdir(self.id)
        return job

    def run_fake(self, text="finished", turn=1, end="stop"):
        with (
            mock.patch("worker.sp.Popen", return_value=process(text, end)),
            mock.patch.object(w, "patch", return_value=([], b"")),
        ):
            w.run_job(self.id, turn)
        return w.wait(self.id, 0)

    def test_concurrent_retry_same_id(self):
        with mock.patch.object(
            w.sp, "run", return_value=subprocess.CompletedProcess([], 0, stderr="")
        ) as runner:
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                jobs = list(
                    pool.map(
                        lambda _: w.start("one", self.project, request_id="attempt-1"),
                        range(6),
                    )
                )
            self.assertEqual(len({j["id"] for j in jobs}), 1)
            self.assertEqual(runner.call_count, 1)
            with self.assertRaisesRegex(ValueError, "different"):
                w.start("two", self.project, request_id="attempt-1")

    def test_no_fixed_parallel_job_limit(self):
        def attempt(_):
            try:
                return w.start("job", self.project)["id"]
            except ValueError:
                return None

        with (
            mock.patch.object(
                w.sp, "run", return_value=subprocess.CompletedProcess([], 0, stderr="")
            ),
            concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool,
        ):
            ids = list(pool.map(attempt, range(7)))
        self.assertEqual(sum(bool(key) for key in ids), 7)
        self.assertEqual(len(w.status(active_only=True)), 7)

    def test_repeated_stop_and_fresh_retry(self):
        self.launch(mode="review")
        for _ in range(2):
            self.assertEqual(w.stop(self.id, 1)["status"], "stopped")
        with self.assertRaises(ValueError):
            self.launch(resume=self.id)
        second = self.launch(resume=self.id, expected_turn=1, fresh=True)
        self.assertEqual(second["mode"], "review")
        self.assertNotIn("session", second)
        with self.assertRaisesRegex(ValueError, "newer"):
            w.stop(self.id, 1)
        self.assertEqual(w.wait(self.id, 0, 1)["status"], "stopped")
        self.assertEqual(w.wait(self.id, 0, 2)["status"], "starting")
        w.run_job(self.id, 1)
        self.assertEqual(w.load(self.folder)["turn"], 2)

    def test_paged_answers_survive_resume(self):
        self.launch()
        text = "🟢ж\r\n" * 1600 + "END"
        first = self.run_fake(text)
        self.assertTrue(first["answer_truncated"])
        nxt = self.launch(resume=self.id, expected_turn=1)
        self.assertEqual(nxt["session"], "session")
        old = w.wait(self.id, 0, 1)
        self.assertTrue(old["historical"])
        self.assertNotIn("work", old)
        acc = old["answer"]
        while old["next_offset"] is not None:
            old = w.result(self.id, 1, old["next_offset"])
            acc += old["answer"]
        self.assertEqual(acc, text)
        self.assertEqual(w.result(self.id, 1, full=True)["answer"], text)
        with self.assertRaises(ValueError):
            w.result(self.id, 1, len(text) + 1)
        self.run_fake("new", 2)
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.launch(resume=self.id, expected_turn=1)

    def test_answers_require_turn_on_subsequent_pages(self):
        self.launch()
        first = self.run_fake("A" * 3400)
        self.launch(resume=self.id)
        self.run_fake("B" * 3400, 2)
        with self.assertRaisesRegex(ValueError, "turn"):
            w.result(self.id, offset=first["next_offset"])
        self.assertEqual(
            w.result(self.id, 1, first["next_offset"])["answer"], "A" * 400
        )

    def test_review_retry_keeps_constraints(self):
        self.launch(mode="review", effort="low")
        self.run_fake()
        continued = self.launch(resume=self.id)
        self.assertEqual(continued["mode"], "review")
        self.assertEqual(continued["effort"], "low")
        with (
            mock.patch("worker.sp.Popen", return_value=process()) as proc,
            mock.patch.object(w, "patch", return_value=(["bogus"], b"patch")),
        ):
            w.run_job(self.id, 2)
        self.assertEqual(w.result(self.id)["status"], "failed")
        argv = proc.call_args.args[0]
        self.assertIn("--read-only", argv)
        self.assertIn("codex-review", argv)
        self.assertIn(w.MODEL + "#low", argv)

    def test_staging_failure_does_not_reserve_request_id(self):
        with self.assertRaises(ValueError):
            self.launch(files=["missing.txt"], request_id="sample")
        self.assertEqual(w.status(), [])
        self.launch(request_id="sample")
        self.assertEqual(len(w.status()), 1)

    def test_no_success_with_interrupted_step(self):
        self.launch()
        self.assertEqual(self.run_fake(end="tool-calls")["status"], "failed")

    def test_expired_lease_and_healthy_worker(self):
        self.launch()
        job = w.load(self.folder)
        job["status"] = "running"
        w.store(self.folder, job)
        with (self.folder / "1/lease").open("a") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            self.assertEqual(w.result(self.id)["status"], "running")
        self.assertEqual(w.result(self.id)["status"], "failed")
        self.assertEqual(w.status(active_only=True), [])
        self.assertTrue((self.folder / "1/result.json").exists())

    def test_stop_during_commit_preserves_answer(self):
        self.launch()
        entered = threading.Event()
        release = threading.Event()

        def slow_patch(_):
            entered.set()
            assert release.wait(3)
            return [], b""

        with (
            mock.patch.object(w, "patch", side_effect=slow_patch),
            mock.patch.object(w.sp, "Popen", return_value=process()),
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        ):
            done = pool.submit(w.run_job, self.id, 1)
            self.assertTrue(entered.wait(3))
            original = w.wait

            def wait_after_stop(*args):
                release.set()
                return original(*args)

            with mock.patch.object(w, "wait", side_effect=wait_after_stop):
                outcome = w.stop(self.id, 1)
            done.result()
        self.assertEqual(outcome["status"], "done")
        self.assertEqual(outcome["answer"], "finished")

    def test_bad_record_does_not_break_status(self):
        self.launch()
        broken = w.ROOT / "badbad0000"
        broken.mkdir()
        (broken / "job.json").write_text("{")
        self.assertEqual([j["status"] for j in w.status()], ["starting", "failed"])

    def test_failed_launch_reports_id_and_keeps_history(self):
        with (
            mock.patch.object(w.sp, "run", side_effect=OSError("service unavailable")),
            self.assertRaisesRegex(RuntimeError, "Could not launch"),
        ):
            w.start("one", self.project)
        first = w.status()[0]
        self.assertEqual(first["status"], "failed")
        self.launch(resume=first["id"], fresh=True)
        self.assertEqual(w.result(self.id, 1)["status"], "failed")

    def test_readonly_refuses_apply(self):
        self.launch(mode="review")
        self.run_fake()
        with self.assertRaisesRegex(ValueError, "read-only"):
            w.apply(self.id)

    def test_revision_pages_and_rejection(self):
        self.launch()
        path = self.folder / "work/novel"
        path.write_text("ї" * 13000)

        def publish():
            changed, data = w.patch(self.folder)
            (self.folder / "changes.diff").write_bytes(data)
            w.finish(self.folder, w.load(self.folder), "done", changed=changed)

        publish()
        first = w.diff_page(self.id)
        rev = first["revision"]
        second = w.diff_page(self.id, first["next_offset"], rev)
        self.assertIsNone(second["next_offset"])
        self.assertEqual(first["patch"] + second["patch"], w.diff(self.id))
        path.write_text("new version")
        publish()
        with self.assertRaisesRegex(ValueError, "Diff changed"):
            w.diff_page(self.id, first["next_offset"], rev)
        with self.assertRaisesRegex(ValueError, "Stale"):
            w.apply(self.id, rev)
        self.assertFalse((self.project / "novel").exists())
        w.apply(self.id, w.diff_page(self.id)["revision"])
        self.assertEqual((self.project / "novel").read_text(), "new version")
