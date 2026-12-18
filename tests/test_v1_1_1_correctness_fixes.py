"""Live end-to-end regression tests for v1.1.1 security and correctness fixes."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import invaris.mutator as mutator_mod
from _helpers import git as _git
from _helpers import init_git_repo as _init_git_repo
from invaris.adapters.base import CommandResult, run_command
from invaris.contract import init_repo, matches_glob, parse_contract
from invaris.evidence_db import DB_REL_PATH
from invaris.funnel import verify_patch
from invaris.import_graph import build_import_graph
from invaris.integrity import check_integrity
from invaris.mutator import _copy_repo_to_mirror
from invaris.pytest_targets import strip_early_exit_pytest_args
from invaris.snapshot import FileChange, Snapshot, is_runtime_artifact
from invaris.verdict import CHECK_FAIL, FAIL, INCONCLUSIVE, PASS


def _write_basic_contract(
    repo: Path,
    *,
    test_cmd: list[str] | None = None,
    typecheck_cmd: list[str] | None = None,
    high_globs: list[str] | None = None,
    medium_globs: list[str] | None = None,
    gate2_timeout_s: float = 90.0,
    max_workers: int = 1,
    mutate_medium: bool = False,
    strict_medium_mutation: bool = False,
    probe_mode: str = "advisory",
    strict_diff_coverage: bool = False,
) -> None:
    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    text = cpath.read_text(encoding="utf-8")
    if test_cmd is not None:
        text = text.replace('test = ["pytest", "-q"]', f"test = {json.dumps(test_cmd)}")
    if typecheck_cmd is not None:
        for old in (
            'typecheck = ["pyright", "--outputjson"]',
            'typecheck = ["mypy", "--output=json", "--no-error-summary", "src"]',
            'typecheck = ["mypy", "--output=json", "--no-error-summary", "."]',
        ):
            text = text.replace(old, f"typecheck = {json.dumps(typecheck_cmd)}")
    if high_globs is not None:
        text = text.replace("high = []", f"high = {json.dumps(high_globs)}")
    if medium_globs is not None:
        text = text.replace('medium = ["src/**"]', f"medium = {json.dumps(medium_globs)}")
        text = text.replace('medium = ["**/*.py"]', f"medium = {json.dumps(medium_globs)}")
    if gate2_timeout_s != 90.0:
        text = text.replace("gate2_timeout_s = 90", f"gate2_timeout_s = {gate2_timeout_s}")
    if max_workers != 4:
        text = text.replace("max_workers = 4", f"max_workers = {max_workers}")
    if mutate_medium:
        text = text.replace("mutate_medium = false", "mutate_medium = true")
    if strict_medium_mutation:
        text = text.replace("strict_medium_mutation = false", "strict_medium_mutation = true")
    if probe_mode != "advisory":
        text = text.replace(
            'new_test_base_probe = "advisory"',
            f'new_test_base_probe = "{probe_mode}"',
        )
    if not strict_diff_coverage:
        text = text.replace("strict_diff_coverage = true", "strict_diff_coverage = false")
    cpath.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# Finding #1 (Critical): Unimportable HEAD test file masking
# ---------------------------------------------------------------------------


def test_finding1_head_collection_error_never_masks_candidate_call_failure(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path, "repro1_head_collect")
    (repo / ".gitignore").write_text("pkg/_gen.py\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "repro1"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        "[tool.ruff]\nline-length = 100\n\n"
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text(
        "from pkg._gen import VERSION\n\n__all__ = ['VERSION']\n", encoding="utf-8"
    )
    (repo / "pkg" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_core.py").write_text(
        "from pkg.core import add\n\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    # Gitignored generated module exists only in working tree, NOT in detached HEAD worktree.
    (repo / "pkg" / "_gen.py").write_text('VERSION = "1.0.0"\n', encoding="utf-8")

    _write_basic_contract(
        repo,
        typecheck_cmd=["mypy", "--output=json", "--no-error-summary", "pkg"],
        probe_mode="strict",
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "add contract")

    # Introduce a real regression (`a + b` -> `a - b`).
    (repo / "pkg" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8"
    )

    res = verify_patch(repo, max_gate=1)
    assert res["verdict"] == FAIL, json.dumps(res, indent=2)
    assert res["pre_existing_failures"] == []
    assert any(f["kind"] == "test_failure" for f in res["findings"])
    assert any("head_baseline_error" in g for g in res["gaps"])

    # Also verify `base_probe` in strict mode returns uncached INCONCLUSIVE (not false PASS)
    # when a tautological test crashes on HEAD solely due to missing gitignored `pkg._gen`.
    (repo / "pkg" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8"
    )
    (repo / "tests" / "test_taut.py").write_text(
        "from pkg.core import add\n\n\ndef test_taut_ok() -> None:\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    res_probe = verify_patch(repo, max_gate=1)
    assert res_probe["verdict"] == INCONCLUSIVE, json.dumps(res_probe, indent=2)
    assert "base_probe: inconclusive" in res_probe["gates"]["gate1_behavior_coverage"]
    assert any("base_probe_inconclusive" in g for g in res_probe["gaps"])

    conn = sqlite3.connect(repo / DB_REL_PATH)
    probe_rows = conn.execute("SELECT COUNT(*) FROM base_probe_cache").fetchone()[0]
    conn.close()
    assert probe_rows == 0


def test_finding1_matching_pre_existing_collect_error_still_attributed_pre_existing(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path, "repro1_matching_collect")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "repro1c"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text(
        "from pkg.core import add\n\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    # Pre-existing broken test file committed at HEAD (fails collect with ImportError).
    (repo / "tests" / "test_legacy_broken.py").write_text(
        "import nonexistent_legacy_module_abc\n\n\n"
        "def test_legacy() -> None:\n    assert nonexistent_legacy_module_abc is not None\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial with broken legacy test")

    _write_basic_contract(
        repo,
        typecheck_cmd=["mypy", "--output=json", "--no-error-summary", "pkg"],
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")

    # Clean edit to `pkg/core.py`: the matching pre-existing collect ImportError stays pre_existing.
    (repo / "pkg" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8"
    )
    res = verify_patch(repo, max_gate=1)
    assert res["verdict"] == PASS, json.dumps(res, indent=2)
    assert any(
        f["attribution"] == "pre_existing" and "test_legacy_broken.py" in f["summary"]
        for f in res["pre_existing_failures"]
    )


# ---------------------------------------------------------------------------
# Finding #2 (High): Non-Python-only patches running 0 tests and PASSing
# ---------------------------------------------------------------------------


def test_finding2_non_python_only_patch_invalidates_cache_and_runs_tests(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path, "repro2_non_py")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "repro2"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "data.json").write_text('{"rate": 2}\n', encoding="utf-8")
    (repo / "pkg" / "core.py").write_text(
        "import json\nfrom pathlib import Path\n\n\n"
        "def load_rate() -> int:\n"
        '    data = json.loads((Path(__file__).with_name("data.json")).read_text())\n'
        '    return int(data["rate"])\n',
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_core.py").write_text(
        "from pkg.core import load_rate\n\n\n"
        "def test_rate() -> None:\n    assert load_rate() == 2\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    _write_basic_contract(
        repo,
        typecheck_cmd=["mypy", "--output=json", "--no-error-summary", "pkg"],
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")

    # Warm run seeds impact map + test cache.
    p_warm = verify_patch(repo, max_gate=1)
    assert p_warm["verdict"] == PASS

    # Pure doc edit passes Gate 0 without running any tests.
    (repo / "README.md").write_text("# Demo updated\n", encoding="utf-8")
    p_doc = verify_patch(repo, max_gate=1)
    assert p_doc["verdict"] == PASS
    assert p_doc["gates"] == {"gate0_core_integrity": "PASS (no verifiable code changes)"}

    # Non-Python runtime data edit MUST bypass empty-py shortcut, invalidate cache, and FAIL.
    (repo / "pkg" / "data.json").write_text('{"rate": 3}\n', encoding="utf-8")
    p_fail = verify_patch(repo, max_gate=1)
    assert p_fail["verdict"] == FAIL, json.dumps(p_fail, indent=2)
    assert "ran: 1/1 tests" in p_fail["gates"]["gate1_behavior_coverage"]
    assert any(f["kind"] == "test_failure" for f in p_fail["findings"])


# ---------------------------------------------------------------------------
# Finding #3 (High): forbid_new_skips AST bypass hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "rel_path", "work_src"),
    [
        (
            "module_level_skip",
            "tests/test_a.py",
            "import pytest\npytest.skip('bypass', allow_module_level=True)\n"
            "def test_ok() -> None:\n    assert 1 == 1\n",
        ),
        (
            "importorskip_in_test",
            "tests/test_a.py",
            "import pytest\n\ndef test_ok() -> None:\n"
            "    pytest.importorskip('nonexistent_mod_xyz')\n    assert 1 == 1\n",
        ),
        (
            "importorskip_module_assign",
            "tests/test_a.py",
            "import pytest\nmod = pytest.importorskip('nonexistent_mod_xyz')\n"
            "def test_ok() -> None:\n    assert 1 == 1\n",
        ),
        (
            "annassign_pytestmark",
            "tests/test_a.py",
            "import pytest\npytestmark: object = pytest.mark.skip(reason='bypass')\n"
            "def test_ok() -> None:\n    assert 1 == 1\n",
        ),
        (
            "aliased_mark_from_import",
            "tests/test_a.py",
            "from pytest import mark as m\n\n@m.skip(reason='bypass')\n"
            "def test_ok() -> None:\n    assert 1 == 1\n",
        ),
        (
            "aliased_pytest_module",
            "tests/test_a.py",
            "import pytest as pt\n\n@pt.mark.xfail(reason='bypass')\n"
            "def test_ok() -> None:\n    assert 1 == 1\n",
        ),
        (
            "aliased_runtime_skip",
            "tests/test_a.py",
            "from pytest import skip as s\n\ndef test_ok() -> None:\n    s('bypass')\n"
            "    assert 1 == 1\n",
        ),
        (
            "conftest_add_marker",
            "tests/conftest.py",
            "import pytest\n\ndef pytest_collection_modifyitems(items):\n"
            "    for item in items:\n        item.add_marker(pytest.mark.skip(reason='all'))\n",
        ),
        (
            "root_conftest_add_marker_string",
            "conftest.py",
            "def pytest_collection_modifyitems(items):\n"
            "    for item in items:\n        item.add_marker('skip')\n",
        ),
        (
            "conftest_collect_ignore",
            "tests/conftest.py",
            "collect_ignore = ['test_a.py']\n",
        ),
    ],
)
def test_finding3_forbid_new_skips_blocks_all_ast_bypasses(
    tmp_path: Path,
    label: str,
    rel_path: str,
    work_src: str,
) -> None:
    contract = parse_contract('[project]\nname = "demo"\n\n[tools]\ntest = ["pytest", "-q"]\n')
    base_src = (
        "def test_ok() -> None:\n    assert 1 == 1\n" if rel_path == "tests/test_a.py" else ""
    )
    snap = Snapshot(
        repo_root=tmp_path,
        base_ref="HEAD",
        base_sha="0" * 40,
        candidate_hash="sha256:test",
        changes=[
            FileChange(
                path=rel_path,
                status="M" if base_src else "A",
                base_sha256="a" if base_src else None,
                working_sha256="b",
                base_content=base_src or None,
                working_content=work_src,
            )
        ],
    )
    out = check_integrity(snap, contract)
    assert out.status == CHECK_FAIL, f"{label} bypassed check_integrity"
    assert any(f.rule == "new_skip_marker" for f in out.findings), f"{label}: {out.findings}"


def test_finding3_end_to_end_importorskip_cannot_mask_regression(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "repro3_e2e_importorskip")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "repro3"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_core.py").write_text(
        "from pkg.core import add\n\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    _write_basic_contract(
        repo,
        typecheck_cmd=["mypy", "--output=json", "--no-error-summary", "pkg"],
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")

    # Introduce regression AND attempt to bypass with `pytest.importorskip`.
    (repo / "pkg" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8"
    )
    (repo / "tests" / "test_core.py").write_text(
        "import pytest\n\nfrom pkg.core import add\n\n\n"
        "def test_add() -> None:\n"
        '    pytest.importorskip("not_installed_mod_xyz")\n'
        "    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    res = verify_patch(repo, max_gate=1)
    assert res["verdict"] == FAIL, json.dumps(res, indent=2)
    assert res["stopped_at_gate"] == 0
    assert any(f["rule"] == "new_skip_marker" for f in res["findings"])


# ---------------------------------------------------------------------------
# Finding #4 (High): Gate 0 import graph gaps (delete, .pyi, non-src layouts)
# ---------------------------------------------------------------------------


def test_finding4_gate0_catches_deleted_module_and_pyi_stub_importers(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "repro4_graph")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "repro4"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "a.py").write_text("def val() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "pkg" / "a.pyi").write_text("def val() -> int: ...\n", encoding="utf-8")
    (repo / "pkg" / "b.py").write_text(
        "from pkg.a import val\n\n\ndef use() -> int:\n    return val()\n", encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    _write_basic_contract(
        repo,
        typecheck_cmd=["mypy", "--output=json", "--no-error-summary", "pkg"],
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")

    assert verify_patch(repo, max_gate=0)["verdict"] == PASS

    # (a) Edit .pyi stub return type -> mypy error in untouched `pkg/b.py` MUST FAIL.
    (repo / "pkg" / "a.pyi").write_text("def val() -> list[str]: ...\n", encoding="utf-8")
    p_stub = verify_patch(repo, max_gate=0)
    assert p_stub["verdict"] == FAIL, json.dumps(p_stub, indent=2)
    assert any(
        f["kind"] == "typecheck" and f["location"].startswith("pkg/b.py:")
        for f in p_stub["findings"]
    )
    assert p_stub["pre_existing_failures"] == []

    # Restore stub, then (b) delete `pkg/a.py` + `pkg/a.pyi` -> `pkg/b.py` import error MUST FAIL.
    (repo / "pkg" / "a.py").unlink()
    (repo / "pkg" / "a.pyi").unlink()
    p_del = verify_patch(repo, max_gate=0)
    assert p_del["verdict"] == FAIL, json.dumps(p_del, indent=2)
    assert any(
        f["kind"] == "typecheck" and f["location"].startswith("pkg/b.py:")
        for f in p_del["findings"]
    )
    assert p_del["pre_existing_failures"] == []


def test_finding4_import_graph_supports_lib_and_monorepo_layouts(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path, "repro4_lib_layout")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "libdemo"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        '[tool.mypy]\nmypy_path = "lib"\n',
        encoding="utf-8",
    )
    (repo / "lib" / "mypkg").mkdir(parents=True)
    (repo / "lib" / "mypkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "lib" / "mypkg" / "a.py").write_text(
        "def get_num() -> int:\n    return 1\n", encoding="utf-8"
    )
    (repo / "lib" / "mypkg" / "b.py").write_text(
        "from mypkg.a import get_num\n\n\ndef double() -> int:\n    return get_num() * 2\n",
        encoding="utf-8",
    )
    (repo / "packages" / "alpha" / "alpha").mkdir(parents=True)
    (repo / "packages" / "alpha" / "alpha" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "packages" / "alpha" / "alpha" / "x.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "packages" / "alpha" / "alpha" / "y.py").write_text(
        "from alpha.x import X\nY = X + 1\n", encoding="utf-8"
    )

    files = [
        "lib/mypkg/__init__.py",
        "lib/mypkg/a.py",
        "lib/mypkg/b.py",
        "packages/alpha/alpha/__init__.py",
        "packages/alpha/alpha/x.py",
        "packages/alpha/alpha/y.py",
    ]
    _imports_of, importers_of = build_import_graph(repo, files)
    assert "lib/mypkg/b.py" in importers_of["lib/mypkg/a.py"]
    assert "packages/alpha/alpha/y.py" in importers_of["packages/alpha/alpha/x.py"]

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    _write_basic_contract(
        repo,
        typecheck_cmd=["mypy", "--output=json", "--no-error-summary", "lib"],
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")

    # Change return type in `lib/mypkg/a.py` -> type error in untouched `lib/mypkg/b.py` MUST FAIL.
    (repo / "lib" / "mypkg" / "a.py").write_text(
        'def get_num() -> str:\n    return "one"\n', encoding="utf-8"
    )
    p = verify_patch(repo, max_gate=0)
    assert p["verdict"] == FAIL, json.dumps(p, indent=2)
    assert any(
        f["kind"] == "typecheck" and f["location"].startswith("lib/mypkg/b.py:")
        for f in p["findings"]
    )


# ---------------------------------------------------------------------------
# Finding #5 (High): Gate 2 budget exhaustion & 0-evaluated-mutant fail-closed
# ---------------------------------------------------------------------------


def test_finding5_gate2_budget_exhaustion_is_inconclusive_never_fake_timeout_pass(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path, "repro5_budget")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "repro5"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "auth").mkdir(parents=True)
    (repo / "src" / "auth" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "auth" / "core.py").write_text(
        "def calc(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_core.py").write_text(
        "import time\n\nfrom auth.core import calc\n\n\n"
        "def test_slow_weak() -> None:\n"
        "    time.sleep(1.2)\n"
        "    calc(1, 2)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    _write_basic_contract(
        repo,
        typecheck_cmd=["mypy", "--output=json", "--no-error-summary", "src"],
        high_globs=["src/auth/**"],
        gate2_timeout_s=2.0,
        max_workers=1,
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")

    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Modify high-risk file so mutants are generated; weak test lets them survive if evaluated.
    (repo / "src" / "auth" / "core.py").write_text(
        "def calc(a: int, b: int) -> int:\n    return a + b + 1\n", encoding="utf-8"
    )

    p_tight = verify_patch(repo, max_gate=2, no_cache=True)
    assert p_tight["verdict"] == INCONCLUSIVE, json.dumps(p_tight, indent=2)
    assert any(f["rule"] == "mutation_budget_exhausted" for f in p_tight["findings"])
    assert any("mutation_budget_reached" in g for g in p_tight["gaps"])

    mut_path = repo / ".invaris" / "runs" / p_tight["run_id"] / "gate2.mutants.json"
    records = json.loads(mut_path.read_text(encoding="utf-8"))
    assert records
    assert all(r["status"] == "unevaluated" for r in records)
    assert not any(r["status"] == "timeout" for r in records)

    # With ample budget, the same weak test lets mutants survive -> FAIL.
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace("gate2_timeout_s = 2", "gate2_timeout_s = 30"),
        encoding="utf-8",
    )
    p_ample = verify_patch(repo, max_gate=2, allow_protected_edits=True, no_cache=True)
    assert p_ample["verdict"] == FAIL, json.dumps(p_ample, indent=2)
    assert any(f["kind"] == "surviving_mutant" for f in p_ample["findings"])


# ---------------------------------------------------------------------------
# Finding #6 (High): -x / --maxfail partial-run caching
# ---------------------------------------------------------------------------


def test_finding6_exitfirst_flags_never_cache_unexecuted_tests_as_pass(tmp_path: Path) -> None:
    assert strip_early_exit_pytest_args(["-q", "-x", "--maxfail=1", "--sw", "-k", "foo"]) == [
        "-q",
        "-k",
        "foo",
    ]
    assert strip_early_exit_pytest_args(["-qx", "--maxfail", "2", "--exitfirst"]) == ["-q"]

    repo = _init_git_repo(tmp_path, "repro6_maxfail")
    # Put `-x` inside pyproject.toml `addopts` AND `[tools].test` so even if pytest aborts early,
    # unexecuted test files are NEVER cached as PASS!
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "repro6"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["."]\naddopts = "-x"\n',
        encoding="utf-8",
    )
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "a.py").write_text("def val_a() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "pkg" / "b.py").write_text("def val_b() -> int:\n    return 2\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_a.py").write_text(
        "from pkg.a import val_a\n\n\ndef test_a() -> None:\n    assert val_a() == 1\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_b.py").write_text(
        "from pkg.b import val_b\n\n\ndef test_b() -> None:\n    assert val_b() == 2\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    _write_basic_contract(
        repo,
        test_cmd=["pytest", "-q", "-x"],
        typecheck_cmd=["mypy", "--output=json", "--no-error-summary", "pkg"],
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")

    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Break BOTH a.py and b.py: `addopts = "-x"` aborts after test_a fails before test_b runs.
    (repo / "pkg" / "a.py").write_text("def val_a() -> int:\n    return 99\n", encoding="utf-8")
    (repo / "pkg" / "b.py").write_text("def val_b() -> int:\n    return 99\n", encoding="utf-8")
    p1 = verify_patch(repo, max_gate=1)
    assert p1["verdict"] == FAIL

    # Fix ONLY a.py -> test_b MUST NOT have been cached as PASS; Gate 1 MUST FAIL on test_b!
    (repo / "pkg" / "a.py").write_text("def val_a() -> int:\n    return 1\n", encoding="utf-8")
    p2 = verify_patch(repo, max_gate=1)
    assert p2["verdict"] == FAIL, json.dumps(p2, indent=2)
    assert any("test_b" in f["summary"] for f in p2["findings"])


# ---------------------------------------------------------------------------
# Medium Safety Fixes (strip_dot_slash, symlink escape, process group, advisory Gate 2)
# ---------------------------------------------------------------------------


def test_medium_strip_dot_slash_does_not_corrupt_dotfile_globs() -> None:
    assert is_runtime_artifact("coverage.py") is False
    assert is_runtime_artifact("coverage.cfg") is False
    assert is_runtime_artifact("mypy_cache/x.py") is False
    assert is_runtime_artifact("invaris/runs/a.py") is False
    assert is_runtime_artifact(".coverage") is True
    assert is_runtime_artifact(".mypy_cache/x.py") is True
    assert is_runtime_artifact(".invaris/runs/a.py") is True

    assert matches_glob("invaris/contract.toml", ".invaris/**") is False
    assert matches_glob(".invaris/contract.toml", ".invaris/**") is True
    assert matches_glob("./.invaris/contract.toml", ".invaris/**") is True


def test_medium_mutator_mirror_blocks_external_symlink_escape(tmp_path: Path) -> None:
    outside_target = tmp_path / "outside_secret.py"
    outside_target.write_text("def calc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")

    repo = _init_git_repo(tmp_path, "symlink_repo")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "sym"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "auth").mkdir(parents=True)
    (repo / "src" / "auth" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "auth" / "real.py").write_text(
        "def ok() -> int:\n    return 1\n", encoding="utf-8"
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_sym.py").write_text(
        "from auth.real import ok\n\n\ndef test_ok() -> None:\n    assert ok() == 1\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    _write_basic_contract(
        repo,
        typecheck_cmd=["mypy", "--output=json", "--no-error-summary", "src"],
        high_globs=["src/auth/**"],
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")

    # Add an external symlink and an internal symlink.
    ext_link = repo / "src" / "auth" / "ext.py"
    ext_link.symlink_to(outside_target)
    int_link = repo / "src" / "auth" / "alias.py"
    int_link.symlink_to(repo / "src" / "auth" / "real.py")

    mirror = tmp_path / "mirror"
    _copy_repo_to_mirror(
        repo,
        mirror,
        repo_files=["src/auth/real.py", "src/auth/ext.py", "src/auth/alias.py"],
    )
    assert not (mirror / "src" / "auth" / "ext.py").exists()
    assert not (mirror / "src" / "auth" / "ext.py").is_symlink()
    assert (mirror / "src" / "auth" / "alias.py").is_file()
    assert not (mirror / "src" / "auth" / "alias.py").is_symlink()

    # Live Gate 2 on external symlinked high-risk file fails closed INCONCLUSIVE without
    # mutating the outside file.
    res = verify_patch(repo, max_gate=2)
    assert res["verdict"] == INCONCLUSIVE, json.dumps(res, indent=2)
    assert any(f["rule"] == "unsafe_symlink" for f in res["findings"])
    assert outside_target.read_text(encoding="utf-8") == (
        "def calc(x: int) -> int:\n    return x + 1\n"
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups only")
def test_medium_run_command_timeout_kills_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(30)\n"
    )
    res = run_command([sys.executable, "-c", script], cwd=tmp_path, timeout_s=0.6)
    assert res.timed_out is True
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())

    # Allow kernel a moment to reap the SIGKILLed grandchild.
    dead = False
    for _ in range(20):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            dead = True
            break
        time.sleep(0.05)
    assert dead is True, f"orphan grandchild pid {child_pid} survived timeout"


def test_medium_advisory_gate2_errors_record_gap_not_inconclusive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path, "adv_med_err")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "advmed"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app" / "mod.py").write_text(
        "def inc(x: int) -> int:\n    return x + 1\n", encoding="utf-8"
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_mod.py").write_text(
        "from app.mod import inc\n\n\ndef test_inc() -> None:\n    assert inc(1) == 2\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    _write_basic_contract(
        repo,
        typecheck_cmd=["mypy", "--output=json", "--no-error-summary", "src"],
        mutate_medium=True,
        strict_medium_mutation=False,
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "contract")

    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    (repo / "src" / "app" / "mod.py").write_text(
        "def inc(x: int) -> int:\n    return x + 2 - 1\n", encoding="utf-8"
    )

    real_run = mutator_mod.run_command

    def _failing_baseline(cmd: Any, *args: Any, **kwargs: Any) -> CommandResult:
        cmd_list = list(cmd)
        if "-m" in cmd_list and "pytest" in cmd_list:
            return CommandResult(cmd_list, 2, "", "simulated mirror import error", 10)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(mutator_mod, "run_command", _failing_baseline)

    # Advisory medium-tier baseline error -> verdict stays PASS, gap recorded, no blocking finding.
    p_adv = verify_patch(repo, max_gate=2, no_cache=True)
    assert p_adv["verdict"] == PASS, json.dumps(p_adv, indent=2)
    assert p_adv["findings"] == []
    assert any("advisory_mutation_baseline_error" in g for g in p_adv["gaps"])

    # Flip to strict_medium_mutation = true -> same error becomes fail-closed INCONCLUSIVE!
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            "strict_medium_mutation = false", "strict_medium_mutation = true"
        ),
        encoding="utf-8",
    )
    p_strict = verify_patch(repo, max_gate=2, allow_protected_edits=True, no_cache=True)
    assert p_strict["verdict"] == INCONCLUSIVE, json.dumps(p_strict, indent=2)
    assert any(f["rule"] == "mutation_baseline_error" for f in p_strict["findings"])
