# Changelog

All notable changes to Invaris are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.1.0] - 2026-12-11

### Added

- **Fast polyglot `PreToolUse` raw-verify guard (`src/invaris/pre_tool_guard.py`).**
  - Dispatches `invaris guard --hook claude-pre-tool-use` on a pure-stdlib fast path in `src/invaris/cli.py` (~30 ms median cold start, zero subprocesses, and zero `sqlite3`, `argparse`, `funnel`, or `mutator` imports on the hot path).
  - Blocks raw verification bypasses scoped to the repository's active `[project] languages`: Python (`pytest`, `ruff`, `mypy`, `pyright`, `flake8`, `coverage run`), TypeScript and JavaScript (`tsc`, `vitest`, `jest`, `eslint`, `biome check`/`lint`/`format`, and `npm`/`pnpm`/`yarn`/`bun test`), and Rust (`cargo test`, `cargo check`, `cargo clippy`, `cargo llvm-cov`, `cargo nextest`).
  - Parses shell chains (`&&`, `||`, `;`, `|`, newlines), command substitutions (`$(...)`, backticks), subshell wrappers (`bash -c`, `sh -c`), leading environment assignments, path-prefixed binaries (`.venv/bin/pytest`, `./node_modules/.bin/vitest`), and runner wrappers (`python -m`, `uv run`, `poetry run`, `pdm run`, `pipenv run`, `npx`, `pnpx`, `bunx`, `npm exec`), while allowing `invaris`, `--help` and `--version` queries, quoted strings, non-verify commands, and repositories without `.invaris/contract.toml`.
  - Warns against un-scoped formatting churn outside the diff when blocking raw mutating formatters (`ruff format`, `biome format`) and redirects agents directly to `invaris verify --phase iterate --json` or `invaris verify --phase final --json`.
  - Adds optional `[hooks.pre_tool_use]` contract configuration (`enabled`, `extra_blocked_commands`, `allowed_commands`) in `src/invaris/contract.py` with zero agent-accessible environment-variable bypasses.
  - Preserves unified `Edit|Write|MultiEdit|Bash` hook wiring in `invaris sync --targets claude` alongside existing user hooks and the `Stop` hook, backed by 106 unit and subprocess tests in `tests/test_v2_1_pretooluse_hook.py`.

## [2.0.0] - 2026-12-11

### Added

- **Language-neutral Gate 0/1/2 adapter protocol and polyglot funnel dispatch.**
  - Added `LanguageAdapter`, `StaticCheckRunner`, `LanguageRunner`, `MutationBackend`, and `MirrorPreparer` protocols (`src/invaris/languages/`), a static adapter registry (`src/invaris/languages/registry.py`), shared generic Gate 0/1/2 drivers (`src/invaris/languages/gate0_generic.py`, `src/invaris/gate1/generic.py`, `src/invaris/gate2/generic.py`), and a Python reference adapter (`src/invaris/languages/python_adapter.py`).
  - `[project] languages` defaults to `["python"]` for full `v1.x` backward compatibility, and supports explicit polyglot lists (`["python", "typescript", "rust"]`), non-Python repos (without requiring a Python `[tools]` table), `["auto"]` repo detection, optional `[languages.<id>.tools]` overrides, and namespaced per-language check IDs in one unified verdict.
- **TypeScript and JavaScript verification adapter (`src/invaris/languages/typescript_adapter.py`, `ts_*.py`).**
  - Gate 0 runs `tsc --noEmit --pretty false`, auto-detected `biome check --colors=off` or `eslint --format json`, changed-line tamper rules (`@ts-ignore`, `@ts-expect-error`, `@ts-nocheck`, `eslint-disable`, `biome-ignore`, `istanbul`/`c8`/`v8` ignore, `.skip`, `.only`, `xit`, `xdescribe`, `xtest`, `fit`, `fdescribe`), and protected config globs (`tsconfig*.json`, `biome.json*`, `eslint.config.*`, `.eslintrc*`, `vitest.config.*`, `jest.config.*`).
  - Gate 1 runs auto-detected `vitest` or `jest` JSON tests, enforces Istanbul (`coverage-final.json`) and V8 (`coverage-*.json`) diff line coverage by risk tier, and runs a `git archive` new-test base probe with `node_modules` symlinking.
  - Gate 2 runs a standard-library TypeScript and JavaScript lexer and risk-ranked mutator (`ts_lexer.py`, `ts_mutator.py`) in isolated temporary mirrors with `MirrorPreparer` `node_modules` symlinking and mirror copy exclusion (`_MIRROR_IGNORE_NAMES`).
