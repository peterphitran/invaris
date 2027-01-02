# Changelog

All notable changes to Invaris are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **`[integrity] allowed_skips` for skips a project accepts on purpose.**
  - `forbid_new_skips` treated every new skip as tamper, even a skip that runs a database suite only when a test database is configured. Projects can now list text that such skip lines contain, e.g. `allowed_skips = ["describe.skipIf(!hasTestDatabase)"]`.
  - A changed skip line that contains a listed snippet passes. Every other new skip, and every focused test (`.only`, `fit`), is still reported. Applies to the Python, TypeScript and Rust scans. Blank entries are rejected, because they would match every line.

- **`[tools] env_file` loads a project's settings file before running tools.**
  - Database tests that need a variable such as `TEST_DATABASE_URL` skipped quietly when the agent forgot to export it. With `env_file = ".env"`, Invaris reads `KEY=VALUE` lines from that file for every tool run. Variables already set in the environment win, and values never appear in verdicts or logs.
  - A missing file ends the run `INCONCLUSIVE` (`env_file_missing`) before any tool runs.

### Changed

- **`invaris init` tells mypy to skip submodules and links to in-repo folders.** mypy found a linked package by both paths and stopped with "Duplicate module named", so Gate 0 ended `INCONCLUSIVE` on every run. The generated mypy command now adds an `--exclude` for each such path, from the same Git index scan Gate 1 uses. mypy adds these to the project's own `exclude` setting and does not replace it.
- **Gate 1 skips submodules and links to folders in the repo when pytest collects.**
  - Gate 1 collected from the repo root. A repo whose submodule has its own `conftest.py` and is also reachable through a link, like `infogami -> vendor/infogami/infogami` in internetarchive/openlibrary, made pytest load that conftest twice and stop with "Plugin name already registered", so no test ran.
  - Tracked submodule paths and tracked links to in-repo folders are now passed as `--ignore` when Gate 1 and the base-commit checkout run pytest. Openlibrary's own test command ignores the same paths.

- **`invaris init` no longer passes `--output=json` to mypy.**
  - Older mypy versions have no `--output` flag and exit with "unrecognized arguments", so Gate 0 ended `INCONCLUSIVE` and Gate 1 never ran. In a SWE-bench Pro run this left the agent with no test feedback on a Python task.
  - The generated command now uses mypy's text output, which every version prints and Invaris already parses. Contracts written by an earlier `init` keep the flag: remove it by hand if your mypy rejects it.

- **Gate 1 finds the project's Python when Invaris is installed on its own.**
  - Without `[tools] python` or a `.venv`/`venv` in the repo, Gate 1 used the Python Invaris runs on. An isolated install (uv tool, pipx) has no pytest or coverage, so Gate 1 ended `INCONCLUSIVE` (`tool_missing`) even when the project's Python had pytest. In a SWE-bench Pro run this happened on every Python task.
  - When Invaris's own Python lacks pytest or coverage, the `python3` on PATH is used instead. An explicit `[tools] python` and a repo venv still come first, and setups where Invaris's Python has both tools are unchanged.

- **The guard lets an agent format the files it names.**
  - Gate 0 reports a badly formatted file as `File would be reformatted; run \`ruff format <file>\``, but the guard blocked every `ruff format`, even on that one file. In a SWE-bench Pro run the agent then spent about half its turns rewriting quotes and line breaks by hand.
  - The same went for lint problems such as unsorted imports, which `ruff check --fix` would fix: the guard blocked every `ruff check`.
  - `ruff format`, `ruff check --fix`, and biome's `format`, `check` and `lint` with `--write` are now allowed when every path they get is a named source file, e.g. `ruff format src/app.py`. `--add-noqa` and `--unsafe-fixes` stay blocked, since one inserts suppressions and the other may change behavior, and a plain `ruff check` is still a blocked verification run. Still blocked: a run with no paths, a directory such as `.` or `src/`, a glob or a `$` in a path, a run fed by `xargs`, any option not known to keep the run on the named files (such as biome's `--changed` and `--staged`), and package scripts such as `npm run format`. Naming a protected file is blocked like any other write to it. The block message now says that naming the changed files is allowed.

