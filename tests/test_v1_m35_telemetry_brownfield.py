"""Milestone 3.5 tests: honest telemetry, follow-up tracking, and brownfield fixes."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from invaris.cli import main as cli_main
from invaris.contract import init_repo, load_contract
from invaris.evidence_db import EvidenceDB, query_evidence
from invaris.funnel import verify_patch
from invaris.head_baseline import HeadStaticBaselineResult, _HeadWorktree
from invaris.mcp_server import handle_message
from invaris.mutator import _copy_repo_to_mirror
from invaris.verdict import FAIL, INCONCLUSIVE, PASS, estimate_tokens


def _write_clean_repo(
    repo: Path,
    *,
    test_dir: str = "tests",
    with_parallel_coveragerc: bool = False,
    high_glob: str = "src/**",
) -> None:
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n'
        "[tool.ruff]\nline-length = 100\n"
        f'[tool.pytest.ini_options]\ntestpaths = ["{test_dir}"]\n'
        'pythonpath = ["src"]\n',
        encoding="utf-8",
    )
    if with_parallel_coveragerc:
        (repo / ".coveragerc").write_text(
            "[run]\nparallel = true\nbranch = false\ninclude = src/*\n",
            encoding="utf-8",
        )
    pkg = repo / "src" / "demo"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "calc.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x\n",
        encoding="utf-8",
    )
    tdir = repo / test_dir
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "test_calc.py").write_text(
        "from demo.calc import clamp\n\n\n"
        "def test_clamp_bounds() -> None:\n"
        "    assert clamp(-5, 0, 10) == 0\n"
        "    assert clamp(15, 0, 10) == 10\n"
        "    assert clamp(5, 0, 10) == 5\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    init_repo(repo, scaffold_tach=False)
    contract_path = repo / ".invaris" / "contract.toml"
    text = contract_path.read_text(encoding="utf-8")
    text = text.replace("high = []", f'high = ["{high_glob}"]')
    contract_path.write_text(text, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "invaris init")


def test_same_unit_telemetry_and_overhead_split(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "telemetry_repo")
    _write_clean_repo(repo)

    # First run (cold): verify same-unit tokens and tool vs overhead split
    r1 = verify_patch(repo, max_gate=1)
    assert r1["verdict"] == PASS
    tel1 = r1["telemetry"]
    assert tel1["raw_output_tokens_est"] == estimate_tokens("") or tel1["raw_output_tokens_est"] > 0
    assert tel1["returned_tokens_est"] > 0
    assert tel1["tool_elapsed_ms"] >= 0
    assert tel1["invaris_overhead_ms"] >= 0
    assert tel1["tool_elapsed_ms"] + tel1["invaris_overhead_ms"] == tel1["elapsed_ms"]
    # Internal coverage JSON must NOT pad raw_output_bytes_suppressed into megabytes
    assert tel1["raw_output_bytes_suppressed"] < 50_000
    expected_ratio = round(tel1["raw_output_tokens_est"] / max(1, tel1["returned_tokens_est"]), 2)
    assert tel1["token_compression_ratio"] == expected_ratio

    # Repeat run on Gate 0 only (100% cached): tool_elapsed_ms must be 0
    r2 = verify_patch(repo, max_gate=0)
    assert r2["verdict"] == PASS
    tel2 = r2["telemetry"]
    assert tel2["cache_hits"] >= 4
    assert tel2["tool_elapsed_ms"] == 0
    assert tel2["invaris_overhead_ms"] == tel2["elapsed_ms"]


def test_timeout_elapsed_ms_attributed_to_tool_not_overhead(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "timeout_repo")
    _write_clean_repo(repo)
    (repo / "tests" / "test_calc.py").write_text(
        "import time\n\n"
        "from demo.calc import clamp\n\n\n"
        "def test_slow() -> None:\n"
        "    time.sleep(3.0)\n"
        "    assert clamp(1, 0, 10) == 1\n",
        encoding="utf-8",
    )
    # Set tight Gate 1 timeout so pytest times out inside the subprocess
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace("gate1_timeout_s = 60", "gate1_timeout_s = 1"),
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris", "tests/test_calc.py")
    _git(repo, "commit", "-m", "slow test")

    res = verify_patch(repo, max_gate=1)
    assert res["verdict"] == INCONCLUSIVE
    tel = res["telemetry"]
    assert tel["tool_elapsed_ms"] >= 500
    assert tel["tool_elapsed_ms"] + tel["invaris_overhead_ms"] == tel["elapsed_ms"]
    # Overhead should stay small even when the test subprocess timed out
    assert tel["invaris_overhead_ms"] < tel["tool_elapsed_ms"]


def test_follow_up_event_tracking_cli_and_mcp(tmp_path: Path, capsys: object) -> None:
    repo = _init_git_repo(tmp_path, "followup_repo")
    _write_clean_repo(repo)

    # Introduce a failing diff (syntax-valid type/test bug in calc.py)
    (repo / "src" / "demo" / "calc.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return hi\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x\n",
        encoding="utf-8",
    )
    res = verify_patch(repo, max_gate=1)
    assert res["verdict"] == FAIL
    run_id = res["run_id"]
    finding_id = res["findings"][0]["id"]

    # 1. CLI `invaris query`
    rc_q = cli_main(
        [
            "query",
            "finding_detail",
            "--repo",
            str(repo),
            "--run-id",
            run_id,
            "--finding-id",
            finding_id,
        ]
    )
    assert rc_q == 0

    # 2. CLI `invaris repro`
    rc_r = cli_main(["repro", run_id, finding_id, "--repo", str(repo), "--json"])
    assert rc_r == 0

    # 3. MCP `query_evidence`
    mcp_resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "query_evidence",
                "arguments": {
                    "repo_root": str(repo),
                    "query_type": "raw_log_slice",
                    "run_id": run_id,
                    "artifact": "gate1.pytest.log",
                },
            },
        },
    )
    assert mcp_resp is not None
    assert not mcp_resp["result"].get("isError")

    # Verify all 3 follow-up calls are recorded and reflected in get_roi_stats
    with EvidenceDB(repo) as db:
        stats = db.get_stats()
    assert stats["follow_up_calls_total"] == 3
    assert stats["follow_up_calls_per_failed_run"] == 3.0
    assert stats["follow_up_tokens_est"] > 0

    # Verify MCP get_roi_stats exposes the exact same follow-up & overhead fields
    stats_resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "get_roi_stats", "arguments": {"repo_root": str(repo)}},
        },
    )
    assert stats_resp is not None
    sc = stats_resp["result"]["structuredContent"]
    assert sc["follow_up_calls_total"] == 3
    assert sc["follow_up_calls_per_failed_run"] == 3.0
    assert sc["follow_up_tokens_est"] == stats["follow_up_tokens_est"]
    assert "total_raw_output_tokens_est" in sc
    assert "total_tool_elapsed_ms" in sc
    assert "total_invaris_overhead_ms" in sc


def test_sqlite_backward_compatible_migration(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "legacy_db_repo")
    db_dir = repo / ".invaris"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / "evidence.db"

    # Create a legacy Milestone 1 to 3 schema without M3.5 columns or follow_up_events
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            timestamp TEXT NOT NULL,
            base_sha TEXT NOT NULL,
            candidate_hash TEXT NOT NULL,
            verdict TEXT NOT NULL,
            stopped_at_gate INTEGER NOT NULL,
            elapsed_ms INTEGER NOT NULL,
            raw_bytes_suppressed INTEGER NOT NULL,
            returned_tokens_est INTEGER NOT NULL,
            cache_hits INTEGER NOT NULL,
            summary_json TEXT NOT NULL
        );
        INSERT INTO runs VALUES (
            'run_legacy_1', '2026-11-20T00:00:00+00:00', 'abc123', 'sha256:old',
            'FAIL', 0, 500, 4000, 100, 2, '{}'
        );
        """
    )
    conn.commit()
    conn.close()

    # Opening EvidenceDB must auto-migrate cleanly without losing the legacy row
    with EvidenceDB(repo) as db:
        db.record_follow_up(
            run_id="run_legacy_1",
            tool_name="cli.query",
            query_type="list_runs",
            returned_tokens_est=50,
            elapsed_ms=12,
        )
        stats = db.get_stats()

    assert stats["total_runs"] == 1
    assert stats["total_raw_bytes_suppressed"] == 4000
    assert stats["total_raw_output_tokens_est"] == 1000  # fallback estimate (4000 / 4)
    assert stats["follow_up_calls_total"] == 1
    assert stats["follow_up_calls_per_failed_run"] == 1.0
    assert stats["follow_up_tokens_est"] == 50


