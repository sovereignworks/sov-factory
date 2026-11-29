"""Manual 1-Story deterministic CLI runner on durable_flow (no auto-feeder until 5 clean runs)."""
from __future__ import annotations

import argparse
import json
import posixpath
import sys
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from sov_factory import broker, durable_flow, pr_worker, verify_gate

DEFAULT_KERNEL_REPOS = frozenset({"sovereignworks/sov-factory", "sov-factory"})
_HOOK_BASENAMES = frozenset({
    "conftest.py",
    "sitecustomize.py",
    "usercustomize.py",
    "pytest.ini",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
})


def _is_test_or_hook_path(relpath: str) -> bool:
    norm = pr_worker.normalize_relpath(relpath).lower()
    parts = norm.split("/")
    base = posixpath.basename(norm)
    if base in _HOOK_BASENAMES:
        return True
    if "tests" in parts or "test" in parts:
        return True
    if base.startswith("test_") or base.endswith("_test.py"):
        return True
    return False


def _is_locked_oracle_test_path(relpath: str) -> bool:
    norm = pr_worker.normalize_relpath(relpath).lower()
    parts = norm.split("/")
    base = posixpath.basename(norm)
    return (
        len(parts) >= 2
        and parts[0] == "tests"
        and base.startswith("test_")
        and base.endswith(".py")
        and base not in _HOOK_BASENAMES
    )


def _is_kernel_repo(repo: str, kernel_repos: frozenset[str] = DEFAULT_KERNEL_REPOS) -> bool:
    low = (repo or "").strip().lower()
    if not low:
        return True  # fail closed on empty repo name
    allowed_set = {r.strip().lower() for r in kernel_repos}
    return low in allowed_set or low.endswith("/sov-factory")


@dataclass(frozen=True)
class StorySpec:
    story_id: str
    title: str
    body: str
    repo: str
    risk_tier: str = "low"
    kernel_human_only: bool = False
    protected_globs: tuple[str, ...] = (".github/**",)
    test_cmd: tuple[str, ...] = ("python3", "-W", "error", "-m", "unittest", "discover", "-s", "tests", "-v")


