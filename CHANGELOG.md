# Changelog

All notable changes to Invaris are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - 2026-11-27

### Added

- **Gate 1 new-test fail-on-base probe (`[gate1].new_test_base_probe`).**
  - Supports `"off"`, `"advisory"` (default), and `"strict"`, backward-compatible with existing `.invaris/contract.toml` files.
  - Runs at the end of Gate 1 only when Gate 1 passed on the candidate tree and both production and test files changed.
  - Selects targets via scoped nodeid diff (`candidate_nodeids - head_nodeids`) with a semantic AST-diff fallback for modified existing tests, skipping when no test logic changed.
  - Checks out `HEAD` in an isolated temporary worktree (guarded cleanup in `finally` with startup-level `sitecustomize.py` isolation against editable `.pth` and PEP 660 `sys.meta_path` installs). Overlays only changed/added/deleted test files, `conftest.py`, and dedicated test-directory helpers while keeping production code at `HEAD`, and runs fail-fast `pytest -x` with forwarded `[tools].test` flags via `INVARIS_NODEIDS_FILE`.
  - Classifies verified target/overlay failures on exit codes `1` and `2` (including `ImportError` for new production symbols) as discriminating `PASS`. Exit code `0` with at least one passed test is classified as `tautological_new_tests` (an advisory `gaps[]` entry capped at 10 sample nodeids, or a blocking Gate 1 `FAIL` with isolated `HEAD` `invaris repro --exec` support in `strict` mode). Exit codes `3`/`4`/`5`, unattributed failures, all-skipped runs, isolation breaches, or timeouts are never cached: `strict` mode returns fail-closed `INCONCLUSIVE`, and `advisory` mode records a `gaps[]` entry.
  - Caches deterministic verdicts in SQLite (`base_probe_cache` keyed by `(base_sha, changed_test_files_hash, target_nodeids_hash)`) so subsequent production-only edits reuse cached results without re-running `HEAD`, and attributes probe subprocess time to `tool_elapsed_ms`.
- **Gate 0 lazy `HEAD` static baseline attribution (`head_static_cache`).**
  - When `ruff check` or `mypy` reports diagnostics on changed files in brownfield repositories, Gate 0 lazily evaluates the same tool on an isolated `HEAD` worktree, caches per-file signature counts in SQLite (`head_static_cache` keyed by `(base_sha, check_name, tool_version, cmd_hash)`), and attributes matching pre-existing diagnostics to `pre_existing_failures` instead of blocking the patch.
- **Gate 2 fail-closed two-tier per-mutant cache (`mutant_cache`).**
  - Auto-migrates a `mutant_cache` SQLite table in `.invaris/evidence.db` keyed by `(prod_rel_path, prod_file_hash, mutant_fingerprint, mutator_version, pytest_flags_hash)` (included in `invaris stats` `cache_entries`), decoupling per-mutant caching from `max_mutants_per_run` file truncation.
  - Combines **Tier 1** file-closure caching (reusing killed mutants when the killing test file and its transitive dependencies are unchanged) with **Tier 2** killing-nodeid AST caching (reusing killed mutants across test-file edits when the killing test's exact AST fingerprint, module preamble, and non-test transitive dependencies are unchanged).
  - Enforces fail-closed invalidation: never caches `survived`, `timeout`, or `error` outcomes; invalidates immediately on edits to the mutated production file, transitive imports, `conftest.py` chains, pytest config, module preamble, or the killing test's AST; and falls back to Tier 1 only when `killing_nodeid` cannot be deterministically captured (`-rfE --tb=no`).
  - Exposes `mutants_cached` in `invaris verify --json` verdict telemetry and the MCP `verify_patch` output schema, backed by 120 passing tests (including 8 new Gate 2 cache, anti-cheat, transitive-invalidation, and legacy-DB auto-migration tests).
- **Milestone 5 evaluation.**
  - Curated 11 multi-file OSS tasks across `werkzeug`, `starlette`, and `attrs`, pre-registered protocol (`docs/v1/m5-protocol.md`), batch evaluation driver (`experiments/v1_m5/run_m5.py`), and transparent `REVISE` results report (`docs/v1/m5-results.md`).

### Changed

- **Direct SQLite `.coverage` context extraction (`205×` faster on large suites).** `src/invaris/adapters/pytest_cov.py` runs `coverage json` without `--show-contexts`, reads per-test contexts directly from `.coverage` via stdlib `sqlite3` (cutting export time from 55.4 s to 0.27 s on `attrs`'s 1,404-test suite), and fails closed as `INCONCLUSIVE` on export errors or timeouts.
- **Reduced Gate 0 per-run overhead.** Gate 0 adapters reuse the cached `tool_version` from `funnel.py`, and `is_contract_newly_added()` runs once per verification instead of repeating across checks.

### Fixed

- **Gate 1 cached-test coverage merging.** Persisted per-test coverage payloads in `check_cache` (`coverage_json`) and merged cached test coverage with freshly executed tests so multi-file edit loops preserve accurate diff branch coverage across cache hits.
- **Clean-tree brownfield attribution.** Fixed `funnel.py` static attribution when verifying clean trees or untouched files with pre-existing linter/typechecker diagnostics.
- **String `testpaths` support in `pyproject.toml`.** `_detect_test_globs()` in `src/invaris/contract.py` now handles string `testpaths = "tests"` in addition to list form.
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
