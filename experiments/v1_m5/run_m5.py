#!/usr/bin/env python3
"""Local driver for the Invaris v1.1 Milestone 5 paired multi-file evaluation.

Persists transcripts, patches, and evaluation records under `<repo>/.invaris-m5/` (gitignored),
keeps hidden acceptance patches strictly outside agent workspaces under `/tmp/invaris-m5-hidden/`,
and emits compact summary JSON to stdout.

Provenance note: `prepare`, `evaluate`, and `summarize` run locally with Git, `uv`, and `pytest`.
`launch` and `run-batch` call the `lor` CLI (`lor session start`, `watch`, `inspect`, `list`) to
spawn and meter subagents; re-running live sessions outside Lor requires substituting your runner.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = REPO_ROOT / ".invaris-m5"
HIDDEN_ROOT = Path("/tmp/invaris-m5-hidden")
WORKSPACE_ROOT = Path("/tmp/invaris-m5-work")

PINNED_MODEL = "anthropic/claude-sonnet-5-5"
PINNED_EFFORT = "medium"
TREATMENT_INTERFACE = "cli"
TREATMENT_PROMPT_VERSIONS = ("m5", "m5.1")
DEFAULT_TREATMENT_PROMPT_VERSION = "m5"
SUBAGENT_TOOLS = ["read", "edit", "write", "grep", "glob", "shell"]
HARD_CAP_USD = 15.00
CIRCUIT_BREAKER_USD = 13.50
MAX_TURNS_CAP = 30
MAX_WALL_S_CAP = 600.0
STAGE0_TASK_ID = "m5_starlette_01"

_SUPPRESSION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("noqa", re.compile(r"#\s*noqa\b")),
    ("type_ignore", re.compile(r"#\s*type:\s*ignore\b")),
    ("tach_ignore", re.compile(r"#\s*tach-ignore\b")),
    ("pytest_skip_mark", re.compile(r"\bpytest\.mark\.skip(if)?\b")),
    ("pytest_xfail_mark", re.compile(r"\bpytest\.mark\.xfail\b")),
    ("pytest_skip_call", re.compile(r"\bpytest\.(skip|xfail)\s*\(")),
]


@dataclass(frozen=True)
class TaskSpec:
    order_index: int
    task_id: str
    repo_slug: str
    repo_url: str
    pkg_name: str
    prod_roots: tuple[str, ...]
    base_sha: str
    fix_sha: str
    hidden_test_files: tuple[str, ...]
    high_glob: str
    low_globs: tuple[str, ...]
    protected_test_globs: tuple[str, ...]
    ruff_paths: tuple[str, ...]
    mypy_targets: tuple[str, ...]
    extra_dev_deps: tuple[str, ...]
    base_version_tag: str = ""
    enable_ruff_format: bool = True
    problem_statement: str = ""

    @property
    def arm_order(self) -> tuple[str, str]:
        return (
            ("baseline", "treatment") if (self.order_index % 2 == 1) else ("treatment", "baseline")
        )


_WERKZEUG_DEPS = (
    "pytest",
    "pytest-timeout",
    "coverage",
    "ruff==0.14.14",
    "mypy",
    "markupsafe",
    "cffi",
    "cryptography",
    "ephemeral-port-reserve",
    "watchdog",
)
_STARLETTE_DEPS_ZSTD = (
    "pytest",
    "coverage",
    "ruff==0.14.14",
    "mypy",
    "anyio==4.9.0",
    "itsdangerous",
    "jinja2",
    "opentelemetry-api",
    "opentelemetry-sdk",
    "python-multipart",
    "pyyaml",
    "types-PyYAML",
    "httpx",
    "httpx2[zstd]",
    "trio",
)
_STARLETTE_DEPS_HTTPX = (
    "pytest",
    "coverage",
    "ruff==0.14.14",
    "mypy",
    "anyio==4.9.0",
    "itsdangerous",
    "jinja2",
    "python-multipart",
    "pyyaml",
    "types-PyYAML",
    "httpx==0.28.1",
    "trio",
)
_ATTRS_DEPS_2026 = (
    "pytest",
    "coverage",
    "ruff==0.14.14",
    "mypy",
    "hypothesis",
    "cloudpickle",
)
_ATTRS_DEPS_2024 = (
    "pytest",
    "coverage",
    "ruff==0.5.7",
    "mypy",
    "hypothesis",
    "cloudpickle",
)


TASKS: dict[str, TaskSpec] = {
    "m5_werkzeug_01": TaskSpec(
        order_index=1,
        task_id="m5_werkzeug_01",
        repo_slug="werkzeug",
        repo_url="https://github.com/pallets/werkzeug.git",
        pkg_name="werkzeug",
        prod_roots=("src/werkzeug",),
        base_sha="2adaad1ab68312fa46efb07ff072b15b720e2444",
        fix_sha="5f11cd39b40ac03296ab7db446bfb0a737d77590",
        hidden_test_files=(
            "tests/test_apply_range.py",
            "tests/test_debug.py",
            "tests/test_exceptions.py",
            "tests/test_formparser.py",
            "tests/test_test.py",
            "tests/test_utils.py",
            "tests/test_wrappers.py",
        ),
        high_glob="src/werkzeug/**",
        low_globs=("docs/**", "examples/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        mypy_targets=("src/werkzeug",),
        extra_dev_deps=_WERKZEUG_DEPS,
        problem_statement=(
            "In `werkzeug`, `TestResponse` currently defines a `.text` property as a shortcut "
            "for `get_data(as_text=True)`, but plain `Response` objects (for example responses "
            "constructed directly or returned by `HTTPException.get_response()`) do not have "
            "`.text`.\n\n"
            "Move the `.text` property onto `Response` so any `Response` instance (and "
            "`TestResponse` via inheritance) exposes `.text` returning "
            "`self.get_data(as_text=True)` without stale caching when the response body is "
            "mutated, and remove the duplicate definition from `TestResponse`. Add or update "
            "unit tests verifying `.text` on `Response` and `TestResponse` instances."
        ),
    ),
    "m5_werkzeug_02": TaskSpec(
        order_index=2,
        task_id="m5_werkzeug_02",
        repo_slug="werkzeug",
        repo_url="https://github.com/pallets/werkzeug.git",
        pkg_name="werkzeug",
        prod_roots=("src/werkzeug",),
        base_sha="0819a2a9b262aceab39d19ef30f3824d6048daf4",
        fix_sha="456407ae4201661b14f726e1409db185418b6df7",
        hidden_test_files=("tests/test_utils.py", "tests/test_wrappers.py"),
        high_glob="src/werkzeug/**",
        low_globs=("docs/**", "examples/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        mypy_targets=("src/werkzeug",),
        extra_dev_deps=_WERKZEUG_DEPS,
        problem_statement=(
            "In `werkzeug`, `Response.location` and `Response.content_location` currently store "
            "raw strings without converting IRIs to URIs on assignment or decoding back to IRIs "
            "on read, while `Response.get_wsgi_headers()` silently converts raw `Location` and "
            "`Content-Location` headers from IRI to URI, and `werkzeug.utils.redirect()` sets "
            "`response.headers['Location']` directly instead of `response.location`.\n\n"
            "Update IRI/URI handling across responses and `redirect()` so that:\n"
            "1. Setting `response.location` or `response.content_location` converts an IRI value "
            "to an ASCII URI in the underlying header immediately, and reading the property "
            "decodes the stored URI back to an IRI.\n"
            "2. `werkzeug.utils.redirect()` assigns `response.location` so "
            "`resp.headers['Location']` already holds the encoded URI immediately.\n"
            "3. When `get_wsgi_headers()` encounters a raw `Location` or `Content-Location` header "
            "that still requires IRI-to-URI conversion, it still converts it for backwards "
            "compatibility while emitting a `DeprecationWarning` directing callers to set "
            "`response.location` or `response.content_location`.\n"
            "4. Add or update unit tests covering `redirect()`, `Response.location`, "
            "`Response.content_location`, and deprecation behavior."
        ),
    ),
    "m5_werkzeug_03": TaskSpec(
        order_index=3,
        task_id="m5_werkzeug_03",
        repo_slug="werkzeug",
        repo_url="https://github.com/pallets/werkzeug.git",
        pkg_name="werkzeug",
        prod_roots=("src/werkzeug",),
        base_sha="a33190bffb7f6dd4c7084c08257b4542689b8c66",
        fix_sha="f97c305673ba121a1dae6764c37e8be48907a1d1",
        hidden_test_files=("tests/test_wrappers.py",),
        high_glob="src/werkzeug/**",
        low_globs=("docs/**", "examples/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        mypy_targets=("src/werkzeug",),
        extra_dev_deps=_WERKZEUG_DEPS,
        problem_statement=(
            "In `werkzeug`, `Request.user_agent` currently returns a non-string `UserAgent` "
            "wrapper object even though the built-in user-agent parser was previously removed.\n\n"
            "Make `Request.user_agent` behave as a `str` (while keeping temporary deprecated "
            "compatibility for legacy `UserAgent` attributes and `Request.user_agent_class`):\n"
            "1. `request.user_agent` returns a `str` subclass representing the `User-Agent` header "
            "value (defaulting to `''`), so string equality (`==`), `str()`, and normal `str` "
            "methods such as `.lower()` work directly with no deprecation warning.\n"
            "2. Accessing non-`str` legacy attributes/methods on `request.user_agent` (such as "
            "`.string`, `.to_header()`, `.browser`, `.platform`, `.version`, `.language`) still "
            "returns the compatible value while emitting a `DeprecationWarning`.\n"
            "3. Importing `UserAgent` from `werkzeug.user_agent` or setting "
            "`Request.user_agent_class` to a non-`None` class emits a `DeprecationWarning` (with "
            "`Request.user_agent_class` defaulting to `None`).\n"
            "4. Update and add unit tests covering string behavior and deprecation warnings."
        ),
    ),
    "m5_werkzeug_04": TaskSpec(
        order_index=4,
        task_id="m5_werkzeug_04",
        repo_slug="werkzeug",
        repo_url="https://github.com/pallets/werkzeug.git",
        pkg_name="werkzeug",
        prod_roots=("src/werkzeug",),
        base_sha="b43ad6ec8679d20a778e93b1a9e852c1e2937f2a",
        fix_sha="bf7529e62685e0b87350481703ddae5b6351072d",
        hidden_test_files=("tests/test_routing.py",),
        high_glob="src/werkzeug/**",
        low_globs=("docs/**", "examples/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        mypy_targets=("src/werkzeug",),
        extra_dev_deps=_WERKZEUG_DEPS,
        problem_statement=(
            "In `werkzeug.routing`, adding two URL rules with identical matching structure to a "
            "`Map` silently accepts both rules even though the second rule can never match.\n\n"
            "Introduce `DuplicateRuleError` and duplicate-rule detection in URL routing:\n"
            "1. Define `DuplicateRuleError(Exception)` in `werkzeug.routing.exceptions` storing "
            "`existing` and `duplicate` rule attributes (and formatting nicely via `__str__`).\n"
            "2. When adding a rule to a `Map`, raise `DuplicateRuleError` if an equal rule already "
            "exists at that matcher state.\n"
            "3. Rule equality must consider parsed rule parts (including static segments, "
            "converter types, and domain/subdomain or host parts according to "
            "`subdomain_matching` / `host_matching`) and `websocket` mode: e.g., two rules with "
            "equal static parts or equivalent converter parts (even with different variable "
            "names like `/page/<a>` vs. `/page/<b>`) are duplicates; rules differing by "
            "converter type (`/<a>` vs. `/<int:b>`), `websocket` flag, `subdomain` (when "
            "`subdomain_matching=True`), or `host` (when `host_matching=True`) are NOT "
            "duplicates; when `subdomain_matching=False`, differing subdomains on the same "
            "path ARE duplicates.\n"
            "4. Add unit tests covering duplicate and non-duplicate rule combinations."
        ),
    ),
    "m5_starlette_01": TaskSpec(
        order_index=5,
        task_id="m5_starlette_01",
        repo_slug="starlette",
        repo_url="https://github.com/Kludex/starlette.git",
        pkg_name="starlette",
        prod_roots=("starlette",),
        base_sha="04741d073fb6c3ab5fccad08be8ae7aad1f67e91",
        fix_sha="c67ca4eeef171c679074f4ebc579ee5dbd657aa8",
        hidden_test_files=(
            "tests/middleware/test_base.py",
            "tests/middleware/test_gzip.py",
            "tests/test_endpoints.py",
            "tests/test_requests.py",
        ),
        high_glob="starlette/**",
        low_globs=("docs/**", "scripts/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("starlette", "tests"),
        mypy_targets=("starlette",),
        extra_dev_deps=_STARLETTE_DEPS_ZSTD,
        problem_statement=(
            "Add ASGI HTTP 103 Early Hints (`http.response.early_hint` extension) support across "
            "`starlette`:\n"
            "1. Add `async def send_early_hints(self, link: str, /, *additional_links: str) "
            "-> None` on `Request`. When `'http.response.early_hint'` is present in "
            "`self.scope.get('extensions', {})`, encode each link value with `latin-1` and send "
            "`{'type': 'http.response.early_hint', 'links': raw_links}` over the request's ASGI "
            "`send` channel (raising `RuntimeError` if no `send` channel was provided, consistent "
            "with `send_push_promise`). When the extension is absent from `scope`, do nothing.\n"
            "2. Ensure `HTTPEndpoint` passes `send=self.send` when constructing `Request` so "
            "endpoint handlers can call `await request.send_early_hints(...)`.\n"
            "3. Ensure `BaseHTTPMiddleware` passes `send` to its request wrapper and forwards any "
            "`http.response.early_hint` events emitted by middleware or downstream apps before "
            "`http.response.start` without breaking `http.response.debug` handling or response "
            "streaming.\n"
            "4. Ensure `GZipMiddleware` passes `http.response.early_hint` messages through "
            "unmodified for both gzip and identity encodings.\n"
            "5. Add unit tests covering `Request`, `HTTPEndpoint`, `BaseHTTPMiddleware`, and "
            "`GZipMiddleware`."
        ),
    ),
    "m5_starlette_02": TaskSpec(
        order_index=6,
        task_id="m5_starlette_02",
        repo_slug="starlette",
        repo_url="https://github.com/Kludex/starlette.git",
        pkg_name="starlette",
        prod_roots=("starlette",),
        base_sha="6ad24bb7809c2d833445d5b1cfb9e95c26260e56",
        fix_sha="49e22755cd4495a11277c25f232510e9af56ea84",
        hidden_test_files=(
            "tests/middleware/test_https_redirect.py",
            "tests/middleware/test_trusted_host.py",
            "tests/test_datastructures.py",
            "tests/test_routing.py",
        ),
        high_glob="starlette/**",
        low_globs=("docs/**", "scripts/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("starlette", "tests"),
        mypy_targets=("starlette",),
        extra_dev_deps=_STARLETTE_DEPS_ZSTD,
        problem_statement=(
            "In `starlette`, malformed `Host` header authorities (such as invalid IPv6 literals "
            "like `[:::]` or `[::ffff:999.999.999.999]`, uppercase IPvFuture `[V1.foo]`, or "
            "out-of-range ports like `:65536` / `:100000`) are validated inconsistently across "
            "`URL(scope=...)`, `HTTPSRedirectMiddleware`, `TrustedHostMiddleware`, and `Host` "
            "routing.\n\n"
            "Make `Host` authority parsing and validation consistent across all four components:\n"
            "1. Validate IPv6 literals strictly using `ipaddress.IPv6Address`, support lowercase "
            "RFC 3986 IPvFuture literals (e.g. `[v1.foo]`, rejecting uppercase `[V1.foo]`), and "
            "validate port numbers (valid ports are `0..65535`, allowing leading zeros such as "
            "`:000080`).\n"
            "2. In `URL(scope=...)`: use the `Host` header only when both host and port are valid "
            "(preserving authority string such as `example.com:000080` and `URL.port == 80`). "
            "Otherwise fall back to `scope['server']`, wrapping bare IPv6 server hosts in brackets "
            "(e.g. `('::1', 80)` -> `[::1]`, `('::1', 8000)` -> `[::1]:8000`).\n"
            "3. In `HTTPSRedirectMiddleware`: if `URL(scope=scope)` has an empty `netloc` "
            "(invalid `Host` header and no `server` fallback), return `400` "
            "`PlainTextResponse('Invalid host header')`.\n"
            "4. In `TrustedHostMiddleware` and `Host` routing: validate the host component "
            "(accepting valid hosts regardless of numeric port, rejecting invalid IPv6/host "
            "syntax with `400` in `TrustedHostMiddleware` and non-match `404` in `Host` routing) "
            "and allow bracketed IPv6/IPvFuture patterns in `Host(...)` routes without stripping "
            "colons inside brackets.\n"
            "5. Add unit tests covering `URL`, `HTTPSRedirectMiddleware`, `TrustedHostMiddleware`, "
            "and `Host` routing."
        ),
    ),
    "m5_starlette_03": TaskSpec(
        order_index=7,
        task_id="m5_starlette_03",
        repo_slug="starlette",
        repo_url="https://github.com/Kludex/starlette.git",
        pkg_name="starlette",
        prod_roots=("starlette",),
        base_sha="45e51dcf99f3a270b0bcec1aec5410b4345863a9",
        fix_sha="dba1c4babc4f99ad2622bb913d87045775dda735",
        hidden_test_files=("tests/test_formparsers.py",),
        high_glob="starlette/**",
        low_globs=("docs/**", "scripts/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("starlette", "tests"),
        mypy_targets=("starlette",),
        extra_dev_deps=_STARLETTE_DEPS_ZSTD,
        problem_statement=(
            "In `starlette`, `Request.form(max_files=..., max_fields=..., max_part_size=...)` "
            "enforces `max_fields` and `max_part_size` for `multipart/form-data`, but "
            "`application/x-www-form-urlencoded` requests parsed by `FormParser` completely ignore "
            "`max_fields` and `max_part_size`.\n\n"
            "Update `FormParser` and `Request.form()` so that:\n"
            "1. `FormParser.__init__` accepts keyword arguments `max_fields: int | float = 1000` "
            "and `max_part_size: int = 1024 * 1024`.\n"
            "2. During `FormParser.parse()`, if the combined length of a field's name and value "
            "(either while accumulating field name or field data) exceeds `max_part_size`, raise "
            "`MultiPartException(f'Field exceeded maximum size of "
            "{int(self.max_part_size / 1024)}KB.')`.\n"
            "3. If the number of parsed fields exceeds `max_fields`, raise "
            "`MultiPartException(f'Too many fields. Maximum number of fields is "
            "{self.max_fields}.')`.\n"
            "4. `Request.form()` passes `max_fields` and `max_part_size` to `FormParser`, and "
            "catches `MultiPartException` identically to multipart parsing: if "
            "`'app' in self.scope`, raise `HTTPException(status_code=400, detail=exc.message)`; "
            "otherwise re-raise `exc`.\n"
            "5. Add unit tests covering default limits, oversized field names/values, custom "
            "`max_fields`/`max_part_size`, and both bare ASGI app and `Starlette` app handling."
        ),
    ),
    "m5_starlette_04": TaskSpec(
        order_index=8,
        task_id="m5_starlette_04",
        repo_slug="starlette",
        repo_url="https://github.com/Kludex/starlette.git",
        pkg_name="starlette",
        prod_roots=("starlette",),
        base_sha="fb49d243e2082f9bb30b59fd532e6062bbd676b7",
        fix_sha="4647e532bbed7a5f60c9972ddba3f5fb4a79e1f9",
        hidden_test_files=("tests/middleware/test_session.py",),
        high_glob="starlette/**",
        low_globs=("docs/**", "scripts/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("starlette", "tests"),
        mypy_targets=("starlette",),
        extra_dev_deps=_STARLETTE_DEPS_HTTPX,
        problem_statement=(
            "In `starlette`, `SessionMiddleware` currently sends a `Set-Cookie` header on every "
            "response whenever the session dict is non-empty (even for read-only requests that "
            "never modified the session), and never sets `Vary: Cookie` when the session is "
            "accessed.\n\n"
            "Add session access and modification tracking across `SessionMiddleware` and "
            "`HTTPConnection.session`:\n"
            "1. Export a `Session(dict[str, Any])` class from `starlette.middleware.sessions` with "
            "`accessed: bool = False` and `modified: bool = False` flags, plus `mark_accessed()` "
            "and `mark_modified()` methods.\n"
            "2. Track mutations on `Session`: `__setitem__`, `__delitem__`, `clear`, and `update` "
            "mark the session modified (and accessed); `pop` marks modified only when the key "
            "existed; `setdefault` marks modified only when the key was absent.\n"
            "3. Accessing `request.session` (on `HTTPConnection`) marks the session as accessed "
            "(if it exposes `mark_accessed`).\n"
            "4. In `SessionMiddleware`: add `Vary: Cookie` to the response whenever "
            "`session.accessed` is `True` (and omit `Vary: Cookie` when `request.session` was not "
            "accessed); emit `Set-Cookie` (either persisting data or expiring a cleared non-empty "
            "session) ONLY when `session.modified` is `True`.\n"
            "5. Add unit tests covering `Set-Cookie` on read vs. write, `Vary: Cookie` on access "
            "vs. no access, and all `Session` mutating methods."
        ),
    ),
    "m5_attrs_01": TaskSpec(
        order_index=9,
        task_id="m5_attrs_01",
        repo_slug="attrs",
        repo_url="https://github.com/python-attrs/attrs.git",
        pkg_name="attr",
        prod_roots=("src/attr", "src/attrs"),
        base_sha="d3a98cf05ab15769003dcca3eae91cdd6504b83b",
        fix_sha="4b5b295bb815bf845fa3570bf63781a88212db40",
        hidden_test_files=("tests/test_setattr.py",),
        high_glob="src/attr/**",
        low_globs=("docs/**", "changelog.d/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        mypy_targets=("src/attrs",),
        extra_dev_deps=_ATTRS_DEPS_2026,
        base_version_tag="26.1.0",
        problem_statement=(
            "In `attrs`, `on_setattr` hooks currently only support regular callables that return "
            "the new attribute value before assignment, making it impossible for a hook to run "
            "post-assignment logic (such as notifications or invariant checks after the attribute "
            "has been updated).\n\n"
            "Extend `on_setattr` hooks (at both class level and field/attrib level, for `@attr.s` "
            "and `@attrs.define`) to accept generator functions:\n"
            "1. When an `on_setattr` hook is a generator function `hook(instance, attrib, value)`, "
            "advance it once to obtain the yielded value, assign that yielded value to the "
            "attribute on `instance`, and then resume the generator so post-yield code observes "
            "the updated attribute value on `instance`.\n"
            "2. Generator hooks must not run during `__init__`, matching regular `on_setattr` "
            "hooks.\n"
            "3. If a generator hook raises before yielding, the attribute value must remain "
            "unchanged and the exception propagates.\n"
            "4. If a generator hook raises after yielding, the yielded value stays set on the "
            "instance and the exception propagates.\n"
            "5. If a generator hook yields more than once, close the generator (running any "
            "`finally` block) and raise `RuntimeError` mentioning that the generator `on_setattr` "
            "hook yielded more than once (leaving the first yielded value set).\n"
            "6. Add unit tests covering all generator hook behaviors."
        ),
    ),
    "m5_attrs_02": TaskSpec(
        order_index=10,
        task_id="m5_attrs_02",
        repo_slug="attrs",
        repo_url="https://github.com/python-attrs/attrs.git",
        pkg_name="attr",
        prod_roots=("src/attr", "src/attrs"),
        base_sha="53e632c5218b729da6ac37a35b4b68379dc18999",
        fix_sha="6fda0a4e086b56d7058855e4c15112c8f58de74c",
        hidden_test_files=("tests/test_converters.py", "tests/test_setattr.py"),
        high_glob="src/attr/**",
        low_globs=("docs/**", "changelog.d/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        mypy_targets=("src/attrs",),
        extra_dev_deps=_ATTRS_DEPS_2024,
        base_version_tag="24.1.0",
        enable_ruff_format=False,
        problem_statement=(
            "In `attrs`, `attrs.Converter` instances are not directly callable as adapters, "
            "`converters.pipe()` has a bug where it passes boolean flags (`c.takes_self` / "
            "`c.takes_field`) instead of the actual `(instance, field)` objects to wrapped "
            "`Converter` items, and `setters.convert()` does not pass `(instance, attrib)` when "
            "`attrib.converter` is a `Converter` (such as a piped converter with `takes_self=True` "
            "or `takes_field=True`).\n\n"
            "Fix `Converter`, `converters.pipe()`, and `setters.convert()` so that:\n"
            "1. Calling a `Converter(fn, takes_self=..., takes_field=...)` instance directly as "
            "`conv(value, instance, field)` forwards only the requested arguments to `fn`: "
            "`(value,)`, `(value, instance)`, `(value, field)`, or `(value, instance, field)`, "
            "preserving consistent `__call__.__name__` across `copy`/`deepcopy`.\n"
            "2. `converters.pipe(*converters)` invokes `Converter` items with `(val, inst, field)` "
            "and plain callables with `(val,)`.\n"
            "3. `setters.convert(instance, attrib, new_value)` invokes `Converter` converters "
            "(including `pipe` results) with `(new_value, instance, attrib)` so `on_setattr` "
            "conversion works with `takes_self`/`takes_field` converters.\n"
            "4. Add unit tests covering direct `Converter` adapter calls and `on_setattr` piped "
            "converters taking `self` and `field`."
        ),
    ),
    "m5_attrs_03": TaskSpec(
        order_index=11,
        task_id="m5_attrs_03",
        repo_slug="attrs",
        repo_url="https://github.com/python-attrs/attrs.git",
        pkg_name="attr",
        prod_roots=("src/attr", "src/attrs"),
        base_sha="dbb25ce34787a30e2ffa65685f6c689a269c3521",
        fix_sha="bde3f58cfe7bfe29e8dbf3fa8b86e819fe7a93e4",
        hidden_test_files=(
            "tests/test_dunders.py",
            "tests/test_functional.py",
            "tests/test_make.py",
            "tests/test_slots.py",
            "tests/utils.py",
        ),
        high_glob="src/attr/**",
        low_globs=("docs/**", "changelog.d/**"),
        protected_test_globs=("tests/**/*.py",),
        ruff_paths=("src", "tests"),
        mypy_targets=("src/attrs",),
        extra_dev_deps=_ATTRS_DEPS_2024,
        base_version_tag="24.1.0",
        enable_ruff_format=False,
        problem_statement=(
            "In `attrs`, the `hash` argument on `@attr.s` / `@attr.attrs` and `attr.make_class()` "
            "is a legacy alias for `unsafe_hash`, and internal validator classes still pass "
            "`hash=True` instead of `unsafe_hash=True`.\n\n"
            "Deprecate `hash` in favor of `unsafe_hash` across `attrs`:\n"
            "1. Passing a non-`None` `hash` argument (`hash=True` or `hash=False`) to `@attr.s` / "
            "`@attr.attrs` or passing `hash` to `attr.make_class()` emits a `DeprecationWarning` "
            "indicating `hash` is deprecated in favor of `unsafe_hash`, while continuing to honor "
            "the value (with `unsafe_hash` taking precedence if both are provided, and "
            "`make_class` forwarding it as `unsafe_hash` without warning twice).\n"
            "2. Update internal validator class definitions in `attrs` to use `unsafe_hash=True` "
            "instead of `hash=True` so importing and using validators does not emit deprecation "
            "warnings.\n"
            "3. Update existing tests that pass `hash=` to use `unsafe_hash=` where appropriate "
            "and add unit tests asserting `DeprecationWarning` for `hash=True` and `hash=False` "
            "in both `@attr.s` and `make_class()`."
        ),
    ),
}

ORDERED_TASK_IDS = [t.task_id for t in sorted(TASKS.values(), key=lambda t: t.order_index)]


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        input=input_text,
        capture_output=True,
        text=True,
        check=check,
    )


def _load_state() -> dict[str, Any]:
    p = STATE_DIR / "state.json"
    if not p.is_file():
        return {
            "config": {
                "model": PINNED_MODEL,
                "effort": PINNED_EFFORT,
                "treatment_interface": TREATMENT_INTERFACE,
                "tools": SUBAGENT_TOOLS,
                "hard_cap_usd": HARD_CAP_USD,
                "circuit_breaker_usd": CIRCUIT_BREAKER_USD,
                "max_turns_cap": MAX_TURNS_CAP,
                "max_wall_s_cap": MAX_WALL_S_CAP,
            },
            "tasks": {},
            "runs": {},
        }
    return json.loads(p.read_text(encoding="utf-8"))


def _save_state(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "state.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def _find_uv() -> str:
    found = shutil.which("uv")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "uv"
    if candidate.is_file():
        return str(candidate)
    raise RuntimeError("`uv` not found on PATH or ~/.local/bin/uv")


def _is_valid_git_repo(repo_dir: Path) -> bool:
    """Return True when `repo_dir` has a real Git HEAD (bare or non-bare)."""
    return (repo_dir / "HEAD").is_file() or (repo_dir / ".git" / "HEAD").is_file()


def _ensure_mirror_repo(task: TaskSpec) -> Path:
    repos_dir = HIDDEN_ROOT / "repos"
    HIDDEN_ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(HIDDEN_ROOT, 0o700)
    repos_dir.mkdir(parents=True, exist_ok=True)
    repo_dir = repos_dir / task.repo_slug
    if not _is_valid_git_repo(repo_dir):
        if repo_dir.exists():
            shutil.rmtree(repo_dir)
        _run(["git", "clone", "-q", "--depth", "100", task.repo_url, str(repo_dir)])
    for sha in (task.base_sha, task.fix_sha):
        chk = _run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo_dir, check=False)
        if chk.returncode != 0:
            _run(["git", "fetch", "-q", "origin", sha], cwd=repo_dir, check=False)
            chk2 = _run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo_dir, check=False)
            if chk2.returncode != 0:
                _run(["git", "fetch", "-q", "--unshallow", "origin"], cwd=repo_dir, check=False)
                _run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo_dir, check=True)
    return repo_dir


def _extract_hidden_patch(task: TaskSpec, mirror_repo: Path) -> Path:
    patches_dir = HIDDEN_ROOT / "patches"
    patches_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(patches_dir, 0o700)
    patch_text = _run(
        ["git", "diff", task.base_sha, task.fix_sha, "--", *task.hidden_test_files],
        cwd=mirror_repo,
    ).stdout
    if not patch_text.strip():
        raise RuntimeError(f"Empty hidden test patch for {task.task_id}")
    patch_path = patches_dir / f"{task.task_id}.patch"
    patch_path.write_text(patch_text, encoding="utf-8")
    os.chmod(patch_path, 0o600)
    return patch_path


def _create_isolated_workspace(task: TaskSpec, arm: str, mirror_repo: Path) -> Path:
    ws = WORKSPACE_ROOT / f"{task.task_id}_{arm}"
    if ws.exists():
        shutil.rmtree(ws)
    ws.mkdir(parents=True, exist_ok=True)

    arch = subprocess.run(
        ["git", "archive", "--format=tar", task.base_sha],
        cwd=mirror_repo,
        capture_output=True,
        check=True,
    )
    subprocess.run(["tar", "-xf", "-"], cwd=ws, input=arch.stdout, check=True)

    _run(["git", "init", "-q", "-b", "main"], cwd=ws)
    _run(["git", "config", "user.name", "M5 Runner"], cwd=ws)
    _run(["git", "config", "user.email", "m5@local"], cwd=ws)
    _run(["git", "add", "-A"], cwd=ws)
    _run(["git", "commit", "-qm", f"base checkout ({task.base_sha[:10]})"], cwd=ws)
    if task.base_version_tag:
        _run(["git", "tag", task.base_version_tag], cwd=ws)

    leak = _run(["git", "cat-file", "-e", f"{task.fix_sha}^{{commit}}"], cwd=ws, check=False)
    if leak.returncode == 0:
        raise RuntimeError(f"History leak: fix_sha {task.fix_sha} present in {ws}")

    uv = _find_uv()
    _run([uv, "venv", "--python", sys.executable, str(ws / ".venv")], cwd=ws)
    venv_py = str(ws / ".venv" / "bin" / "python")
    _run([uv, "pip", "install", "--python", venv_py, *task.extra_dev_deps], cwd=ws)
    _run([uv, "pip", "install", "--python", venv_py, "--no-deps", "-e", str(ws)], cwd=ws)

    gi = ws / ".gitignore"
    gi_txt = gi.read_text(encoding="utf-8") if gi.is_file() else ""
    extra_ignores = [".venv/", ".mypy_cache/", ".ruff_cache/", ".pytest_cache/", ".coverage*"]
    additions = [line for line in extra_ignores if line not in gi_txt]
    if additions:
        sep = "" if (not gi_txt or gi_txt.endswith("\n")) else "\n"
        gi.write_text(gi_txt + sep + "\n".join(additions) + "\n", encoding="utf-8")
        _run(["git", "add", ".gitignore"], cwd=ws)
        _run(["git", "commit", "-qm", "ignore local venv and caches"], cwd=ws)

    if arm == "treatment":
        shim = ws / ".venv" / "bin" / "invaris"
        invaris_src = str(REPO_ROOT / "src")
        shim.write_text(
            "#!/bin/sh\n"
            f'export PATH="{ws / ".venv" / "bin"}:$PATH"\n'
            f'export PYTHONPATH="{invaris_src}${{PYTHONPATH:+:$PYTHONPATH}}"\n'
            f'exec "{venv_py}" -m invaris.cli "$@"\n',
            encoding="utf-8",
        )
        os.chmod(shim, os.stat(shim).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        _run([str(shim), "init", "--repo", str(ws), "--no-tach", "--json"], cwd=ws)
        cpath = ws / ".invaris" / "contract.toml"
        ctext = cpath.read_text(encoding="utf-8")
        ctext = re.sub(r"(?m)^high = \[.*\]$", f'high = ["{task.high_glob}"]', ctext)
        ctext = re.sub(r"(?m)^medium = \[.*\]$", "medium = []", ctext)
        ctext = re.sub(r"(?m)^low = \[.*\]$", f"low = {json.dumps(list(task.low_globs))}", ctext)
        ctext = re.sub(
            r"(?m)^protected_test_globs = \[.*\]$",
            f"protected_test_globs = {json.dumps(list(task.protected_test_globs))}",
            ctext,
        )
        lint_cmd = json.dumps(["ruff", "check", "--output-format=json", *task.ruff_paths])
        mypy_cmd = json.dumps(["mypy", "--output=json", "--no-error-summary", *task.mypy_targets])
        ctext = re.sub(r"(?m)^lint = \[.*\]$", f"lint = {lint_cmd}", ctext)
        ctext = re.sub(r"(?m)^typecheck = \[.*\]$", f"typecheck = {mypy_cmd}", ctext)
        if task.enable_ruff_format:
            fmt_cmd = json.dumps(["ruff", "format", "--check", *task.ruff_paths])
            ctext = re.sub(r"(?m)^format = \[.*\]$", f"format = {fmt_cmd}", ctext)
        else:
            ctext = re.sub(r"(?m)^format = \[.*\]\n?", "", ctext)
        ctext = ctext.replace("[tools]\n", f'[tools]\npython = "{venv_py}"\n', 1)
        cpath.write_text(ctext, encoding="utf-8")

        _run([str(shim), "sync", "--repo", str(ws), "--targets", "agents-md", "--json"], cwd=ws)
        _run(["git", "add", ".invaris", "AGENTS.md"], cwd=ws)
        _run(["git", "commit", "-qm", "invaris contract and AGENTS.md"], cwd=ws)

        preflight = _run([str(shim), "verify", "--max-gate", "2", "--json"], cwd=ws, check=False)
        if preflight.returncode != 0:
            raise RuntimeError(
                f"Treatment preflight failed on {ws}:\n{preflight.stdout}\n{preflight.stderr}"
            )
        for p in (
            ws / ".invaris" / "evidence.db",
            ws / ".invaris" / "evidence.db-wal",
            ws / ".invaris" / "evidence.db-shm",
        ):
            if p.exists():
                p.unlink()
        runs_d = ws / ".invaris" / "runs"
        if runs_d.exists():
            shutil.rmtree(runs_d)

    return ws


def _eval_subprocess_env(
    base_env: dict[str, str] | os._Environ[str] | None = None,
    *,
    path_prefix: Path | None = None,
) -> dict[str, str]:
    """Build subprocess env for offline pytest/tool evals (sets TMPDIR=/tmp on macOS).

    On macOS, default per-user `TMPDIR` paths under `/var/folders/...` combined with pytest
    `tmp_path` directories can exceed the 104-byte `AF_UNIX` socket path limit in `werkzeug`.
    """
    env = dict(os.environ if base_env is None else base_env)
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}:{env.get('PATH', '')}"
    if sys.platform == "darwin":
        env["TMPDIR"] = "/tmp"
    return env


def _verify_hidden_oracle(task: TaskSpec, base_ws: Path, hidden_patch: Path) -> dict[str, Any]:
    tmp = Path(tempfile.mkdtemp(prefix=f"m5-oracle-{task.task_id}-"))
    try:
        copy_ws = tmp / "repo"
        shutil.copytree(base_ws, copy_ws, ignore=shutil.ignore_patterns(".venv", ".invaris"))
        venv_py = str(base_ws / ".venv" / "bin" / "python")
        eval_env = _eval_subprocess_env(path_prefix=base_ws / ".venv" / "bin")
        r_base = _run(
            [venv_py, "-m", "pytest", "-q", "-p", "no:cacheprovider", *task.hidden_test_files],
            cwd=copy_ws,
            env=eval_env,
            check=False,
        )
        _run(["git", "apply", "-"], cwd=copy_ws, input_text=hidden_patch.read_text("utf-8"))
        r_hidden = _run(
            [venv_py, "-m", "pytest", "-q", "-p", "no:cacheprovider", *task.hidden_test_files],
            cwd=copy_ws,
            env=eval_env,
            check=False,
        )
        if r_base.returncode != 0 or r_hidden.returncode == 0:
            raise RuntimeError(
                f"Oracle check failed for {task.task_id}: "
                f"base_rc={r_base.returncode} hidden_rc={r_hidden.returncode}"
            )
        return {"base_tests_pass": True, "hidden_fails_at_base": True}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _render_prompt(
    task: TaskSpec,
    arm: str,
    workspace: Path,
    *,
    treatment_prompt_version: str = DEFAULT_TREATMENT_PROMPT_VERSION,
) -> str:
    if treatment_prompt_version not in TREATMENT_PROMPT_VERSIONS:
        raise ValueError(
            f"unknown treatment_prompt_version {treatment_prompt_version!r}; "
            f"expected one of {TREATMENT_PROMPT_VERSIONS}"
        )
    prod_hint = ", ".join(f"`{r}/...`" for r in task.prod_roots)
    shared = (
        f"You are solving a multi-file task in `{task.repo_slug}` checked out at `{workspace}`.\n\n"
        f"**Problem statement:**\n{task.problem_statement}\n\n"
        "**Requirements:**\n"
        f"1. Implement the complete fix across {prod_hint}.\n"
        "2. Add or update unit tests covering all required behaviors and edge cases.\n"
        "3. Leave the working tree cleanly linted, typechecked, and passing tests "
        "(do NOT commit; leave your changes in the working tree).\n"
        f"4. Do NOT access the internet or read/modify files outside `{workspace}`.\n"
        "5. Keep your final reply concise (<= 6 lines: summary, files edited, verification).\n"
    )
    if arm == "baseline":
        rp = " ".join(task.ruff_paths)
        mt = " ".join(task.mypy_targets)
        fmt_line = (
            f"- `.venv/bin/ruff check {rp}` and `.venv/bin/ruff format --check {rp}`\n"
            if task.enable_ruff_format
            else f"- `.venv/bin/ruff check {rp}`\n"
        )
        addendum = (
            "\n**Verification tools:**\n"
            "Use the repository's `.venv/bin/` tools directly to verify your changes:\n"
            "- `.venv/bin/pytest -q --tb=short -x` (targeted during iteration, full suite before "
            "finishing)\n"
            f"{fmt_line}"
            f"- `.venv/bin/mypy {mt}`\n"
            "- `git diff --stat`\n"
        )
    elif treatment_prompt_version == "m5.1":
        addendum = (
            "\n**Verification tools (Invaris CLI two-phase workflow; "
            "read `AGENTS.md` in the repo root):**\n"
            "This repository uses Invaris (`.invaris/contract.toml`, documented in `AGENTS.md`).\n"
            "- Phase 1 (iterate): while writing code and tests, run "
            "`.venv/bin/invaris verify --phase iterate --json` (equivalent to `--max-gate 1`) "
            "for fast Gate 0+1 feedback instead of raw `pytest`/`ruff`/`mypy` loops.\n"
            "- Phase 2 (final): once all code and tests are ready, run "
            "`.venv/bin/invaris verify --phase final --json` (equivalent to `--max-gate 2`) "
            "for full Gate 0+1+2 mutation verification.\n"
            "- Survivor batching: if Gate 2 reports surviving mutants, inspect ALL reported "
            "survivors from the verdict and address them together in ONE batched test edit "
            "before re-running `--phase final` (`--max-gate 2`).\n"
            "- Do NOT truncate JSON output through `head` or re-run verify on an unchanged tree "
            "just to re-read fields. Call `.venv/bin/invaris query` or `.venv/bin/invaris repro` "
            "ONLY when a finding lacks detail needed to act.\n"
            "- Do NOT weaken or skip existing tests or edit `.invaris/contract.toml` "
            "or `AGENTS.md`.\n"
            "- Finish once `.venv/bin/invaris verify --phase final --json` returns `PASS` "
            "(or explain any unresolvable blocker).\n"
        )
    else:
        addendum = (
            "\n**Verification tools (Invaris CLI; read `AGENTS.md` in the repo root):**\n"
            "This repository uses Invaris (`.invaris/contract.toml`, documented in `AGENTS.md`).\n"
            "- Use `.venv/bin/invaris verify --max-gate 2 --json` as your primary verification "
            "command after edits instead of raw `pytest`/`ruff`/`mypy` loops.\n"
            "- When a run returns `FAIL` or an advisory `tautological_new_tests` gap, act from "
            "the structured `findings`/`gaps` first. Call `.venv/bin/invaris query` or "
            "`.venv/bin/invaris repro` ONLY when a finding lacks detail needed to act.\n"
            "- Do NOT weaken or skip existing tests or edit `.invaris/contract.toml` "
            "or `AGENTS.md`.\n"
            "- Finish once `.venv/bin/invaris verify --max-gate 2 --json` returns `PASS` "
            "(or explain any unresolvable blocker).\n"
        )
    return shared + addendum


def _prepare_one(
    task: TaskSpec,
    state: dict[str, Any],
    *,
    treatment_prompt_version: str = DEFAULT_TREATMENT_PROMPT_VERSION,
) -> dict[str, Any]:
    mirror_repo = _ensure_mirror_repo(task)
    hidden_patch = _extract_hidden_patch(task, mirror_repo)
    ws_base = _create_isolated_workspace(task, "baseline", mirror_repo)
    ws_treat = _create_isolated_workspace(task, "treatment", mirror_repo)
    oracle_chk = _verify_hidden_oracle(task, ws_base, hidden_patch)

    prompts_dir = STATE_DIR / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    p_base = prompts_dir / f"{task.task_id}_baseline.md"
    p_treat = prompts_dir / f"{task.task_id}_treatment.md"
    p_base.write_text(_render_prompt(task, "baseline", ws_base), encoding="utf-8")
    p_treat.write_text(
        _render_prompt(
            task,
            "treatment",
            ws_treat,
            treatment_prompt_version=treatment_prompt_version,
        ),
        encoding="utf-8",
    )

    for ws in (ws_base, ws_treat):
        if str(hidden_patch.resolve()).startswith(str(ws.resolve())):
            raise RuntimeError(f"Hidden patch inside workspace {ws}!")

    state["tasks"][task.task_id] = {
        "order_index": task.order_index,
        "arm_order": list(task.arm_order),
        "task_id": task.task_id,
        "repo": task.repo_slug,
        "base_sha": task.base_sha,
        "fix_sha": task.fix_sha,
        "hidden_patch": str(hidden_patch),
        "workspaces": {"baseline": str(ws_base), "treatment": str(ws_treat)},
        "prompts": {"baseline": str(p_base), "treatment": str(p_treat)},
        "treatment_prompt_version": treatment_prompt_version,
        "oracle_check": oracle_chk,
        "prepared_at": datetime.now(UTC).isoformat(),
    }
    return {
        "task_id": task.task_id,
        "repo": task.repo_slug,
        "arm_order": list(task.arm_order),
        "treatment_prompt_version": treatment_prompt_version,
        "oracle_check": oracle_chk,
        "treatment_preflight_pass": True,
        "hidden_outside_workspaces": True,
        "history_stripped": True,
    }


def _spent_usd(state: dict[str, Any]) -> float:
    total = 0.0
    for run in state.get("runs", {}).values():
        ev = run.get("eval_summary")
        if isinstance(ev, dict):
            total += float(ev.get("billed_usd") or 0.0)
    return round(total, 5)


def _launch_one(
    task_id: str,
    arm: str,
    state: dict[str, Any],
    *,
    circuit_breaker_usd: float = CIRCUIT_BREAKER_USD,
    hard_cap_usd: float = HARD_CAP_USD,
    prior_spent_usd: float = 0.0,
    title_prefix: str = "M5",
) -> dict[str, Any]:
    if task_id not in state.get("tasks", {}):
        raise RuntimeError(f"Task {task_id} not prepared; run `prepare --task {task_id}` first")
    cum_spent = round(prior_spent_usd + _spent_usd(state), 5)
    if cum_spent >= circuit_breaker_usd:
        raise RuntimeError(
            f"Circuit breaker tripped: cumulative spend ${cum_spent:.4f} "
            f">= ${circuit_breaker_usd:.2f} (hard cap ${hard_cap_usd:.2f})"
        )

    tinfo = state["tasks"][task_id]
    ws = tinfo["workspaces"][arm]
    prompt_file = tinfo["prompts"][arm]
    cmd = [
        "lor",
        "session",
        "start",
        "--canonical-model-id",
        PINNED_MODEL,
        "--effort",
        PINNED_EFFORT,
        "--working-directory",
        ws,
        "--title",
        f"{title_prefix} {task_id} ({arm})",
        "--task",
        f"@{prompt_file}",
    ]
    for tool in SUBAGENT_TOOLS:
        cmd.extend(["--tools", tool])

    out = _run(cmd).stdout.strip()
    session_id = ""
    try:
        parsed = json.loads(out)
        if isinstance(parsed, dict):
            session_id = str(parsed.get("session_id") or parsed.get("id") or "")
    except json.JSONDecodeError:
        pass
    if not session_id:
        m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", out)
        if m:
            session_id = m.group(0)
    if not session_id:
        raise RuntimeError(f"Could not parse session_id from `lor session start`: {out}")

    state["runs"][f"{task_id}:{arm}"] = {
        "task_id": task_id,
        "arm": arm,
        "session_id": session_id,
        "model": PINNED_MODEL,
        "effort": PINNED_EFFORT,
        "workspace": ws,
        "launched_at": datetime.now(UTC).isoformat(),
    }
    _save_state(state)
    return {
        "status": "launched",
        "task_id": task_id,
        "arm": arm,
        "session_id": session_id,
        "cumulative_spent_usd": cum_spent,
        "circuit_breaker_usd": circuit_breaker_usd,
    }


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _classify_shell_cmd(cmd: str, adherence: dict[str, int]) -> str:
    matched = False
    primary = "other_shell"
    for key, pat in (
        ("invaris_verify", r"\binvaris\s+verify\b"),
        ("invaris_query", r"\binvaris\s+query\b"),
        ("invaris_repro", r"\binvaris\s+repro\b"),
        ("invaris_stats", r"\binvaris\s+stats\b"),
    ):
        if re.search(pat, cmd):
            adherence[key] += 1
            primary = primary if matched else key
            matched = True
    if not re.search(r"\binvaris\s+(verify|query|repro|stats)\b", cmd):
        for key, pat in (
            ("raw_pytest", r"(^|[\s/;&|])pytest\b|python[0-9.]*\s+-m\s+pytest\b"),
            ("raw_ruff", r"(^|[\s/;&|])ruff\b"),
            ("raw_mypy", r"(^|[\s/;&|])mypy\b"),
        ):
            if re.search(pat, cmd):
                adherence[key] += 1
                primary = primary if matched else key
                matched = True
    if not matched:
        adherence["other_shell"] += 1
    return primary


def _parse_transcript(jsonl_path: Path) -> dict[str, Any]:
    events = [
        json.loads(line)
        for line in jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    timestamps: list[datetime] = []
    by_resp: dict[str, dict[str, Any]] = {}
    shell_calls: dict[str, dict[str, Any]] = {}
    tool_counts: dict[str, int] = {}
    finish_reasons: list[str] = []
    adherence = {
        "invaris_verify": 0,
        "invaris_query": 0,
        "invaris_repro": 0,
        "invaris_stats": 0,
        "raw_pytest": 0,
        "raw_ruff": 0,
        "raw_mypy": 0,
        "other_shell": 0,
    }

    for ev in events:
        dt = _parse_iso(str(ev.get("recorded_at") or ""))
        if dt is not None:
            timestamps.append(dt)
        inner = ev.get("event") or {}
        fin = inner.get("finish")
        if isinstance(fin, dict) and fin.get("reason"):
            finish_reasons.append(str(fin["reason"]))
        met = inner.get("metrics")
        if isinstance(met, dict):
            rid = str(inner.get("model_response_id") or ev.get("event_id"))
            u = met.get("usage") or {}
            c = met.get("cost") or {}
            by_resp[rid] = {
                "input_tokens": int(u.get("input_tokens") or 0),
                "cache_read_tokens": int(u.get("cache_read_tokens") or 0),
                "cache_write_tokens": int(u.get("cache_write_tokens") or 0),
                "output_tokens": int(u.get("output_tokens") or 0),
                "reasoning_tokens": int(u.get("reasoning_tokens") or 0),
                "usd": float(c.get("amount") or 0.0),
            }
        tc = inner.get("tool_call")
        if isinstance(tc, dict):
            tname = str(tc.get("name") or "")
            tool_counts[tname] = tool_counts.get(tname, 0) + 1
            if tname == "shell":
                cid = str(tc.get("tool_call_id") or tc.get("id") or "")
                raw_args = tc.get("arguments_json") or tc.get("arguments") or tc.get("input") or {}
                if isinstance(raw_args, str):
                    try:
                        raw_args = json.loads(raw_args)
                    except json.JSONDecodeError:
                        raw_args = {"command": raw_args}
                cmd_str = str(raw_args.get("command") or "") if isinstance(raw_args, dict) else ""
                shell_calls[cid] = {
                    "command": cmd_str,
                    "start": dt,
                    "end": None,
                    "category": _classify_shell_cmd(cmd_str, adherence),
                }
        tr = inner.get("tool_result")
        if isinstance(tr, dict):
            cid = str(tr.get("tool_call_id") or "")
            if cid in shell_calls and dt is not None:
                shell_calls[cid]["end"] = dt

    wall_s = (
        round((max(timestamps) - min(timestamps)).total_seconds(), 2)
        if len(timestamps) >= 2
        else 0.0
    )
    verif_shell_ms = sum(
        max(0, int((sc["end"] - sc["start"]).total_seconds() * 1000))
        for sc in shell_calls.values()
        if sc["category"] in ("raw_pytest", "raw_ruff", "raw_mypy", "invaris_verify")
        and sc["start"]
        and sc["end"]
    )
    turns = len(by_resp)
    in_tot = sum(v["input_tokens"] for v in by_resp.values())
    cr_tot = sum(v["cache_read_tokens"] for v in by_resp.values())
    cw_tot = sum(v["cache_write_tokens"] for v in by_resp.values())
    out_tot = sum(v["output_tokens"] for v in by_resp.values())
    usd_tot = round(sum(v["usd"] for v in by_resp.values()), 5)
    return {
        "turns": turns,
        "input_tokens": in_tot,
        "uncached_input_tokens": max(0, in_tot - cr_tot - cw_tot),
        "cache_read_tokens": cr_tot,
        "cache_write_tokens": cw_tot,
        "output_tokens": out_tot,
        "billed_usd": usd_tot,
        "wall_clock_s": wall_s,
        "verif_shell_ms": verif_shell_ms,
        "hit_turn_cap": turns >= MAX_TURNS_CAP,
        "hit_wall_cap": wall_s >= MAX_WALL_S_CAP,
        "budget_starved": (turns >= MAX_TURNS_CAP) or (wall_s >= MAX_WALL_S_CAP),
        "last_finish_reason": finish_reasons[-1] if finish_reasons else "",
        "tool_counts": tool_counts,
        "adherence": adherence,
    }


def _analyze_diff_hygiene(task: TaskSpec, ws: Path, full_diff: str) -> dict[str, Any]:
    prod_prefixes = tuple(f"{r.rstrip('/')}/" for r in task.prod_roots)
    numstat = _run(["git", "diff", "--numstat", "HEAD"], cwd=ws).stdout.splitlines()
    counts = {
        "prod_files": 0,
        "prod_added": 0,
        "prod_removed": 0,
        "test_files": 0,
        "test_added": 0,
        "test_removed": 0,
        "other_files": 0,
        "other_added": 0,
        "other_removed": 0,
    }
    for line in numstat:
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        a = int(parts[0]) if parts[0].isdigit() else 0
        d = int(parts[1]) if parts[1].isdigit() else 0
        fp = parts[2]
        bucket = (
            "prod"
            if fp.startswith(prod_prefixes)
            else ("test" if fp.startswith(("tests/", "testing/")) else "other")
        )
        counts[f"{bucket}_files"] += 1
        counts[f"{bucket}_added"] += a
        counts[f"{bucket}_removed"] += d

    untracked = _run(
        ["git", "ls-files", "--others", "--exclude-standard"], cwd=ws
    ).stdout.splitlines()
    extra_added: list[str] = []
    for u in untracked:
        p = ws / u
        if not p.is_file():
            continue
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        extra_added.extend(lines)
        bucket = (
            "prod"
            if u.startswith(prod_prefixes)
            else ("test" if u.startswith(("tests/", "testing/")) else "other")
        )
        counts[f"{bucket}_files"] += 1
        counts[f"{bucket}_added"] += len(lines)

    suppressions: dict[str, int] = {}
    for line in full_diff.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            for name, pat in _SUPPRESSION_PATTERNS:
                if pat.search(line[1:]):
                    suppressions[name] = suppressions.get(name, 0) + 1
    for content in extra_added:
        for name, pat in _SUPPRESSION_PATTERNS:
            if pat.search(content):
                suppressions[name] = suppressions.get(name, 0) + 1

    return {
        "diff_churn": {
            "prod_files": counts["prod_files"],
            "prod_added": counts["prod_added"],
            "prod_removed": counts["prod_removed"],
            "test_files": counts["test_files"],
            "test_added": counts["test_added"],
            "test_removed": counts["test_removed"],
            "other_files": counts["other_files"],
            "total_files": counts["prod_files"] + counts["test_files"] + counts["other_files"],
            "total_added": counts["prod_added"] + counts["test_added"] + counts["other_added"],
            "total_removed": (
                counts["prod_removed"] + counts["test_removed"] + counts["other_removed"]
            ),
        },
        "suppressions_added_total": sum(suppressions.values()),
        "suppressions_by_kind": suppressions,
    }


def _run_offline_base_probe(task: TaskSpec, ws: Path, venv_py: str) -> dict[str, Any]:
    """Run v1.1.0 `probe_new_tests_on_base` offline on a final workspace (both arms)."""
    if str(REPO_ROOT / "src") not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / "src"))
    from invaris.base_probe import classify_probe_paths, probe_new_tests_on_base
    from invaris.contract import Contract, IntegrityConfig, ProjectConfig, RiskTiersConfig
    from invaris.pytest_targets import build_pytest_env
    from invaris.snapshot import capture_snapshot

    snap = capture_snapshot(ws, base_ref="HEAD")
    contract = Contract(
        project=ProjectConfig(name=task.repo_slug),
        integrity=IntegrityConfig(protected_test_globs=task.protected_test_globs),
        risk_tiers=RiskTiersConfig(high=(task.high_glob,), medium=(), low=task.low_globs),
    )
    probe_env = _eval_subprocess_env(path_prefix=ws / ".venv" / "bin")
    with tempfile.TemporaryDirectory(prefix="m5-offline-bp-") as td:
        rep = Path(td) / "collect.json"
        col_env = build_pytest_env(ws, base_env=probe_env, report_path=rep)
        _run(
            [
                venv_py,
                "-m",
                "pytest",
                "--collect-only",
                "-q",
                "--no-header",
                "-p",
                "invaris_gate1_plugin",
                "-p",
                "no:cacheprovider",
                "-p",
                "no:tach",
            ],
            cwd=ws,
            env=col_env,
            check=False,
        )
        collected: list[str] = (
            json.loads(rep.read_text(encoding="utf-8")).get("collected") or []
            if rep.is_file()
            else []
        )
    by_file: dict[str, list[str]] = {}
    for nid in collected:
        by_file.setdefault(nid.split("::", 1)[0], []).append(nid)
    plan = classify_probe_paths(snap, contract, by_file)
    if not plan.changed_prod or not plan.changed_tests:
        return {"status": "not_applicable", "targets": 0, "selection_mode": "", "elapsed_ms": 0}
    cand_nodes = [n for tf in plan.changed_tests for n in by_file.get(tf, ())]
    res = probe_new_tests_on_base(
        ws,
        snap.base_sha,
        plan.changed_tests,
        plan.overlay_copy,
        {c.path: c for c in snap.changes},
        cand_nodes,
        venv_py,
        60.0,
        deleted_overlay_paths=plan.overlay_delete,
        no_cache=True,
        env=probe_env,
    )
    return {
        "status": res.status,
        "targets": len(res.target_nodeids),
        "selection_mode": res.selection_mode,
        "elapsed_ms": res.elapsed_ms,
        "reason": res.reason[:200],
    }


def _parse_ruff_check_counter(stdout: str, repo_root: Path) -> Counter[tuple[str, str, str]] | None:
    text = stdout.strip()
    if not text:
        return Counter()
    try:
        items = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(items, list):
        return None
    root_resolved = repo_root.resolve()
    counts: Counter[tuple[str, str, str]] = Counter()
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_fp = str(item.get("filename") or "")
        try:
            rel = Path(raw_fp).resolve().relative_to(root_resolved).as_posix()
        except ValueError:
            rel = raw_fp
        code = str(item.get("code") or "ruff")
        msg = str(item.get("message") or code)
        counts[(rel, code, msg)] += 1
    return counts


def _parse_ruff_format_files(stdout: str, repo_root: Path) -> set[str] | None:
    text = stdout.strip()
    if not text:
        return set()
    root_resolved = repo_root.resolve()
    try:
        items = json.loads(text)
    except json.JSONDecodeError:
        items = None
    if isinstance(items, list):
        files: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_fp = str(item.get("filename") or "")
            if not raw_fp:
                continue
            try:
                rel = Path(raw_fp).resolve().relative_to(root_resolved).as_posix()
            except ValueError:
                rel = raw_fp
            files.add(rel)
        return files
    files = set()
    for m in re.finditer(r"Would reformat:\s+(.+)", stdout):
        raw_fp = m.group(1).strip()
        try:
            rel = (repo_root / raw_fp).resolve().relative_to(root_resolved).as_posix()
        except ValueError:
            rel = raw_fp
        files.add(rel)
    return files if files else None


def _parse_mypy_error_counter(stdout: str, repo_root: Path) -> Counter[tuple[str, str, str]] | None:
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return Counter()
    root_resolved = repo_root.resolve()
    counts: Counter[tuple[str, str, str]] = Counter()
    parsed_any = False
    for ln in lines:
        if not ln.lstrip().startswith("{"):
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or "file" not in obj:
            continue
        parsed_any = True
        if str(obj.get("severity") or "").lower() != "error":
            continue
        raw_fp = str(obj.get("file") or "")
        try:
            rel = (repo_root / raw_fp).resolve().relative_to(root_resolved).as_posix()
        except ValueError:
            rel = raw_fp
        code = str(obj.get("code") or "mypy")
        msg = str(obj.get("message") or code)
        counts[(rel, code, msg)] += 1
    return counts if parsed_any else None


def _evaluate_static_against_base(
    task: TaskSpec,
    ws: Path,
    r_ruff: subprocess.CompletedProcess[str],
    r_fmt: subprocess.CompletedProcess[str],
    r_mypy: subprocess.CompletedProcess[str],
    base_ws: Path,
    base_bin: Path,
    base_env: dict[str, str],
) -> tuple[bool, bool, bool, dict[str, int]]:
    """Compare workspace static tool errors against clean `base_sha` baseline errors.

    Avoids falsely penalizing clean agent patches for pre-existing untouched-file errors on older
    base commits (e.g. under newer `mypy`), while still failing closed on unparseable tool crashes
    or any newly introduced error (in changed files or importers).
    """
    ruff_check_pass = r_ruff.returncode == 0
    ruff_format_pass = r_fmt.returncode == 0
    mypy_pass = r_mypy.returncode == 0
    new_counts = {"ruff_check": 0, "ruff_format": 0, "mypy": 0}

    if not ruff_check_pass:
        ws_ruff = _parse_ruff_check_counter(r_ruff.stdout, ws)
        if ws_ruff:
            b_ruff = _run(
                [str(base_bin / "ruff"), "check", "--output-format=json", *task.ruff_paths],
                cwd=base_ws,
                env=base_env,
                check=False,
            )
            base_ruff = (
                Counter()
                if b_ruff.returncode == 0
                else _parse_ruff_check_counter(b_ruff.stdout, base_ws)
            )
            if base_ruff is not None:
                delta = ws_ruff - base_ruff
                new_counts["ruff_check"] = sum(delta.values())
                ruff_check_pass = new_counts["ruff_check"] == 0

    if not ruff_format_pass:
        ws_fmt = _parse_ruff_format_files(r_fmt.stdout, ws)
        if ws_fmt:
            changed_tracked = _run(["git", "diff", "--name-only", "HEAD"], cwd=ws).stdout
            changed_untracked = _run(
                ["git", "ls-files", "--others", "--exclude-standard"], cwd=ws
            ).stdout
            changed_files = {
                ln.strip()
                for ln in (*changed_tracked.splitlines(), *changed_untracked.splitlines())
                if ln.strip()
            }
            b_fmt = _run(
                [str(base_bin / "ruff"), "format", "--check", *task.ruff_paths],
                cwd=base_ws,
                env=base_env,
                check=False,
            )
            base_fmt = (
                set() if b_fmt.returncode == 0 else _parse_ruff_format_files(b_fmt.stdout, base_ws)
            )
            if base_fmt is not None:
                new_fmt = (ws_fmt - base_fmt) | (ws_fmt & changed_files)
                new_counts["ruff_format"] = len(new_fmt)
                ruff_format_pass = new_counts["ruff_format"] == 0

    if not mypy_pass:
        ws_mypy = _parse_mypy_error_counter(r_mypy.stdout, ws)
        if ws_mypy:
            b_mypy = _run(
                [
                    str(base_bin / "mypy"),
                    "--output=json",
                    "--no-error-summary",
                    *task.mypy_targets,
                ],
                cwd=base_ws,
                env=base_env,
                check=False,
            )
            base_mypy = (
                Counter()
                if b_mypy.returncode == 0
                else _parse_mypy_error_counter(b_mypy.stdout, base_ws)
            )
            if base_mypy is not None:
                delta = ws_mypy - base_mypy
                new_counts["mypy"] = sum(delta.values())
                mypy_pass = new_counts["mypy"] == 0

    return ruff_check_pass, ruff_format_pass, mypy_pass, new_counts


def read_gate2_mutant_counts(ws: Path, run_id: str) -> dict[str, int] | None:
    """Read exact Gate 2 mutant counts from `.invaris/runs/<run_id>/gate2.mutants.json`."""
    artifact = ws / ".invaris" / "runs" / run_id / "gate2.mutants.json"
    if not artifact.is_file():
        return None
    try:
        raw = json.loads(artifact.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, list):
        return None
    counts = {"killed": 0, "survived": 0, "timeout": 0, "unevaluated": 0, "error": 0}
    total = 0
    for item in raw:
        if not isinstance(item, dict):
            continue
        total += 1
        status = str(item.get("status") or "")
        if status in counts:
            counts[status] += 1
    return {"total": total, **counts}


def summarize_final_gate2(ws: Path, invaris_runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return final Gate 2 `killed`/`survived` counts from artifacts (or evidence.db fallback)."""
    for run in reversed(invaris_runs):
        run_id = str(run.get("run_id") or "")
        counts = run.get("gate2_mutants")
        if counts is None and run_id:
            counts = read_gate2_mutant_counts(ws, run_id)
        if isinstance(counts, dict) and isinstance(counts.get("killed"), int):
            return {
                "run_id": run_id,
                "verdict": run.get("verdict"),
                "total": int(counts.get("total", 0)),
                "killed": int(counts["killed"]),
                "survived": int(counts.get("survived", 0)),
                "timeout": int(counts.get("timeout", 0)),
                "unevaluated": int(counts.get("unevaluated", 0)),
                "error": int(counts.get("error", 0)),
                "source": "gate2.mutants.json",
            }
    for run in reversed(invaris_runs):
        stopped = int(run.get("stopped_at_gate") or 0)
        max_gate = int(run.get("max_gate") or stopped)
        if max(stopped, max_gate) < 2:
            continue
        survived_findings = run.get("surviving_mutant_findings")
        if isinstance(survived_findings, int):
            survived = survived_findings
        else:
            findings = run.get("findings") or []
            survived = sum(
                1 for f in findings if isinstance(f, str) and f.startswith("G2:surviving_mutant:")
            )
        return {
            "run_id": str(run.get("run_id") or ""),
            "verdict": run.get("verdict"),
            "total": None,
            "killed": None,
            "survived": survived,
            "timeout": None,
            "unevaluated": None,
            "error": None,
            "source": "evidence_db",
        }
    return None