- **Rust verification adapter (`src/invaris/languages/rust_adapter.py`, `rust_*.py`).**
  - Gate 0 runs `cargo check --message-format=json`, `cargo clippy --all-targets --message-format=json -- -D warnings`, changed-line tamper rules (`#[allow(...)]`, `#[cfg_attr(..., allow(...))]`, `#[ignore]`), and protected config globs (`clippy.toml`, `rust-toolchain*`, `.cargo/config*`).
  - Gate 1 runs `cargo llvm-cov --json`, or `cargo llvm-cov nextest --json` when `nextest` is configured, enforces LLVM JSON and LCOV diff line coverage by risk tier, and runs a `git archive` integration-test base probe (`cargo test --no-fail-fast --test <stem>`).
  - Gate 2 runs a standard-library Rust lexer and syntax-aware mutator (`rust_lexer.py`, `rust_mutator.py`, excluding `#[cfg(test)]` and `#[test]` blocks and attributes) in isolated temporary mirrors with per-worker `CARGO_TARGET_DIR` isolation and unviable compiler-error handling.
- **Core protected-path enforcement for non-Python repos and live Ubuntu toolchain CI smoke jobs.**
  - Enforces `contract.integrity.protected_paths` (including `.invaris/contract.toml`) even when Python is not active in a repository (`check_core_protected_paths`).
  - Added non-skipping live smoke tests (`tests/test_v2_0_toolchain_smoke.py`, gated via `INVARIS_RUN_TOOLCHAIN_SMOKE`) and dedicated Ubuntu CI jobs (`wave3-ts-smoke` on Node 22 with `tsc`/`vitest`/`@vitest/coverage-v8`/`biome` and `wave3-rust-smoke` on stable Rust with `clippy`/`llvm-tools-preview`/`cargo-llvm-cov`).

## [1.5.1] - 2026-12-06

### Fixed

- **Exact per-line covering-test resolution and affinity-ranked `sample_tests` in Gate 2.**
  - Decodes `arc` and `line_bits` tables from Gate 1's `.coverage` SQLite database via stdlib `sqlite3` (`extract_covering_tests_from_sqlite`, `normalize_coverage_context`) and reads persisted `covered_lines_json` from `.invaris/evidence.db` (`test_impact_map`), ignoring empty, cached-sentinel, `|setup`, and `|teardown` contexts and stripping `|run` suffixes.
  - Replaces Gate 2's alphabetically-first reverse-import-graph `sample_tests` pointer with up to 3 concise covering-test node IDs per surviving mutant, deduplicating parametrized variants of the same test function first so variants do not crowd out other covering tests, and falling back deterministically to module/stem/path affinity ranking when per-line coverage contexts are absent.
  - Narrows Gate 2 mutant execution and mirror baseline to exact line-covering tests when available while falling back safely to the full impacted test set whenever a line has zero recorded contexts, preferring fresh Gate 1 line mappings over stale shifted `test_impact_map` rows across `--phase iterate` to `--phase final` edits. On the Starlette `formparsers.py` smoke benchmark (`45e51dcf99`), this reduced `affected_tests` from `956` to `12`, pointed `sample_tests` directly to `tests/test_formparsers.py::...`, and cut Gate 2 runtime from `8.17s` to `0.80s` (`10.2x` faster) with `0 ms` incremental Gate 1 overhead.
- **Monorepo sub-file selector matching when pytest shifts `rootdir`.**
  - `src/invaris/_plugins/invaris_gate1_plugin.py` now rebases `item.nodeid` against `INVARIS_REPO_ROOT` (`_repo_rel_nodeid`) during `pytest_collection_modifyitems` so sub-file `INVARIS_NODEIDS_FILE` filters still match when pytest resolves `rootdir` to a workspace member's `pyproject.toml`.

## [1.5.0] - 2026-12-06

### Added

