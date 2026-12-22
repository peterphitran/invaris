"""Parsers turning tsc, Biome, and ESLint output into structured Gate 0 findings."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Final

from invaris.languages.ts_tools import LintKind
from invaris.paths import to_repo_rel_posix
from invaris.verdict import Finding, FindingKind

_TSC_RE: Final = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\):\s*(?P<sev>error|warning)\s+"
    r"(?P<code>TS\d+):\s*(?P<msg>.*)$"
)
_TSC_GLOBAL_RE: Final = re.compile(r"^(?P<sev>error)\s+(?P<code>TS\d+):\s*(?P<msg>.*)$")
_BIOME_HEADER_RE: Final = re.compile(
    r"^(?P<file>[^\s:][^\n]*?):(?P<line>\d+):(?P<col>\d+)\s+(?P<rule>[A-Za-z][\w/.-]*)"
    r"(?:\s+.*)?$"
)
_BIOME_FORMAT_HEADER_RE: Final = re.compile(r"^(?P<file>[^\s:][^\n]*?)\s+format\s+\u2501")
_BIOME_DIFF_ROW_RE: Final = re.compile(
    r"^\s*(?P<first>\d+)(?:\s+(?P<second>\d+))?\s+\u2502\s(?P<sign>[-+])\s"
)
_GITHUB_RE: Final = re.compile(
    r"^::(?P<sev>error|warning)\s+(?P<props>[^:]*)::(?P<msg>.*)$",
)
_FORMAT_RULE_PREFIXES: Final = ("format", "organizeImports", "assist")


def _location(rel: str, line: int | None) -> str:
    return f"{rel}:{line}" if rel and line else rel


def _finding(kind: FindingKind, rel: str, line: int | None, rule: str, summary: str) -> Finding:
    return Finding(
        gate=0,
        kind=kind,
        attribution="patch_introduced",
        location=_location(rel, line),
        rule=rule,
        summary=summary[:240],
        file_path=rel,
        line_no=line,
    )


def parse_tsc_output(output: str, repo_root: Path) -> list[Finding]:
    findings: list[Finding] = []
    for raw in output.splitlines():
        match = _TSC_RE.match(raw.strip())
        if match is None or match.group("sev") != "error":
            continue
        rel = to_repo_rel_posix(match.group("file").strip(), repo_root)
        findings.append(
            _finding(
                "typecheck",
                rel,
                int(match.group("line")),
                match.group("code"),
                match.group("msg").strip(),
            )
        )
    return findings


def tsc_global_errors(output: str) -> list[str]:
    return [
        f"{m.group('code')}: {m.group('msg').strip()}"
        for raw in output.splitlines()
        if (m := _TSC_GLOBAL_RE.match(raw.strip()))
    ]


def _lint_kind(rule: str) -> FindingKind:
    return "format" if rule.startswith(_FORMAT_RULE_PREFIXES) else "lint"


def parse_eslint_json(output: str, repo_root: Path) -> list[Finding] | None:
    text = output.strip()
    start = text.find("[")
    if start < 0:
        return None
    try:
        data = json.loads(text[start:])
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    findings: list[Finding] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        rel = to_repo_rel_posix(str(entry.get("filePath", "")), repo_root)
        for message in entry.get("messages") or ():
            if not isinstance(message, dict) or message.get("severity") != 2:
                continue
            rule = str(message.get("ruleId") or "eslint")
            line = message.get("line")
            findings.append(
                _finding(
                    "lint",
                    rel,
                    line if isinstance(line, int) and line > 0 else None,
                    rule,
                    str(message.get("message") or rule).splitlines()[0],
                )
            )
    return findings


def _biome_format_line(lines: list[str]) -> int | None:
    """Biome format headers carry no line, so take the first changed row of its diff."""
    for row in lines:
        match = _BIOME_DIFF_ROW_RE.match(row)
        if match is not None:
            return int(match.group("first"))
    return None


def _biome_summary(lines: list[str], default: str) -> str:
    for follow in lines:
        stripped = follow.strip()
        if stripped and not set(stripped) <= set("\u2501\u2500-=\u2502|"):
            return stripped
    return default


def _biome_text_findings(output: str, repo_root: Path) -> list[Finding]:
    lines = output.splitlines()
    findings: list[Finding] = []
    for index, raw in enumerate(lines):
        match = _BIOME_HEADER_RE.match(raw.strip())
        if match is None:
            fmt = _BIOME_FORMAT_HEADER_RE.match(raw.strip())
            if fmt is not None:
                block = lines[index + 1 : index + 40]
                findings.append(
                    _finding(
                        "format",
                        to_repo_rel_posix(fmt.group("file").strip(), repo_root),
                        _biome_format_line(block),
                        "format",
                        _biome_summary(block[:5], "format"),
                    )
                )
            continue
        rule = match.group("rule")
        if "/" not in rule and not rule.startswith(_FORMAT_RULE_PREFIXES):
            continue
        summary = _biome_summary(lines[index + 1 : index + 6], rule)
        findings.append(
            _finding(
                _lint_kind(rule),
                to_repo_rel_posix(match.group("file").strip(), repo_root),
                int(match.group("line")),
                rule,
                summary,
            )
        )
    return findings


def _github_findings(output: str, repo_root: Path) -> list[Finding]:
    findings: list[Finding] = []
    for raw in output.splitlines():
        match = _GITHUB_RE.match(raw.strip())
        if match is None or match.group("sev") != "error":
            continue
        props = dict(part.split("=", 1) for part in match.group("props").split(",") if "=" in part)
        rel = to_repo_rel_posix(props.get("file", ""), repo_root)
        rule = props.get("title", "lint")
        line = int(props["line"]) if props.get("line", "").isdigit() else None
        findings.append(_finding(_lint_kind(rule), rel, line, rule, match.group("msg")))
    return findings


def parse_lint_output(kind: LintKind | None, output: str, repo_root: Path) -> list[Finding] | None:
    if kind in ("eslint", None):
        parsed = parse_eslint_json(output, repo_root)
        if parsed is not None:
            return parsed
    github = _github_findings(output, repo_root)
    if github:
        return github
    if kind in ("biome", None):
        text = _biome_text_findings(output, repo_root)
        if text:
            return text
    return None
