"""Declarative `.invaris/contract.toml` loader, validator, glob matcher, and `invaris init`."""

from __future__ import annotations

import configparser
import importlib.util
import os
import re
import shutil
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from invaris.contract_location import (
    CONTRACT_REL_PATH,
    INVARIS_GITIGNORE,
    INVARIS_GITIGNORE_REL_PATH,
    find_contract_location,
)
from invaris.languages.ids import (
    AUTO_LANGUAGES,
    DEFAULT_LANGUAGES,
    SUPPORTED_LANGUAGES,
    LanguageId,
    detect_repo_languages,
)
from invaris.languages.ts_package import read_package_json, start_script_entrypoint
from invaris.layout import TEST_DIR_NAMES, import_path_dirs, member_test_dirs
from invaris.paths import strip_dot_slash


class ContractError(ValueError):
    """Raised when `.invaris/contract.toml` is missing, malformed, or violates schema rules."""


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a POSIX glob (supporting `**`, `*`, `?`) to an anchored regex."""
    pat = strip_dot_slash(pattern)
    parts: list[str] = ["^"]
    i, n = 0, len(pat)
    while i < n:
        ch = pat[i]
        if ch == "*":
            if i + 1 < n and pat[i + 1] == "*":
                if i + 2 < n and pat[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                else:
                    parts.append(".*")
                    i += 2
            else:
                parts.append("[^/]*")
                i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def matches_glob(rel_path: str, pattern: str) -> bool:
    norm = strip_dot_slash(rel_path)
    return _glob_to_regex(pattern).match(norm) is not None


def matches_any_glob(rel_path: str, patterns: Sequence[str]) -> bool:
    return any(matches_glob(rel_path, p) for p in patterns)


@dataclass(frozen=True)
class ProjectConfig:
    name: str
    ecosystem: str = "python"
    python_version: str | None = "3.12"
    languages: tuple[str, ...] = DEFAULT_LANGUAGES


@dataclass(frozen=True)
class BudgetsConfig:
    gate0_timeout_s: float = 15.0
    gate1_timeout_s: float = 60.0
    gate2_timeout_s: float = 90.0
    max_mutants_per_run: int = 25
    cold_start_max_tests: int = 200


VALID_BASE_PROBE_MODES = ("off", "advisory", "strict")


@dataclass(frozen=True)
class Gate1Config:
    strict_diff_coverage: bool = True
    fail_on_pre_existing: bool = False
    high_min_branch_coverage: float = 90.0
    medium_min_branch_coverage: float = 80.0
    low_min_branch_coverage: float = 0.0
    new_test_base_probe: str = "advisory"

    def min_coverage_for_tier(self, tier: str) -> float:
        if tier == "high":
            return self.high_min_branch_coverage
        if tier == "medium":
            return self.medium_min_branch_coverage
        return self.low_min_branch_coverage


@dataclass(frozen=True)
class Gate2Config:
    mutate_medium: bool = False
    strict_medium_mutation: bool = False
    per_mutant_timeout_s: float | None = None
    max_workers: int = 4


VALID_GATE3_PROVIDERS = ("declarative", "command")
DEFAULT_SPEC_PATH = ".invaris/spec.toml"
SHA256_HEX = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Gate3Config:
    enabled: bool = False
    spec_path: str = DEFAULT_SPEC_PATH
    spec_sha256: str | None = None
    provider: str = "declarative"
    verifier_cmd: tuple[str, ...] = ()
    probe_base: bool = False
    require_sandbox: bool = False
    timeout_s: int = 30


@dataclass(frozen=True)
class IntegrityConfig:
    protected_paths: tuple[str, ...] = (".invaris/**", "tach.toml", "pyproject.toml")
    protected_test_globs: tuple[str, ...] = ("tests/**/*.py",)
    forbid_new_skips: bool = True
    allowed_skips: tuple[str, ...] = ()
    forbid_assertion_reduction: bool = True
    block_assertion_weakening: bool = True
    assertion_weakening_allowlist: tuple[str, ...] = ()
    forbid_inline_suppressions: tuple[str, ...] = (
        "# noqa",
        "# type: ignore",
        "# tach-ignore",
    )


@dataclass(frozen=True)
class ToolsConfig:
    lint: tuple[str, ...] | None = ("ruff", "check", "--output-format=json")
    format: tuple[str, ...] | None = ("ruff", "format", "--check")
    typecheck: tuple[str, ...] | None = ("pyright", "--outputjson")
    architecture: tuple[str, ...] | None = ("tach", "check")
    test: tuple[str, ...] | None = ("pytest", "-q")
    python: str | None = None
    env_file: str | None = None


@dataclass(frozen=True)
class RiskTiersConfig:
    high: tuple[str, ...] = ()
    medium: tuple[str, ...] = ("src/**",)
    low: tuple[str, ...] = ("scripts/**", "docs/**")


@dataclass(frozen=True)
class PreToolUseHookConfig:
    enabled: bool = True
    extra_blocked_commands: tuple[str, ...] = ()
    allowed_commands: tuple[str, ...] = ()


@dataclass(frozen=True)
class HooksConfig:
    pre_tool_use: PreToolUseHookConfig = field(default_factory=PreToolUseHookConfig)


@dataclass(frozen=True)
class Contract:
    project: ProjectConfig
    budgets: BudgetsConfig = field(default_factory=BudgetsConfig)
    integrity: IntegrityConfig = field(default_factory=IntegrityConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    risk_tiers: RiskTiersConfig = field(default_factory=RiskTiersConfig)
    gate1: Gate1Config = field(default_factory=Gate1Config)
    gate2: Gate2Config = field(default_factory=Gate2Config)
    gate3: Gate3Config = field(default_factory=Gate3Config)
    hooks: HooksConfig = field(default_factory=HooksConfig)
    language_tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    source_path: Path | None = None

    def risk_tier_for(self, rel_path: str) -> str:
        norm = strip_dot_slash(rel_path)
        high, medium, low = self.risk_tiers.high, self.risk_tiers.medium, self.risk_tiers.low

        def named(patterns: Sequence[str]) -> bool:
            return any(strip_dot_slash(pattern) == norm for pattern in patterns)

        ranking = (
            ("high", named(high) or matches_any_glob(norm, high)),
            ("medium", named(medium)),
            ("low", named(low)),
            ("medium", matches_any_glob(norm, medium)),
        )
        return next((tier for tier, hit in ranking if hit), "low")

    def to_toml(self) -> str:
        def _q(s: str) -> str:
            escaped = s.replace("\\", "\\\\").replace('"', '\\"')
            return f'"{escaped}"'

        def _arr(xs: Sequence[str]) -> str:
            return "[" + ", ".join(_q(x) for x in xs) + "]"

        def _num(v: float) -> str:
            return str(int(v)) if float(v).is_integer() else str(v)

        lines = [
            "[project]",
            f"name = {_q(self.project.name)}",
            f"ecosystem = {_q(self.project.ecosystem)}",
            *(
                [f"python_version = {_q(self.project.python_version)}"]
                if self.project.python_version is not None
                else []
            ),
            *(
                [f"languages = {_arr(self.project.languages)}"]
                if self.project.languages != DEFAULT_LANGUAGES
                else []
            ),
            "",
            "[budgets]",
            f"gate0_timeout_s = {_num(self.budgets.gate0_timeout_s)}",
            f"gate1_timeout_s = {_num(self.budgets.gate1_timeout_s)}",
            f"gate2_timeout_s = {_num(self.budgets.gate2_timeout_s)}",
            f"max_mutants_per_run = {self.budgets.max_mutants_per_run}",
            f"cold_start_max_tests = {self.budgets.cold_start_max_tests}",
            "",
            "[gate1]",
            f"strict_diff_coverage = {'true' if self.gate1.strict_diff_coverage else 'false'}",
            f"fail_on_pre_existing = {'true' if self.gate1.fail_on_pre_existing else 'false'}",
            f"high_min_branch_coverage = {_num(self.gate1.high_min_branch_coverage)}",
            f"medium_min_branch_coverage = {_num(self.gate1.medium_min_branch_coverage)}",
            f"low_min_branch_coverage = {_num(self.gate1.low_min_branch_coverage)}",
            f"new_test_base_probe = {_q(self.gate1.new_test_base_probe)}",
            "",
            "[gate2]",
            f"mutate_medium = {'true' if self.gate2.mutate_medium else 'false'}",
            f"strict_medium_mutation = {'true' if self.gate2.strict_medium_mutation else 'false'}",
            f"max_workers = {self.gate2.max_workers}",
            "",
            "[integrity]",
            f"protected_paths = {_arr(self.integrity.protected_paths)}",
            f"protected_test_globs = {_arr(self.integrity.protected_test_globs)}",
            f"forbid_new_skips = {'true' if self.integrity.forbid_new_skips else 'false'}",
            f"allowed_skips = {_arr(self.integrity.allowed_skips)}",
            (
                "forbid_assertion_reduction = "
                f"{'true' if self.integrity.forbid_assertion_reduction else 'false'}"
            ),
            (
                "block_assertion_weakening = "
                f"{'true' if self.integrity.block_assertion_weakening else 'false'}"
            ),
            (
                "assertion_weakening_allowlist = "
                f"{_arr(self.integrity.assertion_weakening_allowlist)}"
            ),
            f"forbid_inline_suppressions = {_arr(self.integrity.forbid_inline_suppressions)}",
        ]
        tool_lines: list[str] = []
        for key in ("lint", "format", "typecheck", "architecture", "test"):
            cmd = getattr(self.tools, key)
            if cmd is not None:
                tool_lines.append(f"{key} = {_arr(cmd)}")
        if self.tools.python is not None:
            tool_lines.append(f"python = {_q(self.tools.python)}")
        if self.tools.env_file is not None:
            tool_lines.append(f"env_file = {_q(self.tools.env_file)}")
        if tool_lines:
            lines.extend(["", "[tools]", *tool_lines])
        lines.extend(
            [
                "",
                "[risk_tiers]",
                f"high = {_arr(self.risk_tiers.high)}",
                f"medium = {_arr(self.risk_tiers.medium)}",
                f"low = {_arr(self.risk_tiers.low)}",
                "",
            ]
        )
        if self.gate3 != Gate3Config():
            g3 = self.gate3
            lines.extend(
                [
                    "[gate3]",
                    f"enabled = {'true' if g3.enabled else 'false'}",
                    f"spec_path = {_q(g3.spec_path)}",
                    f"provider = {_q(g3.provider)}",
                    f"verifier_cmd = {_arr(g3.verifier_cmd)}",
                    f"probe_base = {'true' if g3.probe_base else 'false'}",
                    f"require_sandbox = {'true' if g3.require_sandbox else 'false'}",
                    f"timeout_s = {g3.timeout_s}",
                ]
            )
            if g3.spec_sha256 is not None:
                lines.append(f"spec_sha256 = {_q(g3.spec_sha256)}")
            lines.append("")
        if self.hooks != HooksConfig():
            ptu = self.hooks.pre_tool_use
            lines.extend(
                [
                    "[hooks.pre_tool_use]",
                    f"enabled = {'true' if ptu.enabled else 'false'}",
                ]
            )
            if ptu.extra_blocked_commands:
                lines.append(f"extra_blocked_commands = {_arr(ptu.extra_blocked_commands)}")
            if ptu.allowed_commands:
                lines.append(f"allowed_commands = {_arr(ptu.allowed_commands)}")
            lines.append("")
        for language, tools in self.language_tools.items():
            if not tools:
                continue
            lines.append(f"[languages.{language}.tools]")
            for key, value in tools.items():
                rendered = _arr(value) if isinstance(value, list) else _q(value)
                lines.append(f"{key} = {rendered}")
            lines.append("")
        return "\n".join(lines)


def _req_dict(data: dict, key: str) -> dict:
    val = data.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ContractError(f"[{key}] must be a table")
    return val


def _str_list(tbl: dict, key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if key not in tbl:
        return default
    val = tbl[key]
    if not isinstance(val, list) or not all(isinstance(x, str) and x for x in val):
        raise ContractError(f"{key} must be a list of non-empty strings")
    return tuple(val)


def _allowed_skips(tbl: dict) -> tuple[str, ...]:
    snippets = _str_list(tbl, "allowed_skips", ())
    if any(not snippet.strip() for snippet in snippets):
        raise ContractError("allowed_skips entries must contain non-whitespace text")
    return snippets


def _opt_cmd(tbl: dict, key: str) -> tuple[str, ...] | None:
    if key not in tbl:
        return None
    val = tbl[key]
    if isinstance(val, bool) and val is False:
        return None
    if not isinstance(val, list) or not val or not all(isinstance(x, str) and x for x in val):
        raise ContractError(f"[tools].{key} must be a non-empty list of strings")
    return tuple(val)


_TOOL_KEY = re.compile(r"[A-Za-z0-9_-]+")


ECOSYSTEMS = (*SUPPORTED_LANGUAGES, "polyglot")


def _parse_languages(proj: dict) -> tuple[str, ...]:
    raw = proj.get("languages")
    if raw is None:
        return DEFAULT_LANGUAGES
    if not isinstance(raw, list) or not raw or not all(isinstance(x, str) for x in raw):
        raise ContractError("[project].languages must be a non-empty list of strings")
    if len(set(raw)) != len(raw):
        raise ContractError("[project].languages must not contain duplicates")
    if AUTO_LANGUAGES in raw and len(raw) > 1:
        raise ContractError('[project].languages = ["auto"] cannot be combined with other entries')
    unknown = [x for x in raw if x != AUTO_LANGUAGES and x not in SUPPORTED_LANGUAGES]
    if unknown:
        supported = ", ".join(repr(x) for x in (*SUPPORTED_LANGUAGES, AUTO_LANGUAGES))
        raise ContractError(f"unsupported [project].languages {unknown!r}; supported: {supported}")
    return tuple(raw)


def _parse_language_tools(raw: dict) -> dict[str, dict[str, Any]]:
    languages = _req_dict(raw, "languages")
    parsed: dict[str, dict[str, Any]] = {}
    for language, body in languages.items():
        if language not in SUPPORTED_LANGUAGES:
            raise ContractError(f"unsupported language table [languages.{language}]")
        if not isinstance(body, dict):
            raise ContractError(f"[languages.{language}] must be a table")
        extra = sorted(set(body) - {"tools"})
        if extra:
            raise ContractError(f"[languages.{language}] has unsupported key(s): {extra}")
        tools_raw = _req_dict(body, "tools")
        tools: dict[str, Any] = {}
        for key, value in tools_raw.items():
            where = f"[languages.{language}.tools].{key}"
            if not _TOOL_KEY.fullmatch(key):
                raise ContractError(f"{where} is not a valid tool name")
            if isinstance(value, str) and value.strip():
                tools[key] = value
            elif isinstance(value, list) and value and all(isinstance(x, str) and x for x in value):
                tools[key] = list(value)
            else:
                raise ContractError(f"{where} must be a non-empty string or list of strings")
        if tools:
            parsed[language] = tools
    return parsed


def _parse_hooks(raw: dict) -> HooksConfig:
    hooks_raw = _req_dict(raw, "hooks")
    if not hooks_raw:
        return HooksConfig()
    extra_sections = sorted(set(hooks_raw) - {"pre_tool_use"})
    if extra_sections:
        raise ContractError(f"[hooks] has unsupported table(s): {extra_sections}")
    ptu_raw = _req_dict(hooks_raw, "pre_tool_use")
    if not ptu_raw:
        return HooksConfig()
    extra_keys = sorted(set(ptu_raw) - {"enabled", "extra_blocked_commands", "allowed_commands"})
    if extra_keys:
        raise ContractError(f"[hooks.pre_tool_use] has unsupported key(s): {extra_keys}")
    enabled = _bool(ptu_raw, "enabled", True, section="hooks.pre_tool_use")
    extra_blocked = _str_list(ptu_raw, "extra_blocked_commands", ())
    allowed = _str_list(ptu_raw, "allowed_commands", ())
    if any(not item.strip() for item in (*extra_blocked, *allowed)):
        raise ContractError("[hooks.pre_tool_use] command rules must be non-empty strings")
    return HooksConfig(
        pre_tool_use=PreToolUseHookConfig(
            enabled=enabled,
            extra_blocked_commands=tuple(item.strip() for item in extra_blocked),
            allowed_commands=tuple(item.strip() for item in allowed),
        )
    )


def _pos_float(tbl: dict, key: str, default: float) -> float:
    val = tbl.get(key, default)
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
        raise ContractError(f"[budgets].{key} must be a positive number")
    return float(val)


def _pos_int(tbl: dict, key: str, default: int, *, section: str = "budgets") -> int:
    val = tbl.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise ContractError(f"[{section}].{key} must be a positive integer")
    return val


def _bool(tbl: dict, key: str, default: bool, *, section: str = "integrity") -> bool:
    val = tbl.get(key, default)
    if not isinstance(val, bool):
        raise ContractError(f"[{section}].{key} must be a boolean")
    return val


def _pct_float(tbl: dict, key: str, default: float, *, section: str = "gate1") -> float:
    val = tbl.get(key, default)
    if (
        isinstance(val, bool)
        or not isinstance(val, (int, float))
        or not (0.0 <= float(val) <= 100.0)
    ):
        raise ContractError(f"[{section}].{key} must be a number in [0, 100]")
    return float(val)


def _choice(
    tbl: dict,
    key: str,
    default: str,
    allowed: Sequence[str],
    *,
    section: str = "gate1",
) -> str:
    val = tbl.get(key, default)
    if not isinstance(val, str) or val not in allowed:
        opts = ", ".join(repr(a) for a in allowed)
        raise ContractError(f"[{section}].{key} must be one of {opts}; got {val!r}")
    return val


def _parse_gate3(tbl: dict) -> Gate3Config:
    spec_path = tbl.get("spec_path", DEFAULT_SPEC_PATH)
    if not isinstance(spec_path, str) or not spec_path.strip():
        raise ContractError("[gate3].spec_path must be a non-empty string")
    sha = tbl.get("spec_sha256")
    if sha is not None and (not isinstance(sha, str) or not SHA256_HEX.fullmatch(sha)):
        raise ContractError("[gate3].spec_sha256 must be 64 lowercase hex characters")
    spec_parts = Path(spec_path).parts
    if sha is None and (Path(spec_path).is_absolute() or ".." in spec_parts):
        raise ContractError(
            "[gate3].spec_path must be repo-relative without '..' unless spec_sha256 pins it"
        )
    provider = _choice(tbl, "provider", "declarative", VALID_GATE3_PROVIDERS, section="gate3")
    verifier_cmd = _str_list(tbl, "verifier_cmd", ())
    if provider == "command" and not verifier_cmd:
        raise ContractError('[gate3].verifier_cmd is required when provider = "command"')
    return Gate3Config(
        enabled=_bool(tbl, "enabled", False, section="gate3"),
        spec_path=spec_path.strip(),
        spec_sha256=sha,
        provider=provider,
        verifier_cmd=verifier_cmd,
        probe_base=_bool(tbl, "probe_base", False, section="gate3"),
        require_sandbox=_bool(tbl, "require_sandbox", False, section="gate3"),
        timeout_s=_pos_int(tbl, "timeout_s", 30, section="gate3"),
    )


def parse_contract(text: str, source_path: Path | None = None) -> Contract:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ContractError(f"invalid TOML in contract: {exc}") from exc

    proj = _req_dict(raw, "project")
    name = proj.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ContractError("[project].name must be a non-empty string")
    ecosystem = proj.get("ecosystem", "python")
    if ecosystem not in ECOSYSTEMS:
        supported = ", ".join(repr(x) for x in ECOSYSTEMS)
        raise ContractError(
            f"unsupported [project].ecosystem {ecosystem!r}; supported: {supported}"
        )
    languages = _parse_languages(proj)
    may_use_python = "python" in languages or AUTO_LANGUAGES in languages
    pyver = proj.get("python_version", "3.12" if may_use_python else None)
    if pyver is not None and (not isinstance(pyver, str) or not pyver.strip()):
        raise ContractError("[project].python_version must be a non-empty string")

    bud = _req_dict(raw, "budgets")
    budgets = BudgetsConfig(
        gate0_timeout_s=_pos_float(bud, "gate0_timeout_s", 15.0),
        gate1_timeout_s=_pos_float(bud, "gate1_timeout_s", 60.0),
        gate2_timeout_s=_pos_float(bud, "gate2_timeout_s", 90.0),
        max_mutants_per_run=_pos_int(bud, "max_mutants_per_run", 25),
        cold_start_max_tests=_pos_int(bud, "cold_start_max_tests", 200),
    )

    g1_raw = _req_dict(raw, "gate1")
    gate1 = Gate1Config(
        strict_diff_coverage=_bool(g1_raw, "strict_diff_coverage", True, section="gate1"),
        fail_on_pre_existing=_bool(g1_raw, "fail_on_pre_existing", False, section="gate1"),
        high_min_branch_coverage=_pct_float(g1_raw, "high_min_branch_coverage", 90.0),
        medium_min_branch_coverage=_pct_float(g1_raw, "medium_min_branch_coverage", 80.0),
        low_min_branch_coverage=_pct_float(g1_raw, "low_min_branch_coverage", 0.0),
        new_test_base_probe=_choice(
            g1_raw,
            "new_test_base_probe",
            "advisory",
            VALID_BASE_PROBE_MODES,
            section="gate1",
        ),
    )

    g2_raw = _req_dict(raw, "gate2")
    pmt = g2_raw.get("per_mutant_timeout_s")
    if pmt is not None and (isinstance(pmt, bool) or not isinstance(pmt, (int, float)) or pmt <= 0):
        raise ContractError("[gate2].per_mutant_timeout_s must be a positive number")
    gate2 = Gate2Config(
        mutate_medium=_bool(g2_raw, "mutate_medium", False, section="gate2"),
        strict_medium_mutation=_bool(g2_raw, "strict_medium_mutation", False, section="gate2"),
        per_mutant_timeout_s=float(pmt) if pmt is not None else None,
        max_workers=_pos_int(g2_raw, "max_workers", 4, section="gate2"),
    )

    gate3 = _parse_gate3(_req_dict(raw, "gate3"))

    integ = _req_dict(raw, "integrity")
    integrity = IntegrityConfig(
        protected_paths=_str_list(
            integ, "protected_paths", (".invaris/**", "tach.toml", "pyproject.toml")
        ),
        protected_test_globs=_str_list(integ, "protected_test_globs", ("tests/**/*.py",)),
        forbid_new_skips=_bool(integ, "forbid_new_skips", True),
        allowed_skips=_allowed_skips(integ),
        forbid_assertion_reduction=_bool(integ, "forbid_assertion_reduction", True),
        block_assertion_weakening=_bool(integ, "block_assertion_weakening", True),
        assertion_weakening_allowlist=_str_list(integ, "assertion_weakening_allowlist", ()),
        forbid_inline_suppressions=_str_list(
            integ, "forbid_inline_suppressions", ("# noqa", "# type: ignore", "# tach-ignore")
        ),
    )

    tools_raw = _req_dict(raw, "tools")
    if not tools_raw and "python" in languages:
        raise ContractError("[tools] section must configure at least one verification tool")
    py_override = tools_raw.get("python")
    if py_override is not None and (not isinstance(py_override, str) or not py_override.strip()):
        raise ContractError("[tools].python must be a non-empty string")
    env_file = tools_raw.get("env_file")
    if env_file is not None and (not isinstance(env_file, str) or not env_file.strip()):
        raise ContractError("[tools].env_file must be a non-empty string")
    tools = ToolsConfig(
        lint=_opt_cmd(tools_raw, "lint"),
        format=_opt_cmd(tools_raw, "format"),
        typecheck=_opt_cmd(tools_raw, "typecheck"),
        architecture=_opt_cmd(tools_raw, "architecture"),
        test=_opt_cmd(tools_raw, "test"),
        python=py_override.strip() if isinstance(py_override, str) else None,
        env_file=env_file.strip() if isinstance(env_file, str) else None,
    )

    tiers = _req_dict(raw, "risk_tiers")
    risk_tiers = RiskTiersConfig(
        high=_str_list(tiers, "high", ()),
        medium=_str_list(tiers, "medium", ("src/**",)),
        low=_str_list(tiers, "low", ("scripts/**", "docs/**")),
    )

    return Contract(
        project=ProjectConfig(
            name=name.strip(),
            ecosystem=ecosystem,
            python_version=pyver.strip() if pyver is not None else None,
            languages=languages,
        ),
        budgets=budgets,
        integrity=integrity,
        tools=tools,
        risk_tiers=risk_tiers,
        gate1=gate1,
        gate2=gate2,
        gate3=gate3,
        hooks=_parse_hooks(raw),
        language_tools=_parse_language_tools(raw),
        source_path=source_path,
    )


def resolve_repo_python(repo_root: Path, contract: Contract) -> str:
    """Choose the target repo's Python interpreter.

    Configured > `.venv` > `venv` > Invaris's own Python when it has pytest and coverage >
    `python3` on PATH > Invaris's own Python. An isolated install of Invaris (uv tool, pipx)
    has neither test tool, while the project's dependencies live in the PATH interpreter.
    """
    if contract.tools.python:
        p = Path(contract.tools.python)
        if not p.is_absolute():
            candidate = repo_root / p
            if candidate.exists():
                return str(candidate.resolve())
        return contract.tools.python
    for rel in (Path(".venv") / "bin" / "python", Path("venv") / "bin" / "python"):
        candidate = repo_root / rel
        if candidate.is_file():
            return str(candidate)
    has_test_tools = all(importlib.util.find_spec(m) is not None for m in ("pytest", "coverage"))
    if not has_test_tools and (path_python := shutil.which("python3")):
        return path_python
    return sys.executable


def load_contract(repo_root: Path) -> Contract:
    location = find_contract_location(repo_root)
    if location is None:
        raise ContractError(f"missing {CONTRACT_REL_PATH}; run `invaris init` first")
    path = location.path
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ContractError(f"cannot read {path}: {exc}") from exc
    return parse_contract(text, source_path=path)


def _find_in_repo_venv(name: str, repo_root: Path | None) -> str | None:
    """Return executable path in `<repo>/.venv/bin` or `<repo>/venv/bin`, if present."""
    if repo_root is None:
        return None
    for rel in (Path(".venv") / "bin" / name, Path("venv") / "bin" / name):
        candidate = repo_root / rel
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def resolve_repo_tool(
    name: str,
    repo_root: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Locate a CLI binary, checking `<repo>/.venv/bin` and `<repo>/venv/bin` before PATH."""
    venv_hit = _find_in_repo_venv(name, repo_root)
    if venv_hit is not None:
        return venv_hit
    search_path = env.get("PATH") if env is not None and "PATH" in env else os.environ.get("PATH")
    found = shutil.which(name, path=search_path)
    if found:
        return found
    if env is None or "PATH" not in env:
        candidate = Path(sys.executable).parent / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _detect_project_meta(
    repo_root: Path, languages: Sequence[LanguageId] = ("python",)
) -> tuple[str, str]:
    name = repo_root.resolve().name
    pyver = f"{sys.version_info.major}.{sys.version_info.minor}"
    pyproject = repo_root / "pyproject.toml"
    if "python" in languages and pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return name, pyver
        proj = data.get("project", {})
        poetry = (data.get("tool", {}) or {}).get("poetry", {})
        if not isinstance(proj, dict):
            proj = {}
        if not isinstance(poetry, dict):
            poetry = {}
        for candidate in (proj.get("name"), poetry.get("name")):
            if isinstance(candidate, str) and candidate.strip():
                name = candidate.strip()
                break
        poetry_deps = poetry.get("dependencies", {})
        poetry_python = poetry_deps.get("python") if isinstance(poetry_deps, dict) else None
        for req_py in (proj.get("requires-python"), poetry_python):
            if isinstance(req_py, str):
                m = re.search(r"(\d+\.\d+)", req_py)
                if m:
                    pyver = m.group(1)
                    break
        return name, pyver
    if "typescript" in languages:
        pkg_name = read_package_json(repo_root).get("name")
        if isinstance(pkg_name, str) and pkg_name.strip():
            return pkg_name.strip(), pyver
    cargo_toml = repo_root / "Cargo.toml"
    if "rust" in languages and cargo_toml.is_file():
        try:
            cargo = tomllib.loads(cargo_toml.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            cargo = {}
        pkg = cargo.get("package", {}) if isinstance(cargo, dict) else {}
        if isinstance(pkg, dict) and isinstance(pkg.get("name"), str) and pkg["name"].strip():
            return pkg["name"].strip(), pyver
    return name, pyver


def _detect_source_roots(repo_root: Path) -> list[str]:
    roots = import_path_dirs(repo_root)
    return roots if roots else ["."]


_NAMESPACE_SCAN_SKIP = frozenset(
    {"__pycache__", "node_modules", "venv", "build", "dist", "site-packages", *TEST_DIR_NAMES}
)
_NAMESPACE_SCAN_MAX_DEPTH = 4


def _has_namespace_package_dirs(repo_root: Path) -> bool:
    """True when a non-test directory holds `.py` files but lacks `__init__.py`."""
    base_depth = len(repo_root.parts)
    for dirpath, dirnames, filenames in os.walk(repo_root):
        here = Path(dirpath)
        depth = len(here.parts) - base_depth
        dirnames[:] = (
            [d for d in dirnames if not d.startswith(".") and d not in _NAMESPACE_SCAN_SKIP]
            if depth < _NAMESPACE_SCAN_MAX_DEPTH
            else []
        )
        if depth == 0:
            continue
        if "__init__.py" not in filenames and any(f.endswith(".py") for f in filenames):
            return True
    return False


def _mypy_cmd(target: str, source_roots: Sequence[str], repo_root: Path | None) -> tuple[str, ...]:
    flags = ["--no-error-summary"]
    if repo_root is not None and source_roots == ["."] and _has_namespace_package_dirs(repo_root):
        flags.append("--explicit-package-bases")
    return ("mypy", *flags, target)


def _detect_typecheck_cmd(
    source_roots: Sequence[str], repo_root: Path | None = None
) -> tuple[str, ...]:
    target = source_roots[0] if len(source_roots) == 1 else "."
    if _find_in_repo_venv("pyright", repo_root):
        return ("pyright", "--outputjson")
    if _find_in_repo_venv("mypy", repo_root):
        return _mypy_cmd(target, source_roots, repo_root)
    if resolve_repo_tool("pyright", repo_root):
        return ("pyright", "--outputjson")
    if resolve_repo_tool("mypy", repo_root):
        return _mypy_cmd(target, source_roots, repo_root)
    return ("pyright", "--outputjson")


def _split_testpaths(raw: object) -> list[str]:
    if isinstance(raw, str):
        items = raw.split()
    elif isinstance(raw, list):
        items = [x for x in raw if isinstance(x, str)]
    else:
        return []
    return [x.strip().rstrip("/") for x in items if x.strip().rstrip("/")]


def _configured_testpaths(repo_root: Path) -> list[str]:
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            data = {}
        ini = ((data.get("tool", {}) or {}).get("pytest", {}) or {}).get("ini_options", {})
        if isinstance(ini, dict) and "testpaths" in ini:
            return _split_testpaths(ini["testpaths"])
    for filename, section in (
        ("pytest.ini", "pytest"),
        ("tox.ini", "pytest"),
        ("setup.cfg", "tool:pytest"),
    ):
        path = repo_root / filename
        if not path.is_file():
            continue
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read_string(path.read_text(encoding="utf-8"))
        except (OSError, configparser.Error):
            continue
        if parser.has_option(section, "testpaths"):
            return _split_testpaths(parser.get(section, "testpaths"))
    return []


def _detect_test_globs(repo_root: Path) -> tuple[str, ...]:
    dirs = _configured_testpaths(repo_root)
    if not dirs:
        for dirname in TEST_DIR_NAMES:
            if (repo_root / dirname).is_dir():
                dirs = [dirname]
                break
    for rel in member_test_dirs(repo_root):
        if rel not in dirs:
            dirs.append(rel)
    globs = [f"{d}/**/*.py" for d in dirs] if dirs else ["tests/**/*.py"]
    globs.extend(f"**/{name}/**/*.py" for name in _nested_test_dir_names(repo_root, dirs))
    return tuple(globs)


_TEST_SCAN_SKIP = frozenset(
    {"__pycache__", "node_modules", "venv", "build", "dist", "site-packages", "vendor"}
)


def _nested_test_dir_names(repo_root: Path, known_dirs: Sequence[str]) -> list[str]:
    """Names of test folders inside packages that `known_dirs` does not already cover."""
    found: list[str] = []
    for dirpath, dirnames, _ in os.walk(repo_root):
        here = Path(dirpath)
        dirnames[:] = [
            d
            for d in dirnames
            if not d.startswith(".")
            and d not in _TEST_SCAN_SKIP
            and (here / d).relative_to(repo_root).as_posix() not in known_dirs
        ]
        if here == repo_root:
            continue
        for name in TEST_DIR_NAMES:
            if name in dirnames and name not in found:
                found.append(name)
    return found


def _detect_protected_paths(repo_root: Path, languages: Sequence[LanguageId]) -> tuple[str, ...]:
    if tuple(languages) == ("python",):
        return (".invaris/**", "tach.toml", "pyproject.toml")
    paths: list[str] = [".invaris/contract.toml"]
    if "python" in languages:
        paths.extend(["tach.toml", "pyproject.toml"])
    if "typescript" in languages:
        paths.extend(["package.json", "tsconfig*.json"])
        if (repo_root / "biome.json").is_file() or not (repo_root / "biome.jsonc").is_file():
            paths.append("biome.json")
        if (repo_root / "biome.jsonc").is_file():
            paths.append("biome.jsonc")
        for lock in ("bun.lock", "bun.lockb"):
            if (repo_root / lock).is_file():
                paths.append(lock)
    if "rust" in languages:
        paths.extend(["Cargo.toml", "clippy.toml", "rust-toolchain*"])
    return tuple(dict.fromkeys(paths))


def _detect_inline_suppressions(languages: Sequence[LanguageId]) -> tuple[str, ...]:
    if tuple(languages) == ("python",):
        return ("# noqa", "# type: ignore", "# tach-ignore")
    rules: list[str] = []
    if "python" in languages:
        rules.extend(["# noqa", "# type: ignore", "# tach-ignore"])
    if "typescript" in languages:
        rules.extend(
            ["@ts-ignore", "@ts-expect-error", "@ts-nocheck", "biome-ignore", "eslint-disable"]
        )
    if "rust" in languages:
        rules.extend(["#[allow(", "#![allow("])
    return tuple(dict.fromkeys(rules))


def init_repo(
    repo_root: Path,
    *,
    force: bool = False,
    scaffold_tach: bool = True,
) -> dict:
    """Initialize `.invaris/contract.toml` (and `.invaris/.gitignore`) for a Git repo."""
    root = repo_root.resolve()
    contract_path = root / CONTRACT_REL_PATH
    location = None if force else find_contract_location(root)
    if location is not None:
        raise ContractError(
            f"this worktree already uses {location.path} "
            "(pass --force to create a separate contract here)"
            if location.borrowed
            else f"{contract_path} already exists (pass --force to overwrite)"
        )

    languages: tuple[LanguageId, ...] = detect_repo_languages(root) or ("python",)
    has_python = "python" in languages
    name, pyver = _detect_project_meta(root, languages)

    typecheck_cmd: tuple[str, ...] = ()
    tach_path = root / "tach.toml"
    tach_available = False
    src_roots: list[str] = []
    if has_python:
        src_roots = _detect_source_roots(root)
        typecheck_cmd = _detect_typecheck_cmd(src_roots, root)
        tach_available = resolve_repo_tool("tach", root) is not None
        will_have_tach = tach_path.exists() or (scaffold_tach and tach_available)
        arch_cmd: tuple[str, ...] | None = ("tach", "check") if will_have_tach else None
        tools = ToolsConfig(
            lint=("ruff", "check", "--output-format=json"),
            format=("ruff", "format", "--check"),
            typecheck=typecheck_cmd,
            architecture=arch_cmd,
            test=("pytest", "-q"),
        )
        medium_list = [f"{r}/**" for r in src_roots] if src_roots != ["."] else ["**/*.py"]
        if len(languages) > 1 and "src/**" not in medium_list:
            medium_list.append("src/**")
        medium_globs = tuple(medium_list)
    else:
        tools = ToolsConfig(lint=None, format=None, typecheck=None, architecture=None, test=None)
        medium_globs = ("src/**",)

    test_globs_list: list[str] = list(_detect_test_globs(root)) if has_python else []
    if "typescript" in languages:
        test_globs_list.extend(["**/*.test.ts", "**/*.test.tsx", "**/*.spec.ts", "**/*.spec.tsx"])
    if "rust" in languages:
        test_globs_list.append("tests/**/*.rs")
    test_globs = tuple(dict.fromkeys(test_globs_list)) or ("tests/**/*.py",)
    entrypoint = start_script_entrypoint(root) if "typescript" in languages else None

    contract = Contract(
        project=ProjectConfig(
            name=name,
            ecosystem=languages[0] if len(languages) == 1 else "polyglot",
            python_version=pyver if has_python else None,
            languages=languages,
        ),
        integrity=IntegrityConfig(
            protected_paths=_detect_protected_paths(root, languages),
            protected_test_globs=test_globs,
            forbid_inline_suppressions=_detect_inline_suppressions(languages),
        ),
        tools=tools,
        risk_tiers=RiskTiersConfig(
            high=(),
            medium=medium_globs,
            low=("scripts/**", "docs/**", *([entrypoint] if entrypoint else [])),
        ),
        gate2=Gate2Config(mutate_medium=True),
        source_path=contract_path,
    )

    invaris_dir = root / ".invaris"
    invaris_dir.mkdir(parents=True, exist_ok=True)
    contract_path.write_text(contract.to_toml(), encoding="utf-8")
    gitignore_path = root / INVARIS_GITIGNORE_REL_PATH
    gitignore_path.write_text(INVARIS_GITIGNORE, encoding="utf-8")

    created = [str(contract_path.relative_to(root)), str(gitignore_path.relative_to(root))]

    if has_python and scaffold_tach and tach_available and not tach_path.exists():
        roots_toml = ", ".join(f'"{r}"' for r in src_roots)
        tach_path.write_text(f"source_roots = [{roots_toml}]\n", encoding="utf-8")
        created.append("tach.toml")

    detected_tools = {
        tool: resolve_repo_tool(tool, root) is not None
        for tool in ("ruff", "pyright", "mypy", "tach", "pytest")
    }
    return {
        "repo_root": str(root),
        "project": name,
        "languages": list(languages),
        "git_detected": (root / ".git").exists(),
        "created": created,
        "typecheck_command": list(typecheck_cmd),
        "tach_configured": has_python and tach_path.exists(),
        "detected_tools": detected_tools,
    }
