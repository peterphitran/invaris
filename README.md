# Invaris

Invaris is a local verification gateway for coding agents working on Python, TypeScript, JavaScript, and Rust repos. Rather than letting an agent burn tokens on raw logs or quietly weaken tests, it runs three ordered gates on your diff. Raw logs stay on disk under `.invaris/runs/`, and the agent gets one compact JSON verdict: `PASS`, `FAIL`, or `INCONCLUSIVE`.

Requires Python 3.11+ and Git, with zero third-party runtime dependencies.

## Quick start

```bash
# Install globally (or run with `uvx invaris`)
uv tool install invaris

# Detect repo languages and create .invaris/contract.toml
invaris init

# Wire Git pre-commit, AGENTS.md / CLAUDE.md, and editor hooks
invaris sync

# Fast loop while editing (Gate 0 + Gate 1)
invaris verify --phase iterate --json

# Final check before finishing (adds Gate 2 mutation testing)
invaris verify --phase final --json
```

Useful variants: `invaris verify --staged --max-gate 0` checks only staged Git index changes, `invaris verify --base origin/main --phase final --json` checks a PR branch from its merge-base, and `action.yml` runs the same check in GitHub Actions (see [`docs/v1/ci-github-actions.yml`](docs/v1/ci-github-actions.yml)).

Example verdict:

```json
{
  "run_id": "run_20261211_180000_a1b2",
  "verdict": "PASS",
  "stopped_at_gate": 2,
  "gates": {
    "gate0_static_integrity": "PASS (cached: 2, ran: 2, 0.14s)",
    "gate1_behavior_coverage": "PASS (ran: 4/42 tests, diff_branch_cov: 95%, 0.48s)",
    "gate2_diff_mutation": "PASS (killed: 6, survived: 0, timeout: 0, 1.82s)"
  },
  "findings": []
}
```

## Supported languages

Install your repo's normal tools first. Invaris resolves tools from `.venv/bin`, `node_modules/.bin` (via `bun x` on Bun repos without `node`), or `PATH`.

| Language | Gate 0 (static + anti-tamper) | Gate 1 (tests + diff coverage) | Gate 2 (diff mutation) |
|---|---|---|---|
| Python | `ruff`, `pyright` or `mypy`, optional `tach`, AST test-integrity checks | Impact-selected `pytest`, branch diff coverage, `HEAD` attribution, base probe | Risk-ranked AST mutator with per-line covering tests and mutant cache |
| TypeScript / JS | `tsc`, `biome` or `eslint`, ignore-comment and `.skip`/`.only` checks | `vitest`, `jest`, or `bun test`; Istanbul, V8, or LCOV diff coverage; base probe | Stdlib lexer and mutator in isolated mirrors with symlinked `node_modules` |
| Rust | `cargo check`, `cargo clippy --all-targets -D warnings`, `#[allow]`/`#[ignore]` checks | `cargo llvm-cov` or `nextest`, LLVM JSON/LCOV diff coverage, base probe | Stdlib lexer and mutator with per-worker `CARGO_TARGET_DIR` isolation |

Mixed-language repos work in one verdict via `[project] languages = ["python", "typescript", "rust"]` (or `["auto"]`) in `.invaris/contract.toml`. Edit `[risk_tiers]` in that file to mark paths that require Gate 2 mutation testing and stricter coverage.

## How the gates work

- **Gate 0 (static checks and anti-tamper).** Blocks deleted tests, fewer or weaker assertions, new skip markers, new ignore comments, and edits to `protected_paths`. Runs your formatter, linter, and typechecker on changed files while filtering out pre-existing warnings in untouched files.
- **Gate 1 (impacted tests and diff coverage).** Runs only tests affected by your diff, enforces coverage on changed lines by risk tier, and separates new failures from pre-existing `HEAD` breakage. Also checks that newly added tests fail on the untouched base commit (`new_test_base_probe`).
- **Gate 2 (mutation testing).** Injects small logic bugs into changed `high`-risk lines inside isolated temp copies to confirm your tests actually catch regressions. Prior surviving mutants stay pinned until killed, and all survivors return in one batch so the agent can fix them in one pass.
- **Gate 3 (opt-in blind spec check).** Off by default (`[gate3] enabled = true`, `--phase spec`). Runs black-box requirement cases from `.invaris/spec.toml` without showing the implementation to the judge, catching shared misunderstandings between code and unit tests.

