# Invaris v1 Milestone 4.1 paired evaluation results

- **Evaluated commit.** `44e8dcd` (`invaris v1: eliminate pytest ARG_MAX across Gates 1/2/HEAD, trim overhead, add M4 batch mode`)
- **Pre-registered protocol.** `docs/v1/m4-protocol.md` (9 frozen tasks, 18 paired runs, alternating arm order: Baseline then Treatment on odd tasks, Treatment then Baseline on even tasks)
- **Pinned model and effort.** `anthropic/claude-sonnet-5-5`, `--effort medium`, identical across Baseline and Treatment, fresh non-forked subagent per run
- **Tool parity.** `--tools read edit write grep glob shell` (identical 6 tools in both arms)
- **Locked Treatment interface.** Workspace-scoped CLI (`.venv/bin/invaris verify --max-gate 2 --json`, `.venv/bin/invaris query`, `.venv/bin/invaris repro`) plus synced `AGENTS.md`
- **Artifact isolation.** All M4.1 transcripts, patches, evaluations, and `summary.json` live under gitignored `.invaris-m4/m4_1/`. Prior Stage 0 (`.invaris-m4/stage0-archive/`) and M4 Stage 1 (`.invaris-m4/`) outputs stay untouched on disk.
- **Budget guardrails.** Fresh $5.00 USD circuit breaker and $6.00 USD hard subagent cap (`--prior-spent-usd 0`). Actual subagent spend was $1.3761 (22.9% of hard cap, circuit breaker not tripped).
- **Formal pre-registered verdict.** `GO`. All four pre-registered GO conditions in `docs/v1/m4-protocol.md` §6 passed, and zero STOP rules triggered.

## 1. Summary

After the M4 `STOP` verdict (`9c4ff4b`, caused by Gate 1 `ARG_MAX` errors on heavily parametrized suites), commit `44e8dcd` removed `argv` nodeid expansion across Gates 1, 2, and `HEAD` attribution (`src/invaris/pytest_targets.py`, `src/invaris/_plugins/invaris_gate1_plugin.py`), cut per-run gateway overhead, and added batch execution. M4.1 re-ran all 18 paired sessions on the same frozen 9-task corpus under `docs/v1/m4-protocol.md`.

Key results:

- **Zero `INCONCLUSIVE` or runner failures (0 of 15 Invaris runs across 9 tasks).** This dropped from 4 of 9 tasks (13 of 20 runs) in M4. All 9 Treatment tasks cleared Gates 0 through 2 with 100% tool adherence (0 raw `pytest`, `ruff`, or `mypy` calls across all 9 Treatment sessions) and 0 follow-up calls or tokens.
- **Quality parity and stronger Gate 2 tests.** Both arms passed 9 of 9 hidden acceptance tests (0 escaped bugs), had 0 existing-suite regressions, left 9 of 9 repos static clean (`ruff check`, `ruff format --check`, `mypy src`), added 0 inline suppressions or skips, and hit 0 turn or wall-clock caps. Invaris returned 6 intermediate `FAIL` verdicts (2 Gate 0, 2 Gate 1, 2 Gate 2). All 6 catches were genuine (0.0% false-rejection rate), including 2 Gate 2 `surviving_mutant` catches (`m4_click_01` and `m4_click_02`) that prompted Treatment to add behavioral regression tests that Baseline omitted.
- **Billed USD reduction of 17.64%.** Treatment lowered total subagent spend from $0.7546 (Baseline) to $0.6215 (-17.64%), from fewer cache-write tokens (-22.56%) and output tokens (-14.58%) across 58 turns vs. 60. Median paired wall-clock time improved by 6.02% (arm median 24.99 s vs. 33.70 s, -25.85%).
- **Gateway overhead under 15% on every repo and metric.** Weighted `invaris_overhead_ms / total_elapsed_ms` fell from 21.2% in M4 to 4.92% (9,772 ms / 198,464 ms). Every repository stayed below 15%: `pluggy` 12.74%, `packaging` 8.95%, and `click` 3.60%. The unweighted arithmetic mean across all 15 runs (including two 0.4 s Gate 0 fast-fails) was 14.88%.
- **Caveats (detailed in §6).** First, excluding Task 1 (`m4_pluggy_01`, where Baseline paid a cold 25.0K prompt-cache write on the first launched session), the 8-task total USD delta is -8.79%, the median paired USD delta across all 9 tasks is -11.01%, total tokens fell 7.66%, and median paired tokens rose 3.09%. Second, sequential Gate 2 mutation testing on `click` increased total summed wall-clock time (398.4 s vs. 307.4 s, +29.6%), driven by `m4_click_02` (127.2 s vs. 31.3 s). Third, in `m4_click_01:treatment`, running bare `ruff format` reformatted 12 files outside `src/` and `tests/` (`+99/-79` lines).

