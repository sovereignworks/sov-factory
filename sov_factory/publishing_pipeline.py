"""Example composable pipeline on durable_flow: Publishing chapter workflow."""
from __future__ import annotations

import hashlib
import re
from typing import Any

from sov_factory import broker, durable_flow, pr_worker

DUP_WORD_RE = re.compile(r"\b([A-Za-z]+)\s+\1\b", re.IGNORECASE)
MIDLINE_DOUBLE_SPACE_RE = re.compile(r"(?<=\S) {2,}(?=\S)")


def deterministic_lint_chapter(state: dict[str, Any]) -> dict[str, Any]:
    """Step 1 (0 LLM tokens): deterministic typography & repeated-word check preserving Markdown structure."""
    text = str(state["markdown"])
    dups = DUP_WORD_RE.findall(text)
    in_fence = False
    fixed_lines = []
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            fixed_lines.append(line)
        elif in_fence or line.startswith(("    ", "\t")):
            fixed_lines.append(line)
        else:
            fixed_lines.append(MIDLINE_DOUBLE_SPACE_RE.sub(" ", line))
    cleaned = "\n".join(fixed_lines).rstrip("\n") + "\n"
    return {
        **state,
        "cleaned_markdown": cleaned,
        "lint_issues": [f"repeated_word:{w.lower()}" for w in dups],
    }


def make_copyedit_step(call_fn=broker.call) -> durable_flow.StepSpec:
    """Step 2 (grunt lane): line copyedit preserving author voice."""
    def _run(state: dict[str, Any]) -> dict[str, Any]:
        lane = broker.pick_best_lane("grunt")
        prompt = (
            "Copyedit the chapter below for grammar and clarity without changing plot or voice. "
            "Return ONLY the edited markdown.\n\n"
            f"Lint notes: {state.get('lint_issues', [])}\n\n"
            f"{state['cleaned_markdown']}"
        )
        op_key = state.get("_op_key") or f"pub-ce-{state['chapter_id']}"
        res = call_fn(lane[0], lane[1], lane[2], prompt, op_key, job_prefix="pubce")
        if res.state != "done" or not res.answer.strip():
            raise broker.BrokerError(f"copyedit failed: state={res.state}")
        return {**state, "edited_markdown": res.answer, "copyedit_client": lane[0], "copyedit_call": res.call_id}
    return durable_flow.StepSpec("copyedit", _run)


def make_continuity_review_step(call_fn=broker.call) -> durable_flow.StepSpec:
    """Step 3 (different-family frontier reviewer): enforces VERDICT: APPROVE + BLOCKS: none."""
    def _run(state: dict[str, Any]) -> dict[str, Any]:
        excl = broker.family_of(state["copyedit_client"])
        lane = broker.pick_best_lane("review", exclude_family=excl)
        prompt = (
            "Review this copyedited chapter for continuity errors, unintended meaning shifts, or broken markdown.\n"
            "Answer with:\nVERDICT: APPROVE\nor\nVERDICT: REQUEST_CHANGES\nBLOCKS: none (or numbered list)\n\n"
            f"=== ORIGINAL ===\n{state['cleaned_markdown']}\n\n=== EDITED ===\n{state['edited_markdown']}"
        )
        op_key = state.get("_op_key") or f"pub-rev-{state['chapter_id']}"
        res = call_fn(lane[0], lane[1], lane[2], prompt, op_key, job_prefix="pubrv")
        if res.state != "done":
            raise broker.BrokerError(f"continuity review failed: state={res.state}")
        approved, _ = pr_worker.parse_review_verdict(res.answer)
        if not approved:
            raise RuntimeError(f"continuity_review rejected chapter: {res.answer[:300]}")
        return {
            **state,
            "review_approved": True,
            "review_notes": res.answer,
            "review_client": lane[0],
            "review_call": res.call_id,
        }
    return durable_flow.StepSpec("continuity_review", _run)


def deterministic_package_manifest(state: dict[str, Any]) -> dict[str, Any]:
    """Step 4 (durable content-bound human-approval gate + 0-token manifest packaging)."""
    if not state.get("review_approved"):
        raise RuntimeError("refusing to package chapter without passing continuity_review")
    body = state["edited_markdown"].encode("utf-8")
    return {
        **state,
        "epub_ready": True,
        "chapter_sha256": hashlib.sha256(body).hexdigest(),
        "word_count": len(state["edited_markdown"].split()),
    }


def build_steps(call_fn=broker.call) -> list[durable_flow.StepSpec]:
    return [
        durable_flow.StepSpec("lint", deterministic_lint_chapter),
        make_copyedit_step(call_fn=call_fn),
        make_continuity_review_step(call_fn=call_fn),
        durable_flow.StepSpec("package_manifest", deterministic_package_manifest, requires_approval=True),
    ]
