"""Structured Tach import-boundary adapter for Gate 0."""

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

_TACH_TEXT_RE = re.compile(r"\[FAIL\]\s+(?P<file>.+?):(?P<line>\d+):\s*(?P<msg>.+)")


def _ensure_json_flag(cmd: Sequence[str]) -> list[str]:
    argv = list(cmd)
    if not argv:
        return argv
    if Path(argv[0]).name.startswith("tach") and "--output" not in argv:
        argv.extend(["--output", "json"])
    return argv


def _format_tach_detail(details: dict) -> tuple[str, str]:
    code = details.get("Code")
    if isinstance(code, dict):
        if "UndeclaredDependency" in code:
            u = code["UndeclaredDependency"]
            usage = u.get("usage_module", "?")
            defn = u.get("definition_module", "?")
            dep = u.get("dependency", defn)
            return (
                "undeclared_dependency",
                f"Module '{usage}' cannot depend on '{defn}' (import '{dep}').",
            )
        if "DeprecatedDependency" in code:
            d = code["DeprecatedDependency"]
            dep, mod = d.get("dependency", "?"), d.get("usage_module", "?")
            return "deprecated_dependency", f"Deprecated dependency '{dep}' in '{mod}'."
        if "ForbiddenDependency" in code:
            f = code["ForbiddenDependency"]
            dep, mod = f.get("dependency", "?"), f.get("usage_module", "?")
            return "forbidden_dependency", f"Forbidden dependency '{dep}' in '{mod}'."
        if code:
            first_key = next(iter(code))
            return (
                first_key.lower(),
                f"Architecture boundary violation ({first_key}): {code[first_key]}",
            )
    return "boundary_violation", f"Architecture boundary violation: {details}"


def parse_tach_json(stdout: str, repo_root: Path) -> list[Finding] | None:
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
        if not isinstance(item, dict) or "Located" not in item:
            continue
        loc = item["Located"]
        if str(loc.get("severity", "Error")).lower() != "error":
            continue
        rel = to_rel_path(str(loc.get("file_path", "")), repo_root)
        row = loc.get("line_number")
        line_no = int(row) if isinstance(row, int) and row > 0 else None
        location = f"{rel}:{line_no}" if rel and line_no else rel
        rule, summary = _format_tach_detail(loc.get("details") or {})
        findings.append(
            Finding(
                gate=0,
                kind="architecture",
                attribution="patch_introduced",
                location=location,
                rule=rule,
                summary=summary,
                file_path=rel,
                line_no=line_no,
            )
        )
    return findings


def run_tach(
    cmd: Sequence[str],
    repo_root: Path,
    timeout_s: float,
    *,
    env: Mapping[str, str] | None = None,
) -> CheckOutcome:
    """Run Tach import-boundary verification; report unconfigured/broken config as INCONCLUSIVE."""
    check_id = "gate0.architecture"
    ver = get_tool_version(cmd, repo_root, env=env)
    argv = _ensure_json_flag(cmd)
    res = run_command(argv, cwd=repo_root, timeout_s=timeout_s, env=env)

    if res.missing_binary:
        return inconclusive_outcome(check_id, 0, "tool_missing", res.error, res, tool_version=ver)
    if res.timed_out:
        return inconclusive_outcome(check_id, 0, "timeout", res.error, res, tool_version=ver)
    if res.error:
        return inconclusive_outcome(check_id, 0, "tool_error", res.error, res, tool_version=ver)

    combined = res.combined_output
    if "Configuration file not found" in combined:
        return inconclusive_outcome(
            check_id,
            0,
            "unconfigured",
            "tach.toml not found; run `tach init` or `invaris init` to configure boundaries",
            res,
            tool_version=ver,
        )
    if "Failed to parse project config" in combined:
        return inconclusive_outcome(
            check_id,
            0,
            "config_error",
            f"invalid tach.toml: {combined.strip().splitlines()[0][:180]}",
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
            reason="architecture boundaries valid",
            raw_output=combined,
        )

    findings = parse_tach_json(res.stdout, repo_root)
    if findings is None:
        findings = []
        for ln in combined.splitlines():
            m = _TACH_TEXT_RE.search(ln)
            if m:
                rel = to_rel_path(m.group("file").strip(), repo_root)
                line_no = int(m.group("line"))
                findings.append(
                    Finding(
                        gate=0,
                        kind="architecture",
                        attribution="patch_introduced",
                        location=f"{rel}:{line_no}",
                        rule="boundary_violation",
                        summary=m.group("msg").strip(),
                        file_path=rel,
                        line_no=line_no,
                    )
                )

    if findings:
        return CheckOutcome(
            check_id=check_id,
            gate=0,
            status=CHECK_FAIL,
            elapsed_ms=res.elapsed_ms,
            tool_elapsed_ms=res.elapsed_ms,
            tool_version=ver,
            reason=f"{len(findings)} architecture boundary violation(s)",
            findings=findings,
            raw_output=combined,
        )

    return inconclusive_outcome(
        check_id,
        0,
        "tool_error",
        f"tach exited {res.returncode} without parseable violations: {combined.strip()[:180]}",
        res,
        tool_version=ver,
    )
