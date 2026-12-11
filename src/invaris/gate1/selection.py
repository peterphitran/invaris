"""Gate 1 result model, impact-based test selection, and per-test-file cache lookup/storage."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from invaris.contract import Contract, matches_any_glob
from invaris.dedup import TestFailure
from invaris.evidence.store import EvidenceDB
from invaris.import_graph import PYTEST_CONFIG_FILES, bfs, under_any_dir
from invaris.paths import is_dot_artifact_path, strip_dot_slash
from invaris.primitives import FileCoverage
from invaris.snapshot import FileChange, Snapshot, changed_line_numbers
from invaris.verdict import CheckOutcome, Finding

_PURE_DOC_SUFFIXES = frozenset({".md", ".rst", ".adoc"})
_PURE_DOC_NAMES = frozenset(
    {
        "LICENSE",
        "LICENSE.md",
        "LICENSE.txt",
        "COPYING",
        "NOTICE",
        "CHANGELOG",
        "CHANGELOG.md",
        "README",
        "README.md",
        "README.rst",
        "README.txt",
        ".gitignore",
        ".gitattributes",
        ".editorconfig",
        "AGENTS.md",
        "CLAUDE.md",
    }
)


@dataclass
class Gate1Result:
    outcomes: list[CheckOutcome]
    pre_existing_findings: list[Finding] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    total_tests: int = 0
    ran_tests: int = 0
    cached_tests: int = 0
    skipped_by_impact: int = 0
    cache_hits: int = 0
    diff_branch_cov_pct: float | None = None
    raw_bytes_suppressed: int = 0
    raw_tokens_est: int = 0
    elapsed_ms: int = 0
    tool_elapsed_ms: int = 0
    findings_details_path: str = ""
    collected_counts_by_file: dict[str, int] = field(default_factory=dict)
    collected_by_file: dict[str, list[str]] = field(default_factory=dict)
    pytest_version: str = ""
    python_exe: str = ""
    tool_version: str = ""
    base_probe_summary: str = ""
    covering_tests_by_line: dict[tuple[str, int], list[str]] = field(default_factory=dict)
    cached_test_files: frozenset[str] = frozenset()

    @property
    def tests_skipped_by_impact_or_cache(self) -> int:
        return self.skipped_by_impact + self.cached_tests

    def summary_line(self, gate_verdict: str) -> str:
        cov_str = (
            f"{self.diff_branch_cov_pct:.0f}%" if self.diff_branch_cov_pct is not None else "n/a"
        )
        sec = self.elapsed_ms / 1000.0
        parts = [f"ran: {self.ran_tests}/{self.total_tests} tests"]
        if self.cached_tests:
            parts.append(f"cached: {self.cached_tests}")
        parts.append(f"diff_branch_cov: {cov_str}")
        if self.base_probe_summary:
            parts.append(f"base_probe: {self.base_probe_summary}")
        parts.append(f"{sec:.2f}s")
        return f"{gate_verdict} ({', '.join(parts)})"


def is_pure_doc_or_meta_file(rel_path: str) -> bool:
    norm = strip_dot_slash(rel_path)
    if is_dot_artifact_path(norm):
        return True
    p = Path(norm)
    if p.suffix.lower() in _PURE_DOC_SUFFIXES:
        return True
    if p.name in _PURE_DOC_NAMES:
        return True
    return norm.startswith("docs/") and p.suffix.lower() == ".txt"


def select_impacted_tests(
    snapshot: Snapshot,
    contract: Contract,
    db: EvidenceDB,
    collected_nodeids: list[str],
    importers_of: Mapping[str, set[str]],
    gaps: list[str],
) -> tuple[list[str], bool, bool, bool]:
    """Return `(selected_nodes, warm, seeding_run, from_file_level_ast)`."""
    changed_py = [c.path for c in snapshot.changes if c.path.endswith((".py", ".pyi"))]
    changed_non_py = [
        c.path
        for c in snapshot.changes
        if not c.path.endswith((".py", ".pyi")) and not is_pure_doc_or_meta_file(c.path)
    ]
    changed_conftest_dirs = [
        "" if str(Path(c.path).parent) in ("", ".") else Path(c.path).parent.as_posix()
        for c in snapshot.changes
        if Path(c.path).name == "conftest.py"
    ]
    pytest_cfg_changed = any(c.path in PYTEST_CONFIG_FILES for c in snapshot.changes)
    total_tests = len(collected_nodeids)
    collected_set = set(collected_nodeids)
    warm = db.has_impact_map()

    if not warm:
        if total_tests <= contract.budgets.cold_start_max_tests:
            return list(collected_nodeids), False, True, False
        gaps.append(
            f"impact_map_partial: {total_tests} tests exceed cold_start_max_tests "
            f"({contract.budgets.cold_start_max_tests}); using AST import-graph selection."
        )
        affected = bfs(changed_py, importers_of)
        selected_set = {
            nid
            for nid in collected_nodeids
            if nid.split("::", 1)[0] in affected
            or under_any_dir(nid.split("::", 1)[0], changed_conftest_dirs)
        }
        if pytest_cfg_changed or changed_non_py or (not selected_set and not changed_py):
            return collected_nodeids[: contract.budgets.cold_start_max_tests], False, True, False
        return sorted(selected_set), False, True, True

    db.prune_impact_map(collected_set)
    if pytest_cfg_changed or changed_non_py:
        return list(collected_nodeids), True, False, False
    affected = bfs(changed_py, importers_of)
    from_map = db.tests_impacted_by_files(sorted(affected))
    from_ast = {nid for nid in collected_nodeids if nid.split("::", 1)[0] in affected}
    from_conftest = {
        nid
        for nid in collected_nodeids
        if under_any_dir(nid.split("::", 1)[0], changed_conftest_dirs)
    }
    return sorted((from_map | from_ast | from_conftest) & collected_set), True, False, False


def eligible_prod_changes(
    snapshot: Snapshot,
    contract: Contract,
) -> list[tuple[FileChange, str, float, set[int]]]:
    """Return `(change, tier, min_cov, changed_lines)` for changed prod files needing diff cov."""
    out: list[tuple[FileChange, str, float, set[int]]] = []
    for ch in snapshot.changes:
        if not ch.path.endswith(".py") or ch.working_content is None:
            continue
        if matches_any_glob(ch.path, contract.integrity.protected_test_globs):
            continue
        if Path(ch.path).name == "conftest.py":
            continue
        tier = contract.risk_tier_for(ch.path)
        min_cov = contract.gate1.min_coverage_for_tier(tier)
        if min_cov <= 0.0:
            continue
        changed_l = changed_line_numbers(ch)
        if not changed_l:
            continue
        out.append((ch, tier, min_cov, changed_l))
    return out


def lookup_cached_test_files(
    file_groups: Mapping[str, list[str]],
    closure_fn: Callable[[str, Sequence[str]], str],
    db: EvidenceDB,
    tool_ver: str,
    *,
    bypass_cache: bool,
    queue_on_miss: bool,
    maps_to_changed_fn: Callable[[str], bool] | None = None,
    closure_hashes_out: dict[str, str] | None = None,
) -> tuple[
    int,
    int,
    list[TestFailure],
    list[str],
    int,
    int,
    bool,
    dict[str, dict[str, FileCoverage]],
]:
    """Look up per-test-file cache hits and collect remaining nodes to run."""
    cache_hits = cached_tests = raw_bytes = raw_tokens = 0
    cached_failures: list[TestFailure] = []
    nodes_to_run: list[str] = []
    cached_cov_by_file: dict[str, dict[str, FileCoverage]] = {}
    all_hit = True
    for tfile, fnodes in sorted(file_groups.items()):
        chash = closure_fn(tfile, fnodes)
        if closure_hashes_out is not None:
            closure_hashes_out[tfile] = chash
        hit = None if bypass_cache else db.lookup_pytest_file_cache(tfile, chash, tool_ver)
        if (
            hit is not None
            and hit.coverage is None
            and maps_to_changed_fn is not None
            and maps_to_changed_fn(tfile)
        ):
            hit = None
        if hit is not None:
            cache_hits += 1
            cached_tests += len(fnodes)
            for raw_f in hit.failures:
                cached_failures.append(TestFailure.from_plugin_dict(raw_f))
            raw_bytes += hit.raw_bytes
            raw_tokens += hit.raw_tokens
            if hit.coverage is not None:
                cached_cov_by_file[tfile] = hit.coverage
        else:
            all_hit = False
            if queue_on_miss:
                nodes_to_run.extend(fnodes)
    return (
        cache_hits,
        cached_tests,
        cached_failures,
        nodes_to_run,
        raw_bytes,
        raw_tokens,
        all_hit,
        cached_cov_by_file,
    )


def store_test_file_cache(
    db: EvidenceDB,
    tfile: str,
    fnodes: Sequence[str],
    closure_hash: str,
    tool_ver: str,
    status: str,
    failures_payload: list[dict],
    pytest_bytes: int,
    pytest_tokens: int,
    n_ran_total: int,
    artifact_path: str,
    *,
    coverage_payload: Mapping[str, FileCoverage] | None = None,
) -> None:
    share_b = max(1, (pytest_bytes * len(fnodes)) // n_ran_total)
    share_t = max(1, (pytest_tokens * len(fnodes)) // n_ran_total)
    db.store_pytest_file_cache(
        tfile,
        closure_hash,
        tool_ver,
        status=status,
        failures=failures_payload,
        raw_bytes=share_b,
        raw_tokens=share_t,
        artifact_path=artifact_path,
        coverage=coverage_payload,
    )
