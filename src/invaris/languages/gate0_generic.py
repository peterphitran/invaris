"""Language-neutral Gate 0 driver: plugin static checks plus shared integrity scanning."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace

from invaris.contract import (
    CONTRACT_REL_PATH,
    INVARIS_GITIGNORE_REL_PATH,
    Contract,
    matches_any_glob,
)
from invaris.integrity import check_integrity
from invaris.languages.detect import resolve_active_languages
from invaris.languages.ids import LanguageId, language_for_path, namespaced_check_id
from invaris.languages.protocol import LanguageAdapter, SuppressionRule
from invaris.languages.registry import get_adapter
from invaris.languages.selection import integrity_changes, is_test_path, owned_changes
from invaris.languages.toolchain import fail_closed_outcome
from invaris.paths import is_pure_doc_or_meta_file
from invaris.snapshot import (
    FileChange,
    Snapshot,
    changed_line_numbers,
    lines_at,
    merge_head_sha,
)
from invaris.verdict import CHECK_FAIL, CHECK_PASS, CheckOutcome, Finding

GATE = 0
NO_VERIFIABLE_CHANGES = "no verifiable code changes"


def _tamper(path: str, line: int | None, rule: str, summary: str) -> Finding:
    return Finding(
        gate=GATE,
        kind="tamper",
        attribution="patch_introduced",
        location=f"{path}:{line}" if line is not None else path,
        rule=rule,
        summary=summary,
        file_path=path,
        line_no=line,
    )


def _scan_changed_lines(
    change: FileChange,
    rules: Sequence[tuple[SuppressionRule, re.Pattern[str]]],
    allowed_skips: Sequence[str] = (),
    inherited: frozenset[str] = frozenset(),
) -> list[Finding]:
    if change.working_content is None or not rules:
        return []
    changed = changed_line_numbers(change)
    findings: list[Finding] = []
    for number, text in enumerate(change.working_content.splitlines(), start=1):
        if number not in changed or text in inherited:
            continue
        for rule, pattern in rules:
            if rule.rule == "skipped_test" and any(snippet in text for snippet in allowed_skips):
                continue
            if pattern.search(text):
                findings.append(
                    _tamper(
                        change.path,
                        number,
                        rule.rule,
                        f"{rule.description} at `{change.path}:{number}`.",
                    )
                )
    return findings


def _compile(rules: Sequence[SuppressionRule]) -> list[tuple[SuppressionRule, re.Pattern[str]]]:
    return [(rule, re.compile(rule.pattern)) for rule in rules]


def scan_integrity(
    adapter: LanguageAdapter,
    snapshot: Snapshot,
    contract: Contract,
    *,
    allow_protected_edits: bool,
) -> list[Finding]:
    suppressions = _compile(adapter.suppression_rules)
    skips = _compile(adapter.skip_rules) if contract.integrity.forbid_new_skips else []
    findings: list[Finding] = []
    git_root = snapshot.source_repo_root or snapshot.repo_root
    merging = merge_head_sha(git_root)
    for change in owned_changes(adapter, snapshot):
        # Mid-merge, lines that already exist on the branch being merged in are not new.
        inherited = lines_at(git_root, merging, change.path) if merging else frozenset()
        findings.extend(_scan_changed_lines(change, suppressions, inherited=inherited))
        if is_test_path(adapter, contract, change.path):
            findings.extend(
                _scan_changed_lines(
                    change, skips, contract.integrity.allowed_skips, inherited=inherited
                )
            )
    if not allow_protected_edits:
        for change in integrity_changes(adapter, snapshot):
            findings.append(
                _tamper(
                    change.path,
                    None,
                    "protected_path_edit",
                    f"Protected file `{change.path}` was modified.",
                )
            )
    return findings


def run_generic_gate0(
    adapter: LanguageAdapter,
    snapshot: Snapshot,
    contract: Contract,
    run_id: str,
    *,
    allow_protected_edits: bool = False,
    env: Mapping[str, str] | None = None,
) -> list[CheckOutcome]:
    language = adapter.language_id
    prefix = namespaced_check_id(language, "")
    outcomes: list[CheckOutcome] = []
    if adapter.static_runner is not None:
        for outcome in adapter.static_runner.run_static_checks(snapshot, contract, run_id, env=env):
            if not outcome.check_id.startswith(prefix):
                outcome = replace(outcome, check_id=namespaced_check_id(language, outcome.check_id))
            outcomes.append(outcome)

    integrity_id = namespaced_check_id(language, "integrity")
    t0 = time.monotonic()
    try:
        findings = scan_integrity(
            adapter, snapshot, contract, allow_protected_edits=allow_protected_edits
        )
    except re.error as exc:
        outcomes.append(
            fail_closed_outcome(integrity_id, GATE, "invalid_rule_pattern", f"invalid rule: {exc}")
        )
        return outcomes
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    outcomes.append(
        CheckOutcome(
            check_id=integrity_id,
            gate=GATE,
            status=CHECK_FAIL if findings else CHECK_PASS,
            elapsed_ms=elapsed_ms,
            reason=f"{len(findings)} integrity violation(s)" if findings else "",
            findings=findings,
        )
    )
    return outcomes


def check_core_protected_paths(
    snapshot: Snapshot,
    contract: Contract,
    *,
    allow_protected_edits: bool = False,
) -> CheckOutcome | None:
    if allow_protected_edits:
        return None
    patterns = contract.integrity.protected_paths
    contract_path = CONTRACT_REL_PATH.as_posix()
    onboarding_paths = {contract_path, INVARIS_GITIGNORE_REL_PATH.as_posix()}
    findings: list[Finding] = []
    for change in snapshot.changes:
        # A committed contract stays protected even if the working copy drops it from the list.
        committed_contract = change.path == contract_path and change.base_sha256 is not None
        if not committed_contract and not matches_any_glob(change.path, patterns):
            continue
        if (
            change.path in onboarding_paths
            and change.status in {"A", "?"}
            and change.base_sha256 is None
        ):
            continue
        findings.append(
            _tamper(
                change.path,
                None,
                "protected_path_modified",
                (
                    f"Protected path `{change.path}` was modified. "
                    "Pass --allow-protected-edits to permit intentional changes."
                ),
            )
        )
    if not findings:
        return None
    return CheckOutcome(
        check_id="core_integrity",
        gate=GATE,
        status=CHECK_FAIL,
        elapsed_ms=0,
        reason=f"{len(findings)} protected path edit(s)",
        findings=findings,
    )


def _verifiable(change: FileChange, active: Sequence[LanguageId]) -> bool:
    rel_path = change.path
    if rel_path == CONTRACT_REL_PATH.as_posix() and change.base_sha256 is not None:
        return True  # editing a committed contract reconfigures the gates, so rerun them
    if is_pure_doc_or_meta_file(rel_path):
        return False
    if "python" in active:
        return True
    for language in active:
        adapter = get_adapter(language)
        if adapter is None:
            if language_for_path(rel_path) == language:
                return True
        elif rel_path.endswith(adapter.extensions) or matches_any_glob(
            rel_path, adapter.integrity_globs
        ):
            return True
    return False


def non_code_gate0(
    snapshot: Snapshot,
    contract: Contract,
    *,
    allow_protected_edits: bool = False,
) -> CheckOutcome | None:
    """Gate 0 for a diff no active language verifies (docs, agent config); None otherwise.

    Python's Gate 1 reruns tests for any non-doc file (runtime data), so with Python active
    only pure doc/metadata files count as non-code.
    """
    if not snapshot.changes:
        return None
    active = resolve_active_languages(
        contract.project.languages, snapshot.repo_root, snapshot.changes
    )
    if any(_verifiable(c, active) for c in snapshot.changes):
        return None
    # Python's anti-tamper check: it protects a committed contract even when the working copy
    # clears `protected_paths` or `--base` predates onboarding.
    outcome = check_integrity(snapshot, contract, allow_protected_edits=allow_protected_edits)
    return (
        outcome if outcome.status != CHECK_PASS else replace(outcome, reason=NO_VERIFIABLE_CHANGES)
    )
