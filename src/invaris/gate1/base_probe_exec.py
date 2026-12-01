"""Gate 1 base-probe HEAD execution, caching, and `invaris repro` replay."""

from __future__ import annotations

import traceback
from collections.abc import Mapping, Sequence
from pathlib import Path

from invaris.evidence.store import EvidenceDB
from invaris.gate1.base_probe_plan import (
    BaseProbeResult,
    BaseProbeStatus,
    ProbeSelectionMode,
    apply_worktree_overlay,
    has_attributable_failure,
    hash_changed_test_files,
    hash_head_collect_key,
    hash_target_nodeids,
    unrelated_head_import_error,
)
from invaris.head_baseline import HeadPytestResult, PytestExitCode, _HeadWorktree, run_head_pytest
from invaris.paths import normalize_posix_path
from invaris.primitives import Deadline
from invaris.snapshot import FileChange
from invaris.test_ast_diff import find_modified_test_nodeids
from invaris.verdict import CHECK_FAIL, CHECK_PASS, estimate_tokens


def _resolve_head_nodeids(
    wt: _HeadWorktree,
    base_sha: str,
    existing_on_head: Sequence[str],
    python_exe: str,
    timeout_s: float,
    *,
    db: EvidenceDB | None,
    tool_version: str,
    no_cache: bool,
    env: Mapping[str, str] | None,
) -> tuple[set[str] | None, int, str, str, str, int | None]:
    if not existing_on_head:
        return set(), 0, "", "", "", None

    head_col_key = hash_head_collect_key(base_sha, existing_on_head)
    col_ver = tool_version or "default"
    col_hit = (
        None if (db is None or no_cache) else db.lookup_head_nodeids_cache(head_col_key, col_ver)
    )
    if col_hit is not None:
        return (
            {normalize_posix_path(n) for n in col_hit},
            0,
            "",
            "",
            "",
            None,
        )

    wt_err = wt.ensure(timeout_s=timeout_s)
    if wt_err:
        return None, 0, "", "base_probe_error", wt_err, None

    collect_timeout = min(timeout_s, max(3.0, timeout_s * 0.4))
    col = run_head_pytest(
        wt,
        existing_on_head,
        python_exe,
        collect_timeout,
        tag="base_probe_head_collect",
        report_name="base-probe-head-collect.json",
        label="HEAD base-probe collect",
        collect_only=True,
        from_file_level_ast=True,
        env=env,
    )
    col_res = col.command_result
    if col_res.timed_out:
        return (
            None,
            col_res.elapsed_ms,
            col.raw_log,
            "timeout",
            f"HEAD collection for base probe timed out after {collect_timeout:.1f}s",
            col_res.returncode,
        )
    if (
        col_res.missing_binary
        or col_res.error
        or not col.report_present
        or col_res.returncode
        not in (
            PytestExitCode.OK,
            PytestExitCode.NO_TESTS_COLLECTED,
        )
    ):
        return (
            None,
            col_res.elapsed_ms,
            col.raw_log,
            "base_probe_error",
            col_res.error or f"HEAD collection for base probe failed (rc={col_res.returncode})",
            col_res.returncode,
        )

    head_nodeids = {normalize_posix_path(str(n)) for n in (col.report_data.get("collected") or [])}
    if db is not None and col_res.returncode in (
        PytestExitCode.OK,
        PytestExitCode.NO_TESTS_COLLECTED,
    ):
        db.store_head_nodeids_cache(head_col_key, col_ver, sorted(head_nodeids))
    return head_nodeids, col_res.elapsed_ms, col.raw_log, "", "", col_res.returncode


