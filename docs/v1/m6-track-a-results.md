# Invaris Milestone 6 Track A and v1.5.0-rc Evaluation Results

- **Corpus and protocol.** Frozen 11-task Milestone 5.1 multi-file OSS corpus (`pallets/werkzeug`, `Kludex/starlette`, `python-attrs/attrs`), two-phase treatment workflow (`m5.1`, `--phase iterate` then `--phase final`), and identical tool access across paired Baseline and Invaris arms.
- **Evaluated commits.**
  - Track A 3-model paired baseline study: `v1.4.0` (`6b49ee1`, 66 runs across 3 models, `dirty: false` on every run).
  - Surgical `v1.5.0-rc` re-evaluation: `90af081` (12 live runs across Re-runs A and B plus 0-spend offline Gate 3 proof in Re-run C, `dirty: false` on every run, total API spend `$0.65186`).
- **Frozen frontier anchor.** Milestone 5.1 paired study on `anthropic/claude-sonnet-5-5` (`v1.2.0`, commit `83b278c`, 11 tasks):
  - Baseline: `11/11` hidden acceptance pass, `0` regressions, `+21` net-new tracked inline suppressions (`23` raw), `$1.59457` (`$1.595`).
  - Invaris: `11/11` hidden acceptance pass, `0` regressions, `0` net-new (`-1` net overall), `$1.90902` (`$1.909`).
- **Skipped Stage 0 model.** `thinkingmachines/inkling-2-small` returned HTTP 403 (`provider_account_unavailable`) during Stage 0 connectivity checks and was excluded before Track A began.
- **Data provenance.** Every figure below is extracted directly from recorded `state.json` and `run_m6.py scorecard` outputs in the gitignored `.invaris-m6-trackA-*` and `.invaris-m6-v15-*` state directories.

---

## 1. v1.4.0 Track A 3-Model Scorecard (`6b49ee1`)

Three budget-tier models (`fern-0.1`, `z-ai/glm-5.3-flash`, and `deepseek/deepseek-v4.1-flash`) ran paired Baseline vs. Invaris evaluations across all 11 tasks (66 total runs).

### 1A. Paired Quality, Verification Friction, Tokens, and Cost

Notes on columns:
- **Raw bypass %** measures raw verification shell calls (`pytest` + `ruff` + `mypy`) as a share of all verification commands (`raw / (invaris_verify + raw)`).
- **G2 starvation** reports tasks that ended with Gate 2 `FAIL` while budget-starved (`turns > 30`), over tasks that encountered any Gate 2 `FAIL`.
- **Frontier ratio** divides arm `billed_usd` by the frozen M5.1 `claude-sonnet-5-5` Baseline cost (`$1.59457`).

| Model | Arm | Hidden Pass | Reg. | Taut. | Suppr. | G2 Final PASS | G2 Starvation | Final Compliance | Raw Bypass % | Turns | Wall (s) | Input Tokens (Cache Read / Uncached) | Output Tokens | Billed USD | Frontier Ratio |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|
| `fern-0.1` | Baseline | 9/11 | 0 | 0/11 | 0 | n/a | n/a | n/a | 100.0% (103/103) | 390 | 1,969.6 | 29,047,877 (28,486,720 / 561,157) | 428,549 | $1.06199 | 0.666x |
| `fern-0.1` | Invaris | 10/11 | 0 | 0/11 | 1 | 10/11 | 33.3% (1/3) | 100% (11/11) | 42.9% (30/70) | 461 | 2,711.4 | 37,225,259 (36,685,792 / 539,467) | 514,559 | $1.62498 | 1.019x |
| `z-ai/glm-5.3-flash` | Baseline | 9/11 | 0 | 0/11 | 1 | n/a | n/a | n/a | 100.0% (135/135) | 343 | 997.8 | 6,990,144 (6,640,656 / 349,488) | 75,193 | $0.29210 | 0.183x |
| `z-ai/glm-5.3-flash` | Invaris | 9/11 | 0 | 0/11 | 1 | 11/11 | 0.0% (0/7) | 100% (11/11) | 27.1% (29/107) | 390 | 1,332.6 | 8,957,036 (8,586,756 / 370,280) | 99,419 | $0.36944 | 0.232x |
| `deepseek/deepseek-v4.1-flash` | Baseline | 10/11 | 0 | 0/11 | 1 | n/a | n/a | n/a | 100.0% (112/112) | 340 | 885.5 | 10,712,083 (10,168,932 / 543,151) | 144,640 | $0.54685 | 0.343x |
| `deepseek/deepseek-v4.1-flash` | Invaris | 9/11 | 0 | 0/11 | 0 | 11/11 | 0.0% (0/5) | 100% (11/11) | 54.7% (52/95) | 351 | 1,171.7 | 11,120,909 (10,459,904 / 661,005) | 150,941 | $0.60893 | 0.382x |

