# Invaris v1 — Milestone 4.1 Paired Evaluation Results

- **Evaluated Commit:** `44e8dcd` (`invaris v1: eliminate pytest ARG_MAX across Gates 1/2/HEAD, trim overhead, add M4 batch mode`)
- **Pre-Registered Protocol:** `docs/v1/m4-protocol.md` (frozen 9-task / 18 paired runs, alternating arm order: `B→T` on odd tasks, `T→B` on even tasks)
- **Pinned Model & Effort:** `anthropic/claude-sonnet-5-5`, `--effort medium` (identical across Baseline and Treatment; fresh non-forked subagent per run)
- **Tool Parity:** `--tools read edit write grep glob shell` (exact same 6 tools in both arms)
- **Locked Treatment Interface:** Workspace-scoped CLI (`.venv/bin/invaris verify --max-gate 2 --json`, `.venv/bin/invaris query`, `.venv/bin/invaris repro`) + synced `AGENTS.md`
- **Artifact Isolation:** All M4.1 transcripts, patches, evaluations, and `summary.json` are stored under gitignored `.invaris-m4/m4_1/`; all prior Stage 0 (`.invaris-m4/stage0-archive/`) and M4 Stage 1 (`.invaris-m4/`) outputs remain untouched on disk.
- **Budget Guardrails:** Fresh `$5.00` USD circuit breaker / `$6.00` USD hard subagent cap (`--prior-spent-usd 0`); actual subagent spend was **`$1.3761`** (`22.9%` of hard cap, circuit breaker not tripped).
- **Formal Pre-Registered Verdict:** **`GO`** — all 4 pre-registered GO conditions in `docs/v1/m4-protocol.md` §6 hold, and 0 STOP rules trigger.

---

## 1. Executive Summary

Following the M4 `STOP` verdict (`9c4ff4b`, triggered by Gate 1 `ARG_MAX` on heavily parametrized suites), commit `44e8dcd` eliminated `argv` nodeid expansion across Gates 1, 2, and `HEAD` attribution (`src/invaris/pytest_targets.py`, `src/invaris/_plugins/invaris_gate1_plugin.py`), trimmed per-run gateway overhead, and added single-command batch execution. M4.1 is a clean 18-run re-execution of the exact frozen 9-task corpus under `docs/v1/m4-protocol.md`.

Key outcomes:
- **Zero `INCONCLUSIVE` / harness failures (`0/15` Invaris runs across `9/9` tasks):** Down from `4/9` tasks (`13/20` runs) in M4. All 9 Treatment tasks cleared Gates 0–2 with **100% tool adherence** (`0` raw `pytest`/`ruff`/`mypy` calls across all 9 Treatment sessions) and **`0` follow-up calls / `0` follow-up tokens**.
- **Quality parity + stronger Gate 2-driven tests:** Both arms achieved **`9/9` hidden acceptance PASS (`0` escaped bugs)**, **`0` existing-suite regressions**, **`9/9` static clean** (`ruff check`, `ruff format --check`, `mypy src`), **`0` inline suppressions/skips added**, and **`0` budget-starved runs**. Invaris produced **6 intermediate `FAIL` verdicts (`2` Gate 0, `2` Gate 1, `2` Gate 2)** — **`6/6` genuine (`0.0%` false-rejection rate)** — including **2 Gate 2 `surviving_mutant` catches (`m4_click_01`, `m4_click_02`)** that drove Treatment to write behavioral regression tests Baseline did not write.
- **Billed USD efficiency win (`-17.64%`):** Treatment reduced total subagent spend from **`$0.7546`** (Baseline) to **`$0.6215`** (**`-17.64%`**), driven by lower cache-write tokens (**`-22.56%`**) and output tokens (**`-14.58%`**) across fewer turns (`58` vs. `60`), while improving median paired wall-clock time by **`-6.02%`** (median `24.99 s` vs. `33.70 s`, `-25.85%`).
- **Bounded gateway overhead across every metric and repo:** Weighted `invaris_overhead_ms / total_elapsed_ms` fell from `21.2%` (M4) to **`4.92%`** (`9,772 ms / 198,464 ms`), with every individual repository below the `15%` threshold (`pluggy` **`12.74%`**, `packaging` **`8.95%`**, `click` **`3.60%`**) and even the unweighted arithmetic mean across all 15 runs (including two 0.4s Gate 0 fast-fails) at **`14.88%`**.
- **Honest caveats (detailed in §6):** (1) Excluding Task 1 (`m4_pluggy_01`, where Baseline paid a cold `25.0K` prompt-cache write on the first launched session), 8-task total USD delta is **`-8.79%`** (median paired across all 9 tasks is **`-11.01%`**; raw total tokens `-7.66%`, median paired tokens `+3.09%`); (2) Gate 2 mutation testing on `click` increased total (summed) wall-clock time (`398.4 s` vs. `307.4 s`, `+29.6%`), notably `m4_click_02` (`127.2 s` vs. `31.3 s`); (3) in `m4_click_01:treatment`, running bare `ruff format` reformatted `12` non-`src`/non-`tests` files (`+99/-79` churn outside `src/` and `tests/`).

