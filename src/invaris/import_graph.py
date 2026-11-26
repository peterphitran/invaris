"""Pure AST import-graph and pytest conftest/path traversal helpers."""

from __future__ import annotations

import ast
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path

PYTEST_CONFIG_FILES = ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini")


def _module_names_for_file(rel_path: str) -> list[str]:
    if not rel_path.endswith(".py"):
        return []
    parts = list(Path(rel_path).parts)
    if not parts:
        return []
    stem = Path(parts[-1]).stem
    mod_parts = parts[:-1] if stem == "__init__" else [*parts[:-1], stem]
    names: list[str] = []
    if mod_parts:
        names.append(".".join(mod_parts))
    if len(mod_parts) >= 2 and mod_parts[0] == "src":
        names.append(".".join(mod_parts[1:]))
    if len(mod_parts) == 2 and mod_parts[0] == "tests":
        names.append(mod_parts[1])
    return names


def _package_prefix_for_file(rel_path: str) -> list[str]:
    parts = list(Path(rel_path).parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    return parts[:-1]


def build_import_graph(
    repo_root: Path,
    repo_files: Sequence[str],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Return `(imports_of, importers_of)` maps of repo-relative `.py` paths."""
    py_files = [f for f in repo_files if f.endswith(".py")]
    module_to_file: dict[str, str] = {}
    for rel in py_files:
        for mod in _module_names_for_file(rel):
            module_to_file.setdefault(mod, rel)

    imports_of: dict[str, set[str]] = {f: set() for f in py_files}
    importers_of: dict[str, set[str]] = {f: set() for f in py_files}

    def _resolve(dotted: str) -> str | None:
        cur = dotted
        while cur:
            if cur in module_to_file:
                return module_to_file[cur]
            if "." not in cur:
                break
            cur = cur.rsplit(".", 1)[0]
        return None

    for rel in py_files:
        path = repo_root / rel
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        pkg = _package_prefix_for_file(rel)
        targets: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    hit = _resolve(alias.name)
                    if hit and hit != rel:
                        targets.add(hit)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    up = node.level - 1
                    base_parts = (
                        pkg[: len(pkg) - up]
                        if up and up <= len(pkg)
                        else (list(pkg) if not up else [])
                    )
                    if node.module:
                        base_parts.extend(node.module.split("."))
                else:
                    base_parts = node.module.split(".") if node.module else []
                base_mod = ".".join(base_parts)
                if base_mod:
                    hit = _resolve(base_mod)
                    if hit and hit != rel:
                        targets.add(hit)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub = f"{base_mod}.{alias.name}" if base_mod else alias.name
                    hit = _resolve(sub)
                    if hit and hit != rel:
                        targets.add(hit)
        imports_of[rel] = targets
        for tgt in targets:
            importers_of.setdefault(tgt, set()).add(rel)

    return imports_of, importers_of


def bfs(seeds: Sequence[str], adj: Mapping[str, set[str]]) -> set[str]:
    """Return all nodes reachable from `seeds` through adjacency map `adj`."""
    visited = set(seeds)
    q = deque(visited)
    while q:
        cur = q.popleft()
        for nxt in adj.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                q.append(nxt)
    return visited


def conftest_chain(test_file: str, all_repo_files: set[str]) -> list[str]:
    """Return sorted repo-relative `conftest.py` files applicable to `test_file`."""
    p = Path(test_file).parent
    found: list[str] = []
    while True:
        cand = "conftest.py" if str(p) in ("", ".") else f"{p.as_posix()}/conftest.py"
        if cand in all_repo_files:
            found.append(cand)
        if str(p) in ("", "."):
            break
        p = p.parent
    return sorted(found)


def under_any_dir(rel_path: str, dirs: Sequence[str]) -> bool:
    """Return True if `rel_path` lies inside any directory in `dirs`."""
    return any(d in ("", ".") or rel_path == d or rel_path.startswith(f"{d}/") for d in dirs)
