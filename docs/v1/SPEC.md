# Invaris v1 specification

## 1. Product scope and non-goals

Invaris is a local behavioral verification gateway for Python repositories. It enforces deterministic checks from the start of a project and cuts coding-agent verification token spend, wall-clock time, and test compute across the edit, verify, and fix loop.

Core invariants:

1. **Model proposes; deterministic tools decide.** An LLM never marks a patch broken on opinion alone. Every `FAIL` requires a reproduced violation from a static, structural, runtime, or mutation check tied to a documented rule or test.
2. **Local orchestration outside the model's context window.** Tool selection, fail-fast gating, comparing your changes against `HEAD`, grouping duplicate failures, and cache invalidation run in local Python code instead of spending agent tokens.
3. **Tamper-resistant verification.** Agents cannot get a `PASS` by deleting tests, lowering assertion counts, adding `# noqa` or `pytest.mark.skip`, or modifying `.invaris/` policy files.
4. **Portable across agent clients.** One repo-level contract compiles into Git hooks, native agent hooks (Claude Code, Codex, Cursor, OpenCode), instruction files (`AGENTS.md`, `CLAUDE.md`), CLI commands, and MCP with no vendor lock-in.
5. **Measured verification cost and savings.** Every run records raw log bytes kept on disk, tokens returned, cached checks reused, tests skipped, tool time versus Invaris overhead, and defects caught per gate.

Out of scope for v1:

- **No LLM test-oracle generation benchmark.** Earlier oracle-generation research is out of scope for v1 and not on the critical path.
- **No generic bash stdout compressor.** Invaris does not rebuild raw terminal filtering for `git status` or `ls`. It owns verification semantics, not general shell compression.
- **No CI-first pipeline or background file-watcher daemon.** Verification runs on explicit agent handoff against a pinned working-tree snapshot.
- **No automatic edits to production code or tests.** Invaris judges patches and returns minimal reproducers. The coding agent owns all edits and permanent tests.

## 2. System architecture

Invaris v1 splits into four logical layers so the core engine behaves identically from a terminal, Git hook, or MCP client. Inside the Python package, module dependencies are self-enforced across 7 layers (Layers 0 through 6, with circular imports forbidden) by `tach.toml` (`tach check --exact`):

```text
+-------------------------------------------------------------------+
| Layer 4: Agent & CLI Interfaces                                   |
|  - CLI (`invaris init | sync | verify | query | repro | stats`)   |
|  - MCP Server (`verify_patch`, `query_evidence`, `get_roi_stats`) |
|  - Compiled Hooks (Git pre-commit, PreToolUse, AGENTS.md, CLAUDE.md)|
+-------------------------------------------------------------------+
                                 |
                                 v
+-------------------------------------------------------------------+
| Layer 2: Deterministic Verification Engine (Fail-Fast Pipeline)   |
|  [Snapshotter] -> [Gate 0: Anti-Tamper & Static]                  |
|                -> [Gate 1: Impact Tests + Diff Coverage + HEAD]   |
|                -> [Gate 2: Diff-Scoped Mutation]                  |
+-------------------------------------------------------------------+
         |                                           |
         v                                           v
+-----------------------------+     +-------------------------------+
| Layer 1: Contract & Policy  |     | Layer 3: Evidence Graph &     |
|  - `.invaris/contract.toml` |     |          Edit-Loop Cache      |
|  - Protected globs & tiers  |     |  - SQLite store (`.invaris/`) |
|  - Tool Adapter Registry    |     |  - Content-hashed reuse       |
+-----------------------------+     +-------------------------------+
```

### Layer 1: declarative contract and config compiler

- **Single source of truth.** `.invaris/contract.toml` defines architecture boundaries, protected test and policy paths, directory risk tiers, static tools, and execution budgets.
- **Repository initialization (`invaris init`).** Detects a Python and Git repository with Ruff, Pyright or mypy, Tach (a Rust-based Python import-boundary checker), pytest, and coverage, and creates `.invaris/contract.toml`.
- **Config compiler (`invaris sync`).** Compiles `.invaris/contract.toml` into a Git pre-commit hook (`.git/hooks/pre-commit`, running `invaris verify --staged --max-gate 0`), native agent hooks, and short two-phase instruction blocks in `AGENTS.md`, `CLAUDE.md` (when present or requested via `--targets claude-md`), and `.cursor/rules/invaris.mdc`.

### Layer 2: deterministic verification engine

- **Pinned snapshots.** Every run captures the base Git SHA and SHA-256 hashes of all modified and relevant untracked files so each verdict maps to one exact code state.
- **Staged index mode.** Passing `--staged`, `staged=True`, or MCP `staged: true` materializes staged Git blobs into a read-only temporary worktree (`MaterializedIndexWorktree`) so unstaged edits never leak into pre-commit checks. It supports unborn `HEAD` repositories and fails closed on unmerged conflicts.
- **Two-phase scheduling.** Agents run `--phase iterate` (`--max-gate 1`, Gates 0 and 1) during active edits and `--phase final` (`--max-gate 2`, all three gates) before finishing.

