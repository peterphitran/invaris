"""Black-box case execution, signature-only manifest, and the allowlisted `BlindEnvelope`."""

from __future__ import annotations

import ast
import json
import os
import re
import signal
import subprocess
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from invaris.contract import Contract, matches_any_glob
from invaris.gate3.spec import (
    CallEntrypoint,
    CliEntrypoint,
    Json,
    SpecCase,
    SpecContract,
)
from invaris.primitives import GateInconclusive
from invaris.snapshot import Snapshot

ENVELOPE_SCHEMA = 1
MAX_STREAM_BYTES = 4096
MIN_LEAK_LINE_CHARS = 24
KILL_GRACE_S = 5.0
PYTHON_ALIASES = frozenset({"python", "python3"})
SOURCE_ROOTS = ("", "src")
TRACEBACK_FRAME = re.compile(r'^\s+File ".*", line \d+')
CARET_LINE = re.compile(r"^\s*[\^~]+\s*$")

CALL_DRIVER = """\
import importlib, json, sys
request = json.loads(sys.stdin.read())
channel = sys.stdout
sys.stdout = sys.stderr
module_name, _, qualname = request["target"].partition(":")
try:
    target = importlib.import_module(module_name)
    for part in qualname.split("."):
        target = getattr(target, part)
    result = target(*request["args"], **request["kwargs"])
except BaseException as exc:
    channel.write(json.dumps({"raised": type(exc).__name__}))
else:
    try:
        channel.write(json.dumps({"returned": result}, sort_keys=True))
    except (TypeError, ValueError):
        channel.write(json.dumps({"raised": "UnserializableResult"}))
"""


class BlindnessViolationError(GateInconclusive):
    """Changed production source would reach the verifier through the envelope."""

    def __init__(self, summary: str) -> None:
        super().__init__("blindness_violation", summary)


@dataclass(frozen=True)
class ProcessResult:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    error: str = ""


@dataclass(frozen=True)
class Observation:
    case_id: str
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    raised: str | None


@dataclass(frozen=True)
class BlindEnvelope:
    spec_id: str
    requirement_text: str
    interface_manifest: tuple[str, ...]
    cases: tuple[SpecCase, ...]
    observations: tuple[Observation, ...]

    @property
    def case_ids(self) -> frozenset[str]:
        return frozenset(c.id for c in self.cases)

    def to_wire(self) -> str:
        return json.dumps(
            {
                "schema": ENVELOPE_SCHEMA,
                "spec_id": self.spec_id,
                "requirement": self.requirement_text,
                "interface": list(self.interface_manifest),
                "cases": [_case_wire(c) for c in self.cases],
                "observations": [_observation_wire(o) for o in self.observations],
            },
            sort_keys=True,
        )

    def leak_surface(self) -> Iterator[str]:
        """Yield every free-text string a verifier could read, excluding the manifest."""
        yield self.spec_id
        yield self.requirement_text
        for case in self.cases:
            yield case.description
        for obs in self.observations:
            yield obs.stdout
            yield from _json_strings(obs.stdout)
            yield obs.stderr
            if obs.raised is not None:
                yield obs.raised


def _json_strings(text: str) -> Iterator[str]:
    try:
        value: Json = json.loads(text)
    except json.JSONDecodeError:
        return
    stack: list[Json] = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            yield node
        elif isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            stack.extend(node.values())


def _entrypoint_wire(entry: CliEntrypoint | CallEntrypoint) -> dict[str, Json]:
    if isinstance(entry, CliEntrypoint):
        return {"kind": "cli", "argv": list(entry.argv), "stdin": entry.stdin}
    return {
        "kind": "call",
        "target": entry.target,
        "args": list(entry.args),
        "kwargs": dict(entry.kwargs),
    }


def _case_wire(case: SpecCase) -> dict[str, Json]:
    expect = case.expect
    expect_wire: dict[str, Json] = {}
    if expect.exit_code is not None:
        expect_wire["exit_code"] = expect.exit_code
    if expect.stdout_contains:
        expect_wire["stdout_contains"] = list(expect.stdout_contains)
    if expect.stdout_equals is not None:
        expect_wire["stdout_equals"] = expect.stdout_equals
    if expect.json_equals is not None:
        expect_wire["json_equals"] = expect.json_equals.value
    if expect.raises is not None:
        expect_wire["raises"] = expect.raises
    return {
        "id": case.id,
        "description": case.description,
        "entrypoint": _entrypoint_wire(case.entrypoint),
        "expect": expect_wire,
    }


