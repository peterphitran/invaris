"""Repository language detection and per-language change partitioning."""

from __future__ import annotations

import os
from collections.abc import Collection, Sequence
from dataclasses import replace
from pathlib import Path

from invaris.languages.ids import (
    AUTO_LANGUAGES,
    SUPPORTED_LANGUAGES,
    LanguageId,
    language_for_path,
)
from invaris.snapshot import FileChange, Snapshot

LANGUAGE_MARKERS: dict[LanguageId, tuple[str, ...]] = {
    "python": ("pyproject.toml", "setup.py", "setup.cfg"),
    "typescript": ("tsconfig.json", "package.json"),
    "rust": ("Cargo.toml",),
}

_SKIPPED_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "target", "__pycache__"})


def _marker_languages(directory: Path) -> set[LanguageId]:
    found: set[LanguageId] = set()
    for language, markers in LANGUAGE_MARKERS.items():
        if any((directory / marker).is_file() for marker in markers):
            found.add(language)
    return found


def detect_repo_languages(repo_root: Path) -> tuple[LanguageId, ...]:
    found = _marker_languages(repo_root)
    try:
        children = sorted(os.scandir(repo_root), key=lambda entry: entry.name)
    except OSError:
        children = []
    for entry in children:
        if entry.name in _SKIPPED_DIRS or entry.name.startswith("."):
            continue
        if entry.is_dir(follow_symlinks=False):
            found |= _marker_languages(Path(entry.path))
    return tuple(lang for lang in SUPPORTED_LANGUAGES if lang in found)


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