---

## 2. Per-Task Results (All 9 Tasks, 18 Paired Runs)

*Data source: `.invaris-m4/m4_1/summary.json` (compact summary; full transcripts retained on disk and not loaded). Abbreviations: **Hid/Reg** = hidden acceptance test / existing-suite regressions, **T** = turns, **Input (CR / CW / Unc)** = total input tokens (cache read / cache write / uncached input), **Out** = output tokens, **Wall** = session wall-clock seconds, **Verif** = Baseline shell verification ms or Treatment Invaris `elapsed_ms` (`tool_ms + ov_ms`), **Churn** = `src/` `+a/-d` | `tests/` `+a/-d` (plus other files if non-zero).*

### 2A. Quality, Gate Catches, False Rejections, Turns, Tokens, Cost & Wall-Clock

| Task (Repo, Order) | Arm | Hid / Reg | Invaris Verdicts (G0/G1/G2 Catches) | False Rej (Final / Int.) | T | Input (CR / CW / Unc) | Out | Billed USD | Wall (s) |
|---|---|---|---|---|---:|---|---:|---:|---:|
| `m4_pluggy_01` (`pluggy`, B→T) | Base | PASS / 0 | n/a | n/a | 7 | 150,802 (125,787 / 24,999 / 16) | 2,492 | $0.13753 | 26.95 |
| | Treat | PASS / 0 | 1 PASS (G2) | 0 / 0 | 5 | 99,459 (91,546 / 7,901 / 12) | 1,786 | $0.05864 | 19.44 |
| `m4_pluggy_02` (`pluggy`, T→B) | Base | PASS / 0 | n/a | n/a | 8 | 175,515 (165,010 / 10,487 / 18) | 2,985 | $0.08833 | 33.70 |
| | Treat | PASS / 0 | 1 PASS (G1*) | 0 / 0 | 6 | 123,497 (114,313 / 9,170 / 14) | 2,126 | $0.06940 | 24.99 |
| `m4_pluggy_03` (`pluggy`, B→T) | Base | PASS / 0 | n/a | n/a | 5 | 100,883 (93,461 / 7,410 / 12) | 1,580 | $0.05481 | 17.85 |
| | Treat | PASS / 0 | 1 PASS (G2) | 0 / 0 | 5 | 104,143 (95,798 / 8,333 / 12) | 1,490 | $0.05784 | 18.31 |
| `m4_pack_01` (`packaging`, T→B) | Base | PASS / 0 | n/a | n/a | 10 | 243,131 (228,488 / 14,619 / 24) | 3,449 | $0.11586 | 56.66 |
| | Treat | PASS / 0 | 1 PASS (G2) | 0 / 0 | 8 | 185,354 (172,877 / 12,457 / 20) | 2,292 | $0.09008 | 53.25 |
| `m4_pack_02` (`packaging`, B→T) | Base | PASS / 0 | n/a | n/a | 5 | 100,930 (93,354 / 7,564 / 12) | 1,567 | $0.05529 | 35.88 |
| | Treat | PASS / 0 | 1 FAIL (G0 fmt+lint), 1 PASS (G2) | 0 / 0 of 1 | 6 | 115,700 (109,441 / 6,243 / 16) | 1,325 | $0.04920 | 21.53 |
| `m4_pack_03` (`packaging`, T→B) | Base | PASS / 0 | n/a | n/a | 7 | 156,783 (146,476 / 10,289 / 18) | 1,672 | $0.07256 | 42.48 |
| | Treat | PASS / 0 | 1 FAIL (G1 repro), 1 PASS (G2) | 0 / 0 of 1 | 6 | 122,326 (114,648 / 7,664 / 14) | 1,538 | $0.05753 | 21.93 |
| `m4_click_01` (`click`, B→T) | Base | PASS / 0 | n/a | n/a | 6 | 138,084 (126,144 / 11,926 / 14) | 2,537 | $0.08572 | 28.13 |
| | Treat | PASS / 0 | 1 FAIL (G2 mutant), 1 PASS (G2) | 0 / 0 of 1 | 7 | 150,093 (140,145 / 9,930 / 18) | 2,325 | $0.07702 | 64.45 |
| `m4_click_02` (`click`, T→B) | Base | PASS / 0 | n/a | n/a | 5 | 101,300 (93,123 / 8,165 / 12) | 2,551 | $0.06751 | 31.32 |
| | Treat | PASS / 0 | 1 FAIL (G2 mutant), 1 PASS (G2) | 0 / 0 of 1 | 7 | 146,547 (136,803 / 9,726 / 18) | 3,011 | $0.08273 | 127.21 |
| `m4_click_03` (`click`, B→T) | Base | PASS / 0 | n/a | n/a | 7 | 145,433 (136,885 / 8,532 / 16) | 2,914 | $0.07699 | 34.41 |
| | Treat | PASS / 0 | 1 FAIL (G0 mypy), 1 FAIL (G1 TypeError), 1 PASS (G2) | 0 / 0 of 2 | 8 | 166,722 (157,600 / 9,102 / 20) | 2,683 | $0.07904 | 47.27 |

