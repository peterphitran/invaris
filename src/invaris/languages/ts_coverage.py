"""Istanbul and V8 coverage parsers plus Jest/Vitest result parsing."""

from __future__ import annotations

import bisect
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from itertools import takewhile
from pathlib import Path
from typing import Final
from urllib.parse import unquote, urlparse

from invaris.languages.protocol import CoverageReport
from invaris.languages.ts_lexer import executable_lines, line_starts, scan, utf16_converter
from invaris.paths import to_repo_rel_posix
from invaris.verdict import (
    Assertion,
    AssertionDiff,
    AssertionValues,
    Finding,
    FindingKind,
    make_root_cause_hash,
)

MAX_FAILURE_FINDINGS: Final = 25
MAX_DETAIL_CHARS: Final = 4000
MAX_SUMMARY_VALUE_CHARS: Final = 80
_VALUE_LINE_RE: Final = re.compile(r"^(?P<side>Expected|Received)(?: [a-z ]+)?: ?(?P<value>.*)$")
_DIFF_LEGEND_RE: Final = re.compile(r"^[-+] (?:Expected|Received)\s+[-+] \d+$")
_STACK_LINE_RE: Final = re.compile(r"^\s+at \S")
_IGNORED_SEGMENT: Final = "node_modules"
_VITEST_TOTALS_RE: Final = re.compile(r"^\s*Tests\s+(?P<body>.+)$", re.MULTILINE)
_JEST_TOTALS_RE: Final = re.compile(r"^\s*Tests:\s+(?P<body>.+)$", re.MULTILINE)
_COUNT_RE: Final = re.compile(r"(?P<n>\d+)\s+(?P<label>failed|passed|skipped|todo|total)")
_PARENTHESISED_TOTAL_RE: Final = re.compile(r"\((?P<n>\d+)\)\s*$")
_BUN_PASS_RE: Final = re.compile(r"^\s*(?P<n>\d+)\s+pass\s*$", re.MULTILINE)
_BUN_FAIL_RE: Final = re.compile(r"^\s*(?P<n>\d+)\s+fail\s*$", re.MULTILINE)
_BUN_ERROR_RE: Final = re.compile(r"^\s*(?P<n>\d+)\s+error\s*$", re.MULTILINE)
_BUN_FAIL_LINE_RE: Final = re.compile(
    r"^\(fail\)\s+(?P<name>.+?)(?:\s+\[[^\]]+\])?\s*$", re.MULTILINE
)


class CoverageFormatError(ValueError):
    pass


def _load_object(payload: str, what: str) -> Mapping[str, object]:
    try:
        data = json.loads(payload)
    except ValueError as exc:
        raise CoverageFormatError(f"{what} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CoverageFormatError(f"{what} must be a JSON object")
    return data


def _line_of_location(location: object) -> int | None:
    if not isinstance(location, Mapping):
        return None
    start = location.get("start")
    if not isinstance(start, Mapping):
        return None
    line = start.get("line")
    return line if isinstance(line, int) and line > 0 else None


def _counts(raw: object) -> dict[str, list[int]]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, list[int]] = {}
    for key, value in raw.items():
        if isinstance(value, list):
            out[str(key)] = [int(v) if isinstance(v, (int, float)) else 0 for v in value]
        elif isinstance(value, (int, float)):
            out[str(key)] = [int(value)]
    return out


def parse_istanbul_coverage_json(payload: str, repo_root: Path) -> CoverageReport:
    files = _load_object(payload, "Istanbul coverage")
    covered: dict[str, set[int]] = {}
    executable: dict[str, set[int]] = {}
    arcs: dict[str, set[tuple[int, int]]] = {}
    for raw_path, entry in files.items():
        if not isinstance(entry, Mapping):
            continue
        rel = to_repo_rel_posix(str(entry.get("path") or raw_path), repo_root)
        if not rel or rel.startswith("/") or rel.startswith("../"):
            continue
        statement_map = entry.get("statementMap")
        hits = _counts(entry.get("s"))
        lines_hit: dict[int, int] = {}
        if isinstance(statement_map, Mapping):
            for sid, location in statement_map.items():
                line = _line_of_location(location)
                if line is None:
                    continue
                count = hits.get(str(sid), [0])[0]
                lines_hit[line] = max(lines_hit.get(line, 0), count)
        covered[rel] = {line for line, count in lines_hit.items() if count > 0}
        executable[rel] = set(lines_hit)
        taken: set[tuple[int, int]] = set()
        branch_map = entry.get("branchMap")
        branch_hits = _counts(entry.get("b"))
        if isinstance(branch_map, Mapping):
            for bid, branch in branch_map.items():
                if not isinstance(branch, Mapping):
                    continue
                decision_line = branch.get("line")
                locations = branch.get("locations")
                if not isinstance(locations, list):
                    continue
                counts = branch_hits.get(str(bid), [])
                for position, location in enumerate(locations):
                    arm_line = _line_of_location(location)
                    origin = decision_line if isinstance(decision_line, int) else arm_line
                    if (
                        origin is not None
                        and arm_line is not None
                        and position < len(counts)
                        and counts[position] > 0
                    ):
                        taken.add((origin, arm_line))
        arcs[rel] = taken
    return CoverageReport(covered, executable, arcs, {})


