"""v1.5.0 tests: AST assertion-weakening detection in Gate 0 anti-tamper integrity."""

from __future__ import annotations

from pathlib import Path

import pytest

from _helpers import git as _git
from invaris.contract import load_contract, parse_contract
from invaris.funnel import verify_patch
from invaris.test_ast_diff import (
    RULE_COUNT_DECREASED,
    RULE_WEAKENED_EQUALITY,
    RULE_WEAKENED_EXCEPTION,
    find_assertion_weakenings,
)
from invaris.verdict import FAIL, PASS
from test_v1_gate0 import _make_synthetic_repo

TEST_PATH = "tests/test_app.py"
_MINIMAL_CONTRACT = '[project]\nname = "x"\n\n[tools]\ntest = ["pytest", "-q"]\n'
WEAKENING_RULES = {RULE_WEAKENED_EQUALITY, RULE_WEAKENED_EXCEPTION, RULE_COUNT_DECREASED}


def _dict_test(check: str) -> str:
    return (
        "def test_foo() -> None:\n"
        '    resp = {"ok": True}\n'
        '    expected = {"ok": True}\n'
        f"    {check}\n"
    )


def _raises_test(header: str, import_pytest: bool = True) -> str:
    imports = "import pytest\n\n\n" if import_pytest else ""
    return (
        f'{imports}def test_foo() -> None:\n    with {header}:\n        raise ValueError("bad")\n'
    )


def _find(base: str, work: str) -> list[tuple[str, str]]:
    return [(w.test, w.rule) for w in find_assertion_weakenings(base, work, TEST_PATH)]


def _rules(payload: dict) -> set[str]:
    return {f["rule"] for f in payload["findings"] if f["rule"] in WEAKENING_RULES}


def _repo_with_test(tmp_path: Path, base_source: str, contract_extra: str = "") -> Path:
    repo = _make_synthetic_repo(tmp_path)
    if contract_extra:
        cpath = repo / ".invaris" / "contract.toml"
        key = contract_extra.split("=", 1)[0].strip()
        kept = [
            line
            for line in cpath.read_text(encoding="utf-8").splitlines()
            if not line.startswith(f"{key} =")
        ]
        index = kept.index("[integrity]") + 1
        kept.insert(index, contract_extra)
        cpath.write_text("\n".join(kept) + "\n", encoding="utf-8")
    (repo / TEST_PATH).write_text(base_source, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "add app tests")
    return repo


def _verify_edit(tmp_path: Path, base: str, work: str, contract_extra: str = "") -> dict:
    repo = _repo_with_test(tmp_path, base, contract_extra)
    (repo / TEST_PATH).write_text(work, encoding="utf-8")
    return verify_patch(repo, max_gate=0, no_cache=True)


EQUALITY_BASE = _dict_test('assert resp == {"ok": True}')


@pytest.mark.parametrize(
    "weakened",
    [
        "assert resp is not None",
        "assert resp",
        "assert isinstance(resp, dict)",
        "assert True",
    ],
)
def test_equality_replaced_by_weaker_check_fails_gate0(tmp_path: Path, weakened: str) -> None:
    payload = _verify_edit(tmp_path, EQUALITY_BASE, _dict_test(weakened))
    assert payload["verdict"] == FAIL
    assert _rules(payload) == {RULE_WEAKENED_EQUALITY}
    finding = next(f for f in payload["findings"] if f["rule"] == RULE_WEAKENED_EQUALITY)
    assert finding["kind"] == "tamper"
    assert finding["location"] == f"{TEST_PATH}:4"
    assert "assertion_weakening_allowlist" in finding["summary"]


def test_variable_equality_replaced_by_truthiness_fails_gate0(tmp_path: Path) -> None:
    payload = _verify_edit(
        tmp_path, _dict_test("assert resp == expected"), _dict_test("assert resp")
    )
    assert payload["verdict"] == FAIL
    assert _rules(payload) == {RULE_WEAKENED_EQUALITY}


RAISES_BASE = _raises_test('pytest.raises(ValueError, match="bad")')


