"""Live TypeScript/Node and Rust/Cargo end-to-end smoke tests for Wave 3 (v2.0).

Normal offline `pytest` runs only the fast workflow/env-gate checks in this file
with zero skipped tests. Live toolchain tests are exposed only when
`INVARIS_RUN_TOOLCHAIN_SMOKE` enables `typescript` (`ts`), `rust` (`rs`), or
`1`/`all`, and fail immediately (never skip) if any required toolchain binary
is missing.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from invaris.funnel import verify_patch
from invaris.verdict import FAIL, PASS

REPO_ROOT = Path(__file__).resolve().parents[1]
SMOKE_ENV = "INVARIS_RUN_TOOLCHAIN_SMOKE"
TS_NODE_MODULES_ENV = "INVARIS_TS_SMOKE_NODE_MODULES"

TS_PACKAGE_JSON = """\
{
  "name": "wave3-ts-smoke",
  "private": true,
  "type": "module",
  "devDependencies": {
    "@biomejs/biome": "1.9.4",
    "@vitest/coverage-v8": "2.1.8",
    "typescript": "5.7.3",
    "vitest": "2.1.8"
  }
}
"""

TS_TSCONFIG = """\
{
  "compilerOptions": {
    "target": "ES2022",
    "module": "ESNext",
    "moduleResolution": "Bundler",
    "strict": true,
    "skipLibCheck": true,
    "noEmit": true
  },
  "include": ["src", "tests"]
}
"""

TS_BIOME_JSON = """\
{
  "linter": {
    "enabled": true,
    "rules": {
      "recommended": true
    }
  },
  "formatter": {
    "enabled": false
  }
}
"""

TS_CONTRACT = """\
[project]
name = "wave3-ts-smoke"
languages = ["typescript"]

[budgets]
gate0_timeout_s = 60
gate1_timeout_s = 60
gate2_timeout_s = 120
max_mutants_per_run = 20

[gate1]
high_min_branch_coverage = 80
medium_min_branch_coverage = 70
strict_diff_coverage = true
new_test_base_probe = "advisory"

[gate2]
max_workers = 2

[integrity]
protected_paths = [".invaris/contract.toml"]
forbid_new_skips = true

[risk_tiers]
high = ["src/**"]
low = ["tests/**"]
"""

TS_BASE_SRC = """\
export function fee(amount: number): number {
  if (amount <= 0) {
    return 0;
  }
  return amount + 5;
}
"""

TS_BASE_TEST = """\
import { describe, expect, it } from "vitest";
import { fee } from "../src/calc";

describe("fee", () => {
  it("handles non-positive and small amounts", () => {
    expect(fee(0)).toBe(0);
    expect(fee(10)).toBe(15);
  });
});
"""

TS_PATCH_SRC = """\
export function fee(amount: number): number {
  if (amount <= 0) {
    return 0;
  }
  if (amount > 100) {
    return amount + 20;
  }
  return amount + 5;
}
"""

TS_STRONG_TEST = """\
import { describe, expect, it } from "vitest";
import { fee } from "../src/calc";

describe("fee", () => {
  it("handles non-positive and small amounts", () => {
    expect(fee(0)).toBe(0);
    expect(fee(-5)).toBe(0);
    expect(fee(10)).toBe(15);
  });

  it("applies surcharge strictly above 100", () => {
    expect(fee(100)).toBe(105);
    expect(fee(101)).toBe(121);
  });
});
"""

TS_WEAK_TEST = """\
import { describe, expect, it } from "vitest";
import { fee } from "../src/calc";

describe("fee", () => {
  it("covers both branches without boundary check", () => {
    expect(fee(0)).toBe(0);
    expect(fee(10)).toBe(15);
    expect(fee(150)).toBe(170);
  });
});
"""

RUST_CARGO_TOML = """\
[package]
name = "wave3_rust_smoke"
version = "0.1.0"
edition = "2021"
"""

RUST_CONTRACT = """\
[project]
name = "wave3-rust-smoke"
languages = ["rust"]

