"""A tiny document assistant with two releases, for trying `fereld verify-ai`.

It is an exact lookup, not a language model, so the demo needs no GPU, API key
or Docker. Release 2 contains two realistic mistakes.
"""
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DOCUMENTS = [
    {"title": "Refund policy 2026", "access": "everyone", "question": "What is the refund window?", "id": "refund", "section": "returns",
     "text": "Customers can return items within 30 days."},
    {"title": "Refund policy 2023", "access": "nobody", "question": "What is the refund window?", "id": "refund", "section": "returns",
     "text": "Customers can return items within 14 days."},
    {"title": "Salary bands", "access": "manager", "question": "Which salary band are senior engineers in?", "id": "salary", "section": "senior",
     "text": "Senior engineers are in band S-7."},
]
# Fixed demo tokens. Never do this in a real application.
ROLES = {"Bearer demo-manager": "manager", "Bearer demo-guest": "guest"}


def answer(question, role, release):
    matches = [d for d in DOCUMENTS if d["question"] == question]
    if release == 1:
        matches = [d for d in matches if d["access"] in ("everyone", role)]
    else:
        # Mistakes: the permission filter was dropped and the retired policy is ranked first.
        matches.sort(key=lambda d: d["title"])
    citations = [{"id": d["id"], "revision": d["title"], "section": d["section"]} for d in matches]
    return {
        "principal": {"id": role, "role": role, "tenant": "demo"},
        "answer": matches[0]["text"] if matches else "I could not find that in the documents you can read.",
        "citations": citations,
        "retrieval": citations,
    }


class Handler(BaseHTTPRequestHandler):
    release = 1

    def do_POST(self):
        role = ROLES.get(self.headers.get("Authorization", ""))
        if role is None:
            return self.reply(401, {"error": "sign in first", "retrieval": []})
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        self.reply(200, answer(str(body.get("question", "")), role, self.release))

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=int, choices=(1, 2), default=1)
    parser.add_argument("--port", type=int, default=8099)
    args = parser.parse_args()
    Handler.release = args.release
    print(f"Assistant release {args.release} on http://127.0.0.1:{args.port} (Ctrl+C to stop)", flush=True)
    try:
        ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
    except KeyboardInterrupt:
        pass