- **A failed TypeScript test can be read without rerunning it.**
  - In a Bun repo the only evidence was a summary such as `buildConversationContext > drops the oldest chat first ...: expect(received).toEqual(expected)`. `raw_log_slice` found only `verdict.json`, so the agent reran `bun test` itself.
  - Gate 1 now keeps the test runner's output as `typescript.gate1.log` in the run directory, and `invaris repro` names it, e.g. `invaris query raw_log_slice --run-id <run> --artifact typescript.gate1.log --pattern Received`. The typecheck and lint output is kept the same way (`typescript.typecheck.log`, `typescript.lint.log`). Like Python's gate logs, the files count toward `raw_output_tokens_est` and are removed with their run by `invaris gc`.
  - Each failed test records a command that reruns only that test, so `invaris repro <run> <finding> --exec` runs it, e.g. `CI=true bun test web/context.test.ts -t '^buildConversationContext counts tokens$'`. The `-t` pattern is the test's full name, regex-escaped and anchored, and the command is shell-quoted. It starts with `CI=true`, as Gate 1 runs tests, since without CI the runners write a missing snapshot and pass; `repro --exec` applies leading `NAME=value` words as the environment, as a shell does. Vitest gets `vitest run <file> -t ...` and Jest `jest --runTestsByPath <file> -t ...`; a runner installed in `node_modules` is named by its path. The command and the log name are kept in `typescript.gate1.findings.json`.
  - Bun tests inside nested `describe` blocks are named outer block first, as Bun prints them; they read inner block first before. Their sample tests now use the full name Bun's `-t` matches, as Vitest and Jest ones already did.
  - When Bun or Jest prints the values of a failed assertion, the finding carries them: `Expected: 4` and `Received: 3` become `expected` and `received`, and a diff with a `- Expected  - 1` legend becomes `diff`, each cut at 4,000 characters. `invaris query finding_detail` shows them, and the summary ends with a short form such as `; expected 4, received 3` or `; diff (- expected, + received): - "a",`. Other failures keep their summary, and Vitest already names both values in its first line. The finding's `root_cause_hash` leaves the values out, so a received value that changes between runs, such as a timestamp, keeps the same identity.
- **A gate with nothing to check now reads `SKIPPED (reason)`, not `PASS`.** TypeScript and Rust Gate 2 printed `PASS (1 check(s), 0.00s)` when no changed file was in a mutated tier, so a repo could look mutation-tested when nothing was mutated. This matches what Python's Gate 2 already printed. The run verdict is unchanged.
- **`invaris init` turns on `[gate2] mutate_medium = true`.** New contracts have no high tier, so Gate 2 never ran. Medium-tier code is now mutated, and surviving mutants are reported without blocking until the project picks a high tier. Existing contracts are unchanged.
- **`invaris init` lists a TypeScript project's entrypoint under `[risk_tiers] low`.** No test loads a file such as `src/index.ts` that only wires modules together, so changes to it kept ending Gate 1 `INCONCLUSIVE`. Init reads the `start` script in the root `package.json` and, when it runs one file that exists in the repo (`bun run src/index.ts`), adds that file. It skips `main`, `module` and `bin`, which often name library or CLI code that tests should cover. If it cannot tell, it adds nothing. Existing contracts are not edited.
  - A path matched by anything in `high` is high. Otherwise a file named exactly in `medium` or `low` now wins over a pattern. Before, `low = ["src/index.ts"]` did nothing next to `medium = ["src/**"]`, so following the "no coverage data" advice did not help. This applies to existing contracts too.
