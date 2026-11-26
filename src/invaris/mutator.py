"""Gate 2 diff-scoped AST mutator executed inside isolated working-tree mirrors.

Copies the working tree (excluding `.git`, `.venv`, `.invaris`, and cache dirs) into one
temporary mirror per concurrent worker slot, runs an unmutated baseline check first, applies one
AST mutant at a time inside each worker's mirror (restoring original bytes between mutants), and
runs impacted tests with `-x`. Removes all temporary mirrors in `finally`.

Concurrency telemetry:
  `elapsed_ms` measures end-to-end Gate 2 wall-clock time. `tool_elapsed_ms` measures the
  non-overlapping wall-clock union of `[start, end]` intervals while at least one tool subprocess
  runs across the worker pool (reducing to summed subprocess time when `gate2.max_workers == 1`).
"""

from __future__ import annotations

import json
import os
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
from invaris.ast_mutator import MutantSpec, generate_mutants
from invaris.contract import Contract, matches_any_glob, resolve_repo_python
from invaris.evidence_db import EvidenceDB
from invaris.import_graph import PYTEST_CONFIG_FILES, bfs, build_import_graph, conftest_chain
from invaris.pytest_targets import (
    PytestTargetPlan,
    assert_safe_pytest_argv,
    build_pytest_env,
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


@dataclass(frozen=True)
class _FileMutationPlan:
    change: FileChange
    tier: str
    blocking: bool
    impacted_nodes: list[str]
    from_ast_fallback: bool
    mutants: list[MutantSpec]
    closure_hash: str


@dataclass(frozen=True)
class _MutantWorkItem:
    file_idx: int
    file_path: str
    blocking: bool
    impacted_nodes: list[str]
    mutant: MutantSpec
    cmd: list[str]
    nodeids_file: Path | None


def _mirror_ignore(_directory: str, names: list[str]) -> set[str]:
    return {
        name
        for name in names
        if name in _MIRROR_IGNORE_NAMES
        or name.endswith((".pyc", ".pyo"))
        or name.startswith(".coverage")
    }


def _copy_repo_to_mirror(
    root: Path,
    mirror_root: Path,
    *,
    repo_files: Sequence[str] | None = None,
) -> int:
    """Copy repo files to an isolated mirror, respecting `.gitignore` via `git ls-files`."""
    files = list(repo_files) if repo_files is not None else list_repo_files(root)
    if not files:
        shutil.copytree(root, mirror_root, ignore=_mirror_ignore)
        return sum(1 for p in mirror_root.rglob("*") if p.is_file())

    mirror_root.mkdir(parents=True, exist_ok=True)
    copied = 0
    created_dirs: set[Path] = {mirror_root}
    for rel in files:
        if any(part in _MIRROR_IGNORE_NAMES for part in Path(rel).parts):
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
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("file"), str):
                out[row["file"]] = {int(x) for x in (row.get("missing_lines") or [])}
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


def _mutant_record(m: MutantSpec, status: str, impacted_nodes: list[str]) -> dict:
    rc_hash = make_root_cause_hash(
        "gate2", "surviving_mutant", m.file_path, str(m.line_no), m.mutant_id
    )
    return {
        "mutant_id": m.mutant_id,
        "root_cause_hash": rc_hash,
        "file_path": m.file_path,
        "line_no": m.line_no,
        "operator": m.operator,
        "original_snippet": m.original_snippet,
        "mutated_snippet": m.mutated_snippet,
        "unified_diff": m.unified_diff,
        "impacted_tests": impacted_nodes,
        "status": status,
    }


def _store_file_mutation_cache(
    db: EvidenceDB,
    plan_item: _FileMutationPlan,
    tool_ver: str,
    counts: Mapping[str, int],
    file_gaps: list[str],
    records: list[dict],
    *,
    artifact_path: str,
    include_raw_size: bool,
) -> None:
    summary: dict[str, object] = {
        "killed": counts["killed"],
        "survived": counts["survived"],
        "timeouts": counts["timeouts"],
        "gaps": file_gaps,
        "records": records,
    }
    if include_raw_size:
        rec_json = json.dumps(records)
        summary["raw_bytes"] = len(rec_json.encode("utf-8"))
        summary["raw_tokens"] = estimate_tokens(rec_json)
    else:
        summary["raw_bytes"] = 0
    status = CHECK_FAIL if (counts["survived"] and plan_item.blocking) else CHECK_PASS
    db.store_cache(
        f"gate2.mutation:{plan_item.change.path}",
        plan_item.closure_hash,
        tool_ver,
        status,
        summary,
        artifact_path,
    )


