import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from symbols import inspect_changes

b = lambda s: s.encode()


class T(unittest.TestCase):
    def test_two_functions(self):
        a = {"m.py": b("def one():\n    return 1\n\ndef two():\n    return 2\n")}
        z = {"m.py": b("def one():\n    return 9\n\ndef two():\n    return 2\n")}
        r = inspect_changes(a, z)
        f = r["files"][0]
        self.assertEqual((f["added"], f["removed"], f["symbols"]), (1, 1, ["one"]))
        self.assertNotIn("patch", r)
        self.assertNotIn("return", repr(r))
        p = inspect_changes(a, z, symbol="one")["patch"]
        self.assertIn("@@ -1,2 +1,2 @@", p)
        self.assertIn("-    return 1", p)
        self.assertNotIn("two", p)

    def test_deleted_function(self):
        a = {"m.py": b("def keep():\n    return 1\n\ndef gone():\n    return 2\n")}
        z = {"m.py": b("def keep():\n    return 1\n")}
        r = inspect_changes(a, z, path="m.py", symbol="gone")
        f = r["files"][0]
        self.assertEqual(
            (f["added"], f["removed"], f["symbols"], f["tests_added"]),
            (0, 3, ["gone"], 0),
        )
        p = r["patch"]
        self.assertIn("@@ -4,2 +2,0 @@", p)
        self.assertIn("-def gone():", p)
        self.assertNotIn("keep", p)

    def test_added_rust_test(self):
        a = {
            "lib.rs": b(
                "impl S {\n    pub async fn run(&self) {\n        let x = 1;\n    }\n}\n"
            )
        }
        z = {
            "lib.rs": b(
                "impl S {\n    pub async fn run(&self) {\n        let x = 2;\n    }\n}\n\n#[test]\nfn parses_utf8() {\n    assert!(true);\n}\n"
            )
        }
        r = inspect_changes(a, z)
        f = r["files"][0]
        self.assertEqual(
            (r["tests_added"], f["tests_added"], f["symbols"]),
            (1, 1, ["run", "parses_utf8"]),
        )
        p = inspect_changes(a, z, symbol="parses_utf8")["patch"]
        self.assertIn("@@ -5,0 +7,4 @@", p)
        self.assertIn("+#[test]", p)
        self.assertNotIn("run", p)

    def test_filters(self):
        a = {
            "a.py": b("def a():\n    return 1\n"),
            "b.py": b("def b():\n    return 2\n"),
        }
        z = {
            "a.py": b("def a():\n    return 3\n"),
            "b.py": b("def b():\n    return 4\n"),
        }
        r = inspect_changes(a, z, path="b.py")
        self.assertEqual(len(r["files"]), 2)
        self.assertIn("b/b.py", r["patch"])
        self.assertNotIn("a/a.py", r["patch"])
        self.assertIn("@@ -1,2 +1,2 @@", r["patch"])
        for kw in ({"path": "nope.py"}, {"symbol": "missing"}):
            with self.assertRaises(ValueError):
                inspect_changes(a, z, **kw)


if __name__ == "__main__":
    unittest.main()
