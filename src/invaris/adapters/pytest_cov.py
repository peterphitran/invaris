"""Gate 1 adapter: impact-selected pytest, per-test coverage map, diff branch coverage, cache."""

from __future__ import annotations

import ast
import json
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from invaris.adapters.base import run_command, to_rel_path
from invaris.artifacts import (
    GATE1_DIFF_COVERAGE_ARTIFACT,
    GATE1_FINDINGS_ARTIFACT,
    DiffCoverageRecord,
    Gate1FindingRecord,
    serialize_gate1_diff_coverage,
    serialize_gate1_findings,
)
from invaris.contract import Contract, matches_any_glob, resolve_repo_python
from invaris.coverage_sqlite import (
    extract_typed_coverage_from_sqlite as _extract_typed_coverage_from_sqlite,
)
from invaris.coverage_sqlite import (
    merge_coverage_into_sqlite as _merge_coverage_into_sqlite,
)
from invaris.dedup import TestFailure, deduplicate_failures
from invaris.evidence_db import EvidenceDB
from invaris.head_baseline import attribute_failures
from invaris.import_graph import (
    PYTEST_CONFIG_FILES,
    bfs,
    build_import_graph,
    conftest_chain,
    under_any_dir,
)
from invaris.paths import is_dot_artifact_path, strip_dot_slash
from invaris.primitives import Deadline, FileCoverage, GateInconclusive
from invaris.pytest_targets import (
    assert_safe_pytest_argv,
    build_pytest_env,
    build_pytest_target_plan,
    extract_extra_pytest_args,
    strip_early_exit_pytest_args,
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
)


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
    collected_by_file: dict[str, list[str]] = field(default_factory=dict)
    pytest_version: str = ""
    python_exe: str = ""
    tool_version: str = ""
    base_probe_summary: str = ""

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
        if self.base_probe_summary:
            parts.append(f"base_probe: {self.base_probe_summary}")
        parts.append(f"{sec:.2f}s")
        return f"{gate_verdict} ({', '.join(parts)})"


def _probe_gate1_tools(
    python_exe: str,
    repo_root: Path,
    timeout_s: float,
    env: Mapping[str, str] | None,
) -> tuple[str, int]:
    """Verify pytest+coverage and return `(tool_version, elapsed_ms)`."""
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
        msg = f"Python interpreter not found: {python_exe}"
        raise GateInconclusive(
            "tool_missing", msg, raw_output=msg + "\n", gap=msg, tool_elapsed_ms=ms
        )
    if res.timed_out:
        msg = f"Tool probe timed out ({python_exe})"
        raise GateInconclusive("timeout", msg, raw_output=msg + "\n", gap=msg, tool_elapsed_ms=ms)
    if res.returncode == 10 or "MISSING:" in res.stdout:
        missing = res.stdout.strip().removeprefix("MISSING:")
        msg = (
            f"Required Gate 1 module(s) missing in `{python_exe}`: {missing}. "
            f"Install {missing} in the target environment."
        )
        raise GateInconclusive(
            "tool_missing", msg, raw_output=msg + "\n", gap=msg, tool_elapsed_ms=ms
        )
    if res.returncode != 0:
        detail = res.combined_output.strip()[:180]
        msg = f"Gate 1 environment probe failed (rc={res.returncode}): {detail}"
        raise GateInconclusive(
            "tool_error", msg, raw_output=msg + "\n", gap=msg, tool_elapsed_ms=ms
        )
    ver = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else "pytest+coverage"
    return ver, ms


def _ast_executable_lines(source: str) -> set[int]:
    """Fallback executable line set when a new or changed file was never executed by any test."""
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
    return {
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.stmt) and node.lineno not in docstrings
    }


