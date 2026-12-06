"""Self-contained pytest plugin injected via PYTHONPATH + `-p invaris_gate1_plugin`.

Zero imports from `invaris` so it executes inside ANY target repository's Python environment.
Controlled by environment variables:
  - INVARIS_PYTEST_REPORT: path to write structured JSON session results.
  - INVARIS_COVERAGE_CONTEXT: when "1", switches coverage.py context to `item.nodeid` per test.
  - INVARIS_REPO_ROOT: repo root path for normalizing frame paths to repo-relative POSIX paths.
  - INVARIS_NODEIDS_FILE: optional path to newline-delimited selectors (file paths, bare
    class/function nodeids, or exact parametrized nodeids) filtered during collection.
"""

from __future__ import annotations

import importlib.util
import json
import os
from collections.abc import Generator
from pathlib import Path
from typing import Any

_STATE: dict[str, Any] = {
    "collected": [],
    "deselected_count": 0,
    "passed": [],
    "skipped": [],
    "failures": [],
    "exitstatus": None,
    "isolation_leaks": [],
}
_EXC_BY_KEY: dict[tuple[str, str], dict[str, Any]] = {}


def _load_isolate_module() -> Any:
    path = Path(__file__).resolve().with_name("_worktree_isolate.py")
    spec = importlib.util.spec_from_file_location("_worktree_isolate", path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_ISOLATE_MOD = _load_isolate_module()


def enforce_worktree_isolation() -> None:
    if _ISOLATE_MOD is not None:
        _ISOLATE_MOD.enforce_worktree_isolation()


def detect_isolation_leaks() -> list[str]:
    if _ISOLATE_MOD is None:
        return []
    return list(_ISOLATE_MOD.detect_isolation_leaks())


enforce_worktree_isolation()


def _rel_path(path_str: str) -> str:
    if not path_str:
        return ""
    repo_root = os.environ.get("INVARIS_REPO_ROOT", "")
    p = Path(path_str)
    if repo_root:
        try:
            root = Path(repo_root).resolve()
            resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
            return resolved.relative_to(root).as_posix()
        except (OSError, ValueError):
            pass
    return path_str.replace("\\", "/")


def _switch_coverage_context(ctx: str) -> None:
    if os.environ.get("INVARIS_COVERAGE_CONTEXT") != "1":
        return
    try:
        import coverage  # noqa: PLC0415

        cov = coverage.Coverage.current()
        if cov is not None:
            cov.switch_context(ctx)
    except (ImportError, AttributeError, RuntimeError):
        pass


def _extract_from_excinfo(excinfo: Any) -> dict[str, Any]:
    exc_type = getattr(getattr(excinfo, "type", None), "__name__", "Exception")
    try:
        exc_msg = str(excinfo.value).splitlines()[0][:240] if str(excinfo.value) else ""
    except Exception:  # noqa: BLE001
        exc_msg = ""
    frames: list[dict[str, Any]] = []
    tb = getattr(excinfo, "traceback", None)
    if tb is not None:
        for entry in tb:
            raw_path = str(getattr(entry, "path", ""))
            # pytest TracebackEntry.lineno is 0-based
            raw_ln = getattr(entry, "lineno", None)
            line_no = int(raw_ln) + 1 if isinstance(raw_ln, int) else None
            func_name = str(getattr(entry, "name", "") or "")
            frames.append(
                {
                    "file": _rel_path(raw_path),
                    "raw_path": raw_path,
                    "line": line_no,
                    "func": func_name,
                }
            )
    return {"exc_type": exc_type, "exc_message": exc_msg, "frames": frames}


def _extract_from_longrepr(longrepr: Any) -> dict[str, Any]:
    exc_type = "Error"
    exc_msg = ""
    frames: list[dict[str, Any]] = []
    crash = getattr(longrepr, "reprcrash", None)
    if crash is not None:
        msg = str(getattr(crash, "message", "") or "")
        if ":" in msg:
            head, _, tail = msg.partition(":")
            if head.strip().isidentifier():
                exc_type = head.strip()
                exc_msg = tail.strip()[:240]
            else:
                exc_msg = msg.strip()[:240]
        else:
            exc_msg = msg.strip()[:240]
        cpath = str(getattr(crash, "path", "") or "")
        cln = getattr(crash, "lineno", None)
        if cpath:
            frames.append(
                {
                    "file": _rel_path(cpath),
                    "raw_path": cpath,
                    "line": int(cln) if isinstance(cln, int) else None,
                    "func": "",
                }
            )
    tb = getattr(longrepr, "reprtraceback", None)
    entries = getattr(tb, "reprentries", None) if tb is not None else None
    if entries:
        tb_frames: list[dict[str, Any]] = []
        for entry in entries:
            floc = getattr(entry, "reprfileloc", None)
            if floc is None:
                continue
            fpath = str(getattr(floc, "path", "") or "")
            fln = getattr(floc, "lineno", None)
            tb_frames.append(
                {
                    "file": _rel_path(fpath),
                    "raw_path": fpath,
                    "line": int(fln) if isinstance(fln, int) else None,
                    "func": "",
                }
            )
        if tb_frames:
            frames = tb_frames
    if not exc_msg:
        text = longrepr if isinstance(longrepr, str) else str(longrepr or "")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        for raw_ln in reversed(lines):
            cand = raw_ln[1:].strip() if raw_ln.startswith("E ") else raw_ln
            if ":" in cand:
                head, _, tail = cand.partition(":")
                if head.strip().isidentifier():
                    exc_type = head.strip()
                    exc_msg = tail.strip()[:240]
                    break
        if not exc_msg and lines:
            last = lines[-1]
            cand = last[1:].strip() if last.startswith("E ") else last
            exc_msg = cand[:240]
    return {"exc_type": exc_type, "exc_message": exc_msg, "frames": frames}


def _load_target_selectors(path_str: str) -> tuple[set[str], set[str], set[str]]:
    """Parse `INVARIS_NODEIDS_FILE` into `(whole_files, exact_nodeids, bare_prefixes)`."""
    whole_files: set[str] = set()
    exact_nodeids: set[str] = set()
    bare_prefixes: set[str] = set()
    p = Path(path_str)
    if not p.is_file():
        return whole_files, exact_nodeids, bare_prefixes
    for raw_line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        sel = raw_line.strip().replace("\\", "/")
        if sel.startswith("./"):
            sel = sel[2:]
        if not sel:
            continue
        if "::" not in sel:
            whole_files.add(sel)
        else:
            exact_nodeids.add(sel)
            if "[" not in sel:
                bare_prefixes.add(sel)
    return whole_files, exact_nodeids, bare_prefixes


def _matches_selector(
    nodeid: str,
    whole_files: set[str],
    exact_nodeids: set[str],
    bare_prefixes: set[str],
) -> bool:
    nid = nodeid.replace("\\", "/")
    if nid.startswith("./"):
        nid = nid[2:]
    if nid in exact_nodeids:
        return True
    fpath = nid.split("::", 1)[0]
    if fpath in whole_files:
        return True
    if not bare_prefixes:
        return False
    base_no_param = nid.split("[", 1)[0]
    if base_no_param in bare_prefixes:
        return True
    parts = base_no_param.split("::")
    prefix = parts[0]
    for part in parts[1:-1]:
        prefix = f"{prefix}::{part}"
        if prefix in bare_prefixes:
            return True
    return False


def _repo_rel_nodeid(item: Any) -> str | None:
    """Return `item`'s nodeid rebased to `INVARIS_REPO_ROOT` when pytest shifts rootdir."""
    repo_root = os.environ.get("INVARIS_REPO_ROOT", "")
    if not repo_root:
        return None
    raw = str(item.nodeid).replace("\\", "/")
    if "::" not in raw:
        return None
    item_path = getattr(item, "path", None) or getattr(item, "fspath", None)
    if not item_path:
        return None
    try:
        root = Path(repo_root).resolve()
        p = Path(str(item_path))
        resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
        rel_file = resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        return None
    _, rest = raw.split("::", 1)
    return f"{rel_file}::{rest}"


def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    targets_file = os.environ.get("INVARIS_NODEIDS_FILE", "")
    if targets_file:
        whole_files, exact_nodeids, bare_prefixes = _load_target_selectors(targets_file)
        if whole_files or exact_nodeids or bare_prefixes:
            selected: list[Any] = []
            deselected: list[Any] = []
            for item in items:
                raw_nid = str(item.nodeid)
                repo_nid = _repo_rel_nodeid(item)
                if _matches_selector(raw_nid, whole_files, exact_nodeids, bare_prefixes) or (
                    repo_nid is not None
                    and _matches_selector(repo_nid, whole_files, exact_nodeids, bare_prefixes)
                ):
                    selected.append(item)
                else:
                    deselected.append(item)
            if deselected:
                items[:] = selected
                config.hook.pytest_deselected(items=deselected)
            _STATE["deselected_count"] = len(deselected)
    _STATE["collected"] = [str(item.nodeid) for item in items]


def pytest_runtest_setup(item: Any) -> None:
    _switch_coverage_context(str(item.nodeid))


def pytest_runtest_logfinish(nodeid: str, location: Any) -> None:
    _switch_coverage_context("")


try:
    import pytest as _pytest

    @_pytest.hookimpl(tryfirst=True)
    def pytest_load_initial_conftests(early_config: Any, parser: Any, args: Any) -> None:
        enforce_worktree_isolation()

    @_pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(item: Any, call: Any) -> Generator[None, Any, None]:
        outcome = yield
        rep = outcome.get_result()
        if call.excinfo is not None and rep.failed:
            _EXC_BY_KEY[(str(rep.nodeid), str(rep.when))] = _extract_from_excinfo(call.excinfo)
except ImportError:
    pass


def pytest_collectreport(report: Any) -> None:
    if report.failed:
        info = _extract_from_longrepr(report.longrepr)
        nodeid = str(getattr(report, "nodeid", "") or "")
        _STATE["failures"].append(
            {
                "nodeid": nodeid,
                "phase": "collect",
                "exc_type": info["exc_type"],
                "exc_message": info["exc_message"],
                "frames": info["frames"],
                "longrepr": str(getattr(report, "longreprtext", "") or report.longrepr)[:8000],
            }
        )


def pytest_runtest_logreport(report: Any) -> None:
    nodeid = str(report.nodeid)
    when = str(report.when)
    if report.failed:
        info = _EXC_BY_KEY.pop((nodeid, when), None) or _extract_from_longrepr(report.longrepr)
        _STATE["failures"].append(
            {
                "nodeid": nodeid,
                "phase": when,
                "exc_type": info["exc_type"],
                "exc_message": info["exc_message"],
                "frames": info["frames"],
                "longrepr": str(getattr(report, "longreprtext", "") or report.longrepr)[:8000],
            }
        )
    elif report.skipped:
        if nodeid not in _STATE["skipped"]:
            _STATE["skipped"].append(nodeid)
    elif report.passed and when == "call":
        if nodeid not in _STATE["passed"]:
            _STATE["passed"].append(nodeid)


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    _switch_coverage_context("")
    _STATE["exitstatus"] = int(exitstatus)
    _STATE["isolation_leaks"] = detect_isolation_leaks()
    report_path = os.environ.get("INVARIS_PYTEST_REPORT")
    if report_path:
        Path(report_path).write_text(json.dumps(_STATE, indent=1) + "\n", encoding="utf-8")