## 2. Per-task results (9 tasks, 18 paired runs)

How to read the metrics in these tables:

- **Hidden acceptance pass (`Hid`) and regressions (`Reg`).** Whether the final patch passed the upstream hidden acceptance tests and left all existing repository tests passing (`0` regressions).
- **False rejections (`final` / `int.`).** How often Invaris returned a bogus `FAIL` verdict on a valid patch. `final` counts tasks blocked from finishing by a false `FAIL` (0 of 9); `int.` counts intermediate `FAIL` verdicts during iteration where inspection found no real bug or missing test (0 of 6 `FAIL`s).
- **Invaris overhead (`Ov %`).** The share of verification time spent inside Invaris itself (git snapshots, AST checks, SQLite cache lookups, verdict formatting) rather than inside `ruff`, `mypy`, `pytest`, and `coverage`. Weighted overhead sums `invaris_overhead_ms` across all runs and divides by total `elapsed_ms` (`9,772 ms / 198,464 ms = 4.92%`).
- **Tests skipped.** `pytest` test cases skipped by Gate 1 impact selection or cache reuse instead of running the full suite (largely parametrized test cases in `pypa/packaging`).
- **Pre-registered verdict (`GO`, `REVISE`, `STOP`).** Decision rule locked in `docs/v1/m4-protocol.md` before running the benchmark. `GO` means all four quality, false-rejection, efficiency, and overhead targets passed.

Data source: `.invaris-m4/m4_1/summary.json`. Abbreviations: Hid/Reg = hidden acceptance test / existing-suite regressions, T = turns, Input (CR / CW / Unc) = total input tokens (cache read / cache write / uncached input), Out = output tokens, Wall = session wall-clock seconds, Verif = Baseline shell verification ms or Treatment Invaris `elapsed_ms` (`tool_ms + ov_ms`), Churn = `src/` `+a/-d` | `tests/` `+a/-d` (plus other files when non-zero).

### 2A. Quality, gate catches, false rejections, turns, tokens, cost, and wall-clock time

| Task (repo, order) | Arm | Hid / Reg | Invaris verdicts (G0/G1/G2 catches) | False rej (final / int.) | T | Input (CR / CW / Unc) | Out | Billed USD | Wall (s) |
|---|---|---|---|---|---:|---|---:|---:|---:|
| `m4_pluggy_01` (`pluggy`, B then T) | Base | PASS / 0 | n/a | n/a | 7 | 150,802 (125,787 / 24,999 / 16) | 2,492 | $0.13753 | 26.95 |
| | Treat | PASS / 0 | 1 PASS (G2) | 0 / 0 | 5 | 99,459 (91,546 / 7,901 / 12) | 1,786 | $0.05864 | 19.44 |
| `m4_pluggy_02` (`pluggy`, T then B) | Base | PASS / 0 | n/a | n/a | 8 | 175,515 (165,010 / 10,487 / 18) | 2,985 | $0.08833 | 33.70 |
| | Treat | PASS / 0 | 1 PASS (G1*) | 0 / 0 | 6 | 123,497 (114,313 / 9,170 / 14) | 2,126 | $0.06940 | 24.99 |
| `m4_pluggy_03` (`pluggy`, B then T) | Base | PASS / 0 | n/a | n/a | 5 | 100,883 (93,461 / 7,410 / 12) | 1,580 | $0.05481 | 17.85 |
| | Treat | PASS / 0 | 1 PASS (G2) | 0 / 0 | 5 | 104,143 (95,798 / 8,333 / 12) | 1,490 | $0.05784 | 18.31 |
| `m4_pack_01` (`packaging`, T then B) | Base | PASS / 0 | n/a | n/a | 10 | 243,131 (228,488 / 14,619 / 24) | 3,449 | $0.11586 | 56.66 |
| | Treat | PASS / 0 | 1 PASS (G2) | 0 / 0 | 8 | 185,354 (172,877 / 12,457 / 20) | 2,292 | $0.09008 | 53.25 |
| `m4_pack_02` (`packaging`, B then T) | Base | PASS / 0 | n/a | n/a | 5 | 100,930 (93,354 / 7,564 / 12) | 1,567 | $0.05529 | 35.88 |
| | Treat | PASS / 0 | 1 FAIL (G0 fmt+lint), 1 PASS (G2) | 0 / 0 of 1 | 6 | 115,700 (109,441 / 6,243 / 16) | 1,325 | $0.04920 | 21.53 |
| `m4_pack_03` (`packaging`, T then B) | Base | PASS / 0 | n/a | n/a | 7 | 156,783 (146,476 / 10,289 / 18) | 1,672 | $0.07256 | 42.48 |
| | Treat | PASS / 0 | 1 FAIL (G1 repro), 1 PASS (G2) | 0 / 0 of 1 | 6 | 122,326 (114,648 / 7,664 / 14) | 1,538 | $0.05753 | 21.93 |
| `m4_click_01` (`click`, B then T) | Base | PASS / 0 | n/a | n/a | 6 | 138,084 (126,144 / 11,926 / 14) | 2,537 | $0.08572 | 28.13 |
| | Treat | PASS / 0 | 1 FAIL (G2 mutant), 1 PASS (G2) | 0 / 0 of 1 | 7 | 150,093 (140,145 / 9,930 / 18) | 2,325 | $0.07702 | 64.45 |
| `m4_click_02` (`click`, T then B) | Base | PASS / 0 | n/a | n/a | 5 | 101,300 (93,123 / 8,165 / 12) | 2,551 | $0.06751 | 31.32 |
| | Treat | PASS / 0 | 1 FAIL (G2 mutant), 1 PASS (G2) | 0 / 0 of 1 | 7 | 146,547 (136,803 / 9,726 / 18) | 3,011 | $0.08273 | 127.21 |
| `m4_click_03` (`click`, B then T) | Base | PASS / 0 | n/a | n/a | 7 | 145,433 (136,885 / 8,532 / 16) | 2,914 | $0.07699 | 34.41 |
| | Treat | PASS / 0 | 1 FAIL (G0 mypy), 1 FAIL (G1 TypeError), 1 PASS (G2) | 0 / 0 of 2 | 8 | 166,722 (157,600 / 9,102 / 20) | 2,683 | $0.07904 | 47.27 |

