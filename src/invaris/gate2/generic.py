"""Language-neutral Gate 2 driver: ranking, budget, isolated mutant execution, survivors."""

from __future__ import annotations

import queue
import shutil
import tempfile
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from invaris.contract import Contract
from invaris.gate2.planning import copy_repo_to_mirror
from invaris.languages.ids import namespaced_check_id
from invaris.languages.protocol import (
    CoverageReport,
    GenericMutant,
    LanguageAdapter,
    MirrorPreparer,
    MutantOutcome,
    MutationBackend,
)
from invaris.languages.selection import production_changes
from invaris.languages.toolchain import fail_closed_outcome
from invaris.primitives import Deadline
from invaris.snapshot import FileChange, Snapshot, changed_line_numbers
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_INCONCLUSIVE,
    CHECK_NA,
    CHECK_PASS,
    CheckOutcome,
    Finding,
)

GATE = 2
SNIPPET_LIMIT = 60


@dataclass(frozen=True)
class RankedMutant:
    mutant: GenericMutant
    blocking: bool


def eligible_changes(
    adapter: LanguageAdapter, snapshot: Snapshot, contract: Contract
) -> list[tuple[FileChange, bool]]:
    eligible: list[tuple[FileChange, bool]] = []
    for change in production_changes(adapter, snapshot, contract):
        tier = contract.risk_tier_for(change.path)
        if tier == "high":
            eligible.append((change, True))
        elif tier == "medium" and contract.gate2.mutate_medium:
            eligible.append((change, contract.gate2.strict_medium_mutation))
    return eligible


def rank_mutants(candidates: Sequence[RankedMutant], limit: int) -> list[RankedMutant]:
    ordered = sorted(
        candidates,
        key=lambda c: (
            not c.blocking,
            -c.mutant.risk_score,
            c.mutant.rel_path,
            c.mutant.line,
            c.mutant.col_offset,
            c.mutant.operator,
            c.mutant.mutant_id,
        ),
    )
    return ordered[:limit]


def _snippet(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= SNIPPET_LIMIT else flat[: SNIPPET_LIMIT - 3] + "..."


def survivor_finding(mutant: GenericMutant) -> Finding:
    return Finding(
        gate=GATE,
        kind="surviving_mutant",
        attribution="patch_introduced",
        location=f"{mutant.rel_path}:{mutant.line}",
        rule=mutant.operator,
        summary=(
            f"Surviving {mutant.operator} mutant at `{mutant.rel_path}:{mutant.line}`: "
            f"`{_snippet(mutant.original)}` replaced by `{_snippet(mutant.mutated)}` "
            "and no test failed."
        ),
        file_path=mutant.rel_path,
        line_no=mutant.line,
    )


def _run_in_mirror(
    backend: MutationBackend,
    mirrors: queue.Queue[Path],
    deadline: Deadline,
    mutant: GenericMutant,
    targets: list[str],
    contract: Contract,
    env: Mapping[str, str] | None,
) -> MutantOutcome:
    if deadline.expired():
        return MutantOutcome(mutant, "unevaluated", None, 0, "gate 2 budget exhausted")
    mirror = mirrors.get()
    target = mirror / mutant.rel_path
    t0 = time.monotonic()
    try:
        original = target.read_bytes()
        try:
            target.write_text(mutant.mutated_source, encoding="utf-8")
            return backend.run_mutant(mirror, mutant, targets, contract, env=env)
        finally:
            target.write_bytes(original)
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return MutantOutcome(mutant, "error", None, elapsed_ms, f"{type(exc).__name__}: {exc}")
    finally:
        mirrors.put(mirror)


def execute_mutants(
    backend: MutationBackend,
    root: Path,
    jobs: Sequence[tuple[GenericMutant, list[str]]],
    contract: Contract,
    deadline: Deadline,
    env: Mapping[str, str] | None,
) -> list[MutantOutcome]:
    if not jobs:
        return []
    workers = max(1, min(contract.gate2.max_workers, len(jobs)))
    scratch = Path(tempfile.mkdtemp(prefix="invaris-gate2-"))
    try:
        mirrors: queue.Queue[Path] = queue.Queue()
        for index in range(workers):
            mirror = scratch / f"mirror{index}"
            copy_repo_to_mirror(root, mirror)
            if isinstance(backend, MirrorPreparer):
                backend.prepare_mirror(root, mirror)
            mirrors.put(mirror)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(_run_in_mirror, backend, mirrors, deadline, m, t, contract, env)
                for m, t in jobs
            ]
            return [f.result() for f in futures]
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _targets_for(
    adapter: LanguageAdapter,
    snapshot: Snapshot,
    contract: Contract,
    coverage: CoverageReport,
    rel_path: str,
) -> list[str]:
    impacted = coverage.test_impact.get(rel_path)
    if impacted:
        return sorted(impacted)
    runner = adapter.test_runner
    return runner.discover_tests(snapshot, contract) if runner is not None else []


