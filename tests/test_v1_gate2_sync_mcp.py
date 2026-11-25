"""Milestone 3 verification suite: Gate 2 AST mutation, `invaris sync` & `guard`, MCP server."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from invaris.cli import main as cli_main
from invaris.contract import init_repo
from invaris.funnel import verify_patch
from invaris.harness_sync import AGENTS_END, AGENTS_START, MANAGED_MARKER, SyncError, sync_harnesses
from invaris.mutator import generate_mutants
from invaris.verdict import FAIL, PASS


def _git(
    repo: Path, *args: str, check: bool = True, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=check,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env=env,
    )


def _run_cli_json(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    rc = cli_main(argv)
    out = capsys.readouterr().out
    return rc, json.loads(out)


def _tree_hashes(repo: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(repo.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(repo).as_posix()
        if rel.startswith((".git/", ".invaris/", ".mypy_cache/", ".ruff_cache/", ".pytest_cache/")):
            continue
        if "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo"):
            continue
        out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _make_high_risk_repo(tmp_path: Path) -> Path:
    """Create a repo with `src/auth/retry.py` (`high`) and `src/app/helper.py` (`medium`)."""
    repo = tmp_path / "gateway"
    (repo / "src" / "auth").mkdir(parents=True)
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "gateway"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n\n'
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.ruff.lint]\nselect = ["E", "F", "I"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "auth" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "auth" / "retry.py").write_text(
        "def should_retry(attempts: int, max_retries: int) -> bool:\n"
        "    return attempts < max_retries\n",
        encoding="utf-8",
    )
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "helper.py").write_text(
        "def clamp_positive(val: int) -> int:\n    if val < 0:\n        return 0\n    return val\n",
        encoding="utf-8",
    )
    # Weak tests for retry.py: only check limit - 1 and limit + 1 (missing exact boundary 3 == 3!).
    (repo / "tests" / "test_retry.py").write_text(
        "from auth.retry import should_retry\n\n\n"
        "def test_retry_below_and_above_limit() -> None:\n"
        "    assert should_retry(2, 3) is True\n"
        "    assert should_retry(4, 3) is False\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_helper.py").write_text(
        "from app.helper import clamp_positive\n\n\n"
        "def test_clamp_positive() -> None:\n"
        "    assert clamp_positive(-5) == 0\n"
        "    assert clamp_positive(7) == 7\n",
        encoding="utf-8",
    )
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n\n'
        '[[modules]]\npath = "auth.retry"\ndepends_on = []\n\n'
        '[[modules]]\npath = "app.helper"\ndepends_on = []\n',
        encoding="utf-8",
    )

    _git(repo, "init")
    _git(repo, "config", "user.name", "Invaris Test")
    _git(repo, "config", "user.email", "test@invaris.local")
    init_repo(repo, scaffold_tach=False)

    # Mark `src/auth/**` as high-risk in `.invaris/contract.toml`.
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            "high = []",
            'high = ["src/auth/**"]',
        ),
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial gateway baseline")
    return repo


# ---------------------------------------------------------------------------
# 1 & 2. Boundary regression caught by Gate 2 -> killed after adding boundary test -> cached
# ---------------------------------------------------------------------------


def test_gate2_catches_boundary_mutant_then_kills_and_caches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_high_risk_repo(tmp_path)
    # Seed cold-start impact map cleanly
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Introduce boundary bug `<` -> `<=` on high-risk path while weak tests only test 2 and 4.
    (repo / "src" / "auth" / "retry.py").write_text(
        "def should_retry(attempts: int, max_retries: int) -> bool:\n"
        "    return attempts <= max_retries\n",
        encoding="utf-8",
    )

    # Passes Gate 0 + Gate 1 (100% diff coverage!), caught by Gate 2 as surviving_mutant!
    rc, p_fail = _run_cli_json(["verify", "--repo", str(repo), "--max-gate", "2", "--json"], capsys)
    assert rc == 1
    assert p_fail["verdict"] == FAIL
    assert p_fail["stopped_at_gate"] == 2
    assert p_fail["gates"]["gate0_static_integrity"].startswith("PASS")
    assert p_fail["gates"]["gate1_behavior_coverage"].startswith("PASS")
    assert p_fail["gates"]["gate2_diff_mutation"].startswith("FAIL")
    mut_findings = [f for f in p_fail["findings"] if f["kind"] == "surviving_mutant"]
    assert mut_findings
    boundary_f = [f for f in mut_findings if f["rule"] == "boundary_le_to_lt"]
    assert boundary_f
    f0 = boundary_f[0]
    assert f0["location"] == "src/auth/retry.py:2"
    assert "attempts <= max_retries" in f0["summary"]
    assert "attempts < max_retries" in f0["summary"]
    assert f0["reproducer"] == f"invaris repro {p_fail['run_id']} {f0['id']}"

    # `invaris repro` displays the exact unified diff and impacted test
    repro_rc, repro_data = _run_cli_json(
        ["repro", p_fail["run_id"], f0["id"], "--repo", str(repo), "--json"], capsys
    )
    assert repro_rc == 0
    assert "-    return attempts <= max_retries" in repro_data["unified_diff"]
    assert "+    return attempts < max_retries" in repro_data["unified_diff"]

    # Keep a clean edit on `retry.py` + explicit boundary tests so Gate 2 runs and kills all!
    (repo / "src" / "auth" / "retry.py").write_text(
        "def should_retry(attempts: int, max_retries: int) -> bool:\n"
        "    return attempts >= 0 and attempts < max_retries\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_retry.py").write_text(
        "from auth.retry import should_retry\n\n\n"
        "def test_retry_below_and_above_limit() -> None:\n"
        "    assert should_retry(2, 3) is True\n"
        "    assert should_retry(4, 3) is False\n"
        "    assert should_retry(3, 3) is False\n"
        "    assert should_retry(0, 3) is True\n"
        "    assert should_retry(-1, 3) is False\n",
        encoding="utf-8",
    )
    rc2, p_pass = _run_cli_json(
        ["verify", "--repo", str(repo), "--max-gate", "2", "--json"], capsys
    )
    assert rc2 == 0 and p_pass["verdict"] == PASS
    assert p_pass["stopped_at_gate"] == 2
    assert p_pass["gates"]["gate2_diff_mutation"].startswith("PASS")
    assert "survived: 0" in p_pass["gates"]["gate2_diff_mutation"]

    # Repeat run on unchanged candidate must hit Gate 2 cache!
    rc3, p_cached = _run_cli_json(
        ["verify", "--repo", str(repo), "--max-gate", "2", "--json"], capsys
    )
    assert rc3 == 0 and p_cached["verdict"] == PASS
    assert "cached_files: 1" in p_cached["gates"]["gate2_diff_mutation"]
    assert p_cached["telemetry"]["cache_hits"] >= 6


# ---------------------------------------------------------------------------
# 3. Isolation guarantee, infinite-loop timeout classification, medium-risk skip
# ---------------------------------------------------------------------------


def test_mutator_isolation_timeout_classification_and_medium_skip(tmp_path: Path) -> None:
    repo = _make_high_risk_repo(tmp_path)
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Medium-risk edit only -> Gate 2 cleanly skipped!
    (repo / "src" / "app" / "helper.py").write_text(
        "def clamp_positive(val: int) -> int:\n"
        "    if val < 0:\n"
        "        return 0\n"
        "    return val + 0\n",
        encoding="utf-8",
    )
    p_med = verify_patch(repo, max_gate=2)
    assert p_med["verdict"] == PASS
    assert p_med["gates"]["gate2_diff_mutation"] == "SKIPPED (no high-risk changed hunks)"
    assert p_med["stopped_at_gate"] == 1

    # Now add a loop in high-risk `src/auth/retry.py` where `+` -> `-` creates an infinite loop.
    _git(repo, "checkout", "--", "src/app/helper.py")
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            "strict_medium_mutation = false",
            "strict_medium_mutation = false\nper_mutant_timeout_s = 1.0",
        ),
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris/contract.toml")
    _git(repo, "commit", "-m", "set short per-mutant timeout for loop test")

    (repo / "src" / "auth" / "retry.py").write_text(
        "def should_retry(attempts: int, max_retries: int) -> bool:\n"
        "    cur = attempts\n"
        "    while cur < max_retries:\n"
        "        cur = cur + 1\n"
        "    return attempts < max_retries\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_retry.py").write_text(
        "from auth.retry import should_retry\n\n\n"
        "def test_retry_below_and_above_limit() -> None:\n"
        "    assert should_retry(2, 3) is True\n"
        "    assert should_retry(3, 3) is False\n"
        "    assert should_retry(4, 3) is False\n",
        encoding="utf-8",
    )

    before = _tree_hashes(repo)
    p_loop = verify_patch(repo, max_gate=2)
    after = _tree_hashes(repo)

    # Working tree MUST be byte-for-byte identical after mutation run (including timeout)!
    assert before == after
    # Infinite loop mutant (`cur + 1` -> `cur - 1`) MUST be counted as `timeout`, NOT `survived`.
    mut_path = repo / ".invaris" / "runs" / p_loop["run_id"] / "gate2.mutants.json"
    records = json.loads(mut_path.read_text(encoding="utf-8"))
    add_sub = [r for r in records if r["operator"] == "arith_add_to_sub"]
    assert add_sub and add_sub[0]["status"] == "timeout"
    assert (
        "timeout: 1" in p_loop["gates"]["gate2_diff_mutation"]
        or "timeout:" in p_loop["gates"]["gate2_diff_mutation"]
    )


def test_generate_mutants_skips_docstrings_and_annotations() -> None:
    src = (
        '"""Module docstring: a < b."""\n'
        "def f(x: int | None = None) -> bool:\n"
        '    """Function docstring."""\n'
        "    return x is not None\n"
    )
    muts = generate_mutants(src, "src/auth/m.py", {1, 2, 3, 4})
    assert all(m.line_no == 4 for m in muts)


# ---------------------------------------------------------------------------
# 4. `invaris sync`, real `git commit` hook blocking, drift detection
# ---------------------------------------------------------------------------


def test_sync_git_hook_blocks_real_commit_and_sync_targets_are_idempotent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_high_risk_repo(tmp_path)

    # Pre-populate AGENTS.md and .claude/settings.json with user content that must be preserved!
    (repo / "AGENTS.md").write_text("# My Repo\n\nKeep this intro.\n", encoding="utf-8")
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "theme": "dark",
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "CustomTool",
                            "hooks": [{"type": "command", "command": "echo custom"}],
                        }
                    ]
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / ".cursor").mkdir()

    # Auto-detects git, agents-md, claude (.claude exists), cursor (.cursor exists)
    rc, res = _run_cli_json(["sync", "--repo", str(repo), "--json"], capsys)
    assert rc == 0 and res["in_sync"] is True
    assert set(res["targets"]) == {"git", "agents-md", "claude", "cursor"}

    # Check AGENTS.md preserved user text & stayed terse
    agents_txt = (repo / "AGENTS.md").read_text(encoding="utf-8")
    assert "Keep this intro." in agents_txt
    assert AGENTS_START in agents_txt and AGENTS_END in agents_txt
    block_lines = agents_txt[
        agents_txt.index(AGENTS_START) : agents_txt.index(AGENTS_END) + len(AGENTS_END)
    ].splitlines()
    assert len(block_lines) <= 8

    # Check .claude/settings.json merged cleanly without clobbering user settings
    claude_cfg = json.loads((repo / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert claude_cfg["theme"] == "dark"
    assert len(claude_cfg["hooks"]["PreToolUse"]) == 2

    # Check .cursor/rules/invaris.mdc written with managed header
    cursor_txt = (repo / ".cursor" / "rules" / "invaris.mdc").read_text(encoding="utf-8")
    assert MANAGED_MARKER in cursor_txt

    # Idempotent second sync & `--check` passes
    rc_again, res_again = _run_cli_json(["sync", "--repo", str(repo), "--json"], capsys)
    assert rc_again == 0
    assert all(v["status"] == "ok" for v in res_again["targets"].values())
    rc_chk, chk_res = _run_cli_json(["sync", "--repo", str(repo), "--check", "--json"], capsys)
    assert rc_chk == 0 and chk_res["in_sync"] is True

    # Drift detection: modify AGENTS.md fenced block -> `--check` exits 1 with status="drifted"
    assert "ONLY when a finding lacks detail" in agents_txt
    (repo / "AGENTS.md").write_text(
        agents_txt.replace("Use `invaris verify --max-gate 2 --json`", "Use raw pytest"),
        encoding="utf-8",
    )
    rc_drift, drift_res = _run_cli_json(["sync", "--repo", str(repo), "--check", "--json"], capsys)
    assert rc_drift == 1 and drift_res["in_sync"] is False
    assert drift_res["targets"]["agents-md"]["status"] == "drifted"

    # Re-sync to clean state, commit AGENTS.md, then test REAL `git commit` pre-commit hook!
    sync_harnesses(repo)
    hook_path = repo / ".git" / "hooks" / "pre-commit"
    assert hook_path.is_file() and os.access(hook_path, os.X_OK)

    # Stage a file with a lint violation (`import os`) -> real `git commit` MUST be blocked!
    (repo / "src" / "app" / "helper.py").write_text(
        "import os\n\n\n"
        "def clamp_positive(val: int) -> int:\n"
        "    if val < 0:\n"
        "        return 0\n"
        "    return val\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/app/helper.py")
    bad_commit = _git(repo, "commit", "-m", "bad lint commit", check=False)
    assert bad_commit.returncode != 0, f"pre-commit hook failed to block bad commit: {bad_commit}"

    # Fix lint violation -> real `git commit` succeeds!
    (repo / "src" / "app" / "helper.py").write_text(
        "def clamp_positive(val: int) -> int:\n"
        "    if val < 0:\n"
        "        return 0\n"
        "    return val + 0\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/app/helper.py")
    good_commit = _git(repo, "commit", "-m", "clean commit", check=False)
    assert good_commit.returncode == 0, (
        f"pre-commit blocked clean commit:\n{good_commit.stdout}\n{good_commit.stderr}"
    )

    # Unmanaged pre-commit hook refused without `--force`
    hook_path.write_text("#!/bin/sh\necho custom hook\n", encoding="utf-8")
    with pytest.raises(SyncError, match="unmanaged"):
        sync_harnesses(repo, targets=["git"])


# ---------------------------------------------------------------------------
# 5. `invaris guard --hook claude-pre-tool-use`
# ---------------------------------------------------------------------------


def test_claude_guard_blocks_protected_paths_and_allows_source_edits(tmp_path: Path) -> None:
    repo = _make_high_risk_repo(tmp_path)

    def _run_guard(payload: dict) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "invaris.cli",
                "guard",
                "--hook",
                "claude-pre-tool-use",
                "--repo",
                str(repo),
            ],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
        )

    # Edit targeting `.invaris/contract.toml` -> DENIED (rc=2 + permissionDecision=deny)
    r_deny_edit = _run_guard(
        {"tool_name": "Edit", "tool_input": {"file_path": str(repo / ".invaris" / "contract.toml")}}
    )
    assert r_deny_edit.returncode == 2
    decision = json.loads(r_deny_edit.stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"

    # Write targeting `pyproject.toml` -> DENIED
    r_deny_write = _run_guard({"tool_name": "Write", "tool_input": {"file_path": "pyproject.toml"}})
    assert r_deny_write.returncode == 2

    # Mutating Bash targeting `.invaris/contract.toml` -> DENIED
    r_deny_bash = _run_guard(
        {"tool_name": "Bash", "tool_input": {"command": "echo hacked > .invaris/contract.toml"}}
    )
    assert r_deny_bash.returncode == 2

    # Edit targeting normal source file `src/app/helper.py` -> ALLOWED (rc=0)
    r_allow_edit = _run_guard(
        {"tool_name": "Edit", "tool_input": {"file_path": str(repo / "src" / "app" / "helper.py")}}
    )
    assert r_allow_edit.returncode == 0

    # Read-only Bash inspecting contract -> ALLOWED (rc=0)
    r_allow_bash = _run_guard(
        {"tool_name": "Bash", "tool_input": {"command": "cat .invaris/contract.toml"}}
    )
    assert r_allow_bash.returncode == 0


# ---------------------------------------------------------------------------
# 6. Pure-stdlib JSON-RPC 2.0 stdio MCP server end-to-end subprocess test
# ---------------------------------------------------------------------------


def test_mcp_stdio_server_end_to_end_subprocess(tmp_path: Path) -> None:
    repo = _make_high_risk_repo(tmp_path)
    # Introduce the weak-test boundary bug `<` -> `<=` on high-risk `src/auth/retry.py`.
    (repo / "src" / "auth" / "retry.py").write_text(
        "def should_retry(attempts: int, max_retries: int) -> bool:\n"
        "    return attempts <= max_retries\n",
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        [sys.executable, "-m", "invaris.cli", "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    assert proc.stdin is not None and proc.stdout is not None

    def _send(obj: dict) -> None:
        proc.stdin.write(json.dumps(obj) + "\n")  # type: ignore[union-attr]
        proc.stdin.flush()  # type: ignore[union-attr]

    def _recv() -> dict:
        line = proc.stdout.readline()  # type: ignore[union-attr]
        assert line, "MCP server closed stdout unexpectedly"
        return json.loads(line)

    try:
        # 1. initialize
        _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            }
        )
        init_resp = _recv()
        assert init_resp["id"] == 1
        assert init_resp["result"]["serverInfo"]["name"] == "invaris"

        # 2. notifications/initialized (must produce NO response!)
        _send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

        # 3. tools/list -> verify exactly 3 tools with strict inputSchema & outputSchema
        _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        list_resp = _recv()
        assert list_resp["id"] == 2
        tools = list_resp["result"]["tools"]
        assert [t["name"] for t in tools] == ["verify_patch", "query_evidence", "get_roi_stats"]
        for t in tools:
            assert "inputSchema" in t and "outputSchema" in t
            assert t["inputSchema"]["additionalProperties"] is False

        # 4. tools/call -> verify_patch (catches surviving mutant on high-risk retry.py)
        _send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "verify_patch",
                    "arguments": {"repo_root": str(repo), "max_gate": 2},
                },
            }
        )
        vp_resp = _recv()
        assert vp_resp["id"] == 3 and vp_resp["result"]["isError"] is False
        vp = vp_resp["result"]["structuredContent"]
        assert vp["verdict"] == FAIL and vp["stopped_at_gate"] == 2
        mut_f = [f for f in vp["findings"] if f["kind"] == "surviving_mutant"]
        assert mut_f

        # 5. tools/call -> query_evidence (mutant_diff)
        _send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "query_evidence",
                    "arguments": {
                        "repo_root": str(repo),
                        "query_type": "mutant_diff",
                        "run_id": vp["run_id"],
                        "finding_id": mut_f[0]["id"],
                    },
                },
            }
        )
        md_resp = _recv()
        assert md_resp["id"] == 4 and md_resp["result"]["isError"] is False
        md = md_resp["result"]["structuredContent"]
        assert md["query_type"] == "mutant_diff"
        assert md["file_path"] == "src/auth/retry.py"
        assert "unified_diff" in md and "@@" in md["unified_diff"]

        # 6. tools/call -> query_evidence (raw_log_slice)
        _send(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "query_evidence",
                    "arguments": {
                        "repo_root": str(repo),
                        "query_type": "raw_log_slice",
                        "run_id": vp["run_id"],
                        "artifact": "gate2.mutation.log",
                        "start_line": 1,
                        "end_line": 10,
                    },
                },
            }
        )
        sl_resp = _recv()
        assert sl_resp["id"] == 5 and sl_resp["result"]["isError"] is False
        sl = sl_resp["result"]["structuredContent"]
        assert sl["query_type"] == "raw_log_slice" and sl["returned_lines"] >= 1

        # 7. tools/call -> get_roi_stats
        _send(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "get_roi_stats", "arguments": {"repo_root": str(repo)}},
            }
        )
        st_resp = _recv()
        assert st_resp["id"] == 6 and st_resp["result"]["isError"] is False
        st = st_resp["result"]["structuredContent"]
        assert st["total_runs"] >= 1
        assert st["findings_by_gate"].get("2", 0) >= 1

        proc.stdin.close()
        proc.wait(timeout=10)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_gate2_medium_advisory_budget_cap_and_untested_high_risk(tmp_path: Path) -> None:
    repo = _make_high_risk_repo(tmp_path)
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Medium-risk advisory mode (`mutate_medium = true`, `strict_medium_mutation = false`)
    # plus `max_mutants_per_run = 1` cap -> reports advisory gap + budget gap, still PASS.
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8")
        .replace("mutate_medium = false", "mutate_medium = true")
        .replace("max_mutants_per_run = 25", "max_mutants_per_run = 1"),
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris/contract.toml")
    _git(repo, "commit", "-m", "enable medium advisory mutation with cap 1")

    (repo / "src" / "app" / "helper.py").write_text(
        "def clamp_positive(val: int) -> int:\n"
        "    if val <= 0:\n"
        "        return 0\n"
        "    return val\n",
        encoding="utf-8",
    )
    p_med = verify_patch(repo, max_gate=2)
    assert p_med["verdict"] == PASS
    assert any("mutation_budget_reached" in g for g in p_med["gaps"])

    # High-risk file with ZERO impacted tests (with strict_diff_coverage=false so Gate 1 passes)
    # MUST NOT receive a false PASS in Gate 2!
    cpath.write_text(
        cpath.read_text(encoding="utf-8")
        .replace("strict_diff_coverage = true", "strict_diff_coverage = false")
        .replace("max_mutants_per_run = 1", "max_mutants_per_run = 10"),
        encoding="utf-8",
    )
    (repo / "src" / "auth" / "untested.py").write_text(
        "def is_admin(level: int) -> bool:\n    return level > 5\n",
        encoding="utf-8",
    )
    p_untested = verify_patch(repo, max_gate=2, allow_protected_edits=True)
    assert p_untested["verdict"] == FAIL
    assert any("no_impacted_tests_for_high_risk" in g for g in p_untested["gaps"])


def test_query_evidence_cli_and_path_traversal_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from invaris.evidence_db import EvidenceQueryError, query_evidence

    repo = _make_high_risk_repo(tmp_path)
    p = verify_patch(repo, max_gate=1)
    rc, runs_res = _run_cli_json(["query", "list_runs", "--repo", str(repo)], capsys)
    assert rc == 0 and runs_res["count"] == 1

    with pytest.raises(EvidenceQueryError, match="invalid artifact"):
        query_evidence(repo, "raw_log_slice", run_id=p["run_id"], artifact="../evidence.db")