All checks cache by content hash in `.invaris/evidence.db`. Missing tools, crashes, or timeouts return `INCONCLUSIVE` and are never cached.

A linked Git worktree with no contract of its own uses its main checkout's `.invaris/contract.toml`. Its runs and evidence stay in the worktree's own `.invaris/`.

In Claude Code, `invaris sync --targets claude` installs a ~30 ms `PreToolUse` guard (blocking protected-path edits and raw test/lint/format bypasses, customizable under `[hooks.pre_tool_use]`) and a loop-safe `Stop` gate (`invaris guard --hook claude-stop`, which exits 0 when `stop_hook_active` is set). In a Git repo with no contract, the `Stop` gate blocks once per session to say so.

## Follow-up commands

- `invaris repro <run_id> <finding_id> [--exec]` prints or runs the minimal reproducer for one finding.
- `invaris query <type> --run-id <run_id>` inspects `list_runs`, `finding_detail`, `uncovered_lines`, `mutant_diff`, or `raw_log_slice`.
- `invaris status --require-final` exits 0 on a clean tree, a docs/agent-config-only diff with no protected-path edits, or a matching Gate 2 `PASS`, and 2 otherwise.
- `invaris stats` shows cache hits, skipped tests, and tool vs. Invaris time.
- `invaris gc [--dry-run]` trims old runs and compacts `.invaris/evidence.db`.

## MCP server

`invaris mcp` runs a stdio JSON-RPC 2.0 MCP server exposing `verify_patch`, `query_evidence`, and `get_roi_stats`.

For Claude Code (`.mcp.json`) or Cursor (`.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "invaris": { "command": "invaris", "args": ["mcp"] }
  }
}
```

For Codex (`~/.codex/config.toml`), set `[mcp_servers.invaris]` with `command = "invaris"` and `args = ["mcp"]`. For OpenCode (`opencode.json`), add a local entry under `mcp.invaris` with `command: ["invaris", "mcp"]`.

## Benchmark highlights

Paired evaluations compared coding agents using raw tools (`pytest`, `ruff`, `mypy`) against the same agents using Invaris:

- **Single-file bug fixes (M4.1, 9 tasks in `pluggy`, `packaging`, `click`).** Matched 9/9 hidden passes with zero crashes, 17.6% lower API cost, 25.9% faster median task time, and boundary mutants caught on two `click` tasks that the baseline missed ([report](docs/v1/m4-1-results.md)).
- **Multi-file patches (M5.1, 11 tasks in `werkzeug`, `starlette`, `attrs`).** Matched 11/11 hidden passes with 7.08x log compression, 0 net-new `# type: ignore` comments (vs. 21 in baseline patches), and a Gate 2 verification cost of about `$0.03` per task on Sonnet 5.5 ([report](docs/v1/m5-results.md)).
- **Budget models and advisor pairing (M6, 110 paired runs).** `Haiku + Invaris` passed 9/11 tasks with 200 mutants killed and 0 survived at `$0.244`, which is 11.8x cheaper than `Haiku + Opus advisor` (`$2.881`) and 6.5x cheaper than unguarded Sonnet (`$1.595`). Pairing Invaris with the Opus advisor cut advisor calls by 53.8% and total cost by 49.5% ([Track A](docs/v1/m6-track-a-results.md), [Track B](docs/v1/m6-track-b-results.md)).

## Docs and license

- [Architecture and schema spec (`docs/v1/SPEC.md`)](docs/v1/SPEC.md)
- [Changelog (`CHANGELOG.md`)](CHANGELOG.md)
- [GitHub Actions example (`docs/v1/ci-github-actions.yml`)](docs/v1/ci-github-actions.yml)
- MIT License ([`LICENSE`](LICENSE))
