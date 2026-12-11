"""Gate 2 diff-scoped AST mutation coordinator across mirror baseline, cache, and worker pool."""

from __future__ import annotations

import shutil
import tempfile
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path

from invaris.adapters.base import CommandResult, run_command
from invaris.artifacts import MutantArtifactRecord
from invaris.ast_mutator import MutantSpec
from invaris.contract import Contract, resolve_repo_python
from invaris.evidence.store import EvidenceDB
from invaris.gate2.execution import (
    MutantCacheHelper,
    execute_mutant_pool,
    probe_gate2_pytest_version,
)
from invaris.gate2.planning import (
    FileMutationPlan,
    Gate2Result,
    MutantWorkItem,
    active_test_files_for_nodes,
    build_mirror_pytest_cmd,
    copy_repo_to_mirror,
    load_sticky_survivors,
    load_uncovered_by_file,
    mutant_fingerprint,
    plan_file_mutations,
    pytest_flags_hash,
    resolve_mutant_tests,
    select_eligible_changes,
    select_ranked_mutants,
)
from invaris.gate2.reporting import finalize_gate2_result, inconclusive_gate2, mutant_record
from invaris.import_graph import PYTEST_CONFIG_FILES, build_import_graph
from invaris.primitives import Deadline, GateInconclusive
from invaris.pytest_targets import build_pytest_env, build_pytest_target_plan
from invaris.snapshot import FileChange, Snapshot, list_repo_files
from invaris.verdict import CHECK_INCONCLUSIVE, CheckOutcome, Finding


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
    line_covering_tests: Mapping[tuple[str, int], Sequence[str]] | None = None,
    cached_test_files: Collection[str] | None = None,
    run_cmd: Callable[..., CommandResult] = run_command,
) -> Gate2Result:
    """Run diff-scoped AST mutation on eligible changed hunks in an isolated working-tree copy."""
    root = snapshot.repo_root
    deadline = Deadline.start(contract.budgets.gate2_timeout_s)

    eligible = select_eligible_changes(snapshot, contract, target_paths)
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
            elapsed_ms=deadline.elapsed_ms(),
        )

    root_res = root.resolve()
    safe_eligible: list[tuple[FileChange, str, bool]] = []
    unsafe_symlink_gaps: list[str] = []
    tool_intervals: list[tuple[float, float]] = []

    try:
        for ch, tier, blocking in eligible:
            src_p = root / ch.path
            if src_p.is_symlink():
                try:
                    resolved_p = src_p.resolve(strict=True)
                    inside = resolved_p.is_relative_to(root_res)
                except OSError:
                    inside = False
                if not inside:
                    err_msg = (
                        f"Gate 2 refuses symlinked eligible file escaping repo root: `{ch.path}`."
                    )
                    if blocking:
                        raise GateInconclusive(
                            "unsafe_symlink",
                            err_msg,
                            raw_output=err_msg + "\n",
                            location=f"{ch.path}:1",
                            decisive=True,
                        )
                    unsafe_symlink_gaps.append(f"advisory_unsafe_symlink: {ch.path}")
                    continue
            safe_eligible.append((ch, tier, blocking))

        eligible = safe_eligible
        if not eligible:
            return Gate2Result(
                outcomes=[],
                skipped=True,
                skip_reason="no safe eligible changed hunks",
                gaps=unsafe_symlink_gaps,
                elapsed_ms=deadline.elapsed_ms(),
            )

        has_blocking_eligible = any(blocking for _ch, _tier, blocking in eligible)
        repo_file_list = list(repo_files) if repo_files is not None else list_repo_files(root)
        repo_file_set = set(repo_file_list)
        imports_of, importers_of = (
            import_graph if import_graph is not None else build_import_graph(root, repo_file_list)
        )
        pytest_cfg_present = [f for f in PYTEST_CONFIG_FILES if f in repo_file_set]
        uncovered_by_file = load_uncovered_by_file(db, run_id)
        python_exe = resolve_repo_python(root, contract)

        try:
            tool_ver = probe_gate2_pytest_version(
                python_exe, root, env, pytest_version, tool_intervals, run_cmd=run_cmd
            )
        except GateInconclusive as exc:
            raise GateInconclusive(
                exc.rule,
                exc.summary,
                raw_output=exc.raw_output,
                gap=(
                    "" if has_blocking_eligible else f"advisory_mutation_error: {exc.summary[:200]}"
                ),
                decisive=has_blocking_eligible,
            ) from exc
    except GateInconclusive as exc:
        return inconclusive_gate2(
            exc,
            db=db,
            run_id=run_id,
            deadline=deadline,
            tool_intervals=tool_intervals,
            extra_gaps=unsafe_symlink_gaps if exc.rule != "unsafe_symlink" else (),
        )

    plan = plan_file_mutations(
        eligible,
        contract,
        db,
        repo_file_set,
        importers_of,
        uncovered_by_file,
        line_covering_tests=line_covering_tests,
        cached_test_files=cached_test_files,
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
            elapsed_ms=deadline.elapsed_ms(),
        )

    cache_helper = MutantCacheHelper(
        root=root,
        db=db,
        repo_file_set=repo_file_set,
        imports_of=imports_of,
        pytest_cfg_present=pytest_cfg_present,
        tool_ver=tool_ver,
        flags_hash=pytest_flags_hash(python_exe),
    )

    killed = survived = timeouts = unevaluated = errors = 0
    blocking_errors = advisory_errors = 0
    blocking_unevaluated = advisory_unevaluated = 0
    mutants_cached = cache_hits = 0
    untested_survived = 0
    gaps: list[str] = list(unsafe_symlink_gaps)
    all_records_with_blocking: list[tuple[MutantArtifactRecord, bool]] = []
    raw_log_lines: list[str] = []

    has_blocking_plan = any(item.blocking for item in plan)
    baseline_inconclusive: CheckOutcome | None = None
    max_muts = contract.budgets.max_mutants_per_run
    selection = select_ranked_mutants(
        plan,
        load_sticky_survivors(db, snapshot.base_sha, exclude_run_id=run_id),
        max_muts,
    )
    total_candidates = selection.total_candidates
    selected_total = len(selection.selected)
    budget_reached = total_candidates > selected_total

    selected_count_by_file: dict[int, int] = {i: 0 for i in range(len(plan))}
    cached_count_by_file: dict[int, int] = {i: 0 for i in range(len(plan))}
    scheduled_raw: list[
        tuple[int, FileMutationPlan, MutantSpec, str, list[str], frozenset[str], bool]
    ] = []

    for item in plan:
        if not item.impacted_nodes and not item.file_covering_tests:
            gaps.append(f"no_impacted_tests_for_{item.tier}_risk:{item.change.path}")

    for ranked in selection.selected:
        file_idx = ranked.file_idx
        item = plan[file_idx]
        m = ranked.mutant
        selected_count_by_file[file_idx] += 1
        mutant_nodes, narrowed = resolve_mutant_tests(
            m.file_path,
            m.line_no,
            item.line_covering_tests,
            item.impacted_nodes,
            file_covering_tests=item.file_covering_tests,
        )
        if not mutant_nodes:
            untested_survived += 1
            survived += 1
            all_records_with_blocking.append((mutant_record(m, "survived", []), item.blocking))
            continue
        mutant_active_files = active_test_files_for_nodes(mutant_nodes)
        m_fp = mutant_fingerprint(m)
        hit = (
            None
            if no_cache
            else cache_helper.lookup_hit(
                item,
                m_fp,
                active_nodes=mutant_nodes,
                active_test_files=mutant_active_files,
            )
        )
        if hit is not None:
            tier, killer_file, killer_nodeid = hit
            killed += 1
            mutants_cached += 1
            cache_hits += 1
            cached_count_by_file[file_idx] += 1
            raw_log_lines.append(
                f"[{m.mutant_id}] {m.file_path}:{m.line_no} {m.operator} -> "
                f"killed (cached:{tier}, killer={killer_nodeid or killer_file})"
            )
            rec = mutant_record(
                m,
                "killed",
                mutant_nodes,
                cached=True,
                cache_tier=tier,
                killing_test_file=killer_file,
                killing_nodeid=killer_nodeid,
            )
            all_records_with_blocking.append((rec, item.blocking))
        else:
            scheduled_raw.append(
                (file_idx, item, m, m_fp, mutant_nodes, mutant_active_files, narrowed)
            )

    cached_files = sum(
        1
        for fi, cnt in selected_count_by_file.items()
        if cnt > 0 and cached_count_by_file[fi] == cnt
    )
    evaluated_so_far = untested_survived + mutants_cached

    if scheduled_raw:
        tmp_parent = Path(tempfile.mkdtemp(prefix="invaris-mut-"))
        mirror_0 = tmp_parent / "worker_0" / "repo"
        try:
            copy_repo_to_mirror(root, mirror_0, repo_files=repo_file_list)

            active_file_indices = {fi for fi, *_rest in scheduled_raw}
            active_plans = [plan[fi] for fi in sorted(active_file_indices)]
            all_impacted = sorted(
                {n for _fi, _item, _m, _fp, m_nodes, _af, _nar in scheduled_raw for n in m_nodes}
            )
            all_from_ast = all(
                (not nar and item.from_ast_fallback)
                for _fi, item, _m, _fp, m_nodes, _af, nar in scheduled_raw
                if m_nodes
            )
            baseline_s = 1.0
            if all_impacted:
                rem = deadline.remaining_s(floor_s=2.0)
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
                    sitecustomize_dir=snapshot.sitecustomize_dir,
                    candidate_root=snapshot.source_repo_root,
                    worktree_root=mirror_0 if snapshot.source_repo_root is not None else None,
                )
                b_cmd = build_mirror_pytest_cmd(python_exe, b_plan)
                b_t0 = time.monotonic()
                b_res = run_cmd(b_cmd, cwd=mirror_0, timeout_s=rem, env=b_env)
                b_t1 = time.monotonic()
                tool_intervals.append((b_t0, b_t1))
                baseline_s = max(0.1, b_t1 - b_t0)
                raw_log_lines.append(
                    f"=== mirror baseline (rc={b_res.returncode}, {baseline_s:.2f}s) ===\n"
                    f"{b_res.combined_output}"
                )
                if b_res.timed_out or b_res.missing_binary or b_res.error or b_res.returncode != 0:
                    err = (
                        b_res.error
                        or f"isolated mutation baseline check failed (rc={b_res.returncode})"
                    )
                    has_blocking_active = any(item.blocking for item in active_plans)
                    if has_blocking_active:
                        b_findings = [
                            Finding(
                                gate=2,
                                kind="tool_error",
                                attribution="environment",
                                location="",
                                rule="timeout" if b_res.timed_out else "mutation_baseline_error",
                                summary=err[:240],
                            )
                        ]
                    else:
                        b_findings = []
                        gaps.append(f"advisory_mutation_baseline_error: {err[:200]}")
                    baseline_inconclusive = CheckOutcome(
                        check_id="gate2.mutation",
                        gate=2,
                        status=CHECK_INCONCLUSIVE,
                        decisive=has_blocking_active,
                        elapsed_ms=deadline.elapsed_ms(),
                        tool_version=tool_ver,
                        reason=err[:160],
                        findings=b_findings,
                    )

            if baseline_inconclusive is None:
                per_mutant_timeout = (
                    contract.gate2.per_mutant_timeout_s
                    if contract.gate2.per_mutant_timeout_s is not None
                    else max(5.0, 3.0 * baseline_s)
                )
                plan_by_key: dict[
                    tuple[int, tuple[str, ...], bool], tuple[list[str], Path | None]
                ] = {}
                orig_bytes_by_path: dict[str, bytes] = {}
                work_items: list[MutantWorkItem] = []
                for (
                    file_idx,
                    item,
                    m,
                    m_fp,
                    mutant_nodes,
                    mutant_active_files,
                    narrowed,
                ) in scheduled_raw:
                    use_ast = False if narrowed else item.from_ast_fallback
                    plan_key = (file_idx, tuple(mutant_nodes), use_ast)
                    if plan_key not in plan_by_key:
                        m_plan = build_pytest_target_plan(
                            mutant_nodes,
                            tmp_parent,
                            known_counts_by_file=known_counts_by_file,
                            from_file_level_ast=use_ast,
                            tag=f"gate2_f{file_idx}_{len(plan_by_key)}",
                        )
                        plan_by_key[plan_key] = (
                            build_mirror_pytest_cmd(python_exe, m_plan),
                            m_plan.nodeids_file,
                        )
                    if item.change.path not in orig_bytes_by_path:
                        orig_bytes_by_path[item.change.path] = (
                            mirror_0 / item.change.path
                        ).read_bytes()
                    m_cmd, nodeids_file = plan_by_key[plan_key]
                    work_items.append(
                        MutantWorkItem(
                            file_idx=file_idx,
                            file_path=item.change.path,
                            prod_file_hash=item.prod_file_hash,
                            blocking=item.blocking,
                            impacted_nodes=mutant_nodes,
                            active_test_files=mutant_active_files,
                            mutant=m,
                            mutant_fingerprint=m_fp,
                            cmd=m_cmd,
                            nodeids_file=nodeids_file,
                        )
                    )

                executed_results, worker_intervals, next_idx = execute_mutant_pool(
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
                    sitecustomize_dir=snapshot.sitecustomize_dir,
                    candidate_root=snapshot.source_repo_root,
                    run_cmd=run_cmd,
                )
                tool_intervals.extend(worker_intervals)
                if next_idx < len(work_items):
                    budget_reached = True

                for (
                    work,
                    m_status,
                    _rc,
                    _ms,
                    log_line,
                    exec_killer_file,
                    exec_killer_nodeid,
                ) in executed_results:
                    if m_status == "timeout":
                        timeouts += 1
                        evaluated_so_far += 1
                    elif m_status == "killed":
                        killed += 1
                        evaluated_so_far += 1
                    elif m_status == "survived":
                        survived += 1
                        evaluated_so_far += 1
                    elif m_status == "unevaluated":
                        unevaluated += 1
                        budget_reached = True
                        if work.blocking:
                            blocking_unevaluated += 1
                        else:
                            advisory_unevaluated += 1
                    else:
                        errors += 1
                        evaluated_so_far += 1
                        if work.blocking:
                            blocking_errors += 1
                        else:
                            advisory_errors += 1
                    raw_log_lines.append(log_line)
                    rec = mutant_record(
                        work.mutant,
                        m_status,
                        work.impacted_nodes,
                        killing_test_file=exec_killer_file,
                        killing_nodeid=exec_killer_nodeid,
                    )
                    all_records_with_blocking.append((rec, work.blocking))
                    if m_status == "killed" and exec_killer_file:
                        cache_helper.store_killed(work, exec_killer_file, exec_killer_nodeid)

                for work in work_items[next_idx:]:
                    unevaluated += 1
                    if work.blocking:
                        blocking_unevaluated += 1
                    else:
                        advisory_unevaluated += 1
                    m = work.mutant
                    raw_log_lines.append(
                        f"[{m.mutant_id}] {m.file_path}:{m.line_no} {m.operator} -> "
                        "unevaluated (budget_exhausted)"
                    )
                    all_records_with_blocking.append(
                        (mutant_record(m, "unevaluated", work.impacted_nodes), work.blocking)
                    )
        finally:
            shutil.rmtree(tmp_parent, ignore_errors=True)

    return finalize_gate2_result(
        contract=contract,
        db=db,
        run_id=run_id,
        deadline=deadline,
        tool_ver=tool_ver,
        tool_intervals=tool_intervals,
        all_records_with_blocking=all_records_with_blocking,
        raw_log_lines=raw_log_lines,
        gaps=gaps,
        baseline_inconclusive=baseline_inconclusive,
        has_blocking_plan=has_blocking_plan,
        has_scheduled=bool(scheduled_raw),
        budget_reached=budget_reached,
        max_muts=max_muts,
        total_candidates=total_candidates,
        selected_total=selected_total,
        sticky_survivors_pinned=selection.sticky_survivors_pinned,
        evaluated_so_far=evaluated_so_far,
        killed=killed,
        survived=survived,
        timeouts=timeouts,
        unevaluated=unevaluated,
        errors=errors,
        blocking_errors=blocking_errors,
        advisory_errors=advisory_errors,
        blocking_unevaluated=blocking_unevaluated,
        advisory_unevaluated=advisory_unevaluated,
        cached_files=cached_files,
        mutants_cached=mutants_cached,
        cache_hits=cache_hits,
        untested_survived=untested_survived,
    )
