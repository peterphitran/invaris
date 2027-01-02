"""SQLite schema, migrations, exceptions, and typed cache records for `.invaris/evidence.db`."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from invaris.primitives import FileCoverage
from invaris.verdict import CheckStatus

DB_REL_PATH = Path(".invaris") / "evidence.db"
RUNS_REL_DIR = Path(".invaris") / "runs"
SCHEMA_VERSION = 5

# Every cache table `_SCHEMA` creates. Stats count their rows; gc prunes them.
CACHE_TABLES = (
    "check_cache",
    "base_probe_cache",
    "head_static_cache",
    "tool_version_cache",
    "head_nodeids_cache",
    "mutant_cache",
)
SQLITE_TIMEOUT_S = 10.0
SQLITE_BUSY_TIMEOUT_MS = 10_000
SQLITE_IN_CHUNK = 500

LEGACY_TOOL_VERSION_KEY = "tool.version"
LEGACY_HEAD_NODEIDS_KEY = "gate1.head_nodeids"
PYTEST_FILE_KEY_PREFIX = "gate1.pytest:"
DIFF_COV_KEY_PREFIX = "gate1.diffcov:"

VALID_QUERY_TYPES = (
    "list_runs",
    "finding_detail",
    "uncovered_lines",
    "mutant_diff",
    "raw_log_slice",
)


class EvidenceDBError(RuntimeError):
    """Raised when `.invaris/evidence.db` cannot be opened, migrated, or read cleanly."""


class EvidenceQueryError(ValueError):
    """Raised on invalid or unsafe read-only evidence queries."""


@dataclass(frozen=True)
class StaticCheckCacheEntry:
    """Typed cache entry for Gate 0 integrity and static check outcomes."""

    status: CheckStatus
    reason: str
    raw_bytes: int
    raw_tokens: int
    findings: tuple[dict[str, Any], ...]
    artifact_path: str
    created_at: str


@dataclass(frozen=True)
class PytestFileCacheEntry:
    """Typed cache entry for Gate 1 per-test-file pytest outcomes and coverage."""

    status: CheckStatus
    failures: tuple[dict[str, Any], ...]
    raw_bytes: int
    raw_tokens: int
    artifact_path: str
    created_at: str
    coverage: dict[str, FileCoverage] | None


@dataclass(frozen=True)
class DiffCoverageCacheEntry:
    """Typed cache entry for Gate 1 per-file diff branch coverage metrics."""

    covered: int
    total: int
    pct: float | None
    missing_lines: tuple[int, ...]
    missing_branches: tuple[tuple[int, int], ...]
    artifact_path: str
    created_at: str

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "covered": self.covered,
            "total": self.total,
            "pct": self.pct,
            "missing_lines": list(self.missing_lines),
            "missing_branches": [[a, b] for a, b in self.missing_branches],
        }


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    timestamp TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    candidate_hash TEXT NOT NULL,
    verdict TEXT NOT NULL,
    stopped_at_gate INTEGER NOT NULL,
    max_gate INTEGER NOT NULL DEFAULT 0,
    elapsed_ms INTEGER NOT NULL,
    tool_elapsed_ms INTEGER NOT NULL DEFAULT 0,
    invaris_overhead_ms INTEGER NOT NULL DEFAULT 0,
    raw_bytes_suppressed INTEGER NOT NULL,
    raw_output_tokens_est INTEGER NOT NULL DEFAULT 0,
    returned_tokens_est INTEGER NOT NULL,
    cache_hits INTEGER NOT NULL DEFAULT 0,
    tests_skipped INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS check_cache (
    check_key TEXT NOT NULL,
    closure_hash TEXT NOT NULL,
    tool_version TEXT NOT NULL,
    status TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    artifact_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    coverage_json TEXT,
    PRIMARY KEY (check_key, closure_hash, tool_version)
);

CREATE TABLE IF NOT EXISTS findings (
    finding_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    gate INTEGER NOT NULL,
    kind TEXT NOT NULL,
    attribution TEXT NOT NULL,
    file_path TEXT NOT NULL,
    line_no INTEGER,
    root_cause_hash TEXT NOT NULL,
    summary TEXT NOT NULL,
    repro_cmd TEXT NOT NULL,
    details_path TEXT NOT NULL,
    PRIMARY KEY (run_id, finding_id),
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS test_impact_map (
    test_node_id TEXT NOT NULL,
    covered_file TEXT NOT NULL,
    covered_lines_json TEXT NOT NULL,
    last_updated_sha TEXT NOT NULL,
    PRIMARY KEY (test_node_id, covered_file)
);

CREATE TABLE IF NOT EXISTS follow_up_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    query_type TEXT NOT NULL,
    returned_tokens_est INTEGER NOT NULL,
    elapsed_ms INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS base_probe_cache (
    base_sha TEXT NOT NULL,
    changed_test_files_hash TEXT NOT NULL,
    target_nodeids_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    artifact_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (base_sha, changed_test_files_hash, target_nodeids_hash)
);

CREATE TABLE IF NOT EXISTS head_static_cache (
    base_sha TEXT NOT NULL,
    check_name TEXT NOT NULL,
    tool_version TEXT NOT NULL,
    cmd_hash TEXT NOT NULL,
    counts_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (base_sha, check_name, tool_version, cmd_hash)
);

CREATE TABLE IF NOT EXISTS tool_version_cache (
    binary_sig TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS head_nodeids_cache (
    collect_key TEXT NOT NULL,
    tool_version TEXT NOT NULL,
    nodeids_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (collect_key, tool_version)
);

CREATE TABLE IF NOT EXISTS mutant_cache (
    prod_rel_path TEXT NOT NULL,
    prod_file_hash TEXT NOT NULL,
    mutant_fingerprint TEXT NOT NULL,
    mutator_version TEXT NOT NULL,
    pytest_flags_hash TEXT NOT NULL,
    killing_test_file TEXT NOT NULL,
    killing_nodeid TEXT,
    killing_file_closure_hash TEXT NOT NULL,
    non_test_deps_hash TEXT NOT NULL,
    module_preamble_hash TEXT,
    killing_nodeid_ast_hash TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (
        prod_rel_path,
        prod_file_hash,
        mutant_fingerprint,
        mutator_version,
        pytest_flags_hash
    )
);
"""

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_test_impact_covered_file "
    "ON test_impact_map(covered_file, test_node_id)",
    "CREATE INDEX IF NOT EXISTS idx_runs_timestamp ON runs(timestamp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_follow_up_run_id ON follow_up_events(run_id)",
)


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(str(r[1]) == column for r in conn.execute(f"PRAGMA table_info({table})"))


