# Invaris v1.1 Milestone 5 paired evaluation results

- **Evaluated commits (`public-v1`).** `c778ff3` (`m5_starlette_01`, `m5_werkzeug_01`-`03`) and `c61351c` (`m5_werkzeug_04`, `m5_starlette_02`-`04`, `m5_attrs_01`-`03`, adding Gate 0 lazy `HEAD` static baseline attribution).
- **Pre-registered protocol.** [`docs/v1/m5-protocol.md`](m5-protocol.md) (11 V4V-verified multi-file OSS tasks across `pallets/werkzeug`, `Kludex/starlette`, and `python-attrs/attrs`; 22 paired runs; alternating arm order: Baseline then Treatment on odd tasks, Treatment then Baseline on even tasks).
- **Pinned model and effort.** `anthropic/claude-sonnet-5-5`, `--effort medium`, identical across Baseline and Treatment, fresh non-forked subagent per run.
- **Tool parity.** `--tools read edit write grep glob shell` (identical 6 tools in both arms).
- **Locked Treatment interface.** Workspace-scoped CLI (`.venv/bin/invaris verify --max-gate 2 --json`, `.venv/bin/invaris query`, `.venv/bin/invaris repro`) running Invaris v1.1.0 defaults (`new_test_base_probe = "advisory"`, `max_workers = 4`, `strict_diff_coverage = true`, `fail_on_pre_existing = false`), plus synced `AGENTS.md`.
- **Artifact isolation.** All transcripts, diffs, per-task evaluations, `state.json`, and `summary.json` live under gitignored `.invaris-m5/`. Hidden acceptance patches live outside agent workspaces with stripped single-commit base histories.
- **Budget guardrails.** `$13.50` circuit breaker / `$15.00` hard cap. Actual subagent spend across all 22 runs was **`$3.73777`** (`24.9%` of hard cap; circuit breaker not tripped).
- **Formal pre-registered verdict.** **`REVISE`** (mixed empirical finding: 0 STOP rules triggered, GO #2 and GO #4 passed, GO #1 and GO #3 did not pass).

## 1. Executive summary (`REVISE`, mixed empirical finding)

Milestone 5 scaled Invaris evaluation from M4.1's single-file bug-fix corpus (`pluggy`, `packaging`, `click`) to 11 multi-file stateful OSS changes (2 to 5 production files, 27 to 86 production lines) in `werkzeug`, `starlette`, and `attrs`. Under the pre-registered decision rules in [`docs/v1/m5-protocol.md`](m5-protocol.md) §6, M5 lands at **`REVISE`**: Invaris v1.1.0 validated cleanly as a reliable, low-overhead verification engine on larger brownfield repositories, **but did not deliver net cost, latency, or acceptance-rate wins over a strong Baseline on `claude-sonnet-5-5`**.

Key empirical findings (no post-hoc rule relaxation):

- **Baseline hit a 100% quality and discrimination ceiling on `claude-sonnet-5-5`.** Baseline passed **11/11** hidden acceptance tests (`0` escaped bugs, `0` existing-suite regressions, `11/11` static clean) and produced **0/11 (0.0%)** tautological test suites under the symmetric offline `base_probe`. Treatment also produced **0/11 (0.0%)** tautological test suites, `0` existing-suite regressions, and `11/11` static clean, leaving no headroom on this model/corpus for an escaped-bug or tautological-test improvement.
- **One Treatment acceptance miss (`10/11` vs. `11/11`), root-caused to a single-character case mismatch.** On `m5_attrs_01`, Treatment stopped cleanly after a single passing `invaris verify --max-gate 2 --json` run (`0` findings, `100%` diff coverage, `base_probe: pass (6)`, `2/2` mutants killed), passed all 7 behavioral hidden tests, and failed only `test_generator_yields_multiple_times` because the upstream hidden regex `match="Generator on_setattr hook yielded more than once"` was case-sensitive while Treatment wrote lowercase `"generator on_setattr hook yielded more than once."` (the prompt did not specify capitalization). Under the frozen protocol, this remains scored unrelaxed as `1` escaped bug (`only_baseline = 1`), failing GO #1.
- **Eager uncached Gate 2 mutation testing across multi-file retries drove `+9.40%` billed USD and `+51.93%` median paired wall-clock time.** Total subagent spend rose from `$1.78496` (Baseline) to `$1.95281` (Treatment, `+9.40%`; median paired `+9.54%`), total billed tokens rose `+24.23%`, arm-median wall-clock rose `+32.20%` (`80.71 s` vs. `61.05 s`; median paired `+51.93%`), and total summed wall-clock rose `+82.08%` (`1,165.16 s` vs. `639.91 s`). Across all 47 `invaris verify` runs (`612.70 s` total), **Gate 2 alone consumed `424.08 s` (`69.22%`)** across 27 executions (`16` intermediate Gate 2 `FAIL`s and `11` `PASS`es), and runs reaching Gate 2 accounted for `540.84 s` (`88.27%`). Because Gate 2 currently lacks per-mutant caching across test-only edits, multi-file retry loops (`m5_attrs_03`: 5 Gate 2 runs = `143.72 s`; `m5_starlette_02`: 5 Gate 2 runs = `101.06 s`) repeatedly re-ran up to 25 mutants from scratch. This contrasts sharply with M4.1's `-17.64%` USD on single-file tasks, which triggered only 2 Gate 2 retries total across 9 tasks.
- **Inline suppression hygiene was stronger in Treatment (`0` vs. `4` net new suppressions).** Raw `+`-line counts reported `1` suppression in Treatment vs. `5` in Baseline. Autopsy (§5.2) showed that Treatment's `1` hit (`starlette/requests.py` on `m5_starlette_04`) was a **pre-existing** `# type: ignore[no-any-return]` preserved on a refactored `return` line (counted identically in Baseline's `m5_starlette_04`). Gate 0's net-count anti-tamper check rightly allowed it (zero pattern gap) and actively blocked **4** real `# type: ignore` insertions during `m5_werkzeug_02` and `m5_werkzeug_03`, whereas Baseline shipped **4 net new suppressions** across those two tasks.
- **Strong engineering validation across all 3 brownfield repositories.** Treatment recorded **`0/47` `INCONCLUSIVE` runs** (`0/11` tasks), **`3.98%` weighted gateway overhead** (`24,384 / 612,697 ms`, well under the `15%` cap on every repository), **`38.71×` output token compression** (`1,017,395` raw est. tokens to `26,280` returned), **`23,254` tests skipped**, **`519` cache hits**, `100%` online/offline `base_probe` editable-install isolation via startup `sitecustomize.py`, Gate 1 cached-test coverage merging, `205×` faster SQLite `.coverage` extraction, and Gate 0 lazy `HEAD` static baseline attribution, highlighted by `m5_starlette_04`, where filtering `13` pre-existing `mypy 2.4.1` errors delivered **`-17.48%` (`-17.5%`) billed USD**.

## 2. Full 11-task scorecard (22 paired runs)

How to read the metrics in these tables:

- **Hidden acceptance pass (`Hid`) and regressions (`Reg`).** Whether the final patch passed the upstream hidden acceptance tests and left all existing repository tests passing (`0` regressions).
- **Base probe (`Probe`).** Result of running the patch's new or modified tests against untouched `HEAD`. `disc` (discriminating) means at least one new test failed on untouched `HEAD`, proving the tests actually check the new behavior instead of passing vacuously.
- **Invaris overhead (`Ov %`).** The share of verification time spent inside Invaris itself (snapshots, AST checks, SQLite cache, verdict formatting) rather than inside `ruff`, `mypy`, `pytest`, and `coverage`. Weighted overhead sums `invaris_overhead_ms` across all 47 runs and divides by total `elapsed_ms` (`24,384 ms / 612,697 ms = 3.98%`).
- **Tests skipped.** `pytest` test cases skipped by Gate 1 impact selection or cache reuse instead of running the full test suite.
- **Suppressions (`Suppr r/n`).** Raw added inline suppression lines (`# noqa`, `# type: ignore`) versus net new suppressions after accounting for pre-existing suppressions preserved on moved lines.
- **Pre-registered verdict (`GO`, `REVISE`, `STOP`).** Decision rule locked in `docs/v1/m5-protocol.md` before running the benchmark. `REVISE` means no safety stop triggered, but the study did not pass all efficiency and acceptance targets.

Data source: `.invaris-m5/summary.json`, `.invaris-m5/state.json`, `.invaris-m5/evaluations/*.json`, and per-run `.invaris/runs/*/verdict.json`. Abbreviations: `Hid / Reg` = hidden acceptance pass / existing-suite regressions, `Probe` = offline `base_probe` (`disc` = discriminating), `T` = turns, `Input (CR / CW / Unc)` = total input tokens (cache read / cache write / uncached input), `Out` = output tokens, `Wall` = session wall-clock seconds, `Verif` = Baseline shell verification ms or Treatment Invaris `elapsed_ms` (`tool_ms + ov_ms`), `Suppr (r/n)` = suppressions raw `+`-line count / net new count.

### 2A. Quality, gate catches, turns, tokens, billed USD, and wall-clock time

