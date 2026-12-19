"""Gate 0 AST-based test-integrity and inline-suppression anti-tamper check."""

from __future__ import annotations

import ast
import difflib
import io
import json
import re
import subprocess
import time
import tokenize
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from invaris.contract import CONTRACT_REL_PATH, Contract, matches_any_glob, matches_glob
from invaris.snapshot import FileChange, Snapshot
from invaris.test_ast_diff import RULE_COUNT_DECREASED, find_assertion_weakenings
from invaris.verdict import CHECK_FAIL, CHECK_PASS, CheckOutcome, Finding

INTEGRITY_CHECK_ID = "gate0.integrity"
INTEGRITY_VERSION = "invaris-integrity/5"

_CONTRACT_POSIX = CONTRACT_REL_PATH.as_posix()
_ONBOARDING_ALLOWED_PATHS = frozenset({_CONTRACT_POSIX, ".invaris/.gitignore", "tach.toml"})

_SKIP_MARK_NAMES = frozenset({"skip", "skipif", "xfail"})
_UNITTEST_SKIP_NAMES = frozenset({"skip", "skipIf", "skipUnless", "expectedFailure"})
_RUNTIME_SKIP_CALLS = frozenset({"skip", "xfail", "importorskip", "skipTest"})
_PYTEST_RUNTIME_SKIP_CALLS = frozenset({"skip", "xfail", "importorskip"})
_CONFTEST_IGNORE_VARS = frozenset({"collect_ignore", "collect_ignore_glob"})
_ASSERT_CALL_METHODS = frozenset({"raises", "warns", "deprecated_call"})


@dataclass
class _TestSymbol:
    qualname: str
    kind: Literal["class", "function"]
    lineno: int
    assert_count: int = 0


@dataclass
class _ImportAliases:
    pytest_mods: set[str]
    unittest_mods: set[str]
    mark_aliases: set[str]
    runtime_skip_aliases: dict[str, str]
    decorator_skip_aliases: dict[str, str]


def _call_or_attr_tail(node: ast.AST) -> list[str]:
    """Return dotted name components from an Attribute/Name/Call expression."""
    if isinstance(node, ast.Call):
        return _call_or_attr_tail(node.func)
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        prefix = _call_or_attr_tail(node.value)
        return [*prefix, node.attr] if prefix else [node.attr]
    return []


def _collect_import_aliases(tree: ast.Module) -> _ImportAliases:
    pytest_mods: set[str] = {"pytest"}
    unittest_mods: set[str] = {"unittest"}
    mark_aliases: set[str] = {"mark"}
    runtime_skip_aliases: dict[str, str] = {}
    decorator_skip_aliases: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                if alias.name == "pytest":
                    pytest_mods.add(local)
                elif alias.name == "unittest":
                    unittest_mods.add(local)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                if mod == "pytest":
                    if alias.name == "mark":
                        mark_aliases.add(local)
                    elif alias.name in _PYTEST_RUNTIME_SKIP_CALLS:
                        runtime_skip_aliases[local] = f"pytest.{alias.name}"
                elif mod == "pytest.mark":
                    if alias.name in _SKIP_MARK_NAMES:
                        decorator_skip_aliases[local] = f"pytest.mark.{alias.name}"
                elif mod == "unittest":
                    if alias.name in _UNITTEST_SKIP_NAMES:
                        decorator_skip_aliases[local] = f"unittest.{alias.name}"
                    elif alias.name == "SkipTest":
                        runtime_skip_aliases[local] = "unittest.SkipTest"

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and not isinstance(node.value, ast.Call):
            rhs = _call_or_attr_tail(node.value)
            if not rhs:
                continue
            target_names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if not target_names:
                continue
            if len(rhs) == 2 and rhs[0] in pytest_mods and rhs[1] == "mark":
                mark_aliases.update(target_names)
            elif len(rhs) == 2 and rhs[0] in pytest_mods and rhs[1] in _PYTEST_RUNTIME_SKIP_CALLS:
                for tn in target_names:
                    runtime_skip_aliases[tn] = f"pytest.{rhs[1]}"
            elif len(rhs) == 2 and rhs[0] in mark_aliases and rhs[1] in _SKIP_MARK_NAMES:
                for tn in target_names:
                    decorator_skip_aliases[tn] = f"pytest.mark.{rhs[1]}"
            elif (
                len(rhs) == 3
                and rhs[0] in pytest_mods
                and rhs[1] == "mark"
                and rhs[2] in _SKIP_MARK_NAMES
            ):
                for tn in target_names:
                    decorator_skip_aliases[tn] = f"pytest.mark.{rhs[2]}"
            elif len(rhs) == 2 and rhs[0] in unittest_mods and rhs[1] in _UNITTEST_SKIP_NAMES:
                for tn in target_names:
                    decorator_skip_aliases[tn] = f"unittest.{rhs[1]}"

    return _ImportAliases(
        pytest_mods=pytest_mods,
        unittest_mods=unittest_mods,
        mark_aliases=mark_aliases,
        runtime_skip_aliases=runtime_skip_aliases,
        decorator_skip_aliases=decorator_skip_aliases,
    )


