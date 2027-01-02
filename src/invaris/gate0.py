"""Gate 0 orchestration: anti-tamper integrity, static checks, caching, and HEAD attribution."""

from __future__ import annotations

import hashlib
import os
import shutil
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from invaris.adapters.base import (
    CommandResult,
    get_tool_version,
    inconclusive_outcome,
    resolve_command,
)
from invaris.adapters.ruff import RUFF_CONFIG_FILES, run_ruff_format, run_ruff_lint
from invaris.adapters.tach import run_tach
from invaris.adapters.typecheck import run_typecheck
from invaris.contract import CONTRACT_REL_PATH, Contract
from invaris.evidence.schema import StaticCheckCacheEntry
from invaris.evidence.store import EvidenceDB
from invaris.head_baseline import (
    HeadStaticBaselineResult,
    _HeadWorktree,
    run_head_static_baseline,
)
from invaris.import_graph import bfs, build_import_graph, detect_source_roots
from invaris.integrity import (
    INTEGRITY_CHECK_ID,
    INTEGRITY_VERSION,
    check_integrity,
    is_contract_newly_added,
)
from invaris.primitives import Deadline
from invaris.snapshot import Snapshot, compute_closure_hash, list_repo_files, sha256_file
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_PASS,
    CheckOutcome,
    Finding,
    estimate_tokens,
)

_HEAD_STATIC_ATTRIBUTION_CHECKS = frozenset({"gate0.format", "gate0.lint", "gate0.typecheck"})
_TYPECHECK_CONFIG_FILES = frozenset(
    {"pyproject.toml", "pyrightconfig.json", "mypy.ini", ".mypy.ini", "setup.cfg"}
)


@dataclass
class Gate0Result:
    outcomes: list[CheckOutcome]
    pre_existing: list[tuple[Finding, str]] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    raw_bytes_suppressed: int = 0
    raw_tokens_suppressed: int = 0
    head_static_cache_hits: int = 0
    elapsed_s: float = 0.0
    shared_repo_files: list[str] | None = None
    shared_import_graph: tuple[dict[str, set[str]], dict[str, set[str]]] | None = None
    deleted_py_sources: dict[str, str] = field(default_factory=dict)


