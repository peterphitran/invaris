from __future__ import annotations

import json
from pathlib import Path

import pytest

from _helpers import git, run_cli_json
from invaris.cli import main as cli_main
from invaris.contract import init_repo, load_contract, parse_contract
from invaris.languages.gate0_generic import scan_integrity
from invaris.languages.ts_diagnostics import parse_lint_output
from invaris.languages.typescript_adapter import TYPESCRIPT_ADAPTER
from invaris.snapshot import capture_snapshot
from invaris.verdict import FAIL, INCONCLUSIVE, PASS
from test_v2_0_typescript_adapter import MATH_PATH, Rig, make_rig, run_funnel
from test_v2_1_1_stop_hook_and_non_code import _guard_stop, _ts_repo, _verify_final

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


def test_file_named_in_the_low_tier_passes_when_a_medium_pattern_also_covers_it(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path)
    _edit_contract(rig, 'high = ["web/**"]', "high = []")
    _edit_contract(rig, 'medium = ["src/**"]', 'medium = ["web/**"]')
    _edit_contract(rig, 'low = ["scripts/**"', f'low = ["{ENTRY_PATH}", "scripts/**"')
    _commit(rig.repo, ".invaris/contract.toml")
    rig.write_patch()
    (rig.repo / ENTRY_PATH).write_text(ENTRY_SOURCE, encoding="utf-8")

    verdict = run_funnel(rig, 1)

    assert verdict["verdict"] == PASS, verdict


@pytest.mark.parametrize(
    ("path", "tier"),
    [
        ("src/index.ts", "low"),
        ("src/auth/login.ts", "high"),
        ("src/auth/token.ts", "high"),
        ("src/app.ts", "medium"),
        ("scripts/seed.ts", "low"),
    ],
)
def test_risk_tier_prefers_high_then_a_named_file_then_a_pattern(path: str, tier: str) -> None:
    contract = parse_contract(
        '[project]\nname = "demo"\nlanguages = ["typescript"]\n'
        '[risk_tiers]\nhigh = ["src/auth/**"]\n'
        'medium = ["src/**", "src/auth/login.ts"]\nlow = ["./src/index.ts", "scripts/**"]\n'
    )

    assert contract.risk_tier_for(path) == tier


def test_init_entrypoint_change_passes_gate1_without_tests(tmp_path: Path) -> None:
    rig = make_rig(
        tmp_path,
        deps='{"scripts": {"start": "bun web/seed.ts"}, "devDependencies": {"vitest": "^1.6.0"}}',
    )
    _edit_contract(rig, 'high = ["web/**"]', "high = []")
    _edit_contract(rig, 'medium = ["src/**"]', 'medium = ["web/**"]')
    _commit(rig.repo, ".invaris/contract.toml")
    rig.write_patch()
    (rig.repo / "web" / "seed.ts").write_text("export const seed = 2;\n", encoding="utf-8")

    verdict = run_funnel(rig, 1)

    assert "web/seed.ts" in load_contract(rig.repo).risk_tiers.low
    assert verdict["verdict"] == PASS, verdict


