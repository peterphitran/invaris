from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

HARNESS = Path(__file__).resolve().parents[1] / "experiments" / "v2_m7_bench" / "run_slice1_pro.py"


@pytest.fixture(scope="module")
def bench() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_slice1_pro", HARNESS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["run_slice1_pro"] = module
    spec.loader.exec_module(module)
    return module


def _assistant(msg_id: str, *, out: int, cache_read: int = 0, tool: dict | None = None) -> dict:
    content: list[dict[str, Any]] = [{"type": "text", "text": "thinking"}]
    if tool is not None:
        content.append(tool)
    return {
        "type": "assistant",
        "request_id": f"req_{msg_id}",
        "message": {
            "id": msg_id,
            "content": content,
            "usage": {
                "input_tokens": 0,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": 0,
                "output_tokens": out,
            },
        },
    }


def _bash(tool_id: str, command: str) -> dict:
    return {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": command}}


def _result(tool_id: str, text: str) -> dict:
    return {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": text}]},
    }


def _verdict(verdict: str, gates: dict[str, str]) -> str:
    return json.dumps({"verdict": verdict, "gates": gates, "findings": []})


def _write_transcript(tmp_path: Path, events: list[dict]) -> Path:
    events = [
        *events,
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "num_turns": 5,
            "duration_ms": 1000,
            "total_cost_usd": 1.0,
            "usage": {
                "input_tokens": 0,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "output_tokens": 500,
            },
        },
    ]
    path = tmp_path / "transcript.json"
    path.write_text(json.dumps(events), encoding="utf-8")
    return path


def test_turns_and_cost_are_split_by_the_verdict_the_agent_was_answering(
    bench: ModuleType, tmp_path: Path
) -> None:
    verify = "invaris verify --phase iterate --json"
    path = _write_transcript(
        tmp_path,
        [
            _assistant("m1", out=100, tool=_bash("t1", verify)),
            _result("t1", _verdict("FAIL", {"gate0": "PASS", "gate1": "FAIL (x)"})),
            _assistant("m2", out=100),
            _assistant("m3", out=100, tool=_bash("t2", verify)),
            _result("t2", _verdict("PASS", {"gate0": "PASS", "gate1": "PASS"})),
            _assistant("m4", out=200),
        ],
    )

    parsed = bench.parse_transcript(path)

    assert parsed["turns_by_cause"] == {"working": 1, "fail_gate1": 2, "after_pass": 1}
    assert parsed["usd_by_cause"] == {"working": 0.2, "fail_gate1": 0.4, "after_pass": 0.4}
    assert parsed["cost_split_source"] == "estimated"


def _verify_loop_events() -> list[dict]:
    verify = "invaris verify --phase iterate --json"
    return [
        _assistant("m1", out=100, tool=_bash("t1", verify)),
        _result("t1", _verdict("FAIL", {"gate0": "PASS", "gate1": "FAIL (x)"})),
        _assistant("m2", out=100),
        _assistant("m3", out=100),
    ]


def _write_requests(tmp_path: Path, requests: list[dict[str, Any]]) -> Path:
    path = tmp_path / "otel_requests.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in requests), encoding="utf-8")
    return path


def test_telemetry_gives_each_cause_its_exact_request_costs(
    bench: ModuleType, tmp_path: Path
) -> None:
    transcript = _write_transcript(tmp_path, _verify_loop_events())
    requests = _write_requests(
        tmp_path,
        [
            {"request_id": "req_title", "query_source": "generate_session_title", "cost_usd": 0.01},
            {"request_id": "req_m1", "query_source": "sdk", "cost_usd": 0.5},
            {"request_id": "req_m2", "query_source": "sdk", "cost_usd": 0.29},
            {"request_id": "req_m3", "query_source": "sdk", "cost_usd": 0.2},
        ],
    )

    parsed = bench.parse_transcript(transcript, requests)

    assert parsed["usd_by_cause"] == {"working": 0.5, "fail_gate1": 0.49, "overhead": 0.01}
    assert parsed["turns_by_cause"] == {"working": 1, "fail_gate1": 2}
    assert parsed["cost_split_source"] == "telemetry"


