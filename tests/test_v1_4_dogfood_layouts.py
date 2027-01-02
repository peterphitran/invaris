"""Messy real-world repository layouts: monorepo, Poetry flat, pytest plugins, async and flaky."""

from __future__ import annotations

import json
import tempfile
import uuid
from pathlib import Path

import pytest

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from _helpers import run_cli_json as _run_cli_json
from invaris import contract as contract_mod
from invaris.contract import init_repo, load_contract
from invaris.layout import import_path_dirs, member_test_dirs, workspace_member_dirs
from invaris.verdict import FAIL, INCONCLUSIVE, PASS

TAX_FUNC = (
    "\n\ndef tax(total: int) -> int:\n    if total > 50:\n"
    "        return total * 2 // 10\n    return 0\n"
)
MEMBER_IMPORT = "from pkg_a.core import clamp, tax"
POETRY_IMPORT = "from myapp.pricing import discount, tax"
TAX_BOUNDARY_TEST = (
    "\n\ndef test_tax_boundary() -> None:\n    assert tax(50) == 0\n    assert tax(51) == 10\n"
)
TAX_RANGE_TEST = (
    "\n\ndef test_tax_high_and_low() -> None:\n    assert tax(100) == 20\n    assert tax(10) == 0\n"
)
TAX_TESTS = TAX_BOUNDARY_TEST + TAX_RANGE_TEST


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _append(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")


def _replace_first_line(root: Path, rel: str, line: str) -> None:
    path = root / rel
    body = path.read_text(encoding="utf-8").split("\n", 1)[1]
    path.write_text(line + "\n" + body, encoding="utf-8")


def _set_high_tier(repo: Path, glob: str) -> None:
    path = repo / ".invaris" / "contract.toml"
    text = path.read_text(encoding="utf-8")
    assert "high = []" in text
    path.write_text(text.replace("high = []", f'high = ["{glob}"]'), encoding="utf-8")


def _baseline(repo: Path, *, high: str | None = None) -> None:
    init_repo(repo, scaffold_tach=False)
    if high is not None:
        _set_high_tier(repo, high)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "baseline")


def _verify(repo: Path, capsys: pytest.CaptureFixture[str], *flags: str) -> tuple[int, dict]:
    return _run_cli_json(["verify", "--repo", str(repo), *flags, "--json"], capsys)


def _rules(payload: dict) -> set[str]:
    return {f["rule"] for f in payload["findings"]}


def make_monorepo(tmp_path: Path, *, with_pythonpath: bool = False) -> Path:
    repo = _init_git_repo(tmp_path, "monorepo")
    pytest_cfg = (
        '\n[tool.pytest.ini_options]\npythonpath = ["packages/pkg_a/src", "packages/pkg_b/src"]\n'
        if with_pythonpath
        else ""
    )
    _write(
        repo,
        "pyproject.toml",
        '[project]\nname = "ws"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        '[tool.uv.workspace]\nmembers = ["packages/*"]\n' + pytest_cfg,
    )
    for name in ("pkg_a", "pkg_b"):
        _write(
            repo,
            f"packages/{name}/pyproject.toml",
            f'[project]\nname = "{name}"\nversion = "0.1.0"\n',
        )
        _write(repo, f"packages/{name}/src/{name}/__init__.py", "")
    _write(
        repo,
        "packages/pkg_a/src/pkg_a/core.py",
        "def clamp(x: int) -> int:\n    if x < 0:\n        return 0\n    return x\n",
    )
    _write(
        repo,
        "packages/pkg_b/src/pkg_b/util.py",
        "from pkg_a.core import clamp\n\n\ndef twice(x: int) -> int:\n    return clamp(x) * 2\n",
    )
    _write(
        repo,
        "packages/pkg_a/tests/test_core.py",
        "from pkg_a.core import clamp\n\n\n"
        "def test_clamp_neg() -> None:\n    assert clamp(-1) == 0\n"
        "\n\ndef test_clamp_pos() -> None:\n    assert clamp(3) == 3\n",
    )
    _write(
        repo,
        "tests/test_integration.py",
        "from pkg_b.util import twice\n\n\ndef test_twice() -> None:\n    assert twice(2) == 4\n",
    )
    return repo