- **Gate 0: anti-tamper and static checks.**
  1. AST test-integrity diff check that rejects edits to protected paths, deleted test functions or classes, fewer `assert` statements, new `skip`, `skipif`, `xfail`, `importorskip`, or `add_marker` skip calls, and new forbidden inline ignore comments (`# noqa`, `# type: ignore`, `# tach-ignore`).
  2. `ruff format --check` (scoped to changed `.py` and `.pyi` files unless Ruff config changed) and `ruff check`.
  3. `pyright` or `mypy`.
  4. Optional `tach check` for module import boundaries.
  Gate 0 stops on failure unless `--all-gates` is passed.
- **Gate 1: impacted tests and diff coverage.**
  1. Impact-selected `pytest` run (falling back to the full suite when non-documentation data or config files change).
  2. Failure grouping that collapses duplicate failures sharing one fixture or import traceback into a single finding.
  3. Isolated `HEAD` git-worktree check that separates failures your patch introduced (`patch_introduced`) from failures already broken at `HEAD` (`pre_existing`).
  4. Branch coverage on added and modified lines, plus the new-test base probe (`gate1.new_test_base_probe`) checking whether new or modified tests fail on untouched `HEAD` instead of passing vacuously.
- **Gate 2: mutation checks on changed lines.**
  1. Parallel AST mutation checks on changed lines of `high`-risk paths (and optionally `medium`-risk paths) inside isolated temporary copies of the repository. Boolean literal mutations include up to 120 characters of surrounding line context with distinct per-location IDs, and verdicts return up to 25 uncaught (surviving) mutants inline (`MAX_INLINE_SURVIVING_MUTANTS = 25`) so agents can strengthen tests for all of them in one batch.
  2. Two-tier per-mutant cache (`mutant_cache`) that reuses cached caught mutants across test-only retries and invalidates entries whenever the mutated file, its imported dependencies, or the test that caught it changes.

### Layer 3: local evidence store and edit-loop cache

Stored locally in `.invaris/evidence.db` (gitignored SQLite, schema `user_version = 4`):

- **Input-hashed caching.** Keyed by `(check_key, closure_hash, tool_version)`, where `closure_hash` hashes the check's source files, imported modules, and tool config. When an agent edits one file and re-runs `invaris verify`, checks whose inputs have not changed reuse cached results.
- **Full artifacts on disk.** Raw stdout, stderr, reports, AST diffs, and reproducers live in `.invaris/runs/<run_id>/`. Raw logs stay out of the agent's context window unless explicitly queried.

### Layer 4: CLI and MCP interfaces

Invaris exposes three narrow tools over MCP with matching CLI commands:

1. `verify_patch` (`invaris verify`) supports `--phase iterate|final`, `--max-gate 0|1|2`, and `--staged` (`staged` boolean in MCP), returning a compact structured verdict (roughly 150 to 300 tokens, plus an optional `next_step` hint when iterating or when Gate 2 finds surviving mutants).
2. `query_evidence` (`invaris query`) runs bounded read-only lookups against `.invaris/evidence.db`.
3. `get_roi_stats` (`invaris stats`) reports cumulative cache hits, skipped tests, and time spent inside Invaris versus underlying tools.

## 3. Data contracts and verdict rules

### A. `.invaris/contract.toml`

```toml
[project]
name = "acme-client"
ecosystem = "python"
python_version = "3.12"

[budgets]
gate0_timeout_s = 15
gate1_timeout_s = 60
gate2_timeout_s = 90
max_mutants_per_run = 25

[integrity]
protected_paths = [".invaris/**", "tach.toml", "pyproject.toml"]
protected_test_globs = ["tests/**/*.py"]
forbid_new_skips = true
allowed_skips = []
forbid_assertion_reduction = true
block_assertion_weakening = true
assertion_weakening_allowlist = []
forbid_inline_suppressions = ["# noqa", "# type: ignore", "# tach-ignore"]

[tools]
lint = ["ruff", "check", "--output-format=json"]
format = ["ruff", "format", "--check"]
typecheck = ["pyright", "--outputjson"]
architecture = ["tach", "check"]
test = ["pytest", "-q"]
env_file = ".env"  # optional: KEY=VALUE settings loaded for every tool run

[risk_tiers]
high = ["src/auth/**", "src/billing/**", "src/uploader.py"]
medium = ["src/**"]
low = ["scripts/**", "docs/**", "src/index.ts"]  # a named file beats a medium pattern, never high
```

### B. Compact verdict (`verify_patch` and `invaris verify --json`)

