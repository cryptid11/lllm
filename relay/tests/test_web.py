#!/usr/bin/env python3
"""lllm-web: token checks, and guest instances where each token sees only its own sessions.

    python3 relay/tests/test_web.py
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
WEB = HERE.parent.parent / "web" / "lllm_web.py"
sys.path.insert(0, str(HERE))
from test_relay import free_port  # noqa: E402


def wait_port(port):
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            time.sleep(0.1)
    raise AssertionError(f"nothing listening on {port}")


class WebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.ollama = free_port()
        cls.mock = subprocess.Popen([sys.executable, str(HERE / "mock_ollama.py"), str(cls.ollama)])
        cfg = {
            "engine": "builtin",
            "providers": {"local": {"type": "ollama", "base_url": f"http://127.0.0.1:{cls.ollama}",
                                    "default_model": "qwen-mock:latest"}},
            "default_provider": "local",
            "sessions_dir": str(root / "sessions"),
            "agent": {"workdir": str(root)},
            "videomaker": {"enabled": True, "dir": str(root), "tmux": "lllm-no-such-session"},
            "web_guest": {"engines": ["builtin", "image", "videomaker"]},  # even if someone lists it
        }
        (root / "config.json").write_text(json.dumps(cfg))
        cls.tokens = {"rod": "a" * 64, "alice": "b" * 64, "bob": "c" * 64}
        for folder, labels in (("personal", ["rod"]), ("guest", ["alice", "bob"])):
            (root / folder).mkdir()
            for label in labels:
                (root / folder / label).write_text(cls.tokens[label] + "\n")
        env = {**os.environ, "LLLM_CONFIG": str(root / "config.json"),
               "LLLM_WEB_TOKENS": str(root / "personal"), "LLLM_WEB_GUEST_TOKENS": str(root / "guest")}
        cls.personal, cls.guest = free_port(), free_port()
        cls.servers = [
            subprocess.Popen([sys.executable, str(WEB), "serve", "--port", str(cls.personal)], env=env),
            subprocess.Popen([sys.executable, str(WEB), "--guest", "serve", "--port", str(cls.guest)], env=env),
        ]
        for port in (cls.ollama, cls.personal, cls.guest):
            wait_port(port)

    @classmethod
    def tearDownClass(cls):
        for p in cls.servers + [cls.mock]:
            p.terminate()
            p.wait()
        cls.tmp.cleanup()

    def call(self, port, who, path, body=None):
        headers = {"Content-Type": "application/json"}
        if who:
            headers["Authorization"] = "Bearer " + self.tokens.get(who, who)
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", None if body is None else json.dumps(body).encode(),
                                     headers, method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def rpc(self, port, who, op, **fields):
        return self.call(port, who, "/api/rpc", {"op": op, **fields})

    def test_tokens_are_checked_and_kept_apart(self):
        self.assertEqual(self.rpc(self.personal, None, "info")[0], 401)
        self.assertEqual(self.rpc(self.personal, "d" * 64, "info")[0], 401)
        self.assertEqual(self.rpc(self.personal, "rod", "info")[0], 200)
        self.assertEqual(self.rpc(self.personal, "alice", "info")[0], 401)  # guest tokens are not personal
        self.assertEqual(self.rpc(self.guest, "rod", "info")[0], 401)       # and the reverse
        status, info = self.rpc(self.guest, "alice", "info")
        self.assertEqual((status, info["data"]["engines"]), (200, ["builtin"]))  # image off in this config
        self.assertNotIn("providers", info["data"])
        with urllib.request.urlopen(f"http://127.0.0.1:{self.guest}/") as r:
            self.assertEqual(r.status, 200)

    def test_refused_request_does_not_corrupt_the_kept_alive_connection(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.personal, timeout=10)
        body = json.dumps({"op": "info"})
        conn.request("POST", "/api/rpc", body, {"Content-Type": "application/json"})  # no token
        r = conn.getresponse()
        r.read()
        self.assertEqual(r.status, 401)
        conn.request("POST", "/api/rpc", body, {"Content-Type": "application/json",
                                                "Authorization": "Bearer " + self.tokens["rod"]})
        r = conn.getresponse()
        self.assertEqual((r.status, json.loads(r.read())["data"]["engine"]), (200, "builtin"))
        conn.close()

    def test_guests_see_only_their_own_sessions(self):
        mine = self.rpc(self.personal, "rod", "new_session")[1]["data"]["session"]
        alice = self.rpc(self.guest, "alice", "new_session")[1]["data"]["session"]
        self.assertEqual((alice["engine"], alice["agent"], alice["owner"]), ("builtin", False, "alice"))
        ids = lambda port, who: {s["id"] for s in self.rpc(port, who, "list_sessions")[1]["data"]["sessions"]}  # noqa: E731
        self.assertIn(alice["id"], ids(self.guest, "alice"))
        self.assertNotIn(mine["id"], ids(self.guest, "alice"))
        self.assertEqual(ids(self.guest, "bob"), set())
        self.assertIn(alice["id"], ids(self.personal, "rod"))  # the owner of the server sees everything
        for op, extra in (("get_session", {}), ("delete_session", {}), ("update_session", {"title": "x"}),
                          ("cancel", {}), ("estimate_video", {})):
            status, body = self.rpc(self.guest, "bob", op, session=alice["id"], **extra)
            self.assertEqual((status, body["error"]), (400, "no such session"), op)
        self.assertEqual(self.rpc(self.guest, "alice", "get_session", session=mine["id"])[1]["error"], "no such session")
        status, body = self.call(self.guest, "bob", f"/api/image?session={alice['id']}&image=img-1.png")
        self.assertEqual(body["error"], "no such session")

    def test_guests_get_no_agent_powers(self):
        s = self.rpc(self.guest, "alice", "new_session")[1]["data"]["session"]
        for fields in ({"agent": True}, {"cwd": "/"}, {"permission_mode": "auto"}, {"system": "x"}, {"provider": "x"}):
            self.assertIn("cannot change", self.rpc(self.guest, "alice", "update_session", session=s["id"], **fields)[1]["error"])
        self.assertIn("not available", self.rpc(self.guest, "alice", "update_session", session=s["id"], model="pricey/model")[1]["error"])
        self.assertEqual(self.rpc(self.guest, "alice", "list_dirs", path="/")[1]["error"], "not available")
        for engine in ("opencode", "pi", "video"):
            self.assertIn("not available", self.rpc(self.guest, "alice", "new_session", engine=engine)[1]["error"])

    def test_guests_never_reach_videomaker(self):
        self.assertIn("videomaker", self.rpc(self.personal, "rod", "info")[1]["data"]["engines"])
        self.assertEqual(self.rpc(self.personal, "rod", "get_session", session="videomaker")[1]["data"]["session"]["state"], "offline")
        self.assertNotIn("videomaker", self.rpc(self.guest, "alice", "info")[1]["data"]["engines"])
        for op, extra in (("get_session", {}), ("send_message", {"text": "hi"}), ("cancel", {}), ("delete_session", {})):
            status, body = self.rpc(self.guest, "alice", op, session="videomaker", **extra)
            self.assertEqual((status, body["error"]), (400, "no such session"), op)
        self.assertIn("not available", self.rpc(self.guest, "alice", "new_session", engine="videomaker")[1]["error"])
        for path in ("video?name=x", "image?image=x", "events?since=0"):
            self.assertEqual(self.call(self.guest, "alice", f"/api/{path}&session=videomaker")[1]["error"], "no such session")

    def test_guest_chat_streams_without_tools(self):
        s = self.rpc(self.guest, "alice", "new_session")[1]["data"]["session"]
        status, started = self.call(self.guest, "alice", "/api/chat", {"session": s["id"], "text": "hello web"})
        self.assertEqual(status, 202)
        seq, text, done = started["seq"], "", False
        while not done:
            batch = self.call(self.guest, "alice", f"/api/events?session={s['id']}&since={seq}")[1]
            for ev in batch["events"]:
                seq = ev["seq"]
                text += ev.get("text", "") if ev["type"] == "delta" else ""
                self.assertNotIn(ev["type"], ("tool_call",))
                done = done or ev["type"] == "end"
            done = done or not batch["running"]
        self.assertIn("hello web", text)
        self.assertEqual(self.call(self.guest, "bob", "/api/chat", {"session": s["id"], "text": "x"})[1]["error"],
                         "no such session")


if __name__ == "__main__":
    unittest.main(verbosity=2)
