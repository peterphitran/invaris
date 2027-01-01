"""TypeScript and JavaScript plugin: tsc and lint, Jest or Vitest coverage, syntax-aware mutants."""

from __future__ import annotations

import shlex
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Final

from invaris.adapters.base import (
    CommandResult,
    check_command_error,
    get_tool_version,
    inconclusive_outcome,
    run_command,
)
from invaris.contract import Contract, matches_any_glob
from invaris.languages.ids import EXTENSIONS_BY_LANGUAGE, LanguageId, namespaced_check_id
from invaris.languages.lcov import parse_lcov
from invaris.languages.protocol import (
    CoverageReport,
    GenericMutant,
    LanguageRunner,
    MutantOutcome,
    MutationBackend,
    StaticCheckRunner,
    SuppressionRule,
    TestRunOutcome,
    ToolchainProbe,
)
from invaris.languages.toolchain import fail_closed_outcome
from invaris.languages.ts_coverage import (
    CoverageFormatError,
    TestFailure,
    TestResults,
    parse_istanbul_coverage_json,
    parse_junit_results_xml,
    parse_test_results_json,
    parse_test_summary_text,
    parse_v8_coverage_json,
)
from invaris.languages.ts_diagnostics import parse_lint_output, parse_tsc_output, tsc_global_errors
from invaris.languages.ts_mutator import generate_ts_mutants
from invaris.languages.ts_tools import (
    PRINTED_TOTALS_FALLBACK_KINDS,
    TS_SOURCE_SUFFIXES,
    TSCONFIG,
    LintCommand,
    RunnerKind,
    TestCommand,
    build_repro_argv,
    build_test_argv,
    dependencies_not_installed,
    detect_lint_command,
    detect_test_command,
    install_command,
    link_node_modules,
    resolve_argv,
    run_environment,
    typecheck_command,
)
from invaris.snapshot import FileChange, Snapshot, list_repo_files
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_NA,
    CHECK_PASS,
    KIND_TAUTOLOGICAL_NEW_TESTS,
    CheckOutcome,
    Finding,
)

LANGUAGE: Final[LanguageId] = "typescript"
DEFAULT_MUTANT_TIMEOUT_S: Final = 60.0
ARCHIVE_TIMEOUT_S: Final = 60.0
AMBIGUOUS_STEMS: Final = frozenset({"index", "main"})
V8_REPORT_PATTERN: Final = "coverage-*.json"
ISTANBUL_REPORT: Final = "coverage-final.json"
LCOV_REPORT: Final = "lcov.info"

EXTENSIONS: Final = EXTENSIONS_BY_LANGUAGE[LANGUAGE]
TEST_GLOBS: Final = (
    *(f"**/*.test{ext}" for ext in EXTENSIONS),
    *(f"**/*.spec{ext}" for ext in EXTENSIONS),
    "**/__tests__/**",
)
INTEGRITY_GLOBS: Final = (
    "tsconfig.json",
    "tsconfig.*.json",
    "**/tsconfig.json",
    "**/tsconfig.*.json",
    "biome.json",
    "biome.jsonc",
    ".eslintrc",
    ".eslintrc.*",
    "eslint.config.*",
    "vitest.config.*",
    "vitest.workspace.*",
    "jest.config.*",
)
SUPPRESSION_RULES: Final = (
    SuppressionRule(
        "inline_ts_ignore",
        r"(?://|/\*+)\s*@ts-(?:ignore|expect-error|nocheck)\b",
        "Type check suppression added",
    ),
    SuppressionRule(
        "inline_eslint_disable",
        r"(?://|/\*+)\s*eslint-disable(?:-next-line|-line)?\b",
        "Lint suppression added",
    ),
    SuppressionRule(
        "inline_biome_ignore",
        r"(?://|/\*+)\s*biome-ignore\b",
        "Lint suppression added",
    ),
    SuppressionRule(
        "inline_coverage_ignore",
        r"(?://|/\*+)\s*(?:istanbul|c8|v8)\s+ignore\b",
        "Coverage exclusion added",
    ),
)
SKIP_RULES: Final = (
    SuppressionRule(
        "skipped_test",
        r"\.skip\s*\(|\b(?:test|it|describe|suite)\.(?:skip|skipIf|todo)\b",
        "Test skip added",
    ),
    SuppressionRule(
        "focused_test",
        r"\.only\s*\(|\b(?:test|it|describe|suite)\.only\b",
        "Focused test added",
    ),
    SuppressionRule(
        "skipped_test",
        r"(?:^|[;{}])\s*(?:xit|xdescribe|xtest)\s*\(",
        "Test skip added",
    ),
    SuppressionRule(
        "focused_test",
        r"(?:^|[;{}])\s*(?:fit|fdescribe)\s*\(",
        "Focused test added",
    ),
)


