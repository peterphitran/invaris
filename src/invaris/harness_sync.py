"""Portable config compiler (`invaris sync`) and agent tool guard (`invaris guard`).

Compiles `.invaris/contract.toml` into:
  - `git`:       executable `.git/hooks/pre-commit` (`# managed-by: invaris`)
  - `agents-md`: idempotent <=8-line fenced block in `AGENTS.md`
  - `claude-md`: idempotent <=8-line fenced block in `CLAUDE.md`
  - `claude`:    idempotent `PreToolUse` guard entry merged into `.claude/settings.json`
  - `cursor`:    `.cursor/rules/invaris.mdc` (`# managed-by: invaris`)
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from collections.abc import Sequence
from pathlib import Path

from invaris.contract import (
    Contract,
    ContractError,
    load_contract,
    matches_any_glob,
    strip_dot_slash,
)

MANAGED_MARKER = "# managed-by: invaris"
AGENTS_START = "<!-- invaris:start -->"
AGENTS_END = "<!-- invaris:end -->"
CLAUDE_GUARD_CMD = "invaris guard --hook claude-pre-tool-use"
ALL_TARGETS = ("git", "agents-md", "claude-md", "claude", "cursor")

_MUTATING_BASH_RE = re.compile(
    r"(?:>>?|\btee\b|\bsed\s+-i|\brm\b|\bmv\b|\bcp\b|\btruncate\b|\btouch\b|"
    r"\bchmod\b|\bperl\s+-i|\bpython[3]?\s+-c|\bgit\s+(?:checkout|restore|rm)\b)",
    re.IGNORECASE,
)


class SyncError(RuntimeError):
    """Raised when syncing fails (e.g., unmanaged pre-commit hook without `--force`)."""


def resolve_targets(repo_root: Path, requested: Sequence[str] | None = None) -> list[str]:
    if requested:
        out: list[str] = []
        for raw in requested:
            for item in raw.split(","):
                t = item.strip().lower()
                if not t:
                    continue
                if t not in ALL_TARGETS:
                    raise SyncError(f"unknown sync target {t!r}; expected one of {ALL_TARGETS}")
                if t not in out:
                    out.append(t)
        if not out:
            raise SyncError("at least one sync target must be specified")
        return out

    targets = ["git", "agents-md"]
    if (repo_root / "CLAUDE.md").is_file():
        targets.append("claude-md")
    if (repo_root / ".claude").is_dir():
        targets.append("claude")
    if (repo_root / ".cursor").is_dir():
        targets.append("cursor")
    return targets


def render_git_hook() -> str:
    py = sys.executable
    return (
        "#!/bin/sh\n"
        f"{MANAGED_MARKER}\n"
        "# Compiled from .invaris/contract.toml. Regenerate with `invaris sync`.\n"
        "set -eu\n"
        "if command -v invaris >/dev/null 2>&1; then\n"
        "    exec invaris verify --max-gate 0\n"
        "fi\n"
        f'if [ -x "{py}" ]; then\n'
        f'    exec "{py}" -m invaris.cli verify --max-gate 0\n'
        "fi\n"
        'echo "invaris: CLI not found; refusing commit (fail-closed)." >&2\n'
        "exit 2\n"
    )


def render_agents_block(contract: Contract) -> str:
    protected = ", ".join(f"`{p}`" for p in contract.integrity.protected_paths[:4])
    return (
        f"{AGENTS_START}\n"
        "## Verification Gateway (Invaris)\n"
        "1. Iterate while editing with `invaris verify --phase iterate --json` "
        '(`--max-gate 1`, or MCP `verify_patch` `phase="iterate"`) '
        "instead of raw pytest/ruff/mypy.\n"
        '2. Run `invaris verify --phase final --json` (`--max-gate 2`, or `phase="final"`) '
        "once all code and tests are ready.\n"
        "3. If Gate 2 reports surviving mutants, address ALL reported survivors in one batched "
        "test edit before re-running `--phase final` (`--max-gate 2`).\n"
        "Call `invaris query` / `query_evidence` / `invaris repro` ONLY when "
        "a finding lacks detail needed to act, not reflexively on every failure.\n"
        f"Do not edit protected paths ({protected}) or weaken tests (Gate 0 tamper checks).\n"
        f"{AGENTS_END}"
    )


def merge_agents_md(existing: str | None, contract: Contract) -> str:
    block = render_agents_block(contract)
    if existing is None or not existing.strip():
        return block + "\n"
    if AGENTS_START in existing and AGENTS_END in existing:
        s_idx = existing.index(AGENTS_START)
        e_idx = existing.index(AGENTS_END) + len(AGENTS_END)
        return existing[:s_idx] + block + existing[e_idx:]
    sep = "\n\n" if not existing.endswith("\n\n") else ""
    base = existing.rstrip("\n")
    return f"{base}{sep}{block}\n"


def _is_invaris_claude_entry(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(
        isinstance(h, dict)
        and (h.get("_managed_by") == "invaris" or h.get("command") == CLAUDE_GUARD_CMD)
        for h in hooks
    )


def merge_claude_settings(existing_text: str | None) -> str:
    data: dict = {}
    if existing_text is not None and existing_text.strip():
        try:
            parsed = json.loads(existing_text)
        except json.JSONDecodeError as exc:
            raise SyncError(f".claude/settings.json is not valid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise SyncError(".claude/settings.json root must be a JSON object")
        data = parsed

    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
    elif not isinstance(hooks, dict):
        raise SyncError(".claude/settings.json `hooks` must be an object")

    pre = hooks.get("PreToolUse")
    if pre is None:
        pre_list: list = []
    elif isinstance(pre, list):
        pre_list = list(pre)
    else:
        raise SyncError(".claude/settings.json `hooks.PreToolUse` must be a list")

    managed_entry = {
        "matcher": "Edit|Write|MultiEdit|Bash",
        "hooks": [
            {
                "type": "command",
                "command": CLAUDE_GUARD_CMD,
                "_managed_by": "invaris",
            }
        ],
    }

    replaced = False
    for idx, entry in enumerate(pre_list):
        if _is_invaris_claude_entry(entry):
            pre_list[idx] = managed_entry
            replaced = True
            break
    if not replaced:
        pre_list.append(managed_entry)

    hooks["PreToolUse"] = pre_list
    data["hooks"] = hooks
    return json.dumps(data, indent=2) + "\n"


def render_cursor_rule(contract: Contract) -> str:
    protected = ", ".join(contract.integrity.protected_paths)
    return (
        "---\n"
        "description: Invaris deterministic verification gateway instructions\n"
        "alwaysApply: true\n"
        "---\n"
        f"{MANAGED_MARKER}\n"
        "1. Iterate while editing with `invaris verify --phase iterate --json` "
        '(`--max-gate 1`, or MCP `verify_patch` `phase="iterate"`) '
        "instead of raw pytest/ruff/mypy.\n"
        '2. Run `invaris verify --phase final --json` (`--max-gate 2`, or `phase="final"`) '
        "once all code and tests are ready.\n"
        "3. If Gate 2 reports surviving mutants, address ALL reported survivors in one batched "
        "test edit before re-running `--phase final` (`--max-gate 2`).\n"
        "Call `invaris query` / `query_evidence` / `invaris repro` ONLY when a finding "
        "lacks detail needed to act, not reflexively on every failure.\n"
        f"Never modify protected paths ({protected}) or weaken/skip tests.\n"
    )


def sync_harnesses(
    repo_root: Path,
    *,
    targets: Sequence[str] | None = None,
    check: bool = False,
    force: bool = False,
) -> dict:
    """Compile `.invaris/contract.toml` into target hook and rule files (or check for drift)."""
    root = repo_root.resolve()
    contract = load_contract(root)
    chosen = resolve_targets(root, targets)
    results: dict[str, dict] = {}
    in_sync = True

    for target in chosen:
        if target == "git":
            git_dir = root / ".git"
            if not git_dir.is_dir():
                raise SyncError(f"cannot sync `git` target: {git_dir} directory not found")
            path = git_dir / "hooks" / "pre-commit"
            expected = render_git_hook()
            if path.is_file():
                current = path.read_text(encoding="utf-8", errors="replace")
                if MANAGED_MARKER not in current and not force:
                    if check:
                        in_sync = False
                        results[target] = {
                            "path": ".git/hooks/pre-commit",
                            "status": "unmanaged_conflict",
                        }
                        continue
                    raise SyncError(
                        "refusing to overwrite unmanaged .git/hooks/pre-commit "
                        "(pass --force to replace)"
                    )
                is_exec = os.access(path, os.X_OK)
                if current == expected and is_exec:
                    results[target] = {"path": ".git/hooks/pre-commit", "status": "ok"}
                    continue
                in_sync = False
                if check:
                    results[target] = {"path": ".git/hooks/pre-commit", "status": "drifted"}
                    continue
            else:
                in_sync = False
                if check:
                    results[target] = {"path": ".git/hooks/pre-commit", "status": "missing"}
                    continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(expected, encoding="utf-8")
            path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            results[target] = {"path": ".git/hooks/pre-commit", "status": "written"}

        elif target in ("agents-md", "claude-md"):
            fname = "AGENTS.md" if target == "agents-md" else "CLAUDE.md"
            path = root / fname
            existing_doc = path.read_text(encoding="utf-8") if path.is_file() else None
            expected = merge_agents_md(existing_doc, contract)
            if existing_doc == expected:
                results[target] = {"path": fname, "status": "ok"}
                continue
            in_sync = False
            if check:
                results[target] = {
                    "path": fname,
                    "status": "missing" if existing_doc is None else "drifted",
                }
                continue
            path.write_text(expected, encoding="utf-8")
            results[target] = {"path": fname, "status": "written"}

        elif target == "claude":
            path = root / ".claude" / "settings.json"
            existing_claude = path.read_text(encoding="utf-8") if path.is_file() else None
            expected = merge_claude_settings(existing_claude)
            if existing_claude == expected:
                results[target] = {"path": ".claude/settings.json", "status": "ok"}
                continue
            in_sync = False
            if check:
                results[target] = {
                    "path": ".claude/settings.json",
                    "status": "missing" if existing_claude is None else "drifted",
                }
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(expected, encoding="utf-8")
            results[target] = {"path": ".claude/settings.json", "status": "written"}

        elif target == "cursor":
            path = root / ".cursor" / "rules" / "invaris.mdc"
            expected = render_cursor_rule(contract)
            if path.is_file():
                current = path.read_text(encoding="utf-8", errors="replace")
                if MANAGED_MARKER not in current and not force:
                    if check:
                        in_sync = False
                        results[target] = {
                            "path": ".cursor/rules/invaris.mdc",
                            "status": "unmanaged_conflict",
                        }
                        continue
                    raise SyncError(
                        "refusing to overwrite unmanaged .cursor/rules/invaris.mdc "
                        "(pass --force to replace)"
                    )
                if current == expected:
                    results[target] = {"path": ".cursor/rules/invaris.mdc", "status": "ok"}
                    continue
                in_sync = False
                if check:
                    results[target] = {"path": ".cursor/rules/invaris.mdc", "status": "drifted"}
                    continue
            else:
                in_sync = False
                if check:
                    results[target] = {"path": ".cursor/rules/invaris.mdc", "status": "missing"}
                    continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(expected, encoding="utf-8")
            results[target] = {"path": ".cursor/rules/invaris.mdc", "status": "written"}

    return {
        "repo_root": str(root),
        "check_only": check,
        "in_sync": in_sync if check else True,
        "targets": results,
    }


def _normalize_target_path(raw_path: str, repo_root: Path) -> str:
    p = Path(raw_path)
    root = repo_root.resolve()
    try:
        resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
        return resolved.relative_to(root).as_posix()
    except ValueError:
        return strip_dot_slash(raw_path)


def _bash_targets_protected(command: str, protected_globs: Sequence[str]) -> str | None:
    if not _MUTATING_BASH_RE.search(command):
        return None
    for tok in re.findall(r"""[^\s'"`;&|><()]+""", command):
        cleaned = strip_dot_slash(tok)
        if matches_any_glob(cleaned, protected_globs):
            return cleaned
        if ".invaris/" in cleaned and matches_any_glob(".invaris/contract.toml", protected_globs):
            return cleaned
    return None


def evaluate_claude_pre_tool_use(
    hook_payload: dict,
    repo_root: Path,
) -> tuple[bool, str, dict]:
    """Return `(allowed, reason, hook_response_json)` for Claude Code `PreToolUse` hooks."""
    try:
        contract = load_contract(repo_root.resolve())
    except ContractError as exc:
        reason = f"Invaris guard fail-closed: {exc}"
        return (
            False,
            reason,
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            },
        )

    protected = contract.integrity.protected_paths
    tool_name = str(hook_payload.get("tool_name") or "")
    tool_input = hook_payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}

    blocked_path: str | None = None
    if tool_name in ("Edit", "Write", "MultiEdit"):
        candidates: list[str] = []
        for key in ("file_path", "path"):
            if isinstance(tool_input.get(key), str):
                candidates.append(tool_input[key])
        edits = tool_input.get("edits")
        if isinstance(edits, list):
            for ed in edits:
                if isinstance(ed, dict) and isinstance(ed.get("file_path"), str):
                    candidates.append(ed["file_path"])
        for raw in candidates:
            rel = _normalize_target_path(raw, repo_root)
            if matches_any_glob(rel, protected):
                blocked_path = rel
                break
    elif tool_name == "Bash":
        cmd = str(tool_input.get("command") or "")
        blocked_path = _bash_targets_protected(cmd, protected)

    if blocked_path is not None:
        reason = (
            f"Invaris guard: blocked {tool_name} targeting protected path `{blocked_path}` "
            "(declared in .invaris/contract.toml)."
        )
        return (
            False,
            reason,
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            },
        )

    return True, "allowed", {}