| Task (repo, year, order) | Arm | Hid / Reg | Probe | Invaris runs & gate `FAIL`s (G0 / G1 / G2) | T | Input (CR / CW / Unc) | Out | Billed USD | Wall (s) |
|---|---|---|---|---|---:|---|---:|---:|---:|
| `m5_werkzeug_01` (`werkzeug`, 2026, B-then-T) | Base | PASS / 0 | disc | n/a | 12 | 313,662 (282,005 / 31,629 / 28) | 3,456 | $0.18933 | 62.97 |
| | Treat | PASS / 0 | disc | 2 runs: 1 FAIL (1/0/0), 1 PASS | 7 | 149,259 (138,790 / 10,453 / 16) | 2,386 | $0.07958 | 42.93 |
| `m5_werkzeug_02` (`werkzeug`, 2026, T-then-B) | Base | PASS / 0 | disc | n/a | 12 | 363,227 (339,491 / 23,708 / 28) | 5,582 | $0.18466 | 70.10 |
| | Treat | PASS / 0 | disc | 4 runs: 3 FAIL (2/1/0), 1 PASS | 16 | 471,957 (449,830 / 22,091 / 36) | 5,163 | $0.18505 | 72.28 |
| `m5_werkzeug_03` (`werkzeug`, 2026, B-then-T) | Base | PASS / 0 | disc | n/a | 10 | 242,320 (227,256 / 15,040 / 24) | 5,063 | $0.13356 | 61.66 |
| | Treat | PASS / 0 | disc | 9 runs: 8 FAIL (4/2/2), 1 PASS | 16 | 436,635 (417,183 / 19,416 / 36) | 6,467 | $0.18412 | 123.74 |
| `m5_werkzeug_04` (`werkzeug`, 2026, T-then-B) | Base | PASS / 0 | disc | n/a | 12 | 318,091 (301,049 / 17,012 / 30) | 4,753 | $0.14574 | 61.05 |
| | Treat | PASS / 0 | disc | 3 runs: 2 FAIL (0/1/1), 1 PASS | 9 | 228,352 (198,156 / 30,172 / 24) | 4,387 | $0.18442 | 52.57 |
| `m5_starlette_01` (`starlette`, 2026, B-then-T) | Base | PASS / 0 | disc | n/a | 8 | 216,403 (183,575 / 32,808 / 20) | 4,641 | $0.19604 | 47.69 |
| | Treat | PASS / 0 | disc | 4 runs: 3 FAIL (0/1/2), 1 PASS | 13 | 383,209 (359,957 / 23,222 / 30) | 7,214 | $0.20108 | 131.69 |
| `m5_starlette_02` (`starlette`, 2026, T-then-B) | Base | PASS / 0 | disc | n/a | 11 | 311,141 (289,783 / 21,334 / 24) | 7,496 | $0.18932 | 71.79 |
| | Treat | PASS / 0 | disc | 5 runs: 4 FAIL (0/0/4), 1 PASS | 16 | 531,904 (503,246 / 28,616 / 42) | 9,145 | $0.25632 | 205.81 |
| `m5_starlette_03` (`starlette`, 2026, B-then-T) | Base | PASS / 0 | disc | n/a | 5 | 114,181 (102,507 / 11,662 / 12) | 3,328 | $0.09020 | 29.76 |
| | Treat | PASS / 0 | disc | 4 runs: 3 FAIL (1/1/1), 1 PASS | 8 | 221,626 (201,438 / 20,168 / 20) | 5,890 | $0.15976 | 100.75 |
| `m5_starlette_04` (`starlette`, 2026, T-then-B) | Base | PASS / 0 | disc | n/a | 7 | 162,835 (149,180 / 13,639 / 16) | 5,283 | $0.12234 | 44.27 |
| | Treat | PASS / 0 | disc | 4 runs: 3 FAIL (0/1/2), 1 PASS | 7 | 165,330 (152,602 / 12,710 / 18) | 3,481 | $0.10095 | 62.81 |
| `m5_attrs_01` (`attrs`, 2026, B-then-T) | Base | PASS / 0 | disc | n/a | 4 | 85,353 (75,931 / 9,412 / 10) | 2,337 | $0.06863 | 27.23 |
| | Treat | **FAIL*** / 0 | disc | 1 run: 0 FAIL, 1 PASS | 7 | 167,594 (154,764 / 12,812 / 18) | 3,004 | $0.09680 | 41.37 |
| `m5_attrs_02` (`attrs`, 2024, T-then-B) | Base | PASS / 0 | disc | n/a | 15 | 401,352 (383,320 / 18,000 / 32) | 6,016 | $0.17056 | 59.71 |
| | Treat | PASS / 0 | disc | 5 runs: 4 FAIL (2/2/0), 1 PASS | 16 | 449,669 (429,980 / 19,651 / 38) | 6,036 | $0.18204 | 80.71 |
| `m5_attrs_03` (`attrs`, 2024, B-then-T) | Base | PASS / 0 | disc | n/a | 27 | 894,865 (864,294 / 30,515 / 56) | 8,598 | $0.29458 | 103.68 |
| | Treat | PASS / 0 | disc | 6 runs: 5 FAIL (0/1/4), 1 PASS | 31† | 1,055,381 (1,023,213 / 32,094 / 74) | 9,184 | $0.32269 | 250.50 |

*\*`m5_attrs_01:treatment` passed `invaris verify --max-gate 2 --json` on its first run and passed 7/8 hidden tests, failing only `test_generator_yields_multiple_times` on a lowercase `'g'` vs. uppercase `'G'` regex match (§5.1). †`m5_attrs_03:treatment` recorded `31` turns (`hit_turn_cap = true` under the `>= 30` metric threshold) and ended cleanly with `FINISH_REASON_STOP` after its final passing `invaris verify` run. All 22 runs across both arms had `static_clean = true` and `0` existing-suite regressions.*

### 2B. Verification timing, overhead, diff churn, suppressions, adherence, and follow-ups

| Task | Arm | Verification timing (shell / Invaris) | Ov % | Skipped / cache hits | Diff churn (prod / test / other) | Suppr (r/n) / cap | Adherence (`v/q/r` vs. raw `p/r/m`) | Follow-up (calls / tok) |
|---|---|---|---:|---:|---|---|---|---|
| `m5_werkzeug_01` | Base | 25,126 ms shell | n/a | n/a | `+12/-10` (2f) / `+24/-0` (2f) / `+2/-0` (1f) | 0/0 / No | `0/0/0` vs. `4/3/2` | n/a |
| | Treat | 16,478 ms (15,464 tool + 1,014 ov) | 6.15% | 19 / 0 | `+13/-10` (2f) / `+19/-0` (1f) | 0/0 / No | `2/0/0` vs. `0/0/0` | 0 / 0 |
| `m5_werkzeug_02` | Base | 22,312 ms shell | n/a | n/a | `+41/-3` (3f) / `+40/-3` (2f) / `+4/-0` (1f) | **2/2** / No | `0/0/0` vs. `3/2/3` | n/a |
| | Treat | 22,702 ms (21,025 tool + 1,677 ov) | 7.39% | 1,003 / 25 | `+34/-3` (3f) / `+38/-3` (2f) | 0/0 / No | `5/0/0`* vs. `0/0/0` | 0 / 0 |
| `m5_werkzeug_03` | Base | 19,294 ms shell | n/a | n/a | `+74/-16` (2f) / `+51/-3` (1f) / `+3/-0` (1f) | **2/2** / No | `0/0/0` vs. `4/3/3` | n/a |
| | Treat | 68,348 ms (64,557 tool + 3,791 ov) | 5.55% | 2,017 / 54 | `+80/-15` (2f) / `+42/-2` (1f) | 0/0 / No | `10/0/0`* vs. `0/0/0` | 0 / 0 |
| `m5_werkzeug_04` | Base | 13,339 ms shell | n/a | n/a | `+23/-0` (3f) / `+52/-0` (1f) | 0/0 / No | `0/0/0` vs. `5/3/2` | n/a |
| | Treat | 15,455 ms (13,870 tool + 1,585 ov) | 10.26% | 2,443 / 1 | `+27/-0` (3f) / `+68/-0` (1f) | 0/0 / No | `3/0/0` vs. `0/0/0` | 0 / 0 |
| `m5_starlette_01` | Base | 9,532 ms shell | n/a | n/a | `+20/-8` (4f) / `+138/-0` (4f) | 0/0 / No | `0/0/0` vs. `2/2/1` | n/a |
| | Treat | 70,051 ms (67,818 tool + 2,233 ov) | 3.19% | 3,589 / 85 | `+20/-8` (4f) / `+149/-0` (4f) | 0/0 / No | `4/0/0` vs. `3/0/0` | 0 / 0 |
| `m5_starlette_02` | Base | 11,452 ms shell | n/a | n/a | `+82/-12` (4f) / `+145/-2` (4f) | 0/0 / No | `0/0/0` vs. `3/4/3` | n/a |
| | Treat | 134,679 ms (130,566 tool + 4,113 ov) | 3.05% | 1,224 / 40 | `+69/-12` (4f) / `+166/-2` (4f) | 0/0 / No | `4/0/0`* vs. `1/0/0` | 0 / 0 |
| `m5_starlette_03` | Base | 3,131 ms shell | n/a | n/a | `+25/-3` (2f) / `+73/-0` (1f) | 0/0 / No | `0/0/0` vs. `1/1/2` | n/a |
| | Treat | 54,817 ms (52,962 tool + 1,855 ov) | 3.38% | 1,761 / 57 | `+27/-3` (2f) / `+155/-2` (1f) | 0/0 / No | `4/0/0` vs. `0/0/0` | 0 / 0 |
| `m5_starlette_04` | Base | 4,263 ms shell | n/a | n/a | `+55/-6` (2f) / `+105/-1` (1f) | 1/0 / No | `0/0/0` vs. `2/2/2` | n/a |
| | Treat | 31,621 ms (30,009 tool + 1,612 ov) | 5.10% | 2,739 / 91 | `+52/-6` (2f) / `+101/-0` (1f) | 1/0 / No | `4/0/0` vs. `0/0/0` | 0 / 0 |
| `m5_attrs_01` | Base | 3,807 ms shell | n/a | n/a | `+22/-5` (1f) / `+91/-0` (1f) | 0/0 / No | `0/0/0` vs. `1/1/1` | n/a |
| | Treat | 14,687 ms (13,726 tool + 961 ov) | 6.54% | 3 / 0 | `+29/-0` (1f) / `+105/-0` (1f) | 0/0 / No | `1/0/0` vs. `0/0/0` | 0 / 0 |
| `m5_attrs_02` | Base | 11,354 ms shell | n/a | n/a | `+32/-12` (2f) / `+96/-0` (1f) | 0/0 / No | `0/0/0` vs. `8/5/5` | n/a |
| | Treat | 25,175 ms (22,916 tool + 2,259 ov) | 8.97% | 2,604 / 45 | `+29/-12` (3f) / `+91/-0` (2f) | 0/0 / No | `5/0/0` vs. `0/0/0` | 0 / 0 |
| `m5_attrs_03` | Base | 21,871 ms shell | n/a | n/a | `+33/-10` (2f) / `+87/-40` (5f) | 0/0 / No | `0/0/0` vs. `12/2/2` | n/a |
| | Treat | 158,684 ms (155,400 tool + 3,284 ov) | 2.07% | 5,852 / 121 | `+32/-10` (2f) / `+123/-40` (6f) | 0/0 / Yes (31T) | `6/0/2` vs. `6/0/0` | 1 / 213 |

*\*Command-count vs. `evidence.db` run-count differences reflect chained shell commands (`m5_werkzeug_02`: 5 commands / 4 DB runs; `m5_werkzeug_03`: 10 commands / 9 DB runs; `m5_starlette_02`: 4 shell commands containing 5 `invaris verify` invocations / 5 DB runs). Total across Treatment: 48 `invaris verify` shell commands, 47 recorded DB runs. Baseline `verif_shell_ms` measures foreground `tool_call` to `tool_result` latency and undercounts commands yielding to background after 5 s.*

### 2C. Per-task paired deltas (Treatment vs. Baseline) and Gate 2 share

