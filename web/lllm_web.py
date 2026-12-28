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

Guest mode (--guest) is a separate instance for friends: its own tokens (default
~/.config/lllm/web_guest_tokens), each token sees only the sessions it created, and only
the engines in the relay config's "web_guest": {"engines": [...]} (default: plain chat
without tools, and images). Agents (OpenCode, Pi) are never offered there: they run
commands on this machine.

Learn (personal instance only, off unless "learn": {"enabled": true} in the relay config): subjects with live-edited text pages, shared with the Fastlearn
app under /api/learn/ (docs/LEARN.md). With "tutor": {"enabled": true} inside "learn", a typed chat
with Fastlearn's tutor per subject (web/tutor.py, /api/tutor, browser tokens only). Learn tokens (default ~/.config/lllm/web_learn_tokens,
`tokens --learn ...`) reach only /api/learn/; personal tokens reach it too.

    lllm_web.py [--guest] serve [--port 18772] [--bind ADDRESS]
    lllm_web.py [--guest] tokens list | add LABEL | revoke LABEL | link LABEL
    lllm_web.py tokens --learn list | add LABEL | revoke LABEL | link LABEL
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
import learn  # noqa: E402
import tutor  # noqa: E402

HERE = Path(__file__).resolve().parent
STATIC_DIR = HERE / "static"
TOKENS_DIR = Path(os.environ.get("LLLM_WEB_TOKENS", "~/.config/lllm/web_tokens")).expanduser()
LEARN_TOKENS_DIR = Path(os.environ.get("LLLM_WEB_LEARN_TOKENS", "~/.config/lllm/web_learn_tokens")).expanduser()
PUBLIC_URL = os.environ.get("LLLM_WEB_URL", "https://lllm.varie.lol")
GUEST = False
# Engines a guest instance may offer; "builtin" means plain chat without tools.
GUEST_ENGINES = {"builtin", "image", "video"}
GUEST_UPDATES = {"title", "archived", "model", "options"}


def configure(guest):
    """Guest instances use their own tokens and public address."""
    global TOKENS_DIR, PUBLIC_URL, GUEST
    GUEST = guest
    if guest:
        TOKENS_DIR = Path(os.environ.get("LLLM_WEB_GUEST_TOKENS", "~/.config/lllm/web_guest_tokens")).expanduser()
        PUBLIC_URL = os.environ.get("LLLM_WEB_GUEST_URL", "https://lllm.lol")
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
           "list_models", "approve", "cancel", "form_reply", "form_cancel", "estimate_video", "list_dirs",
           "send_message"}


