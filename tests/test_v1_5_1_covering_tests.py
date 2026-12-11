"""Tests for Gate 2 two-tier covering-test resolution (.coverage contexts + affinity fallback)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from invaris.artifacts import MutantArtifactRecord
from invaris.contract import init_repo, load_contract
from invaris.coverage_sqlite import (
    _encode_numbits,
    extract_covering_tests_from_sqlite,
    extract_typed_coverage_from_sqlite,
    normalize_coverage_context,
)
from invaris.evidence.store import EvidenceDB
from invaris.funnel import verify_patch
from invaris.gate2.planning import (
    MAX_SAMPLE_TESTS,
    plan_file_mutations,
    rank_tests_by_affinity,
    resolve_mutant_tests,
    select_sample_tests,
)
from invaris.gate2.reporting import mutant_finding
from invaris.gate2.runner import run_gate2
from invaris.snapshot import FileChange, capture_snapshot
from invaris.verdict import FAIL, PASS


def _create_line_bits_coverage_db(
    cov_path: Path,
    file_entries: list[tuple[int, str]],
    context_entries: list[tuple[int, str]],
    line_bits_rows: list[tuple[int, int, list[int]]],
) -> None:
    conn = sqlite3.connect(str(cov_path))
    try:
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT, value TEXT);
            CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT);
            CREATE TABLE line_bits (file_id INTEGER, context_id INTEGER, numbits BLOB);
            INSERT INTO meta VALUES ('has_arcs', '0');
            """
        )
        conn.executemany("INSERT INTO file (id, path) VALUES (?, ?)", file_entries)
        conn.executemany("INSERT INTO context (id, context) VALUES (?, ?)", context_entries)
        conn.executemany(
            "INSERT INTO line_bits (file_id, context_id, numbits) VALUES (?, ?, ?)",
            [(fid, cid, _encode_numbits(lines)) for fid, cid, lines in line_bits_rows],
        )
        conn.commit()
    finally:
        conn.close()


def test_sqlite_line_bits_decoding_run_suffix_and_context_filtering(tmp_path: Path) -> None:
    repo = tmp_path / "cov_repo"
    (repo / "src" / "pkg").mkdir(parents=True)
    src_file = repo / "src" / "pkg" / "parser.py"
    src_file.write_text("x = 1\n", encoding="utf-8")

    cov_file = tmp_path / ".coverage"
    _create_line_bits_coverage_db(
        cov_file,
        file_entries=[(1, str(src_file.resolve()))],
        context_entries=[
            (1, ""),
            (2, "__invaris_cached__"),
            (3, "tests/test_a.py::test_fixture_only|setup"),
            (4, "tests/test_a.py::test_cleanup_only|teardown"),
            (5, "tests/test_parser.py::test_param[asyncio]|run"),
            (6, "tests/test_parser.py::test_param[trio]|run"),
            (7, "tests/test_parser.py::test_other|run"),
            (8, r"tests\test_pipe.py::test_pipe[a|b]|run"),
            (9, "./tests/test_plain.py::test_direct"),
        ],
        line_bits_rows=[
            (1, 1, [1, 10]),
            (1, 2, [10]),
            (1, 3, [10, 20]),
            (1, 4, [10, 20]),
            (1, 5, [10, 12]),
            (1, 6, [10, 12]),
            (1, 7, [10]),
            (1, 8, [10, 15]),
            (1, 9, [15]),
        ],
    )

    assert normalize_coverage_context("") is None
    assert normalize_coverage_context("__invaris_cached__") is None
    assert normalize_coverage_context("tests/test_a.py::test_x|setup") is None
    assert normalize_coverage_context("tests/test_a.py::test_x|teardown") is None
    assert (
        normalize_coverage_context("tests/test_parser.py::test_param[asyncio]|run")
        == "tests/test_parser.py::test_param[asyncio]"
    )
    assert (
        normalize_coverage_context(r"tests\test_pipe.py::test_pipe[a|b]|run")
        == "tests/test_pipe.py::test_pipe[a|b]"
    )

    by_line = extract_covering_tests_from_sqlite(cov_file, repo)
    assert by_line[("src/pkg/parser.py", 10)] == [
        "tests/test_parser.py::test_other",
        "tests/test_parser.py::test_param[asyncio]",
        "tests/test_parser.py::test_param[trio]",
        "tests/test_pipe.py::test_pipe[a|b]",
    ]
    assert by_line[("src/pkg/parser.py", 12)] == [
        "tests/test_parser.py::test_param[asyncio]",
        "tests/test_parser.py::test_param[trio]",
    ]
    assert by_line[("src/pkg/parser.py", 15)] == [
        "tests/test_pipe.py::test_pipe[a|b]",
        "tests/test_plain.py::test_direct",
    ]
    # Lines with only empty/setup/teardown contexts are excluded from exact test coverage.
    assert ("src/pkg/parser.py", 1) not in by_line
    assert ("src/pkg/parser.py", 20) not in by_line

    # Typed SQLite extraction also strips |run and excludes setup/teardown from impact_map
    # while preserving setup/teardown lines in per-test-file coverage for Gate 1 diff cov.
    impact_map, tf_cov, import_cov, ok = extract_typed_coverage_from_sqlite(cov_file, repo)
    assert ok is True
    assert "tests/test_parser.py::test_param[asyncio]" in impact_map
    assert "tests/test_a.py::test_fixture_only" not in impact_map
    assert 20 in tf_cov["tests/test_a.py"]["src/pkg/parser.py"].executed_lines
    assert 1 in import_cov["src/pkg/parser.py"].executed_lines


