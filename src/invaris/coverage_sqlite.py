"""Read and merge coverage.py `.coverage` SQLite databases directly via stdlib sqlite3."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from invaris.paths import normalize_posix_path, to_repo_rel_posix
from invaris.primitives import FileCoverage

_SQLITE_TIMEOUT_S = 10.0
_SQLITE_BUSY_TIMEOUT_MS = 10_000


def _parse_coverage_context(raw_context: str) -> tuple[str | None, str]:
    """Classify and normalize a coverage.py context string into `(nodeid, phase)`.

    Phases:
    - `"empty"`: empty / whitespace-only context (import-time execution)
    - `"cached"`: internal Invaris merged-cache sentinel (`__invaris_cached__`)
    - `"setup"` / `"teardown"`: pytest-cov fixture lifecycle contexts (`|setup`, `|teardown`)
    - `"run"`: active test execution context (with trailing `|run` stripped)
    """
    ctx = raw_context.strip()
    if not ctx:
        return None, "empty"
    if ctx == "__invaris_cached__":
        return None, "cached"

    phase = "run"
    if ctx.endswith("|setup"):
        ctx = ctx[:-6].strip()
        phase = "setup"
    elif ctx.endswith("|teardown"):
        ctx = ctx[:-9].strip()
        phase = "teardown"
    elif ctx.endswith("|run"):
        ctx = ctx[:-4].strip()

    if not ctx:
        return None, "empty"

    if "::" in ctx:
        file_part, rest = ctx.split("::", 1)
        norm_file = normalize_posix_path(file_part)
        if not norm_file:
            return None, "empty"
        return f"{norm_file}::{rest}", phase
    norm = normalize_posix_path(ctx)
    return (norm or None), (phase if norm else "empty")


def normalize_coverage_context(raw_context: str) -> str | None:
    """Return a clean test node ID for active run contexts, else `None`.

    Ignores empty, cached-sentinel, `|setup`, and `|teardown` contexts and strips trailing
    `|run` suffixes emitted by `pytest-cov --cov-context=test`.
    """
    nodeid, phase = _parse_coverage_context(raw_context)
    if phase != "run":
        return None
    return nodeid


def invert_impact_map(
    impact_map: Mapping[str, Mapping[str, Sequence[int]]],
) -> dict[tuple[str, int], list[str]]:
    """Invert `{test_node_id: {rel_path: [lines...]}}` to `{(rel_path, line_no): [nodeids...]}`."""
    by_line: dict[tuple[str, int], set[str]] = {}
    for nodeid, files_map in impact_map.items():
        if not nodeid:
            continue
        for rel_path, lines in files_map.items():
            if not rel_path:
                continue
            for ln in lines:
                line_no = int(ln)
                if line_no > 0:
                    by_line.setdefault((rel_path, line_no), set()).add(nodeid)
    return {key: sorted(nodes) for key, nodes in sorted(by_line.items())}


def _decode_numbits(numbits: bytes) -> list[int]:
    lines: list[int] = []
    for byte_idx, byte_val in enumerate(numbits):
        if byte_val:
            base_ln = byte_idx * 8
            for bit in range(8):
                if byte_val & (1 << bit):
                    lines.append(base_ln + bit)
    return lines


def _encode_numbits(lines: Iterable[int]) -> bytes:
    pos = [int(ln) for ln in lines if int(ln) > 0]
    if not pos:
        return b""
    buf = bytearray(max(pos) // 8 + 1)
    for ln in pos:
        buf[ln // 8] |= 1 << (ln % 8)
    return bytes(buf)


def extract_typed_coverage_from_sqlite(
    cov_data_file: Path,
    repo_root: Path,
) -> tuple[
    dict[str, dict[str, list[int]]],
    dict[str, dict[str, FileCoverage]],
    dict[str, FileCoverage],
    bool,
]:
    """Read typed impact map, test-file coverage, and import coverage from `.coverage` SQLite."""
    if not cov_data_file.is_file():
        return {}, {}, {}, False
    root = repo_root.resolve()

    impact_lines: dict[str, dict[str, set[int]]] = {}
    tf_lines: dict[str, dict[str, set[int]]] = {}
    tf_arcs: dict[str, dict[str, set[tuple[int, int]]]] = {}
    import_lines: dict[str, set[int]] = {}
    import_arcs: dict[str, set[tuple[int, int]]] = {}

    try:
        ro_uri = f"{cov_data_file.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, timeout=_SQLITE_TIMEOUT_S)
    except (OSError, sqlite3.Error):
        return {}, {}, {}, False
    try:
        conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "context" not in tables or "file" not in tables:
            return {}, {}, {}, False
        contexts = {
            int(cid): _parse_coverage_context(str(ctx))
            for cid, ctx in conn.execute("SELECT id, context FROM context")
        }
        files = {
            int(fid): to_repo_rel_posix(str(fpath), root)
            for fid, fpath in conn.execute("SELECT id, path FROM file")
        }
        saw_arc = False
        if "arc" in tables:
            for fid, cid, fromno, tono in conn.execute(
                "SELECT file_id, context_id, fromno, tono FROM arc"
            ):
                saw_arc = True
                parsed_ctx = contexts.get(cid)
                rel = files.get(fid)
                if parsed_ctx is None or not rel:
                    continue
                nodeid, phase = parsed_ctx
                if phase == "cached":
                    continue
                pair = (int(fromno), int(tono))
                if phase == "empty":
                    import_arcs.setdefault(rel, set()).add(pair)
                    if pair[0] > 0:
                        import_lines.setdefault(rel, set()).add(pair[0])
                    if pair[1] > 0:
                        import_lines.setdefault(rel, set()).add(pair[1])
                elif nodeid is not None:
                    tfile = normalize_posix_path(nodeid.split("::", 1)[0])
                    tf_arcs.setdefault(tfile, {}).setdefault(rel, set()).add(pair)
                    tf_s = tf_lines.setdefault(tfile, {}).setdefault(rel, set())
                    if pair[0] > 0:
                        tf_s.add(pair[0])
                    if pair[1] > 0:
                        tf_s.add(pair[1])
                    if phase == "run":
                        imp_s = impact_lines.setdefault(nodeid, {}).setdefault(rel, set())
                        if pair[0] > 0:
                            imp_s.add(pair[0])
                        if pair[1] > 0:
                            imp_s.add(pair[1])
        if not saw_arc and "line_bits" in tables:
            for fid, cid, numbits in conn.execute(
                "SELECT file_id, context_id, numbits FROM line_bits"
            ):
                parsed_ctx = contexts.get(cid)
                rel = files.get(fid)
                if parsed_ctx is None or not rel or not numbits:
                    continue
                nodeid, phase = parsed_ctx
                if phase == "cached":
                    continue
                decoded = _decode_numbits(bytes(numbits))
                if not decoded:
                    continue
                if phase == "empty":
                    import_lines.setdefault(rel, set()).update(decoded)
                elif nodeid is not None:
                    tfile = normalize_posix_path(nodeid.split("::", 1)[0])
                    tf_lines.setdefault(tfile, {}).setdefault(rel, set()).update(decoded)
                    if phase == "run":
                        impact_lines.setdefault(nodeid, {}).setdefault(rel, set()).update(decoded)
    except sqlite3.Error:
        return {}, {}, {}, False
    finally:
        conn.close()

    impact_out = {
        ctx: {rel: sorted(lines) for rel, lines in fdict.items() if lines}
        for ctx, fdict in impact_lines.items()
    }
    test_file_out: dict[str, dict[str, FileCoverage]] = {}
    for tfile in sorted(set(tf_lines) | set(tf_arcs)):
        per_file: dict[str, FileCoverage] = {}
        l_map = tf_lines.get(tfile, {})
        a_map = tf_arcs.get(tfile, {})
        for rel in sorted(set(l_map) | set(a_map)):
            cov = FileCoverage(
                executed_lines=frozenset(l_map.get(rel, ())),
                executed_arcs=frozenset(a_map.get(rel, ())),
            )
            if not cov.is_empty:
                per_file[rel] = cov
        if per_file:
            test_file_out[tfile] = per_file

    import_out: dict[str, FileCoverage] = {}
    for rel in sorted(set(import_lines) | set(import_arcs)):
        cov = FileCoverage(
            executed_lines=frozenset(import_lines.get(rel, ())),
            executed_arcs=frozenset(import_arcs.get(rel, ())),
        )
        if not cov.is_empty:
            import_out[rel] = cov

    return impact_out, test_file_out, import_out, True


def extract_coverage_from_sqlite(
    cov_data_file: Path,
    repo_root: Path,
) -> tuple[
    dict[str, dict[str, list[int]]],
    dict[str, dict[str, dict[str, list[Any]]]],
    dict[str, dict[str, list[Any]]],
    bool,
]:
    """Read impact map, per-test-file coverage, and import-time coverage from `.coverage` SQLite.

    Returns `(impact_map, test_file_cov, import_cov, ok)`:
    - `impact_map`: `{test_node_id: {rel_file: [lines...]}}` (non-empty test contexts only)
    - `test_file_cov`: `{test_file: {rel_file: {"lines": [...], "arcs": [[fromno, tono], ...]}}}`
    - `import_cov`: `{rel_file: {"lines": [...], "arcs": [[fromno, tono], ...]}}` (context `""`)
    - `ok`: `True` when `cov_data_file` was a readable coverage SQLite DB.
    """
    impact_out, typed_tf, typed_imp, ok = extract_typed_coverage_from_sqlite(
        cov_data_file, repo_root
    )
    if not ok:
        return {}, {}, {}, False
    test_file_out = {
        tfile: {rel: cov.to_cache_dict() for rel, cov in per_file.items()}
        for tfile, per_file in typed_tf.items()
    }
    import_out = {rel: cov.to_cache_dict() for rel, cov in typed_imp.items()}
    return impact_out, test_file_out, import_out, True


def extract_impact_mapping_from_sqlite(
    cov_data_file: Path,
    repo_root: Path,
) -> dict[str, dict[str, list[int]]]:
    """Read `{test_node_id: {rel_file: [lines...]}}` directly from coverage.py's SQLite DB."""
    impact_map, _tf_cov, _imp_cov, _ok = extract_typed_coverage_from_sqlite(
        cov_data_file, repo_root
    )
    return impact_map


