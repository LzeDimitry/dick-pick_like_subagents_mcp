import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from merge_edits import merge


class MergeTests(unittest.TestCase):
    def test_fast_paths(self):
        self.assertEqual(merge("f", b"a", b"b", b"b"), b"b")
        self.assertEqual(merge("f", b"a", b"a", b"c"), b"c")
        self.assertEqual(merge("f", b"a", b"c", b"a"), b"c")
        self.assertIsNone(merge("f", b"a", None, None))
        self.assertEqual(merge("f", None, None, b"new"), b"new")

    def test_disjoint_functions_different_line_counts_crlf_no_final_newline(self):
        base = b"def a():\r\n    return 1\r\n\r\ndef b():\r\n    return 2"
        left = b"def a():\r\n    x = 0\r\n    return 1\r\n\r\ndef b():\r\n    return 2"
        right = b"def a():\r\n    return 1\r\n\r\ndef b():\r\n    return 3"
        expected = (
            b"def a():\r\n    x = 0\r\n    return 1\r\n\r\ndef b():\r\n    return 3"
        )
        self.assertEqual(merge("f", base, left, right), expected)

    def test_shared_boundary_insertions_conflict(self):
        with self.assertRaisesRegex(ValueError, "^Overlapping edits: f$"):
            merge("f", b"a\nb\n", b"a\nx\nb\n", b"a\ny\nb\n")

    def test_overlap_delete_modify_and_repeated_ambiguity(self):
        with self.assertRaisesRegex(ValueError, "^Overlapping edits: overlap$"):
            merge("overlap", b"a\nb\n", b"A\nb\n", b"X\nb\n")
        with self.assertRaisesRegex(ValueError, "^Overlapping edits: dm$"):
            merge("dm", b"a\nb\n", None, b"a\nB\n")
        with self.assertRaisesRegex(ValueError, "^Overlapping edits: rep$"):
            merge("rep", b"a\na\n", b"a\n", b"a\nx\na\n")

    def test_new_file_collision(self):
        with self.assertRaisesRegex(ValueError, "^Overlapping edits: new$"):
            merge("new", None, b"left", b"right")
        self.assertEqual(merge("new", None, b"same", b"same"), b"same")
