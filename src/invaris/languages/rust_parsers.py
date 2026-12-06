"""Pure parsers for cargo diagnostics, llvm-cov exports, LCOV, and cargo test summaries."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from invaris.languages.protocol import CoverageReport
from invaris.paths import normalize_posix_path
from invaris.verdict import Attribution, Finding, FindingKind

ERROR_LEVELS = frozenset({"error", "error: internal compiler error"})
SUMMARY_NOISE = re.compile(r"^(aborting due to|could not compile)", re.IGNORECASE)
MAX_SAMPLE_TESTS = 10

_CARGO_RESULT = re.compile(
    r"test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored"
)
_NEXTEST_SUMMARY = re.compile(r"Summary \[[^\]]*\]\s+(\d+) tests? run: (.*)")
_NEXTEST_COUNT = re.compile(r"(\d+) (passed|failed|timed out|skipped)")
_CARGO_FAILED_TEST = re.compile(r"^test (\S+) \.\.\. FAILED$", re.MULTILINE)
_NEXTEST_FAILED_TEST = re.compile(
    r"^\s*(?:FAIL|TIMEOUT|SIGABRT|SIGSEGV)\s+\[[^\]]*\]\s+(.+?)\s*$", re.MULTILINE
)
_ARROW_LOCATION = re.compile(r"-->\s+(\S+?):(\d+):\d+")
_COMPILE_FAILURE = re.compile(r"could not compile|error\[E\d+\]|^error: ", re.MULTILINE)


@dataclass(frozen=True)
class TestSummary:
    __test__ = False

    passed: int
    failed: int
    ignored: int
    failing_names: tuple[str, ...] = ()
    found: bool = True

    @property
    def total(self) -> int:
        return self.passed + self.failed


@dataclass(frozen=True)
class CargoDiagnostics:
    findings: list[Finding] = field(default_factory=list)
    messages_seen: int = 0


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


def _primary_span(spans: object) -> Mapping[str, object] | None:
    if not isinstance(spans, list):
        return None
    dicts = [s for s in spans if isinstance(s, dict)]
    for span in dicts:
        if span.get("is_primary"):
            return span
    return dicts[0] if dicts else None


def parse_cargo_diagnostics(
    stdout: str,
    repo_root: Path,
    base_dir: Path,
    changed_paths: Collection[str],
    *,
    gate: int,
    kind: FindingKind,
) -> CargoDiagnostics:
    findings: list[Finding] = []
    seen: set[tuple[str, int | None, str, str]] = set()
    messages = 0
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict) or payload.get("reason") != "compiler-message":
            continue
        message = payload.get("message")
        if not isinstance(message, dict):
            continue
        messages += 1
        if message.get("level") not in ERROR_LEVELS:
            continue
        text = str(message.get("message") or "")
        if SUMMARY_NOISE.match(text):
            continue
        code_obj = message.get("code")
        code = str(code_obj.get("code")) if isinstance(code_obj, dict) else ""
        span = _primary_span(message.get("spans"))
        rel = ""
        line_no: int | None = None
        if span is not None:
            rel = resolve_reported_path(str(span.get("file_name") or ""), base_dir, repo_root) or ""
            raw_line_no = span.get("line_start")
            if isinstance(raw_line_no, int) and raw_line_no > 0:
                line_no = raw_line_no
        key = (rel, line_no, code, text)
        if key in seen:
            continue
        seen.add(key)
        attribution: Attribution = "patch_introduced" if rel and rel in changed_paths else "unknown"
        findings.append(
            Finding(
                gate=gate,
                kind=kind,
                attribution=attribution,
                location=f"{rel}:{line_no}" if rel and line_no else rel,
                rule=code or "rustc_error",
                summary=text[:240],
                file_path=rel,
                line_no=line_no if rel else None,
            )
        )
    return CargoDiagnostics(findings, messages)


def parse_test_summary(output: str) -> TestSummary:
    passed = failed = ignored = 0
    found = False
    for m in _CARGO_RESULT.finditer(output):
        found = True
        passed += int(m.group(1))
        failed += int(m.group(2))
        ignored += int(m.group(3))
    for m in _NEXTEST_SUMMARY.finditer(output):
        found = True
        counts = {name: int(num) for num, name in _NEXTEST_COUNT.findall(m.group(2))}
        passed += counts.get("passed", 0)
        failed += counts.get("failed", 0) + counts.get("timed out", 0)
        ignored += counts.get("skipped", 0)
    names = tuple(dict.fromkeys(_failing_test_names(output)))
    return TestSummary(passed, failed, ignored, names, found)


def _failing_test_names(output: str) -> list[str]:
    names = [m.group(1) for m in _CARGO_FAILED_TEST.finditer(output)]
    for m in _NEXTEST_FAILED_TEST.finditer(output):
        parts = m.group(1).split()
        names.append(parts[-1] if parts else m.group(1))
    return names


def compile_error_paths(output: str) -> set[str]:
    return {normalize_posix_path(m.group(1)) for m in _ARROW_LOCATION.finditer(output)}


def compile_failed(output: str) -> bool:
    return bool(_COMPILE_FAILURE.search(output))


def compile_errors_touch(output: str, rel_paths: Collection[str]) -> bool:
    wanted = [normalize_posix_path(p) for p in rel_paths]
    for reported in compile_error_paths(output):
        for rel in wanted:
            if reported == rel or rel.endswith("/" + reported) or reported.endswith("/" + rel):
                return True
    return False


@dataclass(frozen=True)
class _Segment:
    line: int
    col: int
    count: int
    has_count: bool
    region_entry: bool
    gap: bool


def _segments(raw: object) -> list[_Segment]:
    parsed: list[_Segment] = []
    if not isinstance(raw, list):
        return parsed
    for item in raw:
        if isinstance(item, list) and len(item) >= 5:
            gap = bool(item[5]) if len(item) > 5 else False
            parsed.append(
                _Segment(
                    int(item[0]), int(item[1]), int(item[2]), bool(item[3]), bool(item[4]), gap
                )
            )
    parsed.sort(key=lambda seg: (seg.line, seg.col))
    return parsed


def _line_counts(segments: list[_Segment]) -> dict[int, int]:
    starts: dict[int, list[_Segment]] = {}
    for seg in segments:
        starts.setdefault(seg.line, []).append(seg)
    if not starts:
        return {}
    counts: dict[int, int] = {}
    wrapped: _Segment | None = None
    for number in range(min(starts), max(starts) + 1):
        here = starts.get(number, [])
        entries = [s for s in here if s.has_count and not s.gap]
        carried = wrapped if wrapped is not None and wrapped.has_count and not wrapped.gap else None
        skipped = bool(here) and not here[0].has_count and here[0].region_entry
        if not skipped and (entries or carried is not None):
            candidates = [s.count for s in entries if s.region_entry]
            if carried is not None:
                candidates.append(carried.count)
            counts[number] = max(candidates or [s.count for s in entries])
        if here:
            wrapped = here[-1]
    return counts


def _repo_relative(raw: str, base_dir: Path, repo_root: Path) -> str | None:
    return resolve_reported_path(raw.strip(), base_dir, repo_root)


def parse_llvm_cov_json(
    payload: str, repo_root: Path, base_dir: Path | None = None
) -> CoverageReport:
    document = json.loads(payload)
    if not isinstance(document, dict) or not isinstance(document.get("data"), list):
        raise ValueError("llvm-cov export is missing a `data` array")
    base = base_dir or repo_root
    covered: dict[str, set[int]] = {}
    executable: dict[str, set[int]] = {}
    arcs: dict[str, set[tuple[int, int]]] = {}
    for export in document["data"]:
        if not isinstance(export, dict):
            continue
        for entry in export.get("files") or ():
            if not isinstance(entry, dict):
                continue
            rel = _repo_relative(str(entry.get("filename") or ""), base, repo_root)
            if rel is None:
                continue
            counts = _line_counts(_segments(entry.get("segments")))
            covered.setdefault(rel, set()).update(n for n, c in counts.items() if c > 0)
            executable.setdefault(rel, set()).update(counts)
            file_arcs = arcs.setdefault(rel, set())
            for branch in entry.get("branches") or ():
                if isinstance(branch, list) and len(branch) >= 6:
                    line = int(branch[0])
                    if int(branch[4]) > 0:
                        file_arcs.add((line, 0))
                    if int(branch[5]) > 0:
                        file_arcs.add((line, 1))
    return CoverageReport(covered, executable, arcs, {})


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
            current = _repo_relative(line[3:], base, repo_root)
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


def _json_document(text: str) -> str | None:
    if text.startswith("{"):
        try:
            json.loads(text)
        except json.JSONDecodeError:
            pass
        else:
            return text
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and '"data"' in stripped:
            return stripped
    return None


def parse_coverage_payload(
    payload: str, repo_root: Path, base_dir: Path | None = None
) -> CoverageReport:
    text = payload.strip()
    if not text:
        raise ValueError("coverage output is empty")
    document = _json_document(text)
    if document is not None:
        return parse_llvm_cov_json(document, repo_root, base_dir)
    return parse_lcov(text, repo_root, base_dir)


def merge_coverage(reports: list[CoverageReport]) -> CoverageReport:
    covered: dict[str, set[int]] = {}
    executable: dict[str, set[int]] = {}
    arcs: dict[str, set[tuple[int, int]]] = {}
    impact: dict[str, set[str]] = {}
    for report in reports:
        for path, lines in report.covered_lines.items():
            covered.setdefault(path, set()).update(lines)
        for path, lines in report.executable_lines.items():
            executable.setdefault(path, set()).update(lines)
        for path, branch_arcs in report.branch_arcs.items():
            arcs.setdefault(path, set()).update(branch_arcs)
        for path, tests in report.test_impact.items():
            impact.setdefault(path, set()).update(tests)
    return CoverageReport(covered, executable, arcs, impact)