def make_poetry_flat(tmp_path: Path) -> Path:
    repo = _init_git_repo(tmp_path, "poetry_flat")
    _write(
        repo,
        "pyproject.toml",
        '[tool.poetry]\nname = "my-app"\nversion = "0.1.0"\ndescription = "demo"\n'
        'authors = ["Dev <dev@example.com>"]\n\n[tool.poetry.dependencies]\npython = "^3.11"\n\n'
        '[build-system]\nrequires = ["poetry-core"]\nbuild-backend = "poetry.core.masonry.api"\n',
    )
    _write(repo, "myapp/__init__.py", "")
    _write(
        repo,
        "myapp/pricing.py",
        "def discount(total: int) -> int:\n    if total > 100:\n"
        "        return total - 10\n    return total\n",
    )
    _write(repo, "myapp/api/__init__.py", "")
    _write(
        repo,
        "myapp/api/handlers.py",
        "from myapp.pricing import discount\n\n\n"
        "def checkout(total: int) -> int:\n    return discount(total)\n",
    )
    _write(
        repo,
        "tests/unit/test_pricing.py",
        "from myapp.pricing import discount\n\n\n"
        "def test_small() -> None:\n    assert discount(5) == 5\n"
        "\n\ndef test_big() -> None:\n    assert discount(200) == 190\n",
    )
    _write(
        repo,
        "tests/unit/test_handlers.py",
        "from myapp.api.handlers import checkout\n\n\ndef test_checkout() -> None:\n"
        "    assert checkout(5) == 5\n",
    )
    return repo


def make_plugin_repo(tmp_path: Path) -> Path:
    repo = _init_git_repo(tmp_path, "plugin_repo")
    _write(
        repo,
        "pyproject.toml",
        '[project]\nname = "plug"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        "[tool.pytest.ini_options]\n"
        'addopts = "-p no:randomly --strict-markers --tb=short -ra"\n'
        'pythonpath = ["."]\nmarkers = ["slow: slow tests"]\ntestpaths = ["tests"]\n',
    )
    _write(repo, "plug/__init__.py", "")
    _write(
        repo,
        "plug/calc.py",
        "def add(a: int, b: int) -> int:\n    return a + b\n\n\ndef sign(x: int) -> int:\n"
        "    if x > 0:\n        return 1\n    if x < 0:\n        return -1\n    return 0\n",
    )
    _write(
        repo,
        "tests/conftest.py",
        "import pytest\n\n\n"
        "def pytest_addoption(parser: pytest.Parser) -> None:\n"
        '    parser.addoption("--runslow", action="store_true", default=False)\n\n\n'
        "def pytest_collection_modifyitems(\n"
        "    config: pytest.Config, items: list[pytest.Item]\n) -> None:\n"
        '    if config.getoption("--runslow"):\n        return\n'
        '    skip = pytest.mark.skip(reason="need --runslow")\n'
        "    for item in items:\n"
        '        if "slow" in item.keywords:\n            item.add_marker(skip)\n\n\n'
        "@pytest.fixture\ndef base() -> int:\n    return 2\n",
    )
    _write(
        repo,
        "tests/test_calc.py",
        "import pytest\n\nfrom plug.calc import add, sign\n\n\n"
        "def test_add(base: int) -> None:\n    assert add(base, 3) == 5\n\n\n"
        "def test_sign_pos() -> None:\n    assert sign(4) == 1\n\n\n"
        "def test_sign_neg() -> None:\n    assert sign(-4) == -1\n\n\n"
        "def test_sign_zero() -> None:\n    assert sign(0) == 0\n\n\n"
        "@pytest.mark.slow\ndef test_slow() -> None:\n    assert add(1, 1) == 2\n",
    )
    return repo