- **TypeScript and Rust Gate 1 lines show what ran**, e.g. `PASS (12 test(s) passed, diff coverage 100.0%; 2 check(s), 0.53s)`, and their tool time now counts toward `telemetry.tool_elapsed_ms`, which read 0 for those languages.
- **The "no coverage data" finding keeps the passing test count and says how to fix it:** add tests that load the file, or list a file tests cannot reach, such as an entrypoint, under `[risk_tiers] low`.
- **The Claude Stop hook blocks an `INCONCLUSIVE` tree once.** The message says re-running on unchanged files will not help, and later stops on the same files are allowed. A `FAIL`, a tree with no run, and a run that stopped before Gate 2 still block every time. The hook records the tree it blocked in the Git directory, so the record never shows up as a change.
- **Lines brought in by a merge in progress are no longer counted as the agent's.** While `MERGE_HEAD` exists, a line is changed only when it differs from both parents, so Gate 0 skip and suppression scans (Python, TypeScript and Rust), Gate 1 coverage and Gate 2 mutation all leave merged-in lines alone. A copy of a merged-in line that the agent adds still counts. The same holds for Python's deleted-test, assertion-count and assertion-weakening checks: a test or test file the merged branch deleted, or an assertion it weakened, is not reported, while one the agent removes from both parents still is. A parent explains a weakened assertion only if it has that test, so a test the merged branch deleted or added is still checked when the agent keeps and weakens it.
- **Biome formatter errors are findings, not parse errors.** Biome prints them as `path format ━━━` with no line number, so a run whose only problem was formatting ended `INCONCLUSIVE` and hid the file. The parser now reads that header and takes the line from the first changed row of Biome's diff. Checked against real Biome 2.6 output.
- The CLI help no longer describes Invaris as Python-only.
- **A file removed from the index but still on disk is read from disk.** After `git rm --cached`, or a merge that deleted a file the agent then re-created, the snapshot treated the file as deleted and never checked its contents.
- **The guard no longer reads an in-place edit's script as a file it writes.** `sed -i 's|.invaris/contract.toml|x|' src/cli.py` was blocked because the script mentions a protected path. For `sed -i`, `perl -i` and `ruby -i`, the guard now leaves out the script (the `-e`/`--expression`/`-f` value, or else the first operand) and checks only the files being edited.
- **Uninstalled TypeScript dependencies are one finding with the fix.** In a fresh worktree with no `node_modules`, a run reported `tsc` and `biome` as missing and then an unreadable LCOV report, three findings for one cause. When `package.json` declares dependencies, `node_modules` is missing and the typecheck or lint tool is not found, the run now ends `INCONCLUSIVE` before Gate 0 with one `toolchain_missing` environment finding that names the missing tools and the install command: from the lockfile (`bun install`, `pnpm install`, `yarn install`, `npm install`), else from the `packageManager` field, else `npm install`. A missing test runner gets the same finding at Gate 1, so a `--max-gate 0` run still runs Gate 0. A project whose tools all come from `PATH` runs as before. The toolchain probe now checks the commands the gates run, so it no longer asks for `tsc` in a project without `tsconfig.json`, and `--staged` runs now find tools installed only in the checkout's `node_modules`, which the probe missed before.
- **A linked Git worktree uses its main checkout's contract.** `git worktree add` checks out only committed files, so a project that keeps `.invaris/contract.toml` untracked had none in the worktree: `verify` ended `INCONCLUSIVE` (`contract_error`) and both Claude hooks let everything through. Agents then copied the file or ran `invaris init`, which dropped the project's own edits such as `allowed_skips`. A worktree without its own contract now reads the main checkout's, found from the worktree's `.git` file without running Git. A worktree's own contract still wins. Runs and evidence stay in the worktree's `.invaris/`, and the guard blocks edits to the borrowed contract in the main checkout as well. A worktree inside its main checkout, where Claude Code puts them (`.claude/worktrees/<name>`), is checked as its own repo, so a contract that protects `.claude/**` does not block the worktree's files. Verify keeps that evidence out of `git status`, so `git worktree remove` still works, and `invaris init` in such a worktree stops and names the contract in use unless `--force` is given.
- **The Claude Stop hook says once when a repo has no contract.** It allowed every stop in a Git repo without `.invaris/contract.toml`, so after a main checkout's `.invaris/` was deleted, agents worked through a batch of PRs with no checks and nobody noticed. The first stop of each session in such a repo now blocks with one line saying the hooks are running but nothing was verified, and what to do. Later stops in that session pass, so a session that moved to a repo without Invaris can still finish. A stop without a session id is not blocked. Outside Git the hook stays silent, and the `PreToolUse` guard still lets everything through when there is no contract.
- **The guard blocks `rm` and `mv` of a directory that holds a protected path.** `rm .invaris/contract.toml` was blocked, but `rm -rf .invaris`, `rm -rf .` and `git rm -r .invaris` were not, so a single command could delete the contract. A path that `rm`, `unlink`, `git rm` or a deleting `find` removes, or that `mv` or `git mv` moves away, is now also blocked when the fixed part of a protected path, up to its first wildcard, lies inside it; the reason names the operand and the protected path it covers. This includes the repo root and any directory above it (`rm -rf ..`, `rm -rf ~`), shell and git globs (`rm -rf .inv*`, `git rm -r '*'`), `$PWD`, `~+`, `$(pwd)` and git's `:/`. A pattern that starts with a wildcard, such as `**/*.test.ts`, is still matched file by file inside the repo. An `mv` destination and `git rm --cached` get only the file check, so `mv src/a.py .` is allowed. `find . -name '*.pyc' -delete` is blocked, since the guard does not read find's filters.