def _migrate_legacy_check_cache_namespaces(conn: sqlite3.Connection) -> None:
    """Non-destructively copy legacy tool-version and HEAD-nodeid rows to dedicated tables."""
    tool_rows = conn.execute(
        """
        SELECT closure_hash, summary_json, created_at
        FROM check_cache
        WHERE check_key = ?
        """,
        (LEGACY_TOOL_VERSION_KEY,),
    ).fetchall()
    for row in tool_rows:
        try:
            parsed = json.loads(row["summary_json"])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("version"), str):
            ver = parsed["version"]
            if ver:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO tool_version_cache
                        (binary_sig, version, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (str(row["closure_hash"]), ver, str(row["created_at"])),
                )

    head_rows = conn.execute(
        """
        SELECT closure_hash, tool_version, summary_json, created_at
        FROM check_cache
        WHERE check_key = ?
        """,
        (LEGACY_HEAD_NODEIDS_KEY,),
    ).fetchall()
    for row in head_rows:
        try:
            parsed = json.loads(row["summary_json"])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("collected"), list):
            nodeids = [str(n) for n in parsed["collected"]]
            conn.execute(
                """
                INSERT OR IGNORE INTO head_nodeids_cache
                    (collect_key, tool_version, nodeids_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    str(row["closure_hash"]),
                    str(row["tool_version"]),
                    json.dumps(nodeids, separators=(",", ":")),
                    str(row["created_at"]),
                ),
            )


def migrate_schema(conn: sqlite3.Connection) -> None:
    """Create or migrate `.invaris/evidence.db` tables and indexes to `SCHEMA_VERSION`."""
    ver_row = conn.execute("PRAGMA user_version").fetchone()
    version = int(ver_row[0]) if ver_row is not None else 0
    if version >= SCHEMA_VERSION:
        tables = existing_tables(conn)
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='check_cache'"
        ).fetchone()
        if (
            row is not None
            and "coverage_json" in str(row[0])
            and {"tool_version_cache", "head_nodeids_cache"} <= tables
            and has_column(conn, "runs", "max_gate")
        ):
            return

    conn.executescript(_SCHEMA)
    with conn:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "max_gate" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN max_gate INTEGER NOT NULL DEFAULT 0")
            conn.execute("UPDATE runs SET max_gate = stopped_at_gate")
        for col, ddl in (
            ("tests_skipped", "INTEGER NOT NULL DEFAULT 0"),
            ("raw_output_tokens_est", "INTEGER NOT NULL DEFAULT 0"),
            ("tool_elapsed_ms", "INTEGER NOT NULL DEFAULT 0"),
            ("invaris_overhead_ms", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in cols:
                conn.execute(f"ALTER TABLE runs ADD COLUMN {col} {ddl}")
        if "raw_output_tokens_est" not in cols:
            conn.execute(
                "UPDATE runs SET raw_output_tokens_est = (raw_bytes_suppressed + 3) / 4 "
                "WHERE raw_output_tokens_est = 0 AND raw_bytes_suppressed > 0"
            )
        if not has_column(conn, "check_cache", "coverage_json"):
            conn.execute("ALTER TABLE check_cache ADD COLUMN coverage_json TEXT")
        _migrate_legacy_check_cache_namespaces(conn)
        for idx_ddl in _INDEXES:
            conn.execute(idx_ddl)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
