"""Gate 1 new-test fail-on-base probe: path classification, isolated HEAD execution, and caching."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
import traceback
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from invaris.contract import Contract, matches_any_glob, resolve_repo_python
from invaris.head_baseline import HeadPytestResult, PytestExitCode, _HeadWorktree, run_head_pytest
from invaris.import_graph import _module_names_for_file, detect_source_roots
from invaris.pytest_targets import extract_probe_pytest_flags
from invaris.snapshot import FileChange, Snapshot, sha256_file
from invaris.test_ast_diff import find_modified_test_nodeids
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

if TYPE_CHECKING:
    from invaris.adapters.pytest_cov import Gate1Result
    from invaris.evidence_db import EvidenceDB

BaseProbeStatus = Literal["skipped", "discriminating", "tautological_new_tests", "inconclusive"]
ProbeSelectionMode = Literal["", "nodeid_diff", "ast_diff"]

_WHOLE_DIR_GLOB_TAILS = frozenset({(), ("**",), ("*",), ("*.py",), ("**", "*"), ("**", "*.py")})


@dataclass(frozen=True)
class ProbePathPlan:
    changed_prod: list[str]
    changed_tests: list[str]
    overlay_copy: list[str]
    overlay_delete: list[str]


@dataclass
class BaseProbeResult:
    status: BaseProbeStatus
    target_nodeids: list[str] = field(default_factory=list)
    selection_mode: ProbeSelectionMode = ""
    overlay_paths: list[str] = field(default_factory=list)
    deleted_overlay_paths: list[str] = field(default_factory=list)
    returncode: int | None = None
    elapsed_ms: int = 0
    tool_elapsed_ms: int = 0
    cached: bool = False
    reason: str = ""
    error_rule: str = ""
    raw_output: str = ""
    raw_bytes: int = 0
    raw_tokens_est: int = 0
    artifact_path: str = ""


def _norm_posix(raw: str) -> str:
    norm = raw.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm.removeprefix("./")
    return norm


def _literal_glob_prefix(pattern: str) -> tuple[list[str], tuple[str, ...]]:
    segs = [s for s in _norm_posix(pattern).split("/") if s]
    prefix: list[str] = []
    for seg in segs:
        if any(ch in seg for ch in ("*", "?", "[")):
            break
        prefix.append(seg)
    return prefix, tuple(segs[len(prefix) :])


def _paths_overlap(a: str, b: str) -> bool:
    return a == b or a.startswith(f"{b}/") or b.startswith(f"{a}/")


def _derive_test_dirs(contract: Contract) -> list[str]:
    prod_roots: set[str] = {"src"}
    for pat in (*contract.risk_tiers.high, *contract.risk_tiers.medium):
        prefix, _tail = _literal_glob_prefix(pat)
        if prefix:
            prod_roots.add("/".join(prefix))

    dirs: set[str] = set()
    for pat in contract.integrity.protected_test_globs:
        prefix, tail = _literal_glob_prefix(pat)
        if not prefix or tail not in _WHOLE_DIR_GLOB_TAILS:
            continue
        candidate = "/".join(prefix)
        if any(_paths_overlap(candidate, prod_root) for prod_root in prod_roots):
            continue
        dirs.add(candidate)
    return sorted(dirs)


def _is_under_any_dir(rel_path: str, dirs: Sequence[str]) -> bool:
    return any(rel_path == d or rel_path.startswith(f"{d}/") for d in dirs if d and d != ".")


def classify_probe_paths(
    snapshot: Snapshot,
    contract: Contract,
    collected_by_file: Mapping[str, list[str]],
) -> ProbePathPlan:
    """Partition snapshot changes into production files, changed test files, and overlay sets."""
    root = snapshot.repo_root
    collected_files = set(collected_by_file.keys())
    test_dirs = _derive_test_dirs(contract)

    changed_prod: list[str] = []
    changed_tests: list[str] = []
    overlay_copy: list[str] = []
    overlay_delete: list[str] = []

    for ch in snapshot.changes:
        rel = _norm_posix(ch.path)
        exists_working = ch.status != "D" and (root / rel).is_file()
        in_collected = rel in collected_files
        matches_test_glob = matches_any_glob(rel, contract.integrity.protected_test_globs)
        is_test_conftest = Path(rel).name == "conftest.py" and not rel.startswith("src/")
        in_test_dir = _is_under_any_dir(rel, test_dirs)

        is_test_area = in_collected or matches_test_glob or is_test_conftest or in_test_dir
        if (
            exists_working
            and rel.endswith(".py")
            and (
                in_collected
                or (
                    matches_test_glob
                    and not is_test_conftest
                    and (Path(rel).name.startswith("test_") or Path(rel).name.endswith("_test.py"))
                )
            )
        ):
            changed_tests.append(rel)

        if exists_working and is_test_area:
            overlay_copy.append(rel)
        elif ch.status == "D" and is_test_area:
            overlay_delete.append(rel)

        if rel.startswith(".invaris/") or is_test_area:
            continue
        if rel.endswith((".py", ".pyi")) or (
            rel.startswith("src/") and not rel.endswith((".md", ".rst", ".txt"))
        ):
            changed_prod.append(rel)

    return ProbePathPlan(
        changed_prod=sorted(set(changed_prod)),
        changed_tests=sorted(set(changed_tests)),
        overlay_copy=sorted(set(overlay_copy)),
        overlay_delete=sorted(set(overlay_delete)),
    )


def hash_changed_test_files(
    repo_root: Path,
    overlay_paths: Sequence[str],
    deleted_overlay_paths: Sequence[str] = (),
    *,
    extra_tokens: Sequence[str] = (),
) -> str:
    """SHA-256 over overlaid test/helper files, deletion tombstones, and pytest config tokens."""
    h = hashlib.sha256()
    for tok in extra_tokens:
        h.update(f"tok:{tok}\0".encode())
    for rel in sorted(set(overlay_paths)):
        digest = sha256_file(repo_root / rel) or "MISSING"
        h.update(f"testfile:{rel}\0{digest}\n".encode())
    for rel in sorted(set(deleted_overlay_paths)):
        h.update(f"deleted:{rel}\n".encode())
    return h.hexdigest()


def hash_target_nodeids(target_nodeids: Sequence[str]) -> str:
    """Deterministic SHA-256 over the sorted target nodeids probed on HEAD."""
    h = hashlib.sha256()
    for nid in sorted({_norm_posix(n) for n in target_nodeids if _norm_posix(n)}):
        h.update(f"node:{nid}\n".encode())
    return h.hexdigest()


def _hash_head_collect_key(base_sha: str, existing_test_paths: Sequence[str]) -> str:
    h = hashlib.sha256()
    h.update(f"base:{base_sha}\0".encode())
    for rel in sorted(set(existing_test_paths)):
        h.update(f"file:{rel}\n".encode())
    return h.hexdigest()


def _lexical_rel_path(rel: str) -> Path | None:
    norm = _norm_posix(rel)
    if not norm or norm.startswith("/"):
        return None
    parts = norm.split("/")
    if any(p in ("", ".", "..") or ":" in p for p in parts):
        return None
    return Path(*parts)


def _has_symlink_ancestor(base: Path, rel_path: Path) -> bool:
    cur = base
    for part in rel_path.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            return True
        if not cur.exists():
            return False
    return False


def _apply_worktree_overlay(
    repo_root: Path,
    wt_dir: Path,
    overlay_copy: Sequence[str],
    overlay_delete: Sequence[str],
) -> str:
    root_res = repo_root.resolve()
    for rel in overlay_delete:
        rel_p = _lexical_rel_path(rel)
        if rel_p is None or _has_symlink_ancestor(wt_dir, rel_p):
            return f"unsafe delete overlay path: {rel!r}"
        dst = wt_dir / rel_p
        if dst.is_symlink() or dst.is_file():
            dst.unlink()

    for rel in overlay_copy:
        rel_p = _lexical_rel_path(rel)
        if rel_p is None or _has_symlink_ancestor(wt_dir, rel_p):
            return f"unsafe copy overlay path: {rel!r}"
        src_file = repo_root / rel_p
        if not src_file.is_file():
            return f"missing candidate overlay file: {rel!r}"
        if not src_file.resolve().is_relative_to(root_res):
            return f"candidate overlay escapes repo root: {rel!r}"
        dst = wt_dir / rel_p
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.exists():
            return f"cannot overwrite directory at overlay destination: {rel!r}"
        shutil.copyfile(src_file, dst)
    return ""


def _applicable_support_files(paths: Sequence[str]) -> set[str]:
    allowed: set[str] = {"conftest.py"}
    for raw in paths:
        p = Path(_norm_posix(raw)).parent
        while str(p) not in ("", "."):
            allowed.add(f"{p.as_posix()}/conftest.py")
            allowed.add(f"{p.as_posix()}/__init__.py")
            p = p.parent
    return allowed


def _has_attributable_failure(
    failures: Sequence[dict],
    target_nodeids: Sequence[str],
    overlay_paths: Sequence[str],
    changed_test_paths: Sequence[str],
) -> dict | None:
    target_set = {_norm_posix(n) for n in target_nodeids}
    allowed_files = (
        {_norm_posix(p) for p in overlay_paths}
        | {_norm_posix(p) for p in changed_test_paths}
        | _applicable_support_files(changed_test_paths)
    )
    for rec in failures:
        nid = _norm_posix(str(rec.get("nodeid") or ""))
        if nid and nid in target_set:
            return rec
        fpath = nid.split("::", 1)[0] if nid else ""
        if fpath and fpath in allowed_files:
            return rec
        if not fpath:
            for fr in rec.get("frames") or []:
                fr_file = _norm_posix(str(fr.get("file") or ""))
                if fr_file and fr_file in allowed_files:
                    return rec
    return None


_NO_MODULE_RE = re.compile(r"No module named ['\"]([^'\"]+)['\"]")
_CANNOT_IMPORT_RE = re.compile(r"cannot import name ['\"]([^'\"]+)['\"] from ['\"]([^'\"]+)['\"]")


def _unrelated_head_import_error(
    failure_rec: Mapping[str, object],
    changed_prod_paths: Sequence[str],
    overlay_paths: Sequence[str],
    *,
    repo_root: Path | None = None,
) -> str:
    """Return a reason string if a HEAD collect/import failure is for an unrelated module."""
    exc_type = str(failure_rec.get("exc_type") or "").strip()
    exc_msg = str(failure_rec.get("exc_message") or "")
    longrepr = str(failure_rec.get("longrepr") or "")
    text = f"{exc_msg}\n{longrepr}"
    is_import_err = exc_type in ("ModuleNotFoundError", "ImportError") or (
        "ModuleNotFoundError" in text or "ImportError" in text
    )
    if not is_import_err:
        return ""

    all_changed = [_norm_posix(p) for p in (*changed_prod_paths, *overlay_paths) if p]
    if repo_root is not None:
        source_roots, _ = detect_source_roots(repo_root, all_changed)
    else:
        source_roots = [(), ("src",), ("lib",), ("python",)]
    allowed_mods: set[str] = set()
    for p in all_changed:
        allowed_mods.update(_module_names_for_file(p, source_roots))

    def _mod_matches(mod: str) -> bool:
        return any(a == mod or a.startswith(f"{mod}.") for a in allowed_mods)

    m_missing = _NO_MODULE_RE.search(text)
    if m_missing:
        missing_mod = m_missing.group(1)
        if not _mod_matches(missing_mod):
            return (
                f"HEAD collection/import failed for unrelated module `{missing_mod}` ({exc_type})"
            )
        return ""

    m_from = _CANNOT_IMPORT_RE.search(text)
    if m_from:
        sym_name, from_mod = m_from.group(1), m_from.group(2)
        if from_mod not in allowed_mods and not _mod_matches(f"{from_mod}.{sym_name}"):
            return (
                f"HEAD collection/import failed importing `{sym_name}` from unrelated module "
                f"`{from_mod}` ({exc_type})"
            )
        return ""

    allowed_files = set(all_changed)
    frames = failure_rec.get("frames")
    if isinstance(frames, list) and frames:
        last_frame = frames[-1]
        if isinstance(last_frame, Mapping):
            fr_file = _norm_posix(str(last_frame.get("file") or ""))
            if fr_file and fr_file not in allowed_files:
                return f"HEAD collection/import failed in untouched file `{fr_file}` ({exc_type})"
    return ""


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

    head_col_key = _hash_head_collect_key(base_sha, existing_on_head)
    col_ver = tool_version or "default"
    col_hit = (
        None
        if (db is None or no_cache)
        else db.lookup_cache("gate1.head_nodeids", head_col_key, col_ver)
    )
    if col_hit is not None and isinstance(col_hit["summary"].get("collected"), list):
        return (
            {_norm_posix(str(n)) for n in col_hit["summary"]["collected"]},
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

    head_nodeids = {_norm_posix(str(n)) for n in (col.report_data.get("collected") or [])}
    if db is not None and col_res.returncode in (
        PytestExitCode.OK,
        PytestExitCode.NO_TESTS_COLLECTED,
    ):
        db.store_cache(
            "gate1.head_nodeids",
            head_col_key,
            col_ver,
            CHECK_PASS,
            {"collected": sorted(head_nodeids)},
            "",
        )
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
        matched = _has_attributable_failure(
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
            unrelated_err = _unrelated_head_import_error(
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
) -> BaseProbeResult:
    """Probe new/modified tests against untouched `base_sha` production code in a temp worktree."""
    t0 = time.monotonic()
    norm_test_paths = sorted({_norm_posix(p) for p in changed_test_paths})
    norm_overlay = sorted({_norm_posix(p) for p in overlay_paths})
    norm_deleted = sorted({_norm_posix(p) for p in deleted_overlay_paths})
    if changed_prod_paths is not None:
        norm_changed_prod = sorted({_norm_posix(p) for p in changed_prod_paths if p})
    else:
        overlay_set = set(norm_overlay) | set(norm_deleted)
        norm_changed_prod = sorted(
            _norm_posix(p) for p in changes_by_path if _norm_posix(p) not in overlay_set
        )
    norm_extra_flags = list(extra_flags)
    cand_set = {
        _norm_posix(n)
        for n in candidate_nodeids
        if _norm_posix(n) and _norm_posix(n).split("::", 1)[0] in norm_test_paths
    }
    if not norm_test_paths or not cand_set:
        return BaseProbeResult(
            status="skipped",
            overlay_paths=norm_overlay,
            deleted_overlay_paths=norm_deleted,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            reason="no candidate test targets in changed test files",
        )
    if not base_sha:
        return BaseProbeResult(
            status="inconclusive",
            overlay_paths=norm_overlay,
            deleted_overlay_paths=norm_deleted,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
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
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            tool_elapsed_ms=tool_ms,
            error_rule=rule,
            reason=reason,
            raw_output=raw_out,
            raw_bytes=len(raw_out.encode("utf-8", "replace")) if raw_out else 0,
            raw_tokens_est=estimate_tokens(raw_out) if raw_out else 0,
        )

    try:
        with _HeadWorktree(repo_root, base_sha, prefix="base-probe") as wt:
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
                        elapsed_ms=int((time.monotonic() - t0) * 1000),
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
                        elapsed_ms=int((time.monotonic() - t0) * 1000),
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

            overlay_err = _apply_worktree_overlay(repo_root, wt.wt_dir, norm_overlay, norm_deleted)
            if overlay_err:
                return _inc("base_probe_error", overlay_err)

            remaining = timeout_s - (time.monotonic() - t0)
            if remaining <= 0.1:
                return _inc("timeout", f"Gate 1 budget ({timeout_s:.1f}s) exhausted before probe")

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
                elapsed_ms=int((time.monotonic() - t0) * 1000),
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
        overlay_err = _apply_worktree_overlay(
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
    if mode == "off":
        return

    plan = classify_probe_paths(snapshot, contract, g1_result.collected_by_file)
    if not plan.changed_prod or not plan.changed_tests:
        return

    candidate_nodeids = [
        nid for tf in plan.changed_tests for nid in g1_result.collected_by_file.get(tf, ())
    ]
    if not candidate_nodeids:
        return

    changes_by_path = {_norm_posix(ch.path): ch for ch in snapshot.changes}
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
    )

    g1_result.elapsed_ms += probe_res.elapsed_ms
    g1_result.tool_elapsed_ms += probe_res.tool_elapsed_ms
    if probe_res.cached:
        g1_result.cache_hits += 1

    log_art = probe_res.artifact_path
    if not probe_res.cached and probe_res.raw_output:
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
