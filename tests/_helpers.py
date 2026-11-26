"""Shared Git, CLI, and tree-snapshot helpers for the v1 test suite."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from invaris.cli import main as cli_main


def git(
    repo: Path,
    *args: str,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=check,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env=env,
    )


def init_git_repo(tmp_path: Path, name: str = "demo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    return repo


def run_cli_json(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    rc = cli_main(argv)
    return rc, json.loads(capsys.readouterr().out)


def tree_hashes(repo: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(repo.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(repo).as_posix()
        if rel.startswith((".git/", ".invaris/", ".mypy_cache/", ".ruff_cache/", ".pytest_cache/")):
            continue
        if "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo"):
            continue
        out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out
