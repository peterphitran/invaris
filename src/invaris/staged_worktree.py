"""Read-only Git index materialization and editable-install isolation for `--staged` mode."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

from invaris.contract import Contract, resolve_repo_python
from invaris.paths import normalize_posix_path
from invaris.pytest_targets import PLUGIN_DIR
from invaris.snapshot import SnapshotError
from invaris.verdict import CheckOutcome, Finding

_VENV_PATH_PARTS = frozenset({".venv", "venv", "site-packages", "dist-packages"})
_ISOLATE_TEMPLATE = PLUGIN_DIR / "_worktree_isolate.py"


def _strip_repo_entries(raw_path_var: str, repo_root: Path) -> list[str]:
    if not raw_path_var:
        return []
    root_res = repo_root.resolve()
    plugin_res = PLUGIN_DIR.resolve()
    kept: list[str] = []
    for entry in raw_path_var.split(os.pathsep):
        if not entry:
            continue
        try:
            ep = Path(entry).resolve()
            if (
                ep != plugin_res
                and not ep.is_relative_to(plugin_res)
                and ep.is_relative_to(root_res)
                and not any(part in _VENV_PATH_PARTS for part in ep.relative_to(root_res).parts)
            ):
                continue
        except OSError:
            pass
        kept.append(entry)
    return kept


def _dedup_entries(entries: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for entry in entries:
        if entry and entry not in seen:
            seen.add(entry)
            out.append(entry)
    return out


class MaterializedIndexWorktree:
    """Materialize the exact Git index into a temporary directory without touching working tree."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root.resolve()
        self.tmp_parent: Path | None = None
        self.wt_dir: Path | None = None
        self.sitecustomize_dir: Path | None = None

    def __enter__(self) -> MaterializedIndexWorktree:
        tmp_parent = Path(tempfile.mkdtemp(prefix="invaris-staged-"))
        self.tmp_parent = tmp_parent
        wt_dir = tmp_parent / "repo"
        wt_dir.mkdir(parents=True, exist_ok=True)
        self.wt_dir = wt_dir

        try:
            prefix = f"{wt_dir}{os.sep}"
            try:
                res = subprocess.run(
                    ["git", "checkout-index", "-a", "-f", f"--prefix={prefix}"],
                    cwd=self.repo_root,
                    capture_output=True,
                    text=True,
                    check=False,
                    stdin=subprocess.DEVNULL,
                    timeout=30,
                )
            except FileNotFoundError as exc:
                raise SnapshotError("git binary not found on PATH") from exc
            except subprocess.TimeoutExpired as exc:
                raise SnapshotError("git checkout-index timed out") from exc
            if res.returncode != 0:
                raise SnapshotError(
                    f"git checkout-index failed: {res.stderr.strip() or f'rc={res.returncode}'}"
                )
            sc_dir = tmp_parent / "_invaris_site"
            sc_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(_ISOLATE_TEMPLATE, sc_dir / "sitecustomize.py")
            self.sitecustomize_dir = sc_dir
        except BaseException:
            self.close()
            raise
        return self

    def build_env(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        assert self.wt_dir is not None and self.sitecustomize_dir is not None
        env = dict(base_env) if base_env is not None else dict(os.environ)

        venv_bins: list[str] = []
        venv_root: Path | None = None
        for rel in (Path(".venv"), Path("venv")):
            cand_dir = self.repo_root / rel
            cand_bin = cand_dir / "bin"
            if cand_bin.is_dir():
                venv_bins.append(str(cand_bin))
                if venv_root is None:
                    venv_root = cand_dir
        if venv_bins:
            existing_path = [p for p in env.get("PATH", "").split(os.pathsep) if p]
            env["PATH"] = os.pathsep.join(_dedup_entries([*venv_bins, *existing_path]))
        if venv_root is not None and "VIRTUAL_ENV" not in env:
            env["VIRTUAL_ENV"] = str(venv_root)

        wt_src = self.wt_dir / "src"
        wt_roots: list[str] = []
        if wt_src.is_dir():
            wt_roots.append(str(wt_src))
        wt_roots.append(str(self.wt_dir))

        kept_mypy = _strip_repo_entries(env.get("MYPYPATH", ""), self.repo_root)
        env["MYPYPATH"] = os.pathsep.join(_dedup_entries([*wt_roots, *kept_mypy]))

        kept_py = _strip_repo_entries(env.get("PYTHONPATH", ""), self.repo_root)
        env["PYTHONPATH"] = os.pathsep.join(
            _dedup_entries([str(self.sitecustomize_dir), *wt_roots, *kept_py])
        )
        env["INVARIS_CANDIDATE_ROOT"] = str(self.repo_root.resolve())
        env["INVARIS_WORKTREE_ROOT"] = str(self.wt_dir.resolve())
        env["INVARIS_SITECUSTOMIZE_DIR"] = str(self.sitecustomize_dir.resolve())
        env["INVARIS_PLUGIN_DIR"] = str(PLUGIN_DIR.resolve())
        return env

    def close(self) -> None:
        if self.tmp_parent is not None:
            try:
                shutil.rmtree(self.tmp_parent, ignore_errors=True)
            except OSError:
                pass
            self.tmp_parent = None
            self.wt_dir = None
            self.sitecustomize_dir = None

    def __exit__(self, *exc: object) -> None:
        self.close()


def _resolve_relative_tool_cmd(
    cmd: tuple[str, ...] | None,
    real_root: Path,
    wt_dir: Path,
) -> tuple[str, ...] | None:
    if cmd is None or not cmd:
        return cmd
    exe = cmd[0]
    if os.path.sep not in exe and not (os.path.altsep and os.path.altsep in exe):
        return cmd
    p = Path(exe)
    if p.is_absolute():
        return cmd
    if not (wt_dir / p).exists() and (real_root / p).exists():
        return (str((real_root / p).resolve()), *cmd[1:])
    return cmd


def bind_contract_for_worktree(contract: Contract, real_root: Path, wt_dir: Path) -> Contract:
    """Pin repo-local Python and relative tool binaries against `real_root` for worktree runs."""
    python_exe = resolve_repo_python(real_root, contract)
    tools = replace(
        contract.tools,
        python=python_exe,
        lint=_resolve_relative_tool_cmd(contract.tools.lint, real_root, wt_dir),
        format=_resolve_relative_tool_cmd(contract.tools.format, real_root, wt_dir),
        typecheck=_resolve_relative_tool_cmd(contract.tools.typecheck, real_root, wt_dir),
        architecture=_resolve_relative_tool_cmd(contract.tools.architecture, real_root, wt_dir),
        test=_resolve_relative_tool_cmd(contract.tools.test, real_root, wt_dir),
    )
    return replace(contract, tools=tools)


def _strip_wt_prefixes(text: str, prefixes: Sequence[str]) -> str:
    if not text:
        return text
    out = text
    for pref in prefixes:
        out = out.replace(f"{pref}/", "")
        out = out.replace(f"{pref}\\", "")
        out = out.replace(pref, ".")
    return out


def sanitize_finding_paths(
    outcomes: Sequence[CheckOutcome],
    pre_existing: Sequence[Finding],
    wt_dir: Path,
) -> None:
    """Normalize any temporary worktree paths in findings back to repo-relative POSIX paths."""
    raw_forms = {
        wt_dir.as_posix().rstrip("/"),
        wt_dir.resolve().as_posix().rstrip("/"),
        str(wt_dir).rstrip("/\\"),
        str(wt_dir.resolve()).rstrip("/\\"),
    }
    prefixes = sorted((p for p in raw_forms if p), key=len, reverse=True)
    if not prefixes:
        return

    all_findings: list[Finding] = list(pre_existing)
    for outcome in outcomes:
        all_findings.extend(outcome.findings)

    for finding in all_findings:
        if finding.file_path:
            finding.file_path = normalize_posix_path(
                _strip_wt_prefixes(finding.file_path, prefixes), strip_leading_slash=True
            )
        if finding.location:
            finding.location = normalize_posix_path(
                _strip_wt_prefixes(finding.location, prefixes), strip_leading_slash=True
            )
        if finding.summary:
            finding.summary = _strip_wt_prefixes(finding.summary, prefixes)
        if finding.minimal_cmd:
            finding.minimal_cmd = _strip_wt_prefixes(finding.minimal_cmd, prefixes)
