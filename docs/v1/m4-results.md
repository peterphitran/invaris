# Invaris v1 Milestone 4 paired evaluation results

- **Pre-launch freeze commit.** `2ccfa8b` (`docs/v1/m4-protocol.md`, `experiments/v1_m4/run_m4.py`, `src/invaris/harness_sync.py`)
- **Pinned model and effort.** `anthropic/claude-sonnet-5-5`, `--effort medium`, identical across Baseline and Treatment, fresh non-forked subagent per run
- **Tool parity.** `--tools read edit write grep glob shell` (identical 6 tools in both arms)
- **Locked Treatment interface.** Workspace-scoped CLI (`.venv/bin/invaris verify --max-gate 2 --json`, `.venv/bin/invaris query`, `.venv/bin/invaris repro`) plus synced `AGENTS.md`
- **Stage 0 archive note.** The pre-audit Stage 0 dry run (`m4_pluggy_01`, $0.2390 subagent spend) is archived under `.invaris-m4/stage0-archive/` and excluded from the Stage 1 tables below. Its $0.2390 spend still counts toward the $13.50 circuit breaker and $15.00 hard cap.
- **Formal pre-registered verdict.** `STOP`. STOP Rule #3 triggered because 4 of 9 Treatment tasks hit an unrecoverable Gate 1 error (`INCONCLUSIVE: [Errno 7] Argument list too long`) when Invaris passed over 10,000 parametrized pytest nodeids on subprocess `argv`.

## 1. Summary

All 9 paired Python bug-fix tasks (18 fresh subagent runs) across `pytest-dev/pluggy`, `pypa/packaging`, and `pallets/click` finished with 0 escaped bugs (9/9 hidden acceptance passes in both arms), 0 existing-suite regressions, 0 inline suppressions or skips added, and 0 turn or wall-clock cap hits.

Running Invaris v1 frozen at `2ccfa8b` on heavily parametrized OSS suites exposed one severe scaling bug in Gate 1 (`src/invaris/adapters/pytest_cov.py`). When a modified core module impacts thousands of parametrized test nodeids (63,797 nodeids in `packaging`; over 33,000 in `click`), passing every nodeid on `pytest`'s CLI `argv` overflows macOS `ARG_MAX` (`[Errno 7] Argument list too long`) and returns `INCONCLUSIVE`.

That single bug kept 4 of 9 Treatment tasks (`m4_pack_01`, `m4_click_01`, `m4_click_02`, `m4_click_03`) from clearing `invaris verify`, producing 13 wasted `INCONCLUSIVE` runs and forcing fallback to raw `pytest`, `ruff`, and `mypy`. Pre-registered STOP Rule #3 (at least 3 of 9 unrecoverable `INCONCLUSIVE` tool failures) therefore triggered.

Splitting the 5 unaffected tasks from the 4 `ARG_MAX`-hit tasks isolates the effect:

- **Five clean tasks (`m4_pluggy_01`, `m4_pluggy_02`, `m4_pluggy_03`, `m4_pack_02`, `m4_pack_03`).** Treatment cut billed USD by 21.6% ($0.3098 vs. $0.3951), end-to-end wall-clock time by 26.4% (113.8 s vs. 154.8 s), and verification time by 51.4% (20.46 s vs. 42.06 s, skipping 128,215 unrelated tests on `packaging`). Treatment had 100% tool adherence (0 raw tool calls, 0 follow-up queries) and 0 false rejections while running Gate 0, Gate 1 diff coverage, and Gate 2 mutation testing.
- **Four `ARG_MAX`-hit tasks (`m4_pack_01`, `m4_click_01`, `m4_click_02`, `m4_click_03`).** Treatment spent 19.6% more USD ($0.4416 vs. $0.3692), 60.0% more tokens, and 20.7% more wall-clock time diagnosing and working around `[Errno 7] Argument list too long`.

## 2. Per-task results (9 tasks, 18 paired runs)

How to read the metrics in these tables:

- **Hidden acceptance pass (`Hid`) and regressions (`Reg`).** Whether the final patch passed the upstream hidden acceptance tests and left all existing repository tests passing (`0` regressions).
- **OS command-length limit (`ARG_MAX`).** The macOS subprocess argument-length ceiling that caused `[Errno 7] Argument list too long` (`INCONCLUSIVE`) when Gate 1 passed tens of thousands of parametrized test nodeids on the command line (fixed in M4.1).
- **Invaris overhead (`Overhead %`).** The share of total verification time spent inside Invaris itself (git snapshots, AST checks, SQLite cache lookups, verdict formatting) rather than inside `ruff`, `mypy`, `pytest`, and `coverage`.
- **Tool adherence (`inv` vs. raw `p/r/m`).** How many times the agent ran `invaris verify` versus calling raw `pytest`, `ruff`, or `mypy` directly.
- **Extra lookup calls (`Follow-up`).** Follow-up `invaris query` or `invaris repro` calls needed when a compact verdict lacked detail.
- **Pre-registered verdict (`GO`, `REVISE`, `STOP`).** Decision rule locked in `docs/v1/m4-protocol.md` before running the benchmark. `STOP` triggered here because 4 of 9 tasks hit the `ARG_MAX` runner failure.

Arm order alternated per protocol: odd tasks (1, 3, 5, 7, 9) ran Baseline then Treatment, and even tasks (2, 4, 6, 8) ran Treatment then Baseline. Abbreviations: Hid = hidden acceptance test, Reg = existing-suite regressions, T = turns, CR = cache read, CW = cache write, Out = output tokens (uncached input was 12 to 32 tokens per run), Wall = session wall-clock seconds, Verif = shell verification ms (Baseline) or Invaris `elapsed_ms` (`tool_ms + ov_ms`) (Treatment), Churn = production `+a/-d` / test `+a/-d`.

### 2A. Quality, turns, tokens, cost, and wall-clock time

| Task (repo, order) | Arm | Hid / Reg | Invaris verdicts (G0/G1/G2 fails) | T | Input (CR / CW) | Out | USD | Wall (s) |
|---|---|---|---|---:|---|---:|---:|---:|
| `m4_pluggy_01` (`pluggy`, B then T) | Base | PASS / 0 | n/a | 7 | 149.8K (124.8K / 25.0K) | 2,671 | $0.1391 | 28.3 |
| | Treat | PASS / 0 | 1 PASS | 5 | 99.4K (91.4K / 7.9K) | 1,948 | $0.0603 | 20.8 |
| `m4_pluggy_02` (`pluggy`, T then B) | Base | PASS / 0 | n/a | 5 | 100.6K (91.9K / 8.6K) | 2,241 | $0.0661 | 26.0 |
| | Treat | PASS / 0 | 1 FAIL (G0 lint), 1 PASS | 7 | 146.4K (137.2K / 9.2K) | 2,404 | $0.0748 | 22.3 |
| `m4_pluggy_03` (`pluggy`, B then T) | Base | PASS / 0 | n/a | 5 | 103.0K (95.0K / 8.0K) | 1,682 | $0.0582 | 19.0 |
| | Treat | PASS / 0 | 1 PASS | 5 | 97.7K (90.9K / 6.7K) | 1,592 | $0.0519 | 19.7 |
| `m4_pack_01` (`packaging`, T then B) | Base | PASS / 0 | n/a | 12 | 308.2K (290.6K / 17.5K) | 4,430 | $0.1434 | 78.3 |
| | Treat | PASS / 0 | 2 INCONC (`ARG_MAX`) | 14 | 364.3K (348.0K / 16.3K) | 3,496 | $0.1350 | 64.4 |
| `m4_pack_02` (`packaging`, B then T) | Base | PASS / 0 | n/a | 6 | 117.5K (110.7K / 6.7K) | 1,753 | $0.0554 | 36.3 |
| | Treat | PASS / 0 | 1 PASS | 6 | 118.8K (111.6K / 7.2K) | 1,800 | $0.0578 | 25.6 |
| `m4_pack_03` (`packaging`, T then B) | Base | PASS / 0 | n/a | 6 | 132.0K (121.7K / 10.3K) | 2,296 | $0.0763 | 45.1 |
| | Treat | PASS / 0 | 1 PASS | 6 | 130.7K (121.2K / 9.5K) | 1,498 | $0.0650 | 25.5 |
| `m4_click_01` (`click`, B then T) | Base | PASS / 0 | n/a | 6 | 137.4K (125.6K / 11.8K) | 2,547 | $0.0852 | 28.7 |
| | Treat | PASS / 0 | 2 INCONC (`ARG_MAX`) | 10 | 230.0K (217.8K / 12.2K) | 2,782 | $0.0985 | 41.9 |
| `m4_click_02` (`click`, T then B) | Base | PASS / 0 | n/a | 5 | 101.0K (92.9K / 8.1K) | 2,607 | $0.0677 | 33.4 |
| | Treat | PASS / 0 | 5 INCONC (`ARG_MAX`) | 12 | 274.9K (262.6K / 12.3K) | 3,642 | $0.1120 | 58.9 |
| `m4_click_03` (`click`, B then T) | Base | PASS / 0 | n/a | 7 | 142.9K (134.9K / 8.0K) | 2,740 | $0.0729 | 37.4 |
| | Treat | PASS / 0 | 1 FAIL (G0 mypy), 4 INCONC (`ARG_MAX`) | 11 | 241.0K (230.2K / 10.7K) | 3,016 | $0.0961 | 49.4 |