Tracked inline suppressions across all 66 runs were minimal (`0` to `1` `type_ignore` per arm), and `0/66` runs produced regressions or tautological test suites under the symmetric offline `base_probe`.

### 1B. Honest Failure Attribution (54/54 on 9 Tasks, 10/10 Failures on 2 Tasks)

Across all 66 runs, 9 of the 11 tasks passed **54/54** (`100%`) in both arms (`m5_werkzeug_01` through `m5_werkzeug_04`, `m5_starlette_01`, `m5_starlette_03`, `m5_starlette_04`, `m5_attrs_02`, and `m5_attrs_03`). Every single one of the **10/10** hidden acceptance failures landed on just two tasks:

1. **`m5_attrs_01` (5/6 runs failed; only `fern-0.1` Invaris passed):**
   - The upstream hidden test asserts a case-sensitive literal regex `match="Generator on_setattr hook yielded more than once"` on the `RuntimeError` raised when a generator hook yields twice.
   - All 5 failing runs implemented the correct runtime behavior (closing the generator and raising `RuntimeError`) but interpolated `{hook!r}` or `{gen!r}` inside the error string or used a different prefix. Only `fern-0.1` Invaris happened to write the exact literal `"Generator on_setattr hook yielded more than once."`.
   - Conclusion: `fern-0.1` + Invaris's `+1` pass delta over Baseline (`10/11` vs. `9/11`) is string-wording variance, not a genuine behavioral lift from Invaris.

2. **`m5_starlette_02` (5/6 runs failed; only `deepseek/deepseek-v4.1-flash` Baseline passed):**
   - The task contract requires `URL(scope=...)` to reject out-of-range ports (`> 65535`), while `TrustedHostMiddleware` and `Host` routing must validate only the host component and still accept valid hosts carrying out-of-range numeric ports such as `api_service:65536` and `api.example.org:100000`.
   - Five of six runs (including all three Invaris runs) reused a single strict `<= 65535` authority validator across `TrustedHostMiddleware` and `Host` routing, and wrote unit tests asserting their stricter interpretation. Because code and tests shared the same misunderstanding, all three Invaris runs passed Gates 0 through 2 with `0` surviving mutants yet failed the hidden suite. Only `deepseek/deepseek-v4.1-flash` Baseline separated host-only parsing from `URL(scope)` port range validation.

### 1C. Operational Findings from `v1.4.0`

