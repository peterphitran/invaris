"""Pure diff-scoped AST mutant generator (UTF-8 byte-span accurate)."""

from __future__ import annotations

import ast
import difflib
import hashlib
import re
from dataclasses import dataclass, replace

_CMP_SWAPS: list[tuple[type[ast.cmpop], str, str, str]] = [
    (ast.Lt, "<", "<=", "boundary_lt_to_le"),
    (ast.LtE, "<=", "<", "boundary_le_to_lt"),
    (ast.Gt, ">", ">=", "boundary_gt_to_ge"),
    (ast.GtE, ">=", ">", "boundary_ge_to_gt"),
    (ast.Eq, "==", "!=", "boundary_eq_to_ne"),
    (ast.NotEq, "!=", "==", "boundary_ne_to_eq"),
]

_BINOP_SWAPS: list[tuple[type[ast.operator], str, str, str]] = [
    (ast.Add, "+", "-", "arith_add_to_sub"),
    (ast.Sub, "-", "+", "arith_sub_to_add"),
    (ast.Mult, "*", "/", "arith_mul_to_div"),
    (ast.Div, "/", "*", "arith_div_to_mul"),
]


@dataclass
class MutantSpec:
    mutant_id: str
    file_path: str
    line_no: int
    operator: str
    priority: int
    original_snippet: str
    mutated_snippet: str
    mutated_source: str
    unified_diff: str
    col_offset: int = 0
    risk_score: int = 0
    risk_reasons: tuple[str, ...] = ()


def _line_byte_offsets(raw: bytes) -> list[int]:
    offsets = [0]
    pos = 0
    for line in raw.splitlines(keepends=True):
        pos += len(line)
        offsets.append(pos)
    return offsets


def _node_span(offsets: list[int], node: ast.AST) -> tuple[int, int] | None:
    ln = getattr(node, "lineno", None)
    col = getattr(node, "col_offset", None)
    eln = getattr(node, "end_lineno", None)
    ecol = getattr(node, "end_col_offset", None)
    if (
        not isinstance(ln, int)
        or not isinstance(col, int)
        or not isinstance(eln, int)
        or not isinstance(ecol, int)
    ):
        return None
    return offsets[ln - 1] + col, offsets[eln - 1] + ecol


def _collect_skip_node_ids(tree: ast.Module) -> set[int]:
    """Skip docstrings and type annotations so mutations target executable logic."""
    skip: set[int] = set()

    def _mark_subtree(n: ast.AST | None) -> None:
        if n is None:
            return
        for sub in ast.walk(n):
            skip.add(id(sub))

    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                _mark_subtree(node.body[0])
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _mark_subtree(node.returns)
            for arg in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
                *([node.args.vararg] if node.args.vararg else ()),
                *([node.args.kwarg] if node.args.kwarg else ()),
            ):
                _mark_subtree(arg.annotation)
        elif isinstance(node, ast.AnnAssign):
            _mark_subtree(node.annotation)
    return skip


def _is_string_expr(node: ast.AST) -> bool:
    return isinstance(node, ast.JoinedStr) or (
        isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


def _is_guard_if(node: ast.If) -> bool:
    """Skip `if __name__ == '__main__':` and `if TYPE_CHECKING:` guards."""
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
    )


def _simple_pure_key(node: ast.expr) -> tuple[str, ...] | None:
    """Return a canonical path for a side-effect-free Name or Attribute chain, else None."""
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return tuple(parts)
    return None


def _identity_operand_key(node: ast.expr) -> tuple[str, object] | None:
    """Return a canonical key for a pure Name/Attribute chain or singleton Constant."""
    pure = _simple_pure_key(node)
    if pure is not None:
        return ("ref", pure)
    if isinstance(node, ast.Constant) and (
        node.value is None or isinstance(node.value, bool) or node.value is Ellipsis
    ):
        return ("const", (type(node.value).__name__, node.value))
    return None


