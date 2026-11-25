"""Structured Ruff adapters for Gate 0 (`ruff format --check` and `ruff check`)."""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path

from invaris.adapters.base import (
    get_tool_version,
    inconclusive_outcome,
    run_command,
    to_rel_path,
)
from invaris.verdict import CHECK_FAIL, CHECK_PASS, CheckOutcome, Finding

RUFF_CONFIG_FILES = frozenset({"pyproject.toml", "ruff.toml", ".ruff.toml"})
_RUFF_FORMAT_VALUE_FLAGS = frozenset(
    {
        "--config",
        "--line-length",
        "--target-version",
        "--exclude",
        "--stdin-filename",
        "--output-format",
        "--range",
        "--extension",
        "--cache-dir",
        "-e",
    }
)
_FMT_ARROW_RE = re.compile(r"-->\s+(.+?):(\d+):\d+")
_FMT_WOULD_RE = re.compile(r"Would reformat:\s+(.+)")


def _ensure_json_flag(cmd: Sequence[str]) -> list[str]:
    argv = list(cmd)
    if not argv:
        return argv
    if Path(argv[0]).name.startswith("ruff") and not any(
        a.startswith("--output-format") for a in argv
    ):
        argv.append("--output-format=json")
    return argv


def _is_ruff_format_cmd(cmd: Sequence[str]) -> bool:
    return len(cmd) >= 2 and Path(cmd[0]).name.startswith("ruff") and cmd[1] == "format"


def _build_format_argv(cmd: Sequence[str], target_files: Sequence[str] | None) -> list[str]:
    """Scope `ruff format --check` to `target_files`, or default to full-repo `.` when None."""
    if not _is_ruff_format_cmd(cmd):
        return _ensure_json_flag(cmd)

    base_flags: list[str] = [cmd[0], cmd[1]]
    existing_targets: list[str] = []
    i = 2
    while i < len(cmd):
        arg = cmd[i]
        if arg == "--":
            existing_targets.extend(cmd[i + 1 :])
            break
        if arg.startswith("-"):
            base_flags.append(arg)
            if "=" not in arg and arg in _RUFF_FORMAT_VALUE_FLAGS and i + 1 < len(cmd):
                i += 1
                base_flags.append(cmd[i])
        else:
            existing_targets.append(arg)
        i += 1

    base_flags = _ensure_json_flag(base_flags)
    if target_files is not None:
        return [*base_flags, *target_files]
    return [*base_flags, *(existing_targets if existing_targets else ["."])]


def _parse_ruff_json(
    stdout: str,
    repo_root: Path,
    *,
    kind: str,
    default_rule: str,
) -> list[Finding] | None:
    text = stdout.strip()
    if not text:
        return []
    try:
        items = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(items, list):
        return None
    findings: list[Finding] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rel = to_rel_path(str(item.get("filename", "")), repo_root)
        loc = item.get("location") or {}
        row = loc.get("row")
        line_no = int(row) if isinstance(row, int) and row > 0 else None
        location = f"{rel}:{line_no}" if rel and line_no else rel
        code = str(item.get("code") or default_rule)
        msg = str(item.get("message") or code)
        findings.append(
            Finding(
                gate=0,
                kind=kind,
                attribution="patch_introduced",
                location=location,
                rule=code,
                summary=msg,
                file_path=rel,
                line_no=line_no,
            )
        )
    return findings