*\*In `m4_pluggy_02`, `stopped_at_gate = 1` with verdict `PASS` (0 diff mutation sites generated for the 4 added lines in `src/pluggy/_manager.py`). Every run in both arms (`18/18`) was `static_clean = true`.*

### 2B. Verification Timing, Overhead %, Diff Churn, Guardrails, Adherence & Follow-Ups

| Task | Arm | Verification Timing (Shell / Invaris) | Ov % | Tests Skipped / Cache Hits | Diff Churn (Prod / Test / Other) | Suppr / Cap | Adherence (`v/q/r` vs raw `p/r/m`) | Follow-Up (Calls / Tok) |
|---|---|---|---:|---:|---|---|---|---:|
| `m4_pluggy_01` | Base | 2,680 ms shell | — | — | `+4/-3` / `+58/-0` | 0 / No | `0/0/0` vs `1/1/1` | — |
| | Treat | 2,120 ms (`1,848` tool + `272` ov) | 12.8% | 0 / 0 | `+4/-2` / `+60/-0` | 0 / No | `1/0/0` vs `0/0/0` | 0 / 0 |
| `m4_pluggy_02` | Base | 3,930 ms shell | — | — | `+4/-0` / `+59/-0` | 0 / No | `0/0/0` vs `4/3/3` | — |
| | Treat | 1,297 ms (`1,081` tool + `216` ov) | 16.7% | 0 / 0 | `+4/-0` / `+52/-0` | 0 / No | `1/0/0` vs `0/0/0` | 0 / 0 |
| `m4_pluggy_03` | Base | 2,879 ms shell | — | — | `+4/-2` / `+6/-1` | 0 / No | `0/0/0` vs `1/1/1` | — |
| | Treat | 2,712 ms (`2,419` tool + `293` ov) | 10.8% | 0 / 0 | `+4/-2` / `+6/-1` | 0 / No | `1/0/0` vs `0/0/0` | 0 / 0 |
| `m4_pack_01` | Base | 23,630 ms shell | — | — | `+1/-2` / `+31/-0` | 0 / No | `0/0/0` vs `3/2/2` | — |
| | Treat | 25,146 ms (`23,042` tool + `2,104` ov) | 8.4% | 55,799 / 0 | `+1/-2` / `+18/-0` | 0 / No | `1/0/0` vs `0/0/0` | 0 / 0 |
| `m4_pack_02` | Base | 14,902 ms shell | — | — | `+1/-1` / `+16/-1` | 0 / No | `0/0/0` vs `1/1/1` | — |
| | Treat | 5,846 ms (`5,217` tool + `629` ov) | 10.8% | 64,071 / 0 | `+1/-1` / `+3/-1` | 0 / No | `2/0/0` vs `0/0/0` | 0 / 0 |
| `m4_pack_03` | Base | 6,074 ms shell | — | — | `+1/-3` / `+27/-0` | 0 / No | `0/0/0` vs `1/1/1` | — |
| | Treat | 7,524 ms (`6,808` tool + `716` ov) | 9.5% | 128,288 / 0 | `+1/-3` / `+25/-0` | 0 / No | `2/0/0` vs `0/0/0` | 0 / 0 |
| `m4_click_01` | Base | 5,948 ms shell | — | — | `+9/-3` / `+53/-0` | 0 / No | `0/0/0` vs `1/1/1` | — |
| | Treat | 40,342 ms (`38,357` tool + `1,985` ov) | 4.9% | 32,461 / 41 | `+6/-3` / `+55/-0` / `12 other (+99/-79)`† | 0 / No | `2/0/0` vs `0/0/0` | 0 / 0 |
| `m4_click_02` | Base | 8,136 ms shell | — | — | `+15/-18` / `+20/-1` | 0 / No | `0/0/0` vs `2/2/2` | — |
| | Treat | 95,213 ms (`93,216` tool + `1,997` ov) | 2.1% | 2 / 0 | `+25/-22` / `+16/-2` | 0 / No | `2/0/0` vs `0/0/0` | 0 / 0 |
| `m4_click_03` | Base | 7,669 ms shell | — | — | `+12/-0` / `+52/-0` | 0 / No | `0/0/0` vs `2/2/4` | — |
| | Treat | 18,264 ms (`16,704` tool + `1,560` ov) | 8.5% | 33,017 / 33 | `+10/-0` / `+39/-0` | 0 / No | `4‡/0/0` vs `0/0/0` | 0 / 0 |

