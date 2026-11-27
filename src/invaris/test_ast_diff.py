"""Semantic AST diffing for selecting modified pytest targets when nodeid diffs are empty."""

from __future__ import annotations

import ast
import copy
from collections.abc import Mapping, Sequence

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
