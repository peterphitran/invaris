"""Verdict payload assembly, inline finding selection, phase resolution, and run persistence."""

from __future__ import annotations

import json
import secrets
from collections.abc import Sequence
from datetime import UTC, datetime

from invaris.contract import CONTRACT_REL_PATH
from invaris.evidence.store import EvidenceDB
from invaris.gate1.selection import Gate1Result
from invaris.gate2.planning import Gate2Result
from invaris.gate3 import Gate3Result
from invaris.snapshot import Snapshot
from invaris.verdict import (
    FAIL,
    INCONCLUSIVE,
    PASS,
    CheckOutcome,
    Finding,
    aggregate_verdict,
    estimate_tokens,
)

MAX_INLINE_FINDINGS = 5
MAX_INLINE_SURVIVING_MUTANTS = 25
PHASE_TO_MAX_GATE: dict[str, int] = {
    "iterate": 1,
    "final": 2,
    "spec": 3,
}
VALID_MAX_GATES: tuple[int, ...] = (0, 1, 2, 3)
VALID_PHASES: tuple[str, ...] = tuple(PHASE_TO_MAX_GATE)


def resolve_max_gate(max_gate: int | None = None, phase: str | None = None) -> int:
    """Resolve effective `max_gate` from optional `max_gate` and two-phase `phase`."""
    phase_gate: int | None = None
    if phase is not None:
        if not isinstance(phase, str) or phase not in PHASE_TO_MAX_GATE:
            raise ValueError(f"`phase` must be one of {VALID_PHASES}")
        phase_gate = PHASE_TO_MAX_GATE[phase]

    if max_gate is not None:
        if (
            isinstance(max_gate, bool)
            or not isinstance(max_gate, int)
            or max_gate not in VALID_MAX_GATES
        ):
            raise ValueError("`max_gate` must be 0, 1, 2, or 3")
        if phase_gate is not None and phase_gate != max_gate:
            raise ValueError(
                f"conflicting `phase={phase!r}` (max_gate={phase_gate}) and `max_gate={max_gate}`"
            )
        return max_gate

    if phase_gate is not None:
        return phase_gate
    return 2


def select_inline_findings(
    all_findings: Sequence[tuple[Finding, str]],
) -> list[tuple[Finding, str]]:
    """Select compact inline findings, keeping a higher cap for Gate 2 surviving mutants.

    Prioritizes distinct `(file_path, line_no)` sites when surviving mutants exceed
    `MAX_INLINE_SURVIVING_MUTANTS` so agents can batch test fixes across all uncovered sites.
    """
    non_mutants: list[tuple[int, tuple[Finding, str]]] = []
    mutants: list[tuple[int, tuple[Finding, str]]] = []
    for idx, pair in enumerate(all_findings):
        if pair[0].kind == "surviving_mutant":
            mutants.append((idx, pair))
        else:
            non_mutants.append((idx, pair))

    chosen: list[tuple[int, tuple[Finding, str]]] = list(non_mutants[:MAX_INLINE_FINDINGS])
    if len(mutants) <= MAX_INLINE_SURVIVING_MUTANTS:
        chosen.extend(mutants)
    else:
        seen_sites: set[tuple[str, int | None]] = set()
        first_pass: list[tuple[int, tuple[Finding, str]]] = []
        overflow: list[tuple[int, tuple[Finding, str]]] = []
        for item in mutants:
            f = item[1][0]
            site = (f.file_path, f.line_no)
            if site not in seen_sites and len(first_pass) < MAX_INLINE_SURVIVING_MUTANTS:
                seen_sites.add(site)
                first_pass.append(item)
            else:
                overflow.append(item)
        rem = MAX_INLINE_SURVIVING_MUTANTS - len(first_pass)
        chosen.extend(first_pass)
        if rem > 0:
            chosen.extend(overflow[:rem])

    chosen.sort(key=lambda item: item[0])
    return [pair for _idx, pair in chosen]


def new_run_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    return f"run_{stamp}_{secrets.token_hex(2)}"


def estimate_payload_tokens(payload: dict) -> int:
    text = json.dumps(payload, separators=(",", ":"))
    return estimate_tokens(text)


