"""Deterministic syntax-aware Rust mutant generation over changed, covered lines."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass

from invaris.languages.protocol import GenericMutant
from invaris.languages.rust_lexer import mask_non_code

RISK_HIGH = 100
RISK_MEDIUM = 50

NON_OPERAND_KEYWORDS = frozenset(
    {
        "as",
        "break",
        "const",
        "dyn",
        "else",
        "for",
        "if",
        "impl",
        "in",
        "let",
        "loop",
        "match",
        "move",
        "mut",
        "ref",
        "return",
        "unsafe",
        "where",
        "while",
        "yield",
    }
)
DECLARATION_WORDS = re.compile(r"\b(?:fn|impl|where|trait|dyn|struct|enum|type|union)\b")
TEST_ATTRIBUTE = re.compile(
    r"#\s*\[\s*(?:cfg\s*\(\s*test\s*\)|(?:[A-Za-z_][\w]*::)*test\b[^\]]*)\]"
)
_WORD_BEFORE = re.compile(r"[A-Za-z_]\w*$")

_EQUALITY = re.compile(r"(?<![=!<>])(==|!=)(?!=)")
_BOUNDARY = re.compile(r"(?<=\s)(<=|>=|<|>)(?=\s)")
_LOGICAL = re.compile(r"&&|\|\|")
_BOOL = re.compile(r"\b(?:true|false)\b")
_ARITHMETIC = re.compile(r"([+\-*/])(=?)")
_OPTION_GUARD = re.compile(r"\.\s*(is_some|is_none|is_ok|is_err)(?=\s*\()")

_EQUALITY_SWAP = {"==": "!=", "!=": "=="}
_BOUNDARY_SWAP = {"<": "<=", "<=": "<", ">": ">=", ">=": ">"}
_LOGICAL_SWAP = {"&&": "||", "||": "&&"}
_BOOL_SWAP = {"true": "false", "false": "true"}
_ARITHMETIC_SWAP = {"+": "-", "-": "+", "*": "/", "/": "*"}
_GUARD_SWAP = {
    "is_some": "is_none",
    "is_none": "is_some",
    "is_ok": "is_err",
    "is_err": "is_ok",
}


@dataclass(frozen=True)
class _Candidate:
    start: int
    end: int
    replacement: str
    operator: str
    risk_score: int
    risk_reason: str


def _prev_non_space(masked: str, index: int) -> int:
    i = index - 1
    while i >= 0 and masked[i].isspace():
        i -= 1
    return i


def _next_non_space(masked: str, index: int) -> int:
    i = index
    while i < len(masked) and masked[i].isspace():
        i += 1
    return i


def _ends_operand(masked: str, index: int) -> bool:
    prev = _prev_non_space(masked, index)
    if prev < 0:
        return False
    ch = masked[prev]
    if ch in ")]\"'?":
        return True
    if ch.isalnum() or ch == "_":
        word = _WORD_BEFORE.search(masked[: prev + 1])
        return word is None or word.group(0) not in NON_OPERAND_KEYWORDS
    return False


def _starts_operand(masked: str, index: int) -> bool:
    nxt = _next_non_space(masked, index)
    if nxt >= len(masked):
        return False
    ch = masked[nxt]
    return ch.isalnum() or ch in "_([\"'&*!-"


def _statement_text(masked: str, index: int) -> str:
    start = max(
        masked.rfind(";", 0, index), masked.rfind("{", 0, index), masked.rfind("}", 0, index)
    )
    return masked[start + 1 : index]


def _test_ranges(masked: str) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for match in TEST_ATTRIBUTE.finditer(masked):
        i = match.end()
        n = len(masked)
        while i < n and masked[i] not in "{;":
            i += 1
        if i >= n:
            ranges.append((match.start(), n))
        elif masked[i] == ";":
            ranges.append((match.start(), i + 1))
        else:
            depth = 0
            j = i
            while j < n:
                if masked[j] == "{":
                    depth += 1
                elif masked[j] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            ranges.append((match.start(), min(j + 1, n)))
    return ranges


def _equality(masked: str) -> Iterator[_Candidate]:
    for m in _EQUALITY.finditer(masked):
        yield _Candidate(
            m.start(), m.end(), _EQUALITY_SWAP[m.group(1)], "equality_flip", RISK_HIGH, "equality"
        )


def _boundary(masked: str) -> Iterator[_Candidate]:
    for m in _BOUNDARY.finditer(masked):
        if not _ends_operand(masked, m.start()) or not _starts_operand(masked, m.end()):
            continue
        if m.group(1) in "<>" and DECLARATION_WORDS.search(_statement_text(masked, m.start())):
            continue
        yield _Candidate(
            m.start(),
            m.end(),
            _BOUNDARY_SWAP[m.group(1)],
            "boundary_flip",
            RISK_HIGH,
            "boundary_comparison",
        )


def _logical(masked: str) -> Iterator[_Candidate]:
    for m in _LOGICAL.finditer(masked):
        if masked[m.end() : m.end() + 1] == m.group(0)[-1] or not _ends_operand(masked, m.start()):
            continue
        yield _Candidate(
            m.start(), m.end(), _LOGICAL_SWAP[m.group(0)], "logical_flip", RISK_HIGH, "logical"
        )


def _booleans(masked: str) -> Iterator[_Candidate]:
    for m in _BOOL.finditer(masked):
        yield _Candidate(
            m.start(), m.end(), _BOOL_SWAP[m.group(0)], "bool_flip", RISK_MEDIUM, "bool_literal"
        )


def _arithmetic(masked: str) -> Iterator[_Candidate]:
    for m in _ARITHMETIC.finditer(masked):
        op, assign = m.group(1), m.group(2)
        if op == "-" and masked[m.end() : m.end() + 1] == ">":
            continue
        if not _ends_operand(masked, m.start()) or not _starts_operand(masked, m.end()):
            continue
        if DECLARATION_WORDS.search(_statement_text(masked, m.start())):
            continue
        yield _Candidate(
            m.start(),
            m.end(),
            _ARITHMETIC_SWAP[op] + assign,
            "arithmetic_flip",
            RISK_MEDIUM,
            "arithmetic",
        )


def _option_guards(masked: str) -> Iterator[_Candidate]:
    for m in _OPTION_GUARD.finditer(masked):
        yield _Candidate(
            m.start(1),
            m.end(1),
            _GUARD_SWAP[m.group(1)],
            "option_guard_flip",
            RISK_HIGH,
            "option_result_guard",
        )


_SCANNERS = (_equality, _boundary, _logical, _booleans, _arithmetic, _option_guards)


def _mutant_id(rel_path: str, line: int, col: int, candidate: _Candidate, original: str) -> str:
    digest = hashlib.sha256(
        f"{rel_path}:{line}:{col}:{candidate.operator}:{original}->{candidate.replacement}".encode()
    ).hexdigest()[:12]
    return f"m_{digest}"


def generate_rust_mutants(
    rel_path: str, source: str, target_lines: set[int]
) -> list[GenericMutant]:
    if not target_lines:
        return []
    masked = mask_non_code(source)
    excluded = _test_ranges(masked)
    attribute_lines = {
        number
        for number, text in enumerate(masked.splitlines(), start=1)
        if text.lstrip().startswith("#")
    }
    seen: set[tuple[int, int, str]] = set()
    mutants: list[GenericMutant] = []
    for scanner in _SCANNERS:
        for candidate in scanner(masked):
            key = (candidate.start, candidate.end, candidate.replacement)
            if key in seen:
                continue
            line = source.count("\n", 0, candidate.start) + 1
            if line not in target_lines or line in attribute_lines:
                continue
            if any(lo <= candidate.start < hi for lo, hi in excluded):
                continue
            seen.add(key)
            original = source[candidate.start : candidate.end]
            col = candidate.start - (source.rfind("\n", 0, candidate.start) + 1)
            mutated_source = (
                source[: candidate.start] + candidate.replacement + source[candidate.end :]
            )
            if mutated_source == source:
                continue
            mutants.append(
                GenericMutant(
                    mutant_id=_mutant_id(rel_path, line, col, candidate, original),
                    rel_path=rel_path,
                    line=line,
                    col_offset=col,
                    operator=candidate.operator,
                    original=original,
                    mutated=candidate.replacement,
                    mutated_source=mutated_source,
                    risk_score=candidate.risk_score,
                    risk_reasons=(candidate.risk_reason,),
                )
            )
    mutants.sort(key=lambda m: (m.line, m.col_offset, m.operator, m.mutant_id))
    return mutants
