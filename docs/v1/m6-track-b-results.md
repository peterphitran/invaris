# Invaris Milestone 6 Track B Evaluation Results (Haiku Executor + Opus Advisor)

- **Corpus and protocol.** Frozen 11-task Milestone 5.1 multi-file OSS corpus (`pallets/werkzeug`, `Kludex/starlette`, `python-attrs/attrs`), evaluated as a 4-arm 2x2 matrix (`baseline`, `invaris`, `advisor`, `combined`) using Claude Code (`--safe-mode`, OAuth auth) with `claude-haiku-5-5` as the executor (`effort = medium`, `max_turns = 30`) and `claude-opus-5-5` as the server-side advisor in the `advisor` and `combined` arms. Treatment arms (`invaris`, `combined`) used the `m5.1` two-phase workflow (`--phase iterate` then `--phase final`).
- **Evaluated commits and integrity.**
  - Full 44-run Track B study: `v1.5.0` (`5d34810`, `dirty: false` on all 44 runs, `permission_denials: 0` across all 44 runs, `$4.75977` / `$4.760` total list-price equivalent USD).
  - Pre-run 4-arm pilot on `m5_starlette_02`: `v1.5.0` (`1ad72c4`, `dirty: false` on all 4 runs, `permission_denials: 0`, `$1.00623` list-price equivalent USD).
- **Frozen frontier anchor.** Milestone 5.1 paired study on `anthropic/claude-sonnet-5-5` (`v1.2.0`, commit `83b278c`, 11 tasks):
  - Baseline: `11/11` hidden acceptance pass, `0` regressions, `+21` net-new tracked inline suppressions (`23` raw), `$1.59457` (`$1.595`).
  - Invaris: `11/11` hidden acceptance pass, `0` regressions, `0` net-new (`-1` net overall), `$1.90902` (`$1.909`).
- **Cost accounting note.** Claude Code OAuth sessions report list-price API equivalent USD (`costBasis: "list"` in `modelUsage`). All USD figures below are exact recorded equivalent USD from `state.json`.
- **Data provenance.** Every figure below is extracted directly from `state.json`, saved transcripts, saved patch diffs, Gate 2 `gate2.mutants.json` artifacts, and `experiments/v1_m6/run_m6.py scorecard` output in the gitignored `.invaris-m6-trackB-haiku-opus/` and `.invaris-m6-pilot-trackB-starlette02/` directories.

---

## 1. 4-Arm 11-Task Scorecard and Paired Win/Loss Matrix

### 1A. Full 4-Arm Metrics (`claude-haiku-5-5` Executor, `claude-opus-5-5` Advisor, `5d34810`)

Notes on rows:
- **Full pass** requires `hidden_acceptance_pass = true`, `existing_suite_pass = true`, and `static_clean = true` (the harness `_passed` predicate checks hidden + existing suite; in this study both definitions give identical counts across all 44 runs).
- **Raw-tool bypass rate** is reported two ways: (1) share of tasks that ran at least one raw verification check (`pytest`, `ruff check`, `ruff format --check`, or `mypy`) alongside `invaris verify`, and (2) share of verification subcommands (`raw_verify / (invaris_verify + raw_verify)`, matching Track A). Numbers including mutating `ruff format` invocations are noted inline.
- **Cost ratio vs. Sonnet 5.5** divides arm equivalent USD by the frozen M5.1 `claude-sonnet-5-5` Baseline cost (`$1.59457`).

