"""Typed edit-loop cache repositories for `EvidenceDB`."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from invaris.evidence.schema import (
    DIFF_COV_KEY_PREFIX,
    PYTEST_FILE_KEY_PREFIX,
    DiffCoverageCacheEntry,
    PytestFileCacheEntry,
    StaticCheckCacheEntry,
    existing_tables,
    utc_now,
)
from invaris.primitives import FileCoverage
from invaris.verdict import CHECK_FAIL, CHECK_PASS, CheckStatus


class EvidenceCacheMixin:
    """Cache lookup/store methods mixed into `EvidenceDB`."""

    _conn: sqlite3.Connection
    read_only: bool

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
                    utc_now(),
                    cov_json,
                ),
            )

    def lookup_tool_version_cache(self, binary_sig: str) -> str | None:
        """Look up cached `<binary> --version` output keyed by resolved path, mtime, and size."""
        if not binary_sig:
            return None
        if self.read_only and "tool_version_cache" not in existing_tables(self._conn):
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
                (binary_sig, version, utc_now()),
            )

    def lookup_head_nodeids_cache(self, collect_key: str, tool_version: str) -> list[str] | None:
        """Look up cached HEAD pytest nodeid collection from `head_nodeids_cache`."""
        if not collect_key:
            return None
        if self.read_only and "head_nodeids_cache" not in existing_tables(self._conn):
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
                (collect_key, tool_version, payload, utc_now()),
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
        row = self.lookup_cache(f"{PYTEST_FILE_KEY_PREFIX}{test_file}", closure_hash, tool_version)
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
            f"{PYTEST_FILE_KEY_PREFIX}{test_file}",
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
        row = self.lookup_cache(f"{DIFF_COV_KEY_PREFIX}{file_path}", closure_hash, tool_version)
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
            f"{DIFF_COV_KEY_PREFIX}{file_path}",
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
                    utc_now(),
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
                    utc_now(),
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
                    utc_now(),
                ),
            )