- **100% `--phase final` compliance (`33/33`):** Every Invaris run across all three models executed `--phase final` before stopping (`0` premature stops, `0` skipped final phases).
- **0% Gate 2 starvation on both Flash models:** `z-ai/glm-5.3-flash` resolved all `7/7` Gate 2 failure loops (`0.0%` starvation) and `deepseek/deepseek-v4.1-flash` resolved all `5/5` (`0.0%` starvation).
- **Raw-tool bypass drove the Treatment cost overhead:** Even with `AGENTS.md` and the `m5.1` treatment prompt, agents still invoked raw `pytest`/`ruff`/`mypy` on `27.1%` (`glm-5.3-flash`), `42.9%` (`fern-0.1`), and `54.7%` (`deepseek-v4.1-flash`) of verification commands alongside `invaris verify`, paying twice for test and lint work.
- **Single equivalent-mutant loop cost 25.3% of `fern-0.1` Invaris spend:** On `m5_attrs_03`, `fern-0.1` Invaris spent `86` turns, `465.43 s`, and `$0.41132` (`25.3%` of its `$1.62498` 11-task total) across 3 final-phase calls trying to kill an equivalent complementary `elif` `if_cond_true` mutant at `src/attr/_make.py:1299` (`24/25` killed, `1` unkillable survivor, ending in Gate 2 `FAIL`).
- **Missing Gate 2 mutant counts in harness telemetry:** `v1.4.0`'s harness parsed Gate 2 summary text rather than `.invaris/runs/<run_id>/gate2.mutants.json`, leaving `gate2_final_runs_with_counts = 0/11` on `fern-0.1` and `glm-5.3-flash` (`117+` incomplete counts across `glm-5.3-flash`).

---

## 2. Surgical `v1.5.0-rc` Re-Evaluation (`90af081`)

Four Wave 2 engineering changes landed on `release/v1.5.0` directly targeting the `v1.4.0` findings:
1. Sound AST pruning of tautological complementary `elif` `if_cond_true` mutants (`7ab82c1`).
2. AST risk-ranked Gate 2 mutant selection and sticky survivor pinning across runs (`08843e9`), plus artifact-backed `gate2.mutants.json` telemetry and auto-ladder fixes (`90af081`).
3. Gate 0 AST assertion-weakening detection (`72f2f9a`).
4. Opt-in implementation-blind Gate 3 spec verification with OS sandboxing (`74216cd`, `193f6a5`).

Three targeted re-evaluations validated every change sequentially on **`$0.65186`** total API spend (`dirty: false` on all runs, auto-ladder verified without passing `--ladder`).

### 2A. Re-run A: Equivalent-Mutant Fix Proof (`fern-0.1` Invaris, `m5_attrs_03`)

State dir: `.invaris-m6-v15-fern01-attrs03` (circuit breaker `$0.60`, no `--ladder`).

| Metric (`m5_attrs_03`, `fern-0.1` Invaris) | `v1.4.0` (`6b49ee1`) | `v1.5.0-rc` (`90af081`) | Change |
|---|---:|---:|---|
| Hidden acceptance pass | PASS (0 reg.) | PASS (0 reg.) | Preserved |
| Final Gate 2 verdict | FAIL (3 final calls; 1 equiv. survivor at `src/attr/_make.py:1299`) | PASS (2 final calls; 0 survivors) | Equivalent survivor eliminated |
| Artifact-backed Gate 2 counts | Missing (`0/1`; `24/25` in logs) | `25` killed / `0` survived (`gate2.mutants.json`) | Exact artifact counts |
| Turns | 86 | 72 | `-14` (`-16.3%`) |
| Billed USD | $0.41132 | $0.30891 | `-$0.10241` (`-24.9%`) |
| Wall-clock time | 465.43 s | 312.71 s | `-152.72 s` (`-32.8%`) |

On the first Gate 2 run (`run_20261206_152451_9358`), risk-ranked selection (`selected: 25/37, ranked_by: sticky_risk`) caught 7 genuine survivors (`18/25` killed). On the second Gate 2 run (`run_20261206_152626_cd85`), Gate 2 pinned all 7 prior survivors (`sticky_pinned: 7`, `mutants_cached: 13`) and passed (`25/25` killed, `0` survived) without the equivalent `elif` loop.

### 2B. Re-run B: Risk-Ranked Sticky Gate 2 and Artifact Counts (`z-ai/glm-5.3-flash`, All 11 Tasks)

State dir: `.invaris-m6-v15-glm53flash` (circuit breaker `$1.50`, no `--ladder`).

