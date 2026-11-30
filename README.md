# Invaris

Invaris verifies Python patches locally for coding agents. It replaces repeated `ruff`, `mypy`, and full-suite `pytest` runs with three ordered gates that stop on the first failure. Each run stores raw tool logs under `.invaris/runs/` and returns one compact JSON verdict: `PASS`, `FAIL`, or `INCONCLUSIVE`.

Invaris requires Python 3.11 or newer, Git, and zero third-party runtime dependencies, backed by 158 automated tests.

## Quick start

Before you run Invaris, install the verification tools your project uses (`ruff`, `pytest`, `coverage`, and either `pyright` or `mypy`, plus optional `tach`). Invaris checks `.venv/bin` and `venv/bin` inside your repository for those binaries before falling back to `PATH`.

1. Install Invaris with `uv` or `pip`.

```bash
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

3. Generate the Git pre-commit hook and agent instructions (`AGENTS.md`, `CLAUDE.md` when present or requested via `--targets claude-md`, Claude Code, and Cursor).

```bash
invaris sync
```

4. Verify your working tree with the `v1.2.0` two-phase workflow. Run the fast iterate loop (Gates 0 and 1) while editing code and tests, then run the final check across all three gates once ready to finish. If Gate 2 reports surviving mutants, fix all reported survivors in one batched test edit before re-running `--phase final`:

```bash
# Fast edit loop (Gate 0 + Gate 1, equivalent to --max-gate 1)
invaris verify --phase iterate --json

# Final check including Gate 2 mutation testing (equivalent to --max-gate 2, the default)
invaris verify --phase final --json
```

Passing `--phase iterate` runs and failing Gate 2 runs include a `next_step` hint in the verdict (and in MCP `verify_patch` responses) telling the agent what to run next. `invaris verify --phase final --json` returns a structured verdict like this example:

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
- To view cumulative cache hits, skipped tests, and time spent inside Invaris versus underlying tools, run `invaris stats`.

## How the three gates work

Every `invaris verify` call diffs your working tree against `--base-ref`, which defaults to `HEAD`. When a check's inputs (source files, imported modules, and tool config) have not changed, Invaris reuses the cached result from `.invaris/evidence.db`. If a tool crashes, times out, or is missing, Invaris returns `INCONCLUSIVE` instead of `PASS` and does not cache that outcome.

### Gate 0: static checks and anti-tamper

Gate 0 stops broken or tampered patches before `pytest` runs.

- Parses changed test files and `conftest.py` files with the Python AST. It blocks deleted tests, fewer assertions, and new skip or xfail markers (including `pytest.importorskip`, `add_marker`, and aliased imports). It also blocks new inline suppressions (`# noqa`, `# type: ignore`, `# tach-ignore`) and edits to `protected_paths`, while allowing initial creation of `.invaris/contract.toml` before its first commit.
- Runs `ruff format --check` only on changed `.py` and `.pyi` files unless Ruff configuration changed.
- Runs `ruff check`, `pyright` or `mypy`, and optional `tach check`.
- Separates pre-existing lint and type errors in untouched files by default. To check whether an error is new or pre-existing, Gate 0 uses the repository import graph and a lazy `HEAD` baseline check.

### Gate 1: impacted tests and diff coverage

Gate 1 runs only the tests affected by your patch and checks branch coverage on changed lines.

- Selects tests that cover or import your changed files. It reads the coverage map in `.invaris/evidence.db`, falls back to the AST import graph, and passes targets through `INVARIS_NODEIDS_FILE` to avoid OS command-length (`ARG_MAX`) limits.
- Runs the full test suite and invalidates cached passes when non-documentation runtime or data files (such as JSON, YAML, or SQL) change.
- Enforces branch coverage on changed lines according to each file's risk tier, and groups duplicate failures that share one root cause. To separate failures your patch introduced (`patch_introduced`) from failures already broken on `HEAD` (`pre_existing`), Gate 1 re-runs failing tests in an isolated `HEAD` worktree.
- Runs new or modified tests against untouched `HEAD` (`gate1.new_test_base_probe`) to catch weak tests that pass even without your code change. Supported modes are `"advisory"`, `"strict"`, and `"off"`.

### Gate 2: diff-scoped mutation testing

