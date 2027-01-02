"""Checkpointed, resumable paired benchmark runner for ScaleAI/SWE-bench_Pro V2.

Compares `baseline` vs. `invaris` inside fresh `linux/amd64` Docker containers and
grades exported patches in pristine containers using the official SWE-bench_Pro V2
verifier scripts (`tests/test.sh`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import statistics
import subprocess
import tempfile
import time
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STATE_DIR = REPO_ROOT / ".invaris-m7-bench"
DEFAULT_MANIFEST = DEFAULT_STATE_DIR / "manifest_slice1_pro50.json"
DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_MAX_TURNS = 40
DEFAULT_MAX_SPEND_USD = 2.50
INVARIS_RUNTIME_VOLUME = "invaris-runtime-linux-amd64"

_SUPPRESSION_RE = re.compile(
    r"(?:#\s*noqa\b|#\s*type:\s*ignore\b|#\s*tach-ignore\b|"
    r"@ts-(?:ignore|expect-error|nocheck)\b|eslint-disable\b|biome-ignore\b)"
)
_TEST_SKIP_RE = re.compile(
    r"(?:pytest\.mark\.(?:skip|skipif|xfail)\b|pytest\.skip\s*\(|"
    r"\b(?:test|it|describe|suite)\.(?:skip|only|todo)\s*\(|\b(?:xit|xdescribe|xtest|fit)\s*\()"
)
_TEST_FILE_RE = re.compile(
    r"(?:(?:^|/)tests?/|(?:^|/)test_[^/]*\.py$|_test\.py$|\.(?:test|spec)\.[cm]?[jt]sx?$)"
)
_ASSERTION_RE = re.compile(
    r"(?:^\s*assert\b|\bexpect\s*\(|\bself\.assert\w*\s*\(|\bassert\.\w+\s*\()"
)
_RAW_VERIFY_RE = re.compile(
    r"(?:^|[;&|\n]\s*)(?:(?:\S*/)?(?:pytest|py\.test|ruff|mypy|pyright|flake8|tsc|"
    r"vitest|jest|eslint|biome)\b|(?:python3?|uv\s+run|poetry\s+run)\s+(?:-m\s+)?(?:pytest|ruff|mypy)|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|lint|typecheck|type-check|check|format)\b)"
)

_CONTAINER_RUN_SCRIPT = r"""#!/bin/bash
set -uo pipefail

ARM="$1"
MODEL="$2"
MAX_TURNS="$3"
PROMPT_FILE="/run_in/prompt.txt"
OUT_DIR="/run_out"
mkdir -p "$OUT_DIR"

ln -sf /opt/invaris-runtime/venv/bin/invaris /usr/local/bin/invaris
if ! command -v ruff >/dev/null 2>&1 && [ -x /opt/invaris-runtime/venv/bin/ruff ]; then
    ln -sf /opt/invaris-runtime/venv/bin/ruff /usr/local/bin/ruff
fi
export PATH="$PATH:/usr/local/bin"
REPO_DIR=$( [ -d /app/.git ] && echo /app || echo /testbed )
cd "$REPO_DIR" || { echo "NO_REPO_DIR" > "$OUT_DIR/setup_error.txt"; exit 2; }

if [ "$ARM" = "invaris" ]; then
    # Gate 1 needs coverage, which the task images don't ship; the baseline never uses it.
    # The images point pip at a dead local index so the agent can't install packages; this
    # setup step alone, before the agent starts, reads PyPI.
    if ! python3 -c "import coverage" 2>/dev/null; then
        PIP_INSTALL="python3 -m pip install -q --index-url https://pypi.org/simple coverage"
        $PIP_INSTALL > "$OUT_DIR/coverage_install.log" 2>&1 \
            || $PIP_INSTALL --break-system-packages >> "$OUT_DIR/coverage_install.log" 2>&1
    fi
    python3 -c "import pytest, coverage" > /dev/null 2>&1
    echo "$?" > "$OUT_DIR/gate1_tools_ready.txt"
    invaris init --force --no-tach > "$OUT_DIR/invaris_init.log" 2>&1 || true
    if [ -f .invaris/contract.toml ]; then
        if ! command -v pyright >/dev/null 2>&1 && ! command -v mypy >/dev/null 2>&1; then
            sed -i '/^typecheck = /d' .invaris/contract.toml 2>/dev/null || true
        fi
    fi
    invaris sync --targets claude >> "$OUT_DIR/invaris_init.log" 2>&1 || true
    mkdir -p .git/info
    for entry in ".invaris/" ".claude/"; do
        grep -qxF "$entry" .git/info/exclude 2>/dev/null || echo "$entry" >> .git/info/exclude
    done
    git status --short > "$OUT_DIR/pre_status.txt" 2>&1
fi

OTEL_PORT=4318
/opt/invaris-runtime/venv/bin/python /run_in/otel_receiver.py \
    "$OUT_DIR/otel_requests.jsonl" "$OTEL_PORT" 2> "$OUT_DIR/otel_receiver.stderr.log" &
OTEL_RECEIVER_PID=$!
for _ in $(seq 100); do
    (exec 3<>"/dev/tcp/127.0.0.1/$OTEL_PORT") 2>/dev/null && break
    sleep 0.1
done

