from __future__ import annotations

from pathlib import Path

from _helpers import git
from invaris.contract import load_contract
from invaris.verdict import PASS
from test_v2_0_typescript_adapter import Rig, make_rig, run_funnel
from test_v2_1_1_stop_hook_and_non_code import _ts_repo


def _edit_contract(rig: Rig, old: str, new: str) -> None:
    path = rig.repo / ".invaris" / "contract.toml"
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def _commit(repo: Path, *paths: str) -> None:
    git(repo, "add", *paths)
    git(repo, "commit", "-m", "setup")


def test_gate2_says_skipped_when_no_changed_code_is_eligible(tmp_path: Path) -> None:
    rig = make_rig(tmp_path)
    _edit_contract(rig, 'high = ["web/**"]', "high = []")
    _commit(rig.repo, ".invaris/contract.toml")
    rig.write_patch()

    verdict = run_funnel(rig, 2)

    assert verdict["verdict"] == PASS, verdict
    assert verdict["gates"]["typescript:gate2_diff_mutation"] == "SKIPPED (no eligible changes)"


def test_init_mutates_the_medium_tier_without_blocking_on_survivors(tmp_path: Path) -> None:
    repo = _ts_repo(tmp_path, commit_contract=False)

    gate2 = load_contract(repo).gate2

    assert gate2.mutate_medium is True
    assert gate2.strict_medium_mutation is False
