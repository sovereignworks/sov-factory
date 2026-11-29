"""Mechanical anti-bloat gate: enforces per-file and total source LOC ceilings."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules", ".pytest_cache", "dist", "build"})
SOURCE_EXTS = frozenset({".py", ".sh", ".sql", ".yml", ".yaml", ".toml"})


def check_tree(
    root: Path,
    *,
    max_file_lines: int = 500,
    max_total_src_lines: int = 3000,
    max_total_test_lines: int = 2000,
) -> dict:
    """Scan root and return line counts plus any anti-bloat violations."""
    violations: list[str] = []
    src_total = 0
    test_total = 0
    file_counts: dict[str, int] = {}

    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if set(rel.parts) & SKIP_DIRS:
            continue
        if p.suffix.lower() not in SOURCE_EXTS:
            continue
        with p.open("rb") as fh:
            lines = sum(1 for _ in fh)
        rel_str = rel.as_posix()
        file_counts[rel_str] = lines
        is_test = "tests" in rel.parts or p.name.startswith("test_")
        if is_test:
            test_total += lines
        else:
            src_total += lines
        if lines > max_file_lines:
            violations.append(f"file too large: {rel_str} has {lines} lines (limit {max_file_lines})")

    if src_total > max_total_src_lines:
        violations.append(f"total source lines {src_total} exceeds ceiling {max_total_src_lines}")
    if test_total > max_total_test_lines:
        violations.append(f"total test lines {test_total} exceeds ceiling {max_total_test_lines}")

    return {
        "ok": not violations,
        "src_lines": src_total,
        "test_lines": test_total,
        "file_count": len(file_counts),
        "violations": violations,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Enforce per-file and repo-wide anti-bloat line ceilings")
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("--max-file-lines", type=int, default=500)
    ap.add_argument("--max-src-lines", type=int, default=3000)
    ap.add_argument("--max-test-lines", type=int, default=2000)
    args = ap.parse_args(argv)
    res = check_tree(
        Path(args.root),
        max_file_lines=args.max_file_lines,
        max_total_src_lines=args.max_src_lines,
        max_total_test_lines=args.max_test_lines,
    )
    if res["ok"]:
        print(
            f"SIZE_GATE PASS: src={res['src_lines']}/{args.max_src_lines} "
            f"test={res['test_lines']}/{args.max_test_lines} files={res['file_count']} "
            f"(max_file={args.max_file_lines})"
        )
        return 0
    print("SIZE_GATE FAIL:")
    for v in res["violations"]:
        print(f"  - {v}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
