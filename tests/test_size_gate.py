"""Unit tests for the mechanical anti-bloat & anti-golf size gate."""
import tempfile
import unittest
from pathlib import Path

from sov_factory import size_gate


class SizeGateTests(unittest.TestCase):
    def test_passes_under_ceilings(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.py").write_text("x = 1\n" * 10, encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_a.py").write_text("x = 1\n" * 5, encoding="utf-8")
            res = size_gate.check_tree(root, max_file_lines=50, max_total_src_lines=100, max_total_test_lines=50)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["src_lines"], 10)
            self.assertEqual(res["test_lines"], 5)

    def test_fails_when_file_or_total_exceeds_ceiling(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "big.py").write_text("x = 1\n" * 60, encoding="utf-8")
            res = size_gate.check_tree(root, max_file_lines=50, max_total_src_lines=55, max_total_test_lines=50)
            self.assertFalse(res["ok"])
            joined = "\n".join(res["violations"])
            self.assertIn("file too large", joined)
            self.assertIn("total source lines", joined)

    def test_blocks_semicolon_cramming_and_enforces_own_scope_lines_and_complexity(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "golf.py").write_text("def f():\n    a = 1; b = 2\n    return a + b\n", encoding="utf-8")
            res = size_gate.check_tree(root)
            self.assertFalse(res["ok"])
            self.assertTrue(any("semicolon" in v for v in res["violations"]))

            # Nested def inside an `if` must NOT count toward outer's own-scope lines
            nested_code = (
                "def outer(cond):\n"
                "    if cond:\n"
                "        def inner():\n"
                "            x = 1\n"
                "            x += 2\n"
                "            x += 3\n"
                "            return x\n"
                "        return inner\n"
                "    return None\n"
            )
            (root / "golf.py").write_text(nested_code, encoding="utf-8")
            res_nested = size_gate.check_tree(root, max_func_lines=6)
            self.assertTrue(res_nested["ok"], res_nested)

            (root / "golf.py").write_text("def f(x):\n" + "    if x:\n        x += 1\n" * 6 + "    return x\n", encoding="utf-8")
            res_fn = size_gate.check_tree(root, max_func_lines=5, max_complexity=3)
            self.assertFalse(res_fn["ok"])
            self.assertTrue(any("function too long" in v for v in res_fn["violations"]))
            self.assertTrue(any("function too complex" in v for v in res_fn["violations"]))

    def test_handles_malformed_indentation_encoding_and_nul_bytes_without_crashing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for payload in (b"def f():\n  x = 1\n   y = 2\n", b"# -*- coding: bogus-codec -*-\nx = 1\n", b"x = 1\x00\n"):
                (root / "bad.py").write_bytes(payload)
                res = size_gate.check_tree(root)
                self.assertFalse(res["ok"])
                self.assertTrue(res["violations"])



    def test_counts_regression_and_repro_files_in_separate_bucket(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "tests").mkdir()
            (root / "tests" / "test_core.py").write_text("x = 1\n" * 10, encoding="utf-8")
            (root / "tests" / "test_core_regression.py").write_text("x = 1\n" * 20, encoding="utf-8")
            res = size_gate.check_tree(root, max_total_test_lines=15, max_total_regression_lines=25)
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["test_lines"], res["regression_lines"]), (10, 20))



    def test_blank_lines_comments_and_docstrings_are_free_and_src_cannot_escape_to_reg(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc = '"""\n' + ("doc line\n" * 15) + '"""\n'
            (root / "clean.py").write_text(doc + "# comment\n\n" * 20 + "def f():\n    " + '"""fn doc\n    line 2\n    """\n    return 1\n', encoding="utf-8")
            res = size_gate.check_tree(root, max_file_lines=10, max_total_src_lines=10)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["src_lines"], 2)

            # Production file outside tests/ named repro_*.py MUST stay in src and face semicolon/AST checks
            (root / "repro_prod.py").write_text("a = 1; b = 2\n", encoding="utf-8")
            res_esc = size_gate.check_tree(root, max_file_lines=50, max_total_src_lines=50)
            self.assertFalse(res_esc["ok"])
            self.assertEqual(res_esc["regression_lines"], 0)
            self.assertEqual(res_esc["src_lines"], 3)
            self.assertTrue(any("semicolon" in v for v in res_esc["violations"]))
            (root / "repro_prod.py").unlink()

            # Production files named test_*.py or inside pkg/tests/ MUST stay in src and face AST checks
            (root / "pkg" / "tests").mkdir(parents=True)
            (root / "pkg" / "test_payload.py").write_text("x = 1; y = 2\n", encoding="utf-8")
            (root / "pkg" / "tests" / "payload.py").write_text("p = 1; q = 2\n", encoding="utf-8")
            res_nest = size_gate.check_tree(root, max_file_lines=50, max_total_src_lines=50)
            self.assertFalse(res_nest["ok"])
            self.assertEqual(res_nest["test_lines"], 0)
            self.assertEqual(res_nest["src_lines"], 4)
            self.assertEqual(sum(1 for v in res_nest["violations"] if "semicolon" in v), 2)


if __name__ == "__main__":
    unittest.main()
