"""Python reference plugin wrapping the existing pytest, coverage, and AST mutation modules."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from invaris.adapters.base import run_command, to_rel_path
from invaris.adapters.pytest_cov import Gate1Result, run_gate1
from invaris.ast_mutator import generate_mutants as generate_ast_mutants
from invaris.base_probe import run_gate1_base_probe
from invaris.contract import Contract, resolve_repo_python
from invaris.evidence.store import EvidenceDB
from invaris.gate1.execution import collect_pytest_nodeids, probe_gate1_tools
from invaris.gate2.execution import parse_killing_test_from_output
from invaris.gate2.planning import build_mirror_pytest_cmd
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
from invaris.paths import normalize_posix_path
from invaris.primitives import Deadline, GateInconclusive
from invaris.pytest_targets import build_pytest_env, build_pytest_target_plan
from invaris.snapshot import Snapshot
from invaris.verdict import CHECK_INCONCLUSIVE, CHECK_PASS, CheckOutcome

SCRATCH_RUN_ID = "run_python_adapter"
TESTS_CHECK_ID = "gate1.tests"
BASE_PROBE_CHECK_ID = "gate1.base_probe"
TEST_FINDING_KINDS = frozenset({"test_failure", "fixture_error", "collection_error"})
DEFAULT_MUTANT_TIMEOUT_S = 30.0


def coverage_report_from_json(payload: str, repo_root: Path) -> CoverageReport:
    files = json.loads(payload).get("files") or {}
    covered: dict[str, set[int]] = {}
    executable: dict[str, set[int]] = {}
    arcs: dict[str, set[tuple[int, int]]] = {}
    for raw_path, entry in files.items():
        if not isinstance(entry, Mapping):
            continue
        rel = to_rel_path(raw_path, repo_root)
        executed = {int(n) for n in entry.get("executed_lines") or ()}
        missing = {int(n) for n in entry.get("missing_lines") or ()}
        covered[rel] = executed
        executable[rel] = executed | missing
        arcs[rel] = {
            (int(b[0]), int(b[1]))
            for b in entry.get("executed_branches") or ()
            if isinstance(b, (list, tuple)) and len(b) == 2
        }
    return CoverageReport(covered, executable, arcs, {})


def _run_legacy_gate1(
    snapshot: Snapshot,
    contract: Contract,
    env: Mapping[str, str] | None,
    *,
    base_probe: bool,
) -> tuple[Gate1Result, CoverageReport | None]:
    with tempfile.TemporaryDirectory(prefix="invaris-python-adapter-") as scratch:
        with EvidenceDB(Path(scratch)) as db:
            result = run_gate1(snapshot, contract, db, SCRATCH_RUN_ID, no_cache=True, env=env)
            if base_probe:
                run_gate1_base_probe(
                    snapshot, contract, db, SCRATCH_RUN_ID, result, no_cache=True, env=env
                )
            cov_path = db.run_dir(SCRATCH_RUN_ID) / "gate1.coverage.json"
            coverage = (
                coverage_report_from_json(cov_path.read_text(encoding="utf-8"), snapshot.repo_root)
                if cov_path.is_file()
                else None
            )
    return result, coverage


@dataclass(frozen=True)
class PythonLanguageRunner:
    def probe_toolchain(
        self,
        repo_root: Path,
        contract: Contract,
        env: Mapping[str, str] | None = None,
    ) -> ToolchainProbe:
        python_exe = resolve_repo_python(repo_root, contract)
        try:
            version, _elapsed_ms = probe_gate1_tools(
                python_exe, repo_root, contract.budgets.gate1_timeout_s, env
            )
        except GateInconclusive as exc:
            return ToolchainProbe(ok=False, tool=python_exe, missing_reason=exc.summary)
        return ToolchainProbe(ok=True, tool=python_exe, version=version)

    def discover_tests(self, snapshot: Snapshot, contract: Contract) -> list[str]:
        python_exe = resolve_repo_python(snapshot.repo_root, contract)
        with tempfile.TemporaryDirectory(prefix="invaris-python-adapter-") as scratch:
            with EvidenceDB(Path(scratch)) as db:
                collected = collect_pytest_nodeids(
                    python_exe,
                    snapshot.repo_root,
                    Path(scratch),
                    Deadline.start(contract.budgets.gate1_timeout_s),
                    db,
                    SCRATCH_RUN_ID,
                    None,
                    sitecustomize_dir=snapshot.sitecustomize_dir,
                    candidate_root=snapshot.source_repo_root,
                )
        return list(collected.nodeids)

    def run_tests_with_coverage(
        self,
        snapshot: Snapshot,
        contract: Contract,
        targets: list[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> TestRunOutcome:
        result, coverage = _run_legacy_gate1(snapshot, contract, env, base_probe=False)
        tests = next((o for o in result.outcomes if o.check_id == TESTS_CHECK_ID), None)
        if tests is None:
            return TestRunOutcome(
                passed=False,
                inconclusive=True,
                total_tests=result.total_tests,
                failed_tests=0,
                summary="Gate 1 produced no test outcome",
                elapsed_ms=result.elapsed_ms,
                gaps=list(result.gaps),
            )
        failing = [f for f in tests.findings if f.kind in TEST_FINDING_KINDS]
        return TestRunOutcome(
            passed=tests.status == CHECK_PASS,
            inconclusive=tests.status == CHECK_INCONCLUSIVE,
            total_tests=result.total_tests,
            failed_tests=sum(f.affected_tests or 1 for f in failing),
            findings=list(tests.findings),
            coverage=coverage,
            summary=tests.reason,
            elapsed_ms=result.elapsed_ms,
            gaps=list(result.gaps),
        )

    def run_base_probe(
        self,
        snapshot: Snapshot,
        contract: Contract,
        *,
        env: Mapping[str, str] | None = None,
    ) -> CheckOutcome | None:
        result, _coverage = _run_legacy_gate1(snapshot, contract, env, base_probe=True)
        return next((o for o in result.outcomes if o.check_id == BASE_PROBE_CHECK_ID), None)


@dataclass(frozen=True)
class PythonMutationBackend:
    def generate_mutants(
        self,
        rel_path: str,
        source: str,
        target_lines: set[int],
    ) -> list[GenericMutant]:
        return [
            GenericMutant(
                mutant_id=spec.mutant_id,
                rel_path=spec.file_path,
                line=spec.line_no,
                col_offset=spec.col_offset,
                operator=spec.operator,
                original=spec.original_snippet,
                mutated=spec.mutated_snippet,
                mutated_source=spec.mutated_source,
                risk_score=spec.risk_score,
                risk_reasons=spec.risk_reasons,
            )
            for spec in generate_ast_mutants(source, rel_path, set(target_lines))
        ]

    def run_mutant(
        self,
        repo_root: Path,
        mutant: GenericMutant,
        test_targets: list[str],
        contract: Contract,
        *,
        env: Mapping[str, str] | None = None,
    ) -> MutantOutcome:
        python_exe = resolve_repo_python(repo_root, contract)
        timeout_s = contract.gate2.per_mutant_timeout_s or DEFAULT_MUTANT_TIMEOUT_S
        with tempfile.TemporaryDirectory(prefix="invaris-python-mutant-") as scratch:
            plan = build_pytest_target_plan(test_targets, Path(scratch), tag="mutant")
            run_env = build_pytest_env(
                repo_root,
                base_env=env,
                include_plugin=plan.needs_plugin,
                nodeids_file=plan.nodeids_file,
            )
            result = run_command(
                build_mirror_pytest_cmd(python_exe, plan),
                cwd=repo_root,
                timeout_s=timeout_s,
                env=run_env,
            )
        if result.timed_out:
            return MutantOutcome(mutant, "timeout", None, result.elapsed_ms, result.error)
        if result.returncode == 0:
            return MutantOutcome(mutant, "survived", None, result.elapsed_ms)
        if result.returncode == 1:
            active = frozenset(normalize_posix_path(t).split("::", 1)[0] for t in test_targets)
            killer_file, killer_node = parse_killing_test_from_output(
                result.combined_output, active
            )
            return MutantOutcome(mutant, "killed", killer_node or killer_file, result.elapsed_ms)
        detail = result.error or f"pytest exited with code {result.returncode}"
        return MutantOutcome(mutant, "error", None, result.elapsed_ms, detail)


@dataclass(frozen=True)
class PythonLanguageAdapter:
    language_id: LanguageId = "python"
    extensions: tuple[str, ...] = EXTENSIONS_BY_LANGUAGE["python"]
    test_globs: tuple[str, ...] = ("**/test_*.py", "**/*_test.py", "**/conftest.py")
    integrity_globs: tuple[str, ...] = ("pyproject.toml", "tach.toml")
    suppression_rules: tuple[SuppressionRule, ...] = (
        SuppressionRule("inline_noqa", r"#\s*noqa", "Inline lint suppression added"),
        SuppressionRule(
            "inline_type_ignore", r"#\s*type:\s*ignore", "Type check suppression added"
        ),
        SuppressionRule("inline_tach_ignore", r"#\s*tach-ignore", "Architecture suppression added"),
    )
    skip_rules: tuple[SuppressionRule, ...] = (
        SuppressionRule("skipped_test", r"@pytest\.mark\.(skip|skipif|xfail)\b", "Test skip added"),
        SuppressionRule("skipped_test", r"\bpytest\.(skip|xfail)\(", "Test skip added"),
        SuppressionRule(
            "skipped_test", r"@unittest\.(skip|skipIf|skipUnless)\b", "Test skip added"
        ),
    )
    static_runner: StaticCheckRunner | None = None
    test_runner: LanguageRunner | None = PythonLanguageRunner()
    mutation_backend: MutationBackend | None = PythonMutationBackend()

    def probe_toolchain(
        self,
        snapshot: Snapshot,
        contract: Contract,
        env: Mapping[str, str] | None = None,
    ) -> ToolchainProbe:
        return PythonLanguageRunner().probe_toolchain(snapshot.repo_root, contract, env)


PYTHON_ADAPTER = PythonLanguageAdapter()
