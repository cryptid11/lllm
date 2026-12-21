#!/usr/bin/env python3
"""Image sessions: generate from text, edit an attachment, fetch results (fake backend).

    python3 relay/tests/test_image.py
"""
import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_relay import Client  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0fake jpeg"


class ImageEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        cfg = {
            "engine": "builtin",
            "providers": {"local": {"type": "ollama", "base_url": "http://127.0.0.1:9", "default_model": "m"}},
            "default_provider": "local",
            "sessions_dir": str(self.root / "sessions"),
            "image": {"enabled": True, "backend": "test", "dir": str(self.root / "images"),
                      "models": {"qwen-image": {"generate": "g", "edit": "e"}, "draw-only": {"generate": "g"}}},
        }
        (self.root / "config.json").write_text(json.dumps(cfg))
        self.env = {**os.environ, "LLLM_CONFIG": str(self.root / "config.json")}
        self.client = Client(self.env)

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def session(self, **fields):
        return self.client.call("new_session", engine="image", **fields)["data"]["session"]

    def chat(self, sid, text, images=None):
        rid = self.client.send("chat", session=sid, text=text, **({"images": images} if images else {}))
        return self.client.events_until_end(rid)[-1]

    def test_offered_as_an_engine_with_its_models(self):
        self.assertEqual(self.client.hello["engines"], ["builtin", "image"])
        s = self.session()
        self.assertEqual((s["engine"], s["provider"], s["model"], s["agent"]), ("image", "image", "qwen-image", False))
        models = self.client.call("list_models", provider="image")["data"]["models"]
        self.assertEqual(models, ["qwen-image", "draw-only"])
        self.assertIn("unknown image model", self.client.call("new_session", engine="image", model="x")["error"])

    def test_generate_then_edit_by_reference_and_by_upload(self):
        s = self.session()
        end = self.chat(s["id"], "a red fox")
        self.assertEqual(end["status"], "done")
        self.assertEqual(end["message"]["images"], ["img-1.png"])
        got = self.client.call("get_image", session=s["id"], image="img-1.png")["data"]
        self.assertEqual(got["mime"], "image/png")
        self.assertTrue(base64.b64decode(got["data"]).startswith(b"\x89PNG"))

        # Editing an earlier result (the fake backend returns the source unchanged).
        end = self.chat(s["id"], "make it blue", [{"ref": "img-1.png"}])
        self.assertEqual(end["message"]["images"], ["img-2.png"])

        end = self.chat(s["id"], "add a hat", [{"data": base64.b64encode(JPEG).decode()}])
        self.assertEqual(end["status"], "done")
        saved = self.client.call("get_session", session=s["id"])["data"]["session"]
        users = [m for m in saved["messages"] if m["role"] == "user"]
        self.assertEqual([u.get("images") for u in users], [None, ["img-1.png"], ["img-3.jpg"]])
        self.assertEqual(saved["messages"][-1]["images"], ["img-4.jpg"])  # name from the edited bytes
        self.assertEqual(saved["title"], "a red fox")

    def test_several_pictures_in_one_edit(self):
        s = self.session()
        self.chat(s["id"], "a cat")
        two = [{"ref": "img-1.png"}, {"data": base64.b64encode(JPEG).decode()}]
        end = self.chat(s["id"], "put the cat from picture 1 into picture 2", two)
        self.assertEqual(end["status"], "done")
        saved = self.client.call("get_session", session=s["id"])["data"]["session"]
        self.assertEqual(saved["messages"][-2]["images"], ["img-1.png", "img-2.jpg"])
        too_many = [{"ref": "img-1.png"}] * 5
        rid = self.client.send("chat", session=s["id"], text="x", images=too_many)
        self.assertIn("at most 4 images", self.client.events_until_end(rid)[-1]["error"])

    def test_errors(self):
        s = self.session()
        end = self.chat(s["id"], "boom please")
        self.assertEqual((end["status"], end["error"]), ("error", "simulated image failure"))
        self.assertNotIn("images", end["message"])
        rid = self.client.send("chat", session=s["id"], text="x", images=[{"ref": "img-9.png"}])  # noqa: E501
        self.assertIn("no such image", self.client.events_until_end(rid)[-1]["error"])
        rid = self.client.send("chat", session=s["id"], text="x", images=[{"data": base64.b64encode(b"GIF89a").decode()}])
        self.assertIn("PNG, JPEG or WebP", self.client.events_until_end(rid)[-1]["error"])
        self.assertIn("invalid image name", self.client.call("get_image", session=s["id"], image="../x")["error"])
        draw = self.session(model="draw-only")
        rid = self.client.send("chat", session=draw["id"], text="x", images=[{"data": base64.b64encode(JPEG).decode()}])
        self.assertIn("cannot edit", self.client.events_until_end(rid)[-1]["error"])

    def test_delete_removes_the_images(self):
        s = self.session()
        self.chat(s["id"], "a cat")
        folder = self.root / "images" / s["id"]
        self.assertTrue(folder.is_dir())
        self.client.call("delete_session", session=s["id"])
        self.assertFalse(folder.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
