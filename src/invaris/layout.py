"""Repository layout discovery for workspaces, src layouts, and per-package test directories."""

from __future__ import annotations

import tomllib
from pathlib import Path

TEST_DIR_NAMES: tuple[str, ...] = ("tests", "testing", "test")


def read_pyproject(repo_root: Path) -> dict:
    """Parsed `pyproject.toml`, or `{}` when it is missing or unreadable."""
    path = repo_root / "pyproject.toml"
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def toml_table(data: object, *keys: str) -> dict:
    """The table at `keys`, or `{}` when any level is missing or not a table."""
    cur = data
    for key in keys:
        if not isinstance(cur, dict):
            return {}
        cur = cur.get(key)
    return cur if isinstance(cur, dict) else {}


def _clean_rel(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    parts = [p for p in raw.replace("\\", "/").strip().split("/") if p and p != "."]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


def _str_items(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str)]
    return []


def _glob_dirs(repo_root: Path, pattern: str) -> list[str]:
    cleaned = _clean_rel(pattern.rstrip("/"))
    if cleaned is None:
        return []
    try:
        hits = sorted(repo_root.glob(cleaned))
    except (OSError, ValueError, NotImplementedError):
        return []
    out: list[str] = []
    for hit in hits:
        if not hit.is_dir():
            continue
        try:
            out.append(hit.relative_to(repo_root).as_posix())
        except ValueError:
            continue
    return out


def workspace_member_dirs(repo_root: Path) -> list[str]:
    """Return repo-relative uv workspace member directories that carry their own pyproject."""
    uv_ws = toml_table(read_pyproject(repo_root), "tool", "uv", "workspace")
    excluded: set[str] = set()
    for pattern in _str_items(uv_ws.get("exclude")):
        excluded.update(_glob_dirs(repo_root, pattern))
    members: list[str] = []
    for pattern in _str_items(uv_ws.get("members")):
        for rel in _glob_dirs(repo_root, pattern):
            if rel in excluded or rel in members:
                continue
            if (repo_root / rel / "pyproject.toml").is_file():
                members.append(rel)
    return members


def _configured_package_roots(data: dict) -> list[str]:
    roots: list[object] = []
    poetry_pkgs = toml_table(data, "tool", "poetry").get("packages")
    if isinstance(poetry_pkgs, list):
        for entry in poetry_pkgs:
            if isinstance(entry, dict):
                roots.append(entry.get("from"))
    pdm_dir = toml_table(data, "tool", "pdm", "build").get("package-dir")
    roots.append(pdm_dir)
    find_cfg = toml_table(data, "tool", "setuptools", "packages", "find")
    roots.extend(_str_items(find_cfg.get("where")))
    return [r for r in (_clean_rel(x) for x in roots) if r is not None]


def import_path_dirs(repo_root: Path) -> list[str]:
    """Return repo-relative directories (never the root itself) to expose on `PYTHONPATH`.

    Order is stable: top-level `src`, configured Poetry/PDM/setuptools package roots, then each
    uv workspace member's `src` (or the member directory itself for flat members).
    """
    data = read_pyproject(repo_root)
    candidates: list[str] = ["src", *_configured_package_roots(data)]
    for member in workspace_member_dirs(repo_root):
        member_src = f"{member}/src"
        candidates.append(member_src if (repo_root / member_src).is_dir() else member)
    out: list[str] = []
    for rel in candidates:
        if rel not in out and (repo_root / rel).is_dir():
            out.append(rel)
    return out


def member_test_dirs(repo_root: Path) -> list[str]:
    """Return repo-relative `tests`-style directories that live inside workspace members."""
    out: list[str] = []
    for member in workspace_member_dirs(repo_root):
        for name in TEST_DIR_NAMES:
            rel = f"{member}/{name}"
            if (repo_root / rel).is_dir():
                out.append(rel)
                break
    return out
