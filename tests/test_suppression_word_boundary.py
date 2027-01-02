from __future__ import annotations

from pathlib import Path

import pytest

from invaris.contract import parse_contract
from invaris.integrity import check_integrity
from invaris.snapshot import FileChange, Snapshot
from invaris.verdict import CHECK_FAIL, CHECK_PASS

CONTRACT = parse_contract('[project]\nname = "demo"\n\n[tools]\ntest = ["pytest", "-q"]\n')
# The dedent to column 2 matches no open block, so Python's tokenizer raises on this file.
BROKEN_INDENT = "def f() -> int:\n    x = 1\n  return x\n"


def _added_file(tmp_path: Path, source: str) -> Snapshot:
    return Snapshot(
        repo_root=tmp_path,
        base_ref="HEAD",
        base_sha="0" * 40,
        candidate_hash="sha256:test",
        changes=[
            FileChange(
                path="app/core.py",
                status="A",
                base_sha256=None,
                working_sha256="b",
                base_content=None,
                working_content=source,
            )
        ],
    )


@pytest.mark.parametrize("tail", ["", BROKEN_INDENT])
def test_a_longer_word_that_starts_with_a_suppression_is_not_a_suppression(
    tmp_path: Path, tail: str
) -> None:
    source = "# type: ignored values are dropped before this point\nX = 1\n" + tail

    outcome = check_integrity(_added_file(tmp_path, source), CONTRACT)

    assert outcome.status == CHECK_PASS, outcome.findings


@pytest.mark.parametrize("tail", ["", BROKEN_INDENT])
def test_an_added_suppression_is_reported(tmp_path: Path, tail: str) -> None:
    source = "X = 1  # type: ignore\n" + tail

    outcome = check_integrity(_added_file(tmp_path, source), CONTRACT)

    assert outcome.status == CHECK_FAIL
    assert [f.rule for f in outcome.findings] == ["inline_suppression"]