Gate 2 checks whether your tests catch bugs on changed `high`-risk code.

- Applies small code mutations (flipping comparisons, boolean operators, arithmetic, and branch conditions) on changed lines in `high`-risk files, then checks whether your tests catch them.
- Runs mutants in parallel across isolated temporary copies of the repository (`gate2.max_workers`) so your working tree never changes.
- Reuses cached killed mutants across test-only retries through `mutant_cache`, and invalidates entries whenever the mutated file, its dependencies, or the killing test changes.
- Reports up to 25 surviving mutants inline (`MAX_INLINE_SURVIVING_MUTANTS = 25`) with surrounding line context for boolean mutations so agents can kill all survivors in one batched edit without extra follow-up queries.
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

On a harder 11-task multi-file corpus (22 runs per study) in `werkzeug`, `starlette`, and `attrs`, the initial eager `v1.1.0` run landed at `REVISE` because uncached Gate 2 mutation retries consumed 69.2% of verification time (`424.1 s` across 27 Gate 2 runs), adding `+9.40%` API cost and `+51.9%` median paired task time (passing 10 of 11 hidden suites due to a single-character capitalization mismatch on `m5_attrs_01`, with `0/47` `INCONCLUSIVE` runs and `0` net-new suppressions vs. `4` in the baseline).

Adding per-mutant caching (`v1.1.1`) and two-phase `--phase iterate|final` scheduling with batched survivor output (`v1.2.0`) cut Gate 2 work sharply across the 3-point Treatment progression (`c61351c`, `1ce9610`, `83b278c`):

- Gate 2 runs fell from `27` to `27` to `16` (`-40.7%`, with retries down `68.8%` from `16` to `5`), and Gate 2 wall time fell `58.2%` from `424.1 s` to `323.2 s` to `177.2 s`.
- Total Invaris verification time fell `44.3%` (`612.7 s` to `493.3 s` to `341.2 s`), and total session wall time fell `23.0%` (`1,165.2 s` to `1,066.0 s` to `896.8 s`), with `0` turn/wall cap hits, `0/40` `INCONCLUSIVE` runs, `0` follow-up calls, and `7.08x` output token compression.
- In the full 11-task paired M5.1 retest (`v1.2.0`), Invaris tied the baseline at **11 of 11** hidden acceptance passes (`0` regressions, `0` tautological test suites) while blocking `9` attempted `# type: ignore` insertions to ship **0 net-new inline suppressions** (`1` raw preserved, `-1` net overall) compared to **21 true net-new suppressions** across tracked baseline patches (`23` raw including `1` preserved line and `1` untracked `validators.py-E` backup file).
- On frontier models that already solve 11 of 11 tasks cleanly, running full Gate 2 diff-scoped mutation testing still carries an honest verification premium of `+$0.31` total (`~$0.03` per task, `$1.90902` vs. `$1.59457`) and `+23.6 s` median wall-clock time (`68.43 s` vs. `44.81 s`).

Read the protocol in [`docs/v1/m5-protocol.md`](docs/v1/m5-protocol.md) and the complete M5 and M5.1 results in [`docs/v1/m5-results.md`](docs/v1/m5-results.md).

## Documentation

Read these repository documents for architecture details, release history, and benchmark scripts:

- [Architecture and schema specification (`docs/v1/SPEC.md`)](docs/v1/SPEC.md)
- [Release changelog (`CHANGELOG.md`)](CHANGELOG.md)
- [Milestone 4 protocol (`docs/v1/m4-protocol.md`)](docs/v1/m4-protocol.md), [initial results (`docs/v1/m4-results.md`)](docs/v1/m4-results.md), [M4.1 results (`docs/v1/m4-1-results.md`)](docs/v1/m4-1-results.md), and [driver (`experiments/v1_m4/run_m4.py`)](experiments/v1_m4/run_m4.py)
- [Milestone 5 protocol (`docs/v1/m5-protocol.md`)](docs/v1/m5-protocol.md), [results (`docs/v1/m5-results.md`)](docs/v1/m5-results.md), and [driver (`experiments/v1_m5/run_m5.py`)](experiments/v1_m5/run_m5.py)

## License

MIT. See [`LICENSE`](LICENSE).
