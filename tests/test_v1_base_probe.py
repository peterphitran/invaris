"""v1.1.0 tests for Gate 1 new-test fail-on-base probe and first-commit contract onboarding."""

from __future__ import annotations

import json
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import invaris.base_probe as base_probe_mod
import invaris.head_baseline as head_baseline_mod
from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from _helpers import run_cli_json as _run_cli_json
from invaris.adapters.base import CommandResult
from invaris.base_probe import (
    _derive_test_dirs,
    classify_probe_paths,
    hash_changed_test_files,
)
from invaris.cli import main as cli_main
from invaris.contract import ContractError, init_repo, load_contract, parse_contract
from invaris.evidence_db import DB_REL_PATH, query_evidence
from invaris.funnel import verify_patch
from invaris.harness_sync import sync_harnesses
from invaris.head_baseline import _HeadWorktree
from invaris.integrity import check_integrity
from invaris.pytest_targets import build_pytest_target_plan, extract_probe_pytest_flags
from invaris.snapshot import FileChange, Snapshot, capture_snapshot
from invaris.test_ast_diff import find_modified_test_nodeids
from invaris.verdict import CHECK_FAIL, FAIL, INCONCLUSIVE, PASS


def _make_probe_repo(
    tmp_path: Path,
    name: str = "probe_repo",
    *,
    probe_mode: str = "advisory",
) -> Path:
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
    # These repos have no high tier and assume Gate 2 skips, so opt out of init's default.
    ctext = ctext.replace("mutate_medium = true", "mutate_medium = false")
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