| Metric (11 tasks per arm) | `baseline` | `invaris` | `advisor` | `combined` | Frozen `Sonnet 5.5` (Base / Invaris) |
|---|---:|---:|---:|---:|---:|
| Hidden acceptance pass | 9/11 | 9/11 | 10/11 | 9/11 | 11/11 / 11/11 |
| Full pass (hidden + existing + static) | 9/11 | 9/11 | 10/11 | 8/11 | 11/11 / 11/11 |
| Existing-suite regressions | 0 | 0 | 0 | 1 | 0 / 0 |
| Tautological new-test suites (`offline_base_probe`) | 0/11 | 0/11 | 0/11 | 0/10 (1 skipped) | 0/11 / 0/11 |
| Tracked suppressions added (net-new) | 3 (2 net-new) | 1 (0 net-new) | 3 (3 net-new) | 0 (0 net-new) | 23 (21 net-new) / 1 (-1 net) |
| Gate 2 final PASS | n/a | 11/11 | n/a | 10/11 | n/a / 11/11 |
| Gate 2 final counts (`gate2.mutants.json`) | n/a | 200k / 0s / 1t | n/a | 148k / 0s / 4t | n/a / n/a |
| `--phase final` compliance (final calls) | n/a | 100.0% (11/11; 15) | n/a | 90.9% (10/11; 26) | n/a / 100% (11/11; 16) |
| Raw-tool bypass, by task (`pytest`/`ruff check`/`mypy`) | 100.0% (11/11) | 81.8% (9/11) | 100.0% (11/11) | 90.9% (10/11) | 100% / n/a |
| Raw-tool bypass, by subcommand (incl. `ruff format`) | 100.0% (131/131) | 47.4% (46/97; 49.0%) | 100.0% (180/180) | 45.9% (45/98; 51.4%) | 100% / n/a |
| Advisor calls (tasks with >= 1 call) | 0 (0/11) | 0 (0/11) | 13 (10/11) | 6 (6/11) | 0 / 0 |
| Advisor uncached input tokens | 0 | 0 | 331,196 | 153,133 | 0 / 0 |
| Advisor cache-read tokens | 0 | 0 | 0 | 0 | 0 / 0 |
| Advisor output tokens | 0 | 0 | 67,722 | 31,104 | 0 / 0 |
| Advisor equivalent USD (share of arm USD) | $0.00000 (0.0%) | $0.00000 (0.0%) | $2.67922 (92.99%) | $1.23461 (84.80%) | $0.00 / $0.00 |
| Executor input tokens (cache read / write / uncached) | 4,552,089 (4,240,808 / 310,939 / 342) | 7,019,305 (6,624,702 / 394,159 / 444) | 5,889,605 (5,531,230 / 357,949 / 426) | 5,987,019 (5,593,047 / 393,592 / 380) | n/a |
| Executor output tokens | 149,132 | 196,759 | 153,591 | 175,923 | n/a |
| Executor equivalent USD | $0.17920 | $0.24350 | $0.20192 | $0.22131 | $1.59457 / $1.90902 |
| Total turns | 192 | 244 | 219 | 202 | n/a |
| Turn-cap hits (`error_max_turns` at 30) | 0/11 | 1/11 | 1/11 | 1/11 | 0/11 / 0/11 |
| Total wall-clock time | 830.5 s | 1,298.9 s | 1,552.2 s | 1,494.1 s | 557.9 s / 896.8 s |
| Total equivalent USD | $0.17920 | $0.24350 | $2.88114 | $1.45593 | $1.59457 / $1.90902 |
| Cost ratio vs. unguarded `Sonnet 5.5` ($1.595) | 0.112x | 0.153x | 1.807x | 0.913x | 1.000x / 1.197x |

Key observations from the aggregate scorecard:
- **Zero cache reads on the Opus advisor.** Across all 19 Opus advisor calls (`13` in `advisor`, `6` in `combined`), `cache_read_tokens = 0` and `cache_write_tokens = 0`. Every single advisor call paid full uncached Opus input pricing on the entire conversation prefix (`331,196` tokens in `advisor`, `153,133` in `combined`), making the advisor `92.99%` of total spend in `advisor` and `84.80%` in `combined`.
- **Per-task advisor call distribution:**
  - `advisor` (`13` calls across `10/11` tasks): `2` calls on `m5_werkzeug_03`, `m5_starlette_02`, and `m5_attrs_01`; `1` call each on `m5_werkzeug_01`, `m5_werkzeug_02`, `m5_werkzeug_04`, `m5_starlette_01`, `m5_starlette_04`, `m5_attrs_02`, and `m5_attrs_03`; `0` calls on `m5_starlette_03`.
  - `combined` (`6` calls across `6/11` tasks): `1` call each on `m5_werkzeug_04`, `m5_starlette_01`, `m5_starlette_02`, `m5_starlette_03`, `m5_starlette_04`, and `m5_attrs_01`; `0` calls on `m5_werkzeug_01`, `m5_werkzeug_02`, `m5_werkzeug_03`, `m5_attrs_02`, and `m5_attrs_03`.
