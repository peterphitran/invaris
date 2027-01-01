from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from invaris.cli import main as cli_main
from invaris.contract import load_contract
from invaris.languages.ts_coverage import parse_junit_results_xml, parse_test_results_json
from invaris.languages.typescript_adapter import TypeScriptLanguageRunner
from invaris.verdict import FAIL, AssertionDiff, AssertionValues, Finding
from test_v2_0_typescript_adapter import (
    MATH_PATH,
    MATH_TEST_PATH,
    Rig,
    change,
    contract_with,
    gate1_snapshot,
    install_bin,
    make_rig,
    run_funnel,
    snapshot_for,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
BUN_STDERR = FIXTURES / "bun-1.4-test-failure.stderr.txt"
BUN_JUNIT = FIXTURES / "bun-1.4-test-failure.junit.xml"
TEST_PATH = "web/context.test.ts"
GATE1_LOG = "typescript.gate1.log"
DESCRIBE = "buildConversationContext"
NESTED_DESCRIBE = 'with a $0 budget (it\'s "empty")'
TEST_SOURCE = (
    'import { describe, expect, test } from "bun:test";\n'
    "\n"
    'describe("buildConversationContext", () => {\n'
    '  test("drops the oldest chat first when over budget", () => {\n'
    '    expect(["b", "c"]).toEqual(["a", "b", "c"]);\n'
    "  });\n"
    '  test("counts tokens", () => {\n'
    "    expect(3).toBe(4);\n"
    "  });\n"
    '  describe("with a $0 budget (it\'s \\"empty\\")", () => {\n'
    '    test("throws [plainly]?", () => {\n'
    '      throw new Error("boom went the thing");\n'
    "    });\n"
    "  });\n"
    "});\n"
)

MOCK_BUN = """#!__PYTHON__
import json, os, sys
STATE = __STATE__
args = sys.argv[1:]
if "--version" in args:
    print("1.4.5")
    sys.exit(0)
with open(os.path.join(STATE, "bun.calls"), "a") as fh:
    fh.write(json.dumps(args) + "\\n")
with open(os.path.join(STATE, "bun.ci"), "w") as fh:
    fh.write(os.environ.get("CI", ""))
fixtures = json.load(open(os.path.join(STATE, "bun.json")))
for arg in args:
    if arg.startswith("--reporter-outfile="):
        with open(arg.split("=", 1)[1], "w") as out:
            out.write(open(fixtures["junit"]).read())
sys.stdout.write("bun test v1.4.5 (a7733435c)\\n")
sys.stderr.write(open(fixtures["stderr"]).read().replace("__ROOT__", os.getcwd()))
sys.exit(1)
"""


def _bun_rig(tmp_path: Path) -> Rig:
    rig = make_rig(tmp_path, runner_name="bun", deps='{"scripts": {"test": "bun test"}}\n')
    install_bin(rig.repo, "bun", MOCK_BUN, rig.state)
    (rig.state / "bun.json").write_text(
        json.dumps({"junit": str(BUN_JUNIT), "stderr": str(BUN_STDERR)}), encoding="utf-8"
    )
    (rig.repo / TEST_PATH).write_text(TEST_SOURCE, encoding="utf-8")
    return rig


def _bun_calls(rig: Rig) -> list[list[str]]:
    path = rig.state / "bun.calls"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _put_bun_on_path(rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bun-bin"
    bin_dir.mkdir()
    (rig.repo / "node_modules" / ".bin" / "bun").rename(bin_dir / "bun")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_bun_test_run_keeps_the_runner_output(tmp_path: Path) -> None:
    rig = _bun_rig(tmp_path)
    snapshot = snapshot_for(rig.repo, change(TEST_PATH, TEST_SOURCE))

    outcome = TypeScriptLanguageRunner().run_tests_with_coverage(
        snapshot, load_contract(rig.repo), [TEST_PATH]
    )

    assert outcome.failed_tests == 3
    assert "bun test v1.4.5" in outcome.raw_output
    assert "Expected: 4\nReceived: 3\n" in outcome.raw_output
    assert "(fail) buildConversationContext > counts tokens" in outcome.raw_output


def _failed_bun_verdict(rig: Rig) -> dict:
    verdict = run_funnel(rig, 1)
    assert verdict["verdict"] == FAIL, verdict
    return verdict


def _finding(verdict: dict, test_name: str) -> dict:
    return next(f for f in verdict["findings"] if test_name in f["summary"])


def test_failed_bun_run_log_is_a_run_artifact(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _bun_rig(tmp_path)
    verdict = _failed_bun_verdict(rig)
    run_id = verdict["run_id"]
    capsys.readouterr()

    rc = cli_main(
        [
            "query",
            "raw_log_slice",
            "--repo",
            str(rig.repo),
            "--run-id",
            run_id,
            "--artifact",
            GATE1_LOG,
            "--pattern",
            "^(Expected|Received):",
        ]
    )
    query = capsys.readouterr()
    assert rc == 0, query.err
    sliced = json.loads(query.out)
    finding = _finding(verdict, "counts tokens")
    repro_rc = cli_main(["repro", run_id, finding["id"], "--repo", str(rig.repo)])
    repro_out = capsys.readouterr().out

    assert [line.split(": ", 1)[1] for line in sliced["content"].splitlines()] == [
        "Expected: 4",
        "Received: 3",
    ]
    assert repro_rc == 0
    assert GATE1_LOG in repro_out


def test_bun_junit_names_nested_tests_from_the_outer_describe_in(tmp_path: Path) -> None:
    results = parse_junit_results_xml(BUN_JUNIT.read_text(encoding="utf-8"), tmp_path)

    assert results.failing_tests == [
        f"{TEST_PATH}::{DESCRIBE} > drops the oldest chat first when over budget",
        f"{TEST_PATH}::{DESCRIBE} > counts tokens",
        f"{TEST_PATH}::{DESCRIBE} > {NESTED_DESCRIBE} > throws [plainly]?",
    ]
    assert results.findings[2].summary == (
        f"{DESCRIBE} > {NESTED_DESCRIBE} > throws [plainly]?: boom went the thing"
    )


def test_bun_sample_tests_use_the_full_name_bun_filters_on(tmp_path: Path) -> None:
    results = parse_junit_results_xml(BUN_JUNIT.read_text(encoding="utf-8"), tmp_path)

    assert [f.sample_tests for f in results.findings] == [
        [f"{TEST_PATH}::{DESCRIBE} drops the oldest chat first when over budget"],
        [f"{TEST_PATH}::{DESCRIBE} counts tokens"],
        [f"{TEST_PATH}::{DESCRIBE} {NESTED_DESCRIBE} throws [plainly]?"],
    ]


def test_bun_test_failures_record_a_command_that_reruns_one_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _bun_rig(tmp_path)
    _put_bun_on_path(rig, tmp_path, monkeypatch)
    snapshot = snapshot_for(rig.repo, change(TEST_PATH, TEST_SOURCE))

    outcome = TypeScriptLanguageRunner().run_tests_with_coverage(
        snapshot, load_contract(rig.repo), [TEST_PATH]
    )

    assert [f.minimal_cmd for f in outcome.findings] == [
        "CI=true bun test web/context.test.ts -t "
        "'^buildConversationContext drops the oldest chat first when over budget$'",
        "CI=true bun test web/context.test.ts -t '^buildConversationContext counts tokens$'",
        "CI=true bun test web/context.test.ts -t "
        "'^buildConversationContext with a \\$0 budget \\(it'\"'\"'s \"empty\"\\) "
        "throws \\[plainly\\]\\?$'",
    ]


def test_vitest_and_jest_failures_record_a_command_that_reruns_one_test(
    tmp_path: Path,
) -> None:
    failing = f"// mock-assert: {MATH_PATH} :: impossible text\n"
    vitest = make_rig(tmp_path / "vitest")
    vitest.write_patch(asserts=failing)
    jest = make_rig(
        tmp_path / "jest", runner_name="jest", deps='{"devDependencies": {"jest": "^29"}}'
    )
    jest.write_patch(asserts=failing)
    jest_contract = contract_with('test = ["jest", "--silent"]')
    runner = TypeScriptLanguageRunner()

    vitest_run = runner.run_tests_with_coverage(
        gate1_snapshot(vitest), contract_with(), [MATH_TEST_PATH]
    )
    jest_run = runner.run_tests_with_coverage(gate1_snapshot(jest), jest_contract, [MATH_TEST_PATH])

    pattern = "'^web/math\\.test\\.ts case 0$'"
    assert [f.minimal_cmd for f in vitest_run.findings] == [
        f"CI=true node_modules/.bin/vitest run web/math.test.ts -t {pattern}"
    ]
    assert [f.minimal_cmd for f in jest_run.findings] == [
        f"CI=true node_modules/.bin/jest --silent --runTestsByPath web/math.test.ts -t {pattern}"
    ]


def test_repro_runs_a_failed_bun_test_with_ci_set_as_gate1_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CI", raising=False)
    rig = _bun_rig(tmp_path)
    _put_bun_on_path(rig, tmp_path, monkeypatch)
    verdict = _failed_bun_verdict(rig)
    finding = _finding(verdict, "counts tokens")
    (rig.state / "bun.ci").unlink()

    cli_main(["repro", verdict["run_id"], finding["id"], "--repo", str(rig.repo), "--exec"])

    assert (rig.state / "bun.ci").read_text(encoding="utf-8") == "true"


def test_repro_shows_and_runs_the_command_for_one_failed_bun_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _bun_rig(tmp_path)
    _put_bun_on_path(rig, tmp_path, monkeypatch)
    verdict = _failed_bun_verdict(rig)
    run_id = verdict["run_id"]
    finding = _finding(verdict, "counts tokens")
    capsys.readouterr()

    shown_rc = cli_main(["repro", run_id, finding["id"], "--repo", str(rig.repo)])
    shown = capsys.readouterr().out
    ran_rc = cli_main(["repro", run_id, finding["id"], "--repo", str(rig.repo), "--exec"])
    ran = capsys.readouterr()

    assert shown_rc == 0
    assert (
        "  command:  CI=true bun test web/context.test.ts "
        "-t '^buildConversationContext counts tokens$'\n" in shown
    )
    assert (
        f"  log:      invaris query raw_log_slice --run-id {run_id} --artifact {GATE1_LOG}\n"
        in shown
    )
    assert ran_rc == 1, ran.err
    assert _bun_calls(rig)[-1] == [
        "test",
        TEST_PATH,
        "-t",
        "^buildConversationContext counts tokens$",
    ]
    assert "Expected: 4" in ran.err


def test_bun_failures_carry_expected_and_received_values(tmp_path: Path) -> None:
    results = parse_junit_results_xml(BUN_JUNIT.read_text(encoding="utf-8"), tmp_path)
    to_equal, to_be, thrown = results.findings

    assert to_be.summary == (
        f"{DESCRIBE} > counts tokens: expect(received).toBe(expected); expected 4, received 3"
    )
    assert to_be.assertion == AssertionValues(expected="4", received="3")
    assert to_equal.summary == (
        f"{DESCRIBE} > drops the oldest chat first when over budget: "
        'expect(received).toEqual(expected); diff (- expected, + received): - "a",'
    )
    assert to_equal.assertion == AssertionDiff('@@ -1,3 +1,2 @@\n  [\n-   "a",\n    "b",')
    assert thrown.summary == (
        f"{DESCRIBE} > {NESTED_DESCRIBE} > throws [plainly]?: boom went the thing"
    )
    assert thrown.assertion is None


def _json_results(tmp_path: Path, message: str) -> str:
    return json.dumps(
        {
            "testResults": [
                {
                    "name": str(tmp_path / "web" / "a.test.ts"),
                    "status": "failed",
                    "assertionResults": [
                        {
                            "fullName": "tokens counts",
                            "status": "failed",
                            "failureMessages": [message],
                        }
                    ],
                }
            ]
        }
    )


def test_json_failures_carry_values_only_when_the_message_lists_them(tmp_path: Path) -> None:
    jest_message = (
        "Error: expect(received).toEqual(expected) // deep equality\n\n"
        'Expected: {"a": 1, "b": "x"}\n'
        'Received: {"a": 2, "b": "x"}\n'
        "    at Object.<anonymous> (/repo/web/a.test.ts:8:15)"
    )
    vitest_message = (
        "AssertionError: expected 3 to be 4 // Object.is equality\n"
        "    at native\n"
        "    at /repo/web/a.test.ts:8:15"
    )
    long_value = "x" * 5000
    long_message = f"expect(received).toBe(expected)\n\nExpected: {long_value}\nReceived: 1\n"

    jest = parse_test_results_json(_json_results(tmp_path, jest_message), tmp_path)
    vitest = parse_test_results_json(_json_results(tmp_path, vitest_message), tmp_path)
    long = parse_test_results_json(_json_results(tmp_path, long_message), tmp_path)

    assert jest.findings[0].summary == (
        "tokens counts: Error: expect(received).toEqual(expected) // deep equality; "
        'expected {"a": 1, "b": "x"}, received {"a": 2, "b": "x"}'
    )
    assert jest.findings[0].assertion == AssertionValues(
        expected='{"a": 1, "b": "x"}', received='{"a": 2, "b": "x"}'
    )
    assert vitest.findings[0].summary == (
        "tokens counts: AssertionError: expected 3 to be 4 // Object.is equality"
    )
    assert vitest.findings[0].assertion is None
    assert long.findings[0].assertion == AssertionValues(expected=long_value[:4000], received="1")
    assert long.findings[0].summary == (
        f"tokens counts: expect(received).toBe(expected); expected {'x' * 77}..., received 1"
    )


def test_finding_detail_shows_the_expected_and_received_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _bun_rig(tmp_path)
    verdict = _failed_bun_verdict(rig)
    finding = _finding(verdict, "counts tokens")
    capsys.readouterr()

    rc = cli_main(
        [
            "query",
            "finding_detail",
            "--repo",
            str(rig.repo),
            "--run-id",
            verdict["run_id"],
            "--finding-id",
            finding["id"],
        ]
    )
    query = capsys.readouterr()

    assert rc == 0, query.err
    metadata = json.loads(query.out)["metadata"]
    assert (metadata.get("expected"), metadata.get("received")) == ("4", "3")
    assert finding["summary"].endswith("; expected 4, received 3")


def test_root_cause_hash_ignores_the_values_a_failure_prints(tmp_path: Path) -> None:
    junit = BUN_JUNIT.read_text(encoding="utf-8")
    later = junit.replace("Received: 3", "Received: 1767225600000").replace(
        "-   &quot;a&quot;,", "-   &quot;z&quot;,"
    )

    first = parse_junit_results_xml(junit, tmp_path).findings
    second = parse_junit_results_xml(later, tmp_path).findings

    assert [f.summary for f in first] != [f.summary for f in second]
    assert [f.root_cause_hash for f in first] == [f.root_cause_hash for f in second]


def test_cached_findings_load_with_or_without_assertion_values() -> None:
    finding = Finding(
        gate=1,
        kind="test_failure",
        attribution="patch_introduced",
        location=TEST_PATH,
        rule="test_failure",
        summary="counts tokens: expect(received).toBe(expected)",
        assertion=AssertionValues(expected="4", received="3"),
    )
    older = finding.to_cache_dict()
    del older["assertion"]

    assert Finding.from_cache_dict(finding.to_cache_dict()) == finding
    assert Finding.from_cache_dict(older).assertion is None
