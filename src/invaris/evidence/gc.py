"""Idempotent retention, cache pruning, and space reclamation for `.invaris/evidence.db`."""

from __future__ import annotations

import os
import shutil
import sqlite3
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

from invaris.evidence.schema import (
    DB_REL_PATH,
    RUNS_REL_DIR,
    SQLITE_IN_CHUNK,
    EvidenceDBError,
    existing_tables,
    has_column,
)
from invaris.evidence.store import EvidenceDB
from invaris.verdict import PASS

DEFAULT_MAX_RUNS = 200
DEFAULT_MAX_AGE_DAYS = 30.0
DEFAULT_ORPHAN_GRACE_S = 3600.0
FINAL_GATE = 2
MAX_SIZE_PASSES = 8
ROW_OVERHEAD_BYTES = 24
RUN_ROW_BYTES = 200
FOLLOW_UP_ROW_BYTES = 64

CACHE_TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "check_cache": (
        "check_key",
        "closure_hash",
        "tool_version",
        "status",
        "summary_json",
        "artifact_path",
        "coverage_json",
    ),
    "base_probe_cache": (
        "base_sha",
        "changed_test_files_hash",
        "target_nodeids_hash",
        "status",
        "summary_json",
        "artifact_path",
    ),
    "head_static_cache": ("base_sha", "check_name", "tool_version", "cmd_hash", "counts_json"),
    "tool_version_cache": ("binary_sig", "version"),
    "head_nodeids_cache": ("collect_key", "tool_version", "nodeids_json"),
    "mutant_cache": (
        "prod_rel_path",
        "prod_file_hash",
        "mutant_fingerprint",
        "mutator_version",
        "pytest_flags_hash",
        "killing_test_file",
        "killing_nodeid",
        "killing_file_closure_hash",
        "non_test_deps_hash",
        "module_preamble_hash",
        "killing_nodeid_ast_hash",
    ),
}
ARTIFACT_CACHE_TABLES = frozenset({"check_cache", "base_probe_cache"})


@dataclass(frozen=True)
class _Run:
    run_id: str
    timestamp: str
    verdict: str
    max_gate: int
    db_bytes: int


@dataclass(frozen=True)
class _CacheRow:
    table: str
    rowid: int
    created_at: str
    size: int
    run_dir: str | None


@dataclass
class _Plan:
    runs: list[_Run] = field(default_factory=list)
    cache_rows: dict[tuple[str, int], _CacheRow] = field(default_factory=dict)
    run_dirs: list[Path] = field(default_factory=list)
    orphan_dirs: list[Path] = field(default_factory=list)
    orphans_in_grace: int = 0
    protected: list[str] = field(default_factory=list)
    kept_runs: int = 0
    est_db_bytes: int = 0

    @property
    def empty(self) -> bool:
        return not (self.runs or self.cache_rows or self.run_dirs or self.orphan_dirs)


def _db_bytes(db_path: Path) -> int:
    total = 0
    for suffix in ("", "-wal"):
        try:
            total += (db_path.parent / (db_path.name + suffix)).stat().st_size
        except OSError:
            continue
    return total


def _dir_bytes(path: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
    return total


def _artifact_run_dir(artifact_path: object) -> str | None:
    if not isinstance(artifact_path, str) or not artifact_path:
        return None
    parts = PurePosixPath(artifact_path.replace("\\", "/")).parts
    for i in range(len(parts) - 2):
        if parts[i] == RUNS_REL_DIR.parts[0] and parts[i + 1] == RUNS_REL_DIR.parts[1]:
            return parts[i + 2]
    return None


def _safe_run_dir(runs_dir: Path, run_id: str) -> Path | None:
    if not run_id or run_id in (".", "..") or Path(run_id).name != run_id:
        return None
    candidate = runs_dir / run_id
    if candidate.is_symlink() or not candidate.is_dir():
        return None
    return candidate


def _cutoff_iso(max_age_days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=max_age_days)).isoformat(timespec="seconds")