- **Risk-ranked Gate 2 mutant scheduling and sticky survivor pinning (`08843e9`).**
  - When a changed diff exceeds `max_mutants_per_run`, Gate 2 scores candidate mutants by AST risk (boundary conditions, boolean logic, control-flow guards, return semantics) instead of sampling strictly in file order, and pins surviving mutants from prior runs (`sticky_pinned`) so retries re-verify previously uncaught mutants before sampling new sites.
- **Gate 0 AST assertion-weakening detection (`72f2f9a`).**
  - Detects test edits that weaken existing assertions (`assertion_weakened_equality`, `assertion_weakened_exception`, and `assertion_count_decreased`) inside protected test files.
  - Configurable via `[integrity] block_assertion_weakening = true` (default) and `assertion_weakening_allowlist = []` for intentional test relaxations.
- **Opt-in Gate 3: implementation-blind spec verification (`74216cd`, `193f6a5`).**
  - Off by default (`invaris verify --phase spec` or `--max-gate 3`, MCP `phase: "spec"` or `max_gate: 3`). Gates 0 to 2 and the default verdict are unchanged unless `[gate3] enabled = true`; requesting Gate 3 while disabled returns `INCONCLUSIVE` with a `gate3_disabled` finding, never a silent `PASS`.
  - The spec (`.invaris/spec.toml`, requirement text plus declarative cases) is read from the `base_sha` git blob, so editing it in the working tree cannot weaken the check. `spec_sha256` pins a digest instead for specs kept out of tree; a mismatch is `INCONCLUSIVE`.
  - Cases run black-box in isolated subprocesses and are judged from a `BlindEnvelope` containing only the requirement, a signature-only interface manifest, the cases, and capped, traceback-scrubbed observations. A heuristic 24-character leak-guard tripwire raises `BlindnessViolationError` (`INCONCLUSIVE`) if any changed production line of 24 or more characters would appear in verifier input; this check is a practical leak tripwire, not a formal isolation proof.
  - Two stdlib-only providers: `declarative` (deterministic expectations, no `eval`) and `command` (external verifier over JSON on stdin and stdout, empty temp working directory, `PATH`-only environment, optional macOS `sandbox-exec` or Linux `bwrap` OS sandboxing with Ubuntu AppArmor/userns preflight diagnostics, and `require_sandbox` to fail closed without a working sandbox).
  - `probe_base = true` re-runs the cases on `git archive` of `base_sha` and reports `spec_unverified` when no case separates base from candidate.
  - New finding kinds: `spec_violation` (`FAIL`) and `spec_unverified` (`INCONCLUSIVE`), plus a dedicated Ubuntu `gate3-bwrap` CI job.
- **Milestone 6 Track A and `v1.5.0-rc` benchmark report (`docs/v1/m6-track-a-results.md`).**
  - Documents the 66-run `v1.4.0` 3-model paired Track A scorecard (`fern-0.1`, `z-ai/glm-5.3-flash`, `deepseek/deepseek-v4.1-flash`) and the surgical `v1.5.0-rc` re-evaluations validating the equivalent-mutant fix, sticky risk-ranked Gate 2, artifact-backed Gate 2 counts, and Gate 3 blind spec verification.

### Changed

- **M6 and M5 benchmark runner telemetry (`90af081`).**
  - Auto-enables Track A model routing without requiring `--ladder`, validates mirror `HEAD` before evaluation, and records exact integer Gate 2 `killed`/`survived`/`timeout` counts directly from `.invaris/runs/<run_id>/gate2.mutants.json`.

### Fixed

- **Sound AST pruning of tautological complementary `elif` `if_cond_true` mutants in Gate 2 (`7ab82c1`).**
  - `src/invaris/ast_mutator.py` suppresses `if_cond_true` mutations on `elif` guards that are logical complements of the preceding `if` condition (such as `if x is None: ... elif x is not None: ...`), eliminating unkillable equivalent-mutant retry loops without weakening non-tautological branch mutations.

## [1.4.0] - 2026-12-05

### Added

