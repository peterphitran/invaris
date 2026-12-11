# Invaris

Invaris verifies Python, TypeScript/JavaScript, and Rust patches locally for coding agents. It replaces repeated linter, typechecker, and full-suite test runs with three ordered gates that stop on the first failure. Each run stores raw tool logs under `.invaris/runs/` and returns one compact JSON verdict: `PASS`, `FAIL`, or `INCONCLUSIVE`.

Invaris requires Python 3.11 or newer, Git, and zero third-party runtime dependencies, backed by 615 unit/integration tests, 8 live Ubuntu toolchain smoke tests (Node 22 + stable Rust), and 10 Linux `bwrap` sandbox tests.

## Quick start

Before you run Invaris, install the verification tools your project uses (`ruff`, `pytest`, `coverage`, and either `pyright` or `mypy`, plus optional `tach`). Invaris checks `.venv/bin` and `venv/bin` inside your repository for those binaries before falling back to `PATH`.

1. Install or run Invaris with `uv` or `pip`.

```bash
# Run directly once published on PyPI:
uvx invaris --version
# Or install globally:
uv tool install git+https://github.com/peterphitran/invaris.git
# or with pip:
pip install git+https://github.com/peterphitran/invaris.git
# or from a local checkout:
uv pip install .
```

2. Create `.invaris/contract.toml` inside your Git repository.

```bash
invaris init
```

3. Generate the Git pre-commit hook (runs `invaris verify --staged --max-gate 0` against staged index changes only), agent instructions (`AGENTS.md`, `CLAUDE.md` when present or requested via `--targets claude-md`), and `Stop` hooks (`invaris status --require-final` for Claude Code, Cursor, and OpenCode).

```bash
invaris sync
```

4. Verify your working tree with the two-phase workflow. Run the fast iterate loop (Gates 0 and 1) while editing code and tests, then run the final check across all three gates once your patch is ready. If Gate 2 finds surviving mutants (small deliberate bugs in your changed code that your tests failed to catch), update your tests to catch all of them in one batch before re-running `--phase final`:

```bash
# Fast edit loop (Gate 0 + Gate 1, equivalent to --max-gate 1)
invaris verify --phase iterate --json

# Final check including Gate 2 mutation testing (equivalent to --max-gate 2, the default)
invaris verify --phase final --json

# Pre-commit check against staged Git index changes only (ignores unstaged edits)
invaris verify --staged --max-gate 0

# Pull request check from the branch fork point (merge-base with origin/main)
invaris verify --base origin/main --phase final --json

# Read-only Stop-hook gate: exits 0 only if the tree is clean or has a matching final PASS
invaris status --require-final
```

In GitHub Actions, check out with `fetch-depth: 0` and use the composite action in this repository (`action.yml`); `docs/v1/ci-github-actions.yml` is a ready-to-copy workflow. The action writes the verdict to the job summary, emits `::error` annotations for findings, and exposes `verdict`, `stopped-at-gate`, `base-sha`, `run-id`, `finding-count`, `exit-code`, and `verdict-json` outputs.

Gate 3 is an opt-in, implementation-blind spec check for the case where code and its tests share the same misunderstanding of the requirement. Commit a `.invaris/spec.toml` (requirement text plus cases) to the base ref, set `[gate3] enabled = true` in the contract, and run `invaris verify --phase spec --json` (or `--max-gate 3`). The spec is read from the `base_sha` git blob, so editing it in the working tree cannot weaken the check; set `spec_sha256` to pin an out-of-tree spec instead. Cases run black-box and are judged from a signature-only `BlindEnvelope` that omits production source and diffs, paired with a heuristic 24-character leak-guard tripwire (a practical safety tripwire, not a formal isolation proof). `provider = "declarative"` compares outputs to declared expectations; `provider = "command"` pipes the envelope as JSON to your own verifier under optional macOS `sandbox-exec` or Linux `bwrap` OS sandboxing (with AppArmor/userns diagnostics on Linux, and `require_sandbox = true` to fail closed when no working sandbox is available). `probe_base = true` additionally requires a case that fails on the base commit and passes on the candidate. Without `enabled = true`, requesting Gate 3 returns `INCONCLUSIVE` (`gate3_disabled`), and Gates 0 to 2 behave exactly as before.