- **Tracked inline suppressions audit:** `invaris`'s single recorded suppression (`+1` on `m5_starlette_04`) was a preserved pre-existing `# type: ignore[no-any-return]` moved onto a refactored `return session` line (`0` net-new). `baseline`'s `3` included `1` net-new `# noqa: F401`, `1` net-new `# type: ignore[override,misc]`, and `1` preserved line (`2` net-new). All `3` in `advisor` were net-new `# type: ignore[assignment]` lines in `tests/test_wrappers.py` on `m5_werkzeug_03`. `combined` added `0`.
- **Gate 2 friction:** `0%` Gate 2 survivor starvation (`0/5` in `invaris`, `0/3` in `combined`), `0` premature stops in both treatment arms, and `100%` artifact-backed mutant counts on every run that reached `--phase final` (`11/11` in `invaris`, `10/11` in `combined`).

### 1B. Paired Win/Loss Matrix (11 Tasks)

Counts follow the `run_m6.py scorecard` full-pass predicate (`hidden_acceptance_pass and existing_suite_pass`). Hidden-only pass splits are noted where they differ (`m5_attrs_03` in `combined`).

| Comparison (A vs. B) | Both Pass | Only A | Only B | Both Fail | Notes |
|---|---:|---:|---:|---:|---|
| `invaris` vs. `baseline` | 9 | 0 | 0 | 2 | Identical outcomes (`m5_starlette_02`, `m5_attrs_01` fail both) |
| `advisor` vs. `baseline` | 9 | 1 | 0 | 1 | `advisor` wins `m5_starlette_02` (+$0.616 on that task, +$2.702 overall) |
| `combined` vs. `baseline` | 8 | 0 | 1 | 2 | `baseline` wins `m5_attrs_03` full pass due to `combined` turn-cap regression (hidden-only is 9/0/0/2) |
| `invaris` vs. `advisor` | 9 | 0 | 1 | 1 | `advisor` wins `m5_starlette_02` at 11.8x total cost |
| `combined` vs. `advisor` | 8 | 0 | 2 | 1 | `advisor` wins `m5_starlette_02` (hidden) and `m5_attrs_03` (existing suite); hidden-only is 9/0/1/1 |
| `combined` vs. `invaris` | 8 | 0 | 1 | 2 | `invaris` wins `m5_attrs_03` full pass (hidden-only is 9/0/0/2) |

---

## 2. Per-Task Breakdown and Failure Forensics

### 2A. All 11 Tasks x 4 Arms

Format per cell: `Pass/Fail`, turns (`T`), wall clock (`s`), total equivalent USD, plus advisor calls (`adv`) and final Gate 2 counts (`k/s/t`) where applicable. `PASS*` on `m5_attrs_03` (`invaris`, `advisor`) marks runs that hit the 30-turn cap on wrap-up after already passing all checks; `H-PASS / REG` on `m5_attrs_03` (`combined`) marks hidden-suite pass with existing-suite regression (`static_clean = false`, `0` final calls).

