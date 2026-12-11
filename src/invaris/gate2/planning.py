"""Gate 2 result model, working-tree mirror copy, target/candidate selection, and closure utils."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from invaris.artifacts import (
    GATE1_DIFF_COVERAGE_ARTIFACT,
    GATE2_MUTANTS_ARTIFACT,
    ArtifactError,
    MutantArtifactRecord,
    read_gate1_diff_coverage,
    read_gate2_mutants,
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

RANKED_BY = "sticky_risk"
STICKY_PRIORITY_PINNED = 1
STICKY_LOOKBACK_RUNS = 5
STICKY_SCAN_RUNS = 25
MAX_SAMPLE_TESTS = 3
_NON_STICKY_STATUSES = frozenset({"killed"})
_GENERIC_SRC_DIRS = frozenset({"", ".", "src", "lib", "python"})
_GENERIC_TEST_DIRS = frozenset({"", ".", "tests", "test", "unit", "integration"})
_GENERIC_TEST_TOKENS = frozenset({"test", "tests"})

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
        "node_modules",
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
    ranked_by: str = ""
    total_candidates: int = 0
    selected_count: int = 0
    sticky_survivors_pinned: int = 0

    def summary_line(self, gate_verdict: str) -> str:
        if self.skipped:
            return f"SKIPPED ({self.skip_reason})"
        sec = self.elapsed_ms / 1000.0
        parts = [
            f"killed: {self.killed}",
            f"survived: {self.survived}",
            f"timeout: {self.timeouts}",
        ]
        if self.total_candidates > self.selected_count:
            parts.append(f"selected: {self.selected_count}/{self.total_candidates}")
            parts.append(f"ranked_by: {self.ranked_by}")
        if self.sticky_survivors_pinned:
            parts.append(f"sticky_pinned: {self.sticky_survivors_pinned}")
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
    line_covering_tests: Mapping[int, tuple[str, ...]] = field(default_factory=dict)
    file_covering_tests: frozenset[str] = frozenset()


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


def base_test_function_id(nodeid: str) -> str:
    """Strip parametrized `[...]` suffixes so variants of one test share a base key."""
    return nodeid.split("[", 1)[0]


def select_sample_tests(
    candidates: Sequence[str],
    *,
    limit: int = MAX_SAMPLE_TESTS,
) -> list[str]:
    """Select up to `limit` concise node IDs, deduplicating parametrized test functions first."""
    if limit <= 0:
        return []
    seen_bases: set[str] = set()
    chosen: list[str] = []
    for raw in candidates:
        if not raw:
            continue
        base = base_test_function_id(raw)
        if base in seen_bases:
            continue
        seen_bases.add(base)
        chosen.append(raw)
        if len(chosen) >= limit:
            break
    return chosen


def test_affinity_key(
    source_rel_path: str,
    test_nodeid: str,
    *,
    file_covering_tests: frozenset[str] = frozenset(),
) -> tuple[int, int, str]:
    """Return sort key ranking tests by module/stem/path affinity to `source_rel_path`."""
    src_p = Path(normalize_posix_path(source_rel_path))
    raw_stem = src_p.stem.lower()
    src_stem = (
        src_p.parent.name.lower() if raw_stem == "__init__" and src_p.parent.name else raw_stem
    )
    src_dirs = {
        part.lower() for part in src_p.parent.parts if part.lower() not in _GENERIC_SRC_DIRS
    }
    src_tokens = {tok for tok in src_stem.split("_") if len(tok) >= 2}

    test_file, _, test_qual = test_nodeid.partition("::")
    test_p = Path(normalize_posix_path(test_file))
    test_stem = test_p.stem.lower()
    clean_test_stem = test_stem
    if clean_test_stem.startswith("test_"):
        clean_test_stem = clean_test_stem[5:]
    elif clean_test_stem.endswith("_test"):
        clean_test_stem = clean_test_stem[:-5]
    test_dirs = {
        part.lower() for part in test_p.parent.parts if part.lower() not in _GENERIC_TEST_DIRS
    }
    test_tokens = {
        tok
        for tok in clean_test_stem.split("_")
        if len(tok) >= 2 and tok not in _GENERIC_TEST_TOKENS
    }
    test_func = test_qual.split("[", 1)[0].lower()

    score = 0
    if src_stem and clean_test_stem == src_stem:
        score += 100
    elif (
        len(src_stem) >= 3
        and len(clean_test_stem) >= 3
        and clean_test_stem.rstrip("s") == src_stem.rstrip("s")
    ):
        score += 85
    elif len(src_stem) >= 3 and src_stem in clean_test_stem:
        score += 60

    shared_dirs = len(src_dirs & test_dirs)
    score += min(50, shared_dirs * 25)
    if len(src_stem) >= 3 and src_stem in test_dirs:
        score += 15

    token_overlap = len((src_tokens | src_dirs) & test_tokens)
    score += min(45, token_overlap * 15)

    if len(src_stem) >= 3 and src_stem in test_func:
        score += 10
    if test_nodeid in file_covering_tests:
        score += 40

    extra_dirs = len(test_dirs - src_dirs)
    return (-score, extra_dirs, test_nodeid)


def rank_tests_by_affinity(
    source_rel_path: str,
    candidates: Sequence[str],
    *,
    file_covering_tests: frozenset[str] = frozenset(),
) -> list[str]:
    """Deduplicate and rank `candidates` deterministically by affinity to `source_rel_path`."""
    unique = {c for c in candidates if c}
    return sorted(
        unique,
        key=lambda nid: test_affinity_key(
            source_rel_path,
            nid,
            file_covering_tests=file_covering_tests,
        ),
    )


def active_test_files_for_nodes(nodes: Sequence[str]) -> frozenset[str]:
    """Return normalized unique test file paths referenced by `nodes`."""
    return frozenset(normalize_posix_path(n.split("::", 1)[0]) for n in nodes if n)


def resolve_mutant_tests(
    file_path: str,
    line_no: int,
    line_covering_tests: Mapping[int, Sequence[str]],
    fallback_nodes: Sequence[str],
    *,
    file_covering_tests: frozenset[str] = frozenset(),
) -> tuple[list[str], bool]:
    """Resolve `(ordered_tests, exact_line_narrowed)` via Tier 1 line coverage or Tier 2."""
    exact = line_covering_tests.get(line_no)
    if exact:
        return rank_tests_by_affinity(file_path, exact), True
    return (
        rank_tests_by_affinity(
            file_path,
            fallback_nodes,
            file_covering_tests=file_covering_tests,
        ),
        False,
    )


def plan_file_mutations(
    eligible: Sequence[tuple[FileChange, str, bool]],
    contract: Contract,
    db: EvidenceDB,
    repo_file_set: set[str],
    importers_of: Mapping[str, set[str]],
    uncovered_by_file: Mapping[str, set[int]],
    *,
    line_covering_tests: Mapping[tuple[str, int], Sequence[str]] | None = None,
    cached_test_files: Collection[str] | None = None,
) -> list[FileMutationPlan]:
    fresh_by_file: dict[str, dict[int, set[str]]] = {}
    if line_covering_tests:
        for (raw_rel, raw_ln), nodes in line_covering_tests.items():
            norm_rel = normalize_posix_path(raw_rel)
            line_no = int(raw_ln)
            if not norm_rel or line_no <= 0:
                continue
            bucket = fresh_by_file.setdefault(norm_rel, {}).setdefault(line_no, set())
            for nid in nodes:
                if nid and normalize_posix_path(nid.split("::", 1)[0]) in repo_file_set:
                    bucket.add(nid)
    cached_tfiles = (
        frozenset(normalize_posix_path(tf) for tf in cached_test_files if tf)
        if cached_test_files
        else frozenset()
    )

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
        impacted_set = set(impacted_nodes)

        fresh_for_file = fresh_by_file.get(ch.path, {})
        merged_line_cov: dict[int, set[str]] = {}
        if fresh_for_file:
            for ln, fresh_nodes in fresh_for_file.items():
                if fresh_nodes:
                    merged_line_cov.setdefault(ln, set()).update(fresh_nodes)
            if cached_tfiles:
                db_line_cov = db.covering_tests_for_file(ch.path)
                for ln, nodes in db_line_cov.items():
                    valid = [
                        nid
                        for nid in nodes
                        if normalize_posix_path(nid.split("::", 1)[0]) in cached_tfiles
                        and normalize_posix_path(nid.split("::", 1)[0]) in repo_file_set
                        and (from_ast_fallback or not impacted_set or nid in impacted_set)
                    ]
                    if valid:
                        merged_line_cov.setdefault(ln, set()).update(valid)
        else:
            db_line_cov = db.covering_tests_for_file(ch.path)
            for ln, nodes in db_line_cov.items():
                valid = [
                    nid
                    for nid in nodes
                    if normalize_posix_path(nid.split("::", 1)[0]) in repo_file_set
                    and (from_ast_fallback or not impacted_set or nid in impacted_set)
                ]
                if valid:
                    merged_line_cov.setdefault(ln, set()).update(valid)

        per_line_tuples = {
            ln: tuple(sorted(nodes)) for ln, nodes in sorted(merged_line_cov.items()) if nodes
        }
        file_cov = frozenset(nid for nodes in per_line_tuples.values() for nid in nodes)

        uncov = uncovered_by_file.get(ch.path, set()) if (impacted_nodes or file_cov) else set()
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
                line_covering_tests=per_line_tuples,
                file_covering_tests=file_cov,
            )
        )
    return plan


_MutantIdentity = tuple[str, str, str, str]


@dataclass(frozen=True)
class RankedMutant:
    file_idx: int
    mutant: MutantSpec
    sticky_priority: int


@dataclass(frozen=True)
class MutantSelection:
    selected: list[RankedMutant]
    total_candidates: int
    sticky_survivors_pinned: int
    ranked_by: str = RANKED_BY


def mutant_identity(file_path: str, operator: str, original: str, mutated: str) -> _MutantIdentity:
    return (file_path, operator, original, mutated)


def mutant_rank_key(
    sticky_priority: int, m: MutantSpec
) -> tuple[int, int, str, int, int, str, str]:
    return (
        -sticky_priority,
        -m.risk_score,
        m.file_path,
        m.line_no,
        m.col_offset,
        m.operator,
        m.mutant_id,
    )


def _match_nearest_lines(previous: Sequence[int], current: Sequence[int]) -> list[tuple[int, int]]:
    """Pair previous and current line numbers one-to-one, closest lines first."""
    pairs = sorted(
        (abs(prev_ln - cur_ln), prev_idx, cur_idx)
        for prev_idx, prev_ln in enumerate(previous)
        for cur_idx, cur_ln in enumerate(current)
    )
    used_prev: set[int] = set()
    used_cur: set[int] = set()
    matched: list[tuple[int, int]] = []
    for _dist, prev_idx, cur_idx in pairs:
        if prev_idx in used_prev or cur_idx in used_cur:
            continue
        used_prev.add(prev_idx)
        used_cur.add(cur_idx)
        matched.append((prev_idx, cur_idx))
    return matched


def resolve_unkilled_history(
    runs_oldest_first: Sequence[Sequence[MutantArtifactRecord]],
) -> dict[_MutantIdentity, list[int]]:
    """Return line numbers of mutants whose newest recorded status is not `killed`.

    Mutants are followed across runs by `(file, operator, snippets)` and paired by nearest line, so
    a survivor stays the same survivor when edits shift it and a later kill clears it.
    """
    tracked: dict[_MutantIdentity, list[tuple[int, str]]] = {}
    for records in runs_oldest_first:
        by_identity: dict[_MutantIdentity, list[MutantArtifactRecord]] = {}
        for rec in records:
            if rec.line_no is None:
                continue
            ident = mutant_identity(
                rec.file_path, rec.operator, rec.original_snippet, rec.mutated_snippet
            )
            by_identity.setdefault(ident, []).append(rec)
        for ident, recs in by_identity.items():
            known = tracked.setdefault(ident, [])
            matched = _match_nearest_lines(
                [ln for ln, _status in known], [r.line_no or 0 for r in recs]
            )
            matched_cur = {cur_idx for _prev, cur_idx in matched}
            for prev_idx, cur_idx in matched:
                known[prev_idx] = (recs[cur_idx].line_no or 0, recs[cur_idx].status)
            known.extend(
                (rec.line_no or 0, rec.status)
                for cur_idx, rec in enumerate(recs)
                if cur_idx not in matched_cur
            )
    return {
        ident: sorted(ln for ln, status in known if status not in _NON_STICKY_STATUSES)
        for ident, known in tracked.items()
        if any(status not in _NON_STICKY_STATUSES for _ln, status in known)
    }


def load_sticky_survivors(
    db: EvidenceDB,
    base_sha: str,
    *,
    exclude_run_id: str = "",
) -> dict[_MutantIdentity, list[int]]:
    """Return non-killed mutants from recent Gate 2 runs on `base_sha` as sticky survivors."""
    run_ids = db.recent_run_ids_for_base(
        base_sha, limit=STICKY_SCAN_RUNS, exclude_run_id=exclude_run_id
    )
    newest_first: list[list[MutantArtifactRecord]] = []
    for run_id in run_ids:
        if len(newest_first) >= STICKY_LOOKBACK_RUNS:
            break
        path = db.runs_dir / run_id / GATE2_MUTANTS_ARTIFACT
        if not path.is_file():
            continue
        try:
            newest_first.append(read_gate2_mutants(path))
        except ArtifactError:
            continue
    return resolve_unkilled_history(list(reversed(newest_first)))


def select_ranked_mutants(
    plan: Sequence[FileMutationPlan],
    sticky: Mapping[_MutantIdentity, Sequence[int]],
    max_mutants: int,
) -> MutantSelection:
    """Pick up to `max_mutants` by `(-sticky, -risk, path, line, col, operator, id)`."""
    candidates = [(file_idx, m) for file_idx, item in enumerate(plan) for m in item.mutants]
    pinned: set[str] = set()
    if sticky:
        by_identity: dict[_MutantIdentity, list[MutantSpec]] = {}
        for _file_idx, m in candidates:
            ident = mutant_identity(m.file_path, m.operator, m.original_snippet, m.mutated_snippet)
            by_identity.setdefault(ident, []).append(m)
        for ident, lines in sticky.items():
            current = by_identity.get(ident)
            if not current:
                continue
            for _prev_idx, cur_idx in _match_nearest_lines(lines, [m.line_no for m in current]):
                pinned.add(current[cur_idx].mutant_id)
    ranked = sorted(
        (
            RankedMutant(
                file_idx,
                m,
                STICKY_PRIORITY_PINNED if m.mutant_id in pinned else 0,
            )
            for file_idx, m in candidates
        ),
        key=lambda r: mutant_rank_key(r.sticky_priority, r.mutant),
    )
    selected = ranked[: max(0, max_mutants)]
    return MutantSelection(
        selected=selected,
        total_candidates=len(candidates),
        sticky_survivors_pinned=sum(1 for r in selected if r.sticky_priority),
    )