def test_select_sample_tests_deduplicates_parametrized_and_caps_at_three() -> None:
    candidates = [
        "tests/test_formparsers.py::test_limit[asyncio-1]",
        "tests/test_formparsers.py::test_limit[asyncio-2]",
        "tests/test_formparsers.py::test_limit[trio-1]",
        "tests/test_formparsers.py::test_limit[trio-2]",
        "tests/test_formparsers.py::test_encoding[asyncio]",
        "tests/test_formparsers.py::test_encoding[trio]",
        "tests/test_formparsers.py::test_fields[asyncio]",
        "tests/test_formparsers.py::test_extra[asyncio]",
    ]
    samples = select_sample_tests(candidates)
    assert len(samples) == MAX_SAMPLE_TESTS == 3
    assert samples == [
        "tests/test_formparsers.py::test_limit[asyncio-1]",
        "tests/test_formparsers.py::test_encoding[asyncio]",
        "tests/test_formparsers.py::test_fields[asyncio]",
    ]

    # Single parametrized test function deduplicates cleanly without filling duplicate noise.
    only_one_fn = [
        "tests/test_x.py::test_only[a]",
        "tests/test_x.py::test_only[b]",
        "tests/test_x.py::test_only[c]",
        "tests/test_x.py::test_only[d]",
    ]
    assert select_sample_tests(only_one_fn) == ["tests/test_x.py::test_only[a]"]

    rec = MutantArtifactRecord(
        mutant_id="m_001",
        root_cause_hash="rc1",
        file_path="starlette/formparsers.py",
        line_no=124,
        operator="arith_add_to_sub",
        original_snippet="a + b",
        mutated_snippet="a - b",
        unified_diff="",
        impacted_tests=tuple(candidates),
        status="survived",
    )
    finding = mutant_finding(rec, ("pytest", "-q"), pre_ranked=True)
    assert finding.affected_tests == len(candidates)
    assert finding.sample_tests == samples
    assert len(finding.sample_tests) <= 3
    assert finding.minimal_cmd.endswith(f"'{samples[0]}'")


