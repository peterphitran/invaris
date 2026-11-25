"""Gate 1 adapter: impact-selected pytest, per-test coverage map, diff branch coverage, cache."""

from __future__ import annotations

import ast
import json
import os
import tempfile
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from invaris.adapters.base import run_command, to_rel_path
from invaris.contract import Contract, matches_any_glob, resolve_repo_python
from invaris.dedup import TestFailure, deduplicate_failures
from invaris.evidence_db import EvidenceDB
from invaris.head_baseline import attribute_failures
from invaris.pytest_targets import assert_safe_pytest_argv, build_pytest_target_plan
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
)

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "_plugins"
PYTEST_CONFIG_FILES = ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini")


@dataclass
class Gate1Result:
    outcomes: list[CheckOutcome]
    pre_existing_findings: list[Finding] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    total_tests: int = 0
    ran_tests: int = 0
    cached_tests: int = 0
    skipped_by_impact: int = 0
    cache_hits: int = 0
    diff_branch_cov_pct: float | None = None
    raw_bytes_suppressed: int = 0
    raw_tokens_est: int = 0
    elapsed_ms: int = 0
    tool_elapsed_ms: int = 0
    findings_details_path: str = ""
    collected_counts_by_file: dict[str, int] = field(default_factory=dict)
    pytest_version: str = ""

    @property
    def tests_skipped_by_impact_or_cache(self) -> int:
        return self.skipped_by_impact + self.cached_tests

    def summary_line(self, gate_verdict: str) -> str:
        cov_str = (
            f"{self.diff_branch_cov_pct:.0f}%" if self.diff_branch_cov_pct is not None else "n/a"
        )
        sec = self.elapsed_ms / 1000.0
        parts = [f"ran: {self.ran_tests}/{self.total_tests} tests"]
        if self.cached_tests:
            parts.append(f"cached: {self.cached_tests}")
        parts.append(f"diff_branch_cov: {cov_str}")
        parts.append(f"{sec:.2f}s")
        return f"{gate_verdict} ({', '.join(parts)})"


# ---------------------------------------------------------------------------
# AST import graph & impact utilities
# ---------------------------------------------------------------------------


def _module_names_for_file(rel_path: str) -> list[str]:
    if not rel_path.endswith(".py"):
        return []
    parts = list(Path(rel_path).parts)
    if not parts:
        return []
    stem = Path(parts[-1]).stem
    if stem == "__init__":
        mod_parts = parts[:-1]
    else:
        mod_parts = [*parts[:-1], stem]
    names: list[str] = []
    if mod_parts:
        names.append(".".join(mod_parts))
    if len(mod_parts) >= 2 and mod_parts[0] == "src":
        names.append(".".join(mod_parts[1:]))
    if len(mod_parts) == 2 and mod_parts[0] == "tests":
        names.append(mod_parts[1])
    return names


