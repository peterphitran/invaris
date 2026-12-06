"""Gate 2 mutant record construction, survivor findings, and final `Gate2Result` assembly."""

from __future__ import annotations

import shlex
from collections.abc import Sequence

from invaris.artifacts import (
    GATE2_MUTANTS_ARTIFACT,
    MutantArtifactRecord,
    serialize_gate2_mutants,
)
from invaris.ast_mutator import MutantSpec
from invaris.contract import Contract
from invaris.evidence.store import EvidenceDB
from invaris.gate2.execution import merged_wall_ms
from invaris.gate2.planning import (
    MAX_SAMPLE_TESTS,
    MUTATOR_VERSION,
    RANKED_BY,
    Gate2Result,
    rank_tests_by_affinity,
    select_sample_tests,
)
from invaris.primitives import Deadline, GateInconclusive
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_INCONCLUSIVE,
    CHECK_PASS,
    CheckOutcome,
    Finding,
    estimate_tokens,
    make_root_cause_hash,
)


def mutant_record(
    m: MutantSpec,
    status: str,
    impacted_nodes: list[str],
    *,
    cached: bool = False,
    cache_tier: str | None = None,
    killing_test_file: str | None = None,
    killing_nodeid: str | None = None,
) -> MutantArtifactRecord:
    rc_hash = make_root_cause_hash(
        "gate2", "surviving_mutant", m.file_path, str(m.line_no), m.mutant_id
    )
    return MutantArtifactRecord(
        mutant_id=m.mutant_id,
        root_cause_hash=rc_hash,
        file_path=m.file_path,
        line_no=m.line_no,
        operator=m.operator,
        original_snippet=m.original_snippet,
        mutated_snippet=m.mutated_snippet,
        unified_diff=m.unified_diff,
        impacted_tests=tuple(impacted_nodes),
        status=status,
        cached=cached,
        cache_tier=cache_tier if cached else None,
        killing_test_file=killing_test_file or None,
        killing_nodeid=killing_nodeid or None,
        risk_score=m.risk_score,
        risk_reasons=m.risk_reasons,
    )


def mutant_record_sort_key(rec: MutantArtifactRecord) -> tuple[str, int, str, str, str, str]:
    return (
        rec.file_path,
        rec.line_no if rec.line_no is not None else 0,
        rec.operator,
        rec.original_snippet,
        rec.mutated_snippet,
        rec.mutant_id,
    )


def mutant_finding(
    rec: MutantArtifactRecord,
    test_cmd: Sequence[str] | None,
    *,
    pre_ranked: bool = False,
) -> Finding:
    base = list(test_cmd) if test_cmd else ["pytest", "-q"]
    tests = list(rec.impacted_tests)
    ordered = tests if pre_ranked else rank_tests_by_affinity(rec.file_path, tests)
    samples = select_sample_tests(ordered, limit=MAX_SAMPLE_TESTS)
    if samples:
        base.append(samples[0])
    min_cmd = " ".join(shlex.quote(x) for x in base)
    line_no = rec.line_no if rec.line_no is not None else 1
    return Finding(
        gate=2,
        kind="surviving_mutant",
        attribution="patch_introduced",
        location=f"{rec.file_path}:{line_no}",
        rule=rec.operator,
        summary=(
            f"Mutating `{rec.original_snippet}` to `{rec.mutated_snippet}` "
            "was not caught by any impacted test."
        ),
        file_path=rec.file_path,
        line_no=line_no,
        root_cause_hash=rec.root_cause_hash,
        affected_tests=len(tests),
        sample_tests=samples,
        minimal_cmd=min_cmd,
    )


def inconclusive_gate2(
    exc: GateInconclusive,
    *,
    db: EvidenceDB,
    run_id: str,
    deadline: Deadline,
    tool_intervals: Sequence[tuple[float, float]],
    extra_gaps: Sequence[str] = (),
) -> Gate2Result:
    raw_out = exc.raw_output or (exc.summary + "\n")
    art_rel, art_bytes = db.write_artifact(run_id, "gate2.error.log", raw_out)
    art_toks = estimate_tokens(raw_out)
    el_ms = deadline.elapsed_ms()
    tool_ms = min(el_ms, merged_wall_ms(tool_intervals))
    inc_gaps = list(extra_gaps)
    inc_findings: list[Finding] = []
    if exc.decisive:
        inc_findings.append(
            Finding(
                gate=2,
                kind="tool_error",
                attribution="environment",
                location=exc.location,
                rule=exc.rule,
                summary=exc.summary[:240],
            )
        )
    elif exc.gap:
        inc_gaps.append(exc.gap)
    return Gate2Result(
        outcomes=[
            CheckOutcome(
                check_id="gate2.mutation",
                gate=2,
                status=CHECK_INCONCLUSIVE,
                decisive=exc.decisive,
                elapsed_ms=el_ms,
                tool_elapsed_ms=tool_ms,
                tool_version=MUTATOR_VERSION,
                reason=exc.summary[:160],
                findings=inc_findings,
                raw_bytes=art_bytes,
                raw_tokens_est=art_toks,
                artifact_path=art_rel,
            )
        ],
        gaps=inc_gaps,
        raw_bytes_suppressed=art_bytes,
        raw_tokens_est=art_toks,
        elapsed_ms=el_ms,
        tool_elapsed_ms=tool_ms,
    )


