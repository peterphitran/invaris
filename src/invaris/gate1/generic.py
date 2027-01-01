"""Language-neutral Gate 1 driver: shared diff coverage math and tier enforcement."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

from invaris.contract import Contract
from invaris.languages.ids import namespaced_check_id
from invaris.languages.protocol import CoverageReport, LanguageAdapter, TestRunOutcome
from invaris.languages.selection import added_test_paths, owned_changes, production_changes
from invaris.languages.toolchain import fail_closed_outcome, probe_failure_outcome
from invaris.snapshot import FileChange, Snapshot, changed_line_numbers
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_NA,
    CHECK_PASS,
    CheckOutcome,
    Finding,
)

GATE = 1
NO_COVERAGE_RULE = "no_coverage_data"
DIFF_COVERAGE_RULE = "diff_line_coverage"


@dataclass(frozen=True)
class Gate1Run:
    outcomes: list[CheckOutcome]
    coverage: CoverageReport | None = None
    gaps: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DiffCoverageVerdict:
    findings: list[Finding]
    unmeasured: list[str]
    gaps: list[str]
    covered: int
    total: int

    @property
    def pct(self) -> float | None:
        return round(100.0 * self.covered / self.total, 1) if self.total else None


def evaluate_diff_coverage(
    contract: Contract,
    production: Sequence[FileChange],
    coverage: CoverageReport | None,
) -> DiffCoverageVerdict:
    findings: list[Finding] = []
    unmeasured: list[str] = []
    gaps: list[str] = []
    covered_total = executable_total = 0
    for change in production:
        tier = contract.risk_tier_for(change.path)
        min_cov = contract.gate1.min_coverage_for_tier(tier)
        changed = changed_line_numbers(change)
        if min_cov <= 0 or not changed:
            continue
        if (
            coverage is None
            or change.path not in coverage.executable_lines
            and change.path not in coverage.covered_lines
        ):
            unmeasured.append(change.path)
            continue
        covered = coverage.covered_lines.get(change.path, set())
        executable = (coverage.executable_lines.get(change.path, set()) | covered) & changed
        if not executable:
            continue
        hit = covered & executable
        covered_total += len(hit)
        executable_total += len(executable)
        pct = 100.0 * len(hit) / len(executable)
        if pct >= min_cov:
            continue
        missing = sorted(executable - hit)
        summary = (
            f"Diff line coverage on `{change.path}` ({tier} tier) is {pct:.1f}% "
            f"below the {min_cov:.0f}% threshold (uncovered lines {missing[:5]})."
        )
        if contract.gate1.strict_diff_coverage:
            findings.append(
                Finding(
                    gate=GATE,
                    kind="diff_coverage",
                    attribution="patch_introduced",
                    location=f"{change.path}:{missing[0]}",
                    rule=DIFF_COVERAGE_RULE,
                    summary=summary,
                    file_path=change.path,
                    line_no=missing[0],
                )
            )
        else:
            gaps.append(summary)
    return DiffCoverageVerdict(findings, unmeasured, gaps, covered_total, executable_total)


def _test_failure_outcome(check_id: str, result: TestRunOutcome) -> CheckOutcome:
    findings = list(result.findings) or [
        Finding(
            gate=GATE,
            kind="test_failure",
            attribution="patch_introduced",
            location="",
            rule="test_failure",
            summary=result.summary or f"{result.failed_tests} test(s) failed",
        )
    ]
    return CheckOutcome(
        check_id=check_id,
        gate=GATE,
        status=CHECK_FAIL,
        elapsed_ms=result.elapsed_ms,
        tool_elapsed_ms=result.elapsed_ms,
        reason=result.summary[:160],
        findings=findings,
    )


def _finish_base_probe(
    adapter: LanguageAdapter,
    contract: Contract,
    snapshot: Snapshot,
    env: Mapping[str, str] | None,
    gaps: list[str],
) -> CheckOutcome | None:
    runner = adapter.test_runner
    mode = contract.gate1.new_test_base_probe
    if runner is None or mode == "off":
        return None
    if not added_test_paths(adapter, snapshot, contract):
        return None
    probed = runner.run_base_probe(snapshot, contract, env=env)
    if probed is None:
        return None
    strict = mode == "strict"
    if not strict and probed.status != CHECK_PASS:
        gaps.append(probed.reason or f"{probed.check_id}: {probed.status}")
    return replace(
        probed,
        check_id=namespaced_check_id(adapter.language_id, "base_probe"),
        gate=GATE,
        decisive=strict,
    )


def execute_generic_gate1(
    adapter: LanguageAdapter,
    snapshot: Snapshot,
    contract: Contract,
    run_id: str,
    *,
    env: Mapping[str, str] | None = None,
) -> Gate1Run:
    check_id = namespaced_check_id(adapter.language_id, "gate1")
    if not owned_changes(adapter, snapshot):
        return Gate1Run(
            [CheckOutcome(check_id=check_id, gate=GATE, status=CHECK_NA, reason="no changes")]
        )

    probe = adapter.probe_toolchain(snapshot, contract, env)
    if not probe.ok:
        return Gate1Run([probe_failure_outcome(check_id, GATE, probe)])

    runner = adapter.test_runner
    if runner is None:
        return Gate1Run(
            [fail_closed_outcome(check_id, GATE, "no_test_runner", "no test runner is available")]
        )
    runner_probe = runner.probe_toolchain(snapshot.repo_root, contract, env)
    if not runner_probe.ok:
        return Gate1Run([probe_failure_outcome(check_id, GATE, runner_probe)])

    t0 = time.monotonic()
    targets = runner.discover_tests(snapshot, contract)
    if not targets:
        return Gate1Run(
            [fail_closed_outcome(check_id, GATE, "no_tests", "no tests were discovered")]
        )
    result = runner.run_tests_with_coverage(snapshot, contract, targets, env=env)
    run = _judge_test_run(adapter, snapshot, contract, env, check_id, probe.version, t0, result)
    return _with_runner_output(run, check_id, result.raw_output)


def _with_runner_output(run: Gate1Run, check_id: str, raw_output: str) -> Gate1Run:
    """Give the test run's outcome the runner's output, however the run was judged."""
    outcomes = [
        replace(outcome, raw_output=raw_output) if outcome.check_id == check_id else outcome
        for outcome in run.outcomes
    ]
    return replace(run, outcomes=outcomes)


def _judge_test_run(
    adapter: LanguageAdapter,
    snapshot: Snapshot,
    contract: Contract,
    env: Mapping[str, str] | None,
    check_id: str,
    tool_version: str,
    t0: float,
    result: TestRunOutcome,
) -> Gate1Run:
    gaps = list(result.gaps)
    if result.inconclusive:
        return Gate1Run(
            [fail_closed_outcome(check_id, GATE, "runner_error", result.summary)], None, gaps
        )
    if not result.passed or result.failed_tests > 0:
        return Gate1Run([_test_failure_outcome(check_id, result)], result.coverage, gaps)

    verdict = evaluate_diff_coverage(
        contract, production_changes(adapter, snapshot, contract), result.coverage
    )
    gaps.extend(verdict.gaps)
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if verdict.findings:
        outcome = CheckOutcome(
            check_id=check_id,
            gate=GATE,
            status=CHECK_FAIL,
            elapsed_ms=elapsed_ms,
            tool_elapsed_ms=result.elapsed_ms,
            tool_version=tool_version,
            reason=f"diff coverage below tier threshold in {len(verdict.findings)} file(s)",
            findings=verdict.findings,
        )
        return Gate1Run([outcome], result.coverage, gaps)
    if verdict.unmeasured:
        summary = (
            f"{result.total_tests} test(s) passed, but changed files have no coverage data. "
            "Add tests that load them, or list files tests cannot reach (such as an entrypoint) "
            f"under [risk_tiers] low: {', '.join(verdict.unmeasured)}"
        )
        return Gate1Run(
            [fail_closed_outcome(check_id, GATE, NO_COVERAGE_RULE, summary, elapsed_ms=elapsed_ms)],
            result.coverage,
            gaps,
        )

    pct = verdict.pct
    coverage_note = f", diff coverage {pct}%" if pct is not None else ""
    outcomes = [
        CheckOutcome(
            check_id=check_id,
            gate=GATE,
            status=CHECK_PASS,
            elapsed_ms=elapsed_ms,
            tool_elapsed_ms=result.elapsed_ms,
            tool_version=tool_version,
            reason=f"{result.total_tests} test(s) passed{coverage_note}",
        )
    ]
    base_probe = _finish_base_probe(adapter, contract, snapshot, env, gaps)
    if base_probe is not None:
        outcomes.append(base_probe)
    return Gate1Run(outcomes, result.coverage, gaps)


def run_generic_gate1(
    adapter: LanguageAdapter,
    snapshot: Snapshot,
    contract: Contract,
    run_id: str,
    *,
    env: Mapping[str, str] | None = None,
) -> list[CheckOutcome]:
    return execute_generic_gate1(adapter, snapshot, contract, run_id, env=env).outcomes