def _package_prefix_for_file(rel_path: str) -> list[str]:
    parts = list(Path(rel_path).parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if not parts:
        return []
    if Path(parts[-1]).stem == "__init__":
        return parts[:-1]
    return parts[:-1]


def build_import_graph(
    repo_root: Path,
    repo_files: Sequence[str],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Return `(imports_of, importers_of)` maps of repo-relative `.py` paths."""
    py_files = [f for f in repo_files if f.endswith(".py")]
    module_to_file: dict[str, str] = {}
    for rel in py_files:
        for mod in _module_names_for_file(rel):
            module_to_file.setdefault(mod, rel)

    imports_of: dict[str, set[str]] = {f: set() for f in py_files}
    importers_of: dict[str, set[str]] = {f: set() for f in py_files}

    def _resolve(dotted: str) -> str | None:
        cur = dotted
        while cur:
            if cur in module_to_file:
                return module_to_file[cur]
            if "." not in cur:
                break
            cur = cur.rsplit(".", 1)[0]
        return None

    for rel in py_files:
        path = repo_root / rel
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        pkg = _package_prefix_for_file(rel)
        targets: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    hit = _resolve(alias.name)
                    if hit and hit != rel:
                        targets.add(hit)
            elif isinstance(node, ast.ImportFrom):
                base_parts: list[str]
                if node.level > 0:
                    up = node.level - 1
                    if up <= len(pkg):
                        base_parts = pkg[: len(pkg) - up] if up else list(pkg)
                    else:
                        base_parts = []
                    if node.module:
                        base_parts.extend(node.module.split("."))
                else:
                    base_parts = node.module.split(".") if node.module else []
                base_mod = ".".join(base_parts)
                if base_mod:
                    hit = _resolve(base_mod)
                    if hit and hit != rel:
                        targets.add(hit)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub = f"{base_mod}.{alias.name}" if base_mod else alias.name
                    hit = _resolve(sub)
                    if hit and hit != rel:
                        targets.add(hit)
        imports_of[rel] = targets
        for tgt in targets:
            importers_of.setdefault(tgt, set()).add(rel)

    return imports_of, importers_of


def _bfs(seeds: Sequence[str], adj: dict[str, set[str]]) -> set[str]:
    visited = set(seeds)
    q = deque(visited)
    while q:
        cur = q.popleft()
        for nxt in adj.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                q.append(nxt)
    return visited


def _conftest_chain(test_file: str, all_repo_files: set[str]) -> list[str]:
    p = Path(test_file).parent
    found: list[str] = []
    while True:
        cand = "conftest.py" if str(p) in ("", ".") else f"{p.as_posix()}/conftest.py"
        if cand in all_repo_files:
            found.append(cand)
        if str(p) in ("", "."):
            break
        p = p.parent
    return sorted(found)


def _under_any_dir(rel_path: str, dirs: Sequence[str]) -> bool:
    for d in dirs:
        if d in ("", "."):
            return True
        if rel_path == d or rel_path.startswith(f"{d}/"):
            return True
    return False


# ---------------------------------------------------------------------------
# Subprocess helpers (probe, collect, execute)
# ---------------------------------------------------------------------------


def _pytest_env(
    repo_root: Path,
    report_path: Path,
    *,
    coverage_context: bool,
    base_env: Mapping[str, str] | None,
    nodeids_file: Path | None = None,
) -> dict[str, str]:
    env = dict(base_env) if base_env is not None else dict(os.environ)
    py_paths: list[str] = []
    if (repo_root / "src").is_dir():
        py_paths.append(str(repo_root / "src"))
    py_paths.append(str(repo_root))
    py_paths.append(str(PLUGIN_DIR))
    existing = env.get("PYTHONPATH", "")
    if existing:
        py_paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(py_paths)
    env["INVARIS_PYTEST_REPORT"] = str(report_path)
    env["INVARIS_COVERAGE_CONTEXT"] = "1" if coverage_context else "0"
    env["INVARIS_REPO_ROOT"] = str(repo_root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if nodeids_file is not None:
        env["INVARIS_NODEIDS_FILE"] = str(nodeids_file)
    else:
        env.pop("INVARIS_NODEIDS_FILE", None)
    return env


def _probe_gate1_tools(
    python_exe: str,
    repo_root: Path,
    timeout_s: float,
    env: Mapping[str, str] | None,
) -> tuple[str | None, str, str, int]:
    """Return `(tool_version, error_rule, error_summary, elapsed_ms)` verifying pytest+coverage."""
    code = (
        "import importlib.util, sys\n"
        "missing = [m for m in ('pytest', 'coverage') if importlib.util.find_spec(m) is None]\n"
        "if missing:\n"
        "    print('MISSING:' + ','.join(missing))\n"
        "    sys.exit(10)\n"
        "import pytest, coverage\n"
        "print(f'pytest-{pytest.__version__}+coverage-{coverage.__version__}')\n"
    )
    res = run_command(
        [python_exe, "-c", code], cwd=repo_root, timeout_s=min(10.0, timeout_s), env=env
    )
    ms = res.elapsed_ms
    if res.missing_binary:
        return None, "tool_missing", f"Python interpreter not found: {python_exe}", ms
    if res.timed_out:
        return None, "timeout", f"Tool probe timed out ({python_exe})", ms
    if res.returncode == 10 or "MISSING:" in res.stdout:
        missing = res.stdout.strip().removeprefix("MISSING:")
        return (
            None,
            "tool_missing",
            f"Required Gate 1 module(s) missing in `{python_exe}`: {missing}. "
            f"Install {missing} in the target environment.",
            ms,
        )
    if res.returncode != 0:
        msg = res.combined_output.strip()[:180]
        return (
            None,
            "tool_error",
            f"Gate 1 environment probe failed (rc={res.returncode}): {msg}",
            ms,
        )
    ver = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else "pytest+coverage"
    return ver, "", "", ms


def _extra_pytest_args(test_cmd: Sequence[str] | None) -> list[str]:
    """Preserve user flags from `[tools].test` (e.g. `-q`, `-m ...`), stripping binary & `-p`."""
    if not test_cmd:
        return ["-q"]
    args = list(test_cmd)
    if args and Path(args[0]).name.startswith("pytest"):
        args = args[1:]
    elif len(args) >= 3 and args[1] == "-m" and args[2] == "pytest":
        args = args[3:]
    return args or ["-q"]


# ---------------------------------------------------------------------------
# Diff line & branch coverage computation
# ---------------------------------------------------------------------------


def _ast_executable_lines(source: str) -> set[int]:
    """Fallback executable line set when a new/changed file was never executed by any test."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                ds = node.body[0]
                end = getattr(ds, "end_lineno", ds.lineno) or ds.lineno
                docstrings.update(range(ds.lineno, end + 1))
    exec_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt) and node.lineno not in docstrings:
            exec_lines.add(node.lineno)
    return exec_lines


def _compute_file_diff_coverage(
    change: FileChange,
    cov_entry: dict | None,
) -> dict:
    changed = changed_line_numbers(change)
    if not changed or change.working_content is None:
        return {"covered": 0, "total": 0, "pct": None, "missing_lines": [], "missing_branches": []}

    if cov_entry is not None:
        exec_l = set(cov_entry.get("executed_lines") or [])
        miss_l = set(cov_entry.get("missing_lines") or [])
        exec_b = [list(b) for b in (cov_entry.get("executed_branches") or [])]
        miss_b = [list(b) for b in (cov_entry.get("missing_branches") or [])]

        cov_lines = sorted(exec_l & changed)
        uncov_lines = sorted(miss_l & changed)
        cov_branches = [b for b in exec_b if b[0] in changed or b[1] in changed]
        uncov_branches = [b for b in miss_b if b[0] in changed or b[1] in changed]

        covered = len(cov_lines) + len(cov_branches)
        total = covered + len(uncov_lines) + len(uncov_branches)
        pct = round(100.0 * covered / total, 1) if total > 0 else None
        return {
            "covered": covered,
            "total": total,
            "pct": pct,
            "missing_lines": uncov_lines,
            "missing_branches": uncov_branches,
        }

    # File was not executed at all by any test.
    exec_changed = sorted(_ast_executable_lines(change.working_content) & changed)
    if not exec_changed:
        return {"covered": 0, "total": 0, "pct": None, "missing_lines": [], "missing_branches": []}
    return {
        "covered": 0,
        "total": len(exec_changed),
        "pct": 0.0,
        "missing_lines": exec_changed,
        "missing_branches": [],
    }


def _extract_impact_mapping(
    cov_files: dict[str, dict],
    repo_root: Path,
) -> dict[str, dict[str, list[int]]]:
    """Invert coverage JSON `contexts` into `{test_node_id: {rel_file: [lines...]}}`."""
    mapping: dict[str, dict[str, list[int]]] = {}
    for raw_path, fdata in cov_files.items():
        rel = to_rel_path(raw_path, repo_root)
        contexts = fdata.get("contexts") or {}
        for line_str, ctx_list in contexts.items():
            try:
                ln = int(line_str)
            except ValueError:
                continue
            for ctx in ctx_list:
                if not ctx:
                    continue
                mapping.setdefault(str(ctx), {}).setdefault(rel, []).append(ln)
    return mapping


# ---------------------------------------------------------------------------
# Main Gate 1 orchestrator
# ---------------------------------------------------------------------------


def _inconclusive_gate1(
    rule: str,
    summary: str,
    raw_output: str,
    run_id: str,
    db: EvidenceDB,
    elapsed_ms: int,
    *,
    tool_elapsed_ms: int = 0,
    gap: str = "",
    tool_version: str = "",
) -> Gate1Result:
    text = raw_output or summary + "\n"
    art_rel, art_bytes = db.write_artifact(run_id, "gate1.error.log", text)
    raw_toks = estimate_tokens(text)
    finding = Finding(
        gate=1,
        kind="tool_error",
        attribution="environment",
        location="",
        rule=rule,
        summary=summary[:240],
    )
    outcome = CheckOutcome(
        check_id="gate1.tests",
        gate=1,
        status=CHECK_INCONCLUSIVE,
        decisive=True,
        elapsed_ms=elapsed_ms,
        tool_elapsed_ms=tool_elapsed_ms,
        tool_version=tool_version,
        reason=summary[:160],
        findings=[finding],
        raw_bytes=art_bytes,
        raw_tokens_est=raw_toks,
        artifact_path=art_rel,
    )
    return Gate1Result(
        outcomes=[outcome],
        gaps=[gap] if gap else [],
        raw_bytes_suppressed=art_bytes,
        raw_tokens_est=raw_toks,
        elapsed_ms=elapsed_ms,
        tool_elapsed_ms=tool_elapsed_ms,
    )


def run_gate1(
    snapshot: Snapshot,
    contract: Contract,
    db: EvidenceDB,
    run_id: str,
    *,
    no_cache: bool = False,
    env: Mapping[str, str] | None = None,
    repo_files: Sequence[str] | None = None,
    import_graph: tuple[dict[str, set[str]], dict[str, set[str]]] | None = None,
) -> Gate1Result:
    """Execute Gate 1 (impact selection, pytest+coverage, dedup, HEAD attribution, diff cov)."""
    t0 = time.monotonic()
    root = snapshot.repo_root
    timeout_s = contract.budgets.gate1_timeout_s
    deadline = t0 + timeout_s
    raw_bytes_total = 0
    raw_tokens_total = 0
    tool_ms_total = 0
    gaps: list[str] = []

    if contract.tools.test is None:
        return _inconclusive_gate1(
            "unconfigured",
            "No [tools].test command configured in .invaris/contract.toml.",
            "",
            run_id,
            db,
            int((time.monotonic() - t0) * 1000),
            gap="Configure [tools].test in .invaris/contract.toml to enable Gate 1.",
        )

    python_exe = resolve_repo_python(root, contract)
    tool_ver, err_rule, err_msg, probe_ms = _probe_gate1_tools(python_exe, root, timeout_s, env)
    tool_ms_total += probe_ms
    if tool_ver is None:
        return _inconclusive_gate1(
            err_rule,
            err_msg,
            err_msg + "\n",
            run_id,
            db,
            int((time.monotonic() - t0) * 1000),
            tool_elapsed_ms=tool_ms_total,
            gap=err_msg,
        )

    repo_file_list = list(repo_files) if repo_files is not None else list_repo_files(root)
    repo_file_set = set(repo_file_list)
    imports_of, importers_of = (
        import_graph if import_graph is not None else build_import_graph(root, repo_file_list)
    )
    pytest_cfg_present = [f for f in PYTEST_CONFIG_FILES if f in repo_file_set]
    extra_args = _extra_pytest_args(contract.tools.test)

    # --- Step 1: Collect tests ---
    with tempfile.TemporaryDirectory(prefix="inv24-g1-") as tmp_str:
        tmp_dir = Path(tmp_str)
        collect_json = tmp_dir / "collect.json"
        col_remaining = max(1.0, deadline - time.monotonic())
        col_env = _pytest_env(root, collect_json, coverage_context=False, base_env=env)
        col_cmd = [
            python_exe,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "--no-header",
            "-p",
            "invaris_gate1_plugin",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:tach",
        ]
        assert_safe_pytest_argv(col_cmd)
        col_res = run_command(col_cmd, cwd=root, timeout_s=col_remaining, env=col_env)
        tool_ms_total += col_res.elapsed_ms
        col_text = col_res.combined_output or "(empty)\n"
        col_art, _col_bytes = db.write_artifact(run_id, "gate1.collect.log", col_text)

        if col_res.timed_out:
            return _inconclusive_gate1(
                "timeout",
                f"pytest collection timed out after {col_remaining:.1f}s",
                col_res.combined_output,
                run_id,
                db,
                int((time.monotonic() - t0) * 1000),
                tool_elapsed_ms=tool_ms_total,
                tool_version=tool_ver,
            )
        if col_res.missing_binary or col_res.error or not collect_json.is_file():
            return _inconclusive_gate1(
                "runner_error",
                col_res.error or f"pytest collection failed (rc={col_res.returncode})",
                col_res.combined_output,
                run_id,
                db,
                int((time.monotonic() - t0) * 1000),
                tool_elapsed_ms=tool_ms_total,
                tool_version=tool_ver,
            )

        col_data = json.loads(collect_json.read_text(encoding="utf-8"))
        collected_nodeids: list[str] = list(col_data.get("collected") or [])
        collect_failures = [
            TestFailure.from_plugin_dict(f) for f in (col_data.get("failures") or [])
        ]

        if col_res.returncode not in (0, 2, 5) and not collect_failures:
            return _inconclusive_gate1(
                "runner_error",
                f"pytest collection exited unexpectedly (rc={col_res.returncode})",
                col_res.combined_output,
                run_id,
                db,
                int((time.monotonic() - t0) * 1000),
                tool_elapsed_ms=tool_ms_total,
                tool_version=tool_ver,
            )

        total_tests = len(collected_nodeids)
        if total_tests == 0 and not collect_failures:
            return _inconclusive_gate1(
                "no_tests",
                "No pytest tests collected in repository.",
                col_res.combined_output,
                run_id,
                db,
                int((time.monotonic() - t0) * 1000),
                tool_elapsed_ms=tool_ms_total,
                gap="Add pytest tests before Gate 1 can award PASS.",
                tool_version=tool_ver,
            )

        # --- Step 2: Impact selection & hybrid cold-start seeding ---
        changed_py = [c.path for c in snapshot.changes if c.path.endswith((".py", ".pyi"))]
        changed_conftest_dirs = [
            "" if str(Path(c.path).parent) in ("", ".") else Path(c.path).parent.as_posix()
            for c in snapshot.changes
            if Path(c.path).name == "conftest.py"
        ]
        pytest_cfg_changed = any(c.path in PYTEST_CONFIG_FILES for c in snapshot.changes)

        warm = db.has_impact_map()
        seeding_run = False
        from_file_level_ast = False
        collected_set = set(collected_nodeids)

        if not warm:
            if total_tests <= contract.budgets.cold_start_max_tests:
                selected_nodes = list(collected_nodeids)
                seeding_run = True
            else:
                gaps.append(
                    f"impact_map_partial: {total_tests} tests exceed cold_start_max_tests "
                    f"({contract.budgets.cold_start_max_tests}); using AST import-graph selection."
                )
                affected = _bfs(changed_py, importers_of)
                selected_set = {
                    nid
                    for nid in collected_nodeids
                    if nid.split("::", 1)[0] in affected
                    or _under_any_dir(nid.split("::", 1)[0], changed_conftest_dirs)
                }
                if pytest_cfg_changed or (not selected_set and not changed_py):
                    selected_nodes = collected_nodeids[: contract.budgets.cold_start_max_tests]
                else:
                    selected_nodes = sorted(selected_set)
                    from_file_level_ast = True
                seeding_run = True
        else:
            db.prune_impact_map(collected_set)
            if pytest_cfg_changed:
                selected_nodes = list(collected_nodeids)
            else:
                affected = _bfs(changed_py, importers_of)
                from_map = db.tests_impacted_by_files(sorted(affected))
                from_ast = {nid for nid in collected_nodeids if nid.split("::", 1)[0] in affected}
                from_conftest = {
                    nid
                    for nid in collected_nodeids
                    if _under_any_dir(nid.split("::", 1)[0], changed_conftest_dirs)
                }
                selected_nodes = sorted((from_map | from_ast | from_conftest) & collected_set)

        skipped_by_impact = max(0, total_tests - len(selected_nodes))

        # --- Step 3: Per-test-file edit-loop cache lookup ---
        nodes_by_file: dict[str, list[str]] = {}
        for nid in collected_nodeids:
            nodes_by_file.setdefault(nid.split("::", 1)[0], []).append(nid)

        def _test_file_closure_hash(tfile: str, nodes: Sequence[str]) -> str:
            deps = _bfs([tfile], imports_of)
            cov_files_prev = db.covered_files_for_test_file(tfile)
            conftests = _conftest_chain(tfile, repo_file_set)
            closure_paths = sorted(
                (deps | cov_files_prev | set(conftests) | set(pytest_cfg_present)) & repo_file_set
            )
            tokens = [
                f"gate1.pytest:{tfile}",
                tool_ver,
                *extra_args,
                *sorted(nodes),
            ]
            return compute_closure_hash(root, closure_paths, extra_tokens=tokens)

        cache_hits = 0
        cached_tests = 0
        cached_failures: list[TestFailure] = []
        nodes_to_run: list[str] = []
        file_hashes: dict[str, str] = {}

        if selected_nodes:
            selected_by_file: dict[str, list[str]] = {}
            for nid in selected_nodes:
                selected_by_file.setdefault(nid.split("::", 1)[0], []).append(nid)
            for tfile, fnodes in sorted(selected_by_file.items()):
                chash = _test_file_closure_hash(tfile, fnodes)
                file_hashes[tfile] = chash
                hit = (
                    None
                    if (no_cache or seeding_run)
                    else db.lookup_cache(f"gate1.pytest:{tfile}", chash, tool_ver)
                )
                if hit is not None:
                    cache_hits += 1
                    cached_tests += len(fnodes)
                    for raw_f in hit["summary"].get("failures", []):
                        cached_failures.append(TestFailure.from_plugin_dict(raw_f))
                    raw_b = int(hit["summary"].get("raw_bytes", 0))
                    raw_bytes_total += raw_b
                    raw_tokens_total += int(hit["summary"].get("raw_tokens", raw_b // 4))
                else:
                    nodes_to_run.extend(fnodes)
        elif warm and not collect_failures:
            # Zero Python/config files affected (e.g., unchanged candidate or docs-only edit).
            # Check per-test-file cache across collected files to verify cached health cleanly.
            all_hit = True
            for tfile, fnodes in sorted(nodes_by_file.items()):
                chash = _test_file_closure_hash(tfile, fnodes)
                file_hashes[tfile] = chash
                hit = (
                    None if no_cache else db.lookup_cache(f"gate1.pytest:{tfile}", chash, tool_ver)
                )
                if hit is not None:
                    cache_hits += 1
                    cached_tests += len(fnodes)
                    for raw_f in hit["summary"].get("failures", []):
                        cached_failures.append(TestFailure.from_plugin_dict(raw_f))
                    raw_b = int(hit["summary"].get("raw_bytes", 0))
                    raw_bytes_total += raw_b
                    raw_tokens_total += int(hit["summary"].get("raw_tokens", raw_b // 4))
                else:
                    all_hit = False
                    if no_cache:
                        nodes_to_run.extend(fnodes)
            if all_hit and cached_tests > 0:
                # All tests were served by cache rather than impact-skipped.
                skipped_by_impact = 0

        # --- Step 4: Execute uncached selected tests under coverage.py ---
        ran_tests = 0
        run_failures: list[TestFailure] = []
        cov_files_norm: dict[str, dict] = {}
        pytest_art_rel = col_art

        if nodes_to_run:
            run_remaining = deadline - time.monotonic()
            if run_remaining <= 0.1:
                return _inconclusive_gate1(
                    "timeout",
                    f"Gate 1 budget ({timeout_s}s) exhausted before test execution.",
                    "",
                    run_id,
                    db,
                    int((time.monotonic() - t0) * 1000),
                    tool_elapsed_ms=tool_ms_total,
                    tool_version=tool_ver,
                )

            cov_data_file = tmp_dir / ".coverage"
            cov_json_file = tmp_dir / "cov.json"
            cov_rc_file = tmp_dir / ".invaris_coveragerc"
            # Isolate from repo `.coveragerc` settings like `parallel = true` or custom `include`.
            cov_rc_file.write_text("[run]\nbranch = True\nparallel = False\n", encoding="utf-8")
            run_report_json = tmp_dir / "run.json"
            source_arg = "src" if (root / "src").is_dir() else "."
            omit_arg = "*/.venv/*,*/venv/*,*/.invaris/*,*/site-packages/*,*/dist-packages/*"
            known_counts = {tf: len(ns) for tf, ns in nodes_by_file.items()}
            target_plan = build_pytest_target_plan(
                nodes_to_run,
                tmp_dir,
                known_counts_by_file=known_counts,
                from_file_level_ast=from_file_level_ast,
                tag="gate1",
            )
            run_env = _pytest_env(
                root,
                run_report_json,
                coverage_context=True,
                base_env=env,
                nodeids_file=target_plan.nodeids_file,
            )
            run_cmd = [
                python_exe,
                "-m",
                "coverage",
                "run",
                f"--rcfile={cov_rc_file}",
                "--branch",
                f"--data-file={cov_data_file}",
                f"--source={source_arg}",
                f"--omit={omit_arg}",
                "-m",
                "pytest",
                "-p",
                "invaris_gate1_plugin",
                "-p",
                "no:cacheprovider",
                "-p",
                "no:tach",
                "--no-header",
                *extra_args,
                *target_plan.argv_targets,
            ]
            assert_safe_pytest_argv(run_cmd)
            run_res = run_command(run_cmd, cwd=root, timeout_s=run_remaining, env=run_env)
            tool_ms_total += run_res.elapsed_ms
            pytest_text = run_res.combined_output or "(empty)\n"
            pytest_art_rel, pytest_bytes = db.write_artifact(
                run_id, "gate1.pytest.log", pytest_text
            )
            pytest_tokens = estimate_tokens(pytest_text)
            raw_bytes_total += pytest_bytes
            raw_tokens_total += pytest_tokens

            if run_res.timed_out:
                return _inconclusive_gate1(
                    "timeout",
                    f"Gate 1 pytest execution timed out after {run_remaining:.1f}s.",
                    run_res.combined_output,
                    run_id,
                    db,
                    int((time.monotonic() - t0) * 1000),
                    tool_elapsed_ms=tool_ms_total,
                    tool_version=tool_ver,
                )
            if run_res.missing_binary or run_res.error or not run_report_json.is_file():
                return _inconclusive_gate1(
                    "runner_error",
                    run_res.error or f"pytest runner crashed (rc={run_res.returncode})",
                    run_res.combined_output,
                    run_id,
                    db,
                    int((time.monotonic() - t0) * 1000),
                    tool_elapsed_ms=tool_ms_total,
                    tool_version=tool_ver,
                )

            run_data = json.loads(run_report_json.read_text(encoding="utf-8"))
            run_failures = [
                TestFailure.from_plugin_dict(f) for f in (run_data.get("failures") or [])
            ]
            passed_nodes = list(run_data.get("passed") or [])
            skipped_nodes = list(run_data.get("skipped") or [])
            failed_node_set = {f.nodeid for f in run_failures if f.nodeid}
            ran_tests = len(set(passed_nodes) | set(skipped_nodes) | failed_node_set)

            if run_res.returncode not in (0, 1, 5) and not run_failures:
                return _inconclusive_gate1(
                    "runner_error",
                    f"pytest exited unexpectedly (rc={run_res.returncode})",
                    run_res.combined_output,
                    run_id,
                    db,
                    int((time.monotonic() - t0) * 1000),
                    tool_elapsed_ms=tool_ms_total,
                    tool_version=tool_ver,
                )

            # Export coverage JSON with dynamic contexts and update test_impact_map
            if cov_data_file.is_file():
                cj_res = run_command(
                    [
                        python_exe,
                        "-m",
                        "coverage",
                        "json",
                        f"--rcfile={cov_rc_file}",
                        "--show-contexts",
                        f"--data-file={cov_data_file}",
                        "-o",
                        str(cov_json_file),
                    ],
                    cwd=root,
                    timeout_s=min(15.0, max(3.0, deadline - time.monotonic())),
                    env=env,
                )
                tool_ms_total += cj_res.elapsed_ms
                if cj_res.returncode == 0 and cov_json_file.is_file():
                    cov_text = cov_json_file.read_text(encoding="utf-8")
                    # Persist coverage JSON for query_evidence, but do NOT count internal
                    # machine-only JSON toward raw_bytes_suppressed / raw_tokens_est.
                    db.write_artifact(run_id, "gate1.coverage.json", cov_text)
                    cov_obj = json.loads(cov_text)
                    raw_files = cov_obj.get("files") or {}
                    for raw_p, fdata in raw_files.items():
                        cov_files_norm[to_rel_path(raw_p, root)] = fdata
                    impact_map = _extract_impact_mapping(raw_files, root)
                    db.update_impact_map(impact_map, snapshot.base_sha)

            # Populate per-test-file cache for passing test files immediately; failing test files
            # are cached right after HEAD attribution (Step 5) so attribution is preserved too.
            ran_by_file: dict[str, list[str]] = {}
            fail_by_file: dict[str, list[dict]] = {}
            if run_res.returncode in (0, 1):
                for nid in nodes_to_run:
                    ran_by_file.setdefault(nid.split("::", 1)[0], []).append(nid)
                for raw_f in run_data.get("failures") or []:
                    tf = str(raw_f.get("nodeid", "")).split("::", 1)[0]
                    fail_by_file.setdefault(tf, []).append(raw_f)
                n_ran_total = max(1, len(nodes_to_run))
                for tfile, fnodes in ran_by_file.items():
                    if not fail_by_file.get(tfile):
                        chash = _test_file_closure_hash(tfile, fnodes)
                        share_b = max(1, (pytest_bytes * len(fnodes)) // n_ran_total)
                        share_t = max(1, (pytest_tokens * len(fnodes)) // n_ran_total)
                        db.store_cache(
                            f"gate1.pytest:{tfile}",
                            chash,
                            tool_ver,
                            CHECK_PASS,
                            {
                                "failures": [],
                                "raw_bytes": share_b,
                                "raw_tokens": share_t,
                            },
                            pytest_art_rel,
                        )
        else:
            ran_by_file = {}
            fail_by_file = {}
            pytest_bytes = 0
            pytest_tokens = 0

        # --- Step 5: Isolated HEAD baseline attribution & root-cause deduplication ---
        # Reuse cached attributions only when the cached failure was attributed against the
        # exact same `base_sha`; otherwise run isolated HEAD baseline attribution.
        all_failures = collect_failures + cached_failures + run_failures
        need_attr = [
            f
            for f in all_failures
            if f.cached_base_sha != snapshot.base_sha
            or f.attribution not in ("pre_existing", "patch_introduced")
        ]
        patch_findings: list[Finding] = []
        pre_existing_findings: list[Finding] = []
        findings_details_path = ""

        if all_failures:
            if need_attr:
                attr_budget = max(5.0, deadline - time.monotonic())
                attr_res = attribute_failures(
                    root,
                    snapshot.base_sha,
                    need_attr,
                    python_exe,
                    attr_budget,
                    env=env,
                )
                tool_ms_total += attr_res.tool_elapsed_ms
                if attr_res.raw_output:
                    _hb_art, hb_bytes = db.write_artifact(
                        run_id, "gate1.head_baseline.log", attr_res.raw_output
                    )
                    raw_bytes_total += hb_bytes
                    raw_tokens_total += estimate_tokens(attr_res.raw_output)
                if attr_res.worktree_error:
                    gaps.append(f"head_baseline_error: {attr_res.worktree_error[:160]}")
                for f in need_attr:
                    f.attribution = attr_res.attributions.get(f.nodeid, "unknown")

            # Cache failing test files now that HEAD attribution is known (never cache "unknown").
            attr_by_node = {f.nodeid: f.attribution for f in all_failures}
            n_ran_total = max(1, len(nodes_to_run))
            for tfile, fnodes in ran_by_file.items():
                t_fails = fail_by_file.get(tfile)
                if not t_fails:
                    continue
                if any(attr_by_node.get(str(rf.get("nodeid", ""))) == "unknown" for rf in t_fails):
                    continue
                enriched = [
                    {
                        **rf,
                        "attribution": attr_by_node.get(str(rf.get("nodeid", "")), "unknown"),
                        "base_sha": snapshot.base_sha,
                    }
                    for rf in t_fails
                ]
                chash = _test_file_closure_hash(tfile, fnodes)
                share_b = max(1, (pytest_bytes * len(fnodes)) // n_ran_total)
                share_t = max(1, (pytest_tokens * len(fnodes)) // n_ran_total)
                db.store_cache(
                    f"gate1.pytest:{tfile}",
                    chash,
                    tool_ver,
                    CHECK_FAIL,
                    {
                        "failures": enriched,
                        "raw_bytes": share_b,
                        "raw_tokens": share_t,
                    },
                    pytest_art_rel,
                )

            groups = deduplicate_failures(
                all_failures, protected_test_globs=contract.integrity.protected_test_globs
            )
            detail_records = []
            for grp in groups:
                finding = grp.to_finding(contract.tools.test)
                detail_records.append(
                    {
                        "root_cause_hash": grp.root_cause_hash,
                        "phase": grp.phase,
                        "exc_type": grp.exc_type,
                        "exc_message": grp.exc_message,
                        "location": grp.location,
                        "attribution": grp.attribution,
                        "affected_tests": grp.affected_count,
                        "nodeids": grp.nodeids,
                        "minimal_command": finding.minimal_cmd,
                        "longrepr_sample": grp.longrepr_sample,
                    }
                )
                if grp.attribution == "pre_existing" and not contract.gate1.fail_on_pre_existing:
                    pre_existing_findings.append(finding)
                else:
                    patch_findings.append(finding)

            det_text = json.dumps(detail_records, indent=2) + "\n"
            findings_details_path, _det_bytes = db.write_artifact(
                run_id,
                "gate1.findings.json",
                det_text,
            )

        # --- Step 6: Diff line & branch coverage on changed source files ---
        diff_cov_findings: list[Finding] = []
        tot_cov_items = 0
        tot_exec_items = 0
        diff_cov_records: list[dict] = []

        for ch in snapshot.changes:
            if not ch.path.endswith(".py") or ch.working_content is None:
                continue
            if matches_any_glob(ch.path, contract.integrity.protected_test_globs):
                continue
            if Path(ch.path).name == "conftest.py":
                continue
            tier = contract.risk_tier_for(ch.path)
            min_cov = contract.gate1.min_coverage_for_tier(tier)
            if min_cov <= 0.0:
                continue

            changed_l = changed_line_numbers(ch)
            if not changed_l:
                continue

            cov_entry = cov_files_norm.get(ch.path)
            # Check diff-coverage cache if this file wasn't measured in this run
            dc_key = f"gate1.diffcov:{ch.path}"
            covering_tests = sorted(
                {nid.split("::", 1)[0] for nid in db.tests_impacted_by_files([ch.path])}
            )
            dc_closure = compute_closure_hash(
                root,
                [ch.path, *covering_tests],
                extra_tokens=[
                    dc_key,
                    snapshot.base_sha,
                    tool_ver,
                    f"lines:{sorted(changed_l)}",
                ],
            )

            dc: dict
            if cov_entry is not None:
                dc = _compute_file_diff_coverage(ch, cov_entry)
                db.store_cache(dc_key, dc_closure, tool_ver, CHECK_PASS, dc, pytest_art_rel)
            else:
                dc_hit = None if no_cache else db.lookup_cache(dc_key, dc_closure, tool_ver)
                if dc_hit is not None:
                    dc = dc_hit["summary"]
                else:
                    dc = _compute_file_diff_coverage(ch, None)

            if dc["total"] == 0:
                continue
            tot_cov_items += int(dc["covered"])
            tot_exec_items += int(dc["total"])
            pct = float(dc["pct"])
            diff_cov_records.append({"file": ch.path, "tier": tier, "min_cov": min_cov, **dc})

            if pct < min_cov:
                miss_l = dc["missing_lines"][:5]
                miss_b = dc["missing_branches"][:3]
                first_ln = miss_l[0] if miss_l else (miss_b[0][0] if miss_b else 1)
                detail_bits = []
                if miss_l:
                    detail_bits.append(f"uncovered lines {miss_l}")
                if miss_b:
                    detail_bits.append(f"missed branches {miss_b}")
                detail_str = f" ({'; '.join(detail_bits)})" if detail_bits else ""
                summary = (
                    f"Diff branch coverage on `{ch.path}` ({tier} tier) is "
                    f"{pct:.1f}% < {min_cov:.0f}%{detail_str}."
                )
                if contract.gate1.strict_diff_coverage:
                    diff_cov_findings.append(
                        Finding(
                            gate=1,
                            kind="diff_coverage",
                            attribution="patch_introduced",
                            location=f"{ch.path}:{first_ln}",
                            rule="diff_branch_coverage",
                            summary=summary,
                            file_path=ch.path,
                            line_no=first_ln,
                            minimal_cmd=f"pytest -q --cov={ch.path}",
                        )
                    )
                else:
                    gaps.append(summary)

        diff_cov_pct = (
            round(100.0 * tot_cov_items / tot_exec_items, 1) if tot_exec_items > 0 else None
        )
        dc_art_rel = ""
        if diff_cov_records:
            dc_text = json.dumps(diff_cov_records, indent=2) + "\n"
            dc_art_rel, _dc_bytes = db.write_artifact(run_id, "gate1.diff_coverage.json", dc_text)

        # --- Step 7: Assemble Gate 1 CheckOutcomes ---
        outcomes: list[CheckOutcome] = []
        test_status = CHECK_FAIL if patch_findings else CHECK_PASS
        test_cached = ran_tests == 0 and cached_tests > 0 and not collect_failures
        outcomes.append(
            CheckOutcome(
                check_id="gate1.tests",
                gate=1,
                status=test_status,
                decisive=True,
                cached=test_cached,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                tool_version=tool_ver,
                reason=(
                    f"{len(patch_findings)} patch-introduced failure group(s)"
                    if patch_findings
                    else f"{ran_tests} ran, {cached_tests} cached, {skipped_by_impact} skipped"
                ),
                findings=patch_findings,
                artifact_path=findings_details_path or pytest_art_rel,
            )
        )
        if diff_cov_findings:
            outcomes.append(
                CheckOutcome(
                    check_id="gate1.diff_coverage",
                    gate=1,
                    status=CHECK_FAIL,
                    decisive=True,
                    elapsed_ms=0,
                    tool_version=tool_ver,
                    reason=f"{len(diff_cov_findings)} file(s) below diff branch coverage threshold",
                    findings=diff_cov_findings,
                    artifact_path=dc_art_rel,
                )
            )
        elif diff_cov_pct is not None:
            outcomes.append(
                CheckOutcome(
                    check_id="gate1.diff_coverage",
                    gate=1,
                    status=CHECK_PASS,
                    decisive=True,
                    elapsed_ms=0,
                    tool_version=tool_ver,
                    reason=f"diff branch coverage {diff_cov_pct:.1f}% meets tier thresholds",
                    artifact_path=dc_art_rel,
                )
            )

        pytest_ver_only = tool_ver.split("+", 1)[0].removeprefix("pytest-")
        return Gate1Result(
            outcomes=outcomes,
            pre_existing_findings=pre_existing_findings,
            gaps=gaps,
            total_tests=total_tests,
            ran_tests=ran_tests,
            cached_tests=cached_tests,
            skipped_by_impact=skipped_by_impact,
            cache_hits=cache_hits,
            diff_branch_cov_pct=diff_cov_pct,
            raw_bytes_suppressed=raw_bytes_total,
            raw_tokens_est=raw_tokens_total,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            tool_elapsed_ms=tool_ms_total,
            findings_details_path=findings_details_path,
            collected_counts_by_file={tf: len(ns) for tf, ns in nodes_by_file.items()},
            pytest_version=pytest_ver_only,
        )
