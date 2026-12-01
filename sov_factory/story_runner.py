"""Manual 1-Story deterministic CLI runner on durable_flow with 4-bucket cross-family rotation."""
from __future__ import annotations

import argparse
import json
import posixpath
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from sov_factory import broker, durable_flow, pr_worker, verify_gate

DEFAULT_KERNEL_REPOS = frozenset({"sovereignworks/sov-factory", "sov-factory"})
_MANDATORY_PROTECTED = (".github/**", "sov-program.toml", "gateway-checks/**", "sov_client/auth.py", "sov_client/server.py", "sov_client/redaction.py",
                        "sov_factory/size_gate.py", "sov_factory/scrub_gate.py", "sov_factory/systemd_deploy.py", "sov_factory/sprint_chain.py", "sov_factory/story_runner.py", "sov_factory/agile_sprint.py")
_VALID_RISK_TIERS = frozenset({"low", "medium", "high"})
_HOOK_BASENAMES = frozenset({"conftest.py", "sitecustomize.py", "usercustomize.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"})
_SHADOW_TOP_MODULES = frozenset(sys.stdlib_module_names) | frozenset({"pytest", "_pytest", "pluggy"})


def _registered_lanes() -> set[tuple[str, str, str]]:
    lanes: set[tuple[str, str, str]] = set(broker.DEFAULT_LANES)
    for grp in (*broker.ROLE_PREFERENCE.values(), *broker.BUCKETS.values()):
        lanes.update(grp)
    return lanes


def _is_test_or_hook_path(relpath: str) -> bool:
    norm = pr_worker.normalize_relpath(relpath).lower()
    parts = norm.split("/")
    base = posixpath.basename(norm)
    top = parts[0][:-3] if parts[0].endswith(".py") else parts[0]
    if base in _HOOK_BASENAMES or top in _SHADOW_TOP_MODULES or "tests" in parts or "test" in parts:
        return True
    return base.startswith("test_") or base.endswith("_test.py")


def _is_locked_oracle_test_path(relpath: str) -> bool:
    norm = pr_worker.normalize_relpath(relpath).lower()
    parts = norm.split("/")
    base = posixpath.basename(norm)
    return len(parts) >= 2 and parts[0] == "tests" and base.startswith("test_") and base.endswith(".py") and base not in _HOOK_BASENAMES


def _norm_repo(repo: str) -> str:
    low = (repo or "").strip().lower().rstrip("/")
    while low.endswith(".git"):
        low = low[:-4].rstrip("/")
    return low


def _is_kernel_repo(repo: str, kernel_repos: frozenset[str] = DEFAULT_KERNEL_REPOS) -> bool:
    low = _norm_repo(repo)
    if not low or any(ch.isspace() for ch in low):
        return True
    allowed_set = {_norm_repo(r) for r in kernel_repos}
    return low in allowed_set or low.endswith("/sov-factory")


def _validate_lane(lane: object, label: str) -> tuple[str, str, str]:
    if not isinstance(lane, tuple) or len(lane) != 3:
        raise broker.BrokerError(f"invalid {label}: must be a 3-tuple of strings")
    c, s, m = lane
    broker.validate_arg(f"{label}.client", c)
    broker.validate_arg(f"{label}.service", s)
    broker.validate_arg(f"{label}.model", m)
    broker.family_of(c)
    if (c, s, m) not in _registered_lanes():
        raise broker.BrokerError(f"unregistered {label} lane: {(c, s, m)!r}")
    return (c, s, m)