Passing `--phase iterate` runs and failing Gate 2 runs include a `next_step` hint in the verdict (and in MCP `verify_patch` responses) telling the agent what to do next. `invaris verify --phase final --json` returns a structured verdict like this example:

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

### Inspect findings and telemetry

Use these follow-up commands when you need detail beyond the compact verdict:

- To view a finding's minimal reproducer command, run `invaris repro <run_id> <finding_id>`. Add `--exec` to execute that command directly.
- To inspect stored evidence without opening raw logs, run `invaris query <query_type> --run-id <run_id>` with one of `list_runs`, `finding_detail`, `uncovered_lines`, `mutant_diff`, or `raw_log_slice`.
- To check without running tools whether the current working tree already has a matching final-phase `PASS`, run `invaris status --require-final` (exits 0 on a clean tree or matching Gate 2 `PASS`, exits 2 otherwise).
- To view cumulative cache hits, skipped tests, and time spent inside Invaris versus underlying tools, run `invaris stats`.
- To bound `.invaris/` disk usage, run `invaris gc` (supports `--dry-run`, `--max-runs`, `--max-age-days`, and `--max-db-mb`; always retains the newest run, newest `PASS`, and newest final `PASS`).

### Multi-language support (`v2.0.0`)

By default `[project] languages` is `["python"]` so existing `v1.x` repositories stay unchanged. Set `languages = ["python", "typescript", "rust"]` (or `["auto"]`, or a single non-Python language without a Python `[tools]` table) under `[project]` in `.invaris/contract.toml`, with optional `[languages.<id>.tools]` overrides:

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

- **TypeScript / JavaScript**: Gate 0 (`tsc`, auto-detected `biome` or `eslint`, `@ts-ignore`/`@ts-expect-error`/`eslint-disable`/`biome-ignore`/coverage-ignore and `.skip`/`.only` tamper rules, protected config globs), Gate 1 (`vitest` or `jest` with Istanbul/V8 diff line coverage and new-test base probe), and Gate 2 (stdlib TS/JS lexer + risk-ranked mutation testing in isolated mirrors with symlinked `node_modules`).
- **Rust**: Gate 0 (`cargo check` and `cargo clippy --all-targets -D warnings` JSON diagnostics, `#[allow]`/`#[ignore]` tamper rules, protected Cargo/Clippy/toolchain configs), Gate 1 (`cargo llvm-cov --json` or `cargo llvm-cov nextest --json` diff line coverage plus integration-test base probe), and Gate 2 (stdlib Rust lexer + syntax-aware mutation testing with worker-isolated `CARGO_TARGET_DIR`).
- **Core protection**: `contract.integrity.protected_paths` stays enforced in non-Python repositories as well as Python and polyglot repositories.

## How the three gates work

Every `invaris verify` call diffs your working tree against `--base` (alias `--base-ref`), which defaults to `HEAD`. Any other ref, such as `--base origin/main`, is pinned to `git merge-base <ref> HEAD`, so a feature branch is verified from its fork point (committed branch changes plus uncommitted edits) without pulling in commits that landed on the base branch afterward; an unresolvable ref returns `INCONCLUSIVE`, and `--staged` cannot be combined with a non-`HEAD` base. Pass `--staged` (or `staged: true` in MCP `verify_patch`) to verify only the staged Git index in an isolated temporary worktree without reading unstaged edits or modifying your checkout; `invaris sync` wires `.git/hooks/pre-commit` to run `invaris verify --staged --max-gate 0`, supports unborn `HEAD` repositories, and fails closed if the index has unmerged conflicts. When a check's inputs (source files, imported modules, and tool config) have not changed, Invaris reuses the cached result from `.invaris/evidence.db`. If a tool crashes, times out, or is missing, Invaris returns `INCONCLUSIVE` instead of `PASS` and does not cache that outcome.