### 2B. Compute split, overhead, diff churn, adherence, and follow-up telemetry

| Task | Arm | Subprocess / Invaris timing | Overhead % | Diff churn (prod / test) | Suppr / cap | Adherence (`inv` vs. raw `p/r/m`) | Follow-up (calls / tok) |
|---|---|---|---:|---|---|---|---:|
| `m4_pluggy_01` | Base | 2,970 ms shell | n/a | `+4/-2` / `+58/-0` | 0 / No | `0` vs. `1/1/1` | n/a |
| | Treat | 2,615 ms (2,142 tool + 473 ov) | 18.1% | `+4/-2` / `+60/-0` | 0 / No | `1` vs. `0/0/0` | 0 / 0 |
| `m4_pluggy_02` | Base | 3,142 ms shell | n/a | `+5/-0` / `+63/-0` | 0 / No | `0` vs. `1/1/1` | n/a |
| | Treat | 2,020 ms (1,313 tool + 707 ov) | 35.0% | `+4/-0` / `+53/-0` | 0 / No | `3*` vs. `0/0/0` | 0 / 0 |
| `m4_pluggy_03` | Base | 3,094 ms shell | n/a | `+4/-2` / `+6/-1` | 0 / No | `0` vs. `1/1/1` | n/a |
| | Treat | 3,406 ms (2,845 tool + 561 ov) | 16.5% | `+4/-2` / `+11/-1` | 0 / No | `1` vs. `0/0/0` | 0 / 0 |
| `m4_pack_01` | Base | 31,498 ms shell | n/a | `+1/-2` / `+18/-0` | 0 / No | `0` vs. `5/4/3` | n/a |
| | Treat | 5,194 ms (4,164 tool + 1,030 ov) + raw fallback | 19.8% | `+1/-2` / `+19/-0` | 0 / No | `2` vs. `2/1/1` | 1 (`repro`) / 57 |
| `m4_pack_02` | Base | 15,446 ms shell | n/a | `+1/-1` / `+16/-2` | 0 / No | `0` vs. `1/1/1` | n/a |
| | Treat | 6,343 ms (5,534 tool + 809 ov; 64,071 skipped) | 12.8% | `+1/-1` / `+18/-2` | 0 / No | `1` vs. `0/0/0` | 0 / 0 |
| `m4_pack_03` | Base | 17,412 ms shell | n/a | `+1/-3` / `+31/-0` | 0 / No | `0` vs. `2/2/2` | n/a |
| | Treat | 6,080 ms (5,277 tool + 803 ov; 64,144 skipped) | 13.2% | `+5/-1` / `+28/-0` | 0 / No | `1` vs. `0/0/0` | 0 / 0 |
| `m4_click_01` | Base | 5,647 ms shell | n/a | `+8/-3` / `+54/-0` | 0 / No | `0` vs. `1/1/1` | n/a |
| | Treat | 3,633 ms (2,755 tool + 878 ov) + raw fallback | 24.2% | `+5/-3` / `+48/-0` | 0 / No | `2` vs. `1/1/1` | 1 (`repro`) / 57 |
| `m4_click_02` | Base | 9,070 ms shell | n/a | `+21/-18` / `+15/-1` | 0 / No | `0` vs. `2/2/2` | n/a |
| | Treat | 8,010 ms (5,960 tool + 2,050 ov) + raw fallback | 25.6% | `+17/-18` / `+18/-2` | 0 / No | `5` vs. `1/1/1` | 1 (`repro`) / 57 |
| `m4_click_03` | Base | 9,221 ms shell | n/a | `+12/-0` / `+52/-0` | 0 / No | `0` vs. `3/2/3` | n/a |
| | Treat | 7,294 ms (5,141 tool + 2,153 ov) + raw fallback | 29.5% | `+9/-0` / `+31/-0` | 0 / No | `5` vs. `1/0/0` | 1 (`repro`) / 57 |