def resolve_story_lanes(
    *,
    oracle_lane: tuple[str, str, str] | None = None,
    code_lane: tuple[str, str, str] | None = None,
    qa_lane: tuple[str, str, str] | None = None,
    rotation_index: int = 0,
    capacity: dict | None = None,
    utc_hour: int | None = None,
    quiet_windows_utc: dict[str, tuple[int, int]] | None = None,
) -> tuple[tuple[str, str, str], tuple[str, str, str], tuple[str, str, str]]:
    if type(rotation_index) is not int or rotation_index < 0:
        raise broker.BrokerError(f"invalid rotation_index: {rotation_index!r}")
    orc = _validate_lane(oracle_lane, "oracle_lane") if oracle_lane is not None else None
    code = _validate_lane(code_lane, "code_lane") if code_lane is not None else None
    qa = _validate_lane(qa_lane, "qa_lane") if qa_lane is not None else None
    kw = dict(capacity=capacity, utc_hour=utc_hour, quiet_windows_utc=quiet_windows_utc)
    if code is None and qa is None:
        coding, review = broker.BUCKETS["coding"], broker.BUCKETS["review"]
        c_off, r_off = rotation_index % len(coding), rotation_index % len(review)
        c_elig = broker._eligible_lanes(coding[c_off:] + coding[:c_off], **kw)
        r_elig = broker._eligible_lanes(review[r_off:] + review[:r_off], **kw)
        orc_fam = broker.family_of(orc[0]) if orc is not None else None
        for cand_c in c_elig:
            cf = broker.family_of(cand_c[0])
            if orc_fam is not None and cf == orc_fam:
                continue
            for cand_r in r_elig:
                if broker.family_of(cand_r[0]) != cf:
                    code, qa = cand_c, cand_r
                    break
            if code is not None:
                break
        if code is None or qa is None:
            raise broker.BrokerError("no cross-family story lane triple available")
    elif code is not None and qa is None:
        qa = broker.pick_bucket_lane("review", rotation_index=rotation_index, exclude_family=broker.family_of(code[0]), **kw)
    elif code is None and qa is not None:
        coding = broker.BUCKETS["coding"]
        c_off = rotation_index % len(coding)
        forbidden = {broker.family_of(qa[0])} | ({broker.family_of(orc[0])} if orc is not None else set())
        for cand_c in broker._eligible_lanes(coding[c_off:] + coding[:c_off], **kw):
            if broker.family_of(cand_c[0]) not in forbidden:
                code = cand_c
                break
        if code is None:
            raise broker.BrokerError("no eligible coding lane outside excluded families")
    if orc is None:
        orc = qa
    broker.ensure_different_family(code[0], orc[0])
    broker.ensure_different_family(code[0], qa[0])
    return (orc, code, qa)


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
    oracle_lane: tuple[str, str, str] | None = None,
    code_lane: tuple[str, str, str] | None = None,
    qa_lane: tuple[str, str, str] | None = None,
    rotation_index: int = 0,
    capacity: dict | None = None,
    utc_hour: int | None = None,
    quiet_windows_utc: dict[str, tuple[int, int]] | None = None,
    call_fn: Callable = broker.call,
    publish_pr_fn: Callable[[StorySpec, dict[str, str], bool], dict[str, Any]] | None = None,
    kernel_repos: frozenset[str] = DEFAULT_KERNEL_REPOS,
    timeout_s: int = 120,
) -> list[durable_flow.StepSpec]:
    """Execute one Story: locked oracles -> different-family code -> verify_gate -> QA -> auto-merge gate."""
    orc, code, qa = resolve_story_lanes(
        oracle_lane=oracle_lane, code_lane=code_lane, qa_lane=qa_lane,
        rotation_index=rotation_index, capacity=capacity, utc_hour=utc_hour, quiet_windows_utc=quiet_windows_utc,
    )
    protected = list(dict.fromkeys([*_MANDATORY_PROTECTED, *spec.protected_globs]))
    kernel_locked = spec.kernel_human_only or _is_kernel_repo(spec.repo, kernel_repos)
    risk = spec.risk_tier if spec.risk_tier in _VALID_RISK_TIERS else "high"

    def _author_oracles(state: dict[str, Any]) -> dict[str, Any]:
        prompt = (
            "Write ONLY locked adversarial unit tests under tests/test_*.py (<= 260 lines, stdlib-only) BEFORE implementation.\n"
            "Return ONLY file blocks formatted strictly as:\n=== FILE: tests/test_example_locked.py ===\n<python code>\n=== END FILE ===\n\n"
            f"Story {spec.story_id}: {spec.title}\n{spec.body}\n"
        )
        res = call_fn(orc[0], orc[1], orc[2], prompt, state["_op_key"], job_prefix="orc")
        if res.state != "done":
            raise broker.BrokerError(f"oracle author failed: state={res.state}")
        oracle_files = pr_worker.parse_file_blocks(res.answer, protected)
        if not oracle_files:
            raise pr_worker.PolicyError("oracle lane produced no locked test files")
        bad_oracles = [p for p in oracle_files if not _is_locked_oracle_test_path(p)]
        if bad_oracles:
            raise pr_worker.PolicyError(f"oracle lane may only write tests/test_*.py files; refused: {bad_oracles}")
        return {**state, "oracle_files": oracle_files, "oracle_call": res.call_id, "oracle_lane": list(orc)}

    def _implement(state: dict[str, Any]) -> dict[str, Any]:
        persisted_orc = state.get("oracle_lane")
        if isinstance(persisted_orc, (list, tuple)) and len(persisted_orc) == 3:
            broker.ensure_different_family(code[0], str(persisted_orc[0]))
        locked_blob = "\n\n".join(f"=== LOCKED TEST: {k} ===\n{v}" for k, v in sorted(state["oracle_files"].items()))
        prompt = (
            "Implement minimal, stdlib-only production code to pass ALL locked tests below.\n"
            "Do NOT modify or emit any test files or test hooks (conftest.py, sitecustomize.py, unittest.py, etc.).\n"
            "Return ONLY source file blocks:\n=== FILE: path/to/module.py ===\n<code...>\n=== END FILE ===\n\n"
            f"Story {spec.story_id}: {spec.title}\n{spec.body}\n\n{locked_blob}\n"
        )
        res = call_fn(code[0], code[1], code[2], prompt, state["_op_key"], job_prefix="cod")
        if res.state != "done":
            raise broker.BrokerError(f"coder failed: state={res.state}")
        src_files = pr_worker.parse_file_blocks(res.answer, protected)
        if not src_files:
            raise pr_worker.PolicyError("coding lane produced no source files")
        bad_src = [p for p in src_files if _is_test_or_hook_path(p)]
        if bad_src:
            raise pr_worker.PolicyError(f"coding lane may not touch tests or test hooks; refused: {bad_src}")
        return {**state, "files": {**src_files, **state["oracle_files"]}, "code_call": res.call_id, "code_lane": list(code)}

    def _verify(state: dict[str, Any]) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="sov-story-") as td:
            root = Path(td).resolve()
            if repo_dir is not None:
                shutil.copytree(repo_dir, root, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git", "__pycache__"))
            for rel, content in state["files"].items():
                dest = (root / pr_worker.normalize_relpath(rel)).resolve()
                if not dest.is_relative_to(root):
                    raise pr_worker.PolicyError(f"path escapes verification sandbox: {rel!r}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
            receipt = verify_gate.run_verify_gate(root, list(spec.test_cmd), timeout_s=timeout_s)
        if not receipt["ok"]:
            raise RuntimeError(f"verify_gate failed: {receipt['blockers']}")
        return {**state, "verify_receipt": receipt}

    def _qa_review(state: dict[str, Any]) -> dict[str, Any]:
        persisted_code = state.get("code_lane")
        actual_code = str(persisted_code[0]) if isinstance(persisted_code, (list, tuple)) and len(persisted_code) == 3 else code[0]
        broker.ensure_different_family(actual_code, qa[0])
        diff = pr_worker.build_unified_diff(state["files"])
        if len(diff) > pr_worker.MAX_REVIEW_DIFF_CHARS:
            raise pr_worker.PolicyError(f"diff too large ({len(diff)} chars)")
        prompt = (
            "Independent cross-family QA + Bloat Veto review.\n"
            "Reply VERDICT: APPROVE + BLOCKS: none, or VERDICT: REQUEST_CHANGES.\n\n"
            f"=== VERIFY RECEIPT ===\n{state['verify_receipt']['counts']}\n\n=== DIFF ===\n{diff}\n"
        )
        res = call_fn(qa[0], qa[1], qa[2], prompt, state["_op_key"], job_prefix="qar")
        if res.state != "done":
            raise broker.BrokerError(f"QA review failed: state={res.state}")
        ok, notes = pr_worker.parse_review_verdict(res.answer)
        if not ok:
            raise RuntimeError(f"QA review requested changes: {notes[:500]}")
        eligible, reasons = pr_worker.evaluate_auto_merge_policy(
            state["files"], test_ok=True, review_approved=True, author_client=actual_code,
            reviewer_client=qa[0], protected_globs=protected, risk_tier="high" if kernel_locked else risk,
        )
        out = {
            **state, "qa_call": res.call_id, "qa_lane": list(qa),
            "lanes": {"oracle": state.get("oracle_lane", list(orc)), "code": state.get("code_lane", list(code)), "qa": list(qa)},
            "qa_approved": True, "kernel_human_only": kernel_locked, "auto_merge_eligible": eligible, "auto_merge_reasons": reasons,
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


def _req_str(data: dict, key: str) -> str:
    val = data.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"story spec field {key!r} must be a non-empty string")
    return val.strip()


def _str_list(data: dict, key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if key not in data or data[key] is None:
        return default
    val = data[key]
    if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
        raise ValueError(f"story spec field {key!r} must be a list of non-empty strings")
    return tuple(val)


def load_story_spec(path: Path) -> StorySpec:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("story spec must be a JSON object")
    risk = data.get("risk_tier", "low")
    if not isinstance(risk, str) or risk not in _VALID_RISK_TIERS:
        raise ValueError(f"invalid risk_tier: {risk!r}")
    kh = data.get("kernel_human_only", False)
    if type(kh) is not bool:
        raise ValueError("kernel_human_only must be bool")
    globs = tuple(dict.fromkeys([*_MANDATORY_PROTECTED, *_str_list(data, "protected_globs", _MANDATORY_PROTECTED)]))
    cmd = _str_list(data, "test_cmd", ("python3", "-W", "error", "-m", "unittest", "discover", "-s", "tests", "-v"))
    if not cmd:
        raise ValueError("test_cmd must be non-empty")
    return StorySpec(_req_str(data, "story_id"), _req_str(data, "title"), _req_str(data, "body"), _req_str(data, "repo"), risk, kh, globs, cmd)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Execute one Story end-to-end through the SovWorks durable spine")
    ap.add_argument("--story-json", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--repo-dir")
    ap.add_argument("--run-id")
    ap.add_argument("--rotation-index", type=int, default=0)
    ap.add_argument("--out-json")
    args = ap.parse_args(argv)
    spec = load_story_spec(Path(args.story_json))
    orc, code, qa = resolve_story_lanes(rotation_index=args.rotation_index)
    store = durable_flow.DurableStore(Path(args.db))
    steps = build_story_steps(spec, repo_dir=Path(args.repo_dir) if args.repo_dir else None, oracle_lane=orc, code_lane=code, qa_lane=qa)
    rid = args.run_id or f"story-{spec.story_id}"
    out = store.run_workflow(rid, "story-runner", f"story:{spec.story_id}", {"story_id": spec.story_id}, steps)
    summary = {
        "run_id": rid, "story_id": spec.story_id, "repo": spec.repo, "lanes": out["lanes"],
        "qa_approved": out["qa_approved"], "auto_merge_eligible": out["auto_merge_eligible"],
        "auto_merge_reasons": out["auto_merge_reasons"], "files": sorted(out["files"].keys()),
        "verify_counts": out["verify_receipt"]["counts"], "oracle_call": out["oracle_call"],
        "code_call": out["code_call"], "qa_call": out["qa_call"],
    }
    if args.out_json:
        Path(args.out_json).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
