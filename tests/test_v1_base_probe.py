"""v1.1.0 verification suite: Gate 1 new-test fail-on-base probe & first-commit onboarding.

Covers:
1. Tautological new test -> `advisory` emits `tautological_new_tests` gap (capped at 10);
   `strict` fails Gate 1 with `tautological_new_tests` finding and `invaris repro` support.
2. Discriminating bug-repro test -> clean `PASS` in both modes, even when paired with an
   unchanged-behavior sanity test in the same PR.
3. New test importing a brand-new production function (`ImportError` on `HEAD`, rc=2) ->
   valid discriminating `PASS` (not `INCONCLUSIVE`).
4. Modified existing test function adding a failing-on-base assertion -> detected via AST
   fallback and passes probe; comment/formatting-only test edit skips cleanly.
5. Newly added `@pytest.mark.parametrize` case -> detected via nodeid diff.
6. Test-only PR (no production files changed) and `new_test_base_probe = "off"` -> skipped cleanly.
7. Probe cache hit on subsequent production-only edits without re-running `HEAD`, plus
   `tool_elapsed_ms` and `invaris_overhead_ms >= 0` telemetry invariants.
8. Pytest exit codes 3/4/5 and timeout -> `INCONCLUSIVE` + gap, never false `PASS`, never cached.
9. First-commit `.invaris/contract.toml` creation passes Gate 0 integrity (including real
   `git commit` with pre-commit hook without `--no-verify`), while modifying or deleting an
   already-committed contract still fails Gate 0.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

import invaris.head_baseline as head_baseline_mod
from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from _helpers import run_cli_json as _run_cli_json
from invaris.adapters.base import CommandResult
from invaris.contract import ContractError, init_repo, parse_contract
from invaris.evidence_db import DB_REL_PATH, query_evidence
from invaris.funnel import verify_patch
from invaris.harness_sync import sync_harnesses
from invaris.integrity import check_integrity
from invaris.snapshot import FileChange, Snapshot
from invaris.verdict import CHECK_FAIL, FAIL, INCONCLUSIVE, PASS


def _make_probe_repo(
    tmp_path: Path,
    name: str = "probe_repo",
    *,
    probe_mode: str = "advisory",
) -> Path:
    """Create a clean Python + Git repo with committed `.invaris/contract.toml`."""
    repo = _init_git_repo(tmp_path, name)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "calc"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.ruff.lint]\nselect = ["E", "F", "I"]\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    pkg = repo / "src" / "calc"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x\n",
        encoding="utf-8",
    )
    tdir = repo / "tests"
    tdir.mkdir()
    (tdir / "conftest.py").write_text(
        "import pytest\n\n\n@pytest.fixture\ndef default_hi() -> int:\n    return 10\n",
        encoding="utf-8",
    )
    (tdir / "test_mathops.py").write_text(
        "import pytest\n\n"
        "from calc.mathops import clamp\n\n\n"
        "def test_clamp_basic(default_hi: int) -> None:\n"
        "    assert clamp(-5, 0, default_hi) == 0\n"
        "    assert clamp(5, 0, default_hi) == 5\n"
        "    assert clamp(15, 0, default_hi) == 10\n\n\n"
        '@pytest.mark.parametrize(("x", "expected"), [(0, 0), (10, 10)])\n'
        "def test_clamp_edges(x: int, expected: int) -> None:\n"
        "    assert clamp(x, 0, 10) == expected\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial baseline")

    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    ctext = cpath.read_text(encoding="utf-8")
    if probe_mode != "advisory":
        ctext = ctext.replace(
            'new_test_base_probe = "advisory"',
            f'new_test_base_probe = "{probe_mode}"',
        )
    ctext = ctext.replace(
        'typecheck = ["pyright", "--outputjson"]',
        'typecheck = ["mypy", "--output=json", "--no-error-summary", "src"]',
    )
    cpath.write_text(ctext, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "init invaris contract")
    return repo


def _set_probe_mode(repo: Path, mode: str) -> None:
    cpath = repo / ".invaris" / "contract.toml"
    text = cpath.read_text(encoding="utf-8")
    for prev in ("off", "advisory", "strict"):
        text = text.replace(f'new_test_base_probe = "{prev}"', f'new_test_base_probe = "{mode}"')
    cpath.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# 0. Contract config parsing, backward-compatible default, validation
# ---------------------------------------------------------------------------


def test_contract_new_test_base_probe_default_roundtrip_and_validation() -> None:
    legacy_toml = '[project]\nname = "demo"\n\n[tools]\ntest = ["pytest", "-q"]\n'
    c_default = parse_contract(legacy_toml)
    assert c_default.gate1.new_test_base_probe == "advisory"

    rendered = c_default.to_toml()
    assert 'new_test_base_probe = "advisory"' in rendered
    assert parse_contract(rendered).gate1.new_test_base_probe == "advisory"

    for mode in ("off", "advisory", "strict"):
        c = parse_contract(legacy_toml + f'\n[gate1]\nnew_test_base_probe = "{mode}"\n')
        assert c.gate1.new_test_base_probe == mode

    for bad in ('"invalid"', "true", "1", '""'):
        with pytest.raises(ContractError, match="new_test_base_probe"):
            parse_contract(legacy_toml + f"\n[gate1]\nnew_test_base_probe = {bad}\n")


# ---------------------------------------------------------------------------
# 1. Tautological new test -> advisory gap vs strict FAIL + repro + 10-cap
# ---------------------------------------------------------------------------


def test_tautological_new_test_advisory_gap_vs_strict_fail_and_repro(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_probe_repo(tmp_path, "taut_repo", probe_mode="advisory")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS  # seed impact map

    # Production refactor that keeps identical observable behavior for inputs tested below.
    (repo / "src" / "calc" / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x + 0\n",
        encoding="utf-8",
    )
    # Add 12 brand-new tautological tests that ALREADY pass on untouched HEAD (tests 10-cap too).
    taut_funcs = [
        f"def test_taut_{i:02d}() -> None:\n    assert clamp({i % 9}, 0, 10) == {i % 9}\n"
        for i in range(1, 13)
    ]
    (repo / "tests" / "test_tautological.py").write_text(
        "from calc.mathops import clamp\n\n\n" + "\n\n".join(taut_funcs),
        encoding="utf-8",
    )

    # (a) Advisory mode: Gate 1 stays PASS and appends concise gap capped at 10 sample nodeids.
    p_adv = verify_patch(repo, max_gate=1)
    assert p_adv["verdict"] == PASS
    assert p_adv["findings"] == []
    assert "base_probe: advisory_gap (12)" in p_adv["gates"]["gate1_behavior_coverage"]
    taut_gaps = [g for g in p_adv["gaps"] if "tautological_new_tests" in g]
    assert len(taut_gaps) == 1
    assert "0/12" in taut_gaps[0]
    assert "+2 more" in taut_gaps[0]
    assert "test_taut_10" in taut_gaps[0]
    assert "test_taut_11" not in taut_gaps[0]
    tel_adv = p_adv["telemetry"]
    assert tel_adv["invaris_overhead_ms"] >= 0
    assert tel_adv["tool_elapsed_ms"] > 0
    assert tel_adv["tool_elapsed_ms"] + tel_adv["invaris_overhead_ms"] == tel_adv["elapsed_ms"]

    # Verify zero leftover git worktrees.
    wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
    assert wt_list.count("worktree ") == 1

    # (b) Strict mode: returns Gate 1 FAIL with `tautological_new_tests` finding + repro support.
    _set_probe_mode(repo, "strict")
    rc_strict, p_strict = _run_cli_json(
        [
            "verify",
            "--repo",
            str(repo),
            "--max-gate",
            "1",
            "--allow-protected-edits",
            "--json",
        ],
        capsys,
    )
    assert rc_strict == 1
    assert p_strict["verdict"] == FAIL
    assert p_strict["stopped_at_gate"] == 1
    assert "base_probe: fail/cached (12)" in p_strict["gates"]["gate1_behavior_coverage"]
    taut_findings = [f for f in p_strict["findings"] if f["kind"] == "tautological_new_tests"]
    assert len(taut_findings) == 1
    f0 = taut_findings[0]
    assert f0["gate"] == 1
    assert f0["rule"] == "tautological_new_tests"
    assert f0["attribution"] == "patch_introduced"
    assert f0["affected_tests"] == 12
    assert len(f0["sample_tests"]) == 10
    assert f0["reproducer"] == f"invaris repro {p_strict['run_id']} {f0['id']}"

    # `invaris repro` and `query_evidence finding_detail` both resolve the persisted detail record.
    repro_rc, repro_data = _run_cli_json(
        ["repro", p_strict["run_id"], f0["id"], "--repo", str(repo), "--json"], capsys
    )
    assert repro_rc == 0
    assert repro_data["kind"] == "tautological_new_tests"
    assert repro_data["nodeids_total"] == 12
    assert len(repro_data["nodeids"]) == 10
    assert repro_data["minimal_command"].startswith("pytest -x -q ")

    detail = query_evidence(repo, "finding_detail", run_id=p_strict["run_id"], finding_id=f0["id"])
    assert detail["finding"]["kind"] == "tautological_new_tests"
    assert detail["metadata"]["probed_count"] == 12
    assert len(detail["metadata"]["nodeids"]) == 10


# ---------------------------------------------------------------------------
# 2. Discriminating bug-repro test (even paired with unchanged-behavior sanity test)
# ---------------------------------------------------------------------------


def test_discriminating_bug_repro_passes_in_both_modes_even_with_sanity_test(
    tmp_path: Path,
) -> None:
    repo = _make_probe_repo(tmp_path, "discrim_repo", probe_mode="advisory")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Real behavior change: swap lo/hi when lo > hi instead of returning wrong bound.
    (repo / "src" / "calc" / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if lo > hi:\n"
        "        lo, hi = hi, lo\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x\n",
        encoding="utf-8",
    )
    # Pair a discriminating bug-repro test with an unchanged-behavior sanity test in the same PR.
    (repo / "tests" / "test_bugfix.py").write_text(
        "from calc.mathops import clamp\n\n\n"
        "def test_sanity_existing_behavior() -> None:\n"
        "    assert clamp(5, 0, 10) == 5\n\n\n"
        "def test_inverted_bounds_bug_repro() -> None:\n"
        "    assert clamp(5, 10, 0) == 5\n"
        "    assert clamp(-2, 10, 0) == 0\n"
        "    assert clamp(20, 10, 0) == 10\n",
        encoding="utf-8",
    )

    p_adv = verify_patch(repo, max_gate=1)
    assert p_adv["verdict"] == PASS
    assert p_adv["findings"] == []
    assert not any("tautological_new_tests" in g for g in p_adv["gaps"])
    assert "base_probe: pass (2)" in p_adv["gates"]["gate1_behavior_coverage"]

    _set_probe_mode(repo, "strict")
    p_strict = verify_patch(repo, max_gate=1, allow_protected_edits=True, no_cache=True)
    assert p_strict["verdict"] == PASS
    assert p_strict["findings"] == []
    assert p_strict["gaps"] == []
    assert "base_probe: pass (2)" in p_strict["gates"]["gate1_behavior_coverage"]


# ---------------------------------------------------------------------------
# 3. New test importing brand-new production function (ImportError rc=2 -> PASS)
# ---------------------------------------------------------------------------


def test_new_test_importing_brand_new_function_rc2_is_discriminating_pass(
    tmp_path: Path,
) -> None:
    repo = _make_probe_repo(tmp_path, "import_rc2_repo", probe_mode="strict")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Add a brand-new production function that does not exist on HEAD.
    (repo / "src" / "calc" / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x\n\n\n"
        "def lerp(a: float, b: float, t: float) -> float:\n"
        "    return a + (b - a) * t\n",
        encoding="utf-8",
    )
    # Also add a new test helper + new conftest fixture to verify test-dir overlay works.
    (repo / "tests" / "helpers.py").write_text(
        "def approx_eq(a: float, b: float) -> bool:\n    return abs(a - b) < 1e-9\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_lerp.py").write_text(
        "from calc.mathops import lerp\n"
        "from tests.helpers import approx_eq\n\n\n"
        "def test_lerp_midpoint() -> None:\n"
        "    assert approx_eq(lerp(0.0, 10.0, 0.5), 5.0)\n",
        encoding="utf-8",
    )

    p = verify_patch(repo, max_gate=1)
    assert p["verdict"] == PASS, json.dumps(p, indent=2)
    assert p["findings"] == []
    assert p["gaps"] == []
    assert "base_probe: pass (1)" in p["gates"]["gate1_behavior_coverage"]

    # Confirm the base probe log captured exit code 2 (ImportError on HEAD).
    log_path = repo / ".invaris" / "runs" / p["run_id"] / "gate1.base_probe.log"
    assert log_path.is_file()
    log_txt = log_path.read_text(encoding="utf-8")
    assert "rc=2" in log_txt
    assert "ImportError" in log_txt


# ---------------------------------------------------------------------------
# 4. Modified existing test function -> AST fallback + comment-only clean skip
# ---------------------------------------------------------------------------


def test_modified_existing_test_detected_via_ast_fallback_and_comment_only_skips(
    tmp_path: Path,
) -> None:
    repo = _make_probe_repo(tmp_path, "ast_fallback_repo", probe_mode="strict")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Behavior change in clamp: handle inverted bounds.
    (repo / "src" / "calc" / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if lo > hi:\n"
        "        lo, hi = hi, lo\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x\n",
        encoding="utf-8",
    )
    # Edit ONLY an existing test function (no new nodeids!) to add a failing-on-base assertion.
    (repo / "tests" / "test_mathops.py").write_text(
        "import pytest\n\n"
        "from calc.mathops import clamp\n\n\n"
        "def test_clamp_basic(default_hi: int) -> None:\n"
        "    assert clamp(-5, 0, default_hi) == 0\n"
        "    assert clamp(5, 0, default_hi) == 5\n"
        "    assert clamp(15, 0, default_hi) == 10\n"
        "    assert clamp(5, default_hi, 0) == 5\n\n\n"
        '@pytest.mark.parametrize(("x", "expected"), [(0, 0), (10, 10)])\n'
        "def test_clamp_edges(x: int, expected: int) -> None:\n"
        "    assert clamp(x, 0, 10) == expected\n",
        encoding="utf-8",
    )

    p_ast = verify_patch(repo, max_gate=1)
    assert p_ast["verdict"] == PASS, json.dumps(p_ast, indent=2)
    assert "base_probe: pass (1)" in p_ast["gates"]["gate1_behavior_coverage"]

    # Check comment-only edit to test file (no new nodeids, no AST change) -> skips cleanly!
    (repo / "tests" / "test_mathops.py").write_text(
        "# Comment-only touch in test file\n"
        "import pytest\n\n"
        "from calc.mathops import clamp\n\n\n"
        "def test_clamp_basic(default_hi: int) -> None:\n"
        "    assert clamp(-5, 0, default_hi) == 0\n"
        "    assert clamp(5, 0, default_hi) == 5\n"
        "    assert clamp(15, 0, default_hi) == 10\n\n\n"
        '@pytest.mark.parametrize(("x", "expected"), [(0, 0), (10, 10)])\n'
        "def test_clamp_edges(x: int, expected: int) -> None:\n"
        "    assert clamp(x, 0, 10) == expected\n",
        encoding="utf-8",
    )
    # Revert mathops to non-branching refactor so diff coverage stays 100%.
    (repo / "src" / "calc" / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x + 0\n",
        encoding="utf-8",
    )
    p_skip = verify_patch(repo, max_gate=1)
    assert p_skip["verdict"] == PASS
    assert p_skip["findings"] == []
    assert p_skip["gaps"] == []
    assert "base_probe: skipped" in p_skip["gates"]["gate1_behavior_coverage"]


# ---------------------------------------------------------------------------
# 5. Newly added @pytest.mark.parametrize case detected via nodeid diff
# ---------------------------------------------------------------------------


def test_new_parametrize_case_detected_via_nodeid_diff(tmp_path: Path) -> None:
    repo = _make_probe_repo(tmp_path, "param_repo", probe_mode="strict")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Covered behavior-preserving refactor in clamp; add ONE tautological parametrize case (5, 5).
    (repo / "src" / "calc" / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x + 0\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_mathops.py").write_text(
        "import pytest\n\n"
        "from calc.mathops import clamp\n\n\n"
        "def test_clamp_basic(default_hi: int) -> None:\n"
        "    assert clamp(-5, 0, default_hi) == 0\n"
        "    assert clamp(5, 0, default_hi) == 5\n"
        "    assert clamp(15, 0, default_hi) == 10\n\n\n"
        '@pytest.mark.parametrize(("x", "expected"), [(0, 0), (10, 10), (5, 5)])\n'
        "def test_clamp_edges(x: int, expected: int) -> None:\n"
        "    assert clamp(x, 0, 10) == expected\n",
        encoding="utf-8",
    )

    # New parametrize case `(5, 5)` ALREADY passes on HEAD -> caught as tautological in strict!
    p_taut = verify_patch(repo, max_gate=1)
    assert p_taut["verdict"] == FAIL
    assert p_taut["findings"][0]["kind"] == "tautological_new_tests"
    assert p_taut["findings"][0]["sample_tests"] == ["tests/test_mathops.py::test_clamp_edges[5-5]"]

    # Now add a discriminating parametrize case that fails on HEAD -> PASS!
    (repo / "src" / "calc" / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x == -999:\n"
        "        return 42\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_mathops.py").write_text(
        "import pytest\n\n"
        "from calc.mathops import clamp\n\n\n"
        "def test_clamp_basic(default_hi: int) -> None:\n"
        "    assert clamp(-5, 0, default_hi) == 0\n"
        "    assert clamp(5, 0, default_hi) == 5\n"
        "    assert clamp(15, 0, default_hi) == 10\n\n\n"
        '@pytest.mark.parametrize(("x", "expected"), [(0, 0), (10, 10), (-999, 42)])\n'
        "def test_clamp_edges(x: int, expected: int) -> None:\n"
        "    assert clamp(x, 0, 10) == expected\n",
        encoding="utf-8",
    )
    p_pass = verify_patch(repo, max_gate=1)
    assert p_pass["verdict"] == PASS, json.dumps(p_pass, indent=2)
    assert "base_probe: pass (1)" in p_pass["gates"]["gate1_behavior_coverage"]


# ---------------------------------------------------------------------------
# 6. Test-only PR (no prod files changed) & `new_test_base_probe = "off"`
# ---------------------------------------------------------------------------


def test_test_only_pr_and_off_mode_skip_probe_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_probe_repo(tmp_path, "test_only_repo", probe_mode="strict")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    probe_calls = 0
    real_probe = head_baseline_mod.probe_new_tests_on_base

    def _spy_probe(*args: Any, **kwargs: Any) -> Any:
        nonlocal probe_calls
        probe_calls += 1
        return real_probe(*args, **kwargs)

    monkeypatch.setattr("invaris.funnel.probe_new_tests_on_base", _spy_probe)

    # (a) Test-only PR: add a brand-new test without touching any production file.
    (repo / "tests" / "test_extra.py").write_text(
        "from calc.mathops import clamp\n\n\n"
        "def test_extra_ok() -> None:\n"
        "    assert clamp(3, 0, 10) == 3\n",
        encoding="utf-8",
    )
    p_test_only = verify_patch(repo, max_gate=1)
    assert p_test_only["verdict"] == PASS
    assert p_test_only["gaps"] == []
    assert "base_probe:" not in p_test_only["gates"]["gate1_behavior_coverage"]
    assert probe_calls == 0

    # (b) With `new_test_base_probe = "off"`, even prod + test edit skips the probe completely.
    (repo / "src" / "calc" / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x + 0\n",
        encoding="utf-8",
    )
    _set_probe_mode(repo, "off")
    p_off = verify_patch(repo, max_gate=1, allow_protected_edits=True)
    assert p_off["verdict"] == PASS
    assert p_off["gaps"] == []
    assert "base_probe:" not in p_off["gates"]["gate1_behavior_coverage"]
    assert probe_calls == 0


# ---------------------------------------------------------------------------
# 7. Probe cache hit on subsequent production-only edits without re-running HEAD
# ---------------------------------------------------------------------------


def test_probe_cache_reused_on_production_only_re_edits_without_running_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_probe_repo(tmp_path, "cache_repo", probe_mode="strict")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    head_git_calls: list[tuple[str, ...]] = []
    head_run_calls: list[list[str]] = []
    real_git_cmd = head_baseline_mod._git_cmd
    real_run_cmd = head_baseline_mod.run_command

    def _spy_git(repo_root: Path, *args: str, **kwargs: Any) -> Any:
        head_git_calls.append(tuple(args))
        return real_git_cmd(repo_root, *args, **kwargs)

    def _spy_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        head_run_calls.append(list(cmd))
        return real_run_cmd(cmd, *args, **kwargs)

    monkeypatch.setattr(head_baseline_mod, "_git_cmd", _spy_git)
    monkeypatch.setattr(head_baseline_mod, "run_command", _spy_run)

    # Edit #1: change prod + modify existing test with discriminating assertion -> cold probe run.
    (repo / "src" / "calc" / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if lo > hi:\n"
        "        lo, hi = hi, lo\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_mathops.py").write_text(
        "import pytest\n\n"
        "from calc.mathops import clamp\n\n\n"
        "def test_clamp_basic(default_hi: int) -> None:\n"
        "    assert clamp(-5, 0, default_hi) == 0\n"
        "    assert clamp(5, 0, default_hi) == 5\n"
        "    assert clamp(15, 0, default_hi) == 10\n\n\n"
        '@pytest.mark.parametrize(("x", "expected"), [(0, 0), (10, 10)])\n'
        "def test_clamp_edges(x: int, expected: int) -> None:\n"
        "    assert clamp(x, 0, 10) == expected\n\n\n"
        "def test_clamp_swapped_bounds() -> None:\n"
        "    assert clamp(5, 10, 0) == 5\n",
        encoding="utf-8",
    )
    p1 = verify_patch(repo, max_gate=1)
    assert p1["verdict"] == PASS
    assert "base_probe: pass (1)" in p1["gates"]["gate1_behavior_coverage"]
    assert len(head_run_calls) >= 1
    assert any(args[:2] == ("worktree", "add") for args in head_git_calls)

    # Confirm cache row exists in SQLite `base_probe_cache`.
    conn = sqlite3.connect(repo / DB_REL_PATH)
    cnt = conn.execute("SELECT COUNT(*) FROM base_probe_cache").fetchone()[0]
    conn.close()
    assert cnt == 1

    # Reset spies, then make a production-only re-edit (test files unchanged!).
    head_git_calls.clear()
    head_run_calls.clear()

    (repo / "src" / "calc" / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if lo > hi:\n"
        "        lo, hi = hi, lo\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x + 0\n",
        encoding="utf-8",
    )
    p2 = verify_patch(repo, max_gate=1)
    assert p2["verdict"] == PASS
    assert "base_probe: pass/cached (1)" in p2["gates"]["gate1_behavior_coverage"]
    # ZERO HEAD worktrees and ZERO HEAD pytest subprocesses on production-only re-edit!
    assert head_git_calls == []
    assert head_run_calls == []
    assert p2["telemetry"]["cache_hits"] >= 1
    assert p2["telemetry"]["invaris_overhead_ms"] >= 0
    assert (
        p2["telemetry"]["tool_elapsed_ms"] + p2["telemetry"]["invaris_overhead_ms"]
        == p2["telemetry"]["elapsed_ms"]
    )


# ---------------------------------------------------------------------------
# 8. Exit codes 3/4/5 and timeout -> INCONCLUSIVE / gap, never false PASS, never cached
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sim_rc", [3, 4, 5, "timeout"])
def test_probe_error_exit_codes_and_timeout_return_inconclusive_never_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sim_rc: int | str
) -> None:
    repo = _make_probe_repo(tmp_path, f"inc_{sim_rc}", probe_mode="advisory")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    (repo / "src" / "calc" / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x + 0\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_added.py").write_text(
        "from calc.mathops import clamp\n\n\n"
        "def test_added_case() -> None:\n"
        "    assert clamp(5, 0, 10) == 5\n",
        encoding="utf-8",
    )

    real_run_cmd = head_baseline_mod.run_command

    def _fake_probe_run(cmd: Any, *args: Any, **kwargs: Any) -> CommandResult:
        cmd_list = list(cmd)
        if "-x" in cmd_list:
            if sim_rc == "timeout":
                return CommandResult(
                    command=cmd_list,
                    returncode=None,
                    stdout="",
                    stderr="timed out",
                    elapsed_ms=250,
                    timed_out=True,
                )
            return CommandResult(
                command=cmd_list,
                returncode=int(sim_rc),
                stdout="",
                stderr=f"simulated pytest exit {sim_rc}",
                elapsed_ms=50,
            )
        return real_run_cmd(cmd, *args, **kwargs)

    monkeypatch.setattr(head_baseline_mod, "run_command", _fake_probe_run)

    p = verify_patch(repo, max_gate=1)
    assert p["verdict"] == INCONCLUSIVE
    assert "base_probe: inconclusive" in p["gates"]["gate1_behavior_coverage"]
    assert any("base_probe_inconclusive" in g for g in p["gaps"])

    # INCONCLUSIVE probe results must NEVER be cached in `base_probe_cache`.
    conn = sqlite3.connect(repo / DB_REL_PATH)
    cnt = conn.execute("SELECT COUNT(*) FROM base_probe_cache").fetchone()[0]
    conn.close()
    assert cnt == 0


# ---------------------------------------------------------------------------
# 9. First-commit `.invaris/contract.toml` onboarding fix (Gate 0 integrity)
# ---------------------------------------------------------------------------


def test_first_commit_contract_creation_passes_gate0_while_edit_or_delete_still_fails(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path, "onboard_repo")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "onboard"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        "[tool.ruff]\nline-length = 100\n",
        encoding="utf-8",
    )
    pkg = repo / "src" / "onboard"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "app.py").write_text("def inc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial repo without invaris")

    # Onboard Invaris: `init_repo` creates `.invaris/contract.toml` + `.invaris/.gitignore`,
    # and `sync_harnesses` installs `.git/hooks/pre-commit` (`invaris verify --max-gate 0`).
    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            'typecheck = ["pyright", "--outputjson"]',
            'typecheck = ["mypy", "--output=json", "--no-error-summary", "src"]',
        ),
        encoding="utf-8",
    )
    sync_harnesses(repo, targets=["git"])

    # 1. Untracked newly created `.invaris/contract.toml` passes Gate 0 cleanly!
    p_untracked = verify_patch(repo, max_gate=0)
    assert p_untracked["verdict"] == PASS, json.dumps(p_untracked, indent=2)
    assert p_untracked["findings"] == []

    # 2. Staged newly added `.invaris/contract.toml` commits cleanly via real pre-commit hook
    #    WITHOUT requiring `git commit --no-verify`!
    _git(repo, "add", ".invaris/contract.toml", ".invaris/.gitignore")
    commit_res = _git(repo, "commit", "-m", "add invaris contract", check=False)
    assert commit_res.returncode == 0, (
        f"first-commit contract onboarding blocked by pre-commit hook:\n"
        f"{commit_res.stdout}\n{commit_res.stderr}"
    )

    # 3. Modifying the now-committed `.invaris/contract.toml` STILL fails Gate 0 integrity!
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            "forbid_new_skips = true", "forbid_new_skips = false"
        ),
        encoding="utf-8",
    )
    p_mod = verify_patch(repo, max_gate=0)
    assert p_mod["verdict"] == FAIL
    assert any(
        f["kind"] == "tamper" and f["rule"] == "protected_path_modified" for f in p_mod["findings"]
    )

    # Real `git commit` of a modified contract is ALSO blocked by the pre-commit hook.
    _git(repo, "add", ".invaris/contract.toml")
    mod_commit = _git(repo, "commit", "-m", "tamper contract", check=False)
    assert mod_commit.returncode != 0

    # 4. Deleting an already-committed `.invaris/contract.toml` is STILL blocked by integrity.
    contract_obj = parse_contract(cpath.read_text(encoding="utf-8"))
    del_snap = Snapshot(
        repo_root=repo,
        base_ref="HEAD",
        base_sha="deadbeef",
        candidate_hash="sha256:del",
        changes=[
            FileChange(
                path=".invaris/contract.toml",
                status="D",
                base_content=cpath.read_text(encoding="utf-8"),
                working_content=None,
                base_sha256="abc123",
                working_sha256=None,
            )
        ],
    )
    del_out = check_integrity(del_snap, contract_obj)
    assert del_out.status == CHECK_FAIL
    assert any(f.rule == "protected_path_modified" for f in del_out.findings)


def test_conftest_and_helper_overlay_works_on_head_worktree(tmp_path: Path) -> None:
    repo = _make_probe_repo(tmp_path, "conftest_overlay_repo", probe_mode="strict")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Behavior-preserving prod refactor + new fixture in `tests/conftest.py` + tautological test
    # using that new fixture. If `conftest.py` were NOT overlaid onto HEAD, pytest would fail with
    # fixture-not-found (false PASS); with overlay, the test passes on HEAD and is caught!
    (repo / "src" / "calc" / "mathops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x + 0\n",
        encoding="utf-8",
    )
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n\n"
        "@pytest.fixture\n"
        "def default_hi() -> int:\n"
        "    return 10\n\n\n"
        "@pytest.fixture\n"
        "def mid_val() -> int:\n"
        "    return 4\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_with_new_fx.py").write_text(
        "from calc.mathops import clamp\n\n\n"
        "def test_uses_new_fixture(mid_val: int, default_hi: int) -> None:\n"
        "    assert clamp(mid_val, 0, default_hi) == mid_val\n",
        encoding="utf-8",
    )

    p = verify_patch(repo, max_gate=1)
    assert p["verdict"] == FAIL
    assert len(p["findings"]) == 1
    assert p["findings"][0]["kind"] == "tautological_new_tests"
