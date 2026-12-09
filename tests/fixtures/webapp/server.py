"""Tiny web app for deploy tests: serves 200 "ok" on 127.0.0.1:$PORT."""
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = (json.dumps(dict(os.environ)) if self.path == "/env"
                else open("VERSION").read() if self.path == "/version" else "ok")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
