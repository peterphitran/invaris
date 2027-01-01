"""Deterministic PASS / FAIL / INCONCLUSIVE verdict engine for Invaris v1.

Core invariant (ported from Phase 2.3 `verdict_a1`):
- A reproduced decisive violation (`fail` / `violated`) ALWAYS yields `FAIL`.
- Any tool error, timeout, missing binary, broken config, or unexecuted decisive check yields
  `INCONCLUSIVE` (unless a decisive violation was already reproduced).
- If zero applicable decisive checks completed successfully (e.g. empty list or all `na`), the
  verdict MUST be `INCONCLUSIVE`, never `PASS`.
- `PASS` requires at least one applicable decisive check to pass, with zero decisive failures
  and zero decisive inconclusive outcomes.
"""

from __future__ import annotations

import hashlib
import shlex
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Literal

PASS = "PASS"
FAIL = "FAIL"
INCONCLUSIVE = "INCONCLUSIVE"

Attribution = Literal["patch_introduced", "pre_existing", "unknown", "environment"]
CheckStatus = Literal["pass", "fail", "inconclusive", "na"]

FindingKind = Literal[
    "tamper",
    "lint",
    "format",
    "typecheck",
    "architecture",
    "test_failure",
    "fixture_error",
    "collection_error",
    "diff_coverage",
    "surviving_mutant",
    "tautological_new_tests",
    "spec_violation",
    "spec_unverified",
    "tool_error",
]
KIND_TAUTOLOGICAL_NEW_TESTS: Literal["tautological_new_tests"] = "tautological_new_tests"
MAX_PROBE_SAMPLE_NODEIDS = 10

CHECK_PASS: CheckStatus = "pass"
CHECK_FAIL: CheckStatus = "fail"
CHECK_INCONCLUSIVE: CheckStatus = "inconclusive"
CHECK_NA: CheckStatus = "na"

VALID_CHECK_STATUSES = frozenset({CHECK_PASS, CHECK_FAIL, CHECK_INCONCLUSIVE, CHECK_NA})