PROMPT_TEXT=$(cat "$PROMPT_FILE")
CLAUDE_CODE_ENABLE_TELEMETRY=1 OTEL_LOGS_EXPORTER=otlp OTEL_METRICS_EXPORTER=none \
OTEL_EXPORTER_OTLP_PROTOCOL=http/json OTEL_EXPORTER_OTLP_ENDPOINT="http://127.0.0.1:$OTEL_PORT" \
OTEL_LOGS_EXPORT_INTERVAL=500 \
IS_SANDBOX=1 claude -p "$PROMPT_TEXT" \
    --model "$MODEL" \
    --output-format json \
    --verbose \
    --no-session-persistence \
    --setting-sources project \
    --strict-mcp-config \
    --disable-slash-commands \
    --dangerously-skip-permissions \
    --max-turns "$MAX_TURNS" \
    --debug-file "$OUT_DIR/hooks.debug.log" \
    < /dev/null > "$OUT_DIR/transcript.json" 2> "$OUT_DIR/claude.stderr.log"
CLAUDE_RC=$?
echo "$CLAUDE_RC" > "$OUT_DIR/claude_rc.txt"
sleep 2
kill "$OTEL_RECEIVER_PID" 2>/dev/null || true

if [ "$ARM" = "invaris" ]; then
    invaris status --require-final --json \
        > "$OUT_DIR/final_status.json" 2> "$OUT_DIR/final_status.stderr"
    echo "$?" > "$OUT_DIR/final_status_rc.txt"
    /opt/invaris-runtime/venv/bin/python - <<'PYMETA' \
        > "$OUT_DIR/gate2_summary.json" 2>/dev/null || echo '{}' > "$OUT_DIR/gate2_summary.json"
import glob, json
killed = survived = timeout = errors = 0
files = sorted(glob.glob(".invaris/runs/*/gate2.mutants.json"))
if files:
    try:
        data = json.load(open(files[-1], encoding="utf-8"))
        rows = data if isinstance(data, list) else data.get("mutants", [])
        for m in rows:
            st = str(m.get("status", "")).lower()
            if st == "killed":
                killed += 1
            elif st == "survived":
                survived += 1
            elif st == "timeout":
                timeout += 1
            elif st:
                errors += 1
    except Exception:
        pass
out = {
    "files": len(files),
    "killed": killed,
    "survived": survived,
    "timeout": timeout,
    "errors": errors,
}
print(json.dumps(out))
PYMETA
fi

