"""Language identifiers and canonical extension ownership shared by every layer."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Final, Literal, TypeGuard

LanguageId = Literal["python", "typescript", "rust"]

SUPPORTED_LANGUAGES: Final[tuple[LanguageId, ...]] = ("python", "typescript", "rust")
DEFAULT_LANGUAGES: Final[tuple[str, ...]] = ("python",)
AUTO_LANGUAGES: Final = "auto"

LANGUAGE_MARKERS: dict[LanguageId, tuple[str, ...]] = {
    "python": ("pyproject.toml", "setup.py", "setup.cfg"),
    "typescript": ("tsconfig.json", "package.json"),
    "rust": ("Cargo.toml",),
}
_MARKER_SKIPPED_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "target", "__pycache__"})

EXTENSIONS_BY_LANGUAGE: Final[Mapping[LanguageId, tuple[str, ...]]] = MappingProxyType(
    {
        "python": (".py", ".pyi"),
        "typescript": (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"),
        "rust": (".rs",),
    }
)

LANGUAGE_BY_EXTENSION: Final[Mapping[str, LanguageId]] = MappingProxyType(
    {ext: lang for lang, exts in EXTENSIONS_BY_LANGUAGE.items() for ext in exts}
)


def is_language_id(value: object) -> TypeGuard[LanguageId]:
    return isinstance(value, str) and value in SUPPORTED_LANGUAGES


def language_for_path(rel_path: str) -> LanguageId | None:
    name = rel_path.rsplit("/", 1)[-1]
    dot = name.rfind(".")
    if dot <= 0:
        return None
    return LANGUAGE_BY_EXTENSION.get(name[dot:])


def namespaced_check_id(language: LanguageId, name: str) -> str:
    return f"{language}:{name}"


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
        if entry.name in _MARKER_SKIPPED_DIRS or entry.name.startswith("."):
            continue
        if entry.is_dir(follow_symlinks=False):
            found |= _marker_languages(Path(entry.path))
    return tuple(lang for lang in SUPPORTED_LANGUAGES if lang in found)