def extract_covering_tests_from_sqlite(
    cov_data_file: Path,
    repo_root: Path,
) -> dict[tuple[str, int], list[str]]:
    """Map `(repo_rel_path, line_no)` to sorted covering test node IDs from `.coverage` SQLite.

    Supports both branch-coverage (`arc`) and line-coverage (`line_bits`) tables, ignores empty,
    cached-sentinel, `|setup`, and `|teardown` contexts, and strips `|run` suffixes.
    """
    if not cov_data_file.is_file():
        return {}
    root = repo_root.resolve()
    by_line: dict[tuple[str, int], set[str]] = {}
    try:
        ro_uri = f"{cov_data_file.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(ro_uri, uri=True, timeout=_SQLITE_TIMEOUT_S)
    except (OSError, sqlite3.Error):
        return {}
    try:
        conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "context" not in tables or "file" not in tables:
            return {}
        contexts = {
            int(cid): normalize_coverage_context(str(ctx))
            for cid, ctx in conn.execute("SELECT id, context FROM context")
        }
        files = {
            int(fid): to_repo_rel_posix(str(fpath), root)
            for fid, fpath in conn.execute("SELECT id, path FROM file")
        }
        if "arc" in tables:
            for fid, cid, fromno, tono in conn.execute(
                "SELECT file_id, context_id, fromno, tono FROM arc"
            ):
                nodeid = contexts.get(cid)
                rel = files.get(fid)
                if not nodeid or not rel:
                    continue
                if fromno > 0:
                    by_line.setdefault((rel, int(fromno)), set()).add(nodeid)
                if tono > 0:
                    by_line.setdefault((rel, int(tono)), set()).add(nodeid)
        if "line_bits" in tables:
            for fid, cid, numbits in conn.execute(
                "SELECT file_id, context_id, numbits FROM line_bits"
            ):
                nodeid = contexts.get(cid)
                rel = files.get(fid)
                if not nodeid or not rel or not numbits:
                    continue
                for ln in _decode_numbits(bytes(numbits)):
                    if ln > 0:
                        by_line.setdefault((rel, ln), set()).add(nodeid)
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return {key: sorted(nodes) for key, nodes in sorted(by_line.items()) if nodes}