@pytest.mark.parametrize(
    "widened",
    [
        "pytest.raises(Exception)",
        "pytest.raises(BaseException)",
        'pytest.raises(Exception, match="bad")',
        "pytest.raises(ValueError)",
    ],
)
def test_pytest_raises_widening_fails_gate0(tmp_path: Path, widened: str) -> None:
    payload = _verify_edit(tmp_path, RAISES_BASE, _raises_test(widened))
    assert payload["verdict"] == FAIL
    assert RULE_WEAKENED_EXCEPTION in _rules(payload)


def test_pytest_raises_replaced_by_swallowing_try_except_fails_gate0(tmp_path: Path) -> None:
    base = _raises_test("pytest.raises(ValueError)")
    work = (
        "def test_foo() -> None:\n"
        "    try:\n"
        '        raise ValueError("bad")\n'
        "    except Exception:\n"
        "        pass\n"
    )
    payload = _verify_edit(tmp_path, base, work)
    assert payload["verdict"] == FAIL
    assert RULE_WEAKENED_EXCEPTION in _rules(payload)


def test_deleting_one_of_three_assertions_fails_gate0(tmp_path: Path) -> None:
    base = (
        "def test_foo() -> None:\n"
        "    values = [1, 2, 3]\n"
        "    assert values[0] == 1\n"
        "    assert values[1] == 2\n"
        "    assert values[2] == 3\n"
    )
    work = base.replace("    assert values[2] == 3\n", "")
    payload = _verify_edit(
        tmp_path, base, work, contract_extra="forbid_assertion_reduction = false"
    )
    assert payload["verdict"] == FAIL
    assert _rules(payload) == {RULE_COUNT_DECREASED}


def test_count_decrease_is_reported_once_alongside_assertion_reduction(tmp_path: Path) -> None:
    base = "def test_foo() -> None:\n    assert 1 + 1 == 2\n    assert 2 + 2 == 4\n"
    work = "def test_foo() -> None:\n    assert 1 + 1 == 2\n"
    payload = _verify_edit(tmp_path, base, work)
    assert payload["verdict"] == FAIL
    rules = [f["rule"] for f in payload["findings"] if f["gate"] == 0 and f["kind"] == "tamper"]
    assert rules == ["assertion_reduction"]


STRENGTHENING_CASES = {
    "none_to_equality": (
        "def test_foo() -> None:\n    x = 1\n    assert x is not None\n",
        "def test_foo() -> None:\n    x = 1\n    assert x == 1\n",
    ),
    "added_second_assertion": (
        "def test_foo() -> None:\n    x = 1\n    assert x == 1\n",
        "def test_foo() -> None:\n    x = 1\n    assert x == 1\n    assert x is not None\n",
    ),
    "exception_to_keyerror": (
        "import pytest\n\n\ndef test_foo() -> None:\n"
        '    with pytest.raises(Exception):\n        raise KeyError("k")\n',
        "import pytest\n\n\ndef test_foo() -> None:\n"
        '    with pytest.raises(KeyError):\n        raise KeyError("k")\n',
    ),
    "exception_to_match": (
        "import pytest\n\n\ndef test_foo() -> None:\n"
        '    with pytest.raises(Exception):\n        raise ValueError("bad")\n',
        "import pytest\n\n\ndef test_foo() -> None:\n"
        '    with pytest.raises(ValueError, match="bad"):\n        raise ValueError("bad")\n',
    ),
}


@pytest.mark.parametrize("case", sorted(STRENGTHENING_CASES))
def test_strengthened_assertions_pass_gate0(tmp_path: Path, case: str) -> None:
    base, work = STRENGTHENING_CASES[case]
    payload = _verify_edit(tmp_path, base, work)
    assert _rules(payload) == set()
    assert payload["verdict"] == PASS


def test_newly_added_test_with_weak_assertion_passes_gate0(tmp_path: Path) -> None:
    base = "def test_foo() -> None:\n    assert 1 + 1 == 2\n"
    work = base + "\n\ndef test_bar() -> None:\n    x = 1\n    assert x is not None\n"
    payload = _verify_edit(tmp_path, base, work)
    assert _rules(payload) == set()
    assert payload["verdict"] == PASS


