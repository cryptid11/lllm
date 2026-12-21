#!/usr/bin/env python3
"""Video sessions: estimates, daily cap, Replicate predictions and chunked download (mock Replicate).

    python3 relay/tests/test_video.py
"""
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_relay import Client, free_port  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0first frame"


class VideoEngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        cls.mock = subprocess.Popen([sys.executable, str(HERE / "mock_replicate.py"), str(cls.port), "r8_test"])
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", cls.port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.mock.terminate()
        cls.mock.wait()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "replicate.token").write_text("r8_test\n")
        self.client = self.start(cap=1.0)

    def start(self, cap, token_file="replicate.token"):
        cfg = {
            "engine": "builtin",
            "providers": {"local": {"type": "ollama", "base_url": "http://127.0.0.1:9", "default_model": "m"}},
            "default_provider": "local",
            "sessions_dir": str(self.root / "sessions"),
            "video": {"enabled": True, "api": f"http://127.0.0.1:{self.port}/v1", "token_file": str(self.root / token_file),
                      "dir": str(self.root / "videos"), "poll_interval": 0.2, "daily_cap_usd": cap},
            "image": {"dir": str(self.root / "images")},
        }
        (self.root / "config.json").write_text(json.dumps(cfg))
        env = {**os.environ, "LLLM_CONFIG": str(self.root / "config.json")}
        env.pop("REPLICATE_API_TOKEN", None)
        return Client(env)

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def mock_state(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/test/state") as r:
            return json.load(r)

    def session(self, **fields):
        return self.client.call("new_session", engine="video", **fields)["data"]["session"]

    def chat(self, sid, text, images=None):
        rid = self.client.send("chat", session=sid, text=text, **({"images": images} if images else {}))
        return self.client.events_until_end(rid)

    def test_defaults_to_the_cheapest_model_and_estimates_cost(self):
        self.assertIn("video", self.client.hello["engines"])
        s = self.session()
        self.assertEqual((s["model"], s["options"]), ("1-pro-fast", {"resolution": "480p", "duration": 5}))
        est = self.client.call("estimate_video", session=s["id"])["data"]
        self.assertEqual((est["cost_usd"], est["spent_today_usd"], est["allowed"]), (0.075, 0, True))
        self.assertEqual(est["resolutions"], ["480p", "720p", "1080p"])
        self.client.call("update_session", session=s["id"], model="2.6-flash", options={"resolution": "720p", "duration": 10})
        self.assertAlmostEqual(self.client.call("estimate_video", session=s["id"])["data"]["cost_usd"], 1.015)
        self.client.call("update_session", session=s["id"], options={"resolution": "480p", "duration": 5})
        self.assertIn("does not offer 480p", self.client.call("estimate_video", session=s["id"])["error"])

    def test_generates_downloads_and_serves_the_video_in_chunks(self):
        s = self.session()
        events = self.chat(s["id"], "a fox in snow", [{"data": base64.b64encode(JPEG).decode()}])
        self.assertEqual(events[-1]["status"], "done", events[-1])
        self.assertEqual(events[-1]["message"]["videos"], ["vid-1.mp4"])
        self.assertEqual(events[-1]["message"]["stats"]["cost_usd"], 0.075)
        self.assertIn("processing", [e.get("status") for e in events if e["type"] == "progress"])
        created = self.mock_state()["created"][-1]
        self.assertEqual(created["model"], "bytedance/seedance-1-pro-fast")
        self.assertEqual((created["input"]["prompt"], created["input"]["resolution"], created["input"]["duration"]),
                         ("a fox in snow", "480p", 5))
        self.assertTrue(created["input"]["image"].startswith("http"))  # the first frame was uploaded

        data, offset, size = b"", 0, None
        while size is None or offset < size:
            chunk = self.client.call("get_file", session=s["id"], name="vid-1.mp4", offset=offset)["data"]
            size, piece = chunk["size"], base64.b64decode(chunk["data"])
            data, offset = data + piece, offset + len(piece)
        self.assertGreater(size, 2_000_000)
        self.assertTrue(data.startswith(b"\x00\x00\x00\x18ftyp"))
        self.assertEqual(len(data), size)
        self.assertIn("invalid video name", self.client.call("get_file", session=s["id"], name="../x")["error"])

    def test_several_pictures_become_reference_images(self):
        s = self.session()
        two = [{"data": base64.b64encode(JPEG).decode()}, {"data": base64.b64encode(JPEG + b"2").decode()}]
        refused = self.chat(s["id"], "two people meet", two)[-1]
        self.assertIn("takes one picture", refused["error"])  # 1-pro-fast has no reference input
        self.client.call("update_session", session=s["id"], model="2.0-mini")
        end = self.chat(s["id"], "two people meet", two)[-1]
        self.assertEqual(end["status"], "done", end)
        created = self.mock_state()["created"][-1]["input"]
        self.assertEqual(len(created["reference_images"]), 2)
        self.assertNotIn("image", created)
        ten = two * 5
        self.assertIn("at most 9 reference", self.chat(s["id"], "ten", ten)[-1]["error"])

    def test_estimate_offers_a_model_for_several_pictures(self):
        s = self.session()
        estimate = lambda **f: self.client.call("estimate_video", session=s["id"], **f)["data"]  # noqa: E731
        self.assertEqual((estimate()["pictures_ok"], estimate(pictures=1)["pictures_ok"]), (True, True))
        est = estimate(pictures=3)
        self.assertEqual((est["pictures_ok"], est["max_pictures"], est["model"]), (False, 1, "1-pro-fast"))
        self.assertEqual(est["alternative"], {"model": "2.0-mini", "resolution": "480p", "duration": 5,
                                              "cost_usd": 0.2, "allowed": True})
        twelve = estimate(pictures=12)["alternative"]  # the 2.0 models stop at 9; 2.6-flash has no 480p
        self.assertEqual((twelve["model"], twelve["resolution"]), ("2.6-flash", "720p"))
        self.assertIsNone(estimate(pictures=31)["alternative"])
        self.client.call("update_session", session=s["id"], options={"resolution": "1080p", "duration": 5})
        self.assertEqual(estimate(pictures=3)["alternative"]["resolution"], "480p")  # 2.0-mini has no 1080p

    def test_changing_model_keeps_a_resolution_it_offers(self):
        s = self.session()
        changed = self.client.call("update_session", session=s["id"], model="2.6-flash")["data"]["session"]
        self.assertEqual(changed["options"], {"resolution": "720p", "duration": 5})
        self.assertAlmostEqual(self.client.call("estimate_video", session=s["id"])["data"]["cost_usd"], 0.5075)
        details = self.client.call("list_models", provider="video")["data"]["details"]
        self.assertEqual((details["2.0-mini"]["max_pictures"], details["1-lite"]["max_pictures"]), (9, 1))

    def test_sound_can_be_turned_off(self):
        s = self.session()
        estimate = lambda: self.client.call("estimate_video", session=s["id"])["data"]  # noqa: E731
        self.assertIsNone(estimate()["audio"])  # 1-pro-fast is silent
        self.chat(s["id"], "a quiet fox")
        self.assertNotIn("generate_audio", self.mock_state()["created"][-1]["input"])
        self.client.call("update_session", session=s["id"], model="2.0-mini")
        self.assertIs(estimate()["audio"], True)
        end = self.chat(s["id"], "a song")[-1]
        self.assertEqual((end["status"], end["message"]["error_kind"]), ("error", "audio_copyright"))
        self.assertIn("copyright filter blocked the soundtrack", end["error"])
        self.assertIn("(request cgt-1-ab)", end["error"])
        self.assertEqual(estimate()["spent_today_usd"], 0.075)  # refunded
        self.client.call("update_session", session=s["id"], options={"audio": False})
        self.assertIs(estimate()["audio"], False)
        # An older client that only knows these two keeps the choice.
        self.client.call("update_session", session=s["id"], options={"resolution": "480p", "duration": 5})
        self.assertEqual(self.chat(s["id"], "a song")[-1]["status"], "done")
        self.assertIs(self.mock_state()["created"][-1]["input"]["generate_audio"], False)
        self.assertIn("true or false", self.client.call("update_session", session=s["id"], options={"audio": "no"})["error"])

    def test_daily_cap_counts_spend_and_refunds_failures(self):
        s = self.session()
        self.client.call("update_session", session=s["id"], options={"resolution": "1080p", "duration": 10})  # $0.60
        self.assertEqual(self.chat(s["id"], "clip one")[-1]["status"], "done")
        est = self.client.call("estimate_video", session=s["id"])["data"]
        self.assertEqual((est["spent_today_usd"], est["allowed"]), (0.6, False))
        refused = self.chat(s["id"], "clip two")[-1]
        self.assertEqual(refused["type"], "error")
        self.assertIn("daily video budget reached", refused["error"])
        created = len(self.mock_state()["created"])

        cheap = self.session()  # $0.075 still fits under the $1 cap; a failed clip is refunded
        end = self.chat(cheap["id"], "boom")[-1]
        self.assertEqual((end["status"], end["error"]), ("error", "simulated failure"))
        self.assertNotIn("cost_usd", end["message"]["stats"])
        self.assertEqual(self.client.call("estimate_video", session=cheap["id"])["data"]["spent_today_usd"], 0.6)
        self.assertEqual(len(self.mock_state()["created"]), created + 1)

    def test_stop_cancels_the_prediction(self):
        s = self.session()
        rid = self.client.send("chat", session=s["id"], text="slow clip")
        while self.client.read().get("type") != "progress":
            pass
        self.client.call("cancel", session=s["id"])
        end = self.client.events_until_end(rid)[-1]
        self.assertEqual(end["status"], "cancelled")
        self.assertTrue(self.mock_state()["cancels"])

    def test_missing_or_rejected_token(self):
        self.client.close()
        self.client = self.start(cap=1.0, token_file="nope.token")
        s = self.session()
        refused = self.chat(s["id"], "x")[-1]
        self.assertIn("no Replicate token", refused["error"])
        (self.root / "nope.token").write_text("r8_wrong")
        end = self.chat(s["id"], "x")[-1]
        self.assertIn("token is missing or invalid", end["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
