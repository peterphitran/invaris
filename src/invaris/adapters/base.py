"""Shared subprocess execution, binary resolution, and structured error helpers for adapters."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from invaris.verdict import CHECK_INCONCLUSIVE, CheckOutcome, Finding

_VERSION_CACHE: dict[str, str] = {}


@dataclass
class CommandResult:
    command: list[str]
    returncode: int | None
    stdout: str
    stderr: str
    elapsed_ms: int
    timed_out: bool = False
    missing_binary: bool = False
    error: str = ""

    @property
    def combined_output(self) -> str:
        if self.stdout and self.stderr:
            return f"{self.stdout}\n--- stderr ---\n{self.stderr}"
        return self.stdout or self.stderr


def resolve_command(
    cmd: Sequence[str],
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Resolve `cmd[0]` via PATH (or current Python env bin dir when PATH is not overridden)."""
    argv = list(cmd)
    if not argv:
        return argv
    exe = argv[0]
    if os.path.sep in exe or (os.path.altsep and os.path.altsep in exe):
        return argv
    search_path = env.get("PATH") if env is not None and "PATH" in env else os.environ.get("PATH")
    found = shutil.which(exe, path=search_path)
    if found:
        argv[0] = found
        return argv
    if env is None or "PATH" not in env:
        venv_candidate = Path(sys.executable).parent / exe
        if venv_candidate.is_file() and os.access(venv_candidate, os.X_OK):
            argv[0] = str(venv_candidate)
            return argv
    return argv


def run_command(
    cmd: Sequence[str],
    cwd: Path,
    timeout_s: float,
    *,
    env: Mapping[str, str] | None = None,
) -> CommandResult:
    """Execute one verification tool safely, distinguishing exit code, timeout, and missing bin."""
    resolved = resolve_command(cmd, env=env)
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            resolved,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            stdin=subprocess.DEVNULL,
            env=dict(env) if env is not None else None,
        )
        return CommandResult(
            command=resolved,
            returncode=proc.returncode,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
    except FileNotFoundError:
        return CommandResult(
            command=resolved,
            returncode=None,
            stdout="",
            stderr="",
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            missing_binary=True,
            error=f"binary not found: {cmd[0]}",
        )
    except subprocess.TimeoutExpired as exc:
        out = (
            exc.stdout.decode("utf-8", "replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        err = (
            exc.stderr.decode("utf-8", "replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        return CommandResult(
            command=resolved,
            returncode=None,
            stdout=out,
            stderr=err,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            timed_out=True,
            error=f"command timed out after {timeout_s}s",
        )
    except OSError as exc:
        return CommandResult(
            command=resolved,
            returncode=None,
            stdout="",
            stderr="",
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            error=f"os error: {exc}",
        )


def get_tool_version(
    cmd: Sequence[str],
    cwd: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Query `<binary> --version` once per resolved executable path for cache keying."""
    resolved = resolve_command(cmd, env=env)
    if not resolved:
        return "unknown"
    key = resolved[0]
    if key in _VERSION_CACHE:
        return _VERSION_CACHE[key]
    res = run_command([resolved[0], "--version"], cwd=cwd, timeout_s=3.0, env=env)
    if res.missing_binary or res.timed_out or res.returncode != 0:
        return "unknown"
    first = (res.stdout or res.stderr).strip().splitlines()
    ver = first[0].strip()[:80] if first else "unknown"
    _VERSION_CACHE[key] = ver
    return ver


def to_rel_path(path_str: str, repo_root: Path) -> str:
    """Convert absolute or relative tool-reported file paths into repo-relative POSIX paths."""
    if not path_str:
        return ""
    p = Path(path_str)
    root = repo_root.resolve()
    try:
        resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
        return resolved.relative_to(root).as_posix()
    except ValueError:
        return path_str.replace("\\", "/")


def inconclusive_outcome(
    check_id: str,
    gate: int,
    rule: str,
    summary: str,
    res: CommandResult,
    *,
    tool_version: str = "",
) -> CheckOutcome:
    """Build a fail-closed INCONCLUSIVE CheckOutcome for infra, timeout, or config errors."""
    finding = Finding(
        gate=gate,
        kind="tool_error",
        attribution="environment",
        location="",
        rule=rule,
        summary=summary[:240],
    )
    return CheckOutcome(
        check_id=check_id,
        gate=gate,
        status=CHECK_INCONCLUSIVE,
        decisive=True,
        elapsed_ms=res.elapsed_ms,
        tool_elapsed_ms=res.elapsed_ms,
        tool_version=tool_version,
        reason=summary[:160],
        findings=[finding],
        raw_output=res.combined_output or summary,
    )
