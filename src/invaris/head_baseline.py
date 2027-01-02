"""Isolated git-worktree HEAD execution primitives and Gate 1 failure attribution.

Provides `_HeadWorktree` and `run_head_pytest` shared by Gate 1 failure attribution
(`attribute_failures`) and the Gate 1 new-test fail-on-base probe (`invaris.base_probe`).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import traceback
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import TYPE_CHECKING

from invaris.adapters.base import CommandResult, resolve_command, run_command
from invaris.dedup import TestFailure
from invaris.primitives import Deadline
from invaris.pytest_targets import (
    PLUGIN_DIR,
    assert_safe_pytest_argv,
    build_pytest_env,
    build_pytest_target_plan,
)
from invaris.verdict import CHECK_FAIL, CHECK_PASS, Attribution, CheckOutcome

if TYPE_CHECKING:
    from invaris.evidence.store import EvidenceDB

StaticFindingKey = tuple[str, str, str]

_VENV_PATH_PARTS = frozenset({".venv", "venv", "site-packages", "dist-packages"})
_ISOLATE_TEMPLATE = PLUGIN_DIR / "_worktree_isolate.py"


class PytestExitCode(IntEnum):
    OK = 0
    TESTS_FAILED = 1
    INTERRUPTED = 2
    INTERNAL_ERROR = 3
    USAGE_ERROR = 4
    NO_TESTS_COLLECTED = 5


@dataclass
class BaselineAttributionResult:
    attributions: dict[str, Attribution]
    elapsed_ms: int
    tool_elapsed_ms: int = 0
    worktree_error: str = ""
    raw_output: str = ""


@dataclass
class HeadPytestResult:
    command_result: CommandResult
    report_data: dict = field(default_factory=dict)
    report_present: bool = False
    raw_log: str = ""


@dataclass
class HeadStaticBaselineResult:
    counts: Counter[StaticFindingKey] | None
    elapsed_ms: int
    tool_elapsed_ms: int = 0
    cached: bool = False
    error: str = ""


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


def _sanitized_base_env(repo_root: Path, env: Mapping[str, str] | None) -> dict[str, str]:
    base = dict(env) if env is not None else dict(os.environ)
    root_res = repo_root.resolve()
    plugin_res = PLUGIN_DIR.resolve()
    extra_strip: list[Path] = []
    for env_key in ("INVARIS_WORKTREE_ROOT", "INVARIS_SITECUSTOMIZE_DIR"):
        raw_val = base.get(env_key, "")
        if raw_val:
            try:
                extra_strip.append(Path(raw_val).resolve())
            except OSError:
                pass
    for var_name in ("PYTHONPATH", "MYPYPATH"):
        existing = base.get(var_name, "")
        if not existing:
            continue
        kept: list[str] = []
        for entry in existing.split(os.pathsep):
            if not entry:
                continue
            try:
                ep = Path(entry).resolve()
                if any(ep == sr or ep.is_relative_to(sr) for sr in extra_strip):
                    continue
                if (
                    ep != plugin_res
                    and not ep.is_relative_to(plugin_res)
                    and ep.is_relative_to(root_res)
                    and not any(part in _VENV_PATH_PARTS for part in ep.relative_to(root_res).parts)
                ):
                    continue
            except OSError:
                pass
            kept.append(entry)
        if kept:
            base[var_name] = os.pathsep.join(kept)
        else:
            base.pop(var_name, None)
    base.pop("INVARIS_CANDIDATE_ROOT", None)
    base.pop("INVARIS_WORKTREE_ROOT", None)
    base.pop("INVARIS_SITECUSTOMIZE_DIR", None)
    return base


def _submodule_commits(checkout: Path, *paths: str) -> dict[str, str]:
    """Map each submodule path in `checkout`'s index to the commit it records."""
    listing = _git_cmd(checkout, "ls-files", "--stage", "-z", "--", *paths)
    if listing.returncode != 0:
        return {}
    commits: dict[str, str] = {}
    for entry in listing.stdout.split("\0"):
        meta, _, rel = entry.partition("\t")
        mode, _, rest = meta.partition(" ")
        if mode == "160000" and rel:
            commits[rel] = rest.split(" ", 1)[0]
    return commits


def _live_submodule_commit(repo_root: Path, rel: str) -> str | None:
    """The commit the live checkout has at submodule `rel`.

    A checked-out submodule reports its own HEAD. Files copied in without `.git`
    are taken to be the commit the project's index records for that path.
    """
    live = repo_root / rel
    if (live / ".git").exists():
        head = _git_cmd(live, "rev-parse", "HEAD")
        return head.stdout.strip() if head.returncode == 0 else None
    return _submodule_commits(repo_root, rel).get(rel)


