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


class DurableFlowRedTeamRegressionTests(unittest.TestCase):
    def test_unserializable_initial_state_does_not_leak_lease(self):
        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "wf.db")
            steps = [durable_flow.StepSpec("s1", lambda s: s)]
            with self.assertRaises(TypeError):
                store.run_workflow("r-bad", "wf", "res-leak", {"bad": {1, 2}}, steps)
            holder, gen = store.acquire_lease("res-leak", ttl_s=60)
            store.release_lease("res-leak", holder, gen)

    def test_run_mismatch_resume_does_not_corrupt_completed_run(self):
        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "wf.db")
            steps = [durable_flow.StepSpec("s1", lambda s: {"v": 1})]
            store.run_workflow("run-1", "wf", "res-1", {"a": 1}, steps)
            before = store.get_run("run-1")
            with self.assertRaises(durable_flow.RunMismatchError):
                store.run_workflow("run-1", "wf", "res-1", {"a": 2}, steps)
            after = store.get_run("run-1")
            self.assertEqual(before["status"], "completed")
            self.assertEqual(after["status"], "completed")
            self.assertIsNone(after["error"])

    def test_approval_gate_cannot_be_bypassed_by_unapproved_completed_checkpoint(self):
        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "wf.db")
            store.run_workflow("run-appr", "wf", "res-a", {"x": 1}, [durable_flow.StepSpec("deploy", lambda s: {"deployed": True})])
            gated = [durable_flow.StepSpec("deploy", lambda s: {"deployed": True}, requires_approval=True)]
            with self.assertRaises(durable_flow.ApprovalPending) as ctx:
                store.run_workflow("run-appr", "wf", "res-a", {"x": 1}, gated)
            self.assertEqual(store.get_run("run-appr")["status"], "waiting_approval")
            store.approve("run-appr", "deploy", expected_digest=ctx.exception.digest, approved_by="reviewer")
            self.assertEqual(store.run_workflow("run-appr", "wf", "res-a", {"x": 1}, gated), {"deployed": True})

    def test_post_claim_checkpoint_drift_preserves_completed_run_and_marks_incomplete_failed(self):
        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "wf.db")
            store.run_workflow("run-c", "wf", "res-c", {"x": 1}, [
                durable_flow.StepSpec("s1", lambda s: {"y": 1}),
                durable_flow.StepSpec("s2", lambda s: {"z": s["y"]}),
            ])
            # Mutate s1 output on resume -> s2 hits checkpoint input_hash drift AFTER _claim_run
            with self.assertRaises(durable_flow.RunMismatchError):
                store.run_workflow("run-c", "wf", "res-c", {"x": 1}, [
                    durable_flow.StepSpec("s0", lambda s: {"x": 999}),
                    durable_flow.StepSpec("s2", lambda s: {"z": s["x"]}),
                ])
            # Completed run must NOT be left stuck in 'running'
            self.assertEqual(store.get_run("run-c")["status"], "completed")

            # Gated step with drifted checkpoint MUST raise RunMismatchError (not destroy checkpoint with waiting_approval)
            with self.assertRaises(durable_flow.RunMismatchError):
                store.run_workflow("run-c", "wf", "res-c", {"x": 1}, [
                    durable_flow.StepSpec("s0", lambda s: {"x": 999}),
                    durable_flow.StepSpec("s2", lambda s: {"z": s["x"]}, requires_approval=True),
                ])
            self.assertEqual(store.get_run("run-c")["status"], "completed")

            # Incomplete run hitting post-claim checkpoint drift MUST transition to failed (never stuck running)
            with self.assertRaises(RuntimeError):
                store.run_workflow("run-inc", "wf", "res-i", {"x": 1}, [
                    durable_flow.StepSpec("s1", lambda s: {"y": 1}),
                    durable_flow.StepSpec("s2", lambda s: (_ for _ in ()).throw(RuntimeError("boom"))),
                ])
            with self.assertRaises(durable_flow.RunMismatchError):
                store.run_workflow("run-inc", "wf", "res-i", {"x": 1}, [
                    durable_flow.StepSpec("s0", lambda s: {"x": 2}),
                    durable_flow.StepSpec("s1", lambda s: {"y": 1}),
                ])
            self.assertEqual(store.get_run("run-inc")["status"], "failed")