## [2.1.0] - 2026-12-11

### Added

- **Fast polyglot `PreToolUse` guard for Claude Code (`src/invaris/pre_tool_guard.py`).**
  - Coding agents sometimes bypass `invaris verify` and run raw test or lint commands directly, burning tokens on log dumps or reformatting untouched files. `invaris guard --hook claude-pre-tool-use` now runs on a pure-stdlib fast path in `src/invaris/cli.py` with a ~30 ms median cold start, zero subprocesses, and no `sqlite3`, `argparse`, `funnel`, or `mutator` imports.
  - Blocks raw verification commands for whichever languages are active in `[project] languages`. This covers Python (`pytest`, `ruff`, `mypy`, `pyright`, `flake8`, `coverage run`), TypeScript and JavaScript (`tsc`, `vitest`, `jest`, `eslint`, `biome check`/`lint`/`format`, and `npm`/`pnpm`/`yarn`/`bun test`), and Rust (`cargo test`, `cargo check`, `cargo clippy`, `cargo llvm-cov`, `cargo nextest`).
  - Checks compound shell commands using `&&`, `||`, `;`, `|`, or newlines, along with `$(...)` and backtick substitutions, `bash -c` and `sh -c` subshells, and leading environment variables. It also resolves path-prefixed binaries such as `.venv/bin/pytest` and runner wrappers like `python -m`, `uv run`, `poetry run`, `pdm run`, `pipenv run`, `npx`, `pnpx`, `bunx`, and `npm exec`. Normal commands, `invaris`, `--help` and `--version` flags, quoted strings, and repos without `.invaris/contract.toml` pass through untouched.
  - When blocking mutating formatters (`ruff format`, `biome format`), warns against formatting churn outside the diff and points the agent directly to `invaris verify --phase iterate --json` or `invaris verify --phase final --json`.
  - Adds optional `[hooks.pre_tool_use]` settings in `.invaris/contract.toml` (`enabled`, `extra_blocked_commands`, `allowed_commands`) with no environment-variable bypasses that an agent can set.
  - Keeps unified `Edit|Write|MultiEdit|Bash` wiring in `invaris sync --targets claude` alongside existing user hooks and the `Stop` hook, backed by 106 unit and subprocess tests in `tests/test_v2_1_pretooluse_hook.py`.

## [2.0.0] - 2026-12-11

### Added

- **Multi-language Gate 0, Gate 1, and Gate 2 pipeline.**
  - Earlier releases only verified Python repos. Version 2.0.0 separates the three-gate pipeline from Python-specific tools behind a shared language-adapter protocol (`src/invaris/languages/`), with Python moved onto the same adapter interface.
  - `[project] languages` defaults to `["python"]` so existing `v1.x` contracts work unchanged. Repos can list multiple languages (`["python", "typescript", "rust"]`), omit the Python `[tools]` table in non-Python repos, use `["auto"]` detection, override per-language tools under `[languages.<id>.tools]`, and read per-language check results in one verdict.
- **TypeScript and JavaScript verification adapter (`src/invaris/languages/typescript_adapter.py`).**
  - Gate 0 runs `tsc --noEmit` and auto-detected `biome check` or `eslint`. It blocks newly added ignore comments such as `@ts-ignore`, `@ts-expect-error`, `@ts-nocheck`, `eslint-disable`, `biome-ignore`, and coverage ignores. It also blocks skipped or focused tests (`.skip`, `.only`, `xit`, `xdescribe`, `xtest`, `fit`, `fdescribe`) and protects config files (`tsconfig*.json`, `biome.json*`, `eslint.config.*`, `.eslintrc*`, `vitest.config.*`, `jest.config.*`).
  - Gate 1 runs auto-detected `vitest` or `jest` and enforces Istanbul and V8 diff line coverage by risk tier. It also checks newly added tests against the untouched base commit in a clean checkout with `node_modules` symlinked.
  - Gate 2 mutates changed lines with a standard-library TypeScript and JavaScript lexer and risk-ranked mutator inside isolated temporary copies of the repo with `node_modules` symlinked.
