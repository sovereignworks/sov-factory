"""Mechanical anti-bloat & anti-golf gate: LOC ceilings + AST brevity/complexity checks."""
from __future__ import annotations

import argparse
import ast
import io
from pathlib import Path
import sys
import tokenize

SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules", ".pytest_cache", "dist", "build"})
SOURCE_EXTS = frozenset({".py", ".sh", ".sql", ".yml", ".yaml", ".toml"})
_BRANCH_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.With, ast.AsyncWith, ast.Assert, ast.IfExp, ast.comprehension)


def _own_scope_complexity(fn: ast.AST) -> int:
    """Count cyclomatic branches inside fn excluding nested function/class definitions."""
    total = 1
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, _BRANCH_NODES):
            total += 1
        elif isinstance(node, ast.BoolOp):
            total += len(node.values) - 1
        stack.extend(ast.iter_child_nodes(node))
    return total


def _own_scope_lines(fn: ast.AST) -> int:
    """Measure function line span excluding nested class/function bodies at any depth."""
    start = getattr(fn, "lineno", 0)
    end = getattr(fn, "end_lineno", start) or start
    span = end - start + 1
    nested = 0
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            cs = getattr(node, "lineno", 0)
            ce = getattr(node, "end_lineno", cs) or cs
            nested += max(0, ce - cs + 1)
            continue
        stack.extend(ast.iter_child_nodes(node))
    return max(1, span - nested)


def inspect_python_ast(
    raw_bytes: bytes,
    rel_str: str,
    *,
    forbid_semicolons: bool = True,
    max_func_lines: int | None = None,
    max_complexity: int | None = None,
) -> tuple[list[str], int, int]:
    """Check Python source for semicolon cramming and optional function size/complexity caps."""
    violations: list[str] = []
    max_fn_seen = 0
    max_cc_seen = 0
    if b"\x00" in raw_bytes:
        return [f"invalid python (NUL byte): {rel_str}"], 0, 0
    if forbid_semicolons:
        try:
            for tok in tokenize.tokenize(io.BytesIO(raw_bytes).readline):
                if tok.type == tokenize.OP and tok.string == ";":
                    violations.append(f"semicolon cramming forbidden: {rel_str}:{tok.start[0]}")
        except (tokenize.TokenError, SyntaxError, IndentationError, UnicodeDecodeError):
            violations.append(f"unparseable python token stream: {rel_str}")
            return violations, 0, 0
    try:
        tree = ast.parse(raw_bytes.decode("utf-8"), filename=rel_str)
    except (SyntaxError, ValueError, UnicodeDecodeError):
        violations.append(f"unparseable python syntax: {rel_str}")
        return violations, 0, 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_lines = _own_scope_lines(node)
            cc = _own_scope_complexity(node)
            max_fn_seen = max(max_fn_seen, fn_lines)
            max_cc_seen = max(max_cc_seen, cc)
            if max_func_lines is not None and fn_lines > max_func_lines:
                violations.append(f"function too long: {rel_str}:{node.name} has {fn_lines} lines (limit {max_func_lines})")
            if max_complexity is not None and cc > max_complexity:
                violations.append(f"function too complex: {rel_str}:{node.name} has complexity {cc} (limit {max_complexity})")
    return violations, max_fn_seen, max_cc_seen


def check_tree(
    root: Path,
    *,
    max_file_lines: int = 500,
    max_total_src_lines: int = 3000,
    max_total_test_lines: int = 2000,
    forbid_semicolons: bool = True,
    max_func_lines: int | None = None,
    max_complexity: int | None = None,
) -> dict:
    """Scan root and return line counts plus any anti-bloat or anti-golf violations."""
    violations: list[str] = []
    src_total = 0
    test_total = 0
    file_counts: dict[str, int] = {}
    max_fn_seen = 0
    max_cc_seen = 0

    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if set(rel.parts) & SKIP_DIRS:
            continue
        if p.suffix.lower() not in SOURCE_EXTS:
            continue
        raw = p.read_bytes()
        lines = raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0)
        rel_str = rel.as_posix()
        file_counts[rel_str] = lines
        is_test = "tests" in rel.parts or p.name.startswith("test_")
        if is_test:
            test_total += lines
        else:
            src_total += lines
        if lines > max_file_lines:
            violations.append(f"file too large: {rel_str} has {lines} lines (limit {max_file_lines})")
        if p.suffix.lower() == ".py" and not is_test:
            py_v, fn_seen, cc_seen = inspect_python_ast(
                raw,
                rel_str,
                forbid_semicolons=forbid_semicolons,
                max_func_lines=max_func_lines,
                max_complexity=max_complexity,
            )
            violations.extend(py_v)
            max_fn_seen = max(max_fn_seen, fn_seen)
            max_cc_seen = max(max_cc_seen, cc_seen)

    if src_total > max_total_src_lines:
        violations.append(f"total source lines {src_total} exceeds ceiling {max_total_src_lines}")
    if test_total > max_total_test_lines:
        violations.append(f"total test lines {test_total} exceeds ceiling {max_total_test_lines}")

    return {
        "ok": not violations,
        "src_lines": src_total,
        "test_lines": test_total,
        "file_count": len(file_counts),
        "max_func_lines_seen": max_fn_seen,
        "max_complexity_seen": max_cc_seen,
        "violations": violations,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Enforce per-file, repo-wide, and AST anti-bloat ceilings")
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("--max-file-lines", type=int, default=500)
    ap.add_argument("--max-src-lines", type=int, default=3000)
    ap.add_argument("--max-test-lines", type=int, default=2000)
    ap.add_argument("--allow-semicolons", action="store_true")
    ap.add_argument("--max-func-lines", type=int, default=None)
    ap.add_argument("--max-complexity", type=int, default=None)
    args = ap.parse_args(argv)
    res = check_tree(
        Path(args.root),
        max_file_lines=args.max_file_lines,
        max_total_src_lines=args.max_src_lines,
        max_total_test_lines=args.max_test_lines,
        forbid_semicolons=not args.allow_semicolons,
        max_func_lines=args.max_func_lines,
        max_complexity=args.max_complexity,
    )
    if res["ok"]:
        print(
            f"SIZE_GATE PASS: src={res['src_lines']}/{args.max_src_lines} "
            f"test={res['test_lines']}/{args.max_test_lines} files={res['file_count']} "
            f"(max_file={args.max_file_lines}, max_fn={res['max_func_lines_seen']}, max_cc={res['max_complexity_seen']})"
        )
        return 0
    print("SIZE_GATE FAIL:")
    for v in res["violations"]:
        print(f"  - {v}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
