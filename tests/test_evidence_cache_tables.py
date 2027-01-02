from __future__ import annotations

from pathlib import Path

from invaris.evidence.gc import CACHE_TABLE_COLUMNS
from invaris.evidence.schema import CACHE_TABLES
from invaris.evidence_db import EvidenceDB


def test_stats_count_an_entry_in_the_head_static_cache(tmp_path: Path) -> None:
    with EvidenceDB(tmp_path) as db:
        before = db.get_stats()["cache_entries"]
        db.store_head_static_cache(
            "abc123", "gate0.lint", "ruff 0.9", "cmd-hash", {("a.py", "E501", "too long"): 1}
        )
        assert db.get_stats()["cache_entries"] == before + 1


def test_gc_and_stats_know_every_cache_table_the_schema_creates(tmp_path: Path) -> None:
    with EvidenceDB(tmp_path) as db:
        tables = {
            row[0]
            for row in db._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            if row[0].endswith("_cache")
        }
    assert tables == set(CACHE_TABLE_COLUMNS) == set(CACHE_TABLES)
