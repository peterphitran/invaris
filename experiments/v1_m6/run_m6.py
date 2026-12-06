#!/usr/bin/env python3
"""Local driver for the Invaris Milestone 6 executor, advisor, and budget-ladder evaluation.

Reuses the frozen 11-task corpus, isolated workspace builder, hidden-test oracle, and
suppression audit from `experiments/v1_m5/run_m5.py` without modifying it or its state.
Persists per-arm state under `<repo>/.invaris-m6-<arm>/` (gitignored) and prints JSON.

Track A runs the budget model ladder with the `baseline` and `invaris` arms. Track B runs the
2x2 matrix `baseline`, `invaris`, `advisor`, `combined` on one executor model.

Backends: `lor` calls the `lor` CLI (`session start`, `watch`, `inspect`) and cannot run advisor
arms. `claude-code` runs `claude -p` headless and reads its structured JSON result.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import re
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _load_m5() -> Any:
    path = Path(__file__).resolve().parents[1] / "v1_m5" / "run_m5.py"
    spec = importlib.util.spec_from_file_location("invaris_run_m5", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


m5 = _load_m5()

REPO_ROOT: Path = m5.REPO_ROOT
WORK_BASE = Path("/tmp/invaris-m6-work")

TRACKS = ("A", "B")
BACKENDS = ("lor", "claude-code")
ARMS = ("baseline", "invaris", "advisor", "combined")
TRACK_ARMS = {
    "A": ("baseline", "invaris"),
    "B": ARMS,
}
ARM_FLAGS = {
    "baseline": {"invaris": False, "advisor": False},
    "invaris": {"invaris": True, "advisor": False},
    "advisor": {"invaris": False, "advisor": True},
    "combined": {"invaris": True, "advisor": True},
}

DEFAULT_MODELS = {"lor": m5.PINNED_MODEL, "claude-code": "claude-sonnet-5-5"}
DEFAULT_EFFORT = m5.PINNED_EFFORT
DEFAULT_PROMPT_VERSION = "m5.1"
DEFAULT_LADDER = ("haiku", "sonnet")
CLAUDE_CODE_TOOLS = ("Read", "Edit", "Write", "Grep", "Glob", "Bash")

FROZEN_M51 = {
    "model": m5.PINNED_MODEL,
    "tasks": 11,
    "hidden_pass": 11,
    "regressions": 0,
    "tracked_suppressions_net_new": 21,
    "tracked_suppressions_raw": 23,
    "billed_usd": 1.59457,
    "invaris_tag": "v1.2.0",
    "invaris_commit": "83b278c",
    "invaris_arm_billed_usd": 1.90902,
}


def model_slug(model: str) -> str:
    return re.sub(r"[^A-Za-z0-9.]+", "-", model).strip("-").lower()


def default_state_dir(arm: str, track: str, model: str) -> Path:
    suffix = f"-{model_slug(model)}" if track == "A" else ""
    return REPO_ROOT / f".invaris-m6-{arm}{suffix}"


def resolve_state_dir(raw: str | None, arm: str, track: str, model: str, arm_count: int) -> Path:
    if not raw:
        return default_state_dir(arm, track, model)
    base = Path(raw).resolve()
    return base if arm_count == 1 else base / arm


def m5_arm_for(arm: str) -> str:
    return "treatment" if ARM_FLAGS[arm]["invaris"] else "baseline"


def build_claude_code_command(
    prompt: str,
    *,
    executor_model: str,
    advisor_model: str | None,
    max_turns: int,
) -> list[str]:
    tools = ",".join(CLAUDE_CODE_TOOLS)
    cmd = ["claude", "-p", prompt, "--model", executor_model]
    if advisor_model:
        cmd.extend(["--advisor", advisor_model])
    cmd.extend(
        [
            "--output-format",
            "json",
            "--no-session-persistence",
            "--max-turns",
            str(max_turns),
            "--tools",
            tools,
            "--allowedTools",
            tools,
        ]
    )
    return cmd


def build_lor_command(
    *,
    model: str,
    effort: str,
    workspace: str,
    title: str,
    prompt_file: str,
) -> list[str]:
    cmd = [
        "lor",
        "session",
        "start",
        "--canonical-model-id",
        model,
        "--effort",
        effort,
        "--working-directory",
        workspace,
        "--title",
        title,
        "--task",
        f"@{prompt_file}",
    ]
    for tool in m5.SUBAGENT_TOOLS:
        cmd.extend(["--tools", tool])
    return cmd


def _num(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def _int(value: Any) -> int:
    return int(_num(value))


def _select_result_object(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, list):
        results = [x for x in payload if isinstance(x, dict) and x.get("type") == "result"]
        if results:
            return results[-1]
    raise ValueError("claude-code output has no result object")


def _advisor_iterations(usage: dict[str, Any]) -> list[dict[str, Any]]:
    iterations = usage.get("iterations")
    if not isinstance(iterations, list):
        return []
    return [it for it in iterations if isinstance(it, dict) and it.get("type") == "advisor_message"]


def _model_matches(key: str, models: set[str]) -> bool:
    return any(m == key or m in key for m in models)


def _advisor_usd(
    iterations: list[dict[str, Any]],
    model_usage: dict[str, Any],
    advisor_models: set[str],
    executor_model: str | None,
) -> tuple[float, str]:
    if iterations and all(isinstance(it.get("cost_usd"), (int, float)) for it in iterations):
        return round(sum(_num(it["cost_usd"]) for it in iterations), 6), "iterations"
    separable = bool(advisor_models) and (
        executor_model is None or not _model_matches(executor_model, advisor_models)
    )
    if separable and model_usage:
        hits = [
            _num(v.get("costUSD"))
            for k, v in model_usage.items()
            if _model_matches(k, advisor_models) and isinstance(v, dict)
        ]
        if hits:
            return round(sum(hits), 6), "model_usage"
    return 0.0, "none"


def parse_claude_code_result(
    raw: str | dict[str, Any] | list[Any],
    *,
    executor_model: str | None = None,
    advisor_model: str | None = None,
) -> dict[str, Any]:
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError as exc:
        raise ValueError(f"claude-code output is not JSON: {exc}") from exc
    obj = _select_result_object(payload)

    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
    model_usage = obj.get("modelUsage") if isinstance(obj.get("modelUsage"), dict) else {}
    iterations = _advisor_iterations(usage)

    advisor_models = {str(it["model"]) for it in iterations if it.get("model")}
    if advisor_model and (iterations or advisor_model in model_usage):
        advisor_models.add(advisor_model)
    advisor_usd, usd_source = _advisor_usd(iterations, model_usage, advisor_models, executor_model)

    uncached = _int(usage.get("input_tokens"))
    cache_read = _int(usage.get("cache_read_input_tokens"))
    cache_write = _int(usage.get("cache_creation_input_tokens"))
    output = _int(usage.get("output_tokens"))

    total_cost = obj.get("total_cost_usd")
    if isinstance(total_cost, (int, float)) and not isinstance(total_cost, bool):
        billed = round(float(total_cost), 6)
    else:
        billed = round(sum(_num(v.get("costUSD")) for v in model_usage.values()), 6)
    executor_usd = round(max(0.0, billed - advisor_usd), 6)

    subtype = str(obj.get("subtype") or "")
    hit_turn_cap = subtype == "error_max_turns"
    return {
        "backend": "claude-code",
        "session_id": str(obj.get("session_id") or ""),
        "is_error": bool(obj.get("is_error")),
        "subtype": subtype,
        "turns": _int(obj.get("num_turns")),
        "wall_clock_s": round(_num(obj.get("duration_ms")) / 1000.0, 2),
        "hit_turn_cap": hit_turn_cap,
        "budget_starved": hit_turn_cap,
        "input_tokens": uncached + cache_read + cache_write,
        "uncached_input_tokens": uncached,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "output_tokens": output,
        "executor_usd": executor_usd,
        "billed_usd": billed,
        "advisor": {
            "calls": len(iterations),
            "uncached_input_tokens": sum(_int(it.get("input_tokens")) for it in iterations),
            "output_tokens": sum(_int(it.get("output_tokens")) for it in iterations),
            "usd": advisor_usd,
            "usd_share": round(advisor_usd / billed, 4) if billed > 0 else 0.0,
            "usd_source": usd_source,
            "models": sorted(advisor_models),
        },
        "result_text": str(obj.get("result") or ""),
    }


def _is_final_verify(cmd: str) -> bool:
    if not re.search(r"\binvaris\s+verify\b", cmd):
        return False
    return not re.search(r"--phase[\s=]+iterate\b|--max-gate[\s=]+[01]\b", cmd)


def count_final_phase_calls(transcript_text: str) -> int:
    count = 0
    for line in transcript_text.splitlines():
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        call = (ev.get("event") or {}).get("tool_call")
        if not isinstance(call, dict) or call.get("name") != "shell":
            continue
        args = call.get("arguments_json") or call.get("arguments") or call.get("input") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {"command": args}
        cmd = str(args.get("command") or "") if isinstance(args, dict) else ""
        count += int(_is_final_verify(cmd))
    return count


def collect_version_metadata(
    tag: str = "",
    repo_root: Path | None = None,
) -> dict[str, Any]:
    root = repo_root or REPO_ROOT

    def git(*args: str) -> str:
        res = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
        return res.stdout.strip() if res.returncode == 0 else ""

    commit = git("rev-parse", "HEAD")
    resolved_tag = tag or git("describe", "--tags", "--exact-match") or "untagged"
    package_version = ""
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject.read_text(encoding="utf-8"))
        package_version = m.group(1) if m else ""
    return {
        "commit": commit,
        "commit_short": commit[:7],
        "tag": resolved_tag,
        "package_version": package_version,
        "dirty": bool(git("status", "--porcelain")),
        "frozen_m51_tag": FROZEN_M51["invaris_tag"],
        "frozen_m51_commit": FROZEN_M51["invaris_commit"],
        "differs_from_frozen_m51": (
            resolved_tag != FROZEN_M51["invaris_tag"]
            or not commit.startswith(str(FROZEN_M51["invaris_commit"]))
        ),
    }


def _group_key(rec: dict[str, Any]) -> str:
    return f"{rec.get('arm', '?')}@{rec.get('model') or 'unknown'}"


def _passed(rec: dict[str, Any]) -> bool:
    return bool(rec.get("hidden_acceptance_pass") and rec.get("existing_suite_pass"))


def _pct(num: int, den: int) -> float:
    return round(num / den * 100.0, 1) if den else 0.0


def _executor_totals(recs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    return {
        "input_tokens": sum(_int(r.get("input_tokens")) for r in recs),
        "uncached_input_tokens": sum(_int(r.get("uncached_input_tokens")) for r in recs),
        "cache_read_tokens": sum(_int(r.get("cache_read_tokens")) for r in recs),
        "cache_write_tokens": sum(_int(r.get("cache_write_tokens")) for r in recs),
        "output_tokens": sum(_int(r.get("output_tokens")) for r in recs),
        "usd": round(sum(_num(r.get("executor_usd", r.get("billed_usd"))) for r in recs), 5),
    }


def _advisor_totals(recs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    blocks = [r.get("advisor") or {} for r in recs]
    usd = round(sum(_num(b.get("usd")) for b in blocks), 5)
    billed = round(sum(_num(r.get("billed_usd")) for r in recs), 5)
    return {
        "calls": sum(_int(b.get("calls")) for b in blocks),
        "uncached_input_tokens": sum(_int(b.get("uncached_input_tokens")) for b in blocks),
        "output_tokens": sum(_int(b.get("output_tokens")) for b in blocks),
        "usd": usd,
        "usd_share_pct": round(usd / billed * 100.0, 2) if billed > 0 else 0.0,
    }


def _aggregate(recs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    probed = [
        r
        for r in recs
        if (r.get("offline_base_probe") or {}).get("status")
        in ("discriminating", "tautological_new_tests")
    ]
    tautological = [
        r for r in probed if r["offline_base_probe"]["status"] == "tautological_new_tests"
    ]
    kinds: dict[str, int] = {}
    for r in recs:
        for k, v in (r.get("suppressions_by_kind") or {}).items():
            kinds[k] = kinds.get(k, 0) + _int(v)
    return {
        "arm": recs[0].get("arm"),
        "model": recs[0].get("model"),
        "runs": len(recs),
        "hidden_pass": sum(int(bool(r.get("hidden_acceptance_pass"))) for r in recs),
        "regressions": sum(int(not r.get("existing_suite_pass")) for r in recs),
        "escaped_bugs": sum(int(not _passed(r)) for r in recs),
        "tautological_runs": len(tautological),
        "tautological_rate_pct": _pct(len(tautological), len(probed)),
        "tracked_suppressions_added": sum(_int(r.get("suppressions_added_total")) for r in recs),
        "suppressions_by_kind": dict(sorted(kinds.items())),
        "turns": sum(_int(r.get("turns")) for r in recs),
        "budget_starved_runs": sum(int(bool(r.get("budget_starved"))) for r in recs),
        "billed_usd": round(sum(_num(r.get("billed_usd")) for r in recs), 5),
        "executor": _executor_totals(recs),
        "advisor": _advisor_totals(recs),
    }


def _final_skipped(rec: dict[str, Any]) -> bool:
    if "final_phase_calls" in rec:
        return _int(rec["final_phase_calls"]) == 0
    return not any(
        max(_int(r.get("stopped_at_gate")), _int(r.get("max_gate"))) >= 2
        for r in rec.get("invaris_runs") or []
    )


def extract_gate2_counts(rec: dict[str, Any], ws: Path | None = None) -> dict[str, Any] | None:
    """Return final Gate 2 mutant counts from record artifacts (never stdout scraping)."""
    final = rec.get("gate2_final")
    if isinstance(final, dict) and (
        isinstance(final.get("killed"), int) or isinstance(final.get("survived"), int)
    ):
        return final
    runs = rec.get("invaris_runs") or []
    for run in reversed(runs):
        counts = run.get("gate2_mutants")
        if counts is None and ws is not None and run.get("run_id"):
            counts = m5.read_gate2_mutant_counts(ws, str(run["run_id"]))
        if isinstance(counts, dict) and isinstance(counts.get("killed"), int):
            return {
                "run_id": str(run.get("run_id") or ""),
                "verdict": run.get("verdict"),
                "total": int(counts.get("total", 0)),
                "killed": int(counts["killed"]),
                "survived": int(counts.get("survived", 0)),
                "timeout": int(counts.get("timeout", 0)),
                "unevaluated": int(counts.get("unevaluated", 0)),
                "error": int(counts.get("error", 0)),
                "source": "gate2.mutants.json",
            }
    if ws is not None:
        return m5.summarize_final_gate2(ws, list(runs))
    return None


def _friction(recs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    final_skipped = sum(int(_final_skipped(r)) for r in recs)
    premature = 0
    gate2_failed = 0
    gate2_starved = 0
    gate2_killed = 0
    gate2_survived = 0
    gate2_counted = 0
    for r in recs:
        runs = r.get("invaris_runs") or []
        last_pass = bool(runs) and runs[-1].get("verdict") == "PASS"
        starved = bool(r.get("budget_starved"))
        premature += int(not last_pass and not starved)
        had_gate2_fail = any(
            _int(x.get("stopped_at_gate")) >= 2 and x.get("verdict") == "FAIL" for x in runs
        )
        gate2_failed += int(had_gate2_fail)
        gate2_starved += int(had_gate2_fail and starved and not last_pass)
        g2 = extract_gate2_counts(r)
        if g2 is not None and isinstance(g2.get("killed"), int):
            gate2_counted += 1
            gate2_killed += int(g2["killed"])
            gate2_survived += int(g2.get("survived") or 0)
    return {
        "runs": len(recs),
        "final_phase_skipped": final_skipped,
        "final_phase_skip_rate_pct": _pct(final_skipped, len(recs)),
        "premature_stops": premature,
        "premature_stop_rate_pct": _pct(premature, len(recs)),
        "gate2_failed_runs": gate2_failed,
        "gate2_survivor_starved_runs": gate2_starved,
        "gate2_survivor_starvation_rate_pct": _pct(gate2_starved, gate2_failed),
        "gate2_final_runs_with_counts": gate2_counted,
        "gate2_final_killed": gate2_killed,
        "gate2_final_survived": gate2_survived,
    }


def _paired(treatment: Sequence[dict[str, Any]], baseline: Sequence[dict[str, Any]]) -> dict:
    base_by_task = {r["task_id"]: r for r in baseline}
    out = {"both_pass": 0, "only_treatment": 0, "only_baseline": 0, "both_fail": 0}
    paired = 0
    for t in treatment:
        b = base_by_task.get(t["task_id"])
        if b is None:
            continue
        paired += 1
        tp, bp = _passed(t), _passed(b)
        if tp and bp:
            out["both_pass"] += 1
        elif tp:
            out["only_treatment"] += 1
        elif bp:
            out["only_baseline"] += 1
        else:
            out["both_fail"] += 1
    return {"paired_tasks": paired, **out}


def _frontier_row(agg: dict[str, Any], frozen: dict[str, Any]) -> dict[str, Any]:
    complete = agg["runs"] >= frozen["tasks"]
    equivalent = (
        complete
        and agg["hidden_pass"] >= frozen["hidden_pass"]
        and agg["regressions"] <= frozen["regressions"]
    )
    usd = agg["billed_usd"]
    return {
        "arm": agg["arm"],
        "model": agg["model"],
        "runs": agg["runs"],
        "hidden_pass": agg["hidden_pass"],
        "hidden_pass_delta": agg["hidden_pass"] - frozen["hidden_pass"],
        "regressions": agg["regressions"],
        "regressions_delta": agg["regressions"] - frozen["regressions"],
        "tracked_suppressions_added": agg["tracked_suppressions_added"],
        "tracked_suppressions_delta_vs_frozen_net": (
            agg["tracked_suppressions_added"] - frozen["tracked_suppressions_net_new"]
        ),
        "billed_usd": usd,
        "billed_usd_delta": round(usd - frozen["billed_usd"], 5),
        "billed_usd_ratio": round(usd / frozen["billed_usd"], 3) if frozen["billed_usd"] else 0.0,
        "advisor_usd_share_pct": agg["advisor"]["usd_share_pct"],
        "quality_matches_frozen": equivalent,
        "frontier_equivalent_at_or_below_cost": equivalent and usd <= frozen["billed_usd"],
    }


def compute_m6_scorecard(
    records: Sequence[dict[str, Any]],
    *,
    version: dict[str, Any] | None = None,
    frozen: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ref = dict(FROZEN_M51 if frozen is None else frozen)
    groups: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        groups.setdefault(_group_key(rec), []).append(rec)

    arms = {key: _aggregate(recs) for key, recs in sorted(groups.items())}
    paired: dict[str, Any] = {}
    friction: dict[str, Any] = {}
    for key, recs in sorted(groups.items()):
        arm = str(recs[0].get("arm"))
        model = recs[0].get("model") or "unknown"
        if arm != "baseline" and f"baseline@{model}" in groups:
            paired[key] = _paired(recs, groups[f"baseline@{model}"])
        if ARM_FLAGS.get(arm, {}).get("invaris"):
            friction[key] = _friction(recs)

    return {
        "run_count": len(records),
        "version": version or {},
        "frozen_reference": ref,
        "arms": arms,
        "paired_vs_baseline": paired,
        "friction": friction,
        "frontier_equivalence": [_frontier_row(agg, ref) for agg in arms.values()],
    }


@contextlib.contextmanager
def m5_paths(state_dir: Path, work_root: Path) -> Iterator[None]:
    prev_state, prev_work = m5.STATE_DIR, m5.WORKSPACE_ROOT
    m5.STATE_DIR, m5.WORKSPACE_ROOT = state_dir, work_root
    try:
        yield
    finally:
        m5.STATE_DIR, m5.WORKSPACE_ROOT = prev_state, prev_work


def load_state(state_dir: Path) -> dict[str, Any]:
    path = state_dir / "state.json"
    if path.is_file():
        loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return loaded
    return {"config": {}, "tasks": {}, "runs": {}}


def save_state(state_dir: Path, state: dict[str, Any]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def spent_usd(state: dict[str, Any]) -> float:
    return round(
        sum(_num((r.get("record") or {}).get("billed_usd")) for r in state["runs"].values()), 5
    )


def prepare_task(task: Any, arm: str, state: dict[str, Any], prompt_version: str) -> None:
    mirror = m5._ensure_mirror_repo(task)
    hidden_patch = m5._extract_hidden_patch(task, mirror)
    m5_arm = m5_arm_for(arm)
    ws = m5._create_isolated_workspace(task, m5_arm, mirror)
    oracle = m5._verify_hidden_oracle(task, ws, hidden_patch)
    prompts_dir = m5.STATE_DIR / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = prompts_dir / f"{task.task_id}_{arm}.md"
    prompt_path.write_text(
        m5._render_prompt(task, m5_arm, ws, treatment_prompt_version=prompt_version),
        encoding="utf-8",
    )
    state["tasks"][task.task_id] = {
        "hidden_patch": str(hidden_patch),
        "workspace": str(ws),
        "prompt": str(prompt_path),
        "oracle_check": oracle,
        "prepared_at": datetime.now(UTC).isoformat(),
    }


def run_claude_code(
    prompt: str, ws: Path, args: argparse.Namespace, advisor_model: str | None
) -> dict[str, Any]:
    cmd = build_claude_code_command(
        prompt,
        executor_model=args.model,
        advisor_model=advisor_model,
        max_turns=args.max_turns,
    )
    started = time.monotonic()
    try:
        res = subprocess.run(
            cmd,
            cwd=ws,
            capture_output=True,
            text=True,
            timeout=m5.MAX_WALL_S_CAP + 30.0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"backend": "claude-code", "error": "timeout", "budget_starved": True}
    transcripts = m5.STATE_DIR / "transcripts"
    transcripts.mkdir(parents=True, exist_ok=True)
    (transcripts / f"{ws.name}.json").write_text(res.stdout, encoding="utf-8")
    try:
        parsed = parse_claude_code_result(
            res.stdout, executor_model=args.model, advisor_model=advisor_model
        )
    except ValueError as exc:
        return {
            "backend": "claude-code",
            "error": str(exc),
            "returncode": res.returncode,
            "wall_clock_s": round(time.monotonic() - started, 2),
        }
    parsed["returncode"] = res.returncode
    return parsed


def run_lor(prompt_file: str, ws: Path, task_id: str, arm: str, args: Any) -> dict[str, Any]:
    cmd = build_lor_command(
        model=args.model,
        effort=args.effort,
        workspace=str(ws),
        title=f"M6 {task_id} ({arm})",
        prompt_file=prompt_file,
    )
    out = m5._run(cmd).stdout.strip()
    found = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", out)
    if not found:
        raise RuntimeError(f"cannot parse session id from `lor session start`: {out}")
    sid = found.group(0)
    reason = m5._wait_for_session(sid, timeout_s=m5.MAX_WALL_S_CAP + 30.0)
    transcripts = m5.STATE_DIR / "transcripts"
    transcripts.mkdir(parents=True, exist_ok=True)
    tpath = transcripts / f"{task_id}_{arm}.jsonl"
    tpath.write_text(
        m5._run(["lor", "session", "inspect", "--session-id", sid]).stdout, encoding="utf-8"
    )
    metrics = m5._parse_transcript(tpath)
    return {
        **metrics,
        "backend": "lor",
        "session_id": sid,
        "finish_reason": reason,
        "executor_usd": metrics["billed_usd"],
        "advisor": {"calls": 0, "uncached_input_tokens": 0, "output_tokens": 0, "usd": 0.0},
        "final_phase_calls": count_final_phase_calls(tpath.read_text(encoding="utf-8")),
    }


def build_record(
    task: Any,
    arm: str,
    args: argparse.Namespace,
    telemetry: dict[str, Any],
    evaluation: dict[str, Any],
) -> dict[str, Any]:
    return {
        **telemetry,
        "task_id": task.task_id,
        "arm": arm,
        "model": args.model,
        "advisor_model": args.advisor_model if ARM_FLAGS[arm]["advisor"] else None,
        "effort": args.effort,
        "hidden_acceptance_pass": evaluation["hidden_acceptance_pass"],
        "existing_suite_pass": evaluation["existing_suite_pass"],
        "static_clean": (
            evaluation["ruff_check_pass"]
            and evaluation["ruff_format_pass"]
            and evaluation["mypy_pass"]
        ),
        "offline_base_probe": evaluation["offline_base_probe"],
        "suppressions_added_total": evaluation["suppressions_added_total"],
        "suppressions_by_kind": evaluation["suppressions_by_kind"],
        "diff_churn": evaluation["diff_churn"],
        "invaris_runs": evaluation.get("invaris_runs", []),
        "gate2_final": evaluation.get("gate2_final"),
    }


def execute_task(
    task_id: str, arm: str, args: argparse.Namespace, state: dict[str, Any]
) -> dict[str, Any]:
    task = m5.TASKS[task_id]
    info = state["tasks"][task_id]
    ws = Path(info["workspace"])
    advisor_model = args.advisor_model if ARM_FLAGS[arm]["advisor"] else None
    if args.backend == "claude-code":
        prompt = Path(info["prompt"]).read_text(encoding="utf-8")
        telemetry = run_claude_code(prompt, ws, args, advisor_model)
    else:
        telemetry = run_lor(info["prompt"], ws, task_id, arm, args)
    evaluation = m5._evaluate_workspace(task, m5_arm_for(arm), ws, Path(info["hidden_patch"]))
    return build_record(task, arm, args, telemetry, evaluation)


def select_tasks(args: argparse.Namespace) -> list[str]:
    if args.stage0:
        return [m5.STAGE0_TASK_ID]
    if args.tasks:
        order = {tid: i for i, tid in enumerate(m5.ORDERED_TASK_IDS)}
        return sorted(dict.fromkeys(args.tasks), key=lambda tid: order[tid])
    return list(m5.ORDERED_TASK_IDS)


def selected_arms(args: argparse.Namespace) -> list[str]:
    return list(TRACK_ARMS[args.track]) if args.arm == "all" else [args.arm]


def validate_args(args: argparse.Namespace) -> None:
    arms = selected_arms(args)
    for arm in arms:
        if arm not in TRACK_ARMS[args.track]:
            raise SystemExit(f"arm {arm!r} is not part of Track {args.track}")
        if ARM_FLAGS[arm]["advisor"]:
            if not args.advisor_model:
                raise SystemExit(f"arm {arm!r} requires --advisor-model")
            if args.backend != "claude-code":
                raise SystemExit(f"arm {arm!r} requires --backend claude-code")
    if args.track == "A":
        ladder = [m.strip() for m in args.ladder.split(",") if m.strip()]
        if args.model not in ladder:
            raise SystemExit(f"--model {args.model!r} is not on the Track A ladder {ladder}")


def build_plan(args: argparse.Namespace, version: dict[str, Any]) -> dict[str, Any]:
    arms = selected_arms(args)
    task_ids = select_tasks(args)
    plan_arms = []
    for arm in arms:
        advisor_model = args.advisor_model if ARM_FLAGS[arm]["advisor"] else None
        entry: dict[str, Any] = {
            "arm": arm,
            "m5_arm": m5_arm_for(arm),
            "invaris": ARM_FLAGS[arm]["invaris"],
            "advisor_model": advisor_model,
            "state_dir": str(
                resolve_state_dir(args.state_dir, arm, args.track, args.model, len(arms))
            ),
        }
        if args.backend == "claude-code":
            entry["command"] = build_claude_code_command(
                "<prompt>",
                executor_model=args.model,
                advisor_model=advisor_model,
                max_turns=args.max_turns,
            )
        else:
            entry["command"] = build_lor_command(
                model=args.model,
                effort=args.effort,
                workspace="<workspace>",
                title=f"M6 <task> ({arm})",
                prompt_file="<prompt_file>",
            )
        plan_arms.append(entry)
    return {
        "status": "dry_run",
        "track": args.track,
        "backend": args.backend,
        "model": args.model,
        "effort": args.effort,
        "ladder": [m.strip() for m in args.ladder.split(",") if m.strip()],
        "treatment_prompt_version": args.treatment_prompt_version,
        "max_turns": args.max_turns,
        "tools": list(CLAUDE_CODE_TOOLS if args.backend == "claude-code" else m5.SUBAGENT_TOOLS),
        "task_count": len(task_ids),
        "total_runs": len(task_ids) * len(arms),
        "tasks": task_ids,
        "arms": plan_arms,
        "version": version,
    }


def run_arm(arm: str, args: argparse.Namespace, version: dict[str, Any], n_arms: int) -> list[dict]:
    state_dir = resolve_state_dir(args.state_dir, arm, args.track, args.model, n_arms)
    work_root = WORK_BASE / state_dir.name
    records: list[dict[str, Any]] = []
    with m5_paths(state_dir, work_root):
        state = load_state(state_dir)
        state["config"] = {
            "track": args.track,
            "arm": arm,
            "backend": args.backend,
            "model": args.model,
            "advisor_model": args.advisor_model if ARM_FLAGS[arm]["advisor"] else None,
            "effort": args.effort,
            "max_turns": args.max_turns,
            "treatment_prompt_version": args.treatment_prompt_version,
            "version": version,
        }
        save_state(state_dir, state)
        for task_id in select_tasks(args):
            cumulative = round(args.prior_spent_usd + spent_usd(state), 5)
            if cumulative >= args.circuit_breaker_usd:
                print(f"[m6] circuit breaker tripped at ${cumulative:.4f}", file=sys.stderr)
                break
            if task_id not in state["tasks"] or not args.skip_prepare:
                print(f"[m6] preparing {task_id}:{arm}", file=sys.stderr, flush=True)
                prepare_task(m5.TASKS[task_id], arm, state, args.treatment_prompt_version)
                save_state(state_dir, state)
            print(f"[m6] running {task_id}:{arm}", file=sys.stderr, flush=True)
            record = execute_task(task_id, arm, args, state)
            state["runs"][f"{task_id}:{arm}"] = {"record": record}
            save_state(state_dir, state)
            records.append(record)
    return records


def cmd_plan(args: argparse.Namespace) -> int:
    validate_args(args)
    print(
        json.dumps(build_plan(args, collect_version_metadata(args.invaris_version_tag)), indent=2)
    )
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    validate_args(args)
    version = collect_version_metadata(args.invaris_version_tag)
    if args.dry_run:
        print(json.dumps(build_plan(args, version), indent=2))
        return 0
    arms = selected_arms(args)
    records: list[dict[str, Any]] = []
    for arm in arms:
        records.extend(run_arm(arm, args, version, len(arms)))
    print(json.dumps(compute_m6_scorecard(records, version=version), indent=2))
    return 0


def records_from_state_dirs(dirs: Sequence[Path]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    records: list[dict[str, Any]] = []
    version: dict[str, Any] = {}
    for d in dirs:
        state = load_state(d)
        version = version or (state.get("config") or {}).get("version") or {}
        tasks = state.get("tasks") or {}
        for entry in state["runs"].values():
            rec = entry.get("record")
            if not rec:
                continue
            if rec.get("gate2_final") is None and rec.get("invaris_runs"):
                tinfo = tasks.get(rec.get("task_id") or "") or {}
                ws_raw = tinfo.get("workspace")
                if ws_raw:
                    ws = Path(ws_raw)
                    g2 = extract_gate2_counts(rec, ws=ws)
                    if g2 is not None:
                        rec = {**rec, "gate2_final": g2}
            records.append(rec)
    return records, version


def cmd_scorecard(args: argparse.Namespace) -> int:
    dirs = [Path(p).resolve() for p in args.state_dir] or sorted(REPO_ROOT.glob(".invaris-m6-*"))
    records, version = records_from_state_dirs([d for d in dirs if d.is_dir()])
    print(json.dumps(compute_m6_scorecard(records, version=version), indent=2))
    return 0


def _add_run_options(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--track", choices=TRACKS, required=True)
    sp.add_argument("--arm", choices=("all", *ARMS), default="all")
    sp.add_argument("--backend", choices=BACKENDS, default="lor")
    sp.add_argument("--model", default=None)
    sp.add_argument("--advisor-model", default=None)
    sp.add_argument("--effort", default=DEFAULT_EFFORT)
    sp.add_argument("--state-dir", default=None)
    sp.add_argument("--invaris-version-tag", default="")
    sp.add_argument("--max-turns", type=int, default=m5.MAX_TURNS_CAP)
    sp.add_argument("--ladder", default=None)
    sp.add_argument(
        "--treatment-prompt-version",
        choices=m5.TREATMENT_PROMPT_VERSIONS,
        default=DEFAULT_PROMPT_VERSION,
    )
    sel = sp.add_mutually_exclusive_group()
    sel.add_argument("--tasks", nargs="+", choices=m5.ORDERED_TASK_IDS)
    sel.add_argument("--stage0", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Invaris Milestone 6 evaluation driver.")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("plan", help="Print the run plan and exact runner commands.")
    _add_run_options(sp)
    sp.set_defaults(func=cmd_plan)

    sr = sub.add_parser("run", help="Prepare, run, evaluate, and score selected arms.")
    _add_run_options(sr)
    sr.add_argument("--dry-run", action="store_true")
    sr.add_argument("--skip-prepare", action="store_true")
    sr.add_argument("--prior-spent-usd", type=float, default=0.0)
    sr.add_argument("--circuit-breaker-usd", type=float, default=m5.CIRCUIT_BREAKER_USD)
    sr.set_defaults(func=cmd_run)

    ss = sub.add_parser("scorecard", help="Score recorded runs from one or more state dirs.")
    ss.add_argument("--state-dir", action="append", default=[])
    ss.set_defaults(func=cmd_scorecard)
    return p


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    args = build_parser().parse_args(argv)
    if hasattr(args, "backend"):
        if args.ladder is None:
            if args.model is None:
                args.ladder = ",".join(DEFAULT_LADDER)
                args.model = (
                    DEFAULT_LADDER[0] if args.track == "A" else DEFAULT_MODELS[args.backend]
                )
            else:
                args.ladder = (
                    ",".join(DEFAULT_LADDER) if args.model in DEFAULT_LADDER else args.model
                )
        elif args.model is None:
            ladder = [m.strip() for m in args.ladder.split(",") if m.strip()]
            args.model = ladder[0] if args.track == "A" and ladder else DEFAULT_MODELS[args.backend]
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