def run_ruff_format(
    cmd: Sequence[str],
    repo_root: Path,
    timeout_s: float,
    *,
    env: Mapping[str, str] | None = None,
    target_files: Sequence[str] | None = None,
) -> CheckOutcome:
    check_id = "gate0.format"
    ver = get_tool_version(cmd, repo_root, env=env)
    if target_files is not None and len(target_files) == 0:
        return CheckOutcome(
            check_id=check_id,
            gate=0,
            status=CHECK_PASS,
            elapsed_ms=0,
            tool_elapsed_ms=0,
            tool_version=ver,
            reason="no changed Python files to format-check",
            raw_output="",
        )
    argv = _build_format_argv(cmd, target_files)
    res = run_command(argv, cwd=repo_root, timeout_s=timeout_s, env=env)

    if res.missing_binary:
        return inconclusive_outcome(check_id, 0, "tool_missing", res.error, res, tool_version=ver)
    if res.timed_out:
        return inconclusive_outcome(check_id, 0, "timeout", res.error, res, tool_version=ver)
    if res.error:
        return inconclusive_outcome(check_id, 0, "tool_error", res.error, res, tool_version=ver)

    if res.returncode == 0:
        return CheckOutcome(
            check_id=check_id,
            gate=0,
            status=CHECK_PASS,
            elapsed_ms=res.elapsed_ms,
            tool_elapsed_ms=res.elapsed_ms,
            tool_version=ver,
            reason="formatting clean",
            raw_output=res.combined_output,
        )

    if res.returncode == 1:
        findings = _parse_ruff_json(
            res.stdout, repo_root, kind="format", default_rule="unformatted"
        )
        if findings is None:
            # Fallback for plain text output (e.g. wrapper script without JSON support)
            findings = []
            seen: set[tuple[str, int | None]] = set()
            for m in _FMT_ARROW_RE.finditer(res.combined_output):
                rel = to_rel_path(m.group(1).strip(), repo_root)
                ln = int(m.group(2))
                if (rel, ln) not in seen:
                    seen.add((rel, ln))
                    findings.append(
                        Finding(
                            gate=0,
                            kind="format",
                            attribution="patch_introduced",
                            location=f"{rel}:{ln}",
                            rule="unformatted",
                            summary="File would be reformatted",
                            file_path=rel,
                            line_no=ln,
                        )
                    )
            if not findings:
                for m in _FMT_WOULD_RE.finditer(res.combined_output):
                    rel = to_rel_path(m.group(1).strip(), repo_root)
                    findings.append(
                        Finding(
                            gate=0,
                            kind="format",
                            attribution="patch_introduced",
                            location=f"{rel}:1",
                            rule="unformatted",
                            summary="File would be reformatted",
                            file_path=rel,
                            line_no=1,
                        )
                    )
        if findings:
            for f in findings:
                scoped = (
                    [f.file_path]
                    if f.file_path
                    else (list(target_files) if target_files else ["."])
                )
                quoted = " ".join(shlex.quote(p) for p in scoped)
                f.summary = f"File would be reformatted; run `ruff format {quoted}`"
                f.minimal_cmd = f"ruff format --check {quoted}"
            return CheckOutcome(
                check_id=check_id,
                gate=0,
                status=CHECK_FAIL,
                elapsed_ms=res.elapsed_ms,
                tool_elapsed_ms=res.elapsed_ms,
                tool_version=ver,
                reason=f"{len(findings)} formatting violation(s)",
                findings=findings,
                raw_output=res.combined_output,
            )
        return inconclusive_outcome(
            check_id,
            0,
            "parse_error",
            f"formatter exited 1 with no parseable findings: {res.stderr.strip()[:160]}",
            res,
            tool_version=ver,
        )

    return inconclusive_outcome(
        check_id,
        0,
        "config_error",
        f"ruff format exited {res.returncode}: {res.stderr.strip()[:180]}",
        res,
        tool_version=ver,
    )


def run_ruff_lint(
    cmd: Sequence[str],
    repo_root: Path,
    timeout_s: float,
    *,
    env: Mapping[str, str] | None = None,
) -> CheckOutcome:
    check_id = "gate0.lint"
    ver = get_tool_version(cmd, repo_root, env=env)
    argv = _ensure_json_flag(cmd)
    res = run_command(argv, cwd=repo_root, timeout_s=timeout_s, env=env)

    if res.missing_binary:
        return inconclusive_outcome(check_id, 0, "tool_missing", res.error, res, tool_version=ver)
    if res.timed_out:
        return inconclusive_outcome(check_id, 0, "timeout", res.error, res, tool_version=ver)
    if res.error:
        return inconclusive_outcome(check_id, 0, "tool_error", res.error, res, tool_version=ver)

    if res.returncode == 0:
        return CheckOutcome(
            check_id=check_id,
            gate=0,
            status=CHECK_PASS,
            elapsed_ms=res.elapsed_ms,
            tool_elapsed_ms=res.elapsed_ms,
            tool_version=ver,
            reason="lint clean",
            raw_output=res.combined_output,
        )

    if res.returncode == 1:
        findings = _parse_ruff_json(res.stdout, repo_root, kind="lint", default_rule="ruff")
        if findings is None or not findings:
            return inconclusive_outcome(
                check_id,
                0,
                "parse_error",
                f"ruff check exited 1 with unparseable output: {res.stderr.strip()[:160]}",
                res,
                tool_version=ver,
            )
        return CheckOutcome(
            check_id=check_id,
            gate=0,
            status=CHECK_FAIL,
            elapsed_ms=res.elapsed_ms,
            tool_elapsed_ms=res.elapsed_ms,
            tool_version=ver,
            reason=f"{len(findings)} lint violation(s)",
            findings=findings,
            raw_output=res.combined_output,
        )

    return inconclusive_outcome(
        check_id,
        0,
        "config_error",
        f"ruff check exited {res.returncode}: {res.stderr.strip()[:180]}",
        res,
        tool_version=ver,
    )