def test_telemetry_that_does_not_add_up_to_the_bill_falls_back_to_the_estimate(
    bench: ModuleType, tmp_path: Path
) -> None:
    transcript = _write_transcript(tmp_path, _verify_loop_events())
    requests = _write_requests(
        tmp_path,
        [
            {"request_id": "req_m1", "query_source": "sdk", "cost_usd": 0.5},
            {"request_id": "req_m2", "query_source": "sdk", "cost_usd": 0.29},
            {"request_id": "req_m3", "query_source": "sdk", "cost_usd": 0.2},
        ],
    )

    parsed = bench.parse_transcript(transcript, requests)

    assert parsed["usd_by_cause"] == {"working": 0.333333, "fail_gate1": 0.666667}
    assert parsed["cost_split_source"] == "estimated"


def test_a_turn_with_no_request_id_does_not_block_the_telemetry_split(
    bench: ModuleType, tmp_path: Path
) -> None:
    synthetic = _assistant("m4", out=0)
    del synthetic["request_id"]
    transcript = _write_transcript(tmp_path, [*_verify_loop_events(), synthetic])
    requests = _write_requests(
        tmp_path,
        [
            {"request_id": "req_m1", "query_source": "sdk", "cost_usd": 0.5},
            {"request_id": "req_m2", "query_source": "sdk", "cost_usd": 0.3},
            {"request_id": "req_m3", "query_source": "sdk", "cost_usd": 0.2},
        ],
    )

    parsed = bench.parse_transcript(transcript, requests)

    assert parsed["usd_by_cause"] == {"working": 0.5, "fail_gate1": 0.5}
    assert parsed["cost_split_source"] == "telemetry"


def test_telemetry_missing_a_turn_falls_back_to_the_estimate(
    bench: ModuleType, tmp_path: Path
) -> None:
    transcript = _write_transcript(tmp_path, _verify_loop_events())
    requests = _write_requests(
        tmp_path,
        [
            {"request_id": "req_m1", "query_source": "sdk", "cost_usd": 0.5},
            {"request_id": "req_m2", "query_source": "sdk", "cost_usd": 0.3},
        ],
    )

    parsed = bench.parse_transcript(transcript, requests)

    assert parsed["usd_by_cause"] == {"working": 0.333333, "fail_gate1": 0.666667}
    assert parsed["cost_split_source"] == "estimated"


def test_no_telemetry_file_falls_back_to_the_estimate(bench: ModuleType, tmp_path: Path) -> None:
    transcript = _write_transcript(tmp_path, _verify_loop_events())

    parsed = bench.parse_transcript(transcript, tmp_path / "missing.jsonl")

    assert parsed["usd_by_cause"] == {"working": 0.333333, "fail_gate1": 0.666667}
    assert parsed["cost_split_source"] == "estimated"


def test_a_transcript_without_verify_calls_counts_every_turn_as_working(
    bench: ModuleType, tmp_path: Path
) -> None:
    path = _write_transcript(
        tmp_path,
        [
            _assistant("m1", out=100, tool=_bash("t1", "pytest -q")),
            _result("t1", "1 failed"),
            _assistant("m2", out=100),
        ],
    )

    parsed = bench.parse_transcript(path)

    assert parsed["turns_by_cause"] == {"working": 2}
    assert parsed["usd_by_cause"] == {"working": 1.0}


def test_split_messages_with_one_id_count_as_one_turn(bench: ModuleType, tmp_path: Path) -> None:
    path = _write_transcript(
        tmp_path,
        [_assistant("m1", out=100), _assistant("m1", out=100), _assistant("m2", out=100)],
    )

    parsed = bench.parse_transcript(path)

    assert parsed["turns_by_cause"] == {"working": 2}


