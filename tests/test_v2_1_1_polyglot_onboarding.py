"""Tests for polyglot `invaris init`, `.invaris/.gitignore` onboarding, and Bun TS support."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from invaris.contract import init_repo, load_contract, parse_contract
from invaris.funnel import verify_patch
from invaris.gate1.generic import execute_generic_gate1
from invaris.integrity import check_integrity
from invaris.languages.gate0_generic import check_core_protected_paths
from invaris.languages.registry import get_adapter
from invaris.languages.ts_coverage import parse_junit_results_xml, parse_test_summary_text
from invaris.languages.ts_tools import detect_test_command, resolve_argv
from invaris.snapshot import FileChange, Snapshot, capture_snapshot
from invaris.verdict import CHECK_FAIL, CHECK_INCONCLUSIVE, CHECK_PASS, PASS


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )


def _init_git(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def test_polyglot_init_repo_detects_python_ts_bun_and_rust(tmp_path: Path) -> None:
    py_repo = _init_git(tmp_path, "py-repo")
    (py_repo / "pyproject.toml").write_text('[project]\nname = "py-pkg"\n', encoding="utf-8")
    py_info = init_repo(py_repo, scaffold_tach=False)
    py_text = (py_repo / ".invaris" / "contract.toml").read_text(encoding="utf-8")
    assert py_info["languages"] == ["python"]
    assert "languages =" not in py_text
    assert "[tools]" in py_text
    assert load_contract(py_repo).project.languages == ("python",)

    ts_node = _init_git(tmp_path, "ts-node")
    (ts_node / "package.json").write_text('{"name": "web-app"}\n', encoding="utf-8")
    (ts_node / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    ts_info = init_repo(ts_node, scaffold_tach=False)
    ts_text = (ts_node / ".invaris" / "contract.toml").read_text(encoding="utf-8")
    ts_contract = load_contract(ts_node)
    assert ts_info["languages"] == ["typescript"]
    assert ts_contract.project.name == "web-app"
    assert ts_contract.project.languages == ("typescript",)
    assert "[tools]" not in ts_text
    assert "package.json" in ts_contract.integrity.protected_paths
    assert "tsconfig*.json" in ts_contract.integrity.protected_paths
    assert ".invaris/contract.toml" in ts_contract.integrity.protected_paths
    assert "bun.lock" not in ts_contract.integrity.protected_paths

    ts_bun = _init_git(tmp_path, "ts-bun")
    (ts_bun / "package.json").write_text('{"name": "bun-bot"}\n', encoding="utf-8")
    (ts_bun / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    (ts_bun / "biome.json").write_text("{}\n", encoding="utf-8")
    (ts_bun / "bun.lock").write_text("{}\n", encoding="utf-8")
    init_repo(ts_bun, scaffold_tach=False)
    bun_contract = load_contract(ts_bun)
    assert bun_contract.project.name == "bun-bot"
    assert bun_contract.project.languages == ("typescript",)
    assert "bun.lock" in bun_contract.integrity.protected_paths
    assert "biome.json" in bun_contract.integrity.protected_paths

    rust_repo = _init_git(tmp_path, "rust-repo")
    (rust_repo / "Cargo.toml").write_text('[package]\nname = "fast-crate"\n', encoding="utf-8")
    rs_info = init_repo(rust_repo, scaffold_tach=False)
    rs_text = (rust_repo / ".invaris" / "contract.toml").read_text(encoding="utf-8")
    rs_contract = load_contract(rust_repo)
    assert rs_info["languages"] == ["rust"]
    assert rs_contract.project.name == "fast-crate"
    assert rs_contract.project.languages == ("rust",)
    assert "[tools]" not in rs_text
    assert "Cargo.toml" in rs_contract.integrity.protected_paths
    assert "clippy.toml" in rs_contract.integrity.protected_paths
    assert "rust-toolchain*" in rs_contract.integrity.protected_paths


def _init_ts_low_tier(tmp_path: Path, package_json: str) -> tuple[str, ...]:
    repo = _init_git(tmp_path, "ts-entry")
    (repo / "package.json").write_text(package_json, encoding="utf-8")
    (repo / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    for rel in ("src/index.ts", "src/main.ts", "src/cli.ts", "bin/run.sh"):
        (repo / rel).parent.mkdir(exist_ok=True)
        (repo / rel).write_text("\n", encoding="utf-8")
    init_repo(repo, scaffold_tach=False)
    return load_contract(repo).risk_tiers.low


@pytest.mark.parametrize(
    ("package_json", "entrypoints"),
    [
        ('{"scripts": {"start": "bun run src/index.ts"}}', ("src/index.ts",)),
        ('{"scripts": {"start": "bun --watch run ./src/index.ts"}}', ("src/index.ts",)),
        ('{"scripts": {"start": "bun run \'src/index.ts\'"}}', ("src/index.ts",)),
        ('{"scripts": {"start": "tsx src/main.ts"}}', ("src/main.ts",)),
        ('{"scripts": {"start": "tsx watch src/main.ts"}}', ("src/main.ts",)),
        ('{"scripts": {"start": "NODE_ENV=production node src/main.ts"}}', ("src/main.ts",)),
        (
            '{"main": "src/index.ts", "module": "./src/index.ts", "bin": "src/cli.ts", '
            '"scripts": {"start": "bun src/main.ts"}}',
            ("src/main.ts",),
        ),
    ],
)
def test_init_puts_the_typescript_entrypoint_in_the_low_tier(
    tmp_path: Path, package_json: str, entrypoints: tuple[str, ...]
) -> None:
    assert _init_ts_low_tier(tmp_path, package_json) == ("scripts/**", "docs/**", *entrypoints)


@pytest.mark.parametrize(
    "package_json",
    [
        "{}",
        "not json",
        "[]",
        '{"main": "./src/index.ts"}',
        '{"module": "src/index.ts"}',
        '{"bin": "src/cli.ts"}',
        '{"bin": {"a": "src/cli.ts", "b": "./src/main.ts"}}',
        '{"scripts": {"start": 2}}',
        '{"scripts": ["bun src/index.ts"]}',
        '{"scripts": {"dev": "bun src/index.ts"}}',
        '{"scripts": {"start": "node dist/index.js"}}',
        '{"scripts": {"start": "next start"}}',
        '{"scripts": {"start": "bun run serve"}}',
        '{"scripts": {"start": "bun build src/index.ts"}}',
        '{"scripts": {"start": "bun src/index.ts && bun src/main.ts"}}',
        '{"scripts": {"start": "node -r ./src/main.ts src/index.ts"}}',
        '{"scripts": {"start": "node --import ./src/main.ts src/index.ts"}}',
        '{"scripts": {"start": "bun src/index.ts \'unclosed"}}',
        '{"scripts": {"start": "bun src/missing.ts"}}',
        '{"scripts": {"start": "bun src"}}',
        '{"scripts": {"start": "bun bin/run.sh"}}',
    ],
)
def test_init_adds_no_entrypoint_it_cannot_tell(tmp_path: Path, package_json: str) -> None:
    assert _init_ts_low_tier(tmp_path, package_json) == ("scripts/**", "docs/**")


def test_init_adds_no_entrypoint_outside_the_repo(tmp_path: Path) -> None:
    (tmp_path / "outside.ts").write_text("export {};\n", encoding="utf-8")

    low = _init_ts_low_tier(tmp_path, '{"scripts": {"start": "bun ../outside.ts"}}')

    assert low == ("scripts/**", "docs/**")


def test_invaris_gitignore_initial_creation_exempt_but_tracked_edits_blocked(
    tmp_path: Path,
) -> None:
    repo = _init_git(tmp_path, "onboarding-repo")
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    contract = parse_contract(
        '[project]\nname = "demo"\nlanguages = ["typescript"]\n'
        '[integrity]\nprotected_paths = [".invaris/**"]\n'
    )

    untracked_snap = Snapshot(
        repo_root=repo,
        base_ref="HEAD",
        base_sha="abc123",
        candidate_hash="sha256:test1",
        changes=[
            FileChange(
                path=".invaris/.gitignore",
                status="?",
                base_sha256=None,
                working_sha256="111",
                base_content=None,
                working_content="evidence.db\n",
            )
        ],
    )
    assert check_core_protected_paths(untracked_snap, contract) is None
    assert check_integrity(untracked_snap, contract).status == CHECK_PASS

    (repo / ".invaris").mkdir()
    (repo / ".invaris" / ".gitignore").write_text("evidence.db\n", encoding="utf-8")
    _git(repo, "add", ".invaris/.gitignore")
    _git(repo, "commit", "-m", "track gitignore")

    modified_snap = Snapshot(
        repo_root=repo,
        base_ref="HEAD",
        base_sha="def456",
        candidate_hash="sha256:test2",
        changes=[
            FileChange(
                path=".invaris/.gitignore",
                status="M",
                base_sha256="111",
                working_sha256="222",
                base_content="evidence.db\n",
                working_content="evidence.db\n*.ts\n",
            )
        ],
    )
    core_mod = check_core_protected_paths(modified_snap, contract)
    assert core_mod is not None and core_mod.status == CHECK_FAIL
    assert check_integrity(modified_snap, contract).status == CHECK_FAIL

    deleted_snap = Snapshot(
        repo_root=repo,
        base_ref="HEAD",
        base_sha="def456",
        candidate_hash="sha256:test3",
        changes=[
            FileChange(
                path=".invaris/.gitignore",
                status="D",
                base_sha256="111",
                working_sha256=None,
                base_content="evidence.db\n",
                working_content=None,
            )
        ],
    )
    core_del = check_core_protected_paths(deleted_snap, contract)
    assert core_del is not None and core_del.status == CHECK_FAIL
    assert check_integrity(deleted_snap, contract).status == CHECK_FAIL


def test_ts_tools_bun_x_resolution_and_bun_runner_detection(tmp_path: Path) -> None:
    repo = tmp_path / "bun-tools"
    bin_dir = repo / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    fake_path = tmp_path / "bin"
    fake_path.mkdir()

    fake_bun = fake_path / "bun"
    fake_bun.write_text("#!/bin/sh\necho 1.4.5\n", encoding="utf-8")
    fake_bun.chmod(fake_bun.stat().st_mode | stat.S_IXUSR)

    for tool in ("tsc", "biome", "eslint"):
        script = bin_dir / tool
        script.write_text("#!/usr/bin/env node\nconsole.log('hi');\n", encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)

    env_bun_only = {"PATH": str(fake_path)}
    assert resolve_argv(("tsc", "--noEmit"), [repo], env=env_bun_only) == [
        str(fake_bun),
        "x",
        "tsc",
        "--noEmit",
    ]
    assert resolve_argv(("biome", "check"), [repo], env=env_bun_only) == [
        str(fake_bun),
        "x",
        "biome",
        "check",
    ]
    assert resolve_argv(("eslint", "--format", "json"), [repo], env=env_bun_only) == [
        str(fake_bun),
        "x",
        "eslint",
        "--format",
        "json",
    ]

    # Non-node script (e.g. native or shell mock) is executed directly.
    sh_tsc = bin_dir / "tsc"
    sh_tsc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    assert resolve_argv(("tsc", "--noEmit"), [repo], env=env_bun_only) == [
        str(sh_tsc),
        "--noEmit",
    ]

    # Bun runner detection via bun.lock, while vitest still takes precedence when declared.
    contract = parse_contract('[project]\nname = "b"\nlanguages = ["typescript"]\n')
    (repo / "package.json").write_text('{"name": "b"}\n', encoding="utf-8")
    (repo / "bun.lock").write_text("{}\n", encoding="utf-8")
    cmd = detect_test_command([repo], contract, env=env_bun_only)
    assert cmd.kind == "bun" and cmd.argv == ("bun", "test")

    (repo / "package.json").write_text(
        '{"devDependencies": {"vitest": "^2.0.0"}}\n', encoding="utf-8"
    )
    cmd_vitest = detect_test_command([repo], contract, env=env_bun_only)
    assert cmd_vitest.kind == "vitest"


def test_bun_junit_and_text_result_parsers(tmp_path: Path) -> None:
    junit = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<testsuites name="bun test" tests="2" failures="1">\n'
        f'  <testsuite name="math" file="{tmp_path / "tests/math.test.ts"}">\n'
        f'    <testcase name="ok" classname="math" file="{tmp_path / "tests/math.test.ts"}" />\n'
        f'    <testcase name="boom" classname="math" file="{tmp_path / "tests/math.test.ts"}">\n'
        '      <failure message="Expected: 3&#10;Received: 2">boom</failure>\n'
        "    </testcase>\n"
        "  </testsuite>\n"
        "</testsuites>\n"
    )
    parsed = parse_junit_results_xml(junit, tmp_path)
    assert parsed.total == 2 and parsed.passed == 1 and parsed.failed == 1
    assert parsed.failing_tests == ["tests/math.test.ts::math > boom"]
    assert parsed.findings and "Expected: 3" in parsed.findings[0].summary

    text_fail = "(pass) math > ok [0.01ms]\n(fail) math > boom [0.1ms]\n\n 1 pass\n 1 fail\n"
    parsed_text = parse_test_summary_text(text_fail)
    assert parsed_text is not None
    assert parsed_text.passed == 1 and parsed_text.failed == 1 and parsed_text.suite_errors == 0
    assert parsed_text.failing_tests == ["math > boom"]

    suite_err = "# Unhandled error between tests\n\n 0 pass\n 1 fail\n 1 error\n"
    parsed_err = parse_test_summary_text(suite_err)
    assert parsed_err is not None and parsed_err.suite_errors == 1 and parsed_err.any_failure


@pytest.mark.skipif(shutil.which("bun") is None, reason="bun binary not available on PATH")
def test_live_bun_gate1_and_gate2_end_to_end(tmp_path: Path) -> None:
    repo = _init_git(tmp_path, "live-bun")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "package.json").write_text(
        '{"name": "live-bun", "type": "module", "scripts": {"test": "bun test"}}\n',
        encoding="utf-8",
    )
    (repo / "bun.lock").write_text("{}\n", encoding="utf-8")
    (repo / "src" / "math.js").write_text(
        "export function clamp(x, limit) {\n"
        "  if (x > limit) {\n"
        "    return limit;\n"
        "  }\n"
        "  return x;\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "math.test.js").write_text(
        'import { expect, test } from "bun:test";\n'
        'import { clamp } from "../src/math.js";\n'
        'test("clamp returns value below limit", () => {\n'
        "  expect(clamp(2, 5)).toBe(2);\n"
        "});\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    text = cpath.read_text(encoding="utf-8").replace("high = []", 'high = ["src/**"]')
    cpath.write_text(text, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "invaris contract")

    # Add a new branch in src/math.js + tests covering every boundary so Gate 1 & Gate 2 pass.
    (repo / "src" / "math.js").write_text(
        "export function clamp(x, limit) {\n"
        "  if (x > limit) {\n"
        "    return limit;\n"
        "  }\n"
        "  if (x < 1) {\n"
        "    return -1;\n"
        "  }\n"
        "  return x;\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "math.test.js").write_text(
        'import { expect, test } from "bun:test";\n'
        'import { clamp } from "../src/math.js";\n'
        'test("clamp enforces lower and upper bounds", () => {\n'
        "  expect(clamp(2, 5)).toBe(2);\n"
        "  expect(clamp(5, 5)).toBe(5);\n"
        "  expect(clamp(6, 5)).toBe(5);\n"
        "  expect(clamp(1, 5)).toBe(1);\n"
        "  expect(clamp(0, 5)).toBe(-1);\n"
        "});\n",
        encoding="utf-8",
    )

    payload = verify_patch(repo, phase="final", all_gates=True)
    assert payload["verdict"] == PASS, payload
    assert payload["stopped_at_gate"] == 2
    assert any("gate1" in k for k in payload["gates"]), payload["gates"]
    assert any("gate2" in k for k in payload["gates"]), payload["gates"]


def _live_bun_ts_repo(tmp_path: Path, start: str | None = None) -> Path:
    repo = _init_git(tmp_path, "live-bun-ts")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    scripts = {"test": "bun test"} if start is None else {"start": start, "test": "bun test"}
    (repo / "package.json").write_text(
        json.dumps({"name": "live-bun-ts", "type": "module", "scripts": scripts}) + "\n",
        encoding="utf-8",
    )
    (repo / "bun.lock").write_text("{}\n", encoding="utf-8")
    (repo / "src" / "types.ts").write_text(
        "export interface Shape {\n  readonly side: number;\n}\n", encoding="utf-8"
    )
    (repo / "src" / "area.ts").write_text(
        'import type { Shape } from "./types.ts";\n\n'
        "export function area(s: Shape): number {\n  return s.side * s.side;\n}\n",
        encoding="utf-8",
    )
    (repo / "src" / "main.ts").write_text(
        'import { area } from "./area.ts";\n\nconsole.log(area({ side: 1 }));\n',
        encoding="utf-8",
    )
    (repo / "tests" / "area.test.ts").write_text(
        'import { expect, test } from "bun:test";\n'
        'import { area } from "../src/area.ts";\n'
        'test("area", () => {\n  expect(area({ side: 2 })).toBe(4);\n});\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    init_repo(repo, scaffold_tach=False)
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "invaris contract")
    (repo / "src" / "area.ts").write_text(
        'import type { Shape } from "./types.ts";\n\n'
        "export function area(s: Shape): number {\n"
        "  const side = Math.abs(s.side);\n  return side * side;\n}\n",
        encoding="utf-8",
    )
    return repo


def _live_gate1(repo: Path) -> tuple[str, list[str]]:
    run = execute_generic_gate1(
        get_adapter("typescript"), capture_snapshot(repo), load_contract(repo), "run_live"
    )
    [outcome] = run.outcomes
    return outcome.status, [f"{f.rule}: {f.summary}" for f in outcome.findings]


@pytest.mark.skipif(shutil.which("bun") is None, reason="bun binary not available on PATH")
def test_live_bun_gate1_passes_type_only_changes_bun_reports_no_coverage_for(
    tmp_path: Path,
) -> None:
    repo = _live_bun_ts_repo(tmp_path)
    (repo / "src" / "types.ts").write_text(
        "import type { Logger } from './logger.ts';\n\n"
        "export interface Shape {\n  readonly side: number;\n"
        "  // Display name; area() ignores it.\n  readonly label?: string;\n"
        "  log?(logger: Logger): void;\n}\n\nexport type Side = Shape['side'];\n",
        encoding="utf-8",
    )
    status, findings = _live_gate1(repo)
    assert (status, findings) == (CHECK_PASS, [])


@pytest.mark.skipif(shutil.which("bun") is None, reason="bun binary not available on PATH")
def test_live_bun_gate1_still_flags_runtime_code_no_test_loads(tmp_path: Path) -> None:
    repo = _live_bun_ts_repo(tmp_path)
    (repo / "src" / "main.ts").write_text(
        'import { area } from "./area.ts";\n\nconsole.log(area({ side: 2 }));\n',
        encoding="utf-8",
    )
    status, findings = _live_gate1(repo)
    assert (status, findings) == (
        CHECK_INCONCLUSIVE,
        [
            "no_coverage_data: 1 test(s) passed, but changed files have no coverage data. "
            "Add tests that load them, or list files tests cannot reach (such as an "
            "entrypoint) under [risk_tiers] low: src/main.ts"
        ],
    )


@pytest.mark.skipif(shutil.which("bun") is None, reason="bun binary not available on PATH")
def test_live_bun_gate1_passes_a_change_to_the_entrypoint_init_found(tmp_path: Path) -> None:
    repo = _live_bun_ts_repo(tmp_path, start="bun run src/main.ts")
    (repo / "src" / "main.ts").write_text(
        'import { area } from "./area.ts";\n\nconsole.log(area({ side: 2 }));\n',
        encoding="utf-8",
    )
    status, findings = _live_gate1(repo)
    assert (status, findings) == (CHECK_PASS, [])
