#!/usr/bin/env python3
"""A fake Replicate API (predictions, files, output download) for testing video sessions.

A prediction is "starting", then "processing", then "succeeded" on the third poll. Prompts
containing "boom" fail, "slow" never finish, "song" fail on the soundtrack unless sound is off. GET /test/state shows what was received.

    python3 mock_replicate.py PORT TOKEN
"""
import itertools
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = sys.argv[2] if len(sys.argv) > 2 else "r8_test"
VIDEO = b"\x00\x00\x00\x18ftypmp42" + b"fake video " * 300_000  # ~3.3 MB, needs several chunks
ids = itertools.count(1)
lock = threading.Lock()
predictions, state = {}, {"created": [], "uploads": 0, "cancels": []}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, obj=None, raw=None, ctype="application/json"):
        body = raw if raw is not None else (json.dumps(obj).encode() if obj is not None else b"")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self, method):
        if self.path == "/test/state":
            return self.reply(200, state)
        if self.path.startswith("/out/"):
            return self.reply(200, raw=VIDEO, ctype="video/mp4")
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self.reply(401, {"title": "Unauthenticated", "detail": "You did not pass a valid authentication token"})
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        parts = self.path.strip("/").split("/")  # v1/...
        with lock:
            if method == "POST" and parts[1] == "files":
                state["uploads"] += 1
                return self.reply(201, {"urls": {"get": f"http://{self.headers['Host']}/files/f{next(ids)}"}})
            if method == "POST" and parts[1] == "models" and parts[-1] == "predictions":
                inputs = json.loads(body)["input"]
                pid = f"p{next(ids)}"
                predictions[pid] = {"id": pid, "model": "/".join(parts[2:4]), "input": inputs, "polls": 0,
                                    "status": "starting"}
                state["created"].append({"model": "/".join(parts[2:4]), "input": inputs})
                return self.reply(201, {"id": pid, "status": "starting"})
            if parts[1] == "predictions" and parts[2] in predictions:
                p = predictions[parts[2]]
                if method == "POST" and parts[-1] == "cancel":
                    p["status"] = "canceled"
                    state["cancels"].append(p["id"])
                    return self.reply(200, {"id": p["id"], "status": "canceled"})
                p["polls"] += 1
                prompt = p["input"]["prompt"]
                if p["status"] not in ("canceled",):
                    if "boom" in prompt:
                        p.update(status="failed", error="simulated failure")
                    elif "song" in prompt and p["input"].get("generate_audio") is not False:
                        p.update(status="failed", error="Prediction failed: Exception: The request failed because the "
                                 "output audio may be related to copyright restrictions. Request id: 02 (request ID: cgt-1-ab)")
                    elif "slow" in prompt:
                        p["status"] = "processing"
                    else:
                        p["status"] = "processing" if p["polls"] < 3 else "succeeded"
                out = {"id": p["id"], "status": p["status"], "error": p.get("error")}
                if p["status"] == "succeeded":
                    out["output"] = f"http://{self.headers['Host']}/out/{p['id']}.mp4"
                return self.reply(200, out)
        return self.reply(404, {"detail": "not found"})

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")


class Server(ThreadingHTTPServer):
    daemon_threads = True


if __name__ == "__main__":
    Server(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
