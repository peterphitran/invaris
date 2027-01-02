"""Rust language adapter: cargo check and clippy, llvm-cov Gate 1, and syntax-aware mutation."""

from __future__ import annotations

import subprocess
import tarfile
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import IO, Literal

from invaris.adapters.base import (
    CommandResult,
    check_command_error,
    get_tool_version,
    inconclusive_outcome,
    run_command,
)
from invaris.contract import Contract, matches_any_glob
from invaris.languages.ids import EXTENSIONS_BY_LANGUAGE, LanguageId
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
from invaris.languages.rust_cargo import (
    BUILD_TIMEOUT_FLOOR_S,
    DEFAULT_CHECK,
    DEFAULT_CLIPPY,
    DEFAULT_MUTANT_TIMEOUT_S,
    build_env,
    cargo_roots,
    configured_test_command,
    coverage_command,
    crate_relative,
    discover_integration_targets,
    ensure_json_messages,
    find_cargo_root,
    inline_target,
    inline_test_filters,
    integration_stem,
    plan_test_commands,
    split_target,
    tool_command,
    uses_nextest,
    worker_target_dir,
)
from invaris.languages.rust_mutator import generate_rust_mutants
from invaris.languages.rust_parsers import (
    MAX_SAMPLE_TESTS,
    TestSummary,
    compile_errors_touch,
    compile_failed,
    merge_coverage,
    parse_cargo_diagnostics,
    parse_coverage_payload,
    parse_test_summary,
)
from invaris.languages.toolchain import probe_executable
from invaris.snapshot import FileChange, Snapshot
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_INCONCLUSIVE,
    CHECK_PASS,
    CheckOutcome,
    Finding,
    FindingKind,
    make_tautological_finding,
)

PROBE_TIMEOUT_S = 15.0
ARCHIVE_TIMEOUT_S = 120.0
BASE_PROBE_CHECK_ID = "base_probe"
ProbeVerdict = Literal["discriminating", "tautological", "inconclusive"]
RUST_TEST_GLOBS = ("**/tests/**/*.rs", "**/*_test.rs", "**/tests.rs")
RUST_INTEGRITY_GLOBS = (
    "clippy.toml",
    ".clippy.toml",
    "**/clippy.toml",
    "**/.clippy.toml",
    "rust-toolchain",
    "rust-toolchain.toml",
    "**/rust-toolchain",
    "**/rust-toolchain.toml",
    ".cargo/config",
    ".cargo/config.toml",
    "**/.cargo/config",
    "**/.cargo/config.toml",
)


def _timeout(configured: float) -> float:
    return max(configured, BUILD_TIMEOUT_FLOOR_S)


def _rust_paths(snapshot: Snapshot) -> list[str]:
    exts = EXTENSIONS_BY_LANGUAGE["rust"]
    return [c.path for c in snapshot.changes if c.path.endswith(exts)]


def _is_test_path(contract: Contract, rel_path: str) -> bool:
    return matches_any_glob(rel_path, RUST_TEST_GLOBS) or matches_any_glob(
        rel_path, contract.integrity.protected_test_globs
    )


def _error_line(res: CommandResult) -> str:
    lines = [ln.strip() for ln in res.combined_output.splitlines() if ln.strip()]
    for line in lines:
        if line.startswith("error"):
            return line[:240]
    return (lines[-1] if lines else f"exit code {res.returncode}")[:240]


def _launch_failure(res: CommandResult, label: str) -> str | None:
    if res.missing_binary:
        return f"`{label}` was not found: {res.error}"
    if res.timed_out:
        return f"`{label}` timed out: {res.error}"
    if res.error:
        return f"`{label}` could not run: {res.error}"
    return None