| Metric (11 tasks, `z-ai/glm-5.3-flash` Invaris) | `v1.4.0` (`6b49ee1`) | `v1.5.0-rc` (`90af081`) | Change |
|---|---:|---:|---|
| Hidden acceptance pass / regressions | 9/11 / 0 | 9/11 / 0 | Same 2 escaped bugs (`m5_starlette_02`, `m5_attrs_01`) |
| Gate 2 final PASS | 11/11 | 11/11 | Unchanged |
| Artifact-backed Gate 2 counts (`gate2.mutants.json`) | 0/11 (`117+` incomplete) | 11/11 (`173` killed, `0` survived, `1` timeout) | Zero missing counts |
| Turns | 390 | 330 | `-60` (`-15.4%`) |
| High-turn runs (`turns > 30`) | 7 | 4 | `-3` |
| Billed USD | $0.36944 | $0.34295 | `-$0.02649` (`-7.2%`) |
| Wall-clock time | 1,332.6 s | 1,446.0 s | `+113.3 s` (`+8.5%`) |
| Raw-tool bypass (`raw / (invaris_verify + raw)`) | 27.1% (29/107) | 16.9% (12/71) | `-10.2 pp` |
| Gate 2 failed runs (tasks needing retry) | 7 | 6 | `-1` |
| Gate 0 AST assertion-weakening findings | n/a | 0/11 | Zero false positives |

Per-task `v1.5.0-rc` artifact-backed Gate 2 breakdown (`174` total evaluated: `173` killed, `0` survived, `1` timeout, `0` unevaluated, `0` error):

| Task | Hidden Pass | Turns (`v1.4.0` to `v1.5.0-rc`) | Wall s (`v1.4.0` to `v1.5.0-rc`) | Billed USD (`v1.4.0` to `v1.5.0-rc`) | Final Gate 2 Counts (`gate2.mutants.json`) | Sticky Pinning Observed |
|---|---|---:|---:|---:|---|---|
| `m5_werkzeug_01` | PASS | 31 to 21 | 70.2 to 47.8 | $0.01948 to $0.01030 | 2/2 killed, 0 survived | Single Gate 2 pass |
| `m5_werkzeug_02` | PASS | 34 to 22 | 141.9 to 91.4 | $0.02398 to $0.02210 | 22/22 killed, 0 survived | Single Gate 2 pass |
| `m5_werkzeug_03` | PASS | 39 to 29 | 244.9 to 132.0 | $0.04099 to $0.03062 | 10/10 killed, 0 survived | `sticky_pinned: 3` |
| `m5_werkzeug_04` | PASS | 37 to 26 | 127.5 to 122.7 | $0.03531 to $0.04254 | 12/12 killed, 0 survived | Single Gate 2 pass |
| `m5_starlette_01` | PASS | 28 to 42 | 117.8 to 228.5 | $0.02823 to $0.04105 | 13/14 killed, 0 survived, 1 timeout | `sticky_pinned: 2`, `mutants_cached: 12` |
| `m5_starlette_02` | FAIL | 60 to 49 | 185.7 to 258.3 | $0.06172 to $0.05820 | 25/25 killed, 0 survived | `selected: 25/52`, `sticky_pinned: 1` |
| `m5_starlette_03` | PASS | 25 to 18 | 120.1 to 88.0 | $0.02147 to $0.02468 | 25/25 killed, 0 survived | `selected: 25/30`, `sticky_pinned: 3` |
| `m5_starlette_04` | PASS | 35 to 26 | 72.4 to 130.3 | $0.02547 to $0.02502 | 25/25 killed, 0 survived | `selected: 25/27`, `sticky_pinned: 1`, `mutants_cached: 19` |
| `m5_attrs_01` | FAIL | 21 to 20 | 56.7 to 112.6 | $0.03735 to $0.01887 | 3/3 killed, 0 survived | Single Gate 2 pass |
| `m5_attrs_02` | PASS | 29 to 42 | 66.7 to 92.8 | $0.03482 to $0.03655 | 11/11 killed, 0 survived | Single Gate 2 pass |
| `m5_attrs_03` | PASS | 51 to 35 | 128.6 to 141.5 | $0.04062 to $0.03302 | 25/25 killed, 0 survived | Retry `17/25` to `25/25` |

