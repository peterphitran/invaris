"""Cargo command resolution, crate-root lookup, and test target planning for Rust."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath

from invaris.contract import Contract
from invaris.languages.rust_lexer import mask_non_code

BUILD_TIMEOUT_FLOOR_S = 120.0
DEFAULT_MUTANT_TIMEOUT_S = 120.0
TARGET_SEPARATOR = "::"

DEFAULT_CHECK = ("cargo", "check", "--message-format=json")
DEFAULT_CLIPPY = (
    "cargo",
    "clippy",
    "--all-targets",
    "--message-format=json",
    "--",
    "-D",
    "warnings",
)
DEFAULT_TEST = ("cargo", "test")
DEFAULT_COVERAGE = ("cargo", "llvm-cov", "--json")
DEFAULT_NEXTEST_COVERAGE = ("cargo", "llvm-cov", "nextest", "--json")

_CFG_TEST_MODULE = re.compile(
    r"#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]\s*(?:#\s*\[[^\]]*\]\s*)*"
    r"(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)"
)


def tool_command(contract: Contract, key: str, default: Sequence[str]) -> list[str]:
    configured = contract.language_tools.get("rust", {}).get(key)
    if isinstance(configured, str):
        return shlex.split(configured)
    if isinstance(configured, list):
        return [str(part) for part in configured]
    return list(default)


def uses_nextest(cmd: Sequence[str]) -> bool:
    return "nextest" in cmd


def configured_test_command(contract: Contract) -> list[str]:
    return tool_command(contract, "test", DEFAULT_TEST)


def coverage_command(contract: Contract) -> list[str]:
    configured = contract.language_tools.get("rust", {}).get("coverage")
    if configured is not None:
        return tool_command(contract, "coverage", DEFAULT_COVERAGE)
    if uses_nextest(configured_test_command(contract)):
        return list(DEFAULT_NEXTEST_COVERAGE)
    return list(DEFAULT_COVERAGE)


def ensure_json_messages(cmd: Sequence[str]) -> list[str]:
    argv = list(cmd)
    if not argv or Path(argv[0]).name != "cargo":
        return argv
    if any(arg.startswith("--message-format") for arg in argv):
        return argv
    if "--" in argv:
        split = argv.index("--")
        return [*argv[:split], "--message-format=json", *argv[split:]]
    return [*argv, "--message-format=json"]


def build_env(env: Mapping[str, str] | None, *, target_dir: Path | None = None) -> dict[str, str]:
    merged = dict(os.environ if env is None else env)
    merged.setdefault("CARGO_TERM_COLOR", "never")
    if target_dir is not None:
        merged["CARGO_TARGET_DIR"] = str(target_dir)
    return merged


def find_cargo_root(base: Path, rel_path: str) -> Path:
    root = base.resolve()
    directory = (root / rel_path).parent
    while directory.is_relative_to(root):
        if (directory / "Cargo.toml").is_file():
            return directory
        if directory == root:
            break
        directory = directory.parent
    return root


def cargo_roots(base: Path, rel_paths: Iterable[str]) -> list[Path]:
    return sorted({find_cargo_root(base, rel) for rel in rel_paths})


def crate_relative(base: Path, crate_root: Path) -> str:
    rel = crate_root.resolve().relative_to(base.resolve()).as_posix()
    return "" if rel == "." else rel


def integration_stem(rel_path: str) -> str | None:
    parts = PurePosixPath(rel_path).parts
    if "tests" not in parts:
        return None
    tail = parts[len(parts) - parts[::-1].index("tests") :]
    if len(tail) == 1 and tail[0].endswith(".rs"):
        return tail[0][: -len(".rs")]
    if len(tail) == 2 and tail[1] == "main.rs":
        return tail[0]
    return None


def discover_integration_targets(base: Path, crate_root: Path) -> list[str]:
    tests_dir = crate_root / "tests"
    if not tests_dir.is_dir():
        return []
    prefix = crate_relative(base, crate_root)
    found: list[str] = []
    for entry in sorted(tests_dir.iterdir()):
        rel_inside = f"tests/{entry.name}"
        if entry.is_file() and entry.suffix == ".rs":
            found.append(rel_inside)
        elif entry.is_dir() and (entry / "main.rs").is_file():
            found.append(f"{rel_inside}/main.rs")
    return [f"{prefix}/{item}" if prefix else item for item in found]


def module_path_parts(rel_to_crate: str) -> list[str]:
    parts = list(PurePosixPath(rel_to_crate).parts)
    if not parts or parts[0] != "src":
        return []
    parts = parts[1:]
    if parts and parts[0] == "bin":
        parts = [] if len(parts) <= 2 else parts[2:]
    if not parts:
        return []
    last = parts[-1].removesuffix(".rs")
    if last == "mod" or (len(parts) == 1 and last in ("lib", "main")):
        return parts[:-1]
    return [*parts[:-1], last]


def inline_test_filters(rel_path: str, source: str, crate_prefix: str) -> list[str]:
    inside = rel_path[len(crate_prefix) + 1 :] if crate_prefix else rel_path
    module = module_path_parts(inside)
    masked = mask_non_code(source)
    return [
        TARGET_SEPARATOR.join([*module, match.group(1)])
        for match in _CFG_TEST_MODULE.finditer(masked)
    ]


def inline_target(rel_path: str, test_filter: str) -> str:
    return f"{rel_path}{TARGET_SEPARATOR}{test_filter}"


def split_target(target: str) -> tuple[str, str | None]:
    path, sep, test_filter = target.partition(TARGET_SEPARATOR)
    return path, (test_filter if sep else None)


def plan_test_commands(
    base: Sequence[str], integration_stems: Sequence[str], filters: Sequence[str]
) -> list[list[str]]:
    commands: list[list[str]] = []
    if integration_stems:
        selectors = [part for stem in integration_stems for part in ("--test", stem)]
        commands.append([*base, *selectors])
    if filters:
        tail = list(filters) if uses_nextest(base) else ["--", *filters]
        commands.append([*base, *tail])
    return commands or [list(base)]


def worker_target_dir(env: Mapping[str, str] | None, mirror: Path) -> Path:
    configured = (os.environ if env is None else env).get("CARGO_TARGET_DIR")
    if not configured:
        return mirror / "target"
    tag = hashlib.sha256(str(mirror.resolve()).encode()).hexdigest()[:12]
    return Path(configured) / "invaris-mutants" / tag