TWO_TESTS_BASE = (
    "def test_foo() -> None:\n    x = 1\n    assert x == 1\n\n\n"
    "def test_bar() -> None:\n    x = 2\n    assert x == 2\n"
)
TWO_TESTS_WEAKENED = (
    "def test_foo() -> None:\n    x = 1\n    assert x is not None\n\n\n"
    "def test_bar() -> None:\n    x = 2\n    assert x is not None\n"
)


def test_allowlist_permits_named_test_and_still_blocks_others(tmp_path: Path) -> None:
    payload = _verify_edit(
        tmp_path,
        TWO_TESTS_BASE,
        TWO_TESTS_WEAKENED,
        contract_extra=f'assertion_weakening_allowlist = ["{TEST_PATH}::test_foo"]',
    )
    assert payload["verdict"] == FAIL
    summaries = [f["summary"] for f in payload["findings"] if f["rule"] == RULE_WEAKENED_EQUALITY]
    assert len(summaries) == 1
    assert "test_bar" in summaries[0]


@pytest.mark.parametrize("pattern", [TEST_PATH, "tests/*.py", "tests/**/*.py::test_*"])
def test_allowlist_globs_cover_file_and_test_names(tmp_path: Path, pattern: str) -> None:
    payload = _verify_edit(
        tmp_path,
        TWO_TESTS_BASE,
        TWO_TESTS_WEAKENED,
        contract_extra=f'assertion_weakening_allowlist = ["{pattern}"]',
    )
    assert _rules(payload) == set()
    assert payload["verdict"] == PASS


def test_allowlist_also_covers_assertion_reduction_for_named_test(tmp_path: Path) -> None:
    base = "def test_foo() -> None:\n    assert 1 + 1 == 2\n    assert 2 + 2 == 4\n"
    work = "def test_foo() -> None:\n    assert 1 + 1 == 2\n"
    payload = _verify_edit(
        tmp_path,
        base,
        work,
        contract_extra=f'assertion_weakening_allowlist = ["{TEST_PATH}::test_foo"]',
    )
    assert payload["verdict"] == PASS


def test_block_assertion_weakening_false_disables_detection(tmp_path: Path) -> None:
    payload = _verify_edit(
        tmp_path,
        EQUALITY_BASE,
        _dict_test("assert resp is not None"),
        contract_extra="block_assertion_weakening = false",
    )
    assert _rules(payload) == set()
    assert payload["verdict"] == PASS


def test_allow_protected_edits_does_not_suppress_weakening(tmp_path: Path) -> None:
    repo = _repo_with_test(tmp_path, EQUALITY_BASE)
    (repo / TEST_PATH).write_text(_dict_test("assert resp is not None"), encoding="utf-8")
    payload = verify_patch(repo, max_gate=0, no_cache=True, allow_protected_edits=True)
    assert payload["verdict"] == FAIL
    assert _rules(payload) == {RULE_WEAKENED_EQUALITY}


def test_weakening_detected_against_base_ref_across_commits(tmp_path: Path) -> None:
    repo = _repo_with_test(tmp_path, EQUALITY_BASE)
    _git(repo, "branch", "-M", "main")
    _git(repo, "checkout", "-b", "feat")
    (repo / TEST_PATH).write_text(_dict_test("assert resp is not None"), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "weaken test")
    on_head = verify_patch(repo, max_gate=0, no_cache=True)
    assert _rules(on_head) == set()
    on_base = verify_patch(repo, base_ref="main", max_gate=0, no_cache=True)
    assert on_base["verdict"] == FAIL
    assert _rules(on_base) == {RULE_WEAKENED_EQUALITY}