def run_generic_gate2(
    adapter: LanguageAdapter,
    snapshot: Snapshot,
    contract: Contract,
    coverage: CoverageReport | None,
    run_id: str,
    *,
    env: Mapping[str, str] | None = None,
) -> CheckOutcome:
    check_id = namespaced_check_id(adapter.language_id, "gate2")
    eligible = eligible_changes(adapter, snapshot, contract)
    if not eligible:
        return CheckOutcome(
            check_id=check_id, gate=GATE, status=CHECK_NA, reason="no eligible changes"
        )
    backend = adapter.mutation_backend
    if backend is None:
        return fail_closed_outcome(
            check_id, GATE, "no_mutation_backend", "no mutation backend for high-risk changes"
        )
    if coverage is None:
        return fail_closed_outcome(
            check_id, GATE, "no_coverage_data", "coverage data is required to select mutants"
        )

    t0 = time.monotonic()
    candidates: list[RankedMutant] = []
    for change, blocking in eligible:
        covered = coverage.covered_lines.get(change.path, set())
        target_lines = changed_line_numbers(change) & covered
        if not target_lines or change.working_content is None:
            continue
        for mutant in backend.generate_mutants(change.path, change.working_content, target_lines):
            candidates.append(RankedMutant(mutant, blocking))
    selected = rank_mutants(candidates, contract.budgets.max_mutants_per_run)
    if not selected:
        return CheckOutcome(
            check_id=check_id,
            gate=GATE,
            status=CHECK_PASS,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            reason="no mutants generated for covered changed lines",
        )

    deadline = Deadline.start(contract.budgets.gate2_timeout_s)
    jobs = [
        (r.mutant, _targets_for(adapter, snapshot, contract, coverage, r.mutant.rel_path))
        for r in selected
    ]
    outcomes = execute_mutants(backend, snapshot.repo_root, jobs, contract, deadline, env)
    blocking_by_id = {r.mutant.mutant_id: r.blocking for r in selected}
    survivors = [o for o in outcomes if o.status == "survived"]
    blocking_survivors = [o for o in survivors if blocking_by_id[o.mutant.mutant_id]]
    unrun = [o for o in outcomes if o.status in ("error", "unevaluated")]
    blocking_unrun = [o for o in unrun if blocking_by_id[o.mutant.mutant_id]]
    # A mutant that makes the tests hang was detected, as in the Python engine.
    killed = sum(1 for o in outcomes if o.status in ("killed", "timeout"))
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    findings = [survivor_finding(o.mutant) for o in survivors]
    tally = f"{killed} killed, {len(survivors)} survived, {len(unrun)} unresolved"

    if blocking_survivors:
        return CheckOutcome(
            check_id=check_id,
            gate=GATE,
            status=CHECK_FAIL,
            elapsed_ms=elapsed_ms,
            tool_elapsed_ms=elapsed_ms,
            reason=tally,
            findings=findings,
        )
    if blocking_unrun:
        errored = [o for o in blocking_unrun if o.status == "error"]
        first = (errored or blocking_unrun)[0]
        rule = "mutation_runner_error" if errored else "mutation_budget_exhausted"
        outcome = fail_closed_outcome(check_id, GATE, rule, f"{tally}: {first.detail}")
        outcome.findings.extend(findings)
        outcome.elapsed_ms = elapsed_ms
        return outcome
    if unrun and not any(blocking_by_id.values()):
        return CheckOutcome(
            check_id=check_id,
            gate=GATE,
            status=CHECK_INCONCLUSIVE,
            decisive=False,
            elapsed_ms=elapsed_ms,
            tool_elapsed_ms=elapsed_ms,
            reason=f"advisory mutation incomplete ({tally}): {unrun[0].detail}"[:160],
            findings=findings,
        )
    return CheckOutcome(
        check_id=check_id,
        gate=GATE,
        status=CHECK_PASS,
        elapsed_ms=elapsed_ms,
        tool_elapsed_ms=elapsed_ms,
        reason=tally,
        findings=findings,
    )
