"""Static language adapter registry with a scoped test override."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from invaris.languages.ids import SUPPORTED_LANGUAGES, LanguageId
from invaris.languages.protocol import LanguageAdapter
from invaris.languages.python_adapter import PYTHON_ADAPTER
from invaris.languages.rust_adapter import RUST_ADAPTER
from invaris.languages.typescript_adapter import TYPESCRIPT_ADAPTER

LANGUAGE_REGISTRY: dict[LanguageId, LanguageAdapter] = {
    PYTHON_ADAPTER.language_id: PYTHON_ADAPTER,
    TYPESCRIPT_ADAPTER.language_id: TYPESCRIPT_ADAPTER,
    RUST_ADAPTER.language_id: RUST_ADAPTER,
}


def register_adapter(adapter: LanguageAdapter) -> None:
    LANGUAGE_REGISTRY[adapter.language_id] = adapter


def get_adapter(language_id: LanguageId) -> LanguageAdapter | None:
    return LANGUAGE_REGISTRY.get(language_id)


def list_adapters() -> tuple[LanguageAdapter, ...]:
    return tuple(
        LANGUAGE_REGISTRY[lang] for lang in SUPPORTED_LANGUAGES if lang in LANGUAGE_REGISTRY
    )


@contextmanager
def override_adapters(*adapters: LanguageAdapter) -> Iterator[None]:
    saved = dict(LANGUAGE_REGISTRY)
    try:
        for adapter in adapters:
            register_adapter(adapter)
        yield
    finally:
        LANGUAGE_REGISTRY.clear()
        LANGUAGE_REGISTRY.update(saved)
