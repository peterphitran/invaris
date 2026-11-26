"""Isolated git-worktree HEAD baseline attribution and Gate 1 new-test base probe.

Both operations check out `base_sha` in a temporary detached git worktree and always remove the
worktree and prune git metadata in a `finally` block.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from invaris.adapters.base import run_command
from invaris.dedup import TestFailure
from invaris.pytest_targets import (
    assert_safe_pytest_argv,
    build_pytest_env,
    build_pytest_target_plan,
)
from invaris.snapshot import FileChange, sha256_file
from invaris.verdict import CHECK_FAIL, CHECK_PASS, estimate_tokens

if TYPE_CHECKING:
    from invaris.evidence_db import EvidenceDB


@dataclass
class BaselineAttributionResult:
    attributions: dict[str, str]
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
        col_env = build_pytest_env(
            wt_dir,
            base_env=env,
            report_path=collect_report,
            nodeids_file=col_plan.nodeids_file,
        )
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
        run_env = build_pytest_env(
            wt_dir,
            base_env=env,
            report_path=report_path,
            nodeids_file=run_plan.nodeids_file,
        )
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


# ---------------------------------------------------------------------------
# Gate 1 New-Test Fail-on-Base Probe (v1.1)
# ---------------------------------------------------------------------------


@dataclass
class BaseProbeResult:
    status: str  # "skipped" | "discriminating" | "tautological_new_tests" | "inconclusive"
    target_nodeids: list[str] = field(default_factory=list)
    selection_mode: str = ""  # "nodeid_diff" | "ast_diff" | ""
    overlay_paths: list[str] = field(default_factory=list)
    returncode: int | None = None
    elapsed_ms: int = 0
    tool_elapsed_ms: int = 0
    cached: bool = False
    reason: str = ""
    error_rule: str = ""
    raw_output: str = ""
    raw_bytes: int = 0
    raw_tokens_est: int = 0
    artifact_path: str = ""


def _norm_nodeid(nid: str) -> str:
    norm = nid.replace("\\", "/").strip()
    return norm[2:] if norm.startswith("./") else norm


def _sanitized_base_env(repo_root: Path, env: Mapping[str, str] | None) -> dict[str, str]:
    """Strip candidate `repo_root` / `repo_root/src` from PYTHONPATH to isolate HEAD imports."""
    base = dict(env) if env is not None else dict(os.environ)
    existing = base.get("PYTHONPATH", "")
    if not existing:
        return base
    root_res = repo_root.resolve()
    src_res = (repo_root / "src").resolve()
    kept: list[str] = []
    for entry in existing.split(os.pathsep):
        if not entry:
            continue
        try:
            ep = Path(entry).resolve()
            if ep == root_res or ep == src_res:
                continue
        except OSError:
            pass
        kept.append(entry)
    if kept:
        base["PYTHONPATH"] = os.pathsep.join(kept)
    else:
        base.pop("PYTHONPATH", None)
    return base


def _collect_test_functions(
    tree: ast.Module,
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """Collect `test_*` functions/methods keyed by pytest-style `::` qualname."""
    found: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    def _visit(body: Sequence[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                qname = f"{prefix}{node.name}"
                _visit(node.body, f"{qname}::")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test_"):
                    found[f"{prefix}{node.name}"] = node

    _visit(tree.body, "")
    return found


def _collect_class_non_test_dumps(tree: ast.Module) -> dict[str, list[str]]:
    """Dump class decorators and non-`test_*` body statements per class qualname."""
    dumps: dict[str, list[str]] = {}

    def _visit(body: Sequence[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                qname = f"{prefix}{node.name}"
                parts = [ast.dump(d, include_attributes=False) for d in node.decorator_list]
                for stmt in node.body:
                    if isinstance(stmt, ast.ClassDef):
                        continue
                    if isinstance(
                        stmt, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ) and stmt.name.startswith("test_"):
                        continue
                    parts.append(ast.dump(stmt, include_attributes=False))
                dumps[qname] = parts
                _visit(node.body, f"{qname}::")

    _visit(tree.body, "")
    return dumps


def _collect_top_level_non_test_dumps(tree: ast.Module) -> dict[str, list[str]]:
    """Map top-level helper/fixture/constant names to AST dumps (ignoring line numbers)."""
    sym_dumps: dict[str, list[str]] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("test_"):
                sym_dumps.setdefault(node.name, []).append(ast.dump(node, include_attributes=False))
        elif isinstance(node, ast.Assign):
            dumped = ast.dump(node, include_attributes=False)
            for tgt in node.targets:
                for sub in ast.walk(tgt):
                    if isinstance(sub, ast.Name):
                        sym_dumps.setdefault(sub.id, []).append(dumped)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            sym_dumps.setdefault(node.target.id, []).append(
                ast.dump(node, include_attributes=False)
            )
    return sym_dumps


def _fn_referenced_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Return parameter names and referenced identifiers inside a test function."""
    names: set[str] = set()
    for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
        names.add(arg.arg)
    if fn.args.vararg is not None:
        names.add(fn.args.vararg.arg)
    if fn.args.kwarg is not None:
        names.add(fn.args.kwarg.arg)
    for node in ast.walk(fn):
        if isinstance(node, ast.Name):
            names.add(node.id)
    return names


