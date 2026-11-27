# Changelog

All notable changes to Invaris are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - 2026-11-26

### Added

- **Gate 1 new-test fail-on-base probe (`[gate1].new_test_base_probe`).**
  - Supports `"off"`, `"advisory"` (default), and `"strict"`, backward-compatible with existing `.invaris/contract.toml` files.
  - Runs at the end of Gate 1 only when Gate 1 passed on the candidate tree and both production and test files changed.
  - Selects targets via scoped nodeid diff (`candidate_nodeids - head_nodeids`) with a semantic AST-diff fallback for modified existing tests, skipping when no test logic changed.
  - Checks out `HEAD` in an isolated temporary worktree (guarded cleanup in `finally` with startup-level `sitecustomize.py` isolation against editable `.pth` and PEP 660 `sys.meta_path` installs). Overlays only changed/added/deleted test files, `conftest.py`, and dedicated test-directory helpers while keeping production code at `HEAD`, and runs fail-fast `pytest -x` with forwarded `[tools].test` flags via `INVARIS_NODEIDS_FILE`.
  - Classifies verified target/overlay failures on exit codes `1` and `2` (including `ImportError` for new production symbols) as discriminating `PASS`. Exit code `0` with at least one passed test is classified as `tautological_new_tests` (an advisory `gaps[]` entry capped at 10 sample nodeids, or a blocking Gate 1 `FAIL` with isolated `HEAD` `invaris repro --exec` support in `strict` mode). Exit codes `3`/`4`/`5`, unattributed failures, all-skipped runs, isolation breaches, or timeouts are never cached: `strict` mode returns fail-closed `INCONCLUSIVE`, and `advisory` mode records a `gaps[]` entry.
  - Caches deterministic verdicts in SQLite (`base_probe_cache` keyed by `(base_sha, changed_test_files_hash, target_nodeids_hash)`) so subsequent production-only edits reuse cached results without re-running `HEAD`, and attributes probe subprocess time to `tool_elapsed_ms`.

### Fixed

- **First-commit contract onboarding.** Gate 0 integrity checks actual `HEAD` (`git cat-file -e HEAD:.invaris/contract.toml`) rather than `base_ref`. When `.invaris/contract.toml` does not yet exist in `HEAD`, newly added `.invaris/contract.toml`, `.invaris/.gitignore`, and `tach.toml` pass Gate 0 without `--no-verify`. Edits or deletions of already-committed contracts remain blocked, even under older `--base-ref` values.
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