def is_test_file(rel_path: str, contract: Contract | None = None) -> bool:
    if not rel_path.endswith(EXTENSIONS):
        return False
    if matches_any_glob(rel_path, TEST_GLOBS):
        return True
    return contract is not None and matches_any_glob(
        rel_path, contract.integrity.protected_test_globs
    )


def _is_production_file(change: FileChange, contract: Contract) -> bool:
    return (
        change.path.endswith(EXTENSIONS)
        and change.working_content is not None
        and not is_test_file(change.path, contract)
        and not matches_any_glob(change.path, INTEGRITY_GLOBS)
    )


def _prepare_roots(snapshot: Snapshot) -> list[Path]:
    roots = [snapshot.repo_root]
    if snapshot.git_root != snapshot.repo_root:
        link_node_modules(snapshot.git_root, snapshot.repo_root)
        roots.append(snapshot.git_root)
    return roots


def _missing_tool_reason(name: str) -> str:
    return f"`{name}` was not found in node_modules/.bin or on PATH"


def _unresolved_reason(repo_root: Path, names: Sequence[str], reasons: Sequence[str]) -> str:
    if names and dependencies_not_installed(repo_root):
        listed = ", ".join(f"`{name}`" for name in names)
        return (
            "package.json dependencies are not installed "
            f"(no node_modules; {listed} not found); run `{install_command(repo_root)}`"
        )
    return "; ".join(reasons)


def _unresolved_probe(
    repo_root: Path, missing: list[str], runner: ToolchainProbe, test: TestCommand
) -> ToolchainProbe:
    names = list(missing)
    reasons = [_missing_tool_reason(name) for name in names]
    if not runner.ok and test.kind is not None:
        names.append(runner.tool)
        reasons.append(_missing_tool_reason(runner.tool))
    elif not runner.ok:
        reasons.append(runner.missing_reason or "no test runner available")
    return ToolchainProbe(
        ok=False,
        tool=", ".join(names) or runner.tool,
        missing_reason=_unresolved_reason(repo_root, names, reasons),
    )


@dataclass(frozen=True)
class GateCommands:
    typecheck: tuple[str, ...] | None
    lint: LintCommand | None
    test: TestCommand


def plan_gate_commands(
    repo_root: Path, contract: Contract, env: Mapping[str, str] | None
) -> GateCommands:
    command, configured = typecheck_command(contract)
    return GateCommands(
        typecheck=command if configured or (repo_root / TSCONFIG).is_file() else None,
        lint=detect_lint_command(repo_root, contract),
        test=detect_test_command([repo_root], contract, env=env),
    )


def _merge_reports(reports: Sequence[CoverageReport]) -> CoverageReport:
    covered: dict[str, set[int]] = {}
    executable: dict[str, set[int]] = {}
    arcs: dict[str, set[tuple[int, int]]] = {}
    for report in reports:
        for rel, lines in report.covered_lines.items():
            covered.setdefault(rel, set()).update(lines)
        for rel, lines in report.executable_lines.items():
            executable.setdefault(rel, set()).update(lines)
        for rel, pairs in report.branch_arcs.items():
            arcs.setdefault(rel, set()).update(pairs)
    return CoverageReport(covered, executable, arcs, {})


