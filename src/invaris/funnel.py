"""Fail-fast verification orchestrator across Gates 0, 1, and 2."""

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
from invaris.adapters.ruff import RUFF_CONFIG_FILES, run_ruff_format, run_ruff_lint
from invaris.adapters.tach import run_tach
from invaris.adapters.typecheck import run_typecheck
from invaris.contract import (
    CONTRACT_REL_PATH,
    Contract,
    ContractError,
    load_contract,
    matches_any_glob,
    resolve_repo_python,
)
from invaris.evidence_db import EvidenceDB
from invaris.head_baseline import probe_new_tests_on_base
from invaris.import_graph import bfs, build_import_graph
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
    CHECK_INCONCLUSIVE,
    CHECK_PASS,
    INCONCLUSIVE,
    PASS,
    CheckOutcome,
    Finding,
    aggregate_verdict,
    estimate_tokens,
    format_tautological_gap,
    make_tautological_finding,
)

MAX_INLINE_FINDINGS = 5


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


def _derive_test_dirs(contract: Contract) -> list[str]:
    """Extract literal leading directory prefixes from `protected_test_globs`."""
    dirs: set[str] = set()
    for pat in contract.integrity.protected_test_globs:
        norm = pat.replace("\\", "/").lstrip("./")
        parts: list[str] = []
        for part in norm.split("/"):
            if any(ch in part for ch in ("*", "?", "[")):
                break
            if part:
                parts.append(part)
        if parts and parts[0] != "src":
            dirs.add("/".join(parts))
    return sorted(dirs)


def _is_under_test_dir(rel_path: str, test_dirs: Sequence[str]) -> bool:
    return any(rel_path == d or rel_path.startswith(f"{d}/") for d in test_dirs if d and d != ".")


def _classify_probe_paths(
    snapshot: Snapshot,
    contract: Contract,
    collected_by_file: Mapping[str, list[str]],
) -> tuple[list[str], list[str], list[str]]:
    """Return `(changed_prod_paths, changed_test_paths, overlay_paths)` from `snapshot`."""
    root = snapshot.repo_root
    collected_files = set(collected_by_file.keys())
    test_dirs = _derive_test_dirs(contract)

    changed_prod: list[str] = []
    changed_tests: list[str] = []
    overlay: list[str] = []

    for ch in snapshot.changes:
        rel = ch.path
        exists_working = ch.status != "D" and (root / rel).is_file()
        in_collected = rel in collected_files
        matches_test_glob = matches_any_glob(rel, contract.integrity.protected_test_globs)
        is_conftest = Path(rel).name == "conftest.py"
        in_test_dir = _is_under_test_dir(rel, test_dirs)

        if (
            exists_working
            and rel.endswith(".py")
            and (
                in_collected
                or (
                    matches_test_glob
                    and not is_conftest
                    and (Path(rel).name.startswith("test_") or Path(rel).name.endswith("_test.py"))
                )
            )
        ):
            changed_tests.append(rel)

        if exists_working and (in_collected or matches_test_glob or is_conftest or in_test_dir):
            overlay.append(rel)

        if (
            rel.startswith(".invaris/")
            or in_collected
            or matches_test_glob
            or is_conftest
            or in_test_dir
        ):
            continue
        if rel.endswith((".py", ".pyi")) or (
            rel.startswith("src/") and not rel.endswith((".md", ".rst", ".txt"))
        ):
            changed_prod.append(rel)

    return sorted(set(changed_prod)), sorted(set(changed_tests)), sorted(set(overlay))