- **Arbitrary `--base <ref>` with merge-base pinning.**
  - `invaris verify --base <ref>` (alias of `--base-ref`), `verify_patch(base_ref=...)`, and the MCP `verify_patch` `base_ref` input now pin any non-`HEAD` ref to `git merge-base <ref> HEAD`. A multi-commit PR branch is verified from its fork point (committed branch changes plus uncommitted edits) and is not polluted by commits that landed on the base branch afterward.
  - When no merge-base exists (unrelated histories, truncated shallow history, or unborn `HEAD`), the ref's own commit is used. An unresolvable ref, or one starting with `-`, fails closed as `INCONCLUSIVE` with a `snapshot_error` finding.
  - `--staged` combined with a non-`HEAD` base fails closed with `INCONCLUSIVE`, because staged verification compares the index against `HEAD`.
  - `snapshot.base_sha`, `base_content` blobs, the working-tree diff, Gate 0 static baseline subtraction, the Gate 1 base probe and failure attribution, and all cache keys use the pinned base commit. Base-probe messages now say "base" instead of "HEAD".
  - Gate 0 contract onboarding still checks actual `HEAD`, so edits to an already-committed `.invaris/contract.toml` stay blocked under any `--base`.
- **Reusable GitHub Action.** `action.yml` installs Python and Invaris, runs `invaris verify --base <ref> --phase <phase> --json` (with `max-gate`, `python-version`, `working-directory`, `install-command`, and `allow-protected-edits` inputs), writes the verdict to the job summary, emits `::error` annotations for findings, and exposes `verdict`, `stopped-at-gate`, `run-id`, `base-sha`, `finding-count`, `exit-code`, and `verdict-json` outputs. An example workflow lives at `docs/v1/ci-github-actions.yml`.
- **`invaris gc [--dry-run] [--max-runs N] [--max-age-days D] [--max-db-mb M] [--json]`.**
  - Evicts old runs (rows, findings, follow-up events, and `.invaris/runs/<run_id>/` directories), orphaned run directories, and stale cache rows, then runs `wal_checkpoint(TRUNCATE)`, `VACUUM`, and `PRAGMA optimize`. `--dry-run` opens the database read-only and reports exact counts.
  - Always keeps the newest run, the newest `PASS` run, and the newest `PASS` run that ran through Gate 2.
- **`invaris status [--require-final] [--base REF] [--json]`.** A strictly read-only Stop-hook gate: exits 0 for a clean tree or when an exact-match `PASS` run through Gate 2 exists for the current `candidate_hash`, and exits 2 (fail-closed) otherwise.
- **Stop-hook wiring in `invaris sync`.** The `claude` target merges a `Stop` hook, the `cursor` target adds `.cursor/hooks.json` plus `.cursor/hooks/invaris-stop.sh`, and the new `opencode` target writes `.opencode/plugins/invaris-stop.js`.
- **OIDC PyPI publishing, self-dogfooding contract, and Milestone 6 runner plumbing.**
  - Added two-job `.github/workflows/publish.yml` (`build` with zero-dep wheel + MCP smoke test and `publish` using PyPI/TestPyPI OIDC trusted publishing with zero stored credentials).
  - Checked in Invaris's own `.invaris/contract.toml` (protecting `.invaris/contract.toml`, `tach.toml`, `pyproject.toml`, and `.github/workflows/**`) and added `experiments/v1_m6/run_m6.py` for Milestone 6 budget-ladder and advisor evaluations.

### Changed

- Evidence schema v5 adds `runs.max_gate` so a Gate 2 run that was skipped (no high-risk hunks) is still provably a final-phase run. Existing v4 rows are backfilled from `stopped_at_gate`.

### Fixed

- **uv workspace monorepos.** Member `src` directories (and flat member directories) from `[tool.uv.workspace]` are now on the `PYTHONPATH` used by Gate 1, Gate 2, and `--staged` runs, so tests of packages that are not installed into the venv are collected instead of failing as `ModuleNotFoundError`. Poetry `packages[].from`, PDM `package-dir`, and setuptools `packages.find.where` roots are honored the same way.
- **`invaris init` on monorepos.** `protected_test_globs` now covers each workspace member's `tests/` directory, `risk_tiers.medium` and the scaffolded `tach.toml` `source_roots` list every member source root, and `testpaths` is read from `pytest.ini`, `tox.ini`, and `setup.cfg` as well as `pyproject.toml`.
- **`invaris init` on Poetry projects.** The project name and Python version now come from `[tool.poetry]` when `[project]` is absent.
- **`invaris init` on namespace-package layouts.** Flat repos whose package directories have no `__init__.py` now get `mypy --explicit-package-bases`, which avoids a `Source file found twice` crash that made Gate 0 `INCONCLUSIVE`.

