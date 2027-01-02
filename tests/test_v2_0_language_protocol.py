"""v2.0 Phase 0: language-neutral Gate 0/1/2 adapter protocol and Python reference plugin."""

from __future__ import annotations

import ast
import hashlib
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from _helpers import tree_hashes
from invaris.ast_mutator import generate_mutants as legacy_generate_mutants
from invaris.contract import (
    Contract,
    ContractError,
    ProjectConfig,
    init_repo,
    parse_contract,
)
from invaris.funnel import verify_patch
from invaris.gate1.generic import execute_generic_gate1, run_generic_gate1
from invaris.gate2.generic import RankedMutant, rank_mutants, run_generic_gate2
from invaris.languages.detect import (
    detect_repo_languages,
    narrow_snapshot,
    partition_changes_by_language,
    resolve_active_languages,
)
from invaris.languages.gate0_generic import run_generic_gate0
from invaris.languages.ids import (
    EXTENSIONS_BY_LANGUAGE,
    SUPPORTED_LANGUAGES,
    LanguageId,
    language_for_path,
)
from invaris.languages.protocol import (
    CoverageReport,
    GenericMutant,
    LanguageAdapter,
    LanguageRunner,
    MutantOutcome,
    MutationBackend,
    StaticCheckRunner,
    SuppressionRule,
    TestRunOutcome,
    ToolchainProbe,
)
from invaris.languages.python_adapter import (
    PYTHON_ADAPTER,
    PythonLanguageRunner,
    PythonMutationBackend,
)
from invaris.languages.registry import (
    LANGUAGE_REGISTRY,
    get_adapter,
    list_adapters,
    override_adapters,
    register_adapter,
)
from invaris.languages.typescript_adapter import TYPESCRIPT_ADAPTER
from invaris.snapshot import FileChange, Snapshot
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_INCONCLUSIVE,
    CHECK_NA,
    CHECK_PASS,
    FAIL,
    INCONCLUSIVE,
    PASS,
    CheckOutcome,
)


@contextmanager
def unregistered_language(language: LanguageId) -> Iterator[None]:
    saved = LANGUAGE_REGISTRY.pop(language)
    try:
        yield
    finally:
        LANGUAGE_REGISTRY[language] = saved


REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "src" / "invaris"
FAKE_PATH = "web/core.ts"
FAKE_TEST_PATH = "web/core.test.ts"
FAKE_LINES = 10
FAKE_SOURCE = "".join(f"const v{i} = {i};\n" for i in range(1, FAKE_LINES + 1))


def _contract(**overrides: Any) -> Contract:
    base = parse_contract(
        '[project]\nname = "demo"\n\n[tools]\ntest = ["pytest"]\n\n'
        '[risk_tiers]\nhigh = ["web/**"]\nmedium = ["src/**"]\n'
    )
    return replace(base, **overrides)


def _change(path: str, content: str | None, base: str | None = None) -> FileChange:
    sha = hashlib.sha256(content.encode()).hexdigest() if content is not None else None
    return FileChange(
        path=path,
        status="M" if base is not None else "A",
        base_content=base,
        working_content=content,
        base_sha256=None,
        working_sha256=sha,
    )


def _snapshot(root: Path, *changes: FileChange) -> Snapshot:
    return Snapshot(
        repo_root=root,
        base_ref="HEAD",
        base_sha="a" * 40,
        candidate_hash="sha256:test",
        changes=list(changes),
    )


@dataclass(frozen=True)
class FakeStatic:
    outcomes: tuple[CheckOutcome, ...] = ()

    def run_static_checks(
        self,
        snapshot: Snapshot,
        contract: Contract,
        run_id: str,
        *,
        env: Mapping[str, str] | None = None,
    ) -> list[CheckOutcome]:
        return list(self.outcomes)


