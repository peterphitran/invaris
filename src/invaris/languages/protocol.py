"""Language-neutral adapter protocol and domain types for Gates 0, 1, and 2."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from invaris.contract import Contract
from invaris.languages.ids import LanguageId
from invaris.snapshot import Snapshot
from invaris.verdict import CheckOutcome, Finding

MutantStatus = Literal["killed", "survived", "timeout", "error", "unevaluated"]


@dataclass(frozen=True)
class ToolchainProbe:
    ok: bool
    tool: str
    version: str = ""
    missing_reason: str | None = None


@dataclass(frozen=True)
class SuppressionRule:
    rule: str
    pattern: str
    description: str


@dataclass(frozen=True)
class CoverageReport:
    covered_lines: dict[str, set[int]] = field(default_factory=dict)
    executable_lines: dict[str, set[int]] = field(default_factory=dict)
    branch_arcs: dict[str, set[tuple[int, int]]] = field(default_factory=dict)
    test_impact: dict[str, set[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class TestRunOutcome:
    __test__ = False

    passed: bool
    inconclusive: bool
    total_tests: int
    failed_tests: int
    findings: list[Finding] = field(default_factory=list)
    coverage: CoverageReport | None = None
    summary: str = ""
    elapsed_ms: int = 0
    gaps: list[str] = field(default_factory=list)
    raw_output: str = ""


@dataclass(frozen=True)
class GenericMutant:
    mutant_id: str
    rel_path: str
    line: int
    col_offset: int
    operator: str
    original: str
    mutated: str
    mutated_source: str
    risk_score: int = 50
    risk_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class MutantOutcome:
    mutant: GenericMutant
    status: MutantStatus
    killing_test: str | None
    elapsed_ms: int
    detail: str = ""


@runtime_checkable
class StaticCheckRunner(Protocol):
    def run_static_checks(
        self,
        snapshot: Snapshot,
        contract: Contract,
        run_id: str,
        *,
        env: Mapping[str, str] | None = None,
    ) -> list[CheckOutcome]: ...


@runtime_checkable
class LanguageRunner(Protocol):
    def probe_toolchain(
        self,
        repo_root: Path,
        contract: Contract,
        env: Mapping[str, str] | None = None,
    ) -> ToolchainProbe: ...

    def discover_tests(self, snapshot: Snapshot, contract: Contract) -> list[str]: ...

    def run_tests_with_coverage(
        self,
        snapshot: Snapshot,
        contract: Contract,
        targets: list[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> TestRunOutcome: ...

    def run_base_probe(
        self,
        snapshot: Snapshot,
        contract: Contract,
        *,
        env: Mapping[str, str] | None = None,
    ) -> CheckOutcome | None: ...


@runtime_checkable
class MutationBackend(Protocol):
    def generate_mutants(
        self,
        rel_path: str,
        source: str,
        target_lines: set[int],
    ) -> list[GenericMutant]: ...

    def run_mutant(
        self,
        repo_root: Path,
        mutant: GenericMutant,
        test_targets: list[str],
        contract: Contract,
        *,
        env: Mapping[str, str] | None = None,
    ) -> MutantOutcome: ...


@runtime_checkable
class MirrorPreparer(Protocol):
    def prepare_mirror(self, source_root: Path, mirror_root: Path) -> None: ...


@runtime_checkable
class LanguageAdapter(Protocol):
    @property
    def language_id(self) -> LanguageId: ...

    @property
    def extensions(self) -> tuple[str, ...]: ...

    @property
    def test_globs(self) -> tuple[str, ...]: ...

    @property
    def integrity_globs(self) -> tuple[str, ...]: ...

    @property
    def suppression_rules(self) -> tuple[SuppressionRule, ...]: ...

    @property
    def skip_rules(self) -> tuple[SuppressionRule, ...]: ...

    @property
    def static_runner(self) -> StaticCheckRunner | None: ...

    @property
    def test_runner(self) -> LanguageRunner | None: ...

    @property
    def mutation_backend(self) -> MutationBackend | None: ...

    def probe_toolchain(
        self,
        snapshot: Snapshot,
        contract: Contract,
        env: Mapping[str, str] | None = None,
    ) -> ToolchainProbe: ...