def test_typescript_gate1_reports_tests_run_and_tool_time(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()

    verdict = run_funnel(rig, 1)

    assert verdict["verdict"] == PASS, verdict
    assert "2 test(s) passed" in verdict["gates"]["typescript:gate1_behavior_coverage"]
    assert verdict["telemetry"]["tool_elapsed_ms"] > 0


def _rig_with_env_file(tmp_path: Path) -> Rig:
    rig = make_rig(tmp_path)
    contract = rig.repo / ".invaris" / "contract.toml"
    text = contract.read_text(encoding="utf-8")
    if "[tools]\n" in text:
        text = text.replace("[tools]\n", '[tools]\nenv_file = ".env"\n', 1)
    else:
        text += '\n[tools]\nenv_file = ".env"\n'
    contract.write_text(text, encoding="utf-8")
    with (rig.repo / ".gitignore").open("a", encoding="utf-8") as fh:
        fh.write(".env\n")
    _commit(rig.repo, ".invaris/contract.toml", ".gitignore")
    return rig


def test_env_file_values_reach_the_tools_but_not_the_verdict(tmp_path: Path) -> None:
    rig = _rig_with_env_file(tmp_path)
    (rig.repo / ".env").write_text(
        "# local settings\nexport INVARIS_TEST_PROBE='from-file'\n", encoding="utf-8"
    )
    rig.write_patch()

    verdict = run_funnel(rig, 1)

    assert verdict["verdict"] == PASS, verdict
    assert {c["probe_env"] for c in rig.calls("runner")} == {"from-file"}
    assert "from-file" not in json.dumps(verdict)


def test_missing_env_file_fails_closed(tmp_path: Path) -> None:
    rig = _rig_with_env_file(tmp_path)
    rig.write_patch()

    verdict = run_funnel(rig, 1)

    assert verdict["verdict"] == INCONCLUSIVE, verdict
    assert [f["rule"] for f in verdict["findings"]] == ["env_file_missing"]
    assert rig.calls("runner") == []


def test_stop_hook_blocks_an_inconclusive_tree_once_then_allows_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _ts_repo(tmp_path, commit_contract=True)
    (repo / "src" / "config.ts").write_text("export const port = 2;\n", encoding="utf-8")
    _rc, verdict = _verify_final(repo, capsys)
    assert verdict["verdict"] == INCONCLUSIVE, verdict

    assert _guard_stop(repo, {}, monkeypatch) == 2
    assert "will not block again" in capsys.readouterr().err
    assert _guard_stop(repo, {}, monkeypatch) == 0

    (repo / "src" / "config.ts").write_text("export const port = 3;\n", encoding="utf-8")
    _verify_final(repo, capsys)
    assert _guard_stop(repo, {}, monkeypatch) == 2


def test_stop_hook_keeps_blocking_a_failed_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _ts_repo(tmp_path, commit_contract=True)
    (repo / "package.json").write_text('{"name": "ts-bot", "x": 1}\n', encoding="utf-8")
    _rc, verdict = _verify_final(repo, capsys)
    assert verdict["verdict"] == FAIL, verdict

    assert _guard_stop(repo, {}, monkeypatch) == 2
    assert _guard_stop(repo, {}, monkeypatch) == 2


SKIP_TEST = 'import { describe } from "bun:test";\ndescribe.skipIf(!db)("db", () => {});\n'


def _skip_findings(repo: Path) -> list[str]:
    findings = scan_integrity(
        TYPESCRIPT_ADAPTER, capture_snapshot(repo), load_contract(repo), allow_protected_edits=True
    )
    return [f.location for f in findings if f.rule == "skipped_test"]


def test_skip_brought_in_by_a_merge_is_not_a_new_skip(tmp_path: Path) -> None:
    repo = _ts_repo(tmp_path, commit_contract=True)
    git(repo, "checkout", "-b", "other")
    (repo / "src" / "db.test.ts").write_text(SKIP_TEST, encoding="utf-8")
    _commit(repo, "src/db.test.ts")
    git(repo, "checkout", "-")
    (repo / "src" / "config.ts").write_text("export const port = 2;\n", encoding="utf-8")
    _commit(repo, "src/config.ts")
    git(repo, "merge", "--no-commit", "--no-ff", "other")

    assert _skip_findings(repo) == []

    git(repo, "merge", "--abort")
    (repo / "src" / "new.test.ts").write_text(SKIP_TEST, encoding="utf-8")
    assert _skip_findings(repo) == ["src/new.test.ts:2"]


def _worktree_of(repo: Path, tmp_path: Path) -> Path:
    worktree = tmp_path / "feature-wt"
    git(repo, "worktree", "add", "-b", "feature", str(worktree))
    return worktree


def _allow_db_skips(repo: Path) -> None:
    path = repo / ".invaris" / "contract.toml"
    text = path.read_text(encoding="utf-8")
    assert "allowed_skips = []" in text
    allowed = 'allowed_skips = ["describe.skipIf(!db)"]'
    path.write_text(text.replace("allowed_skips = []", allowed), encoding="utf-8")


def test_linked_worktree_uses_the_main_checkout_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _ts_repo(tmp_path, commit_contract=False)
    _allow_db_skips(repo)
    worktree = _worktree_of(repo, tmp_path)
    assert not (worktree / ".invaris").exists()

    (worktree / "src" / "db.test.ts").write_text(SKIP_TEST, encoding="utf-8")
    assert _skip_findings(worktree) == []
    (worktree / "src" / "db.test.ts").unlink()

    (worktree / "README.md").write_text("# ts-bot\n\nMore docs.\n", encoding="utf-8")
    rc, status = run_cli_json(["status", "--repo", str(worktree), "--json"], capsys)
    assert (rc, status["verified"]) == (0, True)

    (worktree / "package.json").write_text('{"name": "ts-bot", "x": 1}\n', encoding="utf-8")
    rc, verdict = _verify_final(worktree, capsys)
    assert (rc, verdict["verdict"]) == (1, FAIL)
    assert [f["rule"] for f in verdict["findings"]] == ["protected_path_modified"]
    assert (worktree / ".invaris" / "evidence.db").is_file()
    assert not (repo / ".invaris" / "evidence.db").exists()

    git(worktree, "add", "package.json")
    argv = ["verify", "--repo", str(worktree), "--staged", "--phase", "final", "--json"]
    rc, verdict = run_cli_json(argv, capsys)
    assert (rc, verdict["verdict"]) == (1, FAIL)
    assert [f["rule"] for f in verdict["findings"]] == ["protected_path_modified"]


def test_linked_worktree_with_its_own_contract_keeps_it(tmp_path: Path) -> None:
    repo = _ts_repo(tmp_path, commit_contract=False)
    _allow_db_skips(repo)
    worktree = _worktree_of(repo, tmp_path)
    init_repo(worktree, scaffold_tach=False, force=True)
    _commit(worktree, ".invaris")

    (worktree / "src" / "db.test.ts").write_text(SKIP_TEST, encoding="utf-8")
    assert _skip_findings(worktree) == ["src/db.test.ts:2"]


def test_stop_hook_checks_a_linked_worktree_against_the_main_checkout_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _ts_repo(tmp_path, commit_contract=False)
    worktree = _worktree_of(repo, tmp_path)
    (worktree / "src" / "config.ts").write_text("export const port = 2;\n", encoding="utf-8")
    capsys.readouterr()

    assert _guard_stop(None, {"cwd": str(worktree / "src")}, monkeypatch) == 2
    assert "invaris verify --phase final --json" in capsys.readouterr().err


def test_run_evidence_in_a_linked_worktree_stays_out_of_git_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _ts_repo(tmp_path, commit_contract=False)
    worktree = _worktree_of(repo, tmp_path)
    (worktree / "README.md").write_text("# ts-bot\n\nMore docs.\n", encoding="utf-8")

    _verify_final(worktree, capsys)

    assert (worktree / ".invaris" / "evidence.db").is_file()
    assert git(worktree, "status", "--porcelain").stdout == " M README.md\n"
    git(worktree, "checkout", "--", "README.md")
    git(repo, "worktree", "remove", str(worktree))
    assert not worktree.exists()


def test_init_in_a_linked_worktree_does_not_replace_the_contract_it_uses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _ts_repo(tmp_path, commit_contract=False)
    worktree = _worktree_of(repo, tmp_path)
    capsys.readouterr()

    assert cli_main(["init", "--repo", str(worktree)]) == 1
    err = capsys.readouterr().err
    assert str(repo / ".invaris" / "contract.toml") in err
    assert "--force" in err
    assert not (worktree / ".invaris" / "contract.toml").exists()

    assert cli_main(["init", "--repo", str(worktree), "--force"]) == 0
    assert (worktree / ".invaris" / "contract.toml").is_file()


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
