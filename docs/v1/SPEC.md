# Invaris v1 Specification

## 1. Product Spec & Non-Goals

**Core Objective:** Build a **portable, local-first behavioral verification gateway** that enforces
deterministic engineering guardrails from Day 1 of a repository and cuts coding-agent verification
token spend, wall-clock time, and compute across the inner edit–verify–fix loop.

**Core Invariants:**

1. **Model proposes; deterministic tools decide.** An LLM never declares a patch broken on opinion
   alone. Every `FAIL` requires a reproduced violation from a static, structural, runtime, or
   mutation check anchored to a documented rule or test.
2. **Zero-token orchestration by default.** Tool selection, fail-fast gating, baseline diffing
   (`HEAD` vs. working tree), failure deduplication, and cache invalidation execute in local code
   outside the LLM's context window.
3. **Tamper-resistant verification.** Agents cannot earn a `PASS` by deleting tests, lowering
   assertion counts, adding `# noqa` / `pytest.mark.skip`, or modifying `.invaris/` policy files.
4. **Transferable across harnesses.** One repo-level contract compiles cleanly into Git hooks,
   native agent hooks (Claude Code, Codex, Cursor, OpenCode, Lor), CLI, and MCP—zero vendor lock-in.
5. **Measured ROI.** Every run records raw log bytes suppressed, tokens returned, cached checks
   reused, wall-clock duration, and defects caught per tier.

**Explicit Non-Goals (Out of Scope for v1):**

- **No LLM test-oracle generation benchmark:** Earlier oracle-generation research is out of scope
  for v1 and not on the critical path.
- **No generic bash stdout compressor:** Do not rebuild raw terminal filtering (`git status`, `ls`,
  etc.). Invaris owns *verification semantics*, not generic shell compression.
- **No CI-first pipeline or background file-watcher daemon:** Verification runs on explicit agent
  handoff against a pinned working-tree snapshot.
- **No auto-fixing production code or committing permanent tests:** Invaris judges and hands back
  minimal reproducers; the coding agent owns edits and permanent tests.

---

## 2. System Architecture

Invaris v1 is split into four decoupled layers so the core engine works identically from a terminal,
Git hook, or MCP client:

```text
+-------------------------------------------------------------------+
| Layer 4: Agent & Harness Interfaces                               |
|  - CLI (`invaris init | sync | verify | query | stats`)           |
|  - MCP v2 Server (`verify_patch`, `query_evidence`, `get_status`) |
|  - Compiled Hooks (Git pre-commit, PreToolUse/Stop, AGENTS.md)    |
+-------------------------------------------------------------------+
                                 |
                                 v
+-------------------------------------------------------------------+
| Layer 2: Deterministic Verification Engine (Fail-Fast Funnel)     |
|  [Snapshotter] -> [Gate 0: Anti-Tamper & Static]                  |
|                -> [Gate 1: Impact Tests + Diff Coverage + HEAD]   |
|                -> [Gate 2: Diff-Scoped Mutation & Property]       |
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

### Layer 1: Declarative Contract & Portable Harness Compiler

- **Single Source of Truth:** `.invaris/contract.toml` defines repo architecture boundaries,
  protected test/policy paths, risk tiers per directory, required static tools, and execution
  budgets.
- **Greenfield Bootstrap (`invaris init`):** Detects or scaffolds a Python + Git + pytest repo with
  Ruff, Pyright/mypy, Tach (Rust-based Python AST import-boundary enforcement), pytest, coverage,
  and `.invaris/contract.toml`.
- **Harness Compiler (`invaris sync`, M3):** Compiles `.invaris/contract.toml` into a fail-closed
  Git pre-commit hook, native agent hooks, and a terse 5–8 line `AGENTS.md` pointer block.

### Layer 2: Deterministic Verification Engine (Fail-Fast Funnel)

Every invocation pins an exact **Candidate Snapshot** (Git `HEAD` SHA + SHA-256 content hashes of
all modified/relevant untracked files) so verdicts are permanently tied to one exact code state.

- **Gate 0 — Anti-Tamper & Static (M1):**
  1. AST Test-Integrity Diff Check (verifying no protected path edits, deleted test
     functions/classes, reduced `assert` counts, new `skip`/`skipif`/`xfail` markers, or newly
     added forbidden inline suppressions).
  2. `ruff format --check` and `ruff check`.
  3. `pyright` / `mypy`.
  4. `tach check` (module import boundaries).
  - Halts immediately on failure (unless `--all-gates` is passed).
- **Gate 1 — Impact-Scoped Behavior & Diff Coverage (M2):**
  1. Impact-selected `pytest` run.
  2. Failure deduplicator (grouping cascading failures sharing a fixture/import traceback).
  3. Isolated git-worktree `HEAD` baseline attribution (`pre_existing` vs. `regression`).
  4. Diff branch coverage on added/modified lines.
- **Gate 2 — Diff-Scoped Mutation & Property Probes (M3):**
  1. Diff-scoped AST mutation runner on changed hunks of `high`-risk paths.
  2. Linked Hypothesis / property / fuzz targets tagged in the contract.

### Layer 3: Local Evidence Graph & Edit-Loop Memory

Stored locally in `.invaris/evidence.db` (gitignored SQLite):

- **Content-Addressed Caching:** Keyed by `(check_key, closure_hash, tool_version)`. When an agent
  edits one file and re-runs `invaris verify`, untouched closures reuse cached results.
- **Full Artifacts on Disk:** Raw stdout/stderr, reports, AST diffs, and reproducers are persisted
  in `.invaris/runs/<run_id>/`. Raw logs stay out of LLM context unless explicitly queried.

### Layer 4: Agent Interfaces (CLI + MCP v2)

Expose three narrow tools over MCP (plus matching CLI commands):

1. `verify_patch` (`invaris verify`) — compact structured verdict (~150–300 tokens).
2. `query_evidence` (`invaris query`, M3) — bounded read-only queries against `.invaris/evidence.db`.
3. `get_roi_stats` (`invaris stats`) — cumulative verification ROI telemetry.

---

## 3. Data Contracts & Verdict State Machine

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

### B. Compact Structured Verdict (`verify_patch` / `invaris verify --json`)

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
    "returned_tokens_est": 215,
    "cache_hits": 0,
    "tests_skipped_by_impact_or_cache": 0,
    "elapsed_ms": 420
  }
}
```