## [1.3.0] - 2026-12-01

### Added

- **`--staged` pre-commit verification mode across CLI, Python API, MCP, and Git hooks.**
  - Added `--staged` to `invaris verify`, `staged=True` to `verify_patch(...)`, and a `staged` boolean input to MCP `verify_patch`.
  - Updated `invaris sync` so `.git/hooks/pre-commit` invokes `invaris verify --staged --max-gate 0`, verifying only staged Git index changes without letting unstaged working-tree edits leak into the check.
  - Materializes the Git index in a read-only temporary worktree via `MaterializedIndexWorktree` (`src/invaris/staged_worktree.py`), preserving the user's working tree untouched, supporting unborn `HEAD` repositories, and failing closed when the index contains unmerged conflict entries.
- **Self-enforced 7-layer module architecture via `tach.toml`.**
  - Added `tach.toml` defining Layers 0 through 6 with `forbid_circular_dependencies = true`, wired `tach check --exact` into `.github/workflows/ci.yml` and `tests/test_v1_3_boundaries.py`, and extracted zero-internal-dependency leaf modules (`src/invaris/paths.py`, `src/invaris/primitives.py`, `src/invaris/artifacts.py`).
- **Typed evidence cache schema v4.**
  - Upgraded `.invaris/evidence.db` to `PRAGMA user_version = 4` with dedicated `tool_version_cache` and `head_nodeids_cache` tables and non-destructive migration of legacy rows from `check_cache`.
- **Expanded automated test suite to 183 passing tests.**
  - Added `tests/test_v1_3_foundations.py`, `tests/test_v1_3_boundaries.py`, and `tests/test_v1_3_staged.py`.

### Changed

- **Staged module refactor behind backward-compatible facades.**
  - Decomposed the five largest modules (`adapters/pytest_cov.py`, `evidence_db.py`, `mutator.py`, `base_probe.py`, and `funnel.py`) into focused internal modules and subpackages (`evidence/`, `gate0.py`, `gate1/`, `gate2/`, and `verdict_assembly.py`) behind backward-compatible facades with zero CLI, MCP, or `.invaris/contract.toml` breaking changes.
- **Removed dead Gate 1 JSON contexts fallback.**
  - Deleted the unused `_extract_impact_mapping` JSON contexts fallback in Gate 1 coverage extraction now that per-test contexts are read directly from `.coverage` SQLite.
- **Pruned redundant `return False` to `return None` mutations in Gate 2.**
  - `src/invaris/ast_mutator.py` skips emitting truthiness-equivalent `return False` to `return None` mutations when `bool_false_to_true` (`return False` to `return True`) already covers the same return value, while preserving `return_none` for `return True`, `return 0`, `return ""`, and non-literal returns.

## [1.2.0] - 2026-11-30

### Added

- **Two-phase Gate 1/2 scheduling (`--phase iterate|final`) across CLI and MCP.**
  - Added `--phase iterate` (runs Gates 0 and 1, equivalent to `--max-gate 1`) and `--phase final` (runs Gates 0, 1, and 2, equivalent to `--max-gate 2`) to `invaris verify` (`src/invaris/cli.py`) and MCP `verify_patch` (`src/invaris/mcp_server.py`), backed by `resolve_max_gate()` in `src/invaris/funnel.py`. Existing `--max-gate` usage and default `max_gate = 2` remain backward-compatible; conflicting `phase` and `max_gate` arguments return a clear error.
  - Added a `next_step` hint to compact JSON verdicts, the MCP `verify_patch` output schema, and CLI text output. Passing `--phase iterate` runs remind the agent to run `--phase final` when code and tests are ready, and failing Gate 2 runs instruct the agent to update tests for all uncaught (surviving) mutants in one batch before re-running `--phase final`.
