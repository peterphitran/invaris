"""Read a TypeScript project's root package.json; a leaf that the contract and ts_tools share."""

from __future__ import annotations

import json
import shlex
from pathlib import Path, PurePosixPath
from typing import Final

from invaris.languages.ids import language_for_path

START_RUNNERS: Final = frozenset({"bun", "node", "tsx", "ts-node"})
_RUNNER_WORDS: Final = frozenset({"run", "watch"})


def read_package_json(repo_root: Path) -> dict[str, object]:
    """Return the root `package.json` object, or `{}` when it is missing or malformed."""
    try:
        data = json.loads((repo_root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def tool_name(token: str) -> str:
    """Return the command name of `token` without its directory or script suffix."""
    name = PurePosixPath(token.replace("\\", "/")).name.lower()
    for suffix in (".cmd", ".exe", ".js", ".mjs", ".cjs"):
        name = name.removesuffix(suffix)
    return name


def _is_env_assignment(token: str) -> bool:
    name, sep, _ = token.partition("=")
    return bool(sep) and name.isidentifier()


def start_script_entrypoint(repo_root: Path) -> str | None:
    """Return the repo file the `start` script runs, if it runs one TypeScript file and no more.

    Only `start` is read: `main`, `module` and `bin` often name library or CLI code that tests
    should load, so they are not treated as entrypoints.
    """
    scripts = read_package_json(repo_root).get("scripts")
    start = scripts.get("start") if isinstance(scripts, dict) else None
    if not isinstance(start, str):
        return None
    try:
        argv = shlex.split(start)
    except ValueError:
        return None
    while argv and _is_env_assignment(argv[0]):
        argv = argv[1:]
    if len(argv) < 2 or tool_name(argv[0]) not in START_RUNNERS:
        return None
    *options, target = argv[1:]
    if not all(opt.startswith("-") or opt in _RUNNER_WORDS for opt in options):
        return None
    if language_for_path(target) != "typescript":
        return None
    root = repo_root.resolve()
    path = (root / target).resolve()
    if not (path.is_relative_to(root) and path.is_file()):
        return None
    return path.relative_to(root).as_posix()
