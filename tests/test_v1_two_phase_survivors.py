"""Unit and integration tests for two-phase Gate 1/2 scheduling and survivor batching."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from _helpers import run_cli_json as _run_cli_json
from invaris.ast_mutator import generate_mutants
from invaris.cli import main as cli_main
from invaris.contract import init_repo
from invaris.funnel import (
    MAX_INLINE_FINDINGS,
    MAX_INLINE_SURVIVING_MUTANTS,
    _select_inline_findings,
    resolve_max_gate,
    verify_patch,
)
from invaris.harness_sync import AGENTS_END, AGENTS_START, sync_harnesses
from invaris.mcp_server import TOOLS, handle_message
from invaris.verdict import FAIL, PASS, Finding


def _make_high_risk_repo(tmp_path: Path, name: str = "twophase") -> Path:
    repo = _init_git_repo(tmp_path, name)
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
        'def make_flags() -> dict[str, bool]:\n    return {"slots": True, "unsafe_hash": True}\n',
        encoding="utf-8",
    )
    (repo / "tests" / "test_rules.py").write_text(
        "from pkg.rules import make_flags\n\n\n"
        "def test_make_flags_keys() -> None:\n"
        "    flags = make_flags()\n"
        '    assert "slots" in flags and "unsafe_hash" in flags\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial baseline")

    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    ctext = cpath.read_text(encoding="utf-8")
    ctext = ctext.replace("high = []", 'high = ["src/pkg/**"]')
    ctext = ctext.replace(
        'typecheck = ["pyright", "--outputjson"]',
        'typecheck = ["mypy", "--output=json", "--no-error-summary", "src"]',
    )
    cpath.write_text(ctext, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "add invaris contract")
    return repo


# ---------------------------------------------------------------------------
# 1. resolve_max_gate & CLI --phase iterate|final
# ---------------------------------------------------------------------------


def test_resolve_max_gate_combinations_and_conflicts() -> None:
    assert resolve_max_gate() == 2
    assert resolve_max_gate(max_gate=0) == 0
    assert resolve_max_gate(max_gate=1) == 1
    assert resolve_max_gate(max_gate=2) == 2
    assert resolve_max_gate(phase="iterate") == 1
    assert resolve_max_gate(phase="final") == 2
    assert resolve_max_gate(max_gate=1, phase="iterate") == 1
    assert resolve_max_gate(max_gate=2, phase="final") == 2

    with pytest.raises(ValueError, match="conflicting"):
        resolve_max_gate(max_gate=2, phase="iterate")
    with pytest.raises(ValueError, match="conflicting"):
        resolve_max_gate(max_gate=1, phase="final")
    with pytest.raises(ValueError, match="phase"):
        resolve_max_gate(phase="unknown")
    with pytest.raises(ValueError, match="max_gate"):
        resolve_max_gate(max_gate=True)


def test_cli_verify_phase_iterate_and_final_with_next_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_high_risk_repo(tmp_path)
    # Seed impact map.
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Introduce 7+ surviving mutants across multiple lines on high-risk file, while tests pass.
    (repo / "src" / "pkg" / "rules.py").write_text(
        "def make_flags() -> dict[str, bool]:\n"
        "    return {\n"
        '        "slots": True,\n'
        '        "unsafe_hash": True,\n'
        '        "a": 1 == 1,\n'
        '        "b": 2 == 2,\n'
        '        "c": 3 == 3,\n'
        '        "d": 4 == 4,\n'
        "    }\n",
        encoding="utf-8",
    )

    # Phase 1 (iterate): runs Gate 0+1 only, PASSes, includes crisp next_step reminder for Gate 2.
    rc_iter, p_iter = _run_cli_json(
        ["verify", "--repo", str(repo), "--phase", "iterate", "--json"], capsys
    )
    assert rc_iter == 0
    assert p_iter["verdict"] == PASS
    assert p_iter["stopped_at_gate"] == 1
    assert "gate2_diff_mutation" not in p_iter["gates"]
    assert "next_step" in p_iter
    assert "Gate 2" in p_iter["next_step"]
    assert "--phase final" in p_iter["next_step"]

    # Non-JSON text mode also surfaces next_step when max_gate=1 passes.
    rc_txt = cli_main(["verify", "--repo", str(repo), "--max-gate", "1"])
    txt_out = capsys.readouterr().out
    assert rc_txt == 0
    assert "next_step:" in txt_out
    assert "--phase final" in txt_out

    # Conflicting --phase and --max-gate returns exit code 2 with clear stderr message.
    rc_bad = cli_main(
        ["verify", "--repo", str(repo), "--phase", "iterate", "--max-gate", "2", "--json"]
    )
    captured_bad = capsys.readouterr()
    assert rc_bad == 2
    assert "conflicting" in captured_bad.err

    # Phase 2 (final): runs Gate 2 and returns ALL (>5) surviving mutants inline for batching.
    rc_fin, p_fin = _run_cli_json(
        ["verify", "--repo", str(repo), "--phase", "final", "--json"], capsys
    )
    assert rc_fin == 1
    assert p_fin["verdict"] == FAIL
    assert p_fin["stopped_at_gate"] == 2
    mut_findings = [f for f in p_fin["findings"] if f["kind"] == "surviving_mutant"]
    assert len(mut_findings) > MAX_INLINE_FINDINGS
    assert not any("additional finding(s)" in g for g in p_fin["gaps"])
    assert "next_step" in p_fin
    assert "batched" in p_fin["next_step"]

    # Every boolean mutant includes unambiguous surrounding line context (key name + value).
    bool_findings = [f for f in mut_findings if f["rule"] == "bool_true_to_false"]
    summaries = "\n".join(f["summary"] for f in bool_findings)
    assert '"slots": True' in summaries and '"slots": False' in summaries
    assert '"unsafe_hash": True' in summaries and '"unsafe_hash": False' in summaries

    # Add one batched test killing all survivors -> final PASS omits next_step.
    (repo / "tests" / "test_rules.py").write_text(
        "from pkg.rules import make_flags\n\n\n"
        "def test_make_flags_keys() -> None:\n"
        "    flags = make_flags()\n"
        "    assert flags == {\n"
        '        "slots": True,\n'
        '        "unsafe_hash": True,\n'
        '        "a": True,\n'
        '        "b": True,\n'
        '        "c": True,\n'
        '        "d": True,\n'
        "    }\n",
        encoding="utf-8",
    )
    rc_pass, p_pass = _run_cli_json(
        ["verify", "--repo", str(repo), "--phase", "final", "--json"], capsys
    )
    assert rc_pass == 0
    assert p_pass["verdict"] == PASS
    assert p_pass["stopped_at_gate"] == 2
    assert "next_step" not in p_pass


# ---------------------------------------------------------------------------
# 2. MCP verify_patch phase parameter & schema
# ---------------------------------------------------------------------------


def test_mcp_verify_patch_phase_parameter_and_schema(tmp_path: Path) -> None:
    verify_tool = next(t for t in TOOLS if t["name"] == "verify_patch")
    assert "phase='iterate'" in verify_tool["description"]
    assert "batched" in verify_tool["description"]
    phase_prop = verify_tool["inputSchema"]["properties"]["phase"]
    assert phase_prop["enum"] == ["iterate", "final", "spec"]
    assert "next_step" in verify_tool["outputSchema"]["properties"]

    repo = _make_high_risk_repo(tmp_path, "mcp_two_phase")
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Modify prod file so Gate 2 would actually run in final phase.
    (repo / "src" / "pkg" / "rules.py").write_text(
        "def make_flags() -> dict[str, bool]:\n"
        '    return {"slots": True, "unsafe_hash": True, "strict": True}\n',
        encoding="utf-8",
    )

    resp_iter = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "verify_patch",
                "arguments": {"repo_root": str(repo), "phase": "iterate"},
            },
        }
    )
    assert resp_iter is not None and resp_iter["result"]["isError"] is False
    sc_iter = resp_iter["result"]["structuredContent"]
    assert sc_iter["verdict"] == PASS
    assert sc_iter["stopped_at_gate"] == 1
    assert "gate2_diff_mutation" not in sc_iter["gates"]
    assert "next_step" in sc_iter

    resp_final = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "verify_patch",
                "arguments": {"repo_root": str(repo), "phase": "final"},
            },
        }
    )
    assert resp_final is not None and resp_final["result"]["isError"] is False
    sc_final = resp_final["result"]["structuredContent"]
    assert sc_final["verdict"] == FAIL
    assert sc_final["stopped_at_gate"] == 2
    assert any(f["kind"] == "surviving_mutant" for f in sc_final["findings"])

    resp_conflict = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "verify_patch",
                "arguments": {"repo_root": str(repo), "phase": "iterate", "max_gate": 2},
            },
        }
    )
    assert resp_conflict is not None and resp_conflict["result"]["isError"] is True
    assert "conflicting" in resp_conflict["result"]["content"][0]["text"]


# ---------------------------------------------------------------------------
# 3. harness_sync two-phase contract across AGENTS.md, CLAUDE.md, Cursor
# ---------------------------------------------------------------------------


def test_harness_sync_two_phase_instructions_and_claude_md(tmp_path: Path) -> None:
    repo = _make_high_risk_repo(tmp_path, "sync_two_phase")
    (repo / "CLAUDE.md").write_text("# Project Guide\n\nExisting Claude notes.\n", encoding="utf-8")
    (repo / ".cursor").mkdir()

    res = sync_harnesses(repo)
    assert res["in_sync"] is True
    assert {"git", "agents-md", "claude-md", "cursor"} <= set(res["targets"])

    for fname in ("AGENTS.md", "CLAUDE.md"):
        text = (repo / fname).read_text(encoding="utf-8")
        assert AGENTS_START in text and AGENTS_END in text
        block = text[text.index(AGENTS_START) : text.index(AGENTS_END) + len(AGENTS_END)]
        assert len(block.splitlines()) <= 8
        assert "--phase iterate" in block and "--max-gate 1" in block
        assert "--phase final" in block and "--max-gate 2" in block
        assert "batched" in block

    assert "Existing Claude notes." in (repo / "CLAUDE.md").read_text(encoding="utf-8")

    cursor_txt = (repo / ".cursor" / "rules" / "invaris.mdc").read_text(encoding="utf-8")
    assert "--phase iterate" in cursor_txt and "--max-gate 1" in cursor_txt
    assert "--phase final" in cursor_txt and "--max-gate 2" in cursor_txt
    assert "batched" in cursor_txt

    chk = sync_harnesses(repo, check=True)
    assert chk["in_sync"] is True


# ---------------------------------------------------------------------------
# 4. AST bool line context & inline survivor cap prioritization
# ---------------------------------------------------------------------------


def test_bool_mutants_on_same_line_have_distinct_ids_and_context() -> None:
    src = "@attrs(repr=False, slots=True, unsafe_hash=True)\nclass V:\n    pass\n"
    muts = generate_mutants(src, "src/attr/validators.py", {1})
    true_muts = [m for m in muts if m.operator == "bool_true_to_false"]
    assert len(true_muts) == 2
    assert len({m.mutant_id for m in true_muts}) == 2
    mut_snips = {m.mutated_snippet for m in true_muts}
    assert "@attrs(repr=False, slots=False, unsafe_hash=True)" in mut_snips
    assert "@attrs(repr=False, slots=True, unsafe_hash=False)" in mut_snips


def test_select_inline_findings_prioritizes_distinct_survivor_lines_and_caps_non_mutants() -> None:
    non_muts = [
        (
            Finding(
                gate=0,
                kind="lint",
                attribution="patch_introduced",
                location=f"src/a.py:{i}",
                rule="F401",
                summary=f"unused {i}",
            ),
            "",
        )
        for i in range(1, 9)
    ]
    # 30 surviving mutants: 3 per line on lines 1..5 (15), plus 1 per line on lines 6..20 (15).
    muts: list[tuple[Finding, str]] = []
    for ln in range(1, 6):
        for k in range(3):
            muts.append(
                (
                    Finding(
                        gate=2,
                        kind="surviving_mutant",
                        attribution="patch_introduced",
                        location=f"src/b.py:{ln}",
                        rule=f"op_{k}",
                        summary=f"mut {ln}_{k}",
                    ),
                    "",
                )
            )
    for ln in range(6, 21):
        muts.append(
            (
                Finding(
                    gate=2,
                    kind="surviving_mutant",
                    attribution="patch_introduced",
                    location=f"src/b.py:{ln}",
                    rule="op_single",
                    summary=f"mut {ln}",
                ),
                "",
            )
        )

    selected = _select_inline_findings([*non_muts, *muts])
    sel_lint = [f for f, _ in selected if f.kind == "lint"]
    sel_muts = [f for f, _ in selected if f.kind == "surviving_mutant"]
    assert len(sel_lint) == MAX_INLINE_FINDINGS
    assert len(sel_muts) == MAX_INLINE_SURVIVING_MUTANTS
    # All 20 distinct mutant lines must be represented!
    assert {f.line_no for f in sel_muts} == set(range(1, 21))


# ---------------------------------------------------------------------------
# 5. M5.1 harness helpers (TMPDIR=/tmp on macOS and two-phase prompt template)
# ---------------------------------------------------------------------------


def test_m5_harness_eval_env_and_m51_two_phase_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    script_path = Path(__file__).resolve().parents[1] / "experiments" / "v1_m5" / "run_m5.py"
    spec = importlib.util.spec_from_file_location("invaris_run_m5_test", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    monkeypatch.setattr(mod.sys, "platform", "darwin")
    env_mac = mod._eval_subprocess_env({"PATH": "/usr/bin", "TMPDIR": "/var/folders/very/long"})
    assert env_mac["TMPDIR"] == "/tmp"

    monkeypatch.setattr(mod.sys, "platform", "linux")
    env_lin = mod._eval_subprocess_env({"PATH": "/usr/bin", "TMPDIR": "/custom/tmp"})
    assert env_lin["TMPDIR"] == "/custom/tmp"

    task = mod.TASKS["m5_starlette_03"]
    p_m5 = mod._render_prompt(task, "treatment", Path("/tmp/ws"), treatment_prompt_version="m5")
    assert "--max-gate 2 --json" in p_m5
    assert "--phase iterate" not in p_m5

    p_m51 = mod._render_prompt(task, "treatment", Path("/tmp/ws"), treatment_prompt_version="m5.1")
    assert "--phase iterate --json" in p_m51 and "--max-gate 1" in p_m51
    assert "--phase final --json" in p_m51 and "--max-gate 2" in p_m51
    assert "batched" in p_m51

    parser = mod.build_parser()
    args_tp = parser.parse_args(["prepare", "--task", "m5_starlette_03", "--two-phase"])
    assert mod._resolve_treatment_prompt_version(args_tp) == "m5.1"
    args_def = parser.parse_args(["prepare", "--task", "m5_starlette_03"])
    assert mod._resolve_treatment_prompt_version(args_def) == "m5"
