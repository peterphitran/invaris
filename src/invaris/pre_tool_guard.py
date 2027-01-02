"""Fast, pure-stdlib PreToolUse guard blocking protected-path edits and raw verify bypasses.

Hot-path constraints:
  - Zero subprocess calls.
  - Zero sqlite3, funnel, or mutator imports.
  - Pure stdlib parsing (`json`, `pathlib`, `re`, `shlex`, `tomllib` via `invaris.contract`).

Claude Code PreToolUse hook semantics:
  - Non-Bash tools (unless Edit/Write/MultiEdit targets a protected path), empty commands,
    and repos without `.invaris/contract.toml` return allowed (exit 0).
  - Malformed or non-object stdin JSON fails safe (allowed, exit 0) so unexpected client
    framing never bricks an interactive session.
  - Policy denials return exit code 2, print structured `hookSpecificOutput` JSON with
    `permissionDecision: "deny"` to stdout, and write the denial reason to stderr.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import NamedTuple

from invaris.contract import (
    Contract,
    ContractError,
    PreToolUseHookConfig,
    load_contract,
    matches_any_glob,
)
from invaris.contract_location import ContractLocation, find_contract_location
from invaris.languages.ids import AUTO_LANGUAGES, SUPPORTED_LANGUAGES
from invaris.paths import literal_glob_prefix, strip_dot_slash, to_repo_rel_posix

_OUTPUT_REDIR_OPS = frozenset({">", ">>", ">|", "&>", "&>>", "<>"})
_SIMPLE_MUTATORS = frozenset({"tee", "rm", "unlink", "mv", "truncate", "touch"})
_REMOVERS = frozenset({"rm", "unlink"})
_GIT_MUTATORS = frozenset({"checkout", "restore", "rm", "mv"})
_INLINE_WRITE_RE = re.compile(
    r"(?:\.(?:write(?:_text|_bytes|lines)?|unlink|truncate)\s*\("
    r"|\bopen\s*\([^,)]+,\s*(?:mode\s*=\s*)?['\"][^'\"]*[wax+][^'\"]*['\"]"
    r"|\b(?:os|shutil)\.(?:remove|unlink|rename|replace|copy|move)\s*\("
    r"|\b(?:writeFile(?:Sync)?|appendFileSync|unlinkSync|rmSync)\s*\("
    r"|\bFile\.(?:write|delete|unlink)\b|\bunlink\b)"
)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_REDIR_OP_RE = re.compile(r"^\d*(?:>>?|>\||<<?|<&|>&|<>|&>>?)")
_SHORT_C_FLAG_RE = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")
_GLOB_CHARS = frozenset("*?[")
_CWD_SPELLING_RE = re.compile(r"^(?:\$PWD|\$\{PWD\}|~\+)(?=/|$)")
_PWD_SUBSTITUTION_RE = re.compile(r"\$\(\s*pwd\s*\)|`\s*pwd\s*`")

_SHELL_SEPARATORS = frozenset({"&&", "||", ";", "|", "&", "\n", "(", ")"})
_SHELL_KEYWORDS = frozenset(
    {
        "if",
        "then",
        "elif",
        "else",
        "do",
        "while",
        "until",
        "!",
        "time",
        "exec",
        "command",
        "builtin",
    }
)
_SHELL_BINARIES = frozenset({"sh", "bash", "zsh", "dash", "ash", "ksh", "fish"})
_PYTHON_BINARIES = frozenset({"python", "python3", "pypy", "pypy3"})
_RUN_WRAPPERS = frozenset({"poetry", "pdm", "pipenv", "hatch", "rye"})
_NODE_EXEC_RUNNERS = frozenset({"npx", "pnpx", "bunx"})
_JS_PKG_MANAGERS = frozenset({"npm", "pnpm", "yarn", "bun"})
_JS_DIRECT_TOOLS = frozenset({"tsc", "vitest", "jest", "eslint", "biome"})
_JS_BLOCKED_SCRIPTS = frozenset(
    {"test", "lint", "typecheck", "type-check", "check", "format", "fmt"}
)
_JS_FORMAT_SCRIPTS = frozenset({"format", "fmt"})


class _ScopedFixer(NamedTuple):
    """Options that never widen a format or lint-fix run past the files it names."""

    value_flags: frozenset[str]
    switches: frozenset[str]
    suffixes: tuple[str, ...]
    required: frozenset[str]
    hint: str


_RUFF_SHARED_VALUE_FLAGS = frozenset(
    {
        "--config",
        "--line-length",
        "--target-version",
        "--exclude",
        "--extend-exclude",
        "--cache-dir",
        "--output-format",
        "--color",
    }
)
_RUFF_SHARED_SWITCHES = frozenset(
    {
        "--preview",
        "--no-preview",
        "--no-cache",
        "--force-exclude",
        "--no-force-exclude",
        "--isolated",
        "-q",
        "--quiet",
        "-s",
        "--silent",
        "-v",
        "--verbose",
        "-n",
    }
)
_BIOME_VALUE_FLAGS = frozenset(
    {
        "--config-path",
        "--indent-style",
        "--indent-width",
        "--line-width",
        "--line-ending",
        "--log-level",
        "--log-kind",
        "--max-diagnostics",
        "--colors",
    }
)
_BIOME_SWITCHES = frozenset({"--write", "--fix", "--verbose", "--no-errors-on-unmatched"})
_BIOME_SUFFIXES = (
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".json",
    ".jsonc",
    ".css",
)
_BIOME_WRITE = frozenset({"--write", "--fix"})
# `--add-noqa` and `--unsafe-fixes` are left out on purpose: one inserts suppressions and the
# other may change behavior.
_SCOPED_FIXERS = {
    ("ruff", "format"): _ScopedFixer(
        value_flags=_RUFF_SHARED_VALUE_FLAGS | {"--extension", "--range"},
        switches=_RUFF_SHARED_SWITCHES,
        suffixes=(".py", ".pyi"),
        required=frozenset(),
        hint="ruff format",
    ),
    ("ruff", "check"): _ScopedFixer(
        value_flags=_RUFF_SHARED_VALUE_FLAGS
        | {"--select", "--extend-select", "--ignore", "--extend-ignore", "--extension"},
        switches=_RUFF_SHARED_SWITCHES
        | {"--fix", "--fix-only", "--show-fixes", "-e", "--exit-zero"},
        suffixes=(".py", ".pyi"),
        required=frozenset({"--fix", "--fix-only"}),
        hint="ruff check --fix",
    ),
    ("biome", "format"): _ScopedFixer(
        _BIOME_VALUE_FLAGS, _BIOME_SWITCHES, _BIOME_SUFFIXES, _BIOME_WRITE, "biome format --write"
    ),
    ("biome", "check"): _ScopedFixer(
        _BIOME_VALUE_FLAGS, _BIOME_SWITCHES, _BIOME_SUFFIXES, _BIOME_WRITE, "biome check --write"
    ),
    ("biome", "lint"): _ScopedFixer(
        _BIOME_VALUE_FLAGS, _BIOME_SWITCHES, _BIOME_SUFFIXES, _BIOME_WRITE, "biome lint --write"
    ),
}
_NAMED_FILE_HINTS = {f"{tool} {sub}": fixer.hint for (tool, sub), fixer in _SCOPED_FIXERS.items()}
_SUBCOMMAND_VALUE_FLAGS = {"ruff": frozenset({"--config"}), "biome": frozenset({"--config-path"})}
_UNSAFE_PATH_CHARS = frozenset("*?[$`")
_RUFF_NON_VERIFY_SUBCMDS = frozenset(
    {"rule", "linter", "clean", "version", "help", "server", "analyze", "config"}
)
_RUST_BLOCKED_SUBCMDS = frozenset({"test", "check", "clippy", "llvm-cov", "nextest"})
_HELP_VERSION_FLAGS = frozenset({"--help", "-h", "--version", "-V"})
_AUTO_MARKERS: dict[str, tuple[str, ...]] = {
    "python": ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "pytest.ini"),
    "typescript": (
        "package.json",
        "tsconfig.json",
        "vitest.config.ts",
        "vitest.config.js",
        "jest.config.js",
        "jest.config.ts",
        "biome.json",
        "biome.jsonc",
    ),
    "rust": ("Cargo.toml",),
}
_HEREDOC_RUNNERS = (
    _SHELL_BINARIES | _PYTHON_BINARIES | {"node", "deno", "bun", "ruby", "perl", "php"}
) | {"eval", "xargs", "/dev/stdin"}
_HEREDOC_WORD_SPLIT_RE = re.compile(r"[\s;&|()<>`$\"']+")
_HEREDOC_WORD_END = frozenset(" \t\n;&|()<>")
_DIR_CHANGE_UNRESOLVABLE = frozenset({"popd", "source", ".", "eval"})
_CD_UNRESOLVABLE_CHARS = frozenset("$`~*?[{\\")
_IN_DOUBLE_QUOTES = '"'
_IN_PARENS = ")"
_MAX_UNWRAP_DEPTH = 12
_MAX_RECURSION_DEPTH = 6


class _InPlaceEditor(NamedTuple):
    script_letters: str
    value_letters: str
    script_long_options: tuple[str, ...] = ()


_IN_PLACE_EDITORS = {
    "sed": _InPlaceEditor("ef", "il", ("--expression", "--file")),
    "perl": _InPlaceEditor("eE", "iIMmlx0CdDF"),
    "ruby": _InPlaceEditor("e", "iIrCEFKTWx0"),
}


class _UnmodeledShell(Exception):
    pass


class _HeredocWord(NamedTuple):
    delimiter: str
    quoted: bool
    end: int


class _PendingHeredoc(NamedTuple):
    delimiter: str
    strip_tabs: bool
    quoted: bool


class _HeredocBody(NamedTuple):
    text: str
    substitutions_run: bool


class _HeredocCut(NamedTuple):
    text: str
    bodies: list[_HeredocBody]


class _ShellText(NamedTuple):
    command: str
    substitutions: list[str]
    scripts: list[str]


class _ShellDir(NamedTuple):
    cd_from: Path | None
    entered_by_cd: bool = False

    @property
    def resolve_from(self) -> Path | None:
        return self.cd_from if self.entered_by_cd else None

    def operand_read_dirs(self, repo_root: Path | None) -> list[Path]:
        candidates = (self.resolve_from or repo_root, self.cd_from)
        return [base for base in dict.fromkeys(candidates) if base is not None]


_UNKNOWN_DIR = _ShellDir(None)


class _ProtectedHit(NamedTuple):
    path: str
    removed: str | None = None

    @property
    def names_glob_text(self) -> bool:
        return self.removed is None and not _GLOB_CHARS.isdisjoint(self.path)

    def describe(self) -> str:
        if self.removed is None:
            return f"targeting protected path `{self.path}`"
        return f"removing `{self.removed}`, which covers protected path `{self.path}`"


_CoverMatcher = Callable[[str, Sequence[str], Sequence[Path], Sequence[Path]], _ProtectedHit | None]


class _DirChange(NamedTuple):
    changes_dir: bool
    new_dir: Path | None


_NO_DIR_CHANGE = _DirChange(False, None)
_UNKNOWN_DIR_CHANGE = _DirChange(True, None)


class _AndOrList(NamedTuple):
    start: _ShellDir
    pos: int = 0
    changed_dir: bool = False
    has_or: bool = False
    cd_may_fail: bool = False


@dataclass(frozen=True)
class BlockedCommand:
    label: str
    is_formatter: bool = False


def deny_response(reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def find_enclosing_contract(start_dir: Path) -> ContractLocation | None:
    try:
        current = start_dir.resolve()
    except OSError:
        return None
    if current.is_file():
        current = current.parent
    while True:
        if (location := find_contract_location(current)) is not None:
            return location
        if (current / ".git").exists():
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def resolve_guard_languages(repo_root: Path, contract: Contract) -> frozenset[str]:
    """Return active language IDs for guard rules without running subprocesses."""
    configured = contract.project.languages
    if configured != (AUTO_LANGUAGES,):
        return frozenset(configured)
    detected = {
        lang
        for lang, markers in _AUTO_MARKERS.items()
        if any((repo_root / name).is_file() for name in markers)
    }
    return frozenset(detected) if detected else frozenset(SUPPORTED_LANGUAGES)


def _bin_name(token: str) -> str:
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name


def _is_python_bin(name: str) -> bool:
    if name in _PYTHON_BINARIES:
        return True
    return bool(re.fullmatch(r"python3(?:\.\d+)?", name))


def _extract_substitutions(text: str, *, unquoted_heredoc_body: bool = False) -> list[str]:
    """Extract inner command strings from unquoted/double-quoted `$(...)` and backticks."""
    found: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if unquoted_heredoc_body and ch in "'\"":
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single and ch == "$" and i + 1 < n and text[i + 1] == "(":
            depth = 1
            j = i + 2
            sub_single = False
            sub_double = False
            while j < n and depth > 0:
                c = text[j]
                if c == "\\" and not sub_single and j + 1 < n:
                    j += 2
                    continue
                if c == "'" and not sub_double:
                    sub_single = not sub_single
                elif c == '"' and not sub_single:
                    sub_double = not sub_double
                elif not sub_single and not sub_double:
                    if c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                        if depth == 0:
                            break
                j += 1
            if depth == 0:
                inner = text[i + 2 : j].strip()
                if inner:
                    found.append(inner)
                i = j + 1
                continue
        if not in_single and ch == "`":
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "`":
                    break
                j += 1
            if j < n:
                inner = text[i + 1 : j].strip()
                if inner:
                    found.append(inner)
                i = j + 1
                continue
        i += 1
    return found


def _read_heredoc_word(command: str, i: int) -> _HeredocWord:
    n = len(command)
    while i < n and command[i] in " \t":
        i += 1
    word: list[str] = []
    quoted = False
    while i < n and command[i] not in _HEREDOC_WORD_END:
        ch = command[i]
        if ch in "'\"":
            close = command.find(ch, i + 1)
            if close == -1:
                raise _UnmodeledShell
            word.append(command[i + 1 : close])
            quoted, i = True, close + 1
        elif ch == "\\" and i + 1 < n:
            word.append(command[i + 1])
            quoted, i = True, i + 2
        else:
            word.append(ch)
            i += 1
    if not word:
        raise _UnmodeledShell
    return _HeredocWord("".join(word), quoted, i)


def _cut_heredoc_bodies(command: str) -> _HeredocCut:
    if re.search(r"\besac\b", command):
        raise _UnmodeledShell
    out: list[str] = []
    bodies: list[_HeredocBody] = []
    pending: list[_PendingHeredoc] = []
    stack: list[str] = []
    start = i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if ch == "\\":
            i += 2
            continue
        if stack and stack[-1] == _IN_DOUBLE_QUOTES:
            if ch == "`" or command.startswith("$((", i):
                raise _UnmodeledShell
            if ch == '"':
                stack.pop()
            elif command.startswith("$(", i):
                stack.append(_IN_PARENS)
                i += 1
            i += 1
            continue
        if ch == "'" or command.startswith("$'", i):
            j = i + 1 if ch == "'" else i + 2
            while j < n and command[j] != "'":
                j += 2 if ch == "$" and command[j] == "\\" else 1
            if j >= n:
                raise _UnmodeledShell
            i = j + 1
            continue
        if ch == "`" or command.startswith(("((", "$(("), i):
            raise _UnmodeledShell
        if ch == '"' or ch == "(":
            stack.append(_IN_DOUBLE_QUOTES if ch == '"' else _IN_PARENS)
        elif ch == ")" and stack:
            stack.pop()
        elif ch == "#" and (i == 0 or command[i - 1] in " \t\n;&|()"):
            newline = command.find("\n", i)
            i = n if newline == -1 else newline
            continue
        elif command.startswith("<<<", i):
            i += 3
            continue
        elif command.startswith("<<", i):
            strip_tabs = command.startswith("<<-", i)
            word = _read_heredoc_word(command, i + 3 if strip_tabs else i + 2)
            i = word.end
            pending.append(_PendingHeredoc(word.delimiter, strip_tabs, word.quoted))
            continue
        elif ch == "\n" and pending:
            out.append(command[start : i + 1])
            pos = i + 1
            for heredoc in pending:
                body_start = pos
                while True:
                    if pos >= n:
                        raise _UnmodeledShell
                    end = command.find("\n", pos)
                    end = n if end == -1 else end
                    line = command[pos:end]
                    pos = end + 1
                    if (line.lstrip("\t") if heredoc.strip_tabs else line) == heredoc.delimiter:
                        break
                bodies.append(_HeredocBody(command[body_start:pos], not heredoc.quoted))
            pending.clear()
            start = i = pos
            continue
        i += 1
    out.append(command[start:])
    return _HeredocCut("".join(out), bodies)


def _may_run_heredoc_body(text: str) -> bool:
    for word in _HEREDOC_WORD_SPLIT_RE.split(text):
        name = _bin_name(word)
        if word in _HEREDOC_RUNNERS or name in _HEREDOC_RUNNERS or _is_python_bin(name):
            return True
    return False


def _without_heredoc_bodies(command: str) -> _ShellText:
    if "<<" not in command:
        return _ShellText(command, _extract_substitutions(command), [])
    try:
        cut = _cut_heredoc_bodies(command)
    except _UnmodeledShell:
        scripts = [command] if _may_run_heredoc_body(command) else []
        return _ShellText(command, _extract_substitutions(command), scripts)
    if _may_run_heredoc_body(cut.text):
        bodies = [body.text for body in cut.bodies]
        return _ShellText(command, _extract_substitutions(command), bodies)
    subs = _extract_substitutions(cut.text)
    for body in cut.bodies:
        if body.substitutions_run:
            subs.extend(_extract_substitutions(body.text, unquoted_heredoc_body=True))
    return _ShellText(cut.text, subs, [])


def _split_with_quotes_as_text(command: str) -> list[str]:
    """Tokenize quoting shlex cannot close (`$'it\\'s'`), which Bash accepts."""
    parts = command.split("`")
    command = "".join(p + "()"[i % 2] for i, p in enumerate(parts[:-1])) + parts[-1]
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
    lexer.whitespace = " \t\r"
    lexer.commenters = lexer.quotes = lexer.escape = ""
    lexer.wordchars += "$+^%@,{}[]~!=:/.-'\"\\#"
    return [tok for raw in lexer if (tok := raw.strip("'\""))]


def _split_shell_items(command: str) -> list[list[str] | str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
    lexer.whitespace = " \t\r"
    lexer.commenters = "#"
    lexer.wordchars += "$+^%@,{}[]~!=:/.-"
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = _split_with_quotes_as_text(command)

    items: list[list[str] | str] = []
    current: list[str] = []
    for tok in tokens:
        if tok in _SHELL_SEPARATORS or (tok and set(tok) <= set(";&|()\n")):
            if current:
                items.append(current)
                current = []
            # shlex glues adjacent operators (e.g. `)&&`); split them back apart.
            i = 0
            while i < len(tok):
                pair = tok[i : i + 2]
                if pair in ("&&", "||", ";;", "|&"):
                    items.append(pair[0] if pair in (";;", "|&") else pair)
                    i += 2
                else:
                    items.append(tok[i])
                    i += 1
            continue
        current.append(tok)
    if current:
        items.append(current)
    return items


def _split_shell_segments(command: str) -> list[list[str]]:
    """Split a shell command string on unquoted control operators using `shlex`."""
    return [item for item in _split_shell_items(command) if isinstance(item, list)]


def _strip_redirections(tokens: Sequence[str]) -> list[str]:
    out: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.isdigit() and i + 1 < n and _REDIR_OP_RE.fullmatch(tokens[i + 1]):
            i += 1
            continue
        if _REDIR_OP_RE.match(tok):
            if _REDIR_OP_RE.fullmatch(tok) and i + 1 < n:
                i += 2
            else:
                i += 1
            continue
        out.append(tok)
        i += 1
    return out


def _skip_flags(
    tokens: Sequence[str],
    start: int,
    *,
    value_flags: frozenset[str],
) -> int:
    i = start
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            return i + 1
        if not tok.startswith("-") or tok == "-":
            return i
        if tok in value_flags and i + 1 < n:
            i += 2
            continue
        i += 1
    return i


def _extract_shell_c_script(tokens: Sequence[str]) -> str | None:
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            return None
        if not tok.startswith("-"):
            return None
        if _SHORT_C_FLAG_RE.match(tok):
            return tokens[i + 1] if i + 1 < n else None
        if re.fullmatch(r"[-+][A-Za-z]*o", tok) and i + 1 < n:
            i += 2
            continue
        i += 1
    return None


def _unwrap_segment(tokens: Sequence[str]) -> tuple[list[str], str | None]:
    """Strip shell prefixes and runner wrappers; return `(argv, nested_shell_script)`."""
    argv = _strip_redirections(tokens)
    for _ in range(_MAX_UNWRAP_DEPTH):
        while argv and (argv[0] in _SHELL_KEYWORDS or _ENV_ASSIGN_RE.match(argv[0])):
            argv = argv[1:]
        if not argv:
            return [], None

        head = _bin_name(argv[0])

        if head == "env":
            idx = _skip_flags(argv, 1, value_flags=frozenset({"-u", "--unset", "-C", "--chdir"}))
            while idx < len(argv) and _ENV_ASSIGN_RE.match(argv[idx]):
                idx += 1
            argv = argv[idx:]
            continue

        if head in ("nohup", "sudo"):
            idx = _skip_flags(argv, 1, value_flags=frozenset({"-u", "-g", "-C"}))
            argv = argv[idx:]
            continue

        if head == "nice":
            idx = _skip_flags(argv, 1, value_flags=frozenset({"-n", "--adjustment"}))
            argv = argv[idx:]
            continue

        if head == "timeout":
            idx = _skip_flags(argv, 1, value_flags=frozenset({"-s", "--signal", "-k"}))
            if idx < len(argv):
                idx += 1
            argv = argv[idx:]
            continue

        if head == "xargs":
            idx = _skip_flags(
                argv,
                1,
                value_flags=frozenset({"-n", "-P", "-I", "-L", "-s", "-d", "-E", "--max-args"}),
            )
            argv = argv[idx:]
            continue

        if head in _SHELL_BINARIES:
            script = _extract_shell_c_script(argv)
            if script is not None:
                return [], script
            return argv, None

        if _is_python_bin(head):
            idx = 1
            while idx < len(argv) and argv[idx].startswith("-"):
                flag = argv[idx]
                if flag == "-m" and idx + 1 < len(argv):
                    argv = [argv[idx + 1], *argv[idx + 2 :]]
                    break
                if flag in ("-c", "--"):
                    return argv, None
                if flag in ("-W", "-X") and idx + 1 < len(argv):
                    idx += 2
                    continue
                idx += 1
            else:
                return argv, None
            continue

        if head == "uv":
            idx = _skip_flags(
                argv,
                1,
                value_flags=frozenset({"--directory", "--project", "--config-file", "--cache-dir"}),
            )
            if idx < len(argv) and argv[idx] == "run":
                next_idx = idx + 1
                uv_run_val_flags = frozenset(
                    {
                        "-p",
                        "--python",
                        "--with",
                        "--with-editable",
                        "--with-requirements",
                        "--extra",
                        "--group",
                        "--directory",
                        "--project",
                    }
                )
                while next_idx < len(argv):
                    tok = argv[next_idx]
                    if tok == "--":
                        next_idx += 1
                        break
                    if tok in ("-m", "--module") and next_idx + 1 < len(argv):
                        next_idx += 1
                        break
                    if not tok.startswith("-") or tok == "-":
                        break
                    if tok in uv_run_val_flags and next_idx + 1 < len(argv):
                        next_idx += 2
                        continue
                    next_idx += 1
                argv = argv[next_idx:]
                continue
            if idx + 1 < len(argv) and argv[idx] == "tool" and argv[idx + 1] == "run":
                next_idx = _skip_flags(
                    argv,
                    idx + 2,
                    value_flags=frozenset({"--from", "--with", "-p", "--python"}),
                )
                argv = argv[next_idx:]
                continue
            return argv, None

        if head == "uvx":
            idx = _skip_flags(
                argv,
                1,
                value_flags=frozenset({"--from", "--with", "-p", "--python", "--index-url"}),
            )
            argv = argv[idx:]
            continue

        if head in _RUN_WRAPPERS:
            idx = _skip_flags(
                argv, 1, value_flags=frozenset({"-C", "--directory", "-p", "--project"})
            )
            if idx < len(argv) and argv[idx] == "run":
                next_idx = idx + 1
                if next_idx < len(argv) and argv[next_idx] == "--":
                    next_idx += 1
                argv = argv[next_idx:]
                continue
            return argv, None

        if head in _NODE_EXEC_RUNNERS:
            idx = _skip_flags(argv, 1, value_flags=frozenset({"-p", "--package"}))
            argv = argv[idx:]
            continue

        if head in ("pnpm", "yarn"):
            idx = _skip_flags(argv, 1, value_flags=frozenset({"-C", "--dir", "--cwd", "--filter"}))
            if idx < len(argv) and argv[idx] in ("exec", "dlx"):
                next_idx = _skip_flags(argv, idx + 1, value_flags=frozenset({"--package"}))
                argv = argv[next_idx:]
                continue
            return argv, None

        if head == "npm":
            idx = _skip_flags(
                argv, 1, value_flags=frozenset({"--prefix", "-C", "-w", "--workspace"})
            )
            if idx < len(argv) and argv[idx] == "exec":
                next_idx = _skip_flags(argv, idx + 1, value_flags=frozenset({"-p", "--package"}))
                argv = argv[next_idx:]
                continue
            return argv, None

        if head == "bun":
            idx = _skip_flags(argv, 1, value_flags=frozenset({"--cwd"}))
            if idx < len(argv) and argv[idx] == "x":
                next_idx = _skip_flags(argv, idx + 1, value_flags=frozenset())
                argv = argv[next_idx:]
                continue
            if idx < len(argv):
                script_name = _js_script_tool(argv[idx])
                if script_name is not None:
                    argv = [script_name, *argv[idx + 1 :]]
                    continue
            return argv, None

        if head == "node":
            idx = _skip_flags(argv, 1, value_flags=frozenset({"-r", "--require", "--import"}))
            if idx < len(argv):
                script_name = _js_script_tool(argv[idx])
                if script_name is not None:
                    argv = [script_name, *argv[idx + 1 :]]
                    continue
            return argv, None

        return argv, None

    return argv, None


def _js_script_tool(token: str) -> str | None:
    if "/" not in token and "\\" not in token:
        return None
    name = _bin_name(token)
    for suffix in (".mjs", ".cjs", ".js"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name if name in _JS_DIRECT_TOOLS else None


def _is_help_or_version(argv: Sequence[str]) -> bool:
    for tok in argv[1:]:
        if tok == "--":
            break
        if tok in _HELP_VERSION_FLAGS:
            return True
    if len(argv) >= 2 and argv[1] in ("help", "version"):
        return True
    return False


def _matches_rule_prefix(argv: Sequence[str], rule: str) -> bool:
    try:
        pattern = shlex.split(rule)
    except ValueError:
        return False
    if not pattern or len(argv) < len(pattern):
        return False
    if _bin_name(argv[0]) != _bin_name(pattern[0]):
        return False
    return all(argv[idx] == pattern[idx] for idx in range(1, len(pattern)))


def _first_subcommand(
    argv: Sequence[str],
    *,
    value_flags: frozenset[str] = frozenset(),
    allow_plus_toolchain: bool = False,
) -> tuple[str | None, int]:
    i = 1
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--":
            return None, i
        if allow_plus_toolchain and tok.startswith("+"):
            i += 1
            continue
        if tok.startswith("-"):
            if tok in value_flags and i + 1 < n:
                i += 2
                continue
            i += 1
            continue
        return tok, i
    return None, n


def _scoped_fix_files(argv: Sequence[str]) -> list[str] | None:
    """The files a format or lint-fix run writes, when it can write nothing but them."""
    head = _bin_name(argv[0])
    if head not in _SUBCOMMAND_VALUE_FLAGS:
        return None
    sub, sub_idx = _first_subcommand(argv, value_flags=_SUBCOMMAND_VALUE_FLAGS[head])
    spec = _SCOPED_FIXERS.get((head, sub or ""))
    if spec is None:
        return None
    tail = argv[sub_idx + 1 :]
    files: list[str] = []
    seen_flags: set[str] = set()
    i = 0
    while i < len(tail):
        tok = tail[i]
        if tok == "--":
            files.extend(tail[i + 1 :])
            break
        if tok.startswith("-"):
            name, has_value = tok.split("=", 1)[0], "=" in tok
            if name in spec.value_flags:
                i += 1 if has_value else 2
            elif name in spec.switches and not has_value:
                i += 1
            else:
                return None
            seen_flags.add(name)
            continue
        files.append(tok)
        i += 1
    if spec.required and not spec.required & seen_flags:
        return None
    if not files or not all(
        f.endswith(spec.suffixes) and not _UNSAFE_PATH_CHARS & set(f) for f in files
    ):
        return None
    return files


def _match_builtin_block(
    argv: Sequence[str],
    active_languages: frozenset[str],
    *,
    may_fix_named_files: bool = True,
) -> BlockedCommand | None:
    if may_fix_named_files and _scoped_fix_files(argv) is not None:
        return None
    head = _bin_name(argv[0])
    rest = argv[1:]

    if "python" in active_languages:
        if head in ("pytest", "py.test"):
            return BlockedCommand("pytest")
        if head == "mypy":
            return BlockedCommand("mypy")
        if head in ("pyright", "basedpyright"):
            return BlockedCommand(head)
        if head == "flake8":
            return BlockedCommand("flake8")
        if head == "ruff":
            sub, sub_idx = _first_subcommand(argv, value_flags=frozenset({"--config"}))
            if sub == "format":
                tail = argv[sub_idx + 1 :]
                if "--check" in tail or "--diff" in tail:
                    return BlockedCommand("ruff format --check", is_formatter=False)
                return BlockedCommand("ruff format", is_formatter=True)
            if sub == "check":
                return BlockedCommand("ruff check")
            if sub is None or sub not in _RUFF_NON_VERIFY_SUBCMDS:
                return BlockedCommand("ruff")
        if head == "coverage":
            sub, _ = _first_subcommand(argv)
            if sub == "run":
                return BlockedCommand("coverage run")

    if "typescript" in active_languages:
        if head in ("tsc", "vitest", "jest", "eslint"):
            return BlockedCommand(head)
        if head == "biome":
            sub, sub_idx = _first_subcommand(argv, value_flags=frozenset({"--config-path"}))
            if sub in ("check", "lint", "ci"):
                return BlockedCommand(f"biome {sub}")
            if sub == "format":
                tail = argv[sub_idx + 1 :]
                is_mutating = "--write" in tail or "--check" not in tail
                return BlockedCommand("biome format", is_formatter=is_mutating)
        if head in _JS_PKG_MANAGERS:
            sub, sub_idx = _first_subcommand(
                argv,
                value_flags=frozenset(
                    {"--prefix", "-C", "--dir", "--cwd", "-w", "--workspace", "--filter"}
                ),
            )
            if sub in ("test", "t"):
                return BlockedCommand(f"{head} test")
            if sub == "run":
                next_sub, _ = _first_subcommand(argv[sub_idx:])
                if next_sub in _JS_BLOCKED_SCRIPTS:
                    return BlockedCommand(
                        f"{head} run {next_sub}",
                        is_formatter=next_sub in _JS_FORMAT_SCRIPTS,
                    )
            if head in ("yarn", "pnpm", "bun") and sub in _JS_BLOCKED_SCRIPTS:
                return BlockedCommand(
                    f"{head} {sub}",
                    is_formatter=sub in _JS_FORMAT_SCRIPTS,
                )

    if "rust" in active_languages and head == "cargo":
        sub, _ = _first_subcommand(
            argv,
            value_flags=frozenset(
                {"--manifest-path", "--config", "--color", "-C", "-Z", "--target-dir"}
            ),
            allow_plus_toolchain=True,
        )
        if sub in _RUST_BLOCKED_SUBCMDS:
            return BlockedCommand(f"cargo {sub}")

    _ = rest
    return None


def find_blocked_command(
    command: str,
    active_languages: frozenset[str],
    hook_config: PreToolUseHookConfig,
    *,
    _depth: int = 0,
) -> BlockedCommand | None:
    """Inspect a shell command string and return the first blocked verify/format command."""
    if not command.strip() or _depth >= _MAX_RECURSION_DEPTH:
        return None

    command, substitutions, _ = _without_heredoc_bodies(command)
    for sub_script in substitutions:
        hit = find_blocked_command(sub_script, active_languages, hook_config, _depth=_depth + 1)
        if hit is not None:
            return hit

    for segment in _split_shell_segments(command):
        argv, nested_script = _unwrap_segment(segment)
        if nested_script is not None:
            hit = find_blocked_command(
                nested_script, active_languages, hook_config, _depth=_depth + 1
            )
            if hit is not None:
                return hit
            continue
        if not argv:
            continue
        head = _bin_name(argv[0])
        if head in ("invaris", "invaris.cli"):
            continue
        if _is_help_or_version(argv):
            continue
        if any(_matches_rule_prefix(argv, rule) for rule in hook_config.allowed_commands):
            continue
        for rule in hook_config.extra_blocked_commands:
            if _matches_rule_prefix(argv, rule):
                return BlockedCommand(rule)
        hit = _match_builtin_block(
            argv,
            active_languages,
            may_fix_named_files=not any(_bin_name(tok) == "xargs" for tok in segment),
        )
        if hit is not None:
            return hit
    return None


def format_block_reason(blocked: BlockedCommand) -> str:
    hint = _NAMED_FILE_HINTS.get(blocked.label)
    named_files = (
        f" Fixing named files is allowed: run `{hint}` with the paths of the files you changed."
        if hint
        else ""
    )
    if blocked.is_formatter:
        return (
            f"Invaris guard: blocked raw formatter `{blocked.label}` to prevent un-scoped "
            "formatting churn outside your diff. Run `invaris verify --phase iterate --json` "
            "for diff-scoped formatting and lint checks, or `invaris verify --phase final --json` "
            "for full Gate 0-2 verification." + named_files
        )
    return (
        f"Invaris guard: blocked raw verification command `{blocked.label}`. "
        "Run `invaris verify --phase iterate --json` for fast Gate 0-1 feedback while editing, "
        "or `invaris verify --phase final --json` for full Gate 0-2 verification." + named_files
    )


def _checkout_holding(target: str, roots: Sequence[Path]) -> Path:
    path = Path(target)
    if path.is_absolute():
        try:
            resolved = path.resolve()
            holding = [
                (root, root.resolve()) for root in roots if resolved.is_relative_to(root.resolve())
            ]
            if holding:
                return max(holding, key=lambda pair: len(pair[1].parts))[0]
        except OSError:
            pass
    return roots[0]


def _normalize_target_path(raw_path: str, roots: Sequence[Path]) -> str:
    root = _checkout_holding(raw_path, roots)
    return to_repo_rel_posix(raw_path, root, strip_fallback_slash=True)


def _match_protected_token(
    raw: str,
    protected_globs: Sequence[str],
    roots: Sequence[Path] = (),
    cwd: Path | None = None,
) -> _ProtectedHit | None:
    if not raw or raw in ("-", "/dev/null"):
        return None
    if raw.startswith("/") or cwd is not None:
        target = raw if raw.startswith("/") else os.path.join(cwd or "", raw)
        cleaned = to_repo_rel_posix(target, _checkout_holding(target, roots)) if roots else ""
        if not cleaned or cleaned.startswith("/"):
            return None
    else:
        cleaned = strip_dot_slash(raw)
    if matches_any_glob(cleaned, protected_globs) or (
        ".invaris/" in cleaned and matches_any_glob(".invaris/contract.toml", protected_globs)
    ):
        return _ProtectedHit(cleaned)
    return None


def _shell_glob_covers(
    raw: str,
    protected_globs: Sequence[str],
    roots: Sequence[Path],
    bases: Sequence[Path],
) -> _ProtectedHit | None:
    if not raw or raw in ("-", "/dev/null"):
        return None
    resolved_roots = [root.resolve() for root in roots]
    for base in bases:
        target = _operand_abs_path(raw, base)
        for root in resolved_roots:
            for glob in protected_globs:
                fixed = root.joinpath(*literal_glob_prefix(glob)[0])
                if _parts_cover(target, fixed, _shell_part_matches):
                    return _ProtectedHit(glob, removed=raw)
    return None


def _git_pathspec_covers(
    raw: str,
    protected_globs: Sequence[str],
    roots: Sequence[Path],
    bases: Sequence[Path],
) -> _ProtectedHit | None:
    if not raw or raw in ("-", "/dev/null"):
        return None
    resolved_roots = [root.resolve() for root in roots]
    operand = raw
    if raw.startswith(":/"):
        operand, bases = raw[2:] or ".", resolved_roots[:1]
    for base in bases:
        target = _operand_abs_path(operand, base)
        for root in resolved_roots:
            spec = os.path.relpath(target, root)
            for glob in protected_globs:
                fixed = literal_glob_prefix(glob)[0]
                if _parts_cover(target, root.joinpath(*fixed), _pathspec_part_matches) or any(
                    fnmatchcase("/".join(fixed[:depth]), spec) for depth in range(1, len(fixed) + 1)
                ):
                    return _ProtectedHit(glob, removed=raw)
    return None


def _parts_cover(target: Path, fixed: Path, part_matches: Callable[[str, str], bool]) -> bool:
    return len(target.parts) <= len(fixed.parts) and all(
        part_matches(name, pattern)
        for name, pattern in zip(fixed.parts, target.parts, strict=False)
    )


def _pathspec_part_matches(name: str, pattern: str) -> bool:
    return name == pattern or (not _GLOB_CHARS.isdisjoint(pattern) and fnmatchcase(name, pattern))


def _shell_part_matches(name: str, pattern: str) -> bool:
    hidden_from_wildcard = name.startswith(".") and not pattern.startswith(".")
    return name == pattern or (
        not _GLOB_CHARS.isdisjoint(pattern)
        and not hidden_from_wildcard
        and fnmatchcase(name, pattern)
    )


def _operand_abs_path(raw: str, base: Path) -> Path:
    expanded = os.path.expanduser(_CWD_SPELLING_RE.sub(".", raw))
    # Resolve symlinks in the parent only: removing a symlink removes the link, not its target.
    head, name = os.path.split(os.path.normpath(os.path.join(base, expanded)))
    return Path(os.path.realpath(head), name)


def _mv_sources(args: Sequence[str]) -> list[str]:
    operands: list[str] = []
    target_given = False
    i = 0
    while i < len(args):
        tok = args[i]
        i += 1
        if tok == "--":
            operands.extend(args[i:])
            break
        if tok == "--target-directory" or tok.startswith("--target-directory="):
            target_given = True
            i += 0 if "=" in tok else 1
        elif tok.startswith("-") and not tok.startswith("--") and "t" in tok[1:]:
            target_given = True
            i += 0 if tok[1:].split("t", 1)[1] else 1
        elif not tok.startswith("-"):
            operands.append(tok)
    return operands if target_given else operands[:-1]


def _find_deleted_roots(args: Sequence[str]) -> list[str]:
    deletes = any(
        tok == "-delete"
        or (tok in ("-exec", "-execdir", "-ok", "-okdir") and _bin_name(nxt) in _REMOVERS)
        for tok, nxt in zip(args, [*args[1:], ""], strict=True)
    )
    if not deletes:
        return []
    roots: list[str] = []
    for tok in args:
        if tok in ("-H", "-L", "-P") and not roots:
            continue
        if tok.startswith("-") or tok in ("(", "!"):
            break
        roots.append(tok)
    return roots or ["."]


def _in_place_edit_targets(editor: _InPlaceEditor, args: Sequence[str]) -> list[str]:
    """Return the files an in-place sed, perl or ruby edit writes, leaving out its script.

    Without a script option the first operand is the script. A bare `-i` followed by an
    empty word is BSD sed's empty backup suffix.
    """
    operands: list[str] = []
    script_given = False
    i = 0
    while i < len(args):
        tok = args[i]
        i += 1
        if tok == "--":
            operands.extend(args[i:])
            break
        if tok.startswith("--"):
            name, eq, _value = tok.partition("=")
            if len(name) > 2 and any(opt.startswith(name) for opt in editor.script_long_options):
                script_given = True
                i += 0 if eq else 1
            continue
        if not tok.startswith("-") or tok == "-":
            operands.append(tok)
            continue
        letters = tok[1:]
        for at, letter in enumerate(letters):
            attached = letters[at + 1 :]
            if letter in editor.script_letters:
                script_given = True
                i += 0 if attached else 1
                break
            if letter in editor.value_letters:
                if letter == "i" and not attached and i < len(args) and args[i] == "":
                    i += 1
                break
    return operands if script_given else operands[1:]


def _segment_mutator_hit(
    argv: Sequence[str],
    protected_globs: Sequence[str],
    roots: Sequence[Path],
    here: _ShellDir,
) -> _ProtectedHit | None:
    cwd = here.resolve_from
    bases = here.operand_read_dirs(roots[0] if roots else None)

    def _overwritten(tok: str) -> _ProtectedHit | None:
        return _match_protected_token(tok, protected_globs, roots, cwd)

    def _removed_by(covers: _CoverMatcher) -> Callable[[str], _ProtectedHit | None]:
        def removed(tok: str) -> _ProtectedHit | None:
            hit = _overwritten(tok)
            if hit is not None and not hit.names_glob_text:
                return hit
            inside = covers(tok, protected_globs, roots, bases) if roots else None
            return inside or hit

        return removed

    _removed, _git_removed = _removed_by(_shell_glob_covers), _removed_by(_git_pathspec_covers)

    def _first(
        tokens: Sequence[str],
        match: Callable[[str], _ProtectedHit | None] = _overwritten,
        *,
        skip_flags: bool = True,
    ) -> _ProtectedHit | None:
        for tok in tokens:
            if not (skip_flags and tok.startswith("-")) and (hit := match(tok)):
                return hit
        return None

    if (formatted := _scoped_fix_files(argv)) is not None:
        return _first(formatted)
    head, args = _bin_name(argv[0]), argv[1:]
    if head == "mv":
        return _first(_mv_sources(args), _removed, skip_flags=False) or _first(args)
    if head in _SIMPLE_MUTATORS:
        return _first(args, _removed if head in _REMOVERS else _overwritten)
    if head == "find":
        return _first(_find_deleted_roots(args), _removed, skip_flags=False)
    if head == "cp":
        pos = [tok for tok in args if not tok.startswith("-")]
        if len(pos) < 2:
            return None
        dst = pos[-1]
        cands = [dst]
        if dst.endswith("/") or dst == ".":
            cands.extend(f"{dst.rstrip('/')}/{src.rsplit('/', 1)[-1]}" for src in pos[:-1])
        return _first(cands, skip_flags=False)
    if head in _IN_PLACE_EDITORS and any(
        tok == "--in-place"
        or tok.startswith("--in-place=")
        or (tok.startswith("-") and not tok.startswith("--") and "i" in tok[1:])
        for tok in args
    ):
        if hit := _first(_in_place_edit_targets(_IN_PLACE_EDITORS[head], args), skip_flags=False):
            return hit
    if head == "git":
        sub, sub_idx = _first_subcommand(argv, value_flags=frozenset({"-C", "-c"}))
        if sub not in _GIT_MUTATORS:
            return None
        rest = argv[sub_idx + 1 :]
        if sub == "mv":
            return _first(_mv_sources(rest), _git_removed, skip_flags=False) or _first(rest)
        # `git rm --cached` only unstages: the files stay on disk.
        return _first(
            rest, _git_removed if sub == "rm" and "--cached" not in rest else _overwritten
        )
    if _is_python_bin(head) or head in ("node", "ruby", "perl"):
        for i, tok in enumerate(args):
            if tok in ("-c", "-e", "--eval") and i + 1 < len(args):
                return _inline_script_hit(args[i + 1], protected_globs, roots, cwd)
    return None


def _inline_script_hit(
    script: str,
    protected_globs: Sequence[str],
    roots: Sequence[Path],
    cwd: Path | None = None,
) -> _ProtectedHit | None:
    if not _INLINE_WRITE_RE.search(script):
        return None
    for tok in re.findall(r"""[^\s'"`;&|><(),=:+]+""", script):
        if hit := _match_protected_token(tok, protected_globs, roots, cwd):
            return hit
    return None


def _segment_dir_change(segment: Sequence[str], base: Path | None) -> _DirChange:
    # shlex splits `2>file` into `2`, `>`, `file`; drop the fd so it is not read as an operand.
    argv = _strip_redirections(
        [
            tok
            for i, tok in enumerate(segment)
            if not (tok.isdigit() and i + 1 < len(segment) and _REDIR_OP_RE.match(segment[i + 1]))
        ]
    )
    conditional = False
    while argv and (argv[0] in _SHELL_KEYWORDS or argv[0] == "{" or _ENV_ASSIGN_RE.match(argv[0])):
        conditional = conditional or argv[0] in _SHELL_KEYWORDS - {"builtin", "command"}
        argv = argv[1:]
    if not argv or argv[0] not in _DIR_CHANGE_UNRESOLVABLE | {"cd", "pushd"}:
        return _NO_DIR_CHANGE
    operands = argv[2:] if argv[1:2] == ["--"] else argv[1:]
    if argv[0] in _DIR_CHANGE_UNRESOLVABLE or conditional or len(operands) != 1:
        return _UNKNOWN_DIR_CHANGE
    operand = operands[0]
    if not operand or operand[0] in "-+" or not _CD_UNRESOLVABLE_CHARS.isdisjoint(operand):
        return _UNKNOWN_DIR_CHANGE
    if operand.startswith("/"):
        return _DirChange(True, Path(os.path.normpath(operand)))
    if base is None:
        return _UNKNOWN_DIR_CHANGE
    # `cd` is logical (`..` drops the last path component) and searches CDPATH for bare names.
    target = Path(os.path.normpath(os.path.join(base, operand)))
    if operand.split("/", 1)[0] not in (".", "..") and (
        os.environ.get("CDPATH") or not target.is_dir()
    ):
        return _UNKNOWN_DIR_CHANGE
    return _DirChange(True, target)


def _bash_targets_protected(
    command: str,
    protected_globs: Sequence[str],
    roots: Sequence[Path] = (),
    _depth: int = 0,
    *,
    here: _ShellDir = _UNKNOWN_DIR,
) -> _ProtectedHit | None:
    if not command.strip() or not protected_globs or _depth >= _MAX_RECURSION_DEPTH:
        return None
    command = _PWD_SUBSTITUTION_RE.sub("$PWD", command)
    command, substitutions, scripts = _without_heredoc_bodies(command)
    for sub in substitutions:
        if hit := _bash_targets_protected(sub, protected_globs, roots, _depth + 1):
            return hit
    for script in scripts:
        if hit := _inline_script_hit(script, protected_globs, roots):
            return hit

    and_or = _AndOrList(here)
    last_changed = False
    stack: list[tuple[_ShellDir, _AndOrList]] = []
    prev_op = ";"
    for item in _split_shell_items(command):
        if isinstance(item, str):
            if item == "(":
                stack.append((here, and_or))
                and_or = _AndOrList(here)
            elif item == ")":
                if stack:
                    here, and_or = stack.pop()
                else:
                    here = _UNKNOWN_DIR
            elif item == "&":
                # A backgrounded and-or list runs in a subshell: its `cd` never applies here.
                here = and_or.start
                and_or = _AndOrList(here)
            elif item in (";", "\n"):
                if and_or.cd_may_fail:
                    here = _UNKNOWN_DIR
                and_or = _AndOrList(here)
            else:
                and_or = and_or._replace(pos=and_or.pos + 1, has_or=and_or.has_or or item == "||")
                if (item == "||" and and_or.changed_dir) or (item == "|" and last_changed):
                    here = _UNKNOWN_DIR
            prev_op = item
            continue

        segment = item
        for i, tok in enumerate(segment):
            if (
                tok in _OUTPUT_REDIR_OPS
                and i + 1 < len(segment)
                and (
                    hit := _match_protected_token(
                        segment[i + 1], protected_globs, roots, here.resolve_from
                    )
                )
            ):
                return hit
        argv, nested = _unwrap_segment(segment)
        if nested is not None:
            hit = _bash_targets_protected(nested, protected_globs, roots, _depth + 1, here=here)
        else:
            hit = _segment_mutator_hit(argv, protected_globs, roots, here) if argv else None
        if hit is not None:
            return hit

        change = _segment_dir_change(segment, here.cd_from)
        last_changed = change.changes_dir
        if change.changes_dir:
            and_or = and_or._replace(changed_dir=True)
            new_dir = change.new_dir
            # In `a || cd x && b`, `b` also runs when `a` succeeds and `cd` is skipped.
            if new_dir is None or prev_op == "|" or and_or.has_or:
                here = _UNKNOWN_DIR
            else:
                here = _ShellDir(new_dir, entered_by_cd=True)
                if and_or.pos > 0 or not (new_dir.is_dir() and os.access(new_dir, os.X_OK)):
                    and_or = and_or._replace(cd_may_fail=True)
    return None


def evaluate_claude_pre_tool_use(
    hook_payload: dict,
    repo_root: Path,
    *,
    repo_explicit: bool = False,
) -> tuple[bool, str, dict]:
    """Return `(allowed, reason, hook_response_json)` for Claude Code `PreToolUse` hooks."""
    start_dir = repo_root
    shell_cwd: Path | None = None
    payload_cwd = hook_payload.get("cwd")
    if isinstance(payload_cwd, str) and payload_cwd.strip():
        candidate = Path(payload_cwd)
        if candidate.exists():
            shell_cwd = candidate if candidate.is_absolute() else None
            if not repo_explicit:
                start_dir = candidate

    location = find_enclosing_contract(start_dir)
    if location is None:
        return True, "allowed", {}
    contract_root = location.repo_root

    try:
        contract = load_contract(contract_root)
    except ContractError as exc:
        reason = f"Invaris guard fail-closed: {exc}"
        return False, reason, deny_response(reason)

    protected = contract.integrity.protected_paths
    roots = location.checkouts
    tool_name = str(hook_payload.get("tool_name") or "")
    tool_input = hook_payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return True, "allowed", {}

    blocked: _ProtectedHit | None = None
    if tool_name in ("Edit", "Write", "MultiEdit"):
        candidates: list[str] = []
        for key in ("file_path", "path"):
            if isinstance(tool_input.get(key), str):
                candidates.append(tool_input[key])
        edits = tool_input.get("edits")
        if isinstance(edits, list):
            for ed in edits:
                if isinstance(ed, dict) and isinstance(ed.get("file_path"), str):
                    candidates.append(ed["file_path"])
        for raw in candidates:
            rel = _normalize_target_path(raw, roots)
            if matches_any_glob(rel, protected):
                blocked = _ProtectedHit(rel)
                break
    elif tool_name == "Bash":
        raw_cmd = tool_input.get("command")
        cmd = raw_cmd if isinstance(raw_cmd, str) else ""
        blocked = _bash_targets_protected(
            cmd,
            protected,
            roots,
            here=_ShellDir(shell_cwd or contract_root.resolve()),
        )
        if blocked is None and contract.hooks.pre_tool_use.enabled and cmd.strip():
            active_languages = resolve_guard_languages(contract_root, contract)
            blocked_cmd = find_blocked_command(cmd, active_languages, contract.hooks.pre_tool_use)
            if blocked_cmd is not None:
                reason = format_block_reason(blocked_cmd)
                return False, reason, deny_response(reason)

    if blocked is not None:
        reason = (
            f"Invaris guard: blocked {tool_name} {blocked.describe()} "
            "(declared in .invaris/contract.toml)."
        )
        return False, reason, deny_response(reason)

    return True, "allowed", {}