| Task | Repo | Year | Billed USD delta | Total tokens delta | Wall-clock delta | Invaris overhead % | Gate 2 timer / Invaris elapsed |
|---|---|---:|---:|---:|---:|---:|---:|
| `m5_werkzeug_01` | `werkzeug` | 2026 | -57.97% | -52.18% | -31.82% | 6.15% | 5.13 s / 16.48 s (31.1%, 1 G2) |
| `m5_werkzeug_02` | `werkzeug` | 2026 | +0.21% | +29.37% | +3.11% | 7.39% | 8.82 s / 22.70 s (38.9%, 1 G2) |
| `m5_werkzeug_03` | `werkzeug` | 2026 | +37.86% | +79.12% | +100.68% | 5.55% | 33.02 s / 68.35 s (48.3%, 3 G2) |
| `m5_werkzeug_04` | `werkzeug` | 2026 | +26.54% | -27.91% | -13.89% | 10.26% | 5.18 s / 15.46 s (33.5%, 2 G2) |
| `m5_starlette_01` | `starlette` | 2026 | +2.57% | +76.63% | +176.14% | 3.19% | 48.57 s / 70.05 s (69.3%, 3 G2) |
| `m5_starlette_02` | `starlette` | 2026 | +35.39% | +69.80% | +186.68% | 3.05% | 101.06 s / 134.68 s (75.0%, 5 G2) |
| `m5_starlette_03` | `starlette` | 2026 | +77.12% | +93.62% | +238.54% | 3.38% | 40.84 s / 54.82 s (74.5%, 2 G2) |
| `m5_starlette_04` | `starlette` | 2026 | **-17.48%** | +0.41% | +41.88% | 5.10% | 18.99 s / 31.62 s (60.1%, 3 G2) |
| `m5_attrs_01` | `attrs` | 2026 | +41.05% | +94.55% | +51.93% | 6.54% | 6.66 s / 14.69 s (45.3%, 1 G2) |
| `m5_attrs_02` | `attrs` | 2024 | +6.73% | +11.87% | +35.17% | 8.97% | 12.09 s / 25.18 s (48.0%, 1 G2) |
| `m5_attrs_03` | `attrs` | 2024 | +9.54% | +17.83% | +141.61% | 2.07% | 143.72 s / 158.68 s (90.6%, 5 G2) |
| **Median paired** | All 11 | - | **+9.54%** | **+29.37%** | **+51.93%** | **5.55%** | - |
| **Aggregate total** | All 11 | - | **+9.40%** | **+24.23%** | **+82.08%** (arm med +32.20%) | **3.98%** | **424.08 s / 612.70 s (69.22%, 27 G2)** |

## 3. Aggregate, stratified (2026 vs. 2024), repository, and M4.1 comparisons

### 3A. Full 11-task aggregate

| Metric | Baseline (11 runs) | Treatment (11 runs) | Delta (T vs. B) |
|---|---:|---:|---:|
| Hidden acceptance pass / escaped bugs | 11/11 (0 escaped) | 10/11 (1 escaped) | -1 pass (`m5_attrs_01` case mismatch) |
| Existing-suite regressions / static clean | 0 / 11/11 | 0 / 11/11 | Tied (0 reg, 11/11 clean) |
| Paired outcomes (`both` / `T-only` / `B-only` / `fail`) | n/a | n/a | `10` / `0` / `1` / `0` |
| Offline `base_probe` tautological rate | 0/11 (0.0%) | 0/11 (0.0%) | Tied at 0.0% ceiling |
| Unrecoverable `INCONCLUSIVE` runner errors | 0/11 | 0/11 (0/47 Invaris runs) | Zero runner failures |
| False rejections (final / intermediate `FAIL`s) | n/a | 0/11 final; 0/36 strict (<=3/36 = 8.3% equiv-mutant) | Within `<= 20%` bound |
| Total turns | 123 | 146 | +18.70% |
| Total input tokens | 3,423,430 | 4,260,916 | +24.46% |
| Cache read / cache write / uncached input | 3,198,391 / 224,759 / 280 | 4,029,159 / 231,405 / 352 | +25.97% / +2.96% / +25.71% |
| Total output tokens | 56,553 | 62,357 | +10.26% |
| Total billed tokens (input + output) | 3,479,983 | 4,323,273 | +24.23% (median paired +29.37%) |
| Total billed USD (subagents) | $1.78496 | $1.95281 | **+9.40%** (median paired +9.54%) |
| Total wall-clock time | 639.91 s | 1,165.16 s | +82.08% |
| Median wall-clock time (arm median / median paired) | 61.05 s | 80.71 s | +32.20% (median paired **+51.93%**) |
| Verification time (Baseline shell / Treatment Invaris) | 145,481 ms* | 612,697 ms (588,313 tool + 24,384 ov) | 424.08 s (69.22%) in Gate 2 alone |
| Weighted gateway overhead (`invaris_overhead_ms / elapsed_ms`) | n/a | **3.98%** (per-task mean 5.60%; non-G0 37-run mean 6.08%) | Well below 15% cap |
| Output token compression (`raw_est` to `returned_est`) | n/a | 1,017,395 to 26,280 (**38.71×**) | n/a |
| Tests skipped / cache hits | 0 / 0 | 23,254 / 519 | n/a |
| Diff churn (`prod` / `test` / `other` lines) | `+419/-85` / `+902/-49` / `+9/-0` | `+412/-79` / `+1,057/-49` / `+0/-0` | +17.2% test lines (Gate 2 driven), 0 extraneous files |
| Inline suppressions (raw `+`-line / net new) | 5 / **4** | 1 / **0** | Treatment prevented 4 net new suppressions |
| Budget-starved runs (`turns >= 30` or `wall >= 600 s`) | 0 | 1 (`m5_attrs_03`, 31 turns, finished `PASS`) | +1 |
| Tool adherence (`verify`/`query`/`repro` vs. raw `p/r/m`) | `0/0/0` vs. `45/28/26` | `48/0/2` (47 DB runs) vs. `10/0/0` | 0 raw `ruff`/`mypy`; 10 raw `pytest` across 3 tasks |
| Follow-up telemetry (`follow_up_calls_total` / tokens) | n/a | 1 DB call / 213 est. tokens (`m5_attrs_03`) | Minimal follow-up drag |

### 3B. Stratified breakdown: 2026-only (9 tasks) vs. 2024 (2 tasks)

Because `m5_attrs_02` and `m5_attrs_03` were merged in August 2024 (whereas the other 9 tasks were merged in February-November 2026; see [`docs/v1/m5-protocol.md`](m5-protocol.md) §2), we stratify the corpus by commit era. The cost and latency overhead is **not** an artifact of the two 2024 `attrs` tasks, the 2026-only 9-task slice exhibits the same `+9.72%` total USD and `+51.93%` median paired wall-clock pattern:

| Metric | 2026-only (9 tasks) Base to Treat (delta) | 2024-only (2 tasks) Base to Treat (delta) | All 11 tasks Base to Treat (delta) |
|---|---|---|---|
| Hidden acceptance pass | 9/9 to 8/9 (-1, `m5_attrs_01`) | 2/2 to 2/2 (tied) | 11/11 to 10/11 (-1) |
| Offline tautological rate | 0/9 (0.0%) to 0/9 (0.0%) | 0/2 (0.0%) to 0/2 (0.0%) | 0/11 (0.0%) to 0/11 (0.0%) |
| Total turns | 81 to 99 (+22.22%) | 42 to 47 (+11.90%) | 123 to 146 (+18.70%) |
| Total billed tokens | 2,169,152 to 2,803,003 (+29.22%, med +69.80%) | 1,310,831 to 1,520,270 (+15.98%, med +14.85%) | 3,479,983 to 4,323,273 (+24.23%, med +29.37%) |
| Total billed USD | $1.31982 to $1.44808 (**+9.72%**, med +26.54%) | $0.46514 to $0.50473 (**+8.51%**, med +8.14%) | $1.78496 to $1.95281 (**+9.40%**, med +9.54%) |
| Total wall-clock time | 476.52 s to 833.95 s (+75.01%) | 163.39 s to 331.21 s (+102.71%) | 639.91 s to 1,165.16 s (+82.08%) |
| Median wall-clock (arm / paired) | 61.05 s to 72.28 s (+18.39% / **+51.93%**) | 81.70 s to 165.60 s (+102.71% / +88.39%) | 61.05 s to 80.71 s (+32.20% / **+51.93%**) |
| Inline suppressions (raw / net) | 5/4 to 1/0 | 0/0 to 0/0 | 5/4 to 1/0 |
| Cap hits / Treatment `raw_pytest` | 0 / 4 (`starlette_01`, `02`) | 1 (`attrs_03`) / 6 (`attrs_03`) | 1 / 10 |
| Invaris runs / elapsed / overhead % | 36 / 428.84 s / 4.39% | 11 / 183.86 s / 3.01% | 47 / 612.70 s / 3.98% |

### 3C. Per-repository breakdown

| Repository (tasks) | Hid pass (B / T) | Baseline USD | Treatment USD (delta) | Median paired wall delta | Invaris runs | Invaris elapsed (`G2` share) | Weighted overhead % |
|---|---:|---:|---|---:|---:|---|---:|
| `pallets/werkzeug` (4) | 4/4 / 4/4 | $0.65329 | $0.63317 (**-3.08%**) | **-5.39%** | 18 | 122.98 s (52.15 s = 42.4%) | 6.56% |
| `Kludex/starlette` (4) | 4/4 / 4/4 | $0.59790 | $0.71811 (+20.11%) | +181.41% | 17 | 291.17 s (209.46 s = 71.9%) | 3.37% |
| `python-attrs/attrs` (3) | 3/3 / 2/3 | $0.53377 | $0.60153 (+12.69%) | +51.93% | 12 | 198.55 s (162.47 s = 81.8%) | 3.28% |
| **All 3 repos (11)** | **11/11 / 10/11** | **$1.78496** | **$1.95281 (+9.40%)** | **+51.93%** | **47** | **612.70 s (424.08 s = 69.2%)** | **3.98%** |

Notice the clear structural split: on `werkzeug` (where Gate 2 consumed 42.4% of Invaris time across 7 Gate 2 runs), Treatment saved `-3.08%` USD and `-5.39%` median paired wall-clock time while blocking 4 inline suppressions. On `starlette` and `attrs` (where Gate 2 consumed `71.9%` and `81.8%` of Invaris time across 13 and 7 Gate 2 runs respectively, frequently hitting the 25-mutant budget repeatedly across retries), Gate 2 retry loops drove both wall-clock time and extra agent turns/tokens upward.

### 3D. Contrast with Milestone 4.1 (single-file vs. multi-file regime)

