"""Unit tests for verify_gate, release_flow (CD + verified rollback), and sov_desk (HMAC 3-tier firewall)."""
import tempfile
import unittest
from pathlib import Path

from sov_factory import durable_flow, release_flow, sov_desk, verify_gate


class CoreSpineTests(unittest.TestCase):
    def test_verify_gate_enforces_timeout_with_output_zero_tests_and_skip_ratchet(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "test_ok.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )
            ok = verify_gate.run_verify_gate(root, ["python3", "-m", "unittest", "discover", "-v"])
            self.assertTrue(ok["ok"], ok)
            self.assertEqual(ok["counts"]["passed"], 1)

            # Timeout AFTER printing output (bytes decoding regression test)
            to = verify_gate.run_verify_gate(
                root,
                ["python3", "-u", "-c", "import time; print('partial-output-before-hang'); time.sleep(5)"],
                timeout_s=1,
            )
            self.assertFalse(to["ok"])
            self.assertTrue(to["timed_out"])
            self.assertIn("partial-output-before-hang", to["output_tail"])

            # Skip ratchet catches increased skips
            reasons = verify_gate.check_ratchet({"passed": 10, "failed": 0, "skipped": 2}, baseline_skipped=1)
            self.assertTrue(any("skipped" in r for r in reasons))

    def test_release_flow_auto_rolls_back_on_prod_proof_exception_and_raises_on_failed_rollback(self):
        deployed = []

        def fake_deploy(env: str, sha: str) -> dict:
            deployed.append((env, sha))
            return {"env": env, "sha": sha}

        def crashing_prod_proof(env: str, sha: str) -> tuple[bool, str]:
            if env == "uat":
                return True, "uat healthy"
            if sha == "new-sha":
                raise ConnectionError("prod port refused")
            return True, "rollback healthy"

        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "cd.db")
            steps = release_flow.build_release_steps(fake_deploy, crashing_prod_proof, risk_tier="low")
            out = store.run_workflow(
                "rel-1", "release", "svc:demo",
                {"target_sha": "new-sha", "previous_prod_sha": "old-sha"},
                steps,
            )
            self.assertFalse(out["prod_deployed"])
            self.assertTrue(out["rolled_back"])
            self.assertTrue(out["rollback_verified"])
            self.assertEqual(out["active_prod_sha"], "old-sha")
            self.assertEqual(deployed, [("uat", "new-sha"), ("prod", "new-sha"), ("prod", "old-sha")])

            # If rollback verification ALSO fails, must raise RollbackFailedError
            steps_bad_rb = release_flow.build_release_steps(
                fake_deploy,
                lambda env, sha: (True, "ok") if env == "uat" else (False, "still down"),
                risk_tier="low",
            )
            with self.assertRaises(release_flow.RollbackFailedError):
                store.run_workflow(
                    "rel-bad-rb", "release", "svc:demo2",
                    {"target_sha": "new-sha", "previous_prod_sha": "old-sha"},
                    steps_bad_rb,
                )

    def test_release_flow_medium_risk_requires_content_bound_human_approval(self):
        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "cd2.db")
            steps = release_flow.build_release_steps(
                lambda env, sha: {"env": env, "sha": sha},
                lambda env, sha: (True, "ok"),
                risk_tier="medium",
            )
            with self.assertRaises(durable_flow.ApprovalPending) as ctx:
                store.run_workflow(
                    "rel-2", "release", "svc:agile",
                    {"target_sha": "sha-2", "previous_prod_sha": "sha-1"},
                    steps,
                )
            store.approve("rel-2", "promote_prod", expected_digest=ctx.exception.digest, approved_by="maintainer")
            out = store.run_workflow(
                "rel-2", "release", "svc:agile",
                {"target_sha": "sha-2", "previous_prod_sha": "sha-1"},
                steps,
            )
            self.assertTrue(out["prod_deployed"])
            self.assertEqual(out["active_prod_sha"], "sha-2")

    def test_sov_desk_enforces_hmac_human_authority_and_atomic_transitions(self):
        auth = sov_desk.HumanAuthority("unit-test-signing-key-value-2026", {"maintainer"})
        with tempfile.TemporaryDirectory() as td:
            desk = sov_desk.SovDesk(Path(td) / "desk.db", authority=auth)
            c = desk.record_conversation("publishing", "owner", "What if we used public-domain texts?")
            self.assertEqual(c["authority"], "none")
            self.assertEqual(desk.list_active(), [])

            p = desk.propose(
                "skill", "Use public-domain texts for CI", "Keep private works out of public CI.",
                proposed_by="agent:codex", source_entry_ids=[c["entry_id"]],
            )
            self.assertEqual(desk.list_active(), [])

            # Spoofed human identity without valid HMAC token must fail
            with self.assertRaises(sov_desk.DeskPolicyError):
                desk.promote(p["proposal_id"], confirmed_by="maintainer", auth_token="forged")
            with self.assertRaises(sov_desk.DeskPolicyError):
                desk.retire(p["proposal_id"], retired_by="agent:codex", auth_token="forged", reason="rogue")

            # Valid signed human promotion succeeds; atomic retire succeeds; cannot promote after retire
            tok_prom = auth.sign("promote", p["proposal_id"], "maintainer")
            desk.promote(p["proposal_id"], confirmed_by="maintainer", auth_token=tok_prom)
            self.assertEqual(len(desk.list_active("skill")), 1)

            tok_ret = auth.sign("retire", p["proposal_id"], "maintainer")
            desk.retire(p["proposal_id"], retired_by="maintainer", auth_token=tok_ret, reason="superseded")
            self.assertEqual(desk.list_active("skill"), [])

            # Retired proposal can NEVER be reactivated even with valid promote signature
            with self.assertRaises(sov_desk.DeskPolicyError):
                desk.promote(p["proposal_id"], confirmed_by="maintainer", auth_token=tok_prom)


if __name__ == "__main__":
    unittest.main()