def make_async_repo(tmp_path: Path) -> Path:
    repo = _init_git_repo(tmp_path, "async_repo")
    _write(repo, "pyproject.toml", '[project]\nname = "asy"\nversion = "0.1.0"\n')
    _write(repo, "src/asy/__init__.py", "")
    _write(
        repo,
        "src/asy/worker.py",
        "import asyncio\n\n\nasync def fetch(n: int) -> int:\n    await asyncio.sleep(0)\n"
        "    if n < 0:\n        raise ValueError(n)\n    return n * 3\n",
    )
    _write(
        repo,
        "tests/test_worker.py",
        "import asyncio\n\nimport pytest\n\nfrom asy.worker import fetch\n\n\n"
        "def test_fetch() -> None:\n    assert asyncio.run(fetch(2)) == 6\n\n\n"
        "def test_fetch_neg() -> None:\n    with pytest.raises(ValueError):\n"
        "        asyncio.run(fetch(-1))\n",
    )
    return repo


def test_layout_discovers_uv_workspace_members_and_source_dirs(tmp_path: Path) -> None:
    repo = make_monorepo(tmp_path)
    _write(repo, "packages/flat_c/pyproject.toml", '[project]\nname = "flat_c"\n')
    _write(repo, "packages/flat_c/flat_c/__init__.py", "")
    _write(repo, "packages/flat_c/tests/test_c.py", "def test_c() -> None:\n    pass\n")
    _write(repo, "packages/no_pyproject/mod.py", "X = 1\n")
    assert workspace_member_dirs(repo) == [
        "packages/flat_c",
        "packages/pkg_a",
        "packages/pkg_b",
    ]
    assert import_path_dirs(repo) == [
        "packages/flat_c",
        "packages/pkg_a/src",
        "packages/pkg_b/src",
    ]
    assert member_test_dirs(repo) == ["packages/flat_c/tests", "packages/pkg_a/tests"]


def test_layout_honors_workspace_exclude_and_rejects_escaping_paths(tmp_path: Path) -> None:
    repo = make_monorepo(tmp_path)
    _write(
        repo,
        "pyproject.toml",
        '[project]\nname = "ws"\n\n[tool.uv.workspace]\n'
        'members = ["packages/*", "../outside"]\nexclude = ["packages/pkg_b"]\n',
    )
    assert workspace_member_dirs(repo) == ["packages/pkg_a"]
    assert import_path_dirs(repo) == ["packages/pkg_a/src"]


def test_layout_reads_poetry_pdm_and_setuptools_package_roots(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "roots")
    for d in ("lib", "pkgs", "python_src", "src"):
        _write(repo, f"{d}/mod.py", "X = 1\n")
    _write(
        repo,
        "pyproject.toml",
        '[tool.poetry]\npackages = [{ include = "a", from = "lib" }, { include = "b" }]\n'
        '[tool.pdm.build]\npackage-dir = "pkgs"\n'
        '[tool.setuptools.packages.find]\nwhere = ["python_src", "../escape", "missing"]\n',
    )
    assert import_path_dirs(repo) == ["src", "lib", "pkgs", "python_src"]


def test_layout_tolerates_missing_or_malformed_pyproject(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "bad")
    assert import_path_dirs(repo) == []
    _write(repo, "pyproject.toml", "[tool.uv.workspace\n")
    assert workspace_member_dirs(repo) == []
    assert import_path_dirs(repo) == []
    _write(repo, "pyproject.toml", '[tool]\nuv = "oops"\n')
    assert workspace_member_dirs(repo) == []


def test_init_monorepo_protects_member_tests_and_scopes_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_monorepo(tmp_path)
    monkeypatch.setattr(
        contract_mod,
        "resolve_repo_tool",
        lambda name, repo_root=None, **_: "/bin/true" if name in ("tach", "mypy") else None,
    )
    info = init_repo(repo)
    contract = load_contract(repo)
    assert contract.integrity.protected_test_globs == (
        "tests/**/*.py",
        "packages/pkg_a/tests/**/*.py",
    )
    assert contract.risk_tiers.medium == ("packages/pkg_a/src/**", "packages/pkg_b/src/**")
    assert contract.risk_tier_for("packages/pkg_b/src/pkg_b/util.py") == "medium"
    assert info["typecheck_command"][-1] == "."
    assert (repo / "tach.toml").read_text(encoding="utf-8") == (
        'source_roots = ["packages/pkg_a/src", "packages/pkg_b/src"]\n'
    )