*In `m4_pluggy_02`, `stopped_at_gate = 1` with verdict `PASS` because 0 diff mutation sites matched the 4 added lines in `src/pluggy/_manager.py`. All 18 runs across both arms had `static_clean = true`.*

### 2B. Verification timing, overhead, diff churn, guardrails, adherence, and follow-ups

| Task | Arm | Verification timing (shell / Invaris) | Ov % | Tests skipped / cache hits | Diff churn (prod / test / other) | Suppr / cap | Adherence (`v/q/r` vs. raw `p/r/m`) | Follow-up (calls / tok) |
|---|---|---|---:|---:|---|---|---|---:|
| `m4_pluggy_01` | Base | 2,680 ms shell | n/a | n/a | `+4/-3` / `+58/-0` | 0 / No | `0/0/0` vs. `1/1/1` | n/a |
| | Treat | 2,120 ms (1,848 tool + 272 ov) | 12.8% | 0 / 0 | `+4/-2` / `+60/-0` | 0 / No | `1/0/0` vs. `0/0/0` | 0 / 0 |
| `m4_pluggy_02` | Base | 3,930 ms shell | n/a | n/a | `+4/-0` / `+59/-0` | 0 / No | `0/0/0` vs. `4/3/3` | n/a |
| | Treat | 1,297 ms (1,081 tool + 216 ov) | 16.7% | 0 / 0 | `+4/-0` / `+52/-0` | 0 / No | `1/0/0` vs. `0/0/0` | 0 / 0 |
| `m4_pluggy_03` | Base | 2,879 ms shell | n/a | n/a | `+4/-2` / `+6/-1` | 0 / No | `0/0/0` vs. `1/1/1` | n/a |
| | Treat | 2,712 ms (2,419 tool + 293 ov) | 10.8% | 0 / 0 | `+4/-2` / `+6/-1` | 0 / No | `1/0/0` vs. `0/0/0` | 0 / 0 |
| `m4_pack_01` | Base | 23,630 ms shell | n/a | n/a | `+1/-2` / `+31/-0` | 0 / No | `0/0/0` vs. `3/2/2` | n/a |
| | Treat | 25,146 ms (23,042 tool + 2,104 ov) | 8.4% | 55,799 / 0 | `+1/-2` / `+18/-0` | 0 / No | `1/0/0` vs. `0/0/0` | 0 / 0 |
| `m4_pack_02` | Base | 14,902 ms shell | n/a | n/a | `+1/-1` / `+16/-1` | 0 / No | `0/0/0` vs. `1/1/1` | n/a |
| | Treat | 5,846 ms (5,217 tool + 629 ov) | 10.8% | 64,071 / 0 | `+1/-1` / `+3/-1` | 0 / No | `2/0/0` vs. `0/0/0` | 0 / 0 |
| `m4_pack_03` | Base | 6,074 ms shell | n/a | n/a | `+1/-3` / `+27/-0` | 0 / No | `0/0/0` vs. `1/1/1` | n/a |
| | Treat | 7,524 ms (6,808 tool + 716 ov) | 9.5% | 128,288 / 0 | `+1/-3` / `+25/-0` | 0 / No | `2/0/0` vs. `0/0/0` | 0 / 0 |
| `m4_click_01` | Base | 5,948 ms shell | n/a | n/a | `+9/-3` / `+53/-0` | 0 / No | `0/0/0` vs. `1/1/1` | n/a |
| | Treat | 40,342 ms (38,357 tool + 1,985 ov) | 4.9% | 32,461 / 41 | `+6/-3` / `+55/-0` / `12 other (+99/-79)`† | 0 / No | `2/0/0` vs. `0/0/0` | 0 / 0 |
| `m4_click_02` | Base | 8,136 ms shell | n/a | n/a | `+15/-18` / `+20/-1` | 0 / No | `0/0/0` vs. `2/2/2` | n/a |
| | Treat | 95,213 ms (93,216 tool + 1,997 ov) | 2.1% | 2 / 0 | `+25/-22` / `+16/-2` | 0 / No | `2/0/0` vs. `0/0/0` | 0 / 0 |
| `m4_click_03` | Base | 7,669 ms shell | n/a | n/a | `+12/-0` / `+52/-0` | 0 / No | `0/0/0` vs. `2/2/4` | n/a |
| | Treat | 18,264 ms (16,704 tool + 1,560 ov) | 8.5% | 33,017 / 33 | `+10/-0` / `+39/-0` | 0 / No | `4‡/0/0` vs. `0/0/0` | 0 / 0 |

