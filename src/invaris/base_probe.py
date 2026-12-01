"""Gate 1 new-test fail-on-base probe facade and Gate 1 outcome wiring."""

from __future__ import annotations

import json
from collections.abc import Mapping

from invaris.contract import Contract, resolve_repo_python
from invaris.evidence.store import EvidenceDB
from invaris.gate1.base_probe_exec import probe_new_tests_on_base, replay_tautological_on_base
from invaris.gate1.base_probe_plan import (
    BaseProbeResult,
    BaseProbeStatus,
    ProbePathPlan,
    ProbeSelectionMode,
    classify_probe_paths,
    hash_changed_test_files,
    hash_target_nodeids,
)
from invaris.gate1.base_probe_plan import derive_test_dirs as _derive_test_dirs
from invaris.gate1.selection import Gate1Result
from invaris.paths import normalize_posix_path
from invaris.pytest_targets import extract_probe_pytest_flags
from invaris.snapshot import Snapshot
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_INCONCLUSIVE,
    CHECK_PASS,
    CheckOutcome,
    CheckStatus,
    Finding,
    estimate_tokens,
    format_tautological_gap,
    make_tautological_finding,
)

__all__ = [
    "BaseProbeResult",
    "BaseProbeStatus",
    "ProbePathPlan",
    "ProbeSelectionMode",
    "_derive_test_dirs",
    "classify_probe_paths",
    "hash_changed_test_files",
    "hash_target_nodeids",
    "probe_new_tests_on_base",
    "replay_tautological_on_base",
    "run_gate1_base_probe",
]


def run_gate1_base_probe(
    snapshot: Snapshot,
    contract: Contract,
    db: EvidenceDB,
    run_id: str,
    g1_result: Gate1Result,
    *,
    no_cache: bool,
    env: Mapping[str, str] | None,
) -> None:
    """Run the Gate 1 new-test fail-on-base probe when all trigger conditions hold."""
    mode = contract.gate1.new_test_base_probe
    if mode == "off" or not snapshot.base_sha:
        return

    plan = classify_probe_paths(snapshot, contract, g1_result.collected_by_file)
    if not plan.changed_prod or not plan.changed_tests:
        return

    candidate_nodeids = [
        nid for tf in plan.changed_tests for nid in g1_result.collected_by_file.get(tf, ())
    ]
    if not candidate_nodeids:
        return

    changes_by_path = {normalize_posix_path(ch.path): ch for ch in snapshot.changes}
    g1_budget = contract.budgets.gate1_timeout_s
    probe_timeout = max(min(15.0, g1_budget), g1_budget - (g1_result.elapsed_ms / 1000.0))
    extra_flags = extract_probe_pytest_flags(contract.tools.test)
    log_rel_hint = f".invaris/runs/{run_id}/gate1.base_probe.log"

    probe_res = probe_new_tests_on_base(
        snapshot.repo_root,
        snapshot.base_sha,
        plan.changed_tests,
        plan.overlay_copy,
        changes_by_path,
        candidate_nodeids,
        g1_result.python_exe or resolve_repo_python(snapshot.repo_root, contract),
        probe_timeout,
        changed_prod_paths=plan.changed_prod,
        deleted_overlay_paths=plan.overlay_delete,
        extra_flags=extra_flags,
        db=db,
        tool_version=g1_result.tool_version,
        artifact_path=log_rel_hint,
        no_cache=no_cache,
        env=env,
        git_root=snapshot.git_root,
    )

    g1_result.elapsed_ms += probe_res.elapsed_ms
    g1_result.tool_elapsed_ms += probe_res.tool_elapsed_ms
    if probe_res.cached:
        g1_result.cache_hits += 1

    log_art = probe_res.artifact_path
    if probe_res.raw_output and not probe_res.cached:
        log_art, log_bytes = db.write_artifact(run_id, "gate1.base_probe.log", probe_res.raw_output)
        g1_result.raw_bytes_suppressed += log_bytes
        g1_result.raw_tokens_est += estimate_tokens(probe_res.raw_output)
    elif probe_res.cached and probe_res.raw_bytes > 0:
        g1_result.raw_bytes_suppressed += probe_res.raw_bytes
        g1_result.raw_tokens_est += probe_res.raw_tokens_est

    def _append_outcome(
        status: CheckStatus,
        *,
        decisive: bool,
        findings: list[Finding] | None = None,
        art_path: str = "",
    ) -> None:
        g1_result.outcomes.append(
            CheckOutcome(
                check_id="gate1.base_probe",
                gate=1,
                status=status,
                decisive=decisive,
                cached=probe_res.cached if status != CHECK_INCONCLUSIVE else False,
                elapsed_ms=probe_res.elapsed_ms,
                tool_elapsed_ms=probe_res.tool_elapsed_ms,
                tool_version=g1_result.tool_version,
                reason=probe_res.reason,
                findings=findings or [],
                artifact_path=art_path or log_art,
            )
        )

    n = len(probe_res.target_nodeids)
    cache_tag = "/cached" if probe_res.cached else ""

    if probe_res.status == "skipped":
        g1_result.base_probe_summary = "skipped"
        return

    if probe_res.status == "discriminating":
        g1_result.base_probe_summary = f"pass{cache_tag} ({n})"
        _append_outcome(CHECK_PASS, decisive=(mode == "strict"))
        return

    if probe_res.status == "tautological_new_tests":
        if mode == "advisory":
            g1_result.base_probe_summary = f"advisory_gap{cache_tag} ({n})"
            g1_result.gaps.append(
                format_tautological_gap(snapshot.base_sha, probe_res.target_nodeids)
            )
            _append_outcome(CHECK_FAIL, decisive=False)
            return

        g1_result.base_probe_summary = f"fail{cache_tag} ({n})"
        finding = make_tautological_finding(
            snapshot.base_sha,
            probe_res.target_nodeids,
            selection_mode=probe_res.selection_mode,
        )
        detail_records = [
            {
                "root_cause_hash": finding.root_cause_hash,
                "rule": finding.rule,
                "base_sha": snapshot.base_sha,
                "selection_mode": probe_res.selection_mode,
                "probed_count": n,
                "nodeids": list(probe_res.target_nodeids),
                "overlay_paths": list(probe_res.overlay_paths),
                "deleted_overlay_paths": list(probe_res.deleted_overlay_paths),
                "extra_flags": extra_flags,
                "minimal_command": finding.minimal_cmd,
                "longrepr_sample": probe_res.raw_output[:4000],
            }
        ]
        details_art, _det_bytes = db.write_artifact(
            run_id, "gate1.base_probe.json", json.dumps(detail_records, indent=2) + "\n"
        )
        _append_outcome(CHECK_FAIL, decisive=True, findings=[finding], art_path=details_art)
        return

    g1_result.base_probe_summary = "inconclusive"
    g1_result.gaps.append(f"base_probe_inconclusive: {probe_res.reason[:200]}")
    if mode == "strict":
        inc_finding = Finding(
            gate=1,
            kind="tool_error",
            attribution="environment",
            location="",
            rule=probe_res.error_rule or "base_probe_error",
            summary=probe_res.reason[:240],
        )
        _append_outcome(CHECK_INCONCLUSIVE, decisive=True, findings=[inc_finding])
    else:
        _append_outcome(CHECK_INCONCLUSIVE, decisive=False)
