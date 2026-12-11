# Invaris

Invaris verifies Python, TypeScript, JavaScript, and Rust patches locally for coding agents. It runs three ordered gates and stops on the first failure. Raw tool logs stay on disk under `.invaris/runs/`, and the agent receives one compact JSON verdict: `PASS`, `FAIL`, or `INCONCLUSIVE`.

Invaris requires Python 3.11 or newer, Git, and zero third-party runtime dependencies. The repository includes 615 unit and integration tests, 8 live Ubuntu toolchain smoke tests for Node 22 and stable Rust, and 10 Linux `bwrap` sandbox tests.

## Quick start

Install the verification tools your project uses before running Invaris.

- For Python, install `ruff`, `pytest`, `coverage`, and either `pyright` or `mypy`. You may also install `tach`. Invaris checks `.venv/bin` and `venv/bin` inside your repository before falling back to `PATH`.
- For TypeScript and JavaScript, install `tsc` and either `vitest` or `jest` with a coverage provider. You may also install `biome` or `eslint`. Invaris checks `node_modules/.bin` before `PATH`.
- For Rust, install `cargo`, `clippy`, and `cargo-llvm-cov` with `llvm-tools-preview`.

1. Install or run Invaris from PyPI:

```bash
# Run without installing globally
uvx invaris --version

# Install globally
uv tool install invaris
# Or install with pip
pip install invaris
```

2. Create `.invaris/contract.toml` in your Git repository:

```bash
invaris init
```

3. Generate your hooks and agent instructions. This writes the Git pre-commit hook, `AGENTS.md`, an optional `CLAUDE.md` with `--targets claude-md`, a Claude Code `PreToolUse` guard in `.claude/settings.json` (`invaris guard --hook claude-pre-tool-use`), and `Stop` hooks for Claude Code, Cursor, and OpenCode:

```bash
invaris sync
```

In Claude Code, `invaris sync --targets claude` installs both `PreToolUse` and `Stop` hooks in `.claude/settings.json` without clobbering existing user hooks. The `PreToolUse` guard blocks edits to `protected_paths` and blocks raw verification or formatting bypasses (`pytest`, `ruff`, `mypy`, `pyright`, `flake8`, `coverage run` for Python; `tsc`, `vitest`, `jest`, `eslint`, `biome`, `npm`/`pnpm`/`yarn`/`bun test` for TypeScript and JavaScript; `cargo test`/`check`/`clippy`/`llvm-cov`/`nextest` for Rust), redirecting the agent to `invaris verify --phase iterate --json` or `--phase final --json`. You can disable or customize rules in `.invaris/contract.toml` under `[hooks.pre_tool_use]` (`enabled`, `extra_blocked_commands`, `allowed_commands`).

4. Run the two-phase verification loop. Run `--phase iterate` while editing code and tests to execute Gates 0 and 1. Run `--phase final` once your patch is ready to execute Gates 0, 1, and 2. If Gate 2 finds surviving mutants, which are small deliberate bugs in your diff that your tests did not catch, strengthen your tests for all of them in one batch and re-run `--phase final`:

```bash
# Fast edit loop: Gate 0 and Gate 1, same as --max-gate 1
invaris verify --phase iterate --json

# Final check with Gate 2 mutation testing, same as --max-gate 2
invaris verify --phase final --json

# Pre-commit check on staged Git index changes only
invaris verify --staged --max-gate 0

# Pull request check from the merge-base with origin/main
invaris verify --base origin/main --phase final --json

# Read-only Stop-hook check: exits 0 on a clean tree or matching final PASS
invaris status --require-final
```

In GitHub Actions, check out with `fetch-depth: 0` and call this repository's composite action in `action.yml`. A copy-paste workflow lives in `docs/v1/ci-github-actions.yml`. The action writes the verdict to the job summary, emits `::error` annotations for findings, and exposes `verdict`, `stopped-at-gate`, `base-sha`, `run-id`, `finding-count`, `exit-code`, and `verdict-json` outputs.

Passing `--phase iterate` runs and failing Gate 2 runs include a `next_step` hint telling the agent what to run next. An example `--phase final --json` verdict looks like this:

