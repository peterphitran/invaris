from __future__ import annotations

import os
from pathlib import Path

from _helpers import init_git_repo
from invaris.adapters.typecheck import run_typecheck
from invaris.contract import init_repo, load_contract
from invaris.verdict import CHECK_FAIL

# Behaves like mypy before 1.11, which has no --output flag.
_OLD_MYPY = """#!/bin/sh
for arg in "$@"; do
  case "$arg" in
    --output*)
      echo "usage: mypy [-h] [-v] [-V] [more options; see below]" >&2
      echo "mypy: error: unrecognized arguments: $arg" >&2
      exit 2
      ;;
  esac
done
echo "pkg/mod.py:3: error: Incompatible types in assignment [assignment]"
exit 1
"""


def test_gate0_reads_type_errors_from_a_mypy_without_json_output(tmp_path: Path) -> None:
    repo = init_git_repo(tmp_path, "old_mypy")
    (repo / "pyproject.toml").write_text('[project]\nname = "pkg"\n', encoding="utf-8")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "mod.py").write_text("X: int = 1\n\nX = 'a'\n", encoding="utf-8")
    mypy = repo / ".venv" / "bin" / "mypy"
    mypy.parent.mkdir(parents=True)
    mypy.write_text(_OLD_MYPY, encoding="utf-8")
    os.chmod(mypy, 0o755)

    init_repo(repo, scaffold_tach=False)
    typecheck = load_contract(repo).tools.typecheck
    assert typecheck is not None and typecheck[0] == "mypy"

    outcome = run_typecheck(typecheck, repo, timeout_s=30, tool_version="mypy 1.10.0")

    assert outcome.status == CHECK_FAIL, outcome.reason
    assert [(f.location, f.rule) for f in outcome.findings] == [("pkg/mod.py:3", "assignment")]