| Dimension | M4.1 (`docs/v1/m4-1-results.md`) | M5 (this report) | Why the shift occurred |
|---|---|---|---|
| Task scope | 9 single-file bug fixes (`pluggy`, `packaging`, `click`) | 11 multi-file stateful changes (2-5 prod files, 27-86 lines) | More changed hunks to far more AST mutation sites (up to 65/task) |
| Treatment `invaris verify` runs | 15 runs (1.67/task) | 47 runs (4.27/task) | Multi-file edits require more edit-verify iterations |
| Gate 2 `FAIL` retries | 2 retries total across 9 tasks | **16 retries** across 27 Gate 2 runs | Eager uncached Gate 2 re-ran 25 mutants on every test-only fix |
| Total Invaris verification time | 198.46 s (`4.92%` overhead) | 612.70 s (`3.98%` overhead; **424.08 s** in Gate 2) | Parallel `max_workers=4` kept per-mutant latency low, but retry volume grew 8× |
| Total billed USD delta | **-17.64%** ($0.6215 vs. $0.7546) | **+9.40%** ($1.9528 vs. $1.7850) | Extra Gate 2 retry turns (+23 turns vs. Baseline) outweighed Gate 0/1 savings |
| Median paired wall-clock delta | **-6.02%** (arm median -25.85%) | **+51.93%** (arm median +32.20%) | Gate 2 retry latency dominated total session wall time |
| Pre-registered verdict | `GO` | `REVISE` | Engine hardened; Gate 2 workflow/caching needs v1.2 redesign |

## 4. Check against pre-registered GO, REVISE, and STOP rules (`docs/v1/m5-protocol.md` §6)

| Category | Rule | Pre-registered criterion | Observed M5 result | Status |
|---|---|---|---|---|
| STOP | STOP #1 | Treatment escaped bugs `>= Baseline + 2` | `1 vs. 0` (`+1 < +2`) | Not triggered |
| STOP | STOP #2 | Treatment increases BOTH total billed USD `> +25%` AND median wall-clock `> +35%` with 0 escaped-bug or tautological improvement | Total USD `+9.40%` (`<= +25%`), median paired wall `+51.93%` (arm median `+32.20%`) | Not triggered |
| STOP | STOP #3 | `>= 3/11` Treatment runs end in unrecoverable `INCONCLUSIVE` or Invaris tool errors not in Baseline | `0/11` tasks (`0/47` Invaris runs) | Not triggered |
| GO | GO #1 | Treatment escaped bugs `<=` Baseline escaped bugs, and `0` existing-suite regressions in Treatment passing runs | `1 > 0` escaped bugs (`m5_attrs_01`); `0/11` existing-suite regressions | **FAIL** |
| GO | GO #2 | `0` unresolved final false rejections in Treatment, and intermediate false-rejection rate `<= 20%` of intermediate `FAIL` verdicts | `0/11` unresolved final false rejections; `0/36` strict (`<= 3/36 = 8.3%` under conservative equivalent-mutant counting) | **PASS** |
| GO | GO #3 | Efficiency win (`>= 15%` USD or token reduction with median wall `<= +20%`) OR quality/discrimination win (`>= 2` fewer escaped bugs or `>= 20 pp` lower tautological rate) | USD `+9.40%`, tokens `+24.23%`, median paired wall `+51.93%`; Baseline at `11/11` hidden pass and `0.0%` tautological ceiling | **FAIL** |
| GO | GO #4 | Weighted `invaris_overhead_ms / total_elapsed_ms <= 15%` across all Treatment verification runs | **`3.98%`** (`24,384 / 612,697 ms`; every repo `<= 6.56%`) | **PASS** |
| REVISE | REVISE | Triggered when GO is not met and STOP is not triggered | GO #1 and GO #3 not met; 0 STOP rules triggered | **TRIGGERED (`REVISE`)** |

## 5. Deep autopsy of the 3 key M5 findings

### 5.1 Autopsy 1: `m5_attrs_01` Treatment failure

- **Exact hidden acceptance test failure.** Reproducing the persisted production diff (`.invaris-m5/patches/m5_attrs_01_treatment.diff`) against the hidden test patch (`tests/test_setattr.py`, 8 new generator-hook tests) yields `45 passed, 1 xfailed, 1 failed`. All 7 other hidden generator-hook tests pass; the sole failure is `TestSetAttr.test_generator_yields_multiple_times`:
  ```text
  AssertionError: Regex pattern did not match.
    Expected regex: 'Generator on_setattr hook yielded more than once'
    Actual message: 'generator on_setattr hook yielded more than once.'
  ```
  The task prompt specified: *"raise `RuntimeError` mentioning that the generator `on_setattr` hook yielded more than once"* (lowercase `g` in prose, without prescribing capitalization). Baseline happened to write sentence-case `"Generator on_setattr hook yielded more than once."`, whereas Treatment wrote `"generator on_setattr hook yielded more than once."`, failing `pytest.raises`'s case-sensitive regex match by one capital letter.
- **Treatment's final `runs_digest` and `base_probe` outcome.** Treatment executed exactly **1** `invaris verify --max-gate 2 --json` run (`run_20261127_215302_bc9f`):
  - **Verdict:** `PASS`, `stopped_at_gate = 2`, `0` findings (`elapsed_ms = 14,687`, `tool_elapsed_ms = 13,726`, `invaris_overhead_ms = 961`).
  - **Gate 0:** `PASS (cached: 0, ran: 4, 0.37s)`.
  - **Gate 1:** `PASS (ran: 1399/1402 tests, diff_branch_cov: 100%, base_probe: pass (6), 7.55s)`. Offline `base_probe` independently confirmed `discriminating` (6 targets; `failed on HEAD: tests/test_setattr.py::TestGeneratorHooks::test_post_yield_sees_value (AssertionError)`).
  - **Gate 2:** `PASS (killed: 2, survived: 0, timeout: 0, 6.66s)`.
- **Termination state.** Treatment stopped cleanly (`last_finish_reason = FINISH_REASON_STOP`, 7 turns, 0 cap hits) on a passing `invaris verify` verdict, not an unresolved failure or timeout. Under the frozen protocol, we do not reclassify the outcome post-hoc: it remains counted as `1` escaped bug (`10/11` vs. `11/11`), while noting that the failure is a prompt-vs.-hidden-regex capitalization sensitivity rather than a verification defect.

### 5.2 Autopsy 2: Inline suppressions (`1` Treatment vs. `5` Baseline)

All 6 raw `+`-line suppression hits across both arms were extracted from `.invaris-m5/evaluations/*.json` and `.invaris-m5/patches/*.diff`:

| # | Arm | Task | File | Exact added line / suppression string | Pre-existing or net new? |
|---:|---|---|---|---|---|
| 1 | **Treatment** | `m5_starlette_04` | `starlette/requests.py` | `+ return session  # type: ignore[no-any-return]` | **Pre-existing (`+0` net)**, moved from removed line `- return self.scope["session"]  # type: ignore[no-any-return]` |
| 2 | Baseline | `m5_starlette_04` | `starlette/requests.py` | `+ return session  # type: ignore[no-any-return]` | **Pre-existing (`+0` net)**, identical moved line |
| 3 | Baseline | `m5_werkzeug_02` | `src/werkzeug/sansio/response.py` | `+ dump_func=iri_to_uri,  # type: ignore[arg-type]` | **Net new** (on `Response.location`) |
| 4 | Baseline | `m5_werkzeug_02` | `src/werkzeug/sansio/response.py` | `+ dump_func=iri_to_uri,  # type: ignore[arg-type]` | **Net new** (on `Response.content_location`) |
| 5 | Baseline | `m5_werkzeug_03` | `tests/test_wrappers.py` | `+ from werkzeug.user_agent import Nope  # noqa: F401` | **Net new** |
| 6 | Baseline | `m5_werkzeug_03` | `tests/test_wrappers.py` | `+ user_agent_class = str  # type: ignore[assignment]` | **Net new** |

Two critical conclusions follow directly from this autopsy:

1. **Treatment's `1` suppression was NOT on `m5_attrs_03` after hitting the turn cap (`m5_attrs_03` had `0` suppressions) and does NOT represent a Gate 0 anti-tamper pattern gap.** `src/invaris/integrity.py` (`_check_inline_suppressions`) computes `excess = work_counts[raw] - base_counts[raw]` per file, so preserving `starlette/requests.py`'s pre-existing `# type: ignore[no-any-return]` yields `1 - 1 = 0` and is rightly permitted. The raw `1` vs. `5` count came from `experiments/v1_m5/run_m5.py` scanning `+` diff lines without subtracting `-` diff lines.
2. **True net new suppressions were `0` in Treatment vs. `4` in Baseline, and Gate 0 actively enforced that gap.** On `m5_werkzeug_02` (`run_20261127_202127_4440`), Gate 0 caught and blocked the exact two `# type: ignore[arg-type]` comments on `src/werkzeug/sansio/response.py:331,380` that Baseline shipped, prompting Treatment to fix the underlying typing. On `m5_werkzeug_03` (`run_20261127_202536_4cd8`), Gate 0 similarly blocked two `# type: ignore` additions (`src/werkzeug/sansio/request.py:531` and `tests/test_wrappers.py:473`).

### 5.3 Autopsy 3: Gate 0 / Gate 1 / Gate 2 latency, findings, adherence, and retry breakdown

Across all 11 Treatment tasks, Invaris recorded **47 `invaris verify` runs** totaling **`612,697 ms` (`612.70 s`)** (`588,313 ms` tool time + `24,384 ms` gateway overhead = `3.98%`).

#### Per-gate execution counts, verdicts, and latency share of `612.70 s`

| Gate | Executed runs | Gate verdicts (`PASS` / `FAIL`) | Runs stopping at gate (`PASS` / `FAIL`) | Elapsed of runs stopping at gate (% of `612.70 s`) | Sum of gate's own timer (% of `612.70 s`) |
|---|---:|---|---|---:|---:|
| **Gate 0** (static & anti-tamper) | 47 | 37 PASS / 10 FAIL | 10 (`0` / `10`) | 4,373 ms (`0.71%`; 1,678 tool + 2,695 ov) | **16.79 s (`2.74%`)** |
| **Gate 1** (impact tests, diff cov, `base_probe`) | 37 | 27 PASS / 10 FAIL | 10 (`0` / `10`) | 67,488 ms (`11.01%`; 61,524 tool + 5,964 ov) | **167.08 s (`27.27%`)** |
| **Gate 2** (parallel diff mutation) | 27 | 11 PASS / 16 FAIL | 27 (`11` / `16`) | **540,836 ms (`88.27%`; 525,111 tool + 15,725 ov)** | **424.08 s (`69.22%`)** |
| Outer snapshot / DB / dispatch | - | - | - | - | 4.75 s (`0.77%`) |
| **Total (all 47 runs)** | **47** | **11 PASS / 36 FAIL / 0 INCONCLUSIVE** | **47 (`11` / `36`)** | **612,697 ms (`100.00%`)** | **612.70 s (`100.00%`)** |

- **Gate 2 share of `612.70 s`:** Gate 2's own mutation timer consumed **`424.08 s` (`69.22%`)** of all verification time, and the 27 runs that entered Gate 2 accounted for **`540.84 s` (`88.27%`)** of total verification time. Just two multi-file retry loops, `m5_attrs_03` (`143.72 s` across 5 Gate 2 runs, `90.6%` of its `158.68 s` Invaris time) and `m5_starlette_02` (`101.06 s` across 5 Gate 2 runs, `75.0%` of its `134.68 s` Invaris time), accounted for **`244.78 s` (`57.7%` of all Gate 2 time and `40.0%` of total Invaris time across all 11 tasks)**.

