"""Root-cause failure deduplication for Gate 1 pytest failures."""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from invaris.contract import matches_any_glob
from invaris.verdict import Attribution, Finding, FindingKind, make_root_cause_hash

FailurePhase = Literal["collect", "setup", "call", "teardown"]
_VALID_PHASES: frozenset[str] = frozenset({"collect", "setup", "call", "teardown"})
_VALID_ATTRIBUTIONS: frozenset[str] = frozenset(
    {"patch_introduced", "pre_existing", "unknown", "environment"}
)

_ADDR_RE = re.compile(r"0x[0-9a-fA-F]+")
_NON_PROJECT_MARKERS = ("site-packages/", "dist-packages/", "/_pytest/", "/pluggy/", "<frozen ")


def _coerce_phase(raw: object) -> FailurePhase:
    val = str(raw or "call")
    if val == "collect":
        return "collect"
    if val == "setup":
        return "setup"
    if val == "teardown":
        return "teardown"
    return "call"


def _coerce_attribution(raw: object) -> Attribution:
    val = str(raw or "patch_introduced")
    if val == "pre_existing":
        return "pre_existing"
    if val == "unknown":
        return "unknown"
    if val == "environment":
        return "environment"
    return "patch_introduced"


@dataclass
class TestFailure:
    nodeid: str
    phase: FailurePhase
    exc_type: str
    exc_message: str
    frames: list[dict] = field(default_factory=list)
    longrepr: str = ""
    attribution: Attribution = "patch_introduced"
    cached_base_sha: str = ""

    @classmethod
    def from_plugin_dict(cls, raw: dict) -> TestFailure:
        return cls(
            nodeid=str(raw.get("nodeid", "")),
            phase=_coerce_phase(raw.get("phase", "call")),
            exc_type=str(raw.get("exc_type", "Error")),
            exc_message=str(raw.get("exc_message", "")),
            frames=list(raw.get("frames") or []),
            longrepr=str(raw.get("longrepr", "")),
            attribution=_coerce_attribution(raw.get("attribution", "patch_introduced")),
            cached_base_sha=str(raw.get("base_sha", "")),
        )


@dataclass
class FailureGroup:
    root_cause_hash: str
    phase: FailurePhase
    exc_type: str
    exc_message: str
    file_path: str
    line_no: int | None
    func_name: str
    attribution: Attribution
    nodeids: list[str]
    longrepr_sample: str = ""

    @property
    def affected_count(self) -> int:
        return len(self.nodeids)

    @property
    def sample_nodeids(self) -> list[str]:
        return self.nodeids[:3]

    @property
    def location(self) -> str:
        if self.file_path and self.line_no is not None:
            return f"{self.file_path}:{self.line_no}"
        return self.file_path

    def minimal_pytest_cmd(self, test_cmd: Sequence[str] = ("pytest", "-q")) -> str:
        base = list(test_cmd) if test_cmd else ["pytest", "-q"]
        target = self.nodeids[0] if self.nodeids else self.file_path
        if target:
            base.append(target)
        return " ".join(shlex.quote(x) for x in base)

    def to_finding(self, test_cmd: Sequence[str] = ("pytest", "-q")) -> Finding:
        kind: FindingKind
        if self.phase == "setup":
            kind = "fixture_error"
            prefix = (
                f"Shared fixture setup {self.exc_type}"
                if self.affected_count > 1
                else f"Fixture setup {self.exc_type}"
            )
        elif self.phase == "collect":
            kind = "collection_error"
            prefix = f"Collection {self.exc_type}"
        else:
            kind = "test_failure"
            prefix = f"{self.exc_type}"

        count_part = (
            f" affecting {self.affected_count} tests"
            if self.affected_count > 1
            else f" in `{self.nodeids[0]}`"
            if self.nodeids
            else ""
        )
        msg_part = f": {self.exc_message[:120]}" if self.exc_message else ""
        summary = f"{prefix}{count_part}{msg_part}"
        return Finding(
            gate=1,
            kind=kind,
            attribution=self.attribution,
            location=self.location,
            rule=self.exc_type,
            summary=summary,
            file_path=self.file_path,
            line_no=self.line_no,
            root_cause_hash=self.root_cause_hash,
            affected_tests=self.affected_count,
            sample_tests=self.sample_nodeids,
            minimal_cmd=self.minimal_pytest_cmd(test_cmd),
        )


def _is_project_frame(frame: dict) -> bool:
    fpath = str(frame.get("file") or "")
    raw = str(frame.get("raw_path") or fpath)
    if not fpath or fpath.startswith("/") or fpath.startswith("<"):
        return False
    return not any(m in raw for m in _NON_PROJECT_MARKERS)


def _primary_frame(
    failure: TestFailure,
    protected_test_globs: Sequence[str],
) -> tuple[str, int | None, str]:
    """Select the root-cause stack frame for `failure`."""
    project_frames = [f for f in failure.frames if _is_project_frame(f)]
    pool = project_frames or failure.frames
    if not pool:
        node_file = failure.nodeid.split("::", 1)[0] if failure.nodeid else ""
        return node_file, None, ""

    if failure.phase in ("setup", "collect"):
        chosen = pool[-1]
    else:
        non_test = [
            f
            for f in project_frames
            if not matches_any_glob(str(f.get("file", "")), protected_test_globs)
            and Path(str(f.get("file", ""))).name != "conftest.py"
        ]
        chosen = non_test[-1] if non_test else pool[-1]

    fpath = str(chosen.get("file") or "")
    line = chosen.get("line")
    line_no = int(line) if isinstance(line, int) and line > 0 else None
    func = str(chosen.get("func") or "")
    return fpath, line_no, func


def _normalize_msg(msg: str) -> str:
    return _ADDR_RE.sub("0x...", msg.strip())[:160]


def deduplicate_failures(
    failures: Sequence[TestFailure],
    *,
    protected_test_globs: Sequence[str] = ("tests/**/*.py",),
) -> list[FailureGroup]:
    """Group failures sharing a root cause (same phase, primary frame, exception, attribution)."""
    grouped: dict[str, FailureGroup] = {}
    order: list[str] = []

    for f in failures:
        fpath, line_no, func = _primary_frame(f, protected_test_globs)
        phase_bucket = (
            "setup" if f.phase == "setup" else "collect" if f.phase == "collect" else "call"
        )
        norm_msg = _normalize_msg(f.exc_message) if phase_bucket in ("setup", "collect") else ""
        rc_hash = make_root_cause_hash(
            phase_bucket,
            f.attribution,
            fpath,
            str(line_no or ""),
            func,
            f.exc_type,
            norm_msg,
        )
        if rc_hash not in grouped:
            grouped[rc_hash] = FailureGroup(
                root_cause_hash=rc_hash,
                phase=f.phase,
                exc_type=f.exc_type,
                exc_message=f.exc_message,
                file_path=fpath,
                line_no=line_no,
                func_name=func,
                attribution=f.attribution,
                nodeids=[],
                longrepr_sample=f.longrepr,
            )
            order.append(rc_hash)
        grp = grouped[rc_hash]
        if f.nodeid and f.nodeid not in grp.nodeids:
            grp.nodeids.append(f.nodeid)

    result = [grouped[k] for k in order]
    for grp in result:
        grp.nodeids.sort()
    return result
