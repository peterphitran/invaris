"""Gate 2 worker pool execution, killing-test parsing, and two-tier mutant cache validation."""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from invaris.adapters.base import CommandResult, run_command
from invaris.evidence.store import EvidenceDB
from invaris.gate2.planning import (
    MUTATOR_VERSION,
    FileMutationPlan,
    MutantWorkItem,
    closure_files_for_killer,
    copy_repo_to_mirror,
    hash_file_list,
)
from invaris.paths import normalize_posix_path
from invaris.primitives import Deadline, GateInconclusive
from invaris.pytest_targets import build_pytest_env
from invaris.test_ast_diff import (
    TestFileAstFingerprint,
    compute_test_file_ast_fingerprint,
    extract_nodeid_ast_hash,
)

_SHORT_SUMMARY_HEADER_RE = re.compile(r"^=+\s+short test summary info\s+=+$", re.IGNORECASE)


def _extract_nodeid_from_summary_line(line: str) -> str | None:
    """Extract pytest nodeid from a `FAILED <nodeid> ...` or `ERROR <nodeid> ...` line."""
    stripped = line.strip()
    if stripped.startswith("FAILED "):
        rest = stripped[len("FAILED ") :].strip()
    elif stripped.startswith("ERROR "):
        rest = stripped[len("ERROR ") :].strip()
    else:
        return None
    if not rest:
        return None
    depth = 0
    end_idx = len(rest)
    i = 0
    while i < len(rest):
        ch = rest[i]
        if ch == "[":
            depth += 1
        elif ch == "]" and depth > 0:
            depth -= 1
        elif depth == 0 and rest.startswith(" - ", i):
            end_idx = i
            break
        i += 1
    token = normalize_posix_path(rest[:end_idx].strip())
    return token or None


def parse_killing_test_from_output(
    output: str,
    active_test_files: frozenset[str],
) -> tuple[str | None, str | None]:
    """Parse `(killing_test_file, killing_nodeid)` from `pytest -x -rfE` output."""
    lines = output.splitlines()
    last_header = -1
    for idx, line in enumerate(lines):
        if _SHORT_SUMMARY_HEADER_RE.match(line.strip()):
            last_header = idx

    candidate_slices = [lines[last_header + 1 :]] if last_header >= 0 else [lines]
    for sl in candidate_slices:
        for line in sl:
            token = _extract_nodeid_from_summary_line(line)
            if not token:
                continue
            if "::" in token:
                tfile = token.split("::", 1)[0]
                if tfile in active_test_files:
                    return tfile, token
            elif token in active_test_files:
                return token, None

    if len(active_test_files) == 1:
        return next(iter(active_test_files)), None
    return None, None


def is_killing_test_active(
    killing_test_file: str,
    killing_nodeid: str | None,
    impacted_nodes: Sequence[str],
    active_test_files: frozenset[str],
) -> bool:
    """Return True if `killing_test_file` (and `killing_nodeid` if given) is in active set."""
    if killing_test_file not in active_test_files:
        return False
    if not killing_nodeid:
        return True
    norm_nid = normalize_posix_path(killing_nodeid)
    base_nid = norm_nid.split("[", 1)[0]
    for raw in impacted_nodes:
        n = normalize_posix_path(raw)
        if n == killing_test_file or n == norm_nid or n == base_nid:
            return True
        if "::" in n and n.split("[", 1)[0] == base_nid:
            return True
    return False


