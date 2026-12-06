"""Risk-ranked Gate 2 mutant selection and sticky survivor prioritization across runs."""

from __future__ import annotations

import json
from pathlib import Path

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from invaris.artifacts import MutantArtifactRecord
from invaris.ast_mutator import MutantSpec, generate_mutants
from invaris.contract import init_repo
from invaris.evidence.store import EvidenceDB
from invaris.funnel import verify_patch
from invaris.gate2.planning import (
    RANKED_BY,
    FileMutationPlan,
    MutantSelection,
    load_sticky_survivors,
    mutant_identity,
    resolve_unkilled_history,
    select_ranked_mutants,
)
from invaris.snapshot import FileChange
from invaris.verdict import FAIL

BOILERPLATE = "src/pkg/a_boilerplate.py"
VALIDATOR = "src/pkg/z_validator.py"


def _boilerplate_source(count: int, *, lead: int = 0) -> str:
    lines = [f"EXTRA_{i} = True" for i in range(lead)]
    for i in range(count):
        lines.append(f"FLAG_{i} = True")
        lines.append(f"SIZE_{i} = {i} + 1")
    return "\n".join(lines) + "\n"


VALIDATOR_SOURCE = (
    "def is_adult(age: int) -> bool:\n"
    "    if age >= 18:\n"
    "        return True\n"
    "    return False\n\n\n"
    "def check_quota(used: int, limit: int) -> None:\n"
    "    if used > limit:\n"
    '        raise ValueError("quota exceeded")\n\n\n'
    "def parse_port(text: str) -> int:\n"
    "    try:\n"
    "        port = int(text)\n"
    "    except ValueError:\n"
    "        return -1\n"
    "    if port < 1 or port > 65535:\n"
    "        return -1\n"
    "    return port\n"
)

VALIDATOR_EXTENDED = (
    VALIDATOR_SOURCE + "\n\ndef check_name(name: str) -> str:\n"
    "    if len(name) > 64 or len(name) < 1:\n"
    '        raise ValueError("bad name")\n'
    "    return name\n\n\n"
    "def check_count(count: int) -> int:\n"
    "    if count <= 0 or count >= 1000:\n"
    '        raise ValueError("bad count")\n'
    "    return count\n"
)

WEAK_TESTS = (
    "from pkg import a_boilerplate, z_validator\n\n\n"
    "def test_imports() -> None:\n"
    "    assert a_boilerplate is not None\n"
    "    assert z_validator is not None\n\n\n"
    "def test_boilerplate_loads() -> None:\n"
    "    assert isinstance(a_boilerplate.FLAG_0, bool)\n\n\n"
    "def test_is_adult() -> None:\n"
    "    assert z_validator.is_adult(30) is True\n"
    "    assert z_validator.is_adult(5) is False\n\n\n"
    "def test_check_quota() -> None:\n"
    "    z_validator.check_quota(1, 5)\n"
    "    try:\n"
    "        z_validator.check_quota(9, 5)\n"
    "    except ValueError:\n"
    "        return\n"
    '    raise AssertionError("expected ValueError")\n\n\n'
    "def test_parse_port() -> None:\n"
    '    assert z_validator.parse_port("80") == 80\n'
    '    assert z_validator.parse_port("abc") == -1\n'
    '    assert z_validator.parse_port("70000") == -1\n'
)

BOUNDARY_TEST = (
    "\n\ndef test_is_adult_boundary() -> None:\n"
    "    assert z_validator.is_adult(18) is True\n\n\n"
    "def test_new_validators_accept_valid_input() -> None:\n"
    '    assert z_validator.check_name("ab") == "ab"\n'
    "    assert z_validator.check_count(5) == 5\n"
)


