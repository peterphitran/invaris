"""Build deterministic 50-task Slice 1 manifest (30 Python + 20 JS/TS) for SWE-bench_Pro V2."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STATE_DIR = REPO_ROOT / ".invaris-m7-bench"


def round_robin_by_repo(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_repo: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_repo[str(row["repo"])].append(row)
    for repo in by_repo:
        by_repo[repo].sort(key=lambda r: str(r["instance_id"]))
    repos = sorted(by_repo)
    idx = {repo: 0 for repo in repos}
    out: list[dict[str, Any]] = []
    while True:
        progressed = False
        for repo in repos:
            if idx[repo] < len(by_repo[repo]):
                out.append(by_repo[repo][idx[repo]])
                idx[repo] += 1
                progressed = True
        if not progressed:
            break
    return out


def interleave(first: list[dict[str, Any]], second: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    i = j = 0
    while i < len(first) or j < len(second):
        if i < len(first):
            out.append(first[i])
            i += 1
        if j < len(second):
            out.append(second[j])
            j += 1
    return out


def build_manifest(
    default_parquet: Path,
    hard_parquet: Path,
    *,
    target_python: int = 30,
    target_jsts: int = 20,
) -> list[dict[str, Any]]:
    import pyarrow.parquet as pq  # type: ignore[import-not-found]

    default_rows = pq.read_table(default_parquet).to_pylist()
    hard_rows = pq.read_table(hard_parquet).to_pylist()
    hard_ids = {str(r["instance_id"]) for r in hard_rows}

    non_go_hard = [r for r in hard_rows if r["repo_language"] != "go"]
    hard_py = round_robin_by_repo([r for r in non_go_hard if r["repo_language"] == "python"])
    hard_jsts = round_robin_by_repo([r for r in non_go_hard if r["repo_language"] in ("js", "ts")])

    rem_default = [
        r
        for r in default_rows
        if r["repo_language"] != "go" and str(r["instance_id"]) not in hard_ids
    ]
    rem_py = round_robin_by_repo([r for r in rem_default if r["repo_language"] == "python"])
    rem_jsts = round_robin_by_repo([r for r in rem_default if r["repo_language"] in ("js", "ts")])

    need_py = max(0, target_python - len(hard_py))
    need_jsts = max(0, target_jsts - len(hard_jsts))
    ordered = interleave(hard_py[:target_python], hard_jsts[:target_jsts]) + interleave(
        rem_py[:need_py], rem_jsts[:need_jsts]
    )

    if len(ordered) != target_python + target_jsts:
        raise RuntimeError(f"expected {target_python + target_jsts} tasks, got {len(ordered)}")

    return [
        {
            "instance_id": str(r["instance_id"]),
            "repo": str(r["repo"]),
            "language": str(r["repo_language"]),
            "hard": bool(str(r["instance_id"]) in hard_ids or r.get("hard")),
            "base_commit": str(r["base_commit"]),
            "docker_image": str(r["docker_image"]),
        }
        for r in ordered
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Slice 1 SWE-bench_Pro manifest")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=DEFAULT_STATE_DIR,
        help="Directory holding data/*.parquet and output manifest",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output manifest JSON path (default: <state-dir>/manifest_slice1_pro50.json)",
    )
    args = parser.parse_args(argv)
    state_dir = args.state_dir.resolve()
    out_path = (args.output or (state_dir / "manifest_slice1_pro50.json")).resolve()

    manifest = build_manifest(
        state_dir / "data" / "default_test.parquet",
        state_dir / "data" / "hard_test.parquet",
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(f"Wrote {len(manifest)} tasks to {out_path}")
    print("Languages:", dict(Counter(m["language"] for m in manifest)))
    print("Hard:", dict(Counter(m["hard"] for m in manifest)))
    print("Repos:", dict(Counter((m["language"], m["repo"]) for m in manifest)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
