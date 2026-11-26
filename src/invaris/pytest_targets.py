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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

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
) -> dict[str, str]:
    """Build subprocess env prepending `repo_root/src`, `repo_root`, and optional plugin dir."""
    env = dict(base_env) if base_env is not None else dict(os.environ)
    py_paths: list[str] = []
    if (repo_root / "src").is_dir():
        py_paths.append(str(repo_root / "src"))
    py_paths.append(str(repo_root))
    if include_plugin:
        py_paths.append(str(PLUGIN_DIR))
    existing = env.get("PYTHONPATH", "")
    if existing:
        py_paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(py_paths)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["INVARIS_COVERAGE_CONTEXT"] = "1" if coverage_context else "0"
    env["INVARIS_REPO_ROOT"] = str(repo_root)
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
    }
)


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
    return target.replace("\\", "/").strip()


def build_pytest_target_plan(
    selected_targets: Sequence[str],
    tmp_dir: Path,
    *,
    known_counts_by_file: Mapping[str, int] | None = None,
    from_file_level_ast: bool = False,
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
            or (known > 0 and ratio >= collapse_threshold)
        )
        if is_whole:
            whole_files.append(tfile)
        else:
            subfile_parents.append(tfile)
            subfile_nodeids.extend(fnodes)

    all_files = sorted(set(whole_files) | set(subfile_parents))
    tmp_dir.mkdir(parents=True, exist_ok=True)

    # Case 1: 100% whole-file collapsed and fits safely on argv -> no nodeid filter file needed.
    if not subfile_nodeids and len(all_files) <= max_argv_targets:
        return PytestTargetPlan(
            argv_targets=all_files,
            nodeids_file=None,
            whole_files=whole_files,
            subfile_nodeids=[],
        )

    # Case 2: strict sub-file subset OR > max_argv_targets files -> write INVARIS_NODEIDS_FILE.
    # Whole files are written as bare POSIX paths so the plugin selects every test in those files;
    # sub-file selections are written as exact nodeids (or bare function/class prefixes).
    lines = [*whole_files, *subfile_nodeids]
    safe_tag = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in tag)
    nodeids_path = tmp_dir / f"invaris_nodeids_{safe_tag}.txt"
    nodeids_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Pass unique parent files on argv when <= max_argv_targets so pytest skips untouched files.
    argv_targets = all_files if len(all_files) <= max_argv_targets else []
    return PytestTargetPlan(
        argv_targets=argv_targets,
        nodeids_file=nodeids_path,
        whole_files=whole_files,
        subfile_nodeids=subfile_nodeids,
    )


def extract_pytest_positional_targets(cmd: Sequence[str]) -> list[str]:
    """Extract positional target arguments passed to pytest in `cmd`."""
    # Find where pytest arguments start (after `pytest` or `-m pytest`).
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