@dataclass(frozen=True)
class FakeRunner:
    toolchain_ok: bool = True
    tests: tuple[str, ...] = (FAKE_TEST_PATH + "::works",)
    failing: bool = False
    inconclusive: bool = False
    covered: frozenset[int] = frozenset(range(1, FAKE_LINES + 1))
    report_coverage: bool = True
    probe_outcome: CheckOutcome | None = None
    probe_calls: list[str] = field(default_factory=list)

    def probe_toolchain(
        self,
        repo_root: Path,
        contract: Contract,
        env: Mapping[str, str] | None = None,
    ) -> ToolchainProbe:
        if not self.toolchain_ok:
            return ToolchainProbe(False, "fake-runner", missing_reason="fake-runner is missing")
        return ToolchainProbe(True, "fake-runner", "1.0")

    def discover_tests(self, snapshot: Snapshot, contract: Contract) -> list[str]:
        return list(self.tests)

    def run_tests_with_coverage(
        self,
        snapshot: Snapshot,
        contract: Contract,
        targets: list[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> TestRunOutcome:
        coverage = (
            CoverageReport(
                covered_lines={FAKE_PATH: set(self.covered)},
                executable_lines={FAKE_PATH: set(range(1, FAKE_LINES + 1))},
                test_impact={FAKE_PATH: set(self.tests)},
            )
            if self.report_coverage
            else CoverageReport()
        )
        return TestRunOutcome(
            passed=not self.failing and not self.inconclusive,
            inconclusive=self.inconclusive,
            total_tests=len(targets),
            failed_tests=1 if self.failing else 0,
            coverage=coverage,
            summary="fake run",
        )

    def run_base_probe(
        self,
        snapshot: Snapshot,
        contract: Contract,
        *,
        env: Mapping[str, str] | None = None,
    ) -> CheckOutcome | None:
        self.probe_calls.append("probe")
        return self.probe_outcome


@dataclass(frozen=True)
class FakeBackend:
    survivors: frozenset[int] = frozenset()
    crashes: frozenset[int] = frozenset()
    hangs: frozenset[int] = frozenset()
    seen_roots: list[Path] = field(default_factory=list)
    mirror_matched: list[bool] = field(default_factory=list)

    def generate_mutants(
        self,
        rel_path: str,
        source: str,
        target_lines: set[int],
    ) -> list[GenericMutant]:
        lines = source.splitlines(keepends=True)
        out = []
        for line in sorted(target_lines):
            mutated = lines.copy()
            mutated[line - 1] = "const mutated = 0;\n"
            out.append(
                GenericMutant(
                    mutant_id=f"m{line}",
                    rel_path=rel_path,
                    line=line,
                    col_offset=0,
                    operator="fake_swap",
                    original=lines[line - 1].strip(),
                    mutated="const mutated = 0;",
                    mutated_source="".join(mutated),
                    risk_score=100 - line,
                )
            )
        return out

    def run_mutant(
        self,
        repo_root: Path,
        mutant: GenericMutant,
        test_targets: list[str],
        contract: Contract,
        *,
        env: Mapping[str, str] | None = None,
    ) -> MutantOutcome:
        self.seen_roots.append(repo_root)
        on_disk = (repo_root / mutant.rel_path).read_text(encoding="utf-8")
        self.mirror_matched.append(on_disk == mutant.mutated_source)
        if mutant.line in self.crashes:
            raise RuntimeError("backend crashed")
        if mutant.line in self.survivors:
            return MutantOutcome(mutant, "survived", None, 1)
        if mutant.line in self.hangs:
            return MutantOutcome(mutant, "timeout", None, 1, "test run timed out")
        return MutantOutcome(mutant, "killed", test_targets[0] if test_targets else None, 1)


@dataclass(frozen=True)
class FakeAdapter:
    language_id: LanguageId = "typescript"
    extensions: tuple[str, ...] = (".ts", ".tsx")
    test_globs: tuple[str, ...] = ("**/*.test.ts",)
    integrity_globs: tuple[str, ...] = ("tsconfig.json",)
    suppression_rules: tuple[SuppressionRule, ...] = (
        SuppressionRule("ts_ignore", r"@ts-ignore", "TypeScript suppression added"),
    )
    skip_rules: tuple[SuppressionRule, ...] = (
        SuppressionRule("skipped_test", r"\b(it|test)\.skip\(", "Test skip added"),
    )
    static_runner: StaticCheckRunner | None = None
    test_runner: LanguageRunner | None = field(default_factory=FakeRunner)
    mutation_backend: MutationBackend | None = field(default_factory=FakeBackend)
    toolchain_ok: bool = True
    raise_in_probe: bool = False

    def probe_toolchain(
        self,
        snapshot: Snapshot,
        contract: Contract,
        env: Mapping[str, str] | None = None,
    ) -> ToolchainProbe:
        if self.raise_in_probe:
            raise OSError("probe exploded")
        if not self.toolchain_ok:
            return ToolchainProbe(False, "fake-tsc", missing_reason="fake-tsc is not installed")
        return ToolchainProbe(True, "fake-tsc", "5.0")


def _fake_snapshot(root: Path, content: str = FAKE_SOURCE) -> Snapshot:
    return _snapshot(root, _change(FAKE_PATH, content))


def _internal_imports(module_file: Path) -> set[str]:
    tree = ast.parse(module_file.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return {m for m in found if m.startswith("invaris")}


def test_tach_check_exact_has_zero_cycles_and_cross_gate_leaks() -> None:
    tach_bin = Path(sys.executable).parent / "tach"
    exe = str(tach_bin) if tach_bin.is_file() else shutil.which("tach")
    assert exe is not None, "tach binary must be installed in dev environment"
    proc = subprocess.run(
        [exe, "check", "--exact"], cwd=REPO_ROOT, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"


def test_protocol_and_generic_drivers_never_cross_gate_boundaries() -> None:
    protocol_imports = _internal_imports(PKG_ROOT / "languages" / "protocol.py")
    assert not any(m.startswith(("invaris.gate", "invaris.funnel")) for m in protocol_imports)

    gate1_generic = _internal_imports(PKG_ROOT / "gate1" / "generic.py")
    gate2_generic = _internal_imports(PKG_ROOT / "gate2" / "generic.py")
    gate0_generic = _internal_imports(PKG_ROOT / "languages" / "gate0_generic.py")
    assert not any(m.startswith(("invaris.gate0", "invaris.gate2")) for m in gate1_generic)
    assert not any(m.startswith(("invaris.gate0", "invaris.gate1")) for m in gate2_generic)
    assert not any(m.startswith("invaris.gate") for m in gate0_generic)


def test_languages_ids_and_detect_layering() -> None:
    assert _internal_imports(PKG_ROOT / "languages" / "ids.py") == set()
    assert _internal_imports(PKG_ROOT / "languages" / "__init__.py") == set()


def test_project_stays_dependency_free_and_new_modules_parse_as_python_311() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "dependencies = []" in pyproject
    new_files = [
        *(PKG_ROOT / "languages").glob("*.py"),
        PKG_ROOT / "gate1" / "generic.py",
        PKG_ROOT / "gate2" / "generic.py",
        PKG_ROOT / "contract.py",
        PKG_ROOT / "funnel.py",
    ]
    for path in new_files:
        ast.parse(path.read_text(encoding="utf-8"), feature_version=(3, 11))


def test_extension_ownership_is_unique_and_matches_spec() -> None:
    assert SUPPORTED_LANGUAGES == ("python", "typescript", "rust")
    owned = [ext for exts in EXTENSIONS_BY_LANGUAGE.values() for ext in exts]
    assert len(owned) == len(set(owned))
    assert language_for_path("pkg/a.py") == "python"
    assert language_for_path("pkg/a.pyi") == "python"
    for ext in (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"):
        assert language_for_path(f"web/x{ext}") == "typescript"
    assert language_for_path("crate/src/lib.rs") == "rust"
    assert language_for_path("README.md") is None
    assert language_for_path("Makefile") is None


def test_partition_and_narrow_snapshot(tmp_path: Path) -> None:
    changes = [
        _change("a.py", "x = 1\n"),
        _change("web/b.ts", "let b = 1;\n"),
        _change("src/lib.rs", "fn f() {}\n"),
        _change("docs/notes.md", "# n\n"),
    ]
    buckets = partition_changes_by_language(changes)
    assert {k: [c.path for c in v] for k, v in buckets.items()} == {
        "python": ["a.py"],
        "typescript": ["web/b.ts"],
        "rust": ["src/lib.rs"],
    }
    snap = _snapshot(tmp_path, *changes)
    narrowed = narrow_snapshot(snap, ["web/b.ts", "docs/notes.md"])
    assert narrowed.changed_paths == ["web/b.ts", "docs/notes.md"]
    assert narrowed.candidate_hash == snap.candidate_hash
    assert snap.changed_paths == ["a.py", "web/b.ts", "src/lib.rs", "docs/notes.md"]


def test_detect_repo_languages_from_markers(tmp_path: Path) -> None:
    assert detect_repo_languages(tmp_path) == ()
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "Cargo.toml").write_text("", encoding="utf-8")
    (tmp_path / "node_modules" / "dep").mkdir(parents=True)
    (tmp_path / "node_modules" / "dep" / "package.json").write_text("{}", encoding="utf-8")
    assert detect_repo_languages(tmp_path) == ("python", "rust")
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    assert detect_repo_languages(tmp_path) == ("python", "typescript", "rust")


def test_resolve_active_languages(tmp_path: Path) -> None:
    ts = [_change("web/b.ts", "let b = 1;\n")]
    assert resolve_active_languages(("python",), tmp_path, ts) == ("python",)
    assert resolve_active_languages(("rust", "python"), tmp_path, ts) == ("python", "rust")
    assert resolve_active_languages(("auto",), tmp_path, ts) == ("typescript",)
    assert resolve_active_languages(("auto",), tmp_path, []) == ("python",)


def test_registry_has_builtin_adapters_and_override_restores() -> None:
    assert get_adapter("python") is PYTHON_ADAPTER
    assert get_adapter("typescript") is TYPESCRIPT_ADAPTER
    assert get_adapter("rust") is not None
    assert [a.language_id for a in list_adapters()] == ["python", "typescript", "rust"]
    fake = FakeAdapter()
    with override_adapters(fake):
        assert get_adapter("typescript") is fake
        assert [a.language_id for a in list_adapters()] == ["python", "typescript", "rust"]
    assert get_adapter("typescript") is TYPESCRIPT_ADAPTER
    assert set(LANGUAGE_REGISTRY) == {"python", "typescript", "rust"}
    register_adapter(PYTHON_ADAPTER)
    assert get_adapter("python") is PYTHON_ADAPTER


def test_adapters_satisfy_runtime_protocols() -> None:
    for adapter in (PYTHON_ADAPTER, FakeAdapter()):
        assert isinstance(adapter, LanguageAdapter)
        assert adapter.test_runner is not None
        assert isinstance(adapter.test_runner, LanguageRunner)
        assert adapter.mutation_backend is not None
        assert isinstance(adapter.mutation_backend, MutationBackend)
    assert isinstance(FakeStatic(), StaticCheckRunner)


V1_CONTRACT = '[project]\nname = "demo"\n\n[tools]\ntest = ["pytest", "-q"]\n'


def test_v1_contract_defaults_to_python_and_to_toml_is_unchanged() -> None:
    contract = parse_contract(V1_CONTRACT)
    assert contract.project.languages == ("python",)
    assert contract.language_tools == {}
    text = contract.to_toml()
    assert "languages" not in text
    assert text.startswith(
        '[project]\nname = "demo"\necosystem = "python"\npython_version = "3.12"\n\n[budgets]\n'
    )
    assert parse_contract(text).to_toml() == text
    assert "languages" not in Contract(project=ProjectConfig(name="demo")).to_toml()


def test_explicit_languages_and_language_tools_round_trip() -> None:
    raw = (
        '[project]\nname = "demo"\nlanguages = ["python", "typescript"]\n\n'
        '[tools]\ntest = ["pytest"]\n\n'
        '[languages.typescript.tools]\ntypecheck = ["tsc", "--noEmit"]\ntest = ["vitest", "run"]\n'
        'runtime = "node"\n'
    )
    contract = parse_contract(raw)
    assert contract.project.languages == ("python", "typescript")
    assert contract.language_tools == {
        "typescript": {
            "typecheck": ["tsc", "--noEmit"],
            "test": ["vitest", "run"],
            "runtime": "node",
        }
    }
    text = contract.to_toml()
    assert 'languages = ["python", "typescript"]' in text
    assert "[languages.typescript.tools]" in text
    again = parse_contract(text)
    assert again.project.languages == contract.project.languages
    assert again.language_tools == contract.language_tools
    assert again.to_toml() == text


def test_auto_languages_parse_and_invalid_language_config_is_rejected() -> None:
    auto = parse_contract(
        V1_CONTRACT.replace('name = "demo"', 'name = "demo"\nlanguages = ["auto"]')
    )
    assert auto.project.languages == ("auto",)
    assert parse_contract(auto.to_toml()).project.languages == ("auto",)

    bad_sections = [
        'languages = ["cobol"]',
        'languages = ["auto", "python"]',
        'languages = ["python", "python"]',
        "languages = []",
        'languages = "python"',
    ]
    for line in bad_sections:
        with pytest.raises(ContractError):
            parse_contract(V1_CONTRACT.replace('name = "demo"', f'name = "demo"\n{line}'))
    for table in (
        '[languages.cobol.tools]\ntest = ["x"]\n',
        "[languages.rust]\nextra = 1\n",
        "[languages.rust.tools]\ntest = []\n",
        '[languages.rust.tools]\n"bad key" = ["x"]\n',
    ):
        with pytest.raises(ContractError):
            parse_contract(V1_CONTRACT + "\n" + table)


def test_init_repo_output_is_python_only_and_loads_back(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    (repo / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    init_repo(repo, scaffold_tach=False)
    text = (repo / ".invaris" / "contract.toml").read_text(encoding="utf-8")
    assert "languages" not in text
    assert parse_contract(text).project.languages == ("python",)


def test_gate0_flags_new_suppressions_and_skips_but_not_old_ones(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    contract = _contract()
    base = "// @ts-ignore\nconst keep = 1;\n"
    work = "// @ts-ignore\nconst keep = 1;\n// @ts-ignore\nconst added = 2;\n"
    snap = _snapshot(
        tmp_path,
        _change(FAKE_PATH, work, base),
        _change(FAKE_TEST_PATH, "it.skip('x', () => {});\n"),
    )
    outcomes = run_generic_gate0(adapter, snap, contract, "run_1")
    integrity = next(o for o in outcomes if o.check_id == "typescript:integrity")
    assert integrity.status == CHECK_FAIL
    assert sorted((f.file_path, f.line_no, f.rule) for f in integrity.findings) == [
        (FAKE_TEST_PATH, 1, "skipped_test"),
        (FAKE_PATH, 3, "ts_ignore"),
    ]
    assert all(f.kind == "tamper" and f.gate == 0 for f in integrity.findings)


def test_gate0_skip_rules_only_apply_to_test_files_and_honor_contract_toggle(
    tmp_path: Path,
) -> None:
    adapter = FakeAdapter()
    prod_skip = _snapshot(tmp_path, _change(FAKE_PATH, "it.skip('x', () => {});\n"))
    assert run_generic_gate0(adapter, prod_skip, _contract(), "r")[-1].status == CHECK_PASS

    test_skip = _snapshot(tmp_path, _change(FAKE_TEST_PATH, "it.skip('x', () => {});\n"))
    lenient = _contract(integrity=replace(_contract().integrity, forbid_new_skips=False))
    assert run_generic_gate0(adapter, test_skip, lenient, "r")[-1].status == CHECK_PASS


def test_gate0_protected_edits_respect_allow_flag(tmp_path: Path) -> None:
    adapter = FakeAdapter()
    snap = _snapshot(
        tmp_path, _change("tsconfig.json", "{}\n", "{ }\n"), *_fake_snapshot(tmp_path).changes
    )
    blocked = run_generic_gate0(adapter, snap, _contract(), "r")[-1]
    assert blocked.status == CHECK_FAIL
    assert [f.rule for f in blocked.findings] == ["protected_path_edit"]
    allowed = run_generic_gate0(adapter, snap, _contract(), "r", allow_protected_edits=True)[-1]
    assert allowed.status == CHECK_PASS


def test_gate0_namespaces_static_runner_outcomes_and_rejects_bad_patterns(
    tmp_path: Path,
) -> None:
    static = FakeStatic((CheckOutcome(check_id="tsc", gate=0, status=CHECK_PASS),))
    outcomes = run_generic_gate0(
        FakeAdapter(static_runner=static), _fake_snapshot(tmp_path), _contract(), "r"
    )
    assert [o.check_id for o in outcomes] == ["typescript:tsc", "typescript:integrity"]

    broken = FakeAdapter(suppression_rules=(SuppressionRule("bad", "(", "broken"),))
    bad = run_generic_gate0(broken, _fake_snapshot(tmp_path), _contract(), "r")[-1]
    assert bad.status == CHECK_INCONCLUSIVE


def _gate1(
    adapter: FakeAdapter, tmp_path: Path, contract: Contract | None = None
) -> list[CheckOutcome]:
    return run_generic_gate1(
        adapter, _fake_snapshot(tmp_path), contract or _contract(), "run_1", env=None
    )


def test_gate1_diff_coverage_threshold_math_is_shared_and_exact(tmp_path: Path) -> None:
    ninety = FakeAdapter(test_runner=FakeRunner(covered=frozenset(range(1, 10))))
    outcomes = _gate1(ninety, tmp_path)
    assert [o.check_id for o in outcomes] == ["typescript:gate1"]
    assert outcomes[0].status == CHECK_PASS
    assert "90.0%" in outcomes[0].reason

    eighty = FakeAdapter(test_runner=FakeRunner(covered=frozenset(range(1, 9))))
    failed = _gate1(eighty, tmp_path)[0]
    assert failed.status == CHECK_FAIL
    finding = failed.findings[0]
    assert (finding.kind, finding.gate, finding.file_path, finding.line_no) == (
        "diff_coverage",
        1,
        FAKE_PATH,
        9,
    )


def test_gate1_non_strict_coverage_becomes_gap_and_low_tier_has_no_threshold(
    tmp_path: Path,
) -> None:
    adapter = FakeAdapter(test_runner=FakeRunner(covered=frozenset(range(1, 6))))
    lenient = _contract(gate1=replace(_contract().gate1, strict_diff_coverage=False))
    run = execute_generic_gate1(adapter, _fake_snapshot(tmp_path), lenient, "r")
    assert run.outcomes[0].status == CHECK_PASS
    assert len(run.gaps) == 1 and FAKE_PATH in run.gaps[0]

    low = _contract(risk_tiers=replace(_contract().risk_tiers, high=(), low=("web/**",)))
    assert _gate1(adapter, tmp_path, low)[0].status == CHECK_PASS


def test_gate1_failing_tests_and_runner_errors(tmp_path: Path) -> None:
    failing = _gate1(FakeAdapter(test_runner=FakeRunner(failing=True)), tmp_path)[0]
    assert failing.status == CHECK_FAIL
    assert failing.findings[0].kind == "test_failure"
    broken = _gate1(FakeAdapter(test_runner=FakeRunner(inconclusive=True)), tmp_path)[0]
    assert broken.status == CHECK_INCONCLUSIVE


def test_gate1_fail_closed_cases(tmp_path: Path) -> None:
    cases = {
        "adapter toolchain": FakeAdapter(toolchain_ok=False),
        "runner toolchain": FakeAdapter(test_runner=FakeRunner(toolchain_ok=False)),
        "no runner": FakeAdapter(test_runner=None),
        "no tests": FakeAdapter(test_runner=FakeRunner(tests=())),
        "no coverage": FakeAdapter(test_runner=FakeRunner(report_coverage=False)),
    }
    for label, adapter in cases.items():
        outcome = _gate1(adapter, tmp_path)[0]
        assert outcome.status == CHECK_INCONCLUSIVE, label
        assert outcome.check_id == "typescript:gate1", label
        assert outcome.decisive, label


def test_gate1_no_changes_for_language_is_not_applicable(tmp_path: Path) -> None:
    snap = _snapshot(tmp_path, _change("a.py", "x = 1\n"))
    outcome = run_generic_gate1(FakeAdapter(), snap, _contract(), "r")[0]
    assert outcome.status == CHECK_NA


def test_gate1_base_probe_namespacing_and_modes(tmp_path: Path) -> None:
    probe = CheckOutcome(
        check_id="whatever", gate=1, status=CHECK_FAIL, reason="tests are tautological"
    )
    runner = FakeRunner(probe_outcome=probe)
    adapter = FakeAdapter(test_runner=runner)
    snap = _snapshot(
        tmp_path,
        _change(FAKE_PATH, FAKE_SOURCE),
        _change(FAKE_TEST_PATH, "test('x', () => {});\n"),
    )

    advisory = run_generic_gate1(adapter, snap, _contract(), "r")
    assert [o.check_id for o in advisory] == ["typescript:gate1", "typescript:base_probe"]
    assert advisory[1].decisive is False

    strict_contract = _contract(gate1=replace(_contract().gate1, new_test_base_probe="strict"))
    strict = run_generic_gate1(adapter, snap, strict_contract, "r")
    assert strict[1].decisive is True and strict[1].status == CHECK_FAIL

    off_contract = _contract(gate1=replace(_contract().gate1, new_test_base_probe="off"))
    runner.probe_calls.clear()
    assert len(run_generic_gate1(adapter, snap, off_contract, "r")) == 1
    assert runner.probe_calls == []

    runner.probe_calls.clear()
    run_generic_gate1(adapter, _fake_snapshot(tmp_path), _contract(), "r")
    assert runner.probe_calls == []


def _gate2_repo(tmp_path: Path) -> tuple[Path, Snapshot]:
    repo = _init_git_repo(tmp_path, "g2")
    (repo / "web").mkdir()
    (repo / FAKE_PATH).write_text(FAKE_SOURCE, encoding="utf-8")
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo, _fake_snapshot(repo)


def _coverage(covered: set[int]) -> CoverageReport:
    return CoverageReport(
        covered_lines={FAKE_PATH: covered},
        executable_lines={FAKE_PATH: set(range(1, FAKE_LINES + 1))},
        test_impact={FAKE_PATH: {FAKE_TEST_PATH + "::works"}},
    )


def test_gate2_kills_pass_survivors_fail_and_working_tree_is_untouched(tmp_path: Path) -> None:
    repo, snap = _gate2_repo(tmp_path)
    before = tree_hashes(repo)
    contract = _contract()
    cov = _coverage({1, 2, 3})

    backend = FakeBackend()
    killed = run_generic_gate2(
        FakeAdapter(mutation_backend=backend), snap, contract, cov, "r", env=None
    )
    assert killed.check_id == "typescript:gate2"
    assert killed.status == CHECK_PASS
    assert killed.reason.startswith("3 killed")
    assert backend.mirror_matched == [True, True, True]
    assert all(root != repo and not root.exists() for root in backend.seen_roots)
    assert tree_hashes(repo) == before

    survivor_backend = FakeBackend(survivors=frozenset({2}))
    survived = run_generic_gate2(
        FakeAdapter(mutation_backend=survivor_backend), snap, contract, cov, "r"
    )
    assert survived.status == CHECK_FAIL
    finding = survived.findings[0]
    assert (finding.kind, finding.gate, finding.file_path, finding.line_no) == (
        "surviving_mutant",
        2,
        FAKE_PATH,
        2,
    )
    assert tree_hashes(repo) == before


def test_gate2_targets_only_changed_covered_lines_and_caps_mutants(tmp_path: Path) -> None:
    repo, snap = _gate2_repo(tmp_path)
    capped = _contract(budgets=replace(_contract().budgets, max_mutants_per_run=2))
    backend = FakeBackend()
    outcome = run_generic_gate2(
        FakeAdapter(mutation_backend=backend), snap, capped, _coverage({4, 5, 6, 7}), "r"
    )
    assert outcome.status == CHECK_PASS
    assert len(backend.seen_roots) == 2
    assert outcome.reason.startswith("2 killed")


def test_gate2_ranking_is_deterministic_and_blocking_first() -> None:
    def mutant(mid: str, line: int, score: int) -> GenericMutant:
        return GenericMutant(mid, "a.ts", line, 0, "op", "a", "b", "src", risk_score=score)

    pool = [
        RankedMutant(mutant("c", 3, 10), True),
        RankedMutant(mutant("a", 1, 50), False),
        RankedMutant(mutant("b", 2, 50), True),
        RankedMutant(mutant("d", 4, 50), True),
    ]
    first = rank_mutants(pool, 3)
    assert [r.mutant.mutant_id for r in first] == ["b", "d", "c"]
    assert [r.mutant.mutant_id for r in rank_mutants(list(reversed(pool)), 3)] == ["b", "d", "c"]


def test_gate2_fail_closed_cases(tmp_path: Path) -> None:
    repo, snap = _gate2_repo(tmp_path)
    contract = _contract()
    cov = _coverage({1, 2})

    missing = run_generic_gate2(FakeAdapter(mutation_backend=None), snap, contract, cov, "r")
    assert missing.status == CHECK_INCONCLUSIVE and missing.decisive

    no_cov = run_generic_gate2(FakeAdapter(), snap, contract, None, "r")
    assert no_cov.status == CHECK_INCONCLUSIVE

    crashed = run_generic_gate2(
        FakeAdapter(mutation_backend=FakeBackend(crashes=frozenset({1}))), snap, contract, cov, "r"
    )
    assert crashed.status == CHECK_INCONCLUSIVE
    assert "RuntimeError" in crashed.reason

    expired = _contract(budgets=replace(_contract().budgets, gate2_timeout_s=0.000001))
    timed_out = run_generic_gate2(FakeAdapter(), snap, expired, cov, "r")
    assert timed_out.status == CHECK_INCONCLUSIVE

    survivor_over_crash = run_generic_gate2(
        FakeAdapter(mutation_backend=FakeBackend(survivors=frozenset({1}), crashes=frozenset({2}))),
        snap,
        contract,
        cov,
        "r",
    )
    assert survivor_over_crash.status == CHECK_FAIL


def test_gate2_not_applicable_without_eligible_changes_and_medium_opt_in(tmp_path: Path) -> None:
    repo, snap = _gate2_repo(tmp_path)
    medium = _contract(risk_tiers=replace(_contract().risk_tiers, high=(), medium=("web/**",)))
    cov = _coverage({1})
    assert run_generic_gate2(FakeAdapter(), snap, medium, cov, "r").status == CHECK_NA

    opted = replace(medium, gate2=replace(medium.gate2, mutate_medium=True))
    survivors = FakeAdapter(mutation_backend=FakeBackend(survivors=frozenset({1})))
    advisory = run_generic_gate2(survivors, snap, opted, cov, "r")
    assert advisory.status == CHECK_PASS
    assert advisory.findings and advisory.findings[0].kind == "surviving_mutant"

    strict = replace(opted, gate2=replace(opted.gate2, strict_medium_mutation=True))
    assert run_generic_gate2(survivors, snap, strict, cov, "r").status == CHECK_FAIL


def test_gate2_counts_a_mutant_whose_tests_time_out_as_caught(tmp_path: Path) -> None:
    # Same as the Python engine: a mutant that makes the tests hang was detected.
    repo, snap = _gate2_repo(tmp_path)
    hangs = FakeAdapter(mutation_backend=FakeBackend(hangs=frozenset({2})))
    outcome = run_generic_gate2(hangs, snap, _contract(), _coverage({1, 2}), "r")
    assert (outcome.status, outcome.findings) == (CHECK_PASS, [])


def test_gate2_budget_exhaustion_is_reported_as_budget_not_timeout(tmp_path: Path) -> None:
    repo, snap = _gate2_repo(tmp_path)
    expired = _contract(budgets=replace(_contract().budgets, gate2_timeout_s=0.000001))
    outcome = run_generic_gate2(FakeAdapter(), snap, expired, _coverage({1, 2}), "r")
    assert outcome.status == CHECK_INCONCLUSIVE and outcome.decisive
    assert [f.rule for f in outcome.findings] == ["mutation_budget_exhausted"]


def test_gate2_advisory_only_mutants_left_unrun_do_not_decide_the_verdict(
    tmp_path: Path,
) -> None:
    # Medium-tier files with mutate_medium on are advisory, as in the Python engine.
    repo, snap = _gate2_repo(tmp_path)
    medium = _contract(risk_tiers=replace(_contract().risk_tiers, high=(), medium=("web/**",)))
    advisory = replace(medium, gate2=replace(medium.gate2, mutate_medium=True))
    crashes = FakeAdapter(mutation_backend=FakeBackend(crashes=frozenset({1})))
    outcome = run_generic_gate2(crashes, snap, advisory, _coverage({1, 2}), "r")
    assert outcome.status == CHECK_INCONCLUSIVE
    assert outcome.decisive is False


PARITY_SOURCE = (
    "def check(x: int, limit: int) -> int:\n"
    "    if x < limit and x != 3:\n"
    "        return x + 1\n"
    "    return limit - 1\n"
)


def test_python_mutation_backend_matches_legacy_ast_mutator() -> None:
    lines = {1, 2, 3, 4}
    legacy = legacy_generate_mutants(PARITY_SOURCE, "pkg/mod.py", set(lines))
    wrapped = PythonMutationBackend().generate_mutants("pkg/mod.py", PARITY_SOURCE, set(lines))
    assert legacy
    assert [m.mutant_id for m in wrapped] == [m.mutant_id for m in legacy]
    for old, new in zip(legacy, wrapped, strict=True):
        assert (new.rel_path, new.line, new.col_offset, new.operator) == (
            old.file_path,
            old.line_no,
            old.col_offset,
            old.operator,
        )
        assert (new.original, new.mutated, new.mutated_source) == (
            old.original_snippet,
            old.mutated_snippet,
            old.mutated_source,
        )
        assert (new.risk_score, new.risk_reasons) == (old.risk_score, old.risk_reasons)
    assert PythonMutationBackend().generate_mutants("pkg/mod.py", PARITY_SOURCE, set()) == []


def _python_project(tmp_path: Path, *, break_tests: bool = False) -> tuple[Path, Contract]:
    repo = _init_git_repo(tmp_path, "pyproj")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "par"\nversion = "0.1.0"\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    pkg = repo / "src" / "par"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "alpha.py").write_text(PARITY_SOURCE, encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_alpha.py").write_text(
        "from par.alpha import check\n\n\n"
        "def test_below() -> None:\n"
        "    assert check(1, 5) == 2\n\n\n"
        "def test_limit() -> None:\n"
        "    assert check(10, 5) == 4\n\n\n"
        "def test_three() -> None:\n"
        "    assert check(3, 5) == 4\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace("high = []", 'high = ["src/par/**"]'),
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")
    if break_tests:
        test_file = repo / "tests" / "test_alpha.py"
        test_file.write_text(
            test_file.read_text(encoding="utf-8").replace("== 2\n", "== 99\n"), encoding="utf-8"
        )
    return repo, parse_contract(cpath.read_text(encoding="utf-8"), source_path=cpath)


def _touch_alpha(repo: Path) -> Snapshot:
    from invaris.snapshot import capture_snapshot

    alpha = repo / "src" / "par" / "alpha.py"
    alpha.write_text(PARITY_SOURCE.replace("x + 1", "1 + x"), encoding="utf-8")
    return capture_snapshot(repo)


def test_python_runner_matches_legacy_gate1_on_passing_repo(tmp_path: Path) -> None:
    from invaris.adapters.pytest_cov import run_gate1
    from invaris.evidence.store import EvidenceDB

    repo, contract = _python_project(tmp_path)
    snap = _touch_alpha(repo)
    runner = PythonLanguageRunner()

    probe = runner.probe_toolchain(repo, contract, None)
    assert probe.ok and "pytest" in probe.version
    discovered = runner.discover_tests(snap, contract)
    assert sorted(discovered) == [
        "tests/test_alpha.py::test_below",
        "tests/test_alpha.py::test_limit",
        "tests/test_alpha.py::test_three",
    ]

    outcome = runner.run_tests_with_coverage(snap, contract, discovered)
    with EvidenceDB(repo) as db:
        legacy = run_gate1(snap, contract, db, "run_legacy", no_cache=True)
    legacy_tests = next(o for o in legacy.outcomes if o.check_id == "gate1.tests")
    assert legacy_tests.status == CHECK_PASS
    assert outcome.passed and not outcome.inconclusive
    assert outcome.total_tests == legacy.total_tests == 3
    assert outcome.failed_tests == 0
    assert outcome.coverage is not None
    path = "src/par/alpha.py"
    assert {1, 2, 3, 4} <= outcome.coverage.covered_lines[path]
    assert outcome.coverage.executable_lines[path] >= outcome.coverage.covered_lines[path]

    generic = run_generic_gate1(PYTHON_ADAPTER, snap, contract, "run_generic")
    assert generic[0].check_id == "python:gate1"
    assert generic[0].status == CHECK_PASS


def test_python_runner_reports_failures_like_legacy_gate1(tmp_path: Path) -> None:
    repo, contract = _python_project(tmp_path, break_tests=True)
    snap = _touch_alpha(repo)
    outcome = PythonLanguageRunner().run_tests_with_coverage(snap, contract, [])
    assert not outcome.passed and not outcome.inconclusive
    assert outcome.failed_tests >= 1
    assert any(f.kind == "test_failure" for f in outcome.findings)
    generic = run_generic_gate1(PYTHON_ADAPTER, snap, contract, "run_generic")
    assert generic[0].status == CHECK_FAIL


def test_python_mutation_backend_runs_mutants_in_a_mirror(tmp_path: Path) -> None:
    repo, contract = _python_project(tmp_path)
    snap = _touch_alpha(repo)
    before = tree_hashes(repo)
    coverage = PythonLanguageRunner().run_tests_with_coverage(snap, contract, []).coverage
    outcome = run_generic_gate2(PYTHON_ADAPTER, snap, contract, coverage, "run_g2")
    assert outcome.check_id == "python:gate2"
    assert outcome.status in (CHECK_PASS, CHECK_FAIL)
    assert tree_hashes(repo) == before

    mutants = PythonMutationBackend().generate_mutants("src/par/alpha.py", PARITY_SOURCE, {3})
    assert mutants
    mirror = tmp_path / "mirror"
    shutil.copytree(repo, mirror, ignore=shutil.ignore_patterns(".git", ".invaris"))
    (mirror / "src" / "par" / "alpha.py").write_text(mutants[0].mutated_source, encoding="utf-8")
    result = PythonMutationBackend().run_mutant(
        mirror, mutants[0], ["tests/test_alpha.py::test_below"], contract
    )
    assert result.status in ("killed", "survived")
    assert result.mutant is mutants[0]


POLY_PY = (
    "def check_alpha(x: int, limit: int) -> int:\n"
    "    if x < limit:\n"
    "        return x + 1\n"
    "    return limit\n"
)


POLY_PY_EDITED = POLY_PY.replace("x + 1", "1 + x")


def _polyglot_repo(tmp_path: Path, languages: str = '["python", "typescript"]') -> Path:
    repo = _init_git_repo(tmp_path, "poly")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "par"\nversion = "0.1.0"\n'
        "[tool.ruff]\nline-length = 100\n"
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    pkg = repo / "src" / "par"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "alpha.py").write_text(POLY_PY, encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_alpha.py").write_text(
        "from par.alpha import check_alpha\n\n\n"
        "def test_alpha() -> None:\n"
        "    assert check_alpha(1, 5) == 2\n"
        "    assert check_alpha(10, 5) == 5\n",
        encoding="utf-8",
    )
    (repo / "web").mkdir()
    (repo / FAKE_PATH).write_text("export const base = 0;\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    text = cpath.read_text(encoding="utf-8")
    text = text.replace(
        'ecosystem = "python"\n', f'ecosystem = "python"\nlanguages = {languages}\n'
    )
    text = text.replace("high = []", 'high = ["web/**"]')
    text = text.replace(
        'typecheck = ["pyright", "--outputjson"]',
        'typecheck = ["mypy", "--no-error-summary", "src"]',
    )
    cpath.write_text(text, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")
    return repo


def _db_rows(repo: Path, run_id: str) -> list[tuple[int, str, str]]:
    with sqlite3.connect(repo / ".invaris" / "evidence.db") as conn:
        return conn.execute(
            "SELECT gate, kind, file_path FROM findings WHERE run_id = ? ORDER BY finding_id",
            (run_id,),
        ).fetchall()


def test_polyglot_funnel_runs_python_and_fake_language_with_namespaced_gates(
    tmp_path: Path,
) -> None:
    repo = _polyglot_repo(tmp_path)
    (repo / "src" / "par" / "alpha.py").write_text(POLY_PY_EDITED, encoding="utf-8")
    (repo / FAKE_PATH).write_text(FAKE_SOURCE, encoding="utf-8")
    before_web = (repo / FAKE_PATH).read_bytes()

    backend = FakeBackend(survivors=frozenset({2}))
    adapter = FakeAdapter(mutation_backend=backend)
    with override_adapters(adapter):
        verdict = verify_patch(repo, max_gate=2)

    gates = verdict["gates"]
    assert "gate0_static_integrity" in gates
    assert "gate1_behavior_coverage" in gates
    assert {
        "typescript:gate0_static_integrity",
        "typescript:gate1_behavior_coverage",
        "typescript:gate2_diff_mutation",
    } <= set(gates)
    assert gates["typescript:gate1_behavior_coverage"].startswith(PASS)
    assert gates["typescript:gate2_diff_mutation"].startswith(FAIL)
    assert verdict["verdict"] == FAIL
    assert verdict["stopped_at_gate"] == 2
    assert any(
        f["kind"] == "surviving_mutant" and f["location"].startswith(FAKE_PATH)
        for f in verdict["findings"]
    )
    assert (repo / FAKE_PATH).read_bytes() == before_web
    assert backend.seen_roots and all(root != repo for root in backend.seen_roots)

    rows = _db_rows(repo, verdict["run_id"])
    assert (2, "surviving_mutant", FAKE_PATH) in rows


def test_polyglot_funnel_all_kills_pass_with_both_languages(tmp_path: Path) -> None:
    repo = _polyglot_repo(tmp_path)
    (repo / "src" / "par" / "alpha.py").write_text(POLY_PY_EDITED, encoding="utf-8")
    (repo / FAKE_PATH).write_text(FAKE_SOURCE, encoding="utf-8")
    with override_adapters(FakeAdapter()):
        verdict = verify_patch(repo, max_gate=2)
    assert verdict["verdict"] == PASS, verdict
    assert verdict["gates"]["gate0_static_integrity"].startswith(PASS)
    assert verdict["gates"]["typescript:gate2_diff_mutation"].startswith(PASS)


def test_typescript_only_change_skips_python_pipeline(tmp_path: Path) -> None:
    repo = _polyglot_repo(tmp_path)
    (repo / FAKE_PATH).write_text(FAKE_SOURCE, encoding="utf-8")
    with override_adapters(FakeAdapter()):
        verdict = verify_patch(repo, max_gate=2)
    assert verdict["verdict"] == PASS, verdict
    assert "gate0_static_integrity" not in verdict["gates"]
    assert "typescript:gate0_static_integrity" in verdict["gates"]


def test_python_only_contract_ignores_other_language_files(tmp_path: Path) -> None:
    repo = _polyglot_repo(tmp_path, languages='["python"]')
    (repo / "src" / "par" / "alpha.py").write_text(POLY_PY_EDITED, encoding="utf-8")
    (repo / FAKE_PATH).write_text(FAKE_SOURCE, encoding="utf-8")
    with override_adapters(FakeAdapter(toolchain_ok=False)):
        verdict = verify_patch(repo, max_gate=1)
    assert verdict["verdict"] == PASS, verdict
    assert not any(":" in key for key in verdict["gates"])


def test_funnel_fail_closed_boundary_for_missing_toolchain_exception_and_unregistered(
    tmp_path: Path,
) -> None:
    repo = _polyglot_repo(tmp_path)
    (repo / FAKE_PATH).write_text(FAKE_SOURCE, encoding="utf-8")

    with override_adapters(FakeAdapter(toolchain_ok=False)):
        missing = verify_patch(repo, max_gate=2)
    assert missing["verdict"] == INCONCLUSIVE
    assert missing["gates"]["typescript:gate0_static_integrity"].startswith(INCONCLUSIVE)
    assert any("fake-tsc" in f["summary"] for f in missing["findings"])

    with override_adapters(FakeAdapter(raise_in_probe=True)):
        crashed = verify_patch(repo, max_gate=2)
    assert crashed["verdict"] == INCONCLUSIVE
    assert any("OSError" in f["summary"] for f in crashed["findings"])

    with unregistered_language("typescript"):
        unregistered = verify_patch(repo, max_gate=2)
    assert unregistered["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "adapter_unregistered" for f in unregistered["findings"])

    with override_adapters(FakeAdapter(mutation_backend=None)):
        no_backend = verify_patch(repo, max_gate=2)
    assert no_backend["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "no_mutation_backend" for f in no_backend["findings"])


def test_funnel_gate0_integrity_failure_halts_language_gate1(tmp_path: Path) -> None:
    repo = _polyglot_repo(tmp_path)
    (repo / FAKE_PATH).write_text("// @ts-ignore\n" + FAKE_SOURCE, encoding="utf-8")
    with override_adapters(FakeAdapter()):
        verdict = verify_patch(repo, max_gate=2)
    assert verdict["verdict"] == FAIL
    assert verdict["gates"]["typescript:gate0_static_integrity"].startswith(FAIL)
    assert "typescript:gate1_behavior_coverage" not in verdict["gates"]
    assert verdict["stopped_at_gate"] == 0


def test_non_python_repo_still_blocks_protected_contract_edits(tmp_path: Path) -> None:
    repo = _polyglot_repo(tmp_path, languages='["typescript"]')
    contract_path = repo / ".invaris" / "contract.toml"
    contract_path.write_text(
        contract_path.read_text(encoding="utf-8") + "\n",
        encoding="utf-8",
    )
    (repo / FAKE_PATH).write_text(FAKE_SOURCE, encoding="utf-8")
    with override_adapters(FakeAdapter()):
        blocked = verify_patch(repo, max_gate=2)
    assert blocked["verdict"] == FAIL
    assert any(f["rule"] == "protected_path_modified" for f in blocked["findings"])
    assert "typescript:gate1_behavior_coverage" not in blocked["gates"]

    with override_adapters(FakeAdapter()):
        allowed = verify_patch(repo, max_gate=2, allow_protected_edits=True)
    assert allowed["verdict"] == PASS, allowed


def test_non_python_contract_allows_omitting_python_tools() -> None:
    for langs in ('["typescript"]', '["rust"]', '["typescript", "rust"]', '["auto"]'):
        raw = f'[project]\nname = "poly"\nlanguages = {langs}\n'
        contract = parse_contract(raw)
        round_tripped = parse_contract(contract.to_toml())
        assert round_tripped.project.languages == contract.project.languages
        assert round_tripped.tools.test is None

    with pytest.raises(ContractError, match=r"\[tools\]"):
        parse_contract('[project]\nname = "py-only"\n')
    with pytest.raises(ContractError, match=r"\[tools\]"):
        parse_contract('[project]\nname = "py-explicit"\nlanguages = ["python", "rust"]\n')
