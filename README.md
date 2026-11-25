# Invaris

Invaris is a local-first, deterministic behavioral verification gateway for Python coding agents. Instead of letting an LLM burn context tokens and wall-clock time running noisy `ruff` / `mypy` / full-suite `pytest` loops—or silently skipping tests and shipping untested boundary bugs—Invaris executes a fail-fast local funnel (**Gate 0** anti-tamper & static checks → **Gate 1** impact-selected pytest, diff branch coverage, failure deduplication & `HEAD` attribution → **Gate 2** parallel diff-scoped AST mutation testing) and returns one compact, fail-closed `PASS` / `FAIL` / `INCONCLUSIVE` JSON verdict with zero third-party runtime dependencies.

---

## 60-Second Quickstart

Requires **Python 3.11+**, **Git**, and your project's local verification tools (`ruff`, `pytest`, `coverage`, and `pyright` or `mypy`; optional `tach`). Invaris automatically resolves these tools from your repository's `.venv/bin` (or `venv/bin`) before falling back to global `PATH`.

```bash
# 1. Install Invaris (zero third-party runtime dependencies)
uv tool install git+https://github.com/peterphitran/invaris.git
# or with pip:
pip install git+https://github.com/peterphitran/invaris.git
# or from a local checkout:
uv pip install .

# 2. Initialize `.invaris/contract.toml` in your Python + Git repo
invaris init

# 3. Sync Git pre-commit hook and agent instructions (`AGENTS.md`, Claude, Cursor)
invaris sync

# 4. Run the fail-fast Gate 0 -> Gate 1 -> Gate 2 verification funnel
invaris verify --max-gate 2 --json
```

Inspect detailed evidence on demand (only when a compact finding needs more detail) or view cumulative token/compute ROI:

```bash
invaris repro <run_id> <finding_id>          # inspect or --exec minimal reproducer
invaris query mutant_diff --run-id <run_id>  # bounded read-only evidence queries
invaris stats                                # cumulative ROI & overhead telemetry
```

---

## Architecture: Gate 0 → Gate 1 → Gate 2

Every `invaris verify` call snapshots the working tree against `base_ref` (`HEAD` by default), serves content-hashed SQLite cache hits on unchanged closures, and fails closed (`INCONCLUSIVE`, never cached) if any tool crashes, times out, or is missing.

| Gate | Checks Executed | Purpose & Token/Compute Control |
|---|---|---|
| **Gate 0 — Static & Anti-Tamper** | AST test-integrity check (forbids weakening assertions, new skips, inline suppressions, or edits to `protected_paths`), scoped `ruff format --check` (changed `.py`/`.pyi` files only unless Ruff config changed), `ruff check`, `pyright`/`mypy`, optional `tach check` | Fails fast before invoking `pytest`; filters untouched pre-existing brownfield errors by default; scoped format reproducers avoid dirtying unrelated files |
| **Gate 1 — Impact Tests & Diff Coverage** | Impact-selected `pytest` (using `.invaris/evidence.db` coverage map with AST import-graph fallback and `INVARIS_NODEIDS_FILE` selection to avoid `ARG_MAX`), diff branch coverage, root-cause failure deduplication, and `HEAD` worktree attribution | Skips unrelated tests on large repos; collapses duplicate failures to one root-cause finding; separates `patch_introduced` from `pre_existing` failures |
| **Gate 2 — Parallel Diff-Scoped Mutation** | AST mutations (boundary comparisons, boolean logic, arithmetic, return/branch guards) restricted strictly to changed hunks on `high`-risk paths, run concurrently across isolated per-worker temp mirrors (`gate2.max_workers`) | Catches weak tests that pass coverage checks without asserting edge behavior; never mutates the working tree in place; deterministic sorted output |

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

---

## MCP Stdio Configuration (`invaris mcp`)

`invaris mcp` runs a pure-stdlib JSON-RPC 2.0 stdio MCP server exposing 3 narrow tools (`verify_patch`, `query_evidence`, `get_roi_stats`).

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

---

