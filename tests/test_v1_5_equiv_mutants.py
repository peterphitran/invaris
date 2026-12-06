"""Unit tests for equivalent-mutant pruning in `invaris.ast_mutator`."""

from __future__ import annotations

from invaris.ast_mutator import RISK_TIER_HIGH, RISK_TIER_LOW, generate_mutants


def _ops_by_line(source: str) -> dict[int, list[str]]:
    lines = set(range(1, len(source.splitlines()) + 1))
    mutants = generate_mutants(source, "pkg/mod.py", lines)
    out: dict[int, list[str]] = {}
    for m in mutants:
        out.setdefault(m.line_no, []).append(m.operator)
    return out


def test_prunes_tautological_elif_is_not_none_after_is_none() -> None:
    source = (
        "def resolve(unsafe_hash: bool | None, base: int) -> int:\n"
        "    if unsafe_hash is None:\n"
        "        return base + 1\n"
        "    elif unsafe_hash is not None:\n"
        "        return base + 2\n"
    )
    by_line = _ops_by_line(source)

    # Preceding `if` keeps both `if_cond_false` and `if_cond_true`
    assert "if_cond_false" in by_line[2]
    assert "if_cond_true" in by_line[2]

    # Tautological `elif unsafe_hash is not None:` drops `if_cond_true` but keeps `if_cond_false`
    assert "if_cond_false" in by_line[4]
    assert "if_cond_true" not in by_line[4]

    # Both branch bodies are still mutated
    assert "arith_add_to_sub" in by_line[3]
    assert "return_none" in by_line[3]
    assert "arith_add_to_sub" in by_line[5]
    assert "return_none" in by_line[5]


def test_prunes_reversed_attribute_and_truthiness_complements() -> None:
    reversed_src = (
        "def f(x: object) -> int:\n"
        "    if x is not None:\n"
        "        return 1\n"
        "    elif x is None:\n"
        "        return 2\n"
    )
    assert "if_cond_true" not in _ops_by_line(reversed_src)[4]
    assert "if_cond_false" in _ops_by_line(reversed_src)[4]

    attr_src = (
        "def f(obj: object) -> int:\n"
        "    if obj.value is None:\n"
        "        return 1\n"
        "    elif obj.value is not None:\n"
        "        return 2\n"
    )
    assert "if_cond_true" not in _ops_by_line(attr_src)[4]
    assert "if_cond_false" in _ops_by_line(attr_src)[4]

    bool_src = (
        "def f(flag: bool) -> int:\n"
        "    if flag:\n"
        "        return 1\n"
        "    elif not flag:\n"
        "        return 2\n"
    )
    assert "if_cond_true" not in _ops_by_line(bool_src)[4]
    assert "if_cond_false" in _ops_by_line(bool_src)[4]


def test_does_not_prune_different_variable_or_with_else_branch() -> None:
    diff_var = (
        "def f(x: object, y: object) -> int:\n"
        "    if x is None:\n"
        "        return 1\n"
        "    elif y is not None:\n"
        "        return 2\n"
    )
    by_line_diff = _ops_by_line(diff_var)
    assert "if_cond_true" in by_line_diff[4]
    assert "if_cond_false" in by_line_diff[4]

    with_else = (
        "def f(x: object) -> int:\n"
        "    if x is None:\n"
        "        return 1\n"
        "    elif x is not None:\n"
        "        return 2\n"
        "    else:\n"
        "        return 3\n"
    )
    by_line_else = _ops_by_line(with_else)
    assert "if_cond_true" in by_line_else[4]
    assert "if_cond_false" in by_line_else[4]


def test_does_not_prune_impure_expressions_or_non_identity_ops() -> None:
    call_src = (
        "def f(get_x) -> int:\n"
        "    if get_x() is None:\n"
        "        return 1\n"
        "    elif get_x() is not None:\n"
        "        return 2\n"
    )
    assert "if_cond_true" in _ops_by_line(call_src)[4]

    subscript_src = (
        "def f(d: dict[str, object]) -> int:\n"
        "    if d['k'] is None:\n"
        "        return 1\n"
        "    elif d['k'] is not None:\n"
        "        return 2\n"
    )
    assert "if_cond_true" in _ops_by_line(subscript_src)[4]

    order_src = (
        "def f(x: float) -> int:\n"
        "    if x < 0:\n"
        "        return 1\n"
        "    elif x >= 0:\n"
        "        return 2\n"
    )
    assert "if_cond_true" in _ops_by_line(order_src)[4]


def test_decorator_bool_kwargs_are_not_silently_suppressed() -> None:
    source = (
        "@attrs(slots=True, unsafe_hash=True)\n"
        "class Item:\n"
        "    def check(self, x: int) -> bool:\n"
        "        if x < 0:\n"
        "            return False\n"
        "        return True\n"
    )
    mutants = generate_mutants(source, "pkg/mod.py", {1, 4})
    deco_muts = [m for m in mutants if m.line_no == 1 and m.operator == "bool_true_to_false"]
    assert len(deco_muts) == 2
    assert any("slots=False" in m.mutated_snippet for m in deco_muts)
    assert any("unsafe_hash=False" in m.mutated_snippet for m in deco_muts)
    # Behavioral kwargs remain preserved, ranked in the low risk tier below guard conditions
    assert all(m.risk_score < RISK_TIER_HIGH for m in deco_muts)
    assert all(m.risk_score >= RISK_TIER_LOW for m in deco_muts)
