"""Shared toolchain probing and fail-closed outcome builders for language adapters."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from invaris.adapters.base import get_tool_version
from invaris.contract import resolve_repo_tool
from invaris.languages.protocol import ToolchainProbe
from invaris.verdict import CHECK_INCONCLUSIVE, CheckOutcome, Finding


def probe_executable(
    tool: str,
    repo_root: Path,
    env: Mapping[str, str] | None = None,
) -> ToolchainProbe:
    if resolve_repo_tool(tool, repo_root, env=env) is None:
        return ToolchainProbe(
            ok=False,
            tool=tool,
            missing_reason=f"`{tool}` was not found on PATH or in repo-local tool directories",
        )
    return ToolchainProbe(ok=True, tool=tool, version=get_tool_version([tool], repo_root, env=env))


def fail_closed_outcome(
    check_id: str,
    gate: int,
    rule: str,
    summary: str,
    *,
    elapsed_ms: int = 0,
) -> CheckOutcome:
    return CheckOutcome(
        check_id=check_id,
        gate=gate,
        status=CHECK_INCONCLUSIVE,
        decisive=True,
        elapsed_ms=elapsed_ms,
        reason=summary[:160],
        findings=[
            Finding(
                gate=gate,
                kind="tool_error",
                attribution="environment",
                location="",
                rule=rule,
                summary=summary[:240],
            )
        ],
    )


def probe_failure_outcome(check_id: str, gate: int, probe: ToolchainProbe) -> CheckOutcome:
    reason = probe.missing_reason or f"toolchain `{probe.tool}` is unavailable"
    return fail_closed_outcome(check_id, gate, "toolchain_missing", reason)