## Evaluation Summary (Milestone 4.1 — Formal Verdict: `GO`)

Invaris v1 was evaluated in a pre-registered, paired Baseline vs. Treatment study across **9 recent historical Python bug-fix tasks (18 fresh `anthropic/claude-sonnet-5-5` runs)** in `pytest-dev/pluggy`, `pypa/packaging`, and `pallets/click` under identical tools and alternating arm order (full protocol: [`docs/v1/m4-protocol.md`](docs/v1/m4-protocol.md); full results: [`docs/v1/m4-1-results.md`](docs/v1/m4-1-results.md)).

| Metric (9 Tasks / 18 Paired Runs) | Baseline | Treatment (`invaris`) | Delta / Outcome |
|---|---:|---:|---|
| Hidden acceptance PASS / Escaped bugs | **9/9** (`0` escaped) | **9/9** (`0` escaped) | Tied (`0` regressions, `9/9` static clean) |
| Unrecoverable `INCONCLUSIVE` harness errors | `0/9` | **`0/9`** (`0/15` runs) | Zero harness failures |
| False rejections (final / intermediate `FAIL`s) | n/a | **`0`** / **`0/6` (`0.0%`)** | All 6 catches (`2` G0, `2` G1, `2` G2) genuine |
| Total billed USD (subagents) | `$0.7546` | **`$0.6215`** | **`-17.64%`** (cache write `-22.6%`, output `-14.6%`) |
| Total billed tokens (In + Out) | `1,334,608` | `1,232,417` | `-7.66%` (median paired `+3.09%`) |
| Median wall-clock time (arm median / paired Δ) | `33.70 s` | **`24.99 s`** | `-25.85%` (median paired **`-6.02%`**) |
| Total wall-clock time (sum across 9 tasks) | `307.38 s` | `398.38 s` | `+29.60%` (sequential Gate 2 on `click` prior to v1.0 parallel runner) |
| Gateway overhead (`invaris_overhead_ms / elapsed_ms`) | n/a | **`4.92%`** weighted | `pluggy` `12.74%`, `packaging` `8.95%`, `click` `3.60%` (`14.88%` 15-run mean) |
| Treatment tool adherence / follow-up queries | `16/14/16` raw | **`16` verify, `0` raw** | **100% adherence**, `0` follow-up calls, `313,638` tests skipped |

**Honest caveats & v1.0 follow-up fixes:**
- **Task 1 cold cache-write sensitivity:** `m4_pluggy_01:baseline` (the first subagent launched) paid a `25.0K` cold prompt-cache write (`$0.1375` vs. `$0.0586`). Excluding Task 1, the 8-task billed USD delta is **`-8.79%`** (Treatment remained cheaper on 5 of 8 tasks; median paired across all 9 tasks is **`-11.01%`**).
- **Stronger tests on 2 tasks, tied hidden-test score:** Both arms passed `9/9` hidden acceptance tests; Gate 2 `surviving_mutant` catches on `m4_click_01` (`if self.show_envvar:` → `if True:`) and `m4_click_02` (`if not words:` → `if False:`) directly drove Treatment to add behavioral boundary tests that Baseline omitted.
- **v1.0 polish directly addressing M4.1 friction:** M4.1 ran with sequential Gate 2 (`max_workers=1` equivalent) and repo-wide `ruff format` hints (`m4_click_01` reformatted 12 unrelated files). Invaris v1.0 adds parallel Gate 2 execution (`gate2.max_workers = 4` default) and changed-file-scoped `ruff format` checks with scoped reproducers.

---

## Documentation

- Architecture & schema specification: [`docs/v1/SPEC.md`](docs/v1/SPEC.md)
- Changelog: [`CHANGELOG.md`](CHANGELOG.md)
- Milestone 4 protocol & results: [`docs/v1/m4-protocol.md`](docs/v1/m4-protocol.md), [`docs/v1/m4-results.md`](docs/v1/m4-results.md), [`docs/v1/m4-1-results.md`](docs/v1/m4-1-results.md)

---

## License

MIT License — see [`LICENSE`](LICENSE).
