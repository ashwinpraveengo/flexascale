"""Small HTTP server for probes and Prometheus metrics. Standard library only (the recovery image has nothing else)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict


def serve(host: str, port: int, *, alive: Callable[[], bool], ready: Callable[[], bool], metrics: Callable[[], str],
          status: Callable[[], Dict[str, Any]]) -> ThreadingHTTPServer:
    def probe(fn: Callable[[], bool]):
        ok = fn()
        return (200 if ok else 503), "text/plain", "ok" if ok else "not ok"

    routes = {"/healthz": lambda: probe(alive), "/readyz": lambda: probe(ready),
              "/metrics": lambda: (200, "text/plain; version=0.0.4", metrics()),
              "/status": lambda: (200, "application/json", json.dumps(status(), default=str))}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            fn = routes.get(self.path)
            try:
                code, ctype, body = fn() if fn else (404, "text/plain", "not found")
            except Exception as exc:
                code, ctype, body = 500, "text/plain", type(exc).__name__
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
