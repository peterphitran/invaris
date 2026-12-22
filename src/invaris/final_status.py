"""Read-only proof that the current working tree passed Gate 2 (`invaris status`)."""

from __future__ import annotations

from pathlib import Path

from invaris.contract import ContractError, load_contract
from invaris.evidence.runs import FINAL_GATE
from invaris.evidence.schema import DB_REL_PATH, EvidenceDBError
from invaris.evidence.store import EvidenceDB
from invaris.languages.gate0_generic import NO_VERIFIABLE_CHANGES, non_code_gate0
from invaris.snapshot import Snapshot, SnapshotError, capture_snapshot
from invaris.verdict import CHECK_PASS, PASS

FINAL_NEXT_STEP = "Run invaris verify --phase final --json before finishing."

STATUS_CLEAN = "clean"
STATUS_VERIFIED = "verified"
STATUS_UNVERIFIED = "unverified"
STATUS_ERROR = "error"
STOP_OK_STATUSES = frozenset({STATUS_CLEAN, STATUS_VERIFIED})


def _payload(status: str, base_ref: str, reason: str, **extra: object) -> dict:
    out: dict = {
        "status": status,
        "ok": status in STOP_OK_STATUSES,
        "verified": status == STATUS_VERIFIED,
        "clean_tree": status == STATUS_CLEAN,
        "reason": reason,
        "base_ref": base_ref,
        "base_sha": "",
        "candidate_hash": "",
        "matched_run_id": None,
        "changed_files": 0,
        "required_gate": FINAL_GATE,
        "latest_run": None,
        "attempt_verdict": None,
        "next_step": None if status in STOP_OK_STATUSES else FINAL_NEXT_STEP,
    }
    out.update(extra)
    return out


def _unverified_reason(attempt: dict | None) -> str:
    if attempt is None:
        return "no verification run is recorded for the current working tree"
    if attempt["verdict"] != PASS:
        return (
            f"latest run {attempt['run_id']} for the current working tree "
            f"ended {attempt['verdict']}"
        )
    return (
        f"latest PASS run {attempt['run_id']} for the current working tree only ran through "
        f"Gate {attempt['max_gate']}; Gate {FINAL_GATE} has not passed"
    )


def _non_code_passes(root: Path, snapshot: Snapshot) -> bool:
    try:
        contract = load_contract(root)
    except ContractError:
        return False
    outcome = non_code_gate0(snapshot, contract)
    return outcome is not None and outcome.status == CHECK_PASS


def evaluate_final_status(repo_root: Path, *, base_ref: str = "HEAD") -> dict:
    """Return the Stop-hook verdict for `repo_root` without writing anywhere on disk."""
    root = repo_root.resolve()
    try:
        snapshot = capture_snapshot(root, base_ref=base_ref)
    except SnapshotError as exc:
        return _payload(STATUS_ERROR, base_ref, f"cannot snapshot working tree: {exc}")

    common = {
        "base_sha": snapshot.base_sha,
        "candidate_hash": snapshot.candidate_hash,
        "changed_files": len(snapshot.changes),
    }
    db_path = root / DB_REL_PATH
    latest: dict | None = None
    matched: dict | None = None
    attempt: dict | None = None
    if db_path.is_file():
        try:
            with EvidenceDB(root, read_only=True) as db:
                latest = db.latest_run()
                matched = db.find_final_pass_run(snapshot.candidate_hash, snapshot.base_sha)
                if matched is None:
                    attempt = db.latest_run_for_candidate(snapshot.candidate_hash)
        except EvidenceDBError as exc:
            return _payload(
                STATUS_ERROR, base_ref, f"cannot read evidence database: {exc}", **common
            )

    if not snapshot.changes:
        return _payload(
            STATUS_CLEAN,
            base_ref,
            f"no working-tree changes versus {base_ref}; nothing to verify",
            latest_run=latest,
            **common,
        )
    if matched is None and _non_code_passes(root, snapshot):
        return _payload(
            STATUS_VERIFIED,
            base_ref,
            f"{NO_VERIFIABLE_CHANGES} and no protected-path edits; nothing to verify",
            latest_run=latest,
            **common,
        )
    if matched is not None:
        return _payload(
            STATUS_VERIFIED,
            base_ref,
            f"Gate {FINAL_GATE} PASS run {matched['run_id']} matches the current working tree",
            matched_run_id=matched["run_id"],
            latest_run=latest,
            **common,
        )
    reason = _unverified_reason(attempt)
    if not db_path.is_file():
        reason = "no evidence database; the current working tree has never been verified"
    return _payload(
        STATUS_UNVERIFIED,
        base_ref,
        reason,
        latest_run=latest,
        attempt_verdict=attempt["verdict"] if attempt is not None else None,
        **common,
    )