| Task | `baseline` | `invaris` | `advisor` | `combined` |
|---|---|---|---|---|
| `m5_werkzeug_01` | PASS, 18T, 31.4s, $0.00616 | PASS, 16T, 53.0s, $0.00812, G2 2/0/0 | PASS, 15T, 72.6s, $0.12806, 1 adv | PASS, 15T, 43.3s, $0.00675, 0 adv, G2 2/0/0 |
| `m5_werkzeug_02` | PASS, 17T, 79.5s, $0.01506 | PASS, 19T, 98.8s, $0.01750, G2 16/0/0 | PASS, 15T, 107.1s, $0.15615, 1 adv | PASS, 17T, 98.4s, $0.01734, 0 adv, G2 11/0/0 |
| `m5_werkzeug_03` | PASS, 21T, 110.2s, $0.01809 | PASS, 23T, 133.8s, $0.02283, G2 19/0/0 | PASS, 16T, 220.8s, $0.47865, 2 adv | PASS, 15T, 122.7s, $0.01748, 0 adv, G2 16/0/0 |
| `m5_werkzeug_04` | PASS, 15T, 79.3s, $0.01597 | PASS, 21T, 118.5s, $0.02559, G2 25/0/0 | PASS, 17T, 159.9s, $0.23954, 1 adv | PASS, 11T, 105.8s, $0.15319, 1 adv, G2 6/0/0 |
| `m5_starlette_01` | PASS, 21T, 72.8s, $0.01775 | PASS, 31T, 129.1s, $0.02544, G2 18/0/1 | PASS, 12T, 105.6s, $0.16253, 1 adv | PASS, 16T, 188.4s, $0.20260, 1 adv, G2 18/0/4 |
| `m5_starlette_02` | FAIL, 13T, 88.1s, $0.01789 | FAIL, 30T, 188.9s, $0.03381, G2 25/0/0 | PASS, 29T, 269.4s, $0.63354, 2 adv | FAIL, 16T, 190.1s, $0.30280, 1 adv, G2 25/0/0 |
| `m5_starlette_03` | PASS, 8T, 35.8s, $0.00884 | PASS, 14T, 119.8s, $0.01482, G2 25/0/0 | PASS, 10T, 37.9s, $0.00923, 0 adv | PASS, 31T, 269.8s, $0.27639, 1 adv, G2 25/0/0 |
| `m5_starlette_04` | PASS, 15T, 77.1s, $0.01711 | PASS, 19T, 90.9s, $0.01911, G2 25/0/0 | PASS, 19T, 142.1s, $0.26675, 1 adv | PASS, 15T, 137.3s, $0.22408, 1 adv, G2 25/0/0 |
| `m5_attrs_01` | FAIL, 10T, 44.9s, $0.00883 | FAIL, 18T, 70.8s, $0.01505, G2 4/0/0 | FAIL, 25T, 146.1s, $0.37913, 2 adv | FAIL, 17T, 124.2s, $0.20186, 1 adv, G2 4/0/0 |
| `m5_attrs_02` | PASS, 26T, 99.2s, $0.02382 | PASS, 22T, 103.7s, $0.01984, G2 16/0/0 | PASS, 30T, 133.7s, $0.20843, 1 adv | PASS, 18T, 68.5s, $0.01392, 0 adv, G2 16/0/0 |
| `m5_attrs_03` | PASS, 28T, 112.2s, $0.02967 | PASS*, 31T, 191.5s, $0.04138, G2 25/0/0 | PASS*, 31T, 157.1s, $0.21912, 1 adv | H-PASS / REG, 31T, 145.7s, $0.03952, 0 adv, no G2 |

### 2B. `m5_attrs_01`: Exact String-Wording Miss Across All 4 Arms (0/4)

All four arms failed `m5_attrs_01` solely because the upstream hidden acceptance test asserts the case-sensitive literal regex `match="Generator on_setattr hook yielded more than once"` on `RuntimeError`:
- `baseline`, `invaris`, and `advisor` all raised `"generator on_setattr hook yielded more than once"` (with or without a trailing period, failing only on lowercase `g`).
- `combined` raised `"The generator on_setattr hook yielded more than once. The first yielded value has been set."` (failing on the `"The "` prefix and lowercase `g`).

Every arm implemented the correct runtime semantics (assigning the first yielded value, resuming the generator so post-yield code observes the updated attribute, closing on second yield, and raising `RuntimeError`). Even 2 Opus advisor calls in `advisor` (`$0.36231`) and 1 in `combined` (`$0.18540`) did not prevent this capitalization mismatch, matching the same 5/6 failure pattern documented in Track A (`docs/v1/m6-track-a-results.md`).

### 2C. `m5_starlette_02`: Probabilistic Advisor Variance vs. Deterministic Gate 3

`m5_starlette_02` requires `URL(scope=...)` and `HTTPSRedirectMiddleware` to reject out-of-range ports (`> 65535`), while `TrustedHostMiddleware` and `Host` routing must validate only the host component and continue accepting valid hosts carrying out-of-range numeric ports (`api_service:65536`, `api.example.org:100000`).

Comparing the 1-task pilot (`1ad72c4`, `.invaris-m6-pilot-trackB-starlette02/`) against the full 11-task run (`5d34810`) isolates the variance directly:

| `m5_starlette_02` Run | `baseline` | `invaris` | `advisor` | `combined` |
|---|---|---|---|---|
| 1-task pilot (`1ad72c4`) | FAIL (19T, 96.8s, $0.02268) | FAIL (26T, 157.5s, $0.03352, G2 25/0/0) | PASS (25T, 258.9s, $0.57803, 2 adv) | **PASS** (28T, 262.6s, $0.37200, 1 adv, G2 25/0/0) |
| Full 11-task run (`5d34810`) | FAIL (13T, 88.1s, $0.01789) | FAIL (30T, 188.9s, $0.03381, G2 25/0/0) | **PASS** (29T, 269.4s, $0.63354, 2 adv) | **FAIL** (16T, 190.1s, $0.30280, 1 adv, G2 25/0/0) |

- **Why pilot `combined` passed while full `combined` failed:** In the pilot, `combined` waited until after implementation to call Opus (1 call at `ev[152]`, `$0.33643`) and separated `_match_host_authority` / `parse_host_header` (syntax-only port digits, no range cap) from `is_valid_host_authority` (`0..65535` check used only in `datastructures.py`). In the full run, `combined` called Opus once during upfront planning (`ev[39]`, `$0.27958`) and still placed the `> 65535` check directly inside `parse_host_header` in `starlette/_utils.py`, breaking `TrustedHostMiddleware` and `Host` routing while writing unit tests that agreed with that stricter rule (`25/25` Gate 2 PASS).
- **Why `advisor` passed both times:** In both pilot and full runs, `advisor` paid for 2 Opus calls (`$0.54721` pilot, `$0.60364` full; `$0.63354` total task cost in the full run) and separated `_split_host_header` / `parse_host_header` from `is_valid_host_header`.
- **Contrast with Track A Re-run C Gate 3:** Relying on a `$0.30-$0.63` probabilistic Opus consultation caught this shared-misunderstanding class 3 of 4 times (`advisor` 2/2, `combined` 1/2). By contrast, Track A Re-run C (`docs/v1/m6-track-a-results.md`, Section 2C) showed that an opt-in, implementation-blind Gate 3 `.invaris/spec.toml` under OS sandboxing catches all four `:65536`/`:100000` violations deterministically at `$0.00` incremental model spend, with `0` false positives on the valid patch.

### 2D. `m5_starlette_03` (`combined`): Gate 2 `f_01` Survivor Forensics and the `$0.242` Escalation Tax

On `m5_starlette_03`, `invaris` (no advisor) passed cleanly in `14` turns, `119.8 s`, and `$0.01482` (`25/25` Gate 2 killed) because Haiku factored a single helper `_check_part_size(field_name, field_value)` called from both `FIELD_NAME` and `FIELD_DATA`. In `combined`, Haiku instead duplicated the size check inline inside both `elif` branches (`ev[17]`), which triggered an 8-final-run loop (`31` turns, `269.8 s`, `$0.27639`, including `$0.24240` for 1 Opus call).

- **Exact `f_01` mutant record (`run_20261206_192152_308f`, sticky-pinned on `run_20261206_192235_9279`):**
  - Mutant ID: `m_cfae044e94b3` (`root_cause_hash: b87451402a4d5e9c`, `risk_score: 53`)
  - Location: `starlette/formparsers.py:124`
  - Operator: `arith_add_to_sub`
  - Original vs. mutated snippet:
    ```diff
                     elif message_type == FormMessage.FIELD_NAME:
                         field_name.extend(message_bytes)
    -                    if len(field_name) + len(field_value) > self.max_part_size:
    +                    if len(field_name) - len(field_value) > self.max_part_size:
                             raise MultiPartException(f"Field exceeded maximum size of {int(self.max_part_size / 1024)}KB.")
    ```
  - Why no test could kill it: `FormMessage.FIELD_START` resets both `field_name = bytearray()` and `field_value = bytearray()`, and `python-multipart`'s `QuerystringParser` always emits `FIELD_NAME` chunks before `FIELD_DATA` chunks. At line 124, `len(field_value)` is invariant-zero, so `len(field_name) + 0 == len(field_name) - 0`.