def test_brownfield_parallel_coveragerc_and_testing_dir_autodetect(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "pluggy_like")
    _write_clean_repo(repo, test_dir="testing", with_parallel_coveragerc=True)

    # Verify init_repo auto-detected `testing/**/*.py` and omitted `architecture`
    contract = load_contract(repo)
    assert "testing/**/*.py" in contract.integrity.protected_test_globs
    assert contract.tools.architecture is None

    # Cold run must still populate test_impact_map despite `.coveragerc` having `parallel = true`
    r1 = verify_patch(repo, max_gate=1)
    assert r1["verdict"] == PASS
    with EvidenceDB(repo) as db:
        rows = db._conn.execute("SELECT COUNT(*) FROM test_impact_map").fetchone()[0]
    assert rows > 0

    # Edit calc.py with an uncovered branch -> Gate 1 MUST catch diff_branch_coverage
    (repo / "src" / "demo" / "calc.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x == 999999:\n"
        "        return -1\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x\n",
        encoding="utf-8",
    )
    r2 = verify_patch(repo, max_gate=1)
    assert r2["verdict"] == FAIL
    assert any(f["kind"] == "diff_coverage" for f in r2["findings"])


def test_brownfield_gate0_pre_existing_static_attribution(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "brownfield_static")
    _write_clean_repo(repo)

    # Commit an untouched legacy file with a mypy type error AND a ruff unused import
    (repo / "src" / "demo" / "legacy.py").write_text(
        "import os\n\ndef bad() -> int:\n    return 'not an int'\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/demo/legacy.py")
    _git(repo, "commit", "-m", "pre-existing legacy errors")

    # On a clean working tree (empty diff), untouched legacy errors must be classified as
    # `pre_existing` and allow Gate 0 to PASS (consistent with diff-scoped verification).
    r_empty = verify_patch(repo, max_gate=0)
    assert r_empty["verdict"] == PASS
    assert r_empty["findings"] == []
    assert any(
        pf["location"].startswith("src/demo/legacy.py") for pf in r_empty["pre_existing_failures"]
    )
    assert all(pf["attribution"] == "pre_existing" for pf in r_empty["pre_existing_failures"])

    # When editing an unrelated clean file (`calc.py`), legacy errors in untouched `legacy.py`
    # must be routed to `pre_existing_failures` so Gate 0 PASSES on the clean patch!
    (repo / "src" / "demo" / "calc.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x + 0\n",
        encoding="utf-8",
    )
    r_patch = verify_patch(repo, max_gate=0)
    assert r_patch["verdict"] == PASS
    assert r_patch["findings"] == []
    assert any(
        pf["location"].startswith("src/demo/legacy.py") for pf in r_patch["pre_existing_failures"]
    )
    assert all(pf["attribution"] == "pre_existing" for pf in r_patch["pre_existing_failures"])


