"""Additive locked tests for story_runner 4-bucket cross-family rotation."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sov_factory import broker, durable_flow, pr_worker, story_runner


class StoryRunnerRotationTests(unittest.TestCase):
    def test_resolve_story_lanes_rotates_and_enforces_cross_family(self) -> None:
        seen_coders = set()
        seen_reviewers = set()
        for idx in range(len(broker.BUCKETS["coding"])):
            orc, code, qa = story_runner.resolve_story_lanes(rotation_index=idx, utc_hour=15)
            broker.ensure_different_family(code[0], orc[0])
            broker.ensure_different_family(code[0], qa[0])
            self.assertEqual(orc, qa)
            seen_coders.add(code[2])
            seen_reviewers.add(qa[2])
        self.assertIn("muse-wonder-1.0", seen_coders)
        self.assertIn("composer-2.5", seen_coders)
        self.assertIn("gpt-6-astra", seen_reviewers)
        self.assertIn("muse-wonder-full-1.0", seen_reviewers)

    def test_partial_lane_overrides_and_capacity_backtracking(self) -> None:
        orc, code, qa = story_runner.resolve_story_lanes(
            code_lane=("codex", "openai-sub", "gpt-6-astra"),
            rotation_index=0,
            utc_hour=15,
        )
        self.assertEqual(code[2], "gpt-6-astra")
        self.assertEqual(qa[2], "muse-wonder-full-1.0")
        self.assertEqual(orc, qa)

        _, code2, qa2 = story_runner.resolve_story_lanes(
            qa_lane=("muse", "muse-sub", "muse-wonder-full-1.0"),
            rotation_index=0,
            utc_hour=15,
        )
        broker.ensure_different_family(code2[0], qa2[0])

        cap = {"usage": [{"service": "openai-sub", "at_limit": True}]}
        _, code3, qa3 = story_runner.resolve_story_lanes(rotation_index=0, capacity=cap, utc_hour=15)
        broker.ensure_different_family(code3[0], qa3[0])
        self.assertEqual(qa3[2], "muse-wonder-full-1.0")

        for bad_lane in (("codex", "openai-sub"), ("codex", "openai-sub", ""), "not-a-tuple"):
            with self.assertRaises(broker.BrokerError):
                story_runner.resolve_story_lanes(code_lane=bad_lane)  # type: ignore[arg-type]

    def test_build_story_steps_uses_rotated_lanes_end_to_end(self) -> None:
        calls: list[tuple[str, str, str]] = []

        def fake_call(client, service, model, prompt, op_key, job_prefix="sov"):
            calls.append((job_prefix, client, model))
            if job_prefix == "orc":
                body = (
                    "=== FILE: tests/test_rot_locked.py ===\n"
                    "import unittest\n"
                    "import rot_mod\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    "        self.assertEqual(rot_mod.val(), 7)\n"
                    "=== END FILE ==="
                )
                return broker.CallResult("c-o", client, service, model, "done", body, "sha")
            if job_prefix == "cod":
                body = "=== FILE: rot_mod.py ===\ndef val():\n    return 7\n=== END FILE ==="
                return broker.CallResult("c-c", client, service, model, "done", body, "sha")
            return broker.CallResult("c-q", client, service, model, "done", "VERDICT: APPROVE\nBLOCKS: none", "sha")

        spec = story_runner.StorySpec(story_id="rot-1", title="Rotation test", body="Return 7", repo="sovereignworks/sov-pub-kit")
        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "df.db")
            steps = story_runner.build_story_steps(spec, rotation_index=0, utc_hour=15, call_fn=fake_call)
            out = store.run_workflow("run-rot-0", "story-runner", "story:rot-1", {"story_id": "rot-1"}, steps)
            self.assertTrue(out["qa_approved"])
            self.assertTrue(out["auto_merge_eligible"])
            self.assertEqual(calls[0], ("orc", "codex", "gpt-6-astra"))
            self.assertEqual(calls[1], ("cod", "muse", "muse-wonder-1.0"))
            self.assertEqual(calls[2], ("qar", "codex", "gpt-6-astra"))



    def test_qa_r1_kernel_norm_empty_blocks_runner_shadow_resume_and_spec_validation(self) -> None:
        # P1-1: Kernel repo variants (.git, trailing slash, whitespace) all fail closed as kernel
        for variant in ("sovereignworks/sov-factory/", "sov-factory/", "sovereignworks/sov-factory.git", ""):
            self.assertTrue(story_runner._is_kernel_repo(variant))

        # P1-3: Runner-shadowing files (unittest.py, pytest.py, unittest/__main__.py) blocked
        for shadow in ("unittest.py", "unittest/__main__.py", "pytest.py", "site.py", "argparse.py", "pprint.py", "json.py"):
            self.assertTrue(story_runner._is_test_or_hook_path(shadow))

        # P1-2: Empty oracle or empty coder output raises PolicyError
        spec = story_runner.StorySpec("e-1", "Empty check", "Body", "org/demo")
        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "e.db")
            with self.assertRaises(pr_worker.PolicyError):
                store.run_workflow(
                    "run-empty-orc", "sr", "k1", {},
                    story_runner.build_story_steps(
                        spec, utc_hour=15,
                        call_fn=lambda c, s, m, p, k, job_prefix="sov": broker.CallResult("c", c, s, m, "done", "no blocks here", "s"),
                    ),
                )

            # P1-4: Crash-resume cross-family guard catches persisted oracle_lane matching resumed coder family
            def fail_on_cod(c, s, m, p, k, job_prefix="sov"):
                if job_prefix == "orc":
                    body = "=== FILE: tests/test_r_locked.py ===\nimport unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n=== END FILE ==="
                    return broker.CallResult("co", c, s, m, "done", body, "s")
                raise RuntimeError("simulated crash before coder")

            with self.assertRaises(RuntimeError):
                store.run_workflow(
                    "run-res", "sr", "k-res", {},
                    story_runner.build_story_steps(spec, rotation_index=0, utc_hour=15, call_fn=fail_on_cod),
                )
            # Resume same run_id with coder in SAME family as persisted oracle (codex/openai) -> BrokerError!
            with self.assertRaises(broker.BrokerError):
                store.run_workflow(
                    "run-res", "sr", "k-res", {},
                    story_runner.build_story_steps(
                        spec,
                        code_lane=("codex", "openai-sub", "gpt-6-astra"),
                        qa_lane=("muse", "muse-sub", "muse-wonder-full-1.0"),
                        utc_hour=15,
                        call_fn=fail_on_cod,
                    ),
                )

        # P2-5: oracle_lane override is excluded during auto-pick of coding lane
        orc, code, qa = story_runner.resolve_story_lanes(
            oracle_lane=("muse", "muse-sub", "muse-wonder-full-1.0"),
            rotation_index=0,
            utc_hour=15,
        )
        broker.ensure_different_family(code[0], orc[0])
        broker.ensure_different_family(code[0], qa[0])

        # P2-6: Incoherent/unregistered lane triple rejected
        with self.assertRaises(broker.BrokerError):
            story_runner.resolve_story_lanes(code_lane=("muse", "openai-sub", "gpt-6-astra"))

        # P2-7: load_story_spec rejects string globs/test_cmd, invalid risk_tier, and preserves .github/** floor
        with tempfile.TemporaryDirectory() as td:
            p_ok = Path(td) / "ok.json"
            p_ok.write_text('{"story_id":"s1","title":"T","body":"B","repo":"org/r","protected_globs":[]}', encoding="utf-8")
            loaded = story_runner.load_story_spec(p_ok)
            self.assertIn(".github/**", loaded.protected_globs)
            for bad_json in (
                '{"story_id":"s1","title":"T","body":"B","repo":"org/r","protected_globs":".github/**"}',
                '{"story_id":"s1","title":"T","body":"B","repo":"org/r","test_cmd":"python3"}',
                '{"story_id":"s1","title":"T","body":"B","repo":"org/r","risk_tier":"High"}',
                '{"story_id":123,"title":"T","body":"B","repo":"org/r"}',
            ):
                pb = Path(td) / "bad.json"
                pb.write_text(bad_json, encoding="utf-8")
                with self.assertRaises(ValueError):
                    story_runner.load_story_spec(pb)


if __name__ == "__main__":
    unittest.main()