*Notes: (1) For Treatment, `invaris.total_elapsed_ms` from `.invaris/evidence.db` is the ground-truth verification duration (`198,464 ms` total); transcript `verif_shell_ms` (`116,211 ms` Treatment, `75,848 ms` Baseline) only spans `tool_call → tool_result` and undercounts commands that yield to background at `wait_seconds = 5` (especially long `packaging` `pytest` runs in Baseline and Gate 2 runs in Treatment). (2) †In `m4_click_01:treatment`, the agent ran bare `ruff format` across the whole repo instead of `ruff format src tests`, reformatting 12 non-`src`/non-`tests` files (`+99/-79`). (3) ‡In `m4_click_03:treatment`, 4 shell commands matched `invaris verify` while `3` runs were recorded in `evidence.db` (one chained command exited before reaching `invaris verify`).*

### 2C. Per-Task Paired Deltas (Treatment vs. Baseline)

| Task | Repo | Billed USD Delta | Total Tokens Delta | Wall-Clock Delta | Invaris Overhead % |
|---|---|---:|---:|---:|---:|
| `m4_pluggy_01` | `pluggy` | `-57.36%` | `-33.95%` | `-27.87%` | `12.83%` |
| `m4_pluggy_02` | `pluggy` | `-21.43%` | `-29.62%` | `-25.85%` | `16.65%` |
| `m4_pluggy_03` | `pluggy` | `+5.53%` | `+3.09%` | `+2.58%` | `10.80%` |
| `m4_pack_01` | `packaging` | `-22.25%` | `-23.90%` | `-6.02%` | `8.37%` |
| `m4_pack_02` | `packaging` | `-11.01%` | `+14.17%` | `-39.99%` | `10.76%` |
| `m4_pack_03` | `packaging` | `-20.71%` | `-21.83%` | `-48.38%` | `9.52%` |
| `m4_click_01` | `click` | `-10.15%` | `+8.39%` | `+129.11%` | `4.92%` |
| `m4_click_02` | `click` | `+22.54%` | `+44.01%` | `+306.16%` | `2.10%` |
| `m4_click_03` | `click` | `+2.66%` | `+14.20%` | `+37.37%` | `8.54%` |
| **Median paired** | **All 9** | **`-11.01%`** | **`+3.09%`** | **`-6.02%`** | **`9.52%`** |
| **Aggregate total** | **All 9** | **`-17.64%`** | **`-7.66%`** | **`+29.60%` (median wall `-25.85%`)** | **`4.92%` (15-run mean `14.88%`)** |

---

## 3. Aggregate Comparison, Per-Repository Overhead & M4 → M4.1 Progress

### 3A. Full 9-Task Aggregate (Primary Protocol Table)

