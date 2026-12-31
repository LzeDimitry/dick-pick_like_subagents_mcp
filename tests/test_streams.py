"""Tests for streaming event consumption in worker.consume."""

import json
import unittest

import worker as w


class TestConsumeStreams(unittest.TestCase):
    def setUp(self):
        self.job = {"tools": 0}

    def send(self, kind, part=None):
        event = {"type": kind, "sessionID": "session-1"}
        if part is not None:
            event["part"] = part
        w.consume(self.job, json.dumps(event))

    def test_multi_event_token_totals_and_separate_cache_reads(self):
        self.send(
            "step_finish",
            {
                "reason": "tool-calls",
                "tokens": {
                    "input": 100,
                    "output": 20,
                    "reasoning": 3,
                    "cache": {"read": 40, "write": 5},
                },
            },
        )
        self.send(
            "step_finish",
            {
                "reason": "stop",
                "tokens": {
                    "input": 50,
                    "output": 10,
                    "reasoning": 2,
                    "cache": {"read": 7, "write": 1},
                },
            },
        )
        tokens = self.job["tokens"]
        self.assertEqual(tokens["input"], 150)
        self.assertEqual(tokens["output"], 30)
        self.assertEqual(tokens["reasoning"], 5)
        self.assertEqual(tokens["cache_read"], 47)
        self.assertEqual(self.job["reason"], "stop")

    def test_same_final_step_text_chunks_concatenate(self):
        self.send("step_start", {})
        self.send("text", {"text": "alpha "})
        self.send("text", {"text": "beta "})
        self.send("text", {"text": "gamma"})
        self.send("step_finish", {"reason": "stop", "tokens": {}})
        self.assertEqual(self.job["answer"], "alpha beta gamma")
        self.assertFalse(self.job.get("answer_truncated"))

    def test_step_start_discards_intermediate_step_text(self):
        self.send("step_start", {})
        self.send("text", {"text": "Let me inspect the files first."})
        self.send(
            "step_finish",
            {"reason": "tool-calls", "tokens": {"input": 5, "output": 2}},
        )
        self.send(
            "tool_use",
            {"tool": "read", "state": {"status": "completed"}},
        )
        self.send("step_start", {})
        self.assertEqual(self.job.get("answer", ""), "")
        self.send("text", {"text": "The answer "})
        self.send("text", {"text": "is 42."})
        self.send("step_finish", {"reason": "stop", "tokens": {}})
        self.assertEqual(self.job["answer"], "The answer is 42.")
        self.assertNotIn("inspect", self.job["answer"])

    def test_tool_errors_counted_separately(self):
        self.send(
            "tool_use",
            {"tool": "bash", "state": {"status": "completed"}},
        )
        self.send(
            "tool_use",
            {"tool": "read", "state": {"status": "error", "error": "no such file"}},
        )
        self.send(
            "tool_use",
            {"tool": "grep", "state": {"status": "error", "error": "denied"}},
        )
        self.assertEqual(self.job["tools"], 3)
        self.assertEqual(self.job["tool_errors"], 2)
        self.assertEqual(self.job["last_tool"], "grep")

    def test_long_final_answer_truncation_is_flagged(self):
        long_text = "x" * 3500 + "TAIL"
        self.send("step_start", {})
        self.send("text", {"text": long_text[:2000]})
        self.send("text", {"text": long_text[2000:]})
        self.send("step_finish", {"reason": "stop", "tokens": {}})
        self.assertEqual(self.job["answer"], long_text[:3000])
        self.assertEqual(len(self.job["answer"]), 3000)
        self.assertTrue(self.job.get("answer_truncated"))

    def test_exact_display_limit_answer_is_not_flagged(self):
        exact = "y" * 3000
        self.send("step_start", {})
        self.send("text", {"text": exact})
        self.send("step_finish", {"reason": "stop", "tokens": {}})
        self.assertEqual(self.job["answer"], exact)
        self.assertFalse(self.job.get("answer_truncated"))


if __name__ == "__main__":
    unittest.main()
