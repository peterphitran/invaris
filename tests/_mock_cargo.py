"""Executable mock `cargo` for hosts without a Rust toolchain.

Behavior comes from the JSON file named by `MOCK_CARGO_SPEC`, never from the repo under test.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

MOCK_SOURCE = """#!{python}
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
spec = json.loads(Path(os.environ["MOCK_CARGO_SPEC"]).read_text())
cwd = Path.cwd()
with open(spec["log"], "a") as fh:
    fh.write(json.dumps({{
        "args": args,
        "cwd": str(cwd),
        "target_dir": os.environ.get("CARGO_TARGET_DIR", ""),
    }}) + "\\n")


def emit_messages(messages):
    for message in messages:
        print(json.dumps({{"reason": "compiler-message", "message": message}}))


def llvm_cov_json(files):
    out = []
    for rel, info in files.items():
        segments = []
        for line in sorted(set(info.get("covered", [])) | set(info.get("uncovered", []))):
            count = 1 if line in info.get("covered", []) else 0
            segments.append([line, 1, count, True, True, False])
            segments.append([line, 60, 0, False, False, False])
        out.append({{"filename": str(cwd / rel), "segments": segments, "summary": {{}}}})
    document = {{"data": [{{"files": out, "totals": {{}}}}], "type": "llvm.coverage.json.export"}}
    return json.dumps(document)


def lcov_text(files):
    lines = []
    for rel, info in files.items():
        lines.append("SF:" + str(cwd / rel))
        for line in sorted(set(info.get("covered", [])) | set(info.get("uncovered", []))):
            lines.append("DA:%d,%d" % (line, 1 if line in info.get("covered", []) else 0))
        lines.append("end_of_record")
    return "\\n".join(lines)


def run_tests(selected):
    if spec.get("test_sleep"):
        time.sleep(spec["test_sleep"])
    failing = []
    for rule in spec.get("test_rules", []):
        if rule.get("only_for") and rule["only_for"] not in selected:
            continue
        target = cwd / rule["file"]
        text = target.read_text() if target.is_file() else ""
        if any(snippet not in text for snippet in rule["must_contain"]):
            failing.append(rule["name"])
    for rule in spec.get("compile_rules", []):
        if rule.get("only_for") and rule["only_for"] not in selected:
            continue
        target = cwd / rule["file"]
        text = target.read_text() if target.is_file() else ""
        if any(snippet not in text for snippet in rule["must_contain"]):
            sys.stderr.write("error[E0425]: cannot find value in this scope\\n")
            sys.stderr.write(" --> %s:3:5\\n" % rule["error_path"])
            sys.stderr.write("error: could not compile `demo` (test) due to 1 previous error\\n")
            return 101
    if spec.get("infra_failure"):
        sys.stderr.write("error: failed to download `serde`\\n")
        return 101
    passed = max(1, spec.get("tests_passed", 3)) - len(failing)
    for name in failing:
        print("test %s ... FAILED" % name)
    word = "FAILED" if failing else "ok"
    sys.stderr.write(
        "test result: %s. %d passed; %d failed; 0 ignored; 0 measured; 0 filtered out\\n"
        % (word, passed, len(failing))
    )
    return 101 if failing else 0


def selected_targets():
    picked = []
    for index, arg in enumerate(args):
        if arg == "--test" and index + 1 < len(args):
            picked.append(args[index + 1])
    return picked


sub = args[0] if args else ""
if sub == "--version":
    print("cargo 1.80.0 (mock)")
    sys.exit(0)
if sub == "llvm-cov" and "--version" in args:
    if spec.get("no_llvm_cov"):
        sys.stderr.write("error: no such command: `llvm-cov`\\n")
        sys.exit(101)
    print("cargo-llvm-cov 0.6.0 (mock)")
    sys.exit(0)
if sub == "nextest" and "--version" in args:
    print("cargo-nextest 0.9.0 (mock)")
    sys.exit(0)
if sub in ("check", "clippy"):
    block = spec.get(sub, {{}})
    emit_messages(block.get("messages", []))
    if block.get("stderr"):
        sys.stderr.write(block["stderr"])
    sys.exit(block.get("rc", 0))
if sub == "llvm-cov":
    cov = spec.get("coverage", {{}})
    rc = run_tests([])
    if rc != 0:
        sys.exit(rc)
    print("running 3 tests")
    if cov.get("format") == "lcov" or "--lcov" in args:
        print(lcov_text(cov.get("files", {{}})))
    elif not cov.get("omit"):
        print(llvm_cov_json(cov.get("files", {{}})))
    sys.exit(0)
if sub in ("test", "nextest"):
    sys.exit(run_tests(selected_targets()))
sys.stderr.write("mock cargo: unsupported invocation %r\\n" % (args,))
sys.exit(2)
"""


def install_mock_cargo(bin_dir: Path, spec_path: Path, spec: dict) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "cargo"
    script.write_text(MOCK_SOURCE.format(python=sys.executable), encoding="utf-8")
    script.chmod(0o755)
    spec = {"log": str(spec_path.with_suffix(".log")), **spec}
    write_spec(spec_path, spec)
    return script


def write_spec(spec_path: Path, spec: dict) -> None:
    spec_path.write_text(json.dumps(spec), encoding="utf-8")


def read_log(spec_path: Path) -> list[dict]:
    log = spec_path.with_suffix(".log")
    if not log.is_file():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]
