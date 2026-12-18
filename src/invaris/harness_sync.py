"""Portable config compiler (`invaris sync`) and agent tool guard (`invaris guard`).

Compiles `.invaris/contract.toml` into:
  - `git`:       executable `.git/hooks/pre-commit` (`# managed-by: invaris`)
  - `agents-md`: idempotent <=8-line fenced block in `AGENTS.md`
  - `claude-md`: idempotent <=8-line fenced block in `CLAUDE.md`
  - `claude`:    idempotent `PreToolUse` guard and loop-safe `Stop` guard entries merged into
                 `.claude/settings.json`
  - `cursor`:    `.cursor/rules/invaris.mdc`, `.cursor/hooks/invaris-stop.sh`
                 (`# managed-by: invaris`), and a `stop` entry merged into `.cursor/hooks.json`
  - `opencode`:  `.opencode/plugins/invaris-stop.js` (`// managed-by: invaris`) running the
                 `invaris status --require-final` gate on `session.idle`
"""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from invaris.contract import (
    Contract,
    load_contract,
)
from invaris.pre_tool_guard import evaluate_claude_pre_tool_use

MANAGED_MARKER = "# managed-by: invaris"
AGENTS_START = "<!-- invaris:start -->"
AGENTS_END = "<!-- invaris:end -->"
OPENCODE_MARKER = "// managed-by: invaris"
CLAUDE_GUARD_CMD = "invaris guard --hook claude-pre-tool-use"
CLAUDE_STOP_CMD = "invaris guard --hook claude-stop"
STOP_GATE_CMD = "invaris status --require-final --json"
CURSOR_STOP_SCRIPT_REL = ".cursor/hooks/invaris-stop.sh"
CURSOR_STOP_CMD = f"sh {CURSOR_STOP_SCRIPT_REL}"
CURSOR_HOOKS_REL = ".cursor/hooks.json"
CURSOR_RULE_REL = ".cursor/rules/invaris.mdc"
OPENCODE_PLUGIN_REL = ".opencode/plugins/invaris-stop.js"
ALL_TARGETS = ("git", "agents-md", "claude-md", "claude", "cursor", "opencode")
STOP_BLOCK_MESSAGE = (
    "Invaris: the working tree has no passing Gate 2 verification. "
    "Run `invaris verify --phase final --json` before finishing."
)

__all__ = [
    "ALL_TARGETS",
    "AGENTS_END",
    "AGENTS_START",
    "CLAUDE_GUARD_CMD",
    "CLAUDE_STOP_CMD",
    "CURSOR_HOOKS_REL",
    "CURSOR_RULE_REL",
    "CURSOR_STOP_CMD",
    "CURSOR_STOP_SCRIPT_REL",
    "MANAGED_MARKER",
    "OPENCODE_MARKER",
    "OPENCODE_PLUGIN_REL",
    "STOP_BLOCK_MESSAGE",
    "STOP_GATE_CMD",
    "SyncError",
    "evaluate_claude_pre_tool_use",
    "merge_agents_md",
    "merge_claude_settings",
    "merge_cursor_hooks",
    "render_agents_block",
    "render_cursor_rule",
    "render_cursor_stop_script",
    "render_git_hook",
    "render_opencode_plugin",
    "resolve_targets",
    "sync_harnesses",
]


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
    if (repo_root / ".opencode").is_dir() or any(
        (repo_root / name).is_file() for name in ("opencode.json", "opencode.jsonc")
    ):
        targets.append("opencode")
    return targets


