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
from invaris.languages.ids import namespaced_check_id
from invaris.languages.protocol import LanguageAdapter, SuppressionRule
from invaris.languages.selection import integrity_changes, is_test_path, owned_changes
from invaris.languages.toolchain import fail_closed_outcome
from invaris.snapshot import FileChange, Snapshot, changed_line_numbers
from invaris.verdict import CHECK_FAIL, CHECK_PASS, CheckOutcome, Finding

GATE = 0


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
) -> list[Finding]:
    if change.working_content is None or not rules:
        return []
    changed = changed_line_numbers(change)
    findings: list[Finding] = []
    for number, text in enumerate(change.working_content.splitlines(), start=1):
        if number not in changed:
            continue
        for rule, pattern in rules:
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
    for change in owned_changes(adapter, snapshot):
        findings.extend(_scan_changed_lines(change, suppressions))
        if is_test_path(adapter, contract, change.path):
            findings.extend(_scan_changed_lines(change, skips))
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
    if not patterns:
        return None
    onboarding_paths = {CONTRACT_REL_PATH.as_posix(), INVARIS_GITIGNORE_REL_PATH.as_posix()}
    findings: list[Finding] = []
    for change in snapshot.changes:
        if not matches_any_glob(change.path, patterns):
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
