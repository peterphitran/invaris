"""Stdlib Rust scanner that masks comments, string-like literals, and numbers."""

from __future__ import annotations

_HEX_PREFIXES = ("0x", "0X")


def _is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _block_comment_end(source: str, start: int) -> int:
    depth = 0
    i = start
    n = len(source)
    while i < n:
        pair = source[i : i + 2]
        if pair == "/*":
            depth += 1
            i += 2
        elif pair == "*/":
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    return n


def _string_end(source: str, body_start: int) -> int:
    i = body_start
    n = len(source)
    while i < n:
        ch = source[i]
        if ch == "\\":
            i += 2
        elif ch == '"':
            return i + 1
        else:
            i += 1
    return n


def _raw_string_end(source: str, after_prefix: int) -> int | None:
    i = after_prefix
    n = len(source)
    while i < n and source[i] == "#":
        i += 1
    if i >= n or source[i] != '"':
        return None
    closer = '"' + "#" * (i - after_prefix)
    end = source.find(closer, i + 1)
    return n if end == -1 else end + len(closer)


def _char_literal_end(source: str, quote: int) -> int | None:
    n = len(source)
    if quote + 1 >= n:
        return None
    first = source[quote + 1]
    if first == "\\":
        close = source.find("'", quote + 3)
        if close == -1 or "\n" in source[quote:close]:
            return None
        return close + 1
    if quote + 2 < n and source[quote + 2] == "'" and first not in "'\n":
        return quote + 3
    return None


def _number_end(source: str, start: int) -> int:
    n = len(source)
    hexadecimal = source.startswith(_HEX_PREFIXES, start)
    i = start + 1
    while i < n:
        ch = source[i]
        if _is_ident_char(ch):
            if (
                ch in "eE"
                and not hexadecimal
                and i + 2 < n
                and source[i + 1] in "+-"
                and source[i + 2].isdigit()
            ):
                i += 2
            i += 1
        elif ch == "." and i + 1 < n and source[i + 1].isdigit():
            i += 1
        else:
            break
    return i


def mask_non_code(source: str) -> str:
    """Return `source` with identical length and line structure but inert non-code regions.

    Comments become spaces, string and char literals keep only their opening quote,
    and numeric literals become runs of `0`, so operator scans never see their contents.
    """
    out = list(source)
    n = len(source)

    def blank(start: int, end: int, keep: str = "") -> None:
        for k in range(start, end):
            if out[k] != "\n":
                out[k] = " "
        if keep and start < n:
            out[start] = keep

    i = 0
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            line_end = source.find("\n", i)
            end = n if line_end == -1 else line_end
            blank(i, end)
            i = end
        elif ch == "/" and nxt == "*":
            end = _block_comment_end(source, i)
            blank(i, end)
            i = end
        elif ch == '"':
            end = _string_end(source, i + 1)
            blank(i, end, '"')
            i = end
        elif ch == "'":
            char_end = _char_literal_end(source, i)
            if char_end is None:
                i += 1
            else:
                blank(i, char_end, "'")
                i = char_end
        elif ch.isdigit():
            end = _number_end(source, i)
            for k in range(i, end):
                out[k] = "0"
            i = end
        elif ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and _is_ident_char(source[j]):
                j += 1
            word = source[i:j]
            literal_end: int | None = None
            quote = '"'
            if word in ("r", "br", "cr"):
                literal_end = _raw_string_end(source, j)
            elif word in ("b", "c") and source[j : j + 1] == '"':
                literal_end = _string_end(source, j + 1)
            elif word == "b" and source[j : j + 1] == "'":
                literal_end = _char_literal_end(source, j)
                quote = "'"
            if literal_end is None:
                i = j
            else:
                blank(i, literal_end, quote)
                i = literal_end
        else:
            i += 1
    return "".join(out)
