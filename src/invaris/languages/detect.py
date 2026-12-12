"""Repository language detection and per-language change partitioning."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import replace
from pathlib import Path

from invaris.languages.ids import (
    AUTO_LANGUAGES,
    LANGUAGE_MARKERS,
    SUPPORTED_LANGUAGES,
    LanguageId,
    detect_repo_languages,
    language_for_path,
)
from invaris.snapshot import FileChange, Snapshot

__all__ = [
    "LANGUAGE_MARKERS",
    "detect_repo_languages",
    "narrow_snapshot",
    "partition_changes_by_language",
    "resolve_active_languages",
]


def partition_changes_by_language(
    changes: Sequence[FileChange],
) -> dict[LanguageId, list[FileChange]]:
    buckets: dict[LanguageId, list[FileChange]] = {}
    for change in changes:
        language = language_for_path(change.path)
        if language is not None:
            buckets.setdefault(language, []).append(change)
    return buckets


def narrow_snapshot(snapshot: Snapshot, paths: Collection[str]) -> Snapshot:
    keep = frozenset(paths)
    return replace(snapshot, changes=[c for c in snapshot.changes if c.path in keep])


def resolve_active_languages(
    configured: Sequence[str],
    repo_root: Path,
    changes: Sequence[FileChange],
) -> tuple[LanguageId, ...]:
    if tuple(configured) == (AUTO_LANGUAGES,):
        found = set(detect_repo_languages(repo_root)) | set(partition_changes_by_language(changes))
    else:
        found = {lang for lang in SUPPORTED_LANGUAGES if lang in configured}
    ordered = tuple(lang for lang in SUPPORTED_LANGUAGES if lang in found)
    return ordered or ("python",)
