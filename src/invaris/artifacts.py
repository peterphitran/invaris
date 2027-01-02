"""Typed registry and JSON serializers for cross-module run artifacts."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

GATE1_FINDINGS_ARTIFACT = "gate1.findings.json"
GATE1_DIFF_COVERAGE_ARTIFACT = "gate1.diff_coverage.json"
GATE2_MUTANTS_ARTIFACT = "gate2.mutants.json"
LANGUAGE_FINDINGS_SUFFIX = ".findings.json"

_DIFF_COV_KNOWN_KEYS = frozenset(
    {
        "file",
        "tier",
        "min_cov",
        "covered",
        "total",
        "pct",
        "missing_lines",
        "missing_branches",
    }
)


class ArtifactError(ValueError):
    """Raised when a persisted run artifact cannot be decoded or fails structural validation."""


@dataclass(frozen=True)
class Gate1FindingRecord:
    """One deduplicated Gate 1 failure group persisted in `gate1.findings.json`."""

    root_cause_hash: str
    phase: str
    exc_type: str
    exc_message: str
    location: str
    attribution: str
    affected_tests: int
    nodeids: tuple[str, ...]
    minimal_command: str
    longrepr_sample: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_cause_hash": self.root_cause_hash,
            "phase": self.phase,
            "exc_type": self.exc_type,
            "exc_message": self.exc_message,
            "location": self.location,
            "attribution": self.attribution,
            "affected_tests": self.affected_tests,
            "nodeids": list(self.nodeids),
            "minimal_command": self.minimal_command,
            "longrepr_sample": self.longrepr_sample,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Gate1FindingRecord:
        raw_nodes = data.get("nodeids") or ()
        nodeids = tuple(str(n) for n in raw_nodes) if isinstance(raw_nodes, (list, tuple)) else ()
        return cls(
            root_cause_hash=str(data.get("root_cause_hash") or ""),
            phase=str(data.get("phase") or ""),
            exc_type=str(data.get("exc_type") or ""),
            exc_message=str(data.get("exc_message") or ""),
            location=str(data.get("location") or ""),
            attribution=str(data.get("attribution") or ""),
            affected_tests=int(data.get("affected_tests") or 0),
            nodeids=nodeids,
            minimal_command=str(data.get("minimal_command") or ""),
            longrepr_sample=str(data.get("longrepr_sample") or ""),
        )


@dataclass(frozen=True)
class LanguageFindingRecord:
    root_cause_hash: str
    kind: str
    location: str
    sample_tests: tuple[str, ...]
    minimal_command: str
    log_artifact: str
    expected: str = ""
    received: str = ""
    diff: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "root_cause_hash": self.root_cause_hash,
            "kind": self.kind,
            "location": self.location,
            "sample_tests": list(self.sample_tests),
            "minimal_command": self.minimal_command,
            "log_artifact": self.log_artifact,
        }
        for key, value in (
            ("expected", self.expected),
            ("received", self.received),
            ("diff", self.diff),
        ):
            if value:
                out[key] = value
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LanguageFindingRecord:
        raw_tests = data.get("sample_tests") or ()
        tests = tuple(str(t) for t in raw_tests) if isinstance(raw_tests, (list, tuple)) else ()
        return cls(
            root_cause_hash=str(data.get("root_cause_hash") or ""),
            kind=str(data.get("kind") or ""),
            location=str(data.get("location") or ""),
            sample_tests=tests,
            minimal_command=str(data.get("minimal_command") or ""),
            log_artifact=str(data.get("log_artifact") or ""),
            expected=str(data.get("expected") or ""),
            received=str(data.get("received") or ""),
            diff=str(data.get("diff") or ""),
        )


@dataclass(frozen=True)
class DiffCoverageRecord:
    """One changed production file's diff coverage persisted in `gate1.diff_coverage.json`."""

    file: str
    tier: str = ""
    min_cov: float = 0.0
    covered: int = 0
    total: int = 0
    pct: float | None = None
    missing_lines: tuple[int, ...] = ()
    missing_branches: tuple[tuple[int, int], ...] = ()
    extra: dict[str, Any] = field(default_factory=dict, compare=False)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "file": self.file,
            "tier": self.tier,
            "min_cov": self.min_cov,
            "covered": self.covered,
            "total": self.total,
            "pct": self.pct,
            "missing_lines": list(self.missing_lines),
            "missing_branches": [[a, b] for a, b in self.missing_branches],
        }
        if self.extra:
            for k, v in self.extra.items():
                if k not in out:
                    out[k] = v
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DiffCoverageRecord:
        raw_lines = data.get("missing_lines") or ()
        missing_lines = (
            tuple(int(x) for x in raw_lines) if isinstance(raw_lines, (list, tuple)) else ()
        )
        raw_branches = data.get("missing_branches") or ()
        missing_branches = (
            tuple(
                (int(b[0]), int(b[1]))
                for b in raw_branches
                if isinstance(b, (list, tuple)) and len(b) == 2
            )
            if isinstance(raw_branches, (list, tuple))
            else ()
        )
        raw_pct = data.get("pct")
        pct = float(raw_pct) if raw_pct is not None else None
        extra = {str(k): v for k, v in data.items() if k not in _DIFF_COV_KNOWN_KEYS}
        return cls(
            file=str(data.get("file") or ""),
            tier=str(data.get("tier") or ""),
            min_cov=float(data.get("min_cov") or 0.0),
            covered=int(data.get("covered") or 0),
            total=int(data.get("total") or 0),
            pct=pct,
            missing_lines=missing_lines,
            missing_branches=missing_branches,
            extra=extra,
        )


