"""Additive locked tests for 4-bucket model routing and two-way cross-family rotation."""
from __future__ import annotations

import unittest

from sov_factory import broker


class BrokerBucketsTests(unittest.TestCase):
    def test_four_buckets_defined_and_policy_boundaries_held(self) -> None:
        self.assertEqual(set(broker.BUCKETS.keys()), {"coding", "review", "judgment", "local"})
        coding_clients = {c for c, _, _ in broker.BUCKETS["coding"]}
        review_clients = {c for c, _, _ in broker.BUCKETS["review"]}
        # High-value judgment lanes (agy, claude-code) never appear in bulk coding or automated review buckets
        self.assertTrue(coding_clients.isdisjoint({"agy", "claude-code"}))
        self.assertTrue(review_clients.isdisjoint({"agy", "claude-code"}))
        # Verified models present
        self.assertIn(("muse", "muse-sub", "muse-wonder-1.0"), broker.BUCKETS["coding"])
        self.assertIn(("opencode", "opencode-free", "opencode/deepseek-v4.1-flash-free"), broker.BUCKETS["coding"])
        self.assertIn(("cursor-agent", "cursor-sub", "composer-2.5"), broker.BUCKETS["coding"])
        self.assertIn(("codex", "openai-sub", "gpt-6-astra"), broker.BUCKETS["review"])
        self.assertIn(("muse", "muse-sub", "muse-wonder-full-1.0"), broker.BUCKETS["review"])
        # Local bucket contains only local_* models
        for _, svc, model in broker.BUCKETS["local"]:
            self.assertEqual(svc, "local")
            self.assertTrue(model.startswith("local_"))

    def test_round_robin_coding_rotation_and_capacity_fallback(self) -> None:
        picks = [broker.pick_bucket_lane("coding", rotation_index=i, utc_hour=15) for i in range(4)]
        # First 4 rotations cover distinct families (meta, opencode, cursor, openai)
        self.assertEqual([broker.family_of(c) for c, _, _ in picks], ["meta", "opencode", "cursor", "openai"])

        # Skipping at-limit service falls through to next healthy lane
        cap = {"usage": [{"service": "muse-sub", "at_limit": True}]}
        fallback = broker.pick_bucket_lane("coding", rotation_index=0, capacity=cap, utc_hour=15)
        self.assertNotEqual(fallback[1], "muse-sub")

    def test_two_way_cross_family_author_and_reviewer_pairing(self) -> None:
        # Every rotation step pairs distinct vendor families
        seen_reviewers = set()
        for i in range(len(broker.BUCKETS["coding"])):
            author, reviewer = broker.pick_author_and_reviewer(rotation_index=i, utc_hour=15)
            broker.ensure_different_family(author[0], reviewer[0])
            seen_reviewers.add(reviewer[2])
        # Both OpenAI and Meta reviewer families participate across the coding rotation
        self.assertIn("gpt-6-astra", seen_reviewers)
        self.assertIn("muse-wonder-full-1.0", seen_reviewers)

    def test_judgment_quiet_window_and_strict_validation(self) -> None:
        cap = {"usage": [{"service": "anthropic-sub", "at_limit": True}]}
        # During Gemini quiet window (06:00-11:00 UTC), agy is skipped
        quiet_pick = broker.pick_bucket_lane("judgment", rotation_index=0, capacity=cap, utc_hour=8)
        self.assertNotEqual(quiet_pick[0], "agy")
        # Outside quiet window, agy is available for judgment
        open_pick = broker.pick_bucket_lane("judgment", rotation_index=0, capacity=cap, utc_hour=15)
        self.assertEqual(open_pick[0], "agy")

        for bad_bucket in ("", "unknown", "bulk"):
            with self.assertRaises(broker.BrokerError):
                broker.pick_bucket_lane(bad_bucket)
        for bad_idx in (-1, True, "0", 1.5):
            with self.assertRaises(broker.BrokerError):
                broker.pick_bucket_lane("coding", rotation_index=bad_idx)  # type: ignore[arg-type]
        for bad_hour in (-1, 24, True, "12"):
            with self.assertRaises(broker.BrokerError):
                broker.pick_bucket_lane("coding", utc_hour=bad_hour)  # type: ignore[arg-type]



    def test_qa_r1_overnight_windows_shared_validation_and_strict_capacity(self) -> None:
        # 1. Overnight quiet window works in both pick_best_lane and pick_bucket_lane
        p1 = broker.pick_best_lane("plan", utc_hour=23, quiet_windows_utc={"codex": (22, 6)})
        self.assertNotEqual(p1[0], "codex")
        p2 = broker.pick_bucket_lane("coding", rotation_index=0, utc_hour=2, quiet_windows_utc={"muse": (22, 6)})
        self.assertNotEqual(p2[0], "muse")

        # 2. pick_best_lane rejects invalid utc_hour
        for bad_h in (-1, 24, True, "12"):
            with self.assertRaises(broker.BrokerError):
                broker.pick_best_lane("plan", utc_hour=bad_h)  # type: ignore[arg-type]

        # 3. Malformed quiet windows rejected by both selectors
        for bad_w in ({"muse": (24, 25)}, {"muse": (-1, 5)}, {"muse": (True, 5)}, {"muse": (1,)}, "bad"):
            with self.assertRaises(broker.BrokerError):
                broker.pick_bucket_lane("coding", utc_hour=12, quiet_windows_utc=bad_w)  # type: ignore[arg-type]
            with self.assertRaises(broker.BrokerError):
                broker.pick_best_lane("plan", utc_hour=12, quiet_windows_utc=bad_w)  # type: ignore[arg-type]

        # 4. Unknown/non-canonical exclude_family rejected instead of silently ignored
        for bad_fam in ("Meta", "", "unknown", True):
            with self.assertRaises(broker.BrokerError):
                broker.pick_bucket_lane("coding", exclude_family=bad_fam, utc_hour=12)  # type: ignore[arg-type]
            with self.assertRaises(broker.BrokerError):
                broker.pick_best_lane("plan", exclude_family=bad_fam, utc_hour=12)  # type: ignore[arg-type]

        # 5. Non-boolean at_limit in capacity rows rejected instead of treated as truthy
        for bad_cap in (
            {"usage": [{"service": "muse-sub", "at_limit": "false"}]},
            {"usage": [{"service": "muse-sub", "at_limit": 1}]},
            {"usage": "not-a-list"},
        ):
            with self.assertRaises(broker.BrokerError):
                broker.pick_bucket_lane("coding", capacity=bad_cap, utc_hour=12)  # type: ignore[arg-type]
            with self.assertRaises(broker.BrokerError):
                broker.pick_best_lane("plan", capacity=bad_cap, utc_hour=12)  # type: ignore[arg-type]



    def test_qa_r2_pair_selection_backtracks_when_only_one_reviewer_family_available(self) -> None:
        # When openai-sub is at limit, muse is the only reviewer family; rotation 0 must skip muse as author
        # and pick opencode/cursor as author with muse-wonder-full-1.0 as reviewer.
        cap_no_openai = {"usage": [{"service": "openai-sub", "at_limit": True}]}
        author, reviewer = broker.pick_author_and_reviewer(rotation_index=0, capacity=cap_no_openai, utc_hour=15)
        broker.ensure_different_family(author[0], reviewer[0])
        self.assertEqual(reviewer[2], "muse-wonder-full-1.0")
        self.assertNotEqual(author[0], "muse")

        # When both reviewer families are exhausted, fails closed with BrokerError
        cap_no_rev = {"usage": [{"service": "openai-sub", "at_limit": True}, {"service": "muse-sub", "at_limit": True}]}
        with self.assertRaises(broker.BrokerError):
            broker.pick_author_and_reviewer(rotation_index=0, capacity=cap_no_rev, utc_hour=15)


if __name__ == "__main__":
    unittest.main()