- **Rust verification adapter (`src/invaris/languages/rust_adapter.py`).**
  - Gate 0 runs `cargo check` and `cargo clippy --all-targets -- -D warnings`. It blocks newly added `#[allow(...)]` and `#[ignore]` attributes on changed lines and protects `clippy.toml`, `rust-toolchain*`, and `.cargo/config*`.
  - Gate 1 runs `cargo llvm-cov` (or `cargo llvm-cov nextest` when `nextest` is configured), enforces LLVM JSON and LCOV diff line coverage by risk tier, and checks new integration tests against the untouched base commit.
  - Gate 2 mutates changed lines with a standard-library Rust lexer and mutator (skipping `#[cfg(test)]` and `#[test]` blocks) inside isolated temporary copies. Each worker uses its own `CARGO_TARGET_DIR` so parallel builds do not collide and compiler errors are handled cleanly.
- **Non-Python protected-path checks and live CI smoke jobs.**
  - Enforces `contract.integrity.protected_paths` (including `.invaris/contract.toml`) even when Python is not enabled in the repository.
  - Adds live toolchain smoke tests (`tests/test_v2_0_toolchain_smoke.py`, enabled via `INVARIS_RUN_TOOLCHAIN_SMOKE`) and dedicated Ubuntu CI jobs testing real TypeScript (`tsc`, `vitest`, `biome` on Node 22) and Rust (`clippy`, `cargo-llvm-cov`) projects.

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

- **Risk-ranked Gate 2 scheduling and sticky survivors (`08843e9`).**
  - When a large diff produces more candidate mutants than `max_mutants_per_run`, Gate 2 scores them by AST risk instead of taking files strictly in order. It prioritizes boundary conditions, boolean logic, control-flow guards, and return values. Any mutant that survived an earlier run stays pinned (`sticky_pinned`) so retries re-check it before testing new lines.
- **Gate 0 assertion-weakening checks (`72f2f9a`).**
  - Flags edits inside protected test files that replace strict equality with weaker checks, broaden expected exceptions, or lower the number of assertions (`assertion_weakened_equality`, `assertion_weakened_exception`, `assertion_count_decreased`).
  - Enabled by default via `[integrity] block_assertion_weakening = true`, with `assertion_weakening_allowlist = []` for intentional test relaxations.
- **Opt-in Gate 3 blind spec verification (`74216cd`, `193f6a5`).**
  - Off by default (`invaris verify --phase spec` or `--max-gate 3`). Gates 0 to 2 and the default verdict do not change unless `[gate3] enabled = true`. Asking for Gate 3 while it is disabled returns `INCONCLUSIVE` (`gate3_disabled`) rather than a silent `PASS`.
  - Reads `.invaris/spec.toml` from the pinned base commit (or checks a pinned `spec_sha256` digest for out-of-tree specs) so edits in the working tree cannot weaken the requirement.
  - Runs each spec case black-box in an isolated subprocess and passes the judge only the requirement, public function signatures, cases, and capped scrubbed outputs. A 24-character leak check returns `INCONCLUSIVE` if changed implementation lines would appear in verifier input. This check is a practical leak tripwire, not a formal isolation proof.
  - Ships two stdlib-only providers. The `declarative` provider runs deterministic checks without `eval`. The `command` provider runs an external verifier over JSON stdin and stdout inside an empty temp directory with a `PATH`-only environment. It supports optional macOS `sandbox-exec` or Linux `bwrap` sandboxing, plus `require_sandbox` to fail closed if the sandbox is unavailable.
  - With `probe_base = true`, re-runs the cases on the base commit and reports `spec_unverified` if no case separates the base code from the patch. Adds `spec_violation` (`FAIL`), `spec_unverified` (`INCONCLUSIVE`), and an Ubuntu `gate3-bwrap` CI job.
- **Milestone 6 Track A and `v1.5.0-rc` benchmark report (`docs/v1/m6-track-a-results.md`).**
  - Records the 66-run `v1.4.0` three-model paired evaluation (`fern-0.1`, `z-ai/glm-5.3-flash`, `deepseek/deepseek-v4.1-flash`) alongside targeted `v1.5.0-rc` re-runs checking equivalent-mutant pruning, sticky risk-ranked Gate 2, exact Gate 2 counts, and Gate 3.

### Changed

- **M6 and M5 benchmark runner telemetry (`90af081`).**
  - Auto-enables Track A model routing without requiring `--ladder`, validates mirror `HEAD` before evaluation, and records exact integer Gate 2 `killed`/`survived`/`timeout` counts directly from `.invaris/runs/<run_id>/gate2.mutants.json`.

### Fixed