def load_relay():
    """The relay module, from this checkout (relay/lllm_relay.py)."""
    spec = importlib.util.spec_from_file_location("lllm_relay", HERE.parent / "relay" / "lllm_relay.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ------------------------------------------------------------------ tokens

_tokens = {}  # folder -> {"at": time read, "map": {label: token}}
_tokens_lock = threading.Lock()


def read_tokens(folder=None):
    folder = folder or TOKENS_DIR
    out = {}
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return out
    for name in names:
        if LABEL_RE.fullmatch(name):
            try:
                token = (folder / name).read_text().strip()
            except OSError:
                continue
            if HEX_RE.fullmatch(token):
                out[name] = token.lower().encode()
    return out


def token_label(given, folder=None):
    folder = folder or TOKENS_DIR
    with _tokens_lock:
        cached = _tokens.get(folder)
        if cached is None or time.time() - cached["at"] > 2.0:
            cached = _tokens[folder] = {"map": read_tokens(folder), "at": time.time()}
        known = dict(cached["map"])
    given = given.strip().lower().encode()
    found = None
    for label, token in known.items():  # compare against every token: no early exit
        if hmac.compare_digest(given, token) and found is None:
            found = label
    return found


def cmd_tokens(args):
    if args.learn and GUEST:
        print("learn tokens belong to the personal instance (leave out --guest)")
        return 2
    folder = LEARN_TOKENS_DIR if args.learn else TOKENS_DIR
    if args.action == "list":
        for label in read_tokens(folder):
            path = folder / label
            print(f"{label:12} {path}  (since {time.strftime('%Y-%m-%d %H:%M', time.localtime(path.stat().st_mtime))})")
        return 0
    if not args.label or not LABEL_RE.fullmatch(args.label):
        print("label: lower-case letters, digits, - and _, up to 32 chars")
        return 2
    path = folder / args.label
    if args.action == "add":
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            print(f"{args.label} already exists (revoke it first to replace it)")
            return 1
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32) + "\n")
        kind = "--guest " if GUEST else "--learn " if args.learn else ""
        print(f"added {args.label}: {path}\nlink: {sys.argv[0]} tokens {kind}link {args.label}")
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
        token = read_tokens(folder).get(args.label)
        if not token:
            print(f"no token {args.label}")
            return 1
        print(f"{PUBLIC_URL}/#t={token.decode()}" + ("&learn=1" if args.learn else ""))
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
    def __init__(self, relay, guest=False):
        self.relay = relay
        self.engine = relay.Engine(relay.load_config())
        # The relay's connection handler supplies the ops; this server never uses its stdin/stdout.
        self.ops = relay.Server(self.engine, None, None)
        self.ops.detached = True
        self.streams = Streams()
        self.guest = guest
        self.learn = None
        learn_cfg = self.engine.cfg.get("learn") or {}
        if learn_cfg.get("enabled") and not guest:  # off unless turned on; the friends' instance never gets it
            folder = os.environ.get("LLLM_LEARN_DIR") or learn_cfg.get("dir")
            self.learn = learn.Learn(folder or "~/.local/share/lllm/learn")
        self.tutor = None
        tutor_cfg = learn_cfg.get("tutor") or {}
        if self.learn is not None and tutor_cfg.get("enabled"):  # off unless turned on too
            self.tutor = tutor.Tutor(self.learn, tutor_cfg, self.learn.root / "tutor")
        wanted = (self.engine.cfg.get("web_guest") or {}).get("engines", ["builtin", "image"])
        self.guest_engines = [e for e in wanted if e in GUEST_ENGINES and (e == "builtin" or e in self.engine.engines)]

    def rpc(self, req, label=None):
        op = req.get("op")
        if op not in RPC_OPS:
            raise self.relay.RelayError(f"unknown op: {op!r}")
        if self.guest:
            return self._guest_rpc(op, req, label)
        result = getattr(self.ops, f"op_{op}")(None, req)
        if op == "info":
            result = {**result, "learn": self.learn is not None, "tutor": self.tutor is not None}
        return result

    def own(self, sid, label):
        """A guest's own session, or an error that does not reveal whether it exists."""
        missing = self.relay.RelayError("no such session")
        if not isinstance(sid, str) or self.relay.is_opencode_id(sid):
            raise missing
        try:
            session = self.engine.store.load(sid)
        except self.relay.RelayError:
            raise missing from None
        if session.get("owner") != label or session.get("engine") not in self.guest_engines:
            raise missing
        return session

    def _guest_models(self, provider):
        local = self.engine.provider().name
        if provider not in ([local] + [e for e in self.guest_engines if e in ("image", "video")]):
            raise self.relay.RelayError("not available")
        return self.engine.list_models(provider)

    def _guest_rpc(self, op, req, label):
        E, RelayError = self.engine, self.relay.RelayError
        if op == "info":
            info = E.info()
            info.pop("providers", None)
            return {**info, "engine": "guest", "engines": self.guest_engines}
        if op == "list_sessions":
            return {"sessions": [s for s in E.store.list() if s.get("owner") == label
                                 and s.get("engine") in self.guest_engines]}
        if op == "new_session":
            engine = req.get("engine") or (self.guest_engines or [None])[0]
            if engine not in self.guest_engines:
                raise RelayError("that kind of session is not available here")
            if engine == "builtin":
                session = E.new_session(title=req.get("title"), provider=E.provider().name, agent=False)
            else:
                session = E.new_session(title=req.get("title"), engine=engine)
            with E.store.lock:
                session = E.store.load(session["id"])
                session.update(owner=label, agent=False, engine=engine)
                E.store.save(session)
            return {"session": session}
        if op == "list_models":
            return self._guest_models(req.get("provider"))
        if op == "list_dirs":
            raise RelayError("not available")
        sid = req.get("session")
        session = self.own(sid, label)
        if op == "update_session":
            changes = {k: v for k, v in req.items() if k not in ("id", "op", "session")}
            refused = set(changes) - GUEST_UPDATES
            if refused:
                raise RelayError(f"cannot change {', '.join(sorted(refused))}")
            if "model" in changes and changes["model"] not in self._guest_models(session.get("provider"))["models"]:
                raise RelayError("that model is not available")
            return {"session": E.update_session(sid, **changes)}
        return getattr(self.ops, f"op_{op}")(None, req)

    def chat(self, sid, text, images, label=None):
        if not isinstance(sid, str):
            raise self.relay.RelayError("session is required")
        if self.guest:
            self.own(sid, label)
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

    def _authed(self, learn_route=False):
        """Checks the token. Learn tokens pass only on /api/learn/ routes."""
        h = self.headers.get("Authorization", "")
        given = h[7:] if h.startswith("Bearer ") else None
        self.label = token_label(given) if given else None
        self.writer = f"web:{self.label}"
        if self.label is None and given and learn_route:
            self.label = token_label(given, LEARN_TOKENS_DIR)
            self.writer = f"learn:{self.label}"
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

    def _learn(self, method, u, body=b""):
        """/api/learn/...: the Learn store (docs/LEARN.md)."""
        app = self.server.app
        if app.learn is None:
            return self._send(404, {"error": "not found"})
        if not self._authed(learn_route=True):
            return None
        try:
            req = json.loads(body or b"{}")
            if not isinstance(req, dict):
                raise ValueError("expected a JSON object")
        except ValueError as e:
            return self._send(400, {"error": f"bad request: {e}"})
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        parts = [p for p in u.path[len("/api/learn/"):].split("/") if p]
        try:
            status, result = learn.route(app.learn, method, parts, q, req, self.writer)
        except learn.LearnError as e:
            return self._send(e.status, {"error": str(e), **e.extra})
        except Exception as e:
            return self._fail(e)
        return self._send(status, result)

    def _tutor(self, method, u, body=b""):
        """/api/tutor: the tutor chat of a Learn subject (web/tutor.py). Browser tokens only."""
        app = self.server.app
        if app.tutor is None:
            return self._send(404, {"error": "not found"})
        if not self._authed():
            return None
        try:
            req = json.loads(body or b"{}")
            if not isinstance(req, dict):
                raise ValueError("expected a JSON object")
        except ValueError as e:
            return self._send(400, {"error": f"bad request: {e}"})
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            status, result = tutor.route(app.tutor, method, q, req)
        except (tutor.TutorError, learn.LearnError) as e:
            return self._send(e.status, {"error": str(e)})
        except Exception as e:
            return self._fail(e)
        return self._send(status, result)

    def _body(self):
        """Reads the request body (always, before any answer: see do_POST). None if too large."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self.close_connection = True
            self._send(413, {"error": "request too large"})
            return None
        return self.rfile.read(length) if length else b""

    def do_PUT(self):
        self._other("PUT")

    def do_DELETE(self):
        self._other("DELETE")

    def _other(self, method):
        body = self._body()
        if body is None:
            return None
        u = urlsplit(self.path)
        if u.path.startswith("/api/learn/"):
            return self._learn(method, u, body)
        return self._send(404, {"error": "not found"})

    def do_GET(self):
        u = urlsplit(self.path)
        if u.path.startswith("/api/learn/") and self.command == "GET":
            return self._learn("GET", u)
        if u.path == "/api/tutor" and self.command == "GET":
            return self._tutor("GET", u)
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
            if app.guest and u.path == "/api/events":
                app.own(q.get("session"), self.label)
            if u.path == "/api/events":
                return self._send(200, app.streams.since(q.get("session", ""), int(q.get("since", 0)), POLL_WAIT))
            if app.guest and u.path in ("/api/image", "/api/video"):
                app.own(q.get("session"), self.label)
            if u.path == "/api/image":
                data = app.engine.get_image(q.get("session"), q.get("image"))
                raw = __import__("base64").b64decode(data["data"])
                return self._send(200, raw, data["mime"])
            if u.path == "/api/video":
                name = q.get("name", "")
                path = app.engine.video_path(q.get("session"), name)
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
        # Read the body before any early answer: on a kept-alive connection (the reverse proxy
        # reuses them) an unread body would be taken as the start of the next request.
        body = self._body()
        if body is None:
            return None
        if u.path.startswith("/api/learn/"):
            return self._learn("POST", u, body)
        if u.path == "/api/tutor":
            return self._tutor("POST", u, body)
        if not u.path.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        if not self._authed():
            return
        try:
            req = json.loads(body or b"{}")
            if not isinstance(req, dict):
                raise ValueError("expected a JSON object")
        except ValueError as e:
            return self._send(400, {"error": f"bad request: {e}"})
        app = self.server.app
        try:
            if u.path == "/api/rpc":
                return self._send(200, {"data": app.rpc(req, self.label)})
            if u.path == "/api/chat":
                return self._send(202, app.chat(req.get("session"), req.get("text"), req.get("images"), self.label))
        except Exception as e:
            return self._fail(e)
        return self._send(404, {"error": "not found"})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def cmd_serve(args):
    if not read_tokens():  # tokens are re-read every 2 s, so one added later works without a restart
        guest = "--guest " if GUEST else ""
        print(f"no tokens yet: every request gets 401 until `{sys.argv[0]} {guest}tokens add <label>`", file=sys.stderr)
    app = App(load_relay(), guest=GUEST)
    if GUEST and not app.guest_engines:
        print("guest mode: no engines to offer (see web_guest.engines in the relay config)", file=sys.stderr)
        return 1
    servers = []
    for host in args.bind or ["127.0.0.1"]:
        server = Server((host, args.port), Handler)
        server.app = app
        servers.append(server)
        mode = f"guest ({', '.join(app.guest_engines)})" if GUEST else "personal"
        print(f"lllm-web {mode} on http://{host}:{args.port} (tokens in {TOKENS_DIR})", flush=True)
    for server in servers[1:]:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    servers[0].serve_forever()


def main(argv=None):
    ap = argparse.ArgumentParser(description="the lllm app in a browser")
    ap.add_argument("--guest", action="store_true", help="the friends' instance: own tokens, own sessions only")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("serve")
    p.add_argument("--port", type=int, default=int(os.environ.get("LLLM_WEB_PORT", 18772)))
    p.add_argument("--bind", action="append", help="address to listen on (repeatable; default 127.0.0.1). "
                   "Only use private ones, such as a Tailscale address")
    p = sub.add_parser("tokens")
    p.add_argument("--learn", action="store_true", help="tokens that reach only Learn (/api/learn/), for Fastlearn")
    p.add_argument("action", choices=["list", "add", "revoke", "link"])
    p.add_argument("label", nargs="?")
    args = ap.parse_args(argv)
    configure(args.guest)
    return (cmd_serve if args.cmd == "serve" else cmd_tokens)(args) or 0


if __name__ == "__main__":
    sys.exit(main())