```json
{
  "run_id": "run_20261128_180000_a1b2",
  "verdict": "PASS",
  "stopped_at_gate": 2,
  "gates": {
    "gate0_static_integrity": "PASS (cached: 2, ran: 2, 0.14s)",
    "gate1_behavior_coverage": "PASS (ran: 4/42 tests, diff_branch_cov: 95%, 0.48s)",
    "gate2_diff_mutation": "PASS (killed: 6, survived: 0, timeout: 0, 1.82s)"
  },
  "findings": [],
  "gaps": [],
  "pre_existing_failures": []
}
```

### Follow-up commands

- `invaris repro <run_id> <finding_id>` prints the minimal reproducer command for one finding. Pass `--exec` to run that command.
- `invaris query <query_type> --run-id <run_id>` inspects stored evidence without opening raw logs. Supported query types are `list_runs`, `finding_detail`, `uncovered_lines`, `mutant_diff`, and `raw_log_slice`.
- `invaris status --require-final` checks whether the working tree is clean or has a matching Gate 2 `PASS`. It exits 0 if so and 2 otherwise.
- `invaris stats` prints cumulative cache hits, skipped tests, and time spent inside Invaris compared to underlying tools.
- `invaris gc` removes old runs and stale SQLite cache rows using `--dry-run`, `--max-runs`, `--max-age-days`, and `--max-db-mb`. It keeps the newest run, the newest `PASS` run, and the newest final `PASS` run.

## Multi-language support

`[project] languages` defaults to `["python"]`, so existing `v1.x` repositories keep their current behavior. Set `languages = ["python", "typescript", "rust"]` or `languages = ["auto"]` in `.invaris/contract.toml` to verify multiple languages in one verdict. Non-Python repositories do not need a Python `[tools]` table:

```toml
[project]
name = "polyglot-app"
languages = ["python", "typescript", "rust"] # or ["auto"]

[languages.typescript.tools]
typecheck = ["tsc", "--noEmit", "--pretty", "false"]
lint = ["biome", "check", "--colors=off"]
test = ["vitest"]

[languages.rust.tools]
check = ["cargo", "check", "--message-format=json"]
clippy = ["cargo", "clippy", "--all-targets", "--message-format=json", "--", "-D", "warnings"]
coverage = ["cargo", "llvm-cov", "--json"]
test = ["cargo", "test"]
```

| Language | Gate 0: static checks and anti-tamper | Gate 1: tests and diff coverage | Gate 2: diff mutation |
|---|---|---|---|
| Python | `ruff`, `pyright` or `mypy`, optional `tach`, and AST test-integrity and assertion-weakening checks | Impact-selected `pytest`, diff branch coverage, `HEAD` attribution, and new-test base probe | Risk-ranked sticky AST mutator, exact line-covering test targeting, and `mutant_cache` |
| TypeScript and JavaScript | `tsc`, auto-detected `biome` or `eslint`, inline suppression rules, and `.skip` and `.only` rules | `vitest` or `jest` JSON runner, Istanbul or V8 diff line coverage, and `git archive` base probe | Standard-library lexer and risk-ranked mutator in isolated mirrors with symlinked `node_modules` |
| Rust | `cargo check` and `cargo clippy --all-targets -D warnings` JSON diagnostics, plus `#[allow]` and `#[ignore]` rules | `cargo llvm-cov --json` or `nextest` LLVM JSON and LCOV diff coverage, plus integration-test base probe | Standard-library lexer and syntax-aware mutator with per-worker `CARGO_TARGET_DIR` isolation |

Invaris enforces `contract.integrity.protected_paths` in non-Python and polyglot repositories just as it does in Python repositories.

## How the gates work

Every `invaris verify` call diffs your working tree against `--base`, which defaults to `HEAD`. Any other ref, such as `--base origin/main`, pins to `git merge-base <ref> HEAD` so branch verification covers only your branch's changes. Unresolvable refs return `INCONCLUSIVE`.

Pass `--staged`, or `staged: true` in MCP, to verify only the staged Git index in an isolated temporary worktree without reading unstaged edits. Staged mode cannot be combined with a non-`HEAD` base. It supports unborn `HEAD` repositories and fails closed on unmerged conflicts.