def _chunks(items: list, size: int = SQLITE_IN_CHUNK) -> Iterable[list]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _load_runs(conn: sqlite3.Connection) -> list[_Run]:
    if "runs" not in existing_tables(conn):
        return []
    gate_col = "max_gate" if has_column(conn, "runs", "max_gate") else "stopped_at_gate"
    finding_bytes: dict[str, int] = {}
    if "findings" in existing_tables(conn):
        for row in conn.execute(
            "SELECT run_id, COUNT(*) AS n, "
            "COALESCE(SUM(length(summary) + length(repro_cmd) + length(details_path)), 0) AS b "
            "FROM findings GROUP BY run_id"
        ):
            finding_bytes[str(row[0])] = int(row[1]) * ROW_OVERHEAD_BYTES + int(row[2])
    follow_ups: dict[str, int] = {}
    if "follow_up_events" in existing_tables(conn):
        for row in conn.execute("SELECT run_id, COUNT(*) FROM follow_up_events GROUP BY run_id"):
            follow_ups[str(row[0])] = int(row[1]) * FOLLOW_UP_ROW_BYTES
    rows = conn.execute(
        f"SELECT run_id, timestamp, verdict, {gate_col} FROM runs "
        "ORDER BY timestamp DESC, rowid DESC"
    ).fetchall()
    return [
        _Run(
            run_id=str(r[0]),
            timestamp=str(r[1]),
            verdict=str(r[2]),
            max_gate=int(r[3]),
            db_bytes=RUN_ROW_BYTES + finding_bytes.get(str(r[0]), 0) + follow_ups.get(str(r[0]), 0),
        )
        for r in rows
    ]


def _protected_ids(runs: list[_Run]) -> list[str]:
    protected: list[str] = []
    candidates = [
        runs[:1],
        [r for r in runs if r.verdict == PASS][:1],
        [r for r in runs if r.verdict == PASS and r.max_gate >= FINAL_GATE][:1],
    ]
    for group in candidates:
        for r in group:
            if r.run_id not in protected:
                protected.append(r.run_id)
    return protected


def _load_cache_rows(conn: sqlite3.Connection) -> list[_CacheRow]:
    tables = existing_tables(conn)
    out: list[_CacheRow] = []
    for table, cols in CACHE_TABLE_COLUMNS.items():
        if table not in tables:
            continue
        size_expr = " + ".join(f"COALESCE(length({c}), 0)" for c in cols)
        art_expr = "artifact_path" if table in ARTIFACT_CACHE_TABLES else "NULL"
        for row in conn.execute(
            f"SELECT rowid, created_at, {size_expr} + {ROW_OVERHEAD_BYTES}, {art_expr} FROM {table}"
        ):
            out.append(
                _CacheRow(
                    table=table,
                    rowid=int(row[0]),
                    created_at=str(row[1]),
                    size=int(row[2]),
                    run_dir=_artifact_run_dir(row[3]),
                )
            )
    return out


def _freelist_bytes(conn: sqlite3.Connection) -> int:
    free = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    page = int(conn.execute("PRAGMA page_size").fetchone()[0])
    return free * page


