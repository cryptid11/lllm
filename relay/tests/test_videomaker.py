#!/usr/bin/env python3
"""The Videomaker tab: a (fake) Claude Code terminal in a private tmux server.

    python3 relay/tests/test_videomaker.py
"""
import base64
import importlib.util
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("lllm_relay", HERE.parent / "lllm_relay.py")
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 40


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class VideomakerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.dir = root / "maker"
        (self.dir / "work").mkdir(parents=True)
        (self.dir / "work" / "frame.png").write_bytes(PNG)
        (self.dir / ".env").write_text("TOKEN=secret")
        (self.dir / "link.png").symlink_to(self.dir / ".env")
        log = root / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.dir)) / "s.jsonl"
        log.parent.mkdir(parents=True)
        log.touch()
        self.tmux = ["tmux", "-L", f"lllm-test-{root.name}", "-f", "/dev/null"]
        subprocess.run([*self.tmux, "new-session", "-d", "-s", "maker", "-x", "100", "-y", "30",
                        sys.executable, str(HERE / "fake_claude.py"), str(log), str(self.dir)], check=True)
        self.engine = relay.Engine({
            "providers": {"local": {"type": "ollama", "base_url": "http://127.0.0.1:9"}},
            "sessions_dir": str(root / "sessions"),
            "videomaker": {"enabled": True, "dir": str(self.dir), "tmux": "maker", "tmux_command": self.tmux,
                           "projects_dir": str(root / "projects")}})
        self.wait(lambda s: s["state"] == "idle")

    def tearDown(self):
        subprocess.run([*self.tmux, "kill-server"], capture_output=True)
        self.tmp.cleanup()

    def get(self, **kw):
        return self.engine.get_session("videomaker", **kw)

    def wait(self, ok):
        for _ in range(80):
            s = self.get()
            if ok(s):
                return s
            time.sleep(0.1)
        self.fail(f"never happened; last: {s}")

    def test_message_pictures_clip_and_transcript(self):
        self.assertIn("videomaker", self.engine.engines)
        self.assertNotIn("videomaker", [s["id"] for s in self.engine.list_sessions()["sessions"]])
        s = self.engine.send_message("videomaker", "make a clip\nof two \x1b[201~lines; $(id)",
                                     [{"data": base64.b64encode(PNG).decode()}])
        self.assertEqual(s["messages"][0]["content"], "make a clip\nof two [201~lines; $(id)")
        s = self.wait(lambda s: not s["generating"] and len(s["messages"]) == 6)
        user, first, tool, peer, note, last = s["messages"]
        self.assertEqual(len(user["images"]), 1)
        self.assertEqual(base64.b64decode(self.engine.get_image("videomaker", user["images"][0])["data"]), PNG)
        self.assertEqual((first["content"], first["tool_calls"][0]["function"]["name"]), ("On it.", "bash"))
        self.assertEqual(tool["content"], "used [key hidden]")
        self.assertIn("from helper", peer["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(note["content"], "frame saved")
        self.assertEqual(len(last["images"]), 1)
        clip = self.wait(lambda s: s["messages"][-1].get("videos"))["messages"][-1]["videos"][0]
        self.assertEqual(base64.b64decode(self.engine.get_file("videomaker", clip)["data"]), b"clip-bytes")
        version = self.get()["version"]
        self.assertTrue(self.get(known=version)["unchanged"])
        # The picture can be used again without copying it.
        s = self.engine.send_message("videomaker", "again", [{"ref": user["images"][0]}])
        self.assertEqual([m for m in s["messages"] if m["role"] == "user"][-1]["images"], user["images"])

    def test_only_media_files_are_served(self):
        names = self.engine.videomaker.media()
        self.assertEqual([n.split("~", 1)[1] for n in names], ["work~frame.png"])  # no .env, no symlink to it
        for name in (".env", "../maker/.env", "0~.env", "link.png", "/etc/passwd", None):
            for read in (self.engine.get_image, self.engine.get_file):
                with self.assertRaises(relay.RelayError):
                    read("videomaker", name)

    def test_refusals_and_interrupt(self):
        for text in ("/exit", "!rm -rf x", "  /clear", ""):
            with self.assertRaises(relay.RelayError):
                self.engine.send_message("videomaker", text)
        s = self.engine.send_message("videomaker", "wait for me")
        self.assertTrue(self.wait(lambda s: s["generating"]))
        with self.assertRaisesRegex(relay.RelayError, "not ready: working"):
            self.engine.send_message("videomaker", "too early")
        self.assertTrue(self.engine.request_cancel("videomaker"))
        s = self.wait(lambda s: not s["generating"] and s["messages"][-1].get("status"))
        self.assertEqual(s["messages"][-1]["status"], "cancelled")
        self.assertFalse(self.engine.request_cancel("videomaker"))
        subprocess.run([*self.tmux, "kill-server"], capture_output=True)
        self.assertEqual(self.get()["note"], "not running on the server")
        with self.assertRaisesRegex(relay.RelayError, "not running"):
            self.engine.send_message("videomaker", "hello")
        for op in (lambda: self.engine.delete_session("videomaker"), lambda: self.engine.update_session("videomaker", title="x"),
                   lambda: self.engine.chat("videomaker", "x", print, None)):
            with self.assertRaises(relay.RelayError):
                op()


if __name__ == "__main__":
    unittest.main(verbosity=2)