def _binary_exists(
    cmd: Sequence[str],
    repo_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    resolved = resolve_command(cmd, env=env, repo_root=repo_root)
    if not resolved:
        return False
    exe = resolved[0]
    if os.path.sep in exe or (os.path.altsep and os.path.altsep in exe):
        return Path(exe).is_file() and os.access(exe, os.X_OK)
    return False


def _cached_tool_version(
    cmd: Sequence[str],
    root: Path,
    db: EvidenceDB,
    env: Mapping[str, str] | None,
) -> str:
    """Cache `<binary> --version` in SQLite keyed by `(resolved_path, mtime_ns, size)`."""
    resolved = resolve_command(cmd, env=env, repo_root=root)
    if not resolved:
        return "unknown"
    exe = resolved[0]
    p = Path(exe)
    if not p.is_file():
        search_path = (
            env.get("PATH") if env is not None and "PATH" in env else os.environ.get("PATH")
        )
        found = shutil.which(exe, path=search_path)
        if found:
            p = Path(found)
    try:
        st = p.stat()
        sig = f"{p.resolve()}:{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return get_tool_version(cmd, root, env=env)
    hit = db.lookup_tool_version_cache(sig)
    if hit is not None:
        return hit
    ver = get_tool_version(cmd, root, env=env)
    if ver != "unknown":
        db.store_tool_version_cache(sig, ver)
    return ver


def _hash_from_precomputed(
    file_hashes: Mapping[str, str],
    cfg_names: Sequence[str],
    extra_tokens: Sequence[str],
) -> str:
    cfg_set = set(cfg_names)
    h = hashlib.sha256()
    for tok in extra_tokens:
        h.update(f"tok:{tok}\0".encode())
    for rel in sorted(file_hashes):
        if rel.endswith((".py", ".pyi")) or rel in cfg_set or Path(rel).name in cfg_set:
            h.update(f"file:{rel}\0{file_hashes[rel]}\n".encode())
    return h.hexdigest()


def _integrity_closure_hash(
    snapshot: Snapshot,
    contract: Contract,
    allow_protected_edits: bool,
    *,
    contract_newly_added: bool,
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
        f"contract_newly_added:{contract_newly_added}",
    ]
    for ch in snapshot.changes:
        tokens.append(f"chg:{ch.status}:{ch.path}:{ch.base_sha256}:{ch.working_sha256}")
    return compute_closure_hash(snapshot.repo_root, (), extra_tokens=tokens)


def _outcome_from_cache(
    check_id: str,
    gate: int,
    cached_row: StaticCheckCacheEntry,
    tool_version: str,
    repo_root: Path,
) -> CheckOutcome:
    findings = [Finding.from_cache_dict(d) for d in cached_row.findings]
    art_rel = cached_row.artifact_path
    raw_bytes = cached_row.raw_bytes
    if not raw_bytes and art_rel:
        art_file = repo_root / art_rel
        if art_file.is_file():
            raw_bytes = art_file.stat().st_size
    raw_tokens = cached_row.raw_tokens if cached_row.raw_tokens else raw_bytes // 4
    return CheckOutcome(
        check_id=check_id,
        gate=gate,
        status=cached_row.status,
        decisive=True,
        cached=True,
        elapsed_ms=0,
        tool_elapsed_ms=0,
        tool_version=tool_version,
        reason=cached_row.reason,
        findings=findings,
        raw_bytes=raw_bytes,
        raw_tokens_est=raw_tokens,
        artifact_path=art_rel,
    )


def gate0_summary_line(outcomes: Sequence[CheckOutcome], gate_verdict: str, sec: float) -> str:
    cached = sum(1 for o in outcomes if o.cached)
    ran = len(outcomes) - cached
    return f"{gate_verdict} (cached: {cached}, ran: {ran}, {sec:.2f}s)"


def run_gate0(
    snapshot: Snapshot,
    contract: Contract,
    db: EvidenceDB,
    run_id: str,
    *,
    allow_protected_edits: bool = False,
    all_gates: bool = False,
    no_cache: bool = False,
    env: Mapping[str, str] | None = None,
    repo_files: Sequence[str] | None = None,
    run_head_static_baseline_fn: Callable[..., HeadStaticBaselineResult] = run_head_static_baseline,
) -> Gate0Result:
    """Execute Gate 0: anti-tamper integrity, static checks, caching, and HEAD error subtraction."""
    root = snapshot.repo_root
    git_root = snapshot.git_root
    gate0_deadline = Deadline.start(contract.budgets.gate0_timeout_s)
    outcomes: list[CheckOutcome] = []
    gaps: list[str] = []
    raw_bytes_suppressed = 0
    raw_tokens_suppressed = 0

    contract_newly_added = is_contract_newly_added(snapshot)
    integ_hash = _integrity_closure_hash(
        snapshot,
        contract,
        allow_protected_edits,
        contract_newly_added=contract_newly_added,
    )
    cached = (
        None
        if no_cache
        else db.lookup_static_check_cache(INTEGRITY_CHECK_ID, integ_hash, INTEGRITY_VERSION)
    )
    if cached is not None:
        integ_outcome = _outcome_from_cache(
            INTEGRITY_CHECK_ID, 0, cached, INTEGRITY_VERSION, db.repo_root
        )
    else:
        integ_outcome = check_integrity(
            snapshot, contract, allow_protected_edits=allow_protected_edits
        )
        integ_text = integ_outcome.raw_output + "\n"
        art_rel, art_bytes = db.write_artifact(run_id, f"{INTEGRITY_CHECK_ID}.json", integ_text)
        art_tokens = estimate_tokens(integ_text)
        integ_outcome.artifact_path = art_rel
        integ_outcome.raw_bytes = art_bytes
        integ_outcome.raw_tokens_est = art_tokens
        db.store_static_check_cache(
            INTEGRITY_CHECK_ID,
            integ_hash,
            INTEGRITY_VERSION,
            status=integ_outcome.status,
            reason=integ_outcome.reason,
            raw_bytes=art_bytes,
            raw_tokens=art_tokens,
            findings=[f.to_cache_dict() for f in integ_outcome.findings],
            artifact_path=art_rel,
        )
    outcomes.append(integ_outcome)

    halt_gate0 = integ_outcome.status == CHECK_FAIL and not all_gates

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

    gate0_pre_existing: list[tuple[Finding, str]] = []
    head_static_cache_hits = 0
    shared_repo_files: list[str] | None = None
    shared_import_graph: tuple[dict[str, set[str]], dict[str, set[str]]] | None = None
    deleted_py_sources: dict[str, str] = {
        ch.path: ch.base_content or ""
        for ch in snapshot.changes
        if ch.status == "D" and ch.path.endswith((".py", ".pyi"))
    }
    if not halt_gate0:
        all_cfg = {name for _, _, _, cnames in static_specs for name in cnames}
        shared_repo_files = list(repo_files) if repo_files is not None else list_repo_files(root)
        file_hashes: dict[str, str] = {}
        for rel in shared_repo_files:
            if rel.endswith((".py", ".pyi")) or rel in all_cfg or Path(rel).name in all_cfg:
                file_hashes[rel] = sha256_file(root / rel) or "MISSING"

        changed_set = set(snapshot.changed_paths)
        changed_py = [p for p in snapshot.changed_paths if p.endswith((".py", ".pyi"))]
        ruff_cfg_edited = any(
            p in RUFF_CONFIG_FILES or Path(p).name in RUFF_CONFIG_FILES for p in changed_set
        )
        format_target_files: list[str] | None = (
            sorted(p for p in changed_py if (root / p).is_file())
            if (changed_set and not ruff_cfg_edited)
            else None
        )
        typecheck_affected: set[str] | None = set() if not changed_set else None
        if changed_set and not any(
            p in _TYPECHECK_CONFIG_FILES or Path(p).name in _TYPECHECK_CONFIG_FILES
            for p in changed_set
        ):
            shared_import_graph = build_import_graph(
                root, shared_repo_files, extra_sources=deleted_py_sources
            )
            all_py_union = sorted(
                {f for f in shared_repo_files if f.endswith((".py", ".pyi"))}
                | set(deleted_py_sources)
            )
            source_roots, package_dirs = detect_source_roots(root, all_py_union)
            source_root_set = set(source_roots)
            all_resolvable = True
            for p in changed_py:
                parent = Path(p).parent.parts
                if (
                    parent
                    and parent != (".",)
                    and parent not in package_dirs
                    and parent not in source_root_set
                    and parent[0] != "tests"
                ):
                    all_resolvable = False
                    break
            if all_resolvable:
                typecheck_affected = bfs(changed_py, shared_import_graph[1]) | changed_set

        head_static_wt: _HeadWorktree | None = None
        try:
            for check_id, cmd, adapter_fn, cfg_names in static_specs:
                if cmd is None:
                    continue
                bin_ok = _binary_exists(cmd, repo_root=root, env=env)
                tool_ver = _cached_tool_version(cmd, root, db, env) if bin_ok else "missing"
                extra_tokens: list[str] = [check_id, *cmd]
                if check_id == "gate0.format":
                    if format_target_files is not None:
                        extra_tokens.extend(["scope:files", *format_target_files])
                    else:
                        extra_tokens.append("scope:full")
                closure_h = _hash_from_precomputed(
                    file_hashes, cfg_names, extra_tokens=extra_tokens
                )
                cached = (
                    None
                    if (no_cache or not bin_ok)
                    else db.lookup_static_check_cache(check_id, closure_h, tool_ver)
                )
                if (
                    cached is None
                    and check_id == "gate0.format"
                    and format_target_files is not None
                    and not no_cache
                    and bin_ok
                ):
                    full_h = _hash_from_precomputed(
                        file_hashes, cfg_names, extra_tokens=[check_id, *cmd, "scope:full"]
                    )
                    full_hit = db.lookup_static_check_cache(check_id, full_h, tool_ver)
                    if full_hit is not None and full_hit.status == CHECK_PASS:
                        cached = full_hit
                if cached is not None:
                    out = _outcome_from_cache(check_id, 0, cached, tool_ver, db.repo_root)
                    raw_bytes_suppressed += out.raw_bytes
                    raw_tokens_suppressed += out.raw_tokens_est
                else:
                    if gate0_deadline.expired():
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
                        remaining = gate0_deadline.remaining_s()
                        if check_id == "gate0.format" and bin_ok:
                            out = run_ruff_format(
                                cmd,
                                root,
                                remaining,
                                env=env,
                                target_files=format_target_files,
                                tool_version=tool_ver,
                            )
                        else:
                            out = adapter_fn(cmd, root, remaining, env=env, tool_version=tool_ver)

                    art_text = (
                        out.raw_output
                        if out.raw_output
                        else f"[{check_id}] {out.status}: {out.reason}\n"
                    )
                    art_rel, art_bytes = db.write_artifact(run_id, f"{check_id}.log", art_text)
                    art_tokens = estimate_tokens(art_text)
                    out.artifact_path = art_rel
                    out.raw_bytes = art_bytes
                    out.raw_tokens_est = art_tokens
                    raw_bytes_suppressed += art_bytes
                    raw_tokens_suppressed += art_tokens

                    if out.status in (CHECK_PASS, CHECK_FAIL):
                        db.store_static_check_cache(
                            check_id,
                            closure_h,
                            out.tool_version or tool_ver,
                            status=out.status,
                            reason=out.reason,
                            raw_bytes=art_bytes,
                            raw_tokens=art_tokens,
                            findings=[f.to_cache_dict() for f in out.findings],
                            artifact_path=art_rel,
                        )

                onboarding_cfgs = (
                    {CONTRACT_REL_PATH.as_posix(), "tach.toml"} if contract_newly_added else set()
                )
                tool_cfg_set = set(cfg_names) - onboarding_cfgs
                cfg_edited = any(
                    p in tool_cfg_set or Path(p).name in tool_cfg_set for p in changed_set
                )
                moved_count = 0
                if out.status == CHECK_FAIL and not cfg_edited:
                    affected = typecheck_affected if check_id == "gate0.typecheck" else changed_set
                    if affected is not None:
                        kept: list[Finding] = []
                        moved: list[Finding] = []
                        for f in out.findings:
                            if not f.file_path or f.file_path in affected:
                                kept.append(f)
                            else:
                                f.attribution = "pre_existing"
                                if contract.gate1.fail_on_pre_existing:
                                    kept.append(f)
                                else:
                                    moved.append(f)
                        if moved:
                            moved_count += len(moved)
                            for mf in moved:
                                gate0_pre_existing.append((mf, out.artifact_path))
                            out.findings = kept
                            if not kept:
                                out.status = CHECK_PASS
                                out.reason = (
                                    f"clean on patch ({moved_count} pre-existing "
                                    "in untouched files)"
                                )

                if (
                    changed_set
                    and snapshot.base_sha
                    and check_id in _HEAD_STATIC_ATTRIBUTION_CHECKS
                    and out.status == CHECK_FAIL
                    and not cfg_edited
                    and any(
                        f.file_path and f.attribution == "patch_introduced" for f in out.findings
                    )
                ):
                    if head_static_wt is None:
                        head_static_wt = _HeadWorktree(
                            git_root, snapshot.base_sha, prefix="head-g0"
                        )
                    head_rem = gate0_deadline.remaining_s()
                    head_res = run_head_static_baseline_fn(
                        git_root,
                        snapshot.base_sha,
                        check_id,
                        cmd,
                        adapter_fn,
                        head_rem,
                        tool_version=out.tool_version or tool_ver,
                        db=db,
                        no_cache=no_cache,
                        env=env,
                        worktree=head_static_wt,
                    )
                    out.tool_elapsed_ms += head_res.tool_elapsed_ms
                    out.elapsed_ms += head_res.elapsed_ms
                    if head_res.cached:
                        head_static_cache_hits += 1
                    if head_res.counts is None:
                        if head_res.error:
                            gaps.append(
                                f"head_static_baseline_unavailable ({check_id}): {head_res.error}"
                            )
                    else:
                        remaining_head = Counter(head_res.counts)
                        kept_h: list[Finding] = []
                        moved_h: list[Finding] = []
                        for f in out.findings:
                            if f.file_path and f.attribution == "patch_introduced":
                                key = (f.file_path, f.rule, f.summary)
                                if remaining_head.get(key, 0) > 0:
                                    remaining_head[key] -= 1
                                    f.attribution = "pre_existing"
                                    if contract.gate1.fail_on_pre_existing:
                                        kept_h.append(f)
                                    else:
                                        moved_h.append(f)
                                    continue
                            kept_h.append(f)
                        out.findings = kept_h
                        if moved_h:
                            moved_count += len(moved_h)
                            for mf in moved_h:
                                gate0_pre_existing.append((mf, out.artifact_path))
                            if not kept_h:
                                out.status = CHECK_PASS
                                out.reason = f"clean on patch ({moved_count} pre-existing at base)"

                outcomes.append(out)
        finally:
            if head_static_wt is not None:
                head_static_wt.close()

    return Gate0Result(
        outcomes=outcomes,
        pre_existing=gate0_pre_existing,
        gaps=gaps,
        raw_bytes_suppressed=raw_bytes_suppressed,
        raw_tokens_suppressed=raw_tokens_suppressed,
        head_static_cache_hits=head_static_cache_hits,
        elapsed_s=gate0_deadline.elapsed_s(),
        shared_repo_files=shared_repo_files,
        shared_import_graph=shared_import_graph,
        deleted_py_sources=deleted_py_sources,
    )