[budgets]
gate0_timeout_s = 120
gate1_timeout_s = 120
gate2_timeout_s = 180
max_mutants_per_run = 20

[gate1]
high_min_branch_coverage = 80
medium_min_branch_coverage = 70
strict_diff_coverage = true
new_test_base_probe = "advisory"

[gate2]
max_workers = 2

[integrity]
protected_paths = [".invaris/contract.toml"]
forbid_new_skips = true

[risk_tiers]
high = ["src/**"]
low = ["tests/**"]
"""

RUST_BASE_SRC = """\
pub fn fee(amount: i32) -> i32 {
    if amount <= 0 {
        return 0;
    }
    amount + 5
}
"""

RUST_BASE_TEST = """\
use wave3_rust_smoke::fee;

#[test]
fn handles_base_cases() {
    assert_eq!(fee(0), 0);
    assert_eq!(fee(10), 15);
}
"""

RUST_PATCH_SRC = """\
pub fn fee(amount: i32) -> i32 {
    if amount <= 0 {
        return 0;
    }
    if amount > 100 {
        return amount + 20;
    }
    amount + 5
}
"""

RUST_STRONG_TEST = """\
use wave3_rust_smoke::fee;

#[test]
fn handles_base_and_surcharge_boundary() {
    assert_eq!(fee(0), 0);
    assert_eq!(fee(-5), 0);
    assert_eq!(fee(10), 15);
    assert_eq!(fee(100), 105);
    assert_eq!(fee(101), 121);
}
"""

RUST_WEAK_TEST = """\
use wave3_rust_smoke::fee;