def build_error_verdict(
    *,
    run_id: str,
    base_sha: str,
    candidate_hash: str,
    rule: str,
    summary: str,
    elapsed_ms: int,
    db: EvidenceDB | None = None,
) -> dict:
    finding = Finding(
        id="f_01",
        gate=0,
        kind="tool_error",
        attribution="environment",
        location=str(CONTRACT_REL_PATH) if rule == "contract_error" else "",
        rule=rule,
        summary=summary[:240],
        reproducer=f"invaris repro {run_id} f_01",
    )
    art_text = summary + "\n"
    art_rel, raw_bytes = ("", len(art_text.encode("utf-8", "replace")))
    raw_tokens = estimate_tokens(art_text)
    if db is not None:
        art_rel, raw_bytes = db.write_artifact(run_id, "error.log", art_text)
    telemetry: dict[str, int | float] = {
        "raw_output_bytes_suppressed": raw_bytes,
        "raw_output_tokens_est": raw_tokens,
        "returned_tokens_est": 0,
        "token_compression_ratio": 0.0,
        "cache_hits": 0,
        "tests_skipped_by_impact_or_cache": 0,
        "mutants_cached": 0,
        "elapsed_ms": elapsed_ms,
        "tool_elapsed_ms": 0,
        "invaris_overhead_ms": elapsed_ms,
    }
    payload: dict[str, object] = {
        "run_id": run_id,
        "candidate_hash": candidate_hash,
        "base_sha": base_sha[:12],
        "verdict": INCONCLUSIVE,
        "stopped_at_gate": 0,
        "gates": {"gate0_static_integrity": f"INCONCLUSIVE ({rule})"},
        "findings": [finding.to_compact_dict()],
        "gaps": [],
        "pre_existing_failures": [],
        "telemetry": telemetry,
    }
    toks = estimate_payload_tokens(payload)
    telemetry["returned_tokens_est"] = toks
    telemetry["token_compression_ratio"] = round(raw_tokens / toks, 2) if toks else 0.0
    if db is not None:
        db.write_artifact(run_id, "verdict.json", json.dumps(payload, indent=2) + "\n")
        db.record_run(
            run_id=run_id,
            base_sha=base_sha,
            candidate_hash=candidate_hash,
            verdict=INCONCLUSIVE,
            stopped_at_gate=0,
            elapsed_ms=elapsed_ms,
            raw_bytes_suppressed=raw_bytes,
            raw_output_tokens_est=raw_tokens,
            returned_tokens_est=toks,
            cache_hits=0,
            tool_elapsed_ms=0,
            invaris_overhead_ms=elapsed_ms,
        )
        db.record_findings(run_id, [(finding, art_rel)])
    return payload


