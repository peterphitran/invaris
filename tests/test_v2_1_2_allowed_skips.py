from __future__ import annotations

from pathlib import Path

import pytest

from invaris.contract import ContractError, parse_contract
from invaris.integrity import check_integrity
from invaris.snapshot import FileChange, Snapshot
from invaris.verdict import CHECK_FAIL, CHECK_PASS

BASE_CONTRACT = '[project]\nname = "demo"\n\n[tools]\ntest = ["pytest", "-q"]\n'
DB_SKIP = "@pytest.mark.skipif(not HAS_TEST_DATABASE"


def _contract(integrity: str = "") -> str:
    return BASE_CONTRACT + (f"\n[integrity]\n{integrity}\n" if integrity else "")


def _added_test_file(tmp_path: Path, source: str) -> Snapshot:
    return Snapshot(
        repo_root=tmp_path,
        base_ref="HEAD",
        base_sha="0" * 40,
        candidate_hash="sha256:test",
        changes=[
            FileChange(
                path="tests/test_db.py",
                status="A",
                base_sha256=None,
                working_sha256="b",
                base_content=None,
                working_content=source,
            )
        ],
    )


def test_allowed_skips_defaults_to_empty_and_round_trips_through_toml() -> None:
    assert parse_contract(_contract()).integrity.allowed_skips == ()
    contract = parse_contract(_contract(f"allowed_skips = [{DB_SKIP!r}]"))
    assert contract.integrity.allowed_skips == (DB_SKIP,)
    assert parse_contract(contract.to_toml()).integrity.allowed_skips == (DB_SKIP,)


@pytest.mark.parametrize("value", ['"skip"', "[1]", '[""]', '["   "]'])
def test_allowed_skips_rejects_non_text_and_blank_entries(value: str) -> None:
    with pytest.raises(ContractError, match="allowed_skips"):
        parse_contract(_contract(f"allowed_skips = {value}"))


def test_python_skip_on_an_allowed_line_passes(tmp_path: Path) -> None:
    contract = parse_contract(_contract(f"allowed_skips = [{DB_SKIP!r}]"))
    source = (
        "import pytest\n\nHAS_TEST_DATABASE = False\n\n\n"
        '@pytest.mark.skipif(not HAS_TEST_DATABASE, reason="no test database")\n'
        "def test_db() -> None:\n    assert 1 == 1\n"
    )
    assert check_integrity(_added_test_file(tmp_path, source), contract).status == CHECK_PASS


def test_python_skip_on_any_other_line_still_fails(tmp_path: Path) -> None:
    contract = parse_contract(_contract(f"allowed_skips = [{DB_SKIP!r}]"))
    source = (
        "import pytest\n\n\n"
        '@pytest.mark.skip(reason="bypass")\n'
        "def test_db() -> None:\n    assert 1 == 1\n"
    )
    out = check_integrity(_added_test_file(tmp_path, source), contract)
    assert out.status == CHECK_FAIL
    assert [(f.rule, f.location) for f in out.findings] == [
        ("new_skip_marker", "tests/test_db.py:4")
    ]
