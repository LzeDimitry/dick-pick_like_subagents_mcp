"""Local tests, no model calls."""

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import worker as w


class TestWorker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        change = patch.object(w, "ROOT", self.root / "jobs")
        change.start()
        self.addCleanup(change.stop)
        self.source = self.root / "project"
        self.source.mkdir()
        self.original = self.source / "a file.txt"
        self.original.write_text("untouched\n")
        self.original.chmod(0o640)
        self.key = "a121212121"
        self.job = w.ROOT / self.key
        self.job.mkdir(parents=True)
        self.work = self.job / "work"

    def simulate(self):
        changed, data = w.patch(self.job)
        (self.job / "changes.diff").write_bytes(data)
        w.store(
            self.job,
            {
                "id": self.key,
                "start": time.time(),
                "cwd": str(self.source),
                "status": "done",
                "changed": changed,
            },
        )

    def edit(self):
        w.stage(self.job, self.source, [self.original.name])
        (self.work / self.original.name).write_text("edited\n")
        self.simulate()

    def test_conflict(self):
        self.edit()
        self.original.write_text("local edit")
        with self.assertRaisesRegex(ValueError, "conflict"):
            w.apply(self.key)
        self.assertEqual(self.original.read_text(), "local edit")

    def test_staging_changed(self):
        self.edit()
        (self.work / "new").write_text("unreviewed")
        with self.assertRaises(ValueError):
            w.apply(self.key)
        self.assertEqual(self.original.read_text(), "untouched\n")

    def test_symlink_in_project(self):
        self.edit()
        self.original.unlink()
        self.original.symlink_to(self.root / "outside")
        with self.assertRaisesRegex(ValueError, "Symlinks"):
            w.apply(self.key)

    def test_reject_files(self):
        for file in (
            "../file",
            "/etc/passwd",
            "foo/.env.test",
            ".git/config",
            ".ssh/id_rsa",
            "api.pem",
            "x/../a",
            "",
        ):
            with self.subTest(file=file), self.assertRaises(ValueError):
                w.safe_file(self.source, file)

    def test_symlink_in_stage(self):
        self.edit()
        (self.work / "link").symlink_to(self.original)
        with self.assertRaisesRegex(ValueError, "Symlinks"):
            w.patch(self.job)

    def test_apply(self):
        self.edit()
        self.assertIn("+edited", w.diff(self.key))
        w.apply(self.key)
        self.assertEqual(self.original.read_text(), "edited\n")
        self.assertEqual(self.original.stat().st_mode & 0o777, 0o640)
        with self.assertRaises(ValueError):
            w.apply(self.key)

    def test_apply_subdirectory(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.edit()
        w.apply(self.key)
        self.assertEqual(self.original.read_text(), "edited\n")

    def test_add_and_remove(self):
        w.stage(self.job, self.source, [self.original.name])
        (self.work / self.original.name).unlink()
        (self.work / "pkg").mkdir()
        (self.work / "pkg" / "дані.txt").write_text("привіт")
        self.simulate()
        w.apply(self.key)
        self.assertFalse(self.original.exists())
        self.assertEqual((self.source / "pkg" / "дані.txt").read_text(), "привіт")

    def test_omitted_file_not_overwritten(self):
        w.stage(self.job, self.source, [])
        (self.work / self.original.name).write_text("edited")
        self.simulate()
        with self.assertRaisesRegex(ValueError, "conflict"):
            w.apply(self.key)

    def test_unlimited_defaults(self):
        with patch.object(
            w.sp, "run", return_value=subprocess.CompletedProcess([], 0, stderr="")
        ) as service:
            job = w.start("foo", self.source)
        self.assertEqual(job["max_steps"], 0)
        self.assertEqual(w.load(w.jobdir(job["id"]))["timeout"], 0)
        self.assertIn("RuntimeMaxSec=infinity", service.call_args.args[0])

    def test_stop_timeout_and_errors(self):
        w.stage(self.job, self.source, [])
        t = self.job / "1"
        t.mkdir()
        (t / "task.txt").write_text("test")
        for code in [124, 1, 0]:
            w.store(
                self.job,
                {"id": self.key, "turn": 1, "status": "starting", "timeout": 5},
            )
            with patch("worker.sp.Popen") as proc:
                proc.return_value.stdout = []
                proc.return_value.wait.return_value = code
                w.run_job(self.key, 1)
                self.assertEqual(
                    w.load(self.job)["status"], "timeout" if code == 124 else "failed"
                )

    def test_events(self):
        j = {"tools": 0}
        for item in (
            {"type": "tool_use", "part": {"tool": "read"}},
            {"type": "text", "part": {"text": "yes"}},
            {
                "type": "step_finish",
                "part": {
                    "tokens": {"input": 12, "cache": {"read": 8}},
                    "reason": "stop",
                },
            },
        ):
            w.consume(j, json.dumps(dict(item, sessionID="a")))
        self.assertEqual(j["answer"], "yes")
        self.assertEqual(j["tokens"]["cache_read"], 8)
        self.assertEqual(j["tools"], 1)
        with self.assertRaises(ValueError):
            w.consume(j, '{"sessionID":"b"}')
        with self.assertRaises(RuntimeError):
            w.consume(j, '{"type":"error","error":"quota"}')


if __name__ == "__main__":
    unittest.main()
