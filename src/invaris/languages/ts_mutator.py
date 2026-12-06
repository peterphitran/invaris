"""Deterministic, comment-and-literal-safe TypeScript and JavaScript mutation candidates."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Final

from invaris.languages.protocol import GenericMutant
from invaris.languages.ts_lexer import NON_CODE_KINDS, Token, line_of, line_starts, scan

RISK_TIER_HIGH: Final = 100
RISK_TIER_MEDIUM: Final = 50
RISK_TIER_LOW: Final = 10

_CONDITION_KEYWORDS: Final = frozenset({"if", "while", "for", "switch"})
_NON_OPERAND_KEYWORDS: Final = frozenset(
    {
        "return",
        "typeof",
        "case",
        "do",
        "else",
        "in",
        "of",
        "instanceof",
        "new",
        "delete",
        "void",
        "throw",
        "yield",
        "await",
        "extends",
        "function",
        "import",
        "export",
        "default",
    }
)
_LOGGER_PREFIXES: Final = ("console.", "logger.", "log.", "debug(")
_BOOLEAN_CONTEXT_PREVIOUS: Final = frozenset(
    {"return", "=", "(", ",", "?", "||", "&&", "!", "=>", "[", "??", "==", "===", "!=", "!=="}
)

_SWAPS: Final[dict[str, tuple[str, str]]] = {
    "===": ("!==", "boundary_eq3_to_ne3"),
    "!==": ("===", "boundary_ne3_to_eq3"),
    "==": ("!=", "boundary_eq_to_ne"),
    "!=": ("==", "boundary_ne_to_eq"),
    "<=": ("<", "boundary_le_to_lt"),
    ">=": (">", "boundary_ge_to_gt"),
    "&&": ("||", "bool_and_to_or"),
    "||": ("&&", "bool_or_to_and"),
    "??": ("||", "nullish_to_or"),
}
_SPACED_SWAPS: Final[dict[str, tuple[str, str]]] = {
    "<": ("<=", "boundary_lt_to_le"),
    ">": (">=", "boundary_gt_to_ge"),
}
_ARITHMETIC_SWAPS: Final[dict[str, tuple[str, str]]] = {
    "+": ("-", "arith_add_to_sub"),
    "-": ("+", "arith_sub_to_add"),
    "*": ("/", "arith_mul_to_div"),
    "/": ("*", "arith_div_to_mul"),
}
_OPERATOR_WEIGHT: Final[dict[str, int]] = {
    "boundary_eq3_to_ne3": 9,
    "boundary_ne3_to_eq3": 9,
    "boundary_eq_to_ne": 9,
    "boundary_ne_to_eq": 9,
    "boundary_lt_to_le": 8,
    "boundary_le_to_lt": 8,
    "boundary_gt_to_ge": 8,
    "boundary_ge_to_gt": 8,
    "bool_and_to_or": 7,
    "bool_or_to_and": 7,
    "nullish_to_or": 6,
    "return_true_to_false": 6,
    "return_false_to_true": 6,
    "bool_true_to_false": 4,
    "bool_false_to_true": 4,
    "arith_add_to_sub": 3,
    "arith_sub_to_add": 3,
    "arith_mul_to_div": 3,
    "arith_div_to_mul": 3,
}


@dataclass(frozen=True)
class _Site:
    token: Token
    replacement: str
    operator: str
    in_condition: bool
    in_return: bool
    logging: bool


def _adjacent_blank(source: str, token: Token) -> bool:
    before = source[token.start - 1] if token.start > 0 else " "
    after = source[token.end] if token.end < len(source) else " "
    return before.isspace() and after.isspace()


def _ends_operand(previous: Token | None) -> bool:
    if previous is None:
        return False
    if previous.kind in ("number", "string", "template", "regex"):
        return True
    if previous.kind == "ident":
        return previous.text not in _NON_OPERAND_KEYWORDS
    return previous.text in (")", "]", "++", "--")


def _starts_operand(following: Token | None) -> bool:
    if following is None:
        return False
    if following.kind == "punct":
        return following.text in ("(", "[", "!", "~", "{")
    return following.kind != "comment"


def _line_is_logging(source: str, starts: list[int], line: int) -> bool:
    begin = starts[line - 1]
    end = starts[line] if line < len(starts) else len(source)
    text = source[begin:end].lstrip()
    return text.startswith(_LOGGER_PREFIXES)


def _collect_sites(source: str) -> list[_Site]:
    tokens = [t for t in scan(source) if t.kind != "comment"]
    starts = line_starts(source)
    sites: list[_Site] = []
    brackets: list[str] = []
    return_open = False
    for index, token in enumerate(tokens):
        previous = tokens[index - 1] if index > 0 else None
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        if token.kind == "ident" and token.text == "return":
            return_open = True
        if token.kind == "punct":
            if token.text in ("(", "[", "{"):
                is_condition = (
                    token.text == "("
                    and previous is not None
                    and previous.kind == "ident"
                    and previous.text in _CONDITION_KEYWORDS
                )
                brackets.append("cond" if is_condition else token.text)
            elif token.text in (")", "]", "}") and brackets:
                brackets.pop()
            if token.text in ("{", "}", ";"):
                return_open = False
        if token.kind in NON_CODE_KINDS:
            continue
        replacement: str | None = None
        operator = ""
        if token.kind == "punct":
            if token.text in _SWAPS:
                replacement, operator = _SWAPS[token.text]
            elif token.text in _SPACED_SWAPS and _adjacent_blank(source, token):
                replacement, operator = _SPACED_SWAPS[token.text]
            elif (
                token.text in _ARITHMETIC_SWAPS
                and _ends_operand(previous)
                and _starts_operand(following)
            ):
                replacement, operator = _ARITHMETIC_SWAPS[token.text]
        elif token.kind == "ident" and token.text in ("true", "false"):
            prior = previous.text if previous is not None else ""
            allowed = prior in _BOOLEAN_CONTEXT_PREVIOUS or (
                prior == ":" and _is_ternary_colon(tokens, index - 1)
            )
            if allowed:
                replacement = "false" if token.text == "true" else "true"
                prefix = "return" if prior == "return" else "bool"
                operator = f"{prefix}_{token.text}_to_{replacement}"
        if replacement is None:
            continue
        line = line_of(starts, token.start)
        sites.append(
            _Site(
                token,
                replacement,
                operator,
                "cond" in brackets,
                return_open,
                _line_is_logging(source, starts, line),
            )
        )
    return sites


def _is_ternary_colon(tokens: list[Token], colon_index: int) -> bool:
    depth = 0
    for j in range(colon_index - 1, -1, -1):
        text = tokens[j].text if tokens[j].kind == "punct" else ""
        if text in (")", "]", "}"):
            depth += 1
        elif text in ("(", "[", "{"):
            if depth == 0:
                return False
            depth -= 1
        elif depth == 0 and text == "?":
            return True
        elif depth == 0 and text in (";", ","):
            return False
    return False


def _risk(site: _Site) -> tuple[int, tuple[str, ...]]:
    if site.logging:
        tier, name, reasons = RISK_TIER_LOW, "low", ["logging"]
    elif site.in_condition:
        reasons = ["guard_condition"]
        if site.operator.startswith("boundary_"):
            reasons.append("boundary_comparison")
        elif site.operator.startswith("bool_") and site.operator.endswith(("_to_or", "_to_and")):
            reasons.append("boolean_inversion")
        tier, name = RISK_TIER_HIGH, "high"
    elif site.in_return:
        tier, name, reasons = RISK_TIER_MEDIUM, "medium", ["return_value"]
    elif site.operator.startswith("boundary_"):
        tier, name, reasons = RISK_TIER_MEDIUM, "medium", ["boundary_comparison"]
    else:
        tier, name, reasons = RISK_TIER_MEDIUM, "medium", ["core_logic"]
    return tier + _OPERATOR_WEIGHT.get(site.operator, 0), (f"tier_{name}", *reasons)


def generate_ts_mutants(
    rel_path: str,
    source: str,
    target_lines: set[int],
) -> list[GenericMutant]:
    if not target_lines:
        return []
    starts = line_starts(source)
    mutants: dict[str, GenericMutant] = {}
    for site in _collect_sites(source):
        token = site.token
        line = line_of(starts, token.start)
        if line not in target_lines:
            continue
        col = token.start - starts[line - 1]
        digest = hashlib.sha256(
            f"{rel_path}:{line}:{col}:{site.operator}:{token.text}->{site.replacement}".encode()
        ).hexdigest()[:12]
        mutant_id = f"m_{digest}"
        score, reasons = _risk(site)
        mutants[mutant_id] = GenericMutant(
            mutant_id=mutant_id,
            rel_path=rel_path,
            line=line,
            col_offset=col,
            operator=site.operator,
            original=token.text,
            mutated=site.replacement,
            mutated_source=source[: token.start] + site.replacement + source[token.end :],
            risk_score=score,
            risk_reasons=reasons,
        )
    return sorted(mutants.values(), key=lambda m: (m.line, m.col_offset, m.operator, m.mutant_id))
