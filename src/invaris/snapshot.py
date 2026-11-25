"""Git working-tree snapshotter and content-addressed closure hashing for Invaris v1."""

from __future__ import annotations

import difflib
import hashlib
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from invaris.contract import matches_any_glob

RUNTIME_IGNORE_GLOBS = (
    ".invaris/evidence.db",
    ".invaris/evidence.db-*",
    ".invaris/runs/**",
    ".mypy_cache/**",
    ".ruff_cache/**",
    ".pytest_cache/**",
    ".coverage",
    ".coverage.*",
    "**/__pycache__/**",
    "**/*.pyc",
    "**/*.pyo",
)


class SnapshotError(RuntimeError):
    """Raised when the target directory is not a valid Git repo or base_ref cannot be resolved."""


def is_runtime_artifact(rel_path: str) -> bool:
    return matches_any_glob(rel_path, RUNTIME_IGNORE_GLOBS)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class FileChange:
    path: str  # POSIX relative path
    status: str  # M | A | D | T | ?
    base_content: str | None
    working_content: str | None
    base_sha256: str | None
    working_sha256: str | None


@dataclass
class Snapshot:
    repo_root: Path
    base_ref: str
    base_sha: str
    candidate_hash: str  # "sha256:<hex>"
    changes: list[FileChange] = field(default_factory=list)
    diff_bytes: int = 0
    diff_tokens_est: int = 0

    @property
    def changed_paths(self) -> list[str]:
        return [c.path for c in self.changes]


