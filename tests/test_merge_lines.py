from __future__ import annotations

from pathlib import Path

import pytest

from _helpers import git, init_git_repo
from invaris.contract import parse_contract
from invaris.integrity import check_integrity
from invaris.snapshot import capture_snapshot, changed_line_numbers
from test_v2_1_1_stop_hook_and_non_code import _ts_repo
from test_v2_1_3_session_findings import SKIP_TEST, _commit, _skip_findings

PY_SKIPPED_TEST = (
    "import pytest\n\n\n"
    '@pytest.mark.skip(reason="slow")\n'
    "def test_slow() -> None:\n"
    '    assert int("1") == 1  # type: ignore\n'
)
PY_SECOND_SKIPPED_TEST = (
    "\n\n"
    '@pytest.mark.skip(reason="slow")\n'
    "def test_slow_2() -> None:\n"
    '    assert int("1") == 1  # type: ignore\n'
)


def _start_merge(repo: Path, files: dict[str, str]) -> None:
    git(repo, "checkout", "-b", "other")
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    _commit(repo, *files)
    git(repo, "checkout", "-")
    (repo / "ours.txt").write_text("ours\n", encoding="utf-8")
    _commit(repo, "ours.txt")
    git(repo, "merge", "--no-commit", "--no-ff", "other")


def _plain_repo(tmp_path: Path) -> Path:
    repo = init_git_repo(tmp_path)
    (repo / "app.py").write_text("a = 1\n", encoding="utf-8")
    _commit(repo, "app.py")
    return repo


def test_a_copy_of_a_merged_in_skip_added_by_the_agent_is_new(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _ts_repo(tmp_path, commit_contract=True)
    _start_merge(repo, {"src/db.test.ts": SKIP_TEST})
    (repo / "src" / "db.test.ts").write_text(
        SKIP_TEST + 'describe.skipIf(!db)("db", () => {});\n', encoding="utf-8"
    )

    assert _skip_findings(repo, capsys) == ["src/db.test.ts:3"]


def test_lines_brought_in_by_a_merge_are_not_changed_lines(tmp_path: Path) -> None:
    repo = _plain_repo(tmp_path)
    _start_merge(repo, {"app.py": "a = 1\nb = 2\n"})
    (repo / "app.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")

    change = next(c for c in capture_snapshot(repo).changes if c.path == "app.py")

    assert changed_line_numbers(change) == {3}


def _python_tamper(repo: Path) -> list[tuple[str, str]]:
    contract = parse_contract('[project]\nname = "demo"\n\n[tools]\ntest = ["pytest", "-q"]\n')
    outcome = check_integrity(capture_snapshot(repo), contract)
    return sorted(
        (f.rule, f.location)
        for f in outcome.findings
        if f.rule in ("new_skip_marker", "inline_suppression")
    )


def test_python_skips_and_suppressions_brought_in_by_a_merge_are_not_new(tmp_path: Path) -> None:
    repo = _plain_repo(tmp_path)
    _start_merge(repo, {"tests/test_slow.py": PY_SKIPPED_TEST})

    assert _python_tamper(repo) == []

    (repo / "tests" / "test_slow.py").write_text(
        PY_SKIPPED_TEST + PY_SECOND_SKIPPED_TEST, encoding="utf-8"
    )
    assert _python_tamper(repo) == [
        ("inline_suppression", "tests/test_slow.py:11"),
        ("new_skip_marker", "tests/test_slow.py:9"),
    ]