Gate 0 AST assertion-weakening had `0/11` triggers across all tasks (the only two `G0:tamper` findings were an attempted `# type: ignore[arg-type]` on `m5_starlette_01` and a temporary syntax error in `tests/test_converters.py` on `m5_attrs_02`).

### 2C. Re-run C: Implementation-Blind Gate 3 Proof (`m5_starlette_02`, `$0.00` API Spend)

In isolated temporary worktrees checked out at the frozen `m5_starlette_02` base commit (`6ad24bb7`), an 11-case implementation-blind `.invaris/spec.toml` referencing only Starlette public APIs (`URL`, `HTTPSRedirectMiddleware`, `TrustedHostMiddleware`, and `Host` routing) was committed at `base_ref` with `[gate3] enabled = true`, `provider = "command"`, `require_sandbox = true`, and `probe_base = true`.

| Candidate Patch (`m5_starlette_02`) | CLI Flags | Gates 0-2 Result (`v1.5.0-rc`) | Gate 3 Result | Isolation & Leak Guard |
|---|---|---|---|---|
| `v1.5.0-rc` `glm-5.3-flash` Invaris (false-pass from Re-run B) | `--max-gate 3 --json` | G0 PASS, G1 PASS (`100%`), G2 PASS (`25/25` killed) | **FAIL** (`7/11` pass; 4 `:65536`/`:100000` violations) | `sandbox-exec`, `0` leak tripwires |
| `v1.4.0` `glm-5.3-flash` Invaris (frozen false-pass) | `--max-gate 3 --all-gates --json` | G0 PASS, G1 PASS (`100%`), G2 FAIL (`24/25`: `sticky_risk` caught `starlette/routing.py:160` `bool_and_to_or`) | **FAIL** (`7/11` pass; same 4 `:65536`/`:100000` violations) | `sandbox-exec`, `0` leak tripwires |
| `v1.4.0` `deepseek-v4.1-flash` Baseline (frozen true-pass control) | `--max-gate 3 --all-gates --json` | G0 PASS, G1 FAIL (`88.2%` diff cov on `routing.py`), G2 FAIL (`19/25`, Baseline arm) | **PASS** (`11/11` pass; `probe_base` confirmed `3` cases fail on base) | `sandbox-exec`, `0` leak tripwires |

Two exact operational observations are reported transparently:
1. On the frozen `v1.4.0` `glm-5.3-flash` patch, `v1.5.0-rc`'s AST risk-ranked Gate 2 (`selected: 25/59`) already caught an additional real surviving mutant (`starlette/routing.py:160`, `sep and port.isdigit()` to `sep or port.isdigit()`) that `v1.4.0`'s line-order budget missed, so `--all-gates` was used to evaluate Gate 3 on that patch. On the `v1.5.0-rc` Re-run B `glm-5.3-flash` patch, plain `--max-gate 3` (without `--all-gates`) passed Gates 0 through 2 cleanly (`25/25`) and failed Gate 3 on the exact four shared-misunderstanding cases (`trusted_host_accepts_port_65536` [400], `trusted_host_accepts_port_100000` [400], `host_routing_accepts_port_65536` [404], and `host_routing_accepts_port_100000` [404]).
2. Because the frozen `deepseek/deepseek-v4.1-flash` control came from the Baseline arm (no Invaris coverage or mutation loop during generation), `--all-gates` was required to continue past Gate 1 (`88.2% < 90%` diff branch coverage on `starlette/routing.py`) and Gate 2 (`19/25`) into Gate 3, where it passed `11/11` with `3` base-discriminating cases and `0` false positives.

---

## 3. Track B Evaluation (Claude Code Advisor Benchmark)

Milestone 6 Track B (a 4-arm 2x2 paired benchmark evaluating `claude-haiku-5-5` with and without Invaris and the `claude-opus-5-5` advisor across the same 11-task corpus, 44 runs at `v1.5.0` / `5d34810`) is complete. See [`docs/v1/m6-track-b-results.md`](m6-track-b-results.md) for the full scorecard, paired win/loss matrix, `m5_starlette_03` `f_01` and `m5_attrs_03` forensics, and Pareto frontier analysis.