- **Sound AST pruning of tautological complementary `elif` `if_cond_true` mutants in Gate 2 (`7ab82c1`).**
  - `src/invaris/ast_mutator.py` suppresses `if_cond_true` mutations on `elif` guards that are logical complements of the preceding `if` condition (such as `if x is None: ... elif x is not None: ...`), eliminating unkillable equivalent-mutant retry loops without weakening non-tautological branch mutations.

## [1.4.0] - 2026-12-05

### Added

- **Arbitrary `--base <ref>` with merge-base pinning.**
  - `invaris verify --base <ref>` (alias `--base-ref`), `verify_patch(base_ref=...)`, and MCP `verify_patch` now pin any non-`HEAD` ref to `git merge-base <ref> HEAD`. A multi-commit PR branch is verified from its fork point instead of picking up unrelated commits that landed on the base branch afterward.
  - When no merge-base exists (unrelated histories, shallow clones, or unborn `HEAD`), Invaris uses the ref's own commit. Invalid refs, refs starting with `-`, and combining `--staged` with a non-`HEAD` base all fail closed as `INCONCLUSIVE`.
  - Every gate, baseline check, and cache key uses the pinned base commit. Contract onboarding still checks actual `HEAD`, so edits to an already-committed `.invaris/contract.toml` stay blocked under any `--base`.
- **Reusable GitHub Action (`action.yml`).**
  - Installs Python and Invaris, runs `invaris verify --base <ref> --phase <phase> --json`, writes the verdict to the job summary, adds inline `::error` annotations for findings, and exposes structured outputs (`verdict`, `stopped-at-gate`, `run-id`, `base-sha`, `finding-count`, `exit-code`, `verdict-json`). An example workflow lives at `docs/v1/ci-github-actions.yml`.
- **Local evidence cleanup (`invaris gc`).**
  - Removes old runs, orphaned run directories, and stale cache entries by count, age, or database size (`--max-runs`, `--max-age-days`, `--max-db-mb`), then compacts SQLite. Supports `--dry-run` and always keeps the newest run, the newest `PASS` run, and the newest Gate 2 `PASS` run.
- **Read-only stop-hook check (`invaris status --require-final`).**
  - Exits 0 when the working tree is clean or already has a matching Gate 2 `PASS` for the current changes, and exits 2 otherwise.
- **Stop-hook wiring in `invaris sync`.**
  - Adds Stop-hook wiring for Claude Code (`.claude/settings.json`), Cursor (`.cursor/hooks.json` and `.cursor/hooks/invaris-stop.sh`), and OpenCode (`.opencode/plugins/invaris-stop.js`).
- **Trusted PyPI publishing, self-dogfooding contract, and Milestone 6 runner.**
  - Adds `.github/workflows/publish.yml` to build a zero-dependency wheel, run an MCP smoke test, and publish via PyPI OIDC trusted publishing with no stored credentials.
  - Checks in Invaris's own `.invaris/contract.toml` (protecting `.invaris/contract.toml`, `tach.toml`, `pyproject.toml`, and `.github/workflows/**`) and adds `experiments/v1_m6/run_m6.py`.

### Changed

- Evidence schema v5 adds `runs.max_gate` so a Gate 2 run that was skipped (no high-risk hunks) is still provably a final-phase run. Existing v4 rows are backfilled from `stopped_at_gate`.

### Fixed

- **uv workspace monorepos.** Member `src` directories (and flat member directories) from `[tool.uv.workspace]` are now on the `PYTHONPATH` used by Gate 1, Gate 2, and `--staged` runs, so tests of packages that are not installed into the venv are collected instead of failing as `ModuleNotFoundError`. Poetry `packages[].from`, PDM `package-dir`, and setuptools `packages.find.where` roots are honored the same way.
- **`invaris init` on monorepos.** `protected_test_globs` now covers each workspace member's `tests/` directory, `risk_tiers.medium` and the scaffolded `tach.toml` `source_roots` list every member source root, and `testpaths` is read from `pytest.ini`, `tox.ini`, and `setup.cfg` as well as `pyproject.toml`.
- **`invaris init` on Poetry projects.** The project name and Python version now come from `[tool.poetry]` when `[project]` is absent.
- **`invaris init` on namespace-package layouts.** Flat repos whose package directories have no `__init__.py` now get `mypy --explicit-package-bases`, which avoids a `Source file found twice` crash that made Gate 0 `INCONCLUSIVE`.

## [1.3.0] - 2026-12-01

### Added

