"""Minimal AgentCore Runtime service contract for a RaitBox sandbox runtime.

RaitBox drives Runtime sandboxes entirely through ``InvokeAgentRuntimeCommand``
(shell) and the WebSocket shell, so the container only has to satisfy the
service contract: ``GET /ping`` health and ``POST /invocations``.

Snapshot-safe by construction (platform V2 restores every session from one
snapshot): the server holds no random state, credentials, timestamps or IDs.
Every command runs in a fresh process, so it gets fresh randomness, clocks and
session-scoped credentials.

Stdlib only. Binds ``127.0.0.1`` unless told otherwise; the runtime image
passes ``--host 0.0.0.0`` because AgentCore's own authenticated proxy (SigV4 or
JWT, per the runtime's inbound auth) is the only way in, and the container
publishes no port of its own.
"""

from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_INVOKE_HINT = {
    "message": "RaitBox sandbox runtime: drive it with InvokeAgentRuntimeCommand "
    "(raitbox Sandbox(backend='agentcore-runtime', template=<runtime ARN>)).",
}


class _Handler(BaseHTTPRequestHandler):
    server_version = "raitbox-runtime"

    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path == "/ping":
            self._send(200, {"status": "Healthy"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)  # drain; the payload is not used
        if self.path == "/invocations":
            self._send(200, _INVOKE_HINT)
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, format: str, *args: object) -> None:  # quiet /ping polling
        return


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="RaitBox AgentCore Runtime contract server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    args = p.parse_args(argv)
    ThreadingHTTPServer((args.host, args.port), _Handler).serve_forever()


if __name__ == "__main__":
    main()