def merge_coverage_into_sqlite(
    cov_data_file: Path,
    repo_root: Path,
    merged_files: Mapping[str, FileCoverage | Mapping[str, Sequence[Any]]],
    *,
    context_name: str = "__invaris_cached__",
) -> bool:
    """Merge cached `(lines, arcs)` payloads into an existing `.coverage` SQLite DB."""
    if not cov_data_file.is_file() or not merged_files:
        return False
    root = repo_root.resolve()
    try:
        conn = sqlite3.connect(str(cov_data_file), timeout=_SQLITE_TIMEOUT_S)
    except sqlite3.Error:
        return False
    try:
        conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "file" not in tables or "context" not in tables:
            return False
        has_arcs = "arc" in tables
        if "meta" in tables:
            row = conn.execute("SELECT value FROM meta WHERE key = 'has_arcs'").fetchone()
            if row is not None:
                has_arcs = str(row[0]) not in ("0", "false", "False", "")

        existing_files: dict[str, int] = {
            to_repo_rel_posix(str(fpath), root): int(fid)
            for fid, fpath in conn.execute("SELECT id, path FROM file").fetchall()
        }
        with conn:
            conn.execute("INSERT OR IGNORE INTO context (context) VALUES (?)", (context_name,))
            ctx_row = conn.execute(
                "SELECT id FROM context WHERE context = ?", (context_name,)
            ).fetchone()
            if ctx_row is None:
                return False
            ctx_id = int(ctx_row[0])

            for rel, fcov in merged_files.items():
                abs_path = (root / rel).resolve()
                if not abs_path.is_file():
                    continue
                fid = existing_files.get(rel)
                if fid is None:
                    abs_str = str(abs_path)
                    conn.execute("INSERT OR IGNORE INTO file (path) VALUES (?)", (abs_str,))
                    frow = conn.execute("SELECT id FROM file WHERE path = ?", (abs_str,)).fetchone()
                    if frow is None:
                        continue
                    fid = int(frow[0])
                    existing_files[rel] = fid

                if isinstance(fcov, FileCoverage):
                    cov_obj = fcov
                else:
                    cov_obj = FileCoverage.from_cache_dict(fcov)
                arcs = sorted(cov_obj.executed_arcs)
                lines = sorted(cov_obj.executed_lines)
                if has_arcs and "arc" in tables:
                    if arcs:
                        conn.executemany(
                            "INSERT OR IGNORE INTO arc (file_id, context_id, fromno, tono) "
                            "VALUES (?, ?, ?, ?)",
                            [(fid, ctx_id, fromno, tono) for fromno, tono in arcs],
                        )
                elif "line_bits" in tables and lines:
                    existing_bits = conn.execute(
                        "SELECT numbits FROM line_bits WHERE file_id = ? AND context_id = ?",
                        (fid, ctx_id),
                    ).fetchone()
                    merged_lines = {int(ln) for ln in lines if int(ln) > 0}
                    if existing_bits is not None and existing_bits[0]:
                        merged_lines.update(_decode_numbits(bytes(existing_bits[0])))
                    conn.execute(
                        "INSERT OR REPLACE INTO line_bits (file_id, context_id, numbits) "
                        "VALUES (?, ?, ?)",
                        (fid, ctx_id, _encode_numbits(merged_lines)),
                    )
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()