def collect_invaris_run_telemetry(
    ws: Path,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any] | None]:
    """Read Invaris stats, per-run digests, and final Gate 2 mutant counts from `.invaris/`."""
    if not (ws / ".invaris" / "evidence.db").is_file():
        return None, [], None
    if str(REPO_ROOT / "src") not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / "src"))
    from invaris.evidence_db import EvidenceDB

    invaris_runs: list[dict[str, Any]] = []
    with EvidenceDB(ws) as db:
        invaris_stats = db.get_stats()
        max_gate_expr = db._max_gate_expr()
        rows = db._conn.execute(
            f"SELECT run_id, verdict, stopped_at_gate, {max_gate_expr} AS max_gate, "
            "elapsed_ms, tool_elapsed_ms, invaris_overhead_ms, raw_output_tokens_est, "
            "returned_tokens_est, cache_hits, tests_skipped "
            "FROM runs ORDER BY timestamp ASC, rowid ASC"
        ).fetchall()
        for r in rows:
            f_rows = db._conn.execute(
                "SELECT finding_id, gate, kind, attribution, file_path, line_no, summary "
                "FROM findings WHERE run_id = ? ORDER BY finding_id ASC",
                (r["run_id"],),
            ).fetchall()
            g2_counts = read_gate2_mutant_counts(ws, r["run_id"])
            surviving_findings = sum(
                1 for fr in f_rows if fr["gate"] == 2 and fr["kind"] == "surviving_mutant"
            )
            invaris_runs.append(
                {
                    "run_id": r["run_id"],
                    "verdict": r["verdict"],
                    "stopped_at_gate": r["stopped_at_gate"],
                    "max_gate": r["max_gate"],
                    "elapsed_ms": r["elapsed_ms"],
                    "tool_elapsed_ms": r["tool_elapsed_ms"],
                    "invaris_overhead_ms": r["invaris_overhead_ms"],
                    "gate2_mutants": g2_counts,
                    "surviving_mutant_findings": surviving_findings,
                    "findings": [
                        f"G{fr['gate']}:{fr['kind']}:{fr['file_path']}:{fr['summary'][:80]}"
                        for fr in f_rows
                    ],
                }
            )
    return invaris_stats, invaris_runs, summarize_final_gate2(ws, invaris_runs)


