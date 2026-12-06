"""Spec verifiers over a `BlindEnvelope` and the pure fail-closed Gate 3 reduction."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from invaris.gate3.envelope import BlindEnvelope, Observation, run_bounded
from invaris.gate3.spec import Json, SpecCase
from invaris.primitives import GateInconclusive
from invaris.verdict import FAIL, INCONCLUSIVE, PASS

CaseStatus = Literal["pass", "fail", "inconclusive"]
MAX_DETAIL_CHARS = 300
MAX_VERIFIER_OUTPUT_BYTES = 262144
ISOLATION_NONE = "none"
ISOLATION_DECLARATIVE = "in-process"
MINIMAL_PATH = ("/usr/bin", "/bin")
SANDBOX_BINARIES = {"darwin": "sandbox-exec", "linux": "bwrap"}


@dataclass(frozen=True)
class CaseVerdict:
    case_id: str
    status: CaseStatus
    detail: str = ""


@dataclass(frozen=True)
class VerifierOutcome:
    provider: str
    isolation: str
    verdicts: tuple[CaseVerdict, ...] = ()
    failure: GateInconclusive | None = None


@dataclass(frozen=True)
class Gate3Verdict:
    verdict: str
    rule: str
    summary: str
    failing_ids: tuple[str, ...] = ()


class SpecVerifier(Protocol):
    name: str

    def verify(self, envelope: BlindEnvelope, *, timeout_s: float) -> VerifierOutcome: ...


def json_equal(left: Json, right: Json) -> bool:
    """Structural JSON equality that never conflates booleans with numbers."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(json_equal(left[k], right[k]) for k in left)
    return type(left) is type(right) and left == right


def _judge_case(case: SpecCase, obs: Observation) -> CaseVerdict:
    expect = case.expect
    if expect.is_empty:
        return CaseVerdict(case.id, "inconclusive", "case declares no expectation")
    if obs.timed_out:
        return CaseVerdict(case.id, "inconclusive", "case timed out before producing output")
    if expect.raises is not None and obs.raised != expect.raises:
        return CaseVerdict(case.id, "fail", f"expected raise {expect.raises}, saw {obs.raised}")
    if expect.raises is None and obs.raised is not None:
        return CaseVerdict(case.id, "fail", f"unexpected raise {obs.raised}")
    if expect.exit_code is not None and obs.exit_code != expect.exit_code:
        return CaseVerdict(
            case.id, "fail", f"expected exit code {expect.exit_code}, saw {obs.exit_code}"
        )
    if expect.stdout_equals is not None and obs.stdout != expect.stdout_equals:
        return CaseVerdict(case.id, "fail", "stdout differs from the declared exact output")
    for needle in expect.stdout_contains:
        if needle not in obs.stdout:
            return CaseVerdict(case.id, "fail", f"stdout does not contain {needle!r}")
    if expect.json_equals is not None:
        try:
            actual: Json = json.loads(obs.stdout)
        except json.JSONDecodeError:
            return CaseVerdict(case.id, "fail", "stdout is not valid JSON")
        if not json_equal(actual, expect.json_equals.value):
            return CaseVerdict(case.id, "fail", "JSON output differs from the declared value")
    return CaseVerdict(case.id, "pass")


class DeclarativeOracleVerifier:
    """Deterministic comparison of observations against the spec's declared expectations."""

    name = "declarative"

    def verify(self, envelope: BlindEnvelope, *, timeout_s: float) -> VerifierOutcome:
        by_case = {o.case_id: o for o in envelope.observations}
        verdicts: list[CaseVerdict] = []
        for case in envelope.cases:
            obs = by_case.get(case.id)
            if obs is None:
                verdicts.append(CaseVerdict(case.id, "inconclusive", "no observation recorded"))
            else:
                verdicts.append(_judge_case(case, obs))
        return VerifierOutcome(self.name, ISOLATION_DECLARATIVE, tuple(verdicts))


def _as_status(value: object) -> CaseStatus | None:
    if value == "pass":
        return "pass"
    if value == "fail":
        return "fail"
    if value == "inconclusive":
        return "inconclusive"
    return None


def parse_verifier_output(raw: str) -> tuple[CaseVerdict, ...]:
    """Strict structural parse of `{"cases": [{"id", "status", "detail"}]}`."""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GateInconclusive(
            "verifier_invalid_output", f"verifier stdout is not JSON: {exc}"
        ) from exc
    cases = payload.get("cases") if isinstance(payload, dict) else None
    if not isinstance(cases, list):
        raise GateInconclusive("verifier_invalid_output", "verifier JSON lacks a `cases` array")
    out: list[CaseVerdict] = []
    for entry in cases:
        if not isinstance(entry, dict):
            raise GateInconclusive(
                "verifier_invalid_output", "each verifier case must be an object"
            )
        case_id, status, detail = entry.get("id"), entry.get("status"), entry.get("detail", "")
        if not isinstance(case_id, str) or not isinstance(detail, str):
            raise GateInconclusive(
                "verifier_invalid_output", "case `id` and `detail` must be strings"
            )
        parsed = _as_status(status)
        if parsed is None:
            raise GateInconclusive("verifier_invalid_output", f"invalid case status {status!r}")
        out.append(CaseVerdict(case_id, parsed, detail[:MAX_DETAIL_CHARS]))
    return tuple(out)


