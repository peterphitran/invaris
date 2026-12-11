"""Gate 1 coordinator: impact selection, pytest execution, attribution, and diff coverage."""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from invaris.adapters.base import CommandResult, run_command
from invaris.contract import Contract, resolve_repo_python
from invaris.dedup import TestFailure
from invaris.evidence.store import EvidenceDB
from invaris.gate1.coverage import (
    evaluate_diff_coverage,
    export_merged_cached_coverage_json,
    union_coverage_payloads,
)
from invaris.gate1.execution import (
    attribute_and_record_failures,
    collect_pytest_nodeids,
    execute_pytest_with_coverage,
    probe_gate1_tools,
)
from invaris.gate1.selection import (
    Gate1Result,
    eligible_prod_changes,
    is_pure_doc_or_meta_file,
    lookup_cached_test_files,
    select_impacted_tests,
    store_test_file_cache,
)
from invaris.head_baseline import BaselineAttributionResult, attribute_failures
from invaris.import_graph import PYTEST_CONFIG_FILES, bfs, build_import_graph, conftest_chain
from invaris.primitives import Deadline, FileCoverage, GateInconclusive
from invaris.pytest_targets import extract_extra_pytest_args, strip_early_exit_pytest_args
from invaris.snapshot import Snapshot, compute_closure_hash, list_repo_files
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_INCONCLUSIVE,
    CHECK_PASS,
    CheckOutcome,
    Finding,
    estimate_tokens,
)


