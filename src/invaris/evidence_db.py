"""Local SQLite evidence graph, content-addressed edit-loop cache, and artifact store."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from invaris.verdict import CHECK_FAIL, CHECK_PASS, Finding

DB_REL_PATH = Path(".invaris") / "evidence.db"
RUNS_REL_DIR = Path(".invaris") / "runs"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    timestamp TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    candidate_hash TEXT NOT NULL,
    verdict TEXT NOT NULL,
    stopped_at_gate INTEGER NOT NULL,
    elapsed_ms INTEGER NOT NULL,
    raw_bytes_suppressed INTEGER NOT NULL,
    returned_tokens_est INTEGER NOT NULL,
    cache_hits INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS check_cache (
    check_key TEXT NOT NULL,
    closure_hash TEXT NOT NULL,
    tool_version TEXT NOT NULL,
    status TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    artifact_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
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
"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class EvidenceDB:
    """SQLite-backed local evidence and edit-loop cache stored under `.invaris/evidence.db`."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root.resolve()
        self.invaris_dir = self.repo_root / ".invaris"
        self.db_path = self.repo_root / DB_REL_PATH
        self.runs_dir = self.repo_root / RUNS_REL_DIR
        self.invaris_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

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
            SELECT status, summary_json, artifact_path, created_at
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
        return {
            "status": row["status"],
            "summary": summary,
            "artifact_path": row["artifact_path"],
            "created_at": row["created_at"],
        }

    def store_cache(
        self,
        check_key: str,
        closure_hash: str,
        tool_version: str,
        status: str,
        summary: dict,
        artifact_path: str,
    ) -> None:
        """Cache ONLY deterministic `pass`/`fail` outcomes (never `inconclusive`)."""
        if status not in (CHECK_PASS, CHECK_FAIL):
            return
        self._conn.execute(
            """
            INSERT OR REPLACE INTO check_cache
                (check_key, closure_hash, tool_version, status, summary_json, artifact_path,
                 created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                check_key,
                closure_hash,
                tool_version,
                status,
                json.dumps(summary, sort_keys=True),
                artifact_path,
                _utc_now(),
            ),
        )
        self._conn.commit()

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
    ) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO runs
                (run_id, timestamp, base_sha, candidate_hash, verdict, stopped_at_gate,
                 elapsed_ms, raw_bytes_suppressed, returned_tokens_est, cache_hits)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                _utc_now(),
                base_sha,
                candidate_hash,
                verdict,
                stopped_at_gate,
                elapsed_ms,
                raw_bytes_suppressed,
                returned_tokens_est,
                cache_hits,
            ),
        )
        self._conn.commit()

    def record_findings(
        self,
        run_id: str,
        findings: Sequence[tuple[Finding, str]],
    ) -> None:
        if not findings:
            return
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
        self._conn.commit()

    def get_finding(self, run_id: str, finding_id: str) -> dict | None:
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

    # --- test_impact_map helpers (Gate 1) ---

    def has_impact_map(self) -> bool:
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
        for node_id, files_dict in mapping.items():
            self._conn.execute(
                "DELETE FROM test_impact_map WHERE test_node_id = ?",
                (node_id,),
            )
            rows = [
                (node_id, fpath, json.dumps(sorted(set(lines))), sha)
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
        self._conn.commit()

    def prune_impact_map(self, valid_node_ids: set[str]) -> None:
        existing = {
            r[0]
            for r in self._conn.execute(
                "SELECT DISTINCT test_node_id FROM test_impact_map"
            ).fetchall()
        }
        stale = existing - valid_node_ids
        if stale:
            self._conn.executemany(
                "DELETE FROM test_impact_map WHERE test_node_id = ?",
                [(nid,) for nid in stale],
            )
            self._conn.commit()

    def tests_impacted_by_files(self, rel_files: Sequence[str]) -> set[str]:
        files = sorted(set(rel_files))
        if not files:
            return set()
        placeholders = ",".join("?" for _ in files)
        query = (
            "SELECT DISTINCT test_node_id FROM test_impact_map "
            f"WHERE covered_file IN ({placeholders})"
        )
        rows = self._conn.execute(query, files).fetchall()
        return {str(r[0]) for r in rows}

    def covered_files_for_test_file(self, test_file: str) -> set[str]:
        """Return all source files historically covered by any test node inside `test_file`."""
        prefix = f"{test_file}::%"
        rows = self._conn.execute(
            """
            SELECT DISTINCT covered_file
            FROM test_impact_map
            WHERE test_node_id = ? OR test_node_id LIKE ?
            """,
            (test_file, prefix),
        ).fetchall()
        return {str(r[0]) for r in rows}

    def get_stats(self) -> dict:
        agg = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_runs,
                COALESCE(SUM(raw_bytes_suppressed), 0) AS total_raw_bytes_suppressed,
                COALESCE(SUM(returned_tokens_est), 0) AS total_returned_tokens_est,
                COALESCE(SUM(cache_hits), 0) AS total_cache_hits,
                COALESCE(SUM(elapsed_ms), 0) AS total_elapsed_ms
            FROM runs
            """
        ).fetchone()
        verdicts = {
            row["verdict"]: row["cnt"]
            for row in self._conn.execute(
                "SELECT verdict, COUNT(*) AS cnt FROM runs GROUP BY verdict"
            )
        }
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
        cache_entries = self._conn.execute("SELECT COUNT(*) AS cnt FROM check_cache").fetchone()[
            "cnt"
        ]
        recent = [
            dict(r)
            for r in self._conn.execute(
                """
                SELECT run_id, timestamp, verdict, stopped_at_gate, elapsed_ms,
                       raw_bytes_suppressed, returned_tokens_est, cache_hits
                FROM runs
                ORDER BY timestamp DESC, rowid DESC
                LIMIT 5
                """
            )
        ]
        total_runs = int(agg["total_runs"])
        raw_bytes = int(agg["total_raw_bytes_suppressed"])
        returned_tokens = int(agg["total_returned_tokens_est"])
        total_elapsed = int(agg["total_elapsed_ms"])
        return {
            "db_path": str(self.db_path),
            "total_runs": total_runs,
            "verdicts": verdicts,
            "cache_entries": int(cache_entries),
            "total_cache_hits": int(agg["total_cache_hits"]),
            "total_raw_bytes_suppressed": raw_bytes,
            "total_returned_tokens_est": returned_tokens,
            "estimated_tokens_saved": max(0, (raw_bytes // 4) - returned_tokens),
            "total_elapsed_ms": total_elapsed,
            "avg_elapsed_ms": round(total_elapsed / total_runs, 1) if total_runs else 0.0,
            "findings_by_gate": by_gate,
            "findings_by_kind": by_kind,
            "recent_runs": recent,
        }
