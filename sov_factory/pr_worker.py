"""Universal multi-repo PR worker powered by durable_flow + broker + isolated test sandboxes."""
from __future__ import annotations

import difflib
import fnmatch
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from sov_factory import broker, durable_flow

MAX_REVIEW_DIFF_CHARS = 40_000
FILE_BLOCK_RE = re.compile(
    r"^===\s*FILE:\s*(?P<path>[^\n=]+?)\s*===\s*\n(?P<body>.*?)\n===\s*END FILE\s*===",
    re.MULTILINE | re.DOTALL,
)
ZERO_TEST_MARKERS = ("Ran 0 tests", "NO TESTS RAN", "collected 0 items", "no tests ran")


class PolicyError(RuntimeError):
    """Raised on safety/policy refusal (redacted output, protected path, path traversal)."""


def load_repo_policy(owner_repo: str, config_path: Path) -> dict:
    with open(config_path, "rb") as fh:
        data = tomllib.load(fh)
    repos = data.get("repos", {})
    if owner_repo not in repos:
        raise PolicyError(f"repo {owner_repo!r} not declared in {config_path}")
    return repos[owner_repo]


def normalize_relpath(raw: str) -> str:
    s = raw.strip().replace("\\", "/")
    if not s or s.startswith("/"):
        raise PolicyError(f"unsafe relative path refused: {raw!r}")
    norm = posixpath.normpath(s)
    if norm in ("", ".", "..") or norm.startswith(("../", "/")):
        raise PolicyError(f"unsafe relative path refused: {raw!r}")
    return norm


def check_protected(relpath: str, protected_globs: list[str], allow_protected: bool = False) -> None:
    if allow_protected:
        return
    low = relpath.lower()
    base = posixpath.basename(low)
    if base == ".env" or base.startswith(".env.") or base.startswith(".envrc"):
        raise PolicyError(f"protected env file refused: {relpath}")
    for pat in protected_globs:
        plow = pat.lower()
        if fnmatch.fnmatch(low, plow) or (plow.startswith("**/") and fnmatch.fnmatch(low, plow[3:])):
            raise PolicyError(f"protected path refused ({pat}): {relpath}")


def parse_file_blocks(answer: str, protected_globs: list[str], allow_protected: bool = False) -> dict[str, str]:
    redacted_marker = "[" + "REDACTED" + "]"
    if redacted_marker in answer:
        raise PolicyError("refusing authored answer containing redacted marker")
    files: dict[str, str] = {}
    for m in FILE_BLOCK_RE.finditer(answer):
        rel = normalize_relpath(m.group("path"))
        check_protected(rel, protected_globs, allow_protected=allow_protected)
        body = m.group("body").strip("\r\n")
        if body.startswith("```"):
            lines = body.splitlines()
            if len(lines) >= 2 and lines[-1].strip() == "```":
                body = "\n".join(lines[1:-1])
        if not body.endswith("\n"):
            body += "\n"
        files[rel] = body
    if not files:
        raise PolicyError("authored answer contained zero valid === FILE: ... === blocks")
    return files


def parse_review_verdict(answer: str) -> tuple[bool, str]:
    """Require an unambiguous VERDICT: APPROVE AND BLOCKS: none."""
    m = re.search(r"\bVERDICT:\s*(APPROVE|REQUEST_CHANGES)\s*(?:$|\n)", answer, re.IGNORECASE)
    if not m or m.group(1).upper() != "APPROVE":
        return False, answer
    b = re.search(r"\bBLOCKS:\s*([^\n]+)", answer, re.IGNORECASE)
    if b and not b.group(1).strip().lower().startswith("none"):
        return False, answer
    return True, answer


def build_unified_diff(files: dict[str, str], base_files: dict[str, str] | None = None) -> str:
    base_files = base_files or {}
    chunks = []
    for rel in sorted(files):
        old = base_files.get(rel, "").splitlines(keepends=True)
        new = files[rel].splitlines(keepends=True)
        diff = list(difflib.unified_diff(old, new, fromfile=f"a/{rel}", tofile=f"b/{rel}"))
        chunks.append("".join(diff))
    return "\n".join(chunks)


def _scrubbed_test_env() -> dict[str, str]:
    """Minimal environment for executing model-authored tests: ZERO secrets or credentials."""
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def run_tests_in_repo_sandbox(
    files: dict[str, str],
    test_cmd: list[str],
    repo_dir: Path | None = None,
    timeout_s: int = 180,
) -> tuple[bool, str]:
    """Run deterministic tests on an isolated copy of repo_dir overlaid with authored files."""
    with tempfile.TemporaryDirectory(prefix="sov-factory-sandbox-") as td:
        root = Path(td) / "repo"
        if repo_dir is not None and repo_dir.exists():
            shutil.copytree(
                repo_dir,
                root,
                ignore=shutil.ignore_patterns(".git", "__pycache__", ".venv", "node_modules"),
            )
        else:
            root.mkdir(parents=True, exist_ok=True)
        for rel, body in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
        proc = subprocess.run(
            test_cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=_scrubbed_test_env(),
        )
        out = (proc.stdout + "\n" + proc.stderr).strip()
        if proc.returncode != 0:
            return False, out
        if any(marker in out for marker in ZERO_TEST_MARKERS):
            return False, f"REFUSED: zero tests executed.\n{out}"
        return True, out


