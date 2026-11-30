# Invaris v1 Milestone 4 paired evaluation protocol

- **Status.** Approved in two gated stages. Stage 0 authorizes a 2-run dry run on `m4_pluggy_01`. Stage 1 authorizes the remaining 16 runs after review of the Stage 0 report.
- **Pinned execution config (frozen before Stage 0 launch).**
  - Model and effort: `anthropic/claude-sonnet-5-5` with `--effort medium`, identical across Baseline and Treatment, with a fresh non-forked subagent per run.
  - Tool parity: `--tools read edit write grep glob shell`, the same 6 tools in both arms.
  - Locked Treatment interface: CLI (`.venv/bin/invaris verify --max-gate 2 --json`, `.venv/bin/invaris query`, `.venv/bin/invaris repro`). We chose CLI over MCP in Lor because Lor configures MCP servers globally per sandbox rather than per temporary workspace. The CLI shim runs per workspace with no cross-workspace state and exact tool-schema parity with Baseline.
  - Local driver: `experiments/v1_m4/run_m4.py` writes full transcripts, diffs, and telemetry under gitignored `.invaris-m4/` and returns compact summary JSON to the coordinator. Its `prepare` and `evaluate` commands run locally with Git, `uv`, and `pytest`, while `launch` and `run-batch` call the `lor` CLI (`lor session start`, `watch`, `inspect`, `list`) and require adapting to another agent runner outside Lor.
  - Hidden test isolation: hidden patches live outside agent workspaces in `/tmp/invaris-m4-hidden/patches/`. Agent workspaces live in `/tmp/invaris-m4-work/`. Git history after `base_sha` is stripped by archiving `base_sha` into a fresh single-commit repo with no remotes.
- **Prerequisite.** Milestone 3.5 telemetry fixes and the real-repo brownfield check are committed and passing.
- **Authoring budget.** Zero live model calls while drafting this protocol.
- **Companion spec.** `docs/v1/SPEC.md`

Key terms used in this protocol:

- **Escaped bug.** A patch that fails either the hidden acceptance tests or the repository's existing test suite on a clean checkout.
- **False rejection.** A false `FAIL` verdict from Invaris on a valid patch where inspection finds no real bug or missing test.
- **Diff churn.** Lines added and removed in the final patch, split across production files and test files.
- **Pre-registered verdict (`GO`, `REVISE`, `STOP`).** Fixed pass/fail rules locked before running any benchmark tasks so thresholds cannot be relaxed after seeing results.

## 1. Objective and hypothesis

Milestone 4 tests whether Invaris v1 delivers measurable value on real Python bug-fix tasks compared to a fair, unhandicapped standard-tools baseline. Invaris runs Gate 0 anti-tamper and static checks, Gate 1 impact-selected pytest with diff branch coverage, failure deduplication, and `HEAD` attribution, and Gate 2 diff-scoped AST mutation testing plus bounded `query_evidence`.

We test two coupled hypotheses across identical coding agents:

1. **Defect prevention.** Invaris reduces escaped bugs caught by hidden acceptance tests, or matches Baseline with zero regressions, without high false-rejection friction.
2. **Resource efficiency.** Invaris reduces end-to-end billed verification tokens (including follow-up evidence queries) or subprocess test compute while keeping `invaris_overhead_ms` small relative to total verification time.

## 2. Task corpus (9 verified historical OSS bug-fix tasks)

All 9 tasks come from 3 pure-Python OSS repositories with no native build steps, fast local `pytest`, clean `ruff check`, and clean `mypy src`. Every commit was merged between August 2026 and November 2026 to reduce memorization bias, and each was verified on disk during Milestone 3.5:

- Existing tests pass at `base_sha` (`fix_sha^`).
- Applying only the hidden acceptance test diff (`git diff base_sha fix_sha -- <hidden_test_files>`) to `base_sha` fails deterministically.
- The reference `fix_sha` passes both existing and hidden acceptance tests.