### Gate 0: static checks and anti-tamper

Gate 0 stops broken or tampered patches before `pytest` runs.

- Parses changed test files and `conftest.py` files with the Python AST. It blocks deleted tests, fewer assertions, weakened assertions (`assertion_weakened_equality`, `assertion_weakened_exception`, and `assertion_count_decreased`, configurable via `block_assertion_weakening` and `assertion_weakening_allowlist`), and new skip or xfail markers (including `pytest.importorskip`, `add_marker`, and aliased imports). It also blocks new inline suppressions (`# noqa`, `# type: ignore`, `# tach-ignore`) and edits to `protected_paths`, while allowing initial creation of `.invaris/contract.toml` before its first commit.
- Runs `ruff format --check` only on changed `.py` and `.pyi` files unless Ruff configuration changed.
- Runs `ruff check`, `pyright` or `mypy`, and optional `tach check`.
- Separates pre-existing lint and type errors in untouched files by default. To check whether an error is new or already existed at `HEAD`, Gate 0 checks the repository import graph and, only when needed, compares errors against a clean `HEAD` checkout.

### Gate 1: impacted tests and diff coverage

Gate 1 runs only the tests affected by your patch and checks branch coverage on changed lines.

- Selects tests that cover or import your changed files. It reads the coverage map in `.invaris/evidence.db`, falls back to the AST import graph, and passes test targets through `INVARIS_NODEIDS_FILE` to avoid OS command-length (`ARG_MAX`) limits.
- Runs the full test suite and invalidates cached passes when non-documentation runtime or data files (such as JSON, YAML, or SQL) change.
- Enforces branch coverage on changed lines according to each file's risk tier, and groups duplicate failures that share one root cause. To separate failures your patch introduced (`patch_introduced`) from failures already broken on `HEAD` (`pre_existing`), Gate 1 re-runs failing tests in an isolated `HEAD` worktree.
- Runs new or modified tests against untouched `HEAD` (`gate1.new_test_base_probe`) to catch weak tests that pass even without your code change. Supported modes are `"advisory"`, `"strict"`, and `"off"`.

### Gate 2: mutation testing on changed lines

Gate 2 checks whether your tests actually catch bugs in changed `high`-risk code.

- Injects small deliberate bugs (mutants), such as flipping comparisons, boolean operators, arithmetic, and branch conditions, on changed lines in `high`-risk files and checks whether your tests fail on each one, while pruning tautological complementary `elif` `if_cond_true` mutants.
- Ranks candidate mutants by AST risk when a diff exceeds `max_mutants_per_run` and pins prior survivors across retries (`sticky_pinned`) so previously uncaught mutants stay in budget until killed.
- Runs mutants in parallel across isolated temporary copies of the repository (`gate2.max_workers`) so your working tree never changes.
- Reuses cached caught mutants across test-only retries through `mutant_cache`, and invalidates cached entries whenever the mutated file, its imported dependencies, or the test that caught it changes.
- Reports up to 25 uncaught (surviving) mutants inline (`MAX_INLINE_SURVIVING_MUTANTS = 25`), including surrounding line context for `True`/`False` flips, so agents can strengthen tests for all of them in one edit without extra `invaris query` lookups.
- Returns `INCONCLUSIVE` instead of `PASS` if the Gate 2 time budget expires before all blocking mutants finish.

## Configure `.invaris/contract.toml`

`invaris init` writes `.invaris/contract.toml` with defaults detected from your repository. Edit `[risk_tiers]` to mark paths that require Gate 2 mutation testing and stricter diff branch coverage.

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