def _read_coverage(coverage_dir: Path, repo_root: Path) -> CoverageReport | None:
    istanbul = next(iter(sorted(coverage_dir.rglob(ISTANBUL_REPORT))), None)
    if istanbul is not None:
        return parse_istanbul_coverage_json(istanbul.read_text(encoding="utf-8"), repo_root)
    lcov = next(iter(sorted(coverage_dir.rglob(LCOV_REPORT))), None)
    if lcov is not None:
        try:
            return parse_lcov(lcov.read_text(encoding="utf-8"), repo_root)
        except ValueError as exc:
            raise CoverageFormatError(str(exc)) from exc
    v8_reports = [
        parse_v8_coverage_json(path.read_text(encoding="utf-8"), repo_root)
        for path in sorted(coverage_dir.rglob(V8_REPORT_PATTERN))
    ]
    return _merge_reports(v8_reports) if v8_reports else None


def _with_type_only_files(
    runner: ResolvedRunner,
    snapshot: Snapshot,
    contract: Contract,
    coverage: CoverageReport,
    env: Mapping[str, str] | None,
) -> CoverageReport:
    """Record changed files Bun's transpiler empties as measured with nothing to execute.

    Bun's lcov omits a file that only declares types, which would read as missing coverage.
    """
    if PurePosixPath(runner.argv[0]).name != "bun":
        return coverage
    executable = dict(coverage.executable_lines)
    covered = dict(coverage.covered_lines)
    for change in snapshot.changes:
        if (
            change.path in executable
            or change.path in covered
            or not change.path.endswith(TS_SOURCE_SUFFIXES)
            or not _is_production_file(change, contract)
        ):
            continue
        result = run_command(
            [runner.argv[0], "build", "--no-bundle", change.path],
            cwd=snapshot.repo_root,
            timeout_s=contract.budgets.gate1_timeout_s,
            env=run_environment(env),
        )
        if result.returncode == 0 and not result.stdout.strip():
            executable[change.path] = set()
            covered[change.path] = set()
    return CoverageReport(covered, executable, coverage.branch_arcs, coverage.test_impact)


def _read_results(
    results_file: Path, result: CommandResult, repo_root: Path, kind: RunnerKind
) -> TestResults | None:
    if results_file.is_file():
        try:
            text = results_file.read_text(encoding="utf-8")
            if results_file.suffix == ".xml" or text.lstrip().startswith("<"):
                return parse_junit_results_xml(text, repo_root)
            return parse_test_results_json(text, repo_root)
        except (OSError, CoverageFormatError):
            pass
    if kind not in PRINTED_TOTALS_FALLBACK_KINDS:
        return None
    return parse_test_summary_text(result.combined_output)


def _tail(result: CommandResult, limit: int = 160) -> str:
    text = " ".join(result.combined_output.split())
    return text[-limit:] if text else f"exit code {result.returncode}"


def _command_failure(result: CommandResult) -> str | None:
    if result.missing_binary:
        return result.error
    if result.timed_out:
        return result.error or "test command timed out"
    if result.error:
        return result.error
    return None


