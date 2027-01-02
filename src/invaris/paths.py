"""Zero-dependency repo-relative POSIX path normalization and prefix helpers."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

DEFAULT_DOT_ARTIFACT_PREFIXES: tuple[str, ...] = (".invaris", ".claude", ".cursor")


def strip_dot_slash(path: str) -> str:
    """Normalize separators to `/` and strip only literal leading `./` or `/` prefixes."""
    norm = path.replace("\\", "/")
    while norm.startswith("./") or norm.startswith("/"):
        norm = norm[2:] if norm.startswith("./") else norm[1:]
    return norm


def normalize_posix_path(raw: str, *, strip_leading_slash: bool = False) -> str:
    """Normalize separators to `/`, strip outer whitespace, and strip literal `./` prefixes."""
    norm = raw.replace("\\", "/").strip()
    if strip_leading_slash:
        while norm.startswith("./") or norm.startswith("/"):
            norm = norm[2:] if norm.startswith("./") else norm[1:]
    else:
        while norm.startswith("./"):
            norm = norm[2:]
    return norm


def literal_glob_prefix(pattern: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    segs = [s for s in normalize_posix_path(pattern).split("/") if s]
    prefix: list[str] = []
    for seg in segs:
        if any(ch in seg for ch in ("*", "?", "[")):
            break
        prefix.append(seg)
    return tuple(prefix), tuple(segs[len(prefix) :])


def to_repo_rel_posix(
    raw_path: str,
    repo_root: Path,
    *,
    strip_fallback_slash: bool = False,
) -> str:
    """Convert an absolute or relative path into a repo-relative POSIX string when inside root."""
    if not raw_path:
        return ""
    p = Path(raw_path)
    root = repo_root.resolve()
    try:
        resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
        return resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        if strip_fallback_slash:
            return strip_dot_slash(raw_path)
        return normalize_posix_path(raw_path)


def has_path_prefix(rel_path: str, prefix: str) -> bool:
    """Return True if `rel_path` equals or lies beneath `prefix` after POSIX normalization."""
    norm_path = strip_dot_slash(rel_path)
    norm_prefix = strip_dot_slash(prefix).rstrip("/")
    if not norm_prefix or norm_prefix == ".":
        return False
    return norm_path == norm_prefix or norm_path.startswith(f"{norm_prefix}/")


def matches_any_path_prefix(rel_path: str, prefixes: Sequence[str] | None) -> bool:
    """Return True if `prefixes` is empty/None or `rel_path` matches at least one prefix."""
    if not prefixes:
        return True
    return any(has_path_prefix(rel_path, p) for p in prefixes)


def is_under_any_dir(
    rel_path: str,
    dirs: Sequence[str],
    *,
    allow_root: bool = False,
) -> bool:
    """Return True if `rel_path` lies inside any directory in `dirs`."""
    norm_path = normalize_posix_path(rel_path)
    for d in dirs:
        norm_d = normalize_posix_path(d).rstrip("/")
        if not norm_d or norm_d == ".":
            if allow_root:
                return True
            continue
        if norm_path == norm_d or norm_path.startswith(f"{norm_d}/"):
            return True
    return False


def paths_overlap(a: str, b: str) -> bool:
    """Return True if normalized paths `a` and `b` are equal or one is an ancestor of the other."""
    na = strip_dot_slash(a).rstrip("/")
    nb = strip_dot_slash(b).rstrip("/")
    if not na or not nb:
        return False
    return na == nb or na.startswith(f"{nb}/") or nb.startswith(f"{na}/")


def is_dot_artifact_path(
    rel_path: str,
    prefixes: Sequence[str] = DEFAULT_DOT_ARTIFACT_PREFIXES,
) -> bool:
    """Return True if `rel_path` lies inside a dot-prefixed tool or metadata directory."""
    norm = strip_dot_slash(rel_path)
    for prefix in prefixes:
        clean = strip_dot_slash(prefix).rstrip("/")
        if clean and (norm == clean or norm.startswith(f"{clean}/")):
            return True
    return False


_PURE_DOC_SUFFIXES = frozenset({".md", ".rst", ".adoc"})
_PURE_DOC_NAMES = frozenset(
    {
        "LICENSE",
        "LICENSE.md",
        "LICENSE.txt",
        "COPYING",
        "NOTICE",
        "CHANGELOG",
        "CHANGELOG.md",
        "README",
        "README.md",
        "README.rst",
        "README.txt",
        ".gitignore",
        ".gitattributes",
        ".editorconfig",
        "AGENTS.md",
        "CLAUDE.md",
    }
)


def is_pure_doc_or_meta_file(rel_path: str) -> bool:
    norm = strip_dot_slash(rel_path)
    if is_dot_artifact_path(norm):
        return True
    p = Path(norm)
    if p.suffix.lower() in _PURE_DOC_SUFFIXES:
        return True
    if p.name in _PURE_DOC_NAMES:
        return True
    return norm.startswith("docs/") and p.suffix.lower() == ".txt"


_SUBMODULE_MODE = "160000"
_SYMLINK_MODE = "120000"


def second_paths(repo_root: Path) -> list[str]:
    """Tracked submodules and links to folders inside the repo, from Git's index.

    A submodule holds another project's code and tests. A link to an in-repo folder is a
    second path to files a tool already reaches, so tools that walk the repo skip both.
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
    found: list[str] = []
    for entry in listing.stdout.split("\0"):
        meta, _, rel = entry.partition("\t")
        mode = meta.split(" ", 1)[0]
        if not rel or mode not in (_SUBMODULE_MODE, _SYMLINK_MODE):
            continue
        if mode == _SYMLINK_MODE:
            target = (repo_root / rel).resolve()
            if not target.is_dir() or not target.is_relative_to(resolved_root):
                continue
        found.append(rel)
    return found
