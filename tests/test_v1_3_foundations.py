"""Unit tests for v1.3.0 Phase 1A foundation modules and cache separation."""

from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path

import pytest

import invaris.adapters.pytest_cov as pytest_cov_mod
import invaris.artifacts as artifacts_mod
import invaris.contract as contract_mod
import invaris.paths as paths_mod
import invaris.primitives as primitives_mod
from invaris.artifacts import (
    GATE1_DIFF_COVERAGE_ARTIFACT,
    GATE1_FINDINGS_ARTIFACT,
    GATE2_MUTANTS_ARTIFACT,
    ArtifactError,
    DiffCoverageRecord,
    Gate1FindingRecord,
    MutantArtifactRecord,
    read_gate1_diff_coverage,
    read_gate1_findings,
    read_gate2_mutants,
    write_gate1_diff_coverage,
    write_gate1_findings,
    write_gate2_mutants,
)
from invaris.evidence_db import (
    DB_REL_PATH,
    SCHEMA_VERSION,
    EvidenceDB,
)
from invaris.paths import (
    has_path_prefix,
    is_dot_artifact_path,
    is_under_any_dir,
    matches_any_path_prefix,
    normalize_posix_path,
    paths_overlap,
    strip_dot_slash,
    to_repo_rel_posix,
)
from invaris.primitives import Deadline, FileCoverage, GateInconclusive
from invaris.verdict import CHECK_FAIL, CHECK_INCONCLUSIVE, CHECK_PASS


