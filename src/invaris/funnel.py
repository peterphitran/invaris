"""Fail-fast verification funnel orchestrator (Gate 0 static/tamper -> Gate 1 -> Gate 2)."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

from invaris.adapters.base import (
    CommandResult,
    get_tool_version,
    inconclusive_outcome,
    resolve_command,
)
from invaris.adapters.pytest_cov import Gate1Result, run_gate1
from invaris.adapters.ruff import run_ruff_format, run_ruff_lint
from invaris.adapters.tach import run_tach
from invaris.adapters.typecheck import run_typecheck
from invaris.contract import CONTRACT_REL_PATH, Contract, ContractError, load_contract
from invaris.evidence_db import EvidenceDB
from invaris.integrity import INTEGRITY_CHECK_ID, INTEGRITY_VERSION, check_integrity
from invaris.mutator import Gate2Result, run_gate2
from invaris.snapshot import (
    Snapshot,
    SnapshotError,
    capture_snapshot,
    compute_closure_hash,
    python_and_config_files,
    sha256_file,
)
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_PASS,
    INCONCLUSIVE,
    PASS,
    CheckOutcome,
    Finding,
    aggregate_verdict,
)

MAX_INLINE_FINDINGS = 5


def _new_run_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    return f"run_{stamp}_{secrets.token_hex(2)}"


def _estimate_tokens(payload: dict) -> int:
    text = json.dumps(payload, separators=(",", ":"))
    return max(1, (len(text) + 3) // 4)


def _binary_exists(cmd: Sequence[str], env: Mapping[str, str] | None = None) -> bool:
    resolved = resolve_command(cmd, env=env)
    if not resolved:
        return False
    exe = resolved[0]
    if os.path.sep in exe or (os.path.altsep and os.path.altsep in exe):
        return Path(exe).is_file() and os.access(exe, os.X_OK)
    search_path = env.get("PATH") if env is not None and "PATH" in env else os.environ.get("PATH")
    return shutil.which(exe, path=search_path) is not None


def _integrity_closure_hash(
    snapshot: Snapshot,
    contract: Contract,
    allow_protected_edits: bool,
) -> str:
    contract_sha = (
        sha256_file(contract.source_path) if contract.source_path is not None else "in-memory"
    )
    tokens = [
        INTEGRITY_CHECK_ID,
        INTEGRITY_VERSION,
        f"base:{snapshot.base_sha}",
        f"contract:{contract_sha or 'MISSING'}",
        f"allow_protected:{allow_protected_edits}",
    ]
    for ch in snapshot.changes:
        tokens.append(f"chg:{ch.status}:{ch.path}:{ch.base_sha256}:{ch.working_sha256}")
    return compute_closure_hash(snapshot.repo_root, (), extra_tokens=tokens)


def _outcome_from_cache(
    check_id: str,
    gate: int,
    cached_row: dict,
    tool_version: str,
    repo_root: Path,
) -> CheckOutcome:
    summary = cached_row["summary"]
    findings = [Finding.from_cache_dict(d) for d in summary.get("findings", [])]
    art_rel = str(cached_row.get("artifact_path") or "")
    raw_bytes = int(summary.get("raw_bytes", 0))
    if not raw_bytes and art_rel:
        art_file = repo_root / art_rel
        if art_file.is_file():
            raw_bytes = art_file.stat().st_size
    return CheckOutcome(
        check_id=check_id,
        gate=gate,
        status=cached_row["status"],
        decisive=True,
        cached=True,
        elapsed_ms=0,
        tool_version=tool_version,
        reason=str(summary.get("reason", "cached")),
        findings=findings,
        raw_bytes=raw_bytes,
        artifact_path=art_rel,
    )


def _gate0_summary_line(outcomes: Sequence[CheckOutcome], gate_verdict: str, sec: float) -> str:
    cached = sum(1 for o in outcomes if o.cached)
    ran = len(outcomes) - cached
    return f"{gate_verdict} (cached: {cached}, ran: {ran}, {sec:.2f}s)"


def _error_verdict(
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
    art_rel, raw_bytes = ("", len(summary.encode("utf-8", "replace")))
    if db is not None:
        art_rel, raw_bytes = db.write_artifact(run_id, "error.log", summary + "\n")
    telemetry: dict[str, int] = {
        "raw_output_bytes_suppressed": raw_bytes,
        "returned_tokens_est": 0,
        "cache_hits": 0,
        "tests_skipped_by_impact_or_cache": 0,
        "elapsed_ms": elapsed_ms,
    }
    payload: dict[str, object] = {
        "run_id": run_id,
        "candidate_hash": candidate_hash,
        "base_sha": base_sha,
        "verdict": INCONCLUSIVE,
        "stopped_at_gate": 0,
        "gates": {"gate0_static_integrity": f"INCONCLUSIVE ({rule})"},
        "findings": [finding.to_compact_dict()],
        "gaps": [],
        "pre_existing_failures": [],
        "telemetry": telemetry,
    }
    toks = _estimate_tokens(payload)
    telemetry["returned_tokens_est"] = toks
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
            returned_tokens_est=toks,
            cache_hits=0,
        )
        db.record_findings(run_id, [(finding, art_rel)])
    return payload


def verify_patch(
    repo_root: Path,
    *,
    base_ref: str = "HEAD",
    max_gate: int = 2,
    target_paths: Sequence[str] | None = None,
    allow_protected_edits: bool = False,
    all_gates: bool = False,
    no_cache: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict:
    """Run the fail-fast verification funnel and return a compact structured verdict dict."""
    t_start = time.monotonic()
    root = repo_root.resolve()
    run_id = _new_run_id()

    try:
        contract = load_contract(root)
    except ContractError as exc:
        elapsed_ms = int((time.monotonic() - t_start) * 1000)
        invaris_exists = (root / ".invaris").is_dir()
        if invaris_exists:
            with EvidenceDB(root) as db:
                return _error_verdict(
                    run_id=run_id,
                    base_sha="",
                    candidate_hash="",
                    rule="contract_error",
                    summary=str(exc),
                    elapsed_ms=elapsed_ms,
                    db=db,
                )
        return _error_verdict(
            run_id=run_id,
            base_sha="",
            candidate_hash="",
            rule="contract_error",
            summary=str(exc),
            elapsed_ms=elapsed_ms,
        )

    try:
        snapshot = capture_snapshot(root, base_ref=base_ref)
    except SnapshotError as exc:
        elapsed_ms = int((time.monotonic() - t_start) * 1000)
        with EvidenceDB(root) as db:
            return _error_verdict(
                run_id=run_id,
                base_sha="",
                candidate_hash="",
                rule="snapshot_error",
                summary=str(exc),
                elapsed_ms=elapsed_ms,
                db=db,
            )

    outcomes: list[CheckOutcome] = []
    gaps: list[str] = []
    raw_bytes_suppressed = snapshot.diff_bytes
    t_gate0 = time.monotonic()
    gate0_deadline = t_gate0 + contract.budgets.gate0_timeout_s

    with EvidenceDB(root) as db:
        # --- Gate 0a: AST test-integrity & protected-path anti-tamper check ---
        integ_hash = _integrity_closure_hash(snapshot, contract, allow_protected_edits)
        cached = (
            None if no_cache else db.lookup_cache(INTEGRITY_CHECK_ID, integ_hash, INTEGRITY_VERSION)
        )
        if cached is not None:
            integ_outcome = _outcome_from_cache(
                INTEGRITY_CHECK_ID, 0, cached, INTEGRITY_VERSION, root
            )
            raw_bytes_suppressed += integ_outcome.raw_bytes
        else:
            integ_outcome = check_integrity(
                snapshot, contract, allow_protected_edits=allow_protected_edits
            )
            art_rel, art_bytes = db.write_artifact(
                run_id, f"{INTEGRITY_CHECK_ID}.json", integ_outcome.raw_output + "\n"
            )
            integ_outcome.artifact_path = art_rel
            integ_outcome.raw_bytes = art_bytes
            raw_bytes_suppressed += art_bytes
            db.store_cache(
                INTEGRITY_CHECK_ID,
                integ_hash,
                INTEGRITY_VERSION,
                integ_outcome.status,
                {
                    "reason": integ_outcome.reason,
                    "raw_bytes": art_bytes,
                    "findings": [f.to_cache_dict() for f in integ_outcome.findings],
                },
                art_rel,
            )
        outcomes.append(integ_outcome)

        # Fail fast on integrity tampering unless --all-gates is explicitly requested.
        halt_gate0 = integ_outcome.status == CHECK_FAIL and not all_gates

        # --- Gate 0b: Static adapters (format, lint, typecheck, architecture) ---
        static_specs: list[
            tuple[
                str,
                tuple[str, ...] | None,
                Callable[..., CheckOutcome],
                tuple[str, ...],
            ]
        ] = [
            (
                "gate0.format",
                contract.tools.format,
                run_ruff_format,
                ("pyproject.toml", "ruff.toml", ".ruff.toml", ".invaris/contract.toml"),
            ),
            (
                "gate0.lint",
                contract.tools.lint,
                run_ruff_lint,
                ("pyproject.toml", "ruff.toml", ".ruff.toml", ".invaris/contract.toml"),
            ),
            (
                "gate0.typecheck",
                contract.tools.typecheck,
                run_typecheck,
                (
                    "pyproject.toml",
                    "pyrightconfig.json",
                    "mypy.ini",
                    ".mypy.ini",
                    "setup.cfg",
                    ".invaris/contract.toml",
                ),
            ),
            (
                "gate0.architecture",
                contract.tools.architecture,
                run_tach,
                ("tach.toml", "pyproject.toml", ".invaris/contract.toml"),
            ),
        ]

        if not halt_gate0:
            for check_id, cmd, adapter_fn, cfg_names in static_specs:
                if cmd is None:
                    continue
                bin_ok = _binary_exists(cmd, env=env)
                tool_ver = get_tool_version(cmd, root, env=env) if bin_ok else "missing"
                closure_files = python_and_config_files(root, cfg_names)
                closure_h = compute_closure_hash(root, closure_files, extra_tokens=[check_id, *cmd])
                cached = (
                    None
                    if (no_cache or not bin_ok)
                    else db.lookup_cache(check_id, closure_h, tool_ver)
                )
                if cached is not None:
                    out = _outcome_from_cache(check_id, 0, cached, tool_ver, root)
                    raw_bytes_suppressed += out.raw_bytes
                    outcomes.append(out)
                    continue

                remaining = gate0_deadline - time.monotonic()
                if remaining <= 0.0:
                    empty_res = CommandResult(
                        command=list(cmd),
                        returncode=None,
                        stdout="",
                        stderr="",
                        elapsed_ms=0,
                        timed_out=True,
                        error=f"gate0 budget ({contract.budgets.gate0_timeout_s}s) exhausted",
                    )
                    out = inconclusive_outcome(
                        check_id,
                        0,
                        "timeout",
                        empty_res.error,
                        empty_res,
                        tool_version=tool_ver,
                    )
                else:
                    out = adapter_fn(cmd, root, remaining, env=env)

                art_text = (
                    out.raw_output
                    if out.raw_output
                    else f"[{check_id}] {out.status}: {out.reason}\n"
                )
                art_rel, art_bytes = db.write_artifact(run_id, f"{check_id}.log", art_text)
                out.artifact_path = art_rel
                out.raw_bytes = art_bytes
                raw_bytes_suppressed += art_bytes

                if out.status in (CHECK_PASS, CHECK_FAIL):
                    db.store_cache(
                        check_id,
                        closure_h,
                        out.tool_version or tool_ver,
                        out.status,
                        {
                            "reason": out.reason,
                            "raw_bytes": art_bytes,
                            "findings": [f.to_cache_dict() for f in out.findings],
                        },
                        art_rel,
                    )
                outcomes.append(out)

        gate0_sec = time.monotonic() - t_gate0
        gate0_verdict, _g0_reason = aggregate_verdict(outcomes)
        gate0_cache_hits = sum(1 for o in outcomes if o.cached)

        gates: dict[str, str] = {
            "gate0_static_integrity": _gate0_summary_line(outcomes, gate0_verdict, gate0_sec),
        }
        stopped_at_gate = 0
        all_outcomes: list[CheckOutcome] = list(outcomes)
        pre_existing_objs: list[Finding] = []
        g1_result: Gate1Result | None = None

        # --- Gate 1: Impact-selected pytest, diff branch coverage, dedup, HEAD attribution ---
        g1_verdict = PASS
        should_run_gate1 = max_gate >= 1 and (gate0_verdict == PASS or all_gates)
        if should_run_gate1:
            stopped_at_gate = 1
            g1_result = run_gate1(
                snapshot,
                contract,
                db,
                run_id,
                no_cache=no_cache,
                env=env,
            )
            g1_verdict, _g1_reason = aggregate_verdict(g1_result.outcomes)
            gates["gate1_behavior_coverage"] = g1_result.summary_line(g1_verdict)
            all_outcomes.extend(g1_result.outcomes)
            pre_existing_objs.extend(g1_result.pre_existing_findings)
            gaps.extend(g1_result.gaps)
            raw_bytes_suppressed += g1_result.raw_bytes_suppressed

        # --- Gate 2: Diff-scoped AST mutation on eligible high/medium changed hunks ---
        g2_result: Gate2Result | None = None
        should_run_gate2 = max_gate >= 2 and (
            (gate0_verdict == PASS and g1_verdict == PASS) or all_gates
        )
        if should_run_gate2:
            g2_result = run_gate2(
                snapshot,
                contract,
                db,
                run_id,
                target_paths=target_paths,
                no_cache=no_cache,
                env=env,
            )
            if g2_result.skipped:
                gates["gate2_diff_mutation"] = g2_result.summary_line(PASS)
            else:
                stopped_at_gate = 2
                g2_verdict, _g2_reason = aggregate_verdict(g2_result.outcomes)
                gates["gate2_diff_mutation"] = g2_result.summary_line(g2_verdict)
                all_outcomes.extend(g2_result.outcomes)
                gaps.extend(g2_result.gaps)
                raw_bytes_suppressed += g2_result.raw_bytes_suppressed

        verdict, _reason = aggregate_verdict(all_outcomes)

        # Assign sequential finding IDs and reproducer commands; persist all to SQLite.
        all_findings: list[tuple[Finding, str]] = []
        idx = 1
        for o in all_outcomes:
            for f in o.findings:
                f.id = f"f_{idx:02d}"
                f.reproducer = f"invaris repro {run_id} {f.id}"
                all_findings.append((f, o.artifact_path))
                idx += 1

        pre_existing_records: list[tuple[Finding, str]] = []
        pe_art = g1_result.findings_details_path if g1_result is not None else ""
        for pe_idx, pf in enumerate(pre_existing_objs, start=1):
            pf.id = f"pe_{pe_idx:02d}"
            pf.reproducer = f"invaris repro {run_id} {pf.id}"
            pre_existing_records.append((pf, pe_art))

        inline_findings = [f.to_compact_dict() for f, _ in all_findings[:MAX_INLINE_FINDINGS]]
        if len(all_findings) > MAX_INLINE_FINDINGS:
            omitted = len(all_findings) - MAX_INLINE_FINDINGS
            gaps.append(
                f"{omitted} additional finding(s) persisted in .invaris/evidence.db "
                f"(run_id={run_id})."
            )
        inline_pre_existing = [
            f.to_compact_dict() for f, _ in pre_existing_records[:MAX_INLINE_FINDINGS]
        ]

        cache_hits = (
            gate0_cache_hits
            + (g1_result.cache_hits if g1_result is not None else 0)
            + (g2_result.cache_hits if g2_result is not None else 0)
        )
        tests_skipped = g1_result.tests_skipped_by_impact_or_cache if g1_result is not None else 0
        elapsed_ms = int((time.monotonic() - t_start) * 1000)

        telemetry: dict[str, int] = {
            "raw_output_bytes_suppressed": raw_bytes_suppressed,
            "returned_tokens_est": 0,
            "cache_hits": cache_hits,
            "tests_skipped_by_impact_or_cache": tests_skipped,
            "elapsed_ms": elapsed_ms,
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
        toks = _estimate_tokens(payload)
        telemetry["returned_tokens_est"] = toks

        db.write_artifact(run_id, "verdict.json", json.dumps(payload, indent=2) + "\n")
        db.record_run(
            run_id=run_id,
            base_sha=snapshot.base_sha,
            candidate_hash=snapshot.candidate_hash,
            verdict=verdict,
            stopped_at_gate=stopped_at_gate,
            elapsed_ms=elapsed_ms,
            raw_bytes_suppressed=raw_bytes_suppressed,
            returned_tokens_est=toks,
            cache_hits=cache_hits,
            tests_skipped=tests_skipped,
        )
        db.record_findings(run_id, [*all_findings, *pre_existing_records])

        return payload
