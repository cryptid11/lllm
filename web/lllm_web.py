#!/usr/bin/env python3
"""lllm-web: the lllm app in a browser.

Serves a single-page console and an HTTP API on 127.0.0.1 that drives the same engine as
`lllm-relay serve` (OpenCode, Pi, image and video sessions, approvals, the video cost guard),
using the same config and session store. Access follows gerconsole's model:

- Binds to 127.0.0.1 only; a tunnel/reverse proxy can publish it.
- Every /api/* call needs `Authorization: Bearer <token>`, one of the files in the tokens folder
  (default ~/.config/lllm/web_tokens/<label>, 64 hex chars). The page reads the token from the
  URL fragment (#t=...), which browsers never send to the server. Constant-time compare;
  anything else gets 401. Files are re-read every 2 s, so adding or deleting one takes effect
  without a restart.
- Static files (/, /app.js, /style.css, /icon.svg) contain no data and load without a token.

    lllm_web.py serve [--port 18772]
    lllm_web.py tokens list | add LABEL | revoke LABEL | link LABEL
"""
import argparse
import hmac
import importlib.util
import json
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
STATIC_DIR = HERE / "static"
TOKENS_DIR = Path(os.environ.get("LLLM_WEB_TOKENS", "~/.config/lllm/web_tokens")).expanduser()
PUBLIC_URL = os.environ.get("LLLM_WEB_URL", "http://127.0.0.1:18772")
LABEL_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
HEX_RE = re.compile(r"[0-9a-fA-F]{64}")
POLL_WAIT = 25.0
MAX_BODY = 25_000_000
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8"), "/icon.svg": ("icon.svg", "image/svg+xml")}
CSP = ("default-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; style-src 'self'; "
       "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
# Ops the browser may call through /api/rpc: the relay protocol's, minus the streaming chat.
RPC_OPS = {"info", "list_sessions", "new_session", "get_session", "update_session", "delete_session",
           "list_models", "approve", "cancel", "form_reply", "form_cancel", "estimate_video", "list_dirs"}


def load_relay():
    """The relay module, from this checkout (relay/lllm_relay.py)."""
    spec = importlib.util.spec_from_file_location("lllm_relay", HERE.parent / "relay" / "lllm_relay.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ------------------------------------------------------------------ tokens

_tokens = {"at": 0.0, "map": {}}
_tokens_lock = threading.Lock()


def read_tokens():
    out = {}
    try:
        names = sorted(os.listdir(TOKENS_DIR))
    except OSError:
        return out
    for name in names:
        if LABEL_RE.fullmatch(name):
            try:
                token = (TOKENS_DIR / name).read_text().strip()
            except OSError:
                continue
            if HEX_RE.fullmatch(token):
                out[name] = token.lower().encode()
    return out


def token_label(given):
    with _tokens_lock:
        if time.time() - _tokens["at"] > 2.0:
            _tokens["map"], _tokens["at"] = read_tokens(), time.time()
        known = dict(_tokens["map"])
    given = given.strip().lower().encode()
    found = None
    for label, token in known.items():  # compare against every token: no early exit
        if hmac.compare_digest(given, token) and found is None:
            found = label
    return found


def cmd_tokens(args):
    if args.action == "list":
        for label in read_tokens():
            path = TOKENS_DIR / label
            print(f"{label:12} {path}  (since {time.strftime('%Y-%m-%d %H:%M', time.localtime(path.stat().st_mtime))})")
        return 0
    if not args.label or not LABEL_RE.fullmatch(args.label):
        print("label: lower-case letters, digits, - and _, up to 32 chars")
        return 2
    path = TOKENS_DIR / args.label
    if args.action == "add":
        TOKENS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            print(f"{args.label} already exists (revoke it first to replace it)")
            return 1
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32) + "\n")
        print(f"added {args.label}: {path}\nlink: {sys.argv[0]} tokens link {args.label}")
        return 0
    if args.action == "revoke":
        try:
            path.unlink()
        except FileNotFoundError:
            print(f"no token {args.label}")
            return 1
        print(f"revoked {args.label}; its link stops working within 2 s")
        return 0
    if args.action == "link":
        token = read_tokens().get(args.label)
        if not token:
            print(f"no token {args.label}")
            return 1
        print(f"{PUBLIC_URL}/#t={token.decode()}")
        return 0
    return 2


