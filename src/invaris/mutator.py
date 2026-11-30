"""Gate 2 diff-scoped AST mutator executed inside isolated working-tree mirrors.

Copies the working tree (excluding `.git`, `.venv`, `.invaris`, and cache dirs) into one
temporary mirror per concurrent worker slot, runs an unmutated baseline check first, applies one
AST mutant at a time inside each worker's mirror (restoring original bytes between mutants), and
runs impacted tests with `-x`. Removes all temporary mirrors in `finally`.

Concurrency telemetry:
  `elapsed_ms` measures end-to-end Gate 2 wall-clock time. `tool_elapsed_ms` measures the
  non-overlapping wall-clock union of `[start, end]` intervals while at least one tool subprocess
  runs across the worker pool (reducing to summed subprocess time when `gate2.max_workers == 1`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from invaris.adapters.base import run_command
from invaris.ast_mutator import MutantSpec, generate_mutants
from invaris.contract import Contract, matches_any_glob, resolve_repo_python, strip_dot_slash
from invaris.evidence_db import EvidenceDB
from invaris.import_graph import PYTEST_CONFIG_FILES, bfs, build_import_graph, conftest_chain
from invaris.pytest_targets import (
    PytestTargetPlan,
    assert_safe_pytest_argv,
    build_pytest_env,
    build_pytest_target_plan,
)
from invaris.snapshot import (
    FileChange,
    Snapshot,
    changed_line_numbers,
    list_repo_files,
    sha256_bytes,
    sha256_file,
)
from invaris.test_ast_diff import (
    TestFileAstFingerprint,
    compute_test_file_ast_fingerprint,
    extract_nodeid_ast_hash,
)
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_INCONCLUSIVE,
    CHECK_PASS,
    CheckOutcome,
    Finding,
    estimate_tokens,
    make_root_cause_hash,
)

MUTATOR_VERSION = "invaris-mutator/1"

_GATE2_PYTEST_BASE_FLAGS = (
    "-x",
    "-q",
    "--no-header",
    "-rfE",
    "--tb=no",
    "-p",
    "no:cacheprovider",
    "-p",
    "no:tach",
)

_SHORT_SUMMARY_HEADER_RE = re.compile(r"^=+\s+short test summary info\s+=+$", re.IGNORECASE)

_MIRROR_IGNORE_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        ".invaris",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".tox",
        ".nox",
        ".eggs",
        "build",
        "dist",
    }
)


@dataclass
class Gate2Result:
    outcomes: list[CheckOutcome]
    skipped: bool = False
    skip_reason: str = ""
    killed: int = 0
    survived: int = 0
    timeouts: int = 0
    unevaluated: int = 0
    errors: int = 0
    cached_files: int = 0
    mutants_cached: int = 0
    cache_hits: int = 0
    gaps: list[str] = field(default_factory=list)
    raw_bytes_suppressed: int = 0
    raw_tokens_est: int = 0
    elapsed_ms: int = 0
    tool_elapsed_ms: int = 0
    mutants_artifact_path: str = ""

    def summary_line(self, gate_verdict: str) -> str:
        if self.skipped:
            return f"SKIPPED ({self.skip_reason})"
        sec = self.elapsed_ms / 1000.0
        parts = [
            f"killed: {self.killed}",
            f"survived: {self.survived}",
            f"timeout: {self.timeouts}",
        ]
        if self.unevaluated:
            parts.append(f"unevaluated: {self.unevaluated}")
        if self.mutants_cached:
            parts.append(f"mutants_cached: {self.mutants_cached}")
        if self.cached_files:
            parts.append(f"cached_files: {self.cached_files}")
        parts.append(f"{sec:.2f}s")
        return f"{gate_verdict} ({', '.join(parts)})"


@dataclass(frozen=True)
class _FileMutationPlan:
    change: FileChange
    prod_file_hash: str
    tier: str
    blocking: bool
    impacted_nodes: list[str]
    active_test_files: frozenset[str]
    from_ast_fallback: bool
    mutants: list[MutantSpec]


@dataclass(frozen=True)
class _MutantWorkItem:
    file_idx: int
    file_path: str
    prod_file_hash: str
    blocking: bool
    impacted_nodes: list[str]
    active_test_files: frozenset[str]
    mutant: MutantSpec
    mutant_fingerprint: str
    cmd: list[str]
    nodeids_file: Path | None


def _mirror_ignore(_directory: str, names: list[str]) -> set[str]:
    return {
        name
        for name in names
        if name in _MIRROR_IGNORE_NAMES
        or name.endswith((".pyc", ".pyo"))
        or name.startswith(".coverage")
    }


def _copy_repo_to_mirror(
    root: Path,
    mirror_root: Path,
    *,
    repo_files: Sequence[str] | None = None,
) -> int:
    """Copy repo files to an isolated mirror without recreating symlinks or escaping `root`."""
    root_res = root.resolve()
    files = list(repo_files) if repo_files is not None else list_repo_files(root)
    if not files:
        mirror_root.mkdir(parents=True, exist_ok=True)
        copied = 0
        for dirpath, dirnames, filenames in os.walk(root_res, followlinks=False):
            ignored = _mirror_ignore(dirpath, [*dirnames, *filenames])
            dirnames[:] = [
                d for d in dirnames if d not in ignored and not (Path(dirpath) / d).is_symlink()
            ]
            rel_dir = Path(dirpath).relative_to(root_res)
            for fname in filenames:
                if fname in ignored:
                    continue
                src_p = Path(dirpath) / fname
                dst_p = mirror_root / rel_dir / fname
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                if src_p.is_symlink():
                    try:
                        resolved_target = src_p.resolve(strict=True)
                    except OSError:
                        continue
                    if (
                        not resolved_target.is_relative_to(root_res)
                        or not resolved_target.is_file()
                    ):
                        continue
                    shutil.copy2(resolved_target, dst_p)
                    copied += 1
                elif src_p.is_file():
                    shutil.copy2(src_p, dst_p)
                    copied += 1
        return copied

    mirror_root.mkdir(parents=True, exist_ok=True)
    copied = 0
    created_dirs: set[Path] = {mirror_root}
    for rel in files:
        if any(part in _MIRROR_IGNORE_NAMES for part in Path(rel).parts):
            continue
        if rel.endswith((".pyc", ".pyo")) or Path(rel).name.startswith(".coverage"):
            continue
        src_p = root / rel
        if not src_p.exists() and not src_p.is_symlink():
            continue
        dst_p = mirror_root / rel
        parent = dst_p.parent
        if parent not in created_dirs:
            parent.mkdir(parents=True, exist_ok=True)
            created_dirs.add(parent)
        if src_p.is_symlink():
            try:
                resolved_target = src_p.resolve(strict=True)
            except OSError:
                continue
            if not resolved_target.is_relative_to(root_res) or not resolved_target.is_file():
                continue
            shutil.copy2(resolved_target, dst_p)
            copied += 1
        elif src_p.is_file():
            shutil.copy2(src_p, dst_p)
            copied += 1
    return copied


def _build_mirror_pytest_cmd(python_exe: str, plan: PytestTargetPlan) -> list[str]:
    cmd = [python_exe, "-m", "pytest", *_GATE2_PYTEST_BASE_FLAGS]
    if plan.needs_plugin:
        cmd.extend(["-p", "invaris_gate1_plugin"])
    cmd.extend(plan.argv_targets)
    assert_safe_pytest_argv(cmd)
    return cmd


def _pytest_flags_hash(python_exe: str) -> str:
    payload = json.dumps(
        {"flags": list(_GATE2_PYTEST_BASE_FLAGS), "python": python_exe},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256_bytes(payload)


def _mutant_fingerprint(m: MutantSpec) -> str:
    raw = f"{m.mutant_id}\0{m.operator}\0{m.line_no}\0{m.mutated_source}".encode()
    return sha256_bytes(raw)


def _norm_rel_posix(raw: str) -> str:
    norm = raw.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm.removeprefix("./")
    return norm


def _extract_nodeid_from_summary_line(line: str) -> str | None:
    """Extract pytest nodeid from a `FAILED <nodeid> ...` or `ERROR <nodeid> ...` line."""
    stripped = line.strip()
    if stripped.startswith("FAILED "):
        rest = stripped[len("FAILED ") :].strip()
    elif stripped.startswith("ERROR "):
        rest = stripped[len("ERROR ") :].strip()
    else:
        return None
    if not rest:
        return None
    depth = 0
    end_idx = len(rest)
    i = 0
    while i < len(rest):
        ch = rest[i]
        if ch == "[":
            depth += 1
        elif ch == "]" and depth > 0:
            depth -= 1
        elif depth == 0 and rest.startswith(" - ", i):
            end_idx = i
            break
        i += 1
    token = _norm_rel_posix(rest[:end_idx].strip())
    return token or None


def _parse_killing_test_from_output(
    output: str,
    active_test_files: frozenset[str],
) -> tuple[str | None, str | None]:
    """Deterministically parse `(killing_test_file, killing_nodeid)` from `pytest -x -rfE` output.

    Falls back cleanly to `(killing_test_file, None)` (Tier-1-only) when a test file is known
    but a clean nodeid cannot be parsed, or `(None, None)` if the killing file is ambiguous.
    """
    lines = output.splitlines()
    last_header = -1
    for idx, line in enumerate(lines):
        if _SHORT_SUMMARY_HEADER_RE.match(line.strip()):
            last_header = idx

    candidate_slices = [lines[last_header + 1 :]] if last_header >= 0 else [lines]
    for sl in candidate_slices:
        for line in sl:
            token = _extract_nodeid_from_summary_line(line)
            if not token:
                continue
            if "::" in token:
                tfile = token.split("::", 1)[0]
                if tfile in active_test_files:
                    return tfile, token
            elif token in active_test_files:
                return token, None

    if len(active_test_files) == 1:
        return next(iter(active_test_files)), None
    return None, None


def _is_killing_test_active(
    killing_test_file: str,
    killing_nodeid: str | None,
    impacted_nodes: Sequence[str],
    active_test_files: frozenset[str],
) -> bool:
    """Return True if `killing_test_file` (and `killing_nodeid` if given) is in active set."""
    if killing_test_file not in active_test_files:
        return False
    if not killing_nodeid:
        return True
    norm_nid = _norm_rel_posix(killing_nodeid)
    base_nid = norm_nid.split("[", 1)[0]
    for raw in impacted_nodes:
        n = _norm_rel_posix(raw)
        if n == killing_test_file or n == norm_nid or n == base_nid:
            return True
        if "::" in n and n.split("[", 1)[0] == base_nid:
            return True
    return False


def _closure_files_for_killer(
    killing_test_file: str,
    prod_rel_path: str,
    repo_file_set: set[str],
    imports_of: Mapping[str, set[str]],
    pytest_cfg_present: Sequence[str],
) -> tuple[list[str], list[str]]:
    """Return `(killing_file_closure_files, non_test_deps_files)` for fail-closed caching."""
    conftests = conftest_chain(killing_test_file, repo_file_set)
    seeds = {killing_test_file, prod_rel_path, *conftests} & repo_file_set
    visited = bfs(sorted(seeds), imports_of) & repo_file_set
    # Pull in parent package `__init__.py` files (and their transitive imports) because Python
    # executes ancestor `__init__.py` modules whenever importing any submodule.
    while True:
        extra_inits: set[str] = set()
        for rel in visited:
            if not rel.endswith(".py"):
                continue
            p = Path(rel).parent
            while str(p) not in ("", "."):
                cand = f"{p.as_posix()}/__init__.py"
                if cand in repo_file_set and cand not in visited:
                    extra_inits.add(cand)
                p = p.parent
        if not extra_inits:
            break
        visited |= bfs(sorted(extra_inits), imports_of) & repo_file_set
    all_files = sorted(visited | (set(pytest_cfg_present) & repo_file_set))
    non_test = [f for f in all_files if f != killing_test_file]
    return all_files, non_test


def _hash_file_list(
    root: Path,
    rel_paths: Sequence[str],
    file_sha_cache: dict[str, str],
) -> str:
    h = hashlib.sha256()
    for rel in rel_paths:
        digest = file_sha_cache.get(rel)
        if digest is None:
            digest = sha256_file(root / rel) or "MISSING"
            file_sha_cache[rel] = digest
        h.update(f"file:{rel}\0{digest}\n".encode())
    return h.hexdigest()


def _load_uncovered_by_file(db: EvidenceDB, run_id: str) -> dict[str, set[int]]:
    dc_path = db.runs_dir / run_id / "gate1.diff_coverage.json"
    if not dc_path.is_file():
        return {}
    try:
        rows = json.loads(dc_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, set[int]] = {}
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("file"), str):
                out[row["file"]] = {int(x) for x in (row.get("missing_lines") or [])}
    return out


def _matches_target_paths(rel_path: str, target_paths: Sequence[str] | None) -> bool:
    if not target_paths:
        return True
    norm = strip_dot_slash(rel_path)
    for tp in target_paths:
        t = strip_dot_slash(tp).rstrip("/")
        if norm == t or norm.startswith(f"{t}/"):
            return True
    return False


def _mutant_record(
    m: MutantSpec,
    status: str,
    impacted_nodes: list[str],
    *,
    cached: bool = False,
    cache_tier: str | None = None,
    killing_test_file: str | None = None,
    killing_nodeid: str | None = None,
) -> dict[str, object]:
    rc_hash = make_root_cause_hash(
        "gate2", "surviving_mutant", m.file_path, str(m.line_no), m.mutant_id
    )
    rec: dict[str, object] = {
        "mutant_id": m.mutant_id,
        "root_cause_hash": rc_hash,
        "file_path": m.file_path,
        "line_no": m.line_no,
        "operator": m.operator,
        "original_snippet": m.original_snippet,
        "mutated_snippet": m.mutated_snippet,
        "unified_diff": m.unified_diff,
        "impacted_tests": impacted_nodes,
        "status": status,
    }
    if cached:
        rec["cached"] = True
        if cache_tier:
            rec["cache_tier"] = cache_tier
    if killing_test_file:
        rec["killing_test_file"] = killing_test_file
    if killing_nodeid:
        rec["killing_nodeid"] = killing_nodeid
    return rec


def _mutant_record_sort_key(rec: Mapping[str, object]) -> tuple[str, int, str, str, str, str]:
    raw_ln = rec.get("line_no")
    line_no = int(raw_ln) if isinstance(raw_ln, int) else 0
    return (
        str(rec.get("file_path") or ""),
        line_no,
        str(rec.get("operator") or ""),
        str(rec.get("original_snippet") or ""),
        str(rec.get("mutated_snippet") or ""),
        str(rec.get("mutant_id") or ""),
    )


def _merged_wall_ms(intervals: Sequence[tuple[float, float]]) -> int:
    """Return non-overlapping wall-clock milliseconds covered by `[start, end]` intervals."""
    valid = sorted((s, e) for s, e in intervals if e > s)
    if not valid:
        return 0
    total_s = 0.0
    cur_s, cur_e = valid[0]
    for s, e in valid[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            total_s += cur_e - cur_s
            cur_s, cur_e = s, e
    total_s += cur_e - cur_s
    return int(total_s * 1000)


def _mutant_finding(rec: dict, test_cmd: Sequence[str] | None) -> Finding:
    base = list(test_cmd) if test_cmd else ["pytest", "-q"]
    tests = list(rec.get("impacted_tests") or [])
    if tests:
        base.append(tests[0])
    min_cmd = " ".join(shlex.quote(x) for x in base)
    return Finding(
        gate=2,
        kind="surviving_mutant",
        attribution="patch_introduced",
        location=f"{rec['file_path']}:{rec['line_no']}",
        rule=str(rec["operator"]),
        summary=(
            f"Mutating `{rec['original_snippet']}` to `{rec['mutated_snippet']}` "
            "was not caught by any impacted test."
        ),
        file_path=str(rec["file_path"]),
        line_no=int(rec["line_no"]),
        root_cause_hash=str(rec["root_cause_hash"]),
        affected_tests=len(tests),
        sample_tests=tests[:1],
        minimal_cmd=min_cmd,
    )


def _select_eligible_changes(
    snapshot: Snapshot,
    contract: Contract,
    target_paths: Sequence[str] | None,
) -> list[tuple[FileChange, str, bool]]:
    eligible: list[tuple[FileChange, str, bool]] = []
    for ch in snapshot.changes:
        if not ch.path.endswith(".py") or ch.working_content is None:
            continue
        if matches_any_glob(ch.path, contract.integrity.protected_test_globs):
            continue
        if Path(ch.path).name == "conftest.py" or not _matches_target_paths(ch.path, target_paths):
            continue
        tier = contract.risk_tier_for(ch.path)
        if tier == "high":
            eligible.append((ch, tier, True))
        elif tier == "medium" and contract.gate2.mutate_medium:
            eligible.append((ch, tier, contract.gate2.strict_medium_mutation))
    return eligible


def _probe_gate2_pytest_version(
    python_exe: str,
    root: Path,
    env: Mapping[str, str] | None,
    pytest_version: str,
    tool_intervals: list[tuple[float, float]],
) -> tuple[str | None, str, str]:
    """Return `(tool_ver, error_rule, error_msg)`."""
    if pytest_version:
        return f"{MUTATOR_VERSION}+pytest-{pytest_version}", "", ""
    p_t0 = time.monotonic()
    ver_res = run_command(
        [python_exe, "-c", "import pytest; print(pytest.__version__)"],
        cwd=root,
        timeout_s=5.0,
        env=env,
    )
    tool_intervals.append((p_t0, time.monotonic()))
    if ver_res.missing_binary or ver_res.timed_out or ver_res.returncode != 0:
        err = ver_res.error or f"pytest unavailable in `{python_exe}`"
        rule = "tool_missing" if ver_res.missing_binary else "tool_error"
        return None, rule, err
    return f"{MUTATOR_VERSION}+pytest-{ver_res.stdout.strip()}", "", ""


def _plan_file_mutations(
    eligible: Sequence[tuple[FileChange, str, bool]],
    contract: Contract,
    db: EvidenceDB,
    repo_file_set: set[str],
    importers_of: Mapping[str, set[str]],
    uncovered_by_file: Mapping[str, set[int]],
) -> list[_FileMutationPlan]:
    plan: list[_FileMutationPlan] = []
    for ch, tier, blocking in eligible:
        changed_l = changed_line_numbers(ch)
        affected = bfs([ch.path], importers_of)
        from_map = db.tests_impacted_by_files(sorted(affected))
        impacted_nodes = sorted(nid for nid in from_map if nid.split("::", 1)[0] in repo_file_set)
        from_ast_fallback = False
        if not impacted_nodes:
            impacted_nodes = sorted(
                f
                for f in affected
                if f in repo_file_set
                and matches_any_glob(f, contract.integrity.protected_test_globs)
            )
            from_ast_fallback = True
        uncov = uncovered_by_file.get(ch.path, set()) if impacted_nodes else set()
        muts = generate_mutants(ch.working_content or "", ch.path, changed_l, uncovered_lines=uncov)
        if not muts:
            continue
        prod_hash = ch.working_sha256 or sha256_bytes((ch.working_content or "").encode("utf-8"))
        active_test_files = frozenset(
            _norm_rel_posix(n.split("::", 1)[0]) for n in impacted_nodes if n
        )
        plan.append(
            _FileMutationPlan(
                change=ch,
                prod_file_hash=prod_hash,
                tier=tier,
                blocking=blocking,
                impacted_nodes=impacted_nodes,
                active_test_files=active_test_files,
                from_ast_fallback=from_ast_fallback,
                mutants=muts,
            )
        )
    return plan


def _execute_mutant_pool(
    root: Path,
    mirror_0: Path,
    tmp_parent: Path,
    repo_file_list: Sequence[str],
    work_items: Sequence[_MutantWorkItem],
    orig_bytes_by_path: Mapping[str, bytes],
    *,
    max_workers: int,
    deadline: float,
    per_mutant_timeout: float,
    env: Mapping[str, str] | None,
) -> tuple[
    list[tuple[_MutantWorkItem, str, int | None, int, str, str | None, str | None]],
    list[tuple[float, float]],
    int,
]:
    worker_count = min(max(1, max_workers), os.cpu_count() or 1, len(work_items))
    state_lock = threading.Lock()
    next_idx = 0
    executed_results: list[
        tuple[_MutantWorkItem, str, int | None, int, str, str | None, str | None]
    ] = []
    worker_intervals: list[tuple[float, float]] = []

    def _run_worker(worker_idx: int) -> None:
        nonlocal next_idx
        if worker_idx == 0:
            w_mirror = mirror_0
        else:
            rem_init = deadline - time.monotonic()
            if rem_init < per_mutant_timeout or rem_init <= 0.2:
                return
            w_mirror = tmp_parent / f"worker_{worker_idx}" / "repo"
            _copy_repo_to_mirror(root, w_mirror, repo_files=repo_file_list)

        env_by_file: dict[int, dict[str, str]] = {}
        while True:
            with state_lock:
                rem = deadline - time.monotonic()
                if next_idx >= len(work_items) or rem < per_mutant_timeout or rem <= 0.2:
                    break
                work = work_items[next_idx]
                next_idx += 1

            w_env = env_by_file.get(work.file_idx)
            if w_env is None:
                w_env = build_pytest_env(
                    w_mirror,
                    base_env=env,
                    include_plugin=work.nodeids_file is not None,
                    nodeids_file=work.nodeids_file,
                )
                env_by_file[work.file_idx] = w_env

            target_file = w_mirror / work.file_path
            step_timeout = min(per_mutant_timeout, max(0.2, rem))
            budget_truncated = step_timeout < per_mutant_timeout
            sub_t0 = sub_t1 = 0.0
            try:
                if target_file.is_symlink():
                    target_file.unlink()
                target_file.write_text(work.mutant.mutated_source, encoding="utf-8")
                sub_t0 = time.monotonic()
                m_res = run_command(work.cmd, cwd=w_mirror, timeout_s=step_timeout, env=w_env)
                sub_t1 = time.monotonic()
            finally:
                if target_file.is_symlink():
                    target_file.unlink()
                target_file.write_bytes(orig_bytes_by_path[work.file_path])

            killer_file: str | None = None
            killer_nodeid: str | None = None
            if m_res.timed_out:
                m_status = "unevaluated" if budget_truncated else "timeout"
            elif m_res.returncode == 1:
                m_status = "killed"
                killer_file, killer_nodeid = _parse_killing_test_from_output(
                    m_res.combined_output, work.active_test_files
                )
            elif m_res.returncode == 0:
                m_status = "survived"
            else:
                m_status = "error"

            m = work.mutant
            killer_note = (
                f", killer={killer_nodeid or killer_file}"
                if (m_status == "killed" and killer_file)
                else ""
            )
            log_line = (
                f"[{m.mutant_id}] {m.file_path}:{m.line_no} {m.operator} -> "
                f"{m_status} (rc={m_res.returncode}, {m_res.elapsed_ms}ms{killer_note})"
            )
            with state_lock:
                if sub_t1 > sub_t0:
                    worker_intervals.append((sub_t0, sub_t1))
                executed_results.append(
                    (
                        work,
                        m_status,
                        m_res.returncode,
                        m_res.elapsed_ms,
                        log_line,
                        killer_file,
                        killer_nodeid,
                    )
                )

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [pool.submit(_run_worker, w) for w in range(worker_count)]
        for fut in futures:
            fut.result()

    executed_results.sort(
        key=lambda row: (
            row[0].mutant.file_path,
            row[0].mutant.line_no,
            row[0].mutant.operator,
            row[0].mutant.original_snippet,
            row[0].mutant.mutated_snippet,
            row[0].mutant.mutant_id,
        )
    )
    return executed_results, worker_intervals, next_idx


def run_gate2(
    snapshot: Snapshot,
    contract: Contract,
    db: EvidenceDB,
    run_id: str,
    *,
    target_paths: Sequence[str] | None = None,
    no_cache: bool = False,
    env: Mapping[str, str] | None = None,
    repo_files: Sequence[str] | None = None,
    import_graph: tuple[dict[str, set[str]], dict[str, set[str]]] | None = None,
    known_counts_by_file: Mapping[str, int] | None = None,
    pytest_version: str = "",
) -> Gate2Result:
    """Run diff-scoped AST mutation on eligible changed hunks in an isolated working-tree copy."""
    t0 = time.monotonic()
    root = snapshot.repo_root
    deadline = t0 + contract.budgets.gate2_timeout_s

    eligible = _select_eligible_changes(snapshot, contract, target_paths)
    if not eligible:
        reason = (
            "no eligible changed hunks"
            if contract.gate2.mutate_medium
            else "no high-risk changed hunks"
        )
        return Gate2Result(
            outcomes=[],
            skipped=True,
            skip_reason=reason,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )

    root_res = root.resolve()
    safe_eligible: list[tuple[FileChange, str, bool]] = []
    unsafe_symlink_gaps: list[str] = []
    for ch, tier, blocking in eligible:
        src_p = root / ch.path
        if src_p.is_symlink():
            try:
                resolved_p = src_p.resolve(strict=True)
                inside = resolved_p.is_relative_to(root_res)
            except OSError:
                inside = False
            if not inside:
                err_msg = f"Gate 2 refuses symlinked eligible file escaping repo root: `{ch.path}`."
                if blocking:
                    art_rel, art_bytes = db.write_artifact(
                        run_id, "gate2.error.log", err_msg + "\n"
                    )
                    art_toks = estimate_tokens(err_msg + "\n")
                    el_ms = int((time.monotonic() - t0) * 1000)
                    return Gate2Result(
                        outcomes=[
                            CheckOutcome(
                                check_id="gate2.mutation",
                                gate=2,
                                status=CHECK_INCONCLUSIVE,
                                decisive=True,
                                elapsed_ms=el_ms,
                                tool_elapsed_ms=0,
                                tool_version=MUTATOR_VERSION,
                                reason=err_msg[:160],
                                findings=[
                                    Finding(
                                        gate=2,
                                        kind="tool_error",
                                        attribution="environment",
                                        location=f"{ch.path}:1",
                                        rule="unsafe_symlink",
                                        summary=err_msg[:240],
                                    )
                                ],
                                raw_bytes=art_bytes,
                                raw_tokens_est=art_toks,
                                artifact_path=art_rel,
                            )
                        ],
                        raw_bytes_suppressed=art_bytes,
                        raw_tokens_est=art_toks,
                        elapsed_ms=el_ms,
                        tool_elapsed_ms=0,
                    )
                unsafe_symlink_gaps.append(f"advisory_unsafe_symlink: {ch.path}")
                continue
        safe_eligible.append((ch, tier, blocking))

    eligible = safe_eligible
    if not eligible:
        return Gate2Result(
            outcomes=[],
            skipped=True,
            skip_reason="no safe eligible changed hunks",
            gaps=unsafe_symlink_gaps,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )

    has_blocking_eligible = any(blocking for _ch, _tier, blocking in eligible)
    repo_file_list = list(repo_files) if repo_files is not None else list_repo_files(root)
    repo_file_set = set(repo_file_list)
    imports_of, importers_of = (
        import_graph if import_graph is not None else build_import_graph(root, repo_file_list)
    )
    pytest_cfg_present = [f for f in PYTEST_CONFIG_FILES if f in repo_file_set]
    uncovered_by_file = _load_uncovered_by_file(db, run_id)
    python_exe = resolve_repo_python(root, contract)

    tool_intervals: list[tuple[float, float]] = []
    tool_ver, probe_rule, probe_err = _probe_gate2_pytest_version(
        python_exe, root, env, pytest_version, tool_intervals
    )
    if tool_ver is None:
        art_rel, art_bytes = db.write_artifact(run_id, "gate2.error.log", probe_err + "\n")
        art_toks = estimate_tokens(probe_err + "\n")
        el_ms = int((time.monotonic() - t0) * 1000)
        tool_ms = min(el_ms, _merged_wall_ms(tool_intervals))
        probe_gaps = list(unsafe_symlink_gaps)
        probe_findings: list[Finding] = []
        if has_blocking_eligible:
            probe_findings.append(
                Finding(
                    gate=2,
                    kind="tool_error",
                    attribution="environment",
                    location="",
                    rule=probe_rule,
                    summary=probe_err[:240],
                )
            )
        else:
            probe_gaps.append(f"advisory_mutation_error: {probe_err[:200]}")
        return Gate2Result(
            outcomes=[
                CheckOutcome(
                    check_id="gate2.mutation",
                    gate=2,
                    status=CHECK_INCONCLUSIVE,
                    decisive=has_blocking_eligible,
                    elapsed_ms=el_ms,
                    tool_elapsed_ms=tool_ms,
                    tool_version=MUTATOR_VERSION,
                    reason=probe_err[:160],
                    findings=probe_findings,
                    raw_bytes=art_bytes,
                    raw_tokens_est=art_toks,
                    artifact_path=art_rel,
                )
            ],
            gaps=probe_gaps,
            raw_bytes_suppressed=art_bytes,
            raw_tokens_est=art_toks,
            elapsed_ms=el_ms,
            tool_elapsed_ms=tool_ms,
        )

    plan = _plan_file_mutations(
        eligible,
        contract,
        db,
        repo_file_set,
        importers_of,
        uncovered_by_file,
    )
    if not plan:
        reason = (
            "no mutable expressions in eligible changed hunks"
            if contract.gate2.mutate_medium
            else "no mutable expressions in high-risk changed hunks"
        )
        return Gate2Result(
            outcomes=[],
            skipped=True,
            skip_reason=reason,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )

    flags_hash = _pytest_flags_hash(python_exe)
    file_sha_cache: dict[str, str] = {}
    closure_hash_cache: dict[tuple[str, str], tuple[str, str]] = {}
    ast_fp_cache: dict[str, TestFileAstFingerprint | None] = {}

    def _get_closure_hashes(killing_test_file: str, prod_rel_path: str) -> tuple[str, str]:
        key = (killing_test_file, prod_rel_path)
        cached_pair = closure_hash_cache.get(key)
        if cached_pair is not None:
            return cached_pair
        all_files, non_test_files = _closure_files_for_killer(
            killing_test_file,
            prod_rel_path,
            repo_file_set,
            imports_of,
            pytest_cfg_present,
        )
        pair = (
            _hash_file_list(root, all_files, file_sha_cache),
            _hash_file_list(root, non_test_files, file_sha_cache),
        )
        closure_hash_cache[key] = pair
        return pair

    def _get_ast_fingerprint(killing_test_file: str) -> TestFileAstFingerprint | None:
        if killing_test_file in ast_fp_cache:
            return ast_fp_cache[killing_test_file]
        tpath = root / killing_test_file
        try:
            src = tpath.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            ast_fp_cache[killing_test_file] = None
            return None
        fp = compute_test_file_ast_fingerprint(src, killing_test_file)
        ast_fp_cache[killing_test_file] = fp
        return fp

    def _lookup_mutant_hit(
        item: _FileMutationPlan,
        m_fp: str,
    ) -> tuple[str, str, str | None] | None:
        entry = db.lookup_mutant_cache(
            prod_rel_path=item.change.path,
            prod_file_hash=item.prod_file_hash,
            mutant_fingerprint=m_fp,
            mutator_version=tool_ver,
            pytest_flags_hash=flags_hash,
        )
        if entry is None:
            return None
        killer_file = str(entry["killing_test_file"])
        killer_nodeid = entry["killing_nodeid"]
        if not _is_killing_test_active(
            killer_file,
            killer_nodeid,
            item.impacted_nodes,
            item.active_test_files,
        ):
            return None

        cur_closure_h, cur_non_test_h = _get_closure_hashes(killer_file, item.change.path)
        if cur_closure_h == entry["killing_file_closure_hash"]:
            return ("tier1", killer_file, killer_nodeid)

        stored_preamble = entry["module_preamble_hash"]
        stored_node_hash = entry["killing_nodeid_ast_hash"]
        if (
            cur_non_test_h == entry["non_test_deps_hash"]
            and killer_nodeid is not None
            and stored_preamble is not None
            and stored_node_hash is not None
        ):
            fp = _get_ast_fingerprint(killer_file)
            if fp is not None and fp.module_preamble_hash == stored_preamble:
                cur_node_hash = extract_nodeid_ast_hash(fp, killer_file, killer_nodeid)
                if cur_node_hash is not None and cur_node_hash == stored_node_hash:
                    return ("tier2", killer_file, killer_nodeid)
        return None

    killed = survived = timeouts = unevaluated = errors = 0
    blocking_errors = advisory_errors = 0
    blocking_unevaluated = advisory_unevaluated = 0
    mutants_cached = cache_hits = 0
    untested_survived = 0
    raw_bytes_total = raw_tokens_total = 0
    gaps: list[str] = list(unsafe_symlink_gaps)
    all_records_with_blocking: list[tuple[dict[str, object], bool]] = []
    raw_log_lines: list[str] = []

    has_blocking_plan = any(item.blocking for item in plan)
    budget_reached = False
    baseline_inconclusive: CheckOutcome | None = None
    max_muts = contract.budgets.max_mutants_per_run
    total_candidates = sum(len(item.mutants) for item in plan)

    selected_count_by_file: dict[int, int] = {i: 0 for i in range(len(plan))}
    cached_count_by_file: dict[int, int] = {i: 0 for i in range(len(plan))}
    scheduled_raw: list[tuple[int, _FileMutationPlan, MutantSpec, str]] = []
    selected_total = 0

    for file_idx, item in enumerate(plan):
        if not item.impacted_nodes:
            gap_msg = f"no_impacted_tests_for_{item.tier}_risk:{item.change.path}"
            gaps.append(gap_msg)
            for m in item.mutants:
                if selected_total >= max_muts:
                    budget_reached = True
                    break
                selected_total += 1
                selected_count_by_file[file_idx] += 1
                untested_survived += 1
                survived += 1
                rec = _mutant_record(m, "survived", [])
                all_records_with_blocking.append((rec, item.blocking))
            continue

        for m in item.mutants:
            if selected_total >= max_muts:
                budget_reached = True
                break
            selected_total += 1
            selected_count_by_file[file_idx] += 1
            m_fp = _mutant_fingerprint(m)
            hit = None if no_cache else _lookup_mutant_hit(item, m_fp)
            if hit is not None:
                tier, killer_file, killer_nodeid = hit
                killed += 1
                mutants_cached += 1
                cache_hits += 1
                cached_count_by_file[file_idx] += 1
                raw_log_lines.append(
                    f"[{m.mutant_id}] {m.file_path}:{m.line_no} {m.operator} -> "
                    f"killed (cached:{tier}, killer={killer_nodeid or killer_file})"
                )
                rec = _mutant_record(
                    m,
                    "killed",
                    item.impacted_nodes,
                    cached=True,
                    cache_tier=tier,
                    killing_test_file=killer_file,
                    killing_nodeid=killer_nodeid,
                )
                all_records_with_blocking.append((rec, item.blocking))
            else:
                scheduled_raw.append((file_idx, item, m, m_fp))

    cached_files = sum(
        1
        for fi, cnt in selected_count_by_file.items()
        if cnt > 0 and cached_count_by_file[fi] == cnt
    )
    evaluated_so_far = untested_survived + mutants_cached

    if scheduled_raw:
        tmp_parent = Path(tempfile.mkdtemp(prefix="invaris-mut-"))
        mirror_0 = tmp_parent / "worker_0" / "repo"
        try:
            _copy_repo_to_mirror(root, mirror_0, repo_files=repo_file_list)

            active_file_indices = {fi for fi, _item, _m, _fp in scheduled_raw}
            active_plans = [plan[fi] for fi in sorted(active_file_indices)]
            all_impacted = sorted(
                {n for item in active_plans if item.impacted_nodes for n in item.impacted_nodes}
            )
            all_from_ast = all(
                item.from_ast_fallback for item in active_plans if item.impacted_nodes
            )
            baseline_s = 1.0
            if all_impacted:
                rem = max(2.0, deadline - time.monotonic())
                b_plan = build_pytest_target_plan(
                    all_impacted,
                    tmp_parent,
                    known_counts_by_file=known_counts_by_file,
                    from_file_level_ast=all_from_ast,
                    tag="gate2_baseline",
                )
                b_env = build_pytest_env(
                    mirror_0,
                    base_env=env,
                    include_plugin=b_plan.nodeids_file is not None,
                    nodeids_file=b_plan.nodeids_file,
                )
                b_cmd = _build_mirror_pytest_cmd(python_exe, b_plan)
                b_t0 = time.monotonic()
                b_res = run_command(b_cmd, cwd=mirror_0, timeout_s=rem, env=b_env)
                b_t1 = time.monotonic()
                tool_intervals.append((b_t0, b_t1))
                baseline_s = max(0.1, b_t1 - b_t0)
                raw_log_lines.append(
                    f"=== mirror baseline (rc={b_res.returncode}, {baseline_s:.2f}s) ===\n"
                    f"{b_res.combined_output}"
                )
                if b_res.timed_out or b_res.missing_binary or b_res.error or b_res.returncode != 0:
                    err = (
                        b_res.error
                        or f"isolated mutation baseline check failed (rc={b_res.returncode})"
                    )
                    has_blocking_active = any(item.blocking for item in active_plans)
                    if has_blocking_active:
                        b_findings = [
                            Finding(
                                gate=2,
                                kind="tool_error",
                                attribution="environment",
                                location="",
                                rule="timeout" if b_res.timed_out else "mutation_baseline_error",
                                summary=err[:240],
                            )
                        ]
                    else:
                        b_findings = []
                        gaps.append(f"advisory_mutation_baseline_error: {err[:200]}")
                    baseline_inconclusive = CheckOutcome(
                        check_id="gate2.mutation",
                        gate=2,
                        status=CHECK_INCONCLUSIVE,
                        decisive=has_blocking_active,
                        elapsed_ms=int((time.monotonic() - t0) * 1000),
                        tool_version=tool_ver,
                        reason=err[:160],
                        findings=b_findings,
                    )

            if baseline_inconclusive is None:
                per_mutant_timeout = (
                    contract.gate2.per_mutant_timeout_s
                    if contract.gate2.per_mutant_timeout_s is not None
                    else max(5.0, 3.0 * baseline_s)
                )
                plan_by_file: dict[int, tuple[list[str], Path | None]] = {}
                orig_bytes_by_path: dict[str, bytes] = {}
                work_items: list[_MutantWorkItem] = []
                for file_idx, item, m, m_fp in scheduled_raw:
                    if file_idx not in plan_by_file:
                        m_plan = build_pytest_target_plan(
                            item.impacted_nodes,
                            tmp_parent,
                            known_counts_by_file=known_counts_by_file,
                            from_file_level_ast=item.from_ast_fallback,
                            tag=f"gate2_f{file_idx}",
                        )
                        plan_by_file[file_idx] = (
                            _build_mirror_pytest_cmd(python_exe, m_plan),
                            m_plan.nodeids_file,
                        )
                    if item.change.path not in orig_bytes_by_path:
                        orig_bytes_by_path[item.change.path] = (
                            mirror_0 / item.change.path
                        ).read_bytes()
                    m_cmd, nodeids_file = plan_by_file[file_idx]
                    work_items.append(
                        _MutantWorkItem(
                            file_idx=file_idx,
                            file_path=item.change.path,
                            prod_file_hash=item.prod_file_hash,
                            blocking=item.blocking,
                            impacted_nodes=item.impacted_nodes,
                            active_test_files=item.active_test_files,
                            mutant=m,
                            mutant_fingerprint=m_fp,
                            cmd=m_cmd,
                            nodeids_file=nodeids_file,
                        )
                    )

                executed_results, worker_intervals, next_idx = _execute_mutant_pool(
                    root,
                    mirror_0,
                    tmp_parent,
                    repo_file_list,
                    work_items,
                    orig_bytes_by_path,
                    max_workers=contract.gate2.max_workers,
                    deadline=deadline,
                    per_mutant_timeout=per_mutant_timeout,
                    env=env,
                )
                tool_intervals.extend(worker_intervals)
                if next_idx < len(work_items):
                    budget_reached = True

                for (
                    work,
                    m_status,
                    _rc,
                    _ms,
                    log_line,
                    exec_killer_file,
                    exec_killer_nodeid,
                ) in executed_results:
                    if m_status == "timeout":
                        timeouts += 1
                        evaluated_so_far += 1
                    elif m_status == "killed":
                        killed += 1
                        evaluated_so_far += 1
                    elif m_status == "survived":
                        survived += 1
                        evaluated_so_far += 1
                    elif m_status == "unevaluated":
                        unevaluated += 1
                        budget_reached = True
                        if work.blocking:
                            blocking_unevaluated += 1
                        else:
                            advisory_unevaluated += 1
                    else:
                        errors += 1
                        evaluated_so_far += 1
                        if work.blocking:
                            blocking_errors += 1
                        else:
                            advisory_errors += 1
                    raw_log_lines.append(log_line)
                    rec = _mutant_record(
                        work.mutant,
                        m_status,
                        work.impacted_nodes,
                        killing_test_file=exec_killer_file,
                        killing_nodeid=exec_killer_nodeid,
                    )
                    all_records_with_blocking.append((rec, work.blocking))

                    if m_status == "killed" and exec_killer_file:
                        k_closure_h, k_non_test_h = _get_closure_hashes(
                            exec_killer_file, work.file_path
                        )
                        fp = _get_ast_fingerprint(exec_killer_file) if exec_killer_nodeid else None
                        node_ast_h = (
                            extract_nodeid_ast_hash(fp, exec_killer_file, exec_killer_nodeid)
                            if fp is not None
                            else None
                        )
                        preamble_h = (
                            fp.module_preamble_hash
                            if (fp is not None and node_ast_h is not None)
                            else None
                        )
                        db.store_mutant_cache(
                            prod_rel_path=work.file_path,
                            prod_file_hash=work.prod_file_hash,
                            mutant_fingerprint=work.mutant_fingerprint,
                            mutator_version=tool_ver,
                            pytest_flags_hash=flags_hash,
                            killing_test_file=exec_killer_file,
                            killing_nodeid=exec_killer_nodeid,
                            killing_file_closure_hash=k_closure_h,
                            non_test_deps_hash=k_non_test_h,
                            module_preamble_hash=preamble_h,
                            killing_nodeid_ast_hash=node_ast_h,
                        )

                for work in work_items[next_idx:]:
                    unevaluated += 1
                    if work.blocking:
                        blocking_unevaluated += 1
                    else:
                        advisory_unevaluated += 1
                    m = work.mutant
                    raw_log_lines.append(
                        f"[{m.mutant_id}] {m.file_path}:{m.line_no} {m.operator} -> "
                        "unevaluated (budget_exhausted)"
                    )
                    rec = _mutant_record(m, "unevaluated", work.impacted_nodes)
                    all_records_with_blocking.append((rec, work.blocking))
        finally:
            shutil.rmtree(tmp_parent, ignore_errors=True)

    all_records_with_blocking.sort(key=lambda pair: _mutant_record_sort_key(pair[0]))
    all_mutant_records: list[dict[str, object]] = []
    blocking_findings: list[Finding] = []
    for rec, blocking in all_records_with_blocking:
        all_mutant_records.append(rec)
        if rec.get("status") == "survived":
            if blocking:
                blocking_findings.append(_mutant_finding(rec, contract.tools.test))
            else:
                gaps.append(
                    f"advisory surviving mutant at {rec['file_path']}:{rec['line_no']}: "
                    f"`{rec['original_snippet']}` -> `{rec['mutated_snippet']}`"
                )

    if budget_reached:
        t_cap = contract.budgets.gate2_timeout_s
        gaps.append(
            f"mutation_budget_reached: evaluated {evaluated_so_far}/{total_candidates} "
            f"mutants (max_mutants_per_run={max_muts}, timeout={t_cap}s)."
        )
    if advisory_errors > 0:
        gaps.append(
            f"advisory_mutation_runner_error: {advisory_errors} advisory mutant(s) errored."
        )

    log_text = "\n".join(raw_log_lines) + "\n"
    log_art, log_bytes = db.write_artifact(run_id, "gate2.mutation.log", log_text)
    raw_bytes_total += log_bytes
    raw_tokens_total += estimate_tokens(log_text)

    mut_text = json.dumps(all_mutant_records, indent=2) + "\n"
    mut_art, _mut_bytes = db.write_artifact(run_id, "gate2.mutants.json", mut_text)

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    tool_ms_total = min(elapsed_ms, _merged_wall_ms(tool_intervals))

    if baseline_inconclusive is not None:
        baseline_inconclusive.artifact_path = log_art
        baseline_inconclusive.raw_bytes = raw_bytes_total
        baseline_inconclusive.raw_tokens_est = raw_tokens_total
        baseline_inconclusive.elapsed_ms = elapsed_ms
        baseline_inconclusive.tool_elapsed_ms = tool_ms_total
        final_outcome = baseline_inconclusive
    else:
        outcome_decisive = has_blocking_plan
        if blocking_findings:
            status = CHECK_FAIL
            outcome_decisive = True
            reason = f"{len(blocking_findings)} surviving mutant(s) on high-risk hunks"
        elif blocking_errors > 0:
            status = CHECK_INCONCLUSIVE
            outcome_decisive = True
            reason = f"{blocking_errors} mutant execution error(s)"
            blocking_findings = [
                Finding(
                    gate=2,
                    kind="tool_error",
                    attribution="environment",
                    location="",
                    rule="mutation_runner_error",
                    summary=reason,
                )
            ]
        elif blocking_unevaluated > 0 or (
            has_blocking_plan and evaluated_so_far == 0 and total_candidates > 0
        ):
            status = CHECK_INCONCLUSIVE
            outcome_decisive = True
            reason = (
                f"Gate 2 budget exhausted: {blocking_unevaluated} blocking mutant(s) unevaluated "
                f"({evaluated_so_far}/{selected_total} evaluated)"
            )
            blocking_findings = [
                Finding(
                    gate=2,
                    kind="tool_error",
                    attribution="environment",
                    location="",
                    rule="mutation_budget_exhausted",
                    summary=reason[:240],
                )
            ]
        elif not has_blocking_plan and (
            advisory_errors > 0
            or advisory_unevaluated > 0
            or (evaluated_so_far == 0 and total_candidates > 0)
        ):
            status = CHECK_INCONCLUSIVE
            outcome_decisive = False
            reason = (
                f"advisory mutation incomplete (evaluated={evaluated_so_far}, "
                f"unevaluated={advisory_unevaluated}, errors={advisory_errors})"
            )
        else:
            status = CHECK_PASS
            reason = f"killed={killed}, survived={survived}, timeout={timeouts}"
        final_outcome = CheckOutcome(
            check_id="gate2.mutation",
            gate=2,
            status=status,
            decisive=outcome_decisive,
            cached=bool(
                mutants_cached > 0
                and not scheduled_raw
                and untested_survived == 0
                and unevaluated == 0
            ),
            elapsed_ms=elapsed_ms,
            tool_elapsed_ms=tool_ms_total,
            tool_version=tool_ver,
            reason=reason,
            findings=blocking_findings,
            raw_bytes=raw_bytes_total,
            raw_tokens_est=raw_tokens_total,
            artifact_path=mut_art,
        )

    return Gate2Result(
        outcomes=[final_outcome],
        killed=killed,
        survived=survived,
        timeouts=timeouts,
        unevaluated=unevaluated,
        errors=errors,
        cached_files=cached_files,
        mutants_cached=mutants_cached,
        cache_hits=cache_hits,
        gaps=gaps,
        raw_bytes_suppressed=raw_bytes_total,
        raw_tokens_est=raw_tokens_total,
        elapsed_ms=elapsed_ms,
        tool_elapsed_ms=tool_ms_total,
        mutants_artifact_path=mut_art,
    )
