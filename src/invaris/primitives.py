"""Zero-dependency execution primitives shared across gates and evidence storage."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Deadline:
    """Monotonic wall-clock budget tracker for multi-step gate execution."""

    started_at: float
    timeout_s: float
    expires_at: float
    _clock: Callable[[], float] = field(default=time.monotonic, repr=False, compare=False)

    @classmethod
    def start(
        cls,
        timeout_s: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> Deadline:
        """Start a deadline `timeout_s` seconds from the current monotonic clock reading."""
        now = float(clock())
        budget = float(timeout_s)
        return cls(
            started_at=now,
            timeout_s=budget,
            expires_at=now + budget,
            _clock=clock,
        )

    def elapsed_s(self) -> float:
        """Return elapsed seconds since `started_at` (clamped at 0.0)."""
        return max(0.0, float(self._clock()) - self.started_at)

    def elapsed_ms(self) -> int:
        """Return elapsed integer milliseconds since `started_at`."""
        return int(self.elapsed_s() * 1000)

    def remaining_s(self, *, floor_s: float = 0.0) -> float:
        """Return remaining seconds until expiration, clamped below at `floor_s`."""
        rem = self.expires_at - float(self._clock())
        return max(float(floor_s), rem)

    def expired(self, *, margin_s: float = 0.0) -> bool:
        """Return True when remaining time is at or below `margin_s`."""
        return (self.expires_at - float(self._clock())) <= float(margin_s)

    def sub_timeout(self, cap_s: float, *, floor_s: float = 0.0) -> float:
        """Return a bounded sub-step timeout `min(cap_s, remaining_s(floor_s=floor_s))`."""
        return min(float(cap_s), self.remaining_s(floor_s=floor_s))


@dataclass(frozen=True)
class FileCoverage:
    """Typed line and branch coverage record for one repository-relative source file."""

    executed_lines: frozenset[int] = frozenset()
    missing_lines: frozenset[int] = frozenset()
    executed_arcs: frozenset[tuple[int, int]] = frozenset()
    missing_arcs: frozenset[tuple[int, int]] = frozenset()

    @property
    def is_empty(self) -> bool:
        return not (
            self.executed_lines or self.missing_lines or self.executed_arcs or self.missing_arcs
        )

    def union(self, other: FileCoverage) -> FileCoverage:
        """Return the set union of lines and arcs across `self` and `other`."""
        return FileCoverage(
            executed_lines=self.executed_lines | other.executed_lines,
            missing_lines=self.missing_lines | other.missing_lines,
            executed_arcs=self.executed_arcs | other.executed_arcs,
            missing_arcs=self.missing_arcs | other.missing_arcs,
        )

    def to_cache_dict(self) -> dict[str, list[Any]]:
        """Serialize executed lines and arcs to the compact `check_cache.coverage_json` shape."""
        return {
            "lines": sorted(self.executed_lines),
            "arcs": [[a, b] for a, b in sorted(self.executed_arcs)],
        }

    @classmethod
    def from_cache_dict(cls, raw: Mapping[str, Any]) -> FileCoverage:
        """Deserialize a `{"lines": [...], "arcs": [[a, b], ...]}` cache payload."""
        lines = frozenset(int(ln) for ln in (raw.get("lines") or ()) if int(ln) > 0)
        arcs = frozenset(
            (int(pair[0]), int(pair[1]))
            for pair in (raw.get("arcs") or ())
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        )
        return cls(executed_lines=lines, executed_arcs=arcs)

    @classmethod
    def from_coverage_json_entry(cls, raw: Mapping[str, Any]) -> FileCoverage:
        """Deserialize one file entry from `coverage json` output."""
        exec_l = frozenset(int(ln) for ln in (raw.get("executed_lines") or ()))
        miss_l = frozenset(int(ln) for ln in (raw.get("missing_lines") or ()))
        exec_b = frozenset(
            (int(b[0]), int(b[1]))
            for b in (raw.get("executed_branches") or ())
            if isinstance(b, (list, tuple)) and len(b) == 2
        )
        miss_b = frozenset(
            (int(b[0]), int(b[1]))
            for b in (raw.get("missing_branches") or ())
            if isinstance(b, (list, tuple)) and len(b) == 2
        )
        return cls(
            executed_lines=exec_l,
            missing_lines=miss_l,
            executed_arcs=exec_b,
            missing_arcs=miss_b,
        )


class GateInconclusive(Exception):
    """Fail-closed control-flow signal raised when a gate cannot reach a deterministic verdict."""

    def __init__(
        self,
        rule: str,
        summary: str,
        *,
        raw_output: str = "",
        gap: str = "",
        location: str = "",
        tool_elapsed_ms: int = 0,
        decisive: bool = True,
    ) -> None:
        super().__init__(summary)
        self.rule = rule
        self.summary = summary
        self.raw_output = raw_output
        self.gap = gap
        self.location = location
        self.tool_elapsed_ms = int(tool_elapsed_ms)
        self.decisive = bool(decisive)
