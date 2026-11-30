"""Mechanical anti-bloat & anti-golf gate: LOC ceilings + AST brevity/complexity checks."""
from __future__ import annotations

import argparse
import ast
import io
from pathlib import Path
import sys
import tokenize
import tomllib

SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules", ".pytest_cache", "dist", "build"})
SOURCE_EXTS = frozenset({".py", ".sh", ".sql", ".yml", ".yaml", ".toml"})
_BRANCH_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.With, ast.AsyncWith, ast.Assert, ast.IfExp, ast.comprehension)


def _docstring_lines(text: str) -> set[int]:
    """Return 1-indexed line numbers covered by module/class/function docstrings."""
    skip: set[int] = set()
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return skip
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                end = getattr(first, "end_lineno", first.lineno) or first.lineno
                skip.update(range(first.lineno, end + 1))
    return skip


def _count_logical_lines(raw: bytes, ext: str) -> int:
    """Count non-blank, non-comment, non-docstring logical lines so clean docs/spacing are free."""
    text = raw.decode("utf-8", errors="replace")
    doc_lines = _docstring_lines(text) if ext == ".py" else set()
    count = 0
    for idx, line in enumerate(text.splitlines(), start=1):
        if idx in doc_lines:
            continue
        s = line.strip()
        if not s:
            continue
        if ext in (".py", ".sh", ".yml", ".yaml", ".toml") and s.startswith("#"):
            continue
        if ext == ".sql" and s.startswith("--"):
            continue
        count += 1
    return count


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
    max_total_regression_lines: int = 1000,
    forbid_semicolons: bool = True,
    max_func_lines: int | None = None,
    max_complexity: int | None = None,
) -> dict:
    """Scan root and return line counts plus any anti-bloat or anti-golf violations."""
    violations: list[str] = []
    src_total = 0
    test_total = 0
    reg_total = 0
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
        lines = _count_logical_lines(raw, p.suffix.lower())
        rel_str = rel.as_posix()
        file_counts[rel_str] = lines
        in_tests = rel.parts[:1] == ("tests",)
        is_reg = in_tests and (p.name.endswith("_regression.py") or p.name.startswith("repro_"))
        is_test = in_tests
        if is_reg:
            reg_total += lines
        elif is_test:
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
    if reg_total > max_total_regression_lines:
        violations.append(f"total regression test lines {reg_total} exceeds ceiling {max_total_regression_lines}")

    return {
        "ok": not violations,
        "src_lines": src_total,
        "test_lines": test_total,
        "regression_lines": reg_total,
        "file_count": len(file_counts),
        "max_func_lines_seen": max_fn_seen,
        "max_complexity_seen": max_cc_seen,
        "violations": violations,
    }


def _load_toml_limits(root: Path) -> dict[str, int]:
    path = Path(root) / "sov-program.toml"
    if not path.is_file(): return {}
    limits = tomllib.loads(path.read_text(encoding="utf-8")).get("limits") or {}
    return {k: int(limits[k]) for k in ("max_file_lines", "max_src_lines", "max_test_lines", "max_regression_lines") if k in limits}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Enforce per-file, repo-wide, and AST anti-bloat ceilings")
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("--max-file-lines", type=int, default=None)
    ap.add_argument("--max-src-lines", type=int, default=None)
    ap.add_argument("--max-test-lines", type=int, default=None)
    ap.add_argument("--max-regression-lines", type=int, default=None)
    ap.add_argument("--from-program-toml", action="store_true")
    ap.add_argument("--allow-semicolons", action="store_true")
    ap.add_argument("--max-func-lines", type=int, default=None)
    ap.add_argument("--max-complexity", type=int, default=None)
    args = ap.parse_args(argv)
    toml_limits = _load_toml_limits(Path(args.root))
    if args.from_program_toml and not (Path(args.root) / "sov-program.toml").is_file():
        print("SIZE_GATE FAIL: sov-program.toml not found", file=sys.stderr)
        return 2
    max_file_lines = args.max_file_lines if args.max_file_lines is not None else toml_limits.get("max_file_lines", 500)
    max_src_lines = args.max_src_lines if args.max_src_lines is not None else toml_limits.get("max_src_lines", 3000)
    max_test_lines = args.max_test_lines if args.max_test_lines is not None else toml_limits.get("max_test_lines", 2000)
    max_regression_lines = args.max_regression_lines if args.max_regression_lines is not None else toml_limits.get("max_regression_lines", 1000)
    res = check_tree(
        Path(args.root),
        max_file_lines=max_file_lines,
        max_total_src_lines=max_src_lines,
        max_total_test_lines=max_test_lines,
        max_total_regression_lines=max_regression_lines,
        forbid_semicolons=not args.allow_semicolons,
        max_func_lines=args.max_func_lines,
        max_complexity=args.max_complexity,
    )
    if res["ok"]:
        print(
            f"SIZE_GATE PASS: src={res['src_lines']}/{max_src_lines} "
            f"test={res['test_lines']}/{max_test_lines} reg={res['regression_lines']}/{max_regression_lines} files={res['file_count']} "
            f"(max_file={max_file_lines}, max_fn={res['max_func_lines_seen']}, max_cc={res['max_complexity_seen']})"
        )
        return 0
    print("SIZE_GATE FAIL:")
    for v in res["violations"]:
        print(f"  - {v}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
