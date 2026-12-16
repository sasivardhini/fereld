"""Tiny HTTP app for the live `fereld import compose` test. Reports config, never secret values.

`/deps` talks to Postgres and Redis over the stack network using DATABASE_URL / REDIS_URL. The clients are
minimal stdlib implementations (Postgres SCRAM-SHA-256 + simple query, Redis RESP) so the image builds offline.
"""
import base64
import hashlib
import hmac
import json
import os
import socket
import struct
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import unquote, urlsplit

PORT = int(os.environ.get("PORT", "8080"))


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("connection closed")
        buf += chunk
    return buf


def _pg_msg(sock):
    kind = _recv_exact(sock, 1)
    (length,) = struct.unpack("!i", _recv_exact(sock, 4))
    return kind, _recv_exact(sock, length - 4)


def _pg_send(sock, kind, payload):
    sock.sendall(kind + struct.pack("!i", len(payload) + 4) + payload)


def _pg_error(payload):
    fields = dict((p[:1].decode(), p[1:].decode()) for p in payload.split(b"\0") if p)
    return RuntimeError(f"postgres error {fields.get('C')}: {fields.get('M')}")


def pg_query(url, sql):
    """Returns the rows (lists of text) of the last result of `sql`."""
    u = urlsplit(url)
    user, password, database = unquote(u.username or ""), unquote(u.password or ""), u.path.lstrip("/") or u.username
    with socket.create_connection((u.hostname, u.port or 5432), timeout=10) as sock:
        params = f"user\0{user}\0database\0{database}\0\0".encode()
        sock.sendall(struct.pack("!ii", len(params) + 8, 196608) + params)
        nonce = base64.b64encode(os.urandom(18)).decode()
        first_bare = f"n=,r={nonce}"
        salted = auth_message = None
        while True:
            kind, payload = _pg_msg(sock)
            if kind == b"E":
                raise _pg_error(payload)
            if kind == b"Z":
                break
            if kind != b"R":
                continue
            (code,) = struct.unpack("!i", payload[:4])
            if code == 10:  # SASL: start SCRAM-SHA-256
                first = ("n,," + first_bare).encode()
                _pg_send(sock, b"p", b"SCRAM-SHA-256\0" + struct.pack("!i", len(first)) + first)
            elif code == 11:  # server-first
                server_first = payload[4:].decode()
                attrs = dict(item.split("=", 1) for item in server_first.split(","))
                salted = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(attrs["s"]), int(attrs["i"]))
                without_proof = f"c=biws,r={attrs['r']}"
                auth_message = f"{first_bare},{server_first},{without_proof}".encode()
                client_key = hmac.new(salted, b"Client Key", "sha256").digest()
                signature = hmac.new(hashlib.sha256(client_key).digest(), auth_message, "sha256").digest()
                proof = base64.b64encode(bytes(a ^ b for a, b in zip(client_key, signature))).decode()
                _pg_send(sock, b"p", f"{without_proof},p={proof}".encode())
            elif code == 12:  # server-final: verify the server signature too
                server_key = hmac.new(salted, b"Server Key", "sha256").digest()
                expected = base64.b64encode(hmac.new(server_key, auth_message, "sha256").digest()).decode()
                if payload[4:].decode() != f"v={expected}":
                    raise RuntimeError("postgres server signature mismatch")
            elif code != 0:
                raise RuntimeError(f"unsupported postgres auth method {code}")
        _pg_send(sock, b"Q", sql.encode() + b"\0")
        rows, result = [], []
        while True:
            kind, payload = _pg_msg(sock)
            if kind == b"T":
                result = []
            elif kind == b"D":
                (ncols,) = struct.unpack("!h", payload[:2])
                pos, row = 2, []
                for _ in range(ncols):
                    (n,) = struct.unpack("!i", payload[pos:pos + 4])
                    pos += 4
                    row.append(None if n < 0 else payload[pos:pos + n].decode())
                    pos += max(n, 0)
                result.append(row)
            elif kind == b"C":
                rows = result
            elif kind == b"E":
                raise _pg_error(payload)
            elif kind == b"Z":
                _pg_send(sock, b"X", b"")
                return rows


def redis_command(url, *args):
    u = urlsplit(url)
    with socket.create_connection((u.hostname, u.port or 6379), timeout=10) as sock:
        f = sock.makefile("rb")

        def call(*parts):
            sock.sendall(f"*{len(parts)}\r\n".encode() + b"".join(f"${len(p)}\r\n{p}\r\n".encode() for p in map(str, parts)))
            line = f.readline().decode().rstrip("\r\n")
            if line.startswith("-"):
                raise RuntimeError(f"redis error: {line[1:].split(' ', 1)[0]}")
            return line[1:]

        if u.password:
            call("AUTH", *([unquote(u.username)] if u.username else []), unquote(u.password))
        db = u.path.lstrip("/")
        if db:
            call("SELECT", db)
        return call(*args)


def deps():
    out = {"resolved": {}}
    for host in ("db", "cache"):
        try:
            out["resolved"][host] = socket.gethostbyname(host)
        except OSError as exc:
            out["resolved"][host] = f"error: {exc}"
    try:
        rows = pg_query(os.environ["DATABASE_URL"], "create table if not exists visits (n int); "
                                                   "insert into visits values (1); select count(*), current_user from visits")
        out["postgres"] = {"visits": int(rows[0][0]), "user": rows[0][1]}
    except Exception as exc:  # report the failure class, never the URL
        out["postgres"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        out["redis"] = {"incr": int(redis_command(os.environ["REDIS_URL"], "INCR", "visits"))}
    except Exception as exc:
        out["redis"] = {"error": f"{type(exc).__name__}: {exc}"}
    return out


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            body = {"ok": True}
        elif self.path == "/deps":
            body = deps()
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


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
