"""Command-line entry point for Invaris."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from invaris import __version__

if TYPE_CHECKING:
    import argparse


def _cmd_init(args: argparse.Namespace) -> int:
    from invaris.contract import ContractError, init_repo

    try:
        info = init_repo(
            Path(args.repo),
            force=args.force,
            scaffold_tach=not args.no_tach,
        )
    except ContractError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        print(f"Initialized Invaris contract for `{info['project']}` in {info['repo_root']}")
        languages = info.get("languages") or ["python"]
        print(f"  languages: {', '.join(languages)}")
        for path in info["created"]:
            print(f"  created: {path}")
        has_python = "python" in languages
        has_tach = has_python and (
            bool(info.get("tach_configured")) or (Path(info["repo_root"]) / "tach.toml").exists()
        )
        if has_python:
            print(f"  typecheck: {' '.join(info['typecheck_command'])}")
            detected = info["detected_tools"]
            tc_tool = info["typecheck_command"][0] if info["typecheck_command"] else "pyright"
            missing_required: list[str] = []
            if not detected.get("ruff", False):
                missing_required.append("ruff")
            if not detected.get(tc_tool, False):
                if tc_tool == "pyright" and not detected.get("mypy", False):
                    missing_required.append("pyright (or mypy)")
                else:
                    missing_required.append(tc_tool)
            if has_tach and not detected.get("tach", False):
                missing_required.append("tach")
            if not detected.get("pytest", False):
                missing_required.append("pytest")
            if missing_required:
                print(
                    "  missing tools (not found in repo venv or PATH): "
                    f"{', '.join(missing_required)}"
                )
                print(
                    "  note: install the missing tool(s) (in `.venv` or on PATH) "
                    "before running `invaris verify`."
                )
        if has_tach:
            print(
                "Commit `.invaris/contract.toml` (and `tach.toml`) before running `invaris verify`."
            )
        else:
            print("Commit `.invaris/contract.toml` before running `invaris verify`.")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    from invaris.funnel import resolve_max_gate, verify_patch
    from invaris.verdict import FAIL, PASS

    try:
        effective_max_gate = resolve_max_gate(max_gate=args.max_gate, phase=args.phase)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    payload = verify_patch(
        Path(args.repo),
        base_ref=args.base_ref,
        max_gate=effective_max_gate,
        phase=args.phase,
        allow_protected_edits=args.allow_protected_edits,
        all_gates=args.all_gates,
        no_cache=args.no_cache,
        staged=args.staged,
    )
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        tel = payload["telemetry"]
        print(
            f"{payload['verdict']}  run={payload['run_id']}  "
            f"base={payload['base_sha']}  elapsed={tel['elapsed_ms']}ms  "
            f"cache_hits={tel['cache_hits']}  tokens_est={tel['returned_tokens_est']}"
        )
        for gate_name, summary in payload["gates"].items():
            print(f"  {gate_name}: {summary}")
        for f in payload["findings"]:
            loc = f" {f['location']}" if f["location"] else ""
            print(f"  [{f['id']}] ({f['kind']}/{f['rule']}){loc}: {f['summary']}")
            if f["reproducer"]:
                print(f"         repro: {f['reproducer']}")
        for pf in payload["pre_existing_failures"]:
            loc = f" {pf['location']}" if pf["location"] else ""
            print(f"  [pre-existing {pf['id']}]{loc}: {pf['summary']}")
        for g in payload["gaps"]:
            print(f"  gap: {g}")
        if payload.get("next_step"):
            print(f"  next_step: {payload['next_step']}")
    if payload["verdict"] == PASS:
        return 0
    if payload["verdict"] == FAIL:
        return 1
    return 2


def _cmd_stats(args: argparse.Namespace) -> int:
    from invaris.evidence.schema import EvidenceQueryError
    from invaris.evidence.store import load_repo_stats

    try:
        stats, has_db = load_repo_stats(Path(args.repo))
    except EvidenceQueryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not has_db:
        if args.json:
            print(json.dumps(stats, indent=2))
        else:
            print("No verification runs recorded yet.")
        return 0
    if args.json:
        print(json.dumps(stats, indent=2))
    else:
        print(f"Invaris ROI stats ({stats['total_runs']} run(s), {stats['verdicts']})")
        print(
            f"  raw tokens est: {stats['total_raw_output_tokens_est']:,}  "
            f"returned tokens est: {stats['total_returned_tokens_est']:,}  "
            f"follow-up tokens: {stats['follow_up_tokens_est']:,}  "
            f"compression: {stats['token_compression_ratio']}x"
        )
        print(
            f"  follow-up calls: {stats['follow_up_calls_total']} "
            f"({stats['follow_up_calls_per_failed_run']}/failed run)  "
            f"cache hits: {stats['total_cache_hits']} ({stats['cache_entries']} entries)"
        )
        print(
            f"  elapsed: {stats['total_elapsed_ms']}ms "
            f"(tools: {stats['total_tool_elapsed_ms']}ms, "
            f"invaris overhead: {stats['total_invaris_overhead_ms']}ms)"
        )
        if stats["findings_by_kind"]:
            print(f"  findings by kind: {stats['findings_by_kind']}")
    return 0


def _cmd_gc(args: argparse.Namespace) -> int:
    from invaris.evidence.gc import gc_evidence
    from invaris.evidence.schema import EvidenceDBError

    try:
        report = gc_evidence(
            Path(args.repo),
            dry_run=args.dry_run,
            max_runs=args.max_runs,
            max_age_days=args.max_age_days,
            max_db_mb=args.max_db_mb,
            orphan_grace_s=args.orphan_grace_seconds,
        )
    except (EvidenceDBError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    verb = "would delete" if report["dry_run"] else "deleted"
    print(
        f"invaris gc ({'dry run' if report['dry_run'] else 'applied'}): "
        f"{verb} {report['runs_deleted']} run(s), {report['orphan_dirs_deleted']} orphan dir(s), "
        f"{report['cache_rows_deleted']} cache row(s); kept {report['runs_kept']} run(s)"
    )
    print(
        f"  run dir bytes {'reclaimable' if report['dry_run'] else 'reclaimed'}: "
        f"{report['bytes_reclaimed_runs']:,}"
    )
    if report["dry_run"]:
        print(
            f"  db bytes: {report['db_bytes_before']:,} (estimated reclaimable: "
            f"{report['estimated_db_bytes_reclaimed']:,})"
        )
    else:
        print(f"  db bytes: {report['db_bytes_before']:,} -> {report['db_bytes_after']:,}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    from invaris.final_status import STATUS_ERROR, evaluate_final_status

    payload = evaluate_final_status(Path(args.repo), base_ref=args.base_ref)
    blocked = args.require_final and not payload["ok"]
    if args.json:
        print(json.dumps(payload, indent=2))
        if blocked:
            print(f"invaris: {payload['reason']}. {payload['next_step']}", file=sys.stderr)
    else:
        out = sys.stderr if blocked else sys.stdout
        line = f"invaris status: {payload['status']}: {payload['reason']}"
        if payload["candidate_hash"]:
            line += f" (candidate {payload['candidate_hash'][:19]})"
        print(line, file=out)
        if payload["next_step"]:
            print(f"  next_step: {payload['next_step']}", file=out)
    if blocked or payload["status"] == STATUS_ERROR:
        return 2
    return 0


def _cmd_repro(args: argparse.Namespace) -> int:
    import re
    import shlex
    import subprocess
    import time

    from invaris.contract import ContractError, load_contract, resolve_repo_python
    from invaris.evidence.schema import DB_REL_PATH, EvidenceDBError
    from invaris.evidence.store import EvidenceDB
    from invaris.verdict import estimate_tokens

    t0 = time.monotonic()
    root = Path(args.repo).resolve()
    if not (root / DB_REL_PATH).is_file():
        print(f"error: no evidence database at {root / DB_REL_PATH}", file=sys.stderr)
        return 1
    try:
        with EvidenceDB(root, read_only=True) as db:
            row = db.get_finding(args.run_id, args.finding_id)
    except EvidenceDBError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if row is None:
        print(f"error: finding {args.finding_id} not found in {args.run_id}", file=sys.stderr)
        return 1

    minimal_cmd = ""
    log_artifact = ""
    nodeids: list[str] = []
    unified_diff = ""
    probe_base_sha = ""
    probe_overlay_paths: list[str] = []
    probe_deleted_overlay: list[str] = []
    probe_extra_flags: list[str] = []
    if row["details_path"] and row["details_path"].endswith(".json"):
        dpath = root / row["details_path"]
        if dpath.is_file():
            from invaris.artifacts import (
                GATE1_FINDINGS_ARTIFACT,
                GATE2_MUTANTS_ARTIFACT,
                LANGUAGE_FINDINGS_SUFFIX,
                ArtifactError,
                read_gate1_findings,
                read_gate2_mutants,
                read_language_findings,
            )

            try:
                if dpath.name == GATE1_FINDINGS_ARTIFACT:
                    for g1_rec in read_gate1_findings(dpath):
                        if g1_rec.root_cause_hash == row["root_cause_hash"]:
                            minimal_cmd = g1_rec.minimal_command
                            nodeids = list(g1_rec.nodeids)
                            if not minimal_cmd and nodeids:
                                minimal_cmd = f"pytest -q {shlex.quote(nodeids[0])}"
                            break
                elif dpath.name == GATE2_MUTANTS_ARTIFACT:
                    for m_rec in read_gate2_mutants(dpath):
                        if m_rec.root_cause_hash == row["root_cause_hash"]:
                            nodeids = list(m_rec.impacted_tests)
                            unified_diff = m_rec.unified_diff
                            if nodeids:
                                minimal_cmd = f"pytest -q {shlex.quote(nodeids[0])}"
                            break
                elif dpath.name.endswith(LANGUAGE_FINDINGS_SUFFIX):
                    for lang_rec in read_language_findings(dpath):
                        if lang_rec.root_cause_hash == row["root_cause_hash"]:
                            minimal_cmd = lang_rec.minimal_command
                            log_artifact = lang_rec.log_artifact
                            break
                else:
                    details = json.loads(dpath.read_text(encoding="utf-8"))
                    if isinstance(details, list):
                        for rec in details:
                            if rec.get("root_cause_hash") == row["root_cause_hash"]:
                                minimal_cmd = str(rec.get("minimal_command") or "")
                                nodeids = list(
                                    rec.get("nodeids") or rec.get("impacted_tests") or []
                                )
                                unified_diff = str(rec.get("unified_diff") or "")
                                probe_base_sha = str(rec.get("base_sha") or "")
                                probe_overlay_paths = list(rec.get("overlay_paths") or [])
                                probe_deleted_overlay = list(rec.get("deleted_overlay_paths") or [])
                                probe_extra_flags = list(rec.get("extra_flags") or [])
                                if not minimal_cmd and nodeids:
                                    minimal_cmd = f"pytest -q {shlex.quote(nodeids[0])}"
                                break
            except (OSError, json.JSONDecodeError, ArtifactError):
                pass
    if not minimal_cmd and row["kind"] == "format" and row["file_path"]:
        minimal_cmd = f"ruff format --check {shlex.quote(row['file_path'])}"
    row["minimal_command"] = minimal_cmd
    if log_artifact:
        row["log_artifact"] = log_artifact
    if nodeids:
        row["nodeids_total"] = len(nodeids)
        row["nodeids"] = nodeids[:10]
    if unified_diff:
        row["unified_diff"] = unified_diff
    if probe_base_sha and row["kind"] == "tautological_new_tests":
        row["base_sha"] = probe_base_sha
        row["reproduces_against"] = f"base_sha:{probe_base_sha}"

    if args.exec:
        py_exe = sys.executable
        try:
            py_exe = resolve_repo_python(root, load_contract(root))
        except ContractError:
            pass
        if row["kind"] == "tautological_new_tests":
            if not probe_base_sha or not nodeids:
                print(
                    "error: missing base_sha or target nodeids for tautological_new_tests replay",
                    file=sys.stderr,
                )
                return 1
            from invaris.base_probe import replay_tautological_on_base

            rc_replay, out_s, err_s = replay_tautological_on_base(
                root,
                probe_base_sha,
                nodeids,
                probe_overlay_paths,
                probe_deleted_overlay,
                py_exe,
                extra_flags=probe_extra_flags,
            )
            if out_s:
                sys.stdout.write(out_s)
            if err_s:
                sys.stderr.write(err_s)
            with EvidenceDB(root) as db:
                db.record_follow_up(
                    run_id=args.run_id,
                    tool_name="cli.repro",
                    query_type="repro_exec",
                    returned_tokens_est=estimate_tokens(out_s + err_s),
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                )
            return rc_replay
        if not minimal_cmd:
            print("error: no executable minimal command recorded for this finding", file=sys.stderr)
            return 1
        argv = shlex.split(minimal_cmd)
        assignments: dict[str, str] = {}
        while argv and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", argv[0], re.DOTALL):
            name, _, value = argv.pop(0).partition("=")
            assignments[name] = value
        if argv and Path(argv[0]).name.startswith("pytest"):
            argv = [py_exe, "-m", "pytest", *argv[1:]]
        elif argv:
            from invaris.adapters.base import resolve_command

            argv = resolve_command(argv, repo_root=root)
        from invaris.pytest_targets import build_pytest_env

        env = {**build_pytest_env(root, include_plugin=False), **assignments}
        proc = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True, check=False)
        if proc.stdout:
            sys.stdout.write(proc.stdout)
        if proc.stderr:
            sys.stderr.write(proc.stderr)
        with EvidenceDB(root) as db:
            db.record_follow_up(
                run_id=args.run_id,
                tool_name="cli.repro",
                query_type="repro_exec",
                returned_tokens_est=estimate_tokens(proc.stdout + proc.stderr),
                elapsed_ms=int((time.monotonic() - t0) * 1000),
            )
        return int(proc.returncode)

    if args.json:
        out_text = json.dumps(row, indent=2)
    else:
        loc = f"{row['file_path']}:{row['line_no']}" if row["line_no"] else row["file_path"]
        lines = [
            f"[{row['finding_id']}] gate={row['gate']} kind={row['kind']} ({row['attribution']})"
        ]
        if loc:
            lines.append(f"  location: {loc}")
        lines.append(f"  summary:  {row['summary']}")
        if probe_base_sha and row["kind"] == "tautological_new_tests":
            lines.append(
                f"  base_sha: {probe_base_sha[:12]} "
                "(replays against untouched base with overlaid tests via `--exec`)"
            )
        if minimal_cmd:
            lines.append(f"  command:  {minimal_cmd}")
        if log_artifact:
            lines.append(
                f"  log:      invaris query raw_log_slice --run-id {args.run_id} "
                f"--artifact {log_artifact}"
            )
        if nodeids:
            lines.append(f"  affected: {len(nodeids)} test(s), e.g. {', '.join(nodeids[:3])}")
        if unified_diff:
            lines.append("  mutant diff:")
            lines.extend(f"    {ln}" for ln in unified_diff.rstrip().splitlines())
        if row["details_path"]:
            lines.append(f"  artifact: {row['details_path']}")
        out_text = "\n".join(lines)
    print(out_text)
    with EvidenceDB(root) as db:
        db.record_follow_up(
            run_id=args.run_id,
            tool_name="cli.repro",
            query_type="repro",
            returned_tokens_est=estimate_tokens(out_text),
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    from invaris.contract import ContractError
    from invaris.harness_sync import SyncError, sync_harnesses

    try:
        res = sync_harnesses(
            Path(args.repo),
            targets=args.targets or None,
            check=args.check,
            force=args.force,
        )
    except (ContractError, SyncError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        mode = "check" if args.check else "sync"
        print(f"invaris sync ({mode}): in_sync={res['in_sync']}")
        for name, info in res["targets"].items():
            print(f"  {name:<10} {info['status']:<18} {info['path']}")
    return 0 if res["in_sync"] else 1


def _run_claude_guard(repo: Path, *, repo_explicit: bool) -> int:
    from invaris.pre_tool_guard import evaluate_claude_pre_tool_use

    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    allowed, reason, response = evaluate_claude_pre_tool_use(
        payload, repo, repo_explicit=repo_explicit
    )
    if not allowed:
        print(json.dumps(response))
        print(reason, file=sys.stderr)
        return 2
    return 0


def _run_claude_stop(repo: Path, *, repo_explicit: bool) -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if payload.get("stop_hook_active"):
        return 0
    cwd = payload.get("cwd")
    if not repo_explicit and isinstance(cwd, str) and cwd.strip():
        repo = Path(cwd)
    raw_session_id = payload.get("session_id")
    session_id = (
        raw_session_id
        if isinstance(raw_session_id, str)
        and raw_session_id.strip()
        and raw_session_id.isprintable()
        else None
    )
    from invaris.final_status import evaluate_final_status
    from invaris.pre_tool_guard import find_enclosing_contract

    location = find_enclosing_contract(repo)
    if location is None:
        if session_id is None:
            return 0
        return _block_only_first_stop_as_no_verify_can_pass(repo, session_id)
    contract_root = location.repo_root
    status = evaluate_final_status(contract_root)
    if status["ok"]:
        return 0
    message = f"invaris: {status['reason']}. {status['next_step']}"
    if status["attempt_verdict"] == "INCONCLUSIVE":
        mark = _mark_stop(contract_root, _INCONCLUSIVE_STOP_MARKER, status["candidate_hash"])
        if mark is _StopMark.ALREADY_BLOCKED:
            return 0
        if mark is _StopMark.RECORDED:
            message += (
                " Running it again on unchanged files gives the same result: fix the cause or "
                "tell the user. This hook will not block again for these files."
            )
    print(" ".join(message.split()), file=sys.stderr)
    return 2


_INCONCLUSIVE_STOP_MARKER = "invaris-stop-ack"
_NO_CONTRACT_STOP_MARKER = "invaris-no-contract-sessions"
_NO_CONTRACT_SESSIONS_KEPT = 100


class _StopMark(Enum):
    ALREADY_BLOCKED = "already_blocked"
    RECORDED = "recorded"
    NO_GIT_DIR = "no_git_dir"


def _mark_stop(repo: Path, marker_name: str, key: str) -> _StopMark:
    marker = _stop_marker_in_git_dir(repo, marker_name)
    if marker is None:
        return _StopMark.NO_GIT_DIR
    if marker.is_file() and marker.read_text(encoding="utf-8") == key:
        return _StopMark.ALREADY_BLOCKED
    marker.write_text(key, encoding="utf-8")
    return _StopMark.RECORDED


def _stop_marker_in_git_dir(repo: Path, marker_name: str) -> Path | None:
    import subprocess

    try:
        out = subprocess.run(
            ["git", "rev-parse", "--absolute-git-dir"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    git_dir = out.stdout.strip()
    return Path(git_dir) / marker_name if out.returncode == 0 and git_dir else None


_NO_CONTRACT_NOTICE = (
    "invaris: Invaris hooks are running, but this repo has no .invaris/contract.toml, so nothing "
    "was verified. Tell the user: restore the project's contract if it was deleted, run "
    "`invaris init` to create one, or remove the Invaris hooks if this repo does not use "
    "Invaris. This hook will not block again in this session."
)


def _block_only_first_stop_as_no_verify_can_pass(repo: Path, session_id: str) -> int:
    marker = _stop_marker_in_git_dir(repo, _NO_CONTRACT_STOP_MARKER)
    if marker is None or not _record_first_stop_of_session(marker, session_id):
        return 0
    print(_NO_CONTRACT_NOTICE, file=sys.stderr)
    return 2


def _record_first_stop_of_session(marker: Path, session_id: str) -> bool:
    told = marker.read_text(encoding="utf-8").splitlines() if marker.is_file() else []
    if session_id in told:
        return False
    kept = [*told[-(_NO_CONTRACT_SESSIONS_KEPT - 1) :], session_id]
    marker.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return True


_GUARD_HOOKS = {"claude-pre-tool-use": _run_claude_guard, "claude-stop": _run_claude_stop}


def _fast_guard(argv: Sequence[str]) -> int | None:
    if not argv or argv[0] != "guard":
        return None
    if any(flag in argv[1:] for flag in ("-h", "--help")):
        return None
    hook = ""
    repo = "."
    repo_explicit = False
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--hook" and i + 1 < len(argv):
            hook = argv[i + 1]
            i += 2
        elif tok.startswith("--hook="):
            hook = tok.split("=", 1)[1]
            i += 1
        elif tok == "--repo" and i + 1 < len(argv):
            repo = argv[i + 1]
            repo_explicit = True
            i += 2
        elif tok.startswith("--repo="):
            repo = tok.split("=", 1)[1]
            repo_explicit = True
            i += 1
        else:
            return None
    run_hook = _GUARD_HOOKS.get(hook)
    if run_hook is None:
        return None
    return run_hook(Path(repo), repo_explicit=repo_explicit)


def _cmd_guard(args: argparse.Namespace) -> int:
    return _GUARD_HOOKS[args.hook](Path(args.repo or "."), repo_explicit=args.repo is not None)


def _cmd_query(args: argparse.Namespace) -> int:
    from invaris.evidence.schema import EvidenceQueryError
    from invaris.evidence_query import query_evidence

    try:
        res = query_evidence(
            Path(args.repo),
            args.query_type,
            tool_name="cli.query",
            run_id=args.run_id,
            finding_id=args.finding_id,
            mutant_id=args.mutant_id,
            file_path=args.file_path,
            artifact=args.artifact,
            start_line=args.start_line,
            end_line=args.end_line,
            pattern=args.pattern,
            limit=args.limit,
            max_chars=args.max_chars,
        )
    except EvidenceQueryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2))
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    from invaris.mcp_server import serve_stdio

    return serve_stdio()


def build_parser() -> argparse.ArgumentParser:
    import argparse

    from invaris.evidence.schema import VALID_QUERY_TYPES

    parser = argparse.ArgumentParser(
        prog="invaris",
        description=(
            "Invaris: local-first deterministic behavioral verification gateway "
            "for coding agents (Python, TypeScript and Rust)."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(
        dest="command",
        title="commands",
        metavar="{init,sync,verify,query,repro,stats,status,gc,guard,mcp}",
    )

    p = sub.add_parser("init", help="initialize .invaris/contract.toml in a Git repo")
    p.add_argument("--repo", default=".", help="repository root (default: current directory)")
    p.add_argument("--force", action="store_true", help="overwrite existing .invaris/contract.toml")
    p.add_argument("--no-tach", action="store_true", help="do not create tach.toml")
    p.add_argument("--json", action="store_true", help="emit JSON output")
    p.set_defaults(func=_cmd_init)

    p = sub.add_parser("sync", help="compile .invaris/contract.toml into Git & agent hooks")
    p.add_argument("--repo", default=".", help="repository root (default: current directory)")
    p.add_argument(
        "--targets",
        action="append",
        help=(
            "comma-separated or repeated targets: "
            "git, agents-md, claude-md, claude, cursor, opencode"
        ),
    )
    p.add_argument("--check", action="store_true", help="check for drift without writing files")
    p.add_argument("--force", action="store_true", help="overwrite unmanaged existing hooks")
    p.add_argument("--json", action="store_true", help="emit JSON output")
    p.set_defaults(func=_cmd_sync)

    p = sub.add_parser("verify", help="run the fail-fast deterministic verification funnel")
    p.add_argument("--repo", default=".", help="repository root (default: current directory)")
    p.add_argument(
        "--base",
        "--base-ref",
        dest="base_ref",
        default="HEAD",
        help=(
            "Git ref to verify against (default: HEAD); any other ref is pinned to its "
            "merge-base with HEAD, so a PR branch is diffed from its fork point"
        ),
    )
    p.add_argument(
        "--phase",
        choices=["iterate", "final", "spec"],
        default=None,
        help=(
            "workflow shortcut: iterate runs Gate 0+1 (max_gate=1) for fast edit loops; "
            "final runs Gate 0+1+2 (max_gate=2) before finishing; spec adds the opt-in "
            "implementation-blind Gate 3 (max_gate=3, requires [gate3] enabled = true)"
        ),
    )
    p.add_argument(
        "--max-gate",
        type=int,
        choices=[0, 1, 2, 3],
        default=None,
        help=(
            "highest verification gate to run (default: 2 unless --phase is set; "
            "3 requires [gate3] enabled = true)"
        ),
    )
    p.add_argument("--json", action="store_true", help="emit compact structured JSON verdict")
    p.add_argument("--no-cache", action="store_true", help="bypass SQLite edit-loop cache")
    p.add_argument(
        "--allow-protected-edits",
        action="store_true",
        help="explicit human override permitting edits to protected_paths",
    )
    p.add_argument(
        "--all-gates",
        action="store_true",
        help="do not halt early on Gate 0/1 failure",
    )
    p.add_argument(
        "--staged",
        action="store_true",
        help=(
            "verify staged Git index changes instead of working tree (pre-commit mode); "
            "cannot be combined with a non-HEAD --base"
        ),
    )
    p.set_defaults(func=_cmd_verify)

    p = sub.add_parser("query", help="run a bounded read-only query against .invaris/evidence.db")
    p.add_argument("query_type", choices=list(VALID_QUERY_TYPES))
    p.add_argument("--repo", default=".", help="repository root (default: current directory)")
    p.add_argument("--run-id", default=None)
    p.add_argument("--finding-id", default=None)
    p.add_argument("--mutant-id", default=None)
    p.add_argument("--file-path", default=None)
    p.add_argument("--artifact", default=None)
    p.add_argument("--start-line", type=int, default=1)
    p.add_argument("--end-line", type=int, default=80)
    p.add_argument("--pattern", default=None)
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--max-chars", type=int, default=2000)
    p.set_defaults(func=_cmd_query)

    p = sub.add_parser("repro", help="inspect or execute a recorded finding reproducer")
    p.add_argument("run_id")
    p.add_argument("finding_id")
    p.add_argument("--repo", default=".", help="repository root (default: current directory)")
    p.add_argument("--exec", action="store_true", help="execute the minimal reproducer command")
    p.add_argument("--json", action="store_true", help="emit JSON output")
    p.set_defaults(func=_cmd_repro)

    p = sub.add_parser("stats", help="show cumulative verification ROI telemetry")
    p.add_argument("--repo", default=".", help="repository root (default: current directory)")
    p.add_argument("--json", action="store_true", help="emit JSON output")
    p.set_defaults(func=_cmd_stats)

    p = sub.add_parser(
        "status",
        help="read-only check of whether the working tree has a matching Gate 2 PASS run",
    )
    p.add_argument("--repo", default=".", help="repository root (default: current directory)")
    p.add_argument(
        "--base",
        "--base-ref",
        dest="base_ref",
        default="HEAD",
        help="Git ref the working tree is compared against (default: HEAD)",
    )
    p.add_argument(
        "--require-final",
        action="store_true",
        help=(
            "exit 2 unless the working tree is clean or an exact-match PASS run through Gate 2 "
            "exists (agent Stop hook mode)"
        ),
    )
    p.add_argument("--json", action="store_true", help="emit JSON output")
    p.set_defaults(func=_cmd_status)

    p = sub.add_parser(
        "gc",
        help="bound .invaris/ storage: evict old runs, prune stale caches, VACUUM the database",
    )
    p.add_argument("--repo", default=".", help="repository root (default: current directory)")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be deleted without modifying the database or run directories",
    )
    p.add_argument(
        "--max-runs",
        type=int,
        default=None,
        help="keep at most N newest runs plus protected runs (default: 200)",
    )
    p.add_argument(
        "--max-age-days",
        type=float,
        default=None,
        help="evict unprotected runs and cache rows older than D days (default: 30)",
    )
    p.add_argument(
        "--max-db-mb",
        type=float,
        default=None,
        help="after retention, drop oldest cache rows then oldest unprotected runs to fit M MB",
    )
    p.add_argument(
        "--orphan-grace-seconds",
        type=float,
        default=3600.0,
        help="spare unreferenced run directories modified within this window (default: 3600)",
    )
    p.add_argument("--json", action="store_true", help="emit JSON output")
    p.set_defaults(func=_cmd_gc)

    p = sub.add_parser(
        "guard", help="run an agent hook (PreToolUse protection or loop-safe Stop gate) from stdin"
    )
    p.add_argument("--hook", required=True, choices=list(_GUARD_HOOKS))
    p.add_argument("--repo", default=None, help="repository root (default: payload cwd or .)")
    p.set_defaults(func=_cmd_guard)

    p = sub.add_parser("mcp", help="start the pure-stdlib JSON-RPC 2.0 stdio MCP server")
    p.set_defaults(func=_cmd_mcp)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    fast_rc = _fast_guard(raw_argv)
    if fast_rc is not None:
        return fast_rc
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
