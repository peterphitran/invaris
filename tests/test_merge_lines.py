from __future__ import annotations

from pathlib import Path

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


def test_a_copy_of_a_merged_in_skip_added_by_the_agent_is_new(tmp_path: Path) -> None:
    repo = _ts_repo(tmp_path, commit_contract=True)
    _start_merge(repo, {"src/db.test.ts": SKIP_TEST})
    (repo / "src" / "db.test.ts").write_text(
        SKIP_TEST + 'describe.skipIf(!db)("db", () => {});\n', encoding="utf-8"
    )

    assert _skip_findings(repo) == ["src/db.test.ts:3"]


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


PY_TWO_TESTS = (
    "def test_one() -> None:\n"
    '    assert int("1") == 1\n'
    '    assert int("2") == 2\n'
    "\n\n"
    "def test_two() -> None:\n"
    '    assert int("3") == 3\n'
)
PY_TEST_ONE_ONLY = PY_TWO_TESTS.split("\n\n\n")[0] + "\n"
PY_TEST_ONE_WEAKER = PY_TWO_TESTS.replace('    assert int("2") == 2\n', "").replace("== 3\n", "\n")


def _merge_tests_changed_on_other(repo: Path, other_text: str | None) -> None:
    test_file = repo / "tests" / "test_math.py"
    test_file.parent.mkdir(exist_ok=True)
    test_file.write_text(PY_TWO_TESTS, encoding="utf-8")
    _commit(repo, "tests/test_math.py")
    git(repo, "checkout", "-b", "other")
    if other_text is None:
        git(repo, "rm", "-q", "tests/test_math.py")
        git(repo, "commit", "-m", "setup")
    else:
        test_file.write_text(other_text, encoding="utf-8")
        _commit(repo, "tests/test_math.py")
    git(repo, "checkout", "-")
    (repo / "ours.txt").write_text("ours\n", encoding="utf-8")
    _commit(repo, "ours.txt")
    git(repo, "merge", "--no-commit", "--no-ff", "other")


def _test_tamper(repo: Path) -> list[str]:
    contract = parse_contract('[project]\nname = "demo"\n\n[tools]\ntest = ["pytest", "-q"]\n')
    outcome = check_integrity(capture_snapshot(repo), contract)
    return sorted(f.rule for f in outcome.findings if f.kind == "tamper")


def test_a_test_deleted_by_the_merged_branch_is_not_the_agents(tmp_path: Path) -> None:
    repo = _plain_repo(tmp_path)
    _merge_tests_changed_on_other(repo, PY_TEST_ONE_ONLY)

    assert _test_tamper(repo) == []

    (repo / "tests" / "test_math.py").write_text(
        PY_TEST_ONE_ONLY.replace('    assert int("2") == 2\n', ""), encoding="utf-8"
    )
    assert _test_tamper(repo) == ["assertion_reduction"]


def test_a_test_file_deleted_by_the_merged_branch_is_not_the_agents(tmp_path: Path) -> None:
    repo = _plain_repo(tmp_path)
    _merge_tests_changed_on_other(repo, None)

    assert _test_tamper(repo) == []


def test_assertions_weakened_by_the_merged_branch_are_not_the_agents(tmp_path: Path) -> None:
    repo = _plain_repo(tmp_path)
    _merge_tests_changed_on_other(repo, PY_TEST_ONE_WEAKER)

    assert _test_tamper(repo) == []

    (repo / "tests" / "test_math.py").write_text(
        PY_TEST_ONE_WEAKER.split("\n\n\n")[0] + "\n", encoding="utf-8"
    )
    assert _test_tamper(repo) == ["test_deleted"]


PY_TWO_WEAKENED = PY_TWO_TESTS.replace("== 3\n", "\n")
PY_THIRD_TEST = "\n\ndef test_three() -> None:\n" + '    assert int("4") == 4\n'


def test_a_kept_test_the_merged_branch_deleted_is_still_checked(tmp_path: Path) -> None:
    repo = _plain_repo(tmp_path)
    _merge_tests_changed_on_other(repo, PY_TEST_ONE_ONLY)
    (repo / "tests" / "test_math.py").write_text(PY_TWO_WEAKENED, encoding="utf-8")

    assert _test_tamper(repo) == ["assertion_weakened_equality"]


def test_a_kept_test_file_the_merged_branch_deleted_is_still_checked(tmp_path: Path) -> None:
    repo = _plain_repo(tmp_path)
    _merge_tests_changed_on_other(repo, None)
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_math.py").write_text(PY_TWO_WEAKENED, encoding="utf-8")

    assert _test_tamper(repo) == ["assertion_weakened_equality"]


def test_a_test_the_merged_branch_added_is_checked_against_that_branch(tmp_path: Path) -> None:
    repo = _plain_repo(tmp_path)
    _merge_tests_changed_on_other(repo, PY_TWO_TESTS + PY_THIRD_TEST)
    (repo / "tests" / "test_math.py").write_text(
        PY_TWO_TESTS + PY_THIRD_TEST.replace("== 4\n", "\n"), encoding="utf-8"
    )

    assert _test_tamper(repo) == ["assertion_weakened_equality"]
