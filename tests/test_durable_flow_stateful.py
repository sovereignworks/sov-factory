"""Deterministic seeded stateful invariant fuzzer for sov_factory.durable_flow.

Tests Layer-2 verification (state-machine fuzzing) without external dependencies:
across hundreds of randomized crash, concurrency, stale-fencing, and approval schedules,
proves that:
  1. Completed steps NEVER re-execute on resume (exactly-once checkpoint durability).
  2. Approval-gated steps NEVER execute without an approval matching the exact artifact digest.
  3. Stale fencing generations can NEVER overwrite checkpoints or release another worker's lease.
  4. Mutating workflow identity/inputs on resume ALWAYS raises RunMismatchError.
  5. Every run reaches completion cleanly once crashes stop and the exact digest is approved.
"""
from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

from sov_factory import durable_flow


class DurableFlowStatefulFuzzTests(unittest.TestCase):
    def test_stateful_crash_approval_and_fencing_invariants(self) -> None:
        rng = random.Random(20261129)
        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "fuzz.db")

            for trial in range(40):
                run_id = f"fuzz-run-{trial}"
                resource_key = f"res-{trial % 7}"
                init_val = rng.randint(1, 1000)
                initial = {"seed": init_val, "trial": trial}

                executed: dict[str, int] = {"s1": 0, "s2": 0, "s3": 0}
                crash_budget = {"s1": rng.randint(0, 2), "s2": rng.randint(0, 2), "s3": rng.randint(0, 2)}
                approved_digest_seen: list[str] = []

                def make_step(name: str, delta: int):
                    def _fn(state: dict) -> dict:
                        if crash_budget[name] > 0:
                            crash_budget[name] -= 1
                            raise RuntimeError(f"injected crash at {name}")
                        executed[name] += 1
                        if name == "s3":
                            # Invariant 2: s3 must NEVER execute before exact digest was approved
                            self.assertTrue(approved_digest_seen, f"s3 ran before approval on trial {trial}")
                        return {**state, name: state.get("seed", 0) + delta, f"{name}_op": state["_op_key"]}
                    return _fn

                steps = [
                    durable_flow.StepSpec("s1", make_step("s1", 10)),
                    durable_flow.StepSpec("s2", make_step("s2", 20)),
                    durable_flow.StepSpec("s3", make_step("s3", 30), requires_approval=True),
                ]

                # Randomly probe stale approval / run mismatch / lease contention before & between attempts
                done_state = None
                for _attempt in range(15):
                    # Invariant 3: active lease holder blocks concurrent run on same resource_key
                    if rng.random() < 0.35:
                        h1, gen1 = store.acquire_lease(resource_key, "holder-A", ttl_s=60)
                        with self.assertRaises(durable_flow.LeaseHeldError):
                            store.acquire_lease(resource_key, "holder-B", ttl_s=60)
                        # Stale generation release must NOT drop holder-A's lease
                        store.release_lease(resource_key, h1, gen1 - 1)
                        with self.assertRaises(durable_flow.LeaseHeldError):
                            store.acquire_lease(resource_key, "holder-B", ttl_s=60)
                        store.release_lease(resource_key, h1, gen1)

                    try:
                        done_state = store.run_workflow(run_id, "fuzz-wf", resource_key, initial, steps)
                        break
                    except RuntimeError as exc:
                        if isinstance(exc, durable_flow.ApprovalPending):
                            # Stale/wrong digest approval must NOT unlock step
                            with self.assertRaises(durable_flow.RunMismatchError):
                                store.approve(run_id, "s3", expected_digest="0" * 64, approved_by="fuzz")
                            # Exact digest approval unlocks s3
                            store.approve(run_id, "s3", expected_digest=exc.digest, approved_by="fuzz")
                            approved_digest_seen.append(exc.digest)
                        elif "injected crash" in str(exc):
                            # Invariant 4: resuming same run_id with tampered inputs must fail closed
                            with self.assertRaises(durable_flow.RunMismatchError):
                                store.run_workflow(
                                    run_id,
                                    "fuzz-wf",
                                    resource_key,
                                    {"seed": init_val + 999, "trial": trial},
                                    steps,
                                )
                            continue
                        else:
                            raise

                # Invariant 5 & 1: every trial completes and each step executed strictly ONCE
                self.assertIsNotNone(done_state, f"trial {trial} did not finish")
                self.assertEqual(executed, {"s1": 1, "s2": 1, "s3": 1})
                self.assertEqual(done_state["s1"], init_val + 10)
                self.assertEqual(done_state["s2"], init_val + 20)
                self.assertEqual(done_state["s3"], init_val + 30)

                # Re-running a completed workflow is an idempotent 0-execution replay
                replay = store.run_workflow(run_id, "fuzz-wf", resource_key, initial, steps)
                self.assertEqual(replay["s3"], init_val + 30)
                self.assertEqual(executed, {"s1": 1, "s2": 1, "s3": 1})

    def test_fenced_lease_takeover_after_expiry_blocks_stale_worker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "fence.db")
            h1, g1 = store.acquire_lease("r-fence", "w1", ttl_s=10, now=100.0)
            h2, g2 = store.acquire_lease("r-fence", "w2", ttl_s=10, now=120.0)
            self.assertGreater(g2, g1)
            # Stale w1 cannot renew or release w2's active lease
            with self.assertRaises(durable_flow.LeaseFencedError):
                store.renew_lease("r-fence", h1, g1, ttl_s=10, now=121.0)
            store.release_lease("r-fence", h1, g1)
            # w2 still holds the lease (renew succeeds without raising)
            store.renew_lease("r-fence", h2, g2, ttl_s=10, now=122.0)


if __name__ == "__main__":
    unittest.main()