class _HeadWorktree:
    """Lazy detached `git worktree` manager with startup isolation and guarded cleanup."""

    def __init__(self, repo_root: Path, base_sha: str, *, prefix: str = "head") -> None:
        self.repo_root = repo_root
        self.base_sha = base_sha
        self.prefix = prefix
        self.tmp_parent: Path | None = None
        self.wt_dir: Path | None = None
        self.sitecustomize_dir: Path | None = None
        self.add_attempted = False
        self.created = False

    def __enter__(self) -> _HeadWorktree:
        return self

    def ensure(self, *, timeout_s: float = 30.0) -> str:
        if self.created and self.wt_dir is not None:
            return ""
        if self.tmp_parent is None:
            self.tmp_parent = Path(tempfile.mkdtemp(prefix=f"invaris-{self.prefix}-"))
        if self.sitecustomize_dir is None:
            sc_dir = self.tmp_parent / "_invaris_site"
            sc_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(_ISOLATE_TEMPLATE, sc_dir / "sitecustomize.py")
            self.sitecustomize_dir = sc_dir
        wt_name = f"wt-{os.getpid()}-{secrets.token_hex(4)}"
        self.wt_dir = self.tmp_parent / wt_name
        self.add_attempted = True
        try:
            add_res = _git_cmd(
                self.repo_root,
                "-c",
                f"core.hooksPath={os.devnull}",
                "worktree",
                "add",
                "--detach",
                str(self.wt_dir),
                self.base_sha,
                timeout=max(5.0, min(30.0, timeout_s)),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return f"git worktree add failed: {exc}"
        if add_res.returncode != 0:
            return f"git worktree add failed: {add_res.stderr.strip()}"
        self.created = True
        self._reuse_checked_out_submodules()
        return ""

    def _reuse_checked_out_submodules(self) -> None:
        """Link each empty submodule dir to the live checkout's copy at the same commit.

        `git worktree add` leaves submodules empty, and cloning them may need the network.
        """
        if self.wt_dir is None:
            return
        for rel, base_commit in _submodule_commits(self.wt_dir).items():
            live = self.repo_root / rel
            target = self.wt_dir / rel
            if (
                _live_submodule_commit(self.repo_root, rel) == base_commit
                and live.is_dir()
                and any(live.iterdir())
                and target.is_dir()
                and not any(target.iterdir())
            ):
                target.rmdir()
                target.symlink_to(live.resolve(), target_is_directory=True)

    def close(self) -> None:
        if self.add_attempted and self.wt_dir is not None:
            try:
                _git_cmd(self.repo_root, "worktree", "remove", "--force", str(self.wt_dir))
            except (subprocess.TimeoutExpired, OSError):
                pass
        if self.tmp_parent is not None:
            try:
                shutil.rmtree(self.tmp_parent, ignore_errors=True)
            except OSError:
                pass
        if self.add_attempted:
            try:
                _git_cmd(self.repo_root, "worktree", "prune")
            except (subprocess.TimeoutExpired, OSError):
                pass

    def __exit__(self, *exc: object) -> None:
        self.close()


def run_head_pytest(
    worktree: _HeadWorktree,
    targets: Sequence[str],
    python_exe: str,
    timeout_s: float,
    *,
    tag: str,
    report_name: str,
    label: str,
    collect_only: bool = False,
    fail_fast: bool = False,
    extra_flags: Sequence[str] = (),
    known_counts_by_file: Mapping[str, int] | None = None,
    from_file_level_ast: bool = False,
    allow_whole_file_collapse: bool = True,
    env: Mapping[str, str] | None = None,
) -> HeadPytestResult:
    """Execute pytest inside an isolated `_HeadWorktree` and parse its plugin JSON report."""
    assert worktree.tmp_parent is not None and worktree.wt_dir is not None
    report_path = worktree.tmp_parent / report_name
    plan = build_pytest_target_plan(
        targets,
        worktree.tmp_parent,
        known_counts_by_file=known_counts_by_file,
        from_file_level_ast=from_file_level_ast,
        allow_whole_file_collapse=allow_whole_file_collapse,
        tag=tag,
    )
    sanitized = _sanitized_base_env(worktree.repo_root, env)
    run_env = build_pytest_env(
        worktree.wt_dir,
        base_env=sanitized,
        report_path=report_path,
        nodeids_file=plan.nodeids_file,
        sitecustomize_dir=worktree.sitecustomize_dir,
        candidate_root=worktree.repo_root,
        worktree_root=worktree.wt_dir,
    )
    cmd = [python_exe, "-m", "pytest"]
    if collect_only:
        cmd.append("--collect-only")
    else:
        cmd.extend(extra_flags)
        if fail_fast:
            cmd.append("-x")
    cmd.extend(
        [
            "-q",
            "--no-header",
            "-p",
            "invaris_gate1_plugin",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:tach",
            *plan.argv_targets,
        ]
    )
    assert_safe_pytest_argv(cmd)
    res = run_command(cmd, cwd=worktree.wt_dir, timeout_s=timeout_s, env=run_env)
    raw_log = f"=== {label} (rc={res.returncode}) ===\n{res.combined_output}"
    report_data: dict = {}
    report_present = False
    if report_path.is_file():
        try:
            parsed = json.loads(report_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                report_data = parsed
                report_present = True
        except (OSError, json.JSONDecodeError):
            report_present = False
    return HeadPytestResult(
        command_result=res,
        report_data=report_data,
        report_present=report_present,
        raw_log=raw_log,
    )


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
    deadline = Deadline.start(timeout_s)
    unique_nodes = sorted({f.nodeid for f in failures if f.nodeid})
    if not unique_nodes:
        return BaselineAttributionResult(attributions={}, elapsed_ms=0)
    if not base_sha:
        return BaselineAttributionResult(
            attributions={n: "unknown" for n in unique_nodes},
            elapsed_ms=deadline.elapsed_ms(),
            worktree_error="no base_sha available for HEAD baseline attribution",
        )

    attributions: dict[str, Attribution] = {}
    raw_logs: list[str] = []
    tool_ms = 0

    try:
        with _HeadWorktree(repo_root, base_sha, prefix="head") as wt:
            wt_err = wt.ensure(timeout_s=timeout_s)
            if wt_err or wt.wt_dir is None:
                return BaselineAttributionResult(
                    attributions={n: "unknown" for n in unique_nodes},
                    elapsed_ms=deadline.elapsed_ms(),
                    worktree_error=wt_err or "worktree setup failed",
                    raw_output=wt_err,
                )

            candidate_files: set[str] = set()
            present_nodes: list[str] = []
            for nid in unique_nodes:
                fpath = nid.split("::", 1)[0]
                if not fpath or not (wt.wt_dir / fpath).exists():
                    attributions[nid] = "patch_introduced"
                else:
                    present_nodes.append(nid)
                    candidate_files.add(fpath)

            if not present_nodes:
                return BaselineAttributionResult(
                    attributions=attributions,
                    elapsed_ms=deadline.elapsed_ms(),
                    raw_output="all failing tests are newly added relative to HEAD\n",
                )

            collect_timeout = min(timeout_s, max(5.0, timeout_s * 0.4))
            col = run_head_pytest(
                wt,
                sorted(candidate_files),
                python_exe,
                collect_timeout,
                tag="head_collect",
                report_name="head-collect.json",
                label="HEAD collect",
                collect_only=True,
                from_file_level_ast=True,
                env=env,
            )
            tool_ms += col.command_result.elapsed_ms
            raw_logs.append(col.raw_log)
            col_res = col.command_result
            if (
                col_res.timed_out
                or col_res.missing_binary
                or col_res.error
                or not col.report_present
            ):
                err = col_res.error or f"HEAD collection failed (rc={col_res.returncode})"
                for nid in present_nodes:
                    attributions[nid] = "unknown"
                return BaselineAttributionResult(
                    attributions=attributions,
                    elapsed_ms=deadline.elapsed_ms(),
                    tool_elapsed_ms=tool_ms,
                    worktree_error=err,
                    raw_output="\n".join(raw_logs),
                )

            head_collected = set(col.report_data.get("collected") or [])
            head_collect_fail_sigs: dict[str, set[tuple[str, str]]] = {}
            head_collect_fail_excs: dict[str, set[str]] = {}
            for hf_rec in col.report_data.get("failures", []):
                hf_file = str(hf_rec.get("nodeid", "")).split("::", 1)[0]
                hf_phase = str(hf_rec.get("phase", "") or "collect").strip().lower()
                hf_exc = str(hf_rec.get("exc_type", "") or "").strip()
                head_collect_fail_sigs.setdefault(hf_file, set()).add((hf_phase, hf_exc))
                if hf_exc:
                    head_collect_fail_excs.setdefault(hf_file, set()).add(hf_exc)

            work_fail_sigs: dict[str, set[tuple[str, str]]] = {}
            for wf in failures:
                work_fail_sigs.setdefault(wf.nodeid, set()).add(
                    (wf.phase.strip().lower(), wf.exc_type.strip())
                )

            collect_errors: list[str] = []
            to_run_on_head: list[str] = []
            for nid in present_nodes:
                fpath = nid.split("::", 1)[0]
                if fpath in head_collect_fail_sigs:
                    wf_collect_sigs = {
                        (p, e) for p, e in work_fail_sigs.get(nid, set()) if p == "collect" and e
                    }
                    if wf_collect_sigs and (wf_collect_sigs & head_collect_fail_sigs[fpath]):
                        attributions[nid] = "pre_existing"
                    else:
                        attributions[nid] = "unknown"
                        excs = (
                            ", ".join(sorted(head_collect_fail_excs.get(fpath, set()))) or "Error"
                        )
                        collect_errors.append(f"HEAD collection failed for {fpath} ({excs})")
                elif (
                    col_res.returncode == PytestExitCode.INTERRUPTED
                    and head_collect_fail_sigs
                    and not any(h == fpath or h.startswith(f"{fpath}::") for h in head_collected)
                ):
                    attributions[nid] = "unknown"
                    all_excs = (
                        ", ".join(
                            sorted({e for ex in head_collect_fail_excs.values() for e in ex if e})
                        )
                        or "Error"
                    )
                    collect_errors.append(f"HEAD collection failed for {fpath} ({all_excs})")
                elif "::" in nid and nid not in head_collected:
                    attributions[nid] = "patch_introduced"
                elif "::" not in nid:
                    attributions[nid] = "patch_introduced"
                else:
                    to_run_on_head.append(nid)

            collect_err_msg = "; ".join(sorted(set(collect_errors)))
            if not to_run_on_head:
                return BaselineAttributionResult(
                    attributions=attributions,
                    elapsed_ms=deadline.elapsed_ms(),
                    tool_elapsed_ms=tool_ms,
                    worktree_error=collect_err_msg,
                    raw_output="\n".join(raw_logs),
                )

            remaining = deadline.remaining_s(floor_s=1.0)
            head_counts_by_file: dict[str, int] = {}
            for hnid in head_collected:
                hf = hnid.split("::", 1)[0]
                head_counts_by_file[hf] = head_counts_by_file.get(hf, 0) + 1

            run = run_head_pytest(
                wt,
                to_run_on_head,
                python_exe,
                remaining,
                tag="head_run",
                report_name="head-report.json",
                label="HEAD pytest",
                known_counts_by_file=head_counts_by_file,
                env=env,
            )
            tool_ms += run.command_result.elapsed_ms
            raw_logs.append(run.raw_log)
            run_res = run.command_result
            if (
                run_res.timed_out
                or run_res.missing_binary
                or run_res.error
                or run_res.returncode not in (PytestExitCode.OK, PytestExitCode.TESTS_FAILED)
                or not run.report_present
            ):
                err = (
                    run_res.error
                    or f"HEAD baseline pytest failed unexpectedly (rc={run_res.returncode})"
                )
                if collect_err_msg:
                    err = f"{collect_err_msg}; {err}"
                for nid in to_run_on_head:
                    attributions[nid] = "unknown"
                return BaselineAttributionResult(
                    attributions=attributions,
                    elapsed_ms=deadline.elapsed_ms(),
                    tool_elapsed_ms=tool_ms,
                    worktree_error=err,
                    raw_output="\n".join(raw_logs),
                )

            head_fail_sigs: dict[str, set[tuple[str, str]]] = {}
            for hf_rec in run.report_data.get("failures", []):
                nid = str(hf_rec.get("nodeid", ""))
                head_fail_sigs.setdefault(nid, set()).add(
                    (
                        str(hf_rec.get("phase", "")).strip().lower(),
                        str(hf_rec.get("exc_type", "")).strip(),
                    )
                )
            head_passed = set(run.report_data.get("passed") or [])
            for nid in to_run_on_head:
                if nid in head_fail_sigs:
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
                elapsed_ms=deadline.elapsed_ms(),
                tool_elapsed_ms=tool_ms,
                worktree_error=collect_err_msg,
                raw_output="\n".join(raw_logs),
            )
    except Exception as exc:
        raw_logs.append(traceback.format_exc())
        for nid in unique_nodes:
            attributions.setdefault(nid, "unknown")
        return BaselineAttributionResult(
            attributions=attributions,
            elapsed_ms=deadline.elapsed_ms(),
            tool_elapsed_ms=tool_ms,
            worktree_error=f"HEAD baseline attribution error: {exc}",
            raw_output="\n".join(raw_logs),
        )


def static_cmd_hash(cmd: Sequence[str]) -> str:
    """Return a deterministic SHA-256 hex digest for a static check argv."""
    h = hashlib.sha256()
    for tok in cmd:
        h.update(f"{tok}\0".encode("utf-8", "replace"))
    return h.hexdigest()


def _resolve_head_static_cmd(
    cmd: Sequence[str],
    repo_root: Path,
    env: Mapping[str, str] | None,
) -> list[str]:
    """Resolve `cmd[0]` against the candidate repo so the same binary runs inside a worktree."""
    resolved = resolve_command(cmd, env=env, repo_root=repo_root)
    if not resolved:
        return resolved
    exe = resolved[0]
    if os.path.sep in exe or (os.path.altsep and os.path.altsep in exe):
        p = Path(exe)
        if not p.is_absolute():
            resolved[0] = str((repo_root / p).resolve())
    return resolved


def run_head_static_baseline(
    repo_root: Path,
    base_sha: str,
    check_id: str,
    cmd: Sequence[str],
    adapter_fn: Callable[..., CheckOutcome],
    timeout_s: float,
    *,
    tool_version: str = "",
    db: EvidenceDB | None = None,
    no_cache: bool = False,
    env: Mapping[str, str] | None = None,
    worktree: _HeadWorktree | None = None,
) -> HeadStaticBaselineResult:
    """Run a Gate 0 static check on untouched `HEAD` and return multiset finding counts.

    Cached in SQLite by `(base_sha, check_id, tool_version, cmd_hash)`.
    Fail-closed: returns `counts=None` on worktree error, timeout, crash, or unparseable output.
    """
    deadline = Deadline.start(timeout_s)
    if not base_sha:
        return HeadStaticBaselineResult(
            counts=None,
            elapsed_ms=deadline.elapsed_ms(),
            error="no base_sha available for HEAD static baseline",
        )

    resolved_cmd = _resolve_head_static_cmd(cmd, repo_root, env)
    cmd_h = static_cmd_hash(resolved_cmd)
    if db is not None and not no_cache:
        cached_counts = db.lookup_head_static_cache(base_sha, check_id, tool_version, cmd_h)
        if cached_counts is not None:
            return HeadStaticBaselineResult(
                counts=cached_counts,
                elapsed_ms=deadline.elapsed_ms(),
                tool_elapsed_ms=0,
                cached=True,
            )

    if deadline.expired(margin_s=0.1):
        return HeadStaticBaselineResult(
            counts=None,
            elapsed_ms=deadline.elapsed_ms(),
            error="gate0 budget exhausted before HEAD static baseline",
        )

    owned_wt = worktree is None
    wt = worktree if worktree is not None else _HeadWorktree(repo_root, base_sha, prefix="head-g0")
    tool_ms = 0
    try:
        wt_err = wt.ensure(timeout_s=deadline.sub_timeout(30.0))
        if wt_err or wt.wt_dir is None:
            return HeadStaticBaselineResult(
                counts=None,
                elapsed_ms=deadline.elapsed_ms(),
                error=wt_err or "worktree setup failed",
            )
        if deadline.expired(margin_s=0.1):
            return HeadStaticBaselineResult(
                counts=None,
                elapsed_ms=deadline.elapsed_ms(),
                error="gate0 budget exhausted during HEAD worktree setup",
            )
        rem = deadline.remaining_s()
        sanitized_env = _sanitized_base_env(repo_root, env)
        out = adapter_fn(resolved_cmd, wt.wt_dir, rem, env=sanitized_env, tool_version=tool_version)
        tool_ms = out.tool_elapsed_ms
        if out.status == CHECK_PASS:
            counts: Counter[StaticFindingKey] = Counter()
        elif out.status == CHECK_FAIL:
            counts = Counter((f.file_path, f.rule, f.summary) for f in out.findings if f.file_path)
        else:
            return HeadStaticBaselineResult(
                counts=None,
                elapsed_ms=deadline.elapsed_ms(),
                tool_elapsed_ms=tool_ms,
                error=f"HEAD {check_id} baseline inconclusive: {out.reason}",
            )
        if db is not None:
            db.store_head_static_cache(base_sha, check_id, tool_version, cmd_h, counts)
        return HeadStaticBaselineResult(
            counts=counts,
            elapsed_ms=deadline.elapsed_ms(),
            tool_elapsed_ms=tool_ms,
            cached=False,
        )
    except Exception as exc:
        return HeadStaticBaselineResult(
            counts=None,
            elapsed_ms=deadline.elapsed_ms(),
            tool_elapsed_ms=tool_ms,
            error=f"HEAD {check_id} baseline error: {exc}",
        )
    finally:
        if owned_wt:
            wt.close()