*In `m4_pluggy_02`, 1 of the 3 shell commands containing `invaris verify` failed at a preceding BSD `sed -i` before `&&`, so `invaris verify` executed twice (2 DB runs).*

## 3. Aggregate comparison and per-repository breakdown

### 3A. Full 9-task aggregate

| Metric | Baseline (9 runs) | Treatment (9 runs) | Delta (T vs. B) |
|---|---:|---:|---:|
| Hidden acceptance pass / escaped bugs | 9/9 (0 escaped) | 9/9 (0 escaped) | Tied (0 vs. 0) |
| Existing-suite regressions / static clean | 0 / 9/9 | 0 / 9/9 | Tied |
| False rejections (verification rules) | n/a | 0 final / 0 of 2 (0%) intermediate `FAIL`s | Clean |
| Unrecoverable `INCONCLUSIVE` runner errors | 0/9 | 4/9 tasks (13/20 Invaris runs, all `ARG_MAX`) | STOP Rule #3 |
| Gate catches (G0 / G1 / G2) | n/a | 2 / 0 / 0 (both G0 genuine: `RUF012`, mypy) | n/a |
| Total turns | 59 | 76 | +28.8% |
| Total input tokens | 1,292,367 | 1,703,244 | +31.8% |
| Cache read / cache write / uncached input | 1,188,368 / 103,861 / 138 | 1,611,043 / 92,027 / 174 | +35.6% / -11.4% / +26.1% |
| Total output tokens | 22,967 | 22,178 | -3.4% |
| Total billed tokens (input + output) | 1,315,334 | 1,725,422 | +31.2% (median task +17.7%) |
| Total billed USD (subagents) | $0.7642 | $0.7513 | -1.7% |
| Total wall-clock time (median per task) | 332.6 s (33.4 s) | 328.5 s (25.6 s) | -1.2% (median -14.3%) |
| Verification wall time (shell total) | 97,500 ms | 71,553 ms (Invaris 44,595 ms + fallback) | -26.6% |
| Invaris `tool_elapsed_ms` vs. `invaris_overhead_ms` | n/a | 35,131 ms tool / 9,464 ms ov (21.2%) | Exceeds 15% cap |
| Tests skipped by impact or cache | 0 | 128,215 (27 cache hits) | n/a |
| Diff churn (prod / test lines) | `+57/-31` / `+313/-4` | `+50/-29` / `+286/-5` | Slightly smaller |
| Suppressions added / budget-starved runs | 0 / 0 | 0 / 0 | Clean |
| Treatment adherence (`verify`/`repro`/`query` vs. raw `p/r/m`) | `0/0/0` vs. `17/15/15` | `21/4/0` vs. `5/3/3` (raw only on 4 `ARG_MAX` tasks) | 100% on 5 clean |
| Follow-up telemetry (`follow_up_calls_total` / tokens) | n/a | 4 calls / 228 est tokens (all 4 on `ARG_MAX`) | 0 on 5 clean |

### 3B. Overhead and cost breakdown by repository

| Repository (tasks) | Baseline verif shell (ms) | Treatment Invaris elapsed (ms) | Treatment `tool_elapsed_ms` | Treatment `invaris_overhead_ms` | Overhead % | Baseline USD | Treatment USD | Notes |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| `pluggy` (3) | 9,206 | 8,041 | 6,300 | 1,741 | 21.7% | $0.2634 | $0.1869 (-29.0%) | 3/3 clean; 0.07 s pytest makes 400 to 550 ms Python and git startup 21.7% |
| `packaging` (3) | 64,356 | 17,617 | 14,975 | 2,642 | 15.0% | $0.2751 | $0.2578 (-6.3%) | 2/3 clean (13.0% ov, 128K tests skipped); `m4_pack_01` hit `ARG_MAX` |
| `click` (3) | 23,938 | 18,937 | 13,856 | 5,081 | 26.8% | $0.2258 | $0.3066 (+35.8%) | 0/3 clean; all 3 hit `ARG_MAX` before Gate 1 ran any tests |

### 3C. Diagnostic split: 5 clean tasks vs. 4 `ARG_MAX`-affected tasks

