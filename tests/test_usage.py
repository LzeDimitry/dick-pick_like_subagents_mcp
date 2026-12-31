import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import usage


class AggregateTests(unittest.TestCase):
    def test_records_across_jobs_and_turns(self):
        records = [
            {
                "id": "b",
                "turn": 1,
                "status": "ok",
                "attempts": 2,
                "tokens": {
                    "input": 10,
                    "output": 5,
                    "reasoning": 3,
                    "cache_read": 2,
                    "cache_write": 1,
                    "unknown": 99,
                },
                "steps": 4,
                "tools": 2,
                "extra": "ignored",
            },
            {
                "id": "a",
                "turn": 2,
                "status": "retry",
                "tokens": {"input": 1, "output": 2},
                "steps": 1,
                "tools": 0,
                "repeated_reads": 3,
            },
            {"id": "b", "turn": 2, "status": "ok"},
        ]
        result = usage.aggregate(records)
        self.assertEqual(
            result["totals"],
            {
                "input": 11,
                "output": 7,
                "reasoning": 3,
                "cache_read": 2,
                "cache_write": 1,
                "steps": 5,
                "tools": 2,
                "repeated_reads": 3,
            },
        )
        self.assertEqual(
            result["jobs"]["b"],
            {
                "input": 10,
                "output": 5,
                "reasoning": 3,
                "cache_read": 2,
                "cache_write": 1,
                "steps": 4,
                "tools": 2,
                "repeated_reads": 0,
            },
        )
        self.assertEqual(result["jobs"]["a"]["input"], 1)
        turns = result["turns"]
        self.assertEqual(
            [(t["id"], t["turn"]) for t in turns], [("a", 2), ("b", 1), ("b", 2)]
        )
        self.assertEqual(turns[0]["attempts"], [])
        self.assertEqual(turns[1]["attempts"], 2)
        self.assertEqual(turns[2]["status"], "ok")
        self.assertEqual(turns[2]["input"], 0)
        self.assertEqual(turns[2]["repeated_reads"], 0)

    def test_activity_and_legacy_records(self):
        records = [
            {
                "id": "a",
                "turn": 1,
                "status": "ok",
                "start": 10,
                "end": 12.345,
                "fix_attempts": 1,
                "recoveries": 2,
                "continuations": 1,
            },
            {"id": "a", "turn": 2, "status": "active", "start": 20, "attempts": 3},
            {"id": "b", "turn": 1, "status": "ok", "attempts": 2},
        ]
        result = usage.aggregate(records, now=25.555)
        activity = result["activity"]
        self.assertEqual(activity["seconds"], 7.9)
        self.assertEqual(activity["retries"], 4)
        self.assertEqual(activity["resumes"], 1)
        self.assertIsNone(activity["quota_remaining"])
        self.assertEqual(
            activity["per_job"]["a"], {"seconds": 7.9, "retries": 4, "resumes": 1}
        )
        self.assertEqual(
            activity["per_job"]["b"], {"seconds": 0, "retries": 0, "resumes": 0}
        )
        self.assertEqual(result["turns"][0]["seconds"], 2.35)
        self.assertEqual(result["turns"][0]["retries"], 4)
        self.assertEqual(result["turns"][1]["seconds"], 5.55)
        self.assertEqual(result["turns"][2]["attempts"], 2)
        self.assertEqual(result["turns"][2]["retries"], 0)

    def test_no_records(self):
        self.assertEqual(
            usage.aggregate([]),
            {
                "totals": {f: 0 for f in usage.FIELDS},
                "jobs": {},
                "turns": [],
                "activity": {
                    "seconds": 0,
                    "retries": 0,
                    "resumes": 0,
                    "quota_remaining": None,
                    "per_job": {},
                },
            },
        )


if __name__ == "__main__":
    unittest.main()
