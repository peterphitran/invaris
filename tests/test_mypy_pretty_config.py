from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from _helpers import init_git_repo
from invaris.adapters.typecheck import run_typecheck
from invaris.contract import init_repo, load_contract
from invaris.verdict import CHECK_FAIL

_LONG_MESSAGE_LINE = (
    "def total(values: list[int]) -> int:\n"
    "    return sum(str(value_with_a_rather_long_name) "
    "for value_with_a_rather_long_name in values)\n"
)


def test_gate0_reads_type_errors_when_the_project_turns_on_pretty_mypy_output(
    tmp_path: Path,
) -> None:
    real_mypy = shutil.which("mypy")
    if real_mypy is None:
        pytest.skip("mypy is not installed")
    repo = init_git_repo(tmp_path, "pretty_mypy")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "pkg"\n\n[tool.mypy]\npretty = true\nshow_error_context = true\n',
        encoding="utf-8",
    )
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "mod.py").write_text(_LONG_MESSAGE_LINE, encoding="utf-8")
    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "mypy").symlink_to(real_mypy)

    init_repo(repo, scaffold_tach=False)
    typecheck = load_contract(repo).tools.typecheck
    assert typecheck is not None and typecheck[0] == "mypy"

    outcome = run_typecheck(typecheck, repo, timeout_s=120)

    assert outcome.status == CHECK_FAIL, outcome.reason
    assert [(f.location, f.rule, f.summary) for f in outcome.findings] == [
        (
            "pkg/mod.py:2",
            "misc",
            'Generator has incompatible item type "str"; expected "bool"',
        )
    ]
