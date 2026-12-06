"""Render an `invaris verify --json` verdict as a GitHub job summary, annotations, and outputs."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

MAX_LISTED = 50


def _inconclusive(reason: str) -> dict[str, Any]:
    return {
        "verdict": "INCONCLUSIVE",
        "run_id": "",
        "base_sha": "",
        "stopped_at_gate": -1,
        "gates": {},
        "findings": [],
        "pre_existing_failures": [],
        "gaps": [reason],
    }


def load_verdict(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _inconclusive(f"invaris produced no parseable JSON verdict: {exc}")
    if not isinstance(data, dict):
        return _inconclusive("invaris JSON verdict is not an object")
    return data


def _escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")


def _split_location(location: str) -> tuple[str, int]:
    path, sep, line = location.rpartition(":")
    if sep and line.isdigit():
        return path, int(line)
    return location, 1


def render_annotations(verdict: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    for finding in list(verdict.get("findings") or [])[:MAX_LISTED]:
        location = str(finding.get("location") or "")
        title = _escape_property(f"invaris {finding.get('kind', '')}/{finding.get('rule', '')}")
        message = _escape_data(str(finding.get("summary") or ""))
        if location:
            file_path, line = _split_location(location)
            props = f"file={_escape_property(file_path)},line={line},title={title}"
        else:
            props = f"title={title}"
        lines.append(f"::error {props}::{message}")
    return lines


def render_markdown(verdict: Mapping[str, Any], *, base_ref: str, phase: str) -> str:
    name = str(verdict.get("verdict", "INCONCLUSIVE"))
    run_id = str(verdict.get("run_id") or "")
    base_sha = str(verdict.get("base_sha") or "")
    out = [
        f"## Invaris verdict: {name}",
        "",
        f"- Base ref: `{base_ref}`" + (f" (pinned to `{base_sha}`)" if base_sha else ""),
        f"- Phase: `{phase}`",
        f"- Stopped at gate: `{verdict.get('stopped_at_gate', '')}`",
    ]
    if run_id:
        out.append(f"- Run id: `{run_id}`")
    telemetry = verdict.get("telemetry")
    if isinstance(telemetry, dict) and "elapsed_ms" in telemetry:
        out.append(f"- Elapsed: {telemetry['elapsed_ms']} ms")
    gates = verdict.get("gates")
    if isinstance(gates, dict) and gates:
        out += ["", "### Gates", ""]
        out += [f"- `{gate}`: {summary}" for gate, summary in gates.items()]
    findings = list(verdict.get("findings") or [])
    if findings:
        out += ["", f"### Findings ({len(findings)})", ""]
        for finding in findings[:MAX_LISTED]:
            loc = f" `{finding['location']}`" if finding.get("location") else ""
            out.append(
                f"- `{finding.get('kind', '')}/{finding.get('rule', '')}`{loc}: "
                f"{finding.get('summary', '')}"
            )
            if finding.get("reproducer"):
                out.append(f"  - reproduce: `{finding['reproducer']}`")
        if len(findings) > MAX_LISTED:
            out.append(f"- ... {len(findings) - MAX_LISTED} more")
    pre_existing = list(verdict.get("pre_existing_failures") or [])
    if pre_existing:
        out += ["", f"### Pre-existing failures ({len(pre_existing)})", ""]
        out += [
            f"- `{pf.get('location', '')}`: {pf.get('summary', '')}"
            for pf in pre_existing[:MAX_LISTED]
        ]
    gaps = list(verdict.get("gaps") or [])
    if gaps:
        out += ["", "### Gaps", ""]
        out += [f"- {gap}" for gap in gaps[:MAX_LISTED]]
    next_step = verdict.get("next_step")
    if next_step:
        out += ["", f"**Next step:** {next_step}"]
    return "\n".join(out) + "\n"


def render_outputs(verdict: Mapping[str, Any], *, exit_code: int, verdict_path: str) -> str:
    pairs = {
        "verdict": str(verdict.get("verdict", "INCONCLUSIVE")),
        "stopped-at-gate": str(verdict.get("stopped_at_gate", "")),
        "run-id": str(verdict.get("run_id") or ""),
        "base-sha": str(verdict.get("base_sha") or ""),
        "finding-count": str(len(verdict.get("findings") or [])),
        "exit-code": str(exit_code),
        "verdict-json": verdict_path,
    }
    return "".join(f"{key}={value}\n" for key, value in pairs.items())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("verdict_json", type=Path)
    parser.add_argument("--exit-code", type=int, required=True)
    parser.add_argument("--base-ref", default="HEAD")
    parser.add_argument("--phase", default="final")
    parser.add_argument("--summary-file", type=Path)
    parser.add_argument("--output-file", type=Path)
    args = parser.parse_args(argv)

    verdict = load_verdict(args.verdict_json)
    markdown = render_markdown(verdict, base_ref=args.base_ref, phase=args.phase)
    if args.summary_file is not None:
        with args.summary_file.open("a", encoding="utf-8") as fh:
            fh.write(markdown)
    else:
        sys.stdout.write(markdown)
    if args.output_file is not None:
        with args.output_file.open("a", encoding="utf-8") as fh:
            fh.write(
                render_outputs(
                    verdict, exit_code=args.exit_code, verdict_path=str(args.verdict_json)
                )
            )
    for line in render_annotations(verdict):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
