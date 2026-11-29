"""Unit tests for pr_worker, publishing_pipeline, and scrub_gate."""
import tempfile
import unittest
from pathlib import Path

from sov_factory import broker, durable_flow, pr_worker, publishing_pipeline, scrub_gate


class PrWorkerAndPublishingTests(unittest.TestCase):
    def test_parse_file_blocks_rejects_traversal_and_protected(self):
        with self.assertRaises(pr_worker.PolicyError):
            pr_worker.parse_file_blocks("=== FILE: ../escape.py ===\nx=1\n=== END FILE ===", [])
        with self.assertRaises(pr_worker.PolicyError):
            pr_worker.parse_file_blocks("=== FILE: ./.github/workflows/ci.yml ===\nx=1\n=== END FILE ===", [".github/**"])
        with self.assertRaises(pr_worker.PolicyError):
            pr_worker.parse_file_blocks("=== FILE: .env.local ===\nSECRET=1\n=== END FILE ===", [])
        with self.assertRaises(pr_worker.PolicyError):
            pr_worker.parse_file_blocks("=== FILE: ok.py ===\n[" + "REDACTED" + "]\n=== END FILE ===", [])

    def test_verdict_parser_requires_unambiguous_approve_and_none_blocks(self):
        self.assertTrue(pr_worker.parse_review_verdict("Looks solid.\nVERDICT: APPROVE\nBLOCKS: none")[0])
        self.assertTrue(pr_worker.parse_review_verdict("Preamble.VERDICT: APPROVE\nBLOCKS: none")[0])
        self.assertFalse(pr_worker.parse_review_verdict("VERDICT: APPROVE\nBLOCKS: 1. missing test")[0])
        self.assertFalse(pr_worker.parse_review_verdict("VERDICT: REQUEST_CHANGES\nBLOCKS: 1. bug")[0])

    def test_sandbox_env_is_scrubbed_and_zero_tests_rejected(self):
        files = {
            "test_env.py": (
                "import os, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_no_secret(self):\n"
                "        self.assertNotIn('SOV_AGENT_TOKEN', os.environ)\n"
            )
        }
        ok, out = pr_worker.run_tests_in_repo_sandbox(files, ["python3", "-m", "unittest", "discover", "-v"])
        self.assertTrue(ok, out)
        ok_zero, out_zero = pr_worker.run_tests_in_repo_sandbox({"mod.py": "x = 1\n"}, ["python3", "-m", "unittest", "discover"])
        self.assertFalse(ok_zero)
        self.assertIn("ran 0 tests", out_zero.lower())

    def test_durable_pr_workflow_end_to_end(self):
        def fake_call(client, service, model, prompt, idem_key, timeout_s=900, job_prefix="sov"):
            if job_prefix == "auth":
                body = (
                    "=== FILE: calc.py ===\ndef add(a, b):\n    return a + b\n=== END FILE ===\n"
                    "=== FILE: test_calc.py ===\nimport unittest\nfrom calc import add\n"
                    "class T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
                    "=== END FILE ==="
                )
                return broker.CallResult("c-auth", client, service, model, "done", body, "sha")
            return broker.CallResult("c-rev", client, service, model, "done", "VERDICT: APPROVE\nBLOCKS: none", "sha")

        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "wf.db")
            steps = pr_worker.build_pr_workflow_steps(
                test_cmd=["python3", "-m", "unittest", "discover", "-v"],
                protected_globs=[".github/**"],
                call_fn=fake_call,
            )
            out = store.run_workflow("pr-1", "pr-workflow", "repo:demo", {"task": "add(a, b)"}, steps)
            self.assertTrue(out["test_ok"])
            self.assertTrue(out["review_approved"])

    def test_publishing_pipeline_preserves_markdown_and_requires_bound_approval(self):
        md = "# Ch 1\n\nThe the  quick fox.\n\n```python\nx  =  1\n```\n    indented  code\n"
        out = publishing_pipeline.deterministic_lint_chapter({"markdown": md})
        self.assertIn("repeated_word:the", out["lint_issues"])
        self.assertIn("The the quick fox.", out["cleaned_markdown"])
        self.assertIn("x  =  1", out["cleaned_markdown"])
        self.assertIn("    indented  code", out["cleaned_markdown"])

        def fake_call(client, service, model, prompt, idem_key, timeout_s=900, job_prefix="sov"):
            if job_prefix == "pubce":
                return broker.CallResult("c-ce", client, service, model, "done", "# Ch 1\n\nThe quick fox.\n", "sha")
            return broker.CallResult("c-rv", client, service, model, "done", "VERDICT: APPROVE\nBLOCKS: none", "sha")

        with tempfile.TemporaryDirectory() as td:
            store = durable_flow.DurableStore(Path(td) / "pub.db")
            steps = publishing_pipeline.build_steps(call_fn=fake_call)
            with self.assertRaises(durable_flow.ApprovalPending) as ctx:
                store.run_workflow("ch-1", "publishing", "book:ch1", {"chapter_id": "ch1", "markdown": md}, steps)
            store.approve("ch-1", "package_manifest", expected_digest=ctx.exception.digest, approved_by="editor")
            final = store.run_workflow("ch-1", "publishing", "book:ch1", {"chapter_id": "ch1", "markdown": md}, steps)
            self.assertTrue(final["epub_ready"])
            self.assertEqual(final["word_count"], 6)

    def test_scrub_gate_detects_private_ip_and_pem(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "clean.txt").write_text("hello world\n", encoding="utf-8")
            self.assertEqual(scrub_gate.scan_tree(root), [])
            fake_pem = "-----BEGIN " + "PRIVATE KEY-----\nabc\n"
            (root / "leak.txt").write_text(fake_pem + "192." + "168.1.50\n", encoding="utf-8")
            findings = scrub_gate.scan_tree(root)
            rules = {f["rule"] for f in findings}
            self.assertIn("private_key_block", rules)
            self.assertIn("private_ipv4", rules)


    def test_auto_merge_policy_gates_all_6_rules(self):
        small_files = {"mod.py": "def f():\n    return 1\n", "tests/test_mod.py": "assert True\n"}
        ok, reasons = pr_worker.evaluate_auto_merge_policy(
            small_files,
            test_ok=True,
            review_approved=True,
            author_client="grok-build",
            reviewer_client="codex",
            protected_globs=[".github/**"],
            risk_tier="low",
        )
        self.assertTrue(ok, reasons)

        # High risk, same family, protected path, existing test edit, or oversized PR must block
        ok_hi, r_hi = pr_worker.evaluate_auto_merge_policy(
            small_files,
            test_ok=True,
            review_approved=True,
            author_client="codex",
            reviewer_client="codex",
            protected_globs=[".github/**"],
            risk_tier="high",
            edited_existing_tests=True,
        )
        self.assertFalse(ok_hi)
        joined = "\n".join(r_hi)
        self.assertIn("shares vendor family", joined)
        self.assertIn("risk_tier='high'", joined)
        self.assertIn("locked tests", joined)

        ok_big, r_big = pr_worker.evaluate_auto_merge_policy(
            {"big.py": "x = 1\n" * 450},
            test_ok=True,
            review_approved=True,
            author_client="grok-build",
            reviewer_client="codex",
            protected_globs=[],
            max_total_lines=400,
        )
        self.assertFalse(ok_big)
        self.assertIn("exceeds auto-merge cap", "\n".join(r_big))


if __name__ == "__main__":
    unittest.main()
