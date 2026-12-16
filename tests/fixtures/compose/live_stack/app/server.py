"""Tiny HTTP app for the live `fereld import compose` test. Reports config, never secret values."""
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = int(os.environ.get("PORT", "8080"))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            body = {"ok": True}
        else:
            with open("/data/hits.txt", "a", encoding="utf-8") as fh:
                fh.write("hit\n")
            with open("/data/hits.txt", encoding="utf-8") as fh:
                hits = len(fh.readlines())
            body = {
                "mode": os.environ.get("APP_MODE"),
                "greeting": os.environ.get("GREETING"),
                "has_api_token": bool(os.environ.get("API_TOKEN")),
                "has_database_url": bool(os.environ.get("DATABASE_URL")),
                "hits": hits,
                "cwd": os.getcwd(),
            }
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
