# Invaris

Invaris verifies Python patches locally for coding agents. It replaces repeated `ruff`, `mypy`, and full-suite `pytest` runs with three ordered gates that stop on the first failure. Each run stores raw tool logs under `.invaris/runs/` and returns one compact JSON verdict: `PASS`, `FAIL`, or `INCONCLUSIVE`.

Invaris requires Python 3.11 or newer, Git, and zero third-party runtime dependencies.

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

3. Generate the Git pre-commit hook and agent instructions (`AGENTS.md`, Claude Code, and Cursor).

```bash
invaris sync
```

4. Verify your current working tree across all three gates.

```bash
invaris verify --max-gate 2 --json
```

`invaris verify --json` returns a structured verdict like this example:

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

- To view a finding's minimal reproducer command, run `invaris repro <run_id> <finding_id>`. Add `--exec` to execute the reproducer.
- To read stored evidence without opening raw logs, run `invaris query <query_type> --run-id <run_id>` with one of `list_runs`, `finding_detail`, `uncovered_lines`, `mutant_diff`, or `raw_log_slice`.
- To view cumulative cache hits, skipped tests, and overhead, run `invaris stats`.

## How the three gates work

Every `invaris verify` call diffs your working tree against `--base-ref`, which defaults to `HEAD`. Unchanged dependency closures reuse cached results from `.invaris/evidence.db`. If a tool crashes, times out, or is missing, Invaris returns `INCONCLUSIVE` and does not cache that outcome.

### Gate 0: static checks and anti-tamper

Gate 0 stops broken or tampered patches before `pytest` runs.

- Parses changed test files and `conftest.py` files with the Python AST. It blocks deleted tests, fewer assertions, and new skip or xfail markers (including `pytest.importorskip`, `add_marker`, and aliased imports). It also blocks new inline suppressions (`# noqa`, `# type: ignore`, `# tach-ignore`) and edits to `protected_paths`, while allowing initial creation of `.invaris/contract.toml` before its first commit.
- Runs `ruff format --check` only on changed `.py` and `.pyi` files unless Ruff configuration changed.
- Runs `ruff check`, `pyright` or `mypy`, and optional `tach check`.
- Separates pre-existing lint and type errors in untouched files by default. To attribute errors accurately, Gate 0 uses the repository import graph and a lazy `HEAD` baseline check.

### Gate 1: impacted tests and diff coverage

Gate 1 runs only the tests affected by your patch and checks branch coverage on changed lines.

- Selects tests that cover or import your changed files. It reads the coverage map in `.invaris/evidence.db`, falls back to the AST import graph, and passes targets through `INVARIS_NODEIDS_FILE` to avoid OS `ARG_MAX` limits.
- Runs the full test suite and invalidates cached passes when non-documentation runtime or data files (such as JSON, YAML, or SQL) change.
- Enforces diff branch coverage by risk tier and groups duplicate failures by root cause. It separates `patch_introduced` failures from `pre_existing` failures in an isolated `HEAD` worktree.
- Runs the new-test base probe (`gate1.new_test_base_probe`) to flag new or modified tests that already pass on untouched `HEAD`. Supported modes are `"advisory"`, `"strict"`, and `"off"`.

### Gate 2: diff-scoped mutation testing

Gate 2 checks whether your tests actually assert edge behavior on changed `high`-risk code.

- Mutates boundary comparisons, boolean logic, arithmetic operators, and branch guards inside changed hunks on `high`-risk paths.
- Runs mutants in parallel across isolated temporary copies of the repository (`gate2.max_workers`) so your working tree never changes.
- Reuses cached killed mutants across test-only retries through `mutant_cache`, and invalidates entries whenever the mutated file, its dependencies, or the killing test changes.
- Fails closed with `INCONCLUSIVE` if the Gate 2 time budget expires before blocking mutants finish.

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

