"""Gate 2 result model, working-tree mirror copy, target/candidate selection, and closure utils."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from invaris.artifacts import (
    GATE1_DIFF_COVERAGE_ARTIFACT,
    ArtifactError,
    read_gate1_diff_coverage,
)
from invaris.ast_mutator import MutantSpec, generate_mutants
from invaris.contract import Contract, matches_any_glob
from invaris.evidence.store import EvidenceDB
from invaris.import_graph import bfs, conftest_chain
from invaris.paths import matches_any_path_prefix, normalize_posix_path
from invaris.pytest_targets import PytestTargetPlan, assert_safe_pytest_argv
from invaris.snapshot import (
    FileChange,
    Snapshot,
    changed_line_numbers,
    list_repo_files,
    sha256_bytes,
    sha256_file,
)
from invaris.verdict import CheckOutcome

MUTATOR_VERSION = "invaris-mutator/1"

GATE2_PYTEST_BASE_FLAGS = (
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
class FileMutationPlan:
    change: FileChange
    prod_file_hash: str
    tier: str
    blocking: bool
    impacted_nodes: list[str]
    active_test_files: frozenset[str]
    from_ast_fallback: bool
    mutants: list[MutantSpec]


@dataclass(frozen=True)
class MutantWorkItem:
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


def copy_repo_to_mirror(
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


def build_mirror_pytest_cmd(python_exe: str, plan: PytestTargetPlan) -> list[str]:
    cmd = [python_exe, "-m", "pytest", *GATE2_PYTEST_BASE_FLAGS]
    if plan.needs_plugin:
        cmd.extend(["-p", "invaris_gate1_plugin"])
    cmd.extend(plan.argv_targets)
    assert_safe_pytest_argv(cmd)
    return cmd


def pytest_flags_hash(python_exe: str) -> str:
    payload = json.dumps(
        {"flags": list(GATE2_PYTEST_BASE_FLAGS), "python": python_exe},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256_bytes(payload)


def mutant_fingerprint(m: MutantSpec) -> str:
    raw = f"{m.mutant_id}\0{m.operator}\0{m.line_no}\0{m.mutated_source}".encode()
    return sha256_bytes(raw)


def closure_files_for_killer(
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


def hash_file_list(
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


def load_uncovered_by_file(db: EvidenceDB, run_id: str) -> dict[str, set[int]]:
    dc_path = db.runs_dir / run_id / GATE1_DIFF_COVERAGE_ARTIFACT
    if not dc_path.is_file():
        return {}
    try:
        rows = read_gate1_diff_coverage(dc_path)
    except ArtifactError:
        return {}
    return {row.file: set(row.missing_lines) for row in rows if row.file}


def select_eligible_changes(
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
        if Path(ch.path).name == "conftest.py" or not matches_any_path_prefix(
            ch.path, target_paths
        ):
            continue
        tier = contract.risk_tier_for(ch.path)
        if tier == "high":
            eligible.append((ch, tier, True))
        elif tier == "medium" and contract.gate2.mutate_medium:
            eligible.append((ch, tier, contract.gate2.strict_medium_mutation))
    return eligible


def plan_file_mutations(
    eligible: Sequence[tuple[FileChange, str, bool]],
    contract: Contract,
    db: EvidenceDB,
    repo_file_set: set[str],
    importers_of: Mapping[str, set[str]],
    uncovered_by_file: Mapping[str, set[int]],
) -> list[FileMutationPlan]:
    plan: list[FileMutationPlan] = []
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
            normalize_posix_path(n.split("::", 1)[0]) for n in impacted_nodes if n
        )
        plan.append(
            FileMutationPlan(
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
