import copy
import unittest

from compact import job


class CompactJobTest(unittest.TestCase):
    def test_done_reply_preserves_selected_fields_without_mutation(self):
        data = {
            "id": "j1",
            "turn": 2,
            "status": "done",
            "mode": "edit",
            "work": {"path": "a"},
            "messages": ["m"],
            "review_required": True,
            "answer": "x" * 5000,
            "tokens": 9,
        }
        before = copy.deepcopy(data)
        out = job(data)
        self.assertEqual(data, before)
        self.assertEqual(out["answer"], data["answer"])
        self.assertEqual(out["work"], {"path": "a"})
        self.assertEqual(out["messages"], ["m"])
        self.assertNotIn("tokens", out)

    def test_active_answer_skipped_and_failed_error_capped(self):
        active = job(
            {"status": "active", "mode": "review", "answer": "draft", "work": {}}
        )
        self.assertNotIn("answer", active)
        self.assertNotIn("work", active)
        self.assertEqual(
            job({"status": "failed", "error": "e" * 400})["error"], "e" * 300
        )

    def test_checks_summarized(self):
        out = job(
            {
                "status": "done",
                "checks": [
                    {
                        "command": "cargo test --offline",
                        "status": "passed",
                        "exit_code": 0,
                        "tests": 7,
                        "diagnostic": "noise",
                        "revision": "r",
                    },
                    {
                        "command": "git diff --stat",
                        "status": "failed",
                        "exit_code": 1,
                        "diagnostic": "noise",
                        "revision": "r",
                    },
                ],
            }
        )
        self.assertEqual(
            out["checks"],
            {
                "test": {"status": "passed", "tests": 7},
                "diff": {"status": "failed", "exit_code": 1},
            },
        )


if __name__ == "__main__":
    unittest.main()
