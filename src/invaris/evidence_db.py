"""Local SQLite evidence graph, content-addressed edit-loop cache, and artifact store."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from invaris.verdict import CHECK_FAIL, CHECK_PASS, Finding, estimate_tokens

DB_REL_PATH = Path(".invaris") / "evidence.db"
RUNS_REL_DIR = Path(".invaris") / "runs"
VALID_QUERY_TYPES = (
    "list_runs",
    "finding_detail",
    "uncovered_lines",
    "mutant_diff",
    "raw_log_slice",
)


class EvidenceQueryError(ValueError):
    """Raised on invalid or unsafe read-only evidence queries."""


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
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(runs)").fetchall()}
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
        cc_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(check_cache)").fetchall()}
        if "coverage_json" not in cc_cols:
            self._conn.execute("ALTER TABLE check_cache ADD COLUMN coverage_json TEXT")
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
        self._conn.commit()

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
        self._conn.commit()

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
        self._conn.commit()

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
        tests_skipped: int = 0,
        raw_output_tokens_est: int = 0,
        tool_elapsed_ms: int = 0,
        invaris_overhead_ms: int = 0,
    ) -> None:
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
        self._conn.commit()

    def record_follow_up(
        self,
        *,
        run_id: str,
        tool_name: str,
        query_type: str,
        returned_tokens_est: int,
        elapsed_ms: int,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO follow_up_events
                (run_id, tool_name, query_type, returned_tokens_est, elapsed_ms, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, tool_name, query_type, returned_tokens_est, elapsed_ms, _utc_now()),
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
                COALESCE(SUM(raw_output_tokens_est), 0) AS total_raw_output_tokens_est,
                COALESCE(SUM(returned_tokens_est), 0) AS total_returned_tokens_est,
                COALESCE(SUM(cache_hits), 0) AS total_cache_hits,
                COALESCE(SUM(tests_skipped), 0) AS total_tests_skipped,
                COALESCE(SUM(elapsed_ms), 0) AS total_elapsed_ms,
                COALESCE(SUM(tool_elapsed_ms), 0) AS total_tool_elapsed_ms,
                COALESCE(SUM(invaris_overhead_ms), 0) AS total_invaris_overhead_ms
            FROM runs
            """
        ).fetchone()
        fu = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_calls,
                COALESCE(SUM(returned_tokens_est), 0) AS total_tokens,
                COALESCE(SUM(elapsed_ms), 0) AS total_elapsed_ms
            FROM follow_up_events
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
        cache_entries = (
            self._conn.execute("SELECT COUNT(*) AS cnt FROM check_cache").fetchone()["cnt"]
            + self._conn.execute("SELECT COUNT(*) AS cnt FROM base_probe_cache").fetchone()["cnt"]
            + self._conn.execute("SELECT COUNT(*) AS cnt FROM mutant_cache").fetchone()["cnt"]
        )
        recent = [
            dict(r)
            for r in self._conn.execute(
                """
                SELECT run_id, timestamp, verdict, stopped_at_gate, elapsed_ms,
                       tool_elapsed_ms, invaris_overhead_ms, raw_bytes_suppressed,
                       raw_output_tokens_est, returned_tokens_est, cache_hits, tests_skipped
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
        fu_calls = int(fu["total_calls"])
        fu_tokens = int(fu["total_tokens"])
        failed_runs = int(verdicts.get("FAIL", 0))
        net_returned = returned_tokens + fu_tokens
        comp_ratio = round(raw_tokens / net_returned, 2) if net_returned > 0 else 0.0
        return {
            "db_path": str(self.db_path),
            "total_runs": total_runs,
            "verdicts": verdicts,
            "cache_entries": int(cache_entries),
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

    # --- Bounded read-only Code-Mode `query_evidence` operations ---

    def _safe_run_artifact(self, run_id: str, artifact: str) -> Path:
        if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
            raise EvidenceQueryError(f"invalid run_id {run_id!r}")
        if not artifact or "/" in artifact or "\\" in artifact or ".." in artifact:
            raise EvidenceQueryError(f"invalid artifact name {artifact!r}")
        base = (self.runs_dir / run_id).resolve()
        target = (base / artifact).resolve()
        if not target.is_relative_to(base):
            raise EvidenceQueryError("artifact path escapes run directory")
        return target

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
        if query_type not in VALID_QUERY_TYPES:
            raise EvidenceQueryError(
                f"unknown query_type {query_type!r}; expected one of {VALID_QUERY_TYPES}"
            )
        capped_chars = max(100, min(int(max_chars), 8000))

        if query_type == "list_runs":
            lim = max(1, min(int(limit), 50))
            rows = [
                dict(r)
                for r in self._conn.execute(
                    """
                    SELECT run_id, timestamp, base_sha, verdict, stopped_at_gate, elapsed_ms,
                           raw_bytes_suppressed, returned_tokens_est, cache_hits, tests_skipped
                    FROM runs
                    ORDER BY timestamp DESC, rowid DESC
                    LIMIT ?
                    """,
                    (lim,),
                )
            ]
            return {"query_type": query_type, "count": len(rows), "runs": rows}

        if not run_id:
            raise EvidenceQueryError(f"query_type {query_type!r} requires `run_id`")

        if query_type == "finding_detail":
            if not finding_id:
                raise EvidenceQueryError("finding_detail requires `finding_id`")
            row = self.get_finding(run_id, finding_id)
            if row is None:
                raise EvidenceQueryError(f"finding {finding_id!r} not found in run {run_id!r}")
            details_text = ""
            extra: dict = {}
            dpath = self.repo_root / row["details_path"] if row["details_path"] else None
            if dpath is not None and dpath.is_file():
                raw = dpath.read_text(encoding="utf-8", errors="replace")
                if dpath.suffix == ".json":
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, list):
                            for rec in parsed:
                                if isinstance(rec, dict) and (
                                    rec.get("root_cause_hash") == row["root_cause_hash"]
                                    or rec.get("finding_id") == finding_id
                                ):
                                    extra = {}
                                    for k, v in rec.items():
                                        if k in ("longrepr_sample", "unified_diff"):
                                            continue
                                        if isinstance(v, list) and len(v) > 10:
                                            extra[k] = v[:10]
                                            extra[f"{k}_total"] = len(v)
                                        else:
                                            extra[k] = v
                                    details_text = str(
                                        rec.get("longrepr_sample")
                                        or rec.get("unified_diff")
                                        or json.dumps(rec, indent=2)
                                    )
                                    break
                    except json.JSONDecodeError:
                        details_text = raw
                if not details_text:
                    details_text = raw
            truncated = len(details_text) > capped_chars
            return {
                "query_type": query_type,
                "finding": row,
                "metadata": extra,
                "details": details_text[:capped_chars],
                "truncated": truncated,
            }

        if query_type == "uncovered_lines":
            dc_path = self._safe_run_artifact(run_id, "gate1.diff_coverage.json")
            if not dc_path.is_file():
                return {
                    "query_type": query_type,
                    "run_id": run_id,
                    "files": [],
                    "note": "no diff coverage artifact recorded for this run",
                }
            records = json.loads(dc_path.read_text(encoding="utf-8"))
            if file_path:
                norm = file_path.replace("\\", "/").lstrip("./")
                records = [r for r in records if r.get("file") == norm]
            return {"query_type": query_type, "run_id": run_id, "files": records}

        if query_type == "mutant_diff":
            mpath = self._safe_run_artifact(run_id, "gate2.mutants.json")
            if not mpath.is_file():
                raise EvidenceQueryError(f"no Gate 2 mutant artifact for run {run_id!r}")
            records = json.loads(mpath.read_text(encoding="utf-8"))
            rc_hash = None
            if finding_id:
                row = self.get_finding(run_id, finding_id)
                if row is None:
                    raise EvidenceQueryError(f"finding {finding_id!r} not found in run {run_id!r}")
                rc_hash = row["root_cause_hash"]
            matched = None
            for rec in records:
                if mutant_id and rec.get("mutant_id") == mutant_id:
                    matched = rec
                    break
                if finding_id and (
                    rec.get("finding_id") == finding_id
                    or (rc_hash and rec.get("root_cause_hash") == rc_hash)
                ):
                    matched = rec
                    break
            if matched is None:
                raise EvidenceQueryError(
                    f"no matching mutant for finding_id={finding_id!r}, mutant_id={mutant_id!r}"
                )
            diff_text = str(matched.get("unified_diff") or "")
            raw_impacted = list(matched.get("impacted_tests") or [])
            return {
                "query_type": query_type,
                "run_id": run_id,
                "finding_id": finding_id or matched.get("finding_id", ""),
                "mutant_id": matched.get("mutant_id", ""),
                "file_path": matched.get("file_path", ""),
                "line_no": matched.get("line_no"),
                "operator": matched.get("operator", ""),
                "status": matched.get("status", ""),
                "original_snippet": matched.get("original_snippet", ""),
                "mutated_snippet": matched.get("mutated_snippet", ""),
                "impacted_tests_total": len(raw_impacted),
                "impacted_tests": raw_impacted[:10],
                "unified_diff": diff_text[:capped_chars],
                "truncated": len(diff_text) > capped_chars,
            }

        # query_type == "raw_log_slice"
        if not artifact:
            raise EvidenceQueryError("raw_log_slice requires `artifact` (e.g. 'gate1.pytest.log')")
        art_path = self._safe_run_artifact(run_id, artifact)
        if not art_path.is_file():
            avail = (
                sorted(p.name for p in (self.runs_dir / run_id).iterdir() if p.is_file())
                if (self.runs_dir / run_id).is_dir()
                else []
            )
            raise EvidenceQueryError(
                f"artifact {artifact!r} not found in {run_id!r}; available: {avail}"
            )
        all_lines = art_path.read_text(encoding="utf-8", errors="replace").splitlines()
        total_lines = len(all_lines)
        if pattern:
            try:
                rx = re.compile(pattern)
            except re.error as exc:
                raise EvidenceQueryError(f"invalid regex pattern: {exc}") from exc
            selected = [
                f"{idx}: {ln}" for idx, ln in enumerate(all_lines, start=1) if rx.search(ln)
            ][:200]
        else:
            s = max(1, int(start_line))
            e = min(total_lines, max(s, min(int(end_line), s + 199)))
            selected = [f"{idx}: {all_lines[idx - 1]}" for idx in range(s, e + 1)]
        joined = "\n".join(selected)
        truncated = len(joined) > capped_chars
        return {
            "query_type": query_type,
            "run_id": run_id,
            "artifact": artifact,
            "total_lines": total_lines,
            "returned_lines": len(selected),
            "content": joined[:capped_chars],
            "truncated": truncated,
        }


def _norm_rel_path(raw_path: str, root: Path) -> str:
    p = Path(raw_path)
    try:
        resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
        return resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        return raw_path.replace("\\", "/").lstrip("./")


def _decode_numbits(numbits: bytes) -> list[int]:
    lines: list[int] = []
    for byte_idx, byte_val in enumerate(numbits):
        if byte_val:
            base_ln = byte_idx * 8
            for bit in range(8):
                if byte_val & (1 << bit):
                    lines.append(base_ln + bit)
    return lines


def _encode_numbits(lines: Iterable[int]) -> bytes:
    pos = [int(ln) for ln in lines if int(ln) > 0]
    if not pos:
        return b""
    buf = bytearray(max(pos) // 8 + 1)
    for ln in pos:
        buf[ln // 8] |= 1 << (ln % 8)
    return bytes(buf)


def extract_coverage_from_sqlite(
    cov_data_file: Path,
    repo_root: Path,
) -> tuple[
    dict[str, dict[str, list[int]]],
    dict[str, dict[str, dict[str, list[Any]]]],
    dict[str, dict[str, list[Any]]],
    bool,
]:
    """Read impact map, per-test-file coverage, and import-time coverage from `.coverage` SQLite.

    Returns `(impact_map, test_file_cov, import_cov, ok)`:
    - `impact_map`: `{test_node_id: {rel_file: [lines...]}}` (non-empty test contexts only)
    - `test_file_cov`: `{test_file: {rel_file: {"lines": [...], "arcs": [[fromno, tono], ...]}}}`
    - `import_cov`: `{rel_file: {"lines": [...], "arcs": [[fromno, tono], ...]}}` (context `""`)
    - `ok`: `True` when `cov_data_file` was a readable coverage SQLite DB.
    """
    if not cov_data_file.is_file():
        return {}, {}, {}, False
    root = repo_root.resolve()

    impact_lines: dict[str, dict[str, set[int]]] = {}
    tf_lines: dict[str, dict[str, set[int]]] = {}
    tf_arcs: dict[str, dict[str, set[tuple[int, int]]]] = {}
    import_lines: dict[str, set[int]] = {}
    import_arcs: dict[str, set[tuple[int, int]]] = {}

    conn = sqlite3.connect(str(cov_data_file))
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "context" not in tables or "file" not in tables:
            return {}, {}, {}, False
        contexts = {
            int(cid): str(ctx) for cid, ctx in conn.execute("SELECT id, context FROM context")
        }
        files = {
            int(fid): _norm_rel_path(str(fpath), root)
            for fid, fpath in conn.execute("SELECT id, path FROM file")
        }
        saw_arc = False
        if "arc" in tables:
            for fid, cid, fromno, tono in conn.execute(
                "SELECT file_id, context_id, fromno, tono FROM arc"
            ):
                saw_arc = True
                ctx = contexts.get(cid)
                rel = files.get(fid)
                if ctx is None or not rel or ctx == "__invaris_cached__":
                    continue
                pair = (int(fromno), int(tono))
                if ctx == "":
                    import_arcs.setdefault(rel, set()).add(pair)
                    if pair[0] > 0:
                        import_lines.setdefault(rel, set()).add(pair[0])
                    if pair[1] > 0:
                        import_lines.setdefault(rel, set()).add(pair[1])
                else:
                    tfile = ctx.split("::", 1)[0].replace("\\", "/").lstrip("./")
                    tf_arcs.setdefault(tfile, {}).setdefault(rel, set()).add(pair)
                    imp_s = impact_lines.setdefault(ctx, {}).setdefault(rel, set())
                    tf_s = tf_lines.setdefault(tfile, {}).setdefault(rel, set())
                    if pair[0] > 0:
                        imp_s.add(pair[0])
                        tf_s.add(pair[0])
                    if pair[1] > 0:
                        imp_s.add(pair[1])
                        tf_s.add(pair[1])
        if not saw_arc and "line_bits" in tables:
            for fid, cid, numbits in conn.execute(
                "SELECT file_id, context_id, numbits FROM line_bits"
            ):
                ctx = contexts.get(cid)
                rel = files.get(fid)
                if ctx is None or not rel or not numbits or ctx == "__invaris_cached__":
                    continue
                decoded = _decode_numbits(bytes(numbits))
                if not decoded:
                    continue
                if ctx == "":
                    import_lines.setdefault(rel, set()).update(decoded)
                else:
                    tfile = ctx.split("::", 1)[0].replace("\\", "/").lstrip("./")
                    impact_lines.setdefault(ctx, {}).setdefault(rel, set()).update(decoded)
                    tf_lines.setdefault(tfile, {}).setdefault(rel, set()).update(decoded)
    except sqlite3.Error:
        return {}, {}, {}, False
    finally:
        conn.close()

    impact_out = {
        ctx: {rel: sorted(lines) for rel, lines in fdict.items() if lines}
        for ctx, fdict in impact_lines.items()
    }
    test_file_out: dict[str, dict[str, dict[str, list[Any]]]] = {}
    for tfile in sorted(set(tf_lines) | set(tf_arcs)):
        per_file: dict[str, dict[str, list[Any]]] = {}
        l_map = tf_lines.get(tfile, {})
        a_map = tf_arcs.get(tfile, {})
        for rel in sorted(set(l_map) | set(a_map)):
            ls = sorted(l_map.get(rel, ()))
            arcs_sorted = [[a, b] for a, b in sorted(a_map.get(rel, ()))]
            if ls or arcs_sorted:
                per_file[rel] = {"lines": ls, "arcs": arcs_sorted}
        if per_file:
            test_file_out[tfile] = per_file

    import_out: dict[str, dict[str, list[Any]]] = {}
    for rel in sorted(set(import_lines) | set(import_arcs)):
        ls = sorted(import_lines.get(rel, ()))
        arcs_sorted = [[a, b] for a, b in sorted(import_arcs.get(rel, ()))]
        if ls or arcs_sorted:
            import_out[rel] = {"lines": ls, "arcs": arcs_sorted}

    return impact_out, test_file_out, import_out, True


def extract_impact_mapping_from_sqlite(
    cov_data_file: Path,
    repo_root: Path,
) -> dict[str, dict[str, list[int]]]:
    """Read `{test_node_id: {rel_file: [lines...]}}` directly from coverage.py's SQLite DB."""
    impact_map, _tf_cov, _imp_cov, _ok = extract_coverage_from_sqlite(cov_data_file, repo_root)
    return impact_map


def merge_coverage_into_sqlite(
    cov_data_file: Path,
    repo_root: Path,
    merged_files: Mapping[str, Mapping[str, Sequence[Any]]],
    *,
    context_name: str = "__invaris_cached__",
) -> bool:
    """Merge cached `(lines, arcs)` payloads into an existing `.coverage` SQLite DB."""
    if not cov_data_file.is_file() or not merged_files:
        return False
    root = repo_root.resolve()
    conn = sqlite3.connect(str(cov_data_file))
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "file" not in tables or "context" not in tables:
            return False
        has_arcs = "arc" in tables
        if "meta" in tables:
            row = conn.execute("SELECT value FROM meta WHERE key = 'has_arcs'").fetchone()
            if row is not None:
                has_arcs = str(row[0]) not in ("0", "false", "False", "")

        existing_files: dict[str, int] = {
            _norm_rel_path(str(fpath), root): int(fid)
            for fid, fpath in conn.execute("SELECT id, path FROM file").fetchall()
        }
        conn.execute("INSERT OR IGNORE INTO context (context) VALUES (?)", (context_name,))
        ctx_row = conn.execute(
            "SELECT id FROM context WHERE context = ?", (context_name,)
        ).fetchone()
        if ctx_row is None:
            return False
        ctx_id = int(ctx_row[0])

        for rel, fcov in merged_files.items():
            abs_path = (root / rel).resolve()
            if not abs_path.is_file():
                continue
            fid = existing_files.get(rel)
            if fid is None:
                abs_str = str(abs_path)
                conn.execute("INSERT OR IGNORE INTO file (path) VALUES (?)", (abs_str,))
                frow = conn.execute("SELECT id FROM file WHERE path = ?", (abs_str,)).fetchone()
                if frow is None:
                    continue
                fid = int(frow[0])
                existing_files[rel] = fid

            arcs = fcov.get("arcs") or ()
            lines = fcov.get("lines") or ()
            if has_arcs and "arc" in tables:
                if arcs:
                    conn.executemany(
                        "INSERT OR IGNORE INTO arc (file_id, context_id, fromno, tono) "
                        "VALUES (?, ?, ?, ?)",
                        [(fid, ctx_id, int(pair[0]), int(pair[1])) for pair in arcs],
                    )
            elif "line_bits" in tables and lines:
                existing_bits = conn.execute(
                    "SELECT numbits FROM line_bits WHERE file_id = ? AND context_id = ?",
                    (fid, ctx_id),
                ).fetchone()
                merged_lines = {int(ln) for ln in lines if int(ln) > 0}
                if existing_bits is not None and existing_bits[0]:
                    merged_lines.update(_decode_numbits(bytes(existing_bits[0])))
                conn.execute(
                    "INSERT OR REPLACE INTO line_bits (file_id, context_id, numbits) "
                    "VALUES (?, ?, ?)",
                    (fid, ctx_id, _encode_numbits(merged_lines)),
                )
        conn.commit()
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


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
    """Load ROI stats for `repo_root`, returning `(stats, has_db)` without creating a DB."""
    root = repo_root.resolve()
    db_path = root / DB_REL_PATH
    if not db_path.is_file():
        return empty_stats(db_path), False
    with EvidenceDB(root) as db:
        return db.get_stats(), True


def query_evidence(
    repo_root: Path,
    query_type: str,
    *,
    tool_name: str = "query_evidence",
    **kwargs: object,
) -> dict:
    """Read-only entrypoint for CLI (`invaris query`) and MCP (`query_evidence`), with logging."""
    root = repo_root.resolve()
    if not (root / DB_REL_PATH).is_file():
        if query_type == "list_runs":
            return {"query_type": "list_runs", "count": 0, "runs": []}
        raise EvidenceQueryError(f"no evidence database at {root / DB_REL_PATH}")
    t0 = time.monotonic()
    with EvidenceDB(root) as db:
        result = db.query(query_type, **kwargs)  # type: ignore[arg-type]
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        toks = estimate_tokens(json.dumps(result, separators=(",", ":")))
        db.record_follow_up(
            run_id=str(kwargs.get("run_id") or ""),
            tool_name=tool_name,
            query_type=query_type,
            returned_tokens_est=toks,
            elapsed_ms=elapsed_ms,
        )
        return result
