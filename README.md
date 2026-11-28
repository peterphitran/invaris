# Invaris

Invaris is a local verification gateway for Python coding agents. It replaces noisy `ruff`, `mypy`, and full-suite `pytest` loops with a fail-fast pipeline across three gates. Each run returns one compact JSON verdict (`PASS`, `FAIL`, or `INCONCLUSIVE`) and requires no third-party runtime dependencies.

## Quickstart

Invaris requires Python 3.11+, Git, and your project's local verification tools (`ruff`, `pytest`, `coverage`, and either `pyright` or `mypy`, plus optional `tach`). Invaris checks your repository's `.venv/bin` and `venv/bin` directories for these binaries before falling back to `PATH`.

```bash
# 1. Install Invaris (zero third-party runtime dependencies)
uv tool install git+https://github.com/peterphitran/invaris.git
# or with pip:
pip install git+https://github.com/peterphitran/invaris.git
# or from a local checkout:
uv pip install .

# 2. Initialize `.invaris/contract.toml` in your Python and Git repo
invaris init

# 3. Sync the Git pre-commit hook and agent instructions (`AGENTS.md`, Claude, Cursor)
invaris sync

# 4. Run Gates 0, 1, and 2
invaris verify --max-gate 2 --json
```

Inspect stored evidence on demand when a compact finding needs more detail, or view cumulative ROI telemetry:

```bash
invaris repro <run_id> <finding_id>          # inspect or --exec minimal reproducer
invaris query mutant_diff --run-id <run_id>  # bounded read-only evidence queries
invaris stats                                # cumulative ROI and overhead telemetry
```

## How the three gates work

Every `invaris verify` call snapshots the working tree against `base_ref`, which defaults to `HEAD`. Unchanged closures hit a content-hashed SQLite cache. If a tool crashes, times out, or is missing, Invaris returns `INCONCLUSIVE` and does not cache the result.

| Gate | Checks | Purpose |
|---|---|---|
| Gate 0: static checks and anti-tamper | AST test-integrity check that forbids weakening assertions, new skips, inline suppressions, or edits to `protected_paths` (allowing initial `.invaris/contract.toml` creation before its first commit). Scoped `ruff format --check` on changed `.py` and `.pyi` files unless Ruff config changed. `ruff check`, `pyright` or `mypy`, and optional `tach check`. | Stops bad patches before running `pytest`. Filters pre-existing errors in untouched files by default. Scoped format reproducers keep unrelated files untouched. |
| Gate 1: impact tests and diff coverage | Impact-selected `pytest` using the `.invaris/evidence.db` coverage map with an AST import-graph fallback and `INVARIS_NODEIDS_FILE` selection to avoid `ARG_MAX`. Diff branch coverage, root-cause failure deduplication, `HEAD` worktree attribution, and the new-test fail-on-base probe (`gate1.new_test_base_probe`: `"advisory"`, `"strict"`, or `"off"`). | Skips unrelated tests on large repos. Collapses duplicate failures into one root-cause finding. Separates `patch_introduced` failures from `pre_existing` ones and flags tautological new or modified tests that already pass on untouched `HEAD`. |
| Gate 2: parallel diff-scoped mutation | AST mutations on boundary comparisons, boolean logic, arithmetic, and branch guards inside changed hunks on `high`-risk paths. Runs across isolated per-worker temporary mirrors (`gate2.max_workers`) with a fail-closed two-tier per-mutant cache (`mutant_cache`: Tier 1 file-closure + Tier 2 killing-nodeid AST caching). | Catches weak tests that satisfy coverage without asserting edge behavior, reuses killed mutants across test-only retries without weakening invalidation, leaves the working tree untouched, and sorts findings deterministically. |

### Example `.invaris/contract.toml`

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

## MCP configuration (`invaris mcp`)

`invaris mcp` runs a stdlib JSON-RPC 2.0 stdio MCP server with three tools: `verify_patch`, `query_evidence`, and `get_roi_stats`.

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

## Evaluation results (Milestone 4.1)

We evaluated Invaris v1 in a pre-registered paired study comparing a standard-tools Baseline against Treatment (`invaris`). The study covered 9 recent Python bug-fix tasks across 18 fresh `anthropic/claude-sonnet-5-5` runs in `pytest-dev/pluggy`, `pypa/packaging`, and `pallets/click`, with identical tools and alternating arm order. All four pre-registered `GO` conditions passed. See [`docs/v1/m4-protocol.md`](docs/v1/m4-protocol.md) for the protocol and [`docs/v1/m4-1-results.md`](docs/v1/m4-1-results.md) for the full report.

