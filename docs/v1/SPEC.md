# Invaris v1 specification

## 1. Product scope and non-goals

Invaris is a local behavioral verification gateway for Python repositories. It enforces deterministic checks from the start of a project and cuts coding-agent verification token spend, wall-clock time, and test compute across the edit, verify, and fix loop.

Core invariants:

1. **Model proposes; deterministic tools decide.** An LLM never marks a patch broken on opinion alone. Every `FAIL` requires a reproduced violation from a static, structural, runtime, or mutation check tied to a documented rule or test.
2. **Zero-token orchestration by default.** Tool selection, fail-fast gating, baseline diffing (`HEAD` versus working tree), failure deduplication, and cache invalidation run in local code outside the model's context window.
3. **Tamper-resistant verification.** Agents cannot get a `PASS` by deleting tests, lowering assertion counts, adding `# noqa` or `pytest.mark.skip`, or modifying `.invaris/` policy files.
4. **Portable across agent clients.** One repo-level contract compiles into Git hooks, native agent hooks (Claude Code, Codex, Cursor, OpenCode), CLI commands, and MCP with no vendor lock-in.
5. **Measured verification cost and savings.** Every run records raw log bytes suppressed, tokens returned, cached checks reused, tests skipped, tool time versus Invaris overhead, and defects caught per tier.

Out of scope for v1:

- **No LLM test-oracle generation benchmark.** Earlier oracle-generation research is out of scope for v1 and not on the critical path.
- **No generic bash stdout compressor.** Invaris does not rebuild raw terminal filtering for `git status` or `ls`. It owns verification semantics, not general shell compression.
- **No CI-first pipeline or background file-watcher daemon.** Verification runs on explicit agent handoff against a pinned working-tree snapshot.
- **No automatic edits to production code or tests.** Invaris judges patches and returns minimal reproducers. The coding agent owns all edits and permanent tests.

## 2. System architecture

Invaris v1 splits into four layers so the core engine behaves identically from a terminal, Git hook, or MCP client:

```text
+-------------------------------------------------------------------+
| Layer 4: Agent & CLI Interfaces                                   |
|  - CLI (`invaris init | sync | verify | query | repro | stats`)   |
|  - MCP Server (`verify_patch`, `query_evidence`, `get_roi_stats`) |
|  - Compiled Hooks (Git pre-commit, PreToolUse, AGENTS.md)         |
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
- **Repository initialization (`invaris init`).** Detects a Python and Git repository with Ruff, Pyright or mypy, Tach (Rust-based Python AST import-boundary checking), pytest, and coverage, and creates `.invaris/contract.toml`.
- **Config compiler (`invaris sync`).** Compiles `.invaris/contract.toml` into a Git pre-commit hook, native agent hooks, and a short `AGENTS.md` pointer block.

### Layer 2: deterministic verification engine

Every invocation pins a Candidate Snapshot (Git `HEAD` SHA plus SHA-256 content hashes of all modified and relevant untracked files) so every verdict maps to one exact code state.

- **Gate 0: anti-tamper and static checks.**
  1. AST test-integrity diff check that rejects edits to protected paths, deleted test functions or classes, reduced `assert` counts, new `skip`, `skipif`, `xfail`, `importorskip`, or `add_marker` skip calls, and new forbidden inline suppressions.
  2. `ruff format --check` (scoped to changed `.py` and `.pyi` files unless Ruff config changed) and `ruff check`.
  3. `pyright` or `mypy`.
  4. Optional `tach check` for module import boundaries.
  Gate 0 halts on failure unless `--all-gates` is passed.
- **Gate 1: impact-scoped tests and diff coverage.**
  1. Impact-selected `pytest` run (falling back to the full suite when non-documentation data or config files change).
  2. Failure deduplicator that groups cascading failures sharing a fixture or import traceback.
  3. Isolated git-worktree `HEAD` baseline attribution separating failures your patch introduced (`patch_introduced`) from failures already broken at `HEAD` (`pre_existing`).
  4. Diff branch coverage on added and modified lines, plus the new-test base probe (`gate1.new_test_base_probe`) checking whether new or modified tests fail on untouched `HEAD`.
- **Gate 2: diff-scoped mutation checks.**
  1. Parallel diff-scoped AST mutation runner on changed lines of `high`-risk paths (and optionally `medium`-risk paths) inside isolated temporary mirrors of the repository.
  2. Two-tier per-mutant cache (`mutant_cache`) that reuses killed mutants across test-only retries and invalidates whenever the mutated file, its dependencies, or the killing test changes.

### Layer 3: local evidence store and edit-loop cache

Stored locally in `.invaris/evidence.db` (gitignored SQLite, schema `user_version = 3`):

- **Content-addressed caching.** Keyed by `(check_key, closure_hash, tool_version)`. When an agent edits one file and re-runs `invaris verify`, checks whose inputs have not changed reuse cached results.
- **Full artifacts on disk.** Raw stdout, stderr, reports, AST diffs, and reproducers live in `.invaris/runs/<run_id>/`. Raw logs stay out of LLM context unless explicitly queried.

### Layer 4: CLI and MCP interfaces

Invaris exposes three narrow tools over MCP with matching CLI commands:

1. `verify_patch` (`invaris verify`) returns a compact structured verdict (roughly 150 to 300 tokens).
2. `query_evidence` (`invaris query`) runs bounded read-only queries against `.invaris/evidence.db`.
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
forbid_assertion_reduction = true
forbid_inline_suppressions = ["# noqa", "# type: ignore", "# tach-ignore"]

[tools]
lint = ["ruff", "check", "--output-format=json"]
format = ["ruff", "format", "--check"]
typecheck = ["pyright", "--outputjson"]
architecture = ["tach", "check"]
test = ["pytest", "-q"]

[risk_tiers]
high = ["src/auth/**", "src/billing/**", "src/uploader.py"]
medium = ["src/**"]
low = ["scripts/**", "docs/**"]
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

- **`FAIL`.** Any Gate 0 violation (including test-integrity tampering), any Gate 1 patch-introduced test failure, diff branch coverage below the blocking minimum, or a surviving mutant on a blocking risk tier.
- **`INCONCLUSIVE`.** Tool crash, fixture setup error, timeout, missing tool binary, broken tool config, Gate 2 time budget exhaustion with unevaluated blocking mutants, or no applicable decisive check completed. `INCONCLUSIVE` results are never cached.
- **`PASS`.** Every required check up to the requested gate and risk tier completed with at least one applicable decisive check passing, zero patch-introduced failures, and zero blocking gaps.

### D. SQLite evidence store (`.invaris/evidence.db`)

Eight tables (`PRAGMA user_version = 3`):

- `runs` stores run metadata, verdict, wall-clock duration, tool time, Invaris overhead, cache hits, skipped tests, and token compression telemetry.
- `check_cache` caches deterministic `pass` and `fail` check outcomes plus per-test-file coverage payloads (`coverage_json`).
- `findings` stores structured findings per run with root-cause hashes, reproducers, and artifact paths.
- `test_impact_map` maps each executed `test_node_id` to covered source files and line numbers.
- `follow_up_events` records `invaris query` and `invaris repro` calls and their returned token counts.
- `base_probe_cache` caches deterministic Gate 1 new-test base-probe outcomes keyed by `(base_sha, changed_test_files_hash, target_nodeids_hash)`.
- `head_static_cache` caches per-file `HEAD` lint and typecheck error counts for brownfield attribution.
- `mutant_cache` caches killed Gate 2 mutants keyed by mutated file hash, mutant fingerprint, and killing-test closure or AST fingerprint.

## 4. Milestone roadmap

| Milestone | Deliverable | Exit gate |
|---|---|---|
| M1: core skeleton and Gate 0 | `contract.py`, `snapshot.py`, `integrity.py`, `adapters/` (`base`, `ruff`, `typecheck`, `tach`), `verdict.py`, `evidence_db.py`, `funnel.py`, and CLI commands `init`, `verify --max-gate 0`, and `stats`. | Synthetic Git repo proves a clean `PASS` under 300 tokens with raw logs on disk. Lint, format, type, and Tach violations return `FAIL` with `file:line`, rule, and reproducer. All tamper cases fail with `kind="tamper"`. Broken config, missing binaries, and timeouts return `INCONCLUSIVE`. Repeat runs hit the cache. |
| M2: Gate 1 | Impact-selected `pytest`, diff line and branch coverage, failure deduplication, `HEAD` worktree attribution, and closure caching. | Multi-module fixture repo proves impact selection, cascading-failure collapse, `pre_existing` attribution, and cross-edit cache reuse. |
| M3: Gate 2, config sync, and MCP | Diff-scoped AST mutator, `invaris sync` (Git hook, agent hooks, `AGENTS.md`), and the 3-tool MCP server (`verify_patch`, `query_evidence`, `get_roi_stats`). | Weak test mutants are caught at the exact `file:line`. The compiled pre-commit hook blocks violations. MCP responses follow strict schemas under 300 tokens. |
| M4: real-repo evaluation | Head-to-head coding-agent evaluation on real Python repo tasks with and without Invaris. | Side-by-side metrics for escaped bugs, false rejections, total agent tokens, wall-clock time, and subprocess test runs. |