# ------------------------------------------------------------------ chat streams

class Streams:
    """Events of the chats this server runs, per session, for the browser to long-poll."""

    def __init__(self):
        self.cond = threading.Condition()
        self.by_session = {}  # sid -> {"seq": int, "events": [(seq, event)], "running": bool}

    def start(self, sid):
        with self.cond:
            stream = self.by_session.setdefault(sid, {"seq": 0, "events": [], "running": False})
            if stream["running"]:
                return False
            stream["running"] = True
            return True

    def add(self, sid, event):
        with self.cond:
            stream = self.by_session[sid]
            stream["seq"] += 1
            stream["events"].append((stream["seq"], event))
            del stream["events"][:-3000]
            if event.get("type") in ("end", "error"):
                stream["running"] = False
            self.cond.notify_all()

    def since(self, sid, seq, wait):
        deadline = time.time() + wait
        with self.cond:
            while True:
                stream = self.by_session.get(sid)
                if stream and (stream["seq"] > seq or not stream["running"]):
                    events = [dict(e, seq=s) for s, e in stream["events"] if s > seq]
                    if events or not stream["running"] or time.time() >= deadline:
                        return {"events": events, "seq": stream["seq"], "running": stream["running"]}
                if not stream:
                    return {"events": [], "seq": 0, "running": False}
                left = deadline - time.time()
                if left <= 0:
                    return {"events": [], "seq": stream["seq"], "running": stream["running"]}
                self.cond.wait(left)


class App:
    def __init__(self, relay):
        self.relay = relay
        self.engine = relay.Engine(relay.load_config())
        # The relay's connection handler supplies the ops; this server never uses its stdin/stdout.
        self.ops = relay.Server(self.engine, None, None)
        self.ops.detached = True
        self.streams = Streams()

    def rpc(self, req):
        op = req.get("op")
        if op not in RPC_OPS:
            raise self.relay.RelayError(f"unknown op: {op!r}")
        return getattr(self.ops, f"op_{op}")(None, req)

    def chat(self, sid, text, images):
        if not isinstance(sid, str):
            raise self.relay.RelayError("session is required")
        if not self.streams.start(sid):
            raise self.relay.RelayError("this session is already generating a reply")
        token = self.relay.CancelToken()
        rid = f"web-{sid}"

        def run():
            with self.ops.active_lock:
                self.ops.active[rid] = (token, sid)
            try:
                self.engine.chat(sid, text, lambda ev: self.streams.add(sid, ev), token, images)
            except (self.relay.RelayError, self.relay.BackendError) as e:
                self.streams.add(sid, {"type": "error", "error": str(e)})
            except Exception as e:
                self.streams.add(sid, {"type": "error", "error": f"internal error: {type(e).__name__}: {e}"})
            finally:
                with self.ops.active_lock:
                    self.ops.active.pop(rid, None)
                with self.streams.cond:
                    stream = self.streams.by_session.get(sid)
                    if stream and stream["running"]:
                        stream["running"] = False
                        self.streams.cond.notify_all()

        with self.streams.cond:
            seq = self.streams.by_session[sid]["seq"]
        threading.Thread(target=run, daemon=True).start()
        return {"seq": seq}