| Metric (9 tasks, 18 paired runs) | Baseline | Treatment (`invaris`) | Outcome |
|---|---:|---:|---|
| Hidden acceptance pass / escaped bugs | 9/9 (0 escaped) | 9/9 (0 escaped) | Tied, 0 regressions, 9/9 static clean |
| Unrecoverable `INCONCLUSIVE` runner errors | 0/9 | 0/9 (0/15 runs) | Zero runner failures |
| False rejections (final / intermediate `FAIL`s) | n/a | 0 / 0 of 6 (0.0%) | All 6 catches (2 G0, 2 G1, 2 G2) were genuine |
| Total billed USD (subagents) | $0.7546 | $0.6215 | -17.64% (cache write -22.6%, output -14.6%) |
| Total billed tokens (input + output) | 1,334,608 | 1,232,417 | -7.66% (median paired +3.09%) |
| Median wall-clock time (arm median / paired delta) | 33.70 s | 24.99 s | -25.85% (median paired -6.02%) |
| Total wall-clock time (sum across 9 tasks) | 307.38 s | 398.38 s | +29.60% (sequential Gate 2 on `click` before v1.0 parallel runner) |
| Gateway overhead (`invaris_overhead_ms / elapsed_ms`) | n/a | 4.92% weighted | `pluggy` 12.74%, `packaging` 8.95%, `click` 3.60% (14.88% 15-run mean) |
| Tool adherence / follow-up queries | 16/14/16 raw | 16 verify, 0 raw | 100% adherence, 0 follow-up calls, 313,638 tests skipped |

Caveats and v1.0 fixes:

- **Task 1 cold cache-write sensitivity.** `m4_pluggy_01:baseline` was the first subagent launched and paid a 25.0K cold prompt-cache write ($0.1375 vs. $0.0586). Excluding Task 1, the 8-task billed USD delta is -8.79%. Treatment was cheaper on 5 of 8 tasks, and the median paired USD delta across all 9 tasks is -11.01%.
- **Stronger tests on 2 tasks, tied hidden-test score.** Both arms passed 9/9 hidden acceptance tests. Gate 2 `surviving_mutant` catches on `m4_click_01` (mutating `if self.show_envvar:` to `if True:`) and `m4_click_02` (mutating `if not words:` to `if False:`) led Treatment to add boundary tests that Baseline omitted.
- **v1.0 fixes for M4.1 friction.** M4.1 ran with sequential Gate 2 (`max_workers = 1` equivalent) and repo-wide `ruff format` hints (`m4_click_01` reformatted 12 unrelated files). Invaris v1.0 adds parallel Gate 2 execution (`gate2.max_workers = 4` by default) and changed-file-scoped `ruff format` checks with scoped reproducers.
- **Evaluation driver provenance.** [`experiments/v1_m4/run_m4.py`](experiments/v1_m4/run_m4.py) is the script that executed M4 and M4.1. Anyone can inspect the 9 task commits, verbatim prompts, and hidden-test isolation logic, or run `prepare` and `evaluate` locally with Git, `uv`, and `pytest`. The `launch` and `run-batch` subcommands call the `lor` CLI (`lor session start`, `watch`, `inspect`, `list`) to spawn and meter subagents, so re-running live agent sessions outside Lor requires swapping those calls for your own runner.

### Milestone 5 (multi-file OSS follow-up — `REVISE`)

On a harder 11-task multi-file corpus (`werkzeug`, `starlette`, `attrs`; 22 paired `anthropic/claude-sonnet-5-5` runs), Invaris v1.1.0 landed at a pre-registered `REVISE` verdict: it validated reliably (`0/47` `INCONCLUSIVE`, `3.98%` weighted overhead, `0` vs. `4` net new inline suppressions, and `-17.5%` USD on brownfield `m5_starlette_04` via lazy `HEAD` static attribution), while Baseline hit an `11/11` hidden-pass and `0.0%` tautological ceiling and Treatment missed `1` task (`10/11`, a single-character exception-message case mismatch on `m5_attrs_01`). Eager uncached Gate 2 mutation testing across 16 multi-file retries (`69.2%` of all verification time) raised billed USD by `+9.40%` and median paired wall-clock time by `+51.9%`. In response, `v1.1.0` now ships the fail-closed two-tier per-mutant Gate 2 cache (`mutant_cache`, 120 passing tests), which cut cached Gate 2 retry latency by `-49.6%` on `m5_starlette_01` and eliminated the 31-turn cap hit (`31 → 21` turns, `-47.4%` cached Gate 2 retry time) in an isolated `m5_attrs_03` spot-check, leaving two-phase iteration scheduling (`--max-gate 1` iterate / `--max-gate 2` finish) as the main `v1.2` workflow focus — see [`docs/v1/m5-protocol.md`](docs/v1/m5-protocol.md) and [`docs/v1/m5-results.md`](docs/v1/m5-results.md).

## Documentation

- Architecture and schema specification: [`docs/v1/SPEC.md`](docs/v1/SPEC.md)
- Changelog: [`CHANGELOG.md`](CHANGELOG.md)
- Milestone 4 protocol, results, and driver: [`docs/v1/m4-protocol.md`](docs/v1/m4-protocol.md), [`docs/v1/m4-results.md`](docs/v1/m4-results.md), [`docs/v1/m4-1-results.md`](docs/v1/m4-1-results.md), [`experiments/v1_m4/run_m4.py`](experiments/v1_m4/run_m4.py)
- Milestone 5 protocol, results, and driver: [`docs/v1/m5-protocol.md`](docs/v1/m5-protocol.md), [`docs/v1/m5-results.md`](docs/v1/m5-results.md), [`experiments/v1_m5/run_m5.py`](experiments/v1_m5/run_m5.py)

## License

MIT. See [`LICENSE`](LICENSE).
