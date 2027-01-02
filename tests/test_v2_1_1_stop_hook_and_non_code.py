from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest

from _helpers import git, init_git_repo, run_cli_json
from invaris.cli import main as cli_main
from invaris.contract import ContractError, init_repo, load_contract, parse_contract
from invaris.harness_sync import CLAUDE_STOP_CMD, STOP_GATE_CMD, sync_harnesses


def _ts_repo(tmp_path: Path, *, commit_contract: bool) -> Path:
    repo = init_git_repo(tmp_path, "ts-bot")
    (repo / "package.json").write_text('{"name": "ts-bot"}\n', encoding="utf-8")
    (repo / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    (repo / "bun.lock").write_text("{}\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "config.ts").write_text("export const port = 1;\n", encoding="utf-8")
    (repo / "README.md").write_text("# ts-bot\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "initial")
    init_repo(repo, scaffold_tach=False)
    if commit_contract:
        git(repo, "add", ".invaris")
        git(repo, "commit", "-m", "contract")
    return repo


def _verify_final(repo: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    return run_cli_json(["verify", "--repo", str(repo), "--phase", "final", "--json"], capsys)


def _guard_stop(repo: Path | None, payload: object, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    argv = ["guard", "--hook", "claude-stop"]
    if repo is not None:
        argv += ["--repo", str(repo)]
    return cli_main(argv)


def test_untracked_onboarding_files_pass_status_and_verify(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _ts_repo(tmp_path, commit_contract=False)
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.json").write_text("{}\n", encoding="utf-8")

    rc, status = run_cli_json(["status", "--repo", str(repo), "--require-final", "--json"], capsys)
    assert rc == 0
    assert status["ok"] is True
    assert status["verified"] is True
    assert status["changed_files"] == 3

    rc, verdict = _verify_final(repo, capsys)
    assert rc == 0
    assert verdict["verdict"] == "PASS"
    assert verdict["gates"] == {"gate0_core_integrity": "PASS (no verifiable code changes)"}


def test_docs_only_edit_passes_but_tracked_protected_edit_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _ts_repo(tmp_path, commit_contract=True)
    (repo / "README.md").write_text("# ts-bot\n\nMore docs.\n", encoding="utf-8")
    rc, verdict = _verify_final(repo, capsys)
    assert (rc, verdict["verdict"]) == (0, "PASS")
    assert verdict["gates"] == {"gate0_core_integrity": "PASS (no verifiable code changes)"}

    (repo / "package.json").write_text('{"name": "ts-bot", "x": 1}\n', encoding="utf-8")
    rc, verdict = _verify_final(repo, capsys)
    assert (rc, verdict["verdict"]) == (1, "FAIL")
    assert verdict["gates"] == {"gate0_core_integrity": "FAIL (1 integrity/tamper violation(s))"}
    assert [f["location"] for f in verdict["findings"]] == ["package.json:1"]
    rc, status = run_cli_json(["status", "--repo", str(repo), "--require-final", "--json"], capsys)
    assert (rc, status["ok"]) == (2, False)

    git(repo, "checkout", "--", "package.json")
    contract = repo / ".invaris" / "contract.toml"
    cleared = re.sub(r"(?m)^protected_paths = .*$", "protected_paths = []", contract.read_text())
    contract.write_text(cleared, encoding="utf-8")
    rc, verdict = _verify_final(repo, capsys)
    assert (rc, verdict["verdict"]) == (1, "FAIL")
    assert [f["rule"] for f in verdict["findings"]] == ["protected_path_modified"]


def test_python_docs_only_edit_passes_without_running_tools(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = init_git_repo(tmp_path, "py-pkg")
    (repo / "pyproject.toml").write_text('[project]\nname = "py-pkg"\n', encoding="utf-8")
    (repo / "README.md").write_text("# py\n", encoding="utf-8")
    init_repo(repo, scaffold_tach=False)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "initial")
    (repo / "README.md").write_text("# py\n\nDocs.\n", encoding="utf-8")
    rc, verdict = _verify_final(repo, capsys)
    assert (rc, verdict["verdict"]) == (0, "PASS")
    assert verdict["gates"] == {"gate0_core_integrity": "PASS (no verifiable code changes)"}


def test_claude_stop_hook_never_loops_and_blocks_unverified_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _ts_repo(tmp_path, commit_contract=True)
    assert _guard_stop(repo, {}, monkeypatch) == 0

    (repo / "src" / "config.ts").write_text("export const port = 2;\n", encoding="utf-8")
    capsys.readouterr()
    assert _guard_stop(repo, {"stop_hook_active": True}, monkeypatch) == 0
    assert capsys.readouterr() == ("", "")

    assert _guard_stop(None, {"stop_hook_active": False, "cwd": str(repo)}, monkeypatch) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err.count("\n") == 1
    assert err.startswith("invaris: ") and "invaris verify --phase final --json" in err


@pytest.fixture
def no_contract_repo(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    repo = init_git_repo(tmp_path, "paper")
    (repo / "model.py").write_text("x = 1\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "initial")
    (repo / "model.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "sub").mkdir()
    capsys.readouterr()
    return repo


def _stop_in(cwd: Path, payload: dict, monkeypatch: pytest.MonkeyPatch) -> int:
    return _guard_stop(None, {"stop_hook_active": False, "cwd": str(cwd), **payload}, monkeypatch)


NO_CONTRACT_NOTICE = (
    "invaris: Invaris hooks are running, but this repo has no .invaris/contract.toml, "
    "so nothing was verified. Tell the user: restore the project's contract if it was "
    "deleted, run `invaris init` to create one, or remove the Invaris hooks if this repo "
    "does not use Invaris. This hook will not block again in this session.\n"
)


def test_claude_stop_hook_tells_a_session_once_that_a_repo_has_no_contract(
    no_contract_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _stop_in(no_contract_repo / "sub", {"session_id": "s1"}, monkeypatch) == 2
    assert capsys.readouterr() == ("", NO_CONTRACT_NOTICE)

    for cwd in (no_contract_repo, no_contract_repo / "sub"):
        assert _stop_in(cwd, {"session_id": "s1"}, monkeypatch) == 0
        assert capsys.readouterr() == ("", "")
    assert git(no_contract_repo, "status", "--porcelain").stdout == " M model.py\n"


def test_claude_stop_hook_tells_a_new_session_again_that_a_repo_has_no_contract(
    no_contract_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _stop_in(no_contract_repo, {"session_id": "s1"}, monkeypatch) == 2
    assert _stop_in(no_contract_repo, {"session_id": "s2"}, monkeypatch) == 2
    assert capsys.readouterr().err == NO_CONTRACT_NOTICE * 2


def test_claude_stop_hook_tells_sessions_taking_turns_only_once_each(
    no_contract_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for session_id in ("s1", "s2"):
        assert _stop_in(no_contract_repo, {"session_id": session_id}, monkeypatch) == 2
    capsys.readouterr()

    for session_id in ("s1", "s2", "s1"):
        assert _stop_in(no_contract_repo, {"session_id": session_id}, monkeypatch) == 0
        assert capsys.readouterr() == ("", ""), session_id


@pytest.mark.parametrize("payload", [{}, {"session_id": ""}, {"session_id": 7}])
def test_claude_stop_hook_does_not_block_a_stop_without_a_session_id(
    no_contract_repo: Path,
    payload: dict,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _stop_in(no_contract_repo, payload, monkeypatch) == 0
    assert capsys.readouterr() == ("", "")


def test_claude_stop_hook_stays_silent_outside_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plain_dir = tmp_path / "not-a-repo"
    plain_dir.mkdir()

    assert _stop_in(plain_dir, {"session_id": "s1"}, monkeypatch) == 0
    assert capsys.readouterr() == ("", "")


def test_sync_claude_emits_stop_guard_and_replaces_legacy_entry(tmp_path: Path) -> None:
    repo = _ts_repo(tmp_path, commit_contract=True)
    settings = repo / ".claude" / "settings.json"
    settings.parent.mkdir()
    legacy = {"hooks": [{"type": "command", "command": STOP_GATE_CMD}]}
    settings.write_text(json.dumps({"hooks": {"Stop": [legacy]}}), encoding="utf-8")

    sync_harnesses(repo, targets=["claude"])
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert CLAUDE_STOP_CMD == "invaris guard --hook claude-stop"
    assert [h["command"] for e in data["hooks"]["Stop"] for h in e["hooks"]] == [CLAUDE_STOP_CMD]


def test_init_writes_per_language_ecosystem_and_omits_python_version(tmp_path: Path) -> None:
    ts = _ts_repo(tmp_path, commit_contract=False)
    ts_text = (ts / ".invaris" / "contract.toml").read_text(encoding="utf-8")
    assert 'ecosystem = "typescript"' in ts_text
    assert "python_version" not in ts_text
    assert load_contract(ts).project.python_version is None

    rust = init_git_repo(tmp_path, "crate")
    (rust / "Cargo.toml").write_text('[package]\nname = "crate"\n', encoding="utf-8")
    init_repo(rust, scaffold_tach=False)
    rust_text = (rust / ".invaris" / "contract.toml").read_text(encoding="utf-8")
    assert 'ecosystem = "rust"' in rust_text
    assert "python_version" not in rust_text
    assert load_contract(rust).project.ecosystem == "rust"

    poly = init_git_repo(tmp_path, "poly")
    (poly / "pyproject.toml").write_text('[project]\nname = "poly"\n', encoding="utf-8")
    (poly / "package.json").write_text('{"name": "poly"}\n', encoding="utf-8")
    init_repo(poly, scaffold_tach=False)
    poly_project = load_contract(poly).project
    assert poly_project.ecosystem == "polyglot"
    assert poly_project.python_version is not None

    legacy = parse_contract('[project]\nname = "old"\n[tools]\ntest = ["pytest", "-q"]\n')
    assert (legacy.project.ecosystem, legacy.project.python_version) == ("python", "3.12")
    with pytest.raises(ContractError, match="ecosystem"):
        parse_contract('[project]\nname = "x"\necosystem = "cobol"\n')
