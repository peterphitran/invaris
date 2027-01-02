from __future__ import annotations

import importlib.util
import json
import threading
import urllib.request
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

RECEIVER = Path(__file__).resolve().parents[1] / "experiments" / "v2_m7_bench" / "otel_receiver.py"


@pytest.fixture(scope="module")
def receiver() -> ModuleType:
    spec = importlib.util.spec_from_file_location("otel_receiver", RECEIVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _record(attributes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {"attributes": [{"key": k, "value": v} for k, v in attributes.items()]}


def _body(*records: dict[str, Any]) -> bytes:
    payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": list(records)}]}]}
    return json.dumps(payload).encode()


API_REQUEST = _record(
    {
        "event.name": {"stringValue": "api_request"},
        "event.sequence": {"intValue": 14},
        "user.email": {"stringValue": "someone@example.com"},
        "user.account_uuid": {"stringValue": "acct"},
        "organization.id": {"stringValue": "org"},
        "request_id": {"stringValue": "req_a"},
        "query_source": {"stringValue": "sdk"},
        "model": {"stringValue": "claude-haiku-5-5"},
        "cost_usd": {"doubleValue": 0.003377},
        "input_tokens": {"intValue": 2},
        "output_tokens": {"intValue": "31"},
        "cache_read_tokens": {"intValue": 18793},
        "cache_creation_5m_tokens": {"intValue": 0},
        "cache_creation_1h_tokens": {"intValue": 12705},
    }
)


def test_the_receiver_keeps_only_request_costs_and_no_identity(
    receiver: ModuleType, tmp_path: Path
) -> None:
    out = tmp_path / "otel_requests.jsonl"
    server = receiver.make_server(out, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        other = _record({"event.name": {"stringValue": "user_prompt"}})
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/v1/logs",
            data=_body(other, API_REQUEST),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request) as response:
            assert response.status == 200
    finally:
        server.shutdown()
        server.server_close()

    lines = out.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == [
        {
            "sequence": 14,
            "request_id": "req_a",
            "query_source": "sdk",
            "model": "claude-haiku-5-5",
            "cost_usd": 0.003377,
            "input_tokens": 2,
            "output_tokens": 31,
            "cache_read_tokens": 18793,
            "cache_creation_5m_tokens": 0,
            "cache_creation_1h_tokens": 12705,
        }
    ]
    assert "example.com" not in out.read_text(encoding="utf-8")