def inconclusive_gate1(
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
    run_cmd: Callable[..., CommandResult] = run_command,
    attribute_failures_fn: Callable[..., BaselineAttributionResult] = attribute_failures,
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
        tool_ver, probe_ms = probe_gate1_tools(python_exe, root, timeout_s, env, run_cmd=run_cmd)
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
            if not c.path.endswith((".py", ".pyi")) and not is_pure_doc_or_meta_file(c.path)
        ]
        non_py_runtime_files = sorted(
            f
            for f in repo_file_set
            if not f.endswith((".py", ".pyi")) and not is_pure_doc_or_meta_file(f)
        )
        deleted_non_py = sorted(
            c.path
            for c in snapshot.changes
            if c.status == "D"
            and not c.path.endswith((".py", ".pyi"))
            and not is_pure_doc_or_meta_file(c.path)
        )
        non_py_digest = compute_closure_hash(
            root,
            non_py_runtime_files,
            extra_tokens=[f"del:{p}" for p in deleted_non_py],
        )

        with tempfile.TemporaryDirectory(prefix="inv24-g1-") as tmp_str:
            tmp_dir = Path(tmp_str)
            col = collect_pytest_nodeids(
                python_exe,
                root,
                tmp_dir,
                deadline,
                db,
                run_id,
                env,
                sitecustomize_dir=snapshot.sitecustomize_dir,
                candidate_root=snapshot.source_repo_root,
                run_cmd=run_cmd,
            )
            tool_ms_total += col.tool_elapsed_ms
            collected_nodeids = col.nodeids
            collect_failures = col.failures
            total_tests = len(collected_nodeids)

            selected_nodes, warm, seeding_run, from_file_level_ast = select_impacted_tests(
                snapshot, contract, db, collected_nodeids, importers_of, gaps
            )
            skipped_by_impact = max(0, total_tests - len(selected_nodes))

            nodes_by_file: dict[str, list[str]] = {}
            for nid in collected_nodeids:
                nodes_by_file.setdefault(nid.split("::", 1)[0], []).append(nid)

            prod_changes = eligible_prod_changes(snapshot, contract)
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
                ) = lookup_cached_test_files(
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
                ) = lookup_cached_test_files(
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

            cached_union_for_changed = union_coverage_payloads(
                cached_cov_by_file.values(), changed_prod_paths
            )

            ran_tests = pytest_bytes = pytest_tokens = 0
            run_failures: list[TestFailure] = []
            cov_files_norm: dict[str, FileCoverage] = {}
            pytest_art_rel = col.artifact_path
            ran_by_file: dict[str, list[str]] = {}
            fail_by_file: dict[str, list[dict[str, Any]]] = {}
            fresh_cov_payload_by_file: dict[str, dict[str, FileCoverage]] = {}
            covering_tests_by_line: dict[tuple[str, int], list[str]] = {}

            if nodes_to_run:
                run_out = execute_pytest_with_coverage(
                    python_exe,
                    root,
                    tmp_dir,
                    deadline,
                    timeout_s,
                    snapshot,
                    contract,
                    db,
                    run_id,
                    nodes_to_run,
                    nodes_by_file,
                    from_file_level_ast,
                    extra_args,
                    cached_union_for_changed,
                    imports_of,
                    repo_file_set,
                    env,
                    run_cmd=run_cmd,
                )
                tool_ms_total += run_out.tool_elapsed_ms
                ran_tests = run_out.ran_tests
                run_failures = run_out.run_failures
                cov_files_norm = run_out.cov_files_norm
                pytest_art_rel = run_out.pytest_art_rel
                pytest_bytes = run_out.pytest_bytes
                pytest_tokens = run_out.pytest_tokens
                raw_bytes_total += pytest_bytes
                raw_tokens_total += pytest_tokens
                ran_by_file = run_out.ran_by_file
                fail_by_file = run_out.fail_by_file
                fresh_cov_payload_by_file = run_out.fresh_cov_payload_by_file
                covering_tests_by_line = run_out.covering_tests_by_line

                if run_out.returncode in (0, 1):
                    n_ran_total = max(1, ran_tests)
                    for tfile, fnodes in ran_by_file.items():
                        updated_hash = _test_file_closure_hash(tfile, fnodes)
                        tf_closure_hashes[tfile] = updated_hash
                        if not fail_by_file.get(tfile) and run_out.passed_by_file.get(tfile):
                            store_test_file_cache(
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
                    raw_output=col.combined_output,
                )

            all_failures = collect_failures + cached_failures + run_failures
            patch_findings: list[Finding] = []
            pre_existing_findings: list[Finding] = []
            findings_details_path = ""
            if all_failures:
                (
                    patch_findings,
                    pre_existing_findings,
                    findings_details_path,
                    attr_tool_ms,
                    attr_bytes,
                    attr_tokens,
                ) = attribute_and_record_failures(
                    all_failures,
                    root=root,
                    snapshot=snapshot,
                    contract=contract,
                    db=db,
                    run_id=run_id,
                    python_exe=python_exe,
                    deadline=deadline,
                    env=env,
                    nodes_to_run=nodes_to_run,
                    ran_by_file=ran_by_file,
                    fail_by_file=fail_by_file,
                    tf_closure_hashes=tf_closure_hashes,
                    closure_hash_fn=_test_file_closure_hash,
                    tool_ver=tool_ver,
                    pytest_bytes=pytest_bytes,
                    pytest_tokens=pytest_tokens,
                    pytest_art_rel=pytest_art_rel,
                    fresh_cov_payload_by_file=fresh_cov_payload_by_file,
                    gaps=gaps,
                    attribute_failures_fn=attribute_failures_fn,
                )
                tool_ms_total += attr_tool_ms
                raw_bytes_total += attr_bytes
                raw_tokens_total += attr_tokens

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
                cached_norm, cached_export_ms = export_merged_cached_coverage_json(
                    python_exe,
                    root,
                    tmp_dir,
                    cached_union_for_changed,
                    missing_cached_paths,
                    deadline.remaining_s(floor_s=5.0),
                    env,
                    run_cmd=run_cmd,
                )
                tool_ms_total += cached_export_ms
                cov_files_norm.update(cached_norm)

            diff_cov_findings, diff_cov_pct, dc_art_rel = evaluate_diff_coverage(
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
                covering_tests_by_line=covering_tests_by_line,
                cached_test_files=frozenset(cached_cov_by_file),
            )
    except GateInconclusive as exc:
        return inconclusive_gate1(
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