@dataclass(frozen=True)
class MutantArtifactRecord:
    """One evaluated or cached Gate 2 mutant persisted in `gate2.mutants.json`."""

    mutant_id: str
    root_cause_hash: str
    file_path: str
    line_no: int | None
    operator: str
    original_snippet: str
    mutated_snippet: str
    unified_diff: str
    impacted_tests: tuple[str, ...]
    status: str
    finding_id: str = ""
    cached: bool = False
    cache_tier: str | None = None
    killing_test_file: str | None = None
    killing_nodeid: str | None = None
    risk_score: int = 0
    risk_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "mutant_id": self.mutant_id,
            "root_cause_hash": self.root_cause_hash,
            "file_path": self.file_path,
            "line_no": self.line_no,
            "operator": self.operator,
            "original_snippet": self.original_snippet,
            "mutated_snippet": self.mutated_snippet,
            "unified_diff": self.unified_diff,
            "impacted_tests": list(self.impacted_tests),
            "status": self.status,
        }
        if self.finding_id:
            rec["finding_id"] = self.finding_id
        if self.cached:
            rec["cached"] = True
            if self.cache_tier:
                rec["cache_tier"] = self.cache_tier
        if self.killing_test_file:
            rec["killing_test_file"] = self.killing_test_file
        if self.killing_nodeid:
            rec["killing_nodeid"] = self.killing_nodeid
        if self.risk_score:
            rec["risk_score"] = self.risk_score
            rec["risk_reasons"] = list(self.risk_reasons)
        return rec

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MutantArtifactRecord:
        raw_ln = data.get("line_no")
        line_no = int(raw_ln) if isinstance(raw_ln, int) and not isinstance(raw_ln, bool) else None
        raw_tests = data.get("impacted_tests") or ()
        impacted = tuple(str(t) for t in raw_tests) if isinstance(raw_tests, (list, tuple)) else ()
        raw_tier = data.get("cache_tier")
        raw_kf = data.get("killing_test_file")
        raw_kn = data.get("killing_nodeid")
        raw_risk = data.get("risk_score")
        raw_reasons = data.get("risk_reasons") or ()
        return cls(
            mutant_id=str(data.get("mutant_id") or ""),
            root_cause_hash=str(data.get("root_cause_hash") or ""),
            file_path=str(data.get("file_path") or ""),
            line_no=line_no,
            operator=str(data.get("operator") or ""),
            original_snippet=str(data.get("original_snippet") or ""),
            mutated_snippet=str(data.get("mutated_snippet") or ""),
            unified_diff=str(data.get("unified_diff") or ""),
            impacted_tests=impacted,
            status=str(data.get("status") or ""),
            finding_id=str(data.get("finding_id") or ""),
            cached=bool(data.get("cached")),
            cache_tier=str(raw_tier) if raw_tier else None,
            killing_test_file=str(raw_kf) if raw_kf else None,
            killing_nodeid=str(raw_kn) if raw_kn else None,
            risk_score=raw_risk
            if isinstance(raw_risk, int) and not isinstance(raw_risk, bool)
            else 0,
            risk_reasons=(
                tuple(str(r) for r in raw_reasons) if isinstance(raw_reasons, (list, tuple)) else ()
            ),
        )