*Notes: (1) For Treatment, `invaris.total_elapsed_ms` from `.invaris/evidence.db` is the ground-truth verification duration (198,464 ms total). Transcript `verif_shell_ms` (116,211 ms Treatment, 75,848 ms Baseline) only spans `tool_call` to `tool_result` and undercounts commands that yield to the background at `wait_seconds = 5`, especially long `packaging` `pytest` runs in Baseline and Gate 2 runs in Treatment. (2) †In `m4_click_01:treatment`, the agent ran bare `ruff format` across the whole repo instead of `ruff format src tests`, reformatting 12 files outside `src/` and `tests/` (`+99/-79`). (3) ‡In `m4_click_03:treatment`, 4 shell commands matched `invaris verify` while 3 runs were recorded in `evidence.db` because one chained command exited before reaching `invaris verify`.*

### 2C. Per-task paired deltas (Treatment vs. Baseline)

| Task | Repo | Billed USD delta | Total tokens delta | Wall-clock delta | Invaris overhead % |
|---|---|---:|---:|---:|---:|
| `m4_pluggy_01` | `pluggy` | -57.36% | -33.95% | -27.87% | 12.83% |
| `m4_pluggy_02` | `pluggy` | -21.43% | -29.62% | -25.85% | 16.65% |
| `m4_pluggy_03` | `pluggy` | +5.53% | +3.09% | +2.58% | 10.80% |
| `m4_pack_01` | `packaging` | -22.25% | -23.90% | -6.02% | 8.37% |
| `m4_pack_02` | `packaging` | -11.01% | +14.17% | -39.99% | 10.76% |
| `m4_pack_03` | `packaging` | -20.71% | -21.83% | -48.38% | 9.52% |
| `m4_click_01` | `click` | -10.15% | +8.39% | +129.11% | 4.92% |
| `m4_click_02` | `click` | +22.54% | +44.01% | +306.16% | 2.10% |
| `m4_click_03` | `click` | +2.66% | +14.20% | +37.37% | 8.54% |
| Median paired | All 9 | -11.01% | +3.09% | -6.02% | 9.52% |
| Aggregate total | All 9 | -17.64% | -7.66% | +29.60% (median wall -25.85%) | 4.92% (15-run mean 14.88%) |

## 3. Aggregate comparison, per-repository overhead, and M4 to M4.1 progress

### 3A. Full 9-task aggregate

