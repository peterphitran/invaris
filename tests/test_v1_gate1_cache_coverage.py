"""Multi-file Gate 1 cached-test coverage merging regression suite.

Reproduces and prevents the Stage 0 "cache coverage amnesia" bug where skipping
untouched cached test files under `coverage run` caused diff branch coverage to
drop falsely to 0% or partial percentages on unchanged-test production files.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from invaris.contract import init_repo
from invaris.evidence_db import (
    EvidenceDB,
    extract_coverage_from_sqlite,
    merge_coverage_into_sqlite,
)
from invaris.funnel import verify_patch
from invaris.verdict import FAIL, PASS


def _make_multifile_stage0_repo(tmp_path: Path, name: str = "stage0_multi") -> Path:
    """Create a 3-prod-file, 2-test-file repo mirroring the Stage 0 Starlette topology.

    - `test_a.py` covers `prod_a.py` + the first half/branch of `prod_c.py`.
    - `test_b.py` covers `prod_b.py` + the second half/branch of `prod_c.py`.
    - All `src/**` files are `high` risk tier (>= 90% strict diff branch coverage).
    """
    repo = _init_git_repo(tmp_path, name)
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "pkg"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.ruff.lint]\nselect = ["E", "F", "I"]\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "prod_a.py").write_text(
        "def handle_a(val: int) -> int:\n    return val + 1\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "prod_b.py").write_text(
        "def handle_b(val: int) -> int:\n    return val + 2\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "prod_c.py").write_text(
        "def route_c(kind: str, val: int) -> int:\n    return val\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import handle_a\n"
        "from pkg.prod_c import route_c\n\n\n"
        "def test_a_base() -> None:\n"
        "    assert handle_a(1) == 2\n"
        '    assert route_c("base", 3) == 3\n',
        encoding="utf-8",
    )
    (repo / "tests" / "test_b.py").write_text(
        "from pkg.prod_b import handle_b\n"
        "from pkg.prod_c import route_c\n\n\n"
        "def test_b_base() -> None:\n"
        "    assert handle_b(1) == 3\n"
        '    assert route_c("other", 4) == 4\n',
        encoding="utf-8",
    )

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial 3-file baseline")

    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    ctext = cpath.read_text(encoding="utf-8")
    ctext = ctext.replace("high = []", 'high = ["src/**"]')
    ctext = ctext.replace('new_test_base_probe = "advisory"', 'new_test_base_probe = "off"')
    cpath.write_text(ctext, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "invaris contract")
    return repo


def _apply_run1_full_edits(repo: Path) -> None:
    """Edit all 3 prod files + both test files with 100% split diff branch coverage."""
    (repo / "src" / "pkg" / "prod_a.py").write_text(
        "def handle_a(val: int) -> int:\n    if val < 0:\n        return 0\n    return val + 1\n",
        encoding="utf-8",
    )
    # Include a newly added function `bonus_b` whose `def` line executes ONLY at import time
    # (coverage context "") when `test_b.py` imports `prod_b`.
    (repo / "src" / "pkg" / "prod_b.py").write_text(
        "def handle_b(val: int) -> int:\n"
        "    if val < 0:\n"
        "        return -val\n"
        "    return val + 2\n\n\n"
        "def bonus_b(flag: bool) -> int:\n"
        "    if flag:\n"
        "        return 10\n"
        "    return 20\n",
        encoding="utf-8",
    )
    # Multi-line `if (...)` branch split across test_a (True branch) and test_b (False branch).
    (repo / "src" / "pkg" / "prod_c.py").write_text(
        "def route_c(kind: str, val: int) -> int:\n"
        "    if (\n"
        '        kind == "alpha_primary_route_identifier_v1"\n'
        "        and val > 0\n"
        '        and kind.startswith("alpha_primary_route_")\n'
        "    ):\n"
        "        return val * 10\n"
        '    if kind == "beta":\n'
        "        return val + 100\n"
        "    return val\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import handle_a\n"
        "from pkg.prod_c import route_c\n\n\n"
        "def test_a_base() -> None:\n"
        "    assert handle_a(1) == 2\n"
        '    assert route_c("base", 3) == 3\n\n\n'
        "def test_a_branches() -> None:\n"
        "    assert handle_a(-2) == 0\n"
        "    assert handle_a(2) == 3\n\n\n"
        "def test_a_route_alpha() -> None:\n"
        '    assert route_c("alpha_primary_route_identifier_v1", 3) == 30\n',
        encoding="utf-8",
    )
    (repo / "tests" / "test_b.py").write_text(
        "from pkg.prod_b import bonus_b, handle_b\n"
        "from pkg.prod_c import route_c\n\n\n"
        "def test_b_base() -> None:\n"
        "    assert handle_b(1) == 3\n"
        '    assert route_c("other", 4) == 4\n\n\n'
        "def test_b_branches() -> None:\n"
        "    assert handle_b(-4) == 4\n"
        "    assert handle_b(4) == 6\n"
        "    assert bonus_b(True) == 10\n"
        "    assert bonus_b(False) == 20\n\n\n"
        "def test_b_route_beta_and_default() -> None:\n"
        '    assert route_c("beta", 5) == 105\n'
        '    assert route_c("other", 5) == 5\n',
        encoding="utf-8",
    )


def _read_diff_cov_by_file(repo: Path, run_id: str) -> dict[str, dict]:
    dc_path = repo / ".invaris" / "runs" / run_id / "gate1.diff_coverage.json"
    rows = json.loads(dc_path.read_text(encoding="utf-8"))
    return {row["file"]: row for row in rows}


def test_multifile_gate1_cache_coverage_merge_stage0_sequence(tmp_path: Path) -> None:
    """Reproduce Stage 0 end-to-end: full run -> edit test_a only -> all cached -> edit prod_b."""
    repo = _make_multifile_stage0_repo(tmp_path)
    _apply_run1_full_edits(repo)

    # Run 1: edit all 3 prod files + both test files -> Gate 1 PASS with 100% diff branch cov.
    p1 = verify_patch(repo, max_gate=1)
    assert p1["verdict"] == PASS, f"Run 1 failed: {p1}"
    assert p1["findings"] == []
    assert "ran: 6/6 tests" in p1["gates"]["gate1_behavior_coverage"]
    assert "diff_branch_cov: 100%" in p1["gates"]["gate1_behavior_coverage"]

    dc1 = _read_diff_cov_by_file(repo, p1["run_id"])
    assert set(dc1) == {"src/pkg/prod_a.py", "src/pkg/prod_b.py", "src/pkg/prod_c.py"}
    for fpath, rec in dc1.items():
        assert rec["pct"] == 100.0, f"{fpath}: {rec}"
        assert rec["missing_lines"] == []
        assert rec["missing_branches"] == []

    # Verify per-test-file coverage payloads were persisted in check_cache.coverage_json.
    with EvidenceDB(repo) as db:
        rows = db._conn.execute(
            "SELECT check_key, coverage_json FROM check_cache WHERE check_key LIKE 'gate1.pytest:%'"
        ).fetchall()
    cov_by_key = {str(r["check_key"]): json.loads(r["coverage_json"]) for r in rows}
    assert "src/pkg/prod_a.py" in cov_by_key["gate1.pytest:tests/test_a.py"]
    assert "src/pkg/prod_c.py" in cov_by_key["gate1.pytest:tests/test_a.py"]
    assert "src/pkg/prod_b.py" in cov_by_key["gate1.pytest:tests/test_b.py"]
    assert "src/pkg/prod_c.py" in cov_by_key["gate1.pytest:tests/test_b.py"]
    assert cov_by_key["gate1.pytest:tests/test_b.py"]["src/pkg/prod_b.py"]["arcs"]

    # Run 2: edit ONLY test_a.py -> test_b.py MUST hit cache and be skipped, AND Gate 1 MUST
    # still PASS with 100% diff branch coverage across prod_a, prod_b, and prod_c!
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import handle_a\n"
        "from pkg.prod_c import route_c\n\n\n"
        "def test_a_base() -> None:\n"
        "    assert handle_a(1) == 2\n"
        '    assert route_c("base", 3) == 3\n\n\n'
        "def test_a_branches() -> None:\n"
        "    assert handle_a(-2) == 0\n"
        "    assert handle_a(0) == 1\n"
        "    assert handle_a(2) == 3\n\n\n"
        "def test_a_route_alpha() -> None:\n"
        '    assert route_c("alpha_primary_route_identifier_v1", 3) == 30\n'
        '    assert route_c("alpha_primary_route_identifier_v1", 1) == 10\n',
        encoding="utf-8",
    )
    p2 = verify_patch(repo, max_gate=1)
    assert p2["verdict"] == PASS, f"unexpected Run 2 failure: {p2}"
    assert p2["findings"] == []
    assert "ran: 3/6 tests, cached: 3" in p2["gates"]["gate1_behavior_coverage"]
    assert "diff_branch_cov: 100%" in p2["gates"]["gate1_behavior_coverage"]
    assert p2["telemetry"]["tests_skipped_by_impact_or_cache"] == 3
    assert p2["telemetry"]["cache_hits"] >= 1
    assert (
        p2["telemetry"]["tool_elapsed_ms"] + p2["telemetry"]["invaris_overhead_ms"]
        == p2["telemetry"]["elapsed_ms"]
    )

    dc2 = _read_diff_cov_by_file(repo, p2["run_id"])
    assert set(dc2) == {"src/pkg/prod_a.py", "src/pkg/prod_b.py", "src/pkg/prod_c.py"}
    for fpath, rec in dc2.items():
        assert rec["pct"] == 100.0, f"Run 2 false drop on {fpath}: {rec}"
        assert rec["missing_lines"] == []
        assert rec["missing_branches"] == []

    # Run 2b: repeat with zero edits -> ALL 6 tests hit cache -> still 100% across all 3 files.
    p2b = verify_patch(repo, max_gate=1)
    assert p2b["verdict"] == PASS
    assert "ran: 0/6 tests, cached: 6" in p2b["gates"]["gate1_behavior_coverage"]
    assert "diff_branch_cov: 100%" in p2b["gates"]["gate1_behavior_coverage"]
    assert p2b["telemetry"]["tests_skipped_by_impact_or_cache"] == 6

    # Run 2c: purge `gate1.diffcov:*` rows while keeping `gate1.pytest:*` rows -> ALL 6 tests
    # still hit cache AND diff coverage is accurately reconstructed from cached `(lines, arcs)`.
    with EvidenceDB(repo) as db:
        db._conn.execute("DELETE FROM check_cache WHERE check_key LIKE 'gate1.diffcov:%'")
        db._conn.commit()
    p2c = verify_patch(repo, max_gate=1)
    assert p2c["verdict"] == PASS
    assert "ran: 0/6 tests, cached: 6" in p2c["gates"]["gate1_behavior_coverage"]
    assert "diff_branch_cov: 100%" in p2c["gates"]["gate1_behavior_coverage"]
    dc2c = _read_diff_cov_by_file(repo, p2c["run_id"])
    for fpath in ("src/pkg/prod_a.py", "src/pkg/prod_b.py", "src/pkg/prod_c.py"):
        assert dc2c[fpath]["pct"] == 100.0

    # Run 3: edit ONLY prod_b.py adding an uncovered branch -> test_b.py's cache MUST invalidate
    # (while test_a.py stays cached) and Gate 1 MUST catch the real uncovered branch on prod_b.py!
    (repo / "src" / "pkg" / "prod_b.py").write_text(
        "def handle_b(val: int) -> int:\n"
        "    if val == 9999:\n"
        "        return -999\n"
        "    if val < 0:\n"
        "        return -val\n"
        "    return val + 2\n\n\n"
        "def bonus_b(flag: bool) -> int:\n"
        "    if flag:\n"
        "        return 10\n"
        "    return 20\n",
        encoding="utf-8",
    )
    p3 = verify_patch(repo, max_gate=1)
    assert p3["verdict"] == FAIL
    assert "ran: 3/6 tests, cached: 3" in p3["gates"]["gate1_behavior_coverage"]
    dc_findings = [f for f in p3["findings"] if f["kind"] == "diff_coverage"]
    assert len(dc_findings) == 1
    assert dc_findings[0]["location"].startswith("src/pkg/prod_b.py:")
    dc3 = _read_diff_cov_by_file(repo, p3["run_id"])
    assert dc3["src/pkg/prod_a.py"]["pct"] == 100.0
    assert dc3["src/pkg/prod_c.py"]["pct"] == 100.0
    assert dc3["src/pkg/prod_b.py"]["pct"] < 90.0


def test_edited_test_dropping_shared_file_coverage_caught_while_other_cached(
    tmp_path: Path,
) -> None:
    """Editing test_a to drop its half of prod_c is caught even while test_b hits cache."""
    repo = _make_multifile_stage0_repo(tmp_path, "stage0_drop")
    _apply_run1_full_edits(repo)

    p1 = verify_patch(repo, max_gate=1)
    assert p1["verdict"] == PASS, f"Run 1 failed: {p1}"

    # Remove the newly added `alpha` branch test from test_a.py; leave test_b.py untouched (cached).
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import handle_a\n"
        "from pkg.prod_c import route_c\n\n\n"
        "def test_a_base() -> None:\n"
        "    assert handle_a(1) == 2\n"
        '    assert route_c("base", 3) == 3\n\n\n'
        "def test_a_branches() -> None:\n"
        "    assert handle_a(-2) == 0\n"
        "    assert handle_a(2) == 3\n",
        encoding="utf-8",
    )
    p2 = verify_patch(repo, max_gate=1)
    assert p2["verdict"] == FAIL
    assert "ran: 2/5 tests, cached: 3" in p2["gates"]["gate1_behavior_coverage"]
    dc_findings = [f for f in p2["findings"] if f["kind"] == "diff_coverage"]
    assert len(dc_findings) == 1
    assert dc_findings[0]["location"].startswith("src/pkg/prod_c.py:")
    dc2 = _read_diff_cov_by_file(repo, p2["run_id"])
    assert dc2["src/pkg/prod_a.py"]["pct"] == 100.0
    assert dc2["src/pkg/prod_b.py"]["pct"] == 100.0
    assert dc2["src/pkg/prod_c.py"]["pct"] < 90.0


def test_legacy_cache_row_without_coverage_payload_reruns_safely(tmp_path: Path) -> None:
    """Legacy check_cache rows without coverage_json trigger fail-safe re-run instead of 0.0%."""
    repo = _make_multifile_stage0_repo(tmp_path, "stage0_legacy")
    _apply_run1_full_edits(repo)

    p1 = verify_patch(repo, max_gate=1)
    assert p1["verdict"] == PASS, f"Run 1 failed: {p1}"

    # Simulate a legacy pre-fix DB by recreating check_cache WITHOUT the `coverage_json` column
    # and dropping any `gate1.diffcov:*` cache rows while keeping `gate1.pytest:*` rows.
    db_path = repo / ".invaris" / "evidence.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE check_cache_legacy (
            check_key TEXT NOT NULL,
            closure_hash TEXT NOT NULL,
            tool_version TEXT NOT NULL,
            status TEXT NOT NULL,
            summary_json TEXT NOT NULL,
            artifact_path TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (check_key, closure_hash, tool_version)
        );
        INSERT INTO check_cache_legacy
            SELECT check_key, closure_hash, tool_version, status,
                   summary_json, artifact_path, created_at
            FROM check_cache
            WHERE check_key NOT LIKE 'gate1.diffcov:%';
        DROP TABLE check_cache;
        ALTER TABLE check_cache_legacy RENAME TO check_cache;
        """
    )
    conn.commit()
    conn.close()

    # Edit ONLY test_a.py: test_b.py has a legacy cache row (NULL coverage_json) and maps to
    # changed prod_b.py / prod_c.py -> fail-safe MUST treat test_b.py as a cache miss and run it!
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import handle_a\n"
        "from pkg.prod_c import route_c\n\n\n"
        "def test_a_base() -> None:\n"
        "    assert handle_a(1) == 2\n"
        '    assert route_c("base", 3) == 3\n\n\n'
        "def test_a_branches() -> None:\n"
        "    assert handle_a(-2) == 0\n"
        "    assert handle_a(3) == 4\n\n\n"
        "def test_a_route_alpha() -> None:\n"
        '    assert route_c("alpha_primary_route_identifier_v1", 4) == 40\n',
        encoding="utf-8",
    )
    p2 = verify_patch(repo, max_gate=1)
    assert p2["verdict"] == PASS, f"legacy row should re-run cleanly, not fail: {p2}"
    assert p2["findings"] == []
    assert "ran: 6/6 tests" in p2["gates"]["gate1_behavior_coverage"]
    assert "cached:" not in p2["gates"]["gate1_behavior_coverage"]
    assert "diff_branch_cov: 100%" in p2["gates"]["gate1_behavior_coverage"]

    dc2 = _read_diff_cov_by_file(repo, p2["run_id"])
    for fpath in ("src/pkg/prod_a.py", "src/pkg/prod_b.py", "src/pkg/prod_c.py"):
        assert dc2[fpath]["pct"] == 100.0

    # After fail-safe backfilled coverage_json, editing test_a.py again now caches test_b.py!
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import handle_a\n"
        "from pkg.prod_c import route_c\n\n\n"
        "def test_a_base() -> None:\n"
        "    assert handle_a(1) == 2\n"
        '    assert route_c("base", 3) == 3\n\n\n'
        "def test_a_branches() -> None:\n"
        "    assert handle_a(-2) == 0\n"
        "    assert handle_a(5) == 6\n\n\n"
        "def test_a_route_alpha() -> None:\n"
        '    assert route_c("alpha_primary_route_identifier_v1", 5) == 50\n',
        encoding="utf-8",
    )
    p3 = verify_patch(repo, max_gate=1)
    assert p3["verdict"] == PASS
    assert "ran: 3/6 tests, cached: 3" in p3["gates"]["gate1_behavior_coverage"]
    assert "diff_branch_cov: 100%" in p3["gates"]["gate1_behavior_coverage"]


