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
    path: str
    status: str
    base_content: str | None
    working_content: str | None
    base_sha256: str | None
    working_sha256: str | None
    merge_parent_contents: tuple[str | None, ...] = ()

    @property
    def parent_contents(self) -> tuple[str | None, ...]:
        """Return the file at HEAD, then at each `MERGE_HEAD`; None where it does not exist."""
        return (self.base_content, *self.merge_parent_contents)


@dataclass
class Snapshot:
    repo_root: Path
    base_ref: str
    base_sha: str
    candidate_hash: str
    changes: list[FileChange] = field(default_factory=list)
    diff_bytes: int = 0
    diff_tokens_est: int = 0
    staged: bool = False
    source_repo_root: Path | None = None
    sitecustomize_dir: Path | None = None

    @property
    def changed_paths(self) -> list[str]:
        return [c.path for c in self.changes]

    @property
    def git_root(self) -> Path:
        return self.source_repo_root if self.source_repo_root is not None else self.repo_root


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


def _is_unborn_head(repo_root: Path) -> bool:
    """Return True if `repo_root` is a Git repo whose `HEAD` points to an unborn branch."""
    sym = _git(repo_root, "symbolic-ref", "--quiet", "HEAD", text=True)
    return sym.returncode == 0 and bool(sym.stdout.strip())


def _read_git_blob(repo_root: Path, rev: str, rel_path: str) -> tuple[str | None, str | None]:
    res = _git(repo_root, "show", f"{rev}:{rel_path}", text=False)
    if res.returncode != 0:
        return None, None
    raw: bytes = res.stdout
    digest = sha256_bytes(raw)
    try:
        return raw.decode("utf-8"), digest
    except UnicodeDecodeError:
        return None, digest


def _read_staged_blob(repo_root: Path, rel_path: str) -> tuple[str | None, str | None]:
    res = _git(repo_root, "show", f":0:{rel_path}", text=False)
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


def _parse_name_status_z(stdout: bytes) -> dict[str, str]:
    status_by_path: dict[str, str] = {}
    tokens = stdout.split(b"\x00")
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
    return status_by_path


def _resolve_base_commit(root: Path, base_ref: str) -> str:
    """Resolve `base_ref` to the commit the working tree is diffed against.

    `HEAD` pins to itself. Any other ref pins to its merge-base with `HEAD`; when no
    merge-base exists (unrelated or truncated history, or unborn `HEAD`) the ref's own commit
    is used. An unresolvable ref fails closed.
    """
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
    resolved = rev_lines[-1]
    if base_ref == "HEAD":
        return resolved
    head = _git(root, "rev-parse", "--verify", "HEAD^{commit}", text=True)
    head_sha = head.stdout.strip()
    if head.returncode != 0 or not head_sha:
        return resolved
    merge_base = _git(root, "merge-base", resolved, head_sha, text=True)
    fork_point = merge_base.stdout.strip().splitlines()[0] if merge_base.stdout.strip() else ""
    if merge_base.returncode != 0 or not fork_point:
        return resolved
    return fork_point


