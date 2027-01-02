"""Gate 1 subprocess execution helpers: tool probe, collection, pytest+coverage, attribution."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from invaris.adapters.base import CommandResult, run_command, to_rel_path
from invaris.artifacts import (
    GATE1_FINDINGS_ARTIFACT,
    Gate1FindingRecord,
    serialize_gate1_findings,
)
from invaris.contract import Contract
from invaris.coverage_sqlite import (
    extract_typed_coverage_from_sqlite,
    invert_impact_map,
    merge_coverage_into_sqlite,
)
from invaris.dedup import TestFailure, deduplicate_failures
from invaris.evidence.store import EvidenceDB
from invaris.gate1.coverage import build_test_file_coverage_payload
from invaris.gate1.selection import store_test_file_cache
from invaris.head_baseline import BaselineAttributionResult, attribute_failures
from invaris.paths import strip_dot_slash
from invaris.primitives import Deadline, FileCoverage, GateInconclusive
from invaris.pytest_targets import (
    assert_safe_pytest_argv,
    build_pytest_env,
    build_pytest_target_plan,
    skip_second_paths_args,
)
from invaris.snapshot import Snapshot
from invaris.verdict import CHECK_FAIL, Finding, estimate_tokens


@dataclass(frozen=True)
class CollectionResult:
    nodeids: list[str]
    failures: list[TestFailure]
    artifact_path: str
    combined_output: str
    tool_elapsed_ms: int


@dataclass(frozen=True)
class PytestRunOutput:
    ran_tests: int
    run_failures: list[TestFailure]
    cov_files_norm: dict[str, FileCoverage]
    pytest_art_rel: str
    pytest_bytes: int
    pytest_tokens: int
    ran_by_file: dict[str, list[str]]
    passed_by_file: dict[str, set[str]]
    fail_by_file: dict[str, list[dict[str, Any]]]
    fresh_cov_payload_by_file: dict[str, dict[str, FileCoverage]]
    returncode: int | None
    tool_elapsed_ms: int
    covering_tests_by_line: dict[tuple[str, int], list[str]] = field(default_factory=dict)


def probe_gate1_tools(
    python_exe: str,
    repo_root: Path,
    timeout_s: float,
    env: Mapping[str, str] | None,
    *,
    run_cmd: Callable[..., CommandResult] = run_command,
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
    res = run_cmd([python_exe, "-c", code], cwd=repo_root, timeout_s=min(10.0, timeout_s), env=env)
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


def collect_pytest_nodeids(
    python_exe: str,
    root: Path,
    tmp_dir: Path,
    deadline: Deadline,
    db: EvidenceDB,
    run_id: str,
    env: Mapping[str, str] | None,
    *,
    sitecustomize_dir: Path | None = None,
    candidate_root: Path | None = None,
    run_cmd: Callable[..., CommandResult] = run_command,
) -> CollectionResult:
    """Collect repository pytest nodeids with the isolated Gate 1 plugin."""
    collect_json = tmp_dir / "collect.json"
    col_remaining = deadline.remaining_s(floor_s=1.0)
    col_env = build_pytest_env(
        root,
        base_env=env,
        report_path=collect_json,
        sitecustomize_dir=sitecustomize_dir,
        candidate_root=candidate_root,
        worktree_root=root if candidate_root is not None else None,
    )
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
        *skip_second_paths_args(root),
    ]
    assert_safe_pytest_argv(col_cmd)
    col_res = run_cmd(col_cmd, cwd=root, timeout_s=col_remaining, env=col_env)
    col_art, _col_bytes = db.write_artifact(
        run_id, "gate1.collect.log", col_res.combined_output or "(empty)\n"
    )
    if col_res.timed_out:
        raise GateInconclusive(
            "timeout",
            f"pytest collection timed out after {col_remaining:.1f}s",
            raw_output=col_res.combined_output,
            tool_elapsed_ms=col_res.elapsed_ms,
        )
    if col_res.missing_binary or col_res.error or not collect_json.is_file():
        raise GateInconclusive(
            "runner_error",
            col_res.error or f"pytest collection failed (rc={col_res.returncode})",
            raw_output=col_res.combined_output,
            tool_elapsed_ms=col_res.elapsed_ms,
        )
    col_data = json.loads(collect_json.read_text(encoding="utf-8"))
    collected_nodeids: list[str] = list(col_data.get("collected") or [])
    collect_failures = [TestFailure.from_plugin_dict(f) for f in (col_data.get("failures") or [])]
    if col_res.returncode not in (0, 2, 5) and not collect_failures:
        raise GateInconclusive(
            "runner_error",
            f"pytest collection exited unexpectedly (rc={col_res.returncode})",
            raw_output=col_res.combined_output,
            tool_elapsed_ms=col_res.elapsed_ms,
        )
    if len(collected_nodeids) == 0 and not collect_failures:
        raise GateInconclusive(
            "no_tests",
            "No pytest tests collected in repository.",
            raw_output=col_res.combined_output,
            gap="Add pytest tests before Gate 1 can award PASS.",
            tool_elapsed_ms=col_res.elapsed_ms,
        )
    return CollectionResult(
        nodeids=collected_nodeids,
        failures=collect_failures,
        artifact_path=col_art,
        combined_output=col_res.combined_output,
        tool_elapsed_ms=col_res.elapsed_ms,
    )


def execute_pytest_with_coverage(
    python_exe: str,
    root: Path,
    tmp_dir: Path,
    deadline: Deadline,
    timeout_s: float,
    snapshot: Snapshot,
    contract: Contract,
    db: EvidenceDB,
    run_id: str,
    nodes_to_run: Sequence[str],
    nodes_by_file: Mapping[str, list[str]],
    from_file_level_ast: bool,
    extra_args: Sequence[str],
    cached_union_for_changed: Mapping[str, FileCoverage],
    imports_of: Mapping[str, set[str]],
    repo_file_set: set[str],
    env: Mapping[str, str] | None,
    *,
    run_cmd: Callable[..., CommandResult] = run_command,
) -> PytestRunOutput:
    """Execute selected pytest targets under branch coverage and export SQLite + JSON coverage."""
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
        sitecustomize_dir=snapshot.sitecustomize_dir,
        candidate_root=snapshot.source_repo_root,
        worktree_root=root if snapshot.source_repo_root is not None else None,
    )
    run_argv = [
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
        *skip_second_paths_args(root),
        *extra_args,
        *target_plan.argv_targets,
    ]
    assert_safe_pytest_argv(run_argv)
    run_res = run_cmd(run_argv, cwd=root, timeout_s=run_remaining, env=run_env)
    tool_ms = run_res.elapsed_ms
    pytest_text = run_res.combined_output or "(empty)\n"
    pytest_art_rel, pytest_bytes = db.write_artifact(run_id, "gate1.pytest.log", pytest_text)
    pytest_tokens = estimate_tokens(pytest_text)

    if run_res.timed_out:
        raise GateInconclusive(
            "timeout",
            f"Gate 1 pytest execution timed out after {run_remaining:.1f}s.",
            raw_output=run_res.combined_output,
            tool_elapsed_ms=tool_ms,
        )
    if run_res.missing_binary or run_res.error or not run_report_json.is_file():
        raise GateInconclusive(
            "runner_error",
            run_res.error or f"pytest runner crashed (rc={run_res.returncode})",
            raw_output=run_res.combined_output,
            tool_elapsed_ms=tool_ms,
        )

    run_data = json.loads(run_report_json.read_text(encoding="utf-8"))
    run_failures = [TestFailure.from_plugin_dict(f) for f in (run_data.get("failures") or [])]
    passed_nodes = [strip_dot_slash(str(n)) for n in (run_data.get("passed") or []) if n]
    skipped_nodes = [strip_dot_slash(str(n)) for n in (run_data.get("skipped") or []) if n]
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
            tool_elapsed_ms=tool_ms,
        )

    ran_by_file: dict[str, list[str]] = {}
    fail_by_file: dict[str, list[dict[str, Any]]] = {}
    if run_res.returncode in (0, 1):
        requested_by_file: dict[str, list[str]] = {}
        for nid in nodes_to_run:
            norm_nid = strip_dot_slash(nid)
            requested_by_file.setdefault(norm_nid.split("::", 1)[0], []).append(norm_nid)
        for raw_f in run_data.get("failures") or []:
            fail_by_file.setdefault(
                strip_dot_slash(str(raw_f.get("nodeid", ""))).split("::", 1)[0], []
            ).append(raw_f)
        for tfile, fnodes in requested_by_file.items():
            if fnodes and all(nid in reported_nodes for nid in fnodes):
                ran_by_file[tfile] = fnodes

    cov_files_norm: dict[str, FileCoverage] = {}
    fresh_cov_payload_by_file: dict[str, dict[str, FileCoverage]] = {}
    covering_tests_by_line: dict[tuple[str, int], list[str]] = {}
    if cov_data_file.is_file():
        impact_map, fresh_raw_tf_cov, fresh_import_cov, sqlite_ok = (
            extract_typed_coverage_from_sqlite(cov_data_file, root)
        )
        if sqlite_ok and impact_map:
            covering_tests_by_line = invert_impact_map(impact_map)
        if cached_union_for_changed:
            merge_coverage_into_sqlite(cov_data_file, root, cached_union_for_changed)

        cj_timeout = deadline.sub_timeout(20.0, floor_s=5.0)
        cj_res = run_cmd(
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
        tool_ms += cj_res.elapsed_ms
        if cj_res.timed_out:
            raise GateInconclusive(
                "timeout",
                f"coverage json export timed out after {cj_timeout:.1f}s.",
                raw_output=cj_res.combined_output,
                tool_elapsed_ms=tool_ms,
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
            db.update_impact_map(
                impact_map,
                snapshot.base_sha,
                executed_node_ids=reported_nodes,
            )
            if sqlite_ok:
                for tfile in ran_by_file:
                    fresh_cov_payload_by_file[tfile] = build_test_file_coverage_payload(
                        tfile,
                        fresh_raw_tf_cov.get(tfile, {}),
                        fresh_import_cov,
                        imports_of,
                        repo_file_set,
                        contract.integrity.protected_test_globs,
                    )
        elif run_res.returncode in (0, 1) and ran_tests > 0 and cj_res.returncode != 0:
            if "no data to report" not in cj_res.combined_output.lower():
                raise GateInconclusive(
                    "coverage_error",
                    f"coverage json export failed (rc={cj_res.returncode}): "
                    f"{cj_res.combined_output.strip()[:160]}",
                    raw_output=cj_res.combined_output,
                    tool_elapsed_ms=tool_ms,
                )

    return PytestRunOutput(
        ran_tests=ran_tests,
        run_failures=run_failures,
        cov_files_norm=cov_files_norm,
        pytest_art_rel=pytest_art_rel,
        pytest_bytes=pytest_bytes,
        pytest_tokens=pytest_tokens,
        ran_by_file=ran_by_file,
        passed_by_file=passed_by_file,
        fail_by_file=fail_by_file,
        fresh_cov_payload_by_file=fresh_cov_payload_by_file,
        returncode=run_res.returncode,
        tool_elapsed_ms=tool_ms,
        covering_tests_by_line=covering_tests_by_line,
    )


def attribute_and_record_failures(
    all_failures: list[TestFailure],
    *,
    root: Path,
    snapshot: Snapshot,
    contract: Contract,
    db: EvidenceDB,
    run_id: str,
    python_exe: str,
    deadline: Deadline,
    env: Mapping[str, str] | None,
    nodes_to_run: Sequence[str],
    ran_by_file: Mapping[str, list[str]],
    fail_by_file: Mapping[str, list[dict[str, Any]]],
    tf_closure_hashes: Mapping[str, str],
    closure_hash_fn: Callable[[str, Sequence[str]], str],
    tool_ver: str,
    pytest_bytes: int,
    pytest_tokens: int,
    pytest_art_rel: str,
    fresh_cov_payload_by_file: Mapping[str, dict[str, FileCoverage]],
    gaps: list[str],
    attribute_failures_fn: Callable[..., BaselineAttributionResult] = attribute_failures,
) -> tuple[list[Finding], list[Finding], str, int, int, int]:
    """Attribute failures against HEAD, cache deterministic failures, deduplicate, and persist."""
    need_attr = [
        f
        for f in all_failures
        if f.cached_base_sha != snapshot.base_sha
        or f.attribution not in ("pre_existing", "patch_introduced")
    ]
    tool_ms = raw_bytes = raw_tokens = 0
    if need_attr:
        if not snapshot.base_sha:
            for f in need_attr:
                f.attribution = "patch_introduced"
        else:
            attr_res = attribute_failures_fn(
                snapshot.git_root,
                snapshot.base_sha,
                need_attr,
                python_exe,
                deadline.remaining_s(floor_s=5.0),
                env=env,
            )
            tool_ms += attr_res.tool_elapsed_ms
            if attr_res.raw_output:
                _hb_art, hb_bytes = db.write_artifact(
                    run_id, "gate1.head_baseline.log", attr_res.raw_output
                )
                raw_bytes += hb_bytes
                raw_tokens += estimate_tokens(attr_res.raw_output)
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
        store_test_file_cache(
            db,
            tfile,
            fnodes,
            tf_closure_hashes.get(tfile) or closure_hash_fn(tfile, fnodes),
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
    patch_findings: list[Finding] = []
    pre_existing_findings: list[Finding] = []
    detail_records: list[Gate1FindingRecord] = []
    for grp in groups:
        finding = grp.to_finding(contract.tools.test or ("pytest", "-q"))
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
        if grp.attribution == "pre_existing" and not contract.gate1.fail_on_pre_existing:
            pre_existing_findings.append(finding)
        else:
            patch_findings.append(finding)

    findings_details_path, _det_bytes = db.write_artifact(
        run_id,
        GATE1_FINDINGS_ARTIFACT,
        serialize_gate1_findings(detail_records),
    )
    return (
        patch_findings,
        pre_existing_findings,
        findings_details_path,
        tool_ms,
        raw_bytes,
        raw_tokens,
    )