@dataclass(frozen=True)
class RustStaticRunner:
    def run_static_checks(
        self,
        snapshot: Snapshot,
        contract: Contract,
        run_id: str,
        *,
        env: Mapping[str, str] | None = None,
    ) -> list[CheckOutcome]:
        return [
            self._run_tool("check", "typecheck", "check", DEFAULT_CHECK, snapshot, contract, env),
            self._run_tool("clippy", "lint", "clippy", DEFAULT_CLIPPY, snapshot, contract, env),
        ]

    def _run_tool(
        self,
        check_id: str,
        kind: FindingKind,
        tool_key: str,
        default: Sequence[str],
        snapshot: Snapshot,
        contract: Contract,
        env: Mapping[str, str] | None,
    ) -> CheckOutcome:
        cmd = ensure_json_messages(tool_command(contract, tool_key, default))
        changed = set(_rust_paths(snapshot))
        roots = cargo_roots(snapshot.repo_root, changed) or [snapshot.repo_root.resolve()]
        timeout_s = _timeout(contract.budgets.gate0_timeout_s)
        version = get_tool_version([cmd[0]], roots[0], env=env) if cmd else "unknown"
        findings: list[Finding] = []
        elapsed_ms = 0
        for root in roots:
            res = run_command(cmd, cwd=root, timeout_s=timeout_s, env=build_env(env))
            elapsed_ms += res.elapsed_ms
            launch_error = check_command_error(res, check_id, 0, tool_version=version)
            if launch_error is not None:
                return launch_error
            diagnostics = parse_cargo_diagnostics(
                res.stdout, snapshot.repo_root, root, changed, gate=0, kind=kind
            )
            findings.extend(diagnostics.findings)
            if res.returncode != 0 and not diagnostics.findings:
                return inconclusive_outcome(
                    check_id,
                    0,
                    "cargo_failed",
                    f"`{' '.join(cmd[:3])}` exited {res.returncode}: {_error_line(res)}",
                    res,
                    tool_version=version,
                )
        failed = bool(findings)
        return CheckOutcome(
            check_id=check_id,
            gate=0,
            status=CHECK_FAIL if failed else CHECK_PASS,
            elapsed_ms=elapsed_ms,
            tool_elapsed_ms=elapsed_ms,
            tool_version=version,
            reason=f"{len(findings)} {tool_key} error(s)" if failed else "",
            findings=findings,
        )


def _integration_changes(snapshot: Snapshot, contract: Contract) -> list[FileChange]:
    return [
        c
        for c in snapshot.changes
        if c.path.endswith(".rs")
        and c.base_content is None
        and c.working_content is not None
        and _is_test_path(contract, c.path)
        and integration_stem(c.path) is not None
    ]


def _production_rust_changes(snapshot: Snapshot, contract: Contract) -> list[FileChange]:
    return [
        c
        for c in snapshot.changes
        if c.path.endswith(".rs")
        and c.working_content is not None
        and not _is_test_path(contract, c.path)
    ]


def _extract_tar_safely(stream: IO[bytes], destination: Path) -> None:
    root = destination.resolve()
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            pure = PurePosixPath(member.name)
            if pure.is_absolute() or ".." in pure.parts:
                continue
            target = (root / member.name).resolve()
            if not target.is_relative_to(root):
                continue
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isreg():
                source = archive.extractfile(member)
                if source is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read())
                target.chmod(member.mode & 0o777 or 0o644)


class BaseCheckoutError(RuntimeError):
    pass


