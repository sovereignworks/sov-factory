"""Unit tests for story_runner.py (P3) and systemd_deploy.py (P4)."""
import subprocess
import tempfile
import unittest
from pathlib import Path

from sov_factory import broker, durable_flow, pr_worker, release_flow, story_runner, systemd_deploy


class StoryRunnerAndSystemdDeployTests(unittest.TestCase):
    def _ok_call(self, client, service, model, prompt, idem_key, timeout_s=900, job_prefix="sov"):
        if job_prefix == "orc":
            body = (
                "=== FILE: tests/test_math_locked.py ===\n"
                "import unittest\nfrom mod import mul\n"
                "class T(unittest.TestCase):\n    def test_mul(self):\n        self.assertEqual(mul(3, 4), 12)\n"
                "=== END FILE ==="
            )
            return broker.CallResult("c-orc", client, service, model, "done", body, "sha")
        if job_prefix == "cod":
            body = "=== FILE: mod.py ===\ndef mul(a, b):\n    return a * b\n=== END FILE ==="
            return broker.CallResult("c-cod", client, service, model, "done", body, "sha")
        return broker.CallResult("c-qa", client, service, model, "done", "VERDICT: APPROVE\nBLOCKS: none", "sha")

    def test_mandatory_protected_kernel_vs_userspace_paths(self):
        for path in ("sov-program.toml", "sov_client/auth.py", "sov_client/server.py", "sov_factory/size_gate.py"):
            with self.subTest(path=path), self.assertRaises(pr_worker.PolicyError):
                pr_worker.parse_file_blocks(f"=== FILE: {path} ===\nx=1\n=== END FILE ===", story_runner._MANDATORY_PROTECTED)
        for path in ("sov_client/ui.html", "sov_client/operator_chat.py", "sov_pub_kit/radar.py"):
            with self.subTest(path=path):
                files = pr_worker.parse_file_blocks(f"=== FILE: {path} ===\nx=1\n=== END FILE ===", story_runner._MANDATORY_PROTECTED)
                self.assertEqual(set(files), {path})

    def test_story_runner_executes_4_stages_and_enforces_repo_kernel_policy_even_if_flag_omitted(self):
        published = []
        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "sr.db")
            spec_app = story_runner.StorySpec("st-1", "Multiply helper", "Add mul(a,b)", "org/demo", risk_tier="low")
            steps = story_runner.build_story_steps(
                spec_app,
                call_fn=self._ok_call,
                publish_pr_fn=lambda sp, files, elig: published.append((sp.story_id, elig)) or {"eligible": elig},
            )
            out = store.run_workflow("run-st1", "story", "story:st-1", {}, steps)
            self.assertTrue(out["qa_approved"])
            self.assertTrue(out["auto_merge_eligible"])
            self.assertEqual(published[-1], ("st-1", True))

            # Kernel repo MUST be human-only even when caller omits kernel_human_only=True!
            spec_kern = story_runner.StorySpec(
                "st-2", "Kernel edit", "Edit kernel", "sovereignworks/sov-factory", risk_tier="low"
            )
            steps_k = story_runner.build_story_steps(spec_kern, call_fn=self._ok_call)
            out_k = store.run_workflow("run-st2", "story", "story:st-2", {}, steps_k)
            self.assertTrue(out_k["kernel_human_only"])
            self.assertFalse(out_k["auto_merge_eligible"])

    def test_story_runner_enforces_oracle_and_coder_path_boundaries(self):
        # 1. Oracle trying to write non-test source file -> PolicyError
        def bad_oracle(client, service, model, prompt, idem_key, timeout_s=900, job_prefix="sov"):
            return broker.CallResult("c1", client, service, model, "done", "=== FILE: mod.py ===\nx=1\n=== END FILE ===", "s")

        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "sr_b.db")
            spec = story_runner.StorySpec("st-o", "T", "B", "org/demo")
            with self.assertRaises(pr_worker.PolicyError):
                store.run_workflow("run-o", "story", "story:o", {}, story_runner.build_story_steps(spec, call_fn=bad_oracle))

            # 2. Coder trying to edit unrelated existing test or add conftest.py / sitecustomize.py -> PolicyError
            for sneaky_path in ("tests/test_other.py", "tests/conftest.py", "sitecustomize.py", "pyproject.toml"):
                def sneaky_coder(client, service, model, prompt, idem_key, timeout_s=900, job_prefix="sov", sp=sneaky_path):
                    if job_prefix == "orc":
                        return self._ok_call(client, service, model, prompt, idem_key, timeout_s, job_prefix)
                    return broker.CallResult("c2", client, service, model, "done", f"=== FILE: {sp} ===\nx=1\n=== END FILE ===", "s")

                with self.subTest(sneaky_path=sneaky_path), self.assertRaises(pr_worker.PolicyError):
                    store.run_workflow(
                        f"run-{sneaky_path}", "story", f"story:{sneaky_path}", {},
                        story_runner.build_story_steps(spec, call_fn=sneaky_coder),
                    )

    def test_systemd_atomic_symlink_restores_on_restart_failure_timeout_and_health_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "releases" / "sha-old").mkdir(parents=True)
            (base / "releases" / "sha-new").mkdir(parents=True)
            systemd_deploy.atomic_symlink_swap(base, "sha-old")

            # 1. Restart non-zero exit -> symlink immediately restored to sha-old
            dep_fail = systemd_deploy.make_systemd_deployer(
                {"prod": base}, {"prod": "demo.service"},
                runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="failed"),
            )
            with self.assertRaises(RuntimeError):
                dep_fail("prod", "sha-new")
            self.assertEqual((base / "current").resolve(), (base / "releases" / "sha-old").resolve())

            # 2. Restart TimeoutExpired -> symlink immediately restored to sha-old
            def timeout_runner(cmd, **kw):
                raise subprocess.TimeoutExpired(cmd, 1)

            dep_to = systemd_deploy.make_systemd_deployer({"prod": base}, {"prod": "demo.service"}, runner=timeout_runner)
            with self.assertRaises(RuntimeError):
                dep_to("prod", "sha-new")
            self.assertEqual((base / "current").resolve(), (base / "releases" / "sha-old").resolve())

            # 3. Full release_flow: UAT passes, Prod restart ok, Prod health fails -> auto rolls back to sha-old
            calls = []
            dep_ok = systemd_deploy.make_systemd_deployer(
                {"uat": base, "prod": base},
                {"uat": "demo-uat.service", "prod": "demo.service"},
                runner=lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
            )
            store = durable_flow.DurableStore(base / "cd.db")
            steps = release_flow.build_release_steps(
                dep_ok,
                lambda env, sha: (True, "ok") if (env == "uat" or sha == "sha-old") else (False, "500"),
                risk_tier="low",
            )
            out = store.run_workflow(
                "cd-1", "release", "svc:demo",
                {"target_sha": "sha-new", "previous_prod_sha": "sha-old"},
                steps,
            )
            self.assertTrue(out["rolled_back"])
            self.assertTrue(out["rollback_verified"])
            self.assertEqual((base / "current").resolve(), (base / "releases" / "sha-old").resolve())
            self.assertEqual(len(calls), 3)


    def test_systemd_recovers_service_and_preserves_absent_or_dangling_prior_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "releases" / "sha-old").mkdir(parents=True)
            (base / "releases" / "sha-new").mkdir(parents=True)

            # Case 1: current was absent -> failed restart unlinks current and calls stop
            cmds_absent = []
            def fail_first_absent(cmd, **kw):
                cmds_absent.append(cmd)
                return subprocess.CompletedProcess(cmd, 1 if "restart" in cmd else 0, stdout="", stderr="err")
            dep1 = systemd_deploy.make_systemd_deployer({"prod": base}, {"prod": "demo.service"}, runner=fail_first_absent)
            with self.assertRaises(RuntimeError):
                dep1("prod", "sha-new")
            self.assertFalse((base / "current").exists() or (base / "current").is_symlink())
            self.assertTrue(any("stop" in c for c in cmds_absent))

            # Case 2: current was dangling + restart times out -> restores dangling target AND calls stop
            import os
            os.symlink("/nonexistent/prior-release", str(base / "current"))
            dangling_cmds = []
            def timeout_dangling(cmd, **kw):
                dangling_cmds.append(cmd)
                if "restart" in cmd:
                    raise subprocess.TimeoutExpired(cmd, 1)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            dep2 = systemd_deploy.make_systemd_deployer({"prod": base}, {"prod": "demo.service"}, runner=timeout_dangling)
            with self.assertRaises(RuntimeError) as ctx2:
                dep2("prod", "sha-new")
            self.assertEqual(os.readlink(base / "current"), "/nonexistent/prior-release")
            self.assertEqual([c[-2] for c in dangling_cmds], ["restart", "stop"])
            self.assertIn("service stopped", str(ctx2.exception))

            # Case 3: current pointed to valid sha-old -> timeout triggers reset-failed + recovery restart on sha-old
            systemd_deploy.atomic_symlink_swap(base, "sha-old")
            seen = []
            def timeout_then_recover(cmd, **kw):
                seen.append(cmd)
                if len(seen) == 1:
                    raise subprocess.TimeoutExpired(cmd, 1)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            dep3 = systemd_deploy.make_systemd_deployer({"prod": base}, {"prod": "demo.service"}, runner=timeout_then_recover)
            with self.assertRaises(RuntimeError):
                dep3("prod", "sha-new")
            self.assertEqual((base / "current").resolve(), (base / "releases" / "sha-old").resolve())
            self.assertEqual([c[-2] for c in seen], ["restart", "reset-failed", "restart"])


if __name__ == "__main__":
    unittest.main()
