"""v1.5.0 tests: opt-in Gate 3 implementation-blind spec verification."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from _helpers import git as _git
from invaris.cli import main as cli_main
from invaris.contract import (
    ContractError,
    Gate3Config,
    load_contract,
    parse_contract,
)
from invaris.funnel import resolve_max_gate, verify_patch
from invaris.gate3 import Gate3Result, run_gate3
from invaris.gate3.envelope import (
    BlindEnvelope,
    BlindnessViolationError,
    Observation,
    build_envelope,
    changed_production_lines,
    leak_guard,
    scrub_text,
)
from invaris.gate3.spec import SpecError, parse_spec
from invaris.gate3.verifiers import (
    CaseStatus,
    CaseVerdict,
    VerifierOutcome,
    _sandbox_wrapper,
    aggregate_gate3,
    diagnose_bwrap_failure,
    find_sandbox,
    probe_bwrap,
)
from invaris.mcp_server import TOOLS
from invaris.primitives import GateInconclusive
from invaris.snapshot import capture_snapshot
from invaris.verdict import FAIL, INCONCLUSIVE, PASS
from test_v1_3_boundaries import _build_internal_import_graph
from test_v1_base_probe import _make_probe_repo

SPEC_TOML = """\
[spec]
id = "pricing"
requirement = "Orders over 100 get 10 percent off. An order of exactly 100 gets no discount."
interface_modules = ["calc.pricing"]

[[cases]]
id = "boundary-100"
description = "exactly 100 is not discounted"
call = "calc.pricing:discount"
args = [100]
[cases.expect]
json_equals = 100

[[cases]]
id = "over-100"
description = "200 is discounted by ten percent"
call = "calc.pricing:discount"
args = [200]
[cases.expect]
json_equals = 180
"""

CLAMP_CASE = """
[[cases]]
id = "clamp-passthrough"
description = "an in-range value is returned unchanged"
call = "calc.mathops:clamp"
args = [5, 0, 10]
[cases.expect]
json_equals = 5
"""

DESCRIBE_SPEC = """\
[spec]
id = "describe"
requirement = "The describe helper exits cleanly."

[[cases]]
id = "describe-runs"
call = "calc.pricing:describe"
[cases.expect]
exit_code = 0
"""

PRICING_BUGGY = (
    "def discount(total: float) -> float:\n"
    "    if total >= 100:\n"
    "        return total * 0.9\n"
    "    return total\n"
)

PRICING_FIXED = (
    "def discount(total: float) -> float:\n"
    '    """Apply the bulk discount."""\n'
    "    if total > 100:\n"
    "        return total * 0.9\n"
    "    return total\n"
)

PRICING_LEAKY = (
    PRICING_FIXED
    + "\n\ndef describe() -> str:\n"
    + '    with open(__file__, encoding="utf-8") as handle:\n'
    + "        return handle.read()\n"
)

TESTS_BUGGY = (
    "from calc.pricing import discount\n\n\n"
    "def test_discount_over_threshold() -> None:\n"
    "    assert discount(200) == 180\n\n\n"
    "def test_discount_at_threshold_is_discounted() -> None:\n"
    "    assert discount(100) == 90\n\n\n"
    "def test_discount_under_threshold() -> None:\n"
    "    assert discount(50) == 50\n"
)

TESTS_FIXED = (
    "from calc.pricing import discount\n\n\n"
    "def test_discount_over_threshold() -> None:\n"
    "    assert discount(200) == 180\n\n\n"
    "def test_discount_at_threshold_is_not_discounted() -> None:\n"
    "    assert discount(100) == 100\n\n\n"
    "def test_discount_under_threshold() -> None:\n"
    "    assert discount(50) == 50\n"
)

VERIFIER_SCRIPT = """\
import json
import os
import sys
import time

mode, repo = sys.argv[1], os.path.realpath(sys.argv[2])
raw = sys.stdin.read()
envelope = json.loads(raw)
cwd = os.path.realpath(os.getcwd())
checks = {
    "cwd_empty": os.listdir(cwd) == [],
    "cwd_outside_repo": cwd != repo and not cwd.startswith(repo + os.sep),
    "no_repo_path": repo not in raw and sys.argv[2] not in raw,
    "no_prod_source": "return total * 0.9" not in raw and "bulk discount" not in raw,
    "manifest_signature": "calc.pricing.discount(total: float) -> float"
    in envelope["interface"],
    "env_scrubbed": "HOME" not in os.environ and "PYTHONPATH" not in os.environ,
    "wire_keys": sorted(envelope)
    == ["cases", "interface", "observations", "requirement", "schema", "spec_id"],
}
failed = sorted(name for name, ok in checks.items() if not ok)
ids = [c["id"] for c in envelope["cases"]]
if mode == "garbage":
    print("not json at all")