def _identity_compare_key(node: ast.expr) -> tuple[bool, frozenset[tuple[str, object]]] | None:
    """Parse `A is B` or `A is not B` (with optional `not`) into `(is_negated, {A, B})`."""
    negated = False
    cur = node
    while isinstance(cur, ast.UnaryOp) and isinstance(cur.op, ast.Not):
        negated = not negated
        cur = cur.operand
    if (
        isinstance(cur, ast.Compare)
        and len(cur.ops) == 1
        and len(cur.comparators) == 1
        and isinstance(cur.ops[0], (ast.Is, ast.IsNot))
    ):
        left = _identity_operand_key(cur.left)
        right = _identity_operand_key(cur.comparators[0])
        if left is None or right is None:
            return None
        if left[0] != "ref" and right[0] != "ref":
            return None
        is_not = isinstance(cur.ops[0], ast.IsNot)
        return (is_not ^ negated, frozenset((left, right)))
    return None


def _truthiness_key(node: ast.expr) -> tuple[bool, tuple[str, ...]] | None:
    """Parse `X` or `not X` for a pure Name/Attribute chain into `(is_negated, path)`."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        key = _simple_pure_key(node.operand)
        return (True, key) if key is not None else None
    key = _simple_pure_key(node)
    return (False, key) if key is not None else None


def _are_exact_complements(first: ast.expr, second: ast.expr) -> bool:
    """Return True when `second` is the exact logical complement of `first` on pure operands."""
    id1 = _identity_compare_key(first)
    id2 = _identity_compare_key(second)
    if id1 is not None and id2 is not None:
        return id1[1] == id2[1] and id1[0] != id2[0]
    t1 = _truthiness_key(first)
    t2 = _truthiness_key(second)
    if t1 is not None and t2 is not None:
        return t1[1] == t2[1] and t1[0] != t2[0]
    return False


def _is_tautological_elif(
    node: ast.If,
    parents: dict[int, ast.AST],
    raw: bytes,
    offsets: list[int],
) -> bool:
    """Return True for a terminal `elif` whose test complements its immediately preceding `if`."""
    if node.orelse:
        return False
    parent = parents.get(id(node))
    if not (isinstance(parent, ast.If) and len(parent.orelse) == 1 and parent.orelse[0] is node):
        return False
    span = _node_span(offsets, node)
    if span is None or raw[span[0] : span[0] + 4] != b"elif":
        return False
    return _are_exact_complements(parent.test, node.test)


def _line_context_snippets(
    raw: bytes,
    start: int,
    end: int,
    replacement: bytes,
    *,
    max_len: int = 120,
) -> tuple[str, str]:
    """Return concise before/after line context around a byte span so literals are unambiguous."""
    line_start = raw.rfind(b"\n", 0, start) + 1
    line_end = raw.find(b"\n", end)
    if line_end == -1:
        line_end = len(raw)

    orig_line = raw[line_start:line_end].decode("utf-8", "replace")
    mut_line = (raw[line_start:start] + replacement + raw[end:line_end]).decode("utf-8", "replace")
    orig_stripped = orig_line.strip()
    mut_stripped = mut_line.strip()
    if len(orig_stripped) <= max_len and len(mut_stripped) <= max_len:
        return orig_stripped, mut_stripped

    lead_ws = len(orig_line) - len(orig_line.lstrip())
    rel_start = max(0, len(raw[line_start:start].decode("utf-8", "replace")) - lead_ws)
    orig_tok_len = len(raw[start:end].decode("utf-8", "replace"))
    mut_tok_len = len(replacement.decode("utf-8", "replace"))
    half = max(16, (max_len - max(orig_tok_len, mut_tok_len)) // 2)
    win_start = max(0, rel_start - half)
    orig_slice = orig_stripped[win_start : win_start + max_len]
    mut_slice = mut_stripped[win_start : win_start + max_len]
    return orig_slice, mut_slice


def _make_mutant(
    raw: bytes,
    source: str,
    rel_path: str,
    line_no: int,
    operator: str,
    priority: int,
    start: int,
    end: int,
    replacement: bytes,
    orig_snippet: str,
    mut_snippet: str,
) -> MutantSpec | None:
    mut_bytes = raw[:start] + replacement + raw[end:]
    try:
        mut_src = mut_bytes.decode("utf-8")
        if mut_src == source:
            return None
        ast.parse(mut_src, filename=rel_path)
    except (UnicodeDecodeError, SyntaxError):
        return None
    diff = "".join(
        difflib.unified_diff(
            source.splitlines(keepends=True),
            mut_src.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            n=2,
        )
    )
    mid = hashlib.sha256(
        f"{rel_path}:{line_no}:{operator}:{orig_snippet}->{mut_snippet}".encode()
    ).hexdigest()[:12]
    col_offset = start - (raw.rfind(b"\n", 0, start) + 1)
    return MutantSpec(
        mutant_id=f"m_{mid}",
        file_path=rel_path,
        line_no=line_no,
        operator=operator,
        priority=priority,
        original_snippet=orig_snippet.strip()[:120],
        mutated_snippet=mut_snippet.strip()[:120],
        mutated_source=mut_src,
        unified_diff=diff,
        col_offset=col_offset,
    )


def _mutate_infix_token(
    raw: bytes,
    source: str,
    rel_path: str,
    offsets: list[int],
    node: ast.AST,
    left: ast.AST,
    right: ast.AST,
    line_no: int,
    old_tok: str,
    new_tok: str,
    op_name: str,
    priority: int,
    *,
    word_boundary: bool = False,
) -> MutantSpec | None:
    l_span = _node_span(offsets, left)
    r_span = _node_span(offsets, right)
    n_span = _node_span(offsets, node)
    if not (l_span and r_span and n_span):
        return None
    gap = raw[l_span[1] : r_span[0]].decode("utf-8", "replace")
    if word_boundary:
        m = re.search(rf"\b{old_tok}\b", gap)
        if not m:
            return None
        idx = m.start()
    else:
        idx = gap.find(old_tok)
        if idx == -1:
            return None
    g_start = l_span[1] + len(gap[:idx].encode("utf-8"))
    g_end = g_start + len(old_tok.encode("utf-8"))
    rep_bytes = new_tok.encode("utf-8")
    orig_expr = raw[n_span[0] : n_span[1]].decode("utf-8", "replace")
    mut_expr = (raw[n_span[0] : g_start] + rep_bytes + raw[g_end : n_span[1]]).decode(
        "utf-8", "replace"
    )
    return _make_mutant(
        raw,
        source,
        rel_path,
        line_no,
        op_name,
        priority,
        g_start,
        g_end,
        rep_bytes,
        orig_expr,
        mut_expr,
    )


def _is_node_targeted(
    node: ast.AST,
    skip_ids: set[int],
    changed_lines: set[int],
    uncov: set[int],
) -> bool:
    if id(node) in skip_ids:
        return False
    ln = getattr(node, "lineno", None)
    if not isinstance(ln, int):
        return False
    eln = getattr(node, "end_lineno", None)
    end_ln = eln if isinstance(eln, int) else ln
    node_lines = set(range(ln, end_ln + 1))
    if not (node_lines & changed_lines):
        return False
    return not (ln in uncov and not (node_lines - uncov))


RISK_TIER_HIGH = 100
RISK_TIER_MEDIUM = 50
RISK_TIER_LOW = 10
_GUARD_CLAUSE_BONUS = 3

_OPERATOR_WEIGHT: dict[str, int] = {
    "boundary_eq_to_ne": 9,
    "boundary_ne_to_eq": 9,
    "boundary_lt_to_le": 8,
    "boundary_le_to_lt": 8,
    "boundary_gt_to_ge": 8,
    "boundary_ge_to_gt": 8,
    "bool_and_to_or": 7,
    "bool_or_to_and": 7,
    "bool_drop_not": 6,
    "return_none": 5,
    "if_cond_false": 4,
    "if_cond_true": 4,
    "arith_add_to_sub": 3,
    "arith_sub_to_add": 3,
    "arith_mul_to_div": 3,
    "arith_div_to_mul": 3,
    "bool_true_to_false": 1,
    "bool_false_to_true": 1,
}

_REPR_METHODS = frozenset({"__repr__", "__str__", "__format__", "__rich_repr__"})
_LOG_METHODS = frozenset(
    {"debug", "info", "warning", "warn", "error", "exception", "critical", "log", "fatal"}
)
_TERMINAL_STMTS = (ast.Raise, ast.Return, ast.Continue, ast.Break)


@dataclass(frozen=True)
class _RiskContext:
    in_condition: bool = False
    in_guard_clause: bool = False
    in_branch: bool = False
    in_handler: bool = False
    in_raise: bool = False
    in_return: bool = False
    direct_return: bool = False
    in_function: bool = False
    in_logging: bool = False
    in_formatting: bool = False
    in_repr_method: bool = False


def _parent_map(tree: ast.AST) -> dict[int, ast.AST]:
    return {
        id(child): parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
    }


def _terminal_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _is_logging_call(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id == "print"
    if isinstance(func, ast.Attribute) and func.attr in _LOG_METHODS:
        owner = _terminal_name(func.value).lower()
        return "log" in owner or owner == "warnings"
    return False


def _is_str_format_call(call: ast.Call) -> bool:
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "format"
        and isinstance(func.value, ast.Constant)
        and isinstance(func.value.value, str)
    )


def _is_guard_clause(node: ast.If) -> bool:
    return bool(node.body) and isinstance(node.body[-1], _TERMINAL_STMTS)


def _risk_context(node: ast.AST, parents: dict[int, ast.AST]) -> _RiskContext:
    parent = parents.get(id(node))
    direct_return = isinstance(node, ast.Return) or isinstance(parent, ast.Return)
    flags: dict[str, bool] = {
        "in_return": isinstance(node, ast.Return),
        "direct_return": direct_return,
    }
    child: ast.AST = node
    while parent is not None:
        if isinstance(parent, (ast.If, ast.While, ast.IfExp)):
            if child is parent.test:
                flags["in_condition"] = True
                if isinstance(parent, ast.If) and _is_guard_clause(parent):
                    flags["in_guard_clause"] = True
            else:
                flags["in_branch"] = True
        elif isinstance(parent, ast.Assert):
            if child is parent.test:
                flags["in_condition"] = True
                flags["in_guard_clause"] = True
        elif isinstance(parent, ast.match_case):
            flags["in_condition" if child is parent.guard else "in_branch"] = True
        elif isinstance(parent, (ast.For, ast.AsyncFor)):
            if child is not parent.iter:
                flags["in_branch"] = True
        elif isinstance(parent, (ast.Try, ast.TryStar)):
            flags["in_branch"] = True
        elif isinstance(parent, ast.ExceptHandler):
            flags["in_handler"] = True
        elif isinstance(parent, ast.Raise):
            flags["in_raise"] = True
        elif isinstance(parent, ast.Return):
            flags["in_return"] = True
        elif isinstance(parent, ast.Call):
            if _is_logging_call(parent):
                flags["in_logging"] = True
            elif _is_str_format_call(parent):
                flags["in_formatting"] = True
        elif isinstance(parent, ast.JoinedStr):
            flags["in_formatting"] = True
        elif isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
            flags["in_function"] = True
            flags["in_repr_method"] = parent.name in _REPR_METHODS
            break
        elif isinstance(parent, ast.Lambda):
            flags["in_function"] = True
            break
        elif isinstance(parent, ast.ClassDef):
            break
        child, parent = parent, parents.get(id(parent))
    return _RiskContext(**flags)


def _risk_tier(node: ast.AST, operator: str, ctx: _RiskContext) -> tuple[int, list[str]]:
    if ctx.in_logging:
        return RISK_TIER_LOW, ["logging"]
    if ctx.in_repr_method:
        return RISK_TIER_LOW, ["repr_method"]
    if ctx.in_formatting:
        return RISK_TIER_LOW, ["formatting"]
    if ctx.in_condition:
        reasons = ["guard_condition"]
        if operator.startswith("boundary_"):
            reasons.append("boundary_comparison")
        elif operator.startswith("bool_") and operator.endswith(("_to_or", "_to_and", "_not")):
            reasons.append("boolean_inversion")
        if ctx.in_guard_clause:
            reasons.append("guard_clause")
        return RISK_TIER_HIGH, reasons
    if ctx.in_handler:
        return RISK_TIER_HIGH, ["exception_handler"]
    if ctx.in_raise:
        return RISK_TIER_HIGH, ["raise_guard"]
    if isinstance(node, ast.If):
        if _is_guard_clause(node):
            return RISK_TIER_HIGH, ["guard_clause"]
        return RISK_TIER_MEDIUM, ["control_flow_branch"]
    if ctx.in_return and ctx.in_branch:
        return RISK_TIER_HIGH, ["early_return"]
    if not ctx.in_function:
        return RISK_TIER_LOW, ["module_level"]
    if operator.startswith("bool_") and operator.endswith(("_true_to_false", "_false_to_true")):
        if ctx.direct_return:
            return RISK_TIER_MEDIUM, ["return_value"]
        return RISK_TIER_LOW, ["default_constant"]
    if operator.startswith("boundary_"):
        return RISK_TIER_MEDIUM, ["boundary_comparison"]
    if ctx.in_return:
        return RISK_TIER_MEDIUM, ["return_value"]
    if ctx.in_branch:
        return RISK_TIER_MEDIUM, ["control_flow_body"]
    return RISK_TIER_MEDIUM, ["core_logic"]


_TIER_NAMES = {RISK_TIER_HIGH: "high", RISK_TIER_MEDIUM: "medium", RISK_TIER_LOW: "low"}


def score_mutant_risk(
    node: ast.AST,
    operator: str,
    parents: dict[int, ast.AST],
) -> tuple[int, tuple[str, ...]]:
    """Return a deterministic integer risk score and reasons for a mutant at `node`."""
    ctx = _risk_context(node, parents)
    tier, reasons = _risk_tier(node, operator, ctx)
    bonus = _GUARD_CLAUSE_BONUS if "guard_clause" in reasons else 0
    score = tier + _OPERATOR_WEIGHT.get(operator, 0) + bonus
    return score, (f"tier_{_TIER_NAMES[tier]}", *reasons)


def generate_mutants(
    source: str,
    rel_path: str,
    changed_lines: set[int],
    *,
    uncovered_lines: set[int] | None = None,
) -> list[MutantSpec]:
    """Generate deterministic AST mutations overlapping `changed_lines`."""
    if not changed_lines:
        return []
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        return []

    raw = source.encode("utf-8")
    offsets = _line_byte_offsets(raw)
    skip_ids = _collect_skip_node_ids(tree)
    parents = _parent_map(tree)
    uncov = uncovered_lines or set()
    mutants: list[MutantSpec] = []
    seen_ids: set[str] = set()

    def _add(node: ast.AST, m: MutantSpec | None) -> None:
        if m is not None and m.mutant_id not in seen_ids:
            seen_ids.add(m.mutant_id)
            score, reasons = score_mutant_risk(node, m.operator, parents)
            mutants.append(replace(m, risk_score=score, risk_reasons=reasons))

    for node in ast.walk(tree):
        if not _is_node_targeted(node, skip_ids, changed_lines, uncov):
            continue
        ln = getattr(node, "lineno", None)
        if not isinstance(ln, int):
            continue

        if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
            op = node.ops[0]
            for op_cls, old_tok, new_tok, op_name in _CMP_SWAPS:
                if isinstance(op, op_cls):
                    _add(
                        node,
                        _mutate_infix_token(
                            raw,
                            source,
                            rel_path,
                            offsets,
                            node,
                            node.left,
                            node.comparators[0],
                            ln,
                            old_tok,
                            new_tok,
                            op_name,
                            1,
                        ),
                    )
                    break

        elif isinstance(node, ast.BoolOp) and len(node.values) >= 2:
            old_tok, new_tok, op_name = (
                ("and", "or", "bool_and_to_or")
                if isinstance(node.op, ast.And)
                else ("or", "and", "bool_or_to_and")
            )
            _add(
                node,
                _mutate_infix_token(
                    raw,
                    source,
                    rel_path,
                    offsets,
                    node,
                    node.values[0],
                    node.values[1],
                    ln,
                    old_tok,
                    new_tok,
                    op_name,
                    2,
                    word_boundary=True,
                ),
            )

        elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
            n_span = _node_span(offsets, node)
            if n_span:
                new_s, op_name = (
                    ("False", "bool_true_to_false")
                    if node.value
                    else ("True", "bool_false_to_true")
                )
                rep_bytes = new_s.encode("utf-8")
                orig_ctx, mut_ctx = _line_context_snippets(raw, n_span[0], n_span[1], rep_bytes)
                _add(
                    node,
                    _make_mutant(
                        raw,
                        source,
                        rel_path,
                        ln,
                        op_name,
                        2,
                        n_span[0],
                        n_span[1],
                        rep_bytes,
                        orig_ctx,
                        mut_ctx,
                    ),
                )

        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            n_span = _node_span(offsets, node)
            o_span = _node_span(offsets, node.operand)
            if n_span and o_span:
                orig_expr = raw[n_span[0] : n_span[1]].decode("utf-8", "replace")
                rep = f"({raw[o_span[0] : o_span[1]].decode('utf-8', 'replace')})"
                _add(
                    node,
                    _make_mutant(
                        raw,
                        source,
                        rel_path,
                        ln,
                        "bool_drop_not",
                        2,
                        n_span[0],
                        n_span[1],
                        rep.encode("utf-8"),
                        orig_expr,
                        rep,
                    ),
                )

        elif isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Add) and (
                _is_string_expr(node.left) or _is_string_expr(node.right)
            ):
                continue
            for bin_cls, old_tok, new_tok, op_name in _BINOP_SWAPS:
                if isinstance(node.op, bin_cls):
                    _add(
                        node,
                        _mutate_infix_token(
                            raw,
                            source,
                            rel_path,
                            offsets,
                            node,
                            node.left,
                            node.right,
                            ln,
                            old_tok,
                            new_tok,
                            op_name,
                            3,
                        ),
                    )
                    break

        elif isinstance(node, ast.Return) and node.value is not None:
            if isinstance(node.value, ast.Constant) and node.value.value is None:
                continue
            if (
                isinstance(node.value, ast.Constant)
                and node.value.value is False
                and _is_node_targeted(node.value, skip_ids, changed_lines, uncov)
                and _node_span(offsets, node.value) is not None
            ):
                continue
            v_span = _node_span(offsets, node.value)
            if v_span:
                orig_val = raw[v_span[0] : v_span[1]].decode("utf-8", "replace")
                _add(
                    node,
                    _make_mutant(
                        raw,
                        source,
                        rel_path,
                        ln,
                        "return_none",
                        4,
                        v_span[0],
                        v_span[1],
                        b"None",
                        f"return {orig_val}",
                        "return None",
                    ),
                )

        elif isinstance(node, ast.If) and not _is_guard_if(node):
            t_span = _node_span(offsets, node.test)
            if t_span:
                orig_cond = raw[t_span[0] : t_span[1]].decode("utf-8", "replace")
                tautological_true = _is_tautological_elif(node, parents, raw, offsets)
                for rep_s, op_name in (("False", "if_cond_false"), ("True", "if_cond_true")):
                    if orig_cond.strip() == rep_s:
                        continue
                    if op_name == "if_cond_true" and tautological_true:
                        continue
                    _add(
                        node,
                        _make_mutant(
                            raw,
                            source,
                            rel_path,
                            ln,
                            op_name,
                            4,
                            t_span[0],
                            t_span[1],
                            rep_s.encode("utf-8"),
                            f"if {orig_cond}:",
                            f"if {rep_s}:",
                        ),
                    )

    mutants.sort(key=lambda m: (m.priority, m.line_no, m.operator, m.mutant_id))
    return mutants