def estimate_tokens(text: str) -> int:
    """Deterministic ~4-chars/token estimator used identically for raw logs and returned JSON."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def make_root_cause_hash(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8", "replace"))
        h.update(b"\x00")
    return h.hexdigest()[:16]


@dataclass(frozen=True)
class AssertionValues:
    """The expected and received values a failed assertion printed."""

    expected: str
    received: str


@dataclass(frozen=True)
class AssertionDiff:
    """The diff a failed assertion printed: `-` lines expected, `+` lines received."""

    diff: str


Assertion = AssertionValues | AssertionDiff


def assertion_from_dict(data: object) -> Assertion | None:
    """Rebuild a cached `Finding.assertion`; anything else, such as no value, is None."""
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("diff"), str):
        return AssertionDiff(data["diff"])
    expected, received = data.get("expected"), data.get("received")
    if isinstance(expected, str) and isinstance(received, str):
        return AssertionValues(expected, received)
    return None


@dataclass
class Finding:
    gate: int
    kind: FindingKind
    attribution: Attribution
    location: str
    rule: str
    summary: str
    id: str = ""
    reproducer: str = ""
    file_path: str = ""
    line_no: int | None = None
    root_cause_hash: str = ""
    affected_tests: int | None = None
    sample_tests: list[str] = field(default_factory=list)
    minimal_cmd: str = ""
    assertion: Assertion | None = None

    def __post_init__(self) -> None:
        if not self.file_path and self.location:
            if ":" in self.location:
                fp, _, rest = self.location.rpartition(":")
                if rest.isdigit():
                    self.file_path = fp
                    if self.line_no is None:
                        self.line_no = int(rest)
                else:
                    self.file_path = self.location
            else:
                self.file_path = self.location
        if not self.location and self.file_path:
            self.location = (
                f"{self.file_path}:{self.line_no}" if self.line_no is not None else self.file_path
            )
        if not self.root_cause_hash:
            self.root_cause_hash = make_root_cause_hash(
                str(self.gate), self.kind, self.rule, self.file_path, self.summary
            )

    def to_compact_dict(self) -> dict:
        out: dict[str, object] = {
            "id": self.id,
            "gate": self.gate,
            "kind": self.kind,
            "attribution": self.attribution,
            "location": self.location,
            "rule": self.rule,
            "summary": self.summary,
            "reproducer": self.reproducer,
        }
        if self.affected_tests is not None:
            out["affected_tests"] = self.affected_tests
        if self.sample_tests:
            out["sample_tests"] = list(self.sample_tests)
        return out

    def to_cache_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_cache_dict(cls, data: dict) -> Finding:
        return cls(**{**data, "assertion": assertion_from_dict(data.get("assertion"))})


@dataclass
class CheckOutcome:
    check_id: str
    gate: int
    status: CheckStatus
    decisive: bool = True
    cached: bool = False
    elapsed_ms: int = 0
    tool_elapsed_ms: int = 0
    tool_version: str = ""
    reason: str = ""
    findings: list[Finding] = field(default_factory=list)
    raw_output: str = ""
    raw_bytes: int = 0
    raw_tokens_est: int = 0
    artifact_path: str = ""

    def __post_init__(self) -> None:
        if self.status not in VALID_CHECK_STATUSES:
            raise ValueError(f"invalid check status {self.status!r}")
        if self.raw_output:
            if not self.raw_bytes:
                self.raw_bytes = len(self.raw_output.encode("utf-8", "replace"))
            if not self.raw_tokens_est:
                self.raw_tokens_est = estimate_tokens(self.raw_output)


def verdict_from_statuses(statuses: Sequence[str]) -> str:
    """Pure status aggregator matching Phase 2.3 `verdict_a1` semantics.

    Accepts both Phase 2.3 tokens (`holds`, `violated`, `na`, `error`, `unexecuted`) and v1
    check tokens (`pass`, `fail`, `inconclusive`, `na`).
    """
    norm = [s.lower() for s in statuses]
    if any(s in ("violated", CHECK_FAIL) for s in norm):
        return FAIL
    if any(s in ("error", "timeout", "unexecuted", CHECK_INCONCLUSIVE) for s in norm):
        return INCONCLUSIVE
    if not any(s in ("holds", CHECK_PASS) for s in norm):
        return INCONCLUSIVE
    return PASS


def aggregate_verdict(outcomes: Sequence[CheckOutcome]) -> tuple[str, str]:
    """Aggregate CheckOutcomes into (verdict, reason).

    Non-decisive (advisory) checks never determine the verdict.
    """
    decisive = [o for o in outcomes if o.decisive]
    if not decisive:
        return INCONCLUSIVE, "no decisive checks configured or executed"

    failed = [o for o in decisive if o.status == CHECK_FAIL]
    if failed:
        ids = ", ".join(o.check_id for o in failed)
        return FAIL, f"decisive check(s) failed: {ids}"

    inconclusive = [o for o in decisive if o.status == CHECK_INCONCLUSIVE]
    if inconclusive:
        details = "; ".join(
            f"{o.check_id} ({o.reason})" if o.reason else o.check_id for o in inconclusive
        )
        return INCONCLUSIVE, f"decisive check(s) inconclusive: {details}"

    passed = [o for o in decisive if o.status == CHECK_PASS]
    if not passed:
        return INCONCLUSIVE, "no applicable decisive check completed successfully"

    return PASS, f"all {len(passed)} applicable decisive check(s) passed"


def format_tautological_gap(
    base_sha: str,
    target_nodeids: Sequence[str],
    *,
    max_samples: int = MAX_PROBE_SAMPLE_NODEIDS,
) -> str:
    """Format a concise structured advisory gap entry capped at `max_samples` nodeids."""
    total = len(target_nodeids)
    sample = list(target_nodeids[:max_samples])
    extra = f", +{total - len(sample)} more" if total > len(sample) else ""
    short_sha = base_sha[:12] if base_sha else "base"
    return (
        f"{KIND_TAUTOLOGICAL_NEW_TESTS}: 0/{total} new/modified test(s) failed on untouched "
        f"base ({short_sha}) [{', '.join(sample)}{extra}]. "
        "Add an assertion that fails without the production change."
    )


def make_tautological_finding(
    base_sha: str,
    target_nodeids: Sequence[str],
    *,
    selection_mode: str = "",
    max_samples: int = MAX_PROBE_SAMPLE_NODEIDS,
) -> Finding:
    """Build a structured Gate 1 `tautological_new_tests` finding for strict base-probe mode."""
    total = len(target_nodeids)
    sample = list(target_nodeids[:max_samples])
    first_nid = sample[0] if sample else ""
    first_file = first_nid.split("::", 1)[0] if first_nid else ""
    short_sha = base_sha[:12] if base_sha else "base"
    mode_bit = f" via {selection_mode}" if selection_mode else ""
    summary = (
        f"0/{total} new/modified test(s) failed on untouched base ({short_sha}){mode_bit}; "
        "none discriminate the production change."
    )
    minimal_cmd = f"pytest -x -q {shlex.quote(first_nid)}" if first_nid else "pytest -x -q"
    return Finding(
        gate=1,
        kind=KIND_TAUTOLOGICAL_NEW_TESTS,
        attribution="patch_introduced",
        location=first_file,
        rule=KIND_TAUTOLOGICAL_NEW_TESTS,
        summary=summary,
        file_path=first_file,
        affected_tests=total,
        sample_tests=sample,
        minimal_cmd=minimal_cmd,
    )