When a check's source files, imported modules, and tool configs have not changed, Invaris reuses the cached result from `.invaris/evidence.db`. If a tool crashes, times out, or is missing, Invaris returns `INCONCLUSIVE` instead of `PASS` and does not cache that outcome.

### Gate 0: static checks and anti-tamper

Gate 0 stops broken or tampered patches before tests run.

- Invaris parses changed Python test files and `conftest.py` with the Python AST. It blocks deleted tests, fewer assertions, weakened assertions (`assertion_weakened_equality`, `assertion_weakened_exception`, and `assertion_count_decreased`), and new skip or xfail markers including `pytest.importorskip` and `add_marker`. You can configure weakening checks with `block_assertion_weakening` and `assertion_weakening_allowlist`.
- Invaris blocks new inline suppressions (`# noqa`, `# type: ignore`, `# tach-ignore`, and language-specific TypeScript and Rust rules) and edits to `protected_paths`. Initial creation of `.invaris/contract.toml` before its first commit is allowed.
- Invaris runs `ruff format --check` on changed `.py` and `.pyi` files unless Ruff configuration changed, then runs `ruff check`, `pyright` or `mypy`, and optional `tach check`.
- Invaris separates pre-existing lint and type errors in untouched files by checking the import graph and, only when needed, comparing against a clean base checkout.

### Gate 1: impacted tests and diff coverage

Gate 1 runs affected tests and checks coverage on changed lines.

- Invaris selects tests that cover or import your changed files from `.invaris/evidence.db` and falls back to the AST import graph. It passes test targets through `INVARIS_NODEIDS_FILE` to avoid OS command-length limits. When non-documentation runtime or data files such as JSON, YAML, or SQL change, Invaris runs the full test suite.
- Invaris enforces coverage on changed lines according to each file's risk tier and collapses duplicate failures that share one root cause. To separate `patch_introduced` failures from `pre_existing` failures, Gate 1 re-runs failing tests in an isolated base worktree.
- Invaris re-runs new or modified tests against untouched base (`gate1.new_test_base_probe`) to catch weak tests that pass without your production change. Supported modes are `"advisory"`, `"strict"`, and `"off"`.

### Gate 2: mutation testing on changed lines

Gate 2 checks whether your tests catch real bugs in changed `high`-risk code.

- Invaris injects small bugs on changed lines of `high`-risk files by flipping comparisons, boolean operators, arithmetic, and branch conditions. It prunes tautological complementary `elif` `if_cond_true` mutants.
- When candidate mutants exceed `max_mutants_per_run`, Invaris ranks them by AST risk and pins prior survivors (`sticky_pinned`) so uncaught mutants stay in budget until killed.
- Invaris narrows execution to exact line-covering tests from Gate 1's `.coverage` SQLite database and falls back to module and path affinity ranking when contexts are absent. Workers run in parallel over isolated temporary mirrors (`gate2.max_workers`) and reuse caught mutants from `mutant_cache`.
- Verdicts return up to 25 surviving mutants inline (`MAX_INLINE_SURVIVING_MUTANTS = 25`) with surrounding context for `True` and `False` flips. If the Gate 2 time budget expires before all blocking mutants finish, Invaris returns `INCONCLUSIVE`.

### Gate 3: opt-in blind spec check

Gate 3 catches shared misunderstandings where both code and unit tests implement the wrong requirement. It is off by default. Requesting `--phase spec` or `--max-gate 3` without `[gate3] enabled = true` returns `INCONCLUSIVE` with `gate3_disabled`.

- Invaris reads `.invaris/spec.toml`, which holds requirement text and black-box cases, from the `base_sha` git blob so working-tree edits cannot weaken the check. Set `spec_sha256` to pin an out-of-tree spec instead.
- Cases run black-box and are judged from a `BlindEnvelope` that contains only the requirement, a signature-only interface manifest, and capped traceback-scrubbed observations. A heuristic 24-character leak-guard tripwire raises an error if a changed production line appears in verifier input. This check is a practical leak tripwire, not a formal isolation proof.
- `provider = "declarative"` checks outputs against declared expectations without `eval`. `provider = "command"` pipes the envelope as JSON to your verifier over stdin and stdout under optional macOS `sandbox-exec` or Linux `bwrap` sandboxing, with Linux AppArmor and userns diagnostics and `require_sandbox = true`. Setting `probe_base = true` requires at least one case that fails on base and passes on the candidate.

