"""Bounded read-only evidence queries over `.invaris/evidence.db` and run artifacts."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

from invaris.coverage_sqlite import _strip_dot_slash
from invaris.verdict import estimate_tokens

if TYPE_CHECKING:
    from invaris.evidence_db import EvidenceDB

VALID_QUERY_TYPES = (
    "list_runs",
    "finding_detail",
    "uncovered_lines",
    "mutant_diff",
    "raw_log_slice",
)

_MAX_QUERY_PATTERN_LEN = 256
_MAX_LOG_SCAN_LINE_CHARS = 4096
_REGEX_SCAN_BUDGET_S = 0.5
_NESTED_QUANTIFIER_RE = re.compile(r"(?:[+*?]|\{\d+,?\d*\})\s*\)?\s*(?:[+*?]|\{\d+)")


class EvidenceQueryError(ValueError):
    """Raised on invalid or unsafe read-only evidence queries."""


def safe_run_artifact(runs_dir: Path, run_id: str, artifact: str) -> Path:
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id:
        raise EvidenceQueryError(f"invalid run_id {run_id!r}")
    if not artifact or "/" in artifact or "\\" in artifact or ".." in artifact:
        raise EvidenceQueryError(f"invalid artifact name {artifact!r}")
    base = (runs_dir / run_id).resolve()
    target = (base / artifact).resolve()
    if not target.is_relative_to(base):
        raise EvidenceQueryError("artifact path escapes run directory")
    return target


def safe_details_path(repo_root: Path, runs_dir: Path, raw_details_path: str) -> Path | None:
    if not raw_details_path:
        return None
    runs_root = runs_dir.resolve()
    candidate = (repo_root / raw_details_path).resolve()
    if not candidate.is_relative_to(runs_root):
        raise EvidenceQueryError("finding details_path escapes `.invaris/runs/`")
    return candidate


def _query_list_runs(db: EvidenceDB, *, limit: int) -> dict:
    if db.read_only and "runs" not in db._existing_tables():
        return {"query_type": "list_runs", "count": 0, "runs": []}
    lim = max(1, min(int(limit), 50))
    run_cols = {str(r[1]) for r in db._conn.execute("PRAGMA table_info(runs)").fetchall()}
    skip_col = "tests_skipped" if "tests_skipped" in run_cols else "0 AS tests_skipped"
    rows = [
        dict(r)
        for r in db._conn.execute(
            f"""
            SELECT run_id, timestamp, base_sha, verdict, stopped_at_gate, elapsed_ms,
                   raw_bytes_suppressed, returned_tokens_est, cache_hits, {skip_col}
            FROM runs
            ORDER BY timestamp DESC, rowid DESC
            LIMIT ?
            """,
            (lim,),
        )
    ]
    return {"query_type": "list_runs", "count": len(rows), "runs": rows}


def _query_finding_detail(
    db: EvidenceDB,
    *,
    run_id: str,
    finding_id: str | None,
    capped_chars: int,
) -> dict:
    if not finding_id:
        raise EvidenceQueryError("finding_detail requires `finding_id`")
    row = db.get_finding(run_id, finding_id)
    if row is None:
        raise EvidenceQueryError(f"finding {finding_id!r} not found in run {run_id!r}")
    details_text = ""
    extra: dict = {}
    dpath = safe_details_path(db.repo_root, db.runs_dir, str(row["details_path"] or ""))
    if dpath is not None and dpath.is_file():
        raw = dpath.read_text(encoding="utf-8", errors="replace")
        if dpath.suffix == ".json":
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    for rec in parsed:
                        if isinstance(rec, dict) and (
                            rec.get("root_cause_hash") == row["root_cause_hash"]
                            or rec.get("finding_id") == finding_id
                        ):
                            extra = {}
                            for k, v in rec.items():
                                if k in ("longrepr_sample", "unified_diff"):
                                    continue
                                if isinstance(v, list) and len(v) > 10:
                                    extra[k] = v[:10]
                                    extra[f"{k}_total"] = len(v)
                                else:
                                    extra[k] = v
                            details_text = str(
                                rec.get("longrepr_sample")
                                or rec.get("unified_diff")
                                or json.dumps(rec, indent=2)
                            )
                            break
            except json.JSONDecodeError:
                details_text = raw
        if not details_text:
            details_text = raw
    return {
        "query_type": "finding_detail",
        "finding": row,
        "metadata": extra,
        "details": details_text[:capped_chars],
        "truncated": len(details_text) > capped_chars,
    }


def _query_uncovered_lines(db: EvidenceDB, *, run_id: str, file_path: str | None) -> dict:
    dc_path = safe_run_artifact(db.runs_dir, run_id, "gate1.diff_coverage.json")
    if not dc_path.is_file():
        return {
            "query_type": "uncovered_lines",
            "run_id": run_id,
            "files": [],
            "note": "no diff coverage artifact recorded for this run",
        }
    try:
        records = json.loads(dc_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise EvidenceQueryError(f"corrupt diff coverage artifact: {exc}") from exc
    if not isinstance(records, list):
        raise EvidenceQueryError("corrupt diff coverage artifact: expected JSON list")
    if file_path:
        norm = _strip_dot_slash(file_path)
        records = [r for r in records if isinstance(r, dict) and r.get("file") == norm]
    return {"query_type": "uncovered_lines", "run_id": run_id, "files": records}


def _query_mutant_diff(
    db: EvidenceDB,
    *,
    run_id: str,
    finding_id: str | None,
    mutant_id: str | None,
    capped_chars: int,
) -> dict:
    mpath = safe_run_artifact(db.runs_dir, run_id, "gate2.mutants.json")
    if not mpath.is_file():
        raise EvidenceQueryError(f"no Gate 2 mutant artifact for run {run_id!r}")
    try:
        records = json.loads(mpath.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise EvidenceQueryError(f"corrupt Gate 2 mutant artifact: {exc}") from exc
    if not isinstance(records, list):
        raise EvidenceQueryError("corrupt Gate 2 mutant artifact: expected JSON list")
    rc_hash = None
    if finding_id:
        row = db.get_finding(run_id, finding_id)
        if row is None:
            raise EvidenceQueryError(f"finding {finding_id!r} not found in run {run_id!r}")
        rc_hash = row["root_cause_hash"]
    matched = None
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if mutant_id and rec.get("mutant_id") == mutant_id:
            matched = rec
            break
        if finding_id and (
            rec.get("finding_id") == finding_id
            or (rc_hash and rec.get("root_cause_hash") == rc_hash)
        ):
            matched = rec
            break
    if matched is None:
        raise EvidenceQueryError(
            f"no matching mutant for finding_id={finding_id!r}, mutant_id={mutant_id!r}"
        )
    diff_text = str(matched.get("unified_diff") or "")
    raw_impacted = list(matched.get("impacted_tests") or [])
    return {
        "query_type": "mutant_diff",
        "run_id": run_id,
        "finding_id": finding_id or matched.get("finding_id", ""),
        "mutant_id": matched.get("mutant_id", ""),
        "file_path": matched.get("file_path", ""),
        "line_no": matched.get("line_no"),
        "operator": matched.get("operator", ""),
        "status": matched.get("status", ""),
        "original_snippet": matched.get("original_snippet", ""),
        "mutated_snippet": matched.get("mutated_snippet", ""),
        "impacted_tests_total": len(raw_impacted),
        "impacted_tests": raw_impacted[:10],
        "unified_diff": diff_text[:capped_chars],
        "truncated": len(diff_text) > capped_chars,
    }


def _query_raw_log_slice(
    db: EvidenceDB,
    *,
    run_id: str,
    artifact: str | None,
    start_line: int,
    end_line: int,
    pattern: str | None,
    capped_chars: int,
) -> dict:
    if not artifact:
        raise EvidenceQueryError("raw_log_slice requires `artifact` (e.g. 'gate1.pytest.log')")
    art_path = safe_run_artifact(db.runs_dir, run_id, artifact)
    if not art_path.is_file():
        avail = (
            sorted(p.name for p in (db.runs_dir / run_id).iterdir() if p.is_file())
            if (db.runs_dir / run_id).is_dir()
            else []
        )
        raise EvidenceQueryError(
            f"artifact {artifact!r} not found in {run_id!r}; available: {avail}"
        )
    all_lines = art_path.read_text(encoding="utf-8", errors="replace").splitlines()
    total_lines = len(all_lines)
    if pattern:
        if len(pattern) > _MAX_QUERY_PATTERN_LEN:
            raise EvidenceQueryError(
                f"regex pattern exceeds maximum length ({_MAX_QUERY_PATTERN_LEN} chars)"
            )
        if _NESTED_QUANTIFIER_RE.search(pattern):
            raise EvidenceQueryError("regex pattern rejected: nested quantifiers are unsafe")
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            raise EvidenceQueryError(f"invalid regex pattern: {exc}") from exc
        selected: list[str] = []
        deadline = time.monotonic() + _REGEX_SCAN_BUDGET_S
        for idx, ln in enumerate(all_lines, start=1):
            if (idx & 63) == 0 and time.monotonic() > deadline:
                raise EvidenceQueryError("regex search exceeded time budget")
            if rx.search(ln[:_MAX_LOG_SCAN_LINE_CHARS]):
                selected.append(f"{idx}: {ln}")
                if len(selected) >= 200:
                    break
    else:
        s = max(1, int(start_line))
        e = min(total_lines, max(s, min(int(end_line), s + 199)))
        selected = [f"{idx}: {all_lines[idx - 1]}" for idx in range(s, e + 1)]
    joined = "\n".join(selected)
    return {
        "query_type": "raw_log_slice",
        "run_id": run_id,
        "artifact": artifact,
        "total_lines": total_lines,
        "returned_lines": len(selected),
        "content": joined[:capped_chars],
        "truncated": len(joined) > capped_chars,
    }


def execute_query(
    db: EvidenceDB,
    query_type: str,
    *,
    run_id: str | None = None,
    finding_id: str | None = None,
    mutant_id: str | None = None,
    file_path: str | None = None,
    artifact: str | None = None,
    start_line: int = 1,
    end_line: int = 80,
    pattern: str | None = None,
    limit: int = 10,
    max_chars: int = 2000,
) -> dict:
    if query_type not in VALID_QUERY_TYPES:
        raise EvidenceQueryError(
            f"unknown query_type {query_type!r}; expected one of {VALID_QUERY_TYPES}"
        )
    capped_chars = max(100, min(int(max_chars), 8000))
    if query_type == "list_runs":
        return _query_list_runs(db, limit=limit)
    if not run_id:
        raise EvidenceQueryError(f"query_type {query_type!r} requires `run_id`")
    if query_type == "finding_detail":
        return _query_finding_detail(
            db, run_id=run_id, finding_id=finding_id, capped_chars=capped_chars
        )
    if query_type == "uncovered_lines":
        return _query_uncovered_lines(db, run_id=run_id, file_path=file_path)
    if query_type == "mutant_diff":
        return _query_mutant_diff(
            db,
            run_id=run_id,
            finding_id=finding_id,
            mutant_id=mutant_id,
            capped_chars=capped_chars,
        )
    return _query_raw_log_slice(
        db,
        run_id=run_id,
        artifact=artifact,
        start_line=start_line,
        end_line=end_line,
        pattern=pattern,
        capped_chars=capped_chars,
    )


def query_evidence(
    repo_root: Path,
    query_type: str,
    *,
    tool_name: str = "query_evidence",
    run_id: str | None = None,
    finding_id: str | None = None,
    mutant_id: str | None = None,
    file_path: str | None = None,
    artifact: str | None = None,
    start_line: int = 1,
    end_line: int = 80,
    pattern: str | None = None,
    limit: int = 10,
    max_chars: int = 2000,
    record_telemetry: bool = True,
) -> dict:
    """Read-only entrypoint for CLI (`invaris query`) and MCP (`query_evidence`), with logging."""
    from invaris.evidence_db import DB_REL_PATH, EvidenceDB, EvidenceDBError

    root = repo_root.resolve()
    db_path = root / DB_REL_PATH
    if not db_path.is_file():
        if query_type == "list_runs":
            return {"query_type": "list_runs", "count": 0, "runs": []}
        raise EvidenceQueryError(f"no evidence database at {db_path}")
    t0 = time.monotonic()
    has_follow_up_table = False
    try:
        with EvidenceDB(root, read_only=True) as db:
            has_follow_up_table = "follow_up_events" in db._existing_tables()
            result = execute_query(
                db,
                query_type,
                run_id=run_id,
                finding_id=finding_id,
                mutant_id=mutant_id,
                file_path=file_path,
                artifact=artifact,
                start_line=start_line,
                end_line=end_line,
                pattern=pattern,
                limit=limit,
                max_chars=max_chars,
            )
    except EvidenceDBError as exc:
        raise EvidenceQueryError(str(exc)) from exc
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if record_telemetry and has_follow_up_table:
        toks = estimate_tokens(json.dumps(result, separators=(",", ":")))
        try:
            with EvidenceDB(root) as wdb:
                wdb.record_follow_up(
                    run_id=str(run_id or ""),
                    tool_name=tool_name,
                    query_type=query_type,
                    returned_tokens_est=toks,
                    elapsed_ms=elapsed_ms,
                )
        except EvidenceDBError:
            pass
    return result
