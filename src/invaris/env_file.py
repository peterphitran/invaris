"""Read `[tools] env_file` so tools see the settings a developer's shell would load."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

_QUOTES = ("'", '"')


def read_env_file(path: Path) -> dict[str, str] | None:
    """Parse `KEY=VALUE` lines; return None when the file does not exist."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in _QUOTES:
            value = value[1:-1]
        values[key] = value
    return values


def with_env_file(env: Mapping[str, str] | None, values: Mapping[str, str]) -> dict[str, str]:
    """Layer file values under the real environment, which wins as it does with dotenv."""
    merged = dict(values)
    merged.update(os.environ if env is None else env)
    return merged