## Configure `.invaris/contract.toml`

`invaris init` writes `.invaris/contract.toml` with defaults detected from your repository. Edit `[risk_tiers]` to mark paths that require Gate 2 mutation testing and stricter diff branch coverage:

```toml
[project]
name = "my-service"
ecosystem = "python"
python_version = "3.13"

[budgets]
gate0_timeout_s = 15
gate1_timeout_s = 60
gate2_timeout_s = 90
max_mutants_per_run = 25
cold_start_max_tests = 200

[gate1]
strict_diff_coverage = true
fail_on_pre_existing = false
high_min_branch_coverage = 90
medium_min_branch_coverage = 80
low_min_branch_coverage = 0
new_test_base_probe = "advisory"

[gate2]
mutate_medium = false
strict_medium_mutation = false
max_workers = 4

[integrity]
protected_paths = [".invaris/**", "tach.toml", "pyproject.toml"]
protected_test_globs = ["tests/**/*.py"]
forbid_new_skips = true
forbid_assertion_reduction = true
block_assertion_weakening = true
assertion_weakening_allowlist = []
forbid_inline_suppressions = ["# noqa", "# type: ignore", "# tach-ignore"]

[tools]
lint = ["ruff", "check", "--output-format=json"]
format = ["ruff", "format", "--check"]
typecheck = ["mypy", "--output=json", "--no-error-summary", "src"]
test = ["pytest", "-q"]

[risk_tiers]
high = ["src/my_service/auth/**", "src/my_service/billing/**"]
medium = ["src/**"]
low = ["scripts/**", "docs/**"]
```

## Connect an agent over MCP

`invaris mcp` starts a standard-library MCP server over stdio using JSON-RPC 2.0. It exposes three tools: `verify_patch`, `query_evidence`, and `get_roi_stats`. Add the block for your client below.

### Claude Code (`.mcp.json` or `~/.claude.json`)

```json
{
  "mcpServers": {
    "invaris": {
      "command": "invaris",
      "args": ["mcp"]
    }
  }
}
```

### Codex (`~/.codex/config.toml`)

```toml
[mcp_servers.invaris]
command = "invaris"
args = ["mcp"]
```

