from __future__ import annotations

from pathlib import Path

from _helpers import git, init_git_repo
from invaris.head_baseline import _HeadWorktree


def _repo_with_submodule(tmp_path: Path) -> tuple[Path, Path, str]:
    lib = init_git_repo(tmp_path, "lib")
    (lib / "src").mkdir()
    (lib / "src" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(lib, "add", ".")
    git(lib, "commit", "-m", "lib")

    repo = init_git_repo(tmp_path, "app")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(lib), "vendor/lib")
    # Like openlibrary's `infogami -> vendor/infogami/infogami`.
    (repo / "lib").symlink_to("vendor/lib/src")
    (repo / "app.py").write_text("from lib.mod import VALUE\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "app")
    base_sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, lib, base_sha


def test_head_worktree_reads_files_inside_a_submodule(tmp_path: Path) -> None:
    repo, _, base_sha = _repo_with_submodule(tmp_path)

    with _HeadWorktree(repo, base_sha, prefix="submodule-test") as wt:
        assert wt.ensure() == ""
        assert wt.wt_dir is not None
        assert (wt.wt_dir / "lib" / "mod.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    assert (repo / "vendor" / "lib" / "src" / "mod.py").is_file()


def test_head_worktree_leaves_out_a_submodule_checked_out_at_another_commit(
    tmp_path: Path,
) -> None:
    repo, _, base_sha = _repo_with_submodule(tmp_path)
    live_lib = repo / "vendor" / "lib"
    (live_lib / "src" / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    git(live_lib, "commit", "-am", "newer lib")

    with _HeadWorktree(repo, base_sha, prefix="submodule-test") as wt:
        assert wt.ensure() == ""
        assert wt.wt_dir is not None
        assert not (wt.wt_dir / "lib" / "mod.py").exists()


def test_head_worktree_reads_a_submodule_copied_in_without_git_metadata(tmp_path: Path) -> None:
    # SWE-bench images ship submodule files with no `.git`, and the submodule is not initialized.
    repo, _, base_sha = _repo_with_submodule(tmp_path)
    (repo / "vendor" / "lib" / ".git").unlink()

    with _HeadWorktree(repo, base_sha, prefix="submodule-test") as wt:
        assert wt.ensure() == ""
        assert wt.wt_dir is not None
        assert (wt.wt_dir / "lib" / "mod.py").read_text(encoding="utf-8") == "VALUE = 1\n"
