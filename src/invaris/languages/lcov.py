"""Shared LCOV coverage report parser and repo-relative path resolution."""

from __future__ import annotations

from pathlib import Path

from invaris.languages.protocol import CoverageReport


def resolve_reported_path(raw: str, base_dir: Path, repo_root: Path) -> str | None:
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        base = base_dir.resolve()
        path = next((d / raw for d in (base, *base.parents) if (d / raw).exists()), base / raw)
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def parse_lcov(payload: str, repo_root: Path, base_dir: Path | None = None) -> CoverageReport:
    base = base_dir or repo_root
    covered: dict[str, set[int]] = {}
    executable: dict[str, set[int]] = {}
    arcs: dict[str, set[tuple[int, int]]] = {}
    current: str | None = None
    seen_record = False
    for raw in payload.splitlines():
        line = raw.strip()
        if line.startswith("SF:"):
            seen_record = True
            current = resolve_reported_path(line[3:].strip(), base, repo_root)
            if current is not None:
                covered.setdefault(current, set())
                executable.setdefault(current, set())
                arcs.setdefault(current, set())
        elif line == "end_of_record":
            current = None
        elif current is None:
            continue
        elif line.startswith("DA:"):
            fields = line[3:].split(",")
            if len(fields) < 2:
                raise ValueError(f"malformed LCOV DA record: {line!r}")
            number, hits = int(fields[0]), int(float(fields[1]))
            executable[current].add(number)
            if hits > 0:
                covered[current].add(number)
        elif line.startswith("BRDA:"):
            fields = line[5:].split(",")
            if len(fields) == 4:
                number = int(fields[0])
                taken = fields[3]
                if taken != "-" and int(taken) > 0:
                    arcs[current].add((number, int(fields[2])))
    if not seen_record:
        raise ValueError("LCOV payload has no SF records")
    return CoverageReport(covered, executable, arcs, {})
