"""Read the root package.json of a TypeScript project without depending on the contract."""

from __future__ import annotations

import json
from pathlib import Path


def read_package_json(repo_root: Path) -> dict[str, object]:
    """Return the root `package.json` object, or `{}` when it is missing or malformed."""
    try:
        data = json.loads((repo_root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
