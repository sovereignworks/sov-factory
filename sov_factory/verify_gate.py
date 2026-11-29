"""Deterministic verification gate: parallel timeout tests, scrub, size, and skip/fail ratchet."""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from sov_factory import scrub_gate, size_gate

UNITTEST_RAN_RE = re.compile(r"Ran\s+(?P<ran>\d+)\s+test")
ZERO_TEST_MARKERS = ("Ran 0 tests", "NO TESTS RAN", "collected 0 items", "no tests ran")


def _to_text(val: str | bytes | None) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return val


def parse_test_counts(output: str, returncode: int) -> dict[str, int]:
    """Extract (passed, failed, skipped) counts conservatively from pytest or unittest output."""
    passed = failed = skipped = 0
    for line in reversed(output.splitlines()):
        low = line.lower()
        if "passed" in low or "failed" in low or "skipped" in low:
            mp = re.search(r"(\d+)\s+passed", low)
            mf = re.search(r"(\d+)\s+failed", low)
            ms = re.search(r"(\d+)\s+skipped", low)
            if mp or mf or ms:
                passed = int(mp.group(1)) if mp else 0
                failed = int(mf.group(1)) if mf else 0
                skipped = int(ms.group(1)) if ms else 0
                return {"passed": passed, "failed": failed, "skipped": skipped}
    m = UNITTEST_RAN_RE.search(output)
    if m:
        ran = int(m.group("ran"))
        ms = re.search(r"skipped=(\d+)", output)
        mf = re.search(r"failures=(\d+)", output)
        me = re.search(r"errors=(\d+)", output)
        skipped = int(ms.group(1)) if ms else 0
        failed = (int(mf.group(1)) if mf else 0) + (int(me.group(1)) if me else 0)
        if returncode != 0 and failed == 0:
            failed = max(1, ran - skipped)
        passed = max(0, ran - failed - skipped)
    return {"passed": passed, "failed": failed, "skipped": skipped}


def check_ratchet(
    counts: dict[str, int],
    *,
    baseline_failed: int = 0,
    baseline_skipped: int = 0,
) -> list[str]:
    """Enforce zero-test guard and never allow failed or skipped counts to regress."""
    reasons: list[str] = []
    if counts["passed"] + counts["failed"] == 0:
        reasons.append("zero tests executed")
    if counts["failed"] > baseline_failed:
        reasons.append(f"failed tests increased: {counts['failed']} > baseline {baseline_failed}")
    if counts["skipped"] > baseline_skipped:
        reasons.append(f"skipped tests increased: {counts['skipped']} > baseline {baseline_skipped}")
    return reasons


def run_verify_gate(
    repo_dir: Path,
    test_cmd: list[str],
    *,
    timeout_s: int = 120,
    max_file_lines: int = 500,
    max_src_lines: int = 3000,
    max_test_lines: int = 2000,
    baseline_failed: int = 0,
    baseline_skipped: int = 0,
    extra_deny: list[str] | None = None,
) -> dict[str, Any]:
    """Run deterministic tests (scrubbed env + hard timeout), scrub_gate, size_gate, and ratchet."""
    root = Path(repo_dir)
    started = time.monotonic()
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    blockers: list[str] = []
    timed_out = False
    out = ""
    rc = 1
    try:
        proc = subprocess.run(test_cmd, cwd=str(root), capture_output=True, text=True, timeout=timeout_s, env=env)
        rc = proc.returncode
        out = (_to_text(proc.stdout) + "\n" + _to_text(proc.stderr)).strip()
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        out = (_to_text(exc.stdout) + "\n" + _to_text(exc.stderr)).strip()
        blockers.append(f"test command timed out after {timeout_s}s")

    duration_s = round(time.monotonic() - started, 3)
    counts = parse_test_counts(out, rc)
    if not timed_out:
        if rc != 0:
            blockers.append(f"test command exited with code {rc}")
        if any(m in out for m in ZERO_TEST_MARKERS):
            blockers.append("zero tests ran")
        blockers.extend(check_ratchet(counts, baseline_failed=baseline_failed, baseline_skipped=baseline_skipped))

    scrub_findings = scrub_gate.scan_tree(root, extra_deny_terms=extra_deny)
    if scrub_findings:
        blockers.append(f"scrub_gate found {len(scrub_findings)} leak(s)")

    size_res = size_gate.check_tree(
        root,
        max_file_lines=max_file_lines,
        max_total_src_lines=max_src_lines,
        max_total_test_lines=max_test_lines,
    )
    if not size_res["ok"]:
        blockers.extend(size_res["violations"])

    return {
        "ok": not blockers,
        "duration_s": duration_s,
        "timed_out": timed_out,
        "counts": counts,
        "scrub_findings": len(scrub_findings),
        "size": size_res,
        "blockers": blockers,
        "output_tail": out[-1500:],
    }