def test_affinity_fallback_when_coverage_contexts_absent_or_line_missing() -> None:
    candidates = [
        "tests/middleware/test_base.py::test_app_middleware_argument[asyncio]",
        "tests/middleware/test_gzip.py::test_gzip[asyncio]",
        "tests/test_requests.py::test_request_form[asyncio]",
        "tests/test_formparsers.py::test_urlencoded[asyncio]",
        "tests/test_formparsers.py::test_urlencoded[trio]",
        "tests/test_formparsers.py::test_multipart[asyncio]",
        "tests/test_formparsers.py::test_max_fields[asyncio]",
    ]

    # Case 1: completely absent .coverage contexts -> Tier 2 affinity fallback.
    resolved, narrowed = resolve_mutant_tests(
        "starlette/formparsers.py",
        124,
        line_covering_tests={},
        fallback_nodes=candidates,
    )
    assert narrowed is False
    samples = select_sample_tests(resolved)
    assert len(samples) == 3
    assert all(s.startswith("tests/test_formparsers.py::") for s in samples)

    # Case 2: line_covering_tests exists for other lines, but line 64 has zero contexts.
    resolved_zero, narrowed_zero = resolve_mutant_tests(
        "starlette/formparsers.py",
        64,
        line_covering_tests={124: ("tests/test_formparsers.py::test_urlencoded[asyncio]",)},
        fallback_nodes=candidates,
        file_covering_tests=frozenset({"tests/test_formparsers.py::test_urlencoded[asyncio]"}),
    )
    assert narrowed_zero is False
    assert resolved_zero[0] == "tests/test_formparsers.py::test_urlencoded[asyncio]"

    # Case 3: directory + singular/plural affinity on middleware/sessions.py.
    session_ranked = rank_tests_by_affinity(
        "starlette/middleware/sessions.py",
        [
            "tests/test_alpha.py::test_a",
            "tests/middleware/test_base.py::test_base",
            "tests/middleware/test_session.py::test_session_cookie",
        ],
    )
    assert session_ranked[0] == "tests/middleware/test_session.py::test_session_cookie"

    # Case 4: unrelated test file name boosted by file-level coverage when line has 0 contexts.
    file_cov_ranked = rank_tests_by_affinity(
        "src/pkg/billing.py",
        [
            "tests/test_alpha.py::test_unrelated",
            "tests/test_checkout.py::test_charge_flow",
        ],
        file_covering_tests=frozenset({"tests/test_checkout.py::test_charge_flow"}),
    )
    assert file_cov_ranked[0] == "tests/test_checkout.py::test_charge_flow"

    # Case 5: Tier 1 exact line coverage strictly beats both alphabetical order and name affinity.
    exact_wins, narrowed_exact = resolve_mutant_tests(
        "src/pkg/formparsers.py",
        42,
        line_covering_tests={42: ("tests/test_zzz_exact.py::test_hits_line_42",)},
        fallback_nodes=[
            "tests/test_aaa.py::test_alpha",
            "tests/test_formparsers.py::test_misses_line_42",
            "tests/test_zzz_exact.py::test_hits_line_42",
        ],
    )
    assert narrowed_exact is True
    assert exact_wins == ["tests/test_zzz_exact.py::test_hits_line_42"]


def _make_multifile_formparser_repo(tmp_path: Path, name: str) -> Path:
    repo = _init_git_repo(tmp_path, name)
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "tests" / "middleware").mkdir(parents=True)

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "pkg"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.ruff.lint]\nselect = ["E", "F", "I"]\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "formparsers.py").write_text(
        "def parse_form(name: str, value: str, max_size: int = 10) -> int:\n"
        "    total = len(name) + len(value)\n"
        "    if total > max_size:\n"
        "        return -1\n"
        "    return total\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "app.py").write_text(
        "from pkg.formparsers import parse_form\n\n\n"
        "def make_app(tag: str) -> str:\n"
        '    return f"app:{tag}"\n\n\n'
        "def handle_form(name: str, value: str) -> int:\n"
        "    return parse_form(name, value)\n",
        encoding="utf-8",
    )
    (repo / "tests" / "middleware" / "test_base.py").write_text(
        "import pytest\n\n"
        "from pkg.app import make_app\n\n\n"
        '@pytest.mark.parametrize("idx", [0, 1, 2, 3, 4])\n'
        "def test_app_middleware_argument(idx: int) -> None:\n"
        '    assert make_app(str(idx)) == f"app:{idx}"\n',
        encoding="utf-8",
    )
    (repo / "tests" / "test_formparsers.py").write_text(
        "import pytest\n\n"
        "from pkg.formparsers import parse_form\n\n\n"
        '@pytest.mark.parametrize("backend", ["a1", "a2", "a3", "a4"])\n'
        "def test_parse_param(backend: str) -> None:\n"
        '    assert parse_form(backend, "xy", max_size=10) == 4\n\n\n'
        "def test_parse_alpha() -> None:\n"
        '    assert parse_form("k", "v", max_size=10) == 2\n\n\n'
        "def test_parse_beta() -> None:\n"
        '    assert parse_form("key", "val", max_size=10) == 6\n\n\n'
        "def test_parse_gamma() -> None:\n"
        '    assert parse_form("exceeds", "limit", max_size=5) == -1\n',
        encoding="utf-8",
    )

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial multi-file repo")

    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    ctext = cpath.read_text(encoding="utf-8")
    ctext = ctext.replace("high = []", 'high = ["src/pkg/**"]')
    ctext = ctext.replace('new_test_base_probe = "advisory"', 'new_test_base_probe = "off"')
    cpath.write_text(ctext, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "add invaris contract")
    return repo