def _git(repo_root: Path, *args: str, text: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=text,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
    except FileNotFoundError as exc:
        raise SnapshotError("git binary not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise SnapshotError(f"git {' '.join(args[:2])} timed out") from exc


def _read_git_blob(repo_root: Path, base_ref: str, rel_path: str) -> tuple[str | None, str | None]:
    res = _git(repo_root, "show", f"{base_ref}:{rel_path}", text=False)
    if res.returncode != 0:
        return None, None
    raw: bytes = res.stdout
    digest = sha256_bytes(raw)
    try:
        return raw.decode("utf-8"), digest
    except UnicodeDecodeError:
        return None, digest


def _read_working_file(path: Path) -> tuple[str | None, str | None]:
    if not path.is_file():
        return None, None
    raw = path.read_bytes()
    digest = sha256_bytes(raw)
    try:
        return raw.decode("utf-8"), digest
    except UnicodeDecodeError:
        return None, digest


def capture_snapshot(repo_root: Path, base_ref: str = "HEAD") -> Snapshot:
    """Pin `base_sha` and SHA-256 hashes of all modified and relevant untracked files."""
    root = repo_root.resolve()
    rev = _git(
        root, "rev-parse", "--show-toplevel", "--verify", f"{base_ref}^{{commit}}", text=True
    )
    if rev.returncode != 0:
        err = rev.stderr.strip()
        if "not a git repository" in err.lower():
            raise SnapshotError(f"{root} is not inside a Git repository: {err}")
        raise SnapshotError(f"cannot resolve base_ref {base_ref!r}: {err}")
    rev_lines = [ln.strip() for ln in rev.stdout.splitlines() if ln.strip()]
    if len(rev_lines) < 2:
        raise SnapshotError(
            f"cannot resolve base_ref {base_ref!r}: unexpected git rev-parse output"
        )
    base_sha = rev_lines[-1]

    # Tracked changes (staged + unstaged) relative to base_ref
    diff_ns = _git(root, "diff", "--name-status", "-z", "--no-renames", base_ref, text=False)
    if diff_ns.returncode != 0:
        raise SnapshotError(f"git diff failed: {diff_ns.stderr.decode('utf-8', 'replace').strip()}")

    status_by_path: dict[str, str] = {}
    tokens = diff_ns.stdout.split(b"\x00")
    i = 0
    while i + 1 < len(tokens):
        st_b, path_b = tokens[i], tokens[i + 1]
        i += 2
        if not st_b or not path_b:
            continue
        rel = path_b.decode("utf-8", "replace").replace("\\", "/")
        if is_runtime_artifact(rel):
            continue
        status_by_path[rel] = st_b.decode("utf-8", "replace")[:1]

    # Untracked, non-ignored files
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z", text=False)
    if untracked.returncode == 0:
        for path_b in untracked.stdout.split(b"\x00"):
            if not path_b:
                continue
            rel = path_b.decode("utf-8", "replace").replace("\\", "/")
            if is_runtime_artifact(rel) or rel in status_by_path:
                continue
            status_by_path[rel] = "?"

    changes: list[FileChange] = []
    cand = hashlib.sha256()
    cand.update(f"base:{base_sha}\n".encode())
    for rel in sorted(status_by_path):
        st = status_by_path[rel]
        base_text, base_h = _read_git_blob(root, base_ref, rel) if st != "?" else (None, None)
        work_text, work_h = _read_working_file(root / rel) if st != "D" else (None, None)
        changes.append(
            FileChange(
                path=rel,
                status=st,
                base_content=base_text,
                working_content=work_text,
                base_sha256=base_h,
                working_sha256=work_h,
            )
        )
        cand.update(f"{st}\0{rel}\0{work_h or 'DELETED'}\n".encode())

    # Estimate diff size directly from in-memory changes (avoids an extra `git diff` subprocess).
    diff_bytes = 0
    for ch in changes:
        if ch.working_content is not None and ch.base_content is not None:
            diff_bytes += abs(
                len(ch.working_content.encode("utf-8")) - len(ch.base_content.encode("utf-8"))
            )
        elif ch.working_content is not None:
            diff_bytes += len(ch.working_content.encode("utf-8"))
        elif ch.base_content is not None:
            diff_bytes += len(ch.base_content.encode("utf-8"))
    diff_tokens_est = (diff_bytes + 3) // 4 if diff_bytes > 0 else 0

    return Snapshot(
        repo_root=root,
        base_ref=base_ref,
        base_sha=base_sha,
        candidate_hash=f"sha256:{cand.hexdigest()}",
        changes=changes,
        diff_bytes=diff_bytes,
        diff_tokens_est=diff_tokens_est,
    )


def list_repo_files(repo_root: Path) -> list[str]:
    """Return sorted POSIX relative paths of all existing tracked + non-ignored untracked files."""
    root = repo_root.resolve()
    paths: set[str] = set()
    res = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", text=False)
    if res.returncode == 0:
        for p_b in res.stdout.split(b"\x00"):
            if not p_b:
                continue
            rel = p_b.decode("utf-8", "replace").replace("\\", "/")
            if is_runtime_artifact(rel):
                continue
            if (root / rel).is_file():
                paths.add(rel)
    return sorted(paths)


def compute_closure_hash(
    repo_root: Path,
    rel_paths: Sequence[str],
    extra_tokens: Sequence[str] = (),
) -> str:
    """Content-addressed SHA-256 hash over a set of file contents plus extra metadata tokens."""
    h = hashlib.sha256()
    for tok in extra_tokens:
        h.update(f"tok:{tok}\0".encode())
    for rel in sorted(set(rel_paths)):
        digest = sha256_file(repo_root / rel)
        h.update(f"file:{rel}\0{digest or 'MISSING'}\n".encode())
    return h.hexdigest()


def python_and_config_files(repo_root: Path, config_names: Sequence[str]) -> list[str]:
    """Select all Python source files plus relevant config files for static-tool closure hashing."""
    cfg_set = set(config_names)
    selected: list[str] = []
    for rel in list_repo_files(repo_root):
        if rel.endswith((".py", ".pyi")) or rel in cfg_set or Path(rel).name in cfg_set:
            selected.append(rel)
    return selected


def changed_line_numbers(change: FileChange) -> set[int]:
    """Return 1-based line numbers added or modified in `change.working_content`."""
    if change.working_content is None:
        return set()
    work_lines = change.working_content.splitlines()
    if change.base_content is None:
        return set(range(1, len(work_lines) + 1))
    base_lines = change.base_content.splitlines()
    changed: set[int] = set()
    sm = difflib.SequenceMatcher(None, base_lines, work_lines)
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag in ("insert", "replace"):
            changed.update(range(j1 + 1, j2 + 1))
    return changed