def _run_gate1_base_probe(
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

    changed_prod, changed_tests, overlay_paths = _classify_probe_paths(
        snapshot, contract, g1_result.collected_by_file
    )
    if not changed_prod or not changed_tests:
        return

    candidate_nodeids = [
        nid for tf in changed_tests for nid in g1_result.collected_by_file.get(tf, ())
    ]
    if not candidate_nodeids:
        return

    changes_by_path = {ch.path: ch for ch in snapshot.changes}
    remaining = max(0.5, contract.budgets.gate1_timeout_s - (g1_result.elapsed_ms / 1000.0))
    log_rel_hint = f".invaris/runs/{run_id}/gate1.base_probe.log"

    probe_res = probe_new_tests_on_base(
        snapshot.repo_root,
        snapshot.base_sha,
        changed_tests,
        overlay_paths,
        changes_by_path,
        candidate_nodeids,
        g1_result.python_exe or resolve_repo_python(snapshot.repo_root, contract),
        remaining,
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

    n = len(probe_res.target_nodeids)
    cache_tag = "/cached" if probe_res.cached else ""

    if probe_res.status == "skipped":
        g1_result.base_probe_summary = "skipped"
        return

    if probe_res.status == "discriminating":
        g1_result.base_probe_summary = f"pass{cache_tag} ({n})"
        g1_result.outcomes.append(
            CheckOutcome(
                check_id="gate1.base_probe",
                gate=1,
                status=CHECK_PASS,
                decisive=(mode == "strict"),
                cached=probe_res.cached,
                elapsed_ms=probe_res.elapsed_ms,
                tool_elapsed_ms=probe_res.tool_elapsed_ms,
                tool_version=g1_result.tool_version,
                reason=probe_res.reason,
                artifact_path=log_art,
            )
        )
        return

    if probe_res.status == "tautological_new_tests":
        if mode == "advisory":
            g1_result.base_probe_summary = f"advisory_gap{cache_tag} ({n})"
            g1_result.gaps.append(
                format_tautological_gap(snapshot.base_sha, probe_res.target_nodeids)
            )
            g1_result.outcomes.append(
                CheckOutcome(
                    check_id="gate1.base_probe",
                    gate=1,
                    status=CHECK_FAIL,
                    decisive=False,
                    cached=probe_res.cached,
                    elapsed_ms=probe_res.elapsed_ms,
                    tool_elapsed_ms=probe_res.tool_elapsed_ms,
                    tool_version=g1_result.tool_version,
                    reason=probe_res.reason,
                    artifact_path=log_art,
                )
            )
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
                "minimal_command": finding.minimal_cmd,
                "longrepr_sample": probe_res.raw_output[:4000],
            }
        ]
        details_art, _det_bytes = db.write_artifact(
            run_id, "gate1.base_probe.json", json.dumps(detail_records, indent=2) + "\n"
        )
        g1_result.outcomes.append(
            CheckOutcome(
                check_id="gate1.base_probe",
                gate=1,
                status=CHECK_FAIL,
                decisive=True,
                cached=probe_res.cached,
                elapsed_ms=probe_res.elapsed_ms,
                tool_elapsed_ms=probe_res.tool_elapsed_ms,
                tool_version=g1_result.tool_version,
                reason=probe_res.reason,
                findings=[finding],
                artifact_path=details_art,
            )
        )
        return

    g1_result.base_probe_summary = "inconclusive"
    g1_result.gaps.append(f"base_probe_inconclusive: {probe_res.reason[:200]}")
    inc_finding = Finding(
        gate=1,
        kind="tool_error",
        attribution="environment",
        location="",
        rule=probe_res.error_rule or "base_probe_error",
        summary=probe_res.reason[:240],
    )
    g1_result.outcomes.append(
        CheckOutcome(
            check_id="gate1.base_probe",
            gate=1,
            status=CHECK_INCONCLUSIVE,
            decisive=True,
            cached=False,
            elapsed_ms=probe_res.elapsed_ms,
            tool_elapsed_ms=probe_res.tool_elapsed_ms,
            tool_version=g1_result.tool_version,
            reason=probe_res.reason,
            findings=[inc_finding],
            artifact_path=log_art,
        )
    )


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
    # Count ONLY raw stdout/stderr from verification tools that an agent would otherwise read
    # in a raw verification loop (never pad with internal JSON artifacts or git diff).
    raw_bytes_suppressed = 0
    raw_tokens_suppressed = 0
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

        gate0_pre_existing: list[tuple[Finding, str]] = []
        shared_repo_files: list[str] | None = None
        shared_import_graph: tuple[dict[str, set[str]], dict[str, set[str]]] | None = None
        if not halt_gate0:
            # Precompute repo file hashes and import graph ONCE for all Gate 0/1/2 checks.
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
            typecheck_affected: set[str] | None = None
            if changed_set and not (
                changed_set
                & {"pyproject.toml", "pyrightconfig.json", "mypy.ini", ".mypy.ini", "setup.cfg"}
            ):
                shared_import_graph = build_import_graph(root, shared_repo_files)
                typecheck_affected = bfs(changed_py, shared_import_graph[1]) | changed_set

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
                    elif check_id == "gate0.format" and bin_ok:
                        out = run_ruff_format(
                            cmd,
                            root,
                            remaining,
                            env=env,
                            target_files=format_target_files,
                        )
                    else:
                        out = adapter_fn(cmd, root, remaining, env=env)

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

                # Brownfield safety: when verifying a non-empty patch whose tool configs were not
                # edited, static errors strictly in unrelated untouched files are pre-existing.
                tool_cfg_set = set(cfg_names) - (
                    {CONTRACT_REL_PATH.as_posix()} if is_contract_newly_added(snapshot) else set()
                )
                cfg_edited = bool(changed_set & tool_cfg_set)
                if (
                    out.status == CHECK_FAIL
                    and changed_set
                    and not cfg_edited
                    and not contract.gate1.fail_on_pre_existing
                ):
                    affected = typecheck_affected if check_id == "gate0.typecheck" else changed_set
                    if affected is not None:
                        kept: list[Finding] = []
                        moved: list[Finding] = []
                        for f in out.findings:
                            if not f.file_path or f.file_path in affected:
                                kept.append(f)
                            else:
                                f.attribution = "pre_existing"
                                moved.append(f)
                        if moved:
                            for mf in moved:
                                gate0_pre_existing.append((mf, out.artifact_path))
                            out.findings = kept
                            if not kept:
                                out.status = CHECK_PASS
                                out.reason = (
                                    f"clean on patch ({len(moved)} pre-existing in untouched files)"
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
            if shared_repo_files is None:
                shared_repo_files = list_repo_files(root)
            if shared_import_graph is None:
                shared_import_graph = build_import_graph(root, shared_repo_files)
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
                _run_gate1_base_probe(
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

        # --- Gate 2: Diff-scoped AST mutation on eligible high/medium changed hunks ---
        g2_result: Gate2Result | None = None
        should_run_gate2 = max_gate >= 2 and (
            (gate0_verdict == PASS and g1_verdict == PASS) or all_gates
        )
        if should_run_gate2:
            if shared_repo_files is None:
                shared_repo_files = list_repo_files(root)
            if shared_import_graph is None:
                shared_import_graph = build_import_graph(root, shared_repo_files)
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
                g2_verdict, _g2_reason = aggregate_verdict(g2_result.outcomes)
                gates["gate2_diff_mutation"] = g2_result.summary_line(g2_verdict)
                all_outcomes.extend(g2_result.outcomes)
                gaps.extend(g2_result.gaps)
                raw_bytes_suppressed += g2_result.raw_bytes_suppressed
                raw_tokens_suppressed += g2_result.raw_tokens_est

        verdict, _reason = aggregate_verdict(all_outcomes)

        # Assign sequential finding IDs and reproducer commands; persist all to SQLite.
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