def assemble_and_persist_verdict(
    *,
    db: EvidenceDB,
    run_id: str,
    snapshot: Snapshot,
    effective_max_gate: int,
    stopped_at_gate: int,
    gates: dict[str, str],
    gate0_outcomes: Sequence[CheckOutcome],
    all_outcomes: Sequence[CheckOutcome],
    gate0_pre_existing: Sequence[tuple[Finding, str]],
    pre_existing_objs: Sequence[Finding],
    gaps: list[str],
    g1_result: Gate1Result | None,
    g2_result: Gate2Result | None,
    g3_result: Gate3Result | None = None,
    language_outcomes: Sequence[CheckOutcome] = (),
    head_static_cache_hits: int,
    raw_bytes_suppressed: int,
    raw_tokens_suppressed: int,
    elapsed_ms: int,
) -> dict:
    """Assign finding IDs, select inline findings, compute telemetry, and persist run record."""
    verdict, _reason = aggregate_verdict(all_outcomes)

    all_findings: list[tuple[Finding, str]] = []
    idx = 1
    for o in all_outcomes:
        for f in o.findings:
            f.id = f"f_{idx:02d}"
            if f.kind == "format" and f.minimal_cmd:
                f.reproducer = f"invaris repro {run_id} {f.id}  # {f.minimal_cmd}"
            else:
                f.reproducer = f"invaris repro {run_id} {f.id}"
            all_findings.append((f, o.artifact_path))
            idx += 1

    pre_existing_records: list[tuple[Finding, str]] = []
    pe_art = g1_result.findings_details_path if g1_result is not None else ""
    pe_idx = 1
    for pf, pf_art in gate0_pre_existing:
        pf.id = f"pe_{pe_idx:02d}"
        pf.reproducer = f"invaris repro {run_id} {pf.id}"
        pre_existing_records.append((pf, pf_art))
        pe_idx += 1
    for pf in pre_existing_objs:
        pf.id = f"pe_{pe_idx:02d}"
        pf.reproducer = f"invaris repro {run_id} {pf.id}"
        pre_existing_records.append((pf, pe_art))
        pe_idx += 1

    selected_findings = select_inline_findings(all_findings)
    inline_findings = [f.to_compact_dict() for f, _ in selected_findings]
    if len(all_findings) > len(selected_findings):
        omitted = len(all_findings) - len(selected_findings)
        gaps.append(
            f"{omitted} additional finding(s) persisted in .invaris/evidence.db (run_id={run_id})."
        )
    inline_pre_existing = [
        f.to_compact_dict() for f, _ in pre_existing_records[:MAX_INLINE_FINDINGS]
    ]

    gate0_cache_hits = sum(1 for o in gate0_outcomes if o.cached)
    cache_hits = (
        gate0_cache_hits
        + head_static_cache_hits
        + (g1_result.cache_hits if g1_result is not None else 0)
        + (g2_result.cache_hits if g2_result is not None else 0)
    )
    tests_skipped = g1_result.tests_skipped_by_impact_or_cache if g1_result is not None else 0
    mutants_cached = g2_result.mutants_cached if g2_result is not None else 0
    tool_elapsed_ms = min(
        elapsed_ms,
        sum(o.tool_elapsed_ms for o in gate0_outcomes)
        + (g1_result.tool_elapsed_ms if g1_result is not None else 0)
        + (g2_result.tool_elapsed_ms if g2_result is not None else 0)
        + (g3_result.tool_elapsed_ms if g3_result is not None else 0)
        + sum(o.tool_elapsed_ms for o in language_outcomes),
    )
    invaris_overhead_ms = max(0, elapsed_ms - tool_elapsed_ms)

    telemetry: dict[str, int | float] = {
        "raw_output_bytes_suppressed": raw_bytes_suppressed,
        "raw_output_tokens_est": raw_tokens_suppressed,
        "returned_tokens_est": 0,
        "token_compression_ratio": 0.0,
        "cache_hits": cache_hits,
        "tests_skipped_by_impact_or_cache": tests_skipped,
        "mutants_cached": mutants_cached,
        "elapsed_ms": elapsed_ms,
        "tool_elapsed_ms": tool_elapsed_ms,
        "invaris_overhead_ms": invaris_overhead_ms,
    }
    payload: dict[str, object] = {
        "run_id": run_id,
        "candidate_hash": snapshot.candidate_hash,
        "base_sha": snapshot.base_sha[:12],
        "verdict": verdict,
        "stopped_at_gate": stopped_at_gate,
        "gates": gates,
        "findings": inline_findings,
        "gaps": gaps,
        "pre_existing_failures": inline_pre_existing,
        "telemetry": telemetry,
    }
    if effective_max_gate == 1 and verdict == PASS:
        payload["next_step"] = (
            "Gate 2 final mutation verification has not run yet. "
            "When code and tests are ready, run `invaris verify --phase final --json` "
            "(or `--max-gate 2`)."
        )
    elif verdict == FAIL and any(f.get("kind") == "spec_violation" for f in inline_findings):
        payload["next_step"] = (
            "Gate 3 spec case(s) failed against the pinned spec. Fix the production code to "
            "satisfy the requirement, then re-run `invaris verify --phase spec --json` "
            "(or `--max-gate 3`). Do not edit the spec."
        )
    elif verdict != PASS and any(f.get("kind") == "surviving_mutant" for f in inline_findings):
        payload["next_step"] = (
            "Address all reported surviving mutants in one batched test edit, "
            "then re-run `invaris verify --phase final --json` (or `--max-gate 2`)."
        )
    toks = estimate_payload_tokens(payload)
    telemetry["returned_tokens_est"] = toks
    telemetry["token_compression_ratio"] = (
        round(raw_tokens_suppressed / toks, 2) if toks > 0 else 0.0
    )

    db.write_artifact(run_id, "verdict.json", json.dumps(payload, indent=2) + "\n")
    db.record_run(
        run_id=run_id,
        base_sha=snapshot.base_sha,
        candidate_hash=snapshot.candidate_hash,
        verdict=verdict,
        stopped_at_gate=stopped_at_gate,
        max_gate=effective_max_gate,
        elapsed_ms=elapsed_ms,
        raw_bytes_suppressed=raw_bytes_suppressed,
        raw_output_tokens_est=raw_tokens_suppressed,
        returned_tokens_est=toks,
        cache_hits=cache_hits,
        tests_skipped=tests_skipped,
        tool_elapsed_ms=tool_elapsed_ms,
        invaris_overhead_ms=invaris_overhead_ms,
    )
    db.record_findings(run_id, [*all_findings, *pre_existing_records])
    return payload
