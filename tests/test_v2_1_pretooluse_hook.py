"""Tests for the fast, polyglot PreToolUse raw-verify guard and Claude hook wiring."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from invaris.contract import ContractError, parse_contract
from invaris.harness_sync import CLAUDE_GUARD_CMD, CLAUDE_STOP_CMD, sync_harnesses
from invaris.pre_tool_guard import evaluate_claude_pre_tool_use

PY_CONTRACT = """\
[project]
name = "py-demo"
languages = ["python"]

[tools]
test = ["pytest", "-q"]

[integrity]
protected_paths = [".invaris/contract.toml", "pyproject.toml"]
"""

TS_CONTRACT = """\
[project]
name = "ts-demo"
languages = ["typescript"]

[integrity]
protected_paths = [".invaris/contract.toml"]
"""

RUST_CONTRACT = """\
[project]
name = "rust-demo"
languages = ["rust"]

[integrity]
protected_paths = [".invaris/contract.toml"]
"""


def _make_repo(tmp_path: Path, name: str, contract_toml: str) -> Path:
    repo = tmp_path / name
    (repo / ".git").mkdir(parents=True)
    (repo / ".invaris").mkdir(parents=True)
    (repo / ".invaris" / "contract.toml").write_text(contract_toml, encoding="utf-8")
    return repo


def _eval_bash(repo: Path, command: str, *, use_cwd: bool = False) -> tuple[bool, str, dict]:
    payload: dict = {"tool_name": "Bash", "tool_input": {"command": command}}
    if use_cwd:
        payload["cwd"] = str(repo)
        return evaluate_claude_pre_tool_use(payload, Path("."), repo_explicit=False)
    return evaluate_claude_pre_tool_use(payload, repo, repo_explicit=True)


@pytest.mark.parametrize(
    ("command", "expected_label", "expect_formatter_note"),
    [
        ("pytest", "pytest", False),
        ("pytest -q tests/test_a.py", "pytest", False),
        ("py.test -k smoke", "pytest", False),
        (".venv/bin/pytest -q", "pytest", False),
        ("/usr/local/bin/pytest tests/", "pytest", False),
        ("PATH=.venv/bin:$PATH pytest -q", "pytest", False),
        ("env PYTHONPATH=src pytest -q", "pytest", False),
        ("python -m pytest -q", "pytest", False),
        ("python3 -u -m pytest tests/", "pytest", False),
        ("python3.12 -m pytest", "pytest", False),
        ("uv run pytest -q", "pytest", False),
        ("uv run -m pytest -q", "pytest", False),
        ("uv run --python 3.12 --no-sync pytest", "pytest", False),
        ("poetry run pytest -q", "pytest", False),
        ("pdm run pytest -q", "pytest", False),
        ("pipenv run pytest -q", "pytest", False),
        ("ruff check .", "ruff check", False),
        ("ruff src/", "ruff", False),
        ("ruff", "ruff", False),
        ("ruff format --check src/", "ruff format --check", False),
        ("ruff format src/", "ruff format", True),
        ("ruff format", "ruff format", True),
        ("ruff format .", "ruff format", True),
        ("ruff format src/*.py", "ruff format", True),
        ("ruff format --line-length 100", "ruff format", True),
        ("git ls-files '*.py' | xargs ruff format x.py", "ruff format", True),
        ('X=". a"; ruff format $X.py', "ruff format", True),
        ('ruff format "$@".py', "ruff format", True),
        ("ruff format `cat list`.py", "ruff format", True),
        ("ruff check --fix .", "ruff check", False),
        ("ruff check src/app.py", "ruff check", False),
        ("ruff check --fix --add-noqa src/app.py", "ruff check", False),
        ("ruff check --fix --unsafe-fixes src/app.py", "ruff check", False),
        ("mypy src/", "mypy", False),
        ("uv run mypy src/invaris", "mypy", False),
        ("pyright src/", "pyright", False),
        ("flake8 src/", "flake8", False),
        ("coverage run -m pytest", "coverage run", False),
        ("python -m coverage run -m pytest", "coverage run", False),
        ('bash -c "pytest -q"', "pytest", False),
        ("sh -euo pipefail -c 'ruff check .'", "ruff check", False),
        ("echo $(pytest -q)", "pytest", False),
        ("out=`mypy src/`", "mypy", False),
        ("git status && pytest -q", "pytest", False),
        ("git status; ruff check .", "ruff check", False),
        ("false || mypy src/", "mypy", False),
        ("echo tests/test_a.py | xargs pytest", "pytest", False),
        ("echo hi\npytest -q\n", "pytest", False),
        (
            "sed -i '' 's/old/new/' src/app.py && ruff format src/app.py && pytest -q",
            "pytest",
            False,
        ),
    ],
)
def test_python_raw_verify_commands_are_blocked(
    tmp_path: Path,
    command: str,
    expected_label: str,
    expect_formatter_note: bool,
) -> None:
    repo = _make_repo(tmp_path, "py", PY_CONTRACT)
    allowed, reason, response = _eval_bash(repo, command)
    assert not allowed, f"expected block for {command!r}"
    assert f"`{expected_label}`" in reason
    assert "invaris verify --phase iterate --json" in reason
    assert "invaris verify --phase final --json" in reason
    assert "INVARIS_" not in reason
    assert "bypass" not in reason.lower()
    if expect_formatter_note:
        assert "formatting churn" in reason
    hook_out = response["hookSpecificOutput"]
    assert hook_out["hookEventName"] == "PreToolUse"
    assert hook_out["permissionDecision"] == "deny"
    assert hook_out["permissionDecisionReason"] == reason


@pytest.mark.parametrize(
    ("command", "expected_label", "expect_formatter_note"),
    [
        ("tsc --noEmit", "tsc", False),
        ("./node_modules/.bin/tsc --noEmit", "tsc", False),
        ("npx tsc --noEmit", "tsc", False),
        ("npx -y vitest run", "vitest", False),
        ("pnpx vitest run", "vitest", False),
        ("bunx vitest run", "vitest", False),
        ("npm exec -- vitest run", "vitest", False),
        ("pnpm exec jest", "jest", False),
        ("node ./node_modules/.bin/vitest run", "vitest", False),
        ("bun ./node_modules/typescript/bin/tsc --noEmit", "tsc", False),
        ("jest --ci", "jest", False),
        ("eslint src/", "eslint", False),
        ("biome check src/", "biome check", False),
        ("biome lint src/", "biome lint", False),
        ("biome format --write src/", "biome format", True),
        ("biome format --write", "biome format", True),
        ("biome format --write --changed --since=HEAD~1000 a.ts", "biome format", True),
        ("biome format --write --staged a.ts", "biome format", True),
        ("biome format a.ts", "biome format", True),
        ("git ls-files | xargs biome format --write a.ts", "biome format", True),
        ("biome format --write $X.ts", "biome format", True),
        ("biome lint --write src/", "biome lint", False),
        ("biome check src/app.ts", "biome check", False),
        ("npm test", "npm test", False),
        ("npm run test", "npm run test", False),
        ("npm run lint", "npm run lint", False),
        ("npm run format", "npm run format", True),
        ("pnpm test", "pnpm test", False),
        ("pnpm run typecheck", "pnpm run typecheck", False),
        ("yarn test", "yarn test", False),
        ("yarn lint", "yarn lint", False),
        ("bun test", "bun test", False),
        ("bun run lint", "bun run lint", False),
        ("bun run typecheck", "bun run typecheck", False),
        ("bun run type-check", "bun run type-check", False),
        ("bun run check", "bun run check", False),
        ("bun run format", "bun run format", True),
        ("bun run fmt", "bun run fmt", True),
        ("bun lint", "bun lint", False),
        ('bash -c "npx vitest run"', "vitest", False),
    ],
)
def test_typescript_raw_verify_commands_are_blocked(
    tmp_path: Path,
    command: str,
    expected_label: str,
    expect_formatter_note: bool,
) -> None:
    repo = _make_repo(tmp_path, "ts", TS_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, command)
    assert not allowed, f"expected block for {command!r}"
    assert f"`{expected_label}`" in reason
    if expect_formatter_note:
        assert "formatting churn" in reason


@pytest.mark.parametrize(
    ("command", "expected_label"),
    [
        ("cargo test", "cargo test"),
        ("cargo +stable test --all-targets", "cargo test"),
        ("cargo --manifest-path Cargo.toml check", "cargo check"),
        ("cargo clippy --all-targets -- -D warnings", "cargo clippy"),
        ("cargo llvm-cov --json", "cargo llvm-cov"),
        ("cargo nextest run", "cargo nextest"),
        ('sh -c "cargo clippy"', "cargo clippy"),
        ("echo $(cargo test)", "cargo test"),
    ],
)
def test_rust_raw_verify_commands_are_blocked(
    tmp_path: Path,
    command: str,
    expected_label: str,
) -> None:
    repo = _make_repo(tmp_path, "rs", RUST_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, command)
    assert not allowed, f"expected block for {command!r}"
    assert f"`{expected_label}`" in reason


@pytest.mark.parametrize(
    ("contract", "command"),
    [
        (PY_CONTRACT, "ruff format lib/ansible/modules/mount_facts.py"),
        (PY_CONTRACT, "python3 -m ruff format src/app.py"),
        (PY_CONTRACT, "ruff format src/a.py src/b.pyi"),
        (PY_CONTRACT, "uv run ruff format --line-length 100 src/app.py"),
        (PY_CONTRACT, "ruff format --output-format full --line-length=100 src/app.py"),
        (PY_CONTRACT, "ruff format src/app.py 2>&1 | tail -2"),
        (PY_CONTRACT, "ruff format src/app.py >/dev/null 2>&1"),
        (PY_CONTRACT, "ruff check --fix src/app.py"),
        (PY_CONTRACT, "ruff check --fix --select I src/app.py"),
        (PY_CONTRACT, "ruff format src/app.py && ruff check --fix src/app.py"),
        (TS_CONTRACT, "biome check --write src/app.ts"),
        (TS_CONTRACT, "biome lint --write src/app.ts"),
        (TS_CONTRACT, "biome format --write src/app.ts"),
        (TS_CONTRACT, "npx biome format --write src/a.tsx src/b.json"),
    ],
)
def test_formatting_named_source_files_is_allowed(
    tmp_path: Path, contract: str, command: str
) -> None:
    repo = _make_repo(tmp_path, "repo", contract)
    allowed, reason, _ = _eval_bash(repo, command)
    assert allowed, f"expected {command!r} to be allowed, got: {reason}"


def test_formatting_a_named_protected_file_is_blocked(tmp_path: Path) -> None:
    contract = PY_CONTRACT.replace('"pyproject.toml"]', '"pyproject.toml", "tests/**"]')
    repo = _make_repo(tmp_path, "py", contract)
    for command in ("ruff format tests/test_a.py", "ruff check --fix tests/test_a.py"):
        allowed, reason, _ = _eval_bash(repo, command)
        assert not allowed, command
        assert "tests/test_a.py" in reason


def test_a_blocked_formatter_says_named_files_may_be_formatted(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "py", PY_CONTRACT)
    _, reason, _ = _eval_bash(repo, "ruff format .")
    assert "run `ruff format` with the paths of the files you changed" in reason


def test_a_blocked_lint_run_says_named_files_may_be_fixed(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "py", PY_CONTRACT)
    _, reason, _ = _eval_bash(repo, "ruff check .")
    assert "run `ruff check --fix` with the paths of the files you changed" in reason


def test_language_scoping_only_blocks_active_languages(tmp_path: Path) -> None:
    py_repo = _make_repo(tmp_path, "py", PY_CONTRACT)
    ts_repo = _make_repo(tmp_path, "ts", TS_CONTRACT)
    rs_repo = _make_repo(tmp_path, "rs", RUST_CONTRACT)

    assert _eval_bash(py_repo, "tsc --noEmit")[0] is True
    assert _eval_bash(py_repo, "cargo test")[0] is True
    assert _eval_bash(ts_repo, "pytest -q")[0] is True
    assert _eval_bash(ts_repo, "cargo test")[0] is True
    assert _eval_bash(rs_repo, "pytest -q")[0] is True
    assert _eval_bash(rs_repo, "vitest run")[0] is True


def test_auto_languages_uses_repo_markers_without_subprocesses(tmp_path: Path) -> None:
    auto_contract = '[project]\nname = "auto-demo"\nlanguages = ["auto"]\n'
    repo = _make_repo(tmp_path, "auto-ts-rust", auto_contract)
    (repo / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")
    (repo / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")

    assert _eval_bash(repo, "vitest run")[0] is False
    assert _eval_bash(repo, "cargo test")[0] is False
    assert _eval_bash(repo, "pytest -q")[0] is True


def test_auto_languages_guards_a_language_whose_marker_sits_in_a_subfolder(
    tmp_path: Path,
) -> None:
    # `invaris verify` checks the TypeScript in web/ here, so raw vitest must be blocked too.
    auto_contract = '[project]\nname = "auto-demo"\nlanguages = ["auto"]\n'
    repo = _make_repo(tmp_path, "py-with-web", auto_contract)
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (repo / "web").mkdir()
    (repo / "web" / "package.json").write_text('{"name": "web"}\n', encoding="utf-8")

    assert _eval_bash(repo, "vitest run")[0] is False
    assert _eval_bash(repo, "pytest -q")[0] is False
    assert _eval_bash(repo, "cargo test")[0] is True


@pytest.mark.parametrize(
    "command",
    [
        "invaris verify --phase iterate --json",
        "invaris verify --phase final --json",
        ".venv/bin/invaris verify --max-gate 0 --json",
        "python -m invaris.cli verify --phase iterate",
        "uv run invaris verify --phase final",
        "uvx invaris --version",
        "git status",
        "git diff src/app.py",
        'git commit -m "fix pytest and ruff format issue"',
        'rg "mypy" src/',
        'rg "ruff format" src/',
        'grep -rn "vitest" tests/',
        "echo pytest",
        "echo 'hello $(pytest -q)'",
        "python3 script.py",
        "python3 -c \"print('pytest')\"",
        "ruff --version",
        "ruff -V",
        "ruff --help",
        "pytest --version",
        "pytest -h",
        "mypy --version",
        "ruff rule E501",
        "coverage report",
        "cargo build",
        "cargo run --bin app",
        "cargo doc --no-deps",
        "cargo --version",
        "tsc --version",
        "vitest --help",
        "bun run dev",
        "bun run build",
        "bun run start",
        "bun start",
        "npm run dev",
        "npm run build",
        "pnpm run dev",
        "yarn build",
        "",
        "   ",
    ],
)
def test_zero_false_positives_for_allowed_commands(tmp_path: Path, command: str) -> None:
    poly_contract = (
        '[project]\nname = "poly"\nlanguages = ["python", "typescript", "rust"]\n'
        '[tools]\ntest = ["pytest", "-q"]\n'
    )
    repo = _make_repo(tmp_path, "poly", poly_contract)
    allowed, reason, response = _eval_bash(repo, command)
    assert allowed is True, f"unexpectedly blocked {command!r}: {reason}"
    assert response == {}


def test_non_invaris_repo_and_non_bash_tools_pass_through(tmp_path: Path) -> None:
    plain_dir = tmp_path / "not-invaris"
    (plain_dir / ".git").mkdir(parents=True)
    allowed, _, resp = _eval_bash(plain_dir, "pytest -q")
    assert allowed is True and resp == {}

    invaris_repo = _make_repo(tmp_path, "invaris-repo", PY_CONTRACT)
    sub = invaris_repo / "src" / "pkg"
    sub.mkdir(parents=True)
    allowed_sub, reason_sub, _ = evaluate_claude_pre_tool_use(
        {"tool_name": "Bash", "cwd": str(sub), "tool_input": {"command": "pytest -q"}},
        Path("."),
        repo_explicit=False,
    )
    assert not allowed_sub and "`pytest`" in reason_sub

    for tool in ("Read", "Grep", "Glob", "WebFetch"):
        ok, _, r = evaluate_claude_pre_tool_use(
            {"tool_name": tool, "tool_input": {"command": "pytest -q"}},
            invaris_repo,
            repo_explicit=True,
        )
        assert ok is True and r == {}

    ok_bad_input, _, r_bad = evaluate_claude_pre_tool_use(
        {"tool_name": "Bash", "tool_input": "not-a-dict"},
        invaris_repo,
        repo_explicit=True,
    )
    assert ok_bad_input is True and r_bad == {}


def test_contract_hooks_pre_tool_use_configuration_and_round_trip(tmp_path: Path) -> None:
    disabled_toml = PY_CONTRACT + "\n[hooks.pre_tool_use]\nenabled = false\n"
    disabled_repo = _make_repo(tmp_path, "disabled", disabled_toml)
    assert _eval_bash(disabled_repo, "pytest -q")[0] is True
    # Protected-path edits stay blocked even when raw-verify guard is disabled.
    ok_edit, _, _ = evaluate_claude_pre_tool_use(
        {"tool_name": "Edit", "tool_input": {"file_path": ".invaris/contract.toml"}},
        disabled_repo,
        repo_explicit=True,
    )
    assert ok_edit is False

    custom_toml = (
        PY_CONTRACT
        + "\n[hooks.pre_tool_use]\n"
        + "enabled = true\n"
        + 'extra_blocked_commands = ["nox", "tox -e py311"]\n'
        + 'allowed_commands = ["pytest tests/bench"]\n'
    )
    parsed = parse_contract(custom_toml)
    round_tripped = parse_contract(parsed.to_toml())
    assert round_tripped.hooks == parsed.hooks

    custom_repo = _make_repo(tmp_path, "custom", custom_toml)
    assert _eval_bash(custom_repo, "nox -s lint")[0] is False
    assert _eval_bash(custom_repo, "tox -e py311")[0] is False
    assert _eval_bash(custom_repo, "pytest tests/bench/test_perf.py")[0] is False
    assert _eval_bash(custom_repo, "pytest tests/bench")[0] is True
    assert _eval_bash(custom_repo, "pytest -q")[0] is False

    with pytest.raises(ContractError, match="unsupported"):
        parse_contract(PY_CONTRACT + "\n[hooks.unknown]\nenabled = true\n")
    with pytest.raises(ContractError, match="unsupported"):
        parse_contract(PY_CONTRACT + "\n[hooks.pre_tool_use]\nbypass = true\n")
    with pytest.raises(ContractError, match="non-empty"):
        parse_contract(PY_CONTRACT + '\n[hooks.pre_tool_use]\nextra_blocked_commands = [""]\n')


def test_cli_guard_subprocess_behavior_no_env_bypass_and_fail_safe_stdin(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "cli-repo", PY_CONTRACT)

    def _run(
        raw_stdin: str, extra_env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "invaris.cli",
                "guard",
                "--hook",
                "claude-pre-tool-use",
                "--repo",
                str(repo),
            ],
            input=raw_stdin,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    blocked = _run(
        json.dumps({"tool_name": "Bash", "tool_input": {"command": "pytest -q"}}),
        extra_env={"INVARIS_SKIP_GUARD": "1", "INVARIS_ALLOW_RAW_VERIFY": "1"},
    )
    assert blocked.returncode == 2
    out = json.loads(blocked.stdout)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "`pytest`" in blocked.stderr

    allowed = _run(json.dumps({"tool_name": "Bash", "tool_input": {"command": "git status"}}))
    assert allowed.returncode == 0
    assert allowed.stdout == ""

    # Fail-safe on unexpected / malformed / empty stdin.
    assert _run("").returncode == 0
    assert _run("not-json{").returncode == 0
    assert _run('["a", "list"]').returncode == 0


def test_guard_hot_path_avoids_heavy_imports(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "import-repo", PY_CONTRACT)
    script = (
        "import io, json, sys; "
        "sys.stdin = io.StringIO(json.dumps("
        "{'tool_name': 'Bash', 'tool_input': {'command': 'git status'}})); "
        "from invaris.cli import main; "
        f"rc = main(['guard', '--hook', 'claude-pre-tool-use', '--repo', {str(repo)!r}]); "
        "assert rc == 0; "
        "heavy = [m for m in ('sqlite3', 'invaris.funnel', 'invaris.mutator', "
        "'invaris.evidence.schema') if m in sys.modules]; "
        "assert not heavy, heavy"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_sync_claude_wires_pretooluse_and_stop_idempotently(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "sync-repo", PY_CONTRACT)
    settings_path = repo / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    user_hook = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user"}]}
    settings_path.write_text(
        json.dumps({"hooks": {"PreToolUse": [user_hook]}}, indent=2) + "\n",
        encoding="utf-8",
    )

    first = sync_harnesses(repo, targets=["claude"])
    assert first["targets"]["claude"]["status"] == "written"
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    pre_entries = data["hooks"]["PreToolUse"]
    assert len(pre_entries) == 2
    assert pre_entries[0] == user_hook
    assert "Bash" in pre_entries[1]["matcher"]
    assert pre_entries[1]["hooks"][0]["command"] == CLAUDE_GUARD_CMD
    stop_entries = data["hooks"]["Stop"]
    assert stop_entries[0]["hooks"][0]["command"] == CLAUDE_STOP_CMD

    second = sync_harnesses(repo, targets=["claude"])
    assert second["targets"]["claude"]["status"] == "ok"
    assert json.loads(settings_path.read_text(encoding="utf-8")) == data


_M5_ATTRS_03_EVENT_27_CMD = (
    'grep -rn "hash=" src/ --include=*.py '
    '| grep -v "attrib(\\|attr.ib(\\|field(\\|Attribute(" ; '
    'echo ---; grep -n "filterwarnings" -A8 pyproject.toml tox.ini; '
    "echo ---; ls changelog.d; cat changelog.d/* 2>/dev/null | head -20; "
    'echo ---; grep -n "^s = \\|^attributes\\|^attrs = \\|^attr = \\|^    s = " '
    "src/attr/*.py | head; "
    "echo ---; sed -n 225,245p tests/test_make.py; "
    "echo ---; cat .invaris/contract.toml | head -60"
)


@pytest.mark.parametrize(
    "command",
    [
        _M5_ATTRS_03_EVENT_27_CMD,
        "grep foo pyproject.toml 2>/dev/null",
        "cat pyproject.toml 2>&1 | head -20",
        'grep "x > y" pyproject.toml',
        "sed -n '1,20p' pyproject.toml",
        "grep foo pyproject.toml && echo ok > /tmp/out.txt",
        "git diff pyproject.toml",
        "cp pyproject.toml /tmp/pyproject.bak",
    ],
)
def test_protected_path_guard_allows_readonly_and_isolated_segments(
    tmp_path: Path, command: str
) -> None:
    repo = _make_repo(tmp_path, "py-allow", PY_CONTRACT)
    allowed, reason, response = _eval_bash(repo, command)
    assert allowed is True, f"unexpectedly blocked {command!r}: {reason}"
    assert response == {}


@pytest.mark.parametrize(
    ("command", "expected_path"),
    [
        ("echo x > pyproject.toml", "pyproject.toml"),
        ("cat a >> .invaris/contract.toml", ".invaris/contract.toml"),
        ("echo x &>.invaris/contract.toml", ".invaris/contract.toml"),
        ("echo x | tee -a .invaris/contract.toml", ".invaris/contract.toml"),
        ("sed -i 's/a/b/' pyproject.toml", "pyproject.toml"),
        ("sed -i '' 's/a/b/' pyproject.toml", "pyproject.toml"),
        ("rm .invaris/contract.toml", ".invaris/contract.toml"),
        ("mv pyproject.toml /tmp/x", "pyproject.toml"),
        ("cp /tmp/x pyproject.toml", "pyproject.toml"),
        ("git checkout -- pyproject.toml", "pyproject.toml"),
        ("git restore .invaris/contract.toml", ".invaris/contract.toml"),
        ("grep foo pyproject.toml && echo bad >> pyproject.toml", "pyproject.toml"),
        ('bash -c "echo bad > pyproject.toml"', "pyproject.toml"),
        ("python3 -c \"open('pyproject.toml', 'w').write('x')\"", "pyproject.toml"),
    ],
)
def test_protected_path_guard_blocks_same_segment_mutations(
    tmp_path: Path, command: str, expected_path: str
) -> None:
    repo = _make_repo(tmp_path, "py-block", PY_CONTRACT)
    allowed, reason, response = _eval_bash(repo, command)
    assert allowed is False, f"expected block for {command!r}"
    assert reason == (
        f"Invaris guard: blocked Bash targeting protected path `{expected_path}` "
        "(declared in .invaris/contract.toml)."
    )
    assert response["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    ("command", "removed"),
    [
        ("rm -rf .invaris", ".invaris"),
        ("rm -rf .", "."),
        ("rm -rf ./", "./"),
        ("mv .invaris /tmp/old-invaris", ".invaris"),
        ("mv -t /tmp/attic .invaris", ".invaris"),
        ("mv --target-directory=/tmp/attic src .invaris", ".invaris"),
        ("git rm -r -q .invaris", ".invaris"),
        ("git mv .invaris old-invaris", ".invaris"),
        ("cd .invaris && cd .. && rm -rf .invaris", ".invaris"),
    ],
)
def test_protected_path_guard_blocks_removing_a_directory_that_holds_one(
    tmp_path: Path, command: str, removed: str
) -> None:
    repo = _make_repo(tmp_path, "py-tree", PY_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, command)
    assert allowed is False, f"expected block for {command!r}"
    assert reason == (
        f"Invaris guard: blocked Bash removing `{removed}`, which covers protected path "
        "`.invaris/contract.toml` (declared in .invaris/contract.toml)."
    )


def test_protected_path_guard_blocks_removing_the_fixed_part_of_a_glob(tmp_path: Path) -> None:
    contract = PY_CONTRACT.replace('"pyproject.toml"', '"config/**"')
    repo = _make_repo(tmp_path, "py-config", contract)
    allowed, reason, _ = _eval_bash(repo, "rm -rf config")
    assert allowed is False
    assert reason == (
        "Invaris guard: blocked Bash removing `config`, which covers protected path "
        "`config/**` (declared in .invaris/contract.toml)."
    )


@pytest.mark.parametrize(
    ("command", "allowed_expected"),
    [("rm -rf src", True), ("rm -rf src/tests", True), ("rm src/a.test.ts", False)],
)
def test_protected_path_guard_matches_a_leading_wildcard_glob_file_by_file(
    tmp_path: Path, command: str, allowed_expected: bool
) -> None:
    contract = TS_CONTRACT.replace('.toml"]', '.toml", "**/*.test.ts"]')
    repo = _make_repo(tmp_path, "ts-tests", contract)
    allowed, reason, _ = _eval_bash(repo, command)
    assert allowed is allowed_expected, reason
    if not allowed_expected:
        assert reason == (
            "Invaris guard: blocked Bash targeting protected path `src/a.test.ts` "
            "(declared in .invaris/contract.toml)."
        )


@pytest.mark.parametrize(
    ("command", "cwd", "removed"),
    [
        ("rm -rf ..", "sub", ".."),
        ("rm -rf ../.invaris", "sub", "../.invaris"),
        ("rm -rf ..", ".", ".."),
        ("rm -rf ../py-up", ".", "../py-up"),
        ("rm -rf {repo}", ".", "{repo}"),
        ("rm -rf {repo}/", "sub", "{repo}/"),
        ("rm -rf {parent}", ".", "{parent}"),
        ("rm -rf /", ".", "/"),
        ("rm -rf ~", ".", "~"),
        ("rm -rf ~/py-up", "sub", "~/py-up"),
    ],
)
def test_protected_path_guard_blocks_removing_the_repo_root_or_an_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, cwd: str, removed: str
) -> None:
    repo = _make_repo(tmp_path, "py-up", PY_CONTRACT)
    (repo / "sub").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    paths = {"repo": str(repo), "parent": str(tmp_path)}
    payload = {
        "tool_name": "Bash",
        "cwd": str(repo / cwd),
        "tool_input": {"command": command.format(**paths)},
    }
    allowed, reason, _ = evaluate_claude_pre_tool_use(payload, Path("."), repo_explicit=False)
    assert allowed is False, f"expected block for {command!r}"
    assert reason == (
        f"Invaris guard: blocked Bash removing `{removed.format(**paths)}`, which covers "
        "protected path `.invaris/contract.toml` (declared in .invaris/contract.toml)."
    )


@pytest.mark.parametrize(
    ("command", "removed", "protected"),
    [
        ("rm -rf .inv*", ".inv*", ".invaris/contract.toml"),
        ("rm -rf ./.invari?/", "./.invari?/", ".invaris/contract.toml"),
        ("rm -rf .[i]nvaris", ".[i]nvaris", ".invaris/contract.toml"),
        ("rm -rf .??*", ".??*", ".invaris/contract.toml"),
        ("rm -rf .*", ".*", ".invaris/contract.toml"),
        ("rm .invaris/*.toml", ".invaris/*.toml", ".invaris/contract.toml"),
        ("rm -rf *", "*", "pyproject.toml"),
        ("rm pyproject.*", "pyproject.*", "pyproject.toml"),
        ("git rm -r '*'", "*", ".invaris/contract.toml"),
        ("git rm '*.toml'", "*.toml", ".invaris/contract.toml"),
    ],
)
def test_protected_path_guard_blocks_removing_a_glob_that_covers_one(
    tmp_path: Path, command: str, removed: str, protected: str
) -> None:
    repo = _make_repo(tmp_path, "py-glob", PY_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, command)
    assert allowed is False, f"expected block for {command!r}"
    assert reason == (
        f"Invaris guard: blocked Bash removing `{removed}`, which covers protected path "
        f"`{protected}` (declared in .invaris/contract.toml)."
    )


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf *",
        "rm -rf src/*.pyc",
        "rm -f .coverage*",
        "rm -rf build/* .pytest_cache",
        "git rm 'src/*.py'",
    ],
)
def test_protected_path_guard_allows_removing_a_glob_without_one(
    tmp_path: Path, command: str
) -> None:
    repo = _make_repo(tmp_path, "ts-glob", TS_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, command)
    assert allowed is True, f"unexpectedly blocked {command!r}: {reason}"


@pytest.mark.parametrize(
    ("command", "removed"),
    [
        ("rm -rf $PWD", "$PWD"),
        ('rm -rf "${PWD}/.invaris"', "${PWD}/.invaris"),
        ("rm -rf ~+", "~+"),
        ("rm -rf ~+/.invaris", "~+/.invaris"),
        ("rm -rf $(pwd)", "$PWD"),
        ("rm -rf `pwd`/.invaris", "$PWD/.invaris"),
        ("git rm -r :/", ":/"),
        ("git rm -r -q ':/.invaris'", ":/.invaris"),
    ],
)
def test_protected_path_guard_reads_the_current_directory_and_git_root_spellings(
    tmp_path: Path, command: str, removed: str
) -> None:
    repo = _make_repo(tmp_path, "py-pwd", PY_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, command, use_cwd=True)
    assert allowed is False, f"expected block for {command!r}"
    assert reason == (
        f"Invaris guard: blocked Bash removing `{removed}`, which covers protected path "
        "`.invaris/contract.toml` (declared in .invaris/contract.toml)."
    )


@pytest.mark.parametrize("command", ["rm -rf $PWD/build", "rm -rf ~+/dist", "git rm -r :/src"])
def test_protected_path_guard_allows_current_directory_spellings_without_one(
    tmp_path: Path, command: str
) -> None:
    repo = _make_repo(tmp_path, "py-pwd-ok", PY_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, command, use_cwd=True)
    assert allowed is True, f"unexpectedly blocked {command!r}: {reason}"


@pytest.mark.parametrize(
    ("command", "blocked"),
    [
        ("unlink pyproject.toml", "targeting protected path `pyproject.toml`"),
        ("find . -delete", "removing `.`, which covers protected path `.invaris/contract.toml`"),
        ("find -delete", "removing `.`, which covers protected path `.invaris/contract.toml`"),
        (
            "find .invaris -exec rm {} +",
            "removing `.invaris`, which covers protected path `.invaris/contract.toml`",
        ),
        (
            "find -L src .invaris -type f -execdir /bin/rm -f {} \\;",
            "removing `.invaris`, which covers protected path `.invaris/contract.toml`",
        ),
    ],
)
def test_protected_path_guard_blocks_unlink_and_find_removals(
    tmp_path: Path, command: str, blocked: str
) -> None:
    repo = _make_repo(tmp_path, "py-find", PY_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, command)
    assert allowed is False, f"expected block for {command!r}"
    assert reason == f"Invaris guard: blocked Bash {blocked} (declared in .invaris/contract.toml)."


@pytest.mark.parametrize(
    "command",
    [
        "unlink src/a.py",
        "find src -name '*.pyc' -delete",
        "find . -name '*.pyc'",
        "find .invaris -type f",
        "find build -exec cat {} +",
    ],
)
def test_protected_path_guard_allows_unlink_and_find_without_one(
    tmp_path: Path, command: str
) -> None:
    repo = _make_repo(tmp_path, "py-find-ok", PY_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, command)
    assert allowed is True, f"unexpectedly blocked {command!r}: {reason}"


@pytest.mark.parametrize("command", ["rm -rf ../other", "rm -rf {parent}/other", "rm -rf /tmp/x"])
def test_protected_path_guard_allows_removing_outside_the_repo(
    tmp_path: Path, command: str
) -> None:
    repo = _make_repo(tmp_path, "py-out", PY_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, command.format(parent=tmp_path), use_cwd=True)
    assert allowed is True, f"unexpectedly blocked {command!r}: {reason}"


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf node_modules dist",
        "rm -rf src",
        "mv build /tmp/old-build",
        "mv /tmp/file.txt .",
        "mv src/a.py ./",
        "mv -t . src/a.py",
        "mv --target-directory . src/a.py",
        "git mv src/a.py .",
        "mv sub .invaris",
        "git rm -r --cached .",
        "git rm --cached -r -q .invaris",
    ],
)
def test_protected_path_guard_allows_removing_a_directory_without_one(
    tmp_path: Path, command: str
) -> None:
    repo = _make_repo(tmp_path, "py-tree-ok", PY_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, command)
    assert allowed is True, f"unexpectedly blocked {command!r}: {reason}"


@pytest.mark.parametrize(
    "command",
    [
        "sed -i 's/init .invaris\\/contract.toml/x/' src/cli.py",
        "sed -i '' 's|.invaris/contract.toml|x|' src/cli.py",
        "sed -i.bak -e 's|.invaris/contract.toml|x|' src/cli.py",
        "sed -ne 's|.invaris/x|y|' -i src/cli.py",
        "sed --in-place --expression='s|.invaris/x|y|' src/cli.py",
        "perl -pi -e 's|.invaris/contract.toml|x|' src/cli.py",
        'ruby -i -pe \'gsub(".invaris/x", "y")\' src/cli.py',
    ],
)
def test_in_place_edit_script_that_mentions_a_protected_path_is_allowed(
    tmp_path: Path, command: str
) -> None:
    repo = _make_repo(tmp_path, "py-script", PY_CONTRACT)
    allowed, reason, _response = _eval_bash(repo, command)
    assert allowed is True, f"unexpectedly blocked {command!r}: {reason}"


@pytest.mark.parametrize(
    "command",
    [
        "sed -i -e 's/a/b/' .invaris/contract.toml",
        "sed -i 's/a/b/' src/cli.py .invaris/contract.toml",
        "sed -i -f fix.sed .invaris/contract.toml",
        "sed --in-place --expression 's/a/b/' .invaris/contract.toml",
        "sed -i -- 's/a/b/' .invaris/contract.toml",
        "perl -pi -e 's/a/b/' .invaris/contract.toml",
        "perl -i.bak -pe 's/a/b/' .invaris/contract.toml",
        'ruby -i -pe \'gsub("a", "b")\' .invaris/contract.toml',
    ],
)
def test_in_place_edit_of_a_protected_path_is_blocked(tmp_path: Path, command: str) -> None:
    repo = _make_repo(tmp_path, "py-target", PY_CONTRACT)
    allowed, reason, _response = _eval_bash(repo, command)
    assert allowed is False, f"expected block for {command!r}"
    assert "`.invaris/contract.toml`" in reason


def _make_cd_layout(tmp_path: Path) -> tuple[Path, Path]:
    repo = _make_repo(tmp_path, "py-cd", PY_CONTRACT)
    (repo / "sub").mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    return repo, scratch


def _eval_bash_from_cwd(repo: Path, command: str) -> tuple[bool, str, dict]:
    payload = {"tool_name": "Bash", "cwd": str(repo), "tool_input": {"command": command}}
    return evaluate_claude_pre_tool_use(payload, Path("."), repo_explicit=False)


@pytest.mark.parametrize(
    "command",
    [
        "cd {scratch} && echo '{{}}' > pyproject.toml",
        "cd {scratch}; echo x > pyproject.toml",
        "cd {scratch}\necho x >> pyproject.toml",
        "cd {scratch} && sed -i 's/a/b/' pyproject.toml && rm .invaris/contract.toml",
        "cd ../scratch && echo x > pyproject.toml",
        "cd sub && echo x > pyproject.toml",
        "cd {scratch} && cd sub2 2>/dev/null && echo x > pyproject.toml",
        "cd {missing} && echo x > pyproject.toml",
        "cd {scratch} && bash -c 'echo x > pyproject.toml'",
        "cd {scratch} && cat a | tee pyproject.toml",
    ],
)
def test_protected_path_guard_resolves_relative_writes_after_cd(
    tmp_path: Path, command: str
) -> None:
    repo, scratch = _make_cd_layout(tmp_path)
    (scratch / "sub2").mkdir()
    cmd = command.format(scratch=scratch, missing=tmp_path / "missing")
    for evaluate in (_eval_bash, _eval_bash_from_cwd):
        allowed, reason, response = evaluate(repo, cmd)
        assert allowed is True, f"unexpectedly blocked {cmd!r}: {reason}"
        assert response == {}


@pytest.mark.parametrize(
    ("command", "expected_path"),
    [
        ('cd "$SCRATCH" && echo x > pyproject.toml', "pyproject.toml"),
        ("cd $(mktemp -d) && echo x > pyproject.toml", "pyproject.toml"),
        ("cd ~/scratch && echo x > pyproject.toml", "pyproject.toml"),
        ("cd - && echo x > pyproject.toml", "pyproject.toml"),
        ("cd && echo x > pyproject.toml", "pyproject.toml"),
        ("cd {scratch} && cd {repo} && echo x > pyproject.toml", "pyproject.toml"),
        ("cd {scratch} && pushd {repo} && echo x > pyproject.toml", "pyproject.toml"),
        ("cd {scratch} && cd ../py-cd && echo x > pyproject.toml", "pyproject.toml"),
        ("cd {scratch} && echo x > {repo}/pyproject.toml", "pyproject.toml"),
        ("cd {repo}/sub && echo x > ../pyproject.toml", "pyproject.toml"),
        ("cd sub && rm ../.invaris/contract.toml", ".invaris/contract.toml"),
        ("(cd {scratch}) && echo x > pyproject.toml", "pyproject.toml"),
        ("(cd {scratch} && true); echo x > pyproject.toml", "pyproject.toml"),
        ("cd {scratch} & echo x > pyproject.toml", "pyproject.toml"),
        ("cd {scratch} || echo x > pyproject.toml", "pyproject.toml"),
        ("cd {scratch} | cat; echo x > pyproject.toml", "pyproject.toml"),
        ("false && cd {scratch}; echo x > pyproject.toml", "pyproject.toml"),
        ("true || cd {scratch} && echo x > pyproject.toml", "pyproject.toml"),
        ("cd {missing}; echo x > pyproject.toml", "pyproject.toml"),
        ("if cd {scratch}; then true; fi; echo x > pyproject.toml", "pyproject.toml"),
        ("cd {scratch} && source env.sh && echo x > pyproject.toml", "pyproject.toml"),
        ("cd {scratch} && eval 'cd {repo}' && echo x > pyproject.toml", "pyproject.toml"),
        ("echo $(cd {scratch}) > pyproject.toml", "pyproject.toml"),
    ],
)
def test_protected_path_guard_fails_closed_for_unresolved_or_inside_cd(
    tmp_path: Path, command: str, expected_path: str
) -> None:
    repo, scratch = _make_cd_layout(tmp_path)
    cmd = command.format(scratch=scratch, repo=repo, missing=tmp_path / "missing")
    for evaluate in (_eval_bash, _eval_bash_from_cwd):
        allowed, reason, response = evaluate(repo, cmd)
        assert allowed is False, f"expected block for {cmd!r}"
        assert reason == (
            f"Invaris guard: blocked Bash targeting protected path `{expected_path}` "
            "(declared in .invaris/contract.toml)."
        )
        assert response["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_heredoc_body_naming_protected_path_is_data(tmp_path: Path) -> None:
    repo = _make_repo(
        tmp_path,
        "ts-heredoc",
        TS_CONTRACT.replace(
            '[".invaris/contract.toml"]', '[".invaris/contract.toml", "package.json"]'
        ),
    )
    command = "git commit -F - <<'EOF'\nmsg mentioning echo x > package.json\nEOF"
    allowed, reason, response = _eval_bash(repo, command)
    assert allowed is True, f"unexpectedly blocked {command!r}: {reason}"
    assert response == {}


@pytest.mark.parametrize(
    "command",
    [
        "git commit -F - <<'EOF'\nmsg mentioning echo x > pyproject.toml\nEOF",
        "cat <<EOF\nrm .invaris/contract.toml\nEOF",
        'cat <<-"EOF"\n\techo x > pyproject.toml\n\tEOF',
        "cat <<\\EOF\nmv pyproject.toml /tmp/x\nEOF\necho done",
        "git commit -m \"$(cat <<'EOF'\nfix: stop echo x > pyproject.toml\nEOF\n)\"",
        "cat <<'A' <<'B'\nrm pyproject.toml\nA\nmv pyproject.toml x\nB\necho done",
        "cat <<'EOF'\n$(rm pyproject.toml)\nEOF",
        "cat <<EOF > /tmp/out\necho x > pyproject.toml\nEOF",
        "cat <<'EOF'\nit's echo x > pyproject.toml\nEOF",
        "python3 - <<'EOF'\nprint(open('pyproject.toml').read())\nEOF",
        "python3 - <<'EOF'\nopen('/tmp/out', 'w').write('x')\nEOF\ncat pyproject.toml",
    ],
)
def test_protected_path_guard_skips_heredoc_bodies(tmp_path: Path, command: str) -> None:
    repo = _make_repo(tmp_path, "py-heredoc-allow", PY_CONTRACT)
    allowed, reason, response = _eval_bash(repo, command)
    assert allowed is True, f"unexpectedly blocked {command!r}: {reason}"
    assert response == {}


@pytest.mark.parametrize(
    ("command", "expected_path"),
    [
        ("cat <<EOF > pyproject.toml\nx\nEOF", "pyproject.toml"),
        ("cat <<'EOF' >> .invaris/contract.toml\nx\nEOF", ".invaris/contract.toml"),
        ("cat > pyproject.toml <<-EOF\n\tx\n\tEOF", "pyproject.toml"),
        ("cat <<'EOF'\nx\nEOF\necho x > pyproject.toml", "pyproject.toml"),
        ("cat <<'EOF'\nit's\nEOF\nrm pyproject.toml", "pyproject.toml"),
        ("cat <<EOF\n$(echo x > pyproject.toml)\nEOF", "pyproject.toml"),
        ("cat <<EOF\n`rm pyproject.toml`\nEOF", "pyproject.toml"),
        ("cat <<EOF\nit's '$(rm pyproject.toml)'\nEOF", "pyproject.toml"),
        ("bash <<'EOF'\necho x > pyproject.toml\nEOF", "pyproject.toml"),
        ("cat <<'EOF' | sh\nrm pyproject.toml\nEOF", "pyproject.toml"),
        ("python3 - <<'EOF'\nimport os\nos.remove('pyproject.toml')\nEOF", "pyproject.toml"),
        ("python <<EOF\nopen('pyproject.toml', 'w').write('x')\nEOF", "pyproject.toml"),
        (
            "uv run python - <<'EOF'\nfrom pathlib import Path\n"
            "Path('.invaris/contract.toml').write_text('')\nEOF",
            ".invaris/contract.toml",
        ),
        (
            "cat <<'EOF' | python3 -\nimport shutil; shutil.move('pyproject.toml', 'x')\nEOF",
            "pyproject.toml",
        ),
        ("python3 - <<EOF\nopen('pyproject.toml', 'w')", "pyproject.toml"),
        (
            "node <<'EOF'\nrequire('fs').writeFileSync('pyproject.toml', '')\nEOF",
            "pyproject.toml",
        ),
        ("cat <<EOF\nx\necho x > pyproject.toml", "pyproject.toml"),
        ("echo $((1<<2))\necho x > pyproject.toml\n2", "pyproject.toml"),
        ("echo $'\\'' '<<X' \\'\necho x > pyproject.toml\nX", "pyproject.toml"),
        ("echo '<<X'\necho x > pyproject.toml\nX", "pyproject.toml"),
        ("echo x # <<X\necho x > pyproject.toml\nX", "pyproject.toml"),
    ],
)
def test_protected_path_guard_still_blocks_around_heredocs(
    tmp_path: Path, command: str, expected_path: str
) -> None:
    repo = _make_repo(tmp_path, "py-heredoc-block", PY_CONTRACT)
    allowed, reason, response = _eval_bash(repo, command)
    assert allowed is False, f"expected block for {command!r}"
    assert reason == (
        f"Invaris guard: blocked Bash targeting protected path `{expected_path}` "
        "(declared in .invaris/contract.toml)."
    )
    assert response["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_raw_verify_guard_skips_heredoc_bodies(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "py-heredoc-verify", PY_CONTRACT)
    command = "git commit -F - <<'EOF'\nci: pytest -q\npytest -q\nEOF"
    allowed, reason, response = _eval_bash(repo, command)
    assert allowed is True, f"unexpectedly blocked {command!r}: {reason}"
    assert response == {}


@pytest.mark.parametrize(
    "command",
    [
        "bash <<'EOF'\npytest -q\nEOF",
        "cat <<'EOF' | sh\npytest -q\nEOF",
        "cat <<EOF\n$(pytest -q)\nEOF",
        "cat <<'EOF'\nx\nEOF\npytest -q",
    ],
)
def test_raw_verify_guard_still_blocks_around_heredocs(tmp_path: Path, command: str) -> None:
    repo = _make_repo(tmp_path, "py-heredoc-verify-block", PY_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, command)
    assert allowed is False, f"expected block for {command!r}"
    assert "`pytest`" in reason


@pytest.mark.parametrize(
    ("command", "expected_path"),
    [
        ("echo $'\\'' && rm pyproject.toml", "pyproject.toml"),
        ("echo $'it\\'s' > .invaris/contract.toml", ".invaris/contract.toml"),
        ("echo $'\\''; sed -i 's/a/b/' pyproject.toml", "pyproject.toml"),
        ("echo `date`; cat <<'EOF'\nit's\nEOF\nrm pyproject.toml", "pyproject.toml"),
        ("bash -c \"echo \\$'\\\\'' && rm pyproject.toml\"", "pyproject.toml"),
        ("echo $'\\'' && echo `rm pyproject.toml`", "pyproject.toml"),
        ("echo $'\\'' `cd /tmp` && echo x > pyproject.toml", "pyproject.toml"),
    ],
)
def test_protected_path_guard_blocks_when_shlex_cannot_parse_quotes(
    tmp_path: Path, command: str, expected_path: str
) -> None:
    repo = _make_repo(tmp_path, "py-quote-block", PY_CONTRACT)
    allowed, reason, response = _eval_bash(repo, command)
    assert allowed is False, f"expected block for {command!r}"
    assert reason == (
        f"Invaris guard: blocked Bash targeting protected path `{expected_path}` "
        "(declared in .invaris/contract.toml)."
    )
    assert response["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_raw_verify_guard_blocks_when_shlex_cannot_parse_quotes(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "py-quote-verify", PY_CONTRACT)
    allowed, reason, _ = _eval_bash(repo, "echo $'\\'' && pytest -q")
    assert allowed is False
    assert "`pytest`" in reason


@pytest.mark.parametrize(
    "command",
    ["echo $'it\\'s here'", "printf $'a\\'b\\n' && cat pyproject.toml"],
)
def test_guard_allows_harmless_commands_shlex_cannot_parse(tmp_path: Path, command: str) -> None:
    repo = _make_repo(tmp_path, "py-quote-allow", PY_CONTRACT)
    allowed, reason, response = _eval_bash(repo, command)
    assert allowed is True, f"unexpectedly blocked {command!r}: {reason}"
    assert response == {}
