"""Locked acceptance tests for p6a-sprint-chain."""
import dataclasses
import json
import os
import tempfile
import unittest
import warnings
from unittest.mock import patch

from sov_factory import durable_flow
from sov_factory.sprint_chain import (
    SprintHealthGate, SprintPlan, evaluate_sprint_health, run_sprint_chain,
)


class SimulatedCrash(BaseException):
    pass


class SprintChainLockedTests(unittest.TestCase):
    S1_STEPS = [
        "sprint:s1:story:a", "sprint:s1:story:b", "sprint:s1:health",
        "sprint:s2:story:c", "sprint:s2:health",
    ]

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db_path = os.path.join(folder.name, "chain.sqlite3")
        self.store = self.open_store()
        self.plans = [
            SprintPlan("s1", "First", ("a", "b")),
            SprintPlan("s2", "Second", ("c",)),
        ]
        self.calls = []
        self.health_calls = []
        self.clean = dict(
            critical_alerts=0, ratchet_regressed=False, unverified_rollback=False,
        )

    def open_store(self):
        store = durable_flow.DurableStore(self.db_path)
        close = getattr(store, "close", None)
        if callable(close):
            self.addCleanup(close)
        return store

    def story(self, sprint_id, story_id):
        self.calls.append((sprint_id, story_id))
        return {"status": "completed"}

    def health(self, sprint_id, result):
        self.health_calls.append((sprint_id, result.copy()))
        return self.clean.copy()

    def run_chain(self, story=None, health=None, gate=None, plans=None, chain_id="locked-chain"):
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            return run_sprint_chain(
                self.store, chain_id, plans if plans is not None else self.plans,
                story or self.story, health or self.health,
                gate or SprintHealthGate(),
            )

    def assert_blocked(self, result):
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["halted_after_sprint"], "s1")
        self.assertEqual(result["skipped_sprints"], ["s2"])
        self.assertTrue(result["blockers"])
        self.assertEqual(self.calls, [("s1", "a"), ("s1", "b")])
        self.assertEqual([s for s, _ in self.health_calls], ["s1"])

    def test_frozen_models_and_defaults(self):
        plan, gate = self.plans[0], SprintHealthGate()
        self.assertEqual((plan.sprint_id, plan.title, plan.story_ids), ("s1", "First", ("a", "b")))
        self.assertEqual(dataclasses.asdict(gate), dict(
            max_failed_stories=0, max_critical_alerts=0,
            allow_ratchet_regression=False, allow_unverified_rollback=False))
        for obj, field, value in [(plan, "title", "x"), (gate, "max_failed_stories", 7)]:
            with self.assertRaises(dataclasses.FrozenInstanceError):
                setattr(obj, field, value)

    def test_happy_chain_uses_real_workflow_api(self):
        with patch.object(self.store, "run_workflow", wraps=self.store.run_workflow) as workflow:
            result = self.run_chain()
        kw = workflow.call_args.kwargs
        self.assertEqual([s.name for s in kw["steps"]], self.S1_STEPS)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["completed_sprints"], ["s1", "s2"])
        self.assertNotIn("_op_key", json.dumps(result, allow_nan=False))
        self.assertEqual(self.calls, [("s1", "a"), ("s1", "b"), ("s2", "c")])
        halted = dict(result, status="halted", _op_key="injected")
        before = (list(self.calls), list(self.health_calls))
        step = next(s for s in kw["steps"] if s.name == "sprint:s2:story:c")
        self.assertEqual(step.fn(halted)["status"], "halted")
        self.assertEqual((self.calls, self.health_calls), before)

    def test_each_breaker_prevents_second_sprint(self):
        for reason in ("failed", "exception", "critical_alerts",
                       "ratchet_regressed", "unverified_rollback"):
            with self.subTest(reason=reason):
                self.calls.clear()
                self.health_calls.clear()
                self.store = self.open_store()

                def story(sprint_id, story_id, reason=reason):
                    self.story(sprint_id, story_id)
                    if story_id == "a" and reason == "exception":
                        raise ValueError("story failure")
                    return {"status": "failed" if reason == "failed" else "completed"}

                def health(sprint_id, result, reason=reason):
                    snapshot = self.health(sprint_id, result)
                    if reason == "critical_alerts":
                        snapshot[reason] = 1
                    elif reason in ("ratchet_regressed", "unverified_rollback"):
                        snapshot[reason] = True
                    return snapshot

                result = run_sprint_chain(self.store, reason, self.plans, story, health)
                self.assert_blocked(result)

    def test_missing_fields_fail_closed_even_with_permissive_gate(self):
        gate = SprintHealthGate(99, 99, True, True)
        for missing in ("failed_stories", *self.clean):
            result, snapshot = {"failed_stories": 0}, self.clean.copy()
            del (result if missing == "failed_stories" else snapshot)[missing]
            ok, blockers = evaluate_sprint_health(result, snapshot, gate)
            self.assertFalse(ok, missing)
            self.assertTrue(blockers, missing)

    def test_gate_boundaries_and_explicit_allowances(self):
        gate = SprintHealthGate(2, 3, True, True)
        snap = dict(critical_alerts=3, ratchet_regressed=True, unverified_rollback=True)
        self.assertEqual(evaluate_sprint_health({"failed_stories": 2}, snap, gate), (True, []))
        for failed, alerts in ((3, 3), (2, 4)):
            ok, blockers = evaluate_sprint_health(
                {"failed_stories": failed}, dict(snap, critical_alerts=alerts), gate)
            self.assertFalse(ok)
            self.assertTrue(blockers)

    def test_strict_health_values_fail_closed(self):
        gate = SprintHealthGate(99, 99, True, True)
        snap = self.clean.copy()
        for value in (float("nan"), -1, True, None):
            ok, _ = evaluate_sprint_health({"failed_stories": value}, snap, gate)
            self.assertFalse(ok)
        for field, value in (("ratchet_regressed", "yes"), ("unverified_rollback", 0)):
            ok, _ = evaluate_sprint_health({"failed_stories": 0}, dict(snap, **{field: value}), gate)
            self.assertFalse(ok)
        ok, _ = evaluate_sprint_health(42, snap, gate)
        self.assertFalse(ok)

    def test_malformed_gate_rejected_and_fail_closed(self):
        s_ok, snap = {"failed_stories": 0}, self.clean.copy()
        for bad in (float("nan"), None, "false", -1, True):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    SprintHealthGate(max_failed_stories=bad)
        gate = SprintHealthGate()
        object.__setattr__(gate, "max_failed_stories", -1)
        with self.assertRaises(ValueError):
            self.run_chain(gate=gate, chain_id="bad-gate")
        self.assertFalse(self.calls)
        self.assertFalse(evaluate_sprint_health(s_ok, snap, gate)[0])
        self.assertFalse(evaluate_sprint_health(s_ok, snap, object())[0])

    def test_empty_chain_completed(self):
        result = self.run_chain(plans=[], chain_id="empty-chain")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.calls, [])

    def test_health_fn_runtime_error_halts(self):
        def boom(sprint_id, result):
            self.health_calls.append((sprint_id, result.copy()))
            raise RuntimeError("probe failed")
        result = self.run_chain(health=boom, chain_id="health-error")
        self.assert_blocked(result)
        self.assertIn("health_fn raised", result["blockers"])

    def test_crash_after_story_a_resumes_without_replaying_a(self):
        n_b = 0
        plans = [SprintPlan("s1", "First", ("a", "b"))]

        def story(sid, stid):
            self.calls.append((sid, stid))
            nonlocal n_b
            if stid == "b":
                n_b += 1
                if n_b == 1:
                    raise SimulatedCrash("during b")
            return {"status": "completed"}

        with self.assertRaises(SimulatedCrash):
            self.run_chain(story=story, plans=plans, chain_id="mid-crash")
        self.store = self.open_store()
        self.run_chain(story=story, plans=plans, chain_id="mid-crash")
        self.assertEqual(self.calls.count(("s1", "a")), 1)
        self.assertEqual(self.calls.count(("s1", "b")), 2)
        self.assertEqual(len(self.health_calls), 1)

    def test_crash_during_health_does_not_repeat_stories(self):
        n_h = 0
        plans = [SprintPlan("s1", "First", ("a", "b"))]

        def health(sid, result):
            self.health_calls.append((sid, result.copy()))
            nonlocal n_h
            n_h += 1
            if n_h == 1:
                raise SimulatedCrash("health")
            return self.clean.copy()

        with self.assertRaises(SimulatedCrash):
            self.run_chain(health=health, plans=plans, chain_id="health-crash")
        self.store = self.open_store()
        self.run_chain(health=health, plans=plans, chain_id="health-crash")
        self.assertEqual(self.calls, [("s1", "a"), ("s1", "b")])
        self.assertEqual(len(self.health_calls), 2)

    def test_stable_op_key_on_story_retry(self):
        keys = []
        plans = [SprintPlan("s1", "First", ("a", "b"))]

        def story(sprint_id, story_id, op_key=None):
            self.calls.append((sprint_id, story_id))
            if story_id == "b":
                keys.append(op_key)
                if len(keys) == 1:
                    raise SimulatedCrash("retry b")
            return {"status": "completed"}

        with self.assertRaises(SimulatedCrash):
            self.run_chain(story=story, plans=plans, chain_id="op-key")
        self.store = self.open_store()
        self.run_chain(story=story, plans=plans, chain_id="op-key")
        self.assertEqual(len(keys), 2)
        self.assertIsNotNone(keys[0])
        self.assertEqual(keys[0], keys[1])

    def test_durable_crash_resume_does_not_repeat_first_sprint(self):
        def crash(sprint_id, story_id):
            if sprint_id == "s2":
                raise SimulatedCrash("process interruption")
            return self.story(sprint_id, story_id)

        with self.assertRaises(SimulatedCrash):
            self.run_chain(story=crash)
        self.store = self.open_store()
        result = self.run_chain()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.calls.count(("s1", "a")), 1)
        self.assertEqual(self.calls.count(("s1", "b")), 1)



    def test_health_callback_mutation_cannot_erase_story_failures(self):
        def failing_story(sprint_id, story_id):
            self.calls.append((sprint_id, story_id))
            return {"status": "failed" if story_id == "a" else "completed"}

        def mutating_health(sprint_id, result):
            self.health_calls.append((sprint_id, dict(result)))
            result["failed_stories"] = 0
            return self.clean.copy()

        result = self.run_chain(story=failing_story, health=mutating_health, chain_id="mutate-health")
        self.assert_blocked(result)
        self.assertEqual(result["sprint_results"][0]["failed_stories"], 1)

    def test_op_key_ignores_positional_only_and_var_positional(self):
        def pos_only_story(sprint_id, story_id, op_key=None, /):
            self.assertIsNone(op_key)
            return self.story(sprint_id, story_id)

        def var_pos_health(sprint_id, result, *op_key):
            self.assertEqual(op_key, ())
            return self.health(sprint_id, result)

        result = self.run_chain(story=pos_only_story, health=var_pos_health, chain_id="sig-compat")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.calls, [("s1", "a"), ("s1", "b"), ("s2", "c")])

if __name__ == "__main__":
    unittest.main()
