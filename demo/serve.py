"""Tiny static server + API proxy for the drone-delivery demo.

The browser talks only to this server (same origin), which:

* serves the static UI from ``demo/`` (``index.html`` etc.), and
* proxies anything under ``/api/`` to the real FastAPI service, stamping a fixed
  ``X-Forwarded-For`` header on the way.

Routing every call through one origin means no CORS to configure, and the
stamped header makes the login IP-check deterministic regardless of the
browser's real address (it matches the IP the seed gave every user).

    poetry run python -m demo.serve            # http://127.0.0.1:8080
    PORT=9000 API_TARGET=http://127.0.0.1:8000 poetry run python -m demo.serve

Only plain request/response forwarding is implemented (no SSE) — the demo drives
live movement itself, so it polls rather than streaming.
"""

import os
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from demo.config import API_TARGET, DEMO_IP

DEMO_DIR = Path(__file__).parent
TARGET = os.environ.get("API_TARGET", API_TARGET).rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))

# Hop-by-hop headers must not be forwarded verbatim across the proxy.
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "host",
}


class Handler(SimpleHTTPRequestHandler):
    """Serve the demo's static files, proxying ``/api/*`` to the backend."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(DEMO_DIR), **kwargs)

    # --- static -----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
        if self.path.startswith("/api/"):
            self._proxy("GET")
        else:
            super().do_GET()

    # --- proxied verbs ----------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        self._proxy("POST")

    def do_PATCH(self) -> None:  # noqa: N802
        self._proxy("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._proxy("DELETE")

    def do_PUT(self) -> None:  # noqa: N802
        self._proxy("PUT")

    def _proxy(self, method: str) -> None:
        if not self.path.startswith("/api/"):
            self.send_error(404)
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length else None

        headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in _HOP_BY_HOP and key.lower() != "x-forwarded-for"
        }
        # The one header the whole demo hinges on: make the backend see every
        # caller as the IP the seed provisioned, so the login IP-check passes.
        headers["X-Forwarded-For"] = DEMO_IP

        request = urllib.request.Request(TARGET + self.path, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                self._relay(response.status, response.headers, response.read())
        except urllib.error.HTTPError as exc:
            # Forward the backend's own error response (status + JSON body) verbatim.
            self._relay(exc.code, exc.headers, exc.read())
        except urllib.error.URLError as exc:
            self._relay(
                502,
                {"Content-Type": "application/json"},
                f'{{"detail":"proxy could not reach {TARGET}: {exc.reason}"}}'.encode(),
            )

    def _relay(self, status: int, headers, body: bytes) -> None:
        self.send_response(status)
        content_type = headers.get("Content-Type", "application/json") if headers else "application/json"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:  # quieter logs
        return


def main() -> None:
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"Demo UI:   http://127.0.0.1:{PORT}")
    print(f"Proxying /api -> {TARGET}  (X-Forwarded-For: {DEMO_IP})")
    ThreadingHTTPServer((host, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