def _observation_wire(obs: Observation) -> dict[str, Json]:
    return {
        "case_id": obs.case_id,
        "exit_code": obs.exit_code,
        "stdout": obs.stdout,
        "stderr": obs.stderr,
        "timed_out": obs.timed_out,
        "raised": obs.raised,
    }


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass


def run_bounded(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    stdin_text: str,
    timeout_s: float,
    max_bytes: int = MAX_STREAM_BYTES,
    wrap: Sequence[str] = (),
) -> ProcessResult:
    """Run one process in its own session with capped output and a hard wall-clock timeout."""
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        try:
            proc = subprocess.Popen(
                [*wrap, *argv],
                cwd=cwd,
                env=dict(env),
                stdin=subprocess.PIPE,
                stdout=out_f,
                stderr=err_f,
                start_new_session=os.name == "posix",
            )
        except OSError as exc:
            return ProcessResult(None, "", "", error=f"cannot start {argv[0]}: {exc}")
        timed_out = False
        try:
            proc.communicate(input=stdin_text.encode("utf-8"), timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_group(proc)
            try:
                proc.wait(timeout=KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                pass
        except OSError as exc:
            _kill_group(proc)
            return ProcessResult(None, "", "", error=f"stdin delivery failed: {exc}")
        finally:
            _kill_group(proc)
        return ProcessResult(
            returncode=None if timed_out else proc.returncode,
            stdout=_read_capped(out_f, max_bytes),
            stderr=_read_capped(err_f, max_bytes),
            timed_out=timed_out,
        )


def _read_capped(stream: IO[bytes], max_bytes: int) -> str:
    stream.seek(0)
    raw = stream.read(max_bytes + 1)
    text = raw[:max_bytes].decode("utf-8", "replace")
    return f"{text}\n[truncated]" if len(raw) > max_bytes else text


def scrub_text(text: str, repo_roots: Sequence[Path], *, drop_traceback_source: bool) -> str:
    """Replace repo paths with a placeholder and optionally drop traceback frames and echoes."""
    for form in sorted(
        {str(r) for r in repo_roots} | {str(r.resolve()) for r in repo_roots},
        key=len,
        reverse=True,
    ):
        text = text.replace(form, "<repo>")
    if not drop_traceback_source:
        return text
    kept: list[str] = []
    in_frame = False
    for line in text.splitlines():
        if TRACEBACK_FRAME.match(line):
            in_frame = True
            continue
        if in_frame and (line.startswith("    ") or CARET_LINE.match(line)):
            continue
        in_frame = False
        kept.append(line)
    return "\n".join(kept)


def case_environment(root: Path, home: Path, base_env: Mapping[str, str] | None) -> dict[str, str]:
    source = base_env if base_env is not None else os.environ
    pythonpath = os.pathsep.join(str(p) for p in (root, root / "src") if p.is_dir())
    return {
        "PATH": source.get("PATH", os.defpath),
        "PYTHONPATH": pythonpath,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "PYTHONUTF8": "1",
        "HOME": str(home),
        "TMPDIR": str(home),
    }


def _case_command(case: SpecCase, python: str) -> tuple[list[str], str]:
    entry = case.entrypoint
    if isinstance(entry, CliEntrypoint):
        argv = list(entry.argv)
        if argv[0] in PYTHON_ALIASES:
            argv[0] = python
        return argv, entry.stdin
    request = json.dumps({"target": entry.target, "args": list(entry.args), "kwargs": entry.kwargs})
    return [python, "-c", CALL_DRIVER], request


def _decode_call_result(case: SpecCase, raw_stdout: str) -> tuple[str, str | None]:
    if not isinstance(case.entrypoint, CallEntrypoint):
        return raw_stdout, None
    try:
        payload = json.loads(raw_stdout)
    except json.JSONDecodeError:
        return raw_stdout, None
    if isinstance(payload, dict) and isinstance(payload.get("raised"), str):
        return "", payload["raised"]
    if isinstance(payload, dict) and "returned" in payload:
        return json.dumps(payload["returned"], sort_keys=True), None
    return raw_stdout, None


def execute_case(
    case: SpecCase,
    *,
    root: Path,
    python: str,
    env: Mapping[str, str],
    timeout_s: float,
    scrub_roots: Sequence[Path],
) -> Observation:
    argv, stdin_text = _case_command(case, python)
    res = run_bounded(argv, cwd=root, env=env, stdin_text=stdin_text, timeout_s=timeout_s)
    stdout, raised = _decode_call_result(case, res.stdout)
    return Observation(
        case_id=case.id,
        exit_code=res.returncode,
        stdout=scrub_text(stdout, scrub_roots, drop_traceback_source=False),
        stderr=scrub_text(res.stderr or res.error, scrub_roots, drop_traceback_source=True),
        timed_out=res.timed_out,
        raised=raised,
    )


def collect_observations(
    spec: SpecContract,
    *,
    root: Path,
    python: str,
    base_env: Mapping[str, str] | None,
    timeout_s: float,
    scrub_roots: Sequence[Path],
) -> tuple[Observation, ...]:
    with tempfile.TemporaryDirectory(prefix="invaris-g3-home-") as home:
        env = case_environment(root, Path(home), base_env)
        return tuple(
            execute_case(
                case,
                root=root,
                python=python,
                env=env,
                timeout_s=timeout_s,
                scrub_roots=[*scrub_roots, Path(home)],
            )
            for case in spec.cases
        )


def _module_file(root: Path, module: str) -> Path | None:
    resolved_root = root.resolve()
    rel = Path(*module.split("."))
    for prefix in SOURCE_ROOTS:
        base = root / prefix if prefix else root
        for candidate in (base / rel.with_suffix(".py"), base / rel / "__init__.py"):
            if candidate.is_file() and candidate.resolve().is_relative_to(resolved_root):
                return candidate
    return None


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"({ast.unparse(node.args)}){ret}"


def _public_function_lines(node: ast.FunctionDef | ast.AsyncFunctionDef, qualname: str) -> str:
    prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
    return f"{prefix}{qualname}{_signature(node)}"


def module_signatures(module: str, tree: ast.Module) -> list[str]:
    lines: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                lines.append(_public_function_lines(node, f"{module}.{node.name}"))
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            bases = ", ".join(ast.unparse(b) for b in node.bases)
            lines.append(f"class {module}.{node.name}({bases})")
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                    not member.name.startswith("_")
                ):
                    lines.append(
                        _public_function_lines(member, f"{module}.{node.name}.{member.name}")
                    )
    return lines


def build_manifest(root: Path, modules: Sequence[str]) -> tuple[str, ...]:
    """Public signatures only: no bodies, no docstrings, no decorators, no diffs."""
    entries: list[str] = []
    for module in sorted(set(modules)):
        path = _module_file(root, module)
        if path is None:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), feature_version=(3, 11))
        except (OSError, SyntaxError, ValueError) as exc:
            raise GateInconclusive(
                "manifest_error", f"cannot read interface of module {module}: {exc}"
            ) from exc
        entries.extend(module_signatures(module, tree))
    return tuple(entries)