def build_story_steps(
    spec: StorySpec,
    *,
    repo_dir: Path | None = None,
    oracle_lane: tuple[str, str, str] = ("codex", "openai-sub", "gpt-6-astra"),
    code_lane: tuple[str, str, str] = ("cursor-agent", "cursor-sub", "composer-2.5"),
    qa_lane: tuple[str, str, str] = ("codex", "openai-sub", "gpt-6-astra"),
    call_fn: Callable = broker.call,
    publish_pr_fn: Callable[[StorySpec, dict[str, str], bool], dict[str, Any]] | None = None,
    kernel_repos: frozenset[str] = DEFAULT_KERNEL_REPOS,
    timeout_s: int = 120,
) -> list[durable_flow.StepSpec]:
    """Execute one Story: locked oracles -> different-family code -> verify_gate -> QA -> auto-merge gate."""
    broker.ensure_different_family(code_lane[0], oracle_lane[0])
    broker.ensure_different_family(code_lane[0], qa_lane[0])
    protected = list(spec.protected_globs)
    kernel_locked = spec.kernel_human_only or _is_kernel_repo(spec.repo, kernel_repos)

    def _author_oracles(state: dict[str, Any]) -> dict[str, Any]:
        prompt = (
            "Write ONLY locked adversarial unit tests under tests/test_*.py (<= 260 lines, stdlib-only) BEFORE implementation.\n"
            "Return ONLY file blocks formatted strictly as:\n=== FILE: tests/test_example_locked.py ===\n<python code>\n=== END FILE ===\n\n"
            f"Story {spec.story_id}: {spec.title}\n{spec.body}\n"
        )
        res = call_fn(oracle_lane[0], oracle_lane[1], oracle_lane[2], prompt, state["_op_key"], job_prefix="orc")
        if res.state != "done":
            raise broker.BrokerError(f"oracle author failed: state={res.state}")
        oracle_files = pr_worker.parse_file_blocks(res.answer, protected)
        bad_oracles = [p for p in oracle_files if not _is_locked_oracle_test_path(p)]
        if bad_oracles:
            raise pr_worker.PolicyError(f"oracle lane may only write tests/test_*.py files; refused: {bad_oracles}")
        return {**state, "oracle_files": oracle_files, "oracle_call": res.call_id}

    def _implement(state: dict[str, Any]) -> dict[str, Any]:
        locked_blob = "\n\n".join(f"=== LOCKED: {k} ===\n{v}" for k, v in sorted(state["oracle_files"].items()))
        prompt = (
            "Implement the Story so every locked test below passes with zero warnings.\n"
            "Do NOT modify test files or test/import hooks. Return ONLY source file blocks formatted strictly as:\n=== FILE: package/module.py ===\n<python code>\n=== END FILE ===\n\n"
            f"Story {spec.story_id}: {spec.title}\n{spec.body}\n\n{locked_blob}\n"
        )
        res = call_fn(code_lane[0], code_lane[1], code_lane[2], prompt, state["_op_key"], job_prefix="cod")
        if res.state != "done":
            raise broker.BrokerError(f"code lane failed: state={res.state}")
        src_files = pr_worker.parse_file_blocks(res.answer, protected)
        forbidden = [p for p in src_files if _is_test_or_hook_path(p) or p in state["oracle_files"]]
        if forbidden:
            raise pr_worker.PolicyError(
                f"coding lane refused from modifying tests or test-discovery/import hooks: {sorted(forbidden)}"
            )
        merged = {**state["oracle_files"], **src_files}
        return {**state, "src_files": src_files, "files": merged, "code_call": res.call_id}

    def _verify(state: dict[str, Any]) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="sov-story-verify-") as td:
            root = Path(td) / "repo"
            if repo_dir is not None and repo_dir.exists():
                shutil.copytree(repo_dir, root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".venv"))
            else:
                root.mkdir(parents=True, exist_ok=True)
            for rel, body in state["files"].items():
                dest = root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(body, encoding="utf-8")
            receipt = verify_gate.run_verify_gate(root, list(spec.test_cmd), timeout_s=timeout_s)
        if not receipt["ok"]:
            raise RuntimeError(f"verify_gate failed: {receipt['blockers']}")
        return {**state, "verify_receipt": receipt}

    def _qa_review(state: dict[str, Any]) -> dict[str, Any]:
        diff = pr_worker.build_unified_diff(state["files"])
        if len(diff) > pr_worker.MAX_REVIEW_DIFF_CHARS:
            raise pr_worker.PolicyError(f"diff too large ({len(diff)} chars)")
        prompt = (
            "Independent cross-family QA + Bloat Veto review.\n"
            "Reply VERDICT: APPROVE + BLOCKS: none, or VERDICT: REQUEST_CHANGES.\n\n"
            f"=== VERIFY RECEIPT ===\n{state['verify_receipt']['counts']}\n\n=== DIFF ===\n{diff}\n"
        )
        res = call_fn(qa_lane[0], qa_lane[1], qa_lane[2], prompt, state["_op_key"], job_prefix="qar")
        if res.state != "done":
            raise broker.BrokerError(f"QA review failed: state={res.state}")
        ok, notes = pr_worker.parse_review_verdict(res.answer)
        if not ok:
            raise RuntimeError(f"QA review requested changes: {notes[:500]}")
        eligible, reasons = pr_worker.evaluate_auto_merge_policy(
            state["files"],
            test_ok=True,
            review_approved=True,
            author_client=code_lane[0],
            reviewer_client=qa_lane[0],
            protected_globs=protected,
            risk_tier="high" if kernel_locked else spec.risk_tier,
        )
        out = {
            **state,
            "qa_call": res.call_id,
            "qa_approved": True,
            "kernel_human_only": kernel_locked,
            "auto_merge_eligible": eligible,
            "auto_merge_reasons": reasons,
        }
        if publish_pr_fn is not None:
            out["pr"] = publish_pr_fn(spec, state["files"], eligible)
        return out

    return [
        durable_flow.StepSpec("author_locked_oracles", _author_oracles),
        durable_flow.StepSpec("implement_story", _implement),
        durable_flow.StepSpec("deterministic_verify_gate", _verify),
        durable_flow.StepSpec("cross_family_qa_and_gate", _qa_review),
    ]


def load_story_spec(path: Path) -> StorySpec:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return StorySpec(
        story_id=str(data["story_id"]),
        title=str(data["title"]),
        body=str(data["body"]),
        repo=str(data["repo"]),
        risk_tier=str(data.get("risk_tier", "low")),
        kernel_human_only=bool(data.get("kernel_human_only", False)),
        protected_globs=tuple(data.get("protected_globs", (".github/**",))),
        test_cmd=tuple(data.get("test_cmd", ("python3", "-W", "error", "-m", "unittest", "discover", "-s", "tests", "-v"))),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Execute one Story end-to-end through the SovWorks durable spine")
    ap.add_argument("--story-json", required=True, help="Path to Story JSON spec")
    ap.add_argument("--db", required=True, help="Path to SQLite WAL durable workflow DB")
    ap.add_argument("--repo-dir", help="Optional local repository checkout to overlay during verify_gate")
    ap.add_argument("--run-id", help="Optional explicit run_id for crash-resume")
    ap.add_argument("--out-json", help="Optional output file for structured receipt JSON")
    args = ap.parse_args(argv)
    spec = load_story_spec(Path(args.story_json))
    store = durable_flow.DurableStore(Path(args.db))
    steps = build_story_steps(spec, repo_dir=Path(args.repo_dir) if args.repo_dir else None)
    rid = args.run_id or f"story-{spec.story_id}"
    out = store.run_workflow(rid, "story-runner", f"story:{spec.story_id}", {"story_id": spec.story_id}, steps)
    summary = {
        "run_id": rid,
        "story_id": spec.story_id,
        "repo": spec.repo,
        "qa_approved": out["qa_approved"],
        "auto_merge_eligible": out["auto_merge_eligible"],
        "auto_merge_reasons": out["auto_merge_reasons"],
        "files": sorted(out["files"].keys()),
        "verify_counts": out["verify_receipt"]["counts"],
        "oracle_call": out["oracle_call"],
        "code_call": out["code_call"],
        "qa_call": out["qa_call"],
    }
    if args.out_json:
        Path(args.out_json).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