- **Staged pre-commit verification (`--staged`).**
  - Added `--staged` across `invaris verify`, `verify_patch(staged=True)`, MCP `verify_patch`, and `.git/hooks/pre-commit` (`invaris verify --staged --max-gate 0`).
  - Copies only the staged Git index into a temporary read-only worktree (`src/invaris/staged_worktree.py`), so unstaged working-tree edits never leak into pre-commit checks. Handles repos with no commits yet and fails closed on unresolved merge conflicts.
- **Self-enforced 7-layer module architecture (`tach.toml`).**
  - Defines Layers 0 through 6 with circular dependencies forbidden, checked in CI (`tach check --exact`) and in `tests/test_v1_3_boundaries.py`. Extracts small zero-dependency leaf modules (`paths.py`, `primitives.py`, `artifacts.py`).
- **Evidence cache schema v4.**
  - Upgrades `.invaris/evidence.db` with dedicated `tool_version_cache` and `head_nodeids_cache` tables and migrates older databases automatically without losing data.
- **Expanded automated test suite.**
  - Reaches 183 passing tests with new suites covering foundations, module boundaries, and staged worktrees (`tests/test_v1_3_foundations.py`, `tests/test_v1_3_boundaries.py`, `tests/test_v1_3_staged.py`).

### Changed

- **Staged module refactor behind backward-compatible facades.**
  - Decomposed the five largest modules (`adapters/pytest_cov.py`, `evidence_db.py`, `mutator.py`, `base_probe.py`, and `funnel.py`) into focused internal modules and subpackages (`evidence/`, `gate0.py`, `gate1/`, `gate2/`, and `verdict_assembly.py`) behind backward-compatible facades with zero CLI, MCP, or `.invaris/contract.toml` breaking changes.
- **Removed dead Gate 1 JSON contexts fallback.**
  - Deleted the unused `_extract_impact_mapping` JSON contexts fallback in Gate 1 coverage extraction now that per-test contexts are read directly from `.coverage` SQLite.
- **Pruned redundant `return False` to `return None` mutations in Gate 2.**
  - `src/invaris/ast_mutator.py` skips emitting truthiness-equivalent `return False` to `return None` mutations when `bool_false_to_true` (`return False` to `return True`) already covers the same return value, while preserving `return_none` for `return True`, `return 0`, `return ""`, and non-literal returns.

## [1.2.0] - 2026-11-30

### Added

- **Two-phase verification (`--phase iterate|final`) across CLI and MCP.**
  - Lets agents run fast Gate 0 and Gate 1 feedback while editing (`--phase iterate`), then run full Gate 0 through Gate 2 mutation testing once code and tests are ready (`--phase final`). Existing `--max-gate` usage stays compatible, and conflicting `phase` and `max_gate` flags return a clear error.
  - Adds a `next_step` field to CLI and MCP verdicts. Passing `--phase iterate` runs remind the agent to run `--phase final` before finishing, and failing Gate 2 runs tell the agent to address all surviving mutants in one batched edit.
- **`CLAUDE.md` sync target (`claude-md`).**
  - Auto-detected when `CLAUDE.md` exists at the repository root or selected directly via `--targets claude-md`. Updates synced instructions in `AGENTS.md`, `CLAUDE.md`, and `.cursor/rules/invaris.mdc` to the three-step `iterate`, `final`, and batched-fix workflow.
- **Milestone 5.1 paired two-phase evaluation (`docs/v1/m5-results.md`, Section 10).**
  - Ran an 11-task `v1.1.1` ablation (`1ce9610`) and a full 11-task paired retest (`83b278c`, 22 runs on `anthropic/claude-sonnet-5-5` across `werkzeug`, `starlette`, and `attrs`).
  - Across `v1.1.0` (uncached), `v1.1.1` (cached), and `v1.2.0` (two-phase plus batched survivors), Gate 2 runs dropped from 27 to 16 (-40.7%), with retries falling from 16 to 5. Gate 2 time fell from 424.1 s to 177.2 s (-58.2%), and total `invaris verify` time dropped from 612.7 s to 341.2 s (-44.3%). Total agent session time dropped from 1,165.2 s to 896.8 s (-23.0%).
  - In the paired retest, Invaris tied the baseline at 11 of 11 hidden acceptance passes with zero regressions and zero weak tests passing without the fix. Across 40 runs, it hit zero `INCONCLUSIVE` crashes and compressed test logs by 7.08x, from 133,986 down to 18,913 estimated tokens.
  - Gate 0 blocked 9 attempted `# type: ignore` insertions, shipping 0 net-new ignore comments compared to 21 net-new ignores in baseline patches. On frontier models already solving all 11 tasks, full Gate 2 mutation testing added `$0.31` total (about `$0.03` per task) and `+23.6 s` median task time. Expanded the test suite to 158 passing tests.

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

