"""Shared subprocess execution, binary resolution, and structured error helpers for adapters."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from invaris.contract import resolve_repo_tool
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
    repo_root: Path | None = None,
) -> list[str]:
    """Resolve `cmd[0]` via `<repo>/.venv/bin`, `<repo>/venv/bin`, PATH, or current Python env."""
    argv = list(cmd)
    if not argv:
        return argv
    exe = argv[0]
    if os.path.sep in exe or (os.path.altsep and os.path.altsep in exe):
        return argv
    found = resolve_repo_tool(exe, repo_root=repo_root, env=env)
    if found is not None:
        argv[0] = found
    return argv


def _terminate_process_group(proc: subprocess.Popen[str], *, use_pg: bool) -> None:
    if use_pg and hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def run_command(
    cmd: Sequence[str],
    cwd: Path,
    timeout_s: float,
    *,
    env: Mapping[str, str] | None = None,
) -> CommandResult:
    """Execute one verification tool safely, distinguishing exit code, timeout, and missing bin."""
    resolved = resolve_command(cmd, env=env, repo_root=cwd)
    t0 = time.monotonic()
    use_pg = os.name == "posix"
    try:
        proc = subprocess.Popen(
            resolved,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            stdin=subprocess.DEVNULL,
            env=dict(env) if env is not None else None,
            start_new_session=use_pg,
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
    except OSError as exc:
        return CommandResult(
            command=resolved,
            returncode=None,
            stdout="",
            stderr="",
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            error=f"os error: {exc}",
        )

    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
        return CommandResult(
            command=resolved,
            returncode=proc.returncode,
            stdout=stdout or "",
            stderr=stderr or "",
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc, use_pg=use_pg)
        try:
            stdout, stderr = proc.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            _terminate_process_group(proc, use_pg=use_pg)
            stdout, stderr = "", ""
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        return CommandResult(
            command=resolved,
            returncode=None,
            stdout=stdout or "",
            stderr=stderr or "",
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            timed_out=True,
            error=f"command timed out after {timeout_s}s",
        )
    except BaseException:
        _terminate_process_group(proc, use_pg=use_pg)
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
        raise


def get_tool_version(
    cmd: Sequence[str],
    cwd: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Query `<binary> --version` once per resolved executable path for cache keying."""
    resolved = resolve_command(cmd, env=env, repo_root=cwd)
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


def check_command_error(
    res: CommandResult,
    check_id: str,
    gate: int,
    *,
    tool_version: str = "",
) -> CheckOutcome | None:
    """Return an INCONCLUSIVE CheckOutcome if `res` failed to launch or timed out, else None."""
    if res.missing_binary:
        rule = "tool_missing"
    elif res.timed_out:
        rule = "timeout"
    elif res.error:
        rule = "tool_error"
    else:
        return None
    return inconclusive_outcome(check_id, gate, rule, res.error, res, tool_version=tool_version)