def _compute_file_diff_coverage(
    change: FileChange,
    cov_entry: FileCoverage | Mapping[str, Any] | None,
) -> dict[str, Any]:
    changed = changed_line_numbers(change)
    empty: dict[str, Any] = {
        "covered": 0,
        "total": 0,
        "pct": None,
        "missing_lines": [],
        "missing_branches": [],
    }
    if not changed or change.working_content is None:
        return empty

    if cov_entry is not None:
        cov = (
            cov_entry
            if isinstance(cov_entry, FileCoverage)
            else FileCoverage.from_coverage_json_entry(cov_entry)
        )
        cov_lines = sorted(cov.executed_lines & changed)
        uncov_lines = sorted(cov.missing_lines & changed)
        cov_branches = sorted(
            [fromno, tono]
            for fromno, tono in cov.executed_arcs
            if fromno in changed or tono in changed
        )
        uncov_branches = sorted(
            [fromno, tono]
            for fromno, tono in cov.missing_arcs
            if fromno in changed or tono in changed
        )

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

    exec_changed = sorted(_ast_executable_lines(change.working_content) & changed)
    if not exec_changed:
        return empty
    return {
        "covered": 0,
        "total": len(exec_changed),
        "pct": 0.0,
        "missing_lines": exec_changed,
        "missing_branches": [],
    }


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
    outcome = CheckOutcome(
        check_id="gate1.tests",
        gate=1,
        status=CHECK_INCONCLUSIVE,
        decisive=True,
        elapsed_ms=elapsed_ms,
        tool_elapsed_ms=tool_elapsed_ms,
        tool_version=tool_version,
        reason=summary[:160],
        findings=[
            Finding(
                gate=1,
                kind="tool_error",
                attribution="environment",
                location="",
                rule=rule,
                summary=summary[:240],
            )
        ],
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


_PURE_DOC_SUFFIXES = frozenset({".md", ".rst", ".adoc"})
_PURE_DOC_NAMES = frozenset(
    {
        "LICENSE",
        "LICENSE.md",
        "LICENSE.txt",
        "COPYING",
        "NOTICE",
        "CHANGELOG",
        "CHANGELOG.md",
        "README",
        "README.md",
        "README.rst",
        "README.txt",
        ".gitignore",
        ".gitattributes",
        ".editorconfig",
        "AGENTS.md",
        "CLAUDE.md",
    }
)


def _is_pure_doc_or_meta_file(rel_path: str) -> bool:
    norm = strip_dot_slash(rel_path)
    if is_dot_artifact_path(norm):
        return True
    p = Path(norm)
    if p.suffix.lower() in _PURE_DOC_SUFFIXES:
        return True
    if p.name in _PURE_DOC_NAMES:
        return True
    return norm.startswith("docs/") and p.suffix.lower() == ".txt"


def _select_impacted_tests(
    snapshot: Snapshot,
    contract: Contract,
    db: EvidenceDB,
    collected_nodeids: list[str],
    importers_of: Mapping[str, set[str]],
    gaps: list[str],
) -> tuple[list[str], bool, bool, bool]:
    """Return `(selected_nodes, warm, seeding_run, from_file_level_ast)`."""
    changed_py = [c.path for c in snapshot.changes if c.path.endswith((".py", ".pyi"))]
    changed_non_py = [
        c.path
        for c in snapshot.changes
        if not c.path.endswith((".py", ".pyi")) and not _is_pure_doc_or_meta_file(c.path)
    ]
    changed_conftest_dirs = [
        "" if str(Path(c.path).parent) in ("", ".") else Path(c.path).parent.as_posix()
        for c in snapshot.changes
        if Path(c.path).name == "conftest.py"
    ]
    pytest_cfg_changed = any(c.path in PYTEST_CONFIG_FILES for c in snapshot.changes)
    total_tests = len(collected_nodeids)
    collected_set = set(collected_nodeids)
    warm = db.has_impact_map()

    if not warm:
        if total_tests <= contract.budgets.cold_start_max_tests:
            return list(collected_nodeids), False, True, False
        gaps.append(
            f"impact_map_partial: {total_tests} tests exceed cold_start_max_tests "
            f"({contract.budgets.cold_start_max_tests}); using AST import-graph selection."
        )
        affected = bfs(changed_py, importers_of)
        selected_set = {
            nid
            for nid in collected_nodeids
            if nid.split("::", 1)[0] in affected
            or under_any_dir(nid.split("::", 1)[0], changed_conftest_dirs)
        }
        if pytest_cfg_changed or changed_non_py or (not selected_set and not changed_py):
            return collected_nodeids[: contract.budgets.cold_start_max_tests], False, True, False
        return sorted(selected_set), False, True, True

    db.prune_impact_map(collected_set)
    if pytest_cfg_changed or changed_non_py:
        return list(collected_nodeids), True, False, False
    affected = bfs(changed_py, importers_of)
    from_map = db.tests_impacted_by_files(sorted(affected))
    from_ast = {nid for nid in collected_nodeids if nid.split("::", 1)[0] in affected}
    from_conftest = {
        nid
        for nid in collected_nodeids
        if under_any_dir(nid.split("::", 1)[0], changed_conftest_dirs)
    }
    return sorted((from_map | from_ast | from_conftest) & collected_set), True, False, False


def _eligible_prod_changes(
    snapshot: Snapshot,
    contract: Contract,
) -> list[tuple[FileChange, str, float, set[int]]]:
    """Return `(change, tier, min_cov, changed_lines)` for changed prod files needing diff cov."""
    out: list[tuple[FileChange, str, float, set[int]]] = []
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
        out.append((ch, tier, min_cov, changed_l))
    return out


def _build_test_file_coverage_payload(
    tfile: str,
    raw_tfile_cov: Mapping[str, FileCoverage],
    import_cov: Mapping[str, FileCoverage],
    imports_of: Mapping[str, set[str]],
    repo_file_set: set[str],
    protected_test_globs: Sequence[str],
) -> dict[str, FileCoverage]:
    """Build compact per-prod-file `FileCoverage` map for one executed test file."""
    conftests = conftest_chain(tfile, repo_file_set)
    imported_deps = bfs([tfile, *conftests], imports_of)
    candidate_files = set(raw_tfile_cov.keys()) | (imported_deps & set(import_cov.keys()))
    payload: dict[str, FileCoverage] = {}
    for rel in sorted(candidate_files):
        if rel not in repo_file_set or not rel.endswith(".py"):
            continue
        if Path(rel).name == "conftest.py" or matches_any_glob(rel, protected_test_globs):
            continue
        merged = FileCoverage()
        for src in (raw_tfile_cov.get(rel), import_cov.get(rel)):
            if src is not None:
                merged = merged.union(src)
        if not merged.is_empty:
            payload[rel] = merged
    return payload


def _union_coverage_payloads(
    payloads: Iterable[Mapping[str, FileCoverage]],
    target_files: set[str] | None = None,
) -> dict[str, FileCoverage]:
    """Union per-prod-file `FileCoverage` maps across cached test files."""
    out: dict[str, FileCoverage] = {}
    for payload in payloads:
        if target_files is not None:
            keys: Iterable[str] = (k for k in target_files if k in payload)
        else:
            keys = payload.keys()
        for rel in keys:
            fcov = payload.get(rel)
            if fcov is None or fcov.is_empty:
                continue
            prev = out.get(rel)
            out[rel] = fcov if prev is None else prev.union(fcov)
    return {rel: out[rel] for rel in sorted(out)}


_CACHED_COV_EXPORT_SCRIPT = """
import json, sys, coverage
payload = json.load(open(sys.argv[1], encoding="utf-8"))
cov_rc, cov_db, cov_out = sys.argv[2], sys.argv[3], sys.argv[4]
files = payload["files"]
morfs = payload["morfs"]
has_arcs = any(bool(v.get("arcs")) for v in files.values())
data = coverage.CoverageData(basename=cov_db)
if has_arcs:
    arc_map = {
        p: [(int(a[0]), int(a[1])) for a in v["arcs"]]
        for p, v in files.items()
        if v.get("arcs")
    }
    if arc_map:
        data.add_arcs(arc_map)
else:
    line_map = {
        p: [int(ln) for ln in v["lines"]]
        for p, v in files.items()
        if v.get("lines")
    }
    if line_map:
        data.add_lines(line_map)
data.write()
cov = coverage.Coverage(config_file=cov_rc, data_file=cov_db, branch=has_arcs)
cov.load()
cov.json_report(morfs=morfs, outfile=cov_out)
""".strip()


def _export_merged_cached_coverage_json(
    python_exe: str,
    root: Path,
    tmp_dir: Path,
    merged_cached: Mapping[str, FileCoverage],
    target_paths: Sequence[str],
    timeout_s: float,
    env: Mapping[str, str] | None,
) -> tuple[dict[str, FileCoverage], int]:
    """Run `coverage` in target Python to turn cached `FileCoverage` into canonical report."""
    morfs: list[str] = []
    abs_files: dict[str, dict[str, list[Any]]] = {}
    for rel in target_paths:
        abs_p = (root / rel).resolve()
        if not abs_p.is_file():
            continue
        abs_str = str(abs_p)
        morfs.append(abs_str)
        fcov = merged_cached.get(rel)
        if fcov is not None and not fcov.is_empty:
            abs_files[abs_str] = fcov.to_cache_dict()
    if not morfs:
        return {}, 0

    cov_rc_file = tmp_dir / ".invaris_cached_coveragerc"
    cov_rc_file.write_text("[run]\nbranch = True\nparallel = False\n", encoding="utf-8")
    payload_file = tmp_dir / "cached_cov_input.json"
    payload_file.write_text(
        json.dumps({"morfs": morfs, "files": abs_files}, separators=(",", ":")),
        encoding="utf-8",
    )
    cov_db_file = tmp_dir / ".coverage.cached"
    cov_json_file = tmp_dir / "cov_cached.json"
    res = run_command(
        [
            python_exe,
            "-c",
            _CACHED_COV_EXPORT_SCRIPT,
            str(payload_file),
            str(cov_rc_file),
            str(cov_db_file),
            str(cov_json_file),
        ],
        cwd=root,
        timeout_s=min(20.0, max(5.0, timeout_s)),
        env=env,
    )
    if res.timed_out:
        raise GateInconclusive(
            "timeout",
            f"cached coverage json export timed out after {timeout_s:.1f}s.",
            raw_output=res.combined_output,
            tool_elapsed_ms=res.elapsed_ms,
        )
    if res.returncode != 0 or not cov_json_file.is_file():
        raise GateInconclusive(
            "coverage_error",
            f"cached coverage json export failed (rc={res.returncode}): "
            f"{res.combined_output.strip()[:160]}",
            raw_output=res.combined_output,
            tool_elapsed_ms=res.elapsed_ms,
        )
    raw_files = json.loads(cov_json_file.read_text(encoding="utf-8")).get("files") or {}
    norm: dict[str, FileCoverage] = {}
    for raw_p, fdata in raw_files.items():
        if isinstance(fdata, Mapping):
            norm[to_rel_path(raw_p, root)] = FileCoverage.from_coverage_json_entry(fdata)
    return norm, res.elapsed_ms


def _lookup_cached_test_files(
    file_groups: Mapping[str, list[str]],
    closure_fn: Callable[[str, Sequence[str]], str],
    db: EvidenceDB,
    tool_ver: str,
    *,
    bypass_cache: bool,
    queue_on_miss: bool,
    maps_to_changed_fn: Callable[[str], bool] | None = None,
    closure_hashes_out: dict[str, str] | None = None,
) -> tuple[
    int,
    int,
    list[TestFailure],
    list[str],
    int,
    int,
    bool,
    dict[str, dict[str, FileCoverage]],
]:
    """Look up per-test-file cache hits and collect remaining nodes to run."""
    cache_hits = cached_tests = raw_bytes = raw_tokens = 0
    cached_failures: list[TestFailure] = []
    nodes_to_run: list[str] = []
    cached_cov_by_file: dict[str, dict[str, FileCoverage]] = {}
    all_hit = True
    for tfile, fnodes in sorted(file_groups.items()):
        chash = closure_fn(tfile, fnodes)
        if closure_hashes_out is not None:
            closure_hashes_out[tfile] = chash
        hit = None if bypass_cache else db.lookup_pytest_file_cache(tfile, chash, tool_ver)
        if (
            hit is not None
            and hit.coverage is None
            and maps_to_changed_fn is not None
            and maps_to_changed_fn(tfile)
        ):
            hit = None
        if hit is not None:
            cache_hits += 1
            cached_tests += len(fnodes)
            for raw_f in hit.failures:
                cached_failures.append(TestFailure.from_plugin_dict(raw_f))
            raw_bytes += hit.raw_bytes
            raw_tokens += hit.raw_tokens
            if hit.coverage is not None:
                cached_cov_by_file[tfile] = hit.coverage
        else:
            all_hit = False
            if queue_on_miss:
                nodes_to_run.extend(fnodes)
    return (
        cache_hits,
        cached_tests,
        cached_failures,
        nodes_to_run,
        raw_bytes,
        raw_tokens,
        all_hit,
        cached_cov_by_file,
    )


def _store_test_file_cache(
    db: EvidenceDB,
    tfile: str,
    fnodes: Sequence[str],
    closure_hash: str,
    tool_ver: str,
    status: str,
    failures_payload: list[dict],
    pytest_bytes: int,
    pytest_tokens: int,
    n_ran_total: int,
    artifact_path: str,
    *,
    coverage_payload: Mapping[str, FileCoverage] | None = None,
) -> None:
    share_b = max(1, (pytest_bytes * len(fnodes)) // n_ran_total)
    share_t = max(1, (pytest_tokens * len(fnodes)) // n_ran_total)
    db.store_pytest_file_cache(
        tfile,
        closure_hash,
        tool_ver,
        status=status,
        failures=failures_payload,
        raw_bytes=share_b,
        raw_tokens=share_t,
        artifact_path=artifact_path,
        coverage=coverage_payload,
    )


def _evaluate_diff_coverage(
    contract: Contract,
    db: EvidenceDB,
    run_id: str,
    prod_changes: Sequence[tuple[FileChange, str, float, set[int]]],
    dc_closures: Mapping[str, str],
    cov_files_norm: Mapping[str, FileCoverage],
    tool_ver: str,
    pytest_art_rel: str,
    *,
    no_cache: bool,
    gaps: list[str],
) -> tuple[list[Finding], float | None, str]:
    diff_cov_findings: list[Finding] = []
    tot_cov_items = tot_exec_items = 0
    diff_cov_records: list[DiffCoverageRecord] = []

    for ch, tier, min_cov, _changed_l in prod_changes:
        cov_entry = cov_files_norm.get(ch.path)
        dc_closure = dc_closures[ch.path]

        if cov_entry is not None:
            dc = _compute_file_diff_coverage(ch, cov_entry)
            db.store_diff_coverage_cache(
                ch.path,
                dc_closure,
                tool_ver,
                covered=int(dc["covered"]),
                total=int(dc["total"]),
                pct=dc["pct"],
                missing_lines=dc["missing_lines"],
                missing_branches=dc["missing_branches"],
                artifact_path=pytest_art_rel,
            )
        else:
            dc_hit = (
                None if no_cache else db.lookup_diff_coverage_cache(ch.path, dc_closure, tool_ver)
            )
            dc = (
                dc_hit.to_summary_dict()
                if dc_hit is not None
                else _compute_file_diff_coverage(ch, None)
            )

        if dc["total"] == 0:
            continue
        tot_cov_items += int(dc["covered"])
        tot_exec_items += int(dc["total"])
        pct = float(dc["pct"])
        diff_cov_records.append(
            DiffCoverageRecord(
                file=ch.path,
                tier=tier,
                min_cov=min_cov,
                covered=int(dc["covered"]),
                total=int(dc["total"]),
                pct=pct,
                missing_lines=tuple(int(ln) for ln in dc["missing_lines"]),
                missing_branches=tuple((int(b[0]), int(b[1])) for b in dc["missing_branches"]),
            )
        )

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

    diff_cov_pct = round(100.0 * tot_cov_items / tot_exec_items, 1) if tot_exec_items > 0 else None
    dc_art_rel = ""
    if diff_cov_records:
        dc_art_rel, _dc_bytes = db.write_artifact(
            run_id,
            GATE1_DIFF_COVERAGE_ARTIFACT,
            serialize_gate1_diff_coverage(diff_cov_records),
        )
    return diff_cov_findings, diff_cov_pct, dc_art_rel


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
    """Execute Gate 1: impact selection, pytest with coverage, dedup, HEAD attribution, diff cov."""
    root = snapshot.repo_root
    timeout_s = contract.budgets.gate1_timeout_s
    deadline = Deadline.start(timeout_s)
    raw_bytes_total = raw_tokens_total = tool_ms_total = 0
    tool_ver = ""
    gaps: list[str] = []

    try:
        if contract.tools.test is None:
            raise GateInconclusive(
                "unconfigured",
                "No [tools].test command configured in .invaris/contract.toml.",
                gap="Configure [tools].test in .invaris/contract.toml to enable Gate 1.",
            )

        python_exe = resolve_repo_python(root, contract)
        tool_ver, probe_ms = _probe_gate1_tools(python_exe, root, timeout_s, env)
        tool_ms_total += probe_ms

        repo_file_list = list(repo_files) if repo_files is not None else list_repo_files(root)
        repo_file_set = set(repo_file_list)
        imports_of, importers_of = (
            import_graph if import_graph is not None else build_import_graph(root, repo_file_list)
        )
        pytest_cfg_present = [f for f in PYTEST_CONFIG_FILES if f in repo_file_set]
        extra_args = strip_early_exit_pytest_args(extract_extra_pytest_args(contract.tools.test))
        changed_non_py = [
            c.path
            for c in snapshot.changes
            if not c.path.endswith((".py", ".pyi")) and not _is_pure_doc_or_meta_file(c.path)
        ]
        non_py_runtime_files = sorted(
            f
            for f in repo_file_set
            if not f.endswith((".py", ".pyi")) and not _is_pure_doc_or_meta_file(f)
        )
        deleted_non_py = sorted(
            c.path
            for c in snapshot.changes
            if c.status == "D"
            and not c.path.endswith((".py", ".pyi"))
            and not _is_pure_doc_or_meta_file(c.path)
        )
        non_py_digest = compute_closure_hash(
            root,
            non_py_runtime_files,
            extra_tokens=[f"del:{p}" for p in deleted_non_py],
        )

        with tempfile.TemporaryDirectory(prefix="inv24-g1-") as tmp_str:
            tmp_dir = Path(tmp_str)
            collect_json = tmp_dir / "collect.json"
            col_remaining = deadline.remaining_s(floor_s=1.0)
            col_env = build_pytest_env(root, base_env=env, report_path=collect_json)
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
            col_art, _col_bytes = db.write_artifact(
                run_id, "gate1.collect.log", col_res.combined_output or "(empty)\n"
            )

            if col_res.timed_out:
                raise GateInconclusive(
                    "timeout",
                    f"pytest collection timed out after {col_remaining:.1f}s",
                    raw_output=col_res.combined_output,
                )
            if col_res.missing_binary or col_res.error or not collect_json.is_file():
                raise GateInconclusive(
                    "runner_error",
                    col_res.error or f"pytest collection failed (rc={col_res.returncode})",
                    raw_output=col_res.combined_output,
                )

            col_data = json.loads(collect_json.read_text(encoding="utf-8"))
            collected_nodeids: list[str] = list(col_data.get("collected") or [])
            collect_failures = [
                TestFailure.from_plugin_dict(f) for f in (col_data.get("failures") or [])
            ]
            if col_res.returncode not in (0, 2, 5) and not collect_failures:
                raise GateInconclusive(
                    "runner_error",
                    f"pytest collection exited unexpectedly (rc={col_res.returncode})",
                    raw_output=col_res.combined_output,
                )

            total_tests = len(collected_nodeids)
            if total_tests == 0 and not collect_failures:
                raise GateInconclusive(
                    "no_tests",
                    "No pytest tests collected in repository.",
                    raw_output=col_res.combined_output,
                    gap="Add pytest tests before Gate 1 can award PASS.",
                )

            selected_nodes, warm, seeding_run, from_file_level_ast = _select_impacted_tests(
                snapshot, contract, db, collected_nodeids, importers_of, gaps
            )
            skipped_by_impact = max(0, total_tests - len(selected_nodes))

            nodes_by_file: dict[str, list[str]] = {}
            for nid in collected_nodeids:
                nodes_by_file.setdefault(nid.split("::", 1)[0], []).append(nid)

            prod_changes = _eligible_prod_changes(snapshot, contract)
            changed_prod_paths = {ch.path for ch, _t, _mc, _cl in prod_changes}

            tf_deps_cache: dict[str, set[str]] = {}

            def _test_file_deps(tfile: str) -> set[str]:
                cached_deps = tf_deps_cache.get(tfile)
                if cached_deps is not None:
                    return cached_deps
                conftests = conftest_chain(tfile, repo_file_set)
                deps = bfs([tfile, *conftests], imports_of)
                tf_deps_cache[tfile] = deps
                return deps

            def _test_file_closure_hash(tfile: str, nodes: Sequence[str]) -> str:
                conftests = conftest_chain(tfile, repo_file_set)
                deps = _test_file_deps(tfile)
                cov_files_prev = db.covered_files_for_test_file(tfile)
                closure_paths = sorted(
                    (deps | cov_files_prev | set(conftests) | set(pytest_cfg_present))
                    & repo_file_set
                )
                return compute_closure_hash(
                    root,
                    closure_paths,
                    extra_tokens=[
                        f"gate1.pytest:{tfile}",
                        tool_ver,
                        f"nonpy:{non_py_digest}",
                        *extra_args,
                        *sorted(nodes),
                    ],
                )

            def _test_file_maps_to_changed(tfile: str) -> bool:
                if not changed_prod_paths:
                    return False
                if db.covered_files_for_test_file(tfile) & changed_prod_paths:
                    return True
                return bool(_test_file_deps(tfile) & changed_prod_paths)

            cache_hits = cached_tests = 0
            cached_failures: list[TestFailure] = []
            nodes_to_run: list[str] = []
            cached_cov_by_file: dict[str, dict[str, FileCoverage]] = {}
            tf_closure_hashes: dict[str, str] = {}

            if selected_nodes:
                selected_by_file: dict[str, list[str]] = {}
                for nid in selected_nodes:
                    selected_by_file.setdefault(nid.split("::", 1)[0], []).append(nid)
                (
                    cache_hits,
                    cached_tests,
                    cached_failures,
                    nodes_to_run,
                    hit_b,
                    hit_t,
                    _all_hit,
                    cached_cov_by_file,
                ) = _lookup_cached_test_files(
                    selected_by_file,
                    _test_file_closure_hash,
                    db,
                    tool_ver,
                    bypass_cache=no_cache or seeding_run,
                    queue_on_miss=True,
                    maps_to_changed_fn=_test_file_maps_to_changed,
                    closure_hashes_out=tf_closure_hashes,
                )
                raw_bytes_total += hit_b
                raw_tokens_total += hit_t
            elif warm and not collect_failures:
                (
                    cache_hits,
                    cached_tests,
                    cached_failures,
                    nodes_to_run,
                    hit_b,
                    hit_t,
                    all_hit,
                    cached_cov_by_file,
                ) = _lookup_cached_test_files(
                    nodes_by_file,
                    _test_file_closure_hash,
                    db,
                    tool_ver,
                    bypass_cache=no_cache,
                    queue_on_miss=no_cache,
                    maps_to_changed_fn=_test_file_maps_to_changed,
                    closure_hashes_out=tf_closure_hashes,
                )
                raw_bytes_total += hit_b
                raw_tokens_total += hit_t
                if all_hit and cached_tests > 0:
                    skipped_by_impact = 0

            cached_union_for_changed = _union_coverage_payloads(
                cached_cov_by_file.values(), changed_prod_paths
            )

            ran_tests = pytest_bytes = pytest_tokens = 0
            run_failures: list[TestFailure] = []
            cov_files_norm: dict[str, FileCoverage] = {}
            pytest_art_rel = col_art
            ran_by_file: dict[str, list[str]] = {}
            fail_by_file: dict[str, list[dict]] = {}
            fresh_cov_payload_by_file: dict[str, dict[str, FileCoverage]] = {}

            if nodes_to_run:
                if deadline.expired(margin_s=0.1):
                    raise GateInconclusive(
                        "timeout",
                        f"Gate 1 budget ({timeout_s}s) exhausted before test execution.",
                    )
                run_remaining = deadline.remaining_s()

                cov_data_file = tmp_dir / ".coverage"
                cov_json_file = tmp_dir / "cov.json"
                cov_rc_file = tmp_dir / ".invaris_coveragerc"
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
                run_env = build_pytest_env(
                    root,
                    base_env=env,
                    report_path=run_report_json,
                    coverage_context=True,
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
                    raise GateInconclusive(
                        "timeout",
                        f"Gate 1 pytest execution timed out after {run_remaining:.1f}s.",
                        raw_output=run_res.combined_output,
                    )
                if run_res.missing_binary or run_res.error or not run_report_json.is_file():
                    raise GateInconclusive(
                        "runner_error",
                        run_res.error or f"pytest runner crashed (rc={run_res.returncode})",
                        raw_output=run_res.combined_output,
                    )

                run_data = json.loads(run_report_json.read_text(encoding="utf-8"))
                run_failures = [
                    TestFailure.from_plugin_dict(f) for f in (run_data.get("failures") or [])
                ]
                passed_nodes = [
                    strip_dot_slash(str(n)) for n in (run_data.get("passed") or []) if n
                ]
                skipped_nodes = [
                    strip_dot_slash(str(n)) for n in (run_data.get("skipped") or []) if n
                ]
                failed_node_set = {strip_dot_slash(f.nodeid) for f in run_failures if f.nodeid}
                reported_nodes = set(passed_nodes) | set(skipped_nodes) | failed_node_set
                ran_tests = len(reported_nodes)
                passed_by_file: dict[str, set[str]] = {}
                for nid in passed_nodes:
                    passed_by_file.setdefault(nid.split("::", 1)[0], set()).add(nid)

                if run_res.returncode not in (0, 1, 5) and not run_failures:
                    raise GateInconclusive(
                        "runner_error",
                        f"pytest exited unexpectedly (rc={run_res.returncode})",
                        raw_output=run_res.combined_output,
                    )

                if run_res.returncode in (0, 1):
                    requested_by_file: dict[str, list[str]] = {}
                    for nid in nodes_to_run:
                        norm_nid = strip_dot_slash(nid)
                        requested_by_file.setdefault(norm_nid.split("::", 1)[0], []).append(
                            norm_nid
                        )
                    for raw_f in run_data.get("failures") or []:
                        fail_by_file.setdefault(
                            strip_dot_slash(str(raw_f.get("nodeid", ""))).split("::", 1)[0], []
                        ).append(raw_f)
                    for tfile, fnodes in requested_by_file.items():
                        if fnodes and all(nid in reported_nodes for nid in fnodes):
                            ran_by_file[tfile] = fnodes

                if cov_data_file.is_file():
                    impact_map, fresh_raw_tf_cov, fresh_import_cov, sqlite_ok = (
                        _extract_typed_coverage_from_sqlite(cov_data_file, root)
                    )
                    if cached_union_for_changed:
                        _merge_coverage_into_sqlite(cov_data_file, root, cached_union_for_changed)

                    cj_timeout = deadline.sub_timeout(20.0, floor_s=5.0)
                    cj_res = run_command(
                        [
                            python_exe,
                            "-m",
                            "coverage",
                            "json",
                            f"--rcfile={cov_rc_file}",
                            f"--data-file={cov_data_file}",
                            "-o",
                            str(cov_json_file),
                        ],
                        cwd=root,
                        timeout_s=cj_timeout,
                        env=env,
                    )
                    tool_ms_total += cj_res.elapsed_ms
                    if cj_res.timed_out:
                        raise GateInconclusive(
                            "timeout",
                            f"coverage json export timed out after {cj_timeout:.1f}s.",
                            raw_output=cj_res.combined_output,
                        )
                    if cj_res.returncode == 0 and cov_json_file.is_file():
                        cov_text = cov_json_file.read_text(encoding="utf-8")
                        db.write_artifact(run_id, "gate1.coverage.json", cov_text)
                        raw_files = json.loads(cov_text).get("files") or {}
                        for raw_p, fdata in raw_files.items():
                            if isinstance(fdata, Mapping):
                                cov_files_norm[to_rel_path(raw_p, root)] = (
                                    FileCoverage.from_coverage_json_entry(fdata)
                                )
                        db.update_impact_map(impact_map, snapshot.base_sha)
                        if sqlite_ok:
                            for tfile in ran_by_file:
                                fresh_cov_payload_by_file[tfile] = (
                                    _build_test_file_coverage_payload(
                                        tfile,
                                        fresh_raw_tf_cov.get(tfile, {}),
                                        fresh_import_cov,
                                        imports_of,
                                        repo_file_set,
                                        contract.integrity.protected_test_globs,
                                    )
                                )
                    elif run_res.returncode in (0, 1) and ran_tests > 0 and cj_res.returncode != 0:
                        if "no data to report" not in cj_res.combined_output.lower():
                            raise GateInconclusive(
                                "coverage_error",
                                f"coverage json export failed (rc={cj_res.returncode}): "
                                f"{cj_res.combined_output.strip()[:160]}",
                                raw_output=cj_res.combined_output,
                            )

                if run_res.returncode in (0, 1):
                    n_ran_total = max(1, ran_tests)
                    for tfile, fnodes in ran_by_file.items():
                        updated_hash = _test_file_closure_hash(tfile, fnodes)
                        tf_closure_hashes[tfile] = updated_hash
                        if not fail_by_file.get(tfile) and passed_by_file.get(tfile):
                            _store_test_file_cache(
                                db,
                                tfile,
                                fnodes,
                                updated_hash,
                                tool_ver,
                                CHECK_PASS,
                                [],
                                pytest_bytes,
                                pytest_tokens,
                                n_ran_total,
                                pytest_art_rel,
                                coverage_payload=fresh_cov_payload_by_file.get(tfile),
                            )

            if changed_non_py and ran_tests == 0 and cached_tests == 0 and not collect_failures:
                raise GateInconclusive(
                    "no_tests_executed",
                    f"Non-Python patch ({', '.join(changed_non_py[:3])}) executed 0 tests.",
                    raw_output=col_res.combined_output,
                )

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
                    attr_res = attribute_failures(
                        root,
                        snapshot.base_sha,
                        need_attr,
                        python_exe,
                        deadline.remaining_s(floor_s=5.0),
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

                attr_by_node = {f.nodeid: f.attribution for f in all_failures}
                n_ran_total = max(1, len(nodes_to_run))
                for tfile, fnodes in ran_by_file.items():
                    t_fails = fail_by_file.get(tfile)
                    if not t_fails or any(
                        attr_by_node.get(str(rf.get("nodeid", ""))) == "unknown" for rf in t_fails
                    ):
                        continue
                    enriched = [
                        {
                            **rf,
                            "attribution": attr_by_node.get(str(rf.get("nodeid", "")), "unknown"),
                            "base_sha": snapshot.base_sha,
                        }
                        for rf in t_fails
                    ]
                    _store_test_file_cache(
                        db,
                        tfile,
                        fnodes,
                        tf_closure_hashes.get(tfile) or _test_file_closure_hash(tfile, fnodes),
                        tool_ver,
                        CHECK_FAIL,
                        enriched,
                        pytest_bytes,
                        pytest_tokens,
                        n_ran_total,
                        pytest_art_rel,
                        coverage_payload=fresh_cov_payload_by_file.get(tfile),
                    )

                groups = deduplicate_failures(
                    all_failures, protected_test_globs=contract.integrity.protected_test_globs
                )
                detail_records: list[Gate1FindingRecord] = []
                for grp in groups:
                    finding = grp.to_finding(contract.tools.test)
                    detail_records.append(
                        Gate1FindingRecord(
                            root_cause_hash=grp.root_cause_hash,
                            phase=grp.phase,
                            exc_type=grp.exc_type,
                            exc_message=grp.exc_message,
                            location=grp.location,
                            attribution=grp.attribution,
                            affected_tests=grp.affected_count,
                            nodeids=tuple(grp.nodeids),
                            minimal_command=finding.minimal_cmd,
                            longrepr_sample=grp.longrepr_sample,
                        )
                    )
                    if (
                        grp.attribution == "pre_existing"
                        and not contract.gate1.fail_on_pre_existing
                    ):
                        pre_existing_findings.append(finding)
                    else:
                        patch_findings.append(finding)

                findings_details_path, _det_bytes = db.write_artifact(
                    run_id,
                    GATE1_FINDINGS_ARTIFACT,
                    serialize_gate1_findings(detail_records),
                )

            dc_closures: dict[str, str] = {}
            missing_cached_paths: list[str] = []
            for ch, _tier, _min_cov, changed_l in prod_changes:
                covering_tfs = sorted(
                    (
                        {nid.split("::", 1)[0] for nid in db.tests_impacted_by_files([ch.path])}
                        | {tf for tf in nodes_by_file if ch.path in _test_file_deps(tf)}
                    )
                    & set(nodes_by_file)
                )
                tf_tokens = [
                    f"tf:{tf}:"
                    f"{tf_closure_hashes.get(tf) or _test_file_closure_hash(tf, nodes_by_file[tf])}"
                    for tf in covering_tfs
                ]
                dc_hash = compute_closure_hash(
                    root,
                    [ch.path],
                    extra_tokens=[
                        f"gate1.diffcov:{ch.path}",
                        "v2",
                        snapshot.base_sha,
                        tool_ver,
                        f"lines:{sorted(changed_l)}",
                        *tf_tokens,
                    ],
                )
                dc_closures[ch.path] = dc_hash
                if ch.path not in cov_files_norm and ch.path in cached_union_for_changed:
                    dc_hit = (
                        None
                        if no_cache
                        else db.lookup_diff_coverage_cache(ch.path, dc_hash, tool_ver)
                    )
                    if dc_hit is None:
                        missing_cached_paths.append(ch.path)

            if missing_cached_paths:
                cached_norm, cached_export_ms = _export_merged_cached_coverage_json(
                    python_exe,
                    root,
                    tmp_dir,
                    cached_union_for_changed,
                    missing_cached_paths,
                    deadline.remaining_s(floor_s=5.0),
                    env,
                )
                tool_ms_total += cached_export_ms
                cov_files_norm.update(cached_norm)

            diff_cov_findings, diff_cov_pct, dc_art_rel = _evaluate_diff_coverage(
                contract,
                db,
                run_id,
                prod_changes,
                dc_closures,
                cov_files_norm,
                tool_ver,
                pytest_art_rel,
                no_cache=no_cache,
                gaps=gaps,
            )

            outcomes: list[CheckOutcome] = [
                CheckOutcome(
                    check_id="gate1.tests",
                    gate=1,
                    status=CHECK_FAIL if patch_findings else CHECK_PASS,
                    decisive=True,
                    cached=ran_tests == 0 and cached_tests > 0 and not collect_failures,
                    elapsed_ms=deadline.elapsed_ms(),
                    tool_version=tool_ver,
                    reason=(
                        f"{len(patch_findings)} patch-introduced failure group(s)"
                        if patch_findings
                        else f"{ran_tests} ran, {cached_tests} cached, {skipped_by_impact} skipped"
                    ),
                    findings=patch_findings,
                    artifact_path=findings_details_path or pytest_art_rel,
                )
            ]
            if diff_cov_findings:
                outcomes.append(
                    CheckOutcome(
                        check_id="gate1.diff_coverage",
                        gate=1,
                        status=CHECK_FAIL,
                        decisive=True,
                        elapsed_ms=0,
                        tool_version=tool_ver,
                        reason=(
                            f"{len(diff_cov_findings)} file(s) below diff branch coverage threshold"
                        ),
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
                elapsed_ms=deadline.elapsed_ms(),
                tool_elapsed_ms=tool_ms_total,
                findings_details_path=findings_details_path,
                collected_counts_by_file={tf: len(ns) for tf, ns in nodes_by_file.items()},
                collected_by_file=nodes_by_file,
                pytest_version=pytest_ver_only,
                python_exe=python_exe,
                tool_version=tool_ver,
            )
    except GateInconclusive as exc:
        return _inconclusive_gate1(
            exc.rule,
            exc.summary,
            exc.raw_output,
            run_id,
            db,
            deadline.elapsed_ms(),
            tool_elapsed_ms=tool_ms_total + exc.tool_elapsed_ms,
            gap=exc.gap,
            tool_version=tool_ver,
        )
