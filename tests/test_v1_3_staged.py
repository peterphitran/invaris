"""v1.3.0 Phase 2 tests: `--staged` pre-commit mode and `return False -> return None` pruning."""

from __future__ import annotations

import os
import sys
import sysconfig
import venv
from pathlib import Path

import pytest

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from _helpers import run_cli_json as _run_cli_json
from _helpers import tree_hashes as _tree_hashes
from invaris.ast_mutator import generate_mutants
from invaris.cli import main as cli_main
from invaris.evidence_query import query_evidence
from invaris.funnel import verify_patch
from invaris.harness_sync import MANAGED_MARKER, render_git_hook, sync_harnesses
from invaris.mcp_server import handle_message
from invaris.snapshot import capture_snapshot, has_working_tree_conflicts
from invaris.staged_worktree import MaterializedIndexWorktree
from invaris.verdict import FAIL, INCONCLUSIVE, PASS


def _make_staged_repo(
    tmp_path: Path,
    *,
    name: str = "staged_demo",
    with_mypy: bool = True,
    high_risk: bool = False,
) -> Path:
    repo = _init_git_repo(tmp_path, name)
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / ".invaris").mkdir(parents=True)

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "staged-demo"\nversion = "0.1.0"\n'
        "[tool.ruff]\nline-length = 100\n"
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )
    (repo / ".invaris" / ".gitignore").write_text(
        "evidence.db\nevidence.db-*\nruns/\n",
        encoding="utf-8",
    )
    typecheck_line = (
        'typecheck = ["mypy", "--output=json", "--no-error-summary", "src"]\n' if with_mypy else ""
    )
    high_tier = '["src/pkg/**"]' if high_risk else "[]"
    (repo / ".invaris" / "contract.toml").write_text(
        '[project]\nname = "staged-demo"\necosystem = "python"\npython_version = "3.11"\n\n'
        "[budgets]\ngate0_timeout_s = 20\ngate1_timeout_s = 30\ngate2_timeout_s = 45\n"
        "max_mutants_per_run = 10\ncold_start_max_tests = 50\n\n"
        "[gate1]\nstrict_diff_coverage = true\nfail_on_pre_existing = false\n"
        "high_min_branch_coverage = 90\nmedium_min_branch_coverage = 80\n"
        'low_min_branch_coverage = 0\nnew_test_base_probe = "advisory"\n\n'
        "[gate2]\nmutate_medium = false\nstrict_medium_mutation = false\nmax_workers = 1\n\n"
        '[integrity]\nprotected_paths = [".invaris/**", "pyproject.toml"]\n'
        'protected_test_globs = ["tests/**/*.py"]\n'
        "forbid_new_skips = true\nforbid_assertion_reduction = true\n"
        'forbid_inline_suppressions = ["# noqa", "# type: ignore"]\n\n'
        "[tools]\n"
        'lint = ["ruff", "check", "--output-format=json"]\n'
        'format = ["ruff", "format", "--check"]\n'
        f"{typecheck_line}"
        'test = ["pytest", "-q"]\n'
        f'python = "{sys.executable}"\n\n'
        f'[risk_tiers]\nhigh = {high_tier}\nmedium = ["src/**"]\nlow = ["docs/**"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_calc.py").write_text(
        "from pkg.calc import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def _assert_no_temp_paths(payload: dict) -> None:
    for item in [*payload.get("findings", []), *payload.get("pre_existing_failures", [])]:
        for key in ("location", "summary", "reproducer"):
            val = str(item.get(key) or "")
            assert "invaris-staged-" not in val, f"temp worktree path leaked in {key}: {val}"
            assert "/tmp/" not in val and "/var/folders/" not in val, (
                f"absolute temp path leaked in {key}: {val}"
            )
        loc = str(item.get("location") or "")
        if loc:
            assert not loc.startswith("/"), f"location must be repo-relative POSIX: {loc}"


# ---------------------------------------------------------------------------
# 1. Staged clean edit + dirty unstaged broken edit in the SAME file
# ---------------------------------------------------------------------------


def test_staged_clean_edit_with_dirty_unstaged_breakage_in_same_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_staged_repo(tmp_path, with_mypy=True, high_risk=True)

    # Seed clean baseline
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Stage a clean edit (passes Gate 0, Gate 1, and Gate 2)
    staged_calc = (
        "def add(a: int, b: int) -> int:\n    if a < 0:\n        return 0\n    return a + b\n"
    )
    staged_test = (
        "from pkg.calc import add\n\n\n"
        "def test_add() -> None:\n"
        "    assert add(2, 3) == 5\n"
        "    assert add(0, 3) == 3\n"
        "    assert add(-1, 3) == 0\n"
    )
    (repo / "src" / "pkg" / "calc.py").write_text(staged_calc, encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(staged_test, encoding="utf-8")
    _git(repo, "add", "src/pkg/calc.py", "tests/test_calc.py")

    # Now write a dirty unstaged syntax/type/test-breaking edit into the SAME file
    dirty_calc = (
        "import os\n\n"
        "def add(a: int, b: int) -> int:\n"
        '    bad: int = "not an int"\n'
        "    return (a - b + bad\n"
    )
    (repo / "src" / "pkg" / "calc.py").write_text(dirty_calc, encoding="utf-8")
    before_hashes = _tree_hashes(repo)
    before_bytes = (repo / "src" / "pkg" / "calc.py").read_bytes()

    assert has_working_tree_conflicts(repo) is True

    # Snapshots must have distinct candidate hashes and working_sha256
    snap_staged = capture_snapshot(repo, staged=True)
    snap_work = capture_snapshot(repo, staged=False)
    assert snap_staged.candidate_hash != snap_work.candidate_hash
    staged_ch = {c.path: c for c in snap_staged.changes}["src/pkg/calc.py"]
    work_ch = {c.path: c for c in snap_work.changes}["src/pkg/calc.py"]
    assert staged_ch.working_sha256 != work_ch.working_sha256

    # Staged verification across Gates 0, 1, AND 2 must PASS via CLI
    rc_staged, res_staged = _run_cli_json(
        ["verify", "--repo", str(repo), "--staged", "--max-gate", "2", "--json"],
        capsys,
    )
    assert rc_staged == 0, res_staged
    assert res_staged["verdict"] == PASS
    assert res_staged["stopped_at_gate"] == 2
    assert "gate2_diff_mutation" in res_staged["gates"]
    assert res_staged["candidate_hash"] == snap_staged.candidate_hash

    # Dirty unstaged working tree must be byte-for-byte untouched
    assert (repo / "src" / "pkg" / "calc.py").read_bytes() == before_bytes
    assert _tree_hashes(repo) == before_hashes

    # Evidence DB and run artifacts must persist to REAL repo root
    run_dir = repo / ".invaris" / "runs" / res_staged["run_id"]
    assert (run_dir / "verdict.json").is_file()
    runs_q = query_evidence(repo, "list_runs", limit=5)
    assert any(r["run_id"] == res_staged["run_id"] for r in runs_q["runs"])

    # Working-tree verify must FAIL and must NOT cross-contaminate from staged PASS cache
    res_work = verify_patch(repo, max_gate=2, staged=False)
    assert res_work["verdict"] == FAIL
    assert res_work["stopped_at_gate"] == 0

    # Re-running staged verify after working-tree FAIL must STILL PASS (no reverse cache leak)
    res_staged_again = verify_patch(repo, max_gate=2, staged=True)
    assert res_staged_again["verdict"] == PASS
    assert (repo / "src" / "pkg" / "calc.py").read_bytes() == before_bytes


def _make_repo_venv_with_parent_site(repo: Path) -> Path:
    venv_dir = repo / ".venv"
    venv.EnvBuilder(symlinks=True, with_pip=False).create(venv_dir)
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site_packages = venv_dir / "lib" / py_ver / "site-packages"
    assert site_packages.is_dir()
    parent_sp = sysconfig.get_paths()["purelib"]
    (site_packages / "_dev_tools.pth").write_text(parent_sp + "\n", encoding="utf-8")
    return site_packages


def test_staged_editable_install_isolation_pth_and_pep660(tmp_path: Path) -> None:
    """Dirty editable `.pth` and PEP 660 finders must not leak into materialized `--staged` runs."""
    repo = _make_staged_repo(tmp_path, with_mypy=False, high_risk=True)
    # Remove explicit `python = ...` so `resolve_repo_python` picks `repo/.venv/bin/python`!
    contract_p = repo / ".invaris" / "contract.toml"
    contract_p.write_text(
        "\n".join(
            ln
            for ln in contract_p.read_text(encoding="utf-8").splitlines()
            if not ln.startswith("python = ")
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    _git(repo, "add", ".invaris/contract.toml", ".gitignore")
    _git(repo, "commit", "-m", "use repo venv")

    site_packages = _make_repo_venv_with_parent_site(repo)

    # Stage a clean behavior change + matching test
    (repo / "src" / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b + 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_calc.py").write_text(
        "from pkg.calc import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 6\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/pkg/calc.py", "tests/test_calc.py")

    # Dirty the working tree with a test-breaking implementation
    (repo / "src" / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return 9999\n",
        encoding="utf-8",
    )

    # (a) Legacy editable `.pth` pointing to dirty `repo/src`
    pth_file = site_packages / "_pkg_editable.pth"
    pth_file.write_text(str((repo / "src").resolve()) + "\n", encoding="utf-8")
    res_pth = verify_patch(repo, max_gate=2, staged=True, no_cache=True)
    assert res_pth["verdict"] == PASS, res_pth

    # (b) PEP 660 `sys.meta_path[0]` finder redirecting `pkg` to dirty `repo/src`
    pth_file.unlink()
    live_pkg = str((repo / "src" / "pkg").resolve())
    (site_packages / "_editable_impl_pkg.py").write_text(
        "import importlib.util, sys\n"
        "from pathlib import Path\n\n"
        "class _RedirectFinder:\n"
        f"    MAPPING = {{'pkg': {live_pkg!r}}}\n\n"
        "    @classmethod\n"
        "    def find_spec(cls, fullname, path=None, target=None):\n"
        "        if fullname == 'pkg':\n"
        "            p = Path(cls.MAPPING['pkg']) / '__init__.py'\n"
        "            return importlib.util.spec_from_file_location(\n"
        "                fullname, p, submodule_search_locations=[cls.MAPPING['pkg']]\n"
        "            )\n"
        "        if fullname == 'pkg.calc':\n"
        "            p = Path(cls.MAPPING['pkg']) / 'calc.py'\n"
        "            return importlib.util.spec_from_file_location(fullname, p)\n"
        "        return None\n\n"
        "def install() -> None:\n"
        "    sys.meta_path.insert(0, _RedirectFinder)\n",
        encoding="utf-8",
    )
    (site_packages / "_editable_pkg_pep660.pth").write_text(
        "import _editable_impl_pkg; _editable_impl_pkg.install()\n",
        encoding="utf-8",
    )
    res_pep = verify_patch(repo, max_gate=2, staged=True, no_cache=True)
    assert res_pep["verdict"] == PASS, res_pep

    # Working tree verification still FAILS against dirty `calc.py`
    res_work = verify_patch(repo, max_gate=1, staged=False, no_cache=True)
    assert res_work["verdict"] == FAIL


# ---------------------------------------------------------------------------
# 2. Staged broken edit + clean unstaged fix in working tree
# ---------------------------------------------------------------------------


def test_staged_broken_edit_with_clean_working_tree_fix_fails_and_normalizes_paths(
    tmp_path: Path,
) -> None:
    repo = _make_staged_repo(tmp_path, with_mypy=True)

    # Stage a lint + type + logic error in calc.py
    broken_staged = "import os\n\n\ndef add(a: int, b: int) -> int:\n    return a - b\n"
    (repo / "src" / "pkg" / "calc.py").write_text(broken_staged, encoding="utf-8")
    _git(repo, "add", "src/pkg/calc.py")

    # Fix it in the working tree WITHOUT staging
    clean_work = "def add(a: int, b: int) -> int:\n    return a + b\n"
    (repo / "src" / "pkg" / "calc.py").write_text(clean_work, encoding="utf-8")
    before_hashes = _tree_hashes(repo)

    # Gate 0 `--staged` must FAIL on the staged lint violation, with clean repo-relative paths
    res_g0 = verify_patch(repo, max_gate=0, staged=True)
    assert res_g0["verdict"] == FAIL
    assert any(f["location"].startswith("src/pkg/calc.py:") for f in res_g0["findings"])
    _assert_no_temp_paths(res_g0)

    # Gate 1 `--staged` with `--all-gates` must ALSO FAIL on the staged test failure
    res_g1 = verify_patch(repo, max_gate=1, staged=True, all_gates=True)
    assert res_g1["verdict"] == FAIL
    assert any(f["gate"] == 1 for f in res_g1["findings"])
    _assert_no_temp_paths(res_g1)

    # Working tree verification passes because the working tree has the fix
    res_work = verify_patch(repo, max_gate=1, staged=False)
    assert res_work["verdict"] == PASS
    assert _tree_hashes(repo) == before_hashes


# ---------------------------------------------------------------------------
# 3. Staged new file, deletion, rename, empty index, unborn HEAD, cleanup
# ---------------------------------------------------------------------------


def test_staged_new_file_deletion_and_rename_ignore_untracked_broken_py(tmp_path: Path) -> None:
    repo = _make_staged_repo(tmp_path, with_mypy=True)
    (repo / "src" / "pkg" / "obsolete.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "src" / "pkg" / "old_name.py").write_text(
        "def double(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/pkg/obsolete.py", "src/pkg/old_name.py")
    _git(repo, "commit", "-m", "add extra modules")

    # Stage: (1) new file + test, (2) deletion, (3) rename
    (repo / "src" / "pkg" / "fresh.py").write_text(
        "def triple(x: int) -> int:\n    return x * 3\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_fresh.py").write_text(
        "from pkg.fresh import triple\n"
        "from pkg.new_name import double\n\n\n"
        "def test_helpers() -> None:\n"
        "    assert triple(2) == 6\n"
        "    assert double(3) == 6\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/pkg/fresh.py", "tests/test_fresh.py")
    _git(repo, "rm", "src/pkg/obsolete.py")
    _git(repo, "mv", "src/pkg/old_name.py", "src/pkg/new_name.py")

    # Leave an untracked broken Python file in the working tree that would fail Gate 0
    (repo / "src" / "pkg" / "untracked_broken.py").write_text(
        "import unused_mod\ndef broken( -> :\n",
        encoding="utf-8",
    )

    snap = capture_snapshot(repo, staged=True)
    status_map = {c.path: c.status for c in snap.changes}
    assert status_map["src/pkg/fresh.py"] == "A"
    assert status_map["tests/test_fresh.py"] == "A"
    assert status_map["src/pkg/obsolete.py"] == "D"
    assert status_map["src/pkg/old_name.py"] == "D"
    assert status_map["src/pkg/new_name.py"] == "A"
    assert "src/pkg/untracked_broken.py" not in status_map

    res_staged = verify_patch(repo, max_gate=1, staged=True)
    assert res_staged["verdict"] == PASS, res_staged
    assert (repo / "src" / "pkg" / "untracked_broken.py").is_file()


def test_staged_empty_index_fast_path_and_dirty_working_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_staged_repo(tmp_path, with_mypy=False)

    # Clean working tree + empty index -> fast in-place path (no materialization)
    entered: list[Path] = []
    orig_enter = MaterializedIndexWorktree.__enter__

    def _spy_enter(self: MaterializedIndexWorktree) -> MaterializedIndexWorktree:
        entered.append(self.repo_root)
        return orig_enter(self)

    monkeypatch.setattr(MaterializedIndexWorktree, "__enter__", _spy_enter)
    res_clean = verify_patch(repo, max_gate=1, staged=True)
    assert res_clean["verdict"] == PASS
    assert entered == []

    # Dirty working tree + empty index -> materializes clean index and PASSes
    (repo / "src" / "pkg" / "calc.py").write_text("import os\nBROKEN SYNTAX (\n", encoding="utf-8")
    res_dirty = verify_patch(repo, max_gate=1, staged=True)
    assert res_dirty["verdict"] == PASS
    assert len(entered) == 1


def test_staged_unborn_head_initial_commit(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "unborn_demo")
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / ".invaris").mkdir(parents=True)

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "unborn-demo"\nversion = "0.1.0"\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )
    (repo / ".invaris" / ".gitignore").write_text(
        "evidence.db\nevidence.db-*\nruns/\n",
        encoding="utf-8",
    )
    (repo / ".invaris" / "contract.toml").write_text(
        '[project]\nname = "unborn-demo"\necosystem = "python"\npython_version = "3.11"\n\n'
        "[budgets]\ngate0_timeout_s = 20\ngate1_timeout_s = 30\ngate2_timeout_s = 45\n"
        "max_mutants_per_run = 10\ncold_start_max_tests = 50\n\n"
        "[gate1]\nstrict_diff_coverage = true\nfail_on_pre_existing = false\n"
        "high_min_branch_coverage = 90\nmedium_min_branch_coverage = 80\n"
        'low_min_branch_coverage = 0\nnew_test_base_probe = "advisory"\n\n'
        "[gate2]\nmutate_medium = false\nstrict_medium_mutation = false\nmax_workers = 1\n\n"
        '[integrity]\nprotected_paths = [".invaris/**", "pyproject.toml"]\n'
        'protected_test_globs = ["tests/**/*.py"]\n'
        "forbid_new_skips = true\nforbid_assertion_reduction = true\n"
        'forbid_inline_suppressions = ["# noqa", "# type: ignore"]\n\n'
        "[tools]\n"
        'lint = ["ruff", "check", "--output-format=json"]\n'
        'format = ["ruff", "format", "--check"]\n'
        'test = ["pytest", "-q"]\n'
        f'python = "{sys.executable}"\n\n'
        '[risk_tiers]\nhigh = ["src/app/**"]\nmedium = ["src/**"]\nlow = ["docs/**"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "core.py").write_text(
        "def inc(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_core.py").write_text(
        "from app.core import inc\n\n\ndef test_inc() -> None:\n    assert inc(1) == 2\n",
        encoding="utf-8",
    )
    # Stage initial commit files (NO `git commit` yet -> unborn HEAD!)
    _git(repo, "add", ".")

    # Also leave a dirty unstaged edit in working tree
    (repo / "src" / "app" / "core.py").write_text("import os\nBROKEN(\n", encoding="utf-8")

    snap = capture_snapshot(repo, staged=True)
    assert snap.base_sha == ""
    assert all(ch.status == "A" for ch in snap.changes)

    res = verify_patch(repo, max_gate=2, staged=True)
    assert res["verdict"] == PASS, res
    assert res["base_sha"] == ""
    assert (repo / ".invaris" / "runs" / res["run_id"] / "verdict.json").is_file()


def test_staged_temp_worktree_cleaned_up_on_failure_and_inconclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_staged_repo(tmp_path, with_mypy=False)
    created_dirs: list[Path] = []
    orig_enter = MaterializedIndexWorktree.__enter__

    def _track_enter(self: MaterializedIndexWorktree) -> MaterializedIndexWorktree:
        out = orig_enter(self)
        assert out.tmp_parent is not None
        created_dirs.append(out.tmp_parent)
        return out

    monkeypatch.setattr(MaterializedIndexWorktree, "__enter__", _track_enter)

    # Case 1: Gate 0 failure (staged lint error + dirty working tree)
    (repo / "src" / "pkg" / "calc.py").write_text(
        "import os\n\n\ndef add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/pkg/calc.py")
    (repo / "src" / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    res_fail = verify_patch(repo, max_gate=0, staged=True)
    assert res_fail["verdict"] == FAIL
    assert len(created_dirs) == 1
    assert not created_dirs[0].exists()

    # Case 2: GateInconclusive (missing Python interpreter in staged contract)
    contract_p = repo / ".invaris" / "contract.toml"
    bad_contract = contract_p.read_text(encoding="utf-8").replace(
        f'python = "{sys.executable}"',
        'python = "/nonexistent/invaris/python"',
    )
    (repo / "src" / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    contract_p.write_text(bad_contract, encoding="utf-8")
    _git(repo, "add", "src/pkg/calc.py", ".invaris/contract.toml")
    (repo / "src" / "pkg" / "calc.py").write_text("# dirty\n", encoding="utf-8")

    res_inc = verify_patch(repo, max_gate=1, staged=True, allow_protected_edits=True)
    assert res_inc["verdict"] == INCONCLUSIVE
    assert len(created_dirs) == 2
    assert not created_dirs[1].exists()


# ---------------------------------------------------------------------------
# 4. MCP `verify_patch` staged parameter & CLI `--help`
# ---------------------------------------------------------------------------


def test_mcp_verify_patch_staged_schema_and_execution(tmp_path: Path) -> None:
    tools_resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert tools_resp is not None
    tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
    vp_props = tools["verify_patch"]["inputSchema"]["properties"]
    assert "staged" in vp_props
    assert vp_props["staged"]["type"] == "boolean"
    assert vp_props["staged"]["default"] is False

    repo = _make_staged_repo(tmp_path, with_mypy=False)
    (repo / "src" / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b + 0\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/pkg/calc.py")
    (repo / "src" / "pkg" / "calc.py").write_text("import os\nBROKEN(\n", encoding="utf-8")

    call_resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "verify_patch",
                "arguments": {"repo_root": str(repo), "max_gate": 1, "staged": True},
            },
        }
    )
    assert call_resp is not None
    result = call_resp["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["verdict"] == PASS

    # Invalid type for staged rejected cleanly
    bad_resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "verify_patch",
                "arguments": {"repo_root": str(repo), "staged": "yes"},
            },
        }
    )
    assert bad_resp is not None
    assert bad_resp["result"]["isError"] is True


