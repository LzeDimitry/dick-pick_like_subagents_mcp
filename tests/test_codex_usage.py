import json
import unittest

from codex_usage import turns


def event(kind, **extra):
    return json.dumps(
        {"type": "event_msg", "payload": {"type": kind, "turn_id": "t", **extra}}
    )


def counts(n):
    return event(
        "token_count",
        info={
            "total_token_usage": {
                "input_tokens": n * 10,
                "cached_input_tokens": n * 7,
                "output_tokens": n * 4,
                "reasoning_output_tokens": n,
                "total_tokens": n * 14,
            }
        },
    )


class CodexUsage(unittest.TestCase):
    def test_only_completed_deltas_no_double_counting(self):
        rows = turns(
            [
                counts(4),
                event("task_started"),
                counts(5),
                counts(6),
                event("task_complete", last_agent_message="private"),
                event("task_started"),
                counts(12),
            ],
            1,
        )
        self.assertEqual(rows[0]["uncached_input_tokens"], 6)
        self.assertEqual(rows[0]["total_tokens"], 28)
        self.assertEqual(rows[0]["output_tokens"], 8)
        self.assertNotIn("private", str(rows))

    def test_ignore_counter_resets_and_truncated_events(self):
        self.assertEqual(
            turns(
                [
                    counts(4),
                    event("task_started"),
                    counts(2),
                    event("task_complete"),
                    '{"event_msg"',
                ],
                10,
            ),
            [],
        )
