"""Stdlib-only worktree import isolation for `sitecustomize.py` and `invaris_gate1_plugin.py`.

Prevents editable installs (`.pth` and PEP 660 `sys.meta_path` finders) from leaking candidate
working-tree modules into isolated `HEAD` worktree pytest runs.
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from typing import Any

_VENV_PATH_PARTS = frozenset({".venv", "venv", "site-packages", "dist-packages"})
_STDLIB_IMPORTER_MODS = frozenset({"_frozen_importlib", "_frozen_importlib_external"})
_SELF_MODULE_NAMES = frozenset({"sitecustomize", "_worktree_isolate", "invaris_gate1_plugin"})


def is_candidate_source_path(
    raw_path: str,
    cand_root: Path,
    wt_root: Path | None,
    plugin_dir: Path | None,
) -> bool:
    if not raw_path:
        return False
    try:
        resolved = Path(raw_path).resolve()
    except OSError:
        return False
    if wt_root is not None and resolved.is_relative_to(wt_root):
        return False
    if plugin_dir is not None and resolved.is_relative_to(plugin_dir):
        return False
    if not resolved.is_relative_to(cand_root):
        return False
    return not any(part in _VENV_PATH_PARTS for part in resolved.relative_to(cand_root).parts)


def _iter_path_strings(obj: Any, depth: int = 0) -> list[str]:
    if depth > 2 or obj is None:
        return []
    if isinstance(obj, Path):
        return [str(obj)]
    if isinstance(obj, str):
        return [obj] if (os.sep in obj or (os.altsep and os.altsep in obj)) else []
    if isinstance(obj, dict):
        out: list[str] = []
        for val in obj.values():
            out.extend(_iter_path_strings(val, depth + 1))
        return out
    if isinstance(obj, (list, tuple, set, frozenset)):
        out = []
        for item in obj:
            out.extend(_iter_path_strings(item, depth + 1))
        return out
    return []


def _finder_targets_candidate(
    finder: Any,
    cand_root: Path,
    wt_root: Path | None,
    plugin_dir: Path | None,
) -> bool:
    mod_name = str(getattr(finder, "__module__", "") or "")
    type_mod = str(getattr(type(finder), "__module__", "") or "")
    if mod_name in _STDLIB_IMPORTER_MODS or type_mod in _STDLIB_IMPORTER_MODS:
        return False
    values: list[Any] = []
    for owner in (finder, type(finder)):
        try:
            values.extend(vars(owner).values())
        except TypeError:
            pass
        slots = getattr(owner, "__slots__", ())
        if isinstance(slots, str):
            slots = (slots,)
        for slot in slots:
            val = getattr(finder, slot, None)
            if val is not None:
                values.append(val)
    for val in values:
        for cand_str in _iter_path_strings(val):
            if is_candidate_source_path(cand_str, cand_root, wt_root, plugin_dir):
                return True
    return False


def _isolation_roots() -> tuple[Path | None, Path | None, Path | None]:
    cand_env = os.environ.get("INVARIS_CANDIDATE_ROOT", "")
    if not cand_env:
        return None, None, None
    wt_env = os.environ.get("INVARIS_WORKTREE_ROOT", "")
    plugin_env = os.environ.get("INVARIS_PLUGIN_DIR", "")
    try:
        cand_root = Path(cand_env).resolve()
        wt_root = Path(wt_env).resolve() if wt_env else None
        plugin_dir = Path(plugin_env).resolve() if plugin_env else None
    except OSError:
        return None, None, None
    return cand_root, wt_root, plugin_dir


def _module_leak_path(
    mod: Any,
    cand_root: Path,
    wt_root: Path | None,
    plugin_dir: Path | None,
) -> str | None:
    mfile = getattr(mod, "__file__", None)
    if isinstance(mfile, str) and is_candidate_source_path(mfile, cand_root, wt_root, plugin_dir):
        return mfile
    mpath = getattr(mod, "__path__", None)
    if mpath is not None:
        try:
            paths = list(mpath)
        except TypeError:
            paths = []
        for p in paths:
            if isinstance(p, str) and is_candidate_source_path(p, cand_root, wt_root, plugin_dir):
                return p
    return None


def enforce_worktree_isolation() -> None:
    """Prune candidate-root `sys.path` entries and PEP 660 `sys.meta_path` editable finders."""
    cand_root, wt_root, plugin_dir = _isolation_roots()
    if cand_root is None:
        return

    pruned = [
        entry
        for entry in sys.path
        if not (entry and is_candidate_source_path(entry, cand_root, wt_root, plugin_dir))
    ]
    front: list[str] = []
    if wt_root is not None:
        if (wt_root / "src").is_dir():
            front.append(str(wt_root / "src"))
        front.append(str(wt_root))

    final_path: list[str] = []
    seen: set[str] = set()
    for entry in (*front, *pruned):
        if entry not in seen:
            seen.add(entry)
            final_path.append(entry)
    sys.path[:] = final_path

    sys.meta_path[:] = [
        finder
        for finder in sys.meta_path
        if not _finder_targets_candidate(finder, cand_root, wt_root, plugin_dir)
    ]

    for mod_name, mod in list(sys.modules.items()):
        if mod is None or mod_name in _SELF_MODULE_NAMES:
            continue
        if _module_leak_path(mod, cand_root, wt_root, plugin_dir) is not None:
            sys.modules.pop(mod_name, None)

    importlib.invalidate_caches()


def detect_isolation_leaks() -> list[str]:
    """Return sorted `module:path` entries for any loaded module resolving under candidate root."""
    cand_root, wt_root, plugin_dir = _isolation_roots()
    if cand_root is None:
        return []
    leaks: list[str] = []
    for mod_name, mod in list(sys.modules.items()):
        if mod is None or mod_name in _SELF_MODULE_NAMES:
            continue
        leak = _module_leak_path(mod, cand_root, wt_root, plugin_dir)
        if leak is not None:
            leaks.append(f"{mod_name}:{leak}")
    return sorted(leaks)


if __name__ == "sitecustomize":
    enforce_worktree_isolation()