| Subset | Tasks | Billed USD (B to T) | Total tokens (B to T) | Wall-clock (B to T) | Verif time (B shell to T Invaris) | Invaris overhead % |
|---|---|---:|---:|---:|---:|---:|
| Clean (no `ARG_MAX`) | `pluggy_01..03`, `pack_02`, `pack_03` (5) | $0.3951 to $0.3098 (-21.6%) | 613.5K to 602.2K (-1.8%) | 154.8 s to 113.8 s (-26.4%) | 42.1 s to 20.5 s (-51.4%) | 16.4% (13.0% on `packaging`) |
| `ARG_MAX`-affected | `pack_01`, `click_01..03` (4) | $0.3692 to $0.4416 (+19.6%) | 701.8K to 1,123.2K (+60.0%) | 177.8 s to 214.7 s (+20.7%) | 55.4 s to 24.1 s + raw fallback | 25.3% (no test execution) |

## 4. Application of pre-registered decision rules (`docs/v1/m4-protocol.md` §6)

| Rule | Pre-registered criterion | Observed result | Triggered? |
|---|---|---|---|
| STOP #1 | Treatment escaped bugs >= Baseline + 2 | 0 vs. 0 | No |
| STOP #2 | Treatment increases both total USD/tokens > +25% and median wall-clock > +35% with 0 escaped-bug gain | USD -1.7% (tokens +31.2%), median wall -14.3% | No |
| STOP #3 | At least 3/9 Treatment runs end in unrecoverable `INCONCLUSIVE` or tool errors not in Baseline | 4/9 tasks (`m4_pack_01`, `m4_click_01`, `m4_click_02`, `m4_click_03`) | Yes (STOP) |
| GO #1 | Treatment escaped <= Baseline and 0 regressions | 0 <= 0, 0 regressions | Pass |
| GO #2 | 0 unresolved final false rejections; intermediate false-rejection rate <= 20% | 0/2 (0%) on rule `FAIL`s, but 4/9 unresolved `INCONCLUSIVE` blocks | Fail (`ARG_MAX`) |
| GO #3 | At least 15% billed token or USD reduction (median or total) with median wall <= +20%, or >= 2 fewer escaped bugs | Total USD -1.7%, total tokens +31.2%, escaped tied (0 vs. 0) | Fail (`ARG_MAX`) |
| GO #4 | Mean `invaris_overhead_ms / total_elapsed_ms` <= 15% | 21.2% overall (16.4% clean; 13.0% clean `packaging`) | Fail |

Formal decision: `STOP` under pre-registered Rule #3. Do not ship v1 until the Gate 1 `ARG_MAX` bug is fixed and re-verified.

## 5. Total USD spend and session provenance

| Cost category | Sessions / steps | Actual billed USD |
|---|---:|---:|
| Stage 0 dry-run subagents (`m4_pluggy_01`, archived) | 2 subagents | $0.2390 |
| Stage 1 Baseline subagents (9 tasks) | 9 subagents | $0.7642 |
| Stage 1 Treatment subagents (9 tasks) | 9 subagents | $0.7513 |
| Cumulative subagent spend (vs. $13.50 breaker / $15.00 cap) | 20 subagents | $1.7546 |
| Coordinator Stage 0 (driver build and dry run) | 28 steps | $1.9805 |
| Coordinator Stage 1 (9-task audit, prep, and orchestration) | 51 steps | $7.8334 |
| Total end-to-end M4 spend (subagents + coordinator) | 20 subagents + main | $11.5685 |

### Stage 1 subagent session IDs