def _make_repo(tmp_path: Path, name: str) -> Path:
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
    (repo / BOILERPLATE).write_text("BASE_FLAG = False\n", encoding="utf-8")
    (repo / VALIDATOR).write_text("def noop() -> None:\n    return None\n", encoding="utf-8")
    (repo / "tests" / "test_all.py").write_text(
        "from pkg import a_boilerplate, z_validator\n\n\n"
        "def test_imports() -> None:\n"
        "    assert a_boilerplate is not None\n"
        "    assert z_validator is not None\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "baseline")
    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8")
        .replace("high = []", 'high = ["src/pkg/**"]')
        .replace("strict_diff_coverage = true", "strict_diff_coverage = false"),
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "configure invaris contract")
    return repo


def _plan_for(sources: dict[str, str]) -> list[FileMutationPlan]:
    plan: list[FileMutationPlan] = []
    for path, text in sources.items():
        changed = set(range(1, text.count("\n") + 2))
        change = FileChange(path, "M", None, text, None, None)
        plan.append(
            FileMutationPlan(
                change=change,
                prod_file_hash="h",
                tier="high",
                blocking=True,
                impacted_nodes=["tests/test_all.py::test_imports"],
                active_test_files=frozenset({"tests/test_all.py"}),
                from_ast_fallback=False,
                mutants=generate_mutants(text, path, changed),
            )
        )
    return plan


def _selected_keys(selection: MutantSelection) -> list[tuple[str, str]]:
    return [(r.mutant.file_path, r.mutant.mutant_id) for r in selection.selected]


def _tier(m: MutantSpec) -> str:
    return next(r for r in m.risk_reasons if r.startswith("tier_"))


def _load_mutants(repo: Path, run_id: str) -> list[dict]:
    path = repo / ".invaris" / "runs" / run_id / "gate2.mutants.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _identity(rec: dict) -> tuple[str, str, str, str]:
    return mutant_identity(
        rec["file_path"], rec["operator"], rec["original_snippet"], rec["mutated_snippet"]
    )


def test_risk_scores_rank_guards_above_boilerplate() -> None:
    by_op: dict[str, MutantSpec] = {}
    for m in generate_mutants(VALIDATOR_SOURCE, VALIDATOR, set(range(1, 40))):
        by_op.setdefault(m.operator, m)
    boundary = by_op["boundary_ge_to_gt"]
    assert _tier(boundary) == "tier_high"
    assert {"guard_condition", "boundary_comparison", "guard_clause"} <= set(boundary.risk_reasons)
    assert by_op["bool_or_to_and"].risk_score > 100

    handler_return = next(
        m
        for m in generate_mutants(VALIDATOR_SOURCE, VALIDATOR, {16})
        if m.operator == "return_none"
    )
    assert "exception_handler" in handler_return.risk_reasons

    early_return = next(
        m for m in generate_mutants(VALIDATOR_SOURCE, VALIDATOR, {3}) if m.operator == "return_none"
    )
    assert "early_return" in early_return.risk_reasons

    boiler = generate_mutants(_boilerplate_source(3), BOILERPLATE, set(range(1, 10)))
    assert boiler
    assert all(_tier(m) == "tier_low" for m in boiler)
    assert max(m.risk_score for m in boiler) < min(
        m.risk_score for m in generate_mutants(VALIDATOR_SOURCE, VALIDATOR, {2})
    )


def test_logging_repr_and_format_lines_score_lowest() -> None:
    source = (
        "import logging\n\n"
        "log = logging.getLogger(__name__)\n\n\n"
        "class Box:\n"
        "    def __repr__(self) -> str:\n"
        '        return f"Box({1 + 2})"\n\n\n'
        "def work(x: int) -> int:\n"
        '    log.info("x=%s", x == 1)\n'
        '    label = "{}".format(x + 1)\n'
        "    if x < 0:\n"
        "        return 0\n"
        "    return len(label)\n"
    )
    mutants = generate_mutants(source, "pkg/m.py", set(range(1, 20)))
    low = {m.line_no for m in mutants if _tier(m) == "tier_low"}
    high = {m.line_no for m in mutants if _tier(m) == "tier_high"}
    assert {8, 12, 13} <= low
    assert {14, 15} <= high


