"""Structured typecheck adapter for Gate 0 supporting Pyright and mypy."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from invaris.adapters.base import (
    get_tool_version,
    inconclusive_outcome,
    run_command,
    to_rel_path,
)
from invaris.verdict import CHECK_FAIL, CHECK_PASS, CheckOutcome, Finding

_MYPY_TEXT_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+)(?::\d+)?:\s*(?P<sev>error|warning|note):\s*"
    r"(?P<msg>.+?)(?:\s+\[(?P<code>[^\]]+)\])?$"
)
_MYPY_CONFIG_ERR_RE = re.compile(
    r"(?:Unrecognized option|Not a boolean|Invalid value|Error constructing plugin|"
    r"Cannot read configuration file|Error reading file|missing section header)",
    re.IGNORECASE,
)


def parse_pyright_json(stdout: str, repo_root: Path) -> list[Finding] | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or "generalDiagnostics" not in data:
        return None
    findings: list[Finding] = []
    for diag in data.get("generalDiagnostics", []):
        if not isinstance(diag, dict):
            continue
        if str(diag.get("severity", "")).lower() != "error":
            continue
        rel = to_rel_path(str(diag.get("file", "")), repo_root)
        start = (diag.get("range") or {}).get("start") or {}
        # Pyright line indices are 0-based.
        line_no = int(start["line"]) + 1 if isinstance(start.get("line"), int) else None
        location = f"{rel}:{line_no}" if rel and line_no else rel
        rule = str(diag.get("rule") or "pyright")
        msg = str(diag.get("message") or rule).splitlines()[0]
        findings.append(
            Finding(
                gate=0,
                kind="typecheck",
                attribution="patch_introduced",
                location=location,
                rule=rule,
                summary=msg,
                file_path=rel,
                line_no=line_no,
            )
        )
    return findings


def parse_mypy_output(stdout: str, repo_root: Path) -> list[Finding] | None:
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return []
    findings: list[Finding] = []
    json_parsed_any = False
    text_parsed_any = False
    for ln in lines:
        if ln.lstrip().startswith("{"):
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict) or "file" not in obj:
                continue
            json_parsed_any = True
            if str(obj.get("severity", "")).lower() != "error":
                continue
            rel = to_rel_path(str(obj.get("file", "")), repo_root)
            row = obj.get("line")
            line_no = int(row) if isinstance(row, int) and row > 0 else None
            location = f"{rel}:{line_no}" if rel and line_no else rel
            rule = str(obj.get("code") or "mypy")
            msg = str(obj.get("message") or rule)
            findings.append(
                Finding(
                    gate=0,
                    kind="typecheck",
                    attribution="patch_introduced",
                    location=location,
                    rule=rule,
                    summary=msg,
                    file_path=rel,
                    line_no=line_no,
                )
            )
            continue
        m = _MYPY_TEXT_RE.match(ln)
        if m:
            text_parsed_any = True
            if m.group("sev") != "error":
                continue
            rel = to_rel_path(m.group("file").strip(), repo_root)
            line_no = int(m.group("line"))
            rule = m.group("code") or "mypy"
            findings.append(
                Finding(
                    gate=0,
                    kind="typecheck",
                    attribution="patch_introduced",
                    location=f"{rel}:{line_no}",
                    rule=rule,
                    summary=m.group("msg").strip(),
                    file_path=rel,
                    line_no=line_no,
                )
            )
    if not json_parsed_any and not text_parsed_any:
        return None
    return findings


def _is_mypy_cmd(cmd: Sequence[str]) -> bool:
    return bool(cmd) and "mypy" in Path(cmd[0]).name.lower()


def run_typecheck(
    cmd: Sequence[str],
    repo_root: Path,
    timeout_s: float,
    *,
    env: Mapping[str, str] | None = None,
) -> CheckOutcome:
    """Run configured typechecker (`pyright` or `mypy`) with fail-closed error classification."""
    check_id = "gate0.typecheck"
    ver = get_tool_version(cmd, repo_root, env=env)
    res = run_command(cmd, cwd=repo_root, timeout_s=timeout_s, env=env)

    if res.missing_binary:
        return inconclusive_outcome(check_id, 0, "tool_missing", res.error, res, tool_version=ver)
    if res.timed_out:
        return inconclusive_outcome(check_id, 0, "timeout", res.error, res, tool_version=ver)
    if res.error:
        return inconclusive_outcome(check_id, 0, "tool_error", res.error, res, tool_version=ver)

    is_mypy = _is_mypy_cmd(cmd)

    # mypy exits 0 even on broken pyproject.toml/mypy.ini, emitting config errors to stderr.
    if is_mypy and res.stderr and _MYPY_CONFIG_ERR_RE.search(res.stderr):
        return inconclusive_outcome(
            check_id,
            0,
            "config_error",
            f"mypy configuration error: {res.stderr.strip().splitlines()[0][:180]}",
            res,
            tool_version=ver,
        )

    if res.returncode == 0:
        return CheckOutcome(
            check_id=check_id,
            gate=0,
            status=CHECK_PASS,
            elapsed_ms=res.elapsed_ms,
            tool_elapsed_ms=res.elapsed_ms,
            tool_version=ver,
            reason="typecheck clean",
            raw_output=res.combined_output,
        )

    if res.returncode == 1:
        findings = (
            parse_mypy_output(res.stdout, repo_root)
            if is_mypy
            else parse_pyright_json(res.stdout, repo_root)
        )
        if findings is None and not is_mypy:
            # Fallback in case a custom wrapper emits mypy-style output
            findings = parse_mypy_output(res.stdout, repo_root)
        if findings:
            return CheckOutcome(
                check_id=check_id,
                gate=0,
                status=CHECK_FAIL,
                elapsed_ms=res.elapsed_ms,
                tool_elapsed_ms=res.elapsed_ms,
                tool_version=ver,
                reason=f"{len(findings)} type error(s)",
                findings=findings,
                raw_output=res.combined_output,
            )
        return inconclusive_outcome(
            check_id,
            0,
            "parse_error",
            f"typechecker exited 1 with no parseable errors: {res.stderr.strip()[:160]}",
            res,
            tool_version=ver,
        )

    return inconclusive_outcome(
        check_id,
        0,
        "config_error",
        f"typechecker exited {res.returncode}: {(res.stderr or res.stdout).strip()[:180]}",
        res,
        tool_version=ver,
    )
