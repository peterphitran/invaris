# Changelog

All notable changes to Invaris are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - 2026-11-26

### Added

- **Gate 1 new-test fail-on-base probe (`[gate1].new_test_base_probe`).**
  - Configurable mode (`"off"`, `"advisory"` default, or `"strict"`), backward-compatible with existing `.invaris/contract.toml` files.
  - Triggers at the end of Gate 1 only when Gate 1 passed on the candidate tree and both production and test files changed.
  - Selects targets via scoped nodeid diff (`candidate_nodeids - head_nodeids`) with an AST-diff fallback for modified existing tests, skipping cleanly when no test logic changed.
  - Checks out `HEAD` in an isolated temporary worktree (always removed in `finally`), overlays only changed/added test files, `conftest.py`, and test helpers while keeping production code at `HEAD`, and runs fail-fast `pytest -x` via `INVARIS_NODEIDS_FILE` (`ARG_MAX`-safe).
  - Classifies exit codes `1` and `2` (including `ImportError` for brand-new production symbols) as discriminating `PASS`, exit code `0` as `tautological_new_tests` (advisory `gaps[]` entry capped at 10 sample nodeids, or blocking Gate 1 `FAIL` with `invaris repro` support in `strict` mode), and exit codes `3`/`4`/`5` or timeout as fail-closed `INCONCLUSIVE` (never cached).
  - Caches deterministic base-probe verdicts in SQLite (`base_probe_cache` keyed by `(base_sha, changed_test_files_hash, target_nodeids_hash)`) so subsequent production-only edits reuse cached verdicts without re-running `HEAD`, and attributes probe subprocess latency accurately to `tool_elapsed_ms`.

### Fixed

- **First-commit contract onboarding.** Gate 0 integrity now permits newly added `.invaris/contract.toml` (and `.invaris/.gitignore`) when `.invaris/contract.toml` does not yet exist in `HEAD`, allowing initial onboarding commits to pass the pre-commit hook without `--no-verify` while continuing to block edits or deletions of already-committed contracts.
- **Adapter package import order.** Made `invaris.adapters` re-export `Gate1Result` and `run_gate1` lazily so importing `invaris.head_baseline` standalone never triggers a circular import.

## [1.0.0] - 2026-11-25

Initial public release of Invaris, a local verification gateway for Python coding agents with no third-party runtime dependencies.

### Added

- **Three-gate verification pipeline (`invaris verify`).**
  - Gate 0 runs AST test-integrity checks (detecting deleted tests, reduced assertions, new skip or xfail markers, inline suppressions, and edits to `protected_paths`), changed-file-scoped `ruff format --check` with scoped reproducers, `ruff check`, `pyright` or `mypy`, optional `tach check`, and untouched-file filtering for brownfield repos.
  - Gate 1 runs impact-selected `pytest` using `.invaris/evidence.db` coverage maps with an AST import-graph fallback and `INVARIS_NODEIDS_FILE` selection to avoid `ARG_MAX` errors. It enforces diff branch coverage by risk tier, deduplicates cascading failures, and attributes failures against a `HEAD` worktree (`patch_introduced` vs. `pre_existing`).
  - Gate 2 runs bounded AST mutations on changed high-risk hunks across isolated per-worker temporary mirrors (`gate2.max_workers = 4` by default), with deterministic sorted findings and a shared deadline.
- **Zero-dependency packaging and repo-venv tool resolution.**
  - Pure Python stdlib runtime (`dependencies = []`, Python 3.11+).
  - Automatic detection and execution of `ruff`, `pyright`, `mypy`, `tach`, and `pytest` from `<repo>/.venv/bin` and `<repo>/venv/bin` before falling back to `PATH`.
- **SQLite evidence store, edit-loop caching, and ROI telemetry.**
  - Content-hashed cache in `.invaris/evidence.db` that fails closed and never caches `INCONCLUSIVE` results.
  - On-demand evidence inspection (`invaris query`, `invaris repro [--exec]`) and cumulative ROI reporting (`invaris stats`).
- **Agent and Git integrations.**
  - `invaris init` creates `.invaris/contract.toml`, `.invaris/.gitignore`, and optional `tach.toml`.
  - `invaris sync` compiles contracts into `.git/hooks/pre-commit`, `AGENTS.md`, `.claude/settings.json` (`invaris guard`), and `.cursor/rules/invaris.mdc`.
  - `invaris mcp` runs a stdlib JSON-RPC 2.0 stdio MCP server with `verify_patch`, `query_evidence`, and `get_roi_stats`.
- **Evaluation.**
  - Milestone 4.1 paired evaluation protocol and results (`docs/v1/m4-protocol.md`, `docs/v1/m4-results.md`, `docs/v1/m4-1-results.md`, `GO` verdict).
