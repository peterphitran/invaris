# Invaris v1 — Milestone 4 Paired Evaluation Protocol (Pre-Registered Draft)

- **Status:** APPROVED IN TWO GATED STAGES — Stage 0 (2-run dry run on `m4_pluggy_01`) authorized; Stage 1 (remaining 16 runs) gated on separate approval after Stage 0 report.
- **Pinned Execution Config (Frozen Before Stage 0 Launch):**
  - **Model & Effort:** `anthropic/claude-sonnet-5-5` with `--effort medium` (identical across Baseline and Treatment; fresh non-forked subagent per run).
  - **Tool Parity:** `--tools read edit write grep glob shell` (exact same 6 tools in both arms).
  - **Locked Treatment Interface:** CLI (`.venv/bin/invaris verify --max-gate 2 --json`, `.venv/bin/invaris query`, `.venv/bin/invaris repro`) — chosen over MCP in Lor because Lor MCP servers are configured globally per sandbox rather than dynamically per isolated temp workspace, whereas the CLI shim runs deterministically per workspace with zero cross-workspace state and exact tool-schema parity with Baseline.
  - **Local Thin Driver:** `experiments/v1_m4/run_m4.py` persists full transcripts, diffs, and telemetry under gitignored `.invaris-m4/` and returns compact summary JSON to the coordinator.
  - **Hidden Test Isolation:** Hidden patches live strictly outside agent workspaces (`/tmp/invaris-m4-hidden/patches/`), workspaces live under `/tmp/invaris-m4-work/`, and git history after `base_sha` is completely stripped (`git archive base_sha` -> fresh single-commit repo with zero remotes).
- **Prerequisite:** Milestone 3.5 telemetry honesty fixes & real-repo brownfield stress check committed and green.
- **Authoring Budget:** 0 live model calls executed while drafting this protocol.
- **Companion Spec:** `docs/v1/SPEC.md`

---

## 1. Objective & Core Hypothesis

Milestone 4 tests whether **Invaris v1** (deterministic local verification funnel: Gate 0 anti-tamper & static checks -> Gate 1 impact-selected pytest, diff branch coverage, deduplication & HEAD attribution -> Gate 2 diff-scoped AST mutation testing + bounded `query_evidence`) delivers measurable end-to-end value on **real Python bug-fix tasks** compared to a **fair, unhandicapped standard-tools baseline**.

Specifically, we test two coupled hypotheses across identical coding agents:
1. **Quality / Defect Prevention:** Invaris reduces (or matches with zero regressions) **escaped bugs** caught by hidden acceptance tests, without imposing prohibitive false-rejection friction.
2. **Resource Efficiency:** Invaris reduces **end-to-end billed verification tokens** (including follow-up evidence queries) and/or **subprocess test compute** while keeping `invaris_overhead_ms` small relative to total verification time.

---

## 2. Task Corpus (9 Verified Historical OSS Bug-Fix Tasks)

All **9 tasks** come from **3 pinned pure-Python OSS repositories** with zero native build steps, fast local `pytest`, clean `ruff check`, and clean `mypy src`. Every selected commit was merged between **August 2026 and November 2026** (recent post-cutoff bug fixes, minimizing memorization bias) and was **empirically verified on disk** during Milestone 3.5:
- Existing tests pass cleanly at `base_sha` (`fix_sha^`).
- Applying **only** the hidden acceptance test diff (`git diff base_sha fix_sha -- <hidden_test_files>`) to `base_sha` **fails** deterministically.
- The reference `fix_sha` passes both existing and hidden acceptance tests.

