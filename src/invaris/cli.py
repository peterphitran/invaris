"""Command-line entry point for Invaris."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from invaris import __version__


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
        for path in info["created"]:
            print(f"  created: {path}")
        print(f"  typecheck: {' '.join(info['typecheck_command'])}")
        missing = [t for t, ok in info["detected_tools"].items() if not ok]
        if missing:
            print(f"  not detected on PATH: {', '.join(missing)}")
        print("Commit `.invaris/contract.toml` (and `tach.toml`) before running `invaris verify`.")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    from invaris.funnel import verify_patch
    from invaris.verdict import FAIL, PASS

    payload = verify_patch(
        Path(args.repo),
        base_ref=args.base_ref,
        max_gate=args.max_gate,
        allow_protected_edits=args.allow_protected_edits,
        all_gates=args.all_gates,
        no_cache=args.no_cache,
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
    if payload["verdict"] == PASS:
        return 0
    if payload["verdict"] == FAIL:
        return 1
    return 2


def _cmd_stats(args: argparse.Namespace) -> int:
    from invaris.evidence_db import DB_REL_PATH, EvidenceDB

    root = Path(args.repo).resolve()
    if not (root / DB_REL_PATH).is_file():
        empty = {
            "db_path": str(root / DB_REL_PATH),
            "total_runs": 0,
            "verdicts": {},
            "cache_entries": 0,
            "total_cache_hits": 0,
            "total_raw_bytes_suppressed": 0,
            "total_returned_tokens_est": 0,
            "estimated_tokens_saved": 0,
            "total_elapsed_ms": 0,
            "avg_elapsed_ms": 0.0,
            "findings_by_gate": {},
            "findings_by_kind": {},
            "recent_runs": [],
        }
        if args.json:
            print(json.dumps(empty, indent=2))
        else:
            print("No verification runs recorded yet.")
        return 0
    with EvidenceDB(root) as db:
        stats = db.get_stats()
    if args.json:
        print(json.dumps(stats, indent=2))
    else:
        print(f"Invaris ROI stats ({stats['total_runs']} run(s), {stats['verdicts']})")
        print(
            f"  raw bytes suppressed: {stats['total_raw_bytes_suppressed']:,}  "
            f"returned tokens est: {stats['total_returned_tokens_est']:,}  "
            f"est tokens saved: {stats['estimated_tokens_saved']:,}"
        )
        print(
            f"  cache hits: {stats['total_cache_hits']} ({stats['cache_entries']} entries)  "
            f"avg elapsed: {stats['avg_elapsed_ms']}ms"
        )
        if stats["findings_by_kind"]:
            print(f"  findings by kind: {stats['findings_by_kind']}")
    return 0


def _cmd_repro(args: argparse.Namespace) -> int:
    import os
    import shlex
    import subprocess

    from invaris.contract import ContractError, load_contract, resolve_repo_python
    from invaris.evidence_db import DB_REL_PATH, EvidenceDB

    root = Path(args.repo).resolve()
    if not (root / DB_REL_PATH).is_file():
        print(f"error: no evidence database at {root / DB_REL_PATH}", file=sys.stderr)
        return 1
    with EvidenceDB(root) as db:
        row = db.get_finding(args.run_id, args.finding_id)
    if row is None:
        print(f"error: finding {args.finding_id} not found in {args.run_id}", file=sys.stderr)
        return 1

    # Enrich Gate 1 findings with minimal command & affected test nodeids from details artifact
    minimal_cmd = ""
    nodeids: list[str] = []
    if row["details_path"] and row["details_path"].endswith(".json"):
        dpath = root / row["details_path"]
        if dpath.is_file():
            try:
                details = json.loads(dpath.read_text(encoding="utf-8"))
                if isinstance(details, list):
                    for rec in details:
                        if rec.get("root_cause_hash") == row["root_cause_hash"]:
                            minimal_cmd = str(rec.get("minimal_command") or "")
                            nodeids = list(rec.get("nodeids") or [])
                            break
            except (OSError, json.JSONDecodeError):
                pass
    row["minimal_command"] = minimal_cmd
    if nodeids:
        row["nodeids"] = nodeids

    if args.exec:
        if not minimal_cmd:
            print("error: no executable minimal command recorded for this finding", file=sys.stderr)
            return 1
        argv = shlex.split(minimal_cmd)
        py_exe = sys.executable
        try:
            py_exe = resolve_repo_python(root, load_contract(root))
        except ContractError:
            pass
        if argv and Path(argv[0]).name.startswith("pytest"):
            argv = [py_exe, "-m", "pytest", *argv[1:]]
        env = dict(os.environ)
        py_paths = [str(root / "src")] if (root / "src").is_dir() else []
        py_paths.append(str(root))
        if env.get("PYTHONPATH"):
            py_paths.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(py_paths)
        proc = subprocess.run(argv, cwd=root, env=env, check=False)
        return int(proc.returncode)

    if args.json:
        print(json.dumps(row, indent=2))
    else:
        loc = f"{row['file_path']}:{row['line_no']}" if row["line_no"] else row["file_path"]
        print(f"[{row['finding_id']}] gate={row['gate']} kind={row['kind']} ({row['attribution']})")
        if loc:
            print(f"  location: {loc}")
        print(f"  summary:  {row['summary']}")
        if minimal_cmd:
            print(f"  command:  {minimal_cmd}")
        if nodeids:
            print(f"  affected: {len(nodeids)} test(s), e.g. {', '.join(nodeids[:3])}")
        if row["details_path"]:
            print(f"  artifact: {row['details_path']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="invaris",
        description=(
            "Invaris: portable, local-first behavioral verification gateway for coding agents "
            "(v1 Milestone 2)."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    # --- Commands ---
    p = sub.add_parser("init", help="initialize .invaris/contract.toml in a Python + Git repo")
    p.add_argument("--repo", default=".", help="repository root (default: current directory)")
    p.add_argument("--force", action="store_true", help="overwrite existing .invaris/contract.toml")
    p.add_argument("--no-tach", action="store_true", help="do not scaffold tach.toml")
    p.add_argument("--json", action="store_true", help="emit JSON output")
    p.set_defaults(func=_cmd_init)

    p = sub.add_parser("verify", help="run the fail-fast deterministic verification funnel")
    p.add_argument("--repo", default=".", help="repository root (default: current directory)")
    p.add_argument("--base-ref", default="HEAD", help="Git ref to diff against (default: HEAD)")
    p.add_argument(
        "--max-gate",
        type=int,
        choices=[0, 1, 2],
        default=1,
        help="highest verification gate to run (default: 1)",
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
        help="do not halt early on Gate 0 failure",
    )
    p.set_defaults(func=_cmd_verify)

    p = sub.add_parser("stats", help="show cumulative verification ROI telemetry")
    p.add_argument("--repo", default=".", help="repository root (default: current directory)")
    p.add_argument("--json", action="store_true", help="emit JSON output")
    p.set_defaults(func=_cmd_stats)

    p = sub.add_parser("repro", help="inspect or execute a recorded finding reproducer")
    p.add_argument("run_id")
    p.add_argument("finding_id")
    p.add_argument("--repo", default=".", help="repository root (default: current directory)")
    p.add_argument("--exec", action="store_true", help="execute the minimal reproducer command")
    p.add_argument("--json", action="store_true", help="emit JSON output")
    p.set_defaults(func=_cmd_repro)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