# ------------------------------------------------------------------ HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "lllm-web"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # nothing: requests carry the token
        pass

    def _headers(self, code, ctype, length, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CSP)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, separators=(",", ":")).encode()
        elif isinstance(body, str):
            body = body.encode()
        self._headers(code, ctype, len(body), extra)
        if self.command != "HEAD":
            self.wfile.write(body)

    def _authed(self):
        h = self.headers.get("Authorization", "")
        self.label = token_label(h[7:]) if h.startswith("Bearer ") else None
        if self.label is None:
            self._send(401, {"error": "unauthorized"}, extra={"WWW-Authenticate": "Bearer"})
        return self.label is not None

    def _fail(self, e):
        relay = self.server.app.relay
        if isinstance(e, (relay.RelayError, relay.BackendError)):
            return self._send(400, {"error": str(e)})
        return self._send(500, {"error": f"internal error: {type(e).__name__}: {e}"})

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlsplit(self.path)
        if u.path in STATIC:
            name, ctype = STATIC[u.path]
            try:
                return self._send(200, (STATIC_DIR / name).read_bytes(), ctype)
            except OSError:
                return self._send(404, {"error": "not found"})
        if not u.path.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        if not self._authed():
            return
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        app = self.server.app
        try:
            if u.path == "/api/events":
                return self._send(200, app.streams.since(q.get("session", ""), int(q.get("since", 0)), POLL_WAIT))
            if u.path == "/api/image":
                data = app.engine.get_image(q.get("session"), q.get("image"))
                raw = __import__("base64").b64decode(data["data"])
                return self._send(200, raw, data["mime"])
            if u.path == "/api/video":
                name = q.get("name", "")
                if not app.relay.VIDEO_NAME_RE.match(name):
                    raise app.relay.RelayError("invalid video name")
                path = app.engine._video_dir(q.get("session")) / name
                try:
                    size = path.stat().st_size
                    f = open(path, "rb")
                except OSError:
                    raise app.relay.RelayError(f"no such video: {name}") from None
                with f:
                    self._headers(200, "video/mp4", size)
                    while chunk := f.read(1 << 20):
                        self.wfile.write(chunk)
                return None
        except Exception as e:
            return self._fail(e)
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlsplit(self.path)
        if not u.path.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        if not self._authed():
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self._send(413, {"error": "request too large"})
        try:
            req = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(req, dict):
                raise ValueError("expected a JSON object")
        except ValueError as e:
            return self._send(400, {"error": f"bad request: {e}"})
        app = self.server.app
        try:
            if u.path == "/api/rpc":
                return self._send(200, {"data": app.rpc(req)})
            if u.path == "/api/chat":
                return self._send(202, app.chat(req.get("session"), req.get("text"), req.get("images")))
        except Exception as e:
            return self._fail(e)
        return self._send(404, {"error": "not found"})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def cmd_serve(args):
    if not read_tokens():
        print(f"no tokens yet: run `{sys.argv[0]} tokens add <label>` first", file=sys.stderr)
        return 1
    app = App(load_relay())
    servers = []
    for host in args.bind or ["127.0.0.1"]:
        server = Server((host, args.port), Handler)
        server.app = app
        servers.append(server)
        print(f"lllm-web on http://{host}:{args.port} (tokens in {TOKENS_DIR})", flush=True)
    for server in servers[1:]:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    servers[0].serve_forever()


def main(argv=None):
    ap = argparse.ArgumentParser(description="the lllm app in a browser")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("serve")
    p.add_argument("--port", type=int, default=int(os.environ.get("LLLM_WEB_PORT", 18772)))
    p.add_argument("--bind", action="append", help="address to listen on (repeatable; default 127.0.0.1). "
                   "Only use private ones, such as a Tailscale address")
    p = sub.add_parser("tokens")
    p.add_argument("action", choices=["list", "add", "revoke", "link"])
    p.add_argument("label", nargs="?")
    args = ap.parse_args(argv)
    return (cmd_serve if args.cmd == "serve" else cmd_tokens)(args) or 0


if __name__ == "__main__":
    sys.exit(main())