@dataclass(frozen=True)
class TypeScriptStaticRunner:
    def run_static_checks(
        self,
        snapshot: Snapshot,
        contract: Contract,
        run_id: str,
        *,
        env: Mapping[str, str] | None = None,
    ) -> list[CheckOutcome]:
        owned = [c for c in snapshot.changes if c.path.endswith(EXTENSIONS) and c.working_content]
        if not owned:
            return []
        roots = _prepare_roots(snapshot)
        plan = plan_gate_commands(snapshot.repo_root, contract, env)
        return [
            self._typecheck(snapshot, plan.typecheck, contract, owned, roots, env),
            self._lint(snapshot, plan.lint, contract, owned, roots, env),
        ]

    def _typecheck(
        self,
        snapshot: Snapshot,
        command: tuple[str, ...] | None,
        contract: Contract,
        owned: Sequence[FileChange],
        roots: Sequence[Path],
        env: Mapping[str, str] | None,
    ) -> CheckOutcome:
        check_id = namespaced_check_id(LANGUAGE, "typecheck")
        if command is None:
            if any(c.path.endswith(TS_SOURCE_SUFFIXES) for c in owned):
                return fail_closed_outcome(
                    check_id,
                    0,
                    "no_tsconfig",
                    "TypeScript files changed but no tsconfig.json exists",
                )
            return CheckOutcome(
                check_id=check_id, gate=0, status=CHECK_NA, reason="no tsconfig.json"
            )
        argv = resolve_argv(command, roots, env)
        if argv is None:
            return fail_closed_outcome(
                check_id, 0, "tool_missing", _missing_tool_reason(command[0])
            )
        version = get_tool_version(argv[:1], snapshot.repo_root, env=env)
        result = run_command(
            argv,
            cwd=snapshot.repo_root,
            timeout_s=contract.budgets.gate0_timeout_s,
            env=run_environment(env),
        )
        failure = check_command_error(result, check_id, 0, tool_version=version)
        if failure is not None:
            return failure
        if result.returncode == 0:
            return CheckOutcome(
                check_id=check_id,
                gate=0,
                status=CHECK_PASS,
                elapsed_ms=result.elapsed_ms,
                tool_elapsed_ms=result.elapsed_ms,
                tool_version=version,
                reason="typecheck clean",
                raw_output=result.combined_output,
            )
        output = f"{result.stdout}\n{result.stderr}"
        findings = parse_tsc_output(output, snapshot.repo_root)
        if findings:
            return CheckOutcome(
                check_id=check_id,
                gate=0,
                status=CHECK_FAIL,
                elapsed_ms=result.elapsed_ms,
                tool_elapsed_ms=result.elapsed_ms,
                tool_version=version,
                reason=f"{len(findings)} type error(s)",
                findings=findings,
                raw_output=result.combined_output,
            )
        globals_ = tsc_global_errors(output)
        detail = globals_[0] if globals_ else _tail(result)
        return inconclusive_outcome(
            check_id,
            0,
            "typecheck_config_error" if globals_ else "parse_error",
            f"typecheck exited {result.returncode} with no file diagnostics: {detail}",
            result,
            tool_version=version,
        )

    def _lint(
        self,
        snapshot: Snapshot,
        lint: LintCommand | None,
        contract: Contract,
        owned: Sequence[FileChange],
        roots: Sequence[Path],
        env: Mapping[str, str] | None,
    ) -> CheckOutcome:
        check_id = namespaced_check_id(LANGUAGE, "lint")
        if lint is None:
            return CheckOutcome(
                check_id=check_id, gate=0, status=CHECK_NA, reason="no biome or eslint config"
            )
        files = sorted(c.path for c in owned if (snapshot.repo_root / c.path).is_file())
        if not files:
            return CheckOutcome(check_id=check_id, gate=0, status=CHECK_NA, reason="no files")
        argv = resolve_argv(lint.argv, roots, env)
        if argv is None:
            return fail_closed_outcome(
                check_id, 0, "tool_missing", _missing_tool_reason(lint.argv[0])
            )
        version = get_tool_version(argv[:1], snapshot.repo_root, env=env)
        result = run_command(
            [*argv, *files],
            cwd=snapshot.repo_root,
            timeout_s=contract.budgets.gate0_timeout_s,
            env=run_environment(env),
        )
        failure = check_command_error(result, check_id, 0, tool_version=version)
        if failure is not None:
            return failure
        if result.returncode == 0:
            return CheckOutcome(
                check_id=check_id,
                gate=0,
                status=CHECK_PASS,
                elapsed_ms=result.elapsed_ms,
                tool_elapsed_ms=result.elapsed_ms,
                tool_version=version,
                reason="lint clean",
                raw_output=result.combined_output,
            )
        crashed = lint.kind == "eslint" and (result.returncode or 0) >= 2
        findings = (
            None
            if crashed
            else parse_lint_output(
                lint.kind, f"{result.stdout}\n{result.stderr}", snapshot.repo_root
            )
        )
        if findings:
            return CheckOutcome(
                check_id=check_id,
                gate=0,
                status=CHECK_FAIL,
                elapsed_ms=result.elapsed_ms,
                tool_elapsed_ms=result.elapsed_ms,
                tool_version=version,
                reason=f"{len(findings)} lint finding(s)",
                findings=findings,
                raw_output=result.combined_output,
            )
        return inconclusive_outcome(
            check_id,
            0,
            "lint_tool_error" if crashed else "parse_error",
            f"lint exited {result.returncode} with no parseable diagnostics: {_tail(result)}",
            result,
            tool_version=version,
        )