def test_selection_prefers_risky_logic_over_alphabetically_earlier_boilerplate() -> None:
    plan = _plan_for(
        {BOILERPLATE: _boilerplate_source(30), VALIDATOR: VALIDATOR_SOURCE},
    )
    candidates = sum(len(p.mutants) for p in plan)
    validator_count = len(plan[1].mutants)
    assert candidates > 40
    assert validator_count < 25

    selection = select_ranked_mutants(plan, {}, 25)
    assert selection.total_candidates == candidates
    assert selection.ranked_by == RANKED_BY == "sticky_risk"
    assert len(selection.selected) == 25
    chosen_validator = [r for r in selection.selected if r.mutant.file_path == VALIDATOR]
    assert len(chosen_validator) == validator_count
    assert all(r.mutant.file_path == VALIDATOR for r in selection.selected[:validator_count])
    operators = {r.mutant.operator for r in chosen_validator}
    assert {"boundary_ge_to_gt", "boundary_gt_to_ge", "return_none", "bool_or_to_and"} <= operators
    assert {"if_cond_true", "if_cond_false"} <= operators
    assert {_tier(r.mutant) for r in selection.selected[validator_count:]} == {"tier_low"}
    scores = [r.mutant.risk_score for r in selection.selected]
    assert scores == sorted(scores, reverse=True)


def test_selection_is_deterministic_and_independent_of_plan_order() -> None:
    sources = {BOILERPLATE: _boilerplate_source(30), VALIDATOR: VALIDATOR_SOURCE}
    first = select_ranked_mutants(_plan_for(sources), {}, 25)
    second = select_ranked_mutants(_plan_for(sources), {}, 25)
    reordered = select_ranked_mutants(_plan_for(dict(reversed(sources.items()))), {}, 25)
    assert _selected_keys(first) == _selected_keys(second) == _selected_keys(reordered)

    ranks = [
        (-r.sticky_priority, -r.mutant.risk_score, r.mutant.file_path, r.mutant.line_no)
        for r in first.selected
    ]
    assert ranks == sorted(ranks)


def test_sticky_pinning_matches_through_line_shifts_and_clears_on_kill() -> None:
    sources = {BOILERPLATE: _boilerplate_source(30), VALIDATOR: VALIDATOR_SOURCE}
    plan = _plan_for(sources)
    target = next(
        m for m in plan[0].mutants if m.operator == "arith_add_to_sub" and m.line_no == 40
    )

    def record(m: MutantSpec, line_no: int, status: str) -> MutantArtifactRecord:
        return MutantArtifactRecord(
            mutant_id=m.mutant_id,
            root_cause_hash="",
            file_path=m.file_path,
            line_no=line_no,
            operator=m.operator,
            original_snippet=m.original_snippet,
            mutated_snippet=m.mutated_snippet,
            unified_diff="",
            impacted_tests=(),
            status=status,
        )

    unbumped = select_ranked_mutants(plan, {}, 25)
    assert (target.file_path, target.mutant_id) not in _selected_keys(unbumped)

    survived_earlier_line = resolve_unkilled_history([[record(target, 37, "survived")]])
    pinned = select_ranked_mutants(plan, survived_earlier_line, 25)
    assert pinned.sticky_survivors_pinned == 1
    assert pinned.selected[0].mutant == target
    assert pinned.selected[0].sticky_priority == 1
    assert len(pinned.selected) == 25

    killed_later = resolve_unkilled_history(
        [[record(target, 37, "survived")], [record(target, 39, "killed")]]
    )
    assert killed_later == {}
    assert select_ranked_mutants(plan, killed_later, 25).sticky_survivors_pinned == 0


def test_sticky_duplicates_pin_only_the_nearest_matching_mutant() -> None:
    source = (
        "def f(a: int, b: int) -> bool:\n    if a > 0:\n        return b > 0\n    return b > 0\n"
    )
    plan = _plan_for({VALIDATOR: source})
    twins = [m for m in plan[0].mutants if m.operator == "boundary_gt_to_ge" and m.line_no >= 3]
    assert len(twins) == 2
    first, second = sorted(twins, key=lambda m: m.line_no)
    record = MutantArtifactRecord(
        mutant_id=second.mutant_id,
        root_cause_hash="",
        file_path=second.file_path,
        line_no=second.line_no + 2,
        operator=second.operator,
        original_snippet=second.original_snippet,
        mutated_snippet=second.mutated_snippet,
        unified_diff="",
        impacted_tests=(),
        status="survived",
    )
    sticky = resolve_unkilled_history([[record]])
    selection = select_ranked_mutants(plan, sticky, 1)
    assert selection.sticky_survivors_pinned == 1
    assert selection.selected[0].mutant == second
    assert first not in [r.mutant for r in selection.selected]