def render_git_hook() -> str:
    py = sys.executable
    return (
        "#!/bin/sh\n"
        f"{MANAGED_MARKER}\n"
        "# Compiled from .invaris/contract.toml. Regenerate with `invaris sync`.\n"
        "set -eu\n"
        "if command -v invaris >/dev/null 2>&1; then\n"
        "    exec invaris verify --staged --max-gate 0\n"
        "fi\n"
        f'if [ -x "{py}" ]; then\n'
        f'    exec "{py}" -m invaris.cli verify --staged --max-gate 0\n'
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


def _is_invaris_hook_entry(entry: object, commands: Sequence[str]) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(
        isinstance(h, dict) and (h.get("_managed_by") == "invaris" or h.get("command") in commands)
        for h in hooks
    )


def _load_json_object(existing_text: str | None, label: str) -> dict:
    if existing_text is None or not existing_text.strip():
        return {}
    try:
        parsed = json.loads(existing_text)
    except json.JSONDecodeError as exc:
        raise SyncError(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SyncError(f"{label} root must be a JSON object")
    return parsed


def _upsert_hook_entry(
    hooks: dict,
    event: str,
    entry: dict,
    is_managed: Callable[[object], bool],
    label: str,
) -> None:
    current = hooks.get(event)
    if current is None:
        entries: list = []
    elif isinstance(current, list):
        entries = list(current)
    else:
        raise SyncError(f"{label} `hooks.{event}` must be a list")
    for idx, existing in enumerate(entries):
        if is_managed(existing):
            entries[idx] = entry
            break
    else:
        entries.append(entry)
    hooks[event] = entries


def merge_claude_settings(existing_text: str | None) -> str:
    label = ".claude/settings.json"
    data = _load_json_object(existing_text, label)
    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
    elif not isinstance(hooks, dict):
        raise SyncError(f"{label} `hooks` must be an object")

    _upsert_hook_entry(
        hooks,
        "PreToolUse",
        {
            "matcher": "Edit|Write|MultiEdit|Bash",
            "hooks": [{"type": "command", "command": CLAUDE_GUARD_CMD, "_managed_by": "invaris"}],
        },
        lambda e: _is_invaris_hook_entry(e, (CLAUDE_GUARD_CMD,)),
        label,
    )
    _upsert_hook_entry(
        hooks,
        "Stop",
        {"hooks": [{"type": "command", "command": CLAUDE_STOP_CMD, "_managed_by": "invaris"}]},
        lambda e: _is_invaris_hook_entry(e, (CLAUDE_STOP_CMD, STOP_GATE_CMD)),
        label,
    )
    data["hooks"] = hooks
    return json.dumps(data, indent=2) + "\n"


def merge_cursor_hooks(existing_text: str | None) -> str:
    label = CURSOR_HOOKS_REL
    data = _load_json_object(existing_text, label)
    data.setdefault("version", 1)
    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
    elif not isinstance(hooks, dict):
        raise SyncError(f"{label} `hooks` must be an object")

    def is_managed(entry: object) -> bool:
        return isinstance(entry, dict) and (
            entry.get("_managed_by") == "invaris" or entry.get("command") == CURSOR_STOP_CMD
        )

    _upsert_hook_entry(
        hooks,
        "stop",
        {"command": CURSOR_STOP_CMD, "loop_limit": 5, "_managed_by": "invaris"},
        is_managed,
        label,
    )
    data["hooks"] = hooks
    return json.dumps(data, indent=2) + "\n"


def render_cursor_stop_script() -> str:
    payload = json.dumps({"followup_message": STOP_BLOCK_MESSAGE})
    return (
        "#!/bin/sh\n"
        f"{MANAGED_MARKER}\n"
        "cat >/dev/null\n"
        "command -v invaris >/dev/null 2>&1 || exit 0\n"
        f"invaris status --require-final --json >/dev/null 2>&1\n"
        "rc=$?\n"
        'if [ "$rc" -eq 2 ]; then\n'
        f"    printf '%s\\n' '{payload}'\n"
        "fi\n"
        "exit 0\n"
    )


def render_opencode_plugin() -> str:
    return (
        f"{OPENCODE_MARKER}\n"
        "const MAX_CONSECUTIVE_BLOCKS = 5;\n"
        "\n"
        "export const InvarisStopGate = async ({ client, $, directory }) => {\n"
        "  const blocks = new Map();\n"
        "  return {\n"
        "    event: async ({ event }) => {\n"
        '      if (event.type !== "session.idle") return;\n'
        "      const sessionID = event.properties.sessionID;\n"
        f"      const res = await $`{STOP_GATE_CMD}`.cwd(directory).quiet().nothrow();\n"
        "      if (res.exitCode !== 2) {\n"
        "        blocks.delete(sessionID);\n"
        "        return;\n"
        "      }\n"
        "      const count = (blocks.get(sessionID) ?? 0) + 1;\n"
        "      blocks.set(sessionID, count);\n"
        "      if (count > MAX_CONSECUTIVE_BLOCKS) return;\n"
        f"      let text = {json.dumps(STOP_BLOCK_MESSAGE)};\n"
        "      try {\n"
        "        const verdict = JSON.parse(res.stdout.toString());\n"
        "        text = `Invaris: ${verdict.reason}. ${verdict.next_step}`;\n"
        "      } catch {}\n"
        "      await client.session.prompt({\n"
        "        path: { id: sessionID },\n"
        '        body: { parts: [{ type: "text", text }] },\n'
        "      });\n"
        "    },\n"
        "  };\n"
        "};\n"
    )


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


_STATUS_RANK = ("ok", "written", "missing", "drifted", "unmanaged_conflict")


def _sync_files(
    root: Path,
    files: Sequence[tuple[str, str, tuple[str, ...]]],
    *,
    check: bool,
    force: bool,
) -> tuple[dict, bool]:
    """Sync `(rel_path, expected_text, managed_markers)` files; empty markers mean merged JSON."""
    statuses: list[dict] = []
    in_sync = True
    for rel, expected, markers in files:
        path = root / rel
        if path.is_file():
            current = path.read_text(encoding="utf-8", errors="replace")
            if markers and not any(m in current for m in markers) and not force:
                if not check:
                    raise SyncError(
                        f"refusing to overwrite unmanaged {rel} (pass --force to replace)"
                    )
                in_sync = False
                statuses.append({"path": rel, "status": "unmanaged_conflict"})
                continue
            if current == expected:
                statuses.append({"path": rel, "status": "ok"})
                continue
            in_sync = False
            if check:
                statuses.append({"path": rel, "status": "drifted"})
                continue
        else:
            in_sync = False
            if check:
                statuses.append({"path": rel, "status": "missing"})
                continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(expected, encoding="utf-8")
        statuses.append({"path": rel, "status": "written"})
    worst = max(statuses, key=lambda st: _STATUS_RANK.index(st["status"]))
    result: dict = {"path": statuses[0]["path"], "status": worst["status"]}
    if len(statuses) > 1:
        result["files"] = statuses
    return result, in_sync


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
            hooks_path = root / CURSOR_HOOKS_REL
            existing_hooks = (
                hooks_path.read_text(encoding="utf-8") if hooks_path.is_file() else None
            )
            files = [
                (CURSOR_RULE_REL, render_cursor_rule(contract), (MANAGED_MARKER,)),
                (CURSOR_STOP_SCRIPT_REL, render_cursor_stop_script(), (MANAGED_MARKER,)),
                (CURSOR_HOOKS_REL, merge_cursor_hooks(existing_hooks), ()),
            ]
            results[target], target_in_sync = _sync_files(root, files, check=check, force=force)
            in_sync = in_sync and target_in_sync

        elif target == "opencode":
            files = [
                (
                    OPENCODE_PLUGIN_REL,
                    render_opencode_plugin(),
                    (OPENCODE_MARKER, MANAGED_MARKER),
                )
            ]
            results[target], target_in_sync = _sync_files(root, files, check=check, force=force)
            in_sync = in_sync and target_in_sync

    return {
        "repo_root": str(root),
        "check_only": check,
        "in_sync": in_sync if check else True,
        "targets": results,
    }
