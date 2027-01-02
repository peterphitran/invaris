"""Local OTLP/HTTP JSON log receiver that keeps one line per Claude Code API request.

Runs inside the benchmark container next to `claude -p`. Claude Code's telemetry
also carries the account's email and ids, so only the fields below are written.
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

KEPT_FIELDS = {
    "event.sequence": "sequence",
    "request_id": "request_id",
    "query_source": "query_source",
    "model": "model",
    "cost_usd": "cost_usd",
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_tokens": "cache_read_tokens",
    "cache_creation_5m_tokens": "cache_creation_5m_tokens",
    "cache_creation_1h_tokens": "cache_creation_1h_tokens",
}


def _value(value: dict[str, Any]) -> Any:
    if "intValue" in value:
        return int(value["intValue"])
    if "doubleValue" in value:
        return float(value["doubleValue"])
    return value.get("stringValue")


def api_requests(payload: dict[str, Any]) -> list[dict[str, Any]]:
    requests = []
    for resource in payload.get("resourceLogs") or []:
        for scope in resource.get("scopeLogs") or []:
            for record in scope.get("logRecords") or []:
                attrs = {a["key"]: _value(a["value"]) for a in record.get("attributes") or []}
                if attrs.get("event.name") == "api_request":
                    requests.append({kept: attrs.get(key) for key, kept in KEPT_FIELDS.items()})
    return requests


def make_server(out_path: Path, port: int) -> HTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                requests = api_requests(json.loads(body))
            except (ValueError, KeyError, TypeError, AttributeError):
                requests = []
            with Path(out_path).open("a", encoding="utf-8") as fh:
                fh.writelines(json.dumps(r) + "\n" for r in requests)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args: object) -> None:
            pass

    return HTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    make_server(Path(sys.argv[1]), 4318).serve_forever()
