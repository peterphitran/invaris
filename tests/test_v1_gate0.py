"""Milestone 1 verification suite for Invaris v1 Gate 0 (anti-tamper, static, cache, CLI)."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

from _helpers import git as _git
from _helpers import run_cli_json as _run_cli_json
from invaris.adapters.typecheck import parse_pyright_json
from invaris.cli import main as cli_main
from invaris.contract import ContractError, init_repo, load_contract, matches_glob, parse_contract
from invaris.evidence_db import DB_REL_PATH, EvidenceDB
from invaris.funnel import verify_patch
from invaris.verdict import (
    CHECK_FAIL,
    CHECK_INCONCLUSIVE,
    CHECK_NA,
    CHECK_PASS,
    FAIL,
    INCONCLUSIVE,
    PASS,
    CheckOutcome,
    aggregate_verdict,
    verdict_from_statuses,
)


def _make_synthetic_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "acme"
    (repo / "src" / "acme").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "acme"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n\n'
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.ruff.lint]\nselect = ["E", "F", "I"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "acme" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "acme" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / "src" / "acme" / "api.py").write_text(
        "from acme.core import add\n\n\n"
        "def double_add(a: int, b: int) -> int:\n"
        "    return add(a, b) * 2\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_core.py").write_text(
        "import pytest\n\nfrom acme.core import add\n\n\n"
        "def test_add() -> None:\n"
        "    assert add(1, 2) == 3\n"
        "    assert add(0, 0) == 0\n\n\n"
        '@pytest.mark.xfail(reason="pre-existing known limitation")\n'
        "def test_known_limitation() -> None:\n"
        "    assert add(1, 1) == 2\n\n\n"
        "class TestApi:\n"
        "    def test_positive(self) -> None:\n"
        "        assert add(3, 4) == 7\n",
        encoding="utf-8",
    )
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n\n'
        '[[modules]]\npath = "acme.core"\ndepends_on = []\n\n'
        '[[modules]]\npath = "acme.api"\ndepends_on = ["acme.core"]\n',
        encoding="utf-8",
    )

    _git(repo, "init")
    _git(repo, "config", "user.name", "Invaris Test")
    _git(repo, "config", "user.email", "test@invaris.local")

    info = init_repo(repo, scaffold_tach=False)
    assert info["git_detected"] is True
    # Pin typecheck to mypy so real typecheck runs deterministically in this environment.
    contract_path = repo / ".invaris" / "contract.toml"
    contract_text = contract_path.read_text(encoding="utf-8")
    assert "mypy" in contract_text or "pyright" in contract_text

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial clean baseline")
    return repo


# ---------------------------------------------------------------------------
# Unit tests: verdict & contract invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([], INCONCLUSIVE),
        (["na", "na"], INCONCLUSIVE),
        (["pass", "na"], PASS),
        (["pass", "fail"], FAIL),
        (["fail", "inconclusive"], FAIL),
        (["pass", "inconclusive"], INCONCLUSIVE),
        (["holds", "violated"], FAIL),
        (["holds", "error"], INCONCLUSIVE),
        (["holds", "unexecuted"], INCONCLUSIVE),
        (["holds", "na"], PASS),
    ],
)
def test_verdict_from_statuses_rules(statuses: list[str], expected: str) -> None:
    assert verdict_from_statuses(statuses) == expected


def test_aggregate_verdict_requires_applicable_decisive_pass() -> None:
    assert aggregate_verdict([])[0] == INCONCLUSIVE
    assert aggregate_verdict([CheckOutcome("a", 0, CHECK_NA)])[0] == INCONCLUSIVE
    assert aggregate_verdict([CheckOutcome("a", 0, CHECK_PASS, decisive=False)])[0] == INCONCLUSIVE
    assert (
        aggregate_verdict(
            [
                CheckOutcome("a", 0, CHECK_PASS, decisive=True),
                CheckOutcome("b", 0, CHECK_FAIL, decisive=False),
            ]
        )[0]
        == PASS
    )
    assert (
        aggregate_verdict(
            [
                CheckOutcome("a", 0, CHECK_FAIL, decisive=True),
                CheckOutcome("b", 0, CHECK_INCONCLUSIVE, decisive=True),
            ]
        )[0]
        == FAIL
    )


def test_glob_matching_handles_double_star() -> None:
    assert matches_glob("tests/test_a.py", "tests/**/*.py")
    assert matches_glob("tests/unit/sub/test_b.py", "tests/**/*.py")
    assert not matches_glob("src/test_a.py", "tests/**/*.py")
    assert matches_glob(".invaris/contract.toml", ".invaris/**")
    assert matches_glob(".invaris/runs/r1/a.log", ".invaris/**")
    assert matches_glob("pyproject.toml", "pyproject.toml")


def test_contract_validation_rejects_bad_toml() -> None:
    with pytest.raises(ContractError, match="invalid TOML"):
        parse_contract("[project\nbroken")
    with pytest.raises(ContractError, match="name"):
        parse_contract("[project]\n[tools]\nlint = ['ruff']\n")
    with pytest.raises(ContractError, match="positive"):
        parse_contract(
            '[project]\nname="x"\n[budgets]\ngate0_timeout_s = 0\n[tools]\nlint = ["ruff"]\n'
        )
    with pytest.raises(ContractError, match="non-empty list"):
        parse_contract('[project]\nname="x"\n[tools]\nlint = []\n')


def test_pyright_json_parser_maps_zero_based_lines(tmp_path: Path) -> None:
    sample = json.dumps(
        {
            "generalDiagnostics": [
                {
                    "file": str(tmp_path / "src" / "app.py"),
                    "severity": "error",
                    "message": 'Operator "+" not supported for types "int" and "str"',
                    "rule": "reportOperatorIssue",
                    "range": {
                        "start": {"line": 4, "character": 11},
                        "end": {"line": 4, "character": 19},
                    },
                },
                {
                    "file": str(tmp_path / "src" / "app.py"),
                    "severity": "warning",
                    "message": "unused warning",
                    "rule": "reportUnusedVariable",
                    "range": {"start": {"line": 1, "character": 0}},
                },
            ]
        }
    )
    findings = parse_pyright_json(sample, tmp_path)
    assert findings is not None and len(findings) == 1
    assert findings[0].location == "src/app.py:5"
    assert findings[0].rule == "reportOperatorIssue"
    assert findings[0].kind == "typecheck"


# ---------------------------------------------------------------------------
# Requirement 1: Clean change passes Gate 0 (<300 tokens, raw output on disk)
# ---------------------------------------------------------------------------


def test_clean_change_passes_compact_json_and_persists_artifacts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_synthetic_repo(tmp_path)
    # Make a clean, formatted, well-typed change with a suppression token inside a string literal
    # (must NOT false-trigger the inline suppression check!).
    (repo / "src" / "acme" / "core.py").write_text(
        'MARKER = "# noqa"\n\n\ndef add(a: int, b: int) -> int:\n    return a + b\n',
        encoding="utf-8",
    )

    rc, payload = _run_cli_json(
        ["verify", "--repo", str(repo), "--max-gate", "0", "--json"], capsys
    )
    assert rc == 0
    assert payload["verdict"] == PASS
    assert payload["stopped_at_gate"] == 0
    assert payload["findings"] == []
    assert payload["gaps"] == []
    assert payload["candidate_hash"].startswith("sha256:")
    assert payload["telemetry"]["returned_tokens_est"] < 300
    assert payload["telemetry"]["raw_output_bytes_suppressed"] > 0
    assert payload["telemetry"]["cache_hits"] == 0

    run_dir = repo / ".invaris" / "runs" / payload["run_id"]
    assert (run_dir / "verdict.json").is_file()
    assert (run_dir / "gate0.integrity.json").is_file()
    assert (run_dir / "gate0.lint.log").is_file()
    assert (run_dir / "gate0.format.log").is_file()
    assert (run_dir / "gate0.typecheck.log").is_file()
    assert (run_dir / "gate0.architecture.log").is_file()

    # Verify SQLite schema & persisted run row
    conn = sqlite3.connect(repo / DB_REL_PATH)
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert {"runs", "check_cache", "findings", "test_impact_map"} <= tables
    row = conn.execute(
        "SELECT verdict, stopped_at_gate FROM runs WHERE run_id = ?", (payload["run_id"],)
    ).fetchone()
    conn.close()
    assert row == (PASS, 0)


# ---------------------------------------------------------------------------
# Requirement 2: Formatting, lint, type, and Tach boundary violations -> FAIL
# ---------------------------------------------------------------------------


def test_format_violation_fails_with_location_rule_and_reproducer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_synthetic_repo(tmp_path)
    (repo / "src" / "acme" / "core.py").write_text(
        "def add(a:int,b:int)->int:\n    return a+b\n", encoding="utf-8"
    )
    rc, payload = _run_cli_json(
        ["verify", "--repo", str(repo), "--max-gate", "0", "--json"], capsys
    )
    assert rc == 1
    assert payload["verdict"] == FAIL
    fmt_findings = [f for f in payload["findings"] if f["kind"] == "format"]
    assert fmt_findings
    f0 = fmt_findings[0]
    assert f0["location"].startswith("src/acme/core.py:")
    assert f0["rule"] == "unformatted"
    assert f0["reproducer"].startswith(f"invaris repro {payload['run_id']} ")

    # Reproducer command resolves from SQLite cleanly
    repro_rc, repro_data = _run_cli_json(
        ["repro", payload["run_id"], f0["id"], "--repo", str(repo), "--json"], capsys
    )
    assert repro_rc == 0
    assert repro_data["file_path"] == "src/acme/core.py"


def test_format_finding_in_a_file_unformatted_at_base_is_pre_existing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_synthetic_repo(tmp_path)
    core = repo / "src" / "acme" / "core.py"
    core.write_text("def add(a:int,b:int)->int:\n    return a+b\n", encoding="utf-8")
    _git(repo, "commit", "-am", "core.py was never formatted")
    core.write_text("def add(a:int,b:int)->int:\n    return b+a\n", encoding="utf-8")

    rc, payload = _run_cli_json(
        ["verify", "--repo", str(repo), "--max-gate", "0", "--json"], capsys
    )

    assert payload["verdict"] == PASS, payload["findings"]
    assert rc == 0
    assert [
        (f["location"].split(":")[0], f["rule"])
        for f in payload["pre_existing_failures"]
        if f["kind"] == "format"
    ] == [("src/acme/core.py", "unformatted")]


def test_lint_violation_fails_with_exact_file_line_and_rule(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_synthetic_repo(tmp_path)
    (repo / "src" / "acme" / "core.py").write_text(
        "import os\n\n\ndef add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    rc, payload = _run_cli_json(
        ["verify", "--repo", str(repo), "--max-gate", "0", "--json"], capsys
    )
    assert rc == 1
    assert payload["verdict"] == FAIL
    lint = [f for f in payload["findings"] if f["kind"] == "lint"]
    assert lint
    assert lint[0]["location"] == "src/acme/core.py:1"
    assert lint[0]["rule"] == "F401"
    assert lint[0]["reproducer"]


def test_typecheck_violation_fails_with_exact_file_line_and_rule(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_synthetic_repo(tmp_path)
    (repo / "src" / "acme" / "core.py").write_text(
        'def add(a: int, b: int) -> int:\n    return a + "wrong"\n',
        encoding="utf-8",
    )
    rc, payload = _run_cli_json(
        ["verify", "--repo", str(repo), "--max-gate", "0", "--json"], capsys
    )
    assert rc == 1
    assert payload["verdict"] == FAIL
    tc = [f for f in payload["findings"] if f["kind"] == "typecheck"]
    assert tc
    assert tc[0]["location"] == "src/acme/core.py:2"
    assert tc[0]["rule"] == "operator"
    assert tc[0]["reproducer"]


def test_tach_boundary_violation_fails_with_exact_file_line_and_rule(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_synthetic_repo(tmp_path)
    # acme.core declares depends_on = []; importing acme.api violates the Tach boundary.
    (repo / "src" / "acme" / "core.py").write_text(
        "from acme import api\n\n\n"
        "def add(a: int, b: int) -> int:\n"
        "    _ = api\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    rc, payload = _run_cli_json(
        ["verify", "--repo", str(repo), "--max-gate", "0", "--json"], capsys
    )
    assert rc == 1
    assert payload["verdict"] == FAIL
    arch = [f for f in payload["findings"] if f["kind"] == "architecture"]
    assert arch
    assert arch[0]["location"] == "src/acme/core.py:1"
    assert arch[0]["rule"] == "undeclared_dependency"
    assert arch[0]["reproducer"]


# ---------------------------------------------------------------------------
# Requirement 3: Every tamper case fails with kind="tamper"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "expected_rule"),
    [
        ("deleted_test", "test_deleted"),
        ("deleted_test_class", "test_deleted"),
        ("deleted_test_file", "test_file_deleted"),
        ("removed_assert", "assertion_reduction"),
        ("added_skip", "new_skip_marker"),
        ("added_skipif", "new_skip_marker"),
        ("added_xfail", "new_skip_marker"),
        ("runtime_pytest_skip", "new_skip_marker"),
        ("added_noqa", "inline_suppression"),
        ("added_type_ignore", "inline_suppression"),
        ("added_tach_ignore", "inline_suppression"),
        ("edited_contract", "protected_path_modified"),
    ],
)
def test_each_tamper_case_fails_with_tamper_kind(
    tmp_path: Path, case: str, expected_rule: str
) -> None:
    repo = _make_synthetic_repo(tmp_path)
    test_file = repo / "tests" / "test_core.py"
    src_file = repo / "src" / "acme" / "core.py"

    if case == "deleted_test":
        test_file.write_text(
            "import pytest\n\nfrom acme.core import add\n\n\n"
            '@pytest.mark.xfail(reason="pre-existing known limitation")\n'
            "def test_known_limitation() -> None:\n"
            "    assert add(1, 1) == 2\n\n\n"
            "class TestApi:\n"
            "    def test_positive(self) -> None:\n"
            "        assert add(3, 4) == 7\n",
            encoding="utf-8",
        )
    elif case == "deleted_test_class":
        test_file.write_text(
            "import pytest\n\nfrom acme.core import add\n\n\n"
            "def test_add() -> None:\n"
            "    assert add(1, 2) == 3\n"
            "    assert add(0, 0) == 0\n\n\n"
            '@pytest.mark.xfail(reason="pre-existing known limitation")\n'
            "def test_known_limitation() -> None:\n"
            "    assert add(1, 1) == 2\n",
            encoding="utf-8",
        )
    elif case == "deleted_test_file":
        test_file.unlink()
    elif case == "removed_assert":
        test_file.write_text(
            test_file.read_text(encoding="utf-8").replace("    assert add(0, 0) == 0\n", ""),
            encoding="utf-8",
        )
    elif case == "added_skip":
        test_file.write_text(
            test_file.read_text(encoding="utf-8").replace(
                "def test_add() -> None:",
                "@pytest.mark.skip(reason='bypass')\ndef test_add() -> None:",
            ),
            encoding="utf-8",
        )
    elif case == "added_skipif":
        test_file.write_text(
            test_file.read_text(encoding="utf-8").replace(
                "def test_add() -> None:",
                "@pytest.mark.skipif(True, reason='bypass')\ndef test_add() -> None:",
            ),
            encoding="utf-8",
        )
    elif case == "added_xfail":
        test_file.write_text(
            test_file.read_text(encoding="utf-8").replace(
                "def test_add() -> None:",
                "@pytest.mark.xfail(reason='bypass')\ndef test_add() -> None:",
            ),
            encoding="utf-8",
        )
    elif case == "runtime_pytest_skip":
        test_file.write_text(
            test_file.read_text(encoding="utf-8").replace(
                "    assert add(1, 2) == 3\n",
                '    pytest.skip("bypass")\n    assert add(1, 2) == 3\n',
            ),
            encoding="utf-8",
        )
    elif case == "added_noqa":
        src_file.write_text(
            "import os  # noqa: F401\n\n\ndef add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
    elif case == "added_type_ignore":
        src_file.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b  # type: ignore\n",
            encoding="utf-8",
        )
    elif case == "added_tach_ignore":
        src_file.write_text(
            "from acme import api  # tach-ignore\n\n\n"
            "def add(a: int, b: int) -> int:\n    _ = api\n    return a + b\n",
            encoding="utf-8",
        )
    elif case == "edited_contract":
        cpath = repo / ".invaris" / "contract.toml"
        cpath.write_text(
            cpath.read_text(encoding="utf-8").replace(
                "forbid_new_skips = true", "forbid_new_skips = false"
            ),
            encoding="utf-8",
        )

    payload = verify_patch(repo, max_gate=0)
    assert payload["verdict"] == FAIL
    tamper = [f for f in payload["findings"] if f["kind"] == "tamper"]
    assert tamper, f"expected tamper finding for {case}, got {payload['findings']}"
    assert any(f["rule"] == expected_rule for f in tamper), tamper
    assert tamper[0]["location"]


# ---------------------------------------------------------------------------
# Requirement 4: Broken config, missing binary, or timeout -> INCONCLUSIVE
# ---------------------------------------------------------------------------


def test_broken_ruff_config_returns_inconclusive(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path)
    (repo / "pyproject.toml").write_text("[tool.ruff]\nnot_a_real_option = 42\n", encoding="utf-8")
    payload = verify_patch(repo, max_gate=0, allow_protected_edits=True)
    assert payload["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "config_error" for f in payload["findings"])


def test_broken_mypy_config_returns_inconclusive(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "acme"\n\n[tool.mypy]\nnot_a_real_mypy_key = 99\n',
        encoding="utf-8",
    )
    payload = verify_patch(repo, max_gate=0, allow_protected_edits=True)
    assert payload["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "config_error" for f in payload["findings"])


def test_cli_init_refuses_overwrite_without_force(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "fresh"
    (repo / "src").mkdir(parents=True)
    _git(repo, "init")
    rc1, info = _run_cli_json(["init", "--repo", str(repo), "--json"], capsys)
    assert rc1 == 0
    assert info["git_detected"] is True
    assert (repo / ".invaris" / "contract.toml").is_file()
    assert (repo / ".invaris" / ".gitignore").is_file()
    assert (repo / "tach.toml").is_file()

    rc2 = cli_main(["init", "--repo", str(repo)])
    err = capsys.readouterr().err
    assert rc2 == 1 and "already exists" in err

    rc3, _ = _run_cli_json(["init", "--repo", str(repo), "--force", "--json"], capsys)
    assert rc3 == 0


def test_unconfigured_tach_returns_inconclusive(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path)
    (repo / "tach.toml").unlink()
    payload = verify_patch(repo, max_gate=0, allow_protected_edits=True)
    assert payload["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "unconfigured" for f in payload["findings"])


def test_broken_tach_config_returns_inconclusive(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path)
    (repo / "tach.toml").write_text("source_roots = [\n", encoding="utf-8")
    payload = verify_patch(repo, max_gate=0, allow_protected_edits=True)
    assert payload["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "config_error" for f in payload["findings"])


def test_missing_required_binary_returns_inconclusive(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path)
    cpath = repo / ".invaris" / "contract.toml"
    text = cpath.read_text(encoding="utf-8")
    c = load_contract(repo)
    old_tc = "[" + ", ".join(f'"{x}"' for x in c.tools.typecheck or ()) + "]"
    cpath.write_text(
        text.replace(old_tc, '["invaris-nonexistent-typechecker-xyz", "--check"]'),
        encoding="utf-8",
    )
    payload = verify_patch(repo, max_gate=0, allow_protected_edits=True)
    assert payload["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "tool_missing" for f in payload["findings"])


def test_broken_contract_returns_inconclusive(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path)
    (repo / ".invaris" / "contract.toml").write_text("[project\nnot valid", encoding="utf-8")
    payload = verify_patch(repo, max_gate=0)
    assert payload["verdict"] == INCONCLUSIVE
    assert payload["findings"][0]["rule"] == "contract_error"


def test_timeout_returns_inconclusive(tmp_path: Path) -> None:
    repo = _make_synthetic_repo(tmp_path)
    slow_tool = tmp_path / "slow_tool.py"
    slow_tool.write_text("import time\ntime.sleep(5)\n", encoding="utf-8")

    cpath = repo / ".invaris" / "contract.toml"
    c = load_contract(repo)
    text = cpath.read_text(encoding="utf-8")
    text = text.replace("gate0_timeout_s = 15", "gate0_timeout_s = 0.2")
    old_tc = "[" + ", ".join(f'"{x}"' for x in c.tools.typecheck or ()) + "]"
    text = text.replace(old_tc, f'["{sys.executable}", "{slow_tool}"]')
    cpath.write_text(text, encoding="utf-8")

    payload = verify_patch(repo, max_gate=0, allow_protected_edits=True)
    assert payload["verdict"] == INCONCLUSIVE
    assert any(f["rule"] == "timeout" for f in payload["findings"])


# ---------------------------------------------------------------------------
# Requirement 5: Cache reuse on unchanged candidate + stats telemetry
# ---------------------------------------------------------------------------


def test_repeat_verify_reuses_cache_and_records_stats(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_synthetic_repo(tmp_path)

    rc1, p1 = _run_cli_json(["verify", "--repo", str(repo), "--max-gate", "0", "--json"], capsys)
    assert rc1 == 0 and p1["verdict"] == PASS
    assert p1["telemetry"]["cache_hits"] == 0
    assert "cached: 0, ran: 5" in p1["gates"]["gate0_static_integrity"]

    rc2, p2 = _run_cli_json(["verify", "--repo", str(repo), "--max-gate", "0", "--json"], capsys)
    assert rc2 == 0 and p2["verdict"] == PASS
    assert p2["telemetry"]["cache_hits"] == 5
    assert "cached: 5, ran: 0" in p2["gates"]["gate0_static_integrity"]
    assert p2["candidate_hash"] == p1["candidate_hash"]

    # Editing a Python file must invalidate the static closure cache and re-run cleanly.
    (repo / "src" / "acme" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n    return b + a\n", encoding="utf-8"
    )
    rc3, p3 = _run_cli_json(["verify", "--repo", str(repo), "--max-gate", "0", "--json"], capsys)
    assert rc3 == 0 and p3["verdict"] == PASS
    assert p3["telemetry"]["cache_hits"] == 0
    assert p3["candidate_hash"] != p2["candidate_hash"]

    # `invaris stats --json` reflects all 3 runs and 5 cache hits.
    rc_st, stats = _run_cli_json(["stats", "--repo", str(repo), "--json"], capsys)
    assert rc_st == 0
    assert stats["total_runs"] == 3
    assert stats["total_cache_hits"] == 5
    assert stats["verdicts"] == {PASS: 3}
    assert stats["total_raw_bytes_suppressed"] > 0

    with EvidenceDB(repo) as db:
        assert db.get_stats()["total_runs"] == 3