`invaris mcp` runs a stdlib JSON-RPC 2.0 stdio MCP server with three tools: `verify_patch`, `query_evidence`, and `get_roi_stats`. Add the configuration block for your client below.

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

We evaluated Invaris in two pre-registered paired studies comparing a standard-tools baseline against Invaris on fresh `anthropic/claude-sonnet-5-5` runs with identical tools and alternating arm order.

### Single-file bug fixes (Milestone 4.1)

Across 9 bug-fix tasks (18 paired runs) in `pytest-dev/pluggy`, `pypa/packaging`, and `pallets/click`, all four pre-registered `GO` conditions passed.

| Metric | Baseline | Invaris | Outcome |
|---|---:|---:|---|
| Hidden acceptance pass | 9 of 9 | 9 of 9 | Tied with 0 regressions |
| Unrecoverable `INCONCLUSIVE` errors | 0 of 9 | 0 of 9 | Zero runner failures |
| False rejections | Not applicable | 0 of 6 catches | All 6 catches were genuine |
| Total billed USD | $0.7546 | $0.6215 | -17.64% (-8.79% excluding Task 1 cold cache write) |
| Total billed tokens | 1,334,608 | 1,232,417 | -7.66% |
| Median wall-clock time | 33.70 s | 24.99 s | -25.85% |
| Gateway overhead | Not applicable | 4.92% weighted | 313,638 tests skipped across runs |

Gate 2 caught surviving boundary mutants on two `click` tasks (`m4_click_01` and `m4_click_02`). Those catches led the agent to add boundary tests that the baseline omitted. Read the full protocol in [`docs/v1/m4-protocol.md`](docs/v1/m4-protocol.md) and the full report, including caveats and driver provenance, in [`docs/v1/m4-1-results.md`](docs/v1/m4-1-results.md).

### Multi-file changes (Milestone 5)

On a harder 11-task multi-file corpus (22 paired runs) in `werkzeug`, `starlette`, and `attrs`, Milestone 5 landed at `REVISE`.

- Invaris ran with 0 `INCONCLUSIVE` outcomes across 47 runs, 3.98% weighted overhead, and 0 net new inline suppressions compared to 4 in the baseline.
- Baseline passed 11 of 11 hidden test suites, while Invaris passed 10 of 11 due to a single-character exception-message case mismatch on `m5_attrs_01`.
- Uncached Gate 2 retries across multi-file edits accounted for 69.2% of verification time. Those retries increased billed USD by 9.40% and median paired wall-clock time by 51.9%.
- The per-mutant cache (`mutant_cache`) cut cached Gate 2 retry time by 49.6% on `m5_starlette_01` and by 47.4% on `m5_attrs_03`. On `m5_attrs_03`, that cache reduced total turns from 31 to 21.

Read the protocol in [`docs/v1/m5-protocol.md`](docs/v1/m5-protocol.md) and the complete results in [`docs/v1/m5-results.md`](docs/v1/m5-results.md).

## Documentation

Read these repository documents for architecture details, release history, and benchmark scripts:

- [Architecture and schema specification (`docs/v1/SPEC.md`)](docs/v1/SPEC.md)
- [Release changelog (`CHANGELOG.md`)](CHANGELOG.md)
- [Milestone 4 protocol (`docs/v1/m4-protocol.md`)](docs/v1/m4-protocol.md), [initial results (`docs/v1/m4-results.md`)](docs/v1/m4-results.md), [M4.1 results (`docs/v1/m4-1-results.md`)](docs/v1/m4-1-results.md), and [driver (`experiments/v1_m4/run_m4.py`)](experiments/v1_m4/run_m4.py)
- [Milestone 5 protocol (`docs/v1/m5-protocol.md`)](docs/v1/m5-protocol.md), [results (`docs/v1/m5-results.md`)](docs/v1/m5-results.md), and [driver (`experiments/v1_m5/run_m5.py`)](experiments/v1_m5/run_m5.py)

## License

MIT. See [`LICENSE`](LICENSE).