def manifest_modules(spec: SpecContract) -> tuple[str, ...]:
    called = (c.entrypoint.module for c in spec.cases if isinstance(c.entrypoint, CallEntrypoint))
    return tuple(sorted({*spec.interface_modules, *called}))


def build_envelope(
    spec: SpecContract,
    manifest: tuple[str, ...],
    observations: tuple[Observation, ...],
) -> BlindEnvelope:
    return BlindEnvelope(
        spec_id=spec.spec_id,
        requirement_text=spec.requirement,
        interface_manifest=manifest,
        cases=spec.cases,
        observations=observations,
    )


def _normalize(text: str) -> str:
    return " ".join(text.split())


def changed_production_lines(snapshot: Snapshot, contract: Contract) -> frozenset[str]:
    """Normalized lines added or removed in production Python files by the candidate patch."""
    lines: set[str] = set()
    for change in snapshot.changes:
        if not change.path.endswith(".py") or change.path.startswith(".invaris/"):
            continue
        if matches_any_glob(change.path, contract.integrity.protected_test_globs):
            continue
        before = {_normalize(x) for x in (change.base_content or "").splitlines()}
        after = {_normalize(x) for x in (change.working_content or "").splitlines()}
        lines.update(before ^ after)
    return frozenset(x for x in lines if len(x) >= MIN_LEAK_LINE_CHARS)


def leak_guard(envelope: BlindEnvelope, changed_lines: frozenset[str]) -> None:
    """Fail closed when any changed production line appears in free text sent to a verifier."""
    if not changed_lines:
        return
    surface = [_normalize(s) for s in envelope.leak_surface()]
    for line in sorted(changed_lines):
        if any(line in s for s in surface):
            raise BlindnessViolationError(
                f"a changed production line ({len(line)} chars) appears in verifier input"
            )
