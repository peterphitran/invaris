"""Gate 3 orchestration: pinned spec, blind envelope, verifier, optional base probe."""

from __future__ import annotations

import json
import os
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from invaris.contract import Contract, Gate3Config, resolve_repo_python
from invaris.gate3.envelope import (
    BlindEnvelope,
    build_envelope,
    build_manifest,
    changed_production_lines,
    collect_observations,
    leak_guard,
    manifest_modules,
)
from invaris.gate3.spec import SpecContract, load_spec
from invaris.gate3.verifiers import (
    ISOLATION_NONE,
    CommandVerifier,
    DeclarativeOracleVerifier,
    Gate3Verdict,
    SpecVerifier,
    VerifierOutcome,
    aggregate_gate3,
)
from invaris.primitives import GateInconclusive
from invaris.snapshot import Snapshot
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_INCONCLUSIVE,
    CHECK_PASS,
    FAIL,
    INCONCLUSIVE,
    PASS,
    CheckOutcome,
    CheckStatus,
    Finding,
)

CHECK_ID = "gate3.spec"
MAX_SUMMARY_CHARS = 240
ARCHIVE_TIMEOUT_S = 60
STATUS_BY_VERDICT: dict[str, CheckStatus] = {
    PASS: CHECK_PASS,
    FAIL: CHECK_FAIL,
    INCONCLUSIVE: CHECK_INCONCLUSIVE,
}


@dataclass
class Gate3Result:
    outcomes: list[CheckOutcome]
    verdict: str = INCONCLUSIVE
    provider: str = ""
    isolation: str = ISOLATION_NONE
    gaps: list[str] = field(default_factory=list)
    report: dict[str, object] = field(default_factory=dict)
    elapsed_ms: int = 0
    tool_elapsed_ms: int = 0
    raw_bytes_suppressed: int = 0
    raw_tokens_est: int = 0

    def summary_line(self, gate_verdict: str) -> str:
        parts = [f"provider: {self.provider or 'none'}", f"isolation: {self.isolation}"]
        parts.append(f"{self.elapsed_ms / 1000.0:.2f}s")
        return f"{gate_verdict} ({', '.join(parts)})"

    def report_json(self) -> str:
        return json.dumps(self.report, indent=2, sort_keys=True) + "\n"


@dataclass(frozen=True)
class _Evaluation:
    verdict: Gate3Verdict
    spec: SpecContract
    candidate: VerifierOutcome
    base: VerifierOutcome | None = None


def _make_verifier(
    cfg: Gate3Config, snapshot: Snapshot, env: Mapping[str, str] | None
) -> SpecVerifier:
    if cfg.provider == "command":
        lookup = env.get("PATH") if env is not None else os.environ.get("PATH")
        return CommandVerifier(
            cfg.verifier_cmd,
            require_sandbox=cfg.require_sandbox,
            protected_roots=(snapshot.repo_root, snapshot.git_root),
            lookup_path=lookup,
        )
    return DeclarativeOracleVerifier()