def merged_wall_ms(intervals: Sequence[tuple[float, float]]) -> int:
    """Return non-overlapping wall-clock milliseconds covered by `[start, end]` intervals."""
    valid = sorted((s, e) for s, e in intervals if e > s)
    if not valid:
        return 0
    total_s = 0.0
    cur_s, cur_e = valid[0]
    for s, e in valid[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            total_s += cur_e - cur_s
            cur_s, cur_e = s, e
    total_s += cur_e - cur_s
    return int(total_s * 1000)


def probe_gate2_pytest_version(
    python_exe: str,
    root: Path,
    env: Mapping[str, str] | None,
    pytest_version: str,
    tool_intervals: list[tuple[float, float]],
    *,
    run_cmd: Callable[..., CommandResult] = run_command,
) -> str:
    """Return `MUTATOR_VERSION+pytest-<ver>`, or raise `GateInconclusive`."""
    if pytest_version:
        return f"{MUTATOR_VERSION}+pytest-{pytest_version}"
    p_t0 = time.monotonic()
    ver_res = run_cmd(
        [python_exe, "-c", "import pytest; print(pytest.__version__)"],
        cwd=root,
        timeout_s=5.0,
        env=env,
    )
    tool_intervals.append((p_t0, time.monotonic()))
    if ver_res.missing_binary or ver_res.timed_out or ver_res.returncode != 0:
        err = ver_res.error or f"pytest unavailable in `{python_exe}`"
        rule = "tool_missing" if ver_res.missing_binary else "tool_error"
        raise GateInconclusive(rule, err, raw_output=err + "\n")
    return f"{MUTATOR_VERSION}+pytest-{ver_res.stdout.strip()}"


class MutantCacheHelper:
    """Fail-closed Tier-1 (file closure) and Tier-2 (node AST) mutant cache validator/writer."""

    def __init__(
        self,
        *,
        root: Path,
        db: EvidenceDB,
        repo_file_set: set[str],
        imports_of: Mapping[str, set[str]],
        pytest_cfg_present: Sequence[str],
        tool_ver: str,
        flags_hash: str,
    ) -> None:
        self._root = root
        self._db = db
        self._repo_file_set = repo_file_set
        self._imports_of = imports_of
        self._pytest_cfg_present = pytest_cfg_present
        self._tool_ver = tool_ver
        self._flags_hash = flags_hash
        self._file_sha_cache: dict[str, str] = {}
        self._closure_hash_cache: dict[tuple[str, str], tuple[str, str]] = {}
        self._ast_fp_cache: dict[str, TestFileAstFingerprint | None] = {}

    def _get_closure_hashes(self, killing_test_file: str, prod_rel_path: str) -> tuple[str, str]:
        key = (killing_test_file, prod_rel_path)
        cached_pair = self._closure_hash_cache.get(key)
        if cached_pair is not None:
            return cached_pair
        all_files, non_test_files = closure_files_for_killer(
            killing_test_file,
            prod_rel_path,
            self._repo_file_set,
            self._imports_of,
            self._pytest_cfg_present,
        )
        pair = (
            hash_file_list(self._root, all_files, self._file_sha_cache),
            hash_file_list(self._root, non_test_files, self._file_sha_cache),
        )
        self._closure_hash_cache[key] = pair
        return pair

    def _get_ast_fingerprint(self, killing_test_file: str) -> TestFileAstFingerprint | None:
        if killing_test_file in self._ast_fp_cache:
            return self._ast_fp_cache[killing_test_file]
        tpath = self._root / killing_test_file
        try:
            src = tpath.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            self._ast_fp_cache[killing_test_file] = None
            return None
        fp = compute_test_file_ast_fingerprint(src, killing_test_file)
        self._ast_fp_cache[killing_test_file] = fp
        return fp

    def lookup_hit(
        self,
        item: FileMutationPlan,
        mutant_fp: str,
        *,
        active_nodes: Sequence[str] | None = None,
        active_test_files: frozenset[str] | None = None,
    ) -> tuple[str, str, str | None] | None:
        entry = self._db.lookup_mutant_cache(
            prod_rel_path=item.change.path,
            prod_file_hash=item.prod_file_hash,
            mutant_fingerprint=mutant_fp,
            mutator_version=self._tool_ver,
            pytest_flags_hash=self._flags_hash,
        )
        if entry is None:
            return None
        killer_file = str(entry["killing_test_file"])
        killer_nodeid = entry["killing_nodeid"]
        nodes_to_check = item.impacted_nodes if active_nodes is None else active_nodes
        files_to_check = item.active_test_files if active_test_files is None else active_test_files
        if not is_killing_test_active(
            killer_file,
            killer_nodeid,
            nodes_to_check,
            files_to_check,
        ):
            return None

        cur_closure_h, cur_non_test_h = self._get_closure_hashes(killer_file, item.change.path)
        if cur_closure_h == entry["killing_file_closure_hash"]:
            return ("tier1", killer_file, killer_nodeid)

        stored_preamble = entry["module_preamble_hash"]
        stored_node_hash = entry["killing_nodeid_ast_hash"]
        if (
            cur_non_test_h == entry["non_test_deps_hash"]
            and killer_nodeid is not None
            and stored_preamble is not None
            and stored_node_hash is not None
        ):
            fp = self._get_ast_fingerprint(killer_file)
            if fp is not None and fp.module_preamble_hash == stored_preamble:
                cur_node_hash = extract_nodeid_ast_hash(fp, killer_file, killer_nodeid)
                if cur_node_hash is not None and cur_node_hash == stored_node_hash:
                    return ("tier2", killer_file, killer_nodeid)
        return None

    def store_killed(
        self,
        work: MutantWorkItem,
        killer_file: str,
        killer_nodeid: str | None,
    ) -> None:
        k_closure_h, k_non_test_h = self._get_closure_hashes(killer_file, work.file_path)
        fp = self._get_ast_fingerprint(killer_file) if killer_nodeid else None
        node_ast_h = (
            extract_nodeid_ast_hash(fp, killer_file, killer_nodeid) if fp is not None else None
        )
        preamble_h = (
            fp.module_preamble_hash if (fp is not None and node_ast_h is not None) else None
        )
        self._db.store_mutant_cache(
            prod_rel_path=work.file_path,
            prod_file_hash=work.prod_file_hash,
            mutant_fingerprint=work.mutant_fingerprint,
            mutator_version=self._tool_ver,
            pytest_flags_hash=self._flags_hash,
            killing_test_file=killer_file,
            killing_nodeid=killer_nodeid,
            killing_file_closure_hash=k_closure_h,
            non_test_deps_hash=k_non_test_h,
            module_preamble_hash=preamble_h,
            killing_nodeid_ast_hash=node_ast_h,
        )


def execute_mutant_pool(
    root: Path,
    mirror_0: Path,
    tmp_parent: Path,
    repo_file_list: Sequence[str],
    work_items: Sequence[MutantWorkItem],
    orig_bytes_by_path: Mapping[str, bytes],
    *,
    max_workers: int,
    deadline: Deadline,
    per_mutant_timeout: float,
    env: Mapping[str, str] | None,
    sitecustomize_dir: Path | None = None,
    candidate_root: Path | None = None,
    run_cmd: Callable[..., CommandResult] = run_command,
) -> tuple[
    list[tuple[MutantWorkItem, str, int | None, int, str, str | None, str | None]],
    list[tuple[float, float]],
    int,
]:
    worker_count = min(max(1, max_workers), os.cpu_count() or 1, len(work_items))
    state_lock = threading.Lock()
    next_idx = 0
    executed_results: list[
        tuple[MutantWorkItem, str, int | None, int, str, str | None, str | None]
    ] = []
    worker_intervals: list[tuple[float, float]] = []

    def _run_worker(worker_idx: int) -> None:
        nonlocal next_idx
        if worker_idx == 0:
            w_mirror = mirror_0
        else:
            rem_init = deadline.remaining_s()
            if rem_init < per_mutant_timeout or deadline.expired(margin_s=0.2):
                return
            w_mirror = tmp_parent / f"worker_{worker_idx}" / "repo"
            copy_repo_to_mirror(root, w_mirror, repo_files=repo_file_list)

        env_by_key: dict[tuple[int, Path | None], dict[str, str]] = {}
        while True:
            with state_lock:
                rem = deadline.remaining_s()
                if (
                    next_idx >= len(work_items)
                    or rem < per_mutant_timeout
                    or deadline.expired(margin_s=0.2)
                ):
                    break
                work = work_items[next_idx]
                next_idx += 1

            env_key = (work.file_idx, work.nodeids_file)
            w_env = env_by_key.get(env_key)
            if w_env is None:
                w_env = build_pytest_env(
                    w_mirror,
                    base_env=env,
                    include_plugin=work.nodeids_file is not None,
                    nodeids_file=work.nodeids_file,
                    sitecustomize_dir=sitecustomize_dir,
                    candidate_root=candidate_root,
                    worktree_root=w_mirror if candidate_root is not None else None,
                )
                env_by_key[env_key] = w_env

            target_file = w_mirror / work.file_path
            step_timeout = min(per_mutant_timeout, max(0.2, rem))
            budget_truncated = step_timeout < per_mutant_timeout
            sub_t0 = sub_t1 = 0.0
            try:
                if target_file.is_symlink():
                    target_file.unlink()
                target_file.write_text(work.mutant.mutated_source, encoding="utf-8")
                sub_t0 = time.monotonic()
                m_res = run_cmd(work.cmd, cwd=w_mirror, timeout_s=step_timeout, env=w_env)
                sub_t1 = time.monotonic()
            finally:
                if target_file.is_symlink():
                    target_file.unlink()
                target_file.write_bytes(orig_bytes_by_path[work.file_path])

            killer_file: str | None = None
            killer_nodeid: str | None = None
            if m_res.timed_out:
                m_status = "unevaluated" if budget_truncated else "timeout"
            elif m_res.returncode == 1:
                m_status = "killed"
                killer_file, killer_nodeid = parse_killing_test_from_output(
                    m_res.combined_output, work.active_test_files
                )
            elif m_res.returncode == 0:
                m_status = "survived"
            else:
                m_status = "error"

            m = work.mutant
            killer_note = (
                f", killer={killer_nodeid or killer_file}"
                if (m_status == "killed" and killer_file)
                else ""
            )
            log_line = (
                f"[{m.mutant_id}] {m.file_path}:{m.line_no} {m.operator} -> "
                f"{m_status} (rc={m_res.returncode}, {m_res.elapsed_ms}ms{killer_note})"
            )
            with state_lock:
                if sub_t1 > sub_t0:
                    worker_intervals.append((sub_t0, sub_t1))
                executed_results.append(
                    (
                        work,
                        m_status,
                        m_res.returncode,
                        m_res.elapsed_ms,
                        log_line,
                        killer_file,
                        killer_nodeid,
                    )
                )

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [pool.submit(_run_worker, w) for w in range(worker_count)]
        for fut in futures:
            fut.result()

    executed_results.sort(
        key=lambda row: (
            row[0].mutant.file_path,
            row[0].mutant.line_no,
            row[0].mutant.operator,
            row[0].mutant.original_snippet,
            row[0].mutant.mutated_snippet,
            row[0].mutant.mutant_id,
        )
    )
    return executed_results, worker_intervals, next_idx
