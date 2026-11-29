"""Standalone tests for sov_factory.durable_flow and scrub_gate."""
from pathlib import Path
import tempfile
import unittest

from sov_factory import durable_flow, scrub_gate


class StandaloneFactoryTest(unittest.TestCase):
    def test_fenced_lease_and_crash_resume(self):
        calls = []
        boom = {"x": True}
        def s1(s):
            calls.append("s1")
            return {**s, "a": 1}
        def s2(s):
            calls.append("s2")
            if boom["x"]:
                raise RuntimeError("crash")
            return {**s, "b": s["a"] + 1}
        steps = [durable_flow.StepSpec("s1", s1), durable_flow.StepSpec("s2", s2)]
        with tempfile.TemporaryDirectory() as d:
            st = durable_flow.DurableStore(Path(d) / "f.db")
            with self.assertRaises(RuntimeError):
                st.run_workflow("r1", "wf", "res1", {"v": 0}, steps)
            boom["x"] = False
            out = st.run_workflow("r1", "wf", "res1", {"v": 0}, steps)
            self.assertEqual(out["b"], 2)
            self.assertEqual(calls, ["s1", "s2", "s2"])

    def test_scrub_gate_clean_tree(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "ok.py").write_text("x = 1\n", encoding="utf-8")
            self.assertEqual(scrub_gate.scan_tree(Path(d)), [])
