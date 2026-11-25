"""v1.0 release polish & packaging tests.

Verifies:
1. Parallel Gate 2 mutation runner (`gate2.max_workers` default 4, backward compatibility,
   deterministic sorted findings identical to `max_workers=1`, untouched working tree, full
   temp mirror cleanup, non-overlapping wall-clock `invaris_overhead_ms >= 0`, deadline cap).
2. Scoped Gate 0 `ruff format` & reproducer hygiene (changed `.py`/`.pyi` files only when
   Ruff config is unchanged, ignoring untouched unformatted files, scoped fix/check paths
   in findings and `invaris repro`, full-repo fallback on empty diff or Ruff config change).
3. v1.0 packaging, CLI `--version` / clean `--help`, and
   isolated wheel build + install smoke test with zero third-party runtime dependencies.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import invaris.contract as contract_mod
from invaris import __version__
from invaris.adapters.base import resolve_command
from invaris.adapters.ruff import _build_format_argv
from invaris.cli import main as cli_main
from invaris.contract import (
    ContractError,
    init_repo,
    load_contract,
    parse_contract,
    resolve_repo_tool,
)
from invaris.funnel import verify_patch
from invaris.mutator import _merged_wall_ms
from invaris.verdict import FAIL, PASS

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def _snapshot_tree_hashes(repo: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(repo.rglob("*")):
        rel = p.relative_to(repo).as_posix()
        if (
            not p.is_file()
            or rel.startswith(
                (".git/", ".invaris/", ".mypy_cache/", ".pytest_cache/", ".ruff_cache/")
            )
            or "__pycache__" in p.parts
        ):
            continue
        out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _make_multi_file_high_risk_repo(tmp_path: Path, name: str = "par_repo") -> Path:
    repo = _init_git_repo(tmp_path, name)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "par"\nversion = "0.1.0"\n'
        "[tool.ruff]\nline-length = 100\n"
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    pkg = repo / "src" / "par"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "alpha.py").write_text(
        "def check_alpha(x: int, limit: int) -> int:\n"
        "    if x < limit:\n"
        "        return x + 1\n"
        "    return limit\n",
        encoding="utf-8",
    )
    (pkg / "beta.py").write_text(
        "def check_beta(flag: bool, n: int) -> int:\n"
        "    if flag and n > 0:\n"
        "        return n * 2\n"
        "    return 0\n",
        encoding="utf-8",
    )
    tdir = repo / "tests"
    tdir.mkdir()
    (tdir / "test_par.py").write_text(
        "from par.alpha import check_alpha\n"
        "from par.beta import check_beta\n\n\n"
        "def test_alpha_basic() -> None:\n"
        "    assert check_alpha(1, 5) == 2\n"
        "    assert check_alpha(10, 5) == 5\n\n\n"
        "def test_beta_basic() -> None:\n"
        "    assert check_beta(True, 3) == 6\n"
        "    assert check_beta(False, 3) == 0\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    ctext = cpath.read_text(encoding="utf-8")
    ctext = ctext.replace("high = []", 'high = ["src/par/**"]')
    ctext = ctext.replace(
        'typecheck = ["pyright", "--outputjson"]',
        'typecheck = ["mypy", "--output=json", "--no-error-summary", "src"]',
    )
    cpath.write_text(ctext, encoding="utf-8")
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "init invaris")
    return repo


# ---------------------------------------------------------------------------
# 1. Contract `gate2.max_workers` & Parallel Gate 2 Runner
# ---------------------------------------------------------------------------


def test_contract_gate2_max_workers_default_roundtrip_and_validation() -> None:
    legacy_toml = '[project]\nname = "demo"\n\n[tools]\ntest = ["pytest", "-q"]\n'
    c_default = parse_contract(legacy_toml)
    assert c_default.gate2.max_workers == 4

    rendered = c_default.to_toml()
    assert "max_workers = 4" in rendered
    assert parse_contract(rendered).gate2.max_workers == 4

    custom = parse_contract(legacy_toml + "\n[gate2]\nmax_workers = 1\n")
    assert custom.gate2.max_workers == 1

    for bad in ("0", "-3", "true", '"4"', "2.5"):
        with pytest.raises(ContractError, match="max_workers"):
            parse_contract(legacy_toml + f"\n[gate2]\nmax_workers = {bad}\n")


def test_merged_wall_ms_handles_disjoint_and_overlapping_intervals() -> None:
    assert _merged_wall_ms([]) == 0
    # Disjoint intervals: sum identically (max_workers=1)
    assert _merged_wall_ms([(1.0, 1.5), (2.0, 2.25)]) == 750
    # Overlapping concurrent intervals: union, never double-counted
    assert _merged_wall_ms([(1.0, 3.0), (1.2, 2.8), (2.5, 4.0)]) == 3000
    # Unordered + zero-length intervals
    assert _merged_wall_ms([(5.0, 6.0), (2.0, 2.0), (1.0, 2.5), (2.0, 3.0)]) == 3000


def test_parallel_gate2_matches_serial_cleans_mirrors_and_preserves_overhead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_multi_file_high_risk_repo(tmp_path)
    # Seed impact map cleanly
    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Edit BOTH high-risk files so multiple mutants across 2 files are generated & evaluated,
    # including surviving boundary mutants (`x <= limit` vs `<`, `n >= 0` vs `>`).
    (repo / "src" / "par" / "alpha.py").write_text(
        "def check_alpha(x: int, limit: int) -> int:\n"
        "    if x <= limit:\n"
        "        return x + 1\n"
        "    return limit\n",
        encoding="utf-8",
    )
    (repo / "src" / "par" / "beta.py").write_text(
        "def check_beta(flag: bool, n: int) -> int:\n"
        "    if flag and n >= 0:\n"
        "        return n * 2\n"
        "    return 0\n",
        encoding="utf-8",
    )

    before_hashes = _snapshot_tree_hashes(repo)
    created_mut_dirs: list[Path] = []
    orig_mkdtemp = tempfile.mkdtemp

    def _track_mkdtemp(*args: object, **kwargs: object) -> str:
        path_str = orig_mkdtemp(*args, **kwargs)  # type: ignore[arg-type]
        if Path(path_str).name.startswith("invaris-mut-"):
            created_mut_dirs.append(Path(path_str))
        return path_str

    monkeypatch.setattr(tempfile, "mkdtemp", _track_mkdtemp)

    # Run with max_workers = 1
    cpath = repo / ".invaris" / "contract.toml"
    base_contract_text = cpath.read_text(encoding="utf-8")
    cpath.write_text(
        base_contract_text.replace("max_workers = 4", "max_workers = 1"), encoding="utf-8"
    )
    res1 = verify_patch(repo, max_gate=2, no_cache=True, allow_protected_edits=True)
    muts1 = json.loads(
        (repo / ".invaris" / "runs" / res1["run_id"] / "gate2.mutants.json").read_text(
            encoding="utf-8"
        )
    )

    # Run with max_workers = 4
    cpath.write_text(base_contract_text, encoding="utf-8")
    assert load_contract(repo).gate2.max_workers == 4
    res4 = verify_patch(repo, max_gate=2, no_cache=True, allow_protected_edits=True)
    muts4 = json.loads(
        (repo / ".invaris" / "runs" / res4["run_id"] / "gate2.mutants.json").read_text(
            encoding="utf-8"
        )
    )

    assert res1["verdict"] == FAIL
    assert res4["verdict"] == FAIL

    # Findings must match identically in deterministic order
    def _norm_findings(payload: dict) -> list[tuple[str, str, str, str]]:
        return [(f["kind"], f["location"], f["rule"], f["summary"]) for f in payload["findings"]]

    assert _norm_findings(res4) == _norm_findings(res1)
    assert len(muts4) == len(muts1) >= 6

    # Mutant records must be deterministically sorted by (file_path, line_no, operator, original)
    keys4 = [
        (r["file_path"], r["line_no"], r["operator"], r["original_snippet"], r["status"])
        for r in muts4
    ]
    keys1 = [
        (r["file_path"], r["line_no"], r["operator"], r["original_snippet"], r["status"])
        for r in muts1
    ]
    assert keys4 == keys1
    assert [k[:4] for k in keys4] == sorted(k[:4] for k in keys4)

    # Working tree untouched (excluding .invaris)
    assert _snapshot_tree_hashes(repo) == before_hashes

    # All worker temp mirror directories created and fully cleaned up in finally
    assert len(created_mut_dirs) == 2
    for d in created_mut_dirs:
        assert not d.exists(), f"leaked Gate 2 temp mirror directory: {d}"

    # Telemetry invariants under both serial and parallel execution
    for res in (res1, res4):
        tel = res["telemetry"]
        assert tel["invaris_overhead_ms"] >= 0
        assert tel["tool_elapsed_ms"] >= 0
        assert tel["tool_elapsed_ms"] + tel["invaris_overhead_ms"] == tel["elapsed_ms"]


def test_parallel_gate2_shared_deadline_emits_budget_gap_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_multi_file_high_risk_repo(tmp_path, "deadline_repo")
    (repo / "tests" / "test_par.py").write_text(
        "import time\n\n"
        "from par.alpha import check_alpha\n"
        "from par.beta import check_beta\n\n\n"
        "def test_slow_alpha() -> None:\n"
        "    time.sleep(0.6)\n"
        "    assert check_alpha(1, 5) == 2\n"
        "    assert check_alpha(10, 5) == 5\n\n\n"
        "def test_slow_beta() -> None:\n"
        "    time.sleep(0.6)\n"
        "    assert check_beta(True, 3) == 6\n"
        "    assert check_beta(False, 3) == 0\n",
        encoding="utf-8",
    )
    cpath = repo / ".invaris" / "contract.toml"
    ctext = cpath.read_text(encoding="utf-8").replace(
        "gate2_timeout_s = 90", "gate2_timeout_s = 1.8"
    )
    cpath.write_text(ctext, encoding="utf-8")
    _git(repo, "add", "tests/test_par.py", ".invaris/contract.toml")
    _git(repo, "commit", "-m", "slow tests + tight gate2 deadline")

    assert verify_patch(repo, max_gate=1)["verdict"] == PASS

    # Modify both files to produce many mutants (~15+) so the 2s deadline triggers mid-pool
    (repo / "src" / "par" / "alpha.py").write_text(
        "def check_alpha(x: int, limit: int) -> int:\n"
        "    if x < limit:\n"
        "        y = x + 1\n"
        "        return y + 0\n"
        "    return limit - 0\n",
        encoding="utf-8",
    )
    (repo / "src" / "par" / "beta.py").write_text(
        "def check_beta(flag: bool, n: int) -> int:\n"
        "    if flag and n > 0:\n"
        "        return n * 2 + 0\n"
        "    return 0\n",
        encoding="utf-8",
    )

    created_mut_dirs: list[Path] = []
    orig_mkdtemp = tempfile.mkdtemp

    def _track(*args: object, **kwargs: object) -> str:
        p = orig_mkdtemp(*args, **kwargs)  # type: ignore[arg-type]
        if Path(p).name.startswith("invaris-mut-"):
            created_mut_dirs.append(Path(p))
        return p

    monkeypatch.setattr(tempfile, "mkdtemp", _track)

    res = verify_patch(repo, max_gate=2, no_cache=True)
    assert any("mutation_budget_reached" in g for g in res["gaps"])
    assert res["telemetry"]["invaris_overhead_ms"] >= 0
    assert created_mut_dirs and all(not d.exists() for d in created_mut_dirs)


# ---------------------------------------------------------------------------
# 2. Scoped Gate 0 `ruff format` & Reproducer Hygiene
# ---------------------------------------------------------------------------


def test_build_format_argv_scoping_and_full_repo_fallback() -> None:
    assert _build_format_argv(("ruff", "format", "--check"), ["src/a.py", "tests/test_a.py"]) == [
        "ruff",
        "format",
        "--check",
        "--output-format=json",
        "src/a.py",
        "tests/test_a.py",
    ]
    assert _build_format_argv(("ruff", "format", "--check", "src", "tests"), ["src/a.py"]) == [
        "ruff",
        "format",
        "--check",
        "--output-format=json",
        "src/a.py",
    ]
    assert _build_format_argv(("ruff", "format", "--check"), None) == [
        "ruff",
        "format",
        "--check",
        "--output-format=json",
        ".",
    ]


def test_scoped_ruff_format_ignores_untouched_messy_files_and_scopes_reproducer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _init_git_repo(tmp_path, "fmt_scope_repo")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "fmtscope"\nversion = "0.1.0"\n[tool.ruff]\nline-length = 88\n',
        encoding="utf-8",
    )
    pkg = repo / "src" / "fmtscope"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    # Pre-existing poorly formatted file committed at HEAD (must be ignored on unrelated patches)
    (pkg / "untouched_messy.py").write_text(
        "def legacy(a:int,b:int)->int:\n    return a+b\n",
        encoding="utf-8",
    )
    (pkg / "clean_mod.py").write_text(
        "def inc(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial with pre-existing messy file")

    init_repo(repo, scaffold_tach=False)
    cpath = repo / ".invaris" / "contract.toml"
    cpath.write_text(
        cpath.read_text(encoding="utf-8").replace(
            'typecheck = ["pyright", "--outputjson"]',
            'typecheck = ["mypy", "--output=json", "--no-error-summary", "src"]',
        ),
        encoding="utf-8",
    )
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "invaris init")

    # (a) Clean edit to `clean_mod.py` -> PASS (untouched_messy.py is NOT flagged)
    (pkg / "clean_mod.py").write_text(
        "def inc(x: int) -> int:\n    return x + 2\n",
        encoding="utf-8",
    )
    r_clean = verify_patch(repo, max_gate=0)
    assert r_clean["verdict"] == PASS
    assert r_clean["findings"] == []

    # (b) Poorly formatted edit to `clean_mod.py` -> FAIL ONLY on `clean_mod.py` with scoped repro
    (pkg / "clean_mod.py").write_text(
        "def inc(x:int)->int:\n    return x+2\n",
        encoding="utf-8",
    )
    r_bad = verify_patch(repo, max_gate=0)
    assert r_bad["verdict"] == FAIL
    fmt_findings = [f for f in r_bad["findings"] if f["kind"] == "format"]
    assert len(fmt_findings) == 1
    f0 = fmt_findings[0]
    assert f0["location"].startswith("src/fmtscope/clean_mod.py:")
    assert "untouched_messy.py" not in json.dumps(r_bad["findings"])
    assert "ruff format src/fmtscope/clean_mod.py" in f0["summary"]
    assert f0["reproducer"].startswith(f"invaris repro {r_bad['run_id']} ")
    assert "src/fmtscope/clean_mod.py" in f0["reproducer"]

    # `invaris repro --json` exposes scoped `minimal_command`
    rc = cli_main(["repro", r_bad["run_id"], f0["id"], "--repo", str(repo), "--json"])
    assert rc == 0
    repro_data = json.loads(capsys.readouterr().out)
    assert repro_data["minimal_command"] == "ruff format --check src/fmtscope/clean_mod.py"

    # (c) Revert `clean_mod.py` -> empty diff triggers full-repo `ruff format --check .`
    _git(repo, "checkout", "--", "src/fmtscope/clean_mod.py")
    r_full = verify_patch(repo, max_gate=0)
    assert r_full["verdict"] == FAIL
    assert any(
        f["kind"] == "format" and f["location"].startswith("src/fmtscope/untouched_messy.py:")
        for f in r_full["findings"]
    )

    # (d) Modifying pyproject.toml (Ruff config) also triggers full-repo check
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "fmtscope"\nversion = "0.1.0"\n[tool.ruff]\nline-length = 90\n',
        encoding="utf-8",
    )
    r_cfg = verify_patch(repo, max_gate=0, allow_protected_edits=True)
    assert r_cfg["verdict"] == FAIL
    assert any(
        f["kind"] == "format" and f["location"].startswith("src/fmtscope/untouched_messy.py:")
        for f in r_cfg["findings"]
    )


# ---------------------------------------------------------------------------
# 3. v1.0 CLI Polish & Isolated Wheel Build / Install Smoke Test
# ---------------------------------------------------------------------------


def test_cli_version_and_clean_v1_help(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert __version__ == "1.0.0"

    with pytest.raises(SystemExit) as exc_v:
        cli_main(["--version"])
    assert exc_v.value.code == 0
    assert capsys.readouterr().out.strip() == "invaris 1.0.0"

    with pytest.raises(SystemExit) as exc_h:
        cli_main(["--help"])
    assert exc_h.value.code == 0
    help_out = capsys.readouterr().out
    assert "==SUPPRESS==" not in help_out
    for cmd in ("init", "sync", "verify", "query", "repro", "stats", "guard", "mcp"):
        assert cmd in help_out

    with pytest.raises(SystemExit) as exc_sub:
        cli_main(["verify", "--help"])
    assert exc_sub.value.code == 0
    assert "--max-gate" in capsys.readouterr().out


def _find_uv() -> str:
    found = shutil.which("uv")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "uv"
    if candidate.is_file():
        return str(candidate)
    pytest.skip("`uv` not available for isolated wheel build smoke test")


def test_isolated_wheel_build_and_zero_dep_install_smoke(tmp_path: Path) -> None:
    uv = _find_uv()
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()

    build = subprocess.run(
        [uv, "build", "--wheel", "--out-dir", str(dist_dir)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, f"wheel build failed:\n{build.stdout}\n{build.stderr}"
    wheels = list(dist_dir.glob("invaris-1.0.0-*.whl"))
    assert len(wheels) == 1, f"expected single invaris-1.0.0 wheel, got {wheels}"
    wheel_path = wheels[0]

    # Create a completely isolated temporary venv with ZERO third-party deps
    venv_dir = tmp_path / "clean-venv"
    subprocess.run(
        [uv, "venv", "--python", sys.executable, str(venv_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    venv_py = venv_dir / "bin" / "python"
    invaris_bin = venv_dir / "bin" / "invaris"

    # Install ONLY the built wheel (`--no-deps` proves zero runtime dependencies)
    inst = subprocess.run(
        [uv, "pip", "install", "--python", str(venv_py), "--no-deps", str(wheel_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert inst.returncode == 0, f"wheel install failed:\n{inst.stdout}\n{inst.stderr}"
    assert invaris_bin.is_file()

    # Verify package metadata declares zero runtime dependencies
    meta = subprocess.run(
        [
            str(venv_py),
            "-c",
            (
                "import importlib.metadata as m, json; "
                "reqs = [r for r in (m.requires('invaris') or []) if 'extra ==' not in r]; "
                "print(json.dumps({'version': m.version('invaris'), 'runtime_deps': reqs}))"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    meta_info = json.loads(meta.stdout)
    assert meta_info == {"version": "1.0.0", "runtime_deps": []}

    clean_env = {"PATH": f"{venv_dir / 'bin'}:{os.environ.get('PATH', '')}"}

    # 1. invaris --version
    r_ver = subprocess.run(
        [str(invaris_bin), "--version"],
        capture_output=True,
        text=True,
        env=clean_env,
        check=False,
    )
    assert r_ver.returncode == 0
    assert r_ver.stdout.strip() == "invaris 1.0.0"

    # 2. invaris --help
    r_help = subprocess.run(
        [str(invaris_bin), "--help"],
        capture_output=True,
        text=True,
        env=clean_env,
        check=False,
    )
    assert r_help.returncode == 0
    for cmd in ("init", "sync", "verify", "query", "repro", "stats", "guard", "mcp"):
        assert cmd in r_help.stdout

    # 3. invaris init in a clean git repo
    smoke_repo = _init_git_repo(tmp_path, "wheel_smoke_repo")
    (smoke_repo / "pyproject.toml").write_text(
        '[project]\nname = "smoke"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    r_init = subprocess.run(
        [str(invaris_bin), "init", "--repo", str(smoke_repo), "--no-tach", "--json"],
        capture_output=True,
        text=True,
        env=clean_env,
        check=False,
    )
    assert r_init.returncode == 0, r_init.stderr
    init_data = json.loads(r_init.stdout)
    assert init_data["project"] == "smoke"
    contract_txt = (smoke_repo / ".invaris" / "contract.toml").read_text(encoding="utf-8")
    assert "max_workers = 4" in contract_txt

    # 4. invaris mcp JSON-RPC `initialize` + `tools/list` over stdio
    rpc_input = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            }
        )
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        + "\n"
    )
    r_mcp = subprocess.run(
        [str(invaris_bin), "mcp"],
        input=rpc_input,
        capture_output=True,
        text=True,
        env=clean_env,
        check=False,
    )
    assert r_mcp.returncode == 0, r_mcp.stderr
    lines = [ln for ln in r_mcp.stdout.splitlines() if ln.strip()]
    assert len(lines) == 2
    init_resp = json.loads(lines[0])
    tools_resp = json.loads(lines[1])
    assert init_resp["result"]["serverInfo"] == {"name": "invaris", "version": "1.0.0"}
    tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
    assert tool_names == ["verify_patch", "query_evidence", "get_roi_stats"]


# ---------------------------------------------------------------------------
# 4. Repo-Venv Tool Resolution & `invaris init` First-Run UX
# ---------------------------------------------------------------------------


def _make_stub_exe(path: Path, body: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _real_dev_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    candidate = Path(sys.executable).parent / name
    assert candidate.is_file(), (
        f"dev tool {name!r} not found in PATH or {Path(sys.executable).parent}"
    )
    return str(candidate)


def test_init_detects_repo_venv_tools_before_path_and_formats_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Simulate an isolated `uv tool install invaris` environment with NO dev tools on PATH
    # and NO dev tools in `sys.executable`'s bin directory.
    empty_tool_env = tmp_path / "isolated-invaris-env" / "bin"
    empty_py = _make_stub_exe(empty_tool_env / "python")
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setattr(contract_mod.sys, "executable", str(empty_py))
    monkeypatch.setenv("PATH", f"{empty_path}:/usr/bin:/bin")

    # (a) Repo with NO tools in `.venv` or PATH: no `(and tach.toml)` mention + clear missing note.
    repo_bare = _init_git_repo(tmp_path, "bare_repo")
    (repo_bare / "src").mkdir()
    rc_bare = cli_main(["init", "--repo", str(repo_bare)])
    assert rc_bare == 0
    out_bare = capsys.readouterr().out
    assert not (repo_bare / "tach.toml").exists()
    assert "tach.toml" not in out_bare
    assert "missing tools" in out_bare
    assert "ruff" in out_bare and "pytest" in out_bare
    assert "install the missing tool(s)" in out_bare
    assert "before running `invaris verify`" in out_bare

    # (b) Repo with `.venv/bin/{ruff,mypy,pytest}` (no tach, no pyright), EVEN WHEN a global
    # `pyright` exists on PATH: repo `.venv/bin` takes precedence over global PATH!
    fake_global = tmp_path / "fake-global-bin"
    _make_stub_exe(fake_global / "pyright")
    _make_stub_exe(fake_global / "ruff")
    monkeypatch.setenv("PATH", f"{fake_global}:/usr/bin:/bin")

    repo_dotvenv = _init_git_repo(tmp_path, "dotvenv_repo")
    (repo_dotvenv / "src").mkdir()
    for tool in ("ruff", "mypy", "pytest"):
        _make_stub_exe(repo_dotvenv / ".venv" / "bin" / tool)

    assert resolve_repo_tool("ruff", repo_root=repo_dotvenv) == str(
        repo_dotvenv / ".venv" / "bin" / "ruff"
    )
    assert resolve_repo_tool("mypy", repo_root=repo_dotvenv) == str(
        repo_dotvenv / ".venv" / "bin" / "mypy"
    )

    rc_v = cli_main(["init", "--repo", str(repo_dotvenv)])
    assert rc_v == 0
    out_v = capsys.readouterr().out
    assert "typecheck: mypy" in out_v
    assert not (repo_dotvenv / "tach.toml").exists()
    assert "tach.toml" not in out_v
    assert "missing tools" not in out_v

    # Verify JSON payload reflects `.venv/bin` detection accurately
    rc_vj = cli_main(["init", "--repo", str(repo_dotvenv), "--force", "--json"])
    assert rc_vj == 0
    info_v = json.loads(capsys.readouterr().out)
    assert info_v["detected_tools"]["ruff"] is True
    assert info_v["detected_tools"]["mypy"] is True
    assert info_v["detected_tools"]["pytest"] is True
    assert info_v["detected_tools"]["tach"] is False
    assert info_v["tach_configured"] is False
    assert info_v["typecheck_command"][0] == "mypy"

    # (c) Repo with `venv/bin/{ruff,mypy,tach,pytest}` (no tools on PATH): scaffolds `tach.toml`
    # and mentions `(and `tach.toml`)` cleanly.
    monkeypatch.setenv("PATH", f"{empty_path}:/usr/bin:/bin")
    repo_venv = _init_git_repo(tmp_path, "venv_repo")
    (repo_venv / "src").mkdir()
    for tool in ("ruff", "mypy", "tach", "pytest"):
        _make_stub_exe(repo_venv / "venv" / "bin" / tool)

    rc_alt = cli_main(["init", "--repo", str(repo_venv)])
    assert rc_alt == 0
    out_alt = capsys.readouterr().out
    assert (repo_venv / "tach.toml").is_file()
    assert "(and `tach.toml`)" in out_alt
    assert "missing tools" not in out_alt

    # (d) Repo with existing `tach.toml` (even with `--no-tach`) but missing `tach` binary:
    # mentions `(and `tach.toml`)` and warns that `tach` is missing.
    repo_existing_tach = _init_git_repo(tmp_path, "existing_tach_repo")
    (repo_existing_tach / "src").mkdir()
    (repo_existing_tach / "tach.toml").write_text('source_roots = ["src"]\n', encoding="utf-8")
    for tool in ("ruff", "mypy", "pytest"):
        _make_stub_exe(repo_existing_tach / ".venv" / "bin" / tool)

    rc_et = cli_main(["init", "--repo", str(repo_existing_tach), "--no-tach"])
    assert rc_et == 0
    out_et = capsys.readouterr().out
    assert "(and `tach.toml`)" in out_et
    assert "missing tools" in out_et and "tach" in out_et


def test_gate0_resolves_and_runs_repo_venv_binaries_when_absent_from_path(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path, "gate0_venv_repo")
    (repo / ".gitignore").write_text(".venv/\nvenv/\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "vdemo"\nversion = "0.1.0"\n'
        "[tool.ruff]\nline-length = 100\n"
        '[tool.ruff.lint]\nselect = ["E", "F", "I"]\n',
        encoding="utf-8",
    )
    pkg = repo / "src" / "vdemo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / "tach.toml").write_text(
        'source_roots = ["src"]\n\n[[modules]]\npath = "vdemo"\ndepends_on = []\n',
        encoding="utf-8",
    )

    # Install thin executable wrappers inside `<repo>/.venv/bin/` that log every invocation
    # and exec the real local dev tool, while Gate 0 runs with a stripped PATH lacking all tools.
    invoked_log = tmp_path / "venv_invocations.log"
    for tool in ("ruff", "mypy", "tach"):
        real_bin = _real_dev_tool(tool)
        _make_stub_exe(
            repo / ".venv" / "bin" / tool,
            f'#!/bin/sh\necho "{tool}" >> "{invoked_log}"\nexec "{real_bin}" "$@"\n',
        )

    _git(repo, "add", ".gitignore", "pyproject.toml", "src", "tach.toml")
    _git(repo, "commit", "-m", "initial")

    # Initialize contract and verify Gate 0 uses `.venv/bin/*` with a stripped PATH
    stripped_env = {"PATH": "/usr/bin:/bin"}
    assert resolve_command(["ruff", "check"], env=stripped_env, repo_root=repo)[0] == str(
        repo / ".venv" / "bin" / "ruff"
    )
    assert resolve_command(["mypy", "src"], env=stripped_env, repo_root=repo)[0] == str(
        repo / ".venv" / "bin" / "mypy"
    )
    assert resolve_command(["tach", "check"], env=stripped_env, repo_root=repo)[0] == str(
        repo / ".venv" / "bin" / "tach"
    )

    info = init_repo(repo, scaffold_tach=False)
    assert info["typecheck_command"][0] == "mypy"
    _git(repo, "add", ".invaris")
    _git(repo, "commit", "-m", "init invaris")

    # 1. Clean edit -> Gate 0 PASSes using `<repo>/.venv/bin/{ruff,mypy,tach}`
    (pkg / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return b + a\n",
        encoding="utf-8",
    )
    res_pass = verify_patch(repo, max_gate=0, no_cache=True, env=stripped_env)
    assert res_pass["verdict"] == PASS, res_pass
    assert res_pass["findings"] == []
    invoked = set(invoked_log.read_text(encoding="utf-8").splitlines())
    assert {"ruff", "mypy", "tach"} <= invoked

    # 2. Lint + type violation -> Gate 0 FAILs accurately (not INCONCLUSIVE / tool_missing)
    (pkg / "calc.py").write_text(
        'import os\n\n\ndef add(a: int, b: int) -> int:\n    return a + "bad"\n',
        encoding="utf-8",
    )
    res_fail = verify_patch(repo, max_gate=0, no_cache=True, env=stripped_env)
    assert res_fail["verdict"] == FAIL, res_fail
    kinds = {f["kind"] for f in res_fail["findings"]}
    assert "lint" in kinds and "typecheck" in kinds
    assert "tool_error" not in kinds