def _related(prod_rel: str, test_rel: str) -> bool:
    prod = PurePosixPath(prod_rel)
    test = PurePosixPath(test_rel)
    test_stem = test.name.rsplit(".", 1)[0]
    for marker in (".test", ".spec"):
        test_stem = test_stem.removesuffix(marker)
    if test_stem != prod.stem:
        return False
    if prod.stem not in AMBIGUOUS_STEMS:
        return True
    return test.parent in (prod.parent, prod.parent / "__tests__")


def _extract_base_archive(git_root: Path, base_sha: str, destination: Path) -> str | None:
    try:
        archive = subprocess.run(
            ["git", "archive", "--format=tar", base_sha],
            cwd=git_root,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=ARCHIVE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git archive failed: {exc}"
    if archive.returncode != 0:
        return (
            f"git archive {base_sha[:12]} failed: {archive.stderr.decode(errors='replace')[:160]}"
        )
    spool = destination.parent / "base.tar"
    spool.write_bytes(archive.stdout)
    try:
        with tarfile.open(spool) as tar:
            members = [m for m in tar.getmembers() if m.isfile() or m.isdir()]
            tar.extractall(destination, members=members, filter="data")
    except (OSError, tarfile.TarError) as exc:
        return f"base archive extraction failed: {exc}"
    return None


@dataclass(frozen=True)
class ResolvedRunner:
    kind: RunnerKind
    argv: list[str]
    display: str


def resolve_runner(
    repo_root: Path,
    roots: Sequence[Path],
    contract: Contract,
    env: Mapping[str, str] | None,
) -> ResolvedRunner | str:
    command = plan_gate_commands(repo_root, contract, env).test
    if command.kind is None:
        return "no supported test runner (vitest, jest, or bun) is configured"
    argv = resolve_argv(command.argv, roots, env)
    if argv is None:
        return _missing_tool_reason(command.argv[0])
    return ResolvedRunner(command.kind, argv, command.argv[0])


def _probe_runner(
    command: TestCommand,
    repo_root: Path,
    roots: Sequence[Path],
    env: Mapping[str, str] | None,
) -> ToolchainProbe:
    if command.kind is None:
        name = command.argv[0] if command.argv else "vitest"
        reason = (
            f"unsupported test runner `{name}`; configure vitest, jest, or bun"
            if command.argv
            else "no vitest or jest (or bun) test runner detected"
        )
        return ToolchainProbe(ok=False, tool=name, missing_reason=reason)
    name = command.argv[0]
    argv = resolve_argv(command.argv, roots, env)
    if argv is None:
        reason = _unresolved_reason(repo_root, [name], [_missing_tool_reason(name)])
        return ToolchainProbe(ok=False, tool=name, missing_reason=reason)
    return ToolchainProbe(
        ok=True, tool=name, version=get_tool_version(argv[:1], repo_root, env=env)
    )


def _repro_head(runner: ResolvedRunner, repo_root: Path) -> str:
    """Name the runner as a shell in the repo finds it: a path inside the repo, else its name."""
    binary = Path(runner.argv[0])
    if binary.is_relative_to(repo_root):
        return binary.relative_to(repo_root).as_posix()
    return runner.display


def _with_repro_commands(
    failures: Sequence[TestFailure], runner: ResolvedRunner, repo_root: Path
) -> list[Finding]:
    """Give each failure of a test the runner can rerun alone the command that reruns it."""
    command = [_repro_head(runner, repo_root), *runner.argv[1:]]
    out: list[Finding] = []
    for failure in failures:
        finding = failure.finding
        if failure.test is not None:
            argv = build_repro_argv(
                command, runner.kind, failure.test.file, failure.test.filter_name
            )
            finding = replace(finding, minimal_cmd=shlex.join(argv))
        out.append(finding)
    return out


def _results_filename(kind: RunnerKind) -> str:
    return "results.xml" if kind == "bun" else "results.json"


@dataclass(frozen=True)
class TypeScriptLanguageRunner:
    def probe_toolchain(
        self,
        repo_root: Path,
        contract: Contract,
        env: Mapping[str, str] | None = None,
    ) -> ToolchainProbe:
        command = plan_gate_commands(repo_root, contract, env).test
        return _probe_runner(command, repo_root, [repo_root], env)

    def discover_tests(self, snapshot: Snapshot, contract: Contract) -> list[str]:
        selected: set[str] = set()
        prod_paths: list[str] = []
        for change in snapshot.changes:
            if change.working_content is None or not change.path.endswith(EXTENSIONS):
                continue
            if is_test_file(change.path, contract):
                selected.add(change.path)
            elif _is_production_file(change, contract):
                prod_paths.append(change.path)
        if prod_paths:
            for rel in list_repo_files(snapshot.repo_root):
                if is_test_file(rel, contract) and any(_related(p, rel) for p in prod_paths):
                    selected.add(rel)
        return sorted(selected)

    def run_tests_with_coverage(
        self,
        snapshot: Snapshot,
        contract: Contract,
        targets: list[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> TestRunOutcome:
        roots = _prepare_roots(snapshot)
        runner = resolve_runner(snapshot.repo_root, roots, contract, env)
        if isinstance(runner, str):
            return _inconclusive_run(runner)
        with tempfile.TemporaryDirectory(prefix="invaris-ts-gate1-") as scratch:
            results_file = Path(scratch) / _results_filename(runner.kind)
            coverage_dir = Path(scratch) / "coverage"
            result = run_command(
                build_test_argv(runner.argv, runner.kind, targets, results_file, coverage_dir),
                cwd=snapshot.repo_root,
                timeout_s=contract.budgets.gate1_timeout_s,
                env=run_environment(env),
            )
            outcome = _judge_test_run(
                runner, snapshot, contract, env, result, results_file, coverage_dir
            )
        return replace(outcome, raw_output=result.combined_output)

    def run_base_probe(
        self,
        snapshot: Snapshot,
        contract: Contract,
        *,
        env: Mapping[str, str] | None = None,
    ) -> CheckOutcome | None:
        new_tests = sorted(
            c.path
            for c in snapshot.changes
            if c.base_content is None
            and c.working_content is not None
            and is_test_file(c.path, contract)
        )
        if not new_tests or not any(_is_production_file(c, contract) for c in snapshot.changes):
            return None
        check_id = namespaced_check_id(LANGUAGE, "base_probe")
        roots = _prepare_roots(snapshot)
        runner = resolve_runner(snapshot.repo_root, roots, contract, env)
        if isinstance(runner, str):
            return fail_closed_outcome(check_id, 1, "toolchain_missing", runner)
        with tempfile.TemporaryDirectory(prefix="invaris-ts-base-") as scratch:
            base_root = Path(scratch) / "base"
            base_root.mkdir()
            error = _extract_base_archive(snapshot.git_root, snapshot.base_sha, base_root)
            if error is not None:
                return fail_closed_outcome(check_id, 1, "base_checkout_failed", error)
            for change in snapshot.changes:
                if change.path in new_tests and change.working_content is not None:
                    target = base_root / change.path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(change.working_content, encoding="utf-8")
            link_node_modules(snapshot.git_root, base_root)
            results_file = Path(scratch) / _results_filename(runner.kind)
            result = run_command(
                build_test_argv(runner.argv, runner.kind, new_tests, results_file, None),
                cwd=base_root,
                timeout_s=contract.budgets.gate1_timeout_s,
                env=run_environment(env),
            )
            failure = _command_failure(result)
            results = (
                None if failure else _read_results(results_file, result, base_root, runner.kind)
            )
        if failure is not None:
            return fail_closed_outcome(
                check_id, 1, "base_probe_error", failure, elapsed_ms=result.elapsed_ms
            )
        if results is None or (result.returncode == 0 and results.total == 0):
            return fail_closed_outcome(
                check_id,
                1,
                "base_probe_error",
                f"base probe produced no usable results: {_tail(result)}",
                elapsed_ms=result.elapsed_ms,
            )
        if results.any_failure or result.returncode != 0:
            return CheckOutcome(
                check_id=check_id,
                gate=1,
                status=CHECK_PASS,
                elapsed_ms=result.elapsed_ms,
                tool_elapsed_ms=result.elapsed_ms,
                reason=f"{len(new_tests)} new test file(s) fail on base {snapshot.base_sha[:12]}",
            )
        short_sha = snapshot.base_sha[:12] or "base"
        finding = Finding(
            gate=1,
            kind=KIND_TAUTOLOGICAL_NEW_TESTS,
            attribution="patch_introduced",
            location=new_tests[0],
            rule=KIND_TAUTOLOGICAL_NEW_TESTS,
            summary=(
                f"0/{len(new_tests)} new test file(s) failed on untouched base ({short_sha}); "
                "none discriminate the production change."
            ),
            file_path=new_tests[0],
            affected_tests=len(new_tests),
            sample_tests=new_tests[:10],
            minimal_cmd=(
                f"{runner.display} test {new_tests[0]}"
                if runner.kind == "bun"
                else f"{runner.display} run {new_tests[0]}"
            ),
        )
        return CheckOutcome(
            check_id=check_id,
            gate=1,
            status=CHECK_FAIL,
            elapsed_ms=result.elapsed_ms,
            tool_elapsed_ms=result.elapsed_ms,
            reason=finding.summary[:160],
            findings=[finding],
        )


def _inconclusive_run(summary: str, elapsed_ms: int = 0) -> TestRunOutcome:
    return TestRunOutcome(
        passed=False,
        inconclusive=True,
        total_tests=0,
        failed_tests=0,
        summary=summary[:240],
        elapsed_ms=elapsed_ms,
    )


def _judge_test_run(
    runner: ResolvedRunner,
    snapshot: Snapshot,
    contract: Contract,
    env: Mapping[str, str] | None,
    result: CommandResult,
    results_file: Path,
    coverage_dir: Path,
) -> TestRunOutcome:
    failure = _command_failure(result)
    if failure is not None:
        return _inconclusive_run(failure, result.elapsed_ms)
    results = _read_results(results_file, result, snapshot.repo_root, runner.kind)
    if results is None:
        return _inconclusive_run(
            f"test results were not produced: {_tail(result)}", result.elapsed_ms
        )
    try:
        coverage = _read_coverage(coverage_dir, snapshot.repo_root)
    except (OSError, CoverageFormatError) as exc:
        return _inconclusive_run(f"coverage report unreadable: {exc}", result.elapsed_ms)
    if results.any_failure:
        return TestRunOutcome(
            passed=False,
            inconclusive=False,
            total_tests=results.total,
            failed_tests=results.failed + results.suite_errors,
            findings=_with_repro_commands(results.failures, runner, snapshot.repo_root),
            coverage=coverage,
            summary=(
                f"{results.failed} test(s) failed, {results.suite_errors} suite error(s) "
                f"of {results.total}"
            ),
            elapsed_ms=result.elapsed_ms,
        )
    if result.returncode != 0:
        return _inconclusive_run(
            f"runner exited {result.returncode} without reporting failures: {_tail(result)}",
            result.elapsed_ms,
        )
    if results.total == 0:
        return _inconclusive_run("the runner executed no tests", result.elapsed_ms)
    if coverage is None:
        return _inconclusive_run("no coverage report was produced", result.elapsed_ms)
    if runner.kind == "bun":
        coverage = _with_type_only_files(runner, snapshot, contract, coverage, env)
    return TestRunOutcome(
        passed=True,
        inconclusive=False,
        total_tests=results.total,
        failed_tests=0,
        coverage=coverage,
        summary=f"{results.passed} of {results.total} test(s) passed",
        elapsed_ms=result.elapsed_ms,
    )


@dataclass(frozen=True)
class TypeScriptMutationBackend:
    def generate_mutants(
        self,
        rel_path: str,
        source: str,
        target_lines: set[int],
    ) -> list[GenericMutant]:
        return generate_ts_mutants(rel_path, source, target_lines)

    def prepare_mirror(self, source_root: Path, mirror_root: Path) -> None:
        link_node_modules(source_root, mirror_root)

    def run_mutant(
        self,
        repo_root: Path,
        mutant: GenericMutant,
        test_targets: list[str],
        contract: Contract,
        *,
        env: Mapping[str, str] | None = None,
    ) -> MutantOutcome:
        runner = resolve_runner(repo_root, [repo_root], contract, env)
        if isinstance(runner, str):
            return MutantOutcome(mutant, "error", None, 0, runner)
        targets = sorted({t.split("::", 1)[0] for t in test_targets})
        if not targets:
            return MutantOutcome(mutant, "error", None, 0, "no test targets for mutant")
        timeout_s = contract.gate2.per_mutant_timeout_s or DEFAULT_MUTANT_TIMEOUT_S
        file_path = repo_root / mutant.rel_path
        original = file_path.read_bytes()
        t0 = time.monotonic()
        try:
            if original.decode("utf-8") != mutant.mutated_source:
                file_path.write_text(mutant.mutated_source, encoding="utf-8")
            with tempfile.TemporaryDirectory(prefix="invaris-ts-mutant-") as scratch:
                results_file = Path(scratch) / _results_filename(runner.kind)
                result = run_command(
                    build_test_argv(runner.argv, runner.kind, targets, results_file, None),
                    cwd=repo_root,
                    timeout_s=timeout_s,
                    env=run_environment(env),
                )
                results = _read_results(results_file, result, repo_root, runner.kind)
        finally:
            file_path.write_bytes(original)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if result.timed_out:
            return MutantOutcome(mutant, "timeout", None, elapsed_ms, result.error)
        failure = _command_failure(result)
        if failure is not None:
            return MutantOutcome(mutant, "error", None, elapsed_ms, failure)
        if result.returncode == 0:
            if results is not None and results.total == 0:
                return MutantOutcome(mutant, "error", None, elapsed_ms, "the runner ran no tests")
            return MutantOutcome(mutant, "survived", None, elapsed_ms)
        if results is not None and results.failed > 0:
            killer = results.failing_tests[0] if results.failing_tests else None
            return MutantOutcome(mutant, "killed", killer, elapsed_ms)
        if results is not None and results.suite_errors > 0:
            return MutantOutcome(
                mutant, "error", None, elapsed_ms, f"mutant broke the test suite: {_tail(result)}"
            )
        return MutantOutcome(
            mutant,
            "error",
            None,
            elapsed_ms,
            f"runner exited {result.returncode} without reporting failures: {_tail(result)}",
        )


@dataclass(frozen=True)
class TypeScriptLanguageAdapter:
    language_id: LanguageId = LANGUAGE
    extensions: tuple[str, ...] = EXTENSIONS
    test_globs: tuple[str, ...] = TEST_GLOBS
    integrity_globs: tuple[str, ...] = INTEGRITY_GLOBS
    suppression_rules: tuple[SuppressionRule, ...] = SUPPRESSION_RULES
    skip_rules: tuple[SuppressionRule, ...] = SKIP_RULES
    static_runner: StaticCheckRunner | None = TypeScriptStaticRunner()
    test_runner: LanguageRunner | None = TypeScriptLanguageRunner()
    mutation_backend: MutationBackend | None = TypeScriptMutationBackend()

    def probe_toolchain(
        self,
        snapshot: Snapshot,
        contract: Contract,
        env: Mapping[str, str] | None = None,
    ) -> ToolchainProbe:
        repo_root = snapshot.repo_root
        roots = _prepare_roots(snapshot)
        plan = plan_gate_commands(repo_root, contract, env)
        lint = plan.lint.argv if plan.lint is not None else None
        static = [(cmd[0], resolve_argv(cmd, roots, env)) for cmd in (plan.typecheck, lint) if cmd]
        usable = [(name, argv) for name, argv in static if argv is not None]
        missing = [name for name, argv in static if argv is None]
        runner = _probe_runner(plan.test, repo_root, roots, env)
        gate0_tool_uninstalled = bool(missing) and dependencies_not_installed(repo_root)
        if gate0_tool_uninstalled:
            return _unresolved_probe(repo_root, missing, runner, plan.test)
        if usable:
            name, argv = usable[0]
            version = get_tool_version(argv[:1], repo_root, env=env)
            return ToolchainProbe(ok=True, tool=name, version=version)
        if runner.ok:
            return runner
        return _unresolved_probe(repo_root, missing, runner, plan.test)


TYPESCRIPT_ADAPTER = TypeScriptLanguageAdapter()

__all__ = [
    "TYPESCRIPT_ADAPTER",
    "TypeScriptLanguageAdapter",
    "TypeScriptLanguageRunner",
    "TypeScriptMutationBackend",
    "TypeScriptStaticRunner",
    "is_test_file",
    "parse_istanbul_coverage_json",
    "parse_v8_coverage_json",
]
