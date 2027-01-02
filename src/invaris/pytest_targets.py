"""Shared pytest target-selection helper preventing OS `ARG_MAX` errors.

Used identically by Gate 1 (`adapters/pytest_cov.py`), Gate 2 (`mutator.py`),
and HEAD baseline attribution (`head_baseline.py`).

Design rules:
1. Whole-file collapsing: group selected nodeids by test file path. Whenever a
   whole test file is selected, or selected nodeids cover >= `collapse_threshold`
   (default 80%) of known tests in that file, or targets come from file-level
   AST fallback, pass ONLY the test file path on `argv` with no nodeid filter.
2. Sub-file filtering via file, never argv: whenever a strict sub-file subset
   is needed, pass ONLY unique parent test file paths on `argv` (so pytest skips
   importing untouched test files) and write the exact selected selectors (one
   per line) to a temporary file passed via `INVARIS_NODEIDS_FILE` for
   `invaris_gate1_plugin.py` to filter in `pytest_collection_modifyitems`.
3. Hard argv guardrail: if unique parent files exceed `max_argv_targets` (50),
   pass no positional file args on `argv` and filter exclusively via
   `INVARIS_NODEIDS_FILE`. `assert_safe_pytest_argv` enforces that no pytest
   subprocess invocation places parametrized nodeids or >50 positional targets
   on `argv`.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from invaris.layout import import_path_dirs
from invaris.paths import normalize_posix_path

PLUGIN_DIR = Path(__file__).resolve().parent / "_plugins"
MAX_ARGV_TARGETS = 30
DEFAULT_COLLAPSE_THRESHOLD = 0.80


def build_pytest_env(
    repo_root: Path,
    *,
    base_env: Mapping[str, str] | None = None,
    include_plugin: bool = True,
    report_path: Path | None = None,
    coverage_context: bool = False,
    nodeids_file: Path | None = None,
    sitecustomize_dir: Path | None = None,
    candidate_root: Path | None = None,
    worktree_root: Path | None = None,
) -> dict[str, str]:
    """Build subprocess env prepending optional `sitecustomize`, `src`, repo root, and plugin."""
    env = dict(base_env) if base_env is not None else dict(os.environ)
    py_paths: list[str] = []
    if sitecustomize_dir is not None:
        py_paths.append(str(sitecustomize_dir))
    py_paths.extend(str(repo_root / rel) for rel in import_path_dirs(repo_root))
    py_paths.append(str(repo_root))
    if include_plugin:
        py_paths.append(str(PLUGIN_DIR))

    strip_roots: list[Path] = []
    if candidate_root is not None:
        prev_wt = env.get("INVARIS_WORKTREE_ROOT", "")
        target_wt = (worktree_root or repo_root).resolve()
        if prev_wt:
            try:
                prev_wt_p = Path(prev_wt).resolve()
                if prev_wt_p != target_wt:
                    strip_roots.append(prev_wt_p)
            except OSError:
                pass
        prev_sc = env.get("INVARIS_SITECUSTOMIZE_DIR", "")
        if prev_sc and sitecustomize_dir is not None:
            try:
                prev_sc_p = Path(prev_sc).resolve()
                if prev_sc_p != sitecustomize_dir.resolve():
                    strip_roots.append(prev_sc_p)
            except OSError:
                pass

    existing = env.get("PYTHONPATH", "")
    if existing:
        for entry in existing.split(os.pathsep):
            if not entry:
                continue
            if strip_roots:
                try:
                    ep = Path(entry).resolve()
                    if any(ep == sr or ep.is_relative_to(sr) for sr in strip_roots):
                        continue
                except OSError:
                    pass
            py_paths.append(entry)

    dedup_py: list[str] = []
    seen_py: set[str] = set()
    for entry in py_paths:
        if entry and entry not in seen_py:
            seen_py.add(entry)
            dedup_py.append(entry)
    env["PYTHONPATH"] = os.pathsep.join(dedup_py)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["INVARIS_COVERAGE_CONTEXT"] = "1" if coverage_context else "0"
    env["INVARIS_REPO_ROOT"] = str(repo_root)
    env["INVARIS_PLUGIN_DIR"] = str(PLUGIN_DIR.resolve())
    if candidate_root is not None:
        env["INVARIS_CANDIDATE_ROOT"] = str(candidate_root.resolve())
        env["INVARIS_WORKTREE_ROOT"] = str((worktree_root or repo_root).resolve())
    else:
        env.pop("INVARIS_CANDIDATE_ROOT", None)
        env.pop("INVARIS_WORKTREE_ROOT", None)
    if sitecustomize_dir is not None:
        env["INVARIS_SITECUSTOMIZE_DIR"] = str(sitecustomize_dir.resolve())
    else:
        env.pop("INVARIS_SITECUSTOMIZE_DIR", None)
    if report_path is not None:
        env["INVARIS_PYTEST_REPORT"] = str(report_path)
    else:
        env.pop("INVARIS_PYTEST_REPORT", None)
    if nodeids_file is not None:
        env["INVARIS_NODEIDS_FILE"] = str(nodeids_file)
    else:
        env.pop("INVARIS_NODEIDS_FILE", None)
    return env


_FLAGS_WITH_VALUE = frozenset(
    {
        "-p",
        "-k",
        "-m",
        "-c",
        "-o",
        "-n",
        "-W",
        "--rootdir",
        "--basetemp",
        "--junitxml",
        "--maxfail",
        "--confcutdir",
        "--ignore",
        "--ignore-glob",
        "--deselect",
        "--tb",
        "--durations",
        "--durations-min",
        "--log-level",
        "--import-mode",
        "--asyncio-mode",
    }
)


_EARLY_EXIT_FLAGS = frozenset(
    {"-x", "--exitfirst", "--sw", "--stepwise", "--stepwise-skip", "--sw-skip"}
)


def strip_early_exit_pytest_args(args: Sequence[str], *, fallback_quiet: bool = True) -> list[str]:
    """Remove early-exit pytest flags (`-x`, `--maxfail`, `--sw`) so Gate 1 runs completely."""
    cleaned: list[str] = []
    i = 0
    after_double_dash = False
    while i < len(args):
        tok = args[i]
        if after_double_dash:
            cleaned.append(tok)
            i += 1
            continue
        if tok == "--":
            after_double_dash = True
            cleaned.append(tok)
            i += 1
            continue
        if tok in _EARLY_EXIT_FLAGS:
            i += 1
            continue
        if tok == "--maxfail":
            i += 2
            continue
        if tok.startswith("--maxfail="):
            i += 1
            continue
        if (
            tok.startswith("-")
            and not tok.startswith("--")
            and len(tok) > 2
            and "x" in tok[1:]
            and all(ch in "qvxs" for ch in tok[1:])
        ):
            rem = tok[1:].replace("x", "")
            if rem:
                cleaned.append(f"-{rem}")
            i += 1
            continue
        cleaned.append(tok)
        i += 1
    if not cleaned and fallback_quiet:
        return ["-q"]
    return cleaned


def extract_extra_pytest_args(test_cmd: Sequence[str] | None) -> list[str]:
    """Return user-configured pytest arguments stripped of the leading `pytest` executable."""
    if not test_cmd:
        return ["-q"]
    args = list(test_cmd)
    if args and Path(args[0]).name.startswith("pytest"):
        args = args[1:]
    elif len(args) >= 3 and args[1] == "-m" and args[2] == "pytest":
        args = args[3:]
    return args or ["-q"]


def extract_probe_pytest_flags(test_cmd: Sequence[str] | None) -> list[str]:
    """Extract flag-only pytest args from `[tools].test` for isolated HEAD probe runs."""
    raw = strip_early_exit_pytest_args(extract_extra_pytest_args(test_cmd), fallback_quiet=False)
    flags: list[str] = []
    i = 0
    while i < len(raw):
        tok = raw[i]
        if tok == "--":
            break
        if tok in ("-q", "--quiet", "--no-header"):
            i += 1
            continue
        if tok in _FLAGS_WITH_VALUE:
            flags.append(tok)
            if i + 1 < len(raw):
                flags.append(raw[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok.startswith("-"):
            flags.append(tok)
            i += 1
            continue
        i += 1
    return flags


@dataclass(frozen=True)
class PytestTargetPlan:
    argv_targets: list[str]
    nodeids_file: Path | None
    whole_files: list[str]
    subfile_nodeids: list[str]

    @property
    def needs_plugin(self) -> bool:
        return self.nodeids_file is not None


def _norm_target(target: str) -> str:
    return normalize_posix_path(target)


def build_pytest_target_plan(
    selected_targets: Sequence[str],
    tmp_dir: Path,
    *,
    known_counts_by_file: Mapping[str, int] | None = None,
    from_file_level_ast: bool = False,
    allow_whole_file_collapse: bool = True,
    collapse_threshold: float = DEFAULT_COLLAPSE_THRESHOLD,
    max_argv_targets: int = MAX_ARGV_TARGETS,
    tag: str = "targets",
) -> PytestTargetPlan:
    """Build an `ARG_MAX`-safe pytest argv + optional `INVARIS_NODEIDS_FILE` plan."""
    grouped: dict[str, set[str]] = {}
    bare_file_requested: set[str] = set()

    for raw in selected_targets:
        norm = _norm_target(raw)
        if not norm:
            continue
        if "::" in norm:
            tfile = norm.split("::", 1)[0]
            grouped.setdefault(tfile, set()).add(norm)
        else:
            grouped.setdefault(norm, set())
            bare_file_requested.add(norm)

    if not grouped:
        return PytestTargetPlan(
            argv_targets=[],
            nodeids_file=None,
            whole_files=[],
            subfile_nodeids=[],
        )

    whole_files: list[str] = []
    subfile_parents: list[str] = []
    subfile_nodeids: list[str] = []

    for tfile in sorted(grouped):
        fnodes = sorted(grouped[tfile])
        known = int((known_counts_by_file or {}).get(tfile, 0))
        ratio = (len(fnodes) / known) if known > 0 else 0.0
        is_whole = (
            from_file_level_ast
            or (tfile in bare_file_requested)
            or (allow_whole_file_collapse and known > 0 and ratio >= collapse_threshold)
        )
        if is_whole:
            whole_files.append(tfile)
        else:
            subfile_parents.append(tfile)
            subfile_nodeids.extend(fnodes)

    all_files = sorted(set(whole_files) | set(subfile_parents))
    tmp_dir.mkdir(parents=True, exist_ok=True)

    if not subfile_nodeids and len(all_files) <= max_argv_targets:
        return PytestTargetPlan(
            argv_targets=all_files,
            nodeids_file=None,
            whole_files=whole_files,
            subfile_nodeids=[],
        )

    lines = [*whole_files, *subfile_nodeids]
    safe_tag = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in tag)
    nodeids_path = tmp_dir / f"invaris_nodeids_{safe_tag}.txt"
    nodeids_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    argv_targets = all_files if len(all_files) <= max_argv_targets else []
    return PytestTargetPlan(
        argv_targets=argv_targets,
        nodeids_file=nodeids_path,
        whole_files=whole_files,
        subfile_nodeids=subfile_nodeids,
    )


def extract_pytest_positional_targets(cmd: Sequence[str]) -> list[str]:
    """Extract positional target arguments passed to pytest in `cmd`."""
    start_idx = 0
    for idx, tok in enumerate(cmd):
        if Path(tok).name.startswith("pytest"):
            start_idx = idx + 1
            break
        if tok == "pytest" and idx > 0 and cmd[idx - 1] == "-m":
            start_idx = idx + 1
            break

    targets: list[str] = []
    i = start_idx
    after_double_dash = False
    while i < len(cmd):
        tok = cmd[i]
        if after_double_dash:
            targets.append(tok)
            i += 1
            continue
        if tok == "--":
            after_double_dash = True
            i += 1
            continue
        if tok in _FLAGS_WITH_VALUE:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        targets.append(tok)
        i += 1
    return targets


def assert_safe_pytest_argv(
    cmd: Sequence[str],
    *,
    max_targets: int = MAX_ARGV_TARGETS,
) -> None:
    """Guardrail verifying pytest argv never carries parametrized nodeids or >50 targets."""
    targets = extract_pytest_positional_targets(cmd)
    if len(targets) > max_targets:
        raise ValueError(
            f"Unsafe pytest argv: {len(targets)} positional targets exceeds cap ({max_targets})."
        )
    for t in targets:
        if "::" in t and "[" in t:
            raise ValueError(
                f"Unsafe pytest argv: parametrized nodeid placed directly on argv ({t!r})."
            )


_SUBMODULE_MODE = "160000"
_SYMLINK_MODE = "120000"


def skip_second_paths_args(repo_root: Path) -> list[str]:
    """`--ignore` args for tracked submodules and links to folders inside the repo.

    A submodule holds another project's code and tests. A link to an in-repo folder is a
    second path to files collected already, and pytest stops when it loads a conftest twice.
    """
    try:
        listing = subprocess.run(
            ["git", "ls-files", "--stage", "-z"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=10.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if listing.returncode != 0:
        return []
    resolved_root = repo_root.resolve()
    args: list[str] = []
    for entry in listing.stdout.split("\0"):
        meta, _, rel = entry.partition("\t")
        mode = meta.split(" ", 1)[0]
        if not rel or mode not in (_SUBMODULE_MODE, _SYMLINK_MODE):
            continue
        if mode == _SYMLINK_MODE:
            target = (repo_root / rel).resolve()
            if not target.is_dir() or not target.is_relative_to(resolved_root):
                continue
        args.append(f"--ignore={rel}")
    return args
