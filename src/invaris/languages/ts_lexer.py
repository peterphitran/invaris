"""Dependency-free TypeScript and JavaScript scanner separating code from comments and literals."""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal

TokenKind = Literal["ident", "number", "punct", "string", "template", "regex", "comment"]

NON_CODE_KINDS: Final = frozenset({"string", "template", "regex", "comment"})

_PUNCTUATION: Final = (
    ">>>=",
    "...",
    "===",
    "!==",
    "**=",
    "<<=",
    ">>=",
    ">>>",
    "&&=",
    "||=",
    "??=",
    "=>",
    "==",
    "!=",
    "<=",
    ">=",
    "&&",
    "||",
    "??",
    "?.",
    "++",
    "--",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
    "&=",
    "|=",
    "^=",
    "<<",
    ">>",
    "**",
)

_PUNCT_RE: Final = re.compile("|".join(re.escape(p) for p in _PUNCTUATION))
_IDENT_RE: Final = re.compile(r"#?(?:[^\W\d]|\$)[\w$]*")
_NUMBER_RE: Final = re.compile(
    r"0[xX][\da-fA-F_]+n?|0[bB][01_]+n?|0[oO][0-7_]+n?"
    r"|(?:\d[\d_]*\.?[\d_]*|\.\d[\d_]*)(?:[eE][+-]?\d+)?n?"
)
_REGEX_RE: Final = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/[A-Za-z]*")
_REGEX_PRECEDING_KEYWORDS: Final = frozenset(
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
    }
)
_REGEX_PRECEDING_CLOSERS: Final = frozenset({")", "]", "}"})
_STRUCTURAL_ONLY: Final = frozenset("{}()[];,")


@dataclass(frozen=True)
class Token:
    kind: TokenKind
    text: str
    start: int
    end: int


def _skip_string(src: str, start: int) -> int:
    quote = src[start]
    i = start + 1
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == "\\":
            i += 2
            continue
        if ch == quote:
            return i + 1
        if ch == "\n":
            return i
        i += 1
    return n


def _skip_template(src: str, start: int) -> int:
    i = start + 1
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == "\\":
            i += 2
        elif ch == "`":
            return i + 1
        elif ch == "$" and src.startswith("${", i):
            i = _skip_interpolation(src, i + 2)
        else:
            i += 1
    return n


def _skip_interpolation(src: str, start: int) -> int:
    depth = 1
    i = start
    n = len(src)
    while i < n:
        ch = src[i]
        if ch in "'\"":
            i = _skip_string(src, i)
        elif ch == "`":
            i = _skip_template(src, i)
        elif src.startswith("//", i):
            newline = src.find("\n", i)
            i = n if newline < 0 else newline
        elif src.startswith("/*", i):
            close = src.find("*/", i + 2)
            i = n if close < 0 else close + 2
        else:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
    return n


def _regex_allowed(previous: Token | None) -> bool:
    if previous is None:
        return True
    if previous.kind == "punct":
        return previous.text not in _REGEX_PRECEDING_CLOSERS
    if previous.kind == "ident":
        return previous.text in _REGEX_PRECEDING_KEYWORDS
    return False


def scan(source: str) -> list[Token]:
    tokens: list[Token] = []
    previous: Token | None = None
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if ch.isspace():
            i += 1
            continue
        token: Token
        if source.startswith("//", i):
            newline = source.find("\n", i)
            end = n if newline < 0 else newline
            token = Token("comment", source[i:end], i, end)
        elif source.startswith("/*", i):
            close = source.find("*/", i + 2)
            end = n if close < 0 else close + 2
            token = Token("comment", source[i:end], i, end)
        elif ch in "'\"":
            end = _skip_string(source, i)
            token = Token("string", source[i:end], i, end)
        elif ch == "`":
            end = _skip_template(source, i)
            token = Token("template", source[i:end], i, end)
        elif ch == "/" and _regex_allowed(previous) and (m := _REGEX_RE.match(source, i)):
            token = Token("regex", m.group(), i, m.end())
        elif (m := _NUMBER_RE.match(source, i)) and (ch.isdigit() or ch == "."):
            token = Token("number", m.group(), i, m.end())
        elif m := _IDENT_RE.match(source, i):
            token = Token("ident", m.group(), i, m.end())
        elif m := _PUNCT_RE.match(source, i):
            token = Token("punct", m.group(), i, m.end())
        else:
            token = Token("punct", ch, i, i + 1)
        tokens.append(token)
        if token.kind != "comment":
            previous = token
        i = token.end
    return tokens


def line_starts(source: str) -> list[int]:
    starts = [0]
    for match in re.finditer(r"\n", source):
        starts.append(match.end())
    return starts


def line_of(starts: list[int], offset: int) -> int:
    return bisect.bisect_right(starts, offset)


def executable_lines(source: str, tokens: list[Token] | None = None) -> dict[int, int]:
    scanned = scan(source) if tokens is None else tokens
    starts = line_starts(source)
    first_code: dict[int, int] = {}
    for token in scanned:
        if token.kind == "comment":
            continue
        if token.kind == "punct" and token.text in _STRUCTURAL_ONLY:
            continue
        first_code.setdefault(line_of(starts, token.start), token.start)
    return first_code


def utf16_converter(source: str) -> Callable[[int], int]:
    astral = [i for i, ch in enumerate(source) if ord(ch) > 0xFFFF]
    if not astral:
        return lambda offset: offset
    return lambda offset: offset + bisect.bisect_left(astral, offset)
