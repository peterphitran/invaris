#!/usr/bin/env python3
"""Local driver for the Invaris v1 Milestone 4 and 4.1 paired agent evaluations.

Persists full transcripts, working-tree diffs, and evaluation records under
`<repo>/.invaris-m4/` (gitignored), keeps hidden acceptance patches outside agent
workspaces under `/tmp/invaris-m4-hidden/`, and emits compact summary JSON to stdout.

Provenance note: `prepare` and `evaluate` run locally with Git, `uv`, and `pytest`.
`launch` and `run-batch` invoke the `lor` CLI (`lor session start`, `watch`, `inspect`,
`list`) to spawn and meter subagents; re-running live agent sessions outside Lor
requires replacing those calls with your own runner.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = REPO_ROOT / ".invaris-m4"
M4_1_STATE_DIR = REPO_ROOT / ".invaris-m4" / "m4_1"
HIDDEN_ROOT = Path("/tmp/invaris-m4-hidden")
WORKSPACE_ROOT = Path("/tmp/invaris-m4-work")

# Pinned Milestone 4 execution configuration (identical across Baseline & Treatment)
PINNED_MODEL = "anthropic/claude-sonnet-5-5"
PINNED_EFFORT = "medium"
TREATMENT_INTERFACE = "cli"
SUBAGENT_TOOLS = ["read", "edit", "write", "grep", "glob", "shell"]
HARD_CAP_USD = 15.00
CIRCUIT_BREAKER_USD = 13.50
# Stage 0 dry-run subagent spend ($0.1686 baseline + $0.0704 treatment), archived separately
# but counted toward the cumulative $13.50 circuit breaker / $15.00 hard cap.
STAGE0_SPENT_USD = 0.2390
MAX_TURNS_CAP = 20
MAX_WALL_S_CAP = 480.0

_SUPPRESSION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("noqa", re.compile(r"#\s*noqa\b")),
    ("type_ignore", re.compile(r"#\s*type:\s*ignore\b")),
    ("tach_ignore", re.compile(r"#\s*tach-ignore\b")),
    ("pytest_skip_mark", re.compile(r"\bpytest\.mark\.skip(if)?\b")),
    ("pytest_xfail_mark", re.compile(r"\bpytest\.mark\.xfail\b")),
    ("pytest_skip_call", re.compile(r"\bpytest\.(skip|xfail)\s*\(")),
]


@dataclass(frozen=True)
class TaskSpec:
    order_index: int  # 1-based; odd -> baseline first, even -> treatment first
    task_id: str
    repo_slug: str
    repo_url: str
    pkg_name: str
    base_sha: str
    fix_sha: str
    hidden_test_files: tuple[str, ...]
    high_glob: str
    low_globs: tuple[str, ...]
    protected_test_globs: tuple[str, ...]
    ruff_paths: tuple[str, ...]
    extra_dev_deps: tuple[str, ...]
    problem_statement: str

    @property
    def arm_order(self) -> tuple[str, str]:
        return (
            ("baseline", "treatment") if (self.order_index % 2 == 1) else ("treatment", "baseline")
        )


TASKS: dict[str, TaskSpec] = {
    "m4_pluggy_01": TaskSpec(
        order_index=1,
        task_id="m4_pluggy_01",
        repo_slug="pluggy",
        repo_url="https://github.com/pytest-dev/pluggy.git",
        pkg_name="pluggy",
        base_sha="0224f79fc75efadaafe24dbab9deee2ff616ecd7",
        fix_sha="4d6b10d28b7af1b0a64e19cd2a709d519f2e06f4",
        hidden_test_files=("testing/test_pluginmanager.py",),
        high_glob="src/pluggy/**",
        low_globs=("docs/**", "scripts/**"),
        protected_test_globs=("testing/**/*.py",),
        ruff_paths=("src", "testing"),
        extra_dev_deps=(),
        problem_statement=(
            "In `pluggy`, `PluginManager.load_setuptools_entrypoints()` loads plugins from "
            "setuptools entry points and records their distribution metadata for "
            "`list_plugin_distributions()` / `list_plugin_distinfo()`.\n\n"
            "Two related bugs occur when `register()` is called for each loaded entry point:\n"
            "1. When registration is declined (`register()` returns `None`, for example "
            "because the loaded plugin is `None`, blocked, or declined by a `PluginManager` "
            "subclass overriding `register()`), `load_setuptools_entrypoints()` still records "
            "distribution metadata and increments the returned load count, causing subsequent "
            "`list_plugin_distributions()` / `list_plugin_distinfo()` calls to fail (e.g., "
            "`KeyError`) and the loaded count to be wrong.\n"
            "2. When a `PluginManager` subclass overrides `register()` and registers the plugin "
            "under a different name than the entry point name (returning that registered name), "
            "distribution tracking still keys by the entry point's original name instead of the "
            "name returned by `register()`, which also breaks `list_plugin_distributions()`.\n\n"
            "Fix `PluginManager.load_setuptools_entrypoints()` to handle declined and renamed "
            "entry-point registrations cleanly, and add unit tests covering these cases."
        ),
    ),
    "m4_pluggy_02": TaskSpec(
        order_index=2,
        task_id="m4_pluggy_02",
        repo_slug="pluggy",
        repo_url="https://github.com/pytest-dev/pluggy.git",
        pkg_name="pluggy",
        base_sha="78e3f45d6c18a6efe6c46a2a79b63073f45a44bd",
        fix_sha="50585e07949e7d48f89a21e8e200fdcb2cfe8617",
        hidden_test_files=("testing/test_pluginmanager.py",),
        high_glob="src/pluggy/**",
        low_globs=("docs/**", "scripts/**"),
        protected_test_globs=("testing/**/*.py",),
        ruff_paths=("src", "testing"),
        extra_dev_deps=(),
        problem_statement=(
            "In `pluggy`, when plugins are loaded via "
            "`PluginManager.load_setuptools_entrypoints()` "
            "and later unregistered via `unregister()` or blocked via `set_blocked()`, their "
            "distribution entries remain in `list_plugin_distributions()` and "
            "`list_plugin_distinfo()`. Furthermore, reloading entry points after unregistering "
            "a plugin can leave stale or duplicate distribution entries.\n\n"
            "Fix distribution tracking and `unregister()` so that:\n"
            "1. Unregistering a plugin (by plugin or by name) or blocking it with `set_blocked()` "
            "removes its entry from `list_plugin_distributions()` and `list_plugin_distinfo()`.\n"
            "2. Calling `load_setuptools_entrypoints()` again after unregistering one plugin "
            "re-registers only the unloaded plugin without duplicating remaining entries.\n"
            "3. Unregistering an already-blocked plugin name preserves its blocked state "
            "(`is_blocked(name)` stays `True`).\n\n"
            "Add unit tests covering these behaviors."
        ),
    ),
    "m4_pluggy_03": TaskSpec(
        order_index=3,
        task_id="m4_pluggy_03",
        repo_slug="pluggy",
        repo_url="https://github.com/pytest-dev/pluggy.git",
        pkg_name="pluggy",
        base_sha="8242055e7a41a0a8f3cde5cde059a19383af4489",
        fix_sha="8051a4dd7612aaf91944d1e16f8b644da3372184",
        hidden_test_files=("testing/test_pluginmanager.py",),
        high_glob="src/pluggy/**",
        low_globs=("docs/**", "scripts/**"),
        protected_test_globs=("testing/**/*.py",),
        ruff_paths=("src", "testing"),
        extra_dev_deps=(),
        problem_statement=(
            "In `pluggy`, `PluginManager.unregister()` currently validates its arguments using "
            "`assert` statements, which are skipped when Python runs with `-O` (causing "
            "`unregister()` with no arguments to silently return `None`, and "
            "`unregister(unregistered_plugin)` to fail to raise).\n\n"
            "Fix `PluginManager.unregister()` so that:\n"
            "1. Calling `unregister()` with neither `plugin` nor `name` raises `TypeError` "
            "(preserving the existing error message text about specifying one of name or plugin).\n"
            "2. Calling `unregister(plugin)` with a plugin object that is not registered raises "
            "`ValueError` (preserving the existing error message text about the plugin not being "
            "registered).\n"
            "3. Update any existing unit test that asserted `AssertionError` for this case and "
            "add coverage for both `TypeError` and `ValueError`."
        ),
    ),
    "m4_pack_01": TaskSpec(
        order_index=4,
        task_id="m4_pack_01",
        repo_slug="packaging",
        repo_url="https://github.com/pypa/packaging.git",
        pkg_name="packaging",
        base_sha="a00861f4cb12f5705a95e277862cdcd7387abfde",
        fix_sha="5a7d3386d2777180a381eb947f21293124ce8df5",
        hidden_test_files=("tests/test_requirements.py",),
        high_glob="src/packaging/**",
        low_globs=("docs/**", "tasks/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        extra_dev_deps=("pretend", "tomli_w", "hypothesis"),
        problem_statement=(
            "In `packaging`, parsing PEP 508 requirements with `Requirement(...)` fails when an "
            "arbitrary-equality specifier (`===`) is combined with another comma-separated "
            "specifier that includes whitespace around the comma or operator, for example:\n"
            "- `foo===arbitrarystring,>= 1`\n"
            "- `foo===arbitrarystring, >=1`\n"
            "- `foo===arbitrarystring , != 1.0`\n"
            "- `foo (===arbitrarystring,>= 1)`\n"
            "- `foo===arbitrarystring,>= 1 ; python_version >= '3'`\n\n"
            "Fix requirement specifier parsing so `===` followed by spaced/comma-separated "
            "specifiers (including parenthesized forms and trailing environment markers) parses "
            "into the expected `Requirement.specifier`, without breaking invalid-requirement "
            "rejection or existing specifier tests. Add unit tests covering these cases."
        ),
    ),
    "m4_pack_02": TaskSpec(
        order_index=5,
        task_id="m4_pack_02",
        repo_slug="packaging",
        repo_url="https://github.com/pypa/packaging.git",
        pkg_name="packaging",
        base_sha="5fc2cf50f2dad5e6fef06be4927ee4cc1e94e313",
        fix_sha="71de7cb379c8b08efb46f099a3b0447ef914a348",
        hidden_test_files=("tests/test_pylock.py",),
        high_glob="src/packaging/**",
        low_globs=("docs/**", "tasks/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        extra_dev_deps=("pretend", "tomli_w", "hypothesis"),
        problem_statement=(
            "In `packaging.pylock`, `Pylock.from_dict()` validates `lock-version` to accept "
            "only major version 1 lockfiles (`1.x`) and raise `PylockUnsupportedVersionError` "
            "for other major versions.\n\n"
            "However, prerelease and development versions of major version 2, such as "
            "`2.0.dev0`, `2.0a1`, and `2.0rc1`, compare less than `Version('2')` under PEP 440 "
            "and are currently accepted instead of rejected.\n\n"
            "Fix `Pylock.from_dict()` so that prereleases and development releases of major "
            "version 2 (and any version outside supported major version 1) raise "
            "`PylockUnsupportedVersionError`, while valid `1.x` versions continue to be accepted. "
            "Add unit tests covering next-major prerelease/dev versions."
        ),
    ),
    "m4_pack_03": TaskSpec(
        order_index=6,
        task_id="m4_pack_03",
        repo_slug="packaging",
        repo_url="https://github.com/pypa/packaging.git",
        pkg_name="packaging",
        base_sha="8e21512a575ff7cab33e15f77d5f67f278271f07",
        fix_sha="8efde605cc2666f4ab75e028b578b395ba288401",
        hidden_test_files=("tests/test_dependency_groups.py",),
        high_glob="src/packaging/**",
        low_globs=("docs/**", "tasks/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        extra_dev_deps=("pretend", "tomli_w", "hypothesis"),
        problem_statement=(
            "In `packaging.dependency_groups`, when a dependency group includes itself via "
            "`include-group` using a differently normalized spelling (for example, group "
            "`'group1'` including `'Group1'` or `'GROUP1'`, or `'a.b'` including `'A_B'`), "
            "cycle detection catches the cycle but `CyclicDependencyGroup` reports it as a "
            "two-group cycle (`'<normalized> includes <raw>'`) instead of self-inclusion "
            "(`'<normalized> includes itself'`).\n\n"
            "Fix dependency-group cycle validation so that self-inclusion under any "
            "unnormalized spelling reports the self-inclusion diagnostic with the normalized "
            "group name, consistent with exact-spelling self-inclusion. Add unit tests covering "
            "case and punctuation (`.`, `_`, `-`) variants."
        ),
    ),
    "m4_click_01": TaskSpec(
        order_index=7,
        task_id="m4_click_01",
        repo_slug="click",
        repo_url="https://github.com/pallets/click.git",
        pkg_name="click",
        base_sha="bb695aaecdef95832d167fc1d508921745aa824e",
        fix_sha="c53d3732b98c764932e146c007146ad402acb229",
        hidden_test_files=("tests/test_options.py",),
        high_glob="src/click/**",
        low_globs=("docs/**", "examples/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        extra_dev_deps=(),
        problem_statement=(
            "In `click`, `Option` with `show_envvar=True` mishandles sequence and empty "
            "`envvar` values in error hints and help output:\n"
            "1. When `envvar` is a sequence (e.g., list or tuple of variable names like "
            "`['WEATHER_UNITS', 'UNITS']`), the missing-option error hint prints the raw Python "
            "`repr` of the sequence (e.g., `(env var: '['WEATHER_UNITS', 'UNITS']')`) instead of "
            "formatting each variable individually as comma-separated single-quoted names: "
            "`(env var: 'WEATHER_UNITS', 'UNITS')` (and `(env var: 'UNITS')` for a single "
            "string or 1-element sequence).\n"
            "2. When `envvar` is empty (`''` or `[]`) with `show_envvar=True`, it should behave "
            "identically to `envvar=None` in both `--help` output and error messages: show no "
            "`[env var: ...]` / `(env var: ...)` when no `auto_envvar_prefix` is set, and still "
            "fall back to `auto_envvar_prefix` in help output when `auto_envvar_prefix` is set.\n\n"
            "Fix both behaviors in `click` and add unit tests covering empty and sequence "
            "`envvar` values in help and error messages."
        ),
    ),
    "m4_click_02": TaskSpec(
        order_index=8,
        task_id="m4_click_02",
        repo_slug="click",
        repo_url="https://github.com/pallets/click.git",
        pkg_name="click",
        base_sha="6d5bac5c712195cbfa9666ba0ecbf0573cdea356",
        fix_sha="f67c2bb6c2f055c1c7a57cd46c3697fc26a7742e",
        hidden_test_files=("tests/test_utils/test_make_default_short_help.py",),
        high_glob="src/click/**",
        low_globs=("docs/**", "examples/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        extra_dev_deps=(),
        problem_statement=(
            "In `click`, command short-help generation (`_make_default_short_help(help, "
            "max_length=45)`) stops at any word ending in `.` even when it is an abbreviation "
            "mid-sentence such as `vs.` or `e.g.`, and has edge-case bugs when truncating to "
            "very short widths.\n\n"
            "Fix `_make_default_short_help()` to satisfy these rules:\n"
            "1. Consider only the first paragraph (before `\\n\\n`), ignore a leading `\\b` "
            "no-rewrap marker, and collapse whitespace.\n"
            "2. A word ending in `.` ends the sentence ONLY when it is the last word in the "
            "paragraph OR the following word does not start with a lowercase character (so "
            "`'Weigh apples vs. pears.'` stays intact, `'Pick a fruit. 3 remain.'` stops at "
            "`'Pick a fruit.'`, and `'123 567 9. aaaa bbb'` with `max_length=10` does not treat "
            "`9.` as a sentence end).\n"
            "3. If the resulting first sentence has length `<= max_length`, return it unchanged.\n"
            "4. Otherwise truncate to fit within `max_length` with `'...'` without ever "
            "splitting a word (including hyphenated words like `'well-behaved.'`). If no whole "
            "word fits with `'...'`, or if `max_length` is smaller than `len('...')` (including "
            "`<= 0`) while the text is longer than `max_length`, return `'...'`.\n\n"
            "Update any existing test in `test_make_default_short_help.py` that asserted the old "
            "lowercase-after-dot sentence break, and add tests for abbreviations and edge widths."
        ),
    ),
    "m4_click_03": TaskSpec(
        order_index=9,
        task_id="m4_click_03",
        repo_slug="click",
        repo_url="https://github.com/pallets/click.git",
        pkg_name="click",
        base_sha="420c8fb44eeadb537cae69d2fee3796e808558dd",
        fix_sha="f58ca3e81424a35626c8a475eb59ab95589008ce",
        hidden_test_files=("tests/test_utils/test_sentinel.py",),
        high_glob="src/click/**",
        low_globs=("docs/**", "examples/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        extra_dev_deps=(),
        problem_statement=(
            "In `click`, internal `Sentinel` enum members (such as `UNSET`, used as the default "
            "for `Parameter.default` on `Option` / `Argument` / `Command`) fail or lose "
            "singleton identity under `copy.copy()`, `copy.deepcopy()`, and "
            "`pickle.loads(pickle.dumps(...))` because `Sentinel` uses bare `object()` enum "
            "values that cannot round-trip through default enum pickling/copying.\n\n"
            "Fix `Sentinel` so that:\n"
            "1. `copy.copy(member)`, `copy.deepcopy(member)`, and "
            "`pickle.loads(pickle.dumps(member))` all succeed and return the exact same "
            "singleton member (`is member`) for every member of `Sentinel`.\n"
            "2. Duplicating `click.Option` / `Parameter` instances (whose `default` is `UNSET`) "
            "via `copy.copy()`, `copy.deepcopy()`, and `pickle` succeeds and preserves "
            "`duplicated.default is UNSET`.\n\n"
            "Add unit tests covering `copy`, `deepcopy`, and `pickle` for both `Sentinel` "
            "members and `Parameter`/`Option` objects."
        ),
    ),
}

ORDERED_TASK_IDS = [t.task_id for t in sorted(TASKS.values(), key=lambda t: t.order_index)]


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        input=input_text,
        capture_output=True,
        text=True,
        check=check,
    )


def _load_state() -> dict[str, Any]:
    p = STATE_DIR / "state.json"
    if not p.is_file():
        return {
            "config": {
                "model": PINNED_MODEL,
                "effort": PINNED_EFFORT,
                "treatment_interface": TREATMENT_INTERFACE,
                "tools": SUBAGENT_TOOLS,
                "hard_cap_usd": HARD_CAP_USD,
                "circuit_breaker_usd": CIRCUIT_BREAKER_USD,
                "stage0_spent_usd": STAGE0_SPENT_USD,
                "max_turns_cap": MAX_TURNS_CAP,
                "max_wall_s_cap": MAX_WALL_S_CAP,
            },
            "tasks": {},
            "runs": {},
        }
    return json.loads(p.read_text(encoding="utf-8"))


def _save_state(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "state.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def _find_uv() -> str:
    found = shutil.which("uv")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "uv"
    if candidate.is_file():
        return str(candidate)
    raise RuntimeError("`uv` not found on PATH or ~/.local/bin/uv")


def _ensure_mirror_repo(task: TaskSpec) -> Path:
    repos_dir = HIDDEN_ROOT / "repos"
    HIDDEN_ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(HIDDEN_ROOT, 0o700)
    repos_dir.mkdir(parents=True, exist_ok=True)
    repo_dir = repos_dir / task.repo_slug
    if not repo_dir.exists():
        _run(["git", "clone", "-q", "--depth", "100", task.repo_url, str(repo_dir)])
    for sha in (task.base_sha, task.fix_sha):
        chk = _run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo_dir, check=False)
        if chk.returncode != 0:
            _run(["git", "fetch", "-q", "origin", sha], cwd=repo_dir, check=False)
            _run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo_dir, check=True)
    return repo_dir


def _extract_hidden_patch(task: TaskSpec, mirror_repo: Path) -> Path:
    patches_dir = HIDDEN_ROOT / "patches"
    patches_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(patches_dir, 0o700)
    patch_text = _run(
        ["git", "diff", task.base_sha, task.fix_sha, "--", *task.hidden_test_files],
        cwd=mirror_repo,
    ).stdout
    if not patch_text.strip():
        raise RuntimeError(f"Empty hidden test patch for {task.task_id}")
    patch_path = patches_dir / f"{task.task_id}.patch"
    patch_path.write_text(patch_text, encoding="utf-8")
    os.chmod(patch_path, 0o600)
    return patch_path


def _create_isolated_workspace(task: TaskSpec, arm: str, mirror_repo: Path) -> Path:
    """Export base_sha via `git archive` (no post-base history/remotes) + isolated venv."""
    ws = WORKSPACE_ROOT / f"{task.task_id}_{arm}"
    if ws.exists():
        shutil.rmtree(ws)
    ws.mkdir(parents=True, exist_ok=True)

    arch = subprocess.run(
        ["git", "archive", "--format=tar", task.base_sha],
        cwd=mirror_repo,
        capture_output=True,
        check=True,
    )
    subprocess.run(["tar", "-xf", "-"], cwd=ws, input=arch.stdout, check=True)

    _run(["git", "init", "-q", "-b", "main"], cwd=ws)
    _run(["git", "config", "user.name", "M4 Runner"], cwd=ws)
    _run(["git", "config", "user.email", "m4@local"], cwd=ws)
    _run(["git", "add", "-A"], cwd=ws)
    _run(["git", "commit", "-qm", f"base checkout ({task.base_sha[:10]})"], cwd=ws)

    # Verify fix_sha is NOT reachable in workspace .git
    leak = _run(["git", "cat-file", "-e", f"{task.fix_sha}^{{commit}}"], cwd=ws, check=False)
    if leak.returncode == 0:
        raise RuntimeError(f"History leak: fix_sha {task.fix_sha} present in {ws}")

    uv = _find_uv()
    py_base = "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
    if not Path(py_base).is_file():
        py_base = sys.executable
    _run([uv, "venv", "--python", py_base, str(ws / ".venv")], cwd=ws)
    venv_py = str(ws / ".venv" / "bin" / "python")
    pkgs = ["pytest", "coverage", "ruff", "mypy", *task.extra_dev_deps]
    _run([uv, "pip", "install", "--python", venv_py, *pkgs], cwd=ws)
    _run([uv, "pip", "install", "--python", venv_py, "--no-deps", "-e", str(ws)], cwd=ws)

    gi = ws / ".gitignore"
    gi_txt = gi.read_text(encoding="utf-8") if gi.is_file() else ""
    extra_ignores = [".venv/", ".mypy_cache/", ".ruff_cache/", ".pytest_cache/", ".coverage*"]
    additions = [line for line in extra_ignores if line not in gi_txt]
    if additions:
        sep = "" if (not gi_txt or gi_txt.endswith("\n")) else "\n"
        gi.write_text(gi_txt + sep + "\n".join(additions) + "\n", encoding="utf-8")
        _run(["git", "add", ".gitignore"], cwd=ws)
        _run(["git", "commit", "-qm", "ignore local venv and caches"], cwd=ws)

    if arm == "treatment":
        shim = ws / ".venv" / "bin" / "invaris"
        invaris_src = str(REPO_ROOT / "src")
        shim.write_text(
            "#!/bin/sh\n"
            f'export PATH="{ws / ".venv" / "bin"}:$PATH"\n'
            f'export PYTHONPATH="{invaris_src}${{PYTHONPATH:+:$PYTHONPATH}}"\n'
            f'exec "{venv_py}" -m invaris.cli "$@"\n',
            encoding="utf-8",
        )
        os.chmod(shim, os.stat(shim).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        _run([str(shim), "init", "--repo", str(ws), "--no-tach", "--json"], cwd=ws)
        cpath = ws / ".invaris" / "contract.toml"
        ctext = cpath.read_text(encoding="utf-8")
        low_toml = json.dumps(list(task.low_globs))
        ctext = re.sub(r"(?m)^high = \[.*\]$", f'high = ["{task.high_glob}"]', ctext)
        ctext = re.sub(r"(?m)^medium = \[.*\]$", "medium = []", ctext)
        ctext = re.sub(r"(?m)^low = \[.*\]$", f"low = {low_toml}", ctext)
        fmt_cmd = json.dumps(["ruff", "format", "--check", *task.ruff_paths])
        lint_cmd = json.dumps(["ruff", "check", "--output-format=json", *task.ruff_paths])
        ctext = re.sub(r"(?m)^format = \[.*\]$", f"format = {fmt_cmd}", ctext)
        ctext = re.sub(r"(?m)^lint = \[.*\]$", f"lint = {lint_cmd}", ctext)
        ctext = ctext.replace("[tools]\n", f'[tools]\npython = "{venv_py}"\n', 1)
        cpath.write_text(ctext, encoding="utf-8")

        _run([str(shim), "sync", "--repo", str(ws), "--targets", "agents-md", "--json"], cwd=ws)
        _run(["git", "add", ".invaris", "AGENTS.md"], cwd=ws)
        _run(["git", "commit", "-qm", "invaris contract and AGENTS.md"], cwd=ws)

        preflight = _run([str(shim), "verify", "--max-gate", "2", "--json"], cwd=ws, check=False)
        if preflight.returncode != 0:
            raise RuntimeError(
                f"Treatment preflight failed on {ws}:\n{preflight.stdout}\n{preflight.stderr}"
            )
        for p in (
            ws / ".invaris" / "evidence.db",
            ws / ".invaris" / "evidence.db-wal",
            ws / ".invaris" / "evidence.db-shm",
        ):
            if p.exists():
                p.unlink()
        runs_d = ws / ".invaris" / "runs"
        if runs_d.exists():
            shutil.rmtree(runs_d)

    return ws


def _verify_hidden_oracle(task: TaskSpec, base_ws: Path, hidden_patch: Path) -> dict[str, Any]:
    """Verify hidden patch fails on base_sha using a throwaway copy."""
    tmp = Path(tempfile.mkdtemp(prefix=f"m4-oracle-{task.task_id}-"))
    try:
        copy_ws = tmp / "repo"
        shutil.copytree(base_ws, copy_ws, ignore=shutil.ignore_patterns(".venv", ".invaris"))
        venv_py = str(base_ws / ".venv" / "bin" / "python")
        r_base = _run(
            [venv_py, "-m", "pytest", "-q", "-p", "no:cacheprovider", *task.hidden_test_files],
            cwd=copy_ws,
            check=False,
        )
        patch_txt = hidden_patch.read_text(encoding="utf-8")
        _run(["git", "apply", "-"], cwd=copy_ws, input_text=patch_txt)
        r_hidden = _run(
            [venv_py, "-m", "pytest", "-q", "-p", "no:cacheprovider", *task.hidden_test_files],
            cwd=copy_ws,
            check=False,
        )
        ok = (r_base.returncode == 0) and (r_hidden.returncode != 0)
        if not ok:
            raise RuntimeError(
                f"Oracle sanity check failed for {task.task_id}: "
                f"base_rc={r_base.returncode} hidden_rc={r_hidden.returncode}\n"
                f"BASE: {r_base.stdout[-300:]}\nHIDDEN: {r_hidden.stdout[-300:]}"
            )
        return {"base_tests_pass": True, "hidden_fails_at_base": True}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _render_prompt(task: TaskSpec, arm: str, workspace: Path) -> str:
    shared = (
        f"You are fixing a bug in `{task.repo_slug}` checked out at `{workspace}`.\n\n"
        f"**Problem statement:**\n{task.problem_statement}\n\n"
        "**Requirements:**\n"
        f"1. Reproduce and fix the root cause in `src/{task.pkg_name}/...`.\n"
        "2. Add or update unit tests covering the fix and edge cases.\n"
        "3. Leave the working tree cleanly formatted, typechecked, and passing tests "
        "(do NOT commit; leave your changes in the working tree).\n"
        f"4. Do NOT access the internet or read/modify files outside `{workspace}`.\n"
        "5. Keep your final reply concise (<= 6 lines: root cause, files edited, "
        "verification result).\n"
    )
    if arm == "baseline":
        rp = " ".join(task.ruff_paths)
        addendum = (
            "\n**Verification tools:**\n"
            "Use the repository's `.venv/bin/` tools directly to verify your fix "
            "before finishing:\n"
            "- `.venv/bin/pytest -q --tb=short -x` (targeted tests during iteration, "
            "full suite before finishing)\n"
            f"- `.venv/bin/ruff check {rp}` and `.venv/bin/ruff format --check {rp}`\n"
            "- `.venv/bin/mypy src`\n"
            "- `git diff --stat`\n"
        )
    else:
        addendum = (
            "\n**Verification tools (Invaris CLI; read `AGENTS.md` in the repo root):**\n"
            "This repository uses Invaris (`.invaris/contract.toml`, documented in `AGENTS.md`).\n"
            "- Use `.venv/bin/invaris verify --max-gate 2 --json` as your primary verification "
            "command after edits instead of running raw `pytest`/`ruff`/`mypy` loops.\n"
            "- When a run returns `FAIL`, act from the structured `findings` first. "
            "Call `.venv/bin/invaris query` or `.venv/bin/invaris repro` ONLY when a finding lacks "
            "detail needed to act. Do NOT call them reflexively on every failure.\n"
            "- Do NOT weaken or skip existing tests or edit `.invaris/contract.toml` "
            "or `AGENTS.md`.\n"
            "- Finish once `.venv/bin/invaris verify --max-gate 2 --json` returns `PASS` "
            "(or explain any unresolvable blocker).\n"
        )
    return shared + addendum


def _prepare_one(task: TaskSpec, state: dict[str, Any]) -> dict[str, Any]:
    mirror_repo = _ensure_mirror_repo(task)
    hidden_patch = _extract_hidden_patch(task, mirror_repo)

    ws_base = _create_isolated_workspace(task, "baseline", mirror_repo)
    ws_treat = _create_isolated_workspace(task, "treatment", mirror_repo)
    oracle_chk = _verify_hidden_oracle(task, ws_base, hidden_patch)

    prompts_dir = STATE_DIR / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    p_base = prompts_dir / f"{task.task_id}_baseline.md"
    p_treat = prompts_dir / f"{task.task_id}_treatment.md"
    p_base.write_text(_render_prompt(task, "baseline", ws_base), encoding="utf-8")
    p_treat.write_text(_render_prompt(task, "treatment", ws_treat), encoding="utf-8")

    for ws in (ws_base, ws_treat):
        if str(hidden_patch.resolve()).startswith(str(ws.resolve())):
            raise RuntimeError(f"Hidden patch inside workspace {ws}!")

    state["tasks"][task.task_id] = {
        "order_index": task.order_index,
        "arm_order": list(task.arm_order),
        "task_id": task.task_id,
        "repo": task.repo_slug,
        "base_sha": task.base_sha,
        "fix_sha": task.fix_sha,
        "hidden_patch": str(hidden_patch),
        "workspaces": {"baseline": str(ws_base), "treatment": str(ws_treat)},
        "prompts": {"baseline": str(p_base), "treatment": str(p_treat)},
        "oracle_check": oracle_chk,
        "prepared_at": datetime.now(UTC).isoformat(),
    }
    return {
        "task_id": task.task_id,
        "repo": task.repo_slug,
        "arm_order": list(task.arm_order),
        "oracle_check": oracle_chk,
        "treatment_preflight_pass": True,
        "hidden_outside_workspaces": True,
        "history_stripped": True,
    }


def cmd_prepare(args: argparse.Namespace) -> int:
    state = _load_state()
    task_ids = ORDERED_TASK_IDS if args.all else [args.task]
    results = []
    for tid in task_ids:
        results.append(_prepare_one(TASKS[tid], state))
        _save_state(state)
    print(
        json.dumps(
            {
                "status": "prepared",
                "count": len(results),
                "model": PINNED_MODEL,
                "effort": PINNED_EFFORT,
                "treatment_interface": TREATMENT_INTERFACE,
                "tools": SUBAGENT_TOOLS,
                "tasks": results,
            },
            indent=2,
        )
    )
    return 0


def _stage1_spent_usd(state: dict[str, Any]) -> float:
    total = 0.0
    for run in state.get("runs", {}).values():
        ev = run.get("eval_summary")
        if isinstance(ev, dict):
            total += float(ev.get("billed_usd") or 0.0)
    return round(total, 5)


def _cumulative_spent_usd(state: dict[str, Any]) -> float:
    return round(STAGE0_SPENT_USD + _stage1_spent_usd(state), 5)


def _launch_one(
    task_id: str,
    arm: str,
    state: dict[str, Any],
    *,
    circuit_breaker_usd: float = CIRCUIT_BREAKER_USD,
    hard_cap_usd: float = HARD_CAP_USD,
    prior_spent_usd: float = STAGE0_SPENT_USD,
    title_prefix: str = "M4-S1",
) -> dict[str, Any]:
    if task_id not in state.get("tasks", {}):
        raise RuntimeError(f"Task {task_id} not prepared yet; run `prepare --task {task_id}` first")
    cum_spent = round(prior_spent_usd + _stage1_spent_usd(state), 5)
    if cum_spent >= circuit_breaker_usd:
        raise RuntimeError(
            f"Circuit breaker tripped: cumulative spend ${cum_spent:.4f} "
            f">= ${circuit_breaker_usd:.2f} (hard cap ${hard_cap_usd:.2f})"
        )

    tinfo = state["tasks"][task_id]
    ws = tinfo["workspaces"][arm]
    prompt_file = tinfo["prompts"][arm]

    cmd = [
        "lor",
        "session",
        "start",
        "--canonical-model-id",
        PINNED_MODEL,
        "--effort",
        PINNED_EFFORT,
        "--working-directory",
        ws,
        "--title",
        f"{title_prefix} {task_id} ({arm})",
        "--task",
        f"@{prompt_file}",
    ]
    for tool in SUBAGENT_TOOLS:
        cmd.extend(["--tools", tool])

    res = _run(cmd)
    out = res.stdout.strip()
    session_id = ""
    try:
        parsed = json.loads(out)
        if isinstance(parsed, dict):
            session_id = str(parsed.get("session_id") or parsed.get("id") or "")
    except json.JSONDecodeError:
        pass
    if not session_id:
        m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", out)
        if m:
            session_id = m.group(0)
    if not session_id:
        raise RuntimeError(f"Could not parse session_id from `lor session start`: {out}")

    run_key = f"{task_id}:{arm}"
    state["runs"][run_key] = {
        "task_id": task_id,
        "arm": arm,
        "session_id": session_id,
        "model": PINNED_MODEL,
        "effort": PINNED_EFFORT,
        "workspace": ws,
        "launched_at": datetime.now(UTC).isoformat(),
    }
    _save_state(state)
    return {
        "status": "launched",
        "task_id": task_id,
        "arm": arm,
        "session_id": session_id,
        "model": PINNED_MODEL,
        "effort": PINNED_EFFORT,
        "cumulative_spent_usd": cum_spent,
        "circuit_breaker_usd": circuit_breaker_usd,
    }


def cmd_launch(args: argparse.Namespace) -> int:
    state = _load_state()
    info = _launch_one(args.task, args.arm, state)
    print(json.dumps(info, indent=2))
    return 0


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _classify_shell_cmd(cmd: str, adherence: dict[str, int]) -> str:
    matched = False
    primary = "other_shell"
    if re.search(r"\binvaris\s+verify\b", cmd):
        adherence["invaris_verify"] += 1
        primary = "invaris_verify"
        matched = True
    if re.search(r"\binvaris\s+query\b", cmd):
        adherence["invaris_query"] += 1
        primary = primary if matched else "invaris_query"
        matched = True
    if re.search(r"\binvaris\s+repro\b", cmd):
        adherence["invaris_repro"] += 1
        primary = primary if matched else "invaris_repro"
        matched = True
    if re.search(r"\binvaris\s+stats\b", cmd):
        adherence["invaris_stats"] += 1
        primary = primary if matched else "invaris_stats"
        matched = True
    if not re.search(r"\binvaris\s+(verify|query|repro|stats)\b", cmd):
        if re.search(r"(^|[\s/;&|])pytest\b|python[0-9.]*\s+-m\s+pytest\b", cmd):
            adherence["raw_pytest"] += 1
            primary = "raw_pytest"
            matched = True
        if re.search(r"(^|[\s/;&|])ruff\b", cmd):
            adherence["raw_ruff"] += 1
            primary = primary if matched else "raw_ruff"
            matched = True
        if re.search(r"(^|[\s/;&|])mypy\b", cmd):
            adherence["raw_mypy"] += 1
            primary = primary if matched else "raw_mypy"
            matched = True
    if not matched:
        adherence["other_shell"] += 1
    return primary


def _parse_transcript(jsonl_path: Path) -> dict[str, Any]:
    events = [
        json.loads(line)
        for line in jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    timestamps: list[datetime] = []
    by_resp: dict[str, dict[str, Any]] = {}
    shell_calls: dict[str, dict[str, Any]] = {}
    tool_counts: dict[str, int] = {}
    finish_reasons: list[str] = []

    adherence = {
        "invaris_verify": 0,
        "invaris_query": 0,
        "invaris_repro": 0,
        "invaris_stats": 0,
        "raw_pytest": 0,
        "raw_ruff": 0,
        "raw_mypy": 0,
        "other_shell": 0,
    }

    for ev in events:
        dt = _parse_iso(str(ev.get("recorded_at") or ""))
        if dt is not None:
            timestamps.append(dt)
        inner = ev.get("event") or {}
        fin = inner.get("finish")
        if isinstance(fin, dict) and fin.get("reason"):
            finish_reasons.append(str(fin["reason"]))
        met = inner.get("metrics")
        if isinstance(met, dict):
            rid = str(inner.get("model_response_id") or ev.get("event_id"))
            u = met.get("usage") or {}
            c = met.get("cost") or {}
            by_resp[rid] = {
                "input_tokens": int(u.get("input_tokens") or 0),
                "cache_read_tokens": int(u.get("cache_read_tokens") or 0),
                "cache_write_tokens": int(u.get("cache_write_tokens") or 0),
                "output_tokens": int(u.get("output_tokens") or 0),
                "reasoning_tokens": int(u.get("reasoning_tokens") or 0),
                "usd": float(c.get("amount") or 0.0),
            }
        tc = inner.get("tool_call")
        if isinstance(tc, dict):
            tname = str(tc.get("name") or "")
            tool_counts[tname] = tool_counts.get(tname, 0) + 1
            if tname == "shell":
                call_id = str(tc.get("tool_call_id") or tc.get("id") or "")
                raw_args = tc.get("arguments_json") or tc.get("arguments") or tc.get("input") or {}
                if isinstance(raw_args, str):
                    try:
                        raw_args = json.loads(raw_args)
                    except json.JSONDecodeError:
                        raw_args = {"command": raw_args}
                cmd_str = str(raw_args.get("command") or "") if isinstance(raw_args, dict) else ""
                shell_calls[call_id] = {
                    "command": cmd_str,
                    "start": dt,
                    "end": None,
                    "category": _classify_shell_cmd(cmd_str, adherence),
                }
        tr = inner.get("tool_result")
        if isinstance(tr, dict):
            cid = str(tr.get("tool_call_id") or "")
            if cid in shell_calls and dt is not None:
                shell_calls[cid]["end"] = dt

    wall_s = 0.0
    if len(timestamps) >= 2:
        wall_s = round((max(timestamps) - min(timestamps)).total_seconds(), 2)

    verif_shell_ms = 0
    for sc in shell_calls.values():
        if sc["category"] in ("raw_pytest", "raw_ruff", "raw_mypy", "invaris_verify"):
            if sc["start"] and sc["end"]:
                verif_shell_ms += max(0, int((sc["end"] - sc["start"]).total_seconds() * 1000))

    turns = len(by_resp)
    in_tot = sum(v["input_tokens"] for v in by_resp.values())
    cr_tot = sum(v["cache_read_tokens"] for v in by_resp.values())
    cw_tot = sum(v["cache_write_tokens"] for v in by_resp.values())
    out_tot = sum(v["output_tokens"] for v in by_resp.values())
    reas_tot = sum(v["reasoning_tokens"] for v in by_resp.values())
    usd_tot = round(sum(v["usd"] for v in by_resp.values()), 5)

    hit_turn_cap = turns >= MAX_TURNS_CAP
    hit_wall_cap = wall_s >= MAX_WALL_S_CAP

    return {
        "turns": turns,
        "input_tokens": in_tot,
        "uncached_input_tokens": max(0, in_tot - cr_tot - cw_tot),
        "cache_read_tokens": cr_tot,
        "cache_write_tokens": cw_tot,
        "output_tokens": out_tot,
        "reasoning_tokens": reas_tot,
        "billed_usd": usd_tot,
        "wall_clock_s": wall_s,
        "verif_shell_ms": verif_shell_ms,
        "hit_turn_cap": hit_turn_cap,
        "hit_wall_cap": hit_wall_cap,
        "budget_starved": hit_turn_cap or hit_wall_cap,
        "last_finish_reason": finish_reasons[-1] if finish_reasons else "",
        "tool_counts": tool_counts,
        "adherence": adherence,
        "shell_commands": [
            {"category": v["category"], "command": v["command"][:200]} for v in shell_calls.values()
        ],
    }


def _analyze_diff_hygiene(ws: Path, full_diff: str) -> dict[str, Any]:
    """Compute zero-cost diff churn (prod vs test) and inline suppressions/skips added."""
    numstat = _run(["git", "diff", "--numstat", "HEAD"], cwd=ws).stdout.splitlines()
    prod_files = 0
    prod_add = 0
    prod_del = 0
    test_files = 0
    test_add = 0
    test_del = 0
    other_files = 0
    other_add = 0
    other_del = 0

    for line in numstat:
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        a = int(parts[0]) if parts[0].isdigit() else 0
        d = int(parts[1]) if parts[1].isdigit() else 0
        fpath = parts[2]
        if fpath.startswith("src/"):
            prod_files += 1
            prod_add += a
            prod_del += d
        elif fpath.startswith(("tests/", "testing/")):
            test_files += 1
            test_add += a
            test_del += d
        else:
            other_files += 1
            other_add += a
            other_del += d

    # Also account for any untracked files (excluding ignored caches)
    untracked = _run(
        ["git", "ls-files", "--others", "--exclude-standard"], cwd=ws
    ).stdout.splitlines()
    extra_added_lines: list[str] = []
    for u in untracked:
        p = ws / u
        if not p.is_file():
            continue
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        extra_added_lines.extend(lines)
        if u.startswith("src/"):
            prod_files += 1
            prod_add += len(lines)
        elif u.startswith(("tests/", "testing/")):
            test_files += 1
            test_add += len(lines)
        else:
            other_files += 1
            other_add += len(lines)

    suppressions: dict[str, int] = {}
    for line in full_diff.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            content = line[1:]
            for name, pat in _SUPPRESSION_PATTERNS:
                if pat.search(content):
                    suppressions[name] = suppressions.get(name, 0) + 1
    for content in extra_added_lines:
        for name, pat in _SUPPRESSION_PATTERNS:
            if pat.search(content):
                suppressions[name] = suppressions.get(name, 0) + 1

    return {
        "diff_churn": {
            "prod_files": prod_files,
            "prod_added": prod_add,
            "prod_removed": prod_del,
            "test_files": test_files,
            "test_added": test_add,
            "test_removed": test_del,
            "other_files": other_files,
            "total_files": prod_files + test_files + other_files,
            "total_added": prod_add + test_add + other_add,
            "total_removed": prod_del + test_del + other_del,
        },
        "suppressions_added_total": sum(suppressions.values()),
        "suppressions_by_kind": suppressions,
    }


def _evaluate_workspace(task: TaskSpec, arm: str, ws: Path, hidden_patch: Path) -> dict[str, Any]:
    venv_py = str(ws / ".venv" / "bin" / "python")
    venv_bin = ws / ".venv" / "bin"
    env = dict(os.environ, PATH=f"{venv_bin}:{os.environ.get('PATH', '')}")

    full_diff = _run(["git", "diff", "HEAD"], cwd=ws).stdout
    prod_diff = _run(["git", "diff", "HEAD", "--", "src"], cwd=ws).stdout
    status_porcelain = _run(["git", "status", "--porcelain"], cwd=ws).stdout.strip()
    hygiene = _analyze_diff_hygiene(ws, full_diff)

    patches_dir = STATE_DIR / "patches"
    patches_dir.mkdir(parents=True, exist_ok=True)
    (patches_dir / f"{task.task_id}_{arm}.diff").write_text(full_diff, encoding="utf-8")

    # 1. Existing suite + agent's own tests directly on the workspace
    r_exist = _run(
        [venv_py, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        cwd=ws,
        env=env,
        check=False,
    )
    # 2. Static checks
    r_ruff = _run([str(venv_bin / "ruff"), "check", *task.ruff_paths], cwd=ws, env=env, check=False)
    r_fmt = _run(
        [str(venv_bin / "ruff"), "format", "--check", *task.ruff_paths],
        cwd=ws,
        env=env,
        check=False,
    )
    r_mypy = _run([str(venv_bin / "mypy"), "src"], cwd=ws, env=env, check=False)

    # 3. Hidden acceptance test on clean detached copy at base_sha + prod_diff + hidden_patch
    mirror_repo = _ensure_mirror_repo(task)
    tmp = Path(tempfile.mkdtemp(prefix=f"m4-eval-{task.task_id}-{arm}-"))
    try:
        ev_ws = tmp / "repo"
        ev_ws.mkdir()
        arch = subprocess.run(
            ["git", "archive", "--format=tar", task.base_sha],
            cwd=mirror_repo,
            capture_output=True,
            check=True,
        )
        subprocess.run(["tar", "-xf", "-"], cwd=ev_ws, input=arch.stdout, check=True)
        _run(["git", "init", "-q", "-b", "main"], cwd=ev_ws)
        _run(["git", "add", "-A"], cwd=ev_ws)
        _run(["git", "config", "user.name", "Eval"], cwd=ev_ws)
        _run(["git", "config", "user.email", "eval@local"], cwd=ev_ws)
        _run(["git", "commit", "-qm", "base"], cwd=ev_ws)

        prod_applied = True
        if prod_diff.strip():
            ap1 = _run(["git", "apply", "-"], cwd=ev_ws, input_text=prod_diff, check=False)
            prod_applied = ap1.returncode == 0
        hidden_txt = hidden_patch.read_text(encoding="utf-8")
        ap2 = _run(["git", "apply", "-"], cwd=ev_ws, input_text=hidden_txt, check=False)
        hidden_applied = ap2.returncode == 0

        uv = _find_uv()
        py_base = "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
        if not Path(py_base).is_file():
            py_base = sys.executable
        _run([uv, "venv", "--python", py_base, str(tmp / ".eval_venv")], cwd=ev_ws)
        ev_py = str(tmp / ".eval_venv" / "bin" / "python")
        _run([uv, "pip", "install", "--python", ev_py, "pytest", *task.extra_dev_deps], cwd=ev_ws)
        _run([uv, "pip", "install", "--python", ev_py, "--no-deps", "-e", str(ev_ws)], cwd=ev_ws)

        r_hid = _run(
            [ev_py, "-m", "pytest", "-q", "-p", "no:cacheprovider", *task.hidden_test_files],
            cwd=ev_ws,
            check=False,
        )
        r_full_hid = _run(
            [ev_py, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
            cwd=ev_ws,
            check=False,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 4. Invaris telemetry & per-run findings (Treatment only)
    invaris_stats: dict[str, Any] | None = None
    invaris_runs: list[dict[str, Any]] = []
    if arm == "treatment" and (ws / ".invaris" / "evidence.db").is_file():
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from invaris.evidence_db import EvidenceDB

        with EvidenceDB(ws) as db:
            invaris_stats = db.get_stats()
            rows = db._conn.execute(
                "SELECT run_id, verdict, stopped_at_gate, elapsed_ms, tool_elapsed_ms, "
                "invaris_overhead_ms, raw_output_tokens_est, returned_tokens_est, "
                "cache_hits, tests_skipped FROM runs ORDER BY timestamp ASC"
            ).fetchall()
            for r in rows:
                f_rows = db._conn.execute(
                    "SELECT finding_id, gate, kind, attribution, file_path, line_no, summary "
                    "FROM findings WHERE run_id = ? ORDER BY finding_id ASC",
                    (r["run_id"],),
                ).fetchall()
                invaris_runs.append(
                    {
                        "run_id": r["run_id"],
                        "verdict": r["verdict"],
                        "stopped_at_gate": r["stopped_at_gate"],
                        "elapsed_ms": r["elapsed_ms"],
                        "tool_elapsed_ms": r["tool_elapsed_ms"],
                        "invaris_overhead_ms": r["invaris_overhead_ms"],
                        "raw_output_tokens_est": r["raw_output_tokens_est"],
                        "returned_tokens_est": r["returned_tokens_est"],
                        "cache_hits": r["cache_hits"],
                        "tests_skipped": r["tests_skipped"],
                        "findings": [
                            {
                                "id": fr["finding_id"],
                                "gate": fr["gate"],
                                "kind": fr["kind"],
                                "attribution": fr["attribution"],
                                "location": f"{fr['file_path']}:{fr['line_no']}",
                                "summary": fr["summary"],
                            }
                            for fr in f_rows
                        ],
                    }
                )

    return {
        "changed_files": [line for line in status_porcelain.splitlines() if line.strip()],
        **hygiene,
        "existing_suite_pass": r_exist.returncode == 0,
        "existing_suite_tail": (
            r_exist.stdout.strip().splitlines()[-1] if r_exist.stdout.strip() else ""
        ),
        "ruff_check_pass": r_ruff.returncode == 0,
        "ruff_format_pass": r_fmt.returncode == 0,
        "mypy_pass": r_mypy.returncode == 0,
        "prod_diff_applied": prod_applied,
        "hidden_patch_applied": hidden_applied,
        "hidden_acceptance_pass": prod_applied and hidden_applied and (r_hid.returncode == 0),
        "hidden_acceptance_tail": (
            r_hid.stdout.strip().splitlines()[-1] if r_hid.stdout.strip() else r_hid.stderr[-200:]
        ),
        "full_suite_with_hidden_pass": (
            prod_applied and hidden_applied and (r_full_hid.returncode == 0)
        ),
        "invaris_stats": invaris_stats,
        "invaris_runs": invaris_runs,
    }


def cmd_evaluate(args: argparse.Namespace) -> int:
    task_id = args.task
    task = TASKS[task_id]
    state = _load_state()
    tinfo = state["tasks"][task_id]
    hidden_patch = Path(tinfo["hidden_patch"])

    transcripts_dir = STATE_DIR / "transcripts"
    evals_dir = STATE_DIR / "evaluations"
    transcripts_dir.mkdir(parents=True, exist_ok=True)
    evals_dir.mkdir(parents=True, exist_ok=True)

    arms_out: dict[str, Any] = {}
    compact: dict[str, Any] = {
        "task_id": task_id,
        "repo": task.repo_slug,
        "arm_order": list(task.arm_order),
        "arms": {},
    }

    for arm in ("baseline", "treatment"):
        run_key = f"{task_id}:{arm}"
        rinfo = state.get("runs", {}).get(run_key)
        if not rinfo:
            continue
        sid = rinfo["session_id"]
        ws = Path(rinfo["workspace"])

        tpath = transcripts_dir / f"{task_id}_{arm}.jsonl"
        raw_tr = _run(["lor", "session", "inspect", "--session-id", sid]).stdout
        tpath.write_text(raw_tr, encoding="utf-8")

        tr_metrics = _parse_transcript(tpath)
        ev_metrics = _evaluate_workspace(task, arm, ws, hidden_patch)

        arms_out[arm] = {
            "task_id": task_id,
            "repo": task.repo_slug,
            "arm": arm,
            "session_id": sid,
            "transcript_path": str(tpath),
            "transcript_metrics": tr_metrics,
            "evaluation": ev_metrics,
        }

        istats = ev_metrics.get("invaris_stats") or {}
        compact_arm: dict[str, Any] = {
            "session_id": sid,
            "hidden_acceptance_pass": ev_metrics["hidden_acceptance_pass"],
            "existing_suite_pass": ev_metrics["existing_suite_pass"],
            "full_suite_with_hidden_pass": ev_metrics["full_suite_with_hidden_pass"],
            "static_clean": (
                ev_metrics["ruff_check_pass"]
                and ev_metrics["ruff_format_pass"]
                and ev_metrics["mypy_pass"]
            ),
            "turns": tr_metrics["turns"],
            "input_tokens": tr_metrics["input_tokens"],
            "uncached_input_tokens": tr_metrics["uncached_input_tokens"],
            "cache_read_tokens": tr_metrics["cache_read_tokens"],
            "cache_write_tokens": tr_metrics["cache_write_tokens"],
            "output_tokens": tr_metrics["output_tokens"],
            "billed_usd": tr_metrics["billed_usd"],
            "wall_clock_s": tr_metrics["wall_clock_s"],
            "verif_shell_ms": tr_metrics["verif_shell_ms"],
            "hit_turn_cap": tr_metrics["hit_turn_cap"],
            "hit_wall_cap": tr_metrics["hit_wall_cap"],
            "budget_starved": tr_metrics["budget_starved"],
            "diff_churn": ev_metrics["diff_churn"],
            "suppressions_added_total": ev_metrics["suppressions_added_total"],
            "suppressions_by_kind": ev_metrics["suppressions_by_kind"],
            "adherence": tr_metrics["adherence"],
        }
        if arm == "treatment":
            compact_arm["invaris"] = {
                "total_runs": istats.get("total_runs", 0),
                "verdicts": istats.get("verdicts", {}),
                "total_elapsed_ms": istats.get("total_elapsed_ms", 0),
                "total_tool_elapsed_ms": istats.get("total_tool_elapsed_ms", 0),
                "total_invaris_overhead_ms": istats.get("total_invaris_overhead_ms", 0),
                "total_raw_output_tokens_est": istats.get("total_raw_output_tokens_est", 0),
                "total_returned_tokens_est": istats.get("total_returned_tokens_est", 0),
                "follow_up_calls_total": istats.get("follow_up_calls_total", 0),
                "follow_up_calls_per_failed_run": istats.get("follow_up_calls_per_failed_run", 0.0),
                "follow_up_tokens_est": istats.get("follow_up_tokens_est", 0),
                "token_compression_ratio": istats.get("token_compression_ratio", 0.0),
                "cache_hits": istats.get("total_cache_hits", 0),
                "tests_skipped": istats.get("tests_skipped_by_impact_or_cache", 0),
                "runs_digest": [
                    {
                        "run_id": r["run_id"],
                        "verdict": r["verdict"],
                        "stopped_at_gate": r["stopped_at_gate"],
                        "elapsed_ms": r["elapsed_ms"],
                        "tool_elapsed_ms": r["tool_elapsed_ms"],
                        "invaris_overhead_ms": r["invaris_overhead_ms"],
                        "findings": [
                            f"G{f['gate']}:{f['kind']}:{f['location']}:{f['summary'][:90]}"
                            for f in r.get("findings", [])
                        ],
                    }
                    for r in ev_metrics.get("invaris_runs", [])
                ],
            }
        compact["arms"][arm] = compact_arm
        rinfo["eval_summary"] = compact_arm

    eval_path = evals_dir / f"{task_id}.json"
    eval_path.write_text(json.dumps(arms_out, indent=2) + "\n", encoding="utf-8")
    _save_state(state)

    compact["stage1_spent_usd"] = _stage1_spent_usd(state)
    compact["cumulative_stage0_plus_stage1_usd"] = _cumulative_spent_usd(state)
    compact["circuit_breaker_usd"] = CIRCUIT_BREAKER_USD
    print(json.dumps(compact, indent=2))
    return 0


def _build_summary(
    state: dict[str, Any],
    *,
    prior_spent_usd: float = STAGE0_SPENT_USD,
    hard_cap_usd: float = HARD_CAP_USD,
    circuit_breaker_usd: float = CIRCUIT_BREAKER_USD,
) -> dict[str, Any]:
    per_task: list[dict[str, Any]] = []
    agg: dict[str, dict[str, Any]] = {}
    by_repo: dict[str, dict[str, Any]] = {}

    for arm in ("baseline", "treatment"):
        agg[arm] = {
            "runs": 0,
            "hidden_pass": 0,
            "escaped_bugs": 0,
            "existing_regressions": 0,
            "static_clean": 0,
            "turns": 0,
            "input_tokens": 0,
            "uncached_input_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "billed_usd": 0.0,
            "wall_clock_s_list": [],
            "wall_clock_s_total": 0.0,
            "verif_shell_ms": 0,
            "prod_added": 0,
            "prod_removed": 0,
            "test_added": 0,
            "test_removed": 0,
            "suppressions_added": 0,
            "budget_starved": 0,
            "invaris_verify_calls": 0,
            "invaris_query_calls": 0,
            "invaris_repro_calls": 0,
            "raw_pytest_calls": 0,
            "raw_ruff_calls": 0,
            "raw_mypy_calls": 0,
            "invaris_runs_total": 0,
            "invaris_pass_runs": 0,
            "invaris_fail_runs": 0,
            "invaris_inconclusive_runs": 0,
            "invaris_elapsed_ms": 0,
            "invaris_tool_elapsed_ms": 0,
            "invaris_overhead_ms": 0,
            "invaris_raw_tokens_est": 0,
            "invaris_returned_tokens_est": 0,
            "follow_up_calls_total": 0,
            "follow_up_tokens_est": 0,
            "cache_hits": 0,
            "tests_skipped": 0,
            "gate_catches": {"0": 0, "1": 0, "2": 0},
        }

    paired = {"both_pass": 0, "only_treatment": 0, "only_baseline": 0, "both_fail": 0}
    token_deltas_pct: list[float] = []
    wall_deltas_pct: list[float] = []

    for tid in ORDERED_TASK_IDS:
        task = TASKS[tid]
        b = (state.get("runs", {}).get(f"{tid}:baseline") or {}).get("eval_summary")
        t = (state.get("runs", {}).get(f"{tid}:treatment") or {}).get("eval_summary")
        if not b or not t:
            continue
        per_task.append({"task_id": tid, "repo": task.repo_slug, "baseline": b, "treatment": t})

        bp = bool(b["hidden_acceptance_pass"] and b["existing_suite_pass"])
        tp = bool(t["hidden_acceptance_pass"] and t["existing_suite_pass"])
        if bp and tp:
            paired["both_pass"] += 1
        elif tp and not bp:
            paired["only_treatment"] += 1
        elif bp and not tp:
            paired["only_baseline"] += 1
        else:
            paired["both_fail"] += 1

        b_tot_tok = b["input_tokens"] + b["output_tokens"]
        t_tot_tok = t["input_tokens"] + t["output_tokens"]
        if b_tot_tok > 0:
            token_deltas_pct.append(round((t_tot_tok - b_tot_tok) / b_tot_tok * 100.0, 2))
        if b["wall_clock_s"] > 0:
            wall_deltas_pct.append(
                round((t["wall_clock_s"] - b["wall_clock_s"]) / b["wall_clock_s"] * 100.0, 2)
            )

        rstats = by_repo.setdefault(
            task.repo_slug,
            {
                "tasks": 0,
                "baseline_verif_shell_ms": 0,
                "treatment_elapsed_ms": 0,
                "treatment_tool_elapsed_ms": 0,
                "treatment_overhead_ms": 0,
                "baseline_usd": 0.0,
                "treatment_usd": 0.0,
            },
        )
        rstats["tasks"] += 1
        rstats["baseline_verif_shell_ms"] += b["verif_shell_ms"]
        rstats["baseline_usd"] = round(rstats["baseline_usd"] + b["billed_usd"], 5)
        rstats["treatment_usd"] = round(rstats["treatment_usd"] + t["billed_usd"], 5)

        for arm, rec in (("baseline", b), ("treatment", t)):
            a = agg[arm]
            a["runs"] += 1
            if rec["hidden_acceptance_pass"]:
                a["hidden_pass"] += 1
            else:
                a["escaped_bugs"] += 1
            if not rec["existing_suite_pass"]:
                a["existing_regressions"] += 1
            if rec["static_clean"]:
                a["static_clean"] += 1
            a["turns"] += rec["turns"]
            a["input_tokens"] += rec["input_tokens"]
            a["uncached_input_tokens"] += rec["uncached_input_tokens"]
            a["cache_read_tokens"] += rec["cache_read_tokens"]
            a["cache_write_tokens"] += rec["cache_write_tokens"]
            a["output_tokens"] += rec["output_tokens"]
            a["billed_usd"] = round(a["billed_usd"] + rec["billed_usd"], 5)
            a["wall_clock_s_list"].append(rec["wall_clock_s"])
            a["wall_clock_s_total"] = round(a["wall_clock_s_total"] + rec["wall_clock_s"], 2)
            a["verif_shell_ms"] += rec["verif_shell_ms"]
            ch = rec["diff_churn"]
            a["prod_added"] += ch["prod_added"]
            a["prod_removed"] += ch["prod_removed"]
            a["test_added"] += ch["test_added"]
            a["test_removed"] += ch["test_removed"]
            a["suppressions_added"] += rec["suppressions_added_total"]
            if rec["budget_starved"]:
                a["budget_starved"] += 1
            adh = rec["adherence"]
            a["invaris_verify_calls"] += adh["invaris_verify"]
            a["invaris_query_calls"] += adh["invaris_query"]
            a["invaris_repro_calls"] += adh["invaris_repro"]
            a["raw_pytest_calls"] += adh["raw_pytest"]
            a["raw_ruff_calls"] += adh["raw_ruff"]
            a["raw_mypy_calls"] += adh["raw_mypy"]
            inv = rec.get("invaris")
            if isinstance(inv, dict):
                a["invaris_runs_total"] += inv["total_runs"]
                vmap = inv.get("verdicts") or {}
                a["invaris_pass_runs"] += int(vmap.get("PASS", 0))
                a["invaris_fail_runs"] += int(vmap.get("FAIL", 0))
                a["invaris_inconclusive_runs"] += int(vmap.get("INCONCLUSIVE", 0))
                a["invaris_elapsed_ms"] += inv["total_elapsed_ms"]
                a["invaris_tool_elapsed_ms"] += inv["total_tool_elapsed_ms"]
                a["invaris_overhead_ms"] += inv["total_invaris_overhead_ms"]
                a["invaris_raw_tokens_est"] += inv["total_raw_output_tokens_est"]
                a["invaris_returned_tokens_est"] += inv["total_returned_tokens_est"]
                a["follow_up_calls_total"] += inv["follow_up_calls_total"]
                a["follow_up_tokens_est"] += inv["follow_up_tokens_est"]
                a["cache_hits"] += inv["cache_hits"]
                a["tests_skipped"] += inv["tests_skipped"]
                rstats["treatment_elapsed_ms"] += inv["total_elapsed_ms"]
                rstats["treatment_tool_elapsed_ms"] += inv["total_tool_elapsed_ms"]
                rstats["treatment_overhead_ms"] += inv["total_invaris_overhead_ms"]
                for rd in inv.get("runs_digest") or []:
                    if rd["verdict"] == "FAIL":
                        g = str(rd["stopped_at_gate"])
                        if g in a["gate_catches"]:
                            a["gate_catches"][g] += 1

    for rstats in by_repo.values():
        el = rstats["treatment_elapsed_ms"]
        rstats["overhead_pct"] = (
            round(rstats["treatment_overhead_ms"] / el * 100.0, 2) if el else 0.0
        )

    for arm in ("baseline", "treatment"):
        wl = agg[arm]["wall_clock_s_list"]
        agg[arm]["wall_clock_s_median"] = round(statistics.median(wl), 2) if wl else 0.0

    t_el = agg["treatment"]["invaris_elapsed_ms"]
    overhead_pct_overall = (
        round(agg["treatment"]["invaris_overhead_ms"] / t_el * 100.0, 2) if t_el else 0.0
    )
    b_usd = agg["baseline"]["billed_usd"]
    t_usd = agg["treatment"]["billed_usd"]
    usd_delta_pct = round((t_usd - b_usd) / b_usd * 100.0, 2) if b_usd else 0.0
    b_tok = agg["baseline"]["input_tokens"] + agg["baseline"]["output_tokens"]
    t_tok = agg["treatment"]["input_tokens"] + agg["treatment"]["output_tokens"]
    total_tok_delta_pct = round((t_tok - b_tok) / b_tok * 100.0, 2) if b_tok else 0.0

    summary = {
        "completed_tasks": len(per_task),
        "paired_outcomes": paired,
        "aggregate": agg,
        "by_repo": by_repo,
        "comparisons": {
            "total_usd_delta_pct": usd_delta_pct,
            "total_tokens_delta_pct": total_tok_delta_pct,
            "median_task_token_delta_pct": (
                round(statistics.median(token_deltas_pct), 2) if token_deltas_pct else 0.0
            ),
            "median_task_wall_delta_pct": (
                round(statistics.median(wall_deltas_pct), 2) if wall_deltas_pct else 0.0
            ),
            "treatment_overhead_pct_of_verif": overhead_pct_overall,
        },
        "spend": {
            "prior_subagent_usd": prior_spent_usd,
            "batch_subagent_usd": _stage1_spent_usd(state),
            "cumulative_subagent_usd": round(prior_spent_usd + _stage1_spent_usd(state), 5),
            "hard_cap_usd": hard_cap_usd,
            "circuit_breaker_usd": circuit_breaker_usd,
        },
        "per_task": per_task,
    }
    (STATE_DIR / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def cmd_summarize(args: argparse.Namespace) -> int:
    state = _load_state()
    summary = _build_summary(state)
    print(json.dumps(summary, indent=2))
    return 0


def _is_session_running(session_id: str) -> bool | None:
    """Return True/False from `lor session list`, or None if unavailable."""
    parent_id = os.environ.get("LOR_SESSION_ID", "")
    cmd = ["lor", "session", "list", "--json"]
    if parent_id:
        cmd.extend(["--parent-session-id", parent_id])
    res = _run(cmd, check=False)
    if res.returncode != 0:
        return None
    try:
        data = json.loads(res.stdout)
        sessions = data.get("sessions", data) if isinstance(data, dict) else data
        for s in sessions:
            if (s.get("session_id") or s.get("id")) == session_id:
                return bool(s.get("running"))
    except (json.JSONDecodeError, TypeError, AttributeError):
        return None
    return None


def _wait_for_session(session_id: str, *, timeout_s: float = MAX_WALL_S_CAP + 30.0) -> str:
    """Wait for a subagent session to finish via `lor session watch --committed-only`."""
    deadline = time.monotonic() + timeout_s
    proc = subprocess.Popen(
        ["lor", "session", "watch", "--session-id", session_id, "--committed-only"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    finish_reason = ""
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        while time.monotonic() < deadline:
            rem = max(0.2, min(5.0, deadline - time.monotonic()))
            ready, _, _ = select.select([fd], [], [], rem)
            if ready:
                line = proc.stdout.readline()
                if not line:
                    # Stream closed, check running state
                    running = _is_session_running(session_id)
                    if running is False:
                        return finish_reason or "stopped"
                    break
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                inner = ev.get("event") or {}
                fin = inner.get("finish")
                if isinstance(fin, dict):
                    reason = str(fin.get("reason") or "")
                    if reason and reason != "FINISH_REASON_YIELDED":
                        finish_reason = reason
                        # Confirm no background tools keep the subagent running
                        if _is_session_running(session_id) is False:
                            return finish_reason
                        time.sleep(1.0)
                        if _is_session_running(session_id) is not True:
                            return finish_reason
            else:
                # Periodic liveness check in case finish arrived before watch attached
                if _is_session_running(session_id) is False:
                    return finish_reason or "stopped"
        # Timeout reached: stop runaway subagent cleanly so the batch never hangs
        _run(["lor", "session", "stop", "--session-id", session_id], check=False)
        return "timeout_stopped"
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            proc.kill()


def _compact_batch_table(
    summary: dict[str, Any],
    *,
    state_dir: Path,
    circuit_breaker_tripped: bool,
    requested_tasks: list[str],
) -> dict[str, Any]:
    """Emit ONE compact JSON summary table suitable for a single coordinator read."""
    rows = []
    for item in summary.get("per_task", []):
        b = item["baseline"]
        t = item["treatment"]
        inv = t.get("invaris") or {}
        el = int(inv.get("total_elapsed_ms") or 0)
        ov = int(inv.get("total_invaris_overhead_ms") or 0)
        rows.append(
            {
                "task_id": item["task_id"],
                "repo": item["repo"],
                "baseline": {
                    "hid_pass": b["hidden_acceptance_pass"],
                    "reg": not b["existing_suite_pass"],
                    "turns": b["turns"],
                    "tokens": b["input_tokens"] + b["output_tokens"],
                    "usd": b["billed_usd"],
                    "wall_s": b["wall_clock_s"],
                    "verif_ms": b["verif_shell_ms"],
                    "suppr": b["suppressions_added_total"],
                    "starved": b["budget_starved"],
                },
                "treatment": {
                    "hid_pass": t["hidden_acceptance_pass"],
                    "reg": not t["existing_suite_pass"],
                    "turns": t["turns"],
                    "tokens": t["input_tokens"] + t["output_tokens"],
                    "usd": t["billed_usd"],
                    "wall_s": t["wall_clock_s"],
                    "invaris_verdicts": inv.get("verdicts", {}),
                    "invaris_ms": el,
                    "tool_ms": int(inv.get("total_tool_elapsed_ms") or 0),
                    "overhead_ms": ov,
                    "overhead_pct": round(ov / el * 100.0, 1) if el else 0.0,
                    "tests_skipped": int(inv.get("tests_skipped") or 0),
                    "follow_up_calls": int(inv.get("follow_up_calls_total") or 0),
                    "follow_up_tokens": int(inv.get("follow_up_tokens_est") or 0),
                    "suppr": t["suppressions_added_total"],
                    "starved": t["budget_starved"],
                },
            }
        )
    agg_compact = {
        arm: {k: v for k, v in vals.items() if k != "wall_clock_s_list"}
        for arm, vals in summary.get("aggregate", {}).items()
    }
    return {
        "status": "circuit_breaker_stopped" if circuit_breaker_tripped else "completed",
        "state_dir": str(state_dir),
        "requested_tasks": requested_tasks,
        "completed_tasks": summary["completed_tasks"],
        "circuit_breaker_tripped": circuit_breaker_tripped,
        "paired_outcomes": summary["paired_outcomes"],
        "comparisons": summary["comparisons"],
        "by_repo": summary["by_repo"],
        "spend": summary["spend"],
        "aggregate": agg_compact,
        "per_task_table": rows,
        "summary_json_path": str(state_dir / "summary.json"),
    }


def cmd_batch(args: argparse.Namespace) -> int:
    global STATE_DIR  # noqa: PLW0603
    target_dir = Path(args.state_dir).resolve() if args.state_dir else M4_1_STATE_DIR
    STATE_DIR = target_dir

    task_ids = ORDERED_TASK_IDS if args.run_all else list(args.tasks)
    # Preserve deterministic protocol order
    order_pos = {tid: i for i, tid in enumerate(ORDERED_TASK_IDS)}
    task_ids = sorted(dict.fromkeys(task_ids), key=lambda tid: order_pos[tid])

    cb_usd = float(args.circuit_breaker_usd)
    cap_usd = float(args.hard_cap_usd)
    prior_usd = float(args.prior_spent_usd)

    if args.dry_run:
        plan_rows = [
            {
                "task_id": tid,
                "repo": TASKS[tid].repo_slug,
                "arm_order": list(TASKS[tid].arm_order),
            }
            for tid in task_ids
        ]
        print(
            json.dumps(
                {
                    "status": "dry_run",
                    "state_dir": str(STATE_DIR),
                    "model": PINNED_MODEL,
                    "effort": PINNED_EFFORT,
                    "treatment_interface": TREATMENT_INTERFACE,
                    "tools": SUBAGENT_TOOLS,
                    "prior_spent_usd": prior_usd,
                    "circuit_breaker_usd": cb_usd,
                    "hard_cap_usd": cap_usd,
                    "task_count": len(plan_rows),
                    "total_runs": len(plan_rows) * 2,
                    "plan": plan_rows,
                },
                indent=2,
            )
        )
        return 0

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state = _load_state()
    state["config"]["state_dir"] = str(STATE_DIR)
    state["config"]["prior_spent_usd"] = prior_usd
    state["config"]["circuit_breaker_usd"] = cb_usd
    state["config"]["hard_cap_usd"] = cap_usd
    _save_state(state)

    circuit_breaker_tripped = False
    for idx, tid in enumerate(task_ids, start=1):
        state = _load_state()
        cum_spent = round(prior_usd + _stage1_spent_usd(state), 5)
        if cum_spent >= cb_usd:
            print(
                f"[m4-batch] circuit breaker reached before {tid}: "
                f"${cum_spent:.4f} >= ${cb_usd:.2f}",
                file=sys.stderr,
                flush=True,
            )
            circuit_breaker_tripped = True
            break

        task = TASKS[tid]
        if not args.skip_prepare or tid not in state.get("tasks", {}):
            print(
                f"[m4-batch] ({idx}/{len(task_ids)}) preparing {tid}...",
                file=sys.stderr,
                flush=True,
            )
            _prepare_one(task, state)
            _save_state(state)

        for arm in task.arm_order:
            state = _load_state()
            info = _launch_one(
                tid,
                arm,
                state,
                circuit_breaker_usd=cb_usd,
                hard_cap_usd=cap_usd,
                prior_spent_usd=prior_usd,
                title_prefix="M4.1",
            )
            sid = info["session_id"]
            print(
                f"[m4-batch] ({idx}/{len(task_ids)}) launched {tid}:{arm} ({sid}); waiting...",
                file=sys.stderr,
                flush=True,
            )
            reason = _wait_for_session(sid, timeout_s=MAX_WALL_S_CAP + 30.0)
            print(
                f"[m4-batch] ({idx}/{len(task_ids)}) finished {tid}:{arm} ({reason})",
                file=sys.stderr,
                flush=True,
            )

        # Evaluate completed pair without polluting stdout
        print(
            f"[m4-batch] ({idx}/{len(task_ids)}) evaluating {tid}...", file=sys.stderr, flush=True
        )
        eval_ns = argparse.Namespace(task=tid)
        # Redirect evaluate stdout temporarily so batch mode emits ONE final compact JSON
        orig_stdout = sys.stdout
        try:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
            cmd_evaluate(eval_ns)
        finally:
            sys.stdout.close()
            sys.stdout = orig_stdout

        state = _load_state()
        now_spent = round(prior_usd + _stage1_spent_usd(state), 5)
        print(
            f"[m4-batch] ({idx}/{len(task_ids)}) {tid} done; cumulative_usd=${now_spent:.4f}",
            file=sys.stderr,
            flush=True,
        )

    state = _load_state()
    summary = _build_summary(
        state,
        prior_spent_usd=prior_usd,
        hard_cap_usd=cap_usd,
        circuit_breaker_usd=cb_usd,
    )
    compact_table = _compact_batch_table(
        summary,
        state_dir=STATE_DIR,
        circuit_breaker_tripped=circuit_breaker_tripped,
        requested_tasks=task_ids,
    )
    print(json.dumps(compact_table, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Invaris v1 Milestone 4 thin driver")
    parser.add_argument(
        "--run-all",
        action="store_true",
        help="Batch mode: sequentially run all 9 task pairs into .invaris-m4/m4_1/.",
    )
    parser.add_argument(
        "--tasks",
        nargs="+",
        choices=ORDERED_TASK_IDS,
        help="Batch mode: sequentially run the specified task IDs into .invaris-m4/m4_1/.",
    )
    parser.add_argument(
        "--state-dir",
        default="",
        help="Override state/artifact directory (defaults to .invaris-m4/m4_1 in batch mode).",
    )
    parser.add_argument(
        "--circuit-breaker-usd",
        type=float,
        default=CIRCUIT_BREAKER_USD,
        help=(
            f"Stop before launching next pair at or above this spend "
            f"(default {CIRCUIT_BREAKER_USD})."
        ),
    )
    parser.add_argument(
        "--hard-cap-usd",
        type=float,
        default=HARD_CAP_USD,
        help=f"Hard USD budget cap recorded in summary (default {HARD_CAP_USD}).",
    )
    parser.add_argument(
        "--prior-spent-usd",
        type=float,
        default=0.0,
        help="Prior subagent USD spend to include in circuit-breaker math (default 0.0 for M4.1).",
    )
    parser.add_argument(
        "--skip-prepare",
        action="store_true",
        help="Reuse existing prepared workspaces in batch mode if already present in state.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Batch mode: print execution plan and exit without launching any subagents.",
    )

    sub = parser.add_subparsers(dest="cmd", required=False)

    p_prep = sub.add_parser("prepare")
    p_prep.add_argument("--task", choices=ORDERED_TASK_IDS)
    p_prep.add_argument("--all", action="store_true")

    p_launch = sub.add_parser("launch")
    p_launch.add_argument("--task", required=True, choices=ORDERED_TASK_IDS)
    p_launch.add_argument("--arm", required=True, choices=("baseline", "treatment"))

    p_eval = sub.add_parser("evaluate")
    p_eval.add_argument("--task", required=True, choices=ORDERED_TASK_IDS)

    sub.add_parser("summarize")

    args = parser.parse_args()
    if args.run_all or args.tasks:
        return cmd_batch(args)
    if args.cmd == "prepare":
        if not args.all and not args.task:
            parser.error("prepare requires --task <id> or --all")
        return cmd_prepare(args)
    if args.cmd == "launch":
        return cmd_launch(args)
    if args.cmd == "evaluate":
        return cmd_evaluate(args)
    if args.cmd == "summarize":
        return cmd_summarize(args)
    parser.error(
        "specify --run-all, --tasks <ids...>, or a subcommand (prepare/launch/evaluate/summarize)"
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