def _mutant_record_sort_key(rec: Mapping[str, object]) -> tuple[str, int, str, str, str, str]:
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
    """Return non-overlapping wall-clock milliseconds covered by `[start, end]` intervals."""
    valid = sorted((s, e) for s, e in intervals if e > s)
    if not valid:
        return 0
    total_s = 0.0
    cur_s, cur_e = valid[0]
    for s, e in valid[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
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


def _select_eligible_changes(
    snapshot: Snapshot,
    contract: Contract,
    target_paths: Sequence[str] | None,
) -> list[tuple[FileChange, str, bool]]:
    eligible: list[tuple[FileChange, str, bool]] = []
    for ch in snapshot.changes:
        if not ch.path.endswith(".py") or ch.working_content is None:
            continue
        if matches_any_glob(ch.path, contract.integrity.protected_test_globs):
            continue
        if Path(ch.path).name == "conftest.py" or not _matches_target_paths(ch.path, target_paths):
            continue
        tier = contract.risk_tier_for(ch.path)
        if tier == "high":
            eligible.append((ch, tier, True))
        elif tier == "medium" and contract.gate2.mutate_medium:
            eligible.append((ch, tier, contract.gate2.strict_medium_mutation))
    return eligible


def _probe_gate2_pytest_version(
    python_exe: str,
    root: Path,
    env: Mapping[str, str] | None,
    pytest_version: str,
    tool_intervals: list[tuple[float, float]],
) -> tuple[str | None, str, str]:
    """Return `(tool_ver, error_rule, error_msg)`."""
    if pytest_version:
        return f"{MUTATOR_VERSION}+pytest-{pytest_version}", "", ""
    p_t0 = time.monotonic()
    ver_res = run_command(
        [python_exe, "-c", "import pytest; print(pytest.__version__)"],
        cwd=root,
        timeout_s=5.0,
        env=env,
    )
    tool_intervals.append((p_t0, time.monotonic()))
    if ver_res.missing_binary or ver_res.timed_out or ver_res.returncode != 0:
        err = ver_res.error or f"pytest unavailable in `{python_exe}`"
        rule = "tool_missing" if ver_res.missing_binary else "tool_error"
        return None, rule, err
    return f"{MUTATOR_VERSION}+pytest-{ver_res.stdout.strip()}", "", ""


def _plan_file_mutations(
    root: Path,
    eligible: Sequence[tuple[FileChange, str, bool]],
    contract: Contract,
    db: EvidenceDB,
    repo_file_set: set[str],
    imports_of: Mapping[str, set[str]],
    importers_of: Mapping[str, set[str]],
    pytest_cfg_present: Sequence[str],
    uncovered_by_file: Mapping[str, set[int]],
    tool_ver: str,
) -> list[_FileMutationPlan]:
    plan: list[_FileMutationPlan] = []
    for ch, tier, blocking in eligible:
        changed_l = changed_line_numbers(ch)
        affected = bfs([ch.path], importers_of)
        from_map = db.tests_impacted_by_files(sorted(affected))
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
        # Only skip uncovered lines when impacted tests exist, so untested files still fail.
        uncov = uncovered_by_file.get(ch.path, set()) if impacted_nodes else set()
        muts = generate_mutants(ch.working_content or "", ch.path, changed_l, uncovered_lines=uncov)
        if not muts:
            continue
        tfiles = sorted({n.split("::", 1)[0] for n in impacted_nodes})
        deps = bfs([ch.path, *tfiles], imports_of)
        conftests = [c for tf in tfiles for c in conftest_chain(tf, repo_file_set)]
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
        plan.append(
            _FileMutationPlan(
                change=ch,
                tier=tier,
                blocking=blocking,
                impacted_nodes=impacted_nodes,
                from_ast_fallback=from_ast_fallback,
                mutants=muts,
                closure_hash=chash,
            )
        )
    return plan


def _execute_mutant_pool(
    root: Path,
    mirror_0: Path,
    tmp_parent: Path,
    repo_file_list: Sequence[str],
    work_items: Sequence[_MutantWorkItem],
    orig_bytes_by_path: Mapping[str, bytes],
    *,
    max_workers: int,
    deadline: float,
    per_mutant_timeout: float,
    env: Mapping[str, str] | None,
) -> tuple[list[tuple[_MutantWorkItem, str, int | None, int, str]], list[tuple[float, float]], int]:
    worker_count = min(max(1, max_workers), os.cpu_count() or 1, len(work_items))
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
                w_env = build_pytest_env(
                    w_mirror,
                    base_env=env,
                    include_plugin=work.nodeids_file is not None,
                    nodeids_file=work.nodeids_file,
                )
                env_by_file[work.file_idx] = w_env

            target_file = w_mirror / work.file_path
            step_timeout = min(per_mutant_timeout, max(0.2, rem))
            sub_t0 = sub_t1 = 0.0
            try:
                target_file.write_text(work.mutant.mutated_source, encoding="utf-8")
                sub_t0 = time.monotonic()
                m_res = run_command(work.cmd, cwd=w_mirror, timeout_s=step_timeout, env=w_env)
                sub_t1 = time.monotonic()
            finally:
                target_file.write_bytes(orig_bytes_by_path[work.file_path])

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
    return executed_results, worker_intervals, next_idx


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

    eligible = _select_eligible_changes(snapshot, contract, target_paths)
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

    repo_file_list = list(repo_files) if repo_files is not None else list_repo_files(root)
    repo_file_set = set(repo_file_list)
    imports_of, importers_of = (
        import_graph if import_graph is not None else build_import_graph(root, repo_file_list)
    )
    pytest_cfg_present = [f for f in PYTEST_CONFIG_FILES if f in repo_file_set]
    uncovered_by_file = _load_uncovered_by_file(db, run_id)
    python_exe = resolve_repo_python(root, contract)

    tool_intervals: list[tuple[float, float]] = []
    tool_ver, probe_rule, probe_err = _probe_gate2_pytest_version(
        python_exe, root, env, pytest_version, tool_intervals
    )
    if tool_ver is None:
        art_rel, art_bytes = db.write_artifact(run_id, "gate2.error.log", probe_err + "\n")
        art_toks = estimate_tokens(probe_err + "\n")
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
                    reason=probe_err[:160],
                    findings=[
                        Finding(
                            gate=2,
                            kind="tool_error",
                            attribution="environment",
                            location="",
                            rule=probe_rule,
                            summary=probe_err[:240],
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

    plan = _plan_file_mutations(
        root,
        eligible,
        contract,
        db,
        repo_file_set,
        imports_of,
        importers_of,
        pytest_cfg_present,
        uncovered_by_file,
        tool_ver,
    )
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

    killed = survived = timeouts = errors = 0
    cached_files = cache_hits = 0
    raw_bytes_total = raw_tokens_total = 0
    gaps: list[str] = []
    all_records_with_blocking: list[tuple[dict, bool]] = []
    uncached_plan: list[_FileMutationPlan] = []

    for item in plan:
        hit = (
            None
            if no_cache
            else db.lookup_cache(f"gate2.mutation:{item.change.path}", item.closure_hash, tool_ver)
        )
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
                all_records_with_blocking.append((rec, item.blocking))
        else:
            uncached_plan.append(item)

    budget_reached = False
    baseline_inconclusive: CheckOutcome | None = None
    max_muts = contract.budgets.max_mutants_per_run
    evaluated_so_far = 0
    total_candidates = sum(len(item.mutants) for item in uncached_plan)
    raw_log_lines: list[str] = []

    if uncached_plan:
        per_file_records: dict[int, list[dict]] = {i: [] for i in range(len(uncached_plan))}
        per_file_gaps: dict[int, list[str]] = {i: [] for i in range(len(uncached_plan))}
        per_file_counts: dict[int, dict[str, int]] = {
            i: {"killed": 0, "survived": 0, "timeouts": 0, "errors": 0}
            for i in range(len(uncached_plan))
        }
        per_file_complete: dict[int, bool] = {i: True for i in range(len(uncached_plan))}

        scheduled_raw: list[tuple[int, _FileMutationPlan, MutantSpec]] = []
        for file_idx, item in enumerate(uncached_plan):
            if not item.impacted_nodes:
                gap_msg = f"no_impacted_tests_for_{item.tier}_risk:{item.change.path}"
                per_file_gaps[file_idx].append(gap_msg)
                gaps.append(gap_msg)
                for m in item.mutants:
                    if evaluated_so_far + len(scheduled_raw) >= max_muts:
                        budget_reached = True
                        per_file_complete[file_idx] = False
                        break
                    evaluated_so_far += 1
                    rec = _mutant_record(m, "survived", [])
                    per_file_counts[file_idx]["survived"] += 1
                    survived += 1
                    per_file_records[file_idx].append(rec)
                    all_records_with_blocking.append((rec, item.blocking))
                per_file_records[file_idx].sort(key=_mutant_record_sort_key)
                if per_file_complete[file_idx] and per_file_counts[file_idx]["errors"] == 0:
                    _store_file_mutation_cache(
                        db,
                        item,
                        tool_ver,
                        per_file_counts[file_idx],
                        per_file_gaps[file_idx],
                        per_file_records[file_idx],
                        artifact_path="",
                        include_raw_size=False,
                    )
                continue

            for m in item.mutants:
                if evaluated_so_far + len(scheduled_raw) >= max_muts:
                    budget_reached = True
                    per_file_complete[file_idx] = False
                    break
                scheduled_raw.append((file_idx, item, m))

        if scheduled_raw:
            tmp_parent = Path(tempfile.mkdtemp(prefix="invaris-mut-"))
            mirror_0 = tmp_parent / "worker_0" / "repo"
            try:
                _copy_repo_to_mirror(root, mirror_0, repo_files=repo_file_list)

                all_impacted = sorted(
                    {
                        n
                        for item in uncached_plan
                        if item.impacted_nodes
                        for n in item.impacted_nodes
                    }
                )
                all_from_ast = all(
                    item.from_ast_fallback for item in uncached_plan if item.impacted_nodes
                )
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
                    b_env = build_pytest_env(
                        mirror_0,
                        base_env=env,
                        include_plugin=b_plan.nodeids_file is not None,
                        nodeids_file=b_plan.nodeids_file,
                    )
                    b_cmd = _build_mirror_pytest_cmd(python_exe, b_plan)
                    b_t0 = time.monotonic()
                    b_res = run_command(b_cmd, cwd=mirror_0, timeout_s=rem, env=b_env)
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
                    plan_by_file: dict[int, tuple[list[str], Path | None]] = {}
                    orig_bytes_by_path: dict[str, bytes] = {}
                    work_items: list[_MutantWorkItem] = []
                    for file_idx, item, m in scheduled_raw:
                        if file_idx not in plan_by_file:
                            m_plan = build_pytest_target_plan(
                                item.impacted_nodes,
                                tmp_parent,
                                known_counts_by_file=known_counts_by_file,
                                from_file_level_ast=item.from_ast_fallback,
                                tag=f"gate2_f{file_idx}",
                            )
                            plan_by_file[file_idx] = (
                                _build_mirror_pytest_cmd(python_exe, m_plan),
                                m_plan.nodeids_file,
                            )
                        if item.change.path not in orig_bytes_by_path:
                            orig_bytes_by_path[item.change.path] = (
                                mirror_0 / item.change.path
                            ).read_bytes()
                        m_cmd, nodeids_file = plan_by_file[file_idx]
                        work_items.append(
                            _MutantWorkItem(
                                file_idx=file_idx,
                                file_path=item.change.path,
                                blocking=item.blocking,
                                impacted_nodes=item.impacted_nodes,
                                mutant=m,
                                cmd=m_cmd,
                                nodeids_file=nodeids_file,
                            )
                        )

                    executed_results, worker_intervals, next_idx = _execute_mutant_pool(
                        root,
                        mirror_0,
                        tmp_parent,
                        repo_file_list,
                        work_items,
                        orig_bytes_by_path,
                        max_workers=contract.gate2.max_workers,
                        deadline=deadline,
                        per_mutant_timeout=per_mutant_timeout,
                        env=env,
                    )
                    tool_intervals.extend(worker_intervals)
                    if next_idx < len(work_items):
                        budget_reached = True
                        for unrun in work_items[next_idx:]:
                            per_file_complete[unrun.file_idx] = False

                    evaluated_so_far += len(executed_results)
                    status_key = {
                        "timeout": "timeouts",
                        "killed": "killed",
                        "survived": "survived",
                    }
                    for work, m_status, _rc, _ms, log_line in executed_results:
                        bucket = status_key.get(m_status, "errors")
                        per_file_counts[work.file_idx][bucket] += 1
                        if bucket == "timeouts":
                            timeouts += 1
                        elif bucket == "killed":
                            killed += 1
                        elif bucket == "survived":
                            survived += 1
                        else:
                            errors += 1
                        raw_log_lines.append(log_line)
                        rec = _mutant_record(work.mutant, m_status, work.impacted_nodes)
                        per_file_records[work.file_idx].append(rec)
                        all_records_with_blocking.append((rec, work.blocking))

                    for file_idx, item in enumerate(uncached_plan):
                        if not item.impacted_nodes:
                            continue
                        per_file_records[file_idx].sort(key=_mutant_record_sort_key)
                        if per_file_complete[file_idx] and per_file_counts[file_idx]["errors"] == 0:
                            _store_file_mutation_cache(
                                db,
                                item,
                                tool_ver,
                                per_file_counts[file_idx],
                                per_file_gaps[file_idx],
                                per_file_records[file_idx],
                                artifact_path=f".invaris/runs/{run_id}/gate2.mutants.json",
                                include_raw_size=True,
                            )
            finally:
                shutil.rmtree(tmp_parent, ignore_errors=True)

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
        final_outcome = baseline_inconclusive
    else:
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
        final_outcome = CheckOutcome(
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
        outcomes=[final_outcome],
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