def _classify_probe_run(
    run: HeadPytestResult,
    *,
    base_sha: str,
    target_nodeids: list[str],
    selection_mode: ProbeSelectionMode,
    norm_overlay: list[str],
    norm_deleted: list[str],
    norm_test_paths: list[str],
    changed_prod_paths: Sequence[str],
    repo_root: Path,
    remaining: float,
    raw_out: str,
    elapsed_ms: int,
    tool_ms: int,
    db: EvidenceDB | None,
    tests_hash: str,
    targets_hash: str,
    tool_version: str,
    artifact_path: str,
) -> BaseProbeResult:
    run_res = run.command_result
    raw_bytes = len(raw_out.encode("utf-8", "replace")) if raw_out else 0
    raw_tokens = estimate_tokens(raw_out) if raw_out else 0

    def _inc(rule: str, reason: str) -> BaseProbeResult:
        return BaseProbeResult(
            status="inconclusive",
            target_nodeids=target_nodeids,
            selection_mode=selection_mode,
            overlay_paths=norm_overlay,
            deleted_overlay_paths=norm_deleted,
            returncode=run_res.returncode,
            elapsed_ms=elapsed_ms,
            tool_elapsed_ms=tool_ms,
            error_rule=rule,
            reason=reason,
            raw_output=raw_out,
            raw_bytes=raw_bytes,
            raw_tokens_est=raw_tokens,
        )

    if run_res.timed_out:
        return _inc("timeout", f"base probe timed out after {remaining:.1f}s")
    if run_res.missing_binary or run_res.error:
        return _inc(
            "base_probe_error",
            run_res.error or f"base probe failed to launch pytest (rc={run_res.returncode})",
        )

    leaks = run.report_data.get("isolation_leaks") or []
    if leaks:
        return _inc(
            "isolation_breach",
            f"candidate modules leaked into HEAD worktree: {', '.join(leaks[:3])}",
        )

    if run_res.returncode in (PytestExitCode.TESTS_FAILED, PytestExitCode.INTERRUPTED):
        if not run.report_present:
            return _inc(
                "base_probe_error",
                f"base probe exited {run_res.returncode} without writing plugin report",
            )
        matched = has_attributable_failure(
            run.report_data.get("failures") or [], target_nodeids, norm_overlay, norm_test_paths
        )
        if matched is None:
            return _inc(
                "base_probe_error",
                f"base probe exited {run_res.returncode} with no failure attributable "
                "to target or overlay test files",
            )
        if (
            run_res.returncode == PytestExitCode.INTERRUPTED
            or str(matched.get("phase") or "") == "collect"
        ):
            unrelated_err = unrelated_head_import_error(
                matched, changed_prod_paths, norm_overlay, repo_root=repo_root
            )
            if unrelated_err:
                return _inc("base_probe_head_import_error", unrelated_err)
        exc_t = str(matched.get("exc_type") or "Error")
        if run_res.returncode == PytestExitCode.INTERRUPTED:
            reason = f"collection/import failure on HEAD ({exc_t}, rc=2)"
        else:
            fnid = str(matched.get("nodeid") or target_nodeids[0])
            reason = f"failed on HEAD: {fnid} ({exc_t})"
        if db is not None:
            db.store_base_probe_cache(
                base_sha,
                tests_hash,
                targets_hash,
                CHECK_PASS,
                {
                    "outcome": "discriminating",
                    "returncode": run_res.returncode,
                    "selection_mode": selection_mode,
                    "reason": reason,
                    "tool_version": tool_version,
                    "raw_bytes": raw_bytes,
                    "raw_tokens": raw_tokens,
                    "raw_output_sample": raw_out[:4000],
                },
                artifact_path,
            )
        return BaseProbeResult(
            status="discriminating",
            target_nodeids=target_nodeids,
            selection_mode=selection_mode,
            overlay_paths=norm_overlay,
            deleted_overlay_paths=norm_deleted,
            returncode=run_res.returncode,
            elapsed_ms=elapsed_ms,
            tool_elapsed_ms=tool_ms,
            reason=reason,
            raw_output=raw_out,
            raw_bytes=raw_bytes,
            raw_tokens_est=raw_tokens,
        )

    if run_res.returncode == PytestExitCode.OK:
        if not run.report_present:
            return _inc("base_probe_error", "base probe exited 0 without writing plugin report")
        if not (run.report_data.get("passed") or []):
            skipped_cnt = len(run.report_data.get("skipped") or [])
            return _inc(
                "base_probe_skipped_on_base",
                f"base probe exited 0 with 0 passed target tests "
                f"({skipped_cnt} skipped/xfailed on HEAD)",
            )
        reason = (
            f"0/{len(target_nodeids)} new/modified test(s) failed on untouched HEAD "
            f"({base_sha[:12]})"
        )
        if db is not None:
            db.store_base_probe_cache(
                base_sha,
                tests_hash,
                targets_hash,
                CHECK_FAIL,
                {
                    "outcome": "tautological_new_tests",
                    "returncode": 0,
                    "selection_mode": selection_mode,
                    "reason": reason,
                    "tool_version": tool_version,
                    "raw_bytes": raw_bytes,
                    "raw_tokens": raw_tokens,
                    "raw_output_sample": raw_out[:4000],
                },
                artifact_path,
            )
        return BaseProbeResult(
            status="tautological_new_tests",
            target_nodeids=target_nodeids,
            selection_mode=selection_mode,
            overlay_paths=norm_overlay,
            deleted_overlay_paths=norm_deleted,
            returncode=0,
            elapsed_ms=elapsed_ms,
            tool_elapsed_ms=tool_ms,
            reason=reason,
            raw_output=raw_out,
            raw_bytes=raw_bytes,
            raw_tokens_est=raw_tokens,
        )

    return _inc(
        "base_probe_error",
        f"base probe pytest exited unexpectedly (rc={run_res.returncode})",
    )