`invaris mcp` starts a standard-library MCP server over stdio (JSON-RPC 2.0) with three tools: `verify_patch`, `query_evidence`, and `get_roi_stats`. Add the configuration block for your client below.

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

We ran two paired benchmark studies comparing a coding agent using standard tools (`pytest`, `ruff`, `mypy`) against the same agent using Invaris. Every task ran on fresh `anthropic/claude-sonnet-5-5` sessions with identical tools and alternating run order.

### Single-file bug fixes (Milestone 4.1)

Across 9 bug-fix tasks (18 runs total) in `pytest-dev/pluggy`, `pypa/packaging`, and `pallets/click`, Invaris passed all four pre-registered benchmark criteria (`GO`).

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

Gate 2 caught surviving boundary mutants on two `click` tasks (`m4_click_01` and `m4_click_02`). Those catches led the agent to add boundary tests that the baseline omitted. Read the full protocol in [`docs/v1/m4-protocol.md`](docs/v1/m4-protocol.md) and the full report, including caveats and benchmark scripts, in [`docs/v1/m4-1-results.md`](docs/v1/m4-1-results.md).

### Multi-file changes (Milestone 5 and M5.1 two-phase retest)

On a harder 11-task multi-file corpus (22 runs per study) in `werkzeug`, `starlette`, and `attrs`, the initial `v1.1.0` study did not beat the baseline on cost or speed (`REVISE` under the pre-registered rules). Running uncached Gate 2 mutation testing on every edit retry took 424.1 s across 27 Gate 2 runs (69.2% of verification time), raising API cost by 9.40% and median paired task time by 51.9% while passing 10 of 11 hidden suites (the one miss was a single-character capitalization mismatch in an error message on `m5_attrs_01`).

We then measured two fixes on the exact same 11 tasks: per-mutant caching (`v1.1.1`) and two-phase `--phase iterate|final` scheduling with batched survivor output (`v1.2.0`):

| Invaris multi-file metric (11 tasks) | `v1.1.0` (eager, uncached) | `v1.1.1` (eager + mutant cache) | `v1.2.0` (two-phase + batched) | Change (`v1.2.0` vs. `v1.1.0`) |
|---|---:|---:|---:|---|
| Hidden tests passed | 10 of 11 tasks | 11 of 11 tasks | 11 of 11 tasks | 0 missed tasks |
| Gate 2 mutation runs | 27 (16 retries) | 27 (16 retries) | 16 (5 retries) | 40.7% fewer runs, 68.8% fewer retries |
| Time spent in Gate 2 mutation testing | 424.1 s | 323.2 s | 177.2 s | 58.2% faster |
| Total time across all `invaris verify` runs | 612.7 s | 493.3 s | 341.2 s | 44.3% faster |
| Total agent session time (all 11 tasks) | 1,165.2 s | 1,066.0 s | 896.8 s | 23.0% faster |
| Runs that hit the turn or time limit | 1 of 11 tasks | 0 of 11 tasks | 0 of 11 tasks | Eliminated |
| Extra lookup calls (`invaris query` / `repro`) | 1 call (213 tokens) | 2 calls (250 tokens) | 0 calls (0 tokens) | Eliminated |

Here is the full head-to-head comparison from the 11-task paired M5.1 retest (`v1.2.0` two-phase Invaris vs. standard tools):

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

On frontier models that already solve 11 of 11 tasks cleanly, running full Gate 2 mutation testing still carries an honest verification premium of about $0.03 and 23.6 s median per multi-file task. Use `--phase iterate` for fast edit loops and reserve `--phase final` for high-risk modules or pre-merge checks where catching weak tests and silent `# type: ignore` comments is worth that small extra budget.

Read the protocol in [`docs/v1/m5-protocol.md`](docs/v1/m5-protocol.md) and the complete M5 and M5.1 results in [`docs/v1/m5-results.md`](docs/v1/m5-results.md).