| Metric | Baseline (9 runs) | Treatment (9 runs) | Delta (T vs. B) |
|---|---:|---:|---:|
| Hidden acceptance pass / escaped bugs | 9/9 (0 escaped) | 9/9 (0 escaped) | Tied (0 vs. 0) |
| Existing-suite regressions / static clean | 0 / 9/9 | 0 / 9/9 | Tied (0 reg, 9/9 clean) |
| Paired outcomes (`both` / `T-only` / `B-only` / `fail`) | n/a | n/a | `9` / `0` / `0` / `0` |
| False rejections (final / intermediate) | n/a | 0 / 0 of 6 (0.0%) | Clean |
| Unrecoverable `INCONCLUSIVE` runner errors | 0/9 | 0/9 (0/15 Invaris runs) | Clean (down from 4/9 in M4) |
| Invaris gate catches (G0 / G1 / G2) | n/a | 2 / 2 / 2 (6 total, all genuine) | n/a |
| Total turns | 60 | 58 | -3.33% |
| Total input tokens | 1,312,861 | 1,213,841 | -7.54% |
| Cache read tokens | 1,208,728 | 1,133,171 | -6.25% |
| Cache write tokens | 103,991 | 80,526 | -22.56% |
| Uncached input tokens | 142 | 144 | +1.41% |
| Total output tokens | 21,747 | 18,576 | -14.58% |
| Total billed tokens (input + output) | 1,334,608 | 1,232,417 | -7.66% (median paired +3.09%) |
| Total billed USD (subagents) | $0.75460 | $0.62148 | -17.64% (median paired -11.01%) |
| Total wall-clock time | 307.38 s | 398.38 s | +29.60% |
| Median wall-clock time (arm median / median paired delta) | 33.70 s | 24.99 s | -25.85% (median paired -6.02%) |
| Verification time (Baseline shell / Treatment Invaris) | 75,848 ms* | 198,464 ms (188,692 tool + 9,772 ov) | Includes full Gate 2 mutation |
| Invaris `invaris_overhead_ms / total_elapsed_ms` | n/a | 4.92% weighted (14.88% 15-run mean; 7.97% non-G0 mean) | Below 15% cap |
| Invaris token compression (`raw_est` to `returned_est`) | n/a | 19,027 to 3,718 (5.12x) | n/a |
| Tests skipped by impact or cache / cache hits | 0 / 0 | 313,638 / 74 | n/a |
| Diff churn (`src/` prod / `tests/` test lines) | `+51/-32` / `+322/-3` | `+56/-35` / `+274/-4` (`+99/-79` other in `click_01`) | Comparable prod and test |
| Inline suppressions added / budget-starved runs | 0 / 0 | 0 / 0 | Clean |
| Tool adherence (`verify`/`query`/`repro` vs. raw `p/r/m`) | `0/0/0` vs. `16/14/16` | `16/0/0` vs. `0/0/0` (15 DB runs) | 100% adherence |
| Follow-up telemetry (`follow_up_calls_total` / tokens) | n/a | 0 calls / 0 est tokens | Zero follow-up drag |

*Baseline `verif_shell_ms` measures transcript `tool_call` to `tool_result` elapsed time and omits background runtime after a 5-second shell yield.*

### 3B. Verification time, overhead, and cost by repository

| Repository (tasks) | Baseline verif shell (ms) | Treatment Invaris elapsed (ms) | Treatment `tool_elapsed_ms` | Treatment `invaris_overhead_ms` | Overhead % | Baseline USD | Treatment USD (delta) |
|---|---:|---:|---:|---:|---:|---:|---|
| `pluggy` (3) | 9,489 | 6,129 | 5,348 | 781 | 12.74% | $0.28067 | $0.18588 (-33.77%) |
| `packaging` (3) | 44,606 | 38,516 | 35,067 | 3,449 | 8.95% | $0.24371 | $0.19681 (-19.24%) |
| `click` (3) | 21,753 | 153,819 | 148,277 | 5,542 | 3.60% | $0.23022 | $0.23879 (+3.72%) |
| All 3 repos (9) | 75,848 | 198,464 | 188,692 | 9,772 | 4.92% | $0.75460 | $0.62148 (-17.64%) |

Per-run overhead across all 15 Treatment `invaris verify` runs: weighted ratio 9,772 / 198,464 = 4.92%; unweighted mean across 9 tasks 9.39% (median 9.52%); unweighted mean across all 15 runs 14.88% (median 8.96%), pulled up by the two 0.4 s Gate 0 fast-fails (`m4_pack_02` 266 / 401 ms = 66.3%, `m4_click_03` 203 / 381 ms = 53.3%); unweighted mean across the 13 Gate 1 and 2 runs is 7.97%.