- **Gate 1 fail-on-base probe for new tests (`[gate1].new_test_base_probe`).**
  - Checks whether newly added or edited tests actually fail on the untouched base commit before your fix. Supports `"off"`, `"advisory"` (default), and `"strict"`.
  - Runs after Gate 1 passes when both production and test files changed. It checks out `HEAD` in an isolated temporary worktree, overlays only the changed test files and helpers, and runs `pytest -x`.
  - Tests that pass even without the production fix are flagged as `tautological_new_tests` (an advisory gap by default, or a blocking failure in `strict` mode with `invaris repro --exec` support). Unexpected runner failures, collection errors, or timeouts fail closed and are never cached.
  - Caches probe outcomes in SQLite (`base_probe_cache`) so follow-up edits to production code do not re-run `HEAD`.
- **Gate 0 lazy `HEAD` static baseline attribution (`head_static_cache`).**
  - When `ruff check` or `mypy` flags problems in a changed file on an older repo, Gate 0 runs the same tool once on an isolated `HEAD` checkout and caches per-file diagnostic counts. Matching pre-existing warnings move to `pre_existing_failures` instead of blocking the patch.
- **Gate 2 two-tier per-mutant cache (`mutant_cache`).**
  - Stores killed-mutant results in `.invaris/evidence.db` independently of `max_mutants_per_run`, and reports `mutants_cached` in CLI and MCP telemetry.
  - Reuses a killed mutant when either the killing test file and its imports did not change (Tier 1) or the killing test's own AST and non-test imports did not change (Tier 2).
  - Never caches surviving, timed-out, or errored mutants, and invalidates immediately whenever the mutated code, transitive imports, `conftest.py`, or pytest config change. Backed by 120 passing tests.
- **Milestone 5 evaluation.**
  - Curated 11 multi-file OSS tasks across `werkzeug`, `starlette`, and `attrs`, with a pre-registered protocol (`docs/v1/m5-protocol.md`), batch runner (`experiments/v1_m5/run_m5.py`), and `REVISE` results report (`docs/v1/m5-results.md`).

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
  - Gate 0 checks test integrity by flagging deleted tests, reduced assertions, new skip or xfail markers, inline suppressions, and edits to `protected_paths`. It runs diff-scoped `ruff format --check`, `ruff check`, `pyright` or `mypy`, and optional `tach check`, filtering out pre-existing issues in untouched files.
  - Gate 1 selects only the tests affected by your diff using stored coverage maps, falling back to the AST import graph when needed. It enforces diff branch coverage by risk tier, deduplicates cascading failures, and compares failures against `HEAD` to separate new regressions from pre-existing breakage.
  - Gate 2 applies bounded AST mutations to changed high-risk code inside isolated temporary copies (`gate2.max_workers = 4` by default) to prove the tests catch real logic bugs.
- **Zero-dependency packaging and automatic tool lookup.**
  - Runs on the Python 3.11+ standard library with `dependencies = []`.
  - Automatically finds `ruff`, `pyright`, `mypy`, `tach`, and `pytest` inside `<repo>/.venv/bin` and `<repo>/venv/bin` before checking `PATH`.
- **SQLite evidence store, edit-loop caching, and ROI telemetry.**
  - Caches passing checks by content hash in `.invaris/evidence.db` without ever caching `INCONCLUSIVE` runs.
  - Adds `invaris query`, `invaris repro [--exec]`, and `invaris stats` for inspecting past runs and token savings.
- **Agent and Git integrations.**
  - `invaris init` creates `.invaris/contract.toml`, `.invaris/.gitignore`, and optional `tach.toml`.
  - `invaris sync` wires `.git/hooks/pre-commit`, `AGENTS.md`, `.claude/settings.json` (`invaris guard`), and `.cursor/rules/invaris.mdc`.
  - `invaris mcp` runs a stdlib JSON-RPC 2.0 stdio MCP server exposing `verify_patch`, `query_evidence`, and `get_roi_stats`.
- **Evaluation.**
  - Milestone 4.1 paired evaluation protocol and `GO` results report (`docs/v1/m4-protocol.md`, `docs/v1/m4-results.md`, `docs/v1/m4-1-results.md`).