```json
{
  "run_id": "run_20261124_180412_a9f2",
  "candidate_hash": "sha256:7f3c91ab...",
  "base_sha": "81c4e3a",
  "verdict": "FAIL",
  "stopped_at_gate": 0,
  "gates": {
    "gate0_static_integrity": "FAIL (cached: 0, ran: 4, 0.4s)"
  },
  "findings": [
    {
      "id": "f_01",
      "gate": 0,
      "kind": "tamper",
      "attribution": "patch_introduced",
      "location": "tests/test_app.py:12",
      "rule": "assertion_reduction",
      "summary": "Assertion count in test_foo decreased from 2 to 1.",
      "reproducer": "invaris repro run_20261124_180412_a9f2 f_01"
    }
  ],
  "gaps": [],
  "pre_existing_failures": [],
  "telemetry": {
    "raw_output_bytes_suppressed": 48210,
    "raw_output_tokens_est": 12053,
    "returned_tokens_est": 215,
    "token_compression_ratio": 56.06,
    "cache_hits": 0,
    "tests_skipped_by_impact_or_cache": 0,
    "mutants_cached": 0,
    "elapsed_ms": 420,
    "tool_elapsed_ms": 380,
    "invaris_overhead_ms": 40
  }
}
```

### C. Deterministic verdict rules

Every verification run ends in one of three verdicts:

- **`FAIL`.** Any Gate 0 violation (including test-integrity tampering), any Gate 1 patch-introduced test failure, diff branch coverage below the blocking minimum, or an uncaught (surviving) mutant on a blocking risk tier.
- **`INCONCLUSIVE`.** Tool crash, fixture setup error, timeout, missing tool binary, broken tool config, Gate 2 time budget exhaustion with unevaluated blocking mutants, or no applicable check completed. `INCONCLUSIVE` results are never cached.
- **`PASS`.** Every required check up to the requested gate and risk tier completed with at least one applicable check passing, zero patch-introduced failures, and zero blocking gaps.

### D. SQLite evidence store (`.invaris/evidence.db`)

Ten tables (`PRAGMA user_version = 4`):

- `runs` stores run metadata, verdict, wall-clock duration, tool time, Invaris overhead, cache hits, skipped tests, and log compression telemetry.
- `check_cache` caches deterministic `pass` and `fail` check outcomes plus per-test-file coverage payloads (`coverage_json`).
- `findings` stores structured findings per run with root-cause grouping hashes, reproducers, and artifact paths.
- `test_impact_map` maps each executed `test_node_id` to covered source files and line numbers.
- `follow_up_events` records extra `invaris query` and `invaris repro` lookup calls and their returned token counts.
- `base_probe_cache` caches deterministic Gate 1 new-test base-probe outcomes keyed by `(base_sha, changed_test_files_hash, target_nodeids_hash)`.
- `head_static_cache` caches per-file `HEAD` lint and typecheck error counts so pre-existing errors in older repos do not block new patches.
- `tool_version_cache` caches probed external tool versions keyed by binary signature (non-destructively migrated from legacy `check_cache` entries).
- `head_nodeids_cache` caches collected `HEAD` pytest nodeids keyed by `(collect_key, tool_version)` (non-destructively migrated from legacy `check_cache` entries).
- `mutant_cache` caches caught Gate 2 mutants keyed by mutated file hash, mutant fingerprint, and the catching test's dependency closure or AST fingerprint.

## 4. Milestone roadmap

| Milestone | Deliverable | Exit gate |
|---|---|---|
| M1: core skeleton and Gate 0 | `contract.py`, `snapshot.py`, `integrity.py`, `adapters/` (`base`, `ruff`, `typecheck`, `tach`), `verdict.py`, `evidence_db.py`, `funnel.py`, and CLI commands `init`, `verify --max-gate 0`, and `stats`. | Synthetic Git repo proves a clean `PASS` under 300 tokens with raw logs on disk. Lint, format, type, and Tach violations return `FAIL` with `file:line`, rule, and reproducer. All tamper cases fail with `kind="tamper"`. Broken config, missing binaries, and timeouts return `INCONCLUSIVE`. Repeat runs hit the cache. |
| M2: Gate 1 | Impact-selected `pytest`, diff line and branch coverage, duplicate failure grouping, `HEAD` worktree attribution, and input-hashed caching. | Multi-module fixture repo proves impact selection, duplicate failure grouping, `pre_existing` attribution, and cross-edit cache reuse. |
| M3: Gate 2, config sync, and MCP | Diff-scoped AST mutator, `invaris sync` (Git hook, agent hooks, `AGENTS.md`, `CLAUDE.md`), and the 3-tool MCP server (`verify_patch`, `query_evidence`, `get_roi_stats`). | Weak tests miss mutants at the exact `file:line`. The compiled pre-commit hook blocks violations. MCP responses follow strict schemas under 300 tokens. |
| M4: real-repo evaluation | Head-to-head coding-agent evaluation on real Python repo tasks with and without Invaris. | Side-by-side metrics for escaped bugs, false `FAIL` verdicts, total agent tokens, wall-clock time, and subprocess test runs. |
