#!/usr/bin/env python3
"""Fail-closed public-export scrub gate (prevents IP, secret, personal, or pricing leaks).

Built-in rules are 100% generic. Supply private hostnames/usernames locally via --extra-deny-file (gitignored).
Exit 0 = clean (0 findings). Exit 1 = findings detected (refuse publish).
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
from pathlib import Path

FORBIDDEN_FILE_GLOBS = (
    ".env", ".env.*", ".envrc", "*.pem", "*.key", "*.p12",
    "*.xlsx", "*.xls", "*.csv", "*pricing*", "*quote*", "*.sqlite", "*.db",
)

FORBIDDEN_CONTENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_ipv4", re.compile(r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")),
    ("tailscale_cgnat_ip", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("tailnet_domain", re.compile(r"\b[a-z0-9-]+\.ts\.net\b", re.IGNORECASE)),
    ("private_key_block", re.compile(r"BEGIN [A-Z0-9 ]*PRIVATE KEY")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|github_pat_[A-Za-z0-9_]{20,}")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("redacted_marker", re.compile(r"\[REDACTED\]")),
    ("email_address", re.compile(r"\b[A-Za-z0-9._%+-]+@(?!example\.com\b|users\.noreply\.github\.com\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
]

SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache"}


def scan_tree(root: Path, extra_deny_terms: list[str] | None = None) -> list[dict]:
    patterns = list(FORBIDDEN_CONTENT_PATTERNS)
    terms = [t.strip() for t in (extra_deny_terms or []) if t.strip() and not t.strip().startswith("#")]
    if terms:
        patterns.append(("custom_deny_term", re.compile(r"\b(?:" + "|".join(re.escape(t) for t in terms) + r")\b", re.IGNORECASE)))
    findings: list[dict] = []
    root = Path(root).resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(root).as_posix()
            low_name, low_rel = fname.lower(), rel.lower()
            for glob in FORBIDDEN_FILE_GLOBS:
                if fnmatch.fnmatch(low_name, glob) or fnmatch.fnmatch(low_rel, glob):
                    findings.append({"path": rel, "line": 0, "rule": f"forbidden_file:{glob}", "excerpt": fname})
            raw = fpath.read_bytes()
            if b"\x00" in raw:
                continue
            for lineno, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), start=1):
                for rule, pat in patterns:
                    m = pat.search(line)
                    if m:
                        findings.append({"path": rel, "line": lineno, "rule": rule, "excerpt": m.group(0)[:60]})
    return findings


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Fail-closed public-export scrub gate")
    ap.add_argument("directory", help="Directory tree to audit")
    ap.add_argument("--extra-deny-file", help="Optional local gitignored file of extra forbidden terms")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    extra = Path(args.extra_deny_file).read_text(encoding="utf-8").splitlines() if args.extra_deny_file else None
    findings = scan_tree(Path(args.directory), extra_deny_terms=extra)
    if args.json:
        print(json.dumps({"ok": len(findings) == 0, "count": len(findings), "findings": findings}, indent=2))
    elif not findings:
        print(f"SCRUB_GATE PASS: 0 findings in {args.directory}")
    else:
        print(f"SCRUB_GATE FAIL: {len(findings)} finding(s) in {args.directory}")
        for f in findings[:50]:
            print(f"  {f['path']}:{f['line']} [{f['rule']}] {f['excerpt']}")
    return 0 if not findings else 1


if __name__ == "__main__":
    sys.exit(main())