def _internal_imports_of(module_file: Path) -> set[str]:
    tree = ast.parse(module_file.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "invaris" or alias.name.startswith("invaris."):
                    found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "invaris" or mod.startswith("invaris."):
                found.add(mod)
    return found


def test_foundation_leaf_modules_have_zero_internal_dependencies() -> None:
    for mod in (paths_mod, primitives_mod, artifacts_mod):
        assert mod.__file__ is not None
        assert _internal_imports_of(Path(mod.__file__)) == set()


def test_dead_json_impact_mapping_fallback_removed() -> None:
    assert not hasattr(pytest_cov_mod, "_extract_impact_mapping")


def test_paths_normalization_and_prefix_edge_cases(tmp_path: Path) -> None:
    assert contract_mod.strip_dot_slash is strip_dot_slash

    assert strip_dot_slash("./src/pkg/mod.py") == "src/pkg/mod.py"
    assert strip_dot_slash("././\\src\\pkg\\mod.py") == "src/pkg/mod.py"
    assert strip_dot_slash("///src/pkg/mod.py") == "src/pkg/mod.py"
    assert strip_dot_slash("./.invaris/contract.toml") == ".invaris/contract.toml"
    assert strip_dot_slash(".hidden/file.py") == ".hidden/file.py"
    assert strip_dot_slash("coverage.py") == "coverage.py"
    assert strip_dot_slash("mypy_cache/x.py") == "mypy_cache/x.py"
    assert strip_dot_slash("") == ""

    assert normalize_posix_path("  .\\tests\\test_a.py::test_1  ") == "tests/test_a.py::test_1"
    assert normalize_posix_path("/abs/outside.py") == "/abs/outside.py"
    assert normalize_posix_path("/abs/outside.py", strip_leading_slash=True) == "abs/outside.py"
    assert normalize_posix_path("./.hidden/mod.py") == ".hidden/mod.py"

    repo = tmp_path / "repo"
    (repo / "src" / "pkg").mkdir(parents=True)
    target = repo / "src" / "pkg" / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("y = 2\n", encoding="utf-8")

    assert to_repo_rel_posix("", repo) == ""
    assert to_repo_rel_posix(str(target), repo) == "src/pkg/mod.py"
    assert to_repo_rel_posix("./src/pkg/mod.py", repo) == "src/pkg/mod.py"
    assert to_repo_rel_posix(str(outside), repo) == outside.as_posix()
    assert to_repo_rel_posix(
        str(outside), repo, strip_fallback_slash=True
    ) == outside.as_posix().lstrip("/")

    assert has_path_prefix("src/pkg/a.py", "src/pkg") is True
    assert has_path_prefix("src/pkg/a.py", "./src/pkg/") is True
    assert has_path_prefix("src/pkg_extra/a.py", "src/pkg") is False
    assert has_path_prefix("src/a.py", ".") is False
    assert matches_any_path_prefix("src/a.py", None) is True
    assert matches_any_path_prefix("src/a.py", []) is True
    assert matches_any_path_prefix("src/a.py", ["lib", "src"]) is True
    assert matches_any_path_prefix("src/a.py", ["lib"]) is False

    assert is_under_any_dir("tests/unit/test_a.py", ["tests"]) is True
    assert is_under_any_dir("src/a.py", ["."]) is False
    assert is_under_any_dir("src/a.py", ["."], allow_root=True) is True

    assert paths_overlap("src/pkg", "src/pkg/sub") is True
    assert paths_overlap("src/pkg/sub", "src/pkg") is True
    assert paths_overlap("src/pkg", "src/pkg2") is False
    assert paths_overlap("", "src") is False

    assert is_dot_artifact_path(".invaris/contract.toml") is True
    assert is_dot_artifact_path("./.claude/settings.json") is True
    assert is_dot_artifact_path(".cursor/rules/invaris.mdc") is True
    assert is_dot_artifact_path("invaris/contract.toml") is False
    assert is_dot_artifact_path("claude/settings.json") is False


def test_deadline_arithmetic_with_injectable_clock() -> None:
    now = [100.0]

    def clock() -> float:
        return now[0]

    dl = Deadline.start(10.0, clock=clock)
    assert dl.elapsed_s() == 0.0
    assert dl.elapsed_ms() == 0
    assert dl.remaining_s() == 10.0
    assert dl.expired() is False
    assert dl.sub_timeout(4.0) == 4.0
    assert dl.sub_timeout(20.0) == 10.0

    now[0] = 109.95
    assert dl.elapsed_ms() == 9950
    assert dl.remaining_s() == pytest.approx(0.05)
    assert dl.remaining_s(floor_s=1.0) == 1.0
    assert dl.expired() is False
    assert dl.expired(margin_s=0.1) is True
    assert dl.sub_timeout(20.0, floor_s=5.0) == 5.0

    now[0] = 115.0
    assert dl.expired() is True
    assert dl.remaining_s() == 0.0
    assert dl.remaining_s(floor_s=2.0) == 2.0
    assert dl.sub_timeout(1.5, floor_s=2.0) == 1.5


def test_file_coverage_union_and_serialization() -> None:
    empty = FileCoverage()
    assert empty.is_empty is True

    c1 = FileCoverage.from_cache_dict({"lines": [3, 1, 0, -2], "arcs": [[1, 3], [3, -1], [9]]})
    c2 = FileCoverage.from_cache_dict({"lines": [2, 3], "arcs": [[2, 3]]})
    assert c1.executed_lines == frozenset({1, 3})
    assert c1.executed_arcs == frozenset({(1, 3), (3, -1)})

    merged = c1.union(c2)
    assert merged.to_cache_dict() == {
        "lines": [1, 2, 3],
        "arcs": [[1, 3], [2, 3], [3, -1]],
    }
    assert c1.executed_lines == frozenset({1, 3})

    from_json = FileCoverage.from_coverage_json_entry(
        {
            "executed_lines": [1, 2],
            "missing_lines": [4],
            "executed_branches": [[1, 2]],
            "missing_branches": [[2, 4]],
        }
    )
    assert from_json.executed_lines == frozenset({1, 2})
    assert from_json.missing_lines == frozenset({4})
    assert from_json.executed_arcs == frozenset({(1, 2)})
    assert from_json.missing_arcs == frozenset({(2, 4)})
    assert from_json.is_empty is False


def test_gate_inconclusive_signal_attributes() -> None:
    exc = GateInconclusive(
        "timeout",
        "budget exhausted",
        raw_output="trace",
        gap="increase timeout",
        location="src/a.py:1",
        tool_elapsed_ms=420,
        decisive=False,
    )
    assert str(exc) == "budget exhausted"
    assert exc.rule == "timeout"
    assert exc.summary == "budget exhausted"
    assert exc.raw_output == "trace"
    assert exc.gap == "increase timeout"
    assert exc.location == "src/a.py:1"
    assert exc.tool_elapsed_ms == 420
    assert exc.decisive is False


def test_typed_artifact_round_trips_and_backward_compat(tmp_path: Path) -> None:
    run_dir = tmp_path / "run_001"

    g1_rec = Gate1FindingRecord(
        root_cause_hash="rc_abc",
        phase="call",
        exc_type="AssertionError",
        exc_message="boom",
        location="src/a.py:10",
        attribution="patch_introduced",
        affected_tests=2,
        nodeids=("tests/test_a.py::test_1", "tests/test_a.py::test_2"),
        minimal_command="pytest -q tests/test_a.py::test_1",
        longrepr_sample="AssertionError: boom",
    )
    g1_path, g1_bytes = write_gate1_findings(run_dir, [g1_rec])
    assert g1_path.name == GATE1_FINDINGS_ARTIFACT
    assert g1_bytes > 0
    assert read_gate1_findings(g1_path) == [g1_rec]

    dc_rec = DiffCoverageRecord(
        file="src/a.py",
        tier="high",
        min_cov=90.0,
        covered=4,
        total=5,
        pct=80.0,
        missing_lines=(12,),
        missing_branches=((10, 12),),
    )
    dc_path, _dc_bytes = write_gate1_diff_coverage(run_dir, [dc_rec])
    assert dc_path.name == GATE1_DIFF_COVERAGE_ARTIFACT
    raw_dc = json.loads(dc_path.read_text(encoding="utf-8"))
    assert raw_dc == [
        {
            "file": "src/a.py",
            "tier": "high",
            "min_cov": 90.0,
            "covered": 4,
            "total": 5,
            "pct": 80.0,
            "missing_lines": [12],
            "missing_branches": [[10, 12]],
        }
    ]
    assert read_gate1_diff_coverage(dc_path) == [dc_rec]

    legacy_dc = tmp_path / "legacy_dc.json"
    legacy_dc.write_text(json.dumps([{"file": ".hidden/mod.py", "uncovered": [3]}]))
    parsed_legacy = read_gate1_diff_coverage(legacy_dc)
    assert len(parsed_legacy) == 1
    assert parsed_legacy[0].file == ".hidden/mod.py"
    assert parsed_legacy[0].to_dict()["uncovered"] == [3]

    m_uncached = MutantArtifactRecord(
        mutant_id="m_1",
        root_cause_hash="rc_m1",
        file_path="src/a.py",
        line_no=5,
        operator="cmp_lt_to_le",
        original_snippet="x < 1",
        mutated_snippet="x <= 1",
        unified_diff="--- a/src/a.py\n+++ b/src/a.py\n",
        impacted_tests=("tests/test_a.py::test_1",),
        status="survived",
    )
    m_cached = MutantArtifactRecord(
        mutant_id="m_2",
        root_cause_hash="rc_m2",
        file_path="src/a.py",
        line_no=8,
        operator="bool_true_to_false",
        original_snippet="True",
        mutated_snippet="False",
        unified_diff="--- a/src/a.py\n+++ b/src/a.py\n",
        impacted_tests=("tests/test_a.py::test_2",),
        status="killed",
        cached=True,
        cache_tier="tier2",
        killing_test_file="tests/test_a.py",
        killing_nodeid="tests/test_a.py::test_2",
    )
    m_path, _m_bytes = write_gate2_mutants(run_dir, [m_uncached, m_cached])
    assert m_path.name == GATE2_MUTANTS_ARTIFACT
    raw_m = json.loads(m_path.read_text(encoding="utf-8"))
    assert "cached" not in raw_m[0]
    assert "killing_test_file" not in raw_m[0]
    assert raw_m[1]["cached"] is True
    assert raw_m[1]["cache_tier"] == "tier2"
    assert raw_m[1]["killing_nodeid"] == "tests/test_a.py::test_2"
    assert read_gate2_mutants(m_path) == [m_uncached, m_cached]

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    with pytest.raises(ArtifactError, match="corrupt"):
        read_gate1_diff_coverage(bad_json)

    not_list = tmp_path / "obj.json"
    not_list.write_text("{}", encoding="utf-8")
    with pytest.raises(ArtifactError, match="expected JSON list"):
        read_gate2_mutants(not_list)


def test_evidence_db_typed_caches_and_non_destructive_v3_to_v4_migration(tmp_path: Path) -> None:
    repo = tmp_path / "repo_v3"
    db_path = repo / DB_REL_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Seed a realistic v3 database with legacy overloaded check_cache namespaces.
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
        INSERT INTO check_cache VALUES (
            'tool.version', '/bin/ruff:123:456', 'v1', 'pass',
            '{"version":"ruff 0.6.0"}', '', '2026-01-01T00:00:00+00:00', NULL
        );
        INSERT INTO check_cache VALUES (
            'gate1.head_nodeids', 'head_key_1', 'pytest-8.0', 'pass',
            '{"collected":["tests/test_a.py::test_1","tests/test_a.py::test_2"]}',
            '', '2026-01-01T00:00:00+00:00', NULL
        );
        INSERT INTO check_cache VALUES (
            'gate0.lint', 'lint_h1', 'ruff 0.6.0', 'pass',
            '{"reason":"clean","raw_bytes":12,"raw_tokens":3,"findings":[]}',
            '.invaris/runs/r1/gate0.lint.log', '2026-01-01T00:00:00+00:00', NULL
        );
        INSERT INTO check_cache VALUES (
            'gate1.pytest:tests/test_a.py', 'pt_h1', 'pytest-8.0+coverage-7.6', 'pass',
            '{"failures":[],"raw_bytes":80,"raw_tokens":20}',
            '.invaris/runs/r1/gate1.pytest.log', '2026-01-01T00:00:00+00:00',
            '{"src/a.py":{"lines":[1,2],"arcs":[[1,2]]}}'
        );
        INSERT INTO check_cache VALUES (
            'gate1.diffcov:src/a.py', 'dc_h1', 'pytest-8.0+coverage-7.6', 'pass',
            '{"covered":2,"total":2,"pct":100.0,"missing_lines":[],"missing_branches":[]}',
            '.invaris/runs/r1/gate1.pytest.log', '2026-01-01T00:00:00+00:00', NULL
        );
        PRAGMA user_version = 3;
        """
    )
    conn.commit()
    conn.close()

    with EvidenceDB(repo) as db:
        assert db._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION

        # Migrated dedicated tables serve legacy entries immediately.
        assert db.lookup_tool_version_cache("/bin/ruff:123:456") == "ruff 0.6.0"
        assert db.lookup_head_nodeids_cache("head_key_1", "pytest-8.0") == [
            "tests/test_a.py::test_1",
            "tests/test_a.py::test_2",
        ]

        # Migration is non-destructive: legacy check_cache rows remain intact.
        legacy_count = db._conn.execute("SELECT COUNT(*) FROM check_cache").fetchone()[0]
        assert legacy_count == 5

        # Existing check_cache entries are readable through typed helpers.
        static_hit = db.lookup_static_check_cache("gate0.lint", "lint_h1", "ruff 0.6.0")
        assert static_hit is not None
        assert static_hit.status == CHECK_PASS
        assert static_hit.reason == "clean"

        pt_hit = db.lookup_pytest_file_cache("tests/test_a.py", "pt_h1", "pytest-8.0+coverage-7.6")
        assert pt_hit is not None
        assert pt_hit.status == CHECK_PASS
        assert pt_hit.coverage is not None
        assert pt_hit.coverage["src/a.py"] == FileCoverage(
            executed_lines=frozenset({1, 2}),
            executed_arcs=frozenset({(1, 2)}),
        )

        dc_hit = db.lookup_diff_coverage_cache("src/a.py", "dc_h1", "pytest-8.0+coverage-7.6")
        assert dc_hit is not None
        assert dc_hit.pct == 100.0
        assert dc_hit.covered == 2

        # New writes to tool_version_cache and head_nodeids_cache do not touch check_cache.
        db.store_tool_version_cache("/bin/mypy:1:2", "mypy 1.11")
        db.store_tool_version_cache("/bin/bad:1:2", "unknown")
        assert db.lookup_tool_version_cache("/bin/mypy:1:2") == "mypy 1.11"
        assert db.lookup_tool_version_cache("/bin/bad:1:2") is None

        db.store_head_nodeids_cache(
            "head_key_2", "pytest-8.0", ["tests/b.py::t2", "tests/a.py::t1"]
        )
        assert db.lookup_head_nodeids_cache("head_key_2", "pytest-8.0") == [
            "tests/a.py::t1",
            "tests/b.py::t2",
        ]
        assert db._conn.execute("SELECT COUNT(*) FROM check_cache").fetchone()[0] == 5

        # Fail-closed: inconclusive status is never cached.
        db.store_static_check_cache(
            "gate0.typecheck",
            "tc_inc",
            "mypy 1.11",
            status=CHECK_INCONCLUSIVE,
            reason="timed out",
            raw_bytes=10,
            raw_tokens=3,
            findings=[],
            artifact_path=".invaris/runs/r2/gate0.typecheck.log",
        )
        assert db.lookup_static_check_cache("gate0.typecheck", "tc_inc", "mypy 1.11") is None

        # Round-trip typed pytest file cache with FileCoverage and failures.
        cov_map = {
            "src/b.py": FileCoverage(
                executed_lines=frozenset({5, 6}),
                executed_arcs=frozenset({(5, 6)}),
            )
        }
        db.store_pytest_file_cache(
            "tests/test_b.py",
            "pt_h2",
            "pytest-8.0+coverage-7.6",
            status=CHECK_FAIL,
            failures=[{"nodeid": "tests/test_b.py::test_bad"}],
            raw_bytes=50,
            raw_tokens=13,
            artifact_path=".invaris/runs/r2/gate1.pytest.log",
            coverage=cov_map,
        )
        pt_hit2 = db.lookup_pytest_file_cache("tests/test_b.py", "pt_h2", "pytest-8.0+coverage-7.6")
        assert pt_hit2 is not None
        assert pt_hit2.status == CHECK_FAIL
        assert pt_hit2.failures == ({"nodeid": "tests/test_b.py::test_bad"},)
        assert pt_hit2.coverage == cov_map
