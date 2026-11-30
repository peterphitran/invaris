"""Gate 1 diff branch coverage calculation, cached coverage merging, and export."""

from __future__ import annotations

import ast
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from invaris.adapters.base import CommandResult, run_command, to_rel_path
from invaris.artifacts import (
    GATE1_DIFF_COVERAGE_ARTIFACT,
    DiffCoverageRecord,
    serialize_gate1_diff_coverage,
)
from invaris.contract import Contract, matches_any_glob
from invaris.evidence.store import EvidenceDB
from invaris.import_graph import bfs, conftest_chain
from invaris.primitives import FileCoverage, GateInconclusive
from invaris.snapshot import FileChange, changed_line_numbers
from invaris.verdict import Finding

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


def ast_executable_lines(source: str) -> set[int]:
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


def compute_file_diff_coverage(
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

    exec_changed = sorted(ast_executable_lines(change.working_content) & changed)
    if not exec_changed:
        return empty
    return {
        "covered": 0,
        "total": len(exec_changed),
        "pct": 0.0,
        "missing_lines": exec_changed,
        "missing_branches": [],
    }


def build_test_file_coverage_payload(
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


def union_coverage_payloads(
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


def export_merged_cached_coverage_json(
    python_exe: str,
    root: Path,
    tmp_dir: Path,
    merged_cached: Mapping[str, FileCoverage],
    target_paths: Sequence[str],
    timeout_s: float,
    env: Mapping[str, str] | None,
    *,
    run_cmd: Callable[..., CommandResult] = run_command,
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
    res = run_cmd(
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


def evaluate_diff_coverage(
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
            dc = compute_file_diff_coverage(ch, cov_entry)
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
                else compute_file_diff_coverage(ch, None)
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
