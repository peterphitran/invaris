"""Run, finding, test-impact-map, and ROI telemetry persistence for `EvidenceDB`."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from pathlib import Path

from invaris.evidence.schema import SQLITE_IN_CHUNK, existing_tables, has_column, utc_now
from invaris.verdict import PASS, Finding

FINAL_GATE = 2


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


class EvidenceRunsMixin:
    """Run, finding, impact-map, and ROI telemetry methods mixed into `EvidenceDB`."""

    _conn: sqlite3.Connection
    db_path: Path
    read_only: bool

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
        max_gate: int | None = None,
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
                     max_gate, elapsed_ms, tool_elapsed_ms, invaris_overhead_ms,
                     raw_bytes_suppressed, raw_output_tokens_est, returned_tokens_est,
                     cache_hits, tests_skipped)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    utc_now(),
                    base_sha,
                    candidate_hash,
                    verdict,
                    stopped_at_gate,
                    stopped_at_gate if max_gate is None else max_gate,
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

    def _max_gate_expr(self) -> str:
        return "max_gate" if has_column(self._conn, "runs", "max_gate") else "stopped_at_gate"

    def latest_run(self) -> dict | None:
        """Return the newest recorded run, or `None` when no run exists."""
        if "runs" not in existing_tables(self._conn):
            return None
        row = self._conn.execute(
            f"""
            SELECT run_id, timestamp, base_sha, candidate_hash, verdict, stopped_at_gate,
                   {self._max_gate_expr()} AS max_gate
            FROM runs
            ORDER BY timestamp DESC, rowid DESC
            LIMIT 1
            """
        ).fetchone()
        return dict(row) if row is not None else None

    def latest_run_for_candidate(self, candidate_hash: str) -> dict | None:
        """Return the newest run recorded for this exact candidate, whatever its verdict."""
        if "runs" not in existing_tables(self._conn):
            return None
        row = self._conn.execute(
            f"""
            SELECT run_id, timestamp, base_sha, candidate_hash, verdict, stopped_at_gate,
                   {self._max_gate_expr()} AS max_gate
            FROM runs
            WHERE candidate_hash = ?
            ORDER BY timestamp DESC, rowid DESC
            LIMIT 1
            """,
            (candidate_hash,),
        ).fetchone()
        return dict(row) if row is not None else None

    def find_final_pass_run(self, candidate_hash: str, base_sha: str) -> dict | None:
        """Return the newest `PASS` run for this exact candidate that ran through Gate 2."""
        if "runs" not in existing_tables(self._conn):
            return None
        row = self._conn.execute(
            f"""
            SELECT run_id, timestamp, base_sha, candidate_hash, verdict, stopped_at_gate,
                   {self._max_gate_expr()} AS max_gate
            FROM runs
            WHERE candidate_hash = ? AND base_sha = ? AND verdict = ?
              AND {self._max_gate_expr()} >= ?
            ORDER BY timestamp DESC, rowid DESC
            LIMIT 1
            """,
            (candidate_hash, base_sha, PASS, FINAL_GATE),
        ).fetchone()
        return dict(row) if row is not None else None

    def recent_run_ids_for_base(
        self,
        base_sha: str,
        *,
        limit: int,
        exclude_run_id: str = "",
    ) -> list[str]:
        """Return up to `limit` run ids recorded against `base_sha`, newest first."""
        if limit <= 0 or "runs" not in existing_tables(self._conn):
            return []
        rows = self._conn.execute(
            """
            SELECT run_id
            FROM runs
            WHERE base_sha = ? AND run_id != ?
            ORDER BY timestamp DESC, rowid DESC
            LIMIT ?
            """,
            (base_sha, exclude_run_id, limit),
        ).fetchall()
        return [str(row["run_id"]) for row in rows]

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
                (run_id, tool_name, query_type, returned_tokens_est, elapsed_ms, utc_now()),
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
        if self.read_only and "findings" not in existing_tables(self._conn):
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
        if self.read_only and "test_impact_map" not in existing_tables(self._conn):
            return False
        row = self._conn.execute("SELECT 1 FROM test_impact_map LIMIT 1").fetchone()
        return row is not None

    def update_impact_map(
        self,
        mapping: dict[str, dict[str, list[int]]],
        sha: str,
        *,
        executed_node_ids: Iterable[str] | None = None,
    ) -> None:
        """Replace coverage rows for every node ID in `mapping` or `executed_node_ids`."""
        node_ids = sorted(set(mapping.keys()) | {str(n) for n in (executed_node_ids or ()) if n})
        if not node_ids:
            return
        with self._conn:
            for i in range(0, len(node_ids), SQLITE_IN_CHUNK):
                chunk = node_ids[i : i + SQLITE_IN_CHUNK]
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
            for i in range(0, len(stale), SQLITE_IN_CHUNK):
                chunk = stale[i : i + SQLITE_IN_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM test_impact_map WHERE test_node_id IN ({placeholders})",
                    chunk,
                )

    def tests_impacted_by_files(self, rel_files: Sequence[str]) -> set[str]:
        files = sorted(set(rel_files))
        if not files:
            return set()
        if self.read_only and "test_impact_map" not in existing_tables(self._conn):
            return set()
        impacted: set[str] = set()
        for i in range(0, len(files), SQLITE_IN_CHUNK):
            chunk = files[i : i + SQLITE_IN_CHUNK]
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
        if self.read_only and "test_impact_map" not in existing_tables(self._conn):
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

    def covering_tests_for_file(self, rel_file: str) -> dict[int, list[str]]:
        """Return `{line_no: sorted_test_node_ids}` from `test_impact_map` for `rel_file`."""
        if not rel_file:
            return {}
        if self.read_only and "test_impact_map" not in existing_tables(self._conn):
            return {}
        rows = self._conn.execute(
            """
            SELECT test_node_id, covered_lines_json
            FROM test_impact_map
            WHERE covered_file = ?
            """,
            (rel_file,),
        ).fetchall()
        by_line: dict[int, set[str]] = {}
        for row in rows:
            node_id = str(row["test_node_id"] or "")
            if not node_id:
                continue
            try:
                raw_lines = json.loads(row["covered_lines_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(raw_lines, list):
                continue
            for item in raw_lines:
                if isinstance(item, int) and not isinstance(item, bool) and item > 0:
                    by_line.setdefault(item, set()).add(node_id)
        return {ln: sorted(nodes) for ln, nodes in sorted(by_line.items()) if nodes}

    def get_stats(self) -> dict:
        tables = existing_tables(self._conn)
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