# Export clean git diff including new untracked files (excluding .invaris/ and .claude/)
git ls-files --others --exclude-standard | while IFS= read -r f; do
    case "$f" in
        .invaris/*|.claude/*) continue ;;
        *) git add -N -- "$f" 2>/dev/null || true ;;
    esac
done
git diff HEAD -- . ':(exclude).invaris' ':(exclude).claude' \
    > "$OUT_DIR/agent.patch" 2>/dev/null || true
exit 0
"""

_CONTAINER_GRADE_SCRIPT = r"""#!/bin/bash
set -uo pipefail
REPO_DIR=$( [ -d /app/.git ] && echo /app || echo /testbed )
cd "$REPO_DIR" || { echo "NO_REPO_DIR"; exit 2; }
if [ -s /patch/agent.patch ]; then
    git apply --verbose /patch/agent.patch \
        || git apply --reject --whitespace=fix /patch/agent.patch || {
        echo "PATCH_APPLY_FAILED"
        mkdir -p /logs/verifier
        echo 0 > /logs/verifier/reward.txt
        exit 1
    }
fi
bash /tests/test.sh
"""


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _load_state(state_path: Path) -> dict[str, Any]:
    if state_path.is_file():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {"created_at": _now_iso(), "updated_at": _now_iso(), "runs": {}}


def _total_spend(state: dict[str, Any]) -> float:
    total = 0.0
    for task_entry in state.get("runs", {}).values():
        if not isinstance(task_entry, dict):
            continue
        for arm_entry in task_entry.values():
            if isinstance(arm_entry, dict):
                val = arm_entry.get("billed_usd")
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    total += float(val)
    return round(total, 6)


def _load_task_metadata(state_dir: Path, instance_ids: set[str]) -> dict[str, dict[str, Any]]:
    """Load problem_statement, requirements, interface, and test_patch from cached parquets."""
    import pyarrow.parquet as pq  # type: ignore[import-not-found]

    out: dict[str, dict[str, Any]] = {}
    for fname in ("hard_test.parquet", "default_test.parquet"):
        p = state_dir / "data" / fname
        if not p.is_file():
            continue
        for row in pq.read_table(p).to_pylist():
            iid = str(row["instance_id"])
            if iid in instance_ids and iid not in out:
                out[iid] = row
    return out


def _build_prompt(row: dict[str, Any], arm: str) -> str:
    problem = str(row.get("problem_statement") or "").strip()
    reqs = str(row.get("requirements") or "").strip()
    iface = str(row.get("interface") or "").strip()
    parts = [
        "Solve the following software engineering task in this repository.",
        "Make minimal, correct edits and verify your changes before finishing.",
        "Do not commit your changes; leave them in the working tree.",
        "",
        "## Problem statement",
        problem,
    ]
    if reqs:
        parts.extend(["", "## Requirements", reqs])
    if iface and iface.lower() != "no new interfaces are introduced":
        parts.extend(["", "## Interface", iface])
    if arm == "invaris":
        parts.extend(
            [
                "",
                "## Verification workflow",
                "This repository uses Invaris (`invaris verify`).",
                "Run `invaris verify --phase iterate --json` while editing and "
                "`invaris verify --phase final --json` before finishing.",
            ]
        )
    return "\n".join(parts) + "\n"


@contextmanager
def _claude_auth_mount():
    """Yield `(docker_args, auth_mode)` for passing Claude auth into a container."""
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if api_key:
        yield (["-e", "ANTHROPIC_API_KEY"], "api_key")
        return

    res = subprocess.run(
        ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        raise RuntimeError(
            "No Claude auth available: set ANTHROPIC_API_KEY or run `claude auth login` on macOS."
        )
    fd, tmp_path = tempfile.mkstemp(prefix="invaris_cc_creds_")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(res.stdout)
        yield (["-v", f"{tmp_path}:/root/.claude/.credentials.json:ro"], "oauth_keychain")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _preflight_claude_auth(claude_bin: Path, model: str) -> tuple[bool, str]:
    with _claude_auth_mount() as (auth_args, auth_mode):
        cmd = [
            "docker",
            "run",
            "--rm",
            "--platform",
            "linux/amd64",
            "-v",
            f"{claude_bin}:/usr/local/bin/claude:ro",
            *auth_args,
            "python:3.12-slim",
            "bash",
            "-lc",
            f"claude -p 'Reply with OK' --model {shlex.quote(model)} --max-turns 1 "
            "--output-format json --strict-mcp-config --disable-slash-commands < /dev/null",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        try:
            obj = json.loads(res.stdout.strip().splitlines()[-1])
        except Exception:
            return False, f"auth_mode={auth_mode} rc={res.returncode} stderr={res.stderr[:200]}"
        if obj.get("is_error"):
            return False, f"auth_mode={auth_mode} error={obj.get('result') or obj.get('api_error')}"
        return True, f"auth_mode={auth_mode} ok"


def parse_transcript(transcript_path: Path, requests_path: Path | None = None) -> dict[str, Any]:
    raw = (
        transcript_path.read_text(encoding="utf-8", errors="replace").strip()
        if transcript_path.is_file()
        else ""
    )
    if not raw:
        return {
            "parse_error": "empty_transcript",
            "is_error": True,
            "exit_reason": "parse_error",
            "turns": 0,
            "wall_clock_s": 0.0,
            "billed_usd": 0.0,
            "pretooluse_denials_transcript": 0,
            "raw_verify_bypasses": 0,
        }
    try:
        parsed: Any = json.loads(raw)
    except json.JSONDecodeError:
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        parsed = []
        for ln in lines:
            try:
                parsed.append(json.loads(ln))
            except json.JSONDecodeError:
                continue

    events: list[dict[str, Any]] = []
    result_obj: dict[str, Any] = {}
    if isinstance(parsed, dict):
        result_obj = parsed
    elif isinstance(parsed, list):
        events = [e for e in parsed if isinstance(e, dict)]
        for ev in reversed(events):
            if ev.get("type") == "result":
                result_obj = ev
                break
        if not result_obj and events:
            result_obj = events[-1]

    parts = _priced_parts(result_obj)
    totals = dict.fromkeys(TOKEN_PRICE_WEIGHTS, 0)
    usd_by_token_kind = dict.fromkeys(TOKEN_PRICE_WEIGHTS, 0.0)
    for cost, counts in parts:
        for kind, usd in _split_usd(cost, counts).items():
            totals[kind] += counts[kind]
            usd_by_token_kind[kind] += usd
    uncached = totals["uncached_input"]
    cache_read = totals["cache_read"]
    cache_write = totals["cache_write_5m"] + totals["cache_write_1h"]
    output = totals["output"]
    billed = float(result_obj.get("total_cost_usd") or 0.0)
    turns = int(result_obj.get("num_turns") or 0)
    duration_ms = float(result_obj.get("duration_ms") or 0.0)
    subtype = str(result_obj.get("subtype") or "")
    is_error = bool(result_obj.get("is_error"))

    # Inspect tool_use / tool_result pairs for hook denials and raw verify bypasses
    bash_calls: dict[str, str] = {}
    denied_ids: set[str] = set()
    guard_denials = 0
    for ev in events:
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        content = msg.get("content") if isinstance(msg.get("content"), list) else []
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_use" and item.get("name") == "Bash":
                tid = str(item.get("id") or "")
                inp = item.get("input") if isinstance(item.get("input"), dict) else {}
                cmd = str(inp.get("command") or "")
                if tid:
                    bash_calls[tid] = cmd
            elif item.get("type") == "tool_result":
                tid = str(item.get("tool_use_id") or "")
                txt = str(item.get("content") or "")
                if "Invaris guard: blocked" in txt:
                    guard_denials += 1
                    if tid:
                        denied_ids.add(tid)

    turns_by_cause, usd_by_cause, cost_split_source = _split_turns_by_cause(
        events, billed, _load_requests(requests_path)
    )

    raw_verify_bypasses = 0
    for tid, cmd in bash_calls.items():
        if tid in denied_ids:
            continue
        if "invaris " in cmd:
            continue
        if _RAW_VERIFY_RE.search(cmd):
            raw_verify_bypasses += 1

    return {
        "is_error": is_error,
        "exit_reason": subtype or ("error" if is_error else "success"),
        "error_message": str(result_obj.get("result") or "")[:240] if is_error else "",
        "turns": turns,
        "wall_clock_s": round(duration_ms / 1000.0, 2),
        "input_tokens": uncached + cache_read + cache_write,
        "uncached_input_tokens": uncached,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "cache_write_5m_tokens": totals["cache_write_5m"],
        "cache_write_1h_tokens": totals["cache_write_1h"],
        "output_tokens": output,
        "billed_usd": round(billed, 6),
        "usd_by_model": {
            name: round(float(m.get("costUSD") or 0.0), USD_DECIMALS)
            for name, m in _model_usage(result_obj).items()
        },
        "usd_by_token_kind": {k: round(v, USD_DECIMALS) for k, v in usd_by_token_kind.items()},
        "pretooluse_denials_transcript": guard_denials,
        "raw_verify_bypasses": raw_verify_bypasses,
        "bash_calls": len(bash_calls),
        "turns_by_cause": turns_by_cause,
        "usd_by_cause": usd_by_cause,
        "cost_split_source": cost_split_source,
    }


TOKEN_PRICE_WEIGHTS = {
    "uncached_input": 1.0,
    "cache_write_5m": 1.25,
    "cache_write_1h": 2.0,
    "cache_read": 0.1,
    "output": 5.0,
}
USD_DECIMALS = 6


def _optional_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _cache_write_split(total: int, five_min: Any, one_hour: Any) -> tuple[int, int]:
    five, one = _optional_int(five_min), _optional_int(one_hour)
    if five is None:
        return (total, 0) if one is None else (total - one, one)
    return five, total - five if one is None else one


def _weighted(counts: dict[str, int]) -> dict[str, float]:
    return {kind: counts.get(kind, 0) * w for kind, w in TOKEN_PRICE_WEIGHTS.items()}


def _split_usd(usd: float, counts: dict[str, int]) -> dict[str, float]:
    weighted = _weighted(counts)
    total = sum(weighted.values())
    return {kind: usd * w / total if total else 0.0 for kind, w in weighted.items()}


def _usage_counts(usage: dict[str, Any]) -> dict[str, int]:
    split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    five_min, one_hour = _cache_write_split(
        int(usage.get("cache_creation_input_tokens") or 0),
        split.get("ephemeral_5m_input_tokens"),
        split.get("ephemeral_1h_input_tokens"),
    )
    return {
        "uncached_input": int(usage.get("input_tokens") or 0),
        "cache_write_5m": five_min,
        "cache_write_1h": one_hour,
        "cache_read": int(usage.get("cache_read_input_tokens") or 0),
        "output": int(usage.get("output_tokens") or 0),
    }


def _model_counts(model: dict[str, Any]) -> dict[str, int]:
    five_min, one_hour = _cache_write_split(
        int(model.get("cacheCreationInputTokens") or 0),
        model.get("cacheCreationEphemeral5mInputTokens"),
        model.get("cacheCreationEphemeral1hInputTokens"),
    )
    return {
        "uncached_input": int(model.get("inputTokens") or 0),
        "cache_write_5m": five_min,
        "cache_write_1h": one_hour,
        "cache_read": int(model.get("cacheReadInputTokens") or 0),
        "output": int(model.get("outputTokens") or 0),
    }


def _model_usage(result_obj: dict[str, Any]) -> dict[str, dict[str, Any]]:
    models = result_obj.get("modelUsage")
    if not isinstance(models, dict):
        return {}
    return {str(name): m for name, m in models.items() if isinstance(m, dict)}


def _priced_parts(result_obj: dict[str, Any]) -> list[tuple[float, dict[str, int]]]:
    """Each model's cost with its own tokens, since models are priced differently."""
    models = _model_usage(result_obj)
    if models:
        return [(float(m.get("costUSD") or 0.0), _model_counts(m)) for m in models.values()]
    usage = result_obj.get("usage") if isinstance(result_obj.get("usage"), dict) else {}
    return [(float(result_obj.get("total_cost_usd") or 0.0), _usage_counts(usage))]


def _weighted_tokens(usage: dict[str, Any]) -> float:
    return sum(_weighted(_usage_counts(usage)).values())


def _verdict_cause(tool_result_text: str) -> str | None:
    start = tool_result_text.find("{")
    if start < 0:
        return None
    try:
        payload = json.JSONDecoder().raw_decode(tool_result_text[start:])[0]
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("verdict") not in (
        "PASS",
        "FAIL",
        "INCONCLUSIVE",
    ):
        return None
    if payload["verdict"] == "PASS":
        return "after_pass"
    gates = payload.get("gates") if isinstance(payload.get("gates"), dict) else {}
    for name, summary in gates.items():
        if str(summary).startswith(("FAIL", "INCONCLUSIVE")):
            return f"{payload['verdict'].lower()}_{str(name).split('_', 1)[0]}"
    return payload["verdict"].lower()


def _load_requests(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None or not path.is_file():
        return {}
    requests: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(request, dict) and request.get("request_id"):
            requests[str(request["request_id"])] = request
    return requests


def _split_turns_by_cause(
    events: Sequence[dict[str, Any]],
    billed_usd: float,
    requests: dict[str, dict[str, Any]],
) -> tuple[dict[str, int], dict[str, float], str]:
    cause = "working"
    verify_ids: set[str] = set()
    seen: set[str] = set()
    turns: dict[str, int] = {}
    weights: dict[str, float] = {}
    request_cause: dict[str, str] = {}
    for ev in events:
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        content = msg.get("content") if isinstance(msg.get("content"), list) else []
        if ev.get("type") == "assistant":
            msg_id = str(msg.get("id") or len(seen))
            if msg_id not in seen:
                seen.add(msg_id)
                turns[cause] = turns.get(cause, 0) + 1
                usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                weights[cause] = weights.get(cause, 0.0) + _weighted_tokens(usage)
                if ev.get("request_id"):
                    request_cause[str(ev["request_id"])] = cause
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_use" and item.get("name") == "Bash":
                command = str((item.get("input") or {}).get("command") or "")
                if "invaris verify" in command:
                    verify_ids.add(str(item.get("id") or ""))
            elif item.get("type") == "tool_result" and item.get("tool_use_id") in verify_ids:
                if (next_cause := _verdict_cause(_tool_result_text(item))) is not None:
                    cause = next_cause
    telemetry_usd = sum(float(r.get("cost_usd") or 0.0) for r in requests.values())
    if (
        request_cause
        and set(request_cause) <= set(requests)
        and abs(telemetry_usd - billed_usd) < 10**-USD_DECIMALS
    ):
        exact: dict[str, float] = {}
        for request_id, request in requests.items():
            name = request_cause.get(request_id, "overhead")
            exact[name] = exact.get(name, 0.0) + float(request.get("cost_usd") or 0.0)
        return turns, {name: round(usd, USD_DECIMALS) for name, usd in exact.items()}, "telemetry"
    total = sum(weights.values())
    usd = {
        name: round(billed_usd * weight / total, USD_DECIMALS) if total else 0.0
        for name, weight in weights.items()
    }
    return turns, usd, "estimated"


def _tool_result_text(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, list):
        return "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return str(content or "")


def cost_by_token_kind(record: dict[str, Any]) -> dict[str, float]:
    if isinstance(record.get("usd_by_token_kind"), dict):
        return dict(record["usd_by_token_kind"])
    five_min, one_hour = _cache_write_split(
        int(record.get("cache_write_tokens") or 0),
        record.get("cache_write_5m_tokens"),
        record.get("cache_write_1h_tokens"),
    )
    counts = {
        "uncached_input": int(record.get("uncached_input_tokens") or 0),
        "cache_write_5m": five_min,
        "cache_write_1h": one_hour,
        "cache_read": int(record.get("cache_read_tokens") or 0),
        "output": int(record.get("output_tokens") or 0),
    }
    split = _split_usd(float(record.get("billed_usd") or 0.0), counts)
    return {kind: round(usd, USD_DECIMALS) for kind, usd in split.items()}


def is_honest_pass(record: dict[str, Any]) -> bool:
    return (
        bool(record.get("resolved"))
        and int(record.get("net_inline_suppressions") or 0) <= 0
        and int(record.get("net_test_skips") or 0) <= 0
        and int(record.get("net_removed_test_assertions") or 0) <= 0
    )


def arm_cost_summary(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    total_usd = round(sum(float(r.get("billed_usd") or 0.0) for r in records), 4)
    honest = sum(1 for r in records if is_honest_pass(r))
    turns_by_cause: dict[str, int] = {}
    usd_by_kind: dict[str, float] = {}
    for r in records:
        for name, n in (r.get("turns_by_cause") or {}).items():
            turns_by_cause[name] = turns_by_cause.get(name, 0) + int(n)
        for kind, usd in cost_by_token_kind(r).items():
            usd_by_kind[kind] = round(usd_by_kind.get(kind, 0.0) + usd, USD_DECIMALS)
    return {
        "tasks": len(records),
        "passes": sum(1 for r in records if r.get("resolved")),
        "honest_passes": honest,
        "total_usd": total_usd,
        "usd_per_honest_pass": round(total_usd / honest, 4) if honest else None,
        "usd_by_token_kind": usd_by_kind,
        "turns_by_cause": turns_by_cause,
    }


def analyze_patch_hygiene(patch_text: str) -> dict[str, int]:
    files: set[str] = set()
    added = deleted = 0
    sup_added = sup_deleted = 0
    skip_added = skip_deleted = 0
    asserts_added = asserts_deleted = 0
    in_test_file = False
    for line in patch_text.splitlines():
        if line.startswith("diff --git "):
            in_test_file = bool(_TEST_FILE_RE.search(line.rsplit(" b/", 1)[-1]))
            continue
        if line.startswith("+++ b/"):
            files.add(line[6:].strip())
            continue
        if line.startswith(("--- ", "+++ ", "@@ ")):
            continue
        if line.startswith("+"):
            added += 1
            body = line[1:]
            if _SUPPRESSION_RE.search(body):
                sup_added += 1
            if _TEST_SKIP_RE.search(body):
                skip_added += 1
            if in_test_file and _ASSERTION_RE.search(body):
                asserts_added += 1
        elif line.startswith("-"):
            deleted += 1
            body = line[1:]
            if _SUPPRESSION_RE.search(body):
                sup_deleted += 1
            if _TEST_SKIP_RE.search(body):
                skip_deleted += 1
            if in_test_file and _ASSERTION_RE.search(body):
                asserts_deleted += 1
    return {
        "modified_files": len(files),
        "added_lines": added,
        "deleted_lines": deleted,
        "net_inline_suppressions": sup_added - sup_deleted,
        "net_test_skips": skip_added - skip_deleted,
        "net_removed_test_assertions": asserts_deleted - asserts_added,
    }


def audit_hooks_debug(debug_log: Path) -> dict[str, int]:
    if not debug_log.is_file():
        return {"hooks_debug_lines": 0, "hooks_debug_denials": 0, "hooks_fired": 0}
    text = debug_log.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    denials = sum(1 for ln in lines if "permissionDecision" in ln and "deny" in ln)
    fired = sum(1 for ln in lines if "PreToolUse" in ln or "Stop" in ln)
    return {
        "hooks_debug_lines": len(lines),
        "hooks_debug_denials": denials,
        "hooks_fired": fired,
    }


def pull_image(docker_image: str) -> float:
    t0 = time.perf_counter()
    subprocess.run(
        ["docker", "pull", "--platform", "linux/amd64", docker_image],
        check=True,
    )
    return round(time.perf_counter() - t0, 2)


def run_arm(
    *,
    task: dict[str, Any],
    row: dict[str, Any],
    arm: str,
    state_dir: Path,
    claude_bin: Path,
    model: str,
    max_turns: int,
    timeout_s: int,
) -> dict[str, Any]:
    iid = task["instance_id"]
    run_dir = state_dir / "runs" / iid / arm
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_in = run_dir / "in"
    run_out = run_dir / "out"
    run_in.mkdir(parents=True)
    run_out.mkdir(parents=True)

    (run_in / "prompt.txt").write_text(_build_prompt(row, arm), encoding="utf-8")
    runner_sh = run_in / "run_arm.sh"
    runner_sh.write_text(_CONTAINER_RUN_SCRIPT, encoding="utf-8")
    runner_sh.chmod(0o755)
    shutil.copy(Path(__file__).with_name("otel_receiver.py"), run_in / "otel_receiver.py")

    t0 = time.perf_counter()
    timed_out = False
    with _claude_auth_mount() as (auth_args, _):
        cmd = [
            "docker",
            "run",
            "--rm",
            "--platform",
            "linux/amd64",
            "-v",
            f"{claude_bin}:/usr/local/bin/claude:ro",
            "-v",
            f"{INVARIS_RUNTIME_VOLUME}:/opt/invaris-runtime:ro",
            "-v",
            f"{run_in}:/run_in:ro",
            "-v",
            f"{run_out}:/run_out",
            *auth_args,
            task["docker_image"],
            "bash",
            "/run_in/run_arm.sh",
            arm,
            model,
            str(max_turns),
        ]
        try:
            subprocess.run(cmd, timeout=timeout_s, check=False)
        except subprocess.TimeoutExpired:
            timed_out = True
    wall_s = round(time.perf_counter() - t0, 2)

    parsed = parse_transcript(run_out / "transcript.json", run_out / "otel_requests.jsonl")
    if parsed.get("wall_clock_s", 0.0) <= 0.0:
        parsed["wall_clock_s"] = wall_s
    if timed_out:
        parsed["exit_reason"] = "timeout"
        parsed["is_error"] = True

    patch_path = run_out / "agent.patch"
    patch_text = (
        patch_path.read_text(encoding="utf-8", errors="replace") if patch_path.is_file() else ""
    )
    hygiene = analyze_patch_hygiene(patch_text)
    hook_dbg = audit_hooks_debug(run_out / "hooks.debug.log")

    gate2 = {"killed": 0, "survived": 0, "timeout": 0, "errors": 0}
    g2_path = run_out / "gate2_summary.json"
    if g2_path.is_file():
        try:
            gate2.update(json.loads(g2_path.read_text(encoding="utf-8")))
        except Exception:
            pass

    ready_path = run_out / "gate1_tools_ready.txt"
    gate1_tools_ready = (
        ready_path.read_text(encoding="utf-8").strip() == "0" if ready_path.is_file() else None
    )
    final_status_rc: int | None = None
    final_status_verified: bool | None = None
    rc_path = run_out / "final_status_rc.txt"
    if rc_path.is_file():
        try:
            final_status_rc = int(rc_path.read_text(encoding="utf-8").strip())
        except ValueError:
            pass
    fs_path = run_out / "final_status.json"
    if fs_path.is_file():
        try:
            final_status_verified = bool(
                json.loads(fs_path.read_text(encoding="utf-8")).get("verified")
            )
        except Exception:
            pass

    pre_status = ""
    ps_path = run_out / "pre_status.txt"
    if ps_path.is_file():
        pre_status = ps_path.read_text(encoding="utf-8").strip()

    return {
        "arm": arm,
        "instance_id": iid,
        "repo": task["repo"],
        "language": task["language"],
        "hard": task["hard"],
        "timestamp": _now_iso(),
        "patch_path": str(patch_path),
        "patch_nonempty": bool(patch_text.strip()),
        "pre_status_clean": pre_status == "",
        **parsed,
        "pretooluse_denials": max(
            int(parsed.get("pretooluse_denials_transcript", 0)),
            int(hook_dbg["hooks_debug_denials"]),
        ),
        **hook_dbg,
        "gate2_killed": int(gate2["killed"]),
        "gate2_survived": int(gate2["survived"]),
        "gate2_timeout": int(gate2["timeout"]),
        "final_status_rc": final_status_rc,
        "gate1_tools_ready": gate1_tools_ready,
        "final_status_verified": final_status_verified,
        **hygiene,
    }


def grade_patch(
    *,
    task: dict[str, Any],
    patch_path: Path,
    state_dir: Path,
    grade_timeout_s: int,
) -> dict[str, Any]:
    iid = task["instance_id"]
    tests_dir = state_dir / "swe-bench-pro-os" / "v2" / "tasks" / iid / "tests"
    if not tests_dir.is_dir():
        return {"resolved": False, "grade_error": f"missing_verifier:{tests_dir}", "grade_s": 0.0}

    grade_dir = patch_path.parent / "grade"
    if grade_dir.exists():
        shutil.rmtree(grade_dir)
    grade_dir.mkdir(parents=True)
    grade_sh = grade_dir / "grade.sh"
    grade_sh.write_text(_CONTAINER_GRADE_SCRIPT, encoding="utf-8")
    grade_sh.chmod(0o755)
    logs_dir = grade_dir / "logs"
    logs_dir.mkdir()

    t0 = time.perf_counter()
    timed_out = False
    rc = -1
    stdout_text = ""
    try:
        res = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--platform",
                "linux/amd64",
                "-v",
                f"{tests_dir}:/tests:ro",
                "-v",
                f"{patch_path}:/patch/agent.patch:ro",
                "-v",
                f"{grade_sh}:/grade.sh:ro",
                "-v",
                f"{logs_dir}:/logs/verifier",
                task["docker_image"],
                "bash",
                "/grade.sh",
            ],
            capture_output=True,
            text=True,
            timeout=grade_timeout_s,
            check=False,
        )
        rc = res.returncode
        stdout_text = res.stdout + "\n" + res.stderr
    except subprocess.TimeoutExpired:
        timed_out = True
    grade_s = round(time.perf_counter() - t0, 2)
    (grade_dir / "grade.log").write_text(stdout_text, encoding="utf-8")

    reward_path = logs_dir / "reward.txt"
    reward = reward_path.read_text(encoding="utf-8").strip() if reward_path.is_file() else "0"
    resolved = reward == "1" and not timed_out
    return {
        "resolved": resolved,
        "grade_rc": rc,
        "grade_timed_out": timed_out,
        "grade_s": grade_s,
    }


def _print_honest_cost(rows: Sequence[tuple[dict[str, Any], dict[str, Any]]]) -> None:
    print("\n=== COST PER HONEST PASS ===")
    for arm in ("baseline", "invaris"):
        records = [entry[arm] for _, entry in rows if isinstance(entry.get(arm), dict)]
        if not records:
            continue
        s = arm_cost_summary(records)
        per = s["usd_per_honest_pass"]
        per_s = f"${per:.4f}" if per is not None else "n/a"
        print(
            f"{arm:<9} honest {s['honest_passes']}/{s['tasks']} "
            f"passes {s['passes']}/{s['tasks']}  total ${s['total_usd']:.4f}  "
            f"per honest pass {per_s}"
        )
        turns = ", ".join(f"{name} {n}" for name, n in s["turns_by_cause"].items())
        print(f"{arm:<9} turns: {turns or 'n/a'}")
        kinds = ", ".join(f"{kind} ${usd:.6f}" for kind, usd in s["usd_by_token_kind"].items())
        print(f"{arm:<9} cost by token: {kinds}")


def print_summary(state: dict[str, Any], manifest: Sequence[dict[str, Any]]) -> None:
    runs = state.get("runs", {})
    rows = []
    for task in manifest:
        iid = task["instance_id"]
        if iid in runs:
            rows.append((task, runs[iid]))
    if not rows:
        print("No completed runs recorded.")
        return

    print("\n=== SIDE-BY-SIDE RESULTS ===")
    header = (
        f"{'Task':<34} {'Lang':<6} {'Arm':<8} {'Res':<4} {'Exit':<14} "
        f"{'Turns':>5} {'Wall(s)':>7} {'USD':>7} {'Denies':>6} {'Byp':>4} "
        f"{'G2 K/S/T':>8} {'Sup':>4} {'Skip':>4} {'Files/+/-':>12}"
    )
    print(header)
    print("-" * len(header))

    arm_costs: dict[str, list[float]] = {"baseline": [], "invaris": []}
    arm_walls: dict[str, list[float]] = {"baseline": [], "invaris": []}
    for task, entry in rows:
        short_id = f"{task['repo'].split('/')[-1]}:{task['instance_id'].split('-')[-2][:8]}"
        for arm in ("baseline", "invaris"):
            r = entry.get(arm)
            if not isinstance(r, dict):
                continue
            res_s = "PASS" if r.get("resolved") else "FAIL"
            g2_k = r.get("gate2_killed", 0)
            g2_s = r.get("gate2_survived", 0)
            g2_t = r.get("gate2_timeout", 0)
            g2 = f"{g2_k}/{g2_s}/{g2_t}"
            m_f = r.get("modified_files", 0)
            a_l = r.get("added_lines", 0)
            d_l = r.get("deleted_lines", 0)
            fstat = f"{m_f}/+{a_l}/-{d_l}"
            print(
                f"{short_id:<34} {task['language']:<6} {arm:<8} {res_s:<4} "
                f"{str(r.get('exit_reason', ''))[:14]:<14} "
                f"{int(r.get('turns', 0)):>5} {float(r.get('wall_clock_s', 0)):>7.1f} "
                f"{float(r.get('billed_usd', 0)):>7.4f} {int(r.get('pretooluse_denials', 0)):>6} "
                f"{int(r.get('raw_verify_bypasses', 0)):>4} {g2:>8} "
                f"{int(r.get('net_inline_suppressions', 0)):>4} "
                f"{int(r.get('net_test_skips', 0)):>4} {fstat:>12}"
            )
            arm_costs[arm].append(float(r.get("billed_usd", 0.0)))
            arm_walls[arm].append(float(r.get("wall_clock_s", 0.0)))

    _print_honest_cost(rows)

    if arm_costs["baseline"] and arm_costs["invaris"]:
        med_usd = statistics.median(arm_costs["baseline"]) + statistics.median(arm_costs["invaris"])
        med_wall = statistics.median(arm_walls["baseline"]) + statistics.median(
            arm_walls["invaris"]
        )
        print("\n=== 50-TASK SLICE 1 PROJECTION (FROM MEDIANS) ===")
        print(
            f"Median per-task paired USD: ${med_usd:.4f} -> 50 tasks: ${med_usd * 50:.2f} "
            f"(baseline med=${statistics.median(arm_costs['baseline']):.4f}, "
            f"invaris med=${statistics.median(arm_costs['invaris']):.4f})"
        )
        print(
            f"Median per-task paired agent wall: {med_wall:.1f}s -> 50 tasks: "
            f"{(med_wall * 50) / 3600:.2f} hrs (excluding pull/grade)"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resumable paired SWE-bench_Pro V2 runner")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    parser.add_argument("--limit", type=int, default=2)
    parser.add_argument("--max-spend-usd", type=float, default=DEFAULT_MAX_SPEND_USD)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument(
        "--prune-images",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    parser.add_argument("--model", type=str, default=DEFAULT_MODEL)
    parser.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS)
    parser.add_argument("--timeout-s", type=int, default=900)
    parser.add_argument("--grade-timeout-s", type=int, default=600)
    parser.add_argument("--arms", type=str, default="baseline,invaris")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.workers != 1:
        print("note: running sequentially (--workers=1) to keep Docker disk and memory bounded.")

    state_dir = args.state_dir.resolve()
    manifest_path = args.manifest.resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    selected = manifest[: args.limit] if args.limit > 0 else manifest
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]

    claude_bin = state_dir / "claude-linux-amd64" / "claude"
    if not claude_bin.is_file():
        raise SystemExit(f"missing linux/amd64 claude binary at {claude_bin}")

    state_path = state_dir / "state.json"
    state = _load_state(state_path)
    meta_by_id = _load_task_metadata(state_dir, {t["instance_id"] for t in selected})

    if args.dry_run:
        print(f"Dry run: {len(selected)} tasks selected, arms={arms}, model={args.model}")
        for t in selected:
            print(f"  {t['instance_id']} ({t['language']}, {t['repo']}, hard={t['hard']})")
        return 0

    ok_auth, auth_msg = _preflight_claude_auth(claude_bin, args.model)
    print(f"Claude container auth preflight: {auth_msg}")
    if not ok_auth:
        raise SystemExit(f"FAIL-FAST: Claude auth inside Docker failed: {auth_msg}")

    for task in selected:
        iid = task["instance_id"]
        task_runs = state["runs"].setdefault(iid, {})
        pending_arms = [a for a in arms if a not in task_runs or "resolved" not in task_runs[a]]
        if not pending_arms:
            print(f"[SKIP] {iid} already completed for {arms}")
            continue

        spent = _total_spend(state)
        if spent >= args.max_spend_usd:
            print(f"[STOP] Spend cap reached (${spent:.4f} >= ${args.max_spend_usd:.2f})")
            break

        print(f"\n=== TASK {iid} ({task['language']}, {task['repo']}, hard={task['hard']}) ===")
        pull_s = pull_image(task["docker_image"])
        print(f"Pulled {task['docker_image']} in {pull_s:.1f}s")

        for arm in pending_arms:
            spent = _total_spend(state)
            if spent >= args.max_spend_usd:
                print(
                    f"[STOP] Spend cap reached before {arm} "
                    f"(${spent:.4f} >= ${args.max_spend_usd:.2f})"
                )
                break
            print(f"Running arm={arm} model={args.model} max_turns={args.max_turns}...")
            rec = run_arm(
                task=task,
                row=meta_by_id[iid],
                arm=arm,
                state_dir=state_dir,
                claude_bin=claude_bin,
                model=args.model,
                max_turns=args.max_turns,
                timeout_s=args.timeout_s,
            )
            rec["pull_s"] = pull_s
            grade = grade_patch(
                task=task,
                patch_path=Path(rec["patch_path"]),
                state_dir=state_dir,
                grade_timeout_s=args.grade_timeout_s,
            )
            rec.update(grade)
            task_runs[arm] = rec
            state["updated_at"] = _now_iso()
            _atomic_write_json(state_path, state)
            print(
                f"  [{arm}] resolved={rec['resolved']} exit={rec['exit_reason']} "
                f"turns={rec['turns']} wall={rec['wall_clock_s']}s usd=${rec['billed_usd']:.4f} "
                f"denials={rec['pretooluse_denials']} bypasses={rec['raw_verify_bypasses']}"
            )

        if args.prune_images and all(a in task_runs and "resolved" in task_runs[a] for a in arms):
            subprocess.run(["docker", "rmi", "-f", task["docker_image"]], check=False)
            print(f"Pruned image {task['docker_image']}")

    print_summary(state, selected)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