### Cursor (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "invaris": {
      "command": "invaris",
      "args": ["mcp"]
    }
  }
}
```

### OpenCode (`opencode.json`)

```json
{
  "mcp": {
    "invaris": {
      "type": "local",
      "command": ["invaris", "mcp"],
      "enabled": true
    }
  }
}
```

## Evaluation results

We ran paired benchmark studies comparing a coding agent using standard tools (`pytest`, `ruff`, `mypy`) against the same agent using Invaris. Every task ran on fresh `anthropic/claude-sonnet-5-5` sessions with identical tools and alternating run order.

### Single-file bug fixes (Milestone 4.1)

Across 9 bug-fix tasks, 18 runs total, in `pytest-dev/pluggy`, `pypa/packaging`, and `pallets/click`, Invaris passed all four pre-registered benchmark criteria and earned a `GO` verdict.

| Metric | Baseline | Invaris | Plain-English summary |
|---|---:|---:|---|
| Hidden tests passed | 9 of 9 tasks | 9 of 9 tasks | Tied, with 0 regressions in existing tests |
| Tool or runner crashes (`INCONCLUSIVE`) | 0 of 9 tasks | 0 of 9 tasks | 0 crashes across all 15 Invaris runs |
| False `FAIL` verdicts | Not applicable | 0 of 6 `FAIL`s | Every `FAIL` verdict caught a real bug or missing test |
| Total agent API cost | $0.7546 | $0.6215 | 17.64% cheaper (8.79% cheaper excluding Task 1 cold prompt cache) |
| Total agent tokens | 1,334,608 | 1,232,417 | 7.66% fewer tokens |
| Median task time | 33.70 s | 24.99 s | 25.85% faster per task |
| Invaris time overhead | Not applicable | 4.92% (9.8 s of 198.5 s) | Extra time added on top of `ruff`, `mypy`, and `pytest` |
| Tests skipped by selection or cache | 0 | 313,638 | Mostly parametrized cases skipped in `pypa/packaging` |

Gate 2 caught surviving boundary mutants on two `click` tasks, `m4_click_01` and `m4_click_02`. Those catches led the agent to add boundary tests that the baseline omitted. Read the full protocol in [`docs/v1/m4-protocol.md`](docs/v1/m4-protocol.md) and the full report in [`docs/v1/m4-1-results.md`](docs/v1/m4-1-results.md).

### Multi-file changes (Milestone 5 and M5.1 two-phase retest)

On a harder 11-task multi-file corpus in `werkzeug`, `starlette`, and `attrs`, the initial `v1.1.0` study did not beat the baseline on cost or speed and received a `REVISE` verdict. Running uncached Gate 2 mutation testing on every edit retry took 424.1 s across 27 Gate 2 runs, which was 69.2% of verification time. That raised API cost by 9.40% and median paired task time by 51.9% while passing 10 of 11 hidden suites. The one miss was a single-character capitalization mismatch in an error message on `m5_attrs_01`.

We then measured two fixes on the exact same 11 tasks: per-mutant caching in `v1.1.1` and two-phase `--phase iterate` and `--phase final` scheduling with batched survivor output in `v1.2.0`:

| Invaris multi-file metric (11 tasks) | `v1.1.0` (eager, uncached) | `v1.1.1` (eager + mutant cache) | `v1.2.0` (two-phase + batched) | Change (`v1.2.0` vs. `v1.1.0`) |
|---|---:|---:|---:|---|
| Hidden tests passed | 10 of 11 tasks | 11 of 11 tasks | 11 of 11 tasks | 0 missed tasks |
| Gate 2 mutation runs | 27 (16 retries) | 27 (16 retries) | 16 (5 retries) | 40.7% fewer runs, 68.8% fewer retries |
| Time spent in Gate 2 mutation testing | 424.1 s | 323.2 s | 177.2 s | 58.2% faster |
| Total time across all `invaris verify` runs | 612.7 s | 493.3 s | 341.2 s | 44.3% faster |
| Total agent session time (all 11 tasks) | 1,165.2 s | 1,066.0 s | 896.8 s | 23.0% faster |
| Runs that hit the turn or time limit | 1 of 11 tasks | 0 of 11 tasks | 0 of 11 tasks | Eliminated |
| Extra lookup calls (`invaris query` / `repro`) | 1 call (213 tokens) | 2 calls (250 tokens) | 0 calls (0 tokens) | Eliminated |

Below is the head-to-head comparison from the 11-task paired M5.1 retest comparing `v1.2.0` two-phase Invaris against standard tools:

| Metric | Baseline | Invaris (`v1.2.0`) | Plain-English summary |
|---|---:|---:|---|
| Hidden tests passed | 11 of 11 tasks | 11 of 11 tasks | Tied, with 0 regressions in existing tests |
| Weak tests passing without the fix | 0 of 11 tasks | 0 of 11 tasks | Every task's new tests failed on untouched `HEAD` |
| Tool or runner crashes (`INCONCLUSIVE`) | 0 of 11 tasks | 0 of 11 tasks | 0 crashes across all 40 Invaris runs |
| New ignore comments added (`# type: ignore`, `# noqa`) | 21 net-new (23 raw) | 0 net-new (1 raw, -1 net) | Gate 0 blocked 9 `# type: ignore` insertions; baseline raw total includes 1 preserved line and 1 untracked backup file |
| Total agent API cost | $1.5946 | $1.9090 | $0.31 more across 11 tasks (about $0.03 per task, +19.72%) |
| Median task time | 44.81 s | 68.43 s | 23.62 s slower per task (+55.48% median paired delta) |
| Invaris time overhead | Not applicable | 6.24% (21.3 s of 341.2 s) | Extra time added on top of `ruff`, `mypy`, and `pytest` |
| Log compression (raw tool logs to verdict) | Not applicable | 7.08x (133,986 to 18,913 est. tokens) | Raw logs stayed on disk; 0 extra `query` or `repro` lookups needed |
| Tests skipped by selection or cache | 0 | 14,867 | Unrelated tests skipped across 423 cache hits |

