from __future__ import annotations

from pathlib import Path

import pytest

from _helpers import git, init_git_repo
from invaris.contract import init_repo
from invaris.funnel import verify_patch

# Keys that tools expect to be tables, set to plain strings instead.
_PYPROJECTS = [
    '[project]\nname = "app"\n\n[tool]\npytest = "oops"\nhatch = "oops"\npoetry = "oops"\n',
    '[project]\nname = "app"\n\n[tool.pytest]\nini_options = "oops"\n',
    '[project]\nname = "app"\n\n[tool.hatch.build]\ntargets = "oops"\n',
    '[project]\nname = "app"\n\n[tool.setuptools]\npackage-dir = "oops"\n',
]


@pytest.mark.parametrize("pyproject", _PYPROJECTS)
def test_init_and_gate0_run_when_pyproject_has_plain_values_where_tables_go(
    tmp_path: Path, pyproject: str
) -> None:
    repo = init_git_repo(tmp_path, "app")
    git(repo, "config", "user.name", "Invaris Test")
    git(repo, "config", "user.email", "test@invaris.local")
    (repo / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    (repo / "app").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "core.py").write_text("X = 1\n", encoding="utf-8")

    init_repo(repo, scaffold_tach=False)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "app")
    (repo / "app" / "core.py").write_text("X = 2\n", encoding="utf-8")

    payload = verify_patch(repo, max_gate=0)

    assert "gate0_static_integrity" in payload["gates"], payload["findings"]
