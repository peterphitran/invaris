"""Tests for EvidenceDB SQLite handling, indexing, read-only safety, and query hardening."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from _helpers import git as _git
from invaris.cli import main as cli_main
from invaris.contract import init_repo
from invaris.coverage_sqlite import extract_coverage_from_sqlite
from invaris.evidence_db import (
    DB_REL_PATH,
    SCHEMA_VERSION,
    EvidenceDB,
    EvidenceDBError,
    EvidenceQueryError,
    load_repo_stats,
    query_evidence,
)
from invaris.funnel import verify_patch
from invaris.verdict import INCONCLUSIVE, Finding


def test_schema_version_and_query_plans_use_indexes(tmp_path: Path) -> None:
    repo = tmp_path / "db_idx"
    repo.mkdir()
    with EvidenceDB(repo) as db:
        ver = db._conn.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SCHEMA_VERSION
        indexes = {
            r[0]
            for r in db._conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
            if r[0]
        }
        assert {
            "idx_test_impact_covered_file",
            "idx_runs_timestamp",
            "idx_follow_up_run_id",
        } <= indexes

        db.update_impact_map(
            {"tests/test_a.py::test_one": {"src/a.py": [1, 2]}},
            sha="abc123",
        )
        plan_impact = " ".join(
            str(r[3])
            for r in db._conn.execute(
                "EXPLAIN QUERY PLAN SELECT DISTINCT test_node_id FROM test_impact_map "
                "WHERE covered_file IN (?)",
                ("src/a.py",),
            )
        )
        assert "idx_test_impact_covered_file" in plan_impact

        plan_range = " ".join(
            str(r[3])
            for r in db._conn.execute(
                "EXPLAIN QUERY PLAN SELECT DISTINCT covered_file FROM test_impact_map "
                "WHERE test_node_id = ? OR (test_node_id >= ? AND test_node_id < ?)",
                ("tests/test_a.py", "tests/test_a.py::", "tests/test_a.py:;"),
            )
        )
        assert "SEARCH test_impact_map" in plan_range


def test_covered_files_for_test_file_does_not_treat_underscore_as_wildcard(tmp_path: Path) -> None:
    repo = tmp_path / "db_wildcard"
    repo.mkdir()
    with EvidenceDB(repo) as db:
        db.update_impact_map(
            {
                "tests/test_a.py::test_one": {"src/real.py": [10]},
                "tests/testXa.py::test_other": {"src/wrong_underscore.py": [20]},
                "tests/test_a.py2::test_suffix": {"src/wrong_suffix.py": [30]},
                "tests/test%a.py::test_pct": {"src/percent.py": [40]},
            },
            sha="sha1",
        )
        assert db.covered_files_for_test_file("tests/test_a.py") == {"src/real.py"}
        assert db.covered_files_for_test_file("tests/test%a.py") == {"src/percent.py"}


def test_tests_impacted_by_files_chunks_large_inputs(tmp_path: Path) -> None:
    repo = tmp_path / "db_chunk"
    repo.mkdir()
    with EvidenceDB(repo) as db:
        db.update_impact_map(
            {
                "tests/test_first.py::test_1": {"src/f_0000.py": [1]},
                "tests/test_last.py::test_2": {"src/f_1199.py": [2]},
            },
            sha="sha1",
        )
        files = [f"src/f_{i:04d}.py" for i in range(1200)]
        assert db.tests_impacted_by_files(files) == {
            "tests/test_first.py::test_1",
            "tests/test_last.py::test_2",
        }


def test_read_only_stats_and_query_do_not_mutate_empty_db(tmp_path: Path) -> None:
    repo = tmp_path / "db_ro_empty"
    invaris_dir = repo / ".invaris"
    invaris_dir.mkdir(parents=True)
    db_file = invaris_dir / "evidence.db"
    db_file.write_bytes(b"")

    stats, has_db = load_repo_stats(repo)
    assert has_db is False
    assert stats["total_runs"] == 0
    assert not (invaris_dir / "runs").exists()
    assert db_file.stat().st_size == 0

    listed = query_evidence(repo, "list_runs")
    assert listed == {"query_type": "list_runs", "count": 0, "runs": []}
    assert not (invaris_dir / "runs").exists()
    assert db_file.stat().st_size == 0


def test_corrupt_evidence_db_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "corrupt_db"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@invaris.local")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    init_repo(repo)
    (repo / DB_REL_PATH).write_bytes(b"not a valid sqlite database payload")

    with pytest.raises(EvidenceDBError):
        EvidenceDB(repo)

    with pytest.raises(EvidenceQueryError):
        load_repo_stats(repo)

    with pytest.raises(EvidenceQueryError):
        query_evidence(repo, "list_runs")

    payload = verify_patch(repo, max_gate=0)
    assert payload["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "evidence_db_error" for f in payload["findings"])
    assert cli_main(["verify", "--repo", str(repo), "--max-gate", "0", "--json"]) == 2


def test_finding_detail_rejects_details_path_escape(tmp_path: Path) -> None:
    repo = tmp_path / "db_escape"
    repo.mkdir()
    secret = repo / "secret.txt"
    secret.write_text("TOP_SECRET_DATA\n", encoding="utf-8")

    with EvidenceDB(repo) as db:
        db.record_run(
            run_id="run_esc",
            base_sha="abc",
            candidate_hash="sha256:123",
            verdict="FAIL",
            stopped_at_gate=0,
            elapsed_ms=10,
            raw_bytes_suppressed=0,
            returned_tokens_est=10,
            cache_hits=0,
        )
        f = Finding(
            id="f_01",
            gate=0,
            kind="lint",
            attribution="patch_introduced",
            location="src/a.py:1",
            rule="E501",
            summary="line too long",
        )
        db.record_findings("run_esc", [(f, "secret.txt")])

    with pytest.raises(EvidenceQueryError, match="escapes"):
        query_evidence(repo, "finding_detail", run_id="run_esc", finding_id="f_01")


def test_raw_log_slice_regex_limits_and_uncovered_lines_hygiene(tmp_path: Path) -> None:
    repo = tmp_path / "db_query_hardening"
    repo.mkdir()
    with EvidenceDB(repo) as db:
        db.write_artifact("run_q", "gate1.pytest.log", "line 1 ok\nline 2 fail\n")
        db.write_artifact(
            "run_q",
            "gate1.diff_coverage.json",
            json.dumps([{"file": ".hidden/mod.py", "uncovered": [3]}]),
        )
        db.write_artifact("run_corrupt", "gate1.diff_coverage.json", "{not-json")

    with pytest.raises(EvidenceQueryError, match="maximum length"):
        query_evidence(
            repo,
            "raw_log_slice",
            run_id="run_q",
            artifact="gate1.pytest.log",
            pattern="a" * 300,
        )

    with pytest.raises(EvidenceQueryError, match="nested quantifiers"):
        query_evidence(
            repo,
            "raw_log_slice",
            run_id="run_q",
            artifact="gate1.pytest.log",
            pattern="(a+)+b",
        )

    res = query_evidence(
        repo,
        "uncovered_lines",
        run_id="run_q",
        file_path="./.hidden/mod.py",
    )
    assert len(res["files"]) == 1
    assert res["files"][0]["file"] == ".hidden/mod.py"

    with pytest.raises(EvidenceQueryError, match="corrupt diff coverage"):
        query_evidence(repo, "uncovered_lines", run_id="run_corrupt")


def test_extract_coverage_reads_readonly_sqlite_file(tmp_path: Path) -> None:
    repo = tmp_path / "cov_ro"
    repo.mkdir()
    cov_file = tmp_path / ".coverage"
    conn = sqlite3.connect(str(cov_file))
    conn.executescript(
        """
        CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT);
        CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT);
        CREATE TABLE arc (file_id INTEGER, context_id INTEGER, fromno INTEGER, tono INTEGER);
        INSERT INTO context VALUES (1, 'tests/test_x.py::test_a');
        INSERT INTO arc VALUES (1, 1, 1, 2);
        """
    )
    conn.execute("INSERT INTO file VALUES (1, ?)", (str(repo / "src" / "x.py"),))
    conn.commit()
    conn.close()

    os.chmod(cov_file, 0o444)
    try:
        impact, tf_cov, _imp, ok = extract_coverage_from_sqlite(cov_file, repo)
        assert ok is True
        assert impact == {"tests/test_x.py::test_a": {"src/x.py": [1, 2]}}
        assert tf_cov["tests/test_x.py"]["src/x.py"]["arcs"] == [[1, 2]]
    finally:
        os.chmod(cov_file, 0o644)


def test_v1_1_0_user_version_zero_migrates_cleanly_to_v3(tmp_path: Path) -> None:
    repo = tmp_path / "db_v110_upgrade"
    db_path = repo / DB_REL_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE runs (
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
        CREATE TABLE check_cache (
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
        CREATE TABLE findings (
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
        CREATE TABLE test_impact_map (
            test_node_id TEXT NOT NULL,
            covered_file TEXT NOT NULL,
            covered_lines_json TEXT NOT NULL,
            last_updated_sha TEXT NOT NULL,
            PRIMARY KEY (test_node_id, covered_file)
        );
        CREATE TABLE follow_up_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            query_type TEXT NOT NULL,
            returned_tokens_est INTEGER NOT NULL,
            elapsed_ms INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE base_probe_cache (
            base_sha TEXT NOT NULL,
            changed_test_files_hash TEXT NOT NULL,
            target_nodeids_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            summary_json TEXT NOT NULL,
            artifact_path TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (base_sha, changed_test_files_hash, target_nodeids_hash)
        );
        CREATE TABLE head_static_cache (
            base_sha TEXT NOT NULL,
            check_name TEXT NOT NULL,
            tool_version TEXT NOT NULL,
            cmd_hash TEXT NOT NULL,
            counts_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (base_sha, check_name, tool_version, cmd_hash)
        );
        CREATE TABLE mutant_cache (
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
        INSERT INTO runs VALUES (
            'r_legacy', '2026-01-01T00:00:00+00:00', 'abc', 'sha256:1', 'PASS',
            2, 100, 80, 20, 400, 100, 25, 1, 0
        );
        INSERT INTO check_cache VALUES (
            'gate1:tests/test_a.py', 'h1', 'pytest 8', 'pass', '{}',
            '.invaris/runs/r_legacy/a.log', '2026-01-01T00:00:00+00:00',
            '{"src/a.py":{"lines":[1]}}'
        );
        """
    )
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    conn.commit()
    conn.close()

    with EvidenceDB(repo) as db:
        assert db._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        indexes = {
            r[0]
            for r in db._conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
            if r[0]
        }
        assert {
            "idx_test_impact_covered_file",
            "idx_runs_timestamp",
            "idx_follow_up_run_id",
        } <= indexes
        cached = db.lookup_cache("gate1:tests/test_a.py", "h1", "pytest 8")
        assert cached is not None
        assert cached["status"] == "pass"
        assert cached["coverage"] == {"src/a.py": {"lines": [1]}}
    stats, has_db = load_repo_stats(repo)
    assert has_db is True
    assert stats["total_runs"] == 1