def build_pr_workflow_steps(
    test_cmd: list[str],
    protected_globs: list[str],
    repo_dir: Path | None = None,
    author_lane: tuple[str, str, str] = ("codex", "openai-sub", "gpt-6-astra"),
    reviewer_lane: tuple[str, str, str] | None = None,
    call_fn=broker.call,
) -> list[durable_flow.StepSpec]:
    """Build a durable 3-step PR delivery workflow: author -> sandbox_test -> different-family review."""
    rev = reviewer_lane or broker.pick_reviewer(author_lane[0])
    broker.ensure_different_family(author_lane[0], rev[0])

    def _author(state: dict[str, Any]) -> dict[str, Any]:
        prompt = (
            "Write minimal, well-tested files for the task below.\n"
            "Return ONLY file blocks formatted exactly as:\n"
            "=== FILE: relative/path.py ===\n<file contents>\n=== END FILE ===\n\n"
            f"Task: {state['task']}\n"
        )
        res = call_fn(author_lane[0], author_lane[1], author_lane[2], prompt, state["_op_key"], job_prefix="auth")
        if res.state != "done":
            raise broker.BrokerError(f"author failed: state={res.state}")
        files = parse_file_blocks(res.answer, protected_globs)
        return {**state, "files": files, "author_call": res.call_id, "author_client": author_lane[0]}

    def _sandbox_test(state: dict[str, Any]) -> dict[str, Any]:
        ok, out = run_tests_in_repo_sandbox(state["files"], test_cmd, repo_dir=repo_dir)
        if not ok:
            raise RuntimeError(f"sandbox tests failed:\n{out[:2000]}")
        return {**state, "test_ok": True, "test_output": out[-2000:]}

    def _review(state: dict[str, Any]) -> dict[str, Any]:
        diff = build_unified_diff(state["files"])
        if len(diff) > MAX_REVIEW_DIFF_CHARS:
            raise PolicyError(f"diff too large to review safely ({len(diff)} > {MAX_REVIEW_DIFF_CHARS})")
        prompt = (
            "Independently review this unified diff and test output for bugs, security issues, missing tests, or unnecessary bloat.\n"
            "BLOCK if this PR adds speculative abstractions, reimplements stdlib/OSS tooling, leaves dead compatibility shims, or could be written in half the code.\n"
            "Reply with:\nVERDICT: APPROVE\nor\nVERDICT: REQUEST_CHANGES\nBLOCKS: none (or numbered list)\n\n"
            f"=== DIFF ===\n{diff}\n\n=== TESTS ===\n{state['test_output']}"
        )
        res = call_fn(rev[0], rev[1], rev[2], prompt, state["_op_key"], job_prefix="rev")
        if res.state != "done":
            raise broker.BrokerError(f"review failed: state={res.state}")
        approved, notes = parse_review_verdict(res.answer)
        if not approved:
            raise RuntimeError(f"reviewer requested changes:\n{notes[:1000]}")
        return {**state, "review_approved": True, "review_notes": notes, "reviewer_call": res.call_id}

    return [
        durable_flow.StepSpec("author", _author),
        durable_flow.StepSpec("sandbox_test", _sandbox_test),
        durable_flow.StepSpec("different_family_review", _review),
    ]


def evaluate_auto_merge_policy(
    files: dict[str, str],
    *,
    test_ok: bool,
    review_approved: bool,
    author_client: str,
    reviewer_client: str,
    protected_globs: list[str],
    risk_tier: str = "low",
    max_files: int = 8,
    max_total_lines: int = 400,
    max_file_lines: int = 500,
    edited_existing_tests: bool = False,
) -> tuple[bool, list[str]]:
    """Evaluate the 6-gate auto-merge policy. Returns (eligible, reasons_blocked)."""
    reasons: list[str] = []
    if not test_ok:
        reasons.append("deterministic tests did not pass")
    if not review_approved:
        reasons.append("cross-family QA review not approved")
    try:
        broker.ensure_different_family(author_client, reviewer_client)
    except broker.BrokerError as exc:
        reasons.append(str(exc))
    if risk_tier not in ("low", "medium"):
        reasons.append(f"risk_tier={risk_tier!r} requires explicit human merge approval")
    if edited_existing_tests:
        reasons.append("modified or deleted existing locked tests (requires human approval)")
    if len(files) == 0 or len(files) > max_files:
        reasons.append(f"file count {len(files)} outside 1..{max_files}")
    total_lines = 0
    for rel, body in files.items():
        try:
            norm = normalize_relpath(rel)
            check_protected(norm, protected_globs, allow_protected=False)
        except PolicyError as exc:
            reasons.append(str(exc))
        n = body.count("\n") + (0 if body.endswith("\n") or not body else 1)
        total_lines += n
        if n > max_file_lines:
            reasons.append(f"file {rel} has {n} lines (limit {max_file_lines})")
    if total_lines > max_total_lines:
        reasons.append(f"PR size {total_lines} lines exceeds auto-merge cap {max_total_lines}")
    return (len(reasons) == 0), reasons