def test_sticky_survivors_stay_pinned_when_cap_window_would_drift(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "sticky")
    assert verify_patch(repo, max_gate=1)["verdict"] != FAIL

    (repo / BOILERPLATE).write_text(_boilerplate_source(30), encoding="utf-8")
    (repo / VALIDATOR).write_text(VALIDATOR_SOURCE, encoding="utf-8")
    (repo / "tests" / "test_all.py").write_text(WEAK_TESTS, encoding="utf-8")

    r1 = verify_patch(repo, max_gate=2)
    assert r1["verdict"] == FAIL
    run1 = _load_mutants(repo, r1["run_id"])
    assert len(run1) == 25
    survivors1 = [m for m in run1 if m["status"] == "survived"]
    killed1 = [m for m in run1 if m["status"] == "killed"]
    assert killed1
    assert any("tier_low" in m["risk_reasons"] for m in survivors1)
    assert any("tier_high" in m["risk_reasons"] for m in survivors1)
    assert any(m["operator"] == "boundary_ge_to_gt" for m in survivors1)
    assert "selected: 25/" in r1["gates"]["gate2_diff_mutation"]
    assert f"ranked_by: {RANKED_BY}" in r1["gates"]["gate2_diff_mutation"]
    assert "sticky_pinned" not in r1["gates"]["gate2_diff_mutation"]
    budget_gap = next(g for g in r1["gaps"] if "mutation_budget_reached" in g)
    assert "sticky_survivors_pinned=0" in budget_gap

    (repo / "tests" / "test_all.py").write_text(WEAK_TESTS + BOUNDARY_TEST, encoding="utf-8")
    (repo / BOILERPLATE).write_text(_boilerplate_source(30, lead=3), encoding="utf-8")
    (repo / VALIDATOR).write_text(VALIDATOR_EXTENDED, encoding="utf-8")

    with EvidenceDB(repo) as db:
        base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        sticky = load_sticky_survivors(db, base_sha)
    assert set(sticky) == {_identity(m) for m in survivors1}

    r2 = verify_patch(repo, max_gate=2)
    run2 = _load_mutants(repo, r2["run_id"])
    assert len(run2) == 25
    by_identity2 = {_identity(m): m for m in run2}
    for old in survivors1:
        assert _identity(old) in by_identity2, old
    fixed = [m for m in run2 if m["original_snippet"] == "age >= 18"]
    assert fixed and all(m["status"] == "killed" for m in fixed)
    remaining = [m for m in survivors1 if m["original_snippet"] != "age >= 18"]
    assert remaining
    assert all(by_identity2[_identity(m)]["status"] == "survived" for m in remaining)
    assert f"sticky_pinned: {len(survivors1)}" in r2["gates"]["gate2_diff_mutation"]
    assert f"sticky_survivors_pinned={len(survivors1)}" in next(
        g for g in r2["gaps"] if "mutation_budget_reached" in g
    )

    drifted = select_ranked_mutants(
        _plan_for({BOILERPLATE: _boilerplate_source(30, lead=3), VALIDATOR: VALIDATOR_EXTENDED}),
        {},
        25,
    )
    drifted_ids = {
        mutant_identity(
            r.mutant.file_path,
            r.mutant.operator,
            r.mutant.original_snippet,
            r.mutant.mutated_snippet,
        )
        for r in drifted.selected
    }
    evicted = [m for m in survivors1 if _identity(m) not in drifted_ids]
    assert evicted
    assert all("tier_low" in m["risk_reasons"] for m in evicted)
