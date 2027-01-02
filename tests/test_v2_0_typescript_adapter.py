"""v2.0 TypeScript and JavaScript adapter verified with executable mock CLIs (no Node needed)."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import shutil
import stat
import sys
import tokenize
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from _helpers import tree_hashes
from invaris.contract import Contract, init_repo, parse_contract
from invaris.funnel import verify_patch
from invaris.gate1.generic import execute_generic_gate1
from invaris.gate2.generic import run_generic_gate2
from invaris.languages.gate0_generic import run_generic_gate0
from invaris.languages.protocol import (
    LanguageAdapter,
    LanguageRunner,
    MirrorPreparer,
    MutationBackend,
    StaticCheckRunner,
)
from invaris.languages.registry import get_adapter
from invaris.languages.selection import production_changes
from invaris.languages.ts_coverage import (
    CoverageFormatError,
    parse_test_results_json,
    parse_test_summary_text,
)
from invaris.languages.ts_diagnostics import (
    parse_eslint_json,
    parse_lint_output,
    parse_tsc_output,
    tsc_global_errors,
)
from invaris.languages.ts_lexer import executable_lines, scan
from invaris.languages.ts_mutator import generate_ts_mutants
from invaris.languages.ts_tools import (
    build_test_argv,
    configured_command,
    detect_lint_command,
    detect_test_command,
    link_node_modules,
    resolve_argv,
)
from invaris.languages.typescript_adapter import (
    TYPESCRIPT_ADAPTER,
    TypeScriptLanguageRunner,
    TypeScriptMutationBackend,
    is_test_file,
    parse_istanbul_coverage_json,
    parse_v8_coverage_json,
)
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

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "src" / "invaris"

RULE_LINE = "\u2501" * 8
MATH_SOURCE = (
    "export function clamp(value: number, max: number): number {\n"
    "  if (value > max) {\n"
    "    return max;\n"
    "  }\n"
    "  return value;\n"
    "}\n"
    "\n"
    "export function isAdult(age: number): boolean {\n"
    "  return age >= 18 && age < 150;\n"
    "}\n"
)
MATH_PATH = "web/math.ts"
MATH_TEST_PATH = "web/math.test.ts"
MATH_EXECUTABLE = [2, 3, 5, 9]
KILLING_ASSERTS = (
    f"// mock-assert: {MATH_PATH} :: if (value > max) {{\n"
    f"// mock-assert: {MATH_PATH} :: return age >= 18 && age < 150;\n"
)
WEAK_ASSERTS = f"// mock-assert: {MATH_PATH} :: if (value > max) {{\n"
TAUTOLOGICAL_ASSERTS = "// mock-assert: web/seed.ts :: export const seed\n"


def math_test_source(asserts: str = KILLING_ASSERTS) -> str:
    return (
        'import { expect, it } from "vitest";\n'
        'import { clamp, isAdult } from "./math";\n'
        f"{asserts}"
        'it("clamps", () => { expect(clamp(5, 3)).toBe(3); });\n'
        'it("adult", () => { expect(isAdult(20)).toBe(true); });\n'
    )


MOCK_RUNNER = """#!__PYTHON__
import json, os, re, sys, time
STATE = __STATE__
args = sys.argv[1:]
if "--version" in args:
    print("mock-runner 1.0.0")
    sys.exit(0)
cfg = {}
cfg_path = os.path.join(STATE, "runner.json")
if os.path.exists(cfg_path):
    cfg = json.load(open(cfg_path))


def flag(prefix):
    for a in args:
        if a.startswith(prefix):
            return a[len(prefix):]
    return None


out_file = flag("--outputFile=")
cov_dir = flag("--coverage.reportsDirectory=") or flag("--coverageDirectory=")
targets = [a for a in args if not a.startswith("-") and a != "run"]
with open(os.path.join(STATE, "runner.calls"), "a") as fh:
    fh.write(json.dumps({
        "argv": args,
        "cwd": os.getcwd(),
        "node_modules_link": os.path.islink("node_modules"),
        "ci": os.environ.get("CI"),
        "probe_env": os.environ.get("INVARIS_TEST_PROBE"),
    }) + "\\n")
if cfg.get("crash"):
    sys.stderr.write("runner exploded\\n")
    sys.exit(2)
if cfg.get("hang"):
    time.sleep(60)
suites = []
failed = total = 0
for target in targets:
    text = open(target).read() if os.path.exists(target) else ""
    asserts = re.findall(r"// mock-assert: (\\S+) :: (.*)", text)
    results = []
    for index, (rel, needle) in enumerate(asserts or [(None, None)]):
        total += 1
        ok = rel is None or (os.path.exists(rel) and needle in open(rel).read())
        failed += 0 if ok else 1
        results.append({
            "fullName": "%s case %d" % (target, index),
            "title": "case %d" % index,
            "status": "passed" if ok else "failed",
            "failureMessages": [] if ok else ["expected %r in %s" % (needle, rel)],
        })
    status = "failed" if any(r["status"] == "failed" for r in results) else "passed"
    suites.append({"name": os.path.abspath(target), "status": status, "assertionResults": results})
if cfg.get("suite_error"):
    suites.append({"name": os.path.abspath("web/broken.test.ts"), "status": "failed",
                   "message": "SyntaxError: unexpected token", "assertionResults": []})
if cov_dir and not cfg.get("no_coverage"):
    os.makedirs(cov_dir, exist_ok=True)
    if cfg.get("coverage_format") == "v8":
        script_results = []
        for rel, entry in cfg.get("files", {}).items():
            src = open(rel).read()
            lines = src.splitlines(keepends=True)
            starts = [sum(len(x) for x in lines[:i]) for i in range(len(lines) + 1)]
            ranges = [{"startOffset": 0, "endOffset": len(src), "count": 1}]
            for line in entry.get("uncovered", []):
                ranges.append({"startOffset": starts[line - 1], "endOffset": starts[line],
                               "count": 0})
            script_results.append({
                "url": "file://" + os.path.abspath(rel),
                "functions": [{"functionName": "", "ranges": ranges, "isBlockCoverage": True}],
            })
        json.dump({"result": script_results}, open(os.path.join(cov_dir, "coverage-0.json"), "w"))
    else:
        report = {}
        for rel, entry in cfg.get("files", {}).items():
            absolute = os.path.abspath(rel)
            statements = {}
            counts = {}
            for index, line in enumerate(entry["executable"]):
                where = {"line": line, "column": 0}
                statements[str(index)] = {"start": where, "end": where}
                counts[str(index)] = 1 if line in entry["covered"] else 0
            report[absolute] = {"path": absolute, "statementMap": statements, "s": counts,
                                "branchMap": {}, "b": {}}
        json.dump(report, open(os.path.join(cov_dir, "coverage-final.json"), "w"))
if out_file and not cfg.get("omit_results"):
    json.dump({"numTotalTests": total, "numFailedTests": failed, "testResults": suites},
              open(out_file, "w"))
if cfg.get("omit_results"):
    print("Tests:       %d failed, %d passed, %d total" % (failed, total - failed, total))
sys.exit(1 if failed or cfg.get("suite_error") else 0)
"""

MOCK_TOOL = """#!__PYTHON__
import json, os, sys, time
STATE = __STATE__
if "--version" in sys.argv:
    print("mock-tool 1.0.0")
    sys.exit(0)
