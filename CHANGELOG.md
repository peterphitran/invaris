# Changelog

All notable changes to Invaris are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