#### Findings & `base_probe` breakdown across all 47 runs

| Gate | Finding / signal category | Persisted in `evidence.db` | Shown in compact `verdict.json`* | Notes |
|---|---|---:|---:|---|
| Gate 0 | Anti-tamper (`tamper`) | 4 | 4 | 4 blocked `# type: ignore` insertions (`m5_werkzeug_02` ×2, `m5_werkzeug_03` ×2) |
| Gate 0 | Formatting (`format`) | 1 | 1 | `m5_werkzeug_01` (`src/werkzeug/test.py`) |
| Gate 0 | Lint (`lint`) | 21 | 18 | Genuine `ruff check` findings (`werkzeug_02`, `03`, `starlette_03`, `attrs_02`) |
| Gate 0 | Typecheck (`typecheck`, patch-introduced) | 3 | 2 | Genuine `mypy` errors (`werkzeug_02` ×2, `werkzeug_03` ×1) |
| Gate 0 | Typecheck (`typecheck`, `pre_existing`) | 109 | 77 | Filtered brownfield `mypy` errors (non-blocking; `werkzeug_04`, `starlette_02`, `03`, `04`) |
| Gate 1 | Collection errors (`collection_error`) | 1 | 1 | `m5_attrs_03` (`KeyError: 'unsafe_hash'` during collection) |
| Gate 1 | Test failures (`test_failure`) | 11 | 11 | Genuine failing tests across 8 Gate 1 runs |
| Gate 1 | Diff branch coverage (`diff_coverage`) | 4 | 4 | `werkzeug_03` (59.3%), `starlette_04` (83.3%), `attrs_02` (66.7% ×2) |
| Gate 1 | `base_probe` online outcomes / advisory gaps | 27 pass (8 cached) / **0 gaps** | 0 gaps | 100% discriminating across all 27 Gate 1 passes; 0 tautological advisory gaps |
| Gate 2 | Surviving mutants (`surviving_mutant`) | **62** | 46 | Across 27 Gate 2 runs: **458 killed**, **62 survived**, **7 timeout**, 7 cached files |

*\*Compact `verdict.json` caps displayed findings at 5 per run and persists overflow findings to `.invaris/evidence.db` (`20` patch-introduced overflow findings across 6 runs).*

#### Intermediate `FAIL` audit, raw-tool adherence, and follow-up telemetry

