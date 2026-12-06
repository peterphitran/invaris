"""Publish workflow, self-dogfooding contract, and Milestone 6 runner plumbing tests."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from invaris.contract import init_repo, load_contract

REPO_ROOT = Path(__file__).resolve().parents[1]
PUBLISH_YML = REPO_ROOT / ".github" / "workflows" / "publish.yml"
RUN_M6_PATH = REPO_ROOT / "experiments" / "v1_m6" / "run_m6.py"

SIX_TOOLS = "Read,Edit,Write,Grep,Glob,Bash"


def _job_blocks(text: str) -> dict[str, str]:
    lines = text.splitlines()
    start = lines.index("jobs:")
    blocks: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in lines[start + 1 :]:
        header = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if header:
            current = blocks.setdefault(header.group(1), [])
        elif current is not None:
            current.append(line)
    return {name: "\n".join(body) for name, body in blocks.items()}


@pytest.fixture(scope="module")
def publish_text() -> str:
    return PUBLISH_YML.read_text(encoding="utf-8")


def test_publish_workflow_triggers_and_testpypi_default(publish_text: str) -> None:
    head = publish_text.split("jobs:")[0]
    assert re.search(r'push:\s*\n\s*tags: \["v\*"\]', head)
    assert "workflow_dispatch:" in head
    assert "target:" in head
    assert "type: choice" in head
    assert re.search(r"options:\s*\n\s*- testpypi\s*\n\s*- pypi", head)
    assert "default: testpypi" in head
    assert re.search(r"(?m)^permissions: \{\}\s*$", head)


def test_publish_workflow_has_strict_two_job_split(publish_text: str) -> None:
    jobs = _job_blocks(publish_text)
    assert list(jobs) == ["build", "publish"]
    build, publish = jobs["build"], jobs["publish"]

    assert re.search(r"permissions:\s*\n\s*contents: read", build)
    assert "id-token" not in build
    assert "needs:" not in build
    assert "environment:" not in build
    assert "uv build" in build
    assert "uv python install 3.11" in build
    assert "actions/upload-artifact@v4" in build
    assert "--no-deps dist/invaris-*.whl" in build
    assert "invaris --version" in build
    assert "invaris verify --help" in build
    assert 'assert reqs == [], f"unexpected runtime deps: {reqs}"' in build
    assert '"method": "initialize"' in build
    assert '"method": "tools/list"' in build

    assert re.search(r"(?m)^    needs: build\s*$", publish)
    assert re.search(r"permissions:\s*\n\s*id-token: write\s*(\n|$)", publish)
    assert "contents:" not in publish
    assert "actions/download-artifact@v4" in publish
    assert "uv build" not in publish
    assert "actions/checkout" not in publish


def test_publish_workflow_environments_and_trusted_publishing(publish_text: str) -> None:
    publish = _job_blocks(publish_text)["publish"]
    expr = "${{ github.event_name == 'workflow_dispatch' && inputs.target || 'pypi' }}"
    assert f"environment: {expr}" in publish

    commands = re.findall(r"run: (uv publish .*)", publish)
    assert len(commands) == 2
    testpypi = [c for c in commands if "--publish-url" in c]
    pypi = [c for c in commands if "--publish-url" not in c]
    assert len(testpypi) == 1 and len(pypi) == 1
    assert "--publish-url https://test.pypi.org/legacy/" in testpypi[0]
    for cmd in commands:
        assert "--trusted-publishing always" in cmd
        assert "--token" not in cmd
        assert "--password" not in cmd
    assert "inputs.target == 'testpypi'" in publish


def test_publish_workflow_has_no_stored_credentials(publish_text: str) -> None:
    assert "secrets." not in publish_text
    lowered = publish_text.lower()
    for needle in ("api_token", "api-token", "uv_publish_token", "uv_publish_password", "password"):
        assert needle not in lowered
    assert publish_text.count("id-token: write") == 1


def test_publish_workflow_has_no_ai_slop_punctuation(publish_text: str) -> None:
    for char in ("\u2014", "\u2013", "\u2192", "\u2018", "\u2019", "\u201c", "\u201d"):
        assert char not in publish_text


def test_repo_contract_loads_and_enables_tach_and_static_tools() -> None:
    contract = load_contract(REPO_ROOT)
    assert contract.project.name == "invaris"
    assert contract.tools.architecture == ("tach", "check", "--exact")
    assert contract.tools.lint is not None and contract.tools.lint[0] == "ruff"
    assert contract.tools.format == (
        "ruff",
        "format",
        "--check",
        "src",
        "tests",
        "experiments",
    )
    assert contract.tools.typecheck is not None
    assert contract.tools.typecheck[0] == "mypy"
    assert contract.tools.typecheck[-1] == "src/invaris/"
    for path in (".invaris/contract.toml", "tach.toml", "pyproject.toml"):
        assert path in contract.integrity.protected_paths


def test_repo_contract_risk_tiers_classify_invaris_paths() -> None:
    contract = load_contract(REPO_ROOT)
    assert contract.risk_tier_for("src/invaris/funnel.py") == "high"
    assert contract.risk_tier_for("src/invaris/gate2/runner.py") == "high"
    assert contract.risk_tier_for("src/invaris/cli.py") == "medium"
    assert contract.risk_tier_for("tests/test_v1_gate0.py") == "low"
    assert contract.risk_tier_for("docs/v1/SPEC.md") == "low"


def test_repo_gitignore_tracks_contract_and_ignores_local_evidence() -> None:
    def ignored(rel: str) -> bool:
        return _git(REPO_ROOT, "check-ignore", "-q", rel, check=False).returncode == 0

    assert not ignored(".invaris/contract.toml")
    assert ignored(".invaris/evidence.db")
    assert ignored(".invaris/evidence.db-wal")
    assert ignored(".invaris/runs/run_x/verdict.json")
    assert ignored(".invaris-m6-baseline/state.json")


def test_repo_contract_does_not_leak_into_init_templates(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "freshproj")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "freshproj"\nrequires-python = ">=3.10"\n', encoding="utf-8"
    )
    (repo / "tests").mkdir()
    init_repo(repo, scaffold_tach=False)

    generated = (repo / ".invaris" / "contract.toml").read_text(encoding="utf-8")
    shipped = (REPO_ROOT / ".invaris" / "contract.toml").read_text(encoding="utf-8")
    assert generated != shipped
    assert 'name = "freshproj"' in generated
    assert "--exact" not in generated
    assert "src/invaris" not in generated
    assert "experiments" not in generated
    fresh = load_contract(repo)
    assert fresh.tools.architecture is None
    assert fresh.risk_tiers.high == ()


@pytest.fixture(scope="module")
def m6() -> ModuleType:
    spec = importlib.util.spec_from_file_location("invaris_run_m6_test", RUN_M6_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_m6_runner_reuses_frozen_m5_corpus(m6: ModuleType) -> None:
    assert len(m6.m5.TASKS) == 11
    assert m6.m5.ORDERED_TASK_IDS[0] == "m5_werkzeug_01"
    assert m6.FROZEN_M51["hidden_pass"] == 11
    assert m6.FROZEN_M51["regressions"] == 0
    assert m6.FROZEN_M51["tracked_suppressions_net_new"] == 21
    assert m6.FROZEN_M51["billed_usd"] == pytest.approx(1.59457)


def test_m6_cli_parses_track_b_arms(m6: ModuleType) -> None:
    for arm in ("baseline", "invaris", "advisor", "combined"):
        args = m6.parse_args(
            [
                "run",
                "--track",
                "B",
                "--arm",
                arm,
                "--backend",
                "claude-code",
                "--advisor-model",
                "claude-opus-4-6",
                "--effort",
                "high",
                "--invaris-version-tag",
                "v1.4.0",
                "--dry-run",
            ]
        )
        assert args.arm == arm
        assert args.track == "B"
        assert args.model == "claude-sonnet-5-5"
        assert args.effort == "high"
        assert args.invaris_version_tag == "v1.4.0"
        assert args.advisor_model == "claude-opus-4-6"
    default = m6.parse_args(["plan", "--track", "B"])
    assert default.arm == "all"
    assert default.backend == "lor"
    assert default.model == "anthropic/claude-sonnet-5-5"
    assert default.effort == "medium"


def test_m6_cli_parses_track_a_ladder(m6: ModuleType) -> None:
    args = m6.parse_args(["plan", "--track", "A", "--ladder", "tiny,small,mid"])
    assert args.model == "tiny"
    assert m6.selected_arms(args) == ["baseline", "invaris"]
    m6.validate_args(args)

    # Explicit --model without --ladder is auto-accepted on Track A
    explicit_model = m6.parse_args(["plan", "--track", "A", "--model", "google/fern-0.1"])
    assert explicit_model.model == "google/fern-0.1"
    assert explicit_model.ladder == "google/fern-0.1"
    m6.validate_args(explicit_model)

    # Explicit --ladder still rejects a mismatched --model
    off_ladder = m6.parse_args(
        ["plan", "--track", "A", "--ladder", "tiny,small", "--model", "huge"]
    )
    with pytest.raises(SystemExit):
        m6.validate_args(off_ladder)

    advisor_in_a = m6.parse_args(
        ["plan", "--track", "A", "--arm", "advisor", "--backend", "claude-code"]
    )
    with pytest.raises(SystemExit):
        m6.validate_args(advisor_in_a)


def test_m6_validation_rejects_advisor_without_model_or_backend(m6: ModuleType) -> None:
    missing_model = m6.parse_args(
        ["plan", "--track", "B", "--arm", "advisor", "--backend", "claude-code"]
    )
    with pytest.raises(SystemExit):
        m6.validate_args(missing_model)
    wrong_backend = m6.parse_args(
        ["plan", "--track", "B", "--arm", "combined", "--advisor-model", "claude-opus-4-6"]
    )
    with pytest.raises(SystemExit):
        m6.validate_args(wrong_backend)


def test_m6_state_dir_defaults_and_overrides(m6: ModuleType, tmp_path: Path) -> None:
    for arm in m6.ARMS:
        assert m6.default_state_dir(arm, "B", "x").name == f".invaris-m6-{arm}"
    assert m6.default_state_dir("baseline", "A", "Sonnet 4.5").name == (
        ".invaris-m6-baseline-sonnet-4.5"
    )
    assert m6.resolve_state_dir(str(tmp_path), "invaris", "B", "x", 1) == tmp_path.resolve()
    assert m6.resolve_state_dir(str(tmp_path), "invaris", "B", "x", 4) == (
        tmp_path.resolve() / "invaris"
    )


@pytest.mark.parametrize(
    ("arm", "advisor"),
    [("baseline", None), ("invaris", None), ("advisor", "claude-opus-4-6"), ("combined", "m")],
)
def test_m6_claude_code_command_construction(m6: ModuleType, arm: str, advisor: str | None) -> None:
    cmd = m6.build_claude_code_command(
        "do the task", executor_model="claude-sonnet-5-5", advisor_model=advisor, max_turns=30
    )
    assert cmd[:5] == ["claude", "-p", "do the task", "--model", "claude-sonnet-5-5"]
    assert cmd[cmd.index("--output-format") + 1] == "json"
    assert "--no-session-persistence" in cmd
    assert cmd[cmd.index("--max-turns") + 1] == "30"
    assert cmd[cmd.index("--allowedTools") + 1] == SIX_TOOLS
    assert cmd[cmd.index("--tools") + 1] == SIX_TOOLS
    assert m6.CLAUDE_CODE_TOOLS == tuple(SIX_TOOLS.split(","))
    if m6.ARM_FLAGS[arm]["advisor"]:
        assert cmd[cmd.index("--advisor") + 1] == advisor
    else:
        assert "--advisor" not in cmd


def test_m6_plan_attaches_advisor_flag_only_to_advisor_arms(m6: ModuleType) -> None:
    args = m6.parse_args(
        [
            "plan",
            "--track",
            "B",
            "--backend",
            "claude-code",
            "--advisor-model",
            "claude-opus-4-6",
            "--tasks",
            "m5_starlette_01",
        ]
    )
    plan = m6.build_plan(args, {"tag": "t"})
    by_arm = {a["arm"]: a for a in plan["arms"]}
    assert set(by_arm) == {"baseline", "invaris", "advisor", "combined"}
    assert plan["total_runs"] == 4
    for arm, entry in by_arm.items():
        assert ("--advisor" in entry["command"]) == (arm in ("advisor", "combined"))
        assert entry["m5_arm"] == ("treatment" if arm in ("invaris", "combined") else "baseline")


def test_m6_lor_command_uses_configured_model_effort_and_six_tools(m6: ModuleType) -> None:
    cmd = m6.build_lor_command(
        model="vendor/model-x",
        effort="high",
        workspace="/w",
        title="M6 t (baseline)",
        prompt_file="/p.md",
    )
    assert cmd[:3] == ["lor", "session", "start"]
    assert cmd[cmd.index("--canonical-model-id") + 1] == "vendor/model-x"
    assert cmd[cmd.index("--effort") + 1] == "high"
    tools = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--tools"]
    assert tools == ["read", "edit", "write", "grep", "glob", "shell"]


def _executor_only_result() -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 61250,
        "duration_api_ms": 50100,
        "num_turns": 11,
        "result": "Done.",
        "session_id": "11111111-2222-3333-4444-555555555555",
        "total_cost_usd": 0.19,
        "usage": {
            "input_tokens": 30,
            "cache_creation_input_tokens": 20000,
            "cache_read_input_tokens": 300000,
            "output_tokens": 4800,
        },
        "modelUsage": {
            "claude-sonnet-5-5": {
                "inputTokens": 30,
                "outputTokens": 4800,
                "cacheReadInputTokens": 300000,
                "cacheCreationInputTokens": 20000,
                "costUSD": 0.19,
            }
        },
    }


def _advisor_result() -> dict:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "duration_ms": 90500,
        "num_turns": 14,
        "result": "Done with advice.",
        "session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "total_cost_usd": 0.50,
        "usage": {
            "input_tokens": 40,
            "cache_creation_input_tokens": 25000,
            "cache_read_input_tokens": 350000,
            "output_tokens": 5200,
            "iterations": [
                {"type": "message", "input_tokens": 40, "output_tokens": 2600},
                {
                    "type": "advisor_message",
                    "model": "claude-opus-4-6",
                    "input_tokens": 9000,
                    "output_tokens": 700,
                },
                {"type": "message", "input_tokens": 12, "output_tokens": 2600},
                {
                    "type": "advisor_message",
                    "model": "claude-opus-4-6",
                    "input_tokens": 11000,
                    "output_tokens": 500,
                },
            ],
        },
        "modelUsage": {
            "claude-sonnet-5-5": {"costUSD": 0.40},
            "claude-opus-4-6": {"costUSD": 0.10},
        },
    }


def test_parse_claude_code_result_without_advisor(m6: ModuleType) -> None:
    rec = m6.parse_claude_code_result(json.dumps(_executor_only_result()))
    assert rec["backend"] == "claude-code"
    assert rec["turns"] == 11
    assert rec["wall_clock_s"] == pytest.approx(61.25)
    assert rec["uncached_input_tokens"] == 30
    assert rec["cache_read_tokens"] == 300000
    assert rec["cache_write_tokens"] == 20000
    assert rec["input_tokens"] == 320030
    assert rec["output_tokens"] == 4800
    assert rec["billed_usd"] == pytest.approx(0.19)
    assert rec["executor_usd"] == pytest.approx(0.19)
    assert rec["advisor"]["calls"] == 0
    assert rec["advisor"]["usd"] == 0.0
    assert rec["advisor"]["usd_share"] == 0.0
    assert rec["advisor"]["usd_source"] == "none"
    assert rec["budget_starved"] is False
    assert rec["session_id"] == "11111111-2222-3333-4444-555555555555"


def test_parse_claude_code_result_with_advisor_usage(m6: ModuleType) -> None:
    rec = m6.parse_claude_code_result(
        _advisor_result(), executor_model="claude-sonnet-5-5", advisor_model="claude-opus-4-6"
    )
    adv = rec["advisor"]
    assert adv["calls"] == 2
    assert adv["uncached_input_tokens"] == 20000
    assert adv["output_tokens"] == 1200
    assert adv["usd"] == pytest.approx(0.10)
    assert adv["usd_share"] == pytest.approx(0.2)
    assert adv["usd_source"] == "model_usage"
    assert adv["models"] == ["claude-opus-4-6"]
    assert rec["executor_usd"] == pytest.approx(0.40)
    assert rec["billed_usd"] == pytest.approx(0.50)
    assert rec["uncached_input_tokens"] == 40
    assert rec["output_tokens"] == 5200


def test_parse_claude_code_result_prefers_iteration_cost_and_handles_event_lists(
    m6: ModuleType,
) -> None:
    payload = _advisor_result()
    for it in payload["usage"]["iterations"]:
        if it["type"] == "advisor_message":
            it["cost_usd"] = 0.03
    events = [{"type": "system", "subtype": "init"}, payload]
    rec = m6.parse_claude_code_result(events)
    assert rec["advisor"]["usd"] == pytest.approx(0.06)
    assert rec["advisor"]["usd_source"] == "iterations"
    assert rec["executor_usd"] == pytest.approx(0.44)


def test_parse_claude_code_result_same_model_advisor_is_not_separable(m6: ModuleType) -> None:
    payload = _advisor_result()
    payload["modelUsage"] = {"claude-opus-4-6": {"costUSD": 0.50}}
    rec = m6.parse_claude_code_result(
        payload, executor_model="claude-opus-4-6", advisor_model="claude-opus-4-6"
    )
    assert rec["advisor"]["calls"] == 2
    assert rec["advisor"]["usd"] == 0.0
    assert rec["advisor"]["usd_source"] == "none"
    assert rec["executor_usd"] == pytest.approx(0.50)


def test_parse_claude_code_result_flags_turn_cap_and_rejects_garbage(m6: ModuleType) -> None:
    capped = _executor_only_result()
    capped["subtype"] = "error_max_turns"
    capped["is_error"] = True
    rec = m6.parse_claude_code_result(capped)
    assert rec["hit_turn_cap"] is True
    assert rec["budget_starved"] is True
    with pytest.raises(ValueError):
        m6.parse_claude_code_result("not json")
    with pytest.raises(ValueError):
        m6.parse_claude_code_result([{"type": "system"}])


def _record(
    task: str,
    arm: str,
    *,
    hidden: bool = True,
    existing: bool = True,
    suppressions: int = 0,
    usd: float = 0.1,
    runs: list[dict] | None = None,
    starved: bool = False,
    final_calls: int | None = None,
    advisor_usd: float = 0.0,
    tautological: bool = False,
) -> dict:
    rec = {
        "task_id": task,
        "arm": arm,
        "model": "m",
        "hidden_acceptance_pass": hidden,
        "existing_suite_pass": existing,
        "offline_base_probe": {
            "status": "tautological_new_tests" if tautological else "discriminating"
        },
        "suppressions_added_total": suppressions,
        "suppressions_by_kind": {"type_ignore": suppressions} if suppressions else {},
        "turns": 10,
        "budget_starved": starved,
        "billed_usd": usd,
        "executor_usd": round(usd - advisor_usd, 6),
        "input_tokens": 1000,
        "uncached_input_tokens": 10,
        "cache_read_tokens": 900,
        "cache_write_tokens": 90,
        "output_tokens": 100,
        "advisor": {
            "calls": 1 if advisor_usd else 0,
            "uncached_input_tokens": 500 if advisor_usd else 0,
            "output_tokens": 50 if advisor_usd else 0,
            "usd": advisor_usd,
        },
        "invaris_runs": runs or [],
    }
    if final_calls is not None:
        rec["final_phase_calls"] = final_calls
    return rec


def test_compute_m6_scorecard_friction_pairing_and_frontier(m6: ModuleType) -> None:
    pass_g2 = [{"verdict": "PASS", "stopped_at_gate": 2}]
    iterate_only = [{"verdict": "PASS", "stopped_at_gate": 1}]
    g2_fail_starved = [
        {"verdict": "FAIL", "stopped_at_gate": 2},
        {"verdict": "FAIL", "stopped_at_gate": 2},
    ]
    stopped_on_fail = [{"verdict": "FAIL", "stopped_at_gate": 1}]
    records = [
        _record("t1", "baseline", suppressions=3, usd=0.5),
        _record("t2", "baseline", hidden=False, usd=0.5),
        _record("t3", "baseline", usd=0.5),
        _record("t4", "baseline", usd=0.5),
        _record("t1", "invaris", runs=pass_g2, usd=0.6),
        _record("t2", "invaris", runs=iterate_only, usd=0.6),
        _record("t3", "invaris", hidden=False, runs=g2_fail_starved, starved=True, usd=0.6),
        _record("t4", "invaris", runs=stopped_on_fail, usd=0.6, tautological=True),
        _record("t1", "advisor", usd=0.4, advisor_usd=0.1),
        _record("t2", "advisor", usd=0.4, advisor_usd=0.1),
    ]
    version = {"tag": "v1.4.0", "commit": "abc1234"}
    card = m6.compute_m6_scorecard(records, version=version)

    assert card["run_count"] == 10
    assert card["version"] == version

    base = card["arms"]["baseline@m"]
    assert base["runs"] == 4
    assert base["hidden_pass"] == 3
    assert base["tracked_suppressions_added"] == 3
    assert base["suppressions_by_kind"] == {"type_ignore": 3}

    inv = card["arms"]["invaris@m"]
    assert inv["hidden_pass"] == 3
    assert inv["escaped_bugs"] == 1
    assert inv["tautological_runs"] == 1
    assert inv["tautological_rate_pct"] == 25.0
    assert inv["executor"]["cache_read_tokens"] == 3600
    assert inv["executor"]["usd"] == pytest.approx(2.4)

    paired = card["paired_vs_baseline"]["invaris@m"]
    assert paired["paired_tasks"] == 4
    assert paired["only_treatment"] == 1
    assert paired["only_baseline"] == 1
    assert paired["both_pass"] == 2
    assert paired["both_fail"] == 0
    assert "baseline@m" not in card["paired_vs_baseline"]

    friction = card["friction"]["invaris@m"]
    assert friction["runs"] == 4
    assert friction["final_phase_skipped"] == 2
    assert friction["final_phase_skip_rate_pct"] == 50.0
    assert friction["premature_stops"] == 1
    assert friction["premature_stop_rate_pct"] == 25.0
    assert friction["gate2_failed_runs"] == 1
    assert friction["gate2_survivor_starved_runs"] == 1
    assert friction["gate2_survivor_starvation_rate_pct"] == 100.0
    assert "baseline@m" not in card["friction"]
    assert "advisor@m" not in card["friction"]

    adv = card["arms"]["advisor@m"]
    assert adv["advisor"]["calls"] == 2
    assert adv["advisor"]["usd"] == pytest.approx(0.2)
    assert adv["advisor"]["usd_share_pct"] == 25.0
    assert card["paired_vs_baseline"]["advisor@m"]["paired_tasks"] == 2

    rows = {f"{r['arm']}@{r['model']}": r for r in card["frontier_equivalence"]}
    assert rows["baseline@m"]["runs"] == 4
    assert rows["baseline@m"]["quality_matches_frozen"] is False
    assert rows["baseline@m"]["tracked_suppressions_delta_vs_frozen_net"] == 3 - 21
    assert card["frozen_reference"]["billed_usd"] == pytest.approx(1.59457)


def test_compute_m6_scorecard_prefers_explicit_final_phase_call_counts(m6: ModuleType) -> None:
    runs = [{"verdict": "PASS", "stopped_at_gate": 1}]
    records = [
        _record("t1", "invaris", runs=runs, final_calls=0),
        _record("t2", "invaris", runs=runs, final_calls=2),
    ]
    friction = m6.compute_m6_scorecard(records)["friction"]["invaris@m"]
    assert friction["final_phase_skipped"] == 1
    assert friction["final_phase_skip_rate_pct"] == 50.0


def test_compute_m6_scorecard_frontier_equivalence_full_corpus(m6: ModuleType) -> None:
    ids = m6.m5.ORDERED_TASK_IDS
    cheap = [_record(t, "combined", usd=0.12, advisor_usd=0.02) for t in ids]
    pricey = [_record(t, "invaris", usd=0.2) for t in ids]
    card = m6.compute_m6_scorecard(cheap + pricey)
    rows = {r["arm"]: r for r in card["frontier_equivalence"]}

    assert rows["combined"]["runs"] == 11
    assert rows["combined"]["hidden_pass_delta"] == 0
    assert rows["combined"]["regressions_delta"] == 0
    assert rows["combined"]["quality_matches_frozen"] is True
    assert rows["combined"]["billed_usd"] == pytest.approx(1.32)
    assert rows["combined"]["billed_usd_delta"] == pytest.approx(1.32 - 1.59457)
    assert rows["combined"]["advisor_usd_share_pct"] == pytest.approx(16.67, abs=0.01)
    assert rows["combined"]["frontier_equivalent_at_or_below_cost"] is True

    assert rows["invaris"]["quality_matches_frozen"] is True
    assert rows["invaris"]["frontier_equivalent_at_or_below_cost"] is False
    assert rows["invaris"]["billed_usd_ratio"] == pytest.approx(2.2 / 1.59457, abs=0.001)


def test_m6_version_metadata_records_commit_and_tag(m6: ModuleType, tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "vrepo")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "vrepo"\nversion = "9.9.9"\n', encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    untagged = m6.collect_version_metadata(repo_root=repo)
    assert untagged["commit"] == head
    assert untagged["commit_short"] == head[:7]
    assert untagged["tag"] == "untagged"
    assert untagged["package_version"] == "9.9.9"
    assert untagged["dirty"] is False
    assert untagged["differs_from_frozen_m51"] is True

    _git(repo, "tag", "v9.9.9")
    (repo / "scratch.txt").write_text("x", encoding="utf-8")
    tagged = m6.collect_version_metadata(repo_root=repo)
    assert tagged["tag"] == "v9.9.9"
    assert tagged["dirty"] is True

    explicit = m6.collect_version_metadata("v1.4.0-rc1", repo_root=repo)
    assert explicit["tag"] == "v1.4.0-rc1"
    assert explicit["frozen_m51_tag"] == "v1.2.0"


def test_m6_count_final_phase_calls_ignores_iterate_runs(m6: ModuleType) -> None:
    def shell_event(cmd: str) -> str:
        return json.dumps(
            {"event": {"tool_call": {"name": "shell", "arguments_json": {"command": cmd}}}}
        )

    lines = [
        shell_event(".venv/bin/invaris verify --phase iterate --json"),
        shell_event(".venv/bin/invaris verify --max-gate 1 --json"),
        shell_event(".venv/bin/invaris verify --phase final --json"),
        shell_event(".venv/bin/invaris verify --max-gate 2 --json"),
        shell_event(".venv/bin/pytest -q"),
        json.dumps({"event": {"tool_call": {"name": "read", "arguments_json": {}}}}),
    ]
    assert m6.count_final_phase_calls("\n".join(lines)) == 2


def test_m6_track_a_auto_accepts_explicit_model_without_ladder(m6: ModuleType) -> None:
    default_args = m6.parse_args(["plan", "--track", "A"])
    assert default_args.model == "haiku"
    assert default_args.ladder == "haiku,sonnet"
    m6.validate_args(default_args)

    explicit = m6.parse_args(
        ["plan", "--track", "A", "--model", "google/fern-0.1", "--tasks", "m5_attrs_03"]
    )
    m6.validate_args(explicit)
    plan = m6.build_plan(explicit, {"tag": "v1.5.0"})
    assert plan["model"] == "google/fern-0.1"
    assert plan["ladder"] == ["google/fern-0.1"]


def test_m5_ensure_mirror_repo_reclones_scrubbed_empty_skeleton(
    m6: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m5 = m6.m5
    hidden = tmp_path / "hidden"
    monkeypatch.setattr(m5, "HIDDEN_ROOT", hidden)
    task = m5.TASKS["m5_attrs_03"]

    # Simulate macOS /tmp scrubbing leaving an empty repo skeleton with no HEAD
    skeleton = hidden / "repos" / task.repo_slug
    (skeleton / ".git" / "objects").mkdir(parents=True)

    calls: list[list[str]] = []

    class _Done:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> _Done:
        calls.append(list(cmd))
        if cmd[:2] == ["git", "clone"]:
            target = Path(cmd[-1])
            (target / ".git").mkdir(parents=True, exist_ok=True)
            (target / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        return _Done()

    monkeypatch.setattr(m5, "_run", fake_run)
    result = m5._ensure_mirror_repo(task)
    assert result == skeleton
    assert any(c[:2] == ["git", "clone"] for c in calls)

    # Second call sees valid .git/HEAD and reuses the repo without cloning again
    calls.clear()
    m5._ensure_mirror_repo(task)
    assert not any(c[:2] == ["git", "clone"] for c in calls)

    # Bare mirror with top-level HEAD is also recognized as valid
    bare = tmp_path / "bare_repo"
    bare.mkdir()
    assert m5._is_valid_git_repo(bare) is False
    (bare / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert m5._is_valid_git_repo(bare) is True


def test_m6_reads_gate2_killed_survived_from_artifacts_and_aggregates_scorecard(
    m6: ModuleType, tmp_path: Path
) -> None:
    from invaris.evidence_db import EvidenceDB
    from invaris.verdict import Finding

    ws = tmp_path / "ws"
    ws.mkdir()
    with EvidenceDB(ws) as db:
        db.record_run(
            run_id="run_iter",
            base_sha="aaa",
            candidate_hash="h1",
            verdict="PASS",
            stopped_at_gate=1,
            max_gate=1,
            elapsed_ms=100,
            raw_bytes_suppressed=0,
            returned_tokens_est=10,
            cache_hits=0,
        )
        db.record_run(
            run_id="run_g2_fail",
            base_sha="aaa",
            candidate_hash="h2",
            verdict="FAIL",
            stopped_at_gate=2,
            max_gate=2,
            elapsed_ms=200,
            raw_bytes_suppressed=0,
            returned_tokens_est=20,
            cache_hits=0,
        )
        db.record_run(
            run_id="run_g2_pass",
            base_sha="aaa",
            candidate_hash="h3",
            verdict="PASS",
            stopped_at_gate=2,
            max_gate=2,
            elapsed_ms=250,
            raw_bytes_suppressed=0,
            returned_tokens_est=25,
            cache_hits=0,
        )
        db.record_findings(
            "run_g2_fail",
            [
                (
                    Finding(
                        gate=2,
                        kind="surviving_mutant",
                        attribution="patch_introduced",
                        location="src/a.py:10",
                        rule="if_cond_true",
                        summary="survived",
                        file_path="src/a.py",
                        line_no=10,
                    ),
                    "",
                )
            ],
        )

    # Write gate2.mutants.json for the two Gate 2 runs
    fail_dir = ws / ".invaris" / "runs" / "run_g2_fail"
    fail_dir.mkdir(parents=True)
    (fail_dir / "gate2.mutants.json").write_text(
        json.dumps([{"status": "killed"}, {"status": "survived"}]),
        encoding="utf-8",
    )
    pass_dir = ws / ".invaris" / "runs" / "run_g2_pass"
    pass_dir.mkdir(parents=True)
    (pass_dir / "gate2.mutants.json").write_text(
        json.dumps(
            [
                {"status": "killed"},
                {"status": "killed"},
                {"status": "killed"},
                {"status": "timeout"},
            ]
        ),
        encoding="utf-8",
    )

    stats, runs, final_g2 = m6.m5.collect_invaris_run_telemetry(ws)
    assert stats is not None
    assert len(runs) == 3
    assert runs[1]["gate2_mutants"] == {
        "total": 2,
        "killed": 1,
        "survived": 1,
        "timeout": 0,
        "unevaluated": 0,
        "error": 0,
    }
    assert final_g2 == {
        "run_id": "run_g2_pass",
        "verdict": "PASS",
        "total": 4,
        "killed": 3,
        "survived": 0,
        "timeout": 1,
        "unevaluated": 0,
        "error": 0,
        "source": "gate2.mutants.json",
    }

    # Verify records_from_state_dirs backfills gate2_final from disk artifacts when omitted
    state_dir = tmp_path / "state"
    rec = _record(
        "m5_attrs_03",
        "invaris",
        runs=[{"run_id": "run_g2_pass", "verdict": "PASS", "stopped_at_gate": 2}],
    )
    m6.save_state(
        state_dir,
        {
            "config": {"version": {"tag": "v1.5.0"}},
            "tasks": {"m5_attrs_03": {"workspace": str(ws)}},
            "runs": {"m5_attrs_03:invaris": {"record": rec}},
        },
    )
    loaded, _ver = m6.records_from_state_dirs([state_dir])
    assert loaded[0]["gate2_final"]["killed"] == 3
    assert loaded[0]["gate2_final"]["survived"] == 0
    card = m6.compute_m6_scorecard(loaded)
    friction = card["friction"]["invaris@m"]
    assert friction["gate2_final_runs_with_counts"] == 1
    assert friction["gate2_final_killed"] == 3
    assert friction["gate2_final_survived"] == 0

    # Fallback to evidence.db findings when gate2.mutants.json is absent
    (pass_dir / "gate2.mutants.json").unlink()
    (fail_dir / "gate2.mutants.json").unlink()
    _, runs_no_art, fallback_g2 = m6.m5.collect_invaris_run_telemetry(ws)
    assert runs_no_art[1]["gate2_mutants"] is None
    assert fallback_g2 is not None
    assert fallback_g2["source"] == "evidence_db"
    assert fallback_g2["run_id"] == "run_g2_pass"
    assert fallback_g2["survived"] == 0


def test_m6_claude_code_command_isolation_flags_follow_api_key(
    m6: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    oauth_cmd = m6.build_claude_code_command(
        "task", executor_model="claude-haiku-5-5", advisor_model="claude-opus-5-5", max_turns=20
    )
    assert "--verbose" in oauth_cmd
    assert "--safe-mode" in oauth_cmd
    assert "--bare" not in oauth_cmd

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    api_cmd = m6.build_claude_code_command(
        "task", executor_model="claude-haiku-5-5", advisor_model=None, max_turns=20
    )
    assert "--verbose" in api_cmd
    assert "--bare" in api_cmd
    assert "--safe-mode" not in api_cmd


def _claude_2_1_337_verbose_events() -> list[dict]:
    return [
        {
            "type": "system",
            "subtype": "init",
            "session_id": "00000000-1111-2222-3333-444444444444",
            "model": "claude-haiku-5-5",
            "permissionMode": "default",
            "claude_code_version": "2.1.337",
        },
        {
            "type": "assistant",
            "message": {
                "model": "claude-haiku-5-5",
                "id": "msg_turn1",
                "content": [
                    {
                        "type": "server_tool_use",
                        "id": "srvtoolu_adv_1",
                        "name": "advisor",
                        "input": {},
                    }
                ],
            },
        },
        {
            "type": "assistant",
            "message": {
                "model": "claude-haiku-5-5",
                "id": "msg_turn1",
                "content": [
                    {
                        "type": "advisor_tool_result",
                        "tool_use_id": "srvtoolu_adv_1",
                        "content": {"type": "advisor_redacted_result", "encrypted_content": "xxx"},
                    }
                ],
            },
        },
        {
            "type": "assistant",
            "message": {
                "model": "claude-haiku-5-5",
                "id": "msg_turn1",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_bash_1",
                        "name": "Bash",
                        "input": {"command": ".venv/bin/invaris verify --phase iterate --json"},
                    }
                ],
            },
        },
        {
            "type": "assistant",
            "message": {
                "model": "claude-haiku-5-5",
                "id": "msg_turn2",
                "content": [
                    {
                        "type": "server_tool_use",
                        "id": "srvtoolu_adv_2",
                        "name": "advisor",
                        "input": {},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_bash_2",
                        "name": "Bash",
                        "input": {"command": ".venv/bin/invaris verify --phase final --json"},
                    },
                ],
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "duration_ms": 12450,
            "num_turns": 3,
            "result": "Done.",
            "session_id": "00000000-1111-2222-3333-444444444444",
            "total_cost_usd": 0.123456,
            "permission_denials": [],
            "usage": {
                "input_tokens": 12,
                "cache_creation_input_tokens": 4200,
                "cache_read_input_tokens": 28000,
                "output_tokens": 350,
                "iterations": [
                    {
                        "type": "message",
                        "input_tokens": 4,
                        "output_tokens": 20,
                        "cache_read_input_tokens": 9000,
                        "cache_creation_input_tokens": 200,
                    }
                ],
            },
            "modelUsage": {
                "claude-haiku-5-5": {
                    "inputTokens": 12,
                    "outputTokens": 350,
                    "cacheReadInputTokens": 28000,
                    "cacheCreationInputTokens": 4200,
                    "costUSD": 0.003456,
                    "canonicalModel": "claude-haiku-5-5",
                    "provider": "firstParty",
                    "costBasis": "list",
                },
                "claude-opus-5-5": {
                    "inputTokens": 11000,
                    "outputTokens": 400,
                    "cacheReadInputTokens": 5000,
                    "cacheCreationInputTokens": 1000,
                    "costUSD": 0.07,
                    "canonicalModel": "claude-opus-5-5",
                    "provider": "firstParty",
                    "costBasis": "list",
                },
                "claude-opus-5-5[1m]": {
                    "inputTokens": 9000,
                    "outputTokens": 250,
                    "cacheReadInputTokens": 3000,
                    "cacheCreationInputTokens": 500,
                    "costUSD": 0.05,
                    "canonicalModel": "claude-opus-5-5",
                    "provider": "firstParty",
                    "costBasis": "list",
                },
            },
        },
    ]


def test_parse_claude_code_2_1_337_multiturn_verbose_and_ndjson(m6: ModuleType) -> None:
    events = _claude_2_1_337_verbose_events()
    for raw in (
        json.dumps(events),
        "\n".join(json.dumps(ev) for ev in events),
    ):
        rec = m6.parse_claude_code_result(raw, executor_model="haiku", advisor_model="opus")
        assert rec["turns"] == 3
        assert rec["permission_denials"] == 0
        assert rec["final_phase_calls"] == 1
        assert rec["uncached_input_tokens"] == 12
        assert rec["cache_read_tokens"] == 28000
        assert rec["cache_write_tokens"] == 4200
        assert rec["input_tokens"] == 32212
        assert rec["output_tokens"] == 350
        assert rec["billed_usd"] == pytest.approx(0.123456)
        assert rec["executor_usd"] == pytest.approx(0.003456)

        adv = rec["advisor"]
        assert adv["calls"] == 2
        assert adv["uncached_input_tokens"] == 20000
        assert adv["cache_read_tokens"] == 8000
        assert adv["cache_write_tokens"] == 1500
        assert adv["input_tokens"] == 29500
        assert adv["output_tokens"] == 650
        assert adv["usd"] == pytest.approx(0.12)
        assert adv["usd_source"] == "model_usage"
        assert adv["models"] == ["claude-opus-5-5"]

        assert sorted(rec["model_usage"]) == ["claude-haiku-5-5", "claude-opus-5-5"]
        assert rec["model_usage"]["claude-opus-5-5"]["cost_usd"] == pytest.approx(0.12)

    # Also resolves executor and advisor cleanly when model kwargs are omitted
    inferred = m6.parse_claude_code_result(events)
    assert inferred["advisor"]["calls"] == 2
    assert inferred["advisor"]["usd"] == pytest.approx(0.12)
    assert inferred["advisor"]["models"] == ["claude-opus-5-5"]


def test_parse_claude_code_advisor_configured_but_unused(m6: ModuleType) -> None:
    events = [
        {
            "type": "assistant",
            "message": {
                "model": "claude-haiku-5-5",
                "content": [{"type": "text", "text": "Done without advisor."}],
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "duration_ms": 2100,
            "num_turns": 1,
            "result": "Done without advisor.",
            "session_id": "55555555-6666-7777-8888-999999999999",
            "total_cost_usd": 0.0015,
            "permission_denials": [],
            "usage": {
                "input_tokens": 5,
                "cache_creation_input_tokens": 1000,
                "cache_read_input_tokens": 4000,
                "output_tokens": 40,
            },
            "modelUsage": {
                "claude-haiku-5-5:fast": {
                    "inputTokens": 5,
                    "outputTokens": 40,
                    "cacheReadInputTokens": 4000,
                    "cacheCreationInputTokens": 1000,
                    "costUSD": 0.0015,
                }
            },
        },
    ]
    rec = m6.parse_claude_code_result(
        events, executor_model="claude-haiku-5-5", advisor_model="claude-opus-5-5"
    )
    assert rec["advisor"]["calls"] == 0
    assert rec["advisor"]["usd"] == 0.0
    assert rec["advisor"]["input_tokens"] == 0
    assert rec["advisor"]["models"] == []
    assert list(rec["model_usage"]) == ["claude-haiku-5-5"]


def test_m6_cmd_run_propagates_circuit_breaker_across_arms(
    m6: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple[str, float]] = []

    def fake_run_arm(
        arm: str,
        args: object,
        version: dict,
        n_arms: int,
        *,
        prior_spent_usd: float | None = None,
    ) -> list[dict]:
        calls.append((arm, float(prior_spent_usd or 0.0)))
        if (prior_spent_usd or 0.0) >= 1.0:
            return []
        return [_record("m5_starlette_02", arm, usd=0.6)]

    monkeypatch.setattr(m6, "run_arm", fake_run_arm)
    args = m6.parse_args(
        [
            "run",
            "--track",
            "B",
            "--arm",
            "all",
            "--backend",
            "claude-code",
            "--model",
            "claude-haiku-5-5",
            "--advisor-model",
            "claude-opus-5-5",
            "--tasks",
            "m5_starlette_02",
            "--circuit-breaker-usd",
            "1.00",
        ]
    )
    assert m6.cmd_run(args) == 0
    assert calls == [
        ("baseline", 0.0),
        ("invaris", 0.6),
        ("advisor", 1.2),
        ("combined", 1.2),
    ]
    out = json.loads(capsys.readouterr().out)
    assert out["run_count"] == 2


def test_m6_claude_rate_limit_detection_and_halt(
    m6: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    allowed_events = [
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "rateLimitType": "five_hour",
                "overageStatus": "rejected",
            },
        },
        _executor_only_result(),
    ]
    assert (
        m6._detect_claude_rate_limit(
            stdout=json.dumps(allowed_events),
            stderr="",
            returncode=0,
            events=allowed_events,
            result_obj=allowed_events[-1],
        )
        is None
    )

    rejected_events = [
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "rejected",
                "rateLimitType": "five_hour",
                "resetsAt": 1796596200,
            },
        },
        {**_executor_only_result(), "is_error": True, "result": "You've hit your limit"},
    ]
    reason = m6._detect_claude_rate_limit(
        stdout=json.dumps(rejected_events),
        stderr="",
        returncode=1,
        events=rejected_events,
        result_obj=rejected_events[-1],
    )
    assert reason is not None and "status=rejected" in reason

    text_reason = m6._detect_claude_rate_limit(
        stdout="Error 429: rate limit exceeded",
        stderr="",
        returncode=1,
    )
    assert text_reason is not None and "429" in text_reason

    # Verify cmd_run halts without recording the rate-limited task or running remaining tasks/arms
    state_root = tmp_path / "trackb"
    executed: list[tuple[str, str]] = []

    def fake_prepare(task: Any, arm: str, state: dict, prompt_version: str) -> None:
        tid = str(task.task_id)
        state["tasks"][tid] = {
            "workspace": str(tmp_path / f"{tid}_{arm}"),
            "prompt": "",
            "hidden_patch": "",
        }

    def fake_execute(task_id: str, arm: str, args: object, state: dict) -> dict:
        executed.append((task_id, arm))
        if task_id == "m5_werkzeug_02":
            raise m6.ClaudeRateLimitError("rate_limit_event status=rejected")
        return _record(task_id, arm, usd=0.25)

    monkeypatch.setattr(m6, "prepare_task", fake_prepare)
    monkeypatch.setattr(m6, "execute_task", fake_execute)

    args = m6.parse_args(
        [
            "run",
            "--track",
            "B",
            "--arm",
            "all",
            "--backend",
            "claude-code",
            "--model",
            "claude-haiku-5-5",
            "--advisor-model",
            "claude-opus-5-5",
            "--tasks",
            "m5_werkzeug_01",
            "m5_werkzeug_02",
            "m5_werkzeug_03",
            "--state-dir",
            str(state_root),
            "--circuit-breaker-usd",
            "18.00",
        ]
    )
    assert m6.cmd_run(args) == 2
    assert executed == [("m5_werkzeug_01", "baseline"), ("m5_werkzeug_02", "baseline")]
    err = capsys.readouterr().err
    assert "HALTING on Claude rate limit" in err

    saved = m6.load_state(state_root / "baseline")
    assert list(saved["runs"]) == ["m5_werkzeug_01:baseline"]
    assert not (state_root / "invaris" / "state.json").exists()


def test_m6_batched_resume_preserves_state_avoids_double_count_and_expands_scorecard(
    m6: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "trackb"

    def fake_prepare(task: Any, arm: str, state: dict, prompt_version: str) -> None:
        tid = str(task.task_id)
        state["tasks"][tid] = {
            "workspace": str(tmp_path / f"{tid}_{arm}"),
            "prompt": "",
            "hidden_patch": "",
        }

    def fake_execute(task_id: str, arm: str, args: object, state: dict) -> dict:
        return _record(task_id, arm, usd=1.0)

    monkeypatch.setattr(m6, "prepare_task", fake_prepare)
    monkeypatch.setattr(m6, "execute_task", fake_execute)

    batch1 = m6.parse_args(
        [
            "run",
            "--track",
            "B",
            "--arm",
            "all",
            "--backend",
            "claude-code",
            "--model",
            "claude-haiku-5-5",
            "--advisor-model",
            "claude-opus-5-5",
            "--tasks",
            "m5_werkzeug_01",
            "--state-dir",
            str(state_root),
            "--prior-spent-usd",
            "0.0",
            "--circuit-breaker-usd",
            "8.50",
        ]
    )
    assert m6.cmd_run(batch1) == 0

    # Batch 2 passes cumulative $4.00 from Batch 1; circuit breaker is $8.50 so all 4 arms must run
    batch2 = m6.parse_args(
        [
            "run",
            "--track",
            "B",
            "--arm",
            "all",
            "--backend",
            "claude-code",
            "--model",
            "claude-haiku-5-5",
            "--advisor-model",
            "claude-opus-5-5",
            "--tasks",
            "m5_starlette_01",
            "--state-dir",
            str(state_root),
            "--prior-spent-usd",
            "4.00",
            "--circuit-breaker-usd",
            "8.50",
        ]
    )
    assert m6.cmd_run(batch2) == 0

    # Parent state dir expands all 4 arm subdirs and preserves both batches (8 records total)
    records, _ver = m6.records_from_state_dirs([state_root])
    assert len(records) == 8
    by_arm = {arm: [r["task_id"] for r in records if r["arm"] == arm] for arm in m6.ARMS}
    for arm in m6.ARMS:
        assert sorted(by_arm[arm]) == ["m5_starlette_01", "m5_werkzeug_01"]
