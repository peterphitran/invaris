"""Backward-compatible Gate 1 facade over `invaris.gate1.*`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from invaris.adapters.base import run_command
from invaris.contract import Contract
from invaris.evidence.store import EvidenceDB
from invaris.gate1.runner import run_gate1 as _run_gate1
from invaris.gate1.selection import Gate1Result
from invaris.head_baseline import attribute_failures
from invaris.snapshot import Snapshot

__all__ = [
    "Gate1Result",
    "attribute_failures",
    "run_command",
    "run_gate1",
]


def run_gate1(
    snapshot: Snapshot,
    contract: Contract,
    db: EvidenceDB,
    run_id: str,
    *,
    no_cache: bool = False,
    env: Mapping[str, str] | None = None,
    repo_files: Sequence[str] | None = None,
    import_graph: tuple[dict[str, set[str]], dict[str, set[str]]] | None = None,
) -> Gate1Result:
    """Execute Gate 1 via `invaris.gate1.runner`, preserving module monkeypatch hooks."""
    return _run_gate1(
        snapshot,
        contract,
        db,
        run_id,
        no_cache=no_cache,
        env=env,
        repo_files=repo_files,
        import_graph=import_graph,
        run_cmd=run_command,
        attribute_failures_fn=attribute_failures,
    )