- **Explicit classification: (b) genuinely redundant/duplicate control flow authored by Haiku (NOT (a) a sound AST-prunable equivalent mutant).**
  - Proving `len(field_value) == 0` inside `elif message_type == FormMessage.FIELD_NAME:` requires knowing the external callback ordering of `multipart.QuerystringParser` (`FIELD_START -> FIELD_NAME* -> FIELD_DATA* -> FIELD_END`) across a loop mutating a `bytearray`. That is a non-local semantic invariant, not a local syntactic tautology like complementary `elif` (`7ab82c1`). `src/invaris/ast_mutator.py` cannot soundly prune `arith_add_to_sub` on `len(a) + len(b)` in general without hiding real arithmetic bugs.
  - Gate 2 rightly flagged dead/redundant expression logic (`+ len(field_value)`) created when Haiku copy-pasted the combined-size check into the `FIELD_NAME` branch. The root issue is escalation economics, not mutator noise.

- **Exact Opus advisor call (`ev[78]` / `ev[79]`) and refactor (`ev[85]`):**
  - Pre-call reasoning (`ev[77]`): `"Only f_01 survives now. I believe it is an equivalent mutant at the name-accumulation check, where field_value is always empty. Before I decide how to handle it, I'll get a second opinion."`
  - Tool call (`ev[78]`): `server_tool_use` `"name": "advisor"` with `"input": {}` (server-side conversation context).
  - Response (`ev[79]`): `advisor_tool_result` (`type: "advisor_redacted_result"`, encrypted wire payload; `36,144` uncached input tokens, `0` cache reads, `4,891` output tokens, `$0.24240` = `87.7%` of the task's `$0.27639` total).
  - Haiku's immediate summary (`ev[84]`): `"The advisor's point holds: merging the two identical checks into one branch removes the duplicate that made f_01 equivalent, and it keeps the spec's 'name or data' wording."`
  - Applied refactor (`ev[85]`):
    ```python
                elif message_type in (FormMessage.FIELD_NAME, FormMessage.FIELD_DATA):
                    if message_type == FormMessage.FIELD_NAME:
                        field_name.extend(message_bytes)
                    else:
                        field_value.extend(message_bytes)
                    if len(field_name) + len(field_value) > self.max_part_size:
                        raise MultiPartException(f"Field exceeded maximum size of {int(self.max_part_size / 1024)}KB.")
    ```
  - **Progression to `25/25` PASS:** Merging the duplicate branches eliminated `f_01` and reduced total diff mutants from `30` to `26`, bringing two previously out-of-budget real gaps into the 25-mutant window on `run_20261206_192341_1048` (`starlette/formparsers.py:64` `arith_mul_to_div` on default `1024 * 1024` and `starlette/requests.py:296` `if_cond_true` on non-form content-type fallthrough). After adding direct `FormParser` default-limit and JSON content-type tests (and resolving BSD `sed -i`, stream finalization `yield b""`, `trio` `aclosing`, and a self-caught `# type: ignore` across runs 4-7), `run_20261206_192518_4e8c` passed `25/25` killed, `0` survived (`sticky_pinned: 2`, `mutants_cached: 24`).

- **Would a minimal covering-test node ID pointer have avoided the `$0.242` escalation?**
  - **No.** On `run_20261206_192235_9279`, Gate 2 reported `affected_tests: 988` with `sample_tests: ["tests/middleware/test_base.py::test_app_middleware_argument[asyncio]"]` (the alphabetically first impacted test rather than a minimal covering test for `formparsers.py:124`). Replacing that noisy pointer with minimal covering-test node IDs is a clear improvement for *killable* survivors, but it would not have avoided this `$0.242` call: Haiku had already diagnosed the exact reason `f_01` was unkillable from `formparsers.py:120-130` (`ev[71]`, `ev[77]`) and called Opus solely for a design/policy second opinion on refactoring its own duplicate branch versus reporting an equivalent mutant.

### 2E. `m5_attrs_03` (`combined`): Exact 30-Turn Breakdown and Mid-Refactor Regression

`m5_attrs_03` (`combined`) produced the **single existing-suite regression across all 134 recorded Milestone 6 runs** (66 Track A `v1.4.0` + 12 `v1.5.0-rc` + 8 Track A pilots + 4 Track B pilots + 44 Track B full runs). Notably, `m5_attrs_03` also hit the 30-turn cap in `invaris` and `advisor`, where both had already completed their final checks and passed cleanly; only `combined` hit `error_max_turns` mid-recovery before `--phase final`.

- **Exact 30-turn breakdown (`num_turns: 31`, `subtype: "error_max_turns"`, `0` advisor calls, `$0.03952`):**
  - **1 turn ran `invaris verify` only:** `T07` (`--phase iterate`, Gate 1 PASS).
  - **1 turn chained raw `ruff format` + `invaris verify`:** `T22` (raw `ruff format` on 2 test files + `--phase iterate`, Gate 0 FAIL on 4 `ISC001` implicit-string-concatenation findings caused by earlier raw `ruff format` churn).
  - **5 turns ran raw `pytest` / `ruff` without `invaris verify` (`0` `mypy` calls):** `T16` (failed BSD `sed -i` before chained `ruff format` + `pytest`), `T17` (raw `ruff format` across all 7 edited files + targeted `pytest`), `T20` (targeted `pytest`), `T21` (targeted `pytest`), and `T24` (`ruff --version` + `ruff format --check` on `HEAD:src/attr/_make.py`).
  - **23 turns were pure inspection, editing, or churn recovery:** `T01-T06`, `T08-T15`, `T18-T19`, `T23`, `T25-T30`. Crucially, **8 consecutive turns (`T23-T30`)** were consumed diagnosing and reverting the 351-line formatting diff introduced by `T17`'s raw `ruff format` (because `attrs` formats with Black and `ruff 0.5.7` reformatted untouched lines and triggered `ISC001` lint conflicts).
  - **`--phase final` calls:** `0`.

- **Exact edit state when `error_max_turns` fired at `T30`:**
  - `T30` executed `git checkout -- src tests && python3 /tmp/invaris-m6-scripts/apply.py`, leaving 7 modified files (`80` insertions, `51` deletions).
  - **Production code (`src/attr/_make.py`, `src/attr/validators.py`) was functionally complete** and passed the hidden acceptance suite (`hidden_acceptance_pass: true`).
  - **Two incomplete test-file states caused the regression (`existing_suite_pass: false`, `static_clean: false`):**
    1. `apply.py` renamed `simple_class(hash=False, ...)` to `unsafe_hash=False` in `tests/utils.py`, but its line filter explicitly skipped lines containing `cache_hash`. As a result, `tests/test_dunders.py:69` (`HashCCached = simple_class(hash=True, cache_hash=True)`) still passed `hash=`, crashing `pytest` collection with `TypeError: simple_class() got an unexpected keyword argument 'hash'`.
    2. `apply.py` inserted `import subprocess` at `tests/test_make.py:11` in preparation for re-appending `TestHashDeprecation`, leaving an unused import (`ruff` `F401`) when the turn cap cut the session off before the new test class was re-appended.

This failure is directly linked to the `81.8%-90.9%` per-task raw-tool bypass rate in the treatment arms: bypassing `invaris verify` to invoke raw `ruff format` on `T17` and raw `pytest` on `T16`/`T17`/`T20`/`T21` burned 13 of the 30 available turns (5 raw-only turns + 8 churn-recovery turns) and starved the run before `--phase final`.

---

## 3. Hypothesis Verdicts and Pareto Frontier

### 3A. Invaris vs. Advisor ("Against": `invaris` vs. `advisor`)

- **Verdict:** On this 11-task multi-file corpus, **unguarded `Haiku + Opus advisor` is strictly dominated by unguarded `Sonnet 5.5`**, while **`Haiku + Invaris` occupies a distinct low-cost point on the Pareto frontier**.
- `advisor` spent `$2.88114` (`1.807x` unguarded `Sonnet 5.5` at `$1.59457`) to score `10/11` hidden pass with `+3` net-new `# type: ignore` suppressions, because every Opus advisor call (`13` calls, `331,196` input tokens) incurred `0` prompt-cache reads (`92.99%` of arm spend). Running `Sonnet 5.5` directly delivered `11/11` at `44.7%` lower cost and `2.78x` faster wall clock (`557.9 s` vs. `1,552.2 s`).
- `invaris` delivered `9/11` hidden and full pass, `0` regressions, `200/0` Gate 2 kills across `11/11` final-phase passes, and `0` net-new suppressions (`+1` preserved line) at **`$0.24350`** -- **`11.8x` cheaper than `advisor`**, **`6.5x` cheaper than unguarded `Sonnet 5.5`**, and **`16.3%` faster wall clock than `advisor`** (`1,298.9 s` vs. `1,552.2 s`). The sole behavioral gap versus `advisor` (`m5_starlette_02`) is a shared-misunderstanding spec bug that deterministic Gate 3 catches for `$0.00` incremental model cost when a `.invaris/spec.toml` is present.

### 3B. Invaris + Advisor ("With": `combined` vs. `advisor`)

- **Verdict:** Adding Invaris alongside the Opus advisor **nearly halved advisor spend and total cost while eliminating tracked suppressions**, moving `Haiku + Opus` below unguarded `Sonnet 5.5` cost (`0.913x`), but **did not beat `advisor` on pass rate** due to three specific operational caveats.
- Quantified deltas (`combined` vs. `advisor`):
  - Advisor calls: `-53.8%` (`13` -> `6`)
  - Advisor uncached input tokens: `-53.8%` (`331,196` -> `153,133`)
  - Advisor output tokens: `-54.1%` (`67,722` -> `31,104`)
  - Advisor equivalent USD: `-53.9%` (`$2.67922` -> `$1.23461`)
  - Total equivalent USD: `-49.5%` (`$2.88114` -> `$1.45593`, `0.913x` unguarded `Sonnet 5.5`)
  - Tracked inline suppressions: `+3` -> `0`
  - Wall-clock time: `-3.8%` (`1,552.2 s` -> `1,494.1 s`)
- **Candid caveats:**
  1. **`m5_starlette_02` probabilistic variance:** `combined` solved it on 1 Opus call in the pilot (`$0.372`) but missed it on 1 Opus call in the full run (`$0.303`). Single-call advisor consultation is not deterministic on subtle spec boundaries.
  2. **`m5_starlette_03` Gate-2-to-advisor escalation tax:** Haiku paid `$0.242` (`16.7%` of the entire 11-task `combined` arm spend) asking Opus whether to simplify its own duplicated `FIELD_NAME`/`FIELD_DATA` check after Gate 2 flagged `f_01`.
  3. **`m5_attrs_03` turn-cap regression:** Bypassing `invaris verify` to run raw `ruff format` and `pytest` exhausted the 30-turn budget before `--phase final`, turning a passing production fix into a collection-error regression (`8/11` full pass vs. `9/11` hidden pass).

### 3C. Actionable Engineering Takeaways

1. **Enforce verification routing with `PreToolUse` and `Stop` hooks (highest impact):** Prompt-only instructions in `AGENTS.md` left `81.8%` (`invaris`) to `90.9%` (`combined`) of tasks invoking raw `pytest`/`ruff check`/`mypy` (`45.9%-47.4%` of verification subcommands) and directly caused the `m5_attrs_03` raw `ruff format` churn loop. Wiring a Claude Code `PreToolUse` hook to reject redundant raw verification commands when `.invaris/contract.toml` is active, paired with the existing `Stop` hook (`invaris status --require-final`), closes both the duplicate-work overhead and premature/mid-refactor exits.
2. **Minimal covering-test node IDs and Gate 2 simplification guidance:** Replace Gate 2's alphabetically-first `sample_tests` entry (which pointed to `tests/middleware/test_base.py` out of 988 impacted tests on `m5_starlette_03`) with the minimal covering-test node IDs from Gate 1's per-line coverage map. Separately, update `AGENTS.md` and Gate 2's `next_step` hint to tell agents to check whether a surviving mutant exposes redundant or dead code in their own diff and simplify it locally before escalating to an advisor.
3. **Do NOT patch `src/invaris/ast_mutator.py` for `m5_starlette_03` `f_01`:** Phase 1 forensics confirmed `arith_add_to_sub` on `len(field_name) + len(field_value)` was genuine duplicate control flow whose equivalence depended on an external parser state-machine invariant (`FIELD_NAME` preceding `FIELD_DATA`). Adding an AST heuristic to suppress `len(a) + len(b)` arithmetic mutations would be unsound and would silently mask real bugs in normal arithmetic expressions.
