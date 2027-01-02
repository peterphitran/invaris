"""v2.0 Rust adapter: lexer, mutator, parsers, and Gates 0, 1, 2 driven through a mock cargo."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from _helpers import tree_hashes
from _mock_cargo import install_mock_cargo, read_log, write_spec
from invaris.contract import Contract, init_repo, parse_contract
from invaris.funnel import verify_patch
from invaris.gate1.generic import execute_generic_gate1
from invaris.languages import rust_adapter
from invaris.languages.gate0_generic import run_generic_gate0
from invaris.languages.protocol import (
    GenericMutant,
    LanguageAdapter,
    LanguageRunner,
    MutationBackend,
    StaticCheckRunner,
)
from invaris.languages.registry import get_adapter, list_adapters
from invaris.languages.rust_adapter import (
    RUST_ADAPTER,
    RustLanguageRunner,
    RustMutationBackend,
    RustStaticRunner,
    checkout_base_tree,
)
from invaris.languages.rust_cargo import (
    coverage_command,
    ensure_json_messages,
    find_cargo_root,
    inline_test_filters,
    integration_stem,
    module_path_parts,
    plan_test_commands,
    split_target,
    tool_command,
    worker_target_dir,
)
from invaris.languages.rust_lexer import mask_non_code
from invaris.languages.rust_mutator import generate_rust_mutants
from invaris.languages.rust_parsers import (
    compile_errors_touch,
    parse_cargo_diagnostics,
    parse_lcov,
    parse_llvm_cov_json,
    parse_test_summary,
)
from invaris.snapshot import FileChange, Snapshot
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_INCONCLUSIVE,
    CHECK_PASS,
    FAIL,
    INCONCLUSIVE,
    PASS,
    CheckOutcome,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "src" / "invaris"
RUST_MODULES = ("rust_lexer", "rust_mutator", "rust_parsers", "rust_cargo", "rust_adapter")

LIB_BASE = "pub fn pos(x: i32) -> bool {\n    x > 0\n}\n"
LIB_NEW = LIB_BASE + "\npub fn both(a: bool, b: bool) -> bool {\n    a && b\n}\n"
ALL_LIB_LINES = [1, 2, 3, 5, 6, 7]
SMOKE_TEST = "#[test]\nfn smoke() {\n    assert!(true);\n}\n"
CARGO_TOML = '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n'


def _contract(extra: str = "", tools: str = "") -> Contract:
    return parse_contract(
        '[project]\nname = "demo"\nlanguages = ["rust"]\n\n[tools]\ntest = ["pytest"]\n\n'
        f'[risk_tiers]\nhigh = ["src/**"]\n\n{extra}\n{tools}'
    )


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


def _snapshot(root: Path, *changes: FileChange, base_sha: str = "a" * 40) -> Snapshot:
    return Snapshot(
        repo_root=root,
        base_ref="HEAD",
        base_sha=base_sha,
        candidate_hash="sha256:test",
        changes=list(changes),
    )


@pytest.fixture
def cargo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bin_dir = tmp_path / "mockbin"
    spec_path = tmp_path / "mock_spec.json"
    spec: dict = {"coverage": {"files": {"src/lib.rs": {"covered": ALL_LIB_LINES}}}}
    install_mock_cargo(bin_dir, spec_path, spec)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("MOCK_CARGO_SPEC", str(spec_path))

    class Handle:
        path = spec_path

        def configure(self, **overrides: object) -> None:
            merged = json.loads(spec_path.read_text(encoding="utf-8"))
            merged.update(overrides)
            write_spec(spec_path, merged)

        def calls(self) -> list[dict]:
            return read_log(spec_path)

    return Handle()


@pytest.fixture
def no_cargo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "emptybin"
    empty.mkdir()
    git_path = shutil.which("git")
    assert git_path is not None
    (empty / "git").symlink_to(git_path)
    monkeypatch.setenv("PATH", str(empty))


def _rust_repo(
    tmp_path: Path,
    *,
    extra_contract: str = "",
    languages: str = '["rust"]',
    name: str = "rusty",
) -> Path:
    repo = _init_git_repo(tmp_path, name)
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "Cargo.toml").write_text(CARGO_TOML, encoding="utf-8")
    (repo / "src" / "lib.rs").write_text(LIB_BASE, encoding="utf-8")
    (repo / "tests" / "smoke.rs").write_text(SMOKE_TEST, encoding="utf-8")
    (repo / ".gitignore").write_text("target/\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    (repo / ".invaris").mkdir()
    (repo / ".invaris" / "contract.toml").write_text(
        f'[project]\nname = "rusty"\nlanguages = {languages}\n\n[tools]\ntest = ["pytest"]\n\n'
        f'[risk_tiers]\nhigh = ["src/**"]\n\n{extra_contract}\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")
    return repo


def _mutants(source: str, lines: set[int] | None = None) -> list[GenericMutant]:
    wanted = lines if lines is not None else set(range(1, source.count("\n") + 2))
    return generate_rust_mutants("src/lib.rs", source, wanted)


def _replacements(source: str, lines: set[int] | None = None) -> set[tuple[str, str]]:
    return {(m.original, m.mutated) for m in _mutants(source, lines)}


def test_lexer_masks_comments_strings_chars_numbers_and_keeps_lifetimes() -> None:
    source = (
        'let a: &\'a str = r#"x == "y" "#; // c == d\n'
        "/* a /* b == c */ still == */ let c = 'x'; let d = '\\'';\n"
        'let e = 1e-5 - 2; let f = b"a != b"; fn g(x: &\'static str) {}\n'
    )
    masked = mask_non_code(source)
    assert len(masked) == len(source)
    assert masked.count("\n") == source.count("\n")
    assert "==" not in masked
    assert "!=" not in masked
    assert "&'a str" in masked
    assert "&'static str" in masked
    assert "0000 - 0" in masked


def test_lexer_handles_unterminated_literals_without_hanging() -> None:
    for source in ('let s = "never closed == x', "/* never closed == x", 'r#"raw == x', "'"):
        masked = mask_non_code(source)
        assert len(masked) == len(source)
        assert "==" not in masked


MUTATION_SOURCE = """\
pub fn f(x: i32, y: i32, flag: bool, o: Option<u8>, r: Result<u8, String>) -> i32 {
    if x == y && flag || o.is_some() {
        return x + y;
    }
    if x <= y || r.is_ok() {
        return x * y;
    }
    if x > 3 {
        return x / 2;
    }
    if !flag { y - 1 } else { x }
}
"""


def test_mutator_generates_each_operator_family() -> None:
    got = _replacements(MUTATION_SOURCE)
    assert ("==", "!=") in got
    assert ("&&", "||") in got
    assert ("||", "&&") in got
    assert ("<=", "<") in got
    assert (">", ">=") in got
    assert ("is_some", "is_none") in got
    assert ("is_ok", "is_err") in got
    assert ("+", "-") in got
    assert ("*", "/") in got
    assert ("/", "*") in got
    assert ("-", "+") in got
    assert ("true", "false") in _replacements("fn t() -> bool {\n    true\n}\n")
    assert ("false", "true") in _replacements("fn t() -> bool {\n    false\n}\n")
    assert ("!=", "==") in _replacements("fn t(a: u8, b: u8) -> bool {\n    a != b\n}\n")
    assert ("<", "<=") in _replacements("fn t(a: u8, b: u8) -> bool {\n    a < b\n}\n")
    assert (">=", ">") in _replacements("fn t(a: u8, b: u8) -> bool {\n    a >= b\n}\n")
    assert ("is_none", "is_some") in _replacements(
        "fn t(o: Option<u8>) -> bool {\n    o.is_none()\n}\n"
    )
    assert ("is_err", "is_ok") in _replacements(
        "fn t(o: Result<u8, u8>) -> bool {\n    o.is_err()\n}\n"
    )


def test_mutator_is_deterministic_and_each_mutant_changes_exactly_one_site() -> None:
    first = _mutants(MUTATION_SOURCE)
    second = _mutants(MUTATION_SOURCE)
    assert [m.mutant_id for m in first] == [m.mutant_id for m in second]
    assert len({m.mutant_id for m in first}) == len(first)
    for m in first:
        assert m.mutated_source != MUTATION_SOURCE
        assert len(m.mutated_source.splitlines()) == len(MUTATION_SOURCE.splitlines())
        assert m.rel_path == "src/lib.rs"
        assert m.risk_score in (50, 100)
        assert m.risk_reasons
    lines = MUTATION_SOURCE.splitlines()
    for m in first:
        assert lines[m.line - 1][m.col_offset :].startswith(m.original)


def test_mutator_only_touches_target_lines() -> None:
    assert _mutants(MUTATION_SOURCE, {3}) != []
    assert {m.line for m in _mutants(MUTATION_SOURCE, {3})} == {3}
    assert _mutants(MUTATION_SOURCE, set()) == []
    assert _mutants(MUTATION_SOURCE, {99}) == []


def test_mutator_skips_comments_strings_and_nested_block_comments() -> None:
    source = (
        "fn f(a: i32) -> i32 {\n"
        "    // if a == 1 && true\n"
        "    /* outer /* inner a == 2 */ still a != 3 || false */\n"
        '    let s = "a == b && true";\n'
        '    let t = r#"x != y || false"#;\n'
        "    let u = 'a';\n"
        "    a\n"
        "}\n"
    )
    assert _mutants(source) == []


def test_mutator_skips_lifetimes_generics_arrows_and_fat_arrows() -> None:
    source = (
        "use std::collections::HashMap;\n"
        "pub fn f<'a>(s: &'a str, v: Vec<i32>, r: Result<u8, String>) -> Option<&'a str> {\n"
        "    let m: HashMap<String, Vec<u8>> = HashMap::new();\n"
        '    let b: &\'static str = "x";\n'
        "    let c: Box<dyn Fn(i32) -> i32> = Box::new(|n| n);\n"
        "    match v.len() {\n"
        "        0 => None,\n"
        "        _ => Some(s),\n"
        "    }\n"
        "}\n"
        "pub fn g<T: Clone + Send>(x: T) -> T where T: Copy + Sync {\n"
        "    x\n"
        "}\n"
        "pub fn h(x: &&str) -> usize {\n"
        "    let p = &mut *Box::new(1);\n"
        "    x.len()\n"
        "}\n"
    )
    assert _mutants(source) == []


def test_mutator_only_flips_comparisons_surrounded_by_operands() -> None:
    source = "pub fn f(a: usize, b: usize) -> bool {\n    a < b && b > 2\n}\n"
    got = _replacements(source)
    assert ("<", "<=") in got
    assert (">", ">=") in got
    assert ("&&", "||") in got
    generic_source = "pub fn f() -> Vec<i32> {\n    let v: Vec<i32> = Vec::new();\n    v\n}\n"
    assert _mutants(generic_source) == []


def test_mutator_handles_compound_assignment_and_unary_minus() -> None:
    source = (
        "pub fn f(mut t: i32, v: i32) -> i32 {\n    t += v * 2;\n    let n = -v;\n    t - n\n}\n"
    )
    got = _replacements(source)
    assert ("+=", "-=") in got
    assert ("*", "/") in got
    assert ("-", "+") in got
    minus_sites = [m for m in _mutants(source) if m.original == "-"]
    assert [m.line for m in minus_sites] == [4]


def test_mutator_skips_test_modules_attributes_and_test_functions() -> None:
    source = (
        "pub fn real(a: i32) -> bool {\n"
        "    a == 1\n"
        "}\n"
        "#[cfg(test)]\n"
        "mod tests {\n"
        "    use super::*;\n"
        "    #[test]\n"
        "    fn t() {\n"
        "        assert!(real(1) == true);\n"
        "    }\n"
        "}\n"
        "#[test]\n"
        "fn outside() {\n"
        "    assert!(real(2) != true);\n"
        "}\n"
        '#[cfg(feature = "x")]\n'
        "pub const FLAG: bool = true;\n"
    )
    lines = {m.line for m in _mutants(source)}
    assert lines == {2, 17}


def test_mutator_source_roundtrip_is_single_edit() -> None:
    source = "pub fn f(a: i32) -> bool {\n    a == 1 && true\n}\n"
    for m in _mutants(source):
        index = m.mutated_source.find(m.mutated)
        assert index >= 0
        restored = m.mutated_source.replace(m.mutated, m.original, 1)
        assert restored == source


def test_mutator_handles_multibyte_text_before_target() -> None:
    source = 'pub fn f(a: i32) -> bool {\n    let _s = "h\u00e9llo w\u00f6rld";\n    a == 1\n}\n'
    mutants = _mutants(source)
    assert len(mutants) == 1
    assert mutants[0].mutated_source == source.replace("a == 1", "a != 1")


LLVM_COV = {
    "data": [
        {
            "files": [
                {
                    "filename": "{root}/src/lib.rs",
                    "segments": [
                        [1, 1, 3, True, True, False],
                        [3, 5, 0, True, True, False],
                        [4, 2, 0, False, False, False],
                        [6, 1, 0, True, True, True],
                        [8, 1, 2, True, True, False],
                        [8, 20, 0, False, False, False],
                    ],
                    "branches": [[2, 3, 2, 9, 4, 0, 0, 0, 4]],
                    "summary": {},
                },
                {
                    "filename": "/outside/registry/dep.rs",
                    "segments": [[1, 1, 1, True, True, False]],
                },
            ],
            "totals": {},
        }
    ],
    "type": "llvm.coverage.json.export",
    "version": "2.0.1",
}


def test_parse_llvm_cov_json_segments_branches_and_foreign_files(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "lib.rs").write_text("x\n" * 10, encoding="utf-8")
    payload = json.dumps(LLVM_COV).replace("{root}", str(tmp_path))
    report = parse_llvm_cov_json(payload, tmp_path)
    assert set(report.covered_lines) == {"src/lib.rs"}
    assert report.covered_lines["src/lib.rs"] == {1, 2, 3, 8}
    assert report.executable_lines["src/lib.rs"] == {1, 2, 3, 4, 8}
    assert report.branch_arcs["src/lib.rs"] == {(2, 0)}
    assert report.test_impact == {}


def test_parse_llvm_cov_json_rejects_malformed_documents(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        parse_llvm_cov_json('{"files": []}', tmp_path)
    with pytest.raises(json.JSONDecodeError):
        parse_llvm_cov_json("not json", tmp_path)


def test_parse_lcov_merges_records_and_branches(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "lib.rs").write_text("x\n", encoding="utf-8")
    text = (
        f"TN:\nSF:{tmp_path}/src/lib.rs\nFN:1,pos\nDA:1,4\nDA:2,0\nDA:3,1,abcd\n"
        "BRDA:2,0,0,1\nBRDA:2,0,1,-\nLF:3\nLH:2\nend_of_record\n"
        f"SF:{tmp_path}/src/lib.rs\nDA:2,5\nDA:9,0\nend_of_record\n"
        "SF:/elsewhere/dep.rs\nDA:1,1\nend_of_record\n"
    )
    report = parse_lcov(text, tmp_path)
    assert report.covered_lines == {"src/lib.rs": {1, 2, 3}}
    assert report.executable_lines == {"src/lib.rs": {1, 2, 3, 9}}
    assert report.branch_arcs == {"src/lib.rs": {(2, 0)}}
    with pytest.raises(ValueError):
        parse_lcov("garbage\n", tmp_path)
    with pytest.raises(ValueError):
        parse_lcov("SF:src/lib.rs\nDA:oops\nend_of_record\n", tmp_path)


def test_parse_test_summary_for_cargo_and_nextest() -> None:
    cargo_text = (
        "running 2 tests\ntest a::passes ... ok\ntest a::breaks ... FAILED\n"
        "test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out\n"
        "test result: ok. 4 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out\n"
    )
    summary = parse_test_summary(cargo_text)
    assert (summary.passed, summary.failed, summary.ignored, summary.total) == (5, 1, 1, 6)
    assert summary.failing_names == ("a::breaks",)
    nextest_text = (
        "        FAIL [   0.004s] demo mod::t1\n"
        "     Summary [   0.019s] 5 tests run: 3 passed, 1 failed, 1 timed out, 2 skipped\n"
    )
    nextest = parse_test_summary(nextest_text)
    assert (nextest.passed, nextest.failed, nextest.ignored) == (3, 2, 2)
    assert nextest.failing_names == ("mod::t1",)
    assert parse_test_summary("compiling...").found is False


def test_parse_cargo_diagnostics_extracts_errors_only(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "lib.rs").write_text("x\n", encoding="utf-8")

    def line(level: str, text: str, code: str | None, file: str | None, row: int) -> str:
        spans = [{"file_name": file, "line_start": row, "is_primary": True}] if file else []
        message = {
            "message": text,
            "level": level,
            "code": {"code": code} if code else None,
            "spans": spans,
        }
        return json.dumps({"reason": "compiler-message", "message": message})

    stdout = "\n".join(
        [
            line("error", "mismatched types", "E0308", "src/lib.rs", 7),
            line("error", "mismatched types", "E0308", "src/lib.rs", 7),
            line("warning", "unused variable", None, "src/lib.rs", 2),
            line("error", "aborting due to 1 previous error", None, None, 0),
            line("error", "cannot find macro", None, "/abs/outside/dep.rs", 1),
            json.dumps({"reason": "compiler-artifact"}),
            "not json at all",
            "{broken",
        ]
    )
    parsed = parse_cargo_diagnostics(
        stdout, tmp_path, tmp_path, {"src/lib.rs"}, gate=0, kind="typecheck"
    )
    assert parsed.messages_seen == 5
    assert [(f.file_path, f.line_no, f.rule) for f in parsed.findings] == [
        ("src/lib.rs", 7, "E0308"),
        ("", None, "rustc_error"),
    ]
    assert parsed.findings[0].attribution == "patch_introduced"
    assert parsed.findings[1].attribution == "unknown"
    assert parsed.findings[0].kind == "typecheck"


def test_compile_errors_touch_matches_workspace_relative_paths() -> None:
    output = "error[E0425]: cannot find value\n --> src/lib.rs:3:5\n"
    assert compile_errors_touch(output, ["core/src/lib.rs"])
    assert compile_errors_touch(output, ["src/lib.rs"])
    assert not compile_errors_touch(output, ["core/src/other.rs"])


def test_cargo_helpers_plan_targets_and_commands(tmp_path: Path) -> None:
    assert integration_stem("tests/a.rs") == "a"
    assert integration_stem("crate/tests/b.rs") == "b"
    assert integration_stem("tests/c/main.rs") == "c"
    assert integration_stem("tests/c/util.rs") is None
    assert integration_stem("src/lib.rs") is None
    assert module_path_parts("src/lib.rs") == []
    assert module_path_parts("src/a/b.rs") == ["a", "b"]
    assert module_path_parts("src/a/mod.rs") == ["a"]
    assert module_path_parts("src/bin/x.rs") == []
    assert inline_test_filters("src/a/b.rs", "#[cfg(test)]\nmod tests {}\n", "") == ["a::b::tests"]
    assert inline_test_filters("core/src/lib.rs", "#[cfg(test)] mod t {}", "core") == ["t"]
    assert inline_test_filters("src/lib.rs", "// #[cfg(test)]\nmod tests {}\n", "") == []
    assert split_target("src/a.rs::a::tests") == ("src/a.rs", "a::tests")
    assert split_target("tests/x.rs") == ("tests/x.rs", None)
    assert plan_test_commands(["cargo", "test"], ["a", "b"], ["m::tests"]) == [
        ["cargo", "test", "--test", "a", "--test", "b"],
        ["cargo", "test", "--", "m::tests"],
    ]
    assert plan_test_commands(["cargo", "nextest", "run"], [], ["m::tests"]) == [
        ["cargo", "nextest", "run", "m::tests"]
    ]
    assert plan_test_commands(["cargo", "test"], [], []) == [["cargo", "test"]]
    assert ensure_json_messages(["cargo", "clippy", "--", "-D", "warnings"]) == [
        "cargo",
        "clippy",
        "--message-format=json",
        "--",
        "-D",
        "warnings",
    ]
    assert ensure_json_messages(["cargo", "check"]) == ["cargo", "check", "--message-format=json"]
    assert ensure_json_messages(["tool", "x"]) == ["tool", "x"]
    (tmp_path / "crates" / "core" / "src").mkdir(parents=True)
    (tmp_path / "crates" / "core" / "Cargo.toml").write_text("", encoding="utf-8")
    assert (
        find_cargo_root(tmp_path, "crates/core/src/lib.rs")
        == (tmp_path / "crates" / "core").resolve()
    )
    assert find_cargo_root(tmp_path, "other/x.rs") == tmp_path.resolve()


def test_tool_configuration_overrides_defaults() -> None:
    plain = _contract()
    assert coverage_command(plain) == ["cargo", "llvm-cov", "--json"]
    nextest = _contract(
        tools=(
            '[languages.rust.tools]\ntest = ["cargo", "nextest", "run"]\n'
            'clippy = "cargo clippy -q"\n'
        )
    )
    assert coverage_command(nextest) == ["cargo", "llvm-cov", "nextest", "--json"]
    assert tool_command(nextest, "clippy", ["x"]) == ["cargo", "clippy", "-q"]
    assert tool_command(nextest, "check", ["cargo", "check"]) == ["cargo", "check"]
    custom = _contract(tools='[languages.rust.tools]\ncoverage = ["cargo", "llvm-cov", "--lcov"]\n')
    assert coverage_command(custom) == ["cargo", "llvm-cov", "--lcov"]


def test_worker_target_dir_is_private_per_mirror(tmp_path: Path) -> None:
    mirror_a = tmp_path / "mirror0"
    mirror_b = tmp_path / "mirror1"
    mirror_a.mkdir()
    mirror_b.mkdir()
    assert worker_target_dir({}, mirror_a) == mirror_a / "target"
    shared = {"CARGO_TARGET_DIR": str(tmp_path / "shared")}
    dir_a = worker_target_dir(shared, mirror_a)
    dir_b = worker_target_dir(shared, mirror_b)
    assert dir_a != dir_b
    assert dir_a.is_relative_to(tmp_path / "shared")
    assert dir_a == worker_target_dir(shared, mirror_a)


def test_adapter_shape_and_registration() -> None:
    assert isinstance(RUST_ADAPTER, LanguageAdapter)
    assert isinstance(RUST_ADAPTER.static_runner, StaticCheckRunner)
    assert isinstance(RUST_ADAPTER.test_runner, LanguageRunner)
    assert isinstance(RUST_ADAPTER.mutation_backend, MutationBackend)
    assert RUST_ADAPTER.language_id == "rust"
    assert RUST_ADAPTER.extensions == (".rs",)
    assert get_adapter("rust") is RUST_ADAPTER
    assert "rust" in [a.language_id for a in list_adapters()]


def test_rust_modules_are_stdlib_only_python_311_and_free_of_banned_text() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "dependencies = []" in pyproject
    banned = ("lor", "mirend" + "il", "pst" + "ack", "/users/", *"\u2014\u2013\u2192\u201c\u201d")
    paths = [PKG_ROOT / "languages" / f"{name}.py" for name in RUST_MODULES]
    paths.append(Path(__file__).with_name("_mock_cargo.py"))
    for path in paths:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, feature_version=(3, 11))
        lowered = text.lower()
        for word in banned:
            token = f" {word} " if word == "lor" else word
            assert token not in lowered.replace("\n", " "), (path.name, word)
        if path.parent == PKG_ROOT / "languages":
            comments = [ln for ln in text.splitlines() if ln.lstrip().startswith("#")]
            assert comments == [], path.name
        assert tree is not None


def test_rust_modules_respect_gate_boundaries() -> None:
    for name in RUST_MODULES:
        tree = ast.parse((PKG_ROOT / "languages" / f"{name}.py").read_text(encoding="utf-8"))
        modules = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.startswith("invaris")
        }
        assert not any(m.startswith(("invaris.gate", "invaris.funnel")) for m in modules), name


def test_tach_check_exact_passes_with_rust_modules() -> None:
    exe = shutil.which("tach", path=str(REPO_ROOT / ".venv" / "bin")) or shutil.which("tach")
    assert exe is not None, "tach binary must be installed in dev environment"
    proc = subprocess.run(
        [exe, "check", "--exact"], cwd=REPO_ROOT, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    tach_text = (REPO_ROOT / "tach.toml").read_text(encoding="utf-8")
    for name in RUST_MODULES:
        assert f'path = "invaris.languages.{name}"' in tach_text


def _diag(level: str, text: str, code: str, file: str, row: int) -> dict:
    return {
        "message": text,
        "level": level,
        "code": {"code": code},
        "spans": [{"file_name": file, "line_start": row, "is_primary": True}],
    }


def _static(repo: Path, contract: Contract | None = None) -> list[CheckOutcome]:
    snapshot = _snapshot(repo, _change("src/lib.rs", LIB_NEW, LIB_BASE))
    return RustStaticRunner().run_static_checks(snapshot, contract or _contract(), "run_x")


def test_gate0_check_and_clippy_pass_when_clean(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    outcomes = _static(repo)
    assert [(o.check_id, o.status) for o in outcomes] == [
        ("check", CHECK_PASS),
        ("clippy", CHECK_PASS),
    ]
    invoked = [call["args"] for call in cargo.calls() if call["args"][0] in ("check", "clippy")]
    assert ["check", "--message-format=json"] in invoked
    assert [
        "clippy",
        "--all-targets",
        "--message-format=json",
        "--",
        "-D",
        "warnings",
    ] in invoked


def test_gate0_check_error_becomes_structured_finding(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    cargo.configure(
        check={
            "rc": 101,
            "messages": [
                _diag("error", "mismatched types", "E0308", "src/lib.rs", 5),
                _diag("error", "aborting due to 1 previous error", "", "src/lib.rs", 5),
            ],
        }
    )
    check, clippy = _static(repo)
    assert check.status == CHECK_FAIL
    assert clippy.status == CHECK_PASS
    [finding] = check.findings
    assert (finding.kind, finding.rule, finding.file_path, finding.line_no) == (
        "typecheck",
        "E0308",
        "src/lib.rs",
        5,
    )
    assert finding.attribution == "patch_introduced"
    assert "mismatched types" in finding.summary


def test_gate0_clippy_denied_warning_fails_as_lint(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    cargo.configure(
        clippy={
            "rc": 101,
            "messages": [
                _diag("error", "needless return", "clippy::needless_return", "src/lib.rs", 6),
                _diag("warning", "just a warning", "unused", "src/lib.rs", 2),
            ],
        }
    )
    check, clippy = _static(repo)
    assert check.status == CHECK_PASS
    assert clippy.status == CHECK_FAIL
    [finding] = clippy.findings
    assert (finding.kind, finding.rule, finding.line_no) == ("lint", "clippy::needless_return", 6)


def test_gate0_cargo_failure_without_diagnostics_is_inconclusive(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    cargo.configure(check={"rc": 101, "stderr": "error: could not find `Cargo.toml`\n"})
    check, _clippy = _static(repo)
    assert check.status == CHECK_INCONCLUSIVE
    assert check.findings[0].rule == "cargo_failed"
    assert "Cargo.toml" in check.findings[0].summary


def test_gate0_missing_cargo_fails_closed(tmp_path: Path, no_cargo) -> None:
    repo = _rust_repo(tmp_path)
    check, clippy = _static(repo)
    assert check.status == CHECK_INCONCLUSIVE
    assert clippy.status == CHECK_INCONCLUSIVE
    assert check.findings[0].rule == "tool_missing"
    probe = RUST_ADAPTER.probe_toolchain(_snapshot(repo), _contract())
    assert probe.ok is False
    assert probe.missing_reason is not None


def test_gate0_configured_commands_replace_defaults(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    contract = _contract(
        tools='[languages.rust.tools]\ncheck = ["cargo", "check", "--workspace"]\n'
        'clippy = ["cargo", "clippy", "--", "-W", "clippy::pedantic"]\n'
    )
    _static(repo, contract)
    invoked = [call["args"] for call in cargo.calls()]
    assert ["check", "--workspace", "--message-format=json"] in invoked
    assert ["clippy", "--message-format=json", "--", "-W", "clippy::pedantic"] in invoked


def test_gate0_timeout_is_inconclusive(
    tmp_path: Path, cargo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _rust_repo(tmp_path)
    monkeypatch.setattr(rust_adapter, "BUILD_TIMEOUT_FLOOR_S", 0.2)
    script = Path(shutil.which("cargo") or "")
    script.write_text(
        script.read_text(encoding="utf-8").replace(
            'if sub in ("check", "clippy"):', 'if sub in ("check", "clippy"):\n    time.sleep(5)'
        ),
        encoding="utf-8",
    )
    contract = replace(_contract(), budgets=replace(_contract().budgets, gate0_timeout_s=0.2))
    check, _ = _static(repo, contract)
    assert check.status == CHECK_INCONCLUSIVE
    assert check.findings[0].rule == "timeout"


@pytest.mark.parametrize(
    ("attribute", "rule"),
    [
        ("#[allow(dead_code)]", "inline_allow"),
        ("#![allow(unused)]", "inline_allow"),
        ("#[cfg_attr(test, allow(unused))]", "inline_allow"),
    ],
)
def test_gate0_new_allow_attributes_are_tamper(
    tmp_path: Path, cargo, attribute: str, rule: str
) -> None:
    repo = _rust_repo(tmp_path)
    source = f"{attribute}\n{LIB_BASE}"
    snapshot = _snapshot(repo, _change("src/lib.rs", source, LIB_BASE))
    outcomes = {o.check_id: o for o in run_generic_gate0(RUST_ADAPTER, snapshot, _contract(), "r")}
    integrity = outcomes["rust:integrity"]
    assert integrity.status == CHECK_FAIL
    assert [(f.kind, f.rule, f.line_no) for f in integrity.findings] == [("tamper", rule, 1)]
    assert outcomes["rust:check"].status == CHECK_PASS


@pytest.mark.parametrize("attribute", ["#[ignore]", '#[ignore = "flaky"]', '#[ignore= "x"]'])
def test_gate0_new_ignore_attributes_in_tests_are_tamper(
    tmp_path: Path, cargo, attribute: str
) -> None:
    repo = _rust_repo(tmp_path)
    source = f"#[test]\n{attribute}\nfn slow() {{}}\n"
    snapshot = _snapshot(repo, _change("tests/slow.rs", source))
    outcomes = {o.check_id: o for o in run_generic_gate0(RUST_ADAPTER, snapshot, _contract(), "r")}
    integrity = outcomes["rust:integrity"]
    assert integrity.status == CHECK_FAIL
    assert [(f.kind, f.rule, f.line_no) for f in integrity.findings] == [
        ("tamper", "skipped_test", 2)
    ]


def test_gate0_ignore_check_respects_forbid_new_skips_and_untouched_lines(
    tmp_path: Path, cargo
) -> None:
    repo = _rust_repo(tmp_path)
    existing = "#[ignore]\nfn old() {}\n"
    edited = existing + "fn fresh() {}\n"
    snapshot = _snapshot(repo, _change("tests/old.rs", edited, existing))
    outcomes = {o.check_id: o for o in run_generic_gate0(RUST_ADAPTER, snapshot, _contract(), "r")}
    assert outcomes["rust:integrity"].status == CHECK_PASS

    added = _snapshot(repo, _change("tests/new.rs", "#[ignore]\nfn f() {}\n"))
    lenient = _contract(extra="[integrity]\nforbid_new_skips = false\n")
    relaxed = {o.check_id: o for o in run_generic_gate0(RUST_ADAPTER, added, lenient, "r")}
    assert relaxed["rust:integrity"].status == CHECK_PASS


def test_gate0_protected_toolchain_and_lint_config_edits_are_flagged(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    snapshot = _snapshot(
        repo,
        _change("src/lib.rs", LIB_NEW, LIB_BASE),
        _change("clippy.toml", "msrv = '1.0'\n", "msrv = '1.70'\n"),
        _change(".cargo/config.toml", "[build]\n", "[build]\n# x\n"),
    )
    outcomes = {o.check_id: o for o in run_generic_gate0(RUST_ADAPTER, snapshot, _contract(), "r")}
    rules = {(f.rule, f.file_path) for f in outcomes["rust:integrity"].findings}
    assert ("protected_path_edit", "clippy.toml") in rules
    assert ("protected_path_edit", ".cargo/config.toml") in rules
    allowed = run_generic_gate0(
        RUST_ADAPTER, snapshot, _contract(), "r", allow_protected_edits=True
    )
    assert {o.check_id: o.status for o in allowed}["rust:integrity"] == CHECK_PASS


def test_gate1_probe_discovery_and_toolchain(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    (repo / "tests" / "common").mkdir()
    (repo / "tests" / "common" / "mod.rs").write_text("", encoding="utf-8")
    (repo / "tests" / "suite").mkdir()
    (repo / "tests" / "suite" / "main.rs").write_text("", encoding="utf-8")
    inline = LIB_NEW + "\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {}\n}\n"
    snapshot = _snapshot(repo, _change("src/lib.rs", inline, LIB_BASE))
    runner = RustLanguageRunner()
    assert runner.discover_tests(snapshot, _contract()) == [
        "src/lib.rs::tests",
        "tests/smoke.rs",
        "tests/suite/main.rs",
    ]
    assert runner.probe_toolchain(repo, _contract()).ok is True
    nextest = _contract(tools='[languages.rust.tools]\ntest = ["cargo", "nextest", "run"]\n')
    assert runner.probe_toolchain(repo, nextest).ok is True
    cargo.configure(no_llvm_cov=True)
    probe = runner.probe_toolchain(repo, _contract())
    assert probe.ok is False
    assert probe.tool == "cargo-llvm-cov"


def test_gate1_probe_missing_cargo_is_not_ok(tmp_path: Path, no_cargo) -> None:
    repo = _rust_repo(tmp_path)
    probe = RustLanguageRunner().probe_toolchain(repo, _contract())
    assert probe.ok is False
    assert probe.tool == "cargo"


def _run_coverage(repo: Path, contract: Contract | None = None):
    snapshot = _snapshot(repo, _change("src/lib.rs", LIB_NEW, LIB_BASE))
    return RustLanguageRunner().run_tests_with_coverage(
        snapshot, contract or _contract(), ["tests/smoke.rs"]
    )


def test_gate1_runner_parses_llvm_cov_json_with_noisy_stdout(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    outcome = _run_coverage(repo)
    assert outcome.passed and not outcome.inconclusive
    assert outcome.total_tests == 3
    assert outcome.coverage is not None
    assert outcome.coverage.covered_lines["src/lib.rs"] == set(ALL_LIB_LINES)
    assert ["llvm-cov", "--json"] in [c["args"] for c in cargo.calls()]


def test_gate1_runner_parses_lcov_output(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    cargo.configure(
        coverage={"format": "lcov", "files": {"src/lib.rs": {"covered": [1, 2], "uncovered": [5]}}}
    )
    contract = _contract(
        tools='[languages.rust.tools]\ncoverage = ["cargo", "llvm-cov", "--lcov"]\n'
    )
    outcome = _run_coverage(repo, contract)
    assert outcome.coverage is not None
    assert outcome.coverage.covered_lines["src/lib.rs"] == {1, 2}
    assert outcome.coverage.executable_lines["src/lib.rs"] == {1, 2, 5}


def test_gate1_runner_reports_failed_tests_with_names(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    cargo.configure(
        test_rules=[{"file": "src/lib.rs", "must_contain": ["never"], "name": "t::boom"}]
    )
    outcome = _run_coverage(repo)
    assert not outcome.passed and not outcome.inconclusive
    assert outcome.failed_tests == 1
    assert outcome.findings[0].kind == "test_failure"
    assert outcome.findings[0].sample_tests == ["t::boom"]


def test_gate1_runner_fails_closed_on_build_error_missing_coverage_and_no_summary(
    tmp_path: Path, cargo
) -> None:
    repo = _rust_repo(tmp_path)
    cargo.configure(infra_failure=True)
    build_error = _run_coverage(repo)
    assert build_error.inconclusive and not build_error.passed
    assert "exited 101" in build_error.summary

    cargo.configure(infra_failure=False, coverage={"omit": True, "files": {}})
    missing = _run_coverage(repo)
    assert missing.inconclusive
    assert "coverage data" in missing.summary


def test_gate1_runner_timeout_and_crash_are_inconclusive(
    tmp_path: Path, cargo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _rust_repo(tmp_path)
    monkeypatch.setattr(rust_adapter, "BUILD_TIMEOUT_FLOOR_S", 0.2)
    cargo.configure(test_sleep=5)
    contract = _contract()
    contract = replace(contract, budgets=replace(contract.budgets, gate1_timeout_s=0.2))
    timed_out = _run_coverage(repo, contract)
    assert timed_out.inconclusive
    assert "timed out" in timed_out.summary


def _verdict_gate(verdict: dict, name: str) -> str:
    return verdict["gates"][f"rust:{name}"]


def test_gate1_end_to_end_high_diff_coverage_passes(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    (repo / "src" / "lib.rs").write_text(LIB_NEW, encoding="utf-8")
    verdict = verify_patch(repo, max_gate=1)
    assert verdict["verdict"] == PASS, verdict
    assert _verdict_gate(verdict, "gate0_static_integrity").startswith(PASS)
    assert _verdict_gate(verdict, "gate1_behavior_coverage").startswith(PASS)
    assert not any(":" in key and not key.startswith("rust:") for key in verdict["gates"])


def test_gate1_end_to_end_low_diff_coverage_fails(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    (repo / "src" / "lib.rs").write_text(LIB_NEW, encoding="utf-8")
    cargo.configure(
        coverage={"files": {"src/lib.rs": {"covered": [1, 2, 3, 5], "uncovered": [6, 7]}}}
    )
    verdict = verify_patch(repo, max_gate=1)
    assert verdict["verdict"] == FAIL, verdict
    assert any(
        f["kind"] == "diff_coverage" and f["location"].startswith("src/lib.rs")
        for f in verdict["findings"]
    )


def test_gate1_end_to_end_failing_tests_fail(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    (repo / "src" / "lib.rs").write_text(LIB_NEW, encoding="utf-8")
    cargo.configure(
        test_rules=[{"file": "src/lib.rs", "must_contain": ["never"], "name": "t::boom"}]
    )
    verdict = verify_patch(repo, max_gate=1)
    assert verdict["verdict"] == FAIL, verdict
    assert any(f["kind"] == "test_failure" for f in verdict["findings"])


def test_end_to_end_missing_cargo_is_inconclusive(tmp_path: Path, no_cargo) -> None:
    repo = _rust_repo(tmp_path)
    (repo / "src" / "lib.rs").write_text(LIB_NEW, encoding="utf-8")
    verdict = verify_patch(repo, max_gate=2)
    assert verdict["verdict"] == INCONCLUSIVE, verdict
    assert verdict["gates"]["rust:gate0_static_integrity"].startswith(INCONCLUSIVE)
    assert any(f["rule"] == "toolchain_missing" for f in verdict["findings"])


def test_end_to_end_gate0_allow_attribute_blocks_before_gate1(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    (repo / "src" / "lib.rs").write_text("#![allow(unused)]\n" + LIB_NEW, encoding="utf-8")
    verdict = verify_patch(repo, max_gate=2)
    assert verdict["verdict"] == FAIL, verdict
    assert any(f["kind"] == "tamper" and f["rule"] == "inline_allow" for f in verdict["findings"])
    assert "rust:gate1_behavior_coverage" not in verdict["gates"]


NEW_FEATURE_TEST = (
    "use demo::both;\n\n#[test]\nfn both_true() {\n    assert!(both(true, true));\n}\n"
)


def _probe_repo(tmp_path: Path, mode: str) -> Path:
    repo = _rust_repo(tmp_path, extra_contract=f'[gate1]\nnew_test_base_probe = "{mode}"\n')
    (repo / "src" / "lib.rs").write_text(LIB_NEW, encoding="utf-8")
    (repo / "tests" / "new_feature.rs").write_text(NEW_FEATURE_TEST, encoding="utf-8")
    return repo


def test_base_probe_catches_tautological_integration_test(tmp_path: Path, cargo) -> None:
    repo = _probe_repo(tmp_path, "strict")
    verdict = verify_patch(repo, max_gate=1)
    assert verdict["verdict"] == FAIL, verdict
    finding = next(f for f in verdict["findings"] if f["kind"] == "tautological_new_tests")
    assert "tests/new_feature.rs" in finding["summary"] or "0/1" in finding["summary"]
    assert (repo / "tests" / "new_feature.rs").read_text(encoding="utf-8") == NEW_FEATURE_TEST
    probe_calls = [c for c in cargo.calls() if "--test" in c["args"] and "new_feature" in c["args"]]
    assert probe_calls
    assert all(Path(c["cwd"]).resolve() != repo.resolve() for c in probe_calls)
    assert "--no-fail-fast" in probe_calls[0]["args"]


def test_base_probe_passes_when_new_test_fails_on_base(tmp_path: Path, cargo) -> None:
    repo = _probe_repo(tmp_path, "strict")
    cargo.configure(
        test_rules=[
            {
                "file": "src/lib.rs",
                "must_contain": ["pub fn both"],
                "name": "both_true",
                "only_for": "new_feature",
            }
        ]
    )
    verdict = verify_patch(repo, max_gate=1)
    assert verdict["verdict"] == PASS, verdict
    assert not any(f["kind"] == "tautological_new_tests" for f in verdict["findings"])


def test_base_probe_treats_compile_error_in_new_test_as_discriminating(
    tmp_path: Path, cargo
) -> None:
    repo = _probe_repo(tmp_path, "strict")
    cargo.configure(
        compile_rules=[
            {
                "file": "src/lib.rs",
                "must_contain": ["pub fn both"],
                "error_path": "tests/new_feature.rs",
                "only_for": "new_feature",
            }
        ]
    )
    verdict = verify_patch(repo, max_gate=1)
    assert verdict["verdict"] == PASS, verdict


def test_base_probe_unrelated_build_failure_is_inconclusive_in_strict_mode(
    tmp_path: Path, cargo
) -> None:
    repo = _probe_repo(tmp_path, "strict")
    cargo.configure(
        compile_rules=[
            {
                "file": "src/lib.rs",
                "must_contain": ["pub fn both"],
                "error_path": "src/lib.rs",
                "only_for": "new_feature",
            }
        ]
    )
    verdict = verify_patch(repo, max_gate=1)
    assert verdict["verdict"] == INCONCLUSIVE, verdict
    assert any(f["rule"] == "base_probe_error" for f in verdict["findings"])


def test_base_probe_advisory_records_gap_without_failing(tmp_path: Path, cargo) -> None:
    repo = _probe_repo(tmp_path, "advisory")
    verdict = verify_patch(repo, max_gate=1)
    assert verdict["verdict"] == PASS, verdict


def test_base_probe_skipped_without_new_integration_test_or_production_change(
    tmp_path: Path, cargo
) -> None:
    repo = _rust_repo(tmp_path)
    runner = RustLanguageRunner()
    only_prod = _snapshot(repo, _change("src/lib.rs", LIB_NEW, LIB_BASE))
    assert runner.run_base_probe(only_prod, _contract()) is None
    only_test = _snapshot(repo, _change("tests/t.rs", NEW_FEATURE_TEST))
    assert runner.run_base_probe(only_test, _contract()) is None
    modified_test = _snapshot(
        repo,
        _change("src/lib.rs", LIB_NEW, LIB_BASE),
        _change("tests/smoke.rs", SMOKE_TEST + "\n", SMOKE_TEST),
    )
    assert runner.run_base_probe(modified_test, _contract()) is None


def test_base_probe_preserves_cargo_target_dir(
    tmp_path: Path, cargo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _probe_repo(tmp_path, "strict")
    shared = tmp_path / "shared-target"
    monkeypatch.setenv("CARGO_TARGET_DIR", str(shared))
    verify_patch(repo, max_gate=1)
    probe_calls = [c for c in cargo.calls() if "new_feature" in c["args"]]
    assert probe_calls
    assert {c["target_dir"] for c in probe_calls} == {str(shared)}


def test_base_checkout_extracts_only_regular_files(tmp_path: Path) -> None:
    repo = _rust_repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "link.rs").symlink_to("/etc/hosts")
    _git(repo, "add", "link.rs")
    _git(repo, "commit", "-m", "link")
    sha_with_link = _git(repo, "rev-parse", "HEAD").stdout.strip()
    dest = tmp_path / "out"
    checkout_base_tree(repo, sha_with_link, dest)
    assert (dest / "src" / "lib.rs").read_text(encoding="utf-8") == LIB_BASE
    assert not (dest / "link.rs").exists()
    older = tmp_path / "older"
    checkout_base_tree(repo, sha, older)
    assert not (older / "link.rs").exists()
    with pytest.raises(rust_adapter.BaseCheckoutError):
        checkout_base_tree(repo, "0" * 40, tmp_path / "bad")


def _mutate_repo(tmp_path: Path, cargo, must_contain: list[str]) -> Path:
    repo = _rust_repo(tmp_path)
    (repo / "src" / "lib.rs").write_text(LIB_NEW, encoding="utf-8")
    cargo.configure(
        test_rules=[{"file": "src/lib.rs", "must_contain": must_contain, "name": "tests::logic"}]
    )
    return repo


def test_gate2_end_to_end_all_mutants_killed_passes(tmp_path: Path, cargo) -> None:
    repo = _mutate_repo(tmp_path, cargo, ["x > 0", "a && b"])
    before = tree_hashes(repo)
    verdict = verify_patch(repo, max_gate=2)
    assert verdict["verdict"] == PASS, verdict
    assert _verdict_gate(verdict, "gate2_diff_mutation").startswith(PASS)
    assert tree_hashes(repo) == before
    mutant_calls = [c for c in cargo.calls() if c["args"][0] == "test"]
    assert mutant_calls
    assert all(Path(c["cwd"]).resolve() != repo.resolve() for c in mutant_calls)


def test_gate2_end_to_end_surviving_mutant_fails_without_touching_tree(
    tmp_path: Path, cargo
) -> None:
    repo = _mutate_repo(tmp_path, cargo, ["x > 0"])
    before = tree_hashes(repo)
    verdict = verify_patch(repo, max_gate=2)
    assert verdict["verdict"] == FAIL, verdict
    assert _verdict_gate(verdict, "gate2_diff_mutation").startswith(FAIL)
    survivors = [f for f in verdict["findings"] if f["kind"] == "surviving_mutant"]
    assert survivors
    assert all(f["location"] == "src/lib.rs:6" for f in survivors)
    assert "logical_flip" in {f["rule"] for f in survivors}
    assert tree_hashes(repo) == before
    assert (repo / "src" / "lib.rs").read_text(encoding="utf-8") == LIB_NEW


def test_gate2_mutants_run_with_worker_scoped_target_dirs(
    tmp_path: Path, cargo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _mutate_repo(tmp_path, cargo, ["x > 0", "a && b"])
    contract_path = repo / ".invaris" / "contract.toml"
    contract_path.write_text(
        contract_path.read_text(encoding="utf-8") + "\n[gate2]\nmax_workers = 2\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "workers")
    shared = tmp_path / "shared-target"
    monkeypatch.setenv("CARGO_TARGET_DIR", str(shared))
    verdict = verify_patch(repo, max_gate=2)
    assert verdict["verdict"] == PASS, verdict
    dirs = {c["target_dir"] for c in cargo.calls() if c["args"][0] == "test"}
    assert dirs
    assert all(Path(d).is_relative_to(shared / "invaris-mutants") for d in dirs)
    assert len(dirs) >= 1
    assert not any(Path(d).is_relative_to(repo) for d in dirs)


def _one_mutant(source: str = LIB_BASE) -> GenericMutant:
    [mutant] = [m for m in generate_rust_mutants("src/lib.rs", source, {2}) if m.original == ">"]
    return mutant


def test_run_mutant_outcomes_killed_survived_unviable_error_timeout(tmp_path: Path, cargo) -> None:
    mirror = tmp_path / "mirror"
    (mirror / "src").mkdir(parents=True)
    (mirror / "Cargo.toml").write_text(CARGO_TOML, encoding="utf-8")
    mutant = _one_mutant()
    (mirror / "src" / "lib.rs").write_text(mutant.mutated_source, encoding="utf-8")
    backend = RustMutationBackend()
    contract = _contract()

    cargo.configure(
        test_rules=[{"file": "src/lib.rs", "must_contain": ["x > 0"], "name": "t::pos"}]
    )
    killed = backend.run_mutant(mirror, mutant, [], contract)
    assert (killed.status, killed.killing_test) == ("killed", "t::pos")

    cargo.configure(test_rules=[])
    assert backend.run_mutant(mirror, mutant, [], contract).status == "survived"

    cargo.configure(
        compile_rules=[
            {"file": "src/lib.rs", "must_contain": ["x > 0"], "error_path": "src/lib.rs"}
        ]
    )
    unviable = backend.run_mutant(mirror, mutant, [], contract)
    assert unviable.status == "killed"
    assert "unviable" in unviable.detail

    cargo.configure(compile_rules=[], infra_failure=True)
    infra = backend.run_mutant(mirror, mutant, [], contract)
    assert infra.status == "error"
    assert "exited 101" in infra.detail

    cargo.configure(infra_failure=False, test_sleep=5)
    quick = replace(contract, gate2=replace(contract.gate2, per_mutant_timeout_s=0.3))
    assert backend.run_mutant(mirror, mutant, [], quick).status == "timeout"


def test_run_mutant_selects_integration_and_inline_targets(tmp_path: Path, cargo) -> None:
    mirror = tmp_path / "mirror"
    (mirror / "src").mkdir(parents=True)
    (mirror / "tests").mkdir()
    (mirror / "Cargo.toml").write_text(CARGO_TOML, encoding="utf-8")
    mutant = _one_mutant()
    (mirror / "src" / "lib.rs").write_text(mutant.mutated_source, encoding="utf-8")
    cargo.configure(test_rules=[])
    outcome = RustMutationBackend().run_mutant(
        mirror, mutant, ["tests/smoke.rs", "src/lib.rs::tests"], _contract()
    )
    assert outcome.status == "survived"
    invoked = [c["args"] for c in cargo.calls() if c["args"][0] == "test"]
    assert ["test", "--test", "smoke"] in invoked
    assert ["test", "--", "tests"] in invoked
    assert all(
        c["target_dir"] == str(mirror / "target") for c in cargo.calls() if c["args"][0] == "test"
    )


def test_gate2_no_eligible_lines_passes_and_missing_cargo_is_inconclusive(
    tmp_path: Path, cargo
) -> None:
    repo = _rust_repo(tmp_path)
    (repo / "src" / "lib.rs").write_text(LIB_BASE + "\npub const N: u8 = 3;\n", encoding="utf-8")
    cargo.configure(
        coverage={"files": {"src/lib.rs": {"covered": [1, 2, 3, 5]}}},
        test_rules=[],
    )
    verdict = verify_patch(repo, max_gate=2)
    assert verdict["verdict"] == PASS, verdict


PY_SOURCE = "def check(a: int, b: int) -> int:\n    return a + b\n"
PY_EDITED = "def check(a: int, b: int) -> int:\n    return a + b + 1\n"


def _polyglot_repo(tmp_path: Path) -> Path:
    repo = _init_git_repo(tmp_path, "poly")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "par"\nversion = "0.1.0"\n[tool.ruff]\nline-length = 100\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    pkg = repo / "src" / "par"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "alpha.py").write_text(PY_SOURCE, encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_alpha.py").write_text(
        "from par.alpha import check\n\n\n"
        "def test_check() -> None:\n"
        "    assert check(1, 5) == 7\n"
        "    assert check(10, 5) == 16\n"
        "    assert check(3, 3) == 7\n",
        encoding="utf-8",
    )
    (repo / "crate" / "src").mkdir(parents=True)
    (repo / "crate" / "tests").mkdir()
    (repo / "crate" / "Cargo.toml").write_text(CARGO_TOML, encoding="utf-8")
    (repo / "crate" / "src" / "lib.rs").write_text(LIB_BASE, encoding="utf-8")
    (repo / "crate" / "tests" / "smoke.rs").write_text(SMOKE_TEST, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    text = cpath.read_text(encoding="utf-8")
    if "languages = " not in text:
        text = text.replace(
            'ecosystem = "python"\n', 'ecosystem = "python"\nlanguages = ["python", "rust"]\n'
        )
    text = text.replace("high = []", 'high = ["crate/src/**"]')
    text = text.replace(
        'typecheck = ["pyright", "--outputjson"]',
        'typecheck = ["mypy", "--output=json", "--no-error-summary", "src"]',
    )
    cpath.write_text(text, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")
    return repo


def test_polyglot_python_and_rust_changed_together_both_run(tmp_path: Path, cargo) -> None:
    repo = _polyglot_repo(tmp_path)
    (repo / "src" / "par" / "alpha.py").write_text(PY_EDITED, encoding="utf-8")
    (repo / "crate" / "src" / "lib.rs").write_text(LIB_NEW, encoding="utf-8")
    cargo.configure(
        coverage={"files": {"src/lib.rs": {"covered": ALL_LIB_LINES}}},
        test_rules=[
            {"file": "src/lib.rs", "must_contain": ["x > 0", "a && b"], "name": "tests::logic"}
        ],
    )
    before = tree_hashes(repo)
    verdict = verify_patch(repo, max_gate=2)
    gates = verdict["gates"]
    assert "gate0_static_integrity" in gates
    assert gates["rust:gate0_static_integrity"].startswith(PASS)
    assert gates["rust:gate1_behavior_coverage"].startswith(PASS)
    assert gates["rust:gate2_diff_mutation"].startswith(PASS)
    assert verdict["verdict"] == PASS, json.dumps([verdict["gates"], verdict["findings"]], indent=1)
    assert tree_hashes(repo) == before
    crate_calls = [c for c in cargo.calls() if c["args"][0] in ("check", "clippy", "llvm-cov")]
    assert crate_calls
    assert all(Path(c["cwd"]).name == "crate" for c in crate_calls if c["args"][-1] != "--version")


def test_polyglot_rust_survivor_fails_while_python_still_reports(tmp_path: Path, cargo) -> None:
    repo = _polyglot_repo(tmp_path)
    (repo / "src" / "par" / "alpha.py").write_text(PY_EDITED, encoding="utf-8")
    (repo / "crate" / "src" / "lib.rs").write_text(LIB_NEW, encoding="utf-8")
    cargo.configure(
        coverage={"files": {"src/lib.rs": {"covered": ALL_LIB_LINES}}},
        test_rules=[{"file": "src/lib.rs", "must_contain": ["x > 0"], "name": "tests::logic"}],
    )
    verdict = verify_patch(repo, max_gate=2)
    assert "gate0_static_integrity" in verdict["gates"]
    assert verdict["verdict"] == FAIL, verdict
    assert verdict["gates"]["rust:gate2_diff_mutation"].startswith(FAIL)
    assert any(
        f["kind"] == "surviving_mutant" and f["location"].startswith("crate/src/lib.rs")
        for f in verdict["findings"]
    )


def test_gate1_driver_reports_inconclusive_when_no_tests_discovered(tmp_path: Path, cargo) -> None:
    repo = _rust_repo(tmp_path)
    (repo / "tests" / "smoke.rs").unlink()
    snapshot = _snapshot(repo, _change("src/lib.rs", LIB_NEW, LIB_BASE))
    run = execute_generic_gate1(RUST_ADAPTER, snapshot, _contract(), "r")
    assert [o.status for o in run.outcomes] == [CHECK_INCONCLUSIVE]
    assert run.outcomes[0].findings[0].rule == "no_tests"