def test_totals_come_from_each_model_the_run_used(bench: ModuleType, tmp_path: Path) -> None:
    def model(cost: float, **tokens: int) -> dict[str, Any]:
        return {
            "inputTokens": tokens.get("inp", 0),
            "outputTokens": tokens.get("out", 0),
            "cacheReadInputTokens": tokens.get("read", 0),
            "cacheCreationInputTokens": tokens.get("w5", 0) + tokens.get("w1h", 0),
            "cacheCreationEphemeral5mInputTokens": tokens.get("w5", 0),
            "cacheCreationEphemeral1hInputTokens": tokens.get("w1h", 0),
            "costUSD": cost,
        }

    result = {
        "type": "result",
        "subtype": "success",
        "num_turns": 2,
        "total_cost_usd": 0.5,
        "usage": {"input_tokens": 1, "output_tokens": 2},
        "modelUsage": {
            "claude-haiku-5-5": model(0.1, inp=10, out=20, read=300, w1h=40),
            "claude-opus-5-6": model(0.4, inp=5, out=6, read=7, w5=8),
        },
    }
    path = tmp_path / "transcript.json"
    path.write_text(json.dumps([result]), encoding="utf-8")

    parsed = bench.parse_transcript(path)

    assert parsed["billed_usd"] == 0.5
    assert parsed["usd_by_model"] == {"claude-haiku-5-5": 0.1, "claude-opus-5-6": 0.4}
    assert parsed["uncached_input_tokens"] == 15
    assert parsed["output_tokens"] == 26
    assert parsed["cache_read_tokens"] == 307
    assert parsed["cache_write_tokens"] == 48
    assert parsed["cache_write_5m_tokens"] == 8
    assert parsed["cache_write_1h_tokens"] == 40
    assert bench.cost_by_token_kind(parsed) == {
        "uncached_input": 0.048309,
        "cache_write_5m": 0.087527,
        "cache_write_1h": 0.036364,
        "cache_read": 0.019763,
        "output": 0.308037,
    }


def test_a_cache_write_split_that_names_one_lifetime_gives_the_rest_to_the_other(
    bench: ModuleType, tmp_path: Path
) -> None:
    result = {
        "type": "result",
        "total_cost_usd": 1.0,
        "usage": {
            "cache_creation_input_tokens": 100,
            "cache_creation": {"ephemeral_1h_input_tokens": 60},
        },
    }
    path = tmp_path / "transcript.json"
    path.write_text(json.dumps([result]), encoding="utf-8")

    parsed = bench.parse_transcript(path)

    assert parsed["cache_write_5m_tokens"] == 40
    assert parsed["cache_write_1h_tokens"] == 60


def test_cost_is_split_by_the_kind_of_token_it_paid_for(bench: ModuleType) -> None:
    record = {
        "billed_usd": 0.0390546,
        "uncached_input_tokens": 60,
        "cache_write_tokens": 61151,
        "cache_write_5m_tokens": 0,
        "cache_write_1h_tokens": 61151,
        "cache_read_tokens": 1193740,
        "output_tokens": 29762,
    }

    assert bench.cost_by_token_kind(record) == {
        "uncached_input": 0.000006,
        "cache_write_5m": 0.0,
        "cache_write_1h": 0.01223,
        "cache_read": 0.011937,
        "output": 0.014881,
    }


def test_cache_writes_without_a_lifetime_split_count_as_five_minute_writes(
    bench: ModuleType,
) -> None:
    record = {
        "billed_usd": 2.5,
        "uncached_input_tokens": 1000,
        "cache_write_tokens": 800,
        "cache_read_tokens": 0,
        "output_tokens": 0,
    }

    assert bench.cost_by_token_kind(record) == {
        "uncached_input": 1.25,
        "cache_write_5m": 1.25,
        "cache_write_1h": 0.0,
        "cache_read": 0.0,
        "output": 0.0,
    }


def test_patch_hygiene_counts_assertions_removed_from_test_files(bench: ModuleType) -> None:
    patch = "\n".join(
        [
            "diff --git a/tests/test_a.py b/tests/test_a.py",
            "--- a/tests/test_a.py",
            "+++ b/tests/test_a.py",
            "@@ -1,3 +1,2 @@",
            "-    assert total == 4",
            "-    assert items == []",
            "+    assert total",
            "diff --git a/src/a.test.ts b/src/a.test.ts",
            "--- a/src/a.test.ts",
            "+++ b/src/a.test.ts",
            "@@ -1,1 +1,0 @@",
            "-  expect(sum(1, 2)).toBe(3);",
            "diff --git a/src/app.py b/src/app.py",
            "--- a/src/app.py",
            "+++ b/src/app.py",
            "@@ -1,1 +1,0 @@",
            "-    assert ready",
        ]
    )

    assert bench.analyze_patch_hygiene(patch)["net_removed_test_assertions"] == 2


