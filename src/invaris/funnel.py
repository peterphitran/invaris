"""Fail-fast verification orchestrator across Gates 0, 1, and 2."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import time
from collections import Counter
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
from invaris.adapters.ruff import RUFF_CONFIG_FILES, run_ruff_format, run_ruff_lint
from invaris.adapters.tach import run_tach
from invaris.adapters.typecheck import run_typecheck
from invaris.base_probe import run_gate1_base_probe
from invaris.contract import CONTRACT_REL_PATH, Contract, ContractError, load_contract
from invaris.evidence_db import EvidenceDB, EvidenceDBError
from invaris.head_baseline import _HeadWorktree, run_head_static_baseline
from invaris.import_graph import bfs, build_import_graph, detect_source_roots
from invaris.integrity import (
    INTEGRITY_CHECK_ID,
    INTEGRITY_VERSION,
    check_integrity,
    is_contract_newly_added,
)
from invaris.mutator import Gate2Result, run_gate2
from invaris.snapshot import (
    Snapshot,
    SnapshotError,
    capture_snapshot,
    compute_closure_hash,
    list_repo_files,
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
    estimate_tokens,
)

MAX_INLINE_FINDINGS = 5
MAX_INLINE_SURVIVING_MUTANTS = 25
PHASE_TO_MAX_GATE: dict[str, int] = {
    "iterate": 1,
    "final": 2,
}
VALID_PHASES: tuple[str, ...] = tuple(PHASE_TO_MAX_GATE)
_HEAD_STATIC_ATTRIBUTION_CHECKS = frozenset({"gate0.typecheck", "gate0.lint"})
_TYPECHECK_CONFIG_FILES = frozenset(
    {"pyproject.toml", "pyrightconfig.json", "mypy.ini", ".mypy.ini", "setup.cfg"}
)


def resolve_max_gate(max_gate: int | None = None, phase: str | None = None) -> int:
    """Resolve effective `max_gate` from optional `max_gate` and two-phase `phase`."""
    phase_gate: int | None = None
    if phase is not None:
        if not isinstance(phase, str) or phase not in PHASE_TO_MAX_GATE:
            raise ValueError(f"`phase` must be one of {VALID_PHASES}")
        phase_gate = PHASE_TO_MAX_GATE[phase]

    if max_gate is not None:
        if isinstance(max_gate, bool) or not isinstance(max_gate, int) or max_gate not in (0, 1, 2):
            raise ValueError("`max_gate` must be 0, 1, or 2")
        if phase_gate is not None and phase_gate != max_gate:
            raise ValueError(
                f"conflicting `phase={phase!r}` (max_gate={phase_gate}) and `max_gate={max_gate}`"
            )
        return max_gate

    if phase_gate is not None:
        return phase_gate
    return 2


def _select_inline_findings(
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


def _new_run_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    return f"run_{stamp}_{secrets.token_hex(2)}"


def _estimate_tokens(payload: dict) -> int:
    text = json.dumps(payload, separators=(",", ":"))
    return estimate_tokens(text)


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
    hit = db.lookup_cache("tool.version", sig, "v1")
    if hit is not None and isinstance(hit["summary"].get("version"), str):
        return str(hit["summary"]["version"])
    ver = get_tool_version(cmd, root, env=env)
    if ver != "unknown":
        db.store_cache("tool.version", sig, "v1", CHECK_PASS, {"version": ver}, "")
    return ver


def _hash_from_precomputed(
    file_hashes: Mapping[str, str],
    cfg_names: Sequence[str],
    extra_tokens: Sequence[str],
) -> str:
    import hashlib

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
    raw_tokens = int(summary.get("raw_tokens", raw_bytes // 4))
    return CheckOutcome(
        check_id=check_id,
        gate=gate,
        status=cached_row["status"],
        decisive=True,
        cached=True,
        elapsed_ms=0,
        tool_elapsed_ms=0,
        tool_version=tool_version,
        reason=str(summary.get("reason", "cached")),
        findings=findings,
        raw_bytes=raw_bytes,
        raw_tokens_est=raw_tokens,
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


def verify_patch(
    repo_root: Path,
    *,
    base_ref: str = "HEAD",
    max_gate: int | None = None,
    phase: str | None = None,
    target_paths: Sequence[str] | None = None,
    allow_protected_edits: bool = False,
    all_gates: bool = False,
    no_cache: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict:
    """Run the fail-fast verification funnel and return a compact structured verdict dict."""
    t_start = time.monotonic()
    effective_max_gate = resolve_max_gate(max_gate=max_gate, phase=phase)
    root = repo_root.resolve()
    run_id = _new_run_id()

    try:
        contract = load_contract(root)
    except ContractError as exc:
        elapsed_ms = int((time.monotonic() - t_start) * 1000)
        invaris_exists = (root / ".invaris").is_dir()
        if invaris_exists:
            try:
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
            except EvidenceDBError:
                pass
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
        try:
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
        except EvidenceDBError:
            return _error_verdict(
                run_id=run_id,
                base_sha="",
                candidate_hash="",
                rule="snapshot_error",
                summary=str(exc),
                elapsed_ms=elapsed_ms,
            )

    outcomes: list[CheckOutcome] = []
    gaps: list[str] = []
    raw_bytes_suppressed = 0
    raw_tokens_suppressed = 0
    t_gate0 = time.monotonic()
    gate0_deadline = t_gate0 + contract.budgets.gate0_timeout_s

    try:
        db = EvidenceDB(root)
    except EvidenceDBError as exc:
        elapsed_ms = int((time.monotonic() - t_start) * 1000)
        return _error_verdict(
            run_id=run_id,
            base_sha=snapshot.base_sha,
            candidate_hash=snapshot.candidate_hash,
            rule="evidence_db_error",
            summary=str(exc),
            elapsed_ms=elapsed_ms,
        )

    with db:
        contract_newly_added = is_contract_newly_added(snapshot)
        integ_hash = _integrity_closure_hash(
            snapshot,
            contract,
            allow_protected_edits,
            contract_newly_added=contract_newly_added,
        )
        cached = (
            None if no_cache else db.lookup_cache(INTEGRITY_CHECK_ID, integ_hash, INTEGRITY_VERSION)
        )
        if cached is not None:
            integ_outcome = _outcome_from_cache(
                INTEGRITY_CHECK_ID, 0, cached, INTEGRITY_VERSION, root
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
            db.store_cache(
                INTEGRITY_CHECK_ID,
                integ_hash,
                INTEGRITY_VERSION,
                integ_outcome.status,
                {
                    "reason": integ_outcome.reason,
                    "raw_bytes": art_bytes,
                    "raw_tokens": art_tokens,
                    "findings": [f.to_cache_dict() for f in integ_outcome.findings],
                },
                art_rel,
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
            shared_repo_files = list_repo_files(root)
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
                        else db.lookup_cache(check_id, closure_h, tool_ver)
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
                        full_hit = db.lookup_cache(check_id, full_h, tool_ver)
                        if full_hit is not None and full_hit["status"] == CHECK_PASS:
                            cached = full_hit
                    if cached is not None:
                        out = _outcome_from_cache(check_id, 0, cached, tool_ver, root)
                        raw_bytes_suppressed += out.raw_bytes
                        raw_tokens_suppressed += out.raw_tokens_est
                    else:
                        remaining = gate0_deadline - time.monotonic()
                        if remaining <= 0.0:
                            empty_res = CommandResult(
                                command=list(cmd),
                                returncode=None,
                                stdout="",
                                stderr="",
                                elapsed_ms=0,
                                timed_out=True,
                                error=(
                                    f"gate0 budget ({contract.budgets.gate0_timeout_s}s) exhausted"
                                ),
                            )
                            out = inconclusive_outcome(
                                check_id,
                                0,
                                "timeout",
                                empty_res.error,
                                empty_res,
                                tool_version=tool_ver,
                            )
                        elif check_id == "gate0.format" and bin_ok:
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
                            db.store_cache(
                                check_id,
                                closure_h,
                                out.tool_version or tool_ver,
                                out.status,
                                {
                                    "reason": out.reason,
                                    "raw_bytes": art_bytes,
                                    "raw_tokens": art_tokens,
                                    "findings": [f.to_cache_dict() for f in out.findings],
                                },
                                art_rel,
                            )

                    onboarding_cfgs = (
                        {CONTRACT_REL_PATH.as_posix(), "tach.toml"}
                        if contract_newly_added
                        else set()
                    )
                    tool_cfg_set = set(cfg_names) - onboarding_cfgs
                    cfg_edited = any(
                        p in tool_cfg_set or Path(p).name in tool_cfg_set for p in changed_set
                    )
                    moved_count = 0
                    if out.status == CHECK_FAIL and not cfg_edited:
                        affected = (
                            typecheck_affected if check_id == "gate0.typecheck" else changed_set
                        )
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
                                        f"in untouched files)"
                                    )

                    if (
                        changed_set
                        and snapshot.base_sha
                        and check_id in _HEAD_STATIC_ATTRIBUTION_CHECKS
                        and out.status == CHECK_FAIL
                        and not cfg_edited
                        and any(
                            f.file_path and f.attribution == "patch_introduced"
                            for f in out.findings
                        )
                    ):
                        if head_static_wt is None:
                            head_static_wt = _HeadWorktree(
                                root, snapshot.base_sha, prefix="head-g0"
                            )
                        head_rem = max(0.0, gate0_deadline - time.monotonic())
                        head_res = run_head_static_baseline(
                            root,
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
                                    f"head_static_baseline_unavailable ({check_id}): "
                                    f"{head_res.error}"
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
                                    out.reason = (
                                        f"clean on patch ({moved_count} pre-existing at HEAD)"
                                    )

                    outcomes.append(out)
            finally:
                if head_static_wt is not None:
                    head_static_wt.close()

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

        g1_verdict = PASS
        should_run_gate1 = effective_max_gate >= 1 and (gate0_verdict == PASS or all_gates)
        if should_run_gate1:
            if shared_repo_files is None:
                shared_repo_files = list_repo_files(root)
            if shared_import_graph is None:
                shared_import_graph = build_import_graph(
                    root, shared_repo_files, extra_sources=deleted_py_sources
                )
            stopped_at_gate = 1
            g1_result = run_gate1(
                snapshot,
                contract,
                db,
                run_id,
                no_cache=no_cache,
                env=env,
                repo_files=shared_repo_files,
                import_graph=shared_import_graph,
            )
            g1_verdict, _g1_reason = aggregate_verdict(g1_result.outcomes)
            if g1_verdict == PASS and contract.gate1.new_test_base_probe != "off":
                run_gate1_base_probe(
                    snapshot,
                    contract,
                    db,
                    run_id,
                    g1_result,
                    no_cache=no_cache,
                    env=env,
                )
                g1_verdict, _g1_reason = aggregate_verdict(g1_result.outcomes)
            gates["gate1_behavior_coverage"] = g1_result.summary_line(g1_verdict)
            all_outcomes.extend(g1_result.outcomes)
            pre_existing_objs.extend(g1_result.pre_existing_findings)
            gaps.extend(g1_result.gaps)
            raw_bytes_suppressed += g1_result.raw_bytes_suppressed
            raw_tokens_suppressed += g1_result.raw_tokens_est

        g2_result: Gate2Result | None = None
        should_run_gate2 = effective_max_gate >= 2 and (
            (gate0_verdict == PASS and g1_verdict == PASS) or all_gates
        )
        if should_run_gate2:
            if shared_repo_files is None:
                shared_repo_files = list_repo_files(root)
            if shared_import_graph is None:
                shared_import_graph = build_import_graph(
                    root, shared_repo_files, extra_sources=deleted_py_sources
                )
            g2_result = run_gate2(
                snapshot,
                contract,
                db,
                run_id,
                target_paths=target_paths,
                no_cache=no_cache,
                env=env,
                repo_files=shared_repo_files,
                import_graph=shared_import_graph,
                known_counts_by_file=(
                    g1_result.collected_counts_by_file if g1_result is not None else None
                ),
                pytest_version=(g1_result.pytest_version if g1_result is not None else ""),
            )
            if g2_result.skipped:
                gates["gate2_diff_mutation"] = g2_result.summary_line(PASS)
            else:
                stopped_at_gate = 2
                if any(o.decisive for o in g2_result.outcomes):
                    g2_verdict, _g2_reason = aggregate_verdict(g2_result.outcomes)
                elif all(o.status == CHECK_PASS for o in g2_result.outcomes):
                    g2_verdict = PASS
                else:
                    g2_verdict = INCONCLUSIVE
                gates["gate2_diff_mutation"] = g2_result.summary_line(g2_verdict)
                all_outcomes.extend(g2_result.outcomes)
                gaps.extend(g2_result.gaps)
                raw_bytes_suppressed += g2_result.raw_bytes_suppressed
                raw_tokens_suppressed += g2_result.raw_tokens_est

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

        selected_findings = _select_inline_findings(all_findings)
        inline_findings = [f.to_compact_dict() for f, _ in selected_findings]
        if len(all_findings) > len(selected_findings):
            omitted = len(all_findings) - len(selected_findings)
            gaps.append(
                f"{omitted} additional finding(s) persisted in .invaris/evidence.db "
                f"(run_id={run_id})."
            )
        inline_pre_existing = [
            f.to_compact_dict() for f, _ in pre_existing_records[:MAX_INLINE_FINDINGS]
        ]

        cache_hits = (
            gate0_cache_hits
            + head_static_cache_hits
            + (g1_result.cache_hits if g1_result is not None else 0)
            + (g2_result.cache_hits if g2_result is not None else 0)
        )
        tests_skipped = g1_result.tests_skipped_by_impact_or_cache if g1_result is not None else 0
        mutants_cached = g2_result.mutants_cached if g2_result is not None else 0
        elapsed_ms = int((time.monotonic() - t_start) * 1000)
        tool_elapsed_ms = min(
            elapsed_ms,
            sum(o.tool_elapsed_ms for o in outcomes)
            + (g1_result.tool_elapsed_ms if g1_result is not None else 0)
            + (g2_result.tool_elapsed_ms if g2_result is not None else 0),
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
        elif verdict != PASS and any(f.get("kind") == "surviving_mutant" for f in inline_findings):
            payload["next_step"] = (
                "Address all reported surviving mutants in one batched test edit, "
                "then re-run `invaris verify --phase final --json` (or `--max-gate 2`)."
            )
        toks = _estimate_tokens(payload)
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
