"""Regression tests proving permanent ARG_MAX elimination across Gates 1, 2, and HEAD baseline."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import invaris.adapters.pytest_cov as pytest_cov_mod
import invaris.head_baseline as head_baseline_mod
import invaris.mutator as mutator_mod
from invaris.adapters.base import run_command as real_run_command
from invaris.contract import init_repo
from invaris.dedup import TestFailure as DedupTestFailure
from invaris.funnel import verify_patch
from invaris.pytest_targets import (
    MAX_ARGV_TARGETS,
    assert_safe_pytest_argv,
    build_pytest_target_plan,
    extract_pytest_positional_targets,
)
from invaris.verdict import PASS

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "src" / "invaris" / "_plugins"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def test_target_plan_collapsing_subfile_and_guardrail(tmp_path: Path) -> None:
    # 1. >= 80% in a file collapses to whole-file path with no INVARIS_NODEIDS_FILE
    eighty = [f"tests/test_big.py::test_x[{i}]" for i in range(800)]
    plan_whole = build_pytest_target_plan(
        eighty,
        tmp_path,
        known_counts_by_file={"tests/test_big.py": 1000},
        tag="whole",
    )
    assert plan_whole.argv_targets == ["tests/test_big.py"]
    assert plan_whole.nodeids_file is None
    assert not plan_whole.needs_plugin
    assert plan_whole.whole_files == ["tests/test_big.py"]
    assert plan_whole.subfile_nodeids == []

    # 2. from_file_level_ast=True collapses directly to file paths without nodeid filter
    subset_ast = [f"tests/test_a.py::test_one[{i}]" for i in range(5)]
    plan_ast = build_pytest_target_plan(
        subset_ast,
        tmp_path,
        known_counts_by_file={"tests/test_a.py": 1000},
        from_file_level_ast=True,
        tag="ast",
    )
    assert plan_ast.argv_targets == ["tests/test_a.py"]
    assert plan_ast.nodeids_file is None
    assert not plan_ast.needs_plugin

    # 3. Strict sub-file (< 80%) with >15,000 nodeids passes ONLY parent file on argv
    big_sub = [f"tests/test_huge.py::test_case[{i}]" for i in range(15_500)]
    plan_sub = build_pytest_target_plan(
        big_sub,
        tmp_path,
        known_counts_by_file={"tests/test_huge.py": 30_000},
        tag="sub15k",
    )
    assert plan_sub.argv_targets == ["tests/test_huge.py"]
    assert len(plan_sub.argv_targets) < MAX_ARGV_TARGETS
    assert plan_sub.nodeids_file is not None and plan_sub.nodeids_file.is_file()
    assert plan_sub.needs_plugin
    lines = plan_sub.nodeids_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 15_500

    # 4. > MAX_ARGV_TARGETS whole files omits positional args and filters via INVARIS_NODEIDS_FILE
    many_files = [f"tests/test_{i:03d}.py" for i in range(45)]
    plan_many = build_pytest_target_plan(many_files, tmp_path, tag="many45")
    assert plan_many.argv_targets == []
    assert plan_many.nodeids_file is not None and plan_many.nodeids_file.is_file()
    assert len(plan_many.nodeids_file.read_text(encoding="utf-8").splitlines()) == 45

    # 5. Guardrail rejects parametrized nodeids or >MAX_ARGV_TARGETS targets directly on argv
    assert_safe_pytest_argv([sys.executable, "-m", "pytest", "-q", "tests/test_a.py"])
    with pytest.raises(ValueError, match="parametrized nodeid"):
        assert_safe_pytest_argv(
            [sys.executable, "-m", "pytest", "-q", "tests/test_a.py::test_x[0]"]
        )
    with pytest.raises(ValueError, match="exceeds cap"):
        assert_safe_pytest_argv(
            [sys.executable, "-m", "pytest", "-q", *[f"tests/test_{i}.py" for i in range(35)]]
        )


def test_plugin_subfile_filtering_and_deselected_reporting(tmp_path: Path) -> None:
    repo = tmp_path / "subfile_repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_sample.py").write_text(
        "import pytest\n\n\n"
        "@pytest.mark.parametrize('x', range(10))\n"
        "def test_alpha(x: int) -> None:\n"
        "    assert x >= 0\n\n\n"
        "@pytest.mark.parametrize('y', ['a', 'b', 'c'])\n"
        "def test_beta(y: str) -> None:\n"
        "    assert len(y) == 1\n\n\n"
        "class TestGroup:\n"
        "    @pytest.mark.parametrize('z', [1, 2])\n"
        "    def test_member(self, z: int) -> None:\n"
        "        assert z > 0\n\n\n"
        "def test_gamma() -> None:\n"
        "    raise AssertionError('must be deselected')\n",
        encoding="utf-8",
    )

    # Select: 2 specific params of test_alpha, bare function prefix test_beta (3 params),
    # and class prefix TestGroup (2 params) -> 7 selected, 9 deselected (including test_gamma!).
    selectors = [
        "tests/test_sample.py::test_alpha[2]",
        "tests/test_sample.py::test_alpha[7]",
        "tests/test_sample.py::test_beta",
        "tests/test_sample.py::TestGroup",
    ]
    plan = build_pytest_target_plan(
        selectors,
        tmp_path,
        known_counts_by_file={"tests/test_sample.py": 16},
        tag="subfile_live",
    )
    assert plan.argv_targets == ["tests/test_sample.py"]
    assert plan.nodeids_file is not None

    report_json = tmp_path / "report.json"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PLUGIN_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    env["INVARIS_PYTEST_REPORT"] = str(report_json)
    env["INVARIS_NODEIDS_FILE"] = str(plan.nodeids_file)
    env["INVARIS_COVERAGE_CONTEXT"] = "0"
    env["INVARIS_REPO_ROOT"] = str(repo)

    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "--no-header",
        "-p",
        "invaris_gate1_plugin",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:tach",
        *plan.argv_targets,
    ]
    assert_safe_pytest_argv(cmd)
    res = subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "9 deselected" in res.stdout

    data = json.loads(report_json.read_text(encoding="utf-8"))
    assert data["deselected_count"] == 9
    assert sorted(data["passed"]) == [
        "tests/test_sample.py::TestGroup::test_member[1]",
        "tests/test_sample.py::TestGroup::test_member[2]",
        "tests/test_sample.py::test_alpha[2]",
        "tests/test_sample.py::test_alpha[7]",
        "tests/test_sample.py::test_beta[a]",
        "tests/test_sample.py::test_beta[b]",
        "tests/test_sample.py::test_beta[c]",
    ]


def test_over_15k_parametrized_nodeids_gates_1_2_and_head_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_git_repo(tmp_path, "huge_param_repo")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "huge"\nversion = "0.1.0"\n'
        "[tool.ruff]\nline-length = 100\n"
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    pkg = repo / "src" / "huge"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "mathops.py").write_text(
        "def inc(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    tdir = repo / "tests"
    tdir.mkdir()
    # 16,000 parametrized tests (exceeds 15,000 threshold and would blow macOS ARG_MAX on argv)
    (tdir / "test_mathops.py").write_text(
        "import pytest\n\n"
        "from huge.mathops import inc\n\n\n"
        '@pytest.mark.parametrize("n", range(16000))\n'
        "def test_inc_many(n: int) -> None:\n"
        "    assert inc(n) == n + 1\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial 16k tests")

    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    ctext = cpath.read_text(encoding="utf-8")
    ctext = ctext.replace("high = []", 'high = ["src/huge/**"]')
    cpath.write_text(ctext, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "invaris init")

    captured_cmds: list[list[str]] = []

    def _spy_run_command(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        cmd_list = list(cmd)
        if any(Path(tok).name.startswith("pytest") or tok == "pytest" for tok in cmd_list):
            captured_cmds.append(cmd_list)
        return real_run_command(cmd, *args, **kwargs)

    monkeypatch.setattr(pytest_cov_mod, "run_command", _spy_run_command)
    monkeypatch.setattr(mutator_mod, "run_command", _spy_run_command)
    monkeypatch.setattr(head_baseline_mod, "run_command", _spy_run_command)

    # Edit high-risk mathops.py cleanly -> runs Gate 0, Gate 1 (16k tests!), AND Gate 2 mutation!
    (pkg / "mathops.py").write_text(
        "def inc(x: int) -> int:\n    if x < 0:\n        return 0\n    return x + 1\n",
        encoding="utf-8",
    )
    # Add boundary test so diff branch coverage is 100% and mutants are killed cleanly
    (tdir / "test_mathops.py").write_text(
        "import pytest\n\n"
        "from huge.mathops import inc\n\n\n"
        '@pytest.mark.parametrize("n", range(16000))\n'
        "def test_inc_many(n: int) -> None:\n"
        "    assert inc(n) == n + 1\n\n\n"
        "def test_inc_negative() -> None:\n"
        "    assert inc(-5) == 0\n"
        "    assert inc(-1) == 0\n"
        "    assert inc(0) == 1\n",
        encoding="utf-8",
    )

    res = verify_patch(repo, max_gate=2)
    assert res["verdict"] == PASS, json.dumps(res, indent=2)
    assert "gate2_diff_mutation" in res["gates"]
    assert res["gates"]["gate2_diff_mutation"].startswith("PASS")

    # Also test HEAD baseline attribution directly with 15,500 failing parametrized nodeids!
    base_sha = _git(repo, "rev-parse", "HEAD")
    fake_failures = [
        DedupTestFailure(
            nodeid=f"tests/test_mathops.py::test_inc_many[{i}]",
            phase="call",
            exc_type="AssertionError",
            exc_message="boom",
            frames=[],
            longrepr="",
        )
        for i in range(15_500)
    ]
    attr_res = head_baseline_mod.attribute_failures(
        repo,
        base_sha,
        fake_failures,
        sys.executable,
        timeout_s=60.0,
    )
    assert not attr_res.worktree_error
    # All 15,500 passed on clean HEAD -> all attributed as patch_introduced with zero ARG_MAX!
    assert len(attr_res.attributions) == 15_500
    assert all(v == "patch_introduced" for v in attr_res.attributions.values())

    # Guardrail verification: EVERY pytest command across Gate 1, Gate 2, and HEAD baseline
    # had total len(argv) < 50, <= MAX_ARGV_TARGETS targets, and ZERO parametrized nodeids!
    assert len(captured_cmds) >= 5
    for cmd in captured_cmds:
        assert len(cmd) < 50, f"Total pytest argv too long ({len(cmd)}): {cmd[:15]}"
        pos = extract_pytest_positional_targets(cmd)
        assert len(pos) <= MAX_ARGV_TARGETS, f"Too many argv targets ({len(pos)}): {cmd[:15]}"
        assert not any("::" in p and "[" in p for p in pos), f"Parametrized nodeid on argv: {pos}"
