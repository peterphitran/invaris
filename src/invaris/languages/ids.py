"""Language identifiers and canonical extension ownership shared by every layer."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final, Literal, TypeGuard

LanguageId = Literal["python", "typescript", "rust"]

SUPPORTED_LANGUAGES: Final[tuple[LanguageId, ...]] = ("python", "typescript", "rust")
DEFAULT_LANGUAGES: Final[tuple[str, ...]] = ("python",)
AUTO_LANGUAGES: Final = "auto"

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