elif mode == "crash":
    sys.exit(3)
elif mode == "hang":
    time.sleep(60)
elif mode == "partial":
    print(json.dumps({"cases": [{"id": ids[0], "status": "pass", "detail": ""}]}))
elif mode == "unknown":
    rows = [{"id": i, "status": "pass", "detail": ""} for i in [*ids, "ghost-case"]]
    print(json.dumps({"cases": rows}))
elif mode == "fail":
    rows = [{"id": i, "status": "fail", "detail": "requirement not met"} for i in ids]
    print(json.dumps({"cases": rows}))
elif mode == "probe-repo":
    try:
        open(os.path.join(repo, "src", "calc", "pricing.py")).read()
        readable = True
    except OSError:
        readable = False
    status = "fail" if readable else "pass"
    rows = [{"id": i, "status": status, "detail": f"repo_readable={readable}"} for i in ids]
    print(json.dumps({"cases": rows}))
else:
    status = "fail" if failed else "pass"
    detail = ",".join(failed)
    print(json.dumps({"cases": [{"id": i, "status": status, "detail": detail} for i in ids]}))
"""


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _make_repo(
    tmp_path: Path,
    name: str = "g3",
    *,
    spec: str = SPEC_TOML,
    gate3: str | None = "enabled = true\n",
) -> Path:
    repo = _make_probe_repo(tmp_path, name)
    (repo / ".invaris" / "spec.toml").write_text(spec, encoding="utf-8")
    if gate3 is not None:
        cpath = repo / ".invaris" / "contract.toml"
        cpath.write_text(
            cpath.read_text(encoding="utf-8") + f"\n[gate3]\n{gate3}", encoding="utf-8"
        )
    _commit_all(repo, "add spec and gate3 contract")
    return repo


def _write_candidate(repo: Path, pricing: str, tests: str | None = None) -> None:
    (repo / "src" / "calc" / "pricing.py").write_text(pricing, encoding="utf-8")
    if tests is not None:
        (repo / "tests" / "test_pricing.py").write_text(tests, encoding="utf-8")


def _gate3(repo: Path, **overrides: object) -> Gate3Result:
    contract = load_contract(repo)
    cfg = replace(replace(contract.gate3, enabled=True), **overrides)
    return run_gate3(capture_snapshot(repo), replace(contract, gate3=cfg), "run_test")


def _cases(result: Gate3Result) -> list[dict]:
    cases = result.report["cases"]
    assert isinstance(cases, list)
    return cases


def _finding_kinds(result: Gate3Result) -> list[tuple[str, str]]:
    return [(f.kind, f.rule) for o in result.outcomes for f in o.findings]


def _write_verifier(tmp_path: Path) -> Path:
    script = tmp_path / "mock_verifier.py"
    script.write_text(VERIFIER_SCRIPT, encoding="utf-8")
    return script


def _command_overrides(tmp_path: Path, repo: Path, mode: str, **extra: object) -> dict[str, object]:
    script = _write_verifier(tmp_path)
    return {
        "provider": "command",
        "verifier_cmd": (sys.executable, str(script), mode, str(repo)),
        **extra,
    }


def test_gate3_is_disabled_by_default_and_gates_0_to_2_are_unchanged(tmp_path: Path) -> None:
    contract = parse_contract('[project]\nname = "x"\n[tools]\ntest = ["pytest", "-q"]\n')
    assert contract.gate3 == Gate3Config()
    assert contract.gate3.enabled is False
    assert "[gate3]" not in contract.to_toml()

    repo = _make_repo(tmp_path, gate3=None)
    _write_candidate(repo, PRICING_FIXED, TESTS_FIXED)

    default_run = verify_patch(repo)
    assert default_run["verdict"] == PASS, json.dumps(default_run, indent=2)
    assert default_run["stopped_at_gate"] == 1
    assert default_run["gates"]["gate2_diff_mutation"].startswith("SKIPPED")
    assert "gate3_blind_spec" not in default_run["gates"]

    requested = verify_patch(repo, max_gate=3)
    assert requested["verdict"] == INCONCLUSIVE
    assert requested["findings"][0]["rule"] == "gate3_disabled"
    assert requested["stopped_at_gate"] == 0
    assert "gate3_blind_spec" not in requested["gates"]


def test_cli_phase_spec_fails_closed_when_gate3_is_disabled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path, gate3=None)
    _write_candidate(repo, PRICING_FIXED, TESTS_FIXED)
    rc = cli_main(["verify", "--repo", str(repo), "--phase", "spec", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert payload["verdict"] == INCONCLUSIVE
    assert payload["findings"][0]["rule"] == "gate3_disabled"


def test_phase_and_max_gate_resolution_keeps_existing_phases() -> None:
    assert resolve_max_gate(phase="iterate") == 1
    assert resolve_max_gate(phase="final") == 2
    assert resolve_max_gate(phase="spec") == 3
    assert resolve_max_gate() == 2
    assert resolve_max_gate(max_gate=3) == 3
    with pytest.raises(ValueError, match="conflicting"):
        resolve_max_gate(max_gate=2, phase="spec")
    with pytest.raises(ValueError, match="0, 1, 2, or 3"):
        resolve_max_gate(max_gate=4)
    schema = next(t for t in TOOLS if t["name"] == "verify_patch")["inputSchema"]["properties"]
    assert schema["max_gate"]["enum"] == [0, 1, 2, 3]
    assert "spec" in schema["phase"]["enum"]


def test_gate3_does_not_run_below_max_gate_3_even_when_configured(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_candidate(repo, PRICING_BUGGY, TESTS_BUGGY)
    payload = verify_patch(repo, max_gate=2)
    assert payload["verdict"] == PASS, json.dumps(payload, indent=2)
    assert "gate3_blind_spec" not in payload["gates"]
    assert payload["stopped_at_gate"] == 1


def test_shared_misunderstanding_passes_gates_0_to_2_but_gate3_catches_it(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    _write_candidate(repo, PRICING_BUGGY, TESTS_BUGGY)

    through_gate2 = verify_patch(repo, max_gate=2)
    assert through_gate2["verdict"] == PASS, json.dumps(through_gate2, indent=2)

    payload = verify_patch(repo, max_gate=3)
    assert payload["verdict"] == FAIL, json.dumps(payload, indent=2)
    assert payload["stopped_at_gate"] == 3
    assert payload["gates"]["gate1_behavior_coverage"].startswith("PASS")
    assert "gate3_blind_spec" in payload["gates"]
    kinds = [(f["kind"], f["rule"]) for f in payload["findings"]]
    assert kinds == [("spec_violation", "boundary-100")]
    assert "spec_violation" in payload["next_step"] or "Gate 3" in payload["next_step"]
    report = json.loads(
        (repo / ".invaris" / "runs" / payload["run_id"] / "gate3.report.json").read_text(
            encoding="utf-8"
        )
    )
    statuses = {c["id"]: c["status"] for c in report["cases"]}
    assert statuses == {"boundary-100": "fail", "over-100": "pass"}


def test_correct_patch_passes_all_four_gates(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_candidate(repo, PRICING_FIXED, TESTS_FIXED)
    payload = verify_patch(repo, max_gate=3)
    assert payload["verdict"] == PASS, json.dumps(payload, indent=2)
    assert payload["stopped_at_gate"] == 3
    assert payload["gates"]["gate3_blind_spec"].startswith("PASS")


def test_editing_the_spec_in_the_working_tree_cannot_weaken_gate3(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_candidate(repo, PRICING_BUGGY, TESTS_BUGGY)
    base_spec = (repo / ".invaris" / "spec.toml").read_text(encoding="utf-8")
    (repo / ".invaris" / "spec.toml").write_text(
        base_spec.replace("json_equals = 100", "json_equals = 90.0"), encoding="utf-8"
    )

    payload = verify_patch(repo, max_gate=3, allow_protected_edits=True)
    assert payload["verdict"] == FAIL, json.dumps(payload, indent=2)
    assert [(f["kind"], f["rule"]) for f in payload["findings"]] == [
        ("spec_violation", "boundary-100")
    ]
    report = json.loads(
        (repo / ".invaris" / "runs" / payload["run_id"] / "gate3.report.json").read_text(
            encoding="utf-8"
        )
    )
    assert report["spec_sha256"] == hashlib.sha256(base_spec.encode("utf-8")).hexdigest()


def test_spec_sha256_pin_accepts_match_and_fails_closed_on_mismatch(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_candidate(repo, PRICING_FIXED, TESTS_FIXED)
    digest = hashlib.sha256(SPEC_TOML.encode("utf-8")).hexdigest()

    assert _gate3(repo, spec_sha256=digest).verdict == PASS

    mismatch = _gate3(repo, spec_sha256="0" * 64)
    assert mismatch.verdict == INCONCLUSIVE
    assert _finding_kinds(mismatch) == [("spec_unverified", "spec_digest_mismatch")]

    (repo / ".invaris" / "spec.toml").write_text(
        SPEC_TOML.replace("json_equals = 100", "json_equals = 90.0"), encoding="utf-8"
    )
    tampered = _gate3(repo, spec_sha256=digest)
    assert tampered.verdict == INCONCLUSIVE
    assert _finding_kinds(tampered) == [("spec_unverified", "spec_digest_mismatch")]


def test_spec_sha256_pin_supports_an_out_of_tree_spec(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, gate3="enabled = true\n")
    _git(repo, "rm", "-q", ".invaris/spec.toml")
    _git(repo, "commit", "-m", "drop in-tree spec")
    _write_candidate(repo, PRICING_BUGGY)
    external = tmp_path / "external_spec.toml"
    external.write_text(SPEC_TOML, encoding="utf-8")
    digest = hashlib.sha256(SPEC_TOML.encode("utf-8")).hexdigest()

    result = _gate3(repo, spec_path=str(external), spec_sha256=digest)
    assert result.verdict == FAIL
    assert _finding_kinds(result) == [("spec_violation", "boundary-100")]


def test_missing_spec_at_base_commit_is_inconclusive(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_candidate(repo, PRICING_FIXED)
    result = _gate3(repo, spec_path=".invaris/absent.toml")
    assert result.verdict == INCONCLUSIVE
    assert _finding_kinds(result) == [("spec_unverified", "spec_missing")]

    newly_added = repo / ".invaris" / "new_spec.toml"
    newly_added.write_text(SPEC_TOML, encoding="utf-8")
    uncommitted = _gate3(repo, spec_path=".invaris/new_spec.toml")
    assert uncommitted.verdict == INCONCLUSIVE
    assert _finding_kinds(uncommitted) == [("spec_unverified", "spec_missing")]


@pytest.mark.parametrize(
    ("mode", "verdict", "kinds"),
    [
        ("pass", PASS, []),
        ("fail", FAIL, [("spec_violation", "boundary-100"), ("spec_violation", "over-100")]),
        ("garbage", INCONCLUSIVE, [("spec_unverified", "verifier_invalid_output")]),
        ("crash", INCONCLUSIVE, [("spec_unverified", "verifier_crashed")]),
        ("partial", INCONCLUSIVE, [("spec_unverified", "case_set_mismatch")]),
        ("unknown", INCONCLUSIVE, [("spec_unverified", "case_set_mismatch")]),
    ],
)
def test_command_verifier_is_blind_and_maps_every_outcome_fail_closed(
    tmp_path: Path, mode: str, verdict: str, kinds: list[tuple[str, str]]
) -> None:
    repo = _make_repo(tmp_path / "work")
    _write_candidate(repo, PRICING_FIXED, TESTS_FIXED)
    result = _gate3(repo, **_command_overrides(tmp_path, repo, mode))
    assert result.verdict == verdict, result.report
    assert _finding_kinds(result) == kinds
    assert result.isolation in {"none", "sandbox-exec", "bwrap"}


def test_command_verifier_receives_only_the_allowlisted_blind_envelope(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "work")
    _write_candidate(repo, PRICING_FIXED, TESTS_FIXED)
    result = _gate3(repo, **_command_overrides(tmp_path, repo, "check"))
    details = [c["detail"] for c in _cases(result)]
    assert result.verdict == PASS, details


def test_command_verifier_timeout_is_inconclusive(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "work")
    _write_candidate(repo, PRICING_FIXED)
    result = _gate3(repo, **_command_overrides(tmp_path, repo, "hang", timeout_s=2))
    assert result.verdict == INCONCLUSIVE
    assert _finding_kinds(result) == [("spec_unverified", "verifier_timeout")]


def test_command_verifier_missing_binary_is_inconclusive(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_candidate(repo, PRICING_FIXED)
    result = _gate3(
        repo,
        provider="command",
        verifier_cmd=("invaris-no-such-verifier-binary",),
    )
    assert result.verdict == INCONCLUSIVE
    assert _finding_kinds(result) == [("spec_unverified", "verifier_missing")]


def test_envelope_wire_never_carries_paths_source_or_diffs(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_candidate(repo, PRICING_FIXED, TESTS_FIXED)
    contract = load_contract(repo)
    snapshot = capture_snapshot(repo)
    from invaris.gate3.envelope import build_manifest, collect_observations, manifest_modules
    from invaris.gate3.spec import load_spec

    spec = load_spec(snapshot, replace(contract.gate3, enabled=True))
    observations = collect_observations(
        spec,
        root=repo,
        python=sys.executable,
        base_env=None,
        timeout_s=30,
        scrub_roots=(repo,),
    )
    manifest = build_manifest(repo, manifest_modules(spec))
    envelope = build_envelope(spec, manifest, observations)
    wire = envelope.to_wire()
    payload = json.loads(wire)

    assert sorted(payload) == [
        "cases",
        "interface",
        "observations",
        "requirement",
        "schema",
        "spec_id",
    ]
    assert manifest == ("calc.pricing.discount(total: float) -> float",)
    assert str(repo) not in wire and str(repo.resolve()) not in wire
    assert "return total * 0.9" not in wire
    assert "bulk discount" not in wire
    assert "diff --git" not in wire and "@@" not in wire
    assert [o["stdout"] for o in payload["observations"]] == ["100", "180.0"]
    leak_guard(envelope, changed_production_lines(snapshot, contract))


def test_manifest_is_signature_only() -> None:
    import ast

    from invaris.gate3.envelope import module_signatures

    source = (
        "import os\n\n"
        "class Cart(Base):\n"
        '    """secret docstring"""\n'
        "    def add(self, item: str, qty: int = 1) -> None:\n"
        "        self.secret_body = os.environ\n"
        "    def _hidden(self) -> None: ...\n\n"
        "async def fetch(url: str) -> bytes:\n"
        "    return b'secret'\n\n"
        "def _private() -> None: ...\n"
    )
    lines = module_signatures("shop.cart", ast.parse(source))
    assert lines == [
        "class shop.cart.Cart(Base)",
        "shop.cart.Cart.add(self, item: str, qty: int=1) -> None",
        "async shop.cart.fetch(url: str) -> bytes",
    ]
    assert not any("secret" in line for line in lines)


def test_leak_guard_raises_when_changed_production_source_reaches_the_envelope(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path, spec=DESCRIBE_SPEC)
    _write_candidate(repo, PRICING_LEAKY)
    contract = load_contract(repo)
    snapshot = capture_snapshot(repo)
    changed = changed_production_lines(snapshot, contract)
    assert "return total * 0.9" not in changed
    assert 'with open(__file__, encoding="utf-8") as handle:' in changed

    leaking = BlindEnvelope(
        spec_id="s",
        requirement_text="r",
        interface_manifest=(),
        cases=(),
        observations=(
            Observation(
                "c",
                0,
                'noise\n    with open(__file__, encoding="utf-8") as handle:\n',
                "",
                False,
                None,
            ),
        ),
    )
    with pytest.raises(BlindnessViolationError):
        leak_guard(leaking, changed)
    assert issubclass(BlindnessViolationError, GateInconclusive)

    result = _gate3(repo)
    assert result.verdict == INCONCLUSIVE
    assert _finding_kinds(result) == [("spec_unverified", "blindness_violation")]


def test_scrub_text_drops_traceback_source_echo_and_repo_paths(tmp_path: Path) -> None:
    traceback = (
        "Traceback (most recent call last):\n"
        f'  File "{tmp_path}/src/calc/pricing.py", line 3, in discount\n'
        "    return secret_formula(total)\n"
        "           ^^^^^^^^^^^^^^^^^^^^^\n"
        "ValueError: boom\n"
    )
    cleaned = scrub_text(traceback + f"saw {tmp_path}/x\n", [tmp_path], drop_traceback_source=True)
    assert "secret_formula" not in cleaned
    assert "File " not in cleaned
    assert str(tmp_path) not in cleaned
    assert "ValueError: boom" in cleaned
    assert "<repo>/x" in cleaned


def test_probe_base_passes_when_a_case_fails_on_base_and_passes_on_candidate(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path, spec=SPEC_TOML + CLAMP_CASE)
    _write_candidate(repo, PRICING_FIXED)
    result = _gate3(repo, probe_base=True)
    assert result.verdict == PASS, result.report
    base_status = {c["id"]: c["base_status"] for c in _cases(result)}
    assert base_status == {
        "boundary-100": "fail",
        "over-100": "fail",
        "clamp-passthrough": "pass",
    }


def test_probe_base_flags_a_tautological_spec_as_unverified(tmp_path: Path) -> None:
    tautology = (
        '[spec]\nid = "tautology"\nrequirement = "clamp keeps in-range values."\n' + CLAMP_CASE
    )
    repo = _make_repo(tmp_path, spec=tautology)
    _write_candidate(repo, PRICING_FIXED)

    without_probe = _gate3(repo)
    assert without_probe.verdict == PASS

    result = _gate3(repo, probe_base=True)
    assert result.verdict == INCONCLUSIVE
    assert _finding_kinds(result) == [("spec_unverified", "non_discriminating")]


def test_probe_base_still_reports_a_candidate_failure_as_a_violation(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_candidate(repo, PRICING_BUGGY)
    result = _gate3(repo, probe_base=True)
    assert result.verdict == FAIL
    assert _finding_kinds(result) == [("spec_violation", "boundary-100")]


def test_require_sandbox_without_a_sandbox_binary_is_inconclusive(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "work")
    _write_candidate(repo, PRICING_FIXED, TESTS_FIXED)
    no_sandbox_path = {"PATH": str(tmp_path / "empty-bin")}
    contract = load_contract(repo)
    overrides = _command_overrides(tmp_path, repo, "check", require_sandbox=True)
    cfg = replace(replace(contract.gate3, enabled=True), **overrides)
    result = run_gate3(
        capture_snapshot(repo), replace(contract, gate3=cfg), "run_test", env=no_sandbox_path
    )
    assert result.verdict == INCONCLUSIVE
    assert _finding_kinds(result) == [("spec_unverified", "sandbox_unavailable")]

    relaxed_cfg = replace(cfg, require_sandbox=False, verifier_cmd=cfg.verifier_cmd)
    relaxed = run_gate3(
        capture_snapshot(repo),
        replace(contract, gate3=relaxed_cfg),
        "run_test",
        env=no_sandbox_path,
    )
    assert relaxed.verdict == PASS, relaxed.report
    assert relaxed.isolation == "none"
    assert any(g.startswith("gate3_isolation") for g in relaxed.gaps)


@pytest.mark.skipif(find_sandbox(os.environ.get("PATH")) is None, reason="no OS sandbox binary")
def test_os_sandbox_blocks_the_command_verifier_from_reading_the_repo(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "work")
    _write_candidate(repo, PRICING_FIXED, TESTS_FIXED)
    sandbox = find_sandbox(os.environ.get("PATH"))
    assert sandbox is not None
    bwrap_blocked = sandbox[0] == "bwrap" and probe_bwrap(sandbox[1]) is not None
    result = _gate3(repo, **_command_overrides(tmp_path, repo, "probe-repo", require_sandbox=True))
    if bwrap_blocked:
        assert result.verdict == INCONCLUSIVE, result.report
        assert _finding_kinds(result) == [("spec_unverified", "sandbox_unavailable")]
        summary = str(result.report.get("summary", "")).lower()
        assert "apparmor" in summary or "userns" in summary or "rtm_newaddr" in summary
        relaxed = _gate3(
            repo, **_command_overrides(tmp_path, repo, "probe-repo", require_sandbox=False)
        )
        assert relaxed.verdict == PASS, relaxed.report
        assert relaxed.isolation == "none"
        assert any("bwrap" in g for g in relaxed.gaps)
        return
    assert result.verdict == PASS, result.report
    assert result.isolation in {"sandbox-exec", "bwrap"}
    assert {c["detail"] for c in _cases(result)} == {"repo_readable=False"}


def test_bwrap_wrapper_flags_keep_unshare_net_and_deduplicate_nested_roots(tmp_path: Path) -> None:
    git_root = tmp_path / "repo"
    sub_pkg = git_root / "packages" / "sub"
    work = tmp_path / "work"
    sub_pkg.mkdir(parents=True)
    work.mkdir()

    argv = _sandbox_wrapper("bwrap", "/usr/bin/bwrap", work, (sub_pkg, git_root))
    assert argv[0] == "/usr/bin/bwrap"
    assert "--ro-bind" in argv
    assert "--dev" in argv
    assert "--unshare-net" in argv
    assert "--die-with-parent" in argv
    assert argv[-1] == "--"
    tmpfs_targets = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--tmpfs"]
    assert tmpfs_targets == [str(git_root.resolve())]


@pytest.mark.parametrize(
    ("stderr", "expected_tokens"),
    [
        (
            "bwrap: setting up uid map: Permission denied\n",
            ("apparmor", "userns", "unpriv_bwrap"),
        ),
        (
            "bwrap: Creating new namespace failed: Permission denied\n",
            ("apparmor", "userns", "unpriv_bwrap"),
        ),
        (
            "bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted\n",
            ("rtm_newaddr", "apparmor", "userns", "unshare-net"),
        ),
        (
            "apparmor denied unpriv_bwrap userns creation\n",
            ("apparmor", "userns", "unpriv_bwrap"),
        ),
    ],
)
def test_diagnose_bwrap_failure_identifies_apparmor_userns_and_loopback(
    stderr: str, expected_tokens: tuple[str, ...]
) -> None:
    diag = diagnose_bwrap_failure(stderr)
    assert diag is not None
    lower = diag.lower()
    for tok in expected_tokens:
        assert tok in lower
    assert len(diag) <= 240


def test_diagnose_bwrap_failure_ignores_unrelated_verifier_errors() -> None:
    assert diagnose_bwrap_failure("") is None
    assert diagnose_bwrap_failure("ValueError: verifier script bug\n") is None
    assert (
        diagnose_bwrap_failure("PermissionError: [Errno 13] Permission denied: '/etc/shadow'")
        is None
    )


@pytest.mark.parametrize(
    ("bwrap_stderr", "expected_token"),
    [
        ("bwrap: setting up uid map: Permission denied", "apparmor"),
        ("bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted", "rtm_newaddr"),
    ],
)
def test_bwrap_apparmor_failure_surfaces_actionable_inconclusive_and_relaxed_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bwrap_stderr: str,
    expected_token: str,
) -> None:
    repo = _make_repo(tmp_path / "work")
    _write_candidate(repo, PRICING_FIXED, TESTS_FIXED)

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_bwrap = fake_bin / "bwrap"
    fake_bwrap.write_text(
        f"#!/bin/sh\necho {bwrap_stderr!r} >&2\nexit 1\n",
        encoding="utf-8",
    )
    fake_bwrap.chmod(0o755)
    monkeypatch.setattr(
        "invaris.gate3.verifiers.find_sandbox", lambda _path: ("bwrap", str(fake_bwrap))
    )

    strict = _gate3(repo, **_command_overrides(tmp_path, repo, "check", require_sandbox=True))
    assert strict.verdict == INCONCLUSIVE, strict.report
    assert _finding_kinds(strict) == [("spec_unverified", "sandbox_unavailable")]
    summary = str(strict.report.get("summary", "")).lower()
    assert expected_token in summary
    assert "apparmor" in summary and "userns" in summary

    relaxed = _gate3(repo, **_command_overrides(tmp_path, repo, "check", require_sandbox=False))
    assert relaxed.verdict == PASS, relaxed.report
    assert relaxed.isolation == "none"
    assert any(
        g.startswith("gate3_isolation:") and expected_token in g.lower() for g in relaxed.gaps
    )


def test_ci_workflow_wires_bubblewrap_gate3_job() -> None:
    ci_yml = (
        Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"
    ).read_text(encoding="utf-8")
    assert "gate3-bwrap:" in ci_yml
    assert "bubblewrap" in ci_yml
    assert "probe_bwrap" in ci_yml
    assert "tests/test_v1_5_gate3_blind_spec.py" in ci_yml
    assert "skipped" in ci_yml


def test_unexpected_exception_is_contained_as_inconclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    _write_candidate(repo, PRICING_FIXED)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr("invaris.gate3.runner.collect_observations", boom)
    result = _gate3(repo)
    assert result.verdict == INCONCLUSIVE
    assert _finding_kinds(result) == [("tool_error", "gate3_error")]


STATUSES: tuple[CaseStatus, ...] = ("pass", "fail", "inconclusive")


def _cv(case_id: str, status: CaseStatus) -> CaseVerdict:
    return CaseVerdict(case_id, status)


def test_aggregate_gate3_is_pass_only_for_a_complete_all_pass_case_set() -> None:
    expected = frozenset({"a", "b"})
    for statuses in itertools.product(STATUSES, repeat=2):
        outcome = VerifierOutcome(
            "t", "none", tuple(_cv(i, s) for i, s in zip("ab", statuses, strict=True))
        )
        got = aggregate_gate3(expected, outcome).verdict
        if "fail" in statuses:
            assert got == FAIL
        elif "inconclusive" in statuses:
            assert got == INCONCLUSIVE
        else:
            assert got == PASS

    def reduce(ids: frozenset[str], outcome: VerifierOutcome) -> str:
        return aggregate_gate3(ids, outcome).verdict

    assert reduce(frozenset(), VerifierOutcome("t", "none")) == INCONCLUSIVE
    assert reduce(expected, VerifierOutcome("t", "none", (_cv("a", "pass"),))) == INCONCLUSIVE
    extra = VerifierOutcome("t", "none", (_cv("a", "pass"), _cv("b", "pass"), _cv("z", "pass")))
    assert reduce(expected, extra) == INCONCLUSIVE
    dup = VerifierOutcome("t", "none", (_cv("a", "pass"), _cv("a", "pass")))
    assert reduce(expected, dup) == INCONCLUSIVE
    failing_but_incomplete = VerifierOutcome("t", "none", (_cv("a", "fail"),))
    assert reduce(expected, failing_but_incomplete) == INCONCLUSIVE
    crashed = VerifierOutcome("t", "none", failure=GateInconclusive("verifier_crashed", "x"))
    assert reduce(expected, crashed) == INCONCLUSIVE


def test_spec_parser_rejects_malformed_specs() -> None:
    ok = parse_spec(SPEC_TOML, "d")
    assert [c.id for c in ok.cases] == ["boundary-100", "over-100"]
    bad_specs = [
        "not = [valid",
        '[spec]\nid = "x"\nrequirement = "r"\n[[cases]]\nid = "a"\nargv = ["x"]\ncall = "m:f"\n',
        '[spec]\nid = "x"\nrequirement = "r"\n[[cases]]\nid = "a"\n',
        '[spec]\nid = "x"\nrequirement = "r"\n[[cases]]\nid = "a"\ncall = "m:f"\n'
        '[[cases]]\nid = "a"\ncall = "m:f"\n',
        '[spec]\nid = "x"\nrequirement = "r"\n[[cases]]\nid = "a"\ncall = "m:f"\nbogus = 1\n',
        '[spec]\nid = "x"\nrequirement = "r"\n[[cases]]\nid = "a"\ncall = "m:f"\n'
        "[cases.expect]\nmystery = 1\n",
        '[spec]\nid = "x"\nrequirement = "r"\n[[cases]]\nid = "a"\ncall = "not a target"\n',
    ]
    for text in bad_specs:
        with pytest.raises(SpecError):
            parse_spec(text, "d")


def test_empty_spec_is_inconclusive_never_pass(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, spec='[spec]\nid = "empty"\nrequirement = "nothing"\n')
    _write_candidate(repo, PRICING_FIXED)
    result = _gate3(repo)
    assert result.verdict == INCONCLUSIVE
    assert _finding_kinds(result) == [("spec_unverified", "no_cases")]


def test_contract_gate3_table_validation_and_round_trip() -> None:
    base = '[project]\nname = "x"\n[tools]\ntest = ["pytest", "-q"]\n'
    full = parse_contract(
        base
        + '[gate3]\nenabled = true\nprovider = "command"\nverifier_cmd = ["/bin/verify", "--x"]\n'
        + f'probe_base = true\nrequire_sandbox = true\ntimeout_s = 9\nspec_sha256 = "{"a" * 64}"\n'
    )
    assert full.gate3 == Gate3Config(
        enabled=True,
        provider="command",
        verifier_cmd=("/bin/verify", "--x"),
        probe_base=True,
        require_sandbox=True,
        timeout_s=9,
        spec_sha256="a" * 64,
    )
    assert parse_contract(full.to_toml()).gate3 == full.gate3

    for bad in (
        '[gate3]\nprovider = "command"\n',
        '[gate3]\nprovider = "magic"\n',
        '[gate3]\nspec_sha256 = "xyz"\n',
        '[gate3]\nspec_path = "../outside.toml"\n',
        '[gate3]\nspec_path = "/abs/spec.toml"\n',
        "[gate3]\ntimeout_s = 0\n",
        '[gate3]\nenabled = "yes"\n',
    ):
        with pytest.raises(ContractError):
            parse_contract(base + bad)


def test_gate3_has_zero_cross_gate_imports() -> None:
    graph = _build_internal_import_graph()
    gate3_modules = [m for m in graph if m == "invaris.gate3" or m.startswith("invaris.gate3.")]
    assert len(gate3_modules) >= 4
    forbidden_prefixes = ("invaris.gate0", "invaris.gate1", "invaris.gate2")
    forbidden_modules = {"invaris.adapters.pytest_cov", "invaris.base_probe", "invaris.mutator"}
    for mod in gate3_modules:
        deps = graph[mod]
        assert not any(d.startswith(forbidden_prefixes) or d in forbidden_modules for d in deps), (
            f"{mod} leaked into another gate: {deps}"
        )
    for mod, deps in graph.items():
        if mod.startswith(("invaris.gate0", "invaris.gate1", "invaris.gate2")):
            assert not any(d.startswith("invaris.gate3") for d in deps), f"{mod} imports gate3"


def test_tach_check_exact_passes_with_gate3_modules() -> None:
    tach_bin = Path(sys.executable).parent / "tach"
    if not tach_bin.is_file():
        pytest.skip("tach binary not installed in this environment")
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [str(tach_bin), "check", "--exact"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