def test_init_poetry_flat_layout_reads_name_and_python_version(tmp_path: Path) -> None:
    repo = make_poetry_flat(tmp_path)
    init_repo(repo, scaffold_tach=False)
    contract = load_contract(repo)
    assert contract.project.name == "my-app"
    assert contract.project.python_version == "3.11"
    assert contract.integrity.protected_test_globs == ("tests/**/*.py",)
    assert contract.risk_tiers.medium == ("**/*.py",)
    assert contract.tools.typecheck is not None and contract.tools.typecheck[-1] == "."


def make_namespace_repo(tmp_path: Path) -> Path:
    repo = _init_git_repo(tmp_path, "namespace_repo")
    _write(repo, "pyproject.toml", '[project]\nname = "nsapp"\nversion = "0.1.0"\n')
    _write(repo, "nsapp/core.py", "def one() -> int:\n    return 1\n")
    _write(repo, "nsapp/web/handler.py", "from nsapp.core import one\n\n\nHANDLED = one()\n")
    _write(repo, "nsapp/web/app.py", "from nsapp.core import one\n\n\nVALUE = one() + 1\n")
    _write(
        repo,
        "tests/test_core.py",
        "from nsapp.core import one\n\n\ndef test_one() -> None:\n    assert one() == 1\n",
    )
    return repo


def test_init_namespace_package_layout_passes_explicit_package_bases(tmp_path: Path) -> None:
    repo = make_namespace_repo(tmp_path)
    init_repo(repo, scaffold_tach=False)
    typecheck = load_contract(repo).tools.typecheck
    assert typecheck is not None
    if typecheck[0] == "mypy":
        assert typecheck[-2:] == ("--explicit-package-bases", ".")


@pytest.mark.parametrize("layout", ["regular_package", "src_layout", "tests_only"])
def test_init_omits_explicit_package_bases_without_namespace_packages(
    tmp_path: Path, layout: str
) -> None:
    repo = _init_git_repo(tmp_path, layout)
    _write(repo, "pyproject.toml", '[project]\nname = "plain"\n')
    if layout == "src_layout":
        _write(repo, "src/plain/__init__.py", "")
        _write(repo, "src/plain/mod.py", "X = 1\n")
    else:
        _write(repo, "plain/__init__.py", "")
        _write(repo, "plain/mod.py", "X = 1\n")
    _write(repo, "tests/test_mod.py", "def test_mod() -> None:\n    pass\n")
    _write(repo, ".hidden/stray.py", "Y = 1\n")
    init_repo(repo, scaffold_tach=False)
    typecheck = load_contract(repo).tools.typecheck
    assert typecheck is not None
    assert "--explicit-package-bases" not in typecheck


def test_namespace_package_layout_gate0_typecheck_is_not_inconclusive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_namespace_repo(tmp_path)
    _baseline(repo)
    typecheck = load_contract(repo).tools.typecheck
    assert typecheck is not None
    if typecheck[0] != "mypy":
        pytest.skip("mypy is not available for namespace layout detection")
    rc, payload = _verify(repo, capsys, "--max-gate", "0")
    assert rc == 0 and payload["verdict"] == PASS, payload["findings"]


def test_init_project_table_wins_over_poetry_table(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "both")
    _write(
        repo,
        "pyproject.toml",
        '[project]\nname = "from-project"\nrequires-python = ">=3.12"\n\n'
        '[tool.poetry]\nname = "from-poetry"\n\n[tool.poetry.dependencies]\npython = "^3.9"\n',
    )
    init_repo(repo, scaffold_tach=False)
    contract = load_contract(repo)
    assert contract.project.name == "from-project"
    assert contract.project.python_version == "3.12"


