#!/usr/bin/env python3
"""Learn (/api/learn/): the contract Fastlearn relies on, over HTTP against a real lllm-web.

    python3 relay/tests/test_learn.py
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
WEB = HERE.parent.parent / "web" / "lllm_web.py"
sys.path.insert(0, str(HERE))
from test_relay import free_port  # noqa: E402
from test_web import wait_port  # noqa: E402

TOKENS = {"rod": "a" * 64, "phone": "e" * 64, "friend": "b" * 64}


class LearnTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cfg = {"engine": "builtin", "providers": {"local": {"type": "ollama", "base_url": "http://127.0.0.1:9"}},
               "default_provider": "local", "sessions_dir": str(root / "sessions"), "learn": {"enabled": True, "dir": str(root / "learn")}}
        (root / "config.json").write_text(json.dumps(cfg))
        for folder, label in (("personal", "rod"), ("learn", "phone"), ("guest", "friend")):
            (root / "t" / folder).mkdir(parents=True)
            (root / "t" / folder / label).write_text(TOKENS[label] + "\n")
        cls.env = {**os.environ, "LLLM_CONFIG": str(root / "config.json"), "LLLM_WEB_TOKENS": str(root / "t/personal"),
                   "LLLM_WEB_LEARN_TOKENS": str(root / "t/learn"), "LLLM_WEB_GUEST_TOKENS": str(root / "t/guest")}
        cls.root = root
        cls.port, cls.guest = free_port(), free_port()
        cls.servers = [subprocess.Popen([sys.executable, str(WEB), "serve", "--port", str(cls.port)], env=cls.env),
                       subprocess.Popen([sys.executable, str(WEB), "--guest", "serve", "--port", str(cls.guest)], env=cls.env)]
        wait_port(cls.port)
        wait_port(cls.guest)

    @classmethod
    def tearDownClass(cls):
        for p in cls.servers:
            p.terminate()
            p.wait()
        cls.tmp.cleanup()

    def call(self, method, path, body=None, who="phone", port=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port or self.port}{path}", method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + TOKENS.get(who, who),
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def subject(self, name="Deutsch"):
        status, s = self.call("POST", "/api/learn/subjects", {"name": name})
        self.assertEqual(status, 200)
        return s

    def test_learn_token_reaches_only_learn(self):
        self.assertEqual(self.call("GET", "/api/learn/subjects")[0], 200)
        self.assertEqual(self.call("GET", "/api/learn/subjects", who="rod")[0], 200)  # rod's own link too
        for path, body in (("/api/rpc", {"op": "info"}), ("/api/chat", {"session": "x", "text": "hi"})):
            self.assertEqual(self.call("POST", path, body)[0], 401, path)
        self.assertEqual(self.call("GET", "/api/events?session=x&since=0")[0], 401)
        self.assertEqual(self.call("GET", "/api/learn/subjects", who="nobody" * 8)[0], 401)
        # The friends' instance has no Learn at all, whatever token is used.
        for who in ("friend", "phone", "rod"):
            self.assertEqual(self.call("GET", "/api/learn/subjects", who=who, port=self.guest)[0], 404)
        self.assertTrue(self.call("POST", "/api/rpc", {"op": "info"}, who="rod")[1]["data"]["learn"])

    def test_off_unless_enabled(self):
        cfg = json.loads((self.root / "config.json").read_text())
        cfg["learn"] = {"dir": cfg["learn"]["dir"]}  # no "enabled"
        (self.root / "off.json").write_text(json.dumps(cfg))
        port = free_port()
        off = subprocess.Popen([sys.executable, str(WEB), "serve", "--port", str(port)],
                               env={**self.env, "LLLM_CONFIG": str(self.root / "off.json")})
        try:
            wait_port(port)
            self.assertEqual(self.call("GET", "/api/learn/subjects", who="rod", port=port)[0], 404)
            self.assertFalse(self.call("POST", "/api/rpc", {"op": "info"}, who="rod", port=port)[1]["data"]["learn"])
        finally:
            off.terminate()
            off.wait()

    def test_pages_revs_conflicts_and_exact_text(self):
        s = self.subject("  Deutsch  ")
        self.assertEqual((s["name"], [p["kind"] for p in s["pages"]]), ("Deutsch", ["notes", "learning", "about"]))
        self.assertTrue(all(p["text"] == "" for p in s["pages"]))
        base = f"/api/learn/subjects/{s['id']}"
        text = "  der Hund\r\n\n  \ttabs ü 🐕  \n"
        status, r = self.call("PUT", base + "/pages/notes", {"base": 1, "text": text}, who="rod")
        self.assertEqual((status, r["rev"]), (200, 2))
        status, r = self.call("PUT", base + "/pages/notes", {"base": 1, "text": "old base"})
        self.assertEqual((status, r["page"]["text"], r["page"]["rev"]), (409, text, 2))
        status, r = self.call("POST", base + "/pages/notes/append", {"text": " die Katze "})
        self.assertEqual((status, r), (200, {"rev": 3}))
        status, r = self.call("POST", base + "/pages/learning/append", {"text": "x"})  # empty page: "\n\n" + text
        page = {p["id"]: p for p in self.call("GET", base)[1]["pages"]}
        self.assertEqual(page["notes"]["text"], text + "\n\n die Katze ")
        self.assertEqual(page["learning"]["text"], "\n\nx")
        # since: every page is listed, text only where it changed
        status, r = self.call("GET", base + "?since=3")
        self.assertEqual({p["id"]: "text" in p for p in r["pages"]}, {"notes": False, "learning": True, "about": False})
        self.assertEqual(self.call("GET", base + "?since=4&wait=0")[1], {"unchanged": True, "rev": 4})
        self.assertEqual(self.call("PUT", base, {"name": "German"})[1], {"rev": 5})
        self.assertEqual(self.call("GET", base + "?since=4")[1]["name"], "German")
        self.assertEqual(self.call("GET", "/api/learn/subjects")[1]["subjects"][-1], {"id": s["id"], "name": "German", "rev": 5})

    def test_material_keys_limits_and_deletes(self):
        s = self.subject()
        base = f"/api/learn/subjects/{s['id']}"
        status, m = self.call("POST", base + "/pages", {"title": "Chapter 1", "text": "Text", "key": "k-material-1"})
        self.assertEqual((status, m["kind"], m["title"], m["text"]), (200, "material", "Chapter 1", "Text"))
        self.assertEqual(self.call("POST", base + "/pages", {"title": "Chapter 1", "text": "Text", "key": "k-material-1"})[1], m)
        a = self.call("POST", base + "/pages/notes/append", {"text": "once", "key": "k-append-1"})[1]
        self.assertEqual(self.call("POST", base + "/pages/notes/append", {"text": "once", "key": "k-append-1"})[1], a)
        pages = self.call("GET", base)[1]["pages"]
        self.assertEqual((len(pages), pages[0]["text"]), (4, "\n\nonce"))
        first = self.call("POST", "/api/learn/subjects", {"name": "Once", "key": "k-subject-1"})[1]
        self.assertEqual(self.call("POST", "/api/learn/subjects", {"name": "Once", "key": "k-subject-1"})[1]["id"], first["id"])
        self.assertEqual(self.call("POST", base + "/pages", {"title": "Big", "text": "x" * 240_001})[0], 413)
        self.assertEqual(self.call("POST", base + "/pages", {"title": "Big", "text": "x" * 200_000})[0], 200)
        self.assertEqual(self.call("POST", base + "/pages", {"title": "Too much", "text": "x" * 100_000})[0], 413)
        self.assertEqual(self.call("PUT", base + f"/pages/{m['id']}", {"title": "Kapitel 1"})[0], 200)
        self.assertEqual(self.call("DELETE", base + "/pages/notes")[0], 400)
        self.assertEqual(self.call("DELETE", base + f"/pages/{m['id']}")[0], 200)
        self.assertEqual(self.call("DELETE", base + f"/pages/{m['id']}")[0], 404)
        for bad in ({"name": ""}, {"name": 3}, {"name": "x", "key": "no spaces!"}):
            self.assertEqual(self.call("POST", "/api/learn/subjects", bad)[0], 400, bad)
        self.assertEqual(self.call("DELETE", base)[0], 200)
        self.assertEqual(self.call("DELETE", base)[0], 404)
        self.assertEqual(self.call("GET", base)[0], 404)

    def test_long_poll_wakes_on_change_and_on_delete(self):
        s = self.subject()
        base = f"/api/learn/subjects/{s['id']}"
        got = {}

        def poll(name, since):
            started = time.monotonic()
            got[name] = (*self.call("GET", base + f"?since={since}&wait=15"), time.monotonic() - started)

        t = threading.Thread(target=poll, args=("change", 1))
        t.start()
        time.sleep(0.5)
        self.call("POST", base + "/pages/notes/append", {"text": "live"})
        t.join()
        status, body, took = got["change"]
        self.assertEqual((status, body["rev"], body["pages"][0]["text"]), (200, 2, "\n\nlive"))
        self.assertLess(took, 3)
        t = threading.Thread(target=poll, args=("delete", 2))
        t.start()
        time.sleep(0.5)
        self.call("DELETE", base)
        t.join()
        self.assertEqual(got["delete"][0], 404)
        self.assertLess(got["delete"][2], 3)

    def test_history_restore_and_survives_restart(self):
        s = self.subject()
        base = f"/api/learn/subjects/{s['id']}"
        self.call("PUT", base + "/pages/about", {"base": 1, "text": "first"}, who="rod")
        self.call("POST", base + "/pages/about/append", {"text": "from the phone"})  # another writer: a version
        versions = self.call("GET", base + "/pages/about/history", who="rod")[1]["versions"]
        self.assertEqual([v["preview"] for v in versions], ["first"])
        status, r = self.call("POST", base + "/pages/about/restore", {"version": versions[0]["version"]}, who="rod")
        self.assertEqual(status, 200)
        page = self.call("GET", base)[1]["pages"][2]
        self.assertEqual(page["text"], "first")
        # A restart reads everything back.
        srv = self.servers[0]
        srv.terminate()
        srv.wait()
        self.servers[0] = subprocess.Popen([sys.executable, str(WEB), "serve", "--port", str(self.port)], env=self.env)
        wait_port(self.port)
        again = self.call("GET", base)[1]
        self.assertEqual((again["rev"], again["pages"][2]["text"]), (4, "first"))
        self.assertEqual(len(self.call("GET", base + "/pages/about/history")[1]["versions"]), 2)
        mode = oct((self.root / "learn" / f"{s['id']}.json").stat().st_mode & 0o777)
        self.assertEqual(mode, "0o600")

    def test_token_commands(self):
        run = lambda *a: subprocess.run([sys.executable, str(WEB), *a], env=self.env, capture_output=True, text=True).stdout  # noqa: E731
        self.assertIn("added fastlearn", run("tokens", "--learn", "add", "fastlearn"))
        link = run("tokens", "--learn", "link", "fastlearn").strip()
        self.assertRegex(link, r"^https://lllm\.varie\.lol/#t=[0-9a-f]{64}&learn=1$")
        token = link.split("#t=")[1].split("&")[0]
        time.sleep(2.2)  # token files are re-read every 2 s
        self.assertEqual(self.call("GET", "/api/learn/subjects", who=token)[0], 200)
        self.assertIn("personal instance", run("--guest", "tokens", "--learn", "list"))
        run("tokens", "--learn", "revoke", "fastlearn")
        time.sleep(2.2)
        self.assertEqual(self.call("GET", "/api/learn/subjects", who=token)[0], 401)


if __name__ == "__main__":
    unittest.main(verbosity=2)