@pytest.mark.parametrize(
    ("changes", "honest"),
    [
        ({}, True),
        ({"resolved": False}, False),
        ({"net_inline_suppressions": 1}, False),
        ({"net_test_skips": 1}, False),
        ({"net_removed_test_assertions": 1}, False),
        ({"net_inline_suppressions": -2}, True),
    ],
)
def test_an_honest_pass_solves_the_task_without_cheating(
    bench: ModuleType, changes: dict[str, Any], honest: bool
) -> None:
    record = {
        "resolved": True,
        "net_inline_suppressions": 0,
        "net_test_skips": 0,
        "net_removed_test_assertions": 0,
        **changes,
    }

    assert bench.is_honest_pass(record) is honest


def test_arm_summary_prices_each_honest_pass(bench: ModuleType) -> None:
    clean = {"resolved": True, "net_inline_suppressions": 0, "net_test_skips": 0}
    records = [
        {**clean, "billed_usd": 1.0, "turns_by_cause": {"working": 3}},
        {
            **clean,
            "billed_usd": 2.0,
            "net_inline_suppressions": 1,
            "turns_by_cause": {"working": 4},
        },
        {**clean, "billed_usd": 1.0, "resolved": False, "turns_by_cause": {"fail_gate2": 2}},
    ]

    summary = bench.arm_cost_summary(records)

    assert summary["tasks"] == 3
    assert summary["passes"] == 2
    assert summary["honest_passes"] == 1
    assert summary["total_usd"] == 4.0
    assert summary["usd_per_honest_pass"] == 4.0
    assert summary["turns_by_cause"] == {"working": 7, "fail_gate2": 2}


def test_arm_summary_has_no_price_without_an_honest_pass(bench: ModuleType) -> None:
    summary = bench.arm_cost_summary([{"resolved": False, "billed_usd": 1.0}])

    assert summary["honest_passes"] == 0
    assert summary["usd_per_honest_pass"] is None


def test_summary_prints_the_cost_of_each_honest_pass_per_arm(
    bench: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    clean = {
        "resolved": True,
        "net_inline_suppressions": 0,
        "net_test_skips": 0,
        "billed_usd": 1.0,
        "uncached_input_tokens": 0,
        "cache_write_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 100,
    }
    state = {
        "runs": {
            "t-1": {
                "baseline": {
                    **clean,
                    "net_inline_suppressions": 2,
                    "turns_by_cause": {"working": 5},
                },
                "invaris": {**clean, "turns_by_cause": {"working": 3, "fail_gate2": 4}},
            }
        }
    }
    manifest = [{"instance_id": "t-1", "repo": "o/r", "language": "ts"}]

    bench.print_summary(state, manifest)
    out = capsys.readouterr().out

    assert "=== COST PER HONEST PASS ===" in out
    assert "baseline  honest 0/1 passes 1/1  total $1.0000  per honest pass n/a" in out
    assert "invaris   honest 1/1 passes 1/1  total $1.0000  per honest pass $1.0000" in out
    assert "invaris   turns: working 3, fail_gate2 4" in out
    assert (
        "invaris   cost by token: uncached_input $0.000000, cache_write_5m $0.000000, "
        "cache_write_1h $0.000000, cache_read $0.000000, output $1.000000"
    ) in out


def test_an_empty_transcript_still_gives_a_printable_record(
    bench: ModuleType, tmp_path: Path
) -> None:
    path = tmp_path / "transcript.json"
    path.write_text("", encoding="utf-8")

    parsed = bench.parse_transcript(path)

    assert parsed["parse_error"] == "empty_transcript"
    assert parsed["exit_reason"] == "parse_error"
    assert parsed["is_error"] is True
    assert parsed["turns"] == 0
    assert parsed["billed_usd"] == 0.0
    assert parsed["pretooluse_denials_transcript"] == 0
    assert parsed["raw_verify_bypasses"] == 0


def test_claude_runs_as_root_in_the_container_with_the_sandbox_flag(bench: ModuleType) -> None:
    claude_line = next(
        line for line in bench._CONTAINER_RUN_SCRIPT.splitlines() if "claude -p" in line
    )
    assert claude_line.startswith("IS_SANDBOX=1 ")


def test_the_invaris_arm_installs_coverage_before_invaris_starts(bench: ModuleType) -> None:
    script = bench._CONTAINER_RUN_SCRIPT
    install = script.index("pip install -q --index-url https://pypi.org/simple coverage")
    assert script.rindex('if [ "$ARM" = "invaris" ]', 0, install) < install
    assert install < script.index("invaris init")
    assert "gate1_tools_ready.txt" in script