def probe_new_tests_on_base(
    repo_root: Path,
    base_sha: str,
    changed_test_paths: Sequence[str],
    overlay_paths: Sequence[str],
    changes_by_path: Mapping[str, FileChange],
    candidate_nodeids: Sequence[str],
    python_exe: str,
    timeout_s: float,
    *,
    changed_prod_paths: Sequence[str] | None = None,
    deleted_overlay_paths: Sequence[str] = (),
    extra_flags: Sequence[str] = (),
    db: EvidenceDB | None = None,
    tool_version: str = "",
    artifact_path: str = "",
    no_cache: bool = False,
    env: Mapping[str, str] | None = None,
    git_root: Path | None = None,
) -> BaseProbeResult:
    """Probe new/modified tests against untouched `base_sha` production code in a temp worktree."""
    deadline = Deadline.start(timeout_s)
    norm_test_paths = sorted({normalize_posix_path(p) for p in changed_test_paths})
    norm_overlay = sorted({normalize_posix_path(p) for p in overlay_paths})
    norm_deleted = sorted({normalize_posix_path(p) for p in deleted_overlay_paths})
    if changed_prod_paths is not None:
        norm_changed_prod = sorted({normalize_posix_path(p) for p in changed_prod_paths if p})
    else:
        overlay_set = set(norm_overlay) | set(norm_deleted)
        norm_changed_prod = sorted(
            normalize_posix_path(p)
            for p in changes_by_path
            if normalize_posix_path(p) not in overlay_set
        )
    norm_extra_flags = list(extra_flags)
    cand_set = {
        normalize_posix_path(n)
        for n in candidate_nodeids
        if normalize_posix_path(n) and normalize_posix_path(n).split("::", 1)[0] in norm_test_paths
    }
    if not norm_test_paths or not cand_set:
        return BaseProbeResult(
            status="skipped",
            overlay_paths=norm_overlay,
            deleted_overlay_paths=norm_deleted,
            elapsed_ms=deadline.elapsed_ms(),
            reason="no candidate test targets in changed test files",
        )
    if not base_sha:
        return BaseProbeResult(
            status="inconclusive",
            overlay_paths=norm_overlay,
            deleted_overlay_paths=norm_deleted,
            elapsed_ms=deadline.elapsed_ms(),
            error_rule="base_probe_error",
            reason="no base_sha available for Gate 1 base probe",
        )

    raw_logs: list[str] = []
    tool_ms = 0

    def _inc(rule: str, reason: str, rc: int | None = None) -> BaseProbeResult:
        raw_out = "\n".join(raw_logs)
        return BaseProbeResult(
            status="inconclusive",
            overlay_paths=norm_overlay,
            deleted_overlay_paths=norm_deleted,
            returncode=rc,
            elapsed_ms=deadline.elapsed_ms(),
            tool_elapsed_ms=tool_ms,
            error_rule=rule,
            reason=reason,
            raw_output=raw_out,
            raw_bytes=len(raw_out.encode("utf-8", "replace")) if raw_out else 0,
            raw_tokens_est=estimate_tokens(raw_out) if raw_out else 0,
        )

    try:
        with _HeadWorktree(git_root or repo_root, base_sha, prefix="base-probe") as wt:
            existing_on_head = [
                p
                for p in norm_test_paths
                if (ch := changes_by_path.get(p)) is not None and ch.base_sha256 is not None
            ]
            head_nodeids, col_ms, col_log, col_rule, col_err, col_rc = _resolve_head_nodeids(
                wt,
                base_sha,
                existing_on_head,
                python_exe,
                timeout_s,
                db=db,
                tool_version=tool_version,
                no_cache=no_cache,
                env=env,
            )
            tool_ms += col_ms
            if col_log:
                raw_logs.append(col_log)
            if head_nodeids is None:
                return _inc(col_rule or "base_probe_error", col_err, col_rc)

            new_nodeids = sorted(cand_set - head_nodeids)
            selection_mode: ProbeSelectionMode
            if new_nodeids:
                target_nodeids = new_nodeids
                selection_mode = "nodeid_diff"
            else:
                modified_nodeids = find_modified_test_nodeids(
                    changes_by_path, norm_test_paths, sorted(cand_set)
                )
                if not modified_nodeids:
                    raw_out = "\n".join(raw_logs)
                    return BaseProbeResult(
                        status="skipped",
                        overlay_paths=norm_overlay,
                        deleted_overlay_paths=norm_deleted,
                        elapsed_ms=deadline.elapsed_ms(),
                        tool_elapsed_ms=tool_ms,
                        reason="no new or modified test targets",
                        raw_output=raw_out,
                        raw_bytes=len(raw_out.encode("utf-8", "replace")) if raw_out else 0,
                        raw_tokens_est=estimate_tokens(raw_out) if raw_out else 0,
                    )
                target_nodeids = modified_nodeids
                selection_mode = "ast_diff"

            cache_tokens = [f"ver:{tool_version}", *(f"arg:{a}" for a in norm_extra_flags)]
            tests_hash = hash_changed_test_files(
                repo_root, norm_overlay, norm_deleted, extra_tokens=cache_tokens
            )
            targets_hash = hash_target_nodeids(target_nodeids)
            cached_row = (
                None
                if (db is None or no_cache)
                else db.lookup_base_probe_cache(
                    base_sha, tests_hash, targets_hash, tool_version=tool_version
                )
            )
            if cached_row is not None:
                csum = cached_row["summary"]
                cached_outcome = str(csum.get("outcome") or "")
                if cached_outcome in ("discriminating", "tautological_new_tests"):
                    status_lit: BaseProbeStatus = (
                        "discriminating"
                        if cached_outcome == "discriminating"
                        else "tautological_new_tests"
                    )
                    raw_b = int(csum.get("raw_bytes", 0))
                    raw_t = int(csum.get("raw_tokens", raw_b // 4))
                    return BaseProbeResult(
                        status=status_lit,
                        target_nodeids=target_nodeids,
                        selection_mode=selection_mode,
                        overlay_paths=norm_overlay,
                        deleted_overlay_paths=norm_deleted,
                        returncode=csum.get("returncode"),
                        elapsed_ms=deadline.elapsed_ms(),
                        tool_elapsed_ms=tool_ms,
                        cached=True,
                        reason=str(csum.get("reason") or "cached"),
                        raw_output=str(csum.get("raw_output_sample") or ""),
                        raw_bytes=raw_b,
                        raw_tokens_est=raw_t,
                        artifact_path=str(cached_row.get("artifact_path") or ""),
                    )

            wt_err = wt.ensure(timeout_s=timeout_s)
            if wt_err or wt.wt_dir is None:
                return _inc("base_probe_error", wt_err or "worktree setup failed")

            overlay_err = apply_worktree_overlay(repo_root, wt.wt_dir, norm_overlay, norm_deleted)
            if overlay_err:
                return _inc("base_probe_error", overlay_err)

            if deadline.expired(margin_s=0.1):
                return _inc("timeout", f"Gate 1 budget ({timeout_s:.1f}s) exhausted before probe")
            remaining = deadline.remaining_s()

            run = run_head_pytest(
                wt,
                target_nodeids,
                python_exe,
                remaining,
                tag="base_probe",
                report_name="base-probe-run.json",
                label="HEAD base-probe pytest -x",
                fail_fast=True,
                extra_flags=norm_extra_flags,
                allow_whole_file_collapse=False,
                env=env,
            )
            tool_ms += run.command_result.elapsed_ms
            raw_logs.append(run.raw_log)
            return _classify_probe_run(
                run,
                base_sha=base_sha,
                target_nodeids=target_nodeids,
                selection_mode=selection_mode,
                norm_overlay=norm_overlay,
                norm_deleted=norm_deleted,
                norm_test_paths=norm_test_paths,
                changed_prod_paths=norm_changed_prod,
                repo_root=repo_root,
                remaining=remaining,
                raw_out="\n".join(raw_logs),
                elapsed_ms=deadline.elapsed_ms(),
                tool_ms=tool_ms,
                db=db,
                tests_hash=tests_hash,
                targets_hash=targets_hash,
                tool_version=tool_version,
                artifact_path=artifact_path,
            )
    except Exception as exc:
        raw_logs.append(traceback.format_exc())
        return _inc("base_probe_error", f"base probe error: {exc}")


def replay_tautological_on_base(
    repo_root: Path,
    base_sha: str,
    nodeids: Sequence[str],
    overlay_copy: Sequence[str],
    deleted_overlay_paths: Sequence[str],
    python_exe: str,
    *,
    extra_flags: Sequence[str] = (),
    timeout_s: float = 60.0,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    """Replay recorded tautological tests in an isolated `base_sha` worktree for `invaris repro`."""
    with _HeadWorktree(repo_root, base_sha, prefix="repro") as wt:
        wt_err = wt.ensure(timeout_s=timeout_s)
        if wt_err or wt.wt_dir is None:
            return 2, "", f"error: {wt_err or 'worktree setup failed'}\n"
        overlay_err = apply_worktree_overlay(
            repo_root, wt.wt_dir, overlay_copy, deleted_overlay_paths
        )
        if overlay_err:
            return 2, "", f"error: {overlay_err}\n"
        run = run_head_pytest(
            wt,
            list(nodeids),
            python_exe,
            timeout_s,
            tag="repro_base_probe",
            report_name="repro-base-probe.json",
            label="HEAD repro pytest -x",
            fail_fast=True,
            extra_flags=extra_flags,
            allow_whole_file_collapse=False,
            env=env,
        )
        res = run.command_result
        header = (
            f"[invaris repro] replayed {len(nodeids)} test(s) on untouched base {base_sha[:12]} "
            f"(rc={res.returncode})\n"
        )
        return (
            int(res.returncode if res.returncode is not None else 2),
            header + res.stdout,
            res.stderr,
        )
