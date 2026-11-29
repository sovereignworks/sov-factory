"""Karpathy-style 3-stage stateless LLM Council with blind cross-critique."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import time
from pathlib import Path

from sov_factory import broker

DEFAULT_SEATS = [
    ("codex", "openai-sub", "gpt-6-astra"),
    ("grok-build", "xai-sub", "grok-4.7"),
    ("agy", "google-sub", "gemini-4-neon-high"),
]
DEFAULT_CHAIRMAN = ("codex", "openai-sub", "gpt-6-astra")
LABELS = ["A", "B", "C", "D", "E"]


def validate_distinct_families(seats: list[tuple[str, str, str]]) -> None:
    if len(seats) < 2:
        raise broker.BrokerError("council requires at least 2 distinct vendor seats")
    fams = [broker.family_of(s[0]) for s in seats]
    if len(set(fams)) != len(fams):
        raise broker.BrokerError(f"council seats must be distinct vendor families; got {fams}")


def stage1_prompt(question: str, context: str = "") -> str:
    parts = [
        "You are an independent seat on an engineering architecture council.",
        "Give a sharp, pragmatic answer in <= 400 words covering:",
        "1. Recommended approach",
        "2. Top 2 risks or failure modes",
        "3. Concrete first step",
        "",
        "=== QUESTION ===",
        question.strip(),
    ]
    if context.strip():
        parts += ["", "=== CONTEXT ===", context.strip()]
    return "\n".join(parts)


def stage2_critique_prompt(question: str, labeled_answers: list[tuple[str, str]]) -> str:
    blocks = []
    for label, ans in labeled_answers:
        blocks += [f"=== RESPONSE {label} ===", ans.strip(), ""]
    return "\n".join([
        "You are doing BLIND peer critique of anonymized council responses.",
        "Do NOT guess which model wrote which response.",
        "In <= 350 words:",
        "1. Rank the responses from strongest to weakest with 1-sentence reasons.",
        "2. Name the sharpest blind spot or failure mode missed across the responses.",
        "3. Note the strongest single idea worth keeping.",
        "",
        "=== QUESTION ===",
        question.strip(),
        "",
        *blocks,
    ])


def stage3_chairman_prompt(
    question: str,
    labeled_answers: list[tuple[str, str]],
    critiques: list[tuple[str, str]],
) -> str:
    ans_blocks = [f"=== RESPONSE {lbl} ===\n{ans.strip()}\n" for lbl, ans in labeled_answers]
    crit_blocks = [f"=== CRITIQUE BY SEAT {lbl} ===\n{c.strip()}\n" for lbl, c in critiques]
    return "\n".join([
        "You are Chairman of the architecture council.",
        "Synthesize the independent responses and blind cross-critiques into ONE crisp half-page decision memo (<= 450 words).",
        "Use EXACTLY these 5 headings:",
        "## 1. Recommended Decision",
        "## 2. Where All Seats Agree",
        "## 3. Sharpest Real Disagreements",
        "## 4. Top 3 Failure Modes Surfaced by Cross-Critique",
        "## 5. Questions Only a Human Maintainer Can Decide (max 3)",
        "",
        "=== QUESTION ===",
        question.strip(),
        "",
        *ans_blocks,
        "",
        *crit_blocks,
    ])


def run_council(
    question: str,
    context: str = "",
    seats: list[tuple[str, str, str]] = DEFAULT_SEATS,
    chairman: tuple[str, str, str] = DEFAULT_CHAIRMAN,
    call_fn=broker.call,
    run_id: str | None = None,
) -> dict:
    validate_distinct_families(seats)
    rid = run_id or f"ccl-{int(time.time())}"
    labels = LABELS[:len(seats)]

    p1 = stage1_prompt(question, context)
    s1_results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(seats)) as pool:
        futs = {
            pool.submit(
                call_fn, c, svc, m, p1, f"{rid}-s1-{lbl}", timeout_s=900, job_prefix=f"c1{lbl.lower()}"
            ): (lbl, c, svc, m)
            for lbl, (c, svc, m) in zip(labels, seats)
        }
        for fut in concurrent.futures.as_completed(futs):
            lbl, c, svc, m = futs[fut]
            res = fut.result()
            s1_results[lbl] = {"seat": f"{c}/{m}", "call_id": res.call_id, "state": res.state, "answer": res.answer}

    labeled_answers = [(lbl, s1_results[lbl]["answer"]) for lbl in labels if s1_results[lbl]["state"] == "done"]
    if len(labeled_answers) < 2:
        raise broker.BrokerError(f"fewer than 2 seats succeeded in Stage 1: {s1_results}")

    p2 = stage2_critique_prompt(question, labeled_answers)
    s2_results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(seats)) as pool:
        futs = {
            pool.submit(
                call_fn, c, svc, m, p2, f"{rid}-s2-{lbl}", timeout_s=900, job_prefix=f"c2{lbl.lower()}"
            ): (lbl, c, svc, m)
            for lbl, (c, svc, m) in zip(labels, seats)
        }
        for fut in concurrent.futures.as_completed(futs):
            lbl, c, svc, m = futs[fut]
            res = fut.result()
            s2_results[lbl] = {"seat": f"{c}/{m}", "call_id": res.call_id, "state": res.state, "critique": res.answer}

    critiques = [(lbl, s2_results[lbl]["critique"]) for lbl in labels if s2_results[lbl]["state"] == "done"]

    p3 = stage3_chairman_prompt(question, labeled_answers, critiques)
    ch_res = call_fn(
        chairman[0], chairman[1], chairman[2], p3, f"{rid}-s3-chair", timeout_s=900, job_prefix="c3ch"
    )
    return {
        "run_id": rid,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "question": question,
        "seats": {lbl: s1_results[lbl] for lbl in labels},
        "critiques": {lbl: s2_results[lbl] for lbl in labels},
        "chairman": {
            "seat": f"{chairman[0]}/{chairman[2]}",
            "call_id": ch_res.call_id,
            "state": ch_res.state,
            "synthesis": ch_res.answer,
        },
    }


def format_markdown(out: dict) -> str:
    lines = [
        f"# Council Synthesis (`{out['run_id']}`, {out['at']})",
        "",
        f"**Question:** {out['question'].strip()}",
        f"**Chairman:** `{out['chairman']['seat']}` (`{out['chairman']['call_id']}`)",
        "**Seats (anonymized during Stage 2):** "
        + ", ".join(f"{k}=`{v['seat']}` (`{v['call_id']}`)" for k, v in out["seats"].items()),
        "",
        "---",
        "",
        out["chairman"]["synthesis"].strip(),
        "",
        "---",
        "",
        "<details><summary>Stage 1 & Stage 2 Raw Transcript</summary>",
        "",
    ]
    for k, v in out["seats"].items():
        lines += [f"### Seat {k} (`{v['seat']}`)", "", v["answer"].strip(), ""]
    for k, v in out["critiques"].items():
        lines += [f"### Blind Critique by Seat {k} (`{v['seat']}`)", "", v["critique"].strip(), ""]
    lines.append("</details>")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Karpathy-style 3-stage stateless LLM Council")
    ap.add_argument("--question-file", required=True)
    ap.add_argument("--context-file")
    ap.add_argument("--out-md", required=True)
    ap.add_argument("--out-json")
    args = ap.parse_args(argv)
    q = Path(args.question_file).read_text(encoding="utf-8")
    ctx = Path(args.context_file).read_text(encoding="utf-8") if args.context_file else ""
    out = run_council(q, ctx)
    Path(args.out_md).write_text(format_markdown(out), encoding="utf-8")
    if args.out_json:
        Path(args.out_json).write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(out["chairman"]["synthesis"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