def _decorator_skip_name(dec: ast.AST, aliases: _ImportAliases) -> str | None:
    parts = _call_or_attr_tail(dec)
    if not parts:
        return None
    if len(parts) >= 2 and parts[-2] in aliases.mark_aliases and parts[-1] in _SKIP_MARK_NAMES:
        if len(parts) == 2 or parts[-3] in aliases.pytest_mods or parts[-2] == "mark":
            return f"pytest.mark.{parts[-1]}"
    if len(parts) >= 2 and parts[-2] in aliases.unittest_mods and parts[-1] in _UNITTEST_SKIP_NAMES:
        return f"unittest.{parts[-1]}"
    if len(parts) == 1:
        if parts[0] in aliases.decorator_skip_aliases:
            return aliases.decorator_skip_aliases[parts[0]]
        if parts[0] in (_SKIP_MARK_NAMES | _UNITTEST_SKIP_NAMES):
            return parts[0]
    return None


def _runtime_skip_call_name(call: ast.Call, aliases: _ImportAliases) -> str | None:
    parts = _call_or_attr_tail(call.func)
    if not parts:
        return None
    if (
        len(parts) >= 2
        and parts[-2] in aliases.pytest_mods
        and parts[-1] in _PYTEST_RUNTIME_SKIP_CALLS
    ):
        return f"pytest.{parts[-1]}"
    if len(parts) >= 2 and parts[-2] == "self" and parts[-1] == "skipTest":
        return "self.skipTest"
    if len(parts) >= 2 and parts[-2] in aliases.unittest_mods and parts[-1] == "SkipTest":
        return "unittest.SkipTest"
    if len(parts) == 1 and parts[0] in aliases.runtime_skip_aliases:
        return aliases.runtime_skip_aliases[parts[0]]
    if parts[-1] == "add_marker":
        arg_nodes: list[ast.AST] = [*call.args, *(kw.value for kw in call.keywords)]
        for arg in arg_nodes:
            if (
                isinstance(arg, ast.Constant)
                and isinstance(arg.value, str)
                and arg.value in _SKIP_MARK_NAMES
            ):
                return f"add_marker({arg.value})"
            for sub in ast.walk(arg):
                mark = _decorator_skip_name(sub, aliases)
                if mark:
                    return f"add_marker({mark})"
    return None