def finalize_gate2_result(
    *,
    contract: Contract,
    db: EvidenceDB,
    run_id: str,
    deadline: Deadline,
    tool_ver: str,
    tool_intervals: Sequence[tuple[float, float]],
    all_records_with_blocking: list[tuple[MutantArtifactRecord, bool]],
    raw_log_lines: Sequence[str],
    gaps: list[str],
    baseline_inconclusive: CheckOutcome | None,
    has_blocking_plan: bool,
    has_scheduled: bool,
    budget_reached: bool,
    max_muts: int,
    total_candidates: int,
    selected_total: int,
    sticky_survivors_pinned: int,
    evaluated_so_far: int,
    killed: int,
    survived: int,
    timeouts: int,
    unevaluated: int,
    errors: int,
    blocking_errors: int,
    advisory_errors: int,
    blocking_unevaluated: int,
    advisory_unevaluated: int,
    cached_files: int,
    mutants_cached: int,
    cache_hits: int,
    untested_survived: int,
) -> Gate2Result:
    """Persist Gate 2 log/mutants artifacts and assemble the final `Gate2Result`."""
    all_records_with_blocking.sort(key=lambda pair: mutant_record_sort_key(pair[0]))
    all_mutant_records: list[MutantArtifactRecord] = []
    blocking_findings: list[Finding] = []
    for rec, blocking in all_records_with_blocking:
        all_mutant_records.append(rec)
        if rec.status == "survived":
            if blocking:
                blocking_findings.append(mutant_finding(rec, contract.tools.test, pre_ranked=True))
            else:
                gaps.append(
                    f"advisory surviving mutant at {rec.file_path}:{rec.line_no}: "
                    f"`{rec.original_snippet}` -> `{rec.mutated_snippet}`"
                )

    if budget_reached:
        t_cap = contract.budgets.gate2_timeout_s
        gaps.append(
            f"mutation_budget_reached: evaluated {evaluated_so_far}/{total_candidates} "
            f"mutants (max_mutants_per_run={max_muts}, timeout={t_cap}s, "
            f"selected={selected_total}/{total_candidates}, ranked_by={RANKED_BY}, "
            f"sticky_survivors_pinned={sticky_survivors_pinned})."
        )
    if advisory_errors > 0:
        gaps.append(
            f"advisory_mutation_runner_error: {advisory_errors} advisory mutant(s) errored."
        )

    log_text = "\n".join(raw_log_lines) + "\n"
    log_art, log_bytes = db.write_artifact(run_id, "gate2.mutation.log", log_text)
    raw_bytes_total = log_bytes
    raw_tokens_total = estimate_tokens(log_text)

    mut_text = serialize_gate2_mutants(all_mutant_records)
    mut_art, _mut_bytes = db.write_artifact(run_id, GATE2_MUTANTS_ARTIFACT, mut_text)

    elapsed_ms = deadline.elapsed_ms()
    tool_ms_total = min(elapsed_ms, merged_wall_ms(tool_intervals))

    if baseline_inconclusive is not None:
        baseline_inconclusive.artifact_path = log_art
        baseline_inconclusive.raw_bytes = raw_bytes_total
        baseline_inconclusive.raw_tokens_est = raw_tokens_total
        baseline_inconclusive.elapsed_ms = elapsed_ms
        baseline_inconclusive.tool_elapsed_ms = tool_ms_total
        final_outcome = baseline_inconclusive
    else:
        outcome_decisive = has_blocking_plan
        if blocking_findings:
            status = CHECK_FAIL
            outcome_decisive = True
            reason = f"{len(blocking_findings)} surviving mutant(s) on high-risk hunks"
        elif blocking_errors > 0:
            status = CHECK_INCONCLUSIVE
            outcome_decisive = True
            reason = f"{blocking_errors} mutant execution error(s)"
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
        elif blocking_unevaluated > 0 or (
            has_blocking_plan and evaluated_so_far == 0 and total_candidates > 0
        ):
            status = CHECK_INCONCLUSIVE
            outcome_decisive = True
            reason = (
                f"Gate 2 budget exhausted: {blocking_unevaluated} blocking mutant(s) unevaluated "
                f"({evaluated_so_far}/{selected_total} evaluated)"
            )
            blocking_findings = [
                Finding(
                    gate=2,
                    kind="tool_error",
                    attribution="environment",
                    location="",
                    rule="mutation_budget_exhausted",
                    summary=reason[:240],
                )
            ]
        elif not has_blocking_plan and (
            advisory_errors > 0
            or advisory_unevaluated > 0
            or (evaluated_so_far == 0 and total_candidates > 0)
        ):
            status = CHECK_INCONCLUSIVE
            outcome_decisive = False
            reason = (
                f"advisory mutation incomplete (evaluated={evaluated_so_far}, "
                f"unevaluated={advisory_unevaluated}, errors={advisory_errors})"
            )
        else:
            status = CHECK_PASS
            reason = f"killed={killed}, survived={survived}, timeout={timeouts}"
        final_outcome = CheckOutcome(
            check_id="gate2.mutation",
            gate=2,
            status=status,
            decisive=outcome_decisive,
            cached=bool(
                mutants_cached > 0
                and not has_scheduled
                and untested_survived == 0
                and unevaluated == 0
            ),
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
        unevaluated=unevaluated,
        errors=errors,
        cached_files=cached_files,
        mutants_cached=mutants_cached,
        cache_hits=cache_hits,
        gaps=gaps,
        raw_bytes_suppressed=raw_bytes_total,
        raw_tokens_est=raw_tokens_total,
        elapsed_ms=elapsed_ms,
        tool_elapsed_ms=tool_ms_total,
        mutants_artifact_path=mut_art,
        ranked_by=RANKED_BY,
        total_candidates=total_candidates,
        selected_count=selected_total,
        sticky_survivors_pinned=sticky_survivors_pinned,
    )
