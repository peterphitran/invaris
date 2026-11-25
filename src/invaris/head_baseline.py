"""Isolated git-worktree HEAD baseline attribution for Gate 1 failing tests.

Triggered ONLY when Gate 1 has failing tests (zero worktree overhead on a clean pass).
Always removes the temporary worktree and prunes git worktree metadata in a `finally` block.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from invaris.adapters.base import run_command
from invaris.dedup import TestFailure
from invaris.pytest_targets import assert_safe_pytest_argv, build_pytest_target_plan

PLUGIN_DIR = Path(__file__).resolve().parent / "_plugins"


@dataclass
class BaselineAttributionResult:
    attributions: dict[str, str]  # nodeid -> "pre_existing" | "patch_introduced" | "unknown"
    elapsed_ms: int
    tool_elapsed_ms: int = 0
    worktree_error: str = ""
    raw_output: str = ""


def _git_cmd(
    repo_root: Path, *args: str, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
    )


def _worktree_env(
    wt_dir: Path,
    report_path: Path,
    base_env: Mapping[str, str] | None,
    *,
    nodeids_file: Path | None = None,
) -> dict[str, str]:
    env = dict(base_env) if base_env is not None else dict(os.environ)
    # Prepend worktree source paths ahead of site-packages editable .pth so HEAD code is imported!
    py_paths: list[str] = []
    if (wt_dir / "src").is_dir():
        py_paths.append(str(wt_dir / "src"))
    py_paths.append(str(wt_dir))
    py_paths.append(str(PLUGIN_DIR))
    existing = env.get("PYTHONPATH", "")
    if existing:
        py_paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(py_paths)
    env["INVARIS_PYTEST_REPORT"] = str(report_path)
    env["INVARIS_COVERAGE_CONTEXT"] = "0"
    env["INVARIS_REPO_ROOT"] = str(wt_dir)
    if nodeids_file is not None:
        env["INVARIS_NODEIDS_FILE"] = str(nodeids_file)
    else:
        env.pop("INVARIS_NODEIDS_FILE", None)
    return env


def attribute_failures(
    repo_root: Path,
    base_sha: str,
    failures: Sequence[TestFailure],
    python_exe: str,
    timeout_s: float,
    *,
    env: Mapping[str, str] | None = None,
) -> BaselineAttributionResult:
    """Re-run ONLY failing test nodes on clean `base_sha` in an isolated detached git worktree."""
    t0 = time.monotonic()
    unique_nodes = sorted({f.nodeid for f in failures if f.nodeid})
    if not unique_nodes:
        return BaselineAttributionResult(attributions={}, elapsed_ms=0)

    if not base_sha:
        return BaselineAttributionResult(
            attributions={n: "unknown" for n in unique_nodes},
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            worktree_error="no base_sha available for HEAD baseline attribution",
        )

    tmp_parent = Path(tempfile.mkdtemp(prefix="invaris-head-"))
    wt_dir = tmp_parent / "wt"
    report_path = tmp_parent / "head-report.json"
    collect_report = tmp_parent / "head-collect.json"
    attributions: dict[str, str] = {}
    worktree_created = False
    raw_logs: list[str] = []
    tool_ms = 0

    try:
        add_res = _git_cmd(repo_root, "worktree", "add", "--detach", str(wt_dir), base_sha)
        if add_res.returncode != 0:
            err = f"git worktree add failed: {add_res.stderr.strip()}"
            return BaselineAttributionResult(
                attributions={n: "unknown" for n in unique_nodes},
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                worktree_error=err,
                raw_output=err,
            )
        worktree_created = True

        # Separate nodes whose file doesn't exist on HEAD (brand-new test -> patch_introduced).
        candidate_files: set[str] = set()
        present_nodes: list[str] = []
        for nid in unique_nodes:
            fpath = nid.split("::", 1)[0]
            if not fpath or not (wt_dir / fpath).exists():
                attributions[nid] = "patch_introduced"
            else:
                present_nodes.append(nid)
                candidate_files.add(fpath)

        if not present_nodes:
            return BaselineAttributionResult(
                attributions=attributions,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                raw_output="all failing tests are newly added relative to HEAD\n",
            )

        # Collect on HEAD for those files so newly added functions in an existing file are
        # cleanly classified as `patch_introduced` instead of triggering pytest usage error (rc=4).
        collect_timeout = min(timeout_s, max(5.0, timeout_s * 0.4))
        col_plan = build_pytest_target_plan(
            sorted(candidate_files),
            tmp_parent,
            from_file_level_ast=True,
            tag="head_collect",
        )
        col_env = _worktree_env(wt_dir, collect_report, env, nodeids_file=col_plan.nodeids_file)
        col_cmd = [
            python_exe,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "--no-header",
            "-p",
            "invaris_gate1_plugin",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:tach",
            *col_plan.argv_targets,
        ]
        assert_safe_pytest_argv(col_cmd)
        col_res = run_command(col_cmd, cwd=wt_dir, timeout_s=collect_timeout, env=col_env)
        tool_ms += col_res.elapsed_ms
        raw_logs.append(
            f"=== HEAD collect (rc={col_res.returncode}) ===\n{col_res.combined_output}"
        )

        if (
            col_res.timed_out
            or col_res.missing_binary
            or col_res.error
            or not collect_report.is_file()
        ):
            err = col_res.error or f"HEAD collection failed (rc={col_res.returncode})"
            for nid in present_nodes:
                attributions[nid] = "unknown"
            return BaselineAttributionResult(
                attributions=attributions,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                tool_elapsed_ms=tool_ms,
                worktree_error=err,
                raw_output="\n".join(raw_logs),
            )

        col_data = json.loads(collect_report.read_text(encoding="utf-8"))
        head_collected = set(col_data.get("collected") or [])
        head_collect_fail_files = {
            str(f.get("nodeid", "")).split("::", 1)[0] for f in col_data.get("failures", [])
        }

        to_run_on_head: list[str] = []
        for nid in present_nodes:
            fpath = nid.split("::", 1)[0]
            if fpath in head_collect_fail_files:
                # The file already fails collection on clean HEAD!
                attributions[nid] = "pre_existing"
            elif "::" in nid and nid not in head_collected:
                # Test function/parametrize case did not exist on HEAD.
                attributions[nid] = "patch_introduced"
            elif "::" not in nid:
                # Collection-level nodeid that collected cleanly on HEAD -> patch broke it.
                attributions[nid] = "patch_introduced"
            else:
                to_run_on_head.append(nid)

        if not to_run_on_head:
            return BaselineAttributionResult(
                attributions=attributions,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                tool_elapsed_ms=tool_ms,
                raw_output="\n".join(raw_logs),
            )

        remaining = max(1.0, timeout_s - (time.monotonic() - t0))
        head_counts_by_file: dict[str, int] = {}
        for hnid in head_collected:
            hf = hnid.split("::", 1)[0]
            head_counts_by_file[hf] = head_counts_by_file.get(hf, 0) + 1
        run_plan = build_pytest_target_plan(
            to_run_on_head,
            tmp_parent,
            known_counts_by_file=head_counts_by_file,
            tag="head_run",
        )
        run_env = _worktree_env(wt_dir, report_path, env, nodeids_file=run_plan.nodeids_file)
        run_cmd = [
            python_exe,
            "-m",
            "pytest",
            "-q",
            "--no-header",
            "-p",
            "invaris_gate1_plugin",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:tach",
            *run_plan.argv_targets,
        ]
        assert_safe_pytest_argv(run_cmd)
        run_res = run_command(run_cmd, cwd=wt_dir, timeout_s=remaining, env=run_env)
        tool_ms += run_res.elapsed_ms
        raw_logs.append(f"=== HEAD pytest (rc={run_res.returncode}) ===\n{run_res.combined_output}")

        if (
            run_res.timed_out
            or run_res.missing_binary
            or run_res.error
            or run_res.returncode not in (0, 1)
            or not report_path.is_file()
        ):
            err = (
                run_res.error
                or f"HEAD baseline pytest failed unexpectedly (rc={run_res.returncode})"
            )
            for nid in to_run_on_head:
                attributions[nid] = "unknown"
            return BaselineAttributionResult(
                attributions=attributions,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                tool_elapsed_ms=tool_ms,
                worktree_error=err,
                raw_output="\n".join(raw_logs),
            )

        head_data = json.loads(report_path.read_text(encoding="utf-8"))
        head_fail_sigs: dict[str, set[tuple[str, str]]] = {}
        for hf in head_data.get("failures", []):
            nid = str(hf.get("nodeid", ""))
            head_fail_sigs.setdefault(nid, set()).add(
                (str(hf.get("phase", "")), str(hf.get("exc_type", "")))
            )
        work_fail_sigs: dict[str, set[tuple[str, str]]] = {}
        for wf in failures:
            work_fail_sigs.setdefault(wf.nodeid, set()).add((wf.phase, wf.exc_type))
        head_passed = set(head_data.get("passed") or [])
        for nid in to_run_on_head:
            if nid in head_fail_sigs:
                # Fails identically on HEAD (same phase + exception type) -> pre_existing;
                # a different exception/phase indicates a patch-introduced regression.
                if head_fail_sigs[nid] & work_fail_sigs.get(nid, set()):
                    attributions[nid] = "pre_existing"
                else:
                    attributions[nid] = "patch_introduced"
            elif nid in head_passed:
                attributions[nid] = "patch_introduced"
            else:
                attributions[nid] = "unknown"

        return BaselineAttributionResult(
            attributions=attributions,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            tool_elapsed_ms=tool_ms,
            raw_output="\n".join(raw_logs),
        )
    except Exception as exc:  # noqa: BLE001
        for nid in unique_nodes:
            attributions.setdefault(nid, "unknown")
        return BaselineAttributionResult(
            attributions=attributions,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            tool_elapsed_ms=tool_ms,
            worktree_error=f"HEAD baseline attribution error: {exc}",
            raw_output="\n".join(raw_logs),
        )
    finally:
        if worktree_created:
            _git_cmd(repo_root, "worktree", "remove", "--force", str(wt_dir))
        shutil.rmtree(tmp_parent, ignore_errors=True)
        if worktree_created:
            _git_cmd(repo_root, "worktree", "prune")