def capture_snapshot(
    repo_root: Path,
    base_ref: str = "HEAD",
    *,
    staged: bool = False,
) -> Snapshot:
    """Pin `base_sha` and SHA-256 hashes of modified files (working tree or staged index).

    A non-`HEAD` `base_ref` is pinned to `git merge-base <base_ref> HEAD` so a branch is
    verified against its fork point rather than the moved tip of the base branch.
    """
    root = repo_root.resolve()
    if base_ref.startswith("-"):
        raise SnapshotError(f"invalid base_ref {base_ref!r}: must not start with '-'")
    if staged and base_ref != "HEAD":
        raise SnapshotError(
            "--staged cannot be combined with a non-HEAD --base ref; "
            "staged verification compares the index against HEAD"
        )
    unborn_head = False
    if staged:
        top = _git(root, "rev-parse", "--show-toplevel", text=True)
        if top.returncode != 0:
            err = top.stderr.strip()
            raise SnapshotError(f"{root} is not inside a Git repository: {err}")
        rev = _git(root, "rev-parse", "--verify", f"{base_ref}^{{commit}}", text=True)
        if rev.returncode == 0 and rev.stdout.strip():
            base_sha = rev.stdout.strip().splitlines()[-1]
        elif base_ref == "HEAD" and _is_unborn_head(root):
            base_sha = ""
            unborn_head = True
        else:
            err = rev.stderr.strip()
            raise SnapshotError(f"cannot resolve base_ref {base_ref!r}: {err}")

        diff_args = ["diff", "--cached", "--name-status", "-z", "--no-renames"]
        if not unborn_head:
            diff_args.append(base_ref)
        diff_ns = _git(root, *diff_args, text=False)
        if diff_ns.returncode != 0:
            raise SnapshotError(
                f"git diff --cached failed: {diff_ns.stderr.decode('utf-8', 'replace').strip()}"
            )
        status_by_path = _parse_name_status_z(diff_ns.stdout)
    else:
        base_sha = _resolve_base_commit(root, base_ref)

        diff_ns = _git(root, "diff", "--name-status", "-z", "--no-renames", base_sha, text=False)
        if diff_ns.returncode != 0:
            raise SnapshotError(
                f"git diff failed: {diff_ns.stderr.decode('utf-8', 'replace').strip()}"
            )

        status_by_path = _parse_name_status_z(diff_ns.stdout)

        untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z", text=False)
        if untracked.returncode == 0:
            for path_b in untracked.stdout.split(b"\x00"):
                if not path_b:
                    continue
                rel = path_b.decode("utf-8", "replace").replace("\\", "/")
                if status_by_path.get(rel) == "D":
                    # Only the index dropped it (e.g. `git rm --cached`); the file is on disk.
                    status_by_path[rel] = "M"
                if is_runtime_artifact(rel) or rel in status_by_path:
                    continue
                status_by_path[rel] = "?"

    merging = merge_head_sha(root)
    changes: list[FileChange] = []
    cand = hashlib.sha256()
    cand.update(f"base:{base_sha}\n".encode())
    for rel in sorted(status_by_path):
        st = status_by_path[rel]
        if staged and st == "U":
            raise SnapshotError(f"cannot verify staged index with unmerged path: {rel}")
        if unborn_head or st in ("?", "A"):
            base_text, base_h = None, None
        else:
            base_text, base_h = _read_git_blob(root, base_sha, rel)
        if st == "D":
            work_text, work_h = None, None
        elif staged:
            work_text, work_h = _read_staged_blob(root, rel)
        else:
            work_text, work_h = _read_working_file(root / rel)
        changes.append(
            FileChange(
                path=rel,
                status=st,
                base_content=base_text,
                working_content=work_text,
                base_sha256=base_h,
                working_sha256=work_h,
                merge_parent_contents=(_read_git_blob(root, merging, rel)[0],) if merging else (),
            )
        )
        cand.update(f"{st}\0{rel}\0{work_h or 'DELETED'}\n".encode())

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
        staged=staged,
    )


def list_staged_files(repo_root: Path, *, worktree_root: Path | None = None) -> list[str]:
    """Return sorted POSIX relative paths of files present in the Git index."""
    root = repo_root.resolve()
    check_root = worktree_root.resolve() if worktree_root is not None else root
    paths: set[str] = set()
    res = _git(root, "ls-files", "--cached", "-z", text=False)
    if res.returncode == 0:
        for p_b in res.stdout.split(b"\x00"):
            if not p_b:
                continue
            rel = p_b.decode("utf-8", "replace").replace("\\", "/")
            if is_runtime_artifact(rel):
                continue
            if (check_root / rel).is_file():
                paths.add(rel)
    return sorted(paths)


def has_working_tree_conflicts(repo_root: Path) -> bool:
    """Return True if unstaged working-tree edits or non-runtime untracked files exist."""
    root = repo_root.resolve()
    diff_wt = _git(root, "diff", "--name-only", "-z", text=False)
    if diff_wt.returncode != 0:
        return True
    for p_b in diff_wt.stdout.split(b"\x00"):
        if not p_b:
            continue
        rel = p_b.decode("utf-8", "replace").replace("\\", "/")
        if not is_runtime_artifact(rel):
            return True

    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z", text=False)
    if untracked.returncode != 0:
        return True
    for p_b in untracked.stdout.split(b"\x00"):
        if not p_b:
            continue
        rel = p_b.decode("utf-8", "replace").replace("\\", "/")
        if not is_runtime_artifact(rel):
            return True
    return False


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


def merge_head_sha(repo_root: Path) -> str | None:
    """Return the commit being merged in while a merge is in progress, else None."""
    out = _git(repo_root, "rev-parse", "-q", "--verify", "MERGE_HEAD", text=True)
    sha = out.stdout.strip()
    return sha if out.returncode == 0 and sha else None


def _lines_not_in(parent: str | None, work_lines: list[str]) -> set[int]:
    if parent is None:
        return set(range(1, len(work_lines) + 1))
    sm = difflib.SequenceMatcher(None, parent.splitlines(), work_lines)
    changed: set[int] = set()
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag in ("insert", "replace"):
            changed.update(range(j1 + 1, j2 + 1))
    return changed


def changed_line_numbers(change: FileChange) -> set[int]:
    """Return 1-based line numbers of `change.working_content` that differ from every parent."""
    if change.working_content is None:
        return set()
    work_lines = change.working_content.splitlines()
    return set.intersection(
        *(_lines_not_in(parent, work_lines) for parent in change.parent_contents)
    )