- **`claude-md` (`CLAUDE.md`) sync target in `invaris sync`.**
  - Added `claude-md` to `src/invaris/harness_sync.py` (`ALL_TARGETS`), auto-detected when `CLAUDE.md` exists in the repository root and selectable explicitly via `--targets claude-md`. Updated synced instructions in `AGENTS.md`, `CLAUDE.md`, and `.cursor/rules/invaris.mdc` to the 3-step two-phase workflow (`iterate`, `final`, and batched mutant fixing).
- **Milestone 5.1 ablation and paired two-phase evaluation (`docs/v1/m5-results.md`, Section 10).**
  - Completed an 11-task `v1.1.1` Treatment-only ablation (`1ce9610`) and a full 11-task paired M5.1 retest (`83b278c`, 22 runs on `anthropic/claude-sonnet-5-5` across `werkzeug`, `starlette`, and `attrs`).
  - Across `v1.1.0` (uncached), `v1.1.1` (with `mutant_cache`), and `v1.2.0` (two-phase + batched output), Gate 2 mutation runs dropped from 27 to 27 to 16 (`-40.7%`, retries down `68.8%` from 16 to 5), time in Gate 2 dropped from 424.1 s to 323.2 s to 177.2 s (`-58.2%`), total `invaris verify` time dropped from 612.7 s to 493.3 s to 341.2 s (`-44.3%`), and total agent session time dropped from 1,165.2 s to 1,066.0 s to 896.8 s (`-23.0%`).
  - In the paired M5.1 retest, Invaris tied the baseline at 11 of 11 hidden acceptance passes (0 existing-suite regressions, 0 weak tests passing without the fix, 0 runs hitting the turn or time limit, 0 of 40 `INCONCLUSIVE` crashes, 0 extra `query`/`repro` lookups, and 7.08x log compression from 133,986 to 18,913 est. tokens).
  - Gate 0 blocked 9 attempted `# type: ignore` insertions so Invaris shipped 0 net-new ignore comments (1 preserved line, -1 net overall) compared to 21 true net-new ignore comments across tracked baseline patches (23 raw including 1 preserved line and 1 untracked backup file). On frontier models already solving 11 of 11 tasks cleanly, full Gate 2 mutation testing carried a `+$0.31` total (about `$0.03` per task) and `+23.6 s` median task-time verification premium.
  - Expanded the automated test suite to 158 passing tests (including 23 new tests in `tests/test_v1_two_phase_survivors.py`).

### Changed

- **Batched Gate 2 surviving-mutant output (`MAX_INLINE_SURVIVING_MUTANTS = 25`).**
  - Raised the inline Gate 2 surviving-mutant limit in `src/invaris/funnel.py` from 5 to 25 (matching the default `max_mutants_per_run = 25` budget) and trimmed `sample_tests` in `src/invaris/mutator.py` to 1 test per mutant so agents see every uncaught mutant in one verdict without extra `invaris query` lookups.
- **Line-context boolean mutation snippets and distinct same-line `mutant_id`s.**
  - Added `_line_context_snippets()` in `src/invaris/ast_mutator.py` so `True`/`False` mutations (`bool_true_to_false`, `bool_false_to_true`) show up to 120 characters of surrounding before/after line context instead of bare `True`/`False`, and produce distinct `mutant_id` hashes when multiple identical boolean literals appear on the same line.
- **GitHub Actions CI workflow updates.**
  - Updated `.github/workflows/ci.yml` to `actions/checkout@v6` and `astral-sh/setup-uv@v7` with `cache-dependency-glob: "pyproject.toml"`.

## [1.1.1] - 2026-11-28

### Fixed

- **Gate 1 `HEAD` collection-error attribution and base-probe fail-closed guards.**
  - `src/invaris/head_baseline.py` no longer demotes candidate `call`/`setup`/`teardown` test failures to `pre_existing` when `HEAD` fails during `collect` (for example, when gitignored generated files or unbuilt extensions are absent from the detached worktree). Collection-phase demotion now requires a matching `(phase="collect", exc_type)` signature; mismatches remain blocking (`unknown`, uncached) and surface a `head_baseline_error` gap.
  - `src/invaris/_plugins/invaris_gate1_plugin.py` parses exception types and messages from pytest `CollectErrorRepr` text rather than falling back to generic `Error`.
  - `src/invaris/base_probe.py` rejects `HEAD` collection failures (`rc=2`) in `_resolve_head_nodeids` and classifies `HEAD` collection/import errors for modules that are neither changed nor overlaid as uncached `inconclusive` rather than falsely claiming `discriminating` `PASS`.
