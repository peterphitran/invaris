"""Core `EvidenceDB` SQLite connection facade and read-only repo stats loader."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from invaris.evidence.caches import EvidenceCacheMixin
from invaris.evidence.runs import EvidenceRunsMixin, empty_stats
from invaris.evidence.schema import (
    DB_REL_PATH,
    RUNS_REL_DIR,
    SQLITE_BUSY_TIMEOUT_MS,
    SQLITE_TIMEOUT_S,
    EvidenceDBError,
    EvidenceQueryError,
    existing_tables,
    has_column,
    migrate_schema,
)


class EvidenceDB(EvidenceCacheMixin, EvidenceRunsMixin):
    """SQLite-backed local evidence and edit-loop cache stored under `.invaris/evidence.db`."""

    def __init__(self, repo_root: Path, *, read_only: bool = False) -> None:
        self.repo_root = repo_root.resolve()
        self.invaris_dir = self.repo_root / ".invaris"
        self.db_path = self.repo_root / DB_REL_PATH
        self.runs_dir = self.repo_root / RUNS_REL_DIR
        self.read_only = read_only

        if read_only:
            try:
                ro_uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
                self._conn = sqlite3.connect(ro_uri, uri=True, timeout=SQLITE_TIMEOUT_S)
                self._conn.row_factory = sqlite3.Row
                self._conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
                self._conn.execute("PRAGMA query_only=ON")
                self._conn.execute("PRAGMA temp_store=MEMORY")
                self._conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            except (OSError, sqlite3.Error) as exc:
                self._safe_close()
                raise EvidenceDBError(f"cannot open evidence DB read-only: {exc}") from exc
            return

        self.invaris_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self.db_path, timeout=SQLITE_TIMEOUT_S)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            migrate_schema(self._conn)
        except sqlite3.Error as exc:
            self._safe_close()
            raise EvidenceDBError(f"evidence DB error at {self.db_path}: {exc}") from exc

    def _safe_close(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _existing_tables(self) -> set[str]:
        return existing_tables(self._conn)

    def _has_column(self, table: str, column: str) -> bool:
        return has_column(self._conn, table, column)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> EvidenceDB:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def run_dir(self, run_id: str) -> Path:
        d = self.runs_dir / run_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def write_artifact(self, run_id: str, filename: str, content: str) -> tuple[str, int]:
        """Persist raw artifact text under `.invaris/runs/<run_id>/`; return (rel_path, bytes)."""
        path = self.run_dir(run_id) / filename
        raw = content.encode("utf-8", "replace")
        path.write_bytes(raw)
        rel = path.relative_to(self.repo_root).as_posix()
        return rel, len(raw)


def load_repo_stats(repo_root: Path) -> tuple[dict, bool]:
    """Load ROI stats for `repo_root`, returning `(stats, has_db)` without writing to disk."""
    root = repo_root.resolve()
    db_path = root / DB_REL_PATH
    if not db_path.is_file():
        return empty_stats(db_path), False
    try:
        with EvidenceDB(root, read_only=True) as db:
            if "runs" not in db._existing_tables():
                return empty_stats(db_path), False
            return db.get_stats(), True
    except EvidenceDBError as exc:
        raise EvidenceQueryError(str(exc)) from exc