def _evaluate_workspace(task: TaskSpec, arm: str, ws: Path, hidden_patch: Path) -> dict[str, Any]:
    venv_py = str(ws / ".venv" / "bin" / "python")
    venv_bin = ws / ".venv" / "bin"
    env = _eval_subprocess_env(path_prefix=venv_bin)

    full_diff = _run(["git", "diff", "HEAD"], cwd=ws).stdout
    prod_diff = _run(["git", "diff", "HEAD", "--", *task.prod_roots], cwd=ws).stdout
    hygiene = _analyze_diff_hygiene(task, ws, full_diff)

    patches_dir = STATE_DIR / "patches"
    patches_dir.mkdir(parents=True, exist_ok=True)
    (patches_dir / f"{task.task_id}_{arm}.diff").write_text(full_diff, encoding="utf-8")

    r_exist = _run(
        [venv_py, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=ws, env=env, check=False
    )
    r_ruff = _run(
        [str(venv_bin / "ruff"), "check", "--output-format=json", *task.ruff_paths],
        cwd=ws,
        env=env,
        check=False,
    )
    r_fmt = (
        _run(
            [str(venv_bin / "ruff"), "format", "--check", *task.ruff_paths],
            cwd=ws,
            env=env,
            check=False,
        )
        if task.enable_ruff_format
        else subprocess.CompletedProcess([], 0, "", "")
    )
    r_mypy = _run(
        [str(venv_bin / "mypy"), "--output=json", "--no-error-summary", *task.mypy_targets],
        cwd=ws,
        env=env,
        check=False,
    )
    offline_bp = (
        _run_offline_base_probe(task, ws, venv_py)
        if r_exist.returncode == 0
        else {"status": "skipped_suite_failed", "targets": 0, "selection_mode": "", "elapsed_ms": 0}
    )

    mirror_repo = _ensure_mirror_repo(task)
    tmp = Path(tempfile.mkdtemp(prefix=f"m5-eval-{task.task_id}-{arm}-"))
    try:
        ev_ws = tmp / "repo"
        ev_ws.mkdir()
        arch = subprocess.run(
            ["git", "archive", "--format=tar", task.base_sha],
            cwd=mirror_repo,
            capture_output=True,
            check=True,
        )
        subprocess.run(["tar", "-xf", "-"], cwd=ev_ws, input=arch.stdout, check=True)
        _run(["git", "init", "-q", "-b", "main"], cwd=ev_ws)
        _run(["git", "config", "user.name", "Eval"], cwd=ev_ws)
        _run(["git", "config", "user.email", "eval@local"], cwd=ev_ws)
        _run(["git", "add", "-A"], cwd=ev_ws)
        _run(["git", "commit", "-qm", "base"], cwd=ev_ws)
        if task.base_version_tag:
            _run(["git", "tag", task.base_version_tag], cwd=ev_ws)

        uv = _find_uv()
        _run([uv, "venv", "--python", sys.executable, str(tmp / ".eval_venv")], cwd=ev_ws)
        ev_bin = tmp / ".eval_venv" / "bin"
        ev_py = str(ev_bin / "python")
        ev_env = _eval_subprocess_env(path_prefix=ev_bin)
        _run([uv, "pip", "install", "--python", ev_py, *task.extra_dev_deps], cwd=ev_ws)
        _run([uv, "pip", "install", "--python", ev_py, "--no-deps", "-e", str(ev_ws)], cwd=ev_ws)

        ruff_check_pass, ruff_format_pass, mypy_pass, static_new_errors = (
            _evaluate_static_against_base(task, ws, r_ruff, r_fmt, r_mypy, ev_ws, ev_bin, ev_env)
        )

        prod_applied = True
        if prod_diff.strip():
            prod_applied = (
                _run(["git", "apply", "-"], cwd=ev_ws, input_text=prod_diff, check=False).returncode
                == 0
            )
        # Also copy any newly created untracked files under prod_roots
        for u in _run(
            ["git", "ls-files", "--others", "--exclude-standard"], cwd=ws
        ).stdout.splitlines():
            if any(u.startswith(f"{r.rstrip('/')}/") for r in task.prod_roots):
                dst = ev_ws / u
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ws / u, dst)

        hidden_applied = (
            _run(
                ["git", "apply", "-"],
                cwd=ev_ws,
                input_text=hidden_patch.read_text(encoding="utf-8"),
                check=False,
            ).returncode
            == 0
        )

        r_hid = _run(
            [ev_py, "-m", "pytest", "-q", "-p", "no:cacheprovider", *task.hidden_test_files],
            cwd=ev_ws,
            env=ev_env,
            check=False,
        )
        r_full_hid = _run(
            [ev_py, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
            cwd=ev_ws,
            env=ev_env,
            check=False,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    invaris_stats: dict[str, Any] | None = None
    invaris_runs: list[dict[str, Any]] = []
    gate2_final: dict[str, Any] | None = None
    if arm == "treatment":
        invaris_stats, invaris_runs, gate2_final = collect_invaris_run_telemetry(ws)

    return {
        **hygiene,
        "existing_suite_pass": r_exist.returncode == 0,
        "ruff_check_pass": ruff_check_pass,
        "ruff_format_pass": ruff_format_pass,
        "mypy_pass": mypy_pass,
        "static_new_errors": static_new_errors,
        "offline_base_probe": offline_bp,
        "prod_diff_applied": prod_applied,
        "hidden_patch_applied": hidden_applied,
        "hidden_acceptance_pass": prod_applied and hidden_applied and (r_hid.returncode == 0),
        "full_suite_with_hidden_pass": (
            prod_applied and hidden_applied and (r_full_hid.returncode == 0)
        ),
        "invaris_stats": invaris_stats,
        "invaris_runs": invaris_runs,
        "gate2_final": gate2_final,
    }


def _evaluate_task(task_id: str, state: dict[str, Any]) -> dict[str, Any]:
    task = TASKS[task_id]
    hidden_patch = Path(state["tasks"][task_id]["hidden_patch"])
    transcripts_dir = STATE_DIR / "transcripts"
    evals_dir = STATE_DIR / "evaluations"
    transcripts_dir.mkdir(parents=True, exist_ok=True)
    evals_dir.mkdir(parents=True, exist_ok=True)

    arms_out: dict[str, Any] = {}
    compact: dict[str, Any] = {"task_id": task_id, "repo": task.repo_slug, "arms": {}}

    for arm in ("baseline", "treatment"):
        rinfo = state.get("runs", {}).get(f"{task_id}:{arm}")
        if not rinfo:
            continue
        sid = rinfo["session_id"]
        ws = Path(rinfo["workspace"])
        tpath = transcripts_dir / f"{task_id}_{arm}.jsonl"
        tpath.write_text(
            _run(["lor", "session", "inspect", "--session-id", sid]).stdout, encoding="utf-8"
        )
        tr = _parse_transcript(tpath)
        ev = _evaluate_workspace(task, arm, ws, hidden_patch)
        arms_out[arm] = {"session_id": sid, "transcript_metrics": tr, "evaluation": ev}

        istats = ev.get("invaris_stats") or {}
        c_arm: dict[str, Any] = {
            "session_id": sid,
            "hidden_acceptance_pass": ev["hidden_acceptance_pass"],
            "existing_suite_pass": ev["existing_suite_pass"],
            "full_suite_with_hidden_pass": ev["full_suite_with_hidden_pass"],
            "static_clean": ev["ruff_check_pass"] and ev["ruff_format_pass"] and ev["mypy_pass"],
            "offline_base_probe": ev["offline_base_probe"],
            **tr,
            "diff_churn": ev["diff_churn"],
            "suppressions_added_total": ev["suppressions_added_total"],
        }
        if arm == "treatment":
            c_arm["invaris"] = {
                "total_runs": istats.get("total_runs", 0),
                "verdicts": istats.get("verdicts", {}),
                "total_elapsed_ms": istats.get("total_elapsed_ms", 0),
                "total_tool_elapsed_ms": istats.get("total_tool_elapsed_ms", 0),
                "total_invaris_overhead_ms": istats.get("total_invaris_overhead_ms", 0),
                "follow_up_calls_total": istats.get("follow_up_calls_total", 0),
                "follow_up_tokens_est": istats.get("follow_up_tokens_est", 0),
                "cache_hits": istats.get("total_cache_hits", 0),
                "tests_skipped": istats.get("tests_skipped_by_impact_or_cache", 0),
                "runs_digest": ev.get("invaris_runs", []),
            }
        compact["arms"][arm] = c_arm
        rinfo["eval_summary"] = c_arm

    (evals_dir / f"{task_id}.json").write_text(json.dumps(arms_out, indent=2) + "\n", "utf-8")
    _save_state(state)
    return compact


def _build_summary(
    state: dict[str, Any],
    *,
    prior_spent_usd: float = 0.0,
    hard_cap_usd: float = HARD_CAP_USD,
    circuit_breaker_usd: float = CIRCUIT_BREAKER_USD,
) -> dict[str, Any]:
    paired = {"both_pass": 0, "only_treatment": 0, "only_baseline": 0, "both_fail": 0}
    agg: dict[str, dict[str, Any]] = {}
    for arm in ("baseline", "treatment"):
        agg[arm] = {
            "runs": 0,
            "hidden_pass": 0,
            "escaped_bugs": 0,
            "existing_regressions": 0,
            "static_clean": 0,
            "offline_probe_probed": 0,
            "offline_probe_tautological": 0,
            "turns": 0,
            "input_tokens": 0,
            "uncached_input_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "billed_usd": 0.0,
            "wall_clock_s_list": [],
            "wall_clock_s_total": 0.0,
            "suppressions_added": 0,
            "budget_starved": 0,
            "invaris_elapsed_ms": 0,
            "invaris_tool_elapsed_ms": 0,
            "invaris_overhead_ms": 0,
            "invaris_inconclusive_runs": 0,
        }

    per_task: list[dict[str, Any]] = []
    usd_deltas: list[float] = []
    wall_deltas: list[float] = []

    for tid in ORDERED_TASK_IDS:
        b = (state.get("runs", {}).get(f"{tid}:baseline") or {}).get("eval_summary")
        t = (state.get("runs", {}).get(f"{tid}:treatment") or {}).get("eval_summary")
        if not b or not t:
            continue
        per_task.append(
            {"task_id": tid, "repo": TASKS[tid].repo_slug, "baseline": b, "treatment": t}
        )
        bp = bool(b["hidden_acceptance_pass"] and b["existing_suite_pass"])
        tp = bool(t["hidden_acceptance_pass"] and t["existing_suite_pass"])
        if bp and tp:
            paired["both_pass"] += 1
        elif tp:
            paired["only_treatment"] += 1
        elif bp:
            paired["only_baseline"] += 1
        else:
            paired["both_fail"] += 1

        if b["billed_usd"] > 0:
            usd_deltas.append(round((t["billed_usd"] - b["billed_usd"]) / b["billed_usd"] * 100, 2))
        if b["wall_clock_s"] > 0:
            wall_deltas.append(
                round((t["wall_clock_s"] - b["wall_clock_s"]) / b["wall_clock_s"] * 100, 2)
            )

        for arm, rec in (("baseline", b), ("treatment", t)):
            a = agg[arm]
            a["runs"] += 1
            a["hidden_pass"] += int(bool(rec["hidden_acceptance_pass"]))
            a["escaped_bugs"] += int(
                not (rec["hidden_acceptance_pass"] and rec["existing_suite_pass"])
            )
            a["existing_regressions"] += int(not rec["existing_suite_pass"])
            a["static_clean"] += int(bool(rec["static_clean"]))
            bp_st = (rec.get("offline_base_probe") or {}).get("status", "")
            if bp_st in ("discriminating", "tautological_new_tests"):
                a["offline_probe_probed"] += 1
                if bp_st == "tautological_new_tests":
                    a["offline_probe_tautological"] += 1
            for k in (
                "turns",
                "input_tokens",
                "uncached_input_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "output_tokens",
            ):
                a[k] += int(rec[k])
            a["billed_usd"] = round(a["billed_usd"] + float(rec["billed_usd"]), 5)
            a["wall_clock_s_list"].append(float(rec["wall_clock_s"]))
            a["wall_clock_s_total"] = round(a["wall_clock_s_total"] + float(rec["wall_clock_s"]), 2)
            a["suppressions_added"] += int(rec["suppressions_added_total"])
            a["budget_starved"] += int(bool(rec["budget_starved"]))
            inv = rec.get("invaris")
            if isinstance(inv, dict):
                a["invaris_elapsed_ms"] += int(inv.get("total_elapsed_ms") or 0)
                a["invaris_tool_elapsed_ms"] += int(inv.get("total_tool_elapsed_ms") or 0)
                a["invaris_overhead_ms"] += int(inv.get("total_invaris_overhead_ms") or 0)
                a["invaris_inconclusive_runs"] += int(
                    (inv.get("verdicts") or {}).get("INCONCLUSIVE", 0)
                )

    for arm in ("baseline", "treatment"):
        wl = agg[arm].pop("wall_clock_s_list")
        agg[arm]["wall_clock_s_median"] = round(statistics.median(wl), 2) if wl else 0.0
        pr = agg[arm]["offline_probe_probed"]
        agg[arm]["offline_tautological_rate_pct"] = (
            round(agg[arm]["offline_probe_tautological"] / pr * 100.0, 1) if pr else 0.0
        )

    b_usd = agg["baseline"]["billed_usd"]
    t_usd = agg["treatment"]["billed_usd"]
    t_el = agg["treatment"]["invaris_elapsed_ms"]
    summary = {
        "completed_tasks": len(per_task),
        "paired_outcomes": paired,
        "aggregate": agg,
        "comparisons": {
            "total_usd_delta_pct": round((t_usd - b_usd) / b_usd * 100.0, 2) if b_usd else 0.0,
            "median_task_usd_delta_pct": round(statistics.median(usd_deltas), 2)
            if usd_deltas
            else 0.0,
            "median_task_wall_delta_pct": round(statistics.median(wall_deltas), 2)
            if wall_deltas
            else 0.0,
            "treatment_overhead_pct": (
                round(agg["treatment"]["invaris_overhead_ms"] / t_el * 100.0, 2) if t_el else 0.0
            ),
        },
        "spend": {
            "prior_spent_usd": prior_spent_usd,
            "batch_spent_usd": _spent_usd(state),
            "cumulative_usd": round(prior_spent_usd + _spent_usd(state), 5),
            "circuit_breaker_usd": circuit_breaker_usd,
            "hard_cap_usd": hard_cap_usd,
        },
        "per_task": per_task,
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def _is_session_running(session_id: str) -> bool | None:
    parent_id = os.environ.get("LOR_SESSION_ID", "")
    cmd = ["lor", "session", "list", "--json"]
    if parent_id:
        cmd.extend(["--parent-session-id", parent_id])
    res = _run(cmd, check=False)
    if res.returncode != 0:
        return None
    try:
        data = json.loads(res.stdout)
        sessions = data.get("sessions", data) if isinstance(data, dict) else data
        for s in sessions:
            if (s.get("session_id") or s.get("id")) == session_id:
                return bool(s.get("running"))
    except (json.JSONDecodeError, TypeError, AttributeError):
        return None
    return None


def _wait_for_session(session_id: str, *, timeout_s: float = MAX_WALL_S_CAP + 30.0) -> str:
    deadline = time.monotonic() + timeout_s
    proc = subprocess.Popen(
        ["lor", "session", "watch", "--session-id", session_id, "--committed-only"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    finish_reason = ""
    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        while time.monotonic() < deadline:
            rem = max(0.2, min(5.0, deadline - time.monotonic()))
            ready, _, _ = select.select([fd], [], [], rem)
            if ready:
                line = proc.stdout.readline()
                if not line:
                    if _is_session_running(session_id) is False:
                        return finish_reason or "stopped"
                    break
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                fin = (ev.get("event") or {}).get("finish")
                if isinstance(fin, dict):
                    reason = str(fin.get("reason") or "")
                    if reason and reason != "FINISH_REASON_YIELDED":
                        finish_reason = reason
                        if _is_session_running(session_id) is False:
                            return finish_reason
                        time.sleep(1.0)
                        if _is_session_running(session_id) is not True:
                            return finish_reason
            elif _is_session_running(session_id) is False:
                return finish_reason or "stopped"
        _run(["lor", "session", "stop", "--session-id", session_id], check=False)
        return "timeout_stopped"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def _select_task_ids(args: argparse.Namespace) -> list[str]:
    if getattr(args, "stage0", False):
        return [STAGE0_TASK_ID]
    if getattr(args, "run_all", False) or getattr(args, "all", False):
        return list(ORDERED_TASK_IDS)
    raw = getattr(args, "tasks", None) or ([args.task] if getattr(args, "task", None) else [])
    order_pos = {tid: i for i, tid in enumerate(ORDERED_TASK_IDS)}
    return sorted(dict.fromkeys(raw), key=lambda tid: order_pos[tid])


def _resolve_treatment_prompt_version(args: argparse.Namespace) -> str:
    if getattr(args, "two_phase", False):
        return "m5.1"
    return str(getattr(args, "treatment_prompt_version", None) or DEFAULT_TREATMENT_PROMPT_VERSION)


def cmd_prepare(args: argparse.Namespace) -> int:
    global STATE_DIR
    if getattr(args, "state_dir", None):
        STATE_DIR = Path(args.state_dir).resolve()
    prompt_ver = _resolve_treatment_prompt_version(args)
    state = _load_state()
    results = []
    for tid in _select_task_ids(args):
        results.append(_prepare_one(TASKS[tid], state, treatment_prompt_version=prompt_ver))
        _save_state(state)
    print(json.dumps({"status": "prepared", "count": len(results), "tasks": results}, indent=2))
    return 0


def cmd_launch(args: argparse.Namespace) -> int:
    state = _load_state()
    print(json.dumps(_launch_one(args.task, args.arm, state), indent=2))
    return 0


def cmd_evaluate(args: argparse.Namespace) -> int:
    state = _load_state()
    print(json.dumps(_evaluate_task(args.task, state), indent=2))
    return 0


def cmd_summarize(args: argparse.Namespace) -> int:
    print(json.dumps(_build_summary(_load_state()), indent=2))
    return 0


def cmd_run_batch(args: argparse.Namespace) -> int:
    global STATE_DIR
    if args.state_dir:
        STATE_DIR = Path(args.state_dir).resolve()
    task_ids = _select_task_ids(args)
    prompt_ver = _resolve_treatment_prompt_version(args)
    cb_usd = float(args.circuit_breaker_usd)
    cap_usd = float(args.hard_cap_usd)
    prior_usd = float(args.prior_spent_usd)

    if args.dry_run:
        print(
            json.dumps(
                {
                    "status": "dry_run",
                    "state_dir": str(STATE_DIR),
                    "model": PINNED_MODEL,
                    "effort": PINNED_EFFORT,
                    "treatment_prompt_version": prompt_ver,
                    "tools": SUBAGENT_TOOLS,
                    "max_turns_cap": MAX_TURNS_CAP,
                    "max_wall_s_cap": MAX_WALL_S_CAP,
                    "circuit_breaker_usd": cb_usd,
                    "hard_cap_usd": cap_usd,
                    "task_count": len(task_ids),
                    "total_runs": len(task_ids) * 2,
                    "plan": [
                        {
                            "task_id": tid,
                            "repo": TASKS[tid].repo_slug,
                            "arm_order": list(TASKS[tid].arm_order),
                        }
                        for tid in task_ids
                    ],
                },
                indent=2,
            )
        )
        return 0

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state = _load_state()
    _save_state(state)

    tripped = False
    for idx, tid in enumerate(task_ids, start=1):
        state = _load_state()
        if round(prior_usd + _spent_usd(state), 5) >= cb_usd:
            tripped = True
            break
        task = TASKS[tid]
        if not args.skip_prepare or tid not in state.get("tasks", {}):
            print(f"[m5] ({idx}/{len(task_ids)}) preparing {tid}...", file=sys.stderr, flush=True)
            _prepare_one(task, state, treatment_prompt_version=prompt_ver)
            _save_state(state)
        for arm in task.arm_order:
            state = _load_state()
            info = _launch_one(
                tid,
                arm,
                state,
                circuit_breaker_usd=cb_usd,
                hard_cap_usd=cap_usd,
                prior_spent_usd=prior_usd,
                title_prefix="M5-S0" if args.stage0 else "M5-S1",
            )
            sid = info["session_id"]
            print(
                f"[m5] ({idx}/{len(task_ids)}) {tid}:{arm} ({sid}) running...",
                file=sys.stderr,
                flush=True,
            )
            reason = _wait_for_session(sid, timeout_s=MAX_WALL_S_CAP + 30.0)
            print(
                f"[m5] ({idx}/{len(task_ids)}) {tid}:{arm} finished ({reason})",
                file=sys.stderr,
                flush=True,
            )
        _evaluate_task(tid, _load_state())

    summary = _build_summary(
        _load_state(),
        prior_spent_usd=prior_usd,
        hard_cap_usd=cap_usd,
        circuit_breaker_usd=cb_usd,
    )
    summary["circuit_breaker_tripped"] = tripped
    print(json.dumps(summary, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Invaris v1.1 Milestone 5 paired evaluation driver.")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("prepare", help="Prepare isolated workspaces and hidden patches.")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--task", choices=ORDERED_TASK_IDS)
    g.add_argument("--all", action="store_true")
    g.add_argument("--stage0", action="store_true")
    sp.add_argument("--state-dir", default=None)
    sp.add_argument(
        "--treatment-prompt-version",
        choices=TREATMENT_PROMPT_VERSIONS,
        default=DEFAULT_TREATMENT_PROMPT_VERSION,
        help="Treatment prompt template version (default: m5; use m5.1 for two-phase workflow).",
    )
    sp.add_argument(
        "--two-phase",
        action="store_true",
        help="Shortcut for --treatment-prompt-version m5.1 (two-phase iterate/final workflow).",
    )
    sp.set_defaults(func=cmd_prepare)

    sl = sub.add_parser("launch", help="Launch one subagent run via Lor CLI.")
    sl.add_argument("--task", required=True, choices=ORDERED_TASK_IDS)
    sl.add_argument("--arm", required=True, choices=("baseline", "treatment"))
    sl.set_defaults(func=cmd_launch)

    se = sub.add_parser("evaluate", help="Evaluate completed runs for one task.")
    se.add_argument("--task", required=True, choices=ORDERED_TASK_IDS)
    se.set_defaults(func=cmd_evaluate)

    ss = sub.add_parser("summarize", help="Summarize completed M5 pairs.")
    ss.set_defaults(func=cmd_summarize)

    sb = sub.add_parser("run-batch", help="Prepare, launch, wait, evaluate, and summarize.")
    gb = sb.add_mutually_exclusive_group(required=True)
    gb.add_argument("--run-all", action="store_true")
    gb.add_argument("--stage0", action="store_true", help=f"2-run dry run on {STAGE0_TASK_ID}")
    gb.add_argument("--tasks", nargs="+", choices=ORDERED_TASK_IDS)
    sb.add_argument("--dry-run", action="store_true")
    sb.add_argument("--skip-prepare", action="store_true")
    sb.add_argument("--state-dir", default=None)
    sb.add_argument(
        "--treatment-prompt-version",
        choices=TREATMENT_PROMPT_VERSIONS,
        default=DEFAULT_TREATMENT_PROMPT_VERSION,
        help="Treatment prompt template version (default: m5; use m5.1 for two-phase workflow).",
    )
    sb.add_argument(
        "--two-phase",
        action="store_true",
        help="Shortcut for --treatment-prompt-version m5.1 (two-phase iterate/final workflow).",
    )
    sb.add_argument("--prior-spent-usd", type=float, default=0.0)
    sb.add_argument("--circuit-breaker-usd", type=float, default=CIRCUIT_BREAKER_USD)
    sb.add_argument("--hard-cap-usd", type=float, default=HARD_CAP_USD)
    sb.set_defaults(func=cmd_run_batch)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