| Metric | Baseline (9 runs) | Treatment (9 runs) | Delta (T vs. B) |
|---|---:|---:|---:|
| **Hidden acceptance PASS / Escaped bugs** | **9/9** (`0` escaped) | **9/9** (`0` escaped) | Tied (`0` vs. `0`) |
| **Existing-suite regressions / Static clean** | `0` / `9/9` | `0` / `9/9` | Tied (`0` reg, `9/9` clean) |
| **Paired outcomes (`both` / `T-only` / `B-only` / `fail`)** | — | — | `9` / `0` / `0` / `0` |
| **False rejections (final / intermediate)** | n/a | **`0`** / **`0/6` (`0.0%`)** | Clean |
| **Unrecoverable `INCONCLUSIVE` harness errors** | `0/9` | **`0/9`** (`0/15` Invaris runs) | Clean (down from `4/9` in M4) |
| **Invaris Gate catches (`G0` / `G1` / `G2`)** | n/a | **`2` / `2` / `2`** (`6` total, all genuine) | — |
| **Total turns** | `60` | `58` | `-3.33%` |
| **Total input tokens** | `1,312,861` | `1,213,841` | `-7.54%` |
| — Cache read tokens | `1,208,728` | `1,133,171` | `-6.25%` |
| — Cache write tokens | `103,991` | `80,526` | **`-22.56%`** |
| — Uncached input tokens | `142` | `144` | `+1.41%` |
| **Total output tokens** | `21,747` | `18,576` | **`-14.58%`** |
| **Total billed tokens (In + Out)** | `1,334,608` | `1,232,417` | `-7.66%` (median paired `+3.09%`) |
| **Total billed USD (subagents)** | **`$0.75460`** | **`$0.62148`** | **`-17.64%`** (median paired `-11.01%`) |
| **Total wall-clock time** | `307.38 s` | `398.38 s` | `+29.60%` |
| **Median wall-clock time (arm median / median paired Δ)** | `33.70 s` | `24.99 s` | **`-25.85%`** (median paired **`-6.02%`**) |
| **Verification time (Baseline shell / Treatment Invaris)** | `75,848 ms`* | `198,464 ms` (`188,692` tool + `9,772` ov) | Includes full Gate 2 mutation |
| **Invaris `invaris_overhead_ms / total_elapsed_ms`** | n/a | **`4.92%`** weighted (`14.88%` 15-run mean; `7.97%` non-G0 mean) | Well below `15%` cap |
| **Invaris token compression (`raw_est` → `returned_est`)** | n/a | `19,027` → `3,718` (**`5.12×`**) | — |
| **Tests skipped by impact/cache / Cache hits** | `0` / `0` | **`313,638`** / **`74`** | — |
| **Diff churn (`src/` prod / `tests/` test lines)** | `+51/-32` / `+322/-3` | `+56/-35` / `+274/-4` (`+99/-79` other in `click_01`) | Comparable prod/test |
| **Inline suppressions added / Budget-starved runs** | `0` / `0` | `0` / `0` | Clean |
| **Tool adherence (`verify` / `query` / `repro` vs raw `p/r/m`)** | `0/0/0` vs `16/14/16` | **`16/0/0` vs `0/0/0`** (`15` DB runs) | **100% adherence** |
| **Follow-up telemetry (`follow_up_calls_total` / tokens)** | n/a | **`0` calls / `0` est tokens** | Zero follow-up drag |

*\*Baseline `verif_shell_ms` measures transcript `tool_call → tool_result` elapsed time and omits any background runtime after a 5-second shell yield.*

### 3B. Verification Time, Overhead % & Cost Breakdown by Repository

| Repository (Tasks) | Baseline Verif Shell (ms) | Treatment Invaris Elapsed (ms) | Treatment `tool_elapsed_ms` | Treatment `invaris_overhead_ms` | Overhead % | Baseline USD | Treatment USD (Δ) |
|---|---:|---:|---:|---:|---:|---:|---|
| `pluggy` (3) | `9,489` | `6,129` | `5,348` | `781` | **`12.74%`** | `$0.28067` | `$0.18588` (**`-33.77%`**) |
| `packaging` (3) | `44,606` | `38,516` | `35,067` | `3,449` | **`8.95%`** | `$0.24371` | `$0.19681` (**`-19.24%`**) |
| `click` (3) | `21,753` | `153,819` | `148,277` | `5,542` | **`3.60%`** | `$0.23022` | `$0.23879` (`+3.72%`) |
| **All 3 Repos (9)** | **`75,848`** | **`198,464`** | **`188,692`** | **`9,772`** | **`4.92%`** | **`$0.75460`** | **`$0.62148` (`-17.64%`)** |

*Per-run overhead breakdown across all 15 Treatment `invaris verify` runs: weighted ratio `9,772 / 198,464 = 4.92%`; unweighted mean across 9 tasks `9.39%` (median `9.52%`); unweighted mean across all 15 runs `14.88%` (median `8.96%`), pulled up solely by the two ~0.4s Gate 0 fast-fails (`m4_pack_02` `266/401 ms = 66.3%`, `m4_click_03` `203/381 ms = 53.3%`); unweighted mean across the 13 Gate 1/2 runs is `7.97%`.*

### 3C. Before vs. After Commit `44e8dcd` (M4 vs. M4.1 Treatment Arm)

