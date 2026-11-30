"""Architecture boundary, cycle-freedom, and `tach.toml` enforcement tests."""

from __future__ import annotations

import ast
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
PKG_ROOT = SRC_ROOT / "invaris"

LEAF_MODULES = frozenset(
    {
        "invaris",
        "invaris.artifacts",
        "invaris.ast_mutator",
        "invaris.paths",
        "invaris.primitives",
        "invaris.verdict",
        "invaris._plugins._worktree_isolate",
        "invaris._plugins.invaris_gate1_plugin",
    }
)


def _build_internal_import_graph() -> dict[str, set[str]]:
    """Build full module -> imported internal modules map (including lazy & TYPE_CHECKING)."""
    modules: dict[str, Path] = {}
    for py_file in sorted(PKG_ROOT.rglob("*.py")):
        rel = py_file.relative_to(SRC_ROOT).with_suffix("")
        mod = ".".join(rel.parts)
        if mod.endswith(".__init__"):
            mod = mod[:-9]
        modules[mod] = py_file

    graph: dict[str, set[str]] = {}
    for mod, py_file in modules.items():
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    if name in modules and name != mod:
                        deps.add(name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                base = node.module
                if base in modules and base != mod:
                    deps.add(base)
                for alias in node.names:
                    cand = f"{base}.{alias.name}"
                    if cand in modules and cand != mod:
                        deps.add(cand)
        graph[mod] = deps
    return graph


def test_zero_circular_imports_across_src_invaris() -> None:
    graph = _build_internal_import_graph()
    state: dict[str, int] = {}  # 0/absent=unvisited, 1=visiting, 2=done
    stack: list[str] = []
    cycles: list[list[str]] = []

    def dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(graph.get(node, ())):
            st = state.get(nxt, 0)
            if st == 1:
                idx = stack.index(nxt)
                cycles.append([*stack[idx:], nxt])
            elif st == 0:
                dfs(nxt)
        stack.pop()
        state[node] = 2

    for mod in sorted(graph):
        if state.get(mod, 0) == 0:
            dfs(mod)

    assert cycles == [], f"Circular imports detected: {cycles}"


def test_leaf_modules_have_zero_internal_imports() -> None:
    graph = _build_internal_import_graph()
    for leaf in sorted(LEAF_MODULES):
        assert leaf in graph, f"missing expected leaf module {leaf}"
        assert graph[leaf] == set(), f"leaf {leaf} has forbidden internal deps: {graph[leaf]}"


def test_evidence_and_cross_gate_isolation_invariants() -> None:
    graph = _build_internal_import_graph()

    # Evidence storage never imports evidence_query or the compat facade evidence_db.
    for mod, deps in graph.items():
        if mod == "invaris.evidence" or mod.startswith("invaris.evidence."):
            assert "invaris.evidence_query" not in deps, f"{mod} must not depend on evidence_query"
            assert "invaris.evidence_db" not in deps, f"{mod} must not depend on evidence_db"
    assert "invaris.evidence_db" not in graph["invaris.evidence_query"]

    # No sideways cross-gate imports among Gate 0, Gate 1, and Gate 2 internals.
    g0_deps = graph["invaris.gate0"]
    assert not any(
        d.startswith(("invaris.gate1", "invaris.gate2"))
        or d in {"invaris.adapters.pytest_cov", "invaris.base_probe", "invaris.mutator"}
        for d in g0_deps
    ), f"gate0 leaked into Gate 1/2: {g0_deps}"

    for mod, deps in graph.items():
        if mod.startswith("invaris.gate1."):
            assert not any(
                d == "invaris.gate0" or d.startswith("invaris.gate2") or d == "invaris.mutator"
                for d in deps
            ), f"{mod} leaked into Gate 0/2: {deps}"
        elif mod.startswith("invaris.gate2."):
            assert not any(
                d == "invaris.gate0"
                or d.startswith("invaris.gate1")
                or d in {"invaris.adapters.pytest_cov", "invaris.base_probe"}
                for d in deps
            ), f"{mod} leaked into Gate 0/1: {deps}"


def test_backward_compatible_facade_exports() -> None:
    import invaris.adapters.pytest_cov as pytest_cov_mod
    import invaris.base_probe as base_probe_mod
    import invaris.evidence_db as evidence_db_mod
    import invaris.evidence_query as evidence_query_mod
    import invaris.funnel as funnel_mod
    import invaris.mutator as mutator_mod
    from invaris.evidence.schema import EvidenceQueryError
    from invaris.evidence.store import EvidenceDB
    from invaris.gate1.selection import Gate1Result
    from invaris.gate2.planning import Gate2Result

    assert evidence_db_mod.EvidenceDB is EvidenceDB
    assert evidence_db_mod.EvidenceQueryError is EvidenceQueryError
    assert evidence_db_mod.query_evidence is evidence_query_mod.query_evidence
    assert pytest_cov_mod.Gate1Result is Gate1Result
    assert mutator_mod.Gate2Result is Gate2Result
    assert callable(base_probe_mod.run_gate1_base_probe)
    assert callable(base_probe_mod.classify_probe_paths)
    assert callable(funnel_mod.verify_patch)
    assert callable(funnel_mod._select_inline_findings)


def test_tach_check_exact_passes_when_installed() -> None:
    tach_bin = Path(sys.executable).parent / "tach"
    exe = str(tach_bin) if tach_bin.is_file() else shutil.which("tach")
    if not exe:
        pytest.skip("tach binary not installed in this environment")
    proc = subprocess.run(
        [exe, "check", "--exact"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"tach check failed:\n{proc.stdout}\n{proc.stderr}"
