"""Comprehensive tests for the fail-closed two-tier per-mutant Gate 2 cache."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from invaris.contract import init_repo
from invaris.evidence_db import DB_REL_PATH, EvidenceDB
from invaris.funnel import verify_patch
from invaris.mcp_server import handle_message
from invaris.mutator import _parse_killing_test_from_output
from invaris.test_ast_diff import (
    compute_test_file_ast_fingerprint,
    extract_nodeid_ast_hash,
)
from invaris.verdict import FAIL, PASS


def _make_multi_file_repo(tmp_path: Path, name: str = "multi") -> Path:
    """Create a repo with two high-risk prod files (`prod_a.py`, `prod_b.py`) and two test files."""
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
    (repo / "src" / "pkg" / "shared.py").write_text(
        "def offset_val() -> int:\n    return 1\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "prod_a.py").write_text(
        "def check_a(x: int, limit: int) -> bool:\n    return x <= limit\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "prod_b.py").write_text(
        "from pkg.shared import offset_val\n\n\n"
        "def check_b(y: int) -> int:\n"
        "    return (y * 3) + offset_val()\n",
        encoding="utf-8",
    )
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n\n@pytest.fixture\ndef base_limit() -> int:\n    return 3\n",
        encoding="utf-8",
    )
    (repo / "tests" / "helpers.py").write_text(
        "def expected_b(y: int) -> int:\n    return (y * 3) + 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import check_a\n\n\n"
        "def test_a1(base_limit: int) -> None:\n"
        "    assert check_a(1, base_limit) is True\n"
        "    assert check_a(4, base_limit) is False\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_b.py").write_text(
        "from helpers import expected_b\n"
        "from pkg.prod_b import check_b\n\n\n"
        "def test_b1() -> None:\n"
        "    assert check_b(2) == expected_b(2)\n",
        encoding="utf-8",
    )

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial multi-file baseline")

    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace("high = []", 'high = ["src/pkg/**"]'),
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "configure invaris contract")
    return repo


def _load_mutants(repo: Path, run_id: str) -> list[dict]:
    p = repo / ".invaris" / "runs" / run_id / "gate2.mutants.json"
    return json.loads(p.read_text(encoding="utf-8"))


def _load_g2_log(repo: Path, run_id: str) -> str:
    p = repo / ".invaris" / "runs" / run_id / "gate2.mutation.log"
    return p.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Unit tests: pytest killer parsing & AST fingerprinting
# ---------------------------------------------------------------------------


def test_parse_killing_test_from_pytest_output_variants() -> None:
    active = frozenset({"tests/test_a.py", "tests/test_b.py"})

    out_call = (
        "FAILED fake/noise.py::test_fake - decoy\n"
        "F\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_a.py::test_a1 - assert False\n"
        "1 failed in 0.01s\n"
    )
    assert _parse_killing_test_from_output(out_call, active) == (
        "tests/test_a.py",
        "tests/test_a.py::test_a1",
    )

    out_param_dash = (
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_a.py::TestSuite::test_case[a - b] - assert 1 == 2\n"
    )
    assert _parse_killing_test_from_output(out_param_dash, active) == (
        "tests/test_a.py",
        "tests/test_a.py::TestSuite::test_case[a - b]",
    )

    out_setup_err = (
        "=========================== short test summary info ============================\n"
        "ERROR tests/test_b.py::test_b1 - RuntimeError: fixture boom\n"
    )
    assert _parse_killing_test_from_output(out_setup_err, active) == (
        "tests/test_b.py",
        "tests/test_b.py::test_b1",
    )

    # Collection-level error on a test file -> Tier-1-only fallback (`killing_nodeid=None`)
    out_collect = (
        "=========================== short test summary info ============================\n"
        "ERROR tests/test_b.py - ImportError: bad symbol\n"
    )
    assert _parse_killing_test_from_output(out_collect, active) == ("tests/test_b.py", None)

    # Unparseable output with multiple active files -> fail closed `(None, None)`
    assert _parse_killing_test_from_output("something weird happened\n", active) == (None, None)

    # Unparseable output with single active file -> safe Tier-1-only fallback
    assert _parse_killing_test_from_output(
        "something weird happened\n", frozenset({"tests/test_a.py"})
    ) == ("tests/test_a.py", None)


def test_ast_fingerprint_tier2_stability_and_invalidation() -> None:
    base_src = (
        "import pytest\n"
        "from pkg.prod_a import check_a\n\n"
        "LIMIT = 3\n\n"
        "@pytest.fixture\n"
        "def fx() -> int:\n"
        "    return LIMIT\n\n"
        "def test_a1(fx: int) -> None:\n"
        "    assert check_a(1, fx) is True\n"
    )
    fp1 = compute_test_file_ast_fingerprint(base_src, "tests/test_a.py")
    assert fp1 is not None
    h1 = extract_nodeid_ast_hash(fp1, "tests/test_a.py", "tests/test_a.py::test_a1")
    assert h1 is not None

    # Appending a new test function (and pure Test* class) preserves preamble & test_a1 hash.
    appended_src = (
        base_src
        + "\n\ndef test_a2(fx: int) -> None:\n    assert check_a(3, fx) is False\n\n"
        + "class TestAdded:\n    def test_m(self) -> None:\n        assert check_a(0, 1)\n"
    )
    fp2 = compute_test_file_ast_fingerprint(appended_src, "tests/test_a.py")
    assert fp2 is not None
    assert fp2.module_preamble_hash == fp1.module_preamble_hash
    assert extract_nodeid_ast_hash(fp2, "tests/test_a.py", "tests/test_a.py::test_a1") == h1

    # Editing fixture/preamble invalidates module_preamble_hash.
    edited_fx_src = base_src.replace("return LIMIT", "return LIMIT + 1")
    fp_fx = compute_test_file_ast_fingerprint(edited_fx_src, "tests/test_a.py")
    assert fp_fx is not None
    assert fp_fx.module_preamble_hash != fp1.module_preamble_hash

    # Weakening test_a1 assertion invalidates test_a1 node hash.
    weakened_src = base_src.replace("assert check_a(1, fx) is True", "assert True")
    fp_weak = compute_test_file_ast_fingerprint(weakened_src, "tests/test_a.py")
    assert fp_weak is not None
    assert extract_nodeid_ast_hash(fp_weak, "tests/test_a.py", "tests/test_a.py::test_a1") != h1

    # Appending a duplicate shadowing `def test_a1` fails closed (`None`).
    shadow_src = base_src + "\n\ndef test_a1(fx: int) -> None:\n    assert True\n"
    fp_shadow = compute_test_file_ast_fingerprint(shadow_src, "tests/test_a.py")
    assert fp_shadow is not None
    assert extract_nodeid_ast_hash(fp_shadow, "tests/test_a.py", "tests/test_a.py::test_a1") is None


# ---------------------------------------------------------------------------
# Integration Scenario 1: Multi-file retry -> Tier 1 + Tier 2 cache hits
# ---------------------------------------------------------------------------


def test_scenario1_multifile_retry_tier1_and_tier2_cache_hits(tmp_path: Path) -> None:
    repo = _make_multi_file_repo(tmp_path, "scenario1")
    # Seed Gate 1 impact map on clean baseline.
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Modify BOTH prod_a.py and prod_b.py:
    # - prod_a.py: `return x < limit` -> 2 mutants (boundary_lt_to_le survives, return_none killed)
    # - prod_b.py: `total = y * 3; return total + offset_val()` -> all mutants killed by test_b1
    (repo / "src" / "pkg" / "prod_a.py").write_text(
        "def check_a(x: int, limit: int) -> bool:\n    return x < limit\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "prod_b.py").write_text(
        "from pkg.shared import offset_val\n\n\n"
        "def check_b(y: int) -> int:\n"
        "    total = y * 3\n"
        "    return total + offset_val()\n",
        encoding="utf-8",
    )

    # Run 1 (cold): prod_b mutants killed, prod_a return_none killed, boundary_lt_to_le survives.
    r1 = verify_patch(repo, max_gate=2)
    assert r1["verdict"] == FAIL
    assert r1["stopped_at_gate"] == 2
    assert r1["telemetry"]["mutants_cached"] == 0
    assert r1["telemetry"]["invaris_overhead_ms"] >= 0
    assert (
        r1["telemetry"]["tool_elapsed_ms"] + r1["telemetry"]["invaris_overhead_ms"]
        == r1["telemetry"]["elapsed_ms"]
    )
    m1 = _load_mutants(repo, r1["run_id"])
    a1_muts = [m for m in m1 if m["file_path"] == "src/pkg/prod_a.py"]
    b1_muts = [m for m in m1 if m["file_path"] == "src/pkg/prod_b.py"]
    assert any(m["operator"] == "boundary_lt_to_le" and m["status"] == "survived" for m in a1_muts)
    assert any(
        m["operator"] == "return_none"
        and m["status"] == "killed"
        and m.get("killing_nodeid") == "tests/test_a.py::test_a1"
        for m in a1_muts
    )
    assert b1_muts and all(
        m["status"] == "killed" and m.get("killing_test_file") == "tests/test_b.py" for m in b1_muts
    )

    # Verify surviving mutant was NOT stored in mutant_cache.
    with EvidenceDB(repo) as db:
        cached_rows = db._conn.execute("SELECT COUNT(*) FROM mutant_cache").fetchone()[0]
    expected_killed_r1 = sum(1 for m in m1 if m["status"] == "killed")
    assert cached_rows == expected_killed_r1

    # Agent appends a new test function `test_a2` to `tests/test_a.py` to kill boundary_lt_to_le.
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import check_a\n\n\n"
        "def test_a1(base_limit: int) -> None:\n"
        "    assert check_a(1, base_limit) is True\n"
        "    assert check_a(4, base_limit) is False\n\n\n"
        "def test_a2(base_limit: int) -> None:\n"
        "    assert check_a(3, base_limit) is False\n",
        encoding="utf-8",
    )

    # Run 2:
    # - prod_b.py -> Tier 1 cache hits for ALL its mutants
    # - prod_a.py return_none -> Tier 2 cache hit
    # - prod_a.py boundary_lt_to_le -> ONLY mutant executed by pytest!
    r2 = verify_patch(repo, max_gate=2)
    assert r2["verdict"] == PASS
    assert r2["stopped_at_gate"] == 2
    assert r2["telemetry"]["mutants_cached"] == expected_killed_r1
    assert f"mutants_cached: {expected_killed_r1}" in r2["gates"]["gate2_diff_mutation"]
    assert "cached_files: 1" in r2["gates"]["gate2_diff_mutation"]
    assert r2["telemetry"]["invaris_overhead_ms"] >= 0
    assert (
        r2["telemetry"]["tool_elapsed_ms"] + r2["telemetry"]["invaris_overhead_ms"]
        == r2["telemetry"]["elapsed_ms"]
    )

    m2 = _load_mutants(repo, r2["run_id"])
    b2_muts = [m for m in m2 if m["file_path"] == "src/pkg/prod_b.py"]
    assert all(m.get("cached") is True and m.get("cache_tier") == "tier1" for m in b2_muts)

    a2_return_none = [
        m for m in m2 if m["file_path"] == "src/pkg/prod_a.py" and m["operator"] == "return_none"
    ]
    assert len(a2_return_none) == 1
    assert a2_return_none[0].get("cached") is True
    assert a2_return_none[0].get("cache_tier") == "tier2"

    a2_boundary = [
        m
        for m in m2
        if m["file_path"] == "src/pkg/prod_a.py" and m["operator"] == "boundary_lt_to_le"
    ]
    assert len(a2_boundary) == 1
    assert not a2_boundary[0].get("cached")
    assert a2_boundary[0]["status"] == "killed"
    assert a2_boundary[0].get("killing_nodeid") == "tests/test_a.py::test_a2"

    # Confirm in raw log that ONLY the 1 boundary mutant ran pytest (all others cached).
    g2_log = _load_g2_log(repo, r2["run_id"])
    executed_lines = [ln for ln in g2_log.splitlines() if ln.startswith("[m_") and "(rc=" in ln]
    assert len(executed_lines) == 1
    assert "boundary_lt_to_le" in executed_lines[0]

    # Confirm MCP verify_patch still satisfies outputSchema and exposes `mutants_cached`.
    mcp_resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "verify_patch", "arguments": {"repo_root": str(repo)}},
        }
    )
    assert mcp_resp is not None and not mcp_resp["result"].get("isError")
    sc = mcp_resp["result"]["structuredContent"]
    assert sc["verdict"] == PASS
    assert sc["telemetry"]["mutants_cached"] == len(m2)
    assert f"mutants_cached: {len(m2)}" in sc["gates"]["gate2_diff_mutation"]
    assert "cached_files: 2" in sc["gates"]["gate2_diff_mutation"]
    assert sc["telemetry"]["invaris_overhead_ms"] >= 0
    assert (
        sc["telemetry"]["tool_elapsed_ms"] + sc["telemetry"]["invaris_overhead_ms"]
        == sc["telemetry"]["elapsed_ms"]
    )
    g2_log_mcp = _load_g2_log(repo, sc["run_id"])
    assert not [ln for ln in g2_log_mcp.splitlines() if ln.startswith("[m_") and "(rc=" in ln]


# ---------------------------------------------------------------------------
# Integration Scenario 2: Anti-cheating guard (weaken or delete killing test)
# ---------------------------------------------------------------------------


def test_scenario2_anti_cheating_weakening_or_deleting_killing_test_invalidates_tier2(
    tmp_path: Path,
) -> None:
    repo = _make_multi_file_repo(tmp_path, "scenario2")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    (repo / "src" / "pkg" / "prod_a.py").write_text(
        "def check_a(x: int, limit: int) -> bool:\n    return x < limit\n",
        encoding="utf-8",
    )
    # Add strong `test_a2` so Run 1 PASSES and caches both `return_none` (test_a1) and
    # `boundary_lt_to_le` (test_a2).
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import check_a\n\n\n"
        "def test_a1(base_limit: int) -> None:\n"
        "    assert check_a(1, base_limit) is True\n"
        "    assert check_a(4, base_limit) is False\n\n\n"
        "def test_a2(base_limit: int) -> None:\n"
        "    assert check_a(3, base_limit) is False\n",
        encoding="utf-8",
    )
    r_pass = verify_patch(repo, max_gate=2)
    assert r_pass["verdict"] == PASS

    # 2a. Agent weakens `test_a2`'s assertion (same assertion count -> passes Gate 0/1!).
    # Tier 2 MUST invalidate `boundary_lt_to_le`, re-run it, and catch it surviving!
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import check_a\n\n\n"
        "def test_a1(base_limit: int) -> None:\n"
        "    assert check_a(1, base_limit) is True\n"
        "    assert check_a(4, base_limit) is False\n\n\n"
        "def test_a2(base_limit: int) -> None:\n"
        "    assert check_a(3, base_limit) in (True, False)\n",
        encoding="utf-8",
    )
    r_weak = verify_patch(repo, max_gate=2)
    assert r_weak["verdict"] == FAIL
    assert r_weak["stopped_at_gate"] == 2
    assert any(
        f["kind"] == "surviving_mutant" and f["rule"] == "boundary_lt_to_le"
        for f in r_weak["findings"]
    )
    m_weak = _load_mutants(repo, r_weak["run_id"])
    # `return_none` (killed by untouched `test_a1`) still hits Tier 2, while weakened `test_a2`'s
    # mutant missed cache and was caught surviving!
    rn = [m for m in m_weak if m["operator"] == "return_none"][0]
    bd = [m for m in m_weak if m["operator"] == "boundary_lt_to_le"][0]
    assert rn.get("cached") is True and rn.get("cache_tier") == "tier2"
    assert not bd.get("cached") and bd["status"] == "survived"

    # 2b. Agent deletes `test_a2` completely -> Tier 2 MUST invalidate and catch survivor!
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import check_a\n\n\n"
        "def test_a1(base_limit: int) -> None:\n"
        "    assert check_a(1, base_limit) is True\n"
        "    assert check_a(4, base_limit) is False\n",
        encoding="utf-8",
    )
    r_del = verify_patch(repo, max_gate=2)
    assert r_del["verdict"] == FAIL
    assert r_del["stopped_at_gate"] == 2
    assert any(
        f["kind"] == "surviving_mutant" and f["rule"] == "boundary_lt_to_le"
        for f in r_del["findings"]
    )


# ---------------------------------------------------------------------------
# Integration Scenario 3: Transitive dependency invalidation
# (conftest.py fixture, imported test helper, imported prod module)
# ---------------------------------------------------------------------------


def test_scenario3_transitive_dep_edits_invalidate_tier1_and_tier2(tmp_path: Path) -> None:
    repo = _make_multi_file_repo(tmp_path, "scenario3")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    (repo / "src" / "pkg" / "prod_a.py").write_text(
        "def check_a(x: int, limit: int) -> bool:\n    return x < limit\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "prod_b.py").write_text(
        "from pkg.shared import offset_val\n\n\n"
        "def check_b(y: int) -> int:\n"
        "    total = y * 3\n"
        "    return total + offset_val()\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import check_a\n\n\n"
        "def test_a1(base_limit: int) -> None:\n"
        "    assert check_a(1, base_limit) is True\n"
        "    assert check_a(4, base_limit) is False\n\n\n"
        "def test_a2(base_limit: int) -> None:\n"
        "    assert check_a(3, base_limit) is False\n",
        encoding="utf-8",
    )
    r_cold = verify_patch(repo, max_gate=2)
    assert r_cold["verdict"] == PASS

    # 3a. Edit `tests/conftest.py` (shared fixture) -> invalidates BOTH prod_a and prod_b!
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n\n@pytest.fixture\ndef base_limit() -> int:\n    return 3  # edited\n",
        encoding="utf-8",
    )
    r_conf = verify_patch(repo, max_gate=2)
    assert r_conf["verdict"] == PASS
    assert r_conf["telemetry"]["mutants_cached"] == 0

    # 3b. Edit `tests/helpers.py` (imported ONLY by `tests/test_b.py`) ->
    # invalidates `prod_b.py` while `prod_a.py` stays Tier-1 cached!
    (repo / "tests" / "helpers.py").write_text(
        "def expected_b(y: int) -> int:\n    return (y * 3) + 1  # helper edited\n",
        encoding="utf-8",
    )
    r_help = verify_patch(repo, max_gate=2)
    assert r_help["verdict"] == PASS
    m_help = _load_mutants(repo, r_help["run_id"])
    assert all(m.get("cached") is True for m in m_help if m["file_path"] == "src/pkg/prod_a.py")
    assert all(not m.get("cached") for m in m_help if m["file_path"] == "src/pkg/prod_b.py")

    # 3c. Edit imported prod module `src/pkg/shared.py` (imported by prod_b, not prod_a) ->
    # invalidates `prod_b.py` while `prod_a.py` stays Tier-1 cached!
    (repo / "src" / "pkg" / "shared.py").write_text(
        "def offset_val() -> int:\n    # prod dep edited\n    return 2 - 1\n",
        encoding="utf-8",
    )
    r_shared = verify_patch(repo, max_gate=2)
    assert r_shared["verdict"] == PASS
    m_shared = _load_mutants(repo, r_shared["run_id"])
    assert all(m.get("cached") is True for m in m_shared if m["file_path"] == "src/pkg/prod_a.py")
    assert all(not m.get("cached") for m in m_shared if m["file_path"] == "src/pkg/prod_b.py")


# ---------------------------------------------------------------------------
# Integration Scenario 4: Mutated prod file edit invalidates ONLY that prod file
# ---------------------------------------------------------------------------


def test_scenario4_prod_file_edit_invalidates_only_edited_prod_file(tmp_path: Path) -> None:
    repo = _make_multi_file_repo(tmp_path, "scenario4")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    (repo / "src" / "pkg" / "prod_a.py").write_text(
        "def check_a(x: int, limit: int) -> bool:\n    return x < limit\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "prod_b.py").write_text(
        "from pkg.shared import offset_val\n\n\n"
        "def check_b(y: int) -> int:\n"
        "    total = y * 3\n"
        "    return total + offset_val()\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import check_a\n\n\n"
        "def test_a1(base_limit: int) -> None:\n"
        "    assert check_a(1, base_limit) is True\n"
        "    assert check_a(4, base_limit) is False\n\n\n"
        "def test_a2(base_limit: int) -> None:\n"
        "    assert check_a(3, base_limit) is False\n",
        encoding="utf-8",
    )
    r1 = verify_patch(repo, max_gate=2)
    assert r1["verdict"] == PASS

    # Edit `prod_a.py` only -> ALL mutants of `prod_a.py` must re-run; `prod_b.py` stays cached!
    (repo / "src" / "pkg" / "prod_a.py").write_text(
        "def check_a(x: int, limit: int) -> bool:\n"
        "    # comment changes prod_file_hash\n"
        "    return x < limit\n",
        encoding="utf-8",
    )
    r2 = verify_patch(repo, max_gate=2)
    assert r2["verdict"] == PASS
    m2 = _load_mutants(repo, r2["run_id"])
    a2 = [m for m in m2 if m["file_path"] == "src/pkg/prod_a.py"]
    b2 = [m for m in m2 if m["file_path"] == "src/pkg/prod_b.py"]
    assert a2 and all(not m.get("cached") for m in a2)
    assert b2 and all(m.get("cached") is True and m.get("cache_tier") == "tier1" for m in b2)
    assert r2["telemetry"]["mutants_cached"] == len(b2)


# ---------------------------------------------------------------------------
# Integration Scenario 5: Auto-migration on pre-`mutant_cache` evidence.db
# ---------------------------------------------------------------------------


def test_scenario5_auto_migration_on_legacy_evidence_db(tmp_path: Path) -> None:
    repo = _make_multi_file_repo(tmp_path, "scenario5")
    db_path = repo / DB_REL_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Create a legacy pre-`mutant_cache` SQLite DB containing only the old `runs` and `check_cache`.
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
            raw_bytes_suppressed INTEGER NOT NULL,
            returned_tokens_est INTEGER NOT NULL,
            cache_hits INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE check_cache (
            check_key TEXT NOT NULL,
            closure_hash TEXT NOT NULL,
            tool_version TEXT NOT NULL,
            status TEXT NOT NULL,
            summary_json TEXT NOT NULL,
            artifact_path TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (check_key, closure_hash, tool_version)
        );
        INSERT INTO runs VALUES (
            'run_legacy_0001', '2026-01-01T00:00:00+00:00', 'abc123',
            'sha256:old', 'PASS', 1, 100, 400, 50, 1
        );
        """
    )
    conn.commit()
    conn.close()

    # Opening EvidenceDB auto-migrates and creates `mutant_cache` without disturbing legacy rows.
    with EvidenceDB(repo) as db:
        tables = {
            r[0]
            for r in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "mutant_cache" in tables
        stats = db.get_stats()
        assert stats["total_runs"] == 1

        db.store_mutant_cache(
            prod_rel_path="src/pkg/prod_a.py",
            prod_file_hash="hash_a",
            mutant_fingerprint="fp_1",
            mutator_version="invaris-mutator/1+pytest-8.0.0",
            pytest_flags_hash="flags_1",
            killing_test_file="tests/test_a.py",
            killing_nodeid="tests/test_a.py::test_a1",
            killing_file_closure_hash="cl_1",
            non_test_deps_hash="nd_1",
            module_preamble_hash="pre_1",
            killing_nodeid_ast_hash="ast_1",
        )
        hit = db.lookup_mutant_cache(
            prod_rel_path="src/pkg/prod_a.py",
            prod_file_hash="hash_a",
            mutant_fingerprint="fp_1",
            mutator_version="invaris-mutator/1+pytest-8.0.0",
            pytest_flags_hash="flags_1",
        )
        assert hit is not None
        assert hit["killing_test_file"] == "tests/test_a.py"
        assert hit["killing_nodeid"] == "tests/test_a.py::test_a1"
        assert hit["killing_file_closure_hash"] == "cl_1"
        assert hit["non_test_deps_hash"] == "nd_1"
        assert hit["module_preamble_hash"] == "pre_1"
        assert hit["killing_nodeid_ast_hash"] == "ast_1"


def test_tier1_only_fallback_when_nodeid_is_none(tmp_path: Path) -> None:
    """When `killing_nodeid` is None, Tier 1 still hits on untouched files, Tier 2 fails closed."""
    repo = _make_multi_file_repo(tmp_path, "tier1_fallback")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    (repo / "src" / "pkg" / "prod_a.py").write_text(
        "def check_a(x: int, limit: int) -> bool:\n    return x < limit\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.prod_a import check_a\n\n\n"
        "def test_a1(base_limit: int) -> None:\n"
        "    assert check_a(1, base_limit) is True\n"
        "    assert check_a(4, base_limit) is False\n\n\n"
        "def test_a2(base_limit: int) -> None:\n"
        "    assert check_a(3, base_limit) is False\n",
        encoding="utf-8",
    )
    r1 = verify_patch(repo, max_gate=2)
    assert r1["verdict"] == PASS

    # Simulate unparseable nodeid by clearing `killing_nodeid` and AST hashes in `mutant_cache`.
    with EvidenceDB(repo) as db:
        db._conn.execute(
            "UPDATE mutant_cache SET killing_nodeid = NULL, "
            "module_preamble_hash = NULL, killing_nodeid_ast_hash = NULL"
        )
        db._conn.commit()

    # Untouched test file -> Tier 1 MUST still hit cleanly.
    r2 = verify_patch(repo, max_gate=2)
    assert r2["verdict"] == PASS
    m2 = _load_mutants(repo, r2["run_id"])
    assert m2 and all(m.get("cached") is True and m.get("cache_tier") == "tier1" for m in m2)

    # Append a harmless test to `test_a.py` -> without `killing_nodeid`, Tier 2 MUST miss.
    (repo / "tests" / "test_a.py").write_text(
        (repo / "tests" / "test_a.py").read_text(encoding="utf-8")
        + "\n\ndef test_a3(base_limit: int) -> None:\n    assert check_a(0, base_limit) is True\n",
        encoding="utf-8",
    )
    r3 = verify_patch(repo, max_gate=2)
    assert r3["verdict"] == PASS
    assert r3["telemetry"]["mutants_cached"] == 0