### C. Deterministic Verdict State Machine

Ported and generalized from Phase 2.3 (`verdict_a1`):

- **`FAIL`:** Any Gate 0 violation (including test-integrity tampering), any Gate 1 patch-introduced
  test failure, diff coverage below blocking minimum, or surviving mutant on a `high`-risk path.
- **`INCONCLUSIVE`:** Runner crash, fixture setup error, timeout, missing tool binary, broken tool
  config, or all checks evaluated to `na` (at least one applicable decisive check must complete
  successfully to award `PASS`).
- **`PASS`:** Every required check up to the requested/path risk tier completed with at least one
  applicable decisive check passing, zero patch-introduced failures, and zero material gaps.

### D. SQLite Evidence Store (`.invaris/evidence.db`)

Four core tables:

- `runs(run_id, timestamp, base_sha, candidate_hash, verdict, stopped_at_gate, elapsed_ms, raw_bytes_suppressed, returned_tokens_est, cache_hits)`
- `check_cache(check_key, closure_hash, tool_version, status, summary_json, artifact_path, created_at)`
- `findings(finding_id, run_id, gate, kind, attribution, file_path, line_no, root_cause_hash, summary, repro_cmd, details_path)`
- `test_impact_map(test_node_id, covered_file, covered_lines_json, last_updated_sha)`

---

## 4. Phased Milestone Roadmap

| Milestone | Deliverable | Exit Gate |
|---|---|---|
| **M1: Core Skeleton + Gate 0** | `contract.py`, `snapshot.py`, `integrity.py`, `adapters/` (`base`, `ruff`, `typecheck`, `tach`), `verdict.py`, `evidence_db.py`, `funnel.py`, CLI `init` / `verify --max-gate 0` / `stats` | Synthetic Git repo proves: clean PASS (<300 tokens, raw logs on disk); lint/format/type/tach FAIL with `file:line`, rule, reproducer; all 5 tamper vectors FAIL (`kind="tamper"`); broken config / missing binary / timeout -> `INCONCLUSIVE`; repeat run hits cache; archived freezes & tests pass |
| **M2: Gate 1** | Impact-selected `pytest`, diff line/branch coverage, failure deduplication, `HEAD` worktree attribution, closure caching | Multi-module fixture repo proves impact selection, cascading-failure collapse, `pre_existing` attribution, and cross-edit cache reuse |
| **M3: Gate 2 + Harness Sync + MCP** | Diff-scoped AST mutator, `invaris sync` (Git hook, agent hooks, `AGENTS.md`), 3-tool MCP server (`verify_patch`, `query_evidence`, `get_roi_stats`) | Weak test mutant caught at exact `file:line`; compiled pre-commit hook blocks violations; MCP strict schema <300 tokens |
| **M4: Real-Repo Evaluation** | Head-to-head coding-agent evaluation on 10–15 real Python repo tasks (with vs. without Invaris) | Side-by-side metrics: escaped bugs, false rejections, total agent tokens, wall-clock time, compute/tool runs |