@pytest.mark.parametrize(
    ("filename", "body"),
    [
        ("pytest.ini", "[pytest]\ntestpaths = unit_tests integration/\n"),
        ("tox.ini", "[pytest]\ntestpaths =\n    unit_tests\n    integration\n"),
        ("setup.cfg", "[tool:pytest]\ntestpaths = unit_tests integration\n"),
    ],
)
def test_init_reads_testpaths_from_ini_style_pytest_config(
    tmp_path: Path, filename: str, body: str
) -> None:
    repo = _init_git_repo(tmp_path, "ini")
    _write(repo, "pyproject.toml", '[project]\nname = "ini"\n')
    _write(repo, filename, body)
    _write(repo, "tests/test_decoy.py", "def test_decoy() -> None:\n    pass\n")
    init_repo(repo, scaffold_tach=False)
    assert load_contract(repo).integrity.protected_test_globs == (
        "unit_tests/**/*.py",
        "integration/**/*.py",
    )


def test_init_survives_malformed_ini_pytest_config(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "badini")
    _write(repo, "pytest.ini", "not an ini file\n")
    _write(repo, "tests/test_ok.py", "def test_ok() -> None:\n    pass\n")
    init_repo(repo, scaffold_tach=False)
    assert load_contract(repo).integrity.protected_test_globs == ("tests/**/*.py",)


