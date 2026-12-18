"""v1.4 storage bounds (`invaris gc`) and hard Stop-hook gate (`invaris status --require-final`)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from _helpers import run_cli_json as _run_cli_json
from invaris.cli import main as cli_main
from invaris.contract import init_repo
from invaris.evidence.schema import DB_REL_PATH, SCHEMA_VERSION
from invaris.evidence.store import EvidenceDB
from invaris.evidence_query import query_evidence
from invaris.harness_sync import (
    ALL_TARGETS,
    CLAUDE_STOP_CMD,
    CURSOR_HOOKS_REL,
    CURSOR_RULE_REL,
    CURSOR_STOP_SCRIPT_REL,
    MANAGED_MARKER,
    OPENCODE_MARKER,
    OPENCODE_PLUGIN_REL,
    STOP_GATE_CMD,
    SyncError,
    render_cursor_stop_script,
    resolve_targets,
    sync_harnesses,
)
from invaris.snapshot import capture_snapshot
from test_v1_gate2_sync_mcp import _make_high_risk_repo

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
CACHE_TABLES = (
    "check_cache",
    "base_probe_cache",
    "head_static_cache",
    "tool_version_cache",
    "head_nodeids_cache",
    "mutant_cache",
)


def _iso(delta: timedelta) -> str:
    return (datetime.now(UTC) - delta).isoformat(timespec="seconds")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_state(root: Path) -> dict[str, tuple[str, int]]:
    out: dict[str, tuple[str, int]] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        out[rel] = (_sha(p), p.stat().st_mtime_ns) if p.is_file() else ("dir", 0)
    return out


def _simple_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = _init_git_repo(tmp_path, name)
    (repo / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def _record(
    repo: Path,
    run_id: str,
    *,
    verdict: str = "PASS",
    max_gate: int = 2,
    age: timedelta = timedelta(0),
    candidate_hash: str | None = None,
    base_sha: str = "b" * 40,
    dir_bytes: int = 64,
) -> None:
    with EvidenceDB(repo) as db:
        db.record_run(
            run_id=run_id,
            base_sha=base_sha,
            candidate_hash=candidate_hash or f"sha256:{run_id}",
            verdict=verdict,
            stopped_at_gate=max_gate,
            max_gate=max_gate,
            elapsed_ms=10,
            raw_bytes_suppressed=0,
            returned_tokens_est=1,
            cache_hits=0,
        )
        db._conn.execute("UPDATE runs SET timestamp = ? WHERE run_id = ?", (_iso(age), run_id))
        db._conn.commit()
        (db.run_dir(run_id) / "verdict.json").write_bytes(b"x" * dir_bytes)


def _cache_row(
    repo: Path,
    key: str,
    *,
    age: timedelta = timedelta(0),
    artifact_run: str | None = None,
    blob: int = 16,
) -> None:
    art = f".invaris/runs/{artifact_run}/raw.txt" if artifact_run else ""
    with EvidenceDB(repo) as db:
        db._conn.execute(
            "INSERT INTO check_cache (check_key, closure_hash, tool_version, status, "
            "summary_json, artifact_path, created_at) VALUES (?, 'c', 'v', 'pass', ?, ?, ?)",
            (key, "y" * blob, art, _iso(age)),
        )
        db._conn.commit()


def _all_cache_rows(repo: Path, tag: str, age: timedelta) -> None:
    created = _iso(age)
    with EvidenceDB(repo) as db:
        c = db._conn
        c.execute(
            "INSERT INTO base_probe_cache VALUES (?, 'h', 'n', 'pass', '{}', '', ?)",
            (tag, created),
        )
        c.execute(
            "INSERT INTO head_static_cache VALUES (?, 'ruff', 'v', 'cmd', '{}', ?)",
            (tag, created),
        )
        c.execute("INSERT INTO tool_version_cache VALUES (?, '1.0', ?)", (tag, created))
        c.execute("INSERT INTO head_nodeids_cache VALUES (?, 'v', '[]', ?)", (tag, created))
        c.execute(
            "INSERT INTO mutant_cache (prod_rel_path, prod_file_hash, mutant_fingerprint, "
            "mutator_version, pytest_flags_hash, killing_test_file, "
            "killing_file_closure_hash, non_test_deps_hash, created_at) "
            "VALUES (?, 'h', 'f', 'm', 'p', 't', 'c', 'n', ?)",
            (tag, created),
        )
        c.commit()


def _count(repo: Path, table: str) -> int:
    with sqlite3.connect(repo / DB_REL_PATH) as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _run_ids(repo: Path) -> set[str]:
    with sqlite3.connect(repo / DB_REL_PATH) as conn:
        return {str(r[0]) for r in conn.execute("SELECT run_id FROM runs")}


def _gc(
    repo: Path, capsys: pytest.CaptureFixture[str], *flags: str, grace: str = "0"
) -> tuple[int, dict]:
    return _run_cli_json(
        ["gc", "--repo", str(repo), "--json", "--orphan-grace-seconds", grace, *flags], capsys
    )


def _status(repo: Path, capsys: pytest.CaptureFixture[str], *flags: str) -> tuple[int, dict, str]:
    rc = cli_main(["status", "--repo", str(repo), "--json", *flags])
    cap = capsys.readouterr()
    return rc, json.loads(cap.out), cap.err


def _seed_gc_repo(tmp_path: Path) -> Path:
    repo = _simple_repo(tmp_path)
    _record(repo, "r1", max_gate=2, age=5 * HOUR)
    _record(repo, "r2", verdict="FAIL", max_gate=2, age=4 * HOUR, dir_bytes=500)
    _record(repo, "r3", max_gate=1, age=3 * HOUR)
    _record(repo, "r4", verdict="FAIL", max_gate=1, age=2 * HOUR, dir_bytes=300)
    _record(repo, "r5", verdict="FAIL", max_gate=1, age=HOUR)
    with EvidenceDB(repo) as db:
        for rid in ("r2", "r4"):
            db._conn.execute(
                "INSERT INTO findings VALUES "
                "('f_01', ?, 1, 'k', 'a', 'f.py', 1, 'h', 's', 'r', '')",
                (rid,),
            )
        db._conn.commit()
    _cache_row(repo, "keep-r1", artifact_run="r1", blob=4_000)
    _cache_row(repo, "drop-r2", artifact_run="r2", blob=600_000)
    _cache_row(repo, "drop-r4", artifact_run="r4", blob=600_000)
    _cache_row(repo, "no-artifact", blob=8)
    ghost = repo / ".invaris" / "runs" / "ghost"
    ghost.mkdir()
    (ghost / "left.txt").write_bytes(b"z" * 123)
    old = time.time() - 7200
    os.utime(ghost, (old, old))
    return repo


def test_gc_dry_run_mutates_nothing_and_matches_real_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _seed_gc_repo(tmp_path)
    before_db = _sha(repo / DB_REL_PATH)
    before_tree = _tree_state(repo / ".invaris" / "runs")

    rc, dry = _gc(repo, capsys, "--dry-run", "--max-runs", "1")
    assert rc == 0
    assert dry["dry_run"] is True
    assert dry["runs_deleted"] == 2
    assert dry["runs_kept"] == 3
    assert dry["orphan_dirs_deleted"] == 1
    assert dry["cache_rows_deleted"] == 2
    assert dry["bytes_reclaimed_runs"] == 500 + 300 + 123
    assert dry["db_bytes_after"] == dry["db_bytes_before"]
    assert _sha(repo / DB_REL_PATH) == before_db
    assert _tree_state(repo / ".invaris" / "runs") == before_tree
    assert _run_ids(repo) == {"r1", "r2", "r3", "r4", "r5"}

    rc, real = _gc(repo, capsys, "--max-runs", "1")
    assert rc == 0 and real["dry_run"] is False
    for key in ("runs_deleted", "runs_kept", "orphan_dirs_deleted", "cache_rows_deleted"):
        assert real[key] == dry[key]
    assert real["bytes_reclaimed_runs"] == dry["bytes_reclaimed_runs"]


def test_gc_max_runs_protects_latest_pass_and_gate2_pass_and_reclaims_space(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _seed_gc_repo(tmp_path)
    runs_dir = repo / ".invaris" / "runs"
    size_before = (repo / DB_REL_PATH).stat().st_size

    rc, res = _gc(repo, capsys, "--max-runs", "1")
    assert rc == 0
    assert set(res["protected_run_ids"]) == {"r5", "r3", "r1"}
    assert _run_ids(repo) == {"r1", "r3", "r5"}
    assert {p.name for p in runs_dir.iterdir()} == {"r1", "r3", "r5"}
    assert _count(repo, "findings") == 0
    assert _count(repo, "check_cache") == 2
    assert res["cache_rows_by_table"] == {"check_cache": 2}
    assert res["vacuumed"] is True
    assert res["db_bytes_after"] < res["db_bytes_before"]
    assert (repo / DB_REL_PATH).stat().st_size < size_before
    wal = repo / ".invaris" / "evidence.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0

    listed = query_evidence(repo, "list_runs", record_telemetry=False)
    assert {r["run_id"] for r in listed["runs"]} == {"r1", "r3", "r5"}

    rc2, again = _gc(repo, capsys, "--max-runs", "1")
    assert rc2 == 0
    assert again["runs_deleted"] == 0
    assert again["orphan_dirs_deleted"] == 0
    assert again["cache_rows_deleted"] == 0
    assert again["bytes_reclaimed_runs"] == 0
    assert again["runs_kept"] == 3


def test_gc_orphan_grace_spares_fresh_directories(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _simple_repo(tmp_path)
    _record(repo, "r1")
    fresh = repo / ".invaris" / "runs" / "in_flight"
    fresh.mkdir()
    (fresh / "a.txt").write_text("partial", encoding="utf-8")
    rc, res = _gc(repo, capsys, grace="3600")
    assert rc == 0
    assert res["orphan_dirs_deleted"] == 0 and res["orphan_dirs_in_grace"] == 1
    assert fresh.is_dir()
    rc, res = _gc(repo, capsys, grace="0")
    assert res["orphan_dirs_deleted"] == 1
    assert not fresh.exists()


def test_gc_max_age_days_prunes_old_runs_and_stale_cache_rows_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _simple_repo(tmp_path)
    _record(repo, "old_pass_g2", max_gate=2, age=90 * DAY)
    _record(repo, "old_fail", verdict="FAIL", max_gate=1, age=80 * DAY)
    _record(repo, "mid_fail", verdict="FAIL", max_gate=1, age=20 * DAY)
    _record(repo, "new_pass", max_gate=1, age=HOUR)
    _cache_row(repo, "stale", age=60 * DAY)
    _cache_row(repo, "fresh", age=DAY)
    _all_cache_rows(repo, "stale", 60 * DAY)
    _all_cache_rows(repo, "fresh", DAY)

    rc, res = _gc(repo, capsys, "--max-age-days", "30")
    assert rc == 0
    assert _run_ids(repo) == {"old_pass_g2", "mid_fail", "new_pass"}
    assert res["runs_deleted"] == 1
    assert res["cache_rows_deleted"] == 6
    assert res["cache_rows_by_table"] == dict.fromkeys(sorted(CACHE_TABLES), 1)
    for table in CACHE_TABLES:
        assert _count(repo, table) == 1
    assert not (repo / ".invaris" / "runs" / "old_fail").exists()
    assert (repo / ".invaris" / "runs" / "old_pass_g2").is_dir()

    rc, res2 = _gc(repo, capsys, "--max-age-days", "30")
    assert res2["runs_deleted"] == 0 and res2["cache_rows_deleted"] == 0


def test_gc_max_db_mb_drops_oldest_caches_first_then_unprotected_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _simple_repo(tmp_path)
    _record(repo, "r1", max_gate=2, age=4 * HOUR)
    _record(repo, "r2", verdict="FAIL", max_gate=1, age=3 * HOUR)
    _record(repo, "r3", verdict="FAIL", max_gate=1, age=2 * HOUR)
    for i in range(8):
        _cache_row(repo, f"big-{i}", age=(10 - i) * HOUR, blob=500_000)
    size_before = (repo / DB_REL_PATH).stat().st_size
    assert size_before > 3_500_000

    rc, dry = _gc(repo, capsys, "--dry-run", "--max-db-mb", "1")
    assert rc == 0 and dry["cache_rows_deleted"] >= 5 and dry["runs_deleted"] == 0
    assert (repo / DB_REL_PATH).stat().st_size == size_before

    rc, res = _gc(repo, capsys, "--max-db-mb", "1")
    assert rc == 0
    assert res["db_bytes_after"] <= 1024 * 1024
    assert res["runs_deleted"] == 0
    with sqlite3.connect(repo / DB_REL_PATH) as conn:
        kept = {r[0] for r in conn.execute("SELECT check_key FROM check_cache")}
    assert "big-7" in kept and "big-0" not in kept
    assert _run_ids(repo) == {"r1", "r2", "r3"}

    rc, tiny = _gc(repo, capsys, "--max-db-mb", "0")
    assert rc == 0
    assert _count(repo, "check_cache") == 0
    assert _run_ids(repo) == {"r1", "r3"}
    assert set(tiny["protected_run_ids"]) == {"r3", "r1"}
    assert (repo / ".invaris" / "runs" / "r1").is_dir()
    assert not (repo / ".invaris" / "runs" / "r2").exists()

    rc, again = _gc(repo, capsys, "--max-db-mb", "0")
    assert again["runs_deleted"] == 0 and again["cache_rows_deleted"] == 0


def test_gc_without_database_is_a_noop_and_validates_limits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _simple_repo(tmp_path)
    rc, res = _gc(repo, capsys)
    assert rc == 0 and res["runs_deleted"] == 0
    assert not (repo / ".invaris").exists()
    assert cli_main(["gc", "--repo", str(repo), "--max-runs", "-1"]) == 2
    assert "must be >= 0" in capsys.readouterr().err


def test_gc_text_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _seed_gc_repo(tmp_path)
    assert cli_main(["gc", "--repo", str(repo), "--dry-run", "--max-runs", "1"]) == 0
    out = capsys.readouterr().out
    assert "dry run" in out and "would delete 2 run(s)" in out
    assert (
        cli_main(["gc", "--repo", str(repo), "--max-runs", "1", "--orphan-grace-seconds", "0"]) == 0
    )
    assert "deleted 2 run(s)" in capsys.readouterr().out


def test_migration_adds_max_gate_and_backfills_from_stopped_at_gate(tmp_path: Path) -> None:
    repo = _simple_repo(tmp_path)
    _record(repo, "g2", max_gate=2)
    _record(repo, "g1", max_gate=1)
    with sqlite3.connect(repo / DB_REL_PATH) as conn:
        conn.execute("ALTER TABLE runs DROP COLUMN max_gate")
        conn.execute("PRAGMA user_version = 4")
    with EvidenceDB(repo, read_only=True) as ro:
        assert ro.find_final_pass_run("sha256:g2", "b" * 40) is not None
        assert ro.find_final_pass_run("sha256:g1", "b" * 40) is None
    with EvidenceDB(repo) as db:
        rows = {
            r["run_id"]: r["max_gate"]
            for r in db._conn.execute("SELECT run_id, max_gate FROM runs")
        }
        assert db._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert rows == {"g2": 2, "g1": 1}


def test_status_require_final_clean_tree_passes_and_never_creates_invaris_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _simple_repo(tmp_path)
    rc, res, _err = _status(repo, capsys, "--require-final")
    assert rc == 0
    assert res["status"] == "clean" and res["clean_tree"] is True and res["ok"] is True
    assert res["verified"] is False and res["matched_run_id"] is None
    assert res["changed_files"] == 0 and res["next_step"] is None
    assert not (repo / ".invaris").exists()

    assert cli_main(["status", "--repo", str(repo), "--require-final"]) == 0
    assert "clean" in capsys.readouterr().out


def test_status_require_final_dirty_tree_without_runs_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _simple_repo(tmp_path)
    (repo / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    rc, res, err = _status(repo, capsys, "--require-final")
    assert rc == 2
    assert res["status"] == "unverified" and res["verified"] is False
    assert res["clean_tree"] is False and res["ok"] is False
    assert res["changed_files"] == 1 and res["candidate_hash"].startswith("sha256:")
    assert res["next_step"] == "Run invaris verify --phase final --json before finishing."
    assert "never been verified" in res["reason"]
    assert "invaris verify --phase final --json" in err
    assert not (repo / ".invaris").exists()

    rc_plain = cli_main(["status", "--repo", str(repo), "--require-final"])
    cap = capsys.readouterr()
    assert rc_plain == 2 and cap.out == "" and "unverified" in cap.err

    assert cli_main(["status", "--repo", str(repo)]) == 0
    capsys.readouterr()


def test_status_require_final_outside_git_repo_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = tmp_path / "not_git"
    plain.mkdir()
    rc, res, _err = _status(plain, capsys, "--require-final")
    assert rc == 2 and res["status"] == "error" and res["ok"] is False
    assert not (plain / ".invaris").exists()


def test_status_require_final_requires_exact_gate2_pass_and_is_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _simple_repo(tmp_path)
    (repo / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    snap = capture_snapshot(repo)
    cand = snap.candidate_hash
    db_file = repo / DB_REL_PATH

    _record(repo, "iter", max_gate=1, candidate_hash=cand, base_sha=snap.base_sha)
    rc, res, _ = _status(repo, capsys, "--require-final")
    assert rc == 2 and "only ran through Gate 1" in res["reason"]
    assert res["latest_run"]["run_id"] == "iter"

    _record(
        repo, "final_fail", verdict="FAIL", max_gate=2, candidate_hash=cand, base_sha=snap.base_sha
    )
    rc, res, _ = _status(repo, capsys, "--require-final")
    assert rc == 2 and "ended FAIL" in res["reason"]

    _record(repo, "wrong_base", max_gate=2, candidate_hash=cand, base_sha="c" * 40)
    rc, res, _ = _status(repo, capsys, "--require-final")
    assert rc == 2

    _record(repo, "final_pass", max_gate=2, candidate_hash=cand, base_sha=snap.base_sha)
    before = (_sha(db_file), db_file.stat().st_mtime_ns)
    rc, res, err = _status(repo, capsys, "--require-final")
    assert rc == 0 and err == ""
    assert res["status"] == "verified" and res["verified"] is True and res["ok"] is True
    assert res["clean_tree"] is False
    assert res["matched_run_id"] == "final_pass"
    assert res["candidate_hash"] == cand and res["base_sha"] == snap.base_sha
    assert (_sha(db_file), db_file.stat().st_mtime_ns) == before

    (repo / "mod.py").write_text("VALUE = 3\n", encoding="utf-8")
    rc, res, _ = _status(repo, capsys, "--require-final")
    assert rc == 2 and res["verified"] is False and res["candidate_hash"] != cand
    assert (_sha(db_file), db_file.stat().st_mtime_ns) == before

    (repo / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    rc, res, _ = _status(repo, capsys, "--require-final")
    assert rc == 0 and res["matched_run_id"] == "final_pass"


def test_status_base_ref_option_selects_comparison_ref(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _simple_repo(tmp_path)
    (repo / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "commit", "-am", "second")
    rc, res, _ = _status(repo, capsys, "--require-final")
    assert rc == 0 and res["clean_tree"] is True
    rc, res, _ = _status(repo, capsys, "--require-final", "--base", "HEAD~1")
    assert rc == 2 and res["base_ref"] == "HEAD~1" and res["changed_files"] == 1
    rc, res, _ = _status(repo, capsys, "--require-final", "--base", "no-such-ref")
    assert rc == 2 and res["status"] == "error"


def test_status_require_final_end_to_end_with_real_verify_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_high_risk_repo(tmp_path)
    helper = repo / "src" / "app" / "helper.py"
    edited = (
        "def clamp_positive(val: int) -> int:\n"
        "    if val < 0:\n"
        "        return 0\n"
        "    return val + 0\n"
    )
    helper.write_text(edited, encoding="utf-8")

    rc, res, _ = _status(repo, capsys, "--require-final")
    assert rc == 2 and "never been verified" in res["reason"]
    assert not (repo / ".invaris" / "evidence.db").exists()

    rc, iterate = _run_cli_json(
        ["verify", "--repo", str(repo), "--phase", "iterate", "--json"], capsys
    )
    assert rc == 0 and iterate["verdict"] == "PASS"
    rc, res, _ = _status(repo, capsys, "--require-final")
    assert rc == 2 and "only ran through Gate 1" in res["reason"]

    rc, final = _run_cli_json(["verify", "--repo", str(repo), "--phase", "final", "--json"], capsys)
    assert rc == 0 and final["verdict"] == "PASS"
    assert final["stopped_at_gate"] == 1
    rc, res, _ = _status(repo, capsys, "--require-final")
    assert rc == 0 and res["verified"] is True
    assert res["matched_run_id"] == final["run_id"]
    assert res["latest_run"]["max_gate"] == 2

    helper.write_text(edited.replace("val + 0", "val + 0 + 0"), encoding="utf-8")
    rc, res, _ = _status(repo, capsys, "--require-final")
    assert rc == 2 and res["verified"] is False

    rc, gc_res = _gc(repo, capsys, "--max-runs", "0")
    assert rc == 0
    assert final["run_id"] in gc_res["protected_run_ids"]
    helper.write_text(edited, encoding="utf-8")
    rc, res, _ = _status(repo, capsys, "--require-final")
    assert rc == 0 and res["matched_run_id"] == final["run_id"]


def _sync_repo(tmp_path: Path) -> Path:
    repo = _init_git_repo(tmp_path, "syncrepo")
    (repo / "mod.py").write_text("X = 1\n", encoding="utf-8")
    init_repo(repo, scaffold_tach=False)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def test_sync_claude_merges_stop_hook_idempotently_and_preserves_user_hooks(
    tmp_path: Path,
) -> None:
    repo = _sync_repo(tmp_path)
    settings = repo / ".claude" / "settings.json"
    settings.parent.mkdir()
    user_stop = {"hooks": [{"type": "command", "command": "echo user-stop"}]}
    user_pre = {"matcher": "Custom", "hooks": [{"type": "command", "command": "echo pre"}]}
    settings.write_text(
        json.dumps({"theme": "dark", "hooks": {"Stop": [user_stop], "PreToolUse": [user_pre]}}),
        encoding="utf-8",
    )

    res = sync_harnesses(repo, targets=["claude"])
    assert res["targets"]["claude"]["status"] == "written"
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert data["hooks"]["Stop"][0] == user_stop
    assert data["hooks"]["PreToolUse"][0] == user_pre
    stop_cmds = [h["command"] for e in data["hooks"]["Stop"] for h in e["hooks"]]
    assert stop_cmds == ["echo user-stop", CLAUDE_STOP_CMD]
    assert STOP_GATE_CMD == "invaris status --require-final --json"
    assert len(data["hooks"]["PreToolUse"]) == 2

    text = settings.read_text(encoding="utf-8")
    again = sync_harnesses(repo, targets=["claude"])
    assert again["targets"]["claude"]["status"] == "ok"
    assert settings.read_text(encoding="utf-8") == text
    assert sync_harnesses(repo, targets=["claude"], check=True)["in_sync"] is True

    data["hooks"]["Stop"][1]["hooks"][0]["command"] = "invaris status"
    settings.write_text(json.dumps(data), encoding="utf-8")
    assert sync_harnesses(repo, targets=["claude"], check=True)["in_sync"] is False
    sync_harnesses(repo, targets=["claude"])
    assert settings.read_text(encoding="utf-8") == text


def test_sync_claude_rejects_malformed_stop_list(tmp_path: Path) -> None:
    repo = _sync_repo(tmp_path)
    settings = repo / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"hooks": {"Stop": {"oops": 1}}}), encoding="utf-8")
    with pytest.raises(SyncError, match="hooks.Stop"):
        sync_harnesses(repo, targets=["claude"])


def test_sync_opencode_target_is_idempotent_and_non_destructive(tmp_path: Path) -> None:
    assert "opencode" in ALL_TARGETS
    repo = _sync_repo(tmp_path)
    assert "opencode" not in resolve_targets(repo)
    (repo / ".opencode").mkdir()
    assert "opencode" in resolve_targets(repo)

    res = sync_harnesses(repo, targets=["opencode"])
    assert res["targets"]["opencode"] == {"path": OPENCODE_PLUGIN_REL, "status": "written"}
    plugin = repo / OPENCODE_PLUGIN_REL
    text = plugin.read_text(encoding="utf-8")
    assert text.startswith(OPENCODE_MARKER)
    assert "session.idle" in text and STOP_GATE_CMD in text and "exitCode !== 2" in text
    assert sync_harnesses(repo, targets=["opencode"])["targets"]["opencode"]["status"] == "ok"
    assert plugin.read_text(encoding="utf-8") == text
    assert sync_harnesses(repo, targets=["opencode"], check=True)["in_sync"] is True

    plugin.write_text(text + "// edit\n", encoding="utf-8")
    drift = sync_harnesses(repo, targets=["opencode"], check=True)
    assert drift["in_sync"] is False and drift["targets"]["opencode"]["status"] == "drifted"
    sync_harnesses(repo, targets=["opencode"])
    assert plugin.read_text(encoding="utf-8") == text

    plugin.write_text("export const Mine = async () => ({})\n", encoding="utf-8")
    conflict = sync_harnesses(repo, targets=["opencode"], check=True)
    assert conflict["targets"]["opencode"]["status"] == "unmanaged_conflict"
    with pytest.raises(SyncError, match="unmanaged"):
        sync_harnesses(repo, targets=["opencode"])
    assert plugin.read_text(encoding="utf-8").startswith("export const Mine")
    sync_harnesses(repo, targets=["opencode"], force=True)
    assert plugin.read_text(encoding="utf-8") == text


def test_sync_opencode_autodetected_from_config_file(tmp_path: Path) -> None:
    repo = _sync_repo(tmp_path)
    (repo / "opencode.json").write_text("{}\n", encoding="utf-8")
    assert "opencode" in resolve_targets(repo)


def test_sync_cursor_adds_stop_hook_script_and_preserves_user_hooks(tmp_path: Path) -> None:
    repo = _sync_repo(tmp_path)
    (repo / ".cursor").mkdir()
    hooks_path = repo / CURSOR_HOOKS_REL
    user_entry = {"command": "./hooks/mine.sh"}
    hooks_path.write_text(
        json.dumps({"version": 1, "hooks": {"stop": [user_entry], "afterFileEdit": [user_entry]}}),
        encoding="utf-8",
    )

    res = sync_harnesses(repo, targets=["cursor"])
    info = res["targets"]["cursor"]
    assert info["path"] == CURSOR_RULE_REL and info["status"] == "written"
    assert {f["path"] for f in info["files"]} == {
        CURSOR_RULE_REL,
        CURSOR_STOP_SCRIPT_REL,
        CURSOR_HOOKS_REL,
    }
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert data["hooks"]["afterFileEdit"] == [user_entry]
    assert [e["command"] for e in data["hooks"]["stop"]] == [
        "./hooks/mine.sh",
        f"sh {CURSOR_STOP_SCRIPT_REL}",
    ]
    script = (repo / CURSOR_STOP_SCRIPT_REL).read_text(encoding="utf-8")
    assert MANAGED_MARKER in script and "invaris status --require-final --json" in script
    assert "followup_message" in script
    assert MANAGED_MARKER in (repo / CURSOR_RULE_REL).read_text(encoding="utf-8")

    hooks_text = hooks_path.read_text(encoding="utf-8")
    again = sync_harnesses(repo, targets=["cursor"])
    assert again["targets"]["cursor"]["status"] == "ok"
    assert hooks_path.read_text(encoding="utf-8") == hooks_text
    assert sync_harnesses(repo, targets=["cursor"], check=True)["in_sync"] is True

    (repo / CURSOR_STOP_SCRIPT_REL).write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
    conflict = sync_harnesses(repo, targets=["cursor"], check=True)
    assert conflict["targets"]["cursor"]["status"] == "unmanaged_conflict"
    with pytest.raises(SyncError, match="unmanaged"):
        sync_harnesses(repo, targets=["cursor"])


def test_cursor_stop_script_emits_followup_only_when_gate_blocks(tmp_path: Path) -> None:
    repo = _simple_repo(tmp_path)
    (repo / "mod.py").write_text("VALUE = 9\n", encoding="utf-8")
    script = tmp_path / "stop.sh"
    script.write_text(render_cursor_stop_script(), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "invaris"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m invaris.cli "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}

    blocked = subprocess.run(
        ["sh", str(script)], cwd=repo, env=env, input="{}", capture_output=True, text=True
    )
    assert blocked.returncode == 0
    assert json.loads(blocked.stdout)["followup_message"].startswith("Invaris:")

    _git(repo, "checkout", "--", "mod.py")
    clean = subprocess.run(
        ["sh", str(script)], cwd=repo, env=env, input="{}", capture_output=True, text=True
    )
    assert clean.returncode == 0 and clean.stdout == ""