def _extract_base(snapshot: Snapshot, dest: Path) -> Path:
    if not snapshot.base_sha:
        raise GateInconclusive("base_probe_unavailable", "base commit is unborn")
    archive = dest / "base.tar"
    try:
        res = subprocess.run(
            ["git", "archive", "--format=tar", "-o", str(archive), snapshot.base_sha],
            cwd=snapshot.git_root,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=ARCHIVE_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GateInconclusive("base_probe_unavailable", f"git archive failed: {exc}") from exc
    if res.returncode != 0:
        raise GateInconclusive("base_probe_unavailable", "git archive could not export base")
    tree = dest / "tree"
    tree.mkdir()
    with tarfile.open(archive) as tf:
        tf.extractall(tree, filter="data")
    return tree


def _probe_base(
    snapshot: Snapshot,
    spec: SpecContract,
    verifier: SpecVerifier,
    changed: frozenset[str],
    python: str,
    env: Mapping[str, str] | None,
    timeout_s: float,
) -> VerifierOutcome:
    with tempfile.TemporaryDirectory(prefix="invaris-g3-base-") as scratch:
        base_root = _extract_base(snapshot, Path(scratch))
        observations = collect_observations(
            spec,
            root=base_root,
            python=python,
            base_env=env,
            timeout_s=timeout_s,
            scrub_roots=(base_root, snapshot.repo_root, snapshot.git_root),
        )
        envelope = build_envelope(
            spec, build_manifest(base_root, manifest_modules(spec)), observations
        )
        leak_guard(envelope, changed)
        return verifier.verify(envelope, timeout_s=timeout_s)


def _apply_base_probe(
    candidate: Gate3Verdict, spec: SpecContract, cand: VerifierOutcome, base: VerifierOutcome
) -> Gate3Verdict:
    base_verdict = _unusable_base(spec, base)
    if base_verdict is not None:
        return base_verdict
    base_status = {v.case_id: v.status for v in base.verdicts}
    discriminating = [v.case_id for v in cand.verdicts if base_status.get(v.case_id) == "fail"]
    if not discriminating:
        return Gate3Verdict(
            INCONCLUSIVE,
            "non_discriminating",
            "no spec case fails on the base commit, so the spec does not separate base from "
            "candidate",
            tuple(v.case_id for v in cand.verdicts),
        )
    return Gate3Verdict(
        PASS,
        "",
        f"{candidate.summary}; {len(discriminating)} case(s) fail on base and pass on candidate",
    )


def _unusable_base(spec: SpecContract, base: VerifierOutcome) -> Gate3Verdict | None:
    """Return an INCONCLUSIVE verdict when the base probe itself is unusable, else None."""
    if base.failure is not None:
        return Gate3Verdict(INCONCLUSIVE, base.failure.rule, f"base probe: {base.failure.summary}")
    ids = [v.case_id for v in base.verdicts]
    if len(ids) != len(set(ids)) or frozenset(ids) != frozenset(c.id for c in spec.cases):
        return Gate3Verdict(
            INCONCLUSIVE, "case_set_mismatch", "base probe verifier case ids do not match the spec"
        )
    return None


def _evaluate(snapshot: Snapshot, contract: Contract, env: Mapping[str, str] | None) -> _Evaluation:
    cfg = contract.gate3
    timeout_s = float(cfg.timeout_s)
    spec = load_spec(snapshot, cfg)
    python = resolve_repo_python(snapshot.repo_root, contract)
    changed = changed_production_lines(snapshot, contract)
    observations = collect_observations(
        spec,
        root=snapshot.repo_root,
        python=python,
        base_env=env,
        timeout_s=timeout_s,
        scrub_roots=(snapshot.repo_root, snapshot.git_root),
    )
    manifest = build_manifest(snapshot.repo_root, manifest_modules(spec))
    envelope: BlindEnvelope = build_envelope(spec, manifest, observations)
    leak_guard(envelope, changed)
    verifier = _make_verifier(cfg, snapshot, env)
    candidate = verifier.verify(envelope, timeout_s=timeout_s)
    verdict = aggregate_gate3(envelope.case_ids, candidate)
    if not (cfg.probe_base and verdict.verdict == PASS):
        return _Evaluation(verdict, spec, candidate)
    base = _probe_base(snapshot, spec, verifier, changed, python, env, timeout_s)
    return _Evaluation(_apply_base_probe(verdict, spec, candidate, base), spec, candidate, base)


def _findings(cfg: Gate3Config, evaluation: _Evaluation) -> list[Finding]:
    verdict = evaluation.verdict
    if verdict.verdict == PASS:
        return []
    if verdict.rule == "spec_violation":
        detail = {v.case_id: v.detail for v in evaluation.candidate.verdicts}
        return [
            Finding(
                gate=3,
                kind="spec_violation",
                attribution="patch_introduced",
                location=cfg.spec_path,
                rule=case_id,
                summary=f"case {case_id}: {detail.get(case_id, '')}"[:MAX_SUMMARY_CHARS],
            )
            for case_id in verdict.failing_ids
        ]
    return [
        Finding(
            gate=3,
            kind="spec_unverified",
            attribution="unknown",
            location=cfg.spec_path,
            rule=verdict.rule,
            summary=verdict.summary[:MAX_SUMMARY_CHARS],
        )
    ]


def _report(
    cfg: Gate3Config,
    run_id: str,
    evaluation: _Evaluation | None,
    verdict: str,
    rule: str,
    summary: str,
) -> dict[str, object]:
    out: dict[str, object] = {
        "run_id": run_id,
        "verdict": verdict,
        "rule": rule,
        "summary": summary,
        "provider": cfg.provider,
        "probe_base": cfg.probe_base,
    }
    if evaluation is not None:
        base = {v.case_id: v.status for v in evaluation.base.verdicts} if evaluation.base else {}
        out["spec_id"] = evaluation.spec.spec_id
        out["spec_sha256"] = evaluation.spec.digest
        out["isolation"] = evaluation.candidate.isolation
        out["cases"] = [
            {
                "id": v.case_id,
                "status": v.status,
                "detail": v.detail,
                "base_status": base.get(v.case_id),
            }
            for v in evaluation.candidate.verdicts
        ]
    return out


def _result(
    cfg: Gate3Config,
    run_id: str,
    started: float,
    *,
    verdict: str,
    rule: str,
    summary: str,
    findings: list[Finding],
    evaluation: _Evaluation | None,
) -> Gate3Result:
    elapsed_ms = int((time.monotonic() - started) * 1000)
    isolation = evaluation.candidate.isolation if evaluation is not None else ISOLATION_NONE
    rows = evaluation.candidate.verdicts if evaluation is not None else ()
    raw_lines = [f"{v.case_id}: {v.status} {v.detail}".rstrip() for v in rows]
    outcome = CheckOutcome(
        check_id=CHECK_ID,
        gate=3,
        status=STATUS_BY_VERDICT[verdict],
        decisive=True,
        elapsed_ms=elapsed_ms,
        tool_elapsed_ms=elapsed_ms,
        reason=summary[:160],
        findings=findings,
        raw_output="\n".join(raw_lines) + "\n" if raw_lines else "",
    )
    gaps: list[str] = []
    if cfg.provider == "command" and evaluation is not None and isolation == ISOLATION_NONE:
        warn = evaluation.candidate.isolation_warning
        if warn:
            gaps.append(f"gate3_isolation: {warn}; command verifier ran without an OS sandbox")
        else:
            gaps.append("gate3_isolation: command verifier ran without an OS sandbox")
    return Gate3Result(
        outcomes=[outcome],
        verdict=verdict,
        provider=cfg.provider,
        isolation=isolation,
        gaps=gaps,
        report=_report(cfg, run_id, evaluation, verdict, rule, summary),
        elapsed_ms=elapsed_ms,
        tool_elapsed_ms=elapsed_ms,
        raw_bytes_suppressed=outcome.raw_bytes,
        raw_tokens_est=outcome.raw_tokens_est,
    )


def run_gate3(
    snapshot: Snapshot,
    contract: Contract,
    run_id: str,
    *,
    env: Mapping[str, str] | None = None,
) -> Gate3Result:
    """Run the implementation-blind spec check; any failure to decide yields INCONCLUSIVE."""
    cfg = contract.gate3
    started = time.monotonic()
    try:
        evaluation = _evaluate(snapshot, contract, env)
    except GateInconclusive as exc:
        finding = Finding(
            gate=3,
            kind="spec_unverified",
            attribution="unknown",
            location=cfg.spec_path,
            rule=exc.rule,
            summary=exc.summary[:MAX_SUMMARY_CHARS],
        )
        return _result(
            cfg,
            run_id,
            started,
            verdict=INCONCLUSIVE,
            rule=exc.rule,
            summary=exc.summary,
            findings=[finding],
            evaluation=None,
        )
    except Exception as exc:
        summary = f"{type(exc).__name__}: {exc}"
        finding = Finding(
            gate=3,
            kind="tool_error",
            attribution="environment",
            location=cfg.spec_path,
            rule="gate3_error",
            summary=summary[:MAX_SUMMARY_CHARS],
        )
        return _result(
            cfg,
            run_id,
            started,
            verdict=INCONCLUSIVE,
            rule="gate3_error",
            summary=summary,
            findings=[finding],
            evaluation=None,
        )
    verdict = evaluation.verdict
    return _result(
        cfg,
        run_id,
        started,
        verdict=verdict.verdict,
        rule=verdict.rule,
        summary=verdict.summary,
        findings=_findings(cfg, evaluation),
        evaluation=evaluation,
    )