def _build_plan(
    conn: sqlite3.Connection,
    runs_dir: Path,
    *,
    max_runs: int,
    max_age_days: float,
    max_db_bytes: int | None,
    size_bytes: int,
    pressure: float,
    orphan_grace_s: float,
) -> _Plan:
    runs = _load_runs(conn)
    cache_rows = _load_cache_rows(conn)
    cutoff = _cutoff_iso(max_age_days)
    plan = _Plan()
    plan.protected = _protected_ids(runs)
    protected = set(plan.protected)

    rows_by_dir: dict[str, list[_CacheRow]] = defaultdict(list)
    for crow in cache_rows:
        if crow.run_dir is not None:
            rows_by_dir[crow.run_dir].append(crow)

    evicted: dict[str, _Run] = {}
    estimate = 0

    def add_cache(crow: _CacheRow) -> None:
        nonlocal estimate
        key = (crow.table, crow.rowid)
        if key not in plan.cache_rows:
            plan.cache_rows[key] = crow
            estimate += crow.size

    def add_run(run: _Run) -> None:
        nonlocal estimate
        if run.run_id in evicted:
            return
        evicted[run.run_id] = run
        estimate += run.db_bytes
        for crow in rows_by_dir.get(run.run_id, ()):
            add_cache(crow)

    for idx, run in enumerate(runs):
        if run.run_id not in protected and (idx >= max_runs or run.timestamp < cutoff):
            add_run(run)
    for crow in cache_rows:
        if crow.created_at < cutoff:
            add_cache(crow)

    if max_db_bytes is not None:
        need = (size_bytes - _freelist_bytes(conn) - max_db_bytes) * pressure
        for crow in sorted(cache_rows, key=lambda c: c.created_at):
            if need <= estimate:
                break
            add_cache(crow)
        for run in reversed(runs):
            if need <= estimate:
                break
            if run.run_id not in protected:
                add_run(run)

    plan.runs = [r for r in runs if r.run_id in evicted]
    plan.kept_runs = len(runs) - len(plan.runs)
    for run in plan.runs:
        run_dir = _safe_run_dir(runs_dir, run.run_id)
        if run_dir is not None:
            plan.run_dirs.append(run_dir)

    surviving = {r.run_id for r in runs} - set(evicted)
    now = time.time()
    if runs_dir.is_dir():
        with os.scandir(runs_dir) as it:
            for entry in sorted(it, key=lambda e: e.name):
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if entry.name in surviving or entry.name in evicted:
                    continue
                try:
                    age_s = now - entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                if age_s < orphan_grace_s:
                    plan.orphans_in_grace += 1
                    continue
                plan.orphan_dirs.append(Path(entry.path))
                for crow in rows_by_dir.get(entry.name, ()):
                    add_cache(crow)
    plan.est_db_bytes = estimate
    return plan


def _apply_db(conn: sqlite3.Connection, plan: _Plan) -> None:
    run_ids = [r.run_id for r in plan.runs]
    tables = existing_tables(conn)
    with conn:
        for chunk in _chunks(run_ids):
            marks = ",".join("?" for _ in chunk)
            if "findings" in tables:
                conn.execute(f"DELETE FROM findings WHERE run_id IN ({marks})", chunk)
            if "follow_up_events" in tables:
                conn.execute(f"DELETE FROM follow_up_events WHERE run_id IN ({marks})", chunk)
            conn.execute(f"DELETE FROM runs WHERE run_id IN ({marks})", chunk)
        by_table: dict[str, list[int]] = defaultdict(list)
        for table, rowid in plan.cache_rows:
            by_table[table].append(rowid)
        for table, rowids in by_table.items():
            for chunk in _chunks(rowids):
                marks = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM {table} WHERE rowid IN ({marks})", chunk)


def _remove_dirs(dirs: list[Path]) -> tuple[int, int]:
    removed = 0
    freed = 0
    for path in dirs:
        size = _dir_bytes(path)
        try:
            shutil.rmtree(path)
        except OSError:
            continue
        removed += 1
        freed += size
    return removed, freed


