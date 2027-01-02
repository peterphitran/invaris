from __future__ import annotations

from pathlib import Path

import pytest

from _helpers import git, init_git_repo, run_cli_json
from invaris.contract import init_repo


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo_with_vendored_submodule(tmp_path: Path) -> Path:
    # Like internetarchive/openlibrary: `infogami -> vendor/infogami/infogami`, a submodule
    # with its own conftest, so a bare `pytest` collects that conftest twice and stops.
    lib = init_git_repo(tmp_path, "lib")
    _write(lib, "lib/__init__.py", "")
    _write(lib, "lib/conftest.py", "")
    _write(lib, "lib/tests/test_lib.py", "def test_lib() -> None:\n    assert True\n")
    git(lib, "add", ".")
    git(lib, "commit", "-m", "lib")

    repo = init_git_repo(tmp_path, "app")
    git(repo, "config", "user.name", "Invaris Test")
    git(repo, "config", "user.email", "test@invaris.local")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(lib), "vendor/lib")
    (repo / "lib").symlink_to("vendor/lib/lib")
    _write(
        repo,
        "pyproject.toml",
        '[project]\nname = "app"\nversion = "0.1.0"\n\n[tool.mypy]\nexclude = "(vendor|lib)/"\n',
    )
    _write(repo, "app/__init__.py", "")
    _write(repo, "app/core.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
    _write(
        repo,
        "tests/test_core.py",
        "from app.core import add\n\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n",
    )
    init_repo(repo, scaffold_tach=False)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "app")
    return repo


def test_gate1_collects_the_project_tests_when_a_submodule_is_reachable_twice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_vendored_submodule(tmp_path)
    _write(repo, "app/core.py", "def add(a: int, b: int) -> int:\n    return b + a\n")

    _, payload = run_cli_json(["verify", "--repo", str(repo), "--max-gate", "1", "--json"], capsys)

    assert [f["summary"] for f in payload["findings"] if f["kind"] == "collection_error"] == []
    assert payload["gates"]["gate1_behavior_coverage"].startswith("PASS"), payload["findings"]