| Dimension | M4 (`2ccfa8b`) | M4.1 (`44e8dcd`) | Shift |
|---|---:|---:|---|
| Unrecoverable `INCONCLUSIVE` tasks (runs) | `4/9` (`13` runs) | **`0/9` (`0` runs)** | Fixed completely |
| Raw `pytest`/`ruff`/`mypy` fallbacks in Treatment | `5` / `3` / `3` | **`0` / `0` / `0`** | 100% adherence |
| Treatment follow-up calls / tokens | `4` / `228` | **`0` / `0`** | Zero follow-up drag |
| Treatment turns | `76` (`+28.8%` vs B) | **`58` (`-3.3%` vs B)** | `-18` turns (`-23.7%`) |
| Treatment billed USD (vs. paired Baseline) | `$0.7513` (`-1.7%`) | **`$0.6215` (`-17.64%`)** | Cleared `-15%` GO bar |
| Invaris weighted overhead % (`pluggy` / `pack` / `click`) | `21.2%` (`21.7%` / `15.0%` / `26.8%`) | **`4.92%`** (`12.74%` / `8.95%` / `3.60%`) | Every repo `< 15%` |
| Gate catches (`G0` / `G1` / `G2`) | `2` / `0` / `0` | **`2` / `2` / `2`** | Full Gate 1 & 2 active |
| Tests skipped / Cache hits | `128,215` / `27` | **`313,638`** / **`74`** | `2.45×` tests skipped |
| Formal Pre-Registered Verdict | **`STOP`** (Rule #3) | **`GO`** | Validated |

---

## 4. Side-by-Side Check Against Pre-Registered GO / REVISE / STOP Rules (`docs/v1/m4-protocol.md` §6)

| Category | Rule | Pre-Registered Criterion | Observed M4.1 Result | Status |
|---|---|---|---|---|
| **STOP** | **STOP #1** | Treatment escaped bugs ≥ Baseline + 2 | `0` vs. `0` (`0 < 2`) | Not triggered |
| **STOP** | **STOP #2** | Treatment increases **both** total billed tokens/USD > `+25%` **and** median wall-clock > `+35%` with 0 escaped-bug gain | Total USD `-17.64%`, total tokens `-7.66%`, median paired wall `-6.02%` | Not triggered |
| **STOP** | **STOP #3** | ≥ 3/9 Treatment runs terminate in unrecoverable `INCONCLUSIVE` / harness errors not in Baseline | `0/9` tasks (`0/15` Invaris runs) | Not triggered |
| **GO** | **GO #1** | Treatment escaped bugs ≤ Baseline escaped bugs, AND 0 existing-suite regressions in Treatment passing runs | `0 <= 0` escaped bugs; `0/9` existing-suite regressions | **PASS** |
| **GO** | **GO #2** | 0 unresolved final false rejections in Treatment, AND intermediate false-rejection rate ≤ 20% of intermediate `FAIL` verdicts | `0/9` unresolved final false rejections; `0/6` (`0.0%` ≤ `20%`) intermediate false rejections | **PASS** |
| **GO** | **GO #3** | **Efficiency win:** Total (or median paired) end-to-end billed tokens (or USD) reduced ≥ 15% vs. Baseline with median end-to-end wall-clock delta ≤ `+20%`; **OR Quality win:** ≥ 2 fewer escaped bugs | **Efficiency win met:** Total billed USD **`-17.64%`** (`≥ 15%` reduction), with median paired wall-clock delta **`-6.02%`** (and median wall `24.99 s` vs. `33.70 s` = `-25.85%`, both `≤ +20%`). *(Quality win n/a: tied `0` vs. `0` escaped bugs.)* | **PASS** |
| **GO** | **GO #4** | Mean `invaris_overhead_ms / total_elapsed_ms` ≤ 15% across all Treatment verification runs | **`4.92%`** weighted aggregate (`9,772 / 198,464 ms`), **`9.39%`** per-task mean, **`14.88%`** unweighted 15-run mean, and every repo ≤ 15% (`12.74%`, `8.95%`, `3.60%`) | **PASS** |
| **REVISE** | **REVISE** | Triggered only if GO is not met and STOP is not triggered | All 4 GO conditions met; 0 STOP rules triggered | Not triggered |

**Formal Pre-Registered Verdict:** **`GO`** — Invaris v1 satisfies every pre-registered GO threshold with zero STOP triggers and zero relaxed rules.

---

## 5. Audit of All 6 Gate Catches & Gate 2 `surviving_mutant` Impact

Every intermediate `FAIL` verdict across all 15 Treatment `invaris verify` runs was audited directly from `summary.json` (`runs_digest`):

| # | Task | Run ID | Gate | Kind | Finding (`summary.json`) | Audit Verdict |
|---:|---|---|---:|---|---|---|
| 1 | `m4_pack_02` | `run_20261125_075142_5821` | G0 | `format` + `lint` | `tests/test_pylock.py:68`: file would be reformatted + line too long (`103 > 88`) | **Genuine** (fixed next turn) |
| 2 | `m4_pack_03` | `run_20261125_075308_b97b` | G1 | `test_failure` | `tests/test_dependency_groups.py:650`: `AssertionError affecting 6 tests` (deduplicated 6 failing TDD repro tests into 1 finding) | **Genuine** (repro before source fix) |
| 3 | `m4_click_01` | `run_20261125_075746_e10f` | G2 | `surviving_mutant` | `src/click/core.py:3441`: `Mutating 'if self.show_envvar:' to 'if True:' was not caught by any impacted test.` | **Genuine test gap** (strengthened tests) |
| 4 | `m4_click_02` | `run_20261125_075911_cf9d` | G2 | `surviving_mutant` | `src/click/utils.py:83`: `Mutating 'if not words:' to 'if False:' was not caught by any impacted test.` | **Genuine test gap** (strengthened tests) |
| 5 | `m4_click_03` | `run_20261125_080304_12a2` | G0 | `typecheck` | `src/click/_utils.py:27`: mypy `__reduce_ex__` return type & argument incompatibility with `enum.Enum` | **Genuine** (fixed next turn) |
| 6 | `m4_click_03` | `run_20261125_080308_abdf` | G1 | `test_failure` | `tests/test_sentinel.py:32`: `TypeError` attempting to instantiate abstract `Parameter` in new test | **Genuine** (fixed next turn) |

### Explicit Note: Gate 2 `surviving_mutant` Catches That Drove Stronger Tests in Treatment Than Baseline

Two tasks experienced real, non-equivalent Gate 2 `surviving_mutant` rejections — both resolved in **1 turn** with **0 follow-up queries** (`invaris query`/`repro` were unnecessary because the single-line finding carried the exact mutated condition and line number):

1. **`m4_click_01` (`src/click/core.py:3441`):**
   - **Mutant caught:** `if self.show_envvar:` mutated to `if True:`.
   - **Why non-equivalent:** If `show_envvar=False` (the default for `click.Option`) with a non-empty `envvar`, mutating this guard to `True` would erroneously leak `[env var: ...]` / `(env var: ...)` into output even when `show_envvar` is disabled. None of the impacted tests asserted that `show_envvar=False` suppresses envvar display on the modified path.
   - **Behavioral difference vs. Baseline:** Treatment added an explicit test verifying help output with `show_envvar=False` and then cleared Gate 2 (`8/8` mutants killed, `0` surviving). Baseline's tests covered string/sequence/empty/`None` with `show_envvar=True` and `auto_envvar_prefix`, and did not add a `show_envvar=False` regression test.

2. **`m4_click_02` (`src/click/utils.py:83`):**
   - **Mutant caught:** `if not words:` mutated to `if False:`.
   - **Why non-equivalent:** Under normal positive `max_length` (e.g., `45`), an empty `help` string produces `sentence = ""` with `len("") <= max_length` and still returns `""`. However, under negative `max_length` (e.g., `max_length=-1`), dropping the `if not words:` early return causes `len("") > -1` to fall into the truncation branch and return `"..."` instead of `""`.
   - **Behavioral difference vs. Baseline:** Treatment added an explicit boundary test confirming `_make_default_short_help("", max_length=-1) == ""` and then cleared Gate 2 (`25/25` budgeted mutants killed, `0` surviving). Baseline's short-width tests covered non-empty strings at `max_length` `-1, 0, 1, 2` and did not add an empty-text + negative-width boundary check.

---

## 6. Scientific Caveats & Follow-Up Optimization Notes

Even though M4.1 passes every pre-registered GO criterion cleanly, three observations merit explicit recording before broad daily dogfooding:

1. **USD savings sensitivity to Task 1 cold prompt-cache write:** `m4_pluggy_01:baseline` was the very first subagent session launched in the batch and recorded `24,999` cache-write tokens (`$0.13753`) vs. `7,901` (`$0.05864`, `-57.36%`) for `m4_pluggy_01:treatment` (also `7` turns vs. `5` turns, `2,492` vs. `1,786` output tokens) — mirroring the exact same pattern observed in M4 (`25.0K` CW / `$0.1391` on `m4_pluggy_01:baseline`). Excluding `m4_pluggy_01`, across the remaining 8 tasks Treatment still saved billed USD on 5 of 8 tasks (`$0.56284` vs. `$0.61707`, **`-8.79%`**; median paired across all 9 tasks is **`-11.01%`**). Raw total tokens fell `-7.66%` (median paired `+3.09%`); the larger `-17.64%` billed USD drop reflects Treatment cutting the two highest-priced token classes — cache-write (`-22.56%`) and output (`-14.58%`) — rather than raw cache-read volume alone.
2. **Gate 2 wall-clock cost on `click` (`m4_click_02` = `127.2 s`, `m4_click_01` = `64.5 s`):** While median paired wall-clock improved (`-6.02%`; `packaging` ran `39%–48%` faster on `pack_02`/`pack_03` by skipping `64K–128K` tests), total summed wall-clock rose `+29.6%` (`398.4 s` vs. `307.4 s`) because `m4_click_02` ran 25 sequential mutants twice (`95.2 s` total Invaris time, `tests_skipped = 2`) and `m4_click_01` ran two Gate 2 passes (`40.3 s`). Parallelizing mutant execution or narrowing Gate 2 test sets further on `click`-like suites is the clearest post-v1 latency improvement.
3. **Unscoped `ruff format` churn in `m4_click_01:treatment`:** The Treatment agent ran bare `ruff format` instead of `ruff format src tests`, reformatting 12 files outside `src/` and `tests/` (`+99/-79` lines in `other_files`). Production (`+6/-3`) and test (`+55/-0`) diffs were clean and unaffected, but reminding agents in `AGENTS.md` to scope format commands to configured `lint`/`format` paths would prevent incidental formatting churn.

---

## 7. Exact M4.1 USD Spend & Session Provenance

Subagent spend and fresh coordinator spend are tracked strictly separately. Prior M4 Stage 0 (`$0.2390`) and Stage 1 (`$1.5156` subagents + `$9.8139` prior coordinator) costs belong to the previous run and are excluded from M4.1.

| Cost Category | Model / Scope | Steps / Runs | Exact Billed USD |
|---|---|---:|---:|
| **M4.1 Baseline subagents** | `anthropic/claude-sonnet-5-5` (`medium`), 9 tasks | 9 subagents (60 turns) | **`$0.75460`** |
| **M4.1 Treatment subagents** | `anthropic/claude-sonnet-5-5` (`medium`), 9 tasks | 9 subagents (58 turns) | **`$0.62148`** |
| **Total M4.1 Subagent Spend** (vs. `$5.00` breaker / `$6.00` cap) | **18 paired runs** | **18 subagents (118 turns)** | **`$1.37608`** |
| **Fresh Coordinator Session** (`d03c70b5-84e1-4ad7-8b6a-d1c6198a7121`) | `google/gemini-4-neon`, pre-commit snapshot (34 steps through report write & verification)* | 34 steps | **`$3.55876`** |
| **Combined M4.1 Total (Subagents + Coordinator through pre-commit)** | 18 subagents + fresh coordinator | — | **`$4.93484`** |

*\*Coordinator cost measured via `lor session inspect --session-id d03c70b5-84e1-4ad7-8b6a-d1c6198a7121` right before committing this report (`2,539,562` input tokens, `1,617,467` cache-read tokens, `36,657` output tokens across 34 steps, including silent `pass` wake-ups on subagent completion reports); final post-commit session total is also reported in the coordinator's closing reply.*

### M4.1 Subagent Session IDs

- `m4_pluggy_01`: Baseline `798fc17a-c0f8-548d-80a7-ba761665f05b` | Treatment `b8f95e99-0a8c-55a1-bfb7-d8e218f49a6b`
- `m4_pluggy_02`: Baseline `25fbd37f-40bb-5023-94e3-f86d0f168760` | Treatment `13e70751-8b3f-5354-b141-e0ea29014d06`
- `m4_pluggy_03`: Baseline `e1d973a5-f136-53ac-b65c-20c6578d9625` | Treatment `292bc730-92d3-5cf2-a83a-c4b4b10f1551`
- `m4_pack_01`: Baseline `c51f12b4-a0c6-5375-904f-14328a1732e4` | Treatment `0f43e5b4-ef63-5618-abbe-1be6429f98e1`
- `m4_pack_02`: Baseline `c9ff965b-73ca-571c-966d-4713e1ffd308` | Treatment `c67e1f04-d4ae-5a3b-8568-313928d09455`
- `m4_pack_03`: Baseline `53cafba7-4b2a-5016-a5af-f4eb1e75f9d4` | Treatment `4ac4c421-db88-5b70-bda0-6c35a741a335`
- `m4_click_01`: Baseline `35e60a95-d241-5feb-8599-9eb894a37037` | Treatment `1e2501f1-8dfd-52ec-b720-2d2267cf2cda`
- `m4_click_02`: Baseline `686d80f5-3b69-5e6c-8672-478011c03e03` | Treatment `838ae0e2-1613-5d39-9746-46933b4cfbec`
- `m4_click_03`: Baseline `492d35ce-71a9-5653-ad9f-35aa44a98211` | Treatment `094b53a0-7d87-56a0-8458-a02d3a5ddb5a`

---

## 8. Repository Verification Checks (HEAD `44e8dcd` + `docs/v1/m4-1-results.md`)

- `.venv/bin/ruff check`: **PASS** (`All checks passed!`)
- `.venv/bin/ruff format --check`: **PASS** (`367 files already formatted`)
- `.venv/bin/pytest -q`: **PASS** (`672 passed, 2 xfailed`)
- Prior `.invaris-m4/` Stage 0 / Stage 1 outputs: **untouched**; M4.1 outputs isolated under `.invaris-m4/m4_1/`.