def test_clean_tree_pre_existing_mypy_and_ruff_never_attributed_patch_introduced(
    tmp_path: Path,
) -> None:
    """Regression test for clean-tree brownfield attribution (discovered on m5_werkzeug_04).

    On a clean working tree (`changed_set == set()`), file-scoped mypy/ruff errors in untouched
    files must return PASS with `pre_existing` attribution (never `patch_introduced`), including
    on cached re-runs; editing that file must catch its findings as `patch_introduced`.
    """
    repo = _init_git_repo(tmp_path, "clean_tree_brownfield")
    _write_clean_repo(repo)

    legacy_file = repo / "src" / "demo" / "legacy.py"
    legacy_file.write_text(
        "import os\n\ndef bad(x:int)->int:\n    return 'not an int'\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/demo/legacy.py")
    _git(repo, "commit", "-m", "commit pre-existing mypy and ruff errors")

    # (a) Clean working tree: PASS, zero blocking findings, mypy & ruff surfaced as pre_existing
    r_clean = verify_patch(repo, max_gate=0)
    assert r_clean["verdict"] == PASS
    assert r_clean["findings"] == []
    pe = r_clean["pre_existing_failures"]
    pe_kinds = {pf["kind"] for pf in pe if pf["location"].startswith("src/demo/legacy.py")}
    assert {"format", "lint", "typecheck"} <= pe_kinds
    assert all(pf["attribution"] == "pre_existing" for pf in pe)

    # (b) Cached clean-tree re-run preserves PASS and pre_existing attribution
    r_cached = verify_patch(repo, max_gate=0)
    assert r_cached["verdict"] == PASS
    assert r_cached["findings"] == []
    assert r_cached["telemetry"]["cache_hits"] >= 2
    assert all(pf["attribution"] == "pre_existing" for pf in r_cached["pre_existing_failures"])

    # (c) Editing `legacy.py` and introducing NEW lint/typecheck errors catches the new errors
    # as blocking `patch_introduced`, while pre-existing HEAD errors stay `pre_existing`.
    legacy_file.write_text(
        "import os\nimport sys\n\n\ndef bad(x: int) -> int:\n    return x + 'new error'\n",
        encoding="utf-8",
    )
    r_edited = verify_patch(repo, max_gate=0)
    assert r_edited["verdict"] == FAIL
    edited_kinds = {
        f["kind"] for f in r_edited["findings"] if f["location"].startswith("src/demo/legacy.py")
    }
    assert {"lint", "typecheck"} <= edited_kinds
    assert all(f["attribution"] == "patch_introduced" for f in r_edited["findings"])
    assert any(
        pf["kind"] == "lint" and pf["attribution"] == "pre_existing" and "os" in pf["summary"]
        for pf in r_edited["pre_existing_failures"]
    )

    # (d) Reverting `legacy.py` and enabling `fail_on_pre_existing = true` blocks as FAIL
    # while STILL attributing untouched-file errors as `pre_existing` (never `patch_introduced`).
    _git(repo, "checkout", "--", "src/demo/legacy.py")
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            "fail_on_pre_existing = false", "fail_on_pre_existing = true"
        ),
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris/contract.toml")
    _git(repo, "commit", "-m", "enable fail_on_pre_existing")
    r_strict = verify_patch(repo, max_gate=0)
    assert r_strict["verdict"] == FAIL
    assert any(f["location"].startswith("src/demo/legacy.py") for f in r_strict["findings"])
    assert all(f["attribution"] == "pre_existing" for f in r_strict["findings"])