@dataclass(frozen=True)
class _Range:
    start: int
    end: int
    count: int


def _path_from_url(url: str) -> Path | None:
    if url.startswith("file:"):
        parsed = urlparse(url)
        return Path(unquote(parsed.path))
    if url.startswith("/"):
        return Path(url)
    return None


def _innermost_count(ranges: list[_Range], offset: int) -> int:
    best: _Range | None = None
    for candidate in ranges:
        if candidate.start <= offset < candidate.end and (
            best is None or candidate.end - candidate.start <= best.end - best.start
        ):
            best = candidate
    return best.count if best is not None else 0


def parse_v8_coverage_json(payload: str, repo_root: Path) -> CoverageReport:
    document = _load_object(payload, "V8 coverage")
    results = document.get("result")
    if not isinstance(results, list):
        raise CoverageFormatError("V8 coverage is missing the `result` array")
    root = repo_root.resolve()
    covered: dict[str, set[int]] = {}
    executable: dict[str, set[int]] = {}
    arcs: dict[str, set[tuple[int, int]]] = {}
    for script in results:
        if not isinstance(script, Mapping):
            continue
        path = _path_from_url(str(script.get("url", "")))
        if path is None:
            continue
        rel = to_repo_rel_posix(str(path), root)
        if not rel or rel.startswith(("/", "../")) or _IGNORED_SEGMENT in rel.split("/"):
            continue
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        ranges: list[_Range] = []
        block_arcs: set[tuple[int, int]] = set()
        to_utf16 = utf16_converter(source)
        starts = [to_utf16(s) for s in line_starts(source)]
        for function in script.get("functions") or ():
            if not isinstance(function, Mapping):
                continue
            for position, raw in enumerate(function.get("ranges") or ()):
                if not isinstance(raw, Mapping):
                    continue
                start, end, count = raw.get("startOffset"), raw.get("endOffset"), raw.get("count")
                if not (isinstance(start, int) and isinstance(end, int) and isinstance(count, int)):
                    continue
                ranges.append(_Range(start, end, count))
                if position > 0 and count > 0:
                    block_arcs.add(
                        (
                            bisect.bisect_right(starts, start),
                            bisect.bisect_right(starts, max(start, end - 1)),
                        )
                    )
        code_lines = executable_lines(source, scan(source))
        line_hits = {
            line: _innermost_count(ranges, to_utf16(offset)) for line, offset in code_lines.items()
        }
        executable[rel] = set(line_hits)
        covered[rel] = {line for line, count in line_hits.items() if count > 0}
        arcs[rel] = block_arcs
    return CoverageReport(covered, executable, arcs, {})


@dataclass(frozen=True)
class TestId:
    __test__ = False

    file: str
    filter_name: str


@dataclass(frozen=True)
class TestFailure:
    __test__ = False

    finding: Finding
    rerunnable: TestId | None


@dataclass(frozen=True)
class TestResults:
    __test__ = False

    total: int
    passed: int
    failed: int
    suite_errors: int
    failures: list[TestFailure] = field(default_factory=list)
    failing_files: list[str] = field(default_factory=list)
    failing_tests: list[str] = field(default_factory=list)

    @property
    def any_failure(self) -> bool:
        return self.failed > 0 or self.suite_errors > 0

    @property
    def findings(self) -> list[Finding]:
        return [failure.finding for failure in self.failures]


def _message_text(messages: object) -> str:
    if isinstance(messages, list) and messages:
        return str(messages[0])
    return messages if isinstance(messages, str) else ""


def _split_first_line(message: str) -> tuple[str, list[str]]:
    lines = message.splitlines()
    for index, line in enumerate(lines):
        if line.strip():
            return line.strip(), lines[index + 1 :]
    return "", []