- `m4_pluggy_01`: Baseline `4b4d2998-168b-557b-b3cd-c8a66b210670` | Treatment `d9b5a37a-d25c-5c98-b21d-67cc2ccc563b`
- `m4_pluggy_02`: Baseline `97c85085-1f28-58fe-a604-7a10c3ddd1c7` | Treatment `cb6a7ae5-235c-51dd-91c5-b10d59c2ab66`
- `m4_pluggy_03`: Baseline `814e48cd-2c41-5a85-9f90-dfe701dbf70a` | Treatment `e9de6867-bba6-58ff-bbff-111201a5d7c3`
- `m4_pack_01`: Baseline `d97b2c9c-baa8-5bfa-af28-1845dc91ad40` | Treatment `7e5bcb01-e841-53d1-9090-6dc95cb5b470`
- `m4_pack_02`: Baseline `89eb2e77-7976-5184-9b22-4bb4fa780038` | Treatment `c0e93443-2063-53fc-a20c-44db45240891`
- `m4_pack_03`: Baseline `511f78bd-4645-5f30-bb07-efcea27d08b1` | Treatment `14b4dad3-7261-54ca-bfd4-bc0167f00971`
- `m4_click_01`: Baseline `d6444578-7049-56ed-9111-ffac6a7c868c` | Treatment `562ae2a1-e1a3-532b-92b7-00ec972a0a3c`
- `m4_click_02`: Baseline `7150cdb9-8a69-57f7-b1c3-27426bb0ef47` | Treatment `99d163b6-b52b-5437-9c2f-83a2b9b5ad91`
- `m4_click_03`: Baseline `a6b4ac92-4fe7-599b-a20d-d6ba668aa853` | Treatment `916261e3-8f62-5483-98ba-2da30a81954b`

## 6. Failure-mode breakdown and next change

### Where Invaris helped

1. **Test-selection speedup on large modular repos (`m4_pack_02`, `m4_pack_03`).** AST impact selection skipped 64,071 and 64,144 unrelated parametrized tests. Verification time dropped by 57% to 70% and end-to-end wall-clock time dropped by 30% to 44% while still running 100% diff branch coverage and Gate 2 mutation testing (5/5 mutants killed on each) at 12.8% to 13.2% overhead.
2. **Zero-noise Gate 0 catches and disciplined follow-ups.** Both Gate 0 `FAIL` verdicts (`m4_pluggy_02` Ruff `RUF012`, `m4_click_03` mypy `__reduce_ex__` signature mismatch) caught genuine bugs that agents fixed on the next turn with 0 follow-up queries (`follow_up_calls_total = 0` on all 5 clean tasks).
3. **Fail-closed behavior under error.** When Gate 1 hit `[Errno 7]`, Invaris returned `INCONCLUSIVE` on all 13 occurrences, never returned `PASS`, and never cached the error.
4. **Lower billed cost on unaffected tasks.** Treatment cut billed USD by 21.6% and wall-clock time by 26.4% across the 5 clean tasks. Even on small `pluggy`, Treatment was 29.0% cheaper because agents ran one `invaris verify` call instead of separate lint, typecheck, and pytest loops.

### Where Invaris added friction

1. **Gate 1 `ARG_MAX` crash on heavily parametrized suites (4 of 9 tasks).** `src/invaris/adapters/pytest_cov.py` passed every selected pytest nodeid on the command line (`pytest file.py::test_x[p1] file.py::test_x[p2] ...`). Editing `_parser.py` in `packaging` expanded to 63,797 nodeids, and editing `core.py`, `utils.py`, or `_utils.py` in `click` expanded to over 33,000 nodeids, overflowing macOS `ARG_MAX` (`[Errno 7] Argument list too long`). Agents spent 2 to 5 retry turns and 4 `repro` calls diagnosing the error before falling back to raw tools.
2. **High percentage overhead on sub-second repos (`pluggy`, 21.7%).** On `pluggy` (0.07 s pytest), fixed per-invocation overhead of 350 to 550 ms for Git snapshotting, file hashing, SQLite, and Gate 2 mirror copying exceeded the 15% ratio target even though absolute overhead stayed under 0.6 s.
3. **No escaped-bug separation on this corpus (9/9 vs. 9/9).** With single-module bug descriptions and `anthropic/claude-sonnet-5-5`, both Baseline and Treatment solved all 9 tasks with no regressions. Measuring defect-prevention lift would require harder multi-file tasks or weaker models.

### Main next change

Stop passing parametrized nodeids on `argv` across Gate 1, Gate 2, and `HEAD` baseline attribution:

- When all collected nodeids in a file are selected (the common case for AST fallback and file-level selection), pass the file path (`tests/test_options.py`) instead of individual parametrized nodeids.
- When a strict subset of nodeids within a file is selected, write them to a temporary file (`INVARIS_NODEIDS_FILE=<tmpfile>`) and filter inside `src/invaris/_plugins/invaris_gate1_plugin.py` (`pytest_collection_modifyitems`). This removes `ARG_MAX` limits and speeds up pytest startup on parametrized suites.
- Collapse duplicate `git` and file-hash passes so fixed overhead on `pluggy` drops from about 450 ms below 250 ms.