def test_gate0_lazy_head_static_baseline_multiset_cache_and_config_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lazy HEAD static baseline attribution for edited files with pre-existing mypy/ruff errors.

    Verifies:
    1. Editing a file with pre-existing mypy+ruff errors (including shifting line numbers) PASSES
       Gate 0 with those errors reclassified as `pre_existing`.
    2. Second edit-loop run hits the SQLite HEAD static cache with 0 extra HEAD worktree runs.
    3. Introducing a brand-new error OR duplicating an existing error (excess multiset count)
       FAILS Gate 0 as `patch_introduced`.
    4. Modifying tool config (`pyproject.toml`) disables subtraction immediately.
    5. `fail_on_pre_existing = true` still blocks on reclassified `pre_existing` findings.
    """
    repo = _init_git_repo(tmp_path, "lazy_head_static")
    _write_clean_repo(repo)
    # Pin typecheck to mypy explicitly so error codes/summaries are deterministic.
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            'typecheck = ["pyright", "--outputjson"]',
            'typecheck = ["mypy", "--output=json", "--no-error-summary", "src"]',
        ),
        encoding="utf-8",
    )
    legacy_file = repo / "src" / "demo" / "legacy.py"
    legacy_file.write_text(
        'import os\n\n\ndef pre_bad() -> int:\n    return "legacy"\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris/contract.toml", "src/demo/legacy.py")
    _git(repo, "commit", "-m", "commit legacy file with pre-existing lint and mypy errors")

    ensure_calls = 0
    orig_ensure = _HeadWorktree.ensure

    def _counting_ensure(self: _HeadWorktree, *, timeout_s: float = 30.0) -> str:
        nonlocal ensure_calls
        if not self.created:
            ensure_calls += 1
        return orig_ensure(self, timeout_s=timeout_s)

    monkeypatch.setattr(_HeadWorktree, "ensure", _counting_ensure)

    # (1) Edit `legacy.py` cleanly (shifting line numbers) -> PASS, both pre-existing errors
    # reclassified as `pre_existing`, and only 1 shared HEAD worktree created on cold cache miss.
    legacy_file.write_text(
        "# harmless comment shifting line numbers\n"
        "import os\n\n\n"
        "def pre_bad() -> int:\n"
        '    return "legacy"\n\n\n'
        "def clean_helper(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    r1 = verify_patch(repo, max_gate=0)
    assert r1["verdict"] == PASS
    assert r1["findings"] == []
    pe_kinds = {
        pf["kind"] for pf in r1["pre_existing_failures"] if pf["location"].startswith("src/demo/")
    }
    assert {"lint", "typecheck"} <= pe_kinds
    assert all(pf["attribution"] == "pre_existing" for pf in r1["pre_existing_failures"])
    assert r1["telemetry"]["invaris_overhead_ms"] >= 0
    assert ensure_calls == 1

    # (2) Second edit to `legacy.py` (invalidates candidate cache) -> hits SQLite HEAD static cache
    # with ZERO additional HEAD worktree runs!
    legacy_file.write_text(
        "# second edit shifting lines further\n"
        "# another comment\n"
        "import os\n\n\n"
        "def pre_bad() -> int:\n"
        '    return "legacy"\n\n\n'
        "def clean_helper(x: int) -> int:\n"
        "    return x + 2\n",
        encoding="utf-8",
    )
    r2 = verify_patch(repo, max_gate=0)
    assert r2["verdict"] == PASS
    assert r2["findings"] == []
    assert ensure_calls == 1  # 0 extra HEAD worktree runs!
    assert r2["telemetry"]["cache_hits"] >= 2  # both lint and typecheck HEAD baselines cached

    # (3a) Duplicate occurrence of the same mypy error (count 2 vs HEAD count 1) -> 1 pre_existing,
    # 1 excess blocks as `patch_introduced` FAIL!
    legacy_file.write_text(
        "import os\n\n\n"
        "def pre_bad() -> int:\n"
        '    return "legacy"\n\n\n'
        "def second_bad() -> int:\n"
        '    return "duplicate"\n',
        encoding="utf-8",
    )
    r3_dup = verify_patch(repo, max_gate=0)
    assert r3_dup["verdict"] == FAIL
    tc_blocking = [f for f in r3_dup["findings"] if f["kind"] == "typecheck"]
    tc_pe = [pf for pf in r3_dup["pre_existing_failures"] if pf["kind"] == "typecheck"]
    assert len(tc_blocking) == 1
    assert tc_blocking[0]["attribution"] == "patch_introduced"
    assert len(tc_pe) == 1
    assert tc_pe[0]["attribution"] == "pre_existing"
    assert ensure_calls == 1  # still cached!

    # (3b) Brand-new lint error (`import sys`) in same file -> FAILS as `patch_introduced`.
    legacy_file.write_text(
        'import os\nimport sys\n\n\ndef pre_bad() -> int:\n    return "legacy"\n',
        encoding="utf-8",
    )
    r3_new = verify_patch(repo, max_gate=0)
    assert r3_new["verdict"] == FAIL
    lint_blocking = [f for f in r3_new["findings"] if f["kind"] == "lint"]
    assert len(lint_blocking) == 1
    assert lint_blocking[0]["attribution"] == "patch_introduced"
    assert "sys" in lint_blocking[0]["summary"]
    assert ensure_calls == 1

    # (4) Modifying tool config (`pyproject.toml`) disables HEAD subtraction immediately.
    legacy_file.write_text(
        "# clean edit alongside config change\n"
        "import os\n\n\n"
        "def pre_bad() -> int:\n"
        '    return "legacy"\n',
        encoding="utf-8",
    )
    pp = repo / "pyproject.toml"
    orig_pp = pp.read_text(encoding="utf-8")
    pp.write_text(orig_pp + '\n[tool.ruff.lint]\nselect = ["E", "F"]\n', encoding="utf-8")
    r4_cfg = verify_patch(repo, max_gate=0, allow_protected_edits=True)
    assert r4_cfg["verdict"] == FAIL
    assert any(
        f["kind"] in ("lint", "typecheck") and f["attribution"] == "patch_introduced"
        for f in r4_cfg["findings"]
    )
    assert ensure_calls == 1  # config edited -> HEAD subtraction disabled, no worktree run
    pp.write_text(orig_pp, encoding="utf-8")

    # (5) `fail_on_pre_existing = true` still fails on reclassified `pre_existing` findings.
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            "fail_on_pre_existing = false", "fail_on_pre_existing = true"
        ),
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris/contract.toml")
    _git(repo, "commit", "-m", "enable fail_on_pre_existing")
    r5_strict = verify_patch(repo, max_gate=0)
    assert r5_strict["verdict"] == FAIL
    assert any(
        f["kind"] == "typecheck" and f["attribution"] == "pre_existing"
        for f in r5_strict["findings"]
    )
    assert any(
        f["kind"] == "lint" and f["attribution"] == "pre_existing" for f in r5_strict["findings"]
    )


def test_gate0_head_static_baseline_fail_closed_on_head_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the HEAD static baseline run fails/crashes, never downgrade candidate findings."""
    repo = _init_git_repo(tmp_path, "head_static_fail_closed")
    _write_clean_repo(repo)
    legacy_file = repo / "src" / "demo" / "legacy.py"
    legacy_file.write_text("import os\n\n\ndef ok() -> int:\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "src/demo/legacy.py")
    _git(repo, "commit", "-m", "legacy lint error")

    def _boom(*_args: object, **_kwargs: object) -> HeadStaticBaselineResult:
        return HeadStaticBaselineResult(
            counts=None, elapsed_ms=5, tool_elapsed_ms=4, error="simulated head failure"
        )

    monkeypatch.setattr("invaris.funnel.run_head_static_baseline", _boom)

    legacy_file.write_text(
        "# shift line\nimport os\n\n\ndef ok() -> int:\n    return 2\n", encoding="utf-8"
    )
    res = verify_patch(repo, max_gate=0)
    assert res["verdict"] == FAIL
    assert any(
        f["kind"] == "lint" and f["attribution"] == "patch_introduced" for f in res["findings"]
    )
    assert any("head_static_baseline_unavailable" in g for g in res["gaps"])


def test_mirror_copy_respects_gitignore_and_mutant_diff_is_bounded(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "mirror_repo")
    _write_clean_repo(repo)
    (repo / ".gitignore").write_text("results/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "gitignore results")

    # Create a large gitignored directory that MUST NOT be copied into Gate 2 mirrors
    results_dir = repo / "results"
    results_dir.mkdir()
    for i in range(50):
        (results_dir / f"junk_{i}.txt").write_text("x" * 100, encoding="utf-8")

    mirror = tmp_path / "mirror_out"
    _copy_repo_to_mirror(repo, mirror)
    assert (mirror / "src" / "demo" / "calc.py").is_file()
    assert not (mirror / "results").exists()

    # Verify mutant_diff caps large impacted_tests lists to 10 items + total count
    with EvidenceDB(repo) as db:
        db.write_artifact(
            "run_bound",
            "gate2.mutants.json",
            json.dumps(
                [
                    {
                        "mutant_id": "m_1",
                        "finding_id": "f_01",
                        "root_cause_hash": "rc_1",
                        "file_path": "src/demo/calc.py",
                        "line_no": 2,
                        "operator": "boundary_lt_to_le",
                        "status": "survived",
                        "original_snippet": "x < lo",
                        "mutated_snippet": "x <= lo",
                        "impacted_tests": [f"tests/test_calc.py::test_{i}" for i in range(100)],
                        "unified_diff": "--- a/src/demo/calc.py\n+++ b/src/demo/calc.py\n",
                    }
                ]
            ),
        )
    res = query_evidence(repo, "mutant_diff", run_id="run_bound", mutant_id="m_1")
    assert res["impacted_tests_total"] == 100
    assert len(res["impacted_tests"]) == 10
    assert sys.executable  # keeps import used cleanly
