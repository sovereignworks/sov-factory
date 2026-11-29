"""Unit tests for broker lane routing and 3-stage Karpathy council."""
import unittest

from sov_factory import broker, council


class BrokerAndCouncilTests(unittest.TestCase):
    def test_different_family_enforcement(self):
        broker.ensure_different_family("codex", "grok-build")
        with self.assertRaises(broker.BrokerError):
            broker.ensure_different_family("codex", "codex")

    def test_pick_best_lane_skips_at_limit_and_quiet_window(self):
        cap = {"usage": [{"service": "openai-sub", "at_limit": True}]}
        # During quiet window 06:00-11:00 UTC, agy is skipped; openai-sub is at_limit -> claude-code
        lane = broker.pick_best_lane("plan", capacity=cap, utc_hour=8)
        self.assertEqual(lane[0], "claude-code")
        # Outside quiet window, agy is chosen after openai-sub is skipped
        lane2 = broker.pick_best_lane("plan", capacity=cap, utc_hour=15)
        self.assertEqual(lane2[0], "agy")
        # Exclude xai family for grunt -> cursor-agent
        lane3 = broker.pick_best_lane("grunt", exclude_family="xai", utc_hour=15)
        self.assertEqual(lane3[0], "cursor-agent")

    def test_council_rejects_duplicate_vendor_families(self):
        with self.assertRaises(broker.BrokerError):
            council.validate_distinct_families([
                ("codex", "openai-sub", "gpt-6-astra"),
                ("codex", "openai-sub", "gpt-6-astra"),
            ])

    def test_council_runs_3_stages_blindly(self):
        calls = []

        def fake_call(client, service, model, prompt, idem_key, timeout_s=900, job_prefix="sov"):
            calls.append((client, idem_key, prompt))
            if "-s1-" in idem_key:
                return broker.CallResult(f"c-{idem_key}", client, service, model, "done", f"Proposal from {idem_key}", "sha")
            if "-s2-" in idem_key:
                self.assertNotIn("codex", prompt)
                self.assertNotIn("grok-build", prompt)
                return broker.CallResult(f"c-{idem_key}", client, service, model, "done", "Rank: A > B", "sha")
            return broker.CallResult(f"c-{idem_key}", client, service, model, "done", "## 1. Recommended Decision\nShip it.", "sha")

        out = council.run_council(
            "Should we standardize on Linux?",
            seats=[("codex", "openai-sub", "gpt-6-astra"), ("grok-build", "xai-sub", "grok-4.7")],
            call_fn=fake_call,
            run_id="ccl-test",
        )
        self.assertEqual(len(calls), 5)  # 2 S1 + 2 S2 + 1 Chairman
        md = council.format_markdown(out)
        self.assertIn("Ship it.", md)
        self.assertIn("ccl-test", md)


if __name__ == "__main__":
    unittest.main()
