"""Backward-compatible Gate 2 diff-scoped AST mutator facade over `invaris.gate2.*`."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence

from invaris.adapters.base import run_command
from invaris.ast_mutator import generate_mutants
from invaris.contract import Contract
from invaris.evidence.store import EvidenceDB
from invaris.gate2.execution import (
    merged_wall_ms as _merged_wall_ms,
)
from invaris.gate2.execution import (
    parse_killing_test_from_output as _parse_killing_test_from_output,
)
from invaris.gate2.planning import (
    MUTATOR_VERSION,
    Gate2Result,
)
from invaris.gate2.planning import (
    copy_repo_to_mirror as _copy_repo_to_mirror,
)
from invaris.gate2.runner import run_gate2 as _run_gate2
from invaris.snapshot import Snapshot

__all__ = [
    "MUTATOR_VERSION",
    "Gate2Result",
    "_copy_repo_to_mirror",
    "_merged_wall_ms",
    "_parse_killing_test_from_output",
    "generate_mutants",
    "run_command",
    "run_gate2",
]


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
    line_covering_tests: Mapping[tuple[str, int], Sequence[str]] | None = None,
    cached_test_files: Collection[str] | None = None,
) -> Gate2Result:
    """Execute Gate 2 via `invaris.gate2.runner`, preserving module monkeypatch hooks."""
    return _run_gate2(
        snapshot,
        contract,
        db,
        run_id,
        target_paths=target_paths,
        no_cache=no_cache,
        env=env,
        repo_files=repo_files,
        import_graph=import_graph,
        known_counts_by_file=known_counts_by_file,
        pytest_version=pytest_version,
        line_covering_tests=line_covering_tests,
        cached_test_files=cached_test_files,
        run_cmd=run_command,
    )
