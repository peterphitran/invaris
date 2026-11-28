"""Pure AST import-graph and pytest conftest/path traversal helpers."""

from __future__ import annotations

import ast
import tomllib
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path

PYTEST_CONFIG_FILES = ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini")
_DEFAULT_SOURCE_ROOTS: tuple[tuple[str, ...], ...] = ((), ("src",), ("lib",), ("python",))


def _norm_root_parts(raw: str) -> tuple[str, ...] | None:
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned or cleaned == ".":
        return ()
    parts = tuple(p for p in cleaned.split("/") if p and p != ".")
    if any(p == ".." for p in parts):
        return None
    return parts


def _configured_source_roots(repo_root: Path) -> set[tuple[str, ...]]:
    roots: set[tuple[str, ...]] = set()
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return roots
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return roots

    tool = data.get("tool")
    if not isinstance(tool, dict):
        return roots

    def _add_path(val: object, *, use_parent: bool = False) -> None:
        if not isinstance(val, str):
            return
        parts = _norm_root_parts(val)
        if parts is None:
            return
        if use_parent:
            parts = parts[:-1]
        roots.add(parts)

    pytest_ini = (tool.get("pytest") or {}).get("ini_options")
    if isinstance(pytest_ini, dict):
        pypath = pytest_ini.get("pythonpath")
        if isinstance(pypath, str):
            for tok in pypath.split():
                _add_path(tok)
        elif isinstance(pypath, list):
            for tok in pypath:
                _add_path(tok)

    mypy_cfg = tool.get("mypy")
    if isinstance(mypy_cfg, dict):
        mpath = mypy_cfg.get("mypy_path")
        if isinstance(mpath, str):
            for tok in mpath.replace(":", ",").split(","):
                _add_path(tok)
        elif isinstance(mpath, list):
            for tok in mpath:
                _add_path(tok)

    pyright_cfg = tool.get("pyright")
    if isinstance(pyright_cfg, dict):
        ep = pyright_cfg.get("extraPaths")
        if isinstance(ep, list):
            for tok in ep:
                _add_path(tok)

    setuptools_cfg = tool.get("setuptools")
    if isinstance(setuptools_cfg, dict):
        pkg_dir = setuptools_cfg.get("package-dir")
        if isinstance(pkg_dir, dict):
            for val in pkg_dir.values():
                _add_path(val)

    hatch_pkgs = (
        ((tool.get("hatch") or {}).get("build") or {}).get("targets", {}).get("wheel", {})
    ).get("packages")
    if isinstance(hatch_pkgs, list):
        for pkg in hatch_pkgs:
            _add_path(pkg, use_parent=True)

    return roots


def detect_source_roots(
    repo_root: Path,
    py_files: Sequence[str],
) -> tuple[list[tuple[str, ...]], set[tuple[str, ...]]]:
    """Return `(source_roots_longest_first, package_dirs)` inferred from layout and config."""
    package_dirs: set[tuple[str, ...]] = set()
    for rel in py_files:
        p = Path(rel)
        if p.name in ("__init__.py", "__init__.pyi"):
            parent_parts = p.parent.parts
            if parent_parts and parent_parts != (".",):
                package_dirs.add(parent_parts)

    roots: set[tuple[str, ...]] = set(_DEFAULT_SOURCE_ROOTS)
    roots.update(_configured_source_roots(repo_root))
    for pkg in package_dirs:
        parent = pkg[:-1]
        if parent and parent not in package_dirs:
            roots.add(parent)

    return sorted(roots, key=lambda r: (-len(r), r)), package_dirs


def _module_names_for_file(
    rel_path: str,
    source_roots: Sequence[tuple[str, ...]] = _DEFAULT_SOURCE_ROOTS,
) -> list[str]:
    if not rel_path.endswith((".py", ".pyi")):
        return []
    parts = list(Path(rel_path).parts)
    if not parts:
        return []
    stem = Path(parts[-1]).stem
    mod_parts = parts[:-1] if stem == "__init__" else [*parts[:-1], stem]
    names: list[str] = []
    seen: set[str] = set()

    def _emit(mod: str) -> None:
        if mod and mod not in seen:
            seen.add(mod)
            names.append(mod)

    if mod_parts:
        _emit(".".join(mod_parts))
    for root_parts in source_roots:
        if (
            root_parts
            and len(mod_parts) > len(root_parts)
            and tuple(mod_parts[: len(root_parts)]) == root_parts
        ):
            _emit(".".join(mod_parts[len(root_parts) :]))
    if len(mod_parts) == 2 and mod_parts[0] == "tests":
        _emit(mod_parts[1])
    return names


def _package_prefix_for_file(
    rel_path: str,
    source_roots: Sequence[tuple[str, ...]] = _DEFAULT_SOURCE_ROOTS,
) -> list[str]:
    parts = list(Path(rel_path).parts)
    for root_parts in source_roots:
        if (
            root_parts
            and len(parts) > len(root_parts)
            and tuple(parts[: len(root_parts)]) == root_parts
        ):
            parts = parts[len(root_parts) :]
            break
    return parts[:-1]


def build_import_graph(
    repo_root: Path,
    repo_files: Sequence[str],
    *,
    extra_sources: Mapping[str, str] | None = None,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Return `(imports_of, importers_of)` maps of repo-relative `.py`/`.pyi` paths.

    `extra_sources` allows deleted modules (from `HEAD`) to participate in module resolution
    and reverse-importer edges so Gate 0 never misclassifies broken importers as pre-existing.
    """
    py_set = {f for f in repo_files if f.endswith((".py", ".pyi"))}
    if extra_sources:
        py_set.update(f for f in extra_sources if f.endswith((".py", ".pyi")))
    py_files = sorted(py_set)
    source_roots, _package_dirs = detect_source_roots(repo_root, py_files)

    module_to_files: dict[str, set[str]] = {}
    for rel in py_files:
        for mod in _module_names_for_file(rel, source_roots):
            module_to_files.setdefault(mod, set()).add(rel)

    imports_of: dict[str, set[str]] = {f: set() for f in py_files}
    importers_of: dict[str, set[str]] = {f: set() for f in py_files}

    def _resolve(dotted: str) -> set[str]:
        cur = dotted
        while cur:
            hits = module_to_files.get(cur)
            if hits:
                return hits
            if "." not in cur:
                break
            cur = cur.rsplit(".", 1)[0]
        return set()

    for rel in py_files:
        path = repo_root / rel
        source_text: str | None = None
        if path.is_file():
            try:
                source_text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
        elif extra_sources and rel in extra_sources:
            source_text = extra_sources[rel]
        if not source_text:
            continue
        try:
            tree = ast.parse(source_text, filename=rel)
        except SyntaxError:
            continue
        pkg = _package_prefix_for_file(rel, source_roots)
        targets: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for hit in _resolve(alias.name):
                        if hit != rel:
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
                    for hit in _resolve(base_mod):
                        if hit != rel:
                            targets.add(hit)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub = f"{base_mod}.{alias.name}" if base_mod else alias.name
                    for hit in _resolve(sub):
                        if hit != rel:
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
