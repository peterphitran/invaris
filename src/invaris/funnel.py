"""Fail-fast verification orchestrator across Gates 0, 1, 2, and the opt-in Gate 3."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path

from invaris.adapters.pytest_cov import Gate1Result, run_gate1
from invaris.artifacts import (
    LANGUAGE_FINDINGS_SUFFIX,
    LanguageFindingRecord,
    serialize_language_findings,
)
from invaris.base_probe import run_gate1_base_probe
from invaris.contract import CONTRACT_REL_PATH, Contract, ContractError, load_contract
from invaris.contract_location import find_contract_location, ignore_borrowed_contract_evidence
from invaris.env_file import read_env_file, with_env_file
from invaris.evidence.schema import EvidenceDBError
from invaris.evidence.store import EvidenceDB
from invaris.gate0 import Gate0Result, gate0_summary_line, run_gate0
from invaris.gate1.generic import execute_generic_gate1
from invaris.gate2.generic import run_generic_gate2
from invaris.gate3 import Gate3Result, run_gate3
from invaris.head_baseline import run_head_static_baseline
from invaris.import_graph import build_import_graph
from invaris.languages.detect import narrow_snapshot, resolve_active_languages
from invaris.languages.gate0_generic import (
    check_core_protected_paths,
    non_code_gate0,
    run_generic_gate0,
)
from invaris.languages.ids import LanguageId, language_for_path, namespaced_check_id
from invaris.languages.protocol import LanguageAdapter
from invaris.languages.registry import get_adapter
from invaris.languages.selection import language_paths
from invaris.languages.toolchain import fail_closed_outcome, probe_failure_outcome
from invaris.mutator import Gate2Result, run_gate2
from invaris.snapshot import (
    Snapshot,
    SnapshotError,
    capture_snapshot,
    has_working_tree_conflicts,
    list_repo_files,
    list_staged_files,
)
from invaris.staged_worktree import (
    MaterializedIndexWorktree,
    bind_contract_for_worktree,
    sanitize_finding_paths,
)
from invaris.verdict import (
    CHECK_NA,
    CHECK_PASS,
    INCONCLUSIVE,
    PASS,
    AssertionDiff,
    AssertionValues,
    CheckOutcome,
    Finding,
    aggregate_verdict,
)
from invaris.verdict_assembly import (
    MAX_INLINE_FINDINGS,
    MAX_INLINE_SURVIVING_MUTANTS,
    PHASE_TO_MAX_GATE,
    VALID_PHASES,
    assemble_and_persist_verdict,
    build_error_verdict,
    new_run_id,
    resolve_max_gate,
)
from invaris.verdict_assembly import (
    select_inline_findings as _select_inline_findings,
)

GATE3 = 3

__all__ = [
    "MAX_INLINE_FINDINGS",
    "MAX_INLINE_SURVIVING_MUTANTS",
    "PHASE_TO_MAX_GATE",
    "VALID_PHASES",
    "_select_inline_findings",
    "resolve_max_gate",
    "run_head_static_baseline",
    "verify_patch",
]


@dataclass
class LanguageRun:
    outcomes: list[CheckOutcome] = field(default_factory=list)
    gates: dict[str, str] = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)
    stopped_at_gate: int = 0


def _language_finding_record(finding: Finding, log_name: str) -> LanguageFindingRecord:
    record = LanguageFindingRecord(
        root_cause_hash=finding.root_cause_hash,
        kind=finding.kind,
        location=finding.location,
        sample_tests=tuple(finding.sample_tests),
        minimal_command=finding.minimal_cmd,
        log_artifact=log_name,
    )
    match finding.assertion:
        case AssertionValues(expected=expected, received=received):
            return replace(record, expected=expected, received=received)
        case AssertionDiff(diff=diff):
            return replace(record, diff=diff)
    return record


@dataclass(frozen=True)
class SuppressedRawOutput:
    raw_bytes_suppressed: int
    raw_tokens_est: int


def _check_artifact(log_path: str, findings_path: str) -> str:
    """The findings file names the log, so a check that wrote one points at it."""
    return findings_path or log_path


def _persist_language_evidence(
    db: EvidenceDB, run_id: str, outcomes: Sequence[CheckOutcome]
) -> SuppressedRawOutput:
    raw_bytes = raw_tokens = 0
    for outcome in outcomes:
        stem = outcome.check_id.replace(":", ".")
        log_name = log_path = findings_path = ""
        if outcome.raw_output:
            log_name = f"{stem}.log"
            log_path, written = db.write_artifact(run_id, log_name, outcome.raw_output)
            raw_bytes += written
            raw_tokens += outcome.raw_tokens_est
        if outcome.findings:
            records = [_language_finding_record(f, log_name) for f in outcome.findings]
            findings_path, _written = db.write_artifact(
                run_id, f"{stem}{LANGUAGE_FINDINGS_SUFFIX}", serialize_language_findings(records)
            )
        artifact_path = _check_artifact(log_path, findings_path)
        if artifact_path:
            outcome.artifact_path = artifact_path
    return SuppressedRawOutput(raw_bytes_suppressed=raw_bytes, raw_tokens_est=raw_tokens)


def _gate_verdict(outcomes: Sequence[CheckOutcome]) -> str:
    live = [o for o in outcomes if o.status != CHECK_NA]
    return aggregate_verdict(live)[0] if live else PASS


def _gate_line(
    outcomes: Sequence[CheckOutcome], started: float, *, with_reasons: bool = False
) -> str:
    live = [o for o in outcomes if o.status != CHECK_NA]
    if outcomes and not live:
        return f"SKIPPED ({outcomes[0].reason})"
    reasons = "; ".join(o.reason for o in live if o.reason) if with_reasons else ""
    detail = f"{reasons}; " if reasons else ""
    return (
        f"{_gate_verdict(outcomes)} "
        f"({detail}{len(outcomes)} check(s), {time.monotonic() - started:.2f}s)"
    )


def _run_language_adapter(
    adapter: LanguageAdapter,
    snapshot: Snapshot,
    contract: Contract,
    run_id: str,
    *,
    max_gate: int,
    all_gates: bool,
    allow_protected_edits: bool,
    env: Mapping[str, str] | None,
) -> LanguageRun:
    language = adapter.language_id
    run = LanguageRun()
    try:
        probe = adapter.probe_toolchain(snapshot, contract, env)
        if not probe.ok:
            run.outcomes.append(
                probe_failure_outcome(namespaced_check_id(language, "toolchain"), 0, probe)
            )
            run.gates[f"{language}:gate0_static_integrity"] = f"INCONCLUSIVE ({probe.tool})"
            return run

        t0 = time.monotonic()
        g0 = run_generic_gate0(
            adapter,
            snapshot,
            contract,
            run_id,
            allow_protected_edits=allow_protected_edits,
            env=env,
        )
        run.outcomes.extend(g0)
        g0_verdict = _gate_verdict(g0)
        run.gates[f"{language}:gate0_static_integrity"] = _gate_line(g0, t0)

        if max_gate < 1 or (g0_verdict != PASS and not all_gates):
            return run
        run.stopped_at_gate = 1
        t1 = time.monotonic()
        g1 = execute_generic_gate1(adapter, snapshot, contract, run_id, env=env)
        run.outcomes.extend(g1.outcomes)
        run.gaps.extend(g1.gaps)
        g1_verdict = _gate_verdict(g1.outcomes)
        run.gates[f"{language}:gate1_behavior_coverage"] = _gate_line(
            g1.outcomes, t1, with_reasons=True
        )

        if max_gate < 2 or not ((g0_verdict == PASS and g1_verdict == PASS) or all_gates):
            return run
        run.stopped_at_gate = 2
        t2 = time.monotonic()
        g2 = run_generic_gate2(adapter, snapshot, contract, g1.coverage, run_id, env=env)
        run.outcomes.append(g2)
        run.gates[f"{language}:gate2_diff_mutation"] = _gate_line([g2], t2)
    except Exception as exc:
        run.outcomes.append(
            fail_closed_outcome(
                namespaced_check_id(language, "adapter"),
                run.stopped_at_gate,
                "adapter_exception",
                f"{type(exc).__name__}: {exc}",
            )
        )
    return run


def _run_other_languages(
    active: Sequence[LanguageId],
    snapshot: Snapshot,
    contract: Contract,
    run_id: str,
    *,
    max_gate: int,
    all_gates: bool,
    allow_protected_edits: bool,
    env: Mapping[str, str] | None,
) -> LanguageRun:
    combined = LanguageRun()
    for language in active:
        if language == "python":
            continue
        adapter = get_adapter(language)
        if adapter is None:
            if any(language_for_path(c.path) == language for c in snapshot.changes):
                combined.outcomes.append(
                    fail_closed_outcome(
                        namespaced_check_id(language, "adapter"),
                        0,
                        "adapter_unregistered",
                        f"no adapter is registered for language `{language}`",
                    )
                )
                combined.gates[f"{language}:gate0_static_integrity"] = "INCONCLUSIVE (unregistered)"
            continue
        paths = language_paths(adapter, snapshot)
        if not paths:
            continue
        scoped = narrow_snapshot(snapshot, paths)
        run = _run_language_adapter(
            adapter,
            scoped,
            contract,
            run_id,
            max_gate=max_gate,
            all_gates=all_gates,
            allow_protected_edits=allow_protected_edits,
            env=env,
        )
        combined.outcomes.extend(run.outcomes)
        combined.gates.update(run.gates)
        combined.gaps.extend(run.gaps)
        combined.stopped_at_gate = max(combined.stopped_at_gate, run.stopped_at_gate)
    return combined


def _python_scope(snapshot: Snapshot, active: Sequence[LanguageId]) -> tuple[Snapshot, bool]:
    if tuple(active) == ("python",):
        return snapshot, True
    others = set(active) - {"python"}
    kept = [c.path for c in snapshot.changes if language_for_path(c.path) not in others]
    scoped = narrow_snapshot(snapshot, kept)
    return scoped, "python" in active and bool(scoped.changes)


def _error_verdict_with_optional_db(
    root: Path,
    *,
    run_id: str,
    base_sha: str,
    candidate_hash: str,
    rule: str,
    summary: str,
    elapsed_ms: int,
) -> dict:
    if (root / ".invaris").is_dir():
        try:
            with EvidenceDB(root) as db:
                return build_error_verdict(
                    run_id=run_id,
                    base_sha=base_sha,
                    candidate_hash=candidate_hash,
                    rule=rule,
                    summary=summary,
                    elapsed_ms=elapsed_ms,
                    db=db,
                )
        except EvidenceDBError:
            pass
    return build_error_verdict(
        run_id=run_id,
        base_sha=base_sha,
        candidate_hash=candidate_hash,
        rule=rule,
        summary=summary,
        elapsed_ms=elapsed_ms,
    )


def _load_staged_contract(
    real_root: Path,
    wt_dir: Path,
    snapshot: Snapshot,
) -> Contract:
    if (wt_dir / CONTRACT_REL_PATH).is_file():
        return load_contract(wt_dir)
    contract_posix = CONTRACT_REL_PATH.as_posix()
    contract_deleted = any(
        ch.path == contract_posix and ch.status == "D" for ch in snapshot.changes
    )
    if not contract_deleted and find_contract_location(real_root) is not None:
        return load_contract(real_root)
    return load_contract(wt_dir)


def verify_patch(
    repo_root: Path,
    *,
    base_ref: str = "HEAD",
    max_gate: int | None = None,
    phase: str | None = None,
    target_paths: Sequence[str] | None = None,
    allow_protected_edits: bool = False,
    all_gates: bool = False,
    no_cache: bool = False,
    staged: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict:
    """Run the fail-fast verification funnel and return a compact structured verdict dict."""
    t_start = time.monotonic()
    effective_max_gate = resolve_max_gate(max_gate=max_gate, phase=phase)
    root = repo_root.resolve()
    run_id = new_run_id()

    with ExitStack() as stack:
        wt_dir: Path | None = None
        initial_repo_files: list[str] | None = None
        exec_env: Mapping[str, str] | None = env

        if staged:
            try:
                snapshot = capture_snapshot(root, base_ref=base_ref, staged=True)
            except SnapshotError as exc:
                return _error_verdict_with_optional_db(
                    root,
                    run_id=run_id,
                    base_sha="",
                    candidate_hash="",
                    rule="snapshot_error",
                    summary=str(exc),
                    elapsed_ms=int((time.monotonic() - t_start) * 1000),
                )

            if has_working_tree_conflicts(root):
                try:
                    wt = stack.enter_context(MaterializedIndexWorktree(root))
                except SnapshotError as exc:
                    return _error_verdict_with_optional_db(
                        root,
                        run_id=run_id,
                        base_sha=snapshot.base_sha,
                        candidate_hash=snapshot.candidate_hash,
                        rule="snapshot_error",
                        summary=str(exc),
                        elapsed_ms=int((time.monotonic() - t_start) * 1000),
                    )
                assert wt.wt_dir is not None
                wt_dir = wt.wt_dir
                try:
                    raw_contract = _load_staged_contract(root, wt_dir, snapshot)
                except ContractError as exc:
                    return _error_verdict_with_optional_db(
                        root,
                        run_id=run_id,
                        base_sha=snapshot.base_sha,
                        candidate_hash=snapshot.candidate_hash,
                        rule="contract_error",
                        summary=str(exc),
                        elapsed_ms=int((time.monotonic() - t_start) * 1000),
                    )
                contract = bind_contract_for_worktree(raw_contract, root, wt_dir)
                snapshot = replace(
                    snapshot,
                    repo_root=wt_dir,
                    source_repo_root=root,
                    sitecustomize_dir=wt.sitecustomize_dir,
                )
                exec_env = wt.build_env(env)
                initial_repo_files = list_staged_files(root, worktree_root=wt_dir)
            else:
                try:
                    contract = load_contract(root)
                except ContractError as exc:
                    return _error_verdict_with_optional_db(
                        root,
                        run_id=run_id,
                        base_sha=snapshot.base_sha,
                        candidate_hash=snapshot.candidate_hash,
                        rule="contract_error",
                        summary=str(exc),
                        elapsed_ms=int((time.monotonic() - t_start) * 1000),
                    )
                initial_repo_files = list_staged_files(root)
        else:
            try:
                contract = load_contract(root)
            except ContractError as exc:
                return _error_verdict_with_optional_db(
                    root,
                    run_id=run_id,
                    base_sha="",
                    candidate_hash="",
                    rule="contract_error",
                    summary=str(exc),
                    elapsed_ms=int((time.monotonic() - t_start) * 1000),
                )

            try:
                snapshot = capture_snapshot(root, base_ref=base_ref, staged=False)
            except SnapshotError as exc:
                return _error_verdict_with_optional_db(
                    root,
                    run_id=run_id,
                    base_sha="",
                    candidate_hash="",
                    rule="snapshot_error",
                    summary=str(exc),
                    elapsed_ms=int((time.monotonic() - t_start) * 1000),
                )

        if effective_max_gate >= GATE3 and not contract.gate3.enabled:
            return _error_verdict_with_optional_db(
                root,
                run_id=run_id,
                base_sha=snapshot.base_sha,
                candidate_hash=snapshot.candidate_hash,
                rule="gate3_disabled",
                summary=(
                    "Gate 3 was requested (max_gate=3 or --phase spec) but [gate3] enabled = false "
                    "in .invaris/contract.toml; enable it and commit a spec before verifying"
                ),
                elapsed_ms=int((time.monotonic() - t_start) * 1000),
            )

        if contract.tools.env_file is not None:
            env_values = read_env_file(root / contract.tools.env_file)
            if env_values is None:
                return _error_verdict_with_optional_db(
                    root,
                    run_id=run_id,
                    base_sha=snapshot.base_sha,
                    candidate_hash=snapshot.candidate_hash,
                    rule="env_file_missing",
                    summary=(
                        f"[tools] env_file `{contract.tools.env_file}` does not exist; "
                        "create it or remove the setting from .invaris/contract.toml"
                    ),
                    elapsed_ms=int((time.monotonic() - t_start) * 1000),
                )
            exec_env = with_env_file(exec_env, env_values)

        if (location := find_contract_location(root)) is not None:
            ignore_borrowed_contract_evidence(location)
        try:
            db = EvidenceDB(root)
        except EvidenceDBError as exc:
            elapsed_ms = int((time.monotonic() - t_start) * 1000)
            return build_error_verdict(
                run_id=run_id,
                base_sha=snapshot.base_sha,
                candidate_hash=snapshot.candidate_hash,
                rule="evidence_db_error",
                summary=str(exc),
                elapsed_ms=elapsed_ms,
            )

        exec_root = snapshot.repo_root
        active_languages = resolve_active_languages(
            contract.project.languages, exec_root, snapshot.changes
        )
        py_snapshot, run_python = _python_scope(snapshot, active_languages)
        non_code = non_code_gate0(snapshot, contract, allow_protected_edits=allow_protected_edits)
        run_python = run_python and non_code is None
        with db:
            gates: dict[str, str] = {}
            if run_python:
                g0 = run_gate0(
                    py_snapshot,
                    contract,
                    db,
                    run_id,
                    allow_protected_edits=allow_protected_edits,
                    all_gates=all_gates,
                    no_cache=no_cache,
                    env=exec_env,
                    repo_files=initial_repo_files,
                    run_head_static_baseline_fn=run_head_static_baseline,
                )
                gate0_verdict, _g0_reason = aggregate_verdict(g0.outcomes)
                gates["gate0_static_integrity"] = gate0_summary_line(
                    g0.outcomes, gate0_verdict, g0.elapsed_s
                )
            else:
                core_outcome = non_code or check_core_protected_paths(
                    snapshot, contract, allow_protected_edits=allow_protected_edits
                )
                if core_outcome is not None:
                    g0 = Gate0Result(outcomes=[core_outcome])
                    gate0_verdict, _g0_reason = aggregate_verdict(g0.outcomes)
                    gates["gate0_core_integrity"] = f"{gate0_verdict} ({core_outcome.reason})"
                else:
                    g0 = Gate0Result(outcomes=[])
                    gate0_verdict = PASS
            stopped_at_gate = 0
            all_outcomes: list[CheckOutcome] = list(g0.outcomes)
            pre_existing_objs: list[Finding] = []
            gaps: list[str] = list(g0.gaps)
            raw_bytes_suppressed = g0.raw_bytes_suppressed
            raw_tokens_suppressed = g0.raw_tokens_suppressed
            shared_repo_files = (
                g0.shared_repo_files if g0.shared_repo_files is not None else initial_repo_files
            )
            shared_import_graph = g0.shared_import_graph
            g1_result: Gate1Result | None = None

            g1_verdict = PASS
            g2_verdict = PASS
            should_run_gate1 = (
                run_python and effective_max_gate >= 1 and (gate0_verdict == PASS or all_gates)
            )
            if should_run_gate1:
                if shared_repo_files is None:
                    shared_repo_files = list_repo_files(exec_root)
                if shared_import_graph is None:
                    shared_import_graph = build_import_graph(
                        exec_root, shared_repo_files, extra_sources=g0.deleted_py_sources
                    )
                stopped_at_gate = 1
                g1_result = run_gate1(
                    py_snapshot,
                    contract,
                    db,
                    run_id,
                    no_cache=no_cache,
                    env=exec_env,
                    repo_files=shared_repo_files,
                    import_graph=shared_import_graph,
                )
                g1_verdict, _g1_reason = aggregate_verdict(g1_result.outcomes)
                if g1_verdict == PASS and contract.gate1.new_test_base_probe != "off":
                    run_gate1_base_probe(
                        py_snapshot,
                        contract,
                        db,
                        run_id,
                        g1_result,
                        no_cache=no_cache,
                        env=exec_env,
                    )
                    g1_verdict, _g1_reason = aggregate_verdict(g1_result.outcomes)
                gates["gate1_behavior_coverage"] = g1_result.summary_line(g1_verdict)
                all_outcomes.extend(g1_result.outcomes)
                pre_existing_objs.extend(g1_result.pre_existing_findings)
                gaps.extend(g1_result.gaps)
                raw_bytes_suppressed += g1_result.raw_bytes_suppressed
                raw_tokens_suppressed += g1_result.raw_tokens_est

            g2_result: Gate2Result | None = None
            should_run_gate2 = (
                run_python
                and effective_max_gate >= 2
                and ((gate0_verdict == PASS and g1_verdict == PASS) or all_gates)
            )
            if should_run_gate2:
                if shared_repo_files is None:
                    shared_repo_files = list_repo_files(exec_root)
                if shared_import_graph is None:
                    shared_import_graph = build_import_graph(
                        exec_root, shared_repo_files, extra_sources=g0.deleted_py_sources
                    )
                g2_result = run_gate2(
                    py_snapshot,
                    contract,
                    db,
                    run_id,
                    target_paths=target_paths,
                    no_cache=no_cache,
                    env=exec_env,
                    repo_files=shared_repo_files,
                    import_graph=shared_import_graph,
                    known_counts_by_file=(
                        g1_result.collected_counts_by_file if g1_result is not None else None
                    ),
                    pytest_version=(g1_result.pytest_version if g1_result is not None else ""),
                    line_covering_tests=(
                        g1_result.covering_tests_by_line if g1_result is not None else None
                    ),
                    cached_test_files=(
                        g1_result.cached_test_files if g1_result is not None else None
                    ),
                )
                if g2_result.skipped:
                    gates["gate2_diff_mutation"] = g2_result.summary_line(PASS)
                else:
                    stopped_at_gate = 2
                    if any(o.decisive for o in g2_result.outcomes):
                        g2_verdict, _g2_reason = aggregate_verdict(g2_result.outcomes)
                    elif all(o.status == CHECK_PASS for o in g2_result.outcomes):
                        g2_verdict = PASS
                    else:
                        g2_verdict = INCONCLUSIVE
                    gates["gate2_diff_mutation"] = g2_result.summary_line(g2_verdict)
                    all_outcomes.extend(g2_result.outcomes)
                    gaps.extend(g2_result.gaps)
                    raw_bytes_suppressed += g2_result.raw_bytes_suppressed
                    raw_tokens_suppressed += g2_result.raw_tokens_est

            if run_python or gate0_verdict == PASS or all_gates:
                lang_run = _run_other_languages(
                    active_languages,
                    snapshot,
                    contract,
                    run_id,
                    max_gate=effective_max_gate,
                    all_gates=all_gates,
                    allow_protected_edits=allow_protected_edits,
                    env=exec_env,
                )
            else:
                lang_run = LanguageRun()
            all_outcomes.extend(lang_run.outcomes)
            gates.update(lang_run.gates)
            gaps.extend(lang_run.gaps)
            stopped_at_gate = max(stopped_at_gate, lang_run.stopped_at_gate)
            lang_verdict = _gate_verdict(lang_run.outcomes)

            g3_result: Gate3Result | None = None
            should_run_gate3 = effective_max_gate >= GATE3 and (
                (
                    gate0_verdict == PASS
                    and g1_verdict == PASS
                    and g2_verdict == PASS
                    and lang_verdict == PASS
                )
                or all_gates
            )
            if should_run_gate3:
                stopped_at_gate = GATE3
                g3_result = run_gate3(snapshot, contract, run_id, env=exec_env)
                g3_verdict, _g3_reason = aggregate_verdict(g3_result.outcomes)
                gates["gate3_blind_spec"] = g3_result.summary_line(g3_verdict)
                report_path, _report_bytes = db.write_artifact(
                    run_id, "gate3.report.json", g3_result.report_json()
                )
                for outcome in g3_result.outcomes:
                    outcome.artifact_path = report_path
                all_outcomes.extend(g3_result.outcomes)
                gaps.extend(g3_result.gaps)
                raw_bytes_suppressed += g3_result.raw_bytes_suppressed
                raw_tokens_suppressed += g3_result.raw_tokens_est

            if wt_dir is not None:
                sanitize_finding_paths(
                    all_outcomes,
                    [*pre_existing_objs, *(pf for pf, _art in g0.pre_existing)],
                    wt_dir,
                )
            lang_output = _persist_language_evidence(db, run_id, lang_run.outcomes)
            raw_bytes_suppressed += lang_output.raw_bytes_suppressed
            raw_tokens_suppressed += lang_output.raw_tokens_est

            elapsed_ms = int((time.monotonic() - t_start) * 1000)
            return assemble_and_persist_verdict(
                db=db,
                run_id=run_id,
                snapshot=snapshot,
                effective_max_gate=effective_max_gate,
                stopped_at_gate=stopped_at_gate,
                gates=gates,
                gate0_outcomes=g0.outcomes,
                all_outcomes=all_outcomes,
                gate0_pre_existing=g0.pre_existing,
                pre_existing_objs=pre_existing_objs,
                gaps=gaps,
                g1_result=g1_result,
                g2_result=g2_result,
                g3_result=g3_result,
                language_outcomes=lang_run.outcomes,
                head_static_cache_hits=g0.head_static_cache_hits,
                raw_bytes_suppressed=raw_bytes_suppressed,
                raw_tokens_suppressed=raw_tokens_suppressed,
                elapsed_ms=elapsed_ms,
            )
