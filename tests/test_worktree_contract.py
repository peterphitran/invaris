"""A linked Git worktree without its own contract runs under its main checkout's contract."""

from __future__ import annotations

from pathlib import Path

import pytest

from _helpers import git, run_cli_json
from invaris.cli import main as cli_main
from invaris.contract import init_repo
from invaris.pre_tool_guard import evaluate_claude_pre_tool_use
from invaris.verdict import FAIL
from test_v2_1_1_stop_hook_and_non_code import _guard_stop, _ts_repo, _verify_final
from test_v2_1_3_session_findings import SKIP_TEST, _commit, _skip_findings
from test_v2_1_pretooluse_hook import _eval_bash


@pytest.fixture
def main(tmp_path: Path) -> Path:
    """A TypeScript main checkout whose contract is untracked, as many projects keep it."""
    return _ts_repo(tmp_path, commit_contract=False)


def _add_worktree(main: Path, rel: str) -> Path:
    worktree = (main / rel).resolve()
    git(main, "worktree", "add", "-b", "feature", str(worktree))
    return worktree


@pytest.fixture
def worktree(main: Path) -> Path:
    return _add_worktree(main, "../feature-wt")


def _edit_main_contract(main: Path, old: str, new: str) -> None:
    path = main / ".invaris" / "contract.toml"
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def test_linked_worktree_uses_the_main_checkout_contract(
    main: Path, worktree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _edit_main_contract(main, "allowed_skips = []", 'allowed_skips = ["describe.skipIf(!db)"]')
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
    assert not (main / ".invaris" / "evidence.db").exists()

    git(worktree, "add", "package.json")
    argv = ["verify", "--repo", str(worktree), "--staged", "--phase", "final", "--json"]
    rc, verdict = run_cli_json(argv, capsys)
    assert (rc, verdict["verdict"]) == (1, FAIL)
    assert [f["rule"] for f in verdict["findings"]] == ["protected_path_modified"]


def test_linked_worktree_with_its_own_contract_keeps_it(main: Path, worktree: Path) -> None:
    _edit_main_contract(main, "allowed_skips = []", 'allowed_skips = ["describe.skipIf(!db)"]')
    init_repo(worktree, scaffold_tach=False, force=True)
    _commit(worktree, ".invaris")

    (worktree / "src" / "db.test.ts").write_text(SKIP_TEST, encoding="utf-8")
    assert _skip_findings(worktree) == ["src/db.test.ts:2"]


def test_stop_hook_checks_a_linked_worktree_against_the_main_checkout_contract(
    worktree: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (worktree / "src" / "config.ts").write_text("export const port = 2;\n", encoding="utf-8")
    capsys.readouterr()

    assert _guard_stop(None, {"cwd": str(worktree / "src")}, monkeypatch) == 2
    assert "invaris verify --phase final --json" in capsys.readouterr().err


def test_run_evidence_in_a_linked_worktree_stays_out_of_git_status(
    main: Path, worktree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (worktree / "README.md").write_text("# ts-bot\n\nMore docs.\n", encoding="utf-8")

    _verify_final(worktree, capsys)

    assert (worktree / ".invaris" / "evidence.db").is_file()
    assert git(worktree, "status", "--porcelain").stdout == " M README.md\n"
    git(worktree, "checkout", "--", "README.md")
    git(main, "worktree", "remove", str(worktree))
    assert not worktree.exists()


def test_init_in_a_linked_worktree_does_not_replace_the_contract_it_uses(
    main: Path, worktree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()

    assert cli_main(["init", "--repo", str(worktree)]) == 1
    err = capsys.readouterr().err
    assert str(main / ".invaris" / "contract.toml") in err
    assert "--force" in err
    assert not (worktree / ".invaris" / "contract.toml").exists()

    assert cli_main(["init", "--repo", str(worktree), "--force"]) == 0
    assert (worktree / ".invaris" / "contract.toml").is_file()


def test_guard_in_a_linked_worktree_uses_the_main_checkout_contract(worktree: Path) -> None:
    allowed, reason, _ = _eval_bash(worktree / "src", "bun test", use_cwd=True)
    assert not allowed and "`bun test`" in reason

    own_contract = worktree / ".invaris" / "contract.toml"
    edit = {
        "tool_name": "Write",
        "cwd": str(worktree),
        "tool_input": {"file_path": str(own_contract)},
    }
    allowed, reason, _ = evaluate_claude_pre_tool_use(edit, Path("."))
    assert not allowed and "`.invaris/contract.toml`" in reason

    source = {"tool_name": "Write", "cwd": str(worktree), "tool_input": {"file_path": "src/a.ts"}}
    assert evaluate_claude_pre_tool_use(source, Path("."))[0] is True


def test_guard_in_a_linked_worktree_protects_the_main_checkout_contract(
    main: Path, worktree: Path
) -> None:
    contract = main / ".invaris" / "contract.toml"

    edit = {"tool_name": "Edit", "cwd": str(worktree), "tool_input": {"file_path": str(contract)}}
    allowed, reason, _ = evaluate_claude_pre_tool_use(edit, Path("."))
    assert not allowed and "`.invaris/contract.toml`" in reason
    for command in (f"echo x > {contract}", f"cd {main} && rm .invaris/contract.toml"):
        assert _eval_bash(worktree, command, use_cwd=True)[0] is False, command
    assert _eval_bash(worktree, f"cat {contract}", use_cwd=True)[0] is True


def test_guard_in_a_worktree_nested_in_the_main_checkout_allows_its_files(main: Path) -> None:
    _edit_main_contract(main, "protected_paths = [", 'protected_paths = [".claude/**", ')
    worktree = _add_worktree(main, ".claude/worktrees/x")
    source = str(worktree / "src" / "a.ts")

    write = {"tool_name": "Write", "cwd": str(worktree), "tool_input": {"file_path": source}}
    assert evaluate_claude_pre_tool_use(write, Path("."))[0] is True
    for command in (f"echo x > {source}", "echo x > src/a.ts"):
        assert _eval_bash(worktree, command, use_cwd=True)[0] is True, command

    for settings in (worktree / ".claude" / "settings.json", main / ".claude" / "settings.json"):
        write["tool_input"] = {"file_path": str(settings)}
        allowed, reason, _ = evaluate_claude_pre_tool_use(write, Path("."))
        assert not allowed and "`.claude/settings.json`" in reason, settings
        assert _eval_bash(worktree, f"echo x > {settings}", use_cwd=True)[0] is False, settings