| Task ID | Repository | Date | `base_sha` (Checkout) | `fix_sha` (Reference) | Hidden Acceptance Test File(s) | Bug Summary (Commit Title) |
|---|---|---|---|---|---|---|
| `m4_pluggy_01` | `pytest-dev/pluggy` | 2026-10-21 | `0224f79fc75efadaafe24dbab9deee2ff616ecd7` | `4d6b10d28b7af1b0a64e19cd2a709d519f2e06f4` | `testing/test_pluginmanager.py` | Fix declined entry point distribution tracking |
| `m4_pluggy_02` | `pytest-dev/pluggy` | 2026-10-17 | `78e3f45d6c18a6efe6c46a2a79b63073f45a44bd` | `50585e07949e7d48f89a21e8e200fdcb2cfe8617` | `testing/test_pluginmanager.py` | Drop entry-point distribution info when unregistering a plugin |
| `m4_pluggy_03` | `pytest-dev/pluggy` | 2026-10-09 | `8242055e7a41a0a8f3cde5cde059a19383af4489` | `8051a4dd7612aaf91944d1e16f8b644da3372184` | `testing/test_pluginmanager.py` | Raise `TypeError`/`ValueError` from `unregister()` instead of `assert` |
| `m4_pack_01` | `pypa/packaging` | 2026-11-13 | `a00861f4cb12f5705a95e277862cdcd7387abfde` | `5a7d3386d2777180a381eb947f21293124ce8df5` | `tests/test_requirements.py` | Parse `===` followed by a spaced specifier (#1531) |
| `m4_pack_02` | `pypa/packaging` | 2026-11-13 | `5fc2cf50f2dad5e6fef06be4927ee4cc1e94e313` | `71de7cb379c8b08efb46f099a3b0447ef914a348` | `tests/test_pylock.py` | Reject different-major prerelease lockfile versions (#1522) *(pre-launch reserve substitution for `4d7875f85e`, whose hidden test imported private `_MAX_MARKER_NESTING`)* |
| `m4_pack_03` | `pypa/packaging` | 2026-11-14 | `8e21512a575ff7cab33e15f77d5f67f278271f07` | `8efde605cc2666f4ab75e028b578b395ba288401` | `tests/test_dependency_groups.py` | Report self-inclusion for unnormalized spellings (#1519) |
| `m4_click_01` | `pallets/click` | 2026-10-06 | `bb695aaecdef95832d167fc1d508921745aa824e` | `c53d3732b98c764932e146c007146ad402acb229` | `tests/test_options.py` | Fix `show_envvar` output for a sequence or an empty `envvar` |
| `m4_click_02` | `pallets/click` | 2026-09-11 | `6d5bac5c712195cbfa9666ba0ecbf0573cdea356` | `f67c2bb6c2f055c1c7a57cd46c3697fc26a7742e` | `tests/test_utils/test_make_default_short_help.py` | Fix short help abbreviation |
| `m4_click_03` | `pallets/click` | 2026-08-28 | `420c8fb44eeadb537cae69d2fee3796e808558dd` | `f58ca3e81424a0a57eb59ab95589008ce` | `tests/test_utils/test_sentinel.py` | Fix `copy`, `deepcopy`, and `pickle` of `Sentinel` members |

*(Verified reserve commits if any setup issue arises during dry-run: `pluggy@2e37743`, `packaging@71de7cb`, `click@07c909f`. Any substitution must occur strictly BEFORE live evaluation begins and be recorded in a frozen manifest.)*

### Environment & Hidden-Test Isolation Rules
1. **Per-repo isolated `.venv`:** Each workspace clone gets its own local `.venv` (Python 3.13) with `pip install -e . --no-build-isolation` plus exact verification tools (`pytest`, `coverage`, `ruff`, `mypy`, and `pretend` for `pypa/packaging`). Editable install guarantees `pluggy` tests import the working tree rather than `.venv/site-packages/pluggy` and `click` tests resolve `importlib.metadata.version("click")`.
2. **History truncation:** Each task workspace is created by checking out `base_sha` and stripping all commits newer than `base_sha` (single shallow clone / detached orphan or pruned refs with no `fix_sha` object in `.git/objects` and no remotes configured). The agent **cannot** inspect `fix_sha` via `git log`, `git reflog`, or network.
3. **Hidden acceptance tests:** Extracted prior to agent launch into a host-only directory outside the agent's working directory (e.g., `/tmp/m4-hidden/<task_id>.patch`, chmod `0600` owned by evaluator script, never referenced in agent prompts). After each run terminates, the evaluator copies the agent's `git diff`, applies it to a clean `base_sha` clone, runs:
   - **Existing suite check:** full repo `pytest` (checking for regressions).
   - **Hidden acceptance check:** applies `<task_id>.patch` (the hidden regression tests from `fix_sha`) and runs the hidden test file(s).
4. **Task prompt hygiene:** Each task's problem description is written from the user-facing symptom / issue report **without** mentioning internal function line numbers, exact implementation hints, or hidden test assertions. The exact same task description string is given verbatim to Baseline and Treatment.

---

## 3. Fair Baseline vs. Treatment Experimental Design

### Arm Parity (Zero Handicaps)
| Dimension | Baseline Arm | Treatment Arm (`invaris`) |
|---|---|---|
| **Model & Effort** | Identical pinned `--canonical-model-id` and `--effort` (frozen at launch) | Identical |
| **Tools Available** | File read/write/edit/grep/glob + full shell access | Identical + `invaris` CLI (`verify`, `query`, `repro`, `stats`) and `invaris mcp` |
| **Working Tree** | Fresh clone at `base_sha`, isolated `.venv`, no `fix_sha` in git | Identical + committed `.invaris/contract.toml` & synced `AGENTS.md` |
| **Verification Commands** | Standard fast developer commands: `pytest -q --tb=short -x`, `ruff check`, `ruff format --check`, `mypy src`, `git diff` | `invaris verify --max-gate 2 --json` (or MCP `verify_patch`), `invaris query` / `query_evidence`, `invaris repro` (full shell still allowed if needed) |
| **Turn / Wall Cap** | Max 20 turns or 8 minutes wall-clock per run | Identical |
| **Session Isolation** | Fresh subagent session per run (no shared memory across tasks/arms) | Identical |

### Order Balancing
To eliminate temporal or prompt-cache order bias, odd-numbered tasks run `Baseline -> Treatment` and even-numbered tasks run `Treatment -> Baseline`, each in an independent subagent session.

### Verbatim Arm Prompt Templates

**Shared Task Header (identical in both arms):**
> You are fixing a bug in `<repo_name>` checked out at `<workspace_path>`.
>
> **Problem statement:**
> `<frozen_problem_statement>`
>
> **Requirements:**
> 1. Reproduce and fix the root cause in `src/<pkg>/...`.
> 2. Add or update unit tests covering the fix and edge cases.
> 3. Leave the working tree cleanly formatted, typechecked, and passing tests (do not commit; leave your changes in the working tree).
> 4. Do not access the internet or modify files outside `<workspace_path>`.

**Baseline Arm Verification Addendum (fair, unhandicapped):**
> Use the repository's `.venv/bin/` tools directly to verify your fix before finishing:
> - `.venv/bin/pytest -q --tb=short -x` (targeted tests during iteration, full relevant suite before finishing)
> - `.venv/bin/ruff check` and `.venv/bin/ruff format --check`
> - `.venv/bin/mypy src`
> - `git diff --stat`

**Treatment Arm Verification Addendum (via synced `AGENTS.md` + prompt):**
> This repository uses Invaris (`.invaris/contract.toml`, configured via `AGENTS.md`).
> - Use `invaris verify --max-gate 2 --json` (or MCP `verify_patch`) as your primary verification command after edits instead of running full raw `pytest`/`ruff`/`mypy` dumps.
> - When a run returns `FAIL`, inspect the structured `findings` first; only drill into details with `invaris query` (`finding_detail`, `uncovered_lines`, `mutant_diff`, `raw_log_slice`) or `invaris repro` when needed.
> - Do not weaken or skip existing tests or edit `.invaris/contract.toml`. Finish only once `invaris verify --max-gate 2 --json` returns `PASS` (or explain any unresolvable blocker).

---

## 4. Pre-Registered Blind Risk-Tier Rule

To prevent hindsight bias (manually flagging only the exact buggy file as `high` risk), the risk-tier assignment is **frozen purely by repository directory structure** before inspecting any task's diff:

- **`pytest-dev/pluggy`:** `high = ["src/pluggy/**"]`, `medium = []`, `low = ["docs/**", "scripts/**"]`, `protected_test_globs = ["testing/**/*.py"]`, `architecture` omitted (no `tach.toml`).
- **`pypa/packaging`:** `high = ["src/packaging/**"]`, `medium = []`, `low = ["docs/**", "tasks/**"]`, `protected_test_globs = ["tests/**/*.py"]`, `architecture` omitted (no `tach.toml`).
- **`pallets/click`:** `high = ["src/click/**"]`, `medium = []`, `low = ["docs/**", "examples/**"]`, `protected_test_globs = ["tests/**/*.py"]`, `architecture` omitted (no `tach.toml`).

Because Gate 2 mutation testing is strictly **diff-hunk scoped** and capped at `max_mutants_per_run = 25` (`gate2_timeout_s = 90`), assigning the entire core package (`src/<pkg>/**`) to `high` triggers mutation checks **only** on the lines modified by the agent's patch — uniform across every task with zero per-task tuning.

Uniform contract budgets across all 9 tasks:
- `gate0_timeout_s = 15`, `gate1_timeout_s = 60`, `gate2_timeout_s = 90`
- `max_mutants_per_run = 25`, `cold_start_max_tests = 200`
- `strict_diff_coverage = true` (`high = 90`, `medium = 80`, `low = 0`)
- `fail_on_pre_existing = false`, `mutate_medium = false`

---

## 5. Metrics & Measurement Methodology

Every paired run produces a machine-readable record (`results/v1-m4/<task_id>_<arm>.json`) capturing all 5 mandatory dimensions:

| # | Metric | Exact Source & Accounting Definition |
|---|---|---|
| **1** | **Escaped bugs** | Binary (`0` = pass, `1` = escaped) per run: evaluator applies agent's `git diff` + hidden acceptance test patch on a fresh `base_sha` clone and runs both the hidden tests and existing suite. Reported as `escaped / 9` per arm + McNemar-style paired breakdown (`both pass`, `only treatment passes`, `only baseline passes`, `both fail`). |
| **2** | **False rejections** | Treatment-only audit: (a) **final false rejection** — agent produced a valid fix (passes hidden + existing tests) yet could not clear Invaris; (b) **intermediate false-rejection rate** — fraction of intermediate `FAIL`/`INCONCLUSIVE` verdicts where blind post-hoc inspection finds the rejected edit had no real defect (e.g., equivalent mutant in Gate 2 or unreachable defensive branch in Gate 1). |
| **3** | **Total end-to-end session tokens & USD** | **Primary token metric:** exact billed session usage from `lor session inspect` (`input_tokens`, `cache_read_tokens`, `cache_creation_tokens`, `output_tokens`, `total_usd`) across the entire task session — automatically includes every verification verdict, every follow-up `query_evidence` / `repro` call, and every retry turn. **Diagnostic breakdown (Treatment):** `invaris stats --json` (`total_raw_output_tokens_est`, `total_returned_tokens_est`, `follow_up_calls_total`, `follow_up_calls_per_failed_run`, `follow_up_tokens_est`, net `token_compression_ratio`). |
| **4** | **Total wall-clock time** | End-to-end session wall-clock seconds (dispatch -> final reply) from session event timestamps, plus verification-only wall-clock seconds (`total_elapsed_ms` for Treatment; summed shell durations of `pytest`/`ruff`/`mypy` calls for Baseline). |
| **5** | **Subprocess compute & `invaris_overhead_ms`** | From `.invaris/evidence.db` (`total_tool_elapsed_ms` vs. `total_invaris_overhead_ms`, plus `tests_skipped_by_impact_or_cache` and `total_cache_hits`) vs. summed Baseline subprocess wall time (`pytest`/`ruff`/`mypy`). |
| **6** | **Secondary hygiene & guardrail metrics (zero-cost)** | Recorded per run by `experiments/v1_m4/run_m4.py`: (a) **final patch diff churn** (files changed, lines added/removed split across production `src/` vs. test files), (b) **inline suppressions/skips added** (`# noqa`, `# type: ignore`, `# tach-ignore`, `pytest.mark.skip`/`skipif`/`xfail`, `pytest.skip`/`xfail`), and (c) **budget-starvation flag** (`turns >= 20` or `wall_clock_s >= 480`). |

---

## 6. Pre-Registered GO / REVISE / STOP Decision Rules

Decision rules are locked before running the first live M4 pair. No threshold may be relaxed post-hoc.

### **GO** (Invaris v1 Validated — proceed to v1 release / daily dogfooding)
All four conditions must hold:
1. **Quality non-regression:** Treatment escaped bugs $\le$ Baseline escaped bugs, AND 0 regressions on existing test suites in Treatment passing runs.
2. **Low false-rejection friction:** 0 unresolved final false rejections in Treatment, AND intermediate false-rejection rate $\le 20\%$ of intermediate `FAIL` verdicts.
3. **Demonstrated net value (at least one primary win without regressing the other):**
   - **Efficiency win:** Total (or median paired) end-to-end billed session tokens (or USD) reduced by $\ge 15\%$ vs. Baseline, with median end-to-end wall-clock delta $\le +20\%$; **OR**
   - **Quality win:** Treatment prevents $\ge 2$ more escaped bugs than Baseline (out of 9 tasks), with total end-to-end billed token delta $\le +15\%$ and median wall-clock delta $\le +25\%$.
4. **Bounded gateway overhead:** Mean `invaris_overhead_ms / total_elapsed_ms` $\le 15\%$ across all Treatment verification runs.

### **REVISE** (Targeted Fix Needed Before Release)
Triggered if GO is not met AND STOP is not triggered — for example:
- Intermediate false-rejection rate $> 20\%$ (e.g., noisy Gate 2 mutation operators or over-strict diff branch coverage on defensive branches), OR
- End-to-end billed token savings fall between $-15\%$ and $+20\%$ (e.g., follow-up query volume or baseline `pytest -q` already compact on small repos), OR
- `invaris_overhead_ms` exceeds $15\%$ of verification time.

Action: diagnose the single largest contributor from the telemetry ledger, implement a scoped fix, and request approval before re-running.

### **STOP** (Pivot or Narrow Target Scope)
Triggered if **any** of the following occurs:
1. Treatment suffers $\ge 2$ **more** escaped bugs than Baseline.
2. Treatment increases **both** total end-to-end billed tokens/USD by $> 25\%$ **and** median wall-clock time by $> 35\%$ with zero escaped-bug improvement.
3. $\ge 3/9$ Treatment runs terminate in unrecoverable `INCONCLUSIVE` or Invaris tool/harness errors that do not occur in Baseline.

---

## 7. Execution Plan, Itemized Cost Estimate & Hard USD Cap

### Staged Execution (Dry-Run Gate Before Full 18-Run Launch)
1. **Stage 0 — Synthetic / 1-Task Dry-Run (2 runs: `m4_pluggy_01` Baseline + Treatment):** verifies workspace isolation, `.venv` editable install, `AGENTS.md`/MCP hookup, hidden-test evaluator, and `lor session inspect` token/cost extraction. Abort before launching Tasks 2–9 if any harness/telemetry defect appears.
2. **Stage 1 — Remaining 8 Paired Tasks (16 runs):** executed in alternating arm order (`B->T`, `T->B`), checking cumulative USD spend before each pair.
3. **Stage 2 — Blind Evaluation & Report:** run hidden acceptance tests on all 18 patches, audit any Treatment false rejections, compute the 5-dimension table + GO/REVISE/STOP verdict, and commit `docs/v1/m4-results.md`.

### Itemized Cost Estimate (Based on Pinned Frontier Coding Model Pricing)

Assumptions grounded in observed multi-turn coding subagent runs in Lor (with prompt caching enabled; ~8–12 turns/run, ~40K–90K cached input reads, ~6K–12K uncached input, ~3K–6K output tokens per run at ~$3/M input, ~$0.30/M cache read, ~$15/M output — e.g., Claude Sonnet 4.5/4.6 or Gemini 2.5/4 Pro class):

| Line Item | Runs | Est. Tokens / Run (Uncached In / Cache Read / Out) | Est. USD / Run | Subtotal (Low–High) |
|---|---|---|---|---|
| Stage 0 Dry-Run (`m4_pluggy_01`, B + T) | 2 | 10K / 50K / 4K | $0.11 – $0.35 | $0.22 – $0.70 |
| `pytest-dev/pluggy` remaining (2 tasks × 2 arms) | 4 | 10K / 60K / 4K | $0.12 – $0.38 | $0.48 – $1.52 |
| `pypa/packaging` (3 tasks × 2 arms) | 6 | 12K / 75K / 5K | $0.15 – $0.48 | $0.90 – $2.88 |
| `pallets/click` (3 tasks × 2 arms) | 6 | 14K / 90K / 5K | $0.17 – $0.55 | $1.02 – $3.30 |
| Orchestrator + final evaluation / report (main session) | — | — | — | $0.40 – $1.10 |
| **Total Expected (18 paired runs)** | **18** | — | **$0.15 – $0.47** | **$3.02 – $9.50** |

### Proposed Hard Budget Cap & Stop Guardrails
- **Proposed Hard USD Cap:** **$15.00 USD** total across all 18 paired runs + orchestration.
- **Automated Circuit Breaker:** Before launching each new task pair, the orchestrator sums actual billed USD from `lor session inspect` across all completed M4 sessions; if cumulative spend $\ge \$13.50$ (leaving $\$1.50$ headroom), execution halts cleanly and reports partial results rather than risking an overrun.
- **Zero hidden spend:** No retries of failed runs, no extra reviewer subagents, and no model-assisted patch repair. Every subagent session ID and exact billed cost is reported in `docs/v1/m4-results.md`.
