"""Milestone 2 verification suite for Invaris v1 Gate 1.

Covers:
1. Hybrid cold-start seeding + warm impact selection (module A runs, module B skipped).
2. Shared dependency & `conftest.py` edits invalidate and rerun all dependent tests.
3. Root-cause deduplication (10 fixture-broken tests -> 1 finding; 2 distinct assertions -> 2).
4. Isolated `HEAD` git-worktree attribution (`pre_existing` vs `patch_introduced`, cleanup).
5. Diff branch coverage (`strict_diff_coverage = true` -> FAIL vs `false` -> non-blocking gap).
6. Fail-fast halt on Gate 0 failure (Gate 1 does not run).
7. Missing `coverage`, runner crash, and timeout -> `INCONCLUSIVE` (never `PASS`, never cached).
8. Unchanged repeat run & unrelated file edit (`docs/README.md`) reuse cached Gate 1 results.
9. `invaris repro <run_id> <finding_id>` prints and executes exact minimal pytest command.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from invaris.cli import main as cli_main
from invaris.contract import init_repo
from invaris.evidence_db import EvidenceDB
from invaris.funnel import verify_patch
from invaris.verdict import FAIL, INCONCLUSIVE, PASS


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def _run_cli_json(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    rc = cli_main(argv)
    out = capsys.readouterr().out
    return rc, json.loads(out)


def _make_multimodule_repo(
    tmp_path: Path,
    *,
    with_pre_existing_failure: bool = False,
    with_ten_fixture_tests: bool = False,
) -> Path:
    """Create a multi-module Python + Git + pytest + tach repo (`shared`, `mod_a`, `mod_b`)."""
    repo = tmp_path / "multi"
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "docs").mkdir(parents=True)

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "pkg"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n\n'
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.ruff.lint]\nselect = ["E", "F", "I"]\n',
        encoding="utf-8",
    )
    (repo / "docs" / "README.md").write_text("# pkg\n", encoding="utf-8")
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "shared.py").write_text(
        "def scale(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "mod_a.py").write_text(
        "from pkg.shared import scale\n\n\n"
        "def compute_a(x: int) -> int:\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return scale(x) + 1\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "mod_b.py").write_text(
        "from pkg.shared import scale\n\n\n"
        "def compute_b(x: int) -> int:\n"
        "    return scale(x) + 10\n",
        encoding="utf-8",
    )
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n\n@pytest.fixture\ndef base_val() -> int:\n    return 5\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.mod_a import compute_a\n\n\n"
        "def test_a_pos(base_val: int) -> None:\n"
        "    assert compute_a(base_val) == 11\n\n\n"
        "def test_a_neg() -> None:\n"
        "    assert compute_a(-3) == 0\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_b.py").write_text(
        "from pkg.mod_b import compute_b\n\n\n"
        "def test_b_basic(base_val: int) -> None:\n"
        "    assert compute_b(base_val) == 20\n\n\n"
        "def test_b_zero() -> None:\n"
        "    assert compute_b(0) == 10\n",
        encoding="utf-8",
    )
    if with_pre_existing_failure:
        (repo / "tests" / "test_legacy.py").write_text(
            "from pkg.mod_b import compute_b\n\n\n"
            "def test_legacy_broken() -> None:\n"
            "    assert compute_b(1) == 999\n",
            encoding="utf-8",
        )
    if with_ten_fixture_tests:
        funcs = [
            f"def test_shared_fx_{i:02d}(base_val: int) -> None:\n"
            f"    assert compute_a(base_val) == 11\n"
            for i in range(1, 11)
        ]
        (repo / "tests" / "test_many.py").write_text(
            "from pkg.mod_a import compute_a\n\n\n" + "\n\n".join(funcs),
            encoding="utf-8",
        )

    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n\n'
        '[[modules]]\npath = "pkg.shared"\ndepends_on = []\n\n'
        '[[modules]]\npath = "pkg.mod_a"\ndepends_on = ["pkg.shared"]\n\n'
        '[[modules]]\npath = "pkg.mod_b"\ndepends_on = ["pkg.shared"]\n',
        encoding="utf-8",
    )

    _git(repo, "init")
    _git(repo, "config", "user.name", "Invaris Test")
    _git(repo, "config", "user.email", "test@invaris.local")
    init_repo(repo, scaffold_tach=False)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial multi-module baseline")
    return repo


# ---------------------------------------------------------------------------
# 1. Cold-start seeding + warm impact selection (and cold_start_max_tests cap)
# ---------------------------------------------------------------------------


def test_cold_start_seeding_and_warm_impact_selection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_multimodule_repo(tmp_path)

    # Cold start: empty test_impact_map -> runs all 4 tests and seeds the map.
    rc1, p1 = _run_cli_json(["verify", "--repo", str(repo), "--max-gate", "1", "--json"], capsys)
    assert rc1 == 0 and p1["verdict"] == PASS
    assert p1["stopped_at_gate"] == 1
    assert "ran: 4/4 tests" in p1["gates"]["gate1_behavior_coverage"]
    assert p1["telemetry"]["tests_skipped_by_impact_or_cache"] == 0

    with EvidenceDB(repo) as db:
        assert db.has_impact_map()
        assert db.tests_impacted_by_files(["src/pkg/mod_a.py"]) == {
            "tests/test_a.py::test_a_pos",
            "tests/test_a.py::test_a_neg",
        }
        assert db.tests_impacted_by_files(["src/pkg/mod_b.py"]) == {
            "tests/test_b.py::test_b_basic",
            "tests/test_b.py::test_b_zero",
        }

    # Edit ONLY mod_a.py -> warm run executes ONLY test_a (2/4 tests) and skips test_b (2 tests).
    (repo / "src" / "pkg" / "mod_a.py").write_text(
        "from pkg.shared import scale\n\n\n"
        "def compute_a(x: int) -> int:\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return 1 + scale(x)\n",
        encoding="utf-8",
    )
    rc2, p2 = _run_cli_json(["verify", "--repo", str(repo), "--max-gate", "1", "--json"], capsys)
    assert rc2 == 0 and p2["verdict"] == PASS
    assert "ran: 2/4 tests" in p2["gates"]["gate1_behavior_coverage"]
    assert p2["telemetry"]["tests_skipped_by_impact_or_cache"] == 2
    assert p2["telemetry"]["returned_tokens_est"] < 300


def test_cold_start_exceeding_cap_falls_back_to_ast_with_partial_gap(tmp_path: Path) -> None:
    repo = _make_multimodule_repo(tmp_path)
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            "cold_start_max_tests = 200", "cold_start_max_tests = 2"
        ),
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris/contract.toml")
    _git(repo, "commit", "-m", "lower cold_start_max_tests")

    (repo / "src" / "pkg" / "mod_a.py").write_text(
        "from pkg.shared import scale\n\n\n"
        "def compute_a(x: int) -> int:\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return 1 + scale(x)\n",
        encoding="utf-8",
    )
    p = verify_patch(repo, max_gate=1)
    assert p["verdict"] == PASS
    assert "ran: 2/4 tests" in p["gates"]["gate1_behavior_coverage"]
    assert any("impact_map_partial" in g for g in p["gaps"])


# ---------------------------------------------------------------------------
# 2. Shared dependency & conftest.py invalidate and rerun all dependent tests
# ---------------------------------------------------------------------------


def test_shared_dependency_edit_reruns_all_dependent_tests(tmp_path: Path) -> None:
    repo = _make_multimodule_repo(tmp_path)
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS  # seed cache + impact map

    # Break shared.py (imported by both mod_a and mod_b) -> must rerun ALL 4 tests and FAIL.
    (repo / "src" / "pkg" / "shared.py").write_text(
        "def scale(x: int) -> int:\n    return x * 3\n",
        encoding="utf-8",
    )
    p = verify_patch(repo, max_gate=1)
    assert p["verdict"] == FAIL
    assert "ran: 4/4 tests" in p["gates"]["gate1_behavior_coverage"]
    assert p["findings"]


def test_conftest_edit_invalidates_cache_and_reruns_all_tests(tmp_path: Path) -> None:
    repo = _make_multimodule_repo(tmp_path)
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS  # seed cache + impact map

    # Break fixture value in conftest.py -> must rerun tests in tests/ and FAIL (no stale PASS!).
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n\n@pytest.fixture\ndef base_val() -> int:\n    return 99\n",
        encoding="utf-8",
    )
    p = verify_patch(repo, max_gate=1)
    assert p["verdict"] == FAIL
    assert "ran: 4/4 tests" in p["gates"]["gate1_behavior_coverage"]
    assert p["findings"]


# ---------------------------------------------------------------------------
# 3. Root-cause deduplication + `invaris repro`
# ---------------------------------------------------------------------------


def test_dedup_collapses_shared_fixture_and_keeps_distinct_assertions_separate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_multimodule_repo(tmp_path, with_ten_fixture_tests=True)
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS  # seed baseline

    # Case A: break shared fixture used by 12 tests (test_a_pos, test_b_basic, + 10 in test_many)
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n\n"
        "@pytest.fixture\n"
        "def base_val() -> int:\n"
        '    raise RuntimeError("fixture database offline")\n',
        encoding="utf-8",
    )
    rc, p_fx = _run_cli_json(["verify", "--repo", str(repo), "--max-gate", "1", "--json"], capsys)
    assert rc == 1 and p_fx["verdict"] == FAIL
    fx_findings = [f for f in p_fx["findings"] if f["kind"] == "fixture_error"]
    assert len(fx_findings) == 1
    assert fx_findings[0]["affected_tests"] == 12
    assert fx_findings[0]["location"].startswith("tests/conftest.py:")
    assert fx_findings[0]["attribution"] == "patch_introduced"
    assert len(fx_findings[0]["sample_tests"]) == 3
    assert p_fx["telemetry"]["returned_tokens_est"] < 400

    # Verify `invaris repro <run_id> <finding_id>` returns and executes the minimal pytest command
    repro_rc, repro_info = _run_cli_json(
        ["repro", p_fx["run_id"], fx_findings[0]["id"], "--repo", str(repo), "--json"], capsys
    )
    assert repro_rc == 0
    assert repro_info["minimal_command"].startswith("pytest -q ")
    exec_rc = cli_main(
        ["repro", p_fx["run_id"], fx_findings[0]["id"], "--repo", str(repo), "--exec"]
    )
    capsys.readouterr()
    assert exec_rc == 1  # reproduces the failure cleanly!

    # Restore conftest.py, then introduce 2 genuinely distinct assertion failures in mod_a & mod_b
    _git(repo, "checkout", "--", "tests/conftest.py")
    (repo / "src" / "pkg" / "mod_a.py").write_text(
        "from pkg.shared import scale\n\n\n"
        "def compute_a(x: int) -> int:\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return scale(x) + 999\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "mod_b.py").write_text(
        "from pkg.shared import scale\n\n\n"
        "def compute_b(x: int) -> int:\n"
        "    return scale(x) + 888\n",
        encoding="utf-8",
    )
    p_two = verify_patch(repo, max_gate=1)
    assert p_two["verdict"] == FAIL
    test_findings = [f for f in p_two["findings"] if f["kind"] == "test_failure"]
    # test_a_pos, test_b_basic, test_b_zero, and the 10 test_many tests fail on distinct assertions
    assert len(test_findings) >= 2
    files_flagged = {f["location"].split(":")[0] for f in test_findings}
    assert "tests/test_a.py" in files_flagged and "tests/test_b.py" in files_flagged


# ---------------------------------------------------------------------------
# 4. Isolated HEAD worktree baseline attribution + cleanup
# ---------------------------------------------------------------------------


def test_head_baseline_separates_pre_existing_from_patch_introduced_and_cleans_worktree(
    tmp_path: Path,
) -> None:
    repo = _make_multimodule_repo(tmp_path, with_pre_existing_failure=True)

    # Cold-start on clean HEAD with pre-existing failure in test_legacy.py:
    # must attribute it to `pre_existing_failures` and award PASS!
    p_clean = verify_patch(repo, max_gate=1)
    assert p_clean["verdict"] == PASS
    assert p_clean["findings"] == []
    assert len(p_clean["pre_existing_failures"]) == 1
    assert p_clean["pre_existing_failures"][0]["attribution"] == "pre_existing"

    # Unrelated clean edit to mod_a.py must NOT be blocked by the pre-existing failure.
    (repo / "src" / "pkg" / "mod_a.py").write_text(
        "from pkg.shared import scale\n\n\n"
        "def compute_a(x: int) -> int:\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return 1 + scale(x)\n",
        encoding="utf-8",
    )
    p_unrelated = verify_patch(repo, max_gate=1)
    assert p_unrelated["verdict"] == PASS

    # Introduce a real regression in mod_b.py (which shares mod_b with test_legacy.py!):
    # test_b_* fail as `patch_introduced`, while test_legacy_broken stays `pre_existing`.
    (repo / "src" / "pkg" / "mod_b.py").write_text(
        "from pkg.shared import scale\n\n\n"
        "def compute_b(x: int) -> int:\n"
        "    return scale(x) + 77\n",
        encoding="utf-8",
    )
    p_reg = verify_patch(repo, max_gate=1)
    assert p_reg["verdict"] == FAIL
    assert any(f["attribution"] == "patch_introduced" for f in p_reg["findings"])
    assert any(f["attribution"] == "pre_existing" for f in p_reg["pre_existing_failures"])

    # Verify NO leftover git worktree remains attached to the repository.
    wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
    assert wt_list.count("worktree ") == 1

    # With `fail_on_pre_existing = true`, the pre-existing failure becomes blocking FAIL.
    _git(repo, "checkout", "--", "src/pkg/mod_a.py", "src/pkg/mod_b.py")
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            "fail_on_pre_existing = false", "fail_on_pre_existing = true"
        ),
        encoding="utf-8",
    )
    p_strict_pe = verify_patch(repo, max_gate=1, allow_protected_edits=True, no_cache=True)
    assert p_strict_pe["verdict"] == FAIL
    assert any(f["attribution"] == "pre_existing" for f in p_strict_pe["findings"])


def test_new_untracked_failing_test_attributed_patch_introduced(tmp_path: Path) -> None:
    repo = _make_multimodule_repo(tmp_path)
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS  # seed impact map

    (repo / "tests" / "test_brand_new.py").write_text(
        "from pkg.mod_a import compute_a\n\n\n"
        "def test_new_regression() -> None:\n"
        "    assert compute_a(1) == 999\n",
        encoding="utf-8",
    )
    p = verify_patch(repo, max_gate=1)
    assert p["verdict"] == FAIL
    assert len(p["findings"]) == 1
    assert p["findings"][0]["attribution"] == "patch_introduced"
    assert p["findings"][0]["location"].startswith("tests/test_brand_new.py:")


def test_head_attribution_failure_keeps_finding_with_unknown_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from invaris.head_baseline import BaselineAttributionResult

    repo = _make_multimodule_repo(tmp_path)
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    (repo / "src" / "pkg" / "mod_a.py").write_text(
        "from pkg.shared import scale\n\n\n"
        "def compute_a(x: int) -> int:\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return scale(x) + 42\n",
        encoding="utf-8",
    )

    def _broken_attr(repo_root, base_sha, failures, python_exe, timeout_s, *, env=None):
        return BaselineAttributionResult(
            attributions={f.nodeid: "unknown" for f in failures},
            elapsed_ms=5,
            worktree_error="simulated worktree timeout",
        )

    monkeypatch.setattr("invaris.adapters.pytest_cov.attribute_failures", _broken_attr)
    p = verify_patch(repo, max_gate=1)
    assert p["verdict"] == FAIL
    assert p["findings"]
    assert all(f["attribution"] == "unknown" for f in p["findings"])
    assert any("head_baseline_error" in g for g in p["gaps"])


# ---------------------------------------------------------------------------
# 5. Diff branch coverage strict vs non-blocking gap
# ---------------------------------------------------------------------------


def test_diff_branch_coverage_strict_fail_vs_non_blocking_gap(tmp_path: Path) -> None:
    repo = _make_multimodule_repo(tmp_path)
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS  # seed impact map

    # Add a large uncovered branch in mod_a.py (medium tier requires >= 80%).
    (repo / "src" / "pkg" / "mod_a.py").write_text(
        "from pkg.shared import scale\n\n\n"
        "def compute_a(x: int) -> int:\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    if x > 100:\n"
        "        y = x * 10\n"
        "        z = y + 5\n"
        "        return z\n"
        "    return scale(x) + 1\n",
        encoding="utf-8",
    )

    # Default `strict_diff_coverage = true` -> blocking FAIL
    p_strict = verify_patch(repo, max_gate=1)
    assert p_strict["verdict"] == FAIL
    dc_findings = [f for f in p_strict["findings"] if f["kind"] == "diff_coverage"]
    assert len(dc_findings) == 1
    assert dc_findings[0]["location"].startswith("src/pkg/mod_a.py:")
    assert dc_findings[0]["rule"] == "diff_branch_coverage"

    # Flip `strict_diff_coverage = false` -> PASS with non-blocking gap
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            "strict_diff_coverage = true", "strict_diff_coverage = false"
        ),
        encoding="utf-8",
    )
    p_loose = verify_patch(repo, max_gate=1, allow_protected_edits=True)
    assert p_loose["verdict"] == PASS
    assert p_loose["findings"] == []
    assert any("Diff branch coverage" in g for g in p_loose["gaps"])


# ---------------------------------------------------------------------------
# 6. Fail-fast halt on Gate 0 failure (Gate 1 does not run)
# ---------------------------------------------------------------------------


def test_gate0_failure_halts_before_gate1(tmp_path: Path) -> None:
    repo = _make_multimodule_repo(tmp_path)
    # Introduce a Gate 0 lint failure (unused import)
    (repo / "src" / "pkg" / "mod_a.py").write_text(
        "import os\n\nfrom pkg.shared import scale\n\n\n"
        "def compute_a(x: int) -> int:\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return scale(x) + 1\n",
        encoding="utf-8",
    )
    p = verify_patch(repo, max_gate=1)
    assert p["verdict"] == FAIL
    assert p["stopped_at_gate"] == 0
    assert "gate1_behavior_coverage" not in p["gates"]


# ---------------------------------------------------------------------------
# 7. Missing coverage tool, runner crash, or timeout -> INCONCLUSIVE (never cached)
# ---------------------------------------------------------------------------


def test_missing_coverage_module_returns_inconclusive_with_gap(tmp_path: Path) -> None:
    repo = _make_multimodule_repo(tmp_path)
    # Fake python wrapper that reports `coverage` missing on the tool probe.
    fake_py = tmp_path / "no_cov_python.sh"
    fake_py.write_text(
        '#!/bin/sh\necho "MISSING:coverage"\nexit 10\n',
        encoding="utf-8",
    )
    fake_py.chmod(fake_py.stat().st_mode | stat.S_IEXEC)

    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8") + f'\n[tools]\npython = "{fake_py}"\n'
        if "[tools]" not in cpath.read_text(encoding="utf-8")
        else cpath.read_text(encoding="utf-8").replace(
            'test = ["pytest", "-q"]',
            f'test = ["pytest", "-q"]\npython = "{fake_py}"',
        ),
        encoding="utf-8",
    )
    p = verify_patch(repo, max_gate=1, allow_protected_edits=True)
    assert p["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "tool_missing" for f in p["findings"])
    assert any("coverage" in g for g in p["gaps"])


def test_runner_crash_returns_inconclusive_and_is_not_cached(tmp_path: Path) -> None:
    repo = _make_multimodule_repo(tmp_path)
    # Pass an invalid pytest flag via [tools].test -> pytest usage error (rc=4, no report).
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            'test = ["pytest", "-q"]',
            'test = ["pytest", "--invaris-nonexistent-flag-xyz"]',
        ),
        encoding="utf-8",
    )
    p1 = verify_patch(repo, max_gate=1, allow_protected_edits=True)
    assert p1["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "runner_error" for f in p1["findings"])

    # Fixing the contract must NOT serve any stale INCONCLUSIVE cache.
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            'test = ["pytest", "--invaris-nonexistent-flag-xyz"]',
            'test = ["pytest", "-q"]',
        ),
        encoding="utf-8",
    )
    p2 = verify_patch(repo, max_gate=1, allow_protected_edits=True)
    assert p2["verdict"] == PASS


def test_gate1_timeout_returns_inconclusive(tmp_path: Path) -> None:
    repo = _make_multimodule_repo(tmp_path)
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS  # seed impact map first

    (repo / "tests" / "test_slow.py").write_text(
        "import time\n\n\ndef test_sleeps() -> None:\n    time.sleep(5)\n    assert True\n",
        encoding="utf-8",
    )
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace("gate1_timeout_s = 60", "gate1_timeout_s = 1"),
        encoding="utf-8",
    )
    p = verify_patch(repo, max_gate=1, allow_protected_edits=True)
    assert p["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "timeout" for f in p["findings"])


# ---------------------------------------------------------------------------
# 8. Unchanged repeat run & unrelated docs edit reuse cached Gate 1 results
# ---------------------------------------------------------------------------


def test_repeat_run_and_unrelated_docs_edit_reuse_gate1_cache(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_multimodule_repo(tmp_path)

    # Run 1: cold start seeds Gate 0 + Gate 1 caches
    rc1, p1 = _run_cli_json(["verify", "--repo", str(repo), "--max-gate", "1", "--json"], capsys)
    assert rc1 == 0 and p1["verdict"] == PASS
    assert p1["telemetry"]["cache_hits"] == 0
    assert "ran: 4/4 tests" in p1["gates"]["gate1_behavior_coverage"]

    # Run 2: unchanged working tree -> Gate 0 (5/5) + Gate 1 (2 test files = 4 tests) cached!
    rc2, p2 = _run_cli_json(["verify", "--repo", str(repo), "--max-gate", "1", "--json"], capsys)
    assert rc2 == 0 and p2["verdict"] == PASS
    assert "ran: 0/4 tests, cached: 4" in p2["gates"]["gate1_behavior_coverage"]
    assert p2["telemetry"]["tests_skipped_by_impact_or_cache"] == 4
    assert p2["telemetry"]["cache_hits"] >= 7  # 5 Gate 0 + 2 Gate 1 test files

    # Run 3: edit ONLY docs/README.md -> Python Gate 1 cache STILL reused (0 tests re-executed)!
    (repo / "docs" / "README.md").write_text("# pkg\n\nUpdated docs.\n", encoding="utf-8")
    rc3, p3 = _run_cli_json(["verify", "--repo", str(repo), "--max-gate", "1", "--json"], capsys)
    assert rc3 == 0 and p3["verdict"] == PASS
    assert "ran: 0/4 tests, cached: 4" in p3["gates"]["gate1_behavior_coverage"]
    assert p3["telemetry"]["tests_skipped_by_impact_or_cache"] == 4
    assert p3["telemetry"]["cache_hits"] >= 6  # 4 static Gate 0 + 2 Gate 1 test files
    assert os.path.isfile(repo / ".invaris" / "runs" / p3["run_id"] / "verdict.json")
