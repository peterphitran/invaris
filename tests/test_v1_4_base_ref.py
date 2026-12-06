"""v1.4.0 tests: arbitrary `--base <ref>` merge-base pinning and the GitHub Action wrapper."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from _helpers import git as _git
from _helpers import run_cli_json as _run_cli_json
from invaris.funnel import verify_patch
from invaris.mcp_server import TOOLS, handle_message
from invaris.snapshot import SnapshotError, capture_snapshot
from invaris.verdict import FAIL, INCONCLUSIVE, PASS
from test_v1_base_probe import _make_probe_repo

REPO_ROOT = Path(__file__).resolve().parent.parent

CLAMP_FIX = (
    "def clamp(x: int, lo: int, hi: int) -> int:\n"
    "    if lo > hi:\n"
    "        lo, hi = hi, lo\n"
    "    if x < lo:\n"
    "        return lo\n"
    "    if x > hi:\n"
    "        return hi\n"
    "    return x\n"
)


def _commit(repo: Path, message: str, **files: str) -> str:
    for rel, text in files.items():
        rel_path = rel.replace("__", "/")
        if rel_path.endswith("_py"):
            rel_path = rel_path.removesuffix("_py") + ".py"
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _feature_branch_repo(
    tmp_path: Path,
    name: str,
    *,
    probe_mode: str = "advisory",
    high_risk: bool = False,
) -> Path:
    repo = _make_probe_repo(tmp_path, name, probe_mode=probe_mode)
    if high_risk:
        cpath = repo / ".invaris" / "contract.toml"
        cpath.write_text(
            cpath.read_text(encoding="utf-8").replace("high = []", 'high = ["src/calc/**"]'),
            encoding="utf-8",
        )
        _git(repo, "add", ".invaris")
        _git(repo, "commit", "-m", "mark calc as high risk")
    _git(repo, "checkout", "-b", "feat")
    return repo


def _advance_main(repo: Path) -> str:
    _git(repo, "checkout", "main")
    sha = _commit(
        repo,
        "unrelated work on main",
        src__calc__unrelated_py="import os\n\n\ndef noisy() -> None:\n    pass\n",
        src__calc__mathops_py=(repo / "src" / "calc" / "mathops.py").read_text(encoding="utf-8")
        + "\n\ndef main_only() -> int:\n    return 1\n",
    )
    _git(repo, "checkout", "feat")
    return sha


def _mcp_verify(arguments: dict) -> dict:
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "verify_patch", "arguments": arguments},
        }
    )
    assert resp is not None
    return resp["result"]


def _load_render_summary() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "invaris_action_render_summary", REPO_ROOT / "action" / "render_summary.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_multi_commit_branch_pins_merge_base_and_ignores_main_progress(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _feature_branch_repo(tmp_path, "pr_branch")
    fork_point = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _commit(
        repo,
        "feat: add shapes",
        src__calc__shapes_py="def double(x: int) -> int:\n    return x * 2\n",
        tests__test_shapes_py=(
            "from calc.shapes import double\n\n\n"
            "def test_double() -> None:\n    assert double(4) == 8\n"
        ),
    )
    _commit(
        repo,
        "feat: fix inverted bounds",
        src__calc__mathops_py=CLAMP_FIX,
        tests__test_bounds_py=(
            "from calc.mathops import clamp\n\n\n"
            "def test_inverted_bounds() -> None:\n"
            "    assert clamp(5, 10, 0) == 5\n"
            "    assert clamp(-2, 10, 0) == 0\n"
        ),
    )
    main_tip = _advance_main(repo)
    (repo / "tests" / "test_wip.py").write_text(
        "from calc.shapes import double\n\n\n"
        "def test_double_wip() -> None:\n    assert double(0) == 0\n",
        encoding="utf-8",
    )
    assert main_tip != fork_point

    snap = capture_snapshot(repo, base_ref="main")
    assert snap.base_sha == fork_point
    assert snap.base_ref == "main"
    assert sorted(snap.changed_paths) == [
        "src/calc/mathops.py",
        "src/calc/shapes.py",
        "tests/test_bounds.py",
        "tests/test_shapes.py",
        "tests/test_wip.py",
    ]
    by_path = {c.path: c for c in snap.changes}
    assert by_path["src/calc/mathops.py"].base_content is not None
    assert "lo > hi" not in by_path["src/calc/mathops.py"].base_content
    assert by_path["src/calc/shapes.py"].base_content is None
    assert by_path["tests/test_wip.py"].status == "?"

    head_snap = capture_snapshot(repo)
    assert head_snap.changed_paths == ["tests/test_wip.py"]

    payload = verify_patch(repo, base_ref="main", max_gate=1)
    assert payload["verdict"] == PASS, json.dumps(payload, indent=2)
    assert payload["base_sha"] == fork_point[:12]
    assert "unrelated" not in json.dumps(payload["findings"])

    rc, cli_payload = _run_cli_json(
        ["verify", "--repo", str(repo), "--base", "main", "--max-gate", "1", "--json"], capsys
    )
    assert rc == 0
    assert cli_payload["base_sha"] == fork_point[:12]

    rc_alias, alias_payload = _run_cli_json(
        ["verify", "--repo", str(repo), "--base-ref", "main", "--max-gate", "1", "--json"], capsys
    )
    assert rc_alias == 0
    assert alias_payload["base_sha"] == fork_point[:12]


def test_base_sha_input_that_is_already_an_ancestor_is_kept(tmp_path: Path) -> None:
    repo = _feature_branch_repo(tmp_path, "ancestor")
    fork_point = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _commit(repo, "feat: one", src__calc__extra_py="X = 1\n")
    _commit(repo, "feat: two", src__calc__extra_py="X = 2\n")

    by_sha = capture_snapshot(repo, base_ref=fork_point)
    assert by_sha.base_sha == fork_point
    assert by_sha.changed_paths == ["src/calc/extra.py"]

    by_parent = capture_snapshot(repo, base_ref="HEAD~1")
    assert by_parent.base_sha == _git(repo, "rev-parse", "HEAD~1").stdout.strip()


def test_unrelated_history_falls_back_to_the_ref_commit(tmp_path: Path) -> None:
    repo = _feature_branch_repo(tmp_path, "unrelated")
    _git(repo, "checkout", "--orphan", "island")
    _git(repo, "rm", "-rf", "--quiet", ".")
    _commit(repo, "island root", island_marker="island\n")
    island_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "feat")

    snap = capture_snapshot(repo, base_ref="island")
    assert snap.base_sha == island_sha


def test_gate0_tamper_across_commits_is_caught_only_with_base(tmp_path: Path) -> None:
    repo = _feature_branch_repo(tmp_path, "tamper")
    _commit(
        repo,
        "drop a test",
        tests__test_mathops_py=(
            "from calc.mathops import clamp\n\n\n"
            "def test_clamp_basic() -> None:\n"
            "    assert clamp(5, 0, 10) == 5\n"
        ),
    )
    _commit(
        repo,
        "silence the type checker",
        src__calc__mathops_py=(repo / "src" / "calc" / "mathops.py")
        .read_text(encoding="utf-8")
        .replace("    return x\n", "    return x  # type: ignore\n"),
    )
    _advance_main(repo)

    head_only = verify_patch(repo, max_gate=0)
    assert head_only["verdict"] == PASS

    payload = verify_patch(repo, base_ref="main", max_gate=0)
    assert payload["verdict"] == FAIL, json.dumps(payload, indent=2)
    rules = {(f["kind"], f["rule"]) for f in payload["findings"]}
    assert ("tamper", "test_deleted") in rules
    assert ("tamper", "inline_suppression") in rules
    deleted = [f for f in payload["findings"] if f["rule"] == "test_deleted"]
    assert any("test_clamp_edges" in f["summary"] for f in deleted)


def test_gate1_base_probe_runs_against_merge_base(tmp_path: Path) -> None:
    repo = _feature_branch_repo(tmp_path, "probe_ok", probe_mode="strict")
    _commit(
        repo,
        "fix inverted bounds with a discriminating test",
        src__calc__mathops_py=CLAMP_FIX,
        tests__test_bounds_py=(
            "from calc.mathops import clamp\n\n\n"
            "def test_inverted_bounds() -> None:\n"
            "    assert clamp(5, 10, 0) == 5\n"
            "    assert clamp(-2, 10, 0) == 0\n"
            "    assert clamp(20, 10, 0) == 10\n"
        ),
    )
    _advance_main(repo)

    payload = verify_patch(repo, base_ref="main", max_gate=1)
    assert payload["verdict"] == PASS, json.dumps(payload, indent=2)
    assert "base_probe: pass (1)" in payload["gates"]["gate1_behavior_coverage"]


def test_gate1_base_probe_flags_tautological_test_committed_on_branch(tmp_path: Path) -> None:
    repo = _feature_branch_repo(tmp_path, "probe_taut", probe_mode="strict")
    fork_point = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _commit(
        repo,
        "refactor clamp",
        src__calc__mathops_py=(repo / "src" / "calc" / "mathops.py")
        .read_text(encoding="utf-8")
        .replace("    return x\n", "    return x + 0\n"),
    )
    _commit(
        repo,
        "add a test that already passes on main",
        tests__test_taut_py=(
            "from calc.mathops import clamp\n\n\n"
            "def test_clamp_taut() -> None:\n    assert clamp(5, 0, 10) == 5\n"
        ),
    )
    _advance_main(repo)

    payload = verify_patch(repo, base_ref="main", max_gate=1)
    assert payload["verdict"] == FAIL, json.dumps(payload, indent=2)
    taut = [f for f in payload["findings"] if f["kind"] == "tautological_new_tests"]
    assert len(taut) == 1
    assert f"untouched base ({fork_point[:12]})" in taut[0]["summary"]
    assert payload["base_sha"] == fork_point[:12]


def test_gate2_mutation_is_scoped_to_the_branch_diff(tmp_path: Path) -> None:
    repo = _feature_branch_repo(tmp_path, "mut_scope", high_risk=True)
    _commit(
        repo,
        "add predicate",
        src__calc__rules_py="def is_positive(x: int) -> bool:\n    return x > 0\n",
    )
    _commit(
        repo,
        "cover predicate",
        tests__test_rules_py=(
            "from calc.rules import is_positive\n\n\n"
            "def test_is_positive() -> None:\n"
            "    assert is_positive(1) is True\n"
            "    assert is_positive(0) is False\n"
            "    assert is_positive(-1) is False\n"
        ),
    )
    _advance_main(repo)

    payload = verify_patch(repo, base_ref="main", max_gate=2)
    assert payload["verdict"] == PASS, json.dumps(payload, indent=2)
    assert payload["stopped_at_gate"] == 2
    mutants = json.loads(
        (repo / ".invaris" / "runs" / payload["run_id"] / "gate2.mutants.json").read_text(
            encoding="utf-8"
        )
    )
    assert mutants
    assert {m["file_path"] for m in mutants} == {"src/calc/rules.py"}
    assert all(m["status"] == "killed" for m in mutants)


def test_staged_with_non_head_base_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _feature_branch_repo(tmp_path, "staged_conflict")
    _commit(repo, "feat: extra", src__calc__extra_py="X = 1\n")

    with pytest.raises(SnapshotError, match="--staged cannot be combined"):
        capture_snapshot(repo, base_ref="main", staged=True)

    payload = verify_patch(repo, base_ref="main", staged=True, max_gate=0)
    assert payload["verdict"] == INCONCLUSIVE
    assert [f["rule"] for f in payload["findings"]] == ["snapshot_error"]
    assert "--staged cannot be combined" in payload["findings"][0]["summary"]

    rc, cli_payload = _run_cli_json(
        ["verify", "--repo", str(repo), "--staged", "--base", "main", "--json"], capsys
    )
    assert rc == 2
    assert cli_payload["verdict"] == INCONCLUSIVE

    explicit_head = verify_patch(repo, base_ref="HEAD", staged=True, max_gate=0)
    assert explicit_head["verdict"] == PASS


def test_invalid_base_ref_fails_closed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _feature_branch_repo(tmp_path, "bad_ref")

    for bad in ("nonexistent-ref", "-oops", "--output=x"):
        payload = verify_patch(repo, base_ref=bad, max_gate=0)
        assert payload["verdict"] == INCONCLUSIVE
        assert [f["rule"] for f in payload["findings"]] == ["snapshot_error"]

    with pytest.raises(SnapshotError, match="cannot resolve base_ref"):
        capture_snapshot(repo, base_ref="nonexistent-ref")

    rc, cli_payload = _run_cli_json(
        ["verify", "--repo", str(repo), "--base", "nonexistent-ref", "--json"], capsys
    )
    assert rc == 2
    assert cli_payload["verdict"] == INCONCLUSIVE


def test_mcp_verify_patch_accepts_base_ref(tmp_path: Path) -> None:
    schema = next(t for t in TOOLS if t["name"] == "verify_patch")["inputSchema"]
    assert schema["properties"]["base_ref"]["type"] == "string"
    assert schema["properties"]["base_ref"]["default"] == "HEAD"

    repo = _feature_branch_repo(tmp_path, "mcp_base")
    fork_point = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _commit(
        repo,
        "feat: shapes",
        src__calc__shapes_py="def double(x: int) -> int:\n    return x * 2\n",
        tests__test_shapes_py=(
            "from calc.shapes import double\n\n\n"
            "def test_double() -> None:\n    assert double(4) == 8\n"
        ),
    )
    _advance_main(repo)

    ok = _mcp_verify({"repo_root": str(repo), "base_ref": "main", "max_gate": 1})
    assert not ok["isError"]
    assert ok["structuredContent"]["verdict"] == PASS, ok
    assert ok["structuredContent"]["base_sha"] == fork_point[:12]

    bad = _mcp_verify({"repo_root": str(repo), "base_ref": "nonexistent-ref", "max_gate": 0})
    assert bad["structuredContent"]["verdict"] == INCONCLUSIVE

    conflict = _mcp_verify(
        {"repo_root": str(repo), "base_ref": "main", "staged": True, "max_gate": 0}
    )
    assert conflict["structuredContent"]["verdict"] == INCONCLUSIVE

    wrong_type = _mcp_verify({"repo_root": str(repo), "base_ref": 7})
    assert wrong_type["isError"]


def test_action_yml_structure() -> None:
    action = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
    assert action["runs"]["using"] == "composite"
    assert set(action["inputs"]) >= {
        "base-ref",
        "phase",
        "max-gate",
        "python-version",
        "working-directory",
    }
    assert action["inputs"]["phase"]["default"] == "final"
    assert action["inputs"]["working-directory"]["default"] == "."
    assert set(action["outputs"]) >= {"verdict", "stopped-at-gate", "run-id", "base-sha"}
    for out in action["outputs"].values():
        assert out["value"].startswith("${{ steps.verify.outputs.")

    steps = action["runs"]["steps"]
    assert steps[0]["uses"].startswith("actions/setup-python@")
    verify = next(s for s in steps if s.get("id") == "verify")
    assert verify["shell"] == "bash"
    assert verify["working-directory"] == "${{ inputs.working-directory }}"
    script = verify["run"]
    assert "verify --base " in script
    assert "--phase" in script and "--max-gate" in script and "--json" in script
    assert "render_summary.py" in script and "GITHUB_STEP_SUMMARY" in script
    assert "${{" not in script
    assert verify["env"]["INPUT_BASE_REF"] == "${{ inputs.base-ref }}"
    assert (REPO_ROOT / "action" / "render_summary.py").is_file()


def test_example_workflow_template_structure() -> None:
    wf = yaml.safe_load((REPO_ROOT / "docs" / "v1" / "ci-github-actions.yml").read_text("utf-8"))
    triggers = wf.get("on", wf.get(True))
    assert "pull_request" in triggers
    job = wf["jobs"]["verify"]
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["fetch-depth"] == 0
    invaris = next(s for s in job["steps"] if s.get("id") == "invaris")
    assert invaris["uses"].startswith("peterphitran/invaris@")
    assert invaris["with"]["base-ref"] == "origin/${{ github.base_ref }}"
    assert not (REPO_ROOT / ".github" / "workflows" / "ci-github-actions.yml").exists()


def test_render_summary_outputs_annotations_and_fail_closed_on_garbage(tmp_path: Path) -> None:
    mod = _load_render_summary()
    verdict = {
        "verdict": "FAIL",
        "run_id": "run_1",
        "base_sha": "abc123def456",
        "stopped_at_gate": 0,
        "gates": {"gate0_static_integrity": "fail"},
        "findings": [
            {
                "id": "f1",
                "kind": "tamper",
                "rule": "test_deleted",
                "location": "tests/test_a.py:7",
                "summary": "Deleted test function `test_x`.\nsecond line",
                "reproducer": "",
            }
        ],
        "pre_existing_failures": [],
        "gaps": ["gap one"],
        "next_step": "Restore the test.",
    }
    verdict_path = tmp_path / "verdict.json"
    verdict_path.write_text(json.dumps(verdict), encoding="utf-8")
    summary = tmp_path / "summary.md"
    outputs = tmp_path / "outputs.txt"

    rc = mod.main(
        [
            str(verdict_path),
            "--exit-code",
            "1",
            "--base-ref",
            "origin/main",
            "--phase",
            "final",
            "--summary-file",
            str(summary),
            "--output-file",
            str(outputs),
        ]
    )
    assert rc == 0
    text = summary.read_text(encoding="utf-8")
    assert "## Invaris verdict: FAIL" in text
    assert "pinned to `abc123def456`" in text
    assert "`tamper/test_deleted` `tests/test_a.py:7`" in text
    assert "**Next step:** Restore the test." in text
    out_map = dict(line.split("=", 1) for line in outputs.read_text("utf-8").splitlines())
    assert out_map["verdict"] == "FAIL"
    assert out_map["base-sha"] == "abc123def456"
    assert out_map["exit-code"] == "1"
    assert out_map["finding-count"] == "1"

    annotations = mod.render_annotations(verdict)
    assert annotations == [
        "::error file=tests/test_a.py,line=7,title=invaris tamper/test_deleted::"
        "Deleted test function `test_x`.%0Asecond line"
    ]

    broken = tmp_path / "broken.json"
    broken.write_text("not json", encoding="utf-8")
    assert mod.load_verdict(broken)["verdict"] == INCONCLUSIVE
    assert mod.load_verdict(tmp_path / "missing.json")["verdict"] == INCONCLUSIVE
    broken.write_text("[]", encoding="utf-8")
    assert mod.load_verdict(broken)["verdict"] == INCONCLUSIVE
