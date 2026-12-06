"""Gate 3 spec contract: schema, validation, and anti-tamper loading from a pinned source."""

from __future__ import annotations

import hashlib
import re
import subprocess
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from invaris.contract import Gate3Config
from invaris.primitives import GateInconclusive
from invaris.snapshot import Snapshot

Json = None | bool | int | float | str | list["Json"] | dict[str, "Json"]

CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
CALL_TARGET = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_][\w.]*")
MODULE_NAME = re.compile(r"[A-Za-z_][\w]*(\.[A-Za-z_][\w]*)*")
MAX_SPEC_BYTES = 262144
MAX_CASES = 200
EXPECT_KEYS = frozenset({"exit_code", "stdout_contains", "stdout_equals", "json_equals", "raises"})
CASE_KEYS = frozenset(
    {"id", "description", "argv", "stdin", "call", "args", "kwargs", "expect", "notes"}
)
SPEC_KEYS = frozenset({"id", "requirement", "interface_modules"})


class SpecError(GateInconclusive):
    """The spec is missing, unreadable, unpinned, or violates the schema."""


@dataclass(frozen=True)
class JsonExpectation:
    value: Json


@dataclass(frozen=True)
class Expectation:
    exit_code: int | None = None
    stdout_contains: tuple[str, ...] = ()
    stdout_equals: str | None = None
    json_equals: JsonExpectation | None = None
    raises: str | None = None

    @property
    def is_empty(self) -> bool:
        return self == Expectation()


@dataclass(frozen=True)
class CliEntrypoint:
    argv: tuple[str, ...]
    stdin: str = ""


@dataclass(frozen=True)
class CallEntrypoint:
    target: str
    args: tuple[Json, ...] = ()
    kwargs: Mapping[str, Json] = field(default_factory=dict)

    @property
    def module(self) -> str:
        return self.target.partition(":")[0]


@dataclass(frozen=True)
class SpecCase:
    id: str
    description: str
    entrypoint: CliEntrypoint | CallEntrypoint
    expect: Expectation


@dataclass(frozen=True)
class SpecContract:
    spec_id: str
    requirement: str
    interface_modules: tuple[str, ...]
    cases: tuple[SpecCase, ...]
    digest: str


def _scrub_json(value: object, where: str) -> Json:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, list):
        return [_scrub_json(v, where) for v in value]
    if isinstance(value, dict):
        out: dict[str, Json] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise SpecError("spec_invalid", f"{where}: object keys must be strings")
            out[k] = _scrub_json(v, where)
        return out
    raise SpecError("spec_invalid", f"{where}: unsupported value type {type(value).__name__}")


def _table(raw: Mapping[str, Any], key: str, where: str) -> Mapping[str, Any]:
    val = raw.get(key, {})
    if not isinstance(val, dict):
        raise SpecError("spec_invalid", f"{where}: [{key}] must be a table")
    return val


def _str(tbl: Mapping[str, Any], key: str, where: str, *, default: str | None = None) -> str:
    val = tbl.get(key, default)
    if not isinstance(val, str) or (default is None and not val.strip()):
        raise SpecError("spec_invalid", f"{where}.{key} must be a non-empty string")
    return val