def find_sandbox(path: str | None) -> tuple[str, str] | None:
    """Return `(kind, absolute_binary)` for the platform's OS sandbox, or None when absent."""
    name = SANDBOX_BINARIES.get(sys.platform)
    if name is None:
        return None
    found = shutil.which(name, path=path)
    return (name, found) if found else None


def _sandbox_wrapper(
    kind: str, binary: str, work: Path, protected_roots: Sequence[Path]
) -> list[str]:
    roots = sorted({str(p.resolve()) for p in protected_roots})
    work_real = str(work.resolve())
    if kind == "sandbox-exec":
        denies = "".join(f'(deny file-read* (subpath "{r}"))' for r in roots)
        profile = (
            "(version 1)(allow default)(deny network*)"
            f'{denies}(deny file-write* (require-all (require-not (subpath "{work_real}")) '
            '(require-not (literal "/dev/null"))))'
        )
        return [binary, "-p", profile]
    masks = [arg for r in roots for arg in ("--tmpfs", r)]
    return [
        binary,
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--bind",
        work_real,
        work_real,
        *masks,
        "--unshare-net",
        "--die-with-parent",
        "--chdir",
        work_real,
    ]


class CommandVerifier:
    """External verifier fed the envelope on stdin from an empty directory with a scrubbed env."""

    name = "command"

    def __init__(
        self,
        argv: Sequence[str],
        *,
        require_sandbox: bool = False,
        protected_roots: Sequence[Path] = (),
        lookup_path: str | None = None,
    ) -> None:
        self._argv = tuple(argv)
        self._require_sandbox = require_sandbox
        self._protected_roots = tuple(protected_roots)
        self._lookup_path = lookup_path if lookup_path is not None else os.environ.get("PATH")

    def verify(self, envelope: BlindEnvelope, *, timeout_s: float) -> VerifierOutcome:
        sandbox = find_sandbox(self._lookup_path)
        if sandbox is None and self._require_sandbox:
            return self._failed(
                ISOLATION_NONE,
                GateInconclusive(
                    "sandbox_unavailable",
                    "require_sandbox is set but no OS sandbox binary (sandbox-exec or bwrap) "
                    "was found",
                ),
            )
        exe = shutil.which(self._argv[0], path=self._lookup_path)
        if exe is None:
            return self._failed(
                ISOLATION_NONE,
                GateInconclusive("verifier_missing", f"verifier binary not found: {self._argv[0]}"),
            )
        isolation = sandbox[0] if sandbox is not None else ISOLATION_NONE
        with tempfile.TemporaryDirectory(prefix="invaris-g3-verifier-") as work:
            work_dir = Path(work)
            wrap = (
                _sandbox_wrapper(sandbox[0], sandbox[1], work_dir, self._protected_roots)
                if sandbox is not None
                else []
            )
            env = {"PATH": os.pathsep.join([str(Path(exe).parent), *MINIMAL_PATH])}
            res = run_bounded(
                [exe, *self._argv[1:]],
                cwd=work_dir,
                env=env,
                stdin_text=envelope.to_wire(),
                timeout_s=timeout_s,
                max_bytes=MAX_VERIFIER_OUTPUT_BYTES,
                wrap=wrap,
            )
        if res.error:
            return self._failed(isolation, GateInconclusive("verifier_crashed", res.error))
        if res.timed_out:
            return self._failed(
                isolation,
                GateInconclusive("verifier_timeout", f"verifier exceeded {timeout_s:g}s"),
            )
        if res.returncode != 0:
            return self._failed(
                isolation,
                GateInconclusive("verifier_crashed", f"verifier exited with {res.returncode}"),
            )
        try:
            verdicts = parse_verifier_output(res.stdout)
        except GateInconclusive as exc:
            return self._failed(isolation, exc)
        return VerifierOutcome(self.name, isolation, verdicts)

    def _failed(self, isolation: str, failure: GateInconclusive) -> VerifierOutcome:
        return VerifierOutcome(self.name, isolation, failure=failure)


def aggregate_gate3(expected_ids: frozenset[str], outcome: VerifierOutcome) -> Gate3Verdict:
    """Pure fail-closed reduction: only a complete, all-pass, non-empty case set yields PASS."""
    if outcome.failure is not None:
        return Gate3Verdict(INCONCLUSIVE, outcome.failure.rule, outcome.failure.summary)
    if not expected_ids:
        return Gate3Verdict(INCONCLUSIVE, "no_cases", "the spec declares no cases")
    got = [v.case_id for v in outcome.verdicts]
    if len(got) != len(set(got)) or frozenset(got) != expected_ids:
        missing = sorted(expected_ids - set(got))
        unknown = sorted(set(got) - expected_ids)
        return Gate3Verdict(
            INCONCLUSIVE,
            "case_set_mismatch",
            f"verifier case ids do not match the spec (missing={missing}, unknown={unknown})",
        )
    failed = tuple(v.case_id for v in outcome.verdicts if v.status == "fail")
    if failed:
        return Gate3Verdict(FAIL, "spec_violation", f"{len(failed)} case(s) failed", failed)
    undecided = tuple(v.case_id for v in outcome.verdicts if v.status == "inconclusive")
    if undecided:
        return Gate3Verdict(
            INCONCLUSIVE,
            "case_inconclusive",
            f"{len(undecided)} case(s) could not be decided",
            undecided,
        )
    return Gate3Verdict(PASS, "", f"all {len(got)} case(s) passed")
