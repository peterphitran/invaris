from __future__ import annotations

from pathlib import Path

import pytest

from invaris.contract import parse_contract
from invaris.integrity import check_integrity
from invaris.snapshot import FileChange, Snapshot

# Only the count rule is on, so each lost assertion must be caught by it alone.
CONTRACT = parse_contract(
    '[project]\nname = "demo"\n\n[tools]\ntest = ["pytest", "-q"]\n\n'
    "[integrity]\nforbid_assertion_reduction = true\nblock_assertion_weakening = false\n"
)
HEADER = "from unittest import mock\n\nimport pytest as pt\n\n\n"


def _modified_test_file(tmp_path: Path, base: str, working: str) -> Snapshot:
    return Snapshot(
        repo_root=tmp_path,
        base_ref="HEAD",
        base_sha="0" * 40,
        candidate_hash="sha256:test",
        changes=[
            FileChange(
                path="tests/test_app.py",
                status="M",
                base_sha256="a",
                working_sha256="b",
                base_content=base,
                working_content=working,
            )
        ],
    )


@pytest.mark.parametrize(
    "removed",
    [
        "    sender.assert_called_once_with(1)\n",
        "    with pt.raises(ValueError):\n        int('x')\n",
        "    if sender.called:\n        pt.fail('sent twice')\n",
    ],
)
def test_removing_an_assertion_call_is_an_assertion_reduction(tmp_path: Path, removed: str) -> None:
    kept = "    sender = mock.Mock()\n    sender(1)\n    assert sender.called\n"
    base = HEADER + "def test_send() -> None:\n" + kept + removed
    working = HEADER + "def test_send() -> None:\n" + kept

    outcome = check_integrity(_modified_test_file(tmp_path, base, working), CONTRACT)

    assert [(f.rule, f.summary) for f in outcome.findings] == [
        (
            "assertion_reduction",
            "Assertion count in `test_send` decreased from 2 to 1.",
        )
    ]