def _unknown_keys(tbl: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    extra = sorted(set(tbl) - allowed)
    if extra:
        raise SpecError("spec_invalid", f"{where}: unknown key(s) {', '.join(extra)}")


def _parse_expect(tbl: Mapping[str, Any], where: str) -> Expectation:
    _unknown_keys(tbl, EXPECT_KEYS, where)
    exit_code = tbl.get("exit_code")
    if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
        raise SpecError("spec_invalid", f"{where}.exit_code must be an integer")
    contains = tbl.get("stdout_contains", [])
    if isinstance(contains, str):
        contains = [contains]
    if not isinstance(contains, list) or not all(isinstance(x, str) and x for x in contains):
        raise SpecError("spec_invalid", f"{where}.stdout_contains must be non-empty strings")
    equals = tbl.get("stdout_equals")
    if equals is not None and not isinstance(equals, str):
        raise SpecError("spec_invalid", f"{where}.stdout_equals must be a string")
    raises = tbl.get("raises")
    if raises is not None and (not isinstance(raises, str) or not raises.strip()):
        raise SpecError("spec_invalid", f"{where}.raises must be an exception type name")
    json_equals = (
        JsonExpectation(_scrub_json(tbl["json_equals"], f"{where}.json_equals"))
        if "json_equals" in tbl
        else None
    )
    return Expectation(
        exit_code=exit_code,
        stdout_contains=tuple(contains),
        stdout_equals=equals,
        json_equals=json_equals,
        raises=raises,
    )


def _parse_entrypoint(tbl: Mapping[str, Any], where: str) -> CliEntrypoint | CallEntrypoint:
    has_argv, has_call = "argv" in tbl, "call" in tbl
    if has_argv == has_call:
        raise SpecError("spec_invalid", f"{where}: exactly one of `argv` or `call` is required")
    if has_argv:
        argv = tbl["argv"]
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise SpecError("spec_invalid", f"{where}.argv must be a non-empty list of strings")
        stdin = _str(tbl, "stdin", where, default="")
        return CliEntrypoint(argv=tuple(argv), stdin=stdin)
    target = _str(tbl, "call", where)
    if not CALL_TARGET.fullmatch(target):
        raise SpecError("spec_invalid", f"{where}.call must look like 'module:function'")
    args = tbl.get("args", [])
    kwargs = tbl.get("kwargs", {})
    if not isinstance(args, list) or not isinstance(kwargs, dict):
        raise SpecError("spec_invalid", f"{where}: args must be a list and kwargs a table")
    return CallEntrypoint(
        target=target,
        args=tuple(_scrub_json(a, f"{where}.args") for a in args),
        kwargs={str(k): _scrub_json(v, f"{where}.kwargs") for k, v in kwargs.items()},
    )


def parse_spec(text: str, digest: str) -> SpecContract:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SpecError("spec_invalid", f"invalid TOML in spec: {exc}") from exc
    head = _table(raw, "spec", "spec")
    _unknown_keys(head, SPEC_KEYS, "[spec]")
    modules = head.get("interface_modules", [])
    if not isinstance(modules, list) or not all(
        isinstance(m, str) and MODULE_NAME.fullmatch(m) for m in modules
    ):
        raise SpecError("spec_invalid", "[spec].interface_modules must be dotted module names")
    raw_cases = raw.get("cases", [])
    if not isinstance(raw_cases, list) or not all(isinstance(c, dict) for c in raw_cases):
        raise SpecError("spec_invalid", "[[cases]] must be an array of tables")
    if len(raw_cases) > MAX_CASES:
        raise SpecError("spec_invalid", f"spec declares more than {MAX_CASES} cases")
    cases: list[SpecCase] = []
    seen: set[str] = set()
    for idx, tbl in enumerate(raw_cases):
        where = f"cases[{idx}]"
        _unknown_keys(tbl, CASE_KEYS, where)
        case_id = _str(tbl, "id", where)
        if not CASE_ID.fullmatch(case_id) or case_id in seen:
            raise SpecError("spec_invalid", f"{where}.id {case_id!r} is invalid or duplicated")
        seen.add(case_id)
        cases.append(
            SpecCase(
                id=case_id,
                description=_str(tbl, "description", where, default=""),
                entrypoint=_parse_entrypoint(tbl, where),
                expect=_parse_expect(_table(tbl, "expect", where), f"{where}.expect"),
            )
        )
    return SpecContract(
        spec_id=_str(head, "id", "[spec]"),
        requirement=_str(head, "requirement", "[spec]"),
        interface_modules=tuple(modules),
        cases=tuple(cases),
        digest=digest,
    )


def _git_show(git_root: Path, rev: str, rel_path: str) -> bytes:
    try:
        res = subprocess.run(
            ["git", "show", f"{rev}:{rel_path}"],
            cwd=git_root,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SpecError("spec_missing", f"cannot read spec from base commit: {exc}") from exc
    if res.returncode != 0:
        raise SpecError(
            "spec_missing",
            f"spec `{rel_path}` does not exist at base commit {rev[:12]}; "
            "commit it to the base ref or pin it with [gate3].spec_sha256",
        )
    return res.stdout


def _read_pinned_bytes(snapshot: Snapshot, config: Gate3Config) -> bytes:
    if config.spec_sha256 is not None:
        path = Path(config.spec_path)
        target = path if path.is_absolute() else snapshot.repo_root / path
        try:
            data = target.read_bytes()
        except OSError as exc:
            raise SpecError("spec_missing", f"cannot read pinned spec: {exc}") from exc
        actual = hashlib.sha256(data).hexdigest()
        if actual != config.spec_sha256:
            raise SpecError(
                "spec_digest_mismatch",
                f"spec sha256 {actual[:12]} does not match pinned {config.spec_sha256[:12]}",
            )
        return data
    if not snapshot.base_sha:
        raise SpecError("spec_missing", "base commit is unborn, so no pinned spec exists")
    return _git_show(snapshot.git_root, snapshot.base_sha, config.spec_path)


def load_spec(snapshot: Snapshot, config: Gate3Config) -> SpecContract:
    """Load the spec from a source the candidate patch cannot influence, or raise `SpecError`."""
    data = _read_pinned_bytes(snapshot, config)
    if len(data) > MAX_SPEC_BYTES:
        raise SpecError("spec_invalid", f"spec exceeds {MAX_SPEC_BYTES} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SpecError("spec_invalid", "spec is not valid UTF-8") from exc
    return parse_spec(text, hashlib.sha256(data).hexdigest())
