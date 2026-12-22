from __future__ import annotations

from pathlib import Path

import pytest

from _helpers import git, run_cli_json
from invaris.cli import main as cli_main
from invaris.contract import load_contract
from invaris.languages.ts_diagnostics import parse_lint_output
from invaris.verdict import INCONCLUSIVE, PASS
from test_v2_0_typescript_adapter import MATH_PATH, Rig, make_rig, run_funnel
from test_v2_1_1_stop_hook_and_non_code import _ts_repo

ENTRY_PATH = "web/entry.ts"
ENTRY_SOURCE = "export function main(): number {\n  return 1;\n}\n"


def _edit_contract(rig: Rig, old: str, new: str) -> None:
    path = rig.repo / ".invaris" / "contract.toml"
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def _commit(repo: Path, *paths: str) -> None:
    git(repo, "add", *paths)
    git(repo, "commit", "-m", "setup")


def test_gate2_says_skipped_when_no_changed_code_is_eligible(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    _edit_contract(rig, 'high = ["web/**"]', "high = []")
    _commit(rig.repo, ".invaris/contract.toml")
    rig.write_patch()

    verdict = run_funnel(rig, 2)

    assert verdict["verdict"] == PASS, verdict
    assert verdict["gates"]["typescript:gate2_diff_mutation"] == "SKIPPED (no eligible changes)"


def test_init_mutates_the_medium_tier_without_blocking_on_survivors(tmp_path: Path) -> None:
    repo = _ts_repo(tmp_path, commit_contract=False)

    gate2 = load_contract(repo).gate2

    assert gate2.mutate_medium is True
    assert gate2.strict_medium_mutation is False


def test_uncovered_file_message_keeps_test_count_and_names_the_low_tier(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    (rig.repo / ENTRY_PATH).write_text(ENTRY_SOURCE, encoding="utf-8")

    verdict = run_funnel(rig, 1)

    assert verdict["verdict"] == INCONCLUSIVE, verdict
    summary = verdict["findings"][0]["summary"]
    assert "2 test(s) passed" in summary
    assert ENTRY_PATH in summary
    assert "[risk_tiers] low" in summary


def test_uncovered_file_in_the_low_tier_passes(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    _edit_contract(rig, 'high = ["web/**"]', f'high = ["{MATH_PATH}"]')
    _edit_contract(rig, 'low = ["scripts/**"', f'low = ["{ENTRY_PATH}", "scripts/**"')
    _commit(rig.repo, ".invaris/contract.toml")
    rig.write_patch()
    (rig.repo / ENTRY_PATH).write_text(ENTRY_SOURCE, encoding="utf-8")

    verdict = run_funnel(rig, 1)

    assert verdict["verdict"] == PASS, verdict


def test_typescript_gate1_reports_tests_run_and_tool_time(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()

    verdict = run_funnel(rig, 1)

    assert verdict["verdict"] == PASS, verdict
    assert "2 test(s) passed" in verdict["gates"]["typescript:gate1_behavior_coverage"]
    assert verdict["telemetry"]["tool_elapsed_ms"] > 0


SKIP_TEST = 'import { describe } from "bun:test";\ndescribe.skipIf(!db)("db", () => {});\n'


def _skip_findings(repo: Path, capsys: pytest.CaptureFixture[str]) -> list[str]:
    _rc, verdict = run_cli_json(
        ["verify", "--repo", str(repo), "--max-gate", "0", "--json"], capsys
    )
    return [f["location"] for f in verdict["findings"] if f["rule"] == "skipped_test"]


def test_skip_brought_in_by_a_merge_is_not_a_new_skip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _ts_repo(tmp_path, commit_contract=True)
    git(repo, "checkout", "-b", "other")
    (repo / "src" / "db.test.ts").write_text(SKIP_TEST, encoding="utf-8")
    _commit(repo, "src/db.test.ts")
    git(repo, "checkout", "-")
    (repo / "src" / "config.ts").write_text("export const port = 2;\n", encoding="utf-8")
    _commit(repo, "src/config.ts")
    git(repo, "merge", "--no-commit", "--no-ff", "other")

    assert _skip_findings(repo, capsys) == []

    git(repo, "merge", "--abort")
    (repo / "src" / "new.test.ts").write_text(SKIP_TEST, encoding="utf-8")
    assert _skip_findings(repo, capsys) == ["src/new.test.ts:2"]


def test_help_does_not_say_python_only(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli_main(["--help"])

    assert "for Python coding agents" not in " ".join(capsys.readouterr().out.split())


BIOME_CHECK = (Path(__file__).parent / "fixtures" / "biome-2.6-check.txt").read_text(
    encoding="utf-8"
)


def test_biome_parser_reads_lint_import_and_format_errors(tmp_path: Path) -> None:
    findings = parse_lint_output("biome", BIOME_CHECK, tmp_path)

    assert findings is not None
    assert [(f.location, f.rule, f.kind) for f in findings] == [
        ("src/bad.ts:1", "assist/source/organizeImports", "format"),
        ("src/bad.ts:4", "lint/suspicious/noDebugger", "lint"),
        ("src/bad.ts:3", "format", "format"),
    ]


def test_biome_format_only_output_is_a_finding_not_a_parse_error(tmp_path: Path) -> None:
    format_only = BIOME_CHECK[BIOME_CHECK.index("src/bad.ts format") :]

    findings = parse_lint_output("biome", format_only, tmp_path)

    assert findings is not None
    assert [(f.location, f.summary) for f in findings] == [
        ("src/bad.ts:3", "× Formatter would have printed the following content:")
    ]