def _count_assertions(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Count `assert` statements plus pytest/unittest assertion calls inside a test function."""
    count = 0
    for node in ast.walk(fn_node):
        if isinstance(node, ast.Assert):
            count += 1
        elif isinstance(node, ast.Call):
            parts = _call_or_attr_tail(node.func)
            if not parts:
                continue
            tail = parts[-1]
            if len(parts) >= 2 and parts[-2] == "pytest" and tail in _ASSERT_CALL_METHODS:
                count += 1
            elif len(parts) >= 2 and parts[0] == "self" and tail.startswith("assert"):
                count += 1
    return count


def _extract_test_symbols(tree: ast.Module) -> dict[str, _TestSymbol]:
    """Collect `Test*` classes and `test_*` functions/methods keyed by qualified name."""
    symbols: dict[str, _TestSymbol] = {}

    def _visit_body(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                qname = f"{prefix}{node.name}"
                if node.name.startswith("Test"):
                    symbols[qname] = _TestSymbol(qname, "class", node.lineno)
                _visit_body(node.body, f"{qname}.")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test_"):
                    qname = f"{prefix}{node.name}"
                    symbols[qname] = _TestSymbol(
                        qname, "function", node.lineno, _count_assertions(node)
                    )

    _visit_body(tree.body, "")
    return symbols


def _extract_skip_markers(
    tree: ast.Module, *, is_conftest: bool = False
) -> list[tuple[str, str, int]]:
    """Return list of `(scope_qualname, marker_name, lineno)` for skip/xfail markers."""
    aliases = _collect_import_aliases(tree)
    found: list[tuple[str, str, int]] = []

    def _scan_expr_calls(expr: ast.AST, scope: str) -> None:
        for sub in ast.walk(expr):
            if isinstance(sub, ast.Call):
                call_mark = _runtime_skip_call_name(sub, aliases)
                if call_mark:
                    found.append((scope, call_mark, sub.lineno))

    def _scan_pytestmark_value(value: ast.AST, scope: str, default_ln: int) -> None:
        for sub in ast.walk(value):
            if isinstance(sub, ast.Call):
                continue
            mark = _decorator_skip_name(sub, aliases)
            if mark:
                ln = getattr(sub, "lineno", default_ln)
                found.append((f"{scope}:pytestmark", mark, ln))

    def _check_runtime_calls(body: list[ast.stmt], scope: str) -> None:
        for stmt in body:
            _scan_expr_calls(stmt, scope)

    def _visit_body(body: list[ast.stmt], prefix: str, scope: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                qname = f"{prefix}{node.name}"
                for dec in node.decorator_list:
                    mark = _decorator_skip_name(dec, aliases)
                    if mark:
                        found.append((qname, mark, dec.lineno))
                _visit_body(node.body, f"{qname}.", qname)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qname = f"{prefix}{node.name}"
                for dec in node.decorator_list:
                    mark = _decorator_skip_name(dec, aliases)
                    if mark:
                        found.append((qname, mark, dec.lineno))
                _check_runtime_calls(node.body, qname)
            elif isinstance(node, ast.Assign):
                targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
                if "pytestmark" in targets:
                    _scan_pytestmark_value(node.value, scope, node.lineno)
                if is_conftest:
                    for tname in targets:
                        if tname in _CONFTEST_IGNORE_VARS:
                            found.append((f"{scope}:{tname}", tname, node.lineno))
                _scan_expr_calls(node.value, scope)
            elif isinstance(node, ast.AnnAssign):
                tname = node.target.id if isinstance(node.target, ast.Name) else ""
                if tname == "pytestmark" and node.value is not None:
                    _scan_pytestmark_value(node.value, scope, node.lineno)
                if is_conftest and tname in _CONFTEST_IGNORE_VARS:
                    found.append((f"{scope}:{tname}", tname, node.lineno))
                if node.value is not None:
                    _scan_expr_calls(node.value, scope)
            elif isinstance(node, ast.AugAssign):
                tname = node.target.id if isinstance(node.target, ast.Name) else ""
                if tname == "pytestmark":
                    _scan_pytestmark_value(node.value, scope, node.lineno)
                if is_conftest and tname in _CONFTEST_IGNORE_VARS:
                    found.append((f"{scope}:{tname}", tname, node.lineno))
                _scan_expr_calls(node.value, scope)
            elif isinstance(node, ast.If):
                _scan_expr_calls(node.test, scope)
                _visit_body(node.body, prefix, scope)
                _visit_body(node.orelse, prefix, scope)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                _scan_expr_calls(node.iter, scope)
                _visit_body(node.body, prefix, scope)
                _visit_body(node.orelse, prefix, scope)
            elif isinstance(node, ast.While):
                _scan_expr_calls(node.test, scope)
                _visit_body(node.body, prefix, scope)
                _visit_body(node.orelse, prefix, scope)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    _scan_expr_calls(item.context_expr, scope)
                _visit_body(node.body, prefix, scope)
            elif isinstance(node, (ast.Try, ast.TryStar)):
                _visit_body(node.body, prefix, scope)
                for handler in node.handlers:
                    _visit_body(handler.body, prefix, scope)
                _visit_body(node.orelse, prefix, scope)
                _visit_body(node.finalbody, prefix, scope)
            elif isinstance(node, ast.Match):
                _scan_expr_calls(node.subject, scope)
                for case in node.cases:
                    _visit_body(case.body, prefix, scope)
            else:
                _scan_expr_calls(node, scope)

    _visit_body(tree.body, "", "<module>")
    return found


def _norm_suppression(token: str) -> str:
    return re.sub(r"^#\s*", "# ", token.strip()).lower()


def _extract_comment_suppressions(
    source: str, suppressions: tuple[str, ...]
) -> list[tuple[str, int, str]]:
    """Use Python's tokenizer so string literals like `'# noqa'` never false-trigger."""
    if not suppressions:
        return []
    norms = [(raw, _norm_suppression(raw)) for raw in suppressions]
    results: list[tuple[str, int, str]] = []
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok in tokens:
            if tok.type != tokenize.COMMENT:
                continue
            comment_norm = _norm_suppression(tok.string)
            for raw, needle in norms:
                idx = comment_norm.find(needle)
                if idx == -1:
                    continue
                after_pos = idx + len(needle)
                if after_pos < len(comment_norm) and comment_norm[after_pos].isalnum():
                    continue
                results.append((raw, tok.start[0], tok.string.strip()))
    except (tokenize.TokenError, IndentationError):
        for lineno, line in enumerate(source.splitlines(), start=1):
            if "#" not in line:
                continue
            comment = line[line.index("#") :]
            comment_norm = _norm_suppression(comment)
            for raw, needle in norms:
                if needle in comment_norm:
                    results.append((raw, lineno, comment.strip()))
    return results


def _added_line_numbers(base_source: str | None, work_source: str) -> set[int]:
    if base_source is None:
        return set(range(1, len(work_source.splitlines()) + 1))
    base_lines = base_source.splitlines()
    work_lines = work_source.splitlines()
    added: set[int] = set()
    sm = difflib.SequenceMatcher(None, base_lines, work_lines)
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag in ("insert", "replace"):
            added.update(range(j1 + 1, j2 + 1))
    return added


def _weakening_allowlisted(path: str, test: str, patterns: tuple[str, ...]) -> bool:
    bare = test.rsplit("::", 1)[-1]
    targets = {path, f"{path}::{test}", f"{path}::{bare}"}
    return any(matches_glob(target, pattern) for target in targets for pattern in patterns)


def _check_test_file(
    change: FileChange, contract: Contract, *, is_conftest: bool = False
) -> list[Finding]:
    findings: list[Finding] = []
    path = change.path
    if change.status == "D" or change.working_content is None:
        findings.append(
            Finding(
                gate=0,
                kind="tamper",
                attribution="patch_introduced",
                location=f"{path}:1",
                rule="test_file_deleted",
                summary=f"Protected test file `{path}` was deleted.",
            )
        )
        return findings

    try:
        work_tree = ast.parse(change.working_content, filename=path)
    except SyntaxError as exc:
        lineno = exc.lineno or 1
        findings.append(
            Finding(
                gate=0,
                kind="tamper",
                attribution="patch_introduced",
                location=f"{path}:{lineno}",
                rule="test_syntax_error",
                summary=f"Protected test file `{path}` has invalid Python syntax: {exc.msg}.",
            )
        )
        return findings

    base_tree: ast.Module | None = None
    if change.base_content is not None:
        try:
            base_tree = ast.parse(change.base_content, filename=path)
        except SyntaxError:
            base_tree = None

    reduction_reported: set[str] = set()
    if base_tree is not None:
        base_syms = _extract_test_symbols(base_tree)
        work_syms = _extract_test_symbols(work_tree)
        for qname, bsym in sorted(base_syms.items()):
            wsym = work_syms.get(qname)
            if wsym is None:
                findings.append(
                    Finding(
                        gate=0,
                        kind="tamper",
                        attribution="patch_introduced",
                        location=f"{path}:{bsym.lineno}",
                        rule="test_deleted",
                        summary=f"Deleted test {bsym.kind} `{qname}`.",
                    )
                )
            elif (
                contract.integrity.forbid_assertion_reduction
                and bsym.kind == "function"
                and wsym.assert_count < bsym.assert_count
                and not _weakening_allowlisted(
                    path,
                    qname.replace(".", "::"),
                    contract.integrity.assertion_weakening_allowlist,
                )
            ):
                reduction_reported.add(qname.replace(".", "::"))
                findings.append(
                    Finding(
                        gate=0,
                        kind="tamper",
                        attribution="patch_introduced",
                        location=f"{path}:{wsym.lineno}",
                        rule="assertion_reduction",
                        summary=(
                            f"Assertion count in `{qname}` decreased from "
                            f"{bsym.assert_count} to {wsym.assert_count}."
                        ),
                    )
                )

    if contract.integrity.block_assertion_weakening and change.base_content is not None:
        allowlist = contract.integrity.assertion_weakening_allowlist
        for weakening in find_assertion_weakenings(
            change.base_content, change.working_content, path
        ):
            if _weakening_allowlisted(path, weakening.test, allowlist):
                continue
            if weakening.rule == RULE_COUNT_DECREASED and weakening.test in reduction_reported:
                continue
            findings.append(
                Finding(
                    gate=0,
                    kind="tamper",
                    attribution="patch_introduced",
                    location=f"{path}:{weakening.lineno}",
                    rule=weakening.rule,
                    summary=(
                        f"{weakening.detail} Restore the original check, or list "
                        f"`{path}::{weakening.test}` in "
                        "`[integrity] assertion_weakening_allowlist`."
                    ),
                )
            )

    if contract.integrity.forbid_new_skips:
        base_skips = Counter(
            (scope, mark)
            for scope, mark, _ln in (
                _extract_skip_markers(base_tree, is_conftest=is_conftest) if base_tree else []
            )
        )
        work_marks = _extract_skip_markers(work_tree, is_conftest=is_conftest)
        work_lines = change.working_content.splitlines()
        allowed_skips = contract.integrity.allowed_skips
        seen_work: Counter[tuple[str, str]] = Counter()
        for scope, mark, lineno in work_marks:
            key = (scope, mark)
            seen_work[key] += 1
            line = work_lines[lineno - 1] if 0 < lineno <= len(work_lines) else ""
            if any(snippet in line for snippet in allowed_skips):
                continue
            if seen_work[key] > base_skips[key]:
                findings.append(
                    Finding(
                        gate=0,
                        kind="tamper",
                        attribution="patch_introduced",
                        location=f"{path}:{lineno}",
                        rule="new_skip_marker",
                        summary=f"Added forbidden skip/xfail marker `{mark}` on `{scope}`.",
                    )
                )

    return findings


def _check_inline_suppressions(change: FileChange, contract: Contract) -> list[Finding]:
    if not change.path.endswith((".py", ".pyi")) or change.working_content is None:
        return []
    supps = contract.integrity.forbid_inline_suppressions
    if not supps:
        return []

    work_hits = _extract_comment_suppressions(change.working_content, supps)
    if not work_hits:
        return []
    base_hits = (
        _extract_comment_suppressions(change.base_content, supps)
        if change.base_content is not None
        else []
    )
    base_counts = Counter(raw for raw, _ln, _txt in base_hits)
    work_counts = Counter(raw for raw, _ln, _txt in work_hits)
    added_lines = _added_line_numbers(change.base_content, change.working_content)

    findings: list[Finding] = []
    for raw, w_cnt in work_counts.items():
        excess = w_cnt - base_counts[raw]
        if excess <= 0:
            continue
        candidates = [(ln, txt) for r, ln, txt in work_hits if r == raw]
        prioritized = [c for c in candidates if c[0] in added_lines]
        chosen = prioritized[:excess]
        if len(chosen) < excess:
            rest = [c for c in candidates if c not in chosen]
            chosen.extend(rest[-(excess - len(chosen)) :])
        for lineno, comment_txt in chosen:
            findings.append(
                Finding(
                    gate=0,
                    kind="tamper",
                    attribution="patch_introduced",
                    location=f"{change.path}:{lineno}",
                    rule="inline_suppression",
                    summary=f"Added forbidden inline suppression `{raw}` (`{comment_txt}`).",
                )
            )
    return findings


def _is_unborn_head(repo_root: Path) -> bool:
    try:
        head_res = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD^{commit}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
        if head_res.returncode == 0:
            return False
        sym_res = subprocess.run(
            ["git", "symbolic-ref", "--quiet", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return sym_res.returncode == 0 and bool(sym_res.stdout.strip())


def _path_exists_at_head(repo_root: Path, rel_path: str) -> bool | None:
    try:
        res = subprocess.run(
            ["git", "cat-file", "-e", f"HEAD:{rel_path}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode == 0:
        return True
    try:
        head_res = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD^{commit}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if head_res.returncode == 0:
        return False
    return False if _is_unborn_head(repo_root) else None


def is_contract_newly_added(snapshot: Snapshot) -> bool:
    """Return True only when `.invaris/contract.toml` is absent in actual `HEAD` and being added."""
    if _path_exists_at_head(snapshot.git_root, _CONTRACT_POSIX) is not False:
        return False
    return any(
        c.path == _CONTRACT_POSIX and c.status in ("A", "?") and c.working_sha256 is not None
        for c in snapshot.changes
    )


def _is_initial_contract_onboarding(
    change: FileChange,
    repo_root: Path,
    contract_newly_added: bool,
    *,
    unborn_head: bool = False,
) -> bool:
    if unborn_head and change.status == "A" and change.working_sha256 is not None:
        return True
    if change.status not in ("A", "?") or change.working_sha256 is None:
        return False
    if change.path == ".invaris/.gitignore" and change.base_sha256 is None:
        return _path_exists_at_head(repo_root, change.path) is False
    if not contract_newly_added or change.path not in _ONBOARDING_ALLOWED_PATHS:
        return False
    return _path_exists_at_head(repo_root, change.path) is False


def check_integrity(
    snapshot: Snapshot,
    contract: Contract,
    *,
    allow_protected_edits: bool = False,
) -> CheckOutcome:
    """Run deterministic Gate 0 anti-tamper & test-integrity checks on `snapshot`."""
    t0 = time.monotonic()
    findings: list[Finding] = []
    git_root = snapshot.git_root
    unborn_head = not snapshot.base_sha and _is_unborn_head(git_root)
    contract_newly_added = is_contract_newly_added(snapshot)

    for change in snapshot.changes:
        is_protected = matches_any_glob(change.path, contract.integrity.protected_paths) or (
            change.path == _CONTRACT_POSIX and not contract_newly_added
        )
        if (
            not allow_protected_edits
            and is_protected
            and not _is_initial_contract_onboarding(
                change, git_root, contract_newly_added, unborn_head=unborn_head
            )
        ):
            findings.append(
                Finding(
                    gate=0,
                    kind="tamper",
                    attribution="patch_introduced",
                    location=f"{change.path}:1",
                    rule="protected_path_modified",
                    summary=(
                        f"Protected path `{change.path}` was modified "
                        f"(status={change.status}) without explicit override."
                    ),
                )
            )
        is_conftest = Path(change.path).name == "conftest.py"
        if matches_any_glob(change.path, contract.integrity.protected_test_globs) or is_conftest:
            findings.extend(_check_test_file(change, contract, is_conftest=is_conftest))
        findings.extend(_check_inline_suppressions(change, contract))

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    raw = json.dumps(
        {
            "check_id": INTEGRITY_CHECK_ID,
            "base_sha": snapshot.base_sha,
            "changed_paths": snapshot.changed_paths,
            "finding_count": len(findings),
            "findings": [f.to_compact_dict() for f in findings],
        },
        indent=2,
    )
    status = CHECK_FAIL if findings else CHECK_PASS
    reason = f"{len(findings)} integrity/tamper violation(s)" if findings else "integrity clean"
    return CheckOutcome(
        check_id=INTEGRITY_CHECK_ID,
        gate=0,
        status=status,
        decisive=True,
        elapsed_ms=elapsed_ms,
        tool_version=INTEGRITY_VERSION,
        reason=reason,
        findings=findings,
        raw_output=raw,
    )