On frontier models that already solve 11 of 11 tasks cleanly, full Gate 2 mutation testing carries a verification premium of about $0.03 and 23.6 s median per multi-file task. Use `--phase iterate` during edits and reserve `--phase final` for high-risk modules or pre-merge checks.

Read the protocol in [`docs/v1/m5-protocol.md`](docs/v1/m5-protocol.md) and the full M5 and M5.1 results in [`docs/v1/m5-results.md`](docs/v1/m5-results.md).

### Budget-model ladder and advisor benchmarks (Milestone 6)

- **Track A (`v1.4.0`, 66 paired runs).** On `fern-0.1`, `z-ai/glm-5.3-flash`, and `deepseek/deepseek-v4.1-flash`, all 33 Invaris runs reached `--phase final`, with 0% Gate 2 starvation on both Flash models. All 10 hidden-suite misses occurred on two tasks: `m5_attrs_01` from exact error-string wording and `m5_starlette_02` from a shared misunderstanding of host and port validation.
- **Targeted `v1.5.0-rc` re-evaluations.** Complementary `elif` pruning moved `fern-0.1` on `m5_attrs_03` from Gate 2 `FAIL` to `PASS` with 25 of 25 mutants killed, 16.3% fewer turns, 24.9% lower cost, and 32.8% faster wall time. Sticky risk-ranked Gate 2 cut `glm-5.3-flash` turns by 15.4%, from 390 to 330, and cost by 7.2%, passing Gate 2 on 11 of 11 tasks with 173 mutants killed, 0 survived, and 0 assertion-weakening false positives. Opt-in Gate 3 under macOS `sandbox-exec` caught all four `m5_starlette_02` spec violations on the Gate 0-2 passing `glm-5.3-flash` patch and cleared the `deepseek-v4.1-flash` control 11 of 11 with 0 false positives. Read the full scorecard in [`docs/v1/m6-track-a-results.md`](docs/v1/m6-track-a-results.md).
- **Track B (`v1.5.0`, 44-run 2x2 matrix).** With `claude-haiku-5-5` as executor and `claude-opus-5-5` as advisor, `Haiku + Invaris` passed 9 of 11 tasks with 0 regressions and 200 killed, 0 survived mutants at $0.244. That is 11.8x cheaper than `Haiku + Opus advisor` at $2.881 and 6.5x cheaper than unguarded `Sonnet 5.5` at $1.595. Combining Invaris with the advisor cut advisor calls by 53.8%, from 13 to 6, total cost by 49.5%, from $2.881 to $1.456, and tracked suppressions from +3 to 0. Read the full scorecard and forensics in [`docs/v1/m6-track-b-results.md`](docs/v1/m6-track-b-results.md).

## Documentation

Read these repository documents for architecture details, release history, and benchmark scripts:

- [Architecture and schema specification (`docs/v1/SPEC.md`)](docs/v1/SPEC.md)
- [Release changelog (`CHANGELOG.md`)](CHANGELOG.md)
- [Milestone 4 protocol (`docs/v1/m4-protocol.md`)](docs/v1/m4-protocol.md), [initial results (`docs/v1/m4-results.md`)](docs/v1/m4-results.md), [M4.1 results (`docs/v1/m4-1-results.md`)](docs/v1/m4-1-results.md), and [driver (`experiments/v1_m4/run_m4.py`)](experiments/v1_m4/run_m4.py)
- [Milestone 5 protocol (`docs/v1/m5-protocol.md`)](docs/v1/m5-protocol.md), [results (`docs/v1/m5-results.md`)](docs/v1/m5-results.md), and [driver (`experiments/v1_m5/run_m5.py`)](experiments/v1_m5/run_m5.py)
- [Milestone 6 Track A and v1.5.0-rc results (`docs/v1/m6-track-a-results.md`)](docs/v1/m6-track-a-results.md), [Track B advisor results (`docs/v1/m6-track-b-results.md`)](docs/v1/m6-track-b-results.md), and [driver (`experiments/v1_m6/run_m6.py`)](experiments/v1_m6/run_m6.py)

## License

MIT. See [`LICENSE`](LICENSE).
