"""Change selection helpers shared by the language-neutral gate drivers."""

from __future__ import annotations

from invaris.contract import Contract, matches_any_glob
from invaris.languages.protocol import LanguageAdapter
from invaris.snapshot import FileChange, Snapshot


def owned_changes(adapter: LanguageAdapter, snapshot: Snapshot) -> list[FileChange]:
    return [c for c in snapshot.changes if c.path.endswith(adapter.extensions)]


def is_test_path(adapter: LanguageAdapter, contract: Contract, rel_path: str) -> bool:
    return matches_any_glob(rel_path, adapter.test_globs) or matches_any_glob(
        rel_path, contract.integrity.protected_test_globs
    )


def production_changes(
    adapter: LanguageAdapter, snapshot: Snapshot, contract: Contract
) -> list[FileChange]:
    return [
        c
        for c in owned_changes(adapter, snapshot)
        if c.working_content is not None
        and not is_test_path(adapter, contract, c.path)
        and not matches_any_glob(c.path, adapter.integrity_globs)
    ]


def added_test_paths(adapter: LanguageAdapter, snapshot: Snapshot, contract: Contract) -> list[str]:
    return [
        c.path
        for c in owned_changes(adapter, snapshot)
        if c.base_content is None
        and c.working_content is not None
        and is_test_path(adapter, contract, c.path)
    ]


def integrity_changes(adapter: LanguageAdapter, snapshot: Snapshot) -> list[FileChange]:
    return [c for c in snapshot.changes if matches_any_glob(c.path, adapter.integrity_globs)]


def language_paths(adapter: LanguageAdapter, snapshot: Snapshot) -> list[str]:
    owned = {c.path for c in owned_changes(adapter, snapshot)}
    owned.update(c.path for c in integrity_changes(adapter, snapshot))
    return [c.path for c in snapshot.changes if c.path in owned]