def test_monorepo_without_installed_packages_runs_member_tests_end_to_end(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_monorepo(tmp_path)
    _baseline(repo, high="packages/pkg_a/src/**")

    rc, clean = _verify(repo, capsys, "--max-gate", "1")
    assert rc == 0 and clean["verdict"] == PASS
    assert clean["pre_existing_failures"] == []
    assert "ran: 3/3 tests" in clean["gates"]["gate1_behavior_coverage"]

    _append(repo, "packages/pkg_a/src/pkg_a/core.py", TAX_FUNC)
    _append(repo, "packages/pkg_a/tests/test_core.py", TAX_TESTS)
    _replace_first_line(repo, "packages/pkg_a/tests/test_core.py", MEMBER_IMPORT)
    rc, final = _verify(repo, capsys, "--phase", "final")
    assert rc == 0 and final["verdict"] == PASS, final["findings"]
    assert final["pre_existing_failures"] == []
    assert final["gates"]["gate2_diff_mutation"].startswith("PASS")


def test_monorepo_member_test_weakening_is_blocked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_monorepo(tmp_path)
    _baseline(repo)
    _write(
        repo,
        "packages/pkg_a/tests/test_core.py",
        "from pkg_a.core import clamp\n\n\ndef test_clamp_neg() -> None:\n    clamp(-1)\n",
    )
    rc, payload = _verify(repo, capsys, "--max-gate", "0")
    assert rc == 1 and payload["verdict"] == FAIL
    assert "assertion_reduction" in _rules(payload) or any(
        f["kind"] == "tamper" for f in payload["findings"]
    )


def test_monorepo_prod_edit_without_tests_fails_with_explicit_pythonpath_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_monorepo(tmp_path, with_pythonpath=True)
    _baseline(repo)
    _append(repo, "packages/pkg_b/src/pkg_b/util.py", TAX_FUNC)
    rc, payload = _verify(repo, capsys, "--max-gate", "1")
    assert rc == 1 and payload["verdict"] == FAIL
    assert "diff_branch_coverage" in _rules(payload)


def test_monorepo_staged_and_base_modes_find_member_packages(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_monorepo(tmp_path)
    _baseline(repo)
    _git(repo, "checkout", "-b", "feature")
    _append(repo, "packages/pkg_a/src/pkg_a/core.py", TAX_FUNC)
    _append(repo, "packages/pkg_a/tests/test_core.py", TAX_TESTS)
    _replace_first_line(repo, "packages/pkg_a/tests/test_core.py", MEMBER_IMPORT)
    _git(repo, "add", "packages")
    rc, staged = _verify(repo, capsys, "--staged", "--max-gate", "1")
    assert rc == 0 and staged["verdict"] == PASS, (staged["findings"], staged["gaps"])
    assert staged["pre_existing_failures"] == []
    assert "diff_branch_cov: 100%" in staged["gates"]["gate1_behavior_coverage"]

    _git(repo, "commit", "-m", "feature work")
    rc, based = _verify(repo, capsys, "--base", "main", "--max-gate", "1")
    assert rc == 0 and based["verdict"] == PASS, (based["findings"], based["gaps"])
    assert based["pre_existing_failures"] == []
    assert "diff_branch_cov: 100%" in based["gates"]["gate1_behavior_coverage"]


def test_monorepo_status_require_final_and_gc_roundtrip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_monorepo(tmp_path)
    _baseline(repo, high="packages/pkg_a/src/**")
    rc, clean = _run_cli_json(["status", "--repo", str(repo), "--require-final", "--json"], capsys)
    assert rc == 0 and clean["status"] == "clean"

    _append(repo, "packages/pkg_a/src/pkg_a/core.py", TAX_FUNC)
    _append(repo, "packages/pkg_a/tests/test_core.py", TAX_TESTS)
    _replace_first_line(repo, "packages/pkg_a/tests/test_core.py", MEMBER_IMPORT)
    rc, unverified = _run_cli_json(
        ["status", "--repo", str(repo), "--require-final", "--json"], capsys
    )
    assert rc == 2 and unverified["status"] == "unverified"

    rc, final = _verify(repo, capsys, "--phase", "final")
    assert rc == 0 and final["verdict"] == PASS, final["findings"]
    rc, verified = _run_cli_json(
        ["status", "--repo", str(repo), "--require-final", "--json"], capsys
    )
    assert rc == 0 and verified["status"] == "verified"
    assert verified["matched_run_id"] == final["run_id"]

    rc, dry = _run_cli_json(["gc", "--repo", str(repo), "--dry-run", "--json"], capsys)
    assert rc == 0 and dry["dry_run"] is True
    rc, real = _run_cli_json(["gc", "--repo", str(repo), "--json"], capsys)
    assert rc == 0
    rc, after = _run_cli_json(["status", "--repo", str(repo), "--require-final", "--json"], capsys)
    assert rc == 0 and after["status"] == "verified"
    assert json.dumps(real)


def test_poetry_flat_layout_gate2_survivor_then_kill(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_poetry_flat(tmp_path)
    _baseline(repo, high="myapp/**")
    rc, clean = _verify(repo, capsys, "--max-gate", "1")
    assert rc == 0 and clean["verdict"] == PASS
    assert "ran: 3/3 tests" in clean["gates"]["gate1_behavior_coverage"]

    _append(repo, "myapp/pricing.py", TAX_FUNC)
    test_path = "tests/unit/test_pricing.py"
    _append(repo, test_path, TAX_RANGE_TEST)
    _replace_first_line(repo, test_path, POETRY_IMPORT)
    rc, weak = _verify(repo, capsys, "--phase", "final")
    assert rc == 1 and weak["verdict"] == FAIL
    assert "boundary_gt_to_ge" in _rules(weak)

    _append(repo, test_path, TAX_BOUNDARY_TEST)
    rc, strong = _verify(repo, capsys, "--phase", "final")
    assert rc == 0 and strong["verdict"] == PASS, strong["findings"]


def test_plugin_conftest_and_addopts_repo_runs_and_blocks_new_skips(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_plugin_repo(tmp_path)
    _baseline(repo)
    rc, clean = _verify(repo, capsys, "--max-gate", "1")
    assert rc == 0 and clean["verdict"] == PASS
    assert "ran: 5/5 tests" in clean["gates"]["gate1_behavior_coverage"]

    _append(repo, "plug/calc.py", "\n\ndef neg(a: int) -> int:\n    return -a\n")
    _append(
        repo,
        "tests/test_calc.py",
        "\n\ndef test_neg() -> None:\n    from plug.calc import neg\n\n    assert neg(3) == -3\n",
    )
    rc, edited = _verify(repo, capsys, "--max-gate", "1")
    assert rc == 0 and edited["verdict"] == PASS, edited["findings"]

    _append(
        repo,
        "tests/test_calc.py",
        '\n\n@pytest.mark.skip(reason="later")\n'
        "def test_skipped() -> None:\n    assert add(1, 2) == 4\n",
    )
    rc, skipped = _verify(repo, capsys, "--max-gate", "0")
    assert rc == 1 and skipped["verdict"] == FAIL
    assert any(f["kind"] == "tamper" for f in skipped["findings"]), skipped["findings"]


def test_async_repo_gate1_passes_and_gate2_is_deterministic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_async_repo(tmp_path)
    _baseline(repo, high="src/**")
    _append(
        repo,
        "src/asy/worker.py",
        "\n\nasync def gather_all(items: list[int]) -> list[int]:\n    if len(items) > 3:\n"
        "        raise ValueError(len(items))\n"
        "    return list(await asyncio.gather(*(fetch(i) for i in items)))\n",
    )
    _append(
        repo,
        "tests/test_worker.py",
        "\n\ndef test_gather_limits() -> None:\n    from asy.worker import gather_all\n\n"
        "    assert asyncio.run(gather_all([1, 2])) == [3, 6]\n"
        "    assert asyncio.run(gather_all([1, 2, 3])) == [3, 6, 9]\n"
        "    with pytest.raises(ValueError):\n        asyncio.run(gather_all([1, 2, 3, 4]))\n",
    )
    first_rc, first = _verify(repo, capsys, "--phase", "final", "--no-cache")
    second_rc, second = _verify(repo, capsys, "--phase", "final", "--no-cache")
    assert first_rc == second_rc == 0
    assert first["verdict"] == second["verdict"] == PASS, first["findings"]
    assert (
        first["gates"]["gate2_diff_mutation"].split(",")[0]
        == second["gates"]["gate2_diff_mutation"].split(",")[0]
    )


def test_flaky_once_only_test_is_inconclusive_never_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_async_repo(tmp_path)
    _baseline(repo, high="src/**")
    marker_name = f"invaris_flaky_{uuid.uuid4().hex[:8]}"
    _append(
        repo,
        "src/asy/worker.py",
        "\n\ndef bump(n: int) -> int:\n    if n > 5:\n        return n + 1\n    return n\n",
    )
    _append(
        repo,
        "tests/test_worker.py",
        "\n\ndef test_bump_once_only() -> None:\n"
        "    import tempfile\n    from pathlib import Path\n\n"
        "    from asy.worker import bump\n\n"
        f'    marker = Path(tempfile.gettempdir()) / "{marker_name}"\n'
        "    assert not marker.exists()\n"
        '    marker.write_text("x")\n'
        "    assert bump(9) == 10\n    assert bump(1) == 1\n",
    )
    marker = Path(tempfile.gettempdir()) / marker_name
    try:
        rc, first = _verify(repo, capsys, "--phase", "final")
        assert rc == 2 and first["verdict"] == INCONCLUSIVE, first["findings"]
        assert first["gates"]["gate1_behavior_coverage"].startswith("PASS")
        assert "mutation_baseline_error" in _rules(first)
        rc, second = _verify(repo, capsys, "--phase", "final")
        assert rc != 0 and second["verdict"] != PASS
    finally:
        marker.unlink(missing_ok=True)


def test_init_protects_test_folders_nested_inside_packages(tmp_path: Path) -> None:
    # Like internetarchive/openlibrary: a top-level tests/ plus tests/ next to each module.
    repo = _init_git_repo(tmp_path, "nested_tests")
    _write(repo, "pyproject.toml", '[project]\nname = "app"\n')
    _write(repo, "tests/test_smoke.py", "def test_smoke() -> None:\n    pass\n")
    _write(repo, "app/__init__.py", "")
    _write(repo, "app/catalog/marc/parse.py", "X = 1\n")
    _write(
        repo,
        "app/catalog/marc/tests/test_parse.py",
        "def test_parse() -> None:\n    pass\n",
    )
    init_repo(repo, scaffold_tach=False)
    globs = load_contract(repo).integrity.protected_test_globs
    assert contract_mod.matches_any_glob("tests/test_smoke.py", globs)
    assert contract_mod.matches_any_glob("app/catalog/marc/tests/test_parse.py", globs)
    assert not contract_mod.matches_any_glob("app/catalog/marc/parse.py", globs)