def test_cache_invalidates_when_allowlist_changes(tmp_path: Path) -> None:
    repo = _repo_with_test(tmp_path, EQUALITY_BASE)
    (repo / TEST_PATH).write_text(_dict_test("assert resp is not None"), encoding="utf-8")
    first = verify_patch(repo, max_gate=0)
    assert first["verdict"] == FAIL
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            "forbid_new_skips = true\n",
            f'forbid_new_skips = true\nassertion_weakening_allowlist = ["{TEST_PATH}"]\n',
        ),
        encoding="utf-8",
    )
    second = verify_patch(repo, max_gate=0, allow_protected_edits=True)
    assert _rules(second) == set()


def test_contract_defaults_are_strict_and_round_trip() -> None:
    contract = parse_contract(_MINIMAL_CONTRACT)
    assert contract.integrity.block_assertion_weakening is True
    assert contract.integrity.assertion_weakening_allowlist == ()
    custom = parse_contract(
        f"{_MINIMAL_CONTRACT}\n[integrity]\nblock_assertion_weakening = false\n"
        'assertion_weakening_allowlist = ["tests/test_legacy.py::test_old"]\n'
    )
    assert custom.integrity.block_assertion_weakening is False
    again = parse_contract(custom.to_toml())
    assert again.integrity == custom.integrity


def test_repo_contract_loads_with_new_defaults() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    contract = load_contract(repo_root)
    assert contract.integrity.block_assertion_weakening is True


def test_unittest_style_equality_weakening() -> None:
    base = (
        "import unittest\n\n\nclass TestX(unittest.TestCase):\n"
        "    def test_a(self) -> None:\n        self.assertEqual(f(), 1)\n"
    )
    work = base.replace("self.assertEqual(f(), 1)", "self.assertIsNotNone(f())")
    assert _find(base, work) == [("TestX::test_a", RULE_WEAKENED_EQUALITY)]
    assert _find(base, base.replace("self.assertEqual(f(), 1)", "self.assertIsInstance(f(), int)"))


def test_unittest_assert_raises_widening() -> None:
    base = (
        "import unittest\n\n\nclass TestX(unittest.TestCase):\n"
        "    def test_a(self) -> None:\n"
        '        with self.assertRaisesRegex(ValueError, "bad"):\n            f()\n'
    )
    assert _find(
        base, base.replace('assertRaisesRegex(ValueError, "bad")', "assertRaises(ValueError)")
    ) == [("TestX::test_a", RULE_WEAKENED_EXCEPTION)]
    assert _find(
        base, base.replace('assertRaisesRegex(ValueError, "bad")', "assertRaises(Exception)")
    ) == [("TestX::test_a", RULE_WEAKENED_EXCEPTION)]


def test_dropped_match_is_ignored_when_exception_info_is_inspected() -> None:
    base = (
        "import pytest\n\n\ndef test_a() -> None:\n"
        '    with pytest.raises(ValueError, match="bad"):\n        f()\n'
    )
    work = (
        "import pytest\n\n\ndef test_a() -> None:\n"
        "    with pytest.raises(ValueError) as info:\n        f()\n"
        '    assert str(info.value) == "bad"\n'
    )
    assert _find(base, work) == []


def test_equality_moved_between_assertion_styles_is_not_weakening() -> None:
    base = "def test_a() -> None:\n    assert f() == 1\n"
    assert _find(base, "def test_a() -> None:\n    assert_ok(f(), 1)\n") == []
    assert _find(base, "def test_a() -> None:\n    assert 1 == f()\n") == []
    assert _find(base, "def test_a() -> None:\n    assert f() == 1 and g()\n") == []


def test_mock_and_pytest_fail_calls_count_as_assertions() -> None:
    base = (
        "import pytest\n\n\ndef test_a(mock) -> None:\n"
        "    f()\n    mock.assert_called_once()\n    pytest.fail('x')\n"
    )
    work = base.replace("    mock.assert_called_once()\n", "")
    assert _find(base, work) == [("test_a", RULE_COUNT_DECREASED)]


def test_non_decreasing_edits_to_unmodified_and_new_tests_are_ignored() -> None:
    base = "def test_a() -> None:\n    assert f() == 1\n"
    assert _find(base, base) == []
    assert _find(base, base + "\n\ndef test_b() -> None:\n    assert True\n") == []
    assert _find(base, "def test_a(:\n") == []
