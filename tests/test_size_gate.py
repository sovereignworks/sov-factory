"""Unit tests for mechanical anti-bloat size_gate."""
import tempfile
import unittest
from pathlib import Path

from sov_factory import size_gate


class SizeGateTests(unittest.TestCase):
    def test_passes_under_ceilings(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "app.py").write_text("x = 1\n" * 50, encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_app.py").write_text("assert True\n" * 20, encoding="utf-8")
            res = size_gate.check_tree(root, max_file_lines=100, max_total_src_lines=200, max_total_test_lines=100)
            self.assertTrue(res["ok"])
            self.assertEqual(res["src_lines"], 50)
            self.assertEqual(res["test_lines"], 20)

    def test_fails_when_file_or_total_exceeds_ceiling(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "bloated.py").write_text("x = 1\n" * 120, encoding="utf-8")
            res = size_gate.check_tree(root, max_file_lines=100, max_total_src_lines=100, max_total_test_lines=100)
            self.assertFalse(res["ok"])
            joined = "\n".join(res["violations"])
            self.assertIn("bloated.py", joined)
            self.assertIn("exceeds ceiling", joined)


if __name__ == "__main__":
    unittest.main()