def _matches_nodeid_prefix(nodeid: str, prefixes: set[str]) -> bool:
    """Return True if `nodeid` matches a function/class prefix (including parametrize cases)."""
    base = _norm_nodeid(nodeid).split("[", 1)[0]
    if base in prefixes:
        return True
    parts = base.split("::")
    cur = parts[0]
    for part in parts[1:-1]:
        cur = f"{cur}::{part}"
        if cur in prefixes:
            return True
    return False


def find_modified_test_nodeids(
    changes_by_path: Mapping[str, FileChange],
    changed_test_paths: Sequence[str],
    candidate_nodeids: Sequence[str],
) -> list[str]:
    """AST-diff `HEAD` vs candidate on `changed_test_paths` to find modified test nodeids."""
    modified_prefixes: set[str] = set()
    whole_file_paths: set[str] = set()

    for rel in changed_test_paths:
        ch = changes_by_path.get(rel)
        if ch is None or ch.working_content is None:
            continue
        if ch.base_content is None:
            whole_file_paths.add(rel)
            continue
        try:
            base_tree = ast.parse(ch.base_content, filename=rel)
            work_tree = ast.parse(ch.working_content, filename=rel)
        except SyntaxError:
            continue

        base_fns = _collect_test_functions(base_tree)
        work_fns = _collect_test_functions(work_tree)
        for qname, wfn in work_fns.items():
            bfn = base_fns.get(qname)
            if bfn is None or ast.dump(bfn, include_attributes=False) != ast.dump(
                wfn, include_attributes=False
            ):
                modified_prefixes.add(f"{rel}::{qname}")

        base_cls = _collect_class_non_test_dumps(base_tree)
        work_cls = _collect_class_non_test_dumps(work_tree)
        for cls_q, w_parts in work_cls.items():
            if base_cls.get(cls_q) != w_parts:
                modified_prefixes.add(f"{rel}::{cls_q}")

        base_top = _collect_top_level_non_test_dumps(base_tree)
        work_top = _collect_top_level_non_test_dumps(work_tree)
        changed_syms = {
            sym for sym in (set(base_top) | set(work_top)) if base_top.get(sym) != work_top.get(sym)
        }
        if changed_syms:
            for qname, wfn in work_fns.items():
                if _fn_referenced_names(wfn) & changed_syms:
                    modified_prefixes.add(f"{rel}::{qname}")

    if not modified_prefixes and not whole_file_paths:
        return []

    selected: list[str] = []
    for raw_nid in candidate_nodeids:
        nid = _norm_nodeid(raw_nid)
        if not nid:
            continue
        fpath = nid.split("::", 1)[0]
        if fpath in whole_file_paths or _matches_nodeid_prefix(nid, modified_prefixes):
            selected.append(nid)
    return sorted(set(selected))


def hash_changed_test_files(repo_root: Path, overlay_paths: Sequence[str]) -> str:
    """Deterministic SHA-256 over all candidate test/helper/conftest files overlaid onto HEAD."""
    h = hashlib.sha256()
    for rel in sorted(set(overlay_paths)):
        digest = sha256_file(repo_root / rel) or "MISSING"
        h.update(f"testfile:{rel}\0{digest}\n".encode())
    return h.hexdigest()


def hash_target_nodeids(target_nodeids: Sequence[str]) -> str:
    """Deterministic SHA-256 over the sorted target nodeids probed on HEAD."""
    h = hashlib.sha256()
    for nid in sorted({_norm_nodeid(n) for n in target_nodeids if _norm_nodeid(n)}):
        h.update(f"node:{nid}\n".encode())
    return h.hexdigest()


def _hash_head_collect_key(base_sha: str, existing_test_paths: Sequence[str]) -> str:
    h = hashlib.sha256()
    h.update(f"base:{base_sha}\0".encode())
    for rel in sorted(set(existing_test_paths)):
        h.update(f"file:{rel}\n".encode())
    return h.hexdigest()


