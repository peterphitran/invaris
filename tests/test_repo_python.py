from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from invaris.contract import parse_contract, resolve_repo_python

CONTRACT = parse_contract(
    '[project]\nname = "demo"\nlanguages = ["python"]\n\n[tools]\ntest = ["pytest", "-q"]\n'
)


def _path_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python3 = bin_dir / "python3"
    python3.write_text("#!/bin/sh\n", encoding="utf-8")
    python3.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    return python3


def _without_test_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    real_find_spec = importlib.util.find_spec

    def find_spec(name: str, *args: object, **kwargs: object) -> object:
        if name in ("pytest", "coverage"):
            return None
        return real_find_spec(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(importlib.util, "find_spec", find_spec)


def test_the_project_python_on_path_is_used_when_invaris_python_lacks_test_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python3 = _path_python(tmp_path, monkeypatch)
    _without_test_tools(monkeypatch)

    assert resolve_repo_python(tmp_path, CONTRACT) == str(python3)


def test_invaris_python_is_kept_when_it_has_the_test_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _path_python(tmp_path, monkeypatch)

    assert resolve_repo_python(tmp_path, CONTRACT) == sys.executable


def test_a_project_venv_wins_over_the_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _path_python(tmp_path, monkeypatch)
    _without_test_tools(monkeypatch)
    venv_python = tmp_path / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("", encoding="utf-8")

    assert resolve_repo_python(tmp_path, CONTRACT) == str(venv_python)


def test_invaris_python_is_the_last_resort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    _without_test_tools(monkeypatch)

    assert resolve_repo_python(tmp_path, CONTRACT) == sys.executable
