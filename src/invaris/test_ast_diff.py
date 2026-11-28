"""Semantic AST diffing for selecting modified pytest targets when nodeid diffs are empty."""

from __future__ import annotations

import ast
import copy
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from invaris.snapshot import FileChange


def _norm_posix(raw: str) -> str:
    norm = raw.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm.removeprefix("./")
    return norm


def _strip_docstring_from_body(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


class _SemanticNormalizer(ast.NodeTransformer):
    def _clean_suite(
        self, node: ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        node.body = _strip_docstring_from_body(node.body)

    def visit_Module(self, node: ast.Module) -> ast.AST:
        self._clean_suite(node)
        return self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        self._clean_suite(node)
        return self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        self._clean_suite(node)
        node.returns = None
        return self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        self._clean_suite(node)
        node.returns = None
        return self.generic_visit(node)

    def visit_arg(self, node: ast.arg) -> ast.AST:
        node.annotation = None
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST | None:
        if node.value is None:
            return None
        val = self.visit(node.value)
        tgt = self.visit(node.target)
        return ast.Assign(targets=[tgt], value=val)


def _normalized_ast(source: str, filename: str) -> ast.Module | None:
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return None
    cleaned = _SemanticNormalizer().visit(copy.deepcopy(tree))
    return cleaned if isinstance(cleaned, ast.Module) else None


def _call_tail_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        return _call_tail_name(node.func)
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _fixture_info(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[bool, bool, str | None]:
    is_fixture = False
    is_autouse = False
    alias: str | None = None
    for dec in fn.decorator_list:
        if _call_tail_name(dec) != "fixture":
            continue
        is_fixture = True
        if isinstance(dec, ast.Call):
            for kw in dec.keywords:
                if (
                    kw.arg == "autouse"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                ):
                    is_autouse = True
                elif (
                    kw.arg == "name"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                    and kw.value.value
                ):
                    alias = kw.value.value
    return is_fixture, is_autouse, alias


def _module_level_triggers(tree: ast.Module) -> tuple[list[str], list[str], dict[str, str]]:
    imports: list[str] = []
    pytestmarks: list[str] = []
    autouse_fixtures: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(ast.dump(node, include_attributes=False))
        elif isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if "pytestmark" in targets:
                pytestmarks.append(ast.dump(node, include_attributes=False))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _is_fx, is_auto, _alias = _fixture_info(node)
            if is_auto:
                autouse_fixtures[node.name] = ast.dump(node, include_attributes=False)
    return imports, pytestmarks, autouse_fixtures


def _collect_test_functions(
    tree: ast.Module,
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    found: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    def _visit(body: Sequence[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                _visit(node.body, f"{prefix}{node.name}::")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test_"):
                    found[f"{prefix}{node.name}"] = node

    _visit(tree.body, "")
    return found


def _collect_class_non_test_dumps(tree: ast.Module) -> dict[str, list[str]]:
    dumps: dict[str, list[str]] = {}

    def _visit(body: Sequence[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                qname = f"{prefix}{node.name}"
                parts = [
                    *(ast.dump(b, include_attributes=False) for b in node.bases),
                    *(ast.dump(kw, include_attributes=False) for kw in node.keywords),
                    *(ast.dump(d, include_attributes=False) for d in node.decorator_list),
                ]
                for stmt in node.body:
                    if isinstance(stmt, ast.ClassDef):
                        continue
                    if isinstance(
                        stmt, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ) and stmt.name.startswith("test_"):
                        continue
                    parts.append(ast.dump(stmt, include_attributes=False))
                dumps[qname] = parts
                _visit(node.body, f"{qname}::")

    _visit(tree.body, "")
    return dumps


def _node_referenced_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            names.add(arg.arg)
        if node.args.vararg is not None:
            names.add(node.args.vararg.arg)
        if node.args.kwarg is not None:
            names.add(node.args.kwarg.arg)
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            names.add(sub.id)
    return names


def _collect_top_level_symbols(
    tree: ast.Module,
) -> tuple[dict[str, list[str]], dict[str, set[str]]]:
    sym_dumps: dict[str, list[str]] = {}
    sym_refs: dict[str, set[str]] = {}

    def _record(name: str, node: ast.AST) -> None:
        sym_dumps.setdefault(name, []).append(ast.dump(node, include_attributes=False))
        sym_refs.setdefault(name, set()).update(_node_referenced_names(node))

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("test_"):
                _record(node.name, node)
                _is_fx, _auto, alias = _fixture_info(node)
                if alias and alias != node.name:
                    _record(alias, node)
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("Test"):
            _record(node.name, node)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                for sub in ast.walk(tgt):
                    if isinstance(sub, ast.Name):
                        _record(sub.id, node)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            _record(node.target.id, node)
    return sym_dumps, sym_refs


def _matches_nodeid_prefix(nodeid: str, prefixes: set[str]) -> bool:
    base = _norm_posix(nodeid).split("[", 1)[0]
    if base in prefixes:
        return True
    parts = base.split("::")
    cur = parts[0]
    for part in parts[1:-1]:
        cur = f"{cur}::{part}"
        if cur in prefixes:
            return True
    return False


def find_modified_test_nodeids(
    changes_by_path: Mapping[str, FileChange],
    changed_test_paths: Sequence[str],
    candidate_nodeids: Sequence[str],
) -> list[str]:
    """AST-diff `HEAD` vs candidate on `changed_test_paths` to find modified test nodeids."""
    modified_prefixes: set[str] = set()
    whole_file_paths: set[str] = set()

    for rel in changed_test_paths:
        ch = changes_by_path.get(rel)
        if ch is None or ch.working_content is None:
            continue
        if ch.base_content is None:
            whole_file_paths.add(rel)
            continue

        base_tree = _normalized_ast(ch.base_content, rel)
        work_tree = _normalized_ast(ch.working_content, rel)
        if base_tree is None or work_tree is None:
            whole_file_paths.add(rel)
            continue

        if _module_level_triggers(base_tree) != _module_level_triggers(work_tree):
            whole_file_paths.add(rel)
            continue

        base_fns = _collect_test_functions(base_tree)
        work_fns = _collect_test_functions(work_tree)
        for qname, wfn in work_fns.items():
            bfn = base_fns.get(qname)
            if bfn is None or ast.dump(bfn, include_attributes=False) != ast.dump(
                wfn, include_attributes=False
            ):
                modified_prefixes.add(f"{rel}::{qname}")

        base_cls = _collect_class_non_test_dumps(base_tree)
        work_cls = _collect_class_non_test_dumps(work_tree)
        for cls_q, w_parts in work_cls.items():
            if base_cls.get(cls_q) != w_parts:
                modified_prefixes.add(f"{rel}::{cls_q}")

        base_top, _base_refs = _collect_top_level_symbols(base_tree)
        work_top, work_refs = _collect_top_level_symbols(work_tree)
        dirty_syms = {
            sym for sym in (set(base_top) | set(work_top)) if base_top.get(sym) != work_top.get(sym)
        }
        if dirty_syms:
            changed = True
            while changed:
                changed = False
                for sym, refs in work_refs.items():
                    if sym not in dirty_syms and (refs & dirty_syms):
                        dirty_syms.add(sym)
                        changed = True
            for qname, wfn in work_fns.items():
                if _node_referenced_names(wfn) & dirty_syms:
                    modified_prefixes.add(f"{rel}::{qname}")

    if not modified_prefixes and not whole_file_paths:
        return []

    selected: list[str] = []
    for raw_nid in candidate_nodeids:
        nid = _norm_posix(raw_nid)
        if not nid:
            continue
        fpath = nid.split("::", 1)[0]
        if fpath in whole_file_paths or _matches_nodeid_prefix(nid, modified_prefixes):
            selected.append(nid)
    return sorted(set(selected))


# ---------------------------------------------------------------------------
# Gate 2 Tier-2 fail-closed AST fingerprinting for killing test files/nodes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TestFileAstFingerprint:
    """Fail-closed AST hashes for a test module's shared preamble and individual test nodes."""

    module_preamble_hash: str
    node_ast_hashes: dict[str, str]


def _sha256_parts(parts: Sequence[str]) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


def _is_docstring_stmt(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _is_plain_test_func(stmt: ast.stmt) -> bool:
    if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    if not stmt.name.startswith("test_"):
        return False
    is_fx, _is_auto, _alias = _fixture_info(stmt)
    return not is_fx


def _is_pure_test_class(node: ast.ClassDef) -> bool:
    """True when `node` is a `Test*` class with no bases/keywords/decorators/non-test body."""
    if not node.name.startswith("Test"):
        return False
    if node.bases or node.keywords or node.decorator_list:
        return False
    for stmt in node.body:
        if _is_docstring_stmt(stmt) or isinstance(stmt, ast.Pass):
            continue
        if _is_plain_test_func(stmt):
            continue
        if isinstance(stmt, ast.ClassDef) and _is_pure_test_class(stmt):
            continue
        return False
    return True


def _class_non_test_parts(node: ast.ClassDef, qname: str) -> list[str]:
    """Return exact AST dumps of a `Test*` class's header and non-test statements."""
    parts: list[str] = [
        f"class:{qname}",
        *(ast.dump(b, include_attributes=False) for b in node.bases),
        *(ast.dump(kw, include_attributes=False) for kw in node.keywords),
        *(ast.dump(d, include_attributes=False) for d in node.decorator_list),
    ]
    for stmt in node.body:
        if _is_docstring_stmt(stmt) or isinstance(stmt, ast.Pass):
            continue
        if _is_plain_test_func(stmt):
            continue
        if isinstance(stmt, ast.ClassDef) and stmt.name.startswith("Test"):
            if not _is_pure_test_class(stmt):
                parts.extend(_class_non_test_parts(stmt, f"{qname}::{stmt.name}"))
            continue
        parts.append(ast.dump(stmt, include_attributes=False))
    return parts


def compute_test_file_ast_fingerprint(
    source: str,
    rel_path: str,
) -> TestFileAstFingerprint | None:
    """Compute fail-closed preamble and per-node AST hashes for Gate 2 Tier-2 caching.

    Uses exact `ast.dump(..., include_attributes=False)` without stripping assertions,
    annotations, or bodies so whitespace/formatting/line-number shifts match while any
    semantic change to preamble, fixtures, helpers, decorators, or test body invalidates.
    """
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        return None

    preamble_parts: list[str] = ["v1:preamble"]
    top_test_funcs: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    top_test_classes: dict[str, list[ast.ClassDef]] = {}

    for stmt in tree.body:
        if _is_plain_test_func(stmt):
            assert isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            top_test_funcs.setdefault(stmt.name, []).append(stmt)
            continue
        if isinstance(stmt, ast.ClassDef) and stmt.name.startswith("Test"):
            top_test_classes.setdefault(stmt.name, []).append(stmt)
            if not _is_pure_test_class(stmt):
                preamble_parts.extend(_class_non_test_parts(stmt, stmt.name))
            continue
        preamble_parts.append(ast.dump(stmt, include_attributes=False))

    module_preamble_hash = _sha256_parts(preamble_parts)

    # Collect all callable test/method definitions with enclosing class headers.
    # Duplicate qualified names (e.g., shadowing `def test_x` later in scope) fail closed.
    entries: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef, list[str], set[str]]] = []
    qname_counts: dict[str, int] = {}

    def _walk_scope(
        body: Sequence[ast.stmt],
        prefix: str,
        enclosing_parts: list[str],
        enclosing_classes: set[str],
    ) -> None:
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                cls_q = f"{prefix}{stmt.name}"
                cls_parts = [*enclosing_parts, *_class_non_test_parts(stmt, cls_q)]
                _walk_scope(
                    stmt.body,
                    f"{cls_q}::",
                    cls_parts,
                    enclosing_classes | {stmt.name},
                )
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qname = f"{prefix}{stmt.name}"
                qname_counts[qname] = qname_counts.get(qname, 0) + 1
                entries.append((qname, stmt, enclosing_parts, enclosing_classes))

    _walk_scope(tree.body, "", [], set())

    node_ast_hashes: dict[str, str] = {}
    for qname, fn_node, enclosing_parts, enclosing_classes in entries:
        if qname_counts.get(qname, 0) != 1:
            # Shadowed duplicate definition -> fail closed (omit from Tier-2 map).
            continue
        refs = _node_referenced_names(fn_node)
        cross_parts: list[str] = []
        # If this test references another top-level test_* function or Test* class,
        # bind that target's full AST so editing it also invalidates this node.
        for ref_name in sorted(refs):
            if ref_name in top_test_funcs and (qname != ref_name):
                for target_fn in top_test_funcs[ref_name]:
                    cross_parts.append(
                        f"ref_fn:{ref_name}:{ast.dump(target_fn, include_attributes=False)}"
                    )
            if ref_name in top_test_classes and ref_name not in enclosing_classes:
                for target_cls in top_test_classes[ref_name]:
                    cross_parts.append(
                        f"ref_cls:{ref_name}:{ast.dump(target_cls, include_attributes=False)}"
                    )
        node_parts = [
            "v1:node",
            qname,
            *enclosing_parts,
            ast.dump(fn_node, include_attributes=False),
            *cross_parts,
        ]
        node_ast_hashes[qname] = _sha256_parts(node_parts)

    return TestFileAstFingerprint(
        module_preamble_hash=module_preamble_hash,
        node_ast_hashes=node_ast_hashes,
    )


def extract_nodeid_ast_hash(
    fingerprint: TestFileAstFingerprint | None,
    killing_test_file: str,
    killing_nodeid: str | None,
) -> str | None:
    """Resolve `killing_nodeid` inside `killing_test_file` to its AST hash, or None."""
    if fingerprint is None or not killing_nodeid:
        return None
    norm_nid = _norm_posix(killing_nodeid)
    norm_file = _norm_posix(killing_test_file)
    fpath, sep, rest = norm_nid.partition("::")
    if not sep or fpath != norm_file or not rest:
        return None
    base_qname = rest.split("[", 1)[0]
    if not base_qname:
        return None
    return fingerprint.node_ast_hashes.get(base_qname)