def probe_new_tests_on_base(
    repo_root: Path,
    base_sha: str,
    changed_test_paths: Sequence[str],
    overlay_paths: Sequence[str],
    changes_by_path: Mapping[str, FileChange],
    candidate_nodeids: Sequence[str],
    python_exe: str,
    timeout_s: float,
    *,
    db: EvidenceDB | None = None,
    tool_version: str = "",
    artifact_path: str = "",
    no_cache: bool = False,
    env: Mapping[str, str] | None = None,
) -> BaseProbeResult:
    """Probe new/modified tests against untouched `base_sha` production code in a temp worktree."""
    t0 = time.monotonic()
    norm_test_paths = sorted(set(changed_test_paths))
    norm_overlay = sorted(set(overlay_paths))
    cand_set = {
        _norm_nodeid(n)
        for n in candidate_nodeids
        if _norm_nodeid(n) and _norm_nodeid(n).split("::", 1)[0] in norm_test_paths
    }
    if not norm_test_paths or not cand_set:
        return BaseProbeResult(
            status="skipped",
            overlay_paths=norm_overlay,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            reason="no candidate test targets in changed test files",
        )
    if not base_sha:
        return BaseProbeResult(
            status="inconclusive",
            overlay_paths=norm_overlay,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            error_rule="base_probe_error",
            reason="no base_sha available for Gate 1 base probe",
        )

    tmp_parent: Path | None = None
    wt_dir: Path | None = None
    worktree_created = False
    raw_logs: list[str] = []
    tool_ms = 0
    sanitized_env = _sanitized_base_env(repo_root, env)

    def _ensure_worktree() -> str:
        nonlocal tmp_parent, wt_dir, worktree_created
        if worktree_created and wt_dir is not None:
            return ""
        if tmp_parent is None:
            tmp_parent = Path(tempfile.mkdtemp(prefix="invaris-base-probe-"))
        wt_dir = tmp_parent / "wt"
        add_res = _git_cmd(repo_root, "worktree", "add", "--detach", str(wt_dir), base_sha)
        if add_res.returncode != 0:
            return f"git worktree add failed: {add_res.stderr.strip()}"
        worktree_created = True
        return ""

    def _make_inconclusive(rule: str, reason: str, rc: int | None = None) -> BaseProbeResult:
        raw_out = "\n".join(raw_logs)
        return BaseProbeResult(
            status="inconclusive",
            overlay_paths=norm_overlay,
            returncode=rc,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            tool_elapsed_ms=tool_ms,
            error_rule=rule,
            reason=reason,
            raw_output=raw_out,
            raw_bytes=len(raw_out.encode("utf-8", "replace")) if raw_out else 0,
            raw_tokens_est=estimate_tokens(raw_out) if raw_out else 0,
        )

    try:
        # Step 1: Collect nodeids on clean HEAD strictly for changed test files that exist in HEAD.
        existing_on_head = [
            p
            for p in norm_test_paths
            if (ch := changes_by_path.get(p)) is not None and ch.base_sha256 is not None
        ]
        head_nodeids: set[str] = set()
        if existing_on_head:
            head_col_key = _hash_head_collect_key(base_sha, existing_on_head)
            col_ver = tool_version or "default"
            col_hit = (
                None
                if (db is None or no_cache)
                else db.lookup_cache("gate1.head_nodeids", head_col_key, col_ver)
            )
            if col_hit is not None and isinstance(col_hit["summary"].get("collected"), list):
                head_nodeids = {_norm_nodeid(str(n)) for n in col_hit["summary"]["collected"]}
            else:
                wt_err = _ensure_worktree()
                if wt_err or tmp_parent is None or wt_dir is None:
                    return _make_inconclusive("base_probe_error", wt_err or "worktree setup failed")
                collect_report = tmp_parent / "base-probe-head-collect.json"
                collect_timeout = min(timeout_s, max(3.0, timeout_s * 0.4))
                col_plan = build_pytest_target_plan(
                    existing_on_head,
                    tmp_parent,
                    from_file_level_ast=True,
                    tag="base_probe_head_collect",
                )
                col_env = build_pytest_env(
                    wt_dir,
                    base_env=sanitized_env,
                    report_path=collect_report,
                    nodeids_file=col_plan.nodeids_file,
                )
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
                    f"=== HEAD base-probe collect (rc={col_res.returncode}) ===\n"
                    f"{col_res.combined_output}"
                )
                if col_res.timed_out:
                    return _make_inconclusive(
                        "timeout",
                        f"HEAD collection for base probe timed out after {collect_timeout:.1f}s",
                        col_res.returncode,
                    )
                if (
                    col_res.missing_binary
                    or col_res.error
                    or not collect_report.is_file()
                    or col_res.returncode not in (0, 2, 5)
                ):
                    return _make_inconclusive(
                        "base_probe_error",
                        col_res.error
                        or f"HEAD collection for base probe failed (rc={col_res.returncode})",
                        col_res.returncode,
                    )
                col_data = json.loads(collect_report.read_text(encoding="utf-8"))
                head_nodeids = {_norm_nodeid(str(n)) for n in (col_data.get("collected") or [])}
                if db is not None and col_res.returncode in (0, 5):
                    db.store_cache(
                        "gate1.head_nodeids",
                        head_col_key,
                        col_ver,
                        CHECK_PASS,
                        {"collected": sorted(head_nodeids)},
                        "",
                    )

        # Target selection: (1) new_nodeids, (2) AST-diff fallback, (3) skip cleanly.
        new_nodeids = sorted(cand_set - head_nodeids)
        if new_nodeids:
            target_nodeids = new_nodeids
            selection_mode = "nodeid_diff"
        else:
            modified_nodeids = find_modified_test_nodeids(
                changes_by_path, norm_test_paths, sorted(cand_set)
            )
            if not modified_nodeids:
                raw_out = "\n".join(raw_logs)
                return BaseProbeResult(
                    status="skipped",
                    overlay_paths=norm_overlay,
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    tool_elapsed_ms=tool_ms,
                    reason="no new or modified test targets",
                    raw_output=raw_out,
                    raw_bytes=len(raw_out.encode("utf-8", "replace")) if raw_out else 0,
                    raw_tokens_est=estimate_tokens(raw_out) if raw_out else 0,
                )
            target_nodeids = modified_nodeids
            selection_mode = "ast_diff"

        # Cache lookup keyed by (base_sha, changed_test_files_hash, target_nodeids_hash).
        tests_hash = hash_changed_test_files(repo_root, norm_overlay)
        targets_hash = hash_target_nodeids(target_nodeids)
        cached_row = (
            None
            if (db is None or no_cache)
            else db.lookup_base_probe_cache(
                base_sha, tests_hash, targets_hash, tool_version=tool_version
            )
        )
        if cached_row is not None:
            csum = cached_row["summary"]
            cached_status = str(csum.get("outcome") or "")
            if cached_status in ("discriminating", "tautological_new_tests"):
                raw_b = int(csum.get("raw_bytes", 0))
                raw_t = int(csum.get("raw_tokens", raw_b // 4))
                return BaseProbeResult(
                    status=cached_status,
                    target_nodeids=target_nodeids,
                    selection_mode=selection_mode,
                    overlay_paths=norm_overlay,
                    returncode=csum.get("returncode"),
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    tool_elapsed_ms=tool_ms,
                    cached=True,
                    reason=str(csum.get("reason") or "cached"),
                    raw_output=str(csum.get("raw_output_sample") or ""),
                    raw_bytes=raw_b,
                    raw_tokens_est=raw_t,
                    artifact_path=str(cached_row.get("artifact_path") or ""),
                )

        # Cache miss: create/reuse HEAD worktree, overlay ONLY test/conftest/helper files.
        wt_err = _ensure_worktree()
        if wt_err or tmp_parent is None or wt_dir is None:
            return _make_inconclusive("base_probe_error", wt_err or "worktree setup failed")

        wt_resolved = wt_dir.resolve()
        for rel in norm_overlay:
            src_file = repo_root / rel
            if not src_file.is_file():
                continue
            dst_file = (wt_dir / rel).resolve()
            if not dst_file.is_relative_to(wt_resolved):
                continue
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)

        remaining = timeout_s - (time.monotonic() - t0)
        if remaining <= 0.1:
            return _make_inconclusive(
                "timeout", f"Gate 1 budget ({timeout_s:.1f}s) exhausted before base probe"
            )

        probe_report = tmp_parent / "base-probe-run.json"
        # Pass known_counts_by_file=None so build_pytest_target_plan always writes exact
        # target_nodeids to INVARIS_NODEIDS_FILE and never collapses to unrelated sibling tests.
        run_plan = build_pytest_target_plan(
            target_nodeids,
            tmp_parent,
            known_counts_by_file=None,
            tag="base_probe",
        )
        run_env = build_pytest_env(
            wt_dir,
            base_env=sanitized_env,
            report_path=probe_report,
            nodeids_file=run_plan.nodeids_file,
        )
        run_cmd = [
            python_exe,
            "-m",
            "pytest",
            "-x",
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
        raw_logs.append(
            f"=== HEAD base-probe pytest -x (rc={run_res.returncode}) ===\n"
            f"{run_res.combined_output}"
        )
        raw_out = "\n".join(raw_logs)
        raw_bytes = len(raw_out.encode("utf-8", "replace"))
        raw_tokens = estimate_tokens(raw_out)

        if run_res.timed_out:
            return _make_inconclusive(
                "timeout",
                f"base probe timed out after {remaining:.1f}s",
                run_res.returncode,
            )
        if run_res.missing_binary or run_res.error:
            return _make_inconclusive(
                "base_probe_error",
                run_res.error or f"base probe failed to launch pytest (rc={run_res.returncode})",
                run_res.returncode,
            )

        probe_data: dict = {}
        if probe_report.is_file():
            try:
                probe_data = json.loads(probe_report.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                probe_data = {}

        if run_res.returncode in (1, 2):
            failures = probe_data.get("failures") or []
            if run_res.returncode == 2:
                exc_t = str(failures[0].get("exc_type") or "ImportError") if failures else "error"
                reason = f"collection/import failure on HEAD ({exc_t}, rc=2)"
            elif failures:
                fnid = str(failures[0].get("nodeid") or target_nodeids[0])
                exc_t = str(failures[0].get("exc_type") or "AssertionError")
                reason = f"failed on HEAD: {fnid} ({exc_t})"
            else:
                reason = "new/modified test failed on HEAD (rc=1)"
            if db is not None:
                db.store_base_probe_cache(
                    base_sha,
                    tests_hash,
                    targets_hash,
                    CHECK_PASS,
                    {
                        "outcome": "discriminating",
                        "returncode": run_res.returncode,
                        "selection_mode": selection_mode,
                        "reason": reason,
                        "tool_version": tool_version,
                        "raw_bytes": raw_bytes,
                        "raw_tokens": raw_tokens,
                        "raw_output_sample": raw_out[:4000],
                    },
                    artifact_path,
                )
            return BaseProbeResult(
                status="discriminating",
                target_nodeids=target_nodeids,
                selection_mode=selection_mode,
                overlay_paths=norm_overlay,
                returncode=run_res.returncode,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                tool_elapsed_ms=tool_ms,
                reason=reason,
                raw_output=raw_out,
                raw_bytes=raw_bytes,
                raw_tokens_est=raw_tokens,
            )

        if run_res.returncode == 0:
            if not probe_report.is_file():
                return _make_inconclusive(
                    "base_probe_error",
                    "base probe exited 0 without writing plugin report",
                    run_res.returncode,
                )
            ran_any = bool(
                probe_data.get("passed") or probe_data.get("skipped") or probe_data.get("failures")
            )
            if not ran_any:
                return _make_inconclusive(
                    "base_probe_error",
                    "base probe exited 0 without executing any target tests",
                    run_res.returncode,
                )
            reason = (
                f"0/{len(target_nodeids)} new/modified test(s) failed on untouched HEAD "
                f"({base_sha[:12]})"
            )
            if db is not None:
                db.store_base_probe_cache(
                    base_sha,
                    tests_hash,
                    targets_hash,
                    CHECK_FAIL,
                    {
                        "outcome": "tautological_new_tests",
                        "returncode": 0,
                        "selection_mode": selection_mode,
                        "reason": reason,
                        "tool_version": tool_version,
                        "raw_bytes": raw_bytes,
                        "raw_tokens": raw_tokens,
                        "raw_output_sample": raw_out[:4000],
                    },
                    artifact_path,
                )
            return BaseProbeResult(
                status="tautological_new_tests",
                target_nodeids=target_nodeids,
                selection_mode=selection_mode,
                overlay_paths=norm_overlay,
                returncode=0,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                tool_elapsed_ms=tool_ms,
                reason=reason,
                raw_output=raw_out,
                raw_bytes=raw_bytes,
                raw_tokens_est=raw_tokens,
            )

        # Exit codes 3/4/5 or any other unexpected code -> INCONCLUSIVE (never cached).
        return _make_inconclusive(
            "base_probe_error",
            f"base probe pytest exited unexpectedly (rc={run_res.returncode})",
            run_res.returncode,
        )
    except Exception as exc:  # noqa: BLE001
        return _make_inconclusive("base_probe_error", f"base probe error: {exc}")
    finally:
        if worktree_created and wt_dir is not None:
            _git_cmd(repo_root, "worktree", "remove", "--force", str(wt_dir))
        if tmp_parent is not None:
            shutil.rmtree(tmp_parent, ignore_errors=True)
        if worktree_created:
            _git_cmd(repo_root, "worktree", "prune")