def _reclaim(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        conn.execute("PRAGMA optimize").fetchall()
    except sqlite3.Error:
        return False
    return True


def _validate(max_runs: int, max_age_days: float, max_db_mb: float | None) -> None:
    if max_runs < 0:
        raise ValueError("`max_runs` must be >= 0")
    if max_age_days < 0:
        raise ValueError("`max_age_days` must be >= 0")
    if max_db_mb is not None and max_db_mb < 0:
        raise ValueError("`max_db_mb` must be >= 0")


def gc_evidence(
    repo_root: Path,
    *,
    dry_run: bool = False,
    max_runs: int | None = None,
    max_age_days: float | None = None,
    max_db_mb: float | None = None,
    orphan_grace_s: float = DEFAULT_ORPHAN_GRACE_S,
) -> dict:
    """Evict old runs and stale caches; reclaim disk space unless `dry_run`.

    The newest run, the newest `PASS` run, and the newest `PASS` run through Gate 2 are never
    evicted. A `dry_run` opens the database read-only and touches nothing on disk.
    """
    runs_cap = DEFAULT_MAX_RUNS if max_runs is None else max_runs
    age_cap = DEFAULT_MAX_AGE_DAYS if max_age_days is None else max_age_days
    _validate(runs_cap, age_cap, max_db_mb)
    max_db_bytes = None if max_db_mb is None else int(max_db_mb * 1024 * 1024)

    root = repo_root.resolve()
    db_path = root / DB_REL_PATH
    report: dict = {
        "dry_run": dry_run,
        "runs_deleted": 0,
        "runs_kept": 0,
        "orphan_dirs_deleted": 0,
        "orphan_dirs_in_grace": 0,
        "cache_rows_deleted": 0,
        "cache_rows_by_table": {},
        "bytes_reclaimed_runs": 0,
        "db_bytes_before": 0,
        "db_bytes_after": 0,
        "estimated_db_bytes_reclaimed": 0,
        "vacuumed": False,
        "protected_run_ids": [],
        "limits": {
            "max_runs": runs_cap,
            "max_age_days": age_cap,
            "max_db_mb": max_db_mb,
        },
    }
    if not db_path.is_file():
        return report

    try:
        with EvidenceDB(root, read_only=dry_run) as db:
            conn = db._conn
            report["db_bytes_before"] = _db_bytes(db_path)
            by_table: dict[str, int] = defaultdict(int)
            if not dry_run:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            size_bytes = _db_bytes(db_path)
            for attempt in range(MAX_SIZE_PASSES):
                plan = _build_plan(
                    conn,
                    db.runs_dir,
                    max_runs=runs_cap,
                    max_age_days=age_cap,
                    max_db_bytes=max_db_bytes,
                    size_bytes=size_bytes,
                    pressure=1.5**attempt,
                    orphan_grace_s=orphan_grace_s,
                )
                if attempt > 0 and plan.empty:
                    break
                report["protected_run_ids"] = plan.protected
                report["orphan_dirs_in_grace"] = plan.orphans_in_grace
                report["runs_kept"] = plan.kept_runs
                report["runs_deleted"] += len(plan.runs)
                report["cache_rows_deleted"] += len(plan.cache_rows)
                for table, _rowid in plan.cache_rows:
                    by_table[table] += 1
                if dry_run:
                    report["orphan_dirs_deleted"] = len(plan.orphan_dirs)
                    report["bytes_reclaimed_runs"] = sum(
                        _dir_bytes(p) for p in [*plan.run_dirs, *plan.orphan_dirs]
                    )
                    report["estimated_db_bytes_reclaimed"] = plan.est_db_bytes + _freelist_bytes(
                        conn
                    )
                    report["db_bytes_after"] = report["db_bytes_before"]
                    break
                _apply_db(conn, plan)
                _, freed_runs = _remove_dirs(plan.run_dirs)
                orphans_removed, freed_orphans = _remove_dirs(plan.orphan_dirs)
                report["orphan_dirs_deleted"] += orphans_removed
                report["bytes_reclaimed_runs"] += freed_runs + freed_orphans
                report["vacuumed"] = _reclaim(conn)
                size_bytes = _db_bytes(db_path)
                report["db_bytes_after"] = size_bytes
                if max_db_bytes is None or size_bytes <= max_db_bytes:
                    break
            report["cache_rows_by_table"] = dict(sorted(by_table.items()))
    except sqlite3.Error as exc:
        raise EvidenceDBError(f"evidence DB error at {db_path}: {exc}") from exc
    return report