def checkout_base_tree(git_root: Path, base_sha: str, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile() as stderr_log:
        try:
            proc = subprocess.Popen(
                ["git", "-C", str(git_root), "archive", "--format=tar", base_sha],
                stdout=subprocess.PIPE,
                stderr=stderr_log,
                stdin=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise BaseCheckoutError(f"git archive could not start: {exc}") from exc
        if proc.stdout is None:
            raise BaseCheckoutError("git archive produced no output stream")
        try:
            _extract_tar_safely(proc.stdout, destination)
        except (tarfile.TarError, OSError) as exc:
            proc.kill()
            raise BaseCheckoutError(f"git archive stream was unreadable: {exc}") from exc
        finally:
            proc.stdout.close()
            try:
                proc.wait(timeout=ARCHIVE_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if proc.returncode != 0:
            stderr_log.seek(0)
            detail = stderr_log.read().decode("utf-8", "replace").strip()[:200]
            raise BaseCheckoutError(f"git archive {base_sha[:12]} failed: {detail}")


def _no_tests_outcome() -> TestRunOutcome:
    return TestRunOutcome(
        passed=False,
        inconclusive=True,
        total_tests=0,
        failed_tests=0,
        summary="no test summary was produced; the build may have failed",
    )


@dataclass(frozen=True)
class RustLanguageRunner:
    def probe_toolchain(
        self,
        repo_root: Path,
        contract: Contract,
        env: Mapping[str, str] | None = None,
    ) -> ToolchainProbe:
        cargo = probe_executable("cargo", repo_root, env)
        if not cargo.ok:
            return cargo
        subcommands: list[tuple[str, list[str]]] = []
        if uses_nextest(configured_test_command(contract)):
            subcommands.append(("cargo-nextest", ["cargo", "nextest", "--version"]))
        if "llvm-cov" in coverage_command(contract):
            subcommands.append(("cargo-llvm-cov", ["cargo", "llvm-cov", "--version"]))
        for name, cmd in subcommands:
            res = run_command(cmd, cwd=repo_root, timeout_s=PROBE_TIMEOUT_S, env=build_env(env))
            if res.returncode != 0:
                reason = _launch_failure(res, name) or f"`{name}` is not installed"
                return ToolchainProbe(False, name, missing_reason=reason)
        return cargo

    def discover_tests(self, snapshot: Snapshot, contract: Contract) -> list[str]:
        base = snapshot.repo_root
        rust_paths = _rust_paths(snapshot)
        targets: set[str] = set()
        for root in cargo_roots(base, rust_paths):
            targets.update(discover_integration_targets(base, root))
            prefix = crate_relative(base, root)
            for change in _production_rust_changes(snapshot, contract):
                if find_cargo_root(base, change.path) != root or change.working_content is None:
                    continue
                for test_filter in inline_test_filters(change.path, change.working_content, prefix):
                    targets.add(inline_target(change.path, test_filter))
        return sorted(targets)

    def run_tests_with_coverage(
        self,
        snapshot: Snapshot,
        contract: Contract,
        targets: list[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> TestRunOutcome:
        cmd = coverage_command(contract)
        timeout_s = _timeout(contract.budgets.gate1_timeout_s)
        roots = cargo_roots(snapshot.repo_root, _rust_paths(snapshot)) or [
            snapshot.repo_root.resolve()
        ]
        reports: list[CoverageReport] = []
        summaries: list[TestSummary] = []
        elapsed_ms = 0
        for root in roots:
            res = run_command(cmd, cwd=root, timeout_s=timeout_s, env=build_env(env))
            elapsed_ms += res.elapsed_ms
            launch_failure = _launch_failure(res, " ".join(cmd[:3]))
            if launch_failure is not None:
                return replace(_no_tests_outcome(), summary=launch_failure, elapsed_ms=elapsed_ms)
            summary = parse_test_summary(res.combined_output)
            summaries.append(summary)
            if summary.failed > 0:
                return self._failed_outcome(summary, elapsed_ms)
            if res.returncode != 0:
                detail = _error_line(res)
                return replace(
                    _no_tests_outcome(),
                    summary=f"`{' '.join(cmd[:3])}` exited {res.returncode}: {detail}",
                    elapsed_ms=elapsed_ms,
                )
            if not summary.found:
                return replace(
                    _no_tests_outcome(),
                    summary="test results could not be parsed from the runner output",
                    elapsed_ms=elapsed_ms,
                )
            try:
                reports.append(parse_coverage_payload(res.stdout, snapshot.repo_root, root))
            except (ValueError, TypeError, KeyError, IndexError) as exc:
                return replace(
                    _no_tests_outcome(),
                    summary=f"coverage data is missing or unreadable: {exc}",
                    elapsed_ms=elapsed_ms,
                )
        total = sum(s.total for s in summaries)
        return TestRunOutcome(
            passed=True,
            inconclusive=False,
            total_tests=total,
            failed_tests=0,
            coverage=merge_coverage(reports),
            summary=f"{total} test(s) passed",
            elapsed_ms=elapsed_ms,
        )

    @staticmethod
    def _failed_outcome(summary: TestSummary, elapsed_ms: int) -> TestRunOutcome:
        names = list(summary.failing_names[:MAX_SAMPLE_TESTS])
        listed = f": {', '.join(names)}" if names else ""
        text = f"{summary.failed} of {summary.total} test(s) failed{listed}"
        finding = Finding(
            gate=1,
            kind="test_failure",
            attribution="patch_introduced",
            location=names[0] if names else "",
            rule="test_failure",
            summary=text[:240],
            affected_tests=summary.failed,
            sample_tests=names,
        )
        return TestRunOutcome(
            passed=False,
            inconclusive=False,
            total_tests=summary.total,
            failed_tests=summary.failed,
            findings=[finding],
            summary=text,
            elapsed_ms=elapsed_ms,
        )

    def run_base_probe(
        self,
        snapshot: Snapshot,
        contract: Contract,
        *,
        env: Mapping[str, str] | None = None,
    ) -> CheckOutcome | None:
        probes = _integration_changes(snapshot, contract)
        if not probes or not snapshot.base_sha:
            return None
        if not _production_rust_changes(snapshot, contract):
            return None
        t0 = time.monotonic()
        timeout_s = _timeout(contract.budgets.gate1_timeout_s)
        base_cmd = configured_test_command(contract)
        with tempfile.TemporaryDirectory(prefix="invaris-rust-base-") as scratch:
            tree = Path(scratch) / "base"
            try:
                checkout_base_tree(snapshot.git_root, snapshot.base_sha, tree)
            except BaseCheckoutError as exc:
                return self._probe_inconclusive(str(exc), t0)
            for change in probes:
                dest = tree / change.path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(change.working_content or "", encoding="utf-8")
            by_root: dict[Path, list[FileChange]] = {}
            for change in probes:
                by_root.setdefault(find_cargo_root(tree, change.path), []).append(change)
            verdicts: list[ProbeVerdict] = []
            for root, changes in sorted(by_root.items()):
                stems = sorted({integration_stem(c.path) or "" for c in changes})
                cmd = [*base_cmd, "--no-fail-fast"]
                cmd = plan_test_commands(cmd, stems, [])[0]
                res = run_command(cmd, cwd=root, timeout_s=timeout_s, env=build_env(env))
                verdicts.append(self._classify_probe(res, [c.path for c in changes]))
        if "inconclusive" in verdicts:
            return self._probe_inconclusive("the new test could not be evaluated on base", t0)
        paths = sorted(c.path for c in probes)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if "discriminating" in verdicts:
            return CheckOutcome(
                check_id=BASE_PROBE_CHECK_ID,
                gate=1,
                status=CHECK_PASS,
                elapsed_ms=elapsed_ms,
                reason=f"new test(s) fail on base {snapshot.base_sha[:12]}",
            )
        finding = make_tautological_finding(snapshot.base_sha, paths, selection_mode="cargo_test")
        stems_text = " ".join(f"--test {integration_stem(p)}" for p in paths)
        finding = replace(finding, minimal_cmd=f"cargo test {stems_text}")
        return CheckOutcome(
            check_id=BASE_PROBE_CHECK_ID,
            gate=1,
            status=CHECK_FAIL,
            elapsed_ms=elapsed_ms,
            reason=finding.summary[:160],
            findings=[finding],
        )

    @staticmethod
    def _classify_probe(res: CommandResult, test_paths: Sequence[str]) -> ProbeVerdict:
        if _launch_failure(res, "cargo test") is not None:
            return "inconclusive"
        output = res.combined_output
        summary = parse_test_summary(output)
        if res.returncode == 0:
            return "tautological" if summary.found else "inconclusive"
        if summary.failed > 0:
            return "discriminating"
        if compile_failed(output) and compile_errors_touch(output, test_paths):
            return "discriminating"
        return "inconclusive"

    @staticmethod
    def _probe_inconclusive(reason: str, t0: float) -> CheckOutcome:
        return CheckOutcome(
            check_id=BASE_PROBE_CHECK_ID,
            gate=1,
            status=CHECK_INCONCLUSIVE,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            reason=reason[:160],
            findings=[
                Finding(
                    gate=1,
                    kind="tool_error",
                    attribution="environment",
                    location="",
                    rule="base_probe_error",
                    summary=reason[:240],
                )
            ],
        )


@dataclass(frozen=True)
class RustMutationBackend:
    def generate_mutants(
        self,
        rel_path: str,
        source: str,
        target_lines: set[int],
    ) -> list[GenericMutant]:
        return generate_rust_mutants(rel_path, source, set(target_lines))

    def run_mutant(
        self,
        repo_root: Path,
        mutant: GenericMutant,
        test_targets: list[str],
        contract: Contract,
        *,
        env: Mapping[str, str] | None = None,
    ) -> MutantOutcome:
        timeout_s = contract.gate2.per_mutant_timeout_s or DEFAULT_MUTANT_TIMEOUT_S
        crate = find_cargo_root(repo_root, mutant.rel_path)
        run_env = build_env(env, target_dir=worker_target_dir(env, repo_root))
        t0 = time.monotonic()
        for cmd in self._commands(repo_root, crate, test_targets, contract):
            remaining = timeout_s - (time.monotonic() - t0)
            if remaining <= 0:
                return MutantOutcome(mutant, "timeout", None, self._elapsed(t0), "budget spent")
            res = run_command(cmd, cwd=crate, timeout_s=remaining, env=run_env)
            if res.timed_out:
                return MutantOutcome(mutant, "timeout", None, self._elapsed(t0), res.error)
            launch_failure = _launch_failure(res, " ".join(cmd[:2]))
            if launch_failure is not None:
                return MutantOutcome(mutant, "error", None, self._elapsed(t0), launch_failure)
            if res.returncode == 0:
                continue
            return self._failed_run(mutant, res, t0)
        return MutantOutcome(mutant, "survived", None, self._elapsed(t0))

    @staticmethod
    def _elapsed(t0: float) -> int:
        return int((time.monotonic() - t0) * 1000)

    @staticmethod
    def _commands(
        repo_root: Path, crate: Path, test_targets: Sequence[str], contract: Contract
    ) -> list[list[str]]:
        stems: list[str] = []
        filters: list[str] = []
        for target in test_targets:
            path, test_filter = split_target(target)
            if find_cargo_root(repo_root, path) != crate:
                continue
            if test_filter is not None:
                filters.append(test_filter)
            elif (stem := integration_stem(path)) is not None:
                stems.append(stem)
        return plan_test_commands(
            configured_test_command(contract), sorted(set(stems)), sorted(set(filters))
        )

    def _failed_run(self, mutant: GenericMutant, res: CommandResult, t0: float) -> MutantOutcome:
        output = res.combined_output
        summary = parse_test_summary(output)
        elapsed = self._elapsed(t0)
        if summary.failed > 0:
            killer = summary.failing_names[0] if summary.failing_names else None
            return MutantOutcome(mutant, "killed", killer, elapsed)
        if compile_failed(output) and compile_errors_touch(output, [mutant.rel_path]):
            return MutantOutcome(mutant, "killed", None, elapsed, "unviable: rejected by compiler")
        detail = f"cargo exited {res.returncode}: {_error_line(res)}"
        return MutantOutcome(mutant, "error", None, elapsed, detail)


@dataclass(frozen=True)
class RustLanguageAdapter:
    language_id: LanguageId = "rust"
    extensions: tuple[str, ...] = EXTENSIONS_BY_LANGUAGE["rust"]
    test_globs: tuple[str, ...] = RUST_TEST_GLOBS
    integrity_globs: tuple[str, ...] = RUST_INTEGRITY_GLOBS
    suppression_rules: tuple[SuppressionRule, ...] = (
        SuppressionRule(
            "inline_allow",
            r"#!?\[\s*allow\s*\(",
            "Lint suppression attribute added",
        ),
        SuppressionRule(
            "inline_allow",
            r"#!?\[\s*cfg_attr\s*\([^\]]*\ballow\s*\(",
            "Conditional lint suppression attribute added",
        ),
    )
    skip_rules: tuple[SuppressionRule, ...] = (
        SuppressionRule("skipped_test", r"#\[\s*ignore\b", "Test ignore attribute added"),
    )
    static_runner: StaticCheckRunner | None = RustStaticRunner()
    test_runner: LanguageRunner | None = RustLanguageRunner()
    mutation_backend: MutationBackend | None = RustMutationBackend()

    def probe_toolchain(
        self,
        snapshot: Snapshot,
        contract: Contract,
        env: Mapping[str, str] | None = None,
    ) -> ToolchainProbe:
        return probe_executable("cargo", snapshot.repo_root, env)


RUST_ADAPTER = RustLanguageAdapter()
