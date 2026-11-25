"""Gate 2 diff-scoped AST mutator executed strictly inside isolated working-tree mirrors.

NEVER mutates the user's working tree in place. Copies the working tree (excluding `.git`,
`.venv`, `.invaris`, and cache dirs) into one temporary mirror per concurrent worker slot,
runs an unmutated baseline check first, then applies one AST mutant at a time inside each
worker's mirror (restoring the mutated file from its original bytes between mutants) and
runs only impacted tests with `-x`. Always cleans up all temporary mirror directories in
`finally`.

Concurrency telemetry:
  `elapsed_ms` measures end-to-end Gate 2 wall-clock time. `tool_elapsed_ms` measures the
  non-overlapping wall-clock union of `[start, end]` intervals during which at least one tool
  subprocess was running across the worker pool (reducing to summed subprocess wall time when
  `gate2.max_workers == 1`). Consequently `invaris_overhead_ms = max(0, elapsed_ms -
  tool_elapsed_ms)` reflects true non-subprocess gateway overhead (mirror setup, AST mutant
  generation, file I/O, SQLite writes) without over-counting parallel CPU time as wall time.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
import re
import shlex
import shutil
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from invaris.adapters.base import run_command
from invaris.adapters.pytest_cov import (
    PYTEST_CONFIG_FILES,
    _bfs,
    _conftest_chain,
    build_import_graph,
)
from invaris.contract import Contract, matches_any_glob, resolve_repo_python
from invaris.evidence_db import EvidenceDB
from invaris.pytest_targets import (
    PytestTargetPlan,
    assert_safe_pytest_argv,
    build_pytest_target_plan,
)
from invaris.snapshot import (
    FileChange,
    Snapshot,
    changed_line_numbers,
    compute_closure_hash,
    list_repo_files,
)
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_INCONCLUSIVE,
    CHECK_PASS,
    CheckOutcome,
    Finding,
    estimate_tokens,
    make_root_cause_hash,
)

MUTATOR_VERSION = "invaris-mutator/1"
PLUGIN_DIR = Path(__file__).resolve().parent / "_plugins"

_MIRROR_IGNORE_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        ".invaris",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".tox",
        ".nox",
        ".eggs",
        "build",
        "dist",
    }
)

_CMP_SWAPS: list[tuple[type[ast.cmpop], str, str, str]] = [
    (ast.Lt, "<", "<=", "boundary_lt_to_le"),
    (ast.LtE, "<=", "<", "boundary_le_to_lt"),
    (ast.Gt, ">", ">=", "boundary_gt_to_ge"),
    (ast.GtE, ">=", ">", "boundary_ge_to_gt"),
    (ast.Eq, "==", "!=", "boundary_eq_to_ne"),
    (ast.NotEq, "!=", "==", "boundary_ne_to_eq"),
]

_BINOP_SWAPS: list[tuple[type[ast.operator], str, str, str]] = [
    (ast.Add, "+", "-", "arith_add_to_sub"),
    (ast.Sub, "-", "+", "arith_sub_to_add"),
    (ast.Mult, "*", "/", "arith_mul_to_div"),
    (ast.Div, "/", "*", "arith_div_to_mul"),
]


@dataclass
class MutantSpec:
    mutant_id: str
    file_path: str
    line_no: int
    operator: str
    priority: int  # lower = higher priority under max_mutants_per_run cap
    original_snippet: str
    mutated_snippet: str
    mutated_source: str
    unified_diff: str


@dataclass
class Gate2Result:
    outcomes: list[CheckOutcome]
    skipped: bool = False
    skip_reason: str = ""
    killed: int = 0
    survived: int = 0
    timeouts: int = 0
    errors: int = 0
    cached_files: int = 0
    cache_hits: int = 0
    gaps: list[str] = field(default_factory=list)
    raw_bytes_suppressed: int = 0
    raw_tokens_est: int = 0
    elapsed_ms: int = 0
    tool_elapsed_ms: int = 0
    mutants_artifact_path: str = ""

    def summary_line(self, gate_verdict: str) -> str:
        if self.skipped:
            return f"SKIPPED ({self.skip_reason})"
        sec = self.elapsed_ms / 1000.0
        parts = [
            f"killed: {self.killed}",
            f"survived: {self.survived}",
            f"timeout: {self.timeouts}",
        ]
        if self.cached_files:
            parts.append(f"cached_files: {self.cached_files}")
        parts.append(f"{sec:.2f}s")
        return f"{gate_verdict} ({', '.join(parts)})"


# ---------------------------------------------------------------------------
# AST diff-scoped mutation generation (UTF-8 byte-span accurate)
# ---------------------------------------------------------------------------


def _line_byte_offsets(raw: bytes) -> list[int]:
    """1-based line start byte offsets: offsets[line - 1] is start byte of 1-based `line`."""
    offsets = [0]
    pos = 0
    for line in raw.splitlines(keepends=True):
        pos += len(line)
        offsets.append(pos)
    return offsets


def _byte_pos(offsets: list[int], lineno: int, col_offset: int) -> int:
    return offsets[lineno - 1] + col_offset


def _node_span(offsets: list[int], node: ast.AST) -> tuple[int, int] | None:
    ln = getattr(node, "lineno", None)
    col = getattr(node, "col_offset", None)
    eln = getattr(node, "end_lineno", None)
    ecol = getattr(node, "end_col_offset", None)
    if (
        not isinstance(ln, int)
        or not isinstance(col, int)
        or not isinstance(eln, int)
        or not isinstance(ecol, int)
    ):
        return None
    return _byte_pos(offsets, ln, col), _byte_pos(offsets, eln, ecol)


def _collect_skip_node_ids(tree: ast.Module) -> set[int]:
    """Skip docstrings and type annotations so mutations only target executable logic."""
    skip: set[int] = set()

    def _mark_subtree(n: ast.AST | None) -> None:
        if n is None:
            return
        for sub in ast.walk(n):
            skip.add(id(sub))

    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                _mark_subtree(node.body[0])
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _mark_subtree(node.returns)
            for arg in (
                list(node.args.posonlyargs)
                + list(node.args.args)
                + list(node.args.kwonlyargs)
                + ([node.args.vararg] if node.args.vararg else [])
                + ([node.args.kwarg] if node.args.kwarg else [])
            ):
                _mark_subtree(arg.annotation)
        elif isinstance(node, ast.AnnAssign):
            _mark_subtree(node.annotation)
    return skip


def _is_string_expr(node: ast.AST) -> bool:
    return isinstance(node, ast.JoinedStr) or (
        isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


def _is_guard_if(node: ast.If) -> bool:
    """Skip `if __name__ == '__main__':` and `if TYPE_CHECKING:` boilerplate."""
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    if (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
    ):
        return True
    return False


def _make_mutant(
    raw: bytes,
    source: str,
    rel_path: str,
    line_no: int,
    operator: str,
    priority: int,
    start: int,
    end: int,
    replacement: bytes,
    orig_snippet: str,
    mut_snippet: str,
) -> MutantSpec | None:
    mut_bytes = raw[:start] + replacement + raw[end:]
    try:
        mut_src = mut_bytes.decode("utf-8")
        if mut_src == source:
            return None
        ast.parse(mut_src, filename=rel_path)
    except (UnicodeDecodeError, SyntaxError):
        return None
    diff = "".join(
        difflib.unified_diff(
            source.splitlines(keepends=True),
            mut_src.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            n=2,
        )
    )
    mid = hashlib.sha256(
        f"{rel_path}:{line_no}:{operator}:{orig_snippet}->{mut_snippet}".encode()
    ).hexdigest()[:12]
    return MutantSpec(
        mutant_id=f"m_{mid}",
        file_path=rel_path,
        line_no=line_no,
        operator=operator,
        priority=priority,
        original_snippet=orig_snippet.strip()[:120],
        mutated_snippet=mut_snippet.strip()[:120],
        mutated_source=mut_src,
        unified_diff=diff,
    )


def generate_mutants(
    source: str,
    rel_path: str,
    changed_lines: set[int],
    *,
    uncovered_lines: set[int] | None = None,
) -> list[MutantSpec]:
    """Generate deterministic AST mutations strictly overlapping `changed_lines`."""
    if not changed_lines:
        return []
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        return []

    raw = source.encode("utf-8")
    offsets = _line_byte_offsets(raw)
    skip_ids = _collect_skip_node_ids(tree)
    uncov = uncovered_lines or set()
    mutants: list[MutantSpec] = []
    seen_ids: set[str] = set()

    def _add(m: MutantSpec | None) -> None:
        if m is not None and m.mutant_id not in seen_ids:
            seen_ids.add(m.mutant_id)
            mutants.append(m)

    for node in ast.walk(tree):
        if id(node) in skip_ids:
            continue
        ln = getattr(node, "lineno", None)
        eln = getattr(node, "end_lineno", None)
        if not isinstance(ln, int):
            continue
        end_ln = eln if isinstance(eln, int) else ln
        node_lines = set(range(ln, end_ln + 1))
        if not (node_lines & changed_lines):
            continue
        if ln in uncov and not (node_lines - uncov):
            continue

        # 1. Comparison boundaries: < <-> <=, > <-> >=, == <-> != (priority 1)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
            op = node.ops[0]
            l_span = _node_span(offsets, node.left)
            r_span = _node_span(offsets, node.comparators[0])
            n_span = _node_span(offsets, node)
            if l_span and r_span and n_span:
                gap = raw[l_span[1] : r_span[0]].decode("utf-8", "replace")
                for op_cls, old_tok, new_tok, op_name in _CMP_SWAPS:
                    if isinstance(op, op_cls):
                        idx = gap.find(old_tok)
                        if idx != -1:
                            g_start = l_span[1] + len(gap[:idx].encode("utf-8"))
                            g_end = g_start + len(old_tok.encode("utf-8"))
                            orig_expr = raw[n_span[0] : n_span[1]].decode("utf-8", "replace")
                            mut_expr = (
                                raw[n_span[0] : g_start]
                                + new_tok.encode("utf-8")
                                + raw[g_end : n_span[1]]
                            ).decode("utf-8", "replace")
                            _add(
                                _make_mutant(
                                    raw,
                                    source,
                                    rel_path,
                                    ln,
                                    op_name,
                                    1,
                                    g_start,
                                    g_end,
                                    new_tok.encode("utf-8"),
                                    orig_expr,
                                    mut_expr,
                                )
                            )
                        break

        # 2a. Boolean `and` <-> `or` (priority 2)
        elif isinstance(node, ast.BoolOp) and len(node.values) >= 2:
            old_tok, new_tok, op_name = (
                ("and", "or", "bool_and_to_or")
                if isinstance(node.op, ast.And)
                else ("or", "and", "bool_or_to_and")
            )
            s0 = _node_span(offsets, node.values[0])
            s1 = _node_span(offsets, node.values[1])
            n_span = _node_span(offsets, node)
            if s0 and s1 and n_span:
                gap = raw[s0[1] : s1[0]].decode("utf-8", "replace")
                m = re.search(rf"\b{old_tok}\b", gap)
                if m:
                    g_start = s0[1] + len(gap[: m.start()].encode("utf-8"))
                    g_end = g_start + len(old_tok.encode("utf-8"))
                    orig_expr = raw[n_span[0] : n_span[1]].decode("utf-8", "replace")
                    mut_expr = (
                        raw[n_span[0] : g_start] + new_tok.encode("utf-8") + raw[g_end : n_span[1]]
                    ).decode("utf-8", "replace")
                    _add(
                        _make_mutant(
                            raw,
                            source,
                            rel_path,
                            ln,
                            op_name,
                            2,
                            g_start,
                            g_end,
                            new_tok.encode("utf-8"),
                            orig_expr,
                            mut_expr,
                        )
                    )

        # 2b. Boolean literals `True` <-> `False` (priority 2)
        elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
            n_span = _node_span(offsets, node)
            if n_span:
                old_s = "True" if node.value else "False"
                new_s = "False" if node.value else "True"
                op_name = "bool_true_to_false" if node.value else "bool_false_to_true"
                _add(
                    _make_mutant(
                        raw,
                        source,
                        rel_path,
                        ln,
                        op_name,
                        2,
                        n_span[0],
                        n_span[1],
                        new_s.encode("utf-8"),
                        old_s,
                        new_s,
                    )
                )

        # 2c. Dropping unary `not` (priority 2)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            n_span = _node_span(offsets, node)
            o_span = _node_span(offsets, node.operand)
            if n_span and o_span:
                orig_expr = raw[n_span[0] : n_span[1]].decode("utf-8", "replace")
                inner = raw[o_span[0] : o_span[1]].decode("utf-8", "replace")
                rep = f"({inner})"
                _add(
                    _make_mutant(
                        raw,
                        source,
                        rel_path,
                        ln,
                        "bool_drop_not",
                        2,
                        n_span[0],
                        n_span[1],
                        rep.encode("utf-8"),
                        orig_expr,
                        rep,
                    )
                )

        # 3. Arithmetic / step operators: + <-> -, * <-> / (priority 3)
        elif isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Add) and (
                _is_string_expr(node.left) or _is_string_expr(node.right)
            ):
                continue
            l_span = _node_span(offsets, node.left)
            r_span = _node_span(offsets, node.right)
            n_span = _node_span(offsets, node)
            if l_span and r_span and n_span:
                gap = raw[l_span[1] : r_span[0]].decode("utf-8", "replace")
                for bin_cls, old_tok, new_tok, op_name in _BINOP_SWAPS:
                    if isinstance(node.op, bin_cls):
                        idx = gap.find(old_tok)
                        if idx != -1:
                            g_start = l_span[1] + len(gap[:idx].encode("utf-8"))
                            g_end = g_start + len(old_tok.encode("utf-8"))
                            orig_expr = raw[n_span[0] : n_span[1]].decode("utf-8", "replace")
                            mut_expr = (
                                raw[n_span[0] : g_start]
                                + new_tok.encode("utf-8")
                                + raw[g_end : n_span[1]]
                            ).decode("utf-8", "replace")
                            _add(
                                _make_mutant(
                                    raw,
                                    source,
                                    rel_path,
                                    ln,
                                    op_name,
                                    3,
                                    g_start,
                                    g_end,
                                    new_tok.encode("utf-8"),
                                    orig_expr,
                                    mut_expr,
                                )
                            )
                        break

        # 4a. `return expr` -> `return None` (priority 4)
        elif isinstance(node, ast.Return) and node.value is not None:
            if isinstance(node.value, ast.Constant) and node.value.value is None:
                continue
            v_span = _node_span(offsets, node.value)
            if v_span:
                orig_val = raw[v_span[0] : v_span[1]].decode("utf-8", "replace")
                _add(
                    _make_mutant(
                        raw,
                        source,
                        rel_path,
                        ln,
                        "return_none",
                        4,
                        v_span[0],
                        v_span[1],
                        b"None",
                        f"return {orig_val}",
                        "return None",
                    )
                )

        # 4b. `if cond:` -> `if False:` and `if True:` (priority 4)
        elif isinstance(node, ast.If) and not _is_guard_if(node):
            t_span = _node_span(offsets, node.test)
            if t_span:
                orig_cond = raw[t_span[0] : t_span[1]].decode("utf-8", "replace")
                for rep_s, op_name in (("False", "if_cond_false"), ("True", "if_cond_true")):
                    if orig_cond.strip() == rep_s:
                        continue
                    _add(
                        _make_mutant(
                            raw,
                            source,
                            rel_path,
                            ln,
                            op_name,
                            4,
                            t_span[0],
                            t_span[1],
                            rep_s.encode("utf-8"),
                            f"if {orig_cond}:",
                            f"if {rep_s}:",
                        )
                    )

    mutants.sort(key=lambda m: (m.priority, m.line_no, m.operator, m.mutant_id))
    return mutants


# ---------------------------------------------------------------------------
# Isolated working-tree mirror & runner
# ---------------------------------------------------------------------------


def _mirror_ignore(directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if (
            name in _MIRROR_IGNORE_NAMES
            or name.endswith((".pyc", ".pyo"))
            or name.startswith(".coverage")
        ):
            ignored.add(name)
    return ignored


def _copy_repo_to_mirror(
    root: Path,
    mirror_root: Path,
    *,
    repo_files: Sequence[str] | None = None,
) -> int:
    """Copy repo files to an isolated mirror, respecting `.gitignore` via `git ls-files`.

    Copying only tracked + non-ignored untracked files avoids duplicating gigabytes of
    gitignored build/data/results directories while preserving every source, config, and
    test file needed by pytest. Falls back to `shutil.copytree` outside Git repos.
    """
    files = list(repo_files) if repo_files is not None else list_repo_files(root)
    if not files:
        shutil.copytree(root, mirror_root, ignore=_mirror_ignore)
        return sum(1 for p in mirror_root.rglob("*") if p.is_file())

    mirror_root.mkdir(parents=True, exist_ok=True)
    copied = 0
    created_dirs: set[Path] = {mirror_root}
    for rel in files:
        parts = Path(rel).parts
        if any(part in _MIRROR_IGNORE_NAMES for part in parts):
            continue
        if rel.endswith((".pyc", ".pyo")) or Path(rel).name.startswith(".coverage"):
            continue
        src_p = root / rel
        if not src_p.exists() and not src_p.is_symlink():
            continue
        dst_p = mirror_root / rel
        parent = dst_p.parent
        if parent not in created_dirs:
            parent.mkdir(parents=True, exist_ok=True)
            created_dirs.add(parent)
        if src_p.is_symlink():
            os.symlink(os.readlink(src_p), dst_p)
            copied += 1
        elif src_p.is_file():
            shutil.copy2(src_p, dst_p)
            copied += 1
    return copied


def _mirror_env(
    mirror_root: Path,
    base_env: Mapping[str, str] | None,
    *,
    nodeids_file: Path | None = None,
) -> dict[str, str]:
    env = dict(base_env) if base_env is not None else dict(os.environ)
    py_paths: list[str] = []
    if (mirror_root / "src").is_dir():
        py_paths.append(str(mirror_root / "src"))
    py_paths.append(str(mirror_root))
    if nodeids_file is not None:
        py_paths.append(str(PLUGIN_DIR))
    if env.get("PYTHONPATH"):
        py_paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(py_paths)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("INVARIS_PYTEST_REPORT", None)
    env["INVARIS_COVERAGE_CONTEXT"] = "0"
    env["INVARIS_REPO_ROOT"] = str(mirror_root)
    if nodeids_file is not None:
        env["INVARIS_NODEIDS_FILE"] = str(nodeids_file)
    else:
        env.pop("INVARIS_NODEIDS_FILE", None)
    return env


def _build_mirror_pytest_cmd(python_exe: str, plan: PytestTargetPlan) -> list[str]:
    cmd = [
        python_exe,
        "-m",
        "pytest",
        "-x",
        "-q",
        "--no-header",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:tach",
    ]
    if plan.needs_plugin:
        cmd.extend(["-p", "invaris_gate1_plugin"])
    cmd.extend(plan.argv_targets)
    assert_safe_pytest_argv(cmd)
    return cmd


def _load_uncovered_by_file(db: EvidenceDB, run_id: str) -> dict[str, set[int]]:
    dc_path = db.runs_dir / run_id / "gate1.diff_coverage.json"
    if not dc_path.is_file():
        return {}
    try:
        rows = json.loads(dc_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, set[int]] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("file"):
            out[str(row["file"])] = {int(x) for x in (row.get("missing_lines") or [])}
    return out


def _matches_target_paths(rel_path: str, target_paths: Sequence[str] | None) -> bool:
    if not target_paths:
        return True
    norm = rel_path.replace("\\", "/").lstrip("./")
    for tp in target_paths:
        t = tp.replace("\\", "/").lstrip("./").rstrip("/")
        if norm == t or norm.startswith(f"{t}/"):
            return True
    return False


@dataclass(frozen=True)
class _MutantWorkItem:
    file_idx: int
    file_path: str
    blocking: bool
    impacted_nodes: list[str]
    mutant: MutantSpec
    cmd: list[str]
    nodeids_file: Path | None


def _mutant_record_sort_key(rec: Mapping[str, object]) -> tuple[str, int, str, str, str, str]:
    """Deterministic sort key for Gate 2 mutant records and findings.

    Primary order is `(file_path, line_no, operator, original_snippet)` so output is 100%
    deterministic regardless of worker thread completion order, with `(mutated_snippet,
    mutant_id)` as stable tie-breakers.
    """
    raw_ln = rec.get("line_no")
    line_no = int(raw_ln) if isinstance(raw_ln, int) else 0
    return (
        str(rec.get("file_path") or ""),
        line_no,
        str(rec.get("operator") or ""),
        str(rec.get("original_snippet") or ""),
        str(rec.get("mutated_snippet") or ""),
        str(rec.get("mutant_id") or ""),
    )


def _merged_wall_ms(intervals: Sequence[tuple[float, float]]) -> int:
    """Return non-overlapping wall-clock milliseconds covered by `[start, end]` intervals.

    Under parallel Gate 2 execution, taking the interval union measures wall-clock time spent
    waiting on tool subprocesses without double-counting concurrent worker CPU time. When
    `gate2.max_workers == 1`, intervals are disjoint and this equals summed subprocess time.
    """
    valid = sorted((s, e) for s, e in intervals if e > s)
    if not valid:
        return 0
    total_s = 0.0
    cur_s, cur_e = valid[0]
    for s, e in valid[1:]:
        if s <= cur_e:
            if e > cur_e:
                cur_e = e
        else:
            total_s += cur_e - cur_s
            cur_s, cur_e = s, e
    total_s += cur_e - cur_s
    return int(total_s * 1000)


def _mutant_finding(rec: dict, test_cmd: Sequence[str] | None) -> Finding:
    base = list(test_cmd) if test_cmd else ["pytest", "-q"]
    tests = list(rec.get("impacted_tests") or [])
    if tests:
        base.append(tests[0])
    min_cmd = " ".join(shlex.quote(x) for x in base)
    return Finding(
        gate=2,
        kind="surviving_mutant",
        attribution="patch_introduced",
        location=f"{rec['file_path']}:{rec['line_no']}",
        rule=str(rec["operator"]),
        summary=(
            f"Mutating `{rec['original_snippet']}` to `{rec['mutated_snippet']}` "
            "was not caught by any impacted test."
        ),
        file_path=str(rec["file_path"]),
        line_no=int(rec["line_no"]),
        root_cause_hash=str(rec["root_cause_hash"]),
        affected_tests=len(tests),
        sample_tests=tests[:3],
        minimal_cmd=min_cmd,
    )


def run_gate2(
    snapshot: Snapshot,
    contract: Contract,
    db: EvidenceDB,
    run_id: str,
    *,
    target_paths: Sequence[str] | None = None,
    no_cache: bool = False,
    env: Mapping[str, str] | None = None,
    repo_files: Sequence[str] | None = None,
    import_graph: tuple[dict[str, set[str]], dict[str, set[str]]] | None = None,
    known_counts_by_file: Mapping[str, int] | None = None,
    pytest_version: str = "",
) -> Gate2Result:
    """Run diff-scoped AST mutation on eligible changed hunks in an isolated working-tree copy."""
    t0 = time.monotonic()
    root = snapshot.repo_root
    deadline = t0 + contract.budgets.gate2_timeout_s

    # 1. Identify eligible changed files by risk tier
    eligible: list[tuple[FileChange, str, bool]] = []  # (change, tier, blocking)
    for ch in snapshot.changes:
        if not ch.path.endswith(".py") or ch.working_content is None:
            continue
        if matches_any_glob(ch.path, contract.integrity.protected_test_globs):
            continue
        if Path(ch.path).name == "conftest.py":
            continue
        if not _matches_target_paths(ch.path, target_paths):
            continue
        tier = contract.risk_tier_for(ch.path)
        if tier == "high":
            eligible.append((ch, tier, True))
        elif tier == "medium" and contract.gate2.mutate_medium:
            eligible.append((ch, tier, contract.gate2.strict_medium_mutation))

    if not eligible:
        reason = (
            "no eligible changed hunks"
            if contract.gate2.mutate_medium
            else "no high-risk changed hunks"
        )
        return Gate2Result(
            outcomes=[],
            skipped=True,
            skip_reason=reason,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )

    # 2. Compute impacted tests & candidate mutants per eligible file
    repo_file_list = list(repo_files) if repo_files is not None else list_repo_files(root)
    repo_file_set = set(repo_file_list)
    imports_of, importers_of = (
        import_graph if import_graph is not None else build_import_graph(root, repo_file_list)
    )
    pytest_cfg_present = [f for f in PYTEST_CONFIG_FILES if f in repo_file_set]
    uncovered_by_file = _load_uncovered_by_file(db, run_id)
    python_exe = resolve_repo_python(root, contract)

    # Probe pytest version once for cache keying (reuse Gate 1 probe when already known)
    tool_intervals: list[tuple[float, float]] = []
    if pytest_version:
        tool_ver = f"{MUTATOR_VERSION}+pytest-{pytest_version}"
    else:
        p_t0 = time.monotonic()
        ver_res = run_command(
            [python_exe, "-c", "import pytest; print(pytest.__version__)"],
            cwd=root,
            timeout_s=5.0,
            env=env,
        )
        p_t1 = time.monotonic()
        tool_intervals.append((p_t0, p_t1))
        if ver_res.missing_binary or ver_res.timed_out or ver_res.returncode != 0:
            err = ver_res.error or f"pytest unavailable in `{python_exe}`"
            art_rel, art_bytes = db.write_artifact(run_id, "gate2.error.log", err + "\n")
            art_toks = estimate_tokens(err + "\n")
            el_ms = int((time.monotonic() - t0) * 1000)
            tool_ms = min(el_ms, _merged_wall_ms(tool_intervals))
            return Gate2Result(
                outcomes=[
                    CheckOutcome(
                        check_id="gate2.mutation",
                        gate=2,
                        status=CHECK_INCONCLUSIVE,
                        decisive=True,
                        elapsed_ms=el_ms,
                        tool_elapsed_ms=tool_ms,
                        tool_version=MUTATOR_VERSION,
                        reason=err[:160],
                        findings=[
                            Finding(
                                gate=2,
                                kind="tool_error",
                                attribution="environment",
                                location="",
                                rule="tool_missing" if ver_res.missing_binary else "tool_error",
                                summary=err[:240],
                            )
                        ],
                        raw_bytes=art_bytes,
                        raw_tokens_est=art_toks,
                        artifact_path=art_rel,
                    )
                ],
                raw_bytes_suppressed=art_bytes,
                raw_tokens_est=art_toks,
                elapsed_ms=el_ms,
                tool_elapsed_ms=tool_ms,
            )
        tool_ver = f"{MUTATOR_VERSION}+pytest-{ver_res.stdout.strip()}"

    plan: list[tuple[FileChange, str, bool, list[str], bool, list[MutantSpec], str]] = []
    for ch, tier, blocking in eligible:
        changed_l = changed_line_numbers(ch)
        affected = _bfs([ch.path], importers_of)
        from_map = db.tests_impacted_by_files(sorted(affected))
        # Filter map entries to existing test files; fall back to AST-imported test files.
        impacted_nodes = sorted(nid for nid in from_map if nid.split("::", 1)[0] in repo_file_set)
        from_ast_fallback = False
        if not impacted_nodes:
            impacted_nodes = sorted(
                f
                for f in affected
                if f in repo_file_set
                and matches_any_glob(f, contract.integrity.protected_test_globs)
            )
            from_ast_fallback = True
        # Skip uncovered lines ONLY when impacted tests exist (otherwise unexecuted high-risk
        # files still generate mutants so they cannot false-PASS!).
        uncov = uncovered_by_file.get(ch.path, set()) if impacted_nodes else set()
        muts = generate_mutants(ch.working_content or "", ch.path, changed_l, uncovered_lines=uncov)
        if not muts:
            continue
        tfiles = sorted({n.split("::", 1)[0] for n in impacted_nodes})
        deps = _bfs([ch.path, *tfiles], imports_of)
        conftests = [c for tf in tfiles for c in _conftest_chain(tf, repo_file_set)]
        closure_files = sorted(
            (deps | set(tfiles) | set(conftests) | set(pytest_cfg_present)) & repo_file_set
        )
        chash = compute_closure_hash(
            root,
            closure_files,
            extra_tokens=[
                f"gate2.mutation:{ch.path}",
                tool_ver,
                f"tier:{tier}",
                f"blocking:{blocking}",
                f"max:{contract.budgets.max_mutants_per_run}",
                f"lines:{sorted(changed_l)}",
                *impacted_nodes,
            ],
        )
        plan.append((ch, tier, blocking, impacted_nodes, from_ast_fallback, muts, chash))

    if not plan:
        reason = (
            "no mutable expressions in eligible changed hunks"
            if contract.gate2.mutate_medium
            else "no mutable expressions in high-risk changed hunks"
        )
        return Gate2Result(
            outcomes=[],
            skipped=True,
            skip_reason=reason,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )

    # 3. Check per-file Gate 2 cache before mirroring working tree
    killed = 0
    survived = 0
    timeouts = 0
    errors = 0
    cached_files = 0
    cache_hits = 0
    gaps: list[str] = []
    all_records_with_blocking: list[tuple[dict, bool]] = []
    uncached_plan: list[tuple[FileChange, str, bool, list[str], bool, list[MutantSpec], str]] = []
    raw_bytes_total = 0
    raw_tokens_total = 0

    for item in plan:
        ch, tier, blocking, impacted_nodes, _from_ast, muts, chash = item
        hit = None if no_cache else db.lookup_cache(f"gate2.mutation:{ch.path}", chash, tool_ver)
        if hit is not None:
            cached_files += 1
            cache_hits += 1
            s = hit["summary"]
            killed += int(s.get("killed", 0))
            survived += int(s.get("survived", 0))
            timeouts += int(s.get("timeouts", 0))
            raw_b = int(s.get("raw_bytes", 0))
            raw_bytes_total += raw_b
            raw_tokens_total += int(s.get("raw_tokens", raw_b // 4))
            gaps.extend(s.get("gaps", []))
            for rec in s.get("records", []):
                all_records_with_blocking.append((rec, blocking))
        else:
            uncached_plan.append(item)

    # 4. Run uncached mutants inside isolated per-worker mirrors of the working tree
    budget_reached = False
    baseline_inconclusive: CheckOutcome | None = None
    max_muts = contract.budgets.max_mutants_per_run
    evaluated_so_far = 0
    total_candidates = sum(len(x[5]) for x in uncached_plan)
    raw_log_lines: list[str] = []

    if uncached_plan:
        per_file_records: dict[int, list[dict]] = {i: [] for i in range(len(uncached_plan))}
        per_file_gaps: dict[int, list[str]] = {i: [] for i in range(len(uncached_plan))}
        per_file_counts: dict[int, dict[str, int]] = {
            i: {"killed": 0, "survived": 0, "timeouts": 0, "errors": 0}
            for i in range(len(uncached_plan))
        }
        per_file_complete: dict[int, bool] = {i: True for i in range(len(uncached_plan))}

        # 4a. Handle files with no impacted tests first (instant survived classification)
        scheduled_raw: list[tuple[int, FileChange, bool, list[str], bool, MutantSpec]] = []
        for file_idx, (
            ch,
            tier,
            blocking,
            impacted_nodes,
            from_ast_fallback,
            muts,
            chash,
        ) in enumerate(uncached_plan):
            if not impacted_nodes:
                per_file_gaps[file_idx].append(f"no_impacted_tests_for_{tier}_risk:{ch.path}")
                gaps.append(per_file_gaps[file_idx][-1])
                for m in muts:
                    if evaluated_so_far + len(scheduled_raw) >= max_muts:
                        budget_reached = True
                        per_file_complete[file_idx] = False
                        break
                    evaluated_so_far += 1
                    rc_hash = make_root_cause_hash(
                        "gate2",
                        "surviving_mutant",
                        m.file_path,
                        str(m.line_no),
                        m.mutant_id,
                    )
                    rec = {
                        "mutant_id": m.mutant_id,
                        "root_cause_hash": rc_hash,
                        "file_path": m.file_path,
                        "line_no": m.line_no,
                        "operator": m.operator,
                        "original_snippet": m.original_snippet,
                        "mutated_snippet": m.mutated_snippet,
                        "unified_diff": m.unified_diff,
                        "impacted_tests": [],
                        "status": "survived",
                    }
                    per_file_counts[file_idx]["survived"] += 1
                    survived += 1
                    per_file_records[file_idx].append(rec)
                    all_records_with_blocking.append((rec, blocking))
                per_file_records[file_idx].sort(key=_mutant_record_sort_key)
                if per_file_complete[file_idx] and per_file_counts[file_idx]["errors"] == 0:
                    db.store_cache(
                        f"gate2.mutation:{ch.path}",
                        chash,
                        tool_ver,
                        CHECK_FAIL
                        if (per_file_counts[file_idx]["survived"] and blocking)
                        else CHECK_PASS,
                        {
                            "killed": per_file_counts[file_idx]["killed"],
                            "survived": per_file_counts[file_idx]["survived"],
                            "timeouts": per_file_counts[file_idx]["timeouts"],
                            "gaps": per_file_gaps[file_idx],
                            "records": per_file_records[file_idx],
                            "raw_bytes": 0,
                        },
                        "",
                    )
                continue

            for m in muts:
                if evaluated_so_far + len(scheduled_raw) >= max_muts:
                    budget_reached = True
                    per_file_complete[file_idx] = False
                    break
                scheduled_raw.append((file_idx, ch, blocking, impacted_nodes, from_ast_fallback, m))

        # 4b. Run scheduled mutants across isolated per-worker mirrors under shared deadline
        if scheduled_raw:
            tmp_parent = Path(tempfile.mkdtemp(prefix="invaris-mut-"))
            mirror_0 = tmp_parent / "worker_0" / "repo"
            try:
                _copy_repo_to_mirror(root, mirror_0, repo_files=repo_file_list)

                # Baseline check inside isolated copy across impacted tests (never mutate if broken)
                all_impacted = sorted(
                    {n for _, _, _, nodes, _, _, _ in uncached_plan if nodes for n in nodes}
                )
                all_from_ast = all(fa for _, _, _, nodes, fa, _, _ in uncached_plan if nodes)
                baseline_s = 1.0
                if all_impacted:
                    rem = max(2.0, deadline - time.monotonic())
                    b_plan = build_pytest_target_plan(
                        all_impacted,
                        tmp_parent,
                        known_counts_by_file=known_counts_by_file,
                        from_file_level_ast=all_from_ast,
                        tag="gate2_baseline",
                    )
                    b_env = _mirror_env(mirror_0, env, nodeids_file=b_plan.nodeids_file)
                    b_cmd = _build_mirror_pytest_cmd(python_exe, b_plan)
                    b_t0 = time.monotonic()
                    b_res = run_command(
                        b_cmd,
                        cwd=mirror_0,
                        timeout_s=rem,
                        env=b_env,
                    )
                    b_t1 = time.monotonic()
                    tool_intervals.append((b_t0, b_t1))
                    baseline_s = max(0.1, b_t1 - b_t0)
                    raw_log_lines.append(
                        f"=== mirror baseline (rc={b_res.returncode}, {baseline_s:.2f}s) ===\n"
                        f"{b_res.combined_output}"
                    )
                    if (
                        b_res.timed_out
                        or b_res.missing_binary
                        or b_res.error
                        or b_res.returncode != 0
                    ):
                        err = (
                            b_res.error
                            or f"isolated mutation baseline check failed (rc={b_res.returncode})"
                        )
                        baseline_inconclusive = CheckOutcome(
                            check_id="gate2.mutation",
                            gate=2,
                            status=CHECK_INCONCLUSIVE,
                            decisive=True,
                            elapsed_ms=int((time.monotonic() - t0) * 1000),
                            tool_version=tool_ver,
                            reason=err[:160],
                            findings=[
                                Finding(
                                    gate=2,
                                    kind="tool_error",
                                    attribution="environment",
                                    location="",
                                    rule="timeout"
                                    if b_res.timed_out
                                    else "mutation_baseline_error",
                                    summary=err[:240],
                                )
                            ],
                        )

                if baseline_inconclusive is None:
                    per_mutant_timeout = (
                        contract.gate2.per_mutant_timeout_s
                        if contract.gate2.per_mutant_timeout_s is not None
                        else max(5.0, 3.0 * baseline_s)
                    )

                    # Build per-file target plans and cache original file bytes once from mirror_0
                    plan_by_file: dict[int, tuple[list[str], Path | None]] = {}
                    orig_bytes_by_path: dict[str, bytes] = {}
                    work_items: list[_MutantWorkItem] = []
                    for (
                        file_idx,
                        ch,
                        blocking,
                        impacted_nodes,
                        from_ast_fallback,
                        m,
                    ) in scheduled_raw:
                        if file_idx not in plan_by_file:
                            m_plan = build_pytest_target_plan(
                                impacted_nodes,
                                tmp_parent,
                                known_counts_by_file=known_counts_by_file,
                                from_file_level_ast=from_ast_fallback,
                                tag=f"gate2_f{file_idx}",
                            )
                            m_cmd = _build_mirror_pytest_cmd(python_exe, m_plan)
                            plan_by_file[file_idx] = (m_cmd, m_plan.nodeids_file)
                        if ch.path not in orig_bytes_by_path:
                            orig_bytes_by_path[ch.path] = (mirror_0 / ch.path).read_bytes()
                        m_cmd, nodeids_file = plan_by_file[file_idx]
                        work_items.append(
                            _MutantWorkItem(
                                file_idx=file_idx,
                                file_path=ch.path,
                                blocking=blocking,
                                impacted_nodes=impacted_nodes,
                                mutant=m,
                                cmd=m_cmd,
                                nodeids_file=nodeids_file,
                            )
                        )

                    worker_count = min(
                        max(1, contract.gate2.max_workers),
                        os.cpu_count() or 1,
                        len(work_items),
                    )
                    state_lock = threading.Lock()
                    next_idx = 0
                    executed_results: list[tuple[_MutantWorkItem, str, int | None, int, str]] = []
                    worker_intervals: list[tuple[float, float]] = []

                    def _run_worker(worker_idx: int) -> None:
                        nonlocal next_idx
                        if worker_idx == 0:
                            w_mirror = mirror_0
                        else:
                            if deadline - time.monotonic() <= 0.2:
                                return
                            w_mirror = tmp_parent / f"worker_{worker_idx}" / "repo"
                            _copy_repo_to_mirror(root, w_mirror, repo_files=repo_file_list)

                        env_by_file: dict[int, dict[str, str]] = {}
                        while True:
                            with state_lock:
                                rem = deadline - time.monotonic()
                                if next_idx >= len(work_items) or rem <= 0.2:
                                    break
                                work = work_items[next_idx]
                                next_idx += 1

                            w_env = env_by_file.get(work.file_idx)
                            if w_env is None:
                                w_env = _mirror_env(w_mirror, env, nodeids_file=work.nodeids_file)
                                env_by_file[work.file_idx] = w_env

                            target_file = w_mirror / work.file_path
                            orig_bytes = orig_bytes_by_path[work.file_path]
                            step_timeout = min(per_mutant_timeout, max(0.2, rem))
                            sub_t0 = 0.0
                            sub_t1 = 0.0
                            try:
                                target_file.write_text(work.mutant.mutated_source, encoding="utf-8")
                                sub_t0 = time.monotonic()
                                m_res = run_command(
                                    work.cmd,
                                    cwd=w_mirror,
                                    timeout_s=step_timeout,
                                    env=w_env,
                                )
                                sub_t1 = time.monotonic()
                            finally:
                                target_file.write_bytes(orig_bytes)

                            if m_res.timed_out:
                                m_status = "timeout"
                            elif m_res.returncode == 1:
                                m_status = "killed"
                            elif m_res.returncode == 0:
                                m_status = "survived"
                            else:
                                m_status = "error"

                            m = work.mutant
                            log_line = (
                                f"[{m.mutant_id}] {m.file_path}:{m.line_no} {m.operator} -> "
                                f"{m_status} (rc={m_res.returncode}, {m_res.elapsed_ms}ms)"
                            )
                            with state_lock:
                                if sub_t1 > sub_t0:
                                    worker_intervals.append((sub_t0, sub_t1))
                                executed_results.append(
                                    (work, m_status, m_res.returncode, m_res.elapsed_ms, log_line)
                                )

                    with ThreadPoolExecutor(max_workers=worker_count) as pool:
                        futures = [pool.submit(_run_worker, w) for w in range(worker_count)]
                        for fut in futures:
                            fut.result()

                    tool_intervals.extend(worker_intervals)
                    if next_idx < len(work_items):
                        budget_reached = True
                        for unrun in work_items[next_idx:]:
                            per_file_complete[unrun.file_idx] = False

                    evaluated_so_far += len(executed_results)
                    executed_results.sort(
                        key=lambda row: (
                            row[0].mutant.file_path,
                            row[0].mutant.line_no,
                            row[0].mutant.operator,
                            row[0].mutant.original_snippet,
                            row[0].mutant.mutated_snippet,
                            row[0].mutant.mutant_id,
                        )
                    )

                    for work, m_status, _rc, _ms, log_line in executed_results:
                        m = work.mutant
                        if m_status == "timeout":
                            per_file_counts[work.file_idx]["timeouts"] += 1
                            timeouts += 1
                        elif m_status == "killed":
                            per_file_counts[work.file_idx]["killed"] += 1
                            killed += 1
                        elif m_status == "survived":
                            per_file_counts[work.file_idx]["survived"] += 1
                            survived += 1
                        else:
                            per_file_counts[work.file_idx]["errors"] += 1
                            errors += 1

                        raw_log_lines.append(log_line)
                        rc_hash = make_root_cause_hash(
                            "gate2", "surviving_mutant", m.file_path, str(m.line_no), m.mutant_id
                        )
                        rec = {
                            "mutant_id": m.mutant_id,
                            "root_cause_hash": rc_hash,
                            "file_path": m.file_path,
                            "line_no": m.line_no,
                            "operator": m.operator,
                            "original_snippet": m.original_snippet,
                            "mutated_snippet": m.mutated_snippet,
                            "unified_diff": m.unified_diff,
                            "impacted_tests": work.impacted_nodes,
                            "status": m_status,
                        }
                        per_file_records[work.file_idx].append(rec)
                        all_records_with_blocking.append((rec, work.blocking))

                    for file_idx, (
                        ch,
                        _tier,
                        blocking,
                        impacted_nodes,
                        _from_ast,
                        _muts,
                        chash,
                    ) in enumerate(uncached_plan):
                        if not impacted_nodes:
                            continue
                        per_file_records[file_idx].sort(key=_mutant_record_sort_key)
                        if per_file_complete[file_idx] and per_file_counts[file_idx]["errors"] == 0:
                            rec_json = json.dumps(per_file_records[file_idx])
                            db.store_cache(
                                f"gate2.mutation:{ch.path}",
                                chash,
                                tool_ver,
                                (
                                    CHECK_FAIL
                                    if (per_file_counts[file_idx]["survived"] and blocking)
                                    else CHECK_PASS
                                ),
                                {
                                    "killed": per_file_counts[file_idx]["killed"],
                                    "survived": per_file_counts[file_idx]["survived"],
                                    "timeouts": per_file_counts[file_idx]["timeouts"],
                                    "gaps": per_file_gaps[file_idx],
                                    "records": per_file_records[file_idx],
                                    "raw_bytes": len(rec_json.encode("utf-8")),
                                    "raw_tokens": estimate_tokens(rec_json),
                                },
                                f".invaris/runs/{run_id}/gate2.mutants.json",
                            )
            finally:
                shutil.rmtree(tmp_parent, ignore_errors=True)

    # Deterministic final ordering across all cached + newly evaluated mutants & findings
    all_records_with_blocking.sort(key=lambda pair: _mutant_record_sort_key(pair[0]))
    all_mutant_records: list[dict] = []
    blocking_findings: list[Finding] = []
    for rec, blocking in all_records_with_blocking:
        all_mutant_records.append(rec)
        if rec.get("status") == "survived":
            if blocking:
                blocking_findings.append(_mutant_finding(rec, contract.tools.test))
            else:
                gaps.append(
                    f"advisory surviving mutant at {rec['file_path']}:{rec['line_no']}: "
                    f"`{rec['original_snippet']}` -> `{rec['mutated_snippet']}`"
                )

    if budget_reached:
        t_cap = contract.budgets.gate2_timeout_s
        gaps.append(
            f"mutation_budget_reached: evaluated {evaluated_so_far}/{total_candidates} "
            f"mutants (max_mutants_per_run={max_muts}, timeout={t_cap}s)."
        )

    # Persist artifacts: count only human-readable mutation runner log (not internal JSON)
    log_text = "\n".join(raw_log_lines) + "\n"
    log_art, log_bytes = db.write_artifact(run_id, "gate2.mutation.log", log_text)
    raw_bytes_total += log_bytes
    raw_tokens_total += estimate_tokens(log_text)

    mut_text = json.dumps(all_mutant_records, indent=2) + "\n"
    mut_art, _mut_bytes = db.write_artifact(run_id, "gate2.mutants.json", mut_text)

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    tool_ms_total = min(elapsed_ms, _merged_wall_ms(tool_intervals))

    if baseline_inconclusive is not None:
        baseline_inconclusive.artifact_path = log_art
        baseline_inconclusive.raw_bytes = raw_bytes_total
        baseline_inconclusive.raw_tokens_est = raw_tokens_total
        baseline_inconclusive.elapsed_ms = elapsed_ms
        baseline_inconclusive.tool_elapsed_ms = tool_ms_total
        return Gate2Result(
            outcomes=[baseline_inconclusive],
            killed=killed,
            survived=survived,
            timeouts=timeouts,
            errors=errors,
            cached_files=cached_files,
            cache_hits=cache_hits,
            gaps=gaps,
            raw_bytes_suppressed=raw_bytes_total,
            raw_tokens_est=raw_tokens_total,
            elapsed_ms=elapsed_ms,
            tool_elapsed_ms=tool_ms_total,
            mutants_artifact_path=mut_art,
        )

    if blocking_findings:
        status = CHECK_FAIL
        reason = f"{len(blocking_findings)} surviving mutant(s) on high-risk hunks"
    elif errors > 0:
        status = CHECK_INCONCLUSIVE
        reason = f"{errors} mutant execution error(s)"
        blocking_findings = [
            Finding(
                gate=2,
                kind="tool_error",
                attribution="environment",
                location="",
                rule="mutation_runner_error",
                summary=reason,
            )
        ]
    else:
        status = CHECK_PASS
        reason = f"killed={killed}, survived={survived}, timeout={timeouts}"

    outcome = CheckOutcome(
        check_id="gate2.mutation",
        gate=2,
        status=status,
        decisive=True,
        cached=bool(cached_files and not uncached_plan),
        elapsed_ms=elapsed_ms,
        tool_elapsed_ms=tool_ms_total,
        tool_version=tool_ver,
        reason=reason,
        findings=blocking_findings,
        raw_bytes=raw_bytes_total,
        raw_tokens_est=raw_tokens_total,
        artifact_path=mut_art,
    )
    return Gate2Result(
        outcomes=[outcome],
        killed=killed,
        survived=survived,
        timeouts=timeouts,
        errors=errors,
        cached_files=cached_files,
        cache_hits=cache_hits,
        gaps=gaps,
        raw_bytes_suppressed=raw_bytes_total,
        raw_tokens_est=raw_tokens_total,
        elapsed_ms=elapsed_ms,
        tool_elapsed_ms=tool_ms_total,
        mutants_artifact_path=mut_art,
    )
