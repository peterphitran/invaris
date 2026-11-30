"""Gate 1 base-probe path classification, worktree overlay safety, and failure attribution."""

from __future__ import annotations

import hashlib
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from invaris.contract import Contract, matches_any_glob
from invaris.import_graph import _module_names_for_file, detect_source_roots
from invaris.paths import is_under_any_dir, normalize_posix_path, paths_overlap
from invaris.snapshot import Snapshot, sha256_file

BaseProbeStatus = Literal["skipped", "discriminating", "tautological_new_tests", "inconclusive"]
ProbeSelectionMode = Literal["", "nodeid_diff", "ast_diff"]

_WHOLE_DIR_GLOB_TAILS = frozenset({(), ("**",), ("*",), ("*.py",), ("**", "*"), ("**", "*.py")})
_NO_MODULE_RE = re.compile(r"No module named ['\"]([^'\"]+)['\"]")
_CANNOT_IMPORT_RE = re.compile(r"cannot import name ['\"]([^'\"]+)['\"] from ['\"]([^'\"]+)['\"]")


@dataclass(frozen=True)
class ProbePathPlan:
    changed_prod: list[str]
    changed_tests: list[str]
    overlay_copy: list[str]
    overlay_delete: list[str]


@dataclass
class BaseProbeResult:
    status: BaseProbeStatus
    target_nodeids: list[str] = field(default_factory=list)
    selection_mode: ProbeSelectionMode = ""
    overlay_paths: list[str] = field(default_factory=list)
    deleted_overlay_paths: list[str] = field(default_factory=list)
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


def _literal_glob_prefix(pattern: str) -> tuple[list[str], tuple[str, ...]]:
    segs = [s for s in normalize_posix_path(pattern).split("/") if s]
    prefix: list[str] = []
    for seg in segs:
        if any(ch in seg for ch in ("*", "?", "[")):
            break
        prefix.append(seg)
    return prefix, tuple(segs[len(prefix) :])


def derive_test_dirs(contract: Contract) -> list[str]:
    prod_roots: set[str] = {"src"}
    for pat in (*contract.risk_tiers.high, *contract.risk_tiers.medium):
        prefix, _tail = _literal_glob_prefix(pat)
        if prefix:
            prod_roots.add("/".join(prefix))

    dirs: set[str] = set()
    for pat in contract.integrity.protected_test_globs:
        prefix, tail = _literal_glob_prefix(pat)
        if not prefix or tail not in _WHOLE_DIR_GLOB_TAILS:
            continue
        candidate = "/".join(prefix)
        if any(paths_overlap(candidate, prod_root) for prod_root in prod_roots):
            continue
        dirs.add(candidate)
    return sorted(dirs)


def classify_probe_paths(
    snapshot: Snapshot,
    contract: Contract,
    collected_by_file: Mapping[str, list[str]],
) -> ProbePathPlan:
    """Partition snapshot changes into production files, changed test files, and overlay sets."""
    root = snapshot.repo_root
    collected_files = {normalize_posix_path(f) for f in collected_by_file}
    test_dirs = derive_test_dirs(contract)

    changed_prod: list[str] = []
    changed_tests: list[str] = []
    overlay_copy: list[str] = []
    overlay_delete: list[str] = []

    for ch in snapshot.changes:
        rel = normalize_posix_path(ch.path)
        exists_working = ch.status != "D" and (root / rel).is_file()
        in_collected = rel in collected_files
        matches_test_glob = matches_any_glob(rel, contract.integrity.protected_test_globs)
        is_test_conftest = Path(rel).name == "conftest.py" and not rel.startswith("src/")
        in_test_dir = is_under_any_dir(rel, test_dirs)

        is_test_area = in_collected or matches_test_glob or is_test_conftest or in_test_dir
        if (
            exists_working
            and rel.endswith(".py")
            and (
                in_collected
                or (
                    matches_test_glob
                    and not is_test_conftest
                    and (Path(rel).name.startswith("test_") or Path(rel).name.endswith("_test.py"))
                )
            )
        ):
            changed_tests.append(rel)

        if exists_working and is_test_area:
            overlay_copy.append(rel)
        elif ch.status == "D" and is_test_area:
            overlay_delete.append(rel)

        if rel.startswith(".invaris/") or is_test_area:
            continue
        if rel.endswith((".py", ".pyi")) or (
            rel.startswith("src/") and not rel.endswith((".md", ".rst", ".txt"))
        ):
            changed_prod.append(rel)

    return ProbePathPlan(
        changed_prod=sorted(set(changed_prod)),
        changed_tests=sorted(set(changed_tests)),
        overlay_copy=sorted(set(overlay_copy)),
        overlay_delete=sorted(set(overlay_delete)),
    )


