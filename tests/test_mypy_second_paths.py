from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from _helpers import git, init_git_repo
from invaris.adapters.typecheck import run_typecheck
from invaris.contract import init_repo, load_contract
from invaris.verdict import CHECK_PASS


def test_gate0_typechecks_a_repo_that_links_to_one_of_its_own_packages(tmp_path: Path) -> None:
    real_mypy = shutil.which("mypy")
    if real_mypy is None:
        pytest.skip("mypy is not installed")
    repo = init_git_repo(tmp_path, "linked_package")
    (repo / "pyproject.toml").write_text('[project]\nname = "app"\n', encoding="utf-8")
    (repo / "app").mkdir()
    (repo / "app" / "__init__.py").write_text("X: int = 1\n", encoding="utf-8")
    vendored = repo / "vendor" / "infogami" / "infogami"
    vendored.mkdir(parents=True)
    (vendored / "__init__.py").write_text("Y: int = 1\n", encoding="utf-8")
    # openlibrary links `infogami` to its vendored copy, so mypy finds the package twice.
    (repo / "infogami").symlink_to("vendor/infogami/infogami")
    git(repo, "add", ".")
    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "mypy").symlink_to(real_mypy)

    init_repo(repo, scaffold_tach=False)
    typecheck = load_contract(repo).tools.typecheck
    assert typecheck is not None and typecheck[0] == "mypy"

    outcome = run_typecheck(typecheck, repo, timeout_s=120)

    assert outcome.status == CHECK_PASS, (outcome.reason, outcome.findings)
