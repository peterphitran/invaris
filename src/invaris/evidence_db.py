"""Backward-compatible public facade over `invaris.evidence.*` and `invaris.evidence_query`."""

from __future__ import annotations

from invaris.coverage_sqlite import (
    extract_coverage_from_sqlite,
    extract_covering_tests_from_sqlite,
    extract_impact_mapping_from_sqlite,
    merge_coverage_into_sqlite,
    normalize_coverage_context,
)
from invaris.evidence.runs import empty_stats
from invaris.evidence.schema import (
    DB_REL_PATH,
    RUNS_REL_DIR,
    SCHEMA_VERSION,
    VALID_QUERY_TYPES,
    DiffCoverageCacheEntry,
    EvidenceDBError,
    EvidenceQueryError,
    PytestFileCacheEntry,
    StaticCheckCacheEntry,
)
from invaris.evidence.store import EvidenceDB, load_repo_stats
from invaris.evidence_query import query_evidence

__all__ = [
    "DB_REL_PATH",
    "RUNS_REL_DIR",
    "SCHEMA_VERSION",
    "VALID_QUERY_TYPES",
    "DiffCoverageCacheEntry",
    "EvidenceDB",
    "EvidenceDBError",
    "EvidenceQueryError",
    "PytestFileCacheEntry",
    "StaticCheckCacheEntry",
    "empty_stats",
    "extract_coverage_from_sqlite",
    "extract_covering_tests_from_sqlite",
    "extract_impact_mapping_from_sqlite",
    "load_repo_stats",
    "merge_coverage_into_sqlite",
    "normalize_coverage_context",
    "query_evidence",
]