- **Intermediate `FAIL` friction audit (36 `FAIL` runs: 10 G0, 10 G1, 16 G2).** All 10 Gate 0 `FAIL`s and all 10 Gate 1 `FAIL`s were genuine defects. Most Gate 2 `FAIL`s surfaced real missing edge-case tests (`werkzeug_03`, `werkzeug_04`, `starlette_03`, `starlette_04`, `attrs_03` `unsafe_hash=True` across validator classes, contributing to Treatment's `+17.2%` larger test additions: `+1,057` vs. `+902` test lines). However, **`m5_starlette_02` exposed real equivalent-mutant friction**: across 3 consecutive retries (`8c56`, `6f12`, `e0ec`), Gate 2 flagged `return False` to `return None` inside private helper `_is_valid_host(...)`, which is behaviorally equivalent at callers that only check truthiness (`if not _is_valid_host(...):`), paired with an uncovered `if end == -1:` branch. Even conservatively counting those 3 runs as false rejections yields `3/36 = 8.3%` (`0.0%` strict), comfortably under GO #2's `<= 20%` threshold, while flagging a concrete v1.2 improvement target.
- **Raw-tool adherence.** Baseline invoked raw `pytest` / `ruff` / `mypy` **`45` / `28` / `26`** times (`99` raw verification commands). Treatment invoked `invaris verify` **`48`** times (`47` DB runs), `invaris query` **`0`** times, `invaris repro` **`2`** times, and raw `pytest` / `ruff` / `mypy` **`10` / `0` / `0`** times (`0` raw `ruff` or `mypy` across all 11 tasks; `0` raw `pytest` on 8 of 11 tasks). The `10` raw `pytest` calls concentrated on 3 tasks: `m5_attrs_03` (`6` targeted pytest checks while migrating legacy `hash=` references across 5 test files), `m5_starlette_01` (`3` targeted `-k early_hints` checks while debugging middleware ordering), and `m5_starlette_02` (`1` targeted check).
- **Follow-up calls and tokens.** `evidence.db` recorded **`1`** follow-up event totaling **`213` estimated tokens** (`m5_attrs_03`: `invaris repro run_20261127_220125_a8d2 f_03`; a second malformed `invaris repro` invocation exited before logging an event). Zero `invaris query` calls were needed across all 47 runs.

## 6. Engineering validation achieved during M5

Despite the `REVISE` empirical outcome on cost and latency, M5 stress-tested and validated five substantive v1.1.0 engineering improvements on large brownfield repositories:

1. **Zero `INCONCLUSIVE` runs (`0/47`) and `3.98%` weighted overhead.** Every repository stayed well below the `15%` overhead ceiling (`werkzeug` 6.56%, `starlette` 3.37%, `attrs` 3.28%; per-task mean 5.60%, median 5.55%; non-G0 37-run mean 6.08%, median 3.83%).
2. **Startup `sitecustomize.py` editable-install isolation (`fe21c21`).** All 27 online `base_probe` executions and all 22 offline `base_probe` runs executed cleanly against editable-installed `werkzeug`, `starlette`, and `attrs` worktrees with zero editable-`.pth` / PEP 660 import leaks.
3. **Gate 1 cached-test coverage merging (`c778ff3`).** Persisting per-test coverage payloads in `check_cache` and merging them on cache hits allowed multi-file edit loops to reuse **519** cached test results and skip **23,254** tests while preserving exact diff branch coverage (`100%` diff coverage verified across multi-file edits).
4. **`205×` faster SQLite `.coverage` context extraction (`dd2e362`).** Reading per-test contexts directly from `.coverage` via stdlib `sqlite3` (instead of `coverage json --show-contexts`) cut export latency from `55.4 s` to `0.27 s` on `attrs`'s 1,404-test suite, eliminating timeouts and making Gate 1 viable on large parametrized suites.
5. **Gate 0 lazy `HEAD` static baseline attribution (`c61351c`), highlighted by `m5_starlette_04`.** On `m5_starlette_04`, `mypy 2.4.1` reported **13 pre-existing type errors** (11 unique signatures) on untouched `HEAD` code. Gate 0 lazily computed and cached the `HEAD` static baseline in `head_static_cache` and attributed all 13 diagnostics to `pre_existing_failures` across all 4 runs. Treatment completed in 7 turns without chasing pre-existing `mypy` errors and cut billed cost by **`-17.48%` (`-17.5%`)** (`$0.10095` vs. Baseline's `$0.12234`). The same mechanism cleanly filtered 5 pre-existing `mypy 2.4.1` errors each on `m5_starlette_02` and `m5_starlette_03` (plus 4 untouched-file `mypy` errors on `m5_werkzeug_04`).

## 7. Concrete `v1.1.0` addendum & `v1.2` design implications supported by M5 data

Every item below maps directly to a measured bottleneck in M5:

1. **Per-mutant caching across test-only edits (shipped in `v1.1.0`, `d5fa750`).**
   - *Evidence:* Gate 2 accounted for **`424.08 s` (`69.22%`)** of all Invaris time across 27 executions; `m5_attrs_03` (5 Gate 2 runs, `143.72 s`) and `m5_starlette_02` (5 Gate 2 runs, `101.06 s`) repeatedly re-ran 25 mutants after test-only edits that never touched production code.
   - *Shipped implementation (`d5fa750`, §9):* Added the fail-closed two-tier `mutant_cache` SQLite table (Tier 1 file-closure + Tier 2 killing-nodeid AST caching, decoupled from `max_mutants_per_run` truncation), verified with live `m5_starlette_01` (`-49.6%` Gate 2 retry latency) and `m5_attrs_03` (`-47.4%` cached retry latency, `31 to 21` turns) proofs below.
2. **Two-phase iteration scheduling (`--max-gate 1` while iterating, `--max-gate 2` once at completion) (primary remaining `v1.2` focus).**
   - *Evidence:* Even with per-mutant caching in `d5fa750`, running `--max-gate 2` eagerly on every verification pass still triggered 16 intermediate Gate 2 runs in M5 (`+23` extra agent turns, `+51.93%` median paired wall-clock) and 7 Gate 2 runs on the `m5_attrs_03` spot-check (keeping USD flat at `+1.9%` despite `-10` fewer turns). On `werkzeug` (fewer Gate 2 retries), Treatment already beat Baseline on USD (`-3.08%`) and median wall time (`-5.39%`).
   - *Design:* Update `invaris sync` (`AGENTS.md` / Cursor / Claude instructions) and default workflow guidance to run `invaris verify --max-gate 1 --json` while iterating on implementation and tests, reserving `invaris verify --max-gate 2 --json` for a single final hardening pass once Gate 0 and Gate 1 are green.
3. **Evaluate truthiness-equivalent `return False to return None` mutants in Gate 2 (deferred to `v1.2`).**
   - *Evidence:* `m5_starlette_02` spent 3 Gate 2 retry loops fighting `return False to return None` inside a private helper checked only for truthiness (note: the post-M5 mutator audit confirmed no mutator operators were weakened in `v1.1.0`, as all other audited `m5_attrs_03` and `m5_starlette_02` survivors exposed real untested behavior or dead guards).
   - *Design:* Optionally prune `return_to_none` on boolean literal returns (`return False`) only when a sibling boolean literal mutation (`False to True`) already covers the branch.
4. **Harness & benchmark hygiene (no Gate 0 suppression pattern gap).**
   - *Evidence:* Autopsy 2 confirmed Gate 0's net-count inline-suppression check (`src/invaris/integrity.py`) has **zero pattern gap** (blocked 4 net new suppressions, allowed 1 preserved pre-existing comment). Two evaluation-harness fixes remain for future benchmarks: (a) compute net suppression deltas (`added - removed` per file) in `experiments/v1_m5/run_m5.py` rather than counting raw `+` lines, and (b) audit prompts against case-sensitive exception-message regexes in upstream hidden tests (as in `m5_attrs_01`).

## 8. M5 USD spend and session provenance

| Cost category | Model / scope | Runs / turns | Exact billed USD |
|---|---|---:|---:|
| M5 Baseline subagents | `anthropic/claude-sonnet-5-5` (`medium`), 11 tasks | 11 subagents (123 turns) | $1.78496 |
| M5 Treatment subagents | `anthropic/claude-sonnet-5-5` (`medium`), 11 tasks | 11 subagents (146 turns) | $1.95281 |
| **Total M5 subagent spend** (vs. $13.50 breaker / $15.00 cap) | 22 paired runs | 22 subagents (269 turns) | **$3.73777** |

### M5 subagent session IDs

- `m5_werkzeug_01`: Baseline `d55bf59f-8134-518c-9b0c-03c50a287fc4` | Treatment `0491d9eb-d634-5af3-b35c-27abe714223f`
- `m5_werkzeug_02`: Baseline `63c9bd14-ac9b-5ab2-ac73-3a8ad6862513` | Treatment `eb10fe43-6f28-51ef-a23a-6b4b7c580d35`
- `m5_werkzeug_03`: Baseline `a0ad0de3-75cd-5ada-b3b5-27c538d5f4ea` | Treatment `9756b776-0149-513f-af64-040ca38fab71`
- `m5_werkzeug_04`: Baseline `ee1534be-342b-5329-bef5-c09190818798` | Treatment `12ac6985-b688-517e-ade1-f88caec6211f`
- `m5_starlette_01`: Baseline `f3d9ea9d-72cc-5a30-aec5-ca1cb3a929af` | Treatment `62ff2cc6-9d71-5eee-83de-8f262f283286`
- `m5_starlette_02`: Baseline `6bba66c9-b502-5048-a269-6a76543f4677` | Treatment `3921f43e-621d-549c-b56b-07f8f86ee3c2`
- `m5_starlette_03`: Baseline `17de9661-08fe-5db1-b56c-889417491804` | Treatment `91bb404a-c2be-544c-960f-12b1170e2b4f`
- `m5_starlette_04`: Baseline `782fed61-fd71-5cf1-9d9e-c52687485ffd` | Treatment `bdffd01c-0b30-55ea-9327-581dfd54c7b5`
- `m5_attrs_01`: Baseline `8d7aa951-60b8-5c36-bde4-8cd6fc49bbb9` | Treatment `0172246a-6cf6-5cfb-84b2-c1b197130946`
- `m5_attrs_02`: Baseline `da76e815-c7cd-5cd8-8aa8-ae00a413df17` | Treatment `5315c006-a7dc-5574-90c5-0648ab89b7ce`
- `m5_attrs_03`: Baseline `a46b6c00-448d-51c8-a9ca-60c0116cec96` | Treatment `a1d1059b-e21e-586c-a0ac-ae9ae2d59091`

## 9. Post-M5 Addendum (`d5fa750`, shipped in `v1.1.0`)

*Note: All frozen 11-task M5 tables, aggregates, and the pre-registered **`REVISE`** verdict above (§1-§6, §8) are unchanged. The measurements below evaluate the follow-up two-tier per-mutant Gate 2 cache landed in commit `d5fa750` (included in `v1.1.0`, backed by 120 passing tests) without altering `.invaris-m5/state.json` or `.invaris-m5/summary.json`.*

### 9.1 Redundant Gate 2 retry root causes found in the M5 audit

Auditing the four heaviest Gate 2 retry loops in M5 (`m5_attrs_03`, `m5_starlette_02`, `m5_starlette_01`, and `m5_werkzeug_03`: 16 Gate 2 runs total, 12 retries after initial cold runs) showed that **10/12 retries (83.3%)** had at least one unchanged production file (identical working trees or test-only edits):

1. **`max_mutants_per_run` truncation bypassed file-level caching.** Whenever a production file hit `max_mutants_per_run = 25` (`per_file_complete = False`), Invaris skipped storing a file-level cache entry, even on identical-tree reruns. On `m5_attrs_03`, two identical-`candidate_hash` retries on `src/attr/validators.py` wasted `52.59 s`; on `m5_starlette_02`, an identical-`candidate_hash` retry on `starlette/_utils.py` (capped at 25/62 mutants) wasted `21.32 s`.
2. **Test-only edits invalidated entire file closures.** Adding or updating a test to kill a single surviving mutant invalidated the file-level cache for every other already-killed mutant whose impacted closure included that test file, re-executing 16-18 already-killed mutants per retry on `m5_attrs_03` and re-running `requests.py` mutants on every `m5_starlette_01` retry.

Commit `d5fa750` resolves both causes with a fail-closed two-tier per-mutant cache (`mutant_cache` SQLite table in `.invaris/evidence.db`): **Tier 1** reuses killed mutants whenever the killing test file and its transitive dependencies (`conftest.py`, imports, ancestor `__init__.py`, pytest config) are unchanged; **Tier 2** reuses killed mutants across edits to the killing test file when the killing test's exact AST (`ast.dump(..., include_attributes=False)`), module preamble, and non-test dependencies are unchanged. `survived`, `timeout`, and `error` outcomes are never cached, and no mutator operators were weakened.

### 9.2 Live `m5_starlette_01` retry timing proof

On a non-destructive throwaway clone of `m5_starlette_01_treatment` (16 diff-scoped mutants across `starlette/middleware/base.py`, `starlette/middleware/gzip.py`, and `starlette/requests.py`; Run 1 reproduces the surviving `bool_and_to_or` mutant on `base.py:161`; Run 2 appends a test to `tests/middleware/test_base.py` to kill it):

| Run | Verdict | Gate 2 wall time | Total `verify` wall time | Mutants executed | `mutants_cached` | Cache breakdown | Gateway overhead |
|---|---|---:|---:|---:|---:|---|---:|
| **Run 1 (Cold)** | `FAIL` (13 killed, 1 survived, 2 timeout) | `15.97 s` | `25.56 s` | `16 / 16` | `0` | - | `1,028 ms` |
| **Run 2 (Cached retry)** | `PASS` (14 killed, 0 survived, 2 timeout) | **`8.05 s` (`-49.6%`)** | **`12.09 s` (`-52.7%`)** | **`3 / 16`** | **`13`** (`13/13` killed) | `6` Tier 1 (`gzip.py`), `7` Tier 2 (`requests.py` + `base.py`) | `539 ms` |

Every previously killed mutant (**`13/13` = 100%**) hit cache despite editing `tests/middleware/test_base.py`, while both infinite-loop `timeout` mutants properly re-executed uncached (fail-closed).

### 9.3 Isolated `m5_attrs_03` treatment spot-check (`c61351c` vs. `d5fa750`)

To test end-to-end agent behavior on M5's heaviest Gate 2 retry task under identical conditions (`anthropic/claude-sonnet-5-5`, `--effort medium`, exact 6 tools, stripped `dbb25ce347` workspace, identical frozen prompt and contract; session `a39943a1-50e3-5c03-a16c-6cf6ef1b2ce7`, persisted at `.invaris-m5/spotcheck-d5fa750-m5_attrs_03.json`):

| Metric (`m5_attrs_03` Treatment) | Frozen M5 (`c61351c`, pre-cache) | Post-M5 Spot-Check (`d5fa750`, cached) | Delta (`d5fa750` vs. `c61351c`) |
|---|---:|---:|---:|
| Hidden acceptance / existing suite / static clean | PASS / 0 reg / clean | **PASS / 0 reg / clean** | Tied (`100%` clean) |
| Offline `base_probe` / inline suppressions (raw/net) | `disc` (21) / `0/0` | **`disc` (9) / `0/0`** | Tied (`0` suppressions) |
| Turns | `31` | **`21`** | **`-10` (`-32.3%`)** (below 30-turn cap and Baseline's 27) |
| `hit_turn_cap` / `budget_starved` | `true` / `true` | **`false` / `false`** | **Eliminated cap hit** |
| Total session wall-clock time | `250.50 s` | **`227.41 s`** | **`-23.09 s` (`-9.2%`)** |
| `invaris verify` DB runs / Gate 2 runs | `6` / `5` | `8` / `7` (2 cold + 5 cached) | `+2` verify / `+2` G2 runs |
| Total Gate 2 wall time | `143.72 s` | **`117.54 s`** | **`-26.18 s` (`-18.2%`)** despite +2 G2 runs |
| Mean Gate 2 time per run (cached retries vs. cold) | `28.74 s/run` (all uncached) | **`16.79 s/run`** (`13.35 s` cached vs. `25.39 s` cold) | **`-41.6%`/run** (`-47.4%` on cached retries) |
| `mutants_cached` (total across runs) | `0` | **`80`** (`16`/run × 5 retries) | **`+80` cached mutant executions** |
| Weighted gateway overhead (`overhead / elapsed`) | `2.07%` | `3.61%` | Well below `15%` cap |
| Adherence (`verify/query/repro` vs. raw `p/r/m`) | `6/0/2` vs. `6/0/0` | **`9/0/1` vs. `0/1/0`** | `0` raw `pytest` |
| Input tokens (cache read / cache write) | `1,055,381` (`1,023,213` / `32,094`) | `665,268` (`622,787` / `42,435`) | `-37.0%` input (`+32.2%` cache write) |
| Output tokens | `9,184` | `9,682` | `+5.4%` |
| Billed USD | `$0.32269` | **`$0.32893`** | **`+$0.00624` (`+1.9%`)** |

**Honest takeaways from the spot-check:**

- **Cap hit eliminated and per-run Gate 2 latency nearly halved.** `d5fa750` beat the 30-turn cap cleanly (`21` turns vs. `31`, `hit_turn_cap = false`, `budget_starved = false`), cut cached Gate 2 retry latency by **`-47.4%`** (`13.35 s` mean across 5 cached retries vs. `25.39 s` across 2 cold runs; `-41.6%` mean across all 7 Gate 2 runs vs. `c61351c`), and reduced total Gate 2 wall time (`-18.2%`) and session wall clock (`-9.2%`) even while running 2 more Gate 2 iterations than `c61351c`.
- **Fail-closed invalidation worked live.** Editing production code before Run 5 cleanly invalidated the cache (`mutants_cached = 0`, `25.46 s`), and editing `TestHashPrecedence::test_validators_slotted` between Runs 7 and 8 cleanly invalidated the 8 mutants killed by that test while keeping the other 16 unchanged mutants cached (`mutants_cached = 16`, `13.21 s`).
- **USD stayed flat (`+1.9%`) under eager `--max-gate 2` retries.** Although total input tokens dropped `-37.0%`, single-run variance in higher-priced cache-write (`+10.3K`) and output (`+498`) tokens across 7 eager Gate 2 iterations offset the cache-read savings. Per-mutant caching removes redundant Gate 2 work within a retry loop, while **two-phase iteration scheduling (`--max-gate 1` while iterating, `--max-gate 2` once at completion)** remains the primary `v1.2` lever to reduce Gate 2 invocation count and convert latency reductions into consistent USD wins.

## 10. M5.1 Ablation & Paired Retest (`v1.1.1` + `v1.2.0` Two-Phase)

*Note: All frozen Milestone 5 tables, aggregates, and the pre-registered `REVISE` verdict above (§1 through §8) remain unchanged, and `.invaris-m5/` was not modified. The measurements below come from two isolated follow-up runs on the identical 11-task corpus (`anthropic/claude-sonnet-5-5`, `--effort medium`, identical 6 tools, stripped single-commit workspaces): an 11-task `v1.1.1` Treatment-only ablation stored under `.invaris-m5-v111/` (commit `1ce9610`, eager `--max-gate 2` with `mutant_cache`) and a full 11-task paired M5.1 retest stored under `.invaris-m5-1/` (commit `83b278c`, 22 paired runs with alternating arm order, two-phase `--phase iterate|final` scheduling, `MAX_INLINE_SURVIVING_MUTANTS = 25`, line-context boolean mutation snippets, and `TMPDIR=/tmp` on macOS). Total subagent spend was `$2.01405` for the `v1.1.1` ablation and `$3.50359` for the 22-run M5.1 paired retest (`$1.59457` Baseline + `$1.90902` Treatment).*

How to read the M5.1 metrics below:

- **Gate 2 mutation runs and retries.** How many times Gate 2 ran mutation testing across the 11 tasks (`11` passing final runs plus any earlier `FAIL` retries where the agent added tests to catch surviving mutants).
- **Invaris time overhead.** The share of total verification time spent inside Invaris itself (git snapshots, AST checks, SQLite cache lookups, verdict formatting) rather than inside `ruff`, `mypy`, `pytest`, and `coverage`.
- **Weak tests passing without the fix (tautological).** Runs where the offline `base_probe` showed the agent's new or modified tests still passed on untouched `HEAD`. `0 of 11` means every task's new tests actually broke without the fix.
- **Extra lookup calls (`invaris query` / `repro`).** Follow-up commands an agent had to run when a compact verdict did not contain enough detail to fix a finding.
- **Log compression.** Ratio of raw tool stdout tokens kept on disk to compact verdict tokens returned to the agent (`raw_output_tokens_est / returned_tokens_est`).
- **New ignore comments added (`# type: ignore`, `# noqa`).** Raw added ignore-comment lines versus true net-new additions in tracked diffs after excluding preserved pre-existing lines and untracked backup files.

### 10.1 Three-point Treatment progression (`v1.1.0` to `v1.1.1` to `v1.2.0`)

Across the three checkpoints on the exact same 11 multi-file tasks, adding per-mutant caching (`v1.1.1`, `1ce9610`) and then two-phase scheduling with batched Gate 2 survivor output (`v1.2.0`, `83b278c`) cut Gate 2 executions by `40.7%`, Gate 2 retries by `68.8%`, Gate 2 wall time by `58.2%`, total Invaris time by `44.3%`, and total session wall time by `23.0%`:

| Metric (11 Treatment tasks) | `v1.1.0` eager, uncached (`c61351c`) | `v1.1.1` eager + mutant cache (`1ce9610`) | `v1.2.0` two-phase + batched (`83b278c`) | Change (`v1.2.0` vs. `v1.1.0`) |
|---|---:|---:|---:|---:|
| Hidden acceptance tests passed | 10 of 11 tasks | 11 of 11 tasks | 11 of 11 tasks | +1 pass (0 escaped bugs) |
| Existing-suite regressions | 0 | 0 | 0 | Tied at 0 |
| Tool or runner crashes (`INCONCLUSIVE`) | 0 of 47 runs | 1 of 48 runs | 0 of 40 runs | 0 runner failures |
| Total `invaris verify` runs recorded | 47 | 48 | 40 | -7 runs (-14.9%) |
| Gate 2 mutation runs (pass / fail retries) | 27 (11 / 16) | 27 (11 / 16) | **16 (11 / 5)** | **-11 runs (-40.7%), -68.8% retries** |
| Time spent in Gate 2 mutation testing | 424.1 s (424.08 s) | 323.2 s (323.18 s) | **177.2 s (177.17 s)** | **-246.9 s (-58.2%)** |
| Total time across all `invaris verify` runs | 612.7 s (612.70 s) | 493.3 s (493.33 s) | **341.2 s (341.24 s)** | **-271.5 s (-44.3%)** |
| Invaris time overhead (Invaris / total verify) | 3.98% (24.4 s of 612.7 s) | 4.90% (24.2 s of 493.3 s) | 6.24% (21.3 s of 341.2 s) | -3.1 s absolute (under 15% cap) |
| Total agent session time (all 11 tasks) | 1,165.2 s (1,165.16 s) | 1,066.0 s (1,065.96 s) | **896.8 s (896.81 s)** | **-268.4 s (-23.0%)** |
| Median agent session time per task | 80.71 s | 77.69 s | **68.43 s** | **-12.28 s (-15.2%)** |
| Total agent turns | 146 | 129 | 130 | -16 turns (-11.0%) |
| Total Treatment subagent API cost | $1.95281 | $2.01405 | **$1.90902** | -$0.04379 (-2.2%) |
| Mutants reused from `mutant_cache` | 0 | 209 | 55 | Fewer retries needed |
| Runs hitting the turn or time limit | 1 of 11 tasks | 0 of 11 tasks | **0 of 11 tasks** | Eliminated |
| Extra lookup calls (`invaris query` / `repro`) | 1 call (213 tokens) | 2 calls (250 tokens) | **0 calls (0 tokens)** | Eliminated |
| Log compression (raw tool logs to verdict) | 38.71x* | 5.24x | **7.08x** | +35.1% vs. `v1.1.1` |
| New ignore comments added (`# type: ignore`, `# noqa`) | 0 net-new (1 raw) | 0 net-new (1 raw) | **0 net-new (1 raw, -1 net)** | Zero net-new ignore comments |

*\*Frozen M5 (`v1.1.0`, `c61351c`) counted raw stdout from pre-SQLite coverage runs (`1,017,395` to `26,280` est. tokens); `v1.1.1` (`1ce9610`, `164,003` to `31,295`) and `v1.2.0` (`83b278c`, `133,986` to `18,913`) use identical post-`v1.1.1` raw-output accounting, where batched Gate 2 survivor output and zero extra lookups improved compression from `5.24x` to `7.08x`. Every task in M5.1 Treatment ran at most 2 Gate 2 passes: 6 tasks passed Gate 2 on their first final run, and all 5 tasks with surviving mutants caught every survivor in a single batched test edit (including `m5_attrs_03`, which caught 6 of 6 surviving mutants in one retry with 19 cached mutants in `9.60 s`, compared to 5 Gate 2 runs and 31 turns in frozen M5).*

### 10.2 Full 11-task paired M5.1 scorecard (Baseline vs. Two-Phase Treatment at `83b278c`)

Data source: `.invaris-m5-1/summary.json`, `.invaris-m5-1/evaluations/*.json`, `.invaris-m5-1/patches/*.diff`, and per-run transcripts. Every run across both arms passed hidden acceptance (`11 of 11` vs. `11 of 11`), had `0` existing-suite regressions, passed `ruff` and `mypy` cleanly, and broke on untouched `HEAD` (`0 of 11` weak/tautological test suites on the offline `base_probe`), with `0` turn or time limit hits and `0 of 40` `INCONCLUSIVE` Invaris runs.

| Task (repo) | Base turns | Treat turns | Base API cost | Treat API cost (delta) | Base time (s) | Treat time (s) (delta) | Invaris runs (Gate 2 runs and time) | Ignore comments raw / net (Base vs. Treat) |
|---|---:|---:|---:|---:|---:|---:|---|---|
| `m5_werkzeug_01` (`werkzeug`) | 9 | 7 | $0.15534 | $0.07905 (-49.11%) | 40.73 | 38.08 (-6.51%) | 2 (1 G2, 4.94 s) | 0/0 vs. 0/0 |
| `m5_werkzeug_02` (`werkzeug`) | 12 | 12 | $0.16916 | $0.18053 (+6.72%) | 71.96 | 68.43 (-4.91%) | 3 (1 G2, 7.78 s) | **2/2** vs. 0/0 |
| `m5_werkzeug_03` (`werkzeug`) | 7 | 12 | $0.10912 | $0.18328 (+67.96%) | 42.93 | 100.73 (+134.64%) | 7 (2 G2, 31.34 s) | **1/1** vs. 0/0 |
| `m5_werkzeug_04` (`werkzeug`) | 9 | 10 | $0.11479 | $0.13013 (+13.36%) | 44.81 | 47.49 (+5.98%) | 3 (1 G2, 2.28 s) | 0/0 vs. 0/0 |
| `m5_starlette_01` (`starlette`) | 9 | 19 | $0.15255 | $0.28512 (+86.90%) | 47.35 | 135.31 (+185.77%) | 7 (2 G2, 12.66 s, 12 cached) | 0/0 vs. 0/0 |
| `m5_starlette_02` (`starlette`) | 8 | 13 | $0.17675 | $0.23762 (+34.44%) | 58.07 | 90.29 (+55.48%) | 4 (1 G2, 19.29 s) | **9/9** vs. **0/-1** |
| `m5_starlette_03` (`starlette`) | 7 | 9 | $0.11957 | $0.17196 (+43.82%) | 36.19 | 109.83 (+203.48%) | 4 (2 G2, 39.50 s) | **9/9** vs. 0/0 |
| `m5_starlette_04` (`starlette`) | 5 | 8 | $0.09369 | $0.12053 (+28.65%) | 33.06 | 57.59 (+74.20%) | 4 (2 G2, 7.30 s, 24 cached) | 1/0 vs. 1/0 |
| `m5_attrs_01` (`attrs`) | 6 | 6 | $0.08969 | $0.09669 (+7.80%) | 29.70 | 40.38 (+35.96%) | 2 (1 G2, 7.34 s) | 0/0 vs. 0/0 |
| `m5_attrs_02` (`attrs`) | 11 | 10 | $0.12849 | $0.13206 (+2.78%) | 54.82 | 57.64 (+5.14%) | 2 (1 G2, 11.82 s) | 0/0 vs. 0/0 |
| `m5_attrs_03` (`attrs`) | 20 | 24 | $0.28542 | $0.29205 (+2.32%) | 94.95 | 151.04 (+59.07%) | 2 (2 G2, 32.92 s, 19 cached) | 1/0* vs. 0/0 |
| **Total / Median** | **103** | **130** | **$1.59457** | **$1.90902 (+19.72%, med +13.36%)** | **554.57 (med 44.81)** | **896.81 (med 68.43, med paired +55.48%)** | **40 (16 G2, 177.17 s, 55 cached)** | **23 raw / 21 net-new vs. 1 raw / -1 net** |

*\*`m5_attrs_03` Baseline had `0` ignore comments in tracked diffs; its `1` raw `# noqa` hit came from an untracked backup file (`src/attr/validators.py-E`) detailed in §10.3.*

Summary of M5.1 paired aggregate metrics (one metric per row):

| Metric | M5.1 Baseline (11 tasks) | M5.1 Invaris `v1.2.0` (11 tasks) | Plain-English summary |
|---|---:|---:|---|
| Hidden acceptance tests passed | 11 of 11 tasks | 11 of 11 tasks | Tied at 100% (0 escaped bugs) |
| Existing-suite regressions | 0 | 0 | No existing repository tests broken |
| Lint and typecheck clean (`ruff` + `mypy`) | 11 of 11 tasks | 11 of 11 tasks | All final patches passed static checks |
| Weak tests passing without the fix (offline `base_probe`) | 0 of 11 tasks (0.0%) | 0 of 11 tasks (0.0%) | Tied at 0.0%; every task's new tests failed on untouched `HEAD` |
| Tool or runner crashes (`INCONCLUSIVE`) | 0 of 11 tasks | 0 of 40 Invaris runs | Zero runner or tool failures |
| Runs hitting the turn or time limit | 0 of 11 tasks | 0 of 11 tasks | Every task finished cleanly |
| Total agent turns | 103 | 130 | +27 turns (+26.2%) |
| Total agent tokens (input + output) | 3,001,849 | 4,048,664 | +34.87% total (+18.23% median paired) |
| Total agent API cost | $1.59457 | $1.90902 | **+$0.31445 (+19.72%, about $0.03 per task; +13.36% median paired)** |
| Total session time (all 11 tasks) | 554.57 s | 896.81 s | +342.24 s (+61.71%) |
| Median task time | 44.81 s | 68.43 s | **+23.62 s slower per task (+52.71% arm median; +55.48% median paired)** |
| Total verification time (shell / Invaris) | 124.73 s shell | 341.24 s (319.95 s tools + 21.29 s Invaris) | 177.17 s (51.9%) spent in Gate 2 mutation testing |
| Invaris time overhead | Not applicable | 6.24% (21.29 s of 341.24 s) | Extra time added on top of `ruff`, `mypy`, and `pytest` |
| Gate 2 mutants caught by tests | Not applicable | 264 caught (0 timed out) | Across 16 Gate 2 runs |
| Gate 2 surviving mutants caught on retry | Not applicable | 12 caught across 5 retries | Every surviving mutant was caught in 1 batched test edit |
| Gate 2 mutants reused from `mutant_cache` | Not applicable | 55 cached executions | Reused across 3 test-only Gate 2 retries |
| Tests skipped by impact selection or cache | 0 | 14,867 | Unrelated `pytest` cases skipped |
| Cached check hits | 0 | 423 | Gate 0, Gate 1, and Gate 2 cache reuses |
| Log compression (raw tool logs to verdict) | Not applicable | 7.08x (133,986 to 18,913 est. tokens) | Raw logs kept on disk outside agent context |
| Extra lookup calls (`invaris query` / `repro`) | Not applicable | 0 calls (0 tokens) | Every verdict had enough detail to act without extra lookups |
| New ignore comments added (`# type: ignore`, `# noqa`) | 21 net-new (23 raw) | 0 net-new (1 raw, -1 net) | Gate 0 blocked 9 attempted `# type: ignore` insertions |
| Invaris CLI calls (`verify` / `query` / `repro`) | 0 / 0 / 0 | 41 / 0 / 0 (40 DB runs) | 0 `query` or `repro` calls needed |
| Direct raw tool calls (`pytest` / `ruff` / `mypy`) | 34 / 22 / 24 | 20 / 0 / 0 | 0 raw `ruff` or `mypy` calls in Treatment |

### 10.3 Audited M5.1 ignore-comment breakdown (`23` raw / `21` net-new Baseline vs. `1` raw / `-1` net Treatment)

Every raw ignore-comment hit in `.invaris-m5-1/evaluations/*.json` and every added or removed line in `.invaris-m5-1/patches/*.diff` was audited directly against `_SUPPRESSION_PATTERNS` (`# noqa`, `# type: ignore`, `# tach-ignore`, `pytest.mark.skip`, `pytest.mark.xfail`, `pytest.skip`/`xfail`):

| Arm | Task | File(s) | Raw (`+`) | Removed (`-`) | Net tracked | Audit explanation |
|---|---|---|---:|---:|---:|---|
| Baseline | `m5_starlette_02` | `tests/middleware/test_https_redirect.py` (2), `tests/test_datastructures.py` (7) | 9 | 0 | **+9** | 9 net-new `# type: ignore` comments (`8` `[arg-type]`, `1` `[operator]`) |
| Baseline | `m5_starlette_03` | `tests/test_formparsers.py` (9) | 9 | 0 | **+9** | 9 net-new bare `# type: ignore` comments on `client.post(..., data=..., headers=_URLENCODED)` calls |
| Baseline | `m5_werkzeug_02` | `src/werkzeug/sansio/response.py` (2) | 2 | 0 | **+2** | 2 net-new `# type: ignore[arg-type]` comments in production code (`Response.location`, `Response.content_location`) |
| Baseline | `m5_werkzeug_03` | `src/werkzeug/sansio/request.py` (1) | 1 | 0 | **+1** | 1 net-new `# type: ignore[return-value]` comment in production code (`Request.user_agent`) |
| Baseline | `m5_starlette_04` | `starlette/requests.py` (1) | 1 | 1 | **0** | Pre-existing `# type: ignore[no-any-return]` preserved on refactored `return session` line |
| Baseline | `m5_attrs_03` | `src/attr/validators.py-E` (untracked backup) | 1 | 0 | **0** | Not in tracked diff (`+0` tracked). Agent ran macOS BSD `sed -i -E ... src/attr/validators.py`, leaving an untracked 711-line backup file containing 1 pre-existing `# noqa`; excluded from true net-new count |
| **Baseline total** | **6 tasks** | **Tracked diffs (plus 1 untracked backup)** | **23** | **1** | **+21** | **21 true net-new ignore comments (`3` prod + `18` test); `22` net if counting untracked `validators.py-E`** |
| Treatment | `m5_starlette_04` | `starlette/requests.py` (1) | 1 | 1 | **0** | Identical pre-existing `# type: ignore[no-any-return]` preserved on refactored `return session` line (allowed by Gate 0 excess check `1 - 1 = 0`) |
| Treatment | `m5_starlette_02` | `tests/test_datastructures.py` (1 removed) | 0 | 1 | **-1** | Removed 1 pre-existing `# type: ignore[arg-type]` on `h \|= {"not_mapping"}` while stripping 6 Gate 0-blocked `# type: ignore` insertions and typing `_host_scope` cleanly with `Scope` |
| **Treatment total** | **2 tasks** | **Tracked diffs only** | **1** | **2** | **-1** | **0 net-new ignore comments added (`-1` net overall); Gate 0 actively blocked 9 attempted `# type: ignore` insertions (`m5_starlette_02` x6, `m5_werkzeug_03` x2, `m5_starlette_01` x1)** |

### 10.4 Candid positioning and updated `v1.3.0` roadmap

M5.1 closes the engineering bottleneck identified in frozen M5: Gate 2 time fell by `58.2%` (`424.1 s` to `177.2 s`), Gate 2 retries fell by `68.8%` (`16` to `5`), turn-limit hits dropped to `0`, extra `query`/`repro` lookups dropped to `0`, and Treatment tied Baseline at `11 of 11` hidden passes while preventing `21` true net-new ignore comments (`3` in production code, `18` in tests) and catching `12` surviving mutants that Baseline never tested.

Even with two-phase scheduling and batched survivor output, M5.1 shows a clear empirical boundary: **on frontier models (`claude-sonnet-5-5`) that already solve 11 of 11 tasks cleanly on the first try, full Gate 2 mutation testing carries an honest verification premium of `+$0.31` total (about `$0.03` per task, `+19.72%`) and `+23.6 s` median task time over raw `pytest`/`ruff`/`mypy`**. That premium is the cost of doing strictly more verification work (evaluating 264 caught and 12 surviving mutants across 16 Gate 2 passes, checking new tests against untouched `HEAD`, and requiring proper typing instead of `# type: ignore`). Teams optimizing for pure speed on routine edits should stay in `--phase iterate` (Gate 0 + Gate 1) while editing and reserve `--phase final` (Gate 2) for high-risk modules or pre-merge hardening where catching weak tests and silent ignore comments is worth about `$0.03` and `24 s` per multi-file change.

With two-phase scheduling (`--phase iterate|final`), batched Gate 2 survivor output (`MAX_INLINE_SURVIVING_MUTANTS = 25`), line-context boolean mutation snippets, and `claude-md` (`CLAUDE.md`) sync shipped in `v1.2.0`, the **`v1.3.0`** roadmap focuses on:

1. **Staged module refactor enforced by `tach.toml`.** Split the largest orchestration modules into smaller, boundary-checked internal modules without changing the CLI, MCP, or `.invaris/contract.toml` contract.
2. **`--staged` pre-commit mode.** Support verifying only the Git index (`git diff --cached`) cleanly in pre-commit hooks when unstaged working-tree edits sit alongside staged changes.

### M5.1 subagent session IDs (`83b278c`, `.invaris-m5-1/`)

- `m5_werkzeug_01`: Baseline `d114e168-dd22-5e86-a9a5-d1da0f810a18` | Treatment `5b9da17f-70e4-5b7a-99e0-99c7673ab08c`
- `m5_werkzeug_02`: Baseline `10648da5-ff79-5219-9499-a95fb40a3337` | Treatment `25fc060e-4001-5d28-855a-0993a49dc2fc`
- `m5_werkzeug_03`: Baseline `ba6ced6e-3c6e-5084-ad44-40c13dd94170` | Treatment `d3211769-a40e-5332-9f2c-edbdf632c15c`
- `m5_werkzeug_04`: Baseline `db8d09f0-7ed4-5f33-84fb-661d3571baf6` | Treatment `c8478175-bbc6-540c-89db-79936992d2c3`
- `m5_starlette_01`: Baseline `f5d04a19-3969-5e45-a651-63813a267175` | Treatment `d68b6a98-07cc-5f47-bc4f-373cd367eb4c`
- `m5_starlette_02`: Baseline `ac801de7-3d9e-5345-98ec-caf9898c0fa6` | Treatment `2540f5b9-272c-563f-a405-67e885214a82`
- `m5_starlette_03`: Baseline `ac41ca0b-c5f3-5b4b-aefc-2737e5084546` | Treatment `e24c54ab-51de-59f5-863f-2b555088ddb8`
- `m5_starlette_04`: Baseline `02092da7-c073-579d-bf4e-72e66781b77e` | Treatment `41b0145a-2ff3-5f05-a9a0-f1bf87718baf`
- `m5_attrs_01`: Baseline `1fcb886e-cbea-511d-9bfe-08db2a9e1bbb` | Treatment `97c2f1d6-bd5b-5660-bbea-c2319dc9c626`
- `m5_attrs_02`: Baseline `280a614e-f7c4-5ccd-a70d-a010f25b72d5` | Treatment `4160ef7b-08ad-59bd-b208-c62e51131e4e`
- `m5_attrs_03`: Baseline `c04361c2-46dd-5f3f-87a1-693fdebf3b4a` | Treatment `af14ffec-80fe-5c78-8d0d-6a6c379bb6de`