def hash_changed_test_files(
    repo_root: Path,
    overlay_paths: Sequence[str],
    deleted_overlay_paths: Sequence[str] = (),
    *,
    extra_tokens: Sequence[str] = (),
) -> str:
    """SHA-256 over overlaid test/helper files, deletion tombstones, and pytest config tokens."""
    h = hashlib.sha256()
    for tok in extra_tokens:
        h.update(f"tok:{tok}\0".encode())
    for rel in sorted(set(overlay_paths)):
        digest = sha256_file(repo_root / rel) or "MISSING"
        h.update(f"testfile:{rel}\0{digest}\n".encode())
    for rel in sorted(set(deleted_overlay_paths)):
        h.update(f"deleted:{rel}\n".encode())
    return h.hexdigest()


def hash_target_nodeids(target_nodeids: Sequence[str]) -> str:
    """Deterministic SHA-256 over the sorted target nodeids probed on HEAD."""
    h = hashlib.sha256()
    for nid in sorted({normalize_posix_path(n) for n in target_nodeids if normalize_posix_path(n)}):
        h.update(f"node:{nid}\n".encode())
    return h.hexdigest()


def hash_head_collect_key(base_sha: str, existing_test_paths: Sequence[str]) -> str:
    h = hashlib.sha256()
    h.update(f"base:{base_sha}\0".encode())
    for rel in sorted(set(existing_test_paths)):
        h.update(f"file:{rel}\n".encode())
    return h.hexdigest()


def _lexical_rel_path(rel: str) -> Path | None:
    norm = normalize_posix_path(rel)
    if not norm or norm.startswith("/"):
        return None
    parts = norm.split("/")
    if any(p in ("", ".", "..") or ":" in p for p in parts):
        return None
    return Path(*parts)


def _has_symlink_ancestor(base: Path, rel_path: Path) -> bool:
    cur = base
    for part in rel_path.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            return True
        if not cur.exists():
            return False
    return False


def apply_worktree_overlay(
    repo_root: Path,
    wt_dir: Path,
    overlay_copy: Sequence[str],
    overlay_delete: Sequence[str],
) -> str:
    root_res = repo_root.resolve()
    for rel in overlay_delete:
        rel_p = _lexical_rel_path(rel)
        if rel_p is None or _has_symlink_ancestor(wt_dir, rel_p):
            return f"unsafe delete overlay path: {rel!r}"
        dst = wt_dir / rel_p
        if dst.is_symlink() or dst.is_file():
            dst.unlink()

    for rel in overlay_copy:
        rel_p = _lexical_rel_path(rel)
        if rel_p is None or _has_symlink_ancestor(wt_dir, rel_p):
            return f"unsafe copy overlay path: {rel!r}"
        src_file = repo_root / rel_p
        if not src_file.is_file():
            return f"missing candidate overlay file: {rel!r}"
        if not src_file.resolve().is_relative_to(root_res):
            return f"candidate overlay escapes repo root: {rel!r}"
        dst = wt_dir / rel_p
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.exists():
            return f"cannot overwrite directory at overlay destination: {rel!r}"
        shutil.copyfile(src_file, dst)
    return ""