def test_cli_verify_help_lists_staged(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["verify", "--help"])
    assert exc_info.value.code == 0
    assert "--staged" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 5. `harness_sync` pre-commit hook uses `--staged`
# ---------------------------------------------------------------------------


def test_harness_sync_pre_commit_hook_uses_staged_and_allows_dirty_working_tree_commit(
    tmp_path: Path,
) -> None:
    hook_text = render_git_hook()
    assert MANAGED_MARKER in hook_text
    assert "invaris verify --staged --max-gate 0" in hook_text
    assert "-m invaris.cli verify --staged --max-gate 0" in hook_text

    repo = _make_staged_repo(tmp_path, with_mypy=False)
    sync_res = sync_harnesses(repo, targets=["git"])
    assert sync_res["targets"]["git"]["status"] == "written"
    assert sync_harnesses(repo, targets=["git"], check=True)["in_sync"] is True

    hook_path = repo / ".git" / "hooks" / "pre-commit"
    assert "--staged" in hook_path.read_text(encoding="utf-8")

    # Stage clean change + leave dirty unstaged lint error in SAME file -> real `git commit` passes!
    (repo / "src" / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b + 0\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/pkg/calc.py")
    dirty_text = "import os\n\n\ndef add(a: int, b: int) -> int:\n    return a + b\n"
    (repo / "src" / "pkg" / "calc.py").write_text(dirty_text, encoding="utf-8")

    commit_env = dict(os.environ)
    commit_env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{commit_env.get('PATH', '')}"
    ok_commit = _git(repo, "commit", "-m", "clean staged commit", check=False, env=commit_env)
    assert ok_commit.returncode == 0, (
        f"staged pre-commit hook blocked clean staged commit:\n"
        f"{ok_commit.stdout}\n{ok_commit.stderr}"
    )
    # Dirty unstaged edit must remain intact on disk
    assert (repo / "src" / "pkg" / "calc.py").read_text(encoding="utf-8") == dirty_text

    # Stage broken lint violation + fix working tree -> real `git commit` must be BLOCKED!
    _git(repo, "add", "src/pkg/calc.py")
    (repo / "src" / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    bad_commit = _git(repo, "commit", "-m", "broken staged commit", check=False, env=commit_env)
    assert bad_commit.returncode != 0, "staged pre-commit hook failed to block broken staged commit"


# ---------------------------------------------------------------------------
# 6. Gate 2 `return False -> return None` truthiness-equivalent mutant pruning
# ---------------------------------------------------------------------------


def test_ast_mutator_prunes_return_false_to_none_while_keeping_bool_and_other_returns() -> None:
    src = (
        "def check(x: int) -> object:\n"
        "    if x < 0:\n"
        "        return False\n"
        "    if x == 0:\n"
        "        return True\n"
        "    if x == 1:\n"
        "        return x\n"
        "    if x == 2:\n"
        "        return 1\n"
        "    if x == 3:\n"
        "        return 0\n"
        "    if x == 4:\n"
        '        return ""\n'
        "    return None\n"
    )
    all_lines = set(range(1, len(src.splitlines()) + 1))
    muts = generate_mutants(src, "src/pkg/check.py", all_lines)
    by_line: dict[int, list[str]] = {}
    for m in muts:
        by_line.setdefault(m.line_no, []).append(m.operator)

    # Line 3: `return False` gets `bool_false_to_true` (`return True`) and NO `return_none`
    assert "bool_false_to_true" in by_line[3]
    assert "return_none" not in by_line[3]
    line3_mut = [m for m in muts if m.line_no == 3 and m.operator == "bool_false_to_true"][0]
    assert "return True" in line3_mut.mutated_snippet

    # Line 5: `return True` keeps BOTH `bool_true_to_false` and `return_none`
    assert "bool_true_to_false" in by_line[5]
    assert "return_none" in by_line[5]

    # Lines 7, 9, 11, 13: `return x`, `return 1`, `return 0`, `return ""` all retain `return_none`
    assert "return_none" in by_line[7]
    assert "return_none" in by_line[9]
    assert "return_none" in by_line[11]
    assert "return_none" in by_line[13]

    # Line 14: `return None` emits no `return_none`
    assert "return_none" not in by_line.get(14, [])


def test_ast_mutator_multiline_return_false_keeps_return_none_if_false_not_targeted() -> None:
    src = "def f() -> bool:\n    return (\n        False\n    )\n"
    # Only line 2 (`return (`) is changed; line 3 (`False`) is outside changed_lines
    muts = generate_mutants(src, "src/pkg/m.py", {2})
    ops = [m.operator for m in muts]
    assert "bool_false_to_true" not in ops
    assert "return_none" in ops
