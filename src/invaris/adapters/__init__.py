"""Structured tool adapters for Invaris v1."""

from __future__ import annotations

from typing import Any

from invaris.adapters.base import CommandResult, get_tool_version, resolve_command, run_command
from invaris.adapters.ruff import run_ruff_format, run_ruff_lint
from invaris.adapters.tach import run_tach
from invaris.adapters.typecheck import run_typecheck

__all__ = [
    "CommandResult",
    "Gate1Result",
    "get_tool_version",
    "resolve_command",
    "run_command",
    "run_gate1",
    "run_ruff_format",
    "run_ruff_lint",
    "run_tach",
    "run_typecheck",
]


def __getattr__(name: str) -> Any:
    if name in ("Gate1Result", "run_gate1"):
        from invaris.adapters import pytest_cov

        return getattr(pytest_cov, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
