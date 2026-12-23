from __future__ import annotations

from pathlib import Path

from _helpers import git, init_git_repo
from invaris.snapshot import capture_snapshot


def test_a_file_removed_from_the_index_but_kept_on_disk_is_read_from_disk(
    tmp_path: Path,
) -> None:
    repo = init_git_repo(tmp_path)
    (repo / "app.py").write_text("a = 1\n", encoding="utf-8")
    git(repo, "add", "app.py")
    git(repo, "commit", "-m", "setup")
    git(repo, "rm", "-q", "--cached", "app.py")
    (repo / "app.py").write_text("a = 2\n", encoding="utf-8")

    [change] = capture_snapshot(repo).changes

    assert (change.path, change.status, change.working_content) == ("app.py", "M", "a = 2\n")
