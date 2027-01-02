from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from invaris.contract import Contract, ContractError, ProjectConfig, ToolsConfig, parse_contract

_SECTIONS = ("budgets", "gate1", "gate2", "gate3", "integrity", "tools", "risk_tiers", "hooks")


def _changed_value(field: dataclasses.Field[Any], current: object) -> object | None:
    kind = str(field.type)
    if "bool" in kind:
        return not current if isinstance(current, bool) else True
    if "int" in kind and "float" not in kind:
        return int(current or 0) + 3  # type: ignore[call-overload]
    if "float" in kind:
        return float(current or 0) + 2.5  # type: ignore[arg-type]
    if "tuple" in kind and "str" in kind:
        return ("x/**/*.py",)
    if "str" in kind:
        return "zz"
    return None


def _every_single_field_change() -> list[tuple[str, str, object]]:
    base = Contract(project=ProjectConfig(name="demo"), tools=ToolsConfig(lint=("ruff",)))
    changes = []
    for section in _SECTIONS:
        sub = getattr(base, section)
        for field in dataclasses.fields(sub):
            value = _changed_value(field, getattr(sub, field.name))
            if value is not None:
                changes.append((section, field.name, value))
    return changes


@pytest.mark.parametrize(("section", "name", "value"), _every_single_field_change())
def test_a_changed_contract_field_survives_writing_and_reading_back(
    section: str, name: str, value: object
) -> None:
    base = Contract(project=ProjectConfig(name="demo"), tools=ToolsConfig(lint=("ruff",)))
    changed = dataclasses.replace(
        base, **{section: dataclasses.replace(getattr(base, section), **{name: value})}
    )
    try:
        parse_contract(changed.to_toml())
    except ContractError:
        pytest.skip(f"{section}.{name} = {value!r} is not a valid setting")
    assert getattr(getattr(parse_contract(changed.to_toml()), section), name) == value
