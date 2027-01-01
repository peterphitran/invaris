"""Tool configuration, node_modules resolution, and runner command construction for TypeScript."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final, Literal

from invaris.contract import Contract, resolve_repo_tool
from invaris.languages.ts_package import read_package_json, tool_name
from invaris.snapshot import list_repo_files

RunnerKind = Literal["vitest", "jest", "bun"]
LintKind = Literal["biome", "eslint"]

RUNNER_KINDS: Final[tuple[RunnerKind, ...]] = ("vitest", "jest")
BUN_LOCKFILES: Final = ("bun.lock", "bun.lockb")
INSTALL_COMMANDS: Final = (
    ("bun.lock", "bun install"),
    ("bun.lockb", "bun install"),
    ("pnpm-lock.yaml", "pnpm install"),
    ("yarn.lock", "yarn install"),
    ("package-lock.json", "npm install"),
)
_BUN_X_TOOLS: Final = frozenset({"tsc", "biome", "eslint"})
LANGUAGE_KEY: Final = "typescript"
DEFAULT_TYPECHECK: Final = ("tsc", "--noEmit", "--pretty", "false")
BIOME_CONFIGS: Final = ("biome.json", "biome.jsonc")
ESLINT_CONFIGS: Final = (
    "eslint.config.js",
    "eslint.config.mjs",
    "eslint.config.cjs",
    "eslint.config.ts",
    "eslint.config.mts",
    "eslint.config.cts",
    ".eslintrc",
    ".eslintrc.js",
    ".eslintrc.cjs",
    ".eslintrc.mjs",
    ".eslintrc.json",
    ".eslintrc.yaml",
    ".eslintrc.yml",
)
TSCONFIG: Final = "tsconfig.json"
TS_SOURCE_SUFFIXES: Final = (".ts", ".tsx", ".mts", ".cts")
NODE_MODULES: Final = "node_modules"
JS_REGEX_SPECIAL: Final = re.compile(r"[\\^$.*+?()[\]{}|]")
RUN_ENV: Final = {"CI": "true"}


@dataclass(frozen=True)
class TestCommand:
    __test__ = False

    kind: RunnerKind | None
    argv: tuple[str, ...]
    origin: str


@dataclass(frozen=True)
class LintCommand:
    kind: LintKind | None
    argv: tuple[str, ...]
    origin: str


def configured_command(contract: Contract, key: str) -> tuple[str, ...] | None:
    raw = contract.language_tools.get(LANGUAGE_KEY, {}).get(key)
    if isinstance(raw, str):
        return tuple(shlex.split(raw)) or None
    if isinstance(raw, list):
        return tuple(str(part) for part in raw) or None
    return None


def run_environment(env: Mapping[str, str] | None) -> dict[str, str]:
    return {**RUN_ENV, **(os.environ if env is None else env)}


def resolve_node_tool(
    name: str,
    repo_roots: Sequence[Path],
    env: Mapping[str, str] | None = None,
) -> str | None:
    for root in repo_roots:
        candidate = root / NODE_MODULES / ".bin" / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return resolve_repo_tool(name, repo_roots[0] if repo_roots else None, env=env)


def _requires_node_runtime(binary_path: str) -> bool:
    try:
        with open(binary_path, "rb") as fh:
            first_line = fh.readline(128)
    except OSError:
        return False
    return first_line.startswith(b"#!") and b"node" in first_line


def is_bun_repo(repo_root: Path) -> bool:
    if any((repo_root / lock).is_file() for lock in BUN_LOCKFILES):
        return True
    package = read_package_json(repo_root)
    pm = package.get("packageManager")
    if isinstance(pm, str) and pm.lower().startswith("bun"):
        return True
    if "@types/bun" in _declared_dependencies(package):
        return True
    scripts = package.get("scripts")
    test_script = scripts.get("test", "") if isinstance(scripts, dict) else ""
    if isinstance(test_script, str) and test_script.strip().startswith("bun"):
        return True
    return False


def _has_bun_test_imports(repo_root: Path) -> bool:
    for rel in list_repo_files(repo_root):
        if not (
            rel.endswith((".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.tsx"))
            or "/__tests__/" in f"/{rel}"
        ):
            continue
        try:
            text = (repo_root / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "bun:test" in text:
            return True
    return False


def resolve_argv(
    argv: Sequence[str],
    repo_roots: Sequence[Path],
    env: Mapping[str, str] | None = None,
) -> list[str] | None:
    if not argv:
        return None
    head = argv[0]
    if os.sep in head:
        path = Path(head) if os.path.isabs(head) else repo_roots[0] / head
        return [str(path), *argv[1:]] if path.is_file() else None
    resolved = resolve_node_tool(head, repo_roots, env)
    if resolved is None:
        return None
    primary = repo_roots[0] if repo_roots else None
    if head in _BUN_X_TOOLS and _requires_node_runtime(resolved):
        has_node = resolve_repo_tool("node", primary, env=env) is not None
        if not has_node or (primary is not None and is_bun_repo(primary)):
            bun = resolve_repo_tool("bun", primary, env=env)
            if bun is not None:
                return [bun, "x", head, *argv[1:]]
    return [resolved, *argv[1:]]


def runner_kind(argv: Sequence[str]) -> RunnerKind | None:
    for i, token in enumerate(argv):
        name = tool_name(token)
        if name == "vitest":
            return "vitest"
        if name == "jest":
            return "jest"
        if name == "bun" and (len(argv) == 1 or "test" in argv[i + 1 :]):
            return "bun"
    return None


def lint_kind(argv: Sequence[str]) -> LintKind | None:
    for token in argv:
        name = tool_name(token)
        if name == "biome":
            return "biome"
        if name == "eslint":
            return "eslint"
    return None


def _declared_dependencies(package: Mapping[str, object]) -> set[str]:
    names: set[str] = set()
    for section in ("dependencies", "devDependencies", "optionalDependencies"):
        deps = package.get(section)
        if isinstance(deps, dict):
            names.update(str(k) for k in deps)
    return names


def dependencies_not_installed(repo_root: Path) -> bool:
    declared = _declared_dependencies(read_package_json(repo_root))
    return bool(declared) and not (repo_root / NODE_MODULES).is_dir()


def install_command(repo_root: Path) -> str:
    for lockfile, command in INSTALL_COMMANDS:
        if (repo_root / lockfile).is_file():
            return command
    by_manager = {command.split()[0]: command for _lockfile, command in INSTALL_COMMANDS}
    declared = read_package_json(repo_root).get("packageManager")
    manager = declared.partition("@")[0].lower() if isinstance(declared, str) else ""
    return by_manager.get(manager, by_manager["npm"])


def detect_test_command(
    repo_roots: Sequence[Path],
    contract: Contract,
    env: Mapping[str, str] | None = None,
) -> TestCommand:
    configured = configured_command(contract, "test")
    if configured is not None:
        return TestCommand(runner_kind(configured), configured, "configured")
    primary = repo_roots[0]
    package = read_package_json(primary)
    declared = _declared_dependencies(package)
    for kind in RUNNER_KINDS:
        if kind in declared:
            return TestCommand(kind, (kind,), "package.json")
    for kind in RUNNER_KINDS:
        if (primary / NODE_MODULES / ".bin" / kind).is_file():
            return TestCommand(kind, (kind,), "node_modules")
    scripts = package.get("scripts")
    script = scripts.get("test", "") if isinstance(scripts, dict) else ""
    kind_from_script = runner_kind(shlex.split(script)) if isinstance(script, str) else None
    if kind_from_script == "bun":
        return TestCommand("bun", ("bun", "test"), "package.json scripts")
    if kind_from_script is not None:
        return TestCommand(kind_from_script, (kind_from_script,), "package.json scripts")
    if is_bun_repo(primary):
        return TestCommand("bun", ("bun", "test"), "bun repo")
    if resolve_repo_tool("bun", primary, env=env) is not None and _has_bun_test_imports(primary):
        return TestCommand("bun", ("bun", "test"), "bun:test")
    return TestCommand(None, (), "undetected")


def _has_eslint_config(repo_root: Path) -> bool:
    if any((repo_root / name).is_file() for name in ESLINT_CONFIGS):
        return True
    return "eslintConfig" in read_package_json(repo_root)


def detect_lint_command(repo_root: Path, contract: Contract) -> LintCommand | None:
    configured = configured_command(contract, "lint")
    if configured is not None:
        return LintCommand(lint_kind(configured), configured, "configured")
    if any((repo_root / name).is_file() for name in BIOME_CONFIGS):
        return LintCommand("biome", ("biome", "check", "--colors=off"), "biome config")
    if _has_eslint_config(repo_root):
        return LintCommand("eslint", ("eslint", "--format", "json"), "eslint config")
    return None


def typecheck_command(contract: Contract) -> tuple[tuple[str, ...], bool]:
    configured = configured_command(contract, "typecheck")
    return (configured, True) if configured is not None else (DEFAULT_TYPECHECK, False)


def _run_once_command(command: Sequence[str], kind: RunnerKind) -> list[str]:
    """Return `command` with the subcommand that runs the tests once: `vitest run`, `bun test`."""
    argv = list(command)
    if kind == "vitest" and "run" not in argv:
        position = next(i for i, tok in enumerate(argv) if tool_name(tok) == "vitest")
        argv.insert(position + 1, "run")
    elif kind == "bun" and "test" not in argv[1:]:
        argv.append("test")
    return argv


PRINTED_TOTALS_FALLBACK_KINDS: Final[frozenset[RunnerKind]] = frozenset({"jest", "bun"})


def build_test_argv(
    command: Sequence[str],
    kind: RunnerKind,
    targets: Sequence[str],
    results_file: Path,
    coverage_dir: Path | None,
) -> list[str]:
    """Vitest also gets `--reporter=default`, so the log shows its failures. Its printed totals
    then appear even when the JSON reporter wrote nothing, so it is not in
    `PRINTED_TOTALS_FALLBACK_KINDS`.
    """
    argv = _run_once_command(command, kind)
    if kind == "vitest":
        argv += ["--reporter=default", "--reporter=json", f"--outputFile={results_file}"]
        if coverage_dir is not None:
            argv += [
                "--coverage",
                "--coverage.reporter=json",
                f"--coverage.reportsDirectory={coverage_dir}",
            ]
        argv += list(targets)
        return argv
    if kind == "bun":
        argv += ["--reporter=junit", f"--reporter-outfile={results_file}"]
        if coverage_dir is not None:
            argv += ["--coverage", "--coverage-reporter=lcov", f"--coverage-dir={coverage_dir}"]
        argv += list(targets)
        return argv
    argv += ["--ci", "--json", f"--outputFile={results_file}"]
    if coverage_dir is not None:
        argv += ["--coverage", "--coverageReporters=json", f"--coverageDirectory={coverage_dir}"]
    argv += ["--runTestsByPath", *targets]
    return argv


def build_repro_command(
    command: Sequence[str], kind: RunnerKind, target: str, test_name: str
) -> str:
    """Return the shell command that reruns one test: its file, filtered to its exact full name.

    All three runners match `-t` as a regular expression against the describe blocks and the
    test name joined with spaces. The command starts with the variables Gate 1 sets, such as
    `CI=true`, so it runs the test as Gate 1 did.
    """
    pattern = "^" + JS_REGEX_SPECIAL.sub(lambda m: "\\" + m.group(0), test_name) + "$"
    argv = [f"{name}={value}" for name, value in RUN_ENV.items()]
    argv += _run_once_command(command, kind)
    if kind == "jest":
        argv += ["--runTestsByPath", target]
    else:
        argv.append(target)
    return shlex.join([*argv, "-t", pattern])


def link_node_modules(source_root: Path, target_root: Path) -> list[Path]:
    linked: list[Path] = []
    directories = {""}
    for rel in list_repo_files(source_root):
        pure = PurePosixPath(rel)
        if pure.name == "package.json":
            directories.add("" if str(pure.parent) == "." else str(pure.parent))
    for directory in sorted(directories):
        source = source_root / directory / NODE_MODULES
        destination = target_root / directory / NODE_MODULES
        if not source.is_dir() or destination.exists() or destination.is_symlink():
            continue
        if not destination.parent.is_dir():
            continue
        destination.symlink_to(source.resolve(), target_is_directory=True)
        linked.append(destination)
    return linked
