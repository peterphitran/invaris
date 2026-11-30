# Invaris v1.1 Milestone 5 paired evaluation protocol

- **Status.** Frozen for two gated stages. Stage 0 authorizes a 2-run dry run on `m5_starlette_01` (Baseline and Treatment). Stage 1 authorizes the remaining 20 runs (10 tasks) after review of the Stage 0 report.
- **Pinned execution config (frozen before Stage 0 launch).**
  - Model and effort: `anthropic/claude-sonnet-5-5` with `--effort medium`, identical across Baseline and Treatment, with a fresh non-forked subagent per run.
  - Tool parity: `--tools read edit write grep glob shell`, the same 6 tools in both arms.
  - Locked Treatment interface: workspace-scoped CLI (`.venv/bin/invaris verify --max-gate 2 --json`, `.venv/bin/invaris query`, `.venv/bin/invaris repro`) running Invaris v1.1.0 defaults (`new_test_base_probe = "advisory"`, `max_workers = 4`, `strict_diff_coverage = true`, `fail_on_pre_existing = false`).
  - Turn and wall-clock cap: max **30 turns** or **10 minutes (600 s)** per run (raised from M4's 20 turns / 8 minutes to accommodate multi-file stateful changes).
  - Local driver: `experiments/v1_m5/run_m5.py` stores full transcripts, patches, and telemetry under gitignored `.invaris-m5/` and emits compact summary JSON. Its `prepare`, `evaluate`, and `summarize` commands run locally with Git, `uv`, and `pytest`; `launch` and `run-batch` call the `lor` CLI (`lor session start`, `watch`, `inspect`, `list`) and require adapting to another runner outside Lor.
  - Hidden test isolation: hidden patches live strictly outside agent workspaces in `/tmp/invaris-m5-hidden/patches/` (mode `0600`). Agent workspaces live in `/tmp/invaris-m5-work/`. Git history after `base_sha` is stripped by archiving `base_sha` into a single-commit repo with no remotes and no `fix_sha` object.
- **Prerequisite.** Hardened Invaris v1.1.0 (`base_probe`, startup `sitecustomize.py` editable-install isolation, direct SQLite coverage context extraction, parallel Gate 2) and all 3 live editable-install repo smoke tests are passing.
- **Authoring budget.** Zero live benchmark subagent calls while curating M5.0.
- **Companion docs.** `docs/v1/SPEC.md`, `docs/v1/m4-protocol.md`, `docs/v1/m4-1-results.md`

Key terms used in this protocol:

- **V4V (verified on disk before launch).** Each task commit was checked on disk to confirm that existing tests pass at `base_sha`, applying the hidden tests to `base_sha` fails, and the upstream `fix_sha` passes both existing and hidden tests.
- **Tautological tests (`base_probe`).** New or modified tests that still pass even when run against untouched `HEAD` (without the agent's production code fix).
- **False rejection.** A false `FAIL` verdict from Invaris on a valid patch where inspection finds no real bug or missing test.
- **Brownfield repository.** An existing repository that already contains pre-existing lint or type errors on untouched code before the agent edits anything.

## 1. Objective and hypotheses

Milestone 4.1 established that Invaris v1 cuts end-to-end billed cost (-17.64% USD) and median wall-clock time (-25.85%) on single-file bug-fix tasks across `pluggy`, `packaging`, and `click`, while tying hidden acceptance at 9/9. Milestone 5 raises task difficulty to multi-file stateful changes (2 to 5 production files, 27 to 86 production lines) across larger pure-Python repositories (`werkzeug`, `starlette`, `attrs`) and evaluates Invaris v1.1.0's two new capabilities: the Gate 1 new-test fail-on-base probe (`new_test_base_probe = "advisory"`) and parallel Gate 2 mutation testing (`max_workers = 4`).

We test three coupled hypotheses:

1. **Defect prevention on harder multi-file patches.** Treatment prevents escaped bugs on hidden multi-file acceptance tests, or matches Baseline with zero existing-suite regressions, with low false-rejection friction.
2. **Test discrimination (tautological-test reduction).** Running Invaris v1.1.0's `base_probe` offline against final Baseline and Treatment patches shows a lower or equal tautological-test rate in Treatment without blocking valid PRs.
3. **Resource efficiency under parallel Gate 2.** Treatment reduces end-to-end billed USD/tokens or subprocess verification compute while keeping weighted `invaris_overhead_ms / total_elapsed_ms` within 15%.

## 2. Task corpus (11 V4V-verified multi-file OSS tasks)

All 11 tasks come from 3 stateful pure-Python OSS repositories (`pallets/werkzeug`, `Kludex/starlette`, `python-attrs/attrs`) selected using blind structural filters with zero coding-agent runs:

1. **Multi-file scope:** $\ge 2$ production `.py` files modified and 25 to 150 production lines changed (additions plus deletions, excluding docs, changelogs, version files, and tests).
2. **Public-API hidden tests:** $\ge 3$ distinct behavioral assertions or edge cases using public APIs only (zero private helper imports).
3. **On-disk V4V verification:** At `base_sha` (`fix_sha^1`), the full existing `pytest` suite passes (`rc=0`); applying the hidden test patch to `base_sha` fails deterministically (`rc!=0`); at `fix_sha`, both the hidden test files and full suite pass (`rc=0`).
4. **Commit recency transparency:** 8 of 11 tasks were merged in 2026 (5 between Aug and Nov 2026). `python-attrs/attrs` had only one qualifying multi-file public-API commit between Aug and Nov 2026 (`4b5b295bb8`, 2026-08-01), so `m5_attrs_02` and `m5_attrs_03` use the next two most recent qualifying commits (Aug 2024).

| # | Task ID | Repository | Date | `base_sha` | `fix_sha` | Prod files / lines | Hidden tests / checks | V4V | Summary |
|---:|---|---|---|---|---|---:|---:|---|---|
| 1 | `m5_werkzeug_01` | `pallets/werkzeug` | 2026-11-05 | `2adaad1ab6` | `5f11cd39b4` | 2 / 40 | 7 files / 18 asserts | PASS | Move `TestResponse.text` property to `Response` (#3341) |
| 2 | `m5_werkzeug_02` | `pallets/werkzeug` | 2026-10-13 | `0819a2a9b2` | `456407ae42` | 3 / 40 | 2 files / 3+ checks | PASS | Encode IRIs on `Response.location`/`content_location` and deprecate raw-header IRI correction (#3327) |
| 3 | `m5_werkzeug_03` | `pallets/werkzeug` | 2026-09-13 | `a33190bffb` | `f97c305673` | 2 / 86 | 1 file / 8 asserts | PASS | Make `Request.user_agent` a `str` subclass and deprecate `UserAgent` attributes (#3273) |
| 4 | `m5_werkzeug_04` | `pallets/werkzeug` | 2026-02-06 | `b43ad6ec86` | `bf7529e626` | 3 / 46 | 1 file / 6 tests | PASS | Raise `DuplicateRuleError` on duplicate URL rules in `Map` (#3038) |
| 5 | `m5_starlette_01` | `Kludex/starlette` | 2026-10-04 | `04741d073f` | `c67ca4eeef` | 4 / 27 | 4 files / 14 asserts | PASS | Add HTTP 103 Early Hints support across `Request`, `HTTPEndpoint`, `BaseHTTPMiddleware`, and `GZipMiddleware` (#3435) |
| 6 | `m5_starlette_02` | `Kludex/starlette` | 2026-08-26 | `6ad24bb780` | `49e22755cd` | 5 / 76 | 4 files / 21 asserts | PASS | Reject malformed `Host` authorities consistently across `URL`, `HTTPSRedirectMiddleware`, `TrustedHostMiddleware`, and `Host` routing (#3472) |
| 7 | `m5_starlette_03` | `Kludex/starlette` | 2026-06-12 | `45e51dcf99` | `dba1c4babc` | 2 / 33 | 1 file / 15 asserts | PASS | Enforce `max_fields` and `max_part_size` in URL-encoded `FormParser` (#3329) |
| 8 | `m5_starlette_04` | `Kludex/starlette` | 2026-03-01 | `fb49d243e2` | `4647e532bb` | 2 / 63 | 1 file / 14 asserts | PASS | Track session access (`Vary: Cookie`) and modification (`Set-Cookie`) in `SessionMiddleware` (#3166) |
| 9 | `m5_attrs_01` | `python-attrs/attrs` | 2026-08-01 | `d3a98cf05a` | `4b5b295bb8` | 4 / 80 | 1 file / 21 asserts | PASS | Support single-yield generator functions in `on_setattr` hooks (#1592) |
| 10 | `m5_attrs_02` | `python-attrs/attrs` | 2024-08-06 | `53e632c521` | `6fda0a4e08` | 2 / 43 | 2 files / 8 asserts | PASS | Make `Converter` callable as an adapter and fix `converters.pipe` / `setters.convert` (#1328) |
| 11 | `m5_attrs_03` | `python-attrs/attrs` | 2024-08-03 | `dbb25ce347` | `bde3f58cfe` | 3 / 50 | 5 files / 4 deprecations + hash checks | PASS | Deprecate `hash` argument in favor of `unsafe_hash` across `attr.s`, `make_class`, and validators (#1323) |

Verified V4V reserve commit if a setup issue appears in Stage 0: `pallets/werkzeug@811b9e511e` (2026-04-23, `If-Range` discards weak ETags, 2 prod files / 27 lines, 4 assertions, V4V PASS).

### Environment and isolation rules

1. **Per-workspace isolated `.venv` in editable mode.** Each workspace gets its own Python 3.13 `.venv` with `uv pip install --no-deps -e .` plus declared repo test/dev dependencies (`anyio==4.9.0` for Starlette commits predating AnyIO 4.12's `BlockingPortal` deprecation; `httpx==0.28.1` for `m5_starlette_04` before `httpx2[zstd]`; `ruff==0.14.14` for 2026 commits and `ruff==0.5.7` for 2024 `attrs` commits). For `attrs` (which uses `hatch-vcs`), `prepare` adds a synthetic `base_sha` tag (`26.1.0` / `24.1.0`) before editable installation so `importlib.metadata` resolves a valid 3-part version string without leaking post-`base_sha` commits.
2. **History stripping and hidden patches.** `prepare` exports `base_sha` via `git archive` into a fresh single-commit repo with no remotes and verifies `git cat-file -e <fix_sha>^{commit}` fails. Hidden patches live in `/tmp/invaris-m5-hidden/patches/<task_id>.patch` (mode `0600`) and are never referenced in prompts.
3. **Symmetric formatting config.** The two 2024 `attrs` tasks (`m5_attrs_02`, `m5_attrs_03`) predate `attrs`'s switch from `black` to `ruff format`; both arms omit `ruff format --check` on those two tasks while keeping `ruff check` and `mypy` identical.
4. **Prompt hygiene.** Every problem statement in `experiments/v1_m5/run_m5.py` specifies all public requirements exercised by the hidden tests without citing internal file paths, private helper names, or hidden test assertions.

## 3. Live real-repo `v1.1.0` editable-install smoke tests

Before freezing this protocol, we ran `invaris init` and `invaris verify --max-gate 2 --json` (`new_test_base_probe = "advisory"`, `max_workers = 4`) on throwaway editable-installed clones of 1 real M5 task per repo:

| Repo / Task | (a) Reference fix + test | Direct `base_probe` wall time | Parallel Gate 2 (`max_workers=4`) | (b) Covered prod edit + tautological dummy test | Overhead % (`[a]` / `[b]`) |
|---|---|---:|---|---|---:|
| `pallets/werkzeug` (`m5_werkzeug_01`) | `PASS` (`base_probe: pass (111)`, 100% diff cov, 0 `INCONCLUSIVE`) | 877 ms (713 ms tool) | `PASS` (2 killed, 0 survived, 3.53 s) | `PASS` + `base_probe: advisory_gap (1)` | 15.21% / 5.55% |
| `Kludex/starlette` (`m5_starlette_01`) | `PASS` (`base_probe: pass (14)`, 100% diff cov, 0 `INCONCLUSIVE`) | 1,037 ms (990 ms tool) | `PASS` (17 killed, 0 survived, 2 timeout, 17.65 s) | `PASS` + `base_probe: advisory_gap (1)` | 8.51% / 5.90% |
| `python-attrs/attrs` (`m5_attrs_01`) | G0+G1 `PASS` (`base_probe: pass (11)`, 100% diff cov, 0 `INCONCLUSIVE`); G2 `FAIL` (2 real surviving mutants) | 800 ms (761 ms tool) | 7 killed, 2 survived, 11.83 s | `PASS` + `base_probe: advisory_gap (1)` | 10.30% / 6.54% |

Brownfield bugs discovered and fixed during M5.0 smoke testing (with regression tests in `tests/test_v1_base_probe.py`):

1. **`coverage json --show-contexts` timeout on large context tables.** On `attrs` (1,404 tests with per-test coverage contexts), `coverage json --show-contexts` took 55.4 s, tripped the 15 s export timeout, and was silently ignored as 0% diff coverage. `src/invaris/adapters/pytest_cov.py` now runs `coverage json` without `--show-contexts` (0.27 s, 205x faster), extracts per-test contexts directly from `.coverage` via stdlib `sqlite3`, and fails closed as `INCONCLUSIVE` on export errors or timeouts. This cut Gate 1 latency by 51% on `starlette` (22.57 s to 11.02 s) and 58% on `attrs` (23.91 s to 9.97 s).
2. **Duplicate Gate 0 version probes.** Gate 0 adapters now accept the cached `tool_version` from `funnel.py`, and `is_contract_newly_added()` runs once per verification instead of five times.
3. **String `testpaths` in `pyproject.toml`.** `_detect_test_globs()` in `src/invaris/contract.py` now handles string `testpaths = "tests"` (as used by `attrs`) as well as list form.

## 4. Arm parity, alternating order, and blind risk tiers

| Dimension | Baseline arm | Treatment arm (`invaris`) |
|---|---|---|
| Model and effort | `anthropic/claude-sonnet-5-5`, `--effort medium` | Identical |
| Tools | `read`, `edit`, `write`, `grep`, `glob`, `shell` | Identical (plus workspace `.venv/bin/invaris` shim) |
| Working tree | Fresh stripped `base_sha` clone + editable `.venv` | Identical plus committed `.invaris/contract.toml` and synced `AGENTS.md` |
| Order balancing | Odd tasks: Baseline then Treatment | Even tasks: Treatment then Baseline |
| Cap | 30 turns or 600 s wall clock | Identical |

Blind risk-tier rules frozen before Stage 0 (uniform across tasks in each repo, no per-task tuning):

- `pallets/werkzeug`: `high = ["src/werkzeug/**"]`, `medium = []`, `low = ["docs/**", "examples/**"]`, `protected_test_globs = ["tests/**/*.py"]`, `architecture` omitted.
- `Kludex/starlette`: `high = ["starlette/**"]`, `medium = []`, `low = ["docs/**", "scripts/**"]`, `protected_test_globs = ["tests/**/*.py"]`, `architecture` omitted.
- `python-attrs/attrs`: `high = ["src/attr/**"]`, `medium = []`, `low = ["docs/**", "changelog.d/**"]`, `protected_test_globs = ["tests/**/*.py"]`, `architecture` omitted.

Uniform contract budgets: `gate0_timeout_s = 15`, `gate1_timeout_s = 60`, `gate2_timeout_s = 90`, `max_mutants_per_run = 25`, `cold_start_max_tests = 200`, `strict_diff_coverage = true` (`high = 90`, `medium = 80`, `low = 0`), `fail_on_pre_existing = false`, `new_test_base_probe = "advisory"`, `max_workers = 4`.

## 5. Pre-registered metrics

Every paired run writes `.invaris-m5/evaluations/<task_id>.json` and rolls into `.invaris-m5/summary.json`:

| # | Metric | Definition |
|---:|---|---|
| 1 | Escaped bugs | Hidden acceptance test failure OR existing-suite regression on a clean `base_sha` clone with the agent's production diff applied. Reported per arm and as McNemar paired outcomes (`both_pass`, `only_treatment`, `only_baseline`, `both_fail`). |
| 2 | Offline tautological-test rate | Offline `probe_new_tests_on_base` executed symmetrically on BOTH Baseline and Treatment final working trees against `base_sha`. Measures share of runs whose added/modified tests fail to break on untouched `HEAD` (`tautological_new_tests` / probed runs). |
| 3 | Gate 0/1/2 catches & false rejections | Treatment catches by gate (`gate0`, `gate1`, `gate2`, plus `base_probe` advisory gaps). Final false rejections (valid hidden-passing fix blocked by Invaris) and intermediate false-rejection rate across intermediate `FAIL`s. |
| 4 | End-to-end billed USD and tokens | Exact billed session usage from `lor session inspect` (`billed_usd`, `input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `uncached_input_tokens`, `output_tokens`). |
| 5 | Wall-clock time & gateway overhead | End-to-end session seconds, verification-only time, `invaris_overhead_ms`, `tool_elapsed_ms`, `tests_skipped`, and `cache_hits` from `.invaris/evidence.db`. |
| 6 | Hygiene, adherence, and cap hits | Diff churn (prod vs. test files and lines), inline suppressions/skips added, adherence (`invaris verify` vs. raw `pytest`/`ruff`/`mypy`), follow-up `query`/`repro` calls and tokens, and cap hits (`turns >= 30` or `wall_clock_s >= 600`). |

## 6. Pre-registered GO, REVISE, and STOP decision rules

Locked before Stage 0 launch. No threshold may be relaxed post-hoc.

### GO

All four conditions must hold:

1. **Quality non-regression.** Treatment escaped bugs $\le$ Baseline escaped bugs, and 0 existing-suite regressions in Treatment passing runs.
2. **Low false-rejection friction.** 0 unresolved final false rejections in Treatment, and intermediate false-rejection rate $\le 20\%$ of intermediate `FAIL` verdicts.
3. **Demonstrated net value (at least one primary win without regressing the other).**
   - Efficiency win: total or median paired billed USD or tokens reduced by $\ge 15\%$ vs. Baseline, with median end-to-end wall-clock delta $\le +20\%$.
   - Or quality/discrimination win: Treatment prevents $\ge 2$ more escaped bugs than Baseline OR lowers the offline tautological-test rate by $\ge 20$ percentage points, with total billed USD delta $\le +15\%$ and median wall-clock delta $\le +25\%$.
4. **Bounded gateway overhead.** Weighted `invaris_overhead_ms / total_elapsed_ms` $\le 15\%$ across all Treatment verification runs.

### REVISE

Triggered when GO is not met and STOP is not triggered (for example, intermediate false rejections $> 20\%$, weighted overhead $> 15\%$, or billed USD delta between $-15\%$ and $+20\%$ without a quality or discrimination win).

### STOP

Triggered if any of the following occurs:

1. Treatment suffers $\ge 2$ more escaped bugs than Baseline.
2. Treatment increases both total billed USD by $> 25\%$ and median wall-clock time by $> 35\%$ with zero escaped-bug or tautological-test improvement.
3. $\ge 3/11$ Treatment runs end in unrecoverable `INCONCLUSIVE` or Invaris tool errors that do not occur in Baseline.

## 7. Staged execution, itemized cost estimate, and USD cap

Calibration basis: M4.1 paired actuals on `anthropic/claude-sonnet-5-5` (`--effort medium`) averaged $0.077/run ($0.084 Baseline, $0.069 Treatment) on single-file tasks. Multi-file stateful M5 tasks (2 to 5 prod files, larger repositories, up to 30 turns) are budgeted at ~2x to 4x M4.1 per run ($0.12 to $0.35/run expected).

| Stage / Line item | Runs | Est. USD / run | Est. subtotal (low to high) |
|---|---:|---|---|
| Stage 0 dry run (`m5_starlette_01`, Baseline + Treatment) | 2 | $0.12 to $0.38 | $0.24 to $0.76 |
| Stage 1 `pallets/werkzeug` (4 tasks x 2 arms) | 8 | $0.12 to $0.32 | $0.96 to $2.56 |
| Stage 1 `Kludex/starlette` remaining (3 tasks x 2 arms) | 6 | $0.14 to $0.38 | $0.84 to $2.28 |
| Stage 1 `python-attrs/attrs` (3 tasks x 2 arms) | 6 | $0.14 to $0.36 | $0.84 to $2.16 |
| Coordinator and final evaluation report | n/a | n/a | $0.40 to $1.00 |
| **Total expected (11 tasks, 22 paired runs)** | **22** | **$0.13 to $0.35** | **$3.28 to $8.76** |

- **Proposed hard USD cap:** **$15.00 USD** total across Stage 0, Stage 1, and coordination.
- **Automatic circuit breaker:** **$13.50 USD** cumulative subagent spend (`experiments/v1_m5/run_m5.py` checks actual billed USD from `lor session inspect` before every launch and halts with partial summary if cumulative spend reaches `$13.50`).
- **No hidden spend:** Zero retries of failed runs, zero extra reviewer subagents, and zero model-assisted patch repair.