def test_exact_covering_tests_beat_alphabetical_unrelated_tests_end_to_end(
    tmp_path: Path,
) -> None:
    repo = _make_multifile_formparser_repo(tmp_path, "exact_cov_e2e")
    # Seed Gate 1 impact map on clean base.
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Introduce a covered boundary check whose `>` -> `>=` mutant survives existing tests.
    (repo / "src" / "pkg" / "formparsers.py").write_text(
        "def parse_form(name: str, value: str, max_size: int = 10) -> int:\n"
        "    total = len(name) + len(value)\n"
        "    return -1 if total > max_size else total\n",
        encoding="utf-8",
    )

    payload = verify_patch(repo, max_gate=2)
    assert payload["verdict"] == FAIL
    mut_findings = [f for f in payload["findings"] if f["kind"] == "surviving_mutant"]
    assert mut_findings

    for finding in mut_findings:
        samples = finding["sample_tests"]
        affected = finding["affected_tests"]
        assert isinstance(samples, list)
        assert isinstance(affected, int)
        assert 1 <= len(samples) <= MAX_SAMPLE_TESTS
        # Only the 7 tests in test_formparsers.py executed the mutated line (not 5 in test_base.py).
        assert affected == 7
        assert all(s.startswith("tests/test_formparsers.py::") for s in samples)
        assert not any("test_base.py" in s for s in samples)
        # Parametrized test_parse_param[a1..a4] must not crowd out distinct test functions.
        base_funcs = {s.split("[", 1)[0] for s in samples}
        assert len(base_funcs) == len(samples) == 3

    # Add a boundary test killing the surviving mutant -> clean PASS with zero finding bloat.
    (repo / "tests" / "test_formparsers.py").write_text(
        (repo / "tests" / "test_formparsers.py").read_text(encoding="utf-8")
        + "\n\ndef test_parse_exact_boundary() -> None:\n"
        '    assert parse_form("key", "val", max_size=6) == 6\n',
        encoding="utf-8",
    )
    pass_payload = verify_patch(repo, max_gate=2)
    assert pass_payload["verdict"] == PASS, pass_payload
    assert pass_payload["findings"] == []


def test_gate2_affinity_fallback_end_to_end_without_coverage_contexts(tmp_path: Path) -> None:
    repo = _make_multifile_formparser_repo(tmp_path, "affinity_fallback_e2e")
    (repo / "src" / "pkg" / "formparsers.py").write_text(
        "def parse_form(name: str, value: str, max_size: int = 10) -> int:\n"
        "    total = len(name) + len(value)\n"
        "    return -1 if total > max_size else total\n",
        encoding="utf-8",
    )

    # Call run_gate2 directly with an empty EvidenceDB (no .coverage contexts / empty impact map).
    # Gate 2 falls back to AST importers (both test_base.py and test_formparsers.py) and ranks
    # test_formparsers.py ahead of alphabetically-earlier tests/middleware/test_base.py.
    contract = load_contract(repo)
    snapshot = capture_snapshot(repo, base_ref="HEAD", staged=False)
    with EvidenceDB(repo) as db:
        g2 = run_gate2(snapshot, contract, db, "run_affinity_fallback")

    assert g2.survived >= 1
    findings = g2.outcomes[0].findings
    assert findings
    for finding in findings:
        assert finding.sample_tests
        assert len(finding.sample_tests) <= MAX_SAMPLE_TESTS
        assert finding.sample_tests[0] == "tests/test_formparsers.py"
        assert finding.affected_tests == 2