def _read_assertion(message: str) -> Assertion | None:
    """Read the diff, or the expected and received values, that follow a matcher's first line.

    Bun and Jest print a diff with a `- Expected  - 1` and `+ Received  + 1` legend, or
    `Expected: 4` and `Received: 3`. Returns None when the message has neither.
    """
    body = takewhile(lambda line: not _STACK_LINE_RE.match(line), _split_first_line(message)[1])
    lines = [line.rstrip() for line in body]
    return _read_diff(lines) or _read_values(lines)


def _read_diff(lines: list[str]) -> AssertionDiff | None:
    legend = [line for line in lines if _DIFF_LEGEND_RE.match(line)]
    if len(legend) != 2:
        return None
    diff = "\n".join(line for line in lines if line not in legend).strip("\n")
    return AssertionDiff(_capped(diff)) if diff else None


def _read_values(lines: list[str]) -> AssertionValues | None:
    """Read each side's first value line and the non-blank lines it runs on to."""
    values: dict[str, str] = {}
    for index, line in enumerate(lines):
        match = _VALUE_LINE_RE.match(line)
        if match is None or match.group("side").lower() in values:
            continue
        rest = takewhile(lambda more: more and not _VALUE_LINE_RE.match(more), lines[index + 1 :])
        values[match.group("side").lower()] = _capped("\n".join([match.group("value"), *rest]))
    if values.keys() != {"expected", "received"}:
        return None
    return AssertionValues(values["expected"], values["received"])


def _capped(text: str) -> str:
    return text[:MAX_DETAIL_CHARS]


def _short(text: str) -> str:
    flat = " ".join(text.split())
    if len(flat) <= MAX_SUMMARY_VALUE_CHARS:
        return flat
    return flat[: MAX_SUMMARY_VALUE_CHARS - 3] + "..."


def _assertion_note(assertion: Assertion | None) -> str:
    if isinstance(assertion, AssertionDiff):
        changed = [line for line in assertion.diff.splitlines() if line.startswith(("-", "+"))]
        return f"diff (- expected, + received): {_short(' '.join(changed))}"
    if isinstance(assertion, AssertionValues):
        return f"expected {_short(assertion.expected)}, received {_short(assertion.received)}"
    return ""


def _test_failure(
    rel: str, name: str, message: str, kind: str, rule: str, rerunnable: TestId | None
) -> TestFailure:
    detail = _split_first_line(message)[0]
    assertion = _read_assertion(message) if kind != "suite" else None
    label = (f"{name}: {detail}" if detail else name)[:240]
    note = _assertion_note(assertion)
    sample = rerunnable.filter_name if rerunnable is not None else name
    finding_kind: FindingKind = "collection_error" if kind == "suite" else "test_failure"
    finding = Finding(
        gate=1,
        kind=finding_kind,
        attribution="patch_introduced",
        location=rel,
        rule=rule,
        summary=(f"{label}; {note}" if note else label)[:240],
        file_path=rel,
        root_cause_hash=make_root_cause_hash("1", finding_kind, rule, rel, label),
        sample_tests=[f"{rel}::{sample}"] if kind != "suite" else [],
        assertion=assertion,
    )
    return TestFailure(finding, rerunnable)


def parse_test_results_json(payload: str, repo_root: Path) -> TestResults:
    data = _load_object(payload, "test results")
    suites = data.get("testResults")
    if not isinstance(suites, list):
        raise CoverageFormatError("test results are missing `testResults`")
    failures: list[TestFailure] = []
    failing_files: list[str] = []
    failing_tests: list[str] = []
    total = passed = failed = suite_errors = 0
    for suite in suites:
        if not isinstance(suite, Mapping):
            continue
        rel = to_repo_rel_posix(
            str(suite.get("name") or suite.get("testFilePath") or ""), repo_root
        )
        assertions = [a for a in suite.get("assertionResults") or () if isinstance(a, Mapping)]
        suite_failed = False
        for assertion in assertions:
            status = str(assertion.get("status", ""))
            if status in ("pending", "skipped", "todo", "disabled"):
                continue
            total += 1
            name = str(assertion.get("fullName") or assertion.get("title") or "test")
            if status == "passed":
                passed += 1
                continue
            failed += 1
            suite_failed = True
            failing_tests.append(f"{rel}::{name}")
            if len(failures) < MAX_FAILURE_FINDINGS:
                failures.append(
                    _test_failure(
                        rel,
                        name,
                        _message_text(assertion.get("failureMessages")),
                        "test",
                        "test_failure",
                        TestId(rel, name) if rel else None,
                    )
                )
        if str(suite.get("status", "")) == "failed" and not suite_failed:
            suite_errors += 1
            suite_failed = True
            if len(failures) < MAX_FAILURE_FINDINGS:
                failures.append(
                    _test_failure(
                        rel,
                        "test suite failed to run",
                        _message_text(suite.get("message")),
                        "suite",
                        "collection_error",
                        None,
                    )
                )
        if suite_failed and rel not in failing_files:
            failing_files.append(rel)
    return TestResults(total, passed, failed, suite_errors, failures, failing_files, failing_tests)