- **Non-Python-only patch detection and cache invalidation in Gate 1.**
  - `src/invaris/adapters/pytest_cov.py` tracks changed non-Python runtime/data/config files (exempting pure documentation/metadata files such as `*.md`, `*.rst`, `LICENSE`, and `.invaris/**`), bypasses the empty-`.py` selection shortcut when they change, and folds a repo-wide non-Python runtime digest into Gate 1 per-test-file closure hashes so data/config edits invalidate cached `PASS` entries and run the test suite.
- **Gate 0 `forbid_new_skips` AST hardening (`invaris-integrity/4`).**
  - `src/invaris/integrity.py` detects module-level `pytest.skip(...)`, `pytest.importorskip(...)` (module and function scope), annotated and augmented `pytestmark` assignments (`AnnAssign`/`AugAssign`), aliased imports and local rebinds (`import pytest as pt`, `from pytest import mark as m`, `from pytest import skip as s`), `add_marker(...)` skip/xfail calls in tests and `conftest.py` (including root `conftest.py`), and `collect_ignore` / `collect_ignore_glob` tampering in `conftest.py`.
- **Gate 0 import-graph attribution for deleted modules, `.pyi` stubs, and non-`src/` layouts.**
  - `src/invaris/import_graph.py` and `src/invaris/funnel.py` include deleted `HEAD` `.py`/`.pyi` modules when computing reverse importers, map `.pyi` stubs alongside `.py` modules without clobbering, infer package roots for `lib/`, `python/`, `packages/*/`, and `pyproject.toml`-configured paths, and fall back to the `HEAD` static baseline when a changed module resides in an unrecognized non-package subdirectory.
- **Gate 2 budget exhaustion and advisory medium-tier error isolation.**
  - `src/invaris/mutator.py` separates budget-truncated/unscheduled mutants (`unevaluated`) from genuine per-mutant `timeout` results, refuses to dispatch mutants when remaining time is below `per_mutant_timeout`, and fails closed (`INCONCLUSIVE` with `mutation_budget_exhausted`) when blocking mutants remain unevaluated or 0 mutants are evaluated.
  - Advisory medium-tier mutation errors (`mutate_medium = true`, `strict_medium_mutation = false`, no blocking high-risk files) record explicit `gaps[]` entries with `decisive=False` instead of turning the overall verdict `INCONCLUSIVE`.
- **Gate 1 `-x` / `--maxfail` partial-run cache protection.**
  - `src/invaris/pytest_targets.py` strips early-exit flags (`-x`, `--exitfirst`, `--maxfail`, `--sw`, `--stepwise`) from Gate 1 extra pytest args, and `src/invaris/adapters/pytest_cov.py` only writes `PASS` cache entries for test files whose requested nodeids all reported completion with at least one passed test.
- **Path normalization, mirror symlink containment, and subprocess process-group cleanup.**
  - Replaced character-set `.lstrip("./")` with literal `strip_dot_slash` across `contract.py`, `mutator.py`, and `harness_sync.py` so root files like `coverage.py`, `mypy_cache/x.py`, and `invaris/contract.toml` are not misclassified as dot-prefixed artifacts or protected paths.
  - Hardened `src/invaris/mutator.py` mirror creation to never recreate symlinks or follow symlinks escaping the repo root, failing closed with `unsafe_symlink` on external symlinked blocking targets.
  - Updated `src/invaris/adapters/base.py` to launch POSIX subprocesses in their own session (`start_new_session=True`) and `SIGKILL` the full process group on timeout so grandchild workers cannot linger.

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

- **Direct SQLite `.coverage` context extraction (`205x` faster on large suites).** `src/invaris/adapters/pytest_cov.py` runs `coverage json` without `--show-contexts`, reads per-test contexts directly from `.coverage` via stdlib `sqlite3` (cutting export time from 55.4 s to 0.27 s on `attrs`'s 1,404-test suite), and fails closed as `INCONCLUSIVE` on export errors or timeouts.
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
