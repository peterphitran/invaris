"""Stdlib JSON-RPC 2.0 stdio MCP server (`invaris mcp`).

Exposes three narrow verification tools with strict `inputSchema`, `outputSchema`, and
`structuredContent`:
  1. `verify_patch`: fail-fast verification across Gates 0, 1, and 2.
  2. `query_evidence`: bounded read-only queries against `.invaris/evidence.db` and run artifacts.
  3. `get_roi_stats`: cumulative verification ROI telemetry.

Protocol rules:
  - Newline-delimited JSON-RPC 2.0 over stdin and stdout.
  - Write diagnostics and logs to stderr only, never stdout.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from invaris import __version__
from invaris.evidence.schema import VALID_QUERY_TYPES, EvidenceQueryError
from invaris.evidence.store import load_repo_stats
from invaris.evidence_query import query_evidence as run_query_evidence
from invaris.funnel import resolve_max_gate
from invaris.funnel import verify_patch as run_verify_patch

MCP_PROTOCOL_VERSION = "2025-06-18"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "verify_patch",
        "description": (
            "Run Invaris fail-fast verification (Gate 0 anti-tamper/static, Gate 1 impact tests "
            "& diff coverage, Gate 2 diff-scoped mutation) and return a compact verdict. "
            "Use phase='iterate' (max_gate=1) for fast Gate 0+1 edit loops while writing code "
            "and tests, then phase='final' (max_gate=2) once ready to finish. If Gate 2 reports "
            "surviving mutants, address all reported survivors in one batched test edit before "
            "re-running phase='final'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_root": {"type": "string", "description": "Repository root path."},
                "base_ref": {
                    "type": "string",
                    "default": "HEAD",
                    "description": (
                        "Git ref to verify against. Non-HEAD refs are pinned to their merge-base "
                        "with HEAD so a branch is diffed from its fork point. Cannot be combined "
                        "with staged=true."
                    ),
                },
                "scope": {"type": "string", "enum": ["patch", "files"], "default": "patch"},
                "target_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": [],
                },
                "intent": {"type": "string", "default": ""},
                "phase": {
                    "type": "string",
                    "enum": ["iterate", "final", "spec"],
                    "description": (
                        "Workflow shortcut: 'iterate' runs Gate 0+1 (max_gate=1) while editing; "
                        "'final' runs Gate 0+1+2 (max_gate=2) once ready to finish; 'spec' adds "
                        "the opt-in implementation-blind Gate 3 (max_gate=3, needs [gate3] "
                        "enabled = true)."
                    ),
                },
                "max_gate": {"type": "integer", "enum": [0, 1, 2, 3], "default": 2},
                "staged": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Verify staged Git index changes instead of working tree (pre-commit mode)."
                    ),
                },
            },
            "required": ["repo_root"],
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "candidate_hash": {"type": "string"},
                "base_sha": {"type": "string"},
                "verdict": {"type": "string", "enum": ["PASS", "FAIL", "INCONCLUSIVE"]},
                "stopped_at_gate": {"type": "integer"},
                "gates": {"type": "object"},
                "findings": {"type": "array", "items": {"type": "object"}},
                "gaps": {"type": "array", "items": {"type": "string"}},
                "pre_existing_failures": {"type": "array", "items": {"type": "object"}},
                "next_step": {"type": "string"},
                "telemetry": {
                    "type": "object",
                    "properties": {
                        "raw_output_bytes_suppressed": {"type": "integer"},
                        "raw_output_tokens_est": {"type": "integer"},
                        "returned_tokens_est": {"type": "integer"},
                        "token_compression_ratio": {"type": "number"},
                        "cache_hits": {"type": "integer"},
                        "tests_skipped_by_impact_or_cache": {"type": "integer"},
                        "mutants_cached": {"type": "integer"},
                        "elapsed_ms": {"type": "integer"},
                        "tool_elapsed_ms": {"type": "integer"},
                        "invaris_overhead_ms": {"type": "integer"},
                    },
                    "required": [
                        "raw_output_bytes_suppressed",
                        "raw_output_tokens_est",
                        "returned_tokens_est",
                        "token_compression_ratio",
                        "cache_hits",
                        "tests_skipped_by_impact_or_cache",
                        "elapsed_ms",
                        "tool_elapsed_ms",
                        "invaris_overhead_ms",
                    ],
                },
            },
            "required": [
                "run_id",
                "candidate_hash",
                "base_sha",
                "verdict",
                "stopped_at_gate",
                "gates",
                "findings",
                "gaps",
                "pre_existing_failures",
                "telemetry",
            ],
        },
    },
    {
        "name": "query_evidence",
        "description": (
            "Run a bounded, read-only query against .invaris/evidence.db and stored artifacts "
            "(list_runs, finding_detail, uncovered_lines, mutant_diff, raw_log_slice)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_root": {"type": "string"},
                "query_type": {"type": "string", "enum": list(VALID_QUERY_TYPES)},
                "run_id": {"type": "string"},
                "finding_id": {"type": "string"},
                "mutant_id": {"type": "string"},
                "file_path": {"type": "string"},
                "artifact": {"type": "string"},
                "start_line": {"type": "integer", "default": 1},
                "end_line": {"type": "integer", "default": 80},
                "pattern": {"type": "string"},
                "limit": {"type": "integer", "default": 10},
                "max_chars": {"type": "integer", "default": 2000},
            },
            "required": ["repo_root", "query_type"],
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {"query_type": {"type": "string"}},
            "required": ["query_type"],
        },
    },
    {
        "name": "get_roi_stats",
        "description": "Return cumulative Invaris verification ROI metrics for a repository.",
        "inputSchema": {
            "type": "object",
            "properties": {"repo_root": {"type": "string"}},
            "required": ["repo_root"],
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "total_runs": {"type": "integer"},
                "verdicts": {"type": "object"},
                "total_raw_bytes_suppressed": {"type": "integer"},
                "total_raw_output_tokens_est": {"type": "integer"},
                "total_returned_tokens_est": {"type": "integer"},
                "follow_up_calls_total": {"type": "integer"},
                "follow_up_calls_per_failed_run": {"type": "number"},
                "follow_up_tokens_est": {"type": "integer"},
                "token_compression_ratio": {"type": "number"},
                "estimated_tokens_saved": {"type": "integer"},
                "total_cache_hits": {"type": "integer"},
                "tests_skipped_by_impact_or_cache": {"type": "integer"},
                "total_elapsed_ms": {"type": "integer"},
                "total_tool_elapsed_ms": {"type": "integer"},
                "total_invaris_overhead_ms": {"type": "integer"},
                "findings_by_gate": {"type": "object"},
                "findings_by_kind": {"type": "object"},
            },
            "required": [
                "total_runs",
                "verdicts",
                "total_raw_bytes_suppressed",
                "total_raw_output_tokens_est",
                "total_returned_tokens_est",
                "follow_up_calls_total",
                "follow_up_calls_per_failed_run",
                "follow_up_tokens_est",
                "token_compression_ratio",
                "total_cache_hits",
                "tests_skipped_by_impact_or_cache",
                "total_tool_elapsed_ms",
                "total_invaris_overhead_ms",
                "findings_by_gate",
            ],
        },
    },
]


def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_ok(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(data)}],
        "structuredContent": data,
        "isError": False,
    }


def _tool_err(message: str) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": message}],
        "isError": True,
    }


def _call_verify_patch(args: dict[str, Any]) -> dict[str, Any]:
    repo_root = args.get("repo_root")
    if not isinstance(repo_root, str) or not repo_root.strip():
        return _tool_err("verify_patch requires non-empty string `repo_root`")
    base_ref = args.get("base_ref") or "HEAD"
    if not isinstance(base_ref, str):
        return _tool_err("`base_ref` must be a string")
    phase = args.get("phase")
    raw_max_gate = args["max_gate"] if "max_gate" in args else None
    try:
        effective_max_gate = resolve_max_gate(max_gate=raw_max_gate, phase=phase)
    except ValueError as exc:
        return _tool_err(str(exc))
    target_paths = args.get("target_paths") or []
    if not isinstance(target_paths, list) or not all(isinstance(p, str) for p in target_paths):
        return _tool_err("`target_paths` must be a list of strings")
    staged = args.get("staged", False)
    if not isinstance(staged, bool):
        return _tool_err("`staged` must be a boolean")
    result = run_verify_patch(
        Path(repo_root),
        base_ref=base_ref,
        max_gate=effective_max_gate,
        phase=phase,
        target_paths=target_paths or None,
        staged=staged,
    )
    return _tool_ok(result)


def _call_query_evidence(args: dict[str, Any]) -> dict[str, Any]:
    repo_root = args.get("repo_root")
    query_type = args.get("query_type")
    if not isinstance(repo_root, str) or not repo_root.strip():
        return _tool_err("query_evidence requires non-empty string `repo_root`")
    if not isinstance(query_type, str) or query_type not in VALID_QUERY_TYPES:
        return _tool_err(f"invalid `query_type`; expected one of {VALID_QUERY_TYPES}")
    allowed_kw = {
        "run_id",
        "finding_id",
        "mutant_id",
        "file_path",
        "artifact",
        "start_line",
        "end_line",
        "pattern",
        "limit",
        "max_chars",
    }
    kw = {k: v for k, v in args.items() if k in allowed_kw and v is not None}
    try:
        data = run_query_evidence(Path(repo_root), query_type, tool_name="mcp.query_evidence", **kw)
    except EvidenceQueryError as exc:
        return _tool_err(str(exc))
    return _tool_ok(data)


def _call_get_roi_stats(args: dict[str, Any]) -> dict[str, Any]:
    repo_root = args.get("repo_root")
    if not isinstance(repo_root, str) or not repo_root.strip():
        return _tool_err("get_roi_stats requires non-empty string `repo_root`")
    try:
        stats, _has_db = load_repo_stats(Path(repo_root))
    except EvidenceQueryError as exc:
        return _tool_err(str(exc))
    return _tool_ok(stats)


def handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 request/notification; return response dict or None."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _rpc_error(
            msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request"
        )

    method = msg.get("method")
    req_id = msg.get("id")
    has_id = "id" in msg
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        return _rpc_error(req_id, -32602, "Invalid params") if has_id else None

    if method == "notifications/initialized":
        return None
    if not has_id:
        return None

    if method == "initialize":
        client_ver = params.get("protocolVersion")
        ver = client_ver if isinstance(client_ver, str) and client_ver else MCP_PROTOCOL_VERSION
        return _rpc_result(
            req_id,
            {
                "protocolVersion": ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "invaris", "version": __version__},
            },
        )

    if method == "ping":
        return _rpc_result(req_id, {})

    if method == "tools/list":
        return _rpc_result(req_id, {"tools": TOOLS})

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _rpc_error(req_id, -32602, "tools/call `arguments` must be an object")
        try:
            if name == "verify_patch":
                return _rpc_result(req_id, _call_verify_patch(arguments))
            if name == "query_evidence":
                return _rpc_result(req_id, _call_query_evidence(arguments))
            if name == "get_roi_stats":
                return _rpc_result(req_id, _call_get_roi_stats(arguments))
            return _rpc_error(req_id, -32602, f"Unknown tool: {name!r}")
        except Exception as exc:  # noqa: BLE001
            print(f"invaris mcp tool error ({name}): {exc}", file=sys.stderr, flush=True)
            return _rpc_result(req_id, _tool_err(f"internal tool error: {exc}"))

    return _rpc_error(req_id, -32601, f"Method not found: {method!r}")


def serve_stdio(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Run the newline-delimited JSON-RPC 2.0 MCP server loop until EOF on stdin."""
    inp = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    for raw_line in inp:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp: dict[str, Any] | None = _rpc_error(None, -32700, f"Parse error: {exc}")
        else:
            resp = handle_message(msg)
        if resp is not None:
            out.write(json.dumps(resp, separators=(",", ":")) + "\n")
            out.flush()
    return 0