def _applicable_support_files(paths: Sequence[str]) -> set[str]:
    allowed: set[str] = {"conftest.py"}
    for raw in paths:
        p = Path(normalize_posix_path(raw)).parent
        while str(p) not in ("", "."):
            allowed.add(f"{p.as_posix()}/conftest.py")
            allowed.add(f"{p.as_posix()}/__init__.py")
            p = p.parent
    return allowed


def has_attributable_failure(
    failures: Sequence[dict],
    target_nodeids: Sequence[str],
    overlay_paths: Sequence[str],
    changed_test_paths: Sequence[str],
) -> dict | None:
    target_set = {normalize_posix_path(n) for n in target_nodeids}
    allowed_files = (
        {normalize_posix_path(p) for p in overlay_paths}
        | {normalize_posix_path(p) for p in changed_test_paths}
        | _applicable_support_files(changed_test_paths)
    )
    for rec in failures:
        nid = normalize_posix_path(str(rec.get("nodeid") or ""))
        if nid and nid in target_set:
            return rec
        fpath = nid.split("::", 1)[0] if nid else ""
        if fpath and fpath in allowed_files:
            return rec
        if not fpath:
            for fr in rec.get("frames") or []:
                fr_file = normalize_posix_path(str(fr.get("file") or ""))
                if fr_file and fr_file in allowed_files:
                    return rec
    return None


def unrelated_head_import_error(
    failure_rec: Mapping[str, object],
    changed_prod_paths: Sequence[str],
    overlay_paths: Sequence[str],
    *,
    repo_root: Path | None = None,
) -> str:
    """Return a reason string if a HEAD collect/import failure is for an unrelated module."""
    exc_type = str(failure_rec.get("exc_type") or "").strip()
    exc_msg = str(failure_rec.get("exc_message") or "")
    longrepr = str(failure_rec.get("longrepr") or "")
    text = f"{exc_msg}\n{longrepr}"
    is_import_err = exc_type in ("ModuleNotFoundError", "ImportError") or (
        "ModuleNotFoundError" in text or "ImportError" in text
    )
    if not is_import_err:
        return ""

    all_changed = [normalize_posix_path(p) for p in (*changed_prod_paths, *overlay_paths) if p]
    if repo_root is not None:
        source_roots, _ = detect_source_roots(repo_root, all_changed)
    else:
        source_roots = [(), ("src",), ("lib",), ("python",)]
    allowed_mods: set[str] = set()
    for p in all_changed:
        allowed_mods.update(_module_names_for_file(p, source_roots))

    def _mod_matches(mod: str) -> bool:
        return any(a == mod or a.startswith(f"{mod}.") for a in allowed_mods)

    m_missing = _NO_MODULE_RE.search(text)
    if m_missing:
        missing_mod = m_missing.group(1)
        if not _mod_matches(missing_mod):
            return (
                f"HEAD collection/import failed for unrelated module `{missing_mod}` ({exc_type})"
            )
        return ""

    m_from = _CANNOT_IMPORT_RE.search(text)
    if m_from:
        sym_name, from_mod = m_from.group(1), m_from.group(2)
        if from_mod not in allowed_mods and not _mod_matches(f"{from_mod}.{sym_name}"):
            return (
                f"HEAD collection/import failed importing `{sym_name}` from unrelated module "
                f"`{from_mod}` ({exc_type})"
            )
        return ""

    allowed_files = set(all_changed)
    frames = failure_rec.get("frames")
    if isinstance(frames, list) and frames:
        last_frame = frames[-1]
        if isinstance(last_frame, Mapping):
            fr_file = normalize_posix_path(str(last_frame.get("file") or ""))
            if fr_file and fr_file not in allowed_files:
                return f"HEAD collection/import failed in untouched file `{fr_file}` ({exc_type})"
    return ""