def test_plan_file_mutations_does_not_merge_stale_shifted_db_lines(tmp_path: Path) -> None:
    repo = _make_multifile_formparser_repo(tmp_path, "stale_line_unit")
    contract = load_contract(repo)
    ch = FileChange(
        path="src/pkg/formparsers.py",
        status="M",
        base_sha256="base_sha",
        working_sha256="work_sha",
        base_content="def parse_form(name: str, value: str, max_size: int = 10) -> int:\n"
        "    return len(name) + len(value)\n",
        working_content=(
            "# shifted header 1\n"
            "# shifted header 2\n"
            "def parse_form(name: str, value: str, max_size: int = 10) -> int:\n"
            "    total = len(name) + len(value)\n"
            "    return -1 if total > max_size else total\n"
        ),
    )
    repo_files = {
        "src/pkg/formparsers.py",
        "tests/test_formparsers.py",
        "tests/test_cached.py",
    }
    with EvidenceDB(repo) as db:
        # Stale shifted lines stored in test_impact_map from an earlier --phase iterate run.
        db.update_impact_map(
            {
                "tests/test_formparsers.py::test_old": {"src/pkg/formparsers.py": [2, 5]},
                "tests/test_cached.py::test_cached_case": {"src/pkg/formparsers.py": [4]},
            },
            sha="base123",
        )
        # Fresh Gate 1 run executed tests against the shifted file; stale line 2 must NOT merge.
        plan_fresh_only = plan_file_mutations(
            [(ch, "high", True)],
            contract,
            db,
            repo_files,
            importers_of={},
            uncovered_by_file={},
            line_covering_tests={
                ("src/pkg/formparsers.py", 5): ["tests/test_formparsers.py::test_new"],
            },
            cached_test_files=frozenset(),
        )
        assert len(plan_fresh_only) == 1
        assert dict(plan_fresh_only[0].line_covering_tests) == {
            5: ("tests/test_formparsers.py::test_new",),
        }

        # When a test file was genuinely served from Gate 1 cache (unchanged prod hash),
        # its DB lines are preserved alongside fresh lines while uncached stale lines stay out.
        plan_with_cached = plan_file_mutations(
            [(ch, "high", True)],
            contract,
            db,
            repo_files,
            importers_of={},
            uncovered_by_file={},
            line_covering_tests={
                ("src/pkg/formparsers.py", 5): ["tests/test_formparsers.py::test_new"],
            },
            cached_test_files=frozenset({"tests/test_cached.py"}),
        )
        assert len(plan_with_cached) == 1
        assert dict(plan_with_cached[0].line_covering_tests) == {
            4: ("tests/test_cached.py::test_cached_case",),
            5: ("tests/test_formparsers.py::test_new",),
        }


def test_iterate_to_final_shifted_lines_use_fresh_covering_tests(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "iterate_final_shift")
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "pkg"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.ruff.lint]\nselect = ["E", "F", "I"]\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "rules.py").write_text(
        "def alpha(x: int) -> int:\n"
        "    return -1 if x > 10 else x\n\n\n"
        "def beta(y: int) -> int:\n"
        "    return y + 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_rules.py").write_text(
        "from pkg.rules import alpha, beta\n\n\n"
        "def test_alpha_only() -> None:\n"
        "    assert alpha(1) == 1\n"
        "    assert alpha(20) == -1\n\n\n"
        "def test_beta_only() -> None:\n"
        "    assert beta(2) == 3\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    ctext = cpath.read_text(encoding="utf-8")
    ctext = ctext.replace("high = []", 'high = ["src/pkg/**"]')
    ctext = ctext.replace('new_test_base_probe = "advisory"', 'new_test_base_probe = "off"')
    cpath.write_text(ctext, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")

    # Phase 1 (--phase iterate): beta's body is at line 6 (covered ONLY by test_beta_only).
    assert verify_patch(repo, phase="iterate")["verdict"] == PASS

    # Shift alpha down and edit its threshold so alpha's boundary check now lands on line 6
    # (where beta's body lived during --phase iterate).
    (repo / "src" / "pkg" / "rules.py").write_text(
        "# shift line 1\n"
        "# shift line 2\n"
        "# shift line 3\n"
        "# shift line 4\n"
        "def alpha(x: int) -> int:\n"
        "    return -1 if x > 11 else x\n\n\n"
        "def beta(y: int) -> int:\n"
        "    return y + 1\n",
        encoding="utf-8",
    )

    # Phase 2 (--phase final): surviving boundary mutant on line 6 must report ONLY
    # test_alpha_only (fresh line 6), never stale test_beta_only from pre-shift line 6.
    final_payload = verify_patch(repo, phase="final")
    assert final_payload["verdict"] == FAIL
    mut_findings = [f for f in final_payload["findings"] if f["kind"] == "surviving_mutant"]
    assert mut_findings
    line6 = [f for f in mut_findings if f["location"] == "src/pkg/rules.py:6"]
    assert line6
    for finding in line6:
        assert finding["affected_tests"] == 1
        assert finding["sample_tests"] == ["tests/test_rules.py::test_alpha_only"]
