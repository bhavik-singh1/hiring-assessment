#!/usr/bin/env python3
"""Serve the local "talk to Ria" page at http://localhost:8800 (localhost only).

    python tests/talk/serve.py [port]

http://localhost counts as a secure context, so the browser allows the microphone.
It also serves data/lead.json so the page can pre-fill the lead.
"""
import http.server
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LEAD = HERE.parent.parent / "data" / "lead.json"


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            body, kind = (HERE / "index.html").read_bytes(), "text/html; charset=utf-8"
        elif path == "/lead.json":
            body, kind = LEAD.read_bytes(), "application/json"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8800
    print(f"Talk page: http://localhost:{port}", flush=True)
    http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