with open(STATE + ".calls", "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
if os.path.exists(STATE):
    spec = json.load(open(STATE))
    if spec.get("sleep"):
        time.sleep(spec["sleep"])
    sys.stdout.write(spec.get("stdout", ""))
    sys.stderr.write(spec.get("stderr", ""))
    sys.exit(spec.get("exit", 0))
"""


def install_bin(repo: Path, name: str, template: str, state: Path) -> Path:
    bin_dir = repo / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = template.replace("__PYTHON__", sys.executable).replace("__STATE__", repr(str(state)))
    path = bin_dir / name
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class Rig:
    def __init__(self, repo: Path, state: Path) -> None:
        self.repo = repo
        self.state = state

    def configure_runner(self, **cfg: object) -> None:
        base: dict[str, object] = {
            "files": {MATH_PATH: {"executable": MATH_EXECUTABLE, "covered": MATH_EXECUTABLE}}
        }
        base.update(cfg)
        (self.state / "runner.json").write_text(json.dumps(base), encoding="utf-8")

    def configure_tool(self, name: str, **spec: object) -> None:
        (self.state / f"{name}.json").write_text(json.dumps(spec), encoding="utf-8")

    def calls(self, name: str) -> list[dict]:
        path = self.state / ("runner.calls" if name == "runner" else f"{name}.json.calls")
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def write_patch(self, asserts: str = KILLING_ASSERTS, source: str = MATH_SOURCE) -> None:
        (self.repo / MATH_PATH).write_text(source, encoding="utf-8")
        (self.repo / MATH_TEST_PATH).write_text(math_test_source(asserts), encoding="utf-8")


def make_rig(
    tmp_path: Path,
    *,
    languages: str = '["typescript"]',
    with_python: bool = False,
    extra_contract: str = "",
    probe_mode: str = "advisory",
    runner_name: str = "vitest",
    deps: str = '{"devDependencies": {"vitest": "^1.6.0", "typescript": "^5.4.0"}}',
    tsc: bool = True,
) -> Rig:
    repo = _init_git_repo(tmp_path, "ts")
    state = tmp_path / "state"
    state.mkdir()
    (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    (repo / "package.json").write_text(deps, encoding="utf-8")
    (repo / "tsconfig.json").write_text('{"compilerOptions": {"strict": true}}\n', encoding="utf-8")
    (repo / "web").mkdir()
    (repo / "web" / "seed.ts").write_text("export const seed = 1;\n", encoding="utf-8")
    if with_python:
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
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    text = cpath.read_text(encoding="utf-8")
    if "languages = " in text:
        text = (
            "\n".join(
                f"languages = {languages}" if line.startswith("languages = ") else line
                for line in text.splitlines()
            )
            + "\n"
        )
    else:
        text = text.replace(
            'ecosystem = "python"\n', f'ecosystem = "python"\nlanguages = {languages}\n'
        )
    text = text.replace("high = []", 'high = ["web/**"]')
    text = text.replace(
        'typecheck = ["pyright", "--outputjson"]',
        'typecheck = ["mypy", "--no-error-summary", "src"]',
    )
    text = text.replace('new_test_base_probe = "advisory"', f'new_test_base_probe = "{probe_mode}"')
    cpath.write_text(text + extra_contract, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")
    install_bin(repo, runner_name, MOCK_RUNNER, state)
    if tsc:
        install_bin(repo, "tsc", MOCK_TOOL, state / "tsc.json")
    rig = Rig(repo, state)
    rig.configure_runner()
    return rig


POLY_PY = (
    "def check_alpha(x: int, limit: int) -> int:\n"
    "    if x < limit:\n"
    "        return x + 1\n"
    "    return limit\n"
)
POLY_PY_EDITED = POLY_PY.replace("x + 1", "1 + x")


def contract_with(tools: str = "", **overrides: Any) -> Contract:
    text = (
        '[project]\nname = "demo"\n\n[tools]\ntest = ["pytest"]\n\n'
        '[risk_tiers]\nhigh = ["web/**"]\nmedium = ["src/**"]\n'
    )
    if tools:
        text += f"\n[languages.typescript.tools]\n{tools}\n"
    return replace(parse_contract(text), **overrides)


def change(path: str, content: str | None, base: str | None = None) -> FileChange:
    sha = hashlib.sha256(content.encode()).hexdigest() if content is not None else None
    return FileChange(
        path=path,
        status="M" if base is not None else "A",
        base_content=base,
        working_content=content,
        base_sha256=None,
        working_sha256=sha,
    )


def snapshot_for(root: Path, *changes: FileChange, base_sha: str = "a" * 40) -> Snapshot:
    return Snapshot(
        repo_root=root,
        base_ref="HEAD",
        base_sha=base_sha,
        candidate_hash="sha256:test",
        changes=list(changes),
    )


def hermetic_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shims = tmp_path / "shims"
    shims.mkdir(exist_ok=True)
    git_bin = shutil.which("git")
    assert git_bin is not None
    if not (shims / "git").exists():
        (shims / "git").symlink_to(git_bin)
    monkeypatch.setenv("PATH", str(shims))


def outcome_by_id(outcomes: list[CheckOutcome], check_id: str) -> CheckOutcome:
    return next(o for o in outcomes if o.check_id == check_id)


def test_lexer_separates_code_from_comments_strings_templates_and_regex() -> None:
    source = (
        "const a = 1; // a === b\n"
        "/* if (x && y) */ const s = 'x && y' + \"p || q\";\n"
        "const t = `v ${a < 2 ? `n ${b}` : 'z'} w`;\n"
        "const r = /[<>]&&/g;\n"
        "const q = a / 2 / 3;\n"
    )
    kinds = [(t.kind, t.text) for t in scan(source)]
    assert ("comment", "// a === b") in kinds
    assert ("comment", "/* if (x && y) */") in kinds
    assert ("string", "'x && y'") in kinds
    assert ("string", '"p || q"') in kinds
    assert ("template", "`v ${a < 2 ? `n ${b}` : 'z'} w`") in kinds
    assert ("regex", "/[<>]&&/g") in kinds
    assert [t.text for t in scan(source) if t.kind == "punct"].count("/") == 2
    assert not any(t.kind == "punct" and t.text == "&&" for t in scan(source))


def test_lexer_handles_unterminated_literals_without_hanging() -> None:
    for broken in ("const s = 'abc\nlet x = 1;\n", "const t = `abc ${", "/* never closed", "x = '"):
        tokens = scan(broken)
        assert tokens
        assert tokens[-1].end <= len(broken)


def test_executable_lines_skip_comments_blanks_and_structural_only_lines() -> None:
    source = "// header\n\nfunction f() {\n  /* note */\n  return 1;\n}\n});\n"
    assert sorted(executable_lines(source)) == [3, 5]


def mutate(source: str, lines: set[int] | None = None) -> dict[tuple[int, str], str]:
    target = lines if lines is not None else set(range(1, source.count("\n") + 2))
    return {
        (m.line, m.operator): m.mutated for m in generate_ts_mutants("web/x.ts", source, target)
    }


def test_mutator_flips_equality_boundaries_logic_booleans_and_arithmetic() -> None:
    mutants = mutate(
        "const a = x === 1;\n"
        "const b = x !== 1;\n"
        "const c = x == 1;\n"
        "const d = x != 1;\n"
        "const e = x < 1;\n"
        "const f = x <= 1;\n"
        "const g = x > 1;\n"
        "const h = x >= 1;\n"
        "const i = x && y;\n"
        "const j = x || y;\n"
        "const k = x ?? y;\n"
        "const l = x + y;\n"
        "const m = x - y;\n"
        "const n = x * y;\n"
        "const o = x / y;\n"
        "const p = true;\n"
        "const q = false;\n"
        "function r() { return true; }\n"
        "function s() { return false; }\n"
    )
    assert mutants[(1, "boundary_eq3_to_ne3")] == "!=="
    assert mutants[(2, "boundary_ne3_to_eq3")] == "==="
    assert mutants[(3, "boundary_eq_to_ne")] == "!="
    assert mutants[(4, "boundary_ne_to_eq")] == "=="
    assert mutants[(5, "boundary_lt_to_le")] == "<="
    assert mutants[(6, "boundary_le_to_lt")] == "<"
    assert mutants[(7, "boundary_gt_to_ge")] == ">="
    assert mutants[(8, "boundary_ge_to_gt")] == ">"
    assert mutants[(9, "bool_and_to_or")] == "||"
    assert mutants[(10, "bool_or_to_and")] == "&&"
    assert mutants[(11, "nullish_to_or")] == "||"
    assert mutants[(12, "arith_add_to_sub")] == "-"
    assert mutants[(13, "arith_sub_to_add")] == "+"
    assert mutants[(14, "arith_mul_to_div")] == "/"
    assert mutants[(15, "arith_div_to_mul")] == "*"
    assert mutants[(16, "bool_true_to_false")] == "false"
    assert mutants[(17, "bool_false_to_true")] == "true"
    assert mutants[(18, "return_true_to_false")] == "false"
    assert mutants[(19, "return_false_to_true")] == "true"


def test_mutated_source_changes_exactly_one_token() -> None:
    source = "export const ok = (a: number): boolean => a >= 18 && a < 65;\n"
    mutants = generate_ts_mutants("web/x.ts", source, {1})
    assert {m.operator for m in mutants} == {
        "boundary_ge_to_gt",
        "bool_and_to_or",
        "boundary_lt_to_le",
    }
    for m in mutants:
        assert m.mutated_source != source
        assert len(m.mutated_source) - len(source) == len(m.mutated) - len(m.original)
        assert m.mutated_source[m.col_offset : m.col_offset + len(m.mutated)] == m.mutated
        assert source[m.col_offset : m.col_offset + len(m.original)] == m.original


def test_mutator_never_mutates_comments_strings_templates_or_regex() -> None:
    source = (
        "// a === b && true\n"
        "/* if (a >= 1 && b < 2) { return true; } */\n"
        "const s = ['a === b && true', \"x || y\"];\n"
        "const t = `a ${'b'} === c && true`;\n"
        "const r = /a&&b|c<d/;\n"
        "/**\n"
        " * @returns x > 1 ? true : false\n"
        " */\n"
    )
    assert generate_ts_mutants("web/x.ts", source, set(range(1, 12))) == []


def test_mutator_skips_generics_arrows_jsx_unary_and_compound_operators() -> None:
    source = (
        "const m: Map<string, Array<number>> = new Map();\n"
        "const f = <T,>(x: T): T => x;\n"
        "const g = (a: number) => a;\n"
        "const h = <div>text</div>;\n"
        "let n = -x; n++; n--; n += 1; n -= 1; n *= 2; n /= 2;\n"
        "const w = a ? b : c;\n"
        "type Flag = { on: true; off: false };\n"
        "function p(flag: true) {}\n"
        "export * from './other';\n"
        "import * as ns from './ns';\n"
        "function* gen() { yield* other(); }\n"
    )
    assert generate_ts_mutants("web/x.ts", source, set(range(1, 14))) == []


def test_mutator_handles_ternary_booleans_and_restricts_to_target_lines() -> None:
    source = "const a = cond ? true : false;\nconst b = x === 1;\nconst c = y === 2;\n"
    assert {k for k in mutate(source, {1})} == {
        (1, "bool_true_to_false"),
        (1, "bool_false_to_true"),
    }
    assert {line for line, _ in mutate(source, {2, 3})} == {2, 3}
    assert generate_ts_mutants("web/x.ts", source, set()) == []


def test_mutator_is_deterministic_and_ids_are_unique() -> None:
    source = "if (a === 1 && b !== 2 || c >= 3) { return a + b; }\n"
    first = generate_ts_mutants("web/x.ts", source, {1})
    second = generate_ts_mutants("web/x.ts", source, {1})
    assert first == second
    assert len({m.mutant_id for m in first}) == len(first)
    assert [m.col_offset for m in first] == sorted(m.col_offset for m in first)
    other_path = generate_ts_mutants("web/y.ts", source, {1})
    assert {m.mutant_id for m in first}.isdisjoint({m.mutant_id for m in other_path})


def test_mutator_risk_ranks_conditions_above_core_logic_above_logging() -> None:
    source = (
        "if (a >= 1) { run(); }\n"
        "const total = a + b;\n"
        "console.log(a + b);\n"
        "function f() { return a + b; }\n"
    )
    mutants = generate_ts_mutants("w.ts", source, {1, 2, 3, 4})
    scores = {(m.line, m.operator): m.risk_score for m in mutants}
    reasons = {(m.line, m.operator): m.risk_reasons for m in mutants}
    condition = scores[(1, "boundary_ge_to_gt")]
    core, returned, logged = (scores[(n, "arith_add_to_sub")] for n in (2, 4, 3))
    assert condition > returned >= core > logged
    assert "guard_condition" in reasons[(1, "boundary_ge_to_gt")]
    assert "logging" in reasons[(3, "arith_add_to_sub")]
    assert "return_value" in reasons[(4, "arith_add_to_sub")]


def istanbul_payload(repo: Path) -> str:
    absolute = str((repo / "src" / "math.ts").resolve())

    def loc(line: int) -> dict:
        return {"start": {"line": line, "column": 0}, "end": {"line": line, "column": 9}}

    return json.dumps(
        {
            absolute: {
                "path": absolute,
                "statementMap": {"0": loc(2), "1": loc(3), "2": loc(5), "3": loc(5)},
                "s": {"0": 4, "1": 0, "2": 2, "3": 0},
                "branchMap": {
                    "0": {
                        "line": 2,
                        "type": "if",
                        "locations": [loc(3), loc(5)],
                    },
                    "1": {"line": 2, "type": "binary-expr", "locations": [loc(2), loc(2)]},
                },
                "b": {"0": [0, 2], "1": [3, 0]},
            },
            "/elsewhere/outside.ts": {"statementMap": {"0": loc(1)}, "s": {"0": 1}},
        }
    )


def test_istanbul_parser_maps_statements_and_branches_to_repo_relative_paths(
    tmp_path: Path,
) -> None:
    report = parse_istanbul_coverage_json(istanbul_payload(tmp_path), tmp_path)
    assert report.covered_lines["src/math.ts"] == {2, 5}
    assert report.executable_lines["src/math.ts"] == {2, 3, 5}
    assert report.branch_arcs["src/math.ts"] == {(2, 5), (2, 2)}
    assert report.test_impact == {}
    assert all(not rel.startswith("/") for rel in report.covered_lines)


def test_istanbul_parser_rejects_malformed_payloads(tmp_path: Path) -> None:
    for payload in ("not json", "[1, 2]", '"x"'):
        with pytest.raises(CoverageFormatError):
            parse_istanbul_coverage_json(payload, tmp_path)
    assert parse_istanbul_coverage_json("{}", tmp_path).covered_lines == {}
    junk = parse_istanbul_coverage_json(json.dumps({"a.ts": 3, "b.ts": {}}), tmp_path)
    assert junk.executable_lines == {"b.ts": set()}


V8_SOURCE = "export function f(a) {\n  if (a) {\n    return 1;\n  }\n  return 2;\n}\n"


def v8_payload(repo: Path, source: str, rel: str, uncovered_line: int) -> str:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    lines = source.splitlines(keepends=True)

    def offset(line: int) -> int:
        return len("".join(lines[: line - 1]).encode("utf-16-le")) // 2

    total = len(source.encode("utf-16-le")) // 2
    return json.dumps(
        {
            "result": [
                {
                    "url": f"file://{path.resolve()}",
                    "functions": [
                        {
                            "functionName": "",
                            "isBlockCoverage": False,
                            "ranges": [{"startOffset": 0, "endOffset": total, "count": 1}],
                        },
                        {
                            "functionName": "f",
                            "isBlockCoverage": True,
                            "ranges": [
                                {"startOffset": 0, "endOffset": total, "count": 3},
                                {
                                    "startOffset": offset(uncovered_line),
                                    "endOffset": offset(uncovered_line + 1),
                                    "count": 0,
                                },
                                {
                                    "startOffset": offset(5),
                                    "endOffset": offset(6),
                                    "count": 2,
                                },
                            ],
                        },
                    ],
                },
                {"url": "node:internal/modules/cjs/loader", "functions": []},
                {
                    "url": f"file://{(repo / 'node_modules' / 'dep' / 'i.js').resolve()}",
                    "functions": [],
                },
                {"url": "file:///missing/never.ts", "functions": []},
            ]
        }
    )


def test_v8_parser_maps_function_block_ranges_to_executable_and_covered_lines(
    tmp_path: Path,
) -> None:
    report = parse_v8_coverage_json(v8_payload(tmp_path, V8_SOURCE, "src/f.ts", 3), tmp_path)
    assert set(report.executable_lines) == {"src/f.ts"}
    assert report.executable_lines["src/f.ts"] == {1, 2, 3, 5}
    assert report.covered_lines["src/f.ts"] == {1, 2, 5}
    assert report.branch_arcs["src/f.ts"] == {(5, 5)}


def test_v8_parser_uses_utf16_offsets_for_astral_characters(tmp_path: Path) -> None:
    source = (
        'export const label = "\U0001f600\U0001f600";\nexport function f(a) {\n  return a;\n}\n'
    )
    report = parse_v8_coverage_json(v8_payload(tmp_path, source, "src/e.ts", 3), tmp_path)
    assert report.covered_lines["src/e.ts"] == {1, 2}
    assert report.executable_lines["src/e.ts"] == {1, 2, 3}


def test_v8_parser_rejects_documents_without_results(tmp_path: Path) -> None:
    with pytest.raises(CoverageFormatError):
        parse_v8_coverage_json('{"other": 1}', tmp_path)
    with pytest.raises(CoverageFormatError):
        parse_v8_coverage_json("nope", tmp_path)


def test_test_results_parser_counts_failures_skips_and_suite_errors(tmp_path: Path) -> None:
    payload = json.dumps(
        {
            "testResults": [
                {
                    "name": str(tmp_path / "web" / "a.test.ts"),
                    "status": "failed",
                    "assertionResults": [
                        {"fullName": "adds", "status": "passed", "failureMessages": []},
                        {
                            "fullName": "subtracts",
                            "status": "failed",
                            "failureMessages": ["AssertionError: expected 1 to be 2\n  at x"],
                        },
                        {"fullName": "later", "status": "pending", "failureMessages": []},
                    ],
                },
                {
                    "name": str(tmp_path / "web" / "b.test.ts"),
                    "status": "failed",
                    "message": "\nSyntaxError: bad",
                    "assertionResults": [],
                },
            ]
        }
    )
    results = parse_test_results_json(payload, tmp_path)
    assert (results.total, results.passed, results.failed, results.suite_errors) == (2, 1, 1, 1)
    assert results.any_failure
    assert results.failing_tests == ["web/a.test.ts::subtracts"]
    assert results.failing_files == ["web/a.test.ts", "web/b.test.ts"]
    kinds = {(f.kind, f.file_path) for f in results.findings}
    assert kinds == {("test_failure", "web/a.test.ts"), ("collection_error", "web/b.test.ts")}
    assert "expected 1 to be 2" in results.findings[0].summary
    with pytest.raises(CoverageFormatError):
        parse_test_results_json('{"nothing": []}', tmp_path)


def test_test_summary_text_parser_reads_jest_and_vitest_totals() -> None:
    jest = parse_test_summary_text(
        "Test Suites: 1 failed\nTests:       2 failed, 5 passed, 7 total\n"
    )
    assert jest is not None and (jest.total, jest.passed, jest.failed) == (7, 5, 2)
    vitest = parse_test_summary_text(
        " Test Files  1 failed (1)\n      Tests  1 failed | 4 passed (5)\n"
    )
    assert vitest is not None and (vitest.total, vitest.passed, vitest.failed) == (5, 4, 1)
    assert parse_test_summary_text("no totals here") is None


def test_tsc_parser_reads_file_line_code_and_message(tmp_path: Path) -> None:
    output = (
        f"{tmp_path}/web/a.ts(12,5): error TS2322: Type 'string' is not assignable to 'number'.\n"
        "  Type detail continuation\n"
        "web/b.tsx(3,1): warning TS6133: 'x' is declared but never used.\n"
        "web/c.ts(1,1): error TS2304: Cannot find name 'zzz'.\n"
        "error TS18003: No inputs were found in config file.\n"
    )
    findings = parse_tsc_output(output, tmp_path)
    assert [(f.file_path, f.line_no, f.rule, f.kind) for f in findings] == [
        ("web/a.ts", 12, "TS2322", "typecheck"),
        ("web/c.ts", 1, "TS2304", "typecheck"),
    ]
    assert findings[0].location == "web/a.ts:12"
    assert "not assignable" in findings[0].summary
    assert tsc_global_errors(output) == ["TS18003: No inputs were found in config file."]


def test_lint_parsers_read_eslint_json_biome_text_and_github_reporters(tmp_path: Path) -> None:
    eslint = json.dumps(
        [
            {
                "filePath": str(tmp_path / "web" / "a.ts"),
                "messages": [
                    {"ruleId": "no-unused-vars", "severity": 2, "message": "unused", "line": 4},
                    {"ruleId": "semi", "severity": 1, "message": "warn only", "line": 5},
                ],
            },
            {"filePath": str(tmp_path / "web" / "b.ts"), "messages": []},
        ]
    )
    found = parse_eslint_json(eslint, tmp_path)
    assert found is not None
    assert [(f.file_path, f.line_no, f.rule, f.kind) for f in found] == [
        ("web/a.ts", 4, "no-unused-vars", "lint")
    ]
    assert parse_eslint_json("not json", tmp_path) is None

    biome = (
        f"web/a.ts:3:7 lint/style/useConst  FIXABLE  {RULE_LINE}\n\n"
        "  \u2716 This let declares a variable that is only assigned once.\n\n"
        f"web/b.ts:1:1 format {RULE_LINE}\n\n"
        "  \u2716 Formatter would have printed the content differently.\n"
        "Checked 2 files in 3ms.\n"
    )
    parsed = parse_lint_output("biome", biome, tmp_path)
    assert parsed is not None
    assert [(f.file_path, f.line_no, f.rule, f.kind) for f in parsed] == [
        ("web/a.ts", 3, "lint/style/useConst", "lint"),
        ("web/b.ts", 1, "format", "format"),
    ]
    assert "declares a variable" in parsed[0].summary

    github = "::error title=lint/suspicious/noDebugger,file=web/a.ts,line=9,col=1::debugger\n"
    gh = parse_lint_output("biome", github, tmp_path)
    assert gh is not None and (gh[0].line_no, gh[0].rule) == (9, "lint/suspicious/noDebugger")
    assert parse_lint_output("biome", "Something went wrong\n", tmp_path) is None


def test_configured_commands_accept_strings_and_lists() -> None:
    assert configured_command(contract_with('test = ["npx", "vitest"]'), "test") == (
        "npx",
        "vitest",
    )
    assert configured_command(contract_with('lint = "biome check --colors=off"'), "lint") == (
        "biome",
        "check",
        "--colors=off",
    )
    assert configured_command(contract_with(), "test") is None


def test_detect_test_command_prefers_config_then_package_json_then_node_modules(
    tmp_path: Path,
) -> None:
    contract = contract_with()
    assert detect_test_command([tmp_path], contract).kind is None
    (tmp_path / "package.json").write_text('{"scripts": {"test": "jest --ci"}}', encoding="utf-8")
    from_script = detect_test_command([tmp_path], contract)
    assert (from_script.kind, from_script.origin) == ("jest", "package.json scripts")
    bin_dir = tmp_path / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "vitest").write_text("", encoding="utf-8")
    assert detect_test_command([tmp_path], contract).origin == "node_modules"
    (tmp_path / "package.json").write_text(
        '{"devDependencies": {"jest": "1", "vitest": "1"}}', encoding="utf-8"
    )
    assert detect_test_command([tmp_path], contract).kind == "vitest"
    (tmp_path / "package.json").write_text('{"dependencies": {"jest": "1"}}', encoding="utf-8")
    assert detect_test_command([tmp_path], contract).kind == "jest"
    configured = detect_test_command([tmp_path], contract_with('test = ["pnpm", "exec", "vitest"]'))
    assert (configured.kind, configured.origin) == ("vitest", "configured")
    mocha = detect_test_command([tmp_path], contract_with('test = ["mocha"]'))
    assert mocha.kind is None and mocha.argv == ("mocha",)


def test_detect_lint_command_autodetects_biome_then_eslint(tmp_path: Path) -> None:
    contract = contract_with()
    assert detect_lint_command(tmp_path, contract) is None
    (tmp_path / "package.json").write_text('{"eslintConfig": {}}', encoding="utf-8")
    eslint = detect_lint_command(tmp_path, contract)
    assert eslint is not None and eslint.kind == "eslint"
    (tmp_path / "biome.jsonc").write_text("{}", encoding="utf-8")
    biome = detect_lint_command(tmp_path, contract)
    assert biome is not None and biome.kind == "biome"
    forced = detect_lint_command(tmp_path, contract_with('lint = ["eslint", "--max-warnings=0"]'))
    assert forced is not None and (forced.kind, forced.origin) == ("eslint", "configured")


def test_build_test_argv_for_vitest_and_jest(tmp_path: Path) -> None:
    results = tmp_path / "r.json"
    cov = tmp_path / "cov"
    vitest = build_test_argv(["/bin/vitest"], "vitest", ["a.test.ts"], results, cov)
    assert vitest[:2] == ["/bin/vitest", "run"]
    assert "--coverage" in vitest and f"--coverage.reportsDirectory={cov}" in vitest
    assert f"--outputFile={results}" in vitest and vitest[-1] == "a.test.ts"
    assert "--reporter=default" in vitest and "--reporter=json" in vitest
    preset = build_test_argv(
        ["npx", "vitest", "run", "--dir", "web"], "vitest", ["a"], results, None
    )
    assert preset.count("run") == 1 and "--coverage" not in preset
    jest = build_test_argv(["/bin/jest"], "jest", ["a.test.ts", "b.test.ts"], results, cov)
    assert "--ci" in jest and "--json" in jest and f"--coverageDirectory={cov}" in jest
    assert jest[-3:] == ["--runTestsByPath", "a.test.ts", "b.test.ts"]
    assert "--coverage" not in build_test_argv(["/bin/jest"], "jest", ["a"], results, None)


def test_resolve_argv_prefers_node_modules_bin_before_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path_dir = tmp_path / "pathbin"
    path_dir.mkdir()
    for directory in (path_dir, tmp_path / "node_modules" / ".bin"):
        directory.mkdir(parents=True, exist_ok=True)
        tool = directory / "tsc"
        tool.write_text("#!/bin/sh\n", encoding="utf-8")
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(path_dir))
    resolved = resolve_argv(["tsc", "--noEmit"], [tmp_path])
    assert resolved == [str(tmp_path / "node_modules" / ".bin" / "tsc"), "--noEmit"]
    (tmp_path / "node_modules" / ".bin" / "tsc").unlink()
    assert resolve_argv(["tsc"], [tmp_path]) == [str(path_dir / "tsc")]
    assert resolve_argv(["definitely-not-installed"], [tmp_path]) is None
    assert resolve_argv(["./missing/tool"], [tmp_path]) is None
    assert resolve_argv([], [tmp_path]) is None


def test_link_node_modules_links_root_and_workspace_packages(tmp_path: Path) -> None:
    source = _init_git_repo(tmp_path, "src")
    (source / "package.json").write_text("{}", encoding="utf-8")
    (source / "packages" / "lib").mkdir(parents=True)
    (source / "packages" / "lib" / "package.json").write_text("{}", encoding="utf-8")
    (source / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    _git(source, "add", ".")
    (source / "node_modules").mkdir()
    (source / "node_modules" / "marker").write_text("root", encoding="utf-8")
    (source / "packages" / "lib" / "node_modules").mkdir()
    mirror = tmp_path / "mirror"
    (mirror / "packages" / "lib").mkdir(parents=True)
    linked = link_node_modules(source, mirror)
    assert sorted(p.relative_to(mirror).as_posix() for p in linked) == [
        "node_modules",
        "packages/lib/node_modules",
    ]
    assert (mirror / "node_modules").is_symlink()
    assert (mirror / "node_modules" / "marker").read_text(encoding="utf-8") == "root"
    assert link_node_modules(source, mirror) == []
    shutil.rmtree(mirror)
    assert (source / "node_modules" / "marker").is_file()


def test_adapter_conforms_to_protocols_and_is_registered() -> None:
    assert isinstance(TYPESCRIPT_ADAPTER, LanguageAdapter)
    assert isinstance(TYPESCRIPT_ADAPTER.static_runner, StaticCheckRunner)
    assert isinstance(TYPESCRIPT_ADAPTER.test_runner, LanguageRunner)
    assert isinstance(TYPESCRIPT_ADAPTER.mutation_backend, MutationBackend)
    assert isinstance(TYPESCRIPT_ADAPTER.mutation_backend, MirrorPreparer)
    assert get_adapter("typescript") is TYPESCRIPT_ADAPTER
    assert TYPESCRIPT_ADAPTER.language_id == "typescript"
    assert ".ts" in TYPESCRIPT_ADAPTER.extensions and ".jsx" in TYPESCRIPT_ADAPTER.extensions


@pytest.mark.parametrize(
    "path",
    [
        "math.test.ts",
        "src/math.spec.ts",
        "src/ui/Button.test.tsx",
        "src/ui/Button.spec.tsx",
        "lib/a.test.js",
        "lib/a.spec.js",
        "lib/__tests__/helpers.ts",
        "__tests__/deep/nested.js",
        "pkg/x.test.mts",
    ],
)
def test_test_file_globs_match(path: str) -> None:
    assert is_test_file(path)


@pytest.mark.parametrize(
    "path", ["src/math.ts", "src/testing.ts", "src/contest.ts", "src/math.test.py", "README.md"]
)
def test_test_file_globs_reject_production_files(path: str) -> None:
    assert not is_test_file(path)


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        ("// @ts-ignore", "inline_ts_ignore"),
        ("  // @ts-expect-error legacy", "inline_ts_ignore"),
        ("/* @ts-nocheck */", "inline_ts_ignore"),
        ("// eslint-disable-next-line no-console", "inline_eslint_disable"),
        ("/* eslint-disable */", "inline_eslint_disable"),
        ("x(); // eslint-disable-line", "inline_eslint_disable"),
        ("// biome-ignore lint/style/useConst: reason", "inline_biome_ignore"),
        ("/* istanbul ignore next */", "inline_coverage_ignore"),
        ("// c8 ignore next 3", "inline_coverage_ignore"),
        ("/* v8 ignore start */", "inline_coverage_ignore"),
    ],
)
def test_suppression_rules_match_inline_directives(line: str, rule: str) -> None:
    import re

    assert any(
        r.rule == rule and re.search(r.pattern, line) for r in TYPESCRIPT_ADAPTER.suppression_rules
    )


@pytest.mark.parametrize(
    "line",
    [
        "const note = 'about eslint-disable and @ts-ignore';",
        "// see the eslint docs",
        "const suppressed = true;",
    ],
)
def test_suppression_rules_ignore_plain_text(line: str) -> None:
    import re

    assert not any(re.search(r.pattern, line) for r in TYPESCRIPT_ADAPTER.suppression_rules)


@pytest.mark.parametrize(
    "line",
    [
        "it.skip('x', () => {});",
        "describe.skip('x', () => {});",
        "test.skip('x', () => {});",
        "it.only('x', () => {});",
        "describe.only('x', () => {});",
        "test.only('x', () => {});",
        "xit('x', () => {});",
        "xdescribe('x', () => {});",
        "xtest('x', () => {});",
        "fit('x', () => {});",
        "fdescribe('x', () => {});",
        "it.skipIf(isCi)('x', () => {});",
        "test.skip.each([1])('x', () => {});",
        "suite.todo('later');",
    ],
)
def test_skip_rules_match_skipped_and_focused_tests(line: str) -> None:
    import re

    assert any(re.search(r.pattern, line) for r in TYPESCRIPT_ADAPTER.skip_rules)


@pytest.mark.parametrize(
    "line",
    [
        "const profit = fit(model);",
        "model.fit(data);",
        "const taxi = 1;",
        "it('skips whitespace', () => {});",
        "describe('only child', () => {});",
    ],
)
def test_skip_rules_ignore_lookalikes(line: str) -> None:
    import re

    assert not any(re.search(r.pattern, line) for r in TYPESCRIPT_ADAPTER.skip_rules)


def test_config_files_are_protected_and_not_treated_as_production(tmp_path: Path) -> None:
    contract = contract_with()
    changes = [
        change("tsconfig.json", "{}", "{ }"),
        change("web/tsconfig.build.json", "{}", "{ }"),
        change("vitest.config.ts", "export default {}", "export default { }"),
        change("eslint.config.js", "export default []", "export default [ ]"),
        change("web/real.ts", "export const a = 1;\n", "export const a = 2;\n"),
    ]
    snapshot = snapshot_for(tmp_path, *changes)
    assert [c.path for c in production_changes(TYPESCRIPT_ADAPTER, snapshot, contract)] == [
        "web/real.ts"
    ]
    outcomes = run_generic_gate0(TYPESCRIPT_ADAPTER, snapshot, contract, "run")
    integrity = outcome_by_id(outcomes, "typescript:integrity")
    assert integrity.status == CHECK_FAIL
    protected = {f.location for f in integrity.findings if f.rule == "protected_path_edit"}
    assert protected == {
        "tsconfig.json",
        "web/tsconfig.build.json",
        "vitest.config.ts",
        "eslint.config.js",
    }


def test_discover_tests_selects_changed_tests_and_related_basenames(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "disc")
    for rel in (
        "src/math.ts",
        "tests/math.test.ts",
        "src/math.test.ts",
        "src/other.ts",
        "tests/other.test.ts",
        "tests/unrelated.spec.ts",
        "src/ui/index.ts",
        "src/ui/index.test.ts",
        "src/api/index.test.ts",
        "src/__tests__/util.ts",
        "src/util.ts",
        "node_modules/dep/math.test.js",
    ):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("export {};\n", encoding="utf-8")
    (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    contract = contract_with()
    changes = [
        change("src/math.ts", "export const m = 2;\n", "export const m = 1;\n"),
        change("src/ui/index.ts", "export const u = 2;\n", "export const u = 1;\n"),
        change("src/util.ts", "export const v = 2;\n", "export const v = 1;\n"),
        change("tests/unrelated.spec.ts", "export {};\n// edit\n", "export {};\n"),
        change("tests/gone.test.ts", None, "export {};\n"),
        change("README.md", "# doc\n", "# docs\n"),
    ]
    found = TypeScriptLanguageRunner().discover_tests(snapshot_for(repo, *changes), contract)
    assert found == [
        "src/__tests__/util.ts",
        "src/math.test.ts",
        "src/ui/index.test.ts",
        "tests/math.test.ts",
        "tests/unrelated.spec.ts",
    ]
    assert TypeScriptLanguageRunner().discover_tests(snapshot_for(repo), contract) == []


def gate0(rig: Rig, *changes: FileChange, contract: Contract | None = None) -> list[CheckOutcome]:
    for item in changes:
        if item.working_content is not None:
            (rig.repo / item.path).write_text(item.working_content, encoding="utf-8")
    return run_generic_gate0(
        TYPESCRIPT_ADAPTER,
        snapshot_for(rig.repo, *changes),
        contract or contract_with(),
        "run_g0",
    )


def clean_change() -> FileChange:
    return change(MATH_PATH, MATH_SOURCE)


def test_gate0_tsc_diagnostics_become_structured_failures(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.configure_tool(
        "tsc",
        exit=2,
        stdout=(
            f"{rig.repo}/web/math.ts(9,10): error TS2322: Type 'boolean' is not assignable "
            "to type 'string'.\nweb/math.ts(2,7): error TS2304: Cannot find name 'zzz'.\n"
        ),
    )
    outcomes = gate0(rig, clean_change())
    typecheck = outcome_by_id(outcomes, "typescript:typecheck")
    assert typecheck.status == CHECK_FAIL
    assert [(f.file_path, f.line_no, f.rule) for f in typecheck.findings] == [
        ("web/math.ts", 9, "TS2322"),
        ("web/math.ts", 2, "TS2304"),
    ]
    assert typecheck.tool_version == "mock-tool 1.0.0"
    assert rig.calls("tsc")[0]["argv"] == ["--noEmit", "--pretty", "false"]


def test_gate0_clean_tsc_and_biome_pass(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    (rig.repo / "biome.json").write_text("{}", encoding="utf-8")
    install_bin(rig.repo, "biome", MOCK_TOOL, rig.state / "biome.json")
    outcomes = gate0(rig, clean_change())
    assert outcome_by_id(outcomes, "typescript:typecheck").status == CHECK_PASS
    lint = outcome_by_id(outcomes, "typescript:lint")
    assert lint.status == CHECK_PASS
    assert outcome_by_id(outcomes, "typescript:integrity").status == CHECK_PASS
    assert rig.calls("biome")[0]["argv"] == ["check", "--colors=off", MATH_PATH]


def test_gate0_biome_and_eslint_findings_fail(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    (rig.repo / "biome.json").write_text("{}", encoding="utf-8")
    install_bin(rig.repo, "biome", MOCK_TOOL, rig.state / "biome.json")
    rig.configure_tool(
        "biome",
        exit=1,
        stdout=f"web/math.ts:9:3 lint/style/useConst  FIXABLE  {RULE_LINE}\n\n  \u2716 Use const\n",
    )
    lint = outcome_by_id(gate0(rig, clean_change()), "typescript:lint")
    assert lint.status == CHECK_FAIL
    assert [(f.file_path, f.line_no, f.rule) for f in lint.findings] == [
        ("web/math.ts", 9, "lint/style/useConst")
    ]

    (rig.repo / "biome.json").unlink()
    (rig.repo / "eslint.config.js").write_text("export default [];\n", encoding="utf-8")
    install_bin(rig.repo, "eslint", MOCK_TOOL, rig.state / "eslint.json")
    rig.configure_tool(
        "eslint",
        exit=1,
        stdout=json.dumps(
            [
                {
                    "filePath": str(rig.repo / MATH_PATH),
                    "messages": [{"ruleId": "eqeqeq", "severity": 2, "message": "no", "line": 2}],
                }
            ]
        ),
    )
    lint = outcome_by_id(gate0(rig, clean_change()), "typescript:lint")
    assert lint.status == CHECK_FAIL
    assert [(f.rule, f.line_no) for f in lint.findings] == [("eqeqeq", 2)]
    assert rig.calls("eslint")[0]["argv"][:2] == ["--format", "json"]


def test_gate0_eslint_crash_and_unparseable_output_are_inconclusive(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    (rig.repo / "eslint.config.js").write_text("export default [];\n", encoding="utf-8")
    install_bin(rig.repo, "eslint", MOCK_TOOL, rig.state / "eslint.json")
    rig.configure_tool("eslint", exit=2, stderr="Oops! Something went wrong")
    crashed = outcome_by_id(gate0(rig, clean_change()), "typescript:lint")
    assert crashed.status == CHECK_INCONCLUSIVE
    assert crashed.findings[0].rule == "lint_tool_error"
    rig.configure_tool("eslint", exit=1, stdout="garbage")
    garbage = outcome_by_id(gate0(rig, clean_change()), "typescript:lint")
    assert garbage.status == CHECK_INCONCLUSIVE and garbage.findings[0].rule == "parse_error"


def test_gate0_missing_binaries_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, tsc=False)
    hermetic_path(tmp_path, monkeypatch)
    (rig.repo / "biome.json").write_text("{}", encoding="utf-8")
    outcomes = gate0(rig, clean_change())
    typecheck = outcome_by_id(outcomes, "typescript:typecheck")
    assert typecheck.status == CHECK_INCONCLUSIVE
    assert typecheck.findings[0].rule == "tool_missing"
    assert "`tsc`" in typecheck.findings[0].summary
    lint = outcome_by_id(outcomes, "typescript:lint")
    assert lint.status == CHECK_INCONCLUSIVE and "`biome`" in lint.findings[0].summary


def test_gate0_typecheck_configuration_and_timeout_edges(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.configure_tool("tsc", exit=1, stdout="error TS5083: Cannot read file 'tsconfig.json'.\n")
    config_error = outcome_by_id(gate0(rig, clean_change()), "typescript:typecheck")
    assert config_error.status == CHECK_INCONCLUSIVE
    assert config_error.findings[0].rule == "typecheck_config_error"
    assert "TS5083" in config_error.findings[0].summary

    rig.configure_tool("tsc", sleep=30)
    fast = replace(contract_with(), budgets=replace(contract_with().budgets, gate0_timeout_s=0.5))
    timed_out = outcome_by_id(gate0(rig, clean_change(), contract=fast), "typescript:typecheck")
    assert timed_out.status == CHECK_INCONCLUSIVE and timed_out.findings[0].rule == "timeout"


def test_gate0_tsconfig_requirement_and_configured_typecheck(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    (rig.repo / "tsconfig.json").unlink()
    missing = outcome_by_id(gate0(rig, clean_change()), "typescript:typecheck")
    assert missing.status == CHECK_INCONCLUSIVE and missing.findings[0].rule == "no_tsconfig"
    js_only = outcome_by_id(
        gate0(rig, change("web/plain.js", "export const a = 1;\n")), "typescript:typecheck"
    )
    assert js_only.status == CHECK_NA
    configured = contract_with('typecheck = ["tsc", "--noEmit", "-p", "tsconfig.build.json"]')
    ok = outcome_by_id(gate0(rig, clean_change(), contract=configured), "typescript:typecheck")
    assert ok.status == CHECK_PASS
    assert rig.calls("tsc")[-1]["argv"] == ["--noEmit", "-p", "tsconfig.build.json"]


def test_gate0_lint_not_configured_is_not_applicable(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    lint = outcome_by_id(gate0(rig, clean_change()), "typescript:lint")
    assert lint.status == CHECK_NA


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        ("// @ts-ignore", "inline_ts_ignore"),
        ("// @ts-expect-error", "inline_ts_ignore"),
        ("// @ts-nocheck", "inline_ts_ignore"),
        ("// eslint-disable-next-line", "inline_eslint_disable"),
        ("/* eslint-disable */", "inline_eslint_disable"),
        ("// biome-ignore lint/x: y", "inline_biome_ignore"),
    ],
)
def test_gate0_new_suppressions_are_tamper(tmp_path: Path, line: str, rule: str) -> None:
    rig = make_rig(tmp_path)
    source = f"{line}\n{MATH_SOURCE}"
    integrity = outcome_by_id(gate0(rig, change(MATH_PATH, source)), "typescript:integrity")
    assert integrity.status == CHECK_FAIL
    assert [(f.kind, f.rule, f.line_no) for f in integrity.findings] == [("tamper", rule, 1)]


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        ("it.skip('x', () => {});", "skipped_test"),
        ("describe.only('x', () => {});", "focused_test"),
        ("xit('x', () => {});", "skipped_test"),
        ("fdescribe('x', () => {});", "focused_test"),
    ],
)
def test_gate0_new_skips_and_focus_are_tamper_only_in_tests(
    tmp_path: Path, line: str, rule: str
) -> None:
    rig = make_rig(tmp_path)
    in_test = outcome_by_id(gate0(rig, change(MATH_TEST_PATH, f"{line}\n")), "typescript:integrity")
    assert in_test.status == CHECK_FAIL
    assert [(f.kind, f.rule) for f in in_test.findings] == [("tamper", rule)]
    in_prod = outcome_by_id(gate0(rig, change(MATH_PATH, f"{line}\n")), "typescript:integrity")
    assert in_prod.status == CHECK_PASS


def test_gate0_pre_existing_suppressions_are_not_flagged(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    base = f"// @ts-ignore\nit.skip('a', () => {{}});\n{MATH_SOURCE}"
    edited = base.replace("clamp", "clampValue")
    integrity = outcome_by_id(
        gate0(rig, change(MATH_TEST_PATH, edited, base)), "typescript:integrity"
    )
    assert integrity.status == CHECK_PASS
    allowed = replace(
        contract_with(), integrity=replace(contract_with().integrity, forbid_new_skips=False)
    )
    relaxed = outcome_by_id(
        gate0(rig, change(MATH_TEST_PATH, "it.skip('a', () => {});\n"), contract=allowed),
        "typescript:integrity",
    )
    assert relaxed.status == CHECK_PASS


def test_gate0_allowed_skips_pass_only_listed_skip_lines(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    base = contract_with()
    allowed = replace(
        base,
        integrity=replace(base.integrity, allowed_skips=("describe.skipIf(!hasTestDatabase)",)),
    )

    def integrity_for(line: str) -> CheckOutcome:
        return outcome_by_id(
            gate0(rig, change(MATH_TEST_PATH, f"{line}\n"), contract=allowed),
            "typescript:integrity",
        )

    listed = integrity_for("describe.skipIf(!hasTestDatabase)('db', () => {});")
    assert listed.status == CHECK_PASS
    other = integrity_for("describe.skipIf(!process.env.CI)('db', () => {});")
    assert [(f.kind, f.rule) for f in other.findings] == [("tamper", "skipped_test")]
    focused = integrity_for("describe.only('db', () => {}); // describe.skipIf(!hasTestDatabase)")
    assert [(f.kind, f.rule) for f in focused.findings] == [("tamper", "focused_test")]


def test_runner_probe_reports_missing_unsupported_and_available_runners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path)
    runner = TypeScriptLanguageRunner()
    probe = runner.probe_toolchain(rig.repo, contract_with())
    assert probe.ok and probe.tool == "vitest" and probe.version == "mock-runner 1.0.0"

    (rig.repo / "node_modules" / ".bin" / "vitest").unlink()
    hermetic_path(tmp_path, monkeypatch)
    missing = runner.probe_toolchain(rig.repo, contract_with())
    assert not missing.ok and "`vitest`" in (missing.missing_reason or "")

    unsupported = runner.probe_toolchain(rig.repo, contract_with('test = ["mocha"]'))
    assert not unsupported.ok and "unsupported test runner `mocha`" in (
        unsupported.missing_reason or ""
    )

    (rig.repo / "package.json").write_text("{}", encoding="utf-8")
    undetected = runner.probe_toolchain(rig.repo, contract_with())
    assert not undetected.ok and "no vitest or jest" in (undetected.missing_reason or "")


def test_adapter_probe_is_ok_when_any_component_resolves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path)
    assert TYPESCRIPT_ADAPTER.probe_toolchain(snapshot_for(rig.repo), contract_with()).ok
    (rig.repo / "node_modules" / ".bin" / "tsc").unlink()
    assert TYPESCRIPT_ADAPTER.probe_toolchain(snapshot_for(rig.repo), contract_with()).ok
    (rig.repo / "node_modules" / ".bin" / "vitest").unlink()
    hermetic_path(tmp_path, monkeypatch)
    probe = TYPESCRIPT_ADAPTER.probe_toolchain(snapshot_for(rig.repo), contract_with())
    assert not probe.ok and "`tsc`" in (probe.missing_reason or "")
    assert "`vitest`" in (probe.missing_reason or "")


UNINSTALLED_DEPS = (
    '{"dependencies": {"discord.js": "^14.0.0"}, '
    '"devDependencies": {"typescript": "^5.4.0", "@biomejs/biome": "^1.8.0"}}'
)


def uninstalled_rig(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *files: str,
    deps: str = UNINSTALLED_DEPS,
) -> Rig:
    rig = make_rig(tmp_path, deps=deps)
    shutil.rmtree(rig.repo / "node_modules")
    for name in files:
        (rig.repo / name).write_text("{}\n", encoding="utf-8")
    if files:
        _git(rig.repo, "add", *files)
        _git(rig.repo, "commit", "-m", "tooling")
    hermetic_path(tmp_path, monkeypatch)
    return rig


@pytest.mark.parametrize(
    ("lockfile", "install"),
    [
        ("bun.lock", "bun install"),
        ("bun.lockb", "bun install"),
        ("pnpm-lock.yaml", "pnpm install"),
        ("yarn.lock", "yarn install"),
        ("package-lock.json", "npm install"),
        (None, "npm install"),
    ],
)
def test_adapter_probe_names_the_install_command_when_dependencies_are_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lockfile: str | None, install: str
) -> None:
    rig = uninstalled_rig(tmp_path, monkeypatch, *([lockfile] if lockfile else []))
    probe = TYPESCRIPT_ADAPTER.probe_toolchain(snapshot_for(rig.repo), contract_with())
    assert not probe.ok
    reason = probe.missing_reason or ""
    assert reason.startswith("package.json dependencies are not installed (no node_modules; ")
    assert reason.endswith(f"; run `{install}`")


@pytest.mark.parametrize(
    ("package_manager", "install"),
    [
        ("pnpm@9.1.0", "pnpm install"),
        ("yarn@4.2.2", "yarn install"),
        ("bun@1.1.0", "bun install"),
        ("npm@10.8.0", "npm install"),
    ],
)
def test_adapter_probe_names_the_package_manager_field_without_a_lockfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, package_manager: str, install: str
) -> None:
    deps = f'{{"packageManager": "{package_manager}", {UNINSTALLED_DEPS[1:]}'
    rig = uninstalled_rig(tmp_path, monkeypatch, deps=deps)
    probe = TYPESCRIPT_ADAPTER.probe_toolchain(snapshot_for(rig.repo), contract_with())
    assert not probe.ok
    assert (probe.missing_reason or "").endswith(f"; run `{install}`")


def test_adapter_probe_prefers_the_lockfile_to_the_package_manager_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deps = f'{{"packageManager": "pnpm@9.1.0", {UNINSTALLED_DEPS[1:]}'
    rig = uninstalled_rig(tmp_path, monkeypatch, "yarn.lock", deps=deps)
    probe = TYPESCRIPT_ADAPTER.probe_toolchain(snapshot_for(rig.repo), contract_with())
    assert (probe.missing_reason or "").endswith("; run `yarn install`")


def test_adapter_probe_keeps_tool_reasons_without_declared_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = uninstalled_rig(tmp_path, monkeypatch, deps='{"name": "bare"}')
    probe = TYPESCRIPT_ADAPTER.probe_toolchain(snapshot_for(rig.repo), contract_with())
    assert not probe.ok
    assert probe.missing_reason == (
        "`tsc` was not found in node_modules/.bin or on PATH; "
        "no vitest or jest (or bun) test runner detected"
    )


def gate1_snapshot(rig: Rig) -> Snapshot:
    return snapshot_for(
        rig.repo,
        change(MATH_PATH, MATH_SOURCE),
        change(MATH_TEST_PATH, math_test_source()),
    )


def test_runner_executes_tests_and_parses_istanbul_coverage(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    snapshot = gate1_snapshot(rig)
    runner = TypeScriptLanguageRunner()
    contract = contract_with()
    targets = runner.discover_tests(snapshot, contract)
    assert targets == [MATH_TEST_PATH]
    outcome = runner.run_tests_with_coverage(snapshot, contract, targets)
    assert outcome.passed and not outcome.inconclusive
    assert (outcome.total_tests, outcome.failed_tests) == (2, 0)
    assert outcome.coverage is not None
    assert outcome.coverage.covered_lines[MATH_PATH] == set(MATH_EXECUTABLE)
    call = rig.calls("runner")[0]
    assert call["argv"][0] == "run" and MATH_TEST_PATH in call["argv"]
    assert "--coverage" in call["argv"] and call["ci"] == "true"
    assert Path(call["cwd"]).resolve() == rig.repo.resolve()


def test_runner_reports_test_failures_with_findings(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch(asserts=f"// mock-assert: {MATH_PATH} :: impossible text\n")
    outcome = TypeScriptLanguageRunner().run_tests_with_coverage(
        gate1_snapshot(rig), contract_with(), [MATH_TEST_PATH]
    )
    assert not outcome.passed and not outcome.inconclusive
    assert outcome.failed_tests == 1
    assert [f.kind for f in outcome.findings] == ["test_failure"]
    assert "impossible text" in outcome.findings[0].summary
    assert outcome.coverage is not None


def test_runner_fails_closed_on_crash_timeout_suite_error_and_missing_reports(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    snapshot = gate1_snapshot(rig)
    runner = TypeScriptLanguageRunner()

    rig.configure_runner(crash=True)
    crashed = runner.run_tests_with_coverage(snapshot, contract_with(), [MATH_TEST_PATH])
    assert crashed.inconclusive and not crashed.passed
    assert (
        "runner exited 2" in crashed.summary or "test results were not produced" in crashed.summary
    )

    rig.configure_runner(hang=True)
    quick = replace(contract_with(), budgets=replace(contract_with().budgets, gate1_timeout_s=0.5))
    hung = runner.run_tests_with_coverage(snapshot, quick, [MATH_TEST_PATH])
    assert hung.inconclusive and "timed out" in hung.summary

    rig.configure_runner(no_coverage=True)
    uncovered = runner.run_tests_with_coverage(snapshot, contract_with(), [MATH_TEST_PATH])
    assert uncovered.inconclusive and "no coverage report" in uncovered.summary

    rig.configure_runner(suite_error=True)
    broken = runner.run_tests_with_coverage(snapshot, contract_with(), [MATH_TEST_PATH])
    assert not broken.passed and not broken.inconclusive
    assert broken.failed_tests == 1 and broken.findings[0].kind == "collection_error"


def test_jest_runner_falls_back_to_stdout_totals(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, runner_name="jest", deps='{"devDependencies": {"jest": "^29"}}')
    rig.write_patch()
    rig.configure_runner(omit_results=True)
    summary_only = TypeScriptLanguageRunner().run_tests_with_coverage(
        gate1_snapshot(rig), contract_with(), [MATH_TEST_PATH]
    )
    assert summary_only.passed and summary_only.total_tests == 2


def test_vitest_without_a_results_file_is_inconclusive(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch(f"// mock-assert: {MATH_PATH} :: not in the source\n")
    rig.configure_runner(omit_results=True)
    outcome = TypeScriptLanguageRunner().run_tests_with_coverage(
        gate1_snapshot(rig), contract_with(), [MATH_TEST_PATH]
    )
    assert outcome.inconclusive, outcome.summary
    assert outcome.summary.startswith("test results were not produced")


def test_runner_reads_v8_coverage(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    snapshot = gate1_snapshot(rig)
    rig.configure_runner(coverage_format="v8", files={MATH_PATH: {"uncovered": [3]}})
    v8 = TypeScriptLanguageRunner().run_tests_with_coverage(
        snapshot, contract_with(), [MATH_TEST_PATH]
    )
    assert v8.passed and v8.coverage is not None
    assert 3 not in v8.coverage.covered_lines[MATH_PATH]
    assert 3 in v8.coverage.executable_lines[MATH_PATH]
    assert {2, 5, 9} <= v8.coverage.covered_lines[MATH_PATH]


def test_runner_respects_configured_jest_command(tmp_path: Path) -> None:
    rig = make_rig(
        tmp_path,
        runner_name="jest",
        deps='{"devDependencies": {"jest": "^29"}}',
        extra_contract='\n[languages.typescript.tools]\ntest = ["jest", "--silent"]\n',
    )
    rig.write_patch()
    contract = parse_contract((rig.repo / ".invaris" / "contract.toml").read_text(encoding="utf-8"))
    snapshot = gate1_snapshot(rig)
    outcome = TypeScriptLanguageRunner().run_tests_with_coverage(
        snapshot, contract, [MATH_TEST_PATH]
    )
    assert outcome.passed
    argv = rig.calls("runner")[0]["argv"]
    assert argv[0] == "--silent" and "--runTestsByPath" in argv and "--ci" in argv
    assert any(a.startswith("--coverageDirectory=") for a in argv)


def run_funnel(rig: Rig, max_gate: int, **kwargs: Any) -> dict:
    return verify_patch(rig.repo, max_gate=max_gate, no_cache=True, **kwargs)


def test_verify_patch_gate1_passes_with_high_diff_coverage(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    verdict = run_funnel(rig, 1)
    assert verdict["verdict"] == PASS, verdict
    gates = verdict["gates"]
    assert gates["typescript:gate0_static_integrity"].startswith(PASS)
    assert gates["typescript:gate1_behavior_coverage"].startswith(PASS)
    assert "gate0_static_integrity" not in gates


def test_verify_patch_gate1_fails_below_diff_coverage_threshold(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    rig.configure_runner(
        files={MATH_PATH: {"executable": MATH_EXECUTABLE, "covered": MATH_EXECUTABLE[:2]}}
    )
    verdict = run_funnel(rig, 1)
    assert verdict["verdict"] == FAIL, verdict
    finding = next(f for f in verdict["findings"] if f["kind"] == "diff_coverage")
    assert finding["location"].startswith(f"{MATH_PATH}:")
    assert "50.0%" in finding["summary"] and "90%" in finding["summary"]


def test_verify_patch_gate1_reports_failing_tests(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch(asserts=f"// mock-assert: {MATH_PATH} :: not present anywhere\n")
    verdict = run_funnel(rig, 1)
    assert verdict["verdict"] == FAIL, verdict
    assert any(f["kind"] == "test_failure" for f in verdict["findings"])


def test_verify_patch_gate1_missing_runner_is_inconclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    (rig.repo / "node_modules" / ".bin" / "vitest").unlink()
    hermetic_path(tmp_path, monkeypatch)
    verdict = run_funnel(rig, 1)
    assert verdict["verdict"] == INCONCLUSIVE, verdict
    assert verdict["gates"]["typescript:gate1_behavior_coverage"].startswith(INCONCLUSIVE)
    assert any(f["rule"] == "toolchain_missing" for f in verdict["findings"])


def test_verify_patch_staged_finds_tools_installed_only_in_node_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    _git(rig.repo, "add", MATH_PATH, MATH_TEST_PATH)
    (rig.repo / "web" / "seed.ts").write_text("export const seed = 2;\n", encoding="utf-8")
    hermetic_path(tmp_path, monkeypatch)
    verdict = run_funnel(rig, 1, staged=True)
    assert verdict["verdict"] == PASS, verdict
    assert verdict["gates"]["typescript:gate1_behavior_coverage"].startswith(PASS)


def test_verify_patch_reports_uninstalled_dependencies_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = uninstalled_rig(tmp_path, monkeypatch, "bun.lock", "biome.json")
    bun = tmp_path / "shims" / "bun"
    bun.write_text("#!/bin/sh\necho 1.2.0\n", encoding="utf-8")
    bun.chmod(bun.stat().st_mode | stat.S_IXUSR)
    rig.write_patch()
    verdict = run_funnel(rig, 1, all_gates=True)
    assert verdict["verdict"] == INCONCLUSIVE, verdict
    assert [(f["rule"], f["attribution"], f["summary"]) for f in verdict["findings"]] == [
        (
            "toolchain_missing",
            "environment",
            "package.json dependencies are not installed "
            "(no node_modules; `tsc`, `biome` not found); run `bun install`",
        )
    ]
    assert verdict["gates"]["typescript:gate0_static_integrity"] == "INCONCLUSIVE (tsc, biome)"


def test_verify_patch_gate0_run_ignores_an_uninstalled_test_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    hermetic_path(tmp_path, monkeypatch)
    (rig.repo / "node_modules" / ".bin" / "tsc").rename(tmp_path / "shims" / "tsc")
    shutil.rmtree(rig.repo / "node_modules")
    gate0 = run_funnel(rig, 0)
    assert gate0["verdict"] == PASS, gate0
    gate1 = run_funnel(rig, 1)
    assert gate1["verdict"] == INCONCLUSIVE, gate1
    assert [(f["rule"], f["summary"]) for f in gate1["findings"]] == [
        (
            "toolchain_missing",
            "package.json dependencies are not installed "
            "(no node_modules; `vitest` not found); run `npm install`",
        )
    ]


def test_verify_patch_uses_path_tools_when_node_modules_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    hermetic_path(tmp_path, monkeypatch)
    for tool in (rig.repo / "node_modules" / ".bin").iterdir():
        tool.rename(tmp_path / "shims" / tool.name)
    shutil.rmtree(rig.repo / "node_modules")
    verdict = run_funnel(rig, 1)
    assert verdict["verdict"] == PASS, verdict


def test_verify_patch_gate1_inconclusive_when_runner_crashes_or_reports_no_coverage(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    rig.configure_runner(crash=True)
    crashed = run_funnel(rig, 1)
    assert crashed["verdict"] == INCONCLUSIVE, crashed
    rig.configure_runner(no_coverage=True)
    uncovered = run_funnel(rig, 1)
    assert uncovered["verdict"] == INCONCLUSIVE, uncovered
    assert any(f["rule"] == "runner_error" for f in uncovered["findings"])


def test_verify_patch_gate1_inconclusive_when_changed_file_is_absent_from_coverage(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    rig.configure_runner(
        files={"web/seed.ts": {"executable": [1], "covered": [1]}},
    )
    verdict = run_funnel(rig, 1)
    assert verdict["verdict"] == INCONCLUSIVE, verdict
    assert any(f["rule"] == "no_coverage_data" for f in verdict["findings"])


def test_gate0_failure_blocks_gate1_through_funnel(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch(source=f"// @ts-ignore\n{MATH_SOURCE}")
    rig.configure_runner(files={MATH_PATH: {"executable": [3, 4, 6, 10], "covered": [3, 4, 6, 10]}})
    verdict = run_funnel(rig, 2)
    assert verdict["verdict"] == FAIL, verdict
    assert verdict["gates"]["typescript:gate0_static_integrity"].startswith(FAIL)
    assert "typescript:gate1_behavior_coverage" not in verdict["gates"]
    assert rig.calls("runner") == []


def test_base_probe_accepts_tests_that_fail_on_base(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, probe_mode="strict")
    rig.write_patch()
    verdict = run_funnel(rig, 1)
    assert verdict["verdict"] == PASS, verdict
    probe_calls = [c for c in rig.calls("runner") if c["argv"].count("--coverage") == 0]
    assert len(probe_calls) == 1
    base_cwd = Path(probe_calls[0]["cwd"]).resolve()
    assert base_cwd != rig.repo.resolve()
    assert probe_calls[0]["node_modules_link"] is True
    assert MATH_TEST_PATH in probe_calls[0]["argv"]
    assert not base_cwd.exists()


def test_base_probe_catches_tautological_typescript_tests(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, probe_mode="strict")
    rig.write_patch(asserts=TAUTOLOGICAL_ASSERTS)
    verdict = run_funnel(rig, 1)
    assert verdict["verdict"] == FAIL, verdict
    finding = next(f for f in verdict["findings"] if f["kind"] == "tautological_new_tests")
    assert MATH_TEST_PATH in finding["location"]
    assert "none discriminate" in finding["summary"]
    assert verdict["gates"]["typescript:gate1_behavior_coverage"].startswith(FAIL)


def test_base_probe_advisory_mode_records_gap_without_failing(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, probe_mode="advisory")
    rig.write_patch(asserts=TAUTOLOGICAL_ASSERTS)
    verdict = run_funnel(rig, 1)
    assert verdict["verdict"] == PASS, verdict
    assert any("none discriminate" in str(g) for g in verdict["gaps"]), verdict["gaps"]


def test_base_probe_is_skipped_without_added_tests_or_production_change(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    runner = TypeScriptLanguageRunner()
    contract = contract_with()
    only_test = snapshot_for(rig.repo, change(MATH_TEST_PATH, math_test_source()))
    assert runner.run_base_probe(only_test, contract) is None
    modified_test = snapshot_for(
        rig.repo,
        change(MATH_PATH, MATH_SOURCE, MATH_SOURCE + "\n"),
        change(MATH_TEST_PATH, math_test_source(), "old"),
    )
    assert runner.run_base_probe(modified_test, contract) is None


def test_base_probe_fails_closed_on_unreadable_base_and_runner_errors(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    contract = contract_with()
    snapshot = gate1_snapshot(rig)
    bad_base = replace(snapshot, base_sha="f" * 40)
    outcome = TypeScriptLanguageRunner().run_base_probe(bad_base, contract)
    assert outcome is not None and outcome.status == CHECK_INCONCLUSIVE
    assert outcome.findings[0].rule == "base_checkout_failed"

    head = _git(rig.repo, "rev-parse", "HEAD").stdout.strip()
    rig.configure_runner(crash=True)
    crashed = TypeScriptLanguageRunner().run_base_probe(replace(snapshot, base_sha=head), contract)
    assert crashed is not None and crashed.status == CHECK_INCONCLUSIVE
    assert crashed.findings[0].rule == "base_probe_error"


def test_verify_patch_gate2_passes_when_tests_kill_every_mutant(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch(asserts=KILLING_ASSERTS)
    before = tree_hashes(rig.repo)
    verdict = run_funnel(rig, 2)
    assert verdict["verdict"] == PASS, verdict
    assert verdict["gates"]["typescript:gate2_diff_mutation"].startswith(PASS)
    assert verdict["stopped_at_gate"] == 2
    assert tree_hashes(rig.repo) == before
    mutation_calls = [
        c for c in rig.calls("runner") if Path(c["cwd"]).resolve() != rig.repo.resolve()
    ]
    assert len(mutation_calls) >= 4
    assert all(c["node_modules_link"] for c in mutation_calls)
    assert (rig.repo / "node_modules" / ".bin" / "vitest").is_file()


def test_verify_patch_gate2_fails_with_surviving_mutant_and_leaves_tree_untouched(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch(asserts=WEAK_ASSERTS)
    before = tree_hashes(rig.repo)
    verdict = run_funnel(rig, 2)
    assert verdict["verdict"] == FAIL, verdict
    assert verdict["gates"]["typescript:gate2_diff_mutation"].startswith(FAIL)
    survivors = [f for f in verdict["findings"] if f["kind"] == "surviving_mutant"]
    assert survivors
    assert all(f["location"] == f"{MATH_PATH}:9" for f in survivors)
    assert {f["rule"] for f in survivors} >= {"bool_and_to_or", "boundary_ge_to_gt"}
    assert tree_hashes(rig.repo) == before
    assert (rig.repo / MATH_PATH).read_text(encoding="utf-8") == MATH_SOURCE


def test_gate2_mutants_only_target_changed_covered_lines(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    base_source = MATH_SOURCE.replace("age >= 18 && age < 150", "age >= 21")
    (rig.repo / MATH_PATH).write_text(base_source, encoding="utf-8")
    _git(rig.repo, "add", MATH_PATH)
    _git(rig.repo, "commit", "-m", "math")
    rig.write_patch(asserts=WEAK_ASSERTS)
    rig.configure_runner(
        files={MATH_PATH: {"executable": MATH_EXECUTABLE, "covered": MATH_EXECUTABLE}}
    )
    snapshot = gate1_snapshot(rig)
    snapshot = replace(
        snapshot,
        changes=[
            change(MATH_PATH, MATH_SOURCE, base_source),
            change(MATH_TEST_PATH, math_test_source(WEAK_ASSERTS)),
        ],
    )
    coverage = (
        TypeScriptLanguageRunner()
        .run_tests_with_coverage(snapshot, contract_with(), [MATH_TEST_PATH])
        .coverage
    )
    outcome = run_generic_gate2(TYPESCRIPT_ADAPTER, snapshot, contract_with(), coverage, "run_g2")
    assert outcome.check_id == "typescript:gate2"
    assert outcome.status == CHECK_FAIL
    assert {f.line_no for f in outcome.findings} == {9}


def test_gate2_inconclusive_when_mutants_cannot_run(
    tmp_path: Path,
) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch(asserts=WEAK_ASSERTS)
    rig.configure_runner(suite_error=True)
    snapshot = gate1_snapshot(rig)
    coverage = (
        TypeScriptLanguageRunner()
        .run_tests_with_coverage(snapshot, contract_with(), [MATH_TEST_PATH])
        .coverage
    )
    assert coverage is not None
    outcome = run_generic_gate2(TYPESCRIPT_ADAPTER, snapshot, contract_with(), coverage, "run_g2")
    assert outcome.status == CHECK_INCONCLUSIVE
    assert outcome.findings[0].rule == "mutation_incomplete"


def test_run_mutant_applies_mutation_in_mirror_and_restores_file(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch()
    mutants = generate_ts_mutants(MATH_PATH, MATH_SOURCE, {9})
    assert mutants
    mirror = tmp_path / "mirror"
    shutil.copytree(
        rig.repo, mirror, ignore=shutil.ignore_patterns(".git", ".invaris", "node_modules")
    )
    backend = TypeScriptMutationBackend()
    backend.prepare_mirror(rig.repo, mirror)
    assert (mirror / "node_modules").is_symlink()
    contract = contract_with()
    kill = next(m for m in mutants if m.operator == "bool_and_to_or")
    killed = backend.run_mutant(mirror, kill, [MATH_TEST_PATH], contract)
    assert killed.status == "killed"
    assert killed.killing_test == f"{MATH_TEST_PATH}::{MATH_TEST_PATH} case 1"
    assert (mirror / MATH_PATH).read_text(encoding="utf-8") == MATH_SOURCE
    (mirror / MATH_TEST_PATH).write_text(math_test_source(WEAK_ASSERTS), encoding="utf-8")
    survived = backend.run_mutant(mirror, kill, [MATH_TEST_PATH], contract)
    assert survived.status == "survived" and survived.killing_test is None
    assert (mirror / MATH_PATH).read_text(encoding="utf-8") == MATH_SOURCE
    assert (rig.repo / MATH_PATH).read_text(encoding="utf-8") == MATH_SOURCE


def test_run_mutant_reports_errors_timeouts_and_missing_targets(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.write_patch(asserts=WEAK_ASSERTS)
    mutant = generate_ts_mutants(MATH_PATH, MATH_SOURCE, {9})[0]
    backend = TypeScriptMutationBackend()
    contract = contract_with()
    assert backend.run_mutant(rig.repo, mutant, [], contract).status == "error"

    rig.configure_runner(crash=True)
    crashed = backend.run_mutant(rig.repo, mutant, [MATH_TEST_PATH], contract)
    assert crashed.status == "error" and "runner exited 2" in crashed.detail

    rig.configure_runner(suite_error=True)
    broken = backend.run_mutant(rig.repo, mutant, [MATH_TEST_PATH], contract)
    assert broken.status == "error" and "broke the test suite" in broken.detail

    rig.configure_runner(hang=True)
    slow = replace(contract, gate2=replace(contract.gate2, per_mutant_timeout_s=0.5))
    assert backend.run_mutant(rig.repo, mutant, [MATH_TEST_PATH], slow).status == "timeout"
    assert (rig.repo / MATH_PATH).read_text(encoding="utf-8") == MATH_SOURCE

    (rig.repo / "node_modules" / ".bin" / "vitest").unlink()
    missing = backend.run_mutant(rig.repo, mutant, [MATH_TEST_PATH], contract)
    assert missing.status == "error"


def test_execute_generic_gate1_namespaces_and_reports_no_tests(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    (rig.repo / MATH_PATH).write_text(MATH_SOURCE, encoding="utf-8")
    snapshot = snapshot_for(rig.repo, change(MATH_PATH, MATH_SOURCE))
    run = execute_generic_gate1(TYPESCRIPT_ADAPTER, snapshot, contract_with(), "run_g1")
    assert [o.check_id for o in run.outcomes] == ["typescript:gate1"]
    assert run.outcomes[0].status == CHECK_INCONCLUSIVE
    assert run.outcomes[0].findings[0].rule == "no_tests"


def test_execute_generic_gate1_reports_the_test_runner_version(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    rig.configure_runner()
    rig.write_patch()
    run = execute_generic_gate1(TYPESCRIPT_ADAPTER, gate1_snapshot(rig), contract_with(), "run_g1")
    gate1 = outcome_by_id(run.outcomes, "typescript:gate1")
    assert gate1.status == CHECK_PASS, gate1.findings
    assert gate1.tool_version == "mock-runner 1.0.0"


def test_polyglot_python_and_typescript_run_cleanly_in_one_verify_patch(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, languages='["python", "typescript"]', with_python=True)
    rig.write_patch()
    (rig.repo / "src" / "par" / "alpha.py").write_text(POLY_PY_EDITED, encoding="utf-8")
    before = tree_hashes(rig.repo)
    verdict = verify_patch(rig.repo, max_gate=2, no_cache=True)
    assert verdict["verdict"] == PASS, verdict
    gates = verdict["gates"]
    assert gates["gate0_static_integrity"].startswith(PASS)
    assert gates["gate1_behavior_coverage"].startswith(PASS)
    assert gates["typescript:gate0_static_integrity"].startswith(PASS)
    assert gates["typescript:gate1_behavior_coverage"].startswith(PASS)
    assert gates["typescript:gate2_diff_mutation"].startswith(PASS)
    assert tree_hashes(rig.repo) == before


def test_polyglot_typescript_failure_does_not_mask_python_pass(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, languages='["python", "typescript"]', with_python=True)
    rig.write_patch(asserts=WEAK_ASSERTS)
    (rig.repo / "src" / "par" / "alpha.py").write_text(POLY_PY_EDITED, encoding="utf-8")
    verdict = verify_patch(rig.repo, max_gate=2, no_cache=True)
    assert verdict["verdict"] == FAIL, verdict
    gates = verdict["gates"]
    assert gates["gate1_behavior_coverage"].startswith(PASS)
    assert gates["typescript:gate2_diff_mutation"].startswith(FAIL)
    assert any(
        f["kind"] == "surviving_mutant" and f["location"].startswith(MATH_PATH)
        for f in verdict["findings"]
    )


def test_modified_python_files_are_not_routed_to_typescript(tmp_path: Path) -> None:
    rig = make_rig(tmp_path, languages='["python", "typescript"]', with_python=True)
    (rig.repo / "src" / "par" / "alpha.py").write_text(POLY_PY_EDITED, encoding="utf-8")
    verdict = verify_patch(rig.repo, max_gate=1, no_cache=True)
    assert verdict["verdict"] == PASS, verdict
    assert not any(key.startswith("typescript:") for key in verdict["gates"])


ADAPTER_MODULES = (
    "typescript_adapter",
    "ts_lexer",
    "ts_mutator",
    "ts_tools",
    "ts_diagnostics",
    "ts_coverage",
)


def test_new_modules_parse_under_python_311_without_comments_or_non_ascii() -> None:
    for name in ADAPTER_MODULES:
        path = PKG_ROOT / "languages" / f"{name}.py"
        text = path.read_text(encoding="utf-8")
        ast.parse(text, feature_version=(3, 11))
        assert text.isascii(), path.name
        comments = [
            tok
            for tok in tokenize.generate_tokens(io.StringIO(text).readline)
            if tok.type == tokenize.COMMENT
        ]
        assert comments == [], path.name


def test_typescript_modules_use_only_the_standard_library() -> None:
    stdlib = set(sys.stdlib_module_names)
    for name in ADAPTER_MODULES:
        tree = ast.parse((PKG_ROOT / "languages" / f"{name}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                roots = {(node.module or "").split(".")[0]}
            else:
                continue
            assert roots <= stdlib | {"invaris"}, (name, roots)


def test_run_mutant_text_summary_fallback_handles_empty_failing_tests(tmp_path: Path) -> None:
    from invaris.languages.protocol import GenericMutant

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "node_modules" / ".bin").mkdir(parents=True)
    src_file = repo / "src" / "calc.ts"
    src_file.write_text("export const ok = (x: number) => x > 1;\n", encoding="utf-8")
    (repo / "tests" / "calc.test.ts").write_text("test('ok', () => {});\n", encoding="utf-8")
    fake_jest = repo / "node_modules" / ".bin" / "jest"
    fake_jest.write_text(
        "#!/bin/sh\necho 'Tests:       1 failed, 1 passed, 2 total'\nexit 1\n",
        encoding="utf-8",
    )
    fake_jest.chmod(0o755)
    contract = parse_contract('[project]\nname = "ts-fallback"\nlanguages = ["typescript"]\n')
    mutant = GenericMutant(
        mutant_id="m_fallback",
        rel_path="src/calc.ts",
        line=1,
        col_offset=35,
        operator="boundary_gt_to_ge",
        original=">",
        mutated=">=",
        mutated_source="export const ok = (x: number) => x >= 1;\n",
    )
    outcome = TypeScriptMutationBackend().run_mutant(repo, mutant, ["tests/calc.test.ts"], contract)
    assert outcome.status == "killed"
    assert outcome.killing_test is None


def test_vitest_mutant_without_a_results_file_is_an_error(tmp_path: Path) -> None:
    from invaris.languages.protocol import GenericMutant

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "node_modules" / ".bin").mkdir(parents=True)
    src_file = repo / "src" / "calc.ts"
    src_file.write_text("export const ok = (x: number) => x > 1;\n", encoding="utf-8")
    (repo / "tests" / "calc.test.ts").write_text("test('ok', () => {});\n", encoding="utf-8")
    fake_vitest = repo / "node_modules" / ".bin" / "vitest"
    fake_vitest.write_text(
        "#!/bin/sh\necho 'Tests  1 failed | 1 passed (2)'\nexit 1\n",
        encoding="utf-8",
    )
    fake_vitest.chmod(0o755)
    contract = parse_contract('[project]\nname = "ts-fallback"\nlanguages = ["typescript"]\n')
    mutant = GenericMutant(
        mutant_id="m_fallback",
        rel_path="src/calc.ts",
        line=1,
        col_offset=35,
        operator="boundary_gt_to_ge",
        original=">",
        mutated=">=",
        mutated_source="export const ok = (x: number) => x >= 1;\n",
    )
    outcome = TypeScriptMutationBackend().run_mutant(repo, mutant, ["tests/calc.test.ts"], contract)
    assert outcome.status == "error"


def test_copy_repo_to_mirror_skips_unignored_node_modules(tmp_path: Path) -> None:
    from invaris.gate2.planning import copy_repo_to_mirror

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "src" / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
    pkg_index = repo / "node_modules" / "pkg" / "index.js"
    pkg_index.write_text("module.exports = 1;\n", encoding="utf-8")
    mirror = tmp_path / "mirror"
    copy_repo_to_mirror(repo, mirror)
    assert (mirror / "src" / "a.ts").is_file()
    assert not (mirror / "node_modules").exists()