def _read_json_list(path: Path, label: str) -> list[dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ArtifactError(f"corrupt {label}: {exc}") from exc
    if not isinstance(raw, list):
        raise ArtifactError(f"corrupt {label}: expected JSON list")
    return [item for item in raw if isinstance(item, dict)]


def _write_json_artifact(run_dir: Path, filename: str, text: str) -> tuple[Path, int]:
    run_dir.mkdir(parents=True, exist_ok=True)
    target = run_dir / filename
    raw = text.encode("utf-8", "replace")
    target.write_bytes(raw)
    return target, len(raw)


def serialize_gate1_findings(records: Sequence[Gate1FindingRecord]) -> str:
    return json.dumps([rec.to_dict() for rec in records], indent=2) + "\n"


def write_gate1_findings(
    run_dir: Path,
    records: Sequence[Gate1FindingRecord],
) -> tuple[Path, int]:
    """Write `gate1.findings.json` under `run_dir`; return `(path, byte_count)`."""
    return _write_json_artifact(run_dir, GATE1_FINDINGS_ARTIFACT, serialize_gate1_findings(records))


def read_gate1_findings(path: Path) -> list[Gate1FindingRecord]:
    """Read and parse `gate1.findings.json` into typed `Gate1FindingRecord` objects."""
    rows = _read_json_list(path, "Gate 1 findings artifact")
    return [Gate1FindingRecord.from_dict(row) for row in rows]


def serialize_language_findings(records: Sequence[LanguageFindingRecord]) -> str:
    return json.dumps([rec.to_dict() for rec in records], indent=2) + "\n"


def read_language_findings(path: Path) -> list[LanguageFindingRecord]:
    rows = _read_json_list(path, "language findings artifact")
    return [LanguageFindingRecord.from_dict(row) for row in rows]


def serialize_gate1_diff_coverage(records: Sequence[DiffCoverageRecord]) -> str:
    return json.dumps([rec.to_dict() for rec in records], indent=2) + "\n"


def write_gate1_diff_coverage(
    run_dir: Path,
    records: Sequence[DiffCoverageRecord],
) -> tuple[Path, int]:
    """Write `gate1.diff_coverage.json` under `run_dir`; return `(path, byte_count)`."""
    return _write_json_artifact(
        run_dir, GATE1_DIFF_COVERAGE_ARTIFACT, serialize_gate1_diff_coverage(records)
    )


def read_gate1_diff_coverage(path: Path) -> list[DiffCoverageRecord]:
    """Read and parse `gate1.diff_coverage.json` into typed `DiffCoverageRecord` objects."""
    rows = _read_json_list(path, "diff coverage artifact")
    return [DiffCoverageRecord.from_dict(row) for row in rows]


def serialize_gate2_mutants(records: Sequence[MutantArtifactRecord]) -> str:
    return json.dumps([rec.to_dict() for rec in records], indent=2) + "\n"


def write_gate2_mutants(
    run_dir: Path,
    records: Sequence[MutantArtifactRecord],
) -> tuple[Path, int]:
    """Write `gate2.mutants.json` under `run_dir`; return `(path, byte_count)`."""
    return _write_json_artifact(run_dir, GATE2_MUTANTS_ARTIFACT, serialize_gate2_mutants(records))


def read_gate2_mutants(path: Path) -> list[MutantArtifactRecord]:
    """Read and parse `gate2.mutants.json` into typed `MutantArtifactRecord` objects."""
    rows = _read_json_list(path, "Gate 2 mutant artifact")
    return [MutantArtifactRecord.from_dict(row) for row in rows]