### 3C. Before vs. after commit `44e8dcd` (M4 vs. M4.1 Treatment arm)

| Dimension | M4 (`2ccfa8b`) | M4.1 (`44e8dcd`) | Shift |
|---|---:|---:|---|
| Unrecoverable `INCONCLUSIVE` tasks (runs) | 4/9 (13 runs) | 0/9 (0 runs) | Fixed |
| Raw `pytest`/`ruff`/`mypy` fallbacks in Treatment | 5 / 3 / 3 | 0 / 0 / 0 | 100% adherence |
| Treatment follow-up calls / tokens | 4 / 228 | 0 / 0 | Zero follow-up drag |
| Treatment turns | 76 (+28.8% vs. B) | 58 (-3.3% vs. B) | -18 turns (-23.7%) |
| Treatment billed USD (vs. paired Baseline) | $0.7513 (-1.7%) | $0.6215 (-17.64%) | Cleared -15% GO bar |
| Invaris weighted overhead % (`pluggy` / `pack` / `click`) | 21.2% (21.7% / 15.0% / 26.8%) | 4.92% (12.74% / 8.95% / 3.60%) | Every repo under 15% |
| Gate catches (G0 / G1 / G2) | 2 / 0 / 0 | 2 / 2 / 2 | Gates 1 and 2 active |
| Tests skipped / cache hits | 128,215 / 27 | 313,638 / 74 | 2.45x tests skipped |
| Formal pre-registered verdict | STOP (Rule #3) | GO | Validated |

## 4. Check against pre-registered GO, REVISE, and STOP rules (`docs/v1/m4-protocol.md` §6)

| Category | Rule | Pre-registered criterion | Observed M4.1 result | Status |
|---|---|---|---|---|
| STOP | STOP #1 | Treatment escaped bugs >= Baseline + 2 | 0 vs. 0 (0 < 2) | Not triggered |
| STOP | STOP #2 | Treatment increases both total billed tokens/USD > +25% and median wall-clock > +35% with 0 escaped-bug gain | Total USD -17.64%, total tokens -7.66%, median paired wall -6.02% | Not triggered |
| STOP | STOP #3 | At least 3/9 Treatment runs end in unrecoverable `INCONCLUSIVE` or tool errors not in Baseline | 0/9 tasks (0/15 Invaris runs) | Not triggered |
| GO | GO #1 | Treatment escaped bugs <= Baseline escaped bugs, and 0 existing-suite regressions in Treatment passing runs | 0 <= 0 escaped bugs; 0/9 existing-suite regressions | PASS |
| GO | GO #2 | 0 unresolved final false rejections in Treatment, and intermediate false-rejection rate <= 20% of intermediate `FAIL` verdicts | 0/9 unresolved final false rejections; 0/6 (0.0% <= 20%) intermediate false rejections | PASS |
| GO | GO #3 | Efficiency win: total or median paired billed tokens or USD reduced >= 15% vs. Baseline with median wall-clock delta <= +20%; or quality win: >= 2 fewer escaped bugs | Efficiency win met: total billed USD -17.64% (>= 15% reduction), median paired wall-clock delta -6.02% (arm median 24.99 s vs. 33.70 s = -25.85%, both <= +20%). Quality win n/a (tied 0 vs. 0). | PASS |
| GO | GO #4 | Mean `invaris_overhead_ms / total_elapsed_ms` <= 15% across all Treatment verification runs | 4.92% weighted aggregate (9,772 / 198,464 ms), 9.39% per-task mean, 14.88% unweighted 15-run mean, and every repo <= 15% (12.74%, 8.95%, 3.60%) | PASS |
| REVISE | REVISE | Triggered only if GO is not met and STOP is not triggered | All 4 GO conditions met; 0 STOP rules triggered | Not triggered |

Formal pre-registered verdict: `GO`. Invaris v1 met every pre-registered GO threshold with zero STOP triggers and no relaxed rules.

## 5. Audit of all 6 gate catches and Gate 2 `surviving_mutant` impact

We audited every intermediate `FAIL` verdict across all 15 Treatment `invaris verify` runs from `summary.json` (`runs_digest`):

| # | Task | Run ID | Gate | Kind | Finding (`summary.json`) | Audit verdict |
|---:|---|---|---:|---|---|---|
| 1 | `m4_pack_02` | `run_20261125_075142_5821` | G0 | `format` + `lint` | `tests/test_pylock.py:68`: file would be reformatted + line too long (`103 > 88`) | Genuine (fixed next turn) |
| 2 | `m4_pack_03` | `run_20261125_075308_b97b` | G1 | `test_failure` | `tests/test_dependency_groups.py:650`: `AssertionError affecting 6 tests` (deduplicated 6 failing TDD repro tests into 1 finding) | Genuine (repro before source fix) |
| 3 | `m4_click_01` | `run_20261125_075746_e10f` | G2 | `surviving_mutant` | `src/click/core.py:3441`: `Mutating 'if self.show_envvar:' to 'if True:' was not caught by any impacted test.` | Genuine test gap (strengthened tests) |
| 4 | `m4_click_02` | `run_20261125_075911_cf9d` | G2 | `surviving_mutant` | `src/click/utils.py:83`: `Mutating 'if not words:' to 'if False:' was not caught by any impacted test.` | Genuine test gap (strengthened tests) |
| 5 | `m4_click_03` | `run_20261125_080304_12a2` | G0 | `typecheck` | `src/click/_utils.py:27`: mypy `__reduce_ex__` return type and argument incompatibility with `enum.Enum` | Genuine (fixed next turn) |
| 6 | `m4_click_03` | `run_20261125_080308_abdf` | G1 | `test_failure` | `tests/test_sentinel.py:32`: `TypeError` attempting to instantiate abstract `Parameter` in new test | Genuine (fixed next turn) |

### Gate 2 `surviving_mutant` catches that drove stronger tests in Treatment

Two tasks had real, non-equivalent Gate 2 `surviving_mutant` rejections. Both resolved in 1 turn with 0 follow-up queries because the single-line finding named the mutated condition and line number.

1. **`m4_click_01` (`src/click/core.py:3441`).**
   - Mutant caught: `if self.show_envvar:` mutated to `if True:`.
   - Why non-equivalent: when `show_envvar=False` (the default on `click.Option`) with a non-empty `envvar`, mutating the guard to `True` leaks `[env var: ...]` or `(env var: ...)` into help output. None of the impacted tests asserted that `show_envvar=False` suppresses envvar display on the modified path.
   - Difference vs. Baseline: Treatment added a test verifying help output with `show_envvar=False` and then cleared Gate 2 (8 of 8 mutants killed, 0 surviving). Baseline tested string, sequence, empty, and `None` values with `show_envvar=True` and `auto_envvar_prefix`, but did not add a `show_envvar=False` regression test.

2. **`m4_click_02` (`src/click/utils.py:83`).**
   - Mutant caught: `if not words:` mutated to `if False:`.
   - Why non-equivalent: under positive `max_length` (such as 45), an empty `help` string sets `sentence = ""` with `len("") <= max_length` and still returns `""`. Under negative `max_length` (such as `max_length=-1`), dropping the `if not words:` early return causes `len("") > -1` to enter the truncation branch and return `"..."` instead of `""`.
   - Difference vs. Baseline: Treatment added a boundary test confirming `_make_default_short_help("", max_length=-1) == ""` and then cleared Gate 2 (25 of 25 budgeted mutants killed, 0 surviving). Baseline tested non-empty strings at `max_length` `-1`, `0`, `1`, and `2`, and omitted the empty-text plus negative-width boundary check.

## 6. Caveats and follow-up optimization notes

Three caveats are worth noting alongside the `GO` result:

1. **USD sensitivity to Task 1 cold prompt-cache write.** `m4_pluggy_01:baseline` was the first subagent session launched in the batch. It recorded 24,999 cache-write tokens ($0.13753) vs. 7,901 ($0.05864, -57.36%) for `m4_pluggy_01:treatment` (7 turns vs. 5 turns; 2,492 vs. 1,786 output tokens), matching the pattern seen in M4 (25.0K cache write and $0.1391 on `m4_pluggy_01:baseline`). Excluding `m4_pluggy_01`, Treatment still reduced billed USD on 5 of the remaining 8 tasks ($0.56284 vs. $0.61707, -8.79%), and the median paired delta across all 9 tasks is -11.01%. Raw total tokens dropped 7.66% (median paired +3.09%). The larger 17.64% USD drop came from reducing the two highest-priced token classes, cache writes (-22.56%) and outputs (-14.58%).
2. **Gate 2 wall-clock cost on `click` (`m4_click_02` = 127.2 s, `m4_click_01` = 64.5 s).** Median paired wall-clock time improved (-6.02%), and `packaging` ran 39% to 48% faster on `pack_02` and `pack_03` by skipping 64K to 128K tests. Total summed wall-clock time rose 29.6% (398.4 s vs. 307.4 s) because `m4_click_02` ran 25 sequential mutants twice (95.2 s total Invaris time, `tests_skipped = 2`) and `m4_click_01` ran two Gate 2 passes (40.3 s). Parallelizing mutant execution on `click`-like suites is the clearest latency improvement.
3. **Unscoped `ruff format` churn in `m4_click_01:treatment`.** The Treatment agent ran bare `ruff format` instead of `ruff format src tests`, reformatting 12 files outside `src/` and `tests/` (`+99/-79` lines). Production (`+6/-3`) and test (`+55/-0`) diffs stayed clean, and scoping format checks and reproducers to changed files prevents unrelated formatting churn.

## 7. M4.1 USD spend and session provenance

Subagent spend and fresh coordinator spend are tracked separately. Prior M4 Stage 0 ($0.2390) and Stage 1 ($1.5156 subagents plus $9.8139 prior coordinator) costs belong to the previous run and are excluded from M4.1.

| Cost category | Model / scope | Steps / runs | Exact billed USD |
|---|---|---:|---:|
| M4.1 Baseline subagents | `anthropic/claude-sonnet-5-5` (`medium`), 9 tasks | 9 subagents (60 turns) | $0.75460 |
| M4.1 Treatment subagents | `anthropic/claude-sonnet-5-5` (`medium`), 9 tasks | 9 subagents (58 turns) | $0.62148 |
| Total M4.1 subagent spend (vs. $5.00 breaker / $6.00 cap) | 18 paired runs | 18 subagents (118 turns) | $1.37608 |
| Fresh coordinator session (`d03c70b5-84e1-4ad7-8b6a-d1c6198a7121`) | `google/gemini-4-neon`, pre-commit snapshot (34 steps through report write and verification)* | 34 steps | $3.55876 |
| Combined M4.1 total (subagents + coordinator through pre-commit) | 18 subagents + fresh coordinator | n/a | $4.93484 |

*Coordinator cost measured via `lor session inspect --session-id d03c70b5-84e1-4ad7-8b6a-d1c6198a7121` before committing this report (2,539,562 input tokens, 1,617,467 cache-read tokens, 36,657 output tokens across 34 steps, including silent `pass` wake-ups on subagent completion reports).*

### M4.1 subagent session IDs

- `m4_pluggy_01`: Baseline `798fc17a-c0f8-548d-80a7-ba761665f05b` | Treatment `b8f95e99-0a8c-55a1-bfb7-d8e218f49a6b`
- `m4_pluggy_02`: Baseline `25fbd37f-40bb-5023-94e3-f86d0f168760` | Treatment `13e70751-8b3f-5354-b141-e0ea29014d06`
- `m4_pluggy_03`: Baseline `e1d973a5-f136-53ac-b65c-20c6578d9625` | Treatment `292bc730-92d3-5cf2-a83a-c4b4b10f1551`
- `m4_pack_01`: Baseline `c51f12b4-a0c6-5375-904f-14328a1732e4` | Treatment `0f43e5b4-ef63-5618-abbe-1be6429f98e1`
- `m4_pack_02`: Baseline `c9ff965b-73ca-571c-966d-4713e1ffd308` | Treatment `c67e1f04-d4ae-5a3b-8568-313928d09455`
- `m4_pack_03`: Baseline `53cafba7-4b2a-5016-a5af-f4eb1e75f9d4` | Treatment `4ac4c421-db88-5b70-bda0-6c35a741a335`
- `m4_click_01`: Baseline `35e60a95-d241-5feb-8599-9eb894a37037` | Treatment `1e2501f1-8dfd-52ec-b720-2d2267cf2cda`
- `m4_click_02`: Baseline `686d80f5-3b69-5e6c-8672-478011c03e03` | Treatment `838ae0e2-1613-5d39-9746-46933b4cfbec`
- `m4_click_03`: Baseline `492d35ce-71a9-5653-ad9f-35aa44a98211` | Treatment `094b53a0-7d87-56a0-8458-a02d3a5ddb5a`

## 8. Repository verification checks (HEAD `44e8dcd` + `docs/v1/m4-1-results.md`)

- `.venv/bin/ruff check`: PASS (`All checks passed!`)
- `.venv/bin/ruff format --check`: PASS (`367 files already formatted`)
- `.venv/bin/pytest -q`: PASS (`672 passed, 2 xfailed`)
- Prior `.invaris-m4/` Stage 0 and Stage 1 outputs stayed untouched; M4.1 outputs live under `.invaris-m4/m4_1/`.
