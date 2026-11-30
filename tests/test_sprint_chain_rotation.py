"""Tests for sprint_chain automatic rotation_index progression and sov-program.toml loading."""
from pathlib import Path
import tempfile
import unittest

from sov_factory import durable_flow, program_config, sprint_chain


HEALTHY = {"critical_alerts": 0, "ratchet_regressed": False, "unverified_rollback": False}


class SprintChainRotationTests(unittest.TestCase):
    def test_auto_advances_rotation_index_across_sprints_and_passes_program_config(self):
        seen = []
        repo_root = Path(__file__).resolve().parent.parent

        def run_story(sprint_id, story_id, *, rotation_index, program_config):
            seen.append((sprint_id, story_id, rotation_index, program_config.name))
            return {"status": "ok"}

        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "sc.db")
            plans = [
                sprint_chain.SprintPlan("s1", "One", ("st1", "st2")),
                sprint_chain.SprintPlan("s2", "Two", ("st3",)),
            ]
            out = sprint_chain.run_sprint_chain(
                store, "chain-rot", plans, run_story, lambda s, r: HEALTHY,
                start_rotation_index=2, program_root=repo_root,
            )
            self.assertEqual(out["status"], "completed")
            self.assertEqual(
                seen,
                [
                    ("s1", "st1", 2, "sov-factory"),
                    ("s1", "st2", 3, "sov-factory"),
                    ("s2", "st3", 4, "sov-factory"),
                ],
            )

    def test_rejects_invalid_start_rotation_index_and_bad_program_root(self):
        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "sc.db")
            for bad in (-1, True, "0"):
                with self.assertRaises(ValueError):
                    sprint_chain.run_sprint_chain(
                        store, "c-bad", [], lambda *a: {}, lambda *a: HEALTHY,
                        start_rotation_index=bad,
                    )
            with self.assertRaises(program_config.ProgramConfigError):
                sprint_chain.run_sprint_chain(
                    store, "c-badcfg", [], lambda *a: {}, lambda *a: HEALTHY,
                    program_root=Path(td),
                )

    def test_resume_rejects_changed_rotation_index_or_edited_manifest_and_avoids_positional_collisions(self):
        repo_root = Path(__file__).resolve().parent.parent
        pos_calls = []

        def pos_rot(rotation_index, story_id):
            pos_calls.append(("rot", rotation_index, story_id))
            return {"status": "ok"}

        def pos_cfg(sprint_id, program_config):
            pos_calls.append(("cfg", sprint_id, program_config))
            return {"status": "ok"}

        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "sc.db")
            plans = [sprint_chain.SprintPlan("s1", "One", ("st1",))]
            self.assertEqual(
                sprint_chain.run_sprint_chain(store, "c-pos1", plans, pos_rot, lambda s, r: HEALTHY)["status"],
                "completed",
            )
            self.assertEqual(
                sprint_chain.run_sprint_chain(store, "c-pos2", plans, pos_cfg, lambda s, r: HEALTHY, program_root=repo_root)["status"],
                "completed",
            )
            self.assertEqual(pos_calls, [("rot", "s1", "st1"), ("cfg", "s1", "st1")])

            cfg_dir = Path(td).resolve() / "app"
            cfg_dir.mkdir()
            (cfg_dir / "sov-program.toml").write_text('[program]\nname = "a1"\nkind = "cli"\nruntime = "python"\n', encoding="utf-8")
            sprint_chain.run_sprint_chain(
                store, "c-res", plans, lambda s, st: {"status": "ok"}, lambda s, r: HEALTHY,
                start_rotation_index=1, program_root=cfg_dir,
            )
            with self.assertRaises(durable_flow.RunMismatchError):
                sprint_chain.run_sprint_chain(
                    store, "c-res", plans, lambda s, st: {"status": "ok"}, lambda s, r: HEALTHY,
                    start_rotation_index=0, program_root=cfg_dir,
                )
            (cfg_dir / "sov-program.toml").write_text('[program]\nname = "a2"\nkind = "cli"\nruntime = "python"\n', encoding="utf-8")
            with self.assertRaises(durable_flow.RunMismatchError):
                sprint_chain.run_sprint_chain(
                    store, "c-res", plans, lambda s, st: {"status": "ok"}, lambda s, r: HEALTHY,
                    start_rotation_index=1, program_root=cfg_dir,
                )


if __name__ == "__main__":
    unittest.main()