def _junit_testcases(
    element: ET.Element, describes: tuple[str, ...] = ()
) -> Iterator[tuple[ET.Element, tuple[str, ...]]]:
    """Bun nests one testsuite per describe block inside the file's testsuite, whose name is the
    file. Its `classname` lists the blocks innermost first, so it is not used.
    """
    for child in element:
        if child.tag == "testcase":
            yield child, describes
        elif child.tag == "testsuite":
            name = (child.attrib.get("name") or "").strip()
            inner = (
                describes if not name or name == child.attrib.get("file") else (*describes, name)
            )
            yield from _junit_testcases(child, inner)


def parse_junit_results_xml(payload: str, repo_root: Path) -> TestResults:
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as exc:
        raise CoverageFormatError(f"JUnit test results are not valid XML: {exc}") from exc
    failures: list[TestFailure] = []
    failing_files: list[str] = []
    failing_tests: list[str] = []
    total = passed = failed = 0
    for testcase, describes in _junit_testcases(root):
        if testcase.find("skipped") is not None:
            continue
        total += 1
        raw_file = testcase.attrib.get("file") or ""
        rel = to_repo_rel_posix(raw_file, repo_root) if raw_file else ""
        tc_name = (testcase.attrib.get("name") or "test").strip()
        name = " > ".join((*describes, tc_name))
        problem = testcase.find("failure")
        if problem is None:
            problem = testcase.find("error")
        if problem is None:
            passed += 1
            continue
        failed += 1
        label = f"{rel}::{name}" if rel else name
        failing_tests.append(label)
        if rel and rel not in failing_files:
            failing_files.append(rel)
        if len(failures) < MAX_FAILURE_FINDINGS:
            message = problem.attrib.get("message") or problem.text or ""
            rerunnable = TestId(rel, " ".join((*describes, tc_name))) if rel else None
            failures.append(
                _test_failure(rel or "tests", name, message, "test", "test_failure", rerunnable)
            )
    return TestResults(total, passed, failed, 0, failures, failing_files, failing_tests)


def parse_test_summary_text(output: str) -> TestResults | None:
    for pattern in (_JEST_TOTALS_RE, _VITEST_TOTALS_RE):
        match = pattern.search(output)
        if match is None:
            continue
        body = match.group("body")
        counts = {m.group("label"): int(m.group("n")) for m in _COUNT_RE.finditer(body)}
        if not counts:
            continue
        passed = counts.get("passed", 0)
        failed = counts.get("failed", 0)
        total = counts.get("total")
        if total is None:
            paren = _PARENTHESISED_TOTAL_RE.search(body.strip())
            total = int(paren.group("n")) if paren else passed + failed
        return TestResults(total, passed, failed, 0)
    pass_m = _BUN_PASS_RE.search(output)
    fail_m = _BUN_FAIL_RE.search(output)
    if pass_m is not None or fail_m is not None:
        passed = int(pass_m.group("n")) if pass_m else 0
        failed = int(fail_m.group("n")) if fail_m else 0
        err_m = _BUN_ERROR_RE.search(output)
        errors = int(err_m.group("n")) if err_m else 0
        failing_tests = [m.group("name").strip() for m in _BUN_FAIL_LINE_RE.finditer(output)]
        suite_errors = errors if errors > 0 and not failing_tests else 0
        test_failures = max(0, failed - suite_errors) if suite_errors else failed
        failures: list[TestFailure] = [
            _test_failure("tests", name, "", "test", "test_failure", None)
            for name in failing_tests[:MAX_FAILURE_FINDINGS]
        ]
        if suite_errors and not failures:
            failures.append(
                _test_failure(
                    "tests", "test suite failed to run", "", "suite", "collection_error", None
                )
            )
        total = passed + test_failures + suite_errors
        return TestResults(total, passed, test_failures, suite_errors, failures, [], failing_tests)
    return None