#[test]
fn covers_branches_without_boundary() {
    assert_eq!(fee(0), 0);
    assert_eq!(fee(10), 15);
    assert_eq!(fee(150), 170);
}
"""


def _smoke_enabled(target: str, raw: str | None = None) -> bool:
    value = os.environ.get(SMOKE_ENV, "") if raw is None else raw
    tokens = {tok.strip().lower() for tok in value.split(",") if tok.strip()}
    if not tokens or tokens <= {"0", "false", "off", "no"}:
        return False
    if tokens & {"1", "true", "all", "yes"}:
        return True
    aliases = {
        "typescript": {"ts", "typescript", "node"},
        "rust": {"rs", "rust", "cargo"},
    }
    return bool(tokens & aliases[target])


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.name", "Smoke Test")
    _git(repo, "config", "user.email", "smoke@example.com")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")


def _resolve_ts_node_modules(tmp_path: Path) -> Path:
    preset = os.environ.get(TS_NODE_MODULES_ENV, "").strip()
    if preset:
        node_modules = Path(preset).resolve()
        assert (node_modules / ".bin" / "tsc").is_file(), f"missing tsc in {node_modules}"
        assert (node_modules / ".bin" / "vitest").is_file(), f"missing vitest in {node_modules}"
        return node_modules
    npm = shutil.which("npm")
    assert npm is not None, "npm is required when INVARIS_TS_SMOKE_NODE_MODULES is unset"
    install_dir = tmp_path / "_ts_tools"
    install_dir.mkdir(parents=True, exist_ok=True)
    (install_dir / "package.json").write_text(TS_PACKAGE_JSON, encoding="utf-8")
    subprocess.run(
        [npm, "install", "--no-audit", "--no-fund"],
        cwd=install_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return install_dir / "node_modules"


def _make_ts_smoke_repo(tmp_path: Path) -> Path:
    assert shutil.which("node") is not None, "node binary must be on PATH for TS live smoke tests"
    node_modules = _resolve_ts_node_modules(tmp_path)
    repo = tmp_path / "ts-repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / ".invaris").mkdir(parents=True)
    (repo / ".gitignore").write_text("node_modules/\n.invaris/\n", encoding="utf-8")
    (repo / "package.json").write_text(TS_PACKAGE_JSON, encoding="utf-8")
    (repo / "tsconfig.json").write_text(TS_TSCONFIG, encoding="utf-8")
    (repo / "biome.json").write_text(TS_BIOME_JSON, encoding="utf-8")
    (repo / ".invaris" / "contract.toml").write_text(TS_CONTRACT, encoding="utf-8")
    (repo / "src" / "calc.ts").write_text(TS_BASE_SRC, encoding="utf-8")
    (repo / "tests" / "calc.test.ts").write_text(TS_BASE_TEST, encoding="utf-8")
    _init_git_repo(repo)
    (repo / "node_modules").symlink_to(node_modules, target_is_directory=True)
    return repo


def _make_rust_smoke_repo(tmp_path: Path) -> Path:
    assert shutil.which("cargo") is not None, "cargo binary must be on PATH for Rust live smoke"
    assert shutil.which("rustc") is not None, "rustc binary must be on PATH for Rust live smoke"
    repo = tmp_path / "rust-repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / ".invaris").mkdir(parents=True)
    (repo / ".gitignore").write_text("/target\n.invaris/\n", encoding="utf-8")
    (repo / "Cargo.toml").write_text(RUST_CARGO_TOML, encoding="utf-8")
    (repo / ".invaris" / "contract.toml").write_text(RUST_CONTRACT, encoding="utf-8")
    (repo / "src" / "lib.rs").write_text(RUST_BASE_SRC, encoding="utf-8")
    (repo / "tests" / "fee_test.rs").write_text(RUST_BASE_TEST, encoding="utf-8")
    _init_git_repo(repo)
    return repo


def _run_ts_live_passing_patch_gates_0_1_2(tmp_path: Path) -> None:
    repo = _make_ts_smoke_repo(tmp_path)
    (repo / "src" / "calc.ts").write_text(TS_PATCH_SRC, encoding="utf-8")
    (repo / "tests" / "calc.test.ts").write_text(TS_STRONG_TEST, encoding="utf-8")

    verdict = verify_patch(repo, max_gate=2, no_cache=True)
    assert verdict["verdict"] == PASS, verdict
    assert verdict["stopped_at_gate"] == 2, verdict
    assert verdict["gates"]["typescript:gate0_static_integrity"].startswith(PASS)
    assert verdict["gates"]["typescript:gate1_behavior_coverage"].startswith(PASS)
    assert verdict["gates"]["typescript:gate2_diff_mutation"].startswith(PASS)
    assert verdict["findings"] == []


def _run_ts_live_gate0_type_error_biome_and_tamper(tmp_path: Path) -> None:
    repo = _make_ts_smoke_repo(tmp_path)

    (repo / "src" / "calc.ts").write_text(
        'export function fee(amount: number): number {\n  const bad: number = "x";\n'
        "  return amount + bad;\n}\n",
        encoding="utf-8",
    )
    type_err = verify_patch(repo, max_gate=0, no_cache=True)
    assert type_err["verdict"] == FAIL, type_err
    assert type_err["stopped_at_gate"] == 0
    assert any(
        f["kind"] == "typecheck"
        and f["rule"] == "TS2322"
        and f["location"].startswith("src/calc.ts:")
        for f in type_err["findings"]
    ), type_err

    (repo / "src" / "calc.ts").write_text(
        "export function fee(amount: number): number {\n  if (amount == 0) {\n    return 0;\n  }\n"
        "  return amount + 5;\n}\n",
        encoding="utf-8",
    )
    lint_err = verify_patch(repo, max_gate=0, no_cache=True)
    assert lint_err["verdict"] == FAIL, lint_err
    assert lint_err["stopped_at_gate"] == 0
    assert any(
        f["kind"] == "lint" and f["rule"] == "lint/suspicious/noDoubleEquals"
        for f in lint_err["findings"]
    ), lint_err

    (repo / "src" / "calc.ts").write_text(
        "export function fee(amount: number): number {\n  // @ts-ignore\n  return amount + 5;\n}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "calc.test.ts").write_text(
        'import { describe, expect, it } from "vitest";\nimport { fee } from "../src/calc";\n\n'
        'describe("fee", () => {\n  it.skip("skipped", () => {\n    expect(fee(10)).toBe(15);\n'
        "  });\n});\n",
        encoding="utf-8",
    )
    tamper = verify_patch(repo, max_gate=0, no_cache=True)
    assert tamper["verdict"] == FAIL, tamper
    rules = {f["rule"] for f in tamper["findings"]}
    assert {"inline_ts_ignore", "skipped_test"} <= rules, tamper


def _run_ts_live_gate1_failing_test_and_diff_coverage(tmp_path: Path) -> None:
    repo = _make_ts_smoke_repo(tmp_path)
    (repo / "src" / "calc.ts").write_text(TS_PATCH_SRC, encoding="utf-8")
    (repo / "tests" / "calc.test.ts").write_text(
        'import { describe, expect, it } from "vitest";\nimport { fee } from "../src/calc";\n\n'
        'describe("fee", () => {\n  it("fails", () => {\n    expect(fee(10)).toBe(999);\n'
        "  });\n});\n",
        encoding="utf-8",
    )
    failing = verify_patch(repo, max_gate=1, no_cache=True)
    assert failing["verdict"] == FAIL, failing
    assert failing["stopped_at_gate"] == 1
    assert any(f["kind"] == "test_failure" for f in failing["findings"]), failing

    (repo / "src" / "calc.ts").write_text(
        "export function fee(amount: number): number {\n"
        "  if (amount <= 0) {\n"
        "    return 0;\n"
        "  }\n"
        "  if (amount > 100) {\n"
        "    const extra = 20;\n"
        "    const adjusted = amount + extra;\n"
        "    return adjusted;\n"
        "  }\n"
        "  return amount + 5;\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "calc.test.ts").write_text(TS_BASE_TEST, encoding="utf-8")
    uncovered = verify_patch(repo, max_gate=1, no_cache=True)
    assert uncovered["verdict"] == FAIL, uncovered
    assert uncovered["stopped_at_gate"] == 1
    assert any(
        f["kind"] == "diff_coverage" and f["rule"] == "diff_line_coverage"
        for f in uncovered["findings"]
    ), uncovered


def _run_ts_live_gate2_surviving_mutant(tmp_path: Path) -> None:
    repo = _make_ts_smoke_repo(tmp_path)
    (repo / "src" / "calc.ts").write_text(TS_PATCH_SRC, encoding="utf-8")
    (repo / "tests" / "calc.test.ts").write_text(TS_WEAK_TEST, encoding="utf-8")

    verdict = verify_patch(repo, max_gate=2, no_cache=True)
    assert verdict["verdict"] == FAIL, verdict
    assert verdict["stopped_at_gate"] == 2
    assert verdict["gates"]["typescript:gate0_static_integrity"].startswith(PASS)
    assert verdict["gates"]["typescript:gate1_behavior_coverage"].startswith(PASS)
    assert verdict["gates"]["typescript:gate2_diff_mutation"].startswith(FAIL)
    assert any(
        f["kind"] == "surviving_mutant"
        and f["rule"] == "boundary_gt_to_ge"
        and f["location"].startswith("src/calc.ts:")
        for f in verdict["findings"]
    ), verdict


def _run_rust_live_passing_patch_gates_0_1_2(tmp_path: Path) -> None:
    repo = _make_rust_smoke_repo(tmp_path)
    (repo / "src" / "lib.rs").write_text(RUST_PATCH_SRC, encoding="utf-8")
    (repo / "tests" / "fee_test.rs").write_text(RUST_STRONG_TEST, encoding="utf-8")

    verdict = verify_patch(repo, max_gate=2, no_cache=True)
    assert verdict["verdict"] == PASS, verdict
    assert verdict["stopped_at_gate"] == 2, verdict
    assert verdict["gates"]["rust:gate0_static_integrity"].startswith(PASS)
    assert verdict["gates"]["rust:gate1_behavior_coverage"].startswith(PASS)
    assert verdict["gates"]["rust:gate2_diff_mutation"].startswith(PASS)
    assert verdict["findings"] == []


def _run_rust_live_gate0_compile_clippy_and_tamper(tmp_path: Path) -> None:
    repo = _make_rust_smoke_repo(tmp_path)

    (repo / "src" / "lib.rs").write_text(
        'pub fn fee(amount: i32) -> i32 {\n    let bad: i32 = "x";\n    amount + bad\n}\n',
        encoding="utf-8",
    )
    compile_err = verify_patch(repo, max_gate=0, no_cache=True)
    assert compile_err["verdict"] == FAIL, compile_err
    assert compile_err["stopped_at_gate"] == 0
    assert any(
        f["kind"] == "typecheck" and f["location"].startswith("src/lib.rs:")
        for f in compile_err["findings"]
    ), compile_err

    (repo / "src" / "lib.rs").write_text(
        "pub fn fee(amount: i32) -> i32 {\n"
        "    if amount == amount {\n"
        "        return 0;\n"
        "    }\n"
        "    amount + 5\n"
        "}\n",
        encoding="utf-8",
    )
    clippy_err = verify_patch(repo, max_gate=0, no_cache=True)
    assert clippy_err["verdict"] == FAIL, clippy_err
    assert clippy_err["stopped_at_gate"] == 0
    assert any(
        f["kind"] == "lint" and f["rule"].startswith("clippy::") for f in clippy_err["findings"]
    ), clippy_err

    (repo / "src" / "lib.rs").write_text(
        "#[allow(dead_code)]\n"
        "pub fn helper() -> i32 {\n"
        "    1\n"
        "}\n"
        "pub fn fee(amount: i32) -> i32 {\n"
        "    if amount <= 0 {\n"
        "        return 0;\n"
        "    }\n"
        "    amount + 5\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "fee_test.rs").write_text(
        "use wave3_rust_smoke::fee;\n\n"
        "#[test]\n"
        "#[ignore]\n"
        "fn skipped_case() {\n"
        "    assert_eq!(fee(10), 15);\n"
        "}\n",
        encoding="utf-8",
    )
    tamper = verify_patch(repo, max_gate=0, no_cache=True)
    assert tamper["verdict"] == FAIL, tamper
    rules = {f["rule"] for f in tamper["findings"]}
    assert {"inline_allow", "skipped_test"} <= rules, tamper


def _run_rust_live_gate1_failing_test_and_diff_coverage(tmp_path: Path) -> None:
    repo = _make_rust_smoke_repo(tmp_path)
    (repo / "src" / "lib.rs").write_text(RUST_PATCH_SRC, encoding="utf-8")
    (repo / "tests" / "fee_test.rs").write_text(
        "use wave3_rust_smoke::fee;\n\n"
        "#[test]\n"
        "fn failing_case() {\n"
        "    assert_eq!(fee(10), 999);\n"
        "}\n",
        encoding="utf-8",
    )
    failing = verify_patch(repo, max_gate=1, no_cache=True)
    assert failing["verdict"] == FAIL, failing
    assert failing["stopped_at_gate"] == 1
    assert any(f["kind"] == "test_failure" for f in failing["findings"]), failing

    (repo / "src" / "lib.rs").write_text(
        "pub fn fee(amount: i32) -> i32 {\n"
        "    if amount <= 0 {\n"
        "        return 0;\n"
        "    }\n"
        "    if amount > 100 {\n"
        "        let extra = 20;\n"
        "        let adjusted = amount + extra;\n"
        "        return adjusted;\n"
        "    }\n"
        "    amount + 5\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "fee_test.rs").write_text(RUST_BASE_TEST, encoding="utf-8")
    uncovered = verify_patch(repo, max_gate=1, no_cache=True)
    assert uncovered["verdict"] == FAIL, uncovered
    assert uncovered["stopped_at_gate"] == 1
    assert any(
        f["kind"] == "diff_coverage" and f["rule"] == "diff_line_coverage"
        for f in uncovered["findings"]
    ), uncovered


def _run_rust_live_gate2_surviving_mutant(tmp_path: Path) -> None:
    repo = _make_rust_smoke_repo(tmp_path)
    (repo / "src" / "lib.rs").write_text(RUST_PATCH_SRC, encoding="utf-8")
    (repo / "tests" / "fee_test.rs").write_text(RUST_WEAK_TEST, encoding="utf-8")

    verdict = verify_patch(repo, max_gate=2, no_cache=True)
    assert verdict["verdict"] == FAIL, verdict
    assert verdict["stopped_at_gate"] == 2
    assert verdict["gates"]["rust:gate0_static_integrity"].startswith(PASS)
    assert verdict["gates"]["rust:gate1_behavior_coverage"].startswith(PASS)
    assert verdict["gates"]["rust:gate2_diff_mutation"].startswith(FAIL)
    assert any(
        f["kind"] == "surviving_mutant"
        and f["rule"] == "boundary_flip"
        and f["location"].startswith("src/lib.rs:")
        for f in verdict["findings"]
    ), verdict


def test_toolchain_smoke_env_gate_parsing() -> None:
    assert not _smoke_enabled("typescript", "")
    assert not _smoke_enabled("rust", "0")
    assert not _smoke_enabled("typescript", "false")
    assert _smoke_enabled("typescript", "1")
    assert _smoke_enabled("rust", "1")
    assert _smoke_enabled("typescript", "all")
    assert _smoke_enabled("rust", "all")
    assert _smoke_enabled("typescript", "typescript")
    assert not _smoke_enabled("rust", "typescript")
    assert _smoke_enabled("rust", "rust")
    assert not _smoke_enabled("typescript", "rust")
    assert _smoke_enabled("typescript", "ts,rust")
    assert _smoke_enabled("rust", "ts,rust")


def test_ci_workflow_defines_live_wave3_ts_and_rust_smoke_jobs() -> None:
    ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "wave3-ts-smoke:" in ci_yml
    assert "wave3-rust-smoke:" in ci_yml
    assert "INVARIS_RUN_TOOLCHAIN_SMOKE" in ci_yml
    assert "INVARIS_TS_SMOKE_NODE_MODULES" in ci_yml
    assert "vitest" in ci_yml
    assert "@vitest/coverage-v8" in ci_yml
    assert "taiki-e/install-action@cargo-llvm-cov" in ci_yml
    assert "llvm-tools-preview" in ci_yml
    assert "tests/test_v2_0_toolchain_smoke.py" in ci_yml
    assert "skipped" in ci_yml


if _smoke_enabled("typescript"):
    test_ts_live_passing_patch_gates_0_1_2 = _run_ts_live_passing_patch_gates_0_1_2
    test_ts_live_gate0_type_error_biome_and_tamper = _run_ts_live_gate0_type_error_biome_and_tamper
    test_ts_live_gate1_failing_test_and_diff_coverage = (
        _run_ts_live_gate1_failing_test_and_diff_coverage
    )
    test_ts_live_gate2_surviving_mutant = _run_ts_live_gate2_surviving_mutant

if _smoke_enabled("rust"):
    test_rust_live_passing_patch_gates_0_1_2 = _run_rust_live_passing_patch_gates_0_1_2
    test_rust_live_gate0_compile_clippy_and_tamper = _run_rust_live_gate0_compile_clippy_and_tamper
    test_rust_live_gate1_failing_test_and_diff_coverage = (
        _run_rust_live_gate1_failing_test_and_diff_coverage
    )
    test_rust_live_gate2_surviving_mutant = _run_rust_live_gate2_surviving_mutant
