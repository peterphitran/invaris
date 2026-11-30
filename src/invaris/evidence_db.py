"""Local SQLite evidence graph, content-addressed edit-loop cache, and artifact store."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from invaris.coverage_sqlite import (
    extract_coverage_from_sqlite,
    extract_impact_mapping_from_sqlite,
    merge_coverage_into_sqlite,
)
from invaris.evidence_query import (
    VALID_QUERY_TYPES,
    EvidenceQueryError,
    execute_query,
    query_evidence,
    safe_run_artifact,
)
from invaris.primitives import FileCoverage
from invaris.verdict import CHECK_FAIL, CHECK_PASS, CheckStatus, Finding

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
    "extract_impact_mapping_from_sqlite",
    "load_repo_stats",
    "merge_coverage_into_sqlite",
    "query_evidence",
]

DB_REL_PATH = Path(".invaris") / "evidence.db"
RUNS_REL_DIR = Path(".invaris") / "runs"
SCHEMA_VERSION = 4
_SQLITE_TIMEOUT_S = 10.0
_SQLITE_BUSY_TIMEOUT_MS = 10_000
_SQLITE_IN_CHUNK = 500
_LEGACY_TOOL_VERSION_KEY = "tool.version"
_LEGACY_HEAD_NODEIDS_KEY = "gate1.head_nodeids"
_PYTEST_FILE_KEY_PREFIX = "gate1.pytest:"
_DIFF_COV_KEY_PREFIX = "gate1.diffcov:"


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


class EvidenceDBError(RuntimeError):
    """Raised when `.invaris/evidence.db` cannot be opened, migrated, or read cleanly."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    timestamp TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    candidate_hash TEXT NOT NULL,
    verdict TEXT NOT NULL,
    stopped_at_gate INTEGER NOT NULL,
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


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class EvidenceDB:
    """SQLite-backed local evidence and edit-loop cache stored under `.invaris/evidence.db`."""

    def __init__(self, repo_root: Path, *, read_only: bool = False) -> None:
        self.repo_root = repo_root.resolve()
        self.invaris_dir = self.repo_root / ".invaris"
        self.db_path = self.repo_root / DB_REL_PATH
        self.runs_dir = self.repo_root / RUNS_REL_DIR
        self.read_only = read_only

        if read_only:
            try:
                ro_uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
                self._conn = sqlite3.connect(ro_uri, uri=True, timeout=_SQLITE_TIMEOUT_S)
                self._conn.row_factory = sqlite3.Row
                self._conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
                self._conn.execute("PRAGMA query_only=ON")
                self._conn.execute("PRAGMA temp_store=MEMORY")
                self._conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            except (OSError, sqlite3.Error) as exc:
                self._safe_close()
                raise EvidenceDBError(f"cannot open evidence DB read-only: {exc}") from exc
            return

        self.invaris_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self.db_path, timeout=_SQLITE_TIMEOUT_S)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._migrate_schema()
        except sqlite3.Error as exc:
            self._safe_close()
            raise EvidenceDBError(f"evidence DB error at {self.db_path}: {exc}") from exc

    def _safe_close(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _existing_tables(self) -> set[str]:
        return {
            str(r[0])
            for r in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

    def _has_column(self, table: str, column: str) -> bool:
        return any(str(r[1]) == column for r in self._conn.execute(f"PRAGMA table_info({table})"))

    def _migrate_schema(self) -> None:
        ver_row = self._conn.execute("PRAGMA user_version").fetchone()
        version = int(ver_row[0]) if ver_row is not None else 0
        if version >= SCHEMA_VERSION:
            tables = self._existing_tables()
            row = self._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='check_cache'"
            ).fetchone()
            if (
                row is not None
                and "coverage_json" in str(row[0])
                and {"tool_version_cache", "head_nodeids_cache"} <= tables
            ):
                return

        self._conn.executescript(_SCHEMA)
        with self._conn:
            cols = {str(r[1]) for r in self._conn.execute("PRAGMA table_info(runs)").fetchall()}
            for col, ddl in (
                ("tests_skipped", "INTEGER NOT NULL DEFAULT 0"),
                ("raw_output_tokens_est", "INTEGER NOT NULL DEFAULT 0"),
                ("tool_elapsed_ms", "INTEGER NOT NULL DEFAULT 0"),
                ("invaris_overhead_ms", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col not in cols:
                    self._conn.execute(f"ALTER TABLE runs ADD COLUMN {col} {ddl}")
            if "raw_output_tokens_est" not in cols:
                self._conn.execute(
                    "UPDATE runs SET raw_output_tokens_est = (raw_bytes_suppressed + 3) / 4 "
                    "WHERE raw_output_tokens_est = 0 AND raw_bytes_suppressed > 0"
                )
            if not self._has_column("check_cache", "coverage_json"):
                self._conn.execute("ALTER TABLE check_cache ADD COLUMN coverage_json TEXT")
            self._migrate_legacy_check_cache_namespaces()
            for idx_ddl in _INDEXES:
                self._conn.execute(idx_ddl)
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _migrate_legacy_check_cache_namespaces(self) -> None:
        """Non-destructively copy legacy tool-version and HEAD-nodeid rows to dedicated tables."""
        tool_rows = self._conn.execute(
            """
            SELECT closure_hash, summary_json, created_at
            FROM check_cache
            WHERE check_key = ?
            """,
            (_LEGACY_TOOL_VERSION_KEY,),
        ).fetchall()
        for row in tool_rows:
            try:
                parsed = json.loads(row["summary_json"])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get("version"), str):
                ver = parsed["version"]
                if ver:
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO tool_version_cache
                            (binary_sig, version, created_at)
                        VALUES (?, ?, ?)
                        """,
                        (str(row["closure_hash"]), ver, str(row["created_at"])),
                    )

        head_rows = self._conn.execute(
            """
            SELECT closure_hash, tool_version, summary_json, created_at
            FROM check_cache
            WHERE check_key = ?
            """,
            (_LEGACY_HEAD_NODEIDS_KEY,),
        ).fetchall()
        for row in head_rows:
            try:
                parsed = json.loads(row["summary_json"])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get("collected"), list):
                nodeids = [str(n) for n in parsed["collected"]]
                self._conn.execute(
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

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> EvidenceDB:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def run_dir(self, run_id: str) -> Path:
        d = self.runs_dir / run_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def write_artifact(self, run_id: str, filename: str, content: str) -> tuple[str, int]:
        """Persist raw artifact text under `.invaris/runs/<run_id>/`; return (rel_path, bytes)."""
        path = self.run_dir(run_id) / filename
        raw = content.encode("utf-8", "replace")
        path.write_bytes(raw)
        rel = path.relative_to(self.repo_root).as_posix()
        return rel, len(raw)

    def lookup_cache(
        self,
        check_key: str,
        closure_hash: str,
        tool_version: str,
    ) -> dict | None:
        row = self._conn.execute(
            """
            SELECT status, summary_json, artifact_path, created_at, coverage_json
            FROM check_cache
            WHERE check_key = ? AND closure_hash = ? AND tool_version = ?
            """,
            (check_key, closure_hash, tool_version),
        ).fetchone()
        if row is None:
            return None
        try:
            summary = json.loads(row["summary_json"])
        except json.JSONDecodeError:
            return None
        coverage_payload: dict | None = None
        raw_cov = row["coverage_json"]
        if raw_cov is not None:
            try:
                parsed_cov = json.loads(raw_cov)
                if isinstance(parsed_cov, dict):
                    coverage_payload = parsed_cov
            except json.JSONDecodeError:
                coverage_payload = None
        return {
            "status": row["status"],
            "summary": summary,
            "artifact_path": row["artifact_path"],
            "created_at": row["created_at"],
            "coverage": coverage_payload,
        }

    def store_cache(
        self,
        check_key: str,
        closure_hash: str,
        tool_version: str,
        status: str,
        summary: dict,
        artifact_path: str,
        *,
        coverage: dict | None = None,
    ) -> None:
        """Cache ONLY deterministic `pass`/`fail` outcomes (never `inconclusive`)."""
        if status not in (CHECK_PASS, CHECK_FAIL):
            return
        cov_json = (
            json.dumps(coverage, separators=(",", ":"), sort_keys=True)
            if coverage is not None
            else None
        )
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO check_cache
                    (check_key, closure_hash, tool_version, status, summary_json, artifact_path,
                     created_at, coverage_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    check_key,
                    closure_hash,
                    tool_version,
                    status,
                    json.dumps(summary, sort_keys=True),
                    artifact_path,
                    _utc_now(),
                    cov_json,
                ),
            )

    def lookup_tool_version_cache(self, binary_sig: str) -> str | None:
        """Look up cached `<binary> --version` output keyed by resolved path, mtime, and size."""
        if not binary_sig:
            return None
        if self.read_only and "tool_version_cache" not in self._existing_tables():
            return None
        row = self._conn.execute(
            "SELECT version FROM tool_version_cache WHERE binary_sig = ?",
            (binary_sig,),
        ).fetchone()
        if row is None or not isinstance(row["version"], str) or not row["version"]:
            return None
        return str(row["version"])

    def store_tool_version_cache(self, binary_sig: str, version: str) -> None:
        """Persist `<binary> --version` output in the dedicated `tool_version_cache` table."""
        if not binary_sig or not version or version == "unknown":
            return
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO tool_version_cache
                    (binary_sig, version, created_at)
                VALUES (?, ?, ?)
                """,
                (binary_sig, version, _utc_now()),
            )

    def lookup_head_nodeids_cache(self, collect_key: str, tool_version: str) -> list[str] | None:
        """Look up cached HEAD pytest nodeid collection from `head_nodeids_cache`."""
        if not collect_key:
            return None
        if self.read_only and "head_nodeids_cache" not in self._existing_tables():
            return None
        row = self._conn.execute(
            """
            SELECT nodeids_json
            FROM head_nodeids_cache
            WHERE collect_key = ? AND tool_version = ?
            """,
            (collect_key, tool_version),
        ).fetchone()
        if row is None:
            return None
        try:
            parsed = json.loads(row["nodeids_json"])
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, list):
            return None
        return [str(n) for n in parsed]

    def store_head_nodeids_cache(
        self,
        collect_key: str,
        tool_version: str,
        nodeids: Sequence[str],
    ) -> None:
        """Persist collected HEAD pytest nodeids in `head_nodeids_cache`."""
        if not collect_key:
            return
        payload = json.dumps(sorted(str(n) for n in nodeids), separators=(",", ":"))
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO head_nodeids_cache
                    (collect_key, tool_version, nodeids_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (collect_key, tool_version, payload, _utc_now()),
            )

    def lookup_static_check_cache(
        self,
        check_id: str,
        closure_hash: str,
        tool_version: str,
    ) -> StaticCheckCacheEntry | None:
        """Look up a typed Gate 0 static or integrity check outcome from `check_cache`."""
        row = self.lookup_cache(check_id, closure_hash, tool_version)
        if row is None or not isinstance(row.get("summary"), dict):
            return None
        raw_status = row.get("status")
        if raw_status == CHECK_PASS:
            status: CheckStatus = CHECK_PASS
        elif raw_status == CHECK_FAIL:
            status = CHECK_FAIL
        else:
            return None
        summary = row["summary"]
        raw_findings = summary.get("findings", [])
        if not isinstance(raw_findings, list):
            return None
        findings = tuple(dict(item) for item in raw_findings if isinstance(item, dict))
        raw_bytes = int(summary.get("raw_bytes", 0))
        raw_tokens = int(summary.get("raw_tokens", raw_bytes // 4))
        return StaticCheckCacheEntry(
            status=status,
            reason=str(summary.get("reason", "cached")),
            raw_bytes=raw_bytes,
            raw_tokens=raw_tokens,
            findings=findings,
            artifact_path=str(row.get("artifact_path") or ""),
            created_at=str(row.get("created_at") or ""),
        )

    def store_static_check_cache(
        self,
        check_id: str,
        closure_hash: str,
        tool_version: str,
        *,
        status: str,
        reason: str,
        raw_bytes: int,
        raw_tokens: int,
        findings: Sequence[Mapping[str, Any]],
        artifact_path: str,
    ) -> None:
        """Store a deterministic Gate 0 static or integrity check outcome in `check_cache`."""
        self.store_cache(
            check_id,
            closure_hash,
            tool_version,
            status,
            {
                "reason": reason,
                "raw_bytes": int(raw_bytes),
                "raw_tokens": int(raw_tokens),
                "findings": [dict(item) for item in findings],
            },
            artifact_path,
        )

    def lookup_pytest_file_cache(
        self,
        test_file: str,
        closure_hash: str,
        tool_version: str,
    ) -> PytestFileCacheEntry | None:
        """Look up a typed Gate 1 per-test-file pytest outcome and coverage payload."""
        row = self.lookup_cache(f"{_PYTEST_FILE_KEY_PREFIX}{test_file}", closure_hash, tool_version)
        if row is None or not isinstance(row.get("summary"), dict):
            return None
        raw_status = row.get("status")
        if raw_status == CHECK_PASS:
            status: CheckStatus = CHECK_PASS
        elif raw_status == CHECK_FAIL:
            status = CHECK_FAIL
        else:
            return None
        summary = row["summary"]
        raw_failures = summary.get("failures", [])
        if not isinstance(raw_failures, list):
            return None
        failures = tuple(dict(item) for item in raw_failures if isinstance(item, dict))
        raw_bytes = int(summary.get("raw_bytes", 0))
        raw_tokens = int(summary.get("raw_tokens", raw_bytes // 4))
        raw_cov = row.get("coverage")
        typed_cov: dict[str, FileCoverage] | None = None
        if isinstance(raw_cov, dict):
            typed_cov = {
                str(rel): FileCoverage.from_cache_dict(fcov)
                for rel, fcov in raw_cov.items()
                if isinstance(fcov, Mapping)
            }
        return PytestFileCacheEntry(
            status=status,
            failures=failures,
            raw_bytes=raw_bytes,
            raw_tokens=raw_tokens,
            artifact_path=str(row.get("artifact_path") or ""),
            created_at=str(row.get("created_at") or ""),
            coverage=typed_cov,
        )

    def store_pytest_file_cache(
        self,
        test_file: str,
        closure_hash: str,
        tool_version: str,
        *,
        status: str,
        failures: Sequence[Mapping[str, Any]],
        raw_bytes: int,
        raw_tokens: int,
        artifact_path: str,
        coverage: Mapping[str, FileCoverage] | None = None,
    ) -> None:
        """Store a deterministic Gate 1 per-test-file pytest result and optional coverage map."""
        cov_dict = (
            {rel: cov.to_cache_dict() for rel, cov in coverage.items()}
            if coverage is not None
            else None
        )
        self.store_cache(
            f"{_PYTEST_FILE_KEY_PREFIX}{test_file}",
            closure_hash,
            tool_version,
            status,
            {
                "failures": [dict(item) for item in failures],
                "raw_bytes": int(raw_bytes),
                "raw_tokens": int(raw_tokens),
            },
            artifact_path,
            coverage=cov_dict,
        )

    def lookup_diff_coverage_cache(
        self,
        file_path: str,
        closure_hash: str,
        tool_version: str,
    ) -> DiffCoverageCacheEntry | None:
        """Look up a typed Gate 1 per-file diff coverage calculation from `check_cache`."""
        row = self.lookup_cache(f"{_DIFF_COV_KEY_PREFIX}{file_path}", closure_hash, tool_version)
        if row is None or not isinstance(row.get("summary"), dict):
            return None
        summary = row["summary"]
        raw_lines = summary.get("missing_lines") or ()
        raw_branches = summary.get("missing_branches") or ()
        raw_pct = summary.get("pct")
        return DiffCoverageCacheEntry(
            covered=int(summary.get("covered", 0)),
            total=int(summary.get("total", 0)),
            pct=float(raw_pct) if raw_pct is not None else None,
            missing_lines=(
                tuple(int(ln) for ln in raw_lines) if isinstance(raw_lines, (list, tuple)) else ()
            ),
            missing_branches=(
                tuple(
                    (int(pair[0]), int(pair[1]))
                    for pair in raw_branches
                    if isinstance(pair, (list, tuple)) and len(pair) == 2
                )
                if isinstance(raw_branches, (list, tuple))
                else ()
            ),
            artifact_path=str(row.get("artifact_path") or ""),
            created_at=str(row.get("created_at") or ""),
        )

    def store_diff_coverage_cache(
        self,
        file_path: str,
        closure_hash: str,
        tool_version: str,
        *,
        covered: int,
        total: int,
        pct: float | None,
        missing_lines: Sequence[int],
        missing_branches: Sequence[Sequence[int]],
        artifact_path: str,
    ) -> None:
        """Store a deterministic Gate 1 per-file diff coverage entry in `check_cache`."""
        self.store_cache(
            f"{_DIFF_COV_KEY_PREFIX}{file_path}",
            closure_hash,
            tool_version,
            CHECK_PASS,
            {
                "covered": int(covered),
                "total": int(total),
                "pct": float(pct) if pct is not None else None,
                "missing_lines": [int(ln) for ln in missing_lines],
                "missing_branches": [[int(pair[0]), int(pair[1])] for pair in missing_branches],
            },
            artifact_path,
        )

    def lookup_base_probe_cache(
        self,
        base_sha: str,
        changed_test_files_hash: str,
        target_nodeids_hash: str,
        *,
        tool_version: str = "",
    ) -> dict | None:
        row = self._conn.execute(
            """
            SELECT status, summary_json, artifact_path, created_at
            FROM base_probe_cache
            WHERE base_sha = ?
              AND changed_test_files_hash = ?
              AND target_nodeids_hash = ?
            """,
            (base_sha, changed_test_files_hash, target_nodeids_hash),
        ).fetchone()
        if row is None:
            return None
        try:
            summary = json.loads(row["summary_json"])
        except json.JSONDecodeError:
            return None
        stored_ver = str(summary.get("tool_version") or "")
        if tool_version and stored_ver and stored_ver != tool_version:
            return None
        return {
            "status": row["status"],
            "summary": summary,
            "artifact_path": row["artifact_path"],
            "created_at": row["created_at"],
        }

    def store_base_probe_cache(
        self,
        base_sha: str,
        changed_test_files_hash: str,
        target_nodeids_hash: str,
        status: str,
        summary: dict,
        artifact_path: str,
    ) -> None:
        """Cache ONLY deterministic base-probe outcomes (`pass`/`fail`), never `inconclusive`."""
        if status not in (CHECK_PASS, CHECK_FAIL):
            return
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO base_probe_cache
                    (base_sha, changed_test_files_hash, target_nodeids_hash,
                     status, summary_json, artifact_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    base_sha,
                    changed_test_files_hash,
                    target_nodeids_hash,
                    status,
                    json.dumps(summary, sort_keys=True),
                    artifact_path,
                    _utc_now(),
                ),
            )

    def lookup_head_static_cache(
        self,
        base_sha: str,
        check_name: str,
        tool_version: str,
        cmd_hash: str,
    ) -> Counter[tuple[str, str, str]] | None:
        row = self._conn.execute(
            """
            SELECT counts_json
            FROM head_static_cache
            WHERE base_sha = ?
              AND check_name = ?
              AND tool_version = ?
              AND cmd_hash = ?
            """,
            (base_sha, check_name, tool_version, cmd_hash),
        ).fetchone()
        if row is None:
            return None
        try:
            raw = json.loads(row["counts_json"])
        except json.JSONDecodeError:
            return None
        if not isinstance(raw, list):
            return None
        counts: Counter[tuple[str, str, str]] = Counter()
        for entry in raw:
            if (
                not isinstance(entry, list)
                or len(entry) != 4
                or not isinstance(entry[0], str)
                or not isinstance(entry[1], str)
                or not isinstance(entry[2], str)
                or not isinstance(entry[3], int)
            ):
                return None
            if entry[3] > 0:
                counts[(entry[0], entry[1], entry[2])] = entry[3]
        return counts

    def store_head_static_cache(
        self,
        base_sha: str,
        check_name: str,
        tool_version: str,
        cmd_hash: str,
        counts: Mapping[tuple[str, str, str], int],
    ) -> None:
        payload = [[k[0], k[1], k[2], int(v)] for k, v in sorted(counts.items()) if int(v) > 0]
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO head_static_cache
                    (base_sha, check_name, tool_version, cmd_hash, counts_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    base_sha,
                    check_name,
                    tool_version,
                    cmd_hash,
                    json.dumps(payload, separators=(",", ":")),
                    _utc_now(),
                ),
            )

    def lookup_mutant_cache(
        self,
        *,
        prod_rel_path: str,
        prod_file_hash: str,
        mutant_fingerprint: str,
        mutator_version: str,
        pytest_flags_hash: str,
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT killing_test_file, killing_nodeid, killing_file_closure_hash,
                   non_test_deps_hash, module_preamble_hash, killing_nodeid_ast_hash, created_at
            FROM mutant_cache
            WHERE prod_rel_path = ?
              AND prod_file_hash = ?
              AND mutant_fingerprint = ?
              AND mutator_version = ?
              AND pytest_flags_hash = ?
            """,
            (
                prod_rel_path,
                prod_file_hash,
                mutant_fingerprint,
                mutator_version,
                pytest_flags_hash,
            ),
        ).fetchone()
        if row is None:
            return None
        return {
            "killing_test_file": str(row["killing_test_file"]),
            "killing_nodeid": (
                str(row["killing_nodeid"]) if row["killing_nodeid"] is not None else None
            ),
            "killing_file_closure_hash": str(row["killing_file_closure_hash"]),
            "non_test_deps_hash": str(row["non_test_deps_hash"]),
            "module_preamble_hash": (
                str(row["module_preamble_hash"])
                if row["module_preamble_hash"] is not None
                else None
            ),
            "killing_nodeid_ast_hash": (
                str(row["killing_nodeid_ast_hash"])
                if row["killing_nodeid_ast_hash"] is not None
                else None
            ),
            "created_at": str(row["created_at"]),
        }

    def store_mutant_cache(
        self,
        *,
        prod_rel_path: str,
        prod_file_hash: str,
        mutant_fingerprint: str,
        mutator_version: str,
        pytest_flags_hash: str,
        killing_test_file: str,
        killing_nodeid: str | None,
        killing_file_closure_hash: str,
        non_test_deps_hash: str,
        module_preamble_hash: str | None,
        killing_nodeid_ast_hash: str | None,
    ) -> None:
        """Store a deterministic `killed` mutant entry (never `survived`/`timeout`/`error`)."""
        if not (
            prod_rel_path
            and prod_file_hash
            and mutant_fingerprint
            and mutator_version
            and pytest_flags_hash
            and killing_test_file
            and killing_file_closure_hash
            and non_test_deps_hash
        ):
            return
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO mutant_cache
                    (prod_rel_path, prod_file_hash, mutant_fingerprint, mutator_version,
                     pytest_flags_hash, killing_test_file, killing_nodeid,
                     killing_file_closure_hash, non_test_deps_hash, module_preamble_hash,
                     killing_nodeid_ast_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    prod_rel_path,
                    prod_file_hash,
                    mutant_fingerprint,
                    mutator_version,
                    pytest_flags_hash,
                    killing_test_file,
                    killing_nodeid,
                    killing_file_closure_hash,
                    non_test_deps_hash,
                    module_preamble_hash,
                    killing_nodeid_ast_hash,
                    _utc_now(),
                ),
            )

    def record_run(
        self,
        *,
        run_id: str,
        base_sha: str,
        candidate_hash: str,
        verdict: str,
        stopped_at_gate: int,
        elapsed_ms: int,
        raw_bytes_suppressed: int,
        returned_tokens_est: int,
        cache_hits: int,
        tests_skipped: int = 0,
        raw_output_tokens_est: int = 0,
        tool_elapsed_ms: int = 0,
        invaris_overhead_ms: int = 0,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO runs
                    (run_id, timestamp, base_sha, candidate_hash, verdict, stopped_at_gate,
                     elapsed_ms, tool_elapsed_ms, invaris_overhead_ms, raw_bytes_suppressed,
                     raw_output_tokens_est, returned_tokens_est, cache_hits, tests_skipped)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    _utc_now(),
                    base_sha,
                    candidate_hash,
                    verdict,
                    stopped_at_gate,
                    elapsed_ms,
                    tool_elapsed_ms,
                    invaris_overhead_ms,
                    raw_bytes_suppressed,
                    raw_output_tokens_est,
                    returned_tokens_est,
                    cache_hits,
                    tests_skipped,
                ),
            )

    def record_follow_up(
        self,
        *,
        run_id: str,
        tool_name: str,
        query_type: str,
        returned_tokens_est: int,
        elapsed_ms: int,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO follow_up_events
                    (run_id, tool_name, query_type, returned_tokens_est, elapsed_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, tool_name, query_type, returned_tokens_est, elapsed_ms, _utc_now()),
            )

    def record_findings(
        self,
        run_id: str,
        findings: Sequence[tuple[Finding, str]],
    ) -> None:
        if not findings:
            return
        with self._conn:
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO findings
                    (finding_id, run_id, gate, kind, attribution, file_path, line_no,
                     root_cause_hash, summary, repro_cmd, details_path)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        f.id,
                        run_id,
                        f.gate,
                        f.kind,
                        f.attribution,
                        f.file_path,
                        f.line_no,
                        f.root_cause_hash,
                        f.summary,
                        f.reproducer,
                        details_path,
                    )
                    for f, details_path in findings
                ],
            )

    def get_finding(self, run_id: str, finding_id: str) -> dict | None:
        if self.read_only and "findings" not in self._existing_tables():
            return None
        row = self._conn.execute(
            """
            SELECT finding_id, run_id, gate, kind, attribution, file_path, line_no,
                   root_cause_hash, summary, repro_cmd, details_path
            FROM findings
            WHERE run_id = ? AND finding_id = ?
            """,
            (run_id, finding_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def has_impact_map(self) -> bool:
        if self.read_only and "test_impact_map" not in self._existing_tables():
            return False
        row = self._conn.execute("SELECT 1 FROM test_impact_map LIMIT 1").fetchone()
        return row is not None

    def update_impact_map(
        self,
        mapping: dict[str, dict[str, list[int]]],
        sha: str,
    ) -> None:
        """Replace coverage rows for each executed `test_node_id` in `mapping`."""
        if not mapping:
            return
        with self._conn:
            node_ids = list(mapping.keys())
            for i in range(0, len(node_ids), _SQLITE_IN_CHUNK):
                chunk = node_ids[i : i + _SQLITE_IN_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM test_impact_map WHERE test_node_id IN ({placeholders})",
                    chunk,
                )
            rows = [
                (node_id, fpath, json.dumps(sorted(set(lines))), sha)
                for node_id, files_dict in mapping.items()
                for fpath, lines in files_dict.items()
                if lines
            ]
            if rows:
                self._conn.executemany(
                    """
                    INSERT OR REPLACE INTO test_impact_map
                        (test_node_id, covered_file, covered_lines_json, last_updated_sha)
                    VALUES (?, ?, ?, ?)
                    """,
                    rows,
                )

    def prune_impact_map(self, valid_node_ids: set[str]) -> None:
        existing = {
            str(r[0])
            for r in self._conn.execute(
                "SELECT DISTINCT test_node_id FROM test_impact_map"
            ).fetchall()
        }
        stale = sorted(existing - valid_node_ids)
        if not stale:
            return
        with self._conn:
            for i in range(0, len(stale), _SQLITE_IN_CHUNK):
                chunk = stale[i : i + _SQLITE_IN_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM test_impact_map WHERE test_node_id IN ({placeholders})",
                    chunk,
                )

    def tests_impacted_by_files(self, rel_files: Sequence[str]) -> set[str]:
        files = sorted(set(rel_files))
        if not files:
            return set()
        if self.read_only and "test_impact_map" not in self._existing_tables():
            return set()
        impacted: set[str] = set()
        for i in range(0, len(files), _SQLITE_IN_CHUNK):
            chunk = files[i : i + _SQLITE_IN_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                "SELECT DISTINCT test_node_id FROM test_impact_map "
                f"WHERE covered_file IN ({placeholders})",
                chunk,
            ).fetchall()
            impacted.update(str(r[0]) for r in rows)
        return impacted

    def covered_files_for_test_file(self, test_file: str) -> set[str]:
        """Return all source files historically covered by any test node inside `test_file`."""
        if self.read_only and "test_impact_map" not in self._existing_tables():
            return set()
        lo = f"{test_file}::"
        hi = f"{test_file}:;"
        rows = self._conn.execute(
            """
            SELECT DISTINCT covered_file
            FROM test_impact_map
            WHERE test_node_id = ? OR (test_node_id >= ? AND test_node_id < ?)
            """,
            (test_file, lo, hi),
        ).fetchall()
        return {str(r[0]) for r in rows}

    def get_stats(self) -> dict:
        tables = self._existing_tables()
        if "runs" not in tables:
            return empty_stats(self.db_path)

        run_cols = {str(r[1]) for r in self._conn.execute("PRAGMA table_info(runs)").fetchall()}
        raw_tok_expr = (
            "COALESCE(SUM(raw_output_tokens_est), 0)"
            if "raw_output_tokens_est" in run_cols
            else "COALESCE(SUM((raw_bytes_suppressed + 3) / 4), 0)"
        )
        tool_el_expr = "COALESCE(SUM(tool_elapsed_ms), 0)" if "tool_elapsed_ms" in run_cols else "0"
        ov_el_expr = (
            "COALESCE(SUM(invaris_overhead_ms), 0)" if "invaris_overhead_ms" in run_cols else "0"
        )
        skip_expr = "COALESCE(SUM(tests_skipped), 0)" if "tests_skipped" in run_cols else "0"

        agg = self._conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_runs,
                COALESCE(SUM(raw_bytes_suppressed), 0) AS total_raw_bytes_suppressed,
                {raw_tok_expr} AS total_raw_output_tokens_est,
                COALESCE(SUM(returned_tokens_est), 0) AS total_returned_tokens_est,
                COALESCE(SUM(cache_hits), 0) AS total_cache_hits,
                {skip_expr} AS total_tests_skipped,
                COALESCE(SUM(elapsed_ms), 0) AS total_elapsed_ms,
                {tool_el_expr} AS total_tool_elapsed_ms,
                {ov_el_expr} AS total_invaris_overhead_ms
            FROM runs
            """
        ).fetchone()
        if "follow_up_events" in tables:
            fu = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total_calls,
                    COALESCE(SUM(returned_tokens_est), 0) AS total_tokens,
                    COALESCE(SUM(elapsed_ms), 0) AS total_elapsed_ms
                FROM follow_up_events
                """
            ).fetchone()
            fu_calls = int(fu["total_calls"])
            fu_tokens = int(fu["total_tokens"])
        else:
            fu_calls = 0
            fu_tokens = 0
        verdicts = {
            row["verdict"]: row["cnt"]
            for row in self._conn.execute(
                "SELECT verdict, COUNT(*) AS cnt FROM runs GROUP BY verdict"
            )
        }
        if "findings" in tables:
            by_gate = {
                str(row["gate"]): row["cnt"]
                for row in self._conn.execute(
                    "SELECT gate, COUNT(*) AS cnt FROM findings GROUP BY gate"
                )
            }
            by_kind = {
                row["kind"]: row["cnt"]
                for row in self._conn.execute(
                    "SELECT kind, COUNT(*) AS cnt FROM findings GROUP BY kind"
                )
            }
        else:
            by_gate = {}
            by_kind = {}
        cache_terms = [
            f"(SELECT COUNT(*) FROM {tbl})"
            for tbl in (
                "check_cache",
                "base_probe_cache",
                "mutant_cache",
                "head_nodeids_cache",
                "tool_version_cache",
            )
            if tbl in tables
        ]
        cache_entries = (
            int(self._conn.execute(f"SELECT {' + '.join(cache_terms)}").fetchone()[0])
            if cache_terms
            else 0
        )
        recent_cols = [
            "run_id",
            "timestamp",
            "verdict",
            "stopped_at_gate",
            "elapsed_ms",
            "tool_elapsed_ms" if "tool_elapsed_ms" in run_cols else "0 AS tool_elapsed_ms",
            "invaris_overhead_ms"
            if "invaris_overhead_ms" in run_cols
            else "0 AS invaris_overhead_ms",
            "raw_bytes_suppressed",
            "raw_output_tokens_est"
            if "raw_output_tokens_est" in run_cols
            else "(raw_bytes_suppressed + 3) / 4 AS raw_output_tokens_est",
            "returned_tokens_est",
            "cache_hits",
            "tests_skipped" if "tests_skipped" in run_cols else "0 AS tests_skipped",
        ]
        recent = [
            dict(r)
            for r in self._conn.execute(
                f"""
                SELECT {", ".join(recent_cols)}
                FROM runs
                ORDER BY timestamp DESC, rowid DESC
                LIMIT 5
                """
            )
        ]
        total_runs = int(agg["total_runs"])
        raw_bytes = int(agg["total_raw_bytes_suppressed"])
        raw_tokens = int(agg["total_raw_output_tokens_est"])
        returned_tokens = int(agg["total_returned_tokens_est"])
        total_elapsed = int(agg["total_elapsed_ms"])
        tool_elapsed = int(agg["total_tool_elapsed_ms"])
        overhead_elapsed = int(agg["total_invaris_overhead_ms"])
        failed_runs = int(verdicts.get("FAIL", 0))
        net_returned = returned_tokens + fu_tokens
        comp_ratio = round(raw_tokens / net_returned, 2) if net_returned > 0 else 0.0
        return {
            "db_path": str(self.db_path),
            "total_runs": total_runs,
            "verdicts": verdicts,
            "cache_entries": cache_entries,
            "total_cache_hits": int(agg["total_cache_hits"]),
            "tests_skipped_by_impact_or_cache": int(agg["total_tests_skipped"]),
            "total_raw_bytes_suppressed": raw_bytes,
            "total_raw_output_tokens_est": raw_tokens,
            "total_returned_tokens_est": returned_tokens,
            "follow_up_calls_total": fu_calls,
            "follow_up_calls_per_failed_run": (
                round(fu_calls / failed_runs, 2) if failed_runs > 0 else 0.0
            ),
            "follow_up_tokens_est": fu_tokens,
            "token_compression_ratio": comp_ratio,
            "estimated_tokens_saved": max(0, raw_tokens - net_returned),
            "total_elapsed_ms": total_elapsed,
            "total_tool_elapsed_ms": tool_elapsed,
            "total_invaris_overhead_ms": overhead_elapsed,
            "avg_elapsed_ms": round(total_elapsed / total_runs, 1) if total_runs else 0.0,
            "findings_by_gate": by_gate,
            "findings_by_kind": by_kind,
            "recent_runs": recent,
        }

    def _safe_run_artifact(self, run_id: str, artifact: str) -> Path:
        return safe_run_artifact(self.runs_dir, run_id, artifact)

    def query(
        self,
        query_type: str,
        *,
        run_id: str | None = None,
        finding_id: str | None = None,
        mutant_id: str | None = None,
        file_path: str | None = None,
        artifact: str | None = None,
        start_line: int = 1,
        end_line: int = 80,
        pattern: str | None = None,
        limit: int = 10,
        max_chars: int = 2000,
    ) -> dict:
        return execute_query(
            self,
            query_type,
            run_id=run_id,
            finding_id=finding_id,
            mutant_id=mutant_id,
            file_path=file_path,
            artifact=artifact,
            start_line=start_line,
            end_line=end_line,
            pattern=pattern,
            limit=limit,
            max_chars=max_chars,
        )


def empty_stats(db_path: Path) -> dict:
    """Return the canonical zero-runs ROI stats structure."""
    return {
        "db_path": str(db_path),
        "total_runs": 0,
        "verdicts": {},
        "cache_entries": 0,
        "total_cache_hits": 0,
        "tests_skipped_by_impact_or_cache": 0,
        "total_raw_bytes_suppressed": 0,
        "total_raw_output_tokens_est": 0,
        "total_returned_tokens_est": 0,
        "follow_up_calls_total": 0,
        "follow_up_calls_per_failed_run": 0.0,
        "follow_up_tokens_est": 0,
        "token_compression_ratio": 0.0,
        "estimated_tokens_saved": 0,
        "total_elapsed_ms": 0,
        "total_tool_elapsed_ms": 0,
        "total_invaris_overhead_ms": 0,
        "avg_elapsed_ms": 0.0,
        "findings_by_gate": {},
        "findings_by_kind": {},
        "recent_runs": [],
    }


def load_repo_stats(repo_root: Path) -> tuple[dict, bool]:
    """Load ROI stats for `repo_root`, returning `(stats, has_db)` without writing to disk."""
    root = repo_root.resolve()
    db_path = root / DB_REL_PATH
    if not db_path.is_file():
        return empty_stats(db_path), False
    try:
        with EvidenceDB(root, read_only=True) as db:
            if "runs" not in db._existing_tables():
                return empty_stats(db_path), False
            return db.get_stats(), True
    except EvidenceDBError as exc:
        raise EvidenceQueryError(str(exc)) from exc