def test_sqlite_extract_and_merge_coverage_helpers(tmp_path: Path) -> None:
    """Direct unit check for SQLite coverage extraction (arc & line_bits) and merging."""
    repo_root = tmp_path / "cov_unit"
    (repo_root / "src").mkdir(parents=True)
    file_a = repo_root / "src" / "a.py"
    file_b = repo_root / "src" / "b.py"
    file_a.write_text("x = 1\n", encoding="utf-8")
    file_b.write_text("y = 2\n", encoding="utf-8")

    arc_db = tmp_path / "arc.coverage"
    conn = sqlite3.connect(str(arc_db))
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT UNIQUE, value TEXT);
        CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT UNIQUE);
        CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT UNIQUE);
        CREATE TABLE arc (
            file_id INTEGER, context_id INTEGER, fromno INTEGER, tono INTEGER,
            UNIQUE (file_id, context_id, fromno, tono)
        );
        INSERT INTO meta VALUES ('has_arcs', '1');
        INSERT INTO context VALUES (1, ''), (2, 'tests/test_a.py::test_one');
        """
    )
    conn.execute("INSERT INTO file VALUES (1, ?)", (str(file_a.resolve()),))
    conn.execute("INSERT INTO arc VALUES (1, 1, -1, 1), (1, 2, -1, 4), (1, 2, 4, 5), (1, 2, 5, -1)")
    conn.commit()
    conn.close()

    impact, tf_cov, imp_cov, ok = extract_coverage_from_sqlite(arc_db, repo_root)
    assert ok is True
    assert impact == {"tests/test_a.py::test_one": {"src/a.py": [4, 5]}}
    assert imp_cov == {"src/a.py": {"lines": [1], "arcs": [[-1, 1]]}}
    assert tf_cov == {
        "tests/test_a.py": {"src/a.py": {"lines": [4, 5], "arcs": [[-1, 4], [4, 5], [5, -1]]}}
    }

    # Merge cached coverage for existing file_a AND newly introduced file_b.
    merged = merge_coverage_into_sqlite(
        arc_db,
        repo_root,
        {
            "src/a.py": {"lines": [4, 6], "arcs": [[4, 6], [6, -1]]},
            "src/b.py": {"lines": [1, 2], "arcs": [[-1, 1], [1, 2], [2, -1]]},
        },
    )
    assert merged is True

    # Re-reading must ignore synthetic `__invaris_cached__` context in impact/tf_cov, while raw
    # arc table contains the merged arcs for both files.
    impact_after, _tf_after, _imp_after, ok_after = extract_coverage_from_sqlite(arc_db, repo_root)
    assert ok_after is True
    assert impact_after == impact
    conn = sqlite3.connect(str(arc_db))
    all_arcs = conn.execute(
        "SELECT f.path, a.fromno, a.tono FROM arc a JOIN file f ON a.file_id = f.id"
    ).fetchall()
    conn.close()
    assert (str(file_a.resolve()), 4, 6) in all_arcs
    assert (str(file_b.resolve()), 1, 2) in all_arcs

    # Verify line_bits mode merge as well.
    bits_db = tmp_path / "bits.coverage"
    conn2 = sqlite3.connect(str(bits_db))
    conn2.executescript(
        """
        CREATE TABLE meta (key TEXT UNIQUE, value TEXT);
        CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT UNIQUE);
        CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT UNIQUE);
        CREATE TABLE line_bits (
            file_id INTEGER, context_id INTEGER, numbits BLOB,
            UNIQUE (file_id, context_id)
        );
        INSERT INTO meta VALUES ('has_arcs', '0');
        INSERT INTO context VALUES (1, 'tests/test_a.py::test_one');
        """
    )
    conn2.execute("INSERT INTO file VALUES (1, ?)", (str(file_a.resolve()),))
    conn2.execute("INSERT INTO line_bits VALUES (1, 1, X'0A')")  # lines 1, 3
    conn2.commit()
    conn2.close()

    assert (
        merge_coverage_into_sqlite(bits_db, repo_root, {"src/b.py": {"lines": [2, 4], "arcs": []}})
        is True
    )
    conn2 = sqlite3.connect(str(bits_db))
    b_bits = conn2.execute(
        "SELECT lb.numbits FROM line_bits lb JOIN file f ON lb.file_id = f.id WHERE f.path = ?",
        (str(file_b.resolve()),),
    ).fetchone()
    conn2.close()
    assert b_bits is not None
    assert bytes(b_bits[0]) == bytes([0b00010100])  # bits 2 and 4
