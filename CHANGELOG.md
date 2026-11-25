# Changelog

All notable changes to Invaris are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-11-25

Initial public release of **Invaris**, a local-first, deterministic behavioral verification gateway
for Python coding agents with zero third-party runtime dependencies.

### Added
- **Fail-fast 3-gate verification funnel (`invaris verify`):**
  - **Gate 0 (Static & Anti-Tamper):** AST test-integrity checks (detects test/assertion removal,
    new skip/xfail markers, inline suppressions, and edits to `protected_paths`), changed-file-scoped
    `ruff format --check` with scoped reproducers, `ruff check`, `pyright`/`mypy` typechecking,
    optional `tach check` architecture boundary checks, and brownfield untouched-file filtering.
  - **Gate 1 (Impact Tests & Diff Coverage):** Impact-selected `pytest` via `.invaris/evidence.db`
    coverage mapping with AST import-graph fallback, `INVARIS_NODEIDS_FILE` selection (avoiding
    `ARG_MAX` limits), diff branch coverage enforcement by risk tier, root-cause failure
    deduplication, and `HEAD` worktree attribution (`patch_introduced` vs. `pre_existing`).
  - **Gate 2 (Parallel Diff-Scoped AST Mutation):** Bounded AST mutations on changed high-risk
    hunks executed across isolated per-worker temp mirrors (`gate2.max_workers = 4` default) with
    deterministic sorted findings and shared deadline enforcement.
- **Zero-dependency packaging & local tooling resolution:**
  - Pure Python stdlib runtime (`dependencies = []`, Python 3.11+).
  - Automatic detection and execution of `ruff`, `pyright`, `mypy`, `tach`, and `pytest` from
    `<repo>/.venv/bin` and `<repo>/venv/bin` before falling back to global `PATH`.
- **SQLite evidence store, edit-loop caching & ROI telemetry:**
  - Content-hashed cache in `.invaris/evidence.db` with fail-closed `INCONCLUSIVE` handling (never
    cached).
  - On-demand evidence inspection (`invaris query`, `invaris repro [--exec]`) and cumulative ROI
    reporting (`invaris stats`).
- **Agent & Git integration:**
  - `invaris init` for scaffolding `.invaris/contract.toml`, `.invaris/.gitignore`, and optional
    `tach.toml`.
  - `invaris sync` for compiling contracts into `.git/hooks/pre-commit`, `AGENTS.md`,
    `.claude/settings.json` (`invaris guard`), and `.cursor/rules/invaris.mdc`.
  - `invaris mcp` pure-stdlib JSON-RPC 2.0 stdio MCP server exposing `verify_patch`,
    `query_evidence`, and `get_roi_stats`.
- **Evaluation:**
  - Milestone 4.1 paired evaluation protocol and results (`docs/v1/m4-protocol.md`,
    `docs/v1/m4-results.md`, `docs/v1/m4-1-results.md`, formal `GO` verdict).