### Budget-model ladder and `v1.5.0-rc` re-evaluation (Milestone 6 Track A)

Across a 66-run paired `v1.4.0` study on three budget-tier models (`fern-0.1`, `z-ai/glm-5.3-flash`, and `deepseek/deepseek-v4.1-flash`) over the same 11-task corpus, all 33 Invaris runs reached `--phase final` (`0%` Gate 2 starvation on both Flash models), while all 10 hidden-suite misses concentrated on `m5_attrs_01` (exact error-string wording) and `m5_starlette_02` (shared misunderstanding of host vs. port validation where code and tests agreed). Targeted `v1.5.0-rc` re-evaluations (`$0.65` total spend) validated the Wave 2 fixes directly: complementary `elif` pruning flipped `fern-0.1` on `m5_attrs_03` from Gate 2 `FAIL` to `PASS` (`25/25` killed, `-16.3%` turns, `-24.9%` cost, `-32.8%` wall time); sticky risk-ranked Gate 2 cut `glm-5.3-flash` turns by `15.4%` (`390` to `330`) and cost by `7.2%` with `11/11` artifact-backed mutant counts (`173` killed, `0` survived, `0/11` Gate 0 assertion-weakening false positives); and opt-in Gate 3 under macOS `sandbox-exec` caught all four `m5_starlette_02` shared-misunderstanding violations on the Gate 0-2 passing `glm-5.3-flash` patch while clearing the `deepseek-v4.1-flash` control `11/11` with `0` false positives. Read the full scorecard and caveats in [`docs/v1/m6-track-a-results.md`](docs/v1/m6-track-a-results.md).

In the 44-run Milestone 6 Track B 2x2 study (`claude-haiku-5-5` executor + `claude-opus-5-5` advisor across the same 11 tasks at `v1.5.0`), `Haiku + Invaris` delivered `9/11` pass, `0` regressions, and `200/0` Gate 2 kills at `$0.244` (`11.8x` cheaper than `Haiku + Opus advisor` at `$2.881`, `6.5x` cheaper than unguarded `Sonnet 5.5` at `$1.595`), while combining Invaris with the advisor cut advisor calls by `53.8%` (`13` to `6`), total cost by `49.5%` (`$2.881` to `$1.456`, `0.913x` Sonnet), and tracked ignores from `+3` to `0`. Read the full 4-arm scorecard, forensics, and caveats in [`docs/v1/m6-track-b-results.md`](docs/v1/m6-track-b-results.md).

## Documentation

Read these repository documents for architecture details, release history, and benchmark scripts:

- [Architecture and schema specification (`docs/v1/SPEC.md`)](docs/v1/SPEC.md)
- [Release changelog (`CHANGELOG.md`)](CHANGELOG.md)
- [Milestone 4 protocol (`docs/v1/m4-protocol.md`)](docs/v1/m4-protocol.md), [initial results (`docs/v1/m4-results.md`)](docs/v1/m4-results.md), [M4.1 results (`docs/v1/m4-1-results.md`)](docs/v1/m4-1-results.md), and [driver (`experiments/v1_m4/run_m4.py`)](experiments/v1_m4/run_m4.py)
- [Milestone 5 protocol (`docs/v1/m5-protocol.md`)](docs/v1/m5-protocol.md), [results (`docs/v1/m5-results.md`)](docs/v1/m5-results.md), and [driver (`experiments/v1_m5/run_m5.py`)](experiments/v1_m5/run_m5.py)
- [Milestone 6 Track A and v1.5.0-rc results (`docs/v1/m6-track-a-results.md`)](docs/v1/m6-track-a-results.md), [Track B advisor results (`docs/v1/m6-track-b-results.md`)](docs/v1/m6-track-b-results.md), and [driver (`experiments/v1_m6/run_m6.py`)](experiments/v1_m6/run_m6.py)

## License

MIT. See [`LICENSE`](LICENSE).