def _make_repo_venv_with_dev_tools(repo: Path) -> Path:
    venv_dir = repo / ".venv"
    subprocess.run(
        ["uv", "venv", "--python", sys.executable, str(venv_dir)],
        check=True,
        capture_output=True,
    )
    venv_py = venv_dir / "bin" / "python"
    site_packages = Path(
        subprocess.run(
            [str(venv_py), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    parent_sp = subprocess.run(
        [sys.executable, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (site_packages / "_dev_tools.pth").write_text(parent_sp + "\n", encoding="utf-8")
    return site_packages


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


def test_tautological_new_test_advisory_gap_vs_strict_fail_and_repro_exec(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_probe_repo(tmp_path, "taut_repo", probe_mode="advisory")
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
    taut_funcs = [
        f"def test_taut_{i:02d}() -> None:\n    assert clamp({i % 9}, 0, 10) == {i % 9}\n"
        for i in range(1, 13)
    ]
    (repo / "tests" / "test_tautological.py").write_text(
        "from calc.mathops import clamp\n\n\n" + "\n\n".join(taut_funcs),
        encoding="utf-8",
    )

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

    wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
    assert wt_list.count("worktree ") == 1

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

    repro_rc, repro_data = _run_cli_json(
        ["repro", p_strict["run_id"], f0["id"], "--repo", str(repo), "--json"], capsys
    )
    assert repro_rc == 0
    assert repro_data["kind"] == "tautological_new_tests"
    assert repro_data["nodeids_total"] == 12
    assert len(repro_data["nodeids"]) == 10
    assert repro_data["base_sha"]
    assert repro_data["reproduces_against"].startswith("base_sha:")

    exec_rc = cli_main(["repro", p_strict["run_id"], f0["id"], "--repo", str(repo), "--exec"])
    exec_out = capsys.readouterr().out
    assert exec_rc == 0
    assert "[invaris repro] replayed 12 test(s) on untouched base" in exec_out

    detail = query_evidence(repo, "finding_detail", run_id=p_strict["run_id"], finding_id=f0["id"])
    assert detail["finding"]["kind"] == "tautological_new_tests"
    assert detail["metadata"]["probed_count"] == 12
    assert len(detail["metadata"]["nodeids"]) == 10


def test_discriminating_bug_repro_passes_in_both_modes_even_with_sanity_test(
    tmp_path: Path,
) -> None:
    repo = _make_probe_repo(tmp_path, "discrim_repo", probe_mode="advisory")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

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


def test_new_test_importing_brand_new_function_rc2_is_discriminating_pass(
    tmp_path: Path,
) -> None:
    repo = _make_probe_repo(tmp_path, "import_rc2_repo", probe_mode="strict")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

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

    log_path = repo / ".invaris" / "runs" / p["run_id"] / "gate1.base_probe.log"
    assert log_path.is_file()
    log_txt = log_path.read_text(encoding="utf-8")
    assert "rc=2" in log_txt
    assert "ImportError" in log_txt


def test_editable_pth_and_pep660_meta_path_isolation_proof_1b(tmp_path: Path) -> None:
    repo = _make_probe_repo(tmp_path, "editable_iso_repo", probe_mode="strict")
    site_packages = _make_repo_venv_with_dev_tools(repo)
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore venv")

    # (a) Editable `.pth` pointing to candidate `repo/src` + brand-new top-level module (Proof 1b).
    (site_packages / "_calc_editable.pth").write_text(
        str((repo / "src").resolve()) + "\n", encoding="utf-8"
    )
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    (repo / "src" / "top_brand_new.py").write_text(
        "def top_fn() -> int:\n    return 7\n", encoding="utf-8"
    )
    (repo / "tests" / "test_top.py").write_text(
        "from top_brand_new import top_fn\n\n\n"
        "def test_top_fn() -> None:\n"
        "    assert top_fn() == 7\n",
        encoding="utf-8",
    )
    p_pth = verify_patch(repo, max_gate=1)
    assert p_pth["verdict"] == PASS, json.dumps(p_pth, indent=2)
    assert "base_probe: pass (1)" in p_pth["gates"]["gate1_behavior_coverage"]

    # (b) PEP 660 `sys.meta_path[0]` redirecting finder pointing into candidate `repo/src`.
    (repo / "src" / "top_brand_new.py").unlink()
    (repo / "tests" / "test_top.py").unlink()
    (site_packages / "_calc_editable.pth").unlink()
    (site_packages / "_editable_impl_calc.py").write_text(
        "import importlib.util, sys\n"
        "from pathlib import Path\n\n"
        "class _RedirectFinder:\n"
        f"    MAPPING = {{'calc': {str((repo / 'src' / 'calc').resolve())!r}}}\n\n"
        "    @classmethod\n"
        "    def find_spec(cls, fullname, path=None, target=None):\n"
        "        if fullname == 'calc':\n"
        "            p = Path(cls.MAPPING['calc']) / '__init__.py'\n"
        "            return importlib.util.spec_from_file_location(fullname, p, "
        "submodule_search_locations=[cls.MAPPING['calc']])\n"
        "        if fullname == 'calc.mathops':\n"
        "            p = Path(cls.MAPPING['calc']) / 'mathops.py'\n"
        "            return importlib.util.spec_from_file_location(fullname, p)\n"
        "        return None\n\n"
        "def install() -> None:\n"
        "    sys.meta_path.insert(0, _RedirectFinder)\n",
        encoding="utf-8",
    )
    (site_packages / "_editable_calc_pep660.pth").write_text(
        "import _editable_impl_calc; _editable_impl_calc.install()\n",
        encoding="utf-8",
    )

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
    (repo / "tests" / "test_pep660.py").write_text(
        "from calc.mathops import clamp\n\n\n"
        "def test_inverted_under_pep660() -> None:\n"
        "    assert clamp(5, 10, 0) == 5\n",
        encoding="utf-8",
    )
    p_pep = verify_patch(repo, max_gate=1, no_cache=True)
    assert p_pep["verdict"] == PASS, json.dumps(p_pep, indent=2)
    assert "base_probe: pass (1)" in p_pep["gates"]["gate1_behavior_coverage"]


def test_flat_layout_test_globs_never_overlay_production_and_preserve_dotdirs(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path, "flat_repo")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "mypkg"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.pytest.ini_options]\ntestpaths = ["mypkg"]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    pkg = repo / "mypkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "core.py").write_text("def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
    (pkg / "test_core.py").write_text(
        "from mypkg.core import double\n\n\n"
        "def test_double() -> None:\n"
        "    assert double(3) == 6\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "flat initial")

    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    ctext = cpath.read_text(encoding="utf-8")
    ctext = ctext.replace(
        'protected_test_globs = ["mypkg/**/*.py"]',
        'protected_test_globs = ["mypkg/**/test_*.py", "./.hidden_tests/**/*.py"]',
    )
    ctext = ctext.replace('new_test_base_probe = "advisory"', 'new_test_base_probe = "strict"')
    ctext = ctext.replace(
        'typecheck = ["pyright", "--outputjson"]',
        'typecheck = ["mypy", "--output=json", "--no-error-summary", "."]',
    )
    cpath.write_text(ctext, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "init flat contract")

    contract = load_contract(repo)
    assert _derive_test_dirs(contract) == [".hidden_tests"]
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    (pkg / "core.py").write_text(
        "def double(x: int) -> int:\n    return 0 if x < 0 else x * 2\n",
        encoding="utf-8",
    )
    (pkg / "test_core.py").write_text(
        "from mypkg.core import double\n\n\n"
        "def test_double() -> None:\n"
        "    assert double(3) == 6\n\n\n"
        "def test_double_neg() -> None:\n"
        "    assert double(-2) == 0\n",
        encoding="utf-8",
    )
    snap = capture_snapshot(repo)
    plan = classify_probe_paths(
        snap,
        contract,
        {
            "mypkg/test_core.py": [
                "mypkg/test_core.py::test_double",
                "mypkg/test_core.py::test_double_neg",
            ]
        },
    )
    assert plan.changed_prod == ["mypkg/core.py"]
    assert plan.overlay_copy == ["mypkg/test_core.py"]

    p_pass = verify_patch(repo, max_gate=1)
    assert p_pass["verdict"] == PASS, json.dumps(p_pass, indent=2)
    assert "base_probe: pass (1)" in p_pass["gates"]["gate1_behavior_coverage"]


def test_overlay_handles_readonly_files_symlinks_and_deleted_helpers(tmp_path: Path) -> None:
    repo = _make_probe_repo(tmp_path, "overlay_edge_repo", probe_mode="strict")
    ro_test = repo / "tests" / "test_ro.py"
    ro_test.write_text(
        "from calc.mathops import clamp\n\n\n"
        "def test_ro() -> None:\n"
        "    assert clamp(1, 0, 10) == 1\n",
        encoding="utf-8",
    )
    old_fixture = repo / "tests" / "old_fixture.txt"
    old_fixture.write_text("stale\n", encoding="utf-8")
    link_file = repo / "tests" / "link_to_prod.py"
    link_file.symlink_to("../src/calc/mathops.py")
    _git(repo, "add", "tests/test_ro.py", "tests/old_fixture.txt", "tests/link_to_prod.py")
    _git(repo, "commit", "-m", "add ro, fixture, symlink")
    ro_test.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)

    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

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
    ro_test.chmod(0o644)
    ro_test.write_text(
        "from calc.mathops import clamp\n\n\n"
        "def test_ro() -> None:\n"
        "    assert clamp(1, 0, 10) == 1\n\n\n"
        "def test_ro_inverted() -> None:\n"
        "    assert clamp(5, 10, 0) == 5\n",
        encoding="utf-8",
    )
    link_file.unlink()
    link_file.write_text("REPLACED = True\n", encoding="utf-8")
    old_fixture.unlink()

    h_with_del = hash_changed_test_files(repo, ["tests/test_ro.py"], ["tests/old_fixture.txt"])
    h_without_del = hash_changed_test_files(repo, ["tests/test_ro.py"], [])
    assert h_with_del != h_without_del

    snap = capture_snapshot(repo)
    plan = classify_probe_paths(snap, load_contract(repo), {"tests/test_ro.py": []})
    assert "tests/old_fixture.txt" in plan.overlay_delete

    p = verify_patch(repo, max_gate=1)
    assert p["verdict"] == PASS, json.dumps(p, indent=2)
    assert "base_probe: pass (1)" in p["gates"]["gate1_behavior_coverage"]
    log_txt = (repo / ".invaris" / "runs" / p["run_id"] / "gate1.base_probe.log").read_text(
        encoding="utf-8"
    )
    assert "AssertionError" in log_txt
    assert "rc=1" in log_txt


def test_modified_existing_test_ast_fallback_docstrings_imports_and_transitive_helpers(
    tmp_path: Path,
) -> None:
    repo = _make_probe_repo(tmp_path, "ast_fallback_repo", probe_mode="strict")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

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

    # Docstring + type-annotation-only edits must skip cleanly (no false strict FAIL).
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
        '"""Module docstring added."""\n\n'
        "import pytest\n\n"
        "from calc.mathops import clamp\n\n\n"
        "def test_clamp_basic(default_hi: int | bool) -> None:\n"
        '    """Function docstring added."""\n'
        "    assert clamp(-5, 0, default_hi) == 0\n"
        "    assert clamp(5, 0, default_hi) == 5\n"
        "    assert clamp(15, 0, default_hi) == 10\n\n\n"
        '@pytest.mark.parametrize(("x", "expected"), [(0, 0), (10, 10)])\n'
        "def test_clamp_edges(x: int, expected: int) -> None:\n"
        "    assert clamp(x, 0, 10) == expected\n",
        encoding="utf-8",
    )
    p_doc = verify_patch(repo, max_gate=1)
    assert p_doc["verdict"] == PASS
    assert p_doc["findings"] == []
    assert "base_probe: skipped" in p_doc["gates"]["gate1_behavior_coverage"]

    # Direct AST-diff unit checks: transitive 2-hop helpers, import swap, autouse fixture.
    base_trans = (
        "CONST = 1\n"
        "def leaf() -> int:\n    return CONST\n"
        "def mid() -> int:\n    return leaf()\n"
        "def test_uses_mid() -> None:\n    assert mid() == 1\n"
        "def test_unrelated() -> None:\n    assert True\n"
    )
    work_trans = base_trans.replace("CONST = 1", "CONST = 2")
    ch_trans = FileChange("tests/t.py", "M", base_trans, work_trans, "a", "b")
    assert find_modified_test_nodeids(
        {"tests/t.py": ch_trans},
        ["tests/t.py"],
        ["tests/t.py::test_uses_mid", "tests/t.py::test_unrelated"],
    ) == ["tests/t.py::test_uses_mid"]

    base_imp = "from pkg.v1 import fn\ndef test_a() -> None:\n    assert fn() == 1\n"
    work_imp = "from pkg.v2 import fn\ndef test_a() -> None:\n    assert fn() == 1\n"
    ch_imp = FileChange("tests/t.py", "M", base_imp, work_imp, "a", "b")
    assert find_modified_test_nodeids(
        {"tests/t.py": ch_imp}, ["tests/t.py"], ["tests/t.py::test_a"]
    ) == ["tests/t.py::test_a"]


def test_new_parametrize_case_detected_via_nodeid_diff(tmp_path: Path) -> None:
    repo = _make_probe_repo(tmp_path, "param_repo", probe_mode="strict")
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

    p_taut = verify_patch(repo, max_gate=1)
    assert p_taut["verdict"] == FAIL
    assert p_taut["findings"][0]["kind"] == "tautological_new_tests"
    assert p_taut["findings"][0]["sample_tests"] == ["tests/test_mathops.py::test_clamp_edges[5-5]"]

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


def test_test_only_pr_and_off_mode_skip_probe_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_probe_repo(tmp_path, "test_only_repo", probe_mode="strict")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    probe_calls = 0
    real_probe = base_probe_mod.probe_new_tests_on_base

    def _spy_probe(*args: Any, **kwargs: Any) -> Any:
        nonlocal probe_calls
        probe_calls += 1
        return real_probe(*args, **kwargs)

    monkeypatch.setattr(base_probe_mod, "probe_new_tests_on_base", _spy_probe)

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
    assert any("worktree" in args and "add" in args for args in head_git_calls)

    conn = sqlite3.connect(repo / DB_REL_PATH)
    cnt = conn.execute("SELECT COUNT(*) FROM base_probe_cache").fetchone()[0]
    conn.close()
    assert cnt == 1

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
    assert head_git_calls == []
    assert head_run_calls == []
    assert p2["telemetry"]["cache_hits"] >= 1
    assert p2["telemetry"]["invaris_overhead_ms"] >= 0
    assert (
        p2["telemetry"]["tool_elapsed_ms"] + p2["telemetry"]["invaris_overhead_ms"]
        == p2["telemetry"]["elapsed_ms"]
    )


@pytest.mark.parametrize("sim_rc", [3, 4, 5, "timeout"])
def test_probe_errors_strict_inconclusive_vs_advisory_gap_never_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sim_rc: int | str
) -> None:
    repo = _make_probe_repo(tmp_path, f"inc_{sim_rc}", probe_mode="strict")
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

    p_strict = verify_patch(repo, max_gate=1)
    assert p_strict["verdict"] == INCONCLUSIVE
    assert "base_probe: inconclusive" in p_strict["gates"]["gate1_behavior_coverage"]
    assert any("base_probe_inconclusive" in g for g in p_strict["gaps"])

    _set_probe_mode(repo, "advisory")
    p_adv = verify_patch(repo, max_gate=1, allow_protected_edits=True)
    assert p_adv["verdict"] == PASS
    assert "base_probe: inconclusive" in p_adv["gates"]["gate1_behavior_coverage"]
    assert any("base_probe_inconclusive" in g for g in p_adv["gaps"])

    conn = sqlite3.connect(repo / DB_REL_PATH)
    cnt = conn.execute("SELECT COUNT(*) FROM base_probe_cache").fetchone()[0]
    conn.close()
    assert cnt == 0


def test_unverified_rc2_and_all_skipped_rc0_are_uncached_inconclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_probe_repo(tmp_path, "guard_rc_repo", probe_mode="strict")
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
    (repo / "tests" / "test_guarded.py").write_text(
        "from calc.mathops import clamp\n\n\n"
        "def test_guarded_case() -> None:\n"
        "    assert clamp(5, 0, 10) == 5\n",
        encoding="utf-8",
    )

    real_run_cmd = head_baseline_mod.run_command
    mode_box = {"kind": "no_report_rc2"}

    def _fake_run(cmd: Any, *args: Any, **kwargs: Any) -> CommandResult:
        cmd_list = list(cmd)
        if "-x" in cmd_list:
            env = kwargs.get("env") or {}
            report_p = Path(env["INVARIS_PYTEST_REPORT"])
            if mode_box["kind"] == "no_report_rc2":
                return CommandResult(cmd_list, 2, "", "SIGINT", 15)
            if mode_box["kind"] == "unrelated_rc2":
                report_p.write_text(
                    json.dumps(
                        {
                            "collected": [],
                            "passed": [],
                            "skipped": [],
                            "failures": [
                                {
                                    "nodeid": "tests/test_unrelated_broken.py",
                                    "phase": "collect",
                                    "exc_type": "ImportError",
                                }
                            ],
                            "exitstatus": 2,
                            "isolation_leaks": [],
                        }
                    ),
                    encoding="utf-8",
                )
                return CommandResult(cmd_list, 2, "", "unrelated error", 15)
            if mode_box["kind"] == "all_skipped_rc0":
                report_p.write_text(
                    json.dumps(
                        {
                            "collected": ["tests/test_guarded.py::test_guarded_case"],
                            "passed": [],
                            "skipped": ["tests/test_guarded.py::test_guarded_case"],
                            "failures": [],
                            "exitstatus": 0,
                            "isolation_leaks": [],
                        }
                    ),
                    encoding="utf-8",
                )
                return CommandResult(cmd_list, 0, "1 skipped", "", 15)
        return real_run_cmd(cmd, *args, **kwargs)

    monkeypatch.setattr(head_baseline_mod, "run_command", _fake_run)

    for case in ("no_report_rc2", "unrelated_rc2", "all_skipped_rc0"):
        mode_box["kind"] = case
        p = verify_patch(repo, max_gate=1)
        assert p["verdict"] == INCONCLUSIVE, f"{case}: {p}"
        assert any("base_probe_inconclusive" in g for g in p["gaps"])

    conn = sqlite3.connect(repo / DB_REL_PATH)
    assert conn.execute("SELECT COUNT(*) FROM base_probe_cache").fetchone()[0] == 0
    conn.close()


def test_importorskip_on_head_returns_inconclusive_not_tautological(tmp_path: Path) -> None:
    repo = _make_probe_repo(tmp_path, "importorskip_repo", probe_mode="strict")
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            "forbid_new_skips = true", "forbid_new_skips = false"
        ),
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris/contract.toml")
    _git(repo, "commit", "-m", "allow importorskip for base probe test")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    (repo / "src" / "calc" / "optmod.py").write_text(
        "def bonus() -> int:\n    return 9\n", encoding="utf-8"
    )
    (repo / "tests" / "test_optmod.py").write_text(
        "import pytest\n\n\n"
        "def test_optional_feature() -> None:\n"
        '    opt = pytest.importorskip("calc.optmod")\n'
        "    assert opt.bonus() == 9\n",
        encoding="utf-8",
    )

    p = verify_patch(repo, max_gate=1)
    assert p["verdict"] == INCONCLUSIVE
    assert not any(f["kind"] == "tautological_new_tests" for f in p["findings"])
    assert any("base_probe_inconclusive" in g for g in p["gaps"])


def test_first_commit_onboarding_allows_tach_and_blocks_base_ref_tamper_bypass(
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
    pre_onboarding_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    init_repo(repo, scaffold_tach=True)
    assert (repo / "tach.toml").is_file()
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            'typecheck = ["pyright", "--outputjson"]',
            'typecheck = ["mypy", "--output=json", "--no-error-summary", "src"]',
        ),
        encoding="utf-8",
    )
    sync_harnesses(repo, targets=["git"])

    p_untracked = verify_patch(repo, max_gate=0)
    assert p_untracked["verdict"] == PASS, json.dumps(p_untracked, indent=2)
    assert p_untracked["findings"] == []

    _git(repo, "add", ".invaris/contract.toml", ".invaris/.gitignore", "tach.toml")
    commit_res = _git(repo, "commit", "-m", "add invaris contract and tach", check=False)
    assert commit_res.returncode == 0, f"{commit_res.stdout}\n{commit_res.stderr}"

    # Tampering with already-committed contract (including clearing `protected_paths`) MUST fail
    # Gate 0 even when `--base-ref` points to a commit before contract onboarding!
    cpath.write_text(
        cpath.read_text(encoding="utf-8")
        .replace(
            'protected_paths = [".invaris/**", "tach.toml", "pyproject.toml"]',
            "protected_paths = []",
        )
        .replace("forbid_new_skips = true", "forbid_new_skips = false"),
        encoding="utf-8",
    )
    p_bypass = verify_patch(repo, base_ref=pre_onboarding_sha, max_gate=0)
    assert p_bypass["verdict"] == FAIL
    assert any(
        f["kind"] == "tamper" and f["rule"] == "protected_path_modified"
        for f in p_bypass["findings"]
    )

    _git(repo, "add", ".invaris/contract.toml")
    mod_commit = _git(repo, "commit", "-m", "tamper contract", check=False)
    assert mod_commit.returncode != 0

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


def test_head_worktree_cleanup_survives_git_remove_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_probe_repo(tmp_path, "cleanup_repo")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    real_git = head_baseline_mod._git_cmd
    prune_called = False

    def _flaky_git(repo_root: Path, *args: str, **kwargs: Any) -> Any:
        nonlocal prune_called
        if args[:2] == ("worktree", "remove"):
            raise subprocess.TimeoutExpired(cmd=["git", *args], timeout=1.0)
        if args[:2] == ("worktree", "prune"):
            prune_called = True
        return real_git(repo_root, *args, **kwargs)

    monkeypatch.setattr(head_baseline_mod, "_git_cmd", _flaky_git)

    tmp_parent: Path | None = None
    with _HeadWorktree(repo, base_sha, prefix="cleanup-test") as wt:
        assert wt.ensure() == ""
        tmp_parent = wt.tmp_parent
        assert tmp_parent is not None and tmp_parent.is_dir()

    assert tmp_parent is not None and not tmp_parent.exists()
    assert prune_called is True


def test_extra_pytest_flags_forwarded_and_target_plan_no_collapse(tmp_path: Path) -> None:
    flags = extract_probe_pytest_flags(
        ["pytest", "-q", "-o", "asyncio_mode=auto", "--maxfail=3", "tests/unit"]
    )
    assert flags == ["-o", "asyncio_mode=auto"]

    plan = build_pytest_target_plan(
        [f"tests/test_a.py::test_{i}" for i in range(9)],
        tmp_path,
        known_counts_by_file={"tests/test_a.py": 10},
        allow_whole_file_collapse=False,
        tag="no_collapse",
    )
    assert plan.argv_targets == ["tests/test_a.py"]
    assert plan.nodeids_file is not None
    assert plan.whole_files == []
    assert len(plan.subfile_nodeids) == 9


def test_conftest_and_helper_overlay_works_on_head_worktree(tmp_path: Path) -> None:
    repo = _make_probe_repo(tmp_path, "conftest_overlay_repo", probe_mode="strict")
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


def test_sqlite_coverage_impact_extraction_and_fail_closed_json_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import invaris.adapters.pytest_cov as pytest_cov_mod
    from invaris.coverage_sqlite import (
        extract_impact_mapping_from_sqlite as _extract_impact_mapping_from_sqlite,
    )

    # 1. Verify direct SQLite extraction works for both `arc` (branch) and `line_bits` tables.
    repo_root = tmp_path / "cov_repo"
    (repo_root / "src").mkdir(parents=True)
    arc_db = tmp_path / "arc.coverage"
    conn = sqlite3.connect(arc_db)
    conn.executescript(
        """
        CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT);
        CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT);
        CREATE TABLE arc (file_id INTEGER, context_id INTEGER, fromno INTEGER, tono INTEGER);
        INSERT INTO file VALUES (1, 'placeholder');
        INSERT INTO context VALUES (1, ''), (2, 'tests/test_a.py::test_one');
        INSERT INTO arc VALUES (1, 1, -1, 1), (1, 2, -1, 4), (1, 2, 4, 5), (1, 2, 5, -1);
        """,
    )
    conn.execute("UPDATE file SET path = ? WHERE id = 1", (str(repo_root / "src" / "a.py"),))
    conn.commit()
    conn.close()
    assert _extract_impact_mapping_from_sqlite(arc_db, repo_root) == {
        "tests/test_a.py::test_one": {"src/a.py": [4, 5]}
    }

    bits_db = tmp_path / "bits.coverage"
    conn2 = sqlite3.connect(bits_db)
    conn2.executescript(
        """
        CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT);
        CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT);
        CREATE TABLE line_bits (file_id INTEGER, context_id INTEGER, numbits BLOB);
        INSERT INTO file VALUES (1, 'placeholder');
        INSERT INTO context VALUES (1, 'tests/test_b.py::test_two');
        INSERT INTO line_bits VALUES (1, 1, X'0A');
        """
    )
    conn2.execute("UPDATE file SET path = ? WHERE id = 1", (str(repo_root / "src" / "b.py"),))
    conn2.commit()
    conn2.close()
    assert _extract_impact_mapping_from_sqlite(bits_db, repo_root) == {
        "tests/test_b.py::test_two": {"src/b.py": [1, 3]}
    }

    # 2. Verify `coverage json` timeout returns INCONCLUSIVE (never silent 0% diff_coverage FAIL).
    repo = _make_probe_repo(tmp_path, "cov_timeout_repo")
    real_run = pytest_cov_mod.run_command

    def _timeout_cov_json(cmd: Any, *args: Any, **kwargs: Any) -> CommandResult:
        cmd_list = list(cmd)
        if "coverage" in cmd_list and "json" in cmd_list:
            return CommandResult(cmd_list, None, "", "timed out", 500, timed_out=True)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(pytest_cov_mod, "run_command", _timeout_cov_json)
    p = verify_patch(repo, max_gate=1)
    assert p["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "timeout" for f in p["findings"])


def test_detect_test_globs_string_testpaths_and_no_redundant_version_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import invaris.adapters.ruff as ruff_mod
    import invaris.adapters.typecheck as tc_mod
    from invaris.contract import _detect_test_globs

    str_repo = tmp_path / "str_testpaths"
    str_repo.mkdir()
    (str_repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = "testing"\n', encoding="utf-8"
    )
    assert _detect_test_globs(str_repo) == ("testing/**/*.py",)

    repo = _make_probe_repo(tmp_path, "ver_cache_repo")
    adapter_ver_calls = 0
    real_ruff_ver = ruff_mod.get_tool_version
    real_tc_ver = tc_mod.get_tool_version

    def _spy_ruff_ver(*args: Any, **kwargs: Any) -> str:
        nonlocal adapter_ver_calls
        adapter_ver_calls += 1
        return real_ruff_ver(*args, **kwargs)

    def _spy_tc_ver(*args: Any, **kwargs: Any) -> str:
        nonlocal adapter_ver_calls
        adapter_ver_calls += 1
        return real_tc_ver(*args, **kwargs)

    monkeypatch.setattr(ruff_mod, "get_tool_version", _spy_ruff_ver)
    monkeypatch.setattr(tc_mod, "get_tool_version", _spy_tc_ver)

    p = verify_patch(repo, max_gate=0)
    assert p["verdict"] == PASS
    assert adapter_ver_calls == 0