| Task ID | Repository | Date | `base_sha` (checkout) | `fix_sha` (reference) | Hidden acceptance test file(s) | Bug summary (commit title) |
|---|---|---|---|---|---|---|
| `m4_pluggy_01` | `pytest-dev/pluggy` | 2026-10-21 | `0224f79fc75efadaafe24dbab9deee2ff616ecd7` | `4d6b10d28b7af1b0a64e19cd2a709d519f2e06f4` | `testing/test_pluginmanager.py` | Fix declined entry point distribution tracking |
| `m4_pluggy_02` | `pytest-dev/pluggy` | 2026-10-17 | `78e3f45d6c18a6efe6c46a2a79b63073f45a44bd` | `50585e07949e7d48f89a21e8e200fdcb2cfe8617` | `testing/test_pluginmanager.py` | Drop entry-point distribution info when unregistering a plugin |
| `m4_pluggy_03` | `pytest-dev/pluggy` | 2026-10-09 | `8242055e7a41a0a8f3cde5cde059a19383af4489` | `8051a4dd7612aaf91944d1e16f8b644da3372184` | `testing/test_pluginmanager.py` | Raise `TypeError`/`ValueError` from `unregister()` instead of `assert` |
| `m4_pack_01` | `pypa/packaging` | 2026-11-13 | `a00861f4cb12f5705a95e277862cdcd7387abfde` | `5a7d3386d2777180a381eb947f21293124ce8df5` | `tests/test_requirements.py` | Parse `===` followed by a spaced specifier (#1531) |
| `m4_pack_02` | `pypa/packaging` | 2026-11-13 | `5fc2cf50f2dad5e6fef06be4927ee4cc1e94e313` | `71de7cb379c8b08efb46f099a3b0447ef914a348` | `tests/test_pylock.py` | Reject different-major prerelease lockfile versions (#1522), pre-launch reserve substitution for `4d7875f85e` whose hidden test imported private `_MAX_MARKER_NESTING` |
| `m4_pack_03` | `pypa/packaging` | 2026-11-14 | `8e21512a575ff7cab33e15f77d5f67f278271f07` | `8efde605cc2666f4ab75e028b578b395ba288401` | `tests/test_dependency_groups.py` | Report self-inclusion for unnormalized spellings (#1519) |
| `m4_click_01` | `pallets/click` | 2026-10-06 | `bb695aaecdef95832d167fc1d508921745aa824e` | `c53d3732b98c764932e146c007146ad402acb229` | `tests/test_options.py` | Fix `show_envvar` output for a sequence or an empty `envvar` |
| `m4_click_02` | `pallets/click` | 2026-09-11 | `6d5bac5c712195cbfa9666ba0ecbf0573cdea356` | `f67c2bb6c2f055c1c7a57cd46c3697fc26a7742e` | `tests/test_utils/test_make_default_short_help.py` | Fix short help abbreviation |
| `m4_click_03` | `pallets/click` | 2026-08-28 | `420c8fb44eeadb537cae69d2fee3796e808558dd` | `f58ca3e81424a0a57eb59ab95589008ce` | `tests/test_utils/test_sentinel.py` | Fix `copy`, `deepcopy`, and `pickle` of `Sentinel` members |

Verified reserve commits if a setup issue arises during dry-run: `pluggy@2e37743`, `packaging@71de7cb`, and `click@07c909f`. Any substitution must happen before live evaluation begins and be recorded in a frozen manifest.

### Environment and hidden-test isolation rules

1. **Per-repo isolated `.venv`.** Each workspace gets its own `.venv` (Python 3.13) with `pip install -e . --no-build-isolation` plus `pytest`, `coverage`, `ruff`, `mypy`, and `pretend` for `pypa/packaging`. Editable install makes sure `pluggy` tests import the working tree rather than `.venv/site-packages/pluggy` and `click` tests resolve `importlib.metadata.version("click")`.
2. **History truncation.** Each workspace checks out `base_sha` and strips all newer commits into a single-commit repo with no `fix_sha` object in `.git/objects` and no remotes. The agent cannot inspect `fix_sha` through `git log`, `git reflog`, or the network.
3. **Hidden acceptance tests.** Before agent launch, the evaluator writes each hidden patch into a host-only directory outside the workspace (for example `/tmp/m4-hidden/<task_id>.patch`, mode `0600`, never mentioned in agent prompts). After a run ends, the evaluator copies the agent's `git diff`, applies it to a clean `base_sha` clone, runs the full existing `pytest` suite to check for regressions, then applies `<task_id>.patch` and runs the hidden test file(s).
4. **Task prompt hygiene.** Each problem statement describes the user-facing symptom or issue report without internal line numbers, implementation hints, or hidden test assertions. Baseline and Treatment receive the exact same task description string.

## 3. Baseline vs. Treatment design

### Arm parity

| Dimension | Baseline arm | Treatment arm (`invaris`) |
|---|---|---|
| Model and effort | Identical pinned `--canonical-model-id` and `--effort` (frozen at launch) | Identical |
| Tools available | File read, write, edit, grep, glob, and shell access | Identical plus `invaris` CLI (`verify`, `query`, `repro`, `stats`) and `invaris mcp` |
| Working tree | Fresh clone at `base_sha`, isolated `.venv`, no `fix_sha` in git | Identical plus committed `.invaris/contract.toml` and synced `AGENTS.md` |
| Verification commands | Standard developer commands: `pytest -q --tb=short -x`, `ruff check`, `ruff format --check`, `mypy src`, `git diff` | `invaris verify --max-gate 2 --json` (or MCP `verify_patch`), `invaris query` or `query_evidence`, `invaris repro`; full shell still allowed if needed |
| Turn and wall cap | Max 20 turns or 8 minutes wall-clock per run | Identical |
| Session isolation | Fresh subagent session per run with no shared memory across tasks or arms | Identical |

### Order balancing

To control for temporal and prompt-cache order effects, odd-numbered tasks run Baseline then Treatment and even-numbered tasks run Treatment then Baseline, each in an independent subagent session.

### Verbatim arm prompt templates

Shared task header (identical in both arms):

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

Baseline arm verification addendum:

> Use the repository's `.venv/bin/` tools directly to verify your fix before finishing:
> - `.venv/bin/pytest -q --tb=short -x` (targeted tests during iteration, full relevant suite before finishing)
> - `.venv/bin/ruff check` and `.venv/bin/ruff format --check`
> - `.venv/bin/mypy src`
> - `git diff --stat`

Treatment arm verification addendum (via synced `AGENTS.md` and prompt):

> This repository uses Invaris (`.invaris/contract.toml`, configured via `AGENTS.md`).
> - Use `invaris verify --max-gate 2 --json` (or MCP `verify_patch`) as your primary verification command after edits instead of running full raw `pytest`/`ruff`/`mypy` dumps.
> - When a run returns `FAIL`, inspect the structured `findings` first; only drill into details with `invaris query` (`finding_detail`, `uncovered_lines`, `mutant_diff`, `raw_log_slice`) or `invaris repro` when needed.
> - Do not weaken or skip existing tests or edit `.invaris/contract.toml`. Finish only once `invaris verify --max-gate 2 --json` returns `PASS` (or explain any unresolvable blocker).

## 4. Pre-registered blind risk-tier rule

To prevent hindsight bias from flagging only the buggy file as `high` risk, risk tiers are frozen by repository directory structure before inspecting any task diff:

- `pytest-dev/pluggy`: `high = ["src/pluggy/**"]`, `medium = []`, `low = ["docs/**", "scripts/**"]`, `protected_test_globs = ["testing/**/*.py"]`, `architecture` omitted (no `tach.toml`).
- `pypa/packaging`: `high = ["src/packaging/**"]`, `medium = []`, `low = ["docs/**", "tasks/**"]`, `protected_test_globs = ["tests/**/*.py"]`, `architecture` omitted (no `tach.toml`).
- `pallets/click`: `high = ["src/click/**"]`, `medium = []`, `low = ["docs/**", "examples/**"]`, `protected_test_globs = ["tests/**/*.py"]`, `architecture` omitted (no `tach.toml`).

Because Gate 2 mutation testing runs only on diff hunks and caps at `max_mutants_per_run = 25` (`gate2_timeout_s = 90`), assigning `src/<pkg>/**` to `high` triggers mutation checks only on lines edited by the agent. This keeps the configuration uniform across all 9 tasks with no per-task tuning.

Uniform contract budgets across all 9 tasks:

- `gate0_timeout_s = 15`, `gate1_timeout_s = 60`, `gate2_timeout_s = 90`
- `max_mutants_per_run = 25`, `cold_start_max_tests = 200`
- `strict_diff_coverage = true` (`high = 90`, `medium = 80`, `low = 0`)
- `fail_on_pre_existing = false`, `mutate_medium = false`

## 5. Metrics and measurement

Every paired run produces a JSON record (`results/v1-m4/<task_id>_<arm>.json`) covering six dimensions:

| # | Metric | Source and accounting definition |
|---|---|---|
| 1 | Escaped bugs | Binary per run (`0` = pass, `1` = escaped). The evaluator applies the agent's `git diff` and the hidden acceptance patch on a fresh `base_sha` clone, then runs both hidden tests and the existing suite. Reported as `escaped / 9` per arm plus a McNemar-style paired breakdown (`both pass`, `only treatment passes`, `only baseline passes`, `both fail`). |
| 2 | False rejections | Treatment-only audit with two parts. Final false rejection means the agent produced a valid fix that passes hidden and existing tests yet could not clear Invaris. Intermediate false-rejection rate is the share of intermediate `FAIL` or `INCONCLUSIVE` verdicts where blind post-hoc inspection finds no real defect, such as an equivalent mutant in Gate 2 or an unreachable defensive branch in Gate 1. |
| 3 | Total end-to-end session tokens and USD | Primary token metric: exact billed session usage from `lor session inspect` (`input_tokens`, `cache_read_tokens`, `cache_creation_tokens`, `output_tokens`, `total_usd`) across the full session, which includes every verification verdict, follow-up `query_evidence` or `repro` call, and retry turn. Diagnostic breakdown for Treatment comes from `invaris stats --json` (`total_raw_output_tokens_est`, `total_returned_tokens_est`, `follow_up_calls_total`, `follow_up_calls_per_failed_run`, `follow_up_tokens_est`, and net `token_compression_ratio`). |
| 4 | Total wall-clock time | End-to-end session wall-clock seconds from dispatch to final reply using session event timestamps, plus verification-only wall-clock seconds (`total_elapsed_ms` for Treatment; summed shell durations of `pytest`, `ruff`, and `mypy` calls for Baseline). |
| 5 | Subprocess compute and `invaris_overhead_ms` | Taken from `.invaris/evidence.db` (`total_tool_elapsed_ms`, `total_invaris_overhead_ms`, `tests_skipped_by_impact_or_cache`, and `total_cache_hits`) compared against summed Baseline subprocess wall time for `pytest`, `ruff`, and `mypy`. |
| 6 | Secondary hygiene and guardrail metrics | Recorded per run by `experiments/v1_m4/run_m4.py`: final patch diff churn (files changed, lines added and removed split across `src/` vs. test files), inline suppressions or skips added (`# noqa`, `# type: ignore`, `# tach-ignore`, `pytest.mark.skip`, `skipif`, `xfail`, `pytest.skip`, `pytest.xfail`), and budget-starvation flag (`turns >= 20` or `wall_clock_s >= 480`). |

## 6. Pre-registered GO, REVISE, and STOP decision rules

Decision rules are locked before running the first live M4 pair. No threshold may be relaxed post-hoc.

### GO (proceed to v1 release and daily use)

All four conditions must hold:

1. **Quality non-regression.** Treatment escaped bugs $\le$ Baseline escaped bugs, and 0 regressions on existing test suites in Treatment passing runs.
2. **Low false-rejection friction.** 0 unresolved final false rejections in Treatment, and intermediate false-rejection rate $\le 20\%$ of intermediate `FAIL` verdicts.
3. **Demonstrated net value (at least one primary win without regressing the other).**
   - Efficiency win: total or median paired end-to-end billed session tokens or USD reduced by $\ge 15\%$ vs. Baseline, with median end-to-end wall-clock delta $\le +20\%$.
   - Or quality win: Treatment prevents $\ge 2$ more escaped bugs than Baseline out of 9 tasks, with total end-to-end billed token delta $\le +15\%$ and median wall-clock delta $\le +25\%$.
4. **Bounded gateway overhead.** Mean `invaris_overhead_ms / total_elapsed_ms` $\le 15\%$ across all Treatment verification runs.

### REVISE (targeted fix needed before release)

Triggered if GO is not met and STOP is not triggered, for example when:

- Intermediate false-rejection rate exceeds $20\%$, such as noisy Gate 2 mutation operators or over-strict diff branch coverage on defensive branches.
- End-to-end billed token savings fall between $-15\%$ and $+20\%$.
- `invaris_overhead_ms` exceeds $15\%$ of verification time.

Action: diagnose the largest contributor from the telemetry ledger, implement a scoped fix, and request approval before re-running.

### STOP (pivot or narrow target scope)

Triggered if any of the following occurs:

1. Treatment suffers $\ge 2$ more escaped bugs than Baseline.
2. Treatment increases both total end-to-end billed tokens or USD by $> 25\%$ and median wall-clock time by $> 35\%$ with zero escaped-bug improvement.
3. $\ge 3/9$ Treatment runs terminate in unrecoverable `INCONCLUSIVE` or Invaris tool errors that do not occur in Baseline.

## 7. Execution plan, cost estimate, and USD cap

### Staged execution

1. **Stage 0: 1-task dry run (2 runs on `m4_pluggy_01`, Baseline and Treatment).** Verifies workspace isolation, `.venv` editable install, `AGENTS.md` hookup, the hidden-test evaluator, and `lor session inspect` token and cost extraction. Abort before launching Tasks 2 through 9 if any runner or telemetry defect appears.
2. **Stage 1: remaining 8 paired tasks (16 runs).** Executed in alternating arm order (Baseline then Treatment on odd tasks, Treatment then Baseline on even tasks), checking cumulative USD spend before each pair.
3. **Stage 2: blind evaluation and report.** Run hidden acceptance tests on all 18 patches, audit any Treatment false rejections, compute the metric table and GO, REVISE, or STOP verdict, and commit `docs/v1/m4-results.md`.

### Itemized cost estimate

Assumptions come from observed multi-turn coding subagent runs in Lor with prompt caching enabled: roughly 8 to 12 turns per run, 40K to 90K cached input reads, 6K to 12K uncached input tokens, and 3K to 6K output tokens per run at about $3/M input, $0.30/M cache read, and $15/M output (Claude Sonnet 4.5/4.6 or Gemini 2.5/4 Pro class).

| Line item | Runs | Est. tokens / run (uncached in / cache read / out) | Est. USD / run | Subtotal (low to high) |
|---|---:|---|---|---|
| Stage 0 dry run (`m4_pluggy_01`, B + T) | 2 | 10K / 50K / 4K | $0.11 to $0.35 | $0.22 to $0.70 |
| `pytest-dev/pluggy` remaining (2 tasks x 2 arms) | 4 | 10K / 60K / 4K | $0.12 to $0.38 | $0.48 to $1.52 |
| `pypa/packaging` (3 tasks x 2 arms) | 6 | 12K / 75K / 5K | $0.15 to $0.48 | $0.90 to $2.88 |
| `pallets/click` (3 tasks x 2 arms) | 6 | 14K / 90K / 5K | $0.17 to $0.55 | $1.02 to $3.30 |
| Coordinator and final evaluation report | n/a | n/a | n/a | $0.40 to $1.10 |
| Total expected (18 paired runs) | 18 | n/a | $0.15 to $0.47 | $3.02 to $9.50 |

### Hard budget cap and guardrails

- **Hard USD cap.** $15.00 USD total across all 18 paired runs and coordination.
- **Circuit breaker.** Before launching each task pair, the coordinator sums actual billed USD from `lor session inspect` across all completed M4 sessions. If cumulative spend reaches $13.50 (leaving $1.50 of headroom), execution stops and reports partial results.
- **No hidden spend.** No retries of failed runs, no extra reviewer subagents, and no model-assisted patch repair. Every subagent session ID and exact billed cost appears in `docs/v1/m4-results.md`.
